import asyncio
import logging
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, Mock

import pytest

import part_linkedin
from core.db import DB
from part_hh.runner import show_deferred


@pytest.fixture
def db(tmp_path):
    database = DB(tmp_path / 'linkedin.sqlite')
    yield database
    database.close()


def context(db, choice='defer'):
    notifier = NS(triage=AsyncMock(return_value=choice), send=AsyncMock())
    return NS(db=db, notifier=notifier, log=logging.getLogger(__name__), hh_running=False,
              hh_deferred_active=False, hh_stop_requested=False)


def insert(db, status='matched'):
    db.linkedin_insert({'linkedin_id': '1', 'title': 'Recruiter', 'company': 'Example',
                        'url': 'https://example.com/job'}, status)


def test_manual_command_is_owner_only(db, monkeypatch):
    ctx = context(db)
    ctx.notifier.owner_id = 1
    ctx.notifier.dp = NS(callback_query=NS(register=Mock()), message=NS(register=Mock()))
    monkeypatch.setattr(part_linkedin, 'start_background_loop', Mock())
    start = AsyncMock(return_value='started')
    monkeypatch.setattr(part_linkedin, 'start_manual_pass', start)
    asyncio.run(part_linkedin.setup(ctx))
    handler, command, owner = ctx.notifier.dp.message.register.call_args.args
    event = NS(text='/linkedin', from_user=NS(id=1), answer=AsyncMock())
    assert 'linkedin' in command.commands
    assert owner.resolve(event)
    event.from_user.id = 2
    assert not owner.resolve(event)
    asyncio.run(handler(event))
    start.assert_awaited_once_with(ctx)
    event.answer.assert_awaited_once_with('started')


@pytest.mark.parametrize('action,start,status,metric', [
    ('lidefer', 'matched', 'deferred', 'deferred'),
    ('liskip', 'matched', 'declined', 'declined'),
    ('liskip', 'deferred', 'declined', 'declined'),
    ('liapplied', 'matched', 'applied', 'applied_manual'),
    ('liapplied', 'deferred', 'applied', 'applied_manual'),
])
def test_callback_transition_and_repeat(db, monkeypatch, action, start, status, metric):
    insert(db, start)
    ctx = context(db)
    callbacks = Mock()
    ctx.notifier.owner_id = 1
    ctx.notifier.dp = NS(callback_query=callbacks, message=NS(register=Mock()))
    monkeypatch.setattr(part_linkedin, 'start_background_loop', Mock())
    asyncio.run(part_linkedin.setup(ctx))
    handler = callbacks.register.call_args_list[0].args[0]
    event = NS(data=f'{action}:1', answer=AsyncMock(), message=NS(edit_reply_markup=AsyncMock()))
    asyncio.run(handler(event))
    assert db.linkedin_get('1')['status'] == status
    markup = event.message.edit_reply_markup.await_args.kwargs['reply_markup']
    assert markup.inline_keyboard[0][0].url == 'https://example.com/job'
    assert len(markup.inline_keyboard[0]) == (2 if action == 'lidefer' else 1)
    asyncio.run(handler(event))
    assert event.message.edit_reply_markup.await_count == 1
    logs = db.conn.execute("SELECT action FROM action_log WHERE module='linkedin'").fetchall()
    assert [row['action'] for row in logs] == [metric]


@pytest.mark.parametrize('choice,status,metric', [
    ('applied', 'applied', 'applied_manual'),
    ('decline', 'declined', 'declined'),
    ('defer', 'deferred', None),
])
def test_deferred_review(db, choice, status, metric):
    insert(db, 'deferred')
    ctx = context(db, choice)
    asyncio.run(show_deferred(ctx))
    args, kwargs = ctx.notifier.triage.await_args
    assert args[0].startswith('🟦 LinkedIn: Recruiter')
    assert args[1] == part_linkedin.LINKEDIN_DEFERRED_OPTIONS
    assert kwargs['extra_rows'][0][0].url == 'https://example.com/job'
    assert db.linkedin_get('1')['status'] == status
    logs = db.conn.execute("SELECT action FROM action_log WHERE module='linkedin'").fetchall()
    assert [row['action'] for row in logs] == ([metric] if metric else [])


@pytest.mark.parametrize('choice', ['applied', 'decline', 'defer'])
def test_deferred_status_changes_during_review(db, choice):
    insert(db, 'deferred')
    ctx = context(db)

    async def race(*args, **kwargs):
        assert db.linkedin_set_status('1', ('deferred',), 'matched')
        return choice

    ctx.notifier.triage.side_effect = race
    asyncio.run(show_deferred(ctx))
    assert db.linkedin_get('1')['status'] == 'matched'
    ctx.notifier.send.assert_awaited_with('Статус вакансии уже изменился.')
    assert not db.conn.execute("SELECT 1 FROM action_log WHERE module='linkedin'").fetchall()


def test_deferred_bad_card_uses_fallback(db):
    insert(db, 'deferred')
    db.conn.execute("UPDATE linkedin_vacancies SET analysis_info='invalid'")
    db.conn.commit()
    ctx = context(db, 'decline')
    asyncio.run(show_deferred(ctx))
    assert '#1' in ctx.notifier.triage.await_args.args[0]
    assert db.linkedin_get('1')['status'] == 'declined'


def test_deferred_card_uses_saved_detail_salary(db):
    insert(db, 'pending')
    db.linkedin_save_detail_salary('1', '$200')
    db.linkedin_set_status('1', ('pending',), 'deferred')
    ctx = context(db)
    asyncio.run(show_deferred(ctx))
    assert 'з/п: $200' in ctx.notifier.triage.await_args.args[0]
