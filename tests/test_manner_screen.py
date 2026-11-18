"""#194: экран параметров манеры письма и переключатель з/п по профилю."""
import asyncio
from types import SimpleNamespace

from core import person_voice
from core.config import Profile
from part_onboard import manner_flow as flow
from scripts.smoke_190 import MemDb
from tests.manner_screen_support import REC, Msg, Notifier, click, labels


def _ctx(monkeypatch, *, manner=True, profiles=None):
    db = MemDb()
    if manner:
        person_voice.save(db, {"manner": dict(REC), "samples": ["a"], "voice_rules": []})
    profiles = profiles if profiles is not None else {"p1": Profile(), "p2": Profile()}
    app = SimpleNamespace(cfg=SimpleNamespace(resumes=[SimpleNamespace(key=k, title=k.upper()) for k in profiles]),
                          profiles=profiles, profile=None, root=".")
    monkeypatch.setattr(flow.form_flow, "is_busy", lambda c: False)
    return SimpleNamespace(db=db, app=app, notifier=Notifier())


def test_menu_shows_screen_with_values(monkeypatch):
    ctx = _ctx(monkeypatch)
    cb = click(ctx, "omanner:menu")
    text, markup = cb.message.edits[0]
    names = labels(markup)
    assert "Заглавные: С заглавной" in names and "Род: Мужской" in names
    assert not any("з/п" in n or "Цифры" in n for n in names)          # #262: кнопок з/п и «цифр» больше нет
    assert names[-1] == "⬅ Назад" and "Образцы не понадобятся" in text
    for row in markup.inline_keyboard:
        for b in row:
            assert len(b.callback_data.encode()) <= 64


def test_menu_without_manner_starts_the_step(monkeypatch):
    ctx = _ctx(monkeypatch, manner=False)
    click(ctx, "omanner:menu")
    assert ctx.notifier.sent and flow.load_draft(ctx.db) is not None


def test_change_param_keeps_stats_samples_rules(monkeypatch):
    ctx = _ctx(monkeypatch)
    choice = click(ctx, "omanner:p:capitals").message.edits[0][1]
    assert "✅ С заглавной" in labels(choice)
    cb = click(ctx, "omanner:v:capitals:lower")
    voice = person_voice.load(ctx.db)
    assert voice["manner"]["capitals"] == "lower" and voice["manner"]["stats"] == REC["stats"]
    assert voice["manner"]["updated_at"] != "old" and voice["samples"] == ["a"]
    assert cb.message.edits[0][0].startswith("Сохранено: Заглавные — С маленькой")


def test_gender_none_and_stale_value(monkeypatch):
    ctx = _ctx(monkeypatch)
    click(ctx, "omanner:v:gender:none")
    assert person_voice.load(ctx.db)["manner"]["gender"] is None
    cb = click(ctx, "omanner:v:capitals:weird")
    assert cb.alerts == ["Кнопка устарела."] and person_voice.load(ctx.db)["manner"]["capitals"] == "upper"


def test_redo_starts_step(monkeypatch):
    ctx = _ctx(monkeypatch)
    click(ctx, "omanner:redo")
    assert flow.load_draft(ctx.db) is not None












def test_busy_blocks_screen_actions(monkeypatch):
    ctx = _ctx(monkeypatch)
    monkeypatch.setattr(flow.form_flow, "is_busy", lambda c: True)
    assert click(ctx, "omanner:v:capitals:lower").alerts == ["Сначала закончи анкету."]
    assert person_voice.load(ctx.db)["manner"]["capitals"] == "upper"


def test_edit_not_modified_is_silent_other_errors_resend():
    from aiogram.exceptions import TelegramBadRequest

    class Msg:
        def __init__(self, error):
            self.error, self.sent = error, []

        async def edit_text(self, text, reply_markup=None):
            raise self.error

        async def answer(self, text, reply_markup=None):
            self.sent.append(text)

    same = Msg(TelegramBadRequest(method=None, message="Bad Request: message is not modified"))
    asyncio.run(flow._edit(same, "t", None))
    assert same.sent == []
    other = Msg(TelegramBadRequest(method=None, message="Bad Request: message to edit not found"))
    asyncio.run(flow._edit(other, "t", None))
    generic = Msg(RuntimeError("x"))
    asyncio.run(flow._edit(generic, "t", None))
    assert other.sent == ["t"] and generic.sent == ["t"]


def test_screen_shows_confirmed_voice_rules_next_to_parameters(monkeypatch):
    """#252: параметры манеры и подтверждённые правила голоса — на одном экране; отклонённые не показываются."""
    ctx = _ctx(monkeypatch)
    person_voice.save(ctx.db, {"manner": dict(REC), "samples": ["a"], "voice_rules": [
        {"text": "Начинай сразу с сути", "status": "confirmed", "at": "t"},
        {"text": "Не используй слово «кстати»", "status": "rejected", "at": "t"}]})
    msg = Msg()
    asyncio.run(flow.show_screen(ctx, msg))
    text = msg.edits[-1][0]
    assert "1. Начинай сразу с сути" in text and "кстати" not in text and "Нажми на параметр" in text


def test_screen_without_rules_says_so(monkeypatch):
    msg = Msg()
    asyncio.run(flow.show_screen(_ctx(monkeypatch), msg))
    assert "Правил голоса пока нет" in msg.edits[-1][0]


def test_screen_has_rules_button_and_list_returns_to_screen(monkeypatch):
    """#252: на экране манеры — кнопка «🧬 Правила голоса»; список правил возвращает на экран манеры."""
    from part_onboard import voice_rules_flow as vrf
    ctx = _ctx(monkeypatch)
    msg = Msg()
    asyncio.run(flow.show_screen(ctx, msg))
    buttons = [b for row in msg.edits[-1][1].inline_keyboard for b in row]
    assert ("🧬 Правила голоса", "ovr:menu") in [(b.text, b.callback_data) for b in buttons]
    back = [b for row in vrf.current_markup(ctx).inline_keyboard for b in row if b.callback_data == "omanner:sc"]
    assert back and "манер" in back[0].text
