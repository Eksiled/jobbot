import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
import yaml

from core.config import HhCfg, Profile, ResumeBinding
from part_onboard import (
    _binding,
    _cv_dir_taken,
    _delete_binding,
    _profile_callback,
    _profile_file_taken,
    _profile_flow,
    _profile_text,
    profile_menu,
)


@pytest.mark.parametrize("filename", ["profile.pm.yaml", "profile.pm.local.yaml"])
def test_profile_file_taken(tmp_path, filename):
    assert not _profile_file_taken(tmp_path, "pm")
    directory = tmp_path / "config"
    directory.mkdir()
    (directory / filename).touch()
    assert _profile_file_taken(tmp_path, "pm")
    assert not _profile_file_taken(tmp_path, "other")


def _old():
    return ResumeBinding(key="hr", title="HR", profile="config/profile.hr.yaml", professional_role=[1])


def test_binding_uses_all_roles_and_validates_key():
    roles = [{"id": "12", "name": "PM"}, {"id": "13"}, {"id": "12"}]
    binding = _binding("pm", {"headline": "Project manager"}, roles, "Exact title")
    assert binding.profile == "config/profile.pm.local.yaml"
    assert binding.professional_role == [12, 13]
    assert binding.hh_title == "Exact title" and binding.hh_id == ""
    for key in ("bad:key", "a" * 33, "../escape", "profile local", "local", "LOCAL",
                "con", "PRN", "Aux", "nul", "COM1", "com9", "lpt1", "LPT9"):
        with pytest.raises(ValueError):
            _binding(key, {}, roles, "")


def test_binding_reports_windows_reserved_key():
    with pytest.raises(ValueError, match="зарезервированным именем Windows"):
        _binding("con", {}, [], "")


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


def test_delete_archives_files_and_frees_key(tmp_path, monkeypatch):
    ctx = _edit_context(tmp_path)
    monkeypatch.setattr("part_onboard.set_override", Mock())
    (tmp_path / "config").mkdir()
    profile = tmp_path / "config/profile.pm.local.yaml"
    profile.write_text("profile")
    cv = tmp_path / "data/cv/pm"
    cv.mkdir(parents=True)
    (cv / "cv.txt").write_text("cv")
    cb = _edit_callback("profdelok:pm")
    asyncio.run(profile_menu(ctx, cb, "profdelok:pm"))
    archive = next((tmp_path / "data/archive").iterdir())
    assert (archive / profile.name).read_text() == "profile"
    assert (archive / "cv/cv.txt").read_text() == "cv"
    assert not profile.exists() and not _cv_dir_taken(tmp_path, "pm")
    assert [b.key for b in ctx.app.cfg.resumes] == ["hr"]
    assert "Ключ свободен" in cb.message.edit_text.await_args.args[0]


def test_delete_archive_failure_keeps_saved_removal(tmp_path, monkeypatch, caplog):
    ctx = _edit_context(tmp_path)
    override = Mock()
    monkeypatch.setattr("part_onboard.set_override", override)
    def fail(*args):
        raise OSError("archive failed")
    monkeypatch.setattr("part_onboard.execute_profile_archive", fail)
    cb = _edit_callback("profdelok:pm")
    asyncio.run(profile_menu(ctx, cb, "profdelok:pm"))
    assert [b.key for b in ctx.app.cfg.resumes] == ["hr"]
    override.assert_called_once()
    assert "archive failed" in caplog.text
    assert "не удалось архивировать" in cb.message.edit_text.await_args.args[0]
    assert "ключ может быть занят" in cb.message.edit_text.await_args.args[0]


def test_effective_cv_path_modes():
    from core.scoring import effective_cv_path
    binding = _old().model_copy(update={"cv_path": "data/cv/hr/cv.pdf"})
    ctx = SimpleNamespace(app=SimpleNamespace(profiles={}, cfg=SimpleNamespace(
        cv_path="data/cv/local/cv.pdf", resumes=[binding])))
    assert effective_cv_path(ctx, None) == "data/cv/local/cv.pdf"
    ctx.app.profiles = {"hr": object()}
    assert effective_cv_path(ctx, "hr") == "data/cv/hr/cv.pdf"


