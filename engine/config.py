"""Единый источник правды для конфигурации профиля (ревью 2.8/2.17).

Раньше дефолты и валидация дублировались в create_profile.py и launcher.py
и расходились: мастер мог записать window=[100, 100] или start_url без
http(s), которые launcher затем отклонял. Теперь обе стороны используют
validate_config() отсюда, а дефолты одни на всё приложение.

Правила (совместимы с ранее созданными config.json):
- version: целое 1..SUPPORTED_CONFIG_VERSION (2 — профили, созданные с
  fingerprint.json; 1 — старые, без него: launcher мигрирует их один раз,
  а отсутствующий fingerprint.json у v2 считает потерей файла, не миграцией);
- window: [ширина, высота] целыми (не bool) в диапазоне 320..7680, либо None;
- os: "windows"/"macos"/"linux" либо None (браузер сообщает ОС хоста);
- locale: строка или None;
- humanize/geoip/headless: строго bool;
- start_url: строка, обязана начинаться с http:// или https://.
Неизвестные ключи отбрасываются, кроме служебного created_at.
Поле timezone удалено: закрепления при первом запуске в коде никогда не было,
GeoIP применяется при каждом запуске.
"""

from __future__ import annotations

from urllib.parse import urlsplit
from typing import Any, Dict, Mapping, Optional

from engine import utils

SUPPORTED_CONFIG_VERSION = 2

WINDOW_MIN = 320
WINDOW_MAX = 7680

DEFAULT_CONFIG: Dict[str, Any] = {
    "version": 2,
    "os": "windows",
    "window": [1920, 1080],
    "locale": "en-US",
    "group": None,
    "humanize": True,
    "geoip": True,
    "browser_geolocation": None,
    "headless": False,
    "start_url": "https://pinterest.com",
}

_ALLOWED_KEYS = set(DEFAULT_CONFIG) | {"created_at"}


def default_config() -> Dict[str, Any]:
    """Свежая копия дефолтной конфигурации (window не разделяется между вызовами)."""
    config = dict(DEFAULT_CONFIG)
    if isinstance(config.get("window"), list):
        config["window"] = list(config["window"])
    return config


def _fail(field: str, message: str) -> None:
    raise utils.ConfigError(f"Конфигурация профиля: поле «{field}» {message}.")


def normalize_group(value: Any) -> Optional[str]:
    if value is None or value == "":
        return None
    if not isinstance(value, str):
        _fail("group", "должно быть названием группы или отсутствовать")
    value = value.strip()
    if not value:
        return None
    if len(value) > 80 or any(ord(char) < 32 or ord(char) == 127 for char in value):
        _fail("group", "должно содержать не более 80 символов без управляющих символов")
    if value.casefold() == "без группы":
        _fail("group", "«Без группы» зарезервировано для профилей без группы")
    return value


def validate_config(data: Optional[Mapping[str, Any]]) -> Dict[str, Any]:
    """Мержит data поверх дефолтов и валидирует. Возвращает нормализованный dict
    (JSON-сериализуемый: window остаётся списком). Бросает utils.ConfigError."""
    config = default_config()
    if data:
        for key, value in data.items():
            if key in _ALLOWED_KEYS:
                config[key] = value

    version = config.get("version")
    if isinstance(version, bool) or not isinstance(version, int) or not (1 <= version <= SUPPORTED_CONFIG_VERSION):
        _fail("version", f"имеет неподдерживаемую версию (поддерживается 1..{SUPPORTED_CONFIG_VERSION})")

    window = config.get("window")
    if window is not None:
        if (
            not isinstance(window, (list, tuple))
            or len(window) != 2
            or any(isinstance(v, bool) or not isinstance(v, int) for v in window)
            or not all(WINDOW_MIN <= int(v) <= WINDOW_MAX for v in window)
        ):
            _fail("window", f"должно быть [ширина, высота] целыми числами в диапазоне {WINDOW_MIN}–{WINDOW_MAX}")
        config["window"] = [int(window[0]), int(window[1])]

    if config.get("os") not in (None, "windows", "macos", "linux"):
        _fail("os", "должно быть windows, macos, linux или отсутствовать")

    locale = config.get("locale")
    if locale is not None and (not isinstance(locale, str) or not locale.strip()):
        _fail("locale", "должно быть непустой строкой или отсутствовать")

    config["group"] = normalize_group(config.get("group"))

    for key in ("humanize", "geoip", "headless"):
        if not isinstance(config.get(key), bool):
            _fail(key, "должно быть true/false")

    if config.get("browser_geolocation") is not None and not isinstance(config["browser_geolocation"], bool):
        _fail("browser_geolocation", "должно быть true/false или отсутствовать")

    start_url = config.get("start_url")
    if not isinstance(start_url, str) or not start_url.startswith(("http://", "https://")):
        _fail("start_url", "должно начинаться с http:// или https://")

    try:
        parsed = urlsplit(start_url)
        if not parsed.hostname or any(ch.isspace() for ch in parsed.netloc) or parsed.port == 0:
            raise ValueError
    except ValueError:
        _fail("start_url", "должно содержать корректный адрес и порт")

    return config
