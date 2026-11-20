import asyncio
import logging
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from core.config import Config, Profile
from core.db import DB
from core.notify import CHOOSE_BACK, CHOOSE_CANCEL, Decision, Notifier
from core.text_gen import LetterDraft
from part_hh import runner


@pytest.mark.parametrize('choice', ['defer', 'decline', 'apply'])
def test_apply_single_cancel_triage(tmp_path, monkeypatch, choice):
    db = DB(tmp_path / 'db.sqlite')
    db.add_hh('1', 'Recruiter', 'Example', 'https://hh.ru/vacancy/1', status='matched')
    db.update_hh('1', recommendation_data='{"score": 90}',
                 match_scores='{"a": {"score": 90}}')
    decisions = [Decision('skip', 'cover')]
    if choice == 'apply':
        decisions.append(Decision('send', 'edited cover'))
    nf = SimpleNamespace(send=AsyncMock(), confirm=AsyncMock(side_effect=decisions),
                         choose=AsyncMock(return_value='a'), triage=AsyncMock(return_value=choice))
    cover = Mock(return_value=LetterDraft('cover'))
    ctx = SimpleNamespace(hh_resume_ids_resolved=True, resume_ids={}, db=db, app=SimpleNamespace(cfg=Config(), profile=SimpleNamespace(headline='Recruiter'), profile_for=lambda key: key),
                          notifier=nf, textgen=SimpleNamespace(cover_letter_draft=cover),
                          hh_stop_requested=False, log=logging.getLogger('test'))

    @asynccontextmanager
    async def page_context(_ctx):
        yield object()

    monkeypatch.setattr(runner, '_guarded_page', page_context)
    fetch = AsyncMock(return_value='description')
    monkeypatch.setattr(runner.parser, 'fetch_vacancy_text', fetch)
    monkeypatch.setattr(runner, 'profile_choices_for_vacancy',
                        Mock(return_value=([('a', 'A'), ('b', 'B')], 'a')))
    monkeypatch.setattr(runner, 'resume_binding_for_key', Mock(return_value=('hash', 'title')))
    monkeypatch.setattr(runner, '_guard_cover', Mock(return_value=[]))
    apply = AsyncMock(return_value={'status': 'sent'})
    monkeypatch.setattr(runner, 'apply_to_vacancy', apply)
    try:
        asyncio.run(runner.apply_single(ctx, '1'))
        nf.triage.assert_awaited_once()
        card = nf.triage.await_args.args[0]
        assert all(item in card for item in ('Recruiter', 'Example', '90%', 'https://hh.ru/vacancy/1'))
        assert db.hh_get('1')['status'] == {'defer': 'deferred', 'decline': 'declined',
                                            'apply': 'sent'}[choice]
        fetch.assert_awaited_once()
        cover.assert_called_once()
        assert cover.call_args.kwargs['match_score'] == 90      # #264: число фактов — по мэтчу выбранного профиля ('a')
        if choice == 'apply':
            apply.assert_awaited_once()
            assert apply.await_args.args[2] == 'edited cover'
        else:
            apply.assert_not_awaited()
    finally:
        db.close()


def test_apply_dialog_missing_row_uses_fallback_triage_card(monkeypatch):
    db = SimpleNamespace(hh_get=Mock(return_value=None), hh_update_pre_send=Mock())
    nf = SimpleNamespace(choose=AsyncMock(return_value=CHOOSE_CANCEL),
                         confirm=AsyncMock(), triage=AsyncMock(return_value='defer'))
    ctx = SimpleNamespace(hh_resume_ids_resolved=True, resume_ids={}, db=db, notifier=nf, hh_stop_requested=False)
    monkeypatch.setattr(runner, 'profile_choices_for_vacancy',
                        Mock(return_value=([('a', 'A'), ('b', 'B')], 'a')))

    outcome = asyncio.run(runner.run_apply_dialog(
        ctx, vac_id='missing', url='https://example.com/job', title='Recruiter',
        decide_card=None, triage_card=None, include_decide=False, text='description'))

    assert outcome.action == 'handled'
    nf.triage.assert_awaited_once()
    card = nf.triage.await_args.args[0]
    assert card and 'Recruiter' in card and 'https://example.com/job' in card


