import pytest

from part_tg_monitor.filtering import classify_apply, extract_contact, first_telegram_contact


@pytest.mark.parametrize("url", [
    "https://t.me/hr_lisa", "http://t.me/hr_lisa", "t.me/hr_lisa",
    "telegram.me/hr_lisa", "tg://resolve?domain=hr_lisa",
    "https://t.me/hr_lisa/123",
])
def test_hidden_telegram_contact(url):
    assert first_telegram_contact([url]) == "@hr_lisa"


@pytest.mark.parametrize("url", [
    "https://t.me/+AbCdEfGh", "https://t.me/joinchat/XXXX",
    "https://t.me/s/somechannel", "https://t.me/share", "https://t.me/addstickers",
    "https://t.me/addemoji", "https://t.me/proxy", "https://t.me/socks",
    "https://t.me/iv", "https://t.me/bg", "https://t.me/c/123",
    "https://t.me/hr", "https://t.me/hr_lisa-invalid", "https://evil.t.me/hr_lisa",
    "tg://user?id=123", "https://company.com/jobs", "https://[invalid/hr_lisa",
])
def test_hidden_non_contacts_are_ignored(url):
    assert first_telegram_contact([url]) is None


def test_first_valid_contact_and_source_exclusion():
    assert first_telegram_contact([
        "https://company.com/x", "https://t.me/second_hr", "t.me/third_hr",
    ]) == "@second_hr"
    assert first_telegram_contact([
        "https://t.me/iGamingoffice", "https://t.me/hr_lisa",
    ], exclude="igamingoffice") == "@hr_lisa"


def test_extract_contact_is_plain_text_only():
    assert extract_contact("напишите @openhr") == "@openhr"
    assert extract_contact("Контакт для связи") is None


def test_recognized_linkedin_apply_takes_precedence_over_fallback():
    assert classify_apply("text\nhttps://www.linkedin.com/jobs/view/123", None)[0] == "linkedin"


@pytest.mark.parametrize("text,expected", [
    ("Call 89587705200, +79154300769", ("phone", "89587705200, +79154300769")),
    ("Call +79154300769 or @recruiter", ("telegram", "@recruiter, +79154300769")),
    ("Call 89587705200 https://hh.ru/vacancy/123", ("hh", "https://hh.ru/vacancy/123")),
    ("Call 89587705200 or hr@example.com", ("email", "hr@example.com")),
    ("Call 89587705200 https://example.com/jobs", ("site", "https://example.com/jobs")),
])
def test_phone_apply_priority(text, expected):
    assert classify_apply(text, extract_contact(text)) == expected


def test_contact_username_requires_valid_boundaries():
    assert classify_apply("", "89587705200, email@example.com") == ("phone", "89587705200, email@example.com")
