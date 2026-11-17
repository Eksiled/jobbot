"""#256: режим писем «рассказ» / «цифры» — правила промпта, страховка по числам, переключатель в голосе и на экране."""
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from core import manner_edit, person_voice
from core.config import Config, Profile
from core.letter_numbers import forbidden_numbers, leaked_numbers, numbers_in
from core.text_gen import (
    _STYLE_METRICS_RULE,
    _STYLE_RULES,
    _STYLE_RULES_TEMPLATE,
    AXES_NUMBERS_NOTE,
    AXES_RULE,
    COVER_PROMPT,
    IC_FRAMING_RULE,
    IC_FRAMING_STORY_RULE,
    OUTREACH_PROMPT,
    STORY_METRICS_RULE,
    STRONG_START_RULE,
    TextGen,
    facts_rule,
    ic_framing_rule,
    pick_rule,
    style_rules,
)
from part_onboard import manner_flow as flow
from scripts.smoke_190 import MemDb
from tests.manner_screen_support import REC, click, labels

PROFILE = Profile(
    headline="Recruiter", summary="Закрыл 6 из 6 мандатов (CEO, COO), 12 офферов при 86% acceptance, команда 15 человек.",
    skills=["Sourcing"], metrics=["Время закрытия 45 дней"], location="",
)
VACANCY = "Ищем рекрутера в команду из 7 человек, опыт от 3 лет. Удалёнка."


# --------------------------------------------------------------------------- чистые функции

def test_numbers_in_normalizes_and_skips_words_digits_and_durations():
    text = "Web3 и B2B: 12 000 откликов, 4,5 раза, 86%, 2 года опыта, 5 лет, 3 years, в 2024, 6 из 6"
    assert numbers_in(text) == ["12000", "4.5", "86%", "6", "6"]


def test_forbidden_excludes_numbers_from_allowed_texts():
    profile = "Закрыл 6 мандатов, 86% acceptance, команда 15 человек, от 300 000 руб"
    assert forbidden_numbers(profile) == {"6", "86", "15", "300000"}
    assert forbidden_numbers(profile, ["команда из 15 человек", "от 300 000 руб"]) == {"6", "86"}


def test_leaked_numbers_only_forbidden_in_order_without_repeats():
    forbidden = frozenset({"6", "86"})
    assert leaked_numbers("6 из 6 при 86%, 7 человек", forbidden) == ["6", "86"]
    assert leaked_numbers("Последние 2 года в exec search", forbidden) == []
    assert leaked_numbers("6 из 6", frozenset()) == []


@pytest.mark.parametrize("text", ["принято 86%", "принято 86 %", "принято 86 процентов", "accepted 86 percent",
                                  "accepted 86 per cent", "принято 86 из 100", "86"])
def test_percent_forms_and_bare_number_match_profile_percent(text):
    forbidden = forbidden_numbers("Offer acceptance 86%")
    assert leaked_numbers(text, forbidden) == ["86"]


def test_percent_normalized_in_numbers_in():
    assert numbers_in("86 %, 12 процентов, 3 percent") == ["86%", "12%", "3%"]


# --------------------------------------------------------------------------- голос: режим

def test_numbers_mode_default_story_and_broken_values():
    assert person_voice.numbers_mode({}) == "story"
    assert person_voice.numbers_mode(None) == "story"
    assert person_voice.numbers_mode({"numbers_mode": "weird"}) == "story"
    assert person_voice.numbers_mode({"numbers_mode": "numbers"}) == "numbers"


def test_with_numbers_mode_keeps_the_rest_and_rejects_unknown():
    voice = {"manner": {"a": 1}, "samples": ["x"], "voice_rules": []}
    updated = person_voice.with_numbers_mode(voice, "numbers")
    assert updated == {**voice, "numbers_mode": "numbers"}
    assert person_voice.with_numbers_mode(voice, "x") is None


def test_old_record_without_the_field_loads_as_story():
    db = MemDb()
    person_voice.save(db, {"manner": {"a": 1}})
    assert "numbers_mode" not in person_voice.load(db) and person_voice.numbers_mode(person_voice.load(db)) == "story"


# --------------------------------------------------------------------------- правила промпта

def test_templates_contain_the_swapped_lines():
    assert "{pick_rule}" in COVER_PROMPT and "{facts_rule}" in OUTREACH_PROMPT and "{metrics_rule}" in _STYLE_RULES_TEMPLATE
    assert _STYLE_METRICS_RULE in _STYLE_RULES and "{" not in _STYLE_RULES
    for russian in (True, False):      # #259: три оси в ОБОИХ режимах, различается только строка про числа
        for rule in (pick_rule, facts_rule):
            numbers, story = rule("numbers", russian=russian), rule("story", russian=russian)
            assert AXES_RULE[russian] in numbers and AXES_RULE[russian] in story and numbers != story
            assert AXES_NUMBERS_NOTE[(russian, False)] in numbers and AXES_NUMBERS_NOTE[(russian, True)] in story


