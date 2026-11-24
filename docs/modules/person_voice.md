# core/person_voice — голос человека, один на установку (#193, 17.11)

## Назначение
Манера письма, её образцы и правила голоса принадлежат ЧЕЛОВЕКУ, а не профилю («1а», решение владельца 17.11: правила голоса
действуют во всех профилях сразу). Раньше (#190) всё это лежало в `profile.style` каждого профиля. Теперь — одна запись в БД
(`kv`, ключ `person_voice`): без миграции схемы, переживает рестарт и перезагрузку профилей, YAML профилей не пишется.
Параметры манеры меняются по одному (#194, `core/manner_edit.with_param`) без повторных образцов. Профильные `letter_samples` для генерации #298 хранятся отдельно в YAML профиля и в эту запись не входят; `letter_include_salary` удалён (#262). Модуль без Telegram и без файлов профилей.

## Публичные методы и зачем
- `load(db) -> dict` / `save(db, voice)` / `exists(db)` — чтение/запись записи `{"version": 1, "manner": {…поля + stats + updated_at},
  "voice_rules": [{text, status, at}], "samples": [str]}`. Нет/битая запись → `{}` (битая — WARN); запись «style-образная»: на ней
  без изменений работают `letter_manner.manner_from_style` и читатели `voice_rules` (`confirmed_texts`, `known_texts`, `rules_lines`, `with_decisions`).
- `update(db, change) -> dict | None` (#262) — прочитать → `change(voice)` → сохранить под одной блокировкой `_WRITE_LOCK` (RLock); `change` вернула `None` → запись не трогается. Все пути записи голоса (манера, правила, обучение на правках, наборы фраз `phrases`, перенос `migrate`) идут через неё — два параллельных изменения не затирают друг друга. Ключ `phrases` — наборы приветствий/завершений/шаблонов представления (`core/letter_phrases`, `part_onboard/phrase_offer_flow`).
- `samples(voice)` — замаскированные образцы шага манеры или `None`; `with_manner(voice, record, samples)` — новая манера, правила целы;
  `with_rule_decisions(voice, decisions, at)` — решения по правилам, манера целая.
- `plan_migration(styles, cursors) -> Plan` — чистый сбор из `{ключ профиля: style}`: профили с одинаковой манерой (все поля кроме
  `stats`/`updated_at`) — один `Candidate` (запись самой свежей, `source` — её профиль), разные — несколько (кандидаты свежие первыми);
  правила голоса всех профилей сливаются без дублей (одинаковые слова = одно правило; при споре побеждает более позднее решение,
  так что `rejected` не теряется). Битая манера пропускается с WARN.
- `merge_rules(styles)` — слияние правил голоса (см. выше); `build_voice(plan, chosen, samples_by_key)` — запись для выбранного кандидата; `common_cursor(old_cursors)` — самый старый из старых курсоров.
- `migrate(db, styles, chosen=None) -> (status, plan)` — разовый перенос: `exists` (запись есть — НИЧЕГО не трогает, идемпотентно),
  `nothing` (в профилях пусто), `conflict` (разные манеры и `chosen` не задан — не пишет, владельцу вопрос), `done`. При `done`:
  образцы из kv `manner_samples:<ключ>` (профиль-источник первым), курсор обучения = самый старый из `voice_learn_cursor:<ключ>`
  (ничего не пропустится) в `voice_learn_cursor`; старые per-profile kv-ключи удаляются; то же в состояниях `exists`/`nothing` (курсоры сворачиваются в общий, если его нет), но НЕ в `conflict` — до выбора выбранной манере ещё нужны образцы своего профиля.
- Константы: `KEY`, `CURSOR_KEY` (`voice_learn_cursor`), `TOLD_KEY` (`voice_learn_nomanner_told`).

## Инварианты
- Старые `style.manner`/`style.voice_rules` в YAML профилей после переноса НЕ переписываются и больше не читаются (данные не теряются, перенос
  обратим; чистка — отдельной задачей). Запись, однажды созданная, перенос больше не трогает: правки человека не затираются.
- Разные манеры молча не выбираются: до выбора кнопкой общей манеры нет (письма нейтральные).
- Сбой чтения ≠ «манеры нет»: битая запись логируется WARN.

## Связи
`core/letter_manner`, `core/voice_rules` ← модуль; потребители: `core/text_gen` (`TextGen._voice()` → `manner_block(voice)`,
`letter_variant(voice)`), `core/style_gate` (`voice_of`, `has_manner`), `part_onboard/manner_flow` (шаг, `migrate_voice` при
старте + кнопка выбора `omanner:cv:<i>:<тег>`), `voice_rules_flow`, `voice_learning_flow`; смоук `scripts/smoke_193.py`.

## Таблицы / хранение
`kv`: `person_voice` (запись), `voice_learn_cursor`, `voice_learn_nomanner_told`, `manner_draft`, `voice_rules_draft` (черновики шагов).
