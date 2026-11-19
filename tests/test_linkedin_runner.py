import asyncio
import json
import logging
from dataclasses import asdict
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from core.config import Config, Profile, ResumeBinding
from core.db import DB
from part_linkedin import runner
from part_linkedin.source import LinkedInDetail, LinkedInUnavailable, LinkedInVacancy


@pytest.fixture
def setup(tmp_path, monkeypatch):
    cfg = Config()
    cfg.linkedin.queries = ['recruiter', 'hr']
    cfg.linkedin.locations = ['Armenia']
    cfg.linkedin.max_pages = 1
    cfg.linkedin.request_pause = [0, 0]
    cfg.hh.min_match_score = 50
    profile = Profile()
    db = DB(tmp_path / 'db.sqlite')
    ctx = SimpleNamespace(app=SimpleNamespace(cfg=cfg, profiles={'default': profile}, profile=profile), db=db, textgen=SimpleNamespace(analyze_vacancy=lambda *args: {'score': 90, 'reason': 'yes'}), notifier=SimpleNamespace(send=AsyncMock()), log=logging.getLogger('test'))
    vac = LinkedInVacancy('1', 'Recruiter', 'Acme', 'acme', '', 'https://www.linkedin.com/jobs/view/1/', None, '')
    source = SimpleNamespace(search=AsyncMock(return_value=[vac]), fetch_detail=AsyncMock(return_value=LinkedInDetail('A job', '', {}, '')))
    sleep = AsyncMock()
    monkeypatch.setattr(runner.asyncio, 'sleep', sleep)
    yield ctx, source, sleep
    db.close()


@pytest.mark.parametrize(('override', 'expected'), [(None, 'r172800'), ('r604800', 'r604800')])
def test_search_window_derived_or_overridden(setup, override, expected):
    ctx, source, _ = setup
    ctx.app.cfg.linkedin.pending_stale_days = 2
    ctx.app.cfg.linkedin.posted_within = override
    asyncio.run(runner.run_linkedin_pass(ctx, source))
    assert source.search.await_args.args[2] == expected


