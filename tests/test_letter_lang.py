"""B98 (#182): письмо на языке вакансии — определение языка (чистые функции; повтор генерации ушёл вместе со старым письмом, #262)."""

import pytest

from core.letter_lang import text_language, wrong_language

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


def test_russian_letter_with_english_terms_is_not_wrong_language():
    """Русское письмо, где букв латиницы больше, чем кириллицы (названия инструментов): одна мера, повтора нет."""
    letter = ("Подбирал людей через StackOverflow, Greenhouse, Workable и LinkedIn; закрыл роли в DevOps за срок. "
              "Работаю с Telegram.")
    cyrillic = sum(ch.isalpha() and ch.lower() in "абвгдеёжзийклмнопрстуфхцчшщъыьэюя" for ch in letter)
    latin = sum(ch.isascii() and ch.isalpha() for ch in letter)
    assert latin > cyrillic                      # по буквам текст «английский»
    assert text_language(letter) == "ru" and not wrong_language(letter, True)


def test_one_russian_measure_for_vacancy_letter_and_doubts():
    from core.letter_lang import DOUBT_RUSSIAN_SHARE, is_russian
    assert is_russian(RU_VACANCY) and not is_russian(EN_VACANCY) and not is_russian("")
    assert is_russian("нет опыта в Workday и SAP", DOUBT_RUSSIAN_SHARE)
    assert not is_russian("https://x.ru/страница @хэндл")   # ссылки и @ не считаются
    assert text_language(RU_LETTER) == ("ru" if is_russian(RU_LETTER) else "en")
