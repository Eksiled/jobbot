"""#193: голос человека (манера + правила + образцы) — одна запись на установку; перенос из профилей; потребители."""
import asyncio
import json
import logging
from types import SimpleNamespace

from core import person_voice, style_gate
from core.config import Config, Profile
from core.text_gen import TextGen, letter_variant, manner_block
from part_onboard import manner_flow

BASE = {"capitals": "lower", "emoji": "none", "paren_smiley": True, "length": "short", "address": "vy",
        "informality": "light", "gender": None}


def _manner(updated="2026-11-16T10:00:00+00:00", stats=None, **over):
    return {**BASE, **over, "stats": stats or {"capital_start": 0.1}, "updated_at": updated}


def _rule(text, status="confirmed", at="2026-11-16T10:00:00+00:00"):
    return {"text": text, "status": status, "at": at}


class _Db:
    def __init__(self):
        self.kv = {}

    def get_meta(self, key):
        return self.kv.get(key)

    def set_meta(self, key, value):
        self.kv[key] = value

    def delete_meta(self, key):
        self.kv.pop(key, None)


# ------------------------------------------------------------------ storage

def test_load_save_roundtrip_and_broken(caplog):
    db = _Db()
    assert person_voice.load(db) == {} and not person_voice.exists(db)
    person_voice.save(db, {"manner": _manner(), "samples": ["a", "b"]})
    assert person_voice.load(db)["samples"] == ["a", "b"] and person_voice.exists(db)
    db.kv[person_voice.KEY] = "{broken"
    person_voice._warned_raw = None
    with caplog.at_level(logging.WARNING):
        assert person_voice.load(db) == {} and person_voice.load(db) == {}
    assert sum("broken" in r.message for r in caplog.records) == 1                    # WARN один раз, не на каждое письмо
    db.kv[person_voice.KEY] = json.dumps({"version": 99})
    assert person_voice.load(db) == {}


# ------------------------------------------------------------------ migration

def test_equal_manners_take_the_freshest_and_merge_rules():
    db = _Db()
    old, new = _manner("2026-11-10T00:00:00+00:00", {"x": 0.1}), _manner("2026-11-16T00:00:00+00:00", {"x": 0.9})
    styles = {"a": {"manner": old, "voice_rules": [_rule("Пиши коротко и просто")], "tone": {"keep": 1}},
              "b": {"manner": new, "voice_rules": [_rule("пиши  коротко и просто"), _rule("Не ставь точку", "rejected")]},
              "c": {}}
    db.kv["manner_samples:a"] = json.dumps(["old1", "old2"])
    db.kv["manner_samples:b"] = json.dumps(["new1", "new2"])
    status, _ = person_voice.migrate(db, styles)
    voice = person_voice.load(db)
    assert status == "done" and voice["manner"]["stats"] == {"x": 0.9}
    assert voice["samples"] == ["new1", "new2"]                                       # образцы свежайшей записи
    assert [(r["text"].lower().replace("  ", " "), r["status"]) for r in voice["voice_rules"]] == [
        ("пиши коротко и просто", "confirmed"), ("не ставь точку", "rejected")]      # без дублей, rejected сохранён
    assert styles["a"]["tone"] == {"keep": 1}                                         # профили не тронуты
    assert not [k for k in db.kv if k.startswith("manner_samples:")]                  # старые ключи убраны


def test_rejected_wins_when_it_is_newer():
    db = _Db()
    styles = {"a": {"voice_rules": [_rule("Не ставь точку", "confirmed", "2026-11-01T00:00:00+00:00")]},
              "b": {"voice_rules": [_rule("Не ставь точку", "rejected", "2026-11-05T00:00:00+00:00")]}}
    person_voice.migrate(db, styles)
    assert [r["status"] for r in person_voice.load(db)["voice_rules"]] == ["rejected"]


