"""Pure Telegram autopilot decisions and shadow comparison."""
import json
import re
from collections import Counter
from datetime import UTC, datetime, timedelta
from functools import lru_cache
from typing import NamedTuple

from core.language_req import LANGUAGE_NAMES, LANGUAGES, missing_languages
from core.relocation import (
    _HYBRID,
    _OFFICE_QUALIFIER,
    _ONSITE,
    COUNTRY_ALIASES,
    alias_pattern,
    autopilot_relocation_block,
    has_relocation,
    relocation_verdict,
    vacancy_countries,
    work_format,
    work_format_signals,
)
from core.remote_geo import (
    allowed_countries,
    country_resolver,
    expand_countries,
    geo_confirmed_eligible,
    relocation_ready_codes,
)
from core.scoring_v2 import (
    effective_scoring,
    format_accepting_profiles,
    missing_scoring_fields,
    profile_country,
)

_MASS = re.compile(
    r"\b(?:массов\w*\s+(?:\w+\s+)?(?:подбор|найм|наём|рекрутинг|набор)\w*|"
    r"подбор\s+линейного\s+персонала|mass\s+(?:\w+\s+)?(?:hiring|recruit\w*)|"
    r"high[- ]volume\s+(?:hiring|recruit\w*)|volume\s+hiring)\b", re.I,
)
_NEG = re.compile(r"(?:\b(?:не|без|no|not)\s+|\bnon-)$", re.I)
_REMOTE_NEG = re.compile(
    r"\b(?:not\s+(?:a\s+)?remote|no\s+remote|non-remote|"
    r"remote\s+не\s+рассматрива\w*|remote\s+is\s+not\s+(?:possible|available)|"
    r"(?:не|без)\s+удал[её]н\w*|удал[её]нк\w*\s+нет|"
    r"удал[её]нн\w*\s+(?:(?:работа|формат)\s+)?не\s+"
    r"(?:предусмотрен\w*|рассматрива\w*|возмож\w*))\b", re.I,
)


def is_mass_hiring(text: str) -> bool:
    return any(not _NEG.search(text[:match.start()]) for match in _MASS.finditer(text or ""))


def remote_negated(text: str) -> bool:
    return bool(_REMOTE_NEG.search(text or ""))


_OFFICE_LOCATION = re.compile(r'(?<!\w)(?:location|локация|город|офис(?:е)?\s+в|office\s+in|based\s+in|located\s+in)(?!\w)', re.I)
_LOCATION_ALIASES = tuple(alias_pattern(alias) for aliases in COUNTRY_ALIASES.values() for alias in aliases)


def _office_countries(text: str) -> set[str]:
    clauses = re.split(r'[;!?\r\n]|(?<!\bг)\.', text or '', flags=re.I)
    countries = set()
    for clause in clauses:
        previous_location = False
        for part in clause.split(','):
            marked = bool(_ONSITE.search(part) or _HYBRID.search(part) or _OFFICE_LOCATION.search(part))
            location_only = (len(part.split()) <= 3 and
                             any(pattern.fullmatch(part.strip()) for pattern in _LOCATION_ALIASES))
            if marked or (previous_location and location_only):
                countries.update(vacancy_countries(part))
            previous_location = marked
    return countries


_FORMAT_CLAUSE = re.compile(
    r'[,;!?\n]|\b(?:но|but)\b|'
    r'(?<!\bг)(?<!\bул)(?<!\bпр)(?<!\bд)(?<!\bst)'
    r'(?<!\be\.g)(?<!\bi\.e)(?!(?<=\be)\.g\.)(?!(?<=\bi)\.e\.)\.',
    re.I,
)
_FORMAT_NEGATION = re.compile(
    r'\b(?:не\s+обязательн\w*(?:\s+присутстви\w*)?|не|без|no|not|нет)\s+(?:a\s+)?$|\bnon-$',
    re.I,
)
_FORMAT_OPTIONAL_BEFORE = re.compile(
    r'\b(?:optional(?:ly)?|опциональн\w*|по\s+желанию|при\s+желании|'
    r'возможен|возможна|возможно|можно(?:\s+работать)?|possible)\s+$', re.I,
)
_FORMAT_OPTIONAL_AFTER = re.compile(
    r'^\s+(?:(?:is\s+)?not\s+(?:required|mandatory)|не\s+обязател\w*|необязател\w*|'
    r'optional(?:ly)?|опционально|по\s+желанию|для\s+желающих|при\s+желании|'
    r'if\s+you\s+want|if\s+desired|at\s+will)\b', re.I,
)
_OFFICE_OPTIONAL_WINDOW = re.compile(
    r'^(?:\s+(?!(?:required|mandatory|обязател\w*)\b)\w+){0,4}'
    r'\s+(?:optional(?:ly)?|опционально|по\s+желанию|для\s+желающих|'
    r'при\s+желании|if\s+you\s+want|if\s+desired|at\s+will)\b', re.I,
)
_REQUIRED_OFFICE = re.compile(
    r'\b(?:офис(?=(?:\s+(?!(?:не|необязател\w*)\b)\w+\.?){0,5}\s+обязател\w*\b)|'
    r'обязательн\w*\s+(?:присутстви\w*\s+)?в\s+офисе|'
    r'office(?=(?:\s+(?!(?:not|no)\b)\w+\.?){0,5}\s+(?:required|mandatory)\b)|'
    r'must\s+(?:work|be)\s+(?:in|from)\s+(?:the\s+)?office)\b', re.I,
)
_OPTIONAL_OFFICE_BEFORE = re.compile(
    r'\b(?:есть\s+коворкинг\s*/\s*|для\s+желающих\s+)$', re.I,
)


