import asyncio
import logging
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

import part_tg_outreach
from core import daily_summary
from core.config import Config
from core.db import DB
from part_hh import runner
from part_tg_outreach import tg_deferred_card, tg_deferred_options

CUTOFF = '2026-11-08T00:00:00+00:00'
OLD = '2026-11-01T00:00:00+00:00'


@pytest.fixture
def db(tmp_path):
    database = DB(tmp_path / 'cards.sqlite')
    yield database
    database.close()


def add_tg(db, ident, score, **fields):
    row_id = db.add_tg_vacancy('channel', ident, f'Recruiter vacancy {ident}', apply_method='telegram')
    is_test = fields.pop('is_test', 0)
    db.update_tg_vacancy(row_id, status='digested', match_score=score, **fields)
    db.conn.execute('UPDATE tg_vacancies SET created_at=?, is_test=? WHERE id=?', (OLD, is_test, row_id))
    return row_id


def add_hh(db, vid, score, status='matched'):
    db.add_hh(vid, 'Role', 'Company', 'https://example.com/' + vid, status=status)
    db.update_hh(vid, match_score=score)
    db.conn.execute('UPDATE hh_applications SET created_at=? WHERE vacancy_id=?', (OLD, vid))


def context(db, choices=()):
    return SimpleNamespace(db=db, notifier=SimpleNamespace(send=AsyncMock(), triage=AsyncMock(side_effect=choices)),
                           app=SimpleNamespace(cfg=Config(), profile_for=lambda key: SimpleNamespace(location='Белград')),
                           hh_running=False, hh_deferred_active=False, hh_stop_requested=False,
                           log=logging.getLogger('test'))


def test_query_score_order_limit_and_exclusions(db):
    high = add_tg(db, 1, 90)
    add_hh(db, 'middle', 85)
    add_tg(db, 2, 70)
    add_hh(db, 'unknown', None)
    for ident, fields in [(3, {'outreach_status': 'deferred'}), (4, {'outreach_status': 'declined'}),
                          (5, {'outreach_status': 'sent'}), (6, {'user_feedback': 'yes'}),
                          (7, {'is_test': 1})]:
        add_tg(db, ident, 99, **fields)
    add_hh(db, 'sent', 99, 'sent')
    rows = db.no_reaction_items(CUTOFF)
    assert [row['match_score'] for row in rows] == [90, 85, 70, None]
    assert rows[0]['id'] == high and rows[0]['vacancy_id'] is None
    assert rows[1]['vacancy_id'] == 'middle'
    assert len(db.no_reaction_items(CUTOFF, limit=2)) == 2


@pytest.mark.parametrize('choice', ['defer', 'decline'])
def test_mixed_cards_and_actions(db, choice):
    tg_id = add_tg(db, 1, 90)
    add_hh(db, '1', 80)
    items = db.no_reaction_items(CUTOFF)
    tg, hh = db.get_tg_vacancy(tg_id), db.hh_get('1')
    ctx = context(db, [choice, choice])
    asyncio.run(runner.show_no_reaction(ctx, items, 5, 3))
    calls = ctx.notifier.triage.await_args_list
    assert calls[0].args == ('✈️ TG: ' + tg_deferred_card(tg, 'Белград'), tg_deferred_options(tg))
    assert calls[1].args[0] == '🌐 HH: ' + runner._deferred_card(hh)
    assert calls[1].args[1] is runner.TRIAGE_OPTIONS
    assert calls[0].kwargs == {'header': 'Без реакции:'}
    assert calls[1].kwargs == {'header': 'Без реакции:', 'extra_rows': None}
    assert '5. Показываю 2' in ctx.notifier.send.await_args_list[0].args[0]
    assert not db.no_reaction_items(CUTOFF)
    assert not ctx.hh_deferred_active


