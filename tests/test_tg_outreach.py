import asyncio
import logging
import sqlite3
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from telethon.tl.types import Channel, User
from test_scoring_v2_profiles import profiles

from core.config import App, Config, Profile, TgResolveCfg
from core.notify import CHOOSE_CANCEL, Decision
from core.text_gen import OutreachDraft
from part_onboard import voice_learning_flow
from part_tg_outreach import outreach_task, tg_deferred_open, tg_deferred_options
from part_tg_outreach.routing import (
    button_route,
    contact_key,
    deferred_action,
    entity_route,
    target_username,
)


def test_target_selection():
    assert target_username('Контакт @recruiter_name', '@author_name') == '@recruiter_name'
    assert target_username('', 'author_name') == '@author_name'
    assert target_username('email@example.com', '<no username>') is None


def test_contact_key_normalizes_username():
    assert contact_key('@Recruiter') == contact_key('recruiter') == 'recruiter'


@pytest.mark.parametrize('flags,result', [((True, False, False), 'send'), ((True, True, False), 'open'), ((False, False, True), 'open'), ((False, False, False), 'open')])
def test_entity_gate(flags, result):
    assert entity_route(*flags) == result


@pytest.mark.parametrize('method,url,kind', [('telegram', None, 'callback'), ('email', None, 'callback'), ('hh', 'https://hh.ru/a', 'url'), ('linkedin', 'https://linkedin.com/a', 'url'), ('site', 'https://example.com', 'url'), ('phone', '+79990000000', None), ('none', None, None)])
def test_button_routes(method, url, kind):
    route = button_route(method, url, 7)
    assert (route[1] if route else None) == kind
    if method == 'email':
        assert route[2] == 'tgmail:7'
    if method == 'telegram':
        assert route[2] == 'tgout:7'
        assert button_route(method, url, 7, 'forward') is None


@pytest.mark.parametrize('method,url,origin,expected', [
    ('telegram', None, None, ('write', None)),
    ('telegram', None, 'forward', ('write', None)),
    ('email', None, None, ('mail', None)),
    ('phone', '+79990000000', None, ('show', '+79990000000')),
    ('hh', 'https://hh.ru/a', None, ('open', ('🟥 Открыть на HH', 'https://hh.ru/a'))),
    ('linkedin', 'https://linkedin.com/a', None, ('open', ('💼 Открыть LinkedIn', 'https://linkedin.com/a'))),
    ('site', 'https://example.com', None, ('open', ('🌐 Открыть', 'https://example.com'))),
    ('site', 'ftp://x', None, ('write', None)),
    ('site', 'javascript:alert(1)', None, ('write', None)),
    ('site', 'https://[invalid', None, ('write', None)),
    ('hh', 'http://[invalid', None, ('write', None)),
    ('site', None, None, ('write', None)),
    ('none', None, None, ('write', None)),
])
def test_deferred_action(method, url, origin, expected):
    assert deferred_action(method, url, origin) == expected


@pytest.mark.parametrize('row,first', [
    ({'apply_method': 'email'}, ('mail', '✉️ Черновик письма')),
    ({'apply_method': 'site', 'apply_url': 'https://example.com'}, ('open', '🌐 Открыть')),
    ({'apply_method': 'site', 'apply_url': 'https://[invalid'}, ('write', '✍️ Написать')),
    ({'apply_method': 'telegram'}, ('write', '✍️ Написать')),
    ({}, ('write', '✍️ Написать')),
])
def test_tg_deferred_options(row, first):
    manual = [('manual', '✅ Откликнулся вручную')] if first[0] == 'open' else []
    assert tg_deferred_options(row) == [first, *manual, ('defer', '📌 Отложить'), ('decline', '🚫 Не интересно')]


def test_deferred_phone_is_displayed_without_write_button():
    from part_tg_outreach import tg_deferred_card

    row = {'id': 1, 'apply_method': 'phone', 'apply_url': '+79990000000'}
    assert '+79990000000' in tg_deferred_card(row)
    assert tg_deferred_options(row) == [('defer', '📌 Отложить'), ('decline', '🚫 Не интересно')]


def test_deferred_card_preserves_text_within_budget():
    from part_tg_outreach import tg_deferred_card

    text = 'a' * 1000
    assert tg_deferred_card({'id': 1, 'text': text, 'apply_url': 'contact'}) == f'#1\n{text}\ncontact'


def test_deferred_card_truncates_text_to_fit_budget():
    from part_tg_outreach import tg_deferred_card

    card = tg_deferred_card({'id': 1, 'source_channel': 'channel', 'text': 'a' * 10000,
                             'apply_url': 'contact'})
    assert len(card) <= 3800
    assert card.endswith('…\ncontact')


def test_deferred_card_shows_best_profile_score():
    from part_tg_outreach import tg_deferred_card

    row = {'id': 1, 'match_scores': '{"senior_ta":{"score":92},"hrbp":{"score":70}}',
           'source_channel': 'channel', 'text': 'vacancy'}
    assert tg_deferred_card(row).splitlines() == ['#1', '🎯 Мэтч: 92% · senior_ta', 'channel', 'vacancy']


@pytest.mark.parametrize('scores, fallback, expected', [
    ('broken', 81, '🎯 Мэтч: 81%'),
    ('', None, None),
    ('broken', None, None),
    ('[]', 81, '🎯 Мэтч: 81%'),
    ('{"profile":{"score":true}}', True, None),
])
def test_deferred_card_score_fallback(scores, fallback, expected):
    from part_tg_outreach import tg_deferred_card

    row = {'match_scores': scores}
    if fallback is not None:
        row['match_score'] = fallback
    card = tg_deferred_card(row)
    assert (card.splitlines()[1] if '🎯' in card else None) == expected


def test_deferred_card_score_counts_towards_budget():
    from part_tg_outreach import tg_deferred_card

    card = tg_deferred_card({'id': 1, 'source_channel': 'channel', 'text': 'a' * 10000,
                             'apply_url': 'contact', 'match_score': 92})
    assert len(card) <= 3800
    assert card.splitlines()[:3] == ['#1', '🎯 Мэтч: 92%', 'channel']
    assert card.endswith('…\ncontact')


def test_deferred_card_accepts_sqlite_row():
    from part_tg_outreach import tg_deferred_card

    with sqlite3.connect(':memory:') as db:
        db.row_factory = sqlite3.Row
        db.execute('CREATE TABLE vacancy (id INTEGER, match_scores TEXT, text TEXT)')
        db.execute('INSERT INTO vacancy VALUES (?, ?, ?)',
                   (1, '{"profile":{"score":92}}', 'vacancy'))
        row = db.execute('SELECT * FROM vacancy').fetchone()
        assert tg_deferred_card(row) == '#1\n🎯 Мэтч: 92% · profile\nvacancy'


