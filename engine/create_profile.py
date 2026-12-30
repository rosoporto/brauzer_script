"""Мастер создания профиля: папка, proxy.json, config.json, start.bat.

Запуск интерактивно:      create_profile.bat
Запуск без вопросов:      python engine\\create_profile.py --name acc_01 --proxy "http://1.2.3.4:8000:user:pass" --yes
"""

from __future__ import annotations

import argparse
import os
import shutil
import sys
import tempfile
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from engine import config as app_config  # noqa: E402
from engine import utils  # noqa: E402

START_BAT_TEMPLATE = """@echo off
chcp 65001 > nul
cd /d "%~dp0" || exit /b 1
"..\\..\\python\\python.exe" "..\\..\\engine\\launcher.py" "."
if errorlevel 1 pause
"""

PROXY_HELP = (
    "Форматы прокси:\n"
    "  http://ip:port:login:password\n"
    "  ip:port:login:password\n"
    "  http://login:password@ip:port\n"
    "  socks5://ip:port            (без авторизации)\n"
    "  socks5://ip:port:login:password\n"
    "  socks5://login:password@ip:port\n"
    "  пустая строка               (без прокси)"
)


TODO_TEMPLATE = """# Аккаунт Pinterest — чек-лист запуска

Профиль: {name}
Создан: {created_at}

Отмечайте этапы по мере выполнения: `- [x]`. Сводный прогресс по всем
аккаунтам показывает `status.bat`.

## Этапы

- [ ] 1. Прокси настроен и проверен (`check_all_proxies.bat` — OK)
- [ ] 2. Выполнен вход в Pinterest (сессия хранится в `browser_data/`)
- [ ] 3. Оформление профиля (аватар, имя, описание, ссылка)
- [ ] 4. Прогрев аккаунта (просмотры, сохранения, подписки — без спама)
- [ ] 5. Созданы доски под тематику аккаунта
- [ ] 6. Готов к постингу (первые пины опубликованы, очередь настроена)

## Заметки

- Прокси: {proxy_note}
- Действия и даты:
  - 
"""


def make_todo_text(name: str, proxy_raw: str) -> str:
    return TODO_TEMPLATE.format(
        name=name,
        created_at=datetime.now().isoformat(timespec="seconds"),
        proxy_note="без прокси (прямое соединение)" if not (proxy_raw or "").strip() else "задан в proxy.json",
    )


def _generate_profile_fingerprint(profile_dir: Path, config: Dict[str, Any]) -> Dict[str, Any]:
    """Генерирует fingerprint.json профиля по его config.json (ОС и окно).

    Требует portable-runtime (патчи путей camoufox и подготовка fpgen-модели).
    Вызывается внутри транзакционной сборки профиля: при ошибке временный
    каталог удаляется целиком, незавершённого профиля не остаётся.
    """
    from engine import fingerprint_manager, portable

    portable.install_runtime()
    return fingerprint_manager.save_profile_fingerprint(
        profile_dir,
        target_os=config.get("os") or "windows",
        window_size=config.get("window") or "1920x1080",
    )


def _default_config() -> Dict[str, Any]:
    config = app_config.default_config()
    config["created_at"] = datetime.now().isoformat(timespec="seconds")
    return config


def _ask(prompt: str, default: str = "") -> str:
    suffix = f" [{default}]" if default else ""
    try:
        answer = input(f"{prompt}{suffix}: ").strip()
    except EOFError:
        answer = ""
    return answer or default


def _ask_yes_no(prompt: str, default: bool = True) -> bool:
    hint = "Y/n" if default else "y/N"
    answer = _ask(f"{prompt} ({hint})").lower()
    if not answer:
        return default
    return answer in ("y", "yes", "д", "да")


def _suggest_locale(proxy_raw: str):
    """Определяет страну через прокси и локальную базу Camoufox, без прямого обхода."""
    if not proxy_raw:
        return None, None
    try:
        import ipaddress
        import requests
        from engine import portable, proxy_checker

        proxy = utils.parse_proxy(proxy_raw)
        with requests.Session() as session:
            session.trust_env = False
            response = session.get(proxy_checker.IP_URL, proxies=proxy_checker._requests_proxies(proxy),
                                   timeout=proxy_checker.DEFAULT_TIMEOUT)
            response.raise_for_status()
            ip = str(ipaddress.ip_address(response.text.strip()))
        portable.install_runtime()
        from camoufox.geolocation import get_geolocation
        geo = get_geolocation(ip)
        country = geo.locale.region
        return country, {"RU": "ru-RU", "LV": "lv-LV"}.get(country)
    except Exception:
        # Не выводить текст исключения, который может содержать реквизиты прокси.
        return None, None


