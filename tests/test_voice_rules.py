"""#190 Ч2: правила голоса — разбор ответа нейросети, хранение статусов, блок в промпте писем."""
import json
from unittest.mock import Mock

from core.config import Config
from core.letter_manner import manner_to_dict, parse_answers, sample_stats
from core.text_gen import TextGen, manner_block
from core.voice_rules import (
    build_prompt,
    confirmed_texts,
    known_texts,
    parse_rules,
    rules_lines,
    touches_manner_dimension,
    voice_rules_from_style,
    with_decisions,
)

CFG = Config().letters
SAMPLES = ["привет) глянул твоё резюме, выглядит интересно\nпо опыту совпадаем, давай созвонимся)",
           "добрый день) вакансию видел, откликнулся\nсейчас в поиске, готов на удалёнку)"]
RULES = ["Начинай сообщение сразу с сути, без вступлений", "Избегай вводных слов вроде «кстати»",
         "Предпочитай глаголы действия отглагольным существительным", "Завершай мысль вопросом, а не утверждением"]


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
    many = ["Начинай сообщение сразу с сути", "Избегай вводных слов вроде «кстати»", "Предпочитай глаголы действия",
            "Называй вещи прямо, без эвфемизмов", "Ставь главное слово в начало фразы", "Опускай уточнения, которые не нужны",
            "Связывай мысли союзом «и»", "Завершай мысль вопросом"]
    assert len(parse_rules(_raw(many), SAMPLES, [], CFG)) == CFG.voice_rules_max


def test_parse_drops_junk_items_but_keeps_rest():
    rules = RULES[:3] + ["x", "а" * 400, "Пиши мне на a@b.co", "- ", 5, "Смотри t.me/foo тут", "две\nстроки здесь вот"]
    assert parse_rules(_raw(rules), SAMPLES, [], CFG) == RULES[:3]


def test_parse_strips_list_markers():
    marked = ["1. " + RULES[0], "- " + RULES[1], "• " + RULES[2]]
    assert parse_rules(_raw(marked), SAMPLES, [], CFG) == RULES[:3]


def test_parse_drops_duplicates():
    rules = RULES[:3] + [RULES[0] + "!", RULES[0].lower()]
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
    base = manner_block(_style(), russian=True)
    for rules in ([], [{"text": "nope", "status": "rejected", "at": "t"}]):
        assert manner_block(_style(rules), russian=True) == base
    assert "Подтверждённые" not in base


def test_manner_block_with_confirmed_rules():
    rules = [{"text": RULES[0], "status": "confirmed", "at": "t"}, {"text": RULES[1], "status": "rejected", "at": "t"}]
    block = manner_block(_style(rules), russian=True)
    assert f"- {RULES[0]}" in block and RULES[1] not in block
    assert block.index(RULES[0]) < block.index("Приветствие и завершение")
    assert rules_lines(_style(rules)) == f"- {RULES[0]}"


def test_no_manner_means_no_rules_block():
    style = {"voice_rules": [{"text": RULES[0], "status": "confirmed", "at": "t"}]}
    assert manner_block(style, russian=True) == ""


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
    draft = new_draft("abc123", RULES[:3])
    assert check_draft(draft) == draft
    assert draft_decisions(draft) == [(r, "confirmed") for r in RULES[:3]]
    draft = toggle(toggle(draft, 1), 2)
    assert draft["off"] == [1, 2]
    assert toggle(draft, 2)["off"] == [1]
    assert [s for _, s in draft_decisions(draft)] == ["confirmed", "rejected", "rejected"]
    assert toggle(draft, 3) is None and toggle(draft, -1) is None


def test_draft_check_rejects_corrupt():
    from core.voice_rules import check_draft, new_draft
    good = new_draft("abc123", RULES[:3])
    for bad in (None, {}, {**good, "version": 2}, {**good, "run": ""}, {**good, "rules": []},
                {**good, "rules": [1]}, {**good, "off": [5]}, {**good, "off": ["0"]}, {**good, "off": True}):
        assert check_draft(bad) is None


