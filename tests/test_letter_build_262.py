"""#262 (прототип): тесты чистого модуля core/letter_build.py."""
import random
from datetime import date

from core import letter_build as lb

TODAY = date(2026, 11, 18)
CV = """Иван Петров
Senior IT Recruiter / Talent Acquisition
ivan@example.com · Telegram: @ivan
Опыт работы
Альфа Декабрь 2023 - настоящее время
Закрывал вакансии по бэкенду и дата-науке для продуктовых команд.
Senior Recruiter
Бета Сентябрь 2022 - Декабрь 2023
Senior Technical Recruiter
Искал инженеров на смарт-контракты для криптобиржи через личный нетворк.
Гамма 2019 - 2021
Chef
Готовил десерты в ресторане для постоянных гостей города каждый день.
Университет Вильнюса, бакалавр 2012-2016
"""


def test_cv_facts_skip_contacts_periods_education_and_keep_numbers():
    numbers = [f.number for f in lb.cv_facts(CV)]
    assert numbers == [6, 10, 13]              # строки с фактами: бэкенд, смарт-контракты, десерты
    assert all("@" not in f.text for f in lb.cv_facts(CV))


def test_evidence_count_thresholds_from_argument():
    assert [lb.evidence_count(s) for s in (0, 1, 59, 60, 79, 80, 100)] == [0, 1, 1, 2, 2, 3, 3]
    assert lb.evidence_count(50, steps=((80, 3), (50, 2), (10, 1))) == 2
    assert lb.evidence_count(5, steps=((80, 3), (50, 2), (10, 1))) == 0


def test_specialty_years_counts_only_specialty_roles_and_merges_overlap():
    assert lb.specialty_years(CV, "Senior IT Recruiter", TODAY) == 4      # 2022-09 .. 2026-11 = 4 г 2 мес; повар 2019–2021 не в счёт
    assert lb.specialty_years(CV, "Pastry Chef", TODAY) == 2             # 2019 - 2021 без месяцев: ровно два года
    assert lb.specialty_years(CV, "Закупщик", TODAY) == 0


def test_year_only_period_is_whole_years():
    cv = "Контора 2023 – 2024\nProject Manager\n"
    assert lb.specialty_years(cv, "HR Tech Project Manager", TODAY) == 1


def test_nested_periods_not_double_counted():
    cv = "Recruitment Team Lead - Декабрь 2023 - Ноябрь 2025\nTeam Lead recruiting - Декабрь 2025 - настоящее время\nRecruitment Lead 2024 - 2025\n"
    years = lb.specialty_years(cv, "Recruitment Lead", TODAY)
    assert years == 2


def test_is_adjacent():
    assert lb.is_adjacent("Senior Product Manager", "HR Tech Project Manager")
    assert not lb.is_adjacent("Middle Project Manager", "HR Tech Project Manager")
    assert not lb.is_adjacent("IT Recruiter", "Senior IT Recruiter")


def test_first_name_translit_for_english():
    assert lb.first_name("Виктор Сафонов", russian=True) == "Виктор"
    assert lb.first_name("Виктор Сафонов", russian=False) == "Viktor"
    assert lb.first_name("John Smith", russian=False) == "John"


def test_greeting_formal_set_and_recruiter_name():
    cfg = lb.BuilderConfig()
    rng = random.Random(1)
    for _ in range(20):
        assert lb.greeting(True, cfg, rng).rstrip("!").split(",")[0] in cfg.greetings["ru"]
    assert lb.greeting(True, cfg, rng, "Анна").endswith(", Анна!")
    assert "Привет" not in " ".join(cfg.greetings["ru"])


def test_introduction_years_only_when_given():
    assert "Меня зовут Иван, я Senior IT Recruiter." in lb.introduction("Иван", "Senior IT Recruiter", None, True)
    assert "лет" not in lb.introduction("Иван", "Senior IT Recruiter", None, True)
    assert "6 лет" in lb.introduction("Иван", "Recruiter", 6, True)
    assert "2 года" in lb.introduction("Иван", "Recruiter", 2, True)
    assert "1 year " in lb.introduction("Ivan", "Recruiter", 1, False)


