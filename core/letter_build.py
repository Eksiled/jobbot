"""#262 (прототип): письмо-конструктор. Чистый домен без I/O.

Что сказать — решает код (строки CV), как сказать — нейросеть (перефраз ОДНОЙ готовой строки). Здесь: разбор CV на строки-факты,
число доказательств по силе совпадения, годы по периодам CV, сборка письма из блоков, проверка абзаца против своей строки CV
(цифры, названия, должности, маркеры нейросети). Наборы приветствий/завершений, пороги и словари — параметры (`BuilderConfig`),
не логика; значения по умолчанию — общие, не под конкретного человека.
"""
from __future__ import annotations

import json
import logging
import random
import re
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field, fields, replace
from datetime import date

# ------------------------------------------------------------------ конфиг (значения по умолчанию) ------------------------------------------------------------------

GREETINGS = {
    "ru": ["Здравствуйте", "Добрый день"],
    "en": ["Hello", "Good day"],
}
ASK_MARKERS = {"ru": [r"расскажите", r"расскажи", r"укажите", r"приведите", r"опишите", r"напишите", r"поделитесь", r"ответьте", r"пришлите"],
               "en": [r"tell\s+us", r"describe", r"please\s+(?:share|include|indicate|provide|specify|describe|tell)", r"in\s+your\s+(?:application|cover\s+letter|reply|response)", r"answer\s+(?:the|these|this|following)"]}
NUMERIC_RESULT_PATTERNS = (r"сократ\w*", r"сниз\w*", r"снижен\w*", r"увелич\w*", r"повыс\w*", r"повыш\w*", r"вырос\w*", r"рост(?:а|у|ом|е)?", r"ускор\w*", r"уменьш\w*", r"сэконом\w*", r"подня\w*", r"поднима\w*", r"удво\w*", r"утро\w*", "вдвое", "втрое", r"reduc\w*", r"increas\w*", r"improv\w*", "grew", r"grow\w*", r"boost\w*", r"decreas\w*", r"cut(?:s|ting)?", r"sav(?:e|ed|es|ing|ings)")
CLOSINGS = {
    "ru": ["Буду рад обсудить детали.", "Готов ответить на вопросы, когда вам будет удобно.",
           "Буду благодарен за обратную связь."],
    "en": ["I would be glad to discuss the details.", "Happy to tell you more if it fits.", "Ready to answer any questions at a convenient time.",
           "I would appreciate your feedback."],
}
# `length` манеры (short/medium/long) → потолок числа доказательств (решение 22)
LENGTH_CAPS = {"short": 1, "medium": 2, "long": 3}
ABBREVIATIONS = ("sr.", "jr.", "mr.", "mrs.", "ms.", "dr.", "vs.", "etc.", "e.g.", "i.e.", "approx.", "inc.", "ltd.",
                 "т.е.", "т.д.", "т.п.", "т.к.", "т.н.", "напр.")      # точка после них не конец предложения (однозначные: «др.», «г.» бывают концом)
ALLOWED_CAPITALIZED = ("Спасибо", "Thanks", "Thank", "Zoom", "Telegram", "LinkedIn", "CV", "Skype", "Meet", "Teams", "Google", "Email", "Резюме")
PLACEHOLDERS = ("name", "specialty", "years", "years_text", "title")      # плейсхолдеры шаблона представления
# сила совпадения (0..100, оценка нейросети) → число доказательств; порог — нижняя граница (включительно)
STRENGTH_STEPS = ((80, 3), (60, 2), (1, 1))
# слова-уровни и общие слова, которые не считаются «специальностью» при подсчёте лет
GENERIC_ROLE_WORDS = frozenset({"senior", "junior", "middle", "lead", "head", "chief", "principal", "старший", "младший", "ведущий",
                                "tech", "hr", "it", "team", "manager"})
MONTHS = {
    "январ": 1, "феврал": 2, "март": 3, "апрел": 4, "ма": 5, "июн": 6, "июл": 7, "август": 8, "сентябр": 9, "октябр": 10,
    "ноябр": 11, "декабр": 12,
    "jan": 1, "feb": 2, "mar": 3, "apr": 4, "may": 5, "jun": 6, "jul": 7, "aug": 8, "sep": 9, "oct": 10, "nov": 11, "dec": 12,
}
PRESENT = ("настоящее время", "настоящее", "н.в.", "по настоящее", "present", "now", "current")
# связка-повтор «Ещё…»/«Also…»: слова (regex по границе слова), которых в письме не больше `max_connectives` раз
CONNECTIVE_WORDS = (r"ещё", r"еще", r"также", r"also", r"plus")
# общие слова профессии: их повтор между абзацами не считается повтором темы (стемы 5 знаков)
REPEAT_STOP_STEMS = ("recru", "hirin", "candi", "кандид", "подбор", "найм", "нанима", "команд", "заказч", "client", "team", "работ", "рабо", "worke", "стороны")
# маркеры нейросети (regex без учёта регистра): тире любое, дефис-тире между словами, двоеточие внутри фразы, пафос «X, а не Y»
AI_MARKERS = (
    r"[—–]", r"(?<=\S)\s+-\s+(?=\S)", r"(?<=[^\W\d_]):(?=\s|$)",
    r"\bдля\s+меня\s+(?:[\w-]+\s+){0,3}(?:не\s+)?абстракци\w+", r"\bдля\s+меня\s+(?:\w+\s+){0,2}(?:это\s+)?(?:всегда\s+)?про\b",
    r",\s*а\s+не\s+(?:ради|просто|только|для\s+того|чтобы|по\s+инерции|формально)\b", r"\bне\s+ради\b",
    r"\bне\s+(?:просто|только)\s+[^,.!?]{1,60},?\s*(?:а|но)\b", r"\bnot\s+(?:just|only|merely|simply)\s+[^,.!?]{1,60},?\s+but\b",
    r"\bfrom\s+the\s+ground\s+up\b", r"\bproven\s+track\s+record\b", r"\bpassion(?:ate)?\s+(?:for|about)\b",
    r"\bbuilt\s+not\s+on\b", r"\brather\s+than\b", r",\s*not\s+(?:just\s+)?(?:a|an|the)\b",
)
# словарь «доменов и должностей»: группа синонимов (стемы ru+en); понятие в абзаце допустимо, только если оно есть в исходной строке CV
DOMAIN_ROLE_GROUPS = (
    ("крипт", "crypto", "web3", "блокч", "blockc"), ("финте", "fintech", "финанс", "financ"), ("igaming", "iгейм", "гейминг", "gaming", "казино", "casino"),
    ("трейд", "trading", "trader", "hft"), ("банк", "bank"), ("транспорт", "transport", "логист", "logist"), ("ритейл", "retail", "торгов"),
    ("медиц", "medic", "health", "здравоох"), ("образован", "educat"), ("страхов", "insur"), ("телеком", "telecom"), ("маркетпл", "marketpl"),
    ("saas",), ("b2b",), ("b2c",), ("стартап", "startup"), ("корпорац", "corporat"),
    ("рекрут", "recruit", "подбор", "найм", "нанима", "hiring"), ("менеджер", "manager", "manage", "нанимающ"), ("директор", "director"), ("руководит", "head of"),
    ("лидер", "leader"), ("аналитик", "analyst"), ("разработч", "developer", "programmer"), ("инженер", "engineer"),
    ("продакт", "product", "продукт"), ("проджект", "project", "проект"), ("hrbp", "бизнес-партн", "business partner"),
    ("executive", "эксек"), ("c-level", "с-level"), ("тимлид", "team lead", "тим-лид"), ("консульт", "consult"), ("специалист", "specialist"),
    ("координат", "coordinat"), ("сорсер", "sourcer"), ("хедхант", "headhunt"),
)
# строки CV, не являющиеся доказательством опыта (метки разделов)
EXCLUDED_LABELS = ("формат работы", "языки", "languages", "язык", "локация", "location", "образование", "education", "relocat", "релокац", "work format", "format:")
# числа словом: целое слово или начало слова (склонения: «двумя», «трёх», «пятнадцать», «twelve»)
NUMBER_WORD_RE = re.compile(
    r"^(?:дв(?:а|е|ух|ум|умя)|тр(?:и|ёх|ех|ем|ём|емя|ёмя)|четыр\w*|пят\w*|шест\w*|сем(?:ь|и|ью)|восем\w*|девят\w*|десят\w*|десять|"
    r"\w*надцат\w*|двадцат\w*|тридцат\w*|сорок\w*|сто|сот(?:ня|ни|ен)\w*|тысяч\w*|two|three|four|five|six|seven|eight|nine|ten|eleven|twelve|"
    r"\w*teen|twenty|thirty|forty|fifty|hundred|thousand|dozen)$", re.IGNORECASE)
