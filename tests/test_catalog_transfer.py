import json
import sqlite3

import pytest

from core.catalog_transfer import (
    EXPORT_COLUMNS,
    FILL_COLUMNS,
    FORMAT_NAME,
    FORMAT_VERSION,
    CatalogFormatError,
    build_export,
    fillable,
    normalize_row,
    parse_payload,
    plan_import,
    valid_sample_posts,
)
from core.db import DB
from scripts.catalog_export import main as export_main
from scripts.catalog_import import main as import_main


def test_build_export_whitelist_and_order():
    result = build_export([{"username": "zeta", "source": "private"},
                           {"username": "alpha", "title": "Title"}], exported_at="now")
    assert result["format"] == FORMAT_NAME
    assert result["version"] == FORMAT_VERSION
    assert result["exported_at"] == "now"
    assert result["columns"] == list(EXPORT_COLUMNS)
    assert [row["username"] for row in result["rows"]] == ["alpha", "zeta"]
    assert set(result["rows"][0]) == set(EXPORT_COLUMNS)
    assert "source" not in result["rows"][1]


def test_export_private_future_fields_readonly_and_no_overwrite(tmp_path):
    path, output = tmp_path / "source.db", tmp_path / "catalog.json"
    db = DB(path)
    db.upsert_catalog_channel("testchannel", source="personal", status="subscribed")
    db.conn.execute("ALTER TABLE channel_catalog ADD COLUMN secret_note TEXT")
    db.conn.execute("UPDATE channel_catalog SET secret_note='private-secret'")
    db.conn.commit()
    db.close()
    before = path.read_bytes()
    assert export_main(["--db", str(path), "--out", str(output)]) == 0
    assert path.read_bytes() == before
    data = json.loads(output.read_text(encoding="utf-8"))
    assert set(data["rows"][0]) == set(EXPORT_COLUMNS)
    for forbidden in ("secret_note", "private-secret", "status", "source", "first_seen", "updated_at"):
        assert forbidden not in output.read_text(encoding="utf-8")
    before_output = output.read_bytes()
    assert export_main(["--db", str(path), "--out", str(output)]) == 2
    assert output.read_bytes() == before_output


@pytest.mark.parametrize("payload", [None, {}, {"format": "wrong", "version": 1, "rows": []},
    {"format": FORMAT_NAME, "version": 2, "rows": []},
    {"format": FORMAT_NAME, "version": True, "rows": []},
    {"format": FORMAT_NAME, "version": 1}])
def test_bad_payload(payload):
    with pytest.raises(CatalogFormatError):
        parse_payload(payload)


def test_normalize():
    assert normalize_row({"username": " @Name ", "source": "bad", "status": "bad",
                          "posts_seen": None}) == ({"username": "name"}, None)
    for row in (None, {}, {"username": "1bad"}, {"username": "abc"},
                {"username": "valid", "title": 2},
                {"username": "valid", "posts_seen": True},
                {"username": "valid", "job_rate": False}):
        assert normalize_row(row)[0] is None


def test_plan_and_existing_unchanged(tmp_path):
    db = DB(tmp_path / "test.db")
    try:
        db.upsert_catalog_channel("existing", title="Original")
        plan = plan_import([{"username": "@EXISTING", "title": "changed"},
                            {"username": "newname"}, {"username": "@NEWNAME"}],
                           db.catalog_names())
        assert plan.skipped_existing == ["existing"]
        assert plan.rejected == [(2, "duplicate in file")]
        assert db.import_catalog_rows(plan.to_add) == (1, 0, 0)
        assert db.conn.execute("SELECT title FROM channel_catalog WHERE username='existing'").fetchone()[0] == "Original"
    finally:
        db.close()