def _required_format_signals(text: str) -> set[str]:
    signals = set()
    for clause in _FORMAT_CLAUSE.split(text or ''):
        for pattern, name in ((_HYBRID, 'hybrid'), (_ONSITE, 'onsite'),
                              (_REQUIRED_OFFICE, 'onsite')):
            for match in pattern.finditer(clause):
                before = clause[:match.start()]
                after = clause[match.end():]
                if (_FORMAT_NEGATION.search(before) or _FORMAT_OPTIONAL_BEFORE.search(before) or
                        _FORMAT_OPTIONAL_AFTER.match(after) or
                        (name == 'onsite' and
                         (_OFFICE_QUALIFIER.search(before) or _OPTIONAL_OFFICE_BEFORE.search(before) or
                          _OFFICE_OPTIONAL_WINDOW.match(after)))):
                    continue
                signals.add(name)
    return signals


def _format_block(text: str, profile, cfg) -> str | None:
    fmt = work_format(text)
    negated = remote_negated(text)
    preference = effective_scoring(profile).format_preferences
    signals = _required_format_signals(text)
    if 'hybrid' in signals:
        fmt = 'hybrid'
    elif 'onsite' in signals:
        fmt = 'onsite'
    elif fmt in ('hybrid', 'onsite'):
        fmt = 'remote' if 'remote' in work_format_signals(text) else 'unclear'
    if fmt == 'remote' and not negated:
        return None
    if preference != ('remote_only',) and fmt in ('onsite', 'hybrid'):
        if not format_accepting_profiles({'winner': profile}, fmt):
            return 'формат не подходит профилю'
        if has_relocation(text):
            return None
        resolver = {key.casefold(): value for key, value in country_resolver(cfg).items()}
        countries = {resolver[code.casefold()] for code in _office_countries(text)
                     if code.casefold() in resolver}
        if len(countries) != 1:
            return 'страна офиса не распознана'
        if not expand_countries(countries, cfg) & expand_countries(allowed_countries(profile, cfg), cfg):
            return 'офис вне стран профиля'
        return None
    if preference == ('remote_only',) and has_relocation(text):
        return None
    reason = autopilot_relocation_block(relocation_verdict(
        text, profile_country(profile), relocation_ready_codes(profile, cfg)))
    if reason:
        return reason
    if negated:
        return "удалёнки нет (в тексте отрицание)"
    if fmt == 'unclear':
        return "формат работы не указан (нужна удалёнка или релокация)"
    return "офис/гибрид без явной релокации"


def in_quiet_hours(hour: int, start: int, end: int) -> bool:
    if start == end:
        return False
    return start <= hour < end if start < end else hour >= start or hour < end


def owner_decision(outreach_status, created_at_iso, now_utc, silence_days):
    if outreach_status == 'sent':
        return 'yes'
    if outreach_status == 'declined':
        return 'no'
    if outreach_status not in (None, 'pending', 'deferred'):
        return None
    try:
        created = datetime.fromisoformat(created_at_iso)
        if created.tzinfo is None:
            created = created.replace(tzinfo=UTC)
        if now_utc.tzinfo is None:
            now_utc = now_utc.replace(tzinfo=UTC)
        return 'no' if now_utc - created >= timedelta(days=silence_days) else None
    except (TypeError, ValueError, OverflowError):
        return None


