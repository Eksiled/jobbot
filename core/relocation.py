"""Pure work-format and relocation-risk heuristics."""
import re

RELOC_OK = "ok"
RELOC_ABROAD = "abroad"
RELOC_UNKNOWN = "unknown"
OFFICE_CUT_REASON = "формат: офис/гибрид без релокации"
RELOCATION_BADGE = "⚠️ Офис/гибрид за рубежом, релокация не упомянута"

_REMOTE = re.compile(r"\b(?:удал[её]н\w*|дистанционн\w*|remote|work from home|wfh|из любой точки|remote[\s-]?first|fully remote|можно из дома|work from anywhere)\b", re.I)
_HYBRID = re.compile(r"\b(?:гибрид\w*|hybrid\b(?![\s-]+(?:cloud|infrastructure|infra|model|apps?|approach|environment)\b))\b", re.I)
_ONSITE = re.compile(
    r"\b(?:on[\s-]?site|онсайт\w*|в офисе|из офиса|только офис|office only|офисный формат|офисная работа|офисный режим|работа в офис\w*|полный офис|office[- ]based|in[- ]office|work(?:ing)?\s+(?:from|in)\s+(?:(?:the|our)\s+)?office)\b"
    r"|(?<!\w)#(?:office|офис)(?![\w-])"
    r"|\bофис(?:е)?\s+в\s+(?:г\.\s*)?(?-i:[А-ЯЁA-Z])\w*"
    r"|\boffice\s*[(,]\s*(?!(?:word|excel|teams|onedrive|sharepoint|outlook|powerpoint|project|access|bitrix\w*|1с)\b)(?-i:[А-ЯЁA-Z])\w*"
    r"|\b(?:office|офис)\s*:\s*(?!(?:word|excel|teams|onedrive|sharepoint|outlook|powerpoint|project|access|bitrix\w*|1с)\b)(?-i:[А-ЯЁA-Z])\w*"
    r"|\b(?:формат(?:\s+работы)?|локация|location|format|work\s+format)\s*:\s*#?(?:офис|office)(?![\w-])",
    re.I,
)
_OFFICE_QUALIFIER = re.compile(r'(?<!\w)(?:ms|microsoft|scad|libre|open|google|back|middle|front)[\s-]*$', re.I)
_OPTIONAL_OFFICE = re.compile(r'\b(?:при\s+необходимости|по\s+желанию|опционально|не\s+обязател\w*|необязател\w*|if\s+needed|if\s+you\s+want|not\s+required|not\s+mandatory|optional)\b', re.I)
_CLAUSE_BREAK = re.compile(r'[,;!?\r\n]|(?<!\bг)\.', re.I)
_RELOC = re.compile(r"\b(?:релокац\w*|relocation|релокейт\w*|(?:оплат\w*|оплачива\w*|компенсац\w*)\s+переезд\w*|помощ\w*\s+с\s+переезд\w*|(?:помога\w*|помож\w*)\s+с\s+переезд\w*|предоставля\w*\s+релокац\w*|оформ\w*\s+виз\w*|визов\w*\s+поддержк\w*|visa\s+(?:sponsorship|sponsor|support)|sponsor\s+visas?|help\s+(?:you\s+)?(?:to\s+)?relocate|work\s+permit|вид на жительство|переезд за сч[её]т|переезд(?=\s+(?:обязател\w*|за\s+свой\s+сч[её]т)))\b", re.I)
_NEG_BEFORE = re.compile(r"\b(?:не|нет|no|not|without|без|do not offer|don't offer|cannot offer|can't offer|do not provide|do not|don't)\s+$", re.I)
_NEG_AFTER = re.compile(r"^(?:[\s,]+\w+){0,2}[\s,]+(?:не\s+(?:предусмотрен\w*|предоставля\w*|оплачива\w*|компенсиру\w*|можем|делаем|оформляем|помогаем|спонсируем)|not\s+(?:provided|offered|available|supported)|(?:cannot|can't|won't|will\s+not)\s+(?:be\s+(?:offered|provided|sponsored)\b|(?:offer|provide|sponsor)\b(?=\s*(?:[,;.!?\r\n]|$)|\s+(?:it|this|that|them)\b)))\b", re.I)
_LINKS = re.compile(r"(?:https?://|www\.|(?:t|telegram)\.me/)\S+|@\w+", re.I)