def test_roundtrip_dry_run_idempotent_and_bad_json(tmp_path, capsys):
    source, dest, transfer = tmp_path / "source.db", tmp_path / "dest.db", tmp_path / "out.json"
    db = DB(source)
    db.upsert_catalog_channel("example", title="Пример", job_posts=3, status="subscribed")
    db.close()
    assert export_main(["--out", str(transfer), "--db", str(source)]) == 0
    assert import_main([str(transfer), "--db", str(dest), "--dry-run"]) == 0
    assert not dest.exists()
    assert import_main([str(transfer), "--db", str(dest)]) == 0
    db = DB(dest)
    row = db.conn.execute("SELECT * FROM channel_catalog").fetchone()
    assert (row["title"], row["job_posts"], row["source"], row["status"]) == (
        "Пример", 3, "import", "candidate")
    db.close()
    before = dest.read_bytes()
    assert import_main([str(transfer), "--db", str(dest), "--dry-run"]) == 0
    assert dest.read_bytes() == before
    assert import_main([str(transfer), "--db", str(dest)]) == 0
    assert "added: 0; filled: 0; skipped as existing: 1" in capsys.readouterr().out
    bad = tmp_path / "bad.json"
    bad.write_text("{", encoding="utf-8")
    empty = tmp_path / "empty.db"
    assert import_main([str(bad), "--db", str(empty)]) == 2
    assert not empty.exists()


def test_import_atomic_rollback(tmp_path):
    db = DB(tmp_path / "test.db")
    try:
        with pytest.raises(sqlite3.Error):
            db.import_catalog_rows([{"username": "valid"},
                                    {"username": "another", "title": object()}])
        assert db.catalog_names() == []
    finally:
        db.close()


def test_import_commits_inside_outer_transaction(tmp_path):
    path = tmp_path / "test.db"
    db = DB(path)
    db.conn.execute("SAVEPOINT outer")
    db.import_catalog_rows([{"username": "valid"}])
    db.close()

    db = DB(path)
    try:
        assert db.catalog_names() == ["valid"]
    finally:
        db.close()


def test_import_overflow_rolls_back_all_rows(tmp_path, capsys):
    path = tmp_path / "test.db"
    transfer = tmp_path / "catalog.json"
    transfer.write_text(json.dumps({
        "format": FORMAT_NAME,
        "version": FORMAT_VERSION,
        "rows": [{"username": "valid"},
                 {"username": "another", "subscribers": 2**70}],
    }), encoding="utf-8")

    assert import_main([str(transfer), "--db", str(path)]) == 2
    assert "Import failed:" in capsys.readouterr().err
    db = DB(path)
    try:
        assert db.catalog_names() == []
    finally:
        db.close()


def _payload(rows):
    return {"format": FORMAT_NAME, "version": FORMAT_VERSION, "rows": rows}


def test_sample_posts_exported_and_fill_columns_listed(tmp_path):
    assert "sample_posts" in EXPORT_COLUMNS
    assert set(FILL_COLUMNS) <= set(EXPORT_COLUMNS)
    path, output = tmp_path / "source.db", tmp_path / "catalog.json"
    db = DB(path)
    db.upsert_catalog_channel("testchannel")
    db.set_catalog_samples({"testchannel": ["Ищем QA"]})
    db.close()
    assert export_main(["--db", str(path), "--out", str(output)]) == 0
    row = json.loads(output.read_text(encoding="utf-8"))["rows"][0]
    assert json.loads(row["sample_posts"]) == ["Ищем QA"]


def test_sample_posts_validation():
    assert valid_sample_posts('["a", "b"]') and valid_sample_posts("[]")
    for bad in ("not json", '{"a": 1}', "[1]", '"text"', "null"):
        assert not valid_sample_posts(bad)
        assert normalize_row({"username": "valid", "sample_posts": bad}) == (None, "invalid sample_posts")
    assert normalize_row({"username": "valid", "sample_posts": ["a"]}) == (
        None, "invalid type for sample_posts")
    assert normalize_row({"username": "valid", "sample_posts": '["a"]'})[0] == {
        "username": "valid", "sample_posts": '["a"]'}