def test_tg_deferred_open_falls_back_when_send_rejects_url():
    url = 'https://example.com/jobs/1'
    send = AsyncMock(side_effect=[ValueError('rejected'), None])
    ctx = SimpleNamespace(notifier=SimpleNamespace(send=send), log=Mock())
    asyncio.run(tg_deferred_open(ctx, {'apply_method': 'site', 'apply_url': url}))
    assert send.await_count == 2
    assert 'reply_markup' in send.await_args_list[0].kwargs
    assert send.await_args_list[1].args == (f'Ссылка для отклика: {url}',)
    assert send.await_args_list[1].kwargs == {}
    ctx.log.warning.assert_called_once()


def test_tg_deferred_open_both_sends_fail():
    send = AsyncMock(side_effect=RuntimeError('send failed'))
    ctx = SimpleNamespace(notifier=SimpleNamespace(send=send), log=Mock())
    asyncio.run(tg_deferred_open(ctx, {'apply_method': 'site', 'apply_url': 'https://example.com'}))
    assert send.await_count == 2
    assert ctx.log.warning.call_count == 2
    assert all(call.kwargs['exc_info'] is True for call in ctx.log.warning.call_args_list)


def test_tg_deferred_open_unavailable_notice_fails():
    send = AsyncMock(side_effect=RuntimeError('send failed'))
    ctx = SimpleNamespace(notifier=SimpleNamespace(send=send), log=Mock())
    asyncio.run(tg_deferred_open(ctx, {'apply_method': 'telegram'}))
    send.assert_awaited_once_with('Ссылка для отклика недоступна.')
    ctx.log.warning.assert_called_once()
    assert ctx.log.warning.call_args.kwargs['exc_info'] is True


def test_mail_callback_reserves_guard_before_answer(monkeypatch):
    import part_tg_outreach as outreach

    async def scenario():
        ctx = context()
        callbacks = Mock()
        ctx.notifier.dp = SimpleNamespace(message=Mock(), callback_query=callbacks)
        await outreach.setup(ctx)
        callback = next(call.args[0] for call in callbacks.register.call_args_list
                        if call.args[0].__name__ == 'callback')
        mail = AsyncMock()
        monkeypatch.setattr(outreach, 'mail_task', mail)

        async def answer():
            await outreach.deferred_mail(ctx, 987656)

        cb = SimpleNamespace(data='tgmail:987656', answer=answer,
                             message=SimpleNamespace(edit_reply_markup=AsyncMock()))
        try:
            await callback(cb)
            await asyncio.sleep(0)
            mail.assert_awaited_once_with(ctx, 987656)
            ctx.notifier.send.assert_awaited_once_with('Уже обрабатывается.')
            assert ('tgmail', 987656) not in outreach._active
        finally:
            outreach._active.discard(('tgmail', 987656))

    asyncio.run(scenario())


@pytest.mark.parametrize('error', [RuntimeError('answer failed'), asyncio.CancelledError()])
def test_mail_callback_releases_guard_when_answer_fails(error):
    import part_tg_outreach as outreach

    async def scenario():
        ctx = context()
        callbacks = Mock()
        ctx.notifier.dp = SimpleNamespace(message=Mock(), callback_query=callbacks)
        await outreach.setup(ctx)
        callback = next(call.args[0] for call in callbacks.register.call_args_list
                        if call.args[0].__name__ == 'callback')
        cb = SimpleNamespace(data='tgmail:987657', answer=AsyncMock(side_effect=error))
        with pytest.raises(type(error)):
            await callback(cb)
        assert ('tgmail', 987657) not in outreach._active

    asyncio.run(scenario())


def test_deferred_mail_already_active(monkeypatch):
    import part_tg_outreach as outreach

    key = ('tgmail', 987654)
    task = AsyncMock()
    monkeypatch.setattr(outreach, 'mail_task', task)
    ctx = SimpleNamespace(notifier=SimpleNamespace(send=AsyncMock()))
    outreach._active.add(key)
    try:
        asyncio.run(outreach.deferred_mail(ctx, key[1]))
        task.assert_not_awaited()
        ctx.notifier.send.assert_awaited_once_with('Уже обрабатывается.')
        assert key in outreach._active
    finally:
        outreach._active.discard(key)


def test_deferred_mail_releases_key_on_failure(monkeypatch):
    import part_tg_outreach as outreach

    key = ('tgmail', 987655)
    monkeypatch.setattr(outreach, 'mail_task', AsyncMock(side_effect=RuntimeError('failed')))
    ctx = SimpleNamespace(notifier=SimpleNamespace(send=AsyncMock()))
    with pytest.raises(RuntimeError, match='failed'):
        asyncio.run(outreach.deferred_mail(ctx, key[1]))
    assert key not in outreach._active


class DB:
    def __init__(self):
        self.row = dict(id=1, apply_method='telegram', origin_kind='user', outreach_status=None,
                        recruiter_contact='@recruiter', sender_username=None, apply_url=None, text='vacancy remote',
                        match_scores=None, match_score=90)
        self.meta = {}
    def get_tg_vacancy(self, _):
        return self.row.copy()
    def update_tg_vacancy(self, _, **fields):
        self.row.update(fields)
    def get_meta(self, key):
        return self.meta.get(key)
    def set_meta(self, key, value):
        self.meta[key] = value


def context():
    db = DB()
    cfg = SimpleNamespace(general=SimpleNamespace(timezone='UTC', autopilot=SimpleNamespace(tg_outreach=False, tg_outreach_mode='off')),
                          tg_outreach=SimpleNamespace(daily_limit=15, autopilot_min_match=70, autopilot_interval_min=20,
                              autopilot_daily_limit=4, autopilot_quiet_start=0, autopilot_quiet_end=0,
                              shadow_silence_days=3, shadow_window_days=7, shadow_min_samples=10, shadow_target=.9, shadow_min_match=70),
                          resumes=[], letters=Config().letters, tg_resolve=TgResolveCfg(gap_seconds=[0, 0]))

    profile, _ = profiles()
    profile.headline = 'Recruiter'
    app = SimpleNamespace(cfg=cfg, profile=profile, profiles={})
    app.profile_for = lambda key: App.profile_for(app, key)
    textgen = SimpleNamespace(outreach=Mock(return_value='draft'))
    textgen.outreach_draft = Mock(side_effect=lambda *args, **kwargs: OutreachDraft(textgen.outreach(*args, **kwargs), []))
    return SimpleNamespace(db=db, app=app, log=logging.getLogger('test'),
                           notifier=SimpleNamespace(send=AsyncMock(), confirm=AsyncMock(return_value=Decision('send', 'edited')),
                                                    triage=AsyncMock(return_value='defer'),
                                                    choose=AsyncMock(side_effect=lambda **kwargs: kwargs['default_key'])),
                           textgen=textgen,
                           tg_client=SimpleNamespace(get_entity=AsyncMock(return_value=User(id=123)),
                                                     send_message=AsyncMock(), send_file=AsyncMock()),
                           tg_flood_until=0, scheduler=SimpleNamespace(add_job=Mock()))


