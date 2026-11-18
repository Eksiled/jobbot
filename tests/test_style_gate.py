
"""Rule 4b (#150 К7г, #195): no saved manner → manual replies warn, live autopilot does not send."""
import asyncio
import logging
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from telethon.tl.types import User
from test_scoring_v2_shadow import FACTS, VAC, VAC2, _fresh_v2_runtime, _hh_ctx, _hh_textgen  # noqa: F401
from test_tg_outreach import context

import part_hh.runner as runner
import part_tg_outreach as outreach
from core import person_voice, style_gate
from core.config import Config, Profile
from core.notify import Decision
from core.text_gen import LetterDraft


class KvDb:
    """kv-часть БД: манера человека (`core.person_voice`) лежит в БД, а не в профиле (#193)."""

    def __init__(self, voice=None):
        self.meta = {}
        if voice is not None:
            person_voice.save(self, voice)

    def get_meta(self, key):
        return self.meta.get(key)

    def set_meta(self, key, value):
        self.meta[key] = value


def gate_ctx(*profiles, triage='go', voice=None):
    app = SimpleNamespace(cfg=Config(), profile=profiles[0],
                          profiles={f'p{i}': p for i, p in enumerate(profiles)})
    return SimpleNamespace(app=app, log=logging.getLogger('test'), db=KvDb(voice),
                           notifier=SimpleNamespace(triage=AsyncMock(return_value=triage), send=AsyncMock()))


@pytest.fixture(autouse=True)
def _no_opener():
    style_gate.set_manner_opener(None)
    yield
    style_gate.set_manner_opener(None)


def test_style_missing_follows_saved_manner():
    assert style_gate.style_missing(gate_ctx(Profile()))
    assert style_gate.style_missing(gate_ctx(Profile(), voice=BROKEN_VOICE))
    assert not style_gate.style_missing(gate_ctx(Profile(), voice=MANNER_VOICE))
    # an old profile.style.tone is ignored: it neither counts as approved nor is read
    old = Profile(style={'tone': {'formality': 'casual'}, 'approved_at': '2026-11-15T00:00:00Z'})
    assert style_gate.style_missing(gate_ctx(old))


def test_ask_go_manner_later():
    opener = AsyncMock(return_value=True)
    style_gate.set_manner_opener(opener)
    ctx = gate_ctx(Profile(), triage='go')
    assert asyncio.run(style_gate.ask(ctx)) == style_gate.GO
    assert [key for key, _ in ctx.notifier.triage.await_args.args[1]] == ['manner', 'go', 'later']
    assert ctx.notifier.triage.await_args.args[0] == style_gate.WARNING_TEXT
    opener.assert_not_awaited()
    ctx.notifier.triage = AsyncMock(return_value='later')
    assert asyncio.run(style_gate.ask(ctx)) == style_gate.LATER
    opener.assert_not_awaited()
    ctx.notifier.send.assert_not_awaited()
    ctx.notifier.triage = AsyncMock(return_value='manner')
    assert asyncio.run(style_gate.ask(ctx)) == style_gate.MANNER
    opener.assert_awaited_once_with(ctx)
    ctx.notifier.send.assert_awaited_once_with(style_gate.MANNER_RETRY_TEXT)


def test_ask_without_opener_sends_manner_button_once():
    ctx = gate_ctx(Profile(), triage='manner')
    assert asyncio.run(style_gate.ask(ctx)) == style_gate.MANNER
    markup = ctx.notifier.send.await_args_list[0].kwargs['reply_markup']
    assert markup.inline_keyboard[0][0].callback_data == 'omanner:menu'
    ctx.notifier.send.assert_awaited_once()      # без опенера «пройди шаг» не повторяется


def test_no_tone_api_left():
    assert not hasattr(style_gate, 'STYLE_LABEL') and not hasattr(style_gate, 'effective_tone')
    assert not hasattr(style_gate, 'person_style_missing') and not hasattr(style_gate, 'set_menu_opener')