@pytest.mark.parametrize('choice,status', [('manual', 'sent'), ('decline', 'declined')])
def test_hh_needs_manual_actions(db, choice, status):
    add_hh(db, 'manual', 80, 'needs_manual')
    db.update_hh('manual', skip_reason='ручной отклик')
    ctx = context(db, [choice])
    asyncio.run(runner.show_no_reaction(ctx, db.no_reaction_items(CUTOFF), 1, 3))
    assert ctx.notifier.triage.await_args.args[1] == [
        ('manual', '✅ Откликнулся вручную'), ('decline', '❌ Не интересно')]
    button = ctx.notifier.triage.await_args.kwargs['extra_rows'][0][0]
    assert button.text == '🌐 Открыть на HH'
    assert button.url == 'https://example.com/manual'
    row = db.hh_get('manual')
    assert row['status'] == status
    if choice == 'manual':
        assert row['applied_by'] == 'manual' and row['sent_at'] and row['skip_reason'] is None
        ctx.notifier.send.assert_any_await('✅ Отметил как отклик вручную.')
    else:
        assert row['skip_reason'] == 'не интересно (владелец)'
        ctx.notifier.send.assert_any_await('❌ Убрал.')
    assert not db.no_reaction_items(CUTOFF)


RETRY = ('retry', '🔁 Попробовать откликнуться ботом')
FOREIGN = runner.MANUAL_REASON_FOREIGN


def add_manual(db, vid, reason):
    add_hh(db, vid, 80, 'needs_manual')
    db.update_hh(vid, skip_reason=reason)


@pytest.mark.parametrize('reason,shown', [
    (FOREIGN, True),
    (runner.MANUAL_REASON_QUESTIONNAIRE, False),
    ('капча во время отклика — проверь «Мои отклики»', False),
    ('Процесс остановился во время отклика; проверь HH перед повтором', False),
    ('любой detail от HH', False),
    ('', False),
    (None, False),
])
def test_retry_button_only_for_safe_reasons(db, reason, shown):
    assert runner.can_retry_manual(reason) is shown
    add_manual(db, 'v', reason)
    ctx = context(db, ['decline'])
    asyncio.run(runner.show_no_reaction(ctx, db.no_reaction_items(CUTOFF), 1, 3))
    assert (RETRY in ctx.notifier.triage.await_args.args[1]) is shown


def test_hh_needs_manual_retry_requeues_and_applies(db, monkeypatch):
    add_manual(db, 'manual', FOREIGN)
    seen = {}

    async def apply(ctx_, vid, dry_run):
        seen['status'] = db.hh_get(vid)['status']
        db.update_hh(vid, status='sent')

    monkeypatch.setattr(runner, 'apply_single', apply)
    log = Mock()
    monkeypatch.setattr(db, 'log', log)
    ctx = context(db, ['retry'])
    asyncio.run(runner.show_no_reaction(ctx, db.no_reaction_items(CUTOFF), 1, 3))
    assert seen['status'] == 'matched'
    assert db.hh_get('manual')['status'] == 'sent'
    log.assert_called_once_with('hh', 'manual_retry', target='manual', result='ok')
    assert not ctx.hh_deferred_active


@pytest.mark.parametrize('after', ['matched', 'failed', 'drafted'])
def test_hh_retry_failure_restores_needs_manual_with_old_reason(db, monkeypatch, after):
    add_manual(db, 'manual', FOREIGN)

    async def apply(ctx_, vid, dry_run):
        db.update_hh(vid, status=after, skip_reason='шум')

    monkeypatch.setattr(runner, 'apply_single', apply)
    ctx = context(db, ['retry'])
    asyncio.run(runner.show_no_reaction(ctx, db.no_reaction_items(CUTOFF), 1, 3))
    row = db.hh_get('manual')
    assert row['status'] == 'needs_manual' and row['skip_reason'] == FOREIGN
    ctx.notifier.send.assert_any_await('🔁 Повтор не удался — вакансия осталась в ручных (причина прежняя).')


@pytest.mark.parametrize('after,reason', [
    ('sent', None), ('declined', 'x'), ('deferred', 'x'), ('skipped', 'уже откликались'),
    ('needs_manual', 'анкета работодателя')])
