import pytest

from core.scoring import best_key_from_scores


@pytest.mark.parametrize('scores,expected', [
    ({'lead': {'score': 40, 'reason': 'a'}, 'project': {'score': 72, 'reason': 'b'}}, 'project'),
    (None, None),
    ({}, None),
    ({'x': {'reason': 'no score'}}, None),
    ({'x': 'notadict'}, None),
    ({'a': {'score': 5}, 'b': {'score': 5}}, 'a'),
    ({'x': {'score': '72'}, 'y': {'score': 2}}, 'y'),
    ({'a': {'score': True}, 'b': {'score': 2}}, 'b'),
    ({'a': {'score': True}}, None),
    ({'a': {'score': 2.5}, 'b': {'score': 2}}, 'b'),
    ({'a': {'score': 5.0}}, None),
])
def test_best_key_from_scores(scores, expected):
    assert best_key_from_scores(scores) == expected
