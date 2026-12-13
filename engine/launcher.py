"""Запуск одного профиля Camoufox в portable-режиме.

Порядок работы:
  1. определить папку профиля (аргумент "." из start.bat или имя из profiles/);
  2. захватить блокировку профиля (msvcrt) и проверить parent.lock браузера;
  3. прочитать config.json и proxy.json с понятными ошибками;
  4. применить portable-патчи (локальные пути camoufox, GeoIP, maxminddb);
  5. открыть persistent-контекст на browser_data/ профиля, взять существующую
     вкладку (browser.pages[0]) и открыть стартовую страницу;
  6. держать процесс, пока пользователь не закроет окно, и корректно закрыть
     контекст, чтобы куки записались в browser_data/.

Все секреты маскируются в консоли и в логе.
"""

from __future__ import annotations

import argparse
import sys
import time
from pathlib import Path
from typing import Any, Dict, List, Optional

if __package__ in (None, ""):
    # Запуск как `python engine\launcher.py` — добавляем корень проекта в sys.path,
    # чтобы работал `from engine import ...`.
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from engine import config as app_config  # noqa: E402
from engine import portable, proxy_checker, utils  # noqa: E402

# Дефолты и валидация конфигурации — единый engine/config.py (validate_config).
# Отдельного DEFAULT_CONFIG здесь больше нет: раньше дефолты launcher и мастера
# расходились (None vs windows/1366x768/en-US), а поля timezone не существовало в реализации.

_BUSY_MARKERS = (
    "user data directory is already in use",
    "processsingleton",
    "already in use",
    "target page, context or browser has been closed",
)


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


