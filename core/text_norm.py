"""Deterministic typography normalization for outgoing drafts."""

import re


def split_clauses(text: str) -> list[str]:
    """Split requirements while preserving dotted country abbreviations."""
    # A sentence ending in an abbreviation may rarely remain joined to the next one.
    protected = re.sub(
        r'\b(?:U\.S\.A\.|U\.S\.|U\.K\.)',
        lambda match: match.group().replace('.', '\ue000'),
        text or '',
        flags=re.I,
    )
    clauses = re.split(r'[.;!?,\n]|\b(?:and|but|и|но|а)\b', protected, flags=re.I)
    return [clause.replace('\ue000', '.') for clause in clauses]


_TYPOGRAPHY = str.maketrans({
    'ё': 'е', 'Ё': 'Е', '—': '-', '–': '-', '«': '"', '»': '"',
    '→': '/', '⟶': '/', '⇒': '/', '➝': '/', '➔': '/', ';': ',',
})


def normalize_typography(text: str) -> str:
    return text.translate(_TYPOGRAPHY)