@pytest.mark.parametrize('russian', [True, False])
def test_style_rules_by_mode(russian):
    if russian:
        assert style_rules("numbers", russian=True) == _STYLE_RULES
    else:       # #255: правило «не начинай со слабости» — на языке письма, остальное то же
        assert style_rules("numbers", russian=False) == _STYLE_RULES.replace(STRONG_START_RULE[True], STRONG_START_RULE[False])
    story = style_rules("story", russian=russian)
    assert _STYLE_METRICS_RULE not in story and STORY_METRICS_RULE[russian] in story
    assert "Предпочитай конкретные достижения и метрики" not in story


def test_ic_rule_by_mode():
    assert ic_framing_rule("numbers") == IC_FRAMING_RULE and "цифры и метрики сохраняй" not in IC_FRAMING_RULE and "в команде из N" not in IC_FRAMING_RULE
    assert ic_framing_rule("story") == IC_FRAMING_STORY_RULE and "цифр" not in IC_FRAMING_STORY_RULE


def _prompt(method, vacancy, *, voice=None, profile=None, **kwargs):
    gen = TextGen.__new__(TextGen)
    gen.generation_model = "model"
    gen.fallback = None
    gen._call = Mock(return_value="Hello")
    gen._voice = lambda: voice or {}
    cfg = Config()
    cfg.letters.fact_check = False
    if method == 'outreach':
        kwargs.setdefault('doubts', [])
        method = 'outreach_draft'
    getattr(gen, method)(vacancy, profile or Profile(), **kwargs, cfg=cfg)
    return gen._call.call_args.args[1]


@pytest.mark.parametrize('method', ['cover_letter', 'outreach'])
@pytest.mark.parametrize(('vacancy', 'russian'), [("Ищем рекрутера, удалёнка", True), ("We need a recruiter, remote", False)])
def test_story_is_default_and_numbers_is_as_before(method, vacancy, russian):
    story = _prompt(method, vacancy)
    assert "Предпочитай конкретные достижения и метрики" not in story
    assert STORY_METRICS_RULE[russian] in story
    assert AXES_NUMBERS_NOTE[(russian, True)] in story and AXES_NUMBERS_NOTE[(russian, False)] not in story
    assert "цифры и метрики сохраняй" not in story
    numbers = _prompt(method, vacancy, voice={"numbers_mode": "numbers"})
    assert _STYLE_METRICS_RULE in numbers and STORY_METRICS_RULE[russian] not in numbers
    assert AXES_NUMBERS_NOTE[(russian, False)] in numbers and AXES_NUMBERS_NOTE[(russian, True)] not in numbers


def test_story_rule_keeps_the_exception_and_has_no_char_limit():
    for text in STORY_METRICS_RULE.values():
        assert "символ" not in text.lower() and "characters" not in text.lower()
    assert "вакансия прямо спрашивает число" in STORY_METRICS_RULE[True]
    assert "directly asks for a number" in STORY_METRICS_RULE[False]


# --------------------------------------------------------------------------- страховка в _draft / письмо

def _gen(replies):
    gen = TextGen.__new__(TextGen)
    gen.generation_model = "model"
    gen.fallback = None
    gen._call = Mock(side_effect=list(replies))
    return gen


def test_draft_regenerates_once_when_profile_number_leaks():
    gen = _gen(["Закрыл 6 из 6 мандатов.", "Специализируюсь на найме руководителей."])
    out = gen._draft("prompt", 100, "vacancy", forbidden_numbers=frozenset({"6"}))
    assert out == "Специализируюсь на найме руководителей."
    assert gen._call.call_count == 2
    assert "цифры из профиля" in gen._call.call_args_list[1].args[1]


def test_draft_keeps_clean_letter_and_numbers_mode_is_untouched():
    gen = _gen(["Специализируюсь на найме руководителей."])
    assert gen._draft("p", 100, "v", forbidden_numbers=frozenset({"6"})).startswith("Специализируюсь")
    assert gen._call.call_count == 1
    gen = _gen(["Закрыл 6 из 6 мандатов."])
    gen._draft("p", 100, "v")                      # «цифры»: набор пуст, страховки нет
    assert gen._call.call_count == 1


