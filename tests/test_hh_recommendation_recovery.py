import asyncio
import json
import logging
import sqlite3
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from core.config import Config, Profile
from core.db import DB
from core.text_gen import LetterDraft
from part_hh import runner


def _resume_ctx(meta=None):
    return SimpleNamespace(
        hh_resume_ids_resolved=False, hh_resume_ids_attempts=0, resume_ids={},
        app=SimpleNamespace(cfg=SimpleNamespace(
            resumes=[SimpleNamespace(key='lead', hh_title='Lead', hh_id='cfg')],
            hh=SimpleNamespace(base_url='https://hh.ru'))),
        db=SimpleNamespace(get_meta=Mock(return_value=meta), set_meta=Mock()), log=Mock(),
    )


@pytest.mark.parametrize('error', [runner.parser.HHBlocked, runner.parser.HHLoggedOut,
                                  runner.parser.HHCheckUnknown])
def test_resume_ids_blocked_propagates(monkeypatch, error):
    ctx = _resume_ctx()
    monkeypatch.setattr(runner.parser, 'collect_resume_ids', AsyncMock(side_effect=error('x')))
    with pytest.raises(error):
        asyncio.run(runner.ensure_resume_ids(ctx, object()))
    assert ctx.hh_resume_ids_resolved is False


@pytest.mark.parametrize('attempts, resolved', [(0, False), (2, True)])
def test_resume_ids_empty_retries_are_bounded(monkeypatch, attempts, resolved):
    ctx = _resume_ctx()
    ctx.hh_resume_ids_attempts = attempts
    collect = AsyncMock(return_value=[])
    monkeypatch.setattr(runner.parser, 'collect_resume_ids', collect)
    asyncio.run(runner.ensure_resume_ids(ctx, object()))
    assert ctx.hh_resume_ids_attempts == attempts + 1
    assert ctx.hh_resume_ids_resolved is resolved
    ctx.db.set_meta.assert_not_called()
    if resolved:
        asyncio.run(runner.ensure_resume_ids(ctx, object()))
        assert collect.await_count == 1


def test_resume_ids_malformed_meta(monkeypatch):
    ctx = _resume_ctx('not-json')
    monkeypatch.setattr(runner.parser, 'collect_resume_ids', AsyncMock(return_value=[('Lead', 'freshid')]))
    asyncio.run(runner.ensure_resume_ids(ctx, object()))
    assert ctx.resume_ids['lead'] == 'freshid'
    assert ctx.hh_resume_ids_resolved is True


def test_resume_ids_prunes_removed_bindings(monkeypatch):
    ctx = _resume_ctx(json.dumps({'removed': 'old', 'untitled': 'keep'}))
    ctx.app.cfg.resumes.append(SimpleNamespace(key='untitled', hh_title='', hh_id='cfg'))
    monkeypatch.setattr(runner.parser, 'collect_resume_ids', AsyncMock(return_value=[('Lead', 'freshid')]))
    asyncio.run(runner.ensure_resume_ids(ctx, object()))
    assert ctx.resume_ids == {'lead': 'freshid', 'untitled': 'keep'}
    assert json.loads(ctx.db.set_meta.call_args.args[1]) == ctx.resume_ids


@pytest.mark.parametrize('entries, expected_id', [
    ([('Some Other Resume', 'otherid')], 'configcfg'),
    ([('Lead Recruiter', 'freshid')], 'freshid'),
])
def test_ensure_resume_ids_reconciles_live_results(monkeypatch, entries, expected_id):
    binding = SimpleNamespace(key='lead', hh_title='Lead Recruiter', hh_id='configcfg')
    untitled = SimpleNamespace(key='untitled', hh_title='', hh_id='configured')
    db = SimpleNamespace(get_meta=Mock(return_value=json.dumps({'lead': 'staleid'})),
                         set_meta=Mock())
    ctx = SimpleNamespace(
        app=SimpleNamespace(cfg=SimpleNamespace(resumes=[binding, untitled],
                                                hh=SimpleNamespace(base_url='https://hh.ru'))),
        db=db, log=Mock(), resume_ids={'lead': 'staleid', 'untitled': 'keepid'},
        hh_resume_ids_resolved=False,
    )
    monkeypatch.setattr(runner.parser, 'collect_resume_ids', AsyncMock(return_value=entries))

    asyncio.run(runner.ensure_resume_ids(ctx, object()))

    assert runner.resume_binding_for_key(ctx, 'lead') == (expected_id, 'Lead Recruiter')
    assert ctx.resume_ids == ({'untitled': 'keepid'} if expected_id == 'configcfg'
                              else {'lead': 'freshid', 'untitled': 'keepid'})
    db.set_meta.assert_called_once()
    meta_key, meta_value = db.set_meta.call_args.args
    assert meta_key == 'hh_resume_ids'
    assert json.loads(meta_value) == ctx.resume_ids
    assert ctx.hh_resume_ids_resolved is True