def test_ask_manner_cannot_start_stops_quietly():
    style_gate.set_manner_opener(AsyncMock(return_value=False))
    ctx = gate_ctx(Profile(), triage='manner')
    assert asyncio.run(style_gate.ask(ctx)) == style_gate.LATER
    ctx.notifier.send.assert_not_awaited()


def test_ask_manner_failure_warns_and_stops(caplog):
    style_gate.set_manner_opener(AsyncMock(side_effect=RuntimeError('boom')))
    ctx = gate_ctx(Profile(), triage='manner')
    with caplog.at_level(logging.WARNING):
        assert asyncio.run(style_gate.ask(ctx)) == style_gate.FAILED
    assert any('manner step' in r.message for r in caplog.records)
    ctx.notifier.send.assert_awaited_once()


def test_manner_flow_registers_the_gate_opener():
    import part_onboard.manner_flow as manner_flow
    dp = SimpleNamespace(message=SimpleNamespace(register=Mock()), callback_query=SimpleNamespace(register=Mock()))
    manner_flow.register(SimpleNamespace(notifier=SimpleNamespace(owner_id=1, dp=dp)))
    assert style_gate._manner_opener is manner_flow.start


def tg_ctx(monkeypatch, choice):
    ctx = context()
    ctx.notifier.triage = AsyncMock(return_value=choice)
    monkeypatch.setattr(outreach, '_prepare', AsyncMock(return_value=('entity', '@recruiter')))
    deliver = AsyncMock()
    monkeypatch.setattr(outreach, '_deliver', deliver)
    return ctx, deliver


def test_manual_tg_no_manner_go_sends_neutral(monkeypatch):
    ctx, deliver = tg_ctx(monkeypatch, 'go')
    asyncio.run(outreach.outreach_task(ctx, 1))
    ctx.notifier.triage.assert_awaited_once()
    ctx.notifier.confirm.assert_awaited_once()
    assert deliver.await_args.kwargs['letter_variant'] == 'builder'


@pytest.mark.parametrize('choice', ['manner', 'later'])
def test_manual_tg_no_manner_stops(monkeypatch, choice):
    style_gate.set_manner_opener(AsyncMock(return_value=True))
    ctx, deliver = tg_ctx(monkeypatch, choice)
    asyncio.run(outreach.outreach_task(ctx, 1))
    ctx.textgen.outreach_draft.assert_not_called()
    ctx.notifier.confirm.assert_not_awaited()
    deliver.assert_not_awaited()
    assert ctx.db.row['outreach_status'] == 'pending' or ctx.db.row['outreach_status'] is None


@pytest.mark.parametrize('choice, drafted', [('go', True), ('later', False), ('manner', False)])
def test_mail_task_warns_without_manner(monkeypatch, choice, drafted):
    style_gate.set_manner_opener(AsyncMock(return_value=True))
    ctx, _ = tg_ctx(monkeypatch, choice)
    ctx.db.row['apply_method'] = 'email'
    asyncio.run(outreach.mail_task(ctx, 1))
    ctx.notifier.triage.assert_awaited_once()
    assert bool(ctx.textgen.outreach_draft.called) is drafted


def autopilot_ctx(monkeypatch):
    ctx = context()
    ctx.app.cfg.general.autopilot.tg_outreach = True
    ctx.app.cfg.tg_outreach.autopilot_style_notice_hours = 24
    ctx.db.tg_outreach_autopilot_candidates = lambda *a, **kw: [ctx.db.row.copy()]
    monkeypatch.setattr(outreach, '_resolve', AsyncMock(return_value=User(id=123)))
    deliver = AsyncMock()
    monkeypatch.setattr(outreach, '_deliver', deliver)
    return ctx, deliver


def test_live_autopilot_no_manner_does_not_send(monkeypatch, caplog):
    ctx, deliver = autopilot_ctx(monkeypatch)
    status = ctx.db.row['outreach_status']
    with caplog.at_level(logging.WARNING):
        asyncio.run(outreach.autopilot_tick(ctx))
    deliver.assert_not_awaited()
    ctx.textgen.outreach.assert_not_called()
    assert ctx.db.row['outreach_status'] == status
    assert any('манера письма не настроена' in r.getMessage() for r in caplog.records)


