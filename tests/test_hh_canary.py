import asyncio
import logging
import random
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, Mock

import pytest

import part_hh
from core.config import NegationCfg
from core.db import DB
from part_hh import apply, block, canary, canary_io, parser, runner


def facts(kind='vacancy', **changes):
    counts = {m.key: 1 for m in canary.MARKERS[kind]}
    counts['applicant_menu'] = 1
    values = dict(kind=kind, counts=counts, http_status=200, not_found=False,
                  archived=False, already_applied=False)
    values.update(changes)
    return canary.PageFacts(**values)


def test_selector_constants():
    assert canary.MARKERS['vacancy'][0].selector == parser.SEL_VAC_TITLE
    assert canary.MARKERS['vacancy'][1].selector == parser.SEL_DESCRIPTION
    assert canary.MARKERS['vacancy'][2].selector == apply.SEL_RESPOND
    assert canary.MODAL_LETTER_MARKER.selector == apply.SEL_LETTER_INPUT


@pytest.mark.parametrize('kind', ['vacancy', 'negotiations', 'resumes'])
def test_evaluate_ok_and_broken(kind):
    item = facts(kind)
    assert canary.evaluate(item).status == 'ok'
    marker = canary.MARKERS[kind][-1]
    item.counts[marker.key] = 0
    verdict = canary.evaluate(item)
    assert verdict.status == 'broken' and verdict.missing == (marker,)
    assert verdict.code == 'broken'


@pytest.mark.parametrize('changes', [dict(error='TimeoutError'), dict(http_status=404),
    dict(not_found=True), dict(archived=True), dict(already_applied=True)])
def test_inconclusive(changes):
    assert canary.evaluate(facts(**changes)).status == 'inconclusive'


@pytest.mark.parametrize('key', ['applicant_menu', 'vacancy_title'])
def test_missing_login_or_title_is_inconclusive(key):
    item = facts()
    item.counts[key] = 0
    assert canary.evaluate(item).status == 'inconclusive'


def test_reports_and_text():
    item = facts()
    item.counts['respond_button'] = 0
    broken = canary.evaluate(item)
    report = canary.CanaryReport((broken,))
    assert report.status == 'broken'
    assert canary.CanaryReport(()).status == 'inconclusive'
    assert canary.CanaryReport((canary.evaluate(facts()),)).status == 'ok'
    assert canary.CanaryReport((broken, canary.evaluate(facts(error='x')))).status == 'broken'
    assert canary.format_broken_alert(report, 'data/hh_snapshots/canary_20261109-1432') == (
        '⚠️ HH поменял разметку: нет «кнопка «Откликнуться»» (страница вакансии)\n'
        'Авто-отклик на паузе: отправка откликов заблокирована, скрининг и няня работают.\n'
        'Снимок: data/hh_snapshots/canary_20261109-1432')
    item.counts['vacancy_description'] = 0
    multi = canary.format_broken_alert(canary.CanaryReport((canary.evaluate(item),)), 'p')
    assert multi.startswith('⚠️ HH поменял разметку:\n• нет «описание вакансии» (страница вакансии)\n• нет «кнопка «Откликнуться»»')
    assert canary.format_inconclusive(canary.CanaryReport((canary.evaluate(facts(error='x')),))) == 'ℹ️ Канарейка HH: проверка не выполнена (x). Авто-отклик не трогаю.'
    assert canary.format_recovered() == '✅ Канарейка HH: разметка снова на месте. Авто-отклик всё ещё на паузе — сними кнопкой или /hh_on.'
    assert canary.format_modal_alert('url', 'shot').endswith('Вакансия: url\nСкриншот: shot')
    assert not canary.format_modal_alert('url', '').endswith('Скриншот: ')


@pytest.mark.parametrize('body, result', [('Вакансия в архиве', (False, True)),
    ('вакансия закрыта', (False, True)), ('больше не принимает отклики', (False, True)),
    ('такой страницы нет', (True, False)), ('страница не найдена', (True, False)),
    ('вакансия удалена', (True, False)), ('вакансия в архивеологическом музее, архивы', (False, False))])