# Смежная должность: фраза ставится КОДОМ перед первым доказательством (нейросеть её не пишет, поэтому проверка её не трогает)
ADJACENT_INTRO = {
    "ru": ["Похожие задачи мне уже приходилось решать.", "С похожими задачами я уже сталкивался.", "Похожим функционалом я уже занимался.",
           "Задачи, близкие к этой роли, у меня были."],
    "en": ["I've handled similar work before.", "I've dealt with similar tasks.", "I've done similar work in my previous roles.",
           "Tasks close to this role are familiar to me."],
}
# профессия для срока в представлении: (стем слова специальности, «в …» по-русски, «in …» по-английски); нет в таблице: «в этой сфере»
PROFESSION_PHRASES = (
    ("recru", "рекрутинге", "recruitment"), ("talen", "подборе персонала", "talent acquisition"), ("sourc", "сорсинге", "sourcing"),
    ("proje", "управлении проектами", "project management"), ("produ", "управлении продуктом", "product management"),
    ("analy", "аналитике", "analytics"), ("devel", "разработке", "software development"), ("marke", "маркетинге", "marketing"),
    ("sales", "продажах", "sales"), ("accou", "бухгалтерии", "accounting"), ("desig", "дизайне", "design"),
    ("рекру", "рекрутинге", "recruitment"), ("проек", "управлении проектами", "project management"),
)
# строка про вакансию в представлении: (с названием, без названия). Название вставляется дословно, как в вакансии
VACANCY_LINES = {
    "ru": [("Откликаюсь на вакансию «{title}».", "Откликаюсь на вашу вакансию."), ("Пишу по поводу вакансии «{title}».", "Пишу по поводу вашей вакансии."),
           ("Хочу откликнуться на вакансию «{title}».", "Хочу откликнуться на вашу вакансию."),
           ("Меня заинтересовала вакансия «{title}».", "Меня заинтересовала ваша вакансия.")],
    "en": [("I'm applying for the \"{title}\" position.", "I'm applying for your open position."),
           ("I'm writing about the \"{title}\" role.", "I'm writing about your open role."),
           ("I would like to apply for the \"{title}\" position.", "I would like to apply for your open position.")],
}
# строка-резюме (срок опыта в заголовке CV) повторяет представление и в доказательства не берётся
SUMMARY_PATTERNS = (r"\d+\+?[-\s]*(?:лет|год|years?|yrs?)\w*", r"\bопыт\w*\s+(?:работы\s+)?(?:в|на)\s+\w+\s+\d+",
                    r"переезд|релокац|relocat", r"\b(?:английск|english|русск|russian)\w*\s*[-–—·:]?\s*(?:[abc][12]\b|родной|native|fluent)")
# действие в строке: глагол прошедшего времени / 1 л. настоящего / страдательное причастие (ru), -ed/-ing и частые неправильные (en)
ACTION_VERB_RE = (          # русские: прошедшее м. р. («выстроил»), 1 л. наст. («разрабатываю», «планирую»), причастие «реализован»
    r"\b\w+(?:ал|ял|ил|ыл|ел|ул|ол|ёл)(?:ся)?\b|\b\w{3,}(?:аю|яю|ею|юсь|усь|ирую)\b|\b\w{2,}(?:ирован|ёван|ован)(?:а|ы|о)?\b")
ACTION_VERB_EN_RE = (       # английские: только в строках на латинице («Ran», «built», «refined»)
    r"\b\w{3,}(?:ed|ing)\b|\b(?:ran|led|built|took|made|set|sent|kept|did|wrote|drove|grew|won|held|cut|met|spoke|got|put|hired)\b")
NOTE_SEPARATORS = (" · ", " | ", " - ")      # «заголовок/роль · пометка»: без глагола это пометка, а не описание действия
NOTE_HEADING_WORDS = 12                      # «заголовок · пометка» не длиннее стольких слов — пометка
NOTE_MAX_WORDS = 6                           # строка без глагола и без разделителя короче этого — пометка; длиннее — описание (15а)
# оценочные слова: в абзаце допустимы, только если есть в исходной строке CV (стемы, без учёта регистра)
# усилители самостоятельности: в абзаце допустимы, только если то же слово есть в строке CV («Вёл заказчика» → «вёл сам» — домысел о роли)
SELF_EMPHASIS = ("сам", "сама", "сами", "самостоятельно", "лично", "собственноручно", "в одиночку", "своими силами",
                 "myself", "on my own", "by myself", "single-handedly", "personally", "independently")
EVALUATIVE_STEMS = (
    "быстр", "в сжатые", "сжат", "успешн", "эффективн", "стабильн", "высок", "без потер", "широк", "больш", "огромн", "значитель",
    "отличн", "лучш", "сильн", "ключев", "уверенн", "качествен", "оперативн", "масштабн", "глубок", "серьёзн", "серьезн", "многочисл",
    "десятк", "сотн", "много", "многих", "множеств", "немало", "несколько", "постоянн", "всегда", "регулярн", "активн", "результативн", "безупречн", "надёжн", "надежн",
    "quick", "fast", "rapid", "success", "effective", "efficient", "stable", "strong", "excellent", "extensive", "significant", "key",
    "directly", "always", "consistent", "high", "large", "wide", "deep", "proven", "reliable", "constantly", "dozens", "hundreds", "many", "numerous", "several", "lots",
)


@dataclass
class BuilderConfig:
    ask_markers: dict[str, list[str]] = field(default_factory=lambda: {k: list(v) for k, v in ASK_MARKERS.items()})
    ask_max: int = 3
    ask_max_chars: int = 300
    numeric_result_patterns: tuple[str, ...] = NUMERIC_RESULT_PATTERNS
    greetings: dict[str, list[str]] = field(default_factory=lambda: {k: list(v) for k, v in GREETINGS.items()})
    closings: dict[str, list[str]] = field(default_factory=lambda: {k: list(v) for k, v in CLOSINGS.items()})
    strength_steps: tuple[tuple[int, int], ...] = STRENGTH_STEPS
    generic_role_words: frozenset[str] = GENERIC_ROLE_WORDS
    ai_markers: tuple[str, ...] = AI_MARKERS
    domain_groups: tuple[tuple[str, ...], ...] = DOMAIN_ROLE_GROUPS
    excluded_labels: tuple[str, ...] = EXCLUDED_LABELS
    summary_patterns: tuple[str, ...] = SUMMARY_PATTERNS
    evaluative_stems: tuple[str, ...] = EVALUATIVE_STEMS
    self_emphasis: tuple[str, ...] = SELF_EMPHASIS      # усилители самостоятельности: только если есть в строке CV
    profession_phrases: tuple[tuple[str, str, str], ...] = PROFESSION_PHRASES
    vacancy_lines: dict[str, list[tuple[str, str]]] = field(default_factory=lambda: {k: list(v) for k, v in VACANCY_LINES.items()})
    adjacent_intro: dict[str, list[str]] = field(default_factory=lambda: {k: list(v) for k, v in ADJACENT_INTRO.items()})
    min_fact_words: int = 6
    max_evidence: int = 3
    max_sentences: int = 2          # абзац-доказательство: 1–2 короткие фразы
    connective_words: tuple[str, ...] = CONNECTIVE_WORDS
    max_connectives: int = 1        # «Ещё…» и подобные связки: не чаще стольких раз на письмо
    repeat_stop_stems: tuple[str, ...] = REPEAT_STOP_STEMS
    repeat_shared_min: int = 2      # общих «содержательных» слов с другим абзацем письма: с этого числа — повтор темы
    abbreviations: tuple[str, ...] = ABBREVIATIONS      # сокращения: точка после них не граница предложения (trim_lists)
    allowed_capitalized: tuple[str, ...] = ALLOWED_CAPITALIZED      # слова с заглавной, не считающиеся именами в наборах установки
    max_list_items: int = 4         # перечень через запятую/«и» в одной фразе: не больше стольких элементов
    single_whole_line: bool = True      # #270: в письме 1 факт — абзац из строки CV целиком (длиннее обычного); false — как при нескольких фактах
    single_max_sentences: int = 2       # #270: фраз в абзаце при одном факте
    single_max_list_items: int = 8      # #270: перечень при одном факте не урезается, пока не длиннее стольких элементов
    whole_line: bool = False            # внутренний признак: конфиг уже режима «один факт» (ставит `single_fact_cfg`, не ключ config.yaml)

    @property
    def list_keep(self) -> int:
        """Сколько первых элементов остаётся от слишком длинного перечня: обычно 3, при одном факте — весь лимит."""
        return self.max_list_items if self.whole_line else 3
    intro_templates: dict[str, list[str]] = field(default_factory=dict)      # шаблоны представления установки (правки человека), пусто — обычное
    length_caps: dict[str, int] = field(default_factory=lambda: dict(LENGTH_CAPS))      # `length` манеры → потолок доказательств
    length_default: str = "medium"  # нет манеры / значение не из таблицы — как у этого значения
    verbatim_fallback: bool = True  # все попытки перефраза отклонены — абзац из самой строки CV почти дословно (#266), а не следующая строка очереди

    @classmethod
    def from_mapping(cls, data: dict) -> BuilderConfig:
        """Конфиг из словаря (`letters.builder` из config.yaml): известные ключи заменяют значения по умолчанию, списки → кортежи."""
        base = cls()
        known = {f.name for f in fields(cls)} - {"whole_line"}      # whole_line — служебный признак режима, не ключ конфига
        out = {}
        for key, value in (data or {}).items():
            if key not in known or value is None:
                continue
            if key == "strength_steps":
                value = tuple((int(a), int(b)) for a, b in value)
            elif key == "vacancy_lines":
                value = {lang: [(str(a), str(b)) for a, b in items] for lang, items in value.items()}
            elif key == "length_caps":
                value = {str(k): int(v) for k, v in value.items()}
            elif key in ("greetings", "closings", "adjacent_intro", "intro_templates", "ask_markers"):
                value = {lang: list(items) for lang, items in value.items()}
            elif key in ("connective_words", "repeat_stop_stems", "ai_markers", "excluded_labels", "summary_patterns", "evaluative_stems", "self_emphasis", "abbreviations", "allowed_capitalized", "numeric_result_patterns"):
                value = tuple(value)
            elif key == "generic_role_words":
                value = frozenset(value)
            out[key] = value
        return replace(base, **out)