def test_draft_second_attempt_failure_keeps_first():
    gen = _gen(["Закрыл 6 из 6.", RuntimeError("down")])
    assert gen._draft("p", 100, "v", forbidden_numbers=frozenset({"6"})) == "Закрыл 6 из 6."


def test_forbidden_numbers_by_mode_vacancy_salary_and_format_lines():
    profile = Profile(summary="Закрыл 6 мандатов, команда 7 человек, 45 дней", salary_expectation="от 300 000 руб",
                      letter_include_salary=True)
    assert TextGen._forbidden_numbers("numbers", profile, "Закрыл 6", "v", "", []) == frozenset()
    got = TextGen._forbidden_numbers("story", profile, "Закрыл 6 мандатов, команда 7 человек, 45 дней, от 300 000 руб", "команда из 7 человек", "", [])
    assert "6" in got and "45" in got and "7" not in got and "300000" not in got
    no_salary = Profile(summary="Закрыл 6 мандатов", salary_expectation="от 300 000 руб")
    assert "300000" not in TextGen._forbidden_numbers("story", no_salary, "Закрыл 6 мандатов", "v", "", [])   # з/п выключена: её нет и в промпте


def test_cover_letter_story_regenerates_on_cv_numbers_end_to_end():
    gen = TextGen.__new__(TextGen)
    gen.generation_model = "model"
    gen.relevance_model = "model"
    gen.fallback = None
    gen._voice = lambda: {}
    gen._call = Mock(side_effect=["Здравствуйте. Закрыл 6 из 6 мандатов.", "Здравствуйте. Специализируюсь на найме топов."])
    cfg = Config()
    cfg.letters.fact_check = False
    out = gen.cover_letter(VACANCY, PROFILE, cfg=cfg)
    assert "6 из 6" not in out and "Специализируюсь" in out
    gen2 = TextGen.__new__(TextGen)
    gen2.generation_model = "model"
    gen2.relevance_model = "model"
    gen2.fallback = None
    gen2._voice = lambda: {"numbers_mode": "numbers"}
    gen2._call = Mock(return_value="Здравствуйте. Закрыл 6 из 6 мандатов.")
    assert "6 из 6" in gen2.cover_letter(VACANCY, PROFILE, cfg=cfg) and gen2._call.call_count == 1


# --------------------------------------------------------------------------- экран

def _ctx(monkeypatch, extra=None):
    db = MemDb()
    person_voice.save(db, {"manner": dict(REC), "samples": ["a"], "voice_rules": [], **(extra or {})})
    app = SimpleNamespace(cfg=SimpleNamespace(resumes=[]), profiles={}, profile=None, root=".")
    monkeypatch.setattr(flow.form_flow, "is_busy", lambda c: False)
    return SimpleNamespace(db=db, app=app, notifier=SimpleNamespace(owner_id=1))


def test_button_text_and_other_mode():
    assert manner_edit.numbers_button_text("story") == "📊 Цифры в письмах: рассказ"
    assert manner_edit.numbers_button_text("numbers") == "📊 Цифры в письмах: цифры"
    assert manner_edit.other_numbers_mode("story") == "numbers" and manner_edit.other_numbers_mode("numbers") == "story"


def test_screen_shows_story_by_default_and_toggle_saves_without_samples(monkeypatch):
    ctx = _ctx(monkeypatch)
    text, markup = click(ctx, "omanner:menu").message.edits[0]
    assert "📊 Цифры в письмах: рассказ" in labels(markup) and "Рассказ" in text
    data = next(b.callback_data for row in markup.inline_keyboard for b in row if b.text.startswith("📊"))
    assert len(data.encode()) <= 64
    cb = click(ctx, data)
    voice = person_voice.load(ctx.db)
    assert voice["numbers_mode"] == "numbers" and voice["samples"] == ["a"] and voice["manner"]["stats"] == REC["stats"]
    text, markup = cb.message.edits[0]
    assert "📊 Цифры в письмах: цифры" in labels(markup) and text.startswith("Цифры в письмах: цифры")
    assert not ctx.db.get_meta("manner_draft")      # повторных образцов нет


def test_toggle_unknown_mode_is_stale_and_manner_edit_keeps_mode(monkeypatch):
    ctx = _ctx(monkeypatch, {"numbers_mode": "numbers"})
    cb = click(ctx, "omanner:num:weird")
    assert cb.alerts == ["Кнопка устарела."] and person_voice.numbers_mode(person_voice.load(ctx.db)) == "numbers"
    click(ctx, "omanner:v:capitals:lower")
    assert person_voice.numbers_mode(person_voice.load(ctx.db)) == "numbers"
