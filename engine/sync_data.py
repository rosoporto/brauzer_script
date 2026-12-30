"""Перенос закрытых профилей и архивов целыми версиями под блокировками обеих копий."""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import subprocess
import shutil
import stat
import sys
import tempfile
import time
import uuid
from contextlib import ExitStack, contextmanager
from pathlib import Path

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from engine import utils
from engine import app_transaction
from engine.transfer_lock import project_lease

COLLECTIONS = ("profiles", "backups")
LOCK_PATHS = {f"/{utils.SESSION_LOCK_NAME}".casefold(), f"/{utils.BROWSER_DATA_DIRNAME}/parent.lock".casefold()}


def ordinary(path: Path):
    if path.is_symlink() or path.is_junction():
        raise OSError(f"Переход через ссылку запрещён: {path}")


def check_state_path(root, path):
    """Не переходить по junction внутри служебного каталога."""
    for parent in (path, *path.parents):
        if parent == root:
            break
        ordinary(parent)


def distinct_roots(source, dest):
    for path in (source, dest):
        for parent in (path, *path.parents):
            ordinary(parent)
    source, dest = source.resolve(strict=True), dest.resolve(strict=True)
    if any(source.samefile(p) for p in (dest, *dest.parents)) or any(dest.samefile(p) for p in source.parents):
        raise OSError("Корни переноса совпадают или вложены")
    return source, dest


def inventory(path: Path):
    """Сверяем также пустые каталоги. Файлы блокировки не входят в версию."""
    result = {}

    def visit(node, name):
        ordinary(node)
        if node.is_dir():
            result[name] = None
            for child in node.iterdir():
                if child.name.casefold() == ".env":
                    raise OSError("Обнаружен локальный .env внутри данных. Перенос остановлен.")
                relative = name + "/" + child.name
                if relative.casefold() not in LOCK_PATHS:
                    visit(child, relative)
        elif node.is_file():
            with node.open("rb") as stream:
                result[name] = hashlib.file_digest(stream, "sha256").hexdigest()
        else:
            raise OSError(f"Необычный тип файла: {node}")
    visit(path, "")
    return result


@contextmanager
def profile_guard(profile):
    ordinary(profile)
    ordinary(profile / utils.BROWSER_DATA_DIRNAME)
    ordinary(profile / utils.BROWSER_DATA_DIRNAME / "parent.lock")
    lock = profile / utils.SESSION_LOCK_NAME
    ordinary(lock)
    with ExitStack() as stack:
        stream = stack.enter_context(lock.open("a+b"))
        stream.seek(0, 2)
        if stream.tell() == 0:
            stream.write(b"\0")
            stream.flush()
        stream.seek(0)
        utils._lock_byte(stream)
        stack.callback(utils._unlock_byte, stream)
        parent = profile / utils.BROWSER_DATA_DIRNAME / "parent.lock"
        if parent.exists() and sys.platform == "win32":
            import ctypes
            from ctypes import wintypes
            kernel = ctypes.WinDLL("kernel32", use_last_error=True)
            create = kernel.CreateFileW
            create.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, wintypes.LPVOID, wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE]
            create.restype = wintypes.HANDLE
            handle = create(str(parent), 0x80000000, 0, None, 3, 0x80, None)
            if handle == ctypes.c_void_p(-1).value:
                raise OSError("Профиль браузера занят или недоступен")
            stack.callback(kernel.CloseHandle, wintypes.HANDLE(handle))
        else:
            utils.check_browser_lock(profile)
        yield


def check_idle(profile):
    with profile_guard(profile):
        pass


def entries(root, kind):
    folder = root / kind
    ordinary(folder)
    if not folder.exists():
        return {}
    result = {}
    for path in folder.iterdir():
        ordinary(path)
        if path.name.casefold() == ".env":
            continue
        if kind == "profiles":
            if not path.is_dir():
                continue
        elif not path.is_file() or path.suffix.lower() != ".zip":
            continue
        if any(existing.casefold() == path.name.casefold() for existing in result):
            raise OSError(f"Имена в {folder} совпадают без учёта регистра")
        result[path.name] = path
    return result


def tree_digest(path):
    return hashlib.sha256(json.dumps(inventory(path), sort_keys=True).encode()).hexdigest()


def rename_retry(source, destination):
    for attempt in range(6):
        try:
            source.rename(destination)
            return
        except OSError as exc:
            if getattr(exc, "winerror", None) not in (5, 32) or attempt == 5:
                raise
            time.sleep(0.2 * (attempt + 1))


