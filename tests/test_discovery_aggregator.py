import asyncio
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from part_tg_monitor import discovery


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
        tg_monitor=SimpleNamespace(filter=SimpleNamespace()),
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