COUNTRY_ALIASES = {
    'AT': ('Австрия', 'Австрии', 'Austria', 'Vienna'),
    'BE': ('Бельгия', 'Бельгии', 'Брюссель', 'Брюсселе', 'Belgium', 'Brussels'),
    'HR': ('Хорватия', 'Хорватии', 'Загреб', 'Croatia', 'Zagreb'),
    'DK': ('Дания', 'Дании', 'Копенгаген', 'Denmark', 'Copenhagen'),
    'FI': ('Финляндия', 'Финляндии', 'Хельсинки', 'Finland', 'Helsinki'),
    'GR': ('Греция', 'Греции', 'Афины', 'Афинах', 'Greece', 'Athens'),
    'HU': ('Венгрия', 'Венгрии', 'Будапешт', 'Hungary', 'Budapest'),
    'LU': ('Люксембург', 'Luxembourg'),
    'RO': ('Румыния', 'Румынии', 'Бухарест', 'Romania', 'Bucharest'),
    'SK': ('Словакия', 'Словакии', 'Братислава', 'Братиславе', 'Slovakia', 'Bratislava'),
    'SI': ('Словения', 'Словении', 'Любляна', 'Любляне', 'Slovenia', 'Ljubljana'),
    'SE': ('Швеция', 'Швеции', 'Стокгольм', 'Sweden', 'Stockholm'),
    'AM': ('Армения', 'Армении', 'Ереван', 'Armenia', 'Yerevan'),
    'GE': ('Грузия', 'Грузии', 'Тбилиси', 'Батуми', 'Georgia', 'Tbilisi', 'Batumi'),
    'CY': ('Кипр', 'Лимассол', 'Лимасол', 'Никосия', 'Никосии', 'Ларнака', 'Ларнаке', 'Пафос', 'Cyprus', 'Limassol', 'Nicosia', 'Larnaca', 'Paphos'),
    'AE': ('ОАЭ', 'Дубай', 'Дубае', 'Абу-Даби', 'UAE', 'Dubai', 'Abu Dhabi', 'United Arab Emirates'),
    'RU': (
        'Россия', 'России', 'РФ', 'Российская Федерация', 'Российской Федерации',
        'Москва', 'Москве', 'Москвы',
        'Санкт-Петербург', 'Питер', 'Russia', 'Moscow', 'Saint Petersburg',
    ),
    'KZ': ('Казахстан', 'Алматы', 'Астана', 'Астане', 'Kazakhstan', 'Almaty', 'Astana'),
    'RS': ('Сербия', 'Сербии', 'Белград', 'Serbia', 'Belgrade'), 'ME': ('Черногория', 'Черногории', 'Montenegro'),
    'TR': ('Турция', 'Турции', 'Стамбул', 'Turkey', 'Türkiye', 'Istanbul'),
    'IL': ('Израиль', 'Тель-Авив', 'Israel', 'Tel Aviv'), 'PL': ('Польша', 'Польше', 'Варшава', 'Варшаве', 'Poland', 'Warsaw'),
    'DE': ('Германия', 'Германии', 'Берлин', 'Germany', 'Berlin', 'Hamburg'), 'NL': ('Нидерланды', 'Нидерландах', 'Амстердам', 'Netherlands', 'Amsterdam'),
    'GB': ('Великобритания', 'Великобритании', 'Лондон', 'United Kingdom', 'UK', 'London'),
    'ES': ('Испания', 'Испании', 'Барселона', 'Барселоне', 'Мадрид', 'Spain'), 'PT': ('Португалия', 'Португалии', 'Лиссабон', 'Portugal', 'Lisbon'),
    'MT': ('Мальта', 'Мальте', 'Malta'), 'EE': ('Эстония', 'Эстонии', 'Таллин', 'Estonia', 'Tallinn'),
    'LT': ('Литва', 'Литве', 'Lithuania', 'Vilnius', 'Вильнюс'), 'LV': ('Латвия', 'Латвии', 'Latvia', 'Рига', 'Риге', 'Riga'),
    'CZ': ('Чехия', 'Чехии', 'Прага', 'Праге', 'Czechia', 'Czech Republic', 'Prague'), 'FR': ('Франция', 'Франции', 'Париж', 'France', 'Paris'),
    'IT': ('Италия', 'Италии', 'Italy'), 'CH': ('Швейцария', 'Швейцарии', 'Switzerland'), 'IE': ('Ирландия', 'Ирландии', 'Ireland'),
    'BG': ('Болгария', 'Болгарии', 'Bulgaria'), 'VN': ('Вьетнам', 'Хошимин', 'Ханой', 'Ханое', 'Дананг', 'Vietnam'),
    'TH': ('Таиланд', 'Таиланде', 'Бангкок', 'Пхукет', 'Thailand'), 'SG': ('Сингапур', 'Singapore'), 'HK': ('Гонконг', 'Hong Kong'),
    'ID': ('Бали', 'Индонезия', 'Индонезии', 'Bali', 'Indonesia'), 'US': ('США', 'USA', 'United States', 'New York'),
    'UZ': ('Узбекистан', 'Ташкент', 'Uzbekistan', 'Tashkent'), 'BY': ('Беларусь', 'Беларуси', 'Белоруссия', 'Белоруссии', 'Минск', 'Belarus', 'Minsk'),
    'UA': ('Украина', 'Украине', 'Киев', 'Київ', 'Ukraine', 'Kyiv'), 'KG': ('Кыргызстан', 'Киргизия', 'Киргизии', 'Бишкек', 'Kyrgyzstan', 'Bishkek'),
    'AZ': ('Азербайджан', 'Баку', 'Azerbaijan', 'Baku'),
}

