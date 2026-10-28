"""HH-отклик: детект анкеты работодателя (чистая функция, без браузера)."""
import json
from html.parser import HTMLParser
from pathlib import Path

from part_hh.apply import application_confirmed, has_questionnaire
from part_hh.ranking import parse_hh_date

FIXTURES = Path(__file__).parent / "fixtures"


def test_application_confirmation_requires_positive_hh_marker():
    assert application_confirmed("Вы откликнулись на вакансию")
    assert application_confirmed("Отклик\u00a0доставлен работодателю")
    assert application_confirmed("ОТКЛИК ОТПРАВЛЕН")
    assert not application_confirmed("Заявка отправляется…")
    assert not application_confirmed("Письмо: True")


class _HHFixtureParser(HTMLParser):
    def __init__(self):
        super().__init__()
        self.visible_text = []
        self.jsonld = []
        self.times = []
        self._in_jsonld = False

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if tag == "script" and attrs.get("type") == "application/ld+json":
            self._in_jsonld = True
        if tag == "time" and attrs.get("datetime"):
            self.times.append(attrs["datetime"])

    def handle_endtag(self, tag):
        if tag == "script":
            self._in_jsonld = False

    def handle_data(self, data):
        text = data.strip()
        if not text:
            return
        if self._in_jsonld:
            self.jsonld.append(json.loads(text))
        else:
            self.visible_text.append(text)


def _parse_fixture(name):
    parser = _HHFixtureParser()
    parser.feed((FIXTURES / name).read_text(encoding="utf-8"))
    return parser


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


def test_questionnaire_dom_fixture():
    fixture = _parse_fixture("hh_questionnaire.html")
    body = " ".join(fixture.visible_text).lower()
    assert has_questionnaire("https://hh.ru/applicant/vacancy_response", body)


def test_publication_date_dom_fixture():
    fixture = _parse_fixture("hh_vacancy_date.html")
    posted = fixture.jsonld[0]["datePosted"]
    dt = parse_hh_date(posted, fixture.times[0], " ".join(fixture.visible_text))
    assert dt is not None
    assert (dt.year, dt.month, dt.day, dt.hour) == (2026, 10, 26, 15)
    assert dt.utcoffset().total_seconds() == 0
