import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

from core.onboard_form import FIELDS, Refs
from core.scoring_v2 import EMPLOYMENTS, FORMAT_CHOICES
from part_onboard import form_flow
from part_onboard import form_state as fs


def draft_for(key, profile=None):
    draft = fs.new_draft(profile or {}, [], "", [], "cv.txt")
    draft.update(step=fs.STEP_FIELD, field=key)
    return draft


def button(key, kind, value):
    index = next(i for i, item in enumerate(FIELDS) if item.key == key)
    return f"oform:{kind}:{index}:{value}"


def labels(view):
    return [label for row in view.rows for label, _ in row]


def test_prefill_toggle_next_and_old_draft():
    refs = Refs()
    draft = draft_for("grade", {"scoring": {"grade": ["senior"]}})
    assert fs.check_draft(draft) is draft
    assert "✅ Senior" in labels(fs.field_view(draft, refs))
    result = fs.on_button(draft, button("grade", "o", 4), refs, None)
    assert result.edit and result.draft["field"] == "grade"
    assert result.draft["toggles"] == ["senior", "lead"]
    assert not result.draft["attempts"]
    result = fs.on_button(result.draft, button("grade", "x", "next"), refs, None)
    assert result.draft["answers"]["grade"] == ["senior", "lead"]
    assert result.draft["field"] != "grade"


def test_empty_stale_text_and_fix():
    refs = Refs()
    draft = draft_for("grade")
    result = fs.on_button(draft, button("grade", "x", "next"), refs, None)
    assert result.draft["attempts"]["grade"] == 1
    assert result.messages[0].text == "Выбери хотя бы один вариант."
    assert "☐ Senior" in labels(result.messages[1])
    assert fs.on_button(draft, button("format_preference", "o", 0), refs, None).stale
    assert fs.on_text(draft, "senior", refs, None).messages[0].text == fs.TEXT_BUTTONS_ONLY
    draft["answers"]["grade"] = ["senior"]
    draft["return_to_summary"] = True
    assert "✅ Senior" in labels(fs.field_view(draft, refs))
    draft["toggles"] = ["bogus"]
    assert fs.check_draft(draft) is None


def test_any_selects_concrete_and_clears():
    refs = Refs()
    draft = draft_for("format_preference")
    result = fs.on_button(draft, button("format_preference", "o", 3), refs, None)
    assert result.draft["toggles"] == list(FORMAT_CHOICES)
    assert "✅ Любой" in labels(result.messages[0])
    cleared = fs.on_button(result.draft, button("format_preference", "o", 3), refs, None)
    assert cleared.draft["toggles"] == []
    accepted = fs.on_button(result.draft, button("format_preference", "x", "next"), refs, None)
    assert accepted.draft["answers"]["format_preference"] == list(FORMAT_CHOICES)


def test_employment_any_toggles_and_stores_concrete():
    refs = Refs()
    draft = draft_for("employment_preference")
    selected = fs.on_button(draft, button("employment_preference", "o", 4), refs, None)
    assert selected.draft["toggles"] == list(EMPLOYMENTS)
    assert "✅ Любая" in labels(selected.messages[0])
    cleared = fs.on_button(selected.draft, button("employment_preference", "o", 4), refs, None)
    assert cleared.draft["toggles"] == []
    accepted = fs.on_button(selected.draft, button("employment_preference", "x", "next"), refs, None)
    assert accepted.draft["answers"]["employment_preference"] == list(EMPLOYMENTS)


def test_callback_edits_toggle(monkeypatch):
    draft = draft_for("grade")
    monkeypatch.setattr(form_flow, "load_active", lambda ctx: ("ok", draft, None))
    monkeypatch.setattr(form_flow, "save_draft", lambda db, value: None)
    monkeypatch.setattr(form_flow, "build_refs", lambda cfg: Refs())
    message = SimpleNamespace(edit_text=AsyncMock(), answer=AsyncMock(), edit_reply_markup=AsyncMock())
    cb = SimpleNamespace(data=button("grade", "o", 0), message=message, answer=AsyncMock())
    ctx = SimpleNamespace(notifier=SimpleNamespace(owner_id=123456), app=SimpleNamespace(cfg=None), db=None)
    asyncio.run(form_flow.on_callback(ctx, cb))
    message.edit_text.assert_awaited_once()
    message.answer.assert_not_awaited()
