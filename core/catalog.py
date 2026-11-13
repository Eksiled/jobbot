"""Каталог каналов: жанровый детектор «это вакансия» + качество канала.

Чистые функции (без сети/БД/LLM) — тестируемо, по дисциплине проекта.

Adult-набор и OTC-спам маскируются под вакансии рекрутера и попадали в HR-каталог,
поэтому для них применяется отдельное анти-жанровое вето.

Жанр определяется структурой вакансии: полями, наймом в начале, зарплатой,
контактом для отклика и карточкой. Формы «вакансия» объединяются при подсчёте
маркеров прозы; заголовки статей требуют сильной структуры, соискатели исключаются.

ОТЛИЧИЕ ОТ `part_tg_monitor/channel_value.py`: тот оценивает канал под ОДИН профиль
(HR-релевантность конкретного пользователя). Здесь — ЖАНРОВАЯ оценка, независимая от
направления: «постит ли канал вакансии вообще». Нужна для каталога по ВСЕМ направлениям
(HR/PM/dev/marketing…), из которого при онборде выдаётся выборка под профиль.

Почему это отдельная ось (замер 05.11): discovery оценивал кандидата только по HR и
ставил `tier=skip` — так были выброшены 212 job-каналов других направлений
(@blockchain_vacancies и т.п.). Жанровая оценка их сохраняет, а направление проставляется
отдельным шагом по постам канала.
"""
from __future__ import annotations

import math
import re
from collections import Counter
from collections.abc import Iterable, Mapping
from urllib.parse import unquote, urlsplit

from core.text_match import _kw_hit, kw_pattern

DEFAULT_EMPLOYER_HOSTS = (
    'greenhouse.io', 'lever.co', 'ashbyhq.com', 'workable.com', 'recruitee.com',
    'smartrecruiters.com', 'bamboohr.com', 'teamtailor.com', 'breezy.hr',
    'personio.de', 'personio.com', 'jobvite.com', 'myworkdayjobs.com', 'icims.com',
    'hh.ru', 'hh.kz', 'hh.uz', 'hh.by', 'headhunter.ge', 'career.habr.com',
    'linkedin.com', 'lnkd.in',
)

_TAIL_URL = re.compile(r'(?<![\w@.-])(?:https?://)?(?:[a-z0-9-]+\.)+[a-z]{2,}(?::\d+)?(?:[/?#][^\s<>]*)?', re.I)
_BARE_URL_TLDS = frozenset((
    'com', 'net', 'org', 'info', 'biz', 'io', 'ai', 'app', 'dev', 'co', 'me',
    'pro', 'jobs', 'career', 'careers', 'work', 'works', 'tech', 'online', 'site',
    'website', 'club', 'link', 'global', 'xyz', 'top', 'space', 'store', 'shop',
    'live', 'team', 'group', 'agency', 'digital', 'network', 'cloud', 'inc',
    'ltd', 'company', 'events', 'academy', 'school', 'ph', 'so', 'gg', 'ly',
    'to', 'cc', 'tv', 'fm',
))
_TAIL_CONTACT = re.compile(r'(?<![\w@])(?:[\w.+-]+@[\w.-]+\.[a-z]{2,}|(?:mailto:|tel:|tg://)\S+|\+\d[\d ()-]{5,}\d|(?:телефон|тел|tel|phone)[.:]?\s*\+?\d[\d ()-]{5,}\d|\d{10,15}(?!\d))', re.I)
_MENTION = re.compile(r'(?<![\w@])@[a-z0-9_]+', re.I)
_EMAIL = re.compile(r'(?<![\w@])[\w.+-]+@[\w.-]+\.[a-z]{2,}', re.I)
AGGREGATOR_MAX_ID_GAP = 20


def _mention_is_contact(line: str, match: re.Match, channel: str | None = None) -> bool:
    # Owner decision 13.11: the channel's own promotion is not a recruiter contact.
    return not channel or match.group().lstrip('@').casefold() != channel.lstrip('@').casefold()


def _self_telegram_link(value: str, channel: str | None) -> bool:
    if not channel:
        return False
    value = value.strip().strip('<>"\'()[]{}.,;!')
    try:
        parsed = urlsplit(value if '://' in value else '//' + value)
        host = (parsed.hostname or '').lower().rstrip('.').removeprefix('www.')
    except ValueError:
        return False
    if host not in ('t.me', 'telegram.me', 'telegram.dog'):
        return False
    parts = unquote(parsed.path).strip('/').split('/')
    if parts[0].lower() == 's':
        parts = parts[1:]
    return bool(parts and parts[0].casefold() == channel.lstrip('@').casefold()
                and (len(parts) == 1 or (len(parts) == 2 and parts[1].isdigit())))


