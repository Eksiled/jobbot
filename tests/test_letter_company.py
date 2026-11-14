import logging
from types import SimpleNamespace

import pytest

from core.config import Config, Profile
from core.letter_guard import LetterGuard, extract_numbers
from core.text_gen import (
    OUTREACH_DOUBTS_PROMPT,
    TextGen,
    _company_pattern,
    _replace_company_names,
    company_product_type,
    letter_company_leaks,
    profile_company_names,
    render_profile,
    render_profile_for_letter,
)


@pytest.fixture
def profile():
    return Profile(
        headline="Recruiter at Soft Construct",
        summary="SoftConstruct hired DevOps",
        metrics=["Fastex: 25 hires"],
        experience=[{"role": "Recruiter", "company": "SoftConstruct (крипто-продукт Fastex)",
                     "period": "2020-2022", "highlights": ["Soft-Construct: 25 DevOps"]}],
    )


def test_company_extraction_and_letter_rendering(profile):
    assert profile_company_names(profile) == ["SoftConstruct", "Fastex"]
    assert company_product_type(profile.experience[0]["company"], profile) == "Web3-продукт"
    text = render_profile_for_letter(profile)
    assert "Soft" not in text and "Fastex" not in text
    assert "Web3-продукт" in text and "25 DevOps" in text
    assert "SoftConstruct" in render_profile(profile)


def test_unknown_and_word_boundaries():
    profile = Profile(summary="Acme and Acmeology", experience=[{"company": "Acme"}])
    assert company_product_type("Acme", profile) == ""
    text = render_profile_for_letter(profile)
    assert "[previous company] and Acmeology" in text


def test_company_matching_respects_word_initial_case():
    profile = Profile(experience=[{"company": "Wise"}, {"company": "SoftConstruct"},
                                  {"company": "Мир"}])
    text = _replace_company_names("a wise choice; worked at Wise; SOFTCONSTRUCT; Soft-Construct; мир и Мир", profile,
                                  generic="employer")
    assert text == "a wise choice; worked at employer; employer; employer; мир и employer"
    pattern = _company_pattern("Soft Construct")
    assert pattern.search("SOFT CONSTRUCT")
    assert not pattern.search("Soft construct")


def test_letter_profile_markers_follow_each_field_language():
    profile = Profile(
        headline="Recruiter at Acme",
        summary="Работал в Acme и Wise",
        metrics=["Acme: 25 hires", "Найм в Wise: 10 человек"],
        experience=[
            {"role": "Recruiter", "company": "Acme (crypto product)", "period": "2020",
             "highlights": ["Hired at Acme", "Работал в Acme"]},
            {"role": "Lead", "company": "Wise", "period": "2021"},
        ],
    )
    text = render_profile_for_letter(profile)
    assert "Recruiter / Web3-продукт / 2020" in text
    assert "Lead / прошлое место / 2021" in text
    assert "Recruiter at [company: Web3-продукт]" in text
    assert "Работал в [компания: Web3-продукт] и [прошлое место]" in text
    assert "[company: Web3-продукт]: 25 hires" in text
    assert "Найм в [прошлое место]: 10 человек" in text
    assert "Hired at [company: Web3-продукт]" in text
    assert "Работал в [компания: Web3-продукт]" in text


@pytest.mark.parametrize("method", ["cover_letter", "outreach"])
def test_letter_with_minimal_profile(monkeypatch, method):
    profile = SimpleNamespace(style={})
    gen = object.__new__(TextGen)
    gen.fallback = None
    monkeypatch.setattr(gen, "_draft", lambda *args, **kwargs: "Draft")
    monkeypatch.setattr("core.text_gen._finalize_contacts", lambda text, *args, **kwargs: text)
    assert profile_company_names(profile) == []
    assert company_product_type("Unknown", profile) == ""
    assert render_profile_for_letter(profile) == "(профиль не заполнен)"
    assert getattr(gen, method)("Recruiter", profile, cfg=Config()) == "Draft"


def test_recruiter_doubts_receives_original_profile(monkeypatch, profile):
    prompts = []
    gen = object.__new__(TextGen)
    gen.relevance_model = "fake"
    monkeypatch.setattr(gen, "_call", lambda model, prompt, **kwargs: prompts.append(prompt) or "[]")
    assert gen.recruiter_doubts("Recruiter", profile) == []
    assert "SoftConstruct" in prompts[0] and "Fastex" in prompts[0]


def test_profile_like_with_experience_is_sanitized():
    profile = SimpleNamespace(summary="Soft Construct", experience=[{"company": "SoftConstruct"}])
    assert "Soft" not in render_profile_for_letter(profile)


@pytest.mark.parametrize("method", ["cover_letter", "outreach_draft"])
@pytest.mark.parametrize("second,expected", [
    ("Опыт найма DevOps в Web3-продукте.", "Web3-продукте"),
    ("Опыт в Soft Construct и Fastex.", "Soft Construct"),
])
def test_letter_retries_and_reports_residual_names(monkeypatch, profile, method, second, expected):
    calls = []
    responses = iter(["Работал в Soft-Construct.", second])
    gen = object.__new__(TextGen)
    gen.generation_model = "fake"
    gen.fallback = None

    def fake_call(model, prompt, **kwargs):
        calls.append(prompt)
        return next(responses)

    monkeypatch.setattr(gen, "_call", fake_call)
    monkeypatch.setattr("core.text_gen.detect_flags", lambda *a, **kw: [])
    monkeypatch.setattr("core.text_gen.cover_gap_warning", lambda text: False)
    if method == "cover_letter":
        text = gen.cover_letter("Требуется нанимать DevOps", profile, cfg=Config())
        leaks = letter_company_leaks(text, profile)
    else:
        result = gen.outreach_draft("Требуется нанимать DevOps", profile, doubts=[], cfg=Config())
        text, leaks = result.text, result.company_leak
    assert len(calls) == 2
    assert "SoftConstruct" not in calls[0] and "Fastex" not in calls[0]
    assert "SoftConstruct" in calls[1] and "Fastex" in calls[1]
    assert expected in text
    assert leaks == (["SoftConstruct", "Fastex"] if "Soft" in second else [])