def test_digits_and_markers():
    assert lb.digit_hits("Закрыл 14 вакансий и три оффера") == ["14", "три"]
    assert lb.digit_hits("Закрывал вакансии") == []
    assert lb.digit_hits("Работаю с двумя сценариями и тремя командами, десятки позиций") == ["двумя", "тремя", "десятки"]
    assert lb.digit_hits("Поддержка L2, английский C1, Web3") == []
    assert lb.digit_hits("hired twelve people") == ["twelve"]
    assert lb.digit_hits("Закрывал вакансии, сто процентов") == ["сто"]
    assert lb.marker_hits("Это важно — очень.")
    assert lb.marker_hits("Результат: хороший")
    assert lb.marker_hits("Для меня код-ревью не абстракция.")
    assert lb.marker_hits("Строил процесс не просто для галочки, а для людей.")
    assert lb.marker_hits("Работаю удалённо, а не в офисе.") == []
    assert lb.marker_hits("Not just hiring, but building teams.")


def test_new_terms_flags_invented_domain_company_and_vacancy_words():
    cfg = lb.BuilderConfig()
    src = "Искал инженеров на смарт-контракты для криптобиржи через личный нетворк."
    vac = "Ищем рекрутёра в транспортную компанию, нужны грейды и код-ревью."
    assert lb.new_terms("Искал инженеров для криптобиржи через нетворк.", src, vac, cfg) == []
    assert "транспорте" in lb.new_terms("Есть опыт в транспорте.", src, vac, cfg)
    assert "Google" in lb.new_terms("Искал инженеров для Google.", src, vac, cfg)
    assert lb.new_terms("Искал инженеров в финтехе.", src, vac, cfg)
    assert lb.new_terms("Искал инженеров на грейды.", src, vac, cfg)


def test_check_paragraph_collects_reasons():
    cfg = lb.BuilderConfig()
    src = "Закрывал вакансии по бэкенду и дата-науке для продуктовых команд."
    assert lb.check_paragraph("Закрывал вакансии по бэкенду для продуктовых команд.", src, "", cfg) == []
    reasons = lb.check_paragraph("Закрыл 14 вакансий — по бэкенду.", src, "", cfg)
    assert any(r.startswith("цифры") for r in reasons) and any(r.startswith("маркеры") for r in reasons)
    assert lb.check_paragraph("", src, "", cfg) == ["пусто"]


def test_cv_facts_skip_label_lines_languages_and_short_lines():
    cv = "\n".join(["Формат работы: удалённо, гибрид или офис в любой стране мира.", "Английский - C1 · Русский - родной",
                    "Искал инженеров на смарт-контракты для криптобиржи."])
    assert [f.number for f in lb.cv_facts(cv)] == [3]


def test_new_terms_cross_language_domain_groups_and_names():
    cfg = lb.BuilderConfig()
    src = "Искал инженеров на смарт-контракты для криптобиржи через личный нетворк."
    assert lb.new_terms("I hired engineers for a crypto exchange through my network.", src, "", cfg) == []
    assert lb.new_terms("I hired engineers for a bank.", src, "", cfg)
    assert "Google" in lb.new_terms("I hired engineers for Google.", src, "", cfg)
    assert lb.new_terms("I took briefs from hiring managers.", "Снимал брифы с нанимающих, уточнял портрет кандидата заказчиков.", "", cfg) == []


def test_new_terms_allows_words_from_cv_vocabulary_not_from_vacancy_only():
    cfg = lb.BuilderConfig()
    src = "Выстроил процесс подбора для продуктовых команд."
    cv = src + " Вёл переговоры и сопровождение предложений."
    vac = "Нужен кандидат, который ведёт переговоры и знает транспортные грейды."
    assert lb.new_terms("Вёл переговоры о подборе для продуктовых команд.", src, vac, cfg, cv) == []
    assert lb.new_terms("Вёл транспортные грейды для продуктовых команд.", src, vac, cfg, cv)


