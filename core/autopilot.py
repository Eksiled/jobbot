"""Pure Telegram autopilot decisions and shadow comparison."""
import json
import re
from collections import Counter
from datetime import UTC, datetime, timedelta
from typing import NamedTuple

from core.relocation import (
    autopilot_relocation_block,
    has_relocation,
    relocation_verdict,
    work_format,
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


def pre_score_block(text: str, candidate_location: str) -> str | None:
    if is_mass_hiring(text):
        return "массовый подбор"
    return _format_block(text, candidate_location)


def _format_block(text: str, candidate_location: str) -> str | None:
    fmt = work_format(text)
    negated = remote_negated(text)
    if (fmt == 'remote' and not negated) or has_relocation(text):
        return None
    reason = autopilot_relocation_block(relocation_verdict(text, candidate_location))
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
_GRADE = re.compile(r'\b(?:стаж[её]р\w*|intern(?:ship)?s?|ассистент\w*\s+рекрутер\w*|помощник\w*\s+рекрутер\w*|recruit\w*\s+assistant|без\s+опыта|опыт\s+не\s+(?:требуется|обязателен|важен)|обуча(?:ем|им)\s+с\s+нуля|no\s+experience\s+(?:required|needed))\b', re.I)
_TITLE_GRADE = re.compile(r'\b(?:junior|джун\w*|младш\w*)\b', re.I)
_MENTOR = re.compile(r'\b(?:mentor\w*|наставни\w*|обуча\w*|hire|hiring|найм\w*|нанима\w*|подбор\w*)\b', re.I)
_LABEL_GRADE = re.compile(r'(?:#(?:junior|джун\w*)\b|\b(?:уровень|грейд|grade|level|seniority)\s*:\s*#?(?:junior|джун\w*|intern|стаж\w*)\b)', re.I)
_MULTI = re.compile(r'\b(?:(?:[2-9]|[1-9]\d+)(?:\s*[-–—]\s*\d+)?|1\s*[-–—]\s*[2-9]\d*|две|три|четыре|пять|несколько)\s+(?:ваканси\w*|вакансі\w*|ролей|роли|позици\w*|open\s+roles|roles|positions|openings)\b', re.I)
_WORKLOAD_PERIOD = re.compile(r'^.{0,15}?\b(?:в\s+(?:месяц|квартал|неделю)|ежемесячно|per\s+(?:month|quarter)|a\s+month)\b', re.I)
_WORKLOAD_ACTION = re.compile(r'\b(?:закрыва\w*|закрыти\w*|закрыть|close\w*|closing)\b', re.I)
_LINKEDIN = re.compile(r'\blinkedin\s+$', re.I)
_ROLE = re.compile(r'\b(?:recruiter|рекрутер\w*|sourcer|сорсер\w*|hrbp|hr\s+business\s+partner|head\s+of\s+\w+|talent\s+acquisition|teamlead|team\s+lead|тимлид\w*|hr[- ]?менеджер\w*|hr[- ]?директор\w*|executive\s+recruiter)\b', re.I)
_BULLET = re.compile(r'^\s*(?:[-–—•*📌📍🔹🔸✅]|\d+[.)])\s*')
_REQUIRED = re.compile(r'\b(?:обязательн\w*|required|must|fluent|свободн\w*|носител\w*|native|c1|c2|b2|upper[- ]intermediate|advanced|требовани\w*)\b', re.I)
_SOFT = re.compile(r'\b(?:плюс\w*|будет\s+плюсом|nice\s+to\s+have|preferred|желательн\w*|приветству\w*|a\s+plus)\b', re.I)
_LOCATION = re.compile(r'\b(?:только\s+(?:для\s+)?(?:граждан|резидент)\w*|граждан\w*\s+(?:рф|россии|рб|беларуси|казахстана|украины|us|usa|eu)|(?:налогов\w*\s+)?резидент\w*\s+(?:рф|россии)|находит\w*\s+(?:в|на\s+территории)\s+(?:рф|россии)|must\s+be\s+(?:based|located|living)\s+in|(?:us|usa|eu|uk)[- ]only|only\s+(?:us|usa|eu|uk)|right\s+to\s+work\s+in|work\s+authori[sz]ation|eligible\s+to\s+work\s+in)\b', re.I)
_SCAM = re.compile(r'\b(?:mlm|сетев\w*\s+маркетинг\w*|инфобиз\w*|доход\s+в\s+свободное\s+время|пассивн\w*\s+доход\w*|без\s+вложений|оплата\s+только\s+за\s+(?:закрыт\w*|результат\w*)|(?:только|лишь)\s+процент\w*|без\s+оклада|оклада\s+нет|commission[- ]only|google\s?form\w*|forms\.gle|docs\.google\.com/forms)\b', re.I)
_APPLY_TASK = re.compile(r'\b(?:заполн\w*\s+(?:анкет\w*|форм\w*)|тестов\w*\s+задани\w*|видео[- ]?визитк\w*)\b', re.I)
_APPLY_MARKER = re.compile(r'\b(?:отклик\w*|apply|application|резюме\s+не\s+(?:рассматрива|принима)\w*|вместо\s+резюме|сначала|перед\s+собеседованием|для\s+рассмотрения)\b', re.I)
_SPONSOR = re.compile(r'\b(?:provide\w*|sponsor\w*|support\w*|help\w*|assist\w*|предоставля\w*|оформ\w*|помож\w*|помога\w*)\b', re.I)
_WORK_AUTH = re.compile(r'\b(?:work\s+authori[sz]ation|right\s+to\s+work|eligible\s+to\s+work)\b', re.I)
_NUMBER = r'\d{1,3}(?:[ ,\u00a0]\d{3})+|\d+'
_SALARY = re.compile(rf'(?<!\w)(?:(?P<before>[$€₽])[ \t\u00a0]*)?(?P<low>{_NUMBER})(?:[ \t\u00a0]*[-–—][ \t\u00a0]*(?:(?P<upper_currency>[$€₽])[ \t\u00a0]*)?(?P<high>{_NUMBER}))?[ \t\u00a0]*(?P<after>[$€₽]|р\.(?!\w)|руб\w*\b|usd\b|eur\b|rub\b)?', re.I)


def _multiple_vacancies(text: str, lines: list[str]) -> bool:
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
        if any(m.start() < 30 and not _LINKEDIN.search(content[:m.start()]) for m in _ROLE.finditer(content)):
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


def autopilot_checks(text: str, candidate_location: str, cfg, *, score: int | None, username: str | None = None) -> list[Check]:
    text = text or ''
    fmt_reason = _format_block(text, candidate_location)
    lines = [line for line in text.splitlines() if line.strip()]
    titles = '\n'.join(line for line in lines[:2] if len(line.strip()) <= 100)
    junior = bool(_LABEL_GRADE.search(text) or _TITLE_GRADE.search(titles))
    for match in _GRADE.finditer(text):
        before = re.split(r'[.;!?\n]', text[:match.start()])[-1]
        if not (re.match(r'(?:intern|стаж)', match.group(), re.I) and _MENTOR.search(before)):
            junior = True
            break
    salary = extract_salary(text)
    limit = getattr(cfg, 'autopilot_min_salary_' + salary[1].lower(), None) if salary and salary[1] != 'EUR' else None
    salary_ok = not (salary and limit is not None and salary[0] < limit)
    multi = _multiple_vacancies(text, lines)
    stems = [re.escape(s) + r'\w*' for s in cfg.autopilot_forbidden_languages if s]
    lang = re.compile(r'\b(?:' + '|'.join(stems) + r')\b', re.I) if stems else None
    bad_language = False
    if lang:
        for segment in re.split(r'[,;.!?\n]', text):
            mentions = list(lang.finditer(segment))
            for i, mention in enumerate(mentions):
                start = max(0, mention.start() - 30, mentions[i - 1].end() if i else 0)
                end = min(len(segment), mention.end() + 30,
                          mentions[i + 1].start() if i + 1 < len(mentions) else len(segment))
                window = segment[start:end]
                if _REQUIRED.search(window) and not _SOFT.search(window):
                    bad_language = True
    clauses = re.split(r'[;.!?\n]', text)
    scam = bool(_SCAM.search(text) or any(_APPLY_TASK.search(c) and _APPLY_MARKER.search(c) for c in clauses)
                or (username and username.lower().rstrip().endswith('bot')))
    location_block = any(_LOCATION.search(c) and not (_WORK_AUTH.search(c) and _SPONSOR.search(c)
                         and all(_WORK_AUTH.match(m.group()) for m in _LOCATION.finditer(c))) for c in clauses)
    return [
        Check('full_time', not _PART.search(text) or bool(_FULL.search(text)), 'неполная занятость'),
        Check('not_mass', not is_mass_hiring(text), 'массовый подбор'),
        Check('format', fmt_reason is None, fmt_reason or 'удалёнка или релокация'),
        Check('grade', not junior, 'начальный уровень'),
        Check('salary', salary_ok, f'{salary[0]} {salary[1]}' if salary else 'не указана'),
        Check('single_vacancy', not multi, 'несколько вакансий'),
        Check('languages', not bad_language, 'обязателен запрещённый язык'),
        Check('no_location_restriction', not location_block, 'ограничение по местоположению'),
        Check('no_scam', not scam, 'подозрительные условия или бот'),
        Check('match', score is not None and score >= cfg.autopilot_min_match, 'мэтч неизвестен' if score is None else f'мэтч {score}'),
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
