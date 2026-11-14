import asyncio
import json
import logging
import sqlite3
import threading
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

import core.catalog_autoload as autoload
import core.catalog_transfer as transfer
import core.db as db_module
from core.catalog_transfer import build_export
from core.db import DB, backup_database

OLD = "2026-01-01T00:00:00+00:00"
NEW = "2026-01-02T00:00:00+00:00"


@pytest.fixture
def db(tmp_path):
    instance = DB(tmp_path / "db.sqlite")
    yield instance
    instance.close()


def write_catalog(path, rows, date=OLD):
    path.write_text(json.dumps(build_export(rows, exported_at=date)), encoding="utf-8")


def backups(db):
    return list((db.path.parent / "backups").glob("db.sqlite.*.pre_catalog_autoload"))


def test_load_versions_and_preserve_operator_values(db, tmp_path, monkeypatch):
    path = tmp_path / "catalog.json"
    db.upsert_catalog_channel("existing", status="rejected", title="local", posts_seen=42)
    db.conn.execute("UPDATE channel_catalog SET kind='chat' WHERE username='existing'")
    db.conn.commit()
    write_catalog(path, [{"username": "existing", "title": "incoming", "posts_seen": 1,
                          "kind": "channel", "purpose": "vacancies"},
                         {"username": "firstone"}, {"username": "bad"}])
    first = autoload.load_bundled_catalog(db, path)
    assert (first.status, first.added, first.filled) == ("loaded", 1, 1)
    assert first.rejected == 1
    assert first.backup in backups(db) and len(backups(db)) == 1
    row = db.conn.execute("SELECT * FROM channel_catalog WHERE username='existing'").fetchone()
    assert (row["status"], row["title"], row["posts_seen"], row["kind"], row["purpose"]) == (
        "rejected", "local", 42, "chat", "vacancies")
    marker = json.loads(db.get_meta(autoload.META_KEY))
    assert marker["exported_at"] == OLD and marker["added"] == 1
    with monkeypatch.context() as patch:
        patch.setattr(autoload.json, "loads", Mock(side_effect=AssertionError("parsed")))
        assert autoload.load_bundled_catalog(db, path).status == "skipped_same"
    assert len(backups(db)) == 1
    write_catalog(path, [{"username": "secondone"}], NEW)
    assert autoload.load_bundled_catalog(db, path).status == "loaded"
    marker = db.get_meta(autoload.META_KEY)
    assert json.loads(marker)["exported_at"] == NEW
    for date in (OLD, NEW):
        write_catalog(path, [{"username": "thirdone"}], date)
        assert autoload.load_bundled_catalog(db, path).status == "skipped_older"
        assert db.get_meta(autoload.META_KEY) == marker
        assert "thirdone" not in db.catalog_names()
    assert len(backups(db)) == 1


def test_concurrent_insert_waits_for_load(db, tmp_path, monkeypatch):
    path = tmp_path / "catalog.json"
    write_catalog(path, [{"username": "goodname", "sample_posts": '["file posts"]'}])
    original_plan = transfer.plan_import
    started = threading.Event()
    threads = []
    blocked = []

    def insert():
        started.set()
        db.import_catalog_rows([{"username": "goodname"}])

    def plan_with_competing_insert(rows, names):
        thread = threading.Thread(target=insert)
        threads.append(thread)
        thread.start()
        assert started.wait(timeout=2)
        thread.join(timeout=0.1)
        blocked.append(thread.is_alive())
        return original_plan(rows, names)

    monkeypatch.setattr(transfer, "plan_import", plan_with_competing_insert)
    try:
        result = autoload.load_bundled_catalog(db, path)
    finally:
        for thread in threads:
            thread.join(timeout=2)
    assert blocked == [True]
    assert all(not thread.is_alive() for thread in threads)
    assert (result.status, result.added, result.filled) == ("loaded", 1, 0)
    row = db.conn.execute(
        "SELECT sample_posts FROM channel_catalog WHERE username = ?", ("goodname",)
    ).fetchone()
    assert row["sample_posts"] == '["file posts"]'
    marker = json.loads(db.get_meta(autoload.META_KEY))
    assert (marker["added"], marker["filled"]) == (1, 0)


