import asyncio
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
import yaml

import part_onboard
from core.cv_store import archive_profile_version
from core.onboard_form import FIELDS, Refs
from part_onboard import form_flow
from part_onboard import form_state as fs


def redo(field, profile):
    draft = fs.new_draft(profile, [], "", [], "")
    draft.update(redo="example", step=fs.STEP_FIELD, field=field)
    return draft


def callback(field, code):
    index = next(i for i, item in enumerate(FIELDS) if item.key == field)
    return f"oform:x:{index}:{code}"


def test_redo_asks_optional_and_prefills_multi():
    profile = {"target_domains": ["fintech"], "contacts": {"email": "a@example.com"},
               "scoring": {"grade": ["senior"]}}
    draft = redo("grade", profile)
    assert fs.check_draft(draft) is draft
    labels = [label for row in fs.field_view(draft, Refs()).rows for label, _ in row]
    assert "✅ Senior" in labels
    assert fs.LABEL_KEEP_CURRENT in labels
    draft["answers"] = {item.key: None for item in FIELDS if item.key not in {"target_domains", "contacts"}}
    assert fs.next_field_key(draft) == "target_domains"
    draft["answers"]["target_domains"] = ["fintech"]
    assert fs.next_field_key(draft) == "contacts"


def test_redo_keep_ignores_toggles_and_missing_value():
    draft = redo("grade", {"scoring": {"grade": ["senior"]}})
    draft["toggles"] = ["lead"]
    draft["return_to_summary"] = True
    result = fs.on_button(draft, callback("grade", "k"), Refs(), None)
    assert result.draft["answers"]["grade"] == ["senior"]
    rebased = fs.final_profile_over({"scoring": {"grade": ["lead"]}}, result.draft, Refs())
    assert rebased["scoring"]["grade"] == ["lead"]
    empty = redo("grade", {})
    assert fs.LABEL_KEEP_CURRENT not in [label for row in fs.field_view(empty, Refs()).rows for label, _ in row]
    assert fs.on_button(empty, callback("grade", "k"), Refs(), None).stale


def test_archive_copy_and_path_safety(tmp_path):
    config = tmp_path / "config"
    config.mkdir()
    source = config / "profile.yaml"
    source.write_text("old", encoding="utf-8")
    archive = archive_profile_version(tmp_path, "example", source, datetime(2026, 1, 2, 3, 4, 5))
    assert archive.name == "example_20260102_030405"
    assert (archive / source.name).read_text(encoding="utf-8") == "old"
    assert source.read_text(encoding="utf-8") == "old"
    with pytest.raises(ValueError):
        archive_profile_version(tmp_path, "../bad", source)
    with pytest.raises(ValueError):
        archive_profile_version(tmp_path, "example", tmp_path / "outside")


def test_redo_finish_rollback_and_archive(tmp_path, monkeypatch):
    config = tmp_path / "config"
    config.mkdir()
    path = config / "profile.yaml"
    path.write_text("headline: old\n", encoding="utf-8")
    binding = SimpleNamespace(key="example", profile="config/profile.yaml", title="Example")
    ctx = SimpleNamespace(app=SimpleNamespace(root=tmp_path, cfg=SimpleNamespace(resumes=[binding])),
                          notifier=SimpleNamespace(owner_id=9), db=SimpleNamespace())
    cb = SimpleNamespace(answer=AsyncMock(), message=SimpleNamespace(answer=AsyncMock(), edit_reply_markup=AsyncMock()))
    monkeypatch.setattr(part_onboard, "_profile_allowed", lambda *args: True)
    monkeypatch.setattr(part_onboard, "_reload_profiles", lambda ctx: False)
    monkeypatch.setattr(form_flow.Profile, "model_validate", lambda value: value)
    monkeypatch.setattr(fs, "final_problems", lambda value: [])
    draft = redo("target_roles", {})
    draft["answers"] = {"target_roles": ["new"]}
    asyncio.run(form_flow._finish_redo(ctx, cb, draft, Refs()))
    assert path.read_text(encoding="utf-8") == "headline: old\n"
    assert next((tmp_path / "data" / "archive").glob("*/profile.yaml")).read_text(encoding="utf-8") == "headline: old\n"