def shadow_stats(rows, now_utc, silence_days) -> dict:
    would_send = decided = agreed = missed = blocked = capped = 0
    reasons = Counter()
    for row in rows:
        verdict = row['verdict']
        decision = owner_decision(row['outreach_status'], row['vacancy_created_at'], now_utc, silence_days)
        if verdict == 'send':
            would_send += 1
            if decision is not None:
                decided += 1
                agreed += decision == 'yes'
        elif verdict in ('block', 'cap'):
            missed += decision == 'yes'
            if verdict == 'block':
                blocked += 1
                reason = row['reason']
                if reason:
                    reasons[reason.split(':', 1)[0]] += 1
            else:
                capped += 1
    return {'would_send': would_send, 'decided': decided, 'agreed': agreed,
            'precision': agreed / decided if decided else None, 'missed': missed,
            'blocked': blocked, 'capped': capped, 'top_reasons': reasons.most_common()}


def shadow_ready(stats, min_samples, target) -> bool:
    return stats['decided'] >= min_samples and stats['precision'] is not None and stats['precision'] >= target


def effective_mode(autopilot_cfg, stopped: bool) -> str:
    if stopped:
        return 'off'
    mode = autopilot_cfg.tg_outreach_mode
    return mode if mode != 'off' else ('on' if autopilot_cfg.tg_outreach else 'off')

# Deterministic checks for automatic Telegram outreach.
class Check(NamedTuple):
    name: str
    ok: bool
    detail: str


_FULL = re.compile(r'\b(?:full[-_ ]?time|полн\w*\s+занятост\w*|полный\s+день)\b', re.I)
_PART = re.compile(r'\b(?:фриланс\w*|freelance\w*|частичн\w*\s+занятост\w*|part[- ]?time|подработк\w*|проектн\w*\s+(?:работ\w*|занятост\w*)|на\s+проект|гпх|почасов\w*|hourly|per\s+hour)\b', re.I)
_GRADE = re.compile(r'\b(?:стаж[её]р\w*|стажировк\w*|intern(?:ship)?s?|без\s+опыта|опыт\s+не\s+(?:требуется|обязателен|важен)|обуча(?:ем|им)\s+с\s+нуля|no\s+experience\s+(?:required|needed))\b', re.I)
_ASSISTANT_GRADE = re.compile(r'\b(?:ассистент\w*|помощник\w*|assistant)\b', re.I)
_SENIOR_TITLE = re.compile(r'\b(?:senior|lead|head|director|executive|chief|principal|старш\w*|ведущ\w*|руководител\w*|директор\w*)\b', re.I)
_TITLE_GRADE = re.compile(r'\b(?:junior|джун\w*|младш\w*)\b', re.I)
_MENTOR = re.compile(r'\b(?:mentor\w*|наставни\w*|обуча\w*|hire|hiring|найм\w*|нанима\w*|подбор\w*)\b', re.I)
_LABEL_GRADE = re.compile(r'(?:#(?:junior|джун\w*)\b|\b(?:уровень|грейд|grade|level|seniority)\s*:\s*#?(?:junior|джун\w*|intern|стаж\w*)\b)', re.I)
_MULTI = re.compile(r'\b(?:(?:[2-9]|[1-9]\d+)(?:\s*[-–—]\s*\d+)?|1\s*[-–—]\s*[2-9]\d*|две|три|четыре|пять|несколько)\s+(?:ваканси\w*|вакансі\w*|ролей|роли|позици\w*|open\s+roles|roles|positions|openings)\b', re.I)
_WORKLOAD_PERIOD = re.compile(r'^.{0,15}?\b(?:в\s+(?:месяц|квартал|неделю)|ежемесячно|per\s+(?:month|quarter)|a\s+month)\b', re.I)
_WORKLOAD_ACTION = re.compile(r'\b(?:закрыва\w*|закрыти\w*|закрыть|close\w*|closing)\b', re.I)
_LINKEDIN = re.compile(r'\blinkedin\s+$', re.I)
_BULLET = re.compile(r'^\s*(?:[-–—•*📌📍🔹🔸✅]|\d+[.)])\s*')
_LOCATION = re.compile(r'\b(?:только\s+(?:для\s+)?(?:граждан|резидент)\w*|граждан\w*\s+(?:рф|россии|рб|беларуси|казахстана|украины|us|usa|eu)|(?:налогов\w*\s+)?резидент\w*\s+(?:рф|россии)|находит\w*\s+(?:в|на\s+территории)\s+(?:рф|россии)|must\s+be\s+(?:based|located|living)\s+in|(?:us|usa|eu|uk)[- ]only|only\s+(?:us|usa|eu|uk)|right\s+to\s+work\s+in|work\s+authori[sz]ation|eligible\s+to\s+work\s+in)\b', re.I)
_SCAM = re.compile(r'\b(?:mlm|сетев\w*\s+маркетинг\w*|инфобиз\w*|доход\s+в\s+свободное\s+время|пассивн\w*\s+доход\w*|без\s+вложений|оплата\s+только\s+за\s+(?:закрыт\w*|результат\w*)|(?:только|лишь)\s+процент\w*|без\s+оклада|оклада\s+нет|commission[- ]only|google\s?form\w*|forms\.gle|docs\.google\.com/forms)\b', re.I)
_APPLY_TASK = re.compile(r'\b(?:заполн\w*\s+(?:анкет\w*|форм\w*)|тестов\w*\s+задани\w*|видео[- ]?визитк\w*)\b', re.I)
_APPLY_MARKER = re.compile(r'\b(?:отклик\w*|apply|application|резюме\s+не\s+(?:рассматрива|принима)\w*|вместо\s+резюме|сначала|перед\s+собеседованием|для\s+рассмотрения)\b', re.I)
_SPONSOR = re.compile(r'\b(?:provide\w*|sponsor\w*|support\w*|help\w*|assist\w*|предоставля\w*|оформ\w*|помож\w*|помога\w*)\b', re.I)
_WORK_AUTH = re.compile(r'\b(?:work\s+authori[sz]ation|right\s+to\s+work|eligible\s+to\s+work)\b', re.I)
_NUMBER = r'\d{1,3}(?:[ ,\u00a0]\d{3})+|\d+'
_SALARY = re.compile(rf'(?<!\w)(?:(?P<before>[$€₽])[ \t\u00a0]*)?(?P<low>{_NUMBER})(?:[ \t\u00a0]*[-–—][ \t\u00a0]*(?:(?P<upper_currency>[$€₽])[ \t\u00a0]*)?(?P<high>{_NUMBER}))?[ \t\u00a0]*(?P<after>[$€₽]|р\.(?!\w)|руб\w*\b|usd\b|eur\b|rub\b)?', re.I)


