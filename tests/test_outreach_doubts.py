import json
import logging
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from unittest.mock import MagicMock, Mock

import pytest

from core.config import Config, Profile
from core.letter_lang import DOUBT_RUSSIAN_SHARE, is_russian
from core.text_gen import TextGen


def generator():
    return TextGen('ollama', 'generation', 'relevance')


@pytest.mark.parametrize('wrapper', [lambda s: s, lambda s: '```json\n' + s + '\n```',
                                    lambda s: 'Here is the result: ' + s + ' done'])
def test_doubts_json_and_limit(wrapper):
    gen = generator()
    items = [{'doubt': f'Вопрос {i}', 'answer': 'fact'} for i in range(4)]
    gen._call = Mock(return_value=wrapper(json.dumps(items)))
    assert gen.recruiter_doubts('vacancy', Profile()) == [(f'Вопрос {i}', 'fact') for i in range(3)]
    assert gen._call.call_args.args[0] == 'relevance'


@pytest.mark.parametrize('raw', ['garbage', '[{"doubt": 4, "answer": "x"}]', '[invalid]'])
def test_doubts_failure_warns(raw, caplog):
    gen = generator()
    gen._call = Mock(return_value=raw)
    with caplog.at_level(logging.WARNING):
        assert gen.recruiter_doubts('vacancy', Profile()) == []
    assert 'recruiter doubts failed' in caplog.text


@pytest.mark.parametrize('has_cv, instruction', [(True, 'CV во вложении'), (False, 'можешь прислать CV')])
def test_draft_prompt_and_wrapper(has_cv, instruction):
    gen = generator()
    gen.recruiter_doubts = Mock(return_value=[('Hidden question', 'five years recruiting')])
    gen._draft = Mock(return_value='A short message')
    result = gen.outreach_draft('Recruiter vacancy', Profile(), with_signature=False, has_cv=has_cv, cfg=Config())
    prompt = gen._draft.call_args.args[0]
    assert 'five years recruiting' in prompt
    assert 'Hidden question' not in prompt
    assert 'Не больше трёх коротких абзацев' in prompt
    assert instruction in prompt
    assert 'Hidden question' not in result.text
    assert result.doubts == [('Hidden question', 'five years recruiting')]
    assert isinstance(gen.outreach('Recruiter vacancy', Profile(), with_signature=False, cfg=Config()), str)


def test_empty_doubts_and_fallback_reuses_map():
    gen = generator()
    gen.recruiter_doubts = Mock(return_value=[])
    gen._draft = Mock(return_value='draft')
    assert gen.outreach_draft('vacancy', Profile(), with_signature=False, cfg=Config()).text == 'draft'
    assert '(пусто)' in gen._draft.call_args.args[0]
    gen.recruiter_doubts = Mock(return_value=[('question', 'profile fact')])
    gen._draft = Mock(side_effect=RuntimeError('unavailable'))
    gen.fallback = generator()
    gen.fallback.recruiter_doubts = Mock(side_effect=AssertionError('second call'))
    gen.fallback._draft = Mock(return_value='fallback draft')
    result = gen.outreach_draft('vacancy', Profile(), with_signature=False, has_cv=False, cfg=Config())
    assert result.text == 'fallback draft'
    assert 'profile fact' in gen.fallback._draft.call_args.args[0]
    assert 'можешь прислать CV' in gen.fallback._draft.call_args.args[0]
    gen.recruiter_doubts.assert_called_once()
    gen.fallback.recruiter_doubts.assert_not_called()


def test_echoed_doubt_is_removed(caplog):
    gen = generator()
    gen.recruiter_doubts = Mock(return_value=[('Does the candidate have experience?', 'Five years')])
    gen._draft = Mock(return_value='Hello. DOES the candidate have experience?\nFive years recruiting.')
    with caplog.at_level(logging.WARNING):
        result = gen.outreach_draft('vacancy', Profile(), with_signature=False, cfg=Config())
    assert 'candidate have experience' not in result.text.lower()
    assert 'Five years recruiting' in result.text
    assert 'removed from draft' in caplog.text
    assert 'candidate have experience' not in caplog.text.lower()


