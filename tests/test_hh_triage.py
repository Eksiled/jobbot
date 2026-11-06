import asyncio
import logging
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from core.config import Config
from core.db import DB
from core.notify import CHOOSE_CANCEL, Decision, Notifier
from part_hh import runner


@pytest.mark.parametrize('stage,choice', [
    ('cover', 'apply'), ('cover', 'apply_stop'), ('cover', 'defer'), ('cover', 'decline'),
    ('choose', 'defer'), ('choose', 'decline'),
    ('cover', 'defer_sent'), ('cover', 'decline_sent'), ('cover', 'cancel_stop'),
])
def test_cancel_triage_cycle(tmp_path, monkeypatch, stage, choice):
    db = DB(tmp_path / 'db.sqlite')
    db.add_hh('1', 'Recruiter', 'Example', 'https://hh.ru/vacancy/1', status='matched')
    db.update_hh('1', recommendation_data='{"score": 90}', match_scores='{}')
    confirmations = [Decision('send', '')]
    if stage == 'cover':
        confirmations.append(Decision('skip', 'cover'))
        if choice == 'apply':
            confirmations.append(Decision('send', 'cover'))
    nf = SimpleNamespace(send=AsyncMock(), confirm=AsyncMock(side_effect=confirmations),
                         choose=AsyncMock(return_value=CHOOSE_CANCEL if stage == 'choose' else 'a'),
                         triage=AsyncMock(return_value=choice))
    cover = Mock(return_value='cover')
    ctx = SimpleNamespace(db=db, app=SimpleNamespace(cfg=Config(), profile={},
                          profile_for=lambda key: key), notifier=nf,
                          textgen=SimpleNamespace(cover_letter=cover), run_id='new-run',
                          hh_running=False, hh_deferred_active=False,
                          hh_stop_requested=False, log=logging.getLogger('test'))

    if choice == 'cancel_stop':
        async def confirm_with_stop(*args, **kwargs):
            if nf.confirm.await_count == 1:
                return Decision('send', '')
            ctx.hh_stop_requested = True
            return Decision('skip', 'cover')
        nf.confirm.side_effect = confirm_with_stop
    elif choice == 'apply_stop':
        async def stop_during_triage(*args, **kwargs):
            ctx.hh_stop_requested = True
            return 'apply'
        nf.triage.side_effect = stop_during_triage
    elif choice.endswith('_sent'):
        async def sent_during_triage(*args, **kwargs):
            db.update_hh('1', status='sent', skip_reason=None)
            return choice.removesuffix('_sent')
        nf.triage.side_effect = sent_during_triage

    @asynccontextmanager
    async def page_context(_ctx):
        yield object()

    monkeypatch.setattr(runner, '_guarded_page', page_context)
    monkeypatch.setattr(runner.parser, 'collect_vacancies', AsyncMock(return_value=[]))
    monkeypatch.setattr(runner.parser, 'fetch_vacancy_text', AsyncMock(return_value='description'))
    monkeypatch.setattr(runner, 'profile_choices_for_vacancy',
                        Mock(return_value=([('a', 'A'), ('b', 'B')], 'a')))
    monkeypatch.setattr(runner, 'resume_binding_for_key', Mock(return_value=('hash', 'title')))
    monkeypatch.setattr(runner, '_guard_cover', Mock(return_value=[]))
    monkeypatch.setattr(runner, '_human_delay', AsyncMock())
    apply = AsyncMock(return_value={'status': 'sent'})
    monkeypatch.setattr(runner, 'apply_to_vacancy', apply)
    try:
        asyncio.run(runner.run_hh_cycle(ctx))
        assert nf.triage.await_count == (0 if choice == 'cancel_stop' else 1)
        row = db.hh_get('1')
        assert row['status'] == {'apply': 'sent', 'apply_stop': 'drafted',
                                 'defer': 'deferred', 'decline': 'declined',
                                 'defer_sent': 'sent', 'decline_sent': 'sent',
                                 'cancel_stop': 'skipped'}[choice]
        assert row['skip_reason'] == {'apply': None, 'apply_stop': None, 'defer': 'отложено владельцем',
                                      'decline': 'не интересно (владелец)',
                                      'defer_sent': None, 'decline_sent': None,
                                      'cancel_stop': 'прервано по /stop'}[choice]
        if choice == 'apply':
            apply.assert_awaited_once()
            assert nf.confirm.await_count == 3
            cover.assert_called_once()
        else:
            apply.assert_not_awaited()
    finally:
        db.close()


