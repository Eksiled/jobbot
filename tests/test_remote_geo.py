import pytest

import core.remote_geo as geo
from core.config import Config, Profile
from core.relocation import vacancy_countries
from core.remote_geo import country_resolver, geo_eligible_profiles, geo_locked_out, remote_geo_lock
from core.scoring_v2 import validate_scoring_v2


def test_relocation_ready_ignores_non_string_known_countries():
    cfg = Config()
    cfg.scoring_v2.known_countries = ['Germany', ['Invalid']]
    profile = Profile(scoring={'relocation_ready': ['Germany']})

    assert 'DE' in geo.relocation_ready_codes(profile, cfg)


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
    assert geo_locked_out('Remote recruiter vacancy: +79990000000', None, Config()) is None


def test_profile_geography_without_inheritance():
    cfg = Config()
    base = Profile(scoring={
        'location_country': 'Armenia',
        'relocation_ready': ['Georgia', 'Cyprus', 'UAE', 'EU', 'Vietnam'],
    })
    child = Profile()
    assert geo_locked_out('Remote (EU only)', base, cfg) is None
    assert geo_locked_out('remote within Armenia', base, cfg) is None
    assert geo_locked_out('Remote within the UK', child, cfg) is None
    empty = Profile()
    assert geo_locked_out('Remote within the UK', empty, cfg) is None
    eligible, lock = geo_eligible_profiles({'base': base, 'child': child}, 'Remote within the UK', cfg)
    assert eligible == {'child': child}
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
    original = geo.remote_geo_requirements
    calls = []

    def count(*args, **kwargs):
        calls.append(1)
        return original(*args, **kwargs)

    monkeypatch.setattr(geo, 'remote_geo_requirements', count)
    geo_eligible_profiles(profiles, 'US only', Config())
    assert len(calls) == 1


def test_two_letter_aliases_remain_case_sensitive():
    countries = country_resolver(Config())
    assert remote_geo_lock('uk only', countries=countries) is None
    assert remote_geo_lock('us only', countries=countries) is None
    assert remote_geo_lock('UK only', countries=countries) == {'united kingdom'}


def test_citizenship_and_residence_are_distinct():
    cfg = Config()
    scoring = {'location_country': 'Armenia', 'relocation_ready': ['EU']}
    citizen = Profile(scoring=scoring, citizenship=['Россия'])
    unknown = Profile(scoring=scoring)
    text = 'Удалённо, только для граждан РФ'
    assert geo_locked_out(text, citizen, cfg) is None
    assert geo_locked_out(text, unknown, cfg) == {'russia'}
    assert geo_locked_out(text, unknown, cfg) == {'russia'}
    for text in ('Удалённо только из РФ', 'удалённо по России', 'проживать в России'):
        assert geo_locked_out(text, citizen, cfg) == {'russia'}
    assert geo_locked_out('EU citizens only', citizen, cfg) == {'eu'}
    assert geo_locked_out('Remote (EU only)', citizen, cfg) is None


def test_work_authorization_and_missing_geography():
    cfg = Config()
    us = Profile(citizenship=['United States'], scoring={'location_country': 'Armenia'})
    ru = Profile(citizenship=['Russia'], scoring={'location_country': 'Armenia'})
    assert geo_locked_out('Authorized to work in the US', us, cfg) is None
    assert geo_locked_out('Authorized to work in the US', ru, cfg) == {'united states'}
    no_location = Profile(citizenship=['Russia'])
    assert geo_locked_out('Authorized to work in the US', no_location, cfg) is None
    unknown_citizenship = Profile(scoring={'location_country': 'Armenia'})
    assert geo_locked_out('Authorized to work in the US', unknown_citizenship, cfg) == {
        'united states',
    }
    assert geo_locked_out('Remote within the US', no_location, cfg) is None


def test_requirement_kinds_and_citizenship_resolution():
    cfg = Config()
    countries = country_resolver(cfg)
    assert geo.remote_geo_requirements(
        'US citizenship required; remote within the US; authorized to work in the US',
        countries=countries,
    ) == {'united states': {'citizenship', 'residence', 'either'}}
    assert geo.remote_geo_requirements('гражданство РФ не требуется', countries=countries) is None
    for name in ('Россия', 'РФ', 'Russia', 'Russian Federation'):
        assert geo.candidate_citizenship(Profile(citizenship=[name]), cfg) == {'russia'}
    assert 'germany' in geo.candidate_citizenship(Profile(citizenship=['EU']), cfg)
    assert Profile(citizenship=['Russia', 1]).citizenship == ['Russia']
    assert Profile(citizenship='Russia').citizenship == []


