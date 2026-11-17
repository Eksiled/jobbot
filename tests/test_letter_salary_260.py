"""B101 (#260): строку з/п ставит код (сумма — из профиля, язык — итогового письма); сумму от модели убираем."""
from unittest.mock import Mock

import pytest

from core.config import Config, LettersCfg, Profile
from core.letter_order import format_line_patterns
from core.letter_salary import insert_salary_line, salary_line, strip_salary_lines
from core.text_gen import TextGen

MARKERS = LettersCfg().salary_markers
RU_VACANCY = "Ищем рекрутёра в команду. Удалённая работа. Требования: опыт полного цикла."
EN_VACANCY = "We are hiring a recruiter. Fully remote. Requirements: full-cycle experience."
PROFILE = dict(letter_include_salary=True, salary_expectation="от 150 000 ₽/мес или from 2000 USD/month", location="Ереван",
               scoring={"format_preference": "remote_only", "employment_preference": "full_time"})
HH_WRONG = ("Здравствуйте!\n\nРаботал рекрутером шесть лет.\n\nПо з/п - рассматриваю от 200 000 ₽/мес.\nРассматриваю удалённую, полную занятость.\nНахожусь в Ереване\n\nЕсли профиль подходит, давайте созвонимся.")


# ---------------------------------------------------------------- чистые функции

def test_salary_line_language():
    assert salary_line("от 150 000 ₽/мес", True) == "По з/п - рассматриваю от 150 000 ₽/мес."
    assert salary_line("from 2000 USD/month.", False) == "Salary expectations: from 2000 USD/month."


def test_strip_short_salary_lines_with_amount():
    text = "Hi!\n\nSenior recruiter.\n\nПо з/п - рассматриваю от 200 000 ₽/мес.\nSalary expectations: from 3,500 USD.\n\nHappy to talk."
    cleaned, embedded = strip_salary_lines(text, MARKERS)
    assert cleaned == "Hi!\n\nSenior recruiter.\n\nHappy to talk." and not embedded


def test_closing_without_amount_and_numbers_without_marker_stay():
    text = "Здравствуйте!\n\nЗакрыл вакансии за 30 дней, команда 12 человек.\n\nЕсли вас устроит з/п, созвонимся."
    assert strip_salary_lines(text, MARKERS) == (text, False)


def test_amount_inside_a_long_sentence_is_embedded_not_cut():
    long = "Работаю шесть лет в рекрутменте, веду полный цикл найма, и мои ожидания по з/п составляют от 200 000 рублей в месяц на руки."
    cleaned, embedded = strip_salary_lines(f"Здравствуйте!\n\n{long}\n\nДавайте созвонимся.", MARKERS)
    assert embedded and long in cleaned


def test_no_markers_or_empty_text():
    assert strip_salary_lines("", MARKERS) == ("", False)
    assert strip_salary_lines("По з/п 100", []) == ("По з/п 100", False)


FORMAT = format_line_patterns(("Рассматриваю удалённую, полную занятость.",), "Ереван", "Нахожусь в ")


def test_insert_before_format_tail_and_closing():
    text = "Здравствуйте!\n\nРаботал рекрутером.\n\nРассматриваю удалённую, полную занятость.\nНахожусь в Ереване\n\nДавайте созвонимся."
    out = insert_salary_line(text, "По з/п - рассматриваю от 150 000 ₽/мес.", FORMAT, before_closing=True)
    assert out.split("\n\n") == ["Здравствуйте!", "Работал рекрутером.",
                                 "По з/п - рассматриваю от 150 000 ₽/мес.\nРассматриваю удалённую, полную занятость.\nНахожусь в Ереване",
                                 "Давайте созвонимся."]


def test_insert_before_closing_without_format_lines_and_one_line_letter():
    out = insert_salary_line("Здравствуйте!\n\nРаботал.\n\nДавайте созвонимся.", "Z.", [], before_closing=True)
    assert out == "Здравствуйте!\n\nРаботал.\n\nZ.\n\nДавайте созвонимся."
    assert insert_salary_line("Здравствуйте.", "Z.", [], before_closing=True) == "Здравствуйте.\n\nZ."