@pytest.mark.parametrize("key", ["kept_current", "original_target_roles", "hh_roles_basis"])
@pytest.mark.parametrize("value", [None, "role", ["role", 1], {"role": "value"}])
def test_redo_rejects_malformed_optional_lists(key, value):
    draft = redo("grade", {})
    assert fs.check_draft(draft) is draft
    draft[key] = ["valid"]
    assert fs.check_draft(draft) is draft
    draft[key] = value
    assert fs.check_draft(draft) is None


@pytest.mark.parametrize("rollback_reload", [False, True])
def test_redo_reports_rollback_reload_result(tmp_path, monkeypatch, caplog, rollback_reload):
    (tmp_path / "config").mkdir()
    path = tmp_path / "config" / "profile.yaml"
    path.write_text("headline: old\n", encoding="utf-8")
    binding = SimpleNamespace(key="example", profile="config/profile.yaml", title="Example")
    ctx = SimpleNamespace(app=SimpleNamespace(root=tmp_path, cfg=SimpleNamespace(resumes=[binding])),
                          notifier=SimpleNamespace(owner_id=9), db=None)
    cb = SimpleNamespace(answer=AsyncMock(), message=SimpleNamespace(answer=AsyncMock()))
    reload_results = iter([False, rollback_reload])
    monkeypatch.setattr(part_onboard, "_profile_allowed", lambda *args: True)
    monkeypatch.setattr(part_onboard, "_reload_profiles", lambda ctx: next(reload_results))
    monkeypatch.setattr(form_flow.Profile, "model_validate", lambda value: value)
    monkeypatch.setattr(fs, "final_problems", lambda value: [])
    asyncio.run(form_flow._finish_redo(ctx, cb, redo("grade", {}), Refs()))
    assert path.read_text(encoding="utf-8") == "headline: old\n"
    message = cb.answer.await_args.args[0]
    if rollback_reload:
        assert "ничего не изменено" in message
    else:
        assert "Не удалось восстановить профиль" in message
        assert "Could not reload restored profile" in caplog.text


def test_redo_marker_does_not_claim_existing_binding(monkeypatch):
    draft = redo("grade", {})
    draft["applied"] = "example"
    monkeypatch.setattr(form_flow, "load_draft", lambda db: ("ok", draft))
    ctx = SimpleNamespace(db=None)
    assert form_flow.load_active(ctx) == ("ok", draft, None)


def test_redo_success_and_archive_failure(tmp_path, monkeypatch):
    config = tmp_path / "config"
    config.mkdir()
    path = config / "profile.yaml"
    path.write_text("headline: old\n", encoding="utf-8")
    binding = SimpleNamespace(key="example", profile="config/profile.yaml", title="Example",
                              cv_path="data/cv/example/cv.txt", professional_role=[11], hh_id="123")
    db = SimpleNamespace(delete_meta=lambda key: None)
    ctx = SimpleNamespace(app=SimpleNamespace(root=tmp_path, cfg=SimpleNamespace(resumes=[binding])),
                          notifier=SimpleNamespace(owner_id=9), db=db)
    cb = SimpleNamespace(answer=AsyncMock(), message=SimpleNamespace(answer=AsyncMock(), edit_reply_markup=AsyncMock()))
    monkeypatch.setattr(part_onboard, "_profile_allowed", lambda *args: True)
    monkeypatch.setattr(part_onboard, "_reload_profiles", lambda ctx: True)
    monkeypatch.setattr(form_flow.Profile, "model_validate", lambda value: value)
    monkeypatch.setattr(fs, "final_problems", lambda value: [])
    draft = redo("target_roles", {})
    draft["answers"] = {"target_roles": ["new"]}
    asyncio.run(form_flow._finish_redo(ctx, cb, draft, Refs()))
    assert "new" in path.read_text(encoding="utf-8")
    assert next((tmp_path / "data" / "archive").glob("*/profile.yaml")).read_text(encoding="utf-8") == "headline: old\n"
    assert (binding.cv_path, binding.professional_role, binding.hh_id) == ("data/cv/example/cv.txt", [11], "123")
    monkeypatch.setattr(form_flow, "archive_profile_version", lambda *args: (_ for _ in ()).throw(OSError()))
    before = path.read_text(encoding="utf-8")
    draft["answers"]["target_roles"] = ["other"]
    asyncio.run(form_flow._finish_redo(ctx, cb, draft, Refs()))
    assert path.read_text(encoding="utf-8") == before


