import re

from core.diagnostics import _HELP
from core.metrics import _OUTCOMES


def test_help_lists_commands_once():
    assert "/tg_replies" in _HELP
    assert "viewed" in _HELP
    commands = re.findall(r"^(/[a-z_]+)\b", _HELP, re.MULTILINE)
    assert len(commands) == len(set(commands))


def test_help_lists_responded_outcomes():
    line = next(line for line in _HELP.splitlines() if line.startswith("/responded "))
    outcomes = re.search(r"\[([^]]+)\]", line).group(1).split("|")
    assert set(_OUTCOMES) <= set(outcomes)


def test_help_lists_tg_reply_outcomes():
    line = next(line for line in _HELP.splitlines() if line.startswith("/tg_replies "))
    for outcome in ("собес", "отказ", "оффер", "ответ"):
        assert outcome in line
