from unittest.mock import Mock

import pytest

from core.catalog import states_salary
from core.config import Config, Profile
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


def render(method, vacancy=PAYTERIA, expectation='от 1500 USD/мес', include=True, **kwargs):
    gen = TextGen.__new__(TextGen)
    gen.generation_model = 'model'
    gen.fallback = None
    gen._call = Mock(return_value='Здравствуйте. Работал рекрутером.')
    getattr(gen, method)(vacancy, Profile(salary_expectation=expectation, letter_include_salary=include), **kwargs, cfg=Config())
    return gen._call.call_args.args[1]


@pytest.mark.parametrize('method', ['cover_letter', 'outreach'])
def test_salary_rules(method):
    prompt = render(method)
    assert SALARY_LINE_RULE.format(salary='от 1500 USD/мес') in prompt
    assert NO_SALARY_RULE not in prompt
    prompt = render(method, vacancy='Зарплата: 3000$')
    assert NO_SALARY_RULE in prompt
    assert 'отдельной короткой строкой перед закрытием' not in prompt
    prompt = render(method, expectation='')
    assert NO_SALARY_RULE not in prompt
    assert 'отдельной короткой строкой перед закрытием' not in prompt


@pytest.mark.parametrize(('salary', 'expected'), [
    ('от 3000 USD', NO_SALARY_RULE),
    ('не указана', SALARY_LINE_RULE.format(salary='от 1500 USD/мес')),
])
def test_cover_separate_salary(salary, expected):
    prompt = render('cover_letter', salary=salary)
    assert expected in prompt
    if expected == NO_SALARY_RULE:
        assert 'отдельной короткой строкой перед закрытием' not in prompt


@pytest.mark.parametrize('method', ['cover_letter', 'outreach'])
def test_content_rules(method):
    prompt = render(method)
    for phrase in ('явным обязательным требованием', 'ничего об этом не пиши', 'пропусти целиком',
                   'не относятся к требованиям или роли', 'Не пересказывай и не повторяй обязанности вакансии'):
        assert phrase in prompt


def test_outreach_closing():
    assert 'Последняя фраза: {cv_instruction}' in OUTREACH_PROMPT


@pytest.mark.parametrize('method,next_rule', [
    ('cover_letter', '- Не добавляй в конце предложений'),
    ('outreach', '- ЯЗЫК ПИСЬМА'),
])
def test_empty_salary_rule_does_not_add_blank_line(method, next_rule):
    prompt = render(method, expectation='')
    assert next_rule in prompt   # B98: проверка не пустая, следующее правило реально есть в промпте
    assert '\n\n' + next_rule not in prompt


@pytest.mark.parametrize('method', ['cover_letter', 'outreach'])
@pytest.mark.parametrize(('vacancy', 'expected', 'excluded'), [
    ('Ищем IT-рекрутера в команду', 'от 120 000 ₽/мес', 'от 1500 USD/мес'),
    ('We are looking for a recruiter', 'from 1500 USD/month', 'от 120 000 ₽/мес'),
])
def test_structured_salary_and_location(method, vacancy, expected, excluded):
    profile = Profile(
        letter_include_salary=True,
        salary_expectation='от 1500 USD/мес или от 120 000 ₽/мес',
        location='Белград; готов к переезду: Грузия',
        scoring={'format_preference': 'remote_only', 'employment_preference': 'full_time', 'salary_expectations': [
            {'amount': 1500, 'currency': 'USD', 'period': 'month'},
            {'amount': 120000, 'currency': 'RUB', 'period': 'month'},
        ]},
    )
    gen = TextGen.__new__(TextGen)
    gen.generation_model = 'model'
    gen.fallback = None
    gen._call = Mock(return_value='Здравствуйте.')
    getattr(gen, method)(vacancy, profile, cfg=Config())
    prompt = gen._call.call_args.args[1]
    assert SALARY_LINE_RULE.format(salary=expected) in prompt
    assert SALARY_LINE_RULE.format(salary=excluded) not in prompt
    assert ('Рассматриваю удалённую, полную занятость.' in prompt) == vacancy.startswith('Ищем')
    assert ('город кандидата — «Белград»' in prompt) == vacancy.startswith('Ищем')
    assert 'три центральных требования' in prompt or 'three central requirements' in prompt      # #259
    assert 'закрытых ролей' not in prompt and 'C-level' not in prompt


@pytest.mark.parametrize(('vacancy', 'expected'), [
    ('Ищем рекрутера', 'от 120 000 ₽/мес'),
    ('Hiring a recruiter', 'from 1500 USD/month'),
])
def test_free_salary_plank(vacancy, expected):
    from core.text_gen import salary_rule

    profile = Profile(letter_include_salary=True, salary_expectation='от 1500 USD/мес или от 120 000 ₽/мес')
    assert salary_rule(profile, vacancy) == SALARY_LINE_RULE.format(salary=expected)