def test_apply_dialog_stray_back_without_decide_requests_triage(monkeypatch):
    db = SimpleNamespace(hh_get=Mock(return_value={}), hh_update_pre_send=Mock())
    cover = Mock()
    nf = SimpleNamespace(choose=AsyncMock(return_value=CHOOSE_BACK), send=AsyncMock(),
                         confirm=AsyncMock(), triage=AsyncMock(return_value='defer'))
    ctx = SimpleNamespace(hh_resume_ids_resolved=True, resume_ids={}, db=db, notifier=nf, hh_stop_requested=False,
                          app=SimpleNamespace(profile_for=Mock()),
                          textgen=SimpleNamespace(cover_letter_draft=cover))
    monkeypatch.setattr(runner, 'profile_choices_for_vacancy',
                        Mock(return_value=([('a', 'A'), ('b', 'B')], 'a')))

    outcome = asyncio.run(runner.run_apply_dialog(
        ctx, vac_id='1', url='url', title='Title', decide_card=None,
        triage_card='card', include_decide=False, text='description'))

    assert outcome.action == 'handled'
    nf.triage.assert_awaited_once()
    cover.assert_not_called()
    nf.confirm.assert_not_awaited()


def test_apply_dialog_without_decide_disables_choose_back(tmp_path, monkeypatch):
    db = DB(tmp_path / 'db.sqlite')
    db.add_hh('1', status='matched')
    nf = SimpleNamespace(send=AsyncMock(), choose=AsyncMock(return_value=CHOOSE_CANCEL),
                         confirm=AsyncMock(), triage=AsyncMock(return_value='defer'))
    ctx = SimpleNamespace(hh_resume_ids_resolved=True, resume_ids={}, db=db, notifier=nf, hh_stop_requested=False)
    monkeypatch.setattr(runner, 'profile_choices_for_vacancy',
                        Mock(return_value=([('a', 'A'), ('b', 'B')], 'a')))
    try:
        outcome = asyncio.run(runner.run_apply_dialog(
            ctx, vac_id='1', url='url', title='Title', decide_card=None,
            triage_card='card', include_decide=False, text='description'))
        assert outcome.action == 'handled'
        assert nf.choose.await_args.kwargs['allow_back'] is False
        assert nf.choose.await_args.kwargs['allow_cancel'] is True
        nf.confirm.assert_not_awaited()
        assert db.hh_get('1')['status'] == 'deferred'
    finally:
        db.close()


def test_apply_dialog_declines_deferred_after_resume_cancel(tmp_path, monkeypatch):
    db = DB(tmp_path / 'db.sqlite')
    db.add_hh('1', status='deferred')
    nf = SimpleNamespace(send=AsyncMock(), choose=AsyncMock(return_value=CHOOSE_CANCEL),
                         confirm=AsyncMock(), triage=AsyncMock(return_value='decline'))
    ctx = SimpleNamespace(hh_resume_ids_resolved=True, resume_ids={}, db=db, notifier=nf, hh_stop_requested=False)
    monkeypatch.setattr(runner, 'profile_choices_for_vacancy',
                        Mock(return_value=([('a', 'A'), ('b', 'B')], 'a')))
    try:
        outcome = asyncio.run(runner.run_apply_dialog(
            ctx, vac_id='1', url='url', title='Title', decide_card=None,
            triage_card='card', include_decide=False, text='description'))
        assert outcome.action == 'handled'
        nf.choose.assert_awaited_once()
        nf.triage.assert_awaited_once()
        row = db.hh_get('1')
        assert row['status'] == 'declined'
        assert row['skip_reason'] == 'не интересно (владелец)'
    finally:
        db.close()


def test_apply_dialog_single_resume_back_requests_triage(tmp_path, monkeypatch):
    db = DB(tmp_path / 'db.sqlite')
    db.add_hh('1', status='matched')
    nf = SimpleNamespace(send=AsyncMock(), choose=AsyncMock(),
                         confirm=AsyncMock(return_value=Decision('back', 'cover')),
                         triage=AsyncMock(return_value='decline'))
    ctx = SimpleNamespace(hh_resume_ids_resolved=True, resume_ids={}, db=db, notifier=nf, hh_stop_requested=False,
                          app=SimpleNamespace(cfg=Config(), profile_for=lambda key: key),
                          textgen=SimpleNamespace(cover_letter_draft=Mock(return_value=LetterDraft('cover'))))
    monkeypatch.setattr(runner, 'profile_choices_for_vacancy',
                        Mock(return_value=([('a', 'A')], 'a')))
    monkeypatch.setattr(runner, '_guard_cover', Mock(return_value=[]))
    try:
        outcome = asyncio.run(runner.run_apply_dialog(
            ctx, vac_id='1', url='url', title='Title', decide_card=None,
            triage_card='card', include_decide=False, text='description'))
        assert outcome.action == 'handled'
        nf.choose.assert_not_awaited()
        nf.triage.assert_awaited_once()
        assert db.hh_get('1')['status'] == 'declined'
    finally:
        db.close()


