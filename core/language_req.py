"""Conservative, deterministic language requirement matching."""
import logging
import re

from core.text_norm import split_clauses

logger = logging.getLogger(__name__)

LANGUAGES = {
    'en': ('english', 'английск'), 'de': ('german', 'deutsch', 'немецк'),
    'ru': ('russian', 'русск'), 'es': ('spanish', 'español', 'испанск'),
    'fr': ('french', 'français', 'французск'), 'it': ('italian', 'итальянск'),
    'pt': ('portuguese', 'португальск'), 'pl': ('polish', 'польск'),
    'tr': ('turkish', 'турецк'), 'ar': ('arabic', 'арабск'),
    'zh': ('chinese', 'mandarin', 'китайск'), 'uk': ('ukrainian', 'украинск'),
    'nl': ('dutch', 'нидерландск', 'голландск'), 'he': ('hebrew', 'иврит'),
    'ja': ('japanese', 'японск'), 'ko': ('korean', 'корейск'),
}
LANGUAGE_NAMES = dict(zip(LANGUAGES, (
    'английский', 'немецкий', 'русский', 'испанский', 'французский',
    'итальянский', 'португальский', 'польский', 'турецкий', 'арабский',
    'китайский', 'украинский', 'нидерландский', 'иврит', 'японский', 'корейский',
), strict=True))


def _pattern(aliases):
    alternatives = (
        re.escape(alias) + (r'\w*' if any('а' <= ch <= 'я' for ch in alias) else '')
        for alias in aliases
    )
    return r'\b(?:' + '|'.join(alternatives) + r')\b'


_OPTIONAL = re.compile(
    r'\b(?:plus|nice\s+to\s+have|preferred|bonus|желатель\w*|'
    r'будет\s+плюсом|приветствуется|как\s+преимуществ\w*|'
    r'(?:is|would\s+be|as)\s+an\s+advantage|is\s+advantageous|'
    r'speakers\s+(?:are\s+)?welcome)\b', re.I,
)
_LANGUAGE_PATTERNS = {
    code: re.compile(_pattern(aliases), re.I) for code, aliases in LANGUAGES.items()
}
_ANY_LANGUAGE = _pattern(tuple(alias for aliases in LANGUAGES.values() for alias in aliases))
_LANGUAGE_SEPARATOR = r'\s*(?:and|or|и|/|,|[-–—])\s*'
_LANGUAGE_CONJUNCTION = re.compile(
    rf'({_ANY_LANGUAGE})\s*(?:\b(?:and|и)\b|,)\s*(?={_ANY_LANGUAGE})', re.I,
)
_NEGATED = re.compile(
    rf'(?:{_ANY_LANGUAGE}(?:\s+language|\s+язык\w*)?\s+'
    r'(?:is\s+)?(?:not\s+(?:required|necessary|needed|essential|mandatory|a\s+must)|'
    r'optional|не\s+(?:требуется|обязател\w*|необходим\w*|нужно)|необязател\w*)\b|'
    r'\b(?:no\s+need\s+(?:for|to\s+(?:speak|know))\s+|'
    r'(?:не\s+(?:требуется|обязател\w*|необходим\w*|нужно)|необязател\w*)\s+'
    r'(?:(?:знание|владение|уровень)\s+(?:\w+\s+)?)?)'
    rf'{_ANY_LANGUAGE}(?:\s+язык\w*)?)', re.I,
)
_EXPLICIT_REQUIREMENT = re.compile(
    r'\b(?:required|must|need\w*|essential|mandatory|обязател\w*|требуется)\b', re.I,
)
_REQUIRED_PATTERNS = {}
_ADJECTIVE_PATTERNS = {}
_BEGINNER_LANGUAGE = {}
for _code, _aliases in LANGUAGES.items():
    _lang = _pattern(_aliases)
    _before = rf'(?:{_ANY_LANGUAGE}{_LANGUAGE_SEPARATOR})*'
    _after = rf'(?:{_LANGUAGE_SEPARATOR}{_ANY_LANGUAGE})*'
    _patterns = (
        rf'{_lang}(?:\s+language)?(?:\s+(?:skills|proficiency))?\s+(?:is\s+)?'
        r'(?:required|a\s+must|mandatory|essential|needed)\b',
        rf'\b(?:must|need\s+to|have\s+to)\s+(?:speak|be\s+fluent\s+in|have\s+fluent)\s+{_lang}',
        rf'{_lang}[- ](?:speaking|speaker)\s+(?:(?:is\s+)?required|role|position)\b',
        rf'{_lang}(?:\s+язык\w*)?\s+(?:обязател\w*|необходим\w*|требуется)\b',
        rf'(?<!\bне )\b(?:обязател\w*|необходим\w*|требуется|нужно)\s+'
        rf'(?:(?:знание|владение|уровень)\s+(?:\w+\s+)?{_lang}|{_lang}\s+язык\w*\b)',
        rf'\b(?:fluent(?:\s+in)?|fluency\s+in|proficient\s+in|'
        rf'(?:working\s+)?proficiency\s+in)\s+{_before}{_lang}{_after}(?![-–—]\w)',
        rf'{_lang}\s+(?:fluency|proficiency)\b',
        rf'{_lang}\s*(?:[:–—-]\s*|\(\s*|\s+)(?:native|fluent|b2|c1|c2)\b',
        rf'\bbilingual\s+(?:in\s+)?\(?\s*{_before}{_lang}{_after}',
        rf'{_before}{_lang}{_after}\s+bilingual\b',
        rf'\bсвободн\w*\s+(?:владение\s+)?{_lang}',
        rf'{_lang}\s*[–—-]\s*свободно\b',
        rf'{_lang}\s+на\s+уровне\s+(?:b2|c1|c2)\b',
        rf'\bвладение\s+{_lang}\s+язык\w*\s*\(\s*(?:b2|c1|c2)\b',
    )
    _REQUIRED_PATTERNS[_code] = tuple(re.compile(pattern, re.I) for pattern in _patterns)
    _ADJECTIVE_PATTERNS[_code] = re.compile(
        rf'\b(?:native|advanced|strong|excellent|business[-\s]+level)\s+'
        rf'{_before}{_lang}(?>{_after})'
        r'(?=\s*(?:$|[.,;:!?)]|\(written\s+and\s+spoken\)|'
        r'\b(?:language|skills|level|proficiency|communication)\b|'
        r'\bis\s+(?:required|a\s+must)\b))', re.I,
    )
    _BEGINNER_LANGUAGE[_code] = re.compile(
        rf'(?:\b(?:basic|a1|a2|начальн\w*)\s+{_lang}|'
        rf'{_lang}\s*(?:[:–—-]\s*|\(\s*|\s+)'
        r'(?:basic|a1|a2|начальн\w*)\b)', re.I,
    )
