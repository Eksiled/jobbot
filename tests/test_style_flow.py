"""Меню «✍️ Стиль писем» после удаления тона (#195): манера, правила голоса, назад; предложение после первой анкеты."""
import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

from core import person_voice
from core.config import Config
from part_onboard import form_flow, manner_flow, voice_rules_flow
from part_onboard import style_flow as sf

MANNER = {'manner': {'capitals': 'lower', 'emoji': 'none', 'paren_smiley': True, 'length': 'short',
                     'address': 'vy', 'informality': 'light', 'gender': None, 'stats': {}}}


class Kv:
    def __init__(self, voice=None):
        self.meta = {}
        if voice is not None:
            person_voice.save(self, voice)

    def get_meta(self, key):
        return self.meta.get(key)

    def set_meta(self, key, value):
        self.meta[key] = value

    def delete_meta(self, key):
        self.meta.pop(key, None)


def _ctx(voice=None):
    return SimpleNamespace(db=Kv(voice), app=SimpleNamespace(cfg=Config()), notifier=SimpleNamespace(owner_id=1))


def _message():
    shown = []

    async def answer(text, reply_markup=None, **_):
        shown.append((text, reply_markup))
    return SimpleNamespace(answer=answer), shown


def _data(markup):
    return [(b.text, b.callback_data) for row in markup.inline_keyboard for b in row]


def test_menu_has_manner_voice_rules_and_back_only():
    message, shown = _message()
    asyncio.run(sf.menu(_ctx(), message))
    text, markup = shown[-1]
    assert text == sf.TEXT_MANNER_UNSET
    assert _data(markup) == [manner_flow.menu_button(), voice_rules_flow.menu_button(), ('⬅ Назад', 'set:prof')]


def test_menu_text_follows_manner():
    message, shown = _message()
    asyncio.run(sf.menu(_ctx(MANNER), message))
    assert shown[-1][0] == sf.TEXT_MANNER_SET


def test_offer_goes_to_the_manner_step_and_is_silent_with_manner():
    message, shown = _message()
    asyncio.run(sf.offer(_ctx(), message))
    assert shown[-1][0] == sf.TEXT_OFFER
    assert _data(shown[-1][1]) == [('Пройти сейчас', 'omanner:menu'), ('Позже', 'ostyle:later')]
    message, shown = _message()
    asyncio.run(sf.offer(_ctx(MANNER), message))
    assert shown == []


def _cb(data):
    return SimpleNamespace(data=data, answer=AsyncMock(), message=SimpleNamespace(answer=AsyncMock()))


def test_callbacks_menu_later_and_stale_buttons(monkeypatch):
    monkeypatch.setattr(form_flow, 'is_busy', Mock(return_value=False))
    ctx = _ctx()
    cb = _cb('ostyle:menu')
    asyncio.run(sf.on_callback(ctx, cb))
    cb.message.answer.assert_awaited_once()
    cb = _cb('ostyle:later')
    asyncio.run(sf.on_callback(ctx, cb))
    cb.message.answer.assert_awaited_once_with(sf.TEXT_LATER)
    for old in ('ostyle:start', 'ostyle:approve:1:1', 'ostyle:delete'):   # buttons of the removed tone step
        cb = _cb(old)
        asyncio.run(sf.on_callback(ctx, cb))
        cb.answer.assert_awaited_once_with('Кнопка устарела.', show_alert=True)
        cb.message.answer.assert_not_awaited()


def test_menu_callback_waits_for_the_form(monkeypatch):
    monkeypatch.setattr(form_flow, 'is_busy', Mock(return_value=True))
    cb = _cb('ostyle:menu')
    asyncio.run(sf.on_callback(_ctx(), cb))
    cb.message.answer.assert_not_awaited()


def test_tone_modules_are_gone():
    import importlib.util
    assert importlib.util.find_spec('part_onboard.style_state') is None
    assert not hasattr(sf, 'load_draft') and not hasattr(sf, 'DRAFT_KEY')


def test_manner_buttons_of_gate_autopilot_and_offer_start_the_step_without_a_manner(monkeypatch):
    """Все три входа («Настроить манеру» гейта и автопилота, «Пройти сейчас» оффера) = omanner:menu → сразу шаг манеры."""
    from core import style_gate
    assert style_gate.manner_keyboard().inline_keyboard[0][0].callback_data == 'omanner:menu'
    message, shown = _message()
    asyncio.run(sf.offer(_ctx(), message))
    assert _data(shown[-1][1])[0][1] == 'omanner:menu'
    start = AsyncMock(return_value=True)
    monkeypatch.setattr(manner_flow, 'start', start)
    ctx = _ctx()                                    # манеры нет
    cb = _cb('omanner:menu')
    asyncio.run(manner_flow.on_callback(ctx, cb))
    start.assert_awaited_once_with(ctx)
    cb.message.answer.assert_not_awaited()          # экран параметров не показан
