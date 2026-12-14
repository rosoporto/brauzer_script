"""Общие утилиты portable-менеджера профилей Camoufox.

Здесь только то, что не зависит от camoufox:
  * пути проекта (ROOT и стандартные подпапки);
  * логирование с ротацией и маскировкой паролей;
  * атомарная запись JSON и чтение с понятными ошибками;
  * разбор строки прокси (с учётом ограничений Playwright/Firefox);
  * валидация имени профиля по правилам Windows;
  * блокировка профиля на уровне ОС (msvcrt), а не по наличию parent.lock.
"""

from __future__ import annotations

import ipaddress
import json
import logging
import os
import re
import sys
import tempfile
import traceback
import uuid
from logging.handlers import RotatingFileHandler
from contextlib import ExitStack
from pathlib import Path
from engine.transfer_lock import project_lease
from urllib.parse import quote, quote_plus
from typing import Any, Dict, Optional

# --------------------------------------------------------------------------- #
# Пути: всё считается от корня проекта, поэтому папку можно переносить целиком
# --------------------------------------------------------------------------- #
ROOT = Path(__file__).resolve().parent.parent
ENGINE_DIR = ROOT / "engine"
PYTHON_DIR = ROOT / "python"
CAMOUFOX_BIN = ROOT / "camoufox_bin"
PROFILES_DIR = ROOT / "profiles"
LOGS_DIR = ROOT / "logs"
LOG_FILE = LOGS_DIR / "launcher.log"

CONFIG_FILENAME = "config.json"
PROXY_FILENAME = "proxy.json"
FINGERPRINT_FILENAME = "fingerprint.json"
BROWSER_DATA_DIRNAME = "browser_data"
START_BAT_NAME = "start.bat"
SESSION_LOCK_NAME = "profile.session.lock"

LOG_MAX_BYTES = 1024 * 1024
LOG_BACKUPS = 5

# Имена, зарезервированные Windows: файл/папка с таким именем не создаётся.
_RESERVED_NAMES = {"CON", "PRN", "AUX", "NUL"} | {
    f"{prefix}{i}" for prefix in ("COM", "LPT") for i in range(1, 10)
}
_FORBIDDEN_CHARS = '\\/:*?"<>|'
_CONTROL_CHARS = re.compile(r"[\x00-\x1f]")


# --------------------------------------------------------------------------- #
# Ошибки
# --------------------------------------------------------------------------- #
class PortableError(Exception):
    """Базовая ошибка с сообщением, готовым к показу пользователю."""


class ConfigError(PortableError):
    """Файл конфигурации отсутствует, пуст, повреждён или содержит неверные поля."""


class ProxyError(PortableError):
    """Строка прокси не разобрана или несовместима с движком Firefox."""


class ProfileNameError(PortableError):
    """Имя профиля нарушает ограничения Windows."""


class ProfileBusy(PortableError):
    """Профиль уже открыт в другом окне/процессе."""


# --------------------------------------------------------------------------- #
# Логирование
# --------------------------------------------------------------------------- #
_LOGGER_NAME = "camoufox_portable"


class ProjectLogHandler(RotatingFileHandler):
    """Release the data file before another Windows process attempts rotation."""

    def emit(self, record):
        try:
            with open(self.baseFilename + ".lock", "a+b") as guard:
                guard.seek(0)
                if os.name == "nt":
                    import msvcrt
                    msvcrt.locking(guard.fileno(), msvcrt.LK_LOCK, 1)
                else:
                    import fcntl
                    fcntl.flock(guard.fileno(), fcntl.LOCK_EX)
                try:
                    super().emit(record)
                finally:
                    if self.stream is not None:
                        self.stream.close()
                        self.stream = None
                # Closing guard releases the OS lock, including after an exception.
        except OSError:
            self.handleError(record)


