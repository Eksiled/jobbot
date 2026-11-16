# core/voice_learning — обучение на правках (#190 Ч3, 17.11)

## Назначение
Чистая модель «что человек систематически меняет в черновиках бота»: отбор действительно правленых пар, порог «раз в N
правок», курсор «уже разобрано», промпт для нейросети. Без I/O. Строки приходят из `Database.edited_letter_rows`, вызов LLM —
`TextGen.learn_voice_from_edits`, экран и запуск — `part_onboard/voice_learning_flow.py`. Разбор ответа и статусы правил —
`core/voice_rules` (переиспользуются, не дублируются).

## Публичные методы и зачем
- `EditedPair(profile_key, sent_at, draft, final)` — пара «черновик бота → отправлено».
- `edited_pairs(rows)` — строки `{profile_key, sent_at, bot_draft, final}` → только пары с `was_edited(...) is True`; без профиля/времени/
  текста — отбрасываются (профиль не додумываем).
- `new_pairs(pairs, cursor)` → пары ВСЕХ профилей новее одного курсора, старые первыми (#193: голос один на человека; порог `letters.voice_learn_every` (2) считает флоу по этому списку); `next_cursor(pairs)` — время отправки самой свежей пары.
- Курсор — один kv `voice_learn_cursor` (`person_voice.CURSOR_KEY`). Курсор двигается ТОЛЬКО после пригодного ответа
  нейросети (включая «правил нет»); сбой LLM → пары остаются неразобранными, повтор при следующей отправке (класс B).
- `build_prompt(pairs, known, …)` — инструкция + пары как данные + уже решённые правила (confirmed+rejected, не повторять).
  Контакты в парах маскируются `core.voice.mask_text` ДО облачной LLM; берутся `voice_learn_pairs_max` последних пар,
  каждый текст обрезан до `voice_learn_pair_chars`. `prompt_pairs` — замаскированные и обрезанные `{draft, sent}` для промпта; `texts_for_checks` — тексты пар для проверки «правило ≠ цитата».

- Экран: черновик `kind=edits` хранит `at`; неотвеченный дольше `letters.voice_draft_ttl_hours` (72) не блокирует новые (`voice_rules.draft_expired`, `voice_rules_flow.pending_draft`). Курсор двигается только после успешной доставки экрана.

## Инварианты
- Предлагается 0–`voice_learn_max_rules` (3) правил, формат и валидация — `voice_rules.parse_rules(..., min_valid=0, max_rules=…)`.
- Правка под конкретную вакансию/компанию — не правило (промпт); правило нужно подтвердить минимум двумя парами.
- Правила идут в письма только при сохранённой манере человека (`manner_block`); без манеры Ч3 предложений не делает.

## Связи
`core/letter_pairs.was_edited`, `core/voice.mask_text`, `core/voice_rules` ← модуль; потребители: `core/text_gen`
(`learn_voice_from_edits`), `part_onboard/voice_learning_flow`.

## Таблицы / хранение
kv: `voice_learn_cursor`, `voice_learn_nomanner_told`; сами правила — `voice_rules` записи `person_voice` (как в Ч2).
