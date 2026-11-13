import asyncio
import logging
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, Mock

import pytest
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

import part_habr
import part_tg_outreach as outreach
from core.config import Config
from core.db import DB
from core.hh_delivery import hh_already_applied, tg_hh_block_reason
from part_habr.runner import card_kb
from part_hh import runner
from part_tg_monitor import _vacancy_button_row


@pytest.fixture
def db(tmp_path):
    database = DB(tmp_path / 'links.sqlite')
    yield database
    database.close()


@pytest.mark.parametrize('method,url,ids,expected', [
    ('site', 'https://example.com', (), True),
    ('linkedin', 'https://linkedin.com/jobs/1', (), True),
    ('hh', 'https://hh.ru/vacancy/123', (), True),
    ('hh', 'https://hh.ru/vacancy/123', ('123',), False),
    ('telegram', 'https://t.me/example', (), False),
    ('email', 'test@example.com', (), False),
    ('site', 'ftp://example.com', (), False),
    ('none', None, (), False),
])
def test_card_routes(method, url, ids, expected):
    buttons = _vacancy_button_row(method, url, 1, None, ids)
    assert any(b.callback_data == 'tgapplied:1' for b in buttons) is expected


def tg_handler(db, name='on_applied_cb'):
    callbacks = Mock()
    ctx = NS(db=db, log=logging.getLogger(__name__), scheduler=Mock(),
             app=NS(cfg=NS(tg_outreach=NS(autopilot_interval_min=10))),
             notifier=NS(dp=NS(callback_query=callbacks, message=Mock())))
    asyncio.run(outreach.setup(ctx))
    return next(c.args[0] for c in callbacks.register.call_args_list if c.args[0].__name__ == name)


def cb(data, markup=None):
    return NS(data=data, answer=AsyncMock(), message=NS(reply_markup=markup, edit_reply_markup=AsyncMock()))


def test_tg_callback_and_counts(db):
    vid = db.add_tg_vacancy('channel', 1, 'vacancy', apply_method='site', apply_url='https://example.com')
    db.update_tg_vacancy(vid, status='digested', outreach_status='deferred')
    handler = tg_handler(db)
    markup = InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text='open', url='https://example.com'),
                                                   InlineKeyboardButton(text='mark', callback_data=f'tgapplied:{vid}')]])
    event = cb(f'tgapplied:{vid}', markup)
    outreach._active.add(('tgout', vid))
    try:
        asyncio.run(handler(event))
        event.answer.assert_awaited_with('Уже обрабатывается')
    finally:
        outreach._active.discard(('tgout', vid))
    asyncio.run(handler(event))
    row = db.get_tg_vacancy(vid)
    assert row['outreach_status'] == 'sent' and row['outreach_by'] == 'manual'
    assert not db.tg_deferred() and not db.no_reaction_items('9999')
    kept = event.message.edit_reply_markup.await_args.kwargs['reply_markup'].inline_keyboard
    assert len(kept) == 1 and len(kept[0]) == 1 and kept[0][0].url == 'https://example.com'
    asyncio.run(handler(event))
    event.answer.assert_awaited_with('Уже отмечено как отклик')
    assert db.conn.execute("SELECT COUNT(*) FROM action_log WHERE action='applied_manual' AND module='tg'").fetchone()[0] == 1
    counts = db.daily_summary_counts('0000', '9999')
    assert counts['ext_manual'] == 1 and counts['tg_dm'] == 0
    funnel = db.funnel('0000', '9999')
    assert funnel['applied'] == 1 and funnel['applied_by']['tg_manual'] == 1


@pytest.mark.parametrize('prior', ['skip', 'declined', 'skipped', 'unknown'])
def test_tg_applied_rejects_changed_status(db, monkeypatch, prior):
    vid = db.add_tg_vacancy('channel', 1, 'vacancy', apply_method='site', apply_url='https://example.com')
    if prior == 'skip':
        asyncio.run(tg_handler(db, 'on_skip_cb')(cb(f'tgskip:{vid}')))
        assert db.get_tg_vacancy(vid)['user_feedback'] == 'disliked'
    else:
        db.update_tg_vacancy(vid, outreach_status=prior)
    before = dict(db.get_tg_vacancy(vid))
    mark = Mock()
    monkeypatch.setattr(db, 'tg_mark_applied_manual', mark)
    event = cb(f'tgapplied:{vid}')
    asyncio.run(tg_handler(db)(event))
    assert dict(db.get_tg_vacancy(vid)) == before
    mark.assert_not_called()
    event.message.edit_reply_markup.assert_not_awaited()
    event.answer.assert_awaited_once_with('Статус уже изменился')