def setup_logging(profile_name: Optional[str] = None) -> logging.Logger:
    """Ротируемый лог в logs/launcher.log. Пароли сюда попадать не должны."""
    LOGS_DIR.mkdir(parents=True, exist_ok=True)
    logger = logging.getLogger(_LOGGER_NAME)
    logger.setLevel(logging.INFO)
    logger.propagate = False

    # Повторная инициализация (в т.ч. после multiprocessing spawn) не должна
    # плодить обработчики и дублировать строки.
    if not any(isinstance(h, RotatingFileHandler) for h in logger.handlers):
        handler = ProjectLogHandler(
            LOG_FILE, delay=True, maxBytes=LOG_MAX_BYTES, backupCount=LOG_BACKUPS, encoding="utf-8"
        )
        handler.setFormatter(
            logging.Formatter("%(asctime)s %(levelname)-7s %(message)s", "%Y-%m-%d %H:%M:%S")
        )
        logger.addHandler(handler)

    logger.info("=" * 70)
    logger.info(
        "Старт: Python %s | проект %s | профиль %s | сессия %s",
        sys.version.split()[0],
        ROOT,
        profile_name or "-",
        uuid.uuid4().hex[:8],
    )
    return logger


def log_exception(
    logger: logging.Logger,
    message: str,
    exc: BaseException,
    secrets=(),
) -> None:
    """Лог исключения с маскированием: ни текст исключения, ни трассировка
    не должны нести пароли прокси (URL с авторизацией могут попасть в
    сообщение об ошибке сети/браузера)."""
    logger.error("%s: %s", message, scrub_secrets(str(exc), secrets))
    logger.error("Трассировка:\n%s", masked_traceback(exc, secrets))


# --------------------------------------------------------------------------- #
# Маскировка секретов
# --------------------------------------------------------------------------- #
def mask_proxy(proxy: Optional[Dict[str, Any]]) -> str:
    """Строка прокси для консоли и лога: http://user:***@host:port."""
    if not proxy:
        return "без прокси"
    server = str(proxy.get("server", ""))
    username = proxy.get("username")
    if not username:
        return server
    scheme, _, rest = server.partition("://")
    if rest:
        return f"{scheme}://{username}:***@{rest}"
    return f"{username}:***@{server}"


def mask_text(text: str) -> str:
    """Маскирует пароль внутри произвольной строки вида scheme://user:pass@host."""
    return re.sub(r"(://[^:/@\s]+:)[^/\s?#]*(@)", r"\1***\2", text)


def scrub_secrets(text: str, secrets=()) -> str:
    """Очищает известные реквизиты до маскирования URL."""
    variants = set()
    for value in filter(None, secrets or ()):
        variants.update((value, quote(value, safe=""), quote_plus(value), repr(value)[1:-1]))
    out = str(text)
    for value in sorted(variants, key=len, reverse=True):
        out = out.replace(value, "***")
    return mask_text(out)


def masked_traceback(exc: BaseException, secrets=()) -> str:
    """Отформатированная трассировка с той же чисткой, что и у scrub_secrets."""
    raw = "".join(traceback.format_exception(type(exc), exc, exc.__traceback__))
    return scrub_secrets(raw, secrets)


