import json
import sqlite3
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from core.db import DB
from core.scoring import (
    profile_choices_for_vacancy,
    resolve_resume_ids,
    resume_binding_for_key,
    score_profiles,
)


def test_resolve_resume_ids_matches_only_unique_exact_titles():
    bindings = [SimpleNamespace(key=key, hh_title=title) for key, title in (
        ('one', ' Recruiter '), ('missing', 'Absent'), ('duplicate', 'HR'),
        ('empty', ''), ('other', 'Engineer'), ('partial', 'Recruit'),
    )]
    entries = [('Recruiter ', 'id1'), ('HR', 'id2'), (' HR ', 'id3'), ('Engineer', 'id4')]
    assert resolve_resume_ids(bindings, entries) == {'one': 'id1', 'other': 'id4'}


def test_resolve_resume_ids_deduplicates_identical_ids():
    bindings = [SimpleNamespace(key='lead', hh_title='Lead')]
    entries = [('Lead', 'idA'), ('Lead', 'idA'), ('Lead', 'idA')]
    assert resolve_resume_ids(bindings, entries) == {'lead': 'idA'}


def test_resolve_resume_ids_rejects_distinct_ids_for_same_title():
    bindings = [SimpleNamespace(key='lead', hh_title='Lead')]
    assert resolve_resume_ids(bindings, [('Lead', 'idA'), ('Lead', 'idB')]) == {}


def test_resume_binding_prefers_resolved_id_and_falls_back():
    binding = SimpleNamespace(key='hr', hh_id='configured', hh_title='Recruiter')
    ctx = SimpleNamespace(app=SimpleNamespace(cfg=SimpleNamespace(resumes=[binding])),
                          log=Mock(), resume_ids={'hr': 'resolved'})
    assert resume_binding_for_key(ctx, 'hr') == ('resolved', 'Recruiter')
    ctx.resume_ids.clear()
    assert resume_binding_for_key(ctx, 'hr') == ('configured', 'Recruiter')


def test_best_profile_and_tie_order():
    profiles = {"first": (45, "первый"), "second": (90, "второй")}
    result = score_profiles(lambda text, profile: profile, "vacancy", profiles)
    assert result.scores == {"first": {"score": 45, "reason": "первый"},
                             "second": {"score": 90, "reason": "второй"}}
    assert (result.best_key, result.best_score, result.best_reason) == ("second", 90, "второй")
    tied = score_profiles(lambda text, profile: (50, profile), "", {"a": "A", "b": "B"})
    assert (tied.best_key, tied.best_reason) == ("a", "A")


def test_default_and_empty_profiles():
    result = score_profiles(lambda text, profile: (70, text), "описание", {"default": object()})
    assert (result.best_key, result.best_score, result.best_reason) == ("default", 70, "описание")
    with pytest.raises(ValueError):
        score_profiles(lambda text, profile: (0, ""), "", {})


def test_profile_choices_ranking_fallback_and_bindings():
    bindings = [SimpleNamespace(key=k, title=k.upper(), hh_id=k + '-id', hh_title=k + '-hh')
                for k in ('a', 'b', 'c', 'd')]
    ctx = SimpleNamespace(app=SimpleNamespace(cfg=SimpleNamespace(resumes=bindings),
                                             profiles={b.key: object() for b in bindings}), log=Mock())
    scores = {'a': {'score': 50}, 'b': {'score': 90}, 'c': {'score': 50}, 'd': {'score': True}}
    options, default = profile_choices_for_vacancy(ctx, {'match_scores': json.dumps(scores)})
    assert options == [('b', '90% · B'), ('a', '50% · A'), ('c', '50% · C'), ('d', '— · D')]
    assert default == 'b'
    assert resume_binding_for_key(ctx, 'b') == ('b-id', 'b-hh')
    assert resume_binding_for_key(ctx, None) == ('', '')
    ctx.log.warning.assert_not_called()
    options, default = profile_choices_for_vacancy(ctx, {'match_scores': '{bad'})
    assert default == 'a' and all(label.startswith('— · ') for _, label in options)
    assert profile_choices_for_vacancy(ctx, {'match_scores': '{"unknown":{"score":99}}'})[1] == 'a'
    ctx.app.profiles = {'a': object(), 'c': object()}
    options, default = profile_choices_for_vacancy(ctx, {'match_scores': json.dumps(scores)})
    assert options == [('a', '50% · A'), ('c', '50% · C')]
    assert default == 'a'
    ctx.app.profiles = {}
    assert profile_choices_for_vacancy(ctx, {'match_scores': json.dumps(scores)}) == ([], None)
    ctx.app.profiles = {'a': object()}
    ctx.app.cfg.resumes = []
    assert profile_choices_for_vacancy(ctx, {}) == ([], None)
    assert resume_binding_for_key(ctx, None) == ('', '')


def test_scores_persist_and_legacy_migration_is_idempotent(tmp_path):
    path = tmp_path / "legacy.sqlite"
    db = DB(path)
    tg_id = db.add_tg_vacancy("@source", 1, "vacancy")
    db.add_hh("123")
    db.close()
    # Эмулируем старую БД, сохранив существующие данные.
    with sqlite3.connect(path) as conn:
        conn.execute("ALTER TABLE tg_vacancies DROP COLUMN match_scores")
        for column in ("match_scores", "match_score", "match_reason"):
            conn.execute(f"ALTER TABLE hh_applications DROP COLUMN {column}")
    db = DB(path)
    scores = {"hr": {"score": 80, "reason": "подходит"}}
    encoded = json.dumps(scores, ensure_ascii=False)
    db.update_tg_vacancy(tg_id, match_scores=encoded, match_score=80, match_reason="подходит")
    db.update_hh("123", match_scores=encoded, match_score=80, match_reason="подходит")
    tg = db.conn.execute("SELECT * FROM tg_vacancies WHERE id=?", (tg_id,)).fetchone()
    assert json.loads(tg["match_scores"]) == scores
    assert json.loads(db.hh_get("123")["match_scores"]) == scores
    db.init()
    assert db.hh_get("123")["match_score"] == 80
    db.close()