def test_autopilot_style_notice_once_per_interval(monkeypatch):
    ctx, deliver = autopilot_ctx(monkeypatch)
    asyncio.run(outreach.autopilot_tick(ctx))
    ctx.notifier.send.assert_awaited_once()
    assert ctx.notifier.send.await_args.args[0] == style_gate.AUTOPILOT_NOTICE_TEXT
    assert ctx.notifier.send.await_args.kwargs['reply_markup'].inline_keyboard[0][0].callback_data == 'omanner:menu'
    asyncio.run(outreach.autopilot_tick(ctx))
    ctx.notifier.send.assert_awaited_once()
    old = (datetime.now(UTC) - timedelta(hours=25)).isoformat()
    ctx.db.set_meta(outreach.STYLE_NOTICE_KEY, old)
    ctx.db.set_meta(outreach.STYLE_NOTICE_TRY_KEY, old)
    asyncio.run(outreach.autopilot_tick(ctx))
    assert ctx.notifier.send.await_count == 2
    deliver.assert_not_awaited()


def test_autopilot_style_notice_silent_without_candidates(monkeypatch):
    ctx, deliver = autopilot_ctx(monkeypatch)
    ctx.db.tg_outreach_autopilot_candidates = lambda *a, **kw: []
    asyncio.run(outreach.autopilot_tick(ctx))
    ctx.notifier.send.assert_not_awaited()
    assert ctx.db.get_meta(outreach.STYLE_NOTICE_KEY) is None
    assert ctx.db.get_meta(outreach.STYLE_NOTICE_TRY_KEY) is None
    deliver.assert_not_awaited()


def test_autopilot_style_notice_failure_backs_off(monkeypatch, caplog):
    ctx, _ = autopilot_ctx(monkeypatch)
    ctx.notifier.send = AsyncMock(side_effect=RuntimeError('network'))
    with caplog.at_level(logging.WARNING):
        asyncio.run(outreach.autopilot_tick(ctx))
        asyncio.run(outreach.autopilot_tick(ctx))
    assert ctx.notifier.send.await_count == 1          # no resend on the next tick
    assert ctx.db.get_meta(outreach.STYLE_NOTICE_KEY) is None   # a failure is not «sent»
    assert any('could not send the style notice' in r.getMessage() for r in caplog.records)
    ctx.db.set_meta(outreach.STYLE_NOTICE_TRY_KEY, (datetime.now(UTC) - timedelta(hours=2)).isoformat())
    asyncio.run(outreach.autopilot_tick(ctx))
    assert ctx.notifier.send.await_count == 2


def test_autopilot_style_warn_logged_once_per_process(monkeypatch, caplog):
    ctx, _ = autopilot_ctx(monkeypatch)
    outreach._style_missing_logged = False
    with caplog.at_level(logging.WARNING):
        for _ in range(3):
            asyncio.run(outreach.autopilot_tick(ctx))
    assert sum('манера письма не настроена' in r.getMessage() for r in caplog.records) == 1


def test_autopilot_style_notice_bad_stamp_warns_and_resends(monkeypatch, caplog):
    ctx, _ = autopilot_ctx(monkeypatch)
    ctx.db.set_meta(outreach.STYLE_NOTICE_KEY, 'garbage')
    ctx.db.set_meta(outreach.STYLE_NOTICE_TRY_KEY, 'garbage')
    with caplog.at_level(logging.WARNING):
        asyncio.run(outreach.autopilot_tick(ctx))
    ctx.notifier.send.assert_awaited_once()
    assert any(outreach.STYLE_NOTICE_KEY in r.getMessage() for r in caplog.records)


def test_live_autopilot_with_manner_sends(monkeypatch):
    ctx, deliver = autopilot_ctx(monkeypatch)
    person_voice.save(ctx.db, MANNER_VOICE)
    asyncio.run(outreach.autopilot_tick(ctx))
    deliver.assert_awaited_once()
    assert deliver.await_args.kwargs['letter_variant'] == 'builder'


