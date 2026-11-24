import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from telethon.tl.types import User
from test_scoring_v2_profiles import profiles
from test_tg_outreach import context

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
    monkeypatch.setattr(outreach, 'letter_variant', Mock(return_value='tone'))
    ctx.app.cfg.general.autopilot.tg_outreach = True
    chosen_profile, _ = profiles()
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
    assert 'variant' not in ctx.textgen.outreach.call_args.kwargs
    assert ctx.db.row['letter_variant'] == 'tone'
    ctx.app.profile_for.assert_called_once_with('winner')
    assert ctx.db.row['outreach_status'] == 'sent'
    assert ctx.db.get_meta('tg_outreach_auto_attempts:1') == '0'


def test_company_leak_blocks_autopilot(monkeypatch, caplog):
    import part_tg_outreach as outreach

    ctx = context()
    ctx.app.cfg.general.autopilot.tg_outreach = True
    profile, _ = profiles()
    profile.experience = [{'company': 'Acme'}]
    ctx.app.profile_for = Mock(return_value=profile)
    ctx.textgen.outreach.return_value = 'Worked at Acme.'
    ctx.db.tg_outreach_autopilot_candidates = lambda *args, **kwargs: [ctx.db.row.copy()]
    monkeypatch.setattr(outreach, '_resolve', AsyncMock(return_value=User(id=123)))
    with caplog.at_level('INFO'):
        asyncio.run(autopilot_tick(ctx))
    assert ctx.db.row['outreach_status'] == 'needs_manual'
    ctx.tg_client.send_message.assert_not_awaited()
    ctx.tg_client.send_file.assert_not_awaited()
    assert 'название компании: Acme' in caplog.text


@pytest.mark.parametrize('field,prefix', [('check_failures', 'проверка'), ('judge_warnings', 'судья')])
def test_autopilot_whole_letter_warning_requires_manual(monkeypatch, field, prefix):
    import part_tg_outreach as outreach
    from core.text_gen import OutreachDraft

    ctx = context()
    ctx.app.cfg.general.autopilot.tg_outreach = True
    ctx.db.tg_outreach_autopilot_candidates = lambda *args, **kwargs: [ctx.db.row.copy()]
    ctx.textgen.outreach_draft = Mock(return_value=OutreachDraft(
        text='Подходящий черновик.', doubts=[], **{field: ['Укажите зарплату?']}))
    monkeypatch.setattr(outreach, '_resolve', AsyncMock(return_value=User(id=123)))
    asyncio.run(autopilot_tick(ctx))
    assert ctx.db.row['outreach_status'] == 'needs_manual'
    ctx.tg_client.send_message.assert_not_awaited()
    ctx.tg_client.send_file.assert_not_awaited()
    assert any(f'{prefix}: Укажите зарплату?' in call.args[0]
               for call in ctx.notifier.send.await_args_list)


@pytest.mark.parametrize('field,prefix', [('check_failures', 'проверка'), ('judge_warnings', 'судья')])
def test_shadow_whole_letter_warning_blocks(monkeypatch, field, prefix):
    from core.text_gen import OutreachDraft

    ctx = shadow_context(monkeypatch)
    ctx.textgen.outreach_draft = Mock(return_value=OutreachDraft(
        text='Подходящий черновик.', doubts=[], **{field: ['Укажите зарплату?']}))
    asyncio.run(autopilot_tick(ctx))
    assert ctx.db.add_tg_autopilot_shadow.call_args.args[1:3] == (
        'block', f'draft: {prefix}: Укажите зарплату?')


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
        ('channel', 1, 'vacancy remote', '2026-01-01', 90, 'telegram', 'pending', '@recruiter'))
    ctx.db.conn.commit()
    monkeypatch.setattr(outreach, '_resolve', AsyncMock(side_effect=type('UsernameNotOccupiedError', (Exception,), {})('unknown username')))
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


def test_autopilot_sends_former_owner_sample_words(monkeypatch):
    import part_tg_outreach as outreach

    ctx = context()
    ctx.app.cfg.general.autopilot.tg_outreach = True
    ctx.db.tg_outreach_autopilot_candidates = lambda *args, **kwargs: [ctx.db.row.copy()]
    ctx.textgen.outreach.return_value = 'Опыт найма в Узбекистане.'
    monkeypatch.setattr(outreach, '_resolve', AsyncMock(return_value=User(id=123)))
    asyncio.run(autopilot_tick(ctx))
    ctx.tg_client.send_message.assert_awaited_once()
    assert ctx.db.row['outreach_status'] == 'sent'


