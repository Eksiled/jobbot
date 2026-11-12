from types import SimpleNamespace

import pytest

from core.language_req import (
    apply_language_cap,
    candidate_languages,
    missing_languages,
    required_languages,
)


@pytest.mark.parametrize(('text', 'expected'), [
    ('Fluent German is required. Office in Munich', {'de'}),
    ('German is a plus', set()),
    ('nice to have German', set()),
    ('знание немецкого языка обязательно', {'de'}),
    ('Deutschkenntnisse', {'de'}),
    ('germane; Germany office', set()),
    ('must speak French', {'fr'}),
    ('English-speaking role', {'en'}),
    ('fluent German', set()),
])
def test_required_languages(text, expected):
    assert required_languages(text) == expected


def test_candidate_inheritance_and_unknown():
    base = SimpleNamespace(languages=['English — C1', 'Russian (native)', 'German A2'])
    empty = SimpleNamespace(languages=[])
    assert candidate_languages(empty, base) == {'en', 'ru'}
    assert missing_languages('English required', empty, base) == set()
    assert missing_languages('German required', empty, base) == {'de'}
    assert candidate_languages(empty, empty) is None
    assert missing_languages('German required', empty, empty) == set()


def test_unrecognised_entries_are_unknown_but_beginner_languages_are_known():
    unknown = SimpleNamespace(languages=['B2', 'родной'])
    beginners = SimpleNamespace(languages=['German A1', 'English A2'])

    assert candidate_languages(unknown) is None
    assert missing_languages('German is required', unknown) == set()
    assert candidate_languages(beginners) == set()
    assert missing_languages('German is required', beginners) == {'de'}


def test_cap_copies_and_preserves_raw_score():
    scores = {'a': {'score': 80, 'reason': 'match'}, 'b': {'score': 20, 'reason': ''}}
    capped = apply_language_cap(scores, {'a': {'de', 'fr'}, 'b': {'de'}}, 30)
    assert capped['a'] == {'score': 30, 'raw_score': 80,
                           'reason': 'match; ⚠️ нужен немецкий, французский'}
    assert capped['b'] == scores['b']
    assert scores['a']['score'] == 80
    assert capped['a'] is not scores['a']
