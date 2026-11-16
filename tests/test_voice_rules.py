"""#190 Ч2: правила голоса — разбор ответа нейросети, хранение статусов, блок в промпте писем."""
import json
from unittest.mock import Mock

from core.config import Config, Profile
from core.letter_manner import manner_to_dict, parse_answers, sample_stats
from core.text_gen import TextGen, manner_block
from core.voice_rules import (
    build_prompt,
    confirmed_texts,
    known_texts,
    parse_rules,
    rules_lines,
    voice_rules_from_style,
    with_decisions,
)

CFG = Config().letters
SAMPLES = ["привет) глянул твоё резюме, выглядит интересно\nпо опыту совпадаем, давай созвонимся)",
           "добрый день) вакансию видел, откликнулся\nсейчас в поиске, готов на удалёнку)"]
RULES = ["Заканчивай фразу скобкой вместо точки", "Пиши короткими фразами без вводных слов",
         "Обращайся на «ты», без официальных оборотов", "Не ставь восклицательные знаки"]


def _raw(rules):
    return json.dumps({"rules": rules}, ensure_ascii=False)


def test_parse_valid():
    assert parse_rules(_raw(RULES), SAMPLES, [], CFG) == RULES


def test_parse_fenced_and_bare_list():
    assert parse_rules("```json\n" + _raw(RULES) + "\n```", SAMPLES, [], CFG) == RULES
    assert parse_rules(json.dumps(RULES, ensure_ascii=False), SAMPLES, [], CFG) == RULES


def test_parse_garbage_is_none_not_empty():
    for raw in (None, "", "не json", "{}", '{"rules": "x"}', "42", _raw([]), _raw(RULES[:2]), _raw([1, None, {}])):
        assert parse_rules(raw, SAMPLES, [], CFG) is None


def test_parse_caps_at_max():
    many = ["Пиши короткими фразами", "Ставь скобку вместо точки", "Обращайся на «ты»", "Не используй эмодзи",
            "Начинай фразы с маленькой буквы", "Избегай вводных слов", "Соединяй мысли через запятую",
            "Не пиши восклицательных знаков"]
    assert len(parse_rules(_raw(many), SAMPLES, [], CFG)) == CFG.voice_rules_max


def test_parse_drops_junk_items_but_keeps_rest():
    rules = RULES[:3] + ["x", "а" * 400, "Пиши мне на a@b.co", "- ", 5, "Смотри t.me/foo тут", "две\nстроки здесь вот"]
    assert parse_rules(_raw(rules), SAMPLES, [], CFG) == RULES[:3]


def test_parse_strips_list_markers():
    marked = ["1. " + RULES[0], "- " + RULES[1], "• " + RULES[2]]
    assert parse_rules(_raw(marked), SAMPLES, [], CFG) == RULES[:3]


def test_parse_drops_duplicates():
    rules = RULES[:3] + ["Заканчивай фразу скобкой вместо точки!", "заканчивай фразу скобкой вместо точки"]
    assert parse_rules(_raw(rules), SAMPLES, [], CFG) == RULES[:3]


def test_parse_drops_verbatim_copy_of_sample():
    copy = "Начинай с «глянул твоё резюме, выглядит интересно»"
    assert parse_rules(_raw([copy] + RULES[:3]), SAMPLES, [], CFG) == RULES[:3]
    assert parse_rules(_raw([copy] + RULES[:2]), SAMPLES, [], CFG) is None


def test_parse_skips_known_but_keeps_validity():
    out = parse_rules(_raw(RULES), SAMPLES, [RULES[0], RULES[1]], CFG)
    assert out == RULES[2:]
    assert parse_rules(_raw(RULES[:3]), SAMPLES, RULES[:3], CFG) == []       # всё уже решено: валидно, но нового нет


def test_build_prompt_has_samples_as_data_and_known():
    prompt = build_prompt(SAMPLES, ["не ставь «!»"], max_chars=160)
    assert json.dumps(SAMPLES[0], ensure_ascii=False)[1:-1] in prompt
    assert "не ставь" in prompt and "до 160 знаков" in prompt and '"rules"' in prompt
    assert "уже обработаны" not in build_prompt(SAMPLES, [], max_chars=160)


def test_storage_statuses_and_unknown_items():
    style = {"voice_rules": [{"text": "a rule", "status": "confirmed", "at": "t1"},
                             {"text": "bad", "status": "weird", "at": "t"}, "junk", {"text": "", "status": "confirmed"},
                             {"text": "no", "status": "rejected", "at": "t2"}]}
    rules = voice_rules_from_style(style)
    assert [(r.text, r.status) for r in rules] == [("a rule", "confirmed"), ("no", "rejected")]
    assert confirmed_texts(style) == ["a rule"]
    assert known_texts(style) == ["a rule", "no"]
    assert voice_rules_from_style({}) == voice_rules_from_style(None) == voice_rules_from_style({"voice_rules": 3}) == []


