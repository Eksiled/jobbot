"""#262: строки-пометки, обработка чисел и название вакансии в представлении."""
import random
from datetime import date

from core import letter_build as lb

TODAY = date(2026, 11, 18)


def test_note_lines_are_excluded_and_number_lines_are_stripped():
    cv = "\n".join([
        "Product Owner / разработка · действующая версия со стороны соискателя, дальнейшее развитие",     # пометка
        "Full-cycle recruitment: от снятия профиля до выхода кандидата в команду заказчика",              # нет глагола, но это описание (15а): берём
        "Личный результат: 2-3 оффера в месяц на hard-to-fill ролях и других позициях",                     # числа
        "Координировал команду из восьми разработчиков и тестировщиков для продуктовой компании",         # число словом, не цифра
        "Поддерживал L2 и Web3 интеграции для внутренних продуктовых команд компании",                    # L2/Web3 не числа
        "Ran intake meetings with hiring managers and refined candidate profiles every week",
    ])
    facts = lb.cv_facts(cv)
    assert [f.number for f in facts] == [2, 3, 4, 5, 6]
    assert facts[1].stripped and not lb._STANDALONE_NUMBER.search(facts[1].text)
    assert not lb.cv_facts("Личный результат: 66% acceptance rate на сложных вакансиях и других позициях")
    assert lb.is_note_line("Product Owner / разработка · действующая версия") and not lb.is_note_line("Вёл подбор целиком")


def test_introduction_has_vacancy_title_verbatim_or_neutral_in_both_languages():
    cfg = lb.BuilderConfig()
    for seed in range(12):
        ru = lb.introduction("Иван", "Recruiter", None, True, "Менеджер проектов (HR)", cfg, random.Random(seed))
        assert "«Менеджер проектов (HR)»" in ru and "Меня зовут Иван, я Recruiter." in ru
        en = lb.introduction("Ivan", "Recruiter", 3, False, "Talent Partner", cfg, random.Random(seed))
        assert '"Talent Partner"' in en and "3 years" in en
        neutral = lb.introduction("Иван", "Recruiter", None, True, "", cfg, random.Random(seed))
        assert "ваш" in neutral and "«" not in neutral
    firsts = {lb.introduction("Иван", "R", None, True, "X", cfg, random.Random(i)).split(" ")[0] for i in range(40)}
    assert "Меня" in firsts and len(firsts) > 2                      # порядок и формулировка меняются


def test_verified_title_only_verbatim_from_the_post():
    post = "#vacancy\nИщем Senior   Recruiter в команду.\nУдалённо"
    assert lb.verified_title("Senior Recruiter", post) == "Senior Recruiter"
    assert lb.verified_title(" «senior recruiter» ", post) == "senior recruiter"
    assert lb.verified_title("Lead Recruiter", post) == ""
    assert lb.verified_title("", post) == "" and lb.verified_title("x" * 200, "x" * 300) == ""


def test_build_letter_puts_title_into_introduction():
    cv = "Закрывал вакансии по бэкенду и дата-науке для продуктовых команд.\n"
    kw = dict(russian=True, name="Иван", headline="Senior IT Recruiter", cv_text=cv, vacancy_text="", vacancy_title="Рекрутер",
              paraphrase=lambda f, p: "x", evidence=[], today=TODAY, cfg=lb.BuilderConfig())
    letter, _ = lb.build_letter(rng=random.Random(1), title="Рекрутер (IT)", **kw)
    assert "«Рекрутер (IT)»" in letter.split("\n\n")[1]
    letter2, _ = lb.build_letter(rng=random.Random(1), title="", **kw)
    assert "«" not in letter2.split("\n\n")[1] and "ваш" in letter2.split("\n\n")[1]
