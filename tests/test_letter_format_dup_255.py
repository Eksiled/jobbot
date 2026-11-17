"""#255: повтор формата/города в теле письма, строка з/п и «Нахожусь в» по форме, правило «не начинай со слабости»."""
from __future__ import annotations

import re
from unittest.mock import Mock

import pytest

from core.config import Config, LettersCfg, Profile
from core.letter_order import (
    FormatSpec,
    city_pattern,
    format_line_patterns,
    format_repeats,
    move_format_before_closing,
)
from core.text_gen import (
    _LOCATION_LINE,
    _REMOTE_LINE,
    _REMOTE_LINE_FULL,
    STRONG_START_RULE,
    TextGen,
    _format_location_rule,
    _format_spec,
    style_rules,
)

CLOSING = "Если профиль подходит, давайте созвонимся."
PREFIX = _LOCATION_LINE.split("{city}")[0]
MARKERS = tuple(LettersCfg().format_markers)


def _spec(city="Ереван", remote=True):
    return FormatSpec(format_line_patterns((_REMOTE_LINE, _REMOTE_LINE_FULL) if remote else (), city, PREFIX),
                      MARKERS if remote else (), city)


# ---------- повтор в теле ----------
@pytest.mark.parametrize("body", [
    "Готов работать удалённо из Еревана, опыт найма 5 лет.",
    "Ищу удалёнку, живу в Ереване.",
    "Опыт в найме. Работа дистанционно.",
    "Experienced recruiter, happy to work remote.",
])
def test_repeat_in_body_found(body):
    assert format_repeats(f"Здравствуйте!\n\n{body}\n\n{CLOSING}", _spec())


def test_clean_body_and_separate_lines_are_not_a_repeat():
    text = f"Здравствуйте!\n\nНанимал инженеров для финтеха.\n\nРассматриваю удалённую работу.\nНахожусь в Ереване.\n\n{CLOSING}"
    assert format_repeats(text, _spec()) == []


@pytest.mark.parametrize(("city", "form"), [
    ("Ереван", "Ереван"), ("Ереван", "Еревана"), ("Ереван", "Ереване"), ("Москва", "Москве"), ("Москва", "Москву"),
    ("Орёл", "Орёл"), ("Тверь", "Тверь"), ("Тверь", "Твери"), ("Токио", "Токио"), ("Токио", "Токио"), ("Yerevan", "Yerevan"), ("Ереван, Армения", "Ереване")])
def test_city_declensions(city, form):
    assert re.search(city_pattern(city), f"из {form} сегодня", re.I)


def test_city_word_boundary_and_empty():
    assert not format_repeats("Работал в Ереванском офисе.", FormatSpec(city="Ереван"))
    assert not re.search(city_pattern("Рига"), "Каждая бригада", re.I)      # границы слова, не подстрока
    assert city_pattern("") == ""
    assert format_repeats("текст про Москву", FormatSpec(city="")) == []


def test_no_remote_markers_means_format_is_not_checked():
    assert format_repeats("Работаю удалённо.", _spec(remote=False)) == []


def test_vacancy_relocation_question_is_not_touched():
    # вопрос про релокацию — другое правило; без строки формата спека пустая, проверки нет
    assert format_repeats("Сейчас я в Ереване, предусмотрена ли помощь с релокацией?", FormatSpec()) == []


# ---------- (а) строка з/п по форме ----------
def test_closing_with_salary_marker_is_not_taken_for_salary_line():
    text = "Привет!\n\nОпыт.\n\nЕсли вас устроит з/п, давайте созвонимся.\n\nНахожусь в Ереване."
    out = move_format_before_closing(text, _spec().line_patterns, LettersCfg().salary_markers, "от 3000 $")
    assert out == "Привет!\n\nОпыт.\n\nНахожусь в Ереване.\n\nЕсли вас устроит з/п, давайте созвонимся."


def test_real_salary_line_still_recognised_with_spacing_variants():
    text = f"Привет!\n\nОпыт.\n\n{CLOSING}\n\nПо з/п рассматриваю от 3 000 $.\nНахожусь в Ереване."
    out = move_format_before_closing(text, _spec().line_patterns, LettersCfg().salary_markers, "от 3000 $")
    assert out == f"Привет!\n\nОпыт.\n\nПо з/п рассматриваю от 3 000 $.\nНахожусь в Ереване.\n\n{CLOSING}"


def test_salary_without_amount_is_not_recognised():
    text = f"Привет!\n\nОпыт.\n\n{CLOSING}\n\nПо з/п рассматриваю от 3000 $.\n\nНахожусь в Ереване."
    out = move_format_before_closing(text, _spec().line_patterns, LettersCfg().salary_markers, "")
    assert out.endswith("По з/п рассматриваю от 3000 $.")      # не узнана → считается закрытием, формат встаёт перед ней


