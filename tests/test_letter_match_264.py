"""#264: число фактов в письме — по общему мэтчу бота (если передан), иначе по оценке конструктора; потолок по манере остаётся."""
import logging
import random
from datetime import date
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from core import letter_gen
from core.config import Config
from core.text_gen import TextGen, _letters_cfg

CV = ("Закрывал вакансии по бэкенду и дата-науке для продуктовых команд заказчиков.\n"
      "Вёл подбор кандидата от брифа до выхода на работу вместе с нанимающими руководителями.\n"
      "Выстроил процесс найма инженеров в стартапе с нуля и сократил срок закрытия роли.\n"
      "Запустил реферальную программу и закрыл по ней треть технических вакансий за квартал.\n")
VAC = "Ищем рекрутера в продуктовую команду. Удалённо. Закрывать технические вакансии."


def _call(prompt, max_tokens, temperature=0.4):
    if "выбрать из его резюме" in prompt:
        return '{"lines": [1, 2, 3, 4], "score": 80, "adjacent": false, "groups": []}'
    if "проверяешь один абзац" in prompt:
        return '{"ok": true, "issues": []}'
    return "Закрывал вакансии по бэкенду."


def _gen(match_score, length=None):
    return letter_gen.generate(
        call=_call, cfg=_letters_cfg(Config()).builder, name="Иван Петров", headline="Recruiter", cv_texts=[CV], vacancy_text=VAC,
        title="Рекрутер", russian=True, manner="", today=date(2026, 11, 18), rng=random.Random(1), mask=lambda t: t, leaks=lambda t: [],
        length=length, match_score=match_score)


def test_low_match_gives_one_fact_even_when_builder_score_is_high():
    result = _gen(45)
    assert result.report["want"] == 1 and result.report["count_score"] == 45 and result.report["count_score_source"] == "match"
    assert result.report["score"] == 80


def test_steps_and_cap_by_manner():
    assert _gen(65, length="long").report["want"] == 2
    assert _gen(85, length="medium").report["want"] == 2      # потолок манеры
    assert _gen(85, length="long").report["want"] == 3


def test_match_is_clamped_and_bool_ignored():
    assert _gen(250, length="long").report["count_score"] == 100 and _gen(-5).report["count_score"] == 0
    assert _gen(-5).report["want"] == 0
    assert _gen(True).report["count_score_source"] == "builder"      # bool — не мэтч


def test_no_match_uses_builder_score():
    result = _gen(None)
    assert result.report["want"] == 2 and result.report["count_score"] == 80      # 80 → 3 по ступеням, потолок манеры по умолчанию (medium) = 2 and result.report["count_score_source"] == "builder"


def _textgen():
    gen = object.__new__(TextGen)
    gen.generation_model, gen.fallback = "fake", None
    gen._voice = lambda: None
    gen._call = lambda model, prompt, max_tokens, **kw: _call(prompt, max_tokens)
    return gen


@pytest.mark.parametrize("method", ["cover_letter_draft", "outreach_draft"])
def test_textgen_passes_match_to_constructor(method):
    gen = _textgen()
    profile = SimpleNamespace(name="Иван Петров", headline="Recruiter", location="", contacts={}, scoring={})
    kwargs = {"cfg": Config(), "cv_texts": [CV], "match_score": 45}
    draft = (gen.cover_letter_draft(VAC, profile, "Рекрутер", **kwargs) if method == "cover_letter_draft"
             else gen.outreach_draft(VAC, profile, doubts=[], title="Рекрутер", **kwargs))
    assert draft.report["want"] == 1 and draft.report["count_score_source"] == "match"


def test_fallback_gets_match_score():
    gen = _textgen()
    gen._letter = Mock(side_effect=RuntimeError("down"))
    gen.fallback = SimpleNamespace(cover_letter_draft=Mock(return_value="fb"), outreach_draft=Mock(return_value=SimpleNamespace(
        text="", company_leak=[], low_facts=False, weak_cv=False)))
    profile = SimpleNamespace(name="", headline="", location="", contacts={}, scoring={})
    assert gen.cover_letter_draft(VAC, profile, cfg=Config(), match_score=45) == "fb"
    assert gen.fallback.cover_letter_draft.call_args.kwargs["match_score"] == 45
    gen.outreach_draft(VAC, profile, doubts=[], cfg=Config(), match_score=45)
    assert gen.fallback.outreach_draft.call_args.kwargs["match_score"] == 45


def test_tg_card_match_prefers_chosen_profile_score_then_general():
    import part_tg_outreach as outreach

    vac = {"id": 1, "match_scores": '{"a": {"score": 45}, "b": {"score": 90}}', "match_score": 90}
    ctx = SimpleNamespace(log=logging.getLogger("test"))
    assert outreach._card_match(ctx, vac, "a") == 45
    assert outreach._card_match(ctx, vac, "zzz") == 90      # нет оценки профиля — общий match_score
    assert outreach._card_match(ctx, {"id": 1, "match_scores": None, "match_score": None}, "a") is None


def test_tg_card_match_ignores_malformed_score_entries():
    import part_tg_outreach as outreach

    ctx = SimpleNamespace(log=logging.getLogger("test"))
    for raw in ('{"a": null}', '{"a": 5}', '{"a": {"score": "x"}}', '[1, 2]'):
        vac = {"id": 1, "match_scores": raw, "match_score": 70}
        assert outreach._card_match(ctx, vac, "a") == 70      # не падает, берёт общий match_score
