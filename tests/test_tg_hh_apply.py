import asyncio
import logging
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from core.config import Config
from core.db import DB
from core.notify import Decision
from core.relocation import OFFICE_CUT_REASON
from core.text_gen import LetterDraft
from part_hh import parse_tg_hh_callback, runner
from part_hh.link_check import build_link_check_prompt, link_check_warning, parse_link_check
from part_tg_monitor import _hh_apply_ids, _vacancy_button_row
from part_tg_outreach.routing import button_route, hh_apply_route


def test_routes():
    ids = ('12', '34')
    assert hh_apply_route(ids, 7, 'https://hh.ru/vacancy/34')[2] == 'tghh:7:34'
    assert hh_apply_route(ids, 7, 'https://hh.ru/vacancy/56')[2] == 'tghh:7:12'
    assert hh_apply_route((), 7) is None
    assert hh_apply_route(ids, None) is None
    assert button_route('hh', 'https://hh.ru/vacancy/34', 7)[1] == 'url'
    row = _vacancy_button_row('hh', 'https://hh.ru/vacancy/34', 7, None, ids)
    assert [(b.text, b.url, b.callback_data) for b in row] == [
        ('🟥 Открыть на HH', 'https://hh.ru/vacancy/34', None),
        ('🟦 Откликнуться через HH', None, 'tghh:7:34')]
    assert not _vacancy_button_row('none', None, 7, None, ())


@pytest.mark.parametrize('status, reason, allowed', [
    ('sent', '', False), ('submitting', '', False), ('needs_manual', '', False),
    ('skipped', 'уже откликались', False), ('skipped', 'other', True),
    ('drafted', '', True), ('matched', '', True),
])
def test_button_filters_blocked_hh_rows(status, reason, allowed):
    ids = _hh_apply_ids(('1', '2'), ({'status': status, 'skip_reason': reason}, None))
    assert ids == (('1', '2') if allowed else ('2',))
    row = _vacancy_button_row('hh', 'https://hh.ru/vacancy/1', 7, None, ids)
    assert row[1].callback_data == f'tghh:7:{"1" if allowed else "2"}'
    if not allowed:
        row = _vacancy_button_row('hh', 'https://hh.ru/vacancy/1', 7, None,
                                  _hh_apply_ids(('1',), ({'status': status, 'skip_reason': reason},)))
        assert len(row) == 2 and row[0].url == 'https://hh.ru/vacancy/1'
        assert row[1].callback_data == 'tgapplied:7'


@pytest.mark.parametrize('raw, expected', [
    ('SAME\nДа', (True, 'Да')), ('different\nНет', (False, 'Нет')),
    ('**SAME**\nДа', (True, 'Да')), ('NOT SAME', (None, '')),
    ('SAMEISH', (None, '')), ('garbage', (None, '')), ('', (None, '')),
    (None, (None, '')),
])
def test_parse_link(raw, expected):
    assert parse_link_check(raw) == expected


def test_prompt_and_warnings():
    prompt = build_link_check_prompt('post' + 'x' * 3000, 'title', 'vacancy' + 'y' * 3500)
    assert all(s in prompt for s in ('post', 'vacancy', 'title', 'Ignore company name',
                                      '<TELEGRAM_POST>', '</HH_VACANCY>', 'untrusted'))
    assert 'x' * 2500 not in prompt and 'y' * 3000 not in prompt
    assert link_check_warning(True, '') is None
    assert 'другая вакансия: reason' in link_check_warning(False, 'reason')
    assert 'сверь с постом' in link_check_warning(False, '')
    assert 'Не удалось сверить' in link_check_warning(None, '')


@pytest.mark.parametrize('status, reason, blocked', [
    ('sent', '', True), ('submitting', '', True), ('needs_manual', 'анкета', True),
    ('skipped', 'уже откликались', True), ('skipped', 'score', False),
    *[(s, '', False) for s in ('found', 'failed', 'matched', 'drafted', 'deferred', 'declined')],
])
def test_block_and_reopen(tmp_path, status, reason, blocked):
    db = DB(tmp_path / 'db.sqlite')
    try:
        db.add_hh('1', status=status)
        db.update_hh('1', skip_reason=reason)
        assert bool(runner.tg_hh_block_reason(db.hh_get('1'))) is blocked
        reopened = not blocked and status != 'drafted'
        assert db.hh_reopen_for_manual_apply('1', 'run-1') is reopened
        if reopened:
            assert db.hh_get('1')['status'] == 'drafted'
            assert db.hh_get('1')['skip_reason'] is None
            assert db.hh_get('1')['last_recommended_run'] == 'run-1'
        elif status == 'drafted':
            assert db.hh_get('1')['status'] == 'drafted'
            assert db.hh_get('1')['last_recommended_run'] is None
        assert runner.tg_hh_block_reason(None) is None
    finally:
        db.close()


