import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from core.config import HhCfg, HhSearchCfg, Profile, ResumeBinding
from core.scoring import build_hh_search
from part_onboard import (
    _binding,
    _delete_binding,
    _profile_allowed,
    _profile_callback,
    _profile_flow,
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