def test_different_manners_are_not_chosen_silently():
    db = _Db()
    styles = {"a": {"manner": _manner("2026-11-10T00:00:00+00:00")},
              "b": {"manner": _manner("2026-11-16T00:00:00+00:00", capitals="upper")}}
    status, plan = person_voice.migrate(db, styles)
    assert status == "conflict" and not person_voice.exists(db)
    assert [c.keys for c in plan.candidates] == [("b",), ("a",)]                      # свежая первая
    status, _ = person_voice.migrate(db, styles, chosen=1)
    assert status == "done" and person_voice.load(db)["manner"]["capitals"] == "lower"
    assert person_voice.migrate(db, styles, chosen=0)[0] == "exists"                  # повторно не перезаписывает


def test_nothing_to_move_and_idempotent():
    db = _Db()
    assert person_voice.migrate(db, {"a": {}, "b": {"tone": {}}})[0] == "nothing" and not person_voice.exists(db)
    styles = {"a": {"manner": _manner()}, "b": {"manner": _manner(stats={"y": 1})}}
    assert person_voice.migrate(db, styles)[0] == "done"
    first = db.kv[person_voice.KEY]
    assert person_voice.migrate(db, styles)[0] == "exists" and db.kv[person_voice.KEY] == first


def test_person_edits_survive_a_repeated_migration():
    db = _Db()
    styles = {"a": {"manner": _manner()}}
    person_voice.migrate(db, styles)
    person_voice.save(db, {**person_voice.load(db), "voice_rules": [_rule("Новое правило голоса")]})
    person_voice.migrate(db, styles)
    assert person_voice.load(db)["voice_rules"][0]["text"] == "Новое правило голоса"


def test_broken_manner_is_skipped_with_warning(caplog):
    db = _Db()
    with caplog.at_level(logging.WARNING):
        status, _ = person_voice.migrate(db, {"a": {"manner": {"capitals": "x"}}, "b": {"manner": _manner()}})
    assert status == "done" and person_voice.load(db)["manner"]["capitals"] == "lower"
    assert any("broken style.manner" in r.message for r in caplog.records)


def test_cursors_become_one_the_oldest_and_old_keys_go():
    db = _Db()
    db.kv.update({"voice_learn_cursor:a": "2026-11-16T12:00:00", "voice_learn_cursor:b": "2026-11-16T09:00:00",
                  "voice_learn_nomanner_told:a": "1"})
    person_voice.migrate(db, {"a": {"manner": _manner()}, "b": {}})
    assert db.kv[person_voice.CURSOR_KEY] == "2026-11-16T09:00:00"
    assert not [k for k in db.kv if ":" in k]


# ------------------------------------------------------------------ start-up flow

def _ctx(styles):
    sent = []

    async def send(text, reply_markup=None):
        sent.append((text, reply_markup))

    ctx = SimpleNamespace(db=_Db(), notifier=SimpleNamespace(send=send),
                          app=SimpleNamespace(profiles={k: SimpleNamespace(style=v) for k, v in styles.items()}))
    return ctx, sent


def test_startup_migration_silent_when_equal():
    ctx, sent = _ctx({"a": {"manner": _manner()}, "b": {"manner": _manner(stats={"z": 1})}})
    asyncio.run(manner_flow.migrate_voice(ctx))
    assert person_voice.exists(ctx.db) and not sent


