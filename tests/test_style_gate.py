"""Rule 4b (#150 К7г): unapproved style → manual replies warn, live autopilot does not send."""
import asyncio
import logging
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from telethon.tl.types import User
from test_tg_outreach import context

import part_hh.runner as runner
import part_tg_outreach as outreach
from core import style_gate
from core.config import Config, Profile
from core.notify import Decision
from core.voice import Tone, style_record

REAL_STYLE_GATE = True  # tests/conftest.py: keep the real gate in this module

TONE = Tone('neutral', 'short', 'none', 'vy', 'neutral', (), (), ())
APPROVED = style_record(TONE, '2026-11-15T00:00:00Z')


def approve(profile):
    profile.style = APPROVED
    return profile


def test_style_missing_follows_approved_tone(caplog):
    cfg = Config()
    assert style_gate.style_missing(Profile(), cfg)
    assert style_gate.style_missing(Profile(style={'tone': 'broken', 'approved_at': 'x'}), cfg)
    assert not style_gate.style_missing(Profile(style=APPROVED), cfg)


def test_broken_tone_record_is_not_silent(caplog):
    with caplog.at_level(logging.WARNING):
        assert style_gate.style_missing(Profile(style={'tone': {'formality': 'x'}, 'approved_at': 'x'}), Config())
    assert any(r.levelno == logging.WARNING for r in caplog.records)


def test_ask_go_and_style(monkeypatch):
    menu = AsyncMock()
    import part_onboard.style_flow as style_flow
    monkeypatch.setattr(style_flow, 'menu', menu)
    ctx = SimpleNamespace(notifier=SimpleNamespace(triage=AsyncMock(return_value='go'), send=AsyncMock()),
                          log=logging.getLogger('test'))
    assert asyncio.run(style_gate.ask(ctx)) == style_gate.GO
    options = ctx.notifier.triage.await_args.args[1]
    assert [key for key, _ in options] == ['style', 'go']
    menu.assert_not_awaited()
    ctx.notifier.triage = AsyncMock(return_value='style')
    assert asyncio.run(style_gate.ask(ctx)) == style_gate.STYLE
    menu.assert_awaited_once()
    ctx.notifier.send.assert_awaited_once_with(style_gate.STYLE_RETRY_TEXT)


def test_ask_menu_failure_warns_and_still_stops(monkeypatch, caplog):
    import part_onboard.style_flow as style_flow
    monkeypatch.setattr(style_flow, 'menu', AsyncMock(side_effect=RuntimeError('boom')))
    ctx = SimpleNamespace(notifier=SimpleNamespace(triage=AsyncMock(return_value='style'), send=AsyncMock()),
                          log=logging.getLogger('test'))
    with caplog.at_level(logging.WARNING):
        assert asyncio.run(style_gate.ask(ctx)) == style_gate.STYLE
    assert any('style menu' in r.message for r in caplog.records)
    ctx.notifier.send.assert_awaited_once()


def tg_ctx(monkeypatch, choice):
    ctx = context()
    ctx.notifier.triage = AsyncMock(return_value=choice)
    monkeypatch.setattr(outreach, '_prepare', AsyncMock(return_value=('entity', '@recruiter')))
    deliver = AsyncMock()
    monkeypatch.setattr(outreach, '_deliver', deliver)
    return ctx, deliver


def test_manual_tg_unapproved_go_sends_neutral(monkeypatch):
    ctx, deliver = tg_ctx(monkeypatch, 'go')
    asyncio.run(outreach.outreach_task(ctx, 1))
    ctx.notifier.triage.assert_awaited_once()
    ctx.notifier.confirm.assert_awaited_once()
    assert deliver.await_args.kwargs['letter_variant'] == 'neutral'


def test_manual_tg_unapproved_style_stops(monkeypatch):
    import part_onboard.style_flow as style_flow
    monkeypatch.setattr(style_flow, 'menu', AsyncMock())
    ctx, deliver = tg_ctx(monkeypatch, 'style')
    asyncio.run(outreach.outreach_task(ctx, 1))
    ctx.textgen.outreach_draft.assert_not_called()
    ctx.notifier.confirm.assert_not_awaited()
    deliver.assert_not_awaited()
    assert ctx.db.row['outreach_status'] == 'pending' or ctx.db.row['outreach_status'] is None


