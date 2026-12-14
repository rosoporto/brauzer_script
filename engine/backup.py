"""Резервная копия критичных данных профилей в ZIP.

Архив: backups/backup_YYYY-MM-DD_HH-MM.zip
Внутри — только то, что нужно для восстановления доступа к аккаунтам:
  proxy.json, config.json, fingerprint.json, todo.md,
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
- перед созданием архива проверяется свободное место на диске (оценка по исходным файлам);
- после записи архив перепроверяется zipfile.testzip(); провал integrity —
- готовность архива к восстановлению проверяется отдельно: backup.py --verify <zip>
  (manifest, обязательные файлы профилей, JSON, fingerprint по строгой валидации,
  integrity_check cookies.sqlite) — read-only, ничего не распаковывает;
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
import errno
import stat
import json
import os
import time
from contextlib import closing
import shutil
import sqlite3
import sys
import tempfile
import zipfile
import zlib
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path, PureWindowsPath
from typing import List, Optional

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from engine import utils  # noqa: E402

BACKUPS_DIR = utils.ROOT / "backups"

PROFILE_FILES = ("proxy.json", "config.json", "fingerprint.json", "todo.md")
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
    wal = source.with_name(source.name + "-wal")
    required = source.stat().st_size + (wal.stat().st_size if wal.exists() else 0)
    if shutil.disk_usage(tempfile.gettempdir()).free < required:
        raise OSError(errno.ENOSPC, "Недостаточно места во временном каталоге")
    fd, tmp_name = tempfile.mkstemp(prefix="cookies-backup-", suffix=".sqlite")
    os.close(fd)
    tmp = Path(tmp_name)
    deadline = time.monotonic() + 30

    def check_deadline(status, remaining, total):
        if remaining and time.monotonic() > deadline:
            raise sqlite3.OperationalError("Истёк срок получения снимка cookies.sqlite")
        if status in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED) and time.monotonic() > deadline:
            raise sqlite3.OperationalError("База cookies.sqlite занята")

    try:
        uri = source.resolve().as_uri() + "?mode=ro"
        with closing(sqlite3.connect(uri, uri=True)) as src, closing(sqlite3.connect(tmp)) as dst:
            src.backup(dst, pages=256, progress=check_deadline)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise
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
        if exc.errno in (errno.ENOSPC, errno.EDQUOT):
            raise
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


def _add_profile(zf: zipfile.ZipFile, profile_dir: Path, stats: BackupStats, logger) -> None:
    prefix = f"profiles/{profile_dir.name}"
    lock = utils.ProfileLock(profile_dir)
    try:
        try:
            lock.acquire()
            utils.check_browser_lock(profile_dir, logger)
        except utils.ProfileBusy:
            note = "Профиль занят, согласованность файлов не подтверждена"
            stats.degraded.append(f"{prefix} ({note})")
            stats.record(prefix, "degraded", note)
        _copy_profile_files(zf, profile_dir, stats, logger, prefix)
    finally:
        lock.release()


def _copy_profile_files(zf, profile_dir, stats, logger, prefix):
    for name in PROFILE_FILES:
        _add_file(zf, profile_dir / name, f"{prefix}/{name}", stats, logger)
    data = profile_dir / utils.BROWSER_DATA_DIRNAME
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
            if getattr(exc, "errno", None) == errno.ENOSPC or getattr(exc, "sqlite_errorcode", None) == sqlite3.SQLITE_FULL:
                raise OSError(errno.ENOSPC, "Недостаточно места для снимка") from exc
            if logger:
                logger.warning("%s: sqlite backup не удался (%s), копирую как файл", profile_dir.name, exc)
            _add_file(
                zf, cookies, arcname, stats, logger,
                degraded_reason=f"сырая копия вместо sqlite backup API ({exc})",
            )
            for suffix in ("-wal", "-shm"):
                side = data / (COOKIES_NAME + suffix)
                if side.exists():
                    _add_file(zf, side, f"{prefix}/browser_data/{side.name}", stats, logger)
        finally:
            if tmp is not None:
                tmp.unlink(missing_ok=True)
    for name in BROWSER_FILES:
        path = data / name
        if path.exists():
            _add_file(zf, path, f"{prefix}/browser_data/{name}", stats, logger)

    storage = data / STORAGE_SUBDIR
    if storage.is_dir():
        for path in sorted(storage.rglob("*")):
            if path.is_file():
                _add_file(zf, path, f"{prefix}/browser_data/{path.relative_to(data).as_posix()}", stats, logger)


def _estimate_backup_bytes(profile_dirs: List[Path]) -> int:
    """Предварительная оценка с запасом под заголовки ZIP и опись."""
    total = 4096
    for profile_dir in profile_dirs:
        for name in PROFILE_FILES:
            path = profile_dir / name
            if path.exists():
                total += path.stat().st_size + 512 + len(str(path).encode()) * 4
        data = profile_dir / utils.BROWSER_DATA_DIRNAME
        if not data.is_dir():
            continue
        candidates = [data / COOKIES_NAME, data / (COOKIES_NAME + "-wal"), data / (COOKIES_NAME + "-shm")]
        candidates += [data / name for name in BROWSER_FILES]
        for path in candidates:
            if path.exists():
                total += path.stat().st_size + 512 + len(str(path).encode()) * 4
        storage = data / STORAGE_SUBDIR
        if storage.is_dir():
            total += sum(p.stat().st_size + 512 + len(str(p).encode()) * 4 for p in storage.rglob("*") if p.is_file())
    return total


def _validate_member_names(names):
    """Validate the file namespace before reading members on a Windows restore."""
    files = set()
    directories = {}
    for name in names:
        parts = name.split("/")
        for part in parts:
            if (not part or part[-1] in ". " or any(ord(c) < 32 or c in '\\:*?"<>|' for c in part)
                    or Path(part).is_absolute() or PureWindowsPath(part).is_reserved()):
                raise ValueError("имя записи ZIP несовместимо с Windows")
        key = name.casefold()
        if key in files:
            raise ValueError("повторяющееся имя записи ZIP")
        files.add(key)
        for end in range(1, len(parts)):
            prefix = "/".join(parts[:end])
            if directories.setdefault(prefix.casefold(), prefix) != prefix:
                raise ValueError("конфликт регистра в пути ZIP")
    if files.intersection(directories):
        raise ValueError("файл ZIP также указан как каталог")


def _validate_manifest(manifest, members):
    if not isinstance(manifest, dict):
        raise ValueError("manifest.json должен содержать объект")
    profiles = manifest.get("profiles")
    if not isinstance(profiles, list) or not profiles:
        raise ValueError("пустой или неверный список профилей")
    for name in profiles:
        utils.validate_profile_name(name)
    if len(set(p.casefold() for p in profiles)) != len(profiles):
        raise ValueError("профиль указан несколько раз")
    if manifest.get("missed") != [] or manifest.get("degraded") != []:
        raise ValueError("полнота архива не подтверждена: пропуски, деградация или неполная опись")
    entries = manifest.get("files")
    if not isinstance(entries, list) or type(manifest.get("added")) is not int:
        raise ValueError("неверная опись файлов")
    if len(entries) != manifest["added"] or len(entries) != len(members):
        missing = {e["path"] for e in entries if isinstance(e, dict) and isinstance(e.get("path"), str)} - members
        raise ValueError("размер описи расходится с ZIP; отсутствуют: " + ", ".join(sorted(missing)))
    listed = set()
    for entry in entries:
        if not isinstance(entry, dict) or entry.get("status") != "ok" or not isinstance(entry.get("path"), str):
            raise ValueError("неполная запись в описи")
        listed.add(entry["path"])
    if listed != members:
        raise ValueError("содержимое ZIP расходится с описью")
    for member in members:
        parts = member.split("/")
        if len(parts) < 3 or parts[0] != "profiles" or parts[1] not in profiles:
            raise ValueError("внепрофильный файл в описи")
        relative = "/".join(parts[2:])
        if (relative not in PROFILE_FILES and relative not in {f"browser_data/{n}" for n in (*BROWSER_FILES, COOKIES_NAME)}
                and not relative.startswith("browser_data/storage/default/")):
            raise ValueError("непредусмотренный файл профиля")
    return profiles


def _validate_profile_data(zf, profile_name, members):
    from engine import config, fingerprint_manager

    prefix = f"profiles/{profile_name}/"
    for name in PROFILE_FILES:
        if prefix + name not in members:
            raise ValueError(f"отсутствует {name}")
    for name, validate in (("config.json", config.validate_config), ("proxy.json", utils.parse_proxy_payload)):
        obj = json.loads(zf.read(prefix + name).decode("utf-8-sig"))
        if not isinstance(obj, dict):
            raise ValueError(f"{name}: требуется объект")
        validate(obj)
    obj = json.loads(zf.read(prefix + "fingerprint.json").decode("utf-8-sig"))
    fingerprint_manager._validate_payload(obj, Path(prefix + "fingerprint.json"))
    cookies = prefix + "browser_data/" + COOKIES_NAME
    if cookies in members:
        with tempfile.TemporaryDirectory(prefix="verify-cookies-") as directory:
            tmp = Path(directory) / COOKIES_NAME
            with zf.open(cookies) as source, tmp.open("wb") as target:
                shutil.copyfileobj(source, target)
            with closing(sqlite3.connect(tmp.as_uri() + "?mode=ro", uri=True)) as conn:
                if conn.execute("PRAGMA integrity_check").fetchall() != [("ok",)]:
                    raise ValueError("ошибка целостности cookies.sqlite")
                if not conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='moz_cookies'").fetchone():
                    raise ValueError("в cookies.sqlite отсутствует таблица moz_cookies")


def verify_backup(archive_path: Path) -> dict:
    """Проверить опись, критичные файлы и самостоятельную базу SQLite."""
    result = {"ok": False, "problems": [], "profiles": [], "files": 0}
    try:
        with zipfile.ZipFile(archive_path) as zf:
            names = zf.namelist()
            result["files"] = len(names)
            if any(info.orig_filename != info.filename or stat.S_ISLNK(info.external_attr >> 16) for info in zf.infolist()):
                raise ValueError("Неоднозначная запись ZIP или символическая ссылка")
            _validate_member_names(names)
            if "manifest.json" not in names:
                raise ValueError("отсутствует manifest.json")
            if zf.testzip() is not None:
                raise ValueError("ошибка CRC в архиве")
            manifest = json.loads(zf.read("manifest.json").decode("utf-8-sig"))
            members = set(names) - {"manifest.json"}
            profiles = _validate_manifest(manifest, members)
            result["profiles"] = profiles
            for profile in profiles:
                _validate_profile_data(zf, profile, members)
    except (OSError, ValueError, RuntimeError, EOFError, sqlite3.Error, utils.PortableError,
            zipfile.BadZipFile, zlib.error) as exc:
        result["problems"].append(str(exc))
    else:
        result["ok"] = True
    return result


def create_backup(
    profile_dirs: List[Path],
    *,
    logger=None,
    when: Optional[datetime] = None,
) -> BackupResult:
    """Создаёт архив и возвращает BackupResult. Поднимает OSError при проблемах с записью/integrity."""
    with utils.project_lease(BACKUPS_DIR.parent):
        return _create_backup(profile_dirs, logger, when)


def _create_backup(profile_dirs, logger, when):
    BACKUPS_DIR.mkdir(parents=True, exist_ok=True)
    # Место на диске проверяем ДО создания архива: partial-запись при
    # переполнении хуже честного отказа с понятной причиной.
    needed = _estimate_backup_bytes(profile_dirs)
    try:
        free = shutil.disk_usage(BACKUPS_DIR).free
    except OSError:
        free = None
    if free is not None and free < needed:
        raise OSError(
            f"Недостаточно свободного места в {BACKUPS_DIR}: нужно ~{needed / 1e6:.1f} МБ "
            f"(оценка по исходным файлам), свободно {free / 1e6:.1f} МБ. Архив не создан."
        )
    stamp = (when or datetime.now()).strftime("%Y-%m-%d_%H-%M")
    fd, temp_name = tempfile.mkstemp(prefix=".backup-", suffix=".tmp", dir=BACKUPS_DIR)
    os.close(fd)
    tmp = Path(temp_name)
    stats = BackupStats()
    try:
        with zipfile.ZipFile(tmp, "w", zipfile.ZIP_DEFLATED, compresslevel=6) as zf:
            for profile_dir in profile_dirs:
                _add_profile(zf, profile_dir, stats, logger)
        with zipfile.ZipFile(tmp) as zf:
            profiles = [p.name for p in profile_dirs]
            members = set(zf.namelist())
            for profile in profiles:
                try:
                    _validate_profile_data(zf, profile, members)
                except (ValueError, sqlite3.Error, utils.PortableError) as exc:
                    stats.degraded.append(f"{profile}: {exc}")
        with zipfile.ZipFile(tmp, "a", zipfile.ZIP_DEFLATED) as zf:
            manifest = {
                "created_at": (when or datetime.now()).isoformat(timespec="seconds"),
                "profiles": profiles, "added": stats.added,
                "missed": stats.missed, "degraded": stats.degraded, "files": stats.entries,
            }
            zf.writestr("manifest.json", json.dumps(manifest, ensure_ascii=False, indent=2))
        if stats.partial:
            with zipfile.ZipFile(tmp) as partial:
                if partial.testzip() is not None:
                    raise OSError("Ошибка целостности частичной копии")
        else:
            check = verify_backup(tmp)
            if not check["ok"]:
                raise OSError("Архив не прошёл проверку: " + ", ".join(check["problems"]))
        label = "_partial" if stats.partial else ""
        number = 1
        while True:
            suffix = "" if number == 1 else f"_{number}"
            archive = BACKUPS_DIR / f"backup_{stamp}{label}{suffix}.zip"
            try:
                if os.name == "nt":
                    tmp.rename(archive)  # Windows rejects an existing destination.
                else:
                    os.link(tmp, archive)
                break
            except FileExistsError:
                number += 1
    finally:
        tmp.unlink(missing_ok=True)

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
    parser.add_argument(
        "--verify",
        metavar="АРХИВ",
        help="Read-only проверка существующего архива: можно ли из него восстановиться "
        "(manifest, обязательные файлы, JSON, cookies.sqlite). Exit 0 — годен, 1 — проблемы.",
    )
    args = parser.parse_args(argv)

    logger = utils.setup_logging("backup")

    if args.verify is not None:
        archive = Path(args.verify)
        if not archive.is_file():
            print(f"[ОШИБКА] Архив не найден: {archive}")
            return EXIT_CREATE_FAILED
        result = verify_backup(archive)
        print(f"Проверка архива: {archive}")
        print(f"  профилей: {', '.join(result['profiles']) or '—'}; файлов: {result['files']}")
        if result["ok"]:
            print("  ИТОГ: архив годен к восстановлению (manifest, обязательные файлы, JSON и cookies.sqlite в порядке).")
            logger.info("Backup verify OK: %s", archive)
            return 0
        print("  ИТОГ: архив НЕ годен, проблемы:")
        for problem in result["problems"]:
            print(f"    - {problem}")
        logger.warning("Backup verify FAILED: %s (%s проблем)", archive, len(result["problems"]))
        return EXIT_CREATE_FAILED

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
    print("Включается только: proxy.json, config.json, fingerprint.json, todo.md, cookies.sqlite*,")
    print("logins.json, key4.db, prefs.js, storage/default/ (без кэша) + manifest.json.")
    print()
    print("ВНИМАНИЕ: в архиве пароли прокси и живые сессии аккаунтов в открытом виде!")
    print("Храните backups/ как секрет; для пересылки шифруйте (7z a -p -mhe=on ...).")
    print()

    try:
        result = create_backup(profiles, logger=logger)
    except (OSError, zipfile.BadZipFile, RuntimeError) as exc:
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
