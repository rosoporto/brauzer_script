"""Переносимый аппаратный отпечаток профиля (fingerprint.json).

Проблема: без этого файла Camoufox при запуске на новом ПК генерирует отпечаток
под железо хоста (GPU/CPU/шрифты/экран), и Pinterest видит смену оборудования
внутри одного профиля.

Решение: при создании профиля (или один раз при миграции старого профиля в
launcher) генерируется полный config для Camoufox под целевую ОС и размер окна
из config.json и атомарно сохраняется в profiles/<имя>/fingerprint.json.
При каждом запуске launcher передаёт его в Camoufox(config=...): merge_into
внутри Camoufox не перезаписывает заданные пользователем ключи, а заданные
домены navigator./screen./window./fonts отключают его собственные «починки»
под хост. Геолокация/таймзона/локаль/WebRTC-IP в файле не хранятся и по-прежнему
вычисляются по выходному IP прокси (geoip=True).

Реализация под установленный camoufox 0.5.9 (API из примера ТЗ v2.1 на базе
browserforge в этой версии нет): отпечаток собирается тем же путём, что и
camoufox.fingerprints.generate_context_fingerprint, но с ограничениями экрана
и окна из config.json, чтобы WebGL/шрифты/голоса были согласованы именно с
ними: generate_fingerprint -> from_fpgen -> _draw_fonts/_draw_voices ->
sample_webgl_for_screen. Отдельные canvas/audio-сиды не invent-ятся: в 0.5.9
audio:seed удалён апстримом, а сиды шума выводятся из закреплённой идентичности
(UA/платформа/экран/GPU), поэтому при неизменном fingerprint.json они стабильны
на любом хосте.

Импорты camoufox ленивые: загрузка существующего fingerprint.json и все
тесты, которым нужна только работа с файлом, не требуют fpgen-модели.
Генерация требует engine.portable.install_runtime() до первого вызова
(патчит пути camoufox и готовит values.dat fpgen) — это делает вызывающий
(create_profile/launcher).
"""

from __future__ import annotations

import json
import logging
import random
from pathlib import Path
from typing import Any, Dict, Optional, Tuple, Union

from engine import utils

logger = logging.getLogger("camoufox_portable.fingerprint")

FINGERPRINT_FILENAME = utils.FINGERPRINT_FILENAME
FINGERPRINT_SCHEMA_VERSION = 1

DEFAULT_SCREEN_PROFILES = {
    "windows": (1920, 1080),
    "macos": (1440, 900),
    "linux": (1920, 1080),
}

OS_MAP = {
    "windows": "windows",
    "win": "windows",
    "macos": "macos",
    "mac": "macos",
    "linux": "linux",
}

WindowSize = Union[str, Tuple[int, int], list, None]

# Ключи, которые нельзя фиксировать в fingerprint.json: их каждый запуск
# динамически выставляет geoip/locale по выходному IP прокси.
_GEO_KEY_PREFIXES = ("geolocation:", "locale:", "webrtc:")
_GEO_KEYS_EXACT = {"headers.Accept-Encoding"}


class FingerprintError(utils.PortableError):
    """fingerprint.json повреждён или имеет неверную структуру.

    Файл при этом никогда не перезаписывается (аналогично защите proxy.json):
    исправление — вручную или через create_profile.py --regenerate-fp.
    """


def normalize_os(target_os: Optional[str]) -> str:
    return OS_MAP.get((target_os or "").lower().strip(), "windows")


def parse_window_size(window_size: WindowSize, target_os: str = "windows") -> Tuple[int, int]:
    """Разбирает '1366x768', (1366, 768) или [1366, 768] в (ширина, высота).

    Неразобранное значение или размер вне разумного диапазона заменяется
    дефолтом под ОС — как fallback при миграции старых профилей.
    """
    norm = normalize_os(target_os)
    width = height = None
    if isinstance(window_size, (list, tuple)) and len(window_size) == 2:
        try:
            width, height = int(window_size[0]), int(window_size[1])
        except (TypeError, ValueError):
            width = height = None
    elif isinstance(window_size, str) and "x" in window_size.lower():
        try:
            w_s, h_s = window_size.lower().split("x", 1)
            width, height = int(w_s.strip()), int(h_s.strip())
        except ValueError:
            width = height = None
    if width is not None and height is not None and width >= 800 and height >= 600:
        return width, height
    return DEFAULT_SCREEN_PROFILES.get(norm, (1920, 1080))


