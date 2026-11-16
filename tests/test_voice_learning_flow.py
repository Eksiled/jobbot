"""#190 Ч3: фоновый разбор правок — порог, курсор, манера, сбой нейросети, экран подтверждения."""
import asyncio
from types import SimpleNamespace

from core import voice_learning as vl
from core import voice_rules as vr
from core.config import Config
from part_onboard import voice_learning_flow as lf
from part_onboard import voice_rules_flow as flow

RULE = "Убирай восклицательные знаки в конце"


class _Db:
    def __init__(self, rows):
        self.kv, self.rows = {}, rows

    def get_meta(self, key):
        return self.kv.get(key)

    def set_meta(self, key, value):
        self.kv[key] = value

    def delete_meta(self, key):
        self.kv.pop(key, None)

    def edited_letter_rows(self, profile_key=None, since=None):
        return [r for r in self.rows if (profile_key is None or r['profile_key'] == profile_key)
                and (not since or r['sent_at'] > since)]


def _rows(n, profile="p1"):
    return [{"profile_key": profile, "sent_at": f"2026-11-16T1{i}:00:00", "bot_draft": f"Здравствуйте {i}!",
             "final": f"привет {i})"} for i in range(n)]


def _ctx(rows, answers, style=None):
    sent, calls = [], []

    def learn(pairs, known, *, cfg):
        calls.append((len(pairs), list(known)))
        return answers.pop(0)

    async def send(text, parse_mode=None, reply_markup=None):
        sent.append((text, reply_markup))

    style = {"manner": {"x": 1}} if style is None else style
    ctx = SimpleNamespace(db=_Db(rows), notifier=SimpleNamespace(send=send),
                          textgen=SimpleNamespace(learn_voice_from_edits=learn),
                          app=SimpleNamespace(cfg=Config(), profiles={"p1": SimpleNamespace(style=style)}))
    return ctx, sent, calls


def _run(ctx):
    asyncio.run(lf.learn(ctx, "p1"))


def _with_manner(monkeypatch):
    monkeypatch.setattr(lf, "manner_from_style", lambda style: ("m", {}) if style.get("manner") else None)


def test_below_threshold_does_nothing(monkeypatch):
    _with_manner(monkeypatch)
    ctx, sent, calls = _ctx(_rows(1), [[RULE]])
    _run(ctx)
    assert not sent and not calls and vl.cursor_key("p1") not in ctx.db.kv


def test_proposal_screen_and_cursor(monkeypatch):
    _with_manner(monkeypatch)
    ctx, sent, calls = _ctx(_rows(2), [[RULE]])
    _run(ctx)
    assert calls == [(2, [])] and len(sent) == 1 and RULE in sent[0][0]
    assert ctx.db.kv[vl.cursor_key("p1")] == "2026-11-16T11:00:00"
    draft = flow.load_draft(ctx.db)
    assert draft["kind"] == vr.DRAFT_EDITS and draft["rules"] == [RULE]
    labels = [b.text for row in sent[0][1].inline_keyboard for b in row]
    assert "🔁 Переделать" not in labels and "❌ Не надо" in labels
    ctx.db.delete_meta(flow.DRAFT_KEY)
    _run(ctx)                                    # nothing new since the cursor
    assert len(sent) == 1 and len(calls) == 1


def test_llm_failure_keeps_pairs(monkeypatch):
    _with_manner(monkeypatch)
    ctx, sent, calls = _ctx(_rows(2), [None, [RULE]])
    _run(ctx)
    assert not sent and vl.cursor_key("p1") not in ctx.db.kv
    _run(ctx)                                    # retried with the same pairs
    assert len(calls) == 2 and len(sent) == 1


def test_nothing_systematic_moves_cursor_silently(monkeypatch):
    _with_manner(monkeypatch)
    ctx, sent, _ = _ctx(_rows(2), [[]])
    _run(ctx)
    assert not sent and vl.cursor_key("p1") in ctx.db.kv and ctx.db.get_meta(flow.DRAFT_KEY) is None