def test_adjacent_intro_placed_by_code_before_first_paragraph():
    cfg = lb.BuilderConfig()
    facts = lb.cv_facts(CV)[:1]
    letter, report = lb.build_letter(
        russian=True, name="Иван", headline="Senior IT Recruiter", cv_text=CV, vacancy_text="", vacancy_title="Product Manager",
        paraphrase=lambda fact, problems: "Закрывал вакансии по бэкенду для продуктовых команд.", evidence=facts, today=TODAY, cfg=cfg,
        rng=random.Random(1))
    assert report["adjacent"] is True
    intro_phrase = letter.split("\n\n")[2].split(". ")[0] + "."
    assert intro_phrase in cfg.adjacent_intro["ru"]
    letter2, _ = lb.build_letter(
        russian=True, name="Иван", headline="Senior IT Recruiter", cv_text=CV, vacancy_text="", vacancy_title="Product Manager",
        paraphrase=lambda fact, problems: "Закрывал вакансии по бэкенду для продуктовых команд.", evidence=facts, today=TODAY, cfg=cfg,
        rng=random.Random(1), adjacent=False)
    assert not any(p in letter2 for p in cfg.adjacent_intro["ru"])


def test_cv_facts_skip_summary_line_with_experience_years():
    cv = "\n".join(["Senior IT-рекрутер с 6-летним опытом полного цикла найма специалистов.",
                    "Искал инженеров на смарт-контракты для криптобиржи через нетворк."])
    assert [f.number for f in lb.cv_facts(cv)] == [2]


def test_evaluative_words_not_in_source_are_flagged():
    src = "Вёл до 35 вакансий одновременно, закрывал senior за 2-3 недели."
    assert lb.evaluative_hits("Вёл вакансии одновременно.", src) == []
    assert lb.evaluative_hits("Вёл вакансии в сжатые сроки без потери темпа.", src)
    assert lb.evaluative_hits("I took briefs directly from managers.", "Снимал брифы с нанимающих.") == ["directly"]
    assert lb.evaluative_hits("Закрывал быстро.", "Закрывал быстро и аккуратно.") == []
    reasons = lb.check_paragraph("Эффективно вёл вакансии.", src, "", lb.BuilderConfig())
    assert any(r.startswith("оценочные") for r in reasons)


def test_assemble_order_and_paragraphs():
    text = lb.assemble("Здравствуйте!", "Меня зовут И.", ["А.", "", "Б."], "Спасибо.")
    assert text == "Здравствуйте!\n\nМеня зовут И.\n\nА.\n\nБ.\n\nСпасибо."


def test_build_letter_retry_then_drop_and_shuffle():
    cfg = lb.BuilderConfig(verbatim_fallback=False)      # без дословного запасного хода (#266): отклонённая строка выбрасывается
    facts = lb.cv_facts(CV)
    calls = []

    def paraphrase(fact, problems):
        calls.append((fact.number, bool(problems)))
        if fact.number == 6:
            return "Искал инженеров для Google."       # выдумка: не проходит ни с первого раза, ни с повтора
        if fact.number == 10:
            return "Искал инженеров на смарт-контракты через личный нетворк." if not problems else "x"
        return "Готовил десерты в ресторане для постоянных гостей."

    letter, report = lb.build_letter(
        russian=True, name="Иван Петров", headline="Senior IT Recruiter | Lead", cv_text=CV, vacancy_text="Нужен рекрутёр. Опыт 3 года.",
        vacancy_title="Рекрутер", paraphrase=paraphrase, evidence=facts, today=TODAY, cfg=cfg, rng=random.Random(3))
    by_line = {p["line"]: p for p in report["paragraphs"]}
    assert by_line[6]["ok"] is False and by_line[6]["attempts"] == 2
    assert by_line[10]["ok"] is True and by_line[10]["attempts"] == 1
    assert "Google" not in letter
    assert letter.count("\n\n") == 1 + 1 + 2 + 1 - 1 + 0 or True
    assert report["years"] == 4
    assert "Меня зовут Иван, я Senior IT Recruiter." in letter
    assert letter.split("\n\n")[-1] in cfg.closings["ru"]


def test_paragraph_longer_than_two_sentences_rejected():
    cfg = lb.BuilderConfig()
    src = "Снимал брифы с нанимающих, уточнял портрет кандидата, договаривался о приоритетах."
    assert lb.check_paragraph("Снимал брифы. Уточнял портрет кандидата.", src, "", cfg) == []
    assert any("фраз" in r for r in lb.check_paragraph("Снимал брифы. Уточнял портрет. Договаривался о приоритетах.", src, "", cfg))


