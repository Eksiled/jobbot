"""#262 (решения 22–24а): длина манеры = потолок доказательств; правки приветствия/завершения/представления → наборы установки; кодовые части не учат голос."""
import asyncio
import random
from datetime import date
from types import SimpleNamespace

from core import letter_build as lb
from core import letter_phrases as lp
from core import person_voice
from core.config import Config, Profile
from core.text_gen import TextGen
from core.voice_learning import edited_pairs
from part_onboard import phrase_offer_flow as flow

CFG = lb.BuilderConfig()
CV = ("Закрывал вакансии по бэкенду для продуктовых команд заказчиков.\nВёл подбор от брифа до выхода кандидата на работу.\n"
      "Снимал брифы с нанимающих руководителей и согласовывал требования.\n")
DRAFT = ("Добрый день!\n\nМеня зовут Виктор, я Recruiter. В рекрутинге 6 лет. Откликаюсь на вакансию «Рекрутер».\n\n"
         "Закрывал вакансии по бэкенду.\n\nРассматриваю удаленную работу. Нахожусь в городе Белград.\n\nБуду рад обсудить детали.\n\n"
         "Telegram: @own")


class Db:
    def __init__(self):
        self.kv = {}

    def get_meta(self, key):
        return self.kv.get(key)

    def set_meta(self, key, value):
        self.kv[key] = value

    def delete_meta(self, key):
        self.kv.pop(key, None)


# ---------------------------------------------------------------- 22: длина = потолок


def test_evidence_cap_table_default_and_unknown_value():
    assert [lb.evidence_cap(x, CFG) for x in ("short", "medium", "long")] == [1, 2, 3]
    assert lb.evidence_cap(None, CFG) == 2 and lb.evidence_cap("weird", CFG) == 2         # нет манеры / чужое значение — как «обычные»
    assert lb.evidence_cap("long", lb.BuilderConfig(max_evidence=2)) == 2                    # не выше общего максимума
    custom = lb.BuilderConfig.from_mapping({"length_caps": {"short": 1, "medium": 1, "long": 2}, "length_default": "short"})
    assert [lb.evidence_cap(x, custom) for x in ("long", None)] == [2, 1]


def _gen(length):
    gen = object.__new__(TextGen)
    gen.generation_model = "m"
    gen.fallback = None
    gen.db = Db()
    if length:
        manner = {"capitals": "lower", "emoji": "none", "paren_smiley": False, "length": length, "address": "vy", "informality": "light",
                  "gender": None, "stats": {}, "updated_at": "x"}
        person_voice.save(gen.db, {"manner": manner, "samples": ["a"]})
    answers = iter(["Закрывал вакансии по бэкенду.", "Вёл подбор от брифа до выхода.", "Снимал брифы с нанимающих."])

    def call(model, prompt, max_tokens, **kw):
        if "выбрать из его резюме" in prompt:
            return '{"lines": [1, 2, 3], "score": 90, "adjacent": false, "groups": []}'
        if "проверяешь один абзац" in prompt:
            return '{"ok": true, "issues": []}'
        if "Назови название должности" in prompt:
            return '{"title": ""}'
        return next(answers)

    gen._call = call
    return gen


def test_length_of_manner_limits_evidence_inside_strong_match():
    for length, expected in (("short", 1), ("medium", 2), ("long", 3), (None, 2)):
        draft = _gen(length).cover_letter_draft("Нужен рекрутер", Profile(name="Иван", headline="Recruiter"), cfg=Config(), cv_texts=[CV])
        assert draft.report["evidence"] == expected, length


# ---------------------------------------------------------------- 23: приветствие и завершение


def test_edge_edits_greeting_and_closing_ru_en():
    final = DRAFT.replace("Добрый день!", "Привет, Анна!").replace("Буду рад обсудить детали.", "Жду ответа.")
    edits = lp.edge_edits(DRAFT, final)
    assert [(e.kind, e.text, e.lang) for e in edits] == [("greeting", "Привет", "ru"), ("closing", "Жду ответа.", "ru")]
    en_draft = ("Hello!\n\nMy name is Ivan, I am a Recruiter.\n\nI ran hiring.\n\nCV attached.\n\nI would be glad to discuss the details.")
    en = lp.edge_edits(en_draft, en_draft.replace("I would be glad to discuss the details.", "Looking forward to it."))
    assert [(e.kind, e.lang) for e in en] == [("closing", "en")]
    assert lp.edge_edits(DRAFT, DRAFT) == []


