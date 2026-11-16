import asyncio
import json
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock

import pytest

import part_onboard
from core.config import VoiceCfg
from core.text_gen import SampleOk
from core.voice import SampleInput, Tone, check_sample, tone_to_dict
from part_onboard import form_flow, style_flow, style_state


class DB:
    def __init__(self):
        self.data = {}

    def get_meta(self, key):
        return self.data.get(key)

    def set_meta(self, key, value):
        self.data[key] = value

    def delete_meta(self, key):
        self.data.pop(key, None)


def context():
    voice = VoiceCfg(slot_counts={'work_formal': 1}, min_chars=1, min_words=1)
    bindings = [NS(key='a', title='A'), NS(key='b', title='B')]
    profiles = {b.key: NS(languages=[], style={}) for b in bindings}
    return NS(db=DB(), notifier=NS(owner_id=999), textgen=None,
              app=NS(root=Path('nonexistent-style-test-root'), cfg=NS(voice=voice, resumes=bindings),
                     profiles=profiles))


def callback(action):
    return NS(data='ostyle:' + action, answer=AsyncMock(), message=NS(answer=AsyncMock()))


def test_offer_and_menu():
    ctx = context()
    message = NS(answer=AsyncMock())
    asyncio.run(style_flow.offer(ctx, message))
    assert 'Пройти сейчас' in str(message.answer.call_args)
    asyncio.run(style_flow.menu(ctx, message))
    assert 'Пройти шаг' in str(message.answer.call_args)


def test_unavailable_keeps_sample_slot():
    ctx = context()
    draft = style_state.new_draft(ctx.app.cfg.voice.slot_counts, [[]], 'B1')
    style_flow.save_draft(ctx.db, draft)
    message = NS(text='Достаточно слов для примера', forward_origin=None, answer=AsyncMock())
    asyncio.run(style_flow.on_message(ctx, message))
    assert style_flow.load_draft(ctx.db) == draft
    assert 'недоступна' in str(message.answer.call_args)


def test_approval_updates_all_and_deletion_keeps_style(monkeypatch):
    ctx = context()
    tone = Tone('neutral', 'medium', 'none', 'ty', 'neutral', (), (), ())
    monkeypatch.setattr(style_flow, 'parse_tone', lambda *_: tone)
    draft = style_state.new_draft(ctx.app.cfg.voice.slot_counts, [[]], 'B1')
    draft = style_state.accept(draft, 'masked')
    draft.update(step='review', tone=tone_to_dict(tone))
    style_flow.save_draft(ctx.db, draft)
    writes = []
    monkeypatch.setattr(part_onboard, 'update_profile_yaml', lambda c, b, changes: writes.append((b.key, changes)))
    asyncio.run(style_flow.on_callback(ctx, callback(f'approve:{draft["run"]}:{draft["gen"]}')))
    assert [key for key, _ in writes] == ['a', 'b']
    assert all('style' in changes and changes['style'] for _, changes in writes)
    assert json.loads(ctx.db.get_meta(style_flow.SAMPLES_KEY))[0]['text'] == 'masked'
    asyncio.run(style_flow.on_callback(ctx, callback('delete_confirm:none')))
    assert ctx.db.get_meta(style_flow.SAMPLES_KEY) is None
    assert len(writes) == 2


def test_questionnaire_blocks_routing_and_start(monkeypatch):
    ctx = context()
    draft = style_state.new_draft(ctx.app.cfg.voice.slot_counts, [[]], 'B1')
    style_flow.save_draft(ctx.db, draft)
    monkeypatch.setattr(form_flow, 'load_draft', lambda _: ('ok', {'step': 'field'}))
    assert not style_flow._wants_message(ctx)
    cb = callback('start')
    asyncio.run(style_flow.on_callback(ctx, cb))
    assert 'анкету' in str(cb.answer.call_args)
    assert style_flow.load_draft(ctx.db) == draft


def test_rejected_sample_keeps_slot():
    ctx = context()
    draft = style_state.new_draft(ctx.app.cfg.voice.slot_counts, [[]], 'B1')
    style_flow.save_draft(ctx.db, draft)
    message = NS(text=None, forward_origin=None, answer=AsyncMock())
    asyncio.run(style_flow.on_message(ctx, message))
    assert style_flow.load_draft(ctx.db) == draft
    assert 'текстом' in str(message.answer.call_args)


