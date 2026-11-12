import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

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


def test_direction_labels_in_summary():
    from core.direction import direction_label

    assert direction_label('unknown') == 'unknown'
    assert 'Направление: Продукт / проекты' in module.summary_text({'profile': {'direction': 'product'}})
    assert 'Направление: auto-code' in module.summary_text({'profile': {'direction': 'auto-code'}})


@pytest.mark.parametrize('contacts', [None, {}, [], 'scalar'])
def test_add_profile_ignores_invalid_base_contacts(tmp_path, monkeypatch, contacts):
    async def run():
        config_dir = tmp_path / 'config'
        config_dir.mkdir()
        binding = SimpleNamespace(key='new', profile='config/profile.new.yaml')
        cfg = SimpleNamespace(resumes=[])
        ctx = SimpleNamespace(notifier=SimpleNamespace(owner_id=123),
                              app=SimpleNamespace(root=tmp_path, cfg=cfg,
                                                  profile=SimpleNamespace(contacts=contacts)))
        cb = SimpleNamespace(data='profile:apply', answer=AsyncMock(),
                             message=SimpleNamespace(message_id=42, edit_text=AsyncMock()))
        monkeypatch.setattr(module, '_profile_allowed', lambda *args: True)
        monkeypatch.setattr(module, '_binding', lambda *args: binding)
        monkeypatch.setattr(module, '_save_resumes', lambda *args: None)
        monkeypatch.setitem(module._profile_flow, 123, {
            'step': 'review', 'review_id': 42, 'key': 'new', 'data': {},
            'roles': [], 'hh_title': '', 'cv_name': 'cv.txt', 'cv_bytes': b'cv',
        })
        await module._profile_callback(ctx, cb)
        profile = yaml.safe_load((config_dir / 'profile.new.yaml').read_text(encoding='utf-8'))
        assert profile['contacts'] == {}

    asyncio.run(run())


def test_add_profile_reads_base_contacts(tmp_path, monkeypatch):
    async def run():
        config_dir = tmp_path / 'config'
        config_dir.mkdir()
        binding = SimpleNamespace(key='new', profile='config/profile.new.yaml')
        cfg = SimpleNamespace(resumes=[])
        ctx = SimpleNamespace(notifier=SimpleNamespace(owner_id=123),
                              app=SimpleNamespace(root=tmp_path, cfg=cfg,
                                                  profile=SimpleNamespace(contacts={
                                                      'telegram': '@base', 'email': 'base@example.com'})))
        cb = SimpleNamespace(data='profile:apply', answer=AsyncMock(),
                             message=SimpleNamespace(message_id=42, edit_text=AsyncMock()))
        monkeypatch.setattr(module, '_profile_allowed', lambda *args: True)
        monkeypatch.setattr(module, '_binding', lambda *args: binding)
        monkeypatch.setattr(module, '_save_resumes', lambda *args: None)
        monkeypatch.setitem(module._profile_flow, 123, {
            'step': 'review', 'review_id': 42, 'key': 'new', 'data': {},
            'roles': [], 'hh_title': '', 'cv_name': 'cv.txt', 'cv_bytes': b'cv',
        })
        await module._profile_callback(ctx, cb)
        profile = yaml.safe_load((config_dir / 'profile.new.yaml').read_text(encoding='utf-8'))
        assert profile['contacts'] == {'telegram': '@base', 'email': 'base@example.com'}

    asyncio.run(run())


def test_add_profile_uses_current_default_binding_contacts(tmp_path, monkeypatch):
    async def run():
        config_dir = tmp_path / 'config'
        config_dir.mkdir()
        (config_dir / 'profile.default.local.yaml').write_text(
            'contacts:\n  telegram: "@current"\n', encoding='utf-8')
        binding = SimpleNamespace(key='new', profile='config/profile.new.yaml')
        cfg = SimpleNamespace(resumes=[SimpleNamespace(
            key='default', profile='config/profile.default.local.yaml', cv_path='')])
        ctx = SimpleNamespace(notifier=SimpleNamespace(owner_id=123),
                              app=SimpleNamespace(root=tmp_path, cfg=cfg,
                                                  profile=SimpleNamespace(contacts={'telegram': '@stale'}),
                                                  profiles={'default': SimpleNamespace(
                                                      contacts={'telegram': '@current'})}))
        cb = SimpleNamespace(data='profile:apply', answer=AsyncMock(),
                             message=SimpleNamespace(message_id=42, edit_text=AsyncMock()))
        monkeypatch.setattr(module, '_profile_allowed', lambda *args: True)
        monkeypatch.setattr(module, '_binding', lambda *args: binding)
        monkeypatch.setattr(module, '_save_resumes', lambda *args: None)
        monkeypatch.setitem(module._profile_flow, 123, {
            'step': 'review', 'review_id': 42, 'key': 'new', 'data': {},
            'roles': [], 'hh_title': '', 'cv_name': 'cv.txt', 'cv_bytes': b'cv',
        })
        await module._profile_callback(ctx, cb)
        profile = yaml.safe_load((config_dir / 'profile.new.yaml').read_text(encoding='utf-8'))
        assert profile['contacts'] == {'telegram': '@current'}

    asyncio.run(run())


