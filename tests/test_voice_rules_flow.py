"""#190 Ч2: кнопочный флоу правил голоса — предложение, переключатели, сохранение, переделать, меню."""
import asyncio
from types import SimpleNamespace

from core import person_voice
from core.config import Config
from part_onboard import voice_rules_flow as flow

RULES = ["Начинай сообщение сразу с сути, без вступлений", "Избегай вводных слов вроде «кстати»",
         "Предпочитай глаголы действия отглагольным существительным"]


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


MANNER = {"capitals": "lower", "emoji": "none", "paren_smiley": True, "length": "short", "address": "vy",
          "informality": "light", "gender": None, "stats": {}}


def _ctx(*, answers=None, voice=None):
    calls, seen_voice = [], []
    voice = {"manner": MANNER, "samples": ["привет) как дела", "ок) сделаю"]} if voice is None else voice

    def extract(samples, known, *, cfg, voice=None):
        calls.append(list(known))
        seen_voice.append(voice)
        return answers.pop(0)

    ctx = SimpleNamespace(
        db=_Db(), textgen=SimpleNamespace(extract_voice_rules=extract) if answers is not None else None,
        app=SimpleNamespace(cfg=SimpleNamespace(letters=Config().letters)))
    if voice:
        person_voice.save(ctx.db, voice)
    ctx.seen_voice = seen_voice
    return ctx, calls


def _rules(ctx):
    return [(r["text"], r["status"]) for r in person_voice.load(ctx.db).get("voice_rules", [])]


def _run(coro):
    return asyncio.run(coro)


def test_propose_shows_screen_and_stores_draft():
    ctx, _ = _ctx(answers=[RULES])
    msg = _Msg()
    _run(flow.propose(ctx, msg))
    draft = flow.load_draft(ctx.db)
    assert ctx.seen_voice[0]["manner"] == MANNER          # #252: извлечение видит параметры манеры
    assert draft["rules"] == RULES and draft["off"] == []
    assert RULES[0] in msg.sent[-1]
    buttons = [b for row in msg.markups[-1].inline_keyboard for b in row]
    labels = [b.text for b in buttons]
    assert labels[:3] == ["✅ 1", "✅ 2", "✅ 3"] and "💾 Сохранить выбранные" in labels and "🔁 Переделать" in labels
    assert all(len(b.callback_data.encode()) <= 64 for b in buttons)


def test_llm_failure_offers_retry_not_empty():
    ctx, _ = _ctx(answers=[None])
    msg = _Msg()
    _run(flow.propose(ctx, msg))
    assert "Попробуем ещё раз" in msg.sent[-1] and _rules(ctx) == [] and flow.load_draft(ctx.db) is None
    assert [b.text for b in msg.markups[-1].inline_keyboard[0]] == ["🔁 Повторить", "Позже"]


def test_nothing_new_and_no_samples_and_no_llm():
    ctx, _ = _ctx(answers=[[]])
    msg = _Msg()
    _run(flow.propose(ctx, msg))
    assert "Новых подходящих правил не нашёл" in msg.sent[-1] and flow.load_draft(ctx.db) is None
    ctx.db.delete_meta(person_voice.KEY)
    _run(flow.propose(ctx, msg))
    assert "Нет сохранённых образцов" in msg.sent[-1]
    ctx2, _ = _ctx()
    _run(flow.propose(ctx2, msg))
    assert "недоступна" in msg.sent[-1]


def test_toggle_then_save_stores_statuses():
    ctx, _ = _ctx(answers=[RULES])
    _run(flow.propose(ctx, _Msg()))
    run = flow.load_draft(ctx.db)["run"]
    _run(flow.on_callback(ctx, _Cb(f"ovr:t:{run}:1")))
    assert flow.load_draft(ctx.db)["off"] == [1]
    cb = _Cb(f"ovr:save:{run}")
    _run(flow.on_callback(ctx, cb))
    voice = person_voice.load(ctx.db)
    assert voice["manner"] == MANNER and voice["samples"]                          # манера и образцы целы
    assert _rules(ctx) == [(RULES[0], "confirmed"), (RULES[1], "rejected"), (RULES[2], "confirmed")]
    assert all(r["at"] for r in voice["voice_rules"])
    assert flow.load_draft(ctx.db) is None and "2 из 3" in cb.message.sent[-1] and "всех профилей" in cb.message.sent[-1]


