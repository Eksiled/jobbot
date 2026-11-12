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
    assert ctx.db.get_meta('linkedin_query_cursor') == '1'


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