def test_only_undelivered_and_unfinished_items_recover_after_restart(tmp_path):
    db = DB(tmp_path / "db.sqlite")
    try:
        for vacancy_id, status in [("1", "matched"), ("2", "matched"),
                                   ("3", "declined"), ("4", "drafted"),
                                   ("5", "needs_manual"), ("6", "sent"),
                                   ("7", "found")]:
            db.add_hh(vacancy_id, status=status)
        db.update_hh("1", recommendation_delivered_at="2026-10-29T00:00:00+00:00")
        assert {r["vacancy_id"] for r in db.hh_recovery_candidates("new-run")} == {"2", "4", "7"}
        assert not db.hh_update_pre_send("3", status="matched")
        assert db.hh_get("3")["status"] == "declined"
    finally:
        db.close()


def test_clicked_apply_is_recoverable_and_cannot_start_twice(tmp_path):
    db = DB(tmp_path / "intent.sqlite")
    try:
        db.add_hh("1", status="matched")
        db.update_hh("1", recommendation_delivered_at="2026-10-29T00:00:00+00:00")
        assert db.hh_begin_apply("1", "run-a")
        assert not db.hh_begin_apply("1", "run-a")
        assert db.hh_recovery_candidates("run-a") == []
        assert [r["vacancy_id"] for r in db.hh_recovery_candidates("run-b")] == ["1"]
        assert db.hh_decline_if_pre_send("1")
        assert not db.hh_begin_apply("1", "run-b")
        assert db.hh_recovery_candidates("run-b") == []
    finally:
        db.close()


def test_legacy_matched_rows_are_not_reissued_on_migration(tmp_path):
    path = tmp_path / "legacy.sqlite"
    db = DB(path)
    db.add_hh("legacy", status="matched")
    db.close()
    with sqlite3.connect(path) as conn:
        conn.execute("ALTER TABLE hh_applications DROP COLUMN recommendation_delivered_at")
    db = DB(path)
    try:
        assert db.hh_get("legacy")["recommendation_delivered_at"]
        assert db.hh_recovery_candidates("new-run") == []
    finally:
        db.close()


def test_screen_delivery_recorded_and_repeated_or_declined_cards_skipped(tmp_path, monkeypatch):
    db = DB(tmp_path / "db.sqlite")
    cfg = Config()
    send = AsyncMock()
    ctx = SimpleNamespace(hh_resume_ids_resolved=True, resume_ids={}, db=db, app=SimpleNamespace(cfg=cfg),
                          notifier=SimpleNamespace(owner_id=1, bot=SimpleNamespace(send_message=send)))
    info = {"score": 80}
    vac = {"id": "1", "title": "Recruiter", "company": "Example", "url": "https://hh.ru/vacancy/1"}
    cards = [(0.7, False, vac, info, None)]
    db.add_hh("1", status="matched")
    monkeypatch.setattr(runner, "_HH_CARD_LOCK", asyncio.Lock())
    try:
        assert asyncio.run(runner._send_screen_results(ctx, cards, cfg.hh)) == 1
        assert db.hh_get("1")["recommendation_delivered_at"]
        assert db.hh_recovery_candidates("restart") == []
        assert asyncio.run(runner._send_screen_results(ctx, cards, cfg.hh)) == 0
        assert send.await_count == 1
        db.hh_decline_if_pre_send("1")
        assert asyncio.run(runner._send_screen_results(ctx, cards, cfg.hh)) == 0
        assert send.await_count == 1
        assert db.hh_get("1")["status"] == "declined"
    finally:
        db.close()