def test_with_decisions_appends_updates_ignores_bad():
    style = {"voice_rules": [{"text": "Пиши коротко", "status": "confirmed", "at": "t1"}]}
    out = with_decisions(style, [("Не ставь «!»", "rejected"), ("пиши коротко.", "rejected"), ("x", "bogus"), ("", "confirmed")], "t2")
    assert out == [{"text": "Пиши коротко", "status": "rejected", "at": "t2"},
                   {"text": "Не ставь «!»", "status": "rejected", "at": "t2"}]
    assert with_decisions({}, [], "t") == []


# --- manner_block ---

def _style(rules=None):
    manner = parse_answers({"capitals": "lower", "emoji": "none", "paren_smiley": "yes", "length": "short",
                            "address": "ty", "informality": "casual"})
    style = {"manner": {**manner_to_dict(manner), "stats": dict(sample_stats(SAMPLES))}}
    if rules is not None:
        style["voice_rules"] = rules
    return style


def test_manner_block_without_rules_is_unchanged():
    base = manner_block(Profile(style=_style()), russian=True)
    for rules in ([], [{"text": "nope", "status": "rejected", "at": "t"}]):
        assert manner_block(Profile(style=_style(rules)), russian=True) == base
    assert "Подтверждённые" not in base


def test_manner_block_with_confirmed_rules():
    rules = [{"text": RULES[0], "status": "confirmed", "at": "t"}, {"text": RULES[1], "status": "rejected", "at": "t"}]
    block = manner_block(Profile(style=_style(rules)), russian=True)
    assert f"- {RULES[0]}" in block and RULES[1] not in block
    assert block.index(RULES[0]) < block.index("Приветствие и завершение")
    assert rules_lines(_style(rules)) == f"- {RULES[0]}"


def test_no_manner_means_no_rules_block():
    style = {"voice_rules": [{"text": RULES[0], "status": "confirmed", "at": "t"}]}
    assert manner_block(Profile(style=style), russian=True) == ""


# --- TextGen.extract_voice_rules ---

def _gen(*answers):
    gen = TextGen.__new__(TextGen)
    gen.relevance_model = "m"
    gen._call = Mock(side_effect=list(answers))
    return gen


def test_extract_ok():
    gen = _gen(_raw(RULES))
    assert gen.extract_voice_rules(SAMPLES, [], cfg=Config()) == RULES
    assert gen._call.call_count == 1


def test_extract_retries_once_then_none():
    assert _gen("мусор", _raw(RULES)).extract_voice_rules(SAMPLES, [], cfg=Config()) == RULES
    gen = _gen("мусор", "ещё мусор")
    assert gen.extract_voice_rules(SAMPLES, [], cfg=Config()) is None
    assert gen._call.call_count == 2


def test_extract_llm_error_is_none_not_empty():
    gen = _gen(RuntimeError("down"))
    assert gen.extract_voice_rules(SAMPLES, [], cfg=Config()) is None
    assert gen._call.call_count == 1


# --- черновик подтверждения ---

def test_draft_toggle_and_decisions():
    from core.voice_rules import check_draft, draft_decisions, new_draft, toggle
    draft = new_draft("abc123", "p1", RULES[:3])
    assert check_draft(draft) == draft
    assert draft_decisions(draft) == [(r, "confirmed") for r in RULES[:3]]
    draft = toggle(toggle(draft, 1), 2)
    assert draft["off"] == [1, 2]
    assert toggle(draft, 2)["off"] == [1]
    assert [s for _, s in draft_decisions(draft)] == ["confirmed", "rejected", "rejected"]
    assert toggle(draft, 3) is None and toggle(draft, -1) is None


def test_draft_check_rejects_corrupt():
    from core.voice_rules import check_draft, new_draft
    good = new_draft("abc123", "p1", RULES[:3])
    for bad in (None, {}, {**good, "version": 2}, {**good, "run": ""}, {**good, "profile_key": 3}, {**good, "rules": []},
                {**good, "rules": [1]}, {**good, "off": [5]}, {**good, "off": ["0"]}, {**good, "off": True}):
        assert check_draft(bad) is None


def test_guard_line_only_with_confirmed_rules_in_both_letter_prompts():
    from core.text_gen import VOICE_RULES_GUARD
    plain = manner_block(Profile(style=_style()), russian=True)
    assert VOICE_RULES_GUARD not in plain and VOICE_RULES_GUARD not in manner_block(
        Profile(style=_style([{"text": "x", "status": "rejected", "at": "t"}])), russian=True)
    rules = [{"text": RULES[0], "status": "confirmed", "at": "t"}]
    profile = Profile(style=_style(rules))
    for with_closing in (True, False):       # cover_letter uses the default, outreach_draft with_closing=False
        block = manner_block(profile, russian=True, with_closing=with_closing)
        assert block.count(VOICE_RULES_GUARD) == 1
        assert block.index(RULES[0]) < block.index(VOICE_RULES_GUARD) < block.index("Приветствие и завершение")
