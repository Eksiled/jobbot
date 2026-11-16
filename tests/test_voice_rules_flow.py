"""#190 Ч2: кнопочный флоу правил голоса — предложение, переключатели, сохранение, переделать, меню."""
import asyncio
import json
from types import SimpleNamespace

from core.config import Config
from part_onboard import voice_rules_flow as flow

RULES = ["Заканчивай фразу скобкой вместо точки", "Пиши короткими фразами без вводных слов",
         "Обращайся на «ты», без официальных оборотов"]


class _Db:
    def __init__(self):
        self.kv = {}

    def get_meta(self, key):
        return self.kv.get(key)

    def set_meta(self, key, value):
        self.kv[key] = value

    def delete_meta(self, key):
        self.kv.pop(key, None)


class _Msg:
    def __init__(self):
        self.sent, self.markups = [], []

    async def answer(self, text, reply_markup=None):
        self.sent.append(text)
        self.markups.append(reply_markup)

    async def edit_reply_markup(self, reply_markup=None):
        self.markups.append(reply_markup)


class _Cb:
    def __init__(self, data):
        self.data, self.message, self.alerts = data, _Msg(), []

    async def answer(self, text=None, show_alert=False):
        self.alerts.append(text)


def _ctx(monkeypatch, *, answers=None, style=None, keys=("p1",)):
    saved = []
    style = {"manner": {"x": 1}} if style is None else style
    calls = []

    def extract(samples, known, *, cfg):
        calls.append(list(known))
        return answers.pop(0)

    ctx = SimpleNamespace(
        db=_Db(), textgen=SimpleNamespace(extract_voice_rules=extract) if answers is not None else None,
        app=SimpleNamespace(cfg=SimpleNamespace(resumes=[SimpleNamespace(key=k) for k in keys], letters=Config().letters),
                            profiles={"p1": SimpleNamespace(style=style)}))
    ctx.db.set_meta(flow.SAMPLES_KEY + "p1", json.dumps(["привет) как дела", "ок) сделаю"]))

    import part_onboard

    def write(c, binding, changes):
        saved.append(changes["style"])
        ctx.app.profiles["p1"] = SimpleNamespace(style=changes["style"])     # как перечитывание профилей

    monkeypatch.setattr(part_onboard, "update_profile_yaml", write)
    return ctx, saved, calls


def _run(coro):
    return asyncio.run(coro)


def test_propose_shows_screen_and_stores_draft(monkeypatch):
    ctx, _, _ = _ctx(monkeypatch, answers=[RULES])
    msg = _Msg()
    _run(flow.propose(ctx, msg, "p1"))
    draft = flow.load_draft(ctx.db)
    assert draft["rules"] == RULES and draft["off"] == []
    assert RULES[0] in msg.sent[-1]
    buttons = [b for row in msg.markups[-1].inline_keyboard for b in row]
    labels = [b.text for b in buttons]
    assert labels[:3] == ["✅ 1", "✅ 2", "✅ 3"] and "💾 Сохранить выбранные" in labels and "🔁 Переделать" in labels
    assert all(len(b.callback_data.encode()) <= 64 for b in buttons)


def test_llm_failure_offers_retry_not_empty(monkeypatch):
    ctx, saved, _ = _ctx(monkeypatch, answers=[None])
    msg = _Msg()
    _run(flow.propose(ctx, msg, "p1"))
    assert "Попробуем ещё раз" in msg.sent[-1] and saved == [] and flow.load_draft(ctx.db) is None
    assert [b.text for b in msg.markups[-1].inline_keyboard[0]] == ["🔁 Повторить", "Позже"]


def test_nothing_new_and_no_samples_and_no_llm(monkeypatch):
    ctx, _, _ = _ctx(monkeypatch, answers=[[]])
    msg = _Msg()
    _run(flow.propose(ctx, msg, "p1"))
    assert "Новых черт не нашёл" in msg.sent[-1] and flow.load_draft(ctx.db) is None
    ctx.db.delete_meta(flow.SAMPLES_KEY + "p1")
    _run(flow.propose(ctx, msg, "p1"))
    assert "Нет сохранённых образцов" in msg.sent[-1]
    ctx2, _, _ = _ctx(monkeypatch)
    _run(flow.propose(ctx2, msg, "p1"))
    assert "недоступна" in msg.sent[-1]


def test_toggle_then_save_stores_statuses(monkeypatch):
    ctx, saved, _ = _ctx(monkeypatch, answers=[RULES], style={"manner": {"x": 1}, "tone": {"t": 1}})
    _run(flow.propose(ctx, _Msg(), "p1"))
    run = flow.load_draft(ctx.db)["run"]
    _run(flow.on_callback(ctx, _Cb(f"ovr:t:{run}:1")))
    assert flow.load_draft(ctx.db)["off"] == [1]
    cb = _Cb(f"ovr:save:{run}")
    _run(flow.on_callback(ctx, cb))
    style = saved[0]
    assert style["tone"] == {"t": 1} and style["manner"] == {"x": 1}                  # прежние поля стиля целы
    assert [(r["text"], r["status"]) for r in style["voice_rules"]] == [
        (RULES[0], "confirmed"), (RULES[1], "rejected"), (RULES[2], "confirmed")]
    assert all(r["at"] for r in style["voice_rules"])
    assert flow.load_draft(ctx.db) is None and "2 из 3" in cb.message.sent[-1]