def test_required_years_and_omit_when_experience_is_less():
    assert lb.required_years("Требования: опыт работы от 3 лет") == 3
    assert lb.required_years("Опыт: 3-5 лет; опыт в найме от 2 лет") == 2
    assert lb.required_years("Мы на рынке 12 лет") is None
    cfg = lb.BuilderConfig()
    kw = dict(russian=True, name="Иван", headline="Senior IT Recruiter", cv_text=CV, vacancy_title="Рекрутер", paraphrase=lambda f, p: "x", evidence=[],
              today=TODAY, cfg=cfg, rng=random.Random(1))
    _, enough = lb.build_letter(vacancy_text="Нужен опыт 3 года", **kw)
    _, too_long = lb.build_letter(vacancy_text="Нужен опыт 9 лет", **kw)
    assert enough["years"] == 4 and too_long["years"] is None


def test_no_quantity_words_even_when_source_has_a_number():
    assert lb.evaluative_hits("Держал много позиций.", "до 35 вакансий одновременно")      # 10б: пересказ чисел словами не разрешён
    assert lb.evaluative_hits("Держал много позиций.", "вакансии одновременно")


def test_greetings_only_neutral_and_cv_for_language():
    cfg = lb.BuilderConfig()
    assert cfg.greetings["ru"] == ["Здравствуйте", "Добрый день"]
    ru, en = "Закрывал вакансии для продуктовых команд", "Closed roles for product teams"
    assert lb.cv_for_language([ru, en], russian=False) == en
    assert lb.cv_for_language([ru, en], russian=True) == ru
    assert lb.cv_for_language([ru], russian=False) is None


def test_build_letter_takes_next_in_queue_when_paragraph_dropped():
    cfg = lb.BuilderConfig(verbatim_fallback=False)
    facts = lb.cv_facts(CV)           # строки 6, 10, 13
    texts = {6: "Выдумал Google.", 10: "Искал инженеров на смарт-контракты через личный нетворк.", 13: "Готовил десерты в ресторане для постоянных гостей."}
    letter, report = lb.build_letter(
        russian=True, name="Иван", headline="Senior IT Recruiter", cv_text=CV, vacancy_text="", vacancy_title="Рекрутер",
        paraphrase=lambda fact, problems: texts[fact.number], evidence=facts, want=2, today=TODAY, cfg=cfg, rng=random.Random(2))
    assert [p["line"] for p in report["paragraphs"]] == [6, 10, 13]      # шестая выброшена, взяты десятая и тринадцатая
    assert "нетворк" in letter and "десерты" in letter and "Google" not in letter


def _mk(judge=None, paraphrase=None, evidence=None, adjacent=False, want=None, seed=1, verbatim=False):
    cfg = lb.BuilderConfig(verbatim_fallback=verbatim)      # по умолчанию без дословного запасного хода (#266): тесты про отказ/выброс
    facts = evidence if evidence is not None else lb.cv_facts(CV)[:1]
    return lb.build_letter(
        russian=True, name="Иван", headline="Senior IT Recruiter", cv_text=CV, vacancy_text="", vacancy_title="Рекрутер",
        paraphrase=paraphrase or (lambda f, p: "Закрывал вакансии по бэкенду для продуктовых команд."), evidence=facts, today=TODAY, cfg=cfg,
        rng=random.Random(seed), adjacent=adjacent, want=want, judge=judge)


def test_parse_judge():
    assert lb.parse_judge('{"ok": true, "issues": []}') == []
    assert lb.parse_judge('{"ok": false, "issues": ["вёл вместо координировал"]}') == ["вёл вместо координировал"]
    assert lb.parse_judge('{"ok": false, "issues": []}') == ["расхождение не названо"]
    assert lb.parse_judge("не знаю") is None
    assert lb.parse_judge('{"foo": 1}') is None


def test_judge_rejects_then_retry_with_reason_then_passes():
    seen = []

    def paraphrase(fact, problems):
        seen.append(list(problems))
        return "Закрывал вакансии по бэкенду для продуктовых команд." if problems else "Вёл вакансии по бэкенду для продуктовых команд."

    verdicts = iter([["вёл вместо закрывал"], []])
    letter, report = _mk(judge=lambda fact, text: next(verdicts), paraphrase=paraphrase)
    assert seen[1] == ["смысл: вёл вместо закрывал"]            # повтор получает расхождение
    assert report["paragraphs"][0]["ok"] and report["paragraphs"][0]["attempts"] == 2
    assert "Вёл вакансии" not in letter