def test_redo_rebases_kept_and_entered_values_on_current_file(tmp_path, monkeypatch):
    (tmp_path / "config").mkdir()
    path = tmp_path / "config" / "profile.yaml"
    path.write_text("headline: edited\ntarget_roles: [current]\nscoring:\n  grade: [lead]\n", encoding="utf-8")
    binding = SimpleNamespace(key="example", profile="config/profile.yaml", title="Example")
    ctx = SimpleNamespace(app=SimpleNamespace(root=tmp_path, cfg=SimpleNamespace(resumes=[binding])),
                          notifier=SimpleNamespace(owner_id=123987), db=SimpleNamespace(delete_meta=lambda key: None))
    cb = SimpleNamespace(answer=AsyncMock(), message=SimpleNamespace(answer=AsyncMock(), edit_reply_markup=AsyncMock()))
    draft = redo("target_roles", {"headline": "old", "target_roles": ["old"], "scoring": {"grade": ["senior"]}})
    draft["return_to_summary"] = True
    draft = fs.on_button(draft, callback("target_roles", "c"), Refs(), None).draft
    draft["answers"]["grade"] = ["middle"]
    monkeypatch.setattr(part_onboard, "_profile_allowed", lambda *args: True)
    monkeypatch.setattr(part_onboard, "_reload_profiles", lambda ctx: True)
    monkeypatch.setattr(form_flow.Profile, "model_validate", lambda value: value)
    monkeypatch.setattr(fs, "final_problems", lambda value: [])
    asyncio.run(form_flow._finish_redo(ctx, cb, draft, Refs()))
    saved = yaml.safe_load(path.read_text(encoding="utf-8"))
    assert saved["headline"] == "edited"
    assert saved["target_roles"] == ["current"]
    assert saved["scoring"]["grade"] == ["middle"]
    archived = next((tmp_path / "data" / "archive").glob("*/profile.yaml"))
    assert yaml.safe_load(archived.read_text(encoding="utf-8"))["target_roles"] == ["current"]


def test_redo_rejects_invalid_current_profile_before_archive(tmp_path, monkeypatch):
    (tmp_path / "config").mkdir()
    path = tmp_path / "config" / "profile.yaml"
    path.write_text("headline: current\n", encoding="utf-8")
    binding = SimpleNamespace(key="example", profile="config/profile.yaml", title="Example")
    ctx = SimpleNamespace(app=SimpleNamespace(root=tmp_path, cfg=SimpleNamespace(resumes=[binding])),
                          notifier=SimpleNamespace(owner_id=123988), db=None)
    cb = SimpleNamespace(answer=AsyncMock(), message=SimpleNamespace(answer=AsyncMock()))
    monkeypatch.setattr(part_onboard, "_profile_allowed", lambda *args: True)
    monkeypatch.setattr(form_flow.Profile, "model_validate", lambda value: (_ for _ in ()).throw(ValueError()))
    asyncio.run(form_flow._finish_redo(ctx, cb, redo("grade", {}), Refs()))
    assert path.read_text(encoding="utf-8") == "headline: current\n"
    assert not (tmp_path / "data" / "archive").exists()


def test_redo_summary_and_reroles_callback(monkeypatch):
    draft = redo("grade", {})
    draft["step"] = fs.STEP_SUMMARY
    draft["hh_roles"] = [{"id": 156, "name": "156"}]
    draft["hh_roles_source"] = "fallback"
    view = fs.summary_view(draft, Refs())
    assert "Роли HH не изменятся" in view.text
    assert "156" not in view.text
    assert "⚠️" not in view.text
    assert not any(data.startswith(fs.CB_REROLES) for row in view.rows for _, data in row)
    monkeypatch.setattr(form_flow, "load_active", lambda ctx: ("ok", draft, None))
    monkeypatch.setattr(form_flow, "build_refs", lambda cfg: Refs())
    stale = AsyncMock()
    reroles = AsyncMock()
    monkeypatch.setattr(form_flow, "_stale", stale)
    monkeypatch.setattr(form_flow, "_reroles", reroles)
    ctx = SimpleNamespace(notifier=SimpleNamespace(owner_id=567891), app=SimpleNamespace(cfg=None), db=None)
    cb = SimpleNamespace(data=f"{fs.CB_REROLES}:{draft['id']}", message=SimpleNamespace(), answer=AsyncMock())
    asyncio.run(form_flow.on_callback(ctx, cb))
    stale.assert_awaited_once()
    reroles.assert_not_awaited()


