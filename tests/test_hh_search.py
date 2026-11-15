import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from urllib.parse import parse_qs, urlsplit

import pytest

from core.config import HhCfg, HhSearchCfg, Profile, ResumeBinding
from core.scoring import build_hh_search, effective_roles, set_binding_field, threshold_for_key
from core.settings_menu import _add_binding_role, _binding_picker_kb, _binding_roles_kb, setup
from part_hh.parser import build_search_url
from part_hh.runner import _recovered_best_key, resolve_hh_area


def binding(key, **kwargs):
    return ResumeBinding(key=key, title=key, profile="profile.yaml", **kwargs)


def test_resolve_hh_area_uses_first_location_segment(monkeypatch):
    areas = {1: "Москва", 2: "Кипр"}
    monkeypatch.setattr("part_hh.runner.catalogs.search_areas",
                        lambda query: {i: name for i, name in areas.items()
                                       if query.lower().strip() in name.lower()})
    assert resolve_hh_area("Москва; готовность к релокации") == [1]
    assert resolve_hh_area("Кипр, Лимасол") == [2]
    assert resolve_hh_area("неизвестно") == []
    assert resolve_hh_area(" ; Москва") == []


def test_add_role_targets_binding_only(monkeypatch):
    cfg = SimpleNamespace(hh=HhCfg(search=HhSearchCfg(professional_role=[9])),
                          resumes=[binding("a", professional_role=[1]), binding("b")])
    updated = _add_binding_role(cfg.resumes, "a", 2)
    assert updated[0].professional_role == [1, 2]
    assert updated[1].professional_role == []
    assert cfg.resumes[0].professional_role == [1]
    assert cfg.hh.search.professional_role == [9]
    assert _add_binding_role(updated, "a", 2)[0].professional_role == [1, 2]
    assert _add_binding_role(updated, "missing", 2) is None
    assert _add_binding_role(cfg.resumes, "b", 2)[1].professional_role == [2]
    assert cfg.resumes[1].professional_role == []
    monkeypatch.setattr("core.settings_menu.catalogs.added_roles", lambda: {})
    monkeypatch.setattr("core.settings_menu.catalogs.all_hh_roles", lambda: {})
    kb = _binding_roles_kb(cfg.resumes[0], cfg)
    assert any(button.callback_data == "set:addbp:a"
               for row in kb.inline_keyboard for button in row)


def test_search_remote_and_role_union():
    cfg = HhCfg(search=HhSearchCfg(area=[1], professional_role=[3, 2], schedule=None))
    resumes = [binding("a", professional_role=[2, 4]), binding("b", professional_role=[3, 5])]
    profiles = {"a": Profile(), "b": Profile()}
    search = build_hh_search(cfg, resumes, profiles)
    assert search.area == [1]
    assert search.schedule is None
    assert search.professional_role == [2, 4, 3, 5]
    assert cfg.search.area == [1] and cfg.search.professional_role == [3, 2]


@pytest.mark.parametrize(('preference', 'legacy', 'expected'), [
    ('office', 'remote', None),
    ('remote_only', 'fullDay', ['remote']),
])
def test_derived_schedule_wins_over_legacy_extra_params(preference, legacy, expected):
    from test_scoring_v2_profiles import profiles

    profile, _ = profiles()
    profile.scoring['format_preference'] = preference
    cfg = HhCfg(search=HhSearchCfg(extra_params={'schedule': legacy, 'order_by': 'salary_desc'}))
    search = build_hh_search(cfg, [], {'profile': profile})
    params = parse_qs(urlsplit(build_search_url('https://hh.ru', search)).query)
    assert params.get('schedule') == expected
    assert params['order_by'] == ['salary_desc']
    assert cfg.search.extra_params['schedule'] == legacy


def test_effective_roles_are_independent_copies():
    explicit = binding("a", professional_role=[4])
    empty = binding("b")
    roles = effective_roles(explicit)
    assert roles == [4]
    roles.append(5)
    assert explicit.professional_role == [4]
    roles = effective_roles(empty)
    assert roles == []
    roles.append(5)
    assert empty.professional_role == []