def _edit_context(tmp_path):
    return SimpleNamespace(app=SimpleNamespace(root=tmp_path, cfg=SimpleNamespace(
        resumes=[_old(), _binding("pm", {}, [], "")], hh=HhCfg()), profile=Profile()),
        notifier=SimpleNamespace(owner_id=125), hh_resume_ids_resolved=False,
        hh_resume_ids_attempts=0, resume_ids={}, db=Mock())


def _edit_callback(action):
    return SimpleNamespace(message=SimpleNamespace(edit_text=AsyncMock(), answer=AsyncMock()),
                           answer=AsyncMock(), data=f"set:{action}")


def test_hh_menu_and_background_pick(tmp_path, monkeypatch):
    from part_hh import runner
    ctx = _edit_context(tmp_path)
    ctx.hh_resume_ids_resolved, ctx.hh_resume_ids_attempts = True, 3
    ctx.resume_ids = {"hr": "old", "pm": "other"}
    ctx.db = Mock()
    ctx.db.get_meta.return_value = json.dumps({"hr": "old", "pm": "other"})
    ctx.app.cfg.resumes[0] = ctx.app.cfg.resumes[0].model_copy(update={"hh_id": "old"})
    override = Mock()
    monkeypatch.setattr("part_onboard.set_override", override)
    monkeypatch.setattr("part_onboard.reload_profiles", lambda app, textgen=None: True)
    cb = _edit_callback("profedit:hr")
    asyncio.run(profile_menu(ctx, cb, "profedit:hr"))
    keyboard = cb.message.edit_text.await_args.kwargs["reply_markup"]
    assert any(b.callback_data == "set:profedit_hh:hr" for row in keyboard.inline_keyboard for b in row)

    async def scenario():
        release = asyncio.Event()
        async def fetch(_ctx):
            await release.wait()
            return [("Exact title", "id")]
        monkeypatch.setattr(runner, "list_hh_resumes", fetch)
        cb = _edit_callback("profedit_hh:hr")
        cb.message.answer.return_value = SimpleNamespace(message_id=99)
        await profile_menu(ctx, cb, "profedit_hh:hr")
        assert _profile_flow[125]["step"] == "profedit_hh_loading"
        release.set()
        await asyncio.sleep(0)
        assert _profile_flow[125]["prompt_id"] == 99
        stale = SimpleNamespace(data="profile:hhpick:0", message=SimpleNamespace(message_id=98), answer=AsyncMock())
        await _profile_callback(ctx, stale)
        assert stale.answer.await_args.kwargs["show_alert"]
        override.assert_not_called()
        message = SimpleNamespace(message_id=99, answer=AsyncMock())
        pick = SimpleNamespace(data="profile:hhpick:0", message=message, answer=AsyncMock())
        await _profile_callback(ctx, pick)
        assert ctx.app.cfg.resumes[0].hh_title == "Exact title"
        assert ctx.app.cfg.resumes[0].hh_id == "id"
        override.assert_called_once_with(["resumes"], [b.model_dump() for b in ctx.app.cfg.resumes])
        assert not ctx.hh_resume_ids_resolved and ctx.hh_resume_ids_attempts == 0
        assert ctx.resume_ids == {"hr": "id", "pm": "other"}
        assert json.loads(ctx.db.set_meta.call_args.args[1]) == {"hr": "id", "pm": "other"}
        assert ctx.db.set_meta.call_args.args[0] == "hh_resume_ids"
        assert "Перезапусти" not in message.answer.await_args.args[0]
    asyncio.run(scenario())


@pytest.mark.parametrize("failure,reason", [("busy", "занят"), ("paused", "паузе"),
                                             ("blocked", "капчи"), ("logged_out", "капчи"),
                                             ("empty", "не найдены"),
                                             ("error", "Ошибка")])