def test_deferred_query_and_card(tmp_path):
    db = DB(tmp_path / 'db.sqlite')
    try:
        for vid, status in [('1', 'deferred'), ('2', 'sent'), ('3', 'deferred')]:
            db.add_hh(vid, 'Title', 'Company', 'https://hh.ru/vacancy/' + vid, status=status)
            db.conn.execute('UPDATE hh_applications SET created_at=? WHERE vacancy_id=?', (vid, vid))
        db.update_hh('3', match_scores='{"a": {"score": 72}, "b": {"score": 91}}')
        rows = db.hh_deferred()
        assert [row['vacancy_id'] for row in rows] == ['3', '1']
        assert '91%' in runner._deferred_card(rows[0])
        assert 'Мэтч' not in runner._deferred_card({'title': 'T', 'company': '', 'url': 'U'})
        for scores in ('bad', '[]', '{"a": 99}', '{"a": {"score": true}}'):
            assert 'Мэтч' not in runner._deferred_card(
                {'title': 'T', 'company': '', 'url': 'U', 'match_scores': scores})
        card = runner._deferred_card({'title': 'T', 'company': '', 'url': 'U',
                                      'match_scores': '{"a": 99, "b": {"score": 70}}'})
        assert '70%' in card and '99%' not in card
    finally:
        db.close()


def test_deferred_funnel_is_separate_from_matched(tmp_path):
    db = DB(tmp_path / 'db.sqlite')
    try:
        db.add_hh('1', status='deferred')
        hh = db.funnel('2000-01-01', '2100-01-01')['hh']
        assert hh['deferred'] == 1
        assert hh['matched'] == 0
        assert hh['declined'] == 0
    finally:
        db.close()


@pytest.mark.parametrize('already_running', [False, True])
def test_deferred_stop_respects_flag_ownership(tmp_path, already_running):
    db = DB(tmp_path / 'db.sqlite')
    try:
        db.add_hh('1', 'First', 'Company', 'url', status='deferred')
        db.add_hh('2', 'Second', 'Company', 'url', status='deferred')
        nf = SimpleNamespace(send=AsyncMock())
        ctx = SimpleNamespace(db=db, notifier=nf, hh_running=already_running,
                              hh_deferred_active=False, hh_stop_requested=False)

        async def stop_during_triage(*args, **kwargs):
            assert ctx.hh_deferred_active
            assert ctx.hh_running is already_running
            ctx.hh_stop_requested = True
            return 'defer'

        nf.triage = AsyncMock(side_effect=stop_during_triage)
        asyncio.run(runner.show_deferred(ctx))
        nf.triage.assert_awaited_once()
        assert ctx.hh_running is already_running
        assert not ctx.hh_deferred_active
        assert ctx.hh_stop_requested is already_running
    finally:
        db.close()


def test_deferred_can_become_draft_without_overwriting_declined(tmp_path):
    db = DB(tmp_path / 'db.sqlite')
    try:
        db.add_hh('1', status='deferred')
        assert db.hh_save_cover_draft('1', 'cover')
        assert db.hh_get('1')['status'] == 'drafted'
        db.update_hh('1', status='declined')
        assert not db.hh_save_cover_draft('1', 'new cover')
        assert db.hh_get('1')['status'] == 'declined'
    finally:
        db.close()


def test_deferred_view_is_not_reentrant(tmp_path):
    db = DB(tmp_path / 'db.sqlite')
    try:
        db.add_hh('1', status='deferred')
        nf = SimpleNamespace(send=AsyncMock())
        ctx = SimpleNamespace(db=db, notifier=nf, hh_running=False,
                              hh_deferred_active=False, hh_stop_requested=False)

        async def run():
            entered = asyncio.Event()
            release = asyncio.Event()

            async def triage(*args, **kwargs):
                entered.set()
                await release.wait()
                return 'defer'

            nf.triage = AsyncMock(side_effect=triage)
            first = asyncio.create_task(runner.show_deferred(ctx))
            await entered.wait()
            await runner.show_deferred(ctx)
            nf.triage.assert_awaited_once()
            nf.send.assert_awaited_with('Просмотр отложенных уже идёт.')
            release.set()
            await first

        asyncio.run(run())
        assert not ctx.hh_deferred_active
    finally:
        db.close()


@pytest.mark.parametrize('status', ['sent', 'submitting'])
def test_deferred_decline_does_not_overwrite_concurrent_apply(tmp_path, status):
    db = DB(tmp_path / 'db.sqlite')
    try:
        db.add_hh('1', status='deferred')
        nf = SimpleNamespace(send=AsyncMock())
        ctx = SimpleNamespace(db=db, notifier=nf, hh_running=False,
                              hh_deferred_active=False, hh_stop_requested=False)

        async def triage(*args, **kwargs):
            db.update_hh('1', status=status)
            return 'decline'

        nf.triage = AsyncMock(side_effect=triage)
        asyncio.run(runner.show_deferred(ctx))
        assert db.hh_get('1')['status'] == status
        nf.send.assert_awaited_with('Статус вакансии уже изменился.')
    finally:
        db.close()


