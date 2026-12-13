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

from engine import utils  # noqa: E402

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
    return {
        "name": profile_dir.name,
        "proxy": proxy_label,
        "proxy_error": proxy_error,
        "cookies": (data / "cookies.sqlite").exists(),
        "todo_exists": (profile_dir / TODO_NAME).exists(),
        "todo_done": done,
        "todo_total": total,
    }


def main(argv: Optional[list] = None) -> int:
    parser = argparse.ArgumentParser(description="Статус профилей и прогресс чек-листов todo.md.")
    parser.parse_args(argv)

    if not utils.PROFILES_DIR.exists():
        print("Профили не найдены: папки profiles/ нет.")
        return 1
    profiles = [p for p in sorted(utils.PROFILES_DIR.iterdir()) if p.is_dir()]
    if not profiles:
        print("В profiles/ пока нет ни одного профиля.")
        print("Создайте первый: create_profile.bat")
        return 1

    print(f"{'Профиль':<18} {'Прокси':<40} {'Cookies':<14} {'Чек-лист todo.md'}")
    print("-" * 95)
    for profile_dir in profiles:
        status = profile_status(profile_dir)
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

    print()
    print(f"Всего профилей: {len(profiles)}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
