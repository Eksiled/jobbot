# Новый модуль писем (#185) — план и контракт модулей

> 16.11.2026. Решения владельца — в issue #185 (единая задача по cover letter). Этот файл — как это разложено по коду,
> чтобы сессии писали параллельно и не трогали одни файлы. Меняется только мейном.

## Поток письма
```
вакансия + профиль
  → [LLM-1] карта фактов (letter_factmap): вопросы вакансии, кодовые фразы, 2–3 ключевых термина, 1–2 факта профиля, адресат
  → [LLM-2] куски нейросети: зацепка (hook), почему подхожу (why_me), ответы на вопросы (answers) — по карте и манере (letter_manner)
  → сборка кодом (letter_assemble): приветствие по времени · куски · кодовые фразы · формат/локация только по запросу · завершение · контакт
  → проверки кодом (letter_checks) → блокирующая находка → один повтор LLM-2 с причиной → снова блок → письмо помечено, автопилот не шлёт
  → письмо = набор кусков с автором (code | llm) (letter_pieces) → хранится JSON-ом для обучения на правках (этап 2)
```
Включение — флаг `letters.engine: legacy | v2` (по умолчанию `legacy`, пока владелец не одобрит письма глазами). Старый
модуль удаляется отдельным шагом после одобрения (правило «мёртвый код — сразу», но не до приёмки).
LLM — только через `TextGen` (правило карты): новый код получает функцию `complete(prompt, max_tokens) -> str`, провайдеры
и фолбэк остаются в `core/text_gen.py`.