def test_flags(body, result):
    assert canary.vacancy_page_flags(body) == result


@pytest.mark.parametrize('hour,last,day,lower', [(8, None, 9, 10), (15, None, 9, 15),
    (21, None, 10, 10), (8, '2026-11-09', 10, 10)])
def test_schedule(hour, last, day, lower):
    now = datetime(2026, 11, 9, hour, tzinfo=UTC)
    result = canary.pick_run_time(now, last, [10, 20], random.Random(1))
    assert result.tzinfo is not None and result.day == day and lower <= result.hour < 20


def test_rotation():
    assert canary.runs_to_delete(['canary_20261109-1200', 'canary_20261108-1200', 'negotiations_p0.html', 'vacancy_sent_137647162.html'], 1) == ['canary_20261108-1200']
    assert canary.should_retry('inconclusive') and not canary.should_retry('broken')


class MetaDB:
    def __init__(self):
        self.meta = {}
        self.log = Mock()
        self.update_hh = Mock()
    def get_meta(self, key):
        return self.meta.get(key)
    def set_meta(self, key, value):
        self.meta[key] = value
    def hh_canary_candidates(self, limit=2):
        return ['1', '2'][:limit]
    def hh_has_sent(self):
        return True


def context():
    hh = SimpleNamespace(base_url='https://hh.ru', canary_keep_runs=7)
    cfg = SimpleNamespace(tg_monitor=SimpleNamespace(filter=SimpleNamespace(negation=NegationCfg())), hh=hh, general=SimpleNamespace(timezone='UTC'), resumes=[])
    db = MetaDB()
    db.set_meta('hh_resume_ids', '{"default":"id"}')
    return SimpleNamespace(db=db, log=logging.getLogger(__name__), hh_running=False,
                           app=SimpleNamespace(cfg=cfg), notifier=SimpleNamespace(send=AsyncMock()))


def test_markup_pause_dedup_and_clear():
    ctx = context()
    async def run():
        await block.report_markup_broken(ctx, text='one', source='canary')
        await block.report_markup_broken(ctx, text='two', source='modal')
    asyncio.run(run())
    assert block.markup_paused(ctx) and ctx.notifier.send.await_count == 1
    assert ctx.db.get_meta('hh_markup_broken_source') == 'canary'
    assert ctx.notifier.send.await_args.kwargs['reply_markup'].inline_keyboard[0][0].callback_data == 'hhmarkup:resume'
    block.clear_markup_pause(ctx)
    assert not block.markup_paused(ctx)
    assert not ctx.db.get_meta('hh_markup_broken_source')


class FakePage:
    def __init__(self, *, missing='', archived=False, error=False, login=False):
        self.missing, self.archived, self.error, self.login = missing, archived, error, login
        self.urls = []
        self.url = ''
    async def goto(self, url, **kwargs):
        self.urls.append(url)
        self.url = 'https://hh.ru/account/login' if self.login else url
        if self.error and url.endswith('/negotiations'):
            raise TimeoutError()
        return SimpleNamespace(status=200)
    async def wait_for_timeout(self, ms):
        pass
    async def content(self):
        return '<html></html>'
    def locator(self, selector):
        async def count():
            if selector == "[data-qa='vacancy-response-link-top-again']":
                return 0
            return int(selector != self.missing)
        async def inner_text():
            return 'Вакансия в архиве' if self.archived and self.url.endswith('/1') else 'Вакансия'
        return SimpleNamespace(count=count, inner_text=inner_text)


