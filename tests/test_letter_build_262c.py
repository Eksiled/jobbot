"""#262 (прототип): названия компаний (маска и проверка), перечни."""
import random
from datetime import date

from core import letter_build as lb
from core.config import Profile
from core.text_gen import _replace_company_names, letter_company_leaks

TODAY = date(2026, 11, 18)
CV = "Внутренний проект Codex Optimus сервис поиска редких специалистов для внешних клиентов.\n"
PROFILE = Profile(name="Иван", experience=[{"company": "Codex Optimus (IT-кластер необанка Yangi)", "role": "Lead"}])


def _build(paraphrase, russian=True):
    fact = lb.Fact(1, CV.strip())
    return lb.build_letter(
        russian=russian, name="Иван", headline="Recruiter", cv_text=CV, vacancy_text="", vacancy_title="Рекрутер", paraphrase=paraphrase,
        evidence=[fact], today=TODAY, cfg=lb.BuilderConfig(), rng=random.Random(1),
        mask=lambda t: _replace_company_names(t, PROFILE, generic=None if russian else "a previous company"),
        leaks=lambda t: letter_company_leaks(t, PROFILE))


def test_paraphrase_sees_masked_line_without_company_name():
    seen = []

    def paraphrase(fact, problems):
        seen.append(fact.text)
        return "Сделал сервис поиска редких специалистов для внешних клиентов."

    letter, report = _build(paraphrase)
    assert "Codex" not in seen[0] and "Optimus" not in seen[0]
    assert report["paragraphs"][0]["ok"] and "сервис поиска" in letter


def test_company_name_in_paragraph_is_rejected_then_retried():
    answers = iter(["Сделал сервис в Codex Optimus для внешних клиентов.", "Сделал сервис поиска редких специалистов для клиентов."])
    seen_problems = []

    def paraphrase(fact, problems):
        seen_problems.append(list(problems))
        return next(answers)

    letter, report = _build(paraphrase)
    assert any(x.startswith("название компании") for x in seen_problems[1])
    assert "Codex" not in letter and report["paragraphs"][0]["attempts"] == 2


def test_company_mask_english_uses_neutral_phrase():
    seen = []
    _build(lambda fact, problems: seen.append(fact.text) or "I built a search service.", russian=False)
    assert "Codex" not in seen[0] and "a previous company" in seen[0]


def test_longest_list_and_reason_for_enumeration():
    stack = "Закрывал Smart Contract Engineers, Backend, C#/.NET, DevOps, ML/DL, Lead Frontend, аналитиков и архитекторов."
    assert lb.longest_list(stack) >= 7
    assert lb.longest_list("Собирал требования, ставил приоритеты и вёл план.") == 3
    assert lb.longest_list("Работал с Backend, DevOps, ML и аналитиками.") == 4
    reasons = lb.check_paragraph(stack, stack, "", lb.BuilderConfig())
    assert any(r.startswith("перечень из") and "2–3 главных" in r for r in reasons)
    assert not any(r.startswith("перечень") for r in lb.check_paragraph("Работал с Backend, DevOps, ML и аналитиками.", stack, "", lb.BuilderConfig()))


def test_long_list_triggers_retry_with_instruction():
    cv = "Закрывал Smart Contract Engineers, Backend, DevOps, ML, Frontend, аналитиков и архитекторов."
    fact = lb.Fact(1, cv)
    prompts = []

    def paraphrase(f, problems):
        prompts.append(list(problems))
        return cv if not problems else "Закрывал Smart Contract Engineers, Backend и DevOps."

    letter, report = lb.build_letter(
        russian=True, name="Иван", headline="Recruiter", cv_text=cv, vacancy_text="", vacancy_title="Рекрутер", paraphrase=paraphrase,
        evidence=[fact], today=TODAY, cfg=lb.BuilderConfig(), rng=random.Random(1))
    assert "перечень из" in prompts[1][0] and report["paragraphs"][0]["ok"]
    assert "Smart Contract Engineers, Backend и DevOps." in letter
