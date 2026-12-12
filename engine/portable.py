"""Переносимость: локальные пути Camoufox, GeoIP и патч maxminddb.

Всё, что нужно сделать до первого импорта camoufox, собрано здесь:

  * вычистить переменные окружения, которые ломают portable-режим
    (PYTHONPATH/PYTHONHOME/PYTHONUSERBASE/PIP_*);
  * перенаправить camoufox.pkgman.INSTALL_DIR на camoufox_bin/ проекта
    (platformdirs на Windows игнорирует LOCALAPPDATA и всегда уводит кэш
    в %LOCALAPPDATA%\\Camoufox\\camoufox\\Cache);
  * перенаправить camoufox.multiversion.* на camoufox_bin/;
  * перенаправить camoufox.geolocation.GEOIP_DIR/MMDB_DIR/GEOIP_CONFIG туда же
    и запретить авто-докачку .mmdb (база лежит в проекте);
  * включить обход бага maxminddb с не-ASCII путём (io.BytesIO + MODE_FD),
    но только когда это действительно нужно.

Запускать install_runtime() до импорта camoufox.utils / sync_api.
"""

from __future__ import annotations

import io
import os
import sys
from pathlib import Path
from typing import Any, Dict, Optional

if __package__ in (None, ""):
    # Запуск как `python engine\portable.py ...` — нужен корень проекта в sys.path
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from engine import utils  # noqa: E402

_ENV_TO_DROP = (
    "PYTHONPATH",
    "PYTHONHOME",
    "PYTHONUSERBASE",
    "PYTHONSTARTUP",
    "PIP_USER",
    "PIP_TARGET",
    "PIP_PREFIX",
)

_installed = False
_runtime_info: Dict[str, Any] = {}


def sanitize_env() -> None:
    """Убирает переменные, из-за которых portable Python смотрит в чужой site-packages."""
    for name in _ENV_TO_DROP:
        os.environ.pop(name, None)


def _patch_maxminddb(logger=None) -> None:
    """Обход UnicodeDecodeError при не-ASCII пути к .mmdb.

    Применяется безусловно только как «мягкая» обёртка: обычный вызов идёт
    штатно (mmap, без чтения файла в RAM), а io.BytesIO + MODE_FD включается
    лишь если в пути есть не-ASCII символы или штатный вызов упал с OSError.
    """
    import maxminddb

    if getattr(maxminddb.open_database, "_portable_patched", False):
        return

    original = maxminddb.open_database

    def open_database(database, mode=maxminddb.MODE_AUTO):
        path_obj = None
        if isinstance(database, (str, bytes)) or hasattr(database, "__fspath__"):
            try:
                path_obj = os.fspath(database)
            except TypeError:
                path_obj = None
        path_text = None
        if isinstance(path_obj, bytes):
            path_text = path_obj.decode("utf-8", errors="replace")
        elif isinstance(path_obj, str):
            path_text = path_obj

        needs_shim = bool(path_text) and not path_text.isascii()
        if not needs_shim:
            try:
                return original(database, mode)
            except (FileNotFoundError, OSError) as exc:
                if not path_text:
                    raise
                if logger:
                    logger.warning("maxminddb: штатное открытие не удалось (%s), пробую через память", exc)
                needs_shim = True

        if not path_text:
            raise
        with open(path_text, "rb") as fh:
            return original(io.BytesIO(fh.read()), maxminddb.MODE_FD)

    open_database._portable_patched = True  # type: ignore[attr-defined]
    maxminddb.open_database = open_database


def find_browser() -> Optional[Path]:
    """Путь к camoufox.exe внутри camoufox_bin/ (с учётом config.json active_version)."""
    bin_dir = utils.CAMOUFOX_BIN
    config = bin_dir / "config.json"
    candidates = []
    if config.exists():
        try:
            import json

            active = json.loads(config.read_text(encoding="utf-8")).get("active_version")
            if active:
                candidates.append(bin_dir / active / "camoufox.exe")
        except Exception:
            pass
    candidates.extend(sorted(bin_dir.glob("browsers/*/*/camoufox.exe"), reverse=True))
    for candidate in candidates:
        if candidate.exists():
            return candidate
    return None


def _ensure_fpgen_dat(logger=None) -> None:
    """Готовит распакованный values.dat рядом с моделью fpgen.

    fpgen читает values.dat.zst через C-расширение indexed_zstd, которое на
    Windows не открывает файл, если в пути есть кириллица (ValueError:
    Unable to create a ZSTDSeekContext). Распакованный values.dat читается
    обычным open() и от кодировки пути не зависит. Сам camoufox такой вариант
    поддерживает: хеш values.dat есть в fpgen-model.json (decompressed_sha256).
    """
    try:
        import importlib.util

        spec = importlib.util.find_spec("fpgen")
        if spec is None or not spec.origin:
            return
        data_dir = Path(spec.origin).parent / "data"
        target = data_dir / "values.dat"
        source = data_dir / "values.dat.zst"
        if target.exists() or not source.exists():
            return

        import hashlib

        import zstandard
        from camoufox import fpgen_model as fm

        expected = fm.PIN.get("decompressed_sha256", {}).get("values.dat")
        tmp = target.with_suffix(".dat.tmp")
        digest = hashlib.sha256()
        with open(source, "rb") as src, open(tmp, "wb") as dst:
            reader = zstandard.ZstdDecompressor().stream_reader(src)
            for block in iter(lambda: reader.read(1 << 20), b""):
                digest.update(block)
                dst.write(block)
        if expected and digest.hexdigest() != expected:
            tmp.unlink(missing_ok=True)
            if logger:
                logger.warning("values.dat не совпал с закреплённым хешем — оставляю .zst")
            return
        os.replace(tmp, target)
        try:
            os.utime(target, (fm.PINNED_MTIME, fm.PINNED_MTIME))
        except OSError:
            pass
        if logger:
            logger.info("fpgen: распакован values.dat (%s байт)", target.stat().st_size)
    except Exception as exc:  # распаковка — оптимизация, не повод падать
        if logger:
            logger.warning("Не удалось подготовить values.dat: %s", exc)


