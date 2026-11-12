"""Conservative detection of explicit geographic restrictions on remote work."""

import re
from functools import lru_cache

from core.relocation import COUNTRY_ALIASES, alias_pattern
from core.scoring_v2 import (
    Preset,
    allowed_scoring_countries,
    country_key,
    effective_scoring,
)
from core.text_norm import split_clauses


def _geo_preset(cfg):
    section = getattr(cfg, 'scoring_v2', None)
    groups = getattr(section, 'country_groups', None)
    aliases = getattr(section, 'country_aliases', None)
    known = getattr(section, 'known_countries', None)
    return Preset(
        name="geo",
        weights={},
        bonuses={},
        scales={},
        country_groups=groups if isinstance(groups, dict) else {},
        country_aliases=aliases if isinstance(aliases, dict) else {},
        known_countries=tuple(known) if isinstance(known, (list, tuple)) else (),
    )


def _build_country_resolver(cfg):
    preset = _geo_preset(cfg)
    names = (*preset.known_countries, *preset.country_groups, *preset.country_aliases)
    aliases = {name: country_key(name, preset) for name in names if isinstance(name, str)}
    normalized = {name.casefold(): value for name, value in aliases.items()}
    for code, variants in COUNTRY_ALIASES.items():
        target = next(
            (normalized[a.casefold()] for a in variants if a.casefold() in normalized), None,
        )
        if target:
            for alias in (code, *variants):
                aliases.setdefault(alias, target)
    return aliases


def _freeze(value):
    if isinstance(value, dict):
        return tuple((_freeze(key), _freeze(item)) for key, item in value.items())
    if isinstance(value, (list, tuple)):
        return tuple(_freeze(item) for item in value)
    return value


_resolver_key = None
_resolver_value = None


def country_resolver(cfg):
    global _resolver_key, _resolver_value
    preset = _geo_preset(cfg)
    key = _freeze((
        preset.country_groups, preset.country_aliases, preset.known_countries,
        COUNTRY_ALIASES,
    ))
    if key != _resolver_key:
        _resolver_value = _build_country_resolver(cfg)
        _resolver_key = key
    return _resolver_value


_TEMPLATES = (
    r"{c}[-\s]+only\b",
    r"\bremote\s+(?:within|in|from)\s+(?:the\s+)?{c}(?!\s+time\s+zone)",
    r"\bremote\s+position\s+in\s+(?:[^,;\n]+,\s*)?{c}",
    r"{c}[-\s]+based\s+(?:candidates|applicants|talent|professionals|residents)\b",
    r"\bmust\s+be\s+{c}[-\s]+based\b",
    r"\bonly\s+based\s+in\s+(?:the\s+)?{c}",
    r"\bmust\s+(?:be\s+based|reside|live|be\s+located)\s+in\s+(?:the\s+)?{c}",
    r"\bbased\s+in\s+(?:the\s+)?{c}\s+(?:required|only)\b",
    r"{c}\s+work\s+authori[sz]ation\b",
    r"\bauthori[sz]ed\s+to\s+work\s+in\s+(?:the\s+)?{c}",
    r"\bmust\s+be\s+(?:a\s+)?{c}\s+citizen\b",
    r"{c}\s+citizen(?:s|ship)?\s+(?:is\s+)?(?:required|only)\b",
    r"\brequires?\s+{c}\s+citizenship\b",
    r"{c}\s+green\s+card\b",
    r"\b(?:right|eligible)\s+to\s+work\s+in\s+(?:the\s+)?{c}",
    r"\bудал[её]нно\s+(?:только\s+)?(?:из|по|в)\s+{c}",
    r"\bтолько\s+(?:для\s+)?(?:резидентов|граждан)\s+{c}",
    r"\bгражданство\s+{c}\s+обязательно\b",
    r"\b(?:находиться|проживать)\s+в\s+{c}",
)
_NEGATED = re.compile(
    r'\b(?:not\s+(?:required|needed|necessary)|'
    r'is\s+not\s+a\s+requirement|no\s+(?!visa\s+sponsorship\b).*?'
    r'\b(?:needed|required)|не\s+(?:требуется|обязатель\w*)|необязатель\w*)\b',
    re.I,
)
_GEO_REQUIREMENT = re.compile(
    r'\b(?:location|located|based|reside|residence|residency|resident|'
    r'citizenship|citizen|work\s+authori[sz]ation|authori[sz]ed|'
    r'work\s+permit|right\s+to\s+work|visa|гражданств\w*|граждан\w*|'
    r'резидент\w*|местонахожден\w*|проживан\w*|'
    r'разрешени\w*\s+на\s+работу|виз\w*)\b',
    re.I,
)
_SPONSORSHIP = re.compile(r'\bno\s+visa\s+sponsorship\b', re.I)
_THIS_COUNTRY = re.compile(r'\bauthori[sz]ed\s+to\s+work\s+in\s+this\s+country\b', re.I)


