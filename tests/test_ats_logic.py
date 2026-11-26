from datetime import UTC, datetime, timedelta

from core.config import Config, Profile
from core.remote_geo import country_resolver
from part_ats import parse_ats_callback
from part_ats.logic import (
    format_card,
    is_fresh,
    location_verdict,
    parse_himalayas,
    parse_jobicy,
    title_gate,
)


def test_parsers_and_freshness():
    now = datetime.now(UTC)
    link = 'https://example.org/apply?x=1&y=2'
    him = parse_himalayas({'jobs': [{'guid': 'https://example.org/job', 'title': 'Engineer',
        'applicationLink': link, 'pubDate': str(int(now.timestamp())), 'locationRestrictions': [],
        'description': '<p>Hello <b>world</b></p>', 'minSalary': None}, {'guid': 'bad'}, None]})
    assert len(him) == 1 and him[0].url == link and him[0].locations == ()
    assert him[0].description == 'Hello world' and him[0].salary is None
    assert is_fresh(him[0], 1, now)
    job = parse_jobicy({'jobs': [{'id': 123, 'jobTitle': 'Engineer', 'url': link,
        'jobGeo': 'Poland,  UK', 'pubDate': '2026-11-26 07:46:05', 'jobDescription': '<p>Hi</p>'}]})[0]
    assert job.ext_id == '123' and job.locations == ('Poland', 'UK') and job.description == 'Hi'
    assert not is_fresh(job, 1, datetime(2026, 12, 1, tzinfo=UTC))
    job.posted_at = None
    assert is_fresh(job, 1, now + timedelta(days=100))


def test_title_gate_and_geo():
    cfg = Config()
    profiles = {'a': Profile(filter_keywords=['recruiter'], role_exclude=['senior'])}
    negation = cfg.tg_monitor.filter.negation
    assert title_gate('Recruiter', profiles, [], negation) == ('a',)
    assert not title_gate('Software Engineer', profiles, [], negation)
    assert not title_gate('Senior recruiter', profiles, [], negation)
    resolver = country_resolver(cfg)
    aliases, anywhere = cfg.ats.region_aliases, cfg.ats.anywhere_words
    def verdict(locations, allowed):
        return location_verdict(locations, allowed, resolver, aliases, anywhere, cfg)
    assert verdict((), {'poland'}) is True
    assert verdict(('Anywhere',), {'poland'}) is True
    assert verdict(('USA',), {'poland'}) is False
    assert verdict(('Europe',), {'poland'}) is True
    assert verdict(('Europe',), {'brazil'}) is False
    assert verdict(('Poland', 'UK'), {'poland'}) is True
    assert verdict(('Atlantis',), {'poland'}) is None
    assert verdict(('USA', 'Atlantis'), {'poland'}) is None


def test_card_attribution_and_callback():
    vac = parse_jobicy({'jobs': [{'id': 1, 'jobTitle': 'Role', 'url': 'https://example.org/job'}]})[0]
    card = format_card(vac, {'summary': 'x' * 5000}, geo_unknown=False, dup_status=None)
    assert len(card) <= 3500 and vac.url in card
    assert card.endswith('Источник: Jobicy (jobicy.com)')
    assert parse_ats_callback('atsdefer:23') == ('atsdefer', '23')
    assert parse_ats_callback('atsdefer:23oops') is None


def test_parsers_require_absolute_application_urls():
    for link in (None, '', '/relative', 'ftp://example.org/job', 'https://', 'https://bad host/job'):
        assert not parse_himalayas({'jobs': [{'guid': 'https://example.org/job', 'title': 'Role', 'applicationLink': link}]})
        assert not parse_jobicy({'jobs': [{'id': 1, 'jobTitle': 'Role', 'url': link}]})
    link = 'https://example.org/apply?a=1&b=2'
    assert parse_himalayas({'jobs': [{'guid': 'id', 'title': 'Role', 'applicationLink': link}]})[0].url == link
    assert parse_jobicy({'jobs': [{'id': 1, 'jobTitle': 'Role', 'url': link}]})[0].url == link
def test_unused_external_key_helper_is_removed():
    from part_ats import logic

    assert not hasattr(logic, 'ext_key')
