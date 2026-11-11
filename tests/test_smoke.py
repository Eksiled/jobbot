import asyncio
import json
import logging
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, Mock

import part_tg_monitor as monitor
from core.catalog import low_info_post
from core.config import TgMonitorCfg
from core.db import DB
from part_tg_monitor import smoke_io
from part_tg_monitor.smoke import (
    FIXTURES,
    CheckResult,
    FixtureResult,
    check_draft,
    check_pipeline,
    render_report,
)


def test_draft_checks_pass_and_fail():
    phrase, _, _, relocation, plain, _, _ = FIXTURES
    assert check_draft(phrase, 'Бирюза\nЗдравствуйте')[0].passed
    assert not check_draft(phrase, 'Здравствуйте')[0].passed
    assert check_draft(relocation, 'Hello.\n\nIs relocation supported?')[0].passed
    assert check_draft(relocation, 'Hello.\n\nIs relocation supported?\n\nBest regards')[0].passed
    assert check_draft(relocation, "...\n\nI'm currently in Yerevan, is relocation support provided?\n\nOn salary I'm looking at around 2000 USD/month net.\n\nHappy to hop on a call if the profile fits, thanks.")[0].passed
    assert not check_draft(relocation, 'Is relocation supported?\n\nWhat is the team size?')[0].passed
    assert check_draft(relocation, 'Здравствуйте! Поможете ли с переездом?')[0].passed
    assert check_draft(relocation, 'Поможете ли переехать?')[0].passed
    assert check_draft(relocation, 'Поможете ли переезжающим?')[0].passed
    assert not check_draft(relocation, 'Relocation is possible.')[0].passed
    assert not check_draft(relocation, 'Is relocation supported? What is the salary?')[0].passed
    assert not check_draft(relocation, 'Hello.')[0].passed
    assert all(c.passed for c in check_draft(plain, 'Я подбирал кандидатов.', contacts={'telegram': '@owner'}, cv_exists=True))
    failures = check_draft(plain, 'Я руководил командой. @owner', contacts={'telegram': '@owner'}, cv_exists=False)
    assert not any(c.passed for c in failures)
    assert not check_draft(plain, None)[0].passed


def test_pipeline_checks_and_report_cap():
    row = dict(id=1, relevance='relevant', status='digested', match_score=90, apply_method='hh', apply_url='https://hh.ru/vacancy/100000001', origin_kind='original')
    checks = check_pipeline(FIXTURES[1], row, info={'buttons': ['tghh:1:100000001']})
    assert all(c.passed for c in checks)
    assert not check_pipeline(FIXTURES[1], row, info={})[-1].passed
    assert not check_pipeline(FIXTURES[0], None)[0].passed
    result = FixtureResult(FIXTURES[0], True, score=80, checks=[CheckResult('x' * 5000, False)])
    report = render_report([result])
    assert len(report) <= 4000 and '❌' in report and '/smoke' in report
    assert 'Вердикт фильтра при повторе' not in report
    assert 'Вердикт фильтра при повторе' in render_report([])


def test_fixture_specific_pipeline_checks():
    base = dict(id=1, relevance='relevant', status='digested', match_score=85,
                apply_url=None, origin_kind='original')
    phone = dict(base, apply_method='phone')
    assert all(c.passed for c in check_pipeline(FIXTURES[2], phone))
    assert not all(c.passed for c in check_pipeline(FIXTURES[2], dict(phone, apply_method='telegram')))
    relocation = dict(base, apply_method='telegram', match_score=75)
    info = dict(verdict='abroad', badge=True, raw_score=90, buttons=['tgout:1'])
    assert all(c.passed for c in check_pipeline(FIXTURES[3], relocation, info=info))
    assert not all(c.passed for c in check_pipeline(FIXTURES[3], relocation, info=dict(info, badge=False)))
    assert not all(c.passed for c in check_pipeline(FIXTURES[3], dict(relocation, match_score=90), info=info))
    assert all(c.passed for c in check_pipeline(FIXTURES[4], dict(base, apply_method='telegram'), info=info))
    assert all(c.passed for c in check_pipeline(FIXTURES[0], dict(base, apply_method='telegram'), info=info))
    assert not check_pipeline(FIXTURES[0], dict(base, apply_method='telegram'), info={'buttons': []})[-1].passed
    assert not check_pipeline(FIXTURES[2], phone, info={'buttons': ['tgout:1']})[-1].passed