# ------------------------------------------------------------------ разбор CV ------------------------------------------------------------------

_CONTACT = re.compile(r"@|\bhttps?://|\blinkedin\b|\bemail\b|\bтелефон\b", re.IGNORECASE)
_PERIOD_LINE = re.compile(r"^\W*(?:\w+\s+)?\d{4}\s*[-–—]\s*(?:\w+\s+)?(?:\d{4}|настоящ|present)", re.IGNORECASE)
_EDU = re.compile(r"\b(?:университет|university|бакалавр|bachelor|магистр|master|институт)\b", re.IGNORECASE)


@dataclass(frozen=True)
class Fact:
    number: int      # номер строки CV (с 1) — как в отчёте и в ответе нейросети
    text: str
    stripped: bool = False


_STANDALONE_NUMBER = re.compile(r"(?<![A-Za-zА-Яа-яЁё\d])\d+")      # число само по себе (не «L2», «C1», «Web3»)


def ask_candidates(vacancy_text: str, markers: dict[str, list[str]], max_items: int, max_chars: int = 300) -> list[str]:
    patterns = []
    for entries in markers.values():
        for marker in entries:
            try:
                patterns.append(re.compile(r"(?<!\w)(?:" + marker.replace("ё", "е").replace("Ё", "Е") + r")(?!\w)", re.IGNORECASE))
            except re.error:
                logging.getLogger("jobbot").warning("[letter_build] invalid ask marker: %s", marker)
    explicit, questions, seen = [], [], set()
    for part in re.split(r"[\r\n]+|(?<=[.!?])\s+", vacancy_text or ""):
        sentence = part.strip()
        normalized = sentence.lower().replace("ё", "е")
        matched = any(p.search(normalized) for p in patterns)
        without_urls = re.sub(r"(?:https?://|www\.)\S+", "", sentence, flags=re.IGNORECASE)
        if sentence and normalized not in seen and (re.search(r"\?(?=\s|$|[;.!»\"”')\]])", without_urls) or matched):
            seen.add(normalized)
            (explicit if matched else questions).append(sentence[:max_chars].strip())
    return (explicit + questions)[:max_items] if max_items > 0 else []


def strip_numbers(line: str, result_patterns: Sequence[str], min_words: int) -> str | None:
    if re.search(r"%|\b(?:процент\w*|percent\w*)\b", line, re.IGNORECASE):
        return None
    if re.search(r"\bв\s+\d+\s+раз(?:а)?\b(?!\s+(?:в\s+(?:неделю|месяц|день|год|квартал)|(?:per|a)\s+(?:week|month|day|year|quarter))\b)|(?<!\w)\d+[-–—]кратн\w*|(?<!\w)(?:\d+[xх]|[xх]\d+)(?!\w)", line, re.IGNORECASE):
        return None
    for pattern in result_patterns:
        try:
            if re.search(r"(?<!\w)(?:" + pattern.replace("ё", "е").replace("Ё", "Е") + r")(?!\w)", line.replace("ё", "е").replace("Ё", "Е"), re.IGNORECASE):
                return None
        except re.error:
            logging.getLogger("jobbot").warning("[letter_build] invalid numeric result pattern: %s", pattern)
    capitalized = line[:1].isupper()
    num = r"(?<![A-Za-zА-Яа-яЁё\d])\d+(?:[.,]\d+)?"
    unit = r"(?:недел|месяц|дн|день|час|лет|год|квартал|week|month|day|hour|year|quarter)\w*"
    year_word = r"(?:(?:году|года|год|year\w*)\b|г\.(?!\w))"
    patterns = [rf"\b(?:за|within)\s+{num}\s+{unit}",
                rf"\b(?:в|во|с|со|since|in|by|from)\s+(?:19|20)\d\d\b(?:\s+{year_word})?",
                rf"\b(?:к|по|на|on|at)\s+(?:19|20)\d\d\b\s+{year_word}",
                rf"(?<!\w)(?:19|20)\d\d\b\s+{year_word}",
                rf"\b(?:в|во|с|со|к|по|на|in|on|at|since|by|from)\s+{num}\s+(?:{unit}|г\.(?!\w))",
                rf"{num}\s+(?:из|of|out\s+of)\s+{num}",
                rf"\b(?:не\s+(?:менее|более|меньше|больше)|минимум|максимум|at\s+(?:least|most)|no\s+(?:less|more)\s+than|до|от|более|больше|свыше|около|почти|порядка|over|up\s+to|more\s+than|about|around|nearly)\s+{num}(?:\s*[%+]|\s*(?:тыс|млн|[kкx])\b)?",
                rf"{num}\s*[-–—]\s*{num}", rf"{num}(?:\s*%|\s*\+|\s*(?:тыс|млн|[kкx])\b)?"]
    for pattern in patterns:
        line = re.sub(pattern, "", line, flags=re.IGNORECASE)
    line = re.sub(r"\(\s*\)|\[\s*\]", "", line)
    line = re.sub(r"\s+", " ", line)
    line = re.sub(r"\s+([,.;:!?])", r"\1", line)
    line = re.sub(r"\b(?:на|за|из|от|до|в|с|и|или|of|in|and|or|for|to)\s*(?=[,.;:!?]|$)", "", line, flags=re.IGNORECASE)
    line = re.sub(r"\s+([,.;:!?])", r"\1", line).strip(" \t,;:.!?–—-")
    if capitalized and line:
        line = line[0].upper() + line[1:]
    return None if _STANDALONE_NUMBER.search(line) or len(re.findall(r"[^\W\d_]{2,}", line)) < min_words else line


def is_note_line(line: str, max_words: int = NOTE_MAX_WORDS, heading_words: int = NOTE_HEADING_WORDS) -> bool:
    """Строка-пометка (9а, смягчено 15а): короткая строка без описания действия, которую нет смысла пересказывать. Пометка:
    (а) «заголовок · пометка» / «Проект - Название» (разделитель, не длиннее `heading_words` слов), если нет глагола или это заголовок
    (слова с заглавной, без нормального предложения) либо разделитель « · » / « | »; (б) нет глагола и не длиннее `max_words` слов.
    Описание без глагола («Полный цикл от брифа до оффера, работа с заказчиками…») и любая строка с глаголом без разделителя — не пометка."""
    pattern = ACTION_VERB_EN_RE if _cyrillic_share(line) == 0 else ACTION_VERB_RE      # «Matching»/«iGaming» в русской строке — не глагол
    has_verb = bool(re.search(pattern, line, re.IGNORECASE))
    words = re.findall(r"[^\W\d_]{2,}", line)
    if any(sep in f" {line} " for sep in NOTE_SEPARATORS) and len(words) <= heading_words:
        dot = any(sep in f" {line} " for sep in (" · ", " | "))
        titled = sum(1 for w in words if w[:1].isupper()) / len(words) >= 0.6 if words else False
        if not has_verb or dot or titled:
            return True
    return not has_verb and len(words) <= max_words


def _split_sentences(line: str, abbreviations: Sequence[str]) -> list[tuple[str, str]]:
    """[(часть, разделитель после неё)]: границы `;` `.` `!` `?` `…` + пробел; точка после сокращения (`abbreviations`) границей не считается.
    Разделители сохраняются как есть (склейка возвращает исходную строку)."""
    known = {a.lower() for a in abbreviations}
    out, start = [], 0
    for m in re.finditer(r"(?<=[;.!?…])(\s+)", line):
        last_word = line[start:m.start()].split()[-1].lower() if line[start:m.start()].split() else ""
        if line[m.start() - 1] == "." and last_word in known:
            continue
        out.append((line[start:m.start()], m.group(1)))
        start = m.end()
    out.append((line[start:], ""))
    return out


