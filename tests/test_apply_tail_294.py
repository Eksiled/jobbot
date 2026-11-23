import json
from pathlib import Path

import pytest

from part_tg_monitor.filtering import classify_apply, extract_contact

FIXTURE = Path(__file__).parent / "fixtures" / "tg_apply_tail_294.json"
CASES = json.loads(FIXTURE.read_text(encoding="utf-8"))
SITE = "https://example.com/jobs"
CONTACT = "@hr_anna_k"


@pytest.mark.parametrize("case", CASES, ids=[case["case"] for case in CASES])
def test_recorded_apply_tail_cases(case):
    text = case["text"]
    assert classify_apply(
        text + "\n" + case["hidden_url"], case["contact"], body_text=text,
    ) == tuple(case["expected"])


def test_cta_above_wordless_emoji():
    text = f"Vacancy\n{SITE}\nПишите\n👇\n{CONTACT}"
    assert classify_apply(text, CONTACT) == ("telegram", CONTACT)


def test_cta_lookback_limit():
    text = f"Vacancy\n{SITE}\nПишите:\n👇\n📩\n{CONTACT}"
    assert classify_apply(text, CONTACT) == ("telegram", CONTACT)
    text = f"Vacancy\n{SITE}\nПишите:\n👇\n👇\n👇\n{CONTACT}"
    assert classify_apply(text, CONTACT) == ("site", SITE)


@pytest.mark.parametrize("symbol", ["📩", "✉", "✉️"])
def test_cta_symbols(symbol):
    text = f"Vacancy\n{SITE}\n{symbol} {CONTACT}"
    assert classify_apply(text, CONTACT) == ("telegram", CONTACT)


def test_username_does_not_match_chat_word():
    contact = "@jobs_chat_hub"
    text = f"Vacancy\n{SITE}\nБольше вакансий: {contact}"
    assert classify_apply(text, contact) == ("site", SITE)


@pytest.mark.parametrize("footer,contact", [
    ("Join our chat: @jobs_hub_chat", "@jobs_hub_chat"),
    ("Reach out to @someone_ads for advertising", "@someone_ads"),
])
def test_promo_footers(footer, contact):
    text = f"Vacancy\n{SITE}\n{footer}"
    assert classify_apply(text, contact) == ("site", SITE)


@pytest.mark.parametrize("url", [
    "https://example.com/contact", "t.me/jobs_channel?contact=1",
    "telegram.me/jobs_channel?contact=1",
])
def test_cta_words_in_urls_are_ignored(url):
    text = f"Vacancy\n{SITE}\n{url} @jobs_channel"
    assert classify_apply(text, "@jobs_channel") == ("site", SITE)


@pytest.mark.parametrize("prefix", ["https://t.me", "t.me", "https://telegram.me", "telegram.me"])
def test_tail_email_with_post_link_is_promo(prefix):
    text = f"Vacancy\n{SITE}\nemail: hr@example.com\nИсточник: {prefix}/some_channel/123"
    assert classify_apply(text, "@some_channel/123") == ("email", "hr@example.com")


@pytest.mark.parametrize("line", ["Подписывайтесь на канал", "انضم لقناتنا"])
def test_lookback_stops_at_word_line(line):
    text = f"Vacancy\n{SITE}\nПишите\n{line}\n👇\n{CONTACT}"
    assert classify_apply(text, CONTACT) == ("site", SITE)


def test_lookback_stops_at_form_url():
    url = "https://forms.gle/GVH4DYm4HPwHa94JA"
    contact = "@doma_company"
    text = f"Vacancy details\n📩 Контакты:\n➡️ {url}\n➡️ {contact}"
    assert classify_apply(text, contact) == ("site", url)


def test_contact_link_allows_lookback_through_wordless_line():
    text = f"Vacancy details\n{SITE}\nПишите:\n👇\nhttps://t.me/hr_anna_k"
    contact = extract_contact(text)
    assert contact == "@hr_anna_k"
    assert classify_apply(text, contact) == ("telegram", contact)


def test_email_next_to_tail_contact():
    text = f"Vacancy\n{SITE}\n{CONTACT}\nhr@example.com"
    assert classify_apply(text, CONTACT) == ("telegram", CONTACT)


@pytest.mark.parametrize("footer,contact", [
    ("Реклама: ads@jobs.ru\n@jobs_admin", "@jobs_admin"),
    ("По вопросам рекламы и сотрудничества: @jobs_admin, ads@jobs.ru", "@jobs_admin"),
    ("Advertising: ads@jobhub.io\nAdmin: @jobhub_admin", "@jobhub_admin"),
    ("Admin: @jobs_admin\nhr@example.com", "@jobs_admin"),
])
def test_promo_admin_lines_do_not_make_contact_personal(footer, contact):
    text = f"Vacancy\n{SITE}\n{footer}"
    expected = ("email", "hr@example.com") if "hr@example.com" in footer else ("site", SITE)
    assert classify_apply(text, contact) == expected


def test_administrator_is_not_admin_word():
    text = f"Vacancy\n{SITE}\nSenior administrator {CONTACT}\nhr@example.com"
    assert classify_apply(text, CONTACT) == ("telegram", CONTACT)


def test_promo_email_also_on_personal_line_is_available():
    text = f"Vacancy\nhr@example.com\n{SITE}\nРеклама: hr@example.com\n@jobs_admin"
    assert classify_apply(text, "@jobs_admin") == ("email", "hr@example.com")


def test_admin_email_in_body_is_available_with_promo_tail():
    text = f"Vacancy\nРезюме: admin@company.ru\n{SITE}\nБольше вакансий: @jobs_hub"
    assert classify_apply(text, "@jobs_hub") == ("email", "admin@company.ru")


def test_ads_email_next_to_tail_contact_is_not_promo():
    text = f"Vacancy\n{SITE}\n@hr_anna_k\nads@company.com"
    assert classify_apply(text, "@hr_anna_k") == ("telegram", "@hr_anna_k")


def test_email_with_post_and_personal_contact():
    text = f"Vacancy\n{SITE}\nemail: hr@example.com\nИсточник: t.me/some_channel/123 {CONTACT}"
    assert classify_apply(text, CONTACT) == ("telegram", CONTACT)


@pytest.mark.parametrize("cta", ["Interested?", "Message"])
def test_english_cta(cta):
    text = f"Vacancy\n{SITE}\n{cta} {CONTACT}"
    assert classify_apply(text, CONTACT) == ("telegram", CONTACT)


def test_promo_site_loses_to_body_email():
    text = f"Vacancy\nhr@example.com\n{SITE}\nБольше вакансий: {CONTACT}"
    assert classify_apply(text, CONTACT) == ("email", "hr@example.com")


def test_promo_hh_beats_body_email():
    hh = "https://hh.ru/vacancy/12345"
    text = f"Vacancy\nhr@example.com\n{hh}\nБольше вакансий: {CONTACT}"
    assert classify_apply(text, CONTACT) == ("hh", hh)