def test_add_replace_dedup_and_languages_are_separate():
    edit = lp.Edit("greeting", "Привет", "ru")
    voice = lp.with_edit({}, edit, "add", CFG)
    assert lp.effective("greeting", "ru", voice, CFG) == ["Здравствуйте", "Добрый день", "Привет"]       # набор конфига подтянут, не потерян
    assert lp.effective("greeting", "en", voice, CFG) == CFG.greetings["en"]                                # en не тронут
    again = lp.with_edit(voice, lp.Edit("greeting", "привет!", "ru"), "add", CFG)
    assert lp.effective("greeting", "ru", again, CFG).count("Привет") == 1 and len(lp.effective("greeting", "ru", again, CFG)) == 3
    assert lp.is_known(lp.Edit("greeting", "Привет", "ru"), voice, CFG) and not lp.is_known(lp.Edit("greeting", "Привет", "en"), voice, CFG)
    replaced = lp.with_edit(voice, lp.Edit("closing", "Жду ответа.", "en"), "replace", CFG)
    assert lp.effective("closing", "en", replaced, CFG) == ["Жду ответа."] and lp.effective("closing", "ru", replaced, CFG) == CFG.closings["ru"]
    assert replaced["phrases"]["greetings"]["ru"][-1] == "Привет"                                            # соседние наборы целы


def test_sets_reach_the_letter_and_garbage_is_ignored():
    voice = lp.with_edit({}, lp.Edit("greeting", "Привет", "ru"), "replace", CFG)
    cfg = lp.apply_sets(CFG, voice)
    assert cfg.greetings["ru"] == ["Привет"] and cfg.greetings["en"] == CFG.greetings["en"]
    letter, _ = lb.build_letter(russian=True, name="Иван", headline="Recruiter", cv_text="", vacancy_text="x", vacancy_title="x",
                                paraphrase=lambda f, p: "", evidence=[], today=date(2026, 11, 18), cfg=cfg, rng=random.Random(1))
    assert letter.startswith("Привет!")
    assert lp.sets_of({"phrases": {"greetings": {"ru": "oops", "fr": ["x"]}, "closings": 5}}) == {"greetings": {}}
    assert lp.apply_sets(CFG, {"phrases": "x"}) == CFG


# ---------------------------------------------------------------- 24а: представление


FACTS = {"name": "Виктор", "specialty": "Recruiter", "years": "6", "title": "Рекрутер"}


def test_intro_wording_edit_becomes_template_with_placeholders():
    final = DRAFT.replace("Меня зовут Виктор, я Recruiter. В рекрутинге 6 лет. Откликаюсь на вакансию «Рекрутер».",
                          "Я Виктор, работаю как Recruiter уже 6 лет. Пишу по поводу «Рекрутер».")
    kind, edit = lp.intro_edit(DRAFT, final, FACTS)
    assert kind == "template" and edit.text == "Я {name}, работаю как {specialty} уже {years_text}. Пишу по поводу «{title}»." and edit.lang == "ru"
    assert lp.is_known(edit, {}, CFG) is False


def test_intro_fact_edit_gives_no_template():
    for old, new in (("Виктор", "Анатолий"), ("6 лет", "7 лет"), ("«Рекрутер»", "«Менеджер»")):
        final = DRAFT.replace(old, new)
        assert lp.intro_edit(DRAFT, final, FACTS) == ("facts", None), old
    assert lp.intro_edit(DRAFT, DRAFT, FACTS) is None


def test_intro_template_rendering_and_fallback_when_value_missing():
    cfg = lb.BuilderConfig(intro_templates={"ru": ["Я {name}, {specialty}, {years_text} в деле. Пишу про «{title}»."]})
    with_years = lb.introduction("Иван", "Recruiter", 6, True, "рекрутер", cfg, random.Random(1))
    assert with_years == "Я Иван, Recruiter, 6 лет в деле. Пишу про «Рекрутер»."
    no_years = lb.introduction("Иван", "Recruiter", None, True, "рекрутер", cfg, random.Random(1))
    assert no_years.startswith("Меня зовут Иван") or "Иван, я Recruiter" in no_years or "Откликаюсь" in no_years   # обычное представление


# ---------------------------------------------------------------- кодовые части не учат голос