def test_apply_and_summary(tmp_path):
    result = {"profile": {"target_sphere": "HR", "target_roles": ["Рекрутер"], "target_domains": []},
              "config": {"tg_monitor": {"filter": {"keywords": ["подбор"]}}},
              "hh_roles": [{"name": "Подбор", "id": 1}]}
    paths = module.apply_onboard(result, tmp_path)
    assert paths == [tmp_path / "profile.local.yaml", tmp_path / "config.local.yaml"]
    assert [yaml.safe_load(p.read_text(encoding="utf-8")) for p in paths] == [result["profile"], result["config"]]
    text = module.summary_text(result)
    assert all(value in text for value in ("HR", "Рекрутер", "подбор", "Подбор", "ID: 1"))
    assert "HH — назначенные роли: Подбор (ID: 1)" in text
    assert "HH — роли не подобраны: добавь /addrole <слово>" in module.summary_text({"hh_roles": []})
    module.apply_onboard(result, tmp_path, "data/cv/local/cv.txt")
    assert "cv_path" not in result["config"]


def test_handlers_guard_cancel_and_ignore_documents(tmp_path, monkeypatch):
    asyncio.run(_check_handlers(tmp_path, monkeypatch))


@pytest.mark.parametrize("same_name", [False, True])
def test_single_apply_failure_keeps_existing_cvs(tmp_path, monkeypatch, same_name, caplog):
    async def run():
        class Registry:
            def __init__(self): self.handlers = []
            def register(self, handler, *filters): self.handlers.append(handler)
        dp = SimpleNamespace(message=Registry(), callback_query=Registry())
        ctx = SimpleNamespace(notifier=SimpleNamespace(dp=dp, owner_id=123,
                              bot=SimpleNamespace(download=AsyncMock())), textgen=None,
                              app=SimpleNamespace(root=tmp_path, cfg=SimpleNamespace(resumes=[])))
        monkeypatch.setattr(module, "CONFIG_DIR", tmp_path / "config")
        await module.setup(ctx)
        apply = next(h for h in dp.callback_query.handlers if h.__name__ == "on_apply")
        cv_dir = tmp_path / "data/cv/local"
        cv_dir.mkdir(parents=True)
        (cv_dir / "old.txt").write_bytes(b"old")
        if same_name:
            (cv_dir / "new.txt").write_bytes(b"previous")
        monkeypatch.setitem(module._pending, 123, {"profile": {}, "config": {}, "_cv": ("new.txt", b"new")})
        def fail(*args):
            assert (cv_dir / "old.txt").exists()
            raise OSError("apply failed")
        monkeypatch.setattr(module, "apply_onboard", fail)
        cb = SimpleNamespace(data="onb:apply", answer=AsyncMock(), message=SimpleNamespace(edit_text=AsyncMock()))
        await apply(cb)
        assert (cv_dir / "old.txt").read_bytes() == b"old"
        assert (cv_dir / "new.txt").exists() is same_name
        if same_name:
            assert (cv_dir / "new.txt").read_bytes() == b"previous"
        assert cb.answer.await_args.kwargs["show_alert"] and "apply failed" in caplog.text
    asyncio.run(run())


