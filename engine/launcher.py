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

from engine import portable, proxy_checker, utils  # noqa: E402

DEFAULT_CONFIG: Dict[str, Any] = {
    "version": 1,
    "os": None,          # None — браузер сообщает Windows хоста
    "window": None,      # [ширина, высота]; None — размер окна по умолчанию
    "locale": None,      # например "en-US"; None — из GeoIP/системы
    "timezone": None,    # закрепляется в config.json при первом запуске
    "humanize": True,
    "geoip": True,
    "headless": False,
    "start_url": "https://pinterest.com",
}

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
        return dict(DEFAULT_CONFIG)
    data = utils.read_json_file(path, what="Конфигурация профиля")
    config = dict(DEFAULT_CONFIG)
    config.update(data)

    window = config.get("window")
    if window is not None:
        if (
            not isinstance(window, (list, tuple))
            or len(window) != 2
            or not all(isinstance(v, int) and 320 <= v <= 7680 for v in window)
        ):
            raise utils.ConfigError(
                "Конфигурация профиля: поле «window» должно быть [ширина, высота] "
                "целыми числами в диапазоне 320–7680."
            )
        config["window"] = (int(window[0]), int(window[1]))

    if config.get("os") not in (None, "windows", "macos", "linux"):
        raise utils.ConfigError(
            "Конфигурация профиля: поле «os» должно быть windows, macos, linux или отсутствовать."
        )
    for key in ("humanize", "geoip", "headless"):
        if not isinstance(config.get(key), bool):
            raise utils.ConfigError(f"Конфигурация профиля: поле «{key}» должно быть true/false.")
    start_url = config.get("start_url")
    if not isinstance(start_url, str) or not start_url.startswith(("http://", "https://")):
        raise utils.ConfigError(
            "Конфигурация профиля: «start_url» должен начинаться с http:// или https://."
        )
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


def run(profile_arg: str, url_override: Optional[str] = None, close_after: int = 0) -> int:
    profile_dir = _resolve_profile(profile_arg)
    if not profile_dir.is_dir():
        print(f"[ОШИБКА] Папка профиля не найдена: {profile_dir}")
        return 2

    logger = utils.setup_logging(profile_dir.name)
    lock = utils.ProfileLock(profile_dir, logger)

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
        lock.release()
        print(f"[ОШИБКА] {exc}")
        logger.error("Остановка: %s", exc)
        return 3

    runtime = portable.install_runtime(logger)

    # Проверяем прокси ДО запуска браузера: недоступный прокси = стоп.
    # Без прокси проверяем прямое соединение (только предупреждение при сбое:
    # браузер может открывать локальные страницы и при отсутствии сети).
    check = proxy_checker.check_proxy(proxy, logger=logger)
    if check["ok"]:
        kind = "прямое соединение" if proxy is None else f"прокси {utils.mask_proxy(proxy)}"
        print(
            f"Сеть OK ({kind}): выходной IP {check['exit_ip']}, "
            f"задержка {check['latency_ms']} мс, Pinterest HTTP {check['pinterest_status']}"
        )
    elif proxy:
        print(f"[ОШИБКА] Прокси недоступен: {utils.mask_proxy(proxy)}")
        print(f"          {check['error']}")
        print("          Запуск браузера отменён. Проверьте прокси: check_all_proxies.bat")
        logger.error("Проверка прокси провалена, запуск отменён: %s", check["error"])
        lock.release()
        return 5
    else:
        print(f"[ВНИМАНИЕ] Прямое соединение не отвечает: {check['error']}")
        print("           Продолжаю запуск без проверки сети.")
        logger.warning("Прямое соединение недоступно (%s) — продолжаем", check["error"])

    browser_path = portable.find_browser()
    if not browser_path:
        print(
            "[ОШИБКА] Браузер Camoufox не найден в camoufox_bin\\browsers.\n"
            "Запустите setup_portable.bat (при наличии интернета) — он скачает браузер\n"
            "внутрь проекта."
        )
        logger.error("camoufox.exe отсутствует в %s", utils.CAMOUFOX_BIN)
        lock.release()
        return 4

    start_url = url_override or config["start_url"]
    exit_code = 0
    context = None

    from camoufox.sync_api import Camoufox  # импорт после применения патчей

    try:
        try:
            camoufox_cm = Camoufox(**_launch_kwargs(profile_dir, config, proxy, browser_path, config["geoip"]))
            browser = camoufox_cm.__enter__()
        except Exception as exc:
            if _is_busy_error(exc) and "user data directory" in str(exc).lower():
                print(
                    "[ОШИБКА] Профиль уже запущен в другом окне.\n"
                    "Закройте окно браузера этого профиля и попробуйте снова."
                )
                logger.error("user_data_dir занят: %s", exc)
                return 3
            # GeoIP-запрос идёт в сеть: в офлайне запуск должен продолжиться без него.
            if config["geoip"]:
                logger.warning("Запуск с geoip=True не удался (%s) — повтор без GeoIP", exc)
                print("[ВНИМАНИЕ] Не удалось определить геолокацию по IP (нет сети?) — "
                      "запускаю без GeoIP.")
                camoufox_cm = Camoufox(
                    **_launch_kwargs(profile_dir, config, proxy, browser_path, False)
                )
                browser = camoufox_cm.__enter__()
            else:
                raise

        context = browser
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
        deadline = time.time() + close_after if close_after else None
        while True:
            try:
                if not context.pages:
                    break
                if deadline and time.time() >= deadline:
                    logger.info("Сработало автозакрытие (--close-after %s c)", close_after)
                    break
                context.pages[0].wait_for_timeout(1000)
            except Exception:
                # Браузер закрыли — контекст уже не отвечает.
                break
        logger.info("Окно браузера закрыто пользователем")
    except utils.PortableError as exc:
        print(f"[ОШИБКА] {exc}")
        logger.error("Ошибка профиля: %s", exc)
        exit_code = 3
    except KeyboardInterrupt:
        print("\nПрервано пользователем — закрываю профиль.")
        logger.info("Прерывание с клавиатуры")
    except Exception as exc:
        exit_code = 1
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
        lock.release()
        logger.info("Завершение работы профиля %s (код %s)", profile_dir.name, exit_code)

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