def execute_canary(monkeypatch, tmp_path, page, state=False):
    ctx = context()
    @asynccontextmanager
    async def guarded(_ctx):
        yield page
    monkeypatch.setattr(canary_io.runner, '_guarded_page', guarded)
    monkeypatch.setattr(canary_io, 'SNAPSHOT_ROOT', tmp_path)
    monkeypatch.setattr(canary_io, '_sleep', AsyncMock())
    monkeypatch.setattr(parser, 'is_blocked', AsyncMock(return_value=state))
    monkeypatch.setattr(canary_io.browser, 'is_logged_out', AsyncMock(return_value=False))
    report = asyncio.run(canary_io.run_canary(ctx))
    return ctx, report


def test_canary_ok_saves_pages(monkeypatch, tmp_path):
    ctx, report = execute_canary(monkeypatch, tmp_path, FakePage())
    assert report.status == 'ok' and len(list(tmp_path.glob('canary_*/*.html'))) == 3
    assert not block.markup_paused(ctx)


def test_canary_missing_respond(monkeypatch, tmp_path):
    ctx, report = execute_canary(monkeypatch, tmp_path, FakePage(missing=apply.SEL_RESPOND))
    assert report.status == 'broken' and block.markup_paused(ctx)
    assert ctx.notifier.send.await_count == 1


@pytest.mark.parametrize('state', [True, None])
def test_canary_block_or_unknown(monkeypatch, tmp_path, state):
    ctx, report = execute_canary(monkeypatch, tmp_path, FakePage(), state)
    assert report.status == 'inconclusive' and not block.markup_paused(ctx)
    assert bool(ctx.db.get_meta('hh_blocked')) is (state is True)


def test_canary_login(monkeypatch, tmp_path):
    ctx, report = execute_canary(monkeypatch, tmp_path, FakePage(login=True))
    assert report.status == 'inconclusive' and ctx.db.get_meta('hh_blocked')
    assert not block.markup_paused(ctx)


def test_canary_archived_then_next(monkeypatch, tmp_path):
    page = FakePage(archived=True)
    _, report = execute_canary(monkeypatch, tmp_path, page)
    assert report.status == 'ok' and page.urls[1].endswith('/vacancy/2')


def test_canary_page_exception(monkeypatch, tmp_path):
    ctx, report = execute_canary(monkeypatch, tmp_path, FakePage(error=True))
    assert report.status == 'inconclusive' and not block.markup_paused(ctx)


def test_result_failure_sets_pause():
    ctx = context()
    asyncio.run(runner._handle_apply_result(ctx, '1', 'title', 'url',
        {'status': 'failed', 'detail': 'missing', 'markup_missing': 'letter_field'}, ''))
    ctx.db.update_hh.assert_called_once_with('1', status='failed', skip_reason='missing')
    assert block.markup_paused(ctx)
    assert ctx.db.get_meta('hh_markup_broken_source') == 'modal'


def test_cycle_send_guard():
    ctx = context()
    ctx.db.set_meta('hh_markup_broken', 'now')
    asyncio.run(runner.run_hh_cycle(ctx, dry_run=False))
    ctx.notifier.send.assert_awaited_once_with(block.MARKUP_PAUSE_NOTICE)


def test_screening_ignores_markup_pause():
    ctx = context()
    ctx.app.cfg.hh.search = SimpleNamespace(professional_role=[1])
    ctx.db.set_meta('hh_markup_broken', 'now')
    ctx.textgen = None
    asyncio.run(runner.run_hh_cycle(ctx, dry_run=False, screen_only=True))
    ctx.notifier.send.assert_not_awaited()