def test_apply_dialog_warns_about_company_leak(tmp_path, monkeypatch):
    db = DB(tmp_path / 'db.sqlite')
    db.add_hh('1', status='matched')
    profile = Profile(experience=[{'company': 'Acme'}])
    nf = SimpleNamespace(send=AsyncMock(), choose=AsyncMock(),
                         confirm=AsyncMock(return_value=Decision('send', 'edited')),
                         triage=AsyncMock())
    ctx = SimpleNamespace(db=db, notifier=nf, hh_stop_requested=False,
                          app=SimpleNamespace(cfg=Config(), profile_for=lambda key: profile),
                          textgen=SimpleNamespace(cover_letter_draft=Mock(return_value=LetterDraft('Worked at Acme'))))
    monkeypatch.setattr(runner, 'profile_choices_for_vacancy', Mock(return_value=([('a', 'A')], 'a')))
    monkeypatch.setattr(runner, '_guard_cover', Mock(return_value=[]))
    try:
        outcome = asyncio.run(runner.run_apply_dialog(
            ctx, vac_id='1', url='url', title='Title', decide_card=None,
            triage_card='card', include_decide=False, text='description'))
        assert outcome.action == 'submit'
        assert nf.confirm.await_args.kwargs['header'].startswith(
            '⚠️ В письме осталось название компании: Acme — поправь перед отправкой\n')
    finally:
        db.close()


@pytest.mark.parametrize('stage,choice', [
    ('cover', 'apply'), ('cover', 'apply_stop'), ('cover', 'defer'), ('cover', 'decline'),
    ('choose', 'defer'), ('choose', 'decline'),
    ('cover', 'defer_sent'), ('cover', 'decline_sent'), ('cover', 'cancel_stop'),
])
def test_cancel_triage_cycle(tmp_path, monkeypatch, stage, choice):
    db = DB(tmp_path / 'db.sqlite')
    db.add_hh('1', 'Recruiter', 'Example', 'https://hh.ru/vacancy/1', status='matched')
    db.update_hh('1', recommendation_data='{"score": 90}', match_scores='{}')
    confirmations = []
    if stage == 'cover':
        confirmations.append(Decision('skip', 'cover'))
        if choice == 'apply':
            confirmations.append(Decision('send', 'cover'))
    nf = SimpleNamespace(send=AsyncMock(), confirm=AsyncMock(side_effect=confirmations),
                         choose=AsyncMock(return_value=CHOOSE_CANCEL if stage == 'choose' else 'a'),
                         triage=AsyncMock(side_effect=['send', choice]))
    cover = Mock(return_value=LetterDraft('cover'))
    ctx = SimpleNamespace(hh_resume_ids_resolved=True, resume_ids={}, db=db, app=SimpleNamespace(cfg=Config(), profile={},
                          profile_for=lambda key: key), notifier=nf,
                          textgen=SimpleNamespace(cover_letter_draft=cover), run_id='new-run',
                          hh_running=False, hh_deferred_active=False, hh_pending={}, hh_pending_key='',
                          hh_stop_requested=False, log=logging.getLogger('test'))
    ctx.app.cfg.hh.search.professional_role = [118]

    if choice == 'cancel_stop':
        async def confirm_with_stop(*args, **kwargs):
            ctx.hh_stop_requested = True
            return Decision('skip', 'cover')
        nf.confirm.side_effect = confirm_with_stop
    elif choice == 'apply_stop':
        async def stop_during_triage(*args, **kwargs):
            if nf.triage.await_count == 1:
                return 'send'
            ctx.hh_stop_requested = True
            return 'apply'
        nf.triage.side_effect = stop_during_triage
    elif choice.endswith('_sent'):
        async def sent_during_triage(*args, **kwargs):
            if nf.triage.await_count == 1:
                return 'send'
            db.update_hh('1', status='sent', skip_reason=None)
            return choice.removesuffix('_sent')
        nf.triage.side_effect = sent_during_triage

    @asynccontextmanager
    async def page_context(_ctx):
        yield object()

    monkeypatch.setattr(runner, '_guarded_page', page_context)
    monkeypatch.setattr(runner.parser, 'collect_vacancies', AsyncMock(return_value=[]))
    monkeypatch.setattr(runner.parser, 'fetch_vacancy_text', AsyncMock(return_value='description'))
    monkeypatch.setattr(runner, 'profile_choices_for_vacancy',
                        Mock(return_value=([('a', 'A'), ('b', 'B')], 'a')))
    monkeypatch.setattr(runner, 'resume_binding_for_key', Mock(return_value=('hash', 'title')))
    monkeypatch.setattr(runner, '_guard_cover', Mock(return_value=[]))
    monkeypatch.setattr(runner, '_human_delay', AsyncMock())
    apply = AsyncMock(return_value={'status': 'sent'})
    monkeypatch.setattr(runner, 'apply_to_vacancy', apply)
    try:
        asyncio.run(runner.run_hh_cycle(ctx))
        assert nf.triage.await_count == (1 if choice == 'cancel_stop' else 2)
        row = db.hh_get('1')
        assert row['status'] == {'apply': 'sent', 'apply_stop': 'drafted',
                                 'defer': 'deferred', 'decline': 'declined',
                                 'defer_sent': 'sent', 'decline_sent': 'sent',
                                 'cancel_stop': 'skipped'}[choice]
        assert row['skip_reason'] == {'apply': None, 'apply_stop': None, 'defer': 'отложено владельцем',
                                      'decline': 'не интересно (владелец)',
                                      'defer_sent': None, 'decline_sent': None,
                                      'cancel_stop': 'прервано по /stop'}[choice]
        if choice == 'apply':
            apply.assert_awaited_once()
            assert nf.confirm.await_count == 2
            cover.assert_called_once()
        else:
            apply.assert_not_awaited()
    finally:
        db.close()


