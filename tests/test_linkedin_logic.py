from datetime import UTC, datetime, timedelta, timezone

import pytest

from core.config import Profile
from core.relocation import work_format, work_format_signals
from part_linkedin.logic import (
    backoff_hours_for,
    default_queries,
    effective_posted_within,
    format_card,
    is_challenge_page,
    is_stale_pending,
    last_pass_due,
    parse_detail,
    parse_search,
    query_plan,
    rotation_cycle_hours,
    work_format_of,
)


def test_backoff_steps_and_validation():
    from pydantic import ValidationError

    from core.config import LinkedInCfg

    assert [backoff_hours_for(n, [2, 4, 8]) for n in (1, 2, 3, 4)] == [2, 4, 8, 8]
    for steps in ([], [0], [-1], [float('nan')]):
        with pytest.raises(ValidationError):
            LinkedInCfg(backoff_steps_hours=steps)
    assert LinkedInCfg(backoff_hours=10).backoff_steps_hours == [2, 4, 8]


def test_last_pass_due():
    now = datetime(2026, 1, 10, tzinfo=UTC)
    assert last_pass_due(None, now, 2) == ('absent', 0)
    assert last_pass_due('', now, 2) == ('absent', 0)
    assert last_pass_due('invalid', now, 2) == ('invalid', 0)
    assert last_pass_due((now - timedelta(hours=3)).isoformat(), now, 2) == ('ok', 0)
    assert last_pass_due((now - timedelta(hours=1)).isoformat(), now, 2) == ('ok', 3600)
    assert last_pass_due((now + timedelta(seconds=60)).isoformat(), now, 2) == ('ok', 7200)
    assert last_pass_due((now + timedelta(seconds=61)).isoformat(), now, 2) == ('future', 7200)
    assert last_pass_due('2099-01-01T00:00:00Z', now, 2) == ('future', 7200)


def test_effective_posted_within():
    assert effective_posted_within(None, 3) == 'r259200'
    assert effective_posted_within('', 0.00001) == 'r1'
    assert effective_posted_within('r604800', 3) == 'r604800'


def test_linkedin_stale_default():
    from pathlib import Path

    import yaml

    from core.config import LinkedInCfg

    assert LinkedInCfg().pending_stale_days == 3
    assert yaml.safe_load((Path(__file__).resolve().parents[1] / 'config/config.yaml').read_text(encoding='utf-8'))['linkedin']['pending_stale_days'] == 3


def test_date_only_stale_uses_calendar_days():
    assert not is_stale_pending('2026-11-16', None, datetime(2026, 11, 19, 23, tzinfo=UTC), 3)
    assert is_stale_pending('2026-11-16', None, datetime(2026, 11, 20, 0, 30, tzinfo=UTC), 3)
    assert is_stale_pending('2026-11-16T00:00:00Z', None, datetime(2026, 11, 19, 23, tzinfo=UTC), 3)
    now = datetime(2026, 11, 19, 21, tzinfo=UTC)
    assert is_stale_pending('2026-11-16', None, now, 3, timezone(timedelta(hours=4)))
    assert not is_stale_pending('2026-11-16', None, now, 3, UTC)


def test_stale_pending_date_fallback_and_boundary():
    now = datetime(2026, 1, 10, tzinfo=UTC)
    old = (now - timedelta(days=8)).isoformat()
    boundary = (now - timedelta(days=7)).isoformat()
    assert is_stale_pending(old, now.isoformat(), now, 7)
    assert is_stale_pending('invalid', old, now, 7)
    assert not is_stale_pending(boundary, old, now, 7)
    assert not is_stale_pending('invalid', 'invalid', now, 7)


def test_profile_locations_inherit_map_and_deduplicate():
    from core.config import LinkedInCfg
    from part_linkedin.logic import profile_locations
    profiles = {
        'base': Profile(scoring={'relocation_ready': ['EU', 'UAE'], 'location_country': 'Georgia'}),
        'child': Profile(scoring={'relocation_ready': ['eu', 'Serbia'], 'location_country': 'georgia'}),
    }
    assert profile_locations(profiles, LinkedInCfg().location_names) == [
        'European Union', 'United Arab Emirates', 'Tbilisi, Georgia', 'Serbia',
    ]