def install_runtime(logger=None) -> Dict[str, Any]:
    """Применяет все патчи. Возвращает сведения об окружении (для лога)."""
    global _installed, _runtime_info
    if _installed:
        return _runtime_info

    sanitize_env()

    import camoufox.pkgman as pkg

    pkg.INSTALL_DIR = utils.CAMOUFOX_BIN

    import camoufox.multiversion as mv

    mv.INSTALL_DIR = utils.CAMOUFOX_BIN
    mv.BROWSERS_DIR = utils.CAMOUFOX_BIN / "browsers"
    mv.CONFIG_FILE = utils.CAMOUFOX_BIN / "config.json"
    mv.REPO_CACHE_FILE = utils.CAMOUFOX_BIN / "repo_cache.json"
    mv.COMPAT_FLAG = utils.CAMOUFOX_BIN / ".0.5_FLAG"

    import camoufox.geolocation as geo

    geo.GEOIP_DIR = utils.CAMOUFOX_BIN / "geoip"
    geo.MMDB_DIR = geo.GEOIP_DIR / "mmdb"
    geo.GEOIP_CONFIG = geo.GEOIP_DIR / "config.yml"
    if not os.environ.get("CAMOUFOX_GEOIP_REFRESH") and getattr(geo, "_portable_pinned", None) is None:
        original_needs_update = geo.needs_update

        def needs_update(config=None):
            # База GeoIP поставляется вместе с проектом: в офлайне её нельзя
            # докачать, поэтому по умолчанию обновление не запрашиваем.
            mmdb = geo.get_mmdb_path("ipv4", config)
            if not mmdb.exists():
                return original_needs_update(config)
            return False

        geo.needs_update = needs_update
        geo._portable_pinned = True

    _patch_maxminddb(logger)
    _ensure_fpgen_dat(logger)

    browser = find_browser()
    _runtime_info = {
        "root": str(utils.ROOT),
        "camoufox_bin": str(utils.CAMOUFOX_BIN),
        "install_dir": str(pkg.INSTALL_DIR),
        "geoip_dir": str(geo.GEOIP_DIR),
        "browser": str(browser) if browser else None,
    }
    _installed = True

    if logger:
        logger.info("Portable-режим: camoufox INSTALL_DIR = %s", pkg.INSTALL_DIR)
        logger.info("Portable-режим: GeoIP = %s", geo.GEOIP_DIR)
        logger.info("Portable-режим: браузер = %s", browser or "не найден в camoufox_bin/")
    return _runtime_info


def camoufox_cli(argv: list[str]) -> int:
    """Делегирует команду в CLI camoufox уже с локальными путями.

    Нужно для `setup_portable.bat`: `camoufox fetch` скачает браузер
    в camoufox_bin/ проекта, а не в %LOCALAPPDATA%.
    """
    install_runtime()
    from camoufox.__main__ import cli

    old_argv = sys.argv[:]
    sys.argv = ["camoufox", *argv]
    try:
        cli(standalone_mode=True)
    except SystemExit as exc:  # click завершает работу через SystemExit
        return int(exc.code or 0)
    finally:
        sys.argv = old_argv
    return 0


def main(argv: Optional[list[str]] = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    if not args or args[0] in ("-h", "--help"):
        print(
            "Использование:\n"
            "  python engine\\portable.py path        — показать локальные пути\n"
            "  python engine\\portable.py fetch       — скачать браузер в camoufox_bin/\n"
            "  python engine\\portable.py fetch-geoip — скачать базу GeoIP в camoufox_bin/geoip\n"
            "  python engine\\portable.py <команда>   — любая команда CLI camoufox\n"
        )
        return 0
    if args[0] == "path":
        info = install_runtime()
        for key, value in info.items():
            print(f"{key}: {value}")
        return 0
    if args[0] == "fetch-geoip":
        install_runtime()
        import camoufox.geolocation as geo

        if (geo.MMDB_DIR / "geoip aio by daijro-combined.mmdb").exists():
            print("GeoIP уже на месте:", geo.MMDB_DIR)
            return 0
        print("Скачиваю базу GeoIP в", geo.MMDB_DIR)
        geo.download_mmdb()
        return 0
    return camoufox_cli(args)


if __name__ == "__main__":
    sys.exit(main())
