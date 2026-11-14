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
    # ключи keyword-гейта — в профиле (filter_keywords), не в tg_monitor.filter.keywords (#148 п.2)
    result = {"profile": {"target_sphere": "HR", "target_roles": ["Рекрутер"], "target_domains": [],
                          "filter_keywords": ["подбор"]},
              "config": {"tg_monitor": {"channels": []}},
              "hh_roles": [{"name": "Подбор", "id": 1}]}
    paths = module.apply_onboard(result, tmp_path)
    assert paths == [tmp_path / "profile.local.yaml", tmp_path / "config.local.yaml"]
    assert [yaml.safe_load(p.read_text(encoding="utf-8")) for p in paths] == [result["profile"], result["config"]]
    text = module.summary_text(result)
    assert all(value in text for value in ("HR", "Рекрутер", "подбор", "Подбор", "ID: 1"))
    assert "HH — назначенные роли: Подбор (ID: 1)" in text
    # устаревший глобальный список в сводке не показывается
    legacy = {"profile": {}, "config": {"tg_monitor": {"filter": {"keywords": ["устаревш"]}}}}
    assert "устаревш" not in module.summary_text(legacy)
    assert "HH — роли не подобраны: добавь /addrole <слово>" in module.summary_text({"hh_roles": []})
    module.apply_onboard(result, tmp_path, "data/cv/local/cv.txt")
    assert "cv_path" not in result["config"]


@pytest.mark.parametrize('source,warning', [
    ('fallback', 'Нейросеть не ответила'),
    ('unavailable', 'Справочник ролей HH недоступен'),
])
def test_role_warning_and_retry_keyboard(source, warning):
    assert warning in module.summary_text({'hh_roles_source': source})
    assert any(button.callback_data == 'onb:reroles'
               for row in module._keyboard(source=source).inline_keyboard for button in row)
    assert len(module._keyboard(source='llm').inline_keyboard) == 1


def test_single_retry_updates_roles_and_rejects_stale(monkeypatch, tmp_path):
    async def run():
        class Registry:
            def __init__(self): self.handlers = []
            def register(self, handler, *filters): self.handlers.append(handler)
        messages, callbacks = Registry(), Registry()
        ctx = SimpleNamespace(notifier=SimpleNamespace(dp=SimpleNamespace(message=messages, callback_query=callbacks),
                              owner_id=123, bot=None), textgen=object(),
                              app=SimpleNamespace(root=tmp_path, cfg=SimpleNamespace(resumes=[])))
        await module.setup(ctx)
        retry = next(h for h in callbacks.handlers if h.__name__ == 'on_reroles')
        data = {'_summary_id': 42, 'profile': {'target_roles': ['QA']}, 'hh_role_names': ['Tester'],
                'config': {}, 'hh_roles': [], 'hh_roles_source': 'fallback'}
        monkeypatch.setitem(module._pending, 123, data)
        select = Mock(return_value={'roles': [{'id': 1, 'name': 'Tester'}], 'source': 'llm'})
        monkeypatch.setattr(module, 'select_hh_roles', select)
        cb = SimpleNamespace(answer=AsyncMock(), message=SimpleNamespace(message_id=42, edit_text=AsyncMock()))
        await retry(cb)
        select.assert_called_once_with(['QA'], ['Tester'], ctx.textgen)
        assert data['config']['resumes'][0]['professional_role'] == [1]
        assert data['hh_roles_source'] == 'llm'
        module._reset_onboard(123)
        await retry(cb)
        assert 'Нет данных онбординга' in cb.answer.await_args.args[0]
        select.assert_called_once()
    asyncio.run(run())


@pytest.mark.parametrize('profile_mode', [False, True])
@pytest.mark.parametrize('error,detail', [(RuntimeError('x' * 250), 'x' * 200),
                                         (ValueError(), 'ValueError')])