def test_deferred_query_and_card(tmp_path):
    db = DB(tmp_path / 'db.sqlite')
    try:
        for vid, status in [('1', 'deferred'), ('2', 'sent'), ('3', 'deferred')]:
            db.add_hh(vid, 'Title', 'Company', 'https://hh.ru/vacancy/' + vid, status=status)
            db.conn.execute('UPDATE hh_applications SET created_at=? WHERE vacancy_id=?', (vid, vid))
        db.update_hh('3', match_scores='{"a": {"score": 72}, "b": {"score": 91}}')
        rows = db.hh_deferred()
        assert [row['vacancy_id'] for row in rows] == ['3', '1']
        assert '91% · b' in runner._deferred_card(rows[0])
        assert 'Мэтч' not in runner._deferred_card({'title': 'T', 'company': '', 'url': 'U'})
        for scores in ('bad', '[]', '{"a": 99}', '{"a": {"score": true}}'):
            assert 'Мэтч' not in runner._deferred_card(
                {'title': 'T', 'company': '', 'url': 'U', 'match_scores': scores})
        card = runner._deferred_card({'title': 'T', 'company': '', 'url': 'U',
                                      'match_scores': '{"a": 99, "b": {"score": 70}}'})
        assert '70%' in card and '99%' not in card
    finally:
        db.close()


def test_screening_card_shows_profile_and_reason():
    card = runner._format_card(
        {'title': 'Role', 'company': 'Company', 'url': 'url'},
        {'score': 72}, row={'match_scores': '{"senior_ta":{"score":72,"reason":"fit"}}'})
    assert '🎯 Мэтч: 72% · senior_ta' in card
    assert '💬 fit' in card


def test_screening_card_falls_back_to_info_reason():
    card = runner._format_card(
        {'title': 'Role', 'company': 'Company', 'url': 'url'},
        {'reason': '  ' + 'a' * 160 + '\nmore  '}, row=None)
    assert '💬 ' + 'a' * 159 + '…' in card.splitlines()