def trim_lists(line: str, max_items: int = 4, keep: int = 3, abbreviations: Sequence[str] = ABBREVIATIONS) -> str:
    """Длинный перечень в строке CV (15а) урезается ДО передачи нейросети: в каждом предложении (границы `;` `.` `!` `?` `…`, кроме точки после
    сокращения из `abbreviations`) элементов через запятую (вне скобок) / «и» / «and» больше `max_items` — остаются первые `min(keep, max_items)`.
    Соседние предложения не склеиваются и не режутся друг через друга; разделители между ними сохраняются как были. Детерминированно;
    остальной текст и короткие перечни не трогаются."""
    keep = max(1, min(keep, max_items))
    out = []
    for part, sep in _split_sentences(line or "", abbreviations):
        items, buf, depth = [], [], 0
        for ch in part:
            if ch in "([":
                depth += 1
            elif ch in ")]":
                depth = max(0, depth - 1)
            if ch == "," and depth == 0:
                items.append("".join(buf))
                buf = []
            else:
                buf.append(ch)
        items.append("".join(buf))
        items = [x for x in items if x.strip()]
        last = re.split(r"\s+(?:и|and)\s+", items[-1].strip()) if items else []
        count = len(items) - 1 + len(last)
        if count > max_items and len(items) > keep:
            tail = re.search(r"[;.!?…]+\s*$", part)
            kept = ", ".join(x.strip() for x in items[:keep]).rstrip(";.!?…, ")
            out.append(kept + (tail.group().strip() if tail else "") + sep)
        else:
            out.append(part + sep)
    return "".join(out)


def cv_facts(cv_text: str, min_words: int = 6, excluded: Sequence[str] = EXCLUDED_LABELS,
             summary: Sequence[str] = SUMMARY_PATTERNS, result_patterns: Sequence[str] = NUMERIC_RESULT_PATTERNS) -> list[Fact]:
    """Строки CV, пригодные как факт-доказательство: достаточно длинные, не контакты/образование/периоды/строки-резюме, не пометки без
    действия (9а); количества удаляются, если остаток содержателен (4а). Номер — номер строки CV."""
    facts = []
    for number, raw in enumerate((cv_text or "").split("\n"), 1):
        line = raw.strip(" \t•·-–—*")
        if (len(re.findall(r"[^\W\d_]{2,}", line)) < min_words or _CONTACT.search(line) or _EDU.search(line) or _PERIOD_LINE.match(line)
                or line.lower().startswith(tuple(excluded)) or any(re.search(p, line, re.IGNORECASE) for p in summary)
                or is_note_line(line)):
            continue
        stripped = bool(_STANDALONE_NUMBER.search(line))
        if stripped:
            line = strip_numbers(line, result_patterns, min_words)
            if line is None:
                continue
        facts.append(Fact(number, line, stripped))
    return facts


# ------------------------------------------------------------------ годы по периодам ------------------------------------------------------------------

_MONTH_WORD = r"[A-Za-zА-Яа-яЁё]+"
_PERIOD = re.compile(
    rf"(?:(?P<m1>{_MONTH_WORD})\s+)?(?P<y1>(?:19|20)\d{{2}})\s*[-–—]\s*"
    rf"(?:(?P<m2>{_MONTH_WORD})\s+(?P<y2>(?:19|20)\d{{2}})|(?P<y2b>(?:19|20)\d{{2}})|(?P<now>настоящее\s+время|н\.\s?в\.|present|now))", re.IGNORECASE)


def _month(word: str | None) -> int | None:
    if not word:
        return None
    low = word.lower()
    for stem, number in sorted(MONTHS.items(), key=lambda kv: -len(kv[0])):
        if low.startswith(stem):
            return number
    return None


def _ordinal(year: int, month: int | None) -> float:
    """Время в годах; год без месяца — середина года (договорённость прототипа: «2023–2024» = ровно один год)."""
    return year + ((month - 1) / 12 if month else 0.5)


@dataclass(frozen=True)
class Job:
    line: int
    start: float
    end: float
    role_text: str      # строка до конца предложения с датой и соседние заголовки, без описательных предложений


def _is_prose_line(line: str, abbreviations: Sequence[str] = ABBREVIATIONS) -> bool:
    """Предложение или несколько предложений не считаются заголовком роли."""
    if any(sep and part.endswith((".", "!", "?", "…"))
           for part, sep in _split_sentences(line.strip(), abbreviations)):
        return True
    ending = line.rstrip().rstrip("\"'»”’)]} ")
    if not ending or ending[-1] not in ".!?…":
        return False
    return not (ending[-1] == "." and ending.split()[-1].lower() in {a.lower() for a in abbreviations})


def _period_role_text(line: str, matches: list[re.Match], index: int, abbreviations: Sequence[str]) -> str:
    """Текст роли с границами по соседним периодам и предложениям строки."""
    match = matches[index]
    previous_end = matches[index - 1].end() if index else None
    next_match = matches[index + 1] if index + 1 < len(matches) else None
    date_first = not re.search(r"\w", line[:matches[0].start()])
    offset = start = 0
    for part, sep in _split_sentences(line, abbreviations):
        end = offset + len(part)
        if previous_end is not None and offset < previous_end <= end:
            start = (match.start() if date_first else previous_end) if match.end() <= end else end + len(sep)
        if match.end() <= end:
            if next_match is not None and next_match.end() <= end:
                end = next_match.start() if date_first else match.end()
            return line[start:end]
        offset = end + len(sep)
    return line[start:]


def parse_jobs(cv_text: str, today: date, abbreviations: Sequence[str] = ABBREVIATIONS) -> list[Job]:
    """Периоды CV: роль — строка до конца предложения с датой и соседние заголовки, без описательных предложений."""
    lines = (cv_text or "").split("\n")
    jobs = []
    for i, line in enumerate(lines):
        matches = list(_PERIOD.finditer(line))
        for index, m in enumerate(matches):
            start = _ordinal(int(m.group("y1")), _month(m.group("m1")))
            if m.group("now"):
                end = today.year + (today.month - 1) / 12
            elif m.group("y2"):
                end = _ordinal(int(m.group("y2")), _month(m.group("m2")))
            else:
                end = _ordinal(int(m.group("y2b")), None)
            if end < start:
                continue
            around = [(_period_role_text(lines[j], matches, index, abbreviations) if j == i else lines[j])
                      for j in range(max(0, i - 1), min(len(lines), i + 3))
                      if len(lines[j]) <= 140 and (j == i or not _is_prose_line(lines[j], abbreviations))]
            jobs.append(Job(i + 1, start, end, " ".join(around)))
    return jobs


def specialty_stems(specialty: str, generic: frozenset[str] = GENERIC_ROLE_WORDS) -> list[str]:
    """Стемы (5 знаков) значимых слов специальности: «Senior IT Recruiter» → ['recru']."""
    words = re.findall(r"[^\W\d_]{4,}", (specialty or "").lower())
    return sorted({w[:5] for w in words if w not in generic})


def specialty_years(cv_text: str, specialty: str, today: date, generic: frozenset[str] = GENERIC_ROLE_WORDS) -> int:
    """Полных лет по должностям специальности (объединение периодов, перекрытия не считаются дважды). 0 — нет подходящих периодов."""
    stems = specialty_stems(specialty, generic)
    if not stems:
        return 0
    spans = sorted((j.start, j.end) for j in parse_jobs(cv_text, today) if any(s in j.role_text.lower() for s in stems))
    total, cur_start, cur_end = 0.0, None, None
    for start, end in spans:
        if cur_end is None or start > cur_end:
            if cur_end is not None:
                total += cur_end - cur_start
            cur_start, cur_end = start, end
        else:
            cur_end = max(cur_end, end)
    if cur_end is not None:
        total += cur_end - cur_start
    return int(total + 1e-9)


_YEARS_REQ = re.compile(r"(?:(?<!\w)от\s+)?(\d{1,2})\s*\+?\s*(?:-\s*\d{1,2}\s*)?(?:лет|года|год|years?|yrs?)\b", re.IGNORECASE)
_EXPERIENCE_WORD = re.compile(r"опыт|стаж|experience", re.IGNORECASE)


def required_years(vacancy_text: str) -> int | None:
    """Срок опыта в годах, который строго называет вакансия (наименьшее из названных): в одном предложении/строке есть
    «опыт/experience» и «N лет/years». `None` — вакансия срок не требует."""
    found = []
    for chunk in re.split(r"[\n.;!?]", vacancy_text or ""):
        if _EXPERIENCE_WORD.search(chunk):
            found += [int(m.group(1)) for m in _YEARS_REQ.finditer(chunk)]
    return min(found) if found else None


# ------------------------------------------------------------------ сила совпадения ------------------------------------------------------------------

def evidence_count(score: float, steps: Sequence[tuple[int, int]] = STRENGTH_STEPS) -> int:
    """Число доказательств по оценке совпадения 0..100: первая ступень (порог, число), для которой score >= порога; ниже всех — 0."""
    for threshold, count in sorted(steps, reverse=True):
        if score >= threshold:
            return count
    return 0