def test_retry_selection_error_reports_and_preserves_state(monkeypatch, tmp_path, caplog,
                                                           profile_mode, error, detail):
    async def run():
        class Registry:
            def __init__(self): self.handlers = []
            def register(self, handler, *filters): self.handlers.append(handler)
        callbacks = Registry()
        ctx = SimpleNamespace(notifier=SimpleNamespace(dp=SimpleNamespace(message=Registry(), callback_query=callbacks),
                              owner_id=123, bot=None), textgen=object(),
                              app=SimpleNamespace(root=tmp_path, cfg=SimpleNamespace(resumes=[])))
        await module.setup(ctx)
        data = {'_summary_id': 42, '_reroles_seq': 0, 'profile': {'target_roles': ['QA']},
                'hh_role_names': [], 'config': {}, 'hh_roles': [], 'hh_roles_source': 'fallback'}
        flow = {'step': 'review', 'review_id': 42, '_reroles_seq': 0,
                'data': {'target_roles': ['QA'], 'hh_role_names': []},
                'roles': [], 'roles_source': 'fallback'}
        monkeypatch.setitem(module._pending, 123, data)
        monkeypatch.setitem(module._profile_flow, 123, flow)
        state = flow if profile_mode else data
        before = dict(state)
        before['_reroles_seq'] = 1
        monkeypatch.setattr(module, 'select_hh_roles', Mock(side_effect=error))
        cb = SimpleNamespace(data='profile:reroles' if profile_mode else 'onb:reroles',
                             answer=AsyncMock(), message=SimpleNamespace(
                                 message_id=42, answer=AsyncMock(), edit_text=AsyncMock()))
        if profile_mode:
            await module._profile_callback(ctx, cb)
        else:
            retry = next(h for h in callbacks.handlers if h.__name__ == 'on_reroles')
            await retry(cb)
        cb.answer.assert_awaited_once_with('Подбираю роли…')
        cb.message.answer.assert_awaited_once_with(
            f'Не удалось подобрать роли: {detail}. Попробуй ещё раз.')
        cb.message.edit_text.assert_not_awaited()
        assert state == before
        assert any(record.levelname == 'WARNING' and record.exc_info
                   and record.exc_info[1] is error for record in caplog.records)
    asyncio.run(run())


def test_profile_retry_rechecks_flow_after_selection(monkeypatch):
    async def run():
        ctx = SimpleNamespace(notifier=SimpleNamespace(owner_id=123), textgen=object())
        flow = {'step': 'review', 'review_id': 42, 'key': 'pm', 'data': {
            'target_roles': ['QA'], 'hh_role_names': ['Tester']}, 'roles': [],
            'roles_source': 'fallback', 'hh_title': '', 'cv_name': 'cv.txt'}
        monkeypatch.setitem(module._profile_flow, 123, flow)
        cb = SimpleNamespace(data='profile:reroles', answer=AsyncMock(),
                             message=SimpleNamespace(message_id=42, edit_text=AsyncMock()))
        select = Mock(return_value={'roles': [{'id': 1, 'name': 'Tester'}], 'source': 'unavailable'})
        monkeypatch.setattr(module, 'select_hh_roles', select)
        await module._profile_callback(ctx, cb)
        assert flow['roles_source'] == 'unavailable'
        assert 'Справочник ролей HH недоступен' in cb.message.edit_text.await_args.args[0]
        assert any(b.callback_data == 'profile:reroles' for row in
                   cb.message.edit_text.await_args.kwargs['reply_markup'].inline_keyboard for b in row)
        module._profile_flow.pop(123)
        await module._profile_callback(ctx, cb)
        assert 'Нет данных онбординга' in cb.answer.await_args.args[0]
        select.assert_called_once()
    asyncio.run(run())


def test_profile_retry_does_not_restore_cancelled_flow(monkeypatch):
    async def run():
        ctx = SimpleNamespace(notifier=SimpleNamespace(owner_id=123), textgen=object())
        flow = {'step': 'review', 'review_id': 42, 'data': {'target_roles': ['QA'], 'hh_role_names': []},
                'roles': [], 'roles_source': 'fallback'}
        monkeypatch.setitem(module._profile_flow, 123, flow)
        async def cancelled_selection(*args):
            module._profile_flow.pop(123)
            return {'roles': [{'id': 1, 'name': 'QA'}], 'source': 'llm'}
        monkeypatch.setattr(module.asyncio, 'to_thread', cancelled_selection)
        cb = SimpleNamespace(data='profile:reroles', answer=AsyncMock(),
                             message=SimpleNamespace(message_id=42, edit_text=AsyncMock()))
        await module._profile_callback(ctx, cb)
        cb.message.edit_text.assert_not_awaited()
        assert flow['roles'] == []
    asyncio.run(run())