@pytest.mark.parametrize(('canonical', 'russian', 'requirement', 'other_requirement'), [
    ('Russia', 'Россия', 'только для граждан РФ', 'US citizens only'),
    ('United States', 'США', 'US citizens only', 'только для граждан РФ'),
    ('Serbia', 'Сербия', 'US citizens only', 'только для граждан РФ'),
])
def test_citizenship_questionnaire_aliases_match_canonical(canonical, russian, requirement, other_requirement):
    cfg = Config()
    profiles = [Profile(citizenship=[name], scoring={'location_country': 'Armenia'})
                for name in (canonical, russian)]
    assert geo.candidate_citizenship(profiles[0], cfg) == geo.candidate_citizenship(profiles[1], cfg)
    assert geo.candidate_citizenship(profiles[0], cfg) is not None
    for text in (requirement, other_requirement):
        assert geo.remote_geo_requirements(text, countries=country_resolver(cfg))
        assert geo_locked_out(text, profiles[0], cfg) == geo_locked_out(text, profiles[1], cfg)
        assert geo.geo_confirmed_eligible(text, profiles[0], cfg) == geo.geo_confirmed_eligible(text, profiles[1], cfg)


def test_custom_questionnaire_alias_is_profile_only():
    cfg = Config(onboard_form={'country_aliases': {'Моя страна': 'Serbia'}})
    profile = Profile(citizenship=['МОЯ СТРАНА'])
    assert geo.candidate_citizenship(profile, cfg) == {'serbia'}
    assert 'Моя страна' not in country_resolver(cfg)


def test_russian_kind_pairing_and_residence_participle():
    cfg = Config()
    countries = country_resolver(cfg)
    assert geo.remote_geo_requirements('только для резидентов РФ', countries=countries) == {
        'russia': {'residence'},
    }
    text = 'Только для граждан России, проживающих в РФ'
    assert geo.remote_geo_requirements(text, countries=countries) == {
        'russia': {'citizenship', 'residence'},
    }
    profile = Profile(citizenship=['Russia'], scoring={'location_country': 'Armenia'})
    assert geo_locked_out(text, profile, cfg) == {'russia'}


@pytest.mark.parametrize('text', ['Recruiter, Remote (Russia)', 'Remote (Russia only)'])
def test_parenthesized_remote_accepts_citizenship_or_residence(text):
    cfg = Config()
    citizen = Profile(citizenship=['Россия'], scoring={'location_country': 'Armenia'})
    noncitizen = Profile(scoring={'location_country': 'Armenia'})
    assert geo_locked_out(text, citizen, cfg) is None
    assert geo_locked_out(text, noncitizen, cfg) == {'russia'}
    assert geo_locked_out('Remote (USA)', citizen, cfg) == {'united states'}
    assert geo_locked_out('удалённо из РФ', citizen, cfg) == {'russia'}
    relocating = Profile(scoring={'location_country': 'Armenia', 'relocation_ready': ['Cyprus']})
    assert geo_locked_out('Remote (Cyprus)', relocating, cfg) is None


def test_parenthesized_remote_group_accepts_citizenship():
    cfg = Config()
    profile = Profile(citizenship=['Germany'], scoring={'location_country': 'Armenia'})
    assert geo_locked_out('Remote (EU)', profile, cfg) is None


@pytest.mark.parametrize(('text', 'expected'), [
    ('только для проживающих в РФ', {'russia': {'residence'}}),
    ('Только для граждан России, проживающих в РФ', {'russia': {'citizenship', 'residence'}}),
    ('Для кандидатов, проживающих в РФ, — оформление по ТК, для остальных — контракт', None),
    ('Не обязательно проживающим в РФ', None),
    ('Только зарплата в долларах, проживающим в РФ предоставим технику', None),
    ('Только для граждан России, помощь проживающим в РФ', {'russia': {'citizenship'}}),
    ('Только для граждан России, проживающих в Сербии',
     {'russia': {'citizenship'}, 'serbia': {'residence'}}),
    ('если вы проживаете в России, поможем с техникой', None),
    ('не  требуется гражданство РФ', None),
    ('не\u00a0требуется гражданство РФ', None),
    ('не\u202fтребуется гражданство РФ', None),
    ('только для граждан России. проживающих в РФ', {'russia': {'citizenship'}}),
])
def test_residence_requirement_context_and_whitespace(text, expected):
    assert geo.remote_geo_requirements(text, countries=country_resolver(Config())) == expected


