# core/text_gen.py — генерация текста (LLM) + хелперы text_norm/letter_guard

## Назначение
Единая LLM-обёртка для всех частей: анализ/релевантность/скор вакансии + генерация сопроводительных
и аутрича по стилевым правилам ТЗ. Провайдер и модели — из `config.models`; абстрагированы так, что
**вся генерация завязана на МЕТОДЫ `TextGen`, а не на провайдера** (`_call` диспетчеризует).

## Публичное API
- `build_textgen(models_cfg, settings, db, log) -> TextGen | None` — фабрика. `None` при отсутствии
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
  - `cover_letter(text, profile)` / `outreach(text, profile, with_signature=True)` — генерация на
    ЯЗЫКЕ ВАКАНСИИ. `with_signature=False` (TG-ЛС) не клеит подпись-контакт (пишем с того же аккаунта);
    флаг пробрасывается в `_finalize_contacts` И в fallback.
  - `warmup()` / `unload()` — Ollama: загрузка/выгрузка модели из VRAM (keep_alive).
- `cover_style_warning(text) -> bool` — детектор ИИ-штампов/оправдательных перефраз/«нет опыта…
  наверстаю» по границам слов (RU+EN). Используется и частями (пометка владельцу «проверь стиль»).
- `render_profile` / `render_profile_short` / `_matching_fields` — профиль → текст для промпта.

- **`classify_short(prompt, max_tokens=20) -> str` (07.11)** — короткая классификация на `relevance_model`,
  temperature 0, фолбэк на `fallback` при `RuntimeError`; БЕЗ `llm_cache` (приватный текст ЛС). Зовёт трекер TG-ответов.

## Инварианты-грабли
- **Одно утверждение = одно место работы (08.11, P0 3 шаг 1).** Правило в `_STYLE_RULES` (общее для `COVER_PROMPT`
  и `OUTREACH_PROMPT`): факт привязан к своей компании из блоков «Опыт»/«Достижения», опыт разных компаний не
  склеивается, тип бизнеса/продукт одной компании не переносится на другую. Работает только если в профиле есть
  `metrics`/`experience` (онбординг их теперь извлекает, см. `part_onboard`).
- **Текст вакансии = атакующий вход (промпт-инъекция)** → письма проходят `letter_guard` (ниже).
- **`_draft` — один авторетрай при стилевом флаге + нормализация.** `_call(gen)` → если
  `cover_style_warning` → догенерация с корректирующей инструкцией → `normalize_typography`. Применён
  к `cover_letter` И `outreach`; fallback-пути тоже нормализуются.
- **Фолбэк ловит только `RuntimeError`** (обёрнутый сбой провайдера) → переключение на Ollama; иные
  исключения не глушатся. `None`/пустой ответ ≠ «не прошло» — парсеры (`_parse_*`) трактуют отдельно.
- **Провайдер-вызовы оборачивают исключения в `RuntimeError`** с внятным текстом — не молчаливый `except`.
- Релевантность и генерация используют РАЗНЫЕ модели (`relevance_model`/`generation_model`).
- **Контакт в письме — ДЕТЕРМИНИРОВАННЫЙ (F4), не от LLM.** `COVER_PROMPT`/`OUTREACH_PROMPT` запрещают
  модели любые контакты; `_finalize_contacts(text, profile)` после генерации: `strip_foreign_contacts`
  вырезает чужие/выдуманные TG-контакты (сохраняя свой, устойчив к неканоничному собственному telegram) +
  `EMAIL_RE` чистит выдуманные email, затем `_contact_signature` приклеивает РЕАЛЬНЫЙ контакт из
  `profile.contacts`. Применён в `cover_letter`/`outreach` (норма+фолбэк). Закрывает регресс B67 (LLM
  выдумывал @-хэндл из имени «Виктор Сафонов») и email-утечку. Пустые `contacts` у профиля → подписи нет
  (онборд наследует контакты из базового `profile.yaml`, см. `core/onboard`).
  **`_finalize_contacts(text, profile, with_signature=True)`:** при `with_signature=False` выдуманные
  контакты всё равно вырезаются, но подпись НЕ приклеивается — используется TG-аутричем (`outreach_task`/
  `autopilot_tick` зовут `outreach(..., with_signature=False)`); email-путь (`mail_task`) оставляет подпись.

## Свёрнутые хелперы
- **`core/text_norm.py`** — `normalize_typography(text)`: детерминированный `str.translate`
  (ё→е, —/–→-, «»→", стрелки→/, `;`→`,`). Идемпотентен. Применяется ко всему исходящему тексту.
- **`core/letter_guard.py`** — `LetterGuard`/`from_profile(profile)`: пост-валидация письма на ЧУЖИЕ
  ссылки/email/телефоны/@-контакты и числа вне «капсулы» (профиль + вилка вакансии). НЕ блокирует
  (есть подтверждение человеком) — показывает предупреждение. `check()` → список нарушений.
  Контакт-паттерны (`EMAIL_RE`/`TG_RE`) берёт из `core/contacts.py`; `URL_RE`/`PHONE_RE`/`NUM_RE` — локальные.
- **`core/contacts.py`** — ЕДИНЫЙ источник контакт-паттернов (email / TG @handle / t.me-ссылка). Общие
  фрагменты → `EMAIL_RE`/`TG_RE` (гард) и `CONTACT_RE` (стриппер `strip_foreign_contacts`). Чтобы стриппер
  и гард не расходились в определении контакта (F3). Осознанно: тело хэндла `[a-zA-Z0-9_]{3,}` (ASCII, min 3)
  — общее; кириллица убрана из тела (TG-юзернеймы её не содержат); границы lookaround — per-site.

## Связи
- **Зовёт:** клиенты провайдеров (openai/ollama/google-genai/anthropic), `core/config.Profile`,
  `core/text_norm`, `core/db` (кэш релевантности).
- **Кто зовёт:** `part_tg_monitor` (relevance-гейт), `part_hh` (analyze/match/cover + letter_guard),
  `part_tg_outreach` (outreach), `core/scoring` (через `score_fn`=match_score), `main.build_textgen`.