@pytest.mark.parametrize('data, expected', [
    ('tghh:12:34', (12, '34')), ('tghh:1:2:3', None), ('tghh:-1:2', None),
    ('tghh:1:x', None), ('tghh:1:２', None), ('tghh::2', None),
])
def test_callback_parse(data, expected):
    assert parse_tg_hh_callback(data) == expected


@pytest.mark.parametrize('scenario', ['sent', 'drafted', 'new', 'relocation', 'different', 'error', 'empty', 'cancel', 'check_unknown', 'unparsed', 'office_cut'])
def test_apply_from_tg(tmp_path, monkeypatch, scenario):
    db = DB(tmp_path / 'db.sqlite')
    if scenario == 'sent':
        db.add_hh('42', status='sent')
    elif scenario == 'drafted':
        db.add_hh('42', status='drafted')
    db.get_tg_vacancy = Mock(return_value={'text': 'Telegram post'})
    nf = SimpleNamespace(send=AsyncMock(), confirm=AsyncMock(return_value=Decision(
        'skip' if scenario == 'cancel' else 'send', 'cover')),
        triage=AsyncMock(return_value='defer'))
    classifier = Mock(side_effect=RuntimeError('secret') if scenario == 'error' else None,
                      return_value='DIFFERENT\nРоли отличаются' if scenario == 'different' else 'SAME\nДа')
    ctx = SimpleNamespace(db=db, notifier=nf, log=logging.getLogger('test'),
        app=SimpleNamespace(cfg=Config(), profile=SimpleNamespace(headline='Recruiter', filter_keywords=['recruiter']), profile_for=lambda key: key),
        textgen=SimpleNamespace(classify_short=classifier, cover_letter_draft=Mock(return_value=LetterDraft('cover'))),
        hh_stop_requested=False, run_id='run-1')
    opened = Mock()
    @asynccontextmanager
    async def page(_ctx):
        opened()
        async with runner._HH_LOCK:
            yield object()
    monkeypatch.setattr(runner, '_HH_LOCK', asyncio.Lock())
    monkeypatch.setattr(runner, 'paused', lambda ctx: False)
    monkeypatch.setattr(runner, '_guarded_page', page)
    monkeypatch.setattr(runner, 'ensure_resume_ids', AsyncMock())
    monkeypatch.setattr(runner.parser, 'fetch_vacancy_text', AsyncMock(
        return_value='' if scenario == 'empty' else 'HH description'))
    monkeypatch.setattr(runner.parser, 'read_vacancy_header', AsyncMock(return_value=('Title', 'Company')))
    claims = []
    async def analyze(_ctx, _text, profiles):
        assert set(profiles) == {'default'}
        claims.append((db.hh_get('42')['status'], db.hh_defer_if_matched('42')))
        if scenario == 'unparsed':
            raise runner.HHAnalysisUnparsed()
        if scenario == 'office_cut':
            raise runner.HHOfficeCut()
        return (SimpleNamespace(best_score=90, best_reason='ok', scores={'a': {'score': 90}}),
                {'score': 90, 'salary': '', 'relocation_flag': scenario == 'relocation'})
    monkeypatch.setattr(runner, '_analyze_profiles', AsyncMock(side_effect=analyze))
    monkeypatch.setattr(runner, 'profile_choices_for_vacancy', Mock(return_value=([('a', 'A')], 'a')))
    monkeypatch.setattr(runner, 'resume_binding_for_key', Mock(return_value=('hash', 'title')))
    monkeypatch.setattr(runner, '_guard_cover', Mock(return_value=[]))
    async def confirm(*args, **kwargs):
        assert not runner._HH_LOCK.locked()
        return Decision('skip' if scenario == 'cancel' else 'send', 'cover')
    nf.confirm.side_effect = confirm
    async def submit(*args, **kwargs):
        assert runner._HH_LOCK.locked()
        return {'status': 'check_unknown' if scenario == 'check_unknown' else 'sent'}
    apply = AsyncMock(side_effect=submit)
    monkeypatch.setattr(runner, 'apply_to_vacancy', apply)
    try:
        asyncio.run(runner.apply_from_tg(ctx, 7, '42'))
        if scenario == 'unparsed':
            card = next(call.args[0] for call in nf.send.await_args_list if call.args[0].startswith('🟦 Title'))
            assert '🎯 Мэтч' not in card
            assert db.failure_event_counts('0000', '9999') == {'analysis_unparsed': 1}
        if scenario in ('new', 'relocation'):
            card = next(call.args[0] for call in nf.send.await_args_list if call.args[0].startswith('🟦 Title'))
            lines = card.splitlines()
            assert lines[:3] == ['🟦 Title', 'Company', '🎯 Мэтч: 90% · a']
            assert (runner.RELOCATION_BADGE in lines) is (scenario == 'relocation')
            if scenario == 'relocation':
                assert lines[3] == runner.RELOCATION_BADGE
        if scenario == 'sent':
            opened.assert_not_called()
            assert 'Уже откликались' in nf.send.await_args.args[0]
        elif scenario == 'drafted':
            assert nf.send.await_args.args[0] == (
                'По этой вакансии HH уже идёт отклик (карточка HH или прерванный диалог) — заверши его или запусти /hh.\n'
                'https://hh.ru/vacancy/42')
            nf.confirm.assert_not_awaited()
            nf.triage.assert_not_awaited()
            assert db.hh_get('42')['status'] == 'drafted'
        elif scenario == 'empty':
            assert db.hh_get('42') is None
        elif scenario == 'office_cut':
            row = db.hh_get('42')
            assert row['status'] == 'skipped' and row['skip_reason'] == OFFICE_CUT_REASON
            nf.send.assert_any_await('Отклик не запускаю: формат вакансии — офис/гибрид, ни один профиль его не принимает.')
        elif scenario == 'cancel':
            assert claims == [('drafted', False)]
            assert db.hh_get('42')['status'] == 'deferred'
        elif scenario == 'check_unknown':
            assert db.hh_get('42')['status'] == 'matched'
            assert 'Title' in nf.send.await_args.args[0]
            assert 'https://hh.ru/vacancy/42' in nf.send.await_args.args[0]
        else:
            assert claims == [('drafted', False)]
            apply.assert_awaited_once()
            assert db.hh_get('42')['status'] == 'sent'
            assert db.hh_get('42')['applied_by'] == 'bot'
            header = nf.confirm.await_args.kwargs['header']
            if scenario == 'different':
                assert header.startswith('⚠️ По ссылке другая вакансия')
            elif scenario == 'error':
                assert header.startswith('⚠️ Не удалось сверить')
            else:
                assert header == runner._cover_header('Сопроводительное — отправляем отклик?', [])
        if scenario in ('sent', 'drafted', 'empty', 'cancel', 'office_cut'):
            apply.assert_not_awaited()
    finally:
        db.close()


