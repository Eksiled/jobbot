# core/letter_manner — манера письма (#185, S3, 16.11)

## Назначение
Чистая модель «как человек пишет»: анкета кнопками → `Manner`, статистика пунктуации/орфографии образцов → 3–6 коротких
правил для нейросети (LLM-2, см. `docs/letters-v2-plan.md`). Решения владельца: списки «вырванных фраз» не работают —
голос = пунктуация и построение предложений; образцы с признаками ИИ отклоняются; доступ к чатам не просим; пробные
письма на выбор не делаем; род из образцов, неясно → `None` (нейтрально); начало и конец письма всегда формальные.
Модуль без I/O. Шаг в боте — `part_onboard/manner_flow.py` (раздел в `part_onboard.md`).

## Публичные методы и зачем
- `core/manner_edit` (#194, чистый): `describe` (значения словами), `current_value`/`value_label` (хранимое значение → id варианта/подпись), `is_valid` (допустимо ли значение), `options`/`question_text`, `with_param(voice, param, value, at)` — смена одного параметра записи голоса (род: male/female/none→`None`), `is_valid_record`, `rules_text(voice)` (#252: подтверждённые правила голоса списком под параметрами на том же экране; нет правил — подсказка). Строка «)» на экране показывается только при `stats.paren_end` > 0 или значении «да» (иначе вопрос не задавали). Экран — `part_onboard/manner_flow.py`.; #256: `numbers_button_text(mode)` («📊 Цифры в письмах: рассказ/цифры» — значение на кнопке), `other_numbers_mode(mode)` (на что переключает нажатие), `NUMBERS_NOTE` (подсказка на экране); сам режим хранит `person_voice.numbers_mode`, смена без повторных образцов, не трогает манеру
- `Manner` — `capitals` (upper/lower/mixed), `emoji` (none/rare/often), `paren_smiley` (bool; вопрос «)» — не в `QUESTIONS`, а `PAREN_QUESTION`: задаётся ПОСЛЕ образцов и только если в них есть фраза, оканчивающаяся на «)» — `paren_counts`/`paren_question_text(samples, language)` дают «в конце N из M фраз»; иначе молча «нет», #252; `ALL_QUESTIONS` = все шесть в порядке экрана), `length` (short/medium/long),
  `address` (ty/vy/mixed), `informality` (formal/light/casual), `gender` (male/female/None).
- `Question` / `QUESTIONS` — 6 вопросов (id, текст, варианты `(value, подпись кнопки)`), данные легко менять; `CHOICES` —
  единственная таблица допустимых значений (`parse_answers`, `manner_from_dict`, `manner_state` берут её).
- `parse_answers(answers)` — ответы → `Manner`; не хватает/неизвестное значение → `None` (неполная анкета, не вердикт).
- `manner_to_dict` / `manner_from_dict` — вид манеры в записи голоса (`core.person_voice`; до #193 — `style.manner` профиля); обратное строгое (плохое значение → `None`,
  лишние ключи вроде `stats` игнорируются).
- `sample_stats(samples)` — доли 0..1 по фразам: `capital_start`, `paren_end` («)» в конце), `emoji`, `long_dash` (— и –),
  `hyphen_dash` (« - »), `ellipsis`, `exclaim`, `period_end`; `words_avg`, `phrases` (число), `comma_chto` (доля запятых
  перед «что/чтобы», только если они встретились не в начале фразы и не внутри составного союза «потому что / для того чтобы / так что»). Пусто → `{}`.
- `ai_like_flags(sample, cfg)` — все признаки ИИ: `core.letter_flags.detect_flags` (длинное тире, «не X, а Y», штампы, метафоры,
  markdown…) + `bureaucratese` (канцелярит по границе слова) + `perfect_punct` (≥2 фраз, длина/слов не меньше порогов, все с
  заглавной и точкой/!/?, без «)», многоточий, эмодзи, двойных пробелов). `is_ai_like(flags, cfg)` — вердикт: отклонять, только
  если сработало ≥ `manner_ai_min_flags` РАЗНЫХ признаков (живая речь часто ловит один). `ai_reject_text(flags)` — объяснение
  по названиям признаков, без цитирования.
  `cfg` — секция `letters`: `bureaucratese`, `manner_perfect_min_chars`, `manner_perfect_min_words`, `manner_ai_min_flags`
  (ключи заводит S1). Нет ключа → проверка выключена (min_flags — хватит одного признака); скрытых констант нет.
- `infer_gender(samples)` — только глагол прошедшего времени после «я» (с редкими наречиями): «я сделал/сделала»; окончания
  -ол/-эл (угол, стол) и несколько существительных на -ал (зал, вокзал…) не считаются; «(а)», прилагательные («рад»), EN,
  отсутствие или конфликт форм → `None`.
- `manner_from_style(style)` — style-образный dict (запись `person_voice`) → `(Manner, stats)` ключа `manner` (stats — только числа) или `None`.
  Потребитель — `core.text_gen.manner_block` (старый модуль писем, #190 Ч1) и `style_gate.has_manner`.
- `manner_rules(manner, stats, language, *, edges=True)` — `edges=False` убирает первое правило «приветствие ставит код»: у старого
  модуля такого кода нет, приветствие/закрытие описывает его промпт. — строки «- …»: (1) начало/конец формальные, манера — только середина; (2) заглавные /
  эмодзи / «)» (при `capitals=mixed` решает `capital_start` ≥0.8 / ≤0.2); (3) длина фраз (+среднее слов при ≥3 фраз);
  (4) обращение + тон (RU) / тон (EN); (5) пунктуация из статистики (тире, многоточия, «!», точка, запятая перед «что»);
  (6) род. Текст правил из шаблонов, фразы пользователя в него не попадают. `language="en"` — правила по-английски, без
  «ты/вы», «что» и рода.

## Инварианты
- Класс A: «что/чтобы», «я …л/ла», канцелярит — по границе слова; `None`/неясно ≠ вердикт «нейтральный» пользователя.
- Образцы приходят уже замаскированными (`core.voice.check_sample`); статистика не хранит текст.
- Пороги `perfect_punct`, `manner_ai_min_flags`, список канцелярита — из `cfg` (секция `letters`), в модуле констант нет.
  Вписаны руками: дрейф-скрипт их не видит.

## Связи
`core/letter_flags` (признаки ИИ) ← модуль; `core/text_gen.manner_block` (старый модуль, #190), `core/style_gate` (`has_manner`); `core/voice` (проверка образцов) — во flow; потребители: `part_onboard/manner_flow`,
S4 `letter_engine` (`manner_rules` в промпт LLM-2, `manner.gender` в `letter_checks`).

## Таблицы / хранение
Манера — ОДНА на человека (#193): ключ `manner` записи `person_voice` (kv): `manner_to_dict(...)` + `stats` + `updated_at`; образцы (замаскированные) — там же,
ключ `samples` (`docs/modules/person_voice.md`); черновик шага — `kv` `manner_draft`.
