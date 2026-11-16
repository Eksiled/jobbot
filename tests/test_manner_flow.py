import asyncio
from types import SimpleNamespace

from core.letter_manner import QUESTIONS
from part_onboard import manner_flow as flow
from part_onboard import manner_state as state

ANSWER_VALUES = {q.id: q.options[0][0] for q in QUESTIONS}


def _full(draft):
    for q in QUESTIONS:
        draft = state.answer(draft, q.id, ANSWER_VALUES[q.id])
    return draft


def test_progression_and_done():
    draft = state.new_draft("p1", 2)
    assert state.step(draft) == "question" and state.current_question(draft) is QUESTIONS[0]
    draft = _full(draft)
    assert state.step(draft) == "sample" and state.current_question(draft) is None
    draft = state.accept_sample(state.accept_sample(draft, "a"), "b")
    assert state.step(draft) == "done"
    assert state.accept_sample(draft, "c") == draft
    assert state.check_draft(draft) == draft


def test_answer_rejects_stale_and_bad_values():
    draft = state.new_draft("p1", 1)
    assert state.answer(draft, QUESTIONS[1].id, QUESTIONS[1].options[0][0]) is None
    assert state.answer(draft, QUESTIONS[0].id, "nope") is None
    assert state.answer(_full(draft), QUESTIONS[0].id, QUESTIONS[0].options[0][0]) is None


def test_back_pops_sample_then_answer():
    draft = state.accept_sample(_full(state.new_draft("p1", 2)), "a")
    draft = state.back(draft)
    assert draft["samples"] == [] and len(draft["answers"]) == len(QUESTIONS)
    draft = state.back(draft)
    assert len(draft["answers"]) == len(QUESTIONS) - 1 and state.current_question(draft) is QUESTIONS[-1]
    assert state.back(state.new_draft("p1", 1)) is None


def test_check_draft_rejects_corrupt():
    good = state.new_draft("p1", 1)
    assert state.check_draft(good) == good
    for bad in (None, {}, {**good, "version": 99}, {**good, "run": "XYZ"}, {**good, "profile_key": ""},
                {**good, "answers": {QUESTIONS[1].id: QUESTIONS[1].options[0][0]}},
                {**good, "answers": {QUESTIONS[0].id: "nope"}},
                {**good, "samples": ["x"]}, {**_full(good), "samples": ["a", "b"]}):
        assert state.check_draft(bad) is None


def test_question_markup_callbacks_fit_and_navigation():
    draft = state.new_draft("p1", 1)
    rows = flow.question_markup(draft).inline_keyboard
    assert [b.text for b in rows[-1]] == ["✖ Отмена"]
    for row in rows:
        for button in row:
            assert len(button.callback_data.encode()) <= 64
    draft = state.answer(draft, QUESTIONS[0].id, QUESTIONS[0].options[0][0])
    assert [b.text for b in flow.question_markup(draft).inline_keyboard[-1]] == ["⬅ Назад", "✖ Отмена"]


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
    def __init__(self, text=None):
        self.text = text
        self.sent = []

    async def answer(self, text, reply_markup=None):
        self.sent.append(text)


LETTERS = SimpleNamespace(manner_samples=2, manner_min_chars=60, manner_min_words=10, manner_ai_min_flags=2,
                          manner_perfect_min_chars=200, manner_perfect_min_words=40, bureaucratese=["в рамках"])


def _ctx(monkeypatch):
    saved = {}
    ctx = SimpleNamespace(db=_Db(), app=SimpleNamespace(
        cfg=SimpleNamespace(resumes=[SimpleNamespace(key="p1", title="P")], letters=LETTERS,
                            voice=SimpleNamespace(sample_limits=lambda: __import__("core.voice", fromlist=["x"]).SampleLimits(
                                3000, 0.5, 0.85, 200, 30))),
        profiles={"p1": SimpleNamespace(style={"tone": {"x": 1}})}, root="."))
    import part_onboard
    monkeypatch.setattr(part_onboard, "update_profile_yaml", lambda c, b, changes: saved.update(changes))
    monkeypatch.setattr(flow.form_flow, "is_busy", lambda c: False)
    return ctx, saved


SAMPLE_1 = "привет) глянул вашу вакансию вчера вечером, вроде подходит по задачам. я сделал похожее в прошлой компании"
SAMPLE_2 = "добрый день, по поводу найма: я закрыл пять позиций за квартал, процесс простой, могу рассказать подробнее"