def test_stale_button_and_resume(monkeypatch):
    ctx = context()
    monkeypatch.setattr(form_flow, 'load_draft', lambda _: ('none', None))
    draft = style_state.new_draft(ctx.app.cfg.voice.slot_counts, [[]], 'B1')
    style_flow.save_draft(ctx.db, draft)
    stale = callback('cancel:00000000' if draft['run'] != '00000000' else 'cancel:11111111')
    asyncio.run(style_flow.on_callback(ctx, stale))
    assert 'Кнопка устарела' in str(stale.answer.call_args)
    assert style_flow.load_draft(ctx.db) == draft
    message = NS(answer=AsyncMock())
    asyncio.run(style_flow.menu(ctx, message))
    assert 'Продолжить' in str(message.answer.call_args)
    cb = callback('resume:' + draft['run'])
    asyncio.run(style_flow.on_callback(ctx, cb))
    assert 'Пришли' in str(cb.message.answer.call_args)


def test_all_writes_fail_keeps_draft(monkeypatch):
    ctx = context()
    monkeypatch.setattr(form_flow, 'load_draft', lambda _: ('none', None))
    tone = Tone('neutral', 'medium', 'none', 'ty', 'neutral', (), (), ())
    monkeypatch.setattr(style_flow, 'parse_tone', lambda *_: tone)
    draft = style_state.accept(style_state.new_draft(ctx.app.cfg.voice.slot_counts, [[]], 'B1'), 'sample')
    draft.update(step='review', tone=tone_to_dict(tone))
    style_flow.save_draft(ctx.db, draft)
    def fail(*args):
        raise OSError('failed')
    monkeypatch.setattr(part_onboard, 'update_profile_yaml', fail)
    cb = callback(f'approve:{draft["run"]}:{draft["gen"]}')
    asyncio.run(style_flow.on_callback(ctx, cb))
    assert style_flow.load_draft(ctx.db) == draft
    assert ctx.db.get_meta(style_flow.SAMPLES_KEY) is None
    assert 'Не удалось обновить профили: A, B' in str(cb.message.answer.call_args)
    assert f'approve:{draft["run"]}:{draft["gen"]}' in str(cb.message.answer.call_args)


def test_partial_write_failure_can_retry(monkeypatch):
    ctx = context()
    tone = Tone('neutral', 'medium', 'none', 'ty', 'neutral', (), (), ())
    monkeypatch.setattr(style_flow, 'parse_tone', lambda *_: tone)
    draft = style_state.accept(style_state.new_draft(ctx.app.cfg.voice.slot_counts, [[]], 'B1'), 'sample')
    draft = style_state.review(draft, tone_to_dict(tone))
    style_flow.save_draft(ctx.db, draft)
    writes = []

    def update(ctx, binding, changes):
        writes.append(binding.key)
        if binding.key == 'b' and writes.count('b') == 1:
            raise OSError('failed')

    monkeypatch.setattr(part_onboard, 'update_profile_yaml', update)
    cb = callback(f'approve:{draft["run"]}:{draft["gen"]}')
    asyncio.run(style_flow.on_callback(ctx, cb))
    assert style_flow.load_draft(ctx.db) == draft
    assert ctx.db.get_meta(style_flow.SAMPLES_KEY) is None
    assert 'Не удалось обновить профили: B' in str(cb.message.answer.call_args)
    assert f'approve:{draft["run"]}:{draft["gen"]}' in str(cb.message.answer.call_args)
    asyncio.run(style_flow.on_callback(ctx, cb))
    assert writes == ['a', 'b', 'a', 'b']
    assert style_flow.load_draft(ctx.db) is None
    assert json.loads(ctx.db.get_meta(style_flow.SAMPLES_KEY)) == draft['samples']


def test_old_review_buttons_are_rejected(monkeypatch):
    ctx = context()
    draft = style_state.accept(style_state.new_draft(ctx.app.cfg.voice.slot_counts, [[]], 'B1'), 'sample')
    draft = style_state.review(draft, {})
    old_gen = draft['gen']
    draft = style_state.review(draft, {})
    style_flow.save_draft(ctx.db, draft)
    for action in ('approve', 'remark', 'redo'):
        cb = callback(f'{action}:{draft["run"]}:{old_gen}')
        asyncio.run(style_flow.on_callback(ctx, cb))
        assert 'Кнопка устарела.' in str(cb.answer.call_args)
        assert style_flow.load_draft(ctx.db) == draft


