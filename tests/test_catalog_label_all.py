import logging
import sqlite3
import sys
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from scripts import catalog_label_directions as label
from scripts import fetch_channel_preview as preview


def row(name, tier="keep", seen=5, spam=0):
    return {"username": name, "tier": tier, "posts_seen": seen,
            "spam_share": spam, "category": None}


def test_selection_all_tiers_and_pool_counts():
    rows = [row("drop", "drop", 0, 0.9), row("none", None, 0),
            row("keep", seen=100), row("empty"), row("spam", spam=0.9)]
    pools = {name: {"texts": posts} for name, posts in {
        "drop": ["a", "b"], "none": ["a", "b"], "keep": ["a", " A "],
        "spam": ["a", "b"]}.items()}
    selected, skipped = label.select_rows(rows, pools, all_tiers=True, min_posts=2)
    assert [r["username"] for r, _ in selected] == ["drop", "none", "spam"]
    assert skipped["few_posts"] == 1 and skipped["no_pool_posts"] == 1
    selected, skipped = label.select_rows(rows, pools, all_tiers=False, min_posts=2)
    assert [r["username"] for r, _ in selected] == ["keep"]
    assert skipped["tier"] == 2 and skipped["spam"] == 1


def setup_label(monkeypatch, rows, args):
    db = Mock()
    db.get_catalog.return_value = rows
    monkeypatch.setattr(sys, "argv", ["label", *args])
    monkeypatch.setattr(label, "DB", lambda path: db)
    monkeypatch.setattr(label, "load_app", lambda: SimpleNamespace(
        cfg=SimpleNamespace(onboard=SimpleNamespace(direction_min_job_share=0.5)),
        profile=SimpleNamespace(contacts={}), profiles={}))
    monkeypatch.setattr(label, "collect_from_pools", lambda pattern: {
        r["username"]: {"texts": ["job", "article"]} for r in rows})
    monkeypatch.setattr(label, "looks_like_job_post", lambda text: text == "job")
    monkeypatch.setattr(label, "classify_direction", lambda texts: ("hr", 1.0))
    monkeypatch.setattr(label, "classify_domain", lambda texts, category: "crypto")
    monkeypatch.setattr(label, "Settings", lambda: SimpleNamespace(deepseek_api_key="key"))
    monkeypatch.setattr(label, "TextGen", lambda **kwargs: Mock())
    return db


def test_writes_and_demotion(monkeypatch):
    db = setup_label(monkeypatch, [row("drop", "drop"), row("none", None), row("keep")],
                     ["--all-tiers", "--min-posts", "1"])
    label.main()
    calls = db.upsert_catalog_channel.call_args_list
    assert [call.kwargs["direction"] for call in calls] == ["hr", "hr", "hr"]
    # Raise the threshold to make the same share insufficient for keep only.
    monkeypatch.setattr(label, "load_app", lambda: SimpleNamespace(
        cfg=SimpleNamespace(onboard=SimpleNamespace(direction_min_job_share=0.8))))
    db.reset_mock()
    label.main()
    calls = db.upsert_catalog_channel.call_args_list
    assert [call.kwargs["direction"] for call in calls] == ["hr", "hr", "other"]
    assert all(set(call.kwargs) == {"direction", "domain", "direction_hits"} for call in calls)


def test_llm_cap_and_failure(monkeypatch, caplog):
    db = setup_label(monkeypatch, [row(str(i), "drop") for i in range(3)],
                     ["--all-tiers", "--min-posts", "1", "--llm-all", "--yes", "--llm-cap", "1"])
    classify = Mock(return_value=("engineering", "fintech"))
    monkeypatch.setattr(label, "classify_with_llm", classify)
    with caplog.at_level(logging.WARNING):
        label.main()
    assert classify.call_count == 1
    assert [c.kwargs["direction"] for c in db.upsert_catalog_channel.call_args_list] == ["engineering", "hr", "hr"]
    assert caplog.text.count("LLM cap reached") == 1
    db.reset_mock()
    classify.side_effect = RuntimeError("failure")
    caplog.clear()
    label.main()
    assert all(c.kwargs["direction"] == "hr" for c in db.upsert_catalog_channel.call_args_list)
    assert "failure" in caplog.text


@pytest.mark.parametrize("args", [["--llm-all"], ["--llm-cap", "-1"]])
def test_label_argument_errors(monkeypatch, args):
    monkeypatch.setattr(sys, "argv", ["label", *args])
    with pytest.raises(SystemExit):
        label.main()


def test_preview_argument_errors(monkeypatch, tmp_path):
    path = tmp_path / "existing"
    path.write_text("keep", encoding="utf-8")
    for args in (["--unlabeled"], ["--unlabeled", "--out", str(path)],
                 ["--unlabeled", "--out", str(tmp_path / 'new'), "--usernames", "x"]):
        monkeypatch.setattr(sys, "argv", ["preview", *args])
        with pytest.raises(SystemExit):
            preview.main()
    assert path.read_text(encoding="utf-8") == "keep"


