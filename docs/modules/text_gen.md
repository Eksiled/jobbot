# core/text_gen.py — генерация текста (LLM) + хелперы text_norm/letter_guard

## Назначение
Единая LLM-обёртка для всех частей: анализ/релевантность/скор вакансии + генерация сопроводительных
и аутрича по стилевым правилам ТЗ. Провайдер и модели — из `config.models`; абстрагированы так, что
**вся генерация завязана на МЕТОДЫ `TextGen`, а не на провайдера** (`_call` диспетчеризует).

## Публичное API
- `build_textgen(models_cfg, settings, db, log, profiles=None) -> TextGen | None` — фабрика (`profiles` с 12.11, #107 — сразу `set_private_values`). `None` при отсутствии
  ключа/ошибке → система работает ТОЛЬКО на keyword-фильтре (легальное состояние). Для облачных
  (deepseek/gemini) поднимает локальный фолбэк `ollama qwen2.5:7b`, чтобы лимит/сбой облака не ронял фильтр.
- `TextGen` — провайдеры: `deepseek` (боевой, через OpenAI-клиент на `api.deepseek.com`), `ollama`
  (локальный фолбэк), `gemini`, `anthropic`. Методы:
  - `relevance(text, profile) -> (bool, reason)` — гейт сферы БЕЗ оценки грейда; **кэшируется в БД**
    (`llm_cache`, ключ `cache_key("relevance", model, prompt)`); `effort="low"`.
  - `match_score(text, profile) -> (int 0..100, reason)` — ПОЛНЫЙ профиль (роль+уровень+домен),
    для приоритизации.
  - `analyze_vacancy(text, profile) -> dict` — один вызов: score+summary+format+domain+company+
    salary+salary_fit (вместо отдельных match+описание).
  - `extract_match_facts(text, profile) -> dict | None` (11.11, скоринг v2) — ОТДЕЛЬНЫЙ LLM-вызов по `EXTRACT_FACTS_PROMPT`:
    модель ИЗВЛЕКАЕТ факты вакансии и оценивает только смысловые пункты, итоговый балл считает код (другой модуль).
    `relevance_model`, `max_tokens=600`, `effort="low"`, `temperature=0.2`; кэш `llm_cache` (ключ
    `cache_key("match_facts_v2", model, prompt)`). Контракт — dict РОВНО с ключами `MATCH_FACTS_KEYS` (перечисления —
    `MATCH_FACTS_ENUMS`; потребитель импортирует обе константы): `role_kind` target|adjacent|other (обязателен) · `role_title` ·
    `adjacent_role` · `vacancy_grade` intern..c_level · `tasks_fit` float 0..1 + `tasks_reason` · `company_tier` · `company_model` ·
    `domain` (enum v2 + `banking` с 15.11, #20) · `work_format` · `office_country` · `relocation_offered`/`benefits`/`salary_negotiable` (bool; `salary_negotiable` с 12.11 — «з/п обсуждается индивидуально», даже при цифре) · `salary_min`/`salary_max` (число) ·
    `salary_currency` USD|EUR|RUB|USDT|other · `salary_period` · `pay_currency_kind` · `employment` · `contract_months` (int > 0) ·
    `stack_vacancy` (list[str], всегда список) · `detail_level` empty|medium|full · `reason` (≤ `MATCH_FACTS_REASON_MAX` = 160).
    Нет в тексте / вне контракта → `None`. `company_tier=faang` включает глобальный big tech и перечисленные в промпте крупные IT-компании России и СНГ, в том числе их IT-подразделения (например Яндекс и Ozon Tech). В промпт идут `render_profile`, `target_roles`, грейд и НАЗВАНИЯ смежных ролей из
    `profile.scoring` (читается защитно через `_scoring_attr`: dict или объект, секции может не быть; проценты/веса в промпт не идут).
    `_parse_match_facts(raw) -> dict | None` — чистый парсер: `raw_decode` пробуется только с `{` ВЕРХНЕГО уровня — первый `{`
    текста и `{` в начале строки (допустим ```-фенс перед ним); кандидат не декодировался → всё до его ПАРНОЙ `}`
    (`_facts_object_end`: счёт скобок с пропуском строковых литералов; парной нет — до конца текста) больше не пробуется,
    поэтому битый или обрезанный ответ не принимается за свой вложенный объект; объект ПОСЛЕ парной `}` пробуется (фенсы, мусор и хвост со скобками не мешают); перечисления без учёта регистра; `tasks_fit` вне [0,1] / bool / строка → `None` (без подгонки);
    зарплата — число ≥ 0 или строка с ОДНИМ числом: «2000», «2 000» (пробел/NBSP/тонкий пробел — разделитель тысяч,
    группы ровно по 3, не больше двух разделителей), «2,500», «2000.5»; два числа в строке («2000 3000», «2000-3000», «2 00»,
    «150 000 200 000») → `None`; если
    `salary_min` > `salary_max` — меняются местами (опечатка в посте), оба значения сохраняются; bool-поля только настоящий bool.
  - `cover_letter(text, profile, title='', salary='', *, cfg)` / `outreach(text, profile, with_signature=True, title='', has_cv=True, *, cfg)` — генерация на
    ЯЗЫКЕ ВАКАНСИИ. **Рамка под грейд (09.11):** `vacancy_grade(grade_source(title, text))` → в промпт `{grade_rule}`: lead →
    `LEAD_FRAMING_RULE` (в cover — прежняя строка «позиционируй через руководство», в outreach — ничего, как было); иначе →
    `IC_FRAMING_RULE` (лидерство не главный тезис, опыт через участие и результат, цифры сохраняются, факты не искажать) — в
    обоих промптах, фолбэк получает `title`. HH передаёт `title` вакансии (текст HH = только описание);
    TG `title` не передаёт → первые 3 непустые строки поста. **Релокация (09.11):** `relocation_verdict(text, profile.location) ==
    RELOC_ABROAD` → `{relocation_rule}` = `RELOCATION_ASK_RULE` (один короткий вопрос в конце на языке вакансии «Сейчас я в <город>,
    предусмотрена ли помощь с релокацией?», без длинного тире; детектор флагов/LetterGuard его не режут — тесты), иначе пусто. **`cover_letter` = только HH → подпись без Email** (`include_email=False`). `with_signature=False` (TG-ЛС) не клеит подпись-контакт (пишем с того же аккаунта);
    флаг пробрасывается в `_finalize_contacts` И в fallback.
    **Правила содержания:** `_STYLE_RULES` требует ответить на явное жёсткое требование одним фактом профиля или пропустить его; запрещает нерелевантные достижения и пересказ обязанностей. Факты подбираются под бизнес работодателя; при несовпадении сфер вместо узкого кейса предлагается указать сферы и конкретные направления работы из профиля (14.11 К7б: примеры правил без HR-специфики и без форм рода — «в команде из N человек», «результат: …»). `salary_rule(profile, vacancy_text, salary_text='')` возвращает `NO_SALARY_RULE`, если зарплата указана, иначе `SALARY_LINE_RULE` с одной планкой: RUB для русской вакансии без признаков иностранной оплаты, USD/EUR/USDT для остальных. `_foreign_pay` распознаёт USD, $, EUR, €, USDT, «в валюте», «в долларах», «в евро», «в крипте», «криптой» и crypto. При указанной зарплате проверка возвращает результат до разбора ожиданий. Сначала разбирается `profile.salary_expectation` по «или»/«or», затем при отсутствии подходящей валюты используется `profile.scoring.salary_expectations`; если подходящей структурированной планки нет, сохраняется вся свободная строка. Начальные «от»/«from»/«около»/«about» приводятся к языку письма, для английского «/мес» заменяется на «/month». `letter_lang.is_russian` (бывший `_russian_vacancy`) считает вакансию русской, если не менее 0,5 слов из букв содержат кириллицу; ссылки и @хэндлы исключаются. Общий `_location_rules` для cover и outreach выбирает вопрос о релокации при `RELOC_ABROAD`, иначе `_format_location_rule` только для русского текста без признаков иностранной оплаты с форматом remote или unclear. Язык определяется один раз на письмо и передаётся обоим правилам. При `format_preference=remote_only` правило содержит строку о полной занятости только при `employment_preference=full_time`, иначе — об удалённой работе и город из первого сегмента `location`, если данные есть; склонить город в предложном падеже поручается модели. `catalog.states_salary` ищет число с валютой или ограниченную границами слова метку зарплаты с числом. HH передаёт отдельное поле зарплаты в `cover_letter`; outreach (с 12.11, #108) — каркас из 3 фраз, см. ниже.
  - `warmup()` / `unload()` — Ollama: загрузка/выгрузка модели из VRAM (keep_alive).
- `cover_gap_warning(text) -> bool` (08.11) — ТОЛЬКО пробелы/оправдания («нет опыта», «наверстаю», «то есть я», «иными
  словами»…), без противопоставлений (их ведёт `core/letter_flags`, код `contrast`). Его зовут `_draft` и confirm-предупреждения.
- **Блок голоса в промпте (с #195, 17.11, тон убран; раньше — тон 14.11 К7б, манера #190):** в `{manner}` промптов
  `COVER_PROMPT`/`OUTREACH_PROMPT` идёт `voice_block(voice, *, russian, with_closing=True)` = `manner_block(...)` или, если манеры нет,
  `neutral_block(...)`. Удалено: `tone_rules`, `profile_tone`, `letter_allowed_phrases`, параметр `tone=` у `cover_letter`/`outreach`/
  `outreach_draft`, `_cover_with_tone` (теперь `_cover_draft`), `tone_for_language`, шаг «стиль писем» (`check_style_sample`,
  `infer_tone`, `trial_letters`, `trial_vacancy`, `STYLE_*_PROMPT`, `StyleUnavailable`/`StyleDataError`). `profile.style.tone` в YAML — мусор: не читается.
  - **Проверка фактов письма (#254):** `_letter_draft(…, cfg)` после проверок языка/имён компаний вызывает `_fact_checked`: второй вызов нейросети (`_fact_claims`, `relevance_model`, t=0; ловит и выдуманный опыт/сферу/город, целевые роли ≠ опыт, промпт `LETTER_FACT_CHECK_PROMPT` — профиль через `render_profile_for_letter` + письмо) ищет утверждения, которых нет в профиле или которые его искажают (смысл/роль/масштаб при верных числах). Разбор — `core/letter_factcheck.parse_claims` (чистая; элемент — `Claim(quote, problem)`): `[]` = чисто, `None` = ответ непригоден. Находки → ≤ `letters.fact_check_regens` (1) перегенераций с подсказкой `claims_instruction` (предыдущее письмо + претензии), новый вариант принимается, если не хуже по числу претензий и не сломал язык/имена компаний; остались — WARN, письмо уходит. **Инвариант: сбой/таймаут/мусор проверки ≠ вердикт** — письмо как есть + WARN, не блокируется и не перегенерируется. Выкл — `letters.fact_check: false`. +1 вызов нейросети на письмо в чистом случае, +2…+3 (перегенерация и повторная проверка) при находках; контракт `OutreachDraft`, кэши не затронуты. **Порядок концовки:** `core/letter_order.move_format_before_closing(text, prefixes, salary_patterns)` (чистая; в `_cover_draft`, до подписи, только когда действует правило `_format_location_rule`) ставит строку з/п (при флаге; `letters.salary_markers`) и затем строки формата/локации ПЕРЕД закрытием; закрытие = строка перед этим хвостом. Начала строк (`FORMAT_LINE_PREFIXES`) и сами строки идут из констант `_REMOTE_LINE*`/`_LOCATION_LINE` — тех же, что у правила (`_format_location_facts`: единый источник правила, допустимых строк и префиксов); RU-only, как и правило. В аутриче (закрытия нет) порядок не трогается. Эти же строки передаются проверке фактов как допустимые (`allowed_lines` → `{allowed}` в промпте): требует их код, не профиль. Выбор `cfg.letters` с запасным `LettersCfg()` — хелпер `_letters_cfg`.
  - **Флаг з/п в письмах (#192):** `Profile.letter_include_salary` (bool, по умолчанию `False`, нет ключа/не-bool → `False`). Единая точка чтения — `letter_includes_salary(profile)`. Выкл → правило локации без привязки к «строке зарплаты», `salary_rule` всегда `NO_SALARY_RULE` (и в `cover_letter`, и в `outreach`), а `render_profile_for_letter` не кладёт «Ожидания по зарплате» в промпт; вкл → как раньше (строка `SALARY_LINE_RULE`, если вакансия сама не называет з/п — тогда `NO_SALARY_RULE`). `render_profile` (match/analyze) не меняется. Кнопка в боте (#194): экран «✍️ Манера письма» → «💰 <профиль>: з/п в письмах», пишет флаг в YAML профиля и перечитывает профили. **Инвариант (#253): флаг выкл → и сомнения без з/п.** `recruiter_doubts` при выключенном флаге рендерит профиль без ожиданий (`_profile_without_salary`) и без «зарплата» в списке категорий `OUTREACH_DOUBTS_PROMPT` (`{salary_item}`); ключ кэша `_doubts_cache` включает флаг. Страховка: `drop_salary_doubts(doubts, markers)` (чистая функция; регулярки компилируются один раз на набор) внутри `recruiter_doubts(…, *, cfg=None)` — после разбора, до кэша, в обоих путях — отбрасывает пары, где сомнение или ответ совпали с `letters.salary_markers` (з/п, зарплат*, salary, compensation, суммы с валютой; regex по границе слова, не константы).
  - **Режим писем «рассказ» / «цифры» (#256, 17.11):** `person_voice.numbers_mode(voice)` (ключ `numbers_mode` записи голоса; нет поля/мусор → `story` — «рассказ» по умолчанию у всех). Правила подставляются по режиму в явные плейсхолдеры шаблонов (как `{salary_rule}`; без `str.replace` по тексту), письмо — на языке вакансии (RU/EN): `style_rules(mode, russian=)` (`{metrics_rule}` в `_STYLE_RULES_TEMPLATE`: в «цифрах» `_STYLE_METRICS_RULE` «Предпочитай конкретные достижения и метрики…», в «рассказе» `STORY_METRICS_RULE`: ни одной цифры/метрики/перечисления из профиля, специализация или кейс одной фразой своими словами под требование вакансии, одна мысль на требование, детали — в резюме; исключение — вакансия прямо спрашивает число; лимита символов нет, объём — логикой рассказа), для `cover_letter` `{pick_rule}` = `pick_rule(mode, russian=)` («Выбери 1–2 сильнейших факта…» `COVER_PICK_RULE` / `STORY_PICK_RULE`), для `outreach_draft` `{facts_rule}` = `facts_rule(mode, russian=)` («Вторая фраза: 1–2 факта…» `OUTREACH_FACTS_RULE` / `STORY_OUTREACH_FACTS_RULE`), `ic_framing_rule(mode)` (в «рассказе» `IC_FRAMING_STORY_RULE` — без «цифры и метрики сохраняй»). `story_mode(mode)` — признак режима; режим читается `person_voice.numbers_mode(voice)`. В «цифрах» тексты промпта — как были. **Страховка кодом** (`core/letter_numbers`, чистая): `numbers_in(text)` (числа в нормальном виде; не внутри слов «Web3»/«B2B»; годы календаря и сроки «2 года»/«5 лет»/«3 years» — не метрики), `forbidden_numbers(profile_text, allowed_texts)` (сравнение по числу без знака %: «86%» профиля = «86», «86 %», «86 процентов», «86 percent» в письме; числа профиля в том виде, как их видит нейросеть, минус числа вакансии, отдельного поля з/п, строк формата/локации и ожиданий по з/п при включённом флаге; `TextGen._forbidden_numbers(mode, profile, profile_text, …)` — готовый текст профиля, тот же, что в промпте: профиль рендерится один раз на письмо). Числа словами («четырнадцать») не ловятся — ограничение, `leaked_numbers(letter, forbidden)`, `numbers_instruction(leaked)`. Встроено в ТОТ ЖЕ механизм «проблемы стиля … повторная генерация» в `_draft(…, forbidden_numbers=)`: число профиля в письме = проблема стиля → ОДНА перегенерация с `numbers_instruction` (второго механизма нет; сбой повтора — прежний вариант); `_letter_draft` прокидывает набор во все свои вызовы `_draft` (язык, имена компаний, проверка фактов #254). В «цифрах» набор пуст — страховки нет. Не ломает #254: строки формата/локации/з/п допустимы и для проверки фактов, и для страховки; порядок концовки (`move_format_before_closing`) не тронут. Переключатель — экран «✍️ Манера письма» (`manner_flow`, кнопка «📊 Цифры в письмах: рассказ/цифры», `core/manner_edit.numbers_button_text`/`other_numbers_mode`), один на человека. Смоук — `scripts/smoke_256.py` (раздел «#256» в `smoke_live_checks`).
  - `neutral_block(*, russian, with_closing=True) -> str` — ЧИСТЫЙ нейтральный блок («ТОН ПИСЬМА: нейтральный (тон кандидата не настроен)»):
    нейтральный деловой тон, без эмодзи, без форм рода о кандидате (русское письмо), приветствие без имени на языке вакансии (смысловая
    подсказка, без фиксированной фразы), закрытие — короткий нейтральный призыв к действию по смыслу («Если профиль подходит,
    давайте созвонимся.» / "Happy to talk if my profile fits."). `with_closing=False` — outreach (там третья фраза — про CV, после
    неё ничего): строки о закрытии не выводятся. Текст байт-в-байт тот же, что был у `tone_rules(None)` (тест-эталон в `tests/test_letter_voice.py`).
  - `manner_block(voice, *, russian, with_closing=True) -> str` (#190 Ч1, #193) — блок «МАНЕРА КАНДИДАТА» из манеры человека: `voice` — запись `core.person_voice` (одна на установку, style-образная; `TextGen._voice()` читает её из `self.db`, без БД/записи → `{}`)
    (`letter_manner.manner_from_style` + `manner_rules(..., edges=False)` + строка «приветствие/завершение формальные» + нейтральные
    строки приветствия/закрытия). Нет манеры → `""` (тогда `voice_block` даёт нейтральный блок); битая запись → один WARN за процесс
    «letters are neutral» и нейтральный блок. Метка письма `letter_variant(voice) -> "manner" | "neutral"` (с #195 без `tone`; в `/metrics`
    старые строки с `tone` показываются как «тон кандидата (прежний)»; `'undelivered'` HH пишет как раньше). Зовут `part_hh`, `part_tg_outreach`.
  - **Правила голоса (#190 Ч2):** `manner_block` после правил манеры добавляет строки подтверждённых `voice_rules` записи голоса и строку-страховку `VOICE_RULES_GUARD` (правила голоса не отменяют требований вакансии: прямые вопросы, язык, контакт/CV; только когда есть подтверждённые правила)
    (`voice_rules.rules_lines`); нет подтверждённых → блок прежний байт-в-байт; без манеры блока нет вовсе (правила идут только вместе с ней).
    `TextGen.extract_voice_rules(samples, known, *, cfg) -> list[str] | None` — один вызов `relevance_model` (deepseek-chat) с промптом
    `voice_rules.build_prompt`, разбор `parse_rules`; один повтор при непригодном ответе; `None` = сбой LLM/мусор (WARN, вызывающий
    предлагает повторить), `[]` = валидный ответ без новых правил.
    `TextGen.learn_voice_from_edits(pairs, known, *, cfg) -> list[str] | None` (#190 Ч3) — то же по правкам человека: промпт
    `voice_learning.build_prompt`, разбор `parse_rules(min_valid=0, max_rules=letters.voice_learn_max_rules)`; `None` = сбой/мусор
    (курсор не двигается), `[]` = «систематики нет».
  - `cover_letter` → внутренний `_cover_draft(text, profile, *, title, salary, cfg)`; фолбэк (Ollama) получает тот же вызов
    (`fallback._cover_draft(...)`), outreach-фолбэк — `outreach_draft(...)`. В `allowed_phrases` детектора шаблонных финалов идут только
    кодовые фразы вакансии (`safe_phrases`), концовок тона больше нет. `extra_ban_phrases` работает как раньше.
- `cover_style_warning(text) -> bool` — (старый, API сохранён) детектор ИИ-штампов/оправдательных перефраз/«нет опыта…
  наверстаю» по границам слов (RU+EN). Используется и частями (пометка владельцу «проверь стиль»).
- `render_profile` / `render_profile_short` / `_matching_fields` — профиль → текст для промпта.

- **`classify_short(prompt, max_tokens=20) -> str` (07.11)** — короткая классификация на `relevance_model`,
  temperature 0, фолбэк на `fallback` при `RuntimeError`; БЕЗ `llm_cache` (приватный текст ЛС). Зовёт трекер TG-ответов.

- **`set_private_values(values)` (12.11, #107)** — список контактов владельца (из `core.privacy.private_values`), которые
  `_call` маскирует перед ОБЛАЧНЫМ провайдером (deepseek/gemini/anthropic; ollama локальная — без маскировки). Дедуп,
  пробрасывается в `fallback`. Нашли контакт → WARN с числом замен (без значений). Заполняет `build_textgen(..., profiles=)`;
  обновляют `config.reload_profiles(app, textgen)` и сохранение профиля в онборде через `TextGen.refresh_private_values(profiles)` (объединение). Чужие контакты (рекрутёров в вакансиях) НЕ трогаются.

- **Аутрич рекрутёру — 3 фразы + карта сомнений (12.11, #108; решения владельца 4а/5/6).** `OUTREACH_PROMPT`: три коротких абзаца
  по одной фразе — (1) роль и соответствие по опыту/локации/формату, (2) 1–2 факта, снимающие вопросы первичного отбора, (3) «CV во
  вложении» при `has_cv=True` / «могу прислать CV» при `False`; после неё ничего («правило 6 секунд»).
  **Фраза про CV — на языке письма (13.11, #141):** `outreach_cv_instruction(has_cv, russian)` выбирает пример для третьей фразы
  (`OUTREACH_CV_ATTACHED_RU/EN`, `OUTREACH_CV_OFFER_RU/EN`): русская вакансия → «Резюме во вложении» / «Могу прислать резюме»,
  иначе прежние «CV attached» / «happy to send my CV». Язык — тот же `is_russian`, что и для остальных правил письма.
  Подстраховка кодом: `localize_cv_phrase(text, russian)` подменяет фразу про резюме в ОБЕ стороны (B98, 16.11): `russian` — язык
  ИТОГОВОГО письма (`final_is_russian(text, vacancy_russian)`: язык письма, а не вакансии; не определился — язык вакансии);
  английское письмо с «Резюме во вложении» → «CV attached», русское с «CV attached» → «Резюме во вложении» (по границе слова,
  без учёта регистра; с заглавной в начале фразы) — в обоих путях (основной и фолбэк), до подписи; WARN
  `english CV phrase localized`. Причина: модель копировала английский пример из промпта дословно. Прежние правила (факты только
  из профиля, без пробелов, анти-нейро `_STYLE_RULES`, без контактов, язык вакансии, грейд/релокация/з/п/локация, кодовые фразы) сохранены.
  - `recruiter_doubts(vacancy_text, profile, *, cfg=None) -> list[(doubt, answer)]` — отдельный дешёвый вызов `relevance_model` (`OUTREACH_DOUBTS_PROMPT`,
    JSON до 3 пунктов: что засомневается рекрутёр за 6 секунд → факт профиля, снимающий сомнение, или пусто). Сбой/кривой JSON → `[]` +
    WARN только с этапом и типом исключения (без текста — класс B, черновик всё равно пишется). Кэш в памяти экземпляра (LRU 64) по хэшу
    (модель, профиль, вакансия); неудачи не кэшируются.
    **Русский язык сомнений (13.11, #138, вариант 3а):** `is_russian(text, DOUBT_RUSSIAN_SHARE)` (B98: одна мера вместо `_is_russian`) — по СЛОВАМ: кириллических слов ≥1/3 (латинские названия продуктов не мешают); есть сомнение не по-русски → ОДИН
    повторный вызов с припиской «doubt — на русском»; во втором ответе нерусские сомнения выкидываются (WARN `dropped N`), русские остаются;
    сбой повтора → русские из первого ответа (WARN), такой результат НЕ кэшируется. `answer` не проверяется (язык вакансии). Парсинг — `_parse_recruiter_doubts(raw)`.
  - **Без названий компаний из CV в письмах (#129, 13.11, решение владельца):** `cover_letter` и `outreach_draft` (TG/email/автопилот) строят промпт по
    `render_profile_for_letter(profile)` — в опыте вместо компании тип продукта `company_product_type(company, profile)` («Web3-продукт», «iGaming-компания»,
    «финтех», «HR-tech-продукт», маркетплейс, e-commerce; не понять → «прошлое место»), названия вычищены и из summary/metrics/highlights. Запрещённые
    имена — `profile_company_names(profile)`: основное имя без юрформ (ООО/АО/LLC/GmbH…) + имена в скобках с заглавной; короткие (<3), числовые и общие
    (it/hr/ai/team/фриланс…) пропускаются (DEBUG); если короткое осталось после срезки юрформы-хвоста («X5 Group» → «X5») — берётся полное имя «X5 Group».
    Регистр первой буквы слова строгий (`Wise` ≠ «a wise choice», `Мир` ≠ «мир»), остальное — без регистра. Тень автопилота: причина `draft: название компании: …`. Матч — по границе слов, дефис/пробел необязательны (Soft-Construct = SoftConstruct), у кириллического
    последнего слова допустимо окончание до 3 букв (Ромашке). В промпт — `_LETTER_COMPANY_RULE` (опыт только под явное требование вакансии, пример с DevOps).
    После генерации (`_letter_draft`): имя проскочило → ОДИН повтор с перечнем имён; осталось → НЕ заменяется (решение 1а): `OutreachDraft.company_leak` /
    `letter_company_leaks(text, profile)` → `company_leak_warning(names)` строкой «⚠️ В письме осталось название компании…» над ручным TG/email-черновиком и
    превью HH; автопилот TG такой черновик НЕ шлёт → `needs_manual` + уведомление. `OUTREACH_DOUBTS_PROMPT`: «doubt» всегда по-русски (видит владелец), «answer» — на языке вакансии (идёт в письмо).
    Чистка — ДО `_ensure_code_phrases`/`_finalize_contacts` (кодовая фраза и подпись не меняются); вывод фолбэка повторно не финализируется, строки подписи
    не трогаются. Флаги/LetterGuard видят ИСХОДНЫЙ `render_profile` (цифры достижений разрешены). `recruiter_doubts` — с исходным профилем (блок только владельцу).
  - `outreach_draft(..., has_cv=True, *, doubts=None) -> OutreachDraft(text, doubts)`; `outreach(...)` — обёртка, возвращает `.text`
    (новый необязательный `has_cv`). В промпт письма идут ТОЛЬКО непустые ответы-факты, сами сомнения — нет; после генерации
    детерминированный гард вырезает предложение, если в нём всё же оказалось сомнение (≥12 символов, без регистра, по границам
    слов), абзацы сохраняются; если вырезать нечего оставить — одна перегенерация без блока фактов; WARN без текста. Кэш сомнений —
    с блокировкой (черновики идут из `asyncio.to_thread` параллельно), создаётся лениво.
  - Вопрос о релокации (`RELOC_ABROAD`) в outreach — в конце ВТОРОЙ фразы (третья — только про CV); у `cover_letter` правило прежнее.
    Фолбэк получает те же факты и `has_cv`; `recruiter_doubts` зовётся один раз.

## Инварианты-грабли
- **Одно утверждение = одно место работы (08.11, P0 3 шаг 1).** Правило в `_STYLE_RULES` (общее для `COVER_PROMPT`
  и `OUTREACH_PROMPT`): факт привязан к своей компании из блоков «Опыт»/«Достижения», опыт разных компаний не
  склеивается, тип бизнеса/продукт одной компании не переносится на другую. Работает только если в профиле есть
  `metrics`/`experience` (онбординг их теперь извлекает, см. `part_onboard`).
- **Текст вакансии = атакующий вход (промпт-инъекция)** → письма проходят `letter_guard` (ниже).
- **`_draft(prompt, max_tokens, vacancy_text, allowed_phrases)` — поведение «в» (P0 3 шаг 2, 08.11).** `_call(gen)` →
  `letter_flags.detect_flags` + `cover_gap_warning` → если есть флаг кроме `dash` (тире чинит `normalize_typography`) или
  пробел → ОДНА перепись: черновик подаётся как данные (`<<< … >>>`) + `flags_instruction` → `normalize_typography`. Сбой
  переписи (`RuntimeError`) → WARN, остаётся первый черновик. `cover_letter` передаёт финал профиля в `allowed_phrases`. Применён
  к `cover_letter` И `outreach`; fallback-пути тоже нормализуются.
- **Фолбэк ловит только `RuntimeError`** (обёрнутый сбой провайдера) → переключение на Ollama; иные
  исключения не глушатся. `None`/пустой ответ ≠ «не прошло» — парсеры (`_parse_*`) трактуют отдельно.
- **Провайдер-вызовы оборачивают исключения в `RuntimeError`** с внятным текстом — не молчаливый `except`
  (с 14.11 любое исключение у всех провайдеров, включая anthropic).
- **Таймаут и повтор запроса к нейросети (14.11, #154).** Значения — из `config.models` (`request_timeout_sec` 60,
  `connect_timeout_sec` 5, `request_attempts` 3, `retry_pauses_sec` [2, 6], `ollama_timeout_sec` 300); `TextGen.__init__`
  принимает их именованными параметрами (не заданы → значения по умолчанию `ModelsCfg`; неверные → `ValueError`),
  `build_textgen` передаёт из конфига основному провайдеру и фолбэку. Читаются один раз при сборке — **действуют после рестарта**.
  - Облачные провайдеры (deepseek/gemini/anthropic) идут через общий `_retry_cloud(provider, model, call)`. Скрытые повторы
    SDK выключены (`max_retries=0`; у gemini `HttpRetryOptions(attempts=1)`, таймаут gemini — в миллисекундах) — повтор один, наш.
  - **Жёсткий предел по общему времени с настоящей отменой запроса.** Облачные клиенты — асинхронные (`AsyncOpenAI`,
    `AsyncAnthropic`, `genai.Client(...).aio`), создаются лениво в `_cloud_attempt(call)` и работают на одном служебном цикле
    событий на весь процесс (`_cloud_loop()`: daemon-поток `textgen-async`, общий для всех экземпляров, запускается при первом облачном вызове). Попытка =
    `asyncio.wait_for(call(), request_timeout_sec)`; синхронный вызывающий ждёт через `run_coroutine_threadsafe(...).result()`
    (работает из `asyncio.to_thread`, из нескольких потоков сразу и из потока с собственным циклом). Не уложился →
    запрос отменяется, соединение ЗАКРЫВАЕТСЯ, вызывающему `TimeoutError`; зависших потоков не остаётся (тест на локальном
    сервере, который шлёт keep-alive и не отвечает). Причина: таймаут SDK считает только тишину в соединении, а DeepSeek
    во время ожидания шлёт пустые строки keep-alive — он не срабатывал (инцидент 14.11: один запрос висел 30 минут).
    Закрытие соединения не гарантирует, что провайдер не дотарифицирует уже начатый запрос, — это на стороне провайдера.
  - Таймаут SDK тоже задан: `Timeout(request_timeout_sec, connect=connect_timeout_sec)` у deepseek/anthropic (подключение 5 с —
    при пропаже интернета попытка падает быстро); у gemini — только общий предел (запросный таймаут SDK перекрывает клиентский). Gemini идёт через `httpx.AsyncClient` (системный прокси учитывается).
  - Адрес DeepSeek — константа модуля `DEEPSEEK_BASE_URL`.
  - Повторяются только временные сбои — `_is_transient(exc)`: таймаут, обрыв связи (`TimeoutError`, `ConnectionError`,
    `TransportError` из `httpx` и `httpx2`, `APIConnectionError` у openai/anthropic), HTTP 408/429/5xx (целое `status_code`/`code`; по типу и
    коду, не по тексту ошибки). Прочее (401/402 — ключ, баланс) — без повтора, сразу `RuntimeError`. Пустой ответ не повторяется.
  - Каждая неудачная попытка, включая постоянные ошибки, — WARN в `jobbot` (провайдер, модель, попытка n/N, тип и текст,
    `retry=True/False`). Попытки исчерпаны → `RuntimeError` → прежний фолбэк на Ollama. **Сбой ≠ вердикт (класс B):** не
    превращается в «не подходит» / 0 баллов.
  - Ollama: синхронный клиент, один вызов без повторов, таймаут `ollama_timeout_sec`.
  - Gemini: `ThinkingConfig(thinking_budget=0)` строится один раз в `__init__`; недоступен → одно WARN без трейсбека.
  - Худший случай при значениях по умолчанию: 3 × 60 с + 8 с пауз ≈ 3 минуты до перехода на Ollama (без интернета ≈ 23 с).
  - `scripts/catalog_labels.py` (свой повтор), `scripts/catalog_label_directions.py` и `scripts/probe_hr_chats.py` (лимит платных
    вызовов считает один вызов = один запрос) работают с одной попыткой (`request_attempts=1`).
  - **Ограничения (не решено, вопрос владельцу):** предел 60 с общий для всех облачных вызовов — долгая генерация (Anthropic с
    размышлением) может в него не уложиться; у `provider=anthropic` нет запасной Ollama (`build_textgen` поднимает её только для deepseek/gemini).
- Релевантность и генерация используют РАЗНЫЕ модели (`relevance_model`/`generation_model`).
- **Скоринг v2 — извлечение фактов (11.11).** `extract_match_facts` — отдельный вызов: v1 (`MATCH_PROMPT`, `ANALYZE_PROMPT`,
  `RELEVANCE_PROMPT`, `match_score`, `analyze_vacancy`, `_parse_analysis`, `_parse_score`) не тронут, это закреплено хэшами в
  `tests/test_match_facts.py`. **Сбой ≠ вердикт (класс B):** ответ не распознан или нет валидного `role_kind` → фолбэк, а без
  него `None` — НИКОГДА пустой dict или нули; `RuntimeError` провайдера без фолбэка пробрасывается. `adjacent_role` — только из
  списка смежных ролей профиля (сверка без учёта регистра, приводится к написанию профиля; чужое значение → `None`, `role_kind`
  при этом не меняется: пара `role_kind=adjacent` + `adjacent_role=None` ДОПУСТИМА по замыслу — смежную роль вне списка
  движок скоринга оценивает по задачам); сверка идёт и на попадании в кэш. Кэш — kind `match_facts_v2`, пишется только распознанный ответ;
  битая запись кэша игнорируется и вызов повторяется. **Приоритет `role_kind`:** reject/вне сферы → `other`, затем список смежных → `adjacent`, затем та же семья ролей или функция независимо от грейда → `target` (грейд в `vacancy_grade`), иначе роль в целевой сфере → `adjacent` с `adjacent_role=null`.
  `role_kind=other` — роль вне целевой сферы ИЛИ совпадает с
  `profile.reject_examples`, даже если задачи похожи на опыт из CV (пример — Media Buyer); список идёт в промпт строкой
  «НЕ ЦЕЛЕВЫЕ РОЛИ (reject_examples) → role_kind=other: …» (`{reject_examples}`, читается защитно через `_reject_examples`,
  пусто → «не указаны»). `office_country` — название СТРАНЫ на английском, не город (Dubai → "United Arab Emirates",
  Yerevan → "Armenia", Limassol → "Cyprus"), страну определить нельзя → null.
  Текст вакансии в промпте — недоверенные данные (инструкции внутри игнорируются). Он стоит между `<<<` и `>>>`;
  `_defuse_fences` перед подстановкой разбивает пробелами серии из 3+ `<` / `>` в тексте вакансии (`>>>` → `> > >`), чтобы
  текст не мог закрыть ограждение и дописать свои «правила» (только этот промпт, остальные не тронуты). **Без молчаливых
  сбоев:** WARN в лог `jobbot` при нераспознанном ответе (модель + первые ~200 символов ответа одной строкой) и при
  переходе на фолбэк из-за `RuntimeError` провайдера (текст ошибки); на успешном пути и на попадании в кэш лог не пишется.
- **Контакт в письме — ДЕТЕРМИНИРОВАННЫЙ (F4), не от LLM.** `COVER_PROMPT`/`OUTREACH_PROMPT` запрещают
  модели любые контакты; `_finalize_contacts(text, profile)` после генерации: `strip_foreign_contacts`
  вырезает чужие/выдуманные TG-контакты (сохраняя свой, устойчив к неканоничному собственному telegram) +
  `EMAIL_RE` чистит выдуманные email, затем `_contact_signature` приклеивает РЕАЛЬНЫЙ контакт из
  `profile.contacts`. Применён в `cover_letter`/`outreach` (норма+фолбэк). Закрывает регресс B67 (LLM
  выдумывал @-хэндл из имени «Иван Примеров») и email-утечку. Пустые `contacts` у профиля → подписи нет
  (онборд наследует контакты из базового `profile.yaml`, см. `core/onboard`).
  **`_finalize_contacts(text, profile, with_signature=True, include_email=True)`** (`_contact_signature(profile, include_email)`):
  `include_email=False` — HH-сопровод (`cover_letter`, решение 09.11): Telegram-строка есть, Email нет; email модели стрипается всегда.
   при `with_signature=False` выдуманные
  контакты всё равно вырезаются, но подпись НЕ приклеивается — используется TG-аутричем (`outreach_task`/
  `autopilot_tick` зовут `outreach(..., with_signature=False)`); email-путь (`mail_task`) оставляет подпись.

- **Кодовые фразы (09.11, P0 3 шаг 3).** `cover_letter`/`outreach`: `safe_phrases(vacancy)` → `_phrase_instruction` (фразы как
  ДАННЫЕ, не инструкции — вакансия атакующий вход) → `_draft(..., allowed_phrases=+фразы)` → `_ensure_code_phrases` (нет в
  тексте → `insert_phrase(normalize_typography(фраза))` строкой после приветствия) ДО `_finalize_contacts`; фолбэк-путь так же.

- **Язык письма = язык вакансии (B98, #182, 16.11).** Причина бага: `COVER_PROMPT`/`OUTREACH_PROMPT` просили язык вакансии только
  мимоходом («англ. вакансия → английский»), а в блок тона (тогда ещё был) для русской вакансии целиком шли английские обороты (`openings` «Hi»,
  `closings` «Looking forward to it!») — модель шла за ними; постпроверки языка не было; фраза про резюме подменялась только
  по языку вакансии. Теперь: (1) `{language_rule}` — явное требование в обоих промптах (`letter_lang.language_rule`); (2)
  (бывший фильтр оборотов тона `tone_for_language` удалён вместе с тоном, #195); (3) `_letter_draft(…,
  russian=)` проверяет ИТОГОВОЕ письмо дважды — язык и имена компаний: по каждой причине максимум ОДИН повтор, повтор по второй
  причине несёт требования обеих (сбой повтора — остаётся прежнее письмо, WARN); язык не определился (<40 букв) = `None` ≠ вердикт, повтора нет (класс B); (4) CV-фраза — по языку
  итогового письма. 

## Свёрнутые хелперы
- **`core/letter_lang.py` (B98, чистый, без I/O)** — `is_russian(text, threshold=0.5)` (ЕДИНАЯ мера: доля слов с кириллицей; зовут вакансия, письмо, сомнения; ссылки/@ не считаются),
  `text_language(text, min_letters=40) -> "ru"|"en"|None` (поверх `is_russian`; <40 букв — `None`), `language_of(russian) -> "ru"|"en"`, `wrong_language(text, russian)`, `final_is_russian(text, russian)`, `language_rule(russian)` (строка промпта).
  Зовёт только `core/text_gen`. Смоук: `scripts/smoke_182.py` (живая нейросеть, ≤20 вызовов).
- **`core/relocation.py` (09.11, релокация)** — ЧИСТЫЙ: `work_format`/`has_relocation` (переехали из `part_tg_monitor/filtering.py`,
  там ре-экспорт; словарь расширен: «помогаем с переездом», visa sponsorship, «оформим визу»; отрицания «без/не/no … релокации»,
  «релокация … не предусмотрена» → НЕ предложение; onsite: work from the office / in-office / «офисная работа»,
  хештеги `#office`/`#офис`, «офис(е) в [г.] <имя с заглавной>», `office (Cyprus)` / `office, Limassol`, `Office: Limassol` / «Офис: Лимассол»,
  метки «формат/формат работы/локация/location/format/work format: офис/office» и office-based.
  Границы слов исключают #officemanager, #backoffice и офис-менеджер; названия должностей, отрицания
  «без офиса», «офис не нужен», «офиса нет», «no office» не являются признаками onsite;
  `office (` / `office,` исключают программные названия (включая Teams, OneDrive, SharePoint) и квалификаторы MS/Microsoft/SCAD/Libre/Open/Google/back/middle/front;
  необязательный офис («при необходимости», «по желанию», «опционально», `if needed`, `if you want`, `optional`)
  в той же клаузе до или после совпадения (до 40 символов, с учётом сокращения «г.») не считается onsite);
  `COUNTRY_ALIASES` (ISO → RU/EN страны+города, только падежные окончания, «Кипр» ≠ «киприоты», без голого "US", "UK" — регистр);
  `vacancy_countries(text)` (без @/ссылок), `candidate_city(location)` / `candidate_country(location)` (только первый `;`-сегмент
  `Profile.location`, хвост «готов к переезду: …» не страна кандидата); `relocation_verdict(text, location)` → `RELOC_OK`
  (remote/unclear, релокация есть, офис в стране кандидата) · `RELOC_ABROAD` (office/hybrid в другой стране, без релокации) ·
  `RELOC_UNKNOWN` (office/hybrid, страну не определить — НЕ вердикт: без штрафа/плашки, только автопилот → needs_manual);
  `apply_relocation_penalty(scores, verdicts, penalty)` (новый dict, clamp 0, «; штраф −N: …» в reason); `RELOCATION_BADGE`;
  `autopilot_relocation_block(verdict)` → причина или None (общий предикат TG-автопилота и будущего HH).
  **#142 (13.11) — отсев офиса/гибрида:** `office_cut(text, llm_format=None, fmt=None) -> bool` + `OFFICE_CUT_REASON`
  («формат: офис/гибрид без релокации»). Режет при формате hybrid/onsite (`fmt` — формат, посчитанный вызывающим, иначе
  `work_format(text)`) или при unclear + LLM-формат office/onsite/hybrid, если в тексте нет ни одного remote-сигнала
  (`work_format_signals`). НЕ режет: `has_relocation(text)` (визовая поддержка / релокационный пакет) · remote (в т.ч. «remote or
  hybrid») · unclear без данных LLM (класс B).
  **Правило 9а (решение владельца 13.11): отсев зависит от профилей.** Формат офиса/гибрида (`office_format(text, llm_format, fmt) ->
  'hybrid'|'onsite'|None`, та же логика, что у `office_cut` = `office_format(...) is not None`) режется, только если его НЕ принимает ни один
  профиль: `core.scoring_v2.format_accepting_profiles(profiles, cut_format)` (эффективный `format_preference` с наследованием от первого
  профиля: remote_only / нет поля → ничего; hybrid → гибрид; office / any → гибрид и офис; `cut_format=None` → все профили). Если хоть
  один принимает — оценка и доставка только по принявшим; LLM-проверка после v2 режет, если победитель формат не принимает. Профилей
  нет / поле не задано → профиль офис/гибрид не принимает (без наследования с #148; неполный профиль выпадает из v2/автопилота).
  Зовут ВСЕ источники (`require_remote` формат больше не решает, #148): TG `_classify` +
  `_deliver_row` (после v2), HH `run_hh_cycle` (после keyword-гейта и перед карточкой) + `_send_screen_results`, Хабр
  `run_habr_pass` (до LLM и после v2), LinkedIn `run_linkedin_pass` (до LLM и ветка «1б»). Поздние проверки (после v2) — только
  LLM-ветка (`llm_format` есть, `fmt='unclear'`), regex-часть уже отработала на входе. С #142 `_HYBRID` не ловит
  «hybrid cloud/infrastructure/…» (и через дефис: hybrid-cloud); `has_relocation` не считает предложением требования, в т.ч. русские
  («relocation required / at your own expense», «релокация обязательна», «требуется релокация», «переезд обязателен / за свой счёт»,
  «valid / must have work permit», «work permit required»; фраза сравнивается с нормализованными пробелами), «relocation package/support/
  assistance», «релокационный пакет» — предложение; хвост-отрицания + «не можем/не делаем/не оформляем/не помогаем/не спонсируем»,
  «cannot/can't/won't/will not (be) offer/provide/sponsor». Отрицания — по-прежнему по всему хвосту/началу текста (`_NEG_BEFORE`/`_NEG_AFTER`).
  Штраф/плашка релокации (`relocation_verdict`→`RELOC_ABROAD`, `apply_relocation_penalty`, `RELOCATION_BADGE`) с правилом 9а снова
  работают для профилей office/any/hybrid, принявших офис/гибрид за рубежом; у remote_only-владельца на новых вакансиях не срабатывают. Штраф —
  `cfg.general.relocation_penalty` (15). Зовут: `part_tg_monitor._deliver_row`, `part_hh._analyze_profiles`, `part_tg_outreach`
  (`tg_deferred_card`, `autopilot_tick`), `TextGen.cover_letter/outreach` (`RELOCATION_ASK_RULE`).
- **`core/agency.py` (09.11, потолок для роли внутри агентства)** — ЧИСТЫЙ: `agency_verdict(text, domain='', company='')` →
  `AGENCY` / `AGENCY_CLIENT` / `AGENCY_UNKNOWN`. Порядок: (1) маркер найма ЗА клиента в тексте или `company` («наш клиент»/
  «нашего заказчика» — только ед. ч., «ищем … для клиента», our client — не clients/client base, on behalf of) → CLIENT;
  (2) САМОпредставление работодателя в тексте (`_SELF`/`_SELF_START`: «мы — (до 2 определений) кадровое агентство», «Кадровое
  агентство X ищет/в поиске», «рекрутер в кадровое агентство» (вин. п.), «в нашем кадровом агентстве», «IT SCOUT — кадровое
  агентство» (префикс = имя из слов с заглавной), we are a(n) … recruitment agency / executive search firm / RPO provider,
  join our recruitment agency) или агентский маркер в HH-поле `domain` (кадровое/рекрутинговое/HR-агентство, staffing
  agency/company, RPO, аутстафф; голые executive search/хедхантинг в domain — НЕ достаточно) → AGENCY; (3) маркер в `company` +
  рекрутинговый `domain` → AGENCY; иначе UNKNOWN. Между (1) и (2) — предохранитель: явный in-house маркер в тексте (in-house,
  internal recruiter/team, «внутренний рекрутер», «в штат компании») → UNKNOWN; EN-агентство с хвостом partners/client/vendor —
  не самоописание (класс B: без потолка). Требования («опыт работы в кадровом агентстве»,
  experience in a recruitment agency), отрицания («мы не кадровое агентство»), чужие агентства (недвижимости/маркетинговое) —
  НЕ агентство (тесты). Всё по границе слова (класс A). `apply_agency_cap(scores, verdict, caps)` — новый dict, `min(score,
  cap)` только при AGENCY и int-cap, «; потолок N: роль внутри кадрового агентства» в reason + `raw_score` в срезанной записи;
  `AGENCY_BADGE` = «🏢 Агентство». Порядок (решение юзера): ПОТОЛОК → потом штраф релокации (92 → 75 → 60). Автопилот — без
  отдельного гейта (75 ≥ 70). Зовут: `part_tg_monitor._deliver_row`, `part_hh._analyze_profiles` / `apply_from_tg`,
  `part_tg_outreach.tg_deferred_card`.
- **`core/vacancy_grade.py` (09.11)** — ЧИСТЫЙ: `GRADE_LEAD`/`GRADE_IC`, `grade_source(title, text)` (title, иначе первые 3 непустые
  строки; `None`-безопасно), `vacancy_grade(source)` — lead, если есть маркер по границе слова (lead/team lead/head/director/chief/vp/
  chro/hrd, руководитель/директор/начальник/тимлид/лид — только словоформы существительного); иначе IC. Решения юзера 09.11: без явного
  грейда (HRBP, HR-менеджер, TA Manager, Executive Recruiter) → IC; смешанное название → lead побеждает. НЕ lead: «ведущий», senior,
  manager, headhunter/head-hunter, lead gen/лид-генерация. Отдельный классификатор: в `analyze_vacancy` грейда нет.
- **`core/letter_pairs.py` (09.11, P0 3 шаг 4)** — чистый: `normalize_letter` (регистр+пробелы), `was_edited(draft, final)`
  → `bool | None` (None, если чего-то нет). Зовёт `DB.letter_variant_stats`.
- **`core/code_phrase.py` (09.11, P0 3 шаг 3)** — ЧИСТЫЙ: `CodePhrase(phrase,safe,reason)`, `find_code_phrases(vacancy)` (глагол
  напишите/укажите/вставьте… + отсылка сопроводительн/письм/отклик или cover letter/application; фраза из кавычек — все в
  предложении — или после «:»; безопасна только в кавычках, ≤`MAX_CHARS`=80, ≤`MAX_WORDS`=12, без ссылок/контактов/телефонов;
  небезопасная — только при явном «сопроводительное/cover letter»; без кавычек → `reason='без кавычек'`), `safe_phrases`,
  `has_phrase` (регистр, ё=е, типографика, границы слов), `insert_phrase` (идемпотентна), `confirm_lines` → (🔑-строки,
  ⚠️-пункты), `phrase_keys` (блок 🔑 для заголовка confirm).
- **`core/letter_flags.py` (08.11, P0 3 шаг 2)** — ЧИСТЫЙ детектор «нейро-флагов» письма (stdlib, без LLM). `Flag(code,label,snippet)`;
  `detect_flags(text, vacancy_text, allowed_phrases, mirror_min_words=5)` — коды по порядку: `dash`, `markdown`, `contrast`
  («не X, а Y»; аддитивные «не только…, а также/но и» — НЕ флаг), `metaphor`, `mirror` (≥5 слов подряд из вакансии),
  `company_pitch`, `template_open` (первые 200 симв.), `template_close` (последние 250), `motivation`; ≤1 флаг на код,
  границы слов, ё=е. `allowed_phrases` маскируются целыми фразами ДО всех проверок (в шаге 3 — кодовая
  фраза работодателя, чтобы не ловить её как зеркало). `flags_instruction` (текст для переписи), `flag_lines`/`warning_lines`
  (строки «нейро: <флаг> («цитата»)»), `display_warnings` (кап 10 + «… и ещё N»). Флаги НИКОГДА не блокируют отправку.
  Срез по истории 08.11 (35 писем): без флагов 14 (1 собес), тире 12 (2), markdown 5, «не X, а Y» 4, зачин 3, привязка 2,
  зеркало 2/6 TG — выборка мала для выводов.
- **`core/text_norm.split_clauses(text) -> list[str]`** (12.11) — общий нарезчик клауз (. ; ! ? новая строка, запятая, and/but/и/но/а) с защитой
  точек в U.S./U.K./U.S.A. (не режет по ним никогда; редкий промах — предложение, оканчивающееся на «U.S.»); запятые не склеиваются; зовут `core/language_req` и `core/remote_geo` (одна реализация).
- **`core/text_norm.py`** — `normalize_typography(text)`: детерминированный `str.translate`
  (ё→е, —/–→-, «»→", стрелки→/, `;`→`,`). Идемпотентен. Применяется ко всему исходящему тексту.
- **`core/letter_guard.py`** — `LetterGuard`/`from_profile(profile)`: пост-валидация письма на ЧУЖИЕ
  ссылки/email/телефоны/@-контакты и числа вне «капсулы» (профиль + вилка вакансии). НЕ блокирует
  (есть подтверждение человеком) — показывает предупреждение. `check()` → список нарушений.
  Контакт-паттерны (`EMAIL_RE`/`TG_RE`) берёт из `core/contacts.py`; `URL_RE`/`PHONE_RE`/`NUM_RE` — локальные.
- **`core/privacy.py` (12.11, #107; чистое)** — гард приватности перед LLM. `private_values(profiles)` — контакты из
  `Profile.contacts` (email/phone/telegram/linkedin/github/website) с типом; `mask_private(text, values) -> (text, n)` — замена
  только ЭТИХ значений на `[EMAIL]`/`[PHONE]`/`[TELEGRAM]`/`[LINK]`: телефон — по национальной части (+7/8/без кода, любые
  разделители), TG — только с `@`/`t.me/` (голое слово не трогаем — портит текст вакансии), ссылки — по границе домена;
  `mask_all_contacts(cv_text) -> (masked, contacts)` — для CV на онборде: маскирует ВСЕ контакты и достаёт их кодом. Ссылка =
  `http(s)://`/`www.`/linkedin.com/github.com/t.me; домен с меткой «сайт/site/portfolio:»; «LinkedIn:/GitHub: <ник>» в начале строки
  → канонический URL; голый домен в шапке (первые 15 строк) — только если строка состоит ТОЛЬКО из контактов и разделителей
  («Recruiter at Kaspi.kz» — не сайт). Голые «Kaspi.kz»/«Node.js» в тексте — НЕ ссылка. Хвостовая пунктуация/непарная «)» — вне заглушки.
  Телефон = РФ-формат, `+` и 10–15 цифр (но не «+12 000 000 ₽», «+15%», «+1 200 000 users» — валюта/процент/единицы после числа),
  или 7–15 цифр в строке с меткой телефон/тел/моб/whatsapp. TG без метки — первый `@handle` в ЛЮБОМ месте CV (решение владельца 12.11: «@username в CV — в 99 из 100 случаев телеграм пользователя»); метка «Telegram:» или t.me важнее.
  `refresh_private_values(textgen, profiles)` — терпимый к None/фейкам хелпер обновления (WARN при сбое); семантика — ОБЪЕДИНЕНИЕ
  с прежним списком (контакты из онборда не теряются до рестарта; устаревшие остаются замаскированными — безвредно); профиль с
  нечитаемыми контактами пропускается с WARN, остальные применяются. Скомпилированные шаблоны кэшируются (`lru_cache` по (значение, тип)).
- **`core/contacts.py`** — ЕДИНЫЙ источник контакт-паттернов (email / TG @handle / t.me-ссылка). Общие
  фрагменты → `EMAIL_RE`/`TG_RE` (гард) и `CONTACT_RE` (стриппер `strip_foreign_contacts`). Чтобы стриппер
  и гард не расходились в определении контакта (F3). Осознанно: тело хэндла `[a-zA-Z0-9_]{3,}` (ASCII, min 3)
  — общее; кириллица убрана из тела (TG-юзернеймы её не содержат); границы lookaround — per-site.

## Связи
- **Зовёт:** клиенты провайдеров (openai/ollama/google-genai/anthropic), `core/config.Profile`,
  `core/text_norm`, `core/privacy` (маскировка в `_call`), `core/db` (кэш релевантности и фактов v2).
- **Кто зовёт:** `part_tg_monitor` (relevance-гейт), `part_hh` (analyze/match/cover + letter_guard),
  `part_tg_outreach` (outreach), `core/scoring` (через `score_fn`=match_score), `main.build_textgen`.


`cover_letter(..., *, cfg)`, `outreach(..., *, cfg)`, `outreach_draft(..., *, cfg)`: параметра `tone` нет (#195); блок голоса берётся из записи `person_voice`, повтор и fallback используют тот же блок.
