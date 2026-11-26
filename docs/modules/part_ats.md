# part_ats — открытые доски вакансий: фиды удалёнки (слайс 1, #102, 26.11)

## Назначение
Фоновый сбор удалённых вакансий из открытых фидов **Himalayas** и **Jobicy** (без логина и ключей) → фильтр кодом по профилю
(слова роли в названии, страны, свежесть) → тот же мультипрофильный LLM-скоринг, что у Хабра (v1 + v2 в тени) → карточка
владельцу. **Отклик — руками** по исходной ссылке фида. **Выключено по умолчанию** (`ats.enabled=false`, решение «5а»);
включает оператор: `/panel` → «🌍 Фиды удалёнки ▸» → «📥 Сбор (фон)» (`p_ats` / `p_ats_toggle`, `set_override(['ats','enabled'])`,
без рестарта — `ats_loop` перечитывает флаг каждый круг).

Решения владельца 26.11 по плану `docs/plans/ats-102-plan.md`: «1а» (слайс 1 = каркас + Himalayas + Jobicy; ATS-доски
Greenhouse/Lever/Ashby — слайс 2, Workable/BambooHR/Personio — слайс 3), «2а» (список досок — `data/ats_boards.yaml` вне git,
скрипт импорта — со слайсом 2: каркас слайса 1 его не читает), «3а» (фиды раз в 6 ч), «4а» (без LLM-гейта: на сборе только
код, нейросеть оценивает прошедших), «5а» (выкл по умолчанию), «6а» (удалёнка с привязкой к стране — по `relocation_ready`).
Условия фидов (ToS) — `docs/DECISIONS.md` §4 и план, раздел 1.

## Под-сервисы
### `sources/` — слой источника (I/O)
- `BoardVacancy` (dataclass: source, ext_id, title, company, locations — кортеж стран/регионов, пусто = без ограничений,
  url — ссылка отклика БЕЗ изменений, posted_at ISO UTC, salary, description) · `BoardSource` (`typing.Protocol`: `name`,
  `fetch(queries) -> list[BoardVacancy]`, блокирующий — runner зовёт в `asyncio.to_thread`). **Зачем:** ATS-доски слайса 2
  встают ещё одним источником без правки runner.
- `BoardUnavailable(retry_after)` — 429/5xx/403/таймаут/сеть/битый JSON/слишком большой ответ: **транзиент** (класс B), проход
  этого источника прерывается, ничего не помечается отрицательно. `get_json(url)` — stdlib `urllib`, таймаут 20 с, общий UA без
  личных данных, кап ответа 10 МБ, разбор `Retry-After`. `make_sources(cfg)` — по `ats.feeds` (неизвестное имя → `ValueError`).
  `SOURCE_TITLES` / `SOURCE_SITES` — подпись источника для атрибуции.
- `HimalayasSource` (`himalayas.py`) — `GET /jobs/api/search?q=<роль>&sort=recent&page=N`: запросы = роли профилей
  (`part_linkedin.logic.default_queries`), не больше `himalayas_max_queries`, страниц `himalayas_max_pages`; запрос обрывается
  на пустой странице или когда вся страница старше `max_age_days`. Пауза `request_pause` между ВСЕМИ запросами.
- `JobicySource` (`jobicy.py`) — `GET /api/v2/remote-jobs?count=<jobicy_count>` без фильтров (фильтрует наш код, без слов
  под владельца); 100 свежих ≈ 3–4 ч, поэтому листает `cursor=<nextCursor>` до `jobicy_max_pages`, стоп — устаревшая страница
  или все id уже известны (`known`). Условия Jobicy: синхронизация не чаще раза в час — runner держит жёсткий минимум 1 ч
  (kv `ats_last_fetch:jobicy`, пишется только после успешного прохода), пауза между страницами ≥ 1 с.

