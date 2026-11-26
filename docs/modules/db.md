# core/db.py — хранилище (SQLite, единое)

> Модуль-доки по жёсткому шаблону. Исключение по форме: `db.py` — это сама БД, поэтому
> «публичные методы» даны СЕМЕЙСТВАМИ (их ~70), а секция «таблицы» — основная.

## Назначение
Единственная точка доступа к состоянию (чистый `sqlite3`, без ORM). Класс `DB` — тонкие
типизированные методы над SQL: идемпотентный апсёрт/дедуп, воронка метрик, каталог каналов,
учёт отправок и восстановление прерванных операций. Доменная логика (матчинг/скоринг/фильтр)
здесь НЕ живёт — только персист и запросы.

## Устройство (инварианты уровня класса)
- **Одно соединение, `check_same_thread=False`, сериализация через `@_db_locked` (`RLock`).**
  APScheduler/Telethon/aiogram ходят из разных потоков — каждый публичный метод обёрнут локом.
  Новый метод, трогающий `self.conn`, ОБЯЗАН быть под `@_db_locked`.
- **WAL + `synchronous=NORMAL`** (`__init__`): конкурентное чтение при записи, устойчивость к
  обрыву процесса (важно для автобэкапа — он WAL-consistent).
- **Миграции — только в `_migrate`, ПОСЛЕ `ALTER`.** SQLite не умеет `ADD COLUMN IF NOT EXISTS`:
  недостающие колонки доустанавливаются из `_MIGRATIONS` идемпотентно. **Индексы по новым колонкам
  создавать ЗДЕСЬ, не в `SCHEMA`** — иначе на старой БД колонки ещё нет на момент `SCHEMA`
  (класс-A-грабля миграций). Одноразовые бэкфиллы (`content_hash`, `applied_by`, `hh_delivered`)
  идемпотентны: повторный старт ничего не меняет.

