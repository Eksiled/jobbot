"""Regression coverage for nanny pagination and outcome updates."""
import asyncio
import logging
from contextlib import asynccontextmanager
from functools import wraps
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from part_hh import nanny


def run_async(fn):
    @wraps(fn)
    def wrapper(*args, **kwargs):
        return asyncio.run(fn(*args, **kwargs))
    return wrapper


def card(vid, status='Просмотрено'):
    return {'id': str(vid), 'title': str(vid), 'text': 'Удалить', 'status': status, 'badges': ['unknown']}


class FakeDB:
    def __init__(self, outcomes=None):
        self.rows = {str(k): {'outcome': v, 'applied_by': 'manual'} for k, v in (outcomes or {}).items()}

    def add_hh(self, vid, *args, **kwargs):
        self.rows.setdefault(vid, {'outcome': None, 'applied_by': 'manual'})

    def mark_applied(self, vid):
        pass

    def hh_get(self, vid):
        return self.rows[vid]

    def mark_outcome(self, vid, outcome):
        self.rows[vid]['outcome'] = outcome

    def hh_set_invite_pending(self, vid, expected_prev):
        assert self.rows[vid]['outcome'] == expected_prev
        self.rows[vid]['outcome'] = 'invite_pending'
        return True

    def clear_hh_outcome(self, vid):
        self.rows[vid]['outcome'] = None

    def log(self, *args, **kwargs):
        pass


@run_async
async def test_invite_cards_and_send_failure(monkeypatch, caplog):
    outcomes = {'2': 'invite_pending', '3': 'interview'}
    ctx, _ = setup(monkeypatch, [[card(i, 'Приглашение') for i in range(1, 5)]],
                   max_pages=1, outcomes=outcomes)
    ctx.notifier.send.side_effect = [None, RuntimeError('send failed'), None, None]
    result = await nanny.run_nanny(ctx)
    assert result['changes'] == 2
    assert ctx.db.rows['1']['outcome'] == ctx.db.rows['4']['outcome'] == 'invite_pending'
    assert ctx.db.rows['3']['outcome'] == 'interview'
    assert ctx.notifier.send.await_count == 4
    assert '→ подтвердить: кнопки ниже или /invites' in ctx.notifier.send.await_args_list[0].args[0]
    assert ctx.notifier.send.await_args_list[2].kwargs['reply_markup']
    assert 'Не все карточки приглашений дошли' in ctx.notifier.send.await_args.args[0]
    assert any(record.exc_info for record in caplog.records)


@run_async
async def test_grouped_send_failure_still_sends_card_and_fallback(monkeypatch):
    ctx, _ = setup(monkeypatch, [[card(1, 'Приглашение')]], max_pages=1)
    ctx.notifier.send.side_effect = [RuntimeError('group failed'), None, None]
    result = await nanny.run_nanny(ctx)
    assert result['changes'] == 1 and 'error' not in result
    assert ctx.notifier.send.await_args_list[1].kwargs['reply_markup']
    assert 'Не все карточки приглашений дошли' in ctx.notifier.send.await_args_list[2].args[0]


class FakePage:
    def __init__(self, pages, failure=None):
        self.pages, self.failure, self.urls = pages, failure, []
        self.url = ''

    async def goto(self, url, **kwargs):
        self.urls.append(url)
        self.url = url
        if len(self.urls) == 2 and self.failure == 'goto':
            raise RuntimeError('goto')

    async def wait_for_timeout(self, delay):
        pass

    async def evaluate(self, script):
        if len(self.urls) == 2 and self.failure == 'evaluate':
            raise RuntimeError('evaluate')
        return self.pages[len(self.urls) - 1]


def setup(monkeypatch, pages, *, max_pages=6, failure=None, outcomes=None):
    page = FakePage(pages, failure)
    @asynccontextmanager
    async def fake_page(cfg=None):
        yield page
    monkeypatch.setattr(nanny, 'hh_page', fake_page)
    monkeypatch.setattr(nanny, 'paused', lambda ctx: False)
    monkeypatch.setattr(nanny.random, 'randint', lambda *args: 0)
    monkeypatch.setattr(nanny, 'is_login_redirect', lambda url: failure == 'redirect' and len(page.urls) == 2)
    monkeypatch.setattr(nanny, 'is_blocked', AsyncMock(side_effect=lambda p: failure == 'block' and len(page.urls) == 2))
    monkeypatch.setattr(nanny, 'is_logged_out', AsyncMock(side_effect=lambda p: failure == 'logout' and len(page.urls) == 2))
    monkeypatch.setattr(nanny, 'report_block', AsyncMock())
    monkeypatch.setattr(nanny, 'report_relogin', AsyncMock())
    monkeypatch.setattr('core.background.mark_progress', lambda *args, **kwargs: None)
    ctx = SimpleNamespace(db=FakeDB(outcomes), log=logging.getLogger('nanny-test'),
                          notifier=SimpleNamespace(send=AsyncMock()),
                          app=SimpleNamespace(cfg=SimpleNamespace(hh=SimpleNamespace(nanny_max_pages=max_pages))))
    return ctx, page


