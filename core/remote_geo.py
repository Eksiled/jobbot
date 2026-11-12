"""Conservative detection of explicit geographic restrictions on remote work."""

import re

from core.relocation import COUNTRY_ALIASES, _alias_pattern
from core.scoring_v2 import (
    Preset,
    _country_key,
    allowed_scoring_countries,
    effective_scoring,
)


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


def country_resolver(cfg):
    preset = _geo_preset(cfg)
    names = (*preset.known_countries, *preset.country_groups, *preset.country_aliases)
    aliases = {name: _country_key(name, preset) for name in names if isinstance(name, str)}
    normalized = {name.casefold(): value for name, value in aliases.items()}
    for code, variants in COUNTRY_ALIASES.items():
        target = next(
            (normalized[a.casefold()] for a in variants if a.casefold() in normalized), None,
        )
        if target:
            for alias in (code, *variants):
                aliases.setdefault(alias, target)
    return aliases


def remote_geo_lock(text, location=None, *, countries):
    if not text:
        return None
    found = set()
    templates = (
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
        r"{c}\s+citizen(?:ship)?\b",
        r"{c}\s+green\s+card\b",
        r"\b(?:right|eligible)\s+to\s+work\s+in\s+(?:the\s+)?{c}",
        r"\bудал[её]нно\s+(?:только\s+)?(?:из|по|в)\s+{c}",
        r"\bтолько\s+(?:для\s+)?(?:резидентов|граждан)\s+{c}",
        r"\bгражданство\s+{c}\s+обязательно\b",
        r"\b(?:находиться|проживать)\s+в\s+{c}",
    )

    def alias_pattern(alias):
        pattern = _alias_pattern(alias).pattern
        if len(alias) == 2 and alias.isascii():
            pattern = f'(?-i:{pattern})'
        return pattern

    for alias, canonical in countries.items():
        pattern = alias_pattern(alias)
        if not re.search(pattern, text, re.I):
            continue
        for template in templates:
            if re.search(template.format(c=pattern), text, re.I):
                found.add(canonical)
                break
    if re.search(r"\bno\s+visa\s+sponsorship\b", text, re.I):
        def protect_abbreviation(match):
            abbreviation = match.group()
            sentence_end = re.match(r"\s+[A-Z]", text[match.end():])
            if sentence_end:
                return abbreviation[:-1].replace('.', '\ue000') + '.'
            return abbreviation.replace('.', '\ue000')

        protected = re.sub(r"\b(?:U\.S\.|U\.K\.)", protect_abbreviation, text, flags=re.I)
        for clause in re.split(r"[;,.\n!?]", protected):
            clause = clause.replace('\ue000', '.')
            if re.search(r"\bno\s+visa\s+sponsorship\b", clause, re.I):
                found.update(
                    value for alias, value in countries.items()
                    if re.search(alias_pattern(alias), clause, re.I)
                )
    if location and re.search(
        r"\bauthori[sz]ed\s+to\s+work\s+in\s+this\s+country\b", text, re.I
    ):
        found.update(
            value for alias, value in countries.items()
            if re.search(alias_pattern(alias), location, re.I)
        )
    return found or None


def allowed_countries(profile, base, cfg):
    return allowed_scoring_countries(effective_scoring(profile, base=base), _geo_preset(cfg))


def geo_locked_out(text, profile, base, cfg, location=None):
    lock = remote_geo_lock(text, location, countries=country_resolver(cfg))
    if not lock:
        return None
    allowed = allowed_countries(profile, base, cfg)
    if not allowed:
        return None
    preset = _geo_preset(cfg)
    expanded = set(lock)
    for group, members in preset.country_groups.items():
        if _country_key(group, preset) in lock and isinstance(members, list):
            expanded.update(_country_key(member, preset) for member in members if isinstance(member, str))
    return None if expanded & allowed else lock


def geo_eligible_profiles(profiles, text, cfg, location=None):
    if not profiles:
        return {}, None
    base = next(iter(profiles.values()))
    eligible = {}
    removed = None
    for key, profile in profiles.items():
        lock = geo_locked_out(text, profile, base, cfg, location)
        if lock:
            removed = lock
        else:
            eligible[key] = profile
    return eligible, removed