def test_delete_confirmation_is_bound_to_draft():
    ctx = context()
    ctx.db.set_meta(style_flow.SAMPLES_KEY, '[]')
    delete = callback('delete')
    asyncio.run(style_flow.on_callback(ctx, delete))
    assert 'delete_confirm:none' in str(delete.message.answer.call_args)
    draft = style_state.new_draft(ctx.app.cfg.voice.slot_counts, [[]], 'B1')
    style_flow.save_draft(ctx.db, draft)
    for old_run in ('none', '00000000' if draft['run'] != '00000000' else '11111111'):
        cb = callback('delete_confirm:' + old_run)
        asyncio.run(style_flow.on_callback(ctx, cb))
        assert 'Кнопка устарела.' in str(cb.answer.call_args)
        assert style_flow.load_draft(ctx.db) == draft
        assert ctx.db.get_meta(style_flow.SAMPLES_KEY) == '[]'
    delete = callback('delete')
    asyncio.run(style_flow.on_callback(ctx, delete))
    assert 'delete_confirm:' + draft['run'] in str(delete.message.answer.call_args)
    asyncio.run(style_flow.on_callback(ctx, callback('delete_confirm:' + draft['run'])))
    assert style_flow.load_draft(ctx.db) is None
    assert ctx.db.get_meta(style_flow.SAMPLES_KEY) is None


def test_cv_processing_blocks_style_start_and_messages(monkeypatch):
    ctx = context()
    draft = style_state.new_draft(ctx.app.cfg.voice.slot_counts, [[]], 'B1')
    style_flow.save_draft(ctx.db, draft)
    monkeypatch.setattr(form_flow, 'load_draft', lambda _: ('none', None))
    monkeypatch.setitem(form_flow._processing, ctx.notifier.owner_id, 1)
    assert not style_flow._wants_message(ctx)
    cb = callback('start')
    asyncio.run(style_flow.on_callback(ctx, cb))
    assert 'Сначала закончи анкету.' in str(cb.answer.call_args)
    message = NS(text='пример', answer=AsyncMock())
    asyncio.run(style_flow.on_message(ctx, message))
    message.answer.assert_not_awaited()
    assert style_flow.load_draft(ctx.db) == draft


def test_offer_skips_existing_draft_and_approved(monkeypatch):
    ctx = context()
    message = NS(answer=AsyncMock())
    style_flow.save_draft(ctx.db, style_state.new_draft(ctx.app.cfg.voice.slot_counts, [[]], 'B1'))
    asyncio.run(style_flow.offer(ctx, message))
    message.answer.assert_not_awaited()
    ctx.db.delete_meta(style_flow.DRAFT_KEY)
    monkeypatch.setattr(style_flow, '_approved', lambda _: object())
    asyncio.run(style_flow.offer(ctx, message))
    message.answer.assert_not_awaited()


def test_questionnaire_message_not_captured(monkeypatch):
    ctx = context()
    draft = style_state.new_draft(ctx.app.cfg.voice.slot_counts, [[]], 'B1')
    style_flow.save_draft(ctx.db, draft)
    monkeypatch.setattr(form_flow, 'load_draft', lambda _: ('ok', {'step': 'field'}))
    message = NS(text='текст анкеты', answer=AsyncMock())
    asyncio.run(style_flow.on_message(ctx, message))
    message.answer.assert_not_awaited()
    assert style_flow.load_draft(ctx.db) == draft


def test_non_text_rejection_reason():
    result = check_sample(SampleInput(None, 'other', False), [], context().app.cfg.voice.sample_limits())
    assert result.code == 'not_text'


def test_missing_profile_and_missing_role(monkeypatch, caplog):
    ctx = context()
    del ctx.app.profiles['a']
    assert style_flow._profiles(ctx) == [ctx.app.profiles['b']]
    assert 'not loaded' in caplog.text
    draft = style_state.accept(style_state.new_draft(ctx.app.cfg.voice.slot_counts, [[]], 'B1'), 'sample')
    message = NS(answer=AsyncMock())
    asyncio.run(style_flow._generate(ctx, message, draft))
    assert 'нет целевой должности' in str(message.answer.call_args)