## Публичные методы (семействами)
- **Жизненный цикл:** `init()`, `_migrate()`, `close()`; мета/кэш: `get_meta/set_meta/delete_meta` (12.11),
  `cache_get/cache_set` (LLM-кэш), `log()` (action_log; индекс `ix_action_log_module_action_target(module, action, target)` создаётся в `_migrate`, #178 — счётчик сбоев резолва discovery `record_resolve_failure`/`reset_resolve_failures` и порядок `get_screen_candidates` ходят по нему, без скана журнала).
- **TG-вакансии:** `tg_seen`, `add_tg_vacancy(..., part_no=0)`, `add_tg_vacancy_parts(rows)` (все части подборки одной транзакцией; #278: колонка `part_no`,
  уникальный индекс `ux_tg_vac_part(source_channel, message_id, part_no)` создаётся в `_migrate` после ALTER, старый `ux_tg_vac` удаляется; `exclude_post` у трёх дедупов —
  не сравнивать часть с соседями того же поста), `tg_content_digested`/`tg_similar_digested`/`tg_contained_digested` (дедуп; последний — B79: кросс-канальное «вложение»,
  digested `is_test=0` за 48 ч, ≤500 кандидатов + префильтр по `length(text)`; `apply_url` равен либо отличающийся живёт только в шапке/хвосте длинного
  (`_contained_apply_urls_compatible`); числа — только в общей части (позиционно, «числовая» нормализация в `_containment_parts`); сравнение — чистая
  `contained_same_vacancy` + константы `CONTAINMENT_*`, нормализация общая с `content_hash` через `_normalize_content`),
  `get/update_tg_vacancy`, `tg_retry_candidates` (A1: `status='new'` + relevance `error/relevant/maybe`; колонки
  `retry_count`/`retry_last_at`/`published_at` — миграция `_MIGRATIONS`, статус `failed` = ретраи исчерпаны/старше окна), `tg_pending_outreach`, `tg_without_contact`, `tg_outreach_autopilot_candidates`
  (фильтр `outreach_status IS NULL OR ='pending'` — первичная защита отложенных от автопилота),
  `tg_deferred` (список `outreach_status='deferred'` для единого `/deferred`; `tg_no_contact_list` отложенные исключает), `tg_status_counts`.
  Статусы аутрича: `pending`/`sent`/`skipped`/`needs_manual`/`no_contact` + **триаж отмены: `deferred`/`declined`**.
- **HH-отклики:** `hh_seen`/`hh_get`, `add_hh`/`update_hh`, дедуп региональных дублей
  (`hh_canonical_seen`/`mark_hh_canonical_delivered`/`unmark_hh_canonical_delivered` — правило 4б: карточка, отложенная на предупреждении о стиле, возвращается в поток), доставка карточек (`hh_delivered`/`mark_hh_delivered`),
  машина отправки (`hh_update_pre_send`, `hh_begin_apply`, `hh_defer_if_matched`, `hh_decline_if_pre_send`, `hh_set_apply_status`,
  `hh_save_cover_draft(vacancy_id, cover_letter, variant=None)` — пишет и `bot_draft`/`letter_variant`), отложенные (`hh_deferred` — список `status='deferred'`), канарейка разметки (09.11, read-only: `hh_canary_candidates(limit)` — свежие vacancy_id без отклика в статусах matched/skipped/declined/deferred, кроме «уже откликались»; `hh_has_sent()` — есть ли хоть один `sent`, иначе пустые «Мои отклики» ≠ смена разметки), восстановление
  (`hh_recovery_candidates`, `hh_release_unsent_batch`, `recover_interrupted_outbound`), лимиты
  (`hh_sent_since`/`hh_manual_since`).
- **Ручной отклик HH:** `hh_mark_manual_if_needs_manual(vacancy_id)` отмечает `sent` и ручное происхождение,
  `hh_decline_if_needs_manual(vacancy_id)` отмечает отказ; оба меняют только `needs_manual`, чтобы не перезаписать изменившийся статус.
  `hh_requeue_if_needs_manual(vacancy_id)` (16.11, #132) возвращает `needs_manual` → `matched` (и чистит `skip_reason`) для повтора
  отклика ботом из «⏳ Пропущенное»; тот же гард «только из `needs_manual`».
  `hh_restore_needs_manual(vacancy_id, skip_reason, from_statuses)` возвращает `needs_manual` + прежнюю причину после неудачного повтора, только из `from_statuses`.
- **Фиды удалёнки (26.11, `part_ats`, #102):** таблица `board_vacancies` (`UNIQUE(source, ext_id)`, `reason`, `geo_unknown`, статусы как у Хабра + `applied`/`duplicate`; индексы `ix_board_status`, `ix_board_norm_key` в `_migrate`). Методы `ats_*` — зеркало `habr_*` + `ats_delivered_peers` (доставленная строка той же компании+позиции за окно). Подробно — `part_ats.md`.
- **LinkedIn (12.11, `part_linkedin`):** таблица `linkedin_vacancies` (linkedin_id UNIQUE, work_format, статусы как у Хабра + `applied`; индекс `ix_linkedin_status` в `_migrate`). Методы-зеркало `habr_*`: `linkedin_seen_ids`, `linkedin_insert`, `linkedin_pending`, `linkedin_undelivered`, `linkedin_count`, `linkedin_bump_attempt`, `linkedin_bump_llm_error`, `linkedin_save_score` (+`work_format`), `linkedin_mark_delivered`, `linkedin_set_status`, `linkedin_get`, `linkedin_deferred`; `linkedin_save_detail(id, salary, desc_sig)` (зарплата со страницы вакансии `detail_salary` + подпись описания `desc_sig` для правила повтора B97 — ALTER в `_migrate`), `linkedin_delivered_peers(norm_key, exclude_id)` (доставленные записи той же компании+позиции; статус `repeat` — не отправлено как повтор), `linkedin_country_origin(id)` / `linkedin_country_origin_many(ids)` + колонка `search_origin` (worldwide/country/scope_cut; 13.11, #137), read-only `habr_status_by_key(norm_key)` (статус последней строки Хабра — кросс-дубль карточки LinkedIn). Воронка/сводка: `applied_by.linkedin`, LinkedIn `applied` входит в `applied`, `ext_manual` и `deferred` — как у Хабра. Подробно — `part_linkedin.md`.
- **Хабр Карьера (09.11, `part_habr`):** таблица `habr_vacancies` (habr_id UNIQUE, статусы pending/filtered/matched/below/
  deferred/declined/gone/failed/error, attempts, llm_errors, match_scores/best_key/best_score/analysis_info, delivered_at; индекс `ix_habr_status` в
  `_migrate`). Методы `habr_seen_ids`, `habr_insert` (INSERT OR IGNORE), `habr_pending`, `habr_undelivered`, `habr_count`,
  `habr_bump_attempt` (кап → `failed`), `habr_bump_llm_error` (кап `max_llm_errors` → `error`; `habr_pending` по `llm_errors ASC`), `habr_save_score` (только из `pending`), `habr_mark_delivered`, `habr_set_status`
  (атомарный гард `from_statuses`), `habr_get`, `habr_deferred()` (11.11: `status='deferred'`, новые первыми — блок Хабра в `/deferred`); read-only `hh_status_by_key(norm_key)` — статус ПОСЛЕДНЕЙ строки
  `hh_applications` с тем же ключом компания+название (`core/vacancy_key.norm_key`), только для пометки карточки.
- **Пары «черновик бота → итог» (09.11, P0 3 шаг 4):** колонки `bot_draft`/`letter_variant` в `hh_applications` и
- **Профиль письма (#190 Ч3, 17.11):** колонка `letter_profile` в `hh_applications`/`tg_vacancies` (ALTER в `_migrate`, как `bot_draft`) — ключ профиля, на котором писалось письмо. HH: `hh_save_cover_draft(..., profile_key=)`; TG: `_deliver(..., letter_profile=)` → `update_tg_vacancy`. `edited_letter_rows(since=None, *, include_unprofiled=False)` → `[{profile_key, sent_at, bot_draft, final}]` (все профили вместе, #193; фильтр по курсору в SQL) для отправленных ботом писем с профилем и доставленным письмом (старые без профиля не попадают; правка ли это — решает `core/voice_learning`).
  `tg_vacancies` (через `_MIGRATIONS`, не SCHEMA). HH: `cover_letter` = черновик до отправки, при `sent` перезаписывается
  ИТОГОМ (что ушло); TG: итог в `outreach_text`. `letter_variant='undelivered'` — HH принял отклик без письма
  (`letter_attached=False`) → вне статистики. `letter_variant_stats()` — по вариантам среди бот-отправок обеих таблиц:
  sent/with_pair/edited/replied/interviews + собесы правленых vs неправленых (правка — `core/letter_pairs.was_edited`).
- **Статус `deferred` (триаж отмены HH):** `hh_save_cover_draft` принимает `deferred`→`drafted` (повтор
  отклика); `hh_decline_if_pre_send` допускает `deferred`→`declined`. ⚠️ **`hh_update_pre_send` НЕ расширен
  на `deferred`** — иначе скрининг вернул бы отложенную вакансию в обычный поток (инвариант отложки).
  Воронка `funnel` считает отдельный бакет `deferred`. **`hh_defer_if_matched` (07.11)** — отложка с первой
  карточки, СТРОГО `matched`→`deferred` (зеркало `hh_begin_apply`): `drafted` = диалог отклика в полёте.
  **`hh_reopen_for_manual_apply(vacancy_id, run_id)` (08.11, P1 11b)** — «Откликнуться через HH» с TG-карточки: явный клик
  владельца переоткрывает `found/failed/matched/deferred/declined/skipped` (кроме `skipped`+«уже откликались») СРАЗУ в
  `drafted` (занимает вакансию: `hh_defer_if_matched`/`hh_begin_apply` HH-карточки её уже не перехватят); `drafted`
  НЕ трогает (чужой отклик в полёте), `sent/submitting/needs_manual` — тоже.
- **LinkedIn:** `li_seen`/`add_li`/`li_sent_since` (часть-заглушка).
- **Discovery/кандидаты:** `candidate_exists`, `add/update_candidate`, `get_candidates[_by_tier]`,
  `count_*`, троттлинг резолвов (`discovery_screen_resolves_since`, `reserve_discovery_screen_resolve`, `release_discovery_screen_resolve` — возврат резерва при отказе гейта),
  `discovery_auto_add_count_since`, `discovery_health_counts`, `discovery_untyped_screened`.
- `add_candidate(..., channel_id=None, access_hash=None)` сохраняет peer рекомендаций и дополняет отсутствующий у существующего кандидата; `get_screen_candidates(hash_limit, resolve_limit)` выбирает отдельные лимитированные пачки с peer и без него. Поля `discovered_channels.channel_id/access_hash/peer_rejected_at` nullable и добавляются миграцией; отвергнутый peer (`peer_rejected_at`) бэкфилл не восстанавливает; peer хранится только для broadcast-каналов (08.11).
- **Каталог каналов:** `upsert_catalog_channel`, `get_catalog`, `catalog_stats` (выходы `core/catalog.py`); `catalog_tier(username)` — tier одного канала по имени или `None`.
  `get_catalog` и выборка для `reject_catalog_channels` читают явный список колонок `CATALOG_COLUMNS_NO_SAMPLES` (14.11, #153) —
  все колонки `channel_catalog` (SCHEMA + `_MIGRATIONS`, строится из схемы на импорте модуля) кроме тяжёлой `sample_posts`
  (до ~10 КБ на строку; нужна только ранжированию предпросмотра `/channels`). Тест сверяет константу с реальной таблицей.
  `catalog_labeled_count() -> int` (14.11) — сколько не-`rejected` строк с заполненным `purpose`; 0 → `/channels` пишет, что
  каталог без меток и его надо загрузить свежим файлом.
- **Метрики/воронка:** `_count(table, extra, since, until, *, column='created_at', all_time=False)` (общий счётчик окна; `is_test=0` для TG) · `funnel(since, until, *, all_time=False)` (HH `matched` с 13.11 = matched/needs_manual/drafted/deferred/declined/sent) (13.11, #134: поиск — по `created_at`, отклики — по `sent_at`/`outreach_sent_at`/`updated_at` (Хабр/LinkedIn), исходы и `invites` — по `outcome_at`; ключи `habr`/`linkedin` `{seen, matched (вкл. declined — отклонённый показанный мэтч), applied}`; при `all_time=True` событийные счёты без фильтра по времени (строки с NULL-меткой не теряются), `shown.habr/linkedin`; `all_time=True` добавляет TG `outreach_status='declined'` без `user_feedback` в `tg.declined`) (07.11 + ключи `shown{tg,hh,total}`, `applied_by{bot,manual,tg}`, `interviews`,
  `rejects`, `viewed`; старые ключи сохранены — их читают `anomalies`/снапшоты), `interviews_since(since, until)`
  (собесы/офферы по `outcome_at`), `no_reaction(cutoff, since="")` (корзина «без реакции»: `tg`/`tg_no_contact`/`hh`/`silence`/`total`; `phone` считается «без контакта»; непустой `since` — нижняя граница `created_at` ТОЛЬКО для TG-части, HH/silence не трогает), `hh_release_recommendations(ids)` (10.11, A4: снять `last_recommended_run` только у перечисленных `matched` без `recommendation_delivered_at` — недошедшие карточки интерактивного /hh, НЕ трогает чужой скрин-батч того же run_id), `failure_event_counts(since, until)` (10.11, 1a: `{action: n}` событий сбоев `result='event'` из `action_log` — `tg/flood_wait`, `hh/captcha|relogin|analysis_unparsed|auto_deferred`; окно `[since, until)`), `daily_summary_counts(since, until)` (ежедневная сводка: отклики по `sent_at`/`outreach_sent_at` с разбивкой HH бот/руками · TG ЛС/email по `apply_method` · `ext_manual` (11.11: «по ссылке» — TG `sent`+`outreach_by='manual'` с `apply_method` site/linkedin/hh, исключены из `tg_dm`, + Habr `status='applied'` по `updated_at`); `habr_matched`/`habr_best_keys` включают `applied`; `funnel` — `applied_by.habr` (Habr `applied` по `updated_at` с 13.11, #134; входит в `applied`), исходы по `outcome_at`, Habr, новые каналы из `action_log`+`channel_onboard.done_at`, сырьё для разбивки по профилям; `needs_manual`/`deferred` — текущие, без окна; `deferred` с 11.11 включает Habr `status='deferred'`; 12.11 — `linkedin_seen`/`linkedin_matched`/`linkedin_best_keys` по образцу Хабра), `no_reaction_items(cutoff, since='', limit=15)` (список для кнопки «⏳ Без реакции» — та же выборка, что `no_reaction`; поля `source/id/vacancy_id/title/company/url/created_at/match_score`; порядок 10.11: текущий `match_score` DESC, NULL последними, затем `created_at` DESC — через обёртку `SELECT * FROM (… UNION ALL …)`, т.к. в compound ORDER BY выражения нельзя; TG-заголовок = первая непустая строка ≤80), `save_daily_metric`/`get_daily_metrics`, `alert_active`,
  `mark_outcome` (16.11, #145: id = HH vacancy_id · числовой id TG · `habr:<habr_id>` · `li:<linkedin_id>`; префикс строго адресует
  свой источник, голый id — только HH/TG: числовые id источников пересекаются; возвращает `'hh'/'tg'/'habr'/'linkedin'/''`;
  колонки `outcome`/`outcome_at` у `habr_vacancies` и `linkedin_vacancies` — через `_MIGRATIONS`, исходы Хабра/LinkedIn
  входят в `funnel`/`daily_summary_counts`/`interviews_since`)/`clear_hh_outcome`/`mark_applied`, `action_log_milestones`/`last_version_milestone`.
- **🧪 Смоук (09.11):** колонка `tg_vacancies.is_test INTEGER NOT NULL DEFAULT 0` (`_MIGRATIONS`, индекс `ix_tg_is_test` в
  `_migrate`); `add_tg_vacancy(..., is_test=False)`; `delete_test_tg_vacancies()` → число удалённых (+ строки `tg_threads` этих
  вакансий). **Инвариант:** любой запрос по `tg_vacancies`, который агрегирует / листает / дедупит / выбирает кандидатов, обязан
  фильтровать `is_test=0` (контент-/similar-дедуп, ретрай, `/deferred`, трекер ответов, `pending`/`no_contact`, автопилот,
  `tg_status_counts`, `recover_interrupted_outbound`, `last_relevant_vacancies`/тишина pull, `_count`, воронка, сводка, пары писем);
  точечные `get/update_tg_vacancy`, `tg_seen` — без фильтра. Тест `tests/test_smoke_db.py`.
- **Внутреннее:** `_update(table, allowed, …)` — безопасный UPDATE с белым списком колонок
  (`_HH_UPDATABLE`/`_TG_UPDATABLE`) против SQL-инъекции в `SET`.

- **Очередь онбординга каналов (`channel_onboard`, 07.11):** `onboard_enqueue` (INSERT OR IGNORE — повтор
  не сбрасывает статус), `onboard_next_queued` (сначала `joining`, затем `queued` по `attempts` ASC,
  затем push перед pull, `quality_score` DESC, `queued_at`, `username`), `onboard_mark` (белый список колонок), `onboard_list`, `onboard_counts`,
  `onboard_done_since`, `onboard_attempts_since` (дневной кап по попыткам из `action_log`),
`channel_onboard.bot_joined` (#164 Ц1, миграция: бэкфилл 1 для push без `was_member` и заявок) · `EXPIRED_REQUEST_SQL` (единственное место правила «истёкшая заявка» = pull+`requested_at`) · `onboard_next_queued(skip_push, cached_only, batch_only)` (`batch_only` — без истёкших заявок, #164 Р1; `onboard_done_since` их тоже не считает; `cached_only` — только pull с `peer_id`+`access_hash`, когда дневной кап
  исчерпан), `onboard_enqueue_with_peer(rows)` (pull + peer/hash, INSERT OR IGNORE, возвращает число вставленных), `onboard_insert_existing(username, peer_id, access_hash, quality_score=None) -> bool` (#150 К8: push/active/`was_member=1`, `starter_set=EXISTING_SUBS_SET`='existing_subs' — метка К8, INSERT OR IGNORE — существующую строку не меняет; `onboard_done_since` такие строки не считает → не попадают в «+N новых»), `existing_catalog_row(username)` (строка каталога или None), `label_existing_catalog(username, *, …, liveness, direction=None)` (#150 К8: метрики + `kind='channel'`/`purpose='vacancies'`/`purpose_direction`=направление профиля, только строке без `purpose` и не `rejected`), `last_relevant_vacancies()`
  (`source_channel` → MAX `created_at` relevant-вакансий; для чистки pull) · хэштег-discovery: `hashtag_action_count_since(action, since)`
  (`action_log tg_hashtag`: `search_call`/`enqueue`), `catalog_names()`, `import_catalog_rows(rows, *, fill=(), source='import') -> (added, ignored, filled)` (перенос каталога, `scripts/catalog_import.py`: INSERT OR IGNORE одной транзакцией через SAVEPOINT — сбой посреди пачки = 0 строк; колонки фильтруются по `catalog_transfer.EXPORT_COLUMNS`; строки `fill` — уже существующие: колонки `catalog_transfer.FILL_COLUMNS` (`sample_posts` + метки `kind`/`purpose`/`purpose_direction`/`liveness`/`labeled_at`) дописываются ТОЛЬКО где локальное значение NULL, по каждой колонке (`COALESCE(local, incoming)`), `filled` — число строк, где дописана хоть одна; 14.11, #153), `set_catalog_samples(samples) -> int` (14.11, #153: `{username: [тексты]}` → `sample_posts` JSON `ensure_ascii=False`, одна транзакция, только существующие строки, возвращает число обновлённых; пишет `scripts/catalog_samples.py`), `insert_hashtag_catalog_channel(username, **fields)` (INSERT OR
  IGNORE — существующую строку каталога не перезаписывает),   `onboard_requested_due` (заявки на вступление к проверке; колонка `channel_onboard.requested_at` ставится при `InviteRequestSent`, миграция проставляет старым заявкам «сейчас» — полный срок с обновления), `next_onboard_observation` (монотонный номер снапшота диалогов для правила двух проверок, meta
  `onboard_observation_sequence`), `onboard_pull_active` (активные pull + push с `join_state='final_read'` — им нужен
  один догон + стартовые pull в `requested` с `join_state='wanted'` — читаются, пока ждут одобрения, #150 К6), `onboard_enqueue_starter(rows, *, meta_key, expected_meta, meta_value) -> list[str] | None` (#150 К6:
  `(username, score)` → pull + `join_state='wanted'` + общий для прогона `starter_set` (uuid), INSERT OR IGNORE + запись meta в одной транзакции (SAVEPOINT) с
  compare-and-set: meta уже не `expected_meta` → ничего не пишет, `None` (вызывающий пересчитывает); `meta_value` —
  `callable(inserted) -> str`; возвращает вставленные имена), `onboard_next_join(read_wait_attempts)` (следующая активная pull-строка с
  `join_state='wanted'` и кэшем `peer_id`+`access_hash` — по `join_attempts` ASC, `quality_score` DESC; пусто, пока
  строка ТОГО ЖЕ набора (тот же `starter_set`) ещё в `queued`/`joining` и у неё меньше `read_wait_attempts`
  неудач `read_failures` (FloodWait не считается) — 1в/1а), `onboard_join_gave_up_since(since)` → `[(username,
  reason)]` (последняя причина на канал из `action_log tg_onboard/join_gave_up`: `attempts` — потолок, иначе имя ошибки
  Telegram — для «онбординг завершён»). Колонки `channel_onboard.join_state` / `join_attempts` / `starter_set` /
  `read_failures` (миграция `_MIGRATIONS`; индекс `ix_onboard_starter_set` — в `_migrate` после ALTER), `onboard_catalog_candidates(spam_cutoff, *, with_samples=True)`
  (#153, 14.11 — по меткам каталога: `status <> 'rejected'`, `purpose='vacancies'`, `liveness IN (active_30d,
  active_90d)`, `kind IN (channel, chat)`, `spam_share` NULL или `< cutoff`; `tier` НЕ фильтр — только вторичный
  ключ сортировки в `starter_set`; порядок `quality_score DESC, username`; `with_samples=False` — те же строки без
  `sample_posts`, для лёгкой перепроверки по кнопке `onb:go`).

- **Бэкап (14.11, #156):** `backup_database(path, tag) -> Path` (функция модуля) — копия БД через sqlite backup API из
  read-only соединения в `<папка БД>/backups/db.sqlite.<YYYYmmdd-HHMMSS>.<tag>`; файл создаётся эксклюзивно, при совпадении имени
  (та же секунда) — суффикс `.1`, `.2`…; при сбое недописанная копия удаляется. Зовут `core/catalog_autoload` (один раз перед
  первой автозагрузкой каталога) и `scripts/catalog_samples.py` (тег `pre_catalog_samples`).
  `DB.import_catalog_with_marker(raw_rows, *, marker_key, marker) -> (ImportPlan, added, filled)` — снимок имён каталога,
  `plan_import`, вставка/дозаполнение (общий помощник с `import_catalog_rows`) и запись отметки `{**marker, added, filled}` в `kv`
  в одной транзакции под одним локом; любой сбой откатывает и строки, и отметку. kv-ключи `catalog_autoload`,
  `catalog_autoload_backup`, `catalog_autoload_skipped` — см. `docs/modules/catalog.md`.

## Инварианты-грабли
- **Идемпотентность/дедуп (конвенция проекта):** HH — по `vacancy_id` (`hh_seen`) + канонический
  ключ против регион-дублей; TG — по `content_hash` (дедуп репостов, в т.ч. против истории).
  `*_similar_digested`/`_rows_describe_same_offer` требуют совпадения чисел И ссылок — мелкая
  правка зарплаты/часов/линка = ДРУГОЙ оффер (не глушить дедупом).
- **Класс B (fail-open):** `pre_send`/`begin_apply`/`decline_if_pre_send` возвращают bool-успех
  через атомарный UPDATE … WHERE status=? — гонка/повтор не приводит к двойной отправке. `None`/
  пустой результат ≠ «не прошло».
- Только апсёрт через методы с белым списком колонок — не собирать `SET` из внешних ключей.

## Таблицы
`tg_vacancies` · `hh_applications` (+`hh_delivered`, `hh_canonical_delivered`) · `linkedin_actions` ·
`action_log` · `habr_vacancies` · `linkedin_vacancies` · `llm_cache` · `discovered_channels` · `channel_catalog` · `channel_onboard` · `metrics_daily` · `kv`.
`channel_catalog`: миграционное поле `domain` (метка домена), обновляется через `upsert_catalog_channel`; `direction_hits` — **deprecated 14.11 (#153)**: никем не читается (раскладка онборда идёт по `purpose_direction`), с 14.11 не пишется и не экспортируется; колонка оставлена в `_MIGRATIONS`, чтобы не ломать старые БД; `reject_reason` (13.11, #149) — причины мягкой пометки `status='rejected'`, пишет `reject_catalog_channels(select, *, before=None, set_kind=None) -> (marks, count, before_result)` (`set_kind(username, reasons) -> str|None` — kind в той же транзакции, `COALESCE`: только если kind пуст; 14.11 — `kind='unavailable'`) (`before()` — бэкап — и `select(rows)` вызываются внутри `BEGIN IMMEDIATE`, UPDATE только `status='candidate'`, сбой → ROLLBACK). Метки #152 (13.11): `kind`, `purpose`, `purpose_direction`, `liveness`, `labeled_at` — пишет `set_catalog_labels(labels) -> int` (одна транзакция, только `status='candidate'`; `kind=None` в записи = вердикта LLM нет → обновляется ТОЛЬКО liveness, старые kind/purpose не затираются; `no_data` не затирает уже записанную живость (`COALESCE`); status/tier/direction/updated_at не трогает), источник — `scripts/catalog_labels.py`, см. `catalog.md`. `sample_posts` (14.11, #153; через `_MIGRATIONS`, как метки) — JSON-массив строк: свежие тексты постов из пула для ранжирования стартового набора по словам профиля (одинаково у всех операторов); пишут `set_catalog_samples` и импорт (`FILL_COLUMNS`). `upsert_catalog_channel`/`import_catalog_rows` статус и причину rejected-строк не трогают (регресс-тест); `get_catalog(..., exclude_rejected=False)` и `onboard_catalog_candidates` (всегда) отсекают `status='rejected'`.
`channel_onboard`: username PK · mode push|pull · status queued|joining|requested|active|failed|left · was_member ·
attempts · last_error · peer_id/access_hash (кэш pull) · last_msg_id (курсор pull) · quality_score ·
settings_ok (0 нет / 1 mute+archive применены / 2 канала нет в диалогах) · last_attempt_at · missing_in_dialogs/missing_observed_at (страйк ручной отписки) · queued_at/done_at/left_at.
meta `onboard_push_paused` — пауза push при лимите подписок.
meta хэштег-discovery: `hashtag_paid_guard` (стоп при платности), `hashtag_quota_baseline` (неразрешённый `remains`),
`hashtag_next_index` (ротация тегов); `pull_pruned_at` (чистка pull раз в сутки). `channel_catalog.source` += `tg_hashtag`, `tg_hashtag2` (сборщик 2-го акка `scripts/catalog_collector.py`, пишет через `insert_hashtag_catalog_channel`), `tg_similar2` (13.11, `catalog_collector.py similar`), `web_search` (13.11, `catalog_build.py --new-source`), `tg_existing` (#150 К8: подписки пользователя, прошедшие отсев). kv `existing_subs_state` — очередь/итоги К8 (JSON).
Индексы: `ix_tg_content`, `ix_catalog_tier/direction/score`, `ix_onboard_status_mode` — создаются в `_migrate`.

## Связи
- **Зовёт:** вспомогательные хелперы модуля (`content_hash`, `_rows_describe_same_offer`).
- **Кто зовёт:** практически все части через `AppContext.db` — `part_tg_monitor`, `part_hh`,
  `part_tg_outreach`, `core/metrics`, `core/diagnostics`, `scripts/catalog_*`, `core/settings_menu`.
- **HH-приглашения (09.11, B78):** `hh_set_invite_pending(vid, expected_prev)` (CAS, не трогает invite-семейство) ·
  `hh_confirm_invite(vid, outcome) -> (status, current)` (`changed`/`same`/`locked`/`missing`; с 13.11 на `changed` ставит `outcome_at`=сейчас) ·
  `hh_pending_invites(limit=20)` / `hh_pending_invites_count()` · `invite_counts()` (текущие тоталы `pending/form/auto`).
  `funnel()` → ключ `invites` (13.11, #134: в окне `outcome_at`, как прочие исходы); `replied`/`interviews` invite_* НЕ считают.
  **Миграция `migr_hh_interview_to_pending_v1`** (одноразовая, маркер в `kv`): все HH `interview` → `invite_pending` без рассылки
  карточек (размечаются через `/invites`); `outcome_at` сохраняется; подтверждённые после неё `interview` не откатываются.
- **Миграция `migr_hh_reply_to_viewed_v1` (07.11, одноразовая, маркер в `kv`):** HH `outcome='reply'` → `'viewed'`
  (няня писала «просмотрен» как ответ). Повторно не гоняется — новые `reply` не трогает.
- **TG-трекер ответов (07.11, Слайс 2):** колонка `tg_vacancies.outreach_by` (`bot`/`manual`; одноразовая миграция
  `migr_tg_outreach_by_v1`: `sent` с `outreach_text` → `bot`, иначе `manual`); `mark_applied` для TG теперь
  `COALESCE` по `outreach_sent_at`/`outreach_by`. Таблица **`tg_threads`** (`peer_id`,`username`,`vacancy_id`,
  `first_out_*` — сохраняется самое раннее, `last_in_*`, `last_class`; `UNIQUE(peer_id, vacancy_id)`, индекс по `peer_id`
  в `_migrate`). Методы: `tg_reply_candidates()`, `tg_thread_upsert(...)`,
  `tg_thread_last_in_ids(peer_id)` — словарь vacancy_id → last_in_msg_id (или 0), для планирования ответов;
  
  **#116 авто-пинг:** колонки `tg_vacancies.ping_count` (INTEGER NOT NULL DEFAULT 0) / `ping_last_at` / `ping_text` (через `_MIGRATIONS`, индексов нет); методы `tg_autoping_rows()` (отправленные ботом ЛС-аутричи: `outreach_status='sent' AND outreach_by='bot' AND apply_method='telegram'`, не forward, не is_test), `tg_replied_usernames()` (юзернеймы из `tg_threads` с входящим), `tg_ping_counts(since, until)` → (пингов за окно, всего; для /metrics), `tg_mark_ping(vac_id, text, at)` (атомарный `ping_count+1`, зовётся ДО отправки); откат — `update_tg_vacancy(ping_*=)`.
  `tg_replies_save_cursor(peer, cursor, vacancy)`,
  `tg_mark_applied_manual(vac, at)` (идемпотентно, только если не `sent`), `tg_set_outcome_if(vac, outcome, prev)`
  (compare-and-set, NULL-safe). `funnel.applied_by.tg_manual`.

- `hashtag_action_count_by_direction_since(action, since, target_direction)` — счётчики по направлениям; старые записи относятся к target_direction.
- `catalog_direction_counts(since=None, source=None)` — группировка каталога по направлениям для воронки и итогов.


- `tg_recent_texts_by_source(since)` — одним запросом возвращает по источникам пары (время публикации или created_at при его отсутствии, text) нетестовых TG-постов с указанного времени для проверки активности пула. `last_relevant_vacancies` также учитывает digested.

`tg_autopilot_shadow` хранит одно теневое решение на вакансию. Методы `tg_autopilot_shadow_candidates`, `add_tg_autopilot_shadow`, `tg_autopilot_shadow_rows`, `tg_autopilot_shadow_send_count` выбирают кандидатов, записывают вердикт, возвращают сравнение с решением владельца и считают симулированные отправки.

`tg_autopilot_shadow.checks` — nullable TEXT, JSON-массив проверок `{name, ok, detail}`;
старые записи без проверок не входят в таблицу порогов. Миграция добавляет колонку через PRAGMA.