def test_single_apply_old_cv_unlink_failure_is_not_apply_failure(tmp_path, monkeypatch, caplog):
    from pathlib import Path

    async def run():
        class Registry:
            def __init__(self): self.handlers = []
            def register(self, handler, *filters): self.handlers.append(handler)
        dp = SimpleNamespace(message=Registry(), callback_query=Registry())
        ctx = SimpleNamespace(notifier=SimpleNamespace(dp=dp, owner_id=123, bot=SimpleNamespace()),
                              textgen=None, app=SimpleNamespace(root=tmp_path, cfg=SimpleNamespace(resumes=[])))
        monkeypatch.setattr(module, "CONFIG_DIR", tmp_path / "config")
        await module.setup(ctx)
        apply = next(h for h in dp.callback_query.handlers if h.__name__ == "on_apply")
        cv_dir = tmp_path / "data/cv/local"
        cv_dir.mkdir(parents=True)
        (cv_dir / "old.txt").write_bytes(b"old")
        monkeypatch.setitem(module._pending, 123, {"profile": {}, "config": {}, "_cv": ("new.txt", b"new")})
        original_unlink = Path.unlink
        def fail_old(path, *args, **kwargs):
            if path.name == "old.txt":
                raise OSError("old unlink failed")
            return original_unlink(path, *args, **kwargs)
        monkeypatch.setattr(Path, "unlink", fail_old)
        cb = SimpleNamespace(data="onb:apply", answer=AsyncMock(), message=SimpleNamespace(edit_text=AsyncMock()))
        await apply(cb)
        assert (cv_dir / "new.txt").read_bytes() == b"new"
        assert (cv_dir / "old.txt").exists() and 123 not in module._pending
        assert "old unlink failed" in caplog.text
        cb.message.edit_text.assert_awaited_once()
    asyncio.run(run())


def test_single_apply_refreshes_active_generator(tmp_path, monkeypatch):
    async def run():
        class Registry:
            def __init__(self): self.handlers = []
            def register(self, handler, *filters): self.handlers.append(handler)
        dp = SimpleNamespace(message=Registry(), callback_query=Registry())
        from core.text_gen import TextGen
        gen = object.__new__(TextGen)
        gen.fallback = None
        gen.set_private_values(['old@example.com'])
        ctx = SimpleNamespace(notifier=SimpleNamespace(dp=dp, owner_id=123, bot=SimpleNamespace()),
                              textgen=gen, app=SimpleNamespace(root=tmp_path, cfg=SimpleNamespace(resumes=[])))
        monkeypatch.setattr(module, 'CONFIG_DIR', tmp_path / 'config')
        await module.setup(ctx)
        apply = next(h for h in dp.callback_query.handlers if h.__name__ == 'on_apply')
        monkeypatch.setitem(module._pending, 123, {'profile': {'contacts': {'email': 'new@example.com'}},
                                                   'config': {}, '_cv': ('cv.txt', b'cv')})
        cb = SimpleNamespace(data='onb:apply', answer=AsyncMock(),
                             message=SimpleNamespace(edit_text=AsyncMock()))
        await apply(cb)
        assert gen.private_values == ['old@example.com', 'new@example.com']
        assert '/panel → HH → 👔 Роли' in cb.message.edit_text.await_args.args[0]
        assert (tmp_path / 'config/profile.local.yaml').exists()
    asyncio.run(run())


def test_single_apply_refresh_failure_keeps_success(tmp_path, monkeypatch, caplog):
    async def run():
        class Registry:
            def __init__(self): self.handlers = []
            def register(self, handler, *filters): self.handlers.append(handler)
        dp = SimpleNamespace(message=Registry(), callback_query=Registry())
        gen = SimpleNamespace(refresh_private_values=Mock(side_effect=ValueError('secret@example.com')))
        ctx = SimpleNamespace(notifier=SimpleNamespace(dp=dp, owner_id=123, bot=SimpleNamespace()),
                              textgen=gen, app=SimpleNamespace(root=tmp_path, cfg=SimpleNamespace(resumes=[])))
        monkeypatch.setattr(module, 'CONFIG_DIR', tmp_path / 'config')
        await module.setup(ctx)
        apply = next(h for h in dp.callback_query.handlers if h.__name__ == 'on_apply')
        monkeypatch.setitem(module._pending, 123, {'profile': {'contacts': {'email': 'secret@example.com'}},
                                                   'config': {}, '_cv': ('cv.txt', b'cv')})
        cb = SimpleNamespace(data='onb:apply', answer=AsyncMock(), message=SimpleNamespace(edit_text=AsyncMock()))
        await apply(cb)
        assert '✅ Применено' in cb.message.edit_text.await_args.args[0]
        assert (tmp_path / 'config/profile.local.yaml').exists()
        assert 'secret@example.com' not in caplog.text
        assert 'refresh private' in caplog.text
    asyncio.run(run())


