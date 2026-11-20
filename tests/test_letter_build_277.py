import json
import random
from datetime import date

import pytest

from core import letter_build as lb
from core import letter_gen as lg
from core.config import LettersBuilderCfg
from core.letter_flags import detect_flags
from core.text_gen import unanswered_warnings, unchecked_warnings


def test_quoted_questions_and_url_queries():
    question = '«Какой у вас опыт?»»'
    assert lb.ask_candidates(question + '\nhttps://example.com/?q=jobs', {}, 3) == [question]


def test_duplicate_ask_is_unchecked():
    reply = json.dumps({"asks": [{"ask": 1, "request": True, "experience": False, "lines": []},
                                 {"ask": 1, "request": False, "experience": False, "lines": []}]})
    selection = lg.parse_select(reply, 1)
    assert selection.asks == () and not selection.asks_ok


def test_strip_percentages_and_prepositions():
    def strip(text):
        return lb.strip_numbers(text, (), 1)
    assert strip("Закрывал вакансии на 30% быстрее за счёт прямого поиска и рефералов") is None
    assert strip("Повышал результат на 30 процентов благодаря прямому поиску") is None
    assert strip("Описание с символом % без числа") is None
    assert strip("Нанял команду из 15 человек в 3 странах для запуска продукта") == "Нанял команду из человек в странах для запуска продукта"
    assert strip("В 2021 году запустил реферальную программу для инженерных команд") == "Запустил реферальную программу для инженерных команд"


@pytest.mark.parametrize("whole_line", [False, True])
def test_list_limit_respects_source_and_rejects_additions(whole_line):
    cfg = lb.BuilderConfig(max_list_items=4, whole_line=whole_line)
    source = "Executive search на C-level: закрыл мандатов (CEO, COO, CMO, CPO)"
    paragraph = "Закрывал мандаты на топовые позиции, среди них CEO, COO, CMO и CPO."
    assert not any("перечень" in p for p in lb.check_paragraph(paragraph, source, "", cfg))
    problems = lb.check_paragraph("Работал с CEO, COO, CMO, CPO, CTO, CFO и CHRO.",
                                  "Работал с CEO, COO и CMO", "", cfg)
    assert any("в строке CV меньше: не добавляй элементов" in p for p in problems)


@pytest.mark.parametrize("grouped", [True, False])
def test_accepted_answer_skips_duplicate_evidence(monkeypatch, grouped):
    monkeypatch.setattr(lb, "check_paragraph", lambda *args: [])
    monkeypatch.setattr(lb, "opening_problem", lambda *args: None)
    monkeypatch.setattr(lb, "connective_problem", lambda *args: None)
    monkeypatch.setattr(lb, "repeated_phrase", lambda *args: None)
    monkeypatch.setattr(lb, "topic_problem", lambda *args: None)
    answer = lb.Fact(5, "Искал инженеров через профессиональные сообщества")
    duplicate = lb.Fact(6, "Готовил отчёты для руководителей" if grouped else answer.text)
    other = lb.Fact(7, "Проводил интервью с заказчиками")
    _, report = lb.build_letter(russian=True, name="Иван", headline="Recruiter", cv_text="",
        vacancy_text="", vacancy_title="", paraphrase=lambda fact, _: fact.text + ".", evidence=[duplicate, other],
        answers=[[answer]], groups=[[5, 6]] if grouped else [], today=date(2026, 1, 1),
        cfg=lb.BuilderConfig(), rng=random.Random(1), adjacent=False, want=2)
    assert [p["line"] for p in report["paragraphs"]] == [5, 7]


def test_asks_full_text_dedup_limits_and_bad_regex(caplog):
    text = "Текст " * 800 + "\nРасскажите об опыте?\nРасскажите об опыте?\nЕсть пример?\nНапишите контакты."
    with caplog.at_level("WARNING"):
        result = lb.ask_candidates(text, {"ru": ["[", r"расскаж\w*", r"напиш\w*"]}, 2)
    assert result == ["Расскажите об опыте?", "Напишите контакты."]
    assert "invalid ask marker" in caplog.text
    assert lb.ask_candidates("Поделитесь опытом.", {"ru": [r"поделитесь"]}, 3) == ["Поделитесь опытом."]