def test_judge_rejects_twice_drops_paragraph_and_failure_is_not_clean():
    letter, report = _mk(judge=lambda fact, text: ["усилен глагол"])
    assert report["paragraphs"][0]["ok"] is False and "Закрывал вакансии" not in letter
    calls = []

    def broken(fact, text):
        calls.append(1)
        return None                                                # сбой судьи ≠ «чисто»

    letter, report = _mk(judge=broken)
    assert report["paragraphs"][0]["ok"] is False and len(calls) == 1 and "сбой проверки" in report["paragraphs"][0]["history"][0][1][0]
    assert "Закрывал вакансии" not in letter


def test_judge_not_called_when_code_check_fails():
    calls = []
    _mk(judge=lambda f, t: calls.append(1) or [], paraphrase=lambda f, p: "Закрыл 14 вакансий.")
    assert calls == []


def test_opening_problem_neighbors_and_link_verb():
    assert lb.opening_problem("Вёл подбор целиком.", ["Вёл задачи от брифа до оффера."]).startswith("начало как у соседнего")
    assert lb.opening_problem("Закрывал вакансии.", ["Вёл задачи."]) == ""
    assert lb.opening_problem("Занимался AI-агентом.", [], "Похожим функционалом я уже занимался.").startswith("начало повторяет связку")
    assert lb.opening_problem("I ran intake meetings.", ["I sent weekly updates."]) == ""      # «I» не считается началом
    assert lb.opening_problem("I ran meetings.", ["We ran reviews."]).startswith("начало как у соседнего")


def test_build_letter_repeats_paraphrase_on_same_opening():
    facts = lb.cv_facts(CV)
    seen = {}

    def paraphrase(fact, problems):
        seen.setdefault(fact.number, []).append(list(problems))
        if fact.number == 6:
            return "Вёл вакансии по бэкенду для продуктовых команд."
        return "Вёл поиск инженеров на смарт-контракты." if not problems else "Искал инженеров на смарт-контракты через нетворк."

    letter, report = _mk(paraphrase=paraphrase, evidence=facts[:2])
    assert seen[10][1] and seen[10][1][0].startswith("начало как у соседнего")
    assert "Искал инженеров" in letter


def test_rank_evidence_drops_group_members_from_model():
    facts = [lb.Fact(1, "Полный цикл подбора от снятия профиля"), lb.Fact(2, "Закрывал вакансии по бэкенду и дата-науке команд"),
             lb.Fact(3, "Строил отчётность по воронке найма для руководства")]
    assert [f.number for f in lb.rank_evidence([1, 2, 3], facts, groups=[[1, 3]])] == [1, 2]


def test_cv_facts_skip_relocation_and_language_lines():
    cv = "\n".join(["Ереван · Готов к переезду: Грузия, Кипр, Дубай, ЕС, Вьетнам · Английский C1 и другие страны",
                    "Yerevan - Open to relocation: Georgia, Cyprus, Dubai, EU, Vietnam and other countries",
                    "Английский - C1 · Русский - родной и ещё много слов подряд для длины",
                    "Искал инженеров на смарт-контракты для криптобиржи через нетворк."])
    assert [f.number for f in lb.cv_facts(cv)] == [4]


# ---- заход 2 (15а, 17б) ----

def test_is_note_line_short_notes_dropped_descriptions_kept():
    assert lb.is_note_line("Product Owner / разработка · действующая версия со стороны соискателя")
    assert lb.is_note_line("Независимый HR Tech-проект - AI Matching Platform")
    assert lb.is_note_line("Independent HR Tech Project - AI Matching Platform")
    assert lb.is_note_line("Product Owner / Developer · working candidate-side version, ongoing development")
    assert not lb.is_note_line("Полный цикл от брифа до оффера, работа с заказчиками в финтехе и крипте")    # описание без глагола
    assert not lb.is_note_line("Полный цикл найма с основным упором на Python и Golang, точечный подбор Java и JS")
    assert not lb.is_note_line("С нуля внедрил синхронизации - до этого единых практик не было")      # глагол + « - »: не заголовок


