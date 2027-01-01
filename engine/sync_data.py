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
def profile_guard(profile, *, create_lock=True):
    ordinary(profile)
    ordinary(profile / utils.BROWSER_DATA_DIRNAME)
    ordinary(profile / utils.BROWSER_DATA_DIRNAME / "parent.lock")
    lock = profile / utils.SESSION_LOCK_NAME
    ordinary(lock)
    with ExitStack() as stack:
        if create_lock or lock.exists():
            stream = stack.enter_context(lock.open("a+b" if create_lock else "r+b"))
            if create_lock:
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


def recover(dest, *, dry_run=False):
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
    if dry_run:
        if not live.exists() and not old.exists():
            raise OSError("Восстановление требует проверки версий в .zwork")
        return kind, live, old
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
    excluded = (".git", ".zwork", ".venv", "venv", "logs", "__pycache__", "rewies", "profiles", "backups", "download")
    def arguments(origin, target):
        return ["robocopy", str(origin), str(target), "/E", "/R:2", "/W:3", "/NP", "/XJ",
                "/XD", *(str(origin / name) for name in excluded), ".profile-build-*",
                "/XF", "*.pyc", "*.pyo", ".env*"]

    args = arguments(source, dest) + ["/L"]
    code = subprocess.run(args, check=False).returncode
    if code >= 8:
        raise OSError(f"Ошибка проверки приложения: robocopy {code}")


def application_operation(source, dest, mode, *, rollback=False, dry_run=False):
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
            marker = dest / '.zwork' / 'application.pending'
            if marker.exists():
                _, folder, plan = app_transaction._journal(dest)
                if plan['source'] != str(source) or plan['mode'] != mode:
                    raise OSError('Журнал относится к другому источнику или режиму')
                items = plan['files']
                required = app_transaction.estimate_resume(folder, plan)
                print('Продолжение сохранённого плана приложения.')
            else:
                items = app_transaction.calculate(source, dest, mode)
                required = app_transaction.estimate(items)
            for item in items:
                action = 'добавление' if item['before'] is None else ('удаление, прежняя версия в историю' if item['after'] is None else 'замена, прежняя версия в историю')
                print(f"app/{item['path']}: {action}")
            require_space(dest, required)
            if not dry_run:
                app_transaction.update(source, dest, mode, items)


def require_space(dest, required):
    free = shutil.disk_usage(dest).free
    print(f"Оценка места: потребуется до {required} байт; свободно {free} байт.")
    if free < required:
        raise OSError("Недостаточно места для переноса; файлы не заменены")