def run(ctx):
    asyncio.run(outreach_task(ctx, 1))


@pytest.mark.parametrize('doubts', [[('Location?', ''), ('Experience?', 'Five years')], []])
def test_manual_doubts_are_owner_only(monkeypatch, doubts):
    import part_tg_outreach as outreach

    ctx = context()
    ctx.textgen.outreach_draft = Mock(return_value=OutreachDraft('draft', doubts))
    monkeypatch.setattr(outreach, '_prepare', AsyncMock(return_value=('entity', '@recruiter')))
    deliver = AsyncMock()
    monkeypatch.setattr(outreach, '_deliver', deliver)
    run(ctx)
    header = ctx.notifier.confirm.await_args.kwargs['header']
    assert ('🧭 Сомнения рекрутёра' in header) == bool(doubts)
    if doubts:
        assert 'Location? → нечем снять — подумай' in header
        assert 'Experience? → Five years' in header
    assert ctx.notifier.confirm.await_args.args[0] == 'draft'
    assert deliver.await_args.args[4] == 'edited'
    assert deliver.await_args.kwargs['bot_draft'] == 'draft'


@pytest.mark.parametrize('email', [False, True])
def test_company_leak_warning_in_manual_draft(monkeypatch, email):
    import part_tg_outreach as outreach

    ctx = context()
    ctx.textgen.outreach_draft = Mock(return_value=OutreachDraft('Worked at Acme', [], ['Acme']))
    if email:
        ctx.db.row['apply_method'] = 'email'
        asyncio.run(outreach.mail_task(ctx, 1))
        preview = ctx.notifier.send.await_args.args[0]
    else:
        monkeypatch.setattr(outreach, '_prepare', AsyncMock(return_value=('entity', '@recruiter')))
        monkeypatch.setattr(outreach, '_deliver', AsyncMock())
        run(ctx)
        preview = ctx.notifier.confirm.await_args.kwargs['header']
    assert preview.startswith('⚠️ В письме осталось название компании: Acme — поправь перед отправкой\n')


@pytest.mark.parametrize('handler_name,payload,field,value', [
    ('on_skip_cb', 'tgskip:1', 'user_feedback', 'disliked'),
    ('on_defer_cb', 'tgdefer:1', 'outreach_status', 'deferred'),
])
def test_smoke_callbacks_change_state_without_action_log(handler_name, payload, field, value):
    import part_tg_outreach as outreach

    async def scenario():
        ctx = context()
        ctx.db.row['is_test'] = 1
        ctx.db.row['user_feedback'] = None
        ctx.db.log = Mock()
        callbacks = Mock()
        ctx.notifier.dp = SimpleNamespace(message=Mock(), callback_query=callbacks)
        await outreach.setup(ctx)
        handler = next(call.args[0] for call in callbacks.register.call_args_list
                       if call.args[0].__name__ == handler_name)
        cb = SimpleNamespace(data=payload, answer=AsyncMock(),
                             message=SimpleNamespace(edit_reply_markup=AsyncMock()))
        await handler(cb)
        assert ctx.db.row[field] == value
        ctx.db.log.assert_not_called()

    asyncio.run(scenario())


def test_smoke_outreach_uses_saved_messages_and_skips_contact_bookkeeping(tmp_path):
    ctx = context()
    ctx.app.root = tmp_path
    ctx.db.row['is_test'] = 1
    run(ctx)
    ctx.tg_client.get_entity.assert_not_awaited()
    ctx.tg_client.send_message.assert_awaited_once_with('me', 'edited')
    assert not any(k.startswith(('tg_outreach_contacted:', 'tg_outreach_sent:')) for k in ctx.db.meta)
    assert 'Избранное' in ctx.notifier.confirm.await_args.kwargs['header']


def test_smoke_deliver_refuses_other_recipient(tmp_path):
    import part_tg_outreach as outreach
    ctx = context()
    ctx.app.root = tmp_path
    ctx.db.row['is_test'] = 1
    asyncio.run(outreach._deliver(ctx, 1, User(id=123), '@recruiter', 'text', letter_variant='neutral'))
    ctx.tg_client.send_message.assert_not_awaited()
    ctx.tg_client.send_file.assert_not_awaited()
    assert ctx.db.row['outreach_status'] is None


def test_autopilot_rejects_test_row_even_if_query_returns_it():
    import part_tg_outreach as outreach
    ctx = context()
    ctx.app.cfg.general.autopilot.tg_outreach = True
    ctx.db.row['is_test'] = 1
    ctx.db.tg_outreach_autopilot_candidates = Mock(return_value=[ctx.db.row])
    asyncio.run(outreach.autopilot_tick(ctx))
    ctx.tg_client.get_entity.assert_not_awaited()
    ctx.tg_client.send_message.assert_not_awaited()


@pytest.mark.parametrize('length', [1024, 1025])
def test_deliver_with_cv(tmp_path, length):
    import part_tg_outreach as outreach

    ctx = context()
    ctx.app.root = tmp_path
    path = tmp_path / 'data' / 'cv' / 'cv.pdf'
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b'cv')
    ent = User(id=123)
    text = 'x' * length
    asyncio.run(outreach._deliver(ctx, 1, ent, '@recruiter', text, cv_path='data/cv/cv.pdf', letter_variant='neutral'))
    if length <= 1024:
        ctx.tg_client.send_file.assert_awaited_once_with(ent, path, caption=text)
        ctx.tg_client.send_message.assert_not_awaited()
    else:
        ctx.tg_client.send_message.assert_awaited_once_with(ent, text)
        ctx.tg_client.send_file.assert_awaited_once_with(ent, path)
    assert ctx.db.meta[outreach._day_key(ctx)] == '1'
    assert ctx.db.meta['tg_outreach_contacted:recruiter'] == '1'


@pytest.mark.parametrize('count,split', [(512, False), (513, True)])
def test_deliver_cv_caption_uses_utf16_length(tmp_path, count, split):
    import part_tg_outreach as outreach

    ctx = context()
    ctx.app.root = tmp_path
    path = tmp_path / 'data' / 'cv' / 'cv.pdf'
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b'cv')
    ent = User(id=123)
    text = '\U0001f600' * count
    asyncio.run(outreach._deliver(ctx, 1, ent, '@recruiter', text, cv_path='data/cv/cv.pdf', letter_variant='neutral'))
    if split:
        ctx.tg_client.send_message.assert_awaited_once_with(ent, text)
        ctx.tg_client.send_file.assert_awaited_once_with(ent, path)
    else:
        ctx.tg_client.send_message.assert_not_awaited()
        ctx.tg_client.send_file.assert_awaited_once_with(ent, path, caption=text)


