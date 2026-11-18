import json
import logging
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from unittest.mock import MagicMock, Mock

import pytest

from core.config import Profile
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