def test_learnable_keeps_only_evidence_paragraphs():
    assert lp.learnable(DRAFT) == "Закрывал вакансии по бэкенду."
    assert lp.learnable("Draft") == "Draft" and lp.learnable("A\n\nB") == "A\n\nB"            # не письмо-конструктор — как есть


def test_edits_in_code_parts_are_not_learning_pairs_but_evidence_edits_are():
    only_code = DRAFT.replace("Добрый день!", "Привет!").replace("Буду рад обсудить детали.", "Жду.").replace("удаленную", "дистанционную")
    row = lambda final: [{"profile_key": "p", "sent_at": "2026-11-18T10:00:00", "bot_draft": DRAFT, "final": final}]   # noqa: E731
    assert edited_pairs(row(only_code)) == []
    evidence = DRAFT.replace("Закрывал вакансии по бэкенду.", "Занимался бэкенд-вакансиями.")
    pairs = edited_pairs(row(evidence))
    assert len(pairs) == 1 and pairs[0].draft == "Закрывал вакансии по бэкенду." and "Привет" not in pairs[0].final


# ---------------------------------------------------------------- кнопки


def _ctx():
    return SimpleNamespace(db=Db(), app=SimpleNamespace(cfg=Config(), profile_for=lambda key: Profile(name="Виктор Сафонов", headline="Recruiter")))


def test_plan_offers_new_phrases_once_and_hints_on_fact_edit():
    ctx = _ctx()
    final = DRAFT.replace("Добрый день!", "Привет, Анна!")
    edits, facts = flow.plan(DRAFT, final, ctx.app.profile_for("p"), {}, CFG)
    assert [e.text for e in edits] == ["Привет"] and not facts
    known = lp.with_edit({}, edits[0], "add", CFG)
    assert flow.plan(DRAFT, final, ctx.app.profile_for("p"), known, CFG) == ([], False)       # повтор той же фразы не предлагается
    _, facts_edit = flow.plan(DRAFT, DRAFT.replace("6 лет", "9 лет"), ctx.app.profile_for("p"), {}, CFG)
    assert facts_edit is True


class _Cb:
    def __init__(self, data):
        self.data, self.alerts, self.sent = data, [], []
        self.message = SimpleNamespace(answer=self._answer)

    async def answer(self, text="", show_alert=False):
        if show_alert:
            self.alerts.append(text)

    async def _answer(self, text, **kw):
        self.sent.append(text)


def _offer(ctx, kind="greeting", lang="ru", text="Привет", offer_id="ab12cd"):
    ctx.db.set_meta(flow.OFFER_KEY + offer_id, f"{kind}\n{lang}\n{text}")
    flow._index_add(ctx, offer_id)
    return offer_id


def test_callbacks_add_replace_skip_and_stale():
    ctx = _ctx()
    oid = _offer(ctx)
    cb = _Cb(f"ophr:add:{oid}")
    asyncio.run(flow.on_callback(ctx, cb))
    assert lp.effective("greeting", "ru", person_voice.load(ctx.db), CFG)[-1] == "Привет" and "Добавил" in cb.sent[0]
    assert ctx.db.get_meta(flow.OFFER_KEY + oid) is None
    again = _Cb(f"ophr:add:{oid}")
    asyncio.run(flow.on_callback(ctx, again))
    assert again.alerts == ["Кнопка устарела."]                                                  # вторая кнопка того же предложения — устарела
    oid2 = _offer(ctx, "closing", "en", "Looking forward to it.", "ef56ab")
    asyncio.run(flow.on_callback(ctx, _Cb(f"ophr:rep:{oid2}")))
    assert lp.effective("closing", "en", person_voice.load(ctx.db), CFG) == ["Looking forward to it."]
    assert lp.effective("greeting", "ru", person_voice.load(ctx.db), CFG)[-1] == "Привет"        # ru/en и другие наборы не затронуты
    oid3 = _offer(ctx, "closing", "ru", "Жду.", "112233")
    asyncio.run(flow.on_callback(ctx, _Cb(f"ophr:no:{oid3}")))
    assert lp.effective("closing", "ru", person_voice.load(ctx.db), CFG) == CFG.closings["ru"]


def test_offer_texts_and_schedule_noop_without_changes():
    assert "приветствие" in flow.offer_text("greeting", "Привет") and "<имя>" in flow.offer_text("intro", "Я {name}")
    flow.schedule(SimpleNamespace(), DRAFT, DRAFT, "p")        # без правок — ничего, не падает (и без цикла событий)
    flow.schedule(SimpleNamespace(), None, "x", "p")