def link_kind(url_or_text: str, *, employer_hosts) -> str | None:
    """Classify a link or contact as contact, employer, external, or unknown."""
    value = (url_or_text or '').strip().strip('<>"\'()[]{}.,;!')
    if _TAIL_CONTACT.fullmatch(value) or any(_mention_is_contact(value, m) for m in _MENTION.finditer(value) if m.span() == (0, len(value))):
        return 'contact'
    if not _TAIL_URL.fullmatch(value):
        return None
    try:
        parsed = urlsplit(value if '://' in value else '//' + value)
        host = (parsed.hostname or '').lower().rstrip('.')
    except ValueError:
        return None
    if host.startswith('www.'):
        host = host[4:]
    if any(host == h or host.endswith('.' + h) for h in ('t.me', 'telegram.me', 'telegram.dog')):
        return 'contact'
    path_segments = []
    for segment in unquote(parsed.path).lower().split('/'):
        if segment == '..':
            if path_segments:
                path_segments.pop()
        elif segment and segment != '.':
            path_segments.append(segment)
    def matches_host(item):
        entry_host, _, entry_path = str(item).strip().lower().removeprefix('www.').rstrip('/').partition('/')
        entry_host = entry_host.rstrip('.')
        if not entry_host or not (host == entry_host or host.endswith('.' + entry_host)):
            return False
        segments = unquote(entry_path).lower().split('/') if entry_path else []
        return path_segments[:len(segments)] == segments

    if any(matches_host(item) for item in employer_hosts):
        return 'employer'
    if not re.match(r'(?i)^(?:https?://|www\.)', value):
        original_tld = parsed.netloc.split(':', 1)[0].rsplit('.', 1)[-1]
        if original_tld != original_tld.lower() or not (
            len(original_tld) == 2 or original_tld in _BARE_URL_TLDS
        ):
            return None
    if (path_segments and path_segments[0] in (
        'careers', 'career', 'vacancies', 'vacancy', 'вакансии',
        'karriere', 'join-us', 'joinus',
    )) or host.split('.')[0] in ('careers', 'jobs'):
        return 'employer'
    return 'external'


def post_tail_kind(post: Mapping, *, employer_hosts, channel: str | None = None) -> str:
    """Use the last link/contact line among three: contact, external, then employer.

    Buttons decide only when no such line exists, with external, employer, contact
    precedence. Hidden links count only where their whole anchor text occurs.
    """
    if channel is None:
        match = re.fullmatch(r'@?([a-z0-9_]+)/\d+', str(post.get('id') or ''), re.I)
        if match:
            channel = match.group(1)
        else:
            link = str(post.get('link') or '')
            match = re.search(r'(?:^|//)(?:www\.)?(?:t\.me|telegram\.me|telegram\.dog)/(?:s/)?([a-z0-9_]+)/\d+(?:[/?#]|$)', link, re.I)
            channel = match.group(1) if match else None
    text = post.get('text') or ''
    lines = [line for line in text.splitlines() if line.strip()]
    for line in reversed(lines[-3:]):
        masked = list(line)
        has_email = False
        for match in _EMAIL.finditer(line):
            has_email = True
            masked[match.start():match.end()] = ' ' * (match.end() - match.start())
        urls = [m for m in _TAIL_URL.finditer(''.join(masked))
                if link_kind(m.group(), employer_hosts=employer_hosts) is not None]
        for match in urls:
            masked[match.start():match.end()] = ' ' * (match.end() - match.start())
        contact_text = ''.join(masked)
        kinds = {'contact'} if (has_email or _TAIL_CONTACT.search(contact_text) or any(
            _mention_is_contact(contact_text, m, channel) for m in _MENTION.finditer(contact_text)
        )) else set()
        kinds.update(kind for m in urls if not _self_telegram_link(m.group(), channel)
                     if (kind := link_kind(m.group(), employer_hosts=employer_hosts)) is not None)
        for link in post.get('links') or []:
            label = link.get('text') or ''
            if (label and not _self_telegram_link(link.get('url') or '', channel)
                    and re.search(r'(?<!\w)' + re.escape(label) + r'(?!\w)', line)):
                kind = link_kind(link.get('url') or '', employer_hosts=employer_hosts)
                if kind is not None:
                    kinds.add(kind)
        for kind in ('contact', 'external', 'employer'):
            if kind in kinds:
                return kind
    kinds = set()
    for button in post.get('buttons') or []:
        if not _self_telegram_link(button.get('url') or '', channel):
            kind = link_kind(button.get('url') or '', employer_hosts=employer_hosts)
            if kind is not None:
                kinds.add(kind)
    return next((kind for kind in ('external', 'employer', 'contact') if kind in kinds), 'none')


def aggregator_streak(posts: Iterable[Mapping], *, employer_hosts) -> int:
    """Return the longest chronological streak of posts with external tails."""
    def order(post):
        date = post.get('date')
        match = re.search(r'(\d+)$', str(post.get('id') or ''))
        return (date if isinstance(date, int) and not isinstance(date, bool) else 0,
                int(match.group(1)) if match else 0)
    longest = current = 0
    previous_id = None
    for post in sorted(posts, key=order):
        if not (str(post.get('text') or '').strip() or post.get('links') or post.get('buttons')):
            continue
        match = re.search(r'(?:^|/)(\d+)$', str(post.get('id') or ''))
        message_id = int(match.group(1)) if match else None
        if previous_id is not None and message_id is not None and abs(message_id - previous_id) > AGGREGATOR_MAX_ID_GAP:
            current = 0
        if message_id is not None:
            previous_id = message_id
        current = current + 1 if post_tail_kind(post, employer_hosts=employer_hosts) == 'external' else 0
        longest = max(longest, current)
    return longest


