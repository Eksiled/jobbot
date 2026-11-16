"""scripts/smoke_177.py: смоук #177 на временных overrides; реальную `data/` не читает и не пишет."""
from core import config as c
from scripts import smoke_177 as smoke
from scripts import smoke_live_checks as live


def make_install(tmp_path):
    return live.Install(tmp_path, c.Config(), {})


def test_all_177_checks_pass_with_default_config(tmp_path):
    results = smoke.check_177(make_install(tmp_path))
    assert [r.line() for r in results if r.status == live.FAIL] == []
    assert len(results) == len(smoke.CHECKS) and all(r.status == live.OK for r in results)


def test_177_skipped_without_install():
    assert [r.status for r in smoke.check_177(None)] == [live.SKIP]


def test_live_files_are_not_written(tmp_path, monkeypatch):
    """«Боевые» файлы (пути в core.config) до и после смоука: те же имена, содержимое и mtime; пути возвращены."""
    live_dir = tmp_path / "live"
    live_dir.mkdir()
    names = {"overrides.yaml": "hh:\n  screen_enabled: false\n", "config.local.yaml": "x: 1\n",
             "extra_channels.txt": "@a\n", "removed_channels.txt": "@b\n"}
    for name, text in names.items():
        (live_dir / name).write_text(text, encoding="utf-8")
    paths = {"OVERRIDES_PATH": live_dir / "overrides.yaml", "CONFIG_LOCAL_PATH": live_dir / "config.local.yaml",
             "EXTRA_CHANNELS_PATH": live_dir / "extra_channels.txt",
             "REMOVED_CHANNELS_PATH": live_dir / "removed_channels.txt"}
    for attr, path in paths.items():
        monkeypatch.setattr(c, attr, path)

    def snapshot():
        return {p.name: (p.read_bytes(), p.stat().st_mtime_ns) for p in sorted(live_dir.iterdir())}

    before = snapshot()
    results = smoke.check_177(make_install(tmp_path / "install"))
    assert [r.line() for r in results if r.status == live.FAIL] == []
    assert snapshot() == before
    assert {attr: getattr(c, attr) for attr in paths} == paths
