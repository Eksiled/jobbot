"""Общие заглушки для тестов экрана «✍️ Манера письма» (#194, #256): сообщение, колбэк, уведомитель, запись манеры."""
import asyncio

from part_onboard import manner_flow as flow

REC = {"capitals": "upper", "emoji": "rare", "paren_smiley": False, "length": "medium", "address": "mixed",
       "informality": "formal", "gender": "male", "stats": {"x": 0.5}, "updated_at": "old"}


class Msg:
    def __init__(self):
        self.sent, self.edits = [], []

    async def answer(self, text, reply_markup=None):
        self.sent.append((text, reply_markup))

    async def edit_text(self, text, reply_markup=None):
        self.edits.append((text, reply_markup))


class Cb:
    def __init__(self, data):
        self.data, self.message, self.alerts = data, Msg(), []

    async def answer(self, text=None, show_alert=False):
        self.alerts.append(text)


class Notifier:
    owner_id = 1

    def __init__(self):
        self.sent = []

    async def send(self, text, reply_markup=None):
        self.sent.append(text)


def click(ctx, data):
    cb = Cb(data)
    asyncio.run(flow.on_callback(ctx, cb))
    return cb


def labels(markup):
    return [b.text for row in markup.inline_keyboard for b in row]