def test_effective_roles_deduplicates_own_roles():
    assert effective_roles(binding("a", professional_role=[4, 1, 4, 1])) == [4, 1]
    assert effective_roles(binding("b")) == []


def test_search_roles_union_of_bindings_without_global_fallback():
    cfg = HhCfg(search=HhSearchCfg(professional_role=[3, 2]))
    empty = binding("a")
    explicit = binding("b", professional_role=[2, 4])
    assert build_hh_search(cfg, [empty, binding("c")], {}).professional_role == []
    assert build_hh_search(cfg, [explicit], {}).professional_role == [2, 4]
    assert build_hh_search(cfg, [empty, explicit], {}).professional_role == [2, 4]
    assert build_hh_search(cfg, [], {}).professional_role == [3, 2]


def test_empty_binding_roles_menu_and_toggle(monkeypatch):
    cfg = SimpleNamespace(hh=HhCfg(search=HhSearchCfg(professional_role=[1, 2, 3])),
                          resumes=[binding("a")])
    monkeypatch.setattr("core.settings_menu.catalogs.added_roles", lambda: {1: "one", 2: "two", 3: "three"})
    override = Mock()
    monkeypatch.setattr("core.settings_menu.set_override", override)
    monkeypatch.setattr("core.settings_menu.read_overrides", lambda: {})   # не зависеть от data/overrides.yaml машины
    assert _binding_picker_kb(cfg).inline_keyboard[0][0].text == "a (0)"
    kb = _binding_roles_kb(cfg.resumes[0], cfg)
    assert all(row[0].text.startswith("⬜") for row in kb.inline_keyboard[:3])

    dp = SimpleNamespace(message=SimpleNamespace(register=Mock()),
                         callback_query=SimpleNamespace(register=Mock()))
    ctx = SimpleNamespace(notifier=SimpleNamespace(dp=dp, owner_id=1),
                          app=SimpleNamespace(cfg=cfg, profiles={"a": object()}), log=Mock())
    asyncio.run(setup(ctx))
    callback = dp.callback_query.register.call_args.args[0]
    cb = SimpleNamespace(data="set:roleb:a:2", answer=AsyncMock(),
                         message=SimpleNamespace(edit_reply_markup=AsyncMock(), answer=AsyncMock()))
    asyncio.run(callback(cb))
    assert cfg.resumes[0].professional_role == [2]
    # #177: первая добавленная роль галочкой включает фон HH (ключа в overrides нет)
    assert [c.args for c in override.call_args_list] == [
        (["resumes"], [cfg.resumes[0].model_dump()]), (["hh", "screen_enabled"], True)]
    assert cfg.hh.search.professional_role == [1, 2, 3]


def test_office_area_resolution_and_fallback(caplog):
    cfg = HhCfg(search=HhSearchCfg(area=[9], text="test", extra_params={"x": 1}))
    profiles = {"a": Profile(location="A"),
                "b": Profile(location="B")}
    search = build_hh_search(cfg, [], profiles, lambda loc: {"A": [1, 2], "B": [2, 3]}[loc])
    assert search.area == [1, 2, 3] and search.text == "test" and search.extra_params == {"x": 1}
    assert search.schedule is None
    assert build_hh_search(cfg, [], profiles).area == [9]
    def broken(_):
        raise ValueError("offline")
    assert build_hh_search(cfg, [], profiles, broken).area == [9]
    assert "HH area lookup failed" in caplog.text
    def partial(loc):
        if loc == "A":
            raise ValueError("offline")
        return [3]
    assert build_hh_search(cfg, [], profiles, partial).area == [9]
    assert build_hh_search(cfg, [], profiles, lambda loc: [3] if loc == "A" else []).area == [9]
    profiles["b"].location = ""
    assert build_hh_search(cfg, [], profiles, lambda loc: [3]).area == [9]


