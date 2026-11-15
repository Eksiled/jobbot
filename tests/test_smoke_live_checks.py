"""scripts/smoke_live_checks.py: чистые части — разбор лога, схема БД, отчёт, код возврата, класс B."""
import sqlite3
from pathlib import Path
from types import SimpleNamespace

from core.config import NegationCfg
from scripts import smoke_live_checks as smoke

ROOT = Path(__file__).resolve().parents[1]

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
    assert report.boundary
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


def test_parse_log_without_reliable_boundary_is_skip(tmp_path):
    # нет строки старта
    assert not smoke.parse_log("2026-11-15 01:23:01 INFO    jobbot: [background] started tg_pull\n").boundary
    # перед стартом нет «LLM:» (обрезанный лог): упёрлись в прежний прогон
    cut = ("2026-11-14 10:00:06 INFO    jobbot: Jobbot запущен.\n"
           "2026-11-14 10:00:07 ERROR   jobbot: старая\n"
           "2026-11-15 01:23:01 INFO    jobbot: [background] started habr\n"
           "2026-11-15 01:23:02 INFO    jobbot: Jobbot запущен.\n")
    assert not smoke.parse_log(cut).boundary
    path = tmp_path / "jobbot.log"
    path.write_text(cut, encoding="utf-8")
    assert [r.status for r in smoke.check_log(path)] == [smoke.SKIP]


def test_check_log_statuses(tmp_path):
    missing = smoke.check_log(tmp_path / "none.log")
    assert [r.status for r in missing] == [smoke.SKIP]
    path = tmp_path / "jobbot.log"
    path.write_text(NEW_RUN, encoding="utf-8")
    assert all(r.status == smoke.OK for r in smoke.check_log(path))
    path.write_text(NEW_RUN + "2026-11-15 02:00:00 ERROR   jobbot: boom\n", encoding="utf-8")
    assert [r.status for r in smoke.check_log(path)][0] == smoke.FAIL
    path.write_text("2026-11-15 01:22:25 INFO    jobbot: LLM: x\n"
                    "2026-11-15 01:23:02 INFO    jobbot: Jobbot запущен.\n", encoding="utf-8")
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
    conn = sqlite3.connect(path)
    conn.execute("UPDATE channel_onboard SET status='requested' WHERE username='@BAD'")
    conn.commit()
    conn.close()
    ro = smoke.open_ro(path)
    assert smoke.check_rejected_not_queued(ro).status == smoke.OK    # заявка — не очередь онборда
    ro.close()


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
    [result] = smoke.check_negation(_install(["cold calling", "холодн"]))
    assert result.status == smoke.OK and "холодн" in result.what       # многословные пропускаются
    [result] = smoke.check_negation(_install(["cold calling"]))
    assert result.status == smoke.SKIP and "однословных" in result.detail
    [result] = smoke.check_negation(_install([]))
    assert result.status == smoke.SKIP and "нет запрещающих слов" in result.detail


def test_stop_words_check():
    assert smoke.check_stop_words(_install([])).status == smoke.SKIP
    assert smoke.check_stop_words(_install([], ["#резюме", "вебинар"])).status == smoke.OK


def _real_install(profiles=None):
    from core.config import Config
    return SimpleNamespace(root=ROOT, cfg=Config(), profiles=profiles or {})


def test_languages_check_on_default_config():
    results = smoke.check_languages(_real_install())
    assert [r.status for r in results] == [smoke.OK] * 4


def test_languages_skip_when_level_word_removed():
    install = _real_install()
    install.cfg.onboard_form.language_level_words = {"basic": "A1"}
    results = smoke.check_languages(install)
    assert results[0].status == smoke.SKIP and results[1].status == smoke.OK


def test_countries_check_on_default_config():
    results = smoke.check_countries(_real_install())
    assert [r.status for r in results if r.what != "регион HH для страны"] == [smoke.OK] * 5
    hh = next(r for r in results if r.what == "регион HH для страны")
    assert hh.status == smoke.SKIP


def test_countries_limit_comes_from_form_field(monkeypatch):
    import dataclasses

    import core.onboard_form as form
    original = form.field_by_key("relocation_ready")
    monkeypatch.setattr(form, "field_by_key", lambda key: dataclasses.replace(original, list_limit=3))
    results = smoke.check_countries(_real_install())
    assert any(r.what == "4 стран → отказ по лимиту" and r.status == smoke.OK for r in results)


def test_letter_tone_neutral_without_approved_tone():
    profile = SimpleNamespace(style=None)
    results = smoke.check_letter_tone(_real_install({"p": profile}))
    assert [r.status for r in results] == [smoke.OK, smoke.OK]
    assert "neutral" in results[1].detail