def test_redo_start_does_not_create_fake_hh_roles(tmp_path, monkeypatch):
    path = tmp_path / "profile.yaml"
    path.write_text("headline: Example\n", encoding="utf-8")
    binding = SimpleNamespace(key="example", profile="profile.yaml", professional_role=[156, 69])
    ctx = SimpleNamespace(app=SimpleNamespace(root=tmp_path, cfg=SimpleNamespace(resumes=[binding])),
                          notifier=SimpleNamespace(owner_id=567892), db=None)
    cb = SimpleNamespace(message=SimpleNamespace(), answer=AsyncMock())
    saved = []
    monkeypatch.setattr(form_flow, "load_active", lambda ctx: ("none", None, None))
    monkeypatch.setattr(form_flow, "build_refs", lambda cfg: Refs())
    monkeypatch.setattr(form_flow, "_assist", lambda *args: None)
    monkeypatch.setattr(fs, "start", lambda draft, refs, assist: SimpleNamespace(draft=draft, messages=[]))
    monkeypatch.setattr(form_flow, "save_draft", lambda db, draft: saved.append(draft))
    monkeypatch.setattr(form_flow, "_send", AsyncMock())
    asyncio.run(form_flow.start_redo(ctx, cb, "example"))
    assert saved[0]["hh_roles"] == []
    assert saved[0]["hh_role_names"] == []


def test_redo_question_wording_preserves_prefill():
    draft = redo("target_roles", {"target_roles": ["Designer"]})
    text = fs.field_view(draft, Refs()).text
    assert "Сейчас: Designer" in text
    assert "Оставить как есть" in text
    assert "Из резюме я понял" not in text


def test_redo_selects_roles_once_and_preserves_on_failure(monkeypatch):
    from unittest.mock import Mock

    draft = redo("target_roles", {"target_roles": ["Designer"]})
    draft.update(step=fs.STEP_SUMMARY, field=None, original_target_roles=["Designer"])
    ctx = SimpleNamespace(textgen=None)
    select = Mock(return_value={"roles": [{"id": 7, "name": "Analyst"}], "source": "llm"})
    monkeypatch.setattr(form_flow, "select_hh_roles", select)
    result = fs.Result(draft, [])
    asyncio.run(form_flow._select_redo_summary(ctx, result, Refs()))
    select.assert_not_called()
    assert "не изменятся" in fs.summary_view(draft, Refs()).text
    draft["answers"]["target_roles"] = ["Analyst"]
    asyncio.run(form_flow._select_redo_summary(ctx, result, Refs()))
    asyncio.run(form_flow._select_redo_summary(ctx, result, Refs()))
    select.assert_called_once_with(["Analyst"], [], None)
    assert "Роли HH: Analyst" in result.messages[0].text
    draft["answers"]["target_roles"] = ["Other"]
    select.return_value = {"roles": [], "source": "unavailable"}
    asyncio.run(form_flow._select_redo_summary(ctx, result, Refs()))
    assert not draft["hh_roles"]
    assert "прежние роли сохранятся" in result.messages[0].text


