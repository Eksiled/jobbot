import yaml

import core.config as config


def isolate_runtime_files(tmp_path, monkeypatch):
    settings = config.Settings.model_construct()
    monkeypatch.setattr(config, "Settings", lambda: settings)
    monkeypatch.setattr(config, "OVERRIDES_PATH", tmp_path / "overrides.yaml")
    monkeypatch.setattr(config, "EXTRA_CHANNELS_PATH", tmp_path / "extra_channels.txt")
    monkeypatch.setattr(config, "REMOVED_CHANNELS_PATH", tmp_path / "removed_channels.txt")


def test_load_app_defaults_to_config_directory(tmp_path, monkeypatch):
    assert config.CONFIG_DIR == config.PROJECT_ROOT / "config"
    assert config.CONFIG_PATH == config.CONFIG_DIR / "config.yaml"
    assert config.PROFILE_PATH == config.CONFIG_DIR / "profile.yaml"
    assert config.PROFILE_LOCAL_PATH == config.CONFIG_DIR / "profile.local.yaml"
    assert config.CONFIG_LOCAL_PATH == config.CONFIG_DIR / "config.local.yaml"
    isolate_runtime_files(tmp_path, monkeypatch)
    paths = []

    def record_read(path):
        paths.append(path)
        return {}

    monkeypatch.setattr(config, "_read_yaml", record_read)
    config.load_app(config_local_path=tmp_path / "config.local.yaml",
                    profile_local_path=tmp_path / "profile.local.yaml")

    assert paths[0] == config.CONFIG_PATH


def test_load_app_resolves_resume_profiles(tmp_path, monkeypatch):
    isolate_runtime_files(tmp_path, monkeypatch)
    monkeypatch.setattr(config, "PROJECT_ROOT", tmp_path)
    bindings = [
        {"key": "one", "title": "One", "profile": "one.yaml"},
        {"key": "two", "title": "Two", "profile": "two.yaml"},
    ]
    tmp_cfg = tmp_path / "config.yaml"
    tmp_cfg.write_text(yaml.safe_dump({"resumes": bindings}), encoding="utf-8")
    for binding in bindings:
        (tmp_path / binding["profile"]).write_text(
            yaml.safe_dump({"name": binding["title"]}), encoding="utf-8")

    app = config.load_app(config_path=tmp_cfg, profile_path=tmp_path / "profile.yaml",
                          config_local_path=tmp_path / "config.local.yaml",
                          profile_local_path=tmp_path / "profile.local.yaml")

    assert set(app.profiles) == {"one", "two"}
    assert all(app.profiles[binding["key"]].name == binding["title"] for binding in bindings)
