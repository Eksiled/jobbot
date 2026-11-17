"""#253: при выключенном флаге з/п сомнения рекрутёра не несут ожиданий и денег ни в промпте сомнений, ни в письме."""
import json

import pytest

from core.config import Config, Profile
from core.text_gen import OUTREACH_DOUBTS_PROMPT, TextGen, drop_salary_doubts

EXPECT = "от 7777 USD/мес"
MARKERS = Config().letters.salary_markers


def gen_with(answer_items):
    gen = TextGen('ollama', 'generation', 'relevance')
    prompts = []

    def call(model, prompt, **kw):
        prompts.append(prompt)
        return json.dumps(answer_items) if prompt.startswith("Оцени") else "Здравствуйте. Работал рекрутером."

    gen._call = call
    gen.fallback = None
    return gen, prompts


def profile(flag):
    return Profile(salary_expectation=EXPECT, letter_include_salary=flag)


def test_flag_off_no_salary_in_doubts_and_letter_prompts():
    gen, prompts = gen_with([{"doubt": "Зарплата", "answer": "Ожидаю 7777 USD в месяц"},
                             {"doubt": "Грейд", "answer": "Пять лет в найме"}])
    draft = gen.outreach_draft("Recruiter wanted", profile(False), cfg=Config())
    doubts_prompt = next(p for p in prompts if p.startswith("Оцени"))
    letter_prompt = next(p for p in prompts if not p.startswith("Оцени"))
    for prompt in (doubts_prompt, letter_prompt):
        assert "7777" not in prompt and "Ожидания по зарплате" not in prompt
    assert "дата выхода, зарплата" not in doubts_prompt
    assert draft.doubts == [("Грейд", "Пять лет в найме")]


def test_flag_on_keeps_salary():
    gen, prompts = gen_with([])
    gen.recruiter_doubts("Recruiter wanted", profile(True))
    assert EXPECT in prompts[0] and "дата выхода, зарплата, язык" in prompts[0]


def test_cache_not_shared_between_flag_states():
    gen, prompts = gen_with([])
    gen.recruiter_doubts("v", profile(True))
    gen.recruiter_doubts("v", profile(False))
    assert len(prompts) == 2 and EXPECT not in prompts[1]


def test_prompt_has_placeholder():
    assert "{salary_item}" in OUTREACH_DOUBTS_PROMPT


@pytest.mark.parametrize("doubt,answer,dropped", [
    ("Ожидания", "З/п от 3000 USD", True),
    ("Зарплата", "Ожидания по зарплате — по договорённости", True),
    ("Вилка", "expected salary", True),
    ("Сомнение", "Готов к 5000 евро", True),
    ("Сомнение", "$4k в месяц", True),
    ("Сомнение", "Compensation flexible", True),
    ("Грейд", "Пять лет в найме IT", False),
    ("Срок", "Выйду через 2 недели, 100 вакансий закрыл", False),
    ("Локация", "Работаю из Тбилиси, зарплатный проект не нужен".replace("зарплатный", "офис"), False),
    ("Сомнение", "Работал в salaryfree-стартапе".replace("salaryfree", "ДжиЭс"), False),
])
def test_drop_salary_doubts(doubt, answer, dropped):
    assert (drop_salary_doubts([(doubt, answer)], MARKERS) == []) is dropped


def test_drop_salary_bad_regex_skipped():
    assert drop_salary_doubts([("a", "b")], ["("]) == [("a", "b")]


def test_outreach_draft_with_passed_doubts_filtered():
    gen, prompts = gen_with([])
    draft = gen.outreach_draft("v", profile(False), doubts=[("Деньги", "Ожидаю 5000 USD"), ("Грейд", "Лид")], cfg=Config())
    assert draft.doubts == [("Грейд", "Лид")]
    assert "5000" not in prompts[0]
