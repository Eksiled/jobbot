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
    r'(?:is|would\s+be|as)\s+an\s+advantage|is\s+advantageous)\b', re.I,
)
_LANGUAGE_PATTERNS = {
    code: re.compile(_pattern(aliases), re.I) for code, aliases in LANGUAGES.items()
}
_REQUIRED_PATTERNS = {}
for _code, _aliases in LANGUAGES.items():
    _lang = _pattern(_aliases)
    _patterns = (
        rf'{_lang}(?:\s+language)?(?:\s+(?:skills|proficiency))?\s+(?:is\s+)?'
        r'(?:required|a\s+must|mandatory|essential|needed)\b',
        rf'\b(?:must|need\s+to|have\s+to)\s+(?:speak|be\s+fluent\s+in|have\s+fluent)\s+{_lang}',
        rf'{_lang}[- ](?:speaking|speaker)\s+(?:(?:is\s+)?required|role|position)\b',
        rf'{_lang}(?:\s+язык\w*)?\s+(?:обязател\w*|необходим\w*|требуется)\b',
        rf'(?<!\bне )\b(?:обязател\w*|необходим\w*|требуется|нужно)\s+'
        rf'(?:(?:знание|владение|уровень)\s+(?:\w+\s+)?{_lang}|{_lang}\s+язык\w*\b)',
    )
    _REQUIRED_PATTERNS[_code] = tuple(re.compile(pattern, re.I) for pattern in _patterns)
_GERMAN = re.compile(
    r'\b(?:deutschkenntnisse|fließend(?:e)?\s+deutsch|'
    r'verhandlungssicher(?:e|es)?\s+deutsch)\b', re.I,
)
_BEGINNER = re.compile(r'\b(?:a1|a2|basic|начальн\w*)\b', re.I)


def required_languages(text):
    result = set()
    for clause in split_clauses(re.sub(r'[^\S\n]+', ' ', text or '')):
        if _OPTIONAL.search(clause):
            continue
        for code, patterns in _REQUIRED_PATTERNS.items():
            if any(pattern.search(clause) for pattern in patterns):
                result.add(code)
        if _GERMAN.search(clause):
            result.add('de')
    return result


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