def test_guard_line_only_with_confirmed_rules_in_both_letter_prompts():
    from core.text_gen import VOICE_RULES_GUARD
    plain = manner_block(_style(), russian=True)
    assert VOICE_RULES_GUARD not in plain and VOICE_RULES_GUARD not in manner_block(
        _style([{"text": "x", "status": "rejected", "at": "t"}]), russian=True)
    rules = [{"text": RULES[0], "status": "confirmed", "at": "t"}]
    profile = _style(rules)
    for with_closing in (True, False):       # cover_letter uses the default, outreach_draft with_closing=False
        block = manner_block(profile, russian=True, with_closing=with_closing)
        assert block.count(VOICE_RULES_GUARD) == 1
        assert block.index(RULES[0]) < block.index(VOICE_RULES_GUARD) < block.index("Приветствие и завершение")


# --- #252: правила не трогают измерения параметров манеры ---

OWNER_BAD = ["Пиши строчными буквами, без заглавных", "Обращайся на «ты», допускай сленг",
             "Используй скобки и многоточия в конце фраз"]


def test_dimension_rules_are_dropped_before_the_person_sees_them():
    """Баг #252: правила про регистр/обращение/пунктуацию противоречили параметрам и показывались человеку."""
    assert parse_rules(_raw(OWNER_BAD + RULES[:3]), SAMPLES, [], CFG) == RULES[:3]
    # всё отсеяно по измерениям: «подходящих правил нет» ([]), а не сбой (None) — без повторного вызова нейросети
    assert parse_rules(_raw(OWNER_BAD), SAMPLES, [], CFG) == []
    assert parse_rules(_raw(OWNER_BAD[:2] + RULES[:1]), SAMPLES, [], CFG) == RULES[:1]     # 1 годное + 2 отсеянных ≥ минимума
    assert parse_rules(_raw(OWNER_BAD[:1] + RULES[:1]), SAMPLES, [], CFG) is None          # мало и без «вины» фильтра — сбой
    assert parse_rules(_raw(["x", 5]), SAMPLES, [], CFG) is None                           # мусор по-прежнему сбой
    assert parse_rules(_raw(OWNER_BAD), SAMPLES, [], CFG, min_valid=0) == []


def test_touches_manner_dimension_names_the_dimension():
    cases = {
        "Начинай фразы с заглавной буквы": "capitals", "Write in lowercase": "capitals",
        "Обращайся на «вы»": "address", "Use a casual tone": "informality", "Пиши без смайликов": "emoji",
        "Never use exclamation marks": "punctuation", "Ставь «)» после фразы": "punctuation",
        "Делай фразы короткими": "length", "Пиши о себе в женском роде": "gender",
    }
    for text, dimension in cases.items():
        assert touches_manner_dimension(text, CFG) == dimension, text


def test_dimension_match_is_by_word_not_substring():
    """Класс A: «вы» не должно срабатывать внутри «выбирай»/«выражение», «ты» — внутри «мысли»/«цветы»."""
    for text in ("Выбирай глаголы вместо оборотов", "Избегай выражений вроде «в рамках»", "Связывай мысли союзом «и»",
                 "Начинай с сути, без вступлений", "Prefer verbs over nouns", "Avoid hedging words like «maybe»"):
        assert touches_manner_dimension(text, CFG) is None, text


def test_markers_come_from_config():
    cfg = CFG.model_copy(update={"voice_rules_dimension_markers": {"x": [r"\bкстати\b"]}})
    assert touches_manner_dimension("Избегай слова «кстати»", cfg) == "x"
    assert touches_manner_dimension("Обращайся на «ты»", cfg) is None
    assert touches_manner_dimension("Обращайся на «ты»", object()) is None      # нет ключа — проверка выключена, не константа


def test_config_rejects_bad_marker_regex():
    import pytest
    with pytest.raises(ValueError):
        Config(letters={"voice_rules_dimension_markers": {"x": ["("]}})


def test_prompt_shows_manner_and_forbids_its_dimensions():
    manner = parse_answers({"capitals": "upper", "emoji": "none", "paren_smiley": "no", "length": "medium",
                            "address": "vy", "informality": "formal"})
    from core.letter_manner import manner_rules
    lines = manner_rules(manner, sample_stats(SAMPLES), "ru", edges=False)
    prompt = build_prompt(SAMPLES, [], max_chars=160, manner_lines=lines)
    assert "«)» не ставь" in prompt and "НЕ предлагай правил" in prompt and "ТОЛЬКО лексика" in prompt
    assert "пунктуация и регистр" not in prompt                  # прежний перечень «о чём правила» убран
    bare = build_prompt(SAMPLES, [], max_chars=160)
    assert "НЕ предлагай" in bare and "«)» не ставь" not in bare


