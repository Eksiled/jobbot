import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from aiogram import F
from aiogram.dispatcher.event.bases import SkipHandler
from aiogram.types import Chat, Document, Message, Update, User

from core.notify import Decision, Notifier

OWNER = 42


@pytest.mark.parametrize('length,ids', [(10, [12]), (5000, [12, 13])])
def test_send_returns_last_message_id(length, ids):
    notifier = Notifier('123:abc', OWNER)
    notifier.bot.send_message = AsyncMock(
        side_effect=[SimpleNamespace(message_id=ident) for ident in ids])
    markup = object()
    assert asyncio.run(notifier.send('x' * length, reply_markup=markup)) == ids[-1]
    assert notifier.bot.send_message.await_count == len(ids)
    assert notifier.bot.send_message.await_args.kwargs['reply_markup'] is markup


@pytest.mark.parametrize("kind", ["doc", "text"])
def test_owner_message_reaches_later_handler(kind):
    async def check():
        notifier = Notifier("123456:ABCDEF", OWNER)
        dp, bot = notifier.dp, notifier.bot
        fired = []

        async def handler(message):
            fired.append(kind)

        try:
            assert not notifier._edit_wait
            message_filter = F.document if kind == "doc" else F.text
            dp.message.register(handler, message_filter, F.from_user.id == OWNER)
            user = User(id=OWNER, is_bot=False, first_name="V")
            chat = Chat(id=OWNER, type="private")
            content = (
                {"document": Document(file_id="f", file_unique_id="u", file_name="cv.docx", file_size=10)}
                if kind == "doc"
                else {"text": "hello"}
            )
            msg = Message(message_id=1, date=0, chat=chat, from_user=user, **content).as_(bot)
            await dp.feed_update(bot, Update(update_id=1, message=msg))
            assert fired == [kind]
        finally:
            await bot.session.close()

    asyncio.run(check())


@pytest.mark.parametrize("text", ["profile key", None])
def test_message_without_pending_edit_passes_through(text):
    asyncio.run(_check_message_without_pending_edit(text))


async def _check_message_without_pending_edit(text):
    notifier = Notifier("123:abc", 42)
    msg = SimpleNamespace(text=text, answer=AsyncMock())

    with pytest.raises(SkipHandler):
        await notifier._on_message(msg)

    msg.answer.assert_not_awaited()


def test_pending_edit_is_consumed():
    asyncio.run(_check_pending_edit_is_consumed())


@pytest.mark.parametrize("done", [False, True])
def test_stale_edit_token_passes_through(done):
    async def check():
        notifier = Notifier("123:abc", OWNER)
        notifier._edit_wait[OWNER] = "token"
        if done:
            future = asyncio.get_running_loop().create_future()
            future.set_result(Decision("skip", "original"))
            notifier._pending["token"] = (future, "original")
        msg = SimpleNamespace(text="stray", answer=AsyncMock())

        with pytest.raises(SkipHandler):
            await notifier._on_message(msg)

        msg.answer.assert_not_awaited()
        assert OWNER not in notifier._edit_wait

    asyncio.run(check())


async def _check_pending_edit_is_consumed():
    notifier = Notifier("123:abc", 42)
    future = asyncio.get_running_loop().create_future()
    notifier._edit_wait[42] = "token"
    notifier._pending["token"] = (future, "original")
    msg = SimpleNamespace(text="edited", answer=AsyncMock())

    await notifier._on_message(msg)

    assert future.result() == Decision("send", "edited")
    msg.answer.assert_awaited_once()
