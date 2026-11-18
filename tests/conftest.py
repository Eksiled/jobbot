"""Shared fixtures."""
import pytest

from core import style_gate


@pytest.fixture
def no_style_gate(monkeypatch):
    """Rule 4b (#150): run a test as if the letter manner were saved (profiles in these tests have none).

    Opt in explicitly: `pytestmark = pytest.mark.usefixtures('no_style_gate')` or a fixture argument.
    """
    monkeypatch.setattr(style_gate, "style_missing", lambda *_: False)

    async def _go(_ctx):
        return style_gate.GO

    monkeypatch.setattr(style_gate, "ask", _go)


@pytest.fixture(autouse=True)
def no_cv_io_for_letters(monkeypatch):
    """#262: письмо-конструктор читает CV с диска (`data/cv/<профиль>/`); тесты диалогов HH/TG файлов CV не имеют — чтение CV заглушено.

    Тесты самого чтения CV (`tests/test_letter_cv.py`) зовут `core.letter_cv` напрямую и заглушку не затрагивают."""
    from part_hh import runner

    async def _no_cv(_ctx, _key):
        return []

    monkeypatch.setattr(runner, "_cv_texts", _no_cv)
