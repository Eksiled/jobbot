from unittest.mock import Mock

import pytest

from core.catalog import states_salary
from core.config import Config, Profile
from core.letter_lang import is_russian
from core.text_gen import NO_SALARY_RULE, OUTREACH_PROMPT, TextGen, _salary_line_amount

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


def reply_for(vacancy):
    """Ответ модели на языке вакансии: язык итогового письма определяет язык строки з/п."""
    if is_russian(vacancy):
        return 'Здравствуйте.\n\nРаботал рекрутером.\n\nЕсли подходит, давайте созвонимся.'
    return 'Hello.\n\nI worked as a recruiter.\n\nHappy to talk if my profile fits.'


def amount_for(profile, vacancy, salary=''):
    """Сумма строки з/п, которую ставит код (B101): ожидание профиля на языке вакансии; пусто — строки нет."""
    return _salary_line_amount(profile, vacancy, salary, is_russian(vacancy))


def letter(method, vacancy=PAYTERIA, expectation='от 1500 USD/мес', include=True, reply='Здравствуйте.\n\nРаботал рекрутером.\n\nЕсли подходит, давайте созвонимся.', **kwargs):
    gen = TextGen.__new__(TextGen)
    gen.generation_model = 'model'
    gen.fallback = None
    gen._call = Mock(return_value=reply)
    cfg = Config()
    cfg.letters.fact_check = False
    return getattr(gen, method)(vacancy, Profile(salary_expectation=expectation, letter_include_salary=include), **kwargs, cfg=cfg)


@pytest.mark.parametrize('method', ['cover_letter', 'outreach'])
def test_salary_rules(method):
    """B101: нейросеть про з/п не пишет (в промпте всегда запрет), строку з/п ставит код."""
    assert NO_SALARY_RULE in render(method) and NO_SALARY_RULE in render(method, vacancy='Зарплата: 3000$')
    assert 'от 1500 USD/мес' not in render(method)
    assert 'По з/п - рассматриваю от 1500 USD/мес.' in letter(method)
    assert 'з/п' not in letter(method, vacancy='Зарплата: 3000$')
    assert 'з/п' not in letter(method, expectation='')


@pytest.mark.parametrize(('salary', 'line'), [
    ('от 3000 USD', False),
    ('не указана', True),
])
def test_cover_separate_salary(salary, line):
    assert ('По з/п - рассматриваю от 1500 USD/мес.' in letter('cover_letter', salary=salary)) is line
    assert NO_SALARY_RULE in render('cover_letter', salary=salary)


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
    gen._call = Mock(return_value=reply_for(vacancy))
    result = getattr(gen, method)(vacancy, profile, cfg=Config())
    prompt = gen._call.call_args_list[0].args[1]
    assert expected in result and excluded not in result          # строку з/п ставит код (B101)
    assert expected not in prompt and excluded not in prompt      # в промпте суммы нет
    assert ('Рассматриваю удалённую, полную занятость.' in prompt) == vacancy.startswith('Ищем')
    assert ('город кандидата — «Белград»' in prompt) == vacancy.startswith('Ищем')
    assert 'три центральных требования' in prompt or 'three central requirements' in prompt      # #259
    assert 'закрытых ролей' not in prompt and 'C-level' not in prompt


@pytest.mark.parametrize(('vacancy', 'expected'), [
    ('Ищем рекрутера', 'от 120 000 ₽/мес'),
    ('Hiring a recruiter', 'from 1500 USD/month'),
])
def test_free_salary_plank(vacancy, expected):
    profile = Profile(letter_include_salary=True, salary_expectation='от 1500 USD/мес или от 120 000 ₽/мес')
    assert amount_for(profile, vacancy) == expected


@pytest.mark.parametrize(('vacancy', 'free', 'expected'), [
    ('Ищем рекрутера', 'около 175 000 ₽/мес', 'от 175 000 ₽/мес'),
    ('Hiring a recruiter', 'about 2,500 USD/month', 'from 2,500 USD/month'),
])
def test_free_salary_wins_over_structured(vacancy, free, expected):
    profile = Profile(letter_include_salary=True, salary_expectation=free, scoring={'salary_expectations': [
        {'amount': 120000, 'currency': 'RUB', 'period': 'month'},
        {'amount': 1500, 'currency': 'USD', 'period': 'month'},
    ]})
    assert amount_for(profile, vacancy) == expected