def is_aggregator(streak: int, *, min_streak_exclusive: int) -> bool:
    """Return whether the streak exceeds the aggregator threshold."""
    return streak > min_streak_exclusive

# Структура отличает объявления от прозы, где те же слова встречаются в статьях.
_LABELS = {
    "duties": ("обязанности",
        "задачи",
        "функционал",
        "что делать",
        "что нужно делать",
        "что предстоит делать",
        "чем предстоит заниматься",
        "чем заниматься",
        "что ты будешь делать",
        "что вы будете делать",
        "чем ты будешь заниматься",
        "чем вы будете заниматься",
        "основные задачи",
        "ключевые задачи",
        "зона ответственности",
        "направления ответственности",
        "основные направления ответственности",
        "обов'язки",
        "обовʼязки",
        "vazifalar",
        "responsibilities",
        "duties",
        "tasks",
        "what you will do",
        "what you'll do",
        "your role",
        "about the role",
        "key responsibilities",
        "job description",
        "job summary"),
    "reqs": ("требования",
        "ожидания",
        "мы ожидаем",
        "что мы ждем",
        "что мы ждём",
        "мы ждём",
        "мы ждем",
        "наш идеальный кандидат",
        "идеальный кандидат",
        "кого мы ищем",
        "кого ищем",
        "кто нам нужен",
        "будет плюсом",
        "плюсом будет",
        "нам важно",
        "что важно",
        "вимоги",
        "talablar",
        "requirements",
        "qualifications",
        "must have",
        "nice to have",
        "what we expect",
        "who you are",
        "skills",
        "about you",
        "опыт",
        "опыт работы",
        "experience"),
    "offer": ("условия",
        "условия работы",
        "мы предлагаем",
        "что мы предлагаем",
        "предлагаем",
        "что предлагаем",
        "что даём",
        "что мы даём",
        "что мы даем",
        "что ты получишь",
        "что вы получите",
        "бонусы",
        "умови",
        "ми пропонуємо",
        "sharoitlar",
        "we offer",
        "what we offer",
        "benefits",
        "perks",
        "conditions"),
    "format": ("формат",
        "формат работы",
        "график",
        "график работы",
        "занятость",
        "тип занятости",
        "локация",
        "город",
        "место работы",
        "формат роботи",
        "графік",
        "ish vaqti",
        "manzil",
        "location",
        "schedule",
        "employment",
        "employment type",
        "work format",
        "work model",
        "job type"),
    "pay": ("зарплата",
        "заработная плата",
        "зп",
        "з/п",
        "оклад",
        "вилка",
        "доход",
        "компенсация",
        "оплата",
        "заробітна плата",
        "maosh",
        "salary",
        "compensation",
        "pay",
        "rate"),
    "stack": ("стек", "stack", "tech stack", "уровень английского"),
    "company": ("компания",
        "о компании",
        "о нас",
        "вакансия",
        "должность",
        "позиция",
        "роль",
        "компанія",
        "посада",
        "kompaniya",
        "lavozim",
        "company",
        "about us",
        "about the company",
        "position",
        "positions",
        "role",
        "vacancy",
        "job title",
        "title"),
    "apply": ("контакты",
        "контакт",
        "отклик",
        "для отклика",
        "как откликнуться",
        "резюме",
        "связь",
        "aloqa",
        "contacts",
        "contact",
        "how to apply",
        "to apply",
        "apply",
        "send cv"),
}
_CORE = frozenset(("duties", "reqs", "offer", "format", "pay", "stack"))
_AUX = frozenset(("company", "apply"))


_STRICT_LABELS = frozenset(("опыт", "задачи", "ожидания", "формат", "график", "город",
    "доход", "оплата", "компенсация", "pay", "rate", "format", "experience", "skills",
    "tasks", "schedule", "location", "employment"))


def _label_pattern(labels: tuple[str, ...], *, core: bool) -> re.Pattern[str]:
    alternatives = "|".join(re.escape(label) for label in sorted(labels, key=len, reverse=True))
    broad = "|".join(re.escape(label) for label in sorted(set(labels) - _STRICT_LABELS, key=len, reverse=True))
    # Неоднозначные поля не принимают произвольный текст перед двоеточием.
    broad_line = rf"|(?:{broad})(?!\w)[^\n:]{{0,40}}:" if core and broad else ""
    return re.compile(
        rf"(?:^[^\w\n]{{0,8}}(?:{alternatives})(?!\w)"
        rf"(?:\s*[:—–-]|[^\n]{{0,30}}$)"
        rf"|^[^\w\n]{{0,8}}(?:{broad_line[1:] if broad_line else '(?!)'})"
        rf"|(?<![\w-])(?:{alternatives})\s*:)", re.I | re.M,
    )


_LABEL_PATTERNS = {group: _label_pattern(labels, core=group in _CORE) for group, labels in _LABELS.items()}