def test_plan_fill_existing_only_with_values():
    plan = plan_import([{"username": "existing", "sample_posts": '["a"]'},
                        {"username": "plainold"},
                        {"username": "newname", "sample_posts": '["b"]'},
                        {"username": "badrow", "sample_posts": "[1]"}], ["existing", "plainold"])
    assert [row["username"] for row in plan.to_fill] == ["existing"]
    assert plan.skipped_existing == ["plainold"]
    assert [row["username"] for row in plan.to_add] == ["newname"]
    assert plan.rejected == [(3, "invalid sample_posts")]
    assert fillable({"sample_posts": '["a"]'}, {"sample_posts": None})
    assert not fillable({"sample_posts": '["a"]'}, {"sample_posts": '["x"]'})
    assert not fillable({}, {"sample_posts": None})


def test_import_fills_only_null_local_values(tmp_path, capsys):
    path, transfer = tmp_path / "dest.db", tmp_path / "catalog.json"
    db = DB(path)
    db.upsert_catalog_channel("emptyone", title="Local")
    db.upsert_catalog_channel("filledone")
    db.set_catalog_samples({"filledone": ["local post"]})
    db.close()
    transfer.write_text(json.dumps(_payload([
        {"username": "emptyone", "title": "Incoming", "sample_posts": '["incoming"]'},
        {"username": "filledone", "sample_posts": '["incoming"]'},
        {"username": "brandnew", "sample_posts": '["new"]'}])), encoding="utf-8")
    before = path.read_bytes()
    assert import_main([str(transfer), "--db", str(path), "--dry-run"]) == 0
    assert path.read_bytes() == before
    assert "Dry run: added: 1; filled: 1; skipped as existing: 1" in capsys.readouterr().out
    assert import_main([str(transfer), "--db", str(path)]) == 0
    assert "added: 1; filled: 1; skipped as existing: 1" in capsys.readouterr().out
    db = DB(path)
    try:
        rows = {r["username"]: (r["title"], r["sample_posts"]) for r in
                db.conn.execute("SELECT username, title, sample_posts FROM channel_catalog")}
        assert rows == {"emptyone": ("Local", '["incoming"]'),
                        "filledone": (None, '["local post"]'),
                        "brandnew": (None, '["new"]')}
    finally:
        db.close()
    assert import_main([str(transfer), "--db", str(path)]) == 0
    assert "added: 0; filled: 0; skipped as existing: 3" in capsys.readouterr().out


def test_old_file_without_sample_posts_imports(tmp_path, capsys):
    path, transfer = tmp_path / "dest.db", tmp_path / "old.json"
    old_columns = [column for column in EXPORT_COLUMNS if column != "sample_posts"]
    transfer.write_text(json.dumps({**_payload([{"username": "oldchannel", "title": "T"}]),
                                    "columns": old_columns}), encoding="utf-8")
    assert import_main([str(transfer), "--db", str(path)]) == 0
    assert "added: 1; filled: 0" in capsys.readouterr().out
    db = DB(path)
    try:
        assert db.import_catalog_rows([], fill=[{"username": "oldchannel"}]) == (0, 0, 0)
        assert db.conn.execute("SELECT sample_posts FROM channel_catalog").fetchone()[0] is None
    finally:
        db.close()


def test_import_fill_rolls_back_with_failed_batch(tmp_path):
    db = DB(tmp_path / "test.db")
    try:
        db.upsert_catalog_channel("existing")
        with pytest.raises(sqlite3.Error):
            db.import_catalog_rows([{"username": "another"}],
                                   fill=[{"username": "existing", "sample_posts": '["a"]'},
                                         {"username": "existing", "sample_posts": object()}])
        assert db.catalog_names() == ["existing"]
        assert db.conn.execute("SELECT sample_posts FROM channel_catalog").fetchone()[0] is None
    finally:
        db.close()
