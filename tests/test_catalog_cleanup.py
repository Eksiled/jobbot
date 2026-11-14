import logging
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
    ({"posts_seen": 4, "spam_share": 0.5}, []),
    ({"posts_seen": 5, "spam_share": 0.5}, ["spam"]),
    ({"posts_seen": None, "spam_share": 0.5}, []),
    ({"posts_seen": True, "spam_share": 0.5}, []),
    ({"posts_seen": 5, "spam_share": 0.49}, []),
    ({"posts_seen": 5, "spam_share": None}, []),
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


def test_summary_respects_custom_spam_sample_minimum():
    rows = [row(posts_seen=4, spam_share=0.8)]
    assert summarize(rows, now=NOW)["counts"]["spam"] == 0
    assert summarize(rows, now=NOW, spam_min_posts=4)["counts"]["spam"] == 1


def test_default_and_explicit_reasons_and_spam_threshold(tmp_path, capsys):
    path = tmp_path / "catalog.sqlite"
    db = DB(path)
    db.upsert_catalog_channel("no_data", posts_seen=0)
    db.upsert_catalog_channel("small_sample", posts_seen=4, job_posts=1, spam_share=0.8)
    db.close()

    assert main(["--db", str(path)]) == 0
    output = capsys.readouterr().out
    assert "Selected reasons: dead, spam, no_jobs, network" in output
    assert "dead_nodata: 1 (not selected)" in output
    assert "no_data" in output
    assert "spam: 0 (selected)" in output
    assert "would mark: 0" in output

    assert main(["--db", str(path), "--spam-min-posts", "4", "--apply"]) == 0
    output = capsys.readouterr().out
    assert "spam: 1 (selected)" in output and "Updated: 1" in output
    with sqlite3.connect(path) as conn:
        rows = dict((name, (status, reason)) for name, status, reason in conn.execute(
            "SELECT username, status, reject_reason FROM channel_catalog"))
    assert rows == {"no_data": ("candidate", None), "small_sample": ("rejected", "spam")}

    assert main(["--db", str(path), "--reasons", "dead_nodata", "--apply"]) == 0
    output = capsys.readouterr().out
    assert "Selected reasons: dead_nodata" in output
    assert "dead_nodata: 1 (selected)" in output and "Updated: 1" in output
    with sqlite3.connect(path) as conn:
        assert conn.execute("SELECT status, reject_reason FROM channel_catalog "
                            "WHERE username='no_data'").fetchone() == ("rejected", "dead_nodata")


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
        marks, count, before_result = db.reject_catalog_channels(
            lambda rows: {item["username"]: "spam" for item in rows})
        assert before_result is None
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


def test_rejected_excluded_from_onboarding_and_optional_listing(tmp_path):
    db = DB(tmp_path / "catalog.sqlite")
    try:
        db.upsert_catalog_channel("rejected", tier="shortlist", status="rejected")
        db.upsert_catalog_channel("candidate", tier="drop")
        db.upsert_catalog_channel("unlabeled", tier="shortlist")
        db.conn.execute("UPDATE channel_catalog SET kind='channel', purpose='vacancies', "
                        "purpose_direction='hr', liveness='active_30d' "
                        "WHERE username IN ('rejected', 'candidate')")
        db.conn.commit()
        assert {r["username"] for r in db.onboard_catalog_candidates(0.5)} == {"candidate"}
        assert {r["username"] for r in db.get_catalog()} == {"candidate", "rejected", "unlabeled"}
        assert {r["username"] for r in db.get_catalog(exclude_rejected=True)} == {
            "candidate", "unlabeled"}
    finally:
        db.close()


