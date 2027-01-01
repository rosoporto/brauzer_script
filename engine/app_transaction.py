"""Crash-resumable application file updates; project leases are held by caller."""
from __future__ import annotations

import fnmatch
import hashlib
import json
import os
import shutil
import tempfile
import uuid
from pathlib import Path

from engine import utils

EXCLUDED_COMMON = {'.git', '.zwork', '.venv', 'venv', 'logs', '__pycache__', 'rewies', 'profiles', 'backups', 'download'}
EXCLUDED_CODE = EXCLUDED_COMMON | {'python', 'camoufox_bin', 'wheelhouse'}


def digest(path):
    with path.open('rb') as stream:
        return hashlib.file_digest(stream, 'sha256').hexdigest()


def scan(root, mode):
    excluded = EXCLUDED_COMMON if mode == 'full' else EXCLUDED_CODE
    files = {}
    def walk(directory):
        for path in directory.iterdir():
            name = path.name.casefold()
            if path.is_symlink() or path.is_junction():
                raise OSError(f'Ссылка в приложении запрещена: {path}')
            if path.is_dir():
                if name in excluded or fnmatch.fnmatch(name, '.profile-build-*'):
                    continue
                walk(path)
            elif path.is_file():
                if name.startswith('.env') or name.endswith(('.pyc', '.pyo')):
                    continue
                rel = path.relative_to(root).as_posix()
                key = rel.casefold()
                if key in files:
                    raise OSError(f'Совпадение имён без учёта регистра: {rel}')
                files[key] = (rel, path)
            else:
                raise OSError(f'Необычный тип файла: {path}')
    walk(root)
    return files


def _atomic_copy(source, target, temp_dir=None):
    target.parent.mkdir(parents=True, exist_ok=True)
    if temp_dir is not None:
        temp_dir.mkdir(parents=True, exist_ok=True)
    fd, name = tempfile.mkstemp(prefix='.application-', dir=temp_dir or target.parent)
    tmp = Path(name)
    try:
        with os.fdopen(fd, 'wb') as out, source.open('rb') as inp:
            shutil.copyfileobj(inp, out)
            out.flush()
            os.fsync(out.fileno())
        shutil.copystat(source, tmp)
        os.replace(tmp, target)
    finally:
        tmp.unlink(missing_ok=True)


def _path(root, rel):
    if root.is_symlink() or root.is_junction():
        raise OSError(f'Ссылка в пути запрещена: {root}')
    if not isinstance(rel, str) or not rel or '\\' in rel or rel.startswith('/'):
        raise OSError('Недопустимый путь в журнале приложения')
    parts = rel.split('/')
    if any(p in ('', '.', '..') or ':' in p for p in parts):
        raise OSError('Недопустимый путь в журнале приложения')
    node = root
    for part in parts:
        node = node / part
        if node.is_symlink() or node.is_junction():
            raise OSError(f'Ссылка в пути запрещена: {node}')
    return node


def _journal(dest):
    marker = dest / '.zwork' / 'application.pending'
    if marker.is_symlink() or marker.is_junction():
        raise OSError('Недопустимая ссылка на журнал')
    data = utils.read_json_file(marker, what='Журнал обновления приложения')
    token = data.get('transaction')
    if not isinstance(token, str) or len(token) != 32 or any(c not in '0123456789abcdef' for c in token):
        raise OSError(f'Старый или повреждённый журнал: {marker}; сохраните его и проверьте историю вручную')
    directory = dest / '.zwork' / 'history' / ('application-' + token)
    for node in (directory.parent, directory):
        if node.is_symlink() or node.is_junction():
            raise OSError('Недопустимая ссылка в истории')
    plan_path = directory / 'plan.json'
    if plan_path.is_symlink() or plan_path.is_junction():
        raise OSError('Недопустимая ссылка на план обновления')
    plan = utils.read_json_file(plan_path, what='План обновления приложения')
    if data.get('plan_hash') != digest(plan_path) or plan.get('version') != 1:
        raise OSError('План обновления повреждён; журнал сохранён')
    if data.get('source') != plan.get('source') or data.get('mode') != plan.get('mode'):
        raise OSError('Журнал не соответствует плану')
    if not isinstance(plan.get('files'), list):
        raise OSError('План обновления повреждён')
    return marker, directory, plan


def calculate(source, dest, mode):
    src, dst = scan(source, mode), scan(dest, mode)
    items = []
    for key in sorted(src.keys() | (dst.keys() if mode == 'mirror' else set())):
        source_entry, dest_entry = src.get(key), dst.get(key)
        if source_entry and dest_entry and source_entry[0] != dest_entry[0]:
            raise OSError('Имена файлов отличаются только регистром; обновление остановлено')
        if source_entry and dest_entry and mode == 'merge' and source_entry[1].stat().st_mtime_ns < dest_entry[1].stat().st_mtime_ns:
            continue
        rel = source_entry[0] if source_entry else dest_entry[0]
        old = digest(dest_entry[1]) if dest_entry else None
        new = digest(source_entry[1]) if source_entry else None
        if old != new:
            items.append({'path': rel, 'before': old, 'after': new,
                          'before_size': dest_entry[1].stat().st_size if dest_entry else 0,
                          'after_size': source_entry[1].stat().st_size if source_entry else 0})
    return items