def test_profile_menu_contains_and_opens_style():
    ctx = context()
    ctx.app.cfg.resumes = []
    cb = NS(answer=AsyncMock(), message=NS(edit_text=AsyncMock()))
    asyncio.run(part_onboard.profile_menu(ctx, cb, 'prof'))
    assert 'ostyle:menu' in str(cb.message.edit_text.call_args)
    menu_cb = callback('menu')
    asyncio.run(style_flow.on_callback(ctx, menu_cb))
    assert 'сейчас профилей нет' in str(menu_cb.message.answer.call_args)


def test_sample_is_masked_before_approval(monkeypatch):
    ctx = context()
    monkeypatch.setattr(form_flow, 'load_draft', lambda _: ('none', None))
    monkeypatch.setattr(style_flow, '_generate', AsyncMock())
    ctx.textgen = NS(check_style_sample=lambda *args, **kwargs: SampleOk())
    draft = style_state.new_draft(ctx.app.cfg.voice.slot_counts, [[]], 'B1')
    style_flow.save_draft(ctx.db, draft)
    message = NS(text='Пример письма name@example.com 0501234567', forward_origin=None, answer=AsyncMock())
    asyncio.run(style_flow.on_message(ctx, message))
    saved = style_flow.load_draft(ctx.db)
    assert saved['samples'][0]['text'] == 'Пример письма [EMAIL] [PHONE]'


def test_generate_uses_first_profile_with_role():
    ctx = context()
    ctx.app.profiles['b'].headline = 'Analyst'
    tone = Tone('neutral', 'medium', 'none', 'ty', 'neutral', (), (), ())
    seen = []
    def trial(profile, *args, **kwargs):
        seen.append(profile)
        return ['example']
    ctx.textgen = NS(infer_tone=lambda *args, **kwargs: tone, trial_letters=trial)
    draft = style_state.accept(style_state.new_draft(ctx.app.cfg.voice.slot_counts, [[]], 'B1'), 'sample')
    message = NS(answer=AsyncMock())
    asyncio.run(style_flow._generate(ctx, message, draft))
    assert seen == [ctx.app.profiles['b']]
    assert style_flow.load_draft(ctx.db)['step'] == 'review'


@pytest.mark.parametrize('mode', ['empty', 'single'])
def test_unavailable_profiles_block_entry_and_approval(tmp_path, monkeypatch, mode):
    ctx = context()
    ctx.app.root = tmp_path
    if mode == 'empty':
        ctx.app.cfg.resumes = []
    else:
        (tmp_path / 'config').mkdir()
        (tmp_path / 'config' / 'profile.local.yaml').write_text('', encoding='utf-8')
    message = NS(answer=AsyncMock())
    asyncio.run(style_flow.offer(ctx, message))
    assert 'Пройти сейчас' not in str(message.answer.call_args)
    asyncio.run(style_flow.menu(ctx, message))
    assert 'Пройти шаг' not in str(message.answer.call_args)
    start = callback('start')
    asyncio.run(style_flow.on_callback(ctx, start))
    assert style_flow.load_draft(ctx.db) is None
    assert start.answer.call_args.args
    tone = Tone('neutral', 'medium', 'none', 'ty', 'neutral', (), (), ())
    monkeypatch.setattr(style_flow, 'parse_tone', lambda *_: tone)
    draft = style_state.accept(style_state.new_draft(ctx.app.cfg.voice.slot_counts, [[]], 'B1'), 'sample')
    draft = style_state.review(draft, tone_to_dict(tone))
    style_flow.save_draft(ctx.db, draft)
    approve = callback(f'approve:{draft["run"]}:{draft["gen"]}')
    asyncio.run(style_flow.on_callback(ctx, approve))
    assert style_flow.load_draft(ctx.db) == draft
    assert ctx.db.get_meta(style_flow.SAMPLES_KEY) is None
    assert 'Не удалось' in str(approve.message.answer.call_args)