def test_unparsed_timestamps_are_counted_and_logged(caplog):
    rows = [row(username="bad", posts_seen=0, last_post_ts="not-a-date"),
            row(username="also_bad", last_post_ts="invalid"),
            row(username="empty", last_post_ts=""),
            row(username="skipped", status="rejected", last_post_ts="invalid")]
    with caplog.at_level(logging.WARNING, logger="core.catalog_cleanup"):
        summary = summarize(rows, now=NOW)
    assert summary["unparsed_ts"] == 3
    assert summary["counts"]["dead"] == 0
    assert "bad" in caplog.text and "not-a-date" in caplog.text
    assert "also_bad" in caplog.text and "invalid" in caplog.text
    assert "skipped" in caplog.text


def test_before_runs_in_transaction_and_failure_rolls_back(tmp_path):
    db = DB(tmp_path / "catalog.sqlite")
    try:
        db.upsert_catalog_channel("candidate")

        def before():
            assert db.conn.in_transaction
            return "snapshot"

        marks, count, result = db.reject_catalog_channels(lambda rows: {}, before=before)
        assert (marks, count, result) == ({}, 0, "snapshot")

        def fail():
            assert db.conn.in_transaction
            db.conn.execute("UPDATE channel_catalog SET status='rejected'")
            raise RuntimeError("backup failed")

        with pytest.raises(RuntimeError, match="backup failed"):
            db.reject_catalog_channels(lambda rows: {"candidate": "spam"}, before=fail)
        assert db.conn.execute("SELECT status FROM channel_catalog").fetchone()[0] == "candidate"
        assert not db.conn.in_transaction
    finally:
        db.close()


def test_apply_backup_matches_preupdate_and_reports_after_commit(tmp_path, monkeypatch, capsys):
    import scripts.catalog_cleanup as cleanup

    path = tmp_path / "catalog.sqlite"
    db = DB(path)
    db.upsert_catalog_channel("bad", posts_seen=5, last_post_ts="invalid", spam_share=0.8)
    db.upsert_catalog_channel("other", posts_seen=1)
    expected = [tuple(r) for r in db.conn.execute("SELECT * FROM channel_catalog ORDER BY username")]
    db.close()
    original_reject = DB.reject_catalog_channels
    original_report = cleanup._report

    def reject(self, select, *, before, set_kind=None):
        def checked_select(rows):
            marks = select(rows)
            assert capsys.readouterr().out == ""
            return marks
        return original_reject(self, checked_select, before=before, set_kind=set_kind)

    def report(summary, selected, streaks):
        with sqlite3.connect(path) as conn:
            assert conn.execute("SELECT status FROM channel_catalog WHERE username='bad'").fetchone()[0] == "rejected"
        return original_report(summary, selected, streaks)

    monkeypatch.setattr(DB, "reject_catalog_channels", reject)
    monkeypatch.setattr(cleanup, "_report", report)
    assert main(["--db", str(path), "--apply"]) == 0
    output = capsys.readouterr().out
    assert "Unparsed timestamps: 1" in output and "Updated: 1" in output
    backup, = (tmp_path / "backups").glob("*.pre_catalog_cleanup")
    with sqlite3.connect(backup) as conn:
        assert conn.execute("SELECT * FROM channel_catalog ORDER BY username").fetchall() == expected


def test_apply_backup_failure_returns_error_without_updates(tmp_path, monkeypatch, capsys):
    path = tmp_path / "catalog.sqlite"
    db = DB(path)
    db.upsert_catalog_channel("candidate", spam_share=0.8)
    db.close()

    def fail(_path):
        raise sqlite3.OperationalError("backup failed")

    monkeypatch.setattr("scripts.catalog_cleanup._backup", fail)
    assert main(["--db", str(path), "--apply"]) == 2
    captured = capsys.readouterr()
    assert captured.out == "" and "backup failed" in captured.err
    with sqlite3.connect(path) as conn:
        assert conn.execute("SELECT status, reject_reason FROM channel_catalog").fetchone() == (
            "candidate", None)


def test_dry_run_propagates_unexpected_exception(tmp_path, monkeypatch):
    path = tmp_path / "catalog.sqlite"
    db = DB(path)
    db.close()

    def fail(*args, **kwargs):
        raise RuntimeError("unexpected failure")

    monkeypatch.setattr("scripts.catalog_cleanup.summarize", fail)
    with pytest.raises(RuntimeError, match="unexpected failure"):
        main(["--db", str(path)])


