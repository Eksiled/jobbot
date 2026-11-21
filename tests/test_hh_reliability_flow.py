import asyncio
import json
import logging
from contextlib import asynccontextmanager
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, Mock

import pytest

from core.config import Config, NegationCfg, Profile
from core.db import DB
from core.notify import Decision
from core.onboard_gate import PROFILE_REQUIRED_TEXT
from core.relocation import OFFICE_CUT_REASON
from core.text_gen import LetterDraft
from part_hh import runner


def cycle_setup(tmp_path, monkeypatch, vacancies):
    db = DB(tmp_path / 'flow.db')
    cfg = Config()
    cfg.hh.search.professional_role = [1]
    ctx = NS(db=db, app=NS(cfg=cfg, profile=Profile(headline='Recruiter', filter_keywords=['recruiter'])), notifier=NS(send=AsyncMock()),
             textgen=object(), run_id='run', hh_running=False, hh_deferred_active=False,
             hh_stop_requested=False, hh_resume_ids_resolved=True, resume_ids={}, hh_pending={},
             hh_pending_key=runner.parser.build_search_url(cfg.hh.base_url, runner.build_hh_search(
                 cfg.hh, cfg.resumes, {'default': Profile(headline='Recruiter', filter_keywords=['recruiter'])},
                 lambda country: runner.resolve_hh_area(country, cfg.onboard_form.country_names_ru))),
             log=logging.getLogger(__name__))

    @asynccontextmanager
    async def page(cfg=None):
        yield object()

    monkeypatch.setattr(runner, 'hh_page', page)
    monkeypatch.setattr(runner, '_HH_LOCK', asyncio.Lock())
    monkeypatch.setattr(runner, '_ANALYSIS_FAILS', {})
    monkeypatch.setattr(runner, 'ensure_resume_ids', AsyncMock())
    monkeypatch.setattr(runner, 'paused', lambda _: False)
    monkeypatch.setattr(runner, '_human_delay', AsyncMock())
    monkeypatch.setattr(runner.asyncio, 'sleep', AsyncMock())
    monkeypatch.setattr(runner.parser, 'collect_vacancies', AsyncMock(return_value=vacancies))
    fetch = AsyncMock(return_value='description')
    monkeypatch.setattr(runner.parser, 'fetch_vacancy_text', fetch)
    monkeypatch.setattr(runner.parser, 'parse_published_at', AsyncMock(return_value=None))
    monkeypatch.setattr(runner, 'profile_keyword_gate', Mock(side_effect=lambda text, profiles, stops, negation: NS(passed=True, reason='', profiles=list(profiles))))
    result = NS(best_key=None, best_score=90, best_reason='ok', scores={})
    monkeypatch.setattr(runner, '_analyze_profiles', AsyncMock(return_value=(result, {'score': 90, 'salary': 'от 3000 USD'})))
    return ctx, fetch


def vacancies(count, *, duplicate=False):
    return [dict(id=str(i), title='Recruiter', company='Same' if duplicate else f'Company {i}',
                 url=f'https://hh.ru/vacancy/{i}') for i in range(1, count + 1)]


def test_screening_passes_paging_settings_and_seen_lookup(tmp_path, monkeypatch):
    ctx, _ = cycle_setup(tmp_path, monkeypatch, [])
    ctx.db.add_hh('99', status='matched')
    ctx.app.cfg.hh.max_pages_per_pass = 3
    ctx.app.cfg.hh.page_delay_seconds = [4, 7]
    ctx.app.cfg.hh.stop_seen_share = 0.8
    asyncio.run(runner.run_hh_cycle(ctx, screen_only=True))
    kwargs = runner.parser.collect_vacancies.await_args.kwargs
    assert kwargs['max_pages'] == 3
    assert kwargs['page_delay'] == [4, 7]
    assert kwargs['stop_seen_share'] == 0.8
    assert kwargs['is_seen']('99') is True
    assert kwargs['is_seen']('100') is False
    ctx.db.close()


