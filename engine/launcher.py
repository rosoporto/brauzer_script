"""Запуск одного профиля Camoufox в portable-режиме.

Порядок работы:
  1. определить папку профиля (аргумент "." из start.bat или имя из profiles/);
  2. захватить блокировку профиля (msvcrt) и проверить parent.lock браузера;
  3. прочитать config.json и proxy.json с понятными ошибками;
  4. применить portable-патчи (локальные пути camoufox, GeoIP, maxminddb);
  4b. загрузить fingerprint.json профиля (мигрировать старый профиль один раз;
     повреждённый файл — стоп с кодом 3, без перезаписи);
  4c. для SOCKS5 с авторизацией поднять локальный SOCKS5-мост на 127.0.0.1
     (engine/socks_bridge.py), браузеру дать socks5://127.0.0.1:<порт>;
  5. открыть persistent-контекст на browser_data/ профиля, взять существующую
     вкладку (browser.pages[0]) и открыть стартовую страницу;
  6. держать процесс, пока пользователь не закроет окно, и корректно закрыть
     контекст, чтобы куки записались в browser_data/.

Все секреты маскируются в консоли и в логе.
"""

from __future__ import annotations

import argparse
import os
import re
import sys
import time
from pathlib import Path
from typing import Any, Dict, List, Optional

if __package__ in (None, ""):
    # Запуск как `python engine\launcher.py` — добавляем корень проекта в sys.path,
    # чтобы работал `from engine import ...`.
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from urllib.parse import urlparse  # noqa: E402

from engine import config as app_config  # noqa: E402
from engine import fingerprint_manager, portable, proxy_checker, utils  # noqa: E402
from engine.socks_bridge import LocalSocks5Bridge  # noqa: E402

# Дефолты и валидация конфигурации — единый engine/config.py (validate_config).
# Отдельного DEFAULT_CONFIG здесь больше нет: раньше дефолты launcher и мастера
# расходились (None vs windows/1366x768/en-US), а поля timezone не существовало в реализации.

_BUSY_MARKERS = (
    "user data directory is already in use",
    "processsingleton",
    "already in use",
    "target page, context or browser has been closed",
)


def _download_filename(name: str) -> str:
    """Use a safe Windows filename, never a path supplied by a website."""
    name = re.split(r"[/\\]", name)[-1]
    name = re.sub(r'[\x00-\x1f<>:"/\\|?*]', '_', name).strip(' .')[:180].rstrip(' .')
    if not name:
        return "download"
    if re.match(r"(?i)^(con|prn|aux|nul|com[1-9]|lpt[1-9])(?:\.|$)", name):
        name = "_" + name
    return name


