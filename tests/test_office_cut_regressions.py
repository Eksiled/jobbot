import asyncio
from types import SimpleNamespace

import pytest

from core.config import Config
from core.scoring_v2 import format_accepting_profiles
from part_hh import runner


def test_missing_profile_is_remote_only_for_office_cut():
    profiles = {'default': None}
    assert format_accepting_profiles(profiles, None) == profiles
    assert format_accepting_profiles(profiles, 'hybrid') == {}
    assert format_accepting_profiles(profiles, 'onsite') == {}


def test_hh_non_office_keeps_geo_selected_profiles(monkeypatch):
    profile = SimpleNamespace(location='')
    ctx = SimpleNamespace(
        app=SimpleNamespace(profiles={'original': profile}, cfg=Config()),
        textgen=SimpleNamespace(analyze_vacancy=lambda text, profile: {'score': 50, 'reason': 'match'}),
    )
    monkeypatch.setattr(runner, 'geo_eligible_profiles', lambda *args: ({'selected': profile}, None))
    result, _ = asyncio.run(runner._analyze_profiles(ctx, 'Remote recruiter'))
    assert result.best_key == 'selected'


def test_hh_empty_format_intersection_is_office_cut(monkeypatch):
    office = SimpleNamespace(scoring={'format_preference': 'office'})
    remote = SimpleNamespace(scoring={'format_preference': 'remote_only'})
    ctx = SimpleNamespace(app=SimpleNamespace(profiles={'office': office, 'remote': remote}, cfg=None))
    monkeypatch.setattr(runner, 'geo_eligible_profiles', lambda *args: ({'remote': remote}, None))
    with pytest.raises(runner.HHOfficeCut):
        asyncio.run(runner._analyze_profiles(ctx, 'Onsite recruiter'))
