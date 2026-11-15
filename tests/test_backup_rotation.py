from datetime import datetime, timedelta

import pytest

from scripts.backup_rotation import main, plan_deletions

NOW = datetime(2026, 11, 14, 3, 0, 2)


def test_manual_retention_and_legacy_names():
    names = [
        "db.sqlite.20261113-030002",
        "db.sqlite.20261031-030002",
        "db.sqlite.20261031-030001.pre_x.1",
        "db.sqlite.20261113-030002.pre_x",
    ]
    assert plan_deletions(names, NOW) == ["db.sqlite.20261031-030001.pre_x.1"]


def test_manual_copies_do_not_evict_daily_copies():
    daily = [(NOW - timedelta(days=i)).strftime("db.sqlite.daily.%Y%m%d-%H%M%S") for i in range(14)]
    manual = [f"db.sqlite.20261113-030002.tag_{i}" for i in range(30)]
    assert plan_deletions(daily + manual, NOW) == []


def test_daily_retention_counts_dates_not_age():
    start = datetime(2026, 1, 20, 3)
    daily = [(start - timedelta(days=i)).strftime("db.sqlite.daily.%Y%m%d-%H%M%S") for i in range(16)]
    duplicate = "db.sqlite.daily.20260120-020000"
    assert plan_deletions(daily + [duplicate], NOW) == sorted([duplicate, *daily[14:]])


def test_unrelated_and_invalid_names_are_never_deleted():
    names = [
        "db-20261113-x.sqlite",
        "rescreen_deleted_20261113.json",
        "db.sqlite.20000101-000000.json",
        "db.sqlite.20000101-000000.notes.txt",
        "db.sqlite.20000101-000000.pre x",
        "db.sqlite.20261114-030002-wal",
        "db.sqlite.daily.garbage",
        "db.sqlite.20261399-000000",
        "db.sqlite.daily.20261399-000000",
    ]
    assert plan_deletions(names, NOW) == []


def test_invalid_keep_days():
    with pytest.raises(ValueError):
        plan_deletions([], NOW, 0)


def test_cli_dry_run_real_run_and_protection(tmp_path, capsys):
    old = "db.sqlite.20000101-000000.pre_x.1"
    protected = "db.sqlite.20000102-000000.pre_x"
    fresh_daily = "db.sqlite.daily.20260101-000000"
    unrelated = "rescreen_deleted_20261113.json"
    for name in (old, protected, fresh_daily, unrelated):
        (tmp_path / name).touch()
    directory = tmp_path / "db.sqlite.20000103-000000.tag"
    directory.mkdir()
    args = ["--dir", str(tmp_path), "--protect", protected]

    assert main([*args, "--dry-run"]) == 0
    output = capsys.readouterr().out
    assert f"would delete: {old}" in output
    assert protected not in output
    assert (tmp_path / old).exists()
    assert "rotation: daily kept 1, manual kept 1, deleted 1 (dry run)" in output

    assert main(args) == 0
    output = capsys.readouterr().out
    assert f"deleted: {old}" in output
    assert {path.name for path in tmp_path.iterdir()} == {protected, fresh_daily, unrelated, directory.name}


def test_cli_missing_directory(tmp_path, capsys):
    assert main(["--dir", str(tmp_path / "missing")]) == 2
    assert "cannot list directory" in capsys.readouterr().err


def test_cli_dry_run_missing_directory_is_empty_plan(tmp_path, capsys):
    assert main(["--dir", str(tmp_path / "missing"), "--dry-run"]) == 0
    captured = capsys.readouterr()
    assert "rotation: daily kept 0, manual kept 0, deleted 0 (dry run)" in captured.out
    assert captured.err == ""
    assert not (tmp_path / "missing").exists()
