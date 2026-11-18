"""#262 (прототип): is_discrepancy у судьи, ложные срабатывания правила 9а, заглавная в названии, повтор оборотов."""
import json
import random
from datetime import date

from core import letter_build as lb
from core import letter_gen

TODAY = date(2026, 11, 18)


def _judge(*issues, ok=False):
    return json.dumps({"ok": ok, "issues": list(issues)})


def test_judge_rejects_only_on_true_discrepancy_of_three_classes():
    real = {"class": 3, "text": "со стороны соискателя заменено на со стороны разработки", "is_discrepancy": True}
    assert lb.parse_judge(_judge(real)) == ["класс 3 (подмена смысла): со стороны соискателя заменено на со стороны разработки"]
    flagged_false = {"class": 1, "text": "пропущен домен trading", "is_discrepancy": False}
    assert lb.parse_judge(_judge(flagged_false)) == []                                    # ok=false, но расхождения нет
    assert lb.parse_judge(_judge(flagged_false, real))[0].startswith("класс 3")           # хотя бы одно настоящее — отказ
    self_neg = {"class": 1, "text": "пропущен домен trading, но это пропуск деталей, не расхождение", "is_discrepancy": True}
    assert lb.parse_judge(_judge(self_neg)) == []                                         # самоотрицание — не отказ, даже при true
    assert lb.parse_judge(_judge({"class": 1, "text": "Omission of detail, not a discrepancy", "is_discrepancy": True})) == []
    assert lb.parse_judge(_judge({"class": 2, "text": "вёл вместо координировал"}))[0].startswith("класс 2")    # нет поля = true
    assert lb.parse_judge(_judge({"class": 1, "text": "x", "is_discrepancy": True}, ok=True))[0].startswith("класс 1")
    assert lb.parse_judge(_judge(ok=False)) == ["расхождение не названо"]
    assert lb.parse_judge(_judge(ok=True)) == []


def test_judge_prompt_asks_for_is_discrepancy():
    assert '"is_discrepancy"' in letter_gen.judge_prompt("a", "b")


def test_note_rule_no_false_positives_from_latin_words_and_nouns():
    not_facts = [
        "Независимый HR Tech-проект - AI Matching Platform",                                               # «Matching» не глагол; заголовок
        "RaaS (внутренний проект Codex Optimus) - настройка операционной модели и AI-сорсинга для клиентов",  # заголовок с « - »
    ]
    descriptions = [          # 15а: описание без глагола берётся (длиннее 6 слов, без разделителя-заголовка)
        "Домен: IT-рекрутмент, Executive Search, FinTech, Crypto, HFT, iGaming, C-level и другие области",
        "Построение и масштабирование hiring-функций, ATS, KPI, скоркарты для компаний",
        "Project / Delivery Management: сбор и декомпозиция требований, приоритизация backlog, roadmap",
        "HR Tech & Recruitment Operations: аудит AS-IS, проектирование процессов, миграция и настройка ATS",
    ]
    facts = [
        "Реализован Job Seeker Agent: сбор вакансий через Playwright, сопоставление вакансий с профилем",
        "Закрывал Smart Contract Engineers, Backend и DevOps для клиентов из финтеха",
        "Разрабатываю два независимых продуктовых сценария на базе общего датасета",
        "Ran intake meetings with hiring managers and refined candidate profiles every week",
    ]
    assert [lb.cv_facts(x) == [] for x in not_facts] == [True] * len(not_facts)
    assert [len(lb.cv_facts(x)) for x in descriptions] == [1] * len(descriptions)
    assert [len(lb.cv_facts(x)) for x in facts] == [1, 1, 1, 1]


def test_title_first_letter_capital():
    cfg = lb.BuilderConfig()
    for seed in range(6):
        assert "«Рекрутер»" in lb.introduction("Иван", "R", None, True, "рекрутер", cfg, random.Random(seed))
    assert '"Senior recruiter"' in lb.introduction("Ivan", "R", None, False, "senior recruiter", cfg, random.Random(1))