def test_manual_tg_approved_has_no_warning(monkeypatch):
    ctx, deliver = tg_ctx(monkeypatch, 'go')
    approve(ctx.app.profile)
    asyncio.run(outreach.outreach_task(ctx, 1))
    ctx.notifier.triage.assert_not_awaited()
    assert deliver.await_args.kwargs['letter_variant'] == 'tone'


def autopilot_ctx(monkeypatch):
    ctx = context()
    ctx.app.cfg.general.autopilot.tg_outreach = True
    ctx.db.tg_outreach_autopilot_candidates = lambda *a, **kw: [ctx.db.row.copy()]
    monkeypatch.setattr(outreach, '_resolve', AsyncMock(return_value=User(id=123)))
    deliver = AsyncMock()
    monkeypatch.setattr(outreach, '_deliver', deliver)
    return ctx, deliver


def test_live_autopilot_unapproved_does_not_send(monkeypatch, caplog):
    ctx, deliver = autopilot_ctx(monkeypatch)
    status = ctx.db.row['outreach_status']
    with caplog.at_level(logging.WARNING):
        asyncio.run(outreach.autopilot_tick(ctx))
    deliver.assert_not_awaited()
    ctx.textgen.outreach.assert_not_called()
    assert ctx.db.row['outreach_status'] == status
    assert any('стиль писем не одобрен' in r.getMessage() for r in caplog.records)


def test_live_autopilot_approved_sends(monkeypatch):
    ctx, deliver = autopilot_ctx(monkeypatch)
    approve(ctx.app.profile)
    asyncio.run(outreach.autopilot_tick(ctx))
    deliver.assert_awaited_once()
    assert deliver.await_args.kwargs['letter_variant'] == 'tone'


def test_shadow_autopilot_is_not_gated(monkeypatch):
    ctx = context()
    ctx.app.cfg.general.autopilot.tg_outreach_mode = 'shadow'
    shadow = AsyncMock()
    monkeypatch.setattr(outreach, '_shadow_tick', shadow)
    monkeypatch.setattr(outreach, '_can_send', lambda _ctx: True)
    asyncio.run(outreach.autopilot_tick(ctx))
    shadow.assert_awaited_once()


def hh_ctx(profile, choice):
    nf = SimpleNamespace(send=AsyncMock(), confirm=AsyncMock(return_value=Decision('send', 'Draft')),
                         triage=AsyncMock(return_value=choice))
    db = SimpleNamespace(hh_get=Mock(return_value={}), hh_save_cover_draft=Mock(return_value=True))
    return SimpleNamespace(notifier=nf, db=db, log=logging.getLogger('test'),
                           app=SimpleNamespace(cfg=Config(), profile_for=lambda key: profile),
                           textgen=SimpleNamespace(cover_letter=Mock(return_value='Draft')))


def run_hh(ctx, monkeypatch):
    monkeypatch.setattr(runner, '_guard_cover', Mock(return_value=[]))
    monkeypatch.setattr(runner, 'profile_choices_for_vacancy', Mock(return_value=([('a', 'A')], 'a')))
    return asyncio.run(runner.run_apply_dialog(ctx, vac_id='1', url='url', title='Role', decide_card='',
                                               triage_card=None, include_decide=False, text='vacancy'))


@pytest.mark.parametrize('choice, expected', [('go', 'submit'), ('style', 'handled')])
def test_manual_hh_unapproved(monkeypatch, choice, expected):
    import part_onboard.style_flow as style_flow
    monkeypatch.setattr(style_flow, 'menu', AsyncMock())
    ctx = hh_ctx(Profile(), choice)
    outcome = run_hh(ctx, monkeypatch)
    ctx.notifier.triage.assert_awaited_once()
    assert outcome.action == expected
    if expected == 'handled':
        ctx.textgen.cover_letter.assert_not_called()
        ctx.db.hh_save_cover_draft.assert_not_called()
    else:
        ctx.db.hh_save_cover_draft.assert_called_once_with('1', 'Draft', variant='neutral')


def test_manual_hh_approved_has_no_warning(monkeypatch):
    ctx = hh_ctx(Profile(style=APPROVED), 'go')
    assert run_hh(ctx, monkeypatch).action == 'submit'
    ctx.notifier.triage.assert_not_awaited()
