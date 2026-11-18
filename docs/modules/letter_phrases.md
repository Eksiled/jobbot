# core/letter_phrases.py — правки человека в кодовых частях письма (#262, решения 22–24а)

## Назначение
Чистый домен: из пары «черновик бота — отправленное» выделить правки приветствия / завершения / формулировки представления и превратить их в наборы установки (`voice["phrases"]`). Правки абзацев-доказательств остаются обычным обучением голосу (`voice_learning`); кодовые части ему не отдаются.

## Методы
- `paragraphs(text)`, `is_code_line`, `is_constructor_shape(blocks)` — разбор письма на блоки, узнавание кодовых строк (формат/локация, «резюме во вложении», подпись).
- `learnable(text)` — письмо без кодовых частей (его можно отдавать `voice_learning`).
- `edge_edits(draft, final)` → `[Edit]` для приветствия/завершения; `intro_edit(draft, final, facts)` — правка формулировки представления шаблоном с плейсхолдерами `{name} {specialty} {years} {title}`; правка ФАКТА (имя, должность, срок, вакансия) шаблоном не становится.
- `sets_of(voice)`, `effective(kind, lang, voice, cfg)`, `is_known(edit, voice, cfg)` — наборы установки поверх конфига.
- `with_edit(voice, edit, mode, cfg)` — новый голос с правкой: «добавить в набор» или «заменить все».
- `apply_sets(cfg, voice)` — `BuilderConfig` с наборами установки (зовёт `letter_gen.generate`).

## Инварианты
- Лимиты слов: приветствие ≤8, завершение ≤30, представление ≤60.
- Пусто в `voice["phrases"]` → наборы конфига `letters.builder`.
- Без I/O и без текстов письма в логах.

## Связи
`core/letter_build.BuilderConfig`; зовут `core/letter_gen.py` и `part_onboard/phrase_offer_flow.py`.

## Таблицы
Нет (хранится в записи `person_voice`, ключ `phrases`).