def test_habr_defer_keeps_manual_apply_button(db, monkeypatch):
    db.habr_insert({'habr_id': '1', 'url': 'https://example.com'}, 'matched')
    callbacks = Mock()
    ctx = NS(db=db, log=logging.getLogger(__name__), app=NS(cfg=NS(habr=NS(enabled=False))),
             notifier=NS(owner_id=1, dp=NS(callback_query=callbacks)))
    monkeypatch.setattr(part_habr, 'start_background_loop', Mock())
    asyncio.run(part_habr.setup(ctx))
    handler = callbacks.register.call_args_list[0].args[0]
    event = cb('habrdefer:1')
    asyncio.run(handler(event))
    rows = event.message.edit_reply_markup.await_args.kwargs['reply_markup'].inline_keyboard
    assert len(rows) == 1
    assert rows[0][0].url == 'https://example.com'
    assert rows[0][1].callback_data == 'habrapplied:1'
    event.data = 'habrapplied:1'
    asyncio.run(handler(event))
    rows = event.message.edit_reply_markup.await_args.kwargs['reply_markup'].inline_keyboard
    assert len(rows) == 1 and len(rows[0]) == 1
    assert rows[0][0].url == 'https://example.com'


@pytest.mark.parametrize('status', ['matched', 'deferred'])
def test_habr_callback_and_counts(db, monkeypatch, status):
    db.habr_insert({'habr_id': '1', 'url': 'https://example.com'}, status)
    callbacks = Mock()
    ctx = NS(db=db, log=logging.getLogger(__name__), app=NS(cfg=NS(habr=NS(enabled=False))),
             notifier=NS(owner_id=1, dp=NS(callback_query=callbacks)))
    monkeypatch.setattr(part_habr, 'start_background_loop', Mock())
    asyncio.run(part_habr.setup(ctx))
    handler = callbacks.register.call_args_list[0].args[0]
    event = cb('habrapplied:1')
    assert card_kb('1', 'https://example.com').inline_keyboard[0][1].callback_data == 'habrapplied:1'
    asyncio.run(handler(event))
    assert db.habr_get('1')['status'] == 'applied'
    assert len(event.message.edit_reply_markup.await_args.kwargs['reply_markup'].inline_keyboard[0]) == 1
    asyncio.run(handler(event))
    event.answer.assert_awaited_with('Уже отмечено как отклик')
    event.data = 'habrskip:1'
    asyncio.run(handler(event))
    assert db.habr_get('1')['status'] == 'applied'
    assert db.daily_summary_counts('0000', '9999')['ext_manual'] == 1
    assert db.daily_summary_counts('0000', '9999')['habr_matched'] == 1
    funnel = db.funnel('0000', '9999')
    assert funnel['applied'] == 1 and funnel['applied_by']['habr'] == 1


@pytest.mark.parametrize('deferred', [True, False])
def test_link_manual_triage(db, deferred):
    vid = db.add_tg_vacancy('channel', 1, 'vacancy', apply_method='site', apply_url='https://example.com')
    db.update_tg_vacancy(vid, status='digested', outreach_status='deferred' if deferred else None)
    nf = NS(send=AsyncMock(), triage=AsyncMock(return_value='manual'))
    ctx = NS(db=db, notifier=nf, app=NS(cfg=Config(), profile_for=lambda key: NS(location='')),
             hh_running=False, hh_deferred_active=False, hh_stop_requested=False, log=logging.getLogger(__name__))
    if deferred:
        asyncio.run(runner.show_deferred(ctx))
        nf.send.assert_any_await('✅ Отметил как отклик.')
    else:
        asyncio.run(runner.show_no_reaction(ctx, db.no_reaction_items('9999'), 1, 3))
        nf.send.assert_any_await('✅ Отметил как отклик вручную.')
    row = db.get_tg_vacancy(vid)
    assert row['outreach_status'] == 'sent' and row['outreach_by'] == 'manual'


@pytest.mark.parametrize('status,reason,expected', [
    ('sent', None, True), ('submitting', None, True),
    ('skipped', 'уже откликались', True), ('skipped', 'другое', False),
    ('needs_manual', None, False), ('matched', None, False),
])
def test_hh_applied_predicate_and_card(status, reason, expected):
    row = {'status': status, 'skip_reason': reason}
    assert hh_already_applied([None, row]) is expected
    if expected:
        assert tg_hh_block_reason(row) is not None
    buttons = _vacancy_button_row('hh', 'https://hh.ru/vacancy/123', 1, None, (), expected)
    assert any(b.callback_data == 'tgapplied:1' for b in buttons) is not expected