def test_shadow_candidates_and_rows(tmp_path):
    db = DB(tmp_path / 'shadow.sqlite')
    for i, status, created in [(1, 'sent', '2026-01-02'), (2, 'declined', '2026-01-03'),
                                (3, None, '2025-12-31')]:
        db.conn.execute(
            "INSERT INTO tg_vacancies (source_channel, message_id, text, created_at, match_score, "
            "apply_method, outreach_status) VALUES (?, ?, ?, ?, ?, ?, ?)",
            ('channel', i, 'remote HR', created, 90, 'telegram', status))
    db.conn.commit()
    assert [row['id'] for row in db.tg_autopilot_shadow_candidates(70, '2026-01-01', 10)] == [1, 2]
    db.add_tg_autopilot_shadow(1, 'send', None, 90, None, 'draft')
    assert [row['id'] for row in db.tg_autopilot_shadow_candidates(70, '2026-01-01', 10)] == [2]
    rows = db.tg_autopilot_shadow_rows('2020-01-01')
    assert len(rows) == 1 and rows[0]['outreach_status'] == 'sent'
    assert rows[0]['vacancy_created_at'] == '2026-01-02'


def test_shadow_candidate_filters_and_count_window(tmp_path):
    db = DB(tmp_path / 'shadow_filters.sqlite')
    rows = [(1, 'sent', '2026-01-02', 90, 0, None),
            (2, 'declined', '2026-01-03', 70, 0, None),
            (3, None, '2025-12-31', 90, 0, None),
            (4, None, '2026-01-03', 69, 0, None),
            (5, None, '2026-01-03', 90, 1, None),
            (6, None, '2026-01-03', 90, 0, 'forward')]
    for mid, status, created, score, is_test, origin in rows:
        db.conn.execute(
            'INSERT INTO tg_vacancies (source_channel, message_id, text, created_at, match_score, '
            'apply_method, outreach_status, is_test, origin_kind) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)',
            ('channel', mid, 'remote HR', created, score, 'telegram', status, is_test, origin))
    db.conn.commit()
    assert [r['id'] for r in db.tg_autopilot_shadow_candidates(70, '2026-01-01', 10)] == [1, 2]
    db.add_tg_autopilot_shadow(1, 'send', None, 90, None, 'draft')
    db.add_tg_autopilot_shadow(2, 'block', 'reason', 70, None, None)
    assert db.tg_autopilot_shadow_candidates(70, '2026-01-01', 10) == []
    db.conn.execute("UPDATE tg_autopilot_shadow SET created_at='2026-01-02' WHERE vacancy_id=1")
    db.conn.execute("UPDATE tg_autopilot_shadow SET created_at='2026-01-03' WHERE vacancy_id=2")
    db.conn.commit()
    assert db.tg_autopilot_shadow_send_count('2026-01-02', '2026-01-03') == 1
    assert db.tg_autopilot_shadow_send_count('2026-01-03', '2026-01-04') == 0
    assert db.tg_autopilot_shadow_send_count('2026-01-01', '2026-01-02') == 0


def shadow_context(monkeypatch):
    import part_tg_outreach as outreach

    ctx = context()
    ctx.app.cfg.general.autopilot.tg_outreach_mode = 'shadow'
    ctx.db.tg_autopilot_shadow_candidates = Mock(return_value=[ctx.db.row.copy()])
    ctx.db.tg_autopilot_shadow_send_count = Mock(return_value=0)
    ctx.db.add_tg_autopilot_shadow = Mock()
    monkeypatch.setattr(outreach, '_shadow_attempts', {})
    return ctx


