import asyncio
import logging
from dataclasses import asdict
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from core.config import Config, Profile
from core.db import DB
from part_linkedin import runner
from part_linkedin.source import LinkedInDetail, LinkedInUnavailable, LinkedInVacancy


@pytest.fixture
def setup(tmp_path, monkeypatch):
    cfg = Config()
    cfg.linkedin.queries = ['recruiter', 'hr']
    cfg.linkedin.locations = ['Worldwide']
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


def test_delivery_unclear_rotation_and_pause(setup):
    ctx, source, sleep = setup
    result = asyncio.run(runner.run_linkedin_pass(ctx, source))
    assert result['sent'] == 1
    assert ctx.db.linkedin_get('1')['status'] == 'matched'
    assert '❓ удалёнка не указана' in ctx.notifier.send.await_args.args[0]
    assert ctx.db.get_meta('linkedin_query_cursor') == '1'
    assert source.search.await_count == 1 and sleep.await_count == 1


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


def test_pass_respects_active_backoff(setup, caplog):
    ctx, source, _ = setup
    ctx.db.set_meta('linkedin_backoff_until', (datetime.now(UTC) + timedelta(hours=1)).isoformat())
    with caplog.at_level(logging.INFO):
        result = asyncio.run(runner.run_linkedin_pass(ctx, source))
    assert result['result'] == 'backoff'
    source.search.assert_not_awaited()
    source.fetch_detail.assert_not_awaited()
    assert 'pass skipped during backoff' in caplog.text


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


def test_empty_pairs_skip_search_but_process_pending(setup, caplog):
    ctx, source, _ = setup
    ctx.app.cfg.linkedin.locations = []
    fields = asdict(source.search.return_value[0])
    fields['norm_key'] = 'acme recruiter'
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
    source.search.side_effect = LinkedInMarkupChanged('unexpected search response')
    for _ in range(4):
        ctx.db.set_meta('linkedin_backoff_until', '')
        asyncio.run(runner.run_linkedin_pass(ctx, source))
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