def test_empty_profiles_and_schedule():
    cfg = HhCfg(search=HhSearchCfg(area=[1, 2], professional_role=[4], schedule=None))
    result = build_hh_search(cfg, [], {})
    assert result == cfg.search and result is not cfg.search
    cfg.search.schedule = "remote"
    assert build_hh_search(cfg, [], {}).area == [1, 2]
    assert build_hh_search(cfg, [], {"a": Profile()}).area == [1, 2]


def test_search_uses_complete_profiles_for_remote(monkeypatch):
    remote = Profile(scoring={'format_preference': 'remote_only'})
    office = Profile(scoring={'format_preference': 'office'})
    incomplete = Profile()
    monkeypatch.setattr('core.scoring_v2.missing_scoring_fields',
                        lambda profile: ['grade'] if profile is incomplete else [])
    cfg = HhCfg(search=HhSearchCfg(area=[1], schedule='remote'))
    assert build_hh_search(cfg, [], {'r': remote, 'i': incomplete}).schedule == 'remote'
    mixed = build_hh_search(cfg, [], {'r': remote, 'o': office})
    assert mixed.schedule is None and mixed.area == [1]


def test_threshold_and_binding_updates():
    cfg = HhCfg(min_match_score=40)
    resumes = [binding("a", min_match_score=70), binding("b")]
    assert threshold_for_key(cfg, resumes, "a") == 70
    for key in (None, "b", "missing"):
        assert threshold_for_key(cfg, resumes, key) == 40
    assert threshold_for_key(cfg, [SimpleNamespace(key="x", min_match_score="70")], "x") == 40
    updated = set_binding_field(resumes, "a", "professional_role", [1])
    assert updated is not resumes and updated[0].professional_role == [1]
    assert resumes[0].professional_role == [] and updated[1] == resumes[1]
    assert set_binding_field(resumes, "missing", "min_match_score", 25) == resumes
    assert set_binding_field(resumes, "b", "min_match_score", 25)[1].min_match_score == 25


def test_model_round_trip():
    resume = binding("a", professional_role=[1, 2], min_match_score=50)
    profile = Profile(location="Moscow")
    assert ResumeBinding.model_validate(resume.model_dump()) == resume
    assert Profile.model_validate(profile.model_dump()) == profile


def test_recovered_threshold(caplog):
    import logging

    cfg = HhCfg(min_match_score=40)
    resumes = [binding("a", min_match_score=70), binding("b", min_match_score=80)]
    log = logging.getLogger(__name__)
    key = _recovered_best_key({"match_scores": '{"a": {"score": 90}, "b": {"score": 60}}'}, log)
    assert threshold_for_key(cfg, resumes, key) == 70
    for raw in ("invalid", None):
        key = _recovered_best_key({"match_scores": raw}, log)
        assert threshold_for_key(cfg, resumes, key) == 40
    assert "invalid recovered match scores" in caplog.text


def test_binding_key_validation():
    assert binding("a" * 32).key == "a" * 32
    assert binding("я" * 16).key == "я" * 16
    for key in ("a:b", "a b", "a\tb", "a" * 33, "я" * 17):
        with pytest.raises(ValueError, match="key"):
            binding(key)


def test_extra_selected_roles_are_visible_and_fallback(monkeypatch, caplog):
    cfg = SimpleNamespace(hh=HhCfg(search=HhSearchCfg(professional_role=[107])),
                          resumes=[binding("a", professional_role=[107]), binding("b")])
    monkeypatch.setattr("core.settings_menu.catalogs.added_roles", lambda: {38: "HR"})
    monkeypatch.setattr("core.settings_menu.catalogs.all_hh_roles", lambda: {107: "Руководитель проектов"})
    kb = _binding_roles_kb(cfg.resumes[0], cfg)
    assert [(row[0].text, row[0].callback_data) for row in kb.inline_keyboard[:2]] == [
        ("⬜ HR", "set:roleb:a:38"), ("✅ Руководитель проектов", "set:roleb:a:107")]
    # binding without roles: the global hh.search roles are NOT shown as its roles
    kb_b = _binding_roles_kb(cfg.resumes[1], cfg)
    texts = [row[0].text for row in kb_b.inline_keyboard]
    assert "⬜ HR" in texts and not any("Руководитель" in t or t.startswith("✅") for t in texts)

    def offline():
        raise OSError("offline")
    monkeypatch.setattr("core.settings_menu.catalogs.all_hh_roles", offline)
    assert _binding_roles_kb(cfg.resumes[0], cfg).inline_keyboard[1][0].text == "✅ роль 107"
    assert "HH role catalog lookup failed" in caplog.text