@pytest.mark.parametrize('scores', ['{}', '{"removed":{"score":90}}'])
@pytest.mark.parametrize('mode', ['on', 'shadow'])
def test_missing_winner_skips_live_and_shadow(monkeypatch, scores, mode):
    ctx = shadow_context(monkeypatch)
    ctx.app.cfg.general.autopilot.tg_outreach_mode = mode
    ctx.app.profiles = {'active': ctx.app.profile}
    ctx.app.profile_for = Mock(wraps=ctx.app.profile_for)
    ctx.db.row['match_scores'] = scores
    ctx.db.tg_autopilot_shadow_candidates.return_value[0]['match_scores'] = scores
    ctx.db.tg_outreach_autopilot_candidates = Mock(return_value=[ctx.db.row.copy()])
    asyncio.run(autopilot_tick(ctx))
    ctx.db.add_tg_autopilot_shadow.assert_not_called()
    assert ctx.db.row['outreach_status'] in (None, 'pending')
    ctx.notifier.send.assert_not_awaited()
    ctx.app.profile_for.assert_not_called()
    ctx.textgen.outreach.assert_not_called()
    ctx.tg_client.send_message.assert_not_awaited()


@pytest.mark.parametrize('mode', ['on', 'shadow'])
@pytest.mark.parametrize('missing_winner', [False, True])
def test_skipped_profiles_do_not_starve_later_candidates(monkeypatch, mode, missing_winner):
    ctx = shadow_context(monkeypatch)
    ctx.app.cfg.general.autopilot.tg_outreach_mode = mode
    complete, incomplete = profiles()
    incomplete.scoring.pop('grade', None)
    ctx.app.profiles = {'bad': incomplete, 'good': complete}
    ctx.app.profile_for = Mock(side_effect=lambda key: ctx.app.profiles[key])
    ctx.log = Mock()
    key = 'removed' if missing_winner else 'bad'
    rows = [dict(ctx.db.row, id=i, match_scores=f'{{"{key}":{{"score":90}}}}')
            for i in range(1, 26)]
    rows.append(dict(ctx.db.row, id=26, match_scores='{"good":{"score":90}}',
                     text='part-time remote'))
    query = Mock(side_effect=lambda *args, limit: rows[:limit])
    ctx.db.tg_outreach_autopilot_candidates = query
    ctx.db.tg_autopilot_shadow_candidates = query
    ctx.db.get_tg_vacancy = Mock(return_value=rows[-1])
    ctx.db.update_tg_vacancy = Mock()

    asyncio.run(autopilot_tick(ctx))

    assert [call.kwargs['limit'] for call in query.call_args_list] == [20, 100]
    assert ctx.log.warning.call_count == 1
    ctx.tg_client.get_entity.assert_not_awaited()
    ctx.tg_client.send_message.assert_not_awaited()
    ctx.textgen.outreach.assert_not_called()
    if mode == 'shadow':
        assert ctx.db.add_tg_autopilot_shadow.call_args.args[:2] == (26, 'block')
        ctx.db.update_tg_vacancy.assert_not_called()
    else:
        ctx.db.update_tg_vacancy.assert_called_once_with(26, outreach_status='needs_manual')
        ctx.db.add_tg_autopilot_shadow.assert_not_called()


@pytest.mark.parametrize('mode', ['on', 'shadow'])
@pytest.mark.parametrize('missing_winner', [False, True])
def test_profile_skips_warn_once_and_process_next(monkeypatch, mode, missing_winner):
    ctx = shadow_context(monkeypatch)
    ctx.app.cfg.general.autopilot.tg_outreach_mode = mode
    complete, incomplete = profiles()
    incomplete.scoring.pop('grade', None)
    ctx.app.profiles = {'bad': incomplete, 'good': complete}
    ctx.app.profile_for = Mock(side_effect=lambda key: ctx.app.profiles[key])
    ctx.log = Mock()
    key = 'removed' if missing_winner else 'bad'
    rows = [dict(ctx.db.row, id=i, match_scores=f'{{"{key}":{{"score":90}}}}')
            for i in (1, 2)]
    rows.append(dict(ctx.db.row, id=3, match_scores='{"good":{"score":90}}',
                     text='part-time remote'))
    ctx.db.tg_outreach_autopilot_candidates = Mock(return_value=rows)
    ctx.db.tg_autopilot_shadow_candidates.return_value = rows
    ctx.db.get_tg_vacancy = Mock(return_value=rows[2])
    ctx.db.update_tg_vacancy = Mock()
    asyncio.run(autopilot_tick(ctx))
    assert ctx.log.warning.call_count == 1
    assert key in str(ctx.log.warning.call_args)
    if mode == 'shadow':
        assert ctx.db.add_tg_autopilot_shadow.call_args.args[:2] == (3, 'block')
        ctx.db.update_tg_vacancy.assert_not_called()
        ctx.notifier.send.assert_not_awaited()
    else:
        ctx.db.update_tg_vacancy.assert_called_once_with(3, outreach_status='needs_manual')
        assert '#3' in ctx.notifier.send.await_args.args[0]


