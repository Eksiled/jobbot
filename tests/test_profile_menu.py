import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
import yaml

from core.config import HhCfg, HhSearchCfg, Profile, ResumeBinding
from core.scoring import build_hh_search
from part_onboard import (
    _binding,
    _delete_binding,
    _profile_allowed,
    _profile_callback,
    _profile_flow,
    _profile_text,
    profile_menu,
)


def _old():
    return ResumeBinding(key="hr", title="HR", profile="config/profile.hr.yaml", professional_role=[1])


def test_binding_uses_first_candidates_and_validates_key():
    roles = [{"candidates": [{"id": "12", "name": "PM"}, {"id": "13"}]},
             {"candidates": [{"id": "12"}]}]
    binding = _binding("pm", {"headline": "Project manager"}, roles, "Exact title")
    assert binding.profile == "config/profile.pm.yaml"
    assert binding.professional_role == [12]
    assert binding.hh_title == "Exact title" and binding.hh_id == ""
    for key in ("bad:key", "a" * 33, "../escape", "profile local", "local", "LOCAL"):
        with pytest.raises(ValueError):
            _binding(key, {}, roles, "")


def test_add_confirm_persists_full_list_and_searches_both(tmp_path, monkeypatch):
    (tmp_path / "config").mkdir()
    cfg = SimpleNamespace(resumes=[_old()])
    ctx = SimpleNamespace(app=SimpleNamespace(root=tmp_path, cfg=cfg),
                          notifier=SimpleNamespace(owner_id=123))
    override = Mock()
    monkeypatch.setattr("part_onboard.set_override", override)
    _profile_flow[123] = {"step": "review", "review_id": 5, "key": "pm",
                          "data": {"headline": "PM"}, "hh_title": "PM CV",
                          "roles": [{"candidates": [{"id": "2", "name": "PM"}]}]}
    cb = SimpleNamespace(data="profile:apply", message=SimpleNamespace(message_id=5, edit_text=AsyncMock()),
                         answer=AsyncMock())
    asyncio.run(_profile_callback(ctx, cb))
    assert [b.key for b in cfg.resumes] == ["hr", "pm"]
    override.assert_called_once_with(["resumes"], [b.model_dump() for b in cfg.resumes])
    assert (tmp_path / "config/profile.pm.yaml").is_file()
    assert not (tmp_path / "config/profile.local.yaml").exists()
    search = build_hh_search(HhCfg(search=HhSearchCfg()), cfg.resumes,
                             {"hr": Profile(), "pm": Profile()})
    assert search.professional_role == [1, 2]


def test_delete_guard_and_full_list(monkeypatch):
    override = Mock()
    monkeypatch.setattr("part_onboard.set_override", override)
    other = _binding("pm", {}, [], "")
    cfg = SimpleNamespace(resumes=[_old(), other])
    assert _delete_binding(cfg, "pm")
    assert [b.key for b in cfg.resumes] == ["hr"]
    override.assert_called_once_with(["resumes"], [cfg.resumes[0].model_dump()])
    assert not _delete_binding(cfg, "hr")
    assert not _delete_binding(cfg, "missing")
    assert override.call_count == 1


def test_single_mode_guard_prevents_confirmation(tmp_path, monkeypatch):
    (tmp_path / "config").mkdir()
    (tmp_path / "config/profile.local.yaml").write_text("original", encoding="utf-8")
    cfg = SimpleNamespace(resumes=[_old()])
    ctx = SimpleNamespace(app=SimpleNamespace(root=tmp_path, cfg=cfg),
                          notifier=SimpleNamespace(owner_id=124))
    assert not _profile_allowed(tmp_path, cfg.resumes)
    override = Mock()
    monkeypatch.setattr("part_onboard.set_override", override)
    _profile_flow[124] = {"step": "review", "review_id": 5}
    cb = SimpleNamespace(data="profile:apply", message=SimpleNamespace(message_id=5), answer=AsyncMock())
    asyncio.run(_profile_callback(ctx, cb))
    override.assert_not_called()
    assert [b.key for b in cfg.resumes] == ["hr"]
    _profile_flow.pop(124)


def _edit_context(tmp_path):
    return SimpleNamespace(app=SimpleNamespace(root=tmp_path, cfg=SimpleNamespace(
        resumes=[_old(), _binding("pm", {}, [], "")], hh=HhCfg())),
        notifier=SimpleNamespace(owner_id=125))


def _edit_callback(action):
    return SimpleNamespace(message=SimpleNamespace(edit_text=AsyncMock(), answer=AsyncMock()),
                           answer=AsyncMock(), data=f"set:{action}")


