import asyncio
import logging
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, Mock

import pytest

from core.config import Config, NegationCfg, Profile, ResumeBinding
from core.db import DB
from core.relocation import RELOCATION_BADGE
from core.text_gen import TextGen


def test_multi_profile_role_hints_and_single_mode():
    from core.diagnostics import help_text
    from part_onboard.form_state import roles_line

    single = Config()
    multi = Config(resumes=[ResumeBinding(key='a', title='A', profile='a.yaml')])
    assert '/addrole' in help_text(single)
    assert '/addrole' not in help_text(multi)
    assert '/panel → ⚙️ Настройки → 👔 Роли' in help_text(multi)
    # The questionnaire always creates a profile binding, so its hint is the per-profile path.
    assert '/panel → ⚙️ Настройки → 👔 Роли' in roles_line([]) and '/addrole' not in roles_line([])
    assert roles_line([{'id': 1, 'name': 'Role'}]) == 'Роли HH: Role'


def test_missing_roles_alert_has_profile_path_only():
    from part_hh.runner import _alert_missing_roles

    cfg = Config(resumes=[ResumeBinding(key='a', title='A', profile='a.yaml')])
    ctx = NS(app=NS(cfg=cfg), db=NS(get_meta=Mock(return_value=None), set_meta=Mock()),
             notifier=NS(send=AsyncMock(return_value=1)), log=logging.getLogger(__name__))
    asyncio.run(_alert_missing_roles(ctx))
    text = ctx.notifier.send.await_args.args[0]
    assert '/panel → ⚙️ Настройки → 👔 Роли' in text and '/addrole' not in text


@pytest.mark.parametrize('method', ['cover_letter', 'outreach'])
def test_letters_use_profile_relocation_preset(method):
    cfg = Config()
    cfg.scoring_v2.country_groups = {'custom': ['Germany']}
    ready = Profile(location='Yerevan', scoring={'relocation_ready': ['custom']})
    other = Profile(location='Yerevan', scoring={'relocation_ready': []})
    gen = TextGen.__new__(TextGen)
    gen.generation_model = 'model'
    gen.fallback = None
    gen._call = Mock(return_value='Hello.')
    gen.recruiter_doubts = Mock(return_value=[])
    from core.text_gen import OUTREACH_RELOCATION_ASK_RULE, RELOCATION_ASK_RULE
    rule = OUTREACH_RELOCATION_ASK_RULE if method == 'outreach' else RELOCATION_ASK_RULE
    for profile, expected in ((ready, False), (other, True)):
        getattr(gen, method)('On-site in Berlin', profile, cfg=cfg)
        assert (rule.format(city='Yerevan') in gen._call.call_args.args[1]) is expected


def test_deferred_card_uses_selected_profile():
    from part_tg_outreach import tg_deferred_card
    cfg = Config()
    cfg.scoring_v2.country_aliases = {'Deutschland': 'Germany'}
    profile = Profile(location='Yerevan', scoring={'relocation_ready': ['Deutschland']})
    row = {'id': 1, 'text': 'On-site in Berlin'}
    assert RELOCATION_BADGE not in tg_deferred_card(row, profile.location, profile=profile, cfg=cfg)
    assert RELOCATION_BADGE in tg_deferred_card(row, profile.location, profile=Profile(), cfg=cfg)


def test_relocation_cache_reuses_and_invalidates_preset(caplog, monkeypatch):
    from core import remote_geo
    cfg = Config()
    cfg.scoring_v2.country_groups = {'custom': ['Germany']}
    profile = Profile(scoring={'relocation_ready': ['custom']})
    remote_geo._relocation_codes.cache_clear()
    remote_geo._relocation_alias_codes.cache_clear()
    first = remote_geo.relocation_ready_codes(profile, cfg)
    assert remote_geo.relocation_ready_codes(profile, cfg) is first
    assert remote_geo._relocation_codes.cache_info().hits == 1
    cfg.scoring_v2.country_groups = {'custom': ['France']}
    assert remote_geo.relocation_ready_codes(profile, cfg) != first
    monkeypatch.setattr(remote_geo, '_warned_relocation', set())
    missing = Profile(scoring={'relocation_ready': ['unrecognized place']})
    for _ in range(2):
        remote_geo.relocation_ready_codes(missing, cfg)
    assert caplog.text.count('Unknown relocation country') == 1


