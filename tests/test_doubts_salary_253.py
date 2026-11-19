"""#253 (после #262): сомнения рекрутёра не несут ожиданий и денег; з/п в письмах нет."""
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
        return json.dumps(answer_items)

    gen._call = call
    gen.fallback = None
    return gen, prompts


def profile():
    return Profile(scoring={"salary_expectations": [{"amount": 7777, "currency": "USD", "period": "month"}]})


def test_salary_never_in_doubts_prompt():
    """З/п в письмах нет (решение 18.11, #262): сомнения считаются по профилю без ожиданий, пункт «зарплата» в промпте не просится."""
    gen, prompts = gen_with([{"doubt": "Зарплата", "answer": "Ожидаю 7777 USD в месяц"}, {"doubt": "Грейд", "answer": "Пять лет в найме"}])
    assert gen.recruiter_doubts("Recruiter wanted", profile()) == [("Грейд", "Пять лет в найме")]
    assert "7777" not in prompts[0] and "Ожидания по зарплате" not in prompts[0] and "дата выхода, зарплата" not in prompts[0]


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
    ("Локация", "Работаю из Тбилиси, офис не нужен", False),
    ("Сомнение", "Работал в ДжиЭс-стартапе", False),
    ("Слово-подстрока", "Закрыл склад вакансий, соседний офис", False),
])
def test_drop_salary_doubts(doubt, answer, dropped):
    assert (drop_salary_doubts([(doubt, answer)], MARKERS) == []) is dropped


def test_drop_salary_bad_regex_skipped():
    assert drop_salary_doubts([("a", "b")], ["("]) == [("a", "b")]


def test_recruiter_doubts_clean_of_money():
    gen, _ = gen_with([{"doubt": "Деньги", "answer": "Ожидаю 5000 USD"}, {"doubt": "Грейд", "answer": "Лид"}])
    assert gen.recruiter_doubts("v", profile()) == [("Грейд", "Лид")]


def test_bad_marker_warns_once(caplog):
    import logging

    from core.text_gen import _compile_markers
    _compile_markers.cache_clear()
    with caplog.at_level(logging.WARNING):
        for _ in range(3):
            drop_salary_doubts([("a", "b")], ["(unclosed"])
    assert caplog.text.count("invalid salary marker") == 1


def test_amount_regex_no_catastrophic_backtracking():
    import time
    start = time.perf_counter()
    drop_salary_doubts([("a", "1 " * 500 + "x")], MARKERS)
    assert time.perf_counter() - start < 1