def test_insert_tg_goes_to_the_end_before_format_tail():
    text = "Здравствуйте!\n\nРекрутёр.\n\nРезюме во вложении.\n\nНахожусь в Ереване"
    out = insert_salary_line(text, "Z.", FORMAT, before_closing=False)
    assert out == "Здравствуйте!\n\nРекрутёр.\n\nРезюме во вложении.\n\nZ.\nНахожусь в Ереване"
    assert insert_salary_line("Hi!\n\nCV attached.", "Z.", [], before_closing=False) == "Hi!\n\nCV attached.\n\nZ."


# ---------------------------------------------------------------- интеграция: TextGen

def _gen(*replies):
    gen = TextGen.__new__(TextGen)
    gen.generation_model = gen.relevance_model = "model"
    gen.fallback = None
    gen._call = Mock(side_effect=list(replies))
    return gen


def _cfg():
    cfg = Config()
    cfg.letters.fact_check = False
    return cfg


def test_hh_model_salary_is_replaced_by_the_profile_line_in_order():
    gen = _gen(HH_WRONG)
    out = gen.cover_letter(RU_VACANCY, Profile(**PROFILE), cfg=_cfg())
    assert "200 000" not in out
    assert out.count("з/п") == 1 and "По з/п - рассматриваю от 150 000 ₽/мес." in out
    lines = [ln for ln in out.split("\n") if ln.strip()]
    salary = next(i for i, ln in enumerate(lines) if "з/п" in ln)
    assert "рассматриваю удаленную, полную занятость" in lines[salary + 1].replace("ё", "е").lower() and "Ереван" in lines[salary + 2]
    assert lines[salary + 3].startswith("Если профиль подходит")


def test_hh_english_letter_gets_an_english_line_in_profile_currency():
    gen = _gen("Hello!\n\nI have six years in recruiting.\n\nFrom 5000 USD/month.\n\nHappy to talk if my profile fits.")
    out = gen.cover_letter(EN_VACANCY, Profile(**PROFILE), cfg=_cfg())
    assert "Salary expectations: from 2000 USD/month." in out and "5000" not in out and "з/п" not in out


def test_hh_salary_inside_a_sentence_triggers_one_regeneration():
    inline = ("Здравствуйте!\n\nРаботаю шесть лет в рекрутменте, веду полный цикл найма, и мои ожидания по з/п составляют "
              "от 200 000 рублей в месяц на руки.\n\nДавайте созвонимся.")
    clean = "Здравствуйте!\n\nРаботаю шесть лет в рекрутменте.\n\nДавайте созвонимся."
    gen = _gen(inline, clean)
    out = gen.cover_letter(RU_VACANCY, Profile(**PROFILE), cfg=_cfg())
    assert gen._call.call_count == 2 and "200 000" not in out and "По з/п - рассматриваю от 150 000 ₽/мес." in out
    assert "Do not mention salary" in gen._call.call_args_list[1].args[1]


@pytest.mark.parametrize("flag, vacancy", [(False, RU_VACANCY), (True, RU_VACANCY + " Зарплата: 200 000 ₽")])
def test_no_line_when_flag_off_or_vacancy_states_salary(flag, vacancy):
    gen = _gen(HH_WRONG)
    out = gen.cover_letter(vacancy, Profile(**{**PROFILE, "letter_include_salary": flag}), cfg=_cfg())
    assert "з/п" not in out and "200 000 ₽/мес" not in out.replace("Зарплата: 200 000 ₽", "")


def test_tg_model_salary_is_replaced_and_language_follows_the_letter():
    gen = _gen("Hi,\n\nSenior recruiter with 6 years.\n\nFrom 9000 USD/month.\n\nCV attached.")
    out = gen.outreach_draft(EN_VACANCY, Profile(**PROFILE), with_signature=False, doubts=[], cfg=_cfg()).text
    assert "9000" not in out and out.count("Salary expectations") == 1 and "from 2000 USD/month" in out
    assert out.rstrip().endswith("from 2000 USD/month.")        # TG: строка з/п — после фразы про CV


def test_tg_russian_line_for_russian_letter():
    gen = _gen("Здравствуйте!\n\nРекрутёр, шесть лет.\n\nПо з/п от 350 000 ₽.\n\nРезюме во вложении.")
    out = gen.outreach_draft(RU_VACANCY, Profile(**PROFILE), with_signature=False, doubts=[], cfg=_cfg()).text
    assert "350 000" not in out and "По з/п - рассматриваю от 150 000 ₽/мес." in out