@pytest.mark.parametrize(("labels", "reason"), [
    ({"kind": None}, "unavailable"),
    ({"kind": "channel", "purpose": "ads_spam"}, "ads_spam"),
    ({"kind": "channel", "purpose": "news_content"}, "news_content"),
    ({"kind": "channel", "purpose": "other"}, "other"),
    ({"kind": "personal"}, "personal"),
    ({"kind": "bot"}, "bot"),
    ({"kind": "channel", "purpose": "aggregator"}, "aggregator_label"),
])
def test_label_reasons(labels, reason):
    assert reason in classify_junk(row(labeled_at="2026-11-13", **labels), now=NOW,
                                   with_posts=frozenset())


def test_unavailable_requires_known_missing_posts():
    item = row(username="@Readable", kind=None, labeled_at="2026-11-13")
    assert "unavailable" not in classify_junk(item, now=NOW, with_posts=frozenset({"readable"}))
    assert "unavailable" not in classify_junk(item, now=NOW)
    assert "unavailable" not in classify_junk(item, now=NOW, with_posts=None)
    assert "unavailable" in classify_junk(item, now=NOW, with_posts=frozenset({"other"}))
    assert summarize([item], now=NOW)["counts"]["unavailable"] == 0
    assert summarize([item], now=NOW, with_posts=frozenset())["counts"]["unavailable"] == 1


def test_default_reasons_exclude_label_reasons():
    from core.catalog_cleanup import DEFAULT_REASONS, LABEL_REASONS
    assert DEFAULT_REASONS == ("dead", "spam", "no_jobs", "network", "aggregator")
    assert not set(DEFAULT_REASONS) & set(LABEL_REASONS)


def test_label_protection_and_dead():
    assert classify_junk(row(kind=None, labeled_at=None), now=NOW) == []
    protected = row(kind="channel", purpose="vacancies", liveness="active_30d",
                    labeled_at="2026-11-13", posts_seen=30, job_posts=0, spam_share=0.9)
    assert classify_junk(protected, now=NOW) == ["spam", "no_jobs"]
    assert classify_junk(row(kind="chat", purpose="vacancies", liveness="dead",
                             labeled_at="2026-11-13"), now=NOW) == ["dead"]
    assert classify_junk(row(kind="personal", purpose="vacancies", liveness="active_90d",
                             labeled_at="2026-11-13"), now=NOW) == []
    assert classify_junk(row(kind="channel", liveness="dead", labeled_at="2026-11-13",
                             posts_seen=0, last_post_ts="2026-01-01"), now=NOW) == ["dead"]


def test_label_aggregator_allowlist_passes_through_summary():
    item = row(username="  @Example  ", kind="channel", purpose="aggregator",
               labeled_at="2026-11-13")
    assert classify_junk(item, now=NOW) == ["aggregator_label"]
    result = summarize([item], now=NOW, aggregator_allow=frozenset({"example"}))
    assert result["counts"]["aggregator_label"] == 0


def _pool(tmp_path, *names):
    import json
    pool = tmp_path / "pool.jsonl"
    pool.write_text("".join(json.dumps({"id": f"{name}-1", "link": f"t.me/{name}/1",
                                        "text": "Hiring recruiter", "date": 1, "links": []}) + "\n"
                            for name in names), encoding="utf-8")
    return pool


LABEL_SELECTED = "unavailable,ads_spam,news_content,other,personal,bot,aggregator_label"


