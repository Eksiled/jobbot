from unittest.mock import Mock

import pytest

from core.config import Profile
from core.text_gen import OUTREACH_PROMPT, TextGen, cover_style_warning


@pytest.mark.parametrize('phrase', [
    'а не только на бумаге', 'а не просто', 'а не на словах', 'то есть я',
    'то есть мы', 'это значит, что', 'иными словами', 'по сути я',
])
def test_fact_justification_warning(phrase):
    assert cover_style_warning(phrase.upper())


@pytest.mark.parametrize('text', [
    'Я изучил это на бумаге.', 'Мы просто построили команду.',
    'По сути проекта я отвечал за подбор.', 'Это означает результат.',
    'Потому что есть ячейка и мысль.',
])
def test_fact_justification_warning_does_not_match_unrelated_prose(text):
    assert not cover_style_warning(text)


@pytest.mark.parametrize('method', ['cover_letter', 'outreach'])
def test_drafts_retry_once_and_normalize(method):
    gen = TextGen.__new__(TextGen)
    gen.generation_model = 'model'
    gen.fallback = None
    gen._call = Mock(side_effect=['Это значит, что опыт важен.', 'А не просто «опыт» — ещё; →'])
    assert getattr(gen, method)('vacancy', Profile()) == 'А не просто "опыт" - еще, /'
    assert gen._call.call_count == 2
    assert 'Предыдущий вариант' in gen._call.call_args_list[1].args[1]


@pytest.mark.parametrize('method', ['cover_letter', 'outreach'])
def test_drafts_without_warning_do_not_retry(method):
    gen = TextGen.__new__(TextGen)
    gen.generation_model = 'model'
    gen.fallback = None
    gen._call = Mock(return_value='Опыт — подбор; ещё.')
    assert getattr(gen, method)('vacancy', Profile()) == 'Опыт - подбор, еще.'
    assert gen._call.call_count == 1


@pytest.mark.parametrize('method', ['cover_letter', 'outreach'])
def test_retry_failure_uses_normalized_fallback(method):
    gen = TextGen.__new__(TextGen)
    gen.generation_model = 'model'
    gen._call = Mock(side_effect=['по сути я', RuntimeError('unavailable')])
    gen.fallback = Mock()
    getattr(gen.fallback, method).return_value = 'Ёж — опыт;'
    assert getattr(gen, method)('vacancy', Profile()) == 'Еж - опыт,'
    getattr(gen.fallback, method).assert_called_once()


def test_outreach_prompt_requires_paragraphs():
    assert '2-3 коротких абзаца с пустой строкой' in OUTREACH_PROMPT
