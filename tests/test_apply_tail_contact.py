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


def test_tail_email_priority_before_site():
    text = f"{BODY}\nEmail: jobs@example.com\nApply: {LEVER}\n{TAIL}"
    assert classify_apply(text, extract_contact(text)) == ("email", "jobs@example.com")


def test_case_1619_tail_call_to_action_keeps_recruiter_contact():
    text = (
        "Рекрутер\nУдалённая работа\nhttps://engluno.com\n"
        "Если вам интересна позиция рекрутера и вы хотите попробовать себя "
        "в этой роли – напишите @laliy_u."
    )
    contact = extract_contact(text)
    assert classify_apply(text, contact, body_text=text) == ("telegram", "@laliy_u")


def test_hinge_promo_tail_still_prefers_lever():
    text = f"{BODY}\nApply: {LEVER}\n{TAIL}"
    assert classify_apply(text, extract_contact(text), body_text=text) == ("site", LEVER)


def test_subscribe_tail_is_not_a_call_to_action():
    for tail in ("Подписывайтесь: @some_channel", "Подпишитесь на @some_channel",
                 "Подписывайтесь:\n@some_channel"):
        text = f"{BODY}\n{LEVER}\n{tail}"
        assert classify_apply(text, extract_contact(text)) == ("site", LEVER)


def test_cta_words_in_promo_contacts_do_not_keep_telegram():
    for tail in (
        "Больше вакансий: @contactjobs",
        "Подписывайтесь: t.me/apply_jobs",
        "Больше вакансий: @contactjobs\n@hr_anna",
    ):
        text = f"{BODY}\n{LEVER}\n{tail}"
        assert classify_apply(text, extract_contact(text)) == ("site", LEVER)


def test_tail_contact_calls_to_action_keep_telegram():
    for tail, contact in (
        ("Контакт: @hr_anna", "@hr_anna"),
        ("Send CV to @recruiter_x", "@recruiter_x"),
        ("DM @recruiter_x", "@recruiter_x"),
    ):
        text = f"{BODY}\n{LEVER}\n{tail}"
        method, target = classify_apply(text, extract_contact(text))
        assert method == "telegram"
        assert target.split(",")[0].strip() == contact


def test_call_to_action_preceding_bare_contact_keeps_telegram():
    text = f"{BODY}\n{LEVER}\nРезюме присылайте:\n@hr_anna"
    method, target = classify_apply(text, extract_contact(text))
    assert method == "telegram"
    assert target.split(",")[0].strip() == "@hr_anna"


def test_call_to_action_in_body_preceding_bare_tail_contact():
    text = f"{BODY}\n{LEVER}\nРезюме присылайте:\n\n@hr_anna\nСпасибо"
    method, target = classify_apply(text, extract_contact(text))
    assert method == "telegram"
    assert target.split(",")[0].strip() == "@hr_anna"


def test_any_tail_contact_line_with_call_to_action_keeps_telegram():
    text = f"{BODY}\n{LEVER}\nКонтакт: @hr_anna\n{TAIL}"
    contact = extract_contact(text)
    assert classify_apply(text, contact) == ("telegram", contact)


def test_call_to_action_on_another_tail_line_does_not_change_promo():
    text = f"{BODY}\n{LEVER}\nApply online\n{TAIL}"
    assert classify_apply(text, extract_contact(text)) == ("site", LEVER)