def test_default_location_names_maps_armenia():
    from core.config import LinkedInCfg
    assert LinkedInCfg().location_names['Armenia'] == 'Yerevan, Armenia'


def test_remote_anywhere_signals():
    from part_linkedin.logic import remote_anywhere
    for text in ('remote anywhere', 'work from anywhere', 'fully remote worldwide',
                 'anywhere in the world', 'location: worldwide', 'global remote'):
        assert remote_anywhere(text)
    for text in ('remote within Colombia', 'anywhere in Spain', 'remote (US only)'):
        assert not remote_anywhere(text)


def test_country_matching_uses_boundaries_and_groups():
    from core.config import Config
    from core.remote_geo import country_resolver
    from part_linkedin.logic import location_in_profile_countries, profile_country_set
    profiles = {'base': Profile(scoring={'relocation_ready': ['EU']})}
    cfg = Config()
    allowed, resolver = profile_country_set(profiles, cfg), country_resolver(cfg)
    assert location_in_profile_countries('Paris, France', allowed, resolver) is True
    assert location_in_profile_countries('Bogota, Colombia', allowed, resolver) is False
    assert location_in_profile_countries('Francestown', allowed, resolver) is None
    assert location_in_profile_countries('', allowed, resolver) is None
    assert location_in_profile_countries('Remote - join us, Cyprus', allowed, resolver) is True
    assert location_in_profile_countries('Remote - join us', allowed, resolver) is None
    assert location_in_profile_countries('Atlanta, GA, US', allowed, resolver) is False


def test_country_matching_uses_country_segment_and_us_override():
    from core.config import Config
    from core.remote_geo import country_resolver
    from part_linkedin.logic import location_in_profile_countries, profile_country_set
    georgia = {'base': Profile(scoring={'location_country': 'Georgia'})}
    eu = {'base': Profile(scoring={'relocation_ready': ['EU']})}
    cfg = Config()
    resolver = country_resolver(cfg)
    georgia_allowed = profile_country_set(georgia, cfg)
    eu_allowed = profile_country_set(eu, cfg)
    assert location_in_profile_countries('Atlanta, Georgia, United States', georgia_allowed, resolver) is False
    assert location_in_profile_countries('United States, Georgia', georgia_allowed, resolver) is False
    assert location_in_profile_countries('Tbilisi, Georgia', georgia_allowed, resolver) is True
    assert location_in_profile_countries('Paris, Île-de-France, France', eu_allowed, resolver) is True
    assert location_in_profile_countries('Paris, Texas', eu_allowed, resolver) is None


def test_single_segment_location_matches_longest_alias():
    from core.config import Config
    from core.remote_geo import country_resolver
    from part_linkedin.logic import location_country

    resolver = country_resolver(Config())
    assert location_country('Greater Hamburg Area', resolver) == resolver['Germany']
    assert location_country('Hanoi Capital Region', resolver) is None
    assert location_country('Paris, Texas', resolver) is None
    assert location_country('Greater New York Area', {'York': 'short', 'New York': 'long'}) == 'long'


def test_expand_countries_expands_configured_groups():
    from core.config import Config
    from core.remote_geo import country_resolver, expand_countries

    cfg = Config()
    resolver = country_resolver(cfg)
    assert resolver['France'] in expand_countries({resolver['EU']}, cfg)


@pytest.mark.parametrize(('text', 'expected'), [
    ('remote anywhere in Spain', False),
    ('work from anywhere in the US', False),
    ('work from anywhere in the EU', False),
    ('work from anywhere in LATAM', False),
    ('remote anywhere within Europe', False),
    ('work from anywhere across Europe', False),
    ('anywhere in the world', True),
    ('work from anywhere.', True),
    ('work from anywhere', True),
    ('work from anywhere (worldwide)', True),
])
def test_remote_anywhere_qualified(text, expected):
    from part_linkedin.logic import remote_anywhere
    assert bool(remote_anywhere(text)) is expected


def test_rotation_cycle_counts_whole_pairs_per_pass():
    assert rotation_cycle_hours(3, 4, 6, 2) == 6
    assert rotation_cycle_hours(2, 4, 2, 2) == 4
    assert rotation_cycle_hours(0, 4, 6, 2) == 0


