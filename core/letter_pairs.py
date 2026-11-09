"""Comparison of generated and submitted letters."""


def normalize_letter(text: str) -> str:
    return " ".join(text.casefold().split())


def was_edited(draft: str | None, final: str | None) -> bool | None:
    draft_norm = normalize_letter(draft or "")
    final_norm = normalize_letter(final or "")
    if not draft_norm or not final_norm:
        return None
    return draft_norm != final_norm