def test_hh_retry_meaningful_result_not_overwritten(db, monkeypatch, after, reason):
    add_manual(db, 'manual', FOREIGN)

    async def apply(ctx_, vid, dry_run):
        db.update_hh(vid, status=after, skip_reason=reason)

    monkeypatch.setattr(runner, 'apply_single', apply)
    ctx = context(db, ['retry'])
    asyncio.run(runner.show_no_reaction(ctx, db.no_reaction_items(CUTOFF), 1, 3))
    row = db.hh_get('manual')
    assert row['status'] == after and row['skip_reason'] == reason


@pytest.mark.parametrize('meta,text', [
    ('hh_blocked', 'HH на паузе из-за блока'),
    ('hh_markup_broken', runner.block.MARKUP_PAUSE_NOTICE)])
def test_hh_retry_paused_keeps_status(db, monkeypatch, meta, text):
    add_manual(db, 'manual', FOREIGN)
    db.set_meta(meta, '1')
    apply = AsyncMock()
    monkeypatch.setattr(runner, 'apply_single', apply)
    ctx = context(db, ['retry'])
    asyncio.run(runner.show_no_reaction(ctx, db.no_reaction_items(CUTOFF), 1, 3))
    row = db.hh_get('manual')
    assert row['status'] == 'needs_manual' and row['skip_reason'] == FOREIGN
    apply.assert_not_awaited()
    assert text in ctx.notifier.send.await_args.args[0]


def test_hh_retry_stop_requested_keeps_status(db, monkeypatch):
    add_manual(db, 'manual', FOREIGN)
    apply = AsyncMock()
    monkeypatch.setattr(runner, 'apply_single', apply)
    ctx = context(db)

    async def triage(*args, **kwargs):
        ctx.hh_stop_requested = True
        return 'retry'

    ctx.notifier.triage.side_effect = triage
    asyncio.run(runner.show_no_reaction(ctx, db.no_reaction_items(CUTOFF), 1, 3))
    assert db.hh_get('manual')['status'] == 'needs_manual'
    apply.assert_not_awaited()


def test_hh_needs_manual_without_url_has_no_extra_rows(db):
    add_manual(db, 'nourl', FOREIGN)
    db.conn.execute("UPDATE hh_applications SET url=NULL WHERE vacancy_id='nourl'")
    ctx = context(db, ['decline'])
    asyncio.run(runner.show_no_reaction(ctx, db.no_reaction_items(CUTOFF), 1, 3))
    assert ctx.notifier.triage.await_args.kwargs['extra_rows'] is None


def test_hh_needs_manual_retry_race_reports_changed(db, monkeypatch):
    add_manual(db, 'race', FOREIGN)
    apply = AsyncMock()
    monkeypatch.setattr(runner, 'apply_single', apply)
    ctx = context(db)

    async def triage(*args, **kwargs):
        db.update_hh('race', status='sent')
        return 'retry'

    ctx.notifier.triage.side_effect = triage
    asyncio.run(runner.show_no_reaction(ctx, db.no_reaction_items(CUTOFF), 1, 3))
    assert db.hh_get('race')['status'] == 'sent'
    apply.assert_not_awaited()
    ctx.notifier.send.assert_any_await('Статус вакансии уже изменился.')


@pytest.mark.parametrize('status', ['needs_manual', 'matched', 'sent'])
def test_hh_restore_needs_manual_guard(db, status):
    add_hh(db, 'g', 80, status)
    ok = db.hh_restore_needs_manual('g', 'r', ('matched', 'failed'))
    assert ok is (status == 'matched')
    assert (db.hh_get('g')['skip_reason'] == 'r') is ok
    assert not db.hh_restore_needs_manual('g', 'r', ())


@pytest.mark.parametrize('status', ['matched', 'drafted', 'deferred', 'sent', 'declined'])
def test_hh_requeue_guards_other_statuses(db, status):
    add_hh(db, 'guard', 80, status)
    before = dict(db.hh_get('guard'))
    assert not db.hh_requeue_if_needs_manual('guard')
    assert dict(db.hh_get('guard')) == before


