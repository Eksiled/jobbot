import pytest

from core.repeat_rule import is_repeat, text_head

DESC = 'We are looking for a recruiter to join our people team and hire engineers across the region'


def rec(**kw):
    base = {'company': 'Salmon Group', 'company_slug': 'salmon-group', 'title': 'Business Analyst (People Tech)',
            'text_head': text_head(DESC, 60), 'date': '2026-11-15'}
    base.update(kw)
    return base


def test_same_vacancy_other_country_is_repeat():
    assert is_repeat(rec(), rec(date='2026-11-16', location='Yerevan')) is True


def test_title_word_boundary_not_substring():
    assert is_repeat(rec(title='Recruiter'), rec(title='Senior Recruiter')) is False
    assert is_repeat(rec(title='HR'), rec(title='HRBP')) is False


def test_other_position_same_company():
    assert is_repeat(rec(), rec(title='Talent Acquisition Lead')) is False


def test_other_company():
    assert is_repeat(rec(company_slug='acme', company='Acme'), rec()) is False


def test_different_description_same_title():
    other = text_head('Completely different duties: manage payroll, benefits, compliance filings and audits', 60)
    assert is_repeat(rec(), rec(text_head=other)) is False


def test_window_exceeded():
    assert is_repeat(rec(), rec(date='2026-11-23')) is False
    assert is_repeat(rec(), rec(date='2026-11-21')) is True
    assert is_repeat(rec(), rec(date='2026-11-23'), window_days=10) is True


@pytest.mark.parametrize('patch', [{'text_head': ''}, {'text_head': 'too short'}, {'date': None}, {'date': 'garbage'}])
def test_no_data_is_none_not_repeat(patch):
    assert is_repeat(rec(), rec(**patch)) is None


def test_missing_company_is_none():
    assert is_repeat(rec(company='', company_slug=''), rec()) is None


def test_different_title_wins_over_missing_data():
    assert is_repeat(rec(), rec(title='Other', text_head='', date=None)) is False


def test_text_head_limits_words():
    assert text_head('One, two; THREE ёлка', 3) == 'one two three'
    assert text_head(None, 5) == ''