def test_screening_card_does_not_duplicate_stored_reason():
    card = runner._format_card(
        {'title': 'Role', 'company': 'Company', 'url': 'url'},
        {'reason': 'fallback'},
        row={'match_scores': '{"senior_ta":{"score":72,"reason":"fit"}}'})
    assert [line for line in card.splitlines() if line.startswith('💬 ')] == ['💬 fit']


@pytest.mark.parametrize('choice', ['defer', 'decline', 'write'])
def test_tg_deferred_query_and_list(tmp_path, monkeypatch, choice):
    import part_tg_outreach as outreach

    db = DB(tmp_path / 'db.sqlite')
    try:
        first = db.add_tg_vacancy('channel', 1, 'Recruiter vacancy', apply_method='telegram')
        second = db.add_tg_vacancy('channel', 2, 'Other vacancy', apply_method='telegram')
        db.update_tg_vacancy(first, outreach_status='deferred')
        db.update_tg_vacancy(second, outreach_status='declined')
        assert [row['id'] for row in db.tg_deferred()] == [first]
        assert outreach.tg_deferred_card({}) == 'Вакансия'
        nf = SimpleNamespace(send=AsyncMock(), triage=AsyncMock(return_value=choice))
        ctx = SimpleNamespace(hh_resume_ids_resolved=True, resume_ids={}, db=db, notifier=nf, hh_running=False,
                              hh_deferred_active=False, hh_stop_requested=False)
        ctx.app = SimpleNamespace(cfg=Config(), profile_for=lambda key: SimpleNamespace(location='Белград'))
        task = AsyncMock()
        monkeypatch.setattr(outreach, 'outreach_task', task)
        asyncio.run(runner.show_deferred(ctx))
        assert '✈️ TG: ' in nf.triage.await_args.args[0]
        assert 'Recruiter vacancy' in nf.triage.await_args.args[0]
        assert nf.triage.await_args.args[1][0] == ('write', '✍️ Написать')
        assert db.get_tg_vacancy(first)['outreach_status'] == ('declined' if choice == 'decline' else 'deferred')
        if choice == 'write':
            task.assert_awaited_once_with(ctx, first)
        else:
            task.assert_not_awaited()
    finally:
        db.close()


@pytest.mark.parametrize('method,choice', [('site', 'open'), ('email', 'mail')])
def test_tg_deferred_external_action(tmp_path, monkeypatch, method, choice):
    import part_tg_outreach as outreach

    db = DB(tmp_path / 'db.sqlite')
    try:
        url = 'https://example.com/jobs/1' if method == 'site' else 'jobs@example.com'
        vac_id = db.add_tg_vacancy('channel', 1, 'Vacancy', apply_method=method, apply_url=url)
        db.update_tg_vacancy(vac_id, outreach_status='deferred')
        nf = SimpleNamespace(send=AsyncMock(), triage=AsyncMock(return_value=choice))
        ctx = SimpleNamespace(hh_resume_ids_resolved=True, resume_ids={}, db=db, notifier=nf,
                              hh_running=False, hh_deferred_active=False, hh_stop_requested=False)
        ctx.app = SimpleNamespace(cfg=Config(), profile_for=lambda key: SimpleNamespace(location='Белград'))
        task, mail = AsyncMock(), AsyncMock()
        monkeypatch.setattr(outreach, 'outreach_task', task)
        monkeypatch.setattr(outreach, 'mail_task', mail)
        asyncio.run(runner.show_deferred(ctx))
        assert nf.triage.await_args.args[1][0][0] == choice
        task.assert_not_awaited()
        assert db.get_tg_vacancy(vac_id)['outreach_status'] == 'deferred'
        if method == 'site':
            nf.send.assert_awaited_once()
            keyboard = nf.send.await_args.kwargs['reply_markup'].inline_keyboard
            assert len(keyboard) == 1 and len(keyboard[0]) == 1
            assert keyboard[0][0].url == url
            mail.assert_not_awaited()
        else:
            mail.assert_awaited_once_with(ctx, vac_id)
    finally:
        db.close()