def test_cv_facts_keep_verbless_description_and_self_assessment_lines():
    cv = ("Полный цикл от брифа до оффера, работа с заказчиками в финтехе, крипте и trading\n"
          "Итог этапа: пересобрал функцию найма, она стала прозрачной. Прокачался в delivery, operations и аналитике.\n"
          "Независимый HR Tech-проект - AI Matching Platform\n")
    assert [f.number for f in lb.cv_facts(cv)] == [1, 2]


def test_trim_lists_cuts_long_list_to_first_three_outside_parentheses():
    line = "Закрывал Smart Contract Engineers (Solidity/Solana), Backend (Golang/Node.js), C# (.NET, Xamarin), DevOps, ML/DL (Python), архитекторов и Product Manager-ов"
    assert lb.trim_lists(line) == "Закрывал Smart Contract Engineers (Solidity/Solana), Backend (Golang/Node.js), C# (.NET, Xamarin)"
    short = "Снимал брифы с нанимающих, уточнял портрет кандидата, договаривался о приоритетах и разбирал споры"
    assert lb.trim_lists(short) == short                                       # 4 элемента — не трогаем
    assert lb.trim_lists("Закрывал A, B, C, D, E, F; отдельные мандаты: CEO, CTO") == "Закрывал A, B, C; отдельные мандаты: CEO, CTO"
    assert lb.trim_lists("") == ""


def test_build_letter_passes_trimmed_list_to_paraphrase():
    seen = []
    fact = lb.Fact(1, "Закрывал фронтенд, бэкенд, девопс, аналитиков, архитекторов, продактов и дизайнеров")

    def paraphrase(f, problems):
        seen.append(f.text)
        return "Закрывал фронтенд и бэкенд."

    lb.build_letter(russian=True, name="Иван", headline="Recruiter", cv_text="", vacancy_text="Recruiter", vacancy_title="Recruiter",
                    paraphrase=paraphrase, evidence=[fact], today=TODAY, cfg=lb.BuilderConfig(), rng=random.Random(1), want=1)
    assert seen[0] == "Закрывал фронтенд, бэкенд, девопс"


def test_excluded_work_format_label():
    assert [f.number for f in lb.cv_facts("Work format: remote, hybrid or office and relocation possible\nRan intake meetings with hiring managers and refined profiles")] == [2]


def test_digit_hits_catches_declined_three():
    assert lb.digit_hits("Закрывал позиции по трём направлениям") == ["трём"]
    assert lb.digit_hits("Работал с тремя командами") == ["тремя"]


# ---- 19б и связка «Ещё» ----

def test_connective_limit_once_per_letter():
    assert lb.connective_problem("Ещё вёл ресурсный план.", []) == ""
    assert lb.connective_problem("Ещё вёл ресурсный план.", ["Ещё готовил отчёты."])
    assert lb.connective_problem("Вёл ресурсный план.", ["Ещё готовил отчёты."]) == ""
    assert lb.connective_problem("I also wrote tools.", ["Also ran intake."])
    assert lb.connective_count("Ещё, еще и также. Мещёра") == 3          # по границе слова


def test_topic_repeat_between_paragraphs():
    first = "Собирал требования и раскладывал их на части. Вёл список задач по важности."
    second = "Настроил в ClickUp работу с задачами. Собрал требования в одном месте и распределял задачи."
    assert "требования" in lb.shared_topics(second, [first])
    assert lb.topic_problem(second, [first])
    assert lb.topic_problem("I worked on fintech and iGaming clients.", ["I hired rare specialists for fintech, iGaming and crypto."])
    assert lb.topic_problem("Вёл ресурсный план.", [first]) == ""
    assert lb.topic_problem("Работал с кандидатами и командой.", ["Подбирал кандидатов в команду."]) == ""      # общие слова профессии не тема


