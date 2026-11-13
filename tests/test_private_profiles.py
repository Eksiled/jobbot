import logging
import os
from pathlib import Path

import pytest
import yaml

import core.config as config
from core.cv_store import plan_profile_archive
from core.scoring_v2 import validate_scoring_v2
from part_onboard import _binding


def test_missing_profile_starts_empty_and_warns(tmp_path, monkeypatch, caplog):
    settings_cls = config.Settings
    monkeypatch.setattr(config, "Settings", lambda: settings_cls.model_construct())
    monkeypatch.setattr(config, "OVERRIDES_PATH", tmp_path / "overrides.yaml")
    monkeypatch.setattr(config, "EXTRA_CHANNELS_PATH", tmp_path / "extra.txt")
    monkeypatch.setattr(config, "REMOVED_CHANNELS_PATH", tmp_path / "removed.txt")
    config_file = tmp_path / "config.yaml"
    config_file.write_text("resumes: []\n", encoding="utf-8")
    (tmp_path / "profile.example.yaml").write_text("name: Иван Примеров\n", encoding="utf-8")
    with caplog.at_level(logging.WARNING, logger="core.config"):
        app = config.load_app(config_file, tmp_path / "missing.yaml",
                              tmp_path / "config.local.yaml", tmp_path / "profile.local.yaml")
    assert app.profile == config.Profile()
    assert not app.profiles
    assert "profile.example.yaml" in caplog.text


def test_legacy_profile_loads_and_warns(tmp_path, monkeypatch, caplog):
    settings_cls = config.Settings
    monkeypatch.setattr(config, "Settings", lambda: settings_cls.model_construct())
    monkeypatch.setattr(config, "OVERRIDES_PATH", tmp_path / "overrides.yaml")
    monkeypatch.setattr(config, "EXTRA_CHANNELS_PATH", tmp_path / "extra.txt")
    monkeypatch.setattr(config, "REMOVED_CHANNELS_PATH", tmp_path / "removed.txt")
    config_file = tmp_path / "config.yaml"
    config_file.write_text("resumes: []\n", encoding="utf-8")
    legacy = tmp_path / "profile.yaml"
    legacy.write_text("name: Legacy Candidate\n", encoding="utf-8")
    monkeypatch.setattr(config, "PROFILE_PATH", legacy)
    with caplog.at_level(logging.WARNING, logger="core.config"):
        app = config.load_app(config_file, config_local_path=tmp_path / "config.local.yaml",
                              profile_local_path=tmp_path / "profile.local.yaml")
    assert app.profile.name == "Legacy Candidate"
    assert any(record.levelno == logging.WARNING and str(legacy) in record.message
               and "profile.local.yaml" in record.message
               and "profile.<key>.local.yaml" in record.message
               and "resumes" in record.message for record in caplog.records)


def test_explicit_profile_loads_without_legacy_warning(tmp_path, monkeypatch, caplog):
    settings_cls = config.Settings
    monkeypatch.setattr(config, "Settings", lambda: settings_cls.model_construct())
    monkeypatch.setattr(config, "OVERRIDES_PATH", tmp_path / "overrides.yaml")
    monkeypatch.setattr(config, "EXTRA_CHANNELS_PATH", tmp_path / "extra.txt")
    monkeypatch.setattr(config, "REMOVED_CHANNELS_PATH", tmp_path / "removed.txt")
    config_file = tmp_path / "config.yaml"
    config_file.write_text("resumes: []\n", encoding="utf-8")
    profile = tmp_path / "profile.yaml"
    profile.write_text("name: Explicit Candidate\n", encoding="utf-8")
    with caplog.at_level(logging.WARNING, logger="core.config"):
        app = config.load_app(config_file, profile, tmp_path / "config.local.yaml",
                              tmp_path / "profile.local.yaml")
    assert app.profile.name == "Explicit Candidate"
    assert not any("Устаревший профиль" in record.message for record in caplog.records)


def test_local_profiles_validate_scoring():
    paths = sorted((Path(__file__).resolve().parents[1] / "config").glob("profile*.local.yaml"))
    if not paths or "CI" in os.environ:
        pytest.skip("no local profiles")
    main = next((path for path in paths if path.name == "profile.local.yaml"), paths[0])
    profiles = {}
    for path in [main, *(path for path in paths if path != main)]:
        try:
            profiles[path.name] = config.Profile.model_validate(
                yaml.safe_load(path.read_text(encoding="utf-8"))
            )
        except Exception:
            pytest.fail(f"Invalid profile: {path.name}", pytrace=False)
    errors = validate_scoring_v2(config.Config(), profiles)
    if any(not error.startswith("неполный профиль, не заполнено:") for error in errors):
        pytest.fail(f"Invalid scoring in profiles: {', '.join(profiles)}", pytrace=False)


def test_example_profile_is_fictional_and_valid():
    path = Path(__file__).resolve().parents[1] / "config/profile.example.yaml"
    profile = config.Profile.model_validate(yaml.safe_load(path.read_text(encoding="utf-8")))
    assert profile.name == "Иван Примеров"
    assert profile.contacts["email"].endswith("@example.com")
    assert profile.contacts["telegram"] == "@example_candidate"
    assert profile.scoring["adjacent_roles"]


def test_per_resume_profile_is_not_single_mode(tmp_path):
    binding = _binding("lead", {}, [], "")
    assert binding.profile == "config/profile.lead.local.yaml"
    path = tmp_path / binding.profile
    path.parent.mkdir()
    path.write_text("name: Example\n", encoding="utf-8")
    assert not config.is_single_mode(tmp_path)


def test_archive_per_resume_local_profile(tmp_path):
    path = tmp_path / "config/profile.lead.local.yaml"
    path.parent.mkdir()
    path.write_text("name: Example\n", encoding="utf-8")
    archive, moves, _ = plan_profile_archive(tmp_path, "lead", str(path.relative_to(tmp_path)), [])
    assert (path, archive / path.name) in moves