def test_pending_screening_fresh_first_and_seen(tmp_path, monkeypatch):
    ctx, fetch = cycle_setup(tmp_path, monkeypatch, vacancies(3))
    asyncio.run(runner.run_hh_cycle(ctx, screen_only=True, max_scan=1))
    assert list(ctx.hh_pending) == ['2', '3']
    assert ctx.db.hh_get('1') is not None
    observed = []

    async def collect(*args, is_seen, **kwargs):
        observed.append(is_seen('2'))
        return [vacancies(4)[3]]

    monkeypatch.setattr(runner.parser, 'collect_vacancies', collect)
    fetch.reset_mock()
    asyncio.run(runner.run_hh_cycle(ctx, screen_only=True, max_scan=2))
    assert observed == [True]
    assert [call.args[1] for call in fetch.await_args_list] == [
        'https://hh.ru/vacancy/4', 'https://hh.ru/vacancy/2']
    assert list(ctx.hh_pending) == ['3']
    assert ctx.db.hh_get('2') is not None
    ctx.db.close()


def test_pending_cap_and_interrupted_pass(tmp_path, monkeypatch):
    cards = vacancies(runner._HH_PENDING_MAX + 10)
    ctx, _ = cycle_setup(tmp_path, monkeypatch, cards)
    monkeypatch.setattr(runner.parser, 'fetch_vacancy_text', AsyncMock(side_effect=RuntimeError('interrupted')))
    asyncio.run(runner.run_hh_cycle(ctx, screen_only=True, max_scan=1))
    assert list(ctx.hh_pending) == [card['id'] for card in cards[1:runner._HH_PENDING_MAX + 1]]
    ctx.db.close()


def test_pending_helper_order_dedup_and_cap():
    cards = vacancies(4)
    pending, dropped = runner._pending_cards([cards[1], cards[0], cards[1], cards[2], cards[3]], limit=2)
    assert list(pending) == ['2', '1']
    assert pending['2'] is cards[1]
    assert dropped == 2


@pytest.mark.parametrize(('error', 'report'), [(runner.parser.HHBlocked, 'report_block'),
                                             (runner.parser.HHLoggedOut, 'report_relogin')])
def test_pending_preserved_on_later_page_block(tmp_path, monkeypatch, error, report):
    ctx, fetch = cycle_setup(tmp_path, monkeypatch, [])
    cards = vacancies(4)
    ctx.hh_pending = {'2': cards[1], '3': cards[2], '4': cards[3]}
    ctx.db.add_hh('3', status='matched')
    exc = error('blocked')
    exc.collected = cards[:2]
    runner.parser.collect_vacancies.side_effect = exc
    notify = AsyncMock()
    monkeypatch.setattr(runner, report, notify)
    asyncio.run(runner.run_hh_cycle(ctx, screen_only=True))
    assert list(ctx.hh_pending) == ['1', '2', '4']
    notify.assert_awaited_once_with(ctx)
    fetch.assert_not_awaited()
    ctx.db.close()


def test_pending_reset_only_when_search_changes(tmp_path, monkeypatch):
    ctx, _ = cycle_setup(tmp_path, monkeypatch, [])
    card = vacancies(1)[0]
    ctx.hh_pending = {'1': card}
    runner.parser.collect_vacancies.side_effect = RuntimeError('stop before processing')
    asyncio.run(runner.run_hh_cycle(ctx, screen_only=True))
    assert list(ctx.hh_pending) == ['1']
    ctx.app.cfg.hh.search.professional_role = [2]
    asyncio.run(runner.run_hh_cycle(ctx, screen_only=True))
    assert ctx.hh_pending == {}
    ctx.db.close()


def test_pending_unchanged_when_collection_fails(tmp_path, monkeypatch):
    ctx, _ = cycle_setup(tmp_path, monkeypatch, [])
    ctx.hh_pending = {'1': vacancies(1)[0]}
    runner.parser.collect_vacancies.side_effect = RuntimeError('collection failed')
    asyncio.run(runner.run_hh_cycle(ctx, screen_only=True))
    assert list(ctx.hh_pending) == ['1']
    ctx.db.close()


def test_pending_unchanged_when_preparation_fails(tmp_path, monkeypatch):
    ctx, _ = cycle_setup(tmp_path, monkeypatch, vacancies(1))
    old_pending = {'2': vacancies(2)[1]}
    ctx.hh_pending = old_pending
    monkeypatch.setattr(ctx.db, 'hh_recovery_candidates', Mock(side_effect=RuntimeError('recovery failed')))
    asyncio.run(runner.run_hh_cycle(ctx, screen_only=True))
    assert ctx.hh_pending is old_pending
    ctx.db.close()