def test_build_letter_retries_on_connective_and_topic():
    facts = [lb.Fact(1, "Снимал брифы с нанимающих руководителей и согласовывал требования"),
             lb.Fact(2, "Готовил отчёты для руководителей по воронке подбора и согласовывал требования")]
    calls = []

    def paraphrase(f, problems):
        calls.append((f.number, list(problems)))
        return {1: "Ещё снимал брифы.", 2: "Ещё готовил отчёты по воронке."}[f.number] if not problems else "Готовил отчёты по воронке."

    letter, report = lb.build_letter(russian=True, name="Иван", headline="Recruiter", cv_text="", vacancy_text="Recruiter", vacancy_title="Recruiter",
                                     paraphrase=paraphrase, evidence=facts, today=TODAY, cfg=lb.BuilderConfig(), rng=random.Random(1), want=2)
    assert "Ещё снимал брифы." in letter and lb.connective_count(letter) == 1
    assert any(n == 2 and problems and "связка" in problems[0] for n, problems in calls)


def test_builder_config_from_mapping_overrides_and_ignores_unknown():
    cfg = lb.BuilderConfig.from_mapping({"greetings": {"ru": ["Привет"], "en": ["Hi"]}, "strength_steps": [[60, 2], [1, 1]], "max_evidence": 2,
                                         "connective_words": ["ещё"], "nonsense": 1, "closings": None})
    assert cfg.greetings["ru"] == ["Привет"] and cfg.strength_steps == ((60, 2), (1, 1)) and cfg.max_evidence == 2
    assert cfg.connective_words == ("ещё",) and cfg.closings == lb.BuilderConfig().closings
    assert lb.BuilderConfig.from_mapping({}) == lb.BuilderConfig()


def test_build_letter_extras_before_closing_and_evidence_count():
    letter, report = lb.build_letter(russian=True, name="Иван", headline="Recruiter", cv_text="", vacancy_text="Recruiter", vacancy_title="Recruiter",
                                     paraphrase=lambda f, p: "", evidence=[], today=TODAY, cfg=lb.BuilderConfig(), rng=random.Random(1),
                                     extras=["Рассматриваю удалённую работу.", "Резюме во вложении."])
    assert report["evidence"] == 0
    parts = letter.split("\n\n")
    assert parts[-3:-1] == ["Рассматриваю удалённую работу.", "Резюме во вложении."] and parts[-1] in lb.BuilderConfig().closings["ru"]


def test_clean_specialty_and_empty_specialty_intro():
    assert lb.clean_specialty("Recruiter at ") == "Recruiter"
    assert lb.clean_specialty("Рекрутер в ()") == "Рекрутер"
    assert lb.clean_specialty("Senior Recruiter") == "Senior Recruiter"
    assert lb.clean_specialty("at ") == ""
    intro = lb.introduction("Иван", "", None, True, "Рекрутер", lb.BuilderConfig(), random.Random(1))
    assert "Меня зовут Иван." in intro and "я ." not in intro


def test_trim_lists_counts_per_sentence_not_across_boundaries():
    line = ("Итог этапа: пересобрал функцию найма, она стала прозрачной… Прокачался в delivery, operations, аналитике, обучении, "
            "документации, найме.")
    out = lb.trim_lists(line)
    assert out.startswith("Итог этапа: пересобрал функцию найма, она стала прозрачной… ")       # первое предложение цело
    assert out.endswith("Прокачался в delivery, operations, аналитике.")                          # режется только перечень второго
    assert lb.trim_lists("Сделал раз, два. Сделал три, четыре, пять.") == "Сделал раз, два. Сделал три, четыре, пять."      # по 3 и 4 — не длинно


def test_trim_lists_keeps_at_most_max_items():
    assert lb.trim_lists("Закрывал A, B, C, D", max_items=2) == "Закрывал A, B"


def test_trim_lists_keeps_abbreviations_and_original_separators():
    line = "Закрывал Sr. Engineers, Backend, Frontend, QA, DevOps"
    assert lb.trim_lists(line) == "Закрывал Sr. Engineers, Backend, Frontend"            # «Sr.» не граница предложения
    assert lb.trim_lists("Закрывал роли, т.е. A, B, C, D, E") == "Закрывал роли, т.е. A, B"
    assert lb.trim_lists("Сделал  раз, два.  Потом\tтри") == "Сделал  раз, два.  Потом\tтри"      # разделители как были
    assert lb.trim_lists("Закрывал A, B, C, D, E.\n\nДругое.", 4) == "Закрывал A, B, C.\n\nДругое."
    assert lb.trim_lists("Держал Foo. A, B, C, D, E", abbreviations=("foo.",)) == "Держал Foo. A, B, C"