def test_screen_delivery_failure_keeps_undelivered_for_restart(tmp_path, monkeypatch):
    db = DB(tmp_path / "db.sqlite")
    cfg = Config()
    send = AsyncMock(side_effect=RuntimeError("temporary failure"))
    ctx = SimpleNamespace(hh_resume_ids_resolved=True, resume_ids={}, db=db, app=SimpleNamespace(cfg=cfg),
                          notifier=SimpleNamespace(owner_id=1, bot=SimpleNamespace(send_message=send)))
    vac = {"id": "1", "title": "Recruiter", "company": "Example", "url": "https://hh.ru/vacancy/1"}
    db.add_hh("1", status="matched")
    monkeypatch.setattr(runner, "_HH_CARD_LOCK", asyncio.Lock())
    try:
        with pytest.raises(RuntimeError):
            asyncio.run(runner._send_screen_results(ctx, [(0.7, False, vac, {"score": 80}, None)], cfg.hh))
        assert not db.hh_get("1")["recommendation_delivered_at"]
        assert [r["vacancy_id"] for r in db.hh_recovery_candidates("restart")] == ["1"]
    finally:
        db.close()


def test_success_notice_contains_vacancy_url():
    assert "https://hh.ru/vacancy/123" in runner._success_notice("Recruiter", "https://hh.ru/vacancy/123")


def test_apply_single_generates_cover_with_best_scoring_profile(monkeypatch):
    from core.config import App, Profile, ResumeBinding

    with sqlite3.connect(":memory:") as conn:
        conn.row_factory = sqlite3.Row
        row = conn.execute(
            "SELECT ? AS status, ? AS title, ? AS match_scores",
            ("matched", "Project manager", '{"lead":{"score":40},"project":{"score":72}}'),
        ).fetchone()

    lead, project = Profile(headline='Recruiter'), Profile()
    app = SimpleNamespace(cfg=Config(), profile=lead, profiles={"lead": lead, "project": project})
    app.cfg.resumes = [ResumeBinding(key=k, title=k, profile=k) for k in ('lead', 'project')]
    app.profile_for = lambda key: App.profile_for(app, key)
    cover_letter = Mock(return_value=LetterDraft("cover"))
    db = SimpleNamespace(get_meta=Mock(return_value=None), hh_get=Mock(return_value=row),
                         hh_save_cover_draft=Mock(return_value=False))
    ctx = SimpleNamespace(hh_resume_ids_resolved=True, resume_ids={}, app=app, db=db, textgen=SimpleNamespace(cover_letter_draft=cover_letter),
                          notifier=SimpleNamespace(send=AsyncMock(), choose=AsyncMock(return_value='project')),
                          log=logging.getLogger("test"))

    @asynccontextmanager
    async def page_context(_ctx):
        yield object()

    monkeypatch.setattr(runner, "_guarded_page", page_context)
    monkeypatch.setattr(runner.parser, "fetch_vacancy_text", AsyncMock(return_value="description"))
    asyncio.run(runner.apply_single(ctx, "123"))

    cover_letter.assert_called_once()
    assert cover_letter.call_args.args == ("description", app.profiles["project"])
    assert 'variant' not in cover_letter.call_args.kwargs
    assert cover_letter.call_args.kwargs['title'] == 'Project manager'
    assert cover_letter.call_args.args[1] is project
    assert cover_letter.call_args.args[1] is not app.profile


