import asyncio
import json
import logging
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, Mock

import pytest

import part_tg_monitor as monitor
from core.catalog import low_info_post
from core.config import Config, Profile, TgMonitorCfg
from core.db import DB
from core.relocation import OFFICE_CUT_REASON
from core.scoring_v2 import effective_scoring, resolve_preset, score_v2
from core.scoring_v2_shadow import v2_entry
from part_tg_monitor import smoke_io
from part_tg_monitor.smoke import (
    FIXTURES,
    CheckResult,
    FixtureResult,
    check_draft,
    check_pipeline,
    check_v2,
    render_report,
)


def test_draft_checks_pass_and_fail():
    phrase, _, _, relocation, plain, _, _ = FIXTURES
    assert check_draft(phrase, 'Бирюза\nЗдравствуйте')[0].passed
    assert not check_draft(phrase, 'Здравствуйте')[0].passed
    assert check_draft(relocation, 'Hello.\n\nIs relocation supported?')[0].passed
    assert check_draft(relocation, 'Hello.\n\nIs relocation supported?\n\nBest regards')[0].passed
    assert check_draft(relocation, "...\n\nI'm currently in Belgrade, is relocation support provided?\n\nOn salary I'm looking at around 1500 USD/month net.\n\nHappy to hop on a call if the profile fits, thanks.")[0].passed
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
    relocation = dict(base, relevance='rejected', status='new')
    info = dict(verdict='abroad', badge=True, raw_score=90, buttons=['tgout:1'])
    assert all(c.passed for c in check_pipeline(FIXTURES[3], relocation, info={'reason': OFFICE_CUT_REASON}))
    assert not all(c.passed for c in check_pipeline(FIXTURES[3], relocation, info={'reason': 'other'}))
    assert not all(c.passed for c in check_pipeline(FIXTURES[3], relocation, info={'reason': OFFICE_CUT_REASON}, delivered=True))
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
    ctx = NS(app=NS(profile=Profile(headline='Recruiter')), db=NS(get_tg_vacancy=lambda _: None), notifier=NS(send=AsyncMock()))
    asyncio.run(outreach.outreach_task(ctx, 42))
    ctx.notifier.send.assert_awaited_once_with('Вакансия не найдена.')


def test_smoke_runs_pipeline_twice_without_dedup_or_hh_mark(tmp_path, monkeypatch):
    async def scenario():
        db = DB(tmp_path / 'smoke-run.sqlite')
        outside_cv = tmp_path / 'outside.pdf'
        outside_cv.write_text('CV')
        profile = NS(location='Belgrade, Serbia', contacts={})
        app = NS(profile=profile, profiles={}, root=tmp_path,
                 cfg=NS(general=NS(timezone='UTC', relocation_penalty=15),
                        tg_monitor=TgMonitorCfg(min_match_score=0), resumes=[], cv_path=str(outside_cv)))
        app.profile_for = lambda key: profile
        textgen = NS(match_score=Mock(return_value=(90, 'ok')),
                     outreach=Mock(return_value='Бирюза\n\nIs relocation supported?'))
        notifier = NS(send=AsyncMock())
        ctx = NS(app=app, db=db, textgen=textgen, notifier=notifier, log=logging.getLogger('smoke-test'))
        async def classify(*args):
            if args[-1] == FIXTURES[3].text:
                return 'rejected', 'hr', OFFICE_CUT_REASON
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
        assert len(cards) == 2 * (len(FIXTURES) - 1)
        assert db.conn.execute('SELECT COUNT(*) FROM tg_vacancies WHERE is_test=1').fetchone()[0] == len(FIXTURES)
        assert textgen.outreach.call_count == 4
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


# --------------------------- скоринг v2 в смоуке ---------------------------
_V2_OK = dict(card_line=True, buttons=['v2b:tg:1'], breakdown='🧪 Разбивка v2: 50%')


def _fx(key):
    return next(f for f in FIXTURES if f.key == key)


def _v2(score=50, **values):
    return {'score': score, 'breakdown': [{'name': name, 'weight': 0.1, 'value': value, 'contribution': 0.0}
                                          for name, value in values.items()]}


def test_check_v2_none_is_single_failure_with_reason():
    checks = check_v2(_fx('agency'), None, reason='v2 выключен', **_V2_OK)
    assert checks == [CheckResult('v2 посчитан: v2 выключен', False)]
    assert check_v2(_fx('phone'), None) == [CheckResult('v2 посчитан: нет данных', False)]