def test_label_cleanup_apply_dry_run_and_shortlist(tmp_path, capsys):
    path = tmp_path / "catalog.sqlite"
    db = DB(path)
    for name in ("unreadable", "readable", "spam", "kept", "unlabeled"):
        db.upsert_catalog_channel(name, tier="shortlist" if name == "unreadable" else "keep",
                                  posts_seen=10, job_posts=2, title=name)
    db.conn.execute("UPDATE channel_catalog SET labeled_at='2026-11-13' "
                    "WHERE username IN ('unreadable', 'readable')")
    db.conn.execute("UPDATE channel_catalog SET kind='channel', purpose='ads_spam', "
                    "labeled_at='2026-11-13' WHERE username='spam'")
    db.conn.execute("UPDATE channel_catalog SET status='shortlisted', labeled_at='2026-11-13' "
                    "WHERE username='kept'")
    db.conn.commit()
    db.close()
    pool = _pool(tmp_path, "readable")
    before = path.read_bytes()
    args = ["--db", str(path), "--pools", str(pool)]
    assert main([*args, "--reasons", LABEL_SELECTED, "--shortlist-report", "--examples", "0"]) == 0
    output = capsys.readouterr().out
    assert "Shortlist matches:" in output and "unreadable | unreadable | unavailable" in output
    assert "2/10" in output and "unavailable: 1 (selected)" in output
    assert path.read_bytes() == before
    assert main([*args, "--apply"]) == 0
    assert "would mark: 0" in capsys.readouterr().out
    assert main([*args, "--reasons", LABEL_SELECTED, "--apply"]) == 0
    with sqlite3.connect(path) as conn:
        rows = {name: (status, reason, kind) for name, status, reason, kind in conn.execute(
            "SELECT username, status, reject_reason, kind FROM channel_catalog")}
    assert rows == {"unreadable": ("rejected", "unavailable", "unavailable"),
                    "readable": ("candidate", None, None),
                    "spam": ("rejected", "ads_spam", "channel"),
                    "kept": ("shortlisted", None, None),
                    "unlabeled": ("candidate", None, None)}


def test_unavailable_never_fires_without_pool_files(tmp_path, capsys):
    path = tmp_path / "catalog.sqlite"
    db = DB(path)
    db.upsert_catalog_channel("unreadable", posts_seen=10, job_posts=2)
    db.conn.execute("UPDATE channel_catalog SET labeled_at='2026-11-13'")
    db.conn.commit()
    db.close()
    assert main(["--db", str(path), "--pools", str(tmp_path / "missing" / "*.jsonl"),
                 "--reasons", "unavailable"]) == 0
    assert "unavailable: 0 (selected)" in capsys.readouterr().out


def test_shortlist_report_shows_only_selected_reasons(tmp_path, capsys):
    path = tmp_path / "catalog.sqlite"
    db = DB(path)
    db.upsert_catalog_channel("adsonly", tier="shortlist", posts_seen=10, job_posts=2, title="a")
    db.upsert_catalog_channel("both", tier="shortlist", posts_seen=10, job_posts=2, title="b")
    db.conn.execute("UPDATE channel_catalog SET kind='channel', purpose='ads_spam', "
                    "labeled_at='2026-11-13' WHERE username='adsonly'")
    db.conn.execute("UPDATE channel_catalog SET kind='bot', purpose='ads_spam', "
                    "labeled_at='2026-11-13' WHERE username='both'")
    db.conn.commit()
    db.close()
    assert main(["--db", str(path), "--pools", str(_pool(tmp_path)), "--reasons", "bot",
                 "--shortlist-report", "--examples", "0"]) == 0
    report = capsys.readouterr().out.split("Shortlist matches:")[1]
    assert "adsonly" not in report
    assert "both | b | bot | kind=bot" in report and "bot,ads_spam" not in report


def test_personal_vacancies_protection():
    assert classify_junk(row(kind="personal", purpose="vacancies", liveness="active_30d",
                             labeled_at="2026-11-13"), now=NOW) == []
    assert classify_junk(row(kind="personal", purpose="vacancies", liveness="dead",
                             labeled_at="2026-11-13"), now=NOW) == ["dead", "personal"]