@pytest.mark.parametrize('location', ['text', 'url'])
def test_tg_callback_rejects_existing_hh_application(db, monkeypatch, location):
    db.add_hh('123', status='sent')
    link = 'https://hh.ru/vacancy/123'
    vid = db.add_tg_vacancy('channel', 1, link if location == 'text' else 'vacancy',
                            apply_method='site', apply_url=link if location == 'url' else 'https://example.com')
    mark = Mock()
    log = Mock()
    monkeypatch.setattr(db, 'tg_mark_applied_manual', mark)
    monkeypatch.setattr(db, 'log', log)
    event = cb(f'tgapplied:{vid}')
    asyncio.run(tg_handler(db)(event))
    event.answer.assert_awaited_once_with('На HH уже есть отклик — не дублирую')
    mark.assert_not_called()
    log.assert_not_called()


def test_skip_does_not_overwrite_sent(db, monkeypatch):
    vid = db.add_tg_vacancy('channel', 1, 'vacancy')
    db.update_tg_vacancy(vid, outreach_status='sent')
    before = dict(db.get_tg_vacancy(vid))
    log = Mock()
    monkeypatch.setattr(db, 'log', log)
    event = cb(f'tgskip:{vid}')
    asyncio.run(tg_handler(db, 'on_skip_cb')(event))
    assert dict(db.get_tg_vacancy(vid)) == before
    log.assert_not_called()
    event.answer.assert_awaited_once_with('Статус уже изменился')


@pytest.mark.parametrize('failure', ['log', 'edit'])
def test_habr_callback_answers_after_side_effect_failure(db, monkeypatch, failure):
    db.habr_insert({'habr_id': '1', 'url': 'https://example.com'}, 'matched')
    callbacks = Mock()
    log = Mock()
    ctx = NS(db=db, log=log, app=NS(cfg=NS(habr=NS(enabled=False))),
             notifier=NS(owner_id=1, dp=NS(callback_query=callbacks)))
    monkeypatch.setattr(part_habr, 'start_background_loop', Mock())
    if failure == 'log':
        monkeypatch.setattr(db, 'log', Mock(side_effect=RuntimeError('log')))
    asyncio.run(part_habr.setup(ctx))
    event = cb('habrapplied:1')
    if failure == 'edit':
        event.message.edit_reply_markup.side_effect = RuntimeError('edit')
    asyncio.run(callbacks.register.call_args_list[0].args[0](event))
    assert db.habr_get('1')['status'] == 'applied'
    event.answer.assert_awaited_once_with('✅ Отметил как отклик')
    log.warning.assert_called_once()


@pytest.mark.parametrize('deferred', [True, False])
def test_triage_rejects_existing_hh_application(db, monkeypatch, deferred):
    db.add_hh('123', status='submitting')
    vid = db.add_tg_vacancy('channel', 1, 'https://hh.ru/vacancy/123',
                            apply_method='site', apply_url='https://example.com')
    db.update_tg_vacancy(vid, status='digested', outreach_status='deferred' if deferred else None)
    mark = Mock()
    monkeypatch.setattr(db, 'tg_mark_applied_manual', mark)
    nf = NS(send=AsyncMock(), triage=AsyncMock(return_value='manual'))
    ctx = NS(db=db, notifier=nf, app=NS(cfg=Config(), profile_for=lambda key: NS(location='')),
             hh_running=False, hh_deferred_active=False, hh_stop_requested=False, log=logging.getLogger(__name__))
    if deferred:
        asyncio.run(runner.show_deferred(ctx))
    else:
        asyncio.run(runner.show_no_reaction(ctx, db.no_reaction_items('9999'), 1, 3))
    mark.assert_not_called()
    nf.send.assert_any_await('На HH уже есть отклик — не дублирую.')


def test_no_reaction_rechecks_current_manual_option(db, monkeypatch):
    vid = db.add_tg_vacancy('channel', 1, 'vacancy', apply_method='site', apply_url='https://example.com')
    db.update_tg_vacancy(vid, status='digested')
    async def change_route(*args, **kwargs):
        db.update_tg_vacancy(vid, apply_method='telegram', apply_url=None)
        return 'manual'
    mark = Mock()
    monkeypatch.setattr(db, 'tg_mark_applied_manual', mark)
    nf = NS(send=AsyncMock(), triage=AsyncMock(side_effect=change_route))
    ctx = NS(db=db, notifier=nf, app=NS(cfg=Config(), profile_for=lambda key: NS(location='')),
             hh_running=False, hh_deferred_active=False, hh_stop_requested=False, log=logging.getLogger(__name__))
    asyncio.run(runner.show_no_reaction(ctx, db.no_reaction_items('9999'), 1, 3))
    mark.assert_not_called()
    nf.send.assert_any_await('Статус вакансии уже изменился.')