@pytest.mark.parametrize('key', ['hh_link', 'phone'])
def test_check_v2_common_checks_only(key):
    checks = check_v2(_fx(key), _v2(), **_V2_OK)
    assert len(checks) == 4 and all(c.passed for c in checks)
    assert [c.passed for c in check_v2(_fx(key), _v2(score=True), **_V2_OK)] == [False, True, True, True]
    assert [c.passed for c in check_v2(_fx(key), _v2(score=50.0), **_V2_OK)] == [False, True, True, True]
    assert [c.passed for c in check_v2(_fx(key), _v2(), **dict(_V2_OK, card_line=False))] == [True, False, True, True]
    assert [c.passed for c in check_v2(_fx(key), _v2(), **dict(_V2_OK, buttons=['tgout:1']))] == [True, True, False, True]
    assert [c.passed for c in check_v2(_fx(key), _v2(), **dict(_V2_OK, buttons=()))] == [True, True, False, True]
    assert [c.passed for c in check_v2(_fx(key), _v2(), **dict(_V2_OK, breakdown=None))] == [True, True, True, False]
    assert [c.passed for c in check_v2(_fx(key), _v2(), **dict(_V2_OK, breakdown='  '))] == [True, True, True, False]
    assert [c.passed for c in check_v2(_fx(key), _v2())] == [True, False, False, False]


@pytest.mark.parametrize('key, v2, labels', [
    ('low_info', _v2(score=30), [('v2 итог ≤ 30 (факт 30)', True)]),
    ('low_info', _v2(score=45), [('v2 итог ≤ 30 (факт 45)', False)]),
    ('low_info', _v2(score=True), [('v2 итог ≤ 30 (нет данных)', False)]),
    ('relocation', _v2(format=0.2), [('v2 формат ≤ 0.2 (факт 0.2)', True)]),
    ('relocation', _v2(format=0.0), [('v2 формат ≤ 0.2 (факт 0)', True)]),
    ('relocation', _v2(format=0.6), [('v2 формат ≤ 0.2 (факт 0.6)', False)]),
    ('relocation', _v2(format=None), [('v2 формат ≤ 0.2 (нет данных)', False)]),
    ('relocation', _v2(domain=1.0), [('v2 формат ≤ 0.2 (нет данных)', False)]),
    ('plain_remote', _v2(format=1.0, domain=1.0), [('v2 формат = 1 (факт 1)', True), ('v2 домен = 1 (факт 1)', True)]),
    ('plain_remote', _v2(format=1.0, domain=0.7), [('v2 формат = 1 (факт 1)', True), ('v2 домен = 1 (факт 0.7)', False)]),
    ('plain_remote', _v2(format=0.6), [('v2 формат = 1 (факт 0.6)', False), ('v2 домен = 1 (нет данных)', False)]),
    ('agency', _v2(company_model=0.5), [('v2 модель компании = 0.5 (факт 0.5)', True)]),
    ('agency', _v2(company_model=1.0), [('v2 модель компании = 0.5 (факт 1)', False)]),
    ('agency', _v2(company_model=None), [('v2 модель компании = 0.5 (нет данных)', False)]),
    ('code_phrase', dict(_v2(), salary_bonus={'points': 10}), [('v2 бонус зарплаты = +10 (факт +10)', True)]),
    ('code_phrase', dict(_v2(), salary_bonus={'points': -10}), [('v2 бонус зарплаты = +10 (факт -10)', False)]),
    ('code_phrase', dict(_v2(), salary_bonus={'points': 0}), [('v2 бонус зарплаты = +10 (факт +0)', False)]),
    ('code_phrase', _v2(), [('v2 бонус зарплаты = +10 (нет данных)', False)]),
    ('code_phrase', dict(_v2(), salary_bonus={}), [('v2 бонус зарплаты = +10 (нет данных)', False)]),
    ('code_phrase', dict(_v2(), salary_bonus={'points': True}), [('v2 бонус зарплаты = +10 (нет данных)', False)]),
    ('code_phrase', dict(_v2(), salary_bonus='invalid'), [('v2 бонус зарплаты = +10 (нет данных)', False)]),
])
def test_check_v2_fixture_rules(key, v2, labels):
    checks = check_v2(_fx(key), v2, **_V2_OK)
    assert [(c.label, c.passed) for c in checks[4:]] == labels