def test_apply_single_uses_chosen_profile_and_resume(monkeypatch):
    from core.config import App, Profile, ResumeBinding
    from core.notify import Decision

    row = {'status': 'matched', 'title': 'Role',
           'match_scores': '{"lead":{"score":90},"project":{"score":40}}'}
    app = SimpleNamespace(cfg=Config(), profile=Profile(),
                          profiles={'lead': Profile(), 'project': Profile()})
    app.cfg.resumes = [ResumeBinding(key=k, title=k, profile=k, hh_id=k + '-id', hh_title=k + '-hh')
                       for k in ('lead', 'project')]
    app.profile_for = lambda key: App.profile_for(app, key)
    db = SimpleNamespace(get_meta=Mock(return_value=None), hh_get=Mock(return_value=row),
                         hh_save_cover_draft=Mock(return_value=True), update_hh=Mock())
    nf = SimpleNamespace(send=AsyncMock(), choose=AsyncMock(return_value='project'),
                         confirm=AsyncMock(return_value=Decision('send', 'cover')))
    cover = Mock(return_value=LetterDraft('cover'))
    ctx = SimpleNamespace(hh_resume_ids_resolved=True, resume_ids={}, app=app, db=db, textgen=SimpleNamespace(cover_letter_draft=cover),
                          notifier=nf, log=logging.getLogger('test'))

    @asynccontextmanager
    async def page_context(_ctx):
        async with runner._HH_LOCK:
            yield object()

    async def choose(*args, **kwargs):
        assert not runner._HH_LOCK.locked()
        return 'project'
    async def confirm(*args, **kwargs):
        assert not runner._HH_LOCK.locked()
        return Decision('send', 'cover')
    async def submit(*args, **kwargs):
        assert runner._HH_LOCK.locked()
        return {'status': 'dry_run', 'detail': 'ok'}
    nf.choose.side_effect = choose
    nf.confirm.side_effect = confirm
    apply = AsyncMock(side_effect=submit)
    monkeypatch.setattr(runner, '_HH_LOCK', asyncio.Lock())
    monkeypatch.setattr(runner, '_guarded_page', page_context)
    monkeypatch.setattr(runner.parser, 'fetch_vacancy_text', AsyncMock(return_value='description'))
    monkeypatch.setattr(runner, '_guard_cover', Mock(return_value=[]))
    monkeypatch.setattr(runner, 'apply_to_vacancy', apply)
    asyncio.run(runner.apply_single(ctx, '123', dry_run=True))
    assert cover.call_args.args == ('description', app.profiles['project'])
    assert 'variant' not in cover.call_args.kwargs
    assert nf.choose.await_args.kwargs['default_key'] == 'lead'
    assert (apply.await_args.kwargs['resume_hash'], apply.await_args.kwargs['resume_title']) == ('project-id', 'project-hh')


def test_apply_single_forwards_style_warning_to_confirmation_header(monkeypatch):
    from core.config import App, ResumeBinding
    from core.notify import Decision

    row = {'status': 'matched', 'title': 'Role',
           'match_scores': '{"lead":{"score":90}}'}
    app = SimpleNamespace(cfg=Config(), profile=Profile(), profiles={'lead': Profile()})
    app.cfg.resumes = [ResumeBinding(key='lead', title='lead', profile='lead',
                                     hh_id='lead-id', hh_title='lead-hh')]
    app.profile_for = lambda key: App.profile_for(app, key)
    db = SimpleNamespace(get_meta=Mock(return_value=None), hh_get=Mock(return_value=row),
                         hh_save_cover_draft=Mock(return_value=True), update_hh=Mock())
    nf = SimpleNamespace(send=AsyncMock(), choose=AsyncMock(return_value='lead'),
                         confirm=AsyncMock(return_value=Decision('skip', '')),
                         triage=AsyncMock(return_value=None))
    cover = Mock(return_value=LetterDraft('Я нанимал специалистов. Это значит, что я полезен. банан'))
    ctx = SimpleNamespace(hh_resume_ids_resolved=True, resume_ids={}, app=app, db=db, textgen=SimpleNamespace(cover_letter_draft=cover),
                          notifier=nf, log=logging.getLogger('test'), hh_stop_requested=False)

    @asynccontextmanager
    async def page_context(_ctx):
        yield object()

    apply = AsyncMock()
    monkeypatch.setattr(runner, '_guarded_page', page_context)
    monkeypatch.setattr(runner.parser, 'fetch_vacancy_text', AsyncMock(return_value='В отклике укажите «банан».'))
    monkeypatch.setattr(runner, 'apply_to_vacancy', apply)
    asyncio.run(runner.apply_single(ctx, '123', dry_run=True))
    nf.confirm.assert_awaited_once()
    assert 'стиль: проверь' in nf.confirm.await_args.kwargs['header']
    assert '🔑 Кодовая фраза работодателя: «банан» — вставлена дословно' in nf.confirm.await_args.kwargs['header']
    assert 'Сопроводительное — отправляем отклик?' in nf.confirm.await_args.kwargs['header']
    apply.assert_not_awaited()


