"""Structural keys for HH regional copies."""
import re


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
        remote = r"(?:удалённо|удаленно|удалёнка|удаленка|remote)"
        title = re.sub(rf"\([\s,/\-—]*{remote}[\s,/\-—]*\)", " ", title)
        title = re.sub(rf"^{remote}\s*[,/\-—]\s*(?=\w)", "", title)
        title = re.sub(rf"(?<!\w){remote}\s*$", " ", title)
        title = re.sub(r"\b(?:it|ит|айти)-(?=\w)", "", title)
        title = re.sub(r"\b(?:it|ит|айти)\b(?=\s+\w)", " ", title)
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


def renormalize_canonical_key(stored_key: str) -> str:
    company, separator, title = stored_key.rpartition("|")
    return f"{company}|{_normalize_title(title)}" if separator else stored_key
