"""B98 (#182): письмо всегда на языке вакансии — определение языка, фильтр оборотов тона, повтор генерации."""

from unittest.mock import Mock

import pytest

from core.config import Config, Profile
from core.letter_lang import (
    final_is_russian,
    language_rule,
    text_language,
    tone_for_language,
    tone_items_for_language,
    wrong_language,
)
from core.text_gen import TextGen, localize_cv_phrase
from core.voice import Tone

RU_VACANCY = "Ищем рекрутера в крипто-компанию: полный цикл подбора, удалённо, английский от B2."
EN_VACANCY = "We are hiring a recruiter for a crypto company: full cycle hiring, remote, English B2."
RU_LETTER = ("Здравствуйте! Шесть лет в IT-рекрутинге, закрывал роли в web3 и крипто.\n\n"
             "Вёл команду из четырёх рекрутеров и закрывал по 12 офферов в месяц.\n\nБуду рад созвону.")
EN_LETTER = ("Hi! Six years in IT recruiting, closed roles in web3 and crypto.\n\n"
             "I led a team of four recruiters and closed 12 offers a month.\n\nLooking forward to it!")
# английский текст + русская фраза про резюме (T1 из прогона 16.11)
EN_WITH_RU_CV = ("Hi, I'm a recruiter with 6 years in IT hiring, mostly hard-to-fill roles in crypto and web3.\n\n"
                 "At a Web3 product I led hiring for the CIS market and closed Solidity, Go and DevOps roles.\n\n"
                 "Резюме во вложении.")
TONE = Tone("casual", "medium", "rare", "mixed", "male", ("как то совсем туго",), ("Крч", "Hi"),
            ("буду признателен", "Looking forward to it!"))


@pytest.mark.parametrize(("text", "expected"), [
    (RU_LETTER, "ru"), (EN_LETTER, "en"), (EN_WITH_RU_CV, "en"),
    ("Шесть лет подбора в Web3 через ATS, X-Ray, GitHub и нетворк, закрывал роли быстро", "ru"),
    ("https://t.me/x @someone", None), ("", None), (None, None), ("Draft", None), ("12 345 :D", None),
])
def test_text_language(text, expected):
    assert text_language(text) == expected


def test_wrong_language_none_is_not_a_verdict():
    assert wrong_language(EN_LETTER, True) and wrong_language(RU_LETTER, False)
    assert not wrong_language(RU_LETTER, True) and not wrong_language(EN_LETTER, False)
    assert not wrong_language("Draft", True) and not wrong_language("", False)   # язык не определился


def test_final_language_follows_text_then_vacancy():
    assert final_is_russian(EN_WITH_RU_CV, True) is False
    assert final_is_russian(RU_LETTER, False) is True
    assert final_is_russian("Draft", True) is True and final_is_russian("Draft", False) is False


def test_tone_items_filtered_by_language():
    items = ("Hi", "Крч", "Looking forward to it!", ":D", "буду признателен")
    assert tone_items_for_language(items, True) == ("Крч", ":D", "буду признателен")
    assert tone_items_for_language(items, False) == ("Hi", "Looking forward to it!", ":D")


def test_tone_for_language_keeps_other_fields_and_none():
    assert tone_for_language(None, True) is None
    ru = tone_for_language(TONE, True)
    assert ru.openings == ("Крч",) and ru.closings == ("буду признателен",)
    assert (ru.formality, ru.gender, ru.address) == (TONE.formality, TONE.gender, TONE.address)
    assert TONE.openings == ("Крч", "Hi")   # исходный тон не изменён
    en = tone_for_language(TONE, False)
    assert en.openings == ("Hi",) and en.phrases == () and en.closings == ("Looking forward to it!",)


def test_language_rule_names_language():
    assert "русский" in language_rule(True) and "English" in language_rule(False)


@pytest.mark.parametrize(("text", "russian", "expected"), [
    ("Резюме во вложении.", False, "CV attached."),
    ("Hi.\n\nМогу прислать резюме.", False, "Hi.\n\nHappy to send my CV."),
    ("Hi, могу прислать резюме.", False, "Hi, happy to send my CV."),
    ("CV attached.", True, "Резюме во вложении."),
])
def test_localize_cv_phrase_both_directions(text, russian, expected):
    assert localize_cv_phrase(text, russian) == expected


def _gen(*drafts):
    gen = TextGen("ollama", "generation", "relevance")
    gen.recruiter_doubts = Mock(return_value=[])
    gen.fallback = None
    gen._draft = Mock(side_effect=list(drafts))
    return gen


@pytest.mark.parametrize("method", ["cover_letter", "outreach"])
def test_russian_vacancy_wrong_language_letter_is_regenerated_once(method):
    """Баг B98: на русскую вакансию пришло английское письмо — без фикса оно уходило как есть."""
    gen = _gen(EN_LETTER, RU_LETTER)
    result = getattr(gen, method)(RU_VACANCY, Profile(), cfg=Config(), tone=None)
    assert gen._draft.call_count == 2
    assert "Здравствуйте" in result and "Looking forward" not in result
    assert "ЯЗЫК ПИСЬМА" in gen._draft.call_args_list[1].args[0]