def test_guard_cover_exposes_style_warning_in_header():
    ctx = SimpleNamespace(hh_resume_ids_resolved=True, resume_ids={}, app=SimpleNamespace(profile=Profile()), log=logging.getLogger('test'))
    warns = runner._guard_cover(ctx, 'Я нанимал специалистов. Это значит, что я полезен.')
    assert 'стиль: проверь' in runner._cover_header('Отправляем?', warns)
    assert 'стиль: проверь' not in runner._cover_header(
        'Отправляем?', runner._guard_cover(ctx, 'Я нанимал специалистов.')
    )


def test_guard_cover_flags_letter_and_template_closing():
    from core.config import Config
    ctx = SimpleNamespace(app=SimpleNamespace(profile=Profile(), cfg=Config()), log=logging.getLogger('test'))
    warns = runner._guard_cover(ctx, 'Мне близка ваша миссия. Буду рад обсудить детали.', '', '')
    assert any('нейро: притянутая привязка' in line for line in warns)
    assert any('шаблонный финал' in line for line in warns)


def test_cover_warning_priority_truncation_and_contrast():
    ctx = SimpleNamespace(app=SimpleNamespace(profile=Profile()), log=logging.getLogger('test'))
    warns = runner._guard_cover(ctx, 'Не слова, а дела, а не просто подбор.')
    assert any('нейро: противопоставление' in line for line in warns)
    assert not any(line.startswith('стиль:') for line in warns)
    warns = runner._guard_cover(ctx, 'Не слова, а дела. У меня нет опыта.')
    assert any('нейро: противопоставление' in line for line in warns)
    assert 'стиль: проверь шаблоны/оправдательные перефразы' in warns
    assert any(line.startswith('стиль:') for line in runner._guard_cover(ctx, 'Это значит, что я полезен.'))
    header = runner._cover_header('base', ['нейро: ' + str(i) for i in range(11)] + ['email: чужой'])
    assert header.index('email: чужой') < header.index('нейро:')
    assert '… и ещё 2' in header and 'нейро: 9' not in header


def test_deferred_card_handles_sparse_sqlite_rows():
    with sqlite3.connect(':memory:') as conn:
        conn.row_factory = sqlite3.Row
        row = conn.execute('SELECT ? AS title', ('Role',)).fetchone()
    assert runner._deferred_card(row) == '📌 Role'
    assert runner._deferred_card({}) == ''


def test_apply_dialog_builds_triage_from_fresh_row(monkeypatch):
    db = SimpleNamespace(hh_get=Mock(side_effect=[{'title': 'Old'}, {'title': 'Fresh'}]))
    nf = SimpleNamespace(choose=AsyncMock(return_value=runner.CHOOSE_CANCEL),
                         triage=AsyncMock(return_value=None))
    ctx = SimpleNamespace(hh_resume_ids_resolved=True, resume_ids={}, db=db, notifier=nf, hh_stop_requested=False)
    monkeypatch.setattr(runner, 'profile_choices_for_vacancy',
                        Mock(return_value=([('a', 'A'), ('b', 'B')], 'a')))
    outcome = asyncio.run(runner.run_apply_dialog(
        ctx, vac_id='123', url='url', title='Role', decide_card=None,
        triage_card=None, include_decide=False))
    assert outcome.action == 'handled'
    assert nf.triage.await_args.args[0] == '📌 Fresh'
    assert db.hh_get.call_count == 2


def test_recovery_url_uses_only_configured_host_and_numeric_id():
    assert runner._vacancy_url("https://hh.ru/", "123") == "https://hh.ru/vacancy/123"
    for base, vacancy_id in [("https://hh.ru", "123/../../other"),
                             ("https://hh.ru", "１２３"),
                             ("http://hh.ru", "123"),
                             ("https://user@hh.ru", "123"),
                             ("https://hh.ru:444", "123"),
                             ("https://hh.ru/path", "123")]:
        with pytest.raises(ValueError):
            runner._vacancy_url(base, vacancy_id)