def _save_download(download, destination: Path, logger) -> None:
    """Persist Playwright's temporary download before the context is closed."""
    target = None
    reserved = False
    try:
        destination.mkdir(parents=True, exist_ok=True)
        filename = _download_filename(download.suggested_filename)
        stem, suffix = os.path.splitext(filename)
        for number in range(10000):
            target = destination / (filename if number == 0 else f"{stem} ({number}){suffix}")
            try:
                fd = os.open(target, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
                os.close(fd)
                reserved = True
                break
            except FileExistsError:
                continue
        else:
            target = None
            raise OSError("Не удалось подобрать свободное имя файла")
        download.save_as(target)
        print(f"[ЗАГРУЗКА] Сохранено: {target}")
        logger.info("Файл загрузки сохранён")
    except Exception as exc:
        if reserved and target is not None:
            try:
                target.unlink(missing_ok=True)
            except OSError:
                pass
        print(f"[ОШИБКА] Не удалось сохранить загрузку ({type(exc).__name__}).")
        logger.error("Не удалось сохранить загрузку (%s)", type(exc).__name__)


def _load_config(profile_dir: Path, logger) -> Dict[str, Any]:
    path = profile_dir / utils.CONFIG_FILENAME
    if not path.exists():
        logger.warning("%s не найден — использую значения по умолчанию", path.name)
        data: Dict[str, Any] = {}
    else:
        data = utils.read_json_file(path, what="Конфигурация профиля")
    # Единые правила с мастером создания: та же валидация, что и при записи config.json.
    config = app_config.validate_config(data)
    if config.get("window") is not None:
        config["window"] = tuple(config["window"])
    return config


def _resolve_profile(arg: str) -> Path:
    candidate = Path(arg).expanduser()
    if arg in (".", "./", ".\\"):
        return Path.cwd().resolve()
    if candidate.exists():
        return candidate.resolve()
    # Имя профиля из profiles/
    named = utils.PROFILES_DIR / arg
    if named.exists():
        return named.resolve()
    raise utils.ConfigError(
        f"Профиль не найден: «{arg}». Ожидался путь к папке профиля "
        f"или имя из {utils.PROFILES_DIR}."
    )


def _is_socks_auth(proxy: Optional[Dict[str, str]]) -> bool:
    """SOCKS5/SOCKS5H с логином и паролем: браузеру нужен локальный мост."""
    if not proxy or not proxy.get("username"):
        return False
    scheme = proxy.get("server", "").split("://", 1)[0].lower()
    return scheme in ("socks5", "socks5h")


def _fit_profile_window(fp_config: Dict[str, Any], config: Dict[str, Any]):
    """Подогнать только окно в копии отпечатка; экран и файл профиля не менять."""
    adjusted = dict(fp_config)
    if config["headless"]:
        return adjusted, None
    try:
        from camoufox.utils import get_screen_cons, _physical_scale
        screen = get_screen_cons(False)
        if screen is None:
            return adjusted, None
        scale = _physical_scale(adjusted)
        if scale <= 0:
            return adjusted, None
        limits = (int(screen.max_width / scale) if screen.max_width else None,
                  int(screen.max_height / scale) if screen.max_height else None)
    except (ImportError, OSError, TypeError, ValueError, AttributeError):
        return adjusted, None
    changed = False
    for axis, limit in zip(("Width", "Height"), limits):
        outer_key, inner_key = "window.outer" + axis, "window.inner" + axis
        outer, inner = adjusted.get(outer_key), adjusted.get(inner_key)
        if not limit or not isinstance(outer, int) or isinstance(outer, bool) or outer <= limit:
            continue
        adjusted[outer_key] = limit
        if isinstance(inner, int) and not isinstance(inner, bool):
            adjusted[inner_key] = max(1, min(limit, inner - (outer - limit)))
        adjusted["window.screenX" if axis == "Width" else "window.screenY"] = 0
        changed = True
    if not changed:
        return adjusted, None
    width, height = adjusted.get("window.outerWidth"), adjusted.get("window.outerHeight")
    return adjusted, (width, height) if width and height else None


def _launch_kwargs(
    profile_dir: Path,
    config: Dict[str, Any],
    proxy: Optional[Dict[str, str]],
    browser_path: Optional[Path],
    geoip: bool,
    fp_config: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    kwargs: Dict[str, Any] = {
        "persistent_context": True,
        "user_data_dir": str(profile_dir / utils.BROWSER_DATA_DIRNAME),
        "humanize": config["humanize"],
        "headless": config["headless"],
        "geoip": geoip,
    }
    if config.get("os"):
        kwargs["os"] = config["os"]
    if config.get("window"):
        kwargs["window"] = config["window"]
    if config.get("locale"):
        kwargs["locale"] = config["locale"]
    if config.get("browser_geolocation") is not None:
        kwargs["firefox_user_prefs"] = {"geo.enabled": config["browser_geolocation"]}
    if fp_config:
        # Закреплённый аппаратный отпечаток: merge_into в Camoufox не
        # перезаписывает заданные ключи сгенерированным отпечатком хоста.
        effective_fp, actual_window = _fit_profile_window(fp_config, config)
        kwargs["config"] = effective_fp
        if actual_window:
            kwargs["window"] = actual_window
            print(f"[ВНИМАНИЕ] Окно уменьшено до {actual_window[0]}x{actual_window[1]} "
                  "под доступный размер экрана. Отпечаток в файле не изменён.")
        # Закреплённый отпечаток задаётся намеренно: без этого флага Camoufox
        # на каждый запуск пишет LeakWarning про ручные navigator/screen.
        kwargs["i_know_what_im_doing"] = True
    if proxy:
        kwargs["proxy"] = proxy
    if browser_path:
        kwargs["executable_path"] = str(browser_path)
    return kwargs


def _is_busy_error(exc: BaseException) -> bool:
    text = str(exc).lower()
    return any(marker in text for marker in _BUSY_MARKERS)


def _is_geoip_error(exc: BaseException) -> bool:
    from camoufox.exceptions import InvalidIP, NotInstalledGeoIPExtra, UnknownIPLocation

    return isinstance(exc, (InvalidIP, NotInstalledGeoIPExtra, UnknownIPLocation))


def _proxy_secrets(proxy: Optional[Dict[str, str]]) -> List[str]:
    return [proxy.get("password") or ""] if proxy else []


def _scrub(text: str, proxy: Optional[Dict[str, str]]) -> str:
    """Чистка любого текста перед консолью/логом с учётом пароля этого прокси."""
    return utils.scrub_secrets(str(text), _proxy_secrets(proxy))


_CONTEXT_CLOSED_MARKERS = (
    "target page, context or browser has been closed",
    "browser has been closed",
    "context has been closed",
    "page has been closed",
    "target closed",
)


def _is_context_closed_error(exc: BaseException) -> bool:
    """Похоже ли исключение ожидания на штатное закрытие окна пользователем.

    Playwright при закрытом окне говорит именно про closed target/context;
    прочие ошибки ожидания (потеря драйвера, крэш процесса) в «штатное
    закрытие» не маскируются и получают exit_code=1 в вызывающем коде.
    """
    text = str(exc).lower()
    return any(marker in text for marker in _CONTEXT_CLOSED_MARKERS)


def _choose_geolocation(profile_dir: Path, config: Dict[str, Any]) -> None:
    current = config.get("browser_geolocation")
    label = {True: "включена", False: "отключена", None: "настройка браузера"}[current]
    print(f"Геолокация браузера: {label}.  Enter — оставить, 1 — включить, 2 — отключить.")
    while True:
        try:
            answer = input("Выбор: ").strip()
        except EOFError:
            return
        if not answer:
            return
        if answer in ("1", "2"):
            value = answer == "1"
            path = profile_dir / utils.CONFIG_FILENAME
            data = utils.read_json_file(path, what="Конфигурация профиля") if path.exists() else {}
            data["browser_geolocation"] = value
            app_config.validate_config(data)
            utils.atomic_write_json(path, data)
            config["browser_geolocation"] = value
            return
        print("Введите 1, 2 или нажмите Enter.")


def run(profile_arg: str, url_override: Optional[str] = None, close_after: int = 0, choose_geolocation: bool = False) -> int:
    try:
        profile_dir = _resolve_profile(profile_arg)
    except utils.PortableError as exc:
        print(f"[ОШИБКА] {exc}")
        return 2
    if not profile_dir.is_dir():
        print(f"[ОШИБКА] Папка профиля не найдена: {profile_dir}")
        return 2

    logger = utils.setup_logging(profile_dir.name)
    lock = utils.ProfileLock(profile_dir, logger)
    exit_code = 1
    exit_reason = "подготовка не завершена"
    proxy: Optional[Dict[str, str]] = None

    def execute():
        nonlocal exit_code, exit_reason, proxy
        try:
            lock.acquire()
            config = _load_config(profile_dir, logger)
            proxy = utils.load_proxy(profile_dir)
            logger.info("Прокси: %s", utils.mask_proxy(proxy))
            logger.info(
                "Конфигурация: os=%s, window=%s, locale=%s, geoip=%s, humanize=%s",
                config.get("os"),
                config.get("window"),
                config.get("locale"),
                config["geoip"],
                config["humanize"],
            )
            utils.check_browser_lock(profile_dir, logger)
            if choose_geolocation:
                _choose_geolocation(profile_dir, config)
        except (utils.PortableError, OSError) as exc:
            exit_code = 3
            exit_reason = f"ошибка подготовки: {exc}"
            print(f"[ОШИБКА] {exc}")
            logger.error("Остановка: %s", exc)
            return

        portable.install_runtime(logger)

        # При обычном запуске отпечаток можно только прочитать.
        try:
            fp_config = fingerprint_manager.load_profile_fingerprint(profile_dir)
        except fingerprint_manager.FingerprintError as exc:
            exit_code = 3
            exit_reason = f"ошибка отпечатка профиля: {exc}"
            print(f"[ОШИБКА] {exc}")
            logger.error("Остановка по отпечатку: %s", exc)
            return
        logger.info(
            "Отпечаток: экран %sx%s, CPU %s ядер, GPU %s",
            fp_config.get("screen.width"),
            fp_config.get("screen.height"),
            fp_config.get("navigator.hardwareConcurrency"),
            fp_config.get("webGl:renderer", "unknown"),
        )

        # Проверяем прокси ДО запуска браузера: недоступный прокси = стоп.
        # Без прокси проверяем прямое соединение (только предупреждение при сбое:
        # браузер может открывать локальные страницы и при отсутствии сети).
        print(f"Язык браузера: {config.get('locale') or 'определяется автоматически'}.")
        if not config["geoip"]:
            print("[ВНИМАНИЕ] Подстройка GeoIP отключена.")
        check = proxy_checker.check_proxy(proxy, logger=logger)
        if check["ok"]:
            kind = "прямое соединение" if proxy is None else f"прокси {utils.mask_proxy(proxy)}"
            network_status = "Pinterest не подтверждён" if check.get("warning") else "Сеть OK"
            print(
                f"{network_status} ({kind}): выходной IP {check['exit_ip']}, "
                f"задержка ipify {check['latency_ms']} мс, Pinterest HTTP {check['pinterest_status'] or 'нет ответа'}"
            )
            if check.get("warning"):
                print(f"[ВНИМАНИЕ] {check['warning']}")
            if config["geoip"]:
                try:
                    from camoufox.geolocation import get_geolocation
                    geo = get_geolocation(check["exit_ip"])
                    print(f"По базе GeoIP: страна {geo.locale.region}, часовой пояс {geo.timezone}.")
                    print("Браузер повторно определит IP при запуске; данные могут измениться.")
                except Exception:
                    print("[ВНИМАНИЕ] Геолокацию IP предварительно определить не удалось.")
        elif proxy:
            exit_code = 5
            exit_reason = f"проверка прокси провалена: {check['error']}"
            print(f"[ОШИБКА] Прокси недоступен: {utils.mask_proxy(proxy)}")
            print(f"          {check['error']}")
            print("          Запуск браузера отменён. Проверьте прокси: check_all_proxies.bat")
            logger.error("Проверка прокси провалена, запуск отменён: %s", check["error"])
            return
        else:
            print(f"[ВНИМАНИЕ] Прямое соединение не отвечает: {check['error']}")
            print("           Продолжаю запуск без проверки сети.")
            logger.warning("Прямое соединение недоступно (%s) — продолжаем", check["error"])

        browser_path = portable.find_browser()
        if not browser_path:
            exit_code = 4
            exit_reason = "браузер Camoufox не найден в camoufox_bin"
            print(
                "[ОШИБКА] Браузер Camoufox не найден в camoufox_bin\\browsers.\n"
                "Запустите setup_portable.bat (при наличии интернета) — он скачает браузер\n"
                "внутрь проекта."
            )
            logger.error("camoufox.exe отсутствует в %s", utils.CAMOUFOX_BIN)
            return

        start_url = url_override or config["start_url"]
        from camoufox.sync_api import Camoufox  # импорт после применения патчей

        # Ручной enter/exit нужен из-за ретрая без GeoIP; выход симметричен
        # входу и всегда в finally ниже (флаг cm_entered).
        camoufox_cm = None
        context = None
        cm_entered = False
        bridge = None
        browser_proxy = proxy
        if _is_socks_auth(proxy):
            # Firefox не умеет SOCKS5 с авторизацией: локальный мост на
            # 127.0.0.1:<динамический порт> авторизуется на внешнем прокси сам.
            # Остановится в finally ниже при любом завершении запуска.
            remote = urlparse(proxy["server"])
            bridge = LocalSocks5Bridge(
                remote.hostname or "",
                remote.port or 0,
                proxy.get("username") or "",
                proxy.get("password") or "",
            )
            try:
                browser_proxy = {"server": bridge.start()}
            except Exception as exc:
                try:
                    bridge.stop()
                except Exception as stop_error:
                    logger.error("Ошибка остановки моста (%s)", type(stop_error).__name__)
                bridge = None
                exit_code = 3
                exit_reason = f"не удалось поднять локальный SOCKS5-мост: {type(exc).__name__}"
                print(f"[ОШИБКА] Не удалось поднять локальный SOCKS5-мост: {type(exc).__name__}")
                logger.error("SOCKS5-мост не запустился: %s", type(exc).__name__)
                return
        try:
            try:
                camoufox_cm = Camoufox(**_launch_kwargs(profile_dir, config, browser_proxy, browser_path, config["geoip"], fp_config=fp_config))
                context = camoufox_cm.__enter__()
                cm_entered = True
            except Exception as exc:
                if _is_busy_error(exc) and "user data directory" in str(exc).lower():
                    exit_code = 3
                    exit_reason = "профиль уже запущен в другом окне"
                    print(
                        "[ОШИБКА] Профиль уже запущен в другом окне.\n"
                        "Закройте окно браузера этого профиля и попробуйте снова."
                    )
                    logger.error("user_data_dir занят")
                    return
                # Ретрай без GeoIP — только при ошибке, похожей именно на GeoIP-lookup.
                # Прочие причины (библиотека, конфиг, процесс) всплывают как есть.
                if config["geoip"] and _is_geoip_error(exc):
                    logger.warning("Запуск с geoip=True не удался (%s) — повтор без GeoIP", type(exc).__name__)
                    print("[ВНИМАНИЕ] Не удалось определить геолокацию по IP (нет сети?) — "
                          "запускаю без GeoIP.")
                    camoufox_cm = Camoufox(
                        **_launch_kwargs(profile_dir, config, browser_proxy, browser_path, False, fp_config=fp_config)
                    )
                    context = camoufox_cm.__enter__()
                    cm_entered = True
                else:
                    raise

            crashed = False
            context_closed = False

            def on_crash(*args):
                nonlocal crashed
                crashed = True

            def on_close(*args):
                nonlocal context_closed
                context_closed = True

            def watch_page(open_page):
                open_page.on("crash", on_crash)
                open_page.on("download", lambda download: _save_download(
                    download, utils.ROOT / "download" / _download_filename(profile_dir.name), logger
                ))

            for open_page in context.pages:
                watch_page(open_page)
            context.on("page", watch_page)
            context.on("close", on_close)

            # persistent_context уже создаёт стартовую вкладку: new_page() давал
            # второе пустое окно, поэтому переиспользуем существующую.
            page = context.pages[0] if context.pages else context.new_page()
            logger.info("Открываю стартовую страницу")
            try:
                if start_url != "about:blank":  # вкладка и так на about:blank
                    page.goto(start_url, wait_until="domcontentloaded", timeout=90000)
            except Exception as exc:
                logger.warning("Стартовая страница не открылась (%s)", type(exc).__name__)
                print("[ВНИМАНИЕ] Стартовая страница не открылась.")

            if crashed:
                raise RuntimeError("Вкладка аварийно завершилась при открытии стартовой страницы.")
            if context_closed:
                raise RuntimeError("Браузер закрылся при открытии стартовой страницы.")
            print(f"Профиль «{profile_dir.name}» запущен. Прокси: {utils.mask_proxy(proxy)}")
            print(f"Загрузки сохраняются в: {utils.ROOT / 'download' / _download_filename(profile_dir.name)}")
            print("Закройте окно браузера, чтобы завершить сессию и сохранить куки.")

            # Держим процесс, пока открыто хотя бы одно окно.
            exit_code = 0
            exit_reason = "контекст закрыт, причина неизвестна"
            deadline = time.monotonic() + close_after if close_after else None
            while True:
                try:
                    if crashed or context_closed or not context.pages:
                        break
                    if deadline and time.monotonic() >= deadline:
                        exit_reason = f"сработало автозакрытие (--close-after {close_after} c)"
                        logger.info(exit_reason)
                        break
                    watched = context.pages[0]
                    watched.wait_for_timeout(1000)
                except Exception as exc:
                    if _is_context_closed_error(exc):
                        if not context_closed and watched not in context.pages and context.pages:
                            continue
                        exit_reason = "контекст закрыт, причина неизвестна"
                    else:
                        exit_code = 1
                        exit_reason = (
                            "контекст браузера завершился с ошибкой во время "
                            f"ожидания: {_scrub(str(exc), proxy)}"
                        )
                        logger.error(exit_reason)
                    break
            if crashed:
                exit_code = 1
                exit_reason = "аварийное завершение вкладки"
            if exit_code:
                print(f"[ОШИБКА] Работа профиля прервана: {exit_reason}.")
            logger.info(exit_reason)
        except utils.PortableError as exc:
            exit_code = 3
            exit_reason = f"ошибка профиля: {_scrub(str(exc), proxy)}"
            print(f"[ОШИБКА] {_scrub(str(exc), proxy)}")
            logger.error("Ошибка профиля: %s", _scrub(str(exc), proxy))
        except KeyboardInterrupt:
            exit_code = 0
            exit_reason = "прервано пользователем (Ctrl+C)"
            print("\nПрервано пользователем — закрываю профиль.")
            logger.info(exit_reason)
        except Exception as exc:
            exit_code = 1
            exit_reason = f"сбой запуска браузера: {_scrub(str(exc), proxy)}"
            print(f"[ОШИБКА] Не удалось запустить браузер: {_scrub(str(exc), proxy)}")
            logger.error("Сбой запуска: %s", _scrub(str(exc), proxy))
            logger.error(
                "Трассировка:\n%s", utils.masked_traceback(exc, _proxy_secrets(proxy))
            )
        finally:
            if cm_entered and camoufox_cm is not None:
                try:
                    camoufox_cm.__exit__(None, None, None)
                except Exception as exc:
                    if not _is_context_closed_error(exc):
                        exit_code = exit_code or 1
                        exit_reason += "; ошибка закрытия контекста"
                        logger.warning("%s (%s)", exit_reason, type(exc).__name__)
            if bridge is not None:
                try:
                    bridge.stop()
                except Exception as exc:  # остановка моста не должна ронять завершение
                    exit_code = exit_code or 1
                    exit_reason += "; ошибка остановки локального моста"
                    logger.error("%s (%s)", exit_reason, type(exc).__name__)
                bridge = None

    try:
        execute()
    except Exception as exc:
        exit_code = 1
        exit_reason = f"сбой подготовки ({type(exc).__name__})"
        logger.error(exit_reason)
        print(f"[ОШИБКА] {exit_reason}")
    finally:
        try:
            lock.release()
        except OSError:
            exit_code = exit_code or 1
            exit_reason += "; ошибка освобождения блокировки"
        logger.info(
            "Завершение работы профиля %s (код %s, причина: %s)",
            profile_dir.name,
            exit_code,
            _scrub(exit_reason, proxy),
        )

    return exit_code

def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        description="Запуск профиля Camoufox в portable-режиме.",
        epilog="Пример: python engine\\launcher.py profiles\\acc_01",
    )
    parser.add_argument(
        "profile",
        nargs="?",
        default=".",
        help="Папка профиля (по умолчанию текущая — так вызывает start.bat) или имя из profiles/",
    )
    parser.add_argument("--url", help="Открыть другой URL вместо start_url из config.json")
    parser.add_argument(
        "--close-after",
        type=int,
        default=0,
        metavar="СЕК",
        help="Автоматически закрыть окно через N секунд (для проверок и отладки)",
    )
    args = parser.parse_args(argv)
    if args.close_after < 0:
        parser.error("--close-after не может быть отрицательным")
    return run(args.profile, args.url, args.close_after,
               choose_geolocation=bool(sys.stdin.isatty() and not args.close_after))


if __name__ == "__main__":
    sys.exit(main())
