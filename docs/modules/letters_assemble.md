# core/letter_pieces.py · core/letter_assemble.py · core/letter_checks.py — сборка и проверка писем v2 (#185, S1)

## Назначение
Часть нового модуля писем (`docs/letters-v2-plan.md`): письмо = набор кусков с автором (`code` | `llm`). Нейросеть пишет только
`hook`/`why_me`/`answers`; приветствие, кодовые фразы, формат/локацию, завершение и контакт собирает код, а готовое письмо
проверяет код. Чистые модули без I/O, LLM, БД и Telegram; включение — флаг `letters.engine` (`legacy` по умолчанию), пока
движок (S4) эти модули не зовёт. Старый `core/text_gen.py` не затронут.

## Методы и зачем
**`letter_pieces`** — `Piece(kind, text, author)`, `Letter(pieces, language, platform)`; `render(letter)` — абзацы через пустую
строку, пустые куски пропускаются; `letter_length(text)` — знаки БЕЗ переводов строк (лимит `letters.max_chars`);
`letter_to_json` / `letter_from_json` — хранение по кускам (для обучения на правках только `llm`-кусков, #115); битый JSON → `None`.

**`letter_assemble`**
- `greeting(now_local, language, cfg)` — RU «утро/день/вечер» по `letters.greeting.hours` (начало периода включительно; до
  `morning` — вечер), EN — `letters.greeting.en`. Время уже локальное (пояс `general.timezone` применяет вызывающий).
- `pick_closing(platform, language, key, cfg)` — набор `letters.closings[площадка][язык]`, индекс = sha256(`key`) → одна
  вакансия — одно завершение. Завершения с формой рода («Буду рад…», `gendered_forms`) — только при `gender == "male"` (female/neutral/None их не получают). Нет набора → `""`.
- `contact_line(platform, contacts)` — `telegram`/`email`/`phone` (первый непустой) только если площадка не `tg`, иначе `None`.
- `format_line(asks_format, asks_location, profile_scoring, *, language, cfg)` — только по запросу вакансии, значения — из
  `scoring.format_preference`/`location_country`, тексты — `letters.format_templates`/`format_names`; зарплаты нет; нет значения
  в профиле → не додумываем (`None`).
- `assemble(...)` → `Letter`; порядок: приветствие · кодовые фразы · ответы · зацепка · почему подхожу · формат · завершение ·
  контакт. Из `llm_parts` берутся только `answers`/`hook`/`why_me`.

**`letter_checks`** — `Issue(code, label, snippet, blocking, piece)`; `profile_numbers(profile)` — числа из фактических полей
профиля (`FACT_FIELDS`: headline, summary, skills, metrics, experience, education, languages, domains, seniority; зарплата и
примеры вакансий — нет); `check_letter(...)` → блокирующие, затем предупреждения.
- Блокирующие: `number_not_in_profile` (нормализация «86%»/«86 %»/«6 лет»/«1,5») · `too_long` · `banned_phrase`
  (`banned_phrases` + `extra_ban`, нормализация ё/регистр/тире, по границе слова) · `gap_admission` (`gap_patterns`) · `gender`
  (RU, при `gender` None/neutral; `gendered_forms`) · `wrong_language` (`core.letter_lang.wrong_language`, язык — по вакансии) ·
  `flag_<code>` штампов `core.letter_flags` (contrast, metaphor, company_pitch, template_open/close, motivation, markdown, mirror).
- Предупреждения: `dash` · `bureaucratese` · `number_word` (`numbers_as_words`) · `repeat_same_company` (`repeat_min_words` слов
  подряд общих с письмом той же компании).

## Инварианты
- Содержательные проверки — только по кускам `llm`; куски `code` (приветствие, завершение, контакт, кодовые фразы из вакансии)
  не ловятся; кодовые фразы подаются в `detect_flags` как разрешённые. Длина и язык — по всему письму.
- Класс B: битая регулярка `gap_patterns` пропускается с WARN; язык не определился (мало букв) — не «неверный язык».
- Все тексты, часы, наборы и пороги — из `LettersCfg`; в коде нет ни одной фразы письма под конкретного пользователя.
- `letter_length` не считает переводы строк: 600 знаков + абзацные разрывы проходят при `max_chars=600`.

## Связи
`core/config.py` (`LettersCfg`) · `core/letter_flags.py` (`detect_flags`) · `core/letter_lang.py` (`is_russian`, `wrong_language`).
Потребители позже: `core/letter_engine.py` (S4). Нейросеть и БД не вызываются.

## Таблицы
Нет (JSON письма хранит S4).
