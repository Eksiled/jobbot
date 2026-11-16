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


def test_overrides_path_restored_and_not_touched(tmp_path):
    before = c.OVERRIDES_PATH
    smoke.check_177(make_install(tmp_path))
    assert before == c.OVERRIDES_PATH