def test_parse_asks_validates_indices_and_experience():
    reply = json.dumps({"asks": [{"ask": "1", "request": "TRUE", "experience": "true", "lines": [2, "3"]},
                                 {"ask": 2, "request": True, "experience": False, "lines": [1]},
                                 {"ask": 4, "request": True, "experience": True, "lines": [1]}]})
    assert lg.parse_select(reply, 2).asks == ((1, True, True, False, (("", (2, 3)),)), (2, True, False, False, (("", ()),)))
    assert lg.parse_select(reply, 2).asks_ok


def test_select_prompt_templates_include_asks_only_when_requested():
    with_asks = lg.select_prompt("Вакансия", "HR", [], "Recruiter", 100, ["Расскажите об опыте"])
    final = next(line for line in with_asks.splitlines() if line.startswith("Ответ - ТОЛЬКО JSON"))
    assert "риторические" in with_asks.lower() and "не придумывай" in with_asks.lower()
    for field in ("request", "experience", "covered"):
        assert final.count(f'"{field}": true или false') == 2
    assert all('"asks"' in template for template in final.split("; без обязанностей в вакансии: "))
    without = lg.select_prompt("Вакансия", "HR", [], "Recruiter", 100)
    assert '"asks"' not in next(line for line in without.splitlines() if line.startswith("Ответ - ТОЛЬКО JSON"))


@pytest.mark.parametrize("bad_part", [{"lines": [2]}, {"part": "  ", "lines": [2]},
                                      {"part": 2, "lines": [2]}, {"part": "опыт"}])
def test_invalid_multipart_ask_is_unchecked(bad_part):
    ask = {"ask": 1, "request": True, "experience": True,
           "parts": [{"part": "первый вопрос", "lines": [1]}, bad_part]}
    sel = lg.parse_select(json.dumps({"asks": [ask]}), 1)
    assert not sel.asks_ok and sel.asks == ()


def test_single_part_can_have_empty_label():
    ask = {"ask": 1, "request": True, "experience": True, "parts": [{"part": "", "lines": [1]}]}
    assert lg.parse_select(json.dumps({"asks": [ask]}), 1).asks == ((1, True, True, False, (("", (1,)),)),)


@pytest.mark.parametrize("grouped", [True, False])
def test_answer_part_skips_previously_accepted_answer(monkeypatch, grouped):
    for name in ("check_paragraph", "opening_problem", "connective_problem", "repeated_phrase", "topic_problem"):
        monkeypatch.setattr(lb, name, lambda *args: [])
    first = lb.Fact(5, "Искал инженеров через профессиональные сообщества")
    duplicate = lb.Fact(6, "Готовил отчёты для руководителей" if grouped else first.text)
    other = lb.Fact(7, "Проводил интервью с заказчиками")
    _, report = lb.build_letter(russian=True, name="Иван", headline="Recruiter", cv_text="", vacancy_text="",
        vacancy_title="", paraphrase=lambda fact, _: fact.text + ".", evidence=[], answers=[[first], [duplicate, other]],
        groups=[[5, 6]] if grouped else [], today=date(2026, 1, 1), cfg=lb.BuilderConfig(),
        rng=random.Random(1), want=2)
    assert [p["line"] for p in report["paragraphs"]] == [5, 7]


@pytest.mark.parametrize("multiplier", ["в 3 раза", "3-кратный", "x 3", "3 x", "3x", "x3", "3х", "х3"])
def test_strip_numbers_drops_multipliers(multiplier):
    assert lb.strip_numbers(f"Увеличил результат {multiplier} благодаря работе команды", (), 1) is None


def test_strip_numbers_keeps_frequency():
    result = lb.strip_numbers("Проводил встречи 3 раза в неделю с нанимающими менеджерами", (), 1)
    assert result == "Проводил встречи раза в неделю с нанимающими менеджерами"


@pytest.mark.parametrize("reply,checked", [
    ('{"lines": []}', False),
    ('{"lines": [], "asks": null}', False),
    ('{"lines": [], "asks": {}}', False),
    ('{"lines": [], "asks": []', False),
    ('not JSON', False),
    ('{"lines": [], "asks": []}', False),
    ('{"lines": [], "asks": [{"ask": 1, "request": false, "experience": false, "lines": []}]}', True),
])
def test_generate_reports_unchecked_asks(reply, checked, caplog):
    cv = "Искал инженеров для продуктовых команд через личный нетворк."
    request = "Расскажите об опыте."

    def call(*_):
        return reply

    with caplog.at_level("WARNING", logger="jobbot"):
        result = lg.generate(call=call, cfg=LettersBuilderCfg(), name="Иван", headline="Recruiter",
            cv_texts=[cv], vacancy_text=request, title="", russian=True, manner="", today=date(2026, 1, 1),
            rng=random.Random(1), mask=str, leaks=lambda _: [])
    assert lg.parse_select(reply, 1).asks_ok is checked
    assert result.report["asks_unchecked"] == ([] if checked else [request])
    assert result.report["unanswered"] == []
    assert ("запросы вакансии не проверены" in caplog.text) is not checked


