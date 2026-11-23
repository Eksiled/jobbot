"""#287: имя кандидата и нейтральные кодовые фразы письма-конструктора."""
import random
from datetime import date
from pathlib import Path

import pytest
import yaml

from core import letter_build as lb


@pytest.mark.parametrize(("full_name", "expected"), [
    ("Кузнецов Олег Андреевич", "Олег"),
    ("Шевченко Олег Андреевич", "Олег"),
    ("Олег Андреевич Кузнецов", "Олег"),
    ("Марина Андреевна Кузнецова", "Марина"),
    ("Виктор Сафонов", "Виктор"),
    ("Марина Кузнецова", "Марина"),
    ("Константин Валентинов", "Константин"),
    ("Яков Сидоров", "Яков"),
    ("Олег Шевченко", "Олег"),
    ("Олег Ким", "Олег"),
    ("Анна Ли", "Анна"),
    ("Виктор", "Виктор"),
    ("John Smith", "John"),
    ("Кузнецов Олег", ""),
    ("Шевченко Олег", ""),
    ("Кузнецов", "Кузнецов"),
])
def test_first_name_full_and_ambiguous_russian_names(full_name, expected):
    assert lb.first_name(full_name, russian=True) == expected


def test_first_name_transliterates_name_after_surname():
    assert lb.first_name("Кузнецов Олег Андреевич", russian=False) == "Oleg"


def test_build_letter_uses_name_not_surname():
    letter, _ = lb.build_letter(
        russian=True,
        name="Кузнецов Олег Андреевич",
        headline="Recruiter",
        cv_text="",
        vacancy_text="",
        vacancy_title="Recruiter",
        paraphrase=lambda fact, problems: "",
        evidence=[],
        today=date(2026, 11, 20),
        cfg=lb.BuilderConfig(),
        rng=random.Random(1),
    )
    assert "Меня зовут Олег" in letter
    assert "Меня зовут Кузнецов" not in letter


@pytest.mark.parametrize(("russian", "expected"), [
    (True, "Я Recruiter."),
    (False, "I am a Recruiter."),
])
def test_introduction_without_name_uses_specialty(russian, expected):
    intro = lb.introduction("", "Recruiter", None, russian, title="Recruiter")
    assert expected in intro
    assert "Меня зовут" not in intro
    assert "My name is" not in intro


@pytest.mark.parametrize("russian", [True, False])
def test_introduction_without_name_and_specialty_has_only_vacancy(russian):
    intro = lb.introduction("", "", None, russian, title="Recruiter", rng=random.Random(1))
    assert intro in {with_title.format(title="Recruiter") for with_title, _ in lb.BuilderConfig().vacancy_lines["ru" if russian else "en"]}


def test_defective_closing_removed_from_code_and_config():
    phrase = "Если откликнется, готов рассказать подробнее."
    assert phrase not in lb.CLOSINGS["ru"]
    config = yaml.safe_load(Path("config/config.yaml").read_text(encoding="utf-8"))
    assert phrase not in config["letters"]["builder"]["closings"]["ru"]
