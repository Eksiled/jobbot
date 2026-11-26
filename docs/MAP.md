# Jobbot — карта системы (текстовая копия)

> **v78 · 26.11.2026.** Копия визуальной карты (артефакт владельца на claude.ai), чтобы её мог читать любой агент.
> Здесь только модули, главные методы и связи между ними. Детали методов — `docs/modules/*.md`, история — `CHANGES.log`.
> Обновляет владелец вместе с артефактом (версия в шапке обязана совпадать). Партнёр карту не правит: структурные изменения
> (новый модуль, новая связь между модулями, смена публичного метода) перечисляет в описании PR.

## Как читать
Сверху вниз: внешние системы → вход (`main.py`, `AppContext`) → части (конвейеры) → ядро (`core/`) → хранилище (SQLite).
Все части ходят в ядро через `AppContext`. «Косвенно» — вызов не напрямую (LLM через `text_gen`, перезагрузка профилей, офлайн-скрипты).

## Внешние системы
| Система | Чем подключена | Кто ходит |
|---|---|---|
| LLM — DeepSeek + Ollama (фолбэк) | HTTP | только `core/text_gen` (контакты владельца маскирует `core/privacy`) |
| Telegram | aiogram — бот-панель; Telethon — аккаунт пользователя (каналы, ЛС); 2-й аккаунт — только скрипты каталога | `part_tg_monitor` (посты), `part_tg_outreach` (ЛС + CV), `core/notify` |
| HH.ru | Playwright, браузер с логином пользователя | `part_hh` |
| Хабр Карьера | открытый JSON, без логина | `part_habr` |
| LinkedIn | HTML, гостевое чтение без логина | `part_linkedin` |
| Фиды удалёнки (Himalayas, Jobicy) | открытый JSON, без логина; Jobicy не чаще раза в час | `part_ats` |

## Вход и общий контекст
- **`main.py`** — `load_app` · scheduler · `setup(ctx)` каждой части.
- **`AppContext`** (`core/context`) — общий контейнер: `app` (конфиг + профили), `db` (SQLite), `notifier` (бот, кнопки),
  `textgen` (LLM), `scheduler` (расписание), `tg_client` (Telethon), рантайм-флаги и локи, `scoring_v2_enabled` (флаг v2).

