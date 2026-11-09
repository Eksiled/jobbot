import asyncio
from unittest.mock import AsyncMock, Mock

from telethon.tl.types import User
from test_tg_outreach import context

from core.config import Profile
from core.db import DB
from part_tg_outreach import autopilot_tick


def test_candidates(tmp_path):
    db = DB(tmp_path / 'test.sqlite')
    rows = [(80, 'telegram', 'pending', None), (50, 'telegram', 'pending', None),
            (90, 'email', 'pending', None), (90, 'telegram', 'sent', None),
            (99, 'telegram', None, 'forward'), (None, 'telegram', None, None)]
    for i, (score, method, status, origin) in enumerate(rows):
        db.conn.execute(
            'INSERT INTO tg_vacancies (source_channel, message_id, text, created_at, match_score, '
            'apply_method, outreach_status, origin_kind) VALUES (?, ?, ?, ?, ?, ?, ?, ?)',
            ('channel', i, str(i), '2026-01-01', score, method, status, origin))
    result = db.tg_outreach_autopilot_candidates(70, limit=10)
    assert [r['match_score'] for r in result] == [80]


def test_deferred_candidate_is_not_sent(monkeypatch):
    import part_tg_outreach as outreach

    ctx = context()
    ctx.app.cfg.general.autopilot.tg_outreach = True
    ctx.db.row['outreach_status'] = 'deferred'
    ctx.db.tg_outreach_autopilot_candidates = lambda *args, **kwargs: [ctx.db.row.copy()]
    monkeypatch.setattr(outreach, '_resolve', AsyncMock(return_value=User(id=123)))
    asyncio.run(autopilot_tick(ctx))
    ctx.textgen.outreach.assert_not_called()
    ctx.tg_client.send_message.assert_not_awaited()
    assert ctx.db.row['outreach_status'] == 'deferred'


def test_disabled_autopilot_does_nothing():
    ctx = context()
    asyncio.run(autopilot_tick(ctx))
    ctx.tg_client.send_message.assert_not_awaited()
    ctx.tg_client.get_entity.assert_not_awaited()


def test_contact_dedup(monkeypatch):
    import part_tg_outreach as outreach

    ctx = context()
    ctx.app.cfg.general.autopilot.tg_outreach = True
    ctx.db.tg_outreach_autopilot_candidates = lambda *args, **kwargs: [ctx.db.row.copy()]
    ctx.db.set_meta('tg_outreach_contacted:recruiter', '42')
    monkeypatch.setattr(outreach, '_resolve', AsyncMock(return_value=User(id=123)))
    asyncio.run(autopilot_tick(ctx))
    assert ctx.db.row['outreach_status'] == 'skipped'
    ctx.tg_client.send_message.assert_not_awaited()
    ctx.textgen.outreach.assert_not_called()


def test_autopilot_sends_without_confirmation(monkeypatch):
    import part_tg_outreach as outreach

    ctx = context()
    monkeypatch.setattr(outreach, 'pick_variant', Mock(return_value='voice'))
    ctx.app.cfg.general.autopilot.tg_outreach = True
    chosen_profile = Profile()
    ctx.db.row['match_scores'] = '{"other":{"score":40},"winner":{"score":90}}'
    select = AsyncMock()
    ctx.notifier.choose = select
    ctx.app.profile_for = Mock(return_value=chosen_profile)
    ctx.db.set_meta('tg_outreach_auto_attempts:1', '2')
    ctx.db.tg_outreach_autopilot_candidates = lambda *args, **kwargs: [ctx.db.row.copy()]
    monkeypatch.setattr(outreach, '_resolve', AsyncMock(return_value=User(id=123)))
    asyncio.run(autopilot_tick(ctx))
    ctx.tg_client.send_message.assert_awaited_once()
    ctx.notifier.confirm.assert_not_awaited()
    select.assert_not_awaited()
    assert ctx.textgen.outreach.call_args.args[1] is chosen_profile
    assert ctx.textgen.outreach.call_args.kwargs['variant'] == 'voice'
    assert ctx.db.row['letter_variant'] == 'voice'
    ctx.app.profile_for.assert_called_once_with('winner')
    assert ctx.db.row['outreach_status'] == 'sent'
    assert ctx.db.get_meta('tg_outreach_auto_attempts:1') == '0'


