import sqlite3
from datetime import UTC, datetime, timedelta

import pytest

from core.catalog_cleanup import classify_junk, parse_network_list, summarize
from core.db import DB
from scripts.catalog_cleanup import _backup, main

NOW = datetime(2026, 11, 13, tzinfo=UTC)


def row(**values):
    return {"username": "channel", "status": "candidate", "posts_seen": 1,
            "job_posts": 1, "spam_share": None, **values}


@pytest.mark.parametrize(("values", "expected"), [
    ({"posts_seen": 0, "last_post_ts": "2026-08-14 00:00:00"}, ["dead"]),
    ({"posts_seen": 0, "last_post_ts": "2026-08-16T00:00:00+00:00"}, []),
    ({"posts_seen": 0, "last_post_ts": "bad"}, []),
    ({"posts_seen": 0, "last_post_ts": None}, ["dead_nodata"]),
    ({"posts_seen": 0, "last_post_ts": ""}, ["dead_nodata"]),
    ({"posts_seen": None, "last_post_ts": None}, []),
    ({"spam_share": 0.5}, ["spam"]),
    ({"spam_share": 0.49}, []),
    ({"spam_share": None}, []),
    ({"posts_seen": 30, "job_posts": 0}, ["no_jobs"]),
    ({"posts_seen": 29, "job_posts": 0}, []),
    ({"posts_seen": 30, "job_posts": None}, []),
])
def test_classification(values, expected):
    assert classify_junk(row(**values), now=NOW) == expected


@pytest.mark.parametrize(("values", "expected"), [
    ({"job_posts": 0}, ["network"]),
    ({"job_posts": None}, []),
    ({"job_posts": 1}, []),
    ({"posts_seen": 0, "job_posts": 0}, ["dead_nodata"]),
    ({"posts_seen": None, "job_posts": 0}, []),
])
def test_network_classification(values, expected):
    values["username"] = "@ChAnNeL"
    assert classify_junk(row(**values), now=NOW, network=frozenset({"channel"})) == expected


def test_dead_cutoff_and_timezone():
    cutoff = NOW - timedelta(days=90)
    assert classify_junk(row(posts_seen=0, last_post_ts=cutoff.isoformat()), now=NOW) == []
    assert classify_junk(row(posts_seen=0, last_post_ts=(cutoff - timedelta(seconds=1)).isoformat()),
                         now=NOW) == ["dead"]


def test_parse_network_list():
    assert parse_network_list(" # comment\n @Foo \nt.me/BAR\nhttps://t.me/Baz\n\n") == (
        frozenset({"foo", "bar", "baz"}))


def test_summary_overlap_and_skip():
    rows = [row(username="z", posts_seen=30, job_posts=0, spam_share=0.5),
            row(username="a", posts_seen=30, job_posts=0, spam_share=0.5),
            row(username="skip", status="shortlisted", spam_share=1)]
    result = summarize(rows, now=NOW, examples=1)
    assert result["total"] == 3
    assert result["skipped_non_candidate"] == 1
    assert result["union"] == 2
    assert result["counts"]["spam"] == 2
    assert result["overlaps"] == {("no_jobs", "spam"): 2}
    assert result["examples"]["spam"][0]["username"] == "a"
    assert result["matches"]["a"] == ["spam", "no_jobs"]


def test_dry_run_old_schema_is_unchanged(tmp_path):
    path = tmp_path / "old.sqlite"
    with sqlite3.connect(path) as conn:
        conn.execute("CREATE TABLE channel_catalog (username TEXT, status TEXT, posts_seen INTEGER, "
                     "job_posts INTEGER, spam_share REAL, last_post_ts TEXT)")
        conn.execute("INSERT INTO channel_catalog VALUES ('one', 'candidate', 1, 0, 0.7, NULL)")
    before = path.read_bytes()
    assert main(["--db", str(path)]) == 0
    assert path.read_bytes() == before
    with sqlite3.connect(path) as conn:
        assert "reject_reason" not in {r[1] for r in conn.execute(
            "PRAGMA table_info(channel_catalog)")}