## Модули и хозяева (кто пишет)
| Модуль | Сессия | Что внутри | Чистый? |
|---|---|---|---|
| `core/letter_pieces.py` | S1 | `Piece`, `Letter`, `render`, `letter_length`, JSON туда-обратно | да |
| `core/letter_assemble.py` | S1 | `greeting`, `pick_closing`, `contact_line`, `format_line`, `assemble` | да |
| `core/letter_checks.py` | S1 | `Issue`, `check_letter`, `profile_numbers` | да |
| `core/config.py` `LettersCfg` + `config/config.yaml` `letters:` | S1 | ВСЕ ключи ниже, включая ключи S2/S3 | — |
| `core/letter_factmap.py` | S2 | `VacancyBrief`, `Fact`, `FactMap`, `profile_facts`, `factmap_prompt`, `parse_factmap` | да |
| `core/letter_manner.py` | S3 | `Manner`, `QUESTIONS`, `parse_answers`, `sample_stats`, `ai_like_flags`, `infer_gender`, `manner_rules` | да |
| `part_onboard/manner_flow.py` | S3 | шаг «манера письма»: вопросы кнопками + образцы с отсевом ИИ; пишет `style.manner`; В МЕНЮ НЕ ПОДКЛЮЧАЕТ | нет |
| `core/letter_engine.py` + подключение в `part_hh`/`part_tg_outreach` + `scripts/letters_eval.py` | S4 (после S1–S3) | оркестровка, хранение кусков, флаг, автопилот, оффлайн-прогон | нет |
| обучение на правках (#115) | S5 (этап 2) | разбор правок по кускам `llm`, правила с цитатой | — |

Доки модулей — у каждой сессии свой файл: `docs/modules/letters_assemble.md` (S1), `letters_factmap.md` (S2),
`letters_manner.md` (S3), `letters_engine.md` (S4). Карту и `docs/MAP.md` правит мейн при своде.
S1–S3 НЕ трогают `core/text_gen.py`, `core/config.py` (кроме S1), `part_hh/`, `part_tg_outreach/`, `core/db.py`.

## Контракт (типы — минимум; поля можно добавлять, переименовывать — нельзя)
```python
# letter_pieces
PieceKind = Literal["greeting", "hook", "why_me", "answers", "code_phrase", "format", "closing", "contact"]
@dataclass(frozen=True)
class Piece: kind: PieceKind; text: str; author: Literal["code", "llm"]
@dataclass(frozen=True)
class Letter: pieces: tuple[Piece, ...]; language: Literal["ru", "en"]; platform: Literal["hh", "tg"]
def render(letter: Letter) -> str                    # абзацы через пустую строку; пустые куски пропускаются
def letter_length(text: str) -> int                  # знаки без переводов строк (решение владельца)
def letter_to_json(letter) -> str / letter_from_json(raw) -> Letter | None

# letter_assemble
def greeting(now_local: datetime, language, cfg) -> str          # RU утро/день/вечер по часам из cfg, EN — cfg (Hey)
def pick_closing(platform, language, key: str, cfg) -> str       # набор по площадке и языку, выбор по стабильному key (sha вакансии)
def contact_line(platform, contacts: Mapping[str, str]) -> str | None   # @username только если platform != "tg"
def format_line(asks_format: bool, asks_location: bool, profile_scoring: Mapping) -> str | None  # только по запросу вакансии
def assemble(*, platform, language, llm_parts: Mapping[PieceKind, str], code_phrases: Sequence[str],
             now_local, closing_key, contacts, asks_format, asks_location, profile_scoring, cfg) -> Letter

# letter_checks
@dataclass(frozen=True)
class Issue: code: str; label: str; snippet: str; blocking: bool; piece: PieceKind | None
def profile_numbers(profile) -> set[str]
def check_letter(letter, *, vacancy_text, profile_numbers, prior_same_company: Sequence[str], gender: str | None,
                 extra_ban: Sequence[str], cfg) -> list[Issue]
#   блокирующие: число не из профиля; длина > cfg.max_chars; запрещённые фразы (cfg.banned_phrases + extra_ban);
#   признание пробела («опыта X нет»); род при gender in (None, "neutral"); язык ≠ язык вакансии (core.letter_lang);
#   нейро-штампы core.letter_flags (contrast, metaphor, company_pitch, template_open/close, motivation, markdown, mirror)
#   не блокирующие: длинное тире, канцелярит (cfg.bureaucratese), числа словами, повтор с письмом той же компании.

# letter_factmap
@dataclass(frozen=True)
class Fact: id: str; text: str; numbers: tuple[str, ...]; source: str       # source — путь в профиле
@dataclass(frozen=True)
class VacancyBrief: language: str; questions: tuple[str, ...]; code_phrases: tuple[str, ...]; key_terms: tuple[str, ...];
    asks_format: bool; asks_location: bool; addressee: Literal["recruiter", "hiring", "unknown"]; addressee_quote: str
@dataclass(frozen=True)
class FactMap: brief: VacancyBrief; facts: tuple[Fact, ...]; hook: str        # hook — короткая опора зацепки из вакансии
def profile_facts(profile) -> list[Fact]
def factmap_prompt(vacancy_text: str, facts: Sequence[Fact], cfg) -> str
def parse_factmap(raw: str, facts: Sequence[Fact], vacancy_text: str, cfg) -> FactMap | None   # None = сбой (класс B)
#   key_terms — только слова, реально встречающиеся в вакансии (по границе слова, класс A); facts — только id из списка,
#   1..cfg.facts_max; addressee="hiring" только при дословной цитате самоназвания автора (addressee_quote) — иначе recruiter/unknown;
#   code_phrases — из core.code_phrase.safe_phrases, не от LLM.

# letter_manner
@dataclass(frozen=True)
class Manner: capitals: str; emoji: str; paren_smiley: bool; length: str; address: str; informality: str; gender: str | None
QUESTIONS: tuple[Question, ...]                     # id, текст, варианты (кнопки), 5–7 штук
def parse_answers(answers: Mapping[str, str]) -> Manner | None
def sample_stats(samples: Sequence[str]) -> Mapping[str, float]   # заглавные в начале фраз, «)», тире vs дефис, слов в фразе…
def ai_like_flags(sample: str) -> list[Flag]        # образец похож на текст нейросети → отклонить
def infer_gender(samples: Sequence[str]) -> str | None            # «я сделал/сделала»; неясно → None
def manner_rules(manner: Manner, stats: Mapping[str, float], language: str) -> str   # правила для LLM-2
```

## Конфиг `letters:` (пишет S1, значения по умолчанию — для любого пользователя)
```yaml
letters:
  engine: legacy            # legacy | v2 — переключает модуль писем
  max_chars: 600            # знаки без переводов строк
  retries: 1                # повторов LLM-2 на блокирующую находку
  greeting:
    ru: {morning: "Доброе утро", day: "Добрый день", evening: "Добрый вечер"}
    en: "Hey"
    hours: {morning: 5, day: 12, evening: 18}   # начало периода, локальное время (general.timezone)
  closings:
    tg:
      ru: ["Актуально?", "У меня есть несколько вопросов — когда будет удобно созвониться?", "Подскажите, вакансия ещё открыта?", "Могу рассказать подробнее, если интересно."]
      en: ["Still open?", "I have a few questions — when would be a good time for a quick call?", "Happy to share more if it's relevant."]
    hh:
      ru: ["У меня есть несколько вопросов — когда будет удобно созвониться?", "Могу рассказать подробнее, если интересно."]
      en: ["I have a few questions — when would be a good time for a quick call?", "Happy to share more if it's relevant."]
  banned_phrases: ["резюме во вложении", "cv attached", "надеюсь на сотрудничество"]   # «Буду рад, если мой профиль подойдёт» — завершение (ru, только gender=male)
  bureaucratese: ["в рамках", "осуществлял", "данной вакансии", "являюсь"]
  facts_max: 2
  key_terms_max: 3
  addressee_hiring: true    # подача для фаундера/нанимающего только по дословному самоназванию
  manner_samples: 3         # образцов в шаге «манера письма»
```

## Порядок и проверки
1. S1, S2, S3 — параллельно (разные файлы), каждая: чистые модули + тесты + свой модуль-док, ruff, дрейф, `/code-review medium`.
2. Свод S1–S3 в dev — безопасен: флаг `legacy`, новый код никто не зовёт.
3. S4 — движок + подключение + `scripts/letters_eval.py` (оффлайн-прогон: фиксированный набор вакансий × профили, старое vs новое,
   результат — локальный md владельцу). **Перед сводом S4 владелец смотрит письма глазами; свод и `engine: v2` — после его «ок».**
4. S5 — обучение на правках (#115), этап 2. Адресат «нанимающий» — включён флагом, но только по цитате.
Класс проверки #185: тест (чистые модули) + смоук (оффлайн-прогон с LLM на чтение) + бой (письма в бою, правки, ответы).

## Решения по ходу (16.11)
- Порядок кусков: приветствие · кодовые фразы · ответы · зацепка · почему подхожу · формат · завершение · контакт (решение владельца «первым — ответы и кодовые фразы»).
- Стаж «N лет», посчитанный кодом по периодам опыта, — разрешённое число в проверке (владелец «2б»); делает S4 в `profile_numbers`.
- «Буду рад, если мой профиль подойдёт» — завершение, не запрет; выбирается только при `gender=male` (фильтр по `gendered_forms`).
- S1, S2, S3 сведены в dev 16.11.
- Зацепка (`hook`) — собирает КОД: «на что откликаюсь» из названия вакансии и компании, формулировки — в конфиге (владелец «1а», 16.11 вечер); LLM-2 пишет только `why_me` и `answers`.
- Бюджет LLM-2 — 60–80% от (max_chars − код) («2а»); ключевые термины вакансии не считаются «зеркалом» («3а»).
- Правила текста по разбору владельцем прогона №3 — память `cover-letters-anti-ai.md` (блок «16.11 вечер»): не объяснять базовые задачи профессии, факт — один раз, без спрягаемых англицизмов, без пафоса/«от X до Y»/«стратегии», свежие факты, ничего вне профиля, «буду рад» — с действием; прогоны — только на реальных вакансиях из БД.