def test_unlabeled_selection(monkeypatch, tmp_path, capsys):
    db = tmp_path / "catalog.sqlite"
    with sqlite3.connect(db) as conn:
        conn.execute("CREATE TABLE channel_catalog (username TEXT, direction TEXT, peer_type TEXT)")
        conn.executemany("INSERT INTO channel_catalog VALUES (?, ?, ?)", [
            ("@NoPosts", None, "channel"), ("empty", "", "channel"),
            ("hasposts", None, "channel"), ("chat", None, "chat"),
            ("labeled", "hr", "channel")])
    monkeypatch.setattr(preview, "collect_from_pools", lambda _: {
        "hasposts": {"texts": ["post"]}, "empty": {"texts": []}})
    fetch = Mock(return_value=None)
    monkeypatch.setattr(preview, "fetch_preview", fetch)
    monkeypatch.setattr(preview.time, "sleep", Mock())
    monkeypatch.setattr(sys, "argv", ["preview", "--unlabeled", "--db", str(db), "--out", str(tmp_path / 'out')])
    preview.main()
    assert [c.args[0] for c in fetch.call_args_list] == ["NoPosts", "empty"]
    out = capsys.readouterr().out
    assert "чаты пропущены: 1" in out and "без превью: 2" in out and "ошибок: 0" in out


def test_unlabeled_output_created_during_fetch_is_preserved(monkeypatch, tmp_path, capsys, caplog):
    db = tmp_path / "db"
    with sqlite3.connect(db) as conn:
        conn.execute("CREATE TABLE channel_catalog (username TEXT, direction TEXT, peer_type TEXT)")
        conn.execute("INSERT INTO channel_catalog VALUES ('test', NULL, 'channel')")
    out = tmp_path / "out"
    monkeypatch.setattr(preview, "collect_from_pools", lambda _: {})

    def fetch(username):
        out.write_text("original", encoding="utf-8")
        return '<div data-post="test/1"><div class="tgme_widget_message_text">OK</div></div>'

    monkeypatch.setattr(preview, "fetch_preview", fetch)
    monkeypatch.setattr(sys, "argv", ["preview", "--unlabeled", "--db", str(db), "--out", str(out)])
    preview.main()

    assert out.read_text(encoding="utf-8") == "original"
    partials = list(tmp_path.glob("out.*.partial"))
    assert len(partials) == 1
    assert "test/1" in partials[0].read_text(encoding="utf-8")
    assert str(out) in caplog.text
    assert str(partials[0]) in capsys.readouterr().out


@pytest.mark.parametrize("exhausted", [False, True])
def test_preview_rate_limit(monkeypatch, tmp_path, capsys, exhausted):
    db = tmp_path / "db"
    with sqlite3.connect(db) as conn:
        conn.execute("CREATE TABLE channel_catalog (username TEXT, direction TEXT, peer_type TEXT)")
        conn.execute("INSERT INTO channel_catalog VALUES ('test', NULL, 'channel')")
    monkeypatch.setattr(preview, "collect_from_pools", lambda _: {})
    html = '<div data-post="test/1"><div class="tgme_widget_message_text">OK</div></div>'
    fetch = Mock(side_effect=[preview.RateLimited()] * 4 if exhausted else [preview.RateLimited(), html])
    sleep = Mock()
    monkeypatch.setattr(preview, "fetch_preview", fetch)
    monkeypatch.setattr(preview.time, "sleep", sleep)
    out = tmp_path / "out"
    monkeypatch.setattr(sys, "argv", ["preview", "--unlabeled", "--db", str(db), "--out", str(out)])
    preview.main()
    assert [c.args[0] for c in sleep.call_args_list] == ([60, 120, 240] if exhausted else [60])
    assert f"ограничено по частоте: {int(exhausted)}" in capsys.readouterr().out
    assert out.exists() is not exhausted
    if not exhausted:
        assert "test/1" in out.read_text(encoding="utf-8")


@pytest.mark.parametrize("exhausted", [False, True])
def test_preview_usernames_rate_limit(monkeypatch, tmp_path, capsys, exhausted):
    html = '<div data-post="test/1"><div class="tgme_widget_message_text">OK</div></div>'
    fetch = Mock(side_effect=[preview.RateLimited()] * 4 if exhausted else [preview.RateLimited(), html])
    sleep = Mock()
    monkeypatch.setattr(preview, "fetch_preview", fetch)
    monkeypatch.setattr(preview.time, "sleep", sleep)
    out = tmp_path / "out"
    out.write_text("original", encoding="utf-8")
    monkeypatch.setattr(sys, "argv", ["preview", "--usernames", "test", "--out", str(out)])

    preview.main()

    assert fetch.call_count == (4 if exhausted else 2)
    assert [c.args[0] for c in sleep.call_args_list] == ([60, 120, 240] if exhausted else [60])
    summary = capsys.readouterr().out
    assert f"ограничено по частоте: {int(exhausted)}" in summary
    assert "ошибок: 0" in summary
    assert "без превью: 0" in summary
    if exhausted:
        assert out.read_text(encoding="utf-8") == "original"
    else:
        assert "test/1" in out.read_text(encoding="utf-8")