def test_english_vacancy_russian_letter_is_regenerated_once():
    gen = _gen(RU_LETTER, EN_LETTER)
    assert "Looking forward" in gen.cover_letter(EN_VACANCY, Profile(), cfg=Config(), tone=None)
    assert "LETTER LANGUAGE" in gen._draft.call_args_list[1].args[0]


def test_language_retry_is_single_and_keeps_letter_when_still_wrong():
    gen = _gen(EN_LETTER, EN_LETTER, EN_LETTER)
    gen.cover_letter(RU_VACANCY, Profile(), cfg=Config(), tone=None)
    assert gen._draft.call_count == 2


def test_language_retry_failure_keeps_first_letter():
    gen = _gen(EN_LETTER, RuntimeError("offline"))
    assert "Looking forward" in gen.cover_letter(RU_VACANCY, Profile(), cfg=Config(), tone=None)


def test_undetected_language_is_not_a_verdict():
    gen = _gen("Draft")
    gen.cover_letter(RU_VACANCY, Profile(), cfg=Config(), tone=None)
    assert gen._draft.call_count == 1


def test_matching_language_has_no_retry():
    gen = _gen(RU_LETTER)
    gen.cover_letter(RU_VACANCY, Profile(), cfg=Config(), tone=None)
    assert gen._draft.call_count == 1


@pytest.mark.parametrize("method", ["cover_letter", "outreach"])
def test_prompt_has_language_requirement_and_no_foreign_tone_items(method):
    gen = _gen(RU_LETTER)
    getattr(gen, method)(RU_VACANCY, Profile(), cfg=Config(), tone=TONE)
    prompt = gen._draft.call_args.args[0]
    assert "ЯЗЫК ПИСЬМА: русский" in prompt
    tone_block = prompt.split("ТОН КАНДИДАТА")[1].split("ПРОФИЛЬ")[0]
    assert "«Крч»" in tone_block and "Hi" not in tone_block and "Looking forward" not in tone_block


def test_english_vacancy_prompt_drops_russian_tone_items():
    gen = _gen(EN_LETTER)
    gen.cover_letter(EN_VACANCY, Profile(), cfg=Config(), tone=TONE)
    prompt = gen._draft.call_args.args[0]
    assert "LETTER LANGUAGE" in prompt
    assert "«Hi»" in prompt and "«Крч»" not in prompt and "буду признателен" not in prompt


def test_outreach_cv_phrase_follows_final_letter_language():
    """Английское письмо с русским «Резюме во вложении.» (T1 из прогона 16.11) — фраза по языку письма."""
    gen = _gen(EN_WITH_RU_CV, EN_WITH_RU_CV)   # повтор по языку тоже вернул английское
    text = gen.outreach_draft(RU_VACANCY, Profile(), with_signature=False, has_cv=True, cfg=Config(), tone=None).text
    assert "CV attached" in text and "Резюме" not in text


# ---- повтор по имени компании не должен ронять язык; одна мера «русский текст» ----

def test_company_retry_returning_wrong_language_gets_one_language_retry():
    profile = Profile(experience=[{"company": "Acme"}])
    leak = RU_LETTER + "\nРаботал в Acme."
    gen = _gen(leak, EN_LETTER, RU_LETTER)
    result = gen.cover_letter(RU_VACANCY, profile, cfg=Config(), tone=None)
    assert gen._draft.call_count == 3
    assert "Здравствуйте" in result and "Acme" not in result
    last = gen._draft.call_args_list[2].args[0]
    assert "ЯЗЫК ПИСЬМА" in last and "Never include these forbidden names" in last   # третий вызов несёт обе причины


def test_language_then_company_each_retry_once():
    profile = Profile(experience=[{"company": "Acme"}])
    gen = _gen(EN_LETTER, RU_LETTER + "\nРаботал в Acme.", RU_LETTER)
    gen.cover_letter(RU_VACANCY, profile, cfg=Config(), tone=None)
    assert gen._draft.call_count == 3   # язык → имя; второго повтора по языку нет (письмо уже русское)


def test_russian_letter_with_english_terms_is_not_wrong_language():
    """Русское письмо, где букв латиницы больше, чем кириллицы (названия инструментов): одна мера, повтора нет."""
    letter = ("Подбирал людей через StackOverflow, Greenhouse, Workable и LinkedIn; закрыл роли в DevOps за срок. "
              "Работаю с Telegram.")
    cyrillic = sum(ch.isalpha() and ch.lower() in "абвгдеёжзийклмнопрстуфхцчшщъыьэюя" for ch in letter)
    latin = sum(ch.isascii() and ch.isalpha() for ch in letter)
    assert latin > cyrillic                      # по буквам текст «английский»
    assert text_language(letter) == "ru" and not wrong_language(letter, True)
    gen = _gen(letter)
    gen.cover_letter(RU_VACANCY, Profile(), cfg=Config(), tone=None)
    assert gen._draft.call_count == 1


def test_one_russian_measure_for_vacancy_letter_and_doubts():
    from core.letter_lang import DOUBT_RUSSIAN_SHARE, is_russian
    assert is_russian(RU_VACANCY) and not is_russian(EN_VACANCY) and not is_russian("")
    assert is_russian("нет опыта в Workday и SAP", DOUBT_RUSSIAN_SHARE)
    assert not is_russian("https://x.ru/страница @хэндл")   # ссылки и @ не считаются
    assert text_language(RU_LETTER) == ("ru" if is_russian(RU_LETTER) else "en")