@pytest.mark.parametrize('failure, after_submit', [
    (RuntimeError('cover failed'), False), (runner.parser.HHLoggedOut(), False),
    (runner.parser.HHBlocked(), False), (RuntimeError('submit failed'), True),
    (runner.parser.HHLoggedOut(), True),
])
def test_claim_recovery(tmp_path, monkeypatch, failure, after_submit):
    db = DB(tmp_path / 'db.sqlite')
    db.get_tg_vacancy = Mock(return_value={'text': 'post'})
    ctx = SimpleNamespace(db=db, notifier=SimpleNamespace(send=AsyncMock()),
        log=logging.getLogger('test'), app=SimpleNamespace(cfg=Config(), profile=SimpleNamespace(headline='Recruiter', filter_keywords=['recruiter'])),
        textgen=object(), hh_stop_requested=False, run_id='run')

    @asynccontextmanager
    async def page(_ctx):
        yield object()

    monkeypatch.setattr(runner, 'paused', lambda _: False)
    monkeypatch.setattr(runner, '_guarded_page', page)
    monkeypatch.setattr(runner, 'ensure_resume_ids', AsyncMock())
    monkeypatch.setattr(runner.parser, 'fetch_vacancy_text', AsyncMock(return_value='text'))
    monkeypatch.setattr(runner.parser, 'read_vacancy_header', AsyncMock(return_value=('Title', 'Company')))
    monkeypatch.setattr(runner, '_analyze_profiles', AsyncMock(side_effect=RuntimeError('scoring')))
    monkeypatch.setattr(runner, '_link_check', AsyncMock(return_value=None))
    monkeypatch.setattr(runner, 'report_relogin', AsyncMock())
    monkeypatch.setattr(runner, 'report_block', AsyncMock())
    outcome = runner.ApplyDialogOutcome('send', 'key', 'cover')
    monkeypatch.setattr(runner, 'run_apply_dialog', AsyncMock(
        side_effect=None if after_submit else failure, return_value=outcome))
    monkeypatch.setattr(runner, 'resume_binding_for_key', Mock(return_value=('hash', 'title')))
    apply = AsyncMock(side_effect=failure)
    monkeypatch.setattr(runner, 'apply_to_vacancy', apply)
    try:
        asyncio.run(runner.apply_from_tg(ctx, 7, '42'))
        assert db.hh_get('42')['status'] == 'matched'
        assert apply.await_count == int(after_submit)
        if isinstance(failure, runner.parser.HHLoggedOut):
            runner.report_relogin.assert_awaited_once()
        elif isinstance(failure, runner.parser.HHBlocked):
            runner.report_block.assert_awaited_once()
    finally:
        db.close()