def test_callbacks_guard_before_changes(monkeypatch):
    from core import background
    ctx = context()
    handlers = {}
    def register(fn, *filters):
        handlers[fn.__name__] = fn
    ctx.notifier.dp = SimpleNamespace(message=SimpleNamespace(register=register),
                                      callback_query=SimpleNamespace(register=register))
    ctx.notifier.owner_id = 1
    ctx.db.set_meta('hh_markup_broken', 'now')
    ctx.db.hh_begin_apply = Mock()
    monkeypatch.setattr(background, 'start_background_loop', Mock())
    asyncio.run(part_hh.setup(ctx))
    for name, data in [('on_apply_cb', 'hhapply:1'), ('on_tg_hh_cb', 'tghh:1:2')]:
        cb = SimpleNamespace(data=data, answer=AsyncMock(), message=SimpleNamespace(edit_reply_markup=AsyncMock()))
        asyncio.run(handlers[name](cb))
        cb.answer.assert_awaited_once_with(block.MARKUP_PAUSE_NOTICE, show_alert=True)
        cb.message.edit_reply_markup.assert_not_awaited()
    ctx.db.hh_begin_apply.assert_not_called()


def test_smoke_hh_callback_never_applies(monkeypatch):
    from core import background
    ctx = context()
    handlers = {}
    def register(fn, *filters):
        handlers[fn.__name__] = fn
    ctx.notifier.dp = SimpleNamespace(message=SimpleNamespace(register=register),
                                     callback_query=SimpleNamespace(register=register))
    ctx.notifier.owner_id = 1
    ctx.db.get_tg_vacancy = Mock(return_value={'is_test': 1})
    monkeypatch.setattr(background, 'start_background_loop', Mock())
    monkeypatch.setattr(part_hh, 'paused', lambda ctx: False)
    apply = AsyncMock()
    monkeypatch.setattr(part_hh, 'apply_from_tg', apply)
    asyncio.run(part_hh.setup(ctx))
    cb = SimpleNamespace(data='tghh:1:2', answer=AsyncMock())
    asyncio.run(handlers['on_tg_hh_cb'](cb))
    assert 'отклик НЕ выполняется' in cb.answer.await_args.args[0]
    apply.assert_not_awaited()


def test_candidates(tmp_path):
    db = DB(tmp_path / 'test.db')
    for vacancy, status, reason, created in [('1', 'matched', None, '2026-01-01'),
            ('2', 'deferred', None, '2026-01-02'), ('3', 'sent', None, '2026-01-03'),
            ('4', 'skipped', 'уже откликались', '2026-01-04'), ('abc', 'matched', None, '2026-01-05')]:
        db.conn.execute('INSERT INTO hh_applications (vacancy_id, status, skip_reason, created_at) VALUES (?, ?, ?, ?)',
                        (vacancy, status, reason, created))
    db.conn.commit()
    assert db.hh_canary_candidates() == ['2', '1']
    assert db.hh_has_sent()
    db.conn.execute("DELETE FROM hh_applications WHERE status='sent'")
    db.conn.commit()
    assert not db.hh_has_sent()


@pytest.mark.parametrize('kind', ['negotiations', 'resumes'])
def test_empty_database_is_inconclusive(kind):
    item = facts(kind, expect_items=False)
    item.counts[canary.MARKERS[kind][0].key] = 0
    verdict = canary.evaluate(item)
    assert verdict.status == 'inconclusive'
    assert verdict.reason == 'нет данных для сверки (пусто в БД)'


@pytest.mark.parametrize('hours', [[-1, 10], [10, 10], [20, 10], [10, 25]])
def test_invalid_canary_hours(hours):
    from core.config import HhCfg

    with pytest.raises(ValueError):
        HhCfg(canary_hours=hours)


def test_pause_survives_notification_failure(caplog):
    ctx = context()
    ctx.notifier.send.side_effect = RuntimeError('delivery')
    asyncio.run(block.report_markup_broken(ctx, text='broken', source='canary'))
    assert block.markup_paused(ctx)
    assert 'delivery failed' in caplog.text


@pytest.mark.parametrize('status', ['drafted', 'matched', 'sent'])
def test_defer_only_drafted(status):
    ctx = context()
    ctx.db.hh_get = Mock(return_value={'status': status})
    ctx.db.hh_update_pre_send = Mock(return_value=True)
    asyncio.run(runner._defer_markup_draft(ctx, '1'))
    assert ctx.db.hh_update_pre_send.call_count == (status == 'drafted')
    assert '/deferred' in ctx.notifier.send.await_args.args[0]


