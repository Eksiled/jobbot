from unittest.mock import Mock

import pytest

from core.catalog import states_salary
from core.config import Profile
from core.text_gen import NO_SALARY_RULE, OUTREACH_PROMPT, SALARY_LINE_RULE, TextGen

PAYTERIA = (
    'IT-рекрутер / HR-менеджер\n\nКомпания: Payteria\nЛокация: #remote\n\nТребования\n'
    '- Опыт закрытия High-risk вакансий от 2 лет\n'
    '- Опыт в Payment/igaming сфере от 1 года\n'
    '- Опыт работы в HR-менеджером от 2х лет\n\nКонтакты\n- Telegram: @pepperbu'
)


@pytest.mark.parametrize('text', [
    'Зарплата: 2000$', 'ЗП 150-200к', 'з/п до 3000', 'Salary: 5000',
    'до 3000 USD', 'оклад от 120 000', 'Зарплата: 150 000', 'Заработная плата: 150–200 тыс.',
])
def test_states_salary_with_figure(text):
    assert states_salary(text)


@pytest.mark.parametrize('text', [
    PAYTERIA, 'Зарплата: по договорённости', 'Зарплата обсуждается, опыт от 3 лет',
    'Опыт в Payment/igaming сфере от 1 года', '', None,
])
def test_states_salary_without_figure(text):
    assert not states_salary(text)


def render(method, vacancy=PAYTERIA, expectation='от 2000 USD/мес', **kwargs):
    gen = TextGen.__new__(TextGen)
    gen.generation_model = 'model'
    gen.fallback = None
    gen._call = Mock(return_value='Здравствуйте. Работал рекрутером.')
    getattr(gen, method)(vacancy, Profile(salary_expectation=expectation), **kwargs)
    return gen._call.call_args.args[1]


@pytest.mark.parametrize('method', ['cover_letter', 'outreach'])
def test_salary_rules(method):
    prompt = render(method)
    assert SALARY_LINE_RULE.format(salary='от 2000 USD/мес') in prompt
    assert NO_SALARY_RULE not in prompt
    prompt = render(method, vacancy='Зарплата: 3000$')
    assert NO_SALARY_RULE in prompt
    assert 'отдельной короткой строкой перед закрытием' not in prompt
    prompt = render(method, expectation='')
    assert NO_SALARY_RULE not in prompt
    assert 'отдельной короткой строкой перед закрытием' not in prompt


@pytest.mark.parametrize(('salary', 'expected'), [
    ('от 3000 USD', NO_SALARY_RULE),
    ('не указана', SALARY_LINE_RULE.format(salary='от 2000 USD/мес')),
])
def test_cover_separate_salary(salary, expected):
    assert expected in render('cover_letter', salary=salary)


@pytest.mark.parametrize('method', ['cover_letter', 'outreach'])
@pytest.mark.parametrize('variant', ['base', 'voice'])
def test_content_rules(method, variant):
    prompt = render(method, variant=variant)
    for phrase in ('явное жёсткое требование', 'Если подходящего факта в профиле нет',
                   'не относятся к требованиям или роли', 'Не пересказывай и не повторяй обязанности вакансии'):
        assert phrase in prompt


def test_outreach_closing():
    assert 'Закончи одной короткой простой строкой-закрытием на языке вакансии' in OUTREACH_PROMPT


@pytest.mark.parametrize('method,next_rule', [
    ('cover_letter', '- Не добавляй в конце предложений'),
    ('outreach', '- Язык: пиши на языке вакансии'),
])
def test_empty_salary_rule_does_not_add_blank_line(method, next_rule):
    assert '\n\n' + next_rule not in render(method, expectation='')