def recover(dest):
    state = dest / ".zwork"
    journal = state / "pending.json"
    ordinary(journal)
    if not journal.exists():
        return
    try:
        item = utils.read_json_file(journal, what="Журнал переноса")
        kind, name, token = item["kind"], item["name"], item["version"]
        expected = item.get("expected")
        if (not all(isinstance(v, str) for v in (kind, name, token)) or kind not in COLLECTIONS
                or Path(name).name != name or name in (".", "..") or uuid.UUID(token).hex != token
                or (expected is not None and (not isinstance(expected, str) or len(expected) != 64
                    or any(c not in "0123456789abcdef" for c in expected)))):
            raise ValueError("неверные поля")
    except (utils.PortableError, KeyError, TypeError, ValueError) as exc:
        raise ValueError(f"Повреждён журнал {journal}. Проверьте версии в {state / 'history'}") from exc
    live = dest / kind / name
    old = state / "history" / token / name
    for path in (live.parent, live, old.parent.parent, old.parent, old):
        ordinary(path)
    if live.exists() and old.exists() and (expected is None or tree_digest(live) != expected):
        raise OSError(f"Непроверенная версия {live}. Прежняя версия сохранена в {old}; журнал {journal} сохранён.")
    if not live.exists() and old.exists():
        rename_retry(old, live)
    if not live.exists():
        raise OSError("Восстановление требует проверки версий в .zwork")
    journal.unlink()


def publish(source, destination, state, *, full):
    before = inventory(source)
    if destination.exists() and inventory(destination) == before:
        return True
    with tempfile.TemporaryDirectory(prefix="transfer-", dir=state) as work:
        staged = Path(work) / source.name
        if source.is_dir():
            def ignored(folder, names):
                base = Path(folder).relative_to(source)
                return [name for name in names if name.casefold() == ".env"
                        or "/" + (base / name).as_posix().casefold() in LOCK_PATHS]
            shutil.copytree(source, staged, symlinks=True, ignore=ignored)
        else:
            shutil.copy2(source, staged)
        if inventory(staged) != before or inventory(source) != before:
            raise OSError("Исходные данные изменились во время копирования")
        files = [staged] if staged.is_file() else (p for p in staged.rglob("*") if p.is_file())
        for file in files:
            mode = file.stat().st_mode
            try:
                if not mode & stat.S_IWRITE:
                    file.chmod(mode | stat.S_IWRITE)
                with file.open("r+b") as stream:
                    os.fsync(stream.fileno())
            finally:
                if not mode & stat.S_IWRITE:
                    file.chmod(mode)
        destination.parent.mkdir(exist_ok=True)
        if not destination.exists():
            staged.rename(destination)
            return True

        # Обычный перенос оставляет обе версии для разбора конфликта.
        # Имя по описи позволяет безопасно повторить ту же операцию.
        if not full:
            digest = hashlib.sha256(json.dumps(before, sort_keys=True).encode()).hexdigest()
            conflict = state / "conflicts" / destination.parent.name / digest / source.name
            check_state_path(state, conflict)
            conflict.parent.mkdir(parents=True, exist_ok=True)
            if conflict.exists():
                if inventory(conflict) != before:
                    raise OSError("Обнаружена изменённая копия конфликта")
            else:
                staged.rename(conflict)
            print(f"Конфликт: сохранены {destination} и {conflict}")
            return False

        token = uuid.uuid4().hex
        old = state / "history" / token / destination.name
        check_state_path(state, old)
        old.parent.mkdir(parents=True)
        journal = state / "pending.json"
        expected = hashlib.sha256(json.dumps(before, sort_keys=True).encode()).hexdigest()
        utils.atomic_write_json(journal, dict(kind=destination.parent.name, name=destination.name, version=token, expected=expected))
        try:
            rename_retry(destination, old)
        except OSError:
            journal.unlink()
            raise
        try:
            rename_retry(staged, destination)
        except OSError:
            if not destination.exists():
                rename_retry(old, destination)
                journal.unlink()
            raise
        journal.unlink()
        return True


def check_application_state(source, dest, *, mirror):
    """Only a retry from the original source may use an unfinished installation."""
    for root in (source, dest):
        marker = root / ".zwork" / "application.pending"
        ordinary(marker)
        if not marker.exists():
            continue
        if root == dest and mirror:
            pending = utils.read_json_file(marker, what="Журнал обновления приложения")
            if pending.get("source") == str(source):
                continue
        raise OSError(f"Повторите -Full из прежнего источника в прежнем направлении. Журнал: {marker}")