def single_fact_cfg(cfg: BuilderConfig) -> BuilderConfig:
    """#270: конфиг для письма с ОДНИМ фактом — абзац из строки CV целиком: больше фраз и длиннее допустимый перечень (из `single_*`).
    `single_whole_line` выключен — тот же `cfg`."""
    if not cfg.single_whole_line:
        return cfg
    return replace(cfg, max_sentences=max(1, cfg.single_max_sentences), max_list_items=max(2, cfg.single_max_list_items), whole_line=True)


def evidence_cap(length: str | None, cfg: BuilderConfig) -> int:
    """Потолок доказательств по `length` манеры (решение 22); нет манеры или значения нет в таблице — потолок `length_default`; не больше `max_evidence`."""
    cap = cfg.length_caps.get(length or "", cfg.length_caps.get(cfg.length_default, cfg.max_evidence))
    return max(0, min(cap, cfg.max_evidence))


def render_intro(template: str, values: dict[str, str]) -> str | None:
    """Шаблон представления с подставленными значениями; нужного значения нет (срок, вакансия) — None (берётся обычное представление)."""
    out = template
    for key in PLACEHOLDERS:
        token = "{" + key + "}"
        if token in out:
            if not values.get(key):
                return None
            out = out.replace(token, values[key])
    return out


def similarity(a: str, b: str) -> float:
    """Доля общих слов (стемы 5 знаков) двух строк: Жаккар. 1.0 — одни и те же слова."""
    sa, sb = _stems(a), _stems(b)
    return len(sa & sb) / len(sa | sb) if sa | sb else 0.0


def order_by_duties(numbers: Sequence[int], duties: Sequence[Sequence[int]]) -> list[int]:
    """#265: порядок строк по обязанностям вакансии. `duties` — номера строк CV, закрывающих каждую обязанность, обязанности по важности.
    Сначала по одной (лучшей — первой в списке обязанности) строке на каждую обязанность по порядку важности — так одна «универсальная» строка не забирает все места;
    затем остальные строки по обязанностям. Строка, не закрывающая ни одной обязанности, отбрасывается. Привязки нет (пустая или без
    единого номера) — порядок нейросети как был: сбой разбора ≠ вердикт «ничего не подходит»."""
    if not any(duties):
        return list(numbers)
    per_duty = [list(dict.fromkeys(d)) for d in duties]      # порядок внутри обязанности — как назвала нейросеть (лучшая первой); B104: общий порядок `numbers` с повторами её сдвигал
    out: list[int] = []
    for d in per_duty:                                  # по лучшей строке каждой обязанности
        first = next((n for n in d if n not in out), None)
        if first is not None:
            out.append(first)
    for d in per_duty:                                  # остальные строки, закрывающие обязанности
        out.extend(n for n in d if n not in out)
    return out


DEFAULT_SIMILARITY = 0.4


def rank_evidence(numbers: Sequence[int], facts: Sequence[Fact], similar: float = DEFAULT_SIMILARITY,
                  groups: Sequence[Sequence[int]] = (), duties: Sequence[Sequence[int]] = ()) -> list[Fact]:
    """Строки CV, названные нейросетью (по номерам, лучшие первыми), которые есть среди фактов. Почти одинаковая строка (общих слов не
    меньше `similar`, страховка) или та, что нейросеть пометила как строку с тем же смыслом (`groups`, только номера), пропускается:
    остаётся более сильная. `duties` (#265) — привязка строк к обязанностям вакансии: порядок по важности обязанностей, строки вне
    обязанностей не берутся (`order_by_duties`). Результат — очередь: если абзац не прошёл проверку, берётся следующий."""
    by_number = {f.number: f for f in facts}
    known = [[n for n in d if n in by_number] for d in duties]      # выдуманные номера не считаются привязкой (сбой ≠ «ничего не подходит»)
    numbers = order_by_duties(numbers, known)
    ranked: list[Fact] = []
    for n in numbers:
        fact = by_number.get(n)
        if fact is None or fact in ranked or any(similarity(fact.text, c.text) >= similar for c in ranked):
            continue
        if any(n in g and c.number in g for g in groups for c in ranked):
            continue
        ranked.append(fact)
    return ranked


# ------------------------------------------------------------------ имя, приветствие, представление ------------------------------------------------------------------

_TRANSLIT = {"а": "a", "б": "b", "в": "v", "г": "g", "д": "d", "е": "e", "ё": "e", "ж": "zh", "з": "z", "и": "i", "й": "y", "к": "k",
             "л": "l", "м": "m", "н": "n", "о": "o", "п": "p", "р": "r", "с": "s", "т": "t", "у": "u", "ф": "f", "х": "kh", "ц": "ts",
             "ч": "ch", "ш": "sh", "щ": "shch", "ъ": "", "ы": "y", "ь": "", "э": "e", "ю": "yu", "я": "ya"}


_RU_SURNAME_END = re.compile(r"(?:ов|ова|ев|ева|ёв|ёва|ин|ина|ский|ская|цкий|цкая|их|ых|ко|ук|юк|ой)$", re.IGNORECASE)
_RU_PATRONYMIC_END = re.compile(r"(?:ович|евич|ич|овна|евна|ична|инична)$", re.IGNORECASE)


def first_name(full_name: str, russian: bool) -> str:
    """Имя для представления: одно слово или «имя фамилия» — первое; в полном русском ФИО — по позиции отчества. Если первое
    слово похоже на фамилию, а второе — нет, порядок неоднозначен и возвращается пустое имя; для английского — транслитерация."""
    words = (full_name or "").split()
    name = words[0] if words else ""
    if re.search(r"[А-Яа-яЁё]", full_name or ""):
        if len(words) == 3 and _RU_PATRONYMIC_END.search(words[1]):
            name = words[0]
        elif len(words) == 3 and _RU_PATRONYMIC_END.search(words[2]):
            name = words[1]
        elif ((len(words) == 2 and _RU_SURNAME_END.search(words[0]) and not _RU_SURNAME_END.search(words[1]))
              or len(words) > 2):
            name = ""
    if russian or not re.search(r"[А-Яа-яЁё]", name):
        return name
    out = "".join(_TRANSLIT.get(ch.lower(), ch) for ch in name)
    return out[:1].upper() + out[1:]


def letter_name(profile, russian: bool) -> str:
    """Точное имя из поля профиля для языка письма; у старых профилей — прежний запасной разбор `name`."""
    explicit = getattr(profile, "letter_name_ru" if russian else "letter_name_en", "")
    if isinstance(explicit, str):
        explicit = " ".join(explicit.split())
        if explicit:
            return explicit
    return first_name(getattr(profile, "name", "") or "", russian)


def greeting(russian: bool, cfg: BuilderConfig, rng: random.Random, recruiter_name: str = "") -> str:
    """Официальное приветствие из набора вариантов; имя рекрутёра — если знаем."""
    word = rng.choice(cfg.greetings["ru" if russian else "en"])
    return f"{word}, {recruiter_name.strip()}!" if recruiter_name.strip() else f"{word}!"


def specialty_label(headline: str) -> str:
    """Специальность для представления: первый сегмент заголовка профиля («HR Tech PM | Lead | Ops» → «HR Tech PM»)."""
    return re.split(r"\s*[|/;]\s*", (headline or "").strip())[0].strip()


_DANGLING = re.compile(r"(?:^|(?<=\s))(?:at|@|from|for|with|в|на|из|для|c|с)\s*$", re.IGNORECASE)


def clean_specialty(text: str) -> str:
    """Специальность после удаления названия компании из заголовка («Recruiter at » → «Recruiter»): висящие предлоги и знаки по краям
    убираются. Пустая строка — специальности в представлении не пишем."""
    out = re.sub(r"[(\[]\s*[)\]]", " ", text or "")
    out = re.sub(r"\s+", " ", out).strip(" ,;:-–—|/")
    for _ in range(3):
        trimmed = _DANGLING.sub("", out).strip(" ,;:-–—|/")
        if trimmed == out:
            break
        out = trimmed
    return out


def verified_title(candidate: str, vacancy_text: str, max_len: int = 100) -> str:
    """Название роли из поста (12а): нейросеть приводит его к именительному падежу, код принимает, только если слова те же: каждое слово
    названия совпадает по основе (первые 5 знаков; короткие слова целиком) со словом текста вакансии. Иначе "" (в представлении будет
    нейтрально «на вашу вакансию»)."""
    cand = re.sub(r"\s+", " ", (candidate or "").strip(" \t\"'«»“”"))
    if not cand or len(cand) > max_len:
        return ""
    words = [w.lower() for w in _tokens(cand)]
    if not words:
        return ""
    post = {w.lower() for w in _tokens(vacancy_text)}
    post_stems = {w[:5] for w in post}
    for w in words:
        if (w[:5] not in post_stems) if len(w) >= 5 else (w not in post):
            return ""
    return cand