def test_mail_task_keeps_signature():
    from part_tg_outreach import mail_task

    ctx = context()
    ctx.db.row['apply_method'] = 'email'
    asyncio.run(mail_task(ctx, 1))
    assert ctx.textgen.outreach.call_args.kwargs.get('with_signature', True) is True
    assert ctx.textgen.outreach_draft.call_args.kwargs['has_cv'] is True
    assert 'match_score' in ctx.textgen.outreach_draft.call_args.kwargs      # #264


def test_mail_task_does_not_record_variant():
    import part_tg_outreach as outreach

    ctx = context()
    ctx.db.row['apply_method'] = 'email'
    before = ctx.db.row.copy(), ctx.db.meta.copy()
    asyncio.run(outreach.mail_task(ctx, 1))
    assert 'variant' not in ctx.textgen.outreach_draft.call_args.kwargs
    assert (ctx.db.row, ctx.db.meta) == before


def test_deliver_missing_cv_blocks_send(tmp_path):
    import part_tg_outreach as outreach

    ctx = context()
    ctx.app.root = tmp_path
    asyncio.run(outreach._deliver(ctx, 1, User(id=123), '@recruiter', 'draft', cv_path='data/cv/missing.pdf', letter_variant='neutral'))
    ctx.tg_client.send_message.assert_not_awaited()
    ctx.tg_client.send_file.assert_not_awaited()
    assert ctx.db.row['outreach_status'] == 'needs_manual'
    assert not ctx.db.meta
    ctx.notifier.send.assert_awaited_once()


def test_deliver_without_cv_sends_message():
    import part_tg_outreach as outreach

    ctx = context()
    ent = User(id=123)
    asyncio.run(outreach._deliver(ctx, 1, ent, '@recruiter', 'draft', letter_variant='neutral'))
    ctx.tg_client.send_message.assert_awaited_once_with(ent, 'draft')
    ctx.tg_client.send_file.assert_not_awaited()
    assert ctx.db.meta[outreach._day_key(ctx)] == '1'


def test_deliver_long_text_records_sent_when_cv_fails(tmp_path, caplog):
    import part_tg_outreach as outreach

    ctx = context()
    ctx.app.root = tmp_path
    path = tmp_path / 'data' / 'cv' / 'cv.pdf'
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b'cv')
    ctx.tg_client.send_file.side_effect = RuntimeError('upload failed')
    ctx.db.set_meta = Mock(wraps=ctx.db.set_meta)
    ent = User(id=123)
    text = 'x' * 1025
    asyncio.run(outreach._deliver(ctx, 1, ent, '@recruiter', text, cv_path='data/cv/cv.pdf', letter_variant='neutral'))
    ctx.tg_client.send_message.assert_awaited_once_with(ent, text)
    ctx.tg_client.send_file.assert_awaited_once_with(ent, path)
    assert ctx.db.row['outreach_status'] == 'sent'
    ctx.db.set_meta.assert_any_call('tg_outreach_contacted:recruiter', '1')
    ctx.db.set_meta.assert_any_call(outreach._day_key(ctx), '1')
    assert ctx.db.set_meta.call_count == 2
    ctx.notifier.send.assert_any_await('⚠️ Текст ушёл, а CV не отправилось — пришли CV @recruiter вручную')
    assert any(record.levelno == logging.WARNING and 'CV не доставлен' in record.message
               for record in caplog.records)


def test_autopilot_uses_same_cv_path_without_doubts_call(monkeypatch):
    import part_tg_outreach as outreach

    ctx = context()
    ctx.app.cfg.general.autopilot.tg_outreach = True
    ctx.db.tg_outreach_autopilot_candidates = lambda *args, **kwargs: [ctx.db.row.copy()]
    monkeypatch.setattr(outreach, '_resolve', AsyncMock(return_value=User(id=123)))
    paths = Mock(side_effect=['data/cv/first.pdf', 'data/cv/changed.pdf'])
    monkeypatch.setattr(outreach, 'effective_cv_path', paths)
    monkeypatch.setattr(outreach.letter_cv, 'cv_path_for_language', lambda root, path, russian: path)
    monkeypatch.setattr(outreach.letter_cv, 'cv_texts', lambda root, path: [])
    ctx.app.root = '.'
    from core.text_gen import OutreachDraft
    gen = SimpleNamespace(outreach_draft=Mock(return_value=OutreachDraft('Hello. Five years recruiting.', [])))
    ctx.textgen = gen
    deliver = AsyncMock()
    monkeypatch.setattr(outreach, '_deliver', deliver)
    asyncio.run(outreach.autopilot_tick(ctx))
    paths.assert_called_once()
    assert gen.outreach_draft.call_args.kwargs['has_cv'] is True and gen.outreach_draft.call_args.kwargs['doubts'] == []
    assert gen.outreach_draft.call_args.kwargs['match_score'] == ctx.db.row['match_score']      # #264
    assert deliver.await_args.kwargs['cv_path'] == 'data/cv/first.pdf'


def test_single_profile_mode_does_not_attach_binding_cv(tmp_path):
    import part_tg_outreach as outreach
    from core.scoring import effective_cv_path

    ctx = context()
    ctx.app.root = tmp_path
    ctx.app.cfg.resumes = [SimpleNamespace(key='lead', cv_path='lead.pdf')]
    (tmp_path / 'lead.pdf').write_bytes(b'cv')
    assert effective_cv_path(ctx, 'lead') == ''
    ent = User(id=123)
    asyncio.run(outreach._deliver(ctx, 1, ent, '@recruiter', 'draft',
                                  cv_path=effective_cv_path(ctx, 'lead'), letter_variant='neutral'))
    ctx.tg_client.send_message.assert_awaited_once_with(ent, 'draft')
    ctx.tg_client.send_file.assert_not_awaited()