@lru_cache(maxsize=256)
def _role_patterns(roles: tuple[str, ...]):
    patterns = []
    for role in roles:
        tokens = role.split()
        last = tokens[-1]
        suffix = (r'(?:а|у|ом|е|ы|и|ой|ей|ов|ам|ами|ах)?'
                  if re.search(r'[А-Яа-яЁё]$', last) and last[-1].lower() not in 'аяыеиь'
                  and len(last) > 3 else '')
        pattern = r'\s+'.join(re.escape(token) for token in tokens)
        patterns.append(re.compile(r'(?<!\w)' + pattern + suffix + r'(?!\w)', re.I))
    return tuple(patterns)


_ROLE_CACHE = None


def _profile_roles(profiles) -> tuple[str, ...]:
    global _ROLE_CACHE
    snapshot = dict(profiles)
    if _ROLE_CACHE is not None:
        cached_profiles, result = _ROLE_CACHE
        if (cached_profiles.keys() == snapshot.keys() and
                all(cached_profiles[key] is profile for key, profile in snapshot.items())):
            return result
    roles = set()
    for profile in profiles.values():
        roles.update(role.strip() for role in (getattr(profile, 'target_roles', None) or [])
                     if isinstance(role, str) and role.strip())
        roles.update(name for name, _ in effective_scoring(profile).adjacent_roles)
    result = tuple(sorted(roles))
    _ROLE_CACHE = (snapshot, result)
    return result


def _multiple_vacancies(text: str, lines: list[str], roles: tuple[str, ...]) -> bool:
    for match in _MULTI.finditer(text):
        clause = re.split(r'[.;!?\n]', text[:match.start()])[-1]
        if not _WORKLOAD_ACTION.search(clause) and not _WORKLOAD_PERIOD.search(text[match.end():]):
            return True
    role_bullets = 0
    for line in lines[1:]:
        bullet = _BULLET.match(line)
        if not bullet or len(line.strip()) > 90:
            continue
        content = line[bullet.end():]
        if any(m.start() < 30 and not _LINKEDIN.search(content[:m.start()])
               for pattern in _role_patterns(roles) for m in pattern.finditer(content)):
            role_bullets += 1
    return role_bullets >= 2


def extract_salary(text: str) -> tuple[int, str] | None:
    for m in _SALARY.finditer(text or ''):
        currency = (m.group('before') or m.group('upper_currency') or m.group('after') or '').lower()
        if not currency:
            continue
        code = 'USD' if currency in ('$', 'usd') else 'EUR' if currency in ('€', 'eur') else 'RUB'
        value = int(re.sub(r'\D', '', m.group('high') or m.group('low')))
        return value, code
    return None


