"""Тесты наполнения каталога: правила, найденные ревью 05.11."""
from __future__ import annotations

import importlib.util
import json
import sqlite3
import sys
from pathlib import Path

import pytest

from core.db import DB

ROOT = Path(__file__).resolve().parent.parent
_spec = importlib.util.spec_from_file_location(
    "catalog_build", ROOT / "scripts" / "catalog_build.py")
catalog_build = importlib.util.module_from_spec(_spec)
sys.modules["catalog_build"] = catalog_build
_spec.loader.exec_module(catalog_build)

DAY = 86400


def test_posts_per_day_needs_at_least_a_day_of_window():
    """Баг ревью: окно выдачи для широкого ключа — минуты, поэтому 50 постов за
    3 минуты давали ~24000 постов/день и полный балл активности."""
    minutes = [1_700_000_000, 1_700_000_000 + 180]      # окно 3 минуты
    assert catalog_build._posts_per_day(minutes, 50) is None


def test_posts_per_day_counts_when_window_is_wide_enough():
    week = [1_700_000_000, 1_700_000_000 + 7 * DAY]
    assert catalog_build._posts_per_day(week, 14) == pytest.approx(2.0)


def test_posts_per_day_single_point_is_unknown():
    assert catalog_build._posts_per_day([1_700_000_000], 1) is None
    assert catalog_build._posts_per_day([], 0) is None


def test_private_channel_links_are_skipped(tmp_path):
    """Баг ревью: t.me/c/<id>/<post> — приватный канал без публичного username,
    из таких ссылок склеивался мусорный «канал @c»."""
    pool = tmp_path / "pool.jsonl"
    pool.write_text(
        '{"id":"1","link":"t.me/c/123456/78","text":"Вакансия: обязанности, зарплата"}\n'
        '{"id":"2","link":"t.me/realchannel/5","text":"Вакансия: обязанности, зарплата"}\n',
        encoding="utf-8")
    agg = catalog_build.collect_from_pools(str(pool))
    assert "c" not in agg
    assert "realchannel" in agg


def test_posts_are_deduped_across_pools(tmp_path):
    """Пулы по разным ключам пересекаются — один пост не должен считаться дважды."""
    (tmp_path / "a.jsonl").write_text(
        '{"id":"1","link":"t.me/ch/1","text":"Вакансия: обязанности"}\n', encoding="utf-8")
    (tmp_path / "b.jsonl").write_text(
        '{"id":"1","link":"t.me/ch/1","text":"Вакансия: обязанности"}\n', encoding="utf-8")
    agg = catalog_build.collect_from_pools(str(tmp_path / "*.jsonl"))
    assert len(agg["ch"]["texts"]) == 1


def test_idless_preview_links_preserve_channel_for_aggregator_streak(tmp_path):
    pool = tmp_path / "pool.jsonl"
    records = [
        {"link": f"t.me/chan/{number}", "date": number,
         "text": "site.com/vac | @chan", "links": []}
        for number in range(5, 11)
    ]
    pool.write_text("\n".join(json.dumps(record) for record in records), encoding="utf-8")

    posts = catalog_build.collect_from_pools(str(pool))["chan"]["posts"]
    assert [post["link"] for post in posts] == [record["link"] for record in records]
    assert catalog_build.aggregator_streak(posts, employer_hosts=[]) == 6


def test_broken_json_line_does_not_abort_the_pool(tmp_path):
    pool = tmp_path / "pool.jsonl"
    pool.write_text(
        'не json\n'
        '{"id":"2","link":"t.me/good/5","text":"Вакансия: обязанности, зарплата"}\n',
        encoding="utf-8")
    agg = catalog_build.collect_from_pools(str(pool))
    assert "good" in agg


def test_invalid_values_are_logged_and_other_lines_survive(tmp_path, caplog):
    pool = tmp_path / "pool.jsonl"
    pool.write_text('\n'.join(['null', '[]', '"text"',
        '{"link":"t.me/bad/1","views":"bad"}',
        '{"link":"t.me/bad/2","date":1.5}',
        '{"link":"t.me/good/3","text":"hello"}']), encoding="utf-8")
    assert set(catalog_build.collect_from_pools(str(pool))) == {"good"}
    for line_no in range(1, 6):
        assert f"{pool}:{line_no}" in caplog.text


def test_invalid_first_link_does_not_consume_post_id(tmp_path):
    pool = tmp_path / "pool.jsonl"
    pool.write_text('{"id":1,"link":"bad"}\n'
                    '{"id":1,"link":"t.me/good/1","text":"hello"}\n', encoding="utf-8")
    assert catalog_build.collect_from_pools(str(pool))["good"]["texts"] == ["hello"]