def profession_phrase(specialty: str, russian: bool, cfg: BuilderConfig | None = None) -> str:
    """Профессия для срока («рекрутинге» / «recruitment») по специальности; стаж в профессии, а не на должности лида. Нет в таблице: «этой сфере»."""
    cfg = cfg or BuilderConfig()
    low = (specialty or "").lower()
    for stem, ru, en in cfg.profession_phrases:
        if stem in low:
            return ru if russian else en
    return "этой сфере" if russian else "this field"


def introduction(name: str, specialty: str, years: int | None, russian: bool, title: str = "", cfg: BuilderConfig | None = None,
                 rng: random.Random | None = None) -> str:
    """Представление: как зовут, специальность, годы (если `years`) и ОБЯЗАТЕЛЬНО на какую вакансию откликаемся: название дословно из
    вакансии; нет названия — «на вашу вакансию». Без имени представление начинается со специальности, без обоих — только с вакансии.
    Формулировка и порядок (имя первым или вакансия первой) — случайно из наборов."""
    cfg = cfg or BuilderConfig()
    rng = rng or random.Random(0)
    lang = "ru" if russian else "en"
    clean_title = (re.sub(r"\s+", " ", (title or "").strip()))
    clean_title = clean_title[:1].upper() + clean_title[1:]
    if templates := cfg.intro_templates.get(lang):          # шаблон установки (правка человека): нужного значения нет — обычное представление
        rendered = render_intro(rng.choice(templates), {"name": name, "specialty": specialty, "years": str(years or ""),
                                                     "years_text": years_phrase(years, russian) if years else "", "title": clean_title})
        if rendered:
            return rendered
    if russian:
        who = (f"Меня зовут {name}, я {specialty}." if specialty else f"Меня зовут {name}.") if name else (
            f"Я {specialty}." if specialty else "")
        if years and who:
            who += f" В {profession_phrase(specialty, True, cfg)} {years_phrase(years, True)}."
    else:
        who = (f"My name is {name}, I am a {specialty}." if specialty else f"My name is {name}.") if name else (
            f"I am a {specialty}." if specialty else "")
        if years and who:
            who += f" {years_phrase(years, False)} in {profession_phrase(specialty, False, cfg)}."
    with_title, without = rng.choice(cfg.vacancy_lines["ru" if russian else "en"])
    clean = re.sub(r"\s+", " ", (title or "").strip())
    clean = clean[:1].upper() + clean[1:]
    vacancy = with_title.format(title=clean) if clean else without
    first, second = (who, vacancy) if rng.random() < 0.5 else (vacancy, who)
    return " ".join(part for part in (first, second) if part)


def years_phrase(n: int, russian: bool) -> str:
    """Срок со склонённым словом: «1 год» / «2 года» / «5 лет» / «1 year» / «6 years» (плейсхолдер `{years_text}` шаблона представления)."""
    return f"{n} {_ru_years(n)}" if russian else f"{n} {'year' if n == 1 else 'years'}"


def _ru_years(n: int) -> str:
    if n % 10 == 1 and n % 100 != 11:
        return "год"
    if n % 10 in (2, 3, 4) and n % 100 not in (12, 13, 14):
        return "года"
    return "лет"


def is_adjacent(vacancy_title: str, specialty: str, generic: frozenset[str] = GENERIC_ROLE_WORDS) -> bool:
    """Вакансия на смежную должность: в её названии нет ни одного значимого слова специальности."""
    stems = specialty_stems(specialty, generic)
    return bool(stems) and not any(s in (vacancy_title or "").lower() for s in stems)


# ------------------------------------------------------------------ проверка абзаца ------------------------------------------------------------------

def _tokens(text: str) -> list[str]:
    """Слова без цифр и подчёркиваний; дефисные составные («C-level», «код-ревью») режутся на части."""
    return re.findall(r"[^\W\d_]+", text or "")


def _stems(text: str, n: int = 5, min_len: int = 3) -> set[str]:
    return {w.lower()[:n] for w in _tokens(text) if len(w) >= min_len}


def specialty_first(duties, headline: str, generic: Sequence[str], stop_stems: Sequence[str]):
    excluded = {w.lower()[:5] for w in generic} | {w.lower()[:5] for w in stop_stems}
    segments = [{w.lower()[:5] for w in re.findall(r"[^\W\d_]{4,}", part)} - excluded for part in re.split(r"[/|;,—–()]", headline or "")]
    segments = [s for s in segments if s]
    flagged = [(duty, any(segment <= _stems(duty if isinstance(duty, str) else duty[0]) for segment in segments)) for duty in duties]
    flagged.sort(key=lambda item: not item[1])
    return [d for d, _ in flagged], [flag for _, flag in flagged]


def _cyrillic_share(text: str) -> float:
    letters = re.findall(r"[^\W\d_]", text or "")
    return sum(1 for ch in letters if "а" <= ch.lower() <= "я" or ch.lower() == "ё") / len(letters) if letters else 0.0


def marker_hits(text: str, markers: Sequence[str] = AI_MARKERS) -> list[str]:
    found: list[str] = []
    for marker in markers:
        try:
            for m in re.finditer(marker, text or "", re.IGNORECASE):
                snippet = (m.group().strip() or m.group())[:40]
                if snippet not in found:
                    found.append(snippet)
        except re.error:
            continue
    return found


def digit_hits(text: str) -> list[str]:
    """Цифры и числа словом («три», «two»): в доказательствах чисел нет вообще."""
    found = re.findall(r"(?<![^\W\d_])\d+(?:[.,]\d+)*", text or "")          # «L2», «C1» из строки CV — названия, не числа
    for word in re.findall(r"[^\W\d_]+", text or ""):
        if NUMBER_WORD_RE.match(word):
            found.append(word.lower())
    return found


def _concepts(text: str, groups: Sequence[Sequence[str]]) -> set[int]:
    low = (text or "").lower()
    return {i for i, group in enumerate(groups) if any(stem in low for stem in group)}


def new_terms(paragraph: str, source_line: str, vacancy_text: str, cfg: BuilderConfig, cv_text: str = "") -> list[str]:
    """Названия, должности и домены в абзаце, которых нет в исходной строке CV.
    (а) имя собственное (с заглавной в середине предложения) и, в русском абзаце, слово латиницей, которых нет в строке;
    (б) понятие из словаря доменов/должностей (группы синонимов ru+en), которого нет в строке;
    (в) только когда абзац и строка на одном языке: слово из вакансии (6+ знаков), которого нет ни в строке, ни во всём CV.
    Сверка по стемам (5 знаков), склонения не мешают."""
    src = _stems(source_line, min_len=2)
    cross = (_cyrillic_share(paragraph) >= 0.5) != (_cyrillic_share(source_line) >= 0.5)      # письмо и строка CV на разных языках
    ru_paragraph = _cyrillic_share(paragraph) >= 0.5
    bad: list[str] = []
    seen: set[str] = set()

    def add(word: str) -> None:
        if word.lower() not in seen:
            seen.add(word.lower())
            bad.append(word)

    for sentence in re.split(r"(?<=[.!?])\s+", paragraph or ""):
        words = re.findall(r"[A-Za-zА-Яа-яЁё][\w+#-]*", sentence)
        for pos, word in enumerate(words):
            parts = [w.lower()[:5] for w in _tokens(word) if len(w) >= 2]
            if parts and all(p in src for p in parts):
                continue
            latin = bool(re.search(r"[A-Za-z]{2,}", word))
            if (ru_paragraph and latin) or (pos > 0 and word[:1].isupper() and len(word) > 2):
                add(word)
    para_concepts = _concepts(paragraph, cfg.domain_groups)
    source_concepts = _concepts(source_line, cfg.domain_groups)
    for i in sorted(para_concepts - source_concepts):
        word = next((w for w in re.findall(r"[^\W\d_][\w-]*", paragraph) if any(st in w.lower() for st in cfg.domain_groups[i])), cfg.domain_groups[i][0])
        add(word)
    if not cross:
        vac, cv_vocab = _stems(vacancy_text), _stems(cv_text) | src
        for word in _tokens(paragraph):
            low = word.lower()
            if len(word) >= 6 and low[:5] in vac and low[:5] not in cv_vocab:
                add(word)
    return bad


def evaluative_hits(paragraph: str, source_line: str, stems: Sequence[str] = EVALUATIVE_STEMS) -> list[str]:
    """Оценочные слова и наречия («быстро», «стабильно», «в сжатые сроки», «directly»), которых нет в исходной строке: домыслы при перефразе.
    Количества удаляются из исходных строк до перефраза (4а), поэтому исключений нет."""
    src = (source_line or "").lower()
    found: list[str] = []
    for stem in stems:
        for m in re.finditer(rf"\b{re.escape(stem)}\w*", (paragraph or "").lower()):
            if stem not in src and m.group() not in found:
                found.append(m.group())
    return found


