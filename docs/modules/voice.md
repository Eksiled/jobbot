# core/voice.py + core/style_gate.py — проверка образцов манеры и правило 4б

## Назначение
`core/voice.py` — чистая проверка одного образца речи для шага манеры (`part_onboard/manner_flow.py`) и маскировка контактов.
Без Telethon, БД, aiogram и нейросети. **С 17.11 (#195) тон убран целиком**: слоты примеров, схема тона (`Tone`, `parse_tone`,
`approved_tone`, `style_record`…), проверка образца нейросетью и пробные письма удалены; остались манера (#190/#193/#194) и правила
голоса. `core/style_gate.py` — правило 4б: без сохранённой манеры ручной отклик предупреждает, живой автопилот не шлёт.

## Публичные имена `core/voice.py`
- `SampleInput(text, kind="text", forwarded=False)` — входящее сообщение (тип и признак пересылки определяет шаг манеры).
- `SampleLimits(max_chars, min_letter_share, duplicate_ratio, min_chars, min_words)` — пороги, все обязательные, без значений
  по умолчанию (значения — `Config.voice`, `VoiceCfg.sample_limits()`).
- `check_sample(sample, accepted, limits) -> Accepted | Reject` — проверки по порядку:
  1. `not_text` — не текст (голос, фото, стикер); 2. `forwarded` — пересланное (чужая речь); 3. `empty` — пусто;
  4. `has_link` — в образце есть ссылка (e-mail ссылкой не считается, в том числе со знаком препинания сразу после адреса);
  5. маскировка контактов во всём тексте (`core.privacy.mask_all_contacts` + свой шаблон телефонов), затем обрезка до `max_chars`
     по границе слова — это текст для хранения; длина, слова и доля букв (шаги 6–7) считаются по исходному тексту;
  6. `too_short` — меньше `min_chars` символов ИЛИ меньше `min_words` слов; 7. `few_letters` — доля букв ниже `min_letter_share`;
  8. `duplicate` — совпадает или похож (`difflib` без `autojunk`, порог `duplicate_ratio`) на уже принятый образец.
- `mask_text(text) -> str` — та же маскировка контактов и телефонов, без обрезки (для голоса/правил, `voice_learning`).
- `Accepted(text, truncated, masked)` — текст для хранения (обрезан, контакты замаскированы), флаг обрезки, число замаскированных.
- `Reject(code, reason)` — код отказа и текст для пользователя (на «ты»).
- `strip_json_fences(raw) -> str` — снять обёртку ```/```json вокруг JSON-ответа (зовёт `core/voice_rules.py`).

## Инварианты-грабли
- **Без хардкода под владельца:** пороги — только параметрами; в модуле нет значений по умолчанию.
- **Класс B:** кривой вход — явный отказ (`Reject`), не падение и не «прошёл»; кривые пороги — `ValueError`; нестроковый элемент
  в `accepted` → отказ `invalid_accepted`, а не пропуск проверки дублей.
- **Маскировка до обрезки:** иначе обрезка режет контакт пополам. Дубли сравниваются по замаскированному.
- **`autojunk=False` обязателен:** со значением по умолчанию `difflib` занижает сходство на строках от 200 символов.
- **Телефоны маскируются своим шаблоном поверх `mask_all_contacts`** (`core/privacy.py` не трогать): от 7 цифр подряд с
  разделителями; дата и сумма с разрядами («10 000 000») не маскируются.
- Ссылки ищутся общим `core.letter_guard.URL_RE`. Голый домен в другой зоне (`example.xyz`) ссылкой не считается.

## Поля конфига (`Config.voice`, `VoiceCfg`)
`min_chars` (200) · `min_words` (30) · `max_chars` (3000) · `min_letter_share` (0.5) · `duplicate_ratio` (0.85);
`VoiceCfg.sample_limits()` → `SampleLimits`. Секция `voice:` в `config/config.yaml`. Старые ключи (`slot_counts`, `english_min_level`,
`max_attempts`, `trial_letter_count`, `max_items`, `max_item_chars`, `instruction_words`) в старых конфигах игнорируются.
`profile.style.tone` / `approved_at` в YAML профилей — мусор (deprecated 2026-11-17): не читается и не переписывается.

## Связи
- **Зовёт:** `core.privacy.mask_all_contacts`, `core.letter_guard.URL_RE` / `PHONE_RE`, `core.contacts.EMAIL_RE`.
- **Кто зовёт:** `core/config.py` (`VoiceCfg.sample_limits`, лениво), `part_onboard/manner_flow.py` (`check_sample`, типы),
  `core/voice_rules.py` (`strip_json_fences`), `core/voice_learning.py` (`mask_text`). Тесты: `tests/test_voice.py`,
  `tests/test_voice_config_record.py`.

## Таблицы БД
Нет.

## `core/style_gate.py` — правило 4б (#150 К7г, 15.11; #195 — только манера)
Человек без манеры ищет и скорит как обычно; меняется только отклик. Манера ОДНА на человека (`core.person_voice`, #193).
- `voice_of(ctx)` — голос человека (`person_voice.load(ctx.db)`); `has_manner(ctx)` — есть валидная манера; `style_missing(ctx)` —
  нет манеры (профиль не участвует; `effective_tone` / `person_style_missing` удалены — #195).
- `ask(ctx) -> "go" | "manner" | "later" | "failed"` — предупреждение (`triage`, `WARNING_TEXT` «⚠️ Манера письма не настроена —
  письмо будет нейтральным, без твоего стиля. Настроить манеру?», заголовок «Манера письма»): «✍️ Настроить манеру» /
  «Всё равно откликнуться» / «⏭ Не сейчас». «Настроить манеру» запускает `manner_flow.start(ctx)` через опенер
  (`set_manner_opener`, ставит `manner_flow.register`; без опенера — сообщение с кнопкой `omanner:menu`), затем `MANNER_RETRY_TEXT`;
  не стартовало → `later`; ошибка → `failed` (WARN + сообщение, вызывающий останавливается как на `later`). Только из задач
  планировщика, не из хендлера сообщений. `core` не импортирует `part_onboard`.
- `manner_keyboard()` — кнопка «✍️ Настроить манеру» (`omanner:menu`); `AUTOPILOT_NOTICE_TEXT` «Автопилот не отправляет: манера
  письма не настроена.».
- **Где зовётся:** `part_tg_outreach.outreach_task` (после выбора профиля) и `mail_task`; `part_hh.runner.run_apply_dialog` (COVER, раз
  на профиль в диалоге; не-go → `ApplyDialogOutcome('style')`: цикл/`apply_single` идут дальше без смены статуса, `apply_from_tg`
  возвращает вакансию в `matched`; `run_hh_cycle` снимает отметку доставки — карточка придёт в следующем цикле);
  `part_tg_outreach.autopilot_tick` режим `on` — одна проверка `style_missing` до цикла по кандидатам: тик завершается (WARN раз за
  процесс, статусы не меняются) и раз в `tg_outreach.autopilot_style_notice_hours` (24), только когда есть кандидаты, владельцу
  уходит `AUTOPILOT_NOTICE_TEXT` + кнопка «✍️ Настроить манеру» (метка `kv tg_autopilot_style_notice`; сбой отправки — WARN, метка
  попытки `tg_autopilot_style_notice_try`, повтор не раньше чем через час). Режим `shadow` НЕ гейтится.
- Тесты: `tests/test_style_gate.py`; тесты с профилями без манеры явно подключают фикстуру `no_style_gate` (`tests/conftest.py`).