def test_startup_conflict_asks_owner_and_button_resolves(caplog):
    ctx, sent = _ctx({"a": {"manner": _manner("2026-11-10T00:00:00+00:00")},
                      "b": {"manner": _manner("2026-11-16T00:00:00+00:00", capitals="upper")}})
    with caplog.at_level(logging.WARNING):
        asyncio.run(manner_flow.migrate_voice(ctx))
    assert not person_voice.exists(ctx.db) and len(sent) == 1 and any("different manners" in r.message for r in caplog.records)
    buttons = [b.callback_data for row in sent[0][1].inline_keyboard for b in row]
    assert len(buttons) == 2 and all(len(b.encode()) <= 64 for b in buttons)

    class Cb:
        def __init__(self, data):
            self.data, self.alerts, self.message = data, [], SimpleNamespace(sent=[])
            self.message.answer = self._answer

        async def _answer(self, text, **_):
            self.message.sent.append(text)

        async def answer(self, text=None, show_alert=False):
            self.alerts.append(text)

    stale = Cb("omanner:cv:0:zzzzzz")
    asyncio.run(manner_flow.on_callback(ctx, stale))
    assert stale.alerts == ["Кнопка устарела."] and not person_voice.exists(ctx.db)
    cb = Cb(buttons[1])                                    # второй кандидат = манера профиля «a» (lower)
    asyncio.run(manner_flow.on_callback(ctx, cb))
    assert person_voice.load(ctx.db)["manner"]["capitals"] == "lower" and "одна на все" in cb.message.sent[0]


def test_startup_migration_never_raises():
    ctx, _ = _ctx({"a": {"manner": _manner()}})
    ctx.db.set_meta = lambda *a: (_ for _ in ()).throw(OSError("disk"))
    asyncio.run(manner_flow.migrate_voice(ctx))


# ------------------------------------------------------------------ consumers read the one record

def test_every_profile_gets_the_same_manner_block_and_variant():
    voice = {"manner": _manner(), "voice_rules": [_rule("Пиши коротко и просто")]}
    blocks = {manner_block(voice, russian=True) for _ in ("a", "b", "c")}
    assert len(blocks) == 1 and "Пиши коротко и просто" in blocks.pop()
    assert letter_variant(voice) == "whole" and letter_variant({}) == "whole"
    assert manner_block({}, russian=True) == "" and manner_block(None, russian=True) == ""


def test_textgen_prompt_uses_each_profiles_samples_not_global_voice():
    db = _Db()
    person_voice.save(db, {"manner": _manner(), "samples": ["Глобальный образец не должен попасть в письмо."]})
    gen = TextGen("ollama", "m", "m", db=db)
    prompts = []
    cv = "Закрывал вакансии по бэкенду и дата-науке для продуктовых команд заказчиков."
    first = ["Первый образец профиля А, написанный кандидатом целиком и достаточно длинный для проверки.",
             "Второй образец профиля А, написанный кандидатом целиком и достаточно длинный для проверки."]
    second = ["Первый образец профиля Б, написанный кандидатом целиком и достаточно длинный для проверки.",
              "Второй образец профиля Б, написанный кандидатом целиком и достаточно длинный для проверки."]

    def fake(model, prompt, max_tokens, **kw):
        if "Это его голос" in prompt:
            prompts.append(prompt)
            return "Здравствуйте!\nЗакрывал вакансии по бэкенду.\nБуду рад созвониться."
        if "Проверь целое письмо" in prompt:
            return '{"ok": true, "issues": []}'
        return '{"language":"ru","tasks":[{"task":"Подбор","cv_lines":[1]}],"asks":[]}'

    gen._call = fake
    for samples in (first, second):
        gen.cover_letter("Нужен рекрутер, удалённо", Profile(letter_samples=samples), cfg=Config(), cv_texts=[cv])
    assert len(prompts) == 2
    assert all(sample in prompts[0] for sample in first) and not any(sample in prompts[0] for sample in second)
    assert all(sample in prompts[1] for sample in second) and not any(sample in prompts[1] for sample in first)
    assert all("Глобальный образец" not in prompt for prompt in prompts)
    assert TextGen("ollama", "m", "m")._voice() == {}


def test_gate_uses_person_manner_for_every_profile():
    db = _Db()
    ctx = SimpleNamespace(db=db, app=SimpleNamespace(cfg=Config(), profile=Profile(), profiles={"a": Profile(), "b": Profile()}))
    assert style_gate.style_missing(ctx) and not style_gate.has_manner(ctx)
    person_voice.save(db, {"manner": _manner()})
    assert not style_gate.style_missing(ctx)
    assert style_gate.has_manner(ctx)
    person_voice.save(db, {"manner": {"capitals": "x"}})                        # битая запись — не манера
    assert style_gate.style_missing(ctx)