@pytest.mark.parametrize('choice,event,method', [
    ('manual', 'manual_applied', 'hh_mark_manual_if_needs_manual'),
    ('decline', 'declined', 'hh_decline_if_needs_manual'),
])
@pytest.mark.parametrize('updated', [True, False])
def test_hh_needs_manual_logs_only_updated(db, monkeypatch, choice, event, method, updated):
    add_hh(db, '123', 80, 'needs_manual')
    monkeypatch.setattr(db, method, Mock(return_value=updated))
    log = Mock()
    monkeypatch.setattr(db, 'log', log)
    ctx = context(db, [choice])
    asyncio.run(runner.show_no_reaction(ctx, db.no_reaction_items(CUTOFF), 1, 3))
    getattr(db, method).assert_called_once_with('123')
    if updated:
        log.assert_called_once_with('hh', event, target='123', result='ok')
    else:
        log.assert_not_called()


@pytest.mark.parametrize('choice,status', [('manual', 'sent'), ('decline', 'declined')])
def test_tg_needs_manual_actions(db, monkeypatch, choice, status):
    row_id = add_tg(db, 1, 90, outreach_status='needs_manual')
    outreach = AsyncMock()
    monkeypatch.setattr(part_tg_outreach, 'outreach_task', outreach)
    ctx = context(db, [choice])
    asyncio.run(runner.show_no_reaction(ctx, db.no_reaction_items(CUTOFF), 1, 3))
    assert ctx.notifier.triage.await_args.args[1] == [
        ('manual', '✅ Откликнулся вручную'), ('decline', '🚫 Не интересно')]
    row = db.get_tg_vacancy(row_id)
    assert row['outreach_status'] == status
    if choice == 'manual':
        assert row['outreach_by'] == 'manual'
        ctx.notifier.send.assert_any_await('✅ Отметил как отклик вручную.')
    assert not db.no_reaction_items(CUTOFF)
    outreach.assert_not_awaited()


@pytest.mark.parametrize('status', ['matched', 'drafted', 'deferred', 'sent', 'declined'])
def test_hh_needs_manual_guards_other_statuses(db, status):
    add_hh(db, 'guard', 80, status)
    before = dict(db.hh_get('guard'))
    assert not db.hh_mark_manual_if_needs_manual('guard')
    assert not db.hh_decline_if_needs_manual('guard')
    assert dict(db.hh_get('guard')) == before


def test_hh_pre_send_guards_exclude_needs_manual(db):
    add_hh(db, 'guard', 80, 'needs_manual')
    before = dict(db.hh_get('guard'))
    assert not db.hh_decline_if_pre_send('guard')
    assert not db.hh_update_pre_send('guard', status='deferred')
    assert dict(db.hh_get('guard')) == before


@pytest.mark.parametrize('choice', ['manual', 'decline'])
def test_hh_needs_manual_changed_during_triage(db, choice):
    add_hh(db, 'race', 80, 'needs_manual')
    items = db.no_reaction_items(CUTOFF)
    ctx = context(db)

    async def triage(*args, **kwargs):
        db.update_hh('race', status='sent')
        return choice

    ctx.notifier.triage.side_effect = triage
    asyncio.run(runner.show_no_reaction(ctx, items, 1, 3))
    assert db.hh_get('race')['status'] == 'sent'
    ctx.notifier.send.assert_any_await('Статус вакансии уже изменился.')


def test_tg_manual_failed_update_reports_changed(db, monkeypatch):
    row_id = add_tg(db, 1, 90, outreach_status='needs_manual')

    def failed_update(*args):
        assert part_tg_outreach._send_lock.locked()
        return False

    monkeypatch.setattr(db, 'tg_mark_applied_manual', failed_update)
    ctx = context(db, ['manual'])
    asyncio.run(runner.show_no_reaction(ctx, db.no_reaction_items(CUTOFF), 1, 3))
    assert db.get_tg_vacancy(row_id)['outreach_status'] == 'needs_manual'
    ctx.notifier.send.assert_any_await('Статус вакансии уже изменился.')