_ADULT_PLATFORM = re.compile(
    r"(?<!\w)(?:only[\s-]?fans|онлифанс\w*|fansly|manyvids|loyalfans|chaturbate|stripchat|"
    r"стрипчат|вебкам(?!ер)\w*|webcam\s+(?:model|studio|agency)\w*|cam\s*model\w*|вебк[аиуе])(?!\w)", re.I,
)
_ADULT_MODEL = re.compile(r"(?<!\w)модел\w*(?!\w)", re.I)
_CHAT_OPERATOR = re.compile(
    r"(?<![\w-])(?:чат(?:\s*[-–—]\s*|\s+)оператор\w*|"
    r"рекрутер\w*\s*[/|\\–—-]\s*чат(?:\s*[-–—]\s*|\s+)менеджер\w*)(?!\w)", re.I,
)
_ADULT_COMPANION = re.compile(
    r"(?<!\w)(?:скаут\w*|чаттер\w*|чат-оператор\w*|"
    r"смен\w*\s+модели|оператор\w*\s+стрим\w*)(?!\w)", re.I,
)
_ADULT_COMBO = re.compile(
    rf"(?:{_ADULT_MODEL.pattern}[\s\S]{{0,80}}?{_ADULT_COMPANION.pattern}|"
    rf"{_ADULT_COMPANION.pattern}[\s\S]{{0,80}}?{_ADULT_MODEL.pattern}|"
    rf"(?={_ADULT_COMPANION.pattern})[\s\S]{{0,80}}?{_ADULT_MODEL.pattern})", re.I,
)
_EXCHANGE_SPAM = re.compile(
    r"(?<!\w)(?:fiat\s+first|we\s+pay\s+fiat|pay\s+fiat\s+first|"
    r"p2p[-\s]+арбитраж\w*|арбитраж\w*\s+(?:на\s+)?p2p|"
    r"связк\w*\s+p2p|p2p\s+связк\w*)(?!\w)|(?<!\w)usdt(?!\w)\s*⇄", re.I,
)
_EXCHANGE_CONDITIONAL = re.compile(
    r"(?<!\w)(?:обмен\w*\s+usdt|обменя\w*\s+usdt|sell\s+usdt|прода\w*\s+usdt)(?!\w)", re.I,
)
_OTC = re.compile(r"(?<!\w)otc(?!\w)", re.I)
_USDT = re.compile(r"(?<!\w)usdt(?!\w)", re.I)
_EXCHANGE_TERMS = re.compile(
    r"(?<!\w)(?:fiat|фиат|exchange\s+rates?|курс\s+обмена|commissions?)(?!\w)", re.I,
)


def _is_adult_or_otc(text: str, groups: set[str]) -> bool:
    """Распознать adult-набор, чат-операторов и обменный спам в HR-каталоге."""
    if _CHAT_OPERATOR.search(text) or _ADULT_PLATFORM.search(text) or _ADULT_COMBO.search(text):
        return True
    if _EXCHANGE_SPAM.search(text):
        return True
    return bool((_EXCHANGE_CONDITIONAL.search(text)
                 or (_OTC.search(text) and _USDT.search(text) and _EXCHANGE_TERMS.search(text)))
                and not groups & _CORE)


def _phrases(phrases: tuple[str, ...]) -> re.Pattern[str]:
    return re.compile("|".join(f"(?:{kw_pattern(phrase).pattern})" for phrase in phrases), re.I)


_HEAD = _phrases(("ищем",
        "требуется",
        "требуются",
        "в поиске",
        "набираем",
        "открыта позиция",
        "новая вакансия",
        "приглашаем",
        "шукаємо",
        "потрібен",
        "потрібна",
        "kerak",
        "ishga",
        "hiring",
        "we are hiring",
        "we're hiring",
        "now hiring",
        "job opening",
        "new vacancy",
        "new position",
        "open position",
        "open role",
        "looking for",
        "we're looking for",
        "we are looking for",
        "we are seeking",
        "join our team",
        "ищет",
        "ищут",
        "is hiring",
        "is looking for",
        "xodim kerak",
        "ishchi kerak",
        "talab qilinadi",
        "ищу сотрудника",
        "ищу сотрудников",
        "ищу специалиста",
        "ищу в команду",
        "ищу человека",
        "приглашает на работу",
        "приглашаем на работу",
        "urgent recruitment",
        "urgent hiring"))
_FORMAT = _phrases(("полная занятость",
        "частичная занятость",
        "full-time",
        "full time",
        "part-time",
        "part time",
        "удалённ",
        "удаленн",
        "удалёнк",
        "удаленк",
        "гибрид",
        "hybrid",
        "remote",
        "релокаци",
        "relocation"))
_DUTY = _phrases(("вам предстоит", "вы будете", "тебе предстоит", "ты будешь", "you will", "you'll"))
_EVENT = re.compile(r"(?<!\w)(?:вебинар|вебинара|вебинаре|вебинары|курс|курса|курсе|курсы|курсов|эфир|эфира|эфире|конференция|конференции|конференцию|мастер-класс|мастер-класса|интенсив|интенсива|практикум|практикума|тренинг|тренинга|регистрация|регистрацию|зарегистрироваться|подкаст|подкаста|webinar|webinars|course|courses|podcast|conference|register)(?!\w)", re.I)
_APPLY_WORD = _phrases(("откликнуться",
        "откликайтесь",
        "отклик",
        "резюме",
        "cv",
        "resume",
        "apply",
        "rezyume"))