def _select_locale(proxy_raw: str) -> str:
    country, suggested = _suggest_locale(proxy_raw)
    if country:
        print(f"Страна выходного IP по базе GeoIP: {country}.")
    else:
        print("Страна выходного IP не определена. Выберите язык вручную.")
    choices = {"1": "ru-RU", "2": "lv-LV", "3": "en-US", "4": "en-GB"}
    print("Язык браузера: 1 — русский (ru-RU), 2 — латышский (lv-LV), "
          "3 — английский США (en-US), 4 — английский Великобритании (en-GB).")
    default = next((key for key, value in choices.items() if value == suggested), "")
    while True:
        suffix = f" [{default}]" if default else ""
        try:
            answer = input(f"Выберите язык{suffix}: ").strip()
        except EOFError:
            raise utils.ConfigError("Язык не выбран. Повторите создание профиля.") from None
        answer = answer or default
        if answer in choices:
            return choices[answer]
        print("Введите номер от 1 до 4.")


def create_profile(
    name: str,
    proxy_raw: str,
    *,
    config_overrides: Optional[Dict[str, Any]] = None,
    log: Optional[list] = None,
    make_fingerprint: bool = True,
) -> Path:
    """Создаёт профиль. Возвращает путь к папке профиля."""
    with utils.project_lease(utils.PROFILES_DIR.parent):
        return _create_profile(name, proxy_raw, config_overrides, log, make_fingerprint)


def _create_profile(name, proxy_raw, config_overrides, log, make_fingerprint):
    messages: List[str] = log if log is not None else []

    profile_name = utils.validate_profile_name(name)
    profile_dir = utils.PROFILES_DIR / profile_name
    if profile_dir.exists():
        raise utils.ProfileNameError(
            f"Профиль «{profile_name}» уже существует: {profile_dir}. "
            "Выберите другое имя или удалите папку вручную."
        )

    proxy = utils.parse_proxy(proxy_raw)  # валидация до создания файлов
    config = _default_config()
    if config_overrides:
        config.update({k: v for k, v in config_overrides.items() if v is not None})
    # Валидация ДО создания любых файлов: мастер не должен записывать
    # конфигурацию, которую затем отклонит launcher (ревью 2.8).
    config = app_config.validate_config(config)

    # Транзакционная сборка (ревью 2.9): всё пишется во временный каталог
    # внутри profiles\, в финал уходит одним rename. При любой ошибке
    # временный каталог удаляется — незавершённого профиля не остаётся,
    # и создание можно повторить с тем же именем без ручной уборки.
    utils.PROFILES_DIR.mkdir(parents=True, exist_ok=True)
    # A sibling of profiles/ stays invisible to status, checker and backup.
    tmp_dir = Path(tempfile.mkdtemp(prefix=".profile-build-", dir=utils.PROFILES_DIR.parent))
    try:
        (tmp_dir / utils.BROWSER_DATA_DIRNAME).mkdir(parents=True)

        # proxy.json — хранится исходная строка и разобранный вид
        proxy_payload: Dict[str, Any] = {"raw": (proxy_raw or "").strip()}
        if proxy:
            proxy_payload["server"] = proxy["server"]
            proxy_payload["username"] = proxy.get("username", "")
            proxy_payload["password"] = proxy.get("password", "")
        else:
            proxy_payload["server"] = ""
        utils.atomic_write_json(tmp_dir / utils.PROXY_FILENAME, proxy_payload)

        # config.json — зафиксированные параметры запуска
        utils.atomic_write_json(tmp_dir / utils.CONFIG_FILENAME, config)

        # fingerprint.json — переносимый аппаратный отпечаток под целевую ОС
        # и окно из config.json (генерируется до rename: профиль сразу
        # появляется в profiles/ с отпечатком, миграция при запуске не нужна)
        if make_fingerprint:
            _generate_profile_fingerprint(tmp_dir, config)

        # start.bat — запуск в один клик
        start_bat = tmp_dir / utils.START_BAT_NAME
        start_bat.write_text(START_BAT_TEMPLATE, encoding="utf-8", newline="\r\n")

        # todo.md — чек-лист запуска аккаунта
        (tmp_dir / "todo.md").write_text(
            make_todo_text(profile_name, proxy_raw), encoding="utf-8", newline="\n"
        )

        tmp_dir.rename(profile_dir)
    except BaseException:
        shutil.rmtree(tmp_dir, ignore_errors=True)
        raise
    if make_fingerprint:
        messages.append(f"Отпечаток: {profile_dir / utils.FINGERPRINT_FILENAME}")
    messages.append(f"Чек-лист: {profile_dir / 'todo.md'}")

    messages.append(f"Профиль создан: {profile_dir}")
    messages.append(f"Прокси: {utils.mask_proxy(proxy)}")
    return profile_dir