@pytest.mark.parametrize("form", ["ООО", "ОАО", "ЗАО", "АО", "ПАО", "ИП", "LLC", "Inc", "Inc.",
                                  "Ltd", "Ltd.", "GmbH", "LLP", "Corp", "Corporation", "Group"])
def test_legal_forms_and_quotes_are_removed(form):
    profile = Profile(experience=[{"company": f"{form} «Ромашка»"}])
    assert profile_company_names(profile) == ["Ромашка"]
    assert _replace_company_names("Работал в Ромашке", profile) == "Работал в прошлое место"


@pytest.mark.parametrize("word", ["Ромашка", "Ромашке", "Ромашкой", "Ромашку"])
def test_cyrillic_last_word_inflections(word):
    assert _company_pattern("Новая Ромашка").search(f"в Новая {word}")
    assert not _company_pattern("Новая Ромашка").search(f"в Новую {word}")


def test_latin_name_boundary_and_possessive():
    pattern = _company_pattern("Acme")
    assert pattern.search("Acme's team").group() == "Acme's"
    assert not pattern.search("Acmeology")


@pytest.mark.parametrize("name", ["IT", "hr", "ai", "group", "team", "company", "компания",
                                  "фриланс", "freelance", "self-employed", "самозанятый", "123", "AB"])
def test_ambiguous_company_names_are_skipped(name, caplog):
    profile = Profile(experience=[{"company": name}])
    with caplog.at_level(logging.DEBUG, logger="jobbot"):
        assert profile_company_names(profile) == []
    assert "skipped ambiguous company name" in caplog.text
    assert _replace_company_names("IT recruiter, HR-tech", profile) == "IT recruiter, HR-tech"


def test_short_company_with_trailing_legal_form_is_retained():
    profile = Profile(summary="Worked at X5 Group", experience=[{"company": "X5 Group"}])
    assert profile_company_names(profile) == ["X5 Group"]
    assert letter_company_leaks("I worked at X5 Group", profile) == ["X5 Group"]
    assert _replace_company_names("Worked at X5 Group", profile) == "Worked at прошлое место"
    assert "X5 Group" not in render_profile_for_letter(profile)


@pytest.mark.parametrize("name", ["ООО «X5»", "X5", "AB", "Group"])
def test_short_or_generic_company_names_are_still_skipped(name):
    assert profile_company_names(Profile(experience=[{"company": name}])) == []


@pytest.mark.parametrize("method", ["cover_letter", "outreach_draft"])
@pytest.mark.parametrize("fallback", [False, True])
def test_final_letter_reports_names_including_fallback(monkeypatch, method, fallback):
    profile = Profile(experience=[{"company": "Acme"}], contacts={"telegram": "@Acme", "email": "acme@example.com"})
    gen = object.__new__(TextGen)
    gen.fallback = SimpleNamespace(
        cover_letter=lambda *a, **kw: "Worked at Acme\n\nTelegram: @Acme",
        outreach=lambda *a, **kw: "Worked at Acme\n\nTelegram: @Acme\nEmail: acme@example.com",
    ) if fallback else None
    def draft(*args, **kwargs):
        if fallback:
            raise RuntimeError("offline")
        return "Worked at Acme"
    monkeypatch.setattr(gen, "_letter_draft", draft)
    monkeypatch.setattr("core.text_gen.safe_phrases", lambda _: ["Acme code phrase"])
    text = (gen.cover_letter("Recruiter", profile, cfg=Config()) if method == "cover_letter" else
            gen.outreach_draft("Recruiter", profile, doubts=[], cfg=Config()).text)
    assert "Worked at Acme" in text
    assert letter_company_leaks(text, profile) == ["Acme"]
    if fallback:
        signature = "Telegram: @Acme"
        if method == "outreach_draft":
            signature += "\nEmail: acme@example.com"
        assert text.endswith(signature)
    else:
        assert "Acme code phrase" in text
        assert "@Acme" in text
        if method == "outreach_draft":
            assert "acme@example.com" in text


def test_doubts_prompt_specifies_languages():
    assert '"doubt" всегда пиши на русском языке' in OUTREACH_DOUBTS_PROMPT
    assert '"answer" пиши на языке вакансии' in OUTREACH_DOUBTS_PROMPT


@pytest.mark.parametrize("method", ["cover_letter", "outreach_draft"])
def test_flag_check_uses_original_profile_facts(monkeypatch, method):
    profile = Profile(metrics=["25 hires"], experience=[{"company": "25 hires"}])
    gen = object.__new__(TextGen)
    gen.fallback = None
    seen = []
    def draft(prompt, **kwargs):
        seen.append((prompt, kwargs["profile_text"]))
        return "Hired 25 people."
    monkeypatch.setattr(gen, "_draft", draft)
    if method == "cover_letter":
        gen.cover_letter("Recruiter", profile, cfg=Config())
    else:
        gen.outreach_draft("Recruiter", profile, doubts=[], cfg=Config())
    assert "25 hires" not in seen[0][0]
    assert "25 hires" in seen[0][1]
    assert not LetterGuard(allowed_numbers=extract_numbers(seen[0][1])).check("Hired 25 people.")