def _run_build(monkeypatch, tmp_path, posts, setup=None, extra=()):
    path = tmp_path / "test.sqlite"
    pool = tmp_path / "pool.jsonl"
    pool.write_text("\n".join(json.dumps(post) for post in posts), encoding="utf-8")
    db = DB(path)
    if setup:
        setup(db)
    db.close()
    monkeypatch.setattr(catalog_build, "DB_PATH", path)
    monkeypatch.setattr(sys, "argv", ["catalog_build", "--pools", str(pool), *extra])
    catalog_build.main()
    db = DB(path)
    rows = [dict(row) for row in db.get_catalog(limit=100)]
    db.close()
    return {row["username"]: row for row in rows}


@pytest.mark.parametrize('extra, expected', [((), 'tgstat'), (('--new-source', 'web_search'), 'web_search')])
def test_new_pool_source_preserves_existing(monkeypatch, tmp_path, extra, expected):
    posts = [{'id': 1, 'link': 't.me/newchannel/1', 'text': 'hello'},
             {'id': 2, 'link': 't.me/oldchannel/2', 'text': 'hello'}]
    def setup(db):
        db.upsert_catalog_channel('oldchannel', source='old_source')
    rows = _run_build(monkeypatch, tmp_path, posts, setup, extra)
    assert rows['newchannel']['source'] == expected
    assert rows['oldchannel']['source'] == 'old_source'


def test_invalid_new_source_is_parser_error(monkeypatch):
    monkeypatch.setattr(sys, 'argv', ['catalog_build', '--new-source', 'Bad-source'])
    with pytest.raises(SystemExit) as exc:
        catalog_build.main()
    assert exc.value.code == 2


def test_empty_texts_leave_channel_unrated(monkeypatch, tmp_path):
    posts = [{"link": "t.me/empty/1", "text": " <b> </b> "},
             {"link": "t.me/empty/2", "text": ""}]
    row = _run_build(monkeypatch, tmp_path, posts)["empty"]
    assert row["posts_seen"] == 0
    assert row["tier"] is None


def test_empty_text_does_not_dilute_genre_sample(monkeypatch, tmp_path):
    posts = [{"link": "t.me/chan/1", "text": "Hiring: salary"},
             {"link": "t.me/chan/2", "text": ""}]
    row = _run_build(monkeypatch, tmp_path, posts)["chan"]
    assert (row["posts_seen"], row["job_posts"], row["job_rate"]) == (1, 1, 1.0)


def test_existing_metadata_is_preserved_and_used_for_score(monkeypatch, tmp_path):
    def setup(db):
        db.upsert_catalog_channel("chan", title="Known", subscribers=50000,
                                  peer_type="chat", category="HR")
    posts = [{"link": f"t.me/chan/{i}", "text": "Hiring: salary"} for i in range(10)]
    row = _run_build(monkeypatch, tmp_path, posts, setup)["chan"]
    assert (row["title"], row["subscribers"], row["peer_type"], row["category"]) == (
        "Known", 50000, "chat", "HR")
    assert row["quality_score"] == catalog_build.channel_quality(
        job_posts=10, posts_seen=10, avg_views=None, posts_per_day=None,
        subscribers=50000, is_chat=True)


def test_larger_discovery_sample_is_chosen(monkeypatch, tmp_path):
    def setup(db):
        db.conn.execute("INSERT INTO discovered_channels "
                        "(username, first_seen, screened_posts, relevant_posts) "
                        "VALUES ('chan', 'today', 30, 5)")
        db.conn.commit()
    posts = [{"link": "t.me/chan/1", "text": "Hiring: salary"}]
    row = _run_build(monkeypatch, tmp_path, posts, setup)["chan"]
    assert (row["source"], row["posts_seen"], row["job_posts"]) == ("discovery", 30, 5)


def test_preview_scores_unknown_genre_and_preserves_source(monkeypatch, tmp_path):
    def setup(db):
        db.conn.execute("INSERT INTO discovered_channels "
                        "(username, first_seen, screened_posts, relevant_posts) "
                        "VALUES ('chan', 'today', 20, 0)")
        db.conn.commit()
        db.upsert_catalog_channel("chan", source="tg_hashtag")

    posts = [{"link": f"t.me/chan/{i}", "text": "Hiring: salary",
              "channel_id": None} for i in range(5)]
    row = _run_build(monkeypatch, tmp_path, posts, setup)["chan"]
    assert (row["source"], row["posts_seen"], row["job_posts"], row["job_rate"]) == (
        "tg_hashtag", 5, 5, 1.0)
    assert row["tier"] is not None