def _print_security_warning() -> None:
    print()
    print("ВАЖНО О БЕЗОПАСНОСТИ")
    print("  Папка profiles\\ содержит активные сессии аккаунтов и пароли прокси")
    print("  в открытом виде (proxy.json). При переносе на флешке или в облако")
    print("  упаковывайте её в шифрованный архив, например 7-Zip с паролем:")
    print('    7z a -p -mhe=on profile_backup.7z profiles\\')
    print("  Никому не передавайте папку профиля: вход в аккаунт уже выполнен.")
    print()


def _interactive() -> int:
    print("Создание нового профиля Camoufox")
    print("=" * 60)
    name = ""
    while True:
        name = _ask("Имя профиля (папка в profiles, латиницей, без пробелов)")
        try:
            name = utils.validate_profile_name(name)
        except utils.ProfileNameError as exc:
            print(f"  [!] {exc}")
            continue
        if (utils.PROFILES_DIR / name).exists():
            print(f"  [!] Профиль «{name}» уже существует — выберите другое имя.")
            continue
        break

    print()
    print(PROXY_HELP)
    print()
    proxy_raw = ""
    while True:
        proxy_raw = _ask("Прокси (Enter — без прокси)", "")
        try:
            utils.parse_proxy(proxy_raw)
        except utils.ProxyError as exc:
            print(f"  [!] {exc}")
            continue
        break

    print()
    os_name = _ask("Целевая ОС для отпечатка (windows/macos/linux)", "windows").lower()
    if os_name not in ("windows", "macos", "linux"):
        print("  [!] Неизвестная ОС — использую windows.")
        os_name = "windows"
    default_width, default_height = app_config.default_config()["window"]
    default_window = f"{default_width}x{default_height}"
    window = _ask("Размер окна", default_window)
    try:
        width, height = (int(part) for part in window.lower().split("x", 1))
        if not (
            app_config.WINDOW_MIN <= width <= app_config.WINDOW_MAX
            and app_config.WINDOW_MIN <= height <= app_config.WINDOW_MAX
        ):
            raise ValueError("window out of range")
    except ValueError:
        print(f"  [!] Не разобрал размер окна или он вне диапазона 320–7680 — использую {default_window}.")
        width, height = default_width, default_height
    try:
        locale = _select_locale(proxy_raw)
    except utils.ConfigError as exc:
        print(f"[ОШИБКА] {exc}")
        return 1
    geolocation = _ask_yes_no("Разрешить геолокацию браузера? (нет — сайты не получат координаты)", True)
    while True:
        try:
            group = app_config.normalize_group(_ask("Группа профиля (Enter — без группы)"))
            break
        except utils.ConfigError as exc:
            print(f"[ОШИБКА] {exc}")
    start_url = _ask("Стартовая страница", "https://pinterest.com")
    if not start_url.startswith(("http://", "https://")):
        print("  [!] Стартовая страница должна начинаться с http:// или https:// — использую https://pinterest.com.")
        start_url = "https://pinterest.com"

    overrides = {
        "os": os_name,
        "window": [width, height],
        "locale": locale,
        "browser_geolocation": geolocation,
        "group": group,
        "start_url": start_url,
    }
    try:
        profile_dir = create_profile(name, proxy_raw, config_overrides=overrides)
    except (utils.PortableError, OSError) as exc:
        print(f"[ОШИБКА] {exc}")
        return 1

    print()
    print(f"Готово: {profile_dir}")
    print(f"Запуск: {profile_dir / utils.START_BAT_NAME}")
    _print_security_warning()
    return 0