def test_shadow_send_has_no_external_or_outreach_effects(monkeypatch):
    import part_tg_outreach as outreach

    ctx = shadow_context(monkeypatch)
    resolve = AsyncMock()
    monkeypatch.setattr(outreach, '_resolve', resolve)
    before = ctx.db.row.copy()
    asyncio.run(autopilot_tick(ctx))
    assert ctx.db.add_tg_autopilot_shadow.call_args.args[:6] == (1, 'send', None, 90, None, 'draft')
    assert ctx.db.add_tg_autopilot_shadow.call_args.args[6][-1]['name'] == 'draft'
    assert ctx.db.row == before and ctx.db.meta == {}
    resolve.assert_not_awaited()
    ctx.tg_client.send_message.assert_not_awaited()
    ctx.tg_client.send_file.assert_not_awaited()


def test_shadow_company_leak_records_block(monkeypatch):
    ctx = shadow_context(monkeypatch)
    profile, _ = profiles()
    profile.experience = [{'company': 'X5 Group'}]
    ctx.app.profile_for = Mock(return_value=profile)
    ctx.textgen.outreach.return_value = 'Worked at X5 Group.'
    before = ctx.db.row.copy()
    asyncio.run(autopilot_tick(ctx))
    assert ctx.db.add_tg_autopilot_shadow.call_args.args[1:3] == (
        'block', 'draft: название компании: X5 Group')
    assert ctx.db.row == before
    ctx.tg_client.send_message.assert_not_awaited()
    ctx.notifier.confirm.assert_not_awaited()


def test_shadow_blocks_office_before_generation(monkeypatch):
    ctx = shadow_context(monkeypatch)
    ctx.app.profile.scoring['location_country'] = 'Serbia'
    ctx.db.tg_autopilot_shadow_candidates.return_value[0]['text'] = 'HR Manager. Работа в офисе в Лимассоле.'
    asyncio.run(autopilot_tick(ctx))
    args = ctx.db.add_tg_autopilot_shadow.call_args.args
    assert args[1] == 'block' and 'релокация не упомянута' in args[2]
    ctx.textgen.outreach.assert_not_called()


def test_shadow_foreign_office_without_relocation_is_blocked(monkeypatch):
    ctx = shadow_context(monkeypatch)
    ctx.app.profile.scoring['location_country'] = 'Serbia'
    ctx.db.tg_autopilot_shadow_candidates.return_value[0]['text'] = 'HR Manager. Офис в Лимассоле.'
    asyncio.run(autopilot_tick(ctx))
    assert ctx.db.add_tg_autopilot_shadow.call_args.args[1:3] == (
        'block', 'format: офис/гибрид за рубежом, релокация не упомянута')


def test_shadow_cap_before_generation(monkeypatch):
    ctx = shadow_context(monkeypatch)
    ctx.db.tg_autopilot_shadow_send_count.return_value = ctx.app.cfg.tg_outreach.autopilot_daily_limit
    asyncio.run(autopilot_tick(ctx))
    ctx.db.add_tg_autopilot_shadow.assert_not_called()
    ctx.textgen.outreach.assert_not_called()
    ctx.db.tg_autopilot_shadow_send_count.return_value = 0
    asyncio.run(autopilot_tick(ctx))
    assert ctx.db.add_tg_autopilot_shadow.call_args.args[1] == 'send'


def test_shadow_cap_does_not_block_match_only_failure(monkeypatch):
    ctx = shadow_context(monkeypatch)
    ctx.app.cfg.tg_outreach.autopilot_min_match = 80
    ctx.db.tg_autopilot_shadow_candidates.return_value[0]['match_score'] = 75
    ctx.db.tg_autopilot_shadow_send_count.return_value = ctx.app.cfg.tg_outreach.autopilot_daily_limit
    asyncio.run(autopilot_tick(ctx))
    ctx.textgen.outreach.assert_called_once()
    args = ctx.db.add_tg_autopilot_shadow.call_args.args
    assert args[1] == 'block' and args[2].startswith('match:') and args[5] == 'draft'
    ctx.db.tg_autopilot_shadow_send_count.assert_not_called()