def autopilot_checks(text: str, profile, cfg, *, profiles: dict, score: int | None,
                     username: str | None = None) -> list[Check]:
    text = text or ''
    missing = missing_scoring_fields(profile)
    fmt_reason = _format_block(text, profile, cfg) if not missing else None
    lines = [line for line in text.splitlines() if line.strip()]
    titles = '\n'.join(line for line in lines[:2] if len(line.strip()) <= 100)
    intern = False
    for match in _GRADE.finditer(text):
        before = re.split(r'[.;!?\n]', text[:match.start()])[-1]
        if not (re.match(r'(?:intern|стаж)', match.group(), re.I) and _MENTOR.search(before)):
            intern = True
            break
    assistant_junior = any(_ASSISTANT_GRADE.search(line) and not _SENIOR_TITLE.search(line)
                           for line in titles.splitlines())
    junior = bool(intern or _LABEL_GRADE.search(text) or _TITLE_GRADE.search(titles)
                  or assistant_junior)
    grades = effective_scoring(profile).grades
    grade = grades[0] if grades else None
    grade_block = False if grade == 'intern' else intern if grade == 'junior' else junior
    salary = extract_salary(text)
    limit = getattr(cfg.tg_outreach, 'autopilot_min_salary_' + salary[1].lower(), None) if salary and salary[1] != 'EUR' else None
    salary_ok = not (salary and limit is not None and salary[0] < limit)
    multi = _multiple_vacancies(text, lines, _profile_roles(profiles))
    languages = missing_languages(text, profile)
    clauses = re.split(r'[;.!?\n]', text)
    scam = bool(_SCAM.search(text) or any(_APPLY_TASK.search(c) and _APPLY_MARKER.search(c) for c in clauses)
                or (username and username.lower().rstrip().endswith('bot')))
    location_block = any(
        _LOCATION.search(c)
        and not (_WORK_AUTH.search(c) and _SPONSOR.search(c)
                 and all(_WORK_AUTH.match(m.group()) for m in _LOCATION.finditer(c)))
        and not geo_confirmed_eligible(c, profile, cfg)
        for c in clauses
    )
    return [
        Check('profile_complete', not missing, 'профиль неполный: ' + ', '.join(missing) if missing else 'профиль заполнен'),
        Check('full_time', not ('full_time' in effective_scoring(profile).employment_preferences
                                and 'part_time' not in effective_scoring(profile).employment_preferences)
              or not _PART.search(text) or bool(_FULL.search(text)), 'неполная занятость'),
        Check('not_mass', not is_mass_hiring(text), 'массовый подбор'),
        Check('format', fmt_reason is None, fmt_reason or 'удалёнка или релокация'),
        Check('grade', not grade_block, 'начальный уровень'),
        Check('salary', salary_ok, f'{salary[0]} {salary[1]}' if salary else 'не указана'),
        Check('single_vacancy', not multi, 'несколько вакансий'),
        Check('languages', not languages, 'обязателен ' + ', '.join(LANGUAGE_NAMES[code] for code in LANGUAGES if code in languages)),
        Check('no_location_restriction', not location_block, 'ограничение по местоположению'),
        Check('no_scam', not scam, 'подозрительные условия или бот'),
        Check('match', score is not None and score >= cfg.tg_outreach.autopilot_min_match, 'мэтч неизвестен' if score is None else f'мэтч {score}'),
    ]


def first_failure(checks) -> Check | None:
    return next((check for check in checks if not check.ok), None)


def shadow_threshold_table(rows, now_utc, silence_days, thresholds=(70, 75, 80, 85)) -> list[dict]:
    result = []
    for threshold in thresholds:
        would_send = decided = agreed = 0
        for row in rows:
            try:
                checks = json.loads(row['checks'])
                if not isinstance(checks, list) or not any(c['name'] == 'draft' and c['ok'] is True for c in checks):
                    continue
                if any(c['ok'] is not True for c in checks if c['name'] != 'match') or row['score'] is None or row['score'] < threshold:
                    continue
            except (TypeError, ValueError, KeyError, IndexError):
                continue
            would_send += 1
            decision = owner_decision(row['outreach_status'], row['vacancy_created_at'], now_utc, silence_days)
            if decision is not None:
                decided += 1
                agreed += decision == 'yes'
        result.append(dict(threshold=threshold, would_send=would_send, decided=decided, agreed=agreed, precision=agreed / decided if decided else None))
    return result
