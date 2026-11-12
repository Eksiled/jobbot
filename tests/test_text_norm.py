import pytest

from core.text_norm import normalize_typography, split_clauses


@pytest.mark.parametrize(('source', 'expected'), [
    ('ё Ё', 'е Е'), ('A — B', 'A - B'), ('крипто–продукт', 'крипто-продукт'),
    ('«слово»', '"слово"'), ('→⟶⇒➝➔', '/////'), ('one; two', 'one, two'),
])
def test_typography_replacements(source, expected):
    assert normalize_typography(source) == expected


def test_preserves_paragraphs_and_contacts_and_is_idempotent():
    source = 'Привет, @user_name!\n\n«Связь»: t.me/user_name — ещё; да → нет'
    result = normalize_typography(source)
    assert result == 'Привет, @user_name!\n\n"Связь": t.me/user_name - еще, да / нет'
    assert normalize_typography(result) == result


@pytest.mark.parametrize(
    'text',
    [
        'U.S. Citizenship Required',
        'U.K. Only',
        'U.S.A. Citizenship Required',
        'U.S. citizenship required',
    ],
)
def test_dotted_country_abbreviations_stay_in_one_clause(text):
    assert split_clauses(text) == [text]


def test_remote_position_comma_splits_clauses():
    assert split_clauses('remote position in Ontario, Canada') == [
        'remote position in Ontario',
        ' Canada',
    ]