# ------------------------------------------------------------------ #193 second pass

def test_single_mode_profile_is_migrated():
    ctx, sent = _ctx({})
    ctx.app.profile = SimpleNamespace(style={"manner": _manner(), "voice_rules": [_rule("Пиши коротко и просто")]})
    asyncio.run(manner_flow.migrate_voice(ctx))
    voice = person_voice.load(ctx.db)
    assert voice["manner"]["capitals"] == "lower" and len(voice["voice_rules"]) == 1 and not sent


def test_old_keys_kept_while_waiting_for_choice_then_retired():
    db = _Db()
    db.kv.update({"manner_samples:a": json.dumps(["s1", "s2"]), "voice_learn_cursor:a": "2026-11-16T09:00:00"})
    styles = {"a": {"manner": _manner("2026-11-10T00:00:00+00:00")},
              "b": {"manner": _manner("2026-11-16T00:00:00+00:00", capitals="upper")}}
    assert person_voice.migrate(db, styles)[0] == "conflict"
    assert "manner_samples:a" in db.kv and "voice_learn_cursor:a" in db.kv            # данные целы до выбора
    assert person_voice.migrate(db, styles, chosen=1)[0] == "done"                  # «a» (lower) — второй кандидат
    assert person_voice.load(db)["samples"] == ["s1", "s2"]
    assert db.kv[person_voice.CURSOR_KEY] == "2026-11-16T09:00:00" and not [k for k in db.kv if ":" in k]


def test_old_keys_retired_when_record_exists_or_nothing_to_move():
    db = _Db()
    person_voice.save(db, {"manner": _manner()})
    db.kv.update({"manner_samples:a": "[]", "voice_learn_cursor:a": "2026-11-16T09:00:00", "voice_learn_nomanner_told:a": "1"})
    assert person_voice.migrate(db, {"a": {}})[0] == "exists"
    assert db.kv[person_voice.CURSOR_KEY] == "2026-11-16T09:00:00" and not [k for k in db.kv if ":" in k]
    db2 = _Db()
    db2.kv["voice_learn_cursor:a"] = "2026-11-15T00:00:00"
    assert person_voice.migrate(db2, {"a": {}})[0] == "nothing"
    assert db2.kv == {person_voice.CURSOR_KEY: "2026-11-15T00:00:00"}


def test_chosen_out_of_range_changes_nothing():
    db = _Db()
    styles = {"a": {"manner": _manner()}, "b": {"manner": _manner(capitals="upper")}}
    for bad in (2, -1, 99):
        assert person_voice.migrate(db, styles, chosen=bad)[0] == "conflict" and not person_voice.exists(db)


def test_conflict_button_with_bad_tag_or_index_is_stale():
    ctx, sent = _ctx({"a": {"manner": _manner("2026-11-10T00:00:00+00:00")},
                      "b": {"manner": _manner("2026-11-16T00:00:00+00:00", capitals="upper")}})
    asyncio.run(manner_flow.migrate_voice(ctx))

    class Cb:
        def __init__(self, data):
            self.data, self.alerts = data, []
            self.message = SimpleNamespace(answer=None)

        async def answer(self, text=None, show_alert=False):
            self.alerts.append(text)

    good = [b.callback_data for row in sent[0][1].inline_keyboard for b in row][0]
    for data in ("omanner:cv:0:zzzzzz", "omanner:cv:9:" + good.rsplit(":", 1)[1], "omanner:cv:x:abc", "omanner:cv:",
                 "omanner:cv:1:" + good.rsplit(":", 1)[1]):                           # тег чужого кандидата
        cb = Cb(data)
        asyncio.run(manner_flow.on_callback(ctx, cb))
        assert cb.alerts == ["Кнопка устарела."] and not person_voice.exists(ctx.db)