def test_pending_recomputation_failure_preserves_cleanup(tmp_path, monkeypatch, caplog):
    ctx, _ = cycle_setup(tmp_path, monkeypatch, vacancies(1))
    old_pending = {'2': vacancies(2)[1]}
    ctx.hh_pending = old_pending

    async def fail_fetch(*args):
        monkeypatch.setattr(ctx.db, 'hh_get', Mock(side_effect=RuntimeError('lookup failed')))
        raise RuntimeError('fetch failed')

    monkeypatch.setattr(runner.parser, 'fetch_vacancy_text', fail_fetch)
    asyncio.run(runner.run_hh_cycle(ctx, screen_only=True))
    assert ctx.hh_pending is old_pending
    assert not ctx.hh_running
    assert any(record.levelno == logging.WARNING and
               'не удалось пересчитать очередь необработанных вакансий' in record.message and
               record.exc_info for record in caplog.records)
    ctx.db.close()


def test_empty_roles_skip_search_and_notify_once(tmp_path, monkeypatch):
    ctx, _ = cycle_setup(tmp_path, monkeypatch, [])
    ctx.app.cfg.hh.search.professional_role = []
    ctx.app.cfg.resumes = []
    ctx.notifier.send.return_value = 123
    assert not runner._hh_search_has_roles(NS(professional_role=[]))
    assert runner._hh_search_has_roles(NS(professional_role=[1]))
    asyncio.run(runner.run_hh_cycle(ctx, screen_only=True))
    asyncio.run(runner.run_hh_cycle(ctx, screen_only=True))
    runner.parser.collect_vacancies.assert_not_awaited()
    ctx.notifier.send.assert_awaited_once()
    assert json.loads(ctx.db.get_meta('hh_roles_missing_alerted')) == ['__single__']
    assert not ctx.hh_running
    ctx.db.close()


def test_missing_roles_notification_retries_after_failure(tmp_path, monkeypatch, caplog):
    ctx, _ = cycle_setup(tmp_path, monkeypatch, [])
    ctx.app.cfg.hh.search.professional_role = []
    ctx.app.cfg.resumes = []
    ctx.notifier.send.side_effect = [RuntimeError('offline'), 123]
    asyncio.run(runner.run_hh_cycle(ctx, screen_only=True))
    assert 'failed to send missing roles alert' in caplog.text
    assert ctx.db.get_meta('hh_roles_missing_alerted') is None
    asyncio.run(runner.run_hh_cycle(ctx, screen_only=True))
    asyncio.run(runner.run_hh_cycle(ctx, screen_only=True))
    assert ctx.notifier.send.await_count == 2
    assert json.loads(ctx.db.get_meta('hh_roles_missing_alerted')) == ['__single__']
    runner.parser.collect_vacancies.assert_not_awaited()
    ctx.db.close()


def test_geo_locked_vacancy_is_skipped_without_llm(tmp_path, monkeypatch):
    analyze = runner._analyze_profiles
    ctx, fetch = cycle_setup(tmp_path, monkeypatch, vacancies(1))
    monkeypatch.setattr(runner, '_analyze_profiles', analyze)
    ctx.app.profile.scoring = {'location_country': 'Armenia'}
    ctx.textgen = NS(analyze_vacancy=Mock(side_effect=AssertionError('must not call LLM')))
    fetch.return_value = 'Fully remote within the UK'
    asyncio.run(runner.run_hh_cycle(ctx, screen_only=True))
    row = ctx.db.hh_get('1')
    assert row['status'] == 'skipped'
    assert row['skip_reason'] == 'удалёнка только united kingdom'
    ctx.textgen.analyze_vacancy.assert_not_called()
    ctx.db.close()


def test_hybrid_vacancy_is_skipped_before_analysis(tmp_path, monkeypatch):
    ctx, fetch = cycle_setup(tmp_path, monkeypatch, vacancies(1))
    fetch.return_value = 'Hybrid role'
    asyncio.run(runner.run_hh_cycle(ctx, screen_only=True))
    row = ctx.db.hh_get('1')
    assert row['status'] == 'skipped' and row['skip_reason'] == OFFICE_CUT_REASON
    runner._analyze_profiles.assert_not_awaited()
    ctx.db.close()