def test_apply_backup_subset_and_idempotence(tmp_path, capsys):
    path = tmp_path / "catalog.sqlite"
    db = DB(path)
    db.upsert_catalog_channel("both", posts_seen=30, job_posts=0, spam_share=0.7)
    db.upsert_catalog_channel("jobs", posts_seen=30, job_posts=0, spam_share=0.1)
    db.upsert_catalog_channel("kept", posts_seen=30, job_posts=0, spam_share=0.7,
                              status="shortlisted")
    db.close()
    args = ["--db", str(path), "--reasons", "spam", "--apply"]
    assert main(args) == 0
    assert "Updated: 1" in capsys.readouterr().out
    backups = list((tmp_path / "backups").glob("*.pre_catalog_cleanup"))
    assert len(backups) == 1
    with sqlite3.connect(backups[0]) as conn:
        assert conn.execute("SELECT status FROM channel_catalog WHERE username='both'").fetchone()[0] == (
            "candidate")
    with sqlite3.connect(path) as conn:
        rows = dict((name, (status, reason)) for name, status, reason in conn.execute(
            "SELECT username, status, reject_reason FROM channel_catalog"))
    assert rows == {"both": ("rejected", "spam"), "jobs": ("candidate", None),
                    "kept": ("shortlisted", None)}
    assert main(args) == 0
    assert "Updated: 0" in capsys.readouterr().out


def test_backup_removes_partial_file_on_failure(tmp_path, monkeypatch):
    class FailingSource:
        def backup(self, dest):
            dest.execute("CREATE TABLE partial (value TEXT)")
            raise sqlite3.OperationalError("backup failed")

        def close(self):
            pass

    monkeypatch.setattr("scripts.catalog_cleanup.connect_readonly", lambda _path: FailingSource())
    with pytest.raises(sqlite3.OperationalError, match="backup failed"):
        _backup(tmp_path / "catalog.sqlite")
    assert list((tmp_path / "backups").iterdir()) == []


def test_rejected_state_survives_catalog_refresh_and_import(tmp_path):
    db = DB(tmp_path / "catalog.sqlite")
    try:
        db.upsert_catalog_channel("channel", status="rejected", reject_reason="spam")
        db.upsert_catalog_channel("channel", posts_seen=40, job_posts=1, tier="keep",
                                  spam_share=0.1, quality_score=80)
        current = db.conn.execute(
            "SELECT status, reject_reason FROM channel_catalog WHERE username='channel'"
        ).fetchone()
        assert tuple(current) == ("rejected", "spam")
        db.import_catalog_rows([{"username": "channel", "posts_seen": 50, "job_posts": 2,
                                 "tier": "keep", "spam_share": 0.2, "quality_score": 90}])
        current = db.conn.execute(
            "SELECT status, reject_reason FROM channel_catalog WHERE username='channel'"
        ).fetchone()
        assert tuple(current) == ("rejected", "spam")
    finally:
        db.close()


def test_reject_catalog_selector_and_rollback(tmp_path):
    db = DB(tmp_path / "catalog.sqlite")
    try:
        db.upsert_catalog_channel("candidate")
        db.upsert_catalog_channel("kept", status="shortlisted")
        marks, count = db.reject_catalog_channels(
            lambda rows: {item["username"]: "spam" for item in rows})
        assert marks == {"candidate": "spam", "kept": "spam"}
        assert count == 1
        db.upsert_catalog_channel("another")

        def fail(rows):
            assert {item["username"] for item in rows} == {"candidate", "kept", "another"}
            db.conn.execute("UPDATE channel_catalog SET status='rejected'")
            raise ValueError("selector failed")

        with pytest.raises(ValueError, match="selector failed"):
            db.reject_catalog_channels(fail)
        rows = {r["username"]: (r["status"], r["reject_reason"]) for r in
                db.conn.execute("SELECT username, status, reject_reason FROM channel_catalog")}
        assert rows == {"candidate": ("rejected", "spam"), "kept": ("shortlisted", None),
                        "another": ("candidate", None)}
        assert not db.conn.in_transaction
    finally:
        db.close()
