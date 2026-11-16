"""#190 Ч3 / #193: фоновый разбор правок со всех профилей вместе — порог, общий курсор, манера, сбой нейросети, экран."""
import asyncio
import json
from types import SimpleNamespace

from core import person_voice
from core import voice_rules as vr
from core.config import Config
from part_onboard import voice_learning_flow as lf
from part_onboard import voice_rules_flow as flow

RULE = "Убирай восклицательные знаки в конце"
MANNER = {"capitals": "lower", "emoji": "none", "paren_smiley": True, "length": "short", "address": "vy",
          "informality": "light", "gender": None, "stats": {}}
CURSOR = person_voice.CURSOR_KEY


class _Db:
    def __init__(self, rows):
        self.kv, self.rows = {}, rows

    def get_meta(self, key):
        return self.kv.get(key)

    def set_meta(self, key, value):
        self.kv[key] = value

    def delete_meta(self, key):
        self.kv.pop(key, None)

    def edited_letter_rows(self, since=None):         # #193: pairs of all profiles come together
        return [r for r in self.rows if (not since or r['sent_at'] > since)]


def _rows(n, profile="p1"):
    return [{"profile_key": profile, "sent_at": f"2026-11-16T1{i}:00:00", "bot_draft": f"Здравствуйте {i}!",
             "final": f"привет {i})"} for i in range(n)]


def _ctx(rows, answers, voice=None):
    sent, calls = [], []

    def learn(pairs, known, *, cfg):
        calls.append((len(pairs), list(known)))
        return answers.pop(0)

    async def send(text, parse_mode=None, reply_markup=None):
        sent.append((text, reply_markup))

    voice = {"manner": MANNER} if voice is None else voice
    ctx = SimpleNamespace(db=_Db(rows), notifier=SimpleNamespace(send=send),
                          textgen=SimpleNamespace(learn_voice_from_edits=learn),
                          app=SimpleNamespace(cfg=Config(), profiles={"p1": SimpleNamespace(voice={})}))
    if voice:
        person_voice.save(ctx.db, voice)
    return ctx, sent, calls


def _run(ctx):
    asyncio.run(lf.learn(ctx, "p1"))


def test_below_threshold_does_nothing():
    ctx, sent, calls = _ctx(_rows(1), [[RULE]])
    _run(ctx)
    assert not sent and not calls and CURSOR not in ctx.db.kv


def test_proposal_screen_and_cursor():
    ctx, sent, calls = _ctx(_rows(2), [[RULE]])
    _run(ctx)
    assert calls == [(2, [])] and len(sent) == 1 and RULE in sent[0][0]
    assert ctx.db.kv[CURSOR] == "2026-11-16T11:00:00"
    draft = flow.load_draft(ctx.db)
    assert draft["kind"] == vr.DRAFT_EDITS and draft["rules"] == [RULE]
    labels = [b.text for row in sent[0][1].inline_keyboard for b in row]
    assert "🔁 Переделать" not in labels and "❌ Не надо" in labels
    ctx.db.delete_meta(flow.DRAFT_KEY)
    _run(ctx)                                    # nothing new since the cursor
    assert len(sent) == 1 and len(calls) == 1


def test_llm_failure_keeps_pairs():
    ctx, sent, calls = _ctx(_rows(2), [None, [RULE]])
    _run(ctx)
    assert not sent and CURSOR not in ctx.db.kv
    _run(ctx)                                    # retried with the same pairs
    assert len(calls) == 2 and len(sent) == 1


def test_nothing_systematic_moves_cursor_silently():
    ctx, sent, _ = _ctx(_rows(2), [[]])
    _run(ctx)
    assert not sent and CURSOR in ctx.db.kv and ctx.db.get_meta(flow.DRAFT_KEY) is None


def test_no_manner_told_once_pairs_kept():
    ctx, sent, calls = _ctx(_rows(3), [[RULE]], voice={})
    _run(ctx)
    _run(ctx)
    assert len(sent) == 1 and "Манера письма" in sent[0][0] and not calls
    assert CURSOR not in ctx.db.kv