def _regenerate_fingerprint(profile_arg: str, *, migrate: bool = False) -> int:
    """--regenerate-fp: перегенерировать fingerprint.json существующего профиля.

    Профиль можно задать путём или именем из profiles/. Существующий (даже
    повреждённый) fingerprint.json перезаписывается атомарно — в этом смысл
    команды. ОС и окно берутся из config.json профиля.
    """
    candidate = Path(profile_arg).expanduser()
    profile_dir = candidate if candidate.exists() else utils.PROFILES_DIR / profile_arg
    if not profile_dir.is_dir():
        print(f"[ОШИБКА] Профиль не найден: {profile_arg}")
        return 2
    config_path = profile_dir / utils.CONFIG_FILENAME
    if migrate:
        from engine import fingerprint_manager, portable
        try:
            portable.install_runtime()
            fingerprint_manager.load_or_migrate_fingerprint(profile_dir)
        except (utils.PortableError, OSError) as exc:
            print(f"[ОШИБКА] {exc}")
            return 1
        print("Миграция завершена.")
        return 0
    lock = utils.ProfileLock(profile_dir)
    try:
        lock.acquire()
        utils.check_browser_lock(profile_dir)
        data = utils.read_json_file(config_path, what="Конфигурация профиля") if config_path.exists() else {}
        config = app_config.validate_config(data)
        fp_config = _generate_profile_fingerprint(profile_dir, config)
    except (utils.PortableError, OSError) as exc:
        print(f"[ОШИБКА] {exc}")
        return 1
    except Exception as exc:  # генерация fpgen/camoufox — показываем как ошибку команды
        print(f"[ОШИБКА] Не удалось перегенерировать отпечаток: {exc}")
        return 1
    finally:
        lock.release()
    print(f"Отпечаток перегенерирован: {profile_dir / utils.FINGERPRINT_FILENAME}")
    print(
        f"OS={config.get('os')}, окно={config.get('window')}, "
        f"GPU: {fp_config.get('webGl:renderer', 'unknown')}"
    )
    return 0


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Создание профиля Camoufox.")
    parser.add_argument("--name", help="Имя профиля (папка в profiles/)")
    parser.add_argument("--proxy", default="", help="Строка прокси; пусто — без прокси")
    parser.add_argument("--os", dest="os_name", choices=["windows", "macos", "linux"])
    parser.add_argument("--window", help="Размер окна, например 1366x768")
    parser.add_argument("--locale", help="Локаль, например en-US")
    parser.add_argument("--group", help="Группа профиля")
    parser.add_argument("--url", help="Стартовая страница")
    parser.add_argument("--headless", action="store_true", help="Запускать без окна")
    parser.add_argument("--no-geoip", action="store_true", help="Не подстраивать локаль/таймзону по IP")
    parser.add_argument("--yes", action="store_true", help="Без подтверждения и предупреждений")
    actions = parser.add_mutually_exclusive_group()
    actions.add_argument("--migrate-fp", metavar="ПРОФИЛЬ", help="Явно мигрировать старый профиль версии 1")
    actions.add_argument(
        "--regenerate-fp",
        metavar="ПРОФИЛЬ",
        help="Перегенерировать fingerprint.json существующего профиля "
        "(путь к папке или имя из profiles/) и выйти",
    )
    args = parser.parse_args(argv)

    if args.migrate_fp is not None:
        return _regenerate_fingerprint(args.migrate_fp, migrate=True)
    if args.regenerate_fp is not None:
        return _regenerate_fingerprint(args.regenerate_fp)

    if not args.name:
        return _interactive()

    overrides: Dict[str, Any] = {
        "os": args.os_name,
        "locale": args.locale,
        "group": args.group,
        "start_url": args.url,
    }
    if args.window:
        try:
            width, height = (int(part) for part in args.window.lower().split("x", 1))
            if not (
                app_config.WINDOW_MIN <= width <= app_config.WINDOW_MAX
                and app_config.WINDOW_MIN <= height <= app_config.WINDOW_MAX
            ):
                raise ValueError("window out of range")
            overrides["window"] = [width, height]
        except ValueError:
            print("[ОШИБКА] --window ожидает ШИРИНАxВЫСОТА в диапазоне 320–7680, например 1366x768.")
            return 2
    if args.headless:
        overrides["headless"] = True
    if args.no_geoip:
        overrides["geoip"] = False

    try:
        profile_dir = create_profile(args.name, args.proxy, config_overrides=overrides)
    except utils.ProxyError as exc:
        print(f"[ОШИБКА ПРОКСИ] {exc}")
        return 3
    except (utils.PortableError, OSError) as exc:
        print(f"[ОШИБКА] {exc}")
        return 1

    print(f"Профиль создан: {profile_dir}")
    print(f"Запуск: {profile_dir / utils.START_BAT_NAME}")
    if not args.yes:
        _print_security_warning()
    return 0


if __name__ == "__main__":
    sys.exit(main())