@pytest.mark.parametrize(("stored", "digest", "date", "expected"), [
    (None, "a", OLD, "load"),
    ({"sha256": "a"}, "a", OLD, "skip_same"),
    ({"sha256": "b", "exported_at": OLD}, "a", NEW, "load"),
    ({"sha256": "b", "exported_at": NEW}, "a", OLD, "skip_older"),
    ({"sha256": "b", "exported_at": OLD}, "a", OLD, "skip_older"),
    ({"exported_at": "2026-01-01T01:00:00+01:00"}, "a",
     "2026-01-01T00:00:00", "skip_older"),
])
def test_decide(stored, digest, date, expected):
    assert autoload.decide(stored, digest, date) == expected


@pytest.mark.parametrize("case", ["missing", "json", "unicode", "format", "version", "date_missing",
                                  "date_bad", "overflow"])
def test_invalid_file_retries(db, tmp_path, case):
    path = tmp_path / "catalog.json"
    payload = build_export([{"username": "goodname"}], exported_at=OLD)
    if case == "json":
        path.write_text("{", encoding="utf-8")
    elif case == "unicode":
        path.write_bytes(b"\xff")
    elif case != "missing":
        if case == "format":
            payload["format"] = "wrong"
        elif case == "version":
            payload["version"] = 999
        elif case == "date_missing":
            del payload["exported_at"]
        elif case == "date_bad":
            payload["exported_at"] = "invalid"
        elif case == "overflow":
            payload["rows"][0]["subscribers"] = 2**70
        path.write_text(json.dumps(payload), encoding="utf-8")
    assert autoload.load_bundled_catalog(db, path).status == "failed"
    assert db.get_meta(autoload.META_KEY) is None and db.catalog_names() == []
    for backup in backups(db):
        backup.unlink()
    write_catalog(path, [{"username": "goodname"}])
    assert autoload.load_bundled_catalog(db, path).status == "loaded"


@pytest.mark.parametrize("failure", ["backup", "locked"])
def test_io_failure_no_marker_or_import(db, tmp_path, monkeypatch, failure):
    path = tmp_path / "catalog.json"
    write_catalog(path, [{"username": "goodname"}])
    with monkeypatch.context() as patch:
        if failure == "backup":
            patch.setattr(autoload, "backup_database", Mock(side_effect=OSError("backup failed")))
        else:
            patch.setattr(db, "import_catalog_with_marker",
                          Mock(side_effect=sqlite3.OperationalError("database is locked")))
        assert autoload.load_bundled_catalog(db, path).status == "failed"
    assert db.get_meta(autoload.META_KEY) is None and db.catalog_names() == []
    assert autoload.load_bundled_catalog(db, path).status == "loaded"


def test_backup_record_survives_failed_import(db, tmp_path, monkeypatch):
    path = tmp_path / "catalog.json"
    write_catalog(path, [{"username": "goodname"}])
    original_backup = autoload.backup_database
    backup = Mock(wraps=original_backup)
    monkeypatch.setattr(autoload, "backup_database", backup)
    with monkeypatch.context() as patch:
        patch.setattr(db, "import_catalog_with_marker",
                      Mock(side_effect=sqlite3.OperationalError("locked")))
        assert autoload.load_bundled_catalog(db, path).status == "failed"
    record = json.loads(db.get_meta(autoload.BACKUP_META_KEY))
    assert record["filename"] == backups(db)[0].name and record["timestamp"]
    assert autoload.load_bundled_catalog(db, path).status == "loaded"
    assert backup.call_count == 1


def test_older_fingerprint_warns_once_and_does_not_reparse(db, tmp_path, monkeypatch, caplog):
    path = tmp_path / "catalog.json"
    write_catalog(path, [{"username": "goodname"}], NEW)
    assert autoload.load_bundled_catalog(db, path).status == "loaded"
    write_catalog(path, [{"username": "othername"}], NEW)
    ctx = SimpleNamespace(db=db, log=logging.getLogger("test.autoload"),
                          notifier=SimpleNamespace(send=AsyncMock()))
    with caplog.at_level(logging.INFO):
        assert asyncio.run(autoload.autoload_catalog(ctx, path)).status == "skipped_older"
        assert "scripts/catalog_export.py" in caplog.text
        assert "NOT loaded" in caplog.text
        caplog.clear()
        monkeypatch.setattr(autoload.json, "loads", Mock(side_effect=AssertionError("parsed")))
        assert asyncio.run(autoload.autoload_catalog(ctx, path)).status == "skipped_older"
    assert not [record for record in caplog.records if record.levelno >= logging.WARNING]
    assert ctx.notifier.send.await_count == 0
    assert "othername" not in db.catalog_names()


