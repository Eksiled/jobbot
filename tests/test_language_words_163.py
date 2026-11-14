import json
from types import SimpleNamespace

import pytest
from pydantic import ValidationError

from core.config import OnboardFormCfg
from core.onboard import extract_from_cv
from core.onboard_form import FollowUp, Refs, Reject, field_by_key, parse_languages


def test_repeated_same_level_is_not_conflict():
    assert parse_languages("English C1 (Advanced)") == ["английский C1"]
    assert parse_languages("Upper-Intermediate (B2) English") == ["английский B2"]
    assert isinstance(parse_languages("English B2 (Advanced)"), Reject)


@pytest.mark.parametrize("word,level", list(OnboardFormCfg().language_level_words.items()))
def test_configured_level_words(word, level):
    assert parse_languages(f"английский {word.upper()}") == [f"английский {level}"]


@pytest.mark.parametrize("word,level", [("upper intermediate", "B2"), ("pre-intermediate", "A2"),
                                         ("выше среднего", "B2")])
def test_compound_level_words(word, level):
    assert parse_languages(f"английский {word}") == [f"английский {level}"]


def test_words_are_whole_and_unknown_needs_followup():
    assert isinstance(parse_languages("fluentish"), FollowUp)
    assert isinstance(parse_languages("английский разговорный"), FollowUp)
    assert isinstance(parse_languages("английский неизвестный"), FollowUp)
    assert isinstance(parse_languages("английский B2 fluent"), Reject)
    assert field_by_key("languages").parse("английский basic", Refs(language_level_words={"basic": "A1"}), None) == [
        "английский A1"]


def test_bad_config_rejected():
    with pytest.raises(ValidationError):
        OnboardFormCfg(language_level_words={"basic": "Z9"})
    with pytest.raises(ValidationError):
        OnboardFormCfg(language_level_words={" ": "A1"})


def test_cv_extraction_uses_configured_language_words():
    textgen = SimpleNamespace(relevance_model="test", _call=lambda *args, **kwargs: json.dumps(
        {"languages": ["английский basic"]}))
    result = extract_from_cv("CV", textgen, Refs(language_level_words={"basic": "C1"}))
    assert result["form"]["languages"] == ["английский C1"]
