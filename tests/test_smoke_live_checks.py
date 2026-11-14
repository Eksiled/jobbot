"""scripts/smoke_live_checks.py: чистые части — разбор лога, схема БД, отчёт, код возврата, класс B."""
import sqlite3
from types import SimpleNamespace

from core.config import NegationCfg
from scripts import smoke_live_checks as smoke

OLD_RUN = """\
2026-11-14 10:00:00 INFO    jobbot: LLM: deepseek (deepseek-chat): да
2026-11-14 10:00:05 ERROR   jobbot: старая ошибка
2026-11-14 10:00:06 INFO    jobbot: Jobbot запущен. Останов — Ctrl+C.
"""
NEW_RUN = """\
2026-11-15 01:22:25 INFO    jobbot: LLM: deepseek (deepseek-chat): да
2026-11-15 01:23:01 INFO    jobbot: [background] started tg_pull
2026-11-15 01:23:01 INFO    jobbot: [background] started habr
2026-11-15 01:23:02 INFO    jobbot: Jobbot запущен. Останов — Ctrl+C.
2026-11-15 01:23:03 INFO    jobbot: Catalog autoload: skipped_same
"""


def test_parse_log_takes_only_last_run():
    report = smoke.parse_log(OLD_RUN + NEW_RUN)
    assert report.found_start
    assert report.errors == []
    assert report.background_started == 2
    assert report.catalog_line == "Catalog autoload: skipped_same"


def test_parse_log_finds_errors_incomplete_and_traceback():
    text = NEW_RUN + (
        "2026-11-15 02:00:00 ERROR   jobbot: boom\n"
        "Traceback (most recent call last):\n"
        "2026-11-15 02:00:01 WARNING jobbot: [scoring_v2] профиль 'x' неполный — v2 для него выключен\n"
        "2026-11-15 02:00:02 WARNING jobbot: слово ERROR в тексте предупреждения\n")
    report = smoke.parse_log(text)
    assert len(report.errors) == 2
    assert len(report.incomplete) == 1


def test_parse_log_without_start_marker_uses_last_background_block():
    text = ("2026-11-15 01:00:00 ERROR   jobbot: давно\n"
            "2026-11-15 01:23:01 INFO    jobbot: [background] started tg_pull\n")
    report = smoke.parse_log(text)
    assert not report.found_start
    assert report.errors == [] and report.background_started == 1


def test_check_log_statuses(tmp_path):
    missing = smoke.check_log(tmp_path / "none.log")
    assert [r.status for r in missing] == [smoke.SKIP]
    path = tmp_path / "jobbot.log"
    path.write_text(NEW_RUN, encoding="utf-8")
    assert all(r.status == smoke.OK for r in smoke.check_log(path))
    path.write_text(NEW_RUN + "2026-11-15 02:00:00 ERROR   jobbot: boom\n", encoding="utf-8")
    assert [r.status for r in smoke.check_log(path)][0] == smoke.FAIL
    path.write_text("2026-11-15 01:23:02 INFO    jobbot: Jobbot запущен.\n", encoding="utf-8")
    assert any(r.status == smoke.FAIL and "[background]" in r.what for r in smoke.check_log(path))


def _db(tmp_path, columns=smoke.REQUIRED_ONBOARD_COLUMNS, with_index=True):
    path = tmp_path / "db.sqlite"
    conn = sqlite3.connect(path)
    cols = ", ".join(f"{name} TEXT" for name in ("username", "mode", "status", "was_member", *columns))
    conn.execute(f"CREATE TABLE channel_onboard ({cols})")
    conn.execute("CREATE INDEX ix_onboard_status_mode ON channel_onboard(status, mode)")
    if with_index:
        conn.execute("CREATE INDEX ix_onboard_starter_set ON channel_onboard(starter_set)")
    conn.execute("CREATE TABLE channel_catalog (username TEXT, status TEXT)")
    conn.commit()
    conn.close()
    return path