_CONTACT = re.compile(r"@\w{4,}|t\.me/|https?://|\b[\w.+-]+@[\w-]+\.\w+", re.I)
_SALARY = re.compile(r"(?<![\d.,])\d[\d\s.,]*\s?(?:k|к|тыс\.?|млн)?\s?(?:₽|руб\.?|рублей|р\.|\$|usd|usdt|€|eur|грн|₴|сум|so'?m|₸|тенге)(?!\w)|[\$€]\s?\d", re.I)
_SALARY_LABEL_NUMBER = re.compile(
    r"(?<!\w)(?:зарплат\w*|заработн\w*\s+плат\w*|з\s?/\s?п|зп|оклад\w*|вознагражден\w*|salary|compensation)(?!\w)[^\n\d.,;!?]{0,25}\d",
    re.I,
)
_CARD = re.compile(r"^[^\S\n]*([📍💼🏢💰💵💲])", re.M)
_ARTICLE = re.compile(r"^[^\w\n]{0,8}(?:как|почему|зачем|что делать,? если|\d+\s+(?:ошиб|совет|способ|причин|вопрос|правил|шаг|признак)\w*|ошибки|советы|топ|дайджест|подкаст|кейс|how to|why|\d+\s+(?:tips|mistakes|ways|reasons))(?![\w-])", re.I)
_QUESTION = re.compile(r"[?❓⁉]\W*$")
_SEEKER = re.compile(r"^[^\w#\n]*#(?:резюме|resume|rezyume|rezyumi|cv|ищуработу)|\bish joyi kerak\b", re.I)
_VACANCY_INFLECTION = re.compile(r"\bвакансі?[яиюйе]\w*", re.I)
_HEAD_AT = re.compile(r"[^\W\d_)]\)?\s@\s[A-ZА-ЯЁ]")
LOW_INFO_MAX_CHARS = 400
_LINKEDIN_URL = re.compile(
    r'(?<![\w.@/-])(?:https?://)?(?:'
    r'(?:[\w-]+\.)*linkedin\.com|lnkd\.in)(?=[/?#:\s,;!)\]]|\.(?!\w)|$)', re.I,
)
_LOW_INFO_DETAIL_MARKERS = (
    'обязанности', 'требования', 'мы предлагаем', 'условия работы', 'график работы', 'опыт работы',
    'зарплата', 'оклад', 'responsibilities', 'requirements', 'we offer', 'benefits', 'salary',
    'what you will do', 'qualifications',
)
_LOW_INFO_EN_COMPANY = re.compile(
    r"^[^\w\n]{0,8}(?!(?:We|You|They|I|It|This|Our|Hi|Hello)\b)"
    r"[A-Z][\w&.'’-]*(?:\s+[A-Z][\w&.'’-]*){0,3}\s+"
    r"(?:is|are)\s+(?:an?|the|one|hiring|looking|seeking|searching)\b", re.M,
)
_LOW_INFO_NAMED_COMPANY = re.compile(
    r'(?<!\w)(?i:компани[яиюейё]\w*|стартап\w*|холдинг\w*|банк\w*|бренд\w*|'
    r'студи[яиюей]\w*|company|startup|bank|brand)\s+[«"“]?[A-ZА-ЯЁ0-9]'
)
_LOW_INFO_QUOTED_NAME = re.compile(
    r'(?<!\w)(?i:в|во|из|от|для|at|for|in|with)\s+[«"“][A-ZА-ЯЁ0-9][^»"”\n]{1,40}[»"”]'
)
_LOW_INFO_COMPANY_LINE = re.compile(
    r'^[^\w\n]{0,8}(?:в|во|at)\s+[^\s—–\n][^\n—–]{0,40}?\s[—–]\s', re.I | re.M,
)
_LOW_INFO_EMAIL = re.compile(r'\b[\w.+-]+@([\w-]+(?:\.[\w-]+)+)\b', re.I)
_LOW_INFO_FREE_MAIL = frozenset({
    'gmail.com', 'googlemail.com', 'mail.ru', 'bk.ru', 'list.ru', 'inbox.ru', 'internet.ru',
    'yandex.ru', 'yandex.com', 'ya.ru', 'rambler.ru', 'outlook.com', 'hotmail.com',
    'live.com', 'yahoo.com', 'icloud.com', 'me.com', 'proton.me', 'protonmail.com',
    'ukr.net', 'i.ua',
})
_LOW_INFO_EXPERIENCE = re.compile(
    r'(?<!\w)(?:(?:нужен|нужна|важен|важно|требуется|обязателен)\s+опыт\w*|'
    r'опыт\w*\s+(?:в|во|с|со|от|работы)|(?:experience|background)\s+(?:in|with)|'
    r'\d+\+?\s*(?:years?|лет|года?)\s+(?:of\s+)?(?:опыт\w*|experience))(?!\w)', re.I,
)
_LOW_INFO_PAY_NUMBER = re.compile(
    r'(?<!\w)(?:занятость|оплата|оплачиваем|доход|ставка|вознаграждение|компенсаци\w*|'
    r'кост|rate|pay)\w*[^\n\d]{0,20}\d', re.I,
)
_LOW_INFO_HOURS = re.compile(
    r'\d+\s*(?:[-–]\s*\d+\s*)?(?:час\w*|ч\.?|hours?|h)\s+'
    r'(?:в|per|a)\s+(?:день|неделю|day|week)', re.I,
)
_JOB_HASHTAG = re.compile(r"(?<![\w#])#(?:ваканси\w*|vacanc\w*|hiring\w*|jobs?\b|работа\b)", re.I)