def format_window_size(window_size: WindowSize, target_os: str = "windows") -> str:
    width, height = parse_window_size(window_size, target_os)
    return f"{width}x{height}"


def _strip_geo_keys(cfg: Dict[str, Any]) -> None:
    for key in list(cfg):
        if (
            key in _GEO_KEYS_EXACT
            or key == "timezone"
            or key.startswith(_GEO_KEY_PREFIXES)
        ):
            cfg.pop(key, None)


def generate_portable_fingerprint(
    target_os: str = "windows",
    window_size: WindowSize = "1920x1080",
) -> Dict[str, Any]:
    """Генерирует переносимый отпечаток: payload для fingerprint.json.

    Не зависит от железа хоста: экран и окно заданы ограничениями генератора,
    ОС — целевой из config.json, шрифты/голоса/WebGL согласованы с ними.
    """
    # Ленивые импорты: модуль должен импортироваться без camoufox/fpgen.
    from camoufox.fingerprints import (
        OS_KEYS,
        Screen,
        _draw_fonts,
        _draw_voices,
        from_fpgen,
        generate_fingerprint,
        identity_salt,
        identity_seed,
        platform_to_os,
    )
    from camoufox.webgl import sample_webgl_for_screen

    norm_os = normalize_os(target_os)
    width, height = parse_window_size(window_size, norm_os)

    fp = generate_fingerprint(
        window=(width, height),
        screen=Screen(
            min_width=width, max_width=width, min_height=height, max_height=height
        ),
        os=norm_os,
    )
    cfg: Dict[str, Any] = from_fpgen(fp)
    raw_window = fp.get("window") or {}

    # Шрифты и голоса целевой ОС (fpgen.yml их не маппит в C++ config) —
    # тот же приём, что в generate_context_fingerprint.
    os_name = platform_to_os(cfg.get("navigator.platform", ""))
    seed = identity_seed(cfg, identity_salt(cfg))
    ua = cfg.get("navigator.userAgent")
    if "fonts" not in cfg:
        fonts = _draw_fonts(os_name, seed, "the browser's launch-time fonts", ua)
        if fonts is not None:
            cfg["fonts"] = fonts
    if "voices" not in cfg:
        voices = _draw_voices(os_name, seed, "the browser's launch-time voices", ua)
        if voices is not None:
            cfg["voices"] = voices

    # WebGL/GPU, согласованный с закреплёнными экраном и числом ядер.
    if not cfg.get("webGl:vendor") or not cfg.get("webGl:renderer"):
        target_key = OS_KEYS.get(norm_os) or OS_KEYS[os_name]
        webgl_fp = sample_webgl_for_screen(
            target_key,
            width,
            height,
            cores=cfg.get("navigator.hardwareConcurrency"),
        )
        webgl_fp.pop("webGl2Enabled", None)
        cfg.update(webgl_fp)

    # --- Жёсткая фиксация геометрии под окно профиля -------------------------
    cfg["screen.width"] = width
    cfg["screen.height"] = height
    avail_w = cfg.get("screen.availWidth")
    cfg["screen.availWidth"] = width if not isinstance(avail_w, int) or not (0 < avail_w <= width) else avail_w
    avail_h = cfg.get("screen.availHeight")
    cfg["screen.availHeight"] = (
        avail_h if isinstance(avail_h, int) and 0 < avail_h <= height
        else max(height - 40, 200)
    )
    cfg["window.outerWidth"] = width
    cfg["window.outerHeight"] = height
    inner_w = raw_window.get("innerWidth")
    cfg["window.innerWidth"] = (
        inner_w if isinstance(inner_w, int) and 320 <= inner_w <= width else max(width - 16, 320)
    )
    inner_h = raw_window.get("innerHeight")
    cfg["window.innerHeight"] = (
        inner_h if isinstance(inner_h, int) and 320 <= inner_h <= height else max(height - 85, 500)
    )
    # Окно целиком на экране: центровочные отрицательные смещения генератора
    # (граница Windows) при outer == screen не имеют смысла.
    cfg["window.screenX"] = 0
    cfg["window.screenY"] = 0
    dpr = raw_window.get("devicePixelRatio", cfg.get("window.devicePixelRatio"))
    if isinstance(dpr, (int, float)) and not isinstance(dpr, bool) and dpr > 0:
        cfg["window.devicePixelRatio"] = dpr

    if not isinstance(cfg.get("navigator.hardwareConcurrency"), int):
        cfg["navigator.hardwareConcurrency"] = random.choice([4, 6, 8, 12, 16])

    _strip_geo_keys(cfg)

    return {
        "schema_version": FINGERPRINT_SCHEMA_VERSION,
        "target_os": norm_os,
        "window_size": f"{width}x{height}",
        "camoufox_config": cfg,
    }


