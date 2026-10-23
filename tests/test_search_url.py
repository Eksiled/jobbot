"""Тесты построения URL поиска HH (роли, мультистрана, пустой текст)."""
from core.config import HhSearchCfg
from part_hh import parser


def test_roles_and_area_list():
    s = HhSearchCfg(text="", professional_role=[118, 69, 171],
                    area=[113, 40], schedule="remote")
    url = parser.build_search_url("https://hh.ru", s)
    assert "professional_role=118" in url
    assert "professional_role=69" in url
    assert "professional_role=171" in url
    assert "area=113" in url and "area=40" in url
    assert "schedule=remote" in url
    assert "text=" not in url            # пустой текст не добавляем (шумит)


def test_text_and_int_area():
    s = HhSearchCfg(text="рекрутер", area=113)
    url = parser.build_search_url("https://hh.ru", s)
    assert "text=" in url
    assert "area=113" in url


def test_extra_params_and_experience():
    s = HhSearchCfg(text="", area=1, experience="moreThan6",
                    extra_params={"order_by": "publication_time"})
    url = parser.build_search_url("https://hh.ru", s)
    assert "experience=moreThan6" in url
    assert "order_by=publication_time" in url


def test_vacancy_id_extract():
    assert parser.vacancy_id("https://hh.ru/vacancy/12345?x=1") == "12345"
    assert parser.vacancy_id("/vacancy/999") == "999"
    assert parser.vacancy_id("https://hh.ru/employer/1") is None
    assert parser.vacancy_id(None) is None