def test_shadow_cap_stops_at_first_send_candidate(monkeypatch):
    ctx = shadow_context(monkeypatch)
    ctx.log = Mock()
    first = ctx.db.tg_autopilot_shadow_candidates.return_value[0]
    ctx.db.tg_autopilot_shadow_candidates.return_value = [
        {**first, 'id': first['id'] + i} for i in range(15)
    ]
    ctx.db.tg_autopilot_shadow_send_count.return_value = ctx.app.cfg.tg_outreach.autopilot_daily_limit
    asyncio.run(autopilot_tick(ctx))
    ctx.db.add_tg_autopilot_shadow.assert_not_called()
    ctx.db.tg_autopilot_shadow_send_count.assert_called_once()
    ctx.log.info.assert_called_once()
    assert 'shadow daily cap reached' in ctx.log.info.call_args.args[0]
    ctx.textgen.outreach.assert_not_called()
    assert ctx.db.tg_autopilot_shadow_candidates.call_args.kwargs['limit'] == 20


@pytest.mark.parametrize('mode', ['on', 'shadow'])
def test_incomplete_winner_skips_full_checks_once_per_profile(monkeypatch, mode):
    import part_tg_outreach as outreach

    ctx = shadow_context(monkeypatch)
    ctx.app.cfg.general.autopilot.tg_outreach_mode = mode
    _, incomplete = profiles()
    incomplete.scoring.pop('grade', None)
    ctx.app.profiles = {'bad': incomplete}
    ctx.app.profile_for = Mock(return_value=incomplete)
    ctx.log = Mock()
    rows = [dict(ctx.db.row, id=i, match_scores='{"bad":{"score":90}}') for i in (1, 2)]
    ctx.db.tg_outreach_autopilot_candidates = Mock(return_value=rows)
    ctx.db.tg_autopilot_shadow_candidates.return_value = rows
    checks = Mock(wraps=outreach.autopilot_checks)
    monkeypatch.setattr(outreach, 'autopilot_checks', checks)
    asyncio.run(autopilot_tick(ctx))
    checks.assert_not_called()
    ctx.app.profile_for.assert_called_once_with('bad')
    ctx.log.warning.assert_called_once()


def test_shadow_unavailable_defers(monkeypatch):
    import part_tg_outreach as outreach

    ctx = shadow_context(monkeypatch)
    monkeypatch.setattr(outreach, '_can_send', lambda ctx: False)
    asyncio.run(autopilot_tick(ctx))
    ctx.db.tg_autopilot_shadow_candidates.assert_not_called()
    ctx.db.add_tg_autopilot_shadow.assert_not_called()


@pytest.mark.parametrize('kind,detail,reason', [
    ('company', ['Acme'], 'название компании: Acme'),
    ('phrase', ['warning'], 'кодовая фраза требует проверки'),
    ('blocking', ['bad'], 'подозрительное содержимое: bad'),
])
def test_shadow_uses_shared_draft_block(monkeypatch, kind, detail, reason):
    import part_tg_outreach as outreach

    ctx = shadow_context(monkeypatch)
    check = Mock(return_value=(kind, detail))
    monkeypatch.setattr(outreach, '_autopilot_draft_block', check)
    asyncio.run(autopilot_tick(ctx))
    check.assert_called_once()
    assert ctx.db.add_tg_autopilot_shadow.call_args.args[1:3] == ('block', 'draft: ' + reason)


def test_deliver_requires_variant_and_draft_send_paths_supply_it():
    import ast
    import inspect

    import part_tg_outreach as outreach

    with pytest.raises(TypeError):
        outreach._deliver(None, 1, None, None, 'draft')
    tree = ast.parse(inspect.getsource(outreach))
    calls = [node for node in ast.walk(tree) if isinstance(node, ast.Call)
             and isinstance(node.func, ast.Name) and node.func.id == '_deliver']
    draft_calls = [call for call in calls if any(k.arg == 'bot_draft' for k in call.keywords)]
    assert len(draft_calls) == 2
    for call in draft_calls:
        variant = next(k.value for k in call.keywords if k.arg == 'letter_variant')
        assert isinstance(variant, ast.Name) and variant.id == 'variant'


