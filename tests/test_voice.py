"""Tests for pure writing sample validation."""

from dataclasses import replace

import pytest

from core.voice import (
    Accepted,
    Reject,
    SampleInput,
    SampleLimits,
    check_sample,
    mask_text,
)

LIMITS = SampleLimits(max_chars=3000, min_letter_share=0.6, duplicate_ratio=0.85, min_chars=0, min_words=0)


def test_mask_text_masks_contacts_and_phone():
    assert mask_text('name@example.com 0501234567') == '[EMAIL] [PHONE]'


@pytest.mark.parametrize(("text", "expected", "count"), [
    ("call 0501234567 or 202-555-0123, please", "call [PHONE] or [PHONE], please", 2),
    ("call +44 20 7946 0958 or 8 (999) 123-45-67, please", "call [PHONE] or [PHONE], please", 2),
    ("date 12.03.2024 and amount 10 000 000", "date 12.03.2024 and amount 10 000 000", 0),
    ("email name@example.com or call 0501234567", "email [EMAIL] or call [PHONE]", 2),
    ("[PHONE] \ue000 call 0501234567", "[PHONE] \ue000 call [PHONE]", 1),
    ("amount 1 500 000 and 24/7 in 2024", "amount 1 500 000 and 24/7 in 2024", 0),
])
def test_sample_phone_masking(text, expected, count):
    result = check_sample(SampleInput(text), [], replace(LIMITS, min_letter_share=0))
    assert isinstance(result, Accepted)
    assert result.text == expected
    assert result.masked == count


@pytest.mark.parametrize(("sample", "code"), [
    (SampleInput("hello", kind="voice", forwarded=True), "not_text"),
    (SampleInput("hello", forwarded=True), "forwarded"),
    (SampleInput(None), "empty"),
    (SampleInput("   "), "empty"),
    (SampleInput("https://example.com/1234567890"), "has_link"),
    (SampleInput("1234567890"), "few_letters"),
    (SampleInput("x=123;{}[]()!!!"), "few_letters"),
])
def test_rejections(sample, code):
    result = check_sample(sample, [], LIMITS)
    assert isinstance(result, Reject)
    assert result.code == code
    assert result.reason


def test_truncation_at_word_boundary_and_without_boundary():
    limits = SampleLimits(max_chars=12, min_letter_share=0.5, duplicate_ratio=0.9, min_chars=0, min_words=0)
    result = check_sample(SampleInput("Привет коллеги друзья"), [], limits)
    assert result == Accepted("Привет", True, 0)
    result = check_sample(SampleInput("длинноесловобезпробелов"), [], limits)
    assert isinstance(result, Accepted)
    assert len(result.text) == 12 and result.truncated
    assert not check_sample(SampleInput("Привет"), [], limits).truncated


def test_masks_all_contacts_and_counts_existing_placeholder():
    text = ("Привет, коллеги! Пишу вам по поводу нашей совместной работы. "
            "Моя почта name@example.com телефон +7 999 123-45-67, "
            "телеграм @exampleuser. [EMAIL]")
    result = check_sample(SampleInput(text), [], LIMITS)
    assert isinstance(result, Accepted)
    assert result.masked == 3
    assert result.text.count("[EMAIL]") == 2
    assert "[PHONE]" in result.text and result.text.count("[TELEGRAM]") == 1
    assert "name@example.com" not in result.text and "@exampleuser" not in result.text


@pytest.mark.parametrize("previous", [
    "Привет коллеги как дела сегодня",
    "ПРИВЕТ   коллеги КАК дела сегодня",
    "Привет коллеги как дела сегодня у вас",
])
def test_duplicates(previous):
    result = check_sample(SampleInput("Привет коллеги как дела сегодня"), [previous], LIMITS)
    assert isinstance(result, Reject) and result.code == "duplicate"


def test_different_sample_and_yo_normalization():
    assert isinstance(check_sample(SampleInput("Совсем иная история про работу"), ["Привет коллеги"], LIMITS), Accepted)
    result = check_sample(SampleInput("Ёлка растёт"), ["елка растет"], LIMITS)
    assert isinstance(result, Reject) and result.code == "duplicate"
    result = check_sample(SampleInput("Привет"), [None], LIMITS)
    assert isinstance(result, Reject) and result.code == "invalid_accepted"


@pytest.mark.parametrize("limits", [
    SampleLimits(0, 0.6, 0.85, 0, 0), SampleLimits(True, 0.6, 0.85, 0, 0),
    SampleLimits(10, -0.1, 0.85, 0, 0), SampleLimits(10, 0.6, 1.1, 0, 0),
    SampleLimits(10, float("nan"), 0.85, 0, 0), SampleLimits(10, 0.6, "bad", 0, 0),
    SampleLimits(10, 0.6, 0.85, -1, 0), SampleLimits(10, 0.6, 0.85, 11, 0),
    SampleLimits(10, 0.6, 0.85, 0, -1), SampleLimits(10, 0.6, 0.85, True, 0),
])
def test_bad_limits(limits):
    with pytest.raises(ValueError):
        check_sample(SampleInput("Привет"), [], limits)