# Маркеры жанра «объявление о работе». НЕ привязаны к профессии.
# Делятся на две группы, потому что это разные по силе сигналы.

# Заголовочные: прямо называют пост вакансией.
JOB_MARKERS_HEAD: tuple[str, ...] = (
    # RU
    "вакансия", "вакансии", "вакансию", "ищем", "требуется", "в поиске",
    "набираем", "открыта позиция", "трудоустройство", "подработка",
    # EN
    "vacancy", "hiring", "we are hiring", "now hiring", "job opening",
    "open position", "open role", "join our team", "we're looking for",
)

# Структурные: встречаются в ТЕЛЕ вакансии и почти не встречаются вне его.
# Ловят вакансию даже когда слова «вакансия» в посте нет.
JOB_MARKERS_BODY: tuple[str, ...] = (
    # RU
    "обязанности", "требования", "мы предлагаем", "условия работы",
    "график работы", "опыт работы", "зарплата", "оклад", "занятость",
    "резюме", "откликнуться", "полная занятость", "частичная занятость",
    # EN
    "responsibilities", "requirements", "we offer", "benefits",
    "full-time", "part-time", "salary", "apply now", "send your cv",
    "what you will do", "qualifications",
)

# Явный анти-жанр: пост ПРО работу/рынок, а не предложение работы.
# Держим узким и точным (класс A: по границе слова, не подстрокой).
NOT_JOB_MARKERS: tuple[str, ...] = (
    "ищу работу", "ищу вакансию", "резюме соискателя", "хочу порекомендовать",
    "рекомендую специалиста", "looking for a job", "open to work",
)


def job_signal(text: str) -> int:
    """Сколько РАЗНЫХ жанровых маркеров найдено в посте (заголовочные + структурные).

    Считаем именно разные маркеры, а не вхождения: одно слово «job» в крипто-посте
    не делает его вакансией, а «обязанности» + «зарплата» + «требования» — делает.
    """
    if not text:
        return 0
    matches = []
    for kw in JOB_MARKERS_HEAD + JOB_MARKERS_BODY:
        matches.extend((m.start(), m.end(), kw) for m in kw_pattern(kw).finditer(text))
    # Предпочитаем длинную фразу вложенному слову; повтор маркера не добавляет балл.
    matches = [match for match in matches if not any(
        other[2] != match[2] and other[0] <= match[0] and other[1] >= match[1]
        and (other[0], other[1]) != (match[0], match[1]) for other in matches)]
    selected = []
    markers = set()
    for start, end, kw in sorted(matches, key=lambda m: (-(m[1] - m[0]), m[0])):
        if kw not in markers and all(end <= a or start >= b for a, b in selected):
            selected.append((start, end))
            markers.add(kw)
    return len(markers)


def job_post_features(text: str | None) -> dict:
    """Вернуть признаки вакансии: группы полей, заголовок, оплату, контакт и карточку.

    Также возвращаются признаки формата и обязанностей, статьи/вопроса/события,
    соискателя, анти-жанра (adult-набор и OTC-спам) и число маркеров прозы
    после объединения форм слова «вакансия».
    Хэштег вакансии учитывается в любом месте текста; контакт — только вместе
    со словом отклика в той же строке. Карточка требует двух разных ключевых
    эмодзи (📍, 💼, 🏢) или одного ключевого и одного денежного (💰, 💵, 💲)
    в начале строк. Отдельно отмечается маркер вакансии в первой непустой
    строке: фраза найма, поле в начале строки или хэштег вакансии. Хэштег
    соискателя проверяется в первой непустой строке; пустой текст допустим.
    """
    return _features(text, with_prose=True)


def states_salary(text: str | None) -> bool:
    """True if the vacancy text states a concrete pay figure."""
    return bool(text and (_SALARY.search(text) or _SALARY_LABEL_NUMBER.search(text)))


def has_linkedin_link(text: str | None) -> bool:
    """Return whether text contains a LinkedIn URL."""
    return bool(text and _LINKEDIN_URL.search(text))


def low_info_post(text: str | None) -> bool:
    """Определить короткий пост без названия компании и деталей роли."""
    text = (text or '').strip()
    # TEMPORARY (B87, 10.11): remove this exemption when we process LinkedIn ourselves.
    if has_linkedin_link(text):
        return False
    if not text or len(text) > LOW_INFO_MAX_CHARS:
        return False
    features = _features(text, with_prose=False)
    return not (features['groups'] & (_CORE | {'company'})
                or features['salary'] or features['card'] or features['duty_inline']
                or any(_kw_hit(text, kw) for kw in _LOW_INFO_DETAIL_MARKERS)
                or any(_HEAD_AT.search(line) for line in text.splitlines())
                or _LOW_INFO_EN_COMPANY.search(text) or _LOW_INFO_NAMED_COMPANY.search(text)
                or _LOW_INFO_QUOTED_NAME.search(text) or _LOW_INFO_COMPANY_LINE.search(text)
                or any(m.group(1).lower() not in _LOW_INFO_FREE_MAIL
                       for m in _LOW_INFO_EMAIL.finditer(text))
                or _LOW_INFO_EXPERIENCE.search(text) or _LOW_INFO_PAY_NUMBER.search(text)
                or _LOW_INFO_HOURS.search(text))