def test_guest_cards_and_detail():
    html = '''<li><div data-entity-urn="urn:li:jobPosting:123"><h3 class="base-search-card__title">Recruiter</h3><h4 class="base-search-card__subtitle"><a href="/company/acme">Acme &amp; Co</a></h4><span class="job-search-card__location">Remote</span><time datetime="2026-11-12"></time><span class="job-search-card__salary-info">$100</span></div></li><li><div data-entity-urn="urn:li:jobPosting:456"><h3 class="base-search-card__title">Engineer</h3></div></li><li><div data-entity-urn="urn:li:jobPosting:789"></div></li>'''
    cards = parse_search(html)
    assert [v.linkedin_id for v in cards] == ['123', '456']
    assert cards[0].company == 'Acme & Co'
    assert cards[0].company_slug == 'acme'
    assert work_format_of(cards[0], '') == 'remote'
    detail = parse_detail('''<div class="show-more-less-html__markup"><p>First<br>Second</p><li>Third</li></div><span class="compensation__salary">$100</span><h3 class="description__job-criteria-subheader">Level</h3><span class="description__job-criteria-text">Senior</span>''')
    assert detail.description == 'First\nSecond\nThird'
    assert detail.criteria == {'Level': 'Senior'}
    assert detail.salary == '$100'
    assert is_challenge_page('<meta http-equiv="refresh" content="0;url=https://www.linkedin.com/">')
    card = format_card(cards[0], {'score': 80, 'reason': 'x' * 4000}, unclear_format=True, dup_status='HH (статус: applied)', v2_score=90)
    assert '🧪 v2: 90%' in card and len(card) <= 3500 and card.endswith(cards[0].url)


def test_profile_inheritance_and_queries():
    base = Profile(target_roles=['Recruiter'], scoring={'format_preference': 'remote_only'})
    child = Profile(target_roles=['recruiter', 'HR'])
    profiles = {'base': base, 'child': child}
    assert default_queries(profiles) == ['Recruiter', 'HR']
    assert query_plan(['a', 'b'], ['x', 'y']) == [('a', 'x'), ('a', 'y'), ('b', 'x'), ('b', 'y')]


def test_work_format_prioritizes_card_and_handles_conflicting_description():
    vac = parse_search('<li data-entity-urn="urn:li:jobPosting:1"><h3 class="base-search-card__title">Recruiter</h3></li>')[0]
    assert work_format_of(vac, 'Hybrid role in Berlin; manage a remote team') == 'unclear'
    assert work_format_of(vac, 'Hybrid role in Berlin') == 'hybrid'
    assert work_format_of(vac, 'Remote; office optional') == 'remote'
    vac.title = 'Senior Recruiter (Remote, Santiago)'
    assert work_format_of(vac, 'Hybrid role') == 'remote'
    vac.title = 'Recruiter'
    vac.location = 'On-site'
    assert work_format_of(vac, 'Remote team') == 'onsite'


def test_description_remote_and_onsite_is_unclear():
    vac = parse_search(
        '<li data-entity-urn="urn:li:jobPosting:1">'
        '<h3 class="base-search-card__title">Recruiter</h3></li>'
    )[0]

    assert work_format_of(vac, 'Remote role with on-site work') == 'unclear'


def test_relocation_work_format_keeps_precedence_and_office_exclusions():
    assert work_format('Hybrid role; remote team') == 'remote'
    assert work_format('Hybrid role; on-site') == 'hybrid'
    assert work_format('Microsoft Office: Word') == 'unclear'
    assert work_format('office optional') == 'unclear'
    assert work_format('office optional; on-site') == 'onsite'
    assert work_format_signals('Hybrid role; remote team; office optional') == {'hybrid', 'remote'}


def test_salary_fallback_and_search_window_parser():
    from part_linkedin.logic import parse_posted_within

    vac = parse_search('<li data-entity-urn="urn:li:jobPosting:1"><h3 class="base-search-card__title">Role</h3></li>')[0]
    info = {'salary': 'estimated'}
    assert 'detail' in format_card(vac, info, unclear_format=False, dup_status=None, detail_salary='detail')
    vac.salary = 'search'
    assert 'з/п: search' in format_card(vac, info, unclear_format=False, dup_status=None, detail_salary='detail')
    vac.salary = ''
    assert 'з/п: estimated' in format_card(vac, info, unclear_format=False, dup_status=None)
    assert parse_posted_within('r604800') == 604800
    assert parse_posted_within('604800') is None
