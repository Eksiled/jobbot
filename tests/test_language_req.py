from types import SimpleNamespace

import pytest

from core.language_req import (
    apply_language_cap,
    candidate_languages,
    cap_profiles,
    capped_analysis,
    language_gate_score,
    merge_required,
    missing_languages,
    required_for,
    required_languages,
)
from core.scoring import ProfileScores


def test_merge_required_ignores_invalid_analyses():
    text_required = {'de'}
    analyses = [None, {}, {'required_languages': 'es'},
                {'required_languages': ['fr', 1]},
                {'required_languages': ['ES', 'en', 'unknown', 'es']}]
    assert merge_required(text_required, analyses, 'Spanish and English') == {'de', 'es', 'en'}
    assert text_required == {'de'}


def test_required_for_combines_text_and_supported_analyses():
    text = 'German required. Spanish is a plus.'
    analyses = iter([{'required_languages': ['es', 'fr']}, None])
    assert required_for(text, analyses) == {'de', 'es'}


def test_llm_english_requirement_does_not_cap_english_speaker():
    required = merge_required(set(), [{'required_languages': ['en']}], 'English required')
    profile = SimpleNamespace(languages=['English C1', 'Russian native'])
    scores = {'a': {'score': 90, 'reason': 'ok'}}
    assert cap_profiles(scores, required, {'a': profile}, profile, 30) == scores


@pytest.mark.parametrize(('text', 'expected'), [
    ('A vacancy without that language', set()),
    ('Spanish (nice to have)', {'es'}),
    ('Hispanish is not an alias', set()),
    (None, set()),
])
def test_merge_required_needs_language_evidence(text, expected):
    assert merge_required(set(), [{'required_languages': ['es']}], text) == expected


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
    ('fluent German', {'de'}),
    ('German required, Spanish is a plus', {'de'}),
    ('Fluent German is required and Spanish would be an advantage', {'de'}),
    ('take advantage of our German office', set()),
    ('U.S. clients. German required', {'de'}),
])
def test_required_languages(text, expected):
    assert required_languages(text) == expected


@pytest.mark.parametrize('text', [
    'fluent in Spanish', 'fluency in Spanish', 'fluent Spanish', 'Spanish fluency',
    'proficient in Spanish', 'proficiency in Spanish', 'Spanish proficiency',
    'native Spanish', 'Spanish (native)', 'Spanish fluent', 'Spanish (C1)',
    'Spanish: C2', 'Spanish — B2', 'advanced Spanish',
    'strong Spanish (written and spoken)', 'excellent Spanish',
    'business-level Spanish', 'working proficiency in Spanish',
    'свободный испанский', 'свободное владение испанским', 'испанский — свободно',
    'испанский на уровне B2', 'испанский на уровне C1',
    'владение испанским языком (B2+)',
])
def test_explicit_proficiency_requires_language(text):
    assert required_languages(text) == {'es'}


@pytest.mark.parametrize('text', [
    'Fluent in English and Spanish, 8+ years of executive search',
    'bilingual in English and Spanish', 'bilingual (English/Spanish)',
    'bilingual English/Spanish', 'bilingual English-Spanish',
    'English and Spanish bilingual',
])
def test_multiple_required_languages(text):
    assert required_languages(text) == {'en', 'es'}


@pytest.mark.parametrize(('text', 'expected'), [
    ('native English speakers team', set()),
    ('excellent German cars', set()),
    ('strong Spanish market', set()),
    ('native English speaker', set()),
    ('native English speakers required', {'en'}),
    ('excellent German skills', {'de'}),
    ('advanced Spanish language', {'es'}),
    ('strong English communication', {'en'}),
    ('business-level Spanish is a must', {'es'}),
    ('excellent English and Spanish', {'en', 'es'}),
])
def test_adjective_cues_require_language_context(text, expected):
    assert required_languages(text) == expected


@pytest.mark.parametrize(('text', 'expected'), [
    ('English required with basic Excel', {'en'}),
    ('Fluent Spanish with basic Excel', {'es'}),
    ('basic Spanish', set()),
    ('Spanish A2', set()),
    ('испанский — начальный', set()),
    ('English and Spanish bilingual with Spanish A2', {'en'}),
])
def test_beginner_level_is_attached_to_its_language(text, expected):
    assert required_languages(text) == expected


@pytest.mark.parametrize('text', [
    'Fluent Spanish is not required', 'Spanish not necessary',
    'no need for Spanish', 'испанский не требуется',
    'не обязательно знание испанского',
])
def test_negated_language_requirements(text):
    assert required_languages(text) == set()


@pytest.mark.parametrize('negated', [
    'English is not required', 'English not necessary', 'English not needed',
    'English not essential', 'English not mandatory', 'English not a must',
    'no need for English', 'no need to speak English', 'no need to know English',
    'English optional', 'английский не требуется', 'английский не обязателен',
    'не обязательно знание английского', 'не требуется знание английского',
    'не обязателен английский', 'не необходимо знание английского',
    'не нужно знание английского', 'необязательно знание английского',
])
def test_negation_applies_only_to_attached_language(negated):
    assert required_languages(negated) == set()
    assert required_languages(f'Fluent Spanish required while {negated}') == {'es'}
    assert required_languages(f'{negated} while fluent Spanish required') == {'es'}


def test_negated_mention_does_not_cancel_separate_positive_mention():
    assert required_languages('English is not required while fluent English is required') == {'en'}


@pytest.mark.parametrize('text', [
    'Fluent in English and Spanish and French',
    'English, Spanish and French bilingual',
    'bilingual in English, Spanish and French',
])
def test_three_language_lists(text):
    assert required_languages(text) == {'en', 'es', 'fr'}


@pytest.mark.parametrize('text', [
    'fluent in Spanish preferred', 'Spanish fluency is a plus',
    'bilingual English and Spanish is nice to have', 'Spanish B2 желательно',
    'Spanish speakers are welcome', 'native Spanish speakers are welcome',
    'fluent Spanish A2', 'Spanish basic proficiency', 'Spanish: A1',
    'English-speaking team', 'international team speaking many languages',
    'translate from Spanish', 'excellent Spanish-language product',
])
def test_proficiency_optional_beginner_and_non_requirements(text):
    assert required_languages(text) == set()


def test_cap_profiles_for_fluent_english_and_spanish():
    profile = SimpleNamespace(languages=['English C1', 'Russian native'])
    scores = {'a': {'score': 62, 'reason': 'match'}}
    capped = cap_profiles(scores, 'Fluent in English and Spanish, 8+ years of executive search',
                          {'a': profile}, profile, 30)
    assert capped['a']['score'] == 30
    assert capped['a']['raw_score'] == 62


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