def test_load_install_reads_root_without_writing(tmp_path):
    (tmp_path / "config").mkdir()
    (tmp_path / "data").mkdir()
    (tmp_path / "config" / "config.yaml").write_text((ROOT / "config" / "config.yaml").read_text(encoding="utf-8"),
                                                     encoding="utf-8")
    install = smoke.load_install(tmp_path)
    assert install.profiles == {} and install.root == tmp_path
    assert smoke.check_profiles(install)[0].status == smoke.SKIP
    assert sorted(p.name for p in (tmp_path / "data").iterdir()) == []


def test_backup_judge_nonzero_is_fail():
    assert smoke.judge_backup_output(1, "", "boom").status == smoke.FAIL


def test_backup_judge_failed_in_output_with_zero_code_is_fail():
    result = smoke.judge_backup_output(0, "WARNING: backup rotation failed (exit 2)", "")
    assert result.status == smoke.FAIL


def test_backup_judge_normal_plan_is_ok():
    result = smoke.judge_backup_output(0, "rotation: daily kept 0, manual kept 0, deleted 0 (dry run)", "")
    assert result.status == smoke.OK


def test_decode_console_utf8_and_oem():
    assert smoke.decode_console("Привет".encode()) == "Привет"
    assert smoke.decode_console(None) == ""
    assert isinstance(smoke.decode_console("Привет".encode("cp866")), str)  # OEM-ветка не падает


_INCOMPLETE_LINE = "2026-11-15 01:22:30 WARNING jobbot: [scoring_v2] профиль 'x' неполный — v2 для него выключен\n"


def test_incomplete_before_first_complete_profile_is_not_fail(tmp_path):
    # фон ещё ждёт первую анкету: строка «неполный» — не сбой
    waiting = ("2026-11-15 01:22:25 INFO    jobbot: LLM: deepseek (deepseek-chat): да\n" + _INCOMPLETE_LINE
               + "2026-11-15 01:23:02 INFO    jobbot: Jobbot запущен.\n")
    assert smoke.parse_log(waiting).incomplete == []
    # профиль заполнили: строки ДО границы не считаются, ПОСЛЕ границы — считаются
    ready = ("2026-11-15 01:22:25 INFO    jobbot: LLM: deepseek (deepseek-chat): да\n" + _INCOMPLETE_LINE
             + "2026-11-15 01:23:01 INFO    jobbot: [background] first complete profile — starting 2 deferred tasks\n"
             "2026-11-15 01:23:01 INFO    jobbot: [background] started habr\n"
             "2026-11-15 01:23:02 INFO    jobbot: Jobbot запущен.\n")
    assert smoke.parse_log(ready).incomplete == []
    assert len(smoke.parse_log(ready + _INCOMPLETE_LINE).incomplete) == 1
    # без границы, но фон работает — неполный профиль по-прежнему ❌
    running = NEW_RUN.replace("INFO    jobbot: Catalog", _INCOMPLETE_LINE.strip() + "\n2026-11-15 01:23:03 INFO    jobbot: Catalog")
    assert len(smoke.parse_log(running).incomplete) == 1


def test_no_background_tasks_skip_only_while_waiting_for_first_profile(tmp_path):
    path = tmp_path / "jobbot.log"
    path.write_text("2026-11-15 01:22:25 INFO    jobbot: LLM: x\n"
                    "2026-11-15 01:23:02 INFO    jobbot: Jobbot запущен.\n", encoding="utf-8")

    def bg(profile_complete):
        return next(r for r in smoke.check_log(path, profile_complete) if "[background]" in r.what)

    assert bg(False).status == smoke.SKIP and "анкет" in bg(False).detail   # чистая установка
    assert bg(True).status == smoke.FAIL                                      # профиль есть, фона нет — сбой
    assert bg(None).status == smoke.FAIL                                      # установка не прочитана
    path.write_text(path.read_text(encoding="utf-8").replace(
        "Jobbot запущен.", "[background] first complete profile — starting 0 deferred tasks\n"
        "2026-11-15 01:23:03 INFO    jobbot: Jobbot запущен."), encoding="utf-8")
    assert bg(False).status == smoke.FAIL                                     # маркер готовности есть, задач нет


def test_profile_complete_detection():
    from core.config import Profile

    assert smoke._profile_complete(None) is None
    assert smoke._profile_complete(smoke.Install(ROOT, None, {})) is False
    assert smoke._profile_complete(smoke.Install(ROOT, None, {"x": Profile()})) is False


# --------------------------- #164: смоук на копии БД ---------------------------

def _data_snapshot():
    import hashlib
    data = ROOT / "data"
    if not data.exists():
        return {}
    return {str(p.relative_to(data)): hashlib.sha256(p.read_bytes()).hexdigest()
            for p in sorted(data.rglob("*")) if p.is_file() and "backups" not in p.parts
            and p.suffix not in (".sqlite", ".session", ".log") and "-wal" not in p.name and "-shm" not in p.name}


def _source_db(tmp_path):
    from core.db import DB
    path = tmp_path / "src.sqlite"
    db = DB(path)
    db.onboard_enqueue([("realrow", "push", 1)])
    db.close()
    return path


