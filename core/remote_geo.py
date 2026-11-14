"""Conservative detection of explicit geographic restrictions on remote work."""

import logging
import re
from collections import OrderedDict
from functools import lru_cache

from core.relocation import COUNTRY_ALIASES, alias_pattern, vacancy_countries
from core.scoring_v2 import (
    Preset,
    allowed_scoring_countries,
    country_key,
    effective_scoring,
)
from core.text_norm import split_clauses

logger = logging.getLogger(__name__)
_warned_citizenship = set()
_warned_relocation = set()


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
_casefold_source = None
_casefold_value = None
_CITIZENSHIP_ALIASES = {'russian': 'russia', 'rf': 'russia'}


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


def _casefold_resolver(cfg):
    global _casefold_source, _casefold_value
    resolver = country_resolver(cfg)
    if resolver is not _casefold_source:
        _casefold_source = resolver
        _casefold_value = {key.casefold(): value for key, value in resolver.items()}
    return _casefold_value


_COUNTRY_ONLY = r"{c}[-\s]+only\b"
_PAREN_REMOTE = r"\bremote\s*\(\s*{c}(?:\s+only)?\s*\)"
_TEMPLATES = (
    ('residence', _COUNTRY_ONLY),
    ('residence', r"\bremote\s+(?:within|in|from)\s+(?:the\s+)?{c}(?!\s+time\s+zone)"),
    ('residence', r"\bremote\s+position\s+in\s+(?:[^,;\n]+,\s*)?{c}"),
    ('residence', r"{c}[-\s]+based\s+(?:candidates|applicants|talent|professionals|residents)\b"),
    ('residence', r"\bmust\s+be\s+{c}[-\s]+based\b"),
    ('residence', r"\bonly\s+based\s+in\s+(?:the\s+)?{c}"),
    ('residence', r"\bmust\s+(?:be\s+based|reside|live|be\s+located)\s+in\s+(?:the\s+)?{c}"),
    ('residence', r"\bbased\s+in\s+(?:the\s+)?{c}\s+(?:required|only)\b"),
    ('either', r"{c}\s+work\s+authori[sz]ation\b"),
    ('either', r"\bauthori[sz]ed\s+to\s+work\s+in\s+(?:the\s+)?{c}"),
    ('citizenship', r"\bmust\s+be\s+(?:a\s+)?{c}\s+citizen\b"),
    ('citizenship', r"{c}\s+citizen(?:s|ship)?\s+(?:is\s+)?(?:required|only)\b"),
    ('citizenship', r"\brequires?\s+{c}\s+citizenship\b"),
    ('citizenship', r"{c}\s+green\s+card\b"),
    ('either', r"\b(?:right|eligible)\s+to\s+work\s+in\s+(?:the\s+)?{c}"),
    ('residence', r"\bудал[её]нно\s+(?:только\s+)?(?:из|по|в)\s+{c}"),
    ('residence', r"\bтолько\s+(?:для\s+)?резидентов\s+{c}"),
    ('citizenship', r"\bтолько\s+(?:для\s+)?граждан\s+{c}"),
    ('residence', r"\b(?:находиться|проживать)\s+в\s+{c}"),
    ('either', _PAREN_REMOTE),
    ('citizenship', r"(?<!\bне )\b(?:требуется|обязател\w*|необходим\w*|нужно)\s+гражданство\s+{c}"),
    ('citizenship', r"\bгражданство\s+{c}\s+(?:обязательно|требуется|обязательное)\b"),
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
_REQUIRED_RESIDENCE = r'(?<!\bне )\b(?:только|исключительно|обязательно)\s+(?:для\s+)?(?:кандидатов\s+|специалистов\s+)?'


@lru_cache(maxsize=16)
def _compiled_patterns(items):
    result = []
    for alias, canonical in items:
        pattern = alias_pattern(alias).pattern
        if len(alias) == 2 and alias.isascii():
            pattern = f'(?-i:{pattern})'
        result.append((
            canonical, re.compile(pattern, re.I),
            tuple((kind, re.compile(template.format(c=pattern), re.I)) for kind, template in _TEMPLATES),
            re.compile(_REQUIRED_RESIDENCE + r'прожива\w*\s+в\s+' + pattern, re.I),
            re.compile(r'^\s*прожива\w*\s+в\s+' + pattern, re.I),
            re.compile(r'\bтолько\s+(?:для\s+)?граждан\s+' + pattern, re.I),
        ))
    return tuple(result)


def _negated_geo_spans(clause, patterns):
    aliases = [alias for _, alias, *_ in patterns]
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


def remote_geo_requirements(text, location=None, *, countries):
    if not text:
        return None
    text = re.sub(r'[^\S\n]+', ' ', text)
    found = {}

    def add(canonical, kind):
        found.setdefault(canonical, set()).add(kind)
    patterns = _compiled_patterns(tuple(countries.items()))
    # Keep the conjunction inside this region name from splitting the alias.
    protected = re.sub(r'\bMiddle East and North Africa\b',
                       lambda m: re.sub(r'\band\b', '\ue001', m.group(), flags=re.I), text, flags=re.I)
    clauses = [clause.replace('\ue001', 'and') for clause in split_clauses(protected)]
    previous_citizenship = False
    for index, clause in enumerate(clauses):
        sponsorship = _SPONSORSHIP.search(clause)
        negated_spans = _negated_geo_spans(clause, patterns)
        next_clause = clauses[index + 1] if index + 1 < len(clauses) else ''
        previous = clauses[index - 1] if index else ''
        previous_required = (
            previous and previous_citizenship
            and re.search(re.escape(previous) + ',' + re.escape(clause), text)
        )
        current_citizenship = False
        region_and_country = (
            re.search(r'\bremote\s+position\s+in\s+\S', clause, re.I)
            and next_clause
            and re.search(re.escape(clause) + ',' + re.escape(next_clause), text)
        )
        for canonical, alias, templates, residence, continued_residence, citizenship in patterns:
            alias_matches = [
                match for match in alias.finditer(clause)
                if _outside_negation(match, negated_spans)
            ]
            if sponsorship and alias_matches:
                add(canonical, 'either')
            for match in residence.finditer(clause):
                if _outside_negation(match, negated_spans):
                    add(canonical, 'residence')
            match = continued_residence.search(clause) if previous_required else None
            if match and _outside_negation(match, negated_spans):
                add(canonical, 'residence')
            if any(_outside_negation(match, negated_spans) for match in citizenship.finditer(clause)):
                current_citizenship = True
            parenthesized_remote = list(re.finditer(_PAREN_REMOTE.format(c=alias.pattern), clause, re.I))
            for kind, template in templates:
                for match in template.finditer(clause):
                    if template.pattern == _COUNTRY_ONLY.format(c=alias.pattern) and any(
                        outer.start() <= match.start() and match.end() <= outer.end()
                        for outer in parenthesized_remote
                    ):
                        continue
                    if _outside_negation(match, negated_spans):
                        add(canonical, kind)
            if region_and_country and re.fullmatch(
                r'\s*[^\w]*' + alias.pattern + r'[^\w]*\s*',
                next_clause,
                alias.flags,
            ):
                add(canonical, 'residence')
        if location and any(
            _outside_negation(match, negated_spans)
            for match in _THIS_COUNTRY.finditer(clause)
        ):
            for value, alias, *_ in patterns:
                if alias.search(location):
                    add(value, 'either')
        previous_citizenship = current_citizenship
    return found or None


def remote_geo_lock(text, location=None, *, countries):
    requirements = remote_geo_requirements(text, location, countries=countries)
    return set(requirements) if requirements else None


def allowed_countries(profile, cfg):
    return allowed_scoring_countries(effective_scoring(profile), _geo_preset(cfg))


def _expand_lock(lock, cfg):
    preset = _geo_preset(cfg)
    expanded = set(lock or ())
    for group, members in preset.country_groups.items():
        if country_key(group, preset) in expanded and isinstance(members, list):
            expanded.update(
                country_key(member, preset) for member in members if isinstance(member, str)
            )
    return expanded


def expand_countries(countries, cfg):
    """Expand configured country groups into their member countries."""
    return _expand_lock(countries, cfg)


@lru_cache(maxsize=32)
def _relocation_alias_codes(resolver_items):
    reverse = {}
    for name, target in resolver_items:
        reverse.setdefault(target, []).append(name)
    return {country: tuple(names) for country, names in reverse.items()}


@lru_cache(maxsize=512)
def _relocation_codes(entries, key):
    resolver_items, groups, aliases, known = key.data
    preset = Preset(name='geo', weights={}, bonuses={}, scales={},
                    country_groups={k: list(v) if is_list else v for k, is_list, v in groups},
                    country_aliases=dict(aliases), known_countries=known)
    resolver = dict(resolver_items)
    reverse = _relocation_alias_codes(resolver_items)
    result = set()
    unknown = set()
    for entry in entries:
        value = entry.strip()
        key = resolver.get(value.casefold(), country_key(value, preset))
        expanded = {key}
        for group, members in preset.country_groups.items():
            if country_key(group, preset) in expanded and isinstance(members, list):
                expanded.update(country_key(member, preset) for member in members if isinstance(member, str))
        if len(expanded) > 1:
            expanded.discard(key)
        for country in expanded:
            codes = set()
            names = [country, *reverse.get(country, ())]
            for name in names:
                codes.update(code for code in COUNTRY_ALIASES if code.casefold() == name.casefold())
                codes.update(vacancy_countries(name))
            if not codes:
                unknown.add(country)
            result.update(codes)
    return frozenset(result), frozenset(unknown)


_relocation_config_cache = OrderedDict()


class _RelocationConfigKey:
    def __init__(self, data):
        self.data = data


def _relocation_config_key(cfg):
    section = getattr(cfg, 'scoring_v2', None)
    sources = (getattr(section, 'country_groups', None),
               getattr(section, 'country_aliases', None),
               getattr(section, 'known_countries', None))
    config_id = id(cfg)
    cached = _relocation_config_cache.get(config_id)
    if cached is not None and cached[0] is cfg and all(a is b for a, b in zip(cached[1], sources, strict=True)):
        _relocation_config_cache.move_to_end(config_id)
        return cached[2]
    preset = _geo_preset(cfg)
    key = _RelocationConfigKey((
        tuple(_casefold_resolver(cfg).items()),
        tuple((k, isinstance(v, list), _freeze(v)) for k, v in preset.country_groups.items()),
        _freeze(preset.country_aliases), _freeze(preset.known_countries),
    ))
    _relocation_config_cache[config_id] = (cfg, sources, key)
    _relocation_config_cache.move_to_end(config_id)
    if len(_relocation_config_cache) > 32:
        _relocation_config_cache.popitem(last=False)
    return key


def relocation_ready_codes(profile, cfg) -> frozenset[str]:
    if cfg is None:
        raise ValueError('relocation_ready_codes requires an app config')
    result, unknown = _relocation_codes(
        tuple(effective_scoring(profile).relocation_ready),
        _relocation_config_key(cfg),
    )
    for country in unknown:
        if country not in _warned_relocation:
            logger.warning('Unknown relocation country %r', country)
            _warned_relocation.add(country)
    return result


_citizenship_alias_source = None
_citizenship_alias_value = {}


def _citizenship_aliases(cfg):
    """Casefolded `onboard_form.country_aliases`, rebuilt only when the config's alias table changes."""
    global _citizenship_alias_source, _citizenship_alias_value
    form = getattr(cfg, 'onboard_form', None)
    aliases = getattr(form, 'country_aliases', None)
    if aliases is not _citizenship_alias_source:
        _citizenship_alias_value = {
            key.casefold(): value.casefold() for key, value in aliases.items()
            if isinstance(key, str) and isinstance(value, str)} if isinstance(aliases, dict) else {}
        _citizenship_alias_source = aliases
    return _citizenship_alias_value


def candidate_citizenship(profile, cfg):
    entries = getattr(profile, 'citizenship', None) or []
    if not isinstance(entries, list):
        return None
    resolver = _casefold_resolver(cfg)
    aliases = _citizenship_aliases(cfg)
    resolved = set()
    unknown = False
    for entry in entries:
        if not isinstance(entry, str) or not entry.strip():
            continue
        value = entry.strip()
        key = value.casefold()
        key = _CITIZENSHIP_ALIASES.get(key, key)
        key = aliases.get(key, key)
        if key in resolver:
            resolved.add(resolver[key])
        else:
            unknown = True
            if value not in _warned_citizenship:
                logger.warning('Unknown citizenship: %s', value)
                _warned_citizenship.add(value)
    if unknown:
        return None
    return _expand_lock(resolved, cfg) or None


def _locked_out(requirements, expanded, profile, cfg):
    if not requirements:
        return None
    lock = set(requirements)
    allowed = allowed_countries(profile, cfg)
    citizenship = candidate_citizenship(profile, cfg)
    for country, kinds in requirements.items():
        countries = expanded[country]
        residence = bool(countries & allowed) if allowed else None
        citizen = bool(countries & citizenship) if citizenship is not None else None
        checks = {
            'residence': residence,
            'citizenship': citizen if citizen is not None else residence,
            'either': (residence or citizen) if residence is not None and citizen is not None
                      else residence if citizen is None else True if citizen else None,
        }
        if all(checks[kind] is not False for kind in kinds):
            return None
    return lock


def geo_locked_out(text, profile, cfg, location=None):
    requirements = remote_geo_requirements(text, location, countries=country_resolver(cfg))
    expanded = {country: _expand_lock({country}, cfg) for country in requirements or {}}
    return _locked_out(requirements, expanded, profile, cfg)


def geo_confirmed_eligible(text, profile, cfg):
    """Return true only when a recognized restriction has a positive match."""
    requirements = remote_geo_requirements(text, countries=country_resolver(cfg))
    if not requirements:
        return False
    location = effective_scoring(profile).location_country
    resolver = _casefold_resolver(cfg)
    resolved_location = resolver.get(location.casefold()) if location else None
    residence = _expand_lock({resolved_location}, cfg) if resolved_location else set()
    citizenship = candidate_citizenship(profile, cfg)
    for country, kinds in requirements.items():
        countries = _expand_lock({country}, cfg)
        checks = {
            'residence': bool(residence and countries & residence),
            'citizenship': bool(citizenship and countries & citizenship),
            'either': bool((residence and countries & residence)
                           or (citizenship and countries & citizenship)),
        }
        if all(checks[kind] for kind in kinds):
            return True
    return False


def geo_eligible_profiles(profiles, text, cfg, location=None):
    if not profiles:
        return {}, None
    eligible = {}
    removed = None
    requirements = remote_geo_requirements(text, location, countries=country_resolver(cfg))
    expanded = {country: _expand_lock({country}, cfg) for country in requirements or {}}
    for key, profile in profiles.items():
        lock = _locked_out(requirements, expanded, profile, cfg)
        if lock:
            removed = lock
        else:
            eligible[key] = profile
    return eligible, removed
