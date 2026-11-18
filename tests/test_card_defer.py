import asyncio
import logging
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, Mock

import pytest

import core.background
import part_hh
import part_tg_outreach as outreach
from core.db import DB
from part_hh import runner


@pytest.fixture
def db(tmp_path):
    database = DB(tmp_path / 'defer.sqlite')
    yield database
    database.close()


def callback(data):
    return NS(data=data, answer=AsyncMock(), message=NS(edit_reply_markup=AsyncMock()))


def test_hh_defer_guard_and_deferred_query(db):
    for vid, status in [('1', 'matched'), ('2', 'drafted'), ('3', 'sent'),
                        ('4', 'declined'), ('5', 'deferred')]:
        db.add_hh(vid, status=status)
    assert db.hh_defer_if_matched('1') is True
    assert db.hh_get('1')['status'] == 'deferred'
    assert db.hh_get('1')['skip_reason'] == 'отложено владельцем'
    assert '1' in [row['vacancy_id'] for row in db.hh_deferred()]
    for vid, status in [('2', 'drafted'), ('3', 'sent'), ('4', 'declined'), ('5', 'deferred')]:
        assert db.hh_defer_if_matched(vid) is False
        assert db.hh_get(vid)['status'] == status


def test_hh_card_has_defer_button():
    assert any(button.callback_data == 'hhdefer:123'
               for row in runner._apply_kb('123').inline_keyboard for button in row)


def test_hh_defer_callback(db, monkeypatch):
    db.add_hh('1', status='matched')
    db.add_hh('2', status='drafted')
    callbacks = Mock()
    ctx = NS(db=db, notifier=NS(owner_id=42, dp=NS(message=Mock(), callback_query=callbacks)),
             log=logging.getLogger(__name__))
    monkeypatch.setattr(core.background, 'start_background_loop', Mock())
    asyncio.run(part_hh.setup(ctx))
    handler = next(call.args[0] for call in callbacks.register.call_args_list
                   if call.args[0].__name__ == 'on_defer_cb')
    cb = callback('hhdefer:1')
    asyncio.run(handler(cb))
    assert db.hh_get('1')['status'] == 'deferred'
    cb.message.edit_reply_markup.assert_awaited_once_with(reply_markup=None)
    asyncio.run(handler(cb))
    cb.answer.assert_awaited_with('Уже в отложенных')
    cb.data = 'hhdefer:2'
    asyncio.run(handler(cb))
    cb.answer.assert_awaited_with('Статус уже изменился; не откладываю.', show_alert=True)
    assert db.hh_get('2')['status'] == 'drafted'


def test_tg_defer_callback(db):
    vid = db.add_tg_vacancy('@channel', 1, 'job')
    callbacks = Mock()
    ctx = NS(db=db, log=logging.getLogger(__name__), scheduler=Mock(),
             app=NS(cfg=NS(tg_outreach=NS(autopilot_interval_min=10))),
             notifier=NS(dp=NS(callback_query=callbacks, message=Mock())))
    asyncio.run(outreach.setup(ctx))
    handler = next(call.args[0] for call in callbacks.register.call_args_list
                   if call.args[0].__name__ == 'on_defer_cb')
    cb = callback(f'tgdefer:{vid}')
    asyncio.run(handler(cb))
    assert db.get_tg_vacancy(vid)['outreach_status'] == 'deferred'
    assert vid in [row['id'] for row in db.tg_deferred()]
    cb.message.edit_reply_markup.assert_awaited_once_with(reply_markup=None)
    asyncio.run(handler(cb))
    cb.answer.assert_awaited_with('Уже в отложенных')
    db.update_tg_vacancy(vid, outreach_status='sent')
    asyncio.run(handler(cb))
    cb.answer.assert_awaited_with('Статус уже изменился; не откладываю.', show_alert=True)
    assert db.get_tg_vacancy(vid)['outreach_status'] == 'sent'
    for status in ('pending', 'no_contact', 'needs_manual', 'sending'):
        db.update_tg_vacancy(vid, outreach_status=status)
        cb = callback(f'tgdefer:{vid}')
        asyncio.run(handler(cb))
        if status in ('pending', 'no_contact'):
            assert db.get_tg_vacancy(vid)['outreach_status'] == 'deferred'
        else:
            assert db.get_tg_vacancy(vid)['outreach_status'] == status
            cb.answer.assert_awaited_once_with('Статус уже изменился; не откладываю.', show_alert=True)
    db.update_tg_vacancy(vid, outreach_status=None)
    outreach._active.add(('tgout', vid))
    try:
        asyncio.run(handler(cb))
        cb.answer.assert_awaited_with('Уже обрабатывается')
        assert db.get_tg_vacancy(vid)['outreach_status'] is None
    finally:
        outreach._active.discard(('tgout', vid))


def test_tg_no_contact_list_excludes_deferred(db):
    deferred = db.add_tg_vacancy('@channel', 1, 'deferred')
    pending = db.add_tg_vacancy('@channel', 2, 'pending')
    db.update_tg_vacancy(deferred, relevance='relevant', outreach_status='deferred')
    db.update_tg_vacancy(pending, relevance='relevant')
    assert db.get_tg_vacancy(deferred)['recruiter_contact'] is None
    assert db.get_tg_vacancy(pending)['recruiter_contact'] is None
    assert db.get_tg_vacancy(pending)['outreach_status'] is None
    assert [row['id'] for row in db.tg_no_contact_list()] == [pending]


