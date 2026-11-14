"""Shared fixtures."""
import pytest

from core import style_gate


@pytest.fixture
def no_style_gate(monkeypatch):
    """Rule 4b (#150): run a test as if the letter style were approved (profiles in these tests have no tone).

    Opt in explicitly: `pytestmark = pytest.mark.usefixtures('no_style_gate')` or a fixture argument.
    """
    monkeypatch.setattr(style_gate, "style_missing", lambda *_: False)
    monkeypatch.setattr(style_gate, "person_style_missing", lambda *_: False)

    async def _go(_ctx):
        return style_gate.GO

    monkeypatch.setattr(style_gate, "ask", _go)