### `logic.py` — чистое (без I/O), тесты `tests/test_ats_logic.py`
- `parse_himalayas(payload)` / `parse_jobicy(payload)` — терпимый разбор (без id/названия → пропуск; HTML описания → текст;
  `pubDate` эпоха/ISO; з/п — если есть). `is_fresh` (нет даты → свежая), `ext_key`.
- `title_gate(title, profiles, stop_words, negation)` — профили, чьи `filter_keywords` есть в НАЗВАНИИ и нет `role_exclude`
  (переиспользует TG-гейт `part_tg_monitor.filtering.profile_keyword_gate`, по границе слова; своих списков нет).
- `location_verdict(locations, allowed, resolver, region_aliases, anywhere_words, cfg)` → True/False/None: пусто или слово из
  `ats.anywhere_words` → True; страна → `part_linkedin.logic.location_in_profile_countries` (страны профилей:
  `location_country` + `relocation_ready`, `profile_country_set`); регион из `ats.region_aliases` (Europe → EU, EMEA → EU+MENA;
  группы — `scoring_v2.country_groups`) → пересечение со странами профилей; иначе None. Любой True → True, все False → False
  (`filtered`, причина `geo`), иначе None → оценка + «❓ Страна не распознана».
- `scoring_text` (кап 8000) · `format_card(vac, info, *, geo_unknown, dup_status, v2_score, v2_warnings)` — «🌍 <Источник>: … —
  мэтч N%», компания, «📍 страны», з/п, разбор LLM, «⚠️ Похоже, уже есть: …», ссылка и **всегда** строка «Источник: <фид>
  (<сайт>)» (атрибуция по условиям обоих фидов), кап 3500 с сохранением ссылки и атрибуции.
- Реэкспорт `next_sleep_seconds`, `is_transient_analysis` (Хабр).

### `runner.py` — оркестратор
- `run_ats_pass(ctx) -> dict` (счётчики), модульный `asyncio.Lock`. По каждому фиду: пропуск, пока kv
  `ats_backoff_until:<фид>` в будущем; сбой → пауза `Retry-After` или ступень `ats.backoff_steps_hours` (kv
  `ats_backoff_streak:<фид>`), WARN, следующий фид. Новые id → `filtered` с `reason` (`stale` / `title` / `geo`) или `pending`
  (описание хранится в строке — для повторов LLM). Затем дослать недоставленные `matched`, затем до `max_details` `pending`
  (по `llm_errors ASC`): `title_gate` → формат по профилям (`core.relocation.office_format` + `format_accepting_profiles`;
  релокация/визовая поддержка — исключение, это «18а» для офиса) → `core.remote_geo.geo_eligible_profiles` по тексту →
  оценка `part_habr.runner._analyze` → языковой потолок `capped_analysis` → порог `threshold_for_key` → `matched`/`below`;
  v2 в тени при `matched` (как Хабр). `textgen is None` → WARN, pending остаются; исключение LLM → `llm_errors`+1 (кап
  `max_llm_errors` → `error`) и стоп прохода; нераспознанный ответ → `attempts`+1 (кап `max_attempts` → `failed`).
- Доставка: та же компания+позиция (`norm_key`) уже доставлена из любого фида за `dedup_window_days` → `duplicate` без
  карточки (Himalayas и Jobicy пересекаются); с HH/Хабром — только пометка на карточке. `delivered_at` после `send`
  (at-least-once). Кнопки `card_kb`: «🔗 Открыть» (исходная ссылка) + «✅ Откликнулся вручную» (`atsapplied:<id>`),
  «📌 Отложить» (`atsdefer:<id>`) + «👎 Не интересно» (`atsskip:<id>`), ряд v2 (`v2b:ats:<id>`); `<id>` — числовой id строки.
- `ats_card(ctx, row)` / `ats_card_minimal(row)` — карточка из строки БД (общая для доставки и `/deferred`) и запасная без JSON.
- `ats_loop(ctx)` — фон (`core.background`): старт через 180 с; выключено/мониторинг на паузе → 10 мин; вне `ats.hours` →
  15 мин; иначе проход и сон ~`interval_hours` ±20%; сбой → 30 мин. Итог прохода → `action_log` (`ats`/`pass`).