def test_screen_analysis_failure_retries_and_delivers_other_cards(tmp_path, monkeypatch, caplog):
    db = DB(tmp_path / "db.sqlite")
    cfg = Config()
    cfg.hh.search.professional_role = [118]
    vacancies = [{"id": "1", "title": "Recruiter", "company": "Example",
                  "url": "https://hh.ru/vacancy/1"},
                 {"id": "2", "title": "Recruiter", "company": "Other",
                  "url": "https://hh.ru/vacancy/2"}]
    calls = []

    def analyze(_text, _profile):
        calls.append(1)
        if len(calls) == 2:
            raise RuntimeError("LLM unavailable")
        return {"score": 80}

    @asynccontextmanager
    async def page_context(cfg=None):
        yield object()

    async def no_sleep(_seconds):
        return None

    monkeypatch.setattr(runner, "hh_page", page_context)
    monkeypatch.setattr(runner, "_HH_LOCK", asyncio.Lock())
    monkeypatch.setattr(runner, "_ANALYSIS_FAILS", {})
    monkeypatch.setattr(runner.asyncio, "sleep", no_sleep)
    monkeypatch.setattr(runner.parser, "collect_vacancies", AsyncMock(return_value=vacancies))
    monkeypatch.setattr(runner.parser, "fetch_vacancy_text", AsyncMock(return_value="description"))
    monkeypatch.setattr(runner.parser, "parse_published_at", AsyncMock(return_value=None))
    send = AsyncMock()
    ctx = SimpleNamespace(hh_resume_ids_resolved=True, resume_ids={}, db=db, app=SimpleNamespace(cfg=cfg, profile=Profile(filter_keywords=['recruit'])),
        notifier=SimpleNamespace(owner_id=1, bot=SimpleNamespace(send_message=send), send=AsyncMock()),
        textgen=SimpleNamespace(analyze_vacancy=analyze), run_id="current-run",
        hh_running=False, hh_deferred_active=False, hh_pending={}, hh_pending_key="", hh_stop_requested=False, log=logging.getLogger("test"))
    try:
        asyncio.run(runner.run_hh_cycle(ctx, screen_only=True))
        assert db.hh_get("1")["status"] == "matched"
        assert db.hh_get('2')['status'] == 'found'
        assert db.hh_get('2')['last_attempt_run'] is None
        assert '2' in {r['vacancy_id'] for r in db.hh_recovery_candidates('current-run')}
        assert db.failure_event_counts('0000', '9999') == {'analysis_unparsed': 1}
        assert 'analysis failed vacancy=2' in caplog.text
        send.assert_awaited_once()
        monkeypatch.setattr(runner, '_analyze_profiles', AsyncMock(side_effect=runner.HHAnalysisUnparsed()))
        asyncio.run(runner.run_hh_cycle(ctx, screen_only=True))
        asyncio.run(runner.run_hh_cycle(ctx, screen_only=True))
        assert db.hh_get('2')['status'] == 'failed'
        assert db.hh_get('2')['skip_reason'] == 'анализ LLM не распознан (3 попытки)'
    finally:
        db.close()


