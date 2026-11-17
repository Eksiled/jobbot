from core import manner_edit as me
from core.letter_manner import manner_from_dict

REC = {"capitals": "upper", "emoji": "rare", "paren_smiley": False, "length": "medium", "address": "mixed",
       "informality": "formal", "gender": "male", "stats": {"x": 0.5}, "updated_at": "old"}
VOICE = {"version": 1, "manner": REC, "samples": ["a"], "voice_rules": [{"text": "t", "status": "confirmed", "at": "1"}]}


def test_describe_words():
    rows = {p: v for p, _, v in me.describe(REC)}
    assert rows["capitals"] == "С заглавной" and rows["paren_smiley"] == "Нет" and rows["gender"] == "Мужской"


def test_unknown_gender_label():
    assert me.value_label({**REC, "gender": None}, "gender").startswith("Не указывать")


def test_with_param_keeps_rest():
    out = me.with_param(VOICE, "capitals", "lower", "NEW")
    assert out["manner"]["capitals"] == "lower" and out["manner"]["updated_at"] == "NEW"
    assert out["manner"]["stats"] == REC["stats"] and out["samples"] == ["a"] and out["voice_rules"] == VOICE["voice_rules"]
    assert VOICE["manner"]["capitals"] == "upper"
    assert manner_from_dict(out["manner"]) is not None


def test_bool_and_gender():
    assert me.with_param(VOICE, "paren_smiley", "yes", "t")["manner"]["paren_smiley"] is True
    assert me.with_param(VOICE, "gender", "none", "t")["manner"]["gender"] is None
    assert me.with_param(VOICE, "gender", "female", "t")["manner"]["gender"] == "female"


def test_rejects_bad_input():
    assert me.with_param(VOICE, "capitals", "weird", "t") is None
    assert me.with_param(VOICE, "nope", "x", "t") is None
    assert me.with_param({}, "capitals", "lower", "t") is None
    assert me.with_param({"manner": {"capitals": "upper"}}, "capitals", "lower", "t") is None


def test_is_valid_record():
    assert me.is_valid_record(REC) and not me.is_valid_record({}) and not me.is_valid_record(None)


def test_rules_text_numbers_confirmed_only():
    from core.manner_edit import RULES_NONE, rules_text
    voice = {"voice_rules": [{"text": "А", "status": "confirmed", "at": "t"}, {"text": "Б", "status": "rejected", "at": "t"},
                             {"text": "В", "status": "confirmed", "at": "t"}]}
    out = rules_text(voice)
    assert "1. А" in out and "2. В" in out and "Б" not in out
    assert rules_text({}) == RULES_NONE and rules_text(None) == RULES_NONE
