import asyncio
import json
import logging
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, Mock

import pytest

import part_habr
from core.db import DB
from part_hh.runner import show_deferred


@pytest.fixture
def db(tmp_path):
    database = DB(tmp_path / 'habr.sqlite')
    yield database
    database.close()


def context(db, choice='defer'):
    nf = NS(triage=AsyncMock(return_value=choice), send=AsyncMock())
    return NS(db=db, notifier=nf, log=logging.getLogger(__name__), hh_running=False,
              hh_deferred_active=False, hh_stop_requested=False)


def insert(db, ident='1', status='deferred'):
    db.habr_insert({'habr_id': ident, 'title': 'Recruiter', 'company': 'Example',
                    'url': 'https://example.com/job'}, status)
    db.conn.execute('UPDATE habr_vacancies SET best_score=?, match_scores=? WHERE habr_id=?',
                    (80, json.dumps({'a': {'score': 80, 'v2': {'score': 55}}}), ident))
    db.conn.commit()


def test_callback_deferred_card(db, monkeypatch):
    insert(db, status='matched')
    callbacks = Mock()
    ctx = context(db)
    ctx.app = NS(cfg=NS(habr=NS(enabled=False)))
    ctx.notifier.owner_id = 1
    ctx.notifier.dp = NS(callback_query=callbacks)
    monkeypatch.setattr(part_habr, 'start_background_loop', Mock())
    asyncio.run(part_habr.setup(ctx))
    event = NS(data='habrdefer:1', answer=AsyncMock(), message=None)
    asyncio.run(callbacks.register.call_args_list[0].args[0](event))
    asyncio.run(show_deferred(ctx))
    args, kwargs = ctx.notifier.triage.await_args
    assert args[0].startswith('🟪 Хабр: Recruiter')
    assert 'мэтч 80%' in args[0] and '🧪 v2: 55%' in args[0]
    assert args[1] == part_habr.HABR_DEFERRED_OPTIONS
    assert kwargs['header'] == 'Отложенная вакансия:'
    button = kwargs['extra_rows'][0][0]
    assert button.text == '🌐 Открыть' and button.url == 'https://example.com/job'


@pytest.mark.parametrize('choice,status,metric,message', [
    ('applied', 'applied', 'applied_manual', '✅ Отметил как отклик.'),
    ('decline', 'declined', 'declined', '👎 Убрал из отложенных.'),
    ('defer', 'deferred', None, '📌 Оставил в отложенных.'),
])
def test_review_choice(db, choice, status, metric, message):
    insert(db)
    ctx = context(db, choice)
    asyncio.run(show_deferred(ctx))
    assert db.habr_get('1')['status'] == status
    assert bool(db.habr_deferred()) == (status == 'deferred')
    ctx.notifier.send.assert_awaited_with(message)
    logs = db.conn.execute("SELECT action FROM action_log WHERE module='habr'").fetchall()
    assert [row['action'] for row in logs] == ([metric] if metric else [])


@pytest.mark.parametrize('choice', ['decline', 'defer'])
def test_changed_during_choice(db, choice):
    insert(db)
    ctx = context(db)
    async def race(*args, **kwargs):
        assert db.habr_set_status('1', ('deferred',), 'applied')
        return choice
    ctx.notifier.triage.side_effect = race
    asyncio.run(show_deferred(ctx))
    assert db.habr_get('1')['status'] == 'applied'
    ctx.notifier.send.assert_awaited_with('Статус вакансии уже изменился.')
    assert not db.conn.execute("SELECT 1 FROM action_log WHERE module='habr'").fetchall()


def test_changed_before_review_is_skipped(db, monkeypatch):
    insert(db)
    rows = db.habr_deferred()
    assert db.habr_set_status('1', ('deferred',), 'applied')
    monkeypatch.setattr(db, 'habr_deferred', lambda: rows)
    ctx = context(db)
    asyncio.run(show_deferred(ctx))
    ctx.notifier.triage.assert_not_awaited()


def test_empty_and_daily_count(db):
    ctx = context(db)
    asyncio.run(show_deferred(ctx))
    ctx.notifier.triage.assert_not_awaited()
    ctx.notifier.send.assert_awaited_with('📭 Отложенных вакансий нет.')
    insert(db)
    insert(db, '2', 'matched')
    assert db.daily_summary_counts('0000', '9999')['deferred'] == 1


def test_bad_row_does_not_abort_review(db):
    insert(db, '1')
    insert(db, '2')
    db.conn.execute("UPDATE habr_vacancies SET analysis_info='invalid' WHERE habr_id='2'")
    db.conn.execute("UPDATE habr_vacancies SET created_at='9999' WHERE habr_id='2'")
    db.conn.commit()
    ctx = context(db)
    asyncio.run(show_deferred(ctx))
    assert ctx.notifier.triage.await_count == 1
    assert 'Recruiter' in ctx.notifier.triage.await_args.args[0]
    ctx.notifier.send.assert_any_await(
        'Не удалось показать отложенную вакансию Хабра, проверьте её вручную.\n'
        'https://example.com/job')