def test_check_v2_broken_breakdown_is_no_data():
    for breakdown in (None, 'x', [None, 'x', {'name': 'format'}]):
        checks = check_v2(_fx('relocation'), {'score': 50, 'breakdown': breakdown}, **_V2_OK)
        assert (checks[-1].label, checks[-1].passed) == ('v2 формат ≤ 0.2 (нет данных)', False)


def test_render_report_v2_block_lists_only_failures():
    ok = FixtureResult(_fx('code_phrase'), True, score=80, checks=[CheckResult('a', True)],
                       v2_checks=check_v2(_fx('code_phrase'), dict(_v2(), salary_bonus={'points': 10}), **_V2_OK))
    bad = FixtureResult(_fx('relocation'), True, score=70, checks=[CheckResult('b', True)],
                        v2_checks=check_v2(_fx('relocation'), _v2(format=0.6), **_V2_OK))
    none = FixtureResult(_fx('agency'), True, score=60, checks=[CheckResult('c', False)],
                         v2_checks=check_v2(_fx('agency'), None, reason='v2 выключен'))
    lines = render_report([ok, bad, none]).splitlines()
    assert lines[0] == '🧪 Смоук: 2/2 дошли · 0/1 отсечена как ожидалось, проверок 2/3 ✅ · v2 9/11'
    start = lines.index('🧪 v2: 9/11')
    assert start == 7   # блок v2 — после строк по фикстурам
    assert lines[start + 1:start + 3] == [
        '   2. Кипр, офис без релокации — ❌ v2 формат ≤ 0.2 (факт 0.6)',
        '   3. Рекрутёр в кадровое агентство — ❌ v2 посчитан: v2 выключен']
    assert lines[start + 3].startswith('Карточки выше')
    assert sum('v2' in line for line in lines) == 4   # прошедшие проверки v2 не перечисляются


def test_render_report_without_v2_checks_keeps_old_part():
    results = [FixtureResult(_fx('code_phrase'), True, score=75, raw_score=90,
                             checks=[CheckResult('a', True), CheckResult('b', False)]),
               FixtureResult(_fx('phone'), False, detail='low_match (сырой 30)', checks=[CheckResult('c', False)])]
    lines = render_report(results).splitlines()
    assert lines[:5] == ['🧪 Смоук: 1/2 дошли, проверок 1/3 ✅',
                         '1. Кодовая фраза — ✅ дошла · мэтч 75% (сырой 90, −15)',
                         '   ✅ a · ❌ b',
                         '2. Телефон вместо TG — ❌ low_match (сырой 30)',
                         '   ❌ c']
    assert lines[5] == '🧪 v2: проверок нет (нет карточек)'
    assert lines[6].startswith('Карточки выше') and lines[7].startswith('Вердикт фильтра')
    # старая часть не зависит от v2: с проверками v2 строки фикстур те же, меняется только хвост первой строки
    results[0].v2_checks = [CheckResult('v2 x', True)]
    with_v2 = render_report(results).splitlines()
    assert with_v2[0] == lines[0] + ' · v2 1/1' and with_v2[1:5] == lines[1:5] and with_v2[5] == '🧪 v2: 1/1'


def test_render_report_cap_holds_with_v2_block():
    result = FixtureResult(_fx('phone'), True, score=80, checks=[CheckResult('x', True)],
                           v2_checks=[CheckResult('v2 ' + 'y' * 5000, False)] * 40)
    report = render_report([result])
    assert len(report) <= 4000 and '/smoke' in report and '🧪 v2: 0/40' in report


_V2_SCORING = {
    'preset': 'hr', 'grade': 'lead', 'location_region': 'abroad', 'location_country': 'Serbia',
    'format_preference': 'remote_only', 'employment_preference': 'full_time', 'relocation_ready': ['Georgia'],
    'salary_expectations': [{'amount': 1500, 'currency': 'USD', 'period': 'month'}],
    'adjacent_roles': [{'name': 'Talent Sourcer', 'pct': 40}], 'weight_overrides': {},
}
_V2_FACTS = {
    'role_kind': 'target', 'vacancy_grade': 'lead', 'tasks_fit': 0.8, 'company_tier': 'startup',
    'company_model': 'product', 'domain': 'crypto', 'work_format': 'remote', 'office_country': None,
    'relocation_offered': True, 'benefits': False, 'salary_min': 3000, 'salary_max': 4500,
    'salary_currency': 'USD', 'salary_period': 'month', 'pay_currency_kind': 'crypto',
    'employment': 'full_time', 'contract_months': None, 'stack_vacancy': [], 'detail_level': 'medium',
}


