import pytest

import core.remote_geo as geo
from core.config import Config, Profile
from core.remote_geo import country_resolver, geo_eligible_profiles, geo_locked_out, remote_geo_lock


@pytest.mark.parametrize(
    ('text', 'expected'),
    [
        ('Fully remote within the UK', {'united kingdom'}),
        ('This role requires US citizenship', {'united states'}),
        ('Must be authorized to work in the United States', {'united states'}),
        ('Remote, India-based candidates only', {'india'}),
        ('US-based candidates only', {'united states'}),
        ('must be US-based', {'united states'}),
        ('only based in the US', {'united states'}),
        ('We are a US-based company hiring remotely worldwide', None),
        ('remote position in Ontario, Canada', {'canada'}),
        ('Remote (EU only)', {'eu'}),
        ('remote within Armenia', {'armenia'}),
        ('удалённо только из России', {'russia'}),
        ('только для резидентов Казахстана', {'kazakhstan'}),
        ('UK-only', {'united kingdom'}),
        ('must be based in Canada', {'canada'}),
        ('must reside in Canada', {'canada'}),
        ('must live in Canada', {'canada'}),
        ('must be located in Canada', {'canada'}),
        ('based in Canada required', {'canada'}),
        ('Canada work authorization', {'canada'}),
        ('US green card', {'united states'}),
        ('U.S. green card', {'united states'}),
        ('U.S.: no visa sponsorship', {'united states'}),
        ('Our clients are in the US. No visa sponsorship.', None),
        ('Our clients are in the U.S. No visa sponsorship.', {'united states'}),
        ('No visa sponsorship for the U.S. role', {'united states'}),
        ('Must be authorized to work in the U.S.', {'united states'}),
        ('right to work in the UK', {'united kingdom'}),
        ('eligible to work in the UK', {'united kingdom'}),
        ('Canada; no visa sponsorship', None),
        ('Canada: no visa sponsorship', {'canada'}),
        ('гражданство России обязательно', {'russia'}),
        ('проживать в Казахстане', {'kazakhstan'}),
        ('Remote, worldwide', None),
        ('Must have US time zone overlap', None),
        ('remote in US time zone', None),
        ('Clients in the US market', None),
        ('Help us only with recruiting', None),
        ('US time zone overlap; no visa sponsorship', None),
        ('CET working hours', None),
        ('часовой пояс МСК', None),
        ('из любой точки', None),
    ],
)
def test_explicit_restrictions(text, expected):
    assert remote_geo_lock(text, countries=country_resolver(Config())) == expected


def test_location_is_only_a_hint():
    countries = country_resolver(Config())
    assert remote_geo_lock('fully remote', 'United States', countries=countries) is None
    assert remote_geo_lock(
        'must be authorized to work in this country', 'Toronto, Ontario, Canada', countries=countries
    ) == {'canada'}


def test_no_lock_does_not_require_profile_geography():
    assert geo_locked_out('Remote recruiter vacancy: +79990000000', None, None, Config()) is None


def test_profile_geography_and_inheritance():
    cfg = Config()
    base = Profile(scoring={
        'location_country': 'Armenia',
        'relocation_ready': ['Georgia', 'Cyprus', 'UAE', 'EU', 'Vietnam'],
    })
    child = Profile()
    assert geo_locked_out('Remote (EU only)', base, base, cfg) is None
    assert geo_locked_out('remote within Armenia', base, base, cfg) is None
    assert geo_locked_out('Remote within the UK', child, base, cfg) == {'united kingdom'}
    empty = Profile()
    assert geo_locked_out('Remote within the UK', empty, empty, cfg) is None
    eligible, lock = geo_eligible_profiles({'base': base, 'child': child}, 'Remote within the UK', cfg)
    assert eligible == {}
    assert lock == {'united kingdom'}


@pytest.mark.parametrize('text', [
    'US citizenship is not required',
    'US citizenship not needed',
    'US citizenship not necessary',
    'No UK work authorization needed',
    'No US citizenship required',
    'US citizenship is not a requirement',
    'гражданство РФ не требуется',
    'гражданство России не обязательно',
    'гражданство России не обязательна',
    'гражданство России необязательно',
])
def test_negated_geo_requirements(text):
    countries = country_resolver(Config())
    assert geo._negates_geo(text, countries)
    assert remote_geo_lock(text, countries=countries) is None


def test_russian_geo_subject_without_country_alias():
    assert geo._negates_geo('гражданство не требуется', {})


def test_russian_federation_uses_shared_country_alias():
    countries = country_resolver(Config())
    assert countries['РФ'] == 'russia'
    assert geo._negates_geo('гражданство РФ не обязательно', countries)