@pytest.mark.parametrize("raw", ["{", "null", "[]", "{}", '{"exported_at": "bad"}'])
def test_corrupt_marker(db, tmp_path, caplog, raw):
    db.set_meta(autoload.META_KEY, raw)
    path = tmp_path / "catalog.json"
    write_catalog(path, [{"username": "goodname"}])
    with caplog.at_level(logging.WARNING):
        assert autoload.load_bundled_catalog(db, path).status == "loaded"
    assert "Corrupt catalog autoload marker" in caplog.text
    assert len(backups(db)) == 1


def test_marker_write_failure_rolls_back_and_retries(db, tmp_path, monkeypatch):
    path = tmp_path / "catalog.json"
    write_catalog(path, [{"username": "goodname"}])

    db.set_meta(autoload.BACKUP_META_KEY, "already backed up")

    def fail_marker(key, value):
        db.conn.execute("INSERT INTO kv(key, value, updated_at) VALUES (?, ?, ?)",
                        (key, value, OLD))
        raise sqlite3.OperationalError("database is locked")

    with monkeypatch.context() as patch:
        patch.setattr(db, "_write_meta", fail_marker)
        assert autoload.load_bundled_catalog(db, path).status == "failed"
    assert db.get_meta(autoload.META_KEY) is None
    assert db.catalog_names() == []
    assert autoload.load_bundled_catalog(db, path).status == "loaded"


def test_backup_readable_and_partial_removed(db, tmp_path, monkeypatch):
    db.upsert_catalog_channel("goodname")
    target = backup_database(db.path, "test")
    with sqlite3.connect(target) as copy:
        assert copy.execute("SELECT username FROM channel_catalog").fetchone()[0] == "goodname"
    monkeypatch.setattr(db_module, "connect_readonly", Mock(side_effect=sqlite3.OperationalError("bad")))
    with pytest.raises(sqlite3.OperationalError):
        backup_database(db.path, "broken")
    assert not list((tmp_path / "backups").glob("*.broken"))


def test_backup_collision_uses_suffix(db, monkeypatch):
    from datetime import datetime

    class FrozenDatetime(datetime):
        @classmethod
        def now(cls, tz=None):
            return cls(2026, 1, 1, 12, 0, 0)

    monkeypatch.setattr(db_module, "datetime", FrozenDatetime)
    first = backup_database(db.path, "test")
    second = backup_database(db.path, "test")
    assert first.name == "db.sqlite.20260101-120000.test"
    assert second.name == first.name + ".1"
    with sqlite3.connect(second) as copy:
        assert copy.execute("SELECT COUNT(*) FROM channel_catalog").fetchone()[0] == 0


def test_stop_autoload_is_bounded_and_handles_finished_tasks(caplog):
    async def check():
        cancelled = asyncio.Event()
        release = asyncio.Event()

        async def hanging():
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                cancelled.set()
                await release.wait()

        task = asyncio.create_task(hanging())
        await asyncio.sleep(0)
        await asyncio.wait_for(autoload.stop_autoload(task, timeout=0.01), timeout=1)
        assert cancelled.is_set() and not task.done()
        release.set()
        await task
        await autoload.stop_autoload(task)
        await autoload.stop_autoload(None)

        async def fail():
            raise RuntimeError("task failed")

        failed = asyncio.create_task(fail())
        await asyncio.wait({failed})
        await autoload.stop_autoload(failed)

    asyncio.run(check())
    assert "task failed" in caplog.text


def test_async_failure_notifies_and_uses_worker(monkeypatch):
    main_thread = threading.get_ident()
    seen = []

    def loader(db, path):
        seen.append(threading.get_ident())
        return autoload.AutoloadResult("failed", error="bad")

    monkeypatch.setattr(autoload, "load_bundled_catalog", loader)
    ctx = SimpleNamespace(db=object(), log=Mock(), notifier=SimpleNamespace(send=AsyncMock()))
    result = asyncio.run(autoload.autoload_catalog(ctx))
    assert result.status == "failed" and seen[0] != main_thread
    assert ctx.notifier.send.await_count == 1
    assert "bad" in ctx.notifier.send.await_args.args[0]
    ctx.log.warning.assert_called_once()


def test_async_unexpected_error_and_notification_error(monkeypatch):
    monkeypatch.setattr(autoload, "load_bundled_catalog", Mock(side_effect=RuntimeError("unexpected")))
    ctx = SimpleNamespace(db=object(), log=Mock(),
                          notifier=SimpleNamespace(send=AsyncMock(side_effect=RuntimeError("send"))))
    assert asyncio.run(autoload.autoload_catalog(ctx)).status == "failed"
    assert ctx.notifier.send.await_count == 1
    assert ctx.log.exception.call_count == 2