def test_known_rules_passed_and_pending_draft_defers():
    voice = {"manner": MANNER, "voice_rules": [{"text": "Старое правило про точки", "status": "rejected", "at": "x"}]}
    ctx, sent, calls = _ctx(_rows(2), [[RULE]], voice=voice)
    flow.save_draft(ctx.db, vr.new_draft("abc123", [RULE], vr.DRAFT_EDITS))
    _run(ctx)
    assert not calls and ctx.db.get_meta(flow.DRAFT_KEY) is not None
    ctx.db.delete_meta(flow.DRAFT_KEY)
    _run(ctx)
    assert calls == [(2, ["Старое правило про точки"])]


def test_crash_is_swallowed():
    ctx, _, _ = _ctx(_rows(2), [])

    def boom():
        raise RuntimeError("db")

    ctx.db.edited_letter_rows = lambda *a: boom()
    _run(ctx)


def test_expired_or_corrupt_draft_does_not_block():
    ctx, sent, calls = _ctx(_rows(2), [[RULE]])
    old = vr.new_draft("abc123", ["x" * 20], vr.DRAFT_EDITS, at="2020-01-01T00:00:00+00:00")
    flow.save_draft(ctx.db, old)
    _run(ctx)
    assert len(calls) == 1 and len(sent) == 1
    ctx2, _, calls2 = _ctx(_rows(2), [[RULE]])
    ctx2.db.set_meta(flow.DRAFT_KEY, "{}")
    _run(ctx2)
    assert len(calls2) == 1


def test_failed_screen_keeps_cursor_and_removes_draft():
    ctx, sent, calls = _ctx(_rows(2), [[RULE], [RULE]])
    ok_send = ctx.notifier.send

    async def broken(*a, **k):
        raise RuntimeError("net")

    ctx.notifier.send = broken
    _run(ctx)
    assert CURSOR not in ctx.db.kv and ctx.db.get_meta(flow.DRAFT_KEY) is None
    ctx.notifier.send = ok_send
    _run(ctx)                                    # the same pairs are retried
    assert len(calls) == 2 and len(sent) == 1 and CURSOR in ctx.db.kv


def test_no_manner_notice_not_marked_when_send_fails():
    ctx, sent, _ = _ctx(_rows(2), [], voice={})

    async def broken(*a, **k):
        raise RuntimeError("net")

    ok_send = ctx.notifier.send
    ctx.notifier.send = broken
    _run(ctx)
    assert ctx.db.get_meta(person_voice.TOLD_KEY) is None
    ctx.notifier.send = ok_send
    _run(ctx)
    assert len(sent) == 1 and ctx.db.get_meta(person_voice.TOLD_KEY) == "1"


def test_samples_proposal_does_not_overwrite_live_edits_draft():
    ctx, _, _ = _ctx(_rows(2), [], voice={"manner": MANNER, "samples": ["привет) как дела", "ок) сделаю"]})
    flow.save_draft(ctx.db, vr.new_draft("abc123", [RULE], vr.DRAFT_EDITS))
    ctx.textgen.extract_voice_rules = lambda *a, **k: [RULE]

    class Msg:
        sent = []

        async def answer(self, text, reply_markup=None):
            self.sent.append(text)

    msg = Msg()
    asyncio.run(flow.propose(ctx, msg))
    assert flow.load_draft(ctx.db)["kind"] == vr.DRAFT_EDITS and "Сначала ответь" in msg.sent[0]


def test_pairs_of_all_profiles_are_pooled_with_one_cursor():
    rows = _rows(1, "p1") + [{"profile_key": "p2", "sent_at": "2026-11-16T15:00:00", "bot_draft": "Добрый день!",
                              "final": "привет)"}]
    ctx, sent, calls = _ctx(rows, [[RULE]])
    _run(ctx)                                    # one edited letter per profile = 2 together
    assert calls == [(2, [])] and len(sent) == 1
    assert ctx.db.kv[CURSOR] == "2026-11-16T15:00:00"
    assert not [k for k in ctx.db.kv if k.startswith("voice_learn_cursor:")]


def test_letter_without_profile_is_not_a_trigger():
    ctx, sent, calls = _ctx(_rows(3), [[RULE]])
    asyncio.run(lf.learn(ctx, ""))
    assert not sent and not calls


def test_broken_voice_record_is_not_a_manner():
    ctx, sent, calls = _ctx(_rows(2), [[RULE]], voice={})
    ctx.db.set_meta(person_voice.KEY, json.dumps({"version": 1, "manner": {"capitals": "x"}}))
    _run(ctx)
    assert not calls and "Манера письма" in sent[0][0]
