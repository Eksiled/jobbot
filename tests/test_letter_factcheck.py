"""#254: разбор ответа проверки фактов, порядок концовки, подключение к письмам."""
from __future__ import annotations

import logging
from types import SimpleNamespace

import pytest

from core.config import LettersCfg
from core.letter_factcheck import Claim, claims_instruction, parse_claims
from core.letter_order import move_format_before_closing
from core.text_gen import TextGen


# ---------- разбор ----------
def test_parse_clean_and_claims():
    assert parse_claims('{"claims": []}') == []
    got = parse_claims('```json\n{"claims": [{"quote": " вывел  кластер ", "problem": "в профиле вырос вдвое"}]}\n```')
    assert got == [Claim("вывел кластер", "в профиле вырос вдвое")]


@pytest.mark.parametrize("raw", [None, "", "всё хорошо", "{}", '{"claims": "нет"}', '{"claims": [1]}',
                                 '{"claims": [{"quote": "x"}]}', '{"claims": [{"quote": "", "problem": "p"}]}',
                                 "[]", '{"claims": ['])
def test_parse_garbage_is_none_not_clean(raw):
    assert parse_claims(raw) is None


def test_parse_caps_claims():
    items = ",".join(f'{{"quote": "q{i}", "problem": "p"}}' for i in range(9))
    assert len(parse_claims('{"claims": [' + items + ']}', max_claims=3)) == 3


def test_instruction_has_previous_and_claims():
    note = claims_instruction("ПИСЬМО", [Claim("цитата", "проблема")])
    assert "ПИСЬМО" in note and "«цитата» — проблема" in note


# ---------- порядок концовки ----------
CLOSING = "Если профиль подходит, давайте созвонимся."


def test_format_moved_before_closing():
    text = f"Здравствуйте!\n\nОпыт.\n\n{CLOSING}\n\nРассматриваю удалённую работу.\nНахожусь в Москве."
    assert move_format_before_closing(text) == (
        f"Здравствуйте!\n\nОпыт.\n\nРассматриваю удалённую работу.\nНахожусь в Москве.\n\n{CLOSING}")


def test_format_order_already_right_or_absent_unchanged():
    ok = f"Привет!\n\nОпыт.\n\nНахожусь в Москве.\n\n{CLOSING}"
    assert move_format_before_closing(ok) == ok
    plain = f"Привет!\n\nОпыт.\n\n{CLOSING}"
    assert move_format_before_closing(plain) == plain
    assert move_format_before_closing("") == ""
    only = "Нахожусь в Москве."
    assert move_format_before_closing(only) == only


# ---------- подключение ----------
PROFILE = SimpleNamespace(name="Тест")
LETTER = "Здравствуйте!\n\nВывел IT-кластер необанка с 200 человек.\n\nЕсли профиль подходит, давайте созвонимся."
FIXED = "Здравствуйте!\n\nУвеличил команду IT-кластера необанка вдвое, до 200 человек.\n\nЕсли профиль подходит, давайте созвонимся."
BAD = '{"claims": [{"quote": "Вывел IT-кластер", "problem": "в профиле команда выросла вдвое"}]}'
CLEAN = '{"claims": []}'


class Fake(TextGen):
    def __init__(self, check_answers, letters):
        self.relevance_model = self.generation_model = "m"
        self.fallback = None
        self.checks, self.gen, self.check_answers, self.letters = [], [], list(check_answers), list(letters)

    def _call(self, model, prompt, max_tokens, temperature=0.6, **kw):
        if "Ты проверяешь готовое письмо" in prompt:
            self.checks.append(prompt)
            ans = self.check_answers.pop(0)
            if isinstance(ans, Exception):
                raise ans
            return ans
        self.gen.append(prompt)
        return self.letters.pop(0)


def run(fake, **letters_kw):
    cfg = SimpleNamespace(letters=LettersCfg(**letters_kw))
    return fake._letter_draft("PROMPT", 500, "Нужен рекрутёр", [], PROFILE, russian=True, cfg=cfg)


def test_clean_letter_one_extra_call():
    fake = Fake([CLEAN], [LETTER])
    assert run(fake) == LETTER
    assert len(fake.checks) == 1 and len(fake.gen) == 1


def test_claim_triggers_one_regen_with_hint():
    fake = Fake([BAD, CLEAN], [LETTER, FIXED])
    assert run(fake) == FIXED
    assert len(fake.gen) == 2 and "Вывел IT-кластер" in fake.gen[1] and LETTER in fake.gen[1]
    assert len(fake.checks) == 2


def test_still_bad_after_regen_keeps_better_and_warns(caplog):
    fake = Fake([BAD, BAD], [LETTER, FIXED])
    with caplog.at_level(logging.WARNING, logger="jobbot"):
        out = run(fake)
    assert out == FIXED and len(fake.gen) == 2      # не хуже → новый вариант (его просили исправить)
    assert any("остались утверждения" in r.message for r in caplog.records)


def test_regen_with_fewer_claims_wins():
    two = '{"claims": [{"quote": "a", "problem": "p"}, {"quote": "b", "problem": "p"}]}'
    fake = Fake([two, BAD], [LETTER, FIXED])
    assert run(fake) == FIXED


def test_check_failure_is_not_a_verdict(caplog):
    for bad in (RuntimeError("timeout"), "мусор"):
        fake = Fake([bad], [LETTER])
        with caplog.at_level(logging.WARNING, logger="jobbot"):
            assert run(fake) == LETTER
        assert len(fake.gen) == 1       # без перегенерации


def test_disabled_and_zero_regens():
    fake = Fake([], [LETTER])
    assert run(fake, fact_check=False) == LETTER and not fake.checks
    fake = Fake([BAD], [LETTER])
    assert run(fake, fact_check_regens=0) == LETTER and len(fake.gen) == 1


def test_regen_failure_keeps_first():
    class Boom(Fake):
        def _draft(self, prompt, *a, **k):
            if "Проверка фактов нашла" in prompt:
                raise RuntimeError("down")
            return LETTER
    assert run(Boom([BAD], [])) == LETTER


def test_regen_in_wrong_language_rejected():
    fake = Fake([BAD], [LETTER, "Hello! I scaled the team to 200 people and want to talk about this role."])
    assert run(fake) == LETTER


def test_regen_with_more_claims_rejected():
    two = '{"claims": [{"quote": "a", "problem": "p"}, {"quote": "b", "problem": "p"}]}'
    fake = Fake([BAD, two], [LETTER, FIXED])
    assert run(fake) == LETTER


def test_cover_draft_puts_location_before_closing():
    from core.config import Config, Profile
    letter = "Здравствуйте!\n\nОпыт в найме.\n\nЕсли профиль подходит, давайте созвонимся.\n\nНахожусь в Москве."
    fake = Fake([CLEAN], [letter])
    out = fake._cover_draft("Ищем рекрутёра. Удалённая работа.", Profile(name="Т", location="Москва"), cfg=Config())
    assert out.index("Нахожусь в Москве.") < out.index("давайте созвонимся")
