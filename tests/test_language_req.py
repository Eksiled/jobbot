from types import SimpleNamespace

import pytest

from core.language_req import (
    apply_language_cap,
    candidate_languages,
    capped_analysis,
    language_gate_score,
    missing_languages,
    required_languages,
)
from core.scoring import ProfileScores


@pytest.mark.parametrize(('text', 'expected'), [
    ('Fluent German is required. Office in Munich', {'de'}),
    ('German is a plus', set()),
    ('nice to have German', set()),
    ('знание немецкого языка обязательно', {'de'}),
    ('Обязателен немецкий язык', {'de'}),
    ('Необходим английский', set()),
    ('Требуется знание немецкого', {'de'}),
    ('не требуется знание немецкого', set()),
    ('не обязательно знание немецкого', set()),
    ('не обязателен немецкий', set()),
    ('не необходимо знание немецкого', set()),
    ('не нужно знание немецкого', set()),
    ('необязательно знание немецкого', set()),
    ('Обязателен немецкий — желательно', set()),
    ('Немецкий желателен', set()),
    ('Deutschkenntnisse', {'de'}),
    ('germane; Germany office', set()),
    ('must speak French', {'fr'}),
    ('English-speaking role', {'en'}),
    ('fluent German', set()),
    ('German required, Spanish is a plus', {'de'}),
    ('Fluent German is required and Spanish would be an advantage', {'de'}),
    ('take advantage of our German office', set()),
    ('U.S. clients. German required', {'de'}),
])
def test_required_languages(text, expected):
    assert required_languages(text) == expected


@pytest.mark.parametrize(('text', 'expected'), [
    ('Обязателен немецкий язык', {'de'}),
    ('Требуется знание немецкого', {'de'}),
    ('Необходим уровень английского B2', {'en'}),
    ('Обязательно немецкое гражданство или ВНЖ', set()),
    ('Требуется испанский NIE', set()),
    ('Необходимо русское гражданство', set()),
    ('не\u00a0требуется знание немецкого', set()),
    ('не\tтребуется знание немецкого', set()),
    ('Обязателен\u00a0немецкий язык', {'de'}),
    ('Обязателен\nнемецкий язык', set()),
])
def test_russian_requirement_context_and_whitespace(text, expected):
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


def test_cap_selects_new_winner_and_its_analysis():
    profiles = {
        'a': SimpleNamespace(languages=['English C1']),
        'b': SimpleNamespace(languages=['German C1']),
    }
    scores = {'a': {'score': 90, 'reason': 'A'}, 'b': {'score': 40, 'reason': 'B'}}
    result = ProfileScores(scores, 'a', 90, 'A')
    result, info = capped_analysis(
        result, 'German required', profiles, profiles['a'], 30,
        {'a': {'summary': 'A'}, 'b': {'summary': 'B'}},
    )
    assert result.best_key == 'b'
    assert info['summary'] == 'B'
    assert info['score'] == 40
    assert language_gate_score(scores, result.scores, 90, 40) == 40


def test_non_language_caps_do_not_change_gate():
    raw = {'a': {'score': 80}, 'b': {'score': 76}}
    assert language_gate_score(raw, raw, 80, 20) == 80


def test_remote_position_comma_keeps_required_language():
    text = 'Remote position in Berlin (German required), English preferred'
    assert required_languages(text) == {'de'}


@pytest.mark.parametrize('analyses, expected', [
    ({'a': {'summary': 'original'}}, 'original'),
    ({}, None),
])
def test_missing_new_winner_analysis_falls_back_with_warning(analyses, expected, caplog):
    profiles = {
        'a': SimpleNamespace(languages=['English C1']),
        'b': SimpleNamespace(languages=['German C1']),
    }
    scores = {'a': {'score': 90, 'reason': 'A'}, 'b': {'score': 40, 'reason': 'B'}}
    result, info = capped_analysis(
        ProfileScores(scores, 'a', 90, 'A'), 'German required', profiles,
        profiles['a'], 30, analyses,
    )
    assert result.best_key == 'b'
    assert info.get('summary') == expected
    assert info['score'] == 40
    assert 'Missing analysis for capped winner' in caplog.text