@pytest.mark.parametrize(('preference', 'text', 'expected'), [
    ('hybrid', 'Hybrid role', True), ('hybrid', 'on-site role', False),
    ('any', 'on-site role', True),
])
def test_format_filters_profiles_before_analysis(tmp_path, monkeypatch, preference, text, expected):
    analyze = runner._analyze_profiles
    ctx, fetch = cycle_setup(tmp_path, monkeypatch, vacancies(1))
    a = Profile(scoring={'format_preference': 'remote_only'})
    b = Profile(scoring={'format_preference': preference})
    ctx.app.profile, ctx.app.profiles = a, {'a': a, 'b': b}
    seen = []
    ctx.textgen = NS(analyze_vacancy=lambda text, profile: (seen.append(profile) or {'score': 90, 'reason': 'yes'}))
    monkeypatch.setattr(runner, '_analyze_profiles', analyze)
    fetch.return_value = text
    asyncio.run(runner.run_hh_cycle(ctx, screen_only=True))
    assert seen == ([b] if expected else [])
    ctx.db.close()


def test_fallback_page_boilerplate_does_not_trigger_regex_cut(tmp_path, monkeypatch):
    ctx, fetch = cycle_setup(tmp_path, monkeypatch, vacancies(1))
    fetch.return_value = runner.parser._VacancyText('работа в офисе', False)
    asyncio.run(runner.run_hh_cycle(ctx, screen_only=True))
    runner._analyze_profiles.assert_awaited_once()
    assert ctx.db.hh_get('1')['status'] != 'skipped'
    ctx.db.close()


def test_no_second_office_check_without_v2_format(tmp_path, monkeypatch):
    ctx, _ = cycle_setup(tmp_path, monkeypatch, vacancies(1))
    office = Mock(wraps=runner.office_format)
    monkeypatch.setattr(runner, 'office_format', office)
    monkeypatch.setattr(runner, '_ensure_v2', AsyncMock())
    asyncio.run(runner.run_hh_cycle(ctx, screen_only=True))
    assert office.call_count == 1
    ctx.db.close()


def test_screen_v2_office_is_not_delivered(tmp_path, monkeypatch):
    ctx, _ = cycle_setup(tmp_path, monkeypatch, vacancies(1))
    ctx.notifier.bot = NS(send_message=AsyncMock())
    ctx.notifier.owner_id = 1
    ctx.db.add_hh('1', 'Recruiter', 'Company 1', 'https://hh.ru/vacancy/1')
    ctx.db.hh_update_pre_send('1', status='matched', match_scores=json.dumps(
        {'default': {'score': 90, 'v2': {'score': 80, 'work_format': 'office'}}}))
    monkeypatch.setattr(runner, '_ensure_v2', AsyncMock())
    cards = [(1, False, vacancies(1)[0], {}, None, 'Recruiter position')]
    assert asyncio.run(runner._send_screen_results(ctx, cards, ctx.app.cfg.hh)) == 0
    row = ctx.db.hh_get('1')
    assert row['status'] == 'skipped' and row['skip_reason'] == OFFICE_CUT_REASON
    ctx.notifier.bot.send_message.assert_not_awaited()
    ctx.db.close()


@pytest.mark.parametrize('status', ['questionnaire', 'unknown'])
def test_cycle_manual_result_sends_keyboard(tmp_path, monkeypatch, status):
    ctx, _ = cycle_setup(tmp_path, monkeypatch, vacancies(1))
    monkeypatch.setattr(runner, '_dialog_guarded', AsyncMock(
        return_value=runner.ApplyDialogOutcome('send', 'a', 'cover')))
    submit = AsyncMock(return_value={'status': status})
    monkeypatch.setattr(runner, '_submit_locked', submit)
    asyncio.run(runner.run_hh_cycle(ctx))
    submit.assert_awaited_once()
    assert ctx.db.hh_get('1')['status'] == 'needs_manual'
    assert any(call.kwargs.get('reply_markup') == runner.manual_needed_keyboard('1')
               for call in ctx.notifier.send.await_args_list)
    ctx.db.close()


def test_interactive_limit_stops_scanning(tmp_path, monkeypatch):
    ctx, fetch = cycle_setup(tmp_path, monkeypatch, vacancies(3))
    monkeypatch.setattr(runner, '_dialog_guarded', AsyncMock(return_value=runner.ApplyDialogOutcome('handled')))
    asyncio.run(runner.run_hh_cycle(ctx, max_apply=1))
    assert fetch.await_count == 1
    assert ctx.db.hh_get('2') is None
    ctx.db.close()


