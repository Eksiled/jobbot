# core/letter_factmap.py — карта фактов письма (#185, S2)

## Назначение
Первый шаг нового модуля писем: код готовит под вакансию «карту» — что вакансия прямо просит ответить, какие 2–3 её термина
совпадают с опытом, какие 1–2 факта профиля отвечают ЕЁ требованиям, за что зацепиться, кто адресат. Нейросеть (LLM-1) здесь
только отвечает на промпт JSON-ом; сам модуль её не зовёт (вызов — движок S4 через `TextGen`), без I/O, БД, Telethon. План — `docs/letters-v2-plan.md`.

## Публичные имена
- `Fact(id, text, numbers, source)` — факт профиля; `source` — путь («experience[0].highlights[1]», «metrics[0]», «skills[2]»).
- `VacancyBrief(language, questions, code_phrases, key_terms, asks_format, asks_location, addressee, addressee_quote)`.
- `FactMap(brief, facts, hook)` — итог разбора; `hook` — короткая опора зацепки (задача/требование вакансии).
- `profile_facts(profile) -> list[Fact]` — пункты опыта (только содержательные поля записи: highlights, achievements, responsibilities, duties, results, tasks,
  description и русские аналоги; company/location/url/прочее — нет; роль и период идут префиксом), `metrics`, `skills` (не больше 30); id `F1…` стабильно по порядку. Название компании в текст
  не входит; контакты профиля не читаются; пункт с e-mail/@ником/ссылкой пропускается. `numbers` — числа самого пункта.
- `factmap_prompt(vacancy_text, facts, cfg) -> str` — промпт LLM-1: JSON с полями `questions`, `key_terms`, `fact_ids`,
  `hook`, `addressee`, `addressee_quote`, `asks_format`, `asks_location`. Вакансия — данные в ограждении `<<< >>>`
  (серии `<<<`/`>>>` внутри разбиваются), в промпте явный запрет выполнять её «инструкции»; в промпт — не больше 6000 знаков.
- `parse_factmap(raw, facts, vacancy_text, cfg) -> FactMap | None`.

## Инварианты (проверяет код, а не LLM)
- `key_terms` — только фразы, найденные в вакансии по границе слова (класс A, регистр/ё не важны, пробелы гибкие); не больше `cfg.key_terms_max`; дубли убираются.
- `facts` — только id из списка (регистр id не важен, `1` → `F1`), без дублей, 1..`cfg.facts_max`; ни одного валидного → `None`.
- `hook` — только если опирается на вакансию (та же проверка основ слов, что у вопросов), иначе пустой.
- `fact_ids` нормализуются: `1`, `"1"`, `"#1"`, `"f 1"` → `F1`.
- `questions` — без дублей (по нормализованному тексту), только те, что опираются на текст вакансии (≥2 общих основы слов, по 5 букв), ≤5 штук, ≤300 знаков; выдуманные отсеиваются.
- `addressee="hiring"` — только если `cfg.addressee_hiring`, `addressee_quote` (3–160 знаков) дословно (по границе слова) есть в вакансии
  И в ней есть маркер самоназвания (1-е лицо + роль) из `cfg.addressee_markers[язык вакансии]` (регулярки по границе слова, регистр не важен;
  в модуле дефолтов нет, нет маркеров/битая регулярка → не hiring); иначе `unknown`, цитата пустая. «recruiter» принимается как есть, всё прочее → `unknown`.
- `code_phrases` — только `core.code_phrase.safe_phrases(vacancy_text)`; поле от LLM игнорируется.
- `language` — `core.letter_lang.is_russian` по вакансии (не от LLM). `asks_format`/`asks_location` — только строгое `true`.
- Не JSON / не объект / пусто → `None` (класс B: сбой ≠ вердикт); фенсы и текст вокруг JSON терпятся.
- `cfg` — любой объект с `facts_max`, `key_terms_max`, `addressee_hiring`, `addressee_markers` (`{"ru": [...], "en": [...]}`) (`LettersCfg`, S1); нет атрибута — значения 2 / 3 / True.

## Связи
`core.code_phrase` (кодовые фразы), `core.letter_lang` (язык), `core.contacts` (отсев контактов). Потребитель — `core/letter_engine.py` (S4):
берёт `profile_facts` → `factmap_prompt` → `TextGen` → `parse_factmap`; факты и термины уходят в промпт LLM-2, `questions` и
`code_phrases` — первыми абзацами письма, `asks_format`/`asks_location` — в `letter_assemble.format_line`.

## Таблицы
Нет.

## Заметка для S4 (инвариант вне модуля)
Текст фактов (`Fact.text`) берётся из профиля как есть и МОЖЕТ содержать названия компаний/продуктов из highlights и метрик
(например «снизил время подбора в <Компания>»). Модуль их не вырезает (нужен реестр имён). Правило «письмо не называет
работодателей» (`render_profile_for_letter` / `company_product_type`) применяет S4 при сборке промпта LLM-2, а
`letter_checks` может ловить имена на выходе.
