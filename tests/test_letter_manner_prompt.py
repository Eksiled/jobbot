"""Чистые правила сохранённой манеры; #298: письмо целиком использует образцы профиля."""
import pytest

from core.letter_manner import (
    Manner,
    manner_from_style,
    manner_rules,
    manner_to_dict,
    parse_answers,
    sample_stats,
)
from core.text_gen import manner_block

MARK = "МАНЕРА КАНДИДАТА"


def _manner(**over):
    base = {"capitals": "lower", "emoji": "none", "paren_smiley": True, "length": "short", "address": "vy",
            "informality": "light", "gender": "female"}
    return Manner(**{**base, **over})


def _style(manner=None, extra=None):
    stats = dict(sample_stats(["привет) как дела) ок", "да) сделаю) сегодня"]))
    return {"manner": {**manner_to_dict(manner or _manner()), "stats": stats, "updated_at": "x"}, **(extra or {})}


def test_cover_keeps_greeting_closing_but_outreach_has_no_closing():
    assert "нейтрального приветствия" in manner_block(_style(), russian=True)
    assert "нейтрального приветствия" not in manner_block(_style(), russian=True, with_closing=False)


@pytest.mark.parametrize("broken", [{"manner": "x"}, {"manner": {"capitals": "zzz"}}, {"manner": {}}])
def test_broken_manner_falls_back_to_neutral(broken):
    assert manner_block(broken, russian=True) == ""


def test_unknown_gender_gets_neutral_rule():
    block = manner_block(_style(_manner(gender=None)), russian=True)
    assert "без форм рода" in block


def test_manner_from_style_cleans_stats_and_edges_flag():
    style = {"manner": {**manner_to_dict(_manner()), "stats": {"emoji": 0.5, "bad": "x", "flag": True}}}
    manner, stats = manner_from_style(style)
    assert stats == {"emoji": 0.5}
    assert manner_from_style({}) is None and manner_from_style(None) is None
    assert parse_answers({}) is None
    with_edges = manner_rules(manner, stats, "ru")
    assert len(with_edges.splitlines()) == len(manner_rules(manner, stats, "ru", edges=False).splitlines()) + 1


def test_broken_manner_warns_once(caplog):
    import logging

    import core.text_gen as text_gen
    text_gen._broken_manner_warned = False
    broken = {"manner": {"capitals": "zzz"}}
    with caplog.at_level(logging.WARNING, logger="jobbot"):
        for _ in range(3):
            assert manner_block(broken, russian=True) == ""
    assert sum("manner is broken" in r.message for r in caplog.records) == 1


def test_letter_variant_manner_label():
    from core.text_gen import letter_variant
    with_manner = _style()
    assert letter_variant(with_manner) == "whole"
    assert letter_variant({}) == "whole"
    assert letter_variant() == "whole"
