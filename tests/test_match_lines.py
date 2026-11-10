from types import SimpleNamespace

import pytest

from core.scoring import ctx_profiles, match_lines


def test_ctx_profiles_without_app_falls_back_to_key():
    profiles = ctx_profiles(SimpleNamespace())
    assert profiles is None
    assert match_lines({'cv': {'score': 80}}, profiles) == ['🎯 Мэтч: 80% · cv']


def test_winner_headline_and_reason():
    scores = {'other': {'score': 60}, 'senior_ta': {'score': 72, 'reason': 'Good fit'}}
    profiles = {'senior_ta': SimpleNamespace(headline='Senior IT Recruiter / Talent Acquisition')}
    assert match_lines(scores, profiles) == [
        '🎯 Мэтч: 72% · senior_ta (Senior IT Recruiter / Talent Acquisition)',
        '💬 Good fit',
    ]


def test_key_only_and_reason_truncated_to_one_line():
    lines = match_lines({'cv': {'score': 80, 'reason': 'first\n  ' + 'x' * 170}})
    assert lines[0] == '🎯 Мэтч: 80% · cv'
    assert lines[1].startswith('💬 first x')
    assert lines[1].endswith('…') and len(lines[1][2:]) <= 160
    assert '\n' not in lines[1]


def test_long_key_and_headline_are_collapsed_and_bounded():
    key = '  ' + 'k' * 45 + '\n  ' + 'z' * 100
    headline = '  ' + 'h' * 65 + '\n  ' + 'y' * 100
    lines = match_lines(
        {key: {'score': 80}}, {key: SimpleNamespace(headline=headline)}
    )
    assert lines == [f"🎯 Мэтч: 80% · {'k' * 39}… ({'h' * 59}…)"]
    assert len(lines[0]) <= 120


def test_key_and_headline_whitespace_is_collapsed_without_truncation():
    key = '  senior\n  ta  '
    lines = match_lines(
        {key: {'score': 80}}, {key: SimpleNamespace(headline=' Senior\n  Recruiter ')}
    )
    assert lines == ['🎯 Мэтч: 80% · senior ta (Senior Recruiter)']


@pytest.mark.parametrize('scores', [None, [], 'broken', {'x': None}, {'x': {'score': True}}])
def test_invalid_scores_fall_back(scores):
    assert match_lines(scores, score=42) == ['🎯 Мэтч: 42%']
    assert match_lines(scores) == []


def test_plain_score_only_accepts_int():
    assert match_lines(None, score=0) == ['🎯 Мэтч: 0%']
    assert match_lines(None, score=True) == []