@pytest.mark.parametrize('scores', [None, '{broken'])
def test_autopilot_missing_winner_does_not_attach_default_cv(tmp_path, monkeypatch, scores):
    import part_tg_outreach as outreach

    ctx = context()
    ctx.app.root = tmp_path
    lead, project = profiles()
    for profile in (lead, project):
        profile.headline = 'Recruiter'
        profile.target_roles = ['Recruiter']
    ctx.app.profile = lead
    ctx.app.profiles = {'lead': lead, 'project': project}
    ctx.app.cfg.resumes = [SimpleNamespace(key='lead', cv_path='data/cv/lead.pdf'),
                           SimpleNamespace(key='project', cv_path='data/cv/project.pdf')]
    if scores is None:
        del ctx.db.row['match_scores']
    else:
        ctx.db.row['match_scores'] = scores
    (tmp_path / 'data' / 'cv').mkdir(parents=True)
    (tmp_path / 'data' / 'cv' / 'lead.pdf').write_bytes(b'cv')
    ctx.app.cfg.general.autopilot.tg_outreach = True
    ctx.db.tg_outreach_autopilot_candidates = lambda *args, **kwargs: [ctx.db.row.copy()]
    monkeypatch.setattr(outreach, '_resolve', AsyncMock(return_value=User(id=123)))
    ctx.log = Mock()
    before = ctx.db.row.copy()
    asyncio.run(outreach.autopilot_tick(ctx))
    assert ctx.db.row == before
    assert ctx.db.row['outreach_status'] is None
    assert sum('профиль-победитель не найден' in str(call.args)
               for call in ctx.log.warning.call_args_list) == 1
    ctx.notifier.send.assert_not_awaited()
    ctx.textgen.outreach.assert_not_called()
    ctx.tg_client.send_message.assert_not_awaited()
    ctx.tg_client.send_file.assert_not_awaited()


@pytest.mark.parametrize('auto', [False, True])
def test_selected_profile_cv_is_used(tmp_path, monkeypatch, auto):
    import part_tg_outreach as outreach

    ctx = context()
    ctx.app.root = tmp_path
    lead, project = profiles()
    ctx.app.profiles = {'lead': lead, 'project': project}
    ctx.app.cfg.resumes = [SimpleNamespace(key='lead', title='lead', cv_path='data/cv/lead.pdf'),
                           SimpleNamespace(key='project', title='project', cv_path='data/cv/project.pdf')]
    ctx.db.row['match_scores'] = '{"lead":{"score":40},"project":{"score":90}}'
    (tmp_path / 'data' / 'cv').mkdir(parents=True)
    (tmp_path / 'data' / 'cv' / 'project.pdf').write_bytes(b'cv')
    monkeypatch.setattr(outreach, '_resolve', AsyncMock(return_value=User(id=123)))
    if auto:
        ctx.app.cfg.general.autopilot.tg_outreach = True
        ctx.db.tg_outreach_autopilot_candidates = lambda *args, **kwargs: [ctx.db.row.copy()]
        asyncio.run(outreach.autopilot_tick(ctx))
    else:
        ctx.notifier.choose = AsyncMock(return_value='project')
        run(ctx)
    assert ctx.textgen.outreach.call_args.kwargs['with_signature'] is False
    assert ctx.tg_client.send_file.await_args.args[1] == tmp_path / 'data' / 'cv' / 'project.pdf'


@pytest.mark.parametrize('scores,expected_key', [
    ('{"lead":{"score":40},"project":{"score":72}}', 'project'),
    ('{broken', 'lead'),
    ('null', 'lead'),
])
def test_outreach_uses_best_profile(scores, expected_key, monkeypatch):
    import part_tg_outreach as outreach

    ctx = context()
    lead, project = Profile(name='lead'), Profile(name='project')
    ctx.app.profile = lead
    ctx.app.profiles = {'lead': lead, 'project': project}
    ctx.app.cfg.resumes = [SimpleNamespace(key=k, title=k) for k in ('lead', 'project')]
    ctx.notifier.choose = AsyncMock(side_effect=lambda **kwargs: kwargs['default_key'])
    ctx.db.row['match_scores'] = scores
    monkeypatch.setattr(outreach, '_resolve', AsyncMock(return_value=User(id=123)))
    ctx.notifier.confirm.return_value = Decision('skip', '')
    run(ctx)
    assert ctx.textgen.outreach.call_args.args[1] is ctx.app.profiles[expected_key]


def test_outreach_uses_manually_chosen_profile(monkeypatch):
    import part_tg_outreach as outreach

    ctx = context()
    ctx.app.profiles = {'lead': Profile(name='lead'), 'project': Profile(name='project')}
    ctx.app.cfg.resumes = [SimpleNamespace(key=k, title=k) for k in ('lead', 'project')]
    ctx.db.row['match_scores'] = '{"lead":{"score":90},"project":{"score":40}}'
    ctx.notifier.choose = AsyncMock(return_value='project')
    ctx.notifier.confirm.return_value = Decision('skip', '')
    monkeypatch.setattr(outreach, '_resolve', AsyncMock(return_value=User(id=123)))
    run(ctx)
    assert ctx.textgen.outreach.call_args.args[1] is ctx.app.profiles['project']
    assert ctx.notifier.choose.await_args.kwargs['default_key'] == 'lead'


def test_profile_for_vacancy_accepts_sqlite_row():
    from core.scoring import profile_for_vacancy

    ctx = context()
    lead, project = Profile(name='lead'), Profile(name='project')
    ctx.app.profile = lead
    ctx.app.profiles = {'lead': lead, 'project': project}
    with sqlite3.connect(':memory:') as conn:
        conn.row_factory = sqlite3.Row
        row = conn.execute(
            'SELECT ? AS id, ? AS match_scores',
            (1, '{"lead":{"score":40},"project":{"score":72}}'),
        ).fetchone()
        assert profile_for_vacancy(ctx, row, '[tg_outreach]') is project


def test_profile_for_vacancy_missing_match_scores_uses_default():
    from core.scoring import profile_for_vacancy

    ctx = context()
    with sqlite3.connect(':memory:') as conn:
        conn.row_factory = sqlite3.Row
        row = conn.execute('SELECT ? AS id', (1,)).fetchone()
        for vacancy in ({'id': 1}, row):
            assert profile_for_vacancy(ctx, vacancy) is ctx.app.profile


def test_happy_and_duplicate(monkeypatch):
    import part_tg_outreach as outreach
    monkeypatch.setattr(outreach, 'letter_variant', Mock(return_value='tone'))
    ctx = context()
    run(ctx)
    assert ctx.db.row['outreach_status'] == 'sent'
    assert ctx.db.row['outreach_text'] == 'edited'
    assert ctx.db.row['bot_draft'] == 'draft'
    assert ctx.db.row['letter_variant'] == 'tone'
    assert 'variant' not in ctx.textgen.outreach_draft.call_args.kwargs
    assert ctx.db.meta['tg_outreach_contacted:recruiter'] == '1'
    assert '⚠️' not in ctx.notifier.confirm.await_args.kwargs['header']
    assert sum(int(v) for k, v in ctx.db.meta.items() if k.startswith('tg_outreach_sent:')) == 1
    ctx.tg_client.send_message.assert_awaited_once()
    run(ctx)
    ctx.tg_client.send_message.assert_awaited_once()


