import yaml

import core.config as config


def write_yaml(path, data):
    path.write_text(yaml.safe_dump(data), encoding="utf-8")


def test_local_config_merge_and_override_priority(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "OVERRIDES_PATH", tmp_path / "overrides.yaml")
    monkeypatch.setattr(config, "EXTRA_CHANNELS_PATH", tmp_path / "extra.txt")
    monkeypatch.setattr(config, "REMOVED_CHANNELS_PATH", tmp_path / "removed.txt")
    base = tmp_path / "config.yaml"
    local = tmp_path / "config.local.yaml"
    write_yaml(base, {"tg_monitor": {"channels": ["base", "other"], "filter": {"keywords": ["base"], "require_remote": True}}, "hh": {"daily_limit": 10}})
    write_yaml(local, {"tg_monitor": {"channels": ["local"], "filter": {"keywords": ["local"]}}, "hh": {"daily_limit": 20}})
    write_yaml(config.OVERRIDES_PATH, {"hh": {"daily_limit": 30}})

    app = config.load_app(base, tmp_path / "profile.yaml", local, tmp_path / "profile.local.yaml")

    assert app.cfg.tg_monitor.channels == ["local"]
    assert app.cfg.tg_monitor.filter.keywords == ["local"]
    assert app.cfg.tg_monitor.filter.require_remote is True
    assert app.cfg.hh.daily_limit == 30


def test_local_profile_replaces_base_and_missing_locals_preserve_behavior(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "OVERRIDES_PATH", tmp_path / "overrides.yaml")
    monkeypatch.setattr(config, "EXTRA_CHANNELS_PATH", tmp_path / "extra.txt")
    monkeypatch.setattr(config, "REMOVED_CHANNELS_PATH", tmp_path / "removed.txt")
    base = tmp_path / "config.yaml"
    profile = tmp_path / "profile.yaml"
    local_profile = tmp_path / "profile.local.yaml"
    write_yaml(base, {"hh": {"daily_limit": 11}})
    write_yaml(profile, {"name": "base", "summary": "base summary"})
    write_yaml(local_profile, {"name": "local"})
    args = (base, profile, tmp_path / "missing.local.yaml", local_profile)

    app = config.load_app(*args)
    assert (app.profile.name, app.profile.summary, app.cfg.hh.daily_limit) == ("local", "", 11)
    local_profile.unlink()
    app = config.load_app(*args)
    assert (app.profile.name, app.profile.summary, app.cfg.hh.daily_limit) == ("base", "base summary", 11)


def test_local_profile_overrides_resumes_else_resumes_used(tmp_path, monkeypatch):
    # profile.local.yaml АВТОРИТЕТЕН: перекрывает resumes из config.yaml (анти-футган для
    # второго оператора, забывшего resumes: []). Без local — используются resumes-биндинги.
    monkeypatch.setattr(config, "PROJECT_ROOT", tmp_path)
    monkeypatch.setattr(config, "OVERRIDES_PATH", tmp_path / "overrides.yaml")
    monkeypatch.setattr(config, "EXTRA_CHANNELS_PATH", tmp_path / "extra.txt")
    monkeypatch.setattr(config, "REMOVED_CHANNELS_PATH", tmp_path / "removed.txt")
    base = tmp_path / "config.yaml"
    write_yaml(base, {"resumes": [{"key": "one", "title": "One", "profile": "bound.yaml"}]})
    write_yaml(tmp_path / "bound.yaml", {"name": "bound"})
    local_profile = tmp_path / "profile.local.yaml"
    write_yaml(local_profile, {"name": "local"})
    args = (base, tmp_path / "profile.yaml", tmp_path / "config.local.yaml", local_profile)
    # profile.local присутствует → перекрывает resumes, profiles пуст
    app = config.load_app(*args)
    assert app.profile.name == "local"
    assert app.profiles == {}
    # profile.local отсутствует → используются resumes-биндинги
    local_profile.unlink()
    app = config.load_app(*args)
    assert app.profile.name == "bound"
    assert app.profiles["one"].name == "bound"