def test_hh_fetch_failure_offers_manual_entry(tmp_path, monkeypatch, failure, reason):
    from part_hh import block, parser, runner
    from part_onboard import _fetch_hh_resumes
    ctx = _edit_context(tmp_path)
    flow = {"step": "profedit_hh_loading", "key": "hr"}
    monkeypatch.setitem(_profile_flow, 125, flow)
    monkeypatch.setattr("part_onboard.set_override", Mock())
    monkeypatch.setattr("part_onboard.reload_profiles", lambda app, textgen=None: True)
    errors = {"busy": runner.HHBusy(), "paused": runner.HHPaused(),
              "blocked": parser.HHBlocked(), "logged_out": parser.HHLoggedOut(),
              "error": RuntimeError("failure")}
    report_block, report_relogin = AsyncMock(), AsyncMock()
    monkeypatch.setattr(block, "report_block", report_block)
    monkeypatch.setattr(block, "report_relogin", report_relogin)
    async def fetch(_ctx):
        if failure != "empty":
            raise errors[failure]
        return []
    monkeypatch.setattr(runner, "list_hh_resumes", fetch)
    message = SimpleNamespace(answer=AsyncMock(), text="  Manual title  ")
    asyncio.run(_fetch_hh_resumes(ctx, message, flow))
    assert reason in message.answer.await_args.args[0]
    assert "Введи точное название" in message.answer.await_args.args[0]
    assert report_block.await_count == (failure == "blocked")
    assert report_relogin.await_count == (failure == "logged_out")
    asyncio.run(_profile_text(ctx, message))
    assert ctx.app.cfg.resumes[0].hh_title == "Manual title"
    assert ctx.app.cfg.resumes[0].hh_id == ""
    assert "Название не сверено с HH" in message.answer.await_args.args[0]


def test_hh_fetch_send_failure_clears_flow(tmp_path, monkeypatch):
    from part_hh import runner
    from part_onboard import _fetch_hh_resumes
    ctx = _edit_context(tmp_path)
    flow = {"step": "profedit_hh_loading", "key": "hr"}
    monkeypatch.setitem(_profile_flow, 125, flow)
    monkeypatch.setattr(runner, "list_hh_resumes", AsyncMock(return_value=[("Title", "id")]))
    message = SimpleNamespace(answer=AsyncMock(side_effect=RuntimeError("send failed")))
    asyncio.run(_fetch_hh_resumes(ctx, message, flow))
    assert 125 not in _profile_flow


def test_list_hh_resumes_busy_does_not_wait():
    from part_hh import runner
    async def scenario():
        async with runner._HH_LOCK:
            with pytest.raises(runner.HHBusy):
                await asyncio.wait_for(runner.list_hh_resumes(None), timeout=0.1)
    asyncio.run(scenario())


def test_edit_title_saves_full_binding_list(tmp_path, monkeypatch):
    ctx = _edit_context(tmp_path)
    override = Mock()
    monkeypatch.setattr("part_onboard.set_override", override)
    asyncio.run(profile_menu(ctx, _edit_callback("profedit_title:hr"), "profedit_title:hr"))
    message = SimpleNamespace(text="Новое название", answer=AsyncMock())
    asyncio.run(_profile_text(ctx, message))
    assert [b.title for b in ctx.app.cfg.resumes] == ["Новое название", "pm"]
    override.assert_called_once_with(["resumes"], [b.model_dump() for b in ctx.app.cfg.resumes])
    assert "при перезапуске бот не поднимется" in message.answer.await_args.args[0]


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


def test_edit_headline_writes_profile(tmp_path, monkeypatch):
    ctx = _edit_context(tmp_path)
    monkeypatch.setattr("part_onboard.reload_profiles", lambda app, textgen=None: True)
    (tmp_path / "config").mkdir()
    path = tmp_path / "config/profile.hr.yaml"
    path.write_text("headline: Old\nsummary: Keep\n", encoding="utf-8")
    asyncio.run(profile_menu(ctx, _edit_callback("profedit_headline:hr"), "profedit_headline:hr"))
    message = SimpleNamespace(text="Новый headline", answer=AsyncMock())
    asyncio.run(_profile_text(ctx, message))
    assert yaml.safe_load(path.read_text(encoding="utf-8")) == {
        "headline": "Новый headline", "summary": "Keep"}
    assert "Профиль изменён" in message.answer.await_args.args[0]


def test_edit_headline_dump_failure_preserves_original(tmp_path, monkeypatch):
    ctx = _edit_context(tmp_path)
    directory = tmp_path / "config"
    directory.mkdir()
    path = directory / "profile.hr.yaml"
    original = "headline: Old\nsummary: Keep\n"
    path.write_text(original, encoding="utf-8")
    asyncio.run(profile_menu(ctx, _edit_callback("profedit_headline:hr"), "profedit_headline:hr"))

    def fail_dump(profile, **kwargs):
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


@pytest.mark.parametrize("content,reload_ok", [("headline: old\nsummary: []\n", True),
                                                ("headline: old\n", False)])
