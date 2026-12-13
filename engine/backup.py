"""Резервная копия критичных данных профилей в ZIP.

Архив: backups/backup_YYYY-MM-DD_HH-MM.zip
Внутри — только то, что нужно для восстановления доступа к аккаунтам:
  proxy.json, config.json, todo.md,
  browser_data/cookies.sqlite* (через sqlite backup API — безопасно
  даже при открытом браузере), logins.json, key4.db, prefs.js,
  browser_data/storage/default/**, плюс manifest.json со статусом каждого файла.

Кэш (cache2, startupCache), дампы крашей и прочий мусор не включаются.

Достоверность результата (исправлено по ревью 2.1/2.2):
- каждый предусмотренный файл получает статус ok / missed / degraded
  (записывается в manifest.json внутри архива);
- если что-то пропущено или скопировано деградированно (сырая копия
  cookies вместо sqlite backup, профиль был открыт во время бэкапа) —
  main() возвращает 3 (частичная копия), а не 0, и печатает список проблем;
- после записи архив перепроверяется zipfile.testzip(); провал integrity —
  ошибка создания (exit 1).
Транзакционной согласованности живого профиля бэкап НЕ даёт: файлы при
открытом браузере копируются по одному в разные моменты времени. Для
полностью согласованной копии закройте браузер этого профиля.

ВНИМАНИЕ: proxy.json внутри архива содержит пароли прокси в открытом виде,
а cookies.sqlite — живые сессии. Архив не шифруется! Храните его как секрет;
для пересылки используйте 7-Zip с паролем поверх.
"""

from __future__ import annotations

import argparse
import json
import sqlite3
import sys
import tempfile
import zipfile
from dataclasses import dataclass, field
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

EXIT_OK = 0
EXIT_CREATE_FAILED = 1
EXIT_NOT_FOUND = 2
EXIT_PARTIAL = 3


@dataclass
class BackupStats:
    """Итог бэкапа: что добавлено, что пропущено, что скопировано деградированно."""

    added: int = 0
    missed: List[str] = field(default_factory=list)
    degraded: List[str] = field(default_factory=list)
    entries: List[dict] = field(default_factory=list)

    def record(self, arcname: str, status: str, detail: str = "") -> None:
        self.entries.append({"path": arcname, "status": status, "detail": detail})

    @property
    def partial(self) -> bool:
        return bool(self.missed or self.degraded)


@dataclass
class BackupResult:
    path: Path
    stats: BackupStats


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


def _add_file(
    zf: zipfile.ZipFile,
    source: Path,
    arcname: str,
    stats: BackupStats,
    logger,
    *,
    degraded_reason: str = "",
) -> bool:
    """Добавляет файл; при OSError фиксирует missed (раньше — только warning в лог)."""
    try:
        zf.write(source, arcname)
    except OSError as exc:
        stats.missed.append(f"{arcname} ({exc})")
        stats.record(arcname, "missed", str(exc))
        if logger:
            logger.warning("Не удалось добавить %s: %s", source, exc)
        return False
    stats.added += 1
    if degraded_reason:
        stats.degraded.append(f"{arcname} ({degraded_reason})")
        stats.record(arcname, "degraded", degraded_reason)
    else:
        stats.record(arcname, "ok")
    return True


def _profile_maybe_open(profile_dir: Path) -> bool:
    """Best-effort проверка: удерживает ли кто-то OS-блокировку профиля.

    Пробуем захватить и сразу отпустить ProfileLock. Если не вышло —
    профиль, скорее всего, открыт (launcher работает): посекундный снимок
    файлов будет помечен degraded.
    """
    lock = utils.ProfileLock(profile_dir)
    try:
        lock.acquire()
    except utils.ProfileBusy:
        return True
    lock.release()
    return False


def _add_profile(zf: zipfile.ZipFile, profile_dir: Path, stats: BackupStats, logger) -> None:
    prefix = f"profiles/{profile_dir.name}"
    for name in PROFILE_FILES:
        path = profile_dir / name
        if path.exists():
            _add_file(zf, path, f"{prefix}/{name}", stats, logger)

    data = profile_dir / utils.BROWSER_DATA_DIRNAME
    if not data.is_dir():
        return

    if _profile_maybe_open(profile_dir):
        note = "профиль был открыт во время бэкапа: согласованность между файлами не гарантируется"
        stats.degraded.append(f"{prefix} ({note})")
        stats.record(prefix, "degraded", note)
        if logger:
            logger.warning("%s: %s", profile_dir.name, note)

    # cookies.sqlite — через backup API, чтобы архив не бился при открытом браузере.
    cookies = data / COOKIES_NAME
    if cookies.exists():
        tmp = None
        arcname = f"{prefix}/browser_data/{COOKIES_NAME}"
        try:
            tmp = _sqlite_backup_to_temp(cookies)
            _add_file(zf, tmp, arcname, stats, logger)
            if logger:
                logger.info("%s: cookies.sqlite скопирован через sqlite backup API", profile_dir.name)
        except (OSError, sqlite3.Error) as exc:
            if logger:
                logger.warning("%s: sqlite backup не удался (%s), копирую как файл", profile_dir.name, exc)
            _add_file(
                zf, cookies, arcname, stats, logger,
                degraded_reason=f"сырая копия вместо sqlite backup API ({exc})",
            )
        finally:
            if tmp is not None:
                tmp.unlink(missing_ok=True)
    for suffix in ("-wal", "-shm"):
        side = data / (COOKIES_NAME + suffix)
        if side.exists():
            _add_file(zf, side, f"{prefix}/browser_data/{side.name}", stats, logger)

    for name in BROWSER_FILES:
        path = data / name
        if path.exists():
            _add_file(zf, path, f"{prefix}/browser_data/{name}", stats, logger)

    storage = data / STORAGE_SUBDIR
    if storage.is_dir():
        for path in sorted(storage.rglob("*")):
            if path.is_file():
                _add_file(zf, path, f"{prefix}/browser_data/{path.relative_to(data)}", stats, logger)