@pytest.mark.parametrize(("text", "min_chars", "min_words", "expected"), [
    ("привет мир", 11, 2, "too_short"), ("привет мир", 10, 3, "too_short"),
    ("привет мир", 10, 2, None), ("слово 123", 0, 2, "too_short"),
])
def test_minimums(text, min_chars, min_words, expected):
    result = check_sample(SampleInput(text), [], replace(LIMITS, min_chars=min_chars, min_words=min_words))
    if expected:
        assert isinstance(result, Reject) and result.code == expected
        assert str(min_chars) in result.reason and str(min_words) in result.reason
    else:
        assert isinstance(result, Accepted)


@pytest.mark.parametrize("link", ["https://example.com", "www.example.com", "example.com", "t.me/name"])
def test_links_and_check_order(link):
    limits = replace(LIMITS, max_chars=10, min_chars=10, min_words=3)
    for text in (link, "длинный текст перед ссылкой " + link):
        assert check_sample(SampleInput(text), [], limits).code == "has_link"
    assert check_sample(SampleInput(link, forwarded=True), [], limits).code == "forwarded"


VALID_TONE = {
    "formality": "neutral", "sentence_length": "short", "emoji": "rare", "address": "ty", "gender": "male",
    "phrases": ["Добрый день"], "openings": [], "closings": ["Спасибо"],
}


def test_email_url_must_be_wholly_inside_email():
    assert check_sample(SampleInput("name@example.com/private"), [], LIMITS).code == "has_link"
    result = check_sample(SampleInput("write me at name@example.com please"), [], LIMITS)
    assert isinstance(result, Accepted)
    assert result.text == "write me at [EMAIL] please" and result.masked == 1


@pytest.mark.parametrize("contact", ["name@example.com", "+7 999 123-45-67"])
def test_mask_before_truncation_hides_partial_contacts(contact):
    text = "hello there " + contact + " more words name@example.com"
    limits = replace(LIMITS, max_chars=len("hello there ") + 5)
    result = check_sample(SampleInput(text), [], limits)
    assert isinstance(result, Accepted) and result.truncated
    assert contact[:5] not in result.text
    assert result.masked == 2


def test_quality_checks_use_original_truncated_text():
    text = "пишите на verylongaddress@example.com"
    result = check_sample(SampleInput(text), [], replace(LIMITS, min_chars=len(text)))
    assert isinstance(result, Accepted) and len(result.text) < len(text)
    result = check_sample(SampleInput("12345678901234567890 name@example.com"), [], LIMITS)
    assert isinstance(result, Reject) and result.code == "few_letters"
    assert result.reason == "Слишком много цифр, символов или кода. Пришли пример живой переписки."
    result = check_sample(SampleInput(text), [], replace(LIMITS, min_chars=len(text) + 1))
    assert isinstance(result, Reject) and result.code == "too_short"
    assert f"сейчас {len(text)} символов и 5 слов" in result.reason


@pytest.mark.parametrize("text", ["+1, согласен", "2024", "24/7", "10 000", "100 500", "12.03.2024",
                                  "10 000 000", "1 500 000"])
def test_short_numbers_are_not_phones(text):
    assert mask_text(text) == text


@pytest.mark.parametrize("text", ["+44 20 7946 0958", "202-555-0123", "8 (999) 123-45-67", "89991234567"])
def test_international_phone_runs_are_rejected(text):
    assert "[PHONE]" in mask_text(text)


@pytest.mark.parametrize("punctuation", [",", ".", ";", ":", "!", "?", ")", "»", '"', "'"])
def test_email_followed_by_punctuation_is_not_link(punctuation):
    result = check_sample(SampleInput(f"пиши мне на name@example.com{punctuation} отвечу вечером"), [], LIMITS)
    assert isinstance(result, Accepted)


def test_link_reason_quotes_first_fragment_without_trailing_punctuation():
    for text in ("готово.Спасибо", "thanks.Bye for now"):
        assert isinstance(check_sample(SampleInput(text), [], LIMITS), Accepted)
    result = check_sample(SampleInput("Посмотрите done.io, потом example.com"), [], LIMITS)
    assert isinstance(result, Reject) and result.code == "has_link"
    assert result.reason == "В примере есть ссылка: «done.io». Пришли текст без ссылок."
    long_link = "https://example.com/" + "a" * 80
    result = check_sample(SampleInput(long_link), [], LIMITS)
    assert isinstance(result, Reject) and long_link[:60] in result.reason and long_link[:61] not in result.reason


def test_long_samples_use_full_sequence_for_duplicate_detection():
    text = ("Здравствуйте коллеги, обсудим наши задачи и планы на следующую неделю. " * 10).strip()
    changed = text.replace("задачи", "вопросы", 1)
    other = ("Спасибо за встречу, буду рад продолжить сотрудничество после вашего ответа. " * 10).strip()
    assert len(text) > 500 and len(other) > 500
    result = check_sample(SampleInput(changed), [text], LIMITS)
    assert isinstance(result, Reject) and result.code == "duplicate"
    assert isinstance(check_sample(SampleInput(other), [text], LIMITS), Accepted)