def _launch_kwargs(
    profile_dir: Path,
    config: Dict[str, Any],
    proxy: Optional[Dict[str, str]],
    browser_path: Optional[Path],
    geoip: bool,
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
    if proxy:
        kwargs["proxy"] = proxy
    if browser_path:
        kwargs["executable_path"] = str(browser_path)
    return kwargs


def _is_busy_error(exc: BaseException) -> bool:
    text = str(exc).lower()
    return any(marker in text for marker in _BUSY_MARKERS)


_GEOIP_ERROR_MARKERS = (
    "geoip",
    "maxmind",
    "mmdb",
    "geoip2",
    "geolocation",
    "ip-api",
    "ipify",
    "ipinfo",
)


def _is_geoip_error(exc: BaseException) -> bool:
    """Похоже ли исключение именно на сбой GeoIP-lookup (а не на любую ошибку запуска)."""
    text = str(exc).lower()
    return any(marker in text for marker in _GEOIP_ERROR_MARKERS)


def run(profile_arg: str, url_override: Optional[str] = None, close_after: int = 0) -> int:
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
    exit_code = 0
    exit_reason = "не запускался"

    try:
        try:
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
            lock.acquire()
        except utils.PortableError as exc:
            exit_code = 3
            exit_reason = f"ошибка подготовки: {exc}"
            print(f"[ОШИБКА] {exc}")
            logger.error("Остановка: %s", exc)
            return exit_code

        portable.install_runtime(logger)

        # Проверяем прокси ДО запуска браузера: недоступный прокси = стоп.
        # Без прокси проверяем прямое соединение (только предупреждение при сбое:
        # браузер может открывать локальные страницы и при отсутствии сети).
        check = proxy_checker.check_proxy(proxy, logger=logger)
        if check["ok"]:
            kind = "прямое соединение" if proxy is None else f"прокси {utils.mask_proxy(proxy)}"
            print(
                f"Сеть OK ({kind}): выходной IP {check['exit_ip']}, "
                f"задержка ipify {check['latency_ms']} мс, Pinterest HTTP {check['pinterest_status']}"
            )
            if check.get("warning"):
                print(f"[ВНИМАНИЕ] {check['warning']}")
        elif proxy:
            exit_code = 5
            exit_reason = f"проверка прокси провалена: {check['error']}"
            print(f"[ОШИБКА] Прокси недоступен: {utils.mask_proxy(proxy)}")
            print(f"          {check['error']}")
            print("          Запуск браузера отменён. Проверьте прокси: check_all_proxies.bat")
            logger.error("Проверка прокси провалена, запуск отменён: %s", check["error"])
            return exit_code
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
            return exit_code

        start_url = url_override or config["start_url"]
        from camoufox.sync_api import Camoufox  # импорт после применения патчей

        # Ручной enter/exit нужен из-за ретрая без GeoIP; выход симметричен
        # входу и всегда в finally ниже (флаг cm_entered).
        camoufox_cm = None
        context = None
        cm_entered = False
        try:
            try:
                camoufox_cm = Camoufox(**_launch_kwargs(profile_dir, config, proxy, browser_path, config["geoip"]))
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
                    logger.error("user_data_dir занят: %s", exc)
                    return exit_code
                # Ретрай без GeoIP — только при ошибке, похожей именно на GeoIP-lookup.
                # Прочие причины (библиотека, конфиг, процесс) всплывают как есть.
                if config["geoip"] and _is_geoip_error(exc):
                    logger.warning("Запуск с geoip=True не удался (%s) — повтор без GeoIP", exc)
                    print("[ВНИМАНИЕ] Не удалось определить геолокацию по IP (нет сети?) — "
                          "запускаю без GeoIP.")
                    camoufox_cm = Camoufox(
                        **_launch_kwargs(profile_dir, config, proxy, browser_path, False)
                    )
                    context = camoufox_cm.__enter__()
                    cm_entered = True
                else:
                    raise

            # persistent_context уже создаёт стартовую вкладку: new_page() давал
            # второе пустое окно, поэтому переиспользуем существующую.
            page = context.pages[0] if context.pages else context.new_page()
            logger.info("Открываю стартовую страницу: %s", start_url)
            try:
                if start_url != "about:blank":  # вкладка и так на about:blank
                    page.goto(start_url, wait_until="domcontentloaded", timeout=90000)
            except Exception as exc:
                logger.warning("Стартовая страница не открылась (%s) — окно остаётся открытым", exc)
                print(f"[ВНИМАНИЕ] Стартовая страница не открылась: {exc}")

            print(f"Профиль «{profile_dir.name}» запущен. Прокси: {utils.mask_proxy(proxy)}")
            print("Закройте окно браузера, чтобы завершить сессию и сохранить куки.")

            # Держим процесс, пока открыто хотя бы одно окно.
            exit_reason = "окно браузера закрыто пользователем"
            deadline = time.time() + close_after if close_after else None
            while True:
                try:
                    if not context.pages:
                        break
                    if deadline and time.time() >= deadline:
                        exit_reason = f"сработало автозакрытие (--close-after {close_after} c)"
                        logger.info(exit_reason)
                        break
                    context.pages[0].wait_for_timeout(1000)
                except Exception:
                    # Браузер закрыли — контекст уже не отвечает.
                    exit_reason = "контекст закрылся во время ожидания (окно закрыто)"
                    break
            logger.info(exit_reason)
        except utils.PortableError as exc:
            exit_code = 3
            exit_reason = f"ошибка профиля: {exc}"
            print(f"[ОШИБКА] {exc}")
            logger.error("Ошибка профиля: %s", exc)
        except KeyboardInterrupt:
            exit_reason = "прервано пользователем (Ctrl+C)"
            print("\nПрервано пользователем — закрываю профиль.")
            logger.info(exit_reason)
        except Exception as exc:
            exit_code = 1
            exit_reason = f"сбой запуска браузера: {exc}"
            print(f"[ОШИБКА] Не удалось запустить браузер: {utils.mask_text(str(exc))}")
            logger.error("Сбой запуска: %s", utils.mask_text(str(exc)))
            logger.error("Трассировка:", exc_info=exc)
        finally:
            if context is not None:
                try:
                    context.close()
                    logger.info("Контекст закрыт, куки сохранены в %s", profile_dir / utils.BROWSER_DATA_DIRNAME)
                except Exception as exc:
                    logger.warning("Контекст закрылся с ошибкой: %s", exc)
            if cm_entered and camoufox_cm is not None:
                try:
                    camoufox_cm.__exit__(None, None, None)
                except Exception as exc:
                    logger.warning("Контекстный менеджер закрылся с ошибкой: %s", exc)
    finally:
        lock.release()
        logger.info("Завершение работы профиля %s (код %s, причина: %s)", profile_dir.name, exit_code, exit_reason)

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
    return run(args.profile, args.url, args.close_after)


if __name__ == "__main__":
    sys.exit(main())
