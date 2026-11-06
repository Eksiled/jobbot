r"""Single source of truth for contact patterns (email / Telegram @handle / t.me link).

Both the outgoing-letter sanitizer (``core.text_gen.strip_foreign_contacts``) and the
pre-send warning layer (``core.letter_guard.LetterGuard.check``) must agree on what a
"contact" is, or they drift (code-review finding F3): e.g. a handle one strips but the
other never warns about. These patterns are the one definition both import.

Decisions (06.11, deliberate):
- Telegram handles are ASCII only (``[A-Za-z0-9_]``). Real Telegram
  usernames cannot contain Cyrillic, so the guard no longer false-positive-warns on a
  Cyrillic "@хэндл" (the stripper never removed it either — now consistent).
- Minimum handle length is 3: a lenient floor (real usernames are >=5), matching the
  guard's prior threshold. The stripper rises from >=1 to >=3 so both layers share it
  and there is no 2-character drift between them.
- Handle body charset and minimum length are shared; lookaround boundary classes stay
  per-site (text_gen uses ``\w@``, letter_guard keeps its Cyrillic-inclusive class)
  and are intentionally not unified.

``URL_RE`` (bare domains), ``PHONE_RE`` and ``NUM_RE`` stay in ``core.letter_guard``: they
are warning-layer concerns, not contact-overlap, so they are not duplicated anywhere.
"""
from __future__ import annotations

import re

# --- shared source fragments (NOT compiled): the single definition both layers build on ---
_EMAIL = r"[a-z0-9._%+\-]+@[a-z0-9.\-]+\.[a-z]{2,}"
_HANDLE_BODY = r"[a-zA-Z0-9_]{3,}"  # ASCII both cases, >=3; explicit so TG_RE needs no IGNORECASE.
_HANDLE_BOUNDARY = r"[a-zA-Zа-яёА-ЯЁ0-9_]"  # boundary context: kept Cyrillic-inclusive to preserve the guard's original behaviour (a Cyrillic letter before an @handle must still suppress the match); only the handle body is ASCII.

# --- compiled patterns, one per use site, all built from the fragments above ---

# Email, standalone (letter_guard): word-bounded.
EMAIL_RE = re.compile(rf"(?i)\b{_EMAIL}\b")

# Telegram @handle, standalone (letter_guard): not adjacent to another handle char.
# no IGNORECASE: body is explicit both-case, which also avoids re.IGNORECASE folding [a-z] onto a few Unicode chars (İ ı ſ K)
TG_RE = re.compile(rf"(?<!{_HANDLE_BOUNDARY})@{_HANDLE_BODY}(?!{_HANDLE_BOUNDARY})")

# Combined email | t.me-link | @handle for substitution (text_gen.strip_foreign_contacts):
# named groups, email first so an address is not partly eaten by the handle/link branch.
CONTACT_RE = re.compile(
    rf"(?P<email>{_EMAIL})"
    rf"|(?P<link>(?<![\w@.])(?:https?://)?(?:www\.)?t\.me/(?P<link_user>[a-z0-9_]+)(?:/[a-z0-9_~%+./-]*[a-z0-9_~%+/])?)"
    rf"|(?P<handle>(?<![\w@])@(?P<handle_user>{_HANDLE_BODY}))",
    re.IGNORECASE,
)
