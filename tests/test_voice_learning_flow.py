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

    def edited_letter_rows(self):
        return self.rows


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
    ctx.db.set_meta(flow.DRAFT_KEY, "{}")
    _run(ctx)
    assert not calls
    ctx.db.delete_meta(flow.DRAFT_KEY)
    _run(ctx)
    assert calls == [(2, ["Старое правило про точки"])]


def test_crash_is_swallowed():
    ctx, _, _ = _ctx(_rows(2), [])

    def boom():
        raise RuntimeError("db")

    ctx.db.edited_letter_rows = boom
    _run(ctx)