def test_tg_deferred_mail_failure_continues(tmp_path, monkeypatch):
    import part_tg_outreach as outreach

    db = DB(tmp_path / 'db.sqlite')
    try:
        mail_id = db.add_tg_vacancy('channel', 1, 'Mail vacancy', apply_method='email')
        next_id = db.add_tg_vacancy('channel', 2, 'Next vacancy', apply_method='telegram')
        for vac_id, created in [(mail_id, '2026-01-02'), (next_id, '2026-01-01')]:
            db.update_tg_vacancy(vac_id, outreach_status='deferred')
            db.conn.execute('UPDATE tg_vacancies SET created_at=? WHERE id=?', (created, vac_id))
        nf = SimpleNamespace(send=AsyncMock(), triage=AsyncMock(side_effect=['mail', 'write']))
        ctx = SimpleNamespace(hh_resume_ids_resolved=True, resume_ids={}, db=db, notifier=nf,
                              hh_running=False, hh_deferred_active=False, hh_stop_requested=False, log=Mock())
        ctx.app = SimpleNamespace(cfg=Config(), profile_for=lambda key: SimpleNamespace(location='Белград'))
        mail, task = AsyncMock(side_effect=RuntimeError('failed')), AsyncMock()
        monkeypatch.setattr(outreach, 'mail_task', mail)
        monkeypatch.setattr(outreach, 'outreach_task', task)
        asyncio.run(runner.show_deferred(ctx))
        mail.assert_awaited_once_with(ctx, mail_id)
        nf.send.assert_any_await('Не удалось подготовить черновик письма, проверьте вакансию вручную.')
        task.assert_awaited_once_with(ctx, next_id)
        ctx.log.warning.assert_called_once()
    finally:
        db.close()


@pytest.mark.parametrize('choice,notice_fails', [('write', False), ('write', True), ('mail', True)])
def test_tg_deferred_task_and_notice_failure_continues(tmp_path, monkeypatch, choice, notice_fails):
    import part_tg_outreach as outreach

    db = DB(tmp_path / 'db.sqlite')
    try:
        first = db.add_tg_vacancy('channel', 1, 'First', apply_method='email' if choice == 'mail' else 'telegram')
        second = db.add_tg_vacancy('channel', 2, 'Second', apply_method='telegram')
        for vac_id, created in [(first, '2026-01-02'), (second, '2026-01-01')]:
            db.update_tg_vacancy(vac_id, outreach_status='deferred')
            db.conn.execute('UPDATE tg_vacancies SET created_at=? WHERE id=?', (created, vac_id))
        nf = SimpleNamespace(send=AsyncMock(side_effect=RuntimeError('notice') if notice_fails else None),
                             triage=AsyncMock(side_effect=[choice, 'write']))
        ctx = SimpleNamespace(db=db, notifier=nf, hh_running=False, hh_deferred_active=False,
                              hh_stop_requested=False, log=Mock())
        ctx.app = SimpleNamespace(cfg=Config(), profile_for=lambda key: SimpleNamespace(location='Белград'))
        task = AsyncMock(side_effect=[RuntimeError('failed'), None] if choice == 'write' else [None])
        monkeypatch.setattr(outreach, 'outreach_task', task)
        monkeypatch.setattr(outreach, 'mail_task', AsyncMock(side_effect=RuntimeError('failed')))
        asyncio.run(runner.show_deferred(ctx))
        assert task.await_args_list[-1].args == (ctx, second)
        assert nf.triage.await_count == 2
        expected = ('Не удалось подготовить отклик, проверьте вакансию вручную.' if choice == 'write'
                    else 'Не удалось подготовить черновик письма, проверьте вакансию вручную.')
        nf.send.assert_awaited_once_with(expected)
        assert ctx.log.warning.call_count == (2 if notice_fails else 1)
    finally:
        db.close()


def test_deferred_funnel_also_counts_as_matched(tmp_path):
    db = DB(tmp_path / 'db.sqlite')
    try:
        db.add_hh('1', status='deferred')
        hh = db.funnel('2000-01-01', '2100-01-01')['hh']
        assert hh['deferred'] == 1
        assert hh['matched'] == 1
        assert hh['declined'] == 0
    finally:
        db.close()