def test_pending_date_only_expiry_uses_owner_timezone(setup, monkeypatch):
    ctx, source, _ = setup
    ctx.app.cfg.general.timezone = 'Asia/Yerevan'
    ctx.app.cfg.linkedin.pending_stale_days = 2
    fields = asdict(source.search.return_value[0])
    fields['posted_at'] = '2024-01-03'
    ctx.db.linkedin_insert(fields, 'pending')
    source.search.return_value = []

    class FrozenDatetime(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime(2024, 1, 5, 22, tzinfo=UTC).astimezone(tz)

    monkeypatch.setattr(runner, 'datetime', FrozenDatetime)
    result = asyncio.run(runner.run_linkedin_pass(ctx, source))

    # January 6 in Yerevan is three calendar days later; UTC is still January 5.
    assert result['stale'] == 1
    assert ctx.db.linkedin_get('1')['status'] == 'stale'
    source.fetch_detail.assert_not_awaited()


def test_delivery_unclear_rotation_and_pause(setup):
    ctx, source, sleep = setup
    result = asyncio.run(runner.run_linkedin_pass(ctx, source))
    assert result['sent'] == 1
    assert result['found'] == 1 and result['matched'] == 1
    assert ctx.db.linkedin_get('1')['status'] == 'matched'
    assert '❓ удалёнка не указана' in ctx.notifier.send.await_args.args[0]
    assert ctx.db.get_meta('linkedin_query_cursor') == '1'
    assert source.search.await_count == 1 and sleep.await_count == 1


def test_required_language_below_threshold(setup):
    ctx, source, _ = setup
    ctx.app.profile.languages = ['Russian native', 'English C1']
    source.fetch_detail.return_value.description = 'Fluent German is required.'
    counts = asyncio.run(runner.run_linkedin_pass(ctx, source))
    assert counts['sent'] == 0
    assert ctx.db.linkedin_get('1')['status'] == 'below'
    assert ctx.db.linkedin_get('1')['best_score'] == 30


def test_language_cap_uses_new_winner_analysis(setup):
    ctx, source, _ = setup
    first = Profile(languages=['English C1'])
    second = Profile(languages=['German C1'])
    ctx.app.profile = first
    ctx.app.profiles = {'a': first, 'b': second}
    ctx.app.cfg.linkedin.min_match_score = 35
    source.fetch_detail.return_value.description = 'German required'
    ctx.textgen.analyze_vacancy = lambda text, profile: {
        'score': 90 if profile is first else 40,
        'reason': 'A' if profile is first else 'B',
        'summary': 'Summary A' if profile is first else 'Summary B',
    }
    counts = asyncio.run(runner.run_linkedin_pass(ctx, source))
    row = ctx.db.linkedin_get('1')
    assert counts['sent'] == 1 and row['best_key'] == 'b'
    assert json.loads(row['analysis_info'])['summary'] == 'Summary B'
    assert 'Summary B' in ctx.notifier.send.await_args.args[0]


def test_llm_office_passes_unclear_for_any_profile(setup, monkeypatch):
    ctx, source, _ = setup
    ctx.app.profile.scoring = {'format_preference': 'any'}

    async def with_office(_ctx, _text, scores, key, *, required=None):
        return {key: {**scores[key], 'v2': {'score': 80, 'work_format': 'office'}}}

    monkeypatch.setattr(runner, 'with_v2', with_office)
    counts = asyncio.run(runner.run_linkedin_pass(ctx, source))
    assert counts['remote_cut_llm'] == 0 and counts['sent'] == 1
    assert ctx.db.linkedin_get('1')['status'] == 'matched'


@pytest.mark.parametrize(('preference', 'description', 'expected'), [
    ('hybrid', 'Hybrid role', True), ('hybrid', 'on-site role', False),
    ('any', 'on-site role', True),
])
def test_format_filters_profiles_before_analysis(setup, preference, description, expected):
    ctx, source, _ = setup
    a = Profile(scoring={'format_preference': 'remote_only'})
    b = Profile(scoring={'format_preference': preference})
    ctx.app.profile, ctx.app.profiles = a, {'a': a, 'b': b}
    source.fetch_detail.return_value.description = description
    seen = []
    ctx.textgen.analyze_vacancy = lambda text, profile: (seen.append(profile) or {'score': 90, 'reason': 'yes'})
    asyncio.run(runner.run_linkedin_pass(ctx, source))
    assert seen == ([b] if expected else [])


def test_rotation_advances_when_pages_per_query_exceeds_page_cap(setup):
    ctx, source, _ = setup
    ctx.app.cfg.linkedin.pages_per_query = 4
    ctx.app.cfg.linkedin.max_pages = 2

    asyncio.run(runner.run_linkedin_pass(ctx, source))
    assert [call.args[0] for call in source.search.await_args_list] == [
        'recruiter remote', 'recruiter remote',
    ]
    assert ctx.db.get_meta('linkedin_query_cursor') == '1'

    source.search.reset_mock()
    asyncio.run(runner.run_linkedin_pass(ctx, source))
    assert [call.args[0] for call in source.search.await_args_list] == [
        'hr remote', 'hr remote',
    ]
    assert ctx.db.get_meta('linkedin_query_cursor') == '0'


def test_onsite_excluded_without_llm(setup):
    ctx, source, _ = setup
    ctx.app.profiles['default'].scoring = {'format_preference': 'remote_only'}
    source.fetch_detail.return_value.description = 'On-site role'
    ctx.textgen.analyze_vacancy = lambda *args: pytest.fail('must not call LLM')
    result = asyncio.run(runner.run_linkedin_pass(ctx, source))
    assert result['remote_cut'] == 1 and ctx.db.linkedin_get('1')['status'] == 'filtered'
    assert result['found'] == 1 and result['matched'] == 0


def test_hybrid_passes_for_any_profile(setup):
    ctx, source, _ = setup
    ctx.app.profile.scoring = {'format_preference': 'any'}
    source.fetch_detail.return_value.description = 'Hybrid role'
    result = asyncio.run(runner.run_linkedin_pass(ctx, source))
    assert result['remote_cut'] == 0
    assert ctx.db.linkedin_get('1')['status'] == 'matched'


def test_hybrid_visa_sponsorship_reaches_analysis_for_remote_profile(setup):
    ctx, source, _ = setup
    ctx.app.profile.scoring = {'format_preference': 'remote_only'}
    source.fetch_detail.return_value.description = 'Hybrid role; visa sponsorship available'
    result = asyncio.run(runner.run_linkedin_pass(ctx, source))
    assert result['remote_cut'] == 0 and result['scored'] == 1
    assert ctx.db.linkedin_get('1')['status'] == 'matched'


def test_geo_locked_excluded_without_llm(setup):
    ctx, source, _ = setup
    ctx.app.profile.scoring = {'location_country': 'Armenia'}
    source.fetch_detail.return_value.description = 'Fully remote within the UK'
    ctx.textgen.analyze_vacancy = lambda *args: pytest.fail('must not call LLM')
    result = asyncio.run(runner.run_linkedin_pass(ctx, source))
    assert result['geo_cut'] == 1
    assert ctx.db.linkedin_get('1')['status'] == 'filtered'


@pytest.mark.parametrize(('origin', 'location', 'description', 'cut'), [
    ('Worldwide', 'Bogota, Colombia', 'Remote role', 1),
    ('Worldwide', 'Paris, France', 'Remote role', 0),
    ('Worldwide', '', 'Work from anywhere', 0),
    ('France', 'Bogota, Colombia', 'Remote role', 1),
])
def test_search_origin_geo_scope(setup, origin, location, description, cut):
    ctx, source, _ = setup
    ctx.app.profile.scoring = {'relocation_ready': ['EU']}
    ctx.app.cfg.linkedin.locations = [origin]
    source.search.return_value[0].location = location
    source.fetch_detail.return_value.description = description
    result = asyncio.run(runner.run_linkedin_pass(ctx, source))
    assert result['geo_scope_cut'] == cut
    assert ctx.db.linkedin_get('1')['status'] == ('filtered' if cut else 'matched')
    assert source.fetch_detail.await_count == (0 if cut else 1)


def test_country_sighting_wins_and_origin_survives_passes(setup):
    ctx, source, _ = setup
    ctx.app.cfg.linkedin.locations = ['Worldwide', 'France']
    ctx.app.cfg.linkedin.queries = ['recruiter']
    ctx.app.cfg.linkedin.max_pages = 2
    source.search.return_value[0].location = ''
    ctx.textgen = None
    asyncio.run(runner.run_linkedin_pass(ctx, source))
    assert ctx.db.linkedin_get('1')['search_origin'] == 'country'
    ctx.textgen = SimpleNamespace(analyze_vacancy=lambda *args: {'score': 90, 'reason': 'yes'})
    asyncio.run(runner.run_linkedin_pass(ctx, source))
    assert ctx.db.linkedin_get('1')['status'] == 'matched'


@pytest.mark.parametrize('old_pending', [False, True])
def test_late_country_sighting_requeues_scope_cut(setup, old_pending):
    ctx, source, _ = setup
    ctx.app.cfg.linkedin.queries = ['recruiter']
    ctx.app.cfg.linkedin.locations = ['Worldwide']
    source.search.return_value[0].location = 'Bogota, Colombia'
    if old_pending:
        fields = asdict(source.search.return_value[0])
        ctx.db.linkedin_insert(fields, 'pending')
    first = asyncio.run(runner.run_linkedin_pass(ctx, source))
    row = ctx.db.linkedin_get('1')
    assert first['geo_scope_cut'] == 1
    assert (row['status'], row['search_origin']) == ('filtered', 'scope_cut')
    ctx.app.cfg.linkedin.locations = ['France']
    second = asyncio.run(runner.run_linkedin_pass(ctx, source))
    row = ctx.db.linkedin_get('1')
    assert (row['status'], row['search_origin']) == ('filtered', 'scope_cut')
    assert second['geo_scope_cut'] == 1 and source.fetch_detail.await_count == 0


def test_country_sighting_rescues_unknown_location(setup):
    ctx, source, _ = setup
    ctx.app.cfg.linkedin.locations = ['Worldwide']
    first = asyncio.run(runner.run_linkedin_pass(ctx, source))
    assert first['geo_scope_cut'] == 1
    ctx.app.cfg.linkedin.locations = ['Armenia']
    second = asyncio.run(runner.run_linkedin_pass(ctx, source))
    assert second['scored'] == 1
    assert ctx.db.linkedin_get('1')['status'] == 'matched'


@pytest.mark.parametrize(('score', 'resume_threshold', 'status'), [
    (62, 0, 'below'),
    (70, 100, 'matched'),
])
def test_linkedin_uses_own_threshold(setup, score, resume_threshold, status):
    ctx, source, _ = setup
    ctx.app.cfg.resumes = [ResumeBinding(key='default', title='Default', profile='default.yaml',
                                         min_match_score=resume_threshold)]
    ctx.textgen.analyze_vacancy = lambda *args: {'score': score, 'reason': 'yes'}
    asyncio.run(runner.run_linkedin_pass(ctx, source))
    assert ctx.db.linkedin_get('1')['status'] == status


@pytest.mark.parametrize(('location', 'cut'), [
    ('Armenia, Quindío, Colombia', True),
    ('Yerevan, Armenia', False),
    ('', False),
])
def test_country_query_checks_card_location(setup, location, cut):
    ctx, source, _ = setup
    ctx.app.profile.scoring = {'location_country': 'Armenia'}
    source.search.return_value[0].location = location
    result = asyncio.run(runner.run_linkedin_pass(ctx, source))
    assert result['geo_scope_cut'] == int(cut)
    assert source.fetch_detail.await_count == (0 if cut else 1)
    assert ctx.db.linkedin_get('1')['status'] == ('filtered' if cut else 'matched')
    if cut:
        assert ctx.db.linkedin_get('1')['search_origin'] == 'scope_cut'


def test_country_sighting_does_not_requeue_other_filtered_rows(setup):
    ctx, source, _ = setup
    fields = asdict(source.search.return_value[0])
    fields['search_origin'] = 'worldwide'
    ctx.db.linkedin_insert(fields, 'filtered')
    ctx.db.linkedin_country_origin('1')
    row = ctx.db.linkedin_get('1')
    assert (row['status'], row['search_origin']) == ('filtered', 'worldwide')


@pytest.mark.parametrize(('card_location', 'detail_location'), [
    ('', 'Paris, France'),
    ('Unknown place', 'Paris, France'),
    ('Paris, France', 'Bogota, Colombia'),
])
def test_scope_accepts_card_or_detail_location(setup, card_location, detail_location):
    ctx, source, _ = setup
    ctx.app.profile.scoring = {'relocation_ready': ['EU']}
    ctx.app.cfg.linkedin.locations = ['Worldwide']
    source.search.return_value[0].location = card_location
    source.fetch_detail.return_value.location = detail_location
    result = asyncio.run(runner.run_linkedin_pass(ctx, source))
    assert result['geo_scope_cut'] == 0
    assert ctx.db.linkedin_get('1')['status'] == 'matched'


def test_country_origin_cuts_known_non_target_detail_with_unknown_card(setup):
    ctx, source, _ = setup
    ctx.app.profile.scoring = {'location_country': 'Armenia'}
    source.search.return_value[0].location = ''
    source.fetch_detail.return_value.location = 'Bogota, Colombia'
    result = asyncio.run(runner.run_linkedin_pass(ctx, source))
    assert source.fetch_detail.await_count == 1
    assert result['geo_scope_cut'] == 1
    row = ctx.db.linkedin_get('1')
    assert (row['status'], row['search_origin']) == ('filtered', 'scope_cut')


def test_non_target_card_with_anywhere_signal_fetches_detail(setup):
    ctx, source, _ = setup
    ctx.app.profile.scoring = {'relocation_ready': ['EU']}
    ctx.app.cfg.linkedin.locations = ['Worldwide']
    source.search.return_value[0].location = 'Bogota, Colombia'
    source.search.return_value[0].title = 'Recruiter - remote anywhere'
    result = asyncio.run(runner.run_linkedin_pass(ctx, source))
    assert source.fetch_detail.await_count == 1
    assert result['geo_scope_cut'] == 0


def test_country_origin_many_preserves_other_statuses(setup):
    ctx, source, _ = setup
    fields = asdict(source.search.return_value[0])
    fields['search_origin'] = 'worldwide'
    ctx.db.linkedin_insert(fields, 'pending')
    fields['linkedin_id'] = '2'
    fields['search_origin'] = 'scope_cut'
    ctx.db.linkedin_insert(fields, 'filtered')
    fields['linkedin_id'] = '3'
    fields['search_origin'] = 'worldwide'
    ctx.db.linkedin_insert(fields, 'filtered')
    ctx.db.linkedin_country_origin_many(['1', '2', '3'])
    assert [(ctx.db.linkedin_get(i)['status'], ctx.db.linkedin_get(i)['search_origin'])
            for i in ('1', '2', '3')] == [
                ('pending', 'country'), ('pending', 'country'), ('filtered', 'worldwide')]


def test_country_page_batches_seen_ids(setup, monkeypatch):
    ctx, source, _ = setup
    first = source.search.return_value[0]
    second = LinkedInVacancy('2', 'Recruiter', 'Acme', 'acme', '',
                             'https://www.linkedin.com/jobs/view/2/', None, '')
    for vacancy in (first, second):
        ctx.db.linkedin_insert(asdict(vacancy), 'pending')
    source.search.return_value = [first, second]
    calls = []
    original = ctx.db.linkedin_country_origin_many
    def record(ids):
        calls.append(set(ids))
        original(ids)
    monkeypatch.setattr(ctx.db, 'linkedin_country_origin_many', record)
    ctx.textgen = None
    asyncio.run(runner.run_linkedin_pass(ctx, source))
    assert calls == [{'1', '2'}]


def test_precheck_cuts_without_textgen(setup):
    ctx, source, _ = setup
    ctx.app.profile.scoring = {'relocation_ready': ['EU']}
    ctx.app.cfg.linkedin.locations = ['Worldwide']
    source.search.return_value[0].location = 'Bogota, Colombia'
    ctx.textgen = None
    result = asyncio.run(runner.run_linkedin_pass(ctx, source))
    assert result['geo_scope_cut'] == 1
    assert source.fetch_detail.await_count == 0


def test_explicit_locations_deduplicate_before_query_plan(setup):
    ctx, source, _ = setup
    ctx.app.cfg.linkedin.queries = ['recruiter']
    ctx.app.cfg.linkedin.locations = ['France', 'FRANCE', 'Worldwide', 'worldwide', 'Spain']
    ctx.app.cfg.linkedin.max_pages = 3
    source.search.return_value[0].location = 'Paris, France'
    asyncio.run(runner.run_linkedin_pass(ctx, source))
    assert [call.args[1] for call in source.search.await_args_list] == ['France', 'Worldwide', 'Spain']
    assert ctx.db.linkedin_get('1')['search_origin'] == 'country'


def test_explicit_location_country_is_in_search_scope(setup):
    ctx, source, _ = setup
    ctx.app.profile.scoring = {'location_country': 'Armenia'}
    ctx.app.cfg.linkedin.locations = ['Spain']
    source.search.return_value[0].location = 'Madrid, Spain'
    result = asyncio.run(runner.run_linkedin_pass(ctx, source))
    assert result['geo_scope_cut'] == 0
    assert ctx.db.linkedin_get('1')['status'] == 'matched'


def test_unresolved_explicit_location_disables_known_country_cut(setup, caplog):
    ctx, source, _ = setup
    ctx.app.profile.scoring = {'location_country': 'Armenia'}
    ctx.app.cfg.linkedin.locations = ['Austin, Texas']
    source.search.return_value[0].location = 'United States'
    source.fetch_detail.return_value.location = 'United States'
    with caplog.at_level(logging.WARNING):
        result = asyncio.run(runner.run_linkedin_pass(ctx, source))
    assert result['geo_scope_cut'] == 0
    assert ctx.db.linkedin_get('1')['status'] == 'matched'
    warnings = [record for record in caplog.records if 'unresolved explicit locations' in record.message]
    assert len(warnings) == 1 and 'Austin, Texas' in warnings[0].message


@pytest.mark.parametrize(('worldwide_location', 'description', 'cut'), [
    ('Bogota, Colombia', 'Remote role', True),
    ('Unknown place', 'Remote role', True),
    ('Yerevan, Armenia', 'Remote role', False),
    ('Bogota, Colombia', 'Work from anywhere', False),
])
def test_unresolved_location_preserves_worldwide_scope(setup, worldwide_location, description, cut):
    ctx, source, _ = setup
    ctx.app.profile.scoring = {'location_country': 'Armenia'}
    ctx.app.cfg.linkedin.queries = ['recruiter']
    ctx.app.cfg.linkedin.locations = ['Austin, Texas', 'Worldwide']
    ctx.app.cfg.linkedin.max_pages = 2
    country = source.search.return_value[0]
    country.location = 'United States'
    worldwide = LinkedInVacancy('2', 'Recruiter', 'Other', 'other', worldwide_location,
                                'https://www.linkedin.com/jobs/view/2/', None, '')
    source.search.side_effect = [[country], [worldwide]]
    source.fetch_detail.return_value.description = description
    result = asyncio.run(runner.run_linkedin_pass(ctx, source))
    assert ctx.db.linkedin_get('1')['status'] == 'matched'
    row = ctx.db.linkedin_get('2')
    assert result['geo_scope_cut'] == int(cut)
    assert row['status'] == ('filtered' if cut else 'matched')
    if cut:
        assert row['search_origin'] == 'scope_cut'


def test_empty_profile_countries_warn_and_search_worldwide(setup, caplog):
    ctx, source, _ = setup
    ctx.app.cfg.linkedin.locations = []
    with caplog.at_level(logging.WARNING):
        asyncio.run(runner.run_linkedin_pass(ctx, source))
    assert source.search.await_args.args[1] == 'Worldwide'
    assert caplog.text.count('no profile countries') == 1


def test_llm_failure_and_unavailable(setup):
    ctx, source, _ = setup
    def fail(*args):
        raise RuntimeError('unavailable')
    ctx.textgen.analyze_vacancy = fail
    asyncio.run(runner.run_linkedin_pass(ctx, source))
    assert ctx.db.linkedin_get('1')['status'] == 'pending'
    assert ctx.db.linkedin_get('1')['llm_errors'] == 1
    source.search.side_effect = LinkedInUnavailable('offline')
    assert asyncio.run(runner.run_linkedin_pass(ctx, source))['result'] == 'unavailable'
    assert ctx.db.get_meta('linkedin_backoff_until')


def test_progressive_detail_backoff_and_reset(setup):
    ctx, source, _ = setup
    ctx.db.set_meta('linkedin_last_pass_at', '2020-01-01T00:00:00+00:00')
    source.fetch_detail.side_effect = LinkedInUnavailable('HTTP 429')
    for streak, hours in enumerate((2, 4, 8, 8), 1):
        ctx.db.set_meta('linkedin_backoff_until', '')
        before = datetime.now(UTC)
        result = asyncio.run(runner.run_linkedin_pass(ctx, source))
        after = datetime.now(UTC)
        assert result['result'] == 'unavailable'
        assert ctx.db.get_meta('linkedin_backoff_streak') == str(streak)
        until = datetime.fromisoformat(ctx.db.get_meta('linkedin_backoff_until'))
        assert before + timedelta(hours=hours) <= until <= after + timedelta(hours=hours)
        assert ctx.db.get_meta('linkedin_last_pass_at') == '2020-01-01T00:00:00+00:00'
    ctx.db.set_meta('linkedin_backoff_until', '')
    source.fetch_detail.side_effect = None
    assert asyncio.run(runner.run_linkedin_pass(ctx, source))['result'] == 'ok'
    assert ctx.db.get_meta('linkedin_backoff_streak') == '0'
    assert datetime.fromisoformat(ctx.db.get_meta('linkedin_last_pass_at')) >= after


def test_zero_request_pass_preserves_backoff_streak(setup):
    ctx, source, _ = setup
    source.fetch_detail.side_effect = LinkedInUnavailable('HTTP 429')
    assert asyncio.run(runner.run_linkedin_pass(ctx, source))['result'] == 'unavailable'
    assert ctx.db.get_meta('linkedin_backoff_streak') == '1'
    ctx.db.set_meta('linkedin_backoff_until', '')
    ctx.app.cfg.linkedin.max_pending = 0
    ctx.textgen = None
    source.search.reset_mock()
    source.fetch_detail.reset_mock()
    assert asyncio.run(runner.run_linkedin_pass(ctx, source))['result'] == 'ok'
    assert ctx.db.get_meta('linkedin_backoff_streak') == '1'
    source.search.assert_not_awaited()
    source.fetch_detail.assert_not_awaited()
    ctx.textgen = SimpleNamespace(analyze_vacancy=lambda *args: {'score': 90, 'reason': 'yes'})
    before = datetime.now(UTC)
    assert asyncio.run(runner.run_linkedin_pass(ctx, source))['result'] == 'unavailable'
    after = datetime.now(UTC)
    assert ctx.db.get_meta('linkedin_backoff_streak') == '2'
    until = datetime.fromisoformat(ctx.db.get_meta('linkedin_backoff_until'))
    assert before + timedelta(hours=4) <= until <= after + timedelta(hours=4)


def test_search_inserts_old_fresh_vacancy_as_stale(setup):
    ctx, source, _ = setup
    ctx.app.cfg.linkedin.max_age_days = 14
    source.search.return_value[0].posted_at = (datetime.now(UTC) - timedelta(
        days=ctx.app.cfg.linkedin.pending_stale_days + 1)).isoformat()
    result = asyncio.run(runner.run_linkedin_pass(ctx, source))
    assert result['stale'] == 1 and result['filtered'] == 0
    assert ctx.db.linkedin_get('1')['status'] == 'stale'
    source.fetch_detail.assert_not_awaited()


def test_backpressure_skips_search_and_processes_newest(setup):
    ctx, source, _ = setup
    cfg = ctx.app.cfg.linkedin
    cfg.max_pending, cfg.max_details = 1, 2
    cfg.posted_within = 'r1'
    fields = asdict(source.search.return_value[0])
    fields['search_origin'] = 'country'
    for ident in ('1', '2', '3'):
        fields['linkedin_id'] = ident
        ctx.db.linkedin_insert(fields, 'pending')
    ctx.db.conn.execute("UPDATE linkedin_vacancies SET created_at=?", (datetime.now(UTC).isoformat(),))
    ctx.db.conn.commit()
    ctx.db.set_meta('linkedin_query_cursor', '7')
    result = asyncio.run(runner.run_linkedin_pass(ctx, source))
    assert result['search_skipped'] == 1
    source.search.assert_not_awaited()
    assert ctx.db.get_meta('linkedin_query_cursor') == '7'
    assert [call.args[0] for call in source.fetch_detail.await_args_list] == ['3', '2']


def test_stale_expires_before_search_and_unparseable_is_retained(setup):
    ctx, source, _ = setup
    fields = asdict(source.search.return_value[0])
    fields['posted_at'] = (datetime.now(UTC) - timedelta(days=8)).isoformat()
    ctx.db.linkedin_insert(fields, 'pending')
    fields['linkedin_id'], fields['posted_at'] = '2', 'invalid'
    ctx.db.linkedin_insert(fields, 'pending')
    ctx.db.conn.execute("UPDATE linkedin_vacancies SET created_at='invalid' WHERE linkedin_id='2'")
    ctx.db.conn.commit()
    ctx.textgen = None
    source.search.return_value = []
    result = asyncio.run(runner.run_linkedin_pass(ctx, source))
    assert result['stale'] == 1
    assert ctx.db.linkedin_get('1')['status'] == 'stale'
    assert ctx.db.linkedin_get('2')['status'] == 'pending'
    source.fetch_detail.assert_not_awaited()
    assert ctx.db.funnel('0000', '9999')['linkedin']['matched'] == 0


def test_background_loop_waits_for_last_pass(setup, monkeypatch):
    ctx, source, _ = setup
    ctx.app.cfg.linkedin.enabled = True
    ctx.app.cfg.linkedin.hours = [0, 24]
    ctx.monitoring_active = True
    ctx.db.set_meta('linkedin_last_pass_at', datetime.now(UTC).isoformat())
    monkeypatch.setattr(runner, 'mark_progress', lambda *args, **kwargs: None)
    monkeypatch.setattr(runner, 'local_hour', lambda cfg: 12)
    run = AsyncMock()
    monkeypatch.setattr(runner, 'run_linkedin_pass', run)
    sleeps = []

    async def sleep(_ctx, _name, delay, *args):
        sleeps.append(delay)
        if len(sleeps) == 2:
            raise asyncio.CancelledError

    monkeypatch.setattr(runner, 'background_sleep', sleep)
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(runner.linkedin_loop(ctx))
    assert sleeps[0] == 180 and 28000 < sleeps[1] <= 28800
    run.assert_not_awaited()


@pytest.mark.parametrize(('last', 'warning', 'expected_delay'), [
    ('2099-01-01T00:00:00Z', 'last pass timestamp in the future', 28800),
    ('invalid', 'invalid last pass timestamp', None),
])
def test_background_loop_bad_last_pass(setup, monkeypatch, caplog, last, warning, expected_delay):
    ctx, _, _ = setup
    ctx.app.cfg.linkedin.enabled = True
    ctx.app.cfg.linkedin.hours = [0, 24]
    ctx.monitoring_active = True
    ctx.db.set_meta('linkedin_last_pass_at', last)
    monkeypatch.setattr(runner, 'mark_progress', lambda *args, **kwargs: None)
    monkeypatch.setattr(runner, 'local_hour', lambda cfg: 12)
    run = AsyncMock(return_value={'result': 'ok'})
    monkeypatch.setattr(runner, 'run_linkedin_pass', run)
    sleeps = []

    async def sleep(_ctx, _name, delay, *args):
        sleeps.append(delay)
        if len(sleeps) == 2 and last.startswith('2099'):
            run.assert_not_awaited()
            corrected = datetime.fromisoformat(ctx.db.get_meta('linkedin_last_pass_at'))
            assert before <= corrected <= datetime.now(UTC)
            ctx.db.set_meta('linkedin_last_pass_at', (
                corrected - timedelta(hours=ctx.app.cfg.linkedin.interval_hours, seconds=1)).isoformat())
        elif len(sleeps) == (3 if last.startswith('2099') else 2):
            raise asyncio.CancelledError

    monkeypatch.setattr(runner, 'background_sleep', sleep)
    before = datetime.now(UTC)
    with caplog.at_level(logging.WARNING), pytest.raises(asyncio.CancelledError):
        asyncio.run(runner.linkedin_loop(ctx))
    assert warning in caplog.text
    assert run.await_count == 1
    if expected_delay is not None:
        assert sleeps[1] == expected_delay


def test_pass_respects_active_backoff(setup, caplog):
    ctx, source, _ = setup
    ctx.db.set_meta('linkedin_backoff_until', (datetime.now(UTC) + timedelta(hours=1)).isoformat())
    with caplog.at_level(logging.INFO):
        result = asyncio.run(runner.run_linkedin_pass(ctx, source))
    assert result['result'] == 'backoff'
    assert not ctx.db.get_meta('linkedin_last_pass_at')
    source.search.assert_not_awaited()
    source.fetch_detail.assert_not_awaited()
    assert 'pass skipped during backoff' in caplog.text


def test_busy_pass_skips_io_and_pass_log(setup, monkeypatch):
    ctx, source, _ = setup
    monkeypatch.setattr(ctx.db, 'log', lambda *args, **kwargs: pytest.fail('pass logged'))

    async def check():
        async with runner._LOCK:
            return await asyncio.wait_for(
                runner.run_linkedin_pass(ctx, source, skip_if_busy=True), timeout=1
            )

    result = asyncio.run(check())
    assert result['result'] == 'busy'
    assert not ctx.db.get_meta('linkedin_last_pass_at')
    assert all(value == 0 for key, value in result.items() if key != 'result')
    source.search.assert_not_awaited()
    source.fetch_detail.assert_not_awaited()


def test_manual_pass_skips_if_background_acquires_lock_after_start(setup, monkeypatch):
    ctx, source, _ = setup
    monkeypatch.setattr(runner, 'make_source', lambda cfg: source)
    monkeypatch.setattr(ctx.db, 'log', lambda *args, **kwargs: pytest.fail('pass logged'))

    async def check():
        assert await runner.start_manual_pass(ctx) == 'LinkedIn: проход запущен…'
        async with runner._LOCK:
            await asyncio.wait_for(asyncio.gather(*runner._MANUAL_TASKS), timeout=1)

    asyncio.run(check())
    ctx.notifier.send.assert_awaited_once_with(
        'LinkedIn: проход уже идёт (фоновый), ручной запуск пропущен'
    )
    source.search.assert_not_awaited()


def test_background_loop_retries_busy_pass_after_ten_minutes(setup, monkeypatch):
    ctx, source, _ = setup
    ctx.app.cfg.linkedin.enabled = True
    ctx.app.cfg.linkedin.hours = [0, 24]
    ctx.monitoring_active = True
    monkeypatch.setattr(runner, 'mark_progress', lambda *args, **kwargs: None)
    monkeypatch.setattr(runner, 'local_hour', lambda cfg: 12)
    monkeypatch.setattr(runner, 'make_source', lambda cfg: source)
    monkeypatch.setattr(ctx.db, 'log', lambda *args, **kwargs: pytest.fail('pass logged'))
    sleeps = []

    async def sleep(_ctx, _name, delay, *args):
        sleeps.append(delay)
        if len(sleeps) == 2:
            raise asyncio.CancelledError

    monkeypatch.setattr(runner, 'background_sleep', sleep)

    async def check():
        async with runner._LOCK:
            with pytest.raises(asyncio.CancelledError):
                await asyncio.wait_for(runner.linkedin_loop(ctx), timeout=1)

    asyncio.run(check())
    assert sleeps == [180, 600]
    source.search.assert_not_awaited()


def test_manual_pass_busy_and_backoff(setup, monkeypatch):
    ctx, _, _ = setup
    run = AsyncMock()
    monkeypatch.setattr(runner, 'run_linkedin_pass', run)

    async def check():
        async with runner._LOCK:
            assert await runner.start_manual_pass(ctx) == 'LinkedIn: проход уже идёт'
        pending = asyncio.create_task(asyncio.Event().wait())
        runner._MANUAL_TASKS.add(pending)
        assert await runner.start_manual_pass(ctx) == 'LinkedIn: проход уже идёт'
        pending.cancel()
        await asyncio.gather(pending, return_exceptions=True)
        runner._MANUAL_TASKS.discard(pending)
        ctx.app.cfg.general.timezone = 'UTC'
        until = datetime.now(UTC) + timedelta(hours=1)
        ctx.db.set_meta('linkedin_backoff_until', until.isoformat())
        assert await runner.start_manual_pass(ctx) == (
            f"LinkedIn: пауза после ограничения LinkedIn до {until:%H:%M} (местное время)"
        )
        run.assert_not_awaited()

    asyncio.run(check())


@pytest.mark.parametrize('result', ['ok', 'unavailable', 'backoff', 'exception'])
def test_manual_pass_completion(setup, monkeypatch, caplog, result):
    ctx, _, _ = setup
    ctx.app.cfg.linkedin.enabled = False
    ctx.app.cfg.linkedin.hours = [0, 1]
    ctx.app.cfg.general.timezone = 'UTC'
    until = datetime.now(UTC) + timedelta(hours=1)
    counts = {'result': result, 'found': 7, 'new': 5, 'matched': 3, 'remote_cut': 2, 'errors': 1}

    async def run(_ctx, *, skip_if_busy):
        assert skip_if_busy is True
        if result == 'exception':
            raise RuntimeError('failure')
        if result in ('unavailable', 'backoff'):
            ctx.db.set_meta('linkedin_backoff_until', until.isoformat())
        return counts

    monkeypatch.setattr(runner, 'run_linkedin_pass', run)

    async def check():
        assert await runner.start_manual_pass(ctx) == 'LinkedIn: проход запущен…'
        tasks = list(runner._MANUAL_TASKS)
        assert len(tasks) == 1
        await asyncio.gather(*tasks)
        message = ctx.notifier.send.await_args.args[0]
        if result == 'exception':
            assert message == 'LinkedIn: ошибка ручного прохода'
            assert 'manual pass failed' in caplog.text
        elif result == 'backoff':
            assert message == f'LinkedIn: пауза после ограничения LinkedIn до {until:%H:%M}'
        else:
            assert 'найдено 7 · новых 5 · подошло 3 · отсечено (офис/гибрид) 2 · ошибок 1' in message
            if result == 'unavailable':
                assert f'остановлен: ограничение LinkedIn, пауза до {until:%H:%M}' in message
        ctx.notifier.send.assert_awaited_once()

    asyncio.run(check())


def test_manual_notification_failure_is_logged(setup, monkeypatch, caplog):
    ctx, _, _ = setup
    monkeypatch.setattr(runner, 'run_linkedin_pass', AsyncMock(side_effect=RuntimeError('failed')))
    ctx.notifier.send.side_effect = RuntimeError('notification failed')

    async def check():
        await runner.start_manual_pass(ctx)
        await asyncio.gather(*runner._MANUAL_TASKS)

    asyncio.run(check())
    assert 'manual notification failed' in caplog.text


def test_manual_completion_shows_country_cuts_when_nonzero(setup, monkeypatch):
    ctx, _, _ = setup
    counts = {'result': 'ok', 'found': 2, 'new': 2, 'matched': 1,
              'remote_cut': 0, 'geo_cut': 1, 'errors': 0}
    monkeypatch.setattr(runner, 'run_linkedin_pass', AsyncMock(return_value=counts))

    async def check():
        await runner.start_manual_pass(ctx)
        await asyncio.gather(*runner._MANUAL_TASKS)

    asyncio.run(check())
    assert '· отсечено по стране 1' in ctx.notifier.send.await_args.args[0]


def test_manual_pass_runs_when_disabled_and_outside_hours(setup, monkeypatch):
    ctx, source, _ = setup
    ctx.app.cfg.linkedin.enabled = False
    ctx.app.cfg.linkedin.hours = [0, 0]
    monkeypatch.setattr(runner, 'make_source', lambda cfg: source)

    async def check():
        assert await runner.start_manual_pass(ctx) == 'LinkedIn: проход запущен…'
        await asyncio.gather(*runner._MANUAL_TASKS)

    asyncio.run(check())
    source.search.assert_awaited_once()
    assert 'найдено 1 · новых 1 · подошло 1' in ctx.notifier.send.await_args.args[0]


def test_rotation_retries_pair_interrupted_by_page_cap(setup):
    ctx, source, _ = setup
    ctx.app.cfg.linkedin.pages_per_query = 2
    ctx.app.cfg.linkedin.max_pages = 3
    source.search.side_effect = [[source.search.return_value[0]], [], [source.search.return_value[0]]]
    asyncio.run(runner.run_linkedin_pass(ctx, source))
    assert ctx.db.get_meta('linkedin_query_cursor') == '1'
    source.search.reset_mock(side_effect=True)
    ctx.app.cfg.linkedin.max_pages = 1
    asyncio.run(runner.run_linkedin_pass(ctx, source))
    assert source.search.await_args.args[0] == 'hr remote'
    assert ctx.db.get_meta('linkedin_query_cursor') == '0'


def test_empty_pairs_skip_search_but_process_pending(setup, caplog, monkeypatch):
    ctx, source, _ = setup
    ctx.app.cfg.linkedin.locations = []
    ctx.app.cfg.linkedin.queries = []
    monkeypatch.setattr(runner, 'default_queries', lambda profiles: [])
    fields = asdict(source.search.return_value[0])
    fields['norm_key'] = 'acme recruiter'
    fields['search_origin'] = 'country'
    ctx.db.linkedin_insert(fields, 'pending')
    with caplog.at_level(logging.WARNING):
        result = asyncio.run(runner.run_linkedin_pass(ctx, source))
    assert result['result'] == 'ok'
    source.search.assert_not_awaited()
    source.fetch_detail.assert_awaited_once()
    assert 'no query/location pairs' in caplog.text


def test_rotation_window_cursor_and_remote_query(setup, caplog):
    ctx, source, _ = setup
    ctx.app.cfg.linkedin.queries = ['REMOTE recruiter', 'remotely']
    ctx.app.cfg.linkedin.posted_within = 'r1'
    ctx.db.set_meta('linkedin_query_cursor', 'invalid')
    with caplog.at_level(logging.WARNING):
        asyncio.run(runner.run_linkedin_pass(ctx, source))
    assert source.search.await_args.args[0] == 'REMOTE recruiter'
    assert 'rotation of 2 pairs exceeds search window' in caplog.text
    assert 'invalid query cursor' in caplog.text
    source.search.reset_mock()
    ctx.app.cfg.linkedin.posted_within = 'unknown'
    caplog.clear()
    asyncio.run(runner.run_linkedin_pass(ctx, source))
    assert source.search.await_args.args[0] == 'remotely remote'
    assert 'exceeds search window' not in caplog.text


def test_detail_salary_saved_even_for_failed_and_filtered(setup):
    ctx, source, _ = setup
    source.fetch_detail.return_value = LinkedInDetail('', '$100', {}, '')
    asyncio.run(runner.run_linkedin_pass(ctx, source))
    assert ctx.db.linkedin_get('1')['detail_salary'] == '$100'
    source.fetch_detail.return_value = LinkedInDetail('On-site role', '$200', {}, '')
    ctx.app.profile.scoring = {'format_preference': 'remote_only'}
    asyncio.run(runner.run_linkedin_pass(ctx, source))
    assert ctx.db.linkedin_get('1')['detail_salary'] == '$200'
    assert ctx.db.linkedin_get('1')['status'] == 'filtered'


def test_markup_streak_alert_and_reset(setup):
    from part_linkedin.source import LinkedInMarkupChanged

    ctx, source, _ = setup
    ctx.db.set_meta('linkedin_backoff_streak', '2')
    source.search.side_effect = LinkedInMarkupChanged('unexpected search response')
    for index in range(4):
        ctx.db.set_meta('linkedin_backoff_until', '')
        before = datetime.now(UTC)
        asyncio.run(runner.run_linkedin_pass(ctx, source))
        after = datetime.now(UTC)
        until = datetime.fromisoformat(ctx.db.get_meta('linkedin_backoff_until'))
        assert before + timedelta(hours=2) <= until <= after + timedelta(hours=2)
        assert ctx.db.get_meta('linkedin_backoff_streak') == '2'
        assert ctx.notifier.send.await_count == (1 if index >= 2 else 0)
    assert ctx.db.get_meta('linkedin_markup_fail_streak') == '4'
    assert ctx.notifier.send.await_count == 1
    assert '3 прохода подряд' in ctx.notifier.send.await_args.args[0]
    ctx.db.set_meta('linkedin_backoff_until', '')
    source.search.side_effect = None
    source.search.return_value = []
    asyncio.run(runner.run_linkedin_pass(ctx, source))
    assert ctx.db.get_meta('linkedin_markup_fail_streak') == '0'
    assert ctx.db.get_meta('linkedin_markup_alerted') == '0'


def test_failed_attempt_warning_for_both_paths(setup, caplog):
    ctx, source, _ = setup
    ctx.app.cfg.linkedin.max_attempts = 1
    source.fetch_detail.return_value.description = ''
    with caplog.at_level(logging.WARNING):
        asyncio.run(runner.run_linkedin_pass(ctx, source))
    assert 'vacancy 1 failed after 1 attempts' in caplog.text
    ctx.db.linkedin_set_status('1', ('failed',), 'pending')
    source.fetch_detail.return_value.description = 'A job'
    ctx.textgen.analyze_vacancy = lambda *args: None
    caplog.clear()
    with caplog.at_level(logging.WARNING):
        asyncio.run(runner.run_linkedin_pass(ctx, source))
    assert 'vacancy 1 failed after 1 attempts' in caplog.text


LONG_DESC = 'We are hiring a recruiter to build our people team and hire engineers across the region remote'


def _two_countries(source, second_posted='2026-11-02', second_desc=LONG_DESC):
    first = LinkedInVacancy('1', 'Recruiter', 'Acme', 'acme', '', 'https://www.linkedin.com/jobs/view/1/', '2026-11-01', '')
    second = LinkedInVacancy('2', 'Recruiter', 'Acme', 'acme', '', 'https://www.linkedin.com/jobs/view/2/', second_posted, '')
    source.search.return_value = [first, second]

    async def detail(ident):
        return LinkedInDetail(LONG_DESC if ident == '1' else second_desc, '', {}, '')
    source.fetch_detail = AsyncMock(side_effect=detail)


def test_b97_same_vacancy_other_country_not_delivered_twice(setup):
    ctx, source, _ = setup
    ctx.app.cfg.linkedin.max_age_days = 3650
    ctx.app.cfg.linkedin.pending_stale_days = 3650
    _two_countries(source)
    counts = asyncio.run(runner.run_linkedin_pass(ctx, source))
    assert counts['sent'] == 1 and counts['repeat'] == 1
    assert ctx.db.linkedin_get('2')['delivered_at'] and not ctx.db.linkedin_get('1')['delivered_at']
    assert ctx.db.linkedin_get('1')['status'] == 'repeat'


def test_b97_other_description_or_late_publication_still_delivered(setup):
    ctx, source, _ = setup
    ctx.app.cfg.linkedin.max_age_days = 3650
    ctx.app.cfg.linkedin.pending_stale_days = 3650
    _two_countries(source, second_posted='2026-11-20')
    assert asyncio.run(runner.run_linkedin_pass(ctx, source))['sent'] == 2
