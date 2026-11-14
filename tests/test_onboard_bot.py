import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
import yaml

import part_onboard as module


def test_direction_menu_writes_and_reloads(tmp_path, monkeypatch):
    from core.config import Profile

    path = tmp_path / 'profile.yaml'
    path.write_text('headline: Recruiter\n', encoding='utf-8')
    binding = SimpleNamespace(key='x', profile='profile.yaml')
    app = SimpleNamespace(root=tmp_path, cfg=SimpleNamespace(resumes=[binding]),
                          profiles={'x': Profile(headline='Recruiter')})
    ctx = SimpleNamespace(app=app, notifier=SimpleNamespace(owner_id=1))
    cb = SimpleNamespace(answer=AsyncMock(), message=SimpleNamespace(edit_text=AsyncMock()))
    monkeypatch.setattr(module, '_profile_allowed', lambda *args: True)
    def reload(app, textgen=None):
        app.profiles['x'] = Profile.model_validate(yaml.safe_load(path.read_text(encoding='utf-8')))
        return True
    monkeypatch.setattr(module, 'reload_profiles', reload)
    asyncio.run(module.profile_menu(ctx, cb, 'profdir:x:product'))
    assert yaml.safe_load(path.read_text(encoding='utf-8'))['direction'] == 'product'
    assert app.profiles['x'].direction == 'product'
    assert 'Продукт' in cb.message.edit_text.await_args.args[0]


@pytest.mark.parametrize('change', [{'headline': 'New'}, {'direction': 'product'}])
def test_profile_update_rolls_back_on_reload_failure(tmp_path, monkeypatch, change):
    path = tmp_path / 'profile.yaml'
    original = 'headline: Recruiter\n'
    path.write_text(original, encoding='utf-8')
    ctx = SimpleNamespace(app=SimpleNamespace(root=tmp_path))
    binding = SimpleNamespace(profile='profile.yaml')
    monkeypatch.setattr(module, 'reload_profiles', lambda app, textgen=None: False)
    with pytest.raises(module._InvalidProfileChange):
        module._update_profile_yaml(ctx, binding, change)
    assert path.read_text(encoding='utf-8') == original
