# Jobbot — проектная документация

Один документ по разделам. Обновляется по мере изменения поведения модулей (не копить до dev → master).
Дата последней правки: 2026-11-06.

> **Детали по модулям — в `docs/modules/<module>.md`** (17 файлов, с 06.11): назначение, публичные
> методы с «зачем», инварианты класс A·B, связи, таблицы БД. Структурная карта системы — артефакт
> `A9xzejv7w7SjwFdKC1V3eR`. Рабочее правило (CLAUDE.md/AGENTS.md): перед фичей смотреть карту →
> открывать только нужные модуль-доки, а не весь этот файл. Этот PROJECT.md — общий обзор/поток данных.

Оглавление:
1. [Что это и для кого](#1-что-это-и-для-кого)
2. [Архитектура и модули](#2-архитектура-и-модули)
3. [Поток данных (что за чем)](#3-поток-данных-что-за-чем)
4. [Команды и панель бота](#4-команды-и-панель-бота)
5. [Конфиг: ручки, которые реально крутим](#5-конфиг-ручки-которые-реально-крутим)
6. [Файлы данных и состояние](#6-файлы-данных-и-состояние)
7. [Эксплуатация: запуск, автозапуск, сон ОС](#7-эксплуатация-запуск-автозапуск-сон-ос)
8. [Версии и процесс релиза](#8-версии-и-процесс-релиза)
9. [Безопасность и анти-бан](#9-безопасность-и-анти-бан)
10. [Бэклог и развилки](#10-бэклог-и-развилки)

---

## 1. Что это и для кого

Локальный бот-ассистент поиска работы. Крутится на машине владельца (Windows),
управляется через Telegram-бота. Профиль владельца: рекрутинг/Executive Search,
ищет HR/TA-роли, удалёнка (готов к релокации). Принцип по умолчанию —
**human-in-the-loop**: перед любой отправкой наружу бот показывает черновик в
Telegram и ждёт подтверждения кнопкой.

Три живых источника + два на будущее:
- **TG-мониторинг** (Часть 1, активна) — читает каналы с аккаунта-юзера (Telethon),
  фильтрует релевантное, шлёт карточкой в бот.
- **HH** (Часть 2, активна) — Playwright-браузер под залогиненным профилем, скрининг
  вакансий + отклик по подтверждению, HH-няня тащит статусы откликов.
- **Discovery** — само-курирование пула TG-каналов (похожие, авторасширение, пруннинг).
- **TG-аутрич** (Часть 3) — первый круг готов: кнопка «Откликнуться» + ЛС рекрутёру по подтверждению
  (анти-бан, `/outreach_on`). **LinkedIn** (Часть 4) — гостевое чтение вакансий без логина (M2, 12.11; `docs/modules/part_linkedin.md`).

---

## 2. Архитектура и модули

Точка входа `main.py`: грузит конфиг → поднимает `DB`, `Notifier`, `TextGen`,
`AppContext`, `AsyncIOScheduler` → регистрирует `diagnostics`, `settings_menu`,
`metrics` и все `PARTS` → прогрев LLM (для ollama) + ежечасный снапшот метрик →
`notifier.start_polling()` (блокирует до Ctrl+C).

### core/
- `config.py` — всё чтение конфига. `Settings` (.env, pydantic-settings),
  `Config` (config/config.yaml, pydantic-модели), `Profile` (config/profile.yaml, мягкая валидация).
  `load_app()` мёржит `data/overrides.yaml` поверх yaml, домёрживает
  `data/extra_channels.txt`, исключает `data/removed_channels.txt`.
  `set_override()`/`append_extra_channel()`/`add_removed_channel()` — запись.
- `db.py` — SQLite (raw sqlite3). Таблицы вакансий (tg/hh), откликов, журнала
  действий, кэша LLM, `metrics_daily`, `discovered_channels` (value_score/tier),
  `channel_catalog` (каталог каналов: жанровая оценка + метка направления),
  `kv` (durable-маркеры, напр. `last_seen`). Общий `RLock` сериализует все обращения
  к соединению, включая потоки LLM. Дедуп: HH по `vacancy_id` (hh_seen),
  TG по `content_hash` (нормализация текста → sha256). Квота HH считает только
  авто-отклики бота (`applied_by='bot'`), ручные — отдельно. Воронка `funnel()`.
- `text_gen.py` — генерация сопроводительных/аутрича + двухгейтовый фильтр
  релевантности. **P0 3 (08–09.11):** правило «одно утверждение = одно место работы»; `letter_flags.py` (чистый детектор
  нейро-флагов: тире, markdown, «не X, а Y», клише, зеркало вакансии ≥5 слов, привязка к компании, шаблонные зачин/финал,
  мотивация) → `_draft` делает одну перепись, остаток → «нейро: …» в ⚠️ confirm HH/TG (не блокирует). Онбординг (`onboard.py`)
  извлекает `metrics`/`experience` из CV (факт с числом не из CV выкидывается + WARN; фриланс → «Фриланс»). `code_phrase.py` —
  кодовые фразы работодателя («напишите в сопроводительном: «…»»): автовставка только в кавычках, «🔑» в confirm, небезопасная/без
  кавычек → ⚠️, автопилот TG → needs_manual. `letter_pairs.py` — пары «черновик бота → итог юзера» (`bot_draft`/`letter_variant`)
  → «✍️ Письма по вариантам» в `/metrics`. Голос: `letters.variant_mode` split 50/50 base/voice (`VOICE_BLOCK`), вариант скрыт в
  confirm; флаг `sample_leak` (деталь образца голоса в письме) → перепись + ⚠️, автопилот TG не отправляет. Провайдеры: deepseek (основной) / gemini / anthropic / ollama (фолбэк).
- `notify.py` — `Notifier`: отправка владельцу + подтверждение кнопками (HITL-примитив).
- `context.py` — `AppContext`: общий объект для всех частей (db, notifier, textgen,
  scheduler, флаги `monitoring_active`/`hh_running`/`tg_flood_until`, колбэки
  tg_pause/resume/add_channel/backfill, do_stop/do_resume).
- `diagnostics.py` — `/status /stop /resume /new_channels /similar /ping /test /help`.
- `settings_menu.py` — `/settings /panel /menu /addrole /autodiscover` + все callback'и панели. С 07.11 разложено по
  платформам: 📱 TG▸ (очередь каналов · поиск каналов · настройки TG) · 💼 HH▸ (действия · настройки HH) ·
  ⚙️ Настройки = общее (профили · 👔 Роли · 🖥 Формат — единый тумблер HH `schedule` + TG `require_remote` · 📄 CV ·
  📌 Отложенные · LLM). Кнопки и команды зовут один код (`diagnostics.show_*`, `part_onboard.start_onboard`).
- `metrics.py` — `/metrics /applied /responded /iter`, `APP_VERSION` (тег итерации), снапшоты. С 07.11 `/metrics`
  открывается **собесами**; воронка показано → откликнулся (бот/руками/TG) → ответили → собес → оффер; `viewed`
  («просмотрено») и отказы — отдельные ветки (не в response rate); корзина «без реакции» вычисляемая
  (`db.no_reaction`, порог `metrics.no_reaction_days`=3; deferred = реакция).
- **Голос пользователя в старом модуле писем (#190, #192–#195, 16–17.11):** голос — один на человека (`core/person_voice.py`, kv `person_voice`: манера + статистика + образцы + правила голоса; перенос из профилей при старте `manner_flow.migrate_voice`, разные манеры → выбор кнопкой). Манера — шаг `part_onboard/manner_flow.py` (6 вопросов + 3 образца; экран параметров кнопками `core/manner_edit.py`, #194). Правила голоса — `core/voice_rules.py` + `TextGen.extract_voice_rules` + экран `part_onboard/voice_rules_flow.py` (подтверждение по правилам, «🧬 Правила голоса»). Обучение на правках — `core/voice_learning.py` + `part_onboard/voice_learning_flow.py` (после отправки 2-го правленого письма, пары по `letter_profile`, `TextGen.learn_voice_from_edits`). В промпт — `text_gen.voice_block`: манера + подтверждённые правила + `VOICE_RULES_GUARD`, без манеры — `neutral_block`; метки `manner`/`neutral`. Тон (шаг «стиль писем») удалён в #195. З/п в письмах — флаг профиля `letter_include_salary` (по умолчанию нет, #192; кнопка на экране манеры); при выкл з/п нет и в сомнениях рекрутёра TG (#253, `drop_salary_doubts`, `letters.salary_markers`).
- **Письма, 17.11 (#252–#256):** правила голоса не трогают измерения параметров манеры (`voice_rules.touches_manner_dimension`, маркеры `letters.voice_rules_dimension_markers`; экран манеры показывает правила + кнопку «🧬 Правила голоса»; вопрос «)» — только при «)» в образцах). После генерации письма — проверка фактов вторым вызовом LLM (`core/letter_factcheck`, `LETTER_FACT_CHECK_PROMPT`: выдумки и искажения против профиля, «Ищет роли» ≠ опыт; при находках одна перегенерация; сбой ≠ вердикт; ключи `letters.fact_check*`). Строки формата/локации — перед финалом и без повтора в теле (`core/letter_order`, `letters.format_markers`); правило «сначала сильная сторона» (`STRONG_START_RULE`). Режим «рассказ» (по умолчанию) / «цифры» — `person_voice.numbers_mode`, кнопка «📊 Цифры в письмах»; в «рассказе» нет цифр из CV (плейсхолдеры `{pick_rule}`/`{facts_rule}`/`{metrics_rule}`, страховка `core/letter_numbers`).
- **Письмо-конструктор (#262, 18.11, в бою):** сопровод HH (`TextGen.cover_letter_draft`) и аутрич TG (`outreach_draft`) собирает код: `core/letter_cv.py` (тексты CV и вложение по языку письма), `core/letter_gen.py` (выбор строк CV под вакансию, перефраз одного факта в абзац, судья смысла по абзацу: новый факт / завышение / подмена; сбой ≠ «чисто»; название вакансии TG в именительном), `core/letter_build.py` (сила совпадения, урезание перечней, проверки абзаца кодом: цифры, компании, тире/двоеточия/пафос, повтор оборотов/темы, «Ещё», «сам/лично» только из CV; сборка: официальное приветствие · представление (имя, специальность, годы — если вакансия требует, название вакансии) · 1–3 доказательства по длине манеры (`letters.builder.length_caps`) в случайном порядке · кодовые строки формата/локации (`location_phrase_ru/en` профиля) и «Резюме во вложении» · завершение из набора). 0 доказательств → «мало фактов» (HH — предупреждение в карточке, TG автопилот — needs_manual, тень — block). После отправки `part_onboard/phrase_offer_flow` + `core/letter_phrases.py`: правка приветствия/завершения/формулировки представления → «Запомнить эту формулировку?» (набор в `person_voice.phrases`; без имён и компаний; правка факта → подсказка «правится в профиле»). Метка варианта `builder`. Удалены «Цифры в письмах», з/п в письмах, проверка фактов #254 (`letter_factcheck`/`letter_order`/`letter_numbers`/`letter_salary`). Конфиг `letters.builder.*`.
- **Письмо: правки 21–23.11 (в бою):** число строк CV — по оценке модуля писем (совпадение строк CV с обязанностями), общий мэтч в цепочку писем не передаётся (#292, «67б»); просьба об опыте отвечена только принятым абзацем из CV, флаг `covered` нейросети не глушит предупреждение (E1/B111); имя — по русскому ФИО, неоднозначное → без имени (#287, PR #290; поле «имя для писем» — #291); стаж по специальности — роль периода структурно, пояснения «moved into…» не роль (#296/B114). Новая схема (письмо целиком по образцам голоса, проверки кодом) — прототип `scripts/proto_letters_74a.py`, задача #298.
- **Ответ на просьбу вакансии (#277, 20.11, в бою):** просьба «расскажите/укажите/приведите…» ищется по всему тексту вакансии; ответ — первым абзацем из строк CV; нечем ответить → предупреждение в карточке (`text_gen.unanswered_warnings`), автопилот TG письмо не шлёт; просьба про формат/город, на которую отвечают кодовые строки, — не считается неотвеченной. Строки CV с числами берутся без чисел; свой зачин «Меня зовут…» не помечается `template_open`.
- **Новый модуль писем (#185, 16.11, за флагом `letters.engine: legacy|v2`, по умолчанию legacy):** `letter_factmap.py` (LLM-1: карта фактов — вопросы вакансии, кодовые фразы, 2–3 ключевых термина, 1–2 факта профиля, адресат только по самоназванию), `letter_manner.py` (манера письма: ответы 6 вопросов + статистика образцов, отсев ИИ-образцов, род), `letter_pieces.py` / `letter_assemble.py` (письмо из кусков с автором code|llm: приветствие по времени, завершение по площадке, контакт, формат по запросу), `letter_checks.py` (проверки: числа не из профиля, стаж по периодам, длина, запрещённые фразы, пробелы, род, язык, штампы); шаг `part_onboard/manner_flow.py`. Движок и подключение — S4 (в работе). План — `docs/letters-v2-plan.md`; доки — `docs/modules/letters_*.md`.
- `letter_guard.py` — `LetterGuard`: защита письма от чужих чисел/ссылок/контактов (инъекция из вакансии).
- `contacts.py` — единый источник контакт-паттернов (email / TG @handle / t.me-ссылка): `EMAIL_RE`/`TG_RE`
  (для `letter_guard`) и `CONTACT_RE` (для `text_gen.strip_foreign_contacts`) из общих фрагментов — чтобы
  стриппер и гард не расходились в определении «что такое контакт» (F3).
- `catalogs.py` — расширяемый справочник ролей/стран HH (defaults + `data/catalogs.json`).
- `balance.py` — `/balance` + авто-алерт низкого остатка DeepSeek (`GET /user/balance`, Bearer;
  порог `models.deepseek_low_balance_usd`; ключ не логируется; transient-ошибка ≠ ложный алерт).
- `hh_delivery.py` — чистая логика дедупа доставки HH↔TG (B56): извлечение HH-ID по границе слова,
  `delivery_decision`, общий `delivery_lock` для HH и TG путей (атомарность показа/пометки).
- **09.11 вечер (скоринг/письма/наблюдаемость):** `vacancy_grade.py` (грейд вакансии lead/ic → рамка письма
  `LEAD/IC_FRAMING_RULE`; HH-подпись без Email) · `relocation.py` (офис/гибрид за рубежом без релокации → штраф
  `general.relocation_penalty`=15, плашка ⚠️, гейт TG-автопилота, вопрос о релокации в письме) · `agency.py` (роль ВНУТРИ
  кадрового агентства → потолок `Profile.agency_cap`=75 до штрафа релокации, плашка 🏢) · `vacancy_key.py` (ключ
  компания+название для кросс-дедупа Habr↔HH) · `daily_summary.py` (📊 сводка 09:30 за вчера + `/summary`). Подробно —
  `docs/modules/{text_gen,scoring,metrics,config}.md`. Чек-лист живых проверок — `docs/LIVE_CHECKS.md`.

- 🧪 **11.11 скоринг v2 в тени** — `core/scoring_v2.py` (итог по весам 0..1 с нормировкой, пресет `hr`, правило роли max(название, задачи×0.8)),
  `TextGen.extract_match_facts` (отдельный LLM-вызов фактов), `core/scoring_v2_shadow(_io).py` (v2 для профиля-победителя по v1 в TG/HH/Хабре,
  строка «🧪 v2» + кнопка `v2b:` с разбивкой; на доставку/порог/автопилот не влияет). Блок `scoring:` в профиле. Детали — `docs/modules/scoring.md`, `text_gen.md`.
  20.11: решено перейти на v2 и удалить v1 (отчёт `docs/match-v1-v2-compare-20nov.md`); слайс 1 (#280) — потолок «мало деталей» только без роли и компании (`has_role_or_company`), факты в запись v2; слайс 2 — #281.

### part_tg_monitor/
- 🔎 **10.11 `post_search.py` + `post_search_io.py`** — автопоиск каналов по постам (`SearchPostsRequest(query=)`, 10/день основным акком, Stars
  не тратятся: остаток квоты до/после каждой страницы + paid-guard), строгий фильтр «все слова фразы + `filtering.generic_vacancy`», превью
  `channel_preview` (t.me/s/), карточка кандидатов ➕/✖️ → **с 11.11 авто-добавление в pull** + уведомление с кнопкой «убрать» (`psd:rm`), `/post_search`. Принцип (B85): решения о КАНАЛАХ (пруннинг, скрининг discovery,
  кандидаты) — по общему признаку HR-вакансии / LLM с `NEUTRAL_HR_PROFILE`, НЕ по личным фильтрам. Хэштег-discovery выключен 10.11.
- `__init__.py` — Telethon-листенер: `_process_message` (фильтр → бот),
  `_backfill` (догон истории, маркер `backfill_done`), `resume_backfill`,
  `_health_check` → `_health_tick` (пинг get_me раз в 3 мин, авто-reconnect под таймаутом, алерт владельцу при сбоях подряд, #300),
  `_pulse_tick` (сторож пульса `tg_pulse`), `add_channel`/`remove_channel`.
  При старте: догон окна простоя (от маркера `tg_last_seen`, потолок `tg_monitor.backfill_max_hours`); запускает `discovery_loop`.
- `discovery.py` (v2 — ценность-за-хит + тиры) — `harvest_similar`/`harvest_similar_from`
  (getChannelRecommendations: похожие по пулу и триггерно от нового канала),
  `screen_candidates`/`screen_channel` (keyword+LLM по выборке `screen_posts`),
  единый бюджет не более 20 candidate-резолвов за локальные сутки для фонового
  и ручного скрининга (`/new_channels`); **08.11:** кандидаты из рекомендаций хранят `channel_id`+`access_hash`
  и скринятся через `InputPeerChannel` БЕЗ резолва и вне бюджета (`screen_hashed_per_tick`),
  `add_auto_tier` (авто-добавление тира `auto` по одному + пауза + FloodWait-бэкофф),
  `prune_stale_channels`, `discovery_loop`. Все резолвы под `DISCOVERY_LOCK` (не параллелятся).
  **16.11 (#178/B96):** `is_permanent_resolve_error` — несуществующий юзернейм (`ValueError` Telethon) → `invalid` сразу;
  сетевые сбои резолва не вердикт (бэкофф, кандидат не трогается); прочие transient — счётчик ПОДРЯД в `action_log`
  (`db.record_resolve_failure`/`reset_resolve_failures`), порог `discovery.resolve_fail_limit` (3) → `invalid`; кандидат со
  сбоем уходит в конец очереди и не блокирует батч; индекс `ix_action_log_module_action_target`.
- **08.11 (день):** хэштег-discovery по НАПРАВЛЕНИЯМ профилей (`Profile.direction`, `core.direction.profile_direction/
  active_directions`, такт выбирает направление `pick_direction` по `hashtag.direction_weights` hr 0.6/product 0.4; теги
  target_direction = legacy `tags`, остальные — `direction_tags`; direction → `channel_catalog`/`action_log.detail`; `/status`
  по направлениям); квота хэштега проверяется постранично (`attribute_quota`), guard → кнопка «Это был я». Фон: чужой
  `CancelledError` (обрыв Telethon) = ретрай+алерт, не stop; APScheduler `misfire_grace_time=60`+`coalesce`. TG-карточка с
  ссылкой hh.ru → «🟦 Откликнуться через HH» (`part_hh.runner.apply_from_tg` + `part_hh/link_check`). HH: маркеры няни/капчи
  по data-qa, `is_blocked` трёхзначный (`HHCheckUnknown`). Аудит 08.11 — `docs/audit/2026-11-08.md`, хвосты — ROADMAP «Аудит 08.11».
- **08.11 вечер–09.11 (A1, B75):** `retry.py` (чистое `retry_decision` → wait/due/cap/expire) + job `tg_retry` (раз в
  `tg_monitor.retry_interval_minutes`=20, ≤10 строк/тик, бэкофф 20·2^(n-1) мин, кап `retry_max_attempts`=5 → `failed` + один
  сводный алерт; старше `retry_max_age_hours`=48 → `failed` без доставки). Транзиентный сбой LLM/сети и недоставленная карточка
  (`status='new'`) больше не теряются; повторная карточка — «🔁 Доставлено повторно». Колонки `tg_vacancies.retry_count/
  retry_last_at/published_at`. На повторе — текст/apply_url/sender из БД, без нового резолва (анти-флуд).
- `channel_onboard.py` (чистое) + `channel_onboard_io.py` (Telethon) — **очередь онбординга каналов (шаг 4, 07.11)**.
  Источник — `channel_catalog` (tier shortlist/keep, `spam_share < 0.5`, минус мониторимые/removed). Топ-30 →
  **push** (join + mute навсегда + archive в одной операции), хвост → **pull** (чтение без подписки по кэшу
  peer_id+access_hash, опрос раз в 30 мин, `min_id`-курсор). **09.11 (P0 1c п.3):** топ-30 заменён на отбор по НАПРАВЛЕНИЯМ
  (с 14.11, #153 — `starter_set` по МЕТКАМ каталога: vacancies + живые + channel/chat, tier не фильтр): `onboard.starter_targeted`=10
  целевых (`purpose_direction` = направление профиля) на каждое направление + `starter_general`=20 общих (`mixed`; нехватка целевых
  уходит сюда; общий канал с образцами постов берётся, только если слово профиля есть в названии или хоть в одном посте —
  без образцов берётся по качеству); все стартовые — push, повторный `/channels` даёт следующую партию; порядок — слова профиля в названии/постах, домены, tier, quality. Темп: фон `tg_onboard` — 1 канал/тик (~40 мин ± jitter),
  кап 30 попыток/день, FloodWait → бэкофф, лимит подписок (`ChannelsTooMuchError`) → пауза push + алерт. Канал,
  бывший в диалогах до попытки (`was_member`), не трогается. **Ручная отписка владельцем** определяется на старте и
  раз в 6 ч (канал снимается, только если его нет в двух разных снапшотах диалогов подряд). Команды `/channels`,
  `/channels_status`, `/cleanup`, `/unlisten @канал`. Таблица `channel_onboard`, конфиг `cfg.onboard` (§5).
- `smoke.py` (чистое) + `smoke_io.py` (09.11) — 🧪 `/smoke`: 6 синтетических вакансий через реальный пайплайн
  (`tg_vacancies.is_test`, исключены из метрик/дедупа/автопилота; «Написать» → только Saved Messages).
- `catalog_collector.py` (чистое, 09.11) + `scripts/catalog_collector.py` (CLI, ТОЛЬКО 2-й акк) — сборщик широкого каталога
  по хэштегам → `channel_catalog` (`source=tg_hashtag2`); разметку `catalog_label_directions` гонять ТОЛЬКО с `--llm`.
- `hashtag_discovery.py` (чистое) + `hashtag_discovery_io.py` (Telethon) — **хэштег-discovery (07.11)**: фон `tg_hashtag`
  (такт сразу при старте + раз в ~2 ч, один тег по кругу, `pages_per_run`, суточный кап вызовов), только
  `SearchPostsRequest(hashtag=)` (никогда `query=`/Stars); гейт: views>20 · не бродкаст · job_signal · **direction-гейт**
  (`target_direction='hr'`, хэштеги вырезаются до маркеров `core.direction`); новые каналы → `channel_catalog`
  (`source=tg_hashtag`) + pull-очередь с access_hash. Падение `remains` → `hashtag_paid_guard` + алерт. Итог такта —
  `kv.hashtag_last_run` → блок в `/status`. Конфиг `cfg.hashtag`.
- Способ отклика TG (`filtering.classify_apply`): telegram (только при @username) → hh → linkedin → email → site →
  **phone** (только показ «📞», без кнопки и авто-ЛС, 07.11) → none.
  Хвостовой @username без призыва = промо канала (B80); призыв ищется до 3 строк вверх через строки без слов, словарь + interested/message и 📩 ✉;
  почта рядом с контактом в хвосте — личный контакт, ссылка на пост t.me/канал/N и рекламная строка (реклама/ads/admin) — нет; при промо-подписи hh → linkedin → почта → сайт (#294/B113, 23.11).
- Пост-подборка (`digest_split.split_digest`, #278, 23.11): делится на вакансии-части (`tg_vacancies.part_no`), шапка — только в оценку нейросетью, отсечки по тексту части; повтор доставки признанной части не перепроверяет ключи (стоп-слова и `role_exclude` — проверяет).
- `channel_value.py` (чистый модуль, тестируемый) — `value_score` (релевантность + домен-фит
  крипто/iGaming/web3 + размер → 0..100) и `classify_tier` (→ `auto`/`review`/`skip`).
  Оценивает канал под ОДИН профиль (HR этого оператора) — см. контраст с `core/catalog.py`.

- `catalog.py` (чистый модуль, тестируемый) — **каталог каналов по ВСЕМ направлениям**.
  `looks_like_job_post` — ЖАНРОВЫЙ детектор «это вакансия» (нужно 2+ разных маркера: заголовочные
  «вакансия/hiring» + структурные маркеры тела «обязанности/requirements», которые ловят вакансию
  даже без слова «вакансия»; анти-жанр «ищу работу»/«рекомендую специалиста» отсекается). **09.11 — СТРУКТУРНЫЙ:**
  `job_post_features` (поля-метки, слова найма в заголовке, зарплата, контакт для отклика, emoji-карточка; формы «вакансия/-и/-ю» =
  один маркер); вето заголовков статей/вопросов/анонсов и постов соискателей; `anti_genre` — adult-набор (OnlyFans/вебкам/«модели»
  + скаут/чаттер), OTC/P2P-обмен крипты, «чат-оператор» → не вакансия. Итог на пулах: job-постов 5937→7746; HR-блоги ушли из hr.
  `channel_quality` → 0..100: жанровость (75% объём + 25% чистота — «ценность-за-хит, а не плотность»),
  размер (подписчики, фолбэк на views), активность; штраф чату ×0.6; гейт «нет job-постов → 0».
  `confidence` гасит оценку канала, пришедшего 1-2 постами. `catalog_tier` → shortlist/keep/drop
  («keep» НАМЕРЕННО: канал другого направления хранится, а не выбрасывается).
  **Зачем отдельно от `channel_value.py`:** тот судит под один профиль и потому выбрасывал job-каналы
  других направлений (замер 05.11: 212 таких). Каталог — продуктовый актив, из него при онборде
  берётся выборка под профиль юзера.
  **Бродкаст-спам-сигнал (05.11):** `normalize_post`/`broadcast_texts(min_channels=3)`/
  `channel_spam_share` — пост дословно в ≥3 каналах = рассылка; канал, где таких ≥50% job-постов —
  спам-релей, `catalog_tier` капает его из shortlist в keep (колонка `spam_share`). Нашли: TGStat-пулы
  `рекрутер`/`TA` ~93% MLM/скам-бродкаст (один пост в 87 каналах).
- `direction.py` (чистый, тестируемый) — метка НАПРАВЛЕНИЯ канала (role-family его вакансий) + **ДОМЕН** (индустрия):
  направления hr/engineering/data/product/design/marketing/sales/finance/support_ops + (09.11) legal/content/customer_success/
  security/ops/education, `mixed` (несколько без лидера) ≠ `other` (нет маркеров); метка только при доле job-постов ≥
  `onboard.direction_min_job_share`=0.3. Маркеры hr = РОЛИ (не голое «hr»/«кадров»), контактные строки («Связаться с HR: @…»)
  вырезаются `strip_contacts`. Домены (`classify_domain`, колонка `domain`): crypto/fintech/banking/hft/web3/igaming + edtech/healthtech/
  traveltech/proptech/foodtech/hrtech/legaltech/adtech/ecommerce/gamedev/ai_ml/b2b_saas/marketplace/logistics/telecom/
  cybersecurity/govtech/media/none — по отрасли компании, не по навыку; TGStat category — запасной сигнал. `map_target_domains`/
  `profile_target_domains` — `target_domains` профиля → коды. Колонка `direction_hits` — deprecated 14.11 (#153): не пишется и не читается. Используется `scripts/catalog_label_directions.py`
  (keyword + LLM-уточнение shortlist через DeepSeek с кэшем — ответ JSON {direction, domain}; пропуск спам-релеев и каналов без job-постов).
- Наполняется скриптом `scripts/catalog_build.py` из `data/tgstat_pool/*.jsonl` и `discovered_channels`
  (0 запросов к TGStat, 0 LLM). Каналы без текстов заносятся БЕЗ тира — в очередь на дочитывание.
  `scripts/fetch_channel_preview.py` дочитывает такие (discovery) каналы через `t.me/s/` превью
  (бесплатно, без резолва/FloodWait) в пул-формат, после чего `catalog_build` пересчитывает их штатно.
  **Разметка ВСЕХ каналов (11.11):** `fetch_channel_preview.py --unlabeled --out data/tgstat_pool/<новый>.jsonl` (каналы без направления
  и без текстов в пулах) → `catalog_label_directions.py --all-tiers [--llm-all --yes]`. Label читает пулы сам (маска
  `data/tgstat_pool/*.jsonl`), `catalog_build` для разметки НЕ нужен — он пересчитал бы tier/posts_seen у дочитанных каналов.
  `--all-tiers` tier/status не меняет. Подробнее — `docs/modules/direction.md`, `docs/modules/catalog.md`.
- `scripts/probe_hr_chats.py` — read-only разведка публичных HR-чатов со вторым аккаунтом: поиск и анализ истории без вступления. `read` (≤3 чата, только `get_entity`+`get_messages`, троттлинг, FloodWait = стоп) дополнительно сохраняет сырые сообщения в `data/hr_chats_probe/messages_<чат>_<ts>.jsonl` (`message_record`: id/date/text/sender_id/sender_username из кэша сообщения/hidden_urls). Офлайн `filter <jsonl…> [--no-llm] [--llm-cap 150]` — без Telegram и без БД бота (`build_textgen(db=None)`): прогон через боевой `part_tg_monitor._classify` в два этапа (keyword+стоп+`require_remote` → LLM только для прошедших; `classify_records`, кап — `CountingTextGen`), сбой/недоступность/кап LLM = `not_evaluated`, не отказ (класс B); достижимость контакта — `contact_details` по правилу `routing.target_username` (@ из текста приоритетнее автора); итог по чатам — `summarize_filtered` → `data/hr_chats_probe/filter_<ts>.json`.
- `scripts/rescore_tg_legacy.py` (11.11) — переоценка TG-вакансий без `match_scores` (старая одно-профильная оценка) текущей цепочкой `_deliver_row` (score_profiles + агентство/релокация/low_info). По умолчанию dry-run («было → стало», 0 записей); `--apply` пишет ТОЛЬКО `match_score/match_reason/match_scores` (без класса `DB`/миграций и без LLM-кэша), статус не меняет, перед записью перечитывает строку (бот пишет параллельно). Прогон 11.11 — только dry-run.
- `scripts/dreamoffer_seed.py` (11.11) — затравка IT-каталога по ссылкам «к источнику» ре-агрегатора Dream Offer (`@jobs_in_it_remoute`). `read [--limit 500, макс 2000]` — 2-й акк (`--session data/second.session`, бот-сессия отвергается), публичный канал без вступления: один `get_entity` агрегатора + `iter_messages`, троттлинг `throttle_calls` 20–40 с, FloodWait = стоп с сохранением собранного → `data/dreamoffer_seed/posts_<канал>_<ts>.jsonl` + `summary_*.json`; ссылки из текста/entity/inline-кнопок (`message_urls`, `post_record`). Найденные каналы НЕ резолвятся. `extract <jsonl…>` — офлайн: `parse_channel` (только `t.me|telegram.me/<username>/<post_id>`, `s/` снимается; исключены агрегатор, `joinchat`/`+invite`/`c/`, служебные пути, `*bot`, невалидные имена), `post_category` (первый хэштег поста), `aggregate` (хиты/примеры/категории; `in_catalog` по `channel_catalog` read-only через `catalog_names`, БД недоступна → `None`, не «новый» — класс B) → `report_<ts>.json` + топ-30 в stdout; кривые строки JSONL пропускаются с WARN. `insert <report> --min-hits N [--yes]` — без `--yes` dry-run; с `--yes` новые каналы (повторная сверка с каталогом) через `open_catalog` + `DB.insert_hashtag_catalog_channel(source='dreamoffer', category=…)`, ретрай `database is locked` (`insert_candidate`). Дальше штатно: `fetch_channel_preview.py --source dreamoffer` → `catalog_build` → label.
- `scripts/tg_hashtag.py` (07.11) — разведка нативного поиска постов TG по хэштегу (`channels.searchPosts`,
  путь `hashtag=` бесплатный; `quota`/`search`/`analyze`, спам-фильтр `views>20` И не бродкаст). `--session PATH` —
  отдельный аккаунт (2-й акк юзера `data/second.session`, гард от `jobbot.session`), `login` — вход по QR (+2FA).
  Встроено в бот 07.11 как фон `tg_hashtag` (см. `part_tg_monitor` ниже).
- `scripts/check_docs_drift.py` — проверка публичных символов в модульной документации и, опционально, модулей на локальной копии карты.

### part_hh/
- `__init__.py` — `/hh_test /hh /screen /nanny`, кнопки `✍️ Откликнуться`/`👎 Не интересно`,
  фоновые циклы `_screen_loop` + `nanny_loop`.
- `parser.py` — `collect_vacancies` листает выдачу (`page=0,1,…`) до страницы из уже виденных / пустой / потолка `hh.max_pages_per_pass` (пауза `hh.page_delay_seconds`; `page_stop_reason`); недоразобранное сверх `screen_batch` — в `AppContext.hh_pending` (память процесса, кап 500, сброс при смене поиска; #279, 20.11).
- `runner.py` — `run_hh_cycle` (скрининг/реальный прогон), `apply_single`, `_HH_LOCK`
  (сериализует весь HH-браузер), `_format_card`, двухстадийное подтверждение с LetterGuard.
  Незавершённые `found/failed` переобрабатываются после рестарта; `matched/drafted`
  снова показываются с подтверждением. `submitting` после прерывания переводится в
  `needs_manual`, без слепого повтора. Внешняя HH-навигация использует канонический URL вакансии.
  **16.11 (#170/B95, PR #171):** модалка «вакансия в другой стране» — `apply.has_foreign_modal` + состояние `foreign_modal`
  (только при видимой кнопке); клик «Все равно откликнуться» только после «да» владельца (`runner._ask_foreign_apply`,
  `notifier.choose`, 300 с); отказ/молчание → `foreign_declined` → `needs_manual`. Региональные поддомены (spb.hh.ru) —
  та же вакансия (`_same_vacancy`, B93).
- `nanny.py` — `run_nanny`: читает `hh.ru/applicant/negotiations`, извлекает карточки ОТКЛИКА
  (`_is_application` — отличает их от рекомендованных вакансий на той же странице), классифицирует
  статусы (приглашение/отказ/просмотрено) → метрики, одним сгруппированным сообщением с пометкой
  происхождения (🤖 отклик бота / ручной). С 07.11 листает все страницы (`hh.nanny_max_pages`=6, пауза 2–4 с),
  «просмотрено» пишется как `viewed` (не `reply`), незнакомые бейджи — WARN в лог.
- **«📌 Отложить» на первой карточке (07.11):** фоновая карточка `hhdefer:` → `db.hh_defer_if_matched` (строго из
  `matched`); ручной `/hh` DECIDE = `triage` (Да/Отложить/Пропустить), Skip через гард `hh_update_pre_send`.
- `browser.py`, `parser.py`, `login.py`, `selectors.yaml` — браузер, парсинг, вход, селекторы.
  `parser.CAPTCHA_SELECTORS` (09.11, B76) — + виджет Яндекс SmartCaptcha (iframe/контейнер, «я не робот» — слабый маркер).
- `canary.py` (чистое) + `canary_io.py` (09.11) — 🐤 канарейка разметки: раз в сутки 10–20 ч + `/hh_canary`, read-only
  3 страницы, broken → пауза ТОЛЬКО отправки (`hhmarkup:resume` / `/hh_on`); капча/разлогин = inconclusive.

### part_tg_outreach/ (Часть 3 — первый круг готов), part_linkedin/ (гостевое чтение)
- 🤖 **10.11 автопилот** — `core/autopilot.autopilot_checks` (позитивный гейт: 10 явных плюсов, мэтч ≥80) + режим
  `general.autopilot.tg_outreach_mode` off|shadow|on (дефолт off); тень → `tg_autopilot_shadow` → `/shadow`; кап 4/д, тихие 22–09, `/autopilot_off`.
- **part_tg_outreach** — TG-аутрич: `routing.py` (чистая логика — таргет/гейт типа/кнопка),
  `__init__.py` (callback `tgout:`/`tgmail:`, таска отправки с confirm, анти-бан, `/outreach_on`).
  Кнопка «Откликнуться» на TG-карточке; ЛС рекрутёру по подтверждению владельца. HH/LinkedIn/site →
  URL «Открыть»; email → черновик. Полная передача HH-ссылки в HH-флоу и автопилот — в бэклоге.
  **CV-аттач (07.11):** в ЛС подпись-контакт не клеится (`outreach(with_signature=False)`), и к письму
  прикладывается CV профиля-победителя (`ResumeBinding.cv_path` → `_deliver` `send_file`; CV вне git в
  `data/cv/<key>/<оригинал>`). Детали — `docs/modules/part_tg_outreach.md`.
  **«📌 Отложить» (07.11):** `tgdefer:` на карточке мониторинга под `_send_lock` (`locks.py`).
  **Трекер откликов/ответов (07.11):** `replies.py` (чистое) + `replies_io.py` (Telethon ТОЛЬКО `iter_dialogs`/
  `iter_messages`, 0 резолвов): своё ЛС контакту вакансии → «откликнулся вручную» (`outreach_by`); ответ рекрутёра →
  `text_gen.classify_short` (собес/отказ/оффер/ответ). Раз в 3 ч + `/tg_replies`; тексты ЛС не логируются.
  Конфиг `tg_outreach.replies`.
- **part_linkedin** — гостевое чтение вакансий (12.11): source (заменяемый слой) → удалёнка/язык/гео по профилю → оценка v1+v2 → карточка «🟦 LinkedIn», `/linkedin`, раздел в /panel. Детали — `docs/modules/part_linkedin.md`.

### part_habr/ (Хабр Карьера, read-only, 09.11; ВКЛЮЧЁН в бою 09.11 16:37 через `data/overrides.yaml`)
- Фон раз в ~6 ч: открытый JSON `career.habr.com/api/frontend/vacancies` (remote) → фильтр divisions (PM/продукт/HR) → описание из
  JSON-LD страницы → мультипрофильный скоринг как HH → карточка «Открыть/Отложить/Не интересно» (отклик руками). Таблица
  `habr_vacancies`; дубль с HH только помечается. Подробно — `docs/modules/part_habr.md`. **16.11 (#186):** по умолчанию ВКЛ (`HabrCfg.enabled=True`), тумблер «🟪 Хабр» в /panel, автовключение после первой анкеты (`core/sources_autoenable`), без `habr.divisions` — подбор специализаций по ролям профилей (`part_habr/divisions.py`, справочник `config/habr_divisions.json`).

### part_ats/ (фиды удалёнки, #102 слайс 1, сведён 26.11; ВЫКЛ по умолчанию)
- Фон: открытый JSON Himalayas и Jobicy (условия разрешают чтение для себя и для продукта; Jobicy — не чаще раза в час, дневной
  лимит `ats.max_requests_per_day`) → фильтр названия и гео профилей (источники «только удалёнка» без среза формата) → оценка путём
  Хабра (`part_habr.runner._analyze` → `with_v2`) → карточка «Открыть/Отложить/Не интересно», блок в /deferred. Таблица
  `board_vacancies`. Тумблер «🌍 Фиды удалёнки» в /panel. ATS-доски компаний (Greenhouse/Lever/Ashby) и импорт списка
  `data/ats_boards.yaml` — слайс 2. Подробно — `docs/modules/part_ats.md`, план — `docs/plans/ats-102-plan.md`.
- **part_onboard** (Фаза 3b мультиюзера) — CV-онбординг в боте: `/onboard` → загрузка CV-файла → ядро
  `core/onboard.py` (экстракция профиля из CV через LLM + подсказки конфига) + `core/cv_read.py` (.docx/.pdf/.txt)
  → сводка + inline-ревью → запись `config/profile.local.yaml`/`config/config.local.yaml` (гард перезаписи). CLI-режим:
  `python -m core.onboard <cv>`.
  С 14–15.11 (#150): анкета в боте (`form_flow`/`form_state`, напоминания `remind_state`, блок «Включить тень»), шаг «стиль
  писем» (тон: примеры → тон → пробные письма — **удалён 17.11, #195**; остались манера и правила голоса), правило 4б (`core/style_gate.py`:
  без манеры ручной отклик предупреждает, автопилот не шлёт). **16.11 (#177):** после ПЕРВОЙ анкеты `part_onboard/sources_flow`
  сам включает фон HH (если есть роли), поиск каналов (если стартовые поставились) и LinkedIn (если гостевой поиск доступен —
  `part_linkedin.source.probe_guest_search`); правила — `core/sources_autoenable` (`plan_autoenable`, `set_source`,
  `should_enable_hh_on_role` — первая роль через `/addrole` или галочку включает фон HH); явный выбор в overrides не трогается. Дымовая проверка установки — `scripts/smoke_live_checks.py`; установка второго оператора — `setup/PARTNER_START.md`, что проверить после неё — `setup/PARTNER_TESTING.md`.

### Мультиюзер (per-operator локальный конфиг)
Движок **profile-driven**: что искать, задаётся полями профиля (`target_sphere`/`relevant_examples`/
`reject_examples`/`target_domains` + грейд анкеты `scoring.grade` — см. `core/text_gen.py`, промпты-шаблоны), а не хардкодом.
Каждый оператор держит СВОИ `config/profile.local.yaml`/`config/config.local.yaml`/`.env`/сессии локально (gitignore):
`load_app` берёт `config/config.local.yaml` (deep-merge поверх `config/config.yaml`, до `overrides.yaml`) и `config/profile.local.yaml`
(авторитетен — перекрывает `resumes`-биндинги). Онбординг второго оператора — `setup/SETUP.md`.

---

- `core/resolve_gate` (18.11, #7/#251) — единый гейт резолвов Telegram: любой `get_entity`/`ResolveUsername` по юзернейму/id в боте идёт только через `gate_of(ctx).session()`/`resolve_entity` — один замок на процесс, случайная пауза `tg_resolve.gap_seconds` (2–4 с), общий суточный бюджет `tg_resolve.daily_cap` (150) с резервом `interactive_reserve` (30) для ручного «Написать», таймаут вызова, FloodWait любого места ставит общий бэкофф; отказ гейта (`ResolveDeferred`) = отложить, не вердикт. Аутрич: автор поста без опубликованного контакта — только ручной режим с пометкой, автопилот/тень пропускают (#251 «1в»). Подробно — `docs/modules/resolve_gate.md`.

## 3. Поток данных (что за чем)

**TG-канал → бот.** Telethon ловит новый пост → keyword-гейт → (если прошёл) LLM-фильтр
релевантности → дедуп по content_hash + дедуп HH-ID (B56) → **% мэтча с CV** (`TextGen.match_score`,
«как у HH»; строка `🎯 Мэтч с CV: N%` на карточке; опц. порог `tg_monitor.min_match_score`, дефолт 0) →
карточка в бот владельцу. Параллельно discovery собирает похожие каналы (кап + интервал + FloodWait-
бэкофф) и сам добавляет годные.

**HH-скрининг → отклик.** Фоновый `_screen_loop` (в рабочие часы, не во время другого
HH-прогона) → `run_hh_cycle(screen_only)` под `_HH_LOCK` → для каждой вакансии
`analyze_vacancy` (грейд-aware скоринг) → мэтч ≥ `min_match_score` → карточка с кнопкой
`✍️ Откликнуться`. По кнопке → `apply_single`: генерация сопроводительного → LetterGuard →
подтверждение → нажатие «Откликнуться» и разбор результата HH: обязательное письмо в форме;
немедленная отправка с последующей отправкой сопроводительного в чате работодателя (штатное
добавление письма либо сообщение); либо анкета
работодателя с ручным заполнением и Telegram-алертом. `/hh_test` не нажимает «Откликнуться»,
поскольку в одной из веток это уже отправляет заявку. Кнопка `👎 Не интересно` → метрика `declined`.

**Досылка сопровода (B50).** Кнопку «Чат» выбираем в верхнем блоке текущей вакансии:
HH также дублирует её ниже. Работа с перепиской идёт внутри видимого iframe
`https://chatik.hh.ru/chat/<id>`, после сверки `chatik-header-vacancy-link` с ID и origin
исходной вакансии. Штатная кнопка «Добавить сопроводительное» имеет приоритет даже при
отключённой переписке. Она может включать режим «Сопроводительное письмо» внутри
`chatik-message-input`, используя `textarea[data-qa='text-input']`. Обычное сообщение
допускается только при отсутствии кнопки добавления и разрешённой переписке; после
попытки включить режим письма перехода на обычное сообщение нет. Неизвестный результат
submit не повторяем; факт уже отправленного отклика сохраняется.

Готовность чата/iframe/режима письма ожидается отдельно до 30 секунд (B54): при таймауте
в логе видны числа доверенных, видимых и перезагружающихся iframe. Навигирующий iframe
можно перепроверять до ввода; после потенциальной отправки автоматического повтора нет.

Проверки: стандартный `python -m pytest -q` — 370 тестов без браузера. Дополнительно
`python -m pytest tests/browser_hh_cover.py -q` — 9 сценариев в установленном Chrome
headless с временным профилем и перехватом всех URL локальными HTML-фикстурами;
реальный аккаунт и работодатели в этих тестах не используются. CI запускает этот
файл отдельным шагом на Chromium (`JOBBOT_BROWSER_CHANNEL=chromium`). Submit после
заполнения письма ожидается до ограниченного таймаута. Ошибки этих операций логируются
по этапу и типу, без сырого текста исключения Playwright, который может включать письмо.

**HH-няня → метрики.** Раз в `nanny_every_hours` открывает страницу откликов, тащит статусы,
пишет исходы в метрики, шлёт одно сгруппированное сообщение.

---

## 4. Команды и панель бота

10.11: `/post_search` (ручной автопоиск каналов), `/shadow` (тень автопилота: точность по порогам), `/autopilot_on` / `/autopilot_off`.

`/health` (также `/panel` → «🩺 Диагностика») выдаёт отчёт по месту:
соединение Telethon и пауза мониторинга; Discovery, HH-скрининг, няня — существование
задачи, фаза, возраст последнего прогресса, следующий шаг и рестарты; TG-догон;
планировщик APScheduler с последними событиями и ближайшими запусками; суточные
агрегаты Discovery и бюджет резолвов. `running` означает живой task, не гарантию
продвижения: для оценки зависания показываются фаза и время.

Ограничения проверяются по сохранённому FloodWait-дедлайну и ограниченному чтению
локальных логов с ротациями. Извлекаются только время, тип ошибки и username, если он
указан; сырые сообщения/исключения в отчёт не включаются. Сетевых проб, резолвов и
сообщений внешним аккаунтам нет. `ChannelPrivate` и защита пересылки показываются как
ошибки операции/канала, не как доказанный бан аккаунта. Недоступный журнал помечается
как неполная проверка. Неизвестные серверные рестрикты без наблюдавшейся ошибки эта
команда обнаружить не может. FloodWait сохраняется в SQLite и переживает рестарт.

Дайджест `me/self` выбирается локально через `InputPeerSelf`: сохраняет адресата
«Избранного» при рестарте во время FloodWait и не требует username-резолва (B55).

Проверки диагностики входят в основной pytest (всего 832 теста на 07.11); браузерные HH-регрессии
запускаются отдельно, как описано выше.

Единая точка входа — кнопка **Menu** в Telegram → `/panel` (всё остальное кнопками).
`/panel` разбит по платформам: **📱 Telegram ▸ / 💼 HH ▸ / 🔗 LinkedIn ▸**; внутри каждой —
мониторинг/поиск/настройки своей платформы. Раздел «Каналы» (Discovery-статус: пул/кандидаты/
добавлено/на ревью + тумблер авто-поиска + очередь ревью) — внутри Telegram. Нативное меню команд
свёрнуто до одной `/panel`; остальные команды рабочие, видны в «❓ Команды».

| Команда | Что делает |
|---|---|
| `/panel`, `/menu`, `/settings` | панель управления / меню настроек (кнопки) |
| `/status` | состояние: мониторинг, HH, каналы, флаги |
| `/stop`, `/resume` | остановить/возобновить все процессы (стоп гасит и HH-прогон) |
| `/ping`, `/test` | проверка живости / тестовый прогон фильтра |
| `/new_channels`, `/similar` | discovery: ручной скрининг кандидатов (кап 25/прогон) / похожие каналы |
| `/review` | дайджест кандидатов тира `review` — добавить в пул кнопкой |
| `/channels` | превью кандидатов из каталога + кнопка «Подключать эти каналы по одному» (в очередь — только по кнопке) |
| `/channels_status` | прогресс очереди: «Подключено N из M (push/pull) · ждут подключения K …» |
| `/cleanup` | отписка/стоп чтения: блок «каналы очереди» + блок «ранее добавленные» (`extra_channels.txt`) |
| `/unlisten @канал` | снять один канал с прослушки (с подтверждением); свои каналы владельца не отписываются |
| `/deferred` (`/отложенные`) | единый список отложенных вакансий 🌐 HH + ✈️ TG |
| `/addrole <...>` | расширить пул ролей HH (поиск по справочнику); `/addarea` убран (area производна от формата) |
| `/autodiscover` | тумблер фонового авторасширения каналов |
| `/hh_test`, `/hh` | HH: dry-run / реальный прогон откликов |
| `/screen` | тумблер фонового скрининга HH |
| `/nanny` | HH-няня вручную (прочитать статусы откликов) |
| `/balance` | остаток DeepSeek (+ авто-алерт раз/сутки при низком остатке) |
| `/metrics` | 🎯 собесы + воронка TG+HH (сегодня/7д/всего), response-rate, «без реакции», вехи версий |
| `/tg_replies` | проверить TG-переписку с рекрутёрами сейчас (ручные отклики + исходы ответов) |
| `/applied <id>` | отметить ручной отклик в воронку |
| `/responded <id> [reply\|interview\|offer\|reject\|viewed]` | записать исход (`viewed` = просмотрено); Хабр/LinkedIn — `habr:<id>` / `li:<id>` (PR #189, #145) |
| `/iter <label>` | поставить веху версии |

---

## 5. Конфиг: ручки, которые реально крутим

10.11: `post_search.*` (enabled, queries, daily_queries=10, max_age_days=60…), `general.autopilot.tg_outreach_mode` (off|shadow|on),
`autopilot_min_match`=80, `hashtag.enabled` (в `data/overrides.yaml` = false с 10.11).

Правим `config/config.yaml` напрямую **или** через меню бота (пишется в `data/overrides.yaml`,
мёржится поверх). Значения ниже — текущие дефолты (`core/config.py`).

**hh:**
- `min_match_score: 25` (дефолт; в бою **40** через оверрайд) — глобальный порог мэтча; ниже — пропускать.
  Шаг 8: может переопределяться ПЕР-ПРОФИЛЬ (`ResumeBinding.min_match_score`) — применяется порог профиля-победителя.
- `screen_enabled`, `screen_batch: 12`, `screen_pause_min: 30`, `screen_hours: [9,23]` — фоновый скрининг.
- `nanny_enabled: true`, `nanny_every_hours: 4` — HH-няня.
- `search.professional_role` (список ID ролей) — ТОЧНЫЙ фильтр HH; в шаге 8 он стал **дефолтом-
  наследованием** для биндингов. Эффективный поиск собирается `scoring.build_hh_search`: роли =
  объединение `effective_roles` по биндингам (с 14.11, #148: пустой биндинг НЕ наследует глобальный список — не ищется на HH; глобальный — только single-режим; правка из
  меню материализует набор на биндинг). `search.area` и `schedule` ПРОИЗВОДНЫ от формата работы профиля
  (remote → все страны/`area=None`; office/hybrid → страна анкеты `scoring.location_country` → русское имя → точный регион HH, #160 19.11). Роли правятся пер-профиль из
  `/settings`; меню «Страны» и `/addarea` убраны.
- `daily_limit: 20` (дефолт; сейчас в бою **25** через оверрайд) — квота **авто**-откликов бота в день (ручные на HH считаются отдельно, не в квоту); `delay_seconds: [15,90]`. Квота считается из БД (`hh_sent_since`) → рестартом НЕ обнуляется.

**discovery (v2 — ценность-за-хит + тиры):**
- `screen_posts: 30` — сколько последних постов анализировать при скрининге канала.
- Ценность 0..100: `value_relevant_full: 5` (HR-посты → 60б), `value_domain_full: 3` (домен → 30б),
  `value_size_full: 50000` (размер → 10б); тир: `auto_add_min_score: 55` (→ авто-добавление),
  `review_min_score: 30` (→ очередь `/review`); ниже — skip. `value_domain_keywords` — целевой домен.
- `auto_enabled` (сейчас **false**), `auto_interval_min: 20`, `auto_daily_cap: 0` (без лимита).
- Анти-флуд: `manual_screen_cap: 25`, `startup_resolve_cap: 10` (точечные резолвы НЕ-из-диалогов на старте), `manual_add_cap: 5`, `screen_per_tick: 8`, `auto_add_delay_seconds: [8,20]`.
- `similar_every_hours: 6`, `similar_source_cap: 5` (кап источников bulk similar-harvest за тик, троттл FloodWait), `prune_enabled: true`, `prune_days: 17.5`, `prune_every_hours: 24`, `min_subscribers: 500`.

**onboard (очередь каналов, 07.11):** `enabled`, `starter_targeted: 10`, `starter_general: 20`, `weak_label_min_posts: 5`, `daily_cap: 30` (1..60), `tick_minutes: 40` ±
`tick_jitter_minutes: 10`, `pull_interval_min: 30`, `pull_first_hours: 24`, `pull_read_limit: 50`, `spam_cutoff: 0.5`,
`cleanup_delay_seconds: [5,15]`, `pull_delay_seconds: [2,5]`.

**models:** `provider` (deepseek/gemini/anthropic/ollama), `generation`, `relevance`, `deepseek_low_balance_usd: 2` (порог авто-алерта `/balance`).
**tg_monitor:** `filter` (`use_llm`, `stop_words`; `keywords`/`role_exclude`/`require_remote` — deprecated, игнорируются: с 14.11 (#148 п.2) ключи keyword-гейта TG/HH/discovery — ТОЛЬКО в профиле `filter_keywords`/`role_exclude`, текст проходит, если подходит хоть одному профилю), `min_match_score: 40` (порог % мэтча TG-вакансии с CV; ниже → `low_match`, карточка не шлётся; 0 = показывать все; настраивается в `/settings`; транзиентный сбой LLM порог не режет). `low_info_cap: 30` (B87, 10.11: пост ≤400 символов без работодателя и деталей роли — `core.catalog.low_info_post` → все профили ≤30 через `core.scoring.apply_low_info_cap`, плашка «⚠️ мало данных» — и в отложенной карточке `tg_deferred_card`; доставка по сырому скору; ВРЕМЕННО пост со ссылкой на LinkedIn не считается low-info — детали по ссылке, пока бот сам LinkedIn не читает).
**habr:** `divisions` — в `data/overrides.yaml` ПОЛНЫЙ список (списки в overrides заменяют дефолт целиком) + «HR/Другое» (10.11).
**Письма (10.11):** `_STYLE_RULES` — жёсткое требование вакансии → одна строка факта из профиля или молчать; без достижений не по требованиям; без пересказа обязанностей; (до B101 `salary_rule`, теперь строку з/п ставит код — `core/letter_salary`) з/п в вакансии не указана (`catalog.states_salary`, для HH — поле з/п) и есть `Profile.salary_expectation` → одна строка ожиданий; outreach — короткое закрытие. «⏳ Без реакции» (с 10.11 — ⚙️ Настройки «⏳ Пропущенное», из сводки убрана) → карточки по мэтчу (`part_hh.runner.show_no_reaction`), у `needs_manual` — «✅ Откликнулся вручную»/«Не интересно».

---

## 6. Файлы данных и состояние

- `data/db.sqlite` — вся БД (вакансии, отклики, журнал, метрики, кэш LLM).
- `data/overrides.yaml` — оверрайды из меню бота (поверх config.yaml).
- `data/extra_channels.txt` — каналы, добавленные discovery (у каждого оператора свой; с 12.11 вне git).
- `data/removed_channels.txt` — каналы, убранные пруннингом / `/cleanup` (исключаются при загрузке).
- `data/cv/<key|local>/<исходное_имя>` — CV для TG-аутрича (пишет онборд/add-profile через `core/cv_store`; вне git).
- `data/dreamoffer_seed/` — сырьё/отчёты `scripts/dreamoffer_seed.py` (вне git).
- `data/tg_hashtag_pool/*.jsonl` — сырьё разведки хэштег-поиска (`scripts/tg_hashtag.py`; вне git).
- `data/catalogs.json` — динамический справочник ролей/стран HH.
- `data/jobbot.session` — сессия Telethon (аккаунт-юзер).
- `.hh_profile/` — профиль Playwright с логином HH.
- `.env` — секреты (не в git).

---

## 7. Эксплуатация: запуск, автозапуск, сон ОС

**Ручной запуск:** `python main.py` (нужен заполненный `.env`; останов — Ctrl+C).

**Автозапуск/устойчивость:**
- Windows Scheduled Task «Jobbot» — супервизор, запускает через **pythonw.exe**
  (без консоли → не ловит Ctrl+C при teardown), рестарт при сбое, старт при входе.
- `powercfg` — системный сон выключен при питании от сети (иначе процесс убивался сном).
- Health-check (APScheduler, раз в 3 мин) — пинг `get_me()`, авто-reconnect при обрыве.
- **Строго ОДИН экземпляр бота (инцидент 07.11).** Два процесса = TelegramConflictError у aiogram + `database is
  locked` в общей БД/Telethon-сессии. Стартовать/рестартить только через задачу (`schtasks /Run /TN Jobbot` —
  работает и из неинтерактивного шелла; `start_bot.bat`/`stop_bot.bat`). Прямой `pythonw main.py` задача не видит,
  и `stop_bot.bat` его не погасит. Перед любым стартом (в т.ч. прогон из worktree) — погасить все `main.py`.

**Бэкап БД** (БД вне git = единственный невосстановимый актив):
- Windows Scheduled Task «Jobbot DB Backup» — `scripts/backup_db.ps1` ежедневно 03:00 (StartWhenAvailable —
  догон пропущенных). Копия через **SQLite backup API** (WAL-consistent; простой copy терял бы `db.sqlite-wal`),
  в `data/backups/` (в `.gitignore`) под именем `db.sqlite.daily.<yyyyMMdd-HHmmss>`.
- Ротация (#118) — `scripts/backup_rotation.py` (`plan_deletions` — чистая функция с тестами, скрипт её вызывает):
  ежедневные `db.sqlite.daily.*` — по одной на день (новейшая), хранятся последние N дат (по количеству, не по
  возрасту: простой бота историю не стирает); ручные снимки `db.sqlite.<ts>[.<tag>]` (снимки перед правками из
  `core/db.py::backup_database`, скриптов каталога и старые ежедневные без `daily`) — удаляются по возрасту, старше
  N дней, и ежедневные не вытесняют. Прочие файлы папки не трогаются. N = `$KeepDays` в начале `backup_db.ps1` (14).
- Запуск вручную: `powershell -File scripts/backup_db.ps1` (= ежедневная копия); `-Tag <слово>` — ручной снимок
  `db.sqlite.<ts>.<слово>`; `-DryRun` — без копии и без удаления, только печать «would delete: …».
- Сбой копии — недописанный файл удаляется, exit 1; любой сбой (нет venv/БД, плохой тег, копия с причиной, ротация) — строкой в `data/backups/backup.log`
  (успехи не пишутся; ротация этот файл не трогает).

---

## 8. Версии и процесс релиза

**Ветки git:**
- `master` — бэкап/стабильное.
- `dev` — активная разработка (бот крутится здесь).
- `hh-api` — запаркованный PoC HH-API (развилка, см. §10).
- `tests` — pytest-набор (влит в dev).

**Правило документации:** обновлять этот документ по мере изменения поведения модулей
(в тот же заход, не копить до dev → master); перед dev → master — финальная сверка с кодом.
История релизов и крупных изменений — [`CHANGELOG.md`](../CHANGELOG.md); полный журнал — `git log`.

**Правило промоушена dev → master.** НЕ по «прошли сутки» в чистом виде (время само по
себе ничего не гарантирует). Критерий — все три:
1. тесты зелёные (`pytest`);
2. **фича реально отработала в бою нужное число раз** (см. ниже) — «отработала» =
   дала свой эффект без ошибки (удалила канал / записала исход / отправила отклик),
   а НЕ «процесс запустился и не упал»;
3. ≥24ч работы на dev без ошибок в логах после того, как фича отработала.

Сколько раз должна отработать (п.2) — зависит от частоты срабатывания фичи:
- **Частые** (TG-фильтр, дедуп, HH-скрининг, авто-добавление каналов): **≥10 реальных
  срабатываний** на разных данных. Один раз — могло повезти с входом, 10 — уже видно, что работает.
- **Редкие** (авто-пруннинг, няня-смена-статуса, HH-отклик — он вообще зависит от клика
  владельца, а не от кода): 10 органических не дождёшься (некого удалять / статус не менялся).
  Для них: **форсированный тест (эффект доказан руками хотя бы 1 раз) + отсутствие ошибок
  на органических запусках + окно времени**. Няня, что 6 раз сходила на страницу и не нашла
  изменений, — это 0 срабатываний, а не 6.

Тогда `git checkout master && git merge dev`. Откат — `git checkout dev <ветка/коммит>`
или `git reset`. Поскольку бот живёт на dev, master — это именно точка отката, а не прод-деплой.

**Тег итерации:** `APP_VERSION` в `core/metrics.py`; вехи ставятся `/iter <label>`.

---

## 9. Безопасность и анти-бан

- **HITL** — ничего наружу без подтверждения кнопкой.
- **LetterGuard** — письмо проверяется на чужие числа/ссылки/контакты (инъекция из текста вакансии).
- **`_HH_LOCK`** — весь HH-браузер сериализован (скрининг/отклик/тест/няня не сталкиваются на профиле).
- **TG анти-флуд** — авторасширение через интервал + авто-бэкофф по FloodWait; капча подписки → алерт, не пробиваем.
- **HH** — браузер под залогиненным профилем (вход владельца), НЕ заимствуем API-креды.
- **Рабочие часы** скрининга + рандомизация пауз/размера батча — не робо-паттерн.
- Капча/антибот — бот **останавливается и зовёт владельца**, не пытается пробить (в рамках попытки
  отклика). Системного реактивного предохранителя HH (пауза откликов при блоке, как FloodWait у TG)
  пока НЕТ — в бэклоге (ROADMAP).
- **Дневная квота HH считается из БД** (`hh_sent_since` с начала локального дня) — рестарт её НЕ
  обнуляет, обойти лимит перезапуском нельзя. FloodWait/бюджеты резолвов тоже персистятся.
- **Зазор (B65, бэклог):** нет синглтон-гварда — два одновременных инстанса (грязный рестарт) могли бы
  дублировать карточки; `delivery_lock` внутрипроцессный. Дубли карточек закрыты дедупом; гвард — защита корня.
- Dependency review 28.10: `pip-audit -r requirements.lock` — известных уязвимостей не найдено.
  GitHub Actions в CI закреплены по commit SHA и имеют только `contents: read`.

---

## 10. Бэклог и развилки

### Восстановление откликов после рестарта
HH-скрининг возобновляет `found` (незавершённое до анализа) на новом запуске и повторно показывает
`matched`/`drafted`, если владелец ещё не принял решение. Отправленные и явно пропущенные вакансии
не возвращаются. Если процесс завершился после начала внешней отправки (`submitting` в HH,
`sending` в будущем TG-аутриче), результат считается неоднозначным: статус `needs_manual`, без
автоповтора до ручной сверки. У TG-аутрича сейчас только каркас; при реализации нужно сохранить
этот контракт и менять `pending` → `sending` непосредственно перед внешним вызовом.

**Развилка HH-API (не решена, запаркована на `hh-api`).** Миграция на официальный HH-API
заблокирована: (1) HH закрыл API для соискателей 15.12.2025; (2) единственный живой путь —
авторизоваться как мобильное приложение HH по его реверснутым client_id/secret (серая зона
ToS), и защитный механизм Claude заблокировал написание этого кода. Варианты:
**A** (рекомендация) — остаёмся на браузерном Playwright, берём только НЕ-API выигрыши донора;
**B** — пользователь сам ставит `hh-applicant-tool`, я пишу обвязку поверх токена;
**C** — полу-ручной. Детали — `docs/donors-analysis.md`, `ROADMAP.md`.

**Бэклог (приоритет сверху):**
- CV-варианты (EN/RU) + использование в автооткликах (пока только TG). Нужны файлы CV.
- ✅ GitHub Actions CI + приватная репа github.com/Eksiled/jobbot — СДЕЛАНО 24.10 (pytest на push/PR).
- Часть 3 — TG-аутрич (сообщения рекрутерам по подтверждению, лимиты, паузы, дедуп).
- Семантический дедуп вакансий (сейчас только точный хэш — репосты; «та же вакансия,
  другой текст» не ловится).
- Часть 4 — LinkedIn (parse-only на старте, прокси, жёсткие лимиты).

Полный живой список и история — `ROADMAP.md`.