def test_repeated_phrase_and_same_opening_with_preposition():
    assert lb.repeated_phrase("Раньше этого не было, я добавил отчётность.", ["Внедрил практики. Раньше этого не было."]) != ""
    assert lb.repeated_phrase("Ввёл оценку задач.", ["Ввёл единый порядок сбора."]) == ""
    assert lb.opening_problem("С нуля выстроил backlog.", ["С нуля завёл синхронизации."]).startswith("начало как у соседнего")
    assert lb.opening_problem("Ввёл оценку.", ["Ввёл порядок."]).startswith("начало как у соседнего")


def test_build_letter_retries_when_phrase_repeats():
    cv = "Внедрил оценку задач в story points для команды.\nВвёл регулярные синхронизации и отчётность для команды.\n"
    facts = lb.cv_facts(cv)
    seen = {}

    def paraphrase(fact, problems):
        seen.setdefault(fact.number, []).append(list(problems))
        if fact.number == 1:
            return "Задал оценку задач. Раньше этого не было."
        return ("Наладил синхронизации. Раньше этого не было." if not problems else "Наладил синхронизации и отчётность.")

    letter, report = lb.build_letter(
        russian=True, name="Иван", headline="Recruiter", cv_text=cv, vacancy_text="", vacancy_title="Рекрутер", paraphrase=paraphrase,
        evidence=facts, today=TODAY, cfg=lb.BuilderConfig(), rng=random.Random(1))
    assert any(x.startswith("оборот уже был") for x in seen[2][1]) and letter.count("Раньше этого не было") == 1


def test_builder_config_cross_validation():
    import pytest

    from core.config import LettersBuilderCfg
    LettersBuilderCfg()
    with pytest.raises(ValueError, match="strength_steps"):
        LettersBuilderCfg(strength_steps=[[70, 5]], max_evidence=3)
    with pytest.raises(ValueError, match="strength_steps"):
        LettersBuilderCfg(strength_steps=[[70, 0]])
    with pytest.raises(ValueError, match="length_caps"):
        LettersBuilderCfg(length_caps={"short": 0, "medium": 2})
    with pytest.raises(ValueError, match="length_default"):
        LettersBuilderCfg(length_default="huge")


def test_builder_config_threshold_and_caps_above_max_evidence():
    import pytest

    from core.config import LettersBuilderCfg
    with pytest.raises(ValueError, match="strength_steps"):
        LettersBuilderCfg(strength_steps=[[150, 2]])
    with pytest.raises(ValueError, match="max_evidence"):
        LettersBuilderCfg(length_caps={"short": 1, "medium": 2, "long": 9})


def test_self_emphasis_only_when_in_source():
    cfg = lb.BuilderConfig()
    src = "Вёл заказчика от брифа до оффера"
    assert "сам" in lb.self_emphasis_hits("Вел заказчика сам, от первого брифа до оффера.", src)
    assert any("усилитель не из CV" in p and "сам" in p for p in lb.check_paragraph("Вел заказчика сам, от первого брифа до оффера.", src, "", cfg))
    assert lb.self_emphasis_hits("Лично закрыл вакансии по бэкенду.", "Лично закрыл вакансии по бэкенду") == []
    assert lb.self_emphasis_hits("Разбирал самый сложный случай, само собой.", "Разбирал сложные случаи") == []      # граница слова
    assert lb.self_emphasis_hits("I handled it myself.", "Handled hiring for the team") == ["myself"]
    assert lb.self_emphasis_hits("I handled it myself.", "Handled it myself for the team") == []
    assert "лично" in lb.BuilderConfig.from_mapping({"self_emphasis": ["лично"]}).self_emphasis


def test_paraphrase_prompt_forbids_self_emphasis():
    from core import letter_gen
    assert "самостоятельно" in letter_gen.paraphrase_prompt(lb.Fact(1, "Вёл заказчика"), True, "манера", [])
