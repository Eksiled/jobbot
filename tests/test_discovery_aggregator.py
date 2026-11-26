import asyncio
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from core.db import DB
from part_tg_monitor import discovery
from scripts import smoke_275


def test_aggregator_screen_rules_version(tmp_path):
    db = DB(tmp_path / 'd.sqlite')
    try:
        db.set_meta('discovery_screen_rules_v2_since', '2000-01-01T00:00:00+00:00')
        for name, status, screened_at in (
            ('old', 'screened', '2001-01-01T00:00:00+00:00'),
            ('undated', 'screened', None),
            ('done', 'added', None),
        ):
            db.add_candidate(name, 'similar')
            db.update_candidate(name, status=status, tier='auto', screened_at=screened_at)

        calls = []

        async def add(username):
            calls.append(username)
            return False

        ctx = SimpleNamespace(
            app=SimpleNamespace(cfg=SimpleNamespace(discovery=SimpleNamespace(
                auto_add_delay_seconds=[0, 0], auto_daily_cap=0))),
            db=db, tg_add_channel=add, monitoring_active=True, tg_flood_until=0.0,
            log=SimpleNamespace(info=lambda *args: None),
        )
        assert asyncio.run(discovery.add_auto_tier(ctx, limit=1)) == 0
        assert calls == []
        assert 'v3' in discovery._SCREEN_RULES_KEY
        assert db.get_meta(discovery._SCREEN_RULES_KEY) is not None
        rows = {row['username']: row for row in db.get_candidates()}
        for name in ('old', 'undated'):
            assert rows[name]['status'] == 'candidate'
            assert rows[name]['tier'] is None
        assert (rows['done']['status'], rows['done']['tier']) == ('added', 'auto')
    finally:
        db.close()


def test_smoke_filters_invalid_buttons():
    posts = [{'id': 'channel/1', 'buttons': [None, {}, {'url': ''}, {'url': 'https://example.com'}]},
             {'id': 'channel/2', 'buttons': ['invalid', {}]}]
    cleaned, messages = smoke_275._screen_posts(posts)
    assert cleaned[0]['buttons'] == [{'url': 'https://example.com'}]
    assert [button.url for button in messages[0].buttons[0]] == ['https://example.com']
    assert cleaned[1]['buttons'] is None
    assert messages[1].buttons is None


def test_smoke_compares_same_newest_limited_posts(monkeypatch):
    from core import catalog

    seen = {}

    def streak(posts, **_kwargs):
        seen['expected'] = [int(post['id'].rsplit('/', 1)[1]) for post in posts]
        return 0

    async def screen(ctx, _name, _peer):
        messages = await ctx.tg_client.get_messages(None, limit=ctx.app.cfg.discovery.screen_posts)
        seen['actual'] = [message.id for message in messages]
        return {'status': 'screened'}

    monkeypatch.setattr(catalog, 'aggregator_streak', streak)
    monkeypatch.setattr(discovery, 'screen_channel', screen)
    cfg = SimpleNamespace(discovery=SimpleNamespace(screen_posts=3),
                          onboard=SimpleNamespace(aggregator_allow_channels=[],
                                                  aggregator_link_hosts=[], aggregator_streak=5))
    posts = [{'id': f'channel/{ident}'} for ident in (2, 6, 1, 4, 5, 3)]
    assert asyncio.run(smoke_275._check_channels(SimpleNamespace(cfg=cfg), {'channel': posts})) == (1, 0, 0, [])
    assert seen == {'expected': [6, 5, 4], 'actual': [6, 5, 4]}


def _context(monkeypatch, texts, allow=(), llm=False):
    messages = [SimpleNamespace(id=i, message=text, date=datetime.now(UTC), entities=[], buttons=None)
                for i, text in enumerate(texts, 1)]

    class Client:
        async def get_messages(self, *_args, **_kwargs):
            return messages

    meta = {}
    db = SimpleNamespace(get_meta=meta.get, set_meta=meta.__setitem__,
                         update_candidate=Mock(), log=Mock())
    cfg = SimpleNamespace(
        tg_monitor=SimpleNamespace(call_timeout_seconds=30, filter=SimpleNamespace()),
        discovery=SimpleNamespace(screen_posts=100, value_domain_keywords=[], value_relevant_full=10),
        onboard=SimpleNamespace(aggregator_streak=5, aggregator_link_hosts=[],
                                aggregator_allow_channels=list(allow)))
    profile = SimpleNamespace(filter_keywords=['recruiter'], role_exclude=[], direction='hr')
    ctx = SimpleNamespace(app=SimpleNamespace(cfg=cfg, profiles={'hr': profile}),
                          tg_client=Client(), textgen=SimpleNamespace(relevance=Mock()) if llm else None,
                          db=db, log=SimpleNamespace(info=Mock(), warning=Mock()))
    monkeypatch.setattr(discovery, 'generic_vacancy', lambda *_: True)
    monkeypatch.setattr(discovery.channel_value, 'value_score', lambda **_: 1)
    monkeypatch.setattr(discovery.channel_value, 'classify_tier', lambda *_: 'auto')
    return ctx


def _run(ctx):
    peer = {'channel_id': 1, 'access_hash': 2, 'title': 'Test', 'subscribers': 100}
    return asyncio.run(discovery.screen_channel(ctx, '@Channel', peer))


def _external(count):
    return [f'Vacancy recruiter\nhttps://somejobsite.com/job/{i}' for i in range(count)]


def test_aggregator_rejected_before_llm(monkeypatch):
    ctx = _context(monkeypatch, _external(6), llm=True)
    result = _run(ctx)
    assert result['status'] == 'rejected' and result['aggregator_streak'] == 6
    saved = ctx.db.update_candidate.call_args.kwargs
    assert (saved['tier'], saved['status'], saved['screened_posts'], saved['relevant_posts']) == (
        'skip', 'rejected', 6, 0)
    ctx.db.log.assert_called_once_with('discovery', 'reject', target='@Channel',
                                       result='aggregator', detail='streak=6')
    ctx.textgen.relevance.assert_not_called()


@pytest.mark.parametrize('texts,allow', [
    (_external(5), ()),
    (['Vacancy recruiter\n@recruiter_name', 'Vacancy recruiter\nhr@example.com'] * 3, ()),
    (_external(6), ('channel',)),
])
def test_non_aggregator_or_allowed_is_screened(monkeypatch, texts, allow):
    ctx = _context(monkeypatch, texts, allow)
    result = _run(ctx)
    assert (result['status'], result['tier']) == ('screened', 'auto')
    assert ctx.db.update_candidate.call_args.kwargs['status'] == 'screened'


def test_aggregator_failure_retries_without_verdict(monkeypatch):
    ctx = _context(monkeypatch, _external(6))
    monkeypatch.setattr(discovery, 'aggregator_streak', Mock(side_effect=ValueError('bad post')))
    assert _run(ctx) == {'username': '@Channel', 'status': 'candidate', 'retry': True}
    ctx.db.update_candidate.assert_not_called()
    ctx.log.warning.assert_called_once()