def test_style_warning_is_visible_and_does_not_block(monkeypatch):
    import part_tg_outreach as outreach

    monkeypatch.setattr(outreach, '_resolve', AsyncMock(return_value=User(id=123)))
    ctx = context()
    ctx.textgen.outreach.return_value = 'Это значит, что я полезен. Мне близка ваша миссия.'
    run(ctx)
    header = ctx.notifier.confirm.await_args.kwargs['header']
    assert 'стиль: проверь' in header and 'нейро:' in header
    assert '⚠️ Проверь стиль. ' not in header
    ctx.tg_client.send_message.assert_awaited_once()


def test_mail_shows_style_and_neuro_warnings():
    from part_tg_outreach import mail_task
    ctx = context()
    ctx.db.row['apply_method'] = 'email'
    ctx.textgen.outreach.return_value = 'Это значит, что я полезен. Мне близка ваша миссия.'
    asyncio.run(mail_task(ctx, 1))
    message = ctx.notifier.send.await_args.args[0]
    assert 'стиль: проверь' in message and 'нейро:' in message


def test_autopilot_ignores_neuro_and_style_warnings():
    from part_tg_outreach import _blocking_violations
    assert _blocking_violations(['нейро: метафора', 'стиль: проверь']) == []
    assert _blocking_violations(['нейро: метафора', 'email: чужой']) == ['email: чужой']


def test_draft_warning_priority_truncation_and_contrast():
    from part_tg_outreach import _draft_warnings, _guard_warning
    ctx = context()
    warns = _draft_warnings(ctx, ctx.app.profile, 'Не слова, а дела, а не просто подбор.', '')
    assert any('нейро: противопоставление' in line for line in warns)
    assert not any(line.startswith('стиль:') for line in warns)
    warns = _draft_warnings(ctx, ctx.app.profile, 'Не слова, а дела. У меня нет опыта.', '')
    assert any('нейро: противопоставление' in line for line in warns)
    assert 'стиль: проверь шаблоны/оправдательные перефразы' in warns
    assert any(line.startswith('стиль:') for line in _draft_warnings(ctx, ctx.app.profile, 'Это значит, что я полезен.', ''))
    header = _guard_warning(['нейро: ' + str(i) for i in range(11)] + ['email: чужой'])
    assert header.index('email: чужой') < header.index('нейро:')
    assert '… и ещё 2' in header and 'нейро: 9' not in header


def test_autopilot_logs_neuro_flags_and_sends(monkeypatch, caplog):
    import part_tg_outreach as outreach
    ctx = context()
    ctx.app.cfg.general.autopilot.tg_outreach = True
    ctx.textgen.outreach.return_value = 'Мне близка ваша миссия.'
    ctx.db.tg_outreach_autopilot_candidates = lambda *args, **kwargs: [ctx.db.row.copy()]
    monkeypatch.setattr(outreach, '_resolve', AsyncMock(return_value=User(id=123)))
    with caplog.at_level(logging.INFO, logger='test'):
        asyncio.run(outreach.autopilot_tick(ctx))
    assert '[tg_outreach] нейро-флаги' in caplog.text
    assert 'company_pitch' in caplog.text
    ctx.tg_client.send_message.assert_awaited_once()


@pytest.mark.parametrize('vacancy', [
    'В сопроводительном укажите «@hr»',
    'В отклике укажите: ожидания по зарплате',
])
def test_autopilot_unsafe_code_phrase_requires_manual_review(monkeypatch, vacancy):
    import part_tg_outreach as outreach
    ctx = context()
    ctx.app.cfg.general.autopilot.tg_outreach = True
    ctx.db.row['text'] = vacancy + ' Удалённо.'
    ctx.db.tg_outreach_autopilot_candidates = lambda *args, **kwargs: [ctx.db.row.copy()]
    monkeypatch.setattr(outreach, '_resolve', AsyncMock(return_value=User(id=123)))
    deliver = AsyncMock()
    monkeypatch.setattr(outreach, '_deliver', deliver)
    asyncio.run(outreach.autopilot_tick(ctx))
    assert ctx.db.row['outreach_status'] == 'needs_manual'
    assert 'кодовая фраза работодателя требует ручной проверки' in ctx.notifier.send.await_args.args[0]
    deliver.assert_not_awaited()


def test_outreach_code_phrase_confirmation_header(monkeypatch):
    import part_tg_outreach as outreach
    ctx = context()
    ctx.db.row['text'] = 'В отклике укажите «банан»'
    ctx.textgen.outreach.return_value = 'Здравствуйте!\nбанан'
    ctx.notifier.confirm.return_value = Decision('skip', '')
    monkeypatch.setattr(outreach, '_resolve', AsyncMock(return_value=User(id=123)))
    run(ctx)
    assert '🔑 Кодовая фраза работодателя: «банан» — вставлена дословно' in ctx.notifier.confirm.await_args.kwargs['header']


def test_mail_code_phrase_header():
    import part_tg_outreach as outreach
    ctx = context()
    ctx.db.row.update(apply_method='email', text='В отклике укажите «банан»')
    ctx.textgen.outreach.return_value = 'Здравствуйте!\nбанан'
    asyncio.run(outreach.mail_task(ctx, 1))
    assert '🔑 Кодовая фраза работодателя: «банан» — вставлена дословно' in ctx.notifier.send.await_args.args[0]


def test_repeat_contact_warns_but_can_send(monkeypatch):
    import part_tg_outreach as outreach
    monkeypatch.setattr(outreach, '_resolve', AsyncMock(return_value=User(id=123)))
    ctx = context()
    ctx.db.row['recruiter_contact'] = '@Recruiter'
    run(ctx)
    ctx.db.row.update(id=2, recruiter_contact='@recruiter', outreach_status=None)
    asyncio.run(outreach_task(ctx, 2))
    assert 'уже писали' in ctx.notifier.confirm.await_args.kwargs['header']
    assert '#1' in ctx.notifier.confirm.await_args.kwargs['header']
    assert ctx.tg_client.send_message.await_count == 2
    assert ctx.db.meta['tg_outreach_contacted:recruiter'] == '2'


def test_skip(monkeypatch):
    ctx = context()
    ctx.notifier.confirm.return_value = Decision('skip', '')
    run(ctx)
    assert ctx.db.row['outreach_status'] == 'deferred'
    assert not [k for k in ctx.db.meta if not k.startswith('tg_resolves:')]   # счётчик резолвов гейта — не контакт
    ctx.tg_client.send_message.assert_not_awaited()