_GERMAN = re.compile(
    r'\b(?:deutschkenntnisse|fließend(?:e)?\s+deutsch|'
    r'verhandlungssicher(?:e|es)?\s+deutsch)\b', re.I,
)
_BEGINNER = re.compile(r'\b(?:a1|a2|basic|начальн\w*)\b', re.I)


def required_languages(text):
    result = set()
    text = re.sub(r'[^\S\n]+', ' ', text or '')
    text = re.sub(r'(?<=written)\s+and\s+(?=spoken\))', ' \ue002 ', text, flags=re.I)
    while True:
        protected = _LANGUAGE_CONJUNCTION.sub(lambda m: m.group(1) + '\ue001', text)
        if protected == text:
            break
        text = protected
    for clause in split_clauses(text):
        clause = clause.replace('\ue001', '/').replace('\ue002', 'and')
        if _OPTIONAL.search(clause):
            continue
        clause = _NEGATED.sub(' ', clause)
        for code, patterns in _REQUIRED_PATTERNS.items():
            if _BEGINNER_LANGUAGE[code].search(clause):
                continue
            speaker = re.search(
                rf'\bnative\s+{_pattern(LANGUAGES[code])}\s+speakers?\b', clause, re.I,
            )
            if (any(pattern.search(clause) for pattern in patterns)
                    or _ADJECTIVE_PATTERNS[code].search(clause)
                    or (speaker and _EXPLICIT_REQUIREMENT.search(clause))):
                result.add(code)
        if _GERMAN.search(clause) and not _BEGINNER_LANGUAGE['de'].search(clause):
            result.add('de')
    return result


def merge_required(text_required, analyses, text):
    result = set(text_required)
    if not isinstance(text, str):
        return result
    for analysis in analyses:
        if not isinstance(analysis, dict):
            continue
        values = analysis.get('required_languages')
        if not isinstance(values, list) or not all(isinstance(value, str) for value in values):
            continue
        result.update(
            value.lower() for value in values
            if value.lower() in _LANGUAGE_PATTERNS and _LANGUAGE_PATTERNS[value.lower()].search(text)
        )
    return result


def required_for(text, analyses):
    return merge_required(required_languages(text), analyses, text)


def candidate_languages(profile, base=None):
    entries = getattr(profile, 'languages', None) or getattr(base, 'languages', None) or []
    if not entries:
        return None
    result = set()
    recognised = False
    for entry in entries:
        if not isinstance(entry, str):
            continue
        named = {code for code, pattern in _LANGUAGE_PATTERNS.items() if pattern.search(entry)}
        recognised = recognised or bool(named)
        if not _BEGINNER.search(entry):
            result.update(named)
    return result if recognised else None


def missing_languages(text, profile, base=None):
    known = candidate_languages(profile, base)
    required = required_languages(text) if isinstance(text, str) else text
    return required - known if known is not None else set()


def language_warning(missing):
    return '⚠️ нужен ' + ', '.join(LANGUAGE_NAMES[code] for code in LANGUAGES if code in missing)


def apply_language_cap(scores, missing_by_profile, cap):
    result = {key: entry.copy() if isinstance(entry, dict) else entry for key, entry in scores.items()}
    for key, entry in result.items():
        missing = missing_by_profile.get(key)
        if missing and isinstance(entry, dict) and type(entry.get('score')) is int and entry['score'] > cap:
            entry.setdefault('raw_score', entry['score'])
            entry['score'] = cap
            reason = entry.get('reason') or ''
            entry['reason'] = (reason + '; ' if reason else '') + language_warning(missing)
    return result


def cap_profiles(scores, text, profiles, base, cap):
    required = required_languages(text) if isinstance(text, str) else text
    missing = {key: missing_languages(required, profile, base) for key, profile in profiles.items()}
    return apply_language_cap(scores, missing, cap)


def language_settings(cfg, profiles):
    general = getattr(cfg, 'general', None)
    return getattr(general, 'language_cap', 30), next(iter(profiles.values()), None)


def capped_analysis(result, text, profiles, base, cap, analyses):
    from core.scoring import ProfileScores, best_key_from_scores

    original_key = result.best_key
    scores = cap_profiles(result.scores, text, profiles, base, cap)
    key = best_key_from_scores(scores)
    result = ProfileScores(scores, key, scores[key]['score'], scores[key]['reason'])
    if key not in analyses:
        logger.warning('Missing analysis for capped winner %s; using fallback', key)
    info = dict(analyses.get(key, analyses.get(original_key) or {}))
    info.update(score=result.best_score, reason=result.best_reason)
    return result, info


def language_gate_score(raw, capped, best_score, final_score):
    if any(capped[key]['score'] < value['score'] for key, value in raw.items()):
        return final_score
    return best_score