def test_low_info_pipeline_checks():
    fixture = next(f for f in FIXTURES if f.key == 'low_info')
    assert low_info_post(fixture.text)
    assert all(not low_info_post(f.text) for f in FIXTURES if f.key != 'low_info')
    row = dict(relevance='relevant', status='digested', match_score=30, apply_method='telegram',
               match_scores=json.dumps({'a': {'score': 30, 'reason': ''}, 'b': {'score': 12, 'reason': ''}}))
    info = dict(low_info=True, low_info_cap=30, buttons=['tgout:1'])
    assert all(c.passed for c in check_pipeline(fixture, row, info=info))
    assert not all(c.passed for c in check_pipeline(fixture, row, info=dict(info, low_info=False)))
    assert not all(c.passed for c in check_pipeline(
        fixture, dict(row, match_scores={'a': {'score': 30}, 'b': {'score': 85}}), info=info))
    assert not all(c.passed for c in check_pipeline(fixture, dict(row, match_score=85), info=info))
    assert not all(c.passed for c in check_pipeline(fixture, row, info={'low_info': True, 'buttons': ['tgout:1']}))
    assert not all(c.passed for c in check_pipeline(fixture, dict(row, match_scores=None), info=info))
    assert not all(c.passed for c in check_pipeline(fixture, dict(row, match_scores='{'), info=info))


def test_deleted_smoke_outreach_is_reported_as_missing():
    import part_tg_outreach as outreach
    ctx = NS(db=NS(get_tg_vacancy=lambda _: None), notifier=NS(send=AsyncMock()))
    asyncio.run(outreach.outreach_task(ctx, 42))
    ctx.notifier.send.assert_awaited_once_with('Вакансия не найдена.')


def test_smoke_runs_pipeline_twice_without_dedup_or_hh_mark(tmp_path, monkeypatch):
    async def scenario():
        db = DB(tmp_path / 'smoke-run.sqlite')
        outside_cv = tmp_path / 'outside.pdf'
        outside_cv.write_text('CV')
        profile = NS(location='Yerevan, Armenia', contacts={})
        app = NS(profile=profile, profiles={}, root=tmp_path,
                 cfg=NS(general=NS(timezone='UTC', relocation_penalty=15),
                        tg_monitor=TgMonitorCfg(min_match_score=0), resumes=[], cv_path=str(outside_cv)))
        app.profile_for = lambda key: profile
        textgen = NS(match_score=Mock(return_value=(90, 'ok')),
                     outreach=Mock(return_value='Бирюза\n\nIs relocation supported?'))
        notifier = NS(send=AsyncMock())
        ctx = NS(app=app, db=db, textgen=textgen, notifier=notifier, log=logging.getLogger('smoke-test'))
        async def classify(*args):
            return 'relevant', 'hr', 'ok'
        monkeypatch.setattr(monitor, '_classify', classify)
        monkeypatch.setattr(monitor, '_delivery_lock', asyncio.Lock())
        monkeypatch.setattr(smoke_io, '_SMOKE_LOCK', asyncio.Lock())
        monkeypatch.setattr(db, 'mark_hh_delivered', Mock())
        monkeypatch.setattr(db, 'tg_content_digested', Mock(side_effect=AssertionError('dedup called')))
        await smoke_io.run_smoke(ctx)
        textgen.outreach.side_effect = [RuntimeError('unavailable'), 'Is relocation supported?', 'draft']
        await smoke_io.run_smoke(ctx)
        cards = [c for c in notifier.send.await_args_list if '🧪 СМОУК — тестовая вакансия' in c.args[0]]
        assert len(cards) == 2 * len(FIXTURES)
        assert db.conn.execute('SELECT COUNT(*) FROM tg_vacancies WHERE is_test=1').fetchone()[0] == len(FIXTURES)
        assert textgen.outreach.call_count == 6
        db.mark_hh_delivered.assert_not_called()
        assert sum('проверок' in c.args[0] for c in notifier.send.await_args_list) == 2
        assert any('❌ генерация письма' in c.args[0] for c in notifier.send.await_args_list)
        assert any('❌ CV не найден' in c.args[0] for c in notifier.send.await_args_list)
        report = next(c.args[0] for c in notifier.send.await_args_list if 'проверок' in c.args[0])
        assert '❌ кнопка «Написать»' not in report
        assert '❌ кнопка «🟦 Откликнуться через HH»' not in report
        assert '❌ нет кнопки «Написать»' not in report
        assert '✅ плашка «⚠️ мало данных»' in report
        assert '✅ потолок мэтча' in report
        assert '❌ потолок мэтча 30 у всех профилей' not in report and '❌ потолок low_info' not in report
        low_info_row = db.conn.execute('SELECT match_score FROM tg_vacancies WHERE is_test=1 AND text=?',
                                       (next(f for f in FIXTURES if f.key == 'low_info').text,)).fetchone()
        assert low_info_row is not None and low_info_row[0] <= 30
        low_info_cards = [c.args[0] for c in cards if 'Короткий пост без деталей' in c.args[0]]
        assert len(low_info_cards) == 2 and all('⚠️ мало данных' in c for c in low_info_cards)
        assert not any('⚠️ мало данных' in c for c in cards if 'Короткий пост без деталей' not in c)
        db.close()
    asyncio.run(scenario())


