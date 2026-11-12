"""Conservative, deterministic language requirement matching."""
import re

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
    return r'\b(?:' + '|'.join(re.escape(a) + (r'\w*' if re.search('[а-я]', a) else '')
                               for a in aliases) + r')\b'


def required_languages(text):
    result = set()
    for clause in re.split(r'[.;!?\n]', text or ''):
        if re.search(r'\b(?:plus|nice\s+to\s+have|advantage|preferred|bonus|желатель\w*|'
                     r'будет\s+плюсом|приветствуется|как\s+преимуществ\w*)\b', clause, re.I):
            continue
        for code, aliases in LANGUAGES.items():
            lang = _pattern(aliases)
            patterns = (
                rf'{lang}(?:\s+language)?(?:\s+(?:skills|proficiency))?\s+(?:is\s+)?'
                r'(?:required|a\s+must|mandatory|essential|needed)\b',
                rf'\b(?:must|need\s+to|have\s+to)\s+(?:speak|be\s+fluent\s+in|have\s+fluent)\s+{lang}',
                rf'{lang}[- ](?:speaking|speaker)\s+(?:(?:is\s+)?required|role|position)\b',
                rf'{lang}(?:\s+язык\w*)?\s+(?:обязател\w*|необходим\w*|требуется)\b',
                rf'\b(?:требуется|обязательно)\s+знание\s+{lang}',
            )
            if any(re.search(pattern, clause, re.I) for pattern in patterns):
                result.add(code)
        if re.search(r'\b(?:deutschkenntnisse|fließend(?:e)?\s+deutsch|'
                     r'verhandlungssicher(?:e|es)?\s+deutsch)\b', clause, re.I):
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
        named = {code for code, aliases in LANGUAGES.items()
                 if re.search(_pattern(aliases), entry, re.I)}
        recognised = recognised or bool(named)
        if not re.search(r'\b(?:a1|a2|basic|начальн\w*)\b', entry, re.I):
            result.update(named)
    return result if recognised else None


def missing_languages(text, profile, base=None):
    known = candidate_languages(profile, base)
    return required_languages(text) - known if known is not None else set()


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
    missing = {key: missing_languages(text, profile, base) for key, profile in profiles.items()}
    return apply_language_cap(scores, missing, cap)
