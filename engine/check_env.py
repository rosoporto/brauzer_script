"""Проверка ФАКТИЧЕСКИ установленного окружения против requirements.txt.

В отличие от check_uv_lock.ps1 (декларации pyproject/uv.lock), здесь
сверяются реально установленные версии в portable python/:
- версия интерпретатора == 3.12.x;
- importlib.metadata.version каждого пакета из requirements.txt == закреплённой;
- импортируются camoufox, playwright, maxminddb.

Exit: 0 — окружение соответствует, 1 — расхождения (список печатается).
Батник-обёртка: check_env.bat. Вызывается также из setup_portable.bat
после шага установки пакетов.
"""

from __future__ import annotations

import importlib.metadata
import sys
from pathlib import Path


def parse_requirements(path: Path) -> dict[str, str]:
    pins: dict[str, str] = {}
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        line = line.split(";")[0].strip()
        if "==" not in line:
            continue
        name, version = line.split("==", 1)
        pins[name.strip()] = version.strip()
    return pins


def main(argv: list[str] | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    root = Path(__file__).resolve().parent.parent
    req_path = Path(argv[0]) if argv else root / "requirements.txt"

    problems: list[str] = []

    if sys.version_info[:2] != (3, 12):
        problems.append(
            f"версия Python {sys.version_info.major}.{sys.version_info.minor} != требуемой 3.12.x"
        )

    pins = parse_requirements(req_path)
    for name, expected in sorted(pins.items()):
        try:
            actual = importlib.metadata.version(name)
        except importlib.metadata.PackageNotFoundError:
            problems.append(f"{name}: не установлен (требуется {expected})")
            continue
        if actual != expected:
            problems.append(f"{name}: установлена {actual}, требуется {expected}")

    for module in ("camoufox", "playwright", "maxminddb"):
        try:
            __import__(module)
        except Exception as exc:  # noqa: BLE001 - диагностическая проверка
            problems.append(f"import {module} failed: {exc}")

    if problems:
        print(f"Окружение НЕ соответствует {req_path.name} ({len(problems)} проблем):")
        for problem in problems:
            print(f"  - {problem}")
        print("Лечится: setup_portable.bat --upgrade")
        return 1

    print(f"OK: окружение соответствует requirements.txt ({len(pins)} пакетов, Python {sys.version_info.major}.{sys.version_info.minor})")
    return 0


if __name__ == "__main__":
    sys.exit(main())