def _inventory_bytes(path, listing):
    total = 0
    for name, fingerprint in listing.items():
        if fingerprint is not None:
            node = path if not name else path / name.lstrip('/')
            total += ((node.stat().st_size + 4095) // 4096) * 4096 + 4096
    return total


def calculate_transfer(groups, state, *, full):
    """План по тем же описям, которые проверяются непосредственно перед публикацией."""
    result = []
    for kind, incoming, existing in groups:
        destinations = {name.casefold(): (name, path) for name, path in existing.items()}
        for name, source in sorted(incoming.items(), key=lambda item: item[0].casefold()):
            matched = destinations.get(name.casefold())
            destination = matched[1] if matched else state.parent / kind / name
            before = inventory(source)
            previous = inventory(destination) if matched else None
            conflict = None
            if previous == before:
                action = 'skip'
            elif not matched:
                action = 'add'
            elif full:
                action = 'replace'
            else:
                action = 'conflict'
                digest = hashlib.sha256(json.dumps(before, sort_keys=True).encode()).hexdigest()
                conflict = state / 'conflicts' / kind / digest / source.name
                check_state_path(state, conflict)
                if conflict.exists():
                    if inventory(conflict) != before:
                        raise OSError('Обнаружена изменённая копия конфликта')
                    action = 'conflict-existing'
            result.append(dict(kind=kind, name=name, source=source, destination=destination,
                               source_inventory=before, dest_inventory=previous, action=action,
                               conflict=conflict,
                               bytes=_inventory_bytes(source, before) if action in ('add', 'replace', 'conflict') else 0))
        if full:
            incoming_names = {name.casefold() for name in incoming}
            for name, path in sorted(existing.items(), key=lambda item: item[0].casefold()):
                if name.casefold() not in incoming_names:
                    result.append(dict(kind=kind, name=name, source=None, destination=path,
                                       source_inventory=None, dest_inventory=inventory(path), action='history', bytes=0))
    return result


def show_transfer_plan(plan):
    labels = {'skip': 'пропуск — одинаковые', 'add': 'добавление',
              'replace': 'замена, прежняя версия в историю', 'conflict': 'конфликт, входящая версия в конфликты',
              'conflict-existing': 'конфликт уже сохранён', 'history': 'перемещение в историю'}
    for item in plan:
        print(f"{item['kind']}/{item['name']}: {labels[item['action']]}")


def preflight_recovery(source, dest, *, mirror):
    pending = []
    for root in (source, dest):
        info = recover(root, dry_run=True)
        if info:
            pending.append((root, *info))
    groups = [(kind, entries(source, kind), entries(dest, kind)) for kind in COLLECTIONS]
    profiles = {path for kind, incoming, existing in groups if kind == 'profiles'
                for path in list(incoming.values()) + list(existing.values())}
    for root, kind, live, old in pending:
        if kind == 'profiles' and old.is_dir():
            profiles.add(old)
    with ExitStack() as checks:
        for profile in sorted(profiles, key=lambda p: str(p).casefold()):
            checks.enter_context(profile_guard(profile, create_lock=False))
        required = 0
        for _, incoming, _ in groups:
            for path in incoming.values():
                required += _inventory_bytes(path, inventory(path))
        for root, _, live, old in pending:
            if root == source and not live.exists() and old.exists():
                required += _inventory_bytes(old, inventory(old))
        if mirror:
            marker = dest / '.zwork' / 'application.pending'
            if marker.exists():
                _, folder, app_plan = app_transaction._journal(dest)
                required += app_transaction.estimate_resume(folder, app_plan)
            else:
                required += app_transaction.estimate(app_transaction.calculate(source, dest, 'full'))
        require_space(dest, required)
    for root, *_ in pending:
        recover(root)


def transfer(source, dest, *, full=False, dry_run=False, mirror=False):
    source, dest = distinct_roots(source, dest)
    if mirror and not ((source / "engine" / "launcher.py").is_file() and (source / "sync_work.ps1").is_file()):
        raise OSError("Источник не является копией приложения")
    with ExitStack() as locks:
        for root in sorted((source, dest), key=lambda p: str(p).casefold()):
            locks.enter_context(project_lease(root, exclusive=True))
        check_application_state(source, dest, mirror=mirror)
        if any((root / '.zwork' / 'pending.json').exists() for root in (source, dest)):
            if dry_run:
                raise OSError('Прерван перенос данных; завершите восстановление перед просмотром плана')
            preflight_recovery(source, dest, mirror=mirror)
        groups = [(kind, entries(source, kind), entries(dest, kind)) for kind in COLLECTIONS]
        if full:
            for kind, incoming, existing in groups:
                if not incoming and existing:
                    raise OSError(f"В источнике нет {kind}, но в приёмнике есть данные. Перенос остановлен.")
        # Hold every profile guard until the entire transfer has finished.
        profiles = {path for kind, incoming, existing in groups if kind == 'profiles'
                    for path in list(incoming.values()) + list(existing.values())}
        guards = {}
        for profile in sorted(profiles, key=lambda p: str(p).casefold()):
            guard = ExitStack()
            locks.callback(guard.close)
            guard.enter_context(profile_guard(profile, create_lock=not dry_run))
            guards[profile] = guard
        plan = calculate_transfer(groups, dest / '.zwork', full=full)
        application_items = None
        application_bytes = 0
        if mirror:
            marker = dest / '.zwork' / 'application.pending'
            if marker.exists():
                _, folder, application_plan = app_transaction._journal(dest)
                if application_plan['source'] != str(source) or application_plan['mode'] != 'full':
                    raise OSError('Журнал относится к другому источнику или режиму')
                application_bytes = app_transaction.estimate_resume(folder, application_plan)
                print('Приложение: продолжение сохранённого плана.')
            else:
                application_items = app_transaction.calculate(source, dest, 'full')
                application_bytes = app_transaction.estimate(application_items)
                print(f'Приложение: изменений файлов — {len(application_items)}.')
        show_transfer_plan(plan)
        required = sum(item['bytes'] for item in plan) + application_bytes
        require_space(dest, required)
        if dry_run:
            return 0
        if mirror:
            app_transaction.update(source, dest, 'full', application_items)
        clean = True
        for item in plan:
            action, source_item, destination = item['action'], item['source'], item['destination']
            if source_item is not None and inventory(source_item) != item['source_inventory']:
                raise OSError(f"Источник изменился после составления плана: {source_item}")
            previous = inventory(destination) if destination.exists() else None
            if previous != item['dest_inventory']:
                raise OSError(f"Приёмник изменился после составления плана: {destination}")
            if action == 'skip':
                continue
            if action == 'conflict-existing':
                if not item['conflict'].exists() or inventory(item['conflict']) != item['source_inventory']:
                    raise OSError('Сохранённая копия конфликта изменилась после составления плана')
                clean = False
                continue
            if item['kind'] == 'profiles' and action in ('replace', 'history'):
                # Windows cannot rename a directory while our own lock file is open.
                guards[destination].close()
            if action == 'history':
                old = dest / '.zwork' / 'history' / uuid.uuid4().hex / destination.name
                check_state_path(dest, old)
                old.parent.mkdir(parents=True)
                destination.rename(old)
            elif not publish(source_item, destination, dest / '.zwork', full=full):
                clean = False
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
            if args.rollback_application and args.dry_run:
                raise OSError('Просмотр отката не поддерживается')
            application_operation(args.source, args.dest, args.application_mode or 'full', rollback=args.rollback_application, dry_run=args.dry_run)
            return 0
        return transfer(args.source, args.dest, full=args.full, dry_run=args.dry_run, mirror=args.full)
    except (OSError, ValueError, KeyError, utils.PortableError) as exc:
        print(f"Перенос остановлен: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