def test_fit_card_preserves_url():
    url = 'https://hh.ru/vacancy/123'
    short = f'Job\n{url}'
    assert runner._fit_card(short, url) == short
    card = 'x' * 4000 + '\n' + url
    fitted = runner._fit_card(card, url)
    assert len(fitted) <= 3500
    assert fitted.endswith('…\n' + url)


@pytest.mark.parametrize('changed', [False, True])
def test_manual_hh_decide_skip_guard(db, changed):
    db.add_hh('1', status='matched')

    async def triage(*args, **kwargs):
        if changed:
            db.update_hh('1', status='deferred')
        return 'skip'

    nf = NS(triage=AsyncMock(side_effect=triage), send=AsyncMock())
    ctx = NS(db=db, notifier=nf)
    outcome = asyncio.run(runner.run_apply_dialog(
        ctx, vac_id='1', title='Title', url='url', decide_card='x' * 4000,
        triage_card=None, score=85))
    assert outcome == runner.ApplyDialogOutcome('handled')
    assert len(nf.triage.await_args.args[0]) <= 3500
    assert nf.triage.await_args.args[0].endswith('…\nurl')
    row = db.hh_get('1')
    assert row['status'] == ('deferred' if changed else 'skipped')
    if changed:
        nf.send.assert_awaited_once_with('Статус вакансии уже изменился; пропуск не записан.')
    else:
        assert row['skip_reason'] == 'владелец пропустил (match 85%)'
        nf.send.assert_not_awaited()


def test_deferred_tg_vacancy_is_not_delivered(db, monkeypatch):
    vid = db.add_tg_vacancy('@channel', 1, 'job')
    db.update_tg_vacancy(vid, outreach_status='deferred')
    monkeypatch.setattr(outreach, '_available', AsyncMock(return_value=True))
    ctx = NS(app=NS(profile=NS(headline='Recruiter')), db=db, notifier=NS(send=AsyncMock()), tg_client=NS(send_message=AsyncMock()))
    asyncio.run(outreach._deliver(ctx, vid, object(), '@recruiter', 'message', expected_status=None, letter_variant='neutral'))
    ctx.tg_client.send_message.assert_not_awaited()
    assert db.get_tg_vacancy(vid)['outreach_status'] == 'deferred'


def test_manual_hh_decide_defer(db):
    db.add_hh('1', status='matched')
    cover = Mock()
    nf = NS(triage=AsyncMock(return_value='defer'), send=AsyncMock())
    ctx = NS(db=db, notifier=nf, textgen=NS(cover_letter_draft=cover))
    outcome = asyncio.run(runner.run_apply_dialog(
        ctx, vac_id='1', title='Title', url='url', decide_card='',
        triage_card=None, include_decide=True))
    assert outcome == runner.ApplyDialogOutcome('handled')
    assert db.hh_get('1')['status'] == 'deferred'
    assert db.hh_get('1')['skip_reason'] == 'отложено владельцем'
    assert nf.triage.await_args.args[0] == 'Title\nurl'
    cover.assert_not_called()


@pytest.mark.parametrize('changed', [False, True])
@pytest.mark.parametrize('resolve_failure', [False, True])
def test_autopilot_prepare_preserves_status_changed_during_resolve(db, monkeypatch, changed, resolve_failure):
    vid = db.add_tg_vacancy('@channel', 1, 'job', apply_method='telegram',
                            recruiter_contact='@recruiter')
    vacancy = db.get_tg_vacancy(vid)
    ctx = NS(db=db, notifier=NS(send=AsyncMock()), log=logging.getLogger(__name__))

    async def resolve(*args):
        if changed:
            db.update_tg_vacancy(vid, outreach_status='deferred')
        if resolve_failure:
            raise type('UsernameNotOccupiedError', (Exception,), {})('no such user')
        return object()

    monkeypatch.setattr(outreach, '_can_send', Mock(return_value=True))
    monkeypatch.setattr(outreach, '_resolve', resolve)
    asyncio.run(outreach._prepare(ctx, vacancy, silent=True))
    assert db.get_tg_vacancy(vid)['outreach_status'] == ('deferred' if changed else 'needs_manual')


def test_manual_hh_decide_defer_after_status_changed(db):
    db.add_hh('1', status='matched')

    async def triage(*args, **kwargs):
        db.update_hh('1', status='submitting')
        return 'defer'

    nf = NS(triage=AsyncMock(side_effect=triage), send=AsyncMock())
    ctx = NS(db=db, notifier=nf)
    outcome = asyncio.run(runner.run_apply_dialog(
        ctx, vac_id='1', title='Title', url='url', decide_card='',
        triage_card=None, include_decide=True))
    assert outcome == runner.ApplyDialogOutcome('handled')
    assert db.hh_get('1')['status'] == 'submitting'
    nf.send.assert_awaited_once_with('Статус вакансии уже изменился; не откладываю.')