def test_roles_callbacks_with_local_profile(monkeypatch):
    cfg = SimpleNamespace(hh=HhCfg(search=HhSearchCfg(professional_role=[1, 2])),
                          resumes=[binding("default", professional_role=[107])])
    monkeypatch.setattr("core.settings_menu.catalogs.added_roles", lambda: {1: "one", 2: "two"})
    monkeypatch.setattr("core.settings_menu.catalogs.all_hh_roles", lambda: {107: "project"})
    monkeypatch.setattr("core.settings_menu.set_override", Mock())
    dp = SimpleNamespace(message=SimpleNamespace(register=Mock()),
                         callback_query=SimpleNamespace(register=Mock()))
    ctx = SimpleNamespace(notifier=SimpleNamespace(dp=dp, owner_id=1),
                          app=SimpleNamespace(cfg=cfg, profiles={}), log=Mock())
    asyncio.run(setup(ctx))
    callback = dp.callback_query.register.call_args.args[0]

    def call(data):
        cb = SimpleNamespace(data=f"set:{data}", answer=AsyncMock(),
                             message=SimpleNamespace(edit_reply_markup=AsyncMock()))
        asyncio.run(callback(cb))
        return cb

    cb = call("roles")
    kb = cb.message.edit_reply_markup.call_args.kwargs["reply_markup"]
    assert kb.inline_keyboard[0][0].callback_data == "set:rolesp:default"
    cb = call("roleb:default:107")
    assert cfg.resumes[0].professional_role == []
    assert effective_roles(cfg.resumes[0]) == []
    assert "профиль не ищется на HH" in cb.answer.call_args.args[0]
    for data in ("roleb:default:²", "pickroleb:default:²"):
        cb = call(data)
        assert "Некоррект" in cb.answer.call_args.args[0]


def test_global_roles_include_selected_extras_on_render_and_toggle(monkeypatch):
    cfg = SimpleNamespace(hh=HhCfg(search=HhSearchCfg(professional_role=[107])), resumes=[])
    monkeypatch.setattr("core.settings_menu.catalogs.added_roles", lambda: {1: "one"})
    monkeypatch.setattr("core.settings_menu.catalogs.all_hh_roles", lambda: {107: "project"})
    monkeypatch.setattr("core.settings_menu.set_override", Mock())
    dp = SimpleNamespace(message=SimpleNamespace(register=Mock()),
                         callback_query=SimpleNamespace(register=Mock()))
    ctx = SimpleNamespace(notifier=SimpleNamespace(dp=dp, owner_id=1),
                          app=SimpleNamespace(cfg=cfg, profiles={}), log=Mock())
    asyncio.run(setup(ctx))
    callback = dp.callback_query.register.call_args.args[0]
    for data in ("roles", "role:1"):
        cb = SimpleNamespace(data=f"set:{data}", answer=AsyncMock(),
                             message=SimpleNamespace(edit_reply_markup=AsyncMock()))
        asyncio.run(callback(cb))
        kb = cb.message.edit_reply_markup.call_args.kwargs["reply_markup"]
        assert any(row[0].callback_data == "set:role:107" and row[0].text == "✅ project"
                   for row in kb.inline_keyboard)