@pytest.mark.parametrize("labels", [
    {"kind": "channel", "purpose": "news_content"},
    {"kind": "channel", "purpose": "ads_spam"},
    {"kind": "channel", "purpose": "other"},
    {"kind": "personal", "purpose": "news_content"},
])
def test_job_share_guard_suppresses_content_labels(labels):
    guarded = row(labeled_at="2026-11-13", posts_seen=10, job_posts=3, **labels)
    assert classify_junk(guarded, now=NOW) == []
    low_share = row(labeled_at="2026-11-13", posts_seen=100, job_posts=29, **labels)
    assert classify_junk(low_share, now=NOW) != []
    few_posts = row(labeled_at="2026-11-13", posts_seen=4, job_posts=4, **labels)
    assert classify_junk(few_posts, now=NOW) != []
    at_min = row(labeled_at="2026-11-13", posts_seen=5, job_posts=5, **labels)
    assert classify_junk(at_min, now=NOW) == []


def test_job_share_guard_keeps_other_reasons():
    labeled = {"labeled_at": "2026-11-13", "posts_seen": 10, "job_posts": 5}
    assert classify_junk(row(kind="channel", purpose="news_content", liveness="dead",
                             **labeled), now=NOW) == ["dead"]
    assert classify_junk(row(kind=None, **labeled), now=NOW,
                         with_posts=frozenset()) == ["unavailable"]
    assert classify_junk(row(kind="channel", purpose="aggregator", **labeled),
                         now=NOW) == ["aggregator_label"]
    assert classify_junk(row(kind="bot", purpose="ads_spam", **labeled), now=NOW) == ["bot"]


@pytest.mark.parametrize(("posts", "jobs"), [
    (None, None), (10, None), (None, 5), (10, "5"), (10.0, 5.0), (True, True), (0, 0)])
def test_job_share_guard_ignores_unusable_counts(posts, jobs):
    item = row(kind="channel", purpose="news_content", labeled_at="2026-11-13",
               posts_seen=posts, job_posts=jobs)
    assert "news_content" in classify_junk(item, now=NOW)


def test_job_share_guard_keyword_args_and_summary():
    item = row(kind="channel", purpose="ads_spam", labeled_at="2026-11-13",
               posts_seen=10, job_posts=3)
    assert classify_junk(item, now=NOW, job_share_guard=0.31) == ["ads_spam"]
    assert classify_junk(item, now=NOW, job_share_min_posts=11) == ["ads_spam"]
    assert summarize([item], now=NOW)["counts"]["ads_spam"] == 0
    assert summarize([item], now=NOW, job_share_guard=0.5)["counts"]["ads_spam"] == 1


def test_job_share_guard_cli_options(tmp_path, capsys):
    path = tmp_path / "catalog.sqlite"
    db = DB(path)
    db.upsert_catalog_channel("newsy", posts_seen=10, job_posts=3, title="n")
    db.conn.execute("UPDATE channel_catalog SET kind='channel', purpose='news_content', "
                    "labeled_at='2026-11-13'")
    db.conn.commit()
    db.close()
    args = ["--db", str(path), "--pools", str(_pool(tmp_path)), "--reasons", "news_content"]
    assert main(args) == 0
    assert "news_content: 0 (selected)" in capsys.readouterr().out
    assert main([*args, "--job-share-guard", "0.5"]) == 0
    assert "news_content: 1 (selected)" in capsys.readouterr().out
    assert main([*args, "--job-share-min-posts", "11"]) == 0
    assert "news_content: 1 (selected)" in capsys.readouterr().out
    assert main([*args, "--apply"]) == 0
    with sqlite3.connect(path) as conn:
        assert conn.execute("SELECT status FROM channel_catalog").fetchone() == ("candidate",)
    assert main([*args, "--job-share-guard", "0.5", "--apply"]) == 0
    with sqlite3.connect(path) as conn:
        assert conn.execute("SELECT status, reject_reason FROM channel_catalog").fetchone() == (
            "rejected", "news_content")