def test_deliver_rechecks_quiet_hours(monkeypatch):
    import part_tg_outreach as outreach

    ctx = context()
    ctx.app.cfg.general.autopilot.tg_outreach_mode = 'on'
    monkeypatch.setattr(outreach, 'in_quiet_hours', lambda *args: True)
    before = ctx.db.row.copy()
    asyncio.run(outreach._deliver(ctx, 1, User(id=123), '@recruiter', 'draft', auto=True, letter_variant='neutral'))
    assert ctx.db.row == before
    ctx.tg_client.send_message.assert_not_awaited()


def test_auto_counter_written_before_sent_status(monkeypatch):
    import part_tg_outreach as outreach

    ctx = context()
    ctx.app.cfg.general.autopilot.tg_outreach_mode = 'on'
    monkeypatch.setattr(outreach, 'in_quiet_hours', lambda *args: False)
    original = ctx.db.update_tg_vacancy
    def update(vac_id, **values):
        if values.get('outreach_status') == 'sent':
            assert ctx.db.get_meta(outreach._auto_day_key(ctx)) == '1'
        return original(vac_id, **values)
    ctx.db.update_tg_vacancy = Mock(side_effect=update)
    asyncio.run(outreach._deliver(ctx, 1, User(id=123), '@recruiter', 'draft', auto=True, letter_variant='neutral'))
    ctx.tg_client.send_message.assert_awaited_once()


def test_shadow_failure_recorded_on_third_attempt(monkeypatch):
    ctx = shadow_context(monkeypatch)
    ctx.textgen.outreach.side_effect = RuntimeError('failed')
    for _ in range(2):
        asyncio.run(autopilot_tick(ctx))
        ctx.db.add_tg_autopilot_shadow.assert_not_called()
    asyncio.run(autopilot_tick(ctx))
    assert ctx.db.add_tg_autopilot_shadow.call_args.args[1:3] == ('block', 'draft: черновик не сгенерировался')


@pytest.mark.parametrize('mode', ['shadow', 'on'])
def test_quiet_hours_stop_before_generation(monkeypatch, mode):
    import part_tg_outreach as outreach

    ctx = shadow_context(monkeypatch)
    ctx.app.cfg.general.autopilot.tg_outreach_mode = mode
    ctx.app.cfg.tg_outreach.autopilot_quiet_start = 22
    ctx.app.cfg.tg_outreach.autopilot_quiet_end = 9
    clock = Mock()
    clock.now.return_value.hour = 23
    monkeypatch.setattr(outreach, 'datetime', clock)
    quiet = Mock(wraps=outreach.in_quiet_hours)
    monkeypatch.setattr(outreach, 'in_quiet_hours', quiet)
    asyncio.run(autopilot_tick(ctx))
    quiet.assert_called_once_with(23, 22, 9)
    ctx.textgen.outreach.assert_not_called()
    ctx.db.tg_autopilot_shadow_candidates.assert_not_called()


def test_live_cap_and_success_counter(monkeypatch):
    import part_tg_outreach as outreach

    ctx = context()
    ctx.app.cfg.general.autopilot.tg_outreach_mode = 'on'
    ctx.db.tg_outreach_autopilot_candidates = Mock(return_value=[ctx.db.row.copy()])
    monkeypatch.setattr(outreach, '_resolve', AsyncMock(return_value=User(id=123)))
    key = outreach._auto_day_key(ctx)
    ctx.db.set_meta(key, str(ctx.app.cfg.tg_outreach.autopilot_daily_limit))
    asyncio.run(autopilot_tick(ctx))
    ctx.textgen.outreach.assert_not_called()
    ctx.tg_client.send_message.assert_not_awaited()
    ctx.db.set_meta(key, '0')
    asyncio.run(autopilot_tick(ctx))
    ctx.tg_client.send_message.assert_awaited_once()
    assert ctx.db.get_meta(key) == '1'


def test_stopped_meta_prevents_on_mode():
    ctx = context()
    ctx.app.cfg.general.autopilot.tg_outreach_mode = 'on'
    ctx.db.set_meta('tg_autopilot_stopped', 'yes')
    asyncio.run(autopilot_tick(ctx))
    ctx.textgen.outreach.assert_not_called()
    ctx.tg_client.send_message.assert_not_awaited()