def test_doubt_removal_preserves_paragraphs_and_other_sentences():
    gen = generator()
    gen._outreach_with_doubts = Mock(return_value=(
        'Hello there.\n\nI have experience. Hidden question here? Another fact.\n\nCV attached.'
    ))
    result = gen.outreach_draft('vacancy', Profile(), doubts=[('hidden question here', 'fact')], cfg=Config())
    assert result.text == 'Hello there.\n\nI have experience. Another fact.\n\nCV attached.'


def test_doubt_does_not_match_inside_longer_words():
    gen = generator()
    text = 'Our microrecruitmentexperience is relevant.\n\nCV attached.'
    gen._outreach_with_doubts = Mock(return_value=text)
    assert gen.outreach_draft('vacancy', Profile(), doubts=[('recruitmentexperience', 'fact')], cfg=Config()).text == text


def test_empty_guard_result_regenerates_once_without_doubts(caplog):
    gen = generator()
    gen._outreach_with_doubts = Mock(side_effect=['Hidden question here?', 'Hidden question here?'])
    with caplog.at_level(logging.WARNING):
        result = gen.outreach_draft('vacancy', Profile(), doubts=[('hidden question here', 'fact')], cfg=Config())
    assert result.text == 'Hidden question here?'
    assert gen._outreach_with_doubts.call_count == 2
    assert gen._outreach_with_doubts.call_args.args[-1] == []
    assert 'remains in regenerated draft' in caplog.text


def test_doubts_lazy_cache_without_init():
    gen = TextGen.__new__(TextGen)
    gen.relevance_model = 'relevance'
    gen._call = Mock(return_value='[{"doubt":"вопрос", "answer":"fact"}]')
    assert gen.recruiter_doubts('vacancy', Profile()) == [('вопрос', 'fact')]
    assert gen.recruiter_doubts('vacancy', Profile()) == [('вопрос', 'fact')]
    assert gen._call.call_count == 1
    assert gen._doubts_cache_lock is not None


def test_doubts_cache_concurrent_evictions():
    gen = TextGen.__new__(TextGen)
    gen.relevance_model = 'relevance'
    barrier = Barrier(8)
    gen._call = Mock(return_value='[{"doubt":"вопрос", "answer":"fact"}]')

    def access(worker):
        barrier.wait()
        return [gen.recruiter_doubts(f'vacancy {i}', Profile()) for i in range(worker, worker + 80)]

    with ThreadPoolExecutor(max_workers=8) as executor:
        results = list(executor.map(access, range(8)))
    assert all(result == [('вопрос', 'fact')] for group in results for result in group)
    assert len(gen._doubts_cache) <= 64


def test_doubts_cache_error_is_class_b(caplog):
    gen = generator()
    gen._doubts_cache = MagicMock()
    gen._doubts_cache.__contains__.side_effect = RuntimeError('private')
    with caplog.at_level(logging.WARNING):
        assert gen.recruiter_doubts('vacancy', Profile()) == []
    assert 'cache stage RuntimeError' in caplog.text
    assert 'private' not in caplog.text


def test_doubts_cache_keys_and_failure(caplog):
    gen = generator()
    gen._call = Mock(side_effect=[RuntimeError('private@example.com'),
                                  '[{"doubt":"вопрос", "answer":"fact"}]',
                                  '[]', '[]'])
    with caplog.at_level(logging.WARNING):
        assert gen.recruiter_doubts('vacancy', Profile()) == []
    assert 'private@example.com' not in caplog.text
    assert 'RuntimeError' in caplog.text and 'model' in caplog.text
    assert gen.recruiter_doubts('vacancy', Profile()) == [('вопрос', 'fact')]
    assert gen.recruiter_doubts('vacancy', Profile()) == [('вопрос', 'fact')]
    gen.recruiter_doubts('vacancy', Profile(name='different'))
    gen.recruiter_doubts('another vacancy', Profile())
    assert gen._call.call_count == 4


