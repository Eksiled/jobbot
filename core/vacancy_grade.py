"""Classify the role from its title or the opening lines of a post."""
import re

GRADE_LEAD = "lead"
GRADE_IC = "ic"

_LEAD = re.compile(
    r"\b(?:lead\b(?!\s*-?\s*gen(?:eration)?\b)|team\s*-?\s*lead\b(?!\s*-?\s*gen(?:eration)?\b)"
    r"|head\b(?!\s*-?\s*hunt)|director\b|chief\b|vp\b|vice\s+president\b|chro\b|hrd\b"
    r"|руководител(?:ь|я|ю|ем|е|и|ей|ям|ями|ях)\b"
    r"|директор(?:а|у|ом|е|ы|ов|ам|ами|ах)?\b"
    r"|начальник(?:а|у|ом|е|и|ов|ам|ами|ах)?\b"
    r"|тимлид(?:а|у|ом|е|ы|ов)?\b|лид\b(?!\s*-?\s*ген))",
    re.IGNORECASE,
)


def grade_source(title: str | None, vacancy_text: str | None) -> str:
    if (title or '').strip():
        return title.strip()
    return "\n".join([line for line in (vacancy_text or '').splitlines() if line.strip()][:3])


def vacancy_grade(source: str) -> str:
    return GRADE_LEAD if _LEAD.search(source.replace("ё", "е").replace("Ё", "Е")) else GRADE_IC
