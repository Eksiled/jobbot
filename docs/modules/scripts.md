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
  `check_letter_block` (`text_gen.neutral_block/voice_block/letter_variant` без нейросети: без манеры — нейтральный блок, с манерой — манера), `check_backup_dry_run`/`judge_backup_output`
  (❌ при коде ≠ 0 или «failed» в выводе; вывод декодирует `decode_console` — UTF-8, иначе OEM-кодовая страница; `powershell -ExecutionPolicy Bypass -File scripts/backup_db.ps1 -DryRun`).
- `check_164(install, conn)` (16.11) — смоук #164 (заявки на вступление) на КОПИИ боевой БД (backup API из `mode=ro`, `copy_db_with_retry`: занята → ⏭) во временном каталоге, пути channel-файлов подменены, Telegram — фейк; 6 пунктов LIVE_CHECKS; порог — `onboard.request_wait_days`.
- `check_150(install, src)` (16.11, подключение; сценарии — `scripts/smoke_150.py` + `scripts/smoke_150_channels.py`) — смоук #150 на
  ВРЕМЕННЫХ БД (пустых; К6 «набор» — на копии боевой через backup API), фейковый Telegram/бот, фиксированное время (`_FixedDatetime`),
  пути `extra/removed/overrides/config.local` подменены на временные (`isolated_paths`, возвращаются и при сбое). Реальные функции
  бота: `form_flow.remind_tick/_remind_off/_offer_shadow/on_callback/start/_clear_inherited_channels`, `form_state.*`, `onboard_gate.decide`,
  `style_gate.ask/style_missing`, `style_flow.menu` (меню без тона), `part_tg_outreach._style_idle_notice`, `core.diagnostics.start_starter_channels/
  queue_existing_subscriptions`, `channel_onboard_io.onboard_loop/pull_pass/check_requested/existing_subs_once`. Пороги (24 ч, тихие часы,
  `daily_cap`, `existing_daily_cap`, квоты стартового набора) — из конфига установки. Чистая установка без профилей → ⏭ у К6 «набор».
- `format_report`, `json_report`, `exit_code` (0 — нет ❌), `summary_line`.
- `scripts/smoke_190.py` (#190 Ч1) — манера в старом модуле писем: `cover_letter`/`outreach_draft` с манерой и без (профиль — копия в памяти, БД `mode=ro` только ради текста вакансии); офлайн — блок «МАНЕРА КАНДИДАТА» есть/нет в промпте, при `JOBBOT_SMOKE_LLM=1` — ещё живые письма в отчёте. Подключён в `smoke_live_checks` (раздел «#190»).
- `scripts/smoke_193.py` (#193) — голос один на человека: перенос манеры/правил профилей в общую запись `person_voice` (синтетика: одинаковые манеры → одна запись и повтор без изменений, разные → конфликт; профили установки → КОПИЯ БД → промпт `cover_letter`/`outreach_draft` каждого профиля содержит блок манеры, LLM — заглушка). Профили читаются в памяти, боевые `data/`/`config/` не пишутся; подключение — `smoke_live_checks.check_193` (раздел «#193»).
- `scripts/legacy_letters_eval.py` (17.11) — прогон СТАРОГО модуля писем на настоящих откликах владельца: 12 ушедших HH/TG-откликов из КОПИИ БД (`mode=ro`), текст HH читается анонимно со страницы вакансии, письма — `cover_letter` / `outreach_draft` на модели установки; отчёт `.md` локально. Чистые части: `best_profile_key`, `pick_mix`, `line_report`, `bare_ending`.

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

**Смоук #7/#251 (`scripts/smoke_251.py`, подключён в `smoke_live_checks.check_251`):** офлайн (фейковый клиент и пауза) — гейт резолвов (сериализация, пауза, бюджет с резервом аутрича, общий FloodWait), `_prepare` без контакта → `no_contact` без сети/отправки, подсчёт «адресат только из автора поста» по БД `mode=ro`.

## Таблицы
Читает: `channel_onboard`, `channel_catalog`. Не пишет ничего. Тесты — `tests/test_smoke_live_checks.py`, `tests/test_smoke_150.py` (чистые части, мутации «смоук умеет падать», изоляция путей; реальную `data/` не читают).