@lru_cache(maxsize=16)
def _compiled_patterns(items):
    result = []
    for alias, canonical in items:
        pattern = alias_pattern(alias).pattern
        if len(alias) == 2 and alias.isascii():
            pattern = f'(?-i:{pattern})'
        result.append((
            canonical, re.compile(pattern, re.I),
            tuple(re.compile(template.format(c=pattern), re.I) for template in _TEMPLATES),
        ))
    return tuple(result)


def _negated_geo_spans(clause, patterns):
    aliases = [alias for _, alias, _ in patterns]
    spans = []
    for match in _NEGATED.finditer(clause):
        phrase = match.group()
        if re.match(r'no\s', phrase, re.I):
            if _GEO_REQUIREMENT.search(phrase):
                spans.append(match.span())
            continue

        subject = re.sub(r'\s+is\s*$', '', clause[:match.start()], flags=re.I).rstrip()
        words = list(_GEO_REQUIREMENT.finditer(subject))
        country_matches = [candidate for alias in aliases for candidate in alias.finditer(subject)]
        for word in words:
            end = word.end()
            start = word.start()
            for country in country_matches:
                if country.end() <= start and not subject[country.end():start].strip():
                    start = country.start()
                if end <= country.start() and not subject[end:country.start()].strip():
                    end = country.end()
            if end == len(subject):
                spans.append((start, match.end()))
                break
    return spans


def _negates_geo(clause, countries):
    return bool(_negated_geo_spans(clause, _compiled_patterns(tuple(countries.items()))))


def _outside_negation(match, spans):
    return not any(match.start() < end and start < match.end() for start, end in spans)


def remote_geo_lock(text, location=None, *, countries):
    if not text:
        return None
    found = set()
    patterns = _compiled_patterns(tuple(countries.items()))
    clauses = split_clauses(text)
    for index, clause in enumerate(clauses):
        sponsorship = _SPONSORSHIP.search(clause)
        negated_spans = _negated_geo_spans(clause, patterns)
        next_clause = clauses[index + 1] if index + 1 < len(clauses) else ''
        region_and_country = (
            re.search(r'\bremote\s+position\s+in\s+\S', clause, re.I)
            and next_clause
            and re.search(re.escape(clause) + ',' + re.escape(next_clause), text)
        )
        for canonical, alias, templates in patterns:
            alias_matches = [
                match for match in alias.finditer(clause)
                if _outside_negation(match, negated_spans)
            ]
            if (sponsorship and alias_matches) or any(
                _outside_negation(match, negated_spans)
                for template in templates for match in template.finditer(clause)
            ):
                found.add(canonical)
            if region_and_country and re.fullmatch(
                r'\s*[^\w]*' + alias.pattern + r'[^\w]*\s*',
                next_clause,
                alias.flags,
            ):
                found.add(canonical)
        if location and any(
            _outside_negation(match, negated_spans)
            for match in _THIS_COUNTRY.finditer(clause)
        ):
            found.update(value for value, alias, _ in patterns if alias.search(location))
    return found or None


def allowed_countries(profile, base, cfg):
    return allowed_scoring_countries(effective_scoring(profile, base=base), _geo_preset(cfg))


def _expand_lock(lock, cfg):
    preset = _geo_preset(cfg)
    expanded = set(lock or ())
    for group, members in preset.country_groups.items():
        if country_key(group, preset) in expanded and isinstance(members, list):
            expanded.update(
                country_key(member, preset) for member in members if isinstance(member, str)
            )
    return expanded


def _locked_out(lock, expanded, profile, base, cfg):
    if not lock:
        return None
    allowed = allowed_countries(profile, base, cfg)
    return lock if allowed and not expanded & allowed else None


def geo_locked_out(text, profile, base, cfg, location=None):
    lock = remote_geo_lock(text, location, countries=country_resolver(cfg))
    return _locked_out(lock, _expand_lock(lock, cfg), profile, base, cfg)


def geo_eligible_profiles(profiles, text, cfg, location=None):
    if not profiles:
        return {}, None
    base = next(iter(profiles.values()))
    eligible = {}
    removed = None
    vacancy_lock = remote_geo_lock(text, location, countries=country_resolver(cfg))
    expanded = _expand_lock(vacancy_lock, cfg)
    for key, profile in profiles.items():
        lock = _locked_out(vacancy_lock, expanded, profile, base, cfg)
        if lock:
            removed = lock
        else:
            eligible[key] = profile
    return eligible, removed
