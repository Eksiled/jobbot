import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
import yaml

import part_onboard as module


@pytest.mark.parametrize('contents, warning', [
    (b'scalar', False), (b'- item\n', False), (b'contacts: [item]\n', False),
    (b'contacts: scalar\n', False), (b'\xff', True), (b'contacts: [\n', True),
])
def test_add_profile_ignores_invalid_base_contacts(tmp_path, monkeypatch, caplog, contents, warning):
    async def run():
        config_dir = tmp_path / 'config'
        config_dir.mkdir()
        (config_dir / 'profile.yaml').write_bytes(contents)
        binding = SimpleNamespace(key='new', profile='config/profile.new.yaml')
        cfg = SimpleNamespace(resumes=[])
        ctx = SimpleNamespace(notifier=SimpleNamespace(owner_id=123),
                              app=SimpleNamespace(root=tmp_path, cfg=cfg))
        cb = SimpleNamespace(data='profile:apply', answer=AsyncMock(),
                             message=SimpleNamespace(message_id=42, edit_text=AsyncMock()))
        monkeypatch.setattr(module, '_profile_allowed', lambda *args: True)
        monkeypatch.setattr(module, '_binding', lambda *args: binding)
        monkeypatch.setattr(module, '_save_resumes', lambda *args: None)
        monkeypatch.setitem(module._profile_flow, 123, {
            'step': 'review', 'review_id': 42, 'key': 'new', 'data': {},
            'roles': [], 'hh_title': '',
        })
        await module._profile_callback(ctx, cb)
        profile = yaml.safe_load((config_dir / 'profile.new.yaml').read_text(encoding='utf-8'))
        assert profile['contacts'] == {}
        assert ('Could not read base profile contacts' in caplog.text) is warning

    asyncio.run(run())


def test_add_profile_reads_base_contacts(tmp_path, monkeypatch):
    async def run():
        config_dir = tmp_path / 'config'
        config_dir.mkdir()
        (config_dir / 'profile.yaml').write_text(
            'contacts:\n  telegram: "@base"\n  email: base@example.com\n', encoding='utf-8')
        binding = SimpleNamespace(key='new', profile='config/profile.new.yaml')
        cfg = SimpleNamespace(resumes=[])
        ctx = SimpleNamespace(notifier=SimpleNamespace(owner_id=123),
                              app=SimpleNamespace(root=tmp_path, cfg=cfg))
        cb = SimpleNamespace(data='profile:apply', answer=AsyncMock(),
                             message=SimpleNamespace(message_id=42, edit_text=AsyncMock()))
        monkeypatch.setattr(module, '_profile_allowed', lambda *args: True)
        monkeypatch.setattr(module, '_binding', lambda *args: binding)
        monkeypatch.setattr(module, '_save_resumes', lambda *args: None)
        monkeypatch.setitem(module._profile_flow, 123, {
            'step': 'review', 'review_id': 42, 'key': 'new', 'data': {},
            'roles': [], 'hh_title': '',
        })
        await module._profile_callback(ctx, cb)
        profile = yaml.safe_load((config_dir / 'profile.new.yaml').read_text(encoding='utf-8'))
        assert profile['contacts'] == {'telegram': '@base', 'email': 'base@example.com'}

    asyncio.run(run())


def test_apply_and_summary(tmp_path):
    result = {"profile": {"target_sphere": "HR", "target_roles": ["Рекрутер"], "target_domains": []},
              "config": {"tg_monitor": {"filter": {"keywords": ["подбор"]}}},
              "hh_roles": [{"query": "Рекрутер", "candidates": [{"name": "Подбор", "id": "1"}]}]}
    paths = module.apply_onboard(result, tmp_path)
    assert paths == [tmp_path / "profile.local.yaml", tmp_path / "config.local.yaml"]
    assert [yaml.safe_load(p.read_text(encoding="utf-8")) for p in paths] == [result["profile"], result["config"]]
    text = module.summary_text(result)
    assert all(value in text for value in ("HR", "Рекрутер", "подбор", "Подбор", "ID: 1"))
    assert module.summary_text({"profile": {"target_sphere": "", "target_roles": []}, "hh_roles": []})


def test_handlers_guard_cancel_and_ignore_documents(tmp_path, monkeypatch):
    asyncio.run(_check_handlers(tmp_path, monkeypatch))


async def _check_handlers(tmp_path, monkeypatch):
    class Registry:
        def __init__(self): self.handlers = []
        def register(self, handler, *filters): self.handlers.append(handler)
    messages, callbacks = Registry(), Registry()
    ctx = SimpleNamespace(notifier=SimpleNamespace(dp=SimpleNamespace(message=messages, callback_query=callbacks),
                          owner_id=123, bot=SimpleNamespace(download=AsyncMock())), textgen=None,
                          app=SimpleNamespace(cfg=SimpleNamespace(resumes=[])))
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
    module._pending[123] = {"profile": {"name": "new"}, "config": {}}
    cb = SimpleNamespace(data="onb:apply_force", answer=AsyncMock(), message=SimpleNamespace(edit_text=AsyncMock()))
    await apply(cb)
    assert (config_dir / "profile.local.yaml").read_text(encoding="utf-8") == "old"
    cb.data = "onb:apply"
    await apply(cb)
    assert (config_dir / "profile.local.yaml").read_text(encoding="utf-8") == "old"
    cb.data = "onb:apply_force"
    await apply(cb)
    assert yaml.safe_load((config_dir / "profile.local.yaml").read_text(encoding="utf-8")) == {"name": "new"}
    assert 123 not in module._pending
    # resumes-гард: нет local-файлов, но активны resumes → apply предупреждает, НЕ пишет
    (config_dir / "profile.local.yaml").unlink()
    (config_dir / "config.local.yaml").unlink()
    ctx.app.cfg.resumes = [{"key": "lead"}]
    module._pending[123] = {"profile": {"name": "x"}, "config": {}}
    cb.data = "onb:apply"
    await apply(cb)
    assert not (config_dir / "profile.local.yaml").exists()