@pytest.mark.parametrize('already_running', [False, True])
def test_deferred_stop_respects_flag_ownership(tmp_path, already_running):
    db = DB(tmp_path / 'db.sqlite')
    try:
        db.add_hh('1', 'First', 'Company', 'url', status='deferred')
        db.add_hh('2', 'Second', 'Company', 'url', status='deferred')
        nf = SimpleNamespace(send=AsyncMock())
        ctx = SimpleNamespace(hh_resume_ids_resolved=True, resume_ids={}, db=db, notifier=nf, hh_running=already_running,
                              hh_deferred_active=False, hh_stop_requested=False)

        async def stop_during_triage(*args, **kwargs):
            assert ctx.hh_deferred_active
            assert ctx.hh_running is already_running
            ctx.hh_stop_requested = True
            return 'defer'

        nf.triage = AsyncMock(side_effect=stop_during_triage)
        asyncio.run(runner.show_deferred(ctx))
        nf.triage.assert_awaited_once()
        assert ctx.hh_running is already_running
        assert not ctx.hh_deferred_active
        assert ctx.hh_stop_requested is already_running
    finally:
        db.close()


def test_deferred_can_become_draft_without_overwriting_declined(tmp_path):
    db = DB(tmp_path / 'db.sqlite')
    try:
        db.add_hh('1', status='deferred')
        assert db.hh_save_cover_draft('1', 'cover')
        assert db.hh_get('1')['status'] == 'drafted'
        db.update_hh('1', status='declined')
        assert not db.hh_save_cover_draft('1', 'new cover')
        assert db.hh_get('1')['status'] == 'declined'
    finally:
        db.close()


def test_deferred_view_is_not_reentrant(tmp_path):
    db = DB(tmp_path / 'db.sqlite')
    try:
        db.add_hh('1', status='deferred')
        nf = SimpleNamespace(send=AsyncMock())
        ctx = SimpleNamespace(hh_resume_ids_resolved=True, resume_ids={}, db=db, notifier=nf, hh_running=False,
                              hh_deferred_active=False, hh_stop_requested=False)

        async def run():
            entered = asyncio.Event()
            release = asyncio.Event()

            async def triage(*args, **kwargs):
                entered.set()
                await release.wait()
                return 'defer'

            nf.triage = AsyncMock(side_effect=triage)
            first = asyncio.create_task(runner.show_deferred(ctx))
            await entered.wait()
            await runner.show_deferred(ctx)
            nf.triage.assert_awaited_once()
            nf.send.assert_awaited_with('Просмотр отложенных уже идёт.')
            release.set()
            await first

        asyncio.run(run())
        assert not ctx.hh_deferred_active
    finally:
        db.close()


@pytest.mark.parametrize('status', ['sent', 'submitting'])
def test_deferred_decline_does_not_overwrite_concurrent_apply(tmp_path, status):
    db = DB(tmp_path / 'db.sqlite')
    try:
        db.add_hh('1', status='deferred')
        nf = SimpleNamespace(send=AsyncMock())
        ctx = SimpleNamespace(hh_resume_ids_resolved=True, resume_ids={}, db=db, notifier=nf, hh_running=False,
                              hh_deferred_active=False, hh_stop_requested=False)

        async def triage(*args, **kwargs):
            db.update_hh('1', status=status)
            return 'decline'

        nf.triage = AsyncMock(side_effect=triage)
        asyncio.run(runner.show_deferred(ctx))
        assert db.hh_get('1')['status'] == status
        nf.send.assert_awaited_with('Статус вакансии уже изменился.')
    finally:
        db.close()


def test_deferred_cannot_be_updated_by_screening(tmp_path):
    db = DB(tmp_path / 'db.sqlite')
    try:
        db.add_hh('1', status='deferred')
        assert not db.hh_update_pre_send('1', status='matched')
        assert db.hh_get('1')['status'] == 'deferred'
        assert db.hh_decline_if_pre_send('1')
        assert db.hh_get('1')['status'] == 'declined'
    finally:
        db.close()


@pytest.mark.parametrize('choice', ['apply', 'defer', 'decline'])
def test_show_deferred_and_stale_row(tmp_path, monkeypatch, choice):
    db = DB(tmp_path / 'db.sqlite')
    db.add_hh('1', 'Title', 'Company', 'url', status='deferred')
    db.add_hh('2', 'Stale', 'Company', 'url', status='deferred')
    rows = db.hh_deferred()
    db.update_hh('2', status='sent')
    monkeypatch.setattr(db, 'hh_deferred', lambda: rows)
    apply = AsyncMock()
    monkeypatch.setattr(runner, 'apply_single', apply)
    nf = SimpleNamespace(send=AsyncMock(), triage=AsyncMock(return_value=choice))
    ctx = SimpleNamespace(hh_resume_ids_resolved=True, resume_ids={}, db=db, notifier=nf, hh_running=False, hh_deferred_active=False,
                          hh_stop_requested=False)
    try:
        asyncio.run(runner.show_deferred(ctx))
        nf.triage.assert_awaited_once()
        assert 'Title' in nf.triage.await_args.args[0]
        if choice == 'apply':
            apply.assert_awaited_once_with(ctx, '1', dry_run=False)
        else:
            apply.assert_not_awaited()
        assert db.hh_get('1')['status'] == ('declined' if choice == 'decline' else 'deferred')
        if choice == 'decline':
            assert db.hh_get('1')['skip_reason'] == 'не интересно (владелец)'
        assert db.hh_get('2')['status'] == 'sent'
    finally:
        db.close()