@pytest.mark.parametrize(('text', 'expected'), [
    ('Опыт работы?', True), ('Ёж AB', True), ('аб CD!', True),
    ('English sentence with а', False), ('abc аб', True),
    ('нет опыта в Workday и SAP SuccessFactors', True),
    ('No experience with Workday', False), ('Нет опыта в iGaming', True),
    ('Strong fit, но нет опыта', True),
    ('one two three аб', False), ('one two аб', True),
    ('123 !?', False), ('English', False), ('', False),
])
def test_is_russian(text, expected):
    assert is_russian(text, DOUBT_RUSSIAN_SHARE) is expected


def doubts_json(*items):
    return json.dumps([{'doubt': doubt, 'answer': answer} for doubt, answer in items], ensure_ascii=False)


def test_doubts_retry_russian_then_cache():
    gen = generator()
    gen._call = Mock(side_effect=[doubts_json(('Experience?', 'English answer')),
                                  doubts_json(('Есть опыт?', 'English answer'))])
    expected = [('Есть опыт?', 'English answer')]
    assert gen.recruiter_doubts('vacancy', Profile()) == expected
    assert gen.recruiter_doubts('vacancy', Profile()) == expected
    assert gen._call.call_count == 2
    first_prompt, retry_prompt = (call.args[1] for call in gen._call.call_args_list)
    assert retry_prompt.startswith(first_prompt + '\n')
    assert 'русском' in retry_prompt[len(first_prompt):]


@pytest.mark.parametrize(('retry', 'expected', 'dropped'), [
    ([('Experience?', 'fact')], [], 1),
    ([('Есть опыт?', 'fact'), ('Location?', 'answer')], [('Есть опыт?', 'fact')], 1),
])
def test_doubts_retry_filters_non_russian(retry, expected, dropped, caplog):
    gen = generator()
    gen._call = Mock(side_effect=[doubts_json(('Experience?', 'fact')), doubts_json(*retry)])
    with caplog.at_level(logging.WARNING):
        assert gen.recruiter_doubts('vacancy', Profile()) == expected
    assert f'recruiter doubts not in Russian; dropped {dropped}' in caplog.text
    assert gen._call.call_count == 2


@pytest.mark.parametrize('retry', [RuntimeError('private details'), 'invalid JSON'])
def test_doubts_retry_failure_keeps_first_russian(retry, caplog):
    gen = generator()
    first = doubts_json(('Есть опыт?', 'fact'), ('Location?', 'answer'))
    success = doubts_json(('Другой вопрос?', 'new fact'))
    gen._call = Mock(side_effect=[first, retry, first, success])
    with caplog.at_level(logging.WARNING):
        assert gen.recruiter_doubts('vacancy', Profile()) == [('Есть опыт?', 'fact')]
    assert 'recruiter doubts retry failed' in caplog.text
    assert 'private details' not in caplog.text
    assert gen.recruiter_doubts('vacancy', Profile()) == [('Другой вопрос?', 'new fact')]
    assert gen.recruiter_doubts('vacancy', Profile()) == [('Другой вопрос?', 'new fact')]
    assert gen._call.call_count == 4


def test_doubts_russian_first_answer_needs_no_retry():
    gen = generator()
    gen._call = Mock(return_value=doubts_json(('Есть опыт?', 'English answer')))
    assert gen.recruiter_doubts('vacancy', Profile()) == [('Есть опыт?', 'English answer')]
    gen._call.assert_called_once()


@pytest.mark.parametrize('has_method', [False, True])
def test_legacy_fallback_receives_cv_flag(has_method):
    gen = generator()
    gen.recruiter_doubts = Mock(return_value=[])
    gen._draft = Mock(side_effect=RuntimeError())
    gen.fallback = Mock(spec=['outreach_draft', 'outreach'] if has_method else ['outreach'])
    if has_method:
        gen.fallback.outreach_draft.return_value = 'legacy'
    gen.fallback.outreach.return_value = 'fallback draft'
    gen.outreach_draft('vacancy', Profile(), has_cv=False, cfg=Config())
    assert gen.fallback.outreach.call_args.kwargs['has_cv'] is False