def test_no_manner_told_once_pairs_kept(monkeypatch):
    _with_manner(monkeypatch)
    ctx, sent, calls = _ctx(_rows(3), [[RULE]], style={})
    _run(ctx)
    _run(ctx)
    assert len(sent) == 1 and "Манера письма" in sent[0][0] and not calls
    assert vl.cursor_key("p1") not in ctx.db.kv


def test_known_rules_passed_and_pending_draft_defers(monkeypatch):
    _with_manner(monkeypatch)
    style = {"manner": {"x": 1}, "voice_rules": [{"text": "Старое правило про точки", "status": "rejected", "at": "x"}]}
    ctx, sent, calls = _ctx(_rows(2), [[RULE]], style=style)
    flow.save_draft(ctx.db, vr.new_draft("abc123", "p1", [RULE], vr.DRAFT_EDITS))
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


def test_expired_or_corrupt_draft_does_not_block(monkeypatch):
    _with_manner(monkeypatch)
    ctx, sent, calls = _ctx(_rows(2), [[RULE]])
    old = vr.new_draft("abc123", "p1", ["x" * 20], vr.DRAFT_EDITS, at="2020-01-01T00:00:00+00:00")
    flow.save_draft(ctx.db, old)
    _run(ctx)
    assert len(calls) == 1 and len(sent) == 1
    ctx2, _, calls2 = _ctx(_rows(2), [[RULE]])
    ctx2.db.set_meta(flow.DRAFT_KEY, "{}")
    _run(ctx2)
    assert len(calls2) == 1


def test_failed_screen_keeps_cursor_and_removes_draft(monkeypatch):
    _with_manner(monkeypatch)
    ctx, sent, calls = _ctx(_rows(2), [[RULE], [RULE]])
    ok_send = ctx.notifier.send

    async def broken(*a, **k):
        raise RuntimeError("net")

    ctx.notifier.send = broken
    _run(ctx)
    assert vl.cursor_key("p1") not in ctx.db.kv and ctx.db.get_meta(flow.DRAFT_KEY) is None
    ctx.notifier.send = ok_send
    _run(ctx)                                    # the same pairs are retried
    assert len(calls) == 2 and len(sent) == 1 and vl.cursor_key("p1") in ctx.db.kv


def test_no_manner_notice_not_marked_when_send_fails(monkeypatch):
    _with_manner(monkeypatch)
    ctx, sent, _ = _ctx(_rows(2), [], style={})

    async def broken(*a, **k):
        raise RuntimeError("net")

    ok_send = ctx.notifier.send
    ctx.notifier.send = broken
    _run(ctx)
    assert ctx.db.get_meta(lf.TOLD_KEY + "p1") is None
    ctx.notifier.send = ok_send
    _run(ctx)
    assert len(sent) == 1 and ctx.db.get_meta(lf.TOLD_KEY + "p1") == "1"


def test_samples_proposal_does_not_overwrite_live_edits_draft():
    ctx, _, _ = _ctx(_rows(2), [])
    flow.save_draft(ctx.db, vr.new_draft("abc123", "p1", [RULE], vr.DRAFT_EDITS))
    ctx.db.set_meta(flow.SAMPLES_KEY + "p1", '["привет) как дела", "ок) сделаю"]')
    ctx.app.cfg.resumes = [SimpleNamespace(key="p1")]
    ctx.textgen.extract_voice_rules = lambda *a, **k: [RULE]

    class Msg:
        sent = []

        async def answer(self, text, reply_markup=None):
            self.sent.append(text)

    msg = Msg()
    asyncio.run(flow.propose(ctx, msg, "p1"))
    assert flow.load_draft(ctx.db)["kind"] == vr.DRAFT_EDITS and "Сначала ответь" in msg.sent[0]