@pytest.mark.parametrize(('vacancy', 'free', 'expected'), [
    ('Ищем рекрутера', 'около 175 000 ₽/мес', 'от 175 000 ₽/мес'),
    ('Hiring a recruiter', 'about 2,500 USD/month', 'from 2,500 USD/month'),
])
def test_free_salary_wins_over_structured(vacancy, free, expected):
    from core.text_gen import salary_rule

    profile = Profile(letter_include_salary=True, salary_expectation=free, scoring={'salary_expectations': [
        {'amount': 120000, 'currency': 'RUB', 'period': 'month'},
        {'amount': 1500, 'currency': 'USD', 'period': 'month'},
    ]})
    assert salary_rule(profile, vacancy) == SALARY_LINE_RULE.format(salary=expected)


@pytest.mark.parametrize(('vacancy', 'free', 'period', 'expected'), [
    ('Ищем рекрутера', 'about 2,500 USD/month', 'month', 'от 120 000 ₽/мес'),
    ('Ищем рекрутера', '', 'year', 'от 120 000 ₽/год'),
    ('Hiring a recruiter', 'около 175 000 ₽/мес', 'month', 'from 1,500 USD/month'),
])
def test_structured_salary_fallback(vacancy, free, period, expected):
    from core.text_gen import salary_rule

    profile = Profile(letter_include_salary=True, salary_expectation=free, scoring={'salary_expectations': [
        {'amount': 120000, 'currency': 'RUB', 'period': period},
        {'amount': 1500, 'currency': 'USD', 'period': period},
    ]})
    assert salary_rule(profile, vacancy) == SALARY_LINE_RULE.format(salary=expected)


def test_salary_and_location_missing_or_stated():
    from core.text_gen import _format_location_rule, salary_rule

    profile = Profile(letter_include_salary=True, location='Тбилиси; готов к переезду: Грузия', scoring={'format_preference': 'remote_only',
        'salary_expectations': [{'amount': 120000, 'currency': 'RUB', 'period': 'month'}]})
    assert salary_rule(profile, 'Вакансия. Зарплата: 200 000 ₽') == NO_SALARY_RULE
    rule = _format_location_rule(profile, 'Вакансия')
    assert '«Тбилиси»' in rule
    assert 'предложном падеже' in rule
    assert 'Рассматриваю удалённую работу.' in rule
    assert _format_location_rule(Profile(), 'Вакансия') == ''
    assert _format_location_rule(profile, 'A job vacancy') == ''


@pytest.mark.parametrize('method', ['cover_letter', 'outreach'])
@pytest.mark.parametrize(('vacancy', 'location_line', 'relocation'), [
    ('Ищем рекрутера на удалённую работу', True, False),
    ('Ищем рекрутера в команду', True, False),
    ('Ищем рекрутера, работа в офисе в Белграде', False, False),
    ('Ищем рекрутера, гибридный формат в Белграде', False, False),
    ('Ищем рекрутера, работа в офисе в Дубае', False, True),
])
def test_location_and_relocation_rules(method, vacancy, location_line, relocation):
    from core.text_gen import OUTREACH_RELOCATION_ASK_RULE, RELOCATION_ASK_RULE

    gen = TextGen.__new__(TextGen)
    gen.generation_model = 'model'
    gen.fallback = None
    gen._call = Mock(return_value='Здравствуйте.')
    profile = Profile(location='Белград', scoring={'format_preference': 'remote_only'})
    getattr(gen, method)(vacancy, profile, cfg=Config())
    prompt = gen._call.call_args.args[1]
    assert ('город кандидата — «Белград»' in prompt) is location_line
    rule = OUTREACH_RELOCATION_ASK_RULE if method == 'outreach' else RELOCATION_ASK_RULE
    assert (rule.format(city='Белград') in prompt) is relocation
    if relocation and method == 'outreach':
        assert 'В конце второй фразы (второго абзаца)' in prompt
        assert 'В последнем абзаце перед закрытием' not in prompt
    if relocation and method == 'cover_letter':
        assert 'В последнем абзаце перед закрытием' in prompt


@pytest.mark.parametrize(('vacancy', 'russian'), [
    ('Ищем опытного рекрутера для нашей команды. Требуется опыт подбора специалистов. '
     'Работа с Python Kubernetes PostgreSQL Docker Terraform GitHub Jira API. '
     'Подробности https://example.com/verylongenglishpath @englishhandle', True),
    ('We are looking for an experienced recruiter to join our team and hire talented '
     'engineers across several markets. Мы ждём вас.', False),
])
def test_vacancy_language_uses_words(vacancy, russian):
    from core.letter_lang import is_russian

    assert is_russian(vacancy) is russian


@pytest.mark.parametrize(('vacancy', 'free', 'expected'), [
    ('Hiring a recruiter', 'от 120 000 ₽/мес', 'from 120 000 ₽/month'),
    ('Ищем рекрутера', 'from 120 000 ₽/мес', 'от 120 000 ₽/мес'),
])
def test_free_salary_language_normalization(vacancy, free, expected):
    from core.text_gen import salary_rule

    assert salary_rule(Profile(letter_include_salary=True, salary_expectation=free), vacancy) == SALARY_LINE_RULE.format(salary=expected)