def create_backup(
    profile_dirs: List[Path],
    *,
    logger=None,
    when: Optional[datetime] = None,
) -> BackupResult:
    """Создаёт архив и возвращает BackupResult. Поднимает OSError при проблемах с записью/integrity."""
    BACKUPS_DIR.mkdir(parents=True, exist_ok=True)
    stamp = (when or datetime.now()).strftime("%Y-%m-%d_%H-%M")
    archive = BACKUPS_DIR / f"backup_{stamp}.zip"
    suffix = 2
    while archive.exists():
        archive = BACKUPS_DIR / f"backup_{stamp}_{suffix}.zip"
        suffix += 1

    stats = BackupStats()
    with zipfile.ZipFile(archive, "w", zipfile.ZIP_DEFLATED, compresslevel=6) as zf:
        for profile_dir in profile_dirs:
            _add_profile(zf, profile_dir, stats, logger)
        manifest = {
            "created_at": (when or datetime.now()).isoformat(timespec="seconds"),
            "profiles": [p.name for p in profile_dirs],
            "added": stats.added,
            "missed": stats.missed,
            "degraded": stats.degraded,
            "files": stats.entries,
        }
        zf.writestr("manifest.json", json.dumps(manifest, ensure_ascii=False, indent=2))

    # Integrity: архив обязан открываться и не содержать битых записей.
    with zipfile.ZipFile(archive, "r") as zf:
        bad = zf.testzip()
    if bad is not None:
        raise OSError(f"Проверка целостности архива провалилась на файле: {bad}")

    if logger:
        logger.info("Архив создан: %s (%s файлов, пропущено %s, деградировано %s)",
                    archive, stats.added, len(stats.missed), len(stats.degraded))
    return BackupResult(path=archive, stats=stats)


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        description="Бэкап критичных данных профилей в backups/backup_YYYY-MM-DD_HH-MM.zip. "
        "Exit: 0 — полный, 3 — частичный (см. manifest.json в архиве), 1 — не создан, 2 — не найден профиль."
    )
    parser.add_argument("profile", nargs="?", help="Имя профиля (по умолчанию — все)")
    args = parser.parse_args(argv)

    logger = utils.setup_logging("backup")

    if args.profile:
        candidate = Path(args.profile)
        profile_dir = candidate if candidate.exists() else utils.PROFILES_DIR / args.profile
        if not profile_dir.is_dir():
            print(f"[ОШИБКА] Профиль не найден: {args.profile}")
            return EXIT_NOT_FOUND
        profiles = [profile_dir.resolve()]
    else:
        profiles = sorted(p for p in utils.PROFILES_DIR.iterdir() if p.is_dir()) if utils.PROFILES_DIR.exists() else []

    if not profiles:
        print("Профили не найдены в profiles/")
        return EXIT_NOT_FOUND

    print("=" * 60)
    print("БЭКАП ПРОФИЛЕЙ CAMOUFOX")
    print("=" * 60)
    print(f"Профилей в архиве: {len(profiles)}")
    print("Включается только: proxy.json, config.json, todo.md, cookies.sqlite*,")
    print("logins.json, key4.db, prefs.js, storage/default/ (без кэша) + manifest.json.")
    print()
    print("ВНИМАНИЕ: в архиве пароли прокси и живые сессии аккаунтов в открытом виде!")
    print("Храните backups/ как секрет; для пересылки шифруйте (7z a -p -mhe=on ...).")
    print()

    try:
        result = create_backup(profiles, logger=logger)
    except OSError as exc:
        print(f"[ОШИБКА] Не удалось создать архив: {exc}")
        logger.error("Бэкап не создан: %s", exc)
        return EXIT_CREATE_FAILED

    archive = result.path
    stats = result.stats
    size_mb = archive.stat().st_size / (1024 * 1024)
    if stats.partial:
        print(f"ЧАСТИЧНАЯ копия: {archive}")
        print(f"Размер: {size_mb:.1f} МБ, добавлено файлов: {stats.added}")
        for item in stats.missed:
            print(f"  [ПРОПУЩЕНО] {item}")
        for item in stats.degraded:
            print(f"  [ДЕГРАДИРОВАНО] {item}")
        print("Подробности — manifest.json внутри архива. Для полной копии закройте браузер профилей и повторите.")
        logger.warning("Частичный бэкап: %s (пропущено %s, деградировано %s)",
                       archive, len(stats.missed), len(stats.degraded))
        return EXIT_PARTIAL

    print(f"Готово: {archive}")
    print(f"Размер: {size_mb:.1f} МБ")
    return EXIT_OK


if __name__ == "__main__":
    sys.exit(main())