def test_headline_invalid_or_reload_failure_restores_file(tmp_path, monkeypatch, content, reload_ok):
    ctx = _edit_context(tmp_path)
    (tmp_path / "config").mkdir()
    path = tmp_path / "config/profile.hr.yaml"
    path.write_text(content, encoding="utf-8")
    monkeypatch.setattr("part_onboard.reload_profiles", lambda app, textgen=None: reload_ok)
    monkeypatch.setitem(_profile_flow, 125, {"step": "profedit_headline", "key": "hr"})
    message = SimpleNamespace(text="New", answer=AsyncMock())
    asyncio.run(_profile_text(ctx, message))
    assert path.read_text(encoding="utf-8") == content
    assert "изменение отменено" in message.answer.await_args.args[0]


def test_hh_pick_duplicate_and_reload_warning(tmp_path, monkeypatch):
    ctx = _edit_context(tmp_path)
    ctx.db.get_meta.return_value = "{}"
    monkeypatch.setattr("part_onboard.set_override", Mock())
    monkeypatch.setattr("part_onboard.reload_profiles", lambda app, textgen=None: False)
    monkeypatch.setitem(_profile_flow, 125, {"step": "profedit_hh_pick", "key": "hr", "prompt_id": 9,
                                           "entries": [("Same", "one"), ("Same", "two")]})
    message = SimpleNamespace(message_id=9, answer=AsyncMock())
    asyncio.run(_profile_callback(ctx, SimpleNamespace(data="profile:hhpick:1", message=message,
                                                       answer=AsyncMock())))
    assert ctx.app.cfg.resumes[0].hh_id == "two"
    assert ctx.resume_ids["hr"] == "two"
    assert json.loads(ctx.db.set_meta.call_args.args[1])["hr"] == "two"
    assert "несколько резюме" in message.answer.await_args.args[0]
    assert "при перезапуске бот не поднимется" in message.answer.await_args.args[0]


@pytest.mark.parametrize("failure", ["get_meta", "set_meta"])
def test_hh_save_warns_when_cache_update_fails(tmp_path, monkeypatch, caplog, failure):
    ctx = _edit_context(tmp_path)
    ctx.db.get_meta.return_value = "{}"
    getattr(ctx.db, failure).side_effect = OSError("cache failed")
    monkeypatch.setattr("part_onboard.set_override", Mock())
    monkeypatch.setattr("part_onboard.reload_profiles", lambda app, textgen=None: True)
    monkeypatch.setitem(_profile_flow, 125, {"step": "profedit_hh", "key": "hr"})
    message = SimpleNamespace(text="Manual", answer=AsyncMock())
    asyncio.run(_profile_text(ctx, message))
    assert "cache failed" in caplog.text
    assert message.answer.await_args.args[0].endswith(
        " ⚠️ Не удалось обновить кэш ID резюме — после перезапуска может использоваться прежнее резюме; проверь лог.")


@pytest.mark.parametrize("deleted", [False, True])
def test_hh_save_waits_for_run_and_rechecks_profile(tmp_path, monkeypatch, deleted):
    from part_hh import runner
    ctx = _edit_context(tmp_path)
    ctx.db.get_meta.return_value = "{}"
    save = Mock()
    monkeypatch.setattr("part_onboard.set_override", save)
    monkeypatch.setattr("part_onboard.reload_profiles", lambda app, textgen=None: True)
    async def scenario():
        monkeypatch.setitem(_profile_flow, 125, {"step": "profedit_hh", "key": "hr"})
        message = SimpleNamespace(text="Manual", answer=AsyncMock())
        async with runner._HH_LOCK:
            await _profile_text(ctx, message)
            assert 125 not in _profile_flow
            assert "Идёт прогон HH" in message.answer.await_args.args[0]
            save.assert_not_called()
            if deleted:
                ctx.app.cfg.resumes = [ctx.app.cfg.resumes[1]]
        await asyncio.gather(*list(__import__("part_onboard")._bg_tasks))
        if deleted:
            save.assert_not_called()
            assert "Профиль не найден" in message.answer.await_args.args[0]
        else:
            assert ctx.app.cfg.resumes[0].hh_title == "Manual"
            assert "HH-резюме привязано" in message.answer.await_args.args[0]
    asyncio.run(scenario())