def test_pause_reason_suppresses_notification():
    paused = canary.CanaryReport((canary_io._inconclusive('vacancy', 'paused', 'changed text'),))
    busy = canary.CanaryReport((canary_io._inconclusive('vacancy', 'busy', 'changed text'),))
    assert not canary_io._should_notify(paused)
    assert canary_io._only_reason(busy, 'busy')


def test_single_missing_button_inconclusive(monkeypatch, tmp_path):
    monkeypatch.setattr(MetaDB, 'hh_canary_candidates', lambda self, limit: ['1'])
    ctx, report = execute_canary(monkeypatch, tmp_path, FakePage(missing=apply.SEL_RESPOND))
    assert report.status == 'inconclusive'
    assert 'вторая' in report.verdicts[0].reason
    assert not block.markup_paused(ctx)


def test_markup_pause_set_before_unlock(monkeypatch, tmp_path):
    page = FakePage(missing=apply.SEL_RESPOND)
    ctx = context()
    @asynccontextmanager
    async def guarded(_ctx):
        yield page
        assert block.markup_paused(ctx)
    monkeypatch.setattr(canary_io.runner, '_guarded_page', guarded)
    monkeypatch.setattr(canary_io, 'SNAPSHOT_ROOT', tmp_path)
    monkeypatch.setattr(canary_io, '_sleep', AsyncMock())
    monkeypatch.setattr(parser, 'is_blocked', AsyncMock(return_value=False))
    monkeypatch.setattr(canary_io.browser, 'is_logged_out', AsyncMock(return_value=False))
    assert asyncio.run(canary_io.run_canary(ctx)).status == 'broken'


@pytest.mark.parametrize('toggle_fails', [False, True])
def test_toggle_failure_is_not_markup_missing(monkeypatch, tmp_path, toggle_fails, caplog):
    page = MagicMock(url='https://hh.ru/vacancy/123', goto=AsyncMock(), wait_for_timeout=AsyncMock())
    page.locator.return_value.inner_text = AsyncMock(return_value='description')
    page.locator.return_value.first.count = AsyncMock(return_value=0)
    toggle = MagicMock(count=AsyncMock(return_value=1), is_visible=AsyncMock(return_value=True),
                       click=AsyncMock(side_effect=RuntimeError('transient') if toggle_fails else None))
    default = page.locator.return_value
    page.locator.side_effect = lambda selector: SimpleNamespace(first=toggle) if selector == apply.SEL_LETTER_TOGGLE else default
    monkeypatch.setattr(apply, 'is_blocked', AsyncMock(return_value=False))
    monkeypatch.setattr(apply, 'is_logged_out', AsyncMock(return_value=False))
    monkeypatch.setattr(apply, '_visible_match', AsyncMock(side_effect=[MagicMock(click=AsyncMock()), None]))
    monkeypatch.setattr(apply, '_wait_for_response_state', AsyncMock(return_value='letter_form'))
    monkeypatch.setattr(apply, '_shot', AsyncMock(return_value=''))
    monkeypatch.setattr(apply, '_LETTER_FIELD_TIMEOUT_MS', 0)
    result = asyncio.run(apply.apply_to_vacancy(page, page.url, 'letter', tmp_path, dry_run=False))
    assert result.get('markup_missing') == (None if toggle_fails else 'letter_field')
    if toggle_fails:
        assert 'тоггл письма не нажался (RuntimeError)' in caplog.text