def test_generate_reports_unchecked_when_no_cv(caplog):
    def call(*_):
        raise AssertionError("select should be skipped")

    with caplog.at_level("WARNING", logger="jobbot"):
        result = lg.generate(call=call, cfg=LettersBuilderCfg(), name="Иван", headline="Recruiter",
            cv_texts=[], vacancy_text="Расскажите об опыте.", title="", russian=True, manner="",
            today=date(2026, 1, 1), rng=random.Random(1), mask=str, leaks=lambda _: [])
    assert result.report["asks_unchecked"] == ["Расскажите об опыте."]
    assert result.report["unanswered"] == []
    assert "[letter_gen] запросы вакансии не проверены" in caplog.text


def test_request_markers_prioritize_imperatives_and_exclude_nouns():
    text = "Первый вопрос? Второй вопрос? Третий вопрос? В отклике коротко расскажите об опыте."
    assert lb.ask_candidates(text, lb.ASK_MARKERS, 3) == [
        "В отклике коротко расскажите об опыте.", "Первый вопрос?", "Второй вопрос?"]
    for text in ("Ответственность и умение доводить задачи до результата.", "Ответ указан и указано приведение.",
                 "Responsibilities include shared services and shareholders."):
        assert lb.ask_candidates(text, lb.ASK_MARKERS, 3) == []
    for text in ("Ответьте на вопрос.", "Please share your experience.", "In your cover letter include details."):
        assert lb.ask_candidates(text, lb.ASK_MARKERS, 3) == [text]


def test_strip_numbers_and_cv_facts():
    def strip(text):
        return lb.strip_numbers(text, lb.NUMERIC_RESULT_PATTERNS, 6)
    assert strip("Executive search на C-level: закрыл 6 из 6 мандатов (CEO, COO, CMO, CPO)") == "Executive search на C-level: закрыл мандатов (CEO, COO, CMO, CPO)"
    assert strip("Лично закрыл Product Owner из VK за 4 недели, пассивный кандидат") == "Лично закрыл Product Owner из VK, пассивный кандидат"
    assert strip("Сократил time-to-hire на 30% за квартал") is None
    assert strip("60% senior и lead через прямой поиск") is None
    assert strip("Руководил командой не менее 5 рекрутеров в агентстве по подбору") == "Руководил командой рекрутеров в агентстве по подбору"
    facts = lb.cv_facts("Лично закрыл Product Owner из VK за 4 недели, пассивный кандидат")
    assert len(facts) == 1 and facts[0].stripped and "4" not in facts[0].text
    assert "не восстанавливай" in lg.paraphrase_prompt(facts[0], True, "", [])


def test_stripped_fact_has_no_verbatim_fallback():
    fact = lb.Fact(1, "Закрывал вакансии продуктовых команд через поиск кандидатов", True)
    _, report = lb.build_letter(russian=True, name="Иван", headline="Recruiter", cv_text=fact.text,
        vacancy_text="", vacancy_title="", paraphrase=lambda *_: "123", evidence=[fact], today=date(2026, 1, 1),
        cfg=lb.BuilderConfig(), rng=random.Random(1), adjacent=False)
    assert not report["paragraphs"][0]["verbatim_tried"]


def test_answer_paragraph_has_one_slot():
    facts = [lb.Fact(1, "Искал инженеров через профессиональные сообщества и нетворк"),
             lb.Fact(2, "Готовил отчёты по воронке для руководителей компании"),
             lb.Fact(3, "Проводил интервью с заказчиками перед открытием вакансий")]
    for seed in range(5):
        letter, report = lb.build_letter(russian=True, name="Иван", headline="Recruiter", cv_text="\n".join(f.text for f in facts),
            vacancy_text="", vacancy_title="", paraphrase=lambda fact, _: fact.text + ".", evidence=facts,
            today=date(2026, 1, 1), cfg=lb.BuilderConfig(), rng=random.Random(seed), adjacent=False,
            answers=[facts[:2]], want=2)
        assert report["evidence"] == 2
        assert [p["line"] for p in report["paragraphs"]] == [1, 2]
        assert letter.index(facts[0].text) < letter.index(facts[1].text)
        assert report["paragraphs"][0]["answer"] and "answer" not in report["paragraphs"][1]