def test_message_flow_rejects_ai_text_then_saves_manner(monkeypatch):
    ctx, saved = _ctx(monkeypatch)
    draft = _full(state.new_draft("p1", 2))
    flow.save_draft(ctx.db, draft)
    ai = _Msg("Я — не просто рекрутер, а партнёр бизнеса. Меня зовут Иван, и я хочу рассказать о своём опыте работы.")
    asyncio.run(flow.on_message(ctx, ai))
    assert "нейросетью" in ai.sent[0] and flow.load_draft(ctx.db)["samples"] == []
    short = _Msg("коротко")
    asyncio.run(flow.on_message(ctx, short))
    assert flow.load_draft(ctx.db)["samples"] == []
    first = _Msg(SAMPLE_1)
    asyncio.run(flow.on_message(ctx, first))
    assert flow.load_draft(ctx.db)["samples"] == [SAMPLE_1] and "2 из 2" in first.sent[0]
    last = _Msg(SAMPLE_2)
    asyncio.run(flow.on_message(ctx, last))
    manner = saved["style"]["manner"]
    assert saved["style"]["tone"] == {"x": 1}                      # прежние поля стиля сохранены
    assert manner["gender"] == "male" and manner["capitals"] == "upper" and "stats" in manner
    assert ctx.db.get_meta(flow.DRAFT_KEY) is None
    assert ctx.db.get_meta(flow.SAMPLES_KEY + "p1")
    assert "мужской" in last.sent[0]


def test_callbacks_stale_back_cancel(monkeypatch):
    ctx, _ = _ctx(monkeypatch)
    draft = state.new_draft("p1", 1)
    flow.save_draft(ctx.db, draft)

    class Cb:
        def __init__(self, data):
            self.data, self.message, self.alerts = data, _Msg(), []

        async def answer(self, text=None, show_alert=False):
            self.alerts.append(text)

    q = QUESTIONS[0]
    stale = Cb(f"{flow.PREFIX}a:deadbeef:{q.id}:{q.options[0][0]}")
    asyncio.run(flow.on_callback(ctx, stale))
    assert stale.alerts == ["Кнопка устарела."]
    ok = Cb(f"{flow.PREFIX}a:{draft['run']}:{q.id}:{q.options[0][0]}")
    asyncio.run(flow.on_callback(ctx, ok))
    assert len(flow.load_draft(ctx.db)["answers"]) == 1 and ok.message.sent
    back = Cb(f"{flow.PREFIX}back:{draft['run']}")
    asyncio.run(flow.on_callback(ctx, back))
    assert flow.load_draft(ctx.db)["answers"] == {}
    again = Cb(f"{flow.PREFIX}back:{draft['run']}")
    asyncio.run(flow.on_callback(ctx, again))
    assert again.alerts == ["Это первый шаг."]
    cancel = Cb(f"{flow.PREFIX}cancel:{draft['run']}")
    asyncio.run(flow.on_callback(ctx, cancel))
    assert ctx.db.get_meta(flow.DRAFT_KEY) is None


def test_corrupt_draft_is_ignored(monkeypatch):
    ctx, _ = _ctx(monkeypatch)
    ctx.db.set_meta(flow.DRAFT_KEY, "{broken")
    assert flow.load_draft(ctx.db) is None
    assert flow._wants_message(ctx) is False


def test_unloaded_profile_does_not_wipe_style(monkeypatch):
    ctx, saved = _ctx(monkeypatch)
    ctx.app.profiles = {}
    draft = state.accept_sample(_full(state.new_draft("p1", 2)), SAMPLE_1)
    flow.save_draft(ctx.db, draft)
    msg = _Msg(SAMPLE_2)
    asyncio.run(flow.on_message(ctx, msg))
    assert saved == {} and "Не удалось записать" in msg.sent[0]
    assert flow.load_draft(ctx.db) is not None


def test_single_ai_flag_is_accepted(monkeypatch):
    ctx, _ = _ctx(monkeypatch)
    flow.save_draft(ctx.db, _full(state.new_draft("p1", 2)))
    msg = _Msg("не знаю, а вы как думаете? вчера глянул вакансию вечером, вроде подходит по задачам и по деньгам")
    asyncio.run(flow.on_message(ctx, msg))
    assert len(flow.load_draft(ctx.db)["samples"]) == 1


def test_limits_come_from_letters_cfg(monkeypatch):
    ctx, _ = _ctx(monkeypatch)
    assert (flow._limits(ctx).min_chars, flow._limits(ctx).min_words) == (60, 10)
    ctx.app.cfg.letters = SimpleNamespace()
    assert flow._limits(ctx).min_chars == 200            # ключей нет — лимиты voice без правок