def test_no_rejects_all(monkeypatch):
    ctx, saved, _ = _ctx(monkeypatch, answers=[RULES])
    _run(flow.propose(ctx, _Msg(), "p1"))
    _run(flow.on_callback(ctx, _Cb(f"ovr:no:{flow.load_draft(ctx.db)['run']}")))
    assert {r["status"] for r in saved[0]["voice_rules"]} == {"rejected"}


def test_save_failure_keeps_draft(monkeypatch):
    ctx, _, _ = _ctx(monkeypatch, answers=[RULES])
    _run(flow.propose(ctx, _Msg(), "p1"))
    import part_onboard

    def boom(*a):
        raise OSError("disk")
    monkeypatch.setattr(part_onboard, "update_profile_yaml", boom)
    cb = _Cb(f"ovr:save:{flow.load_draft(ctx.db)['run']}")
    _run(flow.on_callback(ctx, cb))
    assert flow.load_draft(ctx.db) is not None and "Не удалось" in cb.alerts[-1]


def test_unloaded_profile_does_not_wipe_style(monkeypatch):
    ctx, saved, _ = _ctx(monkeypatch, answers=[RULES])
    _run(flow.propose(ctx, _Msg(), "p1"))
    ctx.app.profiles = {}
    cb = _Cb(f"ovr:save:{flow.load_draft(ctx.db)['run']}")
    _run(flow.on_callback(ctx, cb))
    assert saved == [] and flow.load_draft(ctx.db) is not None


def test_redo_excludes_shown_rules_and_known(monkeypatch):
    other = ["Не используй эмодзи вообще", "Начинай фразы с маленькой буквы", "Избегай восклицательных знаков"]
    style = {"manner": {"x": 1}, "voice_rules": [{"text": "Старое отклонённое правило", "status": "rejected", "at": "t"}]}
    ctx, _, calls = _ctx(monkeypatch, answers=[RULES, other], style=style)
    _run(flow.propose(ctx, _Msg(), "p1"))
    run = flow.load_draft(ctx.db)["run"]
    _run(flow.on_callback(ctx, _Cb(f"ovr:redo:{run}")))
    assert calls[0] == ["Старое отклонённое правило"]
    assert calls[1] == ["Старое отклонённое правило", *RULES]
    assert flow.load_draft(ctx.db)["rules"] == other


def test_stale_buttons(monkeypatch):
    ctx, saved, _ = _ctx(monkeypatch, answers=[RULES])
    for data in ("ovr:save:zzz", "ovr:t:zzz:0"):
        cb = _Cb(data)
        _run(flow.on_callback(ctx, cb))
        assert cb.alerts == ["Кнопка устарела."]
    _run(flow.propose(ctx, _Msg(), "p1"))
    run = flow.load_draft(ctx.db)["run"]
    cb = _Cb(f"ovr:t:{run}:9")
    _run(flow.on_callback(ctx, cb))
    assert cb.alerts == ["Кнопка устарела."] and saved == []


def test_menu_shows_current_and_removes_rule(monkeypatch):
    style = {"manner": {"x": 1}, "voice_rules": [{"text": RULES[0], "status": "confirmed", "at": "t"},
                                                 {"text": RULES[1], "status": "confirmed", "at": "t"},
                                                 {"text": RULES[2], "status": "rejected", "at": "t"}]}
    ctx, saved, _ = _ctx(monkeypatch, answers=[], style=style)
    cb = _Cb("ovr:menu")
    _run(flow.on_callback(ctx, cb))                       # один профиль — сразу текущие правила
    assert RULES[0] in cb.message.sent[-1] and RULES[2] not in cb.message.sent[-1]
    labels = [b.text for row in cb.message.markups[-1].inline_keyboard for b in row]
    assert labels == ["🗑 1", "🗑 2", "🔁 Выделить заново"]
    rm = _Cb(f"ovr:rm:p1:{flow._tag(RULES[0])}")
    _run(flow.on_callback(ctx, rm))
    assert [(r["text"], r["status"]) for r in saved[0]["voice_rules"]][0] == (RULES[0], "rejected")
    assert RULES[0] not in rm.message.sent[-1] and RULES[1] in rm.message.sent[-1]
    again = _Cb(f"ovr:rm:p1:{flow._tag(RULES[0])}")             # та же кнопка второй раз — правила уже нет
    _run(flow.on_callback(ctx, again))
    assert "устарела" in again.message.sent[-1] and len(saved) == 1
    other = _Cb(f"ovr:rm:p1:{flow._tag(RULES[1])}")             # соседняя кнопка по-прежнему бьёт в своё правило
    _run(flow.on_callback(ctx, other))
    assert [r["status"] for r in saved[-1]["voice_rules"]][:2] == ["rejected", "rejected"]


def test_menu_with_many_profiles_asks_which(monkeypatch):
    ctx, _, _ = _ctx(monkeypatch, answers=[], keys=("p1", "p2"))
    cb = _Cb("ovr:menu")
    _run(flow.on_callback(ctx, cb))
    data = [b.callback_data for row in cb.message.markups[-1].inline_keyboard for b in row]
    assert data == ["ovr:pick:p1", "ovr:pick:p2"]


def test_menu_again_runs_extraction(monkeypatch):
    ctx, _, calls = _ctx(monkeypatch, answers=[RULES])
    _run(flow.on_callback(ctx, _Cb("ovr:again:p1")))
    assert calls == [[]] and flow.load_draft(ctx.db)["rules"] == RULES


def test_corrupt_draft_ignored(monkeypatch):
    ctx, _, _ = _ctx(monkeypatch, answers=[])
    ctx.db.set_meta(flow.DRAFT_KEY, "{broken")
    assert flow.load_draft(ctx.db) is None