def test_years_phrase_declension_ru_and_en():
    from core import letter_build as lb2
    assert [lb2.years_phrase(n, True) for n in (1, 2, 5, 11, 21, 22)] == ["1 год", "2 года", "5 лет", "11 лет", "21 год", "22 года"]
    assert [lb2.years_phrase(n, False) for n in (1, 6)] == ["1 year", "6 years"]


def test_intro_template_years_word_declined_by_code():
    cfg = lb.BuilderConfig(intro_templates={"ru": ["Я {name}, {years_text} в деле. Пишу про «{title}»."], "en": ["I am {name}, {years_text} in the field. Re {title}."]})
    for years, ru_expected in ((1, "1 год"), (2, "2 года"), (5, "5 лет")):
        assert lb.introduction("Иван", "Recruiter", years, True, "рекрутер", cfg, random.Random(1)).startswith(f"Я Иван, {ru_expected} в деле")
    assert "1 year in" in lb.introduction("Ivan", "Recruiter", 1, False, "Recruiter", cfg, random.Random(1))
    assert "6 years in" in lb.introduction("Ivan", "Recruiter", 6, False, "Recruiter", cfg, random.Random(1))


def test_saved_template_collapses_years_word_ru_and_en():
    res = lp.intro_edit("Привет!\n\nМеня зовут Виктор, 6 лет.\n\nФакт.", "Привет!\n\nЯ Виктор, опыт 6 лет, Recruiter, Рекрутер.\n\nФакт.",
                        {"name": "Виктор", "specialty": "Recruiter", "years": "6", "title": "Рекрутер"})
    assert res and res[1] and "{years_text}" in res[1].text and "{years}" not in res[1].text
    res_en = lp.intro_edit("Hi!\n\nMy name is Viktor, 1 year.\n\nFact.", "Hi!\n\nViktor here, 1 year as Recruiter for Recruiter.\n\nFact.",
                           {"name": "Viktor", "specialty": "Recruiter", "years": "1", "title": "Recruiter"})
    assert res_en and res_en[1] and "{years_text}" in res_en[1].text


def test_no_manner_cap_is_two_evidences():
    assert lb.evidence_cap(None, lb.BuilderConfig()) == 2


def test_judge_prompt_covers_improve_vs_create_and_stage_swap():
    from core import letter_gen
    prompt = letter_gen.judge_prompt("строка", "абзац")
    assert "доработал" in prompt and "класс 2" in prompt
    assert "до оффера" in prompt and "класс 3" in prompt


def test_location_line_uses_ready_phrase_else_city():
    from core import text_gen
    ru = SimpleNamespace(location_phrase_ru="в Ереване", location_phrase_en="in Yerevan")
    assert text_gen._where(ru, "Ереван", True) == "в Ереване" and text_gen._where(ru, "Ереван", False) == "in Yerevan"
    empty = SimpleNamespace(location_phrase_ru="", location_phrase_en="")
    assert text_gen._where(empty, "Ереван", True) == "в городе Ереван" and text_gen._where(empty, "Yerevan", False) == "in Yerevan"
    assert text_gen._RELOCATION_LINE[True].format(where="в Ереване") == "Сейчас я в Ереване. Предусмотрена ли помощь с релокацией?"
    assert text_gen._LOCATION_LINE_CODE[True].format(where="в Ереване") == "Нахожусь в Ереване."


def test_location_phrase_fields_in_form_and_profile():
    from core import onboard_form
    keys = [f.key for f in onboard_form.FIELDS]
    assert "location_phrase_ru" in keys and "location_phrase_en" in keys
    assert Profile(location_phrase_ru="в Ереване").location_phrase_ru == "в Ереване"
    field = next(f for f in onboard_form.FIELDS if f.key == "location_phrase_ru")
    assert field.parse("  в   Ереване ", None, None) == "в Ереване"
    assert isinstance(field.parse("a: b", None, None), onboard_form.Reject)


# ---------------------------------------------------------------- заход 4: фиксы ревью + решение 35а