def test_short_preview_leaves_unknown_genre_unrated(monkeypatch, tmp_path):
    def setup(db):
        db.conn.execute("INSERT INTO discovered_channels "
                        "(username, first_seen, screened_posts, relevant_posts) "
                        "VALUES ('chan', 'today', 20, 0)")
        db.conn.commit()

    posts = [{"link": f"t.me/chan/{i}", "text": "News update"} for i in range(3)]
    row = _run_build(monkeypatch, tmp_path, posts, setup)["chan"]
    assert (row["source"], row["posts_seen"], row["tier"]) == ("discovery", 20, None)


def test_unscreened_candidate_with_short_pool_is_rated(monkeypatch, tmp_path):
    def setup(db):
        db.conn.execute("INSERT INTO discovered_channels "
                        "(username, first_seen, screened_posts, relevant_posts) "
                        "VALUES ('chan', 'today', 0, 0)")
        db.conn.commit()

    posts = [{"link": f"t.me/chan/{i}", "text": "Hiring: salary"} for i in range(3)]
    row = _run_build(monkeypatch, tmp_path, posts, setup)["chan"]
    assert (row["source"], row["posts_seen"], row["job_posts"]) == ("tgstat", 3, 3)
    assert row["tier"] is not None


def test_lower_bound_preserves_existing_source(monkeypatch, tmp_path):
    def setup(db):
        db.conn.execute("INSERT INTO discovered_channels "
                        "(username, first_seen, screened_posts, relevant_posts) "
                        "VALUES ('chan', 'today', 20, 3)")
        db.conn.commit()
        db.upsert_catalog_channel("chan", source="tg_hashtag")

    row = _run_build(monkeypatch, tmp_path,
                     [{"link": "t.me/chan/1", "text": "Hiring: salary"}], setup)["chan"]
    assert (row["source"], row["posts_seen"], row["job_posts"]) == ("tg_hashtag", 20, 3)


@pytest.mark.parametrize("count, expected_seen", [(1, 20), (20, 20)])
def test_discovery_username_matches_catalog_key(monkeypatch, tmp_path, count, expected_seen):
    def setup(db):
        db.conn.execute("INSERT INTO discovered_channels "
                        "(username, first_seen, screened_posts, relevant_posts) "
                        "VALUES ('  @ChAn  ', 'today', 20, 3)")
        db.conn.commit()
        db.upsert_catalog_channel("chan", source="tg_hashtag", subscribers=1234)

    posts = [{"link": f"t.me/chan/{i}", "text": "Hiring: salary"} for i in range(count)]
    rows = _run_build(monkeypatch, tmp_path, posts, setup)
    assert set(rows) == {"chan"}
    assert (rows["chan"]["source"], rows["chan"]["posts_seen"],
            rows["chan"]["subscribers"]) == ("tg_hashtag", expected_seen, 1234)
    assert rows["chan"]["job_posts"] == (3 if count == 1 else 20)


def test_new_pool_channel_has_tgstat_source(monkeypatch, tmp_path):
    row = _run_build(monkeypatch, tmp_path,
                     [{"link": "t.me/chan/1", "text": "Hiring: salary"}])["chan"]
    assert row["source"] == "tgstat"


def test_report_only_does_not_write(monkeypatch, tmp_path):
    path = tmp_path / "test.sqlite"
    pool = tmp_path / "pool.jsonl"
    pool.write_text(json.dumps({"link": "t.me/chan/1", "text": "Hiring: salary"}),
                    encoding="utf-8")
    db = DB(path)
    db.upsert_catalog_channel("chan", source="tg_hashtag")
    db.conn.execute("INSERT INTO discovered_channels "
                    "(username, first_seen, screened_posts, relevant_posts) "
                    "VALUES ('other', 'today', 20, 2)")
    db.conn.commit()
    before = [dict(row) for row in db.get_catalog(limit=100)]
    db.close()
    monkeypatch.setattr(catalog_build, "DB_PATH", path)
    monkeypatch.setattr(sys, "argv", ["catalog_build", "--pools", str(pool), "--report-only"])
    def forbidden_db(*args, **kwargs):
        pytest.fail("report-only must not construct DB")

    monkeypatch.setattr(catalog_build, "DB", forbidden_db)
    catalog_build.main()
    db = DB(path)
    assert [dict(row) for row in db.get_catalog(limit=100)] == before
    db.close()


def test_failed_upsert_rolls_back_insert(tmp_path):
    db = DB(tmp_path / "db.sqlite")
    with pytest.raises(sqlite3.IntegrityError):
        db.upsert_catalog_channel("broken", posts_seen=None)
    db.conn.commit()
    assert db.get_catalog() == []
    db.close()
