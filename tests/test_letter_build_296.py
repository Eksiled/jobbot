from datetime import date
from pathlib import Path

import pytest

from core.letter_build import _is_prose_line, parse_jobs, specialty_years

TODAY = date(2026, 11, 23)
FIXTURES = Path(__file__).parent / "fixtures" / "letters"


@pytest.mark.parametrize(("filename", "specialty"), [
    ("cv_296_en.txt", "Recruitment Lead"), ("cv_296_ru.txt", "Рекрутер"),
])
def test_fixture_years(filename, specialty):
    assert specialty_years((FIXTURES / filename).read_text(encoding="utf-8"), specialty, TODAY) == 6


@pytest.mark.parametrize(("text", "specialty", "years"), [
    ("Food service 2016 - 2020\nMoved into IT recruitment in 2020.\n", "Recruitment Lead", 0),
    ("Общепит 2016 - 2020\nПерешла в рекрутинг в 2020 году.\n", "Рекрутер", 0),
    ("Food service 2016 - 2020. Moved into IT recruitment in 2020.\n", "Recruitment Lead", 0),
    ("Hospitality 2016 - 2020\nLine Cook\n", "Line Cook", 4),
    ("Acme 2019 - 2021\nSr. Recruiter\n", "Recruiter", 2),
    ("Recruiter. 2019 - 2021", "Recruiter", 2),
    ("Acme Co. Recruiter 2019 - 2021", "Recruiter", 2),
    ("Acme 2019 - 2021 Recruiter", "Recruiter", 2),
])
def test_role_years(text, specialty, years):
    assert specialty_years(text, specialty, TODAY) == years


@pytest.mark.parametrize(("line", "prose"), [
    ("Senior Technical Recruiter", False), ("HR Manager, Acme Inc.", False),
    ("Moved into IT recruitment in 2020.", True),
    ("last position - Line Cook. Moved into IT recruitment in 2020.", True),
    ('Recruiter!\u201d', True),
])
def test_prose_line(line, prose):
    assert _is_prose_line(line) is prose


def test_custom_abbreviations():
    assert not _is_prose_line("Recruiter at Acme Corp.", ("corp.",))
    assert "Recruiter" in parse_jobs("Acme Corp. Recruiter 2019 - 2021", TODAY, ("corp.",))[0].role_text


def test_semicolon_is_not_prose():
    assert _is_prose_line("Recruiter; contract") is False


@pytest.mark.parametrize(("specialty", "years"), [
    ("Recruiter", 2), ("Chef", 4),
])
def test_multiple_periods_on_one_line(specialty, years):
    text = "Recruiter 2020 - 2022. Chef 2016 - 2020"
    assert specialty_years(text, specialty, TODAY) == years
    assert "Recruiter" not in parse_jobs(text, TODAY)[1].role_text


@pytest.mark.parametrize("text", [
    "Recruiter (2020 - 2022), Sourcer 2018 - 2020",
    "2020 - 2022 Recruiter, 2018 - 2020 Sourcer",
])
def test_multiple_periods_in_same_sentence(text):
    jobs = parse_jobs(text, TODAY)
    assert "Recruiter" in jobs[0].role_text
    assert "Sourcer" not in jobs[0].role_text
    assert "Sourcer" in jobs[1].role_text
    assert "Recruiter" not in jobs[1].role_text
    assert specialty_years(text, "Recruiter", TODAY) == 2
    assert specialty_years(text, "Sourcer", TODAY) == 2


def test_skipped_period_still_bounds_roles():
    text = "Recruiter 2020 - 2022, Chef 2024 - 2023, Sourcer 2018 - 2020"
    jobs = parse_jobs(text, TODAY)
    assert len(jobs) == 2
    assert "Chef" not in jobs[0].role_text
    assert "Chef" not in jobs[1].role_text
    assert specialty_years(text, "Recruiter", TODAY) == 2
    assert specialty_years(text, "Sourcer", TODAY) == 2