def test_shadow_autopilot_is_not_gated(monkeypatch):
    ctx = context()
    ctx.app.cfg.general.autopilot.tg_outreach_mode = 'shadow'
    shadow = AsyncMock()
    monkeypatch.setattr(outreach, '_shadow_tick', shadow)
    monkeypatch.setattr(outreach, '_can_send', lambda _ctx: True)
    asyncio.run(outreach.autopilot_tick(ctx))
    shadow.assert_awaited_once()


def hh_ctx(profile, choice, voice=None):
    nf = SimpleNamespace(send=AsyncMock(), confirm=AsyncMock(return_value=Decision('send', 'Draft')),
                         triage=AsyncMock(return_value=choice))
    kv = KvDb(voice)
    db = SimpleNamespace(hh_get=Mock(return_value={}), hh_save_cover_draft=Mock(return_value=True), get_meta=kv.get_meta)
    return SimpleNamespace(notifier=nf, db=db, log=logging.getLogger('test'),
                           app=SimpleNamespace(cfg=Config(), profile_for=lambda key: profile),
                           textgen=SimpleNamespace(cover_letter_draft=Mock(return_value=LetterDraft('Draft'))))


def run_hh(ctx, monkeypatch):
    monkeypatch.setattr(runner, '_guard_cover', Mock(return_value=[]))
    monkeypatch.setattr(runner, 'profile_choices_for_vacancy', Mock(return_value=([('a', 'A')], 'a')))
    return asyncio.run(runner.run_apply_dialog(ctx, vac_id='1', url='url', title='Role', decide_card='',
                                               triage_card=None, include_decide=False, text='vacancy'))


@pytest.mark.parametrize('choice, expected', [('go', 'submit'), ('manner', 'style'), ('later', 'style')])
def test_manual_hh_no_manner(monkeypatch, choice, expected):
    style_gate.set_manner_opener(AsyncMock(return_value=True))
    ctx = hh_ctx(Profile(), choice)
    outcome = run_hh(ctx, monkeypatch)
    ctx.notifier.triage.assert_awaited_once()
    assert outcome.action == expected
    if expected == 'style':
        ctx.textgen.cover_letter_draft.assert_not_called()
        ctx.db.hh_save_cover_draft.assert_not_called()
    else:
        ctx.db.hh_save_cover_draft.assert_called_once_with('1', 'Draft', variant='builder', profile_key='a')


def test_apply_single_style_exit_changes_nothing(tmp_path, monkeypatch):
    from contextlib import asynccontextmanager

    from core.db import DB
    db = DB(tmp_path / 'db.sqlite')
    db.add_hh('1', 'Recruiter', 'Example', 'https://hh.ru/vacancy/1', status='matched')
    db.update_hh('1', recommendation_data='{"score": 90}', match_scores='{"a": {"score": 90}}')
    profile = Profile()
    profile.headline = 'Recruiter'
    nf = SimpleNamespace(send=AsyncMock(), confirm=AsyncMock(), choose=AsyncMock(return_value='a'),
                         triage=AsyncMock(return_value='later'))
    ctx = SimpleNamespace(hh_resume_ids_resolved=True, resume_ids={}, db=db, notifier=nf, hh_stop_requested=False,
                          app=SimpleNamespace(cfg=Config(), profile=profile, profile_for=lambda key: profile),
                          textgen=SimpleNamespace(cover_letter_draft=Mock(return_value=LetterDraft('cover'))), log=logging.getLogger('test'))

    @asynccontextmanager
    async def page_context(_ctx):
        yield object()

    monkeypatch.setattr(runner, '_guarded_page', page_context)
    monkeypatch.setattr(runner.parser, 'fetch_vacancy_text', AsyncMock(return_value='description'))
    monkeypatch.setattr(runner, 'profile_choices_for_vacancy', Mock(return_value=([('a', 'A'), ('b', 'B')], 'a')))
    submit = AsyncMock()
    monkeypatch.setattr(runner, '_submit_locked', submit)
    try:
        asyncio.run(runner.apply_single(ctx, '1'))
        nf.triage.assert_awaited_once()
        assert nf.triage.await_args.args[0] == style_gate.WARNING_TEXT   # only the style warning, no cancel triage
        ctx.textgen.cover_letter_draft.assert_not_called()
        submit.assert_not_awaited()
        assert db.hh_get('1')['status'] == 'matched'
    finally:
        db.close()