def alias_pattern(alias):
    # Only selected consonant-ending Cyrillic names take declensional suffixes.
    suffix = r'(?:а|у|ом|е|ы|и|ой|ей|ов|ам|ами|ах)?' if re.search(r'[А-Яа-яЁё]$', alias) and alias[-1].lower() not in 'аяыеиь' and len(alias) > 3 else ''
    return re.compile(r'(?<!\w)' + re.escape(alias) + suffix + r'(?!\w)', 0 if alias == 'UK' else re.I)

_alias_pattern = alias_pattern
_COUNTRY_PATTERNS = {
    code: tuple(alias_pattern(a) for a in aliases)
    for code, aliases in COUNTRY_ALIASES.items()
}
# «Вена/вене» also denotes a vein; require an explicit workplace/city context.
_COUNTRY_PATTERNS['AT'] += (re.compile(
    r'(?<!\w)(?:(?:офис|работа|вакансия)\s+в\s+вене|(?:город|г\.)\s*вена)(?!\w)', re.I
),)

def _valid_onsite_match(text, match):
    if re.match(r'(?:office\s*[(,]|(?:office|офис)\s*:)', match.group(), re.I) and _OFFICE_QUALIFIER.search(text[:match.start()]):
        return False
    before = _CLAUSE_BREAK.split(text[max(0, match.start() - 40):match.start()])[-1]
    tail = _CLAUSE_BREAK.split(text[match.end():match.end() + 40], maxsplit=1)[0]
    return not (_OPTIONAL_OFFICE.search(before) or _OPTIONAL_OFFICE.search(tail))

def work_format_signals(text: str) -> set[str]:
    signals = set()
    for pattern, name in ((_REMOTE, 'remote'), (_HYBRID, 'hybrid'), (_ONSITE, 'onsite')):
        if any(name != 'onsite' or _valid_onsite_match(text, match) for match in pattern.finditer(text)):
            signals.add(name)
    return signals

def work_format(text: str) -> str:
    for pattern, name in ((_REMOTE, 'remote'), (_HYBRID, 'hybrid'), (_ONSITE, 'onsite')):
        for match in pattern.finditer(text):
            if name == 'onsite' and not _valid_onsite_match(text, match):
                continue
            return name
    return 'unclear'

