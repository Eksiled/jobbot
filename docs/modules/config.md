# core/config.py — конфиг + профили + сборка App

## Назначение
Единая точка доступа к настройкам. Три слоя: `.env`-секреты (`Settings`, pydantic-settings) ·
параметры `config.yaml` (строгие pydantic-модели `Config`) · профиль(и) кандидата (`Profile`,
**мягкая** валидация, `extra="allow"`). `load_app()` собирает всё в `App` и раздаётся частям
через `AppContext.app`.

## Публичные сущности
- `OnboardCfg.direction_min_job_share` — порог доли вакансий для направления каталога (0..1, по умолчанию 0.3); задаётся в `config.yaml` в секции `onboard`.
- `load_app(config_path, profile_path, config_local_path, profile_local_path) -> App` — сборка.
- `load_cfg(config_path, config_local_path) -> Config` (13.11, правило «агрегатор») — только `Config`: config.yaml + config.local + `data/overrides.yaml`, без `.env`/профилей; `load_app` зовёт его же. Нужен скриптам каталога (`catalog_build.py`, `catalog_cleanup.py`): сбой загрузки → выход с ошибкой, НЕ дефолты (иначе молча теряется список исключений оператора).
  Порядок мёржа: `config.yaml` → `config.local.yaml` (оператор) → `data/overrides.yaml` (меню бота,
  поверх всего). Затем домёрживает `data/extra_channels.txt` и вычитает `data/removed_channels.txt`.
- `load_profiles(root, resumes) -> dict[str, Profile]` (07.11) — профили биндингов (`root / binding.profile`);
  дубль ключа → `ValueError`, нет файла → `FileNotFoundError`. Её зовёт `load_app` (с `PROJECT_ROOT`).
- `is_single_mode(root) -> bool` (07.11) — есть `config/profile.local.yaml`; единое правило для `reload_profiles` и
  гарда `part_onboard._profile_allowed`.
