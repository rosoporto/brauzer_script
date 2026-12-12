# Рабочая копия на G:, синхронизация и Git

Дата настройки: 12.12.2026.

## Карта копий

| Копия | Путь | Назначение |
|---|---|---|
| Локальная | `E:\AutoClaw2_projects\brauzer_script` | разработка кода, канонический Git-репозиторий |
| Рабочая | `G:\brauzer_script` | готовая к работе портативная копия: свой Python, Camoufox, GeoIP и профили уже внутри, интернет и системный Python не нужны |

Рабочая копия — обычная папка проекта целиком (не архив): запускается
`G:\brauzer_script\profiles\<имя>\start.bat`, как описано в [../README.md](../README.md).
Первичное создание — полное копирование локальной папки на G: (robocopy), дальше
поддерживается актуальность скриптами синхронизации ниже.

## Синхронизация (локальная ↔ рабочая)

Скрипты в корне локальной копии:

* `sync_to_work.bat` — локальная → рабочая (полное зеркало);
* `sync_from_work.bat` — рабочая → локальная (полное зеркало);
* ядро — `sync_work.ps1 -Direction ToWork|FromWork [-CodeOnly] [-DryRun]`.

Правила:

* зеркало на `robocopy /MIR`: что удалено в источнике, удаляется и в приёмнике;
* **перед синхронизацией закрыть браузер Camoufox в обеих копиях** — занятые
  файлы профиля (`cookies.sqlite` и т.п.) иначе могут не скопироваться;
* никогда не синхронизируются `.git`, `.zwork`, `__pycache__`, `*.pyc`;
* `-CodeOnly` — быстрый режим после правок кода: без `profiles/`, `python/`,
  `camoufox_bin/`, `wheelhouse/`, `backups/`, `logs/`;
* `-DryRun` — показать план (`robocopy /L`), ничего не менять.

Примеры:

```powershell
powershell -ExecutionPolicy Bypass -File .\sync_work.ps1 -Direction ToWork -DryRun
powershell -ExecutionPolicy Bypass -File .\sync_work.ps1 -Direction ToWork -CodeOnly
powershell -ExecutionPolicy Bypass -File .\sync_work.ps1 -Direction FromWork
```

## Git

* Репозиторий инициализирован в **локальной** копии (E:). Первый коммит —
  только код и документация (`engine/`, `*.bat`, `sync_work.ps1`,
  `requirements.txt`, `README.md`, `docs/`).
* `.gitignore` исключает всё остальное осознанно:
  `profiles/` (пароли прокси в открытом виде + живые сессии — главная причина),
  `backups/` (те же секреты в незашифрованных ZIP),
  `python/`, `camoufox_bin/`, `wheelhouse/` (рантайм на ~3 ГБ, восстанавливается
  `setup_portable.bat`), `logs/`, `.zwork/`.
* В рабочей копии `.git` не зеркалится: это снимок на момент первичной копии.
  Коммиты делать в локальной копии; код расходится по файлам синхронизацией,
  история — нет. Если рабочую копию позже понадобиться превратить в полноценный
  клон, её `.git` пересоздаётся из локальной, а не синхронизируется.
* `.gitattributes`: `*.bat`/`*.ps1` — CRLF (иначе cmd.exe выполняет батники
  некорректно, см. [TEST-REPORT.md](TEST-REPORT.md)), остальной код — LF.

## Проверка рабочей копии на G:

```bat
cd G:\brauzer_script
python\python.exe engine\portable.py path   :: все пути — внутрь G:\brauzer_script
python\python.exe engine\status.py          :: профили и прогресс todo.md
python\python.exe engine\launcher.py profiles\acc_01 --close-after 30  :: живой запуск
```

Ожидается: `root`/`browser` указывают на G:, статус показывает `acc_01`,
браузер открывается из `camoufox_bin\` без докачек и закрывается сам.