def test_negation_and_sponsorship_are_clause_local():
    countries = country_resolver(Config())
    assert remote_geo_lock('US citizenship not required; UK only', countries=countries) == {
        'united kingdom',
    }
    assert remote_geo_lock('US: no visa sponsorship', countries=countries) == {'united states'}
    assert remote_geo_lock(
        'US citizenship not required; UK: no visa sponsorship', countries=countries,
    ) == {'united kingdom'}


@pytest.mark.parametrize('text', [
    'Remote within the UK only — no degree required',
    'Remote within the UK only — degree is not required',
    'Remote within the UK only — no degree required and no experience needed',
])
def test_unrelated_negation_preserves_geo_lock(text):
    assert remote_geo_lock(text, countries=country_resolver(Config())) == {'united kingdom'}


def test_sponsorship_is_not_a_geo_negation():
    assert not geo._negates_geo('US: no visa sponsorship', country_resolver(Config()))


@pytest.mark.parametrize('text', [
    'UK only — US citizenship not required',
    'UK only — no visa required',
    'UK only — no experience with US clients required',
    'UK only — No UK work authorization needed',
])
def test_negation_only_cancels_overlapping_locks(text):
    assert remote_geo_lock(text, countries=country_resolver(Config())) == {
        'united kingdom',
    }


@pytest.mark.parametrize('text', [
    'No UK work authorization needed',
    'US citizenship is not required',
    'гражданство РФ не требуется',
])
def test_negated_geo_lock_is_not_returned(text):
    assert remote_geo_lock(text, countries=country_resolver(Config())) is None


@pytest.mark.parametrize('text', [
    'быть резидентом не требуется',
    'наличие визы не требуется',
])
def test_inflected_russian_geo_requirement_negations(text):
    assert geo._negates_geo(text, {})


@pytest.mark.parametrize('text', [
    'псевдорезидентом не требуется',
    'телевизы не требуется',
    'no experience with US clients required',
])
def test_unrelated_words_and_country_mentions_are_not_geo_negations(text):
    assert not geo._negates_geo(text, country_resolver(Config()))


@pytest.mark.parametrize(
    ('text', 'expected'),
    [
        ('Remote position in Germany, English is not required', {'germany'}),
        ('remote position in Ontario, Canada', {'canada'}),
        ('remote position in Ontario, Canada preferred', None),
        ('US citizenship is not required: no visa sponsorship', None),
        ('No visa sponsorship for the US role', {'united states'}),
        ('U.S. Citizenship Required', {'united states'}),
        ('U.K. Only', {'united kingdom'}),
        ('U.S.A. Citizenship Required', {'united states'}),
    ],
)
def test_clause_boundary_geo_regressions(text, expected):
    assert remote_geo_lock(text, countries=country_resolver(Config())) == expected


@pytest.mark.parametrize('text', [
    'We help US citizens relocate to Europe; this role is fully remote worldwide',
    'US citizens help candidates; only remote worldwide',
    'US citizenship; required skills include recruiting',
])
def test_country_mentions_do_not_cross_clauses(text):
    assert remote_geo_lock(text, countries=country_resolver(Config())) is None


@pytest.mark.parametrize('text', [
    'must be a US citizen',
    'US citizen required',
    'US citizenship required',
    'US citizens only',
    'requires US citizenship',
])
def test_citizenship_requirements(text):
    assert remote_geo_lock(text, countries=country_resolver(Config())) == {'united states'}


def test_resolver_cache_rebuilds_after_config_change(monkeypatch):
    cfg = Config()
    monkeypatch.setattr(geo, '_resolver_key', None)
    monkeypatch.setattr(geo, '_resolver_value', None)
    builder = geo._build_country_resolver
    calls = []

    def count(config):
        calls.append(config)
        return builder(config)

    monkeypatch.setattr(geo, '_build_country_resolver', count)
    country_resolver(cfg)
    country_resolver(cfg)
    assert len(calls) == 1
    cfg.scoring_v2.country_aliases['testland'] = 'canada'
    assert country_resolver(cfg)['testland'] == 'canada'
    assert len(calls) == 2


def test_geo_lock_computed_once_for_multiple_profiles(monkeypatch):
    profiles = {'a': Profile(), 'b': Profile(), 'c': Profile()}
    original = geo.remote_geo_lock
    calls = []

    def count(*args, **kwargs):
        calls.append(1)
        return original(*args, **kwargs)

    monkeypatch.setattr(geo, 'remote_geo_lock', count)
    geo_eligible_profiles(profiles, 'US only', Config())
    assert len(calls) == 1


def test_two_letter_aliases_remain_case_sensitive():
    countries = country_resolver(Config())
    assert remote_geo_lock('uk only', countries=countries) is None
    assert remote_geo_lock('us only', countries=countries) is None
    assert remote_geo_lock('UK only', countries=countries) == {'united kingdom'}