### `__init__.py`
- `ats_mark(ctx, ident, action, allowed_from)` — единый переход статуса для кнопок карточки и `/deferred` + метрика
  `ats/applied_manual|deferred|declined`. `parse_ats_callback` — строгий regex. `ATS_DEFERRED_OPTIONS` — варианты в `/deferred`
  (блок «фидов удалёнки» в `part_hh.runner.show_deferred`). `setup(ctx)` — колбэки только владельца + фон-петля `ats`.

## Инварианты-грабли
- **Класс B:** сеть/HTTP/LLM-сбой ≠ вердикт; `filtered`/`below` — только по реальному признаку/оценке.
- **Условия фидов:** ссылка отклика не меняется (без UTM), атрибуция в каждой карточке, Jobicy — не чаще раза в час,
  Himalayas — только запросы по ролям профиля, без массового обхода.
- **Без хардкода:** роли, страны, форматы — из профиля; регион-алиасы и слова «откуда угодно» — в конфиге.
- Отсев агентств — как у Хабра (через общий скоринг), отдельной логики нет.

## Конфиг — `ats:` (`core/config.AtsCfg`)
`enabled` (false) · `feeds` ([himalayas, jobicy]) · `interval_hours` (6) · `hours` ([9,23]) · `request_pause` ([4,9]) ·
`himalayas_max_queries` (6) · `himalayas_max_pages` (2) · `jobicy_count` (100) · `jobicy_max_pages` (3) · `max_details` (15) ·
`max_age_days` (14) · `max_attempts` (3) · `max_llm_errors` (6) · `backoff_steps_hours` ([2,4,8]) · `dedup_window_days` (14) ·
`region_aliases` ({europe: [EU], emea: [EU, MENA]}) · `anywhere_words` ([anywhere, worldwide, global, remote]).

## Связи
- **Зовёт:** `core/scoring` (`threshold_for_key`), `part_habr.runner._analyze` → `core/text_gen` (`analyze_vacancy`),
  `core/remote_geo`, `core/relocation`, `core/scoring_v2`, `core/scoring_v2_shadow(_io)`, `core/language_req`, `core/vacancy_key`,
  `core/notify`, `core/db` (`ats_*`, `hh_status_by_key`, `habr_status_by_key`), `core/background`, `part_linkedin.logic`
  (страны профилей, запросы, бэкофф), `part_tg_monitor.filtering` (гейт по названию).
- **Кто зовёт:** `main.PARTS` (после `part_linkedin`), `core/settings_menu` (`/panel`), `part_hh/runner.show_deferred`,
  `core/scoring_v2_shadow_io` (разбивка v2 по `v2b:ats:<id>`).

## Таблицы БД
`board_vacancies` (`UNIQUE(source, ext_id)`; статусы `pending/filtered/matched/below/deferred/declined/applied/duplicate/failed/error`;
`reason` отсева; `geo_unknown`; attempts, llm_errors; match_scores/best_key/best_score/analysis_info; delivered_at; outcome/outcome_at —
под `/responded` в следующем слайсе). Индексы `ix_board_status`, `ix_board_norm_key` — в `_migrate`. Методы: `ats_seen_ids`,
`ats_insert`, `ats_pending`, `ats_undelivered`, `ats_count`, `ats_bump_attempt`, `ats_bump_llm_error`, `ats_save_score`,
`ats_mark_delivered`, `ats_set_status`, `ats_get`, `ats_deferred`, `ats_delivered_peers`.

## Не в слайсе 1 (следующие)
Воронка в `/stats` и сводке, `/responded ats:<id>` (общие `core/metrics.py`/`core/daily_summary.py` правит PR #299 — после
него), ATS-доски и `data/ats_boards.yaml` + скрипт импорта (слайс 2), ETag-кэш досок.