- `reload_profiles(app, textgen=None) -> bool` (07.11; `textgen` с 12.11, #107 — обновляет `TextGen.set_private_values` контактами перечитанных профилей) — **hot-reload** без рестарта: single-mode (`config/profile.local.yaml`)
  → no-op/True; иначе собирает НОВЫЙ словарь целиком и подменяет `app.profiles` ОДНИМ присваиванием (атомарно
  для asyncio, идущие операции доживают на старом снимке). Сбой → старый словарь остаётся, WARN, `False`.
  `app.profile` (основной) НЕ трогает — решение юзера 07.11, обновится по рестарту. Зовёт `part_onboard`.
- `App` — `settings`/`cfg`/`profile`/`profiles`/`root`/`db_path`. Метод `profile_for(resume_key)` →
  профиль выбранного резюме или дефолтный (ключ не найден/`None` → `self.profile`).
- `Config` — секции `general/models/tg_monitor/hh/tg_outreach/linkedin/discovery/onboard/hashtag/anomalies/metrics` +
  `resumes: list[ResumeBinding]` + `cv_path: str = ""` (верхний уровень — CV **single-mode**, пишет `/onboard`
  в `config.local.yaml` как `data/cv/local/<имя>`; в режиме биндингов не используется — там `ResumeBinding.cv_path`).
- `TgMonitorCfg.low_info_cap` (B87, 10.11) = 30 (0..100) — потолок мэтча TG-поста без компании и без деталей роли (`core.catalog.low_info_post`).
- `TgMonitorCfg` ретрай (A1, 08.11): `retry_interval_minutes`=20 (интервал job `tg_retry` и база бэкоффа) ·
  `retry_max_attempts`=5 · `retry_max_age_hours`=48 (старше — `failed` без доставки).
- `GeneralCfg.language_cap` (`cfg.general.language_cap`=30, 0..100, 12.11) — потолок мэтча, если вакансия явно требует язык, которого нет
  в `Profile.languages` (`core/language_req`), во всех источниках до порога и в v2. См. `scoring.md`.
- `GeneralCfg.relocation_penalty` (`cfg.general.relocation_penalty`=15, 0..100, 09.11) — штраф к мэтчу за офис/гибрид за
  рубежом без релокации (`core/relocation.py`; TG и HH).
- `HabrCfg` (`cfg.habr`, 09.11) — источник Хабр Карьера (`part_habr`): `enabled`=**false** · `base_url` · `interval_hours`=6 ·
  `hours`=[9,23] · `per_page`=25 · `max_pages`=4 · `max_details`=15 · `request_pause`=[4,9] · `max_age_days`=14 · `max_attempts`=3 · `max_llm_errors`=6 ·
  `divisions` (PM/продукт/HR, точное совпадение названий; сверить по INFO-логу первого прогона). См. `part_habr.md`.
- `LinkedInCfg` (`cfg.linkedin`, 12.11) — гостевой источник LinkedIn (`part_linkedin`): `enabled`=**false** · `source`='guest' · `queries` (пусто → `target_roles` профилей) · `append_remote` · `locations` (13.11: пусто → страны профилей + Worldwide) · `location_names` (имена локаций для LinkedIn) · `min_match_score`=70 (свой порог LinkedIn, #140) · `posted_within` (`f_TPR`) · `interval_hours`=8 · `hours` · `max_pages`=6 · `pages_per_query` · `max_details`=15 · `request_pause`=[6,12] · `backoff_hours`=2 · `max_age_days` · `max_attempts` · `max_llm_errors` · `proxy` (резерв). См. `part_linkedin.md`.
- `HashtagDiscoveryCfg` (`cfg.hashtag`, 07.11, P0.1) — хэштег-discovery каналов: `enabled`=**false** (вкл. после живого
  прогона) · `tags` (вакансия, вакансии, vacancy, job, hiring, remote, удаленка, работа, рекрутер, hr, cryptojobs, web3jobs) ·
  `pages_per_run`=5 · `interval_hours`=2 ±`interval_jitter_minutes`=20 · `page_delay_seconds`=[20,40] · `daily_call_cap`=60 ·
  `min_views`=20 · `broadcast_min_channels`=3 · `min_job_signal`=1 · `target_direction`=`hr` (направление из `DIRECTIONS`, кроме `other` и `mixed`; `None` отключает фильтр) · `auto_enqueue_daily_cap`=25. В `OnboardCfg` добавлены
  `pull_max_requests_per_min`=3.0 и `pull_prune_days`=14.
- `OnboardCfg` (`cfg.onboard`, 07.11) — очередь онбординга каналов: `enabled` · `push_count`=30 (резервный режим) · `push_per_direction`=15 · `mixed_push`=10 (обе квоты ≥0) ·
  `daily_cap`=30 (1..60) · `tick_minutes`=40 ± `tick_jitter_minutes`=10 · `pull_interval_min`=30 ·
  `pull_first_hours`=24 · `pull_read_limit`=50 · `spam_cutoff`=0.5 · `cleanup_delay_seconds`=[5,15] ·
  `pull_delay_seconds`=[2,5].
- `App.config_file_channels` — каналы из самого `config.yaml` (до домёрживания `extra_channels.txt`) = личные каналы
  владельца: `/unlisten` их только снимает с прослушки, никогда не отписывает.
- `ResumeBinding` — привязка «профиль-на-резюме»: `key` (lead/project; валидируется — без `:`/пробелов,
  ≤32, т.к. уходит в callback_data меню) · `title` (кнопки бота) · `profile` (YAML-файл) · `hh_title`
  (точное имя в поповере HH для Playwright) · `hh_id` · `cv_path` (путь к CV относительно корня
  проекта; прикладывается к TG-аутричу этого профиля; пусто → без вложения; хранится вне git в
  `data/cv/<key>/<оригинальное_имя>`; с 07.11 заполняется САМ при «➕ Добавить профиль из CV», см.
  [part_onboard](part_onboard.md)) · `professional_role` (роли HH этого профиля,
  объединяются в поиск) · `min_match_score` (пер-профиль порог; `None` → глобальный).
- `Profile` — свободная структура (`target_roles`/`target_sphere`/`target_domains`/`seniority`/
  `relevant_examples`/`reject_examples`/`salary_expectation`/`work_format`/`location`/`style`…), драйвит
  скоринг и генерацию; формат работы для поиска HH/Хабра/автопилота — только `scoring.format_preference` (#148 п.5; свободное `work_format` формат не решает), `location` → `area` в `build_hh_search`.
  `filter_keywords`/`role_exclude` (#148 п.2, 14.11) — единственный источник ключей keyword-гейтов (`filter_keywords` обязателен).
  **Роли и ключи — на языках вакансий, которые ищешь (рус + англ)**, напр. и «Рекрутер», и «Recruiter»: HH-дедуп и keyword-гейты
  матчат их буквально (решение владельца «3а», 14.11).
- `set_override(keys, value)` / `append_extra_channel` / `add_removed_channel` — запись в
  `data/*.yaml|txt` из меню бота (идемпотентно).

## Инварианты-грабли
- **`profile.local.yaml` — АВТОРИТЕТНЫЙ single-profile режим.** Если файл есть, он перекрывает
  `resumes`-биндинги целиком, а `profiles` остаётся ПУСТЫМ. Иначе второй оператор, забыв `resumes: []`
  в `config.local.yaml`, молча работал бы на профиле владельца. Потребители (`score_profiles`,
  `profile_choices_for_vacancy`) обязаны корректно падать на `{"default": profile}` при пустом `profiles`.
- **Дубликат `key` в `resumes` → `ValueError`; отсутствующий файл профиля → `FileNotFoundError`** —
  падаем на старте, а не молча работаем не на том профиле (класс B: не глушить).
- **Нет НИ ОДНОГО профиля** (нет `profile.local.yaml`, `resumes: []`, нет legacy `config/profile.yaml`) → WARN
- `profile_is_empty(profile) -> bool` (12.11) — пустой, если пусты ВСЕ `name`/`headline`/`summary`/`target_sphere`/
  `target_roles` (пробелы = пусто). + константа `PROFILE_MISSING_NOTICE`. **Зачем:** класс B — пустой профиль ≠ годный;
  на нём блокируется ЛЮБАЯ отправка (TG-аутрич ручной/автопилот/тень, email-черновик, HH-отклик), мониторинг/карточки
  работают. `main.py` на старте шлёт владельцу алерт. `app.profile` не hot-reload'ится → снятие блока = рестарт после /onboard.
  «профиль не найден… создай из `config/profile.example.yaml` или через /onboard» и пустой `Profile()`: бот должен
  стартовать, чтобы `/onboard` создал профиль. На `profile.example.yaml` НЕ падаем никогда (12.11).
  Legacy `config/profile.yaml` (если файл есть) ещё читается, но с WARN «переименуй в `profile.local.yaml` /
  `profile.<key>.local.yaml`» — только для дефолтного пути (`load_app(profile_path=None)`); явно переданный `profile_path`
  грузится без WARN.
- **Реальные профили — только вне git (12.11):** `config/profile.local.yaml` (single-mode) или
  `config/profile.<key>.local.yaml` (профиль-на-резюме; имя не пересекается с single-mode — ключ `local` запрещён
  в `_binding`). В репе — только обезличенный `config/profile.example.yaml`; `.gitignore` режет `config/profile*.yaml`
  кроме примера. Базовый `config.yaml` — `resumes: []`; биндинги владельца — в `data/overrides.yaml`.
- Мягкая валидация `Profile` намеренна (CV-онбординг пишет свободные поля); строгая — только у `Config`.

## Связи
- **Зовёт:** `_read_yaml`, `_deep_merge` (внутренние); pydantic.
- **Кто зовёт:** `main.load_app`, `part_onboard` (`reload_profiles` после CRUD профилей, 07.11), `core/context` (`App` в `AppContext`), `core/scoring`
  (`app.profiles`/`app.profile_for`), `core/settings_menu` (`set_override`), все части через `ctx.app`.

## Справочник полей настроек (`core/config.py`)
Сгенерирован 11.11 из кода: `поле` = значение по умолчанию — комментарий из кода. Секреты (`Settings`) берутся из `.env`, в yaml не пишутся.
Дрейф-скрипт требует упоминания КАЖДОГО поля: новое поле → строка здесь (или в доке модуля-потребителя).
- **Settings:** `anthropic_api_key` = `из .env` · `gemini_api_key` = `из .env` · `deepseek_api_key` = `из .env` · `tg_api_id` = `из .env` · `tg_api_hash` = `из .env` · `tg_phone` = `из .env` · `tg_bot_token` = `из .env` · `owner_tg_id` = `из .env` · `tgstat_token` = `из .env` — legacy: TGStat больше не используется (заменён нативным /similar)
- **AutopilotCfg:** `hh` = `False` · `tg_outreach` = `False` · `linkedin` = `False` · `tg_outreach_mode` = `'off'`
- **GeneralCfg:** `timezone` = `"UTC"` — в общем `config/config.yaml` тоже `UTC` (с 12.11; личный пояс владельца в общую базу НЕ класть); свой — `general.timezone` в `config/config.local.yaml` или `data/overrides.yaml` (пункта в `/settings` нет); влияет на cron-расписания (`main._build_scheduler`), «день» через `core/timeutils.tz_of`, время в сводке/диагностике/карточках · `relocation_penalty` = `Field(15, ge=0, le=100)` · `language_cap` = `Field(30, ge=0, le=100)` · `autopilot` = `AutopilotCfg`
- **ModelsCfg:** `deepseek_low_balance_usd` = `2.0` · `provider` = `"ollama"` — ollama (локально) | anthropic (облако) · `generation` = `"qwen2.5:7b"` — для провайдера: модель генерации · `relevance` = `"qwen2.5:7b"` — модель фильтра релевантности · `ollama_host` = `"http://localhost:11434"`
- **TgFilterCfg:** `keywords` = `list` — ⚠️ устарело и игнорируется (#148 п.2, 14.11): ключи только в профиле `filter_keywords`, при непустом — однократный WARN · `stop_words` = `list` · `role_exclude` = `list` — ⚠️ устарело, как `keywords` (в профиле — `role_exclude`) · `use_llm` = `True` · `llm_on_keyword_match_only` = `True` · `require_remote` = `False` — оставлять только удалёнку
- **TgMonitorCfg:** `retry_interval_minutes` = `20` · `retry_max_attempts` = `5` · `retry_max_age_hours` = `48` · `channels` = `list` · `digest_chat` = `""` · `filter` = `TgFilterCfg` · `min_match_score` = `0` · `low_info_cap` = `30` — B87: потолок без компании и деталей роли · `sender_resolve_daily_cap` = `20`
- **HhSearchCfg:** `text` = `""` · `area` = `None` — код(ы) региона/страны HH; список = несколько · `professional_role` = `list` — ID ролей HH (точный фильтр) · `salary` = `None` · `experience` = `None` · `employment` = `None` · `schedule` = `None` · `order_by` = `"publication_time"` — сортировка выдачи HH: свежие сверху (дефицит квоты — на свежие) · `extra_params` = `dict`
- **HabrCfg:** `enabled` = `False` · `base_url` = `"https://career.habr.com"` · `interval_hours` = `Field(6, gt=0)` · `hours` = `lambda: [9, 23]` · `per_page` = `Field(25, ge=1, le=100)` · `max_pages` = `Field(4, ge=1, le=20)` · `max_details` = `Field(15, ge=1, le=50)` · `request_pause` = `lambda: [4, 9]` · `max_age_days` = `14` · `max_attempts` = `Field(3, ge=1)` · `max_llm_errors` = `Field(6, ge=1)` · `divisions` = `lambda: [         "Менеджер проекта", "Менеджер продукта"…`
- **HhCfg:** `canary_enabled` = `True` · `canary_hours` = `lambda: [10, 20]` · `canary_keep_runs` = `7` · `dedup_region_days` = `14` · `base_url` = `"https://hh.ru"` · `search` = `HhSearchCfg` · `stop_words` = `list` · `daily_limit` = `20` — дневная квота АВТО-откликов бота (ручные на HH считаются отдельно) · `delay_seconds` = `lambda: [15, 90]` · `min_match_score` = `0` — вакансии с match-скором ниже — пропускать (0 = показывать все) · `vacancy_max_age_days` = `14` — горизонт свежести: старше → freshness 0 (НЕ отсекаем жёстко, просто в конце) · `priority_match_weight` = `0.6` — вес мэтча в приоритете показа · `priority_freshness_weight` = `0.4` — вес свежести в приоритете показа · `hot_max_age_hours` = `24` — «горящая»: не старше стольких часов · `hot_min_match` = `70` — «горящая»: мэтч не ниже — мгновенный пинг в обход батча · `screen_enabled` = `False` — фоновый скрининг: батчами искать мэтчи и слать карточки · `screen_batch` = `12` — сколько вакансий просматривать за один батч (с джиттером) · `screen_pause_min` = `30` — базовая пауза между батчами, минут (рандомизируется ×1..1.6) · `screen_hours` = `lambda: [9, 23]` — скринить только в эти часы (локально) · `nanny_enabled` = `True` — HH-няня: читать статусы откликов (приглашения/отказы) · `nanny_every_hours` = `4` — как часто няня проверяет страницу откликов · `nanny_max_pages` = `6` · `selectors_file` = `"part_hh/selectors.yaml"` · `browser_locale` = `""` · `browser_timezone` = `""` — locale/часовой пояс HH-браузера; пусто = из системы (Chrome берёт настройки ОС), заданное перекрывает; невалидный пояс → WARN и система (#148 п.9, 14.11)
- **TgRepliesCfg:** `max_classify_failures` = `3` · `pre_ingest_grace_hours` = `48` · `enabled` = `True` · `every_hours` = `3` · `dialogs_limit` = `300` · `messages_per_dialog` = `100` · `delay_seconds` = `lambda: [1, 3]`
- **TgOutreachCfg:** `replies` = `TgRepliesCfg` · `daily_limit` = `15` · `delay_seconds` = `lambda: [120, 600]` · `autopilot_min_match` = `80` · `shadow_min_match` = `70` · `autopilot_min_salary_rub` = `None` · `autopilot_min_salary_usd` = `None` · `autopilot_forbidden_languages` = `lambda: [         'немец', 'german', 'испан', 'spanish', …` · `autopilot_interval_min` = `20` · `autopilot_daily_limit` = `4` · `autopilot_quiet_start` = `22` · `autopilot_quiet_end` = `9` · `shadow_silence_days` = `3` · `shadow_window_days` = `7` · `shadow_min_samples` = `10` · `shadow_target` = `0.9`
- **LinkedInCfg (12.11, заменил заглушку `LinkedinCfg`):** `enabled` = `False` · `source` = `'guest'` · `queries` = `list` · `append_remote` = `True` · `locations` = `list` (13.11, было Worldwide + European Union) · `location_names` = `lambda: {'EU': 'European Union', 'UAE': 'United Arab Emirates', 'Georgia': 'Tbilisi, Georgia'}` · `posted_within` = `'r86400'` · `interval_hours` = `Field(8, gt=0)` · `hours` = `lambda: [9, 23]` · `max_pages` = `Field(6, ge=1, le=20)` · `pages_per_query` = `Field(1, ge=1, le=5)` · `max_details` = `Field(15, ge=1, le=50)` · `request_pause` = `lambda: [6, 12]` · `backoff_hours` = `Field(2, gt=0)` · `max_age_days` = `14` · `max_attempts` = `Field(3, ge=1)` · `max_llm_errors` = `Field(6, ge=1)` · `proxy` = `None` — резерв под браузерный источник
- **DiscoveryCfg:** `enabled` = `True` · `snowball` = `True` — собирать упомянутые/форварднутые каналы из потока · `min_subscribers` = `500` — флор авто-добавления: мельче — не 'auto', а в 'review' · `screen_posts` = `30` — сколько последних постов анализировать (выборка стабильнее) · `auto_enabled` = `True` — фоновый discovery без аппрувов · `auto_interval_min` = `20` — тик цикла, минут (= и пауза между авто-добавлениями) · `auto_daily_cap` = `0` — дневной лимит авто-добавлений (0 = без лимита) · `screen_per_tick` = `8` — сколько кандидатов просвечивать за тик (резолв юзернеймов flood-лимитится — щадяще) · `screen_hashed_per_tick` = `8` — лимит кандидатов с сохранённым peer · `screen_resolve_daily_cap` = `20` — общий бюджет резолвов кандидатов/сутки · `similar_source_cap` = `5` · `similar_every_hours` = `6` — как часто обновлять «похожие каналы» · `prune_enabled` = `True` · `prune_days` = `17.5` — 2.5 недели без релевантных постов -> удалить · `prune_every_hours` = `24` — как часто проверять пул на пруннинг · `max_candidates` = `150` — верхняя граница выборки кандидатов из БД · `manual_screen_cap` = `25` — /new_channels: предел резолвов за ручной прогон (анти-флуд) · `startup_resolve_cap` = `10` — старт: предел точечных резолвов каналов НЕ из диалогов (анти-флуд) · `screen_delay_seconds` = `lambda: [2, 5]` · `value_relevant_min` = `1` — МИНИМУМ HR-постов, чтобы канал вообще имел ценность (нет хитов → нет ценности, домен/размер не спасают) · `value_relevant_full` = `5` — столько HR-постов в выборке → полный балл релевантности (0..60) · `value_domain_full` = `3` — informational only since B85 — not used in score · `value_size_full` = `50000` — подписчиков на «полный» размер-балл (лог-шкала, 0..10) · `auto_add_min_score` = `55.0` — скор ≥ этого → тир 'auto' (авто-добавление) · `review_min_score` = `30.0` — скор в [review, auto) → тир 'review' (очередь ревью); ниже → skip · `auto_add_delay_seconds` = `lambda: [8, 20]` — пауза между подписками (join бан-чувствителен) · `manual_add_cap` = `5` — /new_channels: сколько 'auto'-каналов добавить за ручной прогон · `value_domain_keywords` = `lambda: [         "crypto", "web3", "blockchain", "defi",…`
- **OnboardCfg:** `enabled` = `True` · `direction_min_job_share` = `0.3` · `push_count` = `30` · `push_per_direction` = `15` · `mixed_push` = `10` · `daily_cap` = `30` · `tick_minutes` = `40` · `tick_jitter_minutes` = `10` · `pull_interval_min` = `30` · `pull_first_hours` = `24` · `pull_read_limit` = `50` · `spam_cutoff` = `0.5` · `cleanup_delay_seconds` = `lambda: [5, 15]` · `pull_delay_seconds` = `lambda: [2, 5]` · `pull_max_requests_per_min` = `3.0` · `pull_prune_days` = `14` · `aggregator_streak` = `5` (правило «агрегатор»: срабатывает при серии СТРОГО больше) · `aggregator_allow_channels` = `[]` (исключения — заполняет оператор в `data/overrides.yaml`, в коде пусто) · `employer_link_hosts` = `DEFAULT_EMPLOYER_HOSTS` (ATS/джоб-борды: ссылка на них — не «сторонний сайт») · `aggregator_neutral_hosts` = `[]` в коде; общий дефолт — секция `onboard:` в `config/config.yaml` (мессенджеры/соцсети/формы: max.ru, vk, instagram, whatsapp, x, youtube, forms.gle, `docs.google.com/forms`… — не «сторонний сайт»; запись `хост/путь` матчит хост + префикс сегментов пути) · свойство `aggregator_link_hosts` = employer + neutral (его передают правилу все вызовы)
- **PostSearchDiscoveryCfg:** `enabled` = `False` · `queries` = `list` — пусто = `target_roles` всех профилей (#148 п.2, 14.11) · `daily_queries` = `10` · `run_hour_local` = `11` · `jitter_minutes` = `40` · `max_age_days` = `60` · `max_pages` = `30` · `page_delay_seconds` = `lambda: [3, 8]` · `preview_cap` = `20` · `card_max` = `10` · `min_hr_share` = `0.15` · `max_ad_share` = `0.5` · `max_silence_days` = `30`
- **HashtagDiscoveryCfg:** `enabled` = `False` · `tags` = `lambda: [         'вакансия', 'вакансии', 'vacancy', 'job…` · `pages_per_run` = `5` · `interval_hours` = `2` · `interval_jitter_minutes` = `20` · `page_delay_seconds` = `lambda: [20, 40]` · `daily_call_cap` = `60` · `min_views` = `20` · `broadcast_min_channels` = `3` · `min_job_signal` = `1` · `target_direction` = `'hr'` · `direction_tags` = `lambda: {         'product': ['productmanager', 'product_…` · `direction_weights` = `lambda: {'hr': 0.6, 'product': 0.4}` · `auto_enqueue_daily_cap` = `25`
- **ResumeBinding:** `key` = `Field(min_length=1)` — идентификатор резюме (lead/project), непустой · `title` = `—` — имя для кнопок бота · `profile` = `Field(min_length=1)` — YAML-файл профиля относительно корня проекта · `cv_path` = `""` — CV относительно корня проекта · `hh_title` = `""` — точное название в поповере отклика HH (для Playwright) · `hh_id` = `""` — id резюме на HH (опционально) · `professional_role` = `list` · `min_match_score` = `None`
- **AnomaliesCfg:** `enabled` = `True` · `min_scanned` = `10` · `consecutive_days` = `2`
- **MetricsCfg:** `daily_summary_enabled` = `True` · `daily_summary_time` = `"09:30"` · `no_reaction_days` = `3` · `no_reaction_since` = `"2026-11-01T00:00:00+00:00"`
- **LettersCfg:** `variant_mode` = `"split"` · `voice_share` = `Field(0.5, ge=0, le=1)`
- **ScoringV2Cfg** (`Config.scoring_v2`, 11.11, скоринг v2 — потребитель `core/scoring_v2.py`, см. `scoring.md`): `presets` = `_default_scoring_presets()` — таблица пресетов по семейству ролей, `hr` и `neutral` (#148, 13.11: копия `hr` с плоской шкалой доменов 0.5 и пустым `startup_risk_domains` — для направлений без своего пресета) (`weights` 9 критериев 0..1 каждый независимо — `salary` с #144 (13.11) НЕ вес, `bonuses` relocation 0.07 / benefits 0.02, `scales` — все числа шкал; `scales.salary` = `hours_per_month` 160 · `period_guess_low/high` 0.2/5 · `low_ratio` 0.80 · `bonus_match` +10 · `bonus_below` −10 (бонус з/п вне нормировки); `scales.company_model.agency` = 0.5 (#144; product 1.0, outsource/outstaff 0.3); `role_grade.grade_unknown` = 0.5 и `employment.contract_unknown` = 0.0 (#144, были 0.8/0.6)) · `fx_to_usd` = `{USD:1, USDT:1, EUR:1.08, RUB:0.011}` — ТЕСТОВЫЕ курсы (USD за единицу) · `country_groups` = `{EU: 27 стран, LATAM: 20, APAC: 40, MENA: 19}` (регионы — #120, 12.11) — группы для `relocation_ready` и гео-привязок `core/remote_geo`; алиасы Latin America/LatAm→LATAM, Asia-Pacific/Asia Pacific→APAC, Middle East and North Africa→MENA. · `country_aliases` = варианты написания → каноническое имя (UAE/United Arab Emirates, USA→United States, UK→United Kingdom, Türkiye…; обе стороны сравнения идут через него) · `known_countries` = 198 англ. названий (члены ООН + Hong Kong, Kosovo, Palestine, Taiwan, Vatican City) — страна офиса вне списка = «не распознана», правило «чужой офис» не применяется. Ключи шкал пресета: `role_tasks_cap`=0.8 (ТЕСТОВОЕ), `salary.period_guess_low`=0.2 / `period_guess_high`=5; ключи `salary.high_ratio/high/below` удалены (#144), в старом yaml терпятся, а `weights.salary` → ошибка валидатора. Типы `Any` намеренно: кривой yaml не роняет `Config`, ошибки ловит `validate_scoring_v2`; не-словарь целиком → WARN + дефолты. yaml с `presets` заменяет дефолтные пресеты ЦЕЛИКОМ (без deep-merge).
- **Config:** `scoring_v2` = `ScoringV2Cfg` · `letters` = `LettersCfg` · `metrics` = `MetricsCfg` · `cv_path` = `""` — Single-mode CV relative to project root; bindings use ResumeBinding.cv_path. · `anomalies` = `AnomaliesCfg` · `general` = `GeneralCfg` · `models` = `ModelsCfg` · `tg_monitor` = `TgMonitorCfg` · `hh` = `HhCfg` · `habr` = `HabrCfg` · `tg_outreach` = `TgOutreachCfg` · `linkedin` = `LinkedInCfg` · `discovery` = `DiscoveryCfg` · `onboard` = `OnboardCfg` · `hashtag` = `HashtagDiscoveryCfg` · `post_search` = `PostSearchDiscoveryCfg` · `resumes` = `list`
- **Profile:** `name` = `""` · `headline` = `""` · `direction` = `""` · `agency_cap` = `None` · `summary` = `""` · `location` = `""` · `work_format` = `""` · `salary_expectation` = `""` — учитывается в match-скоринге HH · `target_roles` = `list` · `target_sphere` = `""` · `relevant_examples` = `list` · `reject_examples` = `list` · `seniority` = `""` · `target_domains` = `list` · `contacts` = `dict` · `domains` = `list` · `skills` = `list` · `metrics` = `list` · `experience` = `list` · `education` = `list` · `languages` = `list` · `citizenship` = `list` — страны гражданства (#120, 12.11): требование «граждан <C>» в `core/remote_geo` проверяется по ним, пусто → неизвестно (без наследования от первого профиля, #148); не-список и нестроки отбрасываются · `style` = `dict` · `scoring` = `dict` — блок скоринга v2 (11.11): `preset` (`hr`) · `grade` · `location_region` (`abroad`|`ru`) · `location_country` · `format_preference` (`remote_only`|`hybrid`|`office`|`any`) · `employment_preference` (`full_time` — полная занятость в письме) · `relocation_ready` (страны/группы) · `salary_expectations` (`[{amount, currency USD|EUR|RUB|USDT, period month|year|hour}]`) · `adjacent_roles` (`[{name, pct 0..100}]`) · `weight_overrides` (правка весов/бонусов пресета) · `domain_tiers` (опц. правка шкалы доменов). Не-словарь → WARN + `{}`; разбирает мягко `core.scoring_v2.effective_scoring` (#148, 13.11: БЕЗ наследования от верхнего профиля; `preset` при отсутствии — по заполненному `direction`; обязательные поля — `core.scoring_v2.REQUIRED_SCORING_FIELDS`, неполный профиль выпадает из v2 только сам).
- `Profile.scoring.employment_preference` — обязательное поле (#148, без наследования): `full_time` | `part_time` | `contract` | `project` | `any`; используется для формата письма, не влияет на `score_v2`. Некорректное значение — ошибка валидации v2.
- **App:** `settings` = `—` · `cfg` = `—` · `profile` = `—` · `profiles` = `dict` · `config_file_channels` = `set` · `root` = `PROJECT_ROOT` · `db_path` = `DB_PATH`

## Пути/секреты (константы модуля)
Конфиги/профили — в каталоге **`config/`**: `config/config.yaml` · `config/profile.example.yaml` (пример, в git) ·
`config/config.local.yaml` · `config/profile.local.yaml` · `config/profile.<key>.local.yaml` (legacy `config/profile.yaml` —
читается, только если есть файл)
(+ `*.proposed.yaml` онборда там же). Прочее `PROJECT_ROOT`-относительное: `data/db.sqlite` ·
`data/jobbot`(.session) · `data/overrides.yaml` · `data/extra_channels.txt` ·
`data/removed_channels.txt` · `.env`. **`*.local`/`*.proposed`/`.env`/`.session` — НЕ в git**
(паттерны `.gitignore` без слэша матчат и внутри `config/`). `resumes.profile` указывает
`config/profile.<key>.local.yaml` (резолв `PROJECT_ROOT/binding.profile`). БД не трогает.
- **07.11:** `MetricsCfg.no_reaction_days=3` (порог корзины «без реакции» в `/metrics`) + `MetricsCfg.no_reaction_since="2026-11-01T00:00:00+00:00"` (нижняя граница TG-части корзины; валидатор нормализует в UTC, naive = UTC, пусто = без границы), `HhCfg.nanny_max_pages=6`; **09.11:** `HhCfg.canary_enabled=True`, `canary_hours=[10,20]` (валидатор `validate_canary_hours`: 0 ≤ start < end ≤ 24), `canary_keep_runs=7` — канарейка разметки HH (см. part_hh.md)
  (сколько страниц откликов HH читает няня).
- **07.11:** `TgOutreachCfg.replies: TgRepliesCfg` — `enabled=True`, `every_hours=3`, `dialogs_limit=300`,
  `messages_per_dialog=100`, `delay_seconds=[1,3]`, `pre_ingest_grace_hours=48`, `max_classify_failures=3` (трекер TG-ответов `/tg_replies`).

- `Profile.direction` — направление профиля; некорректное значение заменяется пустым с предупреждением.
- `Profile.agency_cap` (`int|None`, 09.11) — потолок мэтча для роли ВНУТРИ кадрового агентства (`core/agency.py`); у всех
  профилей юзера в `config/profile*.yaml` = 75; нет поля → без потолка (новые профили из онборда — без поля, осознанно);
  невалидное (не int / bool / вне 0..100) → WARN + `None`. CRUD-редактирование профиля (`_update_profile_yaml`) поле сохраняет.
- `HashtagDiscoveryCfg.direction_tags` и `direction_weights` — теги и доли запросов по направлениям. Для `target_direction` всегда используются `tags`; `direction_tags` задаёт теги остальных направлений.
- **09.11:** `LettersCfg` (`Config.letters`): `variant_mode` = `split`|`base`|`voice` (дефолт `split` — случайно base/voice на каждое письмо; `voice` — голос дефолтом одной строкой), `voice_share=0.5` (0..1, доля voice в split). P0 3 шаг 5.
