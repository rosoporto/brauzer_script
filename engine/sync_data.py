"""Перенос закрытых профилей и архивов целыми версиями под блокировками обеих копий."""
from __future__ import annotations

import argparse
import hashlib
import json
import subprocess
import shutil
import sys
import tempfile
import uuid
from contextlib import ExitStack
from pathlib import Path

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from engine import utils
from engine.transfer_lock import project_lease

COLLECTIONS = ("profiles", "backups")
LOCK_PATHS = {"/profile.session.lock", "/browser_data/parent.lock"}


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


def check_idle(profile):
    ordinary(profile)
    ordinary(profile / utils.BROWSER_DATA_DIRNAME)
    ordinary(profile / utils.BROWSER_DATA_DIRNAME / "parent.lock")
    utils.check_browser_lock(profile)
    lock = profile / utils.SESSION_LOCK_NAME
    if lock.exists():
        ordinary(lock)
        with lock.open("r+b") as stream:
            utils._lock_byte(stream)
            utils._unlock_byte(stream)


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
            check_idle(path)
        elif not path.is_file() or path.suffix.lower() != ".zip":
            continue
        result[path.name] = path
    return result


def recover(dest):
    state = dest / ".zwork"
    journal = state / "pending.json"
    ordinary(journal)
    if not journal.exists():
        return
    item = utils.read_json_file(journal, what="Журнал переноса")
    kind, name, token = item["kind"], item["name"], item["version"]
    if kind not in COLLECTIONS or Path(name).name != name or name in (".", "..") or uuid.UUID(token).hex != token:
        raise ValueError("Некорректный журнал переноса")
    live = dest / kind / name
    old = state / "history" / token / name
    for path in (live.parent, live, old.parent.parent, old.parent, old):
        ordinary(path)
    if not live.exists() and old.exists():
        old.rename(live)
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
        utils.atomic_write_json(journal, dict(kind=destination.parent.name, name=destination.name, version=token))
        destination.rename(old)
        staged.rename(destination)
        journal.unlink()
        return True


def mirror_application(source, dest, dry_run):
    args = ["robocopy", str(source), str(dest), "/MIR", "/R:2", "/W:3", "/NP", "/XJ",
            "/XD", ".git", ".zwork", "__pycache__", "rewies", ".profile-build-*", "profiles", "backups",
            "/XF", "*.pyc", "*.pyo", ".env"]
    if dry_run:
        args.append("/L")
    code = subprocess.run(args, check=False).returncode
    if code >= 8:
        raise OSError(f"Ошибка копирования приложения: robocopy {code}")


def transfer(source, dest, *, full=False, dry_run=False, mirror=False):
    source, dest = distinct_roots(source, dest)
    with ExitStack() as locks:
        if not dry_run:
            for root in sorted((source, dest), key=lambda p: str(p).casefold()):
                locks.enter_context(project_lease(root, exclusive=True))
            recover(source)
            recover(dest)
        groups = [(kind, entries(source, kind), entries(dest, kind)) for kind in COLLECTIONS]
        if mirror:
            mirror_application(source, dest, dry_run)
        clean = True
        for kind, incoming, existing in groups:
            for name, item in incoming.items():
                if dry_run:
                    print(f"Проверка описи при переносе: {kind}/{name}")
                    continue
                if not publish(item, dest / kind / name, dest / ".zwork", full=full):
                    clean = False
            if full and not dry_run:
                for name in existing.keys() - incoming.keys():
                    if any(name.casefold() == key.casefold() for key in incoming):
                        continue
                    # Одна операция rename: после прерывания доступна ровно одна копия.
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
    args = parser.parse_args(argv)
    try:
        if args.check_roots:
            distinct_roots(args.source, args.dest)
            return 0
        return transfer(args.source, args.dest, full=args.full, dry_run=args.dry_run, mirror=args.full)
    except (OSError, ValueError, KeyError, utils.PortableError) as exc:
        print(f"Перенос остановлен: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