def test_redo_finish_confirms_selected_roles_before_finishing(monkeypatch):
    from unittest.mock import Mock

    draft = redo("target_roles", {"target_roles": ["Designer"]})
    draft.update(step=fs.STEP_SUMMARY, original_target_roles=["Designer"],
                 answers={"target_roles": ["Analyst"]})
    ctx = SimpleNamespace(notifier=SimpleNamespace(owner_id=567895), app=SimpleNamespace(cfg=None),
                          db=None, textgen=None)
    cb = SimpleNamespace(data=f"{fs.CB_FINISH}:{draft['id']}", message=SimpleNamespace(), answer=AsyncMock())
    monkeypatch.setattr(form_flow, "load_active", lambda ctx: ("ok", draft, None))
    monkeypatch.setattr(form_flow, "build_refs", lambda cfg: Refs())
    select = Mock(return_value={"roles": [{"id": 7, "name": "Analyst"}], "source": "llm"})
    monkeypatch.setattr(form_flow, "select_hh_roles", select)
    save = Mock()
    monkeypatch.setattr(form_flow, "save_draft", save)
    send, drop, finish = AsyncMock(), AsyncMock(), AsyncMock()
    monkeypatch.setattr(form_flow, "_send", send)
    monkeypatch.setattr(form_flow, "_drop_buttons", drop)
    monkeypatch.setattr(form_flow, "_finish", finish)

    asyncio.run(form_flow.on_callback(ctx, cb))
    select.assert_called_once_with(["Analyst"], [], None)
    save.assert_called_once_with(ctx.db, draft)
    cb.answer.assert_awaited_once()
    drop.assert_awaited_once_with(cb)
    assert "Роли HH: Analyst" in send.await_args.args[1][0].text
    finish.assert_not_awaited()

    asyncio.run(form_flow.on_callback(ctx, cb))
    select.assert_called_once()
    finish.assert_awaited_once_with(ctx, cb, draft, Refs())


@pytest.mark.parametrize("source,roles", [
    ("unavailable", []), ("fallback", []),
    ("fallback", [{"id": 7, "name": "Analyst"}]),
    ("llm", [{"id": 7, "name": "Analyst"}]),
])
def test_redo_summary_has_one_honest_hh_line(source, roles):
    draft = redo("target_roles", {"target_roles": ["Designer"]})
    draft.update(step=fs.STEP_SUMMARY, original_target_roles=["Designer"],
                 answers={"target_roles": ["Analyst"]}, hh_roles=roles, hh_roles_source=source)
    before = fs.summary_view(draft, Refs()).text
    assert "Роли HH будут подобраны." in before
    assert "Не удалось подобрать роли HH" not in before
    assert "⚠️" not in before
    draft["hh_roles_basis"] = ["Analyst"]
    view = fs.summary_view(draft, Refs())
    hh_lines = [line for line in view.text.splitlines() if "роли HH" in line or "Роли HH" in line]
    assert hh_lines == (["Роли HH: Analyst"] if roles else
                        ["Не удалось подобрать роли HH; прежние роли сохранятся."])
    warning = "⚠️ Нейросеть не ответила — роли подобраны запасным поиском, проверь"
    assert view.text.splitlines().count(warning) == (1 if source == "fallback" and roles else 0)
    if source != "fallback" or not roles:
        assert "⚠️" not in view.text
    assert f"{fs.CB_REROLES}:{draft['id']}" in [data for row in view.rows for _, data in row]


@pytest.mark.parametrize("data", [fs.CB_REROLES, f"{fs.CB_REROLES}:old"])
def test_old_reroles_never_selects(monkeypatch, data):
    draft = redo("target_roles", {"target_roles": ["Designer"]})
    draft.update(step=fs.STEP_SUMMARY, original_target_roles=["Designer"], answers={"target_roles": ["Analyst"]})
    ctx = SimpleNamespace(notifier=SimpleNamespace(owner_id=567893), app=SimpleNamespace(cfg=None), db=None)
    cb = SimpleNamespace(data=data, message=SimpleNamespace(), answer=AsyncMock())
    monkeypatch.setattr(form_flow, "load_active", lambda ctx: ("ok", draft, None))
    monkeypatch.setattr(form_flow, "build_refs", lambda cfg: Refs())
    select = AsyncMock()
    monkeypatch.setattr(form_flow, "_select_redo_summary", select)
    send = AsyncMock()
    monkeypatch.setattr(form_flow, "_send", send)
    asyncio.run(form_flow.on_callback(ctx, cb))
    cb.answer.assert_awaited_once_with(fs.TEXT_STALE, show_alert=True)
    select.assert_not_awaited()
    assert "Роли HH будут подобраны." in send.await_args.args[1][0].text