@pytest.mark.parametrize('choice', ['manner', 'later'])
def test_hh_cycle_style_exit_returns_cards_to_the_flow(tmp_path, monkeypatch, choice):
    style_gate.set_manner_opener(AsyncMock(return_value=True))
    textgen = _hh_textgen(2, extract_match_facts=Mock(return_value=FACTS))
    ctx, db = _hh_ctx(tmp_path, monkeypatch, textgen, vacancies=(VAC, VAC2))
    ctx.notifier.triage = AsyncMock(side_effect=lambda card, *a, **k: 'send' if card != style_gate.WARNING_TEXT else choice)
    ctx.notifier.choose = AsyncMock(return_value='high')
    ctx.app.profile_for = lambda key: ctx.app.profiles[key]
    ctx.log = logging.getLogger('test')
    seen = []
    real = runner.run_apply_dialog

    async def dialog(_ctx, **kwargs):
        seen.append(kwargs['vac_id'])
        return await real(_ctx, **kwargs)

    monkeypatch.setattr(runner, '_dialog_guarded', dialog)
    submit = AsyncMock()
    monkeypatch.setattr(runner, '_submit_locked', submit)
    try:
        asyncio.run(runner.run_hh_cycle(ctx, dry_run=True))
        assert seen == ['1', '2']                       # no card shown twice in the cycle
        submit.assert_not_awaited()
        for vac in (VAC, VAC2):
            key = runner.hh_canonical_key(vac['company'], vac['title'], ())
            assert not db.hh_canonical_seen(key, 30)    # the card comes back next cycle
    finally:
        db.close()


# ---- #190 Ч1 / #193: манера в гейте — одна на человека ----
MANNER_VOICE = {'manner': {'capitals': 'lower', 'emoji': 'none', 'paren_smiley': True, 'length': 'short',
                           'address': 'vy', 'informality': 'light', 'gender': None, 'stats': {}}}
BROKEN_VOICE = {'manner': {'capitals': 'x'}}


def test_manual_tg_manner_only_has_no_warning(monkeypatch):
    ctx, deliver = tg_ctx(monkeypatch, 'go')
    person_voice.save(ctx.db, MANNER_VOICE)
    asyncio.run(outreach.outreach_task(ctx, 1))
    ctx.notifier.triage.assert_not_awaited()
    ctx.notifier.confirm.assert_awaited_once()
    assert deliver.await_args.kwargs['letter_variant'] == 'builder'


def test_manual_hh_manner_only_has_no_warning(monkeypatch):
    ctx = hh_ctx(Profile(), 'go', voice=MANNER_VOICE)
    assert run_hh(ctx, monkeypatch).action == 'submit'
    ctx.notifier.triage.assert_not_awaited()
    ctx.db.hh_save_cover_draft.assert_called_once_with('1', 'Draft', variant='builder', profile_key='a')


def test_mail_task_manner_only_has_no_warning(monkeypatch):
    ctx, _ = tg_ctx(monkeypatch, 'go')
    ctx.db.row['apply_method'] = 'email'
    person_voice.save(ctx.db, MANNER_VOICE)
    asyncio.run(outreach.mail_task(ctx, 1))
    ctx.notifier.triage.assert_not_awaited()
    ctx.textgen.outreach_draft.assert_called_once()


def test_broken_manner_still_asks_the_gate(monkeypatch):
    ctx = hh_ctx(Profile(), 'later', voice=BROKEN_VOICE)
    assert run_hh(ctx, monkeypatch).action == 'style'
    ctx.notifier.triage.assert_awaited_once()