def has_relocation(text: str) -> bool:
    for m in _RELOC.finditer(text):
        before = _CLAUSE_BREAK.split(text[:m.start()])[-1]
        after = _CLAUSE_BREAK.split(text[m.end():], maxsplit=1)[0]
        if _NEG_BEFORE.search(text[:m.start()]) or _NEG_AFTER.search(text[m.end():]):
            continue
        phrase = re.sub(r'\s+', ' ', m.group()).lower()
        russian_noun = bool(re.fullmatch(r'(?:релокаци(?:я|ю|и|е|ей)|релокейт\w*|переезд\w*)', phrase))
        russian_requirement = (russian_noun
            and not re.match(r'\s+(?:пакет\w*|поддержк\w*|помощ\w*|компенсац\w*)\b', after, re.I)
            and not re.search(r'\b(?:помощ\w*|оплат\w*|компенсац\w*|предоставля\w*)(?:\s+с)?\s*$', before, re.I))
        if ((phrase == 'relocation' or russian_requirement)
            and not re.match(r'\s+(?:package|support|assistance)\b', after, re.I) and re.search(
            r'\b(?:required|is\s+required|needed|at\s+(?:your\s+)?own\s+expense|обязател\w*|за\s+свой\s+сч[её]т)\b', after[:30], re.I
        )):
            continue
        if russian_requirement and re.search(r'\b(?:требу\w*|обязател\w*)\s*$', before, re.I):
            continue
        if phrase == 'work permit' and (re.search(
            r'\b(?:valid|must\s+have|must\s+hold|own|existing|require\w*|наличие|действующ\w*)\b', before, re.I
        ) or re.search(r'\b(?:required|is\s+required|is\s+a\s+must|обязательн\w*)\b', after[:30], re.I)):
            continue
        return True
    return False

def office_format(text: str, llm_format: str | None = None, fmt: str | None = None) -> str | None:
    if has_relocation(text):
        return None
    f = fmt or work_format(text)
    if f in ('hybrid', 'onsite'):
        return f
    if f == 'unclear' and 'remote' not in work_format_signals(text):
        return {'office': 'onsite', 'onsite': 'onsite', 'hybrid': 'hybrid'}.get(llm_format)
    return None

def office_cut(text: str, llm_format: str | None = None, fmt: str | None = None) -> bool:
    return office_format(text, llm_format, fmt) is not None

def vacancy_countries(text: str) -> set[str]:
    text = _LINKS.sub(' ', text)
    return {code for code, patterns in _COUNTRY_PATTERNS.items() if any(p.search(text) for p in patterns)}

def candidate_city(location: str) -> str:
    return (location or '').split(';', 1)[0].strip()

def candidate_country(location: str) -> str | None:
    countries = vacancy_countries(candidate_city(location))
    return next(iter(countries)) if len(countries) == 1 else None

def relocation_verdict(text: str, candidate_location: str, relocation_ready=()) -> str:
    if work_format(text) in ('remote', 'unclear') or has_relocation(text):
        return RELOC_OK
    country, countries = candidate_country(candidate_location), vacancy_countries(text)
    ready = set()
    for entry in relocation_ready or ():
        value = entry.strip()
        codes = {code for code in COUNTRY_ALIASES if code.casefold() == value.casefold()}
        codes |= vacancy_countries(value)
        ready.update(codes)
    if countries & ready:
        return RELOC_OK
    if country and country in countries:
        return RELOC_OK
    return RELOC_ABROAD if country and countries else RELOC_UNKNOWN

def apply_relocation_penalty(scores: dict[str, dict], verdicts: dict[str, str], penalty: int) -> dict:
    result = {key: entry.copy() if isinstance(entry, dict) else entry for key, entry in scores.items()}
    for key, entry in result.items():
        if verdicts.get(key) == RELOC_ABROAD and isinstance(entry, dict) and type(entry.get('score')) is int:
            entry['score'] = max(0, entry['score'] - penalty)
            reason = entry.get('reason') or ''
            entry['reason'] = (reason + '; ' if reason else '') + f'штраф −{penalty}: офис/гибрид за рубежом без релокации'
    return result

def autopilot_relocation_block(verdict: str) -> str | None:
    return {RELOC_ABROAD: 'офис/гибрид за рубежом, релокация не упомянута', RELOC_UNKNOWN: 'офис/гибрид, страна вакансии не определена'}.get(verdict)
