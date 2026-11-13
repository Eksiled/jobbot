"""Structural keys for HH regional copies."""
import re
from collections.abc import Iterable, Mapping
from functools import lru_cache

_IT_TRAILING_PHRASE = re.compile(r"\b(?:в\s+(?:it|ит)|in\s+it)\b[^\w(]*$")
_IT_PAREN = re.compile(r"\(\s*(?:it|ит|айти)\s*\)")
_IT_PREFIX = re.compile(r"\b(?:it|ит|айти)-(?=\w)")
_IT_WORD = re.compile(r"\b(?:it|ит|айти)\b")
_REMOTE = r"(?:удалённо|удаленно|удалёнка|удаленка|remote)"
_REMOTE_PAREN = re.compile(rf"\([\s,/\-—–]*{_REMOTE}[\s,/\-—–]*\)")
_REMOTE_LEADING = re.compile(rf"^{_REMOTE}\s*[,/\-—–]\s*(?=\w)")
_REMOTE_TRAILING = re.compile(rf"(?<!\w){_REMOTE}\s*$")


def _strip_it(title: str) -> str:
    title = _IT_TRAILING_PHRASE.sub(" ", title)
    title = _IT_PAREN.sub(" ", title)
    title = _IT_PREFIX.sub("", title)
    return _IT_WORD.sub(" ", title)


@lru_cache(maxsize=64)
def _role_patterns(roles: tuple[str, ...]) -> tuple[re.Pattern[str], ...]:
    """Profile roles as whole-word, case-insensitive patterns (IT qualifiers removed
    from the role too, so a role "IT Recruiter" still matches "Recruiter (IT)")."""
    patterns = []
    for role in roles:
        words = re.findall(r"[^\W_]+", _strip_it(" ".join(str(role).lower().split())))
        if words:
            patterns.append(re.compile(r"(?<![^\W_])" + r"[\W_]+".join(map(re.escape, words))
                                       + r"(?![^\W_])"))
    return tuple(patterns)


def _has_role(title: str, patterns) -> bool:
    return any(pattern.search(title) for pattern in patterns)


def _normalize_title(title: str, roles: Iterable[str] = ()) -> str:
    patterns = _role_patterns(tuple(r for r in roles if isinstance(r, str) and r.strip()))
    original = " ".join(title.lower().split())
    title = original
    # Repeat because removing a qualifier can expose another removable token.
    while True:
        previous = title
        title = re.sub(
            r"\b(?:полного\s+цикла|full(?:-cycle|\s+cycle|cycle))\b",
            " ", title,
        )
        title = _REMOTE_PAREN.sub(" ", title)
        title = _REMOTE_LEADING.sub("", title)
        title = _REMOTE_TRAILING.sub(" ", title)
        # IT/ИТ/айти qualifiers collapse only for the candidate's own roles
        # (profile target_roles / adjacent_roles), checked after the qualifier is removed.
        if patterns:
            stripped = _strip_it(title)
            if _has_role(stripped, patterns):
                title = stripped
        title = re.sub(r"[^\w()]|_", " ", title)
        title = re.sub(r"\(\s*\)", " ", title)
        title = re.sub(r"\s*\(\s*", " (", title)
        title = re.sub(r"\s*\)\s*", ") ", title)
        title = " ".join(title.split())
        if title == previous:
            return title or original


def dedup_roles(profiles: Mapping) -> tuple[str, ...]:
    """Roles of all profiles for hh_canonical_key: target_roles + adjacent_roles
    (effective scoring), deduped case-insensitively, order of first appearance."""
    from core.scoring_v2 import effective_scoring

    out: list[str] = []
    seen: set[str] = set()
    for profile in (profiles or {}).values():
        if profile is None:
            continue
        names = list(getattr(profile, "target_roles", None) or [])
        names += [name for name, _pct in effective_scoring(profile).adjacent_roles]
        for name in names:
            if isinstance(name, str) and name.strip() and name.strip().lower() not in seen:
                seen.add(name.strip().lower())
                out.append(name.strip())
    return tuple(out)


def hh_canonical_key(company: str, title: str, roles: Iterable[str] = ()) -> str:
    company = " ".join(company.lower().split())
    title = _normalize_title(title, roles)
    company = re.sub(r"^(?:ооо|оао|зао|пао|ао|ип|нко|ано)\b\s*", "", company)
    return f"{company}|{title}"