@pytest.mark.parametrize('status', ['drafted', 'submitting'])
def test_submit_exception_releases_only_drafted_claim(tmp_path, monkeypatch, status):
    db = DB(tmp_path / 'db.sqlite')
    db.get_tg_vacancy = Mock(return_value={'text': 'post'})
    ctx = SimpleNamespace(db=db, notifier=SimpleNamespace(send=AsyncMock()),
        log=logging.getLogger('test'), app=SimpleNamespace(cfg=Config(), profile=SimpleNamespace(headline='Recruiter', filter_keywords=['recruiter'])),
        textgen=object(), hh_stop_requested=False, run_id='run')

    @asynccontextmanager
    async def page(_ctx):
        yield object()

    async def submit(*args, **kwargs):
        if status == 'submitting':
            assert db.hh_set_apply_status('42', 'submitting')
        raise RuntimeError('browser launch failed')

    monkeypatch.setattr(runner, 'paused', lambda _: False)
    monkeypatch.setattr(runner, '_guarded_page', page)
    monkeypatch.setattr(runner, 'ensure_resume_ids', AsyncMock())
    monkeypatch.setattr(runner.parser, 'fetch_vacancy_text', AsyncMock(return_value='text'))
    monkeypatch.setattr(runner.parser, 'read_vacancy_header', AsyncMock(return_value=('Title', 'Company')))
    monkeypatch.setattr(runner, '_analyze_profiles', AsyncMock(side_effect=RuntimeError('scoring')))
    monkeypatch.setattr(runner, '_link_check', AsyncMock(return_value=None))
    monkeypatch.setattr(runner, 'run_apply_dialog', AsyncMock(
        return_value=runner.ApplyDialogOutcome('send', 'key', 'cover')))
    monkeypatch.setattr(runner, '_submit_locked', AsyncMock(side_effect=submit))
    try:
        asyncio.run(runner.apply_from_tg(ctx, 7, '42'))
        assert db.hh_get('42')['status'] == ('matched' if status == 'drafted' else 'submitting')
        runner._submit_locked.assert_awaited_once()
    finally:
        db.close()