def test_retry_after_failed_save(monkeypatch):
    ctx, saved = _ctx(monkeypatch)
    import part_onboard
    calls = []

    def flaky(c, b, changes):
        calls.append(1)
        if len(calls) == 1:
            raise OSError("disk")
        saved.update(changes)

    monkeypatch.setattr(part_onboard, "update_profile_yaml", flaky)
    draft = state.accept_sample(_full(state.new_draft("p1", 2)), SAMPLE_1)
    flow.save_draft(ctx.db, draft)
    asyncio.run(flow.on_message(ctx, _Msg(SAMPLE_2)))
    done = flow.load_draft(ctx.db)
    assert state.step(done) == "done" and saved == {}

    class Cb:
        def __init__(self, data):
            self.data, self.message, self.alerts = data, _Msg(), []

        async def answer(self, text=None, show_alert=False):
            self.alerts.append(text)

    cb = Cb(f"{flow.PREFIX}retry:{done['run']}")
    asyncio.run(flow.on_callback(ctx, cb))
    assert "manner" in saved["style"] and ctx.db.get_meta(flow.DRAFT_KEY) is None
    flow.save_draft(ctx.db, state.new_draft("p1", 1))
    stale = Cb(f"{flow.PREFIX}retry:{flow.load_draft(ctx.db)['run']}")
    asyncio.run(flow.on_callback(ctx, stale))
    assert stale.alerts == ["Кнопка устарела."]


def test_finish_without_binding_clears_draft(monkeypatch):
    ctx, saved = _ctx(monkeypatch)
    draft = state.accept_sample(state.accept_sample(_full(state.new_draft("gone", 2)), SAMPLE_1), SAMPLE_2)
    flow.save_draft(ctx.db, draft)
    msg = _Msg()
    asyncio.run(flow._finish(ctx, msg, draft))
    assert saved == {} and ctx.db.get_meta(flow.DRAFT_KEY) is None and "профиль не найден" in msg.sent[0]


class _Notifier:
    owner_id = 1

    def __init__(self):
        self.sent = []
        self.dp = SimpleNamespace(message=SimpleNamespace(register=lambda *a, **k: self.sent.append("msg")),
                                  callback_query=SimpleNamespace(register=lambda *a, **k: self.sent.append("cb")))

    async def send(self, text, reply_markup=None):
        self.sent.append(text)


def test_start_cases(monkeypatch):
    import part_onboard
    ctx, _ = _ctx(monkeypatch)
    ctx.notifier = _Notifier()
    monkeypatch.setattr(part_onboard, "profile_allowed", lambda root, resumes: True)
    assert asyncio.run(flow.start(ctx, "nope")) is False and "такого профиля" in ctx.notifier.sent[-1]
    monkeypatch.setattr(flow.form_flow, "is_busy", lambda c: True)
    assert asyncio.run(flow.start(ctx, "p1")) is False and "анкету" in ctx.notifier.sent[-1]
    monkeypatch.setattr(flow.form_flow, "is_busy", lambda c: False)
    assert asyncio.run(flow.start(ctx, "p1")) is True
    draft = flow.load_draft(ctx.db)
    assert draft["profile_key"] == "p1" and draft["need"] == 2 and QUESTIONS[0].text in ctx.notifier.sent[-1]
    monkeypatch.setattr(part_onboard, "profile_allowed", lambda root, resumes: False)
    assert asyncio.run(flow.start(ctx, "p1")) is False


def test_register_wires_both_handlers(monkeypatch):
    ctx, _ = _ctx(monkeypatch)
    ctx.notifier = _Notifier()
    flow.register(ctx)
    assert ctx.notifier.sent == ["msg", "cb"]


class _Cb:
    def __init__(self, data):
        self.data = data
        self.message = _Msg()
        self.alerts = []

    async def answer(self, text=None, show_alert=False):
        self.alerts.append(text)


def test_menu_button_starts_single_profile_directly(monkeypatch):
    import part_onboard
    ctx, _ = _ctx(monkeypatch)
    ctx.notifier = _Notifier()
    ctx.app.cfg.resumes = [SimpleNamespace(key="p1")]
    monkeypatch.setattr(part_onboard, "profile_allowed", lambda root, resumes: True)
    monkeypatch.setattr(flow.form_flow, "is_busy", lambda c: False)
    assert flow.menu_button()[1] == "omanner:menu"
    asyncio.run(flow.on_callback(ctx, _Cb("omanner:menu")))
    assert flow.load_draft(ctx.db)["profile_key"] == "p1"


def test_menu_button_asks_profile_when_several(monkeypatch):
    import part_onboard
    ctx, _ = _ctx(monkeypatch)
    ctx.notifier = _Notifier()
    ctx.app.cfg.resumes = [SimpleNamespace(key="p1"), SimpleNamespace(key="p2")]
    monkeypatch.setattr(part_onboard, "profile_allowed", lambda root, resumes: True)
    monkeypatch.setattr(flow.form_flow, "is_busy", lambda c: False)
    cb = _Cb("omanner:menu")
    asyncio.run(flow.on_callback(ctx, cb))
    assert cb.message.sent and flow.load_draft(ctx.db) is None
    asyncio.run(flow.on_callback(ctx, _Cb("omanner:pick:p2")))
    assert flow.load_draft(ctx.db)["profile_key"] == "p2"