def test_retry_order_and_unchanged_feedback(monkeypatch, tmp_path):
    async def run():
        class Registry:
            def __init__(self): self.handlers = []
            def register(self, handler, *filters): self.handlers.append(handler)
        callbacks = Registry()
        ctx = SimpleNamespace(notifier=SimpleNamespace(dp=SimpleNamespace(message=Registry(), callback_query=callbacks),
                              owner_id=123, bot=None), textgen=object(),
                              app=SimpleNamespace(root=tmp_path, cfg=SimpleNamespace(resumes=[])))
        await module.setup(ctx)
        retry = next(h for h in callbacks.handlers if h.__name__ == 'on_reroles')
        data = {'_summary_id': 42, 'profile': {'target_roles': ['QA']}, 'hh_role_names': [],
                'config': {}, 'hh_roles': [], 'hh_roles_source': 'fallback'}
        flow = {'step': 'review', 'review_id': 42, 'data': {'target_roles': ['QA'], 'hh_role_names': [],
                'direction': None}, 'roles': [], 'roles_source': 'fallback', 'hh_title': '',
                'cv_name': 'cv.txt', 'key': 'qa'}
        monkeypatch.setitem(module._pending, 123, data)
        monkeypatch.setitem(module._profile_flow, 123, flow)
        for handler, state in [(retry, data), (lambda cb: module._profile_callback(ctx, cb), flow)]:
            started, release = asyncio.Event(), asyncio.Event()
            calls = 0
            async def selection(*args, started=started, release=release):
                nonlocal calls
                calls += 1
                if calls == 1:
                    started.set()
                    await release.wait()
                    return {'roles': [{'id': 1, 'name': 'Old'}], 'source': 'llm'}
                return {'roles': [], 'source': 'fallback'}
            monkeypatch.setattr(module.asyncio, 'to_thread', selection)
            cb = SimpleNamespace(data='profile:reroles', answer=AsyncMock(),
                                 message=SimpleNamespace(message_id=42, edit_text=AsyncMock(), answer=AsyncMock()))
            first = asyncio.create_task(handler(cb))
            await started.wait()
            await handler(cb)
            release.set()
            await first
            assert state.get('roles', state.get('hh_roles')) == []
            cb.message.edit_text.assert_not_awaited()
            assert 'Роли не изменились:' in cb.message.answer.await_args.args[0]
            assert cb.answer.await_args.args[0] == 'Подбираю роли…'
    asyncio.run(run())


def test_retry_cannot_replace_overwrite_confirmation(monkeypatch, tmp_path):
    async def run():
        class Registry:
            def __init__(self): self.handlers = []
            def register(self, handler, *filters): self.handlers.append(handler)
        callbacks = Registry()
        ctx = SimpleNamespace(notifier=SimpleNamespace(dp=SimpleNamespace(message=Registry(), callback_query=callbacks),
                              owner_id=123, bot=None), textgen=object(),
                              app=SimpleNamespace(root=tmp_path, cfg=SimpleNamespace(resumes=[object()])))
        await module.setup(ctx)
        retry = next(h for h in callbacks.handlers if h.__name__ == 'on_reroles')
        apply = next(h for h in callbacks.handlers if h.__name__ == 'on_apply')
        data = {'_summary_id': 42, 'profile': {'target_roles': ['QA']}, 'hh_role_names': [],
                'config': {}, 'hh_roles': [], 'hh_roles_source': 'fallback'}
        monkeypatch.setitem(module._pending, 123, data)
        started, release = asyncio.Event(), asyncio.Event()
        async def selection(*args):
            started.set()
            await release.wait()
            return {'roles': [{'id': 1, 'name': 'QA'}], 'source': 'llm'}
        monkeypatch.setattr(module.asyncio, 'to_thread', selection)
        cb = SimpleNamespace(data='onb:apply', answer=AsyncMock(),
                             message=SimpleNamespace(message_id=42, edit_text=AsyncMock(), answer=AsyncMock()))
        task = asyncio.create_task(retry(cb))
        await started.wait()
        await apply(cb)
        release.set()
        await task
        assert data['_overwrite_confirmed']
        assert data['hh_roles'] == []
        assert cb.message.edit_text.await_count == 1
        assert 'Точно применить?' in cb.message.edit_text.await_args.args[0]
    asyncio.run(run())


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
