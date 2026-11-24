import json
from unittest.mock import Mock

import pytest

from core import letter_whole
from core.config import Config, Profile
from core.onboard_form import (
    Refs,
    field_by_key,
    missing_fields,
    parse_letter_samples,
    summary_lines,
)
from core.text_gen import TextGen, letter_variant
from part_onboard import form_state

SAMPLES = [
    "Здравствуйте! Это первый полный образец моего сопроводительного письма с достаточной длиной.",
    "Добрый день! Это второй полный образец моего сопроводительного письма с достаточной длиной.",
]
CV = "Подбирал специалистов полного цикла."
LETTER = "Здравствуйте!\nОткликаюсь на вакансию рекрутера.\nПодбирал специалистов полного цикла.\nБуду рад созвониться."
ANALYSIS = json.dumps({"language": "ru", "tasks": [{"task": "Подбор", "cv_lines": [1]}], "asks": []})


def generate(replies, **overrides):
    prompts = []

    def call(prompt, _max_tokens, _temperature):
        prompts.append(prompt)
        return next(replies)

    kwargs = dict(
        call=call,
        samples=SAMPLES,
        cv_texts=[CV],
        vacancy_text="Вакансия рекрутера, удалённая работа.",
        russian=True,
        facts={},
        code_lines=[],
    )
    kwargs.update(overrides)
    result = letter_whole.generate(**kwargs)
    return result, prompts


def test_generate_normalizes_typography_before_code_checks():
    reply = LETTER.replace("Подбирал специалистов полного цикла.",
                           "Подбирал специалистов полного цикла — без буквы ё.")
    result, _ = generate(iter((ANALYSIS, reply, '{"ok":true,"issues":[]}')))

    assert result.check_failures == []
    assert result.judge_warnings == []
    assert "—" not in result.text and "ё" not in result.text


def test_letter_prompt_separates_role_experience_from_project_duration():
    _, prompts = generate(iter((ANALYSIS, LETTER, '{"ok":true,"issues":[]}')))

    letter_prompt = prompts[1]
    assert "Не привязывай общий стаж" in letter_prompt
    assert "Срок проекта указывай только если он прямо дан в CV" in letter_prompt
    assert "Создание с нуля не растягивай на весь стаж" in letter_prompt


def test_email_subject_is_required_and_exact_failures_go_to_retry():
    invalid = "Здравствуйте!\nПодбирал специалистов полного цикла 999 раз.\nБуду рад созвониться."
    valid = "Тема: Рекрутер\n" + LETTER
    result, prompts = generate(iter((ANALYSIS, invalid, valid, '{"ok":true,"issues":[]}')), email=True)

    assert len(result.report["attempts"]) == 2
    assert "тема: нужна первая строка Тема: или Subject:" in prompts[2]
    assert "числа вне CV: 999" in prompts[2]
    assert result.text.startswith("Тема: Рекрутер\n")
    assert result.check_failures == []


def test_generate_stops_after_three_letter_attempts_without_judge():
    invalid = LETTER.replace("цикла", "цикла 999")
    result, prompts = generate(iter((ANALYSIS, invalid, invalid, invalid)))

    assert len(prompts) == 4
    assert len(result.report["attempts"]) == 3
    assert result.check_failures == ["числа вне CV: 999"]
    assert result.judge_warnings == []


def test_unreadable_judge_is_a_warning_not_a_clean_verdict():
    result, _ = generate(iter((ANALYSIS, LETTER, "not json")))

    assert result.check_failures == []
    assert result.judge_warnings == ["не удалось проверить письмо судьёй"]