@pytest.mark.parametrize('citizenship', [
    'Российская Федерация', 'Российской Федерации', 'Russian', 'RF',
])
def test_citizenship_aliases(citizenship):
    cfg = Config()
    profile = Profile(citizenship=[citizenship], scoring={'location_country': 'Armenia'})
    assert geo.candidate_citizenship(profile, cfg) == {'russia'}
    assert geo_locked_out('только для граждан РФ', profile, cfg) is None
    assert 'RU' not in vacancy_countries('Russian speaking')


def test_casefold_resolver_cache_tracks_resolver_content():
    cfg = Config()
    first = geo._casefold_resolver(cfg)
    assert geo._casefold_resolver(cfg) is first
    cfg.scoring_v2.country_aliases['Testland'] = 'canada'
    updated = geo._casefold_resolver(cfg)
    assert updated is not first
    assert updated['testland'] == 'canada'


@pytest.mark.parametrize('text', [
    'не требуется гражданство РФ', 'не обязательно гражданство РФ',
    'не необходимо гражданство РФ', 'не нужно гражданство РФ', 'необязательно гражданство РФ',
])
def test_negated_reversed_citizenship(text):
    assert geo.remote_geo_requirements(text, countries=country_resolver(Config())) is None


def test_unresolved_citizenship_falls_back_and_warns_once(caplog, monkeypatch):
    monkeypatch.setattr(geo, '_warned_citizenship', set())
    cfg = Config()
    profile = Profile(citizenship=['Russia', 'Deutschland'],
                      scoring={'location_country': 'Armenia', 'relocation_ready': ['EU']})
    for _ in range(2):
        assert geo_locked_out('EU citizens only', profile, cfg) is None
    assert sum('Deutschland' in record.message for record in caplog.records) == 1


@pytest.mark.parametrize('text', [
    'требуется гражданство РФ', 'обязательно гражданство РФ', 'нужно гражданство РФ',
    'гражданство РФ обязательно', 'гражданство РФ требуется', 'гражданство РФ обязательное',
])
def test_russian_citizenship_requirements(text):
    assert geo.remote_geo_requirements(text, countries=country_resolver(Config())) == {
        'russia': {'citizenship'},
    }


def test_bare_for_citizens_is_not_a_requirement():
    assert remote_geo_lock('для граждан РФ', countries=country_resolver(Config())) is None


def test_multiple_kinds_must_all_match():
    cfg = Config()
    profile = Profile(citizenship=['Russia'], scoring={'location_country': 'Germany'})
    text = 'EU citizens only; Remote (EU)'
    assert geo_locked_out(text, profile, cfg) == {'eu'}


def test_default_region_groups_validate():
    cfg = Config()
    assert validate_scoring_v2(cfg, {}) == []
    known = set(cfg.scoring_v2.known_countries)
    assert all(set(members) <= known for members in cfg.scoring_v2.country_groups.values())


@pytest.mark.parametrize('text', ['LATAM only', 'Remote (LATAM)', 'Latin America only'])
def test_latam_group(text):
    cfg = Config()
    assert remote_geo_lock(text, countries=country_resolver(cfg)) == {'latam'}
    armenia = Profile(scoring={'location_country': 'Armenia', 'relocation_ready': ['EU']})
    brazil = Profile(scoring={'location_country': 'Brazil'})
    assert geo_locked_out(text, armenia, cfg) == {'latam'}
    assert geo_locked_out(text, brazil, cfg) is None


@pytest.mark.parametrize(('text', 'country', 'group'), [
    ('Remote (Asia-Pacific)', 'Japan', 'apac'),
    ('Middle East and North Africa only', 'UAE', 'mena'),
])
def test_other_region_groups(text, country, group):
    cfg = Config()
    profile = Profile(scoring={'location_country': country})
    assert remote_geo_lock(text, countries=country_resolver(cfg)) == {group}
    assert geo_locked_out(text, profile, cfg) is None


def test_citizenship_aliases_cached_per_config(monkeypatch):
    monkeypatch.setattr(geo, '_citizenship_alias_source', None)
    monkeypatch.setattr(geo, '_citizenship_alias_value', {})
    cfg = Config()
    first = geo._citizenship_aliases(cfg)
    assert geo._citizenship_aliases(cfg) is first
    assert geo.candidate_citizenship(Profile(citizenship=['Сербия']), cfg) == {'serbia'}
    assert geo._citizenship_aliases(cfg) is first
    other = Config()
    other.onboard_form.country_aliases = {'Тестландия': 'Serbia'}
    rebuilt = geo._citizenship_aliases(other)
    assert rebuilt is not first and rebuilt == {'тестландия': 'serbia'}
    assert geo.candidate_citizenship(Profile(citizenship=['Тестландия']), other) == {'serbia'}