def test_legacy_enabled_with_mode_off_sends(monkeypatch):
    import part_tg_outreach as outreach

    ctx = context()
    ctx.app.cfg.general.autopilot.tg_outreach = True
    ctx.db.tg_outreach_autopilot_candidates = Mock(return_value=[ctx.db.row.copy()])
    monkeypatch.setattr(outreach, '_resolve', AsyncMock(return_value=User(id=123)))
    asyncio.run(autopilot_tick(ctx))
    ctx.tg_client.send_message.assert_awaited_once()


@pytest.mark.parametrize('handler_name', ['autopilot_off', 'autopilot_on', 'shadow_report'])
def test_autopilot_commands(handler_name):
    import part_tg_outreach as outreach

    ctx = context()
    ctx.app.cfg.general.autopilot.tg_outreach_mode = 'shadow'
    ctx.db.tg_autopilot_shadow_rows = Mock(return_value=[])
    ctx.db.set_meta('tg_autopilot_stopped', 'yes')
    registrations = Mock()
    ctx.notifier.dp = SimpleNamespace(message=registrations, callback_query=Mock())
    asyncio.run(outreach.setup(ctx))
    handler = next(call.args[0] for call in registrations.register.call_args_list
                   if call.args[0].__name__ == handler_name)
    message = SimpleNamespace(answer=AsyncMock())
    asyncio.run(handler(message))
    message.answer.assert_awaited_once()
    if handler_name == 'autopilot_off':
        assert ctx.db.get_meta('tg_autopilot_stopped')
    elif handler_name == 'autopilot_on':
        assert not ctx.db.get_meta('tg_autopilot_stopped')
        assert 'shadow' in message.answer.await_args.args[0]
    else:
        assert 'Отправил бы: 0' in message.answer.await_args.args[0]
        assert 'порог 80' in message.answer.await_args.args[0]


def test_shadow_score_only_failure_still_checks_draft(monkeypatch):
    ctx = shadow_context(monkeypatch)
    ctx.app.cfg.tg_outreach.autopilot_min_match = 80
    ctx.db.tg_autopilot_shadow_candidates.return_value[0]['match_score'] = 72
    asyncio.run(autopilot_tick(ctx))
    ctx.textgen.outreach.assert_called_once()
    args = ctx.db.add_tg_autopilot_shadow.call_args.args
    assert args[1] == 'block' and args[2].startswith('match:')
    assert args[6][-1]['name'] == 'draft' and args[6][-1]['ok']


def test_shadow_grade_failure_skips_draft(monkeypatch):
    ctx = shadow_context(monkeypatch)
    ctx.db.tg_autopilot_shadow_candidates.return_value[0]['text'] = 'Junior Recruiter\nRemote'
    asyncio.run(autopilot_tick(ctx))
    ctx.textgen.outreach.assert_not_called()
    assert ctx.db.add_tg_autopilot_shadow.call_args.args[2].startswith('grade:')


def test_shadow_checks_stored_and_migrated(tmp_path):
    import json
    import sqlite3

    path = tmp_path / 'old.sqlite'
    with sqlite3.connect(path) as conn:
        conn.execute('CREATE TABLE tg_autopilot_shadow (id INTEGER PRIMARY KEY, vacancy_id INTEGER NOT NULL UNIQUE, created_at TEXT NOT NULL, verdict TEXT NOT NULL, reason TEXT, score INTEGER, profile_key TEXT, draft TEXT)')
    db = DB(path)
    assert 'checks' in {row['name'] for row in db.conn.execute('PRAGMA table_info(tg_autopilot_shadow)')}
    db.conn.execute("INSERT INTO tg_vacancies (source_channel, message_id, text, created_at) VALUES ('c', 1, 'text', '2026-01-01')")
    db.conn.commit()
    checks = [{'name': 'match', 'ok': True, 'detail': '80'}]
    db.add_tg_autopilot_shadow(1, 'send', None, 80, None, 'draft', checks)
    assert json.loads(db.tg_autopilot_shadow_rows('2020-01-01')[0]['checks']) == checks


pytestmark = pytest.mark.usefixtures('no_style_gate')  # rule 4b: the gate is tested in test_style_gate.py