def test_judge_reports_all_three_discrepancy_classes():
    verdict = json.dumps({"ok": False, "issues": [
        {"class": 1, "text": "новый инструмент", "is_discrepancy": True},
        {"class": 2, "text": "участие названо руководством", "is_discrepancy": True},
        {"class": 3, "text": "подменён этап", "is_discrepancy": True},
        {"class": 1, "text": "не расхождение", "is_discrepancy": False},
    ]})
    result, _ = generate(iter((ANALYSIS, LETTER, verdict)))

    assert result.judge_warnings == [
        "класс 1 (новый факт): новый инструмент",
        "класс 2 (завышение роли): участие названо руководством",
        "класс 3 (подмена смысла): подменён этап",
    ]


def test_judge_does_not_invent_facts_from_generic_style_or_vacancy_terms():
    prompt = letter_whole.judge_prompt(CV, {}, LETTER, "Требуется онбординг сотрудников")

    assert "возможной пользе опыта" in prompt
    assert "которое действительно есть в письме" in prompt
    assert "не подставляя вместо него термины вакансии" in prompt


def test_language_mismatch_is_retried_and_kept_as_failure():
    english = "Hello!\nI am applying for the recruiter vacancy.\nI recruited specialists.\nHappy to talk."
    result, _ = generate(iter((ANALYSIS, english, english, english)))

    assert len(result.report["attempts"]) == 3
    assert "язык: письмо не на языке вакансии" in result.check_failures


def test_main_body_limit_is_110_words():
    long_letter = "Здравствуйте!\nОткликаюсь на вакансию рекрутера.\n" + "подбор " * 111 + "\nБуду рад созвониться."
    result, _ = generate(iter((ANALYSIS, long_letter, long_letter, long_letter)), cv_texts=["подбор " * 111])

    assert any(failure.startswith("длина: 111 слов") for failure in result.check_failures)
    assert "Короче: 2-4 факта" in letter_whole.correction(result.check_failures, CV)


def test_vacancy_copy_ignores_greeting_role_and_cv_phrases():
    body = ("Здравствуйте!\nОткликаюсь на вакансию рекрутера.\n"
            "Вёл полный цикл подбора специалистов.\nПодбирал специалистов полного цикла.\nБуду рад созвониться.")
    vacancy = "Требуется человек, который вёл полный цикл подбора специалистов."

    assert letter_whole.vacancy_copy(body, vacancy, CV) == ["Вёл полный цикл подбора специалистов"]


def test_vacancy_copy_is_a_generation_failure():
    copied = ("Здравствуйте!\nОткликаюсь на вакансию рекрутера.\n"
              "Вёл полный цикл подбора специалистов.\nБуду рад созвониться.")
    vacancy = "Требуется человек, который вёл полный цикл подбора специалистов."
    result, _ = generate(iter((ANALYSIS, copied, copied, copied)), vacancy_text=vacancy)

    assert any(failure.startswith("перенос из вакансии:") for failure in result.check_failures)


@pytest.mark.parametrize("text,expected", [
    ("Работал в Acme.", "названия работодателей: Acme"),
    ("Ожидаю 2000 USD.", "числа вне CV: 2000"),
    ("Пишу не о зарплате.", "зарплата или валюта"),
    ("Опыт, а не теория.", "конструкция «X, а не Y»"),
    ("Опыт — подбор.", "длинное тире"),
])
def test_code_checks_reject_forbidden_content(text, expected):
    assert expected in letter_whole.code_checks(text, CV, ["Acme"])


def test_code_checks_accepts_cv_numbers_decimal_normalization_and_word_boundaries():
    assert letter_whole.code_checks("Закрыл 12,5 вакансии в команде Acmeous.", "Закрыл 12.5 вакансии.", ["Acme"]) == []


def test_analysis_selects_one_or_two_tasks_and_only_valid_cv_lines():
    lines = ["Первая строка", "Вторая строка"]
    reply = json.dumps({"language": "ru", "tasks": [
        {"task": "Подбор", "cv_lines": [1, 99, "2", True]},
        {"task": "Онбординг", "cv_lines": [2]},
    ], "asks": [" Расскажите об опыте "]})

    parsed = letter_whole.parse_analysis(reply, lines)

    assert parsed == {"language": "ru", "tasks": [
        {"task": "Подбор", "cv_lines": [1]},
        {"task": "Онбординг", "cv_lines": [2]},
    ], "asks": ["Расскажите об опыте"]}
    assert "«Первая строка»" in letter_whole.analysis_text(parsed, lines)
    assert letter_whole.parse_analysis('{"language":"ru","tasks":[],"asks":[]}', lines) is None