def test_screen_regional_copy_skipped_before_analysis(tmp_path, monkeypatch):
    db = DB(tmp_path / "db.sqlite")
    cfg = Config()
    cfg.hh.search.professional_role = [118]
    vacancies = [
        {"id": "1", "title": "Recruiter", "company": "ООО\xa0Example", "url": "https://hh.ru/vacancy/1"},
        {"id": "2", "title": "RECRUITER", "company": "example", "url": "https://hh.ru/vacancy/2"},
    ]
    analyze = Mock(return_value={"score": 80})

    @asynccontextmanager
    async def page_context(cfg=None):
        yield object()

    monkeypatch.setattr(runner, "hh_page", page_context)
    monkeypatch.setattr(runner, "_HH_LOCK", asyncio.Lock())
    monkeypatch.setattr(runner, "_HH_CARD_LOCK", asyncio.Lock())
    monkeypatch.setattr(runner.asyncio, "sleep", AsyncMock())
    monkeypatch.setattr(runner.parser, "collect_vacancies", AsyncMock(return_value=vacancies))
    monkeypatch.setattr(runner.parser, "fetch_vacancy_text", AsyncMock(return_value="recruiter"))
    monkeypatch.setattr(runner.parser, "parse_published_at", AsyncMock(return_value=None))
    send = AsyncMock()
    ctx = SimpleNamespace(hh_resume_ids_resolved=True, resume_ids={}, db=db, app=SimpleNamespace(cfg=cfg, profile=Profile(filter_keywords=['recruit'])),
        notifier=SimpleNamespace(owner_id=1, bot=SimpleNamespace(send_message=send), send=AsyncMock()),
        textgen=SimpleNamespace(analyze_vacancy=analyze), run_id="current-run",
        hh_running=False, hh_deferred_active=False, hh_pending={}, hh_pending_key="", hh_stop_requested=False, log=logging.getLogger("test"))
    try:
        asyncio.run(runner.run_hh_cycle(ctx, screen_only=True))
        assert analyze.call_count == 1
        assert send.await_count == 1
        assert db.hh_get("2")["status"] == "skipped"
        assert db.hh_get("2")["skip_reason"] == "дубль вакансии (другой регион)"
        assert not db.hh_delivered("2")
    finally:
        db.close()


@pytest.mark.parametrize('cancel_after_back', [False, True])
def test_cycle_back_regenerates_cover_or_cancels(tmp_path, monkeypatch, cancel_after_back):
    from core.notify import CHOOSE_CANCEL, Decision

    db = DB(tmp_path / 'db.sqlite')
    cfg = Config()
    cfg.hh.search.professional_role = [118]
    db.add_hh('1', 'Recruiter', 'Example', 'https://hh.ru/vacancy/1', status='matched')
    db.update_hh('1', recommendation_data='{"score": 90}', match_scores='{}')
    nf = SimpleNamespace(send=AsyncMock(),
                         triage=AsyncMock(side_effect=['send', 'defer']),
                         confirm=AsyncMock(side_effect=[Decision('back', 'first'),
                                                        Decision('send', 'second')]),
                         choose=AsyncMock(side_effect=['a', CHOOSE_CANCEL if cancel_after_back else 'b']))
    cover = Mock(side_effect=[LetterDraft('first'), LetterDraft('second')])
    app = SimpleNamespace(cfg=cfg, profile={}, profile_for=lambda key: key)
    ctx = SimpleNamespace(hh_resume_ids_resolved=True, resume_ids={}, db=db, app=app, notifier=nf,
                          textgen=SimpleNamespace(cover_letter_draft=cover), run_id='new-run',
                          hh_running=False, hh_deferred_active=False, hh_pending={}, hh_pending_key="", hh_stop_requested=False, log=logging.getLogger('test'))

    @asynccontextmanager
    async def page_context(_ctx):
        yield object()

    apply = AsyncMock(return_value={'status': 'dry_run', 'detail': 'ok'})
    monkeypatch.setattr(runner, '_guarded_page', page_context)
    monkeypatch.setattr(runner.parser, 'collect_vacancies', AsyncMock(return_value=[]))
    monkeypatch.setattr(runner.parser, 'fetch_vacancy_text', AsyncMock(return_value='description'))
    monkeypatch.setattr(runner, 'profile_choices_for_vacancy',
                        Mock(return_value=([('a', 'A'), ('b', 'B')], 'a')))
    monkeypatch.setattr(runner, 'resume_binding_for_key', Mock(return_value=('hash', 'title')))
    monkeypatch.setattr(runner, '_guard_cover', Mock(return_value=[]))
    monkeypatch.setattr(runner, '_human_delay', AsyncMock())
    monkeypatch.setattr(runner, 'apply_to_vacancy', apply)
    try:
        asyncio.run(runner.run_hh_cycle(ctx))
        assert nf.choose.await_count == 2
        assert cover.call_args_list[0].args == ('description', 'a')
        if cancel_after_back:
            assert cover.call_count == 1
            apply.assert_not_awaited()
            assert db.hh_get('1')['status'] == 'deferred'
            assert db.hh_get('1')['skip_reason'] == 'отложено владельцем'
        else:
            assert cover.call_args_list[1].args == ('description', 'b')
            assert apply.await_args.args[2] == 'second'
    finally:
        db.close()


