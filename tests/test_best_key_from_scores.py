import sqlite3
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from core.config import ResumeBinding
from core.scoring import best_key_from_scores, resume_target_for_vacancy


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


def test_resume_target_for_vacancy():
    bindings = [
        ResumeBinding(key='lead', title='L', profile='profile.yaml', hh_title='Lead', hh_id='h1'),
        ResumeBinding(key='project', title='P', profile='profile.project.yaml', hh_title='Proj', hh_id='h2'),
    ]
    ctx = SimpleNamespace(app=SimpleNamespace(cfg=SimpleNamespace(resumes=bindings)), log=MagicMock())
    scores = '{"lead":{"score":40},"project":{"score":72}}'
    assert resume_target_for_vacancy(ctx, {'match_scores': scores}) == ('h2', 'Proj')
    with sqlite3.connect(':memory:') as db:
        db.row_factory = sqlite3.Row
        row = db.execute('SELECT ? AS match_scores', (scores,)).fetchone()
        assert resume_target_for_vacancy(ctx, row) == ('h2', 'Proj')
        missing = db.execute('SELECT 1 AS id').fetchone()
        assert resume_target_for_vacancy(ctx, missing) == ('', '')
    for vacancy in ({}, {'match_scores': '{}'}, {'match_scores': '{'},
                    {'match_scores': '{"other":{"score":99}}'}):
        assert resume_target_for_vacancy(ctx, vacancy) == ('', '')
    ctx.app.cfg.resumes = []
    assert resume_target_for_vacancy(ctx, {'match_scores': scores}) == ('', '')


@pytest.mark.parametrize('scores', ['{}', '{"other":{"score":99}}'])
def test_resume_target_warns_only_when_bindings_exist(scores):
    binding = ResumeBinding(key='lead', title='L', profile='profile.yaml', hh_title='Lead', hh_id='h1')
    ctx = SimpleNamespace(app=SimpleNamespace(cfg=SimpleNamespace(resumes=[binding])), log=MagicMock())
    assert resume_target_for_vacancy(ctx, {'match_scores': scores}, '[test]') == ('', '')
    ctx.log.warning.assert_called_once_with('%s не удалось определить целевое резюме по оценкам', '[test]')
    ctx.log.warning.reset_mock()
    ctx.app.cfg.resumes = []
    assert resume_target_for_vacancy(ctx, {'match_scores': scores}, '[test]') == ('', '')
    ctx.log.warning.assert_not_called()
