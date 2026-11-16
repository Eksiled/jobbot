"""Regression coverage for the voice (sample limits) configuration; the tone config is gone (#195)."""

import logging

import pytest
from pydantic import ValidationError

from core.config import Config, Profile, VoiceCfg


def test_voice_defaults_and_limits():
    cfg = Config().voice
    assert cfg.sample_limits().max_chars == 3000
    assert not hasattr(cfg, "tone_limits")


@pytest.mark.parametrize("kwargs", [
    {"min_chars": 3000}, {"min_letter_share": 1.1}, {"duplicate_ratio": -0.1},
])
def test_invalid_voice_config(kwargs):
    with pytest.raises(ValidationError):
        VoiceCfg(**kwargs)


def test_old_voice_keys_are_ignored():
    cfg = VoiceCfg(slot_counts={"friends": 1}, english_min_level="B1", max_items=5, instruction_words=["x"])
    assert not hasattr(cfg, "slot_counts") and cfg.min_chars == 200


def test_invalid_profile_style_warns_without_value(caplog):
    with caplog.at_level(logging.WARNING):
        assert Profile(style="private text").style == {}
    assert "private text" not in caplog.text