def test_wait_notice_precedes_generation_and_sample_check():
    ctx = context()
    ctx.app.profiles['a'].headline = 'Analyst'
    events = []
    tone = Tone('neutral', 'medium', 'none', 'ty', 'neutral', (), (), ())
    async def answer(text, **kwargs):
        events.append(text)
    def infer(*args, **kwargs):
        events.append('infer')
        return tone
    def check(*args, **kwargs):
        events.append('check')
        return SampleOk()
    ctx.textgen = NS(infer_tone=infer, trial_letters=lambda *a, **kw: ['letter'], check_style_sample=check)
    draft = style_state.new_draft(ctx.app.cfg.voice.slot_counts, [[]], 'B1')
    style_flow.save_draft(ctx.db, draft)
    message = NS(text='Пример письма', forward_origin=None, answer=answer)
    asyncio.run(style_flow.on_message(ctx, message))
    assert events.index(form_flow.TEXT_WAIT) < events.index('check')
    assert events.index(form_flow.TEXT_WAIT, events.index('check') + 1) < events.index('infer')


def test_busy_lock_rejects_callback_and_message():
    async def exercise():
        ctx = context()
        draft = style_state.new_draft(ctx.app.cfg.voice.slot_counts, [[]], 'B1')
        style_flow.save_draft(ctx.db, draft)
        lock = style_flow._locks.setdefault(ctx.notifier.owner_id, asyncio.Lock())
        async with lock:
            cb = callback('cancel:' + draft['run'])
            message = NS(text='пример', answer=AsyncMock())
            await asyncio.wait_for(style_flow.on_callback(ctx, cb), 1)
            await asyncio.wait_for(style_flow.on_message(ctx, message), 1)
            assert 'Подожди' in str(cb.answer.call_args)
            assert 'Подожди' in str(message.answer.call_args)
            assert style_flow.load_draft(ctx.db) == draft
    asyncio.run(exercise())


def test_questionnaire_blocks_buttons_but_allows_cancel(monkeypatch):
    ctx = context()
    draft = style_state.new_draft(ctx.app.cfg.voice.slot_counts, [[]], 'B1')
    style_flow.save_draft(ctx.db, draft)
    monkeypatch.setattr(form_flow, 'is_busy', lambda _: True)
    cb = callback('resume:' + draft['run'])
    asyncio.run(style_flow.on_callback(ctx, cb))
    assert 'Сначала закончи анкету.' in str(cb.answer.call_args)
    cb = callback('cancel:' + draft['run'])
    asyncio.run(style_flow.on_callback(ctx, cb))
    assert style_flow.load_draft(ctx.db) is None


@pytest.mark.parametrize('raw', ['invalid json', '{"version": -1}'])
def test_corrupt_draft_does_not_suppress_offer(raw):
    ctx = context()
    ctx.db.set_meta(style_flow.DRAFT_KEY, raw)
    message = NS(answer=AsyncMock())
    asyncio.run(style_flow.offer(ctx, message))
    assert 'Пройти сейчас' in str(message.answer.call_args)


def test_form_is_busy_read_only(monkeypatch):
    ctx = context()
    monkeypatch.setattr(form_flow, 'load_draft', lambda _: ('none', None))
    assert not form_flow.is_busy(ctx)
    monkeypatch.setitem(form_flow._waiting, ctx.notifier.owner_id, 1)
    assert form_flow.is_busy(ctx)
    monkeypatch.delitem(form_flow._waiting, ctx.notifier.owner_id)
    monkeypatch.setitem(form_flow._processing, ctx.notifier.owner_id, 1)
    assert form_flow.is_busy(ctx)
    monkeypatch.delitem(form_flow._processing, ctx.notifier.owner_id)
    monkeypatch.setattr(form_flow, 'load_draft', lambda _: ('corrupt', None))
    assert form_flow.is_busy(ctx)
    monkeypatch.setattr(form_flow, 'load_draft', lambda _: ('ok', {'applied': 'a'}))
    assert not form_flow.is_busy(ctx)
    monkeypatch.setattr(form_flow, 'load_draft', lambda _: ('ok', {'applied': 'a', 'redo': 'a'}))
    assert form_flow.is_busy(ctx)


def test_message_filter_skips_form_lookup_without_style_draft(monkeypatch):
    ctx = context()
    def unexpected(_):
        raise AssertionError('questionnaire lookup was unnecessary')
    monkeypatch.setattr(form_flow, 'is_busy', unexpected)
    assert not style_flow._wants_message(ctx)


def test_menu_has_manner_button():
    ctx = context()
    message = NS(answer=AsyncMock())
    asyncio.run(style_flow.menu(ctx, message))
    markup = message.answer.call_args.kwargs['reply_markup']
    assert 'omanner:menu' in [b.callback_data for row in markup.inline_keyboard for b in row]