def _features(text: str | None, *, with_prose: bool) -> dict:
    """Собрать признаки; подсчёт маркеров прозы выполнять только по запросу."""
    text = text or ""
    lines = [line for line in text.splitlines() if line.strip()]
    first = lines[0] if lines else ""
    head_zone = " ".join(lines[:3])[:300]
    card_emoji = set(_CARD.findall(text))
    key_emoji = card_emoji & {"📍", "💼", "🏢"}
    groups = {group for group, pattern in _LABEL_PATTERNS.items() if pattern.search(text)}
    return {
        "groups": groups,
        "head": bool(_HEAD.search(head_zone) or _HEAD_AT.search(first) or _JOB_HASHTAG.search(text)),
        "first_line_marker": bool(_HEAD.search(first) or _JOB_HASHTAG.search(first)
                                  or any(pattern.match(first) for pattern in _LABEL_PATTERNS.values())),
        "salary": bool(_SALARY.search(text)),
        "contact": any(_CONTACT.search(line) and _APPLY_WORD.search(line) for line in lines),
        "card": len(key_emoji) >= 2 or bool(key_emoji and card_emoji & {"💰", "💵", "💲"}),
        "format_inline": bool(_FORMAT.search(text)),
        "duty_inline": bool(_DUTY.search(text)),
        "article_title": bool(_ARTICLE.search(first)),
        "question_title": bool(_QUESTION.search(first)),
        "event_title": bool(_EVENT.search(first)),
        "seeker": bool(_SEEKER.search(first) or re.search(r"\bish joyi kerak\b", text, re.I)),
        "anti_genre": _is_adult_or_otc(text, groups),
        # job_signal намеренно не меняем: он служит гейтом хэштегового discovery.
        "prose_markers": job_signal(_VACANCY_INFLECTION.sub("вакансия", text)) if with_prose else 0,
    }


def looks_like_job_post(text: str, *, min_signals: int = 2) -> bool:
    """Оценить структуру вакансии, а не только число слов-маркеров в прозе.

    Учитываются поля, найм в начале, зарплата, контакт для отклика и карточка;
    формы «вакансия» объединяются. Заголовки статей, вопросов и событий требуют
    сильной структуры, если в первой строке нет маркера вакансии. Анти-жанр
    (adult-набор и OTC-спам, маскирующиеся под вакансии рекрутера) и сообщения
    соискателей сразу исключаются. min_signals — порог
    структурного балла или числа маркеров прозы в обычной ветке классификации. Фраза об обязанностях
    добавляет балл, но сама по себе не служит структурным якорем.
    """
    if not text:
        return False
    if any(_kw_hit(text, kw) for kw in NOT_JOB_MARKERS):
        return False
    features = _features(text, with_prose=False)
    if features["seeker"]:
        return False
    if features["anti_genre"]:
        return False
    groups = features["groups"]
    core = len(groups & _CORE)
    aux = int(bool(groups & _AUX))
    support = features["salary"] + features["format_inline"] + features["contact"] + aux
    title_veto = features["article_title"] or features["question_title"] or features["event_title"]
    if title_veto and not features["first_line_marker"]:
        return core + features["card"] + features["contact"] + features["salary"] + features["format_inline"] >= 4
    anchor = (features["head"] or features["card"]
              or bool(groups & (_CORE - {"pay"})))
    if not anchor:
        return support >= 1 and job_signal(_VACANCY_INFLECTION.sub("вакансия", text)) >= min_signals
    score = features["head"] + features["duty_inline"] + min(core, 3) + features["card"] + support
    return score >= min_signals or (score >= 1 and
        job_signal(_VACANCY_INFLECTION.sub("вакансия", text)) >= min_signals)


def normalize_post(text: str) -> str:
    """Стабильный ключ шаблона: одинаковые копии должны сводиться к одному тексту."""
    text = re.sub(r"(?:https?://|www\.)\S+", " ", text.lower())
    text = re.sub(r"(?:https?://)?(?:t|telegram)\.me/\S+", " ", text)
    text = re.sub(r"@\w+", " ", text)
    text = re.sub(r"[^\w\s]+", " ", text)
    words = (word for word in text.split() if not word.isdecimal())
    return " ".join(words)[:400].strip()


def broadcast_texts(channel_posts: dict[str, list[str]], *, min_channels: int = 3) -> set[str]:
    """Тексты вакансий, встречающиеся не менее чем в min_channels разных каналах."""
    counts: Counter[str] = Counter()
    for posts in channel_posts.values():
        normalized = {normalize_post(post) for post in posts}
        counts.update(normalized - {""})
    return {text for text, count in counts.items() if count >= min_channels}


def channel_spam_share(posts: list[str], broadcast_set: set[str]) -> float:
    """Доля вакансий канала, входящих в набор массовых рассылок."""
    if not posts:
        return 0.0
    return sum(1 for post in posts if normalize_post(post) in broadcast_set) / len(posts)


def job_rate(posts: list[str], *, min_signals: int = 2) -> float:
    """Доля постов канала, похожих на вакансию (0..1). Пустой список → 0."""
    if not posts:
        return 0.0
    hits = sum(1 for p in posts if looks_like_job_post(p, min_signals=min_signals))
    return hits / len(posts)