def test_interactive_empty_profile_notifies_once_and_releases_cards(tmp_path, monkeypatch, caplog):
    ctx, _ = cycle_setup(tmp_path, monkeypatch, vacancies(2))
    ctx.app.profile = Profile()
    monkeypatch.setattr(runner, '_profile_missing_logged', False)
    submit = AsyncMock()
    monkeypatch.setattr(runner, 'apply_to_vacancy', submit)

    for _ in range(2):
        asyncio.run(runner.run_hh_cycle(ctx, dry_run=False))
        for vacancy_id in ('1', '2'):
            row = ctx.db.hh_get(vacancy_id)
            assert row['status'] == 'matched'
            assert row['last_recommended_run'] is None

    submit.assert_not_awaited()
    assert sum(call.args == (PROFILE_REQUIRED_TEXT,) for call in ctx.notifier.send.await_args_list) == 1
    assert caplog.text.count('interactive applying skipped: profile missing') == 1
    ctx.db.close()


def test_interactive_dialog_unlocks_and_submit_locks(tmp_path, monkeypatch):
    ctx, _ = cycle_setup(tmp_path, monkeypatch, vacancies(1))
    ctx.app.profile_for = lambda _: object()
    ctx.textgen = NS(cover_letter_draft=Mock(return_value=LetterDraft('cover')))

    async def triage(*args, **kwargs):
        assert not runner._HH_LOCK.locked()
        return 'send'

    async def confirm(*args, **kwargs):
        assert not runner._HH_LOCK.locked()
        return Decision('send', 'cover')

    async def submit(*args, **kwargs):
        assert runner._HH_LOCK.locked()
        return {'status': 'dry_run', 'detail': 'ok'}

    ctx.notifier.triage = AsyncMock(side_effect=triage)
    ctx.notifier.confirm = AsyncMock(side_effect=confirm)
    monkeypatch.setattr(runner, 'profile_choices_for_vacancy', Mock(return_value=([('a', 'A')], 'a')))
    monkeypatch.setattr(runner, 'resume_binding_for_key', Mock(return_value=('', '')))
    monkeypatch.setattr(runner, '_guard_cover', Mock(return_value=[]))
    monkeypatch.setattr(runner, 'apply_to_vacancy', AsyncMock(side_effect=submit))
    asyncio.run(runner.run_hh_cycle(ctx))
    ctx.notifier.triage.assert_awaited_once()
    ctx.notifier.confirm.assert_awaited_once()
    runner.apply_to_vacancy.assert_awaited_once()
    ctx.db.close()


def test_interactive_dialog_failure_after_decide_releases_recommendation(tmp_path, monkeypatch):
    ctx, _ = cycle_setup(tmp_path, monkeypatch, vacancies(1))
    ctx.notifier.triage = AsyncMock(return_value='send')
    ctx.app.profile_for = lambda _: object()
    ctx.textgen = NS(cover_letter_draft=Mock(side_effect=RuntimeError('cover failed')))
    monkeypatch.setattr(runner, 'profile_choices_for_vacancy', Mock(return_value=([('a', 'A')], 'a')))

    asyncio.run(runner.run_hh_cycle(ctx))

    row = ctx.db.hh_get('1')
    assert row['status'] == 'matched'
    assert row['recommendation_delivered_at'] is None
    assert row['last_recommended_run'] is None
    ctx.notifier.triage.assert_awaited_once()
    ctx.db.close()


def test_interactive_pause_releases_only_own_cards_and_keeps_duplicate(tmp_path, monkeypatch):
    ctx, _ = cycle_setup(tmp_path, monkeypatch, vacancies(2, duplicate=True))
    ctx.db.add_hh('99', status='matched')
    ctx.db.hh_update_pre_send('99', last_recommended_run='run')
    dialog = AsyncMock(return_value=runner.ApplyDialogOutcome('send', 'a', 'cover'))
    monkeypatch.setattr(runner, '_dialog_guarded', dialog)
    monkeypatch.setattr(runner, '_submit_locked', AsyncMock(return_value=runner._SUBMIT_PAUSED))
    asyncio.run(runner.run_hh_cycle(ctx))
    assert dialog.await_count == 1
    assert ctx.db.hh_get('2')['status'] == 'matched'
    assert ctx.db.hh_get('2')['last_recommended_run'] is None
    assert ctx.db.hh_get('99')['last_recommended_run'] == 'run'
    ctx.db.close()


