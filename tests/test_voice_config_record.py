"""Regression coverage for voice configuration and approved records."""

import logging

import pytest
from pydantic import ValidationError

from core.config import Config, Profile, VoiceCfg
from core.voice import Tone, approved_tone, style_record


def test_voice_defaults_and_limits():
    cfg = Config().voice
    assert cfg.slot_counts == {"work_formal": 1, "work_informal": 2, "friends": 2, "english": 1}
    assert cfg.english_min_level == "B1"
    assert cfg.sample_limits().max_chars == 3000
    assert cfg.tone_limits().max_items == 5


@pytest.mark.parametrize("kwargs", [
    {"slot_counts": {"friends": True}}, {"slot_counts": {"other": 1}},
    {"slot_counts": {"friends": -1}}, {"english_min_level": "unknown"},
    {"min_chars": 3000}, {"min_letter_share": 1.1}, {"duplicate_ratio": -0.1},
    {"max_items": 0}, {"max_item_chars": 0},
])
def test_invalid_voice_config(kwargs):
    with pytest.raises(ValidationError):
        VoiceCfg(**kwargs)


def test_approved_tone_requires_valid_record(caplog):
    tone = Tone("neutral", "short", "none", "vy", "neutral", (), (), ("До связи",))
    limits = VoiceCfg().tone_limits()
    record = style_record(tone, "2026-11-14T12:00:00Z")
    assert approved_tone(record, limits) == tone
    assert approved_tone({"tone": record["tone"]}, limits) is None
    assert approved_tone({"tone": "legacy", "approved_at": "date"}, limits) is None
    record["tone"]["gender"] = "private text"
    with caplog.at_level(logging.WARNING):
        assert approved_tone(record, limits) is None
    assert "private text" not in caplog.text


def test_invalid_profile_style_warns_without_value(caplog):
    with caplog.at_level(logging.WARNING):
        assert Profile(style="private text").style == {}
    assert "private text" not in caplog.text
