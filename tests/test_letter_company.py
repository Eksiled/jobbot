import logging
from types import SimpleNamespace

import pytest

from core.config import Config, Profile
from core.text_gen import (
    OUTREACH_DOUBTS_PROMPT,
    LetterDraft,
    OutreachDraft,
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


def _gen(answer):
    """TextGen с заглушкой нейросети (#262): выбор строки 1 → JSON, судья → ok, перефраз → `answer`."""
    gen = object.__new__(TextGen)
    gen.generation_model = "fake"
    gen.fallback = None
    gen.prompts = []

    def fake_call(model, prompt, max_tokens, **kwargs):
        gen.prompts.append(prompt)
        if "выбрать из его резюме" in prompt:
            return '{"lines": [1], "score": 80, "adjacent": false, "groups": []}'
        if "проверяешь один абзац" in prompt:
            return '{"ok": true, "issues": []}'
        if "Назови название должности" in prompt:
            return '{"title": ""}'
        return answer

    gen._call = fake_call
    return gen


CV_LINE = "Закрывал вакансии DevOps и бэкенда в продуктовых командах заказчиков."


@pytest.mark.parametrize("method", ["cover_letter", "outreach"])
def test_letter_with_minimal_profile(monkeypatch, method):
    profile = SimpleNamespace(style={})
    monkeypatch.setattr("core.text_gen._finalize_contacts", lambda text, *args, **kwargs: text)
    gen = _gen("Закрывал вакансии DevOps.")
    assert profile_company_names(profile) == []
    assert company_product_type("Unknown", profile) == ""
    assert render_profile_for_letter(profile) == "(профиль не заполнен)"
    assert isinstance(getattr(gen, method)("Recruiter", profile, cfg=Config(), cv_texts=[CV_LINE]), str)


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
def test_paragraph_with_company_is_rejected_and_letter_has_no_name(profile, method):
    """Название компании профиля в абзаце — отказ, повтор, затем абзац выбрасывается: в письме названия нет, письмо «мало фактов»."""
    gen = _gen("Работал в Soft-Construct.")
    vacancy = "Требуется нанимать DevOps"
    cfg = Config()
    cfg.letters.builder.verbatim_fallback = False      # #266: без дословного запасного хода абзац просто выбрасывается
    if method == "cover_letter":
        draft = gen.cover_letter_draft(vacancy, profile, cfg=cfg, cv_texts=[CV_LINE])
    else:
        draft = gen.outreach_draft(vacancy, profile, doubts=[], cfg=cfg, cv_texts=[CV_LINE])
    assert "Soft" not in draft.text and not letter_company_leaks(draft.text, profile)
    assert draft.low_facts
    assert sum("ФАКТ ИЗ РЕЗЮМЕ" in p for p in gen.prompts) == 2          # один повтор по причине «название компании»


def test_company_names_are_masked_in_paraphrase_prompt():
    profile = Profile(experience=[{"company": "Acme"}])
    gen = _gen("Закрывал вакансии DevOps.")
    gen.cover_letter("Recruiter", profile, cfg=Config(), cv_texts=["Закрывал вакансии DevOps в компании Acme для продуктовых команд заказчиков."])
    prompt = next(p for p in gen.prompts if "ФАКТ ИЗ РЕЗЮМЕ" in p)
    assert "Acme" not in prompt
    assert all("Acme" not in p for p in gen.prompts)


@pytest.mark.parametrize("method", ["cover_letter_draft", "outreach_draft"])
def test_fallback_draft_is_used_when_primary_fails(method):
    """Основная модель недоступна (RuntimeError) — письмо строит фолбэк; метки и название-утечка сохраняются."""
    profile = Profile(experience=[{"company": "Acme"}])
    gen = object.__new__(TextGen)

    def boom(*a, **kw):
        raise RuntimeError("offline")

    gen._letter = boom
    fallback = SimpleNamespace(cover_letter_draft=lambda *a, **kw: LetterDraft("fallback letter", low_facts=True),
                               outreach_draft=lambda *a, **kw: OutreachDraft("fallback letter Acme", [], ["Acme"], low_facts=True))
    gen.fallback = fallback
    draft = (gen.cover_letter_draft("Recruiter", profile, cfg=Config()) if method == "cover_letter_draft"
             else gen.outreach_draft("Recruiter", profile, doubts=[], cfg=Config()))
    assert "fallback letter" in draft.text and draft.low_facts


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


def test_doubts_prompt_specifies_languages():
    assert '"doubt" всегда пиши на русском языке' in OUTREACH_DOUBTS_PROMPT
    assert '"answer" пиши на языке вакансии' in OUTREACH_DOUBTS_PROMPT