def save_profile_fingerprint(
    profile_dir: Path,
    target_os: str = "windows",
    window_size: WindowSize = "1920x1080",
) -> Dict[str, Any]:
    """Генерирует и атомарно сохраняет fingerprint.json. Возвращает camoufox_config."""
    profile_dir = Path(profile_dir)
    payload = generate_portable_fingerprint(target_os=target_os, window_size=window_size)
    utils.atomic_write_json(profile_dir / FINGERPRINT_FILENAME, payload)
    cfg = payload["camoufox_config"]
    logger.info(
        "Сгенерирован и сохранён fingerprint.json для %s (OS=%s, окно=%s, GPU=%s)",
        profile_dir.name,
        payload["target_os"],
        payload["window_size"],
        cfg.get("webGl:renderer", "unknown"),
    )
    return cfg


# Явное имя для операции «перегенерировать существующий профиль».
regenerate_profile_fingerprint = save_profile_fingerprint


_ESSENTIAL_STR_KEYS = (
    "navigator.userAgent",
    "navigator.platform",
    "webGl:vendor",
    "webGl:renderer",
)


def _structure_error(path: Path, detail: str) -> FingerprintError:
    return FingerprintError(
        f"Неверная структура {path}: {detail} Файл не перезаписан — "
        "исправьте его вручную или перегенерируйте: "
        "create_profile.py --regenerate-fp <профиль>."
    )


def _validate_camoufox_config(cfg: Any, path: Path) -> Dict[str, Any]:
    """Строгая проверка сохранённого config: синтаксический JSON ещё не значит
    пригодный отпечаток. Требуем ключи, без которых закрепление железа
    молча не сработает (Camoufox догенерирует недостающее от хоста)."""
    if not isinstance(cfg, dict) or not cfg:
        raise _structure_error(path, "отсутствует словарь 'camoufox_config'.")
    for key, value in cfg.items():
        if not isinstance(key, str) or not key:
            raise _structure_error(path, f"ключ конфигурации не является строкой: {key!r}.")
        if value is not None and not isinstance(value, (str, int, float, bool, list, dict)):
            raise _structure_error(path, f"недопустимый тип значения ключа '{key}'.")
    for key in _ESSENTIAL_STR_KEYS:
        value = cfg.get(key)
        if not isinstance(value, str) or not value.strip():
            raise _structure_error(path, f"отсутствует обязательный ключ '{key}'.")
    for key in ("screen.width", "screen.height"):
        value = cfg.get(key)
        if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
            raise _structure_error(path, f"ключ '{key}' должен быть положительным целым.")
    cores = cfg.get("navigator.hardwareConcurrency")
    if cores is not None and (
        isinstance(cores, bool) or not isinstance(cores, int) or cores < 1
    ):
        raise _structure_error(path, "ключ 'navigator.hardwareConcurrency' должен быть целым >= 1.")
    return cfg


