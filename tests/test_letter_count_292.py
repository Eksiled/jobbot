"""#292: число фактов определяется оценкой модуля письма."""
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


def _call(score):
    def call(prompt, max_tokens, temperature=0.4):
        if "выбрать из его резюме" in prompt:
            return f'{{"lines": [1, 2, 3, 4], "score": {score}, "adjacent": false, "groups": []}}'
        if "проверяешь один абзац" in prompt:
            return '{"ok": true, "issues": []}'
        return "Закрывал вакансии по бэкенду."
    return call


def _gen(score, length=None, **kwargs):
    return letter_gen.generate(
        call=_call(score), cfg=_letters_cfg(Config()).builder, name="Иван Петров", headline="Recruiter", cv_texts=[CV], vacancy_text=VAC,
        title="Рекрутер", russian=True, manner="", today=date(2026, 11, 18), rng=random.Random(1), mask=lambda t: t, leaks=lambda t: [],
        length=length, **kwargs)


@pytest.mark.parametrize(("score", "want"), [(80, 3), (65, 2), (45, 1), (0, 0)])
def test_count_follows_letter_selection_score(score, want):
    report = _gen(score, length="long").report
    assert report["score"] == score and report["want"] == want
    assert "count_score" not in report and "count_score_source" not in report


def test_generate_rejects_card_match():
    with pytest.raises(TypeError, match="match_score"):
        _gen(80, match_score=45)


def test_manner_cap_still_applies():
    assert _gen(85, length="medium").report["want"] == 2
    assert _gen(85, length="long").report["want"] == 3


def _textgen():
    gen = object.__new__(TextGen)
    gen.generation_model, gen.fallback = "fake", None
    gen._voice = lambda: None
    gen._call = lambda model, prompt, max_tokens, **kw: _call(80)(prompt, max_tokens)
    return gen


@pytest.mark.parametrize("method", ["cover_letter_draft", "outreach_draft"])
def test_textgen_uses_letter_score_and_rejects_card_match(method):
    gen = _textgen()
    profile = SimpleNamespace(name="Иван Петров", headline="Recruiter", location="", contacts={}, scoring={})
    draft_method = getattr(gen, method)
    kwargs = {"cfg": Config(), "cv_texts": [CV]}
    if method == "outreach_draft":
        kwargs["doubts"] = []
    assert draft_method(VAC, profile, **kwargs).report["want"] == 2
    with pytest.raises(TypeError, match="match_score"):
        draft_method(VAC, profile, match_score=45, **kwargs)


@pytest.mark.parametrize("method", ["cover_letter_draft", "outreach_draft"])
def test_fallback_receives_no_card_match(method):
    gen = _textgen()
    gen._letter = Mock(side_effect=RuntimeError("down"))
    gen.fallback = SimpleNamespace(cover_letter_draft=Mock(return_value="fb"), outreach_draft=Mock(return_value=SimpleNamespace(
        text="", company_leak=[], low_facts=False, weak_cv=False)))
    profile = SimpleNamespace(name="", headline="", location="", contacts={}, scoring={})
    kwargs = {"cfg": Config()}
    if method == "outreach_draft":
        kwargs["doubts"] = []
    getattr(gen, method)(VAC, profile, **kwargs)
    fallback = getattr(gen.fallback, method)
    fallback.assert_called_once()
    assert "match_score" not in fallback.call_args.kwargs