# ---------- (б) «Нахожусь в» — точная строка ----------
def test_nakhozhus_v_poiske_is_not_a_location_line():
    text = f"Привет!\n\nОпыт.\n\n{CLOSING}\n\nНахожусь в поиске новых задач."
    assert move_format_before_closing(text, _spec().line_patterns) == text


@pytest.mark.parametrize("line", ["Нахожусь в Ереване.", "нахожусь в ереване", "Нахожусь в Ереване, Армения."])
def test_location_line_matches_any_case_form(line):
    text = f"Привет!\n\nОпыт.\n\n{CLOSING}\n\n{line}"
    assert move_format_before_closing(text, _spec().line_patterns) == f"Привет!\n\nОпыт.\n\n{line}\n\n{CLOSING}"


def test_other_city_line_is_not_ours():
    text = f"Привет!\n\nОпыт.\n\n{CLOSING}\n\nНахожусь в Москве."
    assert move_format_before_closing(text, _spec().line_patterns) == text


# ---------- промпт ----------
PROFILE = Profile(name="Т", location="Ереван", scoring={"format_preference": ["remote_only"]})
VACANCY = "Ищем рекрутёра. Удалённая работа."


def test_rule_forbids_repeat_in_body_when_active():
    rule = _format_location_rule(PROFILE, VACANCY, russian=True)
    assert "не упоминай формат работы и город кандидата" in rule and rule.count("\n") == 2
    assert "не упоминай город кандидата" in _format_location_rule(Profile(name="Т", location="Ереван"), VACANCY, russian=True)
    assert _format_location_rule(Profile(name="Т"), VACANCY, russian=True) == ""


def test_spec_empty_without_rule_and_uses_config_markers():
    assert _format_spec(Profile(name="Т"), VACANCY, Config(), russian=True) == FormatSpec()
    cfg = Config()
    cfg.letters.format_markers = [r"\bхоум-офис\b"]
    assert _format_spec(PROFILE, VACANCY, cfg, russian=True).remote_markers == (r"\bхоум-офис\b",)


# ---------- _draft: одна перегенерация ----------
def _gen(replies):
    gen = TextGen.__new__(TextGen)
    gen.generation_model = "m"
    gen.fallback = None
    gen._call = Mock(side_effect=list(replies))
    return gen


def test_draft_regenerates_once_on_repeat_and_names_it():
    gen = _gen(["Привет!\n\nГотов работать удалённо из Еревана.\n\nАктуально?",
                "Привет!\n\nНанимал инженеров.\n\nРассматриваю удалённую работу.\nНахожусь в Ереване.\n\nАктуально?"])
    out = gen._draft("PROMPT", 500, "Нужен рекрутёр", (), format_spec=_spec())
    assert gen._call.call_count == 2 and "Нанимал инженеров" in out
    retry_prompt = gen._call.call_args.args[1]
    assert "удалённо" in retry_prompt and "Еревана" in retry_prompt and "убери эти упоминания" in retry_prompt


def test_draft_no_regen_when_clean_or_no_spec():
    clean = "Привет!\n\nНанимал инженеров.\n\nРассматриваю удалённую работу.\n\nАктуально?"
    gen = _gen([clean])
    gen._draft("PROMPT", 500, "Нужен рекрутёр", (), format_spec=_spec())
    assert gen._call.call_count == 1
    gen = _gen(["Готов удалённо из Еревана."])
    gen._draft("PROMPT", 500, "Нужен рекрутёр", ())
    assert gen._call.call_count == 1


# ---------- 2а: правило «не начинай со слабости» в обоих путях ----------
def _prompt(method, vacancy, voice=None):
    gen = TextGen.__new__(TextGen)
    gen.generation_model = "model"
    gen.fallback = None
    gen._call = Mock(return_value="Hello")
    gen._voice = lambda: voice or {}
    cfg = Config()
    cfg.letters.fact_check = False
    kwargs = {'doubts': []} if method == 'outreach_draft' else {}
    getattr(gen, method)(vacancy, Profile(), **kwargs, cfg=cfg)
    return gen._call.call_args.args[1]


@pytest.mark.parametrize("method", ["cover_letter", "outreach_draft"])
@pytest.mark.parametrize("voice", [None, {"numbers_mode": "numbers"}])
@pytest.mark.parametrize(("vacancy", "russian"), [("Ищем рекрутёра, удалёнка", True), ("We need a recruiter, remote", False)])
def test_strong_start_rule_in_both_paths_both_modes(method, voice, vacancy, russian):
    prompt = _prompt(method, vacancy, voice)
    assert STRONG_START_RULE[russian] in prompt and STRONG_START_RULE[not russian] not in prompt


def test_strong_start_rule_is_not_a_duplicate_of_narrow_case_rule():
    text = style_rules("story", russian=True)
    assert text.count("Не начинай письмо с того, чего у кандидата нет") == 1
    assert "Выбирай факты опыта" not in text      # #259: выбор фактов — три оси, а не «широта сфер»


def test_bad_format_marker_regex_is_a_config_error():
    with pytest.raises(ValueError):
        LettersCfg(format_markers=["(unclosed"])