def test_busy_does_not_consume_retry(monkeypatch):
    from datetime import timedelta

    clock = [datetime(2026, 11, 9, 10, tzinfo=UTC)]
    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return clock[0]
    class StopLoop(Exception):
        pass
    ctx = context()
    ctx.monitoring_active = True
    ctx.app.cfg.hh.canary_enabled = True
    ctx.app.cfg.hh.canary_hours = [10, 20]
    reports = [canary.CanaryReport((canary_io._inconclusive('vacancy', code, reason),))
               for code, reason in [('busy', 'HH занят'), ('busy', 'HH занят'),
                                    ('error', 'TimeoutError'), ('error', 'TimeoutError')]]
    run = AsyncMock(side_effect=reports)
    async def sleep(_ctx, _name, seconds, _reason):
        clock[0] += timedelta(seconds=seconds)
    def pick_time(now, last, *args):
        if last:
            raise StopLoop()
        return now
    monkeypatch.setattr(canary_io, 'datetime', Clock)
    monkeypatch.setattr(canary_io.canary, 'pick_run_time', pick_time)
    monkeypatch.setattr(canary_io, 'run_canary', run)
    monkeypatch.setattr(canary_io, 'background_sleep', sleep)
    monkeypatch.setattr(canary_io, 'mark_progress', Mock())
    with pytest.raises(StopLoop):
        asyncio.run(canary_io.canary_loop(ctx))
    assert run.await_count == 4
    ctx.notifier.send.assert_awaited_once_with(canary.format_inconclusive(reports[-1]))


@pytest.mark.parametrize('changes,code', [
    ({'error': 'timeout'}, 'error'), ({'http_status': 404}, 'http'),
    ({'archived': True}, 'vacancy_unavailable'),
])
def test_verdict_codes(changes, code):
    assert canary.evaluate(facts(**changes)).code == code
    assert canary.evaluate(facts()).code == 'ok'


def test_manual_reports_ok_and_pause_source():
    ctx = context()
    report = canary.CanaryReport(tuple(canary.evaluate(facts(kind))
                                       for kind in ('vacancy', 'negotiations', 'resumes')))
    asyncio.run(canary_io._handle_report(ctx, report, manual=True))
    assert ctx.notifier.send.await_args.args[0] == (
        '✅ Канарейка HH: разметка на месте (страница вакансии, мои отклики, мои резюме).')
    ctx.db.set_meta('hh_markup_broken', 'pause')
    ctx.db.set_meta('hh_markup_broken_source', 'modal')
    ctx.notifier.send.reset_mock()
    asyncio.run(canary_io._handle_report(ctx, report))
    ctx.notifier.send.assert_not_awaited()
    asyncio.run(canary_io._handle_report(ctx, report, manual=True))
    assert 'канарейка её не проверяет' in ctx.notifier.send.await_args.args[0]
    assert 'reply_markup' in ctx.notifier.send.await_args.kwargs
    ctx.db.set_meta('hh_markup_broken_source', 'canary')
    ctx.notifier.send.reset_mock()
    asyncio.run(canary_io._handle_report(ctx, report))
    ctx.notifier.send.assert_awaited_once()
    assert ctx.notifier.send.await_args.args[0] == canary.format_recovered()


def test_manual_paused_and_broken_already_paused(monkeypatch, tmp_path):
    ctx = context()
    ctx.db.set_meta('hh_blocked', 'blocked')
    report = asyncio.run(canary_io.run_canary(ctx, manual=True))
    ctx.notifier.send.assert_awaited_once_with(canary.format_inconclusive(report))
    ctx.db.set_meta('hh_blocked', '')
    ctx.db.set_meta('hh_markup_broken', 'existing')
    ctx.db.set_meta('hh_markup_broken_source', 'modal')
    ctx.notifier.send.reset_mock()
    page = FakePage(missing=apply.SEL_RESPOND)
    @asynccontextmanager
    async def guarded(_ctx):
        yield page
    monkeypatch.setattr(runner, '_guarded_page', guarded)
    monkeypatch.setattr(canary_io, 'SNAPSHOT_ROOT', tmp_path)
    monkeypatch.setattr(canary_io, '_sleep', AsyncMock())
    monkeypatch.setattr(parser, 'is_blocked', AsyncMock(return_value=False))
    monkeypatch.setattr(canary_io.browser, 'is_logged_out', AsyncMock(return_value=False))
    report = asyncio.run(canary_io.run_canary(ctx, manual=True))
    assert report.status == 'broken'
    assert ctx.db.get_meta('hh_markup_broken') == 'existing'
    assert ctx.db.get_meta('hh_markup_broken_source') == 'modal'
    assert ctx.notifier.send.await_count == 1
    assert ctx.notifier.send.await_args.args[0].startswith('⚠️ HH поменял разметку:')