def test_specialty_first_stable_and_generic():
    duties = ["Полный цикл подбора", "Работа с CEO и фаундерами", "Executive Search на C-level позиции"]
    ordered, flags = lb.specialty_first(duties, "Recruitment Lead / Executive Search — 6 лет, C-level и hard-to-fill в финтехе", lb.GENERIC_ROLE_WORDS, lb.REPEAT_STOP_STEMS)
    assert ordered == [duties[2], duties[0], duties[1]] and flags == [True, False, False]
    assert lb.specialty_first(duties, "Recruitment Lead", lb.GENERIC_ROLE_WORDS, lb.REPEAT_STOP_STEMS) == (duties, [False] * 3)
    duties = ["Опыт в рекрутинге от 2 лет", "Executive Search на C-level позиции"]
    ordered, flags = lb.specialty_first(duties, "Recruitment Lead / Executive Search — 6 лет, C-level и hard-to-fill в финтехе", lb.GENERIC_ROLE_WORDS, lb.REPEAT_STOP_STEMS)
    assert ordered == [duties[1], duties[0]] and flags == [True, False]


def test_intro_allowed_and_unanswered_warning():
    intro = "Меня зовут Иван."
    def codes(text, allowed):
        return {f.code for f in detect_flags(text, "", allowed)}
    assert "template_open" not in codes(intro, [intro])
    assert "template_open" in codes(intro, [])
    assert "template_open" in codes("Здравствуйте.\n\nЯ Иван.\n\nМеня зовут Пётр.", ["Я Иван."])
    assert unanswered_warnings(["Что делали?"]) == ["вакансия просит в отклике: «Что делали?» — в резюме не нашлось ответа, письмо на это не отвечает"]


def test_generate_answers_first_and_reports_unanswered():
    cv = "Искал инженеров для продуктовых команд через личный нетворк.\nГотовил отчёты по воронке найма для руководства компании."
    vacancy = "Вакансия. " * 400 + "\nРасскажите о поиске?\nОпишите сложный случай?\nПоделитесь примером?"
    prompts = []

    def call(prompt, *_):
        prompts.append(prompt)
        if "выбрать из его резюме" in prompt:
            return json.dumps({"duties": [{"duty": "Отчёты", "lines": [2]}], "score": 80, "adjacent": False,
                               "asks": [{"ask": 1, "request": True, "experience": True, "lines": [1]},
                                        {"ask": 2, "request": True, "experience": True, "lines": []},
                                        {"ask": 3, "request": True, "experience": True, "lines": [2]}]})
        if "проверяешь один абзац" in prompt:
            return '{"ok": true, "issues": []}'
        if "Искал инженеров" in prompt:
            return "Искал инженеров для продуктовых команд через личный нетворк."
        return "123"

    for seed in (1, 2):
        result = lg.generate(call=call, cfg=LettersBuilderCfg(verbatim_fallback=False), name="Иван", headline="Recruiter",
            cv_texts=[cv], vacancy_text=vacancy, title="", russian=True, manner="", today=date(2026, 1, 1),
            rng=random.Random(seed), mask=lambda x: x, leaks=lambda _: [], length="long")
        assert "Расскажите о поиске?" in prompts[0]
        assert result.report["paragraphs"][0]["line"] == 1
        assert result.report["duties"] == [{"duty": "Отчёты", "lines": [2]}]
        assert result.report["asks"][0]["answered"]
        assert result.report["unanswered"] == ["Опишите сложный случай?", "Поделитесь примером?"]
        assert "Искал инженеров" in result.text