def estimate(items):
    # Snapshots remain on disk; applying one file also needs a temporary copy.
    return sum(i['before_size'] + i['after_size'] + 8192 for i in items) + max((i['after_size'] for i in items), default=0)


def estimate_resume(folder, plan):
    sizes = []
    for item in plan['files']:
        if item.get('after') is not None:
            path = _path(folder / 'after', item['path'])
            if not path.is_file():
                raise OSError(f'Отсутствует подготовленный файл: {path}')
            sizes.append(path.stat().st_size)
    return max(sizes, default=0) + (4096 if sizes else 0)


def _prepare(source, dest, mode, items=None):
    if items is None:
        items = calculate(source, dest, mode)
    token = uuid.uuid4().hex
    folder = dest / '.zwork' / 'history' / ('application-' + token)
    for node in (dest / '.zwork', folder.parent):
        if node.is_symlink() or node.is_junction():
            raise OSError('Недопустимая ссылка в истории')
    folder.mkdir(parents=True)
    for item in items:
        rel = item['path']
        for root, key, location in ((dest, 'before', 'before'), (source, 'after', 'after')):
            expected = item[key]
            path = _path(root, rel)
            actual = digest(path) if path.is_file() else None
            if actual != expected:
                raise OSError(f'Файл изменился после составления плана: {path}')
            if expected is not None:
                target = _path(folder / location, rel)
                _atomic_copy(path, target)
                if digest(target) != expected or digest(path) != expected:
                    raise OSError(f'Файл изменился при сохранении: {path}')
    for item in items:
        for root, key in ((source, 'after'), (dest, 'before')):
            path = _path(root, item['path'])
            actual = digest(path) if path.is_file() else None
            if actual != item[key]:
                raise OSError(f'Файл изменился при подготовке: {path}')
    plan = {'version': 1, 'source': str(source), 'mode': mode, 'files': items}
    utils.atomic_write_json(folder / 'plan.json', plan)
    marker = dest / '.zwork' / 'application.pending'
    utils.atomic_write_json(marker, {'transaction': token, 'source': str(source), 'mode': mode,
                                     'plan_hash': digest(folder / 'plan.json')})
    return marker, folder, plan


def _apply(dest, folder, plan, *, rollback=False):
    files = plan['files']
    seen = set()
    for item in files:
        rel = item['path']
        if rel.casefold() in seen:
            raise OSError('Повторяющийся путь в плане')
        seen.add(rel.casefold())
        target = _path(dest, rel)
        before, after = item.get('before'), item.get('after')
        for value in (before, after):
            if value is not None and (not isinstance(value, str) or len(value) != 64 or any(c not in '0123456789abcdef' for c in value)):
                raise OSError('Некорректный хеш в плане')
        actual = digest(target) if target.is_file() else None
        if target.exists() and not target.is_file():
            raise OSError(f'Путь занят не файлом: {target}')
        if actual not in (before, after):
            raise OSError(f'Файл изменён после прерывания: {target}')
        for which, value in (('before', before), ('after', after)):
            if value is not None:
                stored = _path(folder / which, rel)
                if not stored.is_file() or digest(stored) != value:
                    raise OSError(f'Повреждён снимок {which}: {rel}')
    desired_key = 'before' if rollback else 'after'
    for item in files:
        rel, expected = item['path'], item[desired_key]
        target = _path(dest, rel)
        actual = digest(target) if target.is_file() else None
        if actual == expected:
            continue
        if expected is None:
            target.unlink()
        else:
            _atomic_copy(_path(folder / desired_key, rel), target, folder / 'work')
    for item in files:
        target = _path(dest, item['path'])
        actual = digest(target) if target.is_file() else None
        if actual != item[desired_key]:
            raise OSError(f'Не совпадает хеш после операции: {target}')


def update(source, dest, mode, items=None):
    marker = dest / '.zwork' / 'application.pending'
    if marker.exists():
        marker, folder, plan = _journal(dest)
        if plan['source'] != str(source) or plan['mode'] != mode:
            raise OSError('Повторите обновление из того же источника и в том же режиме либо выполните откат')
    else:
        marker, folder, plan = _prepare(source, dest, mode, items)
    _apply(dest, folder, plan)
    marker.unlink()
    print(f'Обновление проверено; исходная версия: {folder}')


def rollback(dest):
    marker, folder, plan = _journal(dest)
    _apply(dest, folder, plan, rollback=True)
    marker.unlink()
    print(f'Исходные файлы восстановлены из {folder}')