@pytest.mark.parametrize('key,facts', [
    ('relocation', {'role_kind': 'target', 'vacancy_grade': 'senior', 'tasks_fit': 0.8,
                    'work_format': 'office', 'office_country': 'Cyprus', 'domain': 'fintech'}),
    ('plain_remote', {'role_kind': 'target', 'work_format': 'remote', 'domain': 'crypto',
                      'company_model': 'product', 'tasks_fit': 0.8}),
    ('agency', {'role_kind': 'target', 'vacancy_grade': 'senior', 'work_format': 'remote',
                'company_model': 'agency', 'tasks_fit': 0.8}),
    ('code_phrase', {'role_kind': 'target', 'work_format': 'remote', 'domain': 'fintech',
                     'company_tier': 'startup', 'company_model': 'product', 'tasks_fit': 0.8,
                     'salary_min': 250000, 'salary_currency': 'RUB', 'salary_period': 'month'}),
])
def test_v2_fixture_rules_match_real_engine(key, facts):
    scoring = {**_V2_SCORING, 'salary_expectations': [
        {'amount': 250000, 'currency': 'RUB', 'period': 'month'}]}
    sp = effective_scoring(Profile(scoring=scoring))
    preset = resolve_preset(Config(), sp)
    entry = v2_entry(score_v2(facts, sp, preset), 'hr')
    checks = check_v2(_fx(key), entry, card_line=True, buttons=('v2b:tg:1',), breakdown='x')
    assert all(check.passed for check in checks), [(check.label, check.passed) for check in checks]


def _v2_smoke_ctx(tmp_path, monkeypatch, extract):
    db = DB(tmp_path / 'smoke-v2.sqlite')
    profile = Profile(location='Belgrade, Serbia', scoring=dict(_V2_SCORING),
                      languages=['English'], citizenship=['Serbia'])
    app = NS(profile=profile, profiles={}, root=tmp_path,
             cfg=NS(general=NS(timezone='UTC', relocation_penalty=15), scoring_v2=Config().scoring_v2,
                    tg_monitor=TgMonitorCfg(min_match_score=0), resumes=[], cv_path=''))
    app.profile_for = lambda key: profile
    textgen = NS(match_score=Mock(return_value=(90, 'ok')), outreach=Mock(return_value='Бирюза'),
                 extract_match_facts=Mock(side_effect=extract))
    ctx = NS(app=app, db=db, textgen=textgen, notifier=NS(send=AsyncMock()),
             log=logging.getLogger('smoke-v2-test'), scoring_v2_enabled=True)

    async def classify(*args):
        if args[-1] == FIXTURES[3].text:
            return 'rejected', 'hr', OFFICE_CUT_REASON
        return 'relevant', 'hr', 'ok'

    monkeypatch.setattr(monitor, '_classify', classify)
    monkeypatch.setattr(monitor, '_delivery_lock', asyncio.Lock())
    monkeypatch.setattr(smoke_io, '_SMOKE_LOCK', asyncio.Lock())
    return ctx


