import asyncio
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, Mock

import pytest

import part_tg_outreach as outreach
from core.config import Profile, profile_is_empty
from core.onboard_gate import PROFILE_REQUIRED_TEXT
from part_hh import runner


@pytest.mark.parametrize('profile', [Profile(), NS(), NS(name='  ', target_roles=[' ', ''])])
def test_empty_profiles(profile):
    assert profile_is_empty(profile)


@pytest.mark.parametrize('field', ['name', 'headline', 'summary', 'target_sphere', 'target_roles'])
def test_each_profile_field_is_sufficient(field):
    assert not profile_is_empty(NS(**{field: ['Recruiter'] if field == 'target_roles' else 'Recruiter'}))


def context(profile):
    return NS(app=NS(profile=profile), notifier=NS(send=AsyncMock()), log=Mock(),
              db=Mock(), tg_client=NS(send_message=AsyncMock(), send_file=AsyncMock()),
              textgen=Mock())


def test_tg_autopilot_missing_profile_has_no_side_effects(monkeypatch):
    ctx = context(Profile())
    monkeypatch.setattr(outreach, '_profile_missing_logged', False)
    asyncio.run(outreach.autopilot_tick(ctx))
    asyncio.run(outreach.autopilot_tick(ctx))
    ctx.log.warning.assert_called_once()
    ctx.db.assert_not_called()
    ctx.notifier.send.assert_not_awaited()
    ctx.tg_client.send_message.assert_not_awaited()


def test_tg_delivery_missing_profile_keeps_status():
    ctx = context(Profile())
    asyncio.run(outreach._deliver(ctx, 1, 'recipient', '@recipient', 'hello', letter_variant='neutral'))
    ctx.tg_client.send_message.assert_not_awaited()
    ctx.tg_client.send_file.assert_not_awaited()
    ctx.db.update_tg_vacancy.assert_not_called()
    ctx.notifier.send.assert_awaited_once_with(PROFILE_REQUIRED_TEXT)


@pytest.mark.parametrize('method,args', [(runner.apply_single, ('123',)), (runner.apply_from_tg, (1, '123'))])
def test_hh_entry_missing_profile(method, args, monkeypatch):
    ctx = context(Profile())
    submit = AsyncMock()
    monkeypatch.setattr(runner, 'apply_to_vacancy', submit)
    asyncio.run(method(ctx, *args))
    submit.assert_not_awaited()
    ctx.textgen.assert_not_called()
    ctx.db.hh_update_pre_send.assert_not_called()
    ctx.notifier.send.assert_awaited_once_with(PROFILE_REQUIRED_TEXT)


def test_hh_submit_releases_claim():
    ctx = context(Profile())
    ctx.db.hh_get.return_value = {'status': 'drafted'}
    result = asyncio.run(runner._submit_locked(ctx, '123', 'url', 'letter', None, dry_run=False, release_claim=True))
    assert result is runner._SUBMIT_PAUSED
    ctx.db.hh_update_pre_send.assert_called_once_with('123', status='matched')


def test_tg_nonempty_profile_reaches_normal_delivery_checks(monkeypatch):
    ctx = context(Profile(name='Candidate'))
    monkeypatch.setattr(outreach, '_available', AsyncMock(return_value=True))
    ctx.db.get_tg_vacancy.return_value = None
    asyncio.run(outreach._deliver(ctx, 1, 'recipient', '@recipient', 'hello', letter_variant='neutral'))
    ctx.db.get_tg_vacancy.assert_called()
    assert all(call.args[0] != PROFILE_REQUIRED_TEXT for call in ctx.notifier.send.await_args_list)


def test_autopilot_nonempty_profile_checks_mode(monkeypatch):
    ctx = context(Profile(name='Candidate'))
    mode = Mock(return_value='off')
    monkeypatch.setattr(outreach, '_autopilot_mode', mode)
    ctx.app.cfg = NS(tg_outreach=NS(), general=NS(timezone='UTC'))
    asyncio.run(outreach.autopilot_tick(ctx))
    mode.assert_called_once_with(ctx)


@pytest.mark.parametrize('method,args', [(runner.apply_single, ('123',)), (runner.apply_from_tg, (1, '123'))])
def test_hh_nonempty_profile_reaches_pause_check(method, args, monkeypatch):
    ctx = context(Profile(name='Candidate'))
    paused = Mock(return_value=True)
    monkeypatch.setattr(runner.block, 'markup_paused', paused)
    monkeypatch.setattr(runner, '_defer_markup_draft', AsyncMock())
    asyncio.run(method(ctx, *args))
    paused.assert_called_once_with(ctx)