def test_role_navigation_clears_add_target(monkeypatch):
    import core.settings_menu as menu

    cfg = SimpleNamespace(hh=HhCfg(), resumes=[binding("a")])
    monkeypatch.setattr(menu.catalogs, "added_roles", lambda: {})
    monkeypatch.setattr(menu.catalogs, "all_hh_roles", lambda: {})
    dp = SimpleNamespace(message=SimpleNamespace(register=Mock()),
                         callback_query=SimpleNamespace(register=Mock()))
    ctx = SimpleNamespace(notifier=SimpleNamespace(dp=dp, owner_id=1),
                          app=SimpleNamespace(cfg=cfg, profiles={}), log=Mock())
    asyncio.run(setup(ctx))
    callback = dp.callback_query.register.call_args.args[0]
    for data in ("roles", "rolesp:a"):
        monkeypatch.setattr(menu, "_role_add_target", "a")
        cb = SimpleNamespace(data=f"set:{data}", answer=AsyncMock(),
                             message=SimpleNamespace(edit_reply_markup=AsyncMock()))
        asyncio.run(callback(cb))
        assert menu._role_add_target is None


def test_addrole_consumes_binding_target(monkeypatch):
    import core.settings_menu as menu

    monkeypatch.setattr(menu.catalogs, "search_roles", lambda query: {7: "Role"})
    monkeypatch.setattr(menu, "_role_add_target", "a")
    dp = SimpleNamespace(message=SimpleNamespace(register=Mock()),
                         callback_query=SimpleNamespace(register=Mock()))
    ctx = SimpleNamespace(notifier=SimpleNamespace(dp=dp, owner_id=1),
                          app=SimpleNamespace(cfg=SimpleNamespace(resumes=[binding("a")]), profiles={}), log=Mock())
    asyncio.run(setup(ctx))
    handler = next(call.args[0] for call in dp.message.register.call_args_list
                   if call.args[0].__name__ == "on_addrole")
    msg = SimpleNamespace(text="/addrole role", answer=AsyncMock())
    asyncio.run(handler(msg))
    kb = msg.answer.call_args.kwargs["reply_markup"]
    assert kb.inline_keyboard[0][0].callback_data == "set:pickroleb:a:7"
    assert menu._role_add_target is None

    asyncio.run(handler(msg))
    assert "/panel" in msg.answer.call_args.args[0]


def test_role_callbacks_handle_catalog_failure_and_bad_ids(monkeypatch, caplog):
    import core.settings_menu as menu

    cfg = SimpleNamespace(hh=HhCfg(search=HhSearchCfg(professional_role=[1])),
                          resumes=[binding("a", professional_role=[1])])
    def offline():
        raise OSError("offline")
    monkeypatch.setattr(menu.catalogs, "all_hh_roles", offline)
    add_role = Mock()
    monkeypatch.setattr(menu.catalogs, "add_role", add_role)
    monkeypatch.setattr(menu, "set_override", Mock())
    dp = SimpleNamespace(message=SimpleNamespace(register=Mock()),
                         callback_query=SimpleNamespace(register=Mock()))
    ctx = SimpleNamespace(notifier=SimpleNamespace(dp=dp, owner_id=1),
                          app=SimpleNamespace(cfg=cfg, profiles={}), log=Mock())
    asyncio.run(setup(ctx))
    callback = dp.callback_query.register.call_args.args[0]

    def call(data):
        cb = SimpleNamespace(data=f"set:{data}", answer=AsyncMock(),
                             message=SimpleNamespace(answer=AsyncMock(), edit_text=AsyncMock()))
        asyncio.run(callback(cb))
        return cb

    cb = call("pickroleb:a:7")
    assert cfg.resumes[0].professional_role == [1, 7]
    assert "роль 7" in cb.message.answer.call_args.args[0]
    add_role.assert_called_with(7, "роль 7")
    cb = call("pickrole:8")
    assert cfg.hh.search.professional_role == [1]
    assert "/panel" in cb.answer.call_args.args[0]
    assert "HH role catalog lookup failed" in caplog.text
    for data in ("role:nope", "role:"):
        call(data).answer.assert_awaited_once_with("Некорректно")
    cfg.resumes = []
    cb = call("pickrole:8")
    assert cfg.hh.search.professional_role == [1, 8]
    for data in ("pickrole:nope", "pickrole:"):
        call(data).answer.assert_awaited_once_with("Некорректно")