def mirror_application(source, dest, dry_run):
    if not dry_run:
        app_transaction.update(source, dest, 'full')
        return
    excluded = (".git", ".zwork", ".venv", "venv", "logs", "__pycache__", "rewies", "profiles", "backups")
    def arguments(origin, target):
        return ["robocopy", str(origin), str(target), "/E", "/R:2", "/W:3", "/NP", "/XJ",
                "/XD", *(str(origin / name) for name in excluded), ".profile-build-*",
                "/XF", "*.pyc", "*.pyo", ".env*"]

    args = arguments(source, dest) + ["/L"]
    code = subprocess.run(args, check=False).returncode
    if code >= 8:
        raise OSError(f"Ошибка проверки приложения: robocopy {code}")


def application_operation(source, dest, mode, *, rollback=False):
    source, dest = distinct_roots(source, dest)
    with ExitStack() as locks:
        for root in sorted((source, dest), key=lambda p: str(p).casefold()):
            locks.enter_context(project_lease(root, exclusive=True))
        for root in (source, dest):
            if (root / '.zwork' / 'pending.json').exists():
                raise OSError('Прерван перенос профиля; сначала завершите восстановление данных')
        source_marker = source / '.zwork' / 'application.pending'
        if source_marker.exists():
            raise OSError('Источник содержит незавершённое обновление')
        if rollback:
            app_transaction.rollback(dest)
        else:
            app_transaction.update(source, dest, mode)


def transfer(source, dest, *, full=False, dry_run=False, mirror=False):
    source, dest = distinct_roots(source, dest)
    if mirror and not ((source / "engine" / "launcher.py").is_file() and (source / "sync_work.ps1").is_file()):
        raise OSError("Источник не является копией приложения")
    with ExitStack() as locks:
        if dry_run:
            for root in sorted((source, dest), key=lambda p: str(p).casefold()):
                locks.enter_context(project_lease(root))
        else:
            for root in sorted((source, dest), key=lambda p: str(p).casefold()):
                locks.enter_context(project_lease(root, exclusive=True))
            check_application_state(source, dest, mirror=mirror)
            recover(source)
            recover(dest)
        groups = [(kind, entries(source, kind), entries(dest, kind)) for kind in COLLECTIONS]
        history = dest / ".zwork" / "history"
        if history.is_dir():
            print(f"Предыдущие версии хранятся в {history}; свободно {shutil.disk_usage(dest).free // (1024 * 1024)} МиБ.")
        if full:
            for kind, incoming, existing in groups:
                if not incoming and existing:
                    raise OSError(f"В источнике нет {kind}, но в приёмнике есть данные. Перенос остановлен.")
        if mirror:
            mirror_application(source, dest, dry_run)
        clean = True
        for kind, incoming, existing in groups:
            for name, item in incoming.items():
                if dry_run:
                    print(f"Проверка описи при переносе: {kind}/{name}")
                    continue
                if kind == "profiles":
                    with profile_guard(item):
                        target = dest / kind / name
                        if target.exists():
                            check_idle(target)
                        if not publish(item, target, dest / ".zwork", full=full):
                            clean = False
                elif not publish(item, dest / kind / name, dest / ".zwork", full=full):
                    clean = False
            if full and not dry_run:
                for name in existing.keys() - incoming.keys():
                    if any(name.casefold() == key.casefold() for key in incoming):
                        continue
                    # Одна операция rename: после прерывания доступна ровно одна копия.
                    if kind == "profiles":
                        check_idle(existing[name])
                    old = dest / ".zwork" / "history" / uuid.uuid4().hex / name
                    check_state_path(dest, old)
                    old.parent.mkdir(parents=True)
                    existing[name].rename(old)
        return 0 if clean else 2


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", type=Path)
    parser.add_argument("dest", type=Path)
    parser.add_argument("--check-roots", action="store_true")
    parser.add_argument("--full", action="store_true")
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument('--application-mode', choices=['mirror', 'merge'])
    parser.add_argument('--rollback-application', action='store_true')
    args = parser.parse_args(argv)
    try:
        if args.check_roots:
            distinct_roots(args.source, args.dest)
            return 0
        if args.application_mode or args.rollback_application:
            application_operation(args.source, args.dest, args.application_mode or 'full', rollback=args.rollback_application)
            return 0
        return transfer(args.source, args.dest, full=args.full, dry_run=args.dry_run, mirror=args.full)
    except (OSError, ValueError, KeyError, utils.PortableError) as exc:
        print(f"Перенос остановлен: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
