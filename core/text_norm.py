"""Deterministic typography normalization for outgoing drafts."""

_TYPOGRAPHY = str.maketrans({
    'ё': 'е', 'Ё': 'Е', '—': '-', '–': '-', '«': '"', '»': '"',
    '→': '/', '⟶': '/', '⇒': '/', '➝': '/', '➔': '/', ';': ',',
})


def normalize_typography(text: str) -> str:
    return text.translate(_TYPOGRAPHY)