def test_schema_ok_and_missing(tmp_path):
    conn = smoke.open_ro(_db(tmp_path))
    assert all(r.status == smoke.OK for r in smoke.check_schema(conn))
    conn.close()
    old = tmp_path / "old"
    old.mkdir()
    conn = smoke.open_ro(_db(old, columns=("join_state", "starter_set"), with_index=False))
    results = smoke.check_schema(conn)
    conn.close()
    assert [r.status for r in results] == [smoke.FAIL, smoke.FAIL]
    assert "requested_at" in results[0].detail and "ix_onboard_starter_set" in results[1].detail


def test_open_ro_cannot_write(tmp_path):
    conn = smoke.open_ro(_db(tmp_path))
    try:
        conn.execute("INSERT INTO channel_catalog VALUES ('a', 'rejected')")
        raised = False
    except sqlite3.OperationalError:
        raised = True
    conn.close()
    assert raised


def test_rejected_not_queued(tmp_path):
    path = _db(tmp_path)
    conn = sqlite3.connect(path)
    conn.execute("INSERT INTO channel_catalog VALUES ('Bad', 'rejected')")
    conn.execute("INSERT INTO channel_onboard (username, mode, status) VALUES ('bad', 'pull', 'rejected')")
    conn.commit()
    conn.close()
    ro = smoke.open_ro(path)
    assert smoke.check_rejected_not_queued(ro).status == smoke.OK
    ro.close()
    conn = sqlite3.connect(path)
    conn.execute("INSERT INTO channel_onboard (username, mode, status) VALUES ('@BAD', 'pull', 'queued')")
    conn.commit()
    conn.close()
    ro = smoke.open_ro(path)
    result = smoke.check_rejected_not_queued(ro)
    ro.close()
    assert result.status == smoke.FAIL and "@bad" in result.detail


def test_cleanup_and_unlisten_invariants(tmp_path):
    path = _db(tmp_path)
    conn = sqlite3.connect(path)
    conn.executemany("INSERT INTO channel_onboard (username, mode, status, was_member) VALUES (?,?,?,?)", [
        ("a", "pull", "active", 0), ("b", "push", "active", 1), ("c", "push", "requested", 0)])
    conn.commit()
    conn.close()
    ro = smoke.open_ro(path)
    assert smoke.check_cleanup_and_unlisten(ro, ["legacy"]).status == smoke.OK
    ro.close()


def test_report_and_exit_code():
    results = [smoke.ok("лог", "a"), smoke.skip("отрицание", "b", "пропущено"), smoke.fail("БД", "c", "нет")]
    text = smoke.format_report(results)
    assert text.splitlines()[0] == "✅ лог — a"
    assert "⏭ отрицание — b — пропущено" in text
    assert "❌ БД — c — нет" in text
    assert "код возврата 1" in text.splitlines()[-1]
    assert smoke.exit_code(results) == 1
    assert smoke.exit_code(results[:2]) == 0
    assert smoke.exit_code([]) == 0
    assert '"exit_code": 1' in smoke.json_report(results)


def test_failing_check_is_a_fail_result_not_a_crash():
    def boom():
        raise ValueError("плохо")

    [result] = smoke.run_check("раздел", "что", boom)
    assert result.status == smoke.FAIL and "ValueError: плохо" in result.detail
    assert smoke.run_check("р", "ч", lambda: [smoke.ok("р", "ч")])[0].status == smoke.OK


def _install(role_exclude, stop_words=()):
    profile = SimpleNamespace(role_exclude=role_exclude)
    cfg = SimpleNamespace(tg_monitor=SimpleNamespace(filter=SimpleNamespace(
        negation=NegationCfg(), stop_words=list(stop_words))), hh=SimpleNamespace(stop_words=[]))
    return SimpleNamespace(cfg=cfg, profiles={"p": profile})


def test_negation_uses_profile_word_and_skips_without_words():
    [result] = smoke.check_negation(_install(["cold calling"]))
    assert result.status == smoke.OK and "cold calling" in result.what
    [result] = smoke.check_negation(_install([]))
    assert result.status == smoke.SKIP and "нет запрещающих слов" in result.detail


def test_stop_words_check():
    assert smoke.check_stop_words(_install([])).status == smoke.SKIP
    assert smoke.check_stop_words(_install([], ["#резюме", "вебинар"])).status == smoke.OK
