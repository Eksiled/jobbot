"""Structural keys for HH regional copies."""
import re


def hh_canonical_key(company: str, title: str) -> str:
    company = " ".join(company.lower().split())
    title = " ".join(title.lower().split())
    company = re.sub(r"^(?:ооо|оао|зао|пао|ао|ип|нко|ано)\b\s*", "", company)
    return f"{company}|{title}"