# ---- #251/#7 второй заход: лимит попыток резолва в автопилоте (находка 2) ----
def test_resolve_retry_pure_helpers():
    from part_tg_outreach.routing import resolve_retry_next, resolve_retry_state
    assert resolve_retry_state(None) == (0, 0.0) and resolve_retry_state('junk') == (0, 0.0)
    assert resolve_retry_next(1, 1000.0, 30, 3) == (False, '1|' + str(1000.0 + 30 * 60))
    assert resolve_retry_next(2, 1000.0, 30, 3) == (False, '2|' + str(1000.0 + 60 * 60))
    assert resolve_retry_next(3, 1000.0, 30, 3) == (True, None)
    assert resolve_retry_state('2|123.5') == (2, 123.5)


def test_autopilot_transient_resolve_failures_back_off_then_exhaust_with_explicit_status():
    import part_tg_outreach as outreach
    ctx = context()
    ctx.app.cfg.general.autopilot.tg_outreach = True
    ctx.db.tg_outreach_autopilot_candidates = lambda *args, **kwargs: [ctx.db.row.copy()]
    ctx.tg_client.get_entity.side_effect = ConnectionError('offline')

    asyncio.run(autopilot_tick(ctx))
    assert ctx.tg_client.get_entity.await_count == 1
    assert ctx.db.row['outreach_status'] is None                       # транзиент ≠ вердикт
    asyncio.run(autopilot_tick(ctx))                                    # пауза: сеть не трогаем, бюджет не жжём
    assert ctx.tg_client.get_entity.await_count == 1
    for _ in range(2):                                                  # паузу «проходим»
        ctx.db.set_meta(outreach._resolve_retry_key(1), ctx.db.get_meta(outreach._resolve_retry_key(1)).split('|')[0] + '|0')
        asyncio.run(autopilot_tick(ctx))
    assert ctx.tg_client.get_entity.await_count == 3
    assert ctx.db.row['outreach_status'] == 'needs_manual'
    text = ctx.notifier.send.await_args.args[0]
    assert 'не значит, что юзернейма нет' in text


def test_autopilot_never_writes_post_author_without_published_contact():
    ctx = context()
    ctx.app.cfg.general.autopilot.tg_outreach = True
    ctx.db.row.update(recruiter_contact=None, sender_username='@authorx')
    ctx.db.tg_outreach_autopilot_candidates = lambda *args, **kwargs: [ctx.db.row.copy()]
    asyncio.run(autopilot_tick(ctx))
    ctx.tg_client.get_entity.assert_not_awaited()
    ctx.tg_client.send_message.assert_not_awaited()
    ctx.textgen.outreach.assert_not_called()
    assert ctx.db.row['outreach_status'] is None     # остаётся для ручного аутрича


def test_prepare_silent_skips_author_only_without_status_change():
    import part_tg_outreach as outreach
    ctx = context()
    ctx.db.row.update(recruiter_contact='', sender_username='@authorx')
    assert asyncio.run(outreach._prepare(ctx, ctx.db.row, silent=True)) is None
    ctx.tg_client.get_entity.assert_not_awaited()
    assert ctx.db.row['outreach_status'] is None


@pytest.mark.parametrize('mode', ['on', 'shadow'])
def test_weak_cv_blocks_live_autopilot_and_shadow(monkeypatch, mode):
    import part_tg_outreach as outreach
    from core.text_gen import OutreachDraft

    if mode == 'shadow':
        ctx = shadow_context(monkeypatch)
    else:
        ctx = context()
        ctx.app.cfg.general.autopilot.tg_outreach = True
        ctx.db.tg_outreach_autopilot_candidates = lambda *args, **kwargs: [ctx.db.row.copy()]
        monkeypatch.setattr(outreach, '_resolve', AsyncMock(return_value=User(id=123)))
    ctx.textgen.outreach_draft = Mock(return_value=OutreachDraft(
        text='Подходящий черновик.', doubts=[], weak_cv=True))

    asyncio.run(autopilot_tick(ctx))

    if mode == 'shadow':
        assert ctx.db.add_tg_autopilot_shadow.call_args.args[1] == 'block'
        assert 'CV: отсутствует или не на языке вакансии' in ctx.db.add_tg_autopilot_shadow.call_args.args[2]
    else:
        assert ctx.db.row['outreach_status'] == 'needs_manual'
        ctx.tg_client.send_message.assert_not_awaited()
        ctx.tg_client.send_file.assert_not_awaited()
        assert any('CV: отсутствует или не на языке вакансии' in call.args[0]
                   for call in ctx.notifier.send.await_args_list)