# --------------------------------------------------------------------------- #
# JSON: атомарная запись, чтение с понятными ошибками
# --------------------------------------------------------------------------- #
def atomic_write_json(path: Path, data: Any) -> None:
    """Пишет JSON через временный файл в той же папке и os.replace."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(dir=str(path.parent), prefix=path.name + ".", suffix=".tmp")
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
            json.dump(data, fh, ensure_ascii=False, indent=2)
            fh.write("\n")
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_path, path)
    except BaseException:
        tmp_path.unlink(missing_ok=True)
        raise


def read_json_file(path: Path, *, what: str) -> Dict[str, Any]:
    """Читает JSON-объект. Ничего не пишет и не «исправляет» на диске."""
    if not path.exists():
        raise ConfigError(f"{what}: файл не найден — {path}")
    try:
        raw = path.read_text(encoding="utf-8-sig")
    except (UnicodeDecodeError, OSError) as exc:
        raise ConfigError(f"{what}: не удалось прочитать {path}: {exc}") from exc
    if not raw.strip():
        raise ConfigError(f"{what}: файл пуст — {path}")
    try:
        data = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise ConfigError(
            f"{what}: синтаксическая ошибка JSON в {path.name} "
            f"(строка {exc.lineno}, столбец {exc.colno}): {exc.msg}. "
            "Файл не изменён — исправьте его вручную или создайте профиль заново."
        ) from exc
    if not isinstance(data, dict):
        raise ConfigError(f"{what}: ожидался JSON-объект {{...}}, а получено {type(data).__name__}")
    return data


# --------------------------------------------------------------------------- #
# Прокси
# --------------------------------------------------------------------------- #
SUPPORTED_SCHEMES = ("http", "https", "socks5", "socks5h")


def parse_proxy(raw: str) -> Optional[Dict[str, str]]:
    """Разбирает строку прокси в формат Playwright.

    Поддерживаются:
        ""                                  — без прокси (None)
        ip:port                             — http://ip:port
        ip:port:login:password              — http://login:password@ip:port
        http://ip:port:login:password       — то же, схема указана явно
        http://login:password@ip:port       — стандартная форма
        socks5://ip:port                    — без авторизации
        socks5://ip:port:login:password     — с авторизацией (через локальный мост)
        socks5://login:password@ip:port     — стандартная форма с авторизацией
        socks5h://…                         — то же, что socks5 (мост всегда пробрасывает
                                              домен внешнему прокси, DNS не утекает)

    Firefox/Playwright не умеет SOCKS5 с логином и паролем напрямую, поэтому
    launcher для авторизованного SOCKS5 поднимает локальный мост
    (engine/socks_bridge.py) и передаёт браузеру socks5://127.0.0.1:<порт>
    без авторизации. Здесь строка только разбирается и валидируется.
    """
    text = (raw or "").strip()
    if not text:
        return None
    if any(ch.isspace() or ord(ch) < 32 for ch in text):
        raise ProxyError(
            "Строка прокси не должна содержать пробелов. "
            "Ожидается один из форматов: http://ip:port:login:password, "
            "ip:port:login:password, http://login:password@ip:port, "
            "socks5://ip:port, socks5://login:password@ip:port."
        )

    scheme = "http"
    rest = text
    if "://" in text:
        scheme, _, rest = text.partition("://")
        scheme = scheme.strip().lower()
        if scheme not in SUPPORTED_SCHEMES:
            raise ProxyError(
                "Неизвестная схема прокси. "
                "Поддерживаются http, https, socks5 и socks5h."
            )
    rest = rest.strip().rstrip("/")

    if "@" in rest:
        creds, _, hostport = rest.rpartition("@")
        username, sep, password = creds.partition(":")
        if not sep:
            raise ProxyError(
                "В строке вида user@host:port не указан пароль. "
                "Ожидается http://login:password@ip:port."
            )
    elif rest.startswith("["):
        hostport = rest
        username = password = None
    else:
        parts = rest.split(":")
        if len(parts) == 2:
            hostport = rest
            username = password = None
        elif len(parts) >= 4:
            host, port, username = parts[0], parts[1], parts[2]
            password = ":".join(parts[3:])  # пароль может содержать двоеточие
            hostport = f"{host}:{port}"
        else:
            raise ProxyError(
                "Не удалось разобрать строку прокси. Допустимые форматы: "
                "http://ip:port:login:password, ip:port:login:password, "
                "http://login:password@ip:port, socks5://ip:port, "
                "socks5://ip:port:login:password, socks5://login:password@ip:port, "
                "либо пусто — без прокси."
            )

    host, sep, port_text = hostport.rpartition(":")
    if not sep or not host:
        raise ProxyError("Не указан адрес или порт прокси.")
    if host.startswith("["):
        try:
            if not host.endswith("]"):
                raise ValueError
            ipaddress.IPv6Address(host[1:-1])
        except ValueError:
            raise ProxyError("Некорректный IPv6-адрес прокси.") from None
    elif any(ch in host for ch in ' /\\@"[]:?#') or any(ch.isspace() for ch in host):
        raise ProxyError("Недопустимый адрес прокси.")
    try:
        port = int(port_text)
    except ValueError:
        raise ProxyError("Порт прокси должен быть числом.") from None
    if not 1 <= port <= 65535:
        raise ProxyError("Порт прокси вне диапазона 1–65535.")

    proxy: Dict[str, str] = {"server": f"{scheme}://{host}:{port}"}
    if username:
        proxy["username"] = username
        proxy["password"] = password or ""
    return proxy


def load_proxy(profile_dir: Path) -> Optional[Dict[str, str]]:
    """Читает proxy.json профиля. Повреждённый файл не перезаписывается."""
    path = profile_dir / PROXY_FILENAME
    if not path.exists():
        # Fail-closed: отсутствие файла НЕ означает «без прокси». Явный режим
        # без прокси — существующий proxy.json с пустым raw (так пишет мастер).
        # Отсутствующий файл — почти всегда потеря при синхронизации/
        # восстановлении/повреждении ФС, и незаметный переход на прямое
        # соединение при привязанном к прокси аккаунте недопустим.
        raise ConfigError(
            f"Настройки прокси: файл {path} не найден — запуск отменён. "
            "Профиль без прокси задаётся существующим proxy.json с пустым "
            "полем raw (как создаёт мастер), а не отсутствующим файлом; "
            "файл мог потеряться при синхронизации или восстановлении "
            "из бэкапа. Восстановите proxy.json или создайте профиль заново."
        )
    data = read_json_file(path, what="Настройки прокси")

    return parse_proxy_payload(data)


def parse_proxy_payload(data):
    """Общий разбор объекта из файла профиля и из ZIP."""
    raw = data.get("raw")
    if isinstance(raw, str) and raw.strip():
        # Строка в исходном виде — источник истины (её вводил пользователь).
        return parse_proxy(raw)

    server = data.get("server")
    if server is not None and not isinstance(server, str):
        raise ConfigError("Поле server должно быть строкой.")
    if any(data.get(key) is not None and not isinstance(data[key], str) for key in ("username", "password")):
        raise ConfigError("Реквизиты прокси должны быть строками.")
    if isinstance(raw, str) and not raw.strip() and (server is None or not str(server).strip()):
        # Профиль без прокси: raw и server пусты — это нормально.
        return None
    if not isinstance(server, str) or not server.strip():
        raise ConfigError(
            "Настройки прокси: в proxy.json нет поля «raw» или «server». "
            "Ожидается {\"raw\": \"http://ip:port:login:password\"}."
        )
    # Обратная совместимость: файл, записанный в формате Playwright.
    server = server.strip()
    if "://" not in server:
        server = "http://" + server
    username = data.get("username") or None
    password = data.get("password") or None
    rebuilt = f"{server}"
    if username:
        rebuilt = server.replace("://", f"://{username}:{password or ''}@", 1)
    return parse_proxy(rebuilt)


# --------------------------------------------------------------------------- #
# Имя профиля
# --------------------------------------------------------------------------- #
def validate_profile_name(name: str) -> str:
    """Проверяет имя папки профиля по правилам Windows. Возвращает имя без пробелов."""
    if not isinstance(name, str):
        raise ProfileNameError("Имя профиля должно быть строкой.")
    if name != name.strip():
        raise ProfileNameError("Имя профиля не может начинаться или заканчиваться пробелом.")
    cleaned = name.strip()
    if not cleaned:
        raise ProfileNameError("Имя профиля не может быть пустым.")
    if cleaned in (".", ".."):
        raise ProfileNameError("Имя профиля не может быть «.» или «..».")
    if len(cleaned) > 64:
        raise ProfileNameError("Имя профиля слишком длинное (максимум 64 символа).")
    bad = sorted({ch for ch in cleaned if ch in _FORBIDDEN_CHARS})
    if bad:
        raise ProfileNameError(
            "Имя профиля содержит недопустимые для Windows символы: "
            + " ".join(bad)
            + ". Запрещены \\ / : * ? \" < > |."
        )
    if "/" in cleaned or "\\" in cleaned:
        raise ProfileNameError("Имя профиля не может содержать разделители пути.")
    if _CONTROL_CHARS.search(cleaned):
        raise ProfileNameError("Имя профиля содержит управляющие символы.")
    if cleaned.endswith(".") or cleaned.endswith(" "):
        raise ProfileNameError("Имя профиля не может заканчиваться точкой или пробелом.")
    if cleaned.split(".")[0].upper() in _RESERVED_NAMES:
        raise ProfileNameError(
            f"«{cleaned}» — зарезервированное имя Windows (CON, PRN, AUX, NUL, COM1–COM9, "
            "LPT1–LPT9). Windows не позволит создать такую папку."
        )
    return cleaned


# --------------------------------------------------------------------------- #
# Блокировка профиля на уровне ОС
# --------------------------------------------------------------------------- #
class ProfileLock:
    """Эксклюзивная блокировка профиля: msvcrt.locking по файлу profile.session.lock.

    Файл остаётся на диске после аварийного завершения, но это безопасно:
    важна не его наличие, а возможность захватить байт блокировки.
    """

    def __init__(self, profile_dir: Path, logger: Optional[logging.Logger] = None) -> None:
        self.profile_dir = profile_dir
        self.path = profile_dir / SESSION_LOCK_NAME
        self.logger = logger
        self._fh = None
        self._lease = ExitStack()

    def acquire(self) -> None:
        root = self.profile_dir.parent.parent if self.profile_dir.parent.name.casefold() == "profiles" else ROOT
        try:
            self._lease.enter_context(project_lease(root))
            self._acquire_byte()
        except OSError as exc:
            self._lease.close()
            raise ProfileBusy(str(exc)) from exc
        except BaseException:
            self._lease.close()
            raise

    def _acquire_byte(self) -> None:
        if not self.profile_dir.is_dir():
            raise ProfileBusy("Папка профиля недоступна.")
        try:
            fh = open(self.path, "a+b")
        except OSError as exc:
            raise ProfileBusy(f"Не удалось открыть файл блокировки {self.path}: {exc}") from exc
        try:
            fh.seek(0, os.SEEK_END)
            if fh.tell() == 0:
                fh.write(b"\0")
                fh.flush()
            fh.seek(0)
            _lock_byte(fh)
        except OSError:
            fh.close()
            raise ProfileBusy(
                "Профиль уже запущен в другом окне.\n"
                f"Закройте его окно браузера и повторите запуск (блокировка: {self.path})."
            ) from None
        self._fh = fh
        if self.logger:
            self.logger.info("Блокировка профиля захвачена: %s", self.path)

    def release(self) -> None:
        if not self._fh:
            self._lease.close()
            return
        try:
            _unlock_byte(self._fh)
        except OSError:
            pass
        try:
            self._fh.close()
        finally:
            self._fh = None
            self._lease.close()


def _lock_byte(fh) -> None:
    if os.name == "nt":
        import msvcrt

        msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
    else:  # pragma: no cover - проект ориентирован на Windows
        import fcntl

        fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)


def _unlock_byte(fh) -> None:
    if os.name == "nt":
        import msvcrt

        fh.seek(0)
        msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)
    else:  # pragma: no cover
        import fcntl

        fcntl.flock(fh.fileno(), fcntl.LOCK_UN)


def check_browser_lock(profile_dir: Path, logger: Optional[logging.Logger] = None) -> None:
    """Проверяет parent.lock самого Firefox (запуск мимо launcher.py).

    Наличие файла ничего не значит — он остаётся после падения браузера.
    Значимо только то, удерживает ли его сейчас другой процесс.
    """
    parent_lock = profile_dir / BROWSER_DATA_DIRNAME / "parent.lock"
    if not parent_lock.exists():
        return
    try:
        fh = open(parent_lock, "r+b")
    except OSError:
        if logger:
            logger.warning("parent.lock удерживается другим процессом: %s", parent_lock)
        raise ProfileBusy(
            "Профиль уже запущен в другом окне (файл browser_data\\parent.lock занят).\n"
            "Закройте все окна этого профиля и повторите запуск."
        ) from None
    else:
        fh.close()
        if logger:
            logger.info("parent.lock свободен (остался от прошлого запуска) — продолжаем.")