def test_edit_title_saves_full_binding_list(tmp_path, monkeypatch):
    ctx = _edit_context(tmp_path)
    override = Mock()
    monkeypatch.setattr("part_onboard.set_override", override)
    asyncio.run(profile_menu(ctx, _edit_callback("profedit_title:hr"), "profedit_title:hr"))
    message = SimpleNamespace(text="Новое название", answer=AsyncMock())
    asyncio.run(_profile_text(ctx, message))
    assert [b.title for b in ctx.app.cfg.resumes] == ["Новое название", "pm"]
    override.assert_called_once_with(["resumes"], [b.model_dump() for b in ctx.app.cfg.resumes])
    assert "Перезапусти" in message.answer.await_args.args[0]


def test_profile_list_clears_pending_edit(tmp_path, monkeypatch):
    ctx = _edit_context(tmp_path)
    override = Mock()
    monkeypatch.setattr("part_onboard.set_override", override)
    asyncio.run(profile_menu(ctx, _edit_callback("profedit_title:hr"), "profedit_title:hr"))
    asyncio.run(profile_menu(ctx, _edit_callback("prof"), "prof"))
    assert 125 not in _profile_flow
    message = SimpleNamespace(text="Ordinary message", answer=AsyncMock())
    asyncio.run(_profile_text(ctx, message))
    message.answer.assert_not_awaited()
    override.assert_not_called()
    assert ctx.app.cfg.resumes[0].title == "HR"


def test_edit_headline_writes_profile(tmp_path):
    ctx = _edit_context(tmp_path)
    (tmp_path / "config").mkdir()
    path = tmp_path / "config/profile.hr.yaml"
    path.write_text("headline: Old\nsummary: Keep\n", encoding="utf-8")
    asyncio.run(profile_menu(ctx, _edit_callback("profedit_headline:hr"), "profedit_headline:hr"))
    message = SimpleNamespace(text="Новый headline", answer=AsyncMock())
    asyncio.run(_profile_text(ctx, message))
    assert yaml.safe_load(path.read_text(encoding="utf-8")) == {
        "headline": "Новый headline", "summary": "Keep"}
    assert "Перезапусти" in message.answer.await_args.args[0]


def test_edit_headline_dump_failure_preserves_original(tmp_path, monkeypatch):
    ctx = _edit_context(tmp_path)
    directory = tmp_path / "config"
    directory.mkdir()
    path = directory / "profile.hr.yaml"
    original = "headline: Old\nsummary: Keep\n"
    path.write_text(original, encoding="utf-8")
    asyncio.run(profile_menu(ctx, _edit_callback("profedit_headline:hr"), "profedit_headline:hr"))

    def fail_dump(profile, fh, **kwargs):
        fh.write("partial output")
        raise OSError("simulated write failure")

    monkeypatch.setattr("part_onboard.yaml.safe_dump", fail_dump)
    message = SimpleNamespace(text="New", answer=AsyncMock())
    try:
        asyncio.run(_profile_text(ctx, message))
        assert path.read_text(encoding="utf-8") == original
        assert list(directory.iterdir()) == [path]
        assert _profile_flow[125]["step"] == "profedit_headline"
        assert "Не удалось" in message.answer.await_args.args[0]
    finally:
        _profile_flow.pop(125, None)


def test_edit_missing_headline_file_reports_error(tmp_path):
    ctx = _edit_context(tmp_path)
    asyncio.run(profile_menu(ctx, _edit_callback("profedit_headline:hr"), "profedit_headline:hr"))
    message = SimpleNamespace(text="New", answer=AsyncMock())
    asyncio.run(_profile_text(ctx, message))
    assert "Не удалось" in message.answer.await_args.args[0]
    _profile_flow.pop(125, None)


def test_edit_roles_uses_existing_picker_callback(tmp_path):
    ctx = _edit_context(tmp_path)
    cb = _edit_callback("profedit:hr")
    asyncio.run(profile_menu(ctx, cb, "profedit:hr"))
    keyboard = cb.message.edit_text.await_args.kwargs["reply_markup"]
    assert any(button.callback_data == "set:rolesp:hr"
               for row in keyboard.inline_keyboard for button in row)


def test_edit_guard_and_missing_key(tmp_path):
    ctx = _edit_context(tmp_path)
    cb = _edit_callback("profedit:missing")
    asyncio.run(profile_menu(ctx, cb, "profedit:missing"))
    assert "не найден" in cb.answer.await_args.args[0]
    (tmp_path / "config").mkdir()
    (tmp_path / "config/profile.local.yaml").touch()
    cb = _edit_callback("profedit")
    asyncio.run(profile_menu(ctx, cb, "profedit"))
    assert "недоступно" in cb.answer.await_args.args[0]
