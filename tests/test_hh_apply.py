"""HH-отклик: детект анкеты работодателя (чистая функция, без браузера)."""
from part_hh.apply import has_questionnaire


def test_questionnaire_by_url():
    # После «Откликнуться» HH увёл на страницу отклика с вопросами
    assert has_questionnaire(
        "https://hh.ru/applicant/vacancy_response?vacancyId=138143533", "") is True


def test_questionnaire_by_text_markers():
    body = "здравствуйте. ответьте на вопросы работодателя, чтобы завершить отклик."
    assert has_questionnaire("https://hh.ru/vacancy/123", body) is True


def test_no_questionnaire_on_normal_page():
    # Обычная страница вакансии без анкеты — не ложно-положительно
    body = "вы откликнулись на вакансию. отклик доставлен работодателю."
    assert has_questionnaire("https://hh.ru/vacancy/123", body) is False


def test_no_questionnaire_empty():
    assert has_questionnaire(None, "") is False
    assert has_questionnaire("", "описание вакансии, требования, условия") is False