def test_notification_failure_and_invalid_resume_cache(monkeypatch, tmp_path, caplog):
    ctx = context()
    ctx.notifier.send.side_effect = RuntimeError('telegram')
    report = canary.CanaryReport((canary_io._inconclusive('vacancy', 'busy', 'HH занят'),))
    asyncio.run(canary_io._handle_report(ctx, report, manual=True))
    assert 'notification failed' in caplog.text
    monkeypatch.setattr(MetaDB, 'get_meta', lambda self, key: '{' if key == 'hh_resume_ids' else None)
    execute_canary(monkeypatch, tmp_path, FakePage())
    assert 'invalid cached resume IDs' in caplog.text
    assert any(record.exc_info for record in caplog.records if 'resume IDs' in record.message)


@pytest.mark.parametrize('overshoot,expected', [(5, 1), (10, 0)])
def test_schedule_overshoot_and_crash_stamp(monkeypatch, overshoot, expected):
    from datetime import timedelta

    target = datetime(2026, 11, 9, 19, 59, tzinfo=UTC)
    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return target + timedelta(minutes=overshoot)
    class StopLoop(Exception):
        pass
    ctx = context()
    ctx.monitoring_active = True
    ctx.app.cfg.hh.canary_enabled = True
    ctx.app.cfg.hh.canary_hours = [10, 20]
    calls = []
    def pick(*args):
        if calls:
            raise StopLoop()
        calls.append(True)
        return target
    async def run(_ctx):
        assert ctx.db.get_meta('hh_canary_last_date') == '2026-11-09'
        raise StopLoop()
    run_mock = AsyncMock(side_effect=run)
    monkeypatch.setattr(canary_io, 'datetime', Clock)
    monkeypatch.setattr(canary_io.canary, 'pick_run_time', pick)
    monkeypatch.setattr(canary_io, 'run_canary', run_mock)
    monkeypatch.setattr(canary_io, 'mark_progress', Mock())
    with pytest.raises(StopLoop):
        asyncio.run(canary_io.canary_loop(ctx))
    assert run_mock.await_count == expected


@pytest.mark.parametrize('delivery_fails', [False, True])
def test_busy_all_day_notification(monkeypatch, caplog, delivery_fails):
    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime(2026, 11, 9, 19, 59, tzinfo=UTC)
    class StopLoop(Exception):
        pass
    ctx = context()
    ctx.monitoring_active = True
    ctx.app.cfg.hh.canary_enabled = True
    ctx.app.cfg.hh.canary_hours = [10, 20]
    if delivery_fails:
        ctx.notifier.send.side_effect = RuntimeError('telegram')
    def pick(now, last, *args):
        if last:
            raise StopLoop()
        return now
    report = canary.CanaryReport((canary_io._inconclusive('vacancy', 'busy', 'HH занят'),))
    monkeypatch.setattr(canary_io, 'datetime', Clock)
    monkeypatch.setattr(canary_io.canary, 'pick_run_time', pick)
    monkeypatch.setattr(canary_io, 'run_canary', AsyncMock(return_value=report))
    monkeypatch.setattr(canary_io, 'mark_progress', Mock())
    with pytest.raises(StopLoop):
        asyncio.run(canary_io.canary_loop(ctx))
    ctx.notifier.send.assert_awaited_once_with(
        'ℹ️ Канарейка HH: сегодня не запустилась — HH был занят весь день. Проверю завтра.')
    if delivery_fails:
        assert 'notification failed' in caplog.text
