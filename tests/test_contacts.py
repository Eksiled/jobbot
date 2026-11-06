"""Contact patterns are a single source of truth shared by the sanitizer and the guard."""
from core import contacts, letter_guard
from core import text_gen


def test_guard_imports_shared_patterns():
    # letter_guard must use the shared objects, not its own copies.
    assert letter_guard.EMAIL_RE is contacts.EMAIL_RE
    assert letter_guard.TG_RE is contacts.TG_RE


def test_text_gen_uses_shared_contact_re():
    assert text_gen.CONTACT_RE is contacts.CONTACT_RE


def test_tg_handle_is_ascii_only():
    # Cyrillic is never a valid Telegram username -> not matched by either layer.
    assert contacts.TG_RE.search("@хэндл") is None
    assert contacts.CONTACT_RE.search("@хэндл") is None


def test_tg_handle_min_length_three():
    assert contacts.TG_RE.search("@ab") is None
    assert contacts.TG_RE.search("@abc") is not None


def test_email_still_matches():
    assert contacts.EMAIL_RE.search("hi hr@corp.com now") is not None