def test_three_analysis_failures_stop_before_fourth(tmp_path, monkeypatch):
    ctx, fetch = cycle_setup(tmp_path, monkeypatch, vacancies(4))
    monkeypatch.setattr(runner, '_analyze_profiles', AsyncMock(side_effect=runner.HHAnalysisUnparsed()))
    asyncio.run(runner.run_hh_cycle(ctx))
    assert fetch.await_count == 3
    assert ctx.db.hh_get('4') is None
    assert all(ctx.db.hh_get(str(i))['status'] == 'found' and
               ctx.db.hh_get(str(i))['last_attempt_run'] is None for i in range(1, 4))
    assert ctx.db.failure_event_counts('0000', '9999') == {'analysis_unparsed': 3}
    ctx.db.close()


def test_analysis_log_failure_still_releases_attempt(tmp_path, monkeypatch, caplog):
    ctx, _ = cycle_setup(tmp_path, monkeypatch, vacancies(1))
    monkeypatch.setattr(runner, '_analyze_profiles', AsyncMock(side_effect=runner.HHAnalysisUnparsed()))
    monkeypatch.setattr(ctx.db, 'log', Mock(side_effect=RuntimeError('log unavailable')))
    asyncio.run(runner.run_hh_cycle(ctx))
    assert ctx.db.hh_get('1')['status'] == 'found'
    assert ctx.db.hh_get('1')['last_attempt_run'] is None
    assert 'HH analysis event logging failed' in caplog.text
    ctx.db.close()


@pytest.mark.parametrize('markup', [True, False])
def test_submit_releases_tg_claim_on_pause(tmp_path, monkeypatch, markup):
    db = DB(tmp_path / 'claim.db')
    db.add_hh('1', status='drafted')
    ctx = NS(db=db, app=NS(profile=NS(headline='Recruiter')), notifier=NS(send=AsyncMock()), log=logging.getLogger(__name__))

    @asynccontextmanager
    async def page(_ctx):
        if not markup:
            raise runner.HHPaused()
        yield object()

    monkeypatch.setattr(runner, '_guarded_page', page)
    monkeypatch.setattr(runner.block, 'markup_paused', lambda _: markup)
    result = asyncio.run(runner._submit_locked(ctx, '1', 'url', 'cover', 'a',
                                               dry_run=False, release_claim=True))
    assert result is runner._SUBMIT_PAUSED
    assert db.hh_get('1')['status'] == 'matched'
    assert db.failure_event_counts('0000', '9999') == {}
    assert ctx.notifier.send.await_count == int(markup)
    db.close()

@pytest.mark.parametrize(('title', 'hh_text', 'tg_text', 'expected'), [
    ('designer', 'unrelated', 'developer', {'a'}),
    ('', 'designer', 'developer', {'a'}),
    ('', 'unrelated', 'developer', {'b'}),
    ('', 'unrelated', 'unrelated', {'a', 'b'}),
])
def test_manual_apply_profiles(title, hh_text, tg_text, expected):
    profiles = {'a': Profile(filter_keywords=['designer']), 'b': Profile(filter_keywords=['developer'])}
    ctx = NS(app=NS(cfg=NS(tg_monitor=NS(filter=NS(negation=NegationCfg()))), profile=profiles['a'], profiles=profiles))
    assert set(runner._manual_apply_profiles(ctx, hh_text, title, tg_text)) == expected


def test_empty_description_uses_title_gate(tmp_path, monkeypatch):
    from part_tg_monitor.filtering import profile_keyword_gate
    ctx, fetch = cycle_setup(tmp_path, monkeypatch, vacancies(2))
    ctx.app.profile = Profile(headline='Recruiter', filter_keywords=['recruiter'])
    runner.parser.collect_vacancies.return_value[1]['title'] = 'Designer'
    monkeypatch.setattr(runner, 'profile_keyword_gate', profile_keyword_gate)
    fetch.return_value = ''
    update = Mock(wraps=ctx.db.hh_update_pre_send)
    monkeypatch.setattr(ctx.db, 'hh_update_pre_send', update)
    asyncio.run(runner.run_hh_cycle(ctx, screen_only=True))
    runner._analyze_profiles.assert_awaited_once()
    assert set(runner._analyze_profiles.await_args.args[2]) == {'default'}
    row = ctx.db.hh_get('2')
    assert row['status'] == 'skipped' and row['skip_reason']
    assert not any(call.kwargs.get('status') == 'found' and
                   'last_attempt_run' in call.kwargs for call in update.call_args_list)
    ctx.db.close()


pytestmark = pytest.mark.usefixtures('no_style_gate')  # rule 4b: the gate is tested in test_style_gate.py
