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
  - **Письма (#262, 18.11, письмо-конструктор).** `cover_letter_draft(text, profile, title='', *, cfg, cv_texts=None, match_score=None) -> LetterDraft(text, low_facts, weak_cv, report)` (HH; `cover_letter` = только `.text`) и
    `outreach_draft(text, profile, with_signature=True, title='', has_cv=True, *, doubts=None, cfg, cv_texts=None, match_score=None) -> OutreachDraft(...)` (TG и email-черновик; `outreach` = `.text`).
    `_letter(...)` — единая сборка: что сказать решает код (`core/letter_build.py`: строки CV, число доказательств по силе совпадения, блоки, проверки), нейросеть — через `core/letter_gen.generate` (выбор строк под задачи вакансии, перефраз ОДНОЙ строки, судья смысла). `cv_texts` — `core/letter_cv.cv_texts` (CV по языку письма); потолок доказательств — длина манеры (`manner_from_style(voice)[0].length`); наборы приветствий/завершений/представления установки — `voice['phrases']` (`core/letter_phrases`). Нет принятой строки → `low_facts=True` (автопилот/тень TG не шлют).
    **Кодовые строки:** `_code_lines(profile, text, russian=, cfg)` (место — `_where(profile, russian)`: только готовая фраза профиля `location_phrase_ru/en`; нет её — строки о месте и вопроса о релокации нет, #160; вердикт релокации — по `scoring.location_country`) — вопрос о релокации (вакансия офис/гибрид в другой стране) или строки формата/локации для удалёнки (`scoring.format_preference=remote_only`, русские письма); TG-аутрич добавляет `cv_line(has_cv, russian)`; всё абзацами перед завершением (`extras`). Далее `_ensure_code_phrases`, `_finalize_contacts` (F4), `normalize_typography`. Фолбэк (`self.fallback`) — при `RuntimeError` основной модели. `letter_variant()` = `builder`. З/п в письмах нет.
    Связи: `letter_gen` (вызовы нейросети) → `letter_build` (чистый домен) → `letter_cv` (файлы CV) → `letter_phrases` (наборы установки); см. их модуль-доки.
  - `recruiter_doubts(text, profile, *, cfg=None)` (#253, после #262): сомнения рекрутёра для карточки TG (в письмо не идут); профиль без ожиданий по з/п (`_profile_without_salary`), `drop_salary_doubts(doubts, markers)` отбрасывает сомнения про деньги всегда (regex `letters.salary_markers`).
  - `warmup()` / `unload()` — Ollama: загрузка/выгрузка модели из VRAM (keep_alive).
- `cover_gap_warning(text) -> bool` (08.11) — ТОЛЬКО пробелы/оправдания («нет опыта», «наверстаю», «то есть я», «иными
  словами»…), без противопоставлений (их ведёт `core/letter_flags`, код `contrast`). Его зовут `_draft` и confirm-предупреждения.
- **Блок голоса в промпте (с #195, 17.11, тон убран; раньше — тон 14.11 К7б, манера #190):** в `{manner}` промптов
  промпта перефраза письма-конструктора (#262) идёт `voice_block(voice, *, russian, with_closing=False)` = `manner_block(...)` или, если манеры нет,
  `neutral_block(...)`. Удалено: `tone_rules`, `profile_tone`, `letter_allowed_phrases`, параметр `tone=` у `cover_letter`/`outreach`/
  `outreach_draft`, `_cover_with_tone`, `tone_for_language`, шаг «стиль писем» (`check_style_sample`,
  `infer_tone`, `trial_letters`, `trial_vacancy`, `STYLE_*_PROMPT`, `StyleUnavailable`/`StyleDataError`). `profile.style.tone` в YAML — мусор: не читается.
  - **Имя кандидата не в начале письма (B100 / #258):** `render_profile_for_letter` не отдаёт модели строку «Имя:»; `core/letter_name.name_in_opening(text, profile.name)` (слова имени — `name_tokens`, начало письма — `opening_of`; ≥ 2 слов имени подряд в начале; одно слово = тёзка-адресат не считается) входит в `leaks` конструктора #262.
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
- `render_profile(profile, *, include_salary=True, country_names=None, country_groups=None)` / `render_profile_short` / `_matching_fields` — профиль → текст для промпта
  (#160: «Страна проживания» из `scoring.location_country` и «Готов к переезду: …» из `scoring.relocation_ready` (нет списка / `False` — строки нет; группа без русского названия из `cfg.scoring_v2.country_groups` раскрывается в страны, дубли убираются) —
  названия по-русски через `country_names` = `cfg.onboard_form.country_names_ru` без учёта регистра (`build_textgen(..., country_names_ru=, country_groups=)` → `TextGen`, и у фолбэка; не-словарь → `{}`; в `TextGen` — один хелпер `_render_profile`; нет в таблице — как в профиле), «Ожидания по зарплате» из планок `scoring.salary_expectations` —
  `include_salary=False` для сомнений рекрутёра и `letter_guard`; грейд промпта `{seniority}` — подписи `scoring.grade`).

- **`classify_short(prompt, max_tokens=20) -> str` (07.11)** — короткая классификация на `relevance_model`,
  temperature 0, фолбэк на `fallback` при `RuntimeError`; БЕЗ `llm_cache` (приватный текст ЛС). Зовёт трекер TG-ответов.

- **`set_private_values(values)` (12.11, #107)** — список контактов владельца (из `core.privacy.private_values`), которые
  `_call` маскирует перед ОБЛАЧНЫМ провайдером (deepseek/gemini/anthropic; ollama локальная — без маскировки). Дедуп,
  пробрасывается в `fallback`. Нашли контакт → WARN с числом замен (без значений). Заполняет `build_textgen(..., profiles=)`;
  обновляют `config.reload_profiles(app, textgen)` и сохранение профиля в онборде через `TextGen.refresh_private_values(profiles)` (объединение). Чужие контакты (рекрутёров в вакансиях) НЕ трогаются.

  - `recruiter_doubts(vacancy_text, profile, *, cfg=None) -> list[(doubt, answer)]` — отдельный дешёвый вызов `relevance_model` (`OUTREACH_DOUBTS_PROMPT`,
    JSON до 3 пунктов: что засомневается рекрутёр за 6 секунд → факт профиля, снимающий сомнение, или пусто). Сбой/кривой JSON → `[]` +
    WARN только с этапом и типом исключения (без текста — класс B, черновик всё равно пишется). Кэш в памяти экземпляра (LRU 64) по хэшу
    (модель, профиль, вакансия); неудачи не кэшируются.
    **Русский язык сомнений (13.11, #138, вариант 3а):** `is_russian(text, DOUBT_RUSSIAN_SHARE)` (B98: одна мера вместо `_is_russian`) — по СЛОВАМ: кириллических слов ≥1/3 (латинские названия продуктов не мешают); есть сомнение не по-русски → ОДИН
    повторный вызов с припиской «doubt — на русском»; во втором ответе нерусские сомнения выкидываются (WARN `dropped N`), русские остаются;
    сбой повтора → русские из первого ответа (WARN), такой результат НЕ кэшируется. `answer` не проверяется (язык вакансии). Парсинг — `_parse_recruiter_doubts(raw)`.
  - **Без названий компаний из CV в письмах (#129, 13.11; после #262 — маска + проверка).** `_letter` передаёт в `letter_gen.generate` ОБЯЗАТЕЛЬНЫЕ `mask` (`_replace_company_names`: строки CV для выбора/перефраза/судьи без названий работодателей, тип продукта `company_product_type`, не понять → «прошлое место») и `leaks` (`letter_company_leaks(text, profile)` + имя кандидата `name_in_opening`). Запрещённые имена — `profile_company_names(profile)`: основное имя без юрформ + имена в скобках с заглавной; короткие (<3), числовые и общие (it/hr/ai/team/фриланс…) пропускаются; матч по границе слов, регистр первой буквы строгий (`Wise` ≠ «a wise choice»), у кириллического последнего слова допустимо окончание до 3 букв. Абзац с утечкой отклоняется конструктором; `OutreachDraft.company_leak` / `company_leak_warning(names)` («⚠️ В письме осталось название компании…») остаются для ручных путей, автопилот TG такой черновик не шлёт.
  - `outreach_draft(..., has_cv=True, *, doubts=None, cfg, cv_texts=None, match_score=None) -> OutreachDraft(text, doubts, company_leak, low_facts, weak_cv, report)`; `outreach(...)` — обёртка, возвращает `.text`. `doubts` — только карточке владельца, в письмо не идут. Вопрос о релокации (`RELOC_ABROAD`) и строки формата/локации — кодом, `_code_lines`. Фолбэк получает те же аргументы; `match_score` (#264) — общий мэтч карточки, по нему считается число фактов (нет — по оценке конструктора; HH — `_chosen_match`: оценка выбранного профиля из `match_scores` вакансии, нет — не передаётся; TG — `_card_match`: оценка выбранного профиля → общий `match_score`); `recruiter_doubts` зовётся один раз.

## Инварианты-грабли
- **Текст вакансии = атакующий вход (промпт-инъекция)** → письма проходят `letter_guard` (ниже).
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
- **Контакт в письме — ДЕТЕРМИНИРОВАННЫЙ (F4), не от LLM.** Нейросеть пишет только абзацы-доказательства; контакты в них не попадают;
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

- **Кодовые фразы вакансии (09.11).** `safe_phrases(vacancy)` → после сборки письма `_ensure_code_phrases` (фразы нет в тексте → `insert_phrase(normalize_typography(фраза))` строкой после приветствия) ДО `_finalize_contacts`.
- **Язык письма = язык вакансии (B98, #182).** `core/letter_lang.is_russian` решает язык по вакансии; конструктор (`letter_gen`/`letter_build`) собирает ВСЕ блоки и берёт CV на этом языке, так что постпроверки языка письма нет (по построению).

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
  `vacancy_countries(text)` (без @/ссылок), `candidate_city(location)` / `candidate_country(location)` (только первый `;`-сегмент; с #160 вызывающие передают
  страну анкеты `scoring_v2.profile_country(profile)`); `relocation_verdict(text, location)` → `RELOC_OK`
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


`cover_letter(..., *, cfg)`, `cover_letter_draft`, `outreach(..., *, cfg)`, `outreach_draft(..., *, cfg)`: параметра `tone` нет (#195); блок голоса берётся из записи `person_voice`.
