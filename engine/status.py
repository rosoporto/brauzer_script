"""Сводная таблица прогресса по всем профилям из profiles/.

Для каждого профиля: задан ли прокси (маскированно), есть ли файл cookies.sqlite
(это факт наличия файла, а не доказательство действующего входа), сколько
пунктов чек-листа todo.md выполнено.

Запуск: status.bat или `python engine\\status.py`
"""

from __future__ import annotations

import argparse
import re
import sys
from pathlib import Path
from typing import Optional

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from engine import config as app_config, utils  # noqa: E402

TODO_NAME = "todo.md"
_CHECKED = re.compile(r"^\s*-\s*\[x\]", re.IGNORECASE | re.MULTILINE)
_UNCHECKED = re.compile(r"^\s*-\s*\[\s\]", re.MULTILINE)


def todo_progress(profile_dir: Path) -> tuple[int, int]:
    """(выполнено, всего) по чекбоксам todo.md; (0, 0), если файла нет."""
    path = profile_dir / TODO_NAME
    if not path.exists():
        return 0, 0
    text = path.read_text(encoding="utf-8", errors="replace")
    done = len(_CHECKED.findall(text))
    total = done + len(_UNCHECKED.findall(text))
    return done, total


def profile_status(profile_dir: Path) -> dict:
    proxy_label = "нет"
    proxy_error = None
    try:
        proxy = utils.load_proxy(profile_dir)
        if proxy:
            proxy_label = utils.mask_proxy(proxy)
        elif not (profile_dir / utils.PROXY_FILENAME).exists():
            proxy_label = "не настроен"
    except utils.PortableError as exc:
        proxy_label = "ошибка"
        proxy_error = str(exc)

    data = profile_dir / utils.BROWSER_DATA_DIRNAME
    done, total = todo_progress(profile_dir)
    group, group_error = None, None
    try:
        path = profile_dir / utils.CONFIG_FILENAME
        config = utils.read_json_file(path, what="Конфигурация профиля") if path.exists() else {}
        group = app_config.normalize_group(config.get("group"))
    except utils.PortableError as exc:
        group_error = str(exc)
    return {
        "name": profile_dir.name,
        "group": group,
        "group_error": group_error,
        "proxy": proxy_label,
        "proxy_error": proxy_error,
        "cookies": (data / "cookies.sqlite").exists(),
        "todo_exists": (profile_dir / TODO_NAME).exists(),
        "todo_done": done,
        "todo_total": total,
    }


def set_group(profile_dir: Path, group: Optional[str], expected_group: Optional[str] = None) -> None:
    group = app_config.normalize_group(group)
    lock = utils.ProfileLock(profile_dir)
    try:
        lock.acquire()
        utils.check_browser_lock(profile_dir)
        path = profile_dir / utils.CONFIG_FILENAME
        data = utils.read_json_file(path, what="Конфигурация профиля") if path.exists() else {}
        if expected_group is not None:
            previous = app_config.normalize_group(data.get("group"))
            if (previous or "").casefold() != expected_group.casefold():
                raise utils.ConfigError("Группа профиля уже изменилась; обновите список и повторите.")
        data["group"] = group
        app_config.validate_config(data)
        utils.atomic_write_json(path, data)
    finally:
        lock.release()


def show_profiles() -> int:
    if not utils.PROFILES_DIR.exists():
        print("Профили не найдены: папки profiles/ нет.")
        return 1
    profiles = [p for p in sorted(utils.PROFILES_DIR.iterdir()) if p.is_dir()]
    if not profiles:
        print("В profiles/ пока нет ни одного профиля.")
        print("Создайте первый: create_profile.bat")
        return 1

    statuses = [profile_status(profile_dir) for profile_dir in profiles]
    statuses.sort(key=lambda s: (s["group"] is None, (s["group"] or "").casefold(), s["name"].casefold()))
    current = object()
    for status in statuses:
        group_key = status["group"].casefold() if status["group"] else None
        if group_key != current:
            current = group_key
            print(f"\nГруппа: {status['group'] or 'Без группы'}")
            print(f"{'Профиль':<18} {'Прокси':<40} {'Cookies':<14} {'Чек-лист todo.md'}")
            print("-" * 95)
        cookies_label = "cookies: есть" if status["cookies"] else "cookies: нет"
        if status["todo_exists"]:
            progress = f"{status['todo_done']}/{status['todo_total']}"
        else:
            progress = "нет todo.md"
        print(
            f"{status['name']:<18} {str(status['proxy'])[:39]:<40} {cookies_label:<14} {progress}"
        )
        if status["proxy_error"]:
            print(f"{'':<18} ошибка прокси: {status['proxy_error']}")
        if status["group_error"]:
            print(f"{'':<18} ошибка чтения группы: {status['group_error']}")

    print()
    print(f"Всего профилей: {len(profiles)}")
    return 0


def _menu() -> None:
    while True:
        try:
            choice = input("\n1 — назначить группу профилю; 2 — переименовать группу; Enter — выход: ").strip()
            if not choice:
                return
            if choice == "1":
                name = input("Имя профиля из списка: ").strip()
                profiles = {p.name: p for p in utils.PROFILES_DIR.iterdir() if p.is_dir()}
                if name not in profiles:
                    print("Профиль не найден. Укажите имя из списка с учётом регистра.")
                    continue
                group = input("Название группы (пустая строка — убрать группу): ")
                set_group(profiles[name], group)
                print("Группа профиля сохранена.")
                show_profiles()
            elif choice == "2":
                old = app_config.normalize_group(input("Текущее название группы: "))
                if not old:
                    print("Укажите название существующей группы.")
                    continue
                new = app_config.normalize_group(input("Новое название группы (Enter — отмена): "))
                if not new:
                    print("Переименование отменено.")
                    continue
                profiles = [p for p in utils.PROFILES_DIR.iterdir() if p.is_dir()]
                groups = [(p, profile_status(p)["group"]) for p in profiles]
                matches = [p for p, group in groups if (group or "").casefold() == old.casefold()]
                if not matches:
                    print("Группа не найдена.")
                    continue
                if new.casefold() != old.casefold() and any((group or "").casefold() == new.casefold() for _, group in groups):
                    print("Группа с таким названием уже существует. Выберите другое название.")
                    continue
                changed = 0
                for profile in matches:
                    try:
                        set_group(profile, new, expected_group=old)
                        changed += 1
                    except (utils.PortableError, OSError) as exc:
                        print(f"Не удалось изменить профиль {profile.name}: {exc}")
                print(f"Обновлено профилей: {changed} из {len(matches)}.")
                show_profiles()
            else:
                print("Введите 1, 2 или нажмите Enter.")
        except EOFError:
            return
        except (utils.PortableError, OSError) as exc:
            print(f"[ОШИБКА] {exc}")


def main(argv: Optional[list] = None) -> int:
    parser = argparse.ArgumentParser(description="Статус профилей и прогресс чек-листов todo.md.")
    parser.parse_args(argv)
    result = show_profiles()
    if result == 0 and sys.stdin.isatty():
        _menu()
    return result


if __name__ == "__main__":
    sys.exit(main())