def test_no_rejects_all():
    ctx, _ = _ctx(answers=[RULES])
    _run(flow.propose(ctx, _Msg()))
    _run(flow.on_callback(ctx, _Cb(f"ovr:no:{flow.load_draft(ctx.db)['run']}")))
    assert {status for _, status in _rules(ctx)} == {"rejected"}


def test_save_failure_keeps_draft(monkeypatch):
    ctx, _ = _ctx(answers=[RULES])
    _run(flow.propose(ctx, _Msg()))

    def boom(*a):
        raise OSError("disk")
    monkeypatch.setattr(person_voice, "save", boom)
    cb = _Cb(f"ovr:save:{flow.load_draft(ctx.db)['run']}")
    _run(flow.on_callback(ctx, cb))
    assert flow.load_draft(ctx.db) is not None and "Не удалось" in cb.alerts[-1]


def test_redo_excludes_shown_rules_and_known():
    other = ["Называй вещи прямо, без эвфемизмов", "Ставь главное слово в начало фразы", "Связывай мысли союзом «и»"]
    voice = {"manner": MANNER, "samples": ["привет) как дела", "ок) сделаю"],
             "voice_rules": [{"text": "Старое отклонённое правило", "status": "rejected", "at": "t"}]}
    ctx, calls = _ctx(answers=[RULES, other], voice=voice)
    _run(flow.propose(ctx, _Msg()))
    run = flow.load_draft(ctx.db)["run"]
    _run(flow.on_callback(ctx, _Cb(f"ovr:redo:{run}")))
    assert calls[0] == ["Старое отклонённое правило"]
    assert calls[1] == ["Старое отклонённое правило", *RULES]
    assert flow.load_draft(ctx.db)["rules"] == other


def test_stale_buttons():
    ctx, _ = _ctx(answers=[RULES])
    for data in ("ovr:save:zzz", "ovr:t:zzz:0"):
        cb = _Cb(data)
        _run(flow.on_callback(ctx, cb))
        assert cb.alerts == ["Кнопка устарела."]
    _run(flow.propose(ctx, _Msg()))
    run = flow.load_draft(ctx.db)["run"]
    cb = _Cb(f"ovr:t:{run}:9")
    _run(flow.on_callback(ctx, cb))
    assert cb.alerts == ["Кнопка устарела."] and _rules(ctx) == []


def test_menu_shows_current_without_profile_choice_and_removes_rule():
    voice = {"manner": MANNER, "samples": ["a b c d e", "f g h i j"],
             "voice_rules": [{"text": RULES[0], "status": "confirmed", "at": "t"},
                             {"text": RULES[1], "status": "confirmed", "at": "t"},
                             {"text": RULES[2], "status": "rejected", "at": "t"}]}
    ctx, _ = _ctx(answers=[], voice=voice)
    cb = _Cb("ovr:menu")
    _run(flow.on_callback(ctx, cb))                       # сразу текущие правила, без выбора профиля
    assert RULES[0] in cb.message.sent[-1] and RULES[2] not in cb.message.sent[-1]
    labels = [b.text for row in cb.message.markups[-1].inline_keyboard for b in row]
    assert labels == ["🗑 1", "🗑 2", "🔁 Выделить заново", "⬅ К манере письма"]
    rm = _Cb(f"ovr:rm:{flow._tag(RULES[0])}")
    _run(flow.on_callback(ctx, rm))
    assert _rules(ctx)[0] == (RULES[0], "rejected")
    assert RULES[0] not in rm.message.sent[-1] and RULES[1] in rm.message.sent[-1]
    again = _Cb(f"ovr:rm:{flow._tag(RULES[0])}")                # та же кнопка второй раз — правила уже нет
    _run(flow.on_callback(ctx, again))
    assert "устарела" in again.message.sent[-1]
    other = _Cb(f"ovr:rm:{flow._tag(RULES[1])}")                # соседняя кнопка по-прежнему бьёт в своё правило
    _run(flow.on_callback(ctx, other))
    assert [status for _, status in _rules(ctx)][:2] == ["rejected", "rejected"]
    assert person_voice.load(ctx.db)["manner"] == MANNER


def test_menu_again_runs_extraction():
    ctx, calls = _ctx(answers=[RULES])
    _run(flow.on_callback(ctx, _Cb("ovr:again")))
    assert calls == [[]] and flow.load_draft(ctx.db)["rules"] == RULES


def test_corrupt_draft_ignored():
    ctx, _ = _ctx(answers=[])
    ctx.db.set_meta(flow.DRAFT_KEY, "{broken")
    assert flow.load_draft(ctx.db) is None