def test_generate_rejects_one_or_over_three_samples_before_llm_calls():
    for samples in (["one"], ["one", "two", "three", "four"]):
        call = Mock()
        with pytest.raises(ValueError, match="2-3"):
            letter_whole.generate(call=call, samples=samples, cv_texts=[CV], vacancy_text="vacancy",
                                  russian=True, facts={}, code_lines=[])
        call.assert_not_called()


def test_old_profile_without_samples_gets_neutral_letter_and_manual_warning():
    result, prompts = generate(iter((ANALYSIS, LETTER, '{"ok":true,"issues":[]}')), samples=[])

    assert result.check_failures == []
    assert result.judge_warnings == ["в профиле нет исходных писем; нужна ручная проверка"]
    assert "Пиши нейтральным деловым языком, не имитируя придуманный персональный стиль" in prompts[1]


def test_split_letter_accepts_only_subject_on_first_line():
    assert letter_whole.split_letter("Subject: QA\nHello", True) == ("Subject: QA", "Hello", [])
    subject, body, failures = letter_whole.split_letter("Hello\nSubject: QA", True)
    assert subject == "" and body.startswith("Hello")
    assert failures == ["тема: нужна первая строка Тема: или Subject:"]


def test_prepare_body_removes_model_contacts_before_code_lines():
    body = ("Здравствуйте!\nПодбирал специалистов.\nКогда вам удобно созвониться?\n"
            "Telegram: [TELEGRAM]\nEmail: [EMAIL]\nТелефон: [PHONE]")

    prepared = letter_whole.prepare_body(body, ["Рассматриваю удаленную работу."])

    assert prepared == ("Здравствуйте!\nПодбирал специалистов.\n"
                        "Рассматриваю удаленную работу.\nКогда вам удобно созвониться?")
    assert "[TELEGRAM]" not in prepared and "Telegram:" not in prepared


def test_letter_samples_parser_and_profile_soft_validation():
    first, second = SAMPLES
    parsed = parse_letter_samples(first + "\n---\n" + second, Refs(), None)
    assert parsed == SAMPLES
    assert parse_letter_samples(first, Refs(), None).reason.startswith("Нужно 2 или 3")
    assert "короче" in parse_letter_samples("short\n---\n" + second, Refs(), None).reason
    assert "разными" in parse_letter_samples(first + "\n---\n" + first, Refs(), None).reason
    assert Profile(letter_samples=[" one ", 3, None, "two"]).letter_samples == ["one", "two"]
    assert Profile(letter_samples="bad").letter_samples == []


def test_letter_samples_are_required_and_summary_keeps_sample_texts_compact():
    values = {field.key: field.read(Profile()) for field in (field_by_key("letter_samples"),)}
    assert "letter_samples" in missing_fields(Profile())
    lines = summary_lines({**values, "letter_samples": SAMPLES})
    sample_lines = [line for line in lines if line.startswith("Образцы писем:")]
    assert sample_lines == ["Образцы писем: 2 сохранено; тексты скрыты"]
    assert all(sample not in sample_lines[0] for sample in SAMPLES)


def test_summary_messages_show_full_samples_before_summary_with_fix_button():
    draft = form_state.new_draft(Profile().model_dump(), [], "llm", [], "cv.txt")
    draft["answers"]["letter_samples"] = SAMPLES

    messages = form_state.summary_messages(draft, Refs())

    assert [message.text for message in messages[:-1]] == [
        f"Образец письма {index}:\n\n{sample}" for index, sample in enumerate(SAMPLES, 1)
    ]
    assert messages[-1].text.startswith("Вот твой профиль:")
    assert all(sample not in messages[-1].text for sample in SAMPLES)
    assert any(label == form_state.LABEL_FIX for row in messages[-1].rows for label, _ in row)