def self_emphasis_hits(paragraph: str, source_line: str, words: Sequence[str] = SELF_EMPHASIS) -> list[str]:
    """Усилители самостоятельности («сам», «лично», «myself»…) в абзаце, которых нет в исходной строке: домысел о роли. Только перечисленные
    формы, по границе слова («сам» не ловит «самый», «само собой»)."""
    def has(word: str, text: str) -> bool:
        return re.search(rf"(?<!\w){re.escape(word)}(?!\w)", text or "", re.IGNORECASE) is not None
    return [w for w in words if has(w, paragraph) and not has(w, source_line)]


_LEADING_PRONOUNS = frozenset({"i", "we", "my", "our", "я", "мы", "мой", "моя", "мои", "это", "also", "then", "ещё", "еще", "также"})


def opening_word(paragraph: str) -> str:
    """Первое значимое слово абзаца (без местоимений «I/Я/we/…»), стем 5 знаков, нижний регистр."""
    for word in _tokens(paragraph):
        if word.lower() not in _LEADING_PRONOUNS and len(word) >= 3:       # предлоги («С нуля») пропускаются
            return word.lower()[:5]
    return ""


def repeated_phrase(paragraph: str, taken: Sequence[str], n: int = 3) -> str:
    """Оборот из `n` слов подряд (по основам), который уже был в другом абзаце письма («Раньше этого не было» дважды); "" — нет повтора."""
    def grams(text: str) -> set[tuple[str, ...]]:
        words = [w.lower()[:5] for w in _tokens(text)]
        return {tuple(words[i:i + n]) for i in range(len(words) - n + 1)}
    seen = set().union(*(grams(t) for t in taken)) if taken else set()
    for gram in grams(paragraph):
        if gram in seen:
            return " ".join(gram)
    return ""


def opening_problem(paragraph: str, taken: Sequence[str], link_phrase: str = "") -> str:
    """Начало абзаца повторяет начало другого абзаца письма или глагол связки про смежную должность («Занимался… Занимался…»); "" — нормально.
    `taken` — тексты уже принятых абзацев."""
    word = opening_word(paragraph)
    if not word:
        return ""
    if any(opening_word(t) == word for t in taken):
        return f"начало как у соседнего абзаца: {word}"
    if link_phrase and word in _stems(link_phrase, min_len=4):
        return f"начало повторяет связку: {word}"
    return ""


def connective_count(text: str, words: Sequence[str] = CONNECTIVE_WORDS) -> int:
    """Сколько раз в тексте встречаются слова-связки («Ещё», «Also»): по границе слова, без учёта регистра."""
    return sum(len(re.findall(rf"(?<![^\W\d_])(?:{w})(?![^\W\d_])", text or "", re.IGNORECASE)) for w in words)


def connective_problem(paragraph: str, taken: Sequence[str], words: Sequence[str] = CONNECTIVE_WORDS, limit: int = 1) -> str:
    """Связка «Ещё…» повторяется: всего в письме (принятые абзацы и этот) больше `limit` раз; "" — нормально. Один абзац сам по себе
    может нести связку, если в остальных её не было."""
    total = connective_count(paragraph, words) + sum(connective_count(t, words) for t in taken)
    return f"однообразная связка «Ещё/Also»: уже {total} раз(а) в письме, нужно не больше {limit}" if total > limit else ""


def shared_topics(paragraph: str, taken: Sequence[str], stop: Sequence[str] = REPEAT_STOP_STEMS, min_len: int = 5) -> list[str]:
    """Содержательные слова абзаца (от `min_len` знаков, стем 5 знаков, без общих слов профессии `stop`), которые уже есть в одном
    из принятых абзацев письма: тема/ключевые слова повторяются («требования» дважды, «fintech, iGaming» дважды)."""
    def content(text: str) -> dict[str, str]:
        out: dict[str, str] = {}
        for word in _tokens(text):
            stem = word.lower()[:5]
            if len(word) >= min_len and stem not in stop and not any(x.startswith(stem) for x in stop):
                out.setdefault(stem, word)
        return out
    mine = content(paragraph)
    best: list[str] = []
    for other in taken:
        theirs = content(other)
        shared = [mine[stem] for stem in mine if stem in theirs]
        if len(shared) > len(best):
            best = shared
    return best


def topic_problem(paragraph: str, taken: Sequence[str], stop: Sequence[str] = REPEAT_STOP_STEMS, min_shared: int = 2) -> str:
    """19б: абзац повторяет тему другого абзаца письма (общих содержательных слов не меньше `min_shared`); "" — нормально."""
    shared = shared_topics(paragraph, taken, stop)
    return f"тема уже была в другом абзаце письма: {', '.join(shared)}" if len(shared) >= min_shared else ""


JUDGE_CLASSES = {1: "новый факт", 2: "завышение роли", 3: "подмена смысла"}


_SELF_NEGATION = re.compile(r"пропуск\s+детал|не\s+(?:является\s+)?расхожден|не\s+новый\s+факт|не\s+(?:является\s+)?ошибк|omission|"
                             r"not\s+a\s+discrepancy|не\s+считается", re.IGNORECASE)


def parse_judge(reply: str) -> list[str] | None:
    """Ответ судьи смысла (14в): JSON {"ok": bool, "issues": [{"class": 1|2|3, "text": "...", "is_discrepancy": bool}]}. Классы: 1 новый факт;
    2 завышение роли/уровня; 3 подмена или переворот смысла. Отказ — только если есть хотя бы один issue с `is_discrepancy=true` одного из трёх
    классов (нет поля — считается true); issue, который сам себя отрицает («пропуск деталей», «не расхождение», «omission»), не отказ.
    `[]` — абзац проходит; список «класс N (название): текст» — расхождения; `None` — ответ не разобран (сбой ≠ «чисто»: без подтверждения
    абзац не идёт). Строки вместо объектов принимаются как расхождения (если не самоотрицание)."""
    m = re.search(r"\{.*\}", reply or "", re.DOTALL)
    if not m:
        return None
    try:
        data = json.loads(m.group())
    except ValueError:
        return None
    if not isinstance(data, dict):
        return None
    ok = data.get("ok")
    raw = data.get("issues") or []
    issues: list[str] = []
    for item in raw:
        if isinstance(item, dict):
            text = str(item.get("text") or "").strip()
            try:
                cls = int(item.get("class"))
            except (TypeError, ValueError):
                cls = 0
            flag = item.get("is_discrepancy")
            if cls in JUDGE_CLASSES and flag is not False and not _SELF_NEGATION.search(text):
                issues.append(f"класс {cls} ({JUDGE_CLASSES[cls]}): {text or 'расхождение не названо'}")
        elif str(item).strip() and not _SELF_NEGATION.search(str(item)):
            issues.append(str(item).strip())
    if issues:
        return issues
    if ok is False and not raw:
        return ["расхождение не названо"]
    if ok is True or ok is False:
        return []                          # расхождений нужных классов нет (issue с is_discrepancy=false / самоотрицанием не отказ)
    return None


def longest_list(paragraph: str) -> int:
    """Самый длинный перечень в абзаце: число элементов через запятую / «и» / «and» / «;» в одной фразе."""
    best = 0
    for sentence in re.split(r"(?<=[.!?])\s+", paragraph or ""):
        best = max(best, len([x for x in re.split(r",|;|\s+и\s+|\s+and\s+", sentence) if x.strip()]))
    return best


def check_paragraph(paragraph: str, source_line: str, vacancy_text: str, cfg: BuilderConfig, cv_text: str = "") -> list[str]:
    """Причины отказа абзацу-доказательству; пусто — прошёл. Проверка кодом, без нейросети."""
    problems = []
    if not (paragraph or "").strip():
        return ["пусто"]
    if digits := digit_hits(paragraph):
        problems.append(f"цифры: {', '.join(digits)}")
    if markers := marker_hits(paragraph, cfg.ai_markers):
        problems.append(f"маркеры нейросети: {', '.join(markers)}")
    if len([x for x in re.split(r"(?<=[.!?])\s+", paragraph.strip()) if x]) > cfg.max_sentences:
        problems.append(f"длиннее {cfg.max_sentences} фраз")
    if (items := longest_list(paragraph)) > max(cfg.max_list_items, longest_list(source_line) + 1):
        problems.append(f"перечень из {items} элементов, в строке CV меньше: не добавляй элементов")
    if evaluative := evaluative_hits(paragraph, source_line, cfg.evaluative_stems):
        problems.append(f"оценочные слова, которых нет в строке: {', '.join(evaluative)}")
    if emphasis := self_emphasis_hits(paragraph, source_line, cfg.self_emphasis):
        problems.append(f"усилитель не из CV: {', '.join(emphasis)}")
    if terms := new_terms(paragraph, source_line, vacancy_text, cfg, cv_text):
        problems.append(f"нет в строке CV: {', '.join(terms)}")
    return problems


