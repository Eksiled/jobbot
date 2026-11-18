# part_onboard/phrase_offer_flow.py — предложение сохранить правку письма (#262, решения 23–24а)

## Назначение
После отправки письма-конструктора сверяет черновик бота с ушедшим текстом. Поправлено приветствие / завершение / формулировка представления → владельцу сообщение с кнопками «добавить в набор» / «заменить все»; поправлен факт представления → подсказка без шаблона.

## Методы
- Тексты — `TEXTS` (решения 32б/33б): «Запомнить эту формулировку?» + «➕ Как ещё один вариант» · «🔁 Вместо всех прежних» · «✖ Не запоминать»; правка факта — «Это правка фактов, а не формулировки…».
- `plan(draft, final, profile, voice, cfg)` → `(правки, подсказка_факта)` — чистая часть поверх `letter_phrases`.
- `schedule(ctx, draft, final, profile_key)` — ставит фоновую задачу (из `part_hh/runner.py` и `part_tg_outreach._deliver`); не из обработчика сообщений, `confirm()` не ждём.
- `offer(ctx, draft, final, profile_key)` — шлёт сообщение с кнопками `ophr:`; предложение хранится под ключом `phrase_offer:<id>`.
- `on_callback(ctx, cb)` / `register(ctx)` — колбэки `ophr:` пишут набор в `person_voice` (ключ `phrases`).
- `offer_text`, `offer_markup`, `intro_facts`, `TEXTS`, `KIND_NAMES` — тексты и клавиатура.

## Инварианты
- Тексты письма в лог не пишутся.
- Уже известная правка (`letter_phrases.is_known`) не предлагается повторно.
- Рестарт рвёт открытые предложения: кнопки старого процесса мертвы.

## Связи
`core/letter_phrases.py`, `core/person_voice.py`, `core/config.LettersBuilderCfg`; зовут `part_hh/runner.py`, `part_tg_outreach/__init__.py`.

## Таблицы
KV-хранилище настроек (`phrase_offer:<id>` → JSON {kind, lang, text}); голос — запись `person_voice`.
