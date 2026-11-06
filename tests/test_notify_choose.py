import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

from core.notify import CHOOSE_BACK, CHOOSE_CANCEL, Decision, Notifier


def test_single_choice_sends_nothing():
    nf = Notifier('123456:ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghi', 123)
    nf.bot.send_message = AsyncMock()
    assert asyncio.run(nf.choose(header='choose', options=[('a', 'A')], default_key='a',
                                 allow_back=True, allow_cancel=True)) == 'a'
    nf.bot.send_message.assert_not_awaited()


def test_choice_callback_and_stale_token():
    async def run():
        nf = Notifier('123456:ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghi', 123)
        nf.bot.send_message = AsyncMock()
        task = asyncio.create_task(nf.choose(header='choose', options=[('a', 'A'), ('b', 'B')],
                                             default_key='a'))
        await asyncio.sleep(0)
        keyboard = nf.bot.send_message.await_args.kwargs['reply_markup'].inline_keyboard
        assert keyboard[0][0].text.startswith('⭐')
        cb = SimpleNamespace(data=keyboard[1][0].callback_data, answer=AsyncMock(),
                             message=SimpleNamespace(edit_reply_markup=AsyncMock()))
        await nf._on_choice(cb)
        assert await task == 'b'
        cb.message.edit_reply_markup.assert_awaited_once_with(reply_markup=None)
        await nf._on_choice(cb)
        cb.answer.assert_awaited_with('Уже обработано', show_alert=False)
        cb.data = 'jbc:unknown:0'
        await nf._on_choice(cb)
        cb.answer.assert_awaited_with('Уже обработано', show_alert=False)

    asyncio.run(run())


def test_choice_back_and_cancel_callbacks():
    async def run():
        for action, expected in [('back', CHOOSE_BACK), ('cancel', CHOOSE_CANCEL)]:
            nf = Notifier('123456:ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghi', 123)
            nf.bot.send_message = AsyncMock()
            task = asyncio.create_task(nf.choose(header='choose', options=[('a', 'A'), ('b', 'B')],
                                                 default_key='a', allow_back=True, allow_cancel=True))
            await asyncio.sleep(0)
            rows = nf.bot.send_message.await_args.kwargs['reply_markup'].inline_keyboard
            data = next(row[0].callback_data for row in rows if row[0].callback_data.endswith(':' + action))
            cb = SimpleNamespace(data=data, answer=AsyncMock(),
                                 message=SimpleNamespace(edit_reply_markup=AsyncMock()))
            await nf._on_choice(cb)
            assert await task == expected
            assert not nf._choices
            cb.answer.assert_awaited_once()
            cb.message.edit_reply_markup.assert_awaited_once_with(reply_markup=None)
    asyncio.run(run())


def test_confirm_back_returns_original_draft():
    async def run():
        nf = Notifier('123456:ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghi', 123)
        nf.bot.send_message = AsyncMock()
        task = asyncio.create_task(nf.confirm('draft', allow_back=True))
        await asyncio.sleep(0)
        rows = nf.bot.send_message.await_args.kwargs['reply_markup'].inline_keyboard
        data = next(button.callback_data for row in rows for button in row
                    if button.callback_data.startswith('jb:back:'))
        cb = SimpleNamespace(data=data, answer=AsyncMock(),
                             message=SimpleNamespace(edit_reply_markup=AsyncMock()))
        await nf._on_callback(cb)
        assert await task == Decision('back', 'draft')
        assert not nf._pending
        cb.message.edit_reply_markup.assert_awaited_once_with(reply_markup=None)
    asyncio.run(run())


def test_choice_callback_rejects_out_of_range_index():
    async def run():
        nf = Notifier('123456:ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghi', 123)
        nf.bot.send_message = AsyncMock()
        task = asyncio.create_task(nf.choose(header='choose', options=[('a', 'A'), ('b', 'B')],
                                             default_key='a'))
        await asyncio.sleep(0)
        token = next(iter(nf._choices))
        cb = SimpleNamespace(data=f'jbc:{token}:99', answer=AsyncMock())
        await nf._on_choice(cb)
        assert not task.done()
        cb.answer.assert_awaited_once_with()
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass

    asyncio.run(run())