def test_add_profile_refresh_failure_does_not_roll_back(tmp_path, monkeypatch, caplog):
    async def run():
        (tmp_path / 'config').mkdir()
        binding = SimpleNamespace(key='new', profile='config/profile.new.yaml')
        cfg = SimpleNamespace(resumes=[])
        gen = SimpleNamespace(refresh_private_values=Mock(side_effect=ValueError('secret@example.com')))
        ctx = SimpleNamespace(notifier=SimpleNamespace(owner_id=123), textgen=gen,
                              app=SimpleNamespace(root=tmp_path, cfg=cfg, profile=SimpleNamespace(contacts={})))
        cb = SimpleNamespace(data='profile:apply', answer=AsyncMock(),
                             message=SimpleNamespace(message_id=42, edit_text=AsyncMock()))
        monkeypatch.setattr(module, '_profile_allowed', lambda *args: True)
        monkeypatch.setattr(module, '_binding', lambda *args: binding)
        save = Mock()
        monkeypatch.setattr(module, '_save_resumes', save)
        monkeypatch.setattr(module, '_reload_profiles', lambda ctx: True)
        monkeypatch.setitem(module._profile_flow, 123, {
            'step': 'review', 'review_id': 42, 'key': 'new', 'data': {},
            'roles': [], 'hh_title': '', 'cv_name': 'cv.txt', 'cv_bytes': b'cv',
        })
        await module._profile_callback(ctx, cb)
        assert (tmp_path / 'config/profile.new.yaml').exists()
        assert save.call_count == 1
        assert 'Профиль добавлен' in cb.message.edit_text.await_args.args[0]
        assert 'secret@example.com' not in caplog.text
        assert 'refresh private' in caplog.text
    asyncio.run(run())


async def _check_handlers(tmp_path, monkeypatch):
    class Registry:
        def __init__(self): self.handlers = []
        def register(self, handler, *filters): self.handlers.append(handler)
    messages, callbacks = Registry(), Registry()
    ctx = SimpleNamespace(notifier=SimpleNamespace(dp=SimpleNamespace(message=messages, callback_query=callbacks),
                          owner_id=123, bot=SimpleNamespace(download=AsyncMock())), textgen=None,
                          app=SimpleNamespace(root=tmp_path, cfg=SimpleNamespace(resumes=[])))
    monkeypatch.setattr(module, "CONFIG_DIR", tmp_path / "config")
    module._awaiting.clear()
    module._pending.clear()
    await module.setup(ctx)
    by_name = {handler.__name__: handler for handler in messages.handlers}
    callbacks_by_name = {handler.__name__: handler for handler in callbacks.handlers}
    start = by_name['start']
    cancel = by_name['cancel']
    document = by_name['on_document']
    apply = callbacks_by_name['on_apply']
    msg = SimpleNamespace(answer=AsyncMock(), document=SimpleNamespace(file_name="cv.txt", file_size=10))
    await document(msg)
    msg.answer.assert_not_called()
    await start(msg)
    await cancel(msg)
    assert 123 not in module._awaiting
    config_dir = tmp_path / "config"
    config_dir.mkdir()
    (config_dir / "profile.local.yaml").write_text("old", encoding="utf-8")
    cv_dir = tmp_path / 'data' / 'cv' / 'local'
    cv_dir.mkdir(parents=True)
    (cv_dir / 'old.txt').write_bytes(b'old')
    module._pending[123] = {"profile": {"name": "new"}, "config": {}, "_cv": ("Новое.txt", b'new')}
    cb = SimpleNamespace(data="onb:apply_force", answer=AsyncMock(), message=SimpleNamespace(edit_text=AsyncMock()))
    await apply(cb)
    assert (config_dir / "profile.local.yaml").read_text(encoding="utf-8") == "old"
    cb.data = "onb:apply"
    await apply(cb)
    assert (config_dir / "profile.local.yaml").read_text(encoding="utf-8") == "old"
    cb.data = "onb:apply_force"
    await apply(cb)
    assert yaml.safe_load((config_dir / "profile.local.yaml").read_text(encoding="utf-8")) == {"name": "new"}
    assert (cv_dir / 'Новое.txt').read_bytes() == b'new'
    assert not (cv_dir / 'old.txt').exists()
    assert yaml.safe_load((config_dir / 'config.local.yaml').read_text(encoding='utf-8'))['cv_path'] == 'data/cv/local/Новое.txt'
    assert 123 not in module._pending
    # resumes-гард: нет local-файлов, но активны resumes → apply предупреждает, НЕ пишет
    (config_dir / "profile.local.yaml").unlink()
    (config_dir / "config.local.yaml").unlink()
    ctx.app.cfg.resumes = [{"key": "lead"}]
    module._pending[123] = {"profile": {"name": "x"}, "config": {}}
    cb.data = "onb:apply"
    await apply(cb)
    assert not (config_dir / "profile.local.yaml").exists()