@pytest.mark.parametrize("want,reject,expected", [(2, False, [1, 7]), (1, False, [1]), (2, True, [1, 2, 7]), (0, False, [])])
def test_answer_queue_one_slot_with_rejection(want, reject, expected, monkeypatch):
    monkeypatch.setattr(lb, "check_paragraph", lambda *args: [])
    monkeypatch.setattr(lb, "opening_problem", lambda *args: None)
    monkeypatch.setattr(lb, "connective_problem", lambda *args: None)
    monkeypatch.setattr(lb, "repeated_phrase", lambda *args: None)
    monkeypatch.setattr(lb, "topic_problem", lambda *args: None)
    texts = [
        "Искал инженеров через профессиональные сообщества и конференции",
        "Организовал обучение новичков совместно с опытными наставниками",
        "Разрабатывал программу адаптации сотрудников после выхода",
        "Проводил собеседования кандидатов на руководящие должности",
        "Настроил аналитику воронки подбора и регулярную отчётность",
        "Согласовывал условия сотрудничества с внешними агентствами",
        "Создал реферальную систему для привлечения специалистов",
    ]
    facts = [lb.Fact(i, text) for i, text in enumerate(texts, 1)]
    _, report = lb.build_letter(russian=True, name="Иван", headline="Recruiter", cv_text="",
        vacancy_text="", vacancy_title="", paraphrase=lambda f, _: f.text + ".", evidence=[facts[6]], answers=[facts[:6]],
        today=date(2026, 1, 1), cfg=lb.BuilderConfig(verbatim_fallback=False), rng=random.Random(1), adjacent=False,
        judge=lambda f, _: None if reject and f.number == 1 else [], want=want)
    assert [p["line"] for p in report["paragraphs"]] == expected
    assert sum(p["ok"] and p.get("answer", False) for p in report["paragraphs"]) <= 1


def test_paraphrase_keeps_all_enumeration_elements():
    prompt = lg.paraphrase_prompt(lb.Fact(1, "Работал с руководителями (CEO, COO, CMO, CPO)"), True, "", [])
    assert "Сохрани все элементы" in prompt and "2-3 главных" not in prompt


def test_partial_asks_are_unchecked_and_nonexperience_unanswered(caplog):
    reply = json.dumps({"lines": [], "asks": [{"ask": "1", "request": "true", "experience": "false", "lines": []}]})
    with caplog.at_level("WARNING"):
        result = lg.generate(call=lambda *_: reply, cfg=LettersBuilderCfg(), name="Иван", headline="Recruiter",
            cv_texts=["Искал инженеров для продуктовых команд через личный нетворк."],
            vacancy_text="Укажите зарплату?\nРасскажите об опыте?", title="", russian=True, manner="",
            today=date(2026, 1, 1), rng=random.Random(1), mask=str, leaks=lambda _: [])
    assert result.report["unanswered"] == ["Укажите зарплату?"]
    assert result.report["asks_unchecked"] == ["Расскажите об опыте?"]
    assert result.report["asks"][0]["request"] and not result.report["asks"][0]["experience"]
    assert "запросы вакансии не проверены" in caplog.text
    assert unchecked_warnings(["Вопрос?"]) == ["не удалось проверить просьбу вакансии: «Вопрос?» — проверь, отвечает ли письмо"]


def test_numeric_patterns_boundaries_and_invalid(caplog):
    with caplog.at_level("WARNING"):
        patterns = ["[", *lb.NUMERIC_RESULT_PATTERNS]
        assert lb.strip_numbers("Закрыл 12 позиций для Ростелеком в сегменте B2B продаж и маркетинга", patterns, 6)
        assert lb.strip_numbers("Сократил time-to-hire на 30% за квартал", patterns, 1) is None
        assert lb.strip_numbers("Built a savvy team of 12 talented professionals", patterns, 4)
    assert "invalid numeric result pattern" in caplog.text


@pytest.mark.parametrize("prefix", ["В 2021 году", "с 2019 года", "к 2022 г.", "in 2021", "since 2019", "by 2022", "на 3 проекта"])
def test_strip_preposition_number_group(prefix):
    text = prefix + " запустил реферальную программу для инженерных команд"
    result = lb.strip_numbers(text, lb.NUMERIC_RESULT_PATTERNS, 4)
    expected = "на проекта запустил" if prefix == "на 3 проекта" else ("Запустил" if prefix[0].isupper() else "запустил")
    assert result == expected + " реферальную программу для инженерных команд"


def test_ask_candidates_ignore_url_and_token_questions():
    assert lb.ask_candidates("Ссылка https://job.example/apply?id=7 и token?value=7", {}, 3) == []
    assert lb.ask_candidates("Какой опыт?", {}, 3) == ["Какой опыт?"]


