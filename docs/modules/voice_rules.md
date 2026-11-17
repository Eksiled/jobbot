# core/voice_rules — правила голоса (#190 Ч2, 17.11)

## Назначение
Чистая модель «3–6 коротких правил, как человек пишет»: промпт для нейросети, строгий разбор ответа, хранение статусов в
ключе `voice_rules` записи голоса человека (`core.person_voice`, #193 — общие для всех профилей), черновик подтверждения. Без I/O. Вызов LLM — `TextGen.extract_voice_rules`, кнопки —
`part_onboard/voice_rules_flow.py`. Метод — как у скилла `setup-writing-style` (образцы → признаки → профиль голоса), но
промпт для DeepSeek: правила наблюдаемы в образцах, без биографии, без дословных цитат.

## Публичные методы и зачем
- `VoiceRule(text, status, at)` — одно правило из `style.voice_rules`.
- `build_prompt(samples, known, *, max_chars, manner_lines="")` — инструкция + образцы как данные + список уже решённых правил (не предлагать). `manner_lines` (#252) — параметры манеры человека словами (`letter_manner.manner_rules`): модель видит, что уже задано, и ей запрещено предлагать правила про эти измерения; без параметров — тот же запрет без значений. Правила — только про лексику, обороты, построение и порядок мысли.
- `touches_manner_dimension(text, cfg)` (#252) — измерение манеры (`capitals`/`address`/`informality`/`punctuation`/`emoji`/`length`/`gender`), которого касается текст правила, или `None`. Маркеры — `letters.voice_rules_dimension_markers` (узкие пары слов, не корни: «обращай внимание», «короткие абзацы» — лексика; «короткие фразы», «на ты», «точку в конце» — измерения; regex без учёта регистра, по границе слова; ключ отсутствует — проверка выключена, не константа).
- `parse_rules(raw, samples, known, cfg)` — ответ LLM (JSON `{"rules":[…]}` или список, с ```-обёрткой) → новые тексты.
  Отбрасывает отдельные правила: касается измерения манеры (`touches_manner_dimension`, #252 — дубль параметра или противоречие ему и статистике образцов), не строка, длина вне `voice_rule_min/max_chars`, переносы/разметка/контакты/ссылки, ≥
  `voice_rules_copy_words` слов подряд из образца, дубль (доля общих слов ≥ `voice_rules_dup_ratio`) раньше принятого. Валидных меньше
  `voice_rules_min` или не JSON → `None` (сбой, повторить); валидные, но все уже в `known` → `[]`; не больше `voice_rules_max`.
  Kwargs `min_valid`/`max_rules` (Ч3: `min_valid=0` — «правил нет» валидный ответ). `draft_expired(draft, ttl_hours)`, поле черновика `at`. Черновик имеет `kind`: `samples` (Ч2) / `edits` (Ч3, без «🔁»).
- `voice_rules_from_style` / `confirmed_texts` / `known_texts` / `rules_lines` — чтение `voice_rules` из style-образного dict (запись `person_voice`) (битые элементы пропускаются).
- `with_decisions(style, [(текст, status)], at)` — новое значение `voice_rules`; тот же текст (по словам) обновляется, не дублируется.
- `new_draft(run, rules, kind, at)` (без профиля, #193) / `check_draft` / `toggle` / `draft_decisions` — черновик экрана подтверждения (включено → `confirmed`, выключено → `rejected`).

## Инварианты
- Сбой LLM ≠ «правил нет» (`None` против `[]`). В письма идут только `confirmed`; `rejected` и `confirmed` больше не предлагаются.
- #252: правило голоса не касается измерений, которыми владеют параметры манеры (заглавные, обращение, формальность, пунктуация, эмодзи, длина, род); отсев — кодом в `parse_rules` (и для Ч2, и для Ч3), до показа человеку. Противоречие параметрам — частный случай «касается»: отдельной проверки по `sample_stats` нет.
- Формат `{text, status, at}` рассчитан на Ч3 (обучение на правках дописывает туда же). Пороги — `letters.voice_*` в конфиге.

## Связи
`core/voice.strip_json_fences`, `core/contacts` ← модуль; потребители: `core/text_gen` (`manner_block`, `extract_voice_rules`),
`part_onboard/voice_rules_flow`, `scripts/smoke_190.py` (`check_190_voice`).

## Таблицы / хранение
`voice_rules` в записи `person_voice` (kv): список `{text, status: confirmed|rejected, at: ISO-8601}`. Черновик — `kv` `voice_rules_draft`.
