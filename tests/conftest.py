"""Shared fixtures."""
import pytest

from core import style_gate


@pytest.fixture(autouse=True)
def _approved_style_by_default(request, monkeypatch):
    """Rule 4b (#150): existing tests use profiles without an approved tone; they run as if it were approved.

    A module that tests the gate itself sets `REAL_STYLE_GATE = True` to keep the real behaviour.
    """
    if getattr(request.module, "REAL_STYLE_GATE", False):
        return
    monkeypatch.setattr(style_gate, "style_missing", lambda *_: False)

    async def _go(_ctx):
        return style_gate.GO

    monkeypatch.setattr(style_gate, "ask", _go)
