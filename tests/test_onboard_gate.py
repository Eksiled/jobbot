import asyncio
import logging
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, MagicMock

import pytest
from aiogram.dispatcher.event.bases import UNHANDLED

from core import onboard_form as form
from core import onboard_gate as gate
from core.config import Profile
from core.notify import Notifier, _OnboardGateMiddleware


def complete_profile():
    answers = {"direction": form.DIRECTION_OTHER, "target_roles": ["Analyst"],
               "grade": "middle", "adjacent_roles": [], "filter_keywords": ["analytics"],
               "format_preference": "remote_only", "location_country": "France",
               "relocation_ready": False, "citizenship": ["France"],
               "employment_preference": "contract",
               "salary_expectations": {"amount": 2000, "currency": "USD", "period": "month"},
               "languages": ["английский B2"],
               "letter_samples": [
                   "Здравствуйте! Заинтересовала ваша вакансия. Буду рад обсудить, как мой опыт может быть полезен вашей команде.",
                   "Добрый день! Хочу откликнуться на открытую позицию и подробнее рассказать о своём опыте на коротком созвоне.",
               ]}
    return Profile.model_validate(form.apply_answers({}, answers))


def test_legacy_profile_without_samples_is_ready_but_cannot_finish_new_onboarding():
    from scripts import smoke_live_checks as smoke

    legacy = complete_profile().model_copy(update={"letter_samples": []})
    app = NS(profile=legacy, profiles={})

    assert "letter_samples" in form.missing_fields(legacy)
    assert gate.profiles_ready(app)
    assert not form.can_finish(form.profile_values(legacy), legacy)
    [result] = smoke.check_profiles(NS(profiles={"legacy": legacy}))
    assert result.status == smoke.OK


@pytest.mark.parametrize("command", sorted(gate.ALLOWED_COMMANDS))
def test_allowed_commands(command):
    assert gate.decide(ready=False, kind="message", text="/" + command) == gate.ALLOW


def test_unicode_command():
    assert gate.decide(ready=False, kind="message", text="/отложенные") == gate.BLOCK
    assert gate.command_name("/Отложенные@Bot x") == "отложенные"


@pytest.mark.parametrize("kind,text,data,expected", [
    ("message", "/panel", None, gate.BLOCK), ("message", "/hh", None, gate.BLOCK),
    ("message", "/settings", None, gate.BLOCK), ("message", "/Start@Bot x", None, gate.ALLOW),
    ("message", "hello", None, gate.ALLOW_IF_HANDLED),
    ("message", None, None, gate.ALLOW_IF_HANDLED),
    ("callback", None, "oform:start", gate.ALLOW), ("callback", None, "oform:x", gate.ALLOW),
    ("callback", None, "set:x", gate.BLOCK), ("callback", None, "jb:x", gate.BLOCK),
    ("other", None, None, gate.ALLOW),
])
def test_decisions(kind, text, data, expected):
    assert gate.decide(ready=False, kind=kind, text=text, callback_data=data) == expected
    assert gate.decide(ready=True, kind=kind, text=text, callback_data=data) == gate.ALLOW


def test_profiles_and_fail_closed(monkeypatch, caplog):
    empty, full = Profile(), complete_profile()
    app = NS(profile=empty, profiles={})
    assert gate.app_profiles(app) == [] and not gate.profiles_ready(app)
    app.profile = full
    assert gate.app_profiles(app) == [full] and gate.profiles_ready(app)
    app.profiles = {"a": empty, "b": full}
    assert gate.profiles_ready(app)
    app.profiles = {"a": empty}
    assert not gate.profiles_ready(app)
    def broken(_):
        raise ValueError("bad profile")
    monkeypatch.setattr(gate, "missing_fields", broken)
    with caplog.at_level(logging.WARNING):
        assert not gate.has_complete_profile([full])
    assert any(record.exc_info for record in caplog.records)


def test_middleware_decisions(caplog):
    async def scenario():
        message = NS(text="/panel", answer=AsyncMock())
        handler = AsyncMock(return_value=UNHANDLED)
        middleware = _OnboardGateMiddleware(lambda: False)
        await middleware(handler, NS(message=message, callback_query=None), {})
        handler.assert_not_awaited()
        assert message.answer.await_args.args == (gate.GATE_TEXT,)
        assert message.answer.await_args.kwargs["reply_markup"].inline_keyboard[0][0].callback_data == gate.CB_START
        message.text = "/help"
        await middleware(handler, NS(message=message, callback_query=None), {})
        handler.assert_awaited_once()
        message.answer.reset_mock()
        message.text = "hello"
        await middleware(handler, NS(message=message, callback_query=None), {})
        message.answer.assert_awaited_once()
        message.answer.reset_mock()
        handler.return_value = None
        await middleware(handler, NS(message=message, callback_query=None), {})
        message.answer.assert_not_awaited()
        cb = NS(data="set:x", message=message, answer=AsyncMock())
        await middleware(handler, NS(message=None, callback_query=cb), {})
        assert cb.answer.await_args.kwargs["show_alert"] is True
        cb.data = "oform:x"
        handler.reset_mock()
        await middleware(handler, NS(message=None, callback_query=cb), {})
        handler.assert_awaited_once()
        def broken():
            raise ValueError("unavailable")
        middleware.is_ready = broken
        message.text = "/panel"
        handler.reset_mock()
        await middleware(handler, NS(message=message, callback_query=None), {})
        handler.assert_not_awaited()
    with caplog.at_level(logging.WARNING):
        asyncio.run(scenario())
    assert any(record.exc_info for record in caplog.records)


