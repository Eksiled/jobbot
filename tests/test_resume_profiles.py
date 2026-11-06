import pytest
import yaml

import core.config as config


@pytest.fixture
def paths(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "PROJECT_ROOT", tmp_path)
    monkeypatch.setattr(config, "OVERRIDES_PATH", tmp_path / "overrides.yaml")
    monkeypatch.setattr(config, "EXTRA_CHANNELS_PATH", tmp_path / "extra_channels.txt")
    monkeypatch.setattr(config, "REMOVED_CHANNELS_PATH", tmp_path / "removed_channels.txt")
    settings = config.Settings(_env_file=None)
    monkeypatch.setattr(config, "Settings", lambda: settings)
    return tmp_path


def _write_yaml(path, data):
    path.write_text(yaml.safe_dump(data, allow_unicode=True), encoding="utf-8")


def test_load_two_resumes_and_legacy_default(paths):
    _write_yaml(paths / "lead.yaml", {"name": "Lead"})
    _write_yaml(paths / "project.yaml", {"name": "Project"})
    config_path = paths / "config.yaml"
    _write_yaml(config_path, {"resumes": [
        {"key": "lead", "title": "Лид", "profile": "lead.yaml"},
        {"key": "project", "title": "Проект", "profile": "project.yaml",
         "hh_title": "Project manager/HR-tech", "hh_id": "123", "cv_path": "cv/project.pdf"},
    ]})

    app = config.load_app(config_path=config_path, profile_path=paths / "unused.yaml")

    assert app.profile_for("lead").name == "Lead"
    assert app.profile_for("project").name == "Project"
    assert app.profile_for("project") != app.profile_for("lead")
    assert app.profile_for(None) == app.profile == app.profile_for("lead")
    assert app.profile_for("unknown") == app.profile
    assert app.cfg.resumes[1].hh_id == "123"
    assert app.cfg.resumes[1].cv_path == "cv/project.pdf"
    assert app.cfg.resumes[0].cv_path == ""


@pytest.mark.parametrize("raw", [{}, {"resumes": []}])
def test_empty_resumes_preserves_legacy_profile(paths, raw):
    config_path = paths / "config.yaml"
    profile_path = paths / "profile.yaml"
    _write_yaml(config_path, raw)
    _write_yaml(profile_path, {"name": "Legacy"})

    app = config.load_app(config_path=config_path, profile_path=profile_path)

    assert app.profiles == {}
    assert app.profile.name == "Legacy"
    assert app.profile_for(None) == app.profile_for("unknown") == app.profile


def test_missing_bound_profile_is_an_error(paths):
    config_path = paths / "config.yaml"
    _write_yaml(config_path, {"resumes": [
        {"key": "project", "title": "Проект", "profile": "missing.yaml"},
    ]})
    with pytest.raises(FileNotFoundError, match="project.*missing.yaml"):
        config.load_app(config_path=config_path)


def test_duplicate_resume_keys_are_rejected(paths):
    _write_yaml(paths / "lead.yaml", {"name": "Lead"})
    config_path = paths / "config.yaml"
    _write_yaml(config_path, {"resumes": [
        {"key": "lead", "title": "Первый", "profile": "lead.yaml"},
        {"key": "lead", "title": "Второй", "profile": "lead.yaml"},
    ]})
    with pytest.raises(ValueError, match="lead"):
        config.load_app(config_path=config_path)