def verbatim_paragraph(line: str, cfg: BuilderConfig) -> str:
    """Абзац из самой строки CV почти дословно (#266), кодом: пробелы и маркеры списка убраны, тире → запятая, первая
    буква заглавная, точка в конце, не больше `max_sentences` фраз. Строка вида «Метка: текст» → пусто (дословно не берётся). Длинный перечень урезает `trim_lists` до 3 первых (строка приходит замаскированной). Типографика кавычек — `finalize` письма. Пусто — строка не годится."""
    text = re.sub(r"\s+", " ", (line or "").strip(" \t•·*-–—"))
    text = re.sub(r"\s*[—–]\s*|\s+-\s+", ", ", text)
    text = text.strip(" ,;")
    if re.search(r"(?<=[^\W\d_]):(?=\s|$)", text):
        return ""      # «Метка: текст»: метка в письме читается рублено — такую строку дословно не берём
    text = trim_lists(text, cfg.max_list_items, cfg.list_keep, abbreviations=cfg.abbreviations)      # тире стали запятыми: перечень мог вырасти
    sentences = [x for x in re.split(r"(?<=[.!?…])\s+", text) if x]
    text = " ".join(sentences[:max(1, cfg.max_sentences)]).rstrip(" ,;")
    if not text:
        return ""
    text = text[0].upper() + text[1:]
    return text if text[-1] in ".!?…" else text + "."


def cv_for_language(cv_texts: Sequence[str], russian: bool) -> str | None:
    """Из текстов CV профиля — тот, что на языке письма (язык — по тексту, не по имени файла); `None` — такого CV нет."""
    for text in cv_texts:
        if (_cyrillic_share(text) >= 0.5) == russian:
            return text
    return None


# ------------------------------------------------------------------ сборка ------------------------------------------------------------------

def closing(russian: bool, cfg: BuilderConfig, rng: random.Random) -> str:
    return rng.choice(cfg.closings["ru" if russian else "en"])


def shuffled(items: Sequence, rng: random.Random) -> list:
    out = list(items)
    rng.shuffle(out)
    return out


def assemble(greet: str, intro: str, paragraphs: Sequence[str], end: str, extras: Sequence[str] = ()) -> str:
    """Письмо: приветствие, представление, доказательства (каждое отдельным абзацем), кодовые строки (формат/локация, «резюме во
    вложении»), завершение."""
    blocks = [greet, intro, *[p.strip() for p in paragraphs if p and p.strip()], *[x.strip() for x in extras if x and x.strip()], end]
    return "\n\n".join(b.strip() for b in blocks if b and b.strip())


def build_letter(*, russian: bool, name: str, headline: str, cv_text: str, vacancy_text: str, vacancy_title: str,
                 paraphrase: Callable[[Fact, list[str]], str], evidence: Sequence[Fact], today: date,
                 cfg: BuilderConfig, rng: random.Random, recruiter_name: str = "", adjacent: bool | None = None,
                 want: int | None = None, title: str = "", judge: Callable[[Fact, str], list[str] | None] | None = None,
                 mask: Callable[[str], str] | None = None, leaks: Callable[[str], list[str]] | None = None,
                 extras: Sequence[str] = (), specialty: str | None = None, finalize: Callable[[str], str] | None = None,
                 single: bool = False, answers: Sequence[Fact] = (), groups: Sequence[Sequence[int]] = (),
                 preferred_name: str = "") -> tuple[str, dict]:
    """Собрать письмо. `paraphrase(fact, problems)` — перефраз одной строки (нейросеть снаружи); `problems` — причины прошлого отказа
    для повтора. Абзац, не прошедший проверку после одного повтора, выбрасывается. Смежная должность (`adjacent`; None — считает код по
    названию вакансии): фразу про схожий функционал ставит код перед первым оставшимся доказательством. `mask(строка CV)` — строка с
    замаскированными названиями работодателей (в письме их нет): нейросеть, проверки и судья видят только её; `leaks(абзац)` — названия
    компаний, оставшиеся в абзаце (отказ). `extras` — кодовые строки перед завершением. Возвращает (письмо, отчёт); `report["evidence"]` —
    число принятых доказательств (0 — «мало фактов»). `single` (#270): в письме один факт — абзац из строки целиком, лимиты фраз и перечня
    из `single_*` (`single_fact_cfg`); перефраз получает тот же режим снаружи."""
    if single:
        cfg = single_fact_cfg(cfg)
    specialty = specialty_label(headline) if specialty is None else specialty        # `specialty` — уже очищенная от названий компаний
    if adjacent is None:
        adjacent = is_adjacent(vacancy_title, specialty, cfg.generic_role_words)
    need = required_years(vacancy_text)
    years = specialty_years(cv_text, specialty, today, cfg.generic_role_words) if need is not None else None
    if years is not None and years < need:
        years = None                       # опыта меньше, чем требует вакансия: срок в представлении не пишем
    report: dict = {"specialty": specialty, "adjacent": adjacent, "years": years, "single": single and cfg.single_whole_line and bool(evidence), "paragraphs": []}
    want = len(evidence) if want is None else want       # `evidence` — очередь по силе; не прошёл проверку — берём следующий
    link = rng.choice(cfg.adjacent_intro['ru' if russian else 'en']) if adjacent else ""
    results: list[str] = []

    def code_problems(candidate: str, source: str) -> list[str]:
        """Проверки кодом абзаца (без судьи): сам абзац, компании/имя, начало, связки, повторы оборотов и темы."""
        found = check_paragraph(candidate, source, vacancy_text, cfg, cv_text)
        if leaks and (names := leaks(candidate)):
            found.append(f"запрещено в письме (название компании или имя кандидата): {', '.join(names)}")
        if not found and (opening := opening_problem(candidate, results, link)):
            found = [opening]
        if not found and (conn := connective_problem(candidate, results, cfg.connective_words, cfg.max_connectives)):
            found = [conn]
        if not found and (phrase := repeated_phrase(candidate, results)):
            found = [f"оборот уже был в письме: «{phrase}»"]
        if not found and (topic := topic_problem(candidate, results, cfg.repeat_stop_stems, cfg.repeat_shared_min)):
            found = [topic]
        return found

    tried_answers: set[int] = set()
    answer_accepted = False
    accepted_answer: Fact | None = None
    for fact, is_answer in [(f, True) for f in answers] + [(f, False) for f in evidence]:
        if len(results) >= want:
            break
        if is_answer:
            if answer_accepted or fact.number in tried_answers:
                continue
            tried_answers.add(fact.number)
        elif fact.number in tried_answers or accepted_answer is not None and (similarity(fact.text, accepted_answer.text) >= DEFAULT_SIMILARITY
                or any(fact.number in group and accepted_answer.number in group for group in groups)):
            continue
        problems: list[str] = []
        text, history = "", []
        masked = mask(fact.text) if mask else fact.text
        shown = Fact(fact.number, trim_lists(masked, cfg.max_list_items, cfg.list_keep, abbreviations=cfg.abbreviations), fact.stripped)      # перечень урезан кодом (15а)
        verbatim = verbatim_tried = fatal = False
        for _ in (1, 2):
            text = paraphrase(shown, problems).strip()
            problems = code_problems(text, shown.text)
            if not problems and judge is not None:           # узкая проверка смысла: абзац против своей строки CV (после кодовой)
                verdict = judge(shown, text)
                if verdict is None:
                    problems, fatal = ["смысл: не подтверждён (сбой проверки)"], True
                elif verdict:
                    problems = [f"смысл: {x}" for x in verdict]
            history.append((text, list(problems)))
            if not problems or fatal:
                break
        masked_company = masked != fact.text      # маска что-то заменила (название работодателя): дословный абзац получился бы с дырой/плейсхолдером
        if fatal:
            logging.getLogger("jobbot").warning("[letter_build] судья не ответил по строке %s: дословный ход не применяется, берём следующую", fact.number)
        if problems and cfg.verbatim_fallback and not masked_company and not fatal and not fact.stripped:      # после удаления чисел нужна грамматическая правка
            verbatim_tried = True
            text = verbatim_paragraph(shown.text, cfg)
            problems = code_problems(text, shown.text) if text else ["пусто"]
            history.append((text, [f"дословно: {x}" for x in problems]))
            verbatim = not problems
        ok = not problems
        report["paragraphs"].append({"line": fact.number, "ok": ok, "attempts": len(history) - (1 if verbatim_tried else 0), "verbatim_tried": verbatim_tried, "history": history, "verbatim": ok and verbatim, **({"answer": True} if is_answer else {})})
        if ok:
            results.append(text)
            if is_answer:
                answer_accepted = True
                accepted_answer = fact
    report["evidence"] = len(results)
    if finalize is not None:
        results = [finalize(t) for t in results]                  # типографика только в абзацах нейросети: имя и название вакансии не трогаем
    kept = results[:1] + shuffled(results[1:], rng) if answer_accepted else shuffled(results, rng)
    if adjacent and kept:
        kept[0] = f"{link} {kept[0]}"
    intro = introduction(" ".join(preferred_name.split()) or first_name(name, russian), specialty, years, russian, title, cfg, rng)
    report["intro"] = intro
    letter = assemble(greeting(russian, cfg, rng, recruiter_name), intro,
                      kept, closing(russian, cfg, rng), extras)
    return letter, report