def test_unhandled_document_prompts_to_start():
    async def scenario():
        handler = AsyncMock(return_value=UNHANDLED)
        middleware = _OnboardGateMiddleware(lambda: False)
        message = NS(text=None, caption=None, document=object(), answer=AsyncMock())
        update = NS(message=message)
        await middleware(handler, update, {})
        handler.assert_awaited_once_with(update, {})
        message.answer.assert_awaited_once()
        reply = message.answer.await_args
        assert "пришли" not in reply.args[0].lower()
        assert "Начать" in reply.args[0]
        button = reply.kwargs["reply_markup"].inline_keyboard[0][0]
        assert button.text == "Начать"
        assert button.callback_data == gate.CB_START

    asyncio.run(scenario())


def test_middleware_caption_and_edited_message():
    async def scenario():
        handler = AsyncMock(return_value=None)
        middleware = _OnboardGateMiddleware(lambda: False)
        captioned = NS(text=None, caption="/panel", document=object(), answer=AsyncMock())
        await middleware(handler, NS(message=captioned), {})
        handler.assert_not_awaited()
        captioned.answer.assert_awaited_once()

        edited = NS(text="/panel", answer=AsyncMock())
        update = NS(message=None, edited_message=edited)
        await middleware(handler, update, {})
        handler.assert_not_awaited()
        edited.answer.assert_awaited_once()

        edited.answer.reset_mock()
        middleware.is_ready = lambda: True
        await middleware(handler, update, {})
        handler.assert_awaited_once_with(update, {})
        edited.answer.assert_not_awaited()

    asyncio.run(scenario())


def test_status_line():
    assert gate.status_line(ready=True, draft_exists=False) is None
    assert "Профиль не настроен" in gate.status_line(ready=False, draft_exists=False)
    assert "Анкета профиля не закончена" in gate.status_line(ready=False, draft_exists=True)


def test_install_gate_twice():
    notifier = object.__new__(Notifier)
    notifier.dp = NS(update=NS(outer_middleware=MagicMock()))
    first, second = lambda: False, lambda: True
    notifier.install_onboard_gate(first)
    notifier.install_onboard_gate(second)
    notifier.dp.update.outer_middleware.assert_called_once()
    assert notifier._onboard_gate.is_ready is second


def test_cached_readiness_and_refresh(monkeypatch, caplog):
    from core.background import refresh_profiles_ready
    calls = []
    def broken(profile, **_kwargs):
        calls.append(profile)
        raise ValueError("broken")
    monkeypatch.setattr(gate, "missing_fields", broken)
    ctx = NS(app=NS(profiles={"a": complete_profile()}, profile=None))
    with caplog.at_level(logging.WARNING):
        assert not refresh_profiles_ready(ctx)
        async def updates():
            middleware = _OnboardGateMiddleware(lambda: bool(ctx.profiles_ready_cached))
            for _ in range(3):
                await middleware(AsyncMock(), NS(message=NS(text="/panel", answer=AsyncMock())), {})
        asyncio.run(updates())
        assert len(calls) == 1
        assert not refresh_profiles_ready(ctx)
    assert len(calls) == 2
    assert sum("Could not check profile completeness" in r.message and bool(r.exc_info)
               for r in caplog.records) == 2
    monkeypatch.setattr(gate, "missing_fields", lambda _, **__: [])
    assert refresh_profiles_ready(ctx)


def test_blocked_reply_errors_are_logged(caplog):
    async def scenario():
        handler = AsyncMock()
        middleware = _OnboardGateMiddleware(lambda: False)
        message = NS(text="/panel", answer=AsyncMock(side_effect=ValueError("message")))
        callback = NS(data="set:x", answer=AsyncMock(side_effect=ValueError("callback")), message=message)
        await middleware(handler, NS(callback_query=callback), {})
        await middleware(handler, NS(message=message), {})
        message.text = "hello"
        handler.return_value = UNHANDLED
        await middleware(handler, NS(message=message), {})
        assert handler.await_count == 1
    with caplog.at_level(logging.WARNING):
        asyncio.run(scenario())
    assert sum(bool(r.exc_info) for r in caplog.records) == 4


def test_start_and_button(monkeypatch):
    import part_onboard
    from part_onboard import form_flow

    async def scenario():
        dp = NS(message=NS(register=MagicMock()), callback_query=NS(register=MagicMock()))
        ctx = NS(app=NS(profile=Profile(), profiles={}, cfg=NS(onboard=NS(remind_check_minutes=30))),
                 notifier=NS(dp=dp, owner_id=1), scheduler=MagicMock())
        monkeypatch.setattr(form_flow, "register", lambda _: None)
        start_form = AsyncMock()
        monkeypatch.setattr(form_flow, "start", start_form)
        await part_onboard.setup(ctx)
        welcome = dp.message.register.call_args_list[0].args[0]
        message = NS(answer=AsyncMock())
        await welcome(message)
        message.answer.assert_awaited_once_with(gate.WELCOME_TEXT)
        start_form.assert_awaited_once_with(ctx, message)
        ctx.app.profile = complete_profile()
        from core.background import refresh_profiles_ready
        refresh_profiles_ready(ctx)
        message.answer.reset_mock()
        start_form.reset_mock()
        await welcome(message)
        message.answer.assert_awaited_once_with(gate.READY_HELP_TEXT)
        start_form.assert_not_awaited()

        async def locked_start(context, msg):
            async with form_flow._lock(context.notifier.owner_id):
                await msg.answer("started")
        monkeypatch.setattr(form_flow, "start", locked_start)
        cb = NS(data=gate.CB_START, answer=AsyncMock(), message=message)
        await asyncio.wait_for(form_flow.on_callback(ctx, cb), 1)
        assert message.answer.await_args.args == ("started",)
    asyncio.run(scenario())