def test_extract_passes_saved_manner_to_the_prompt():
    manner = parse_answers({"capitals": "upper", "emoji": "none", "paren_smiley": "no", "length": "medium",
                            "address": "vy", "informality": "formal"})
    voice = {"manner": {**manner_to_dict(manner), "stats": dict(sample_stats(SAMPLES))}}
    gen = _gen(_raw(OWNER_BAD + RULES[:3]))
    assert gen.extract_voice_rules(SAMPLES, [], cfg=Config(), voice=voice) == RULES[:3]
    sent = gen._call.call_args.args[1]
    assert "Каждая фраза с заглавной буквы" in sent and "«)» не ставь" in sent


def test_narrowed_markers_keep_lexical_rules_and_drop_dimension_ones():
    """Фикс находки 1: слова-омонимы измерений («обращай внимание», «длинные слова») — лексика, а не параметры."""
    lexical = ["Обращай внимание на детали вакансии", "Пиши короткими абзацами по делу", "Начинай с точки зрения компании",
               "Избегай длинных слов и терминов", "Давай конкретные примеры вместо общих слов", "Keep the tone of the vacancy",
               "Prefer long-term goals over short-term wording"]
    for text in lexical:
        assert touches_manner_dimension(text, CFG) is None, text
    dimension = {"Ставь точку в конце фразы": "punctuation", "Не ставь точку": "punctuation", "Пиши на «ты»": "address",
                 "Используй обращение к адресату по имени": "address",
                 "Тон неформальный": "informality", "Пиши короткими фразами": "length", "Фразы длинные": "length",
                 "Use short sentences": "length"}
    for text, dim in dimension.items():
        assert touches_manner_dimension(text, CFG) == dim, text
    assert touches_manner_dimension("Пиши в дружелюбном тоне", CFG) == "informality"
    assert touches_manner_dimension("Use a friendly tone", CFG) == "informality"


def test_prompt_manner_block_follows_sample_language():
    manner = parse_answers({"capitals": "upper", "emoji": "none", "paren_smiley": "no", "length": "medium",
                            "address": "vy", "informality": "formal"})
    voice = {"manner": {**manner_to_dict(manner), "stats": {}}}
    en = ["Hi, I saw your vacancy yesterday and it looks like a good fit for me.\nI did something similar before.",
          "Good afternoon, about hiring: I closed five positions last quarter, happy to share the details."]
    gen = _gen(_raw(RULES))
    gen.extract_voice_rules(en, [], cfg=Config(), voice=voice)
    sent = gen._call.call_args.args[1]
    assert "Capitalize every sentence" in sent and "Каждая фраза с заглавной" not in sent
    gen = _gen(_raw(RULES))
    gen.extract_voice_rules(SAMPLES, [], cfg=Config(), voice=voice)
    assert "Каждая фраза с заглавной" in gen._call.call_args.args[1]


def test_extract_all_dimension_rules_is_empty_without_retry():
    gen = _gen(_raw(OWNER_BAD))
    assert gen.extract_voice_rules(SAMPLES, [], cfg=Config()) == []
    assert gen._call.call_count == 1                       # без второго вызова нейросети
    gen = _gen("мусор", "ещё мусор")
    assert gen.extract_voice_rules(SAMPLES, [], cfg=Config()) is None and gen._call.call_count == 2


def test_address_markers_are_the_form_of_address_not_pronouns_or_formality_words():
    """Находка ревью: местоимение в цитате и «официальные обороты» — лексика, а не параметр «обращение»."""
    for text in ("Смягчай просьбы оборотами вроде «если вам удобно»", "Пиши, чем ты полезен команде",
                 "Избегай официальных оборотов вроде «в рамках»", "Avoid formal phrases like «kindly note»"):
        assert touches_manner_dimension(text, CFG) is None, text
    for text, dim in {"Обращайся на «ты» по имени": "address", "Пиши на вы": "address", "Тон официальный": "informality",
                      "Обращайся к адресату по имени": "address", "Не выкай коллегам": "address",
                      "Write on a first-name basis": "address", "Use a formal tone": "informality"}.items():
        assert touches_manner_dimension(text, CFG) == dim, text