def test_cycle_single_resume_back_reuses_cover(tmp_path, monkeypatch):
    from core.notify import Decision

    db = DB(tmp_path / 'db.sqlite')
    db.add_hh('1', 'Recruiter', 'Example', 'https://hh.ru/vacancy/1', status='matched')
    db.update_hh('1', recommendation_data='{"score": 90}', match_scores='{}')
    mark = Mock(wraps=db.mark_hh_canonical_delivered)
    save = Mock(wraps=db.hh_save_cover_draft)
    monkeypatch.setattr(db, 'mark_hh_canonical_delivered', mark)
    monkeypatch.setattr(db, 'hh_save_cover_draft', save)
    nf = SimpleNamespace(
        send=AsyncMock(), choose=AsyncMock(),
        triage=AsyncMock(side_effect=['send', 'send']),
        confirm=AsyncMock(side_effect=[Decision('back', 'cover'), Decision('send', 'cover')]))
    cover = Mock(return_value=LetterDraft('cover'))
    app = SimpleNamespace(cfg=Config(), profile={}, profile_for=lambda key: key)
    app.cfg.hh.search.professional_role = [118]
    ctx = SimpleNamespace(hh_resume_ids_resolved=True, resume_ids={}, db=db, app=app, notifier=nf,
                          textgen=SimpleNamespace(cover_letter_draft=cover), run_id='new-run',
                          hh_running=False, hh_deferred_active=False, hh_pending={}, hh_pending_key="", hh_stop_requested=False, log=logging.getLogger('test'))

    @asynccontextmanager
    async def page_context(_ctx):
        yield object()

    apply = AsyncMock(return_value={'status': 'dry_run', 'detail': 'ok'})
    binding = Mock(return_value=('hash-a', 'title-a'))
    monkeypatch.setattr(runner, 'letter_variant', Mock(return_value='tone'))
    monkeypatch.setattr(runner, '_guarded_page', page_context)
    monkeypatch.setattr(runner.parser, 'collect_vacancies', AsyncMock(return_value=[]))
    monkeypatch.setattr(runner.parser, 'fetch_vacancy_text', AsyncMock(return_value='description'))
    monkeypatch.setattr(runner, 'profile_choices_for_vacancy', Mock(return_value=([('a', 'A')], 'a')))
    monkeypatch.setattr(runner, 'resume_binding_for_key', binding)
    monkeypatch.setattr(runner, '_guard_cover', Mock(return_value=[]))
    monkeypatch.setattr(runner, '_human_delay', AsyncMock())
    monkeypatch.setattr(runner, 'apply_to_vacancy', apply)
    try:
        asyncio.run(runner.run_hh_cycle(ctx))
        nf.choose.assert_not_awaited()
        assert sum(call.kwargs.get('header') == 'Откликнуться на эту вакансию?'
                   for call in nf.triage.await_args_list) == 2
        assert cover.call_args.args == ('description', 'a')
        assert 'variant' not in cover.call_args.kwargs
        assert sum(call.args == ('✍️ Пишу сопроводительное…',)
                   for call in nf.send.await_args_list) == 1
        assert save.call_count == 2
        assert all(call.args == ('1', 'cover') for call in save.call_args_list)
        assert all(call.kwargs == {'variant': 'tone', 'profile_key': 'a'} for call in save.call_args_list)
        mark.assert_called_once_with(runner.hh_canonical_key('Example', 'Recruiter'))
        binding.assert_called_once_with(ctx, 'a')
        apply.assert_awaited_once()
        assert apply.await_args.args[2] == 'cover'
        assert apply.await_args.kwargs['resume_hash'] == 'hash-a'
    finally:
        db.close()


pytestmark = pytest.mark.usefixtures('no_style_gate')  # rule 4b: the gate is tested in test_style_gate.py