def test_summary_messages_split_long_sample_without_losing_text():
    long_sample = "я" * 5000
    draft = form_state.new_draft(Profile().model_dump(), [], "llm", [], "cv.txt")
    draft["answers"]["letter_samples"] = [long_sample, SAMPLES[1]]

    messages = form_state.summary_messages(draft, Refs())

    assert "".join(message.text for message in messages[:2]) == f"Образец письма 1:\n\n{long_sample}"
    assert messages[2].text == f"Образец письма 2:\n\n{SAMPLES[1]}"
    assert all(len(message.text) <= 4096 for message in messages)


def test_letter_variant_is_always_whole():
    assert letter_variant() == letter_variant({}) == letter_variant({"manner": {}}) == "whole"


def textgen_with_result(text):
    gen = TextGen.__new__(TextGen)
    gen.fallback = None
    gen._letter = Mock(return_value=letter_whole.WholeLetterResult(text=text))
    return gen


def test_hh_integration_uses_whole_result_and_code_owned_signature():
    gen = textgen_with_result(LETTER)
    profile = Profile(contacts={"telegram": "@candidate", "email": "candidate@example.com"})

    draft = gen.cover_letter_draft("Вакансия рекрутера, удалённая работа.", profile,
                                   cfg=Config(), cv_texts=[CV])

    assert gen._letter.call_args.kwargs["email"] is False
    assert gen._letter.call_args.kwargs["extras"] == []
    assert draft.text.endswith("Telegram: @candidate")
    assert "candidate@example.com" not in draft.text


def test_letter_preserves_code_owned_format_location_and_extra_lines(monkeypatch):
    gen = TextGen.__new__(TextGen)
    gen.generation_model = "test"
    gen._call = Mock()
    generate_mock = Mock(return_value=letter_whole.WholeLetterResult(text=LETTER))
    monkeypatch.setattr(letter_whole, "generate", generate_mock)
    profile = Profile(
        location_phrase_ru="в Ереване",
        scoring={"format_preference": "remote_only", "employment_preference": "full_time"},
    )

    gen._letter("Вакансия рекрутера, удалённая работа.", profile, title="Рекрутер",
                cv_texts=[CV], extras=["Резюме во вложении."], email=False, cfg=Config())

    assert generate_mock.call_args.kwargs["code_lines"] == [
        "Рассматриваю удаленную, полную занятость. Нахожусь в Ереване.",
        "Резюме во вложении.",
    ]


def test_email_and_tg_integration_pass_email_flag_and_cv_code_line():
    profile = Profile(contacts={"telegram": "@candidate"})
    email_gen = textgen_with_result("Subject: Recruiter\nHello!\nI recruited specialists.\nHappy to talk.")
    email = email_gen.outreach_draft("Recruiter, remote work", profile, doubts=[], cfg=Config(),
                                    cv_texts=["I recruited specialists."], email=True)
    assert email_gen._letter.call_args.kwargs["email"] is True
    assert email_gen._letter.call_args.kwargs["extras"] == ["CV attached."]
    assert email.text.startswith("Subject: Recruiter")

    tg_gen = textgen_with_result("Hello!\nI recruited specialists.\nHappy to talk.")
    tg = tg_gen.outreach_draft("Recruiter, remote work", profile, with_signature=False,
                               doubts=[], cfg=Config(), cv_texts=["I recruited specialists."])
    assert tg_gen._letter.call_args.kwargs["email"] is False
    assert tg_gen._letter.call_args.kwargs["extras"] == ["CV attached."]
    assert "@candidate" not in tg.text


