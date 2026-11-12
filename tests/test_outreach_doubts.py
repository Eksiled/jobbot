import json
import logging
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from unittest.mock import MagicMock, Mock

import pytest

from core.config import Profile
from core.text_gen import TextGen


def generator():
    return TextGen('ollama', 'generation', 'relevance')


@pytest.mark.parametrize('wrapper', [lambda s: s, lambda s: '```json\n' + s + '\n```',
                                    lambda s: 'Here is the result: ' + s + ' done'])
def test_doubts_json_and_limit(wrapper):
    gen = generator()
    items = [{'doubt': str(i), 'answer': 'fact'} for i in range(4)]
    gen._call = Mock(return_value=wrapper(json.dumps(items)))
    assert gen.recruiter_doubts('vacancy', Profile()) == [(str(i), 'fact') for i in range(3)]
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
    result = gen.outreach_draft('Recruiter vacancy', Profile(), with_signature=False, has_cv=has_cv)
    prompt = gen._draft.call_args.args[0]
    assert 'five years recruiting' in prompt
    assert 'Hidden question' not in prompt
    assert 'Три коротких абзаца' in prompt
    assert instruction in prompt
    assert 'Hidden question' not in result.text
    assert result.doubts == [('Hidden question', 'five years recruiting')]
    assert isinstance(gen.outreach('Recruiter vacancy', Profile(), with_signature=False), str)


def test_empty_doubts_and_fallback_reuses_map():
    gen = generator()
    gen.recruiter_doubts = Mock(return_value=[])
    gen._draft = Mock(return_value='draft')
    assert gen.outreach_draft('vacancy', Profile(), with_signature=False).text == 'draft'
    assert '(пусто)' in gen._draft.call_args.args[0]
    gen.recruiter_doubts = Mock(return_value=[('question', 'profile fact')])
    gen._draft = Mock(side_effect=RuntimeError('unavailable'))
    gen.fallback = generator()
    gen.fallback.recruiter_doubts = Mock(side_effect=AssertionError('second call'))
    gen.fallback._draft = Mock(return_value='fallback draft')
    result = gen.outreach_draft('vacancy', Profile(), with_signature=False, has_cv=False)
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
        result = gen.outreach_draft('vacancy', Profile(), with_signature=False)
    assert 'candidate have experience' not in result.text.lower()
    assert 'Five years recruiting' in result.text
    assert 'removed from draft' in caplog.text
    assert 'candidate have experience' not in caplog.text.lower()


def test_doubt_removal_preserves_paragraphs_and_other_sentences():
    gen = generator()
    gen._outreach_with_doubts = Mock(return_value=(
        'Hello there.\n\nI have experience. Hidden question here? Another fact.\n\nCV attached.'
    ))
    result = gen.outreach_draft('vacancy', Profile(), doubts=[('hidden question here', 'fact')])
    assert result.text == 'Hello there.\n\nI have experience. Another fact.\n\nCV attached.'


def test_doubt_does_not_match_inside_longer_words():
    gen = generator()
    text = 'Our microrecruitmentexperience is relevant.\n\nCV attached.'
    gen._outreach_with_doubts = Mock(return_value=text)
    assert gen.outreach_draft('vacancy', Profile(), doubts=[('recruitmentexperience', 'fact')]).text == text


def test_empty_guard_result_regenerates_once_without_doubts(caplog):
    gen = generator()
    gen._outreach_with_doubts = Mock(side_effect=['Hidden question here?', 'Hidden question here?'])
    with caplog.at_level(logging.WARNING):
        result = gen.outreach_draft('vacancy', Profile(), doubts=[('hidden question here', 'fact')])
    assert result.text == 'Hidden question here?'
    assert gen._outreach_with_doubts.call_count == 2
    assert gen._outreach_with_doubts.call_args.args[-1] == []
    assert 'remains in regenerated draft' in caplog.text


def test_doubts_lazy_cache_without_init():
    gen = TextGen.__new__(TextGen)
    gen.relevance_model = 'relevance'
    gen._call = Mock(return_value='[{"doubt":"question", "answer":"fact"}]')
    assert gen.recruiter_doubts('vacancy', Profile()) == [('question', 'fact')]
    assert gen.recruiter_doubts('vacancy', Profile()) == [('question', 'fact')]
    assert gen._call.call_count == 1
    assert gen._doubts_cache_lock is not None


def test_doubts_cache_concurrent_evictions():
    gen = TextGen.__new__(TextGen)
    gen.relevance_model = 'relevance'
    barrier = Barrier(8)
    gen._call = Mock(return_value='[{"doubt":"question", "answer":"fact"}]')

    def access(worker):
        barrier.wait()
        return [gen.recruiter_doubts(f'vacancy {i}', Profile()) for i in range(worker, worker + 80)]

    with ThreadPoolExecutor(max_workers=8) as executor:
        results = list(executor.map(access, range(8)))
    assert all(result == [('question', 'fact')] for group in results for result in group)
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
                                  '[{"doubt":"question", "answer":"fact"}]',
                                  '[]', '[]'])
    with caplog.at_level(logging.WARNING):
        assert gen.recruiter_doubts('vacancy', Profile()) == []
    assert 'private@example.com' not in caplog.text
    assert 'RuntimeError' in caplog.text and 'model' in caplog.text
    assert gen.recruiter_doubts('vacancy', Profile()) == [('question', 'fact')]
    assert gen.recruiter_doubts('vacancy', Profile()) == [('question', 'fact')]
    gen.recruiter_doubts('vacancy', Profile(name='different'))
    gen.recruiter_doubts('another vacancy', Profile())
    assert gen._call.call_count == 4


@pytest.mark.parametrize('has_method', [False, True])
def test_legacy_fallback_receives_cv_flag(has_method):
    gen = generator()
    gen.recruiter_doubts = Mock(return_value=[])
    gen._draft = Mock(side_effect=RuntimeError())
    gen.fallback = Mock(spec=['outreach_draft', 'outreach'] if has_method else ['outreach'])
    if has_method:
        gen.fallback.outreach_draft.return_value = 'legacy'
    gen.fallback.outreach.return_value = 'fallback draft'
    gen.outreach_draft('vacancy', Profile(), has_cv=False)
    assert gen.fallback.outreach.call_args.kwargs['has_cv'] is False
