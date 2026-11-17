"""#194: экран параметров манеры письма и переключатель з/п по профилю."""
import asyncio
from types import SimpleNamespace

import pytest
import yaml

import part_onboard
from core import person_voice
from core.config import Profile
from part_onboard import manner_flow as flow
from scripts.smoke_190 import MemDb

REC = {"capitals": "upper", "emoji": "rare", "paren_smiley": False, "length": "medium", "address": "mixed",
       "informality": "formal", "gender": "male", "stats": {"x": 0.5}, "updated_at": "old"}


class _Msg:
    def __init__(self):
        self.sent, self.edits = [], []

    async def answer(self, text, reply_markup=None):
        self.sent.append((text, reply_markup))

    async def edit_text(self, text, reply_markup=None):
        self.edits.append((text, reply_markup))


class _Cb:
    def __init__(self, data):
        self.data, self.message, self.alerts = data, _Msg(), []

    async def answer(self, text=None, show_alert=False):
        self.alerts.append(text)


class _Notifier:
    owner_id = 1

    def __init__(self):
        self.sent = []

    async def send(self, text, reply_markup=None):
        self.sent.append(text)


def _ctx(monkeypatch, *, manner=True, profiles=None):
    db = MemDb()
    if manner:
        person_voice.save(db, {"manner": dict(REC), "samples": ["a"], "voice_rules": []})
    profiles = profiles if profiles is not None else {"p1": Profile(), "p2": Profile(letter_include_salary=True)}
    app = SimpleNamespace(cfg=SimpleNamespace(resumes=[SimpleNamespace(key=k, title=k.upper()) for k in profiles]),
                          profiles=profiles, profile=None, root=".")
    monkeypatch.setattr(flow.form_flow, "is_busy", lambda c: False)
    return SimpleNamespace(db=db, app=app, notifier=_Notifier())


def _click(ctx, data):
    cb = _Cb(data)
    asyncio.run(flow.on_callback(ctx, cb))
    return cb


def _labels(markup):
    return [b.text for row in markup.inline_keyboard for b in row]


def test_menu_shows_screen_with_values_and_salary_rows(monkeypatch):
    ctx = _ctx(monkeypatch)
    cb = _click(ctx, "omanner:menu")
    text, markup = cb.message.edits[0]
    labels = _labels(markup)
    assert "Заглавные: С заглавной" in labels and "Род: Мужской" in labels
    assert "💰 P1: з/п в письмах — нет" in labels and "💰 P2: з/п в письмах — да" in labels
    assert labels[-1] == "⬅ Назад" and "Образцы не понадобятся" in text
    for row in markup.inline_keyboard:
        for b in row:
            assert len(b.callback_data.encode()) <= 64


def test_menu_without_manner_starts_the_step(monkeypatch):
    ctx = _ctx(monkeypatch, manner=False)
    _click(ctx, "omanner:menu")
    assert ctx.notifier.sent and flow.load_draft(ctx.db) is not None


def test_change_param_keeps_stats_samples_rules(monkeypatch):
    ctx = _ctx(monkeypatch)
    choice = _click(ctx, "omanner:p:capitals").message.edits[0][1]
    assert "✅ С заглавной" in _labels(choice)
    cb = _click(ctx, "omanner:v:capitals:lower")
    voice = person_voice.load(ctx.db)
    assert voice["manner"]["capitals"] == "lower" and voice["manner"]["stats"] == REC["stats"]
    assert voice["manner"]["updated_at"] != "old" and voice["samples"] == ["a"]
    assert cb.message.edits[0][0].startswith("Сохранено: Заглавные — С маленькой")


def test_gender_none_and_stale_value(monkeypatch):
    ctx = _ctx(monkeypatch)
    _click(ctx, "omanner:v:gender:none")
    assert person_voice.load(ctx.db)["manner"]["gender"] is None
    cb = _click(ctx, "omanner:v:capitals:weird")
    assert cb.alerts == ["Кнопка устарела."] and person_voice.load(ctx.db)["manner"]["capitals"] == "upper"


def test_redo_starts_step(monkeypatch):
    ctx = _ctx(monkeypatch)
    _click(ctx, "omanner:redo")
    assert flow.load_draft(ctx.db) is not None