@pytest.mark.parametrize('choice,status', [('defer', 'deferred'), ('decline', 'declined')])
def test_cancel_profile_triage(monkeypatch, choice, status):
    import part_tg_outreach as outreach

    ctx = context()
    monkeypatch.setattr(outreach, '_resolve', AsyncMock(return_value=User(id=123)))
    ctx.notifier.choose = AsyncMock(return_value=CHOOSE_CANCEL)
    ctx.notifier.triage.return_value = choice
    run(ctx)
    assert ctx.db.row['outreach_status'] == status
    assert ctx.notifier.choose.await_args.kwargs['allow_cancel'] is True
    assert ctx.notifier.choose.await_args.kwargs['allow_back'] is False
    ctx.notifier.confirm.assert_not_awaited()
    ctx.tg_client.send_message.assert_not_awaited()


@pytest.mark.parametrize('restart', ['back', 'write'])
def test_dialog_restart_redrafts_and_sends(monkeypatch, restart):
    import part_tg_outreach as outreach

    ctx = context()
    monkeypatch.setattr(outreach, '_resolve', AsyncMock(return_value=User(id=123)))
    ctx.notifier.choose.side_effect = ['first', 'second']
    ctx.notifier.confirm.side_effect = [Decision('back' if restart == 'back' else 'skip', ''),
                                        Decision('send', 'edited')]
    ctx.notifier.triage.return_value = 'write'
    run(ctx)
    assert ctx.notifier.choose.await_count == 2
    assert ctx.textgen.outreach.call_count == 2
    assert ctx.notifier.confirm.await_args.kwargs['allow_back'] is True
    assert ctx.db.row['outreach_status'] == 'sent'
    ctx.tg_client.send_message.assert_awaited_once()


@pytest.mark.parametrize('status', ['deferred', 'declined'])
def test_normal_entry_does_not_reopen_triaged_vacancy(monkeypatch, status):
    import part_tg_outreach as outreach

    ctx = context()
    ctx.db.row['outreach_status'] = status
    prepare = AsyncMock()
    monkeypatch.setattr(outreach, '_prepare', prepare)
    asyncio.run(outreach._run(ctx, 1, 'tgout'))
    prepare.assert_not_awaited()


@pytest.mark.parametrize('reason', ['limit', 'flood', 'no_contact', 'disabled'])
def test_block_before_resolve(reason, monkeypatch):
    import part_tg_outreach as outreach
    ctx = context()
    if reason == 'limit':
        ctx.db.set_meta(outreach._day_key(ctx), '15')
    elif reason == 'flood':
        monkeypatch.setattr(outreach, 'in_flood_backoff', lambda _: True)
    elif reason == 'disabled':
        ctx.db.set_meta('tg_outreach_disabled', '1')
    else:
        ctx.db.row.update(recruiter_contact=None, sender_username=None)
    run(ctx)
    ctx.tg_client.get_entity.assert_not_awaited()
    ctx.tg_client.send_message.assert_not_awaited()
    assert ctx.db.row['outreach_status'] == ('no_contact' if reason == 'no_contact' else None)


@pytest.mark.parametrize('name,status,pause,disabled', [
    ('FloodWaitError', 'pending', True, False),
    ('PeerFloodError', 'needs_manual', False, True),
    ('UserPrivacyRestrictedError', 'needs_manual', False, False),
    ('UserIsBlockedError', 'needs_manual', False, False)])
def test_send_errors(name, status, pause, disabled, monkeypatch):
    import part_tg_outreach as outreach
    backoff = Mock()
    monkeypatch.setattr(outreach, 'set_flood_backoff', backoff)
    ctx = context()
    ctx.tg_client.send_message.side_effect = type(name, (Exception,), {})()
    run(ctx)
    assert ctx.db.row['outreach_status'] == status
    # Ошибка отправки НЕ инкрементит дневной кап:
    assert not any(k.startswith('tg_outreach_sent:') for k in ctx.db.meta)
    # PeerFlood durable-отключает аутрич (нужно ручное /outreach_on), остальные — нет:
    assert ('tg_outreach_disabled' in ctx.db.meta) == disabled
    assert backoff.called == pause
    ctx.notifier.send.assert_awaited()


def test_deferred_manual_send_flood_wait_keeps_deferred(monkeypatch):
    import part_tg_outreach as outreach

    ctx = context()
    ctx.db.row['outreach_status'] = 'deferred'
    monkeypatch.setattr(outreach, '_resolve', AsyncMock(return_value=User(id=123)))
    backoff = Mock()
    monkeypatch.setattr(outreach, 'set_flood_backoff', backoff)
    ctx.tg_client.send_message.side_effect = type('FloodWaitError', (Exception,), {})()
    run(ctx)
    ctx.notifier.choose.assert_awaited_once()
    ctx.notifier.confirm.assert_awaited_once()
    ctx.tg_client.send_message.assert_awaited_once()
    backoff.assert_called_once()
    assert ctx.db.row['outreach_status'] == 'deferred'


def test_auto_deliver_does_not_send_deferred():
    import part_tg_outreach as outreach

    ctx = context()
    ctx.app.cfg.general.autopilot.tg_outreach = True
    ctx.db.row['outreach_status'] = 'deferred'
    asyncio.run(outreach._deliver(ctx, 1, User(id=123), '@recruiter', 'draft', auto=True, letter_variant='neutral'))
    ctx.tg_client.send_message.assert_not_awaited()
    assert ctx.db.row['outreach_status'] == 'deferred'


@pytest.mark.parametrize('entity', [User(id=1, bot=True), Channel(id=1, title='channel', photo=None, date=None)])
def test_nonhuman(entity, monkeypatch):
    ctx = context()
    ctx.tg_client.get_entity.return_value = entity
    run(ctx)
    ctx.tg_client.send_message.assert_not_awaited()
    ctx.notifier.confirm.assert_not_awaited()


def test_no_contact_long_list_uses_notifier():
    from part_tg_outreach import setup

    ctx = context()
    message_register = Mock()
    ctx.notifier.dp = SimpleNamespace(
        message=SimpleNamespace(register=message_register),
        callback_query=SimpleNamespace(register=Mock()),
    )
    ctx.db.tg_no_contact_list = lambda: [
        dict(id=i, source_channel="channel", text="vacancy", apply_url="https://example.com/" + "x" * 300)
        for i in range(20)
    ]
    asyncio.run(setup(ctx))
    handler = next(call.args[0] for call in message_register.call_args_list
                   if call.args[0].__name__ == "no_contact")
    message = SimpleNamespace(answer=AsyncMock())
    asyncio.run(handler(message))
    ctx.notifier.send.assert_awaited_once()
    assert len(ctx.notifier.send.await_args.args[0]) > 4096
    message.answer.assert_not_awaited()


