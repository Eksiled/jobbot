from part_tg_monitor.filtering import (
    _telegram_contacts_only_in_tail,
    classify_apply,
    extract_contact,
)

LEVER = "https://jobs.lever.co/matchgroup/f9cd42d8-0000-0000-0000-000000000000"
BODY = "Director, Talent Acquisition\nRemote role\nJoin our recruiting team"
TAIL = "Больше вакансий для ТОПов: @forchiefs"


def test_promo_tail_prefers_direct_link():
    text = f"{BODY}\nApply: {LEVER}\n{TAIL}"
    assert classify_apply(text, extract_contact(text)) == ("site", LEVER)


def test_body_contact_keeps_telegram_priority():
    text = f"{BODY}\nпишите @hr_anna\nApply: {LEVER}\n{TAIL}"
    contact = extract_contact(text)
    assert classify_apply(text, contact) == ("telegram", contact)


def test_tail_contact_without_link_keeps_telegram():
    text = f"{BODY}\n{TAIL}"
    contact = extract_contact(text)
    assert classify_apply(text, contact) == ("telegram", contact)


def test_hidden_urls_do_not_shift_visible_tail():
    text = f"{BODY}\n{TAIL}"
    apply_text = f"{text}\n{LEVER}\nhttps://example.com/other"
    assert classify_apply(apply_text, extract_contact(text), body_text=text) == ("site", LEVER)


def test_distinct_usernames_are_not_substring_matches():
    text = f"{BODY}\n@forchiefs_jobs\nApply: {LEVER}\n{TAIL}"
    contact = extract_contact(text)
    assert classify_apply(text, contact) == ("telegram", contact)
    assert not _telegram_contacts_only_in_tail(text)


def test_email_does_not_override_tail_contact():
    text = f"{BODY}\nEmail: jobs@example.com\n{TAIL}"
    contact = extract_contact(text)
    assert classify_apply(text, contact) == ("telegram", contact)


def test_tail_helper_finds_contact():
    assert _telegram_contacts_only_in_tail(f"{BODY}\n{TAIL}")


def test_short_post_has_no_tail():
    text = f"Apply: {LEVER}\n{TAIL}"
    contact = extract_contact(text)
    assert classify_apply(text, contact) == ("telegram", contact)


def test_tme_contact_in_body_keeps_telegram_priority():
    text = f"{BODY}\nContact: https://t.me/hr_anna\nApply: {LEVER}\n{TAIL}"
    contact = extract_contact(text)
    assert classify_apply(text, contact) == ("telegram", contact)


def test_tme_body_contact_not_hidden_by_truncated_tail_mentions():
    text = f"{BODY}\nContact: t.me/recruiter\nApply: {LEVER}\n@alice @bobby @carol"
    contact = extract_contact(text)
    assert classify_apply(text, contact) == ("telegram", contact)


def test_invite_links_are_not_contacts():
    text = f"{BODY}\nt.me/+invite t.me/joinchat/example\nApply: {LEVER}\n{TAIL}"
    assert _telegram_contacts_only_in_tail(text)


def test_tme_contact_in_tail_prefers_link():
    text = f"{BODY}\nApply: {LEVER}\nMore: https://t.me/forchiefs"
    assert classify_apply(text, extract_contact(text)) == ("site", LEVER)


def test_tail_link_priority_before_email():
    text = f"{BODY}\nEmail: jobs@example.com\nApply: {LEVER}\n{TAIL}"
    assert classify_apply(text, extract_contact(text)) == ("site", LEVER)
