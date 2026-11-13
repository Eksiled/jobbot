import asyncio
import logging
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from core.daily_summary import render_summary
from core.db import DB
from core.metrics import _fmt_funnel, _fmt_headline
from part_hh.invites import (
    INVITE_FAMILY,
    human_outcome,
    invite_card_text,
    invite_keyboard,
    nanny_invite_decision,
    parse_invite_callback,
)
from part_hh.invites_io import handle_invite_callback, show_invites


@pytest.mark.parametrize('data,expected', [
    ('hhinv:123:r', ('123', 'interview')), ('hhinv:0:f', ('0', 'invite_form')),
    ('hhinv:42:n', ('42', 'invite_auto')), ('hhinv:1:x', None), ('other:1:r', None),
    ('hhinv:-1:r', None), ('hhinv:1:r garbage', None), ('', None), (None, None),
])
def test_parse(data, expected):
    assert parse_invite_callback(data) == expected


def test_card_and_decision():
    assert [row[0].callback_data for row in invite_keyboard('12').inline_keyboard] == [
        'hhinv:12:r', 'hhinv:12:f', 'hhinv:12:n']
    text = invite_card_text('x' * 150, 'Company', 'url', 'interview')
    assert 'x' * 120 in text and 'x' * 121 not in text
    assert 'Company' in text and 'Отмечено: ✅ Реальный собес' in text
    assert invite_card_text('Title', '', 'url') == '📨 HH: приглашение\nTitle\nurl\n\nЭто реальный собес?'
    for outcome in INVITE_FAMILY:
        assert not nanny_invite_decision(outcome)
    for outcome in (None, 'viewed', 'reject', 'offer'):
        assert nanny_invite_decision(outcome)


def test_db_invites_and_migration(tmp_path, monkeypatch):
    db = DB(tmp_path / 'invites.sqlite')
    for i, outcome in enumerate((None, 'viewed', 'reject', 'invite_pending', 'interview', 'invite_form', 'invite_auto')):
        vid = str(i)
        db.add_hh(vid, vid, '', f'https://hh.ru/vacancy/{vid}', status='sent')
        db.conn.execute('UPDATE hh_applications SET outcome=?, outcome_at=? WHERE vacancy_id=?', (outcome, '2020', vid))
    db.conn.commit()
    for i in range(7):
        assert db.hh_set_invite_pending(str(i), db.hh_get(str(i))['outcome']) is (i < 3)
    monkeypatch.setattr('core.db.utcnow_iso', lambda: '2026-11-13T12:00:00+00:00')
    assert db.hh_confirm_invite('4', 'invite_form') == ('changed', 'invite_form')
    changed_at = db.hh_get('4')['outcome_at']
    assert changed_at == '2026-11-13T12:00:00+00:00'
    assert db.hh_confirm_invite('4', 'invite_form') == ('same', 'invite_form')
    assert db.hh_get('4')['outcome_at'] == changed_at
    db.mark_outcome('2', 'reject')
    assert db.hh_confirm_invite('2', 'interview') == ('locked', 'reject')
    assert db.hh_confirm_invite('missing', 'interview') == ('missing', None)
    with pytest.raises(ValueError):
        db.hh_confirm_invite('1', 'reject')
    assert db.hh_pending_invites_count() == 3
    assert len(db.hh_pending_invites(limit=2)) == 2
    counts = db.invite_counts()
    assert counts == {'pending': 3, 'form': 2, 'auto': 1}
    f = db.funnel('', '9999')
    assert f['replied'] == f['interviews'] == 0
    assert f['invites'] == counts
    assert 'invites' not in db.daily_summary_counts('', '9999')
    db.conn.execute("UPDATE hh_applications SET outcome='interview', outcome_at='old' WHERE vacancy_id='4'")
    db.conn.execute("INSERT INTO tg_vacancies(source_channel,message_id,outcome,created_at) "
                    "VALUES ('test',1,'interview','2020')")
    db.conn.execute("DELETE FROM kv WHERE key='migr_hh_interview_to_pending_v1'")
    db.conn.commit()
    db._migrate()
    assert db.hh_get('4')['outcome'] == 'invite_pending'
    assert db.hh_get('4')['outcome_at'] == 'old'
    assert db.conn.execute("SELECT outcome FROM tg_vacancies WHERE message_id=1").fetchone()[0] == 'interview'
    assert db.conn.execute("SELECT 1 FROM kv WHERE key='migr_hh_interview_to_pending_v1'").fetchone()
    assert db.hh_confirm_invite('4', 'interview') == ('changed', 'interview')
    db._migrate()
    assert db.hh_get('4')['outcome'] == 'interview'


@pytest.mark.parametrize('status,current', [('changed', 'interview'), ('same', 'interview'),
                                             ('locked', 'reject'), ('missing', None)])
