# scripts/smoke_live_checks.py — дымовая проверка установки

## Назначение
Постоянная замена разовому смоуку 15.11: любой оператор (владелец, партнёр) одной командой
`.\.venv\Scripts\python.exe scripts\smoke_live_checks.py [--json] [--root ПУТЬ]` проверяет свою установку. Только чтение: БД
открывается `mode=ro`, никаких вызовов Telegram/HH/нейросети, записей в `data/`, касаний процесса бота. Инструкция оператору —
начало `docs/LIVE_CHECKS.md`; у партнёра — шаг 13а `setup/PARTNER_START.md`.

## Методы и зачем
- `run_all(root) -> list[Result]` — собирает все проверки; каждая обёрнута в `run_check` (класс B: сбой проверки = ❌ с причиной
  «сбой проверки: Тип: текст», а не падение скрипта).
- `Result(status, section, what, detail)` — `ok`/`fail`/`skip`; `⏭` = неприменимо на этой установке.
- `parse_log(text) -> LogReport` — чистый разбор лога после ПОСЛЕДНЕГО старта (маркер «Jobbot запущен», блок запуска
  начинается с первой строки «LLM:» прогона; граница не определилась — `boundary=False`, проверки лога ⏭): ERROR/Traceback, «профиль … неполный», `[background] started`, строка `Catalog …`.
- `check_schema`, `check_rejected_not_queued`, `check_cleanup_and_unlisten` — БД (`open_ro`): колонки/индексы `channel_onboard`
  (включая `requested_at`), каналы `rejected` каталога не в очереди онборда, инварианты `cleanup_sets`/`classify_unlisten`.
- `load_install(root)` — конфиг и профили установки без побочных эффектов (порядок слияния как `core.config.load_cfg`).
- `check_negation` (на первом ОДНОСЛОВНОМ слове `role_exclude` профиля: «без X», «Не нужен X» проходят; «X», «Не боишься X», «X, опыт не нужен»
  отсекаются; нет слов или только многословные → ⏭), `check_stop_words`, `check_languages`, `check_countries` (через `part_onboard.form_flow.build_refs`),
  `check_letter_tone` (`text_gen.tone_rules/letter_variant/profile_tone` без нейросети), `check_backup_dry_run`/`judge_backup_output`
  (❌ при коде ≠ 0 или «failed» в выводе; вывод декодирует `decode_console` — UTF-8, иначе OEM-кодовая страница; `powershell -ExecutionPolicy Bypass -File scripts/backup_db.ps1 -DryRun`).
- `format_report`, `json_report`, `exit_code` (0 — нет ❌), `summary_line`.

## Инварианты
- Только чтение; пути — от корня репозитория или `--root`; примеры — фиксированные, ожидания — из профиля/конфига установки
  (нет слов в профиле → ⏭, не ❌ и не подстановка слов владельца).
- Скрипт не запускает бота и не пишет в `data/` (единственное исключение — `backup_db.ps1` при собственной ошибке пишет
  `data/backups/backup.log`).
- Ожидания про состав стартовых строк лога (`Jobbot запущен`, `[background] started`, `Catalog loaded|autoload`) — константы
  в модуле; поменялись тексты в `main.py`/`core/catalog_autoload.py` → поправить `parse_log`.

## Связи
`core.config` (Config, Profile, load_profiles) · `core.text_match` · `core.onboard_form` · `part_onboard.form_flow.build_refs` ·
`core.text_gen` · `part_tg_monitor.channel_onboard` (`cleanup_sets`, `classify_unlisten`, `normalize`) · `scripts/backup_db.ps1`.

## Таблицы
Читает: `channel_onboard`, `channel_catalog`. Не пишет ничего. Тесты — `tests/test_smoke_live_checks.py`.