@pytest.mark.parametrize("data", [fs.CB_CONTINUE, fs.CB_BACK, f"{fs.CB_FINISH}:old"])
def test_resume_or_stale_summary_selects_and_saves(monkeypatch, data):
    draft = redo("target_roles", {"target_roles": ["Designer"]})
    draft.update(step=fs.STEP_SUMMARY, original_target_roles=["Designer"], answers={"target_roles": ["Analyst"]})
    ctx = SimpleNamespace(notifier=SimpleNamespace(owner_id=567894), app=SimpleNamespace(cfg=None), db=None,
                          textgen=None)
    cb = SimpleNamespace(data=data, message=SimpleNamespace(), answer=AsyncMock())
    monkeypatch.setattr(form_flow, "load_active", lambda ctx: ("ok", draft, None))
    monkeypatch.setattr(form_flow, "build_refs", lambda cfg: Refs())
    monkeypatch.setattr(form_flow, "select_hh_roles", lambda *args: {"roles": [], "source": "unavailable"})
    saved = []
    monkeypatch.setattr(form_flow, "save_draft", lambda db, value: saved.append(value.copy()))
    send = AsyncMock()
    monkeypatch.setattr(form_flow, "_send", send)
    monkeypatch.setattr(form_flow, "_drop_buttons", AsyncMock())
    asyncio.run(form_flow.on_callback(ctx, cb))
    assert saved[0]["hh_roles_basis"] == ["Analyst"]
    assert "Не удалось подобрать роли HH; прежние роли сохранятся." in send.await_args.args[1][0].text


def test_redo_finish_saves_and_rolls_back_roles(tmp_path, monkeypatch):
    (tmp_path / "config").mkdir()
    path = tmp_path / "config" / "profile.example.local.yaml"
    path.write_text("headline: old\n", encoding="utf-8")
    from core.config import ResumeBinding
    binding = ResumeBinding(key="example", title="Example", profile="config/profile.example.local.yaml",
                            professional_role=[11])
    cfg = SimpleNamespace(resumes=[binding])
    ctx = SimpleNamespace(app=SimpleNamespace(root=tmp_path, cfg=cfg),
                          notifier=SimpleNamespace(owner_id=9), db=SimpleNamespace(delete_meta=lambda key: None))
    cb = SimpleNamespace(answer=AsyncMock(), message=SimpleNamespace(answer=AsyncMock(), edit_reply_markup=AsyncMock()))
    monkeypatch.setattr(part_onboard, "_profile_allowed", lambda *args: True)
    monkeypatch.setattr(part_onboard, "_save_resumes", lambda cfg, values: setattr(cfg, "resumes", values))
    monkeypatch.setattr(form_flow.Profile, "model_validate", lambda value: value)
    monkeypatch.setattr(fs, "final_problems", lambda value: [])
    draft = redo("target_roles", {"target_roles": ["Old"]})
    draft.update(original_target_roles=["Old"], hh_roles=[{"id": 7, "name": "New"}])
    draft["answers"] = {"target_roles": ["New"]}
    monkeypatch.setattr(part_onboard, "_reload_profiles", lambda ctx: False)
    asyncio.run(form_flow._finish_redo(ctx, cb, draft, Refs()))
    assert path.read_text(encoding="utf-8") == "headline: old\n"
    assert cfg.resumes[0].professional_role == [11]
    monkeypatch.setattr(part_onboard, "_reload_profiles", lambda ctx: True)
    asyncio.run(form_flow._finish_redo(ctx, cb, draft, Refs()))
    assert cfg.resumes[0].professional_role == [7]
    assert "New" in path.read_text(encoding="utf-8")
    assert len(list((tmp_path / "data" / "archive").iterdir())) == 2


def test_start_redo_clears_pending_profile_edit(monkeypatch):
    owner = 99871
    ctx = SimpleNamespace(notifier=SimpleNamespace(owner_id=owner),
                          app=SimpleNamespace(root=".", cfg=SimpleNamespace(resumes=[SimpleNamespace(key="example")])))
    cb = SimpleNamespace(answer=AsyncMock())
    part_onboard._profile_flow[owner] = {"step": "title", "key": "example"}
    monkeypatch.setattr(part_onboard, "_profile_allowed", lambda *args: True)
    start = AsyncMock()
    monkeypatch.setattr(form_flow, "start_redo", start)
    asyncio.run(part_onboard.profile_menu(ctx, cb, "profredo:example"))
    assert owner not in part_onboard._profile_flow
    start.assert_awaited_once_with(ctx, cb, "example")