def confidence(posts_seen: int, *, full_at: int = 10) -> float:
    """Насколько можно доверять оценке канала (0..1) при данном числе виденных постов.

    Канал, попавший в выдачу ОДНИМ постом, не даёт основания судить о нём: 1/1 = 100%
    job_rate выглядит идеально, но это шум. Линейно растёт до `full_at` постов.
    """
    if posts_seen <= 0:
        return 0.0
    return min(1.0, posts_seen / max(1, full_at))


def channel_quality(*, job_posts: int, posts_seen: int, avg_views: float | None,
                    posts_per_day: float | None, subscribers: int | None = None,
                    is_chat: bool = False,
                    job_full: int = 50, views_full: int = 20000,
                    subs_full: int = 50000, activity_full: float = 3.0) -> float:
    """Качество канала как ИСТОЧНИКА ВАКАНСИЙ, 0..100. Направление не учитывается.

    Состав: жанровость (0..55) + размер (0..25) + активность (0..20), всё взвешено
    на `confidence` (доверие к размеру выборки).

    ЖАНРОВОСТЬ = 75% объём + 25% чистота. Объём важнее НАМЕРЕННО — это урок
    «ценность-за-хит, а не плотность»: канал с 44 вакансиями из 117 постов полезнее
    чата с 15 из 15, потому что шум мы отфильтруем сами, а вакансии взять больше
    неоткуда. Объём по ЛОГ-шкале: разница 2→10 постов значит много, 40→50 — мало.

    Размер: подписчики надёжнее просмотров (у TGStat views есть лишь у ~7% постов),
    поэтому при наличии `subscribers` они и используются, иначе фолбэк на avg_views.

    ЧАТЫ штрафуются (×0.6): в группе постит кто угодно, там переписка, спам и дубли —
    как источник мониторинга он систематически хуже канала.

    ГЕЙТ: нет job-постов → 0, сколько бы ни было размера и активности. Иначе в каталог
    полезут крупные новостники — ровно та ошибка, которую `value_score` уже ловил гейтом.
    """
    if job_posts <= 0:
        return 0.0

    # Clamp сверху НУЖЕН: job_posts и posts_seen приходят из разных источников
    # (в ветке discovery это relevant_posts и screened_posts), их согласованность
    # ничем не гарантирована. Без clamp rate>1 выносит genre_pts за потолок 55
    # и ломает шкалу 0..100.
    rate = min(1.0, job_posts / max(1, posts_seen))
    volume = math.log10(1 + job_posts) / math.log10(1 + max(1, job_full))
    genre_pts = 55.0 * (0.75 * min(1.0, volume) + 0.25 * rate)

    size_pts = 0.0
    if isinstance(subscribers, (int, float)) and math.isfinite(subscribers) and subscribers > 0:
        size_pts = 25.0 * max(0.0, min(1.0, math.log10(subscribers) / math.log10(max(10, subs_full))))
    elif isinstance(avg_views, (int, float)) and math.isfinite(avg_views) and avg_views > 0:
        size_pts = 25.0 * max(0.0, min(1.0, math.log10(avg_views) / math.log10(max(10, views_full))))

    act_pts = 0.0
    if posts_per_day and posts_per_day > 0:
        act_pts = 20.0 * min(1.0, posts_per_day / max(0.1, activity_full))

    score = (genre_pts + size_pts + act_pts) * confidence(posts_seen)
    if is_chat:
        score *= 0.6
    return round(score, 1)


# Признаки job-канала в ИМЕНИ/НАЗВАНИИ. Слабый сигнал: используется не для оценки,
# а для приоритета — какие каналы без текстов стоит дочитать первыми.
NAME_JOB_HINTS: tuple[str, ...] = (
    "job", "jobs", "vacancy", "vacancies", "hiring", "career", "careers",
    "work", "hr", "recruit", "вакан", "работа", "карьер", "рекрут", "подбор",
)


def name_suggests_job(username: str | None, title: str | None) -> bool:
    """Похоже ли по имени/названию, что канал про работу.

    НЕ оценка качества — канал так не принимают и не отвергают. Нужно для каналов,
    чьих постов у нас нет (пришли из discovery без текстов): такие нельзя оценить
    жанрово, но можно поставить в очередь на дочитывание первыми. Реальный случай:
    212 каналов вроде @blockchain_vacancies, отброшенных как нерелевантные HR.
    """
    hay = f"{username or ''} {title or ''}"
    return any(_kw_hit(hay, kw) for kw in NAME_JOB_HINTS)


def catalog_tier(score: float, *, shortlist_min: float = 35.0,
                 keep_min: float = 12.0, spam_share: float = 0.0,
                 spam_cutoff: float = 0.5) -> str:
    """score → 'shortlist' (кандидат на подписку) / 'keep' (в каталоге) / 'drop'.

    'keep' существует НАМЕРЕННО: канал другого направления или со слабой выборкой
    держим в каталоге (он пригодится другому профилю или дозреет, когда увидим больше
    его постов), но в список на подписку не предлагаем.
    """
    if score >= shortlist_min and spam_share < spam_cutoff:
        return "shortlist"
    if score >= keep_min:
        return "keep"
    return "drop"