def test_check_164_passes_and_never_touches_source(tmp_path):
    import hashlib

    import core.config as config
    from core.config import Config

    src_path = _source_db(tmp_path)
    before = hashlib.sha256(src_path.read_bytes()).hexdigest()
    paths_before = (config.EXTRA_CHANNELS_PATH, config.REMOVED_CHANNELS_PATH)
    data_before = _data_snapshot()
    install = smoke.Install(tmp_path, Config(), {})
    conn = smoke.open_ro(src_path)
    try:
        results = smoke.check_164(install, conn)
    finally:
        conn.close()
    assert [r.status for r in results] == [smoke.OK] * 6, [r.line() for r in results]
    assert hashlib.sha256(src_path.read_bytes()).hexdigest() == before   # исходная БД не тронута
    assert paths_before == (config.EXTRA_CHANNELS_PATH, config.REMOVED_CHANNELS_PATH)   # пути возвращены
    assert not (tmp_path / "data").exists()
    assert data_before == _data_snapshot()   # data/ репозитория не менялась (содержимое, не только имена)


def test_check_164_uses_configured_wait_days(tmp_path):
    from core.config import Config

    cfg = Config()
    cfg.onboard.request_wait_days = 3
    conn = smoke.open_ro(_source_db(tmp_path))
    try:
        results = smoke.check_164(smoke.Install(tmp_path, cfg, {}), conn)
    finally:
        conn.close()
    assert any("request_wait_days=3" in r.what for r in results)
    assert all(r.status == smoke.OK for r in results), [r.line() for r in results]


def test_check_164_skips_without_install_or_db(tmp_path):
    from core.config import Config

    assert [r.status for r in smoke.check_164(None, None)] == [smoke.SKIP]
    assert [r.status for r in smoke.check_164(smoke.Install(tmp_path, Config(), {}), None)] == [smoke.SKIP]


def test_copy_db_to_temp_is_independent_copy(tmp_path):
    src_path = _source_db(tmp_path)
    conn = smoke.open_ro(src_path)
    dest_dir = tmp_path / "copy"
    dest_dir.mkdir()
    try:
        copy = smoke.copy_db_to_temp(conn, dest_dir)
    finally:
        conn.close()
    assert copy.parent == dest_dir
    copied = sqlite3.connect(copy)
    assert copied.execute("SELECT username FROM channel_onboard").fetchall() == [("realrow",)]
    copied.execute("DELETE FROM channel_onboard")
    copied.commit()
    copied.close()
    assert sqlite3.connect(src_path).execute("SELECT COUNT(*) FROM channel_onboard").fetchone()[0] == 1


def test_copy_db_with_retry_locked_gives_skip_not_fail(tmp_path):
    class Locked:
        def backup(self, target):
            raise sqlite3.OperationalError("database is locked")

    pauses = []
    copy, reason = smoke.copy_db_with_retry(Locked(), tmp_path, attempts=3, pause=0.5, sleep=pauses.append)
    assert copy is None and "locked" in reason
    assert pauses == [0.5, 0.5]    # паузы между попытками, не после последней

    class Other:
        def backup(self, target):
            raise sqlite3.OperationalError("disk I/O error")

    import pytest
    with pytest.raises(sqlite3.OperationalError):
        smoke.copy_db_with_retry(Other(), tmp_path, sleep=pauses.append)


def test_copy_db_with_retry_recovers_after_transient_lock(tmp_path):
    src_path = _source_db(tmp_path)
    real = smoke.open_ro(src_path)
    calls = []

    class Flaky:
        def backup(self, target):
            calls.append(1)
            if len(calls) == 1:
                raise sqlite3.OperationalError("database is busy")
            real.backup(target)

    try:
        copy, reason = smoke.copy_db_with_retry(Flaky(), tmp_path, sleep=lambda _: None)
    finally:
        real.close()
    assert copy is not None and copy.exists() and reason == ""


def test_check_164_locked_source_is_skip(tmp_path, monkeypatch):
    from core.config import Config

    monkeypatch.setattr(smoke, "copy_db_with_retry", lambda src, dest: (None, "database is locked"))
    results = smoke.check_164(smoke.Install(tmp_path, Config(), {}), object())
    assert [r.status for r in results] == [smoke.SKIP] and "locked" in results[0].detail


def test_smoke164_restores_config_paths_when_constructor_fails(tmp_path, monkeypatch):
    import pytest

    import core.config as config
    from core.config import Config

    before = (config.EXTRA_CHANNELS_PATH, config.REMOVED_CHANNELS_PATH)
    broken = tmp_path / "broken.sqlite"
    broken.write_bytes(b"not a sqlite database" * 100)
    with pytest.raises(Exception):  # noqa: B017, PT011 — любая ошибка открытия БД
        smoke._Smoke164(smoke.Install(tmp_path, Config(), {}), broken, tmp_path)
    assert before == (config.EXTRA_CHANNELS_PATH, config.REMOVED_CHANNELS_PATH)