@pytest.mark.parametrize('method', ['cover_letter', 'outreach'])
@pytest.mark.parametrize(('vacancy', 'expected', 'location'), [
    ('Ищем рекрутера, оплата в USDT', 'от 1500 USD/мес', False),
    ('Ищем рекрутера без указания валюты', 'от 120 000 ₽/мес', True),
])
def test_currency_controls_plank_and_location(method, vacancy, expected, location):
    profile = Profile(letter_include_salary=True, salary_expectation='от 1500 USD/мес или от 120 000 ₽/мес',
                      location='Белград', scoring={'format_preference': 'remote_only'})
    gen = TextGen.__new__(TextGen)
    gen.generation_model = 'model'
    gen.fallback = None
    gen._call = Mock(return_value='Здравствуйте.')
    getattr(gen, method)(vacancy, profile, cfg=Config())
    prompt = gen._call.call_args.args[1]
    assert SALARY_LINE_RULE.format(salary=expected) in prompt
    assert ('город кандидата — «Белград»' in prompt) is location
    assert ('Рассматриваю удалённую работу.' in prompt) is location


@pytest.mark.parametrize('marker', ['USD', '$', 'EUR', '€', 'USDT', 'в валюте',
                                    'в долларах', 'в евро', 'в крипте', 'криптой', 'crypto'])
def test_foreign_pay_markers(marker):
    from core.text_gen import _foreign_pay
    assert _foreign_pay(f'Оплата {marker}')
    assert not _foreign_pay('Ищем рекрутера')


def test_salary_stated_skips_expectation_parsing(monkeypatch):
    from core import text_gen
    monkeypatch.setattr(text_gen, '_salary_expectation', Mock(side_effect=AssertionError))
    assert text_gen.salary_rule(Profile(letter_include_salary=True), 'Зарплата: 200 000 ₽') == NO_SALARY_RULE
    assert text_gen.salary_rule(Profile(letter_include_salary=True), 'Ищем рекрутера', '3000 USD') == NO_SALARY_RULE


@pytest.mark.parametrize('method', ['cover_letter', 'outreach'])
def test_language_detected_once_per_letter(method, monkeypatch):
    from core import text_gen
    detect = Mock(wraps=text_gen.is_russian)
    monkeypatch.setattr(text_gen, 'is_russian', detect)
    render(method)
    assert detect.call_count == 1


@pytest.mark.parametrize('method', ['cover_letter', 'outreach'])
def test_salary_flag_off_by_default(method):
    """#192: поля нет в профиле → строки ожиданий нет, правило «не пиши про зарплату»; True → как раньше."""
    assert Profile().letter_include_salary is False
    prompt = render(method, include=False)
    assert NO_SALARY_RULE in prompt
    assert 'отдельной короткой строкой перед закрытием' not in prompt
    assert 'от 1500 USD/мес' not in prompt
    on = render(method)
    assert SALARY_LINE_RULE.format(salary='от 1500 USD/мес') in on and NO_SALARY_RULE not in on


@pytest.mark.parametrize('flag', [True, False])
def test_salary_stated_by_vacancy_always_no_rule(flag):
    from core.text_gen import salary_rule
    profile = Profile(salary_expectation='от 1500 USD/мес', letter_include_salary=flag)
    assert salary_rule(profile, 'Зарплата: 3000$') == NO_SALARY_RULE


@pytest.mark.parametrize(('value', 'expected'), [
    (True, True), ('true', True), ('yes', True), ('on', True), (1, True),
    (False, False), ('false', False), ('no', False), (0, False), (None, False),
    ('maybe', False), ([], False), (5, False),
])
def test_salary_flag_parsing(value, expected):
    assert Profile(letter_include_salary=value).letter_include_salary is expected


def test_render_profile_for_letter_salary_line():
    from core.text_gen import render_profile_for_letter
    off = Profile(name='Иван', salary_expectation='от 1500 USD/мес')
    on = Profile(name='Иван', salary_expectation='от 1500 USD/мес', letter_include_salary=True)
    assert 'Ожидания по зарплате' not in render_profile_for_letter(off)
    assert 'Ожидания по зарплате: от 1500 USD/мес' in render_profile_for_letter(on)


def test_location_rule_anchor_depends_on_flag():
    from core.text_gen import _format_location_rule
    kw = dict(location='Белград', scoring={'format_preference': 'remote_only'})
    off = _format_location_rule(Profile(**kw), 'Ищем рекрутера')
    on = _format_location_rule(Profile(letter_include_salary=True, **kw), 'Ищем рекрутера')
    assert 'зарплаты' not in off and off.startswith('- Перед закрытием, включи отдельной строкой: ')
    assert on.startswith('- Перед закрытием, сразу после строки зарплаты (или на её месте), включи отдельной строкой: ')