def test_covered_requires_extra_lines():
    reply = json.dumps({"lines": [], "score": 80, "asks": [{"ask": 1, "request": True, "experience": False, "covered": "true", "lines": []}]})
    for extras in ([], ["Рассматриваю удалённую работу."]):
        prompts = []
        def call(prompt, *_, prompts=prompts):
            prompts.append(prompt)
            return reply
        result = lg.generate(call=call, cfg=LettersBuilderCfg(), name="Иван", headline="Recruiter",
            cv_texts=["Искал инженеров для продуктовых команд через личный нетворк."],
            vacancy_text="Укажите формат работы?", title="", russian=True, manner="", today=date(2026, 1, 1),
            rng=random.Random(1), mask=str, leaks=lambda _: [], extras=extras)
        assert result.report["asks"][0]["covered"] is bool(extras)
        assert result.report["unanswered"] == ([] if extras else ["Укажите формат работы?"])
        assert "В письме уже есть строки:" in prompts[0]


@pytest.mark.parametrize("want,expected,missing", [(1, [1], ["Опишите опыт? — сложный поиск"]), (2, [1, 2], []), (3, [1, 2, 3], [])])
def test_multiple_answer_parts(want, expected, missing, monkeypatch):
    monkeypatch.setattr(lb, "check_paragraph", lambda *args: [])
    monkeypatch.setattr(lb, "opening_problem", lambda *args: None)
    monkeypatch.setattr(lb, "connective_problem", lambda *args: None)
    monkeypatch.setattr(lb, "repeated_phrase", lambda *args: None)
    monkeypatch.setattr(lb, "topic_problem", lambda *args: None)
    cv = "Искал инженеров через профессиональные сообщества.\nОрганизовал сложный поиск руководителя команды.\nГотовил отчёты для внутренних заказчиков."
    reply = json.dumps({"lines": [3], "score": 80, "asks": [{"ask": 1, "request": True, "experience": True,
        "parts": [{"part": "позиции", "lines": [1]}, {"part": "сложный поиск", "lines": [1, 2]}]}]})
    def call(prompt, *_):
        if "выбрать из его резюме" in prompt:
            return reply
        if "проверяешь один абзац" in prompt:
            return '{"ok": true, "issues": []}'
        return next(line + "." for line in cv.splitlines() if line in prompt)
    cfg = LettersBuilderCfg(strength_steps=[[1, want]], min_fact_words=3)
    result = lg.generate(call=call, cfg=cfg, name="Иван", headline="Recruiter", cv_texts=[cv],
        vacancy_text="Опишите опыт?", title="", russian=True, manner="", today=date(2026, 1, 1),
        rng=random.Random(1), mask=str, leaks=lambda _: [], length="long")
    assert [p["line"] for p in result.report["paragraphs"] if p["ok"]] == expected
    assert result.report["unanswered"] == missing
    assert [p["answered"] for p in result.report["asks"][0]["parts"]] == [True, want > 1]
    if want > 1:
        assert result.text.index("Искал инженеров") < result.text.index("Организовал сложный поиск")


def test_full_list_and_number_regressions():
    line = "Закрывал фронтенд, бэкенд, девопс, аналитиков, архитекторов и дизайнеров"
    assert not lb.check_paragraph(line + ".", line, "", lb.BuilderConfig(), line)
    assert lb.verbatim_paragraph(line, lb.BuilderConfig()) == line + "."
    assert lb.strip_numbers("Обрабатывал по 2000 откликов в месяц для продуктовых команд", (), 1) == "Обрабатывал по откликов в месяц для продуктовых команд"
    assert lb.strip_numbers("В 2021 году запустил поиск кандидатов для продуктовой команды", (), 1) == "Запустил поиск кандидатов для продуктовой команды"
    for text in ("Поднял конверсию воронки в 2 раза за счёт прямого поиска", "Growing the team through referrals in 2022 across regions", "Работал с командой в 3x быстрее", "Работал с командой в x3 быстрее"):
        assert lb.strip_numbers(text, lb.NUMERIC_RESULT_PATTERNS, 1) is None


def test_parse_ask_lines_tolerates_invalid_values():
    reply = json.dumps({"asks": [{"ask": 1, "request": True, "experience": True, "lines": [22.0, "23", "x"]}]})
    selected = lg.parse_select(reply, 1)
    assert selected.asks_ok
    assert selected.asks[0][4] == (("", (22, 23)),)


def test_ask_max_chars_from_mapping():
    cfg = lb.BuilderConfig.from_mapping(LettersBuilderCfg(ask_max_chars=12).model_dump())
    assert cfg.ask_max_chars == 12
    assert lb.ask_candidates("Расскажите о своём опыте?", lb.ASK_MARKERS, 3, cfg.ask_max_chars) == ["Расскажите о"]
