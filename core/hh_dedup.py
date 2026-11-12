"""Structural keys for HH regional copies."""
import re

_HR_ROLE = re.compile(
    r"\b(?:рекрутер\w*|recruit\w*|hr(?:bp|d|m|g)?\b|talent\b|sourc\w*|"
    r"подбор\w*|персонал(?:а|у|ом|е)?\b|кадр(?:ов|овый|овая|овик)\w*|people\b)"
)
_IT_TRAILING_PHRASE = re.compile(r"\b(?:в\s+(?:it|ит)|in\s+it)\b[^\w(]*$")
_IT_PAREN = re.compile(r"\(\s*(?:it|ит|айти)\s*\)")
_IT_PREFIX = re.compile(r"\b(?:it|ит|айти)-(?=\w)")
_IT_WORD = re.compile(r"\b(?:it|ит|айти)\b")
_REMOTE = r"(?:удалённо|удаленно|удалёнка|удаленка|remote)"
_REMOTE_PAREN = re.compile(rf"\([\s,/\-—–]*{_REMOTE}[\s,/\-—–]*\)")
_REMOTE_LEADING = re.compile(rf"^{_REMOTE}\s*[,/\-—–]\s*(?=\w)")
_REMOTE_TRAILING = re.compile(rf"(?<!\w){_REMOTE}\s*$")


def _normalize_title(title: str) -> str:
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
        if _HR_ROLE.search(title):
            title = _IT_TRAILING_PHRASE.sub(" ", title)
            title = _IT_PAREN.sub(" ", title)
            title = _IT_PREFIX.sub("", title)
            title = _IT_WORD.sub(" ", title)
        title = re.sub(r"[^\w()]|_", " ", title)
        title = re.sub(r"\(\s*\)", " ", title)
        title = re.sub(r"\s*\(\s*", " (", title)
        title = re.sub(r"\s*\)\s*", ") ", title)
        title = " ".join(title.split())
        if title == previous:
            return title or original


def hh_canonical_key(company: str, title: str) -> str:
    company = " ".join(company.lower().split())
    title = _normalize_title(title)
    company = re.sub(r"^(?:ооо|оао|зао|пао|ао|ип|нко|ано)\b\s*", "", company)
    return f"{company}|{title}"
