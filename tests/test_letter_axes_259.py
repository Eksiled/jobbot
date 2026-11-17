"""#259: письма по трём осям — промпты обоих писем в обоих режимах, метка варианта, помощники смоука."""
import pytest

from core.metrics import _fmt_letter_variants
from core.text_gen import (
    _STYLE_RULES,
    AXES_NUMBERS_NOTE,
    AXES_RULE,
    COVER_PROMPT,
    OUTREACH_PROMPT,
    facts_rule,
    letter_variant,
    pick_rule,
)
from scripts.smoke_259 import letter_stats


@pytest.mark.parametrize("russian", [True, False])
@pytest.mark.parametrize("mode", ["story", "numbers"])
def test_axes_in_both_letters_and_both_modes(mode, russian):
    for rule in (pick_rule(mode, russian=russian), facts_rule(mode, russian=russian)):
        assert AXES_RULE[russian] in rule
        assert AXES_NUMBERS_NOTE[(russian, mode == "story")] in rule and AXES_NUMBERS_NOTE[(russian, mode != "story")] not in rule


def test_story_has_no_profile_numbers_but_numbers_allows_one():
    assert "Цифр из профиля в письме нет" in pick_rule("story", russian=True)
    assert "одно число из профиля" in pick_rule("numbers", russian=True)


def test_axes_rule_content_ru():
    text = AXES_RULE[True]
    for part in ("должность в домене", "функционал", "опыт", "пропусти целиком", "явным обязательным требованием", "не больше трёх коротких фраз", "не пиши"):
        assert part in text


def test_old_rules_are_gone():
    for prompt in (COVER_PROMPT, OUTREACH_PROMPT, _STYLE_RULES):
        for old in ("1–2 сильнейших факта", "Выбирай факты опыта", "140 слов", "4-7 предложений", "явное жёсткое требование"):
            assert old not in prompt


def test_outreach_doubts_block_is_reference_only():
    assert "НЕ источник фраз" in OUTREACH_PROMPT and "{doubts}" in OUTREACH_PROMPT
    assert "Факты, которые снимают вопросы" not in OUTREACH_PROMPT


def test_variant_label_and_metrics_order():
    assert letter_variant({}) == "axes_neutral" and letter_variant(None) == "axes_neutral"
    rows = [dict(variant=v, sent=1, with_pair=0, edited=0, replied=0, interviews=0, edited_sent=0, edited_interviews=0,
                 unedited_sent=0, unedited_interviews=0) for v in ("manner", "neutral", "axes_neutral", "axes")]
    text = _fmt_letter_variants(rows)
    assert text.index("три оси + манера") < text.index("три оси, нейтральный") < text.index("манера кандидата (прежние)") < text.index("нейтральный тон (прежние)")


def test_smoke_letter_stats_skips_code_lines():
    letter = ("Здравствуйте!\n\nПоследние годы веду полный цикл подбора в IT. В рекрутменте шесть лет.\n\n"
              "По з/п - рассматриваю от 2000 USD/мес.\nРассматриваю удалённую, полную занятость.\nНахожусь в Ереване.\n\n"
              "Если профиль подходит, давайте созвонимся.\n\nTelegram: @x")
    st = letter_stats(letter)
    assert st["sentences"] == 2 and st["commas"] == 0 and st["longest"] == 8