def test_style_exit_releases_claim(tmp_path, monkeypatch):
    """Rule 4b: «Настроить стиль» / «Не сейчас» returns the claimed vacancy to `matched` and submits nothing."""
    db = DB(tmp_path / 'db.sqlite')
    db.get_tg_vacancy = Mock(return_value={'text': 'post'})
    ctx = SimpleNamespace(db=db, notifier=SimpleNamespace(send=AsyncMock()),
        log=logging.getLogger('test'), app=SimpleNamespace(cfg=Config(), profile=SimpleNamespace(headline='Recruiter', filter_keywords=['recruiter'])),
        textgen=object(), hh_stop_requested=False, run_id='run')

    @asynccontextmanager
    async def page(_ctx):
        yield object()

    monkeypatch.setattr(runner, 'paused', lambda _: False)
    monkeypatch.setattr(runner, '_guarded_page', page)
    monkeypatch.setattr(runner, 'ensure_resume_ids', AsyncMock())
    monkeypatch.setattr(runner.parser, 'fetch_vacancy_text', AsyncMock(return_value='text'))
    monkeypatch.setattr(runner.parser, 'read_vacancy_header', AsyncMock(return_value=('Title', 'Company')))
    monkeypatch.setattr(runner, '_analyze_profiles', AsyncMock(side_effect=RuntimeError('scoring')))
    monkeypatch.setattr(runner, '_link_check', AsyncMock(return_value=None))
    monkeypatch.setattr(runner, 'run_apply_dialog', AsyncMock(return_value=runner.ApplyDialogOutcome('style')))
    monkeypatch.setattr(runner, '_submit_locked', AsyncMock())
    try:
        asyncio.run(runner.apply_from_tg(ctx, 7, '42'))
        assert db.hh_get('42')['status'] == 'matched'
        runner._submit_locked.assert_not_awaited()
    finally:
        db.close()


@pytest.mark.parametrize('running, deferred, expected', [
    (False, False, False), (True, False, True), (False, True, True), (True, True, True),
])
def test_apply_resets_only_stale_stop(monkeypatch, running, deferred, expected):
    ctx = SimpleNamespace(hh_running=running, hh_deferred_active=deferred,
        hh_stop_requested=True, notifier=SimpleNamespace(send=AsyncMock()),
        app=SimpleNamespace(cfg=Config(), profile=SimpleNamespace(headline='Recruiter', filter_keywords=['recruiter'])), textgen=None, db=SimpleNamespace(get_meta=lambda _: None))
    monkeypatch.setattr(runner, 'paused', lambda _: False)
    asyncio.run(runner.apply_from_tg(ctx, 7, '42'))
    assert ctx.hh_stop_requested is expected


def test_claim_release_failure_is_logged(tmp_path, monkeypatch, caplog):
    db = DB(tmp_path / 'db.sqlite')
    db.get_tg_vacancy = Mock(return_value={'text': 'post'})
    update = db.hh_update_pre_send
    db.hh_update_pre_send = Mock(side_effect=lambda hh_id, **kw: False if kw == {'status': 'matched'} else update(hh_id, **kw))
    ctx = SimpleNamespace(db=db, notifier=SimpleNamespace(send=AsyncMock()), log=logging.getLogger('test'),
        app=SimpleNamespace(cfg=Config(), profile=SimpleNamespace(headline='Recruiter', filter_keywords=['recruiter'])), textgen=object(), hh_stop_requested=False, run_id='run')
    @asynccontextmanager
    async def page(_ctx):
        yield object()
    monkeypatch.setattr(runner, 'paused', lambda _: False)
    monkeypatch.setattr(runner, '_guarded_page', page)
    monkeypatch.setattr(runner, 'ensure_resume_ids', AsyncMock())
    monkeypatch.setattr(runner.parser, 'fetch_vacancy_text', AsyncMock(return_value='text'))
    monkeypatch.setattr(runner.parser, 'read_vacancy_header', AsyncMock(return_value=('Title', 'Company')))
    monkeypatch.setattr(runner, '_analyze_profiles', AsyncMock(side_effect=RuntimeError('score')))
    monkeypatch.setattr(runner, '_link_check', AsyncMock(return_value=None))
    monkeypatch.setattr(runner, 'run_apply_dialog', AsyncMock(side_effect=RuntimeError('dialog')))
    try:
        with caplog.at_level(logging.WARNING):
            asyncio.run(runner.apply_from_tg(ctx, 7, '42'))
        assert 'could not release HH claim' in caplog.text
        assert db.hh_get('42')['status'] == 'drafted'
    finally:
        db.close()


pytestmark = pytest.mark.usefixtures('no_style_gate')  # rule 4b: the gate is tested in test_style_gate.py