def test_closing_edit_only_when_the_draft_closing_slot_was_edited():
    only_closing = DRAFT.replace("Буду рад обсудить детали.", "Жду ответа.")
    assert [e.text for e in lp.edge_edits(DRAFT, only_closing) if e.kind == "closing"] == ["Жду ответа."]
    appended = DRAFT.replace("Telegram: @own", "Мой сайт про портфолио.\n\nTelegram: @own")           # дописан абзац ПОСЛЕ завершения
    assert not [e for e in lp.edge_edits(DRAFT, appended) if e.kind == "closing"]
    two_new = DRAFT.replace("Буду рад обсудить детали.", "Жду ответа.\n\nСпасибо за время.")      # вместо завершения два новых абзаца: не гадаем
    assert not [e for e in lp.edge_edits(DRAFT, two_new) if e.kind == "closing"]


def test_offer_skips_text_with_company_or_person_names(caplog):
    ctx = _ctx()
    ctx.app.profile_for = lambda key: Profile(name="Виктор Сафонов", headline="Recruiter", experience=[{"company": "Acme Corp"}])
    assert flow._unsafe("Буду рад обсудить вакансию с Анной.", ctx.app.profile_for("p")) is True
    assert flow._unsafe("Хорошего дня. Виктор", ctx.app.profile_for("p")) is True
    assert flow._unsafe("Буду рад обсудить детали.", ctx.app.profile_for("p")) is False
    assert flow._unsafe("Меня зовут {name}, я {specialty}.", ctx.app.profile_for("p")) is False
    assert "Анн" not in caplog.text


def test_offers_expire_after_ttl_and_ids_are_long():
    ctx = _ctx()
    old = _offer(ctx, offer_id="old1")
    ctx.db.set_meta(flow.OFFER_INDEX_KEY, '{"old1": 1}')                     # давно
    flow._purge_expired(ctx)
    assert ctx.db.get_meta(flow.OFFER_KEY + old) is None
    cb = _Cb(f"ophr:add:{old}")
    asyncio.run(flow.on_callback(ctx, cb))
    assert cb.alerts == ["Кнопка устарела."]
    import inspect
    assert "token_hex(8)" in inspect.getsource(flow.offer)


def test_intro_facts_years_only_next_to_year_word():
    profile = Profile(name="Виктор", headline="Recruiter")
    assert flow.intro_facts(profile, "Откликаюсь на «Recruiter 2». В рекрутинге 6 лет.", True)["years"] == "6"
    assert flow.intro_facts(profile, "Откликаюсь на «Recruiter 2».", True)["years"] == ""
    assert flow.intro_facts(profile, "I apply for Recruiter 2. 1 year in recruitment.", False)["years"] == "1"


def test_voice_update_is_one_locked_read_modify_write():
    db = Db()
    person_voice.update(db, lambda v: {**v, "a": 1})
    person_voice.update(db, lambda v: {**v, "b": 2})
    data = person_voice.load(db)
    assert data["a"] == 1 and data["b"] == 2


# ---------------------------------------------------------------- заход 5

def test_name_after_sentence_end_is_found_and_allowed_words_pass():
    assert lp.name_like_words("Спасибо. Анна, до связи.") == ["Анна"]
    assert lp.name_like_words("Буду рад. Спасибо за время.") == ["Спасибо"]
    assert lp.name_like_words("Буду рад. Спасибо за время.", ("спасибо",)) == []
    assert lp.name_like_words("Рад созвониться в Zoom или Telegram.", lb.ALLOWED_CAPITALIZED) == []


def test_unsafe_without_profile_warns_and_skips(caplog):
    assert flow._unsafe("Буду рад обсудить детали.", None) is True
    assert flow._unsafe("Рад созвониться в Zoom.", Profile(name="Виктор", headline="R"), lb.ALLOWED_CAPITALIZED) is False


def test_index_entry_dropped_after_button():
    ctx = _ctx()
    oid = _offer(ctx)
    asyncio.run(flow.on_callback(ctx, _Cb(f"ophr:no:{oid}")))
    assert oid not in flow._index(ctx)
    oid2 = _offer(ctx, offer_id="zz99")
    asyncio.run(flow.on_callback(ctx, _Cb(f"ophr:add:{oid2}")))
    assert oid2 not in flow._index(ctx)


def test_ambiguous_abbreviations_not_default():
    assert "др." not in lb.ABBREVIATIONS and "г." not in lb.ABBREVIATIONS and "т.е." in lb.ABBREVIATIONS


def test_voice_update_none_leaves_record_untouched():
    db = Db()
    assert person_voice.update(db, lambda v: None) is None and person_voice.load(db) == {}