def test_relocation_cache_builds_config_key_once_and_reloads(monkeypatch):
    from core import remote_geo
    first = Config()
    first.scoring_v2.country_groups = {'custom': ['Germany']}
    second = Config()
    second.scoring_v2.country_groups = {'custom': ['France']}
    profile = Profile(scoring={'relocation_ready': ['custom']})
    build = Mock(wraps=remote_geo._casefold_resolver)
    monkeypatch.setattr(remote_geo, '_casefold_resolver', build)
    remote_geo._relocation_config_cache.clear()
    german = remote_geo.relocation_ready_codes(profile, first)
    assert remote_geo.relocation_ready_codes(profile, first) == german
    assert build.call_count == 1
    assert remote_geo.relocation_ready_codes(profile, second) != german
    assert build.call_count == 2
    assert remote_geo.relocation_ready_codes(profile, first) == german
    assert build.call_count == 2


def test_relocation_requires_config_and_accepts_unhashable_preset():
    from core import remote_geo
    profile = Profile(scoring={'relocation_ready': ['Germany']})
    with pytest.raises(ValueError, match='requires an app config'):
        remote_geo.relocation_ready_codes(profile, None)
    cfg = Config()
    cfg.scoring_v2.country_groups = {'broken': {'nested': ['bad']}}
    assert 'DE' in remote_geo.relocation_ready_codes(profile, cfg)


@pytest.mark.parametrize('method', ['cover_letter', 'outreach', 'outreach_draft'])
def test_letter_methods_require_config(method):
    gen = TextGen.__new__(TextGen)
    with pytest.raises(TypeError, match='cfg'):
        getattr(gen, method)('vacancy', Profile())


def test_internal_letter_config_is_required_keyword_only():
    import inspect

    from core.text_gen import _location_rules

    for method in (_location_rules, TextGen._outreach_with_doubts):
        parameter = inspect.signature(method).parameters['cfg']
        assert parameter.kind is inspect.Parameter.KEYWORD_ONLY
        assert parameter.default is inspect.Parameter.empty


@pytest.mark.parametrize('use_llm', [False, True])
def test_delivery_records_global_stop_word(tmp_path, use_llm):
    import part_tg_monitor as monitor
    db = DB(tmp_path / 'stop.sqlite')
    profile = Profile(filter_keywords=['designer'])
    cfg = Config()
    cfg.tg_monitor.filter.stop_words = ['spam']
    cfg.tg_monitor.filter.use_llm = use_llm
    cfg.tg_monitor.filter.llm_on_keyword_match_only = False
    ctx = NS(db=db, app=NS(cfg=cfg, profile=profile, profiles={'a': profile}))
    text = 'designer spam'
    try:
        vac_id = db.add_tg_vacancy('@jobs', 1, text, relevance='relevant', apply_method='none')
        result = asyncio.run(monitor._deliver_row(ctx, vac_id, text=text, apply_text=text, source='@jobs', mid=1,
            matched='', reason='', contact='', apply_method='none', apply_url=None, sender_id=None,
            sender_username=None, origin_kind='channel', origin_label='jobs', published_dt=None))
        assert result == 'terminal'
        assert db.get_tg_vacancy(vac_id)['matched_keywords'] == 'стоп-слово: spam'
    finally:
        db.close()


def test_manual_profiles_short_circuits_hh_match(monkeypatch):
    from part_hh import runner
    profiles = {'a': Profile()}
    monkeypatch.setattr(runner, 'ctx_profiles', lambda ctx: profiles)
    gate = Mock(return_value=profiles)
    monkeypatch.setattr(runner, 'gate_eligible_profiles', gate)
    assert runner._manual_apply_profiles(NS(app=NS(cfg=NS(tg_monitor=NS(filter=NS(negation=NegationCfg()))), profile=profiles['a'])), 'body', 'title', 'post') == profiles
    assert gate.call_count == 1