def test_tg_feedback_during_triage_skips_defer(db):
    row_id = add_tg(db, 1, 90)
    items = db.no_reaction_items(CUTOFF)
    ctx = context(db)

    async def triage(*args, **kwargs):
        db.update_tg_vacancy(row_id, user_feedback='yes')
        return 'defer'

    ctx.notifier.triage.side_effect = triage
    asyncio.run(runner.show_no_reaction(ctx, items, 1, 3))
    assert db.get_tg_vacancy(row_id)['outreach_status'] is None
    ctx.notifier.send.assert_any_await('Статус вакансии уже изменился.')


@pytest.mark.parametrize('choice,status', [('defer', 'deferred'), ('decline', 'declined')])
def test_tg_triage_update_holds_send_lock(db, monkeypatch, choice, status):
    row_id = add_tg(db, 1, 90)
    items = db.no_reaction_items(CUTOFF)
    update = db.update_tg_vacancy

    def locked_update(*args, **kwargs):
        assert part_tg_outreach._send_lock.locked()
        return update(*args, **kwargs)

    monkeypatch.setattr(db, 'update_tg_vacancy', locked_update)
    ctx = context(db, [choice])
    asyncio.run(runner.show_no_reaction(ctx, items, 1, 3))
    assert db.get_tg_vacancy(row_id)['outreach_status'] == status


def test_empty_guard_and_stale(db):
    add_hh(db, '1', 80)
    items = db.no_reaction_items(CUTOFF)
    db.update_hh('1', status='sent')
    ctx = context(db)
    asyncio.run(runner.show_no_reaction(ctx, items, 1, 3))
    ctx.notifier.triage.assert_not_awaited()
    asyncio.run(runner.show_no_reaction(ctx, [], 0, 3))
    ctx.notifier.send.assert_any_await('⏳ Без реакции — пусто.')
    ctx.hh_deferred_active = True
    asyncio.run(runner.show_no_reaction(ctx, items, 1, 3))
    ctx.notifier.send.assert_awaited_with('Просмотр отложенных уже идёт.')
    assert ctx.hh_deferred_active


def test_callback_schedules_cards(monkeypatch):
    async def run():
        handlers = []
        dp = SimpleNamespace(callback_query=SimpleNamespace(register=lambda *args: handlers.append(args[0])),
                             message=SimpleNamespace(register=Mock()))
        metrics = SimpleNamespace(daily_summary_enabled=True, daily_summary_time='09:00',
                                  no_reaction_days=3, no_reaction_since='')
        cfg = SimpleNamespace(metrics=metrics, general=SimpleNamespace(timezone='UTC'))
        items = [{'source': 'hh'}]
        db = SimpleNamespace(no_reaction_items=Mock(return_value=items), no_reaction=Mock(return_value={'total': 4}))
        ctx = SimpleNamespace(app=SimpleNamespace(cfg=cfg), db=db, scheduler=SimpleNamespace(add_job=Mock()),
                              notifier=SimpleNamespace(dp=dp, owner_id=1))
        started = asyncio.Event()
        release = asyncio.Event()

        async def show(actual_ctx, actual_items, total, days):
            assert (actual_ctx, actual_items, total, days) == (ctx, items, 4, 3)
            started.set()
            await release.wait()

        monkeypatch.setattr(runner, 'show_no_reaction', show)
        await daily_summary.setup(ctx)
        cb = SimpleNamespace(answer=AsyncMock())
        await asyncio.wait_for(handlers[1](cb), timeout=1)
        await asyncio.wait_for(started.wait(), timeout=1)
        cb.answer.assert_awaited_once()
        assert db.no_reaction.call_args.args == db.no_reaction_items.call_args.args
        release.set()
        await asyncio.sleep(0)

    asyncio.run(run())