def test_smoke_reports_unexpected_failure(monkeypatch):
    monkeypatch.setattr(smoke_io, '_SMOKE_LOCK', asyncio.Lock())
    ctx = NS(db=NS(delete_test_tg_vacancies=Mock(side_effect=RuntimeError('failure'))),
             notifier=NS(send=AsyncMock()), log=Mock())
    asyncio.run(smoke_io.run_smoke(ctx))
    ctx.notifier.send.assert_awaited_once_with('🧪 Смоук прервался: RuntimeError — см. лог')
    ctx.log.exception.assert_called_once()


def test_lock_rejects_parallel_smoke(monkeypatch):
    async def scenario():
        lock = asyncio.Lock()
        monkeypatch.setattr(smoke_io, '_SMOKE_LOCK', lock)
        ctx = NS(notifier=NS(send=AsyncMock()))
        async with lock:
            await smoke_io.run_smoke(ctx)
        ctx.notifier.send.assert_awaited_once_with('Смоук уже идёт')
    asyncio.run(scenario())


def test_smoke_command_starts_background_task_and_rejects_second(monkeypatch):
    async def scenario():
        handlers = {}
        ctx = NS(notifier=NS(send=AsyncMock(), dp=NS(message=NS(register=lambda fn, *args: handlers.setdefault('handler', fn)))))
        entered = asyncio.Event()
        finish = asyncio.Event()
        async def run(_ctx):
            entered.set()
            await finish.wait()
        monkeypatch.setattr(smoke_io, 'run_smoke', run)
        monkeypatch.setattr(smoke_io, '_SMOKE_LOCK', asyncio.Lock())
        smoke_io.register_smoke(ctx)
        await handlers['handler'](None)
        await entered.wait()
        await handlers['handler'](None)
        ctx.notifier.send.assert_awaited_once_with('Смоук уже идёт')
        finish.set()
        await asyncio.gather(*tuple(smoke_io._SMOKE_TASKS))
        await asyncio.sleep(0)
        assert not smoke_io._SMOKE_TASKS
    asyncio.run(scenario())


def test_monitor_registers_smoke_before_telethon_configuration_check(monkeypatch):
    registered = Mock()
    monkeypatch.setattr(smoke_io, 'register_smoke', registered)
    ctx = NS(app=NS(cfg=NS(tg_monitor=NS(), onboard=NS(enabled=False)),
                    settings=NS(tg_api_id=None, tg_api_hash=None)),
             log=logging.getLogger('smoke-test'))
    asyncio.run(monitor.setup(ctx))
    registered.assert_called_once_with(ctx)


def test_monitor_tolerates_post_search_registration_failure(monkeypatch):
    from part_tg_monitor import post_search_io

    def fail_registration(ctx):
        raise RuntimeError('registration failed')

    monkeypatch.setattr(smoke_io, 'register_smoke', Mock())
    monkeypatch.setattr(post_search_io, 'register_post_search_handlers', fail_registration)
    log = Mock()
    ctx = NS(app=NS(cfg=NS(tg_monitor=NS(), onboard=NS(enabled=False)),
                    settings=NS(tg_api_id=None, tg_api_hash=None)), log=log)
    asyncio.run(monitor.setup(ctx))
    log.warning.assert_any_call('[tg_post_search] handler registration failed', exc_info=True)