def _validate_payload(data: Any, path: Path) -> Dict[str, Any]:
    if not isinstance(data, dict):
        raise _structure_error(path, "ожидался JSON-объект.")
    is_flat = "camoufox_config" not in data and any(
        str(k).startswith(("navigator.", "screen.", "webGl", "window.")) for k in data
    )
    if not is_flat:
        schema = data.get("schema_version")
        if schema is not None and schema != FINGERPRINT_SCHEMA_VERSION:
            raise _structure_error(
                path, f"неподдерживаемая версия схемы fingerprint.json: {schema!r}."
            )
    cfg = data if is_flat else data.get("camoufox_config")
    return _validate_camoufox_config(cfg, path)


def _profile_config_version(profile_dir: Path) -> Optional[int]:
    """Версия config.json профиля как есть на диске (None — нет файла/поля/битый JSON)."""
    config_path = Path(profile_dir) / utils.CONFIG_FILENAME
    if not config_path.exists():
        return None
    try:
        data = json.loads(config_path.read_text(encoding="utf-8-sig"))
    except (OSError, json.JSONDecodeError):
        return None
    version = data.get("version") if isinstance(data, dict) else None
    return version if isinstance(version, int) and not isinstance(version, bool) else None


def load_profile_fingerprint(profile_dir: Path) -> Dict[str, Any]:
    """Читает fingerprint.json. Повреждённый файл не перезаписывает.

    Бросает FingerprintError при отсутствии, пустоте, синтаксической ошибке
    JSON или неверной структуре.
    """
    path = Path(profile_dir) / FINGERPRINT_FILENAME
    if not path.exists():
        raise FingerprintError(f"Файл отпечатка не найден: {path}")
    try:
        raw_text = path.read_text(encoding="utf-8-sig")
    except OSError as exc:
        raise FingerprintError(f"Не удалось прочитать {path}: {exc}") from exc
    if not raw_text.strip():
        raise FingerprintError(f"Файл отпечатка пуст: {path}. Файл не перезаписан.")
    try:
        data = json.loads(raw_text)
    except json.JSONDecodeError as exc:
        raise FingerprintError(
            f"Синтаксическая ошибка JSON в {path.name} "
            f"(строка {exc.lineno}, столбец {exc.colno}): {exc.msg}. "
            "Файл не перезаписан — исправьте его вручную или перегенерируйте: "
            "create_profile.py --regenerate-fp <профиль>."
        ) from exc
    return _validate_payload(data, path)


def load_or_migrate_fingerprint(
    profile_dir: Path,
    fallback_os: str = "windows",
    fallback_window: WindowSize = "1920x1080",
) -> Dict[str, Any]:
    """Возвращает сохранённый camoufox_config профиля.

    Старый профиль (v2.0, без fingerprint.json): один раз генерирует отпечаток
    по config.json (fallback_os/fallback_window), атомарно сохраняет и далее
    всегда использует его. Профиль с config версии >= 2 без fingerprint.json
    — это потерянный файл, а не миграция: FingerprintError без автогенерации
    (восстановление — --regenerate-fp осознанно). Повреждённый файл:
    FingerprintError без перезаписи.
    """
    profile_dir = Path(profile_dir)
    if not (profile_dir / FINGERPRINT_FILENAME).exists():
        version = _profile_config_version(profile_dir)
        if version is not None and version >= 2:
            fp_path = profile_dir / FINGERPRINT_FILENAME
            raise FingerprintError(
                f"Файл отпечатка не найден: {fp_path}. У профиля с config "
                f"версии {version} fingerprint.json создаётся сразу при создании "
                "профиля, значит файл потерян (синхронизация/восстановление?). "
                "Автоматическая генерация не выполняется: восстановите файл "
                "из бэкапа или перегенерируйте осознанно: "
                "create_profile.py --regenerate-fp <профиль>."
            )
        logger.warning(
            "fingerprint.json в %s не найден — однократная миграция отпечатка "
            "(OS=%s, окно=%s)",
            profile_dir.name,
            fallback_os,
            fallback_window,
        )
        return save_profile_fingerprint(
            profile_dir=profile_dir,
            target_os=fallback_os,
            window_size=fallback_window,
        )
    return load_profile_fingerprint(profile_dir)