def test_callback(status, current):
    db = SimpleNamespace(hh_confirm_invite=Mock(return_value=(status, current)), log=Mock(),
                         hh_get=Mock(return_value={'title': 'T', 'company': '', 'url': 'url', 'outcome': current}))
    ctx = SimpleNamespace(db=db, log=logging.getLogger('invites-test'))
    cb = SimpleNamespace(data='hhinv:1:r', answer=AsyncMock(),
                         message=SimpleNamespace(edit_text=AsyncMock(side_effect=RuntimeError('edit'))))
    asyncio.run(handle_invite_callback(ctx, cb))
    assert cb.answer.await_count == 1
    assert db.log.call_count == (status == 'changed')
    assert cb.message.edit_text.await_count == (status == 'changed')


def test_bad_callback_and_list():
    db = SimpleNamespace(hh_pending_invites=Mock(return_value=[]), hh_pending_invites_count=Mock(return_value=0))
    ctx = SimpleNamespace(db=db)
    cb = SimpleNamespace(data='hhinv:bad', answer=AsyncMock())
    asyncio.run(handle_invite_callback(ctx, cb))
    cb.answer.assert_awaited_once_with('Некорректная кнопка', show_alert=True)
    msg = SimpleNamespace(answer=AsyncMock())
    asyncio.run(show_invites(ctx, msg))
    msg.answer.assert_awaited_once_with('Нет приглашений, ждущих подтверждения.')
    msg.answer.reset_mock()
    db.hh_pending_invites.return_value = [{'vacancy_id': str(i), 'title': 'T', 'company': '', 'url': 'url'} for i in range(20)]
    db.hh_pending_invites_count.return_value = 23
    asyncio.run(show_invites(ctx, msg))
    assert '…и ещё 3' in msg.answer.await_args_list[0].args[0]
    assert msg.answer.await_count == 21


def test_reporting_pending_and_old_snapshot(tmp_path):
    db = DB(tmp_path / 'report.sqlite')
    f = db.funnel('', '9999')
    f.pop('invites')
    assert _fmt_funnel(f)
    f['invites'] = {'pending': 2}
    assert 'ждут подтверждения 2' in _fmt_funnel(f)
    assert 'ждут подтверждения 2' in _fmt_headline(f, {})
    data = {'funnel': f, 'counts': {}, 'invites': {'pending': 2}, 'date': 'today'}
    assert 'работал, новых 0' in render_summary(data)
    assert '⏳ HH-приглашений ждут подтверждения: 2 — /invites' in render_summary(data)


def test_funnel_invites_use_outcome_window_and_pending_cas(tmp_path):
    db = DB(tmp_path / 'window.sqlite')
    db.add_hh('1', 'old', '', 'url', status='sent')
    db.conn.execute("UPDATE hh_applications SET created_at='2020-01-01', outcome='viewed' WHERE vacancy_id='1'")
    db.conn.commit()
    assert not db.hh_set_invite_pending('1', None)
    assert db.hh_get('1')['outcome'] == 'viewed'
    assert db.hh_set_invite_pending('1', 'viewed')
    db.conn.execute("UPDATE hh_applications SET outcome_at='2020-01-01' WHERE vacancy_id='1'")
    assert db.funnel('2026-11-09', '2026-11-10')['invites']['pending'] == 0
    assert db.funnel('0000', '9999')['invites']['pending'] == 1


def test_callback_locked_human_and_reread(caplog):
    db = SimpleNamespace(hh_confirm_invite=Mock(return_value=('locked', 'reject')), log=Mock(),
                         hh_get=Mock(return_value={'title': 'T', 'company': '', 'url': 'url', 'outcome': 'invite_form'}))
    ctx = SimpleNamespace(db=db, log=logging.getLogger('invites-test'))
    cb = SimpleNamespace(data='hhinv:1:r', answer=AsyncMock(), message=SimpleNamespace(edit_text=AsyncMock()))
    asyncio.run(handle_invite_callback(ctx, cb))
    assert 'Исход уже «отказ»' in cb.answer.await_args.args[0]
    assert '/responded 1 interview|reject|…' in cb.answer.await_args.args[0]
    assert human_outcome(None) == 'без исхода'
    assert human_outcome('invite_form') == '📋 Анкета/тест'
    assert human_outcome('unknown') == 'unknown'
    db.hh_confirm_invite.return_value = ('changed', 'interview')
    asyncio.run(handle_invite_callback(ctx, cb))
    assert 'Отмечено: 📋 Анкета/тест' in cb.message.edit_text.await_args.args[0]
    db.hh_get.return_value = None
    cb.message.edit_text.reset_mock()
    asyncio.run(handle_invite_callback(ctx, cb))
    cb.message.edit_text.assert_not_awaited()
    assert 'disappeared' in caplog.text
