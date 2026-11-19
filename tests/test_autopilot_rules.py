from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
from test_scoring_v2_profiles import profiles

from core.autopilot import (
    _format_block,
    effective_mode,
    in_quiet_hours,
    is_mass_hiring,
    owner_decision,
    remote_negated,
    shadow_ready,
    shadow_stats,
)
from core.config import Config


def format_block(text, location):
    profile, _ = profiles()
    profile.scoring['location_country'] = location
    return _format_block(text, profile, Config())


@pytest.mark.parametrize('text', ['массовый подбор', 'массовый найм', 'подбор линейного персонала',
                                  'mass hiring', 'high-volume recruiting', 'volume hiring',
                                  'массовый срочный подбор', 'mass seasonal hiring'])
def test_mass_hiring(text):
    assert is_mass_hiring(text)


@pytest.mark.parametrize('text', ['немассовый подбор', 'не массовый подбор', 'без массового найма',
                                  'no mass hiring', 'not high-volume hiring', 'non-mass hiring',
                                  'не массовый срочный подбор', 'no mass seasonal hiring'])
def test_negated_mass_hiring(text):
    assert not is_mass_hiring(text)


def test_format_gate():
    assert format_block('remote HR', 'Belgrade') is None
    assert format_block('работа в офисе Лимассол, помощь с переездом', 'Belgrade') is None
    assert format_block('Офис в Лимассоле, HR Manager', 'Belgrade') is not None
    assert format_block('HR Manager', 'Belgrade') == 'формат работы не указан (нужна удалёнка или релокация)'
    assert format_block('работа в офисе Белград', 'Belgrade') == 'офис/гибрид без явной релокации'


@pytest.mark.parametrize('text', ['not remote', 'no remote', 'non-remote', 'remote не рассматривается',
                                  'не удалённая', 'без удаленной работы', 'удалёнки нет',
                                  'удаленная работа не предусмотрена', 'удаленный формат не возможен',
                                  'not a remote', 'remote is not possible', 'remote is not available'])
def test_remote_negation(text):
    assert remote_negated(text)
    assert format_block(text, '') == 'удалёнки нет (в тексте отрицание)'


def test_remote_negation_boundaries_and_relocation():
    assert not remote_negated('notification remotecontrol')
    assert format_block('not remote, помощь с переездом', '') is None


def test_quiet_hours():
    assert in_quiet_hours(23, 22, 9)
    assert in_quiet_hours(8, 22, 9)
    assert not in_quiet_hours(9, 22, 9)
    assert not in_quiet_hours(22, 22, 22)
    assert in_quiet_hours(10, 9, 17)


def test_decisions_and_stats():
    now = datetime(2026, 1, 5, tzinfo=UTC)
    old = (now - timedelta(days=3)).isoformat()
    assert owner_decision('sent', None, now, 3) == 'yes'
    assert owner_decision('declined', None, now, 3) == 'no'
    for status in (None, 'pending', 'deferred'):
        assert owner_decision(status, old, now, 3) == 'no'
        assert owner_decision(status, now.isoformat(), now, 3) is None
        assert owner_decision(status, 'bad', now, 3) is None
    for status in ('needs_manual', 'no_contact', 'sending', 'skipped', 'other'):
        assert owner_decision(status, old, now, 3) is None
    rows = [{'verdict': verdict, 'outreach_status': status, 'vacancy_created_at': old, 'reason': reason}
            for verdict, status, reason in [('send', 'sent', None), ('send', 'declined', None),
                                            ('block', 'sent', 'x'), ('cap', 'sent', None)]]
    stats = shadow_stats(rows, now, 3)
    assert (stats['would_send'], stats['decided'], stats['agreed'], stats['precision']) == (2, 2, 1, 0.5)
    assert (stats['missed'], stats['blocked'], stats['capped'], stats['top_reasons']) == (2, 1, 1, [('x', 1)])
    assert shadow_ready(stats, 2, 0.5)
    assert not shadow_ready(stats, 3, 0.5)


def test_effective_mode():
    cfg = SimpleNamespace(tg_outreach_mode='off', tg_outreach=False)
    assert effective_mode(cfg, False) == 'off'
    cfg.tg_outreach = True
    assert effective_mode(cfg, False) == 'on'
    cfg.tg_outreach_mode = 'shadow'
    assert effective_mode(cfg, False) == 'shadow'
    assert effective_mode(cfg, True) == 'off'
