import json
import sqlite3

import pytest

from core.db import DB
from core.scoring import score_profiles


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