def test_live_smoke_passes_profiles_for_contact_masking(monkeypatch, tmp_path):
    from types import SimpleNamespace

    from scripts import proto_letters_74a, smoke_298

    profiles = {"lead": Profile(letter_samples=SAMPLES)}
    install = SimpleNamespace(root=tmp_path, profiles=profiles, cfg=Config())
    built = Mock()
    monkeypatch.setattr(smoke_298.letter_cv, "cv_texts", lambda *_: [CV])
    monkeypatch.setattr(proto_letters_74a, "load_vacancies", lambda *_: [])
    monkeypatch.setattr(smoke_298, "build_textgen", built)

    smoke_298.run_live(tmp_path, install=install, profile_key="lead", out=tmp_path / "report.md")

    assert built.call_args.kwargs["profiles"] is profiles



@pytest.mark.parametrize("reply", [
    '{"ok":false,"issues":[]}',
    '{"ok":true,"issues":[{"class":1,"text":"новый факт","is_discrepancy":true}]}',
])
def test_judge_contradictory_ok_and_issues_are_unreadable(reply):
    assert letter_whole.parse_judge(reply) is None


@pytest.mark.parametrize("cv_texts", [[], ["  \n"]])
def test_empty_cv_is_weak_and_blocks_validation(cv_texts):
    from core.text_gen import LetterDraft, validation_warnings

    result, _ = generate(iter((ANALYSIS, LETTER, '{"ok":true,"issues":[]}')), cv_texts=cv_texts)

    assert result.weak_cv is True
    warnings = validation_warnings(LetterDraft(result.text, weak_cv=result.weak_cv))
    assert warnings == ["CV: отсутствует или не на языке вакансии; нужна ручная проверка"]


def test_generic_letter_without_cv_evidence_is_not_clean():
    generic = ("Здравствуйте!\nМне было бы интересно обсудить сотрудничество и ответить на вопросы.\n"
               "Буду рад созвониться.")
    result, _ = generate(iter((ANALYSIS, generic, generic, generic)))

    assert result.check_failures == ["нет подтверждённого факта из CV"]
    assert len(result.report["attempts"]) == 3


def test_cv_evidence_accepts_fact_in_vacancy_intro_line():
    body = "Здравствуйте!\nЗакрывал вакансии по бэкенду.\nБуду рад созвониться."
    cv = "Закрывал вакансии по бэкенду и дата-науке для продуктовых команд заказчиков."

    assert letter_whole.cv_evidence(body, cv) is True


def test_body_words_counts_unrecognized_edges_as_content():
    paragraph = "подбор " * 40
    assert letter_whole.body_words("\n".join([paragraph, paragraph, paragraph]), []) == 120

    content = "подбор " * 110
    assert letter_whole.body_words(f"Здравствуйте!\n{content}\nБуду рад созвониться.", []) == 110


def test_email_code_phrase_is_inserted_after_greeting_not_before_subject():
    gen = textgen_with_result("Subject: Recruiter\nHello!\nI recruited specialists.\nHappy to talk.")
    vacancy = "Recruiter, remote work. Please include the word 'pineapple' in your cover letter."

    draft = gen.outreach_draft(vacancy, Profile(), doubts=[], cfg=Config(),
                               cv_texts=["I recruited specialists."], email=True)

    assert draft.text.splitlines()[:3] == ["Subject: Recruiter", "Hello!", "pineapple"]


def test_email_code_phrase_already_in_subject_is_not_duplicated():
    gen = textgen_with_result("Subject: Pineapple recruiter\nHello!\nI recruited specialists.\nHappy to talk.")
    vacancy = "Recruiter, remote work. Please include the word 'pineapple' in your cover letter."

    draft = gen.outreach_draft(vacancy, Profile(), doubts=[], cfg=Config(),
                               cv_texts=["I recruited specialists."], email=True)

    assert draft.text.casefold().count("pineapple") == 1
    assert draft.text.splitlines()[1] == "Hello!"