def test_role_items_only_selected_and_added(monkeypatch):
    from core import settings_menu as menu

    monkeypatch.setattr(menu.catalogs, "added_roles", lambda: {2: "Добавленная"})
    monkeypatch.setattr(menu.catalogs, "all_hh_roles", lambda: {1: "Тестировщик"})
    assert menu._role_items([1]) == {1: "Тестировщик", 2: "Добавленная"}


def test_added_role_appears_in_menu(tmp_path, monkeypatch):
    from core import catalogs, settings_menu

    monkeypatch.setattr(catalogs, "CATALOG_PATH", tmp_path / "catalogs.json")
    monkeypatch.setattr(catalogs, "all_hh_roles", lambda: {1: "Тестировщик"})
    assert settings_menu._role_items([1]) == {1: "Тестировщик"}
    catalogs.add_role(2, "Добавленная")
    assert settings_menu._role_items([1]) == {1: "Тестировщик", 2: "Добавленная"}


def _addrole_handler(menu):
    dp = SimpleNamespace(message=SimpleNamespace(register=Mock()),
                         callback_query=SimpleNamespace(register=Mock()))
    ctx = SimpleNamespace(notifier=SimpleNamespace(dp=dp, owner_id=1),
                          app=SimpleNamespace(cfg=SimpleNamespace(resumes=[]), profiles={}), log=Mock())
    asyncio.run(setup(ctx))
    return next(call.args[0] for call in dp.message.register.call_args_list if call.args[0].__name__ == "on_addrole")


def test_nearest_roles_by_word_stem_not_substring():
    from core.catalogs import nearest_roles

    roles = {1: "Тестировщик", 2: "Тестовый стенд", 3: "Аналитик", 4: "Менеджер по продажам"}
    assert nearest_roles("тестирование", roles) == {1: "Тестировщик"}
    assert nearest_roles("тест", roles) == {}          # короткий запрос — не по случайной подстроке
    assert nearest_roles("нагрузочное", roles) == {}
    assert nearest_roles("аналитика данных", roles) == {3: "Аналитик"}
    assert nearest_roles("", roles) == {}


def test_addrole_empty_result_shows_nearest_roles(monkeypatch):
    import core.settings_menu as menu

    monkeypatch.setattr(menu.catalogs, "search_roles", lambda query: {})
    monkeypatch.setattr(menu.catalogs, "search_roles_nearest", lambda query: {5: "Тестировщик"})
    monkeypatch.setattr(menu, "_role_add_target", None)
    msg = SimpleNamespace(text="/addrole тестирование", answer=AsyncMock())
    asyncio.run(_addrole_handler(menu)(msg))
    text, kb = msg.answer.call_args.args[0], msg.answer.call_args.kwargs["reply_markup"]
    assert "укрупнённые" in text and "«тестировщик»" in text
    assert kb.inline_keyboard[0][0].callback_data == "set:pickrole:5"


def test_addrole_nothing_found_keeps_text_and_adds_hint(monkeypatch):
    import core.settings_menu as menu

    monkeypatch.setattr(menu.catalogs, "search_roles", lambda query: {})
    monkeypatch.setattr(menu.catalogs, "search_roles_nearest", lambda query: {})
    msg = SimpleNamespace(text="/addrole нагрузочное", answer=AsyncMock())
    asyncio.run(_addrole_handler(menu)(msg))
    text = msg.answer.call_args.args[0]
    assert "Ничего не нашёл" in text and "укрупнённые" in text
    assert "reply_markup" not in msg.answer.call_args.kwargs