## Части (конвейеры)
### `part_tg_monitor` — вакансии из TG
- приём поста: `NewMessage → split_digest → _classify → _deliver_row → карточка`; `digest_split.split_digest` — пост-подборка делится на вакансии-части (`tg_vacancies.part_no`, вставка частей одной транзакцией `DB.add_tg_vacancy_parts`); шапка подборки — только в оценку нейросетью, отсечки по тексту части (#278, решения 55а 56а 68а 69а 72а)
- `filtering` — гейт по ключам профилей (`profile_keyword_gate`, запрещающие слова с отрицанием — `text_match.first_forbidden`) → LLM по прошедшим профилям, `classify_apply` (контакт в хвосте поста с призывом/📩 или почтой рядом — личный, не промо канала; рекламная строка «реклама/ads/admin» — не личный контакт, #294)
- `channel_onboard` — подключение каналов: push (подписка) / pull (чтение без подписки); стартовый набор после анкеты (К6: pull сразу, вступление фоном, `join_state`); имеющиеся подписки (К8: фоновый цикл `tg_existing_subs`, ≤`existing_daily_cap`/сутки)
- `discovery` · `hashtag` · `post_search` — поиск новых каналов → каталог → pull (авто); агрегатор (серия внешних хвостов) — отказ до авто-тира во всех трёх (#275); `screen_profile` — скрининг по направлению профиля
- `retry` — повтор при сбое (смоук — локальный набор `local/smoke.py`, вне git)
- здоровье связи (#300): `_health_tick` — пинг раз в 3 мин, переподключение под таймаутом, алерт после `reconnect_alert_after_failures` сбоев; `_pulse_tick` (джоба `tg_pulse`) — сторож пульса; догон `_backfill` — отдельной задачей под замком, уважает флуд-бэкофф, маркер `tg_last_seen` только после полного прохода, окно `backfill_max_hours`; каждый фоновый await Telethon — через `core/background.call_with_timeout`
- ещё: `channel_value` · `tg_cancel` · `catalog_collector`

### `part_tg_outreach` — аутрич рекрутёрам
- `outreach_task` — «Написать» → черновик → ЛС + CV; блок «🧭 Сомнения рекрутёра» владельцу
- `autopilot_tick` — off / тень / вкл (4 в день)
- `replies` — разбор ответов рекрутёров (раз в час) + «💬» о новом сообщении в диалоге
- `routing` — куда откликаться, кнопки

### `part_hh` — HH.ru
- `runner` — `run_hh_cycle` · `show_deferred`
- `parser` · `ranking` — сбор вакансий (листает страницы выдачи до виденных, `page_stop_reason`; потолок `hh.max_pages_per_pass`; недоразобранное — `AppContext.hh_pending`, #279), сортировка
- `apply` — `apply_to_vacancy` (отклик)
- `nanny` · `invites` — статусы, приглашения
- `block` · `canary` — капча/разлогин, разметка HH
- `hh_dedup` — ключ дедупа без «IT-/полного цикла»; ещё `link_check` · `browser`

### `part_habr` — Хабр Карьера
- `run_habr_pass` — раз в ~6 ч → оценка → карточка; ещё `logic` · `client` · `habr_mark`
- `divisions` — `effective_divisions`: ручные `habr.divisions` или подбор специализаций по ролям профилей (LLM по справочнику `config/habr_divisions.json`, кэш в meta) (#186); по умолчанию Хабр вкл, тумблер «🟪 Хабр» в /panel

### `part_linkedin` — LinkedIn (гость)
- `source` → фильтр «страны и формат профилей» → оценка → доставка; повтор той же вакансии в другой стране не доставляется (`core/repeat_rule.is_repeat`, статус `repeat`, B97)
- проход (#273, 19.11): растущая пауза при 429 (kv `linkedin_backoff_streak`, ступени `backoff_steps_hours`), метка `linkedin_last_pass_at` только после успеха (рестарт не даёт внеочередного прохода), очередь > `max_pending` → поиск пропускается, дочитывание — свежие первыми, `pending` старше `pending_stale_days` → `stale` (не отказ)

### `part_ats` — фиды удалёнки (#102, слайс 1)
- `run_ats_pass` — `sources` (протокол `BoardSource`: Himalayas, Jobicy) → `logic` (фильтр названия и гео профилей; источники «только удалёнка» без среза формата) → оценка путём Хабра → карточка; ещё `ats_mark`; дневной лимит запросов, выкл по умолчанию, тумблер «🌍 Фиды удалёнки» в /panel

### `part_onboard` — настройка по CV
- `form_flow` — анкета онборда в боте: CV → вопросы по `FIELDS` (мультивыбор — переключатели + «Далее») → сводка → профиль + роли HH (`select_hh_roles`) → стартовые каналы (К6) → очередь проверки подписок (К8); повторная анкета из меню профилей (`start_redo`, старая версия в архив); черновик в `kv`; `form_state` — чистые переходы шагов
- `form_flow.remind_tick` — задача `onboard_remind`: напоминание о брошенной новой анкете (К3, тихие часы автопилота; `remind_state` — чистые правила); после первой анкеты — блок «Включить тень» (К4, `core/settings_menu.enable_tg_shadow`)
- `style_flow` — меню «✍️ Стиль писем» (кнопки «✍️ Манера письма», «🧬 Правила голоса») и предложение манеры после первой анкеты; тон удалён (#195)
- `manner_flow` — шаг «манера письма» (#185 S3): 5 вопросов кнопками + 3 образца с отсевом похожих на ИИ + вопрос «)» только при «)» в образцах (#252) → `style.manner` (+статистика, род); `manner_state` — чистые переходы; `voice_learning_flow` — фоновый разбор правок после отправки (#190 Ч3); `voice_rules_flow` — экран правил голоса (переключатели ✅/⬜, «💾 Сохранить выбранные») и «🧬 Правила голоса» в меню; вход (#190) — кнопка «✍️ Настроить манеру» в предупреждении `style_gate.ask` и «✍️ Манера письма» в меню «Стиль писем»
- `sources_flow` — после ПЕРВОЙ анкеты: `apply_autoenable` (решение + запись в overrides) → `send` (сообщение «что включено» + кнопки «Выключить»); правила — `core/sources_autoenable` (`plan_autoenable`, `build_message`, `set_source`, `should_enable_hh_on_role` — первая роль включает фон HH) (#177)
- профили — правка, удаление в архив; CV → `data/cv` (`cv_store`)
- `onboard_form` — анкета одним списком полей (`FIELDS`, `parse_answer`, `missing_fields`, `can_finish`) · `onboard_llm` — проверка должности, перевод ролей, предложения смежных ролей и ключевых слов (через `text_gen`) · `cv_store` — CV и черновик CV

## Ядро `core/`
| Блок | Модули и главные методы |
|---|---|
| Бот и меню | `notify` — send · confirm · choose · triage · `settings_menu` — /panel, /settings · `diagnostics` — /status, /deferred, /channels · `daily_summary` — сводка 09:30, «Пропущенное» · `health` — /health · `onboard_gate` — decide · profiles_ready (до первого полного профиля работают только `/start`, `/help`, `/status`, `/ping`, `/health` и анкета) |
| Тексты и LLM | `text_gen` — match_score · analyze_vacancy · cover_letter_draft · outreach_draft (письмо-конструктор #262; `_code_lines` — формат/локация/«Резюме во вложении» кодом) · recruiter_doubts · extract_match_facts (факты для v2) · `privacy` — mask_private (контакты не в LLM) · `letter_guard` · `letter_flags` — проверка письма · `letter_lang` — is_russian (письмо на языке вакансии, повтор по языку, B98) · **новый модуль писем #185 (за `letters.engine`, по умолчанию legacy):** `letter_factmap` — profile_facts · factmap_prompt · parse_factmap (LLM-1: вопросы, кодовые фразы, ключевые термины, 1–2 факта, адресат) · `letter_manner` — Manner · sample_stats · ai_like_flags · infer_gender · manner_rules · `letter_pieces` — Piece · Letter · render · `letter_assemble` — greeting · pick_closing · assemble · `letter_checks` — check_letter · profile_numbers · `code_phrase` · `vacancy_grade` · `letter_pairs` · `onboard` — CV → профиль, mask_all_contacts, select_hh_roles (роли HH из справочника) · `voice` — check_sample (образцы шага манеры) · `text_gen` — neutral_block · voice_block (без манеры — нейтральный блок) · `style_gate` — voice_of · has_manner · style_missing · ask (без манеры — предупреждение) · `manner_edit` — describe · options · with_param · rules_text (экран манеры: параметры, правила голоса, #194/#252) · `person_voice` — голос один на человека: манера + образцы + правила голоса + наборы фраз `phrases` (#262) в kv `person_voice`; запись — только `update` под общей блокировкой, перенос из профилей (#193) · `voice_rules` — build_prompt · parse_rules · touches_manner_dimension · rules_lines (правила голоса, #190 Ч2; не трогают измерения манеры, #252) · `voice_learning` — отбор правленых пар · порог · курсор · промпт (обучение на правках, #190 Ч3) · `text_gen.manner_block` — правила `style.manner` в промпте перефраза (метка письма `builder`) · **письмо-конструктор #262:** `letter_build` — факты CV · сила совпадения · trim_lists · check_paragraph (цифры, компании, тире/двоеточия/пафос, перечни, повтор оборотов/темы, «Ещё», «сам/лично» не из CV) · сборка блоков (приветствие · представление · 1–3 доказательства по длине манеры · завершение) · years_phrase · `letter_gen` — generate (выбор строк CV, перефраз одного факта, судья смысла по абзацу: новый факт / завышение / подмена; сбой ≠ «чисто»; название вакансии TG) · `letter_cv` — cv_texts · cv_path_for_language (CV и вложение по языку письма) · `letter_phrases` — edge_edits · intro_edit · effective (наборы приветствий/завершений и шаблон представления по правкам владельца) · `letter_name` — name_in_opening (имя+фамилия кандидата в абзаце → отказ, #258) |
| Оценка и фильтры | `scoring` — score_profiles · best_key · match_lines · `relocation` — office_format · office_cut (офис/гибрид по профилям) · `autopilot` — autopilot_checks (под профиль кандидата) · `remote_geo` · `language_req` — гео/язык (гражданство) · `catalog` · `direction` — каталог каналов, направление · `scoring_v2` — score_v2 (потолок «мало деталей» только без роли и компании — `has_role_or_company`, #280) · format_accepting_profiles · `scoring_v2_shadow_io` — тень v2 (факты в записи), кнопка v2b · `catalog_transfer` — build_export · plan_import · `catalog_cleanup` — classify_junk · `catalog_labels` — метки каталога (kind/purpose/liveness) |
| Инфраструктура | `config` — load_app · reload_profiles · `context` — AppContext · `background` — фоновые циклы + рестарт · `call_with_timeout` (таймаут фоновых await, бросает зависшее, #300) · defer_until_ready / release_deferred / refresh_profiles_ready (фон стартует после первого полного профиля) · `metrics` — воронка по времени события · anomaly_job · balance · `logging_setup` · `timeutils` · `flood` · `catalogs` — справочник ролей HH, /addrole · `catalog_autoload` — autoload_catalog (каталог каналов из файла репозитория при старте) · `resolve_gate` — gate_of · session · resolve_entity · can_resolve (единый гейт резолвов Telegram: замок, пауза, суточный бюджет с резервом ручного аутрича, общий FloodWait, #7/#251) |

## Хранилище — `core/db` (SQLite, `data/db.sqlite`)
`tg_vacancies` · `hh_applications` · `habr_vacancies` · `linkedin_vacancies` · `board_vacancies` (#102) · `channel_catalog` · `channel_onboard` ·
`tg_threads` · `tg_autopilot_shadow` · `action_log` · `kv` · `metrics_daily` · `llm_cache`

## Скрипты вне бота — `scripts/`
`catalog_build` · `catalog_cleanup` (мягкая пометка мусора) · `catalog_labels` (метки kind/purpose/liveness) · `catalog_collector` (similar — 2-й аккаунт) · `tgstat` · `catalog_label_directions` · `catalog_export` / `catalog_import` (каталог → партнёру) · `smoke_live_checks` (дымовая проверка установки, только чтение) · …

## Связи (стрелки карты)
| Откуда → куда | Что передаётся |
|---|---|
| Telegram → `part_tg_monitor` | посты каналов |
| `part_tg_outreach` → Telegram | ЛС рекрутёру + CV |
| `part_hh` → HH.ru | Playwright (поиск, отклик) |
| Хабр → `part_habr` | JSON вакансий |
| LinkedIn → `part_linkedin` | HTML вакансий |
| Фиды удалёнки → `part_ats` | JSON вакансий |
| `main.py` → `AppContext` | сборка контекста |
| `AppContext` → части | зависимости (`setup(ctx)`) |
| `part_tg_monitor` → `part_tg_outreach` | вакансия для «Написать» |
| `part_tg_monitor` → `part_hh` | 🟦 «через HH» → `apply_from_tg` |
| `part_onboard` → `part_hh` | резюме |
| `part_onboard` → `core/config` (косвенно) | `reload_profiles` + revalidate v2 |
| `part_onboard/form_flow` → `core/onboard_llm` → `text_gen` (косвенно) | проверка и предложения нейросети для анкеты |
| `core/onboard_form` → `core/direction` | `DOMAIN_LABELS` / `map_target_domains` — шаг «Целевые сферы» кнопками, нераспознанное — явно (15.11) |
| `part_tg_monitor/discovery` → `core/catalog` (`aggregator_streak`/`is_aggregator`) + `channel_onboard_io.telethon_post_dict` | агрегатор не получает тир auto/review — отказ до нейросети (#275, 19.11) |
| `part_hh/runner` → `core/onboard_form` (`country_names_ru`) → `core/catalogs` | регион поиска HH — страна анкеты `scoring.location_country` → русское имя → точное совпадение с регионом HH (#160, 19.11); свободного `location` больше нет, релокация — `scoring_v2.profile_country` |
| `main.py` → `build_textgen(country_names_ru=, country_groups=)` → `text_gen.render_profile` | страна и «Готов к переезду» по-русски, свои группы стран раскрываются в тексте профиля для нейросети (#160, 19.11) |
| `part_onboard/form_flow` → `part_onboard/sources_flow` → `part_linkedin.source` | `probe_guest_search` — проверка доступности LinkedIn; запись источников — `core/config.set_override` (#177) |
| `core/settings_menu` → `core/sources_autoenable` | `set_source` (кнопки «Выключить»), `should_enable_hh_on_role` (`/addrole` и галочка роли) |
| `part_onboard/form_flow` → `part_onboard/style_flow` | `offer` — предложение шага стиля после первой анкеты (К7в) |
| `part_onboard/style_flow` → `part_onboard/manner_flow` | меню «Стиль писем» и предложение после анкеты ведут в шаг манеры (`omanner:menu`) (#195) |
| `part_tg_outreach` / `part_hh/runner` → `core/style_gate` | `voice_of` / `has_manner` / `style_missing` / `ask` — предупреждение без манеры («✍️ Настроить манеру»); автопилот без манеры не шлёт (#195) |
| `part_onboard/style_flow` → `core/style_gate` | `set_menu_opener` — открыть меню шага стиля из предупреждения (без ребра core→part) |
| `part_onboard/manner_flow` → `core/style_gate` | `set_manner_opener` — шаг манеры из предупреждения (#190) |
| `core/text_gen` → `core/letter_manner` | `manner_block` — манера в промптах старого модуля (#190) |
| `part_onboard/manner_flow` → `part_onboard/voice_rules_flow` → `core/text_gen` | после шага манеры `propose` → `extract_voice_rules` (DeepSeek, 3–6 правил голоса) → экран подтверждения по правилам → `style.voice_rules` (#190 Ч2) |
| `part_onboard/manner_flow` → `core/manner_edit` | экран «✍️ Манера письма»: параметры кнопками (stats/образцы/правила не трогаются) (#194) |
| `core/text_gen` / `core/style_gate` / `part_onboard/manner_flow` / `voice_rules_flow` / `voice_learning_flow` → `core/person_voice` | голос (манера, образцы, правила) — одна запись на человека; тон — по профилю; з/п в письмах нет (#262); перенос при старте `manner_flow.migrate_voice` (разные манеры → выбор кнопкой) (#193) |
| `core/text_gen` → `core/voice_rules` | `manner_block` добавляет подтверждённые правила (`rules_lines`); сбой нейросети ≠ «правил нет»; в письма — только confirmed |
| `part_onboard/style_flow` → `part_onboard/voice_rules_flow` | кнопка «🧬 Правила голоса» в меню стиля |
| `part_hh/runner` / `part_tg_outreach` → `part_onboard/voice_learning_flow` | `schedule` после отправки письма (фоном) → `DB.edited_letter_rows` (по `letter_profile`) → `TextGen.learn_voice_from_edits` (раз в `letters.voice_learn_every` правленых писем профиля, только при манере) → экран `voice_rules_flow` (#190 Ч3) |
| `part_onboard/style_flow` → `part_onboard/manner_flow` | кнопка «✍️ Манера письма» в меню стиля (#190) |
| `part_onboard/form_flow` → `core/settings_menu` | `enable_tg_shadow` — «Включить тень» после первой анкеты (К4) |
| `main.py` → `core/catalog_autoload` → `core/db` | файл `data/catalog/channel_catalog.json` → каталог (новые каналы, пустые поля) |
| `main.py` → `core/notify` → `core/onboard_gate` | install_onboard_gate — блокировка команд до профиля |
| `part_onboard` → `core/background` | release_deferred + refresh_profiles_ready после записи профиля |
| `part_onboard/form_flow` → `core/diagnostics` → `core/db` | `start_starter_channels` — стартовый набор каналов после анкеты (К6) |
| `part_onboard/form_flow` → `core/diagnostics` → `part_tg_monitor/channel_onboard_io` | `queue_existing_subscriptions` → `enqueue_existing_subscriptions` — проверка имеющихся подписок в очередь (К8) |
| `part_tg_monitor` → Telegram (основной аккаунт) | `tg_existing_subs`: `get_dialogs` + чтение подписок по id, без резолвов |
| `part_hh` → `core/text_match` | стоп-слова и запрещающие слова с отрицанием (`first_forbidden`, правила `tg_monitor.filter.negation`) |
| все части → ядро | через `AppContext` |
| `part_ats` → `part_habr.runner._analyze` → `text_gen` (косвенно) | оценка вакансии фида тем же путём, что Хабр (`score_profiles` → `capped_analysis` → `threshold_for_key` → `with_v2`) |
| `part_ats` → `part_linkedin.logic` + `part_tg_monitor.filtering` + `core/repeat_rule` | страны профилей и бэкофф, фильтр по названию, правило повтора |
| `core/settings_menu` · `part_hh/runner.show_deferred` · `core/scoring_v2_shadow_io` → `part_ats` | тумблер, «Отложенные», разбивка v2 |
| `part_linkedin/runner` → `core/repeat_rule` | правило повтора при доставке (компания + позиция + начало текста + окно дат, B97) |
| `core/letter_checks` → `core/letter_flags` + `core/letter_lang` | проверки письма v2 (#185) |
| `core/letter_factmap` → `core/code_phrase` | кодовые фразы — кодом, не от LLM (#185) |
| `part_onboard/manner_flow` → `core/letter_manner` + `core/voice` | шаг «манера письма» (#185) |
| `part_habr` → `part_habr/divisions` → `text_gen` (косвенно) | подбор специализаций Хабра по ролям (#186) |
| `core/text_gen` → `core/letter_gen` → `core/letter_build` | письмо-конструктор (#262): `generate` с обязательными маской компаний и проверкой утечек; «мало фактов» (0 доказательств) → HH предупреждение в карточке, TG автопилот needs_manual, тень block · число фактов — по общему мэтчу бота (HH — профиль выбора, TG — профиль карточки; #264) · строки CV под обязанности вакансии, нет обязанностей → по названию роли (#265/#269) · один факт → строка CV целиком (#270) · перефраз отклонён → строка почти дословно (#266) · просьба вакансии («расскажите/укажите…», по всему тексту) → ответ первым абзацем из CV, нет ответа → предупреждение (`unanswered_warnings`), автопилот TG держит; строки CV с числами — без чисел; свой «Меня зовут» без флага (#277) |
| `part_hh/runner` / `part_tg_outreach` → `core/letter_cv` | тексты CV для письма; вложение TG — CV языка письма (нет — исходный CV + WARN) |
| `part_hh/runner` / `part_tg_outreach._deliver` → `part_onboard/phrase_offer_flow` → `core/letter_phrases` + `core/person_voice` | после отправки (фоном): правка приветствия/завершения/представления → «Запомнить эту формулировку?» (колбэки `ophr:`, TTL 7 дн.); правка факта → подсказка «правится в профиле» |
| `core/text_gen` → `core/letter_lang` | язык вакансии/письма, фильтр оборотов тона (B98) |
| `core/text_gen` → LLM (косвенно) | промпты, контакты замаскированы `privacy` |
| ядро → `core/db` | всё состояние |
| `scripts/` → `core/db` (косвенно) | офлайн-сборка/перенос каталога |
| `part_tg_outreach` / `part_tg_monitor` (мониторинг, discovery, онборд каналов) → `core/resolve_gate` → Telegram | любой резолв юзернейма/id только через гейт; отказ гейта = отложить, не вердикт; FloodWait одного места тормозит все (#7) |
| `scripts/catalog_collector` → Telegram (2-й аккаунт) | похожие каналы (similar), лимит резолвов в сутки |

## Свёрнуто (мелкие модули, описание — в доке родителя)
`channel_preview` · `vacancy_key` · `text_match` · `hh_delivery` · `text_norm` · `contacts` · `catalog_collector` ·
`probe_hr_chats` · `cv_read` · `anomalies` · `fetch_channel_preview` · `tg_hashtag` · `agency` ·
`autopilot` · `retry` · `tg_cancel` · `scoring_v2_shadow` · `card_state` (Хабр) · `dreamoffer_seed` · `rescore_tg_legacy` ·
`__init__` (точка входа каждой части: `setup`).

Сетап второго разработчика — папка `setup/` (не код).