def test_smoke_run_reports_v2_block_and_isolates_v2_failure(tmp_path, monkeypatch, caplog):
    agency = _fx('agency')

    def extract(text, _profile):
        if text == agency.text:
            raise RuntimeError('llm down')
        return _V2_FACTS

    ctx = _v2_smoke_ctx(tmp_path, monkeypatch, extract)
    try:
        asyncio.run(smoke_io.run_smoke(ctx))
        sent = [c.args[0] for c in ctx.notifier.send.await_args_list]
        cards = [text for text in sent if '🧪 СМОУК — тестовая вакансия' in text]
        assert len(cards) == len(FIXTURES) - 1
        assert ctx.textgen.extract_match_facts.call_count == len(FIXTURES) - 1
        with_line = [any(line.startswith('🧪 v2: ') for line in card.splitlines()) for card in cards]
        assert with_line == [f.key != 'agency' for f in FIXTURES if f.key != 'relocation']
        report = next(text for text in sent if 'отсечена как ожидалось, проверок' in text)
        lines = report.splitlines()
        assert lines[0].startswith(f'🧪 Смоук: {len(FIXTURES)-1}/{len(FIXTURES)-1} дошли · 1/1 отсечена как ожидалось, проверок ') and ' ✅ · v2 ' in lines[0]
        assert f'4. {FIXTURES[3].title} — ✅ отсечена (офис/гибрид)' in lines
        header = next(line for line in lines if line.startswith('🧪 v2: '))
        assert lines[0].endswith('· v2 ' + header.removeprefix('🧪 v2: '))
        number = FIXTURES.index(agency) + 1
        assert f'   {number}. {agency.title} — ❌ v2 посчитан: v2 не посчитан (сбой/таймаут — см. лог)' in lines
        # остальные фикстуры v2 посчитали: общие проверки (балл/строка/кнопка/разбивка) прошли
        failures = [line for line in lines[lines.index(header) + 1:] if '— ❌ v2' in line]
        assert not any(fragment in line for line in failures
                       for fragment in ('v2 посчитан', 'балл', 'строка', 'кнопка', 'разбивка')
                       if agency.title not in line)
        rows = ctx.db.conn.execute('SELECT text, match_scores, status FROM tg_vacancies WHERE is_test=1').fetchall()
        assert len(rows) == len(FIXTURES)
        assert all(row['status'] == ('new' if row['text'] == FIXTURES[3].text else 'digested') for row in rows)
        assert [('"v2"' in (row['match_scores'] or '')) for row in rows] == [row['text'] not in (agency.text, FIXTURES[3].text) for row in rows]
    finally:
        ctx.db.close()


def test_smoke_v2_check_crash_does_not_break_fixture(tmp_path, monkeypatch, caplog):
    ctx = _v2_smoke_ctx(tmp_path, monkeypatch, lambda _text, _profile: _V2_FACTS)
    calls = []

    def broken(_ctx, src, ident):
        calls.append((src, ident))
        if len(calls) == 2:
            raise RuntimeError('db is locked')
        return 'разбивка'

    monkeypatch.setattr(smoke_io, 'breakdown_text', broken)
    try:
        with caplog.at_level(logging.WARNING):
            asyncio.run(smoke_io.run_smoke(ctx))
        report = next(c.args[0] for c in ctx.notifier.send.await_args_list if 'отсечена как ожидалось, проверок' in c.args[0])
        assert len(calls) == len(FIXTURES) - 1 and all(src == 'tg' for src, _ in calls)
        assert report.count('❌ v2: ошибка проверки') == 1
        assert f'   2. {FIXTURES[1].title} — ❌ v2: ошибка проверки' in report
        assert '[smoke] v2 check failed for hh_link' in caplog.text
        assert '❌ обработка вакансии' not in report and f'{len(FIXTURES)-1}/{len(FIXTURES)-1} дошли' in report
        assert '✅ кнопка «🟦 Откликнуться через HH»' in report   # старые проверки этой фикстуры на месте
    finally:
        ctx.db.close()


def test_smoke_without_llm_delivers_when_v2_enabled(tmp_path, monkeypatch):
    ctx = _v2_smoke_ctx(tmp_path, monkeypatch, lambda _text, _profile: _V2_FACTS)
    ctx.textgen = None
    try:
        asyncio.run(smoke_io.run_smoke(ctx))
        sent = [call.args[0] for call in ctx.notifier.send.await_args_list]
        assert any('🧪 СМОУК — тестовая вакансия' in text for text in sent)
        assert any('нет LLM' in text for text in sent)
    finally:
        ctx.db.close()


def test_smoke_not_delivered_fixture_has_no_v2_checks(tmp_path, monkeypatch):
    ctx = _v2_smoke_ctx(tmp_path, monkeypatch, lambda _text, _profile: _V2_FACTS)
    ctx.app.cfg.tg_monitor = TgMonitorCfg(min_match_score=95)   # сырой 90 < порога → low_match, карточек нет
    try:
        asyncio.run(smoke_io.run_smoke(ctx))
        report = next(c.args[0] for c in ctx.notifier.send.await_args_list if 'отсечена как ожидалось, проверок' in c.args[0])
        assert report.splitlines()[0].startswith(f'🧪 Смоук: 0/{len(FIXTURES)-1} дошли') and ' · v2 ' not in report
        assert '🧪 v2: проверок нет (нет карточек)' in report
        ctx.textgen.extract_match_facts.assert_not_called()
    finally:
        ctx.db.close()