def test_salary_toggle_writes_profile(monkeypatch):
    ctx = _ctx(monkeypatch)
    writes = []
    monkeypatch.setattr(part_onboard, "update_profile_yaml", lambda c, b, ch: writes.append((b.key, ch)))
    _click(ctx, "omanner:sal:p1:1")
    assert writes == [("p1", {"letter_include_salary": True})]


def test_salary_write_error_is_reported(monkeypatch, caplog):
    ctx = _ctx(monkeypatch)

    def boom(c, b, ch):
        raise OSError("disk")

    monkeypatch.setattr(part_onboard, "update_profile_yaml", boom)
    cb = _click(ctx, "omanner:sal:p1:1")
    assert cb.alerts == ["Не удалось записать профиль — проверь лог."] and not cb.message.edits
    assert "Could not switch letter_include_salary" in caplog.text


def test_salary_unknown_profile_and_bad_flag(monkeypatch):
    ctx = _ctx(monkeypatch)
    monkeypatch.setattr(part_onboard, "update_profile_yaml", lambda c, b, ch: pytest.fail("must not write"))
    assert _click(ctx, "omanner:sal:zzz:1").alerts == ["Профиль не найден."]
    assert _click(ctx, "omanner:sal:p1:7").alerts == ["Кнопка устарела."]


def test_single_mode_row_and_write(monkeypatch, tmp_path):
    (tmp_path / "config").mkdir()
    path = tmp_path / "config" / "profile.local.yaml"
    path.write_text(yaml.safe_dump({"headline": "Рекрутер"}, allow_unicode=True), encoding="utf-8")
    ctx = _ctx(monkeypatch, profiles={})
    ctx.app.cfg.resumes = []
    ctx.app.profile = Profile(headline="Рекрутер")
    ctx.app.root = tmp_path
    assert flow.salary_profiles(ctx) == [("default", "Рекрутер", False)]
    _click(ctx, "omanner:sal:default:1")
    assert yaml.safe_load(path.read_text(encoding="utf-8"))["letter_include_salary"] is True
    assert ctx.app.profile.letter_include_salary is True


def test_single_mode_ignores_resumes(monkeypatch, tmp_path):
    (tmp_path / "config").mkdir()
    (tmp_path / "config" / "profile.local.yaml").write_text("headline: X" + chr(10), encoding="utf-8")
    ctx = _ctx(monkeypatch)
    ctx.app.profile, ctx.app.root = Profile(headline="X"), tmp_path
    monkeypatch.setattr(part_onboard, "update_profile_yaml", lambda c, b, ch: pytest.fail("must not write a binding"))
    assert flow.salary_profiles(ctx) == [("default", "X", False)]
    assert flow.set_salary(ctx, "p1", True) is False


def test_busy_blocks_screen_actions(monkeypatch):
    ctx = _ctx(monkeypatch)
    monkeypatch.setattr(flow.form_flow, "is_busy", lambda c: True)
    assert _click(ctx, "omanner:v:capitals:lower").alerts == ["Сначала закончи анкету."]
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
    msg = _Msg()
    asyncio.run(flow.show_screen(ctx, msg))
    text = msg.edits[-1][0]
    assert "1. Начинай сразу с сути" in text and "кстати" not in text and "Нажми на параметр" in text


def test_screen_without_rules_says_so(monkeypatch):
    msg = _Msg()
    asyncio.run(flow.show_screen(_ctx(monkeypatch), msg))
    assert "Правил голоса пока нет" in msg.edits[-1][0]


def test_screen_has_rules_button_and_list_returns_to_screen(monkeypatch):
    """#252: на экране манеры — кнопка «🧬 Правила голоса»; список правил возвращает на экран манеры."""
    from part_onboard import voice_rules_flow as vrf
    ctx = _ctx(monkeypatch)
    msg = _Msg()
    asyncio.run(flow.show_screen(ctx, msg))
    buttons = [b for row in msg.edits[-1][1].inline_keyboard for b in row]
    assert ("🧬 Правила голоса", "ovr:menu") in [(b.text, b.callback_data) for b in buttons]
    back = [b for row in vrf.current_markup(ctx).inline_keyboard for b in row if b.callback_data == "omanner:sc"]
    assert back and "манер" in back[0].text
