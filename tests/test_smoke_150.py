"""scripts/smoke_150.py и smoke_150_channels.py: смоук #150 на временных БД; реальную `data/` не читают и не пишут."""
from pathlib import Path

import pytest

from core import config as c
from scripts import smoke_150 as smoke
from scripts import smoke_150_channels as channels
from scripts import smoke_live_checks as live

ROOT = Path(__file__).resolve().parents[1]


def _profile():
    return c.Profile.model_validate(c._read_yaml(ROOT / "config" / "profile.example.yaml"))


def make_install(tmp_path):
    return live.Install(tmp_path, c.Config(), {"smk": _profile(), "smk2": _profile()})


def test_life_ctx_disables_real_resolve_delays(tmp_path):
    ctx = channels._life_ctx(make_install(tmp_path), object(), channels._LifeClient())
    assert ctx.app.cfg.tg_resolve.gap_seconds == [0, 0]


def _status(results, needle):
    found = [r for r in results if needle in r.what]
    assert len(found) == 1, [r.what for r in results]
    return found[0].status


def test_all_150_checks_pass_with_default_config(tmp_path):
    results = smoke.check_150(make_install(tmp_path), None)
    assert [r.line() for r in results if r.status == live.FAIL] == []
    skipped = [r.what for r in results if r.status == live.SKIP]
    assert len(skipped) == 1 and "стартовые каналы после анкеты" in skipped[0]   # без боевой БД копии нет
    assert len(results) == 18


def test_k7g_gate_runs_without_any_profile_style(tmp_path):
    results = smoke.check_150(make_install(tmp_path), None)
    assert not [r for r in results if r.status == live.FAIL]
    assert _status(results, "К7г: без манеры") == live.OK


def test_clean_install_without_profiles_is_not_a_failure(tmp_path):
    results = smoke.check_150(live.Install(tmp_path, c.Config(), {}), None)
    assert not [r for r in results if r.status == live.FAIL]


def test_check_150_without_install_is_skip():
    assert [r.status for r in smoke.check_150(None, None)] == [live.SKIP]


def test_paths_are_isolated_and_restored(tmp_path):
    sentinel = tmp_path / "real_data"
    sentinel.mkdir()
    saved = (c.EXTRA_CHANNELS_PATH, c.REMOVED_CHANNELS_PATH, c.OVERRIDES_PATH)
    c.EXTRA_CHANNELS_PATH = sentinel / "extra_channels.txt"
    c.REMOVED_CHANNELS_PATH = sentinel / "removed_channels.txt"
    c.OVERRIDES_PATH = sentinel / "overrides.yaml"
    guarded = (c.EXTRA_CHANNELS_PATH, c.REMOVED_CHANNELS_PATH, c.OVERRIDES_PATH)
    try:
        smoke.check_150(make_install(tmp_path), None)
        assert guarded == (c.EXTRA_CHANNELS_PATH, c.REMOVED_CHANNELS_PATH, c.OVERRIDES_PATH)
        assert list(sentinel.iterdir()) == []   # ничего не записано в «боевые» пути
    finally:
        c.EXTRA_CHANNELS_PATH, c.REMOVED_CHANNELS_PATH, c.OVERRIDES_PATH = saved


def test_isolated_paths_restore_on_error(tmp_path):
    saved = (c.EXTRA_CHANNELS_PATH, c.REMOVED_CHANNELS_PATH, c.OVERRIDES_PATH)
    with pytest.raises(RuntimeError), smoke.isolated_paths(tmp_path):
        assert tmp_path / "overrides.yaml" == c.OVERRIDES_PATH
        raise RuntimeError
    assert saved == (c.EXTRA_CHANNELS_PATH, c.REMOVED_CHANNELS_PATH, c.OVERRIDES_PATH)


# --- смоук умеет падать: ломаем одно правило бота — проверка краснеет ---

def test_k3_fails_when_reminder_ignores_the_clock(tmp_path, monkeypatch):
    from part_onboard import remind_state
    monkeypatch.setattr(remind_state, "due", lambda *args, **kwargs: True)
    assert smoke.check_k3_remind(make_install(tmp_path), tmp_path).status == live.FAIL


def test_k4_fails_when_autopilot_button_skips_shadow(tmp_path, monkeypatch):
    from core import settings_menu
    monkeypatch.setattr(settings_menu, "TG_AUTOPILOT_NEXT", {"off": "on", "shadow": "on", "on": "off"})
    assert smoke.check_k4_shadow(make_install(tmp_path), tmp_path).status == live.FAIL


def test_k2_fails_when_skip_is_never_allowed(tmp_path, monkeypatch):
    from part_onboard import form_state
    monkeypatch.setattr(form_state, "_skip_allowed", lambda draft, item: False)
    assert smoke.check_k2_bad_input(make_install(tmp_path), tmp_path).status == live.FAIL


def test_k7g_fails_when_gate_ignores_missing_manner(tmp_path, monkeypatch):
    from core import style_gate
    monkeypatch.setattr(style_gate, "style_missing", lambda ctx: False)
    assert smoke.check_k7g_gate(make_install(tmp_path), tmp_path).status == live.FAIL


def test_k8_fails_when_private_channels_are_selected(tmp_path, monkeypatch):
    from part_tg_monitor import channel_onboard
    monkeypatch.setattr(channel_onboard, "existing_channels", lambda entities, excluded=(): list(entities))
    assert channels.check_k8_cap_pause_summary(make_install(tmp_path), tmp_path).status == live.FAIL


def test_k2_single_and_clean_install_fails_when_operator_channels_are_assumed(tmp_path, monkeypatch):
    monkeypatch.setattr(c, "operator_defines_channels", lambda *args: True)
    assert smoke.check_k2_single_and_clean_install(make_install(tmp_path), tmp_path).status == live.FAIL


def test_k6_final_text_fails_without_grouping(tmp_path, monkeypatch):
    from part_tg_monitor import channel_onboard
    monkeypatch.setattr(channel_onboard, "_GAVE_UP_REASONS", {})
    assert channels.check_k6_final_text(make_install(tmp_path), tmp_path).status == live.FAIL


def test_k6_starter_set_skips_without_source_or_profiles(tmp_path):
    install = make_install(tmp_path)
    assert channels.check_k6_starter_set(install, None, tmp_path).status == live.SKIP
    empty = live.Install(tmp_path, c.Config(), {})
    assert channels.check_k6_starter_set(empty, object(), tmp_path).status == live.SKIP