@run_async
async def test_pages_stop_on_duplicate_and_respect_limit(monkeypatch):
    ctx, page = setup(monkeypatch, [[card(1)], [card(2)], [card(2)]])
    assert (await nanny.run_nanny(ctx))['items'] == 2
    assert page.urls == [nanny.NEG_URL, nanny.NEG_URL + '?page=1', nanny.NEG_URL + '?page=2']
    ctx, page = setup(monkeypatch, [[card(1)], [card(2)]], max_pages=1)
    assert (await nanny.run_nanny(ctx))['items'] == 1
    assert page.urls == [nanny.NEG_URL]


@pytest.mark.parametrize('failure', ['block', 'logout', 'redirect', 'goto', 'evaluate'])
@run_async
async def test_later_page_failure_preserves_outcomes(monkeypatch, failure, caplog):
    ctx, page = setup(monkeypatch, [[card(1)], []], failure=failure)
    result = await nanny.run_nanny(ctx)
    assert result['items'] == result['changes'] == 1
    assert ctx.db.rows['1']['outcome'] == 'viewed'
    assert result['blocked'] is (failure in ('block', 'logout', 'redirect'))
    if failure in ('goto', 'evaluate'):
        assert result['partial'] is True
        assert any(record.exc_info for record in caplog.records)
    else:
        reporter = nanny.report_block if failure == 'block' else nanny.report_relogin
        reporter.assert_awaited_once()


@run_async
async def test_pending_only_clears_viewed(monkeypatch):
    outcomes = {'1': 'viewed', '2': 'reply', '3': 'interview', '4': 'offer', '5': 'reject', '6': None}
    ctx, _ = setup(monkeypatch, [[card(i, 'Ожидание') for i in outcomes]], max_pages=1, outcomes=outcomes)
    result = await nanny.run_nanny(ctx)
    assert result['changes'] == 1
    assert {k: v['outcome'] for k, v in ctx.db.rows.items()} == {**outcomes, '1': None}

    ctx, _ = setup(monkeypatch, [[card(2, 'Отказ')]], max_pages=1, outcomes={'2': 'reply'})
    assert (await nanny.run_nanny(ctx))['changes'] == 1
    assert ctx.db.rows['2']['outcome'] == 'reject'


@run_async
async def test_unknown_block_state_skips_page(monkeypatch, caplog):
    ctx, page = setup(monkeypatch, [[card(1)]], max_pages=1)
    monkeypatch.setattr(nanny, 'is_blocked', AsyncMock(return_value=None))
    result = await nanny.run_nanny(ctx)
    assert result['items'] == 0 and result['partial'] is True
    assert not ctx.db.rows
    assert 'could not determine' in caplog.text
    nanny.report_block.assert_not_awaited()


@run_async
async def test_unknown_exception_skips_without_crash_alert(monkeypatch, caplog):
    ctx, page = setup(monkeypatch, [[]], max_pages=1)
    page.goto = AsyncMock(side_effect=nanny.HHCheckUnknown())
    result = await nanny.run_nanny(ctx)
    assert result == {'items': 0, 'changes': 0, 'partial': True}
    assert 'skip this run' in caplog.text
    ctx.notifier.send.assert_not_awaited()


@run_async
async def test_first_page_failure_keeps_original_error_behavior(monkeypatch):
    ctx, page = setup(monkeypatch, [[]], max_pages=1)
    async def fail(*args, **kwargs):
        raise RuntimeError('first page')
    page.goto = fail
    result = await nanny.run_nanny(ctx)
    assert result == {'items': 0, 'changes': 0, 'error': 'first page'}


@run_async
async def test_unknown_warnings_continue_after_first_ten(monkeypatch, caplog):
    monkeypatch.setattr(nanny, '_WARNED_UNKNOWN_IDS', set())
    cards = [card(i, None) for i in range(12)]
    ctx, page = setup(monkeypatch, [cards], max_pages=1)
    with caplog.at_level(logging.WARNING):
        await nanny.run_nanny(ctx)
        assert {str(i) for i in range(10)} == nanny._WARNED_UNKNOWN_IDS
        page.urls.clear()
        await nanny.run_nanny(ctx)
        page.urls.clear()
        await nanny.run_nanny(ctx)
    warnings = [r.getMessage() for r in caplog.records if 'unknown badges' in r.getMessage()]
    assert len(warnings) == 2
    assert all(f'{i}:' in warnings[0] for i in range(10))
    assert all(f'{i}:' not in warnings[0] for i in range(10, 12))
    assert all(f'{i}:' in warnings[1] for i in range(10, 12))
    assert {str(i) for i in range(12)} == nanny._WARNED_UNKNOWN_IDS
