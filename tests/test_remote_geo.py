import pytest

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
        ('Our clients are in the U.S. No visa sponsorship.', None),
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