@pytest.mark.parametrize(('vacancy', 'free', 'period', 'expected'), [
    ('Ищем рекрутера', 'about 2,500 USD/month', 'month', 'от 120 000 ₽/мес'),
    ('Ищем рекрутера', '', 'year', 'от 120 000 ₽/год'),
    ('Hiring a recruiter', 'около 175 000 ₽/мес', 'month', 'from 1,500 USD/month'),
])
def test_structured_salary_fallback(vacancy, free, period, expected):
    profile = Profile(letter_include_salary=True, salary_expectation=free, scoring={'salary_expectations': [
        {'amount': 120000, 'currency': 'RUB', 'period': period},
        {'amount': 1500, 'currency': 'USD', 'period': period},
    ]})
    assert amount_for(profile, vacancy) == expected


def test_salary_and_location_missing_or_stated():
    from core.text_gen import _format_location_rule

    profile = Profile(letter_include_salary=True, location='Тбилиси; готов к переезду: Грузия', scoring={'format_preference': 'remote_only',
        'salary_expectations': [{'amount': 120000, 'currency': 'RUB', 'period': 'month'}]})
    assert amount_for(profile, 'Вакансия. Зарплата: 200 000 ₽') == ''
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
    assert amount_for(Profile(letter_include_salary=True, salary_expectation=free), vacancy) == expected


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
    gen._call = Mock(return_value=reply_for(vacancy))
    result = getattr(gen, method)(vacancy, profile, cfg=Config())
    prompt = gen._call.call_args_list[0].args[1]
    assert expected in result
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
    assert text_gen._salary_line_amount(Profile(letter_include_salary=True), 'Зарплата: 200 000 ₽', '', True) == ''
    assert text_gen._salary_line_amount(Profile(letter_include_salary=True), 'Ищем рекрутера', '3000 USD', True) == ''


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
    assert NO_SALARY_RULE in render(method, include=False)
    assert 'от 1500 USD/мес' not in letter(method, include=False)
    assert 'от 1500 USD/мес' in letter(method)


@pytest.mark.parametrize('flag', [True, False])
def test_salary_stated_by_vacancy_always_no_rule(flag):
    profile = Profile(salary_expectation='от 1500 USD/мес', letter_include_salary=flag)
    assert amount_for(profile, 'Зарплата: 3000$') == ''


@pytest.mark.parametrize(('value', 'expected'), [
    (True, True), ('true', True), ('yes', True), ('on', True), (1, True),
    (False, False), ('false', False), ('no', False), (0, False), (None, False),
    ('maybe', False), ([], False), (5, False),
])
def test_salary_flag_parsing(value, expected):
    assert Profile(letter_include_salary=value).letter_include_salary is expected


def test_letter_profile_has_no_salary_expectation_at_all():
    """B101: ожиданий по з/п в промпте письма нет ни при каком флаге — строку с суммой ставит код."""
    from core.text_gen import render_profile, render_profile_for_letter
    for flag in (False, True):
        profile = Profile(name='Иван', headline='Рекрутёр', salary_expectation='от 1500 USD/мес', letter_include_salary=flag)
        assert 'зарплат' not in render_profile_for_letter(profile) and '1500' not in render_profile_for_letter(profile)
    assert 'Ожидания по зарплате: от 1500 USD/мес' in render_profile(profile)


def test_location_rule_has_no_salary_anchor():
    from core.text_gen import _format_location_rule
    kw = dict(location='Белград', scoring={'format_preference': 'remote_only'})
    for flag in (False, True):
        rule = _format_location_rule(Profile(letter_include_salary=flag, **kw), 'Ищем рекрутера')
        assert 'зарплаты' not in rule and rule.startswith('- Перед закрытием включи отдельной строкой: ')
