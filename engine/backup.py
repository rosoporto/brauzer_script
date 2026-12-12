"""Резервная копия критичных данных профилей в ZIP.

Архив: backups/backup_YYYY-MM-DD_HH-MM.zip
Внутри — только то, что нужно для восстановления доступа к аккаунтам:
  proxy.json, config.json, todo.md,
  browser_data/cookies.sqlite* (через sqlite backup API — безопасно
  даже при открытом браузере), logins.json, key4.db, prefs.js,
  browser_data/storage/default/**.

Кэш (cache2, startupCache), дампы крашей и прочий мусор не включаются.

ВНИМАНИЕ: proxy.json внутри архива содержит пароли прокси в открытом виде,
а cookies.sqlite — живые сессии. Архив не шифруется! Храните его как секрет;
для пересылки используйте 7-Zip с паролем поверх.
"""

from __future__ import annotations

import argparse
import sqlite3
import sys
import tempfile
import zipfile
from datetime import datetime
from pathlib import Path
from typing import List, Optional

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from engine import utils  # noqa: E402

BACKUPS_DIR = utils.ROOT / "backups"

PROFILE_FILES = ("proxy.json", "config.json", "todo.md")
BROWSER_FILES = ("logins.json", "key4.db", "prefs.js")
COOKIES_NAME = "cookies.sqlite"
STORAGE_SUBDIR = Path("storage") / "default"


def _is_busy_artifact(name: str) -> bool:
    return name.startswith("cookies.sqlite")


def _sqlite_backup_to_temp(source: Path) -> Path:
    """Консистентная копия БД через sqlite3 backup API (работает и при открытом браузере)."""
    fd, tmp_name = tempfile.mkstemp(prefix="cookies-backup-", suffix=".sqlite")
    import os

    os.close(fd)
    tmp = Path(tmp_name)
    # mode=ro: не мешаем живому процессу; backup API видит данные из WAL.
    src = sqlite3.connect(f"file:{source}?mode=ro", uri=True)
    try:
        dst = sqlite3.connect(str(tmp))
        try:
            with dst:
                src.backup(dst)
        finally:
            dst.close()
    finally:
        src.close()
    return tmp


def _add_file(zf: zipfile.ZipFile, source: Path, arcname: str, counter: List[int], logger) -> None:
    try:
        zf.write(source, arcname)
        counter[0] += 1
    except OSError as exc:
        logger.warning("Не удалось добавить %s: %s", source, exc)


def _add_profile(zf: zipfile.ZipFile, profile_dir: Path, counter: List[int], logger) -> None:
    prefix = f"profiles/{profile_dir.name}"
    for name in PROFILE_FILES:
        path = profile_dir / name
        if path.exists():
            _add_file(zf, path, f"{prefix}/{name}", counter, logger)

    data = profile_dir / utils.BROWSER_DATA_DIRNAME
    if not data.is_dir():
        return

    # cookies.sqlite — через backup API, чтобы архив не бился при открытом браузере.
    cookies = data / COOKIES_NAME
    if cookies.exists():
        tmp = None
        try:
            tmp = _sqlite_backup_to_temp(cookies)
            _add_file(zf, tmp, f"{prefix}/browser_data/{COOKIES_NAME}", counter, logger)
            logger.info("%s: cookies.sqlite скопирован через sqlite backup API", profile_dir.name)
        except (OSError, sqlite3.Error) as exc:
            logger.warning("%s: sqlite backup не удался (%s), копирую как файл", profile_dir.name, exc)
            _add_file(zf, cookies, f"{prefix}/browser_data/{COOKIES_NAME}", counter, logger)
        finally:
            if tmp is not None:
                tmp.unlink(missing_ok=True)
    for suffix in ("-wal", "-shm"):
        side = data / (COOKIES_NAME + suffix)
        if side.exists():
            _add_file(zf, side, f"{prefix}/browser_data/{side.name}", counter, logger)

    for name in BROWSER_FILES:
        path = data / name
        if path.exists():
            _add_file(zf, path, f"{prefix}/browser_data/{name}", counter, logger)

    storage = data / STORAGE_SUBDIR
    if storage.is_dir():
        for path in sorted(storage.rglob("*")):
            if path.is_file():
                _add_file(zf, path, f"{prefix}/browser_data/{path.relative_to(data)}", counter, logger)


def create_backup(
    profile_dirs: List[Path],
    *,
    logger=None,
    when: Optional[datetime] = None,
) -> Path:
    """Создаёт архив, возвращает путь. Поднимает OSError при проблемах с записью."""
    BACKUPS_DIR.mkdir(parents=True, exist_ok=True)
    stamp = (when or datetime.now()).strftime("%Y-%m-%d_%H-%M")
    archive = BACKUPS_DIR / f"backup_{stamp}.zip"
    suffix = 2
    while archive.exists():
        archive = BACKUPS_DIR / f"backup_{stamp}_{suffix}.zip"
        suffix += 1

    counter = [0]
    with zipfile.ZipFile(archive, "w", zipfile.ZIP_DEFLATED, compresslevel=6) as zf:
        for profile_dir in profile_dirs:
            _add_profile(zf, profile_dir, counter, logger)
    if logger:
        logger.info("Архив создан: %s (%s файлов)", archive, counter[0])
    return archive


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        description="Бэкап критичных данных профилей в backups/backup_YYYY-MM-DD_HH-MM.zip."
    )
    parser.add_argument("profile", nargs="?", help="Имя профиля (по умолчанию — все)")
    args = parser.parse_args(argv)

    logger = utils.setup_logging("backup")

    if args.profile:
        candidate = Path(args.profile)
        profile_dir = candidate if candidate.exists() else utils.PROFILES_DIR / args.profile
        if not profile_dir.is_dir():
            print(f"[ОШИБКА] Профиль не найден: {args.profile}")
            return 2
        profiles = [profile_dir.resolve()]
    else:
        profiles = sorted(p for p in utils.PROFILES_DIR.iterdir() if p.is_dir()) if utils.PROFILES_DIR.exists() else []

    if not profiles:
        print("Профили не найдены в profiles/")
        return 2

    print("=" * 60)
    print("БЭКАП ПРОФИЛЕЙ CAMOUFOX")
    print("=" * 60)
    print(f"Профилей в архиве: {len(profiles)}")
    print("Включается только: proxy.json, config.json, todo.md, cookies.sqlite*,")
    print("logins.json, key4.db, prefs.js, storage/default/ (без кэша).")
    print()
    print("ВНИМАНИЕ: в архиве пароли прокси и живые сессии аккаунтов в открытом виде!")
    print("Храните backups/ как секрет; для пересылки шифруйте (7z a -p -mhe=on ...).")
    print()

    try:
        archive = create_backup(profiles, logger=logger)
    except OSError as exc:
        print(f"[ОШИБКА] Не удалось создать архив: {exc}")
        logger.error("Бэкап не создан: %s", exc)
        return 1

    size_mb = archive.stat().st_size / (1024 * 1024)
    print(f"Готово: {archive}")
    print(f"Размер: {size_mb:.1f} МБ")
    return 0


if __name__ == "__main__":
    sys.exit(main())