def test_daily_limit_stops_autopilot():
    import part_tg_outreach as outreach

    ctx = context()
    ctx.app.cfg.general.autopilot.tg_outreach = True
    ctx.db.set_meta(outreach._day_key(ctx), str(ctx.app.cfg.tg_outreach.daily_limit))
    asyncio.run(autopilot_tick(ctx))
    ctx.tg_client.get_entity.assert_not_awaited()
    ctx.tg_client.send_message.assert_not_awaited()
    ctx.textgen.outreach.assert_not_called()


def test_failed_resolve_removes_candidate(tmp_path, monkeypatch):
    import part_tg_outreach as outreach

    ctx = context()
    ctx.db = DB(tmp_path / 'test.sqlite')
    ctx.app.cfg.general.autopilot.tg_outreach = True
    ctx.db.conn.execute(
        "INSERT INTO tg_vacancies (source_channel, message_id, text, created_at, match_score, "
        "apply_method, outreach_status, recruiter_contact) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        ('channel', 1, 'vacancy', '2026-01-01', 90, 'telegram', 'pending', '@recruiter'))
    ctx.db.conn.commit()
    monkeypatch.setattr(outreach, '_resolve', AsyncMock(side_effect=ValueError('unknown username')))
    asyncio.run(autopilot_tick(ctx))
    assert ctx.db.get_tg_vacancy(1)['outreach_status'] == 'needs_manual'
    assert ctx.db.tg_outreach_autopilot_candidates(70) == []
    ctx.tg_client.send_message.assert_not_awaited()


def test_empty_draft_requires_three_attempts(monkeypatch):
    import part_tg_outreach as outreach

    ctx = context()
    ctx.app.cfg.general.autopilot.tg_outreach = True
    ctx.db.tg_outreach_autopilot_candidates = lambda *args, **kwargs: [ctx.db.row.copy()]
    ctx.textgen.outreach.return_value = '  '
    monkeypatch.setattr(outreach, '_resolve', AsyncMock(return_value=User(id=123)))
    for attempt in range(1, 4):
        asyncio.run(autopilot_tick(ctx))
        assert ctx.db.get_meta('tg_outreach_auto_attempts:1') == str(attempt)
        assert ctx.db.row['outreach_status'] == ('needs_manual' if attempt == 3 else None)
    ctx.tg_client.send_message.assert_not_awaited()


def test_generation_runtime_error_requires_three_attempts(monkeypatch):
    import part_tg_outreach as outreach

    ctx = context()
    ctx.app.cfg.general.autopilot.tg_outreach = True
    ctx.db.tg_outreach_autopilot_candidates = lambda *args, **kwargs: [ctx.db.row.copy()]
    ctx.textgen.outreach.side_effect = RuntimeError('empty response')
    monkeypatch.setattr(outreach, '_resolve', AsyncMock(return_value=User(id=123)))
    for attempt in range(1, 4):
        asyncio.run(autopilot_tick(ctx))
        assert ctx.db.get_meta('tg_outreach_auto_attempts:1') == str(attempt)
        assert ctx.db.row['outreach_status'] == ('needs_manual' if attempt == 3 else None)
    ctx.tg_client.send_message.assert_not_awaited()


def test_number_only_violation_is_sent(monkeypatch, caplog):
    import part_tg_outreach as outreach

    ctx = context()
    ctx.app.cfg.general.autopilot.tg_outreach = True
    ctx.db.tg_outreach_autopilot_candidates = lambda *args, **kwargs: [ctx.db.row.copy()]
    ctx.textgen.outreach.return_value = 'The salary is 5000.'
    monkeypatch.setattr(outreach, '_resolve', AsyncMock(return_value=User(id=123)))
    asyncio.run(autopilot_tick(ctx))
    ctx.tg_client.send_message.assert_awaited_once()
    assert ctx.db.row['outreach_status'] == 'sent'
    assert '5000' in caplog.text


def test_autopilot_blocks_sample_leak(monkeypatch):
    import part_tg_outreach as outreach

    ctx = context()
    ctx.app.cfg.general.autopilot.tg_outreach = True
    ctx.db.tg_outreach_autopilot_candidates = lambda *args, **kwargs: [ctx.db.row.copy()]
    ctx.textgen.outreach.return_value = 'Работал в Узбекистане.'
    monkeypatch.setattr(outreach, '_resolve', AsyncMock(return_value=User(id=123)))
    asyncio.run(autopilot_tick(ctx))
    ctx.tg_client.send_message.assert_not_awaited()
    assert ctx.db.row['outreach_status'] == 'needs_manual'
    ctx.notifier.send.assert_awaited_with('Автопилот не отправил черновик @recruiter: в письме деталь из образца голоса («Узбекистане»). Проверь вручную.')
