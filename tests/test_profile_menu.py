import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
import yaml

from core.config import HhCfg, HhSearchCfg, Profile, ResumeBinding
from core.scoring import build_hh_search
from part_onboard import (
    _binding,
    _cv_dir_taken,
    _delete_binding,
    _profile_allowed,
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


def test_profile_review_explains_missing_roles(monkeypatch):
    from part_onboard import _profile_review

    ctx = SimpleNamespace(notifier=SimpleNamespace(owner_id=123))
    monkeypatch.setitem(_profile_flow, 123, {"step": "hh_title", "key": "pm",
                                            "data": {"headline": "PM"}, "roles": [],
                                            "cv_name": "cv.txt"})
    message = SimpleNamespace(answer=AsyncMock(return_value=SimpleNamespace(message_id=5)))
    asyncio.run(_profile_review(ctx, message, ""))
    assert ("⚠️ Не подобраны: на HH профиль не ищется, пока не добавишь роли — /panel → HH → 👔 Роли"
            in message.answer.await_args.args[0])
    assert '/addrole' not in message.answer.await_args.args[0]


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


def test_extract_profile_selects_roles_from_target_and_hints(monkeypatch):
    import part_onboard

    data = {"target_roles": ["QA Engineer"], "hh_role_names": ["QA"]}
    monkeypatch.setattr(part_onboard, "read_cv", lambda path: "CV")
    monkeypatch.setattr(part_onboard, "extract_from_cv", lambda cv, gen: data)
    select = Mock(return_value=[{"id": 1, "name": "Тестировщик"}])
    monkeypatch.setattr(part_onboard, "select_hh_roles", select)
    gen = object()
    assert part_onboard._extract_profile("cv", gen) == (data, select.return_value)
    select.assert_called_once_with(["QA Engineer"], ["QA"], gen)


def test_add_confirm_persists_full_list_and_searches_both(tmp_path, monkeypatch):
    (tmp_path / "config").mkdir()
    cfg = SimpleNamespace(resumes=[_old()])
    ctx = SimpleNamespace(app=SimpleNamespace(root=tmp_path, cfg=cfg, profile=Profile()),
                          notifier=SimpleNamespace(owner_id=123))
    override = Mock()
    monkeypatch.setattr("part_onboard.set_override", override)
    monkeypatch.setattr("part_onboard.reload_profiles", lambda app, textgen=None: True)
    _profile_flow[123] = {"step": "review", "review_id": 5, "key": "pm",
                          "data": {"headline": "PM", "filter_keywords": ["project manager"],
                                   "role_exclude": ["sales"]}, "hh_title": "PM CV",
                          "roles": [{"id": "2", "name": "PM"}],
                          "cv_name": "Резюме.docx", "cv_bytes": b"cv"}
    cb = SimpleNamespace(data="profile:apply", message=SimpleNamespace(message_id=5, edit_text=AsyncMock()),
                         answer=AsyncMock())
    asyncio.run(_profile_callback(ctx, cb))
    assert [b.key for b in cfg.resumes] == ["hr", "pm"]
    override.assert_called_once_with(["resumes"], [b.model_dump() for b in cfg.resumes])
    assert (tmp_path / "config/profile.pm.local.yaml").is_file()
    saved = yaml.safe_load((tmp_path / "config/profile.pm.local.yaml").read_text(encoding="utf-8"))
    assert Profile.model_validate(saved).filter_keywords == ["project manager"]
    assert saved['role_exclude'] == ['sales']
    assert (tmp_path / "data/cv/pm/Резюме.docx").read_bytes() == b"cv"
    assert cfg.resumes[1].cv_path == "data/cv/pm/Резюме.docx"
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


def test_existing_cv_directory_blocks_key_and_apply(tmp_path, monkeypatch):
    (tmp_path / "config").mkdir()
    cv_dir = tmp_path / "data/cv/pm"
    cv_dir.mkdir(parents=True)
    (cv_dir / "old.txt").write_bytes(b"old")
    cfg = SimpleNamespace(resumes=[_old()])
    ctx = SimpleNamespace(app=SimpleNamespace(root=tmp_path, cfg=cfg, profile=Profile()),
                          notifier=SimpleNamespace(owner_id=123))
    flow = {"step": "key", "data": {}, "roles": [], "cv_name": "new.txt", "cv_bytes": b"new"}
    monkeypatch.setitem(_profile_flow, 123, flow)
    msg = SimpleNamespace(text="pm", answer=AsyncMock())
    asyncio.run(_profile_text(ctx, msg))
    assert flow["step"] == "key"
    flow.update(step="review", key="pm", hh_title="", review_id=5)
    cb = SimpleNamespace(data="profile:apply", message=SimpleNamespace(message_id=5, answer=AsyncMock()),
                         answer=AsyncMock())
    asyncio.run(_profile_callback(ctx, cb))
    assert flow["step"] == "key"
    assert (cv_dir / "old.txt").read_bytes() == b"old"


@pytest.mark.parametrize("filename", ["profile.pm.yaml", "profile.pm.local.yaml"])
def test_existing_profile_file_blocks_key_and_apply(tmp_path, monkeypatch, filename):
    directory = tmp_path / "config"
    directory.mkdir()
    path = directory / filename
    path.write_text("existing", encoding="utf-8")
    ctx = SimpleNamespace(app=SimpleNamespace(root=tmp_path, cfg=SimpleNamespace(resumes=[_old()]),
                                              profile=Profile()),
                          notifier=SimpleNamespace(owner_id=123))
    flow = {"step": "key", "data": {}, "roles": [], "cv_name": "cv.txt", "cv_bytes": b"cv"}
    monkeypatch.setitem(_profile_flow, 123, flow)
    asyncio.run(_profile_text(ctx, SimpleNamespace(text="pm", answer=AsyncMock())))
    assert flow["step"] == "key"
    flow.update(step="review", key="pm", hh_title="", review_id=5)
    cb = SimpleNamespace(data="profile:apply", message=SimpleNamespace(message_id=5, answer=AsyncMock()),
                         answer=AsyncMock())
    asyncio.run(_profile_callback(ctx, cb))
    assert flow["step"] == "key"
    assert path.read_text(encoding="utf-8") == "existing"


def test_profile_save_failure_rolls_back(tmp_path, monkeypatch):
    (tmp_path / "config").mkdir()
    cfg = SimpleNamespace(resumes=[_old()])
    ctx = SimpleNamespace(app=SimpleNamespace(root=tmp_path, cfg=cfg, profile=Profile()),
                          notifier=SimpleNamespace(owner_id=123))
    monkeypatch.setitem(_profile_flow, 123, {"step": "review", "review_id": 5, "key": "pm",
                        "data": {}, "roles": [], "hh_title": "", "cv_name": "cv.txt", "cv_bytes": b"cv"})
    save = Mock(side_effect=[OSError("failed"), None])
    monkeypatch.setattr("part_onboard._save_resumes", save)
    cb = SimpleNamespace(data="profile:apply", message=SimpleNamespace(message_id=5), answer=AsyncMock())
    asyncio.run(_profile_callback(ctx, cb))
    assert not (tmp_path / "config/profile.pm.local.yaml").exists()
    assert not (tmp_path / "data/cv/pm").exists()
    assert save.call_count == 2
    cb.answer.assert_awaited_once()


def test_rollback_continues_after_cv_unlink_failure(tmp_path, monkeypatch, caplog):
    from pathlib import Path

    (tmp_path / "config").mkdir()
    ctx = SimpleNamespace(app=SimpleNamespace(root=tmp_path, cfg=SimpleNamespace(resumes=[_old()]), profile=Profile()),
                          notifier=SimpleNamespace(owner_id=123))
    monkeypatch.setitem(_profile_flow, 123, {"step": "review", "review_id": 5, "key": "pm",
                        "data": {}, "roles": [], "hh_title": "", "cv_name": "cv.txt", "cv_bytes": b"cv"})
    fail_save = Mock(side_effect=[RuntimeError("original failure"), None])
    original_unlink = Path.unlink
    def fail_cv_unlink(path, *args, **kwargs):
        if path.name == "cv.txt":
            raise OSError("unlink failed")
        return original_unlink(path, *args, **kwargs)
    monkeypatch.setattr("part_onboard._save_resumes", fail_save)
    monkeypatch.setattr(Path, "unlink", fail_cv_unlink)
    cb = SimpleNamespace(data="profile:apply", message=SimpleNamespace(message_id=5), answer=AsyncMock())
    asyncio.run(_profile_callback(ctx, cb))
    assert not (tmp_path / "config/profile.pm.local.yaml").exists()
    assert "original failure" in caplog.text and "unlink failed" in caplog.text
    assert cb.answer.await_args.kwargs["show_alert"]


@pytest.mark.parametrize("failure", ["save", "reload"])
def test_add_failed_restore_preserves_files(tmp_path, monkeypatch, caplog, failure):
    (tmp_path / "config").mkdir()
    ctx = _edit_context(tmp_path)
    monkeypatch.setitem(_profile_flow, 125, {"step": "review", "review_id": 5, "key": "new",
                        "data": {}, "roles": [], "hh_title": "", "cv_name": "cv.txt", "cv_bytes": b"cv"})
    save = Mock(side_effect=[OSError("save failed") if failure == "save" else None,
                             OSError("restore failed")])
    monkeypatch.setattr("part_onboard._save_resumes", save)
    monkeypatch.setattr("part_onboard.reload_profiles", lambda app, textgen=None: False)
    cb = SimpleNamespace(data="profile:apply", message=SimpleNamespace(message_id=5), answer=AsyncMock())
    asyncio.run(_profile_callback(ctx, cb))
    assert save.call_count == 2
    assert (tmp_path / "config/profile.new.local.yaml").is_file()
    assert (tmp_path / "data/cv/new/cv.txt").read_bytes() == b"cv"
    assert "restore failed" in caplog.text
    assert cb.answer.await_args.args[0] == "Откат не завершён: профиль мог остаться в настройках; проверь лог."
    assert cb.answer.await_args.kwargs["show_alert"]


def test_add_failure_before_save_cleans_up_without_restoring_list(tmp_path, monkeypatch):
    (tmp_path / "config").mkdir()
    ctx = _edit_context(tmp_path)
    monkeypatch.setitem(_profile_flow, 125, {"step": "review", "review_id": 5, "key": "new",
                        "data": {}, "roles": [], "hh_title": "", "cv_name": "cv.txt", "cv_bytes": b"cv"})
    save = Mock()
    monkeypatch.setattr("part_onboard._save_resumes", save)
    monkeypatch.setattr("part_onboard.write_cv_atomic", Mock(side_effect=OSError("write failed")))
    cb = SimpleNamespace(data="profile:apply", message=SimpleNamespace(message_id=5), answer=AsyncMock())
    asyncio.run(_profile_callback(ctx, cb))
    save.assert_not_called()
    assert not (tmp_path / "config/profile.new.local.yaml").exists()
    assert not (tmp_path / "data/cv/new").exists()
    assert cb.answer.await_args.args[0] == "Не удалось сохранить профиль; проверь лог и файл профиля."


@pytest.mark.parametrize("failing", ["cv_target", "cv_rel_path", "_binding", "_cv_dir_taken"])
def test_profile_apply_guards_path_errors(tmp_path, monkeypatch, caplog, failing):
    (tmp_path / "config").mkdir()
    ctx = SimpleNamespace(app=SimpleNamespace(root=tmp_path, cfg=SimpleNamespace(resumes=[_old()]), profile=Profile()),
                          notifier=SimpleNamespace(owner_id=123))
    monkeypatch.setitem(_profile_flow, 123, {"step": "review", "review_id": 5, "key": "pm",
                        "data": {}, "roles": [], "hh_title": "", "cv_name": "cv.txt", "cv_bytes": b"cv"})
    def fail(*args):
        raise OSError("path failure")
    monkeypatch.setattr("part_onboard." + failing, fail)
    cb = SimpleNamespace(data="profile:apply", message=SimpleNamespace(message_id=5), answer=AsyncMock())
    asyncio.run(_profile_callback(ctx, cb))
    assert cb.answer.await_args.args[0] == "Не удалось сохранить профиль; проверь лог и файл профиля."
    assert cb.answer.await_args.kwargs["show_alert"] and "path failure" in caplog.text


def test_key_step_guards_cv_directory_error(tmp_path, monkeypatch, caplog):
    ctx = SimpleNamespace(app=SimpleNamespace(root=tmp_path, cfg=SimpleNamespace(resumes=[_old()]), profile=Profile()),
                          notifier=SimpleNamespace(owner_id=123))
    flow = {"step": "key", "data": {}, "roles": []}
    monkeypatch.setitem(_profile_flow, 123, flow)
    def fail(*args):
        raise OSError("directory failure")
    monkeypatch.setattr("part_onboard._cv_dir_taken", fail)
    msg = SimpleNamespace(text="pm", answer=AsyncMock())
    asyncio.run(_profile_text(ctx, msg))
    assert flow["step"] == "key" and "ключ" in msg.answer.await_args.args[0]
    assert "directory failure" in caplog.text


def test_effective_cv_path_modes():
    from core.scoring import effective_cv_path
    binding = _old().model_copy(update={"cv_path": "data/cv/hr/cv.pdf"})
    ctx = SimpleNamespace(app=SimpleNamespace(profiles={}, cfg=SimpleNamespace(
        cv_path="data/cv/local/cv.pdf", resumes=[binding])))
    assert effective_cv_path(ctx, None) == "data/cv/local/cv.pdf"
    ctx.app.profiles = {"hr": object()}
    assert effective_cv_path(ctx, "hr") == "data/cv/hr/cv.pdf"


def test_single_mode_guard_prevents_confirmation(tmp_path, monkeypatch):
    (tmp_path / "config").mkdir()
    (tmp_path / "config/profile.local.yaml").write_text("original", encoding="utf-8")
    cfg = SimpleNamespace(resumes=[_old()])
    ctx = SimpleNamespace(app=SimpleNamespace(root=tmp_path, cfg=cfg, profile=Profile()),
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


def test_add_invalid_and_reload_failure_roll_back(tmp_path, monkeypatch):
    (tmp_path / "config").mkdir()
    ctx = _edit_context(tmp_path)
    saved = Mock()
    monkeypatch.setattr("part_onboard.set_override", saved)
    cb = SimpleNamespace(data="profile:apply", message=SimpleNamespace(message_id=5, edit_text=AsyncMock()),
                         answer=AsyncMock())
    flow = {"step": "review", "review_id": 5, "key": "new", "data": {}, "roles": [],
            "hh_title": "", "cv_name": "cv.txt", "cv_bytes": b"cv"}
    monkeypatch.setitem(_profile_flow, 125, flow)
    monkeypatch.setattr("part_onboard.build_profile_yaml", lambda *args: {"headline": []})
    asyncio.run(_profile_callback(ctx, cb))
    saved.assert_not_called()
    assert not (tmp_path / "config/profile.new.local.yaml").exists()
    assert "изменение отменено" in cb.answer.await_args.args[0]
    monkeypatch.setattr("part_onboard.build_profile_yaml", lambda *args: {"headline": "OK"})
    monkeypatch.setattr("part_onboard.reload_profiles", lambda app, textgen=None: False)
    asyncio.run(_profile_callback(ctx, cb))
    assert [b.key for b in ctx.app.cfg.resumes] == ["hr", "pm"]
    assert saved.call_args.args[1] == [b.model_dump() for b in ctx.app.cfg.resumes]
    assert not (tmp_path / "config/profile.new.local.yaml").exists()
    assert not (tmp_path / "data/cv/new/cv.txt").exists()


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