def test_deferred_cannot_be_updated_by_screening(tmp_path):
    db = DB(tmp_path / 'db.sqlite')
    try:
        db.add_hh('1', status='deferred')
        assert not db.hh_update_pre_send('1', status='matched')
        assert db.hh_get('1')['status'] == 'deferred'
        assert db.hh_decline_if_pre_send('1')
        assert db.hh_get('1')['status'] == 'declined'
    finally:
        db.close()


@pytest.mark.parametrize('choice', ['apply', 'defer', 'decline'])
def test_show_deferred_and_stale_row(tmp_path, monkeypatch, choice):
    db = DB(tmp_path / 'db.sqlite')
    db.add_hh('1', 'Title', 'Company', 'url', status='deferred')
    db.add_hh('2', 'Stale', 'Company', 'url', status='deferred')
    rows = db.hh_deferred()
    db.update_hh('2', status='sent')
    monkeypatch.setattr(db, 'hh_deferred', lambda: rows)
    apply = AsyncMock()
    monkeypatch.setattr(runner, 'apply_single', apply)
    nf = SimpleNamespace(send=AsyncMock(), triage=AsyncMock(return_value=choice))
    ctx = SimpleNamespace(db=db, notifier=nf, hh_running=False, hh_deferred_active=False,
                          hh_stop_requested=False)
    try:
        asyncio.run(runner.show_deferred(ctx))
        nf.triage.assert_awaited_once()
        assert 'Title' in nf.triage.await_args.args[0]
        if choice == 'apply':
            apply.assert_awaited_once_with(ctx, '1', dry_run=False)
        else:
            apply.assert_not_awaited()
        assert db.hh_get('1')['status'] == ('declined' if choice == 'decline' else 'deferred')
        if choice == 'decline':
            assert db.hh_get('1')['skip_reason'] == 'не интересно (владелец)'
        assert db.hh_get('2')['status'] == 'sent'
    finally:
        db.close()


def test_deferred_stop_during_card_prevents_apply(tmp_path, monkeypatch):
    db = DB(tmp_path / 'db.sqlite')
    try:
        db.add_hh('1', status='deferred')
        db.add_hh('2', status='deferred')
        nf = SimpleNamespace(send=AsyncMock())
        ctx = SimpleNamespace(db=db, notifier=nf, hh_running=False,
                              hh_deferred_active=False, hh_stop_requested=False)

        async def stop_during_triage(*args, **kwargs):
            ctx.hh_stop_requested = True
            return 'apply'

        nf.triage = AsyncMock(side_effect=stop_during_triage)
        apply = AsyncMock()
        monkeypatch.setattr(runner, 'apply_single', apply)
        asyncio.run(runner.show_deferred(ctx))
        nf.triage.assert_awaited_once()
        apply.assert_not_awaited()
        assert not ctx.hh_deferred_active
    finally:
        db.close()


def test_deferred_does_not_clear_stop_if_cycle_starts_during_card(tmp_path):
    db = DB(tmp_path / 'db.sqlite')
    try:
        db.add_hh('1', status='deferred')
        nf = SimpleNamespace(send=AsyncMock())
        ctx = SimpleNamespace(db=db, notifier=nf, hh_running=False,
                              hh_deferred_active=False, hh_stop_requested=False)

        async def cycle_starts_during_triage(*args, **kwargs):
            assert ctx.hh_deferred_active and not ctx.hh_running
            ctx.hh_running = True
            ctx.hh_stop_requested = True
            return 'defer'

        nf.triage = AsyncMock(side_effect=cycle_starts_during_triage)
        asyncio.run(runner.show_deferred(ctx))
        assert ctx.hh_running and ctx.hh_stop_requested
        assert not ctx.hh_deferred_active
    finally:
        db.close()


def test_triage_single_option_callback():
    async def run():
        nf = Notifier('123456:ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghi', 123)
        nf.bot.send_message = AsyncMock()
        task = asyncio.create_task(nf.triage('card', [('apply', 'Apply')], header='Header'))
        await asyncio.sleep(0)
        args = nf.bot.send_message.await_args
        assert args.args[1] == 'Header\n\ncard'
        rows = args.kwargs['reply_markup'].inline_keyboard
        assert len(rows) == 1 and rows[0][0].text == 'Apply'
        cb = SimpleNamespace(data=rows[0][0].callback_data, answer=AsyncMock(),
                             message=SimpleNamespace(edit_reply_markup=AsyncMock()))
        await nf._on_choice(cb)
        assert await task == 'apply'
        assert not nf._choices
        cb.message.edit_reply_markup.assert_awaited_once_with(reply_markup=None)
    asyncio.run(run())