def test_deferred_stop_during_card_prevents_apply(tmp_path, monkeypatch):
    db = DB(tmp_path / 'db.sqlite')
    try:
        db.add_hh('1', status='deferred')
        db.add_hh('2', status='deferred')
        nf = SimpleNamespace(send=AsyncMock())
        ctx = SimpleNamespace(hh_resume_ids_resolved=True, resume_ids={}, db=db, notifier=nf, hh_running=False,
                              hh_deferred_active=False, hh_stop_requested=False)

        async def stop_during_triage(*args, **kwargs):
            ctx.hh_stop_requested = True
            return 'apply'

        nf.triage = AsyncMock(side_effect=stop_during_triage)
        apply = AsyncMock()
        monkeypatch.setattr(runner, 'apply_single', apply)
        asyncio.run(runner.show_deferred(ctx))
        nf.triage.assert_awaited_once()
        apply.assert_not_awaited()
        assert not ctx.hh_deferred_active
    finally:
        db.close()


def test_deferred_does_not_clear_stop_if_cycle_starts_during_card(tmp_path):
    db = DB(tmp_path / 'db.sqlite')
    try:
        db.add_hh('1', status='deferred')
        nf = SimpleNamespace(send=AsyncMock())
        ctx = SimpleNamespace(hh_resume_ids_resolved=True, resume_ids={}, db=db, notifier=nf, hh_running=False,
                              hh_deferred_active=False, hh_stop_requested=False)

        async def cycle_starts_during_triage(*args, **kwargs):
            assert ctx.hh_deferred_active and not ctx.hh_running
            ctx.hh_running = True
            ctx.hh_stop_requested = True
            return 'defer'

        nf.triage = AsyncMock(side_effect=cycle_starts_during_triage)
        asyncio.run(runner.show_deferred(ctx))
        assert ctx.hh_running and ctx.hh_stop_requested
        assert not ctx.hh_deferred_active
    finally:
        db.close()


def test_triage_single_option_callback():
    async def run():
        nf = Notifier('123456:ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghi', 123)
        nf.bot.send_message = AsyncMock()
        task = asyncio.create_task(nf.triage('card', [('apply', 'Apply')], header='Header'))
        await asyncio.sleep(0)
        args = nf.bot.send_message.await_args
        assert args.args[1] == 'Header\n\ncard'
        rows = args.kwargs['reply_markup'].inline_keyboard
        assert len(rows) == 1 and rows[0][0].text == 'Apply'
        cb = SimpleNamespace(data=rows[0][0].callback_data, answer=AsyncMock(),
                             message=SimpleNamespace(edit_reply_markup=AsyncMock()))
        await nf._on_choice(cb)
        assert await task == 'apply'
        assert not nf._choices
        cb.message.edit_reply_markup.assert_awaited_once_with(reply_markup=None)
    asyncio.run(run())


pytestmark = pytest.mark.usefixtures('no_style_gate')  # rule 4b: the gate is tested in test_style_gate.py


def test_hh_chosen_match_uses_chosen_profile_score_only():
    row = {'match_scores': '{"a": {"score": 85}, "b": {"score": 45}}'}
    assert runner._chosen_match(row, 'b') == 45 and runner._chosen_match(row, 'a') == 85
    assert runner._chosen_match(row, 'zzz') is None      # нет оценки профиля — не передаём
    for raw in (None, '', 'bad', '[1]', '{"b": null}', '{"b": {"score": "x"}}'):
        assert runner._chosen_match({'match_scores': raw}, 'b') is None
    assert runner._chosen_match(None, 'b') is None and runner._chosen_match({}, 'b') is None