pytestmark = pytest.mark.usefixtures('no_style_gate')  # rule 4b: the gate is tested in test_style_gate.py


def test_deliver_writes_letter_profile_and_schedules_learning(monkeypatch):
    import part_tg_outreach as outreach

    scheduled = []
    monkeypatch.setattr(voice_learning_flow, 'schedule', lambda ctx, key: scheduled.append(key))
    ctx = context()
    asyncio.run(outreach._deliver(ctx, 1, User(id=123), '@recruiter', 'final', letter_variant='manner',
                                  bot_draft='draft', letter_profile='p1'))
    assert ctx.db.row['letter_profile'] == 'p1' and ctx.db.row['bot_draft'] == 'draft'
    assert scheduled == ['p1']


def test_deliver_test_row_does_not_schedule_learning(monkeypatch):
    import part_tg_outreach as outreach

    scheduled = []
    monkeypatch.setattr(voice_learning_flow, 'schedule', lambda ctx, key: scheduled.append(key))
    ctx = context()
    ctx.db.row['is_test'] = 1
    asyncio.run(outreach._deliver(ctx, 1, ('me', 'Saved Messages'), '@recruiter', 'final', letter_variant='manner',
                                  bot_draft='draft', letter_profile='p1'))
    assert scheduled == []


def test_confirmation_warnings_flag_template_closing():
    from part_hh.runner import _guard_cover
    from part_tg_outreach import _draft_warnings

    ctx = context()
    draft = 'Опыт в найме. Спасибо за внимание'
    for warnings in (_draft_warnings(ctx, Profile(), draft, ''), _guard_cover(ctx, draft)):
        assert any('шаблонный финал' in line for line in warnings)


# ---- #251: анти-бан аутрича поверх общего гейта резолвов (#7) ----
def test_resolve_budget_exhausted_defers_without_network_or_status_change():
    """Общий суточный бюджет резолвов исчерпан: сети нет, статус вакансии не трогаем (отказ гейта ≠ «нет юзернейма»)."""
    from core.resolve_gate import used_today
    ctx = context()
    ctx.app.cfg.tg_resolve = TgResolveCfg(gap_seconds=[0, 0], daily_cap=2, interactive_reserve=1)
    ctx.db.set_meta(_budget_key(ctx), '2')
    assert used_today(ctx) == 2
    run(ctx)
    ctx.tg_client.get_entity.assert_not_awaited()
    ctx.tg_client.send_message.assert_not_awaited()
    assert ctx.db.row['outreach_status'] is None
    ctx.notifier.send.assert_awaited()


def _budget_key(ctx):
    from core.resolve_gate import _day_key
    return _day_key(ctx)


@pytest.mark.parametrize('error,status', [
    (type('UsernameNotOccupiedError', (Exception,), {})('no such user'), 'needs_manual'),
    (ValueError('Request was unsuccessful 5 time(s)'), None),
    (ConnectionError('network down'), None)])
def test_autopilot_resolve_failure_only_permanent_is_verdict(error, status):
    """Класс B: транзиентный сбой резолва не превращается в needs_manual («юзернейма нет»); постоянный — да."""
    import part_tg_outreach as outreach
    ctx = context()
    ctx.tg_client.get_entity.side_effect = error
    result = asyncio.run(outreach._prepare(ctx, ctx.db.row, silent=True))
    assert result is None
    assert ctx.db.row['outreach_status'] == status


def test_peerflood_stops_outreach_without_retry():
    """PeerFlood: одна попытка отправки, аутрич выключен durable; повторный запуск не резолвит и не отправляет."""
    ctx = context()
    ctx.tg_client.send_message.side_effect = type('PeerFloodError', (Exception,), {})()
    run(ctx)
    assert ctx.tg_client.send_message.await_count == 1
    assert ctx.db.get_meta('tg_outreach_disabled')
    resolves = ctx.tg_client.get_entity.await_count
    ctx.db.row['outreach_status'] = None
    run(ctx)
    run(ctx)
    assert ctx.tg_client.send_message.await_count == 1
    assert ctx.tg_client.get_entity.await_count == resolves


def test_no_published_or_author_contact_means_no_contact_and_no_resolve():
    ctx = context()
    ctx.db.row.update(recruiter_contact='mail me: hr@example.com', sender_username='<no username>')
    run(ctx)
    ctx.tg_client.get_entity.assert_not_awaited()
    ctx.tg_client.send_message.assert_not_awaited()
    assert ctx.db.row['outreach_status'] == 'no_contact'


# ---- #251 п.1, решение «1в»: автор поста — адресат только в ручном аутриче, с пометкой ----
def test_author_only_routing():
    from part_tg_outreach.routing import author_only
    assert target_username('', '@authorx', allow_author=False) is None
    assert target_username('', '@authorx') == '@authorx'
    assert target_username('@pubuser', '@authorx', allow_author=False) == '@pubuser'
    assert author_only('no contact here', '@authorx')
    assert not author_only('@pubuser', '@authorx') and not author_only('', None)


def test_manual_outreach_takes_post_author_with_note():
    ctx = context()
    ctx.db.row.update(recruiter_contact=None, sender_username='@authorx')
    run(ctx)
    ctx.tg_client.get_entity.assert_awaited_once_with('@authorx')
    header = ctx.notifier.confirm.await_args.kwargs['header']
    assert 'контакт в вакансии не опубликован' in header.lower() and '@authorx' in header


def test_published_contact_has_no_author_note():
    ctx = context()
    run(ctx)
    assert 'не опубликован' not in ctx.notifier.confirm.await_args.kwargs['header']


def test_manual_outreach_passes_card_match():
    ctx = context()
    run(ctx)
    assert ctx.textgen.outreach_draft.call_args.kwargs['match_score'] == 90      # #264: match_score строки вакансии


def test_shadow_draft_passes_match(monkeypatch):
    import part_tg_outreach as outreach

    ctx = context()
    ctx.db.row['recruiter_contact'] = '@recruiter'
    ctx.db.tg_autopilot_shadow_candidates = lambda *args, **kwargs: [ctx.db.row.copy()]
    ctx.db.tg_autopilot_shadow_send_count = lambda *args: 0
    ctx.db.add_tg_autopilot_shadow = Mock()
    monkeypatch.setattr(outreach, 'autopilot_checks', lambda *args, **kwargs: [])
    monkeypatch.setattr(outreach, '_letter_inputs', AsyncMock(return_value=('', [])))
    monkeypatch.setattr(outreach, '_autopilot_draft_block', lambda *args: None)
    asyncio.run(outreach._shadow_tick(ctx))
    assert ctx.textgen.outreach_draft.call_args.kwargs['match_score'] == 90
