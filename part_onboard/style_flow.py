"""Telegram I/O for the personal letter-style step."""
from __future__ import annotations

import asyncio
import json
import logging
from datetime import UTC, datetime

from aiogram import F
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

from core import style_gate
from core.text_gen import SampleBad, SampleOk, StyleDataError, StyleUnavailable
from core.voice import (
    Accepted,
    Reject,
    SampleInput,
    Tone,
    approved_tone,
    check_sample,
    describe_tone,
    mask_text,
    parse_tone,
    slot_label,
    style_record,
    tone_to_dict,
)
from part_onboard import form_flow, manner_flow, voice_rules_flow
from part_onboard import style_state as state

_LOG = logging.getLogger(__name__)
_locks = {}
DRAFT_KEY = "style_draft"
SAMPLES_KEY = "voice_samples"
PREFIX = "ostyle:"


def _kb(rows):
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text=label, callback_data=data) for label, data in row] for row in rows])


def _action(action, draft):
    return f'{PREFIX}{action}:{draft["run"]}'


def _cancel(draft):
    return _kb([[('✖ Отменить', _action('cancel', draft))]])


def _review(draft):
    return _kb([
        [('👍 Похоже', f'{_action("approve", draft)}:{draft["gen"]}')],
        [('👎 Не похоже, что не так', f'{_action("remark", draft)}:{draft["gen"]}')],
        [('🔄 Переделать', f'{_action("redo", draft)}:{draft["gen"]}')],
        [('✖ Отменить', _action('cancel', draft))],
    ])


def load_draft(db):
    raw = db.get_meta(DRAFT_KEY)
    if raw is None:
        return None
    try:
        draft = state.check_draft(json.loads(raw))
    except (TypeError, ValueError) as exc:
        _LOG.warning('Could not decode style draft: %s', type(exc).__name__)
        draft = None
    if draft is None:
        _LOG.warning("Style draft is corrupt or has an unknown version")
    return draft


def save_draft(db, draft):
    db.set_meta(DRAFT_KEY, json.dumps(draft, ensure_ascii=False))


def _profiles(ctx):
    profiles = []
    for binding in ctx.app.cfg.resumes:
        profile = ctx.app.profiles.get(binding.key)
        if profile is None:
            _LOG.warning('Profile %s is not loaded', binding.key)
            continue
        profiles.append(profile)
    return profiles


def _approved(ctx):
    limits = ctx.app.cfg.voice.tone_limits()
    return next((tone for p in _profiles(ctx) if (tone := approved_tone(p.style, limits))), None)


def _wants_message(ctx):
    try:
        draft = load_draft(ctx.db)
        if not draft or draft['step'] not in ('sample', 'remark'):
            return False
        return not form_flow.is_busy(ctx)
    except Exception as exc:
        _LOG.warning("Could not read style state: %s", type(exc).__name__)
        return False


async def offer(ctx, message):
    import part_onboard
    if not part_onboard.profile_allowed(ctx.app.root, ctx.app.cfg.resumes):
        await message.answer('Стиль писем настраивается для профилей из меню; сейчас профилей нет.'
                             if not ctx.app.cfg.resumes else form_flow.TEXT_SINGLE_MODE)
        return
    if load_draft(ctx.db) is None and not _approved(ctx):
        await message.answer('Хочешь настроить стиль писем под свою манеру общения?', reply_markup=_kb([
            [('Пройти сейчас', PREFIX + 'start'), ('Позже', PREFIX + 'later')]]))


async def menu(ctx, message):
    import part_onboard
    if not part_onboard.profile_allowed(ctx.app.root, ctx.app.cfg.resumes):
        await message.answer('Стиль писем настраивается для профилей из меню; сейчас профилей нет.'
                             if not ctx.app.cfg.resumes else form_flow.TEXT_SINGLE_MODE)
        return
    tone = _approved(ctx)
    text = ('Твой стиль писем:\n' + '\n'.join(describe_tone(tone))) if tone else (
        'Стиль не настроен — письма в нейтральном тоне.')
    draft = load_draft(ctx.db)
    rows = ([[('▶️ Продолжить', _action('resume', draft))], [('Начать заново', _action('restart', draft))]]
            if draft else [[('Переделать стиль' if tone else 'Пройти шаг', PREFIX + 'start')]])
    if ctx.db.get_meta(SAMPLES_KEY) is not None or ctx.db.get_meta(DRAFT_KEY) is not None:
        rows.append([('🗑 Удалить мои примеры', PREFIX + 'delete')])
    rows.append([manner_flow.menu_button()])
    rows.append([voice_rules_flow.menu_button()])
    rows.append([('⬅ Назад', 'set:prof')])
    await message.answer(text, reply_markup=_kb(rows))


async def _prompt(message, draft):
    await message.answer('Пришли ' + slot_label(draft['plan'], len(draft['samples'])) + '.',
                         reply_markup=_cancel(draft))


async def _wait_notice(message):
    try:
        await message.answer(form_flow.TEXT_WAIT)
    except Exception as exc:
        _LOG.warning('Could not send style wait notice: %s', type(exc).__name__)


async def _generate(ctx, message, draft, feedback=''):
    cfg = ctx.app.cfg
    samples = [(item['slot'], Accepted(item['text'], False, 0)) for item in draft['samples']]
    profile = next((p for p in _profiles(ctx)
                    if any(isinstance(r, str) and r.strip() for r in (getattr(p, 'target_roles', None) or []))
                    or (getattr(p, 'headline', '') or '').strip()), None)
    if profile is None:
        await message.answer('В профиле нет целевой должности — заполни её в профиле', reply_markup=_kb([
            [('Повторить', _action('retry', draft))], [('✖ Отменить', _action('cancel', draft))]]))
        return
    await _wait_notice(message)
    try:
        if ctx.textgen is None:
            raise RuntimeError('text generator unavailable')
        tone = await asyncio.to_thread(ctx.textgen.infer_tone, samples, cfg=cfg, feedback=feedback)
        if isinstance(tone, Tone):
            letters = await asyncio.to_thread(ctx.textgen.trial_letters, profile, tone, cfg=cfg,
                                              languages=state.trial_languages(draft, cfg.voice.trial_letter_count))
        else:
            letters = tone
    except Exception as exc:
        _LOG.warning('Style generation failed: %s', type(exc).__name__)
        letters = StyleUnavailable('error')
    if isinstance(letters, (StyleUnavailable, StyleDataError)) or not isinstance(letters, list):
        await message.answer('Нейросеть сейчас недоступна, попробуй позже.', reply_markup=_kb([
            [('Повторить', _action('retry', draft))], [('✖ Отменить', _action('cancel', draft))]]))
        return
    draft = state.review(draft, tone_to_dict(tone))
    draft.pop('feedback', None)
    save_draft(ctx.db, draft)
    await message.answer('Вот как я понял твой стиль:\n' + '\n'.join(describe_tone(tone)))
    for index, letter in enumerate(letters, 1):
        await message.answer(f'Письмо {index}:\n{letter}')
    await message.answer('Похоже на тебя?', reply_markup=_review(draft))


async def on_message(ctx, message):
    lock = _locks.setdefault(ctx.notifier.owner_id, asyncio.Lock())
    if lock.locked():
        await message.answer('Подожди, я ещё думаю над прошлым шагом.')
        return
    async with lock:
        if form_flow.is_busy(ctx):
            return
        draft = load_draft(ctx.db)
        if not draft or draft['step'] not in ('sample', 'remark'):
            return
        if draft['step'] == 'remark':
            if not message.text:
                await message.answer('Напиши замечание текстом.', reply_markup=_cancel(draft))
                return
            feedback = mask_text(message.text)[:ctx.app.cfg.voice.max_chars]
            draft = {**draft, 'step': 'generate', 'feedback': feedback}
            save_draft(ctx.db, draft)
            await _generate(ctx, message, draft, feedback)
            return
        incoming = SampleInput(message.text, 'text' if message.text is not None else 'other',
                               bool(getattr(message, 'forward_origin', None)))
        accepted = check_sample(incoming, [x['text'] for x in draft['samples']],
                                ctx.app.cfg.voice.sample_limits())
        if isinstance(accepted, Reject):
            await message.answer(accepted.reason, reply_markup=_cancel(draft))
            return
        await _wait_notice(message)
        try:
            if ctx.textgen is None:
                raise RuntimeError('text generator unavailable')
            verdict = await asyncio.to_thread(ctx.textgen.check_style_sample, accepted,
                                              draft['plan'][len(draft['samples'])], cfg=ctx.app.cfg)
        except Exception as exc:
            _LOG.warning('Style sample check failed: %s', type(exc).__name__)
            verdict = StyleUnavailable('error')
        if isinstance(verdict, SampleBad):
            await message.answer(verdict.reason, reply_markup=_cancel(draft))
        elif not isinstance(verdict, SampleOk):
            await message.answer('Нейросеть сейчас недоступна, пришли этот пример позже.', reply_markup=_cancel(draft))
        else:
            draft = state.accept(draft, accepted.text)
            save_draft(ctx.db, draft)
            if draft['step'] == 'sample':
                await _prompt(message, draft)
            else:
                await _generate(ctx, message, draft)


async def on_callback(ctx, cb):
    lock = _locks.setdefault(ctx.notifier.owner_id, asyncio.Lock())
    if lock.locked():
        await cb.answer('Подожди, я ещё думаю над прошлым шагом.')
        return
    async with lock:
        action, _, payload = cb.data[len(PREFIX):].partition(':')
        run, _, gen = payload.partition(':')
        draft = load_draft(ctx.db)
        if action == 'later':
            await cb.answer()
            await cb.message.answer('Пока письма будут в нейтральном тоне. Настроить стиль можно в меню профилей.')
            return
        if action in ('start', 'restart'):
            import part_onboard
            if form_flow.is_busy(ctx):
                await cb.answer('Сначала закончи анкету.', show_alert=True)
                return
            if not part_onboard.profile_allowed(ctx.app.root, ctx.app.cfg.resumes):
                await cb.answer('Стиль писем настраивается для профилей из меню; сейчас профилей нет.'
                                if not ctx.app.cfg.resumes else form_flow.TEXT_SINGLE_MODE, show_alert=True)
                return
            if action == 'start' and draft:
                await cb.answer()
                await menu(ctx, cb.message)
                return
            if action == 'restart' and (not draft or run != draft['run']):
                await cb.answer('Кнопка устарела.', show_alert=True)
                return
            profiles = _profiles(ctx)
            if not profiles:
                await cb.answer('Сначала создай профиль.', show_alert=True)
                return
            voice = ctx.app.cfg.voice
            draft = state.new_draft(voice.slot_counts, [p.languages for p in profiles], voice.english_min_level)
            if not draft['plan']:
                await cb.answer('В настройках нет примеров для сбора.', show_alert=True)
                return
            save_draft(ctx.db, draft)
            await cb.answer()
            await cb.message.answer(f'Настроим стиль писем по твоим примерам. Нужно примеров: {len(draft["plan"])}. '
                                    'Не присылай пароли, номера карт и чужие секреты. Примеры хранятся локально, '
                                    'контакты будут замаскированы.')
            await _prompt(cb.message, draft)
            return
        if action == 'delete':
            await cb.answer()
            await cb.message.answer('Удалить сохранённые примеры и черновик? Одобренный стиль останется.',
                                    reply_markup=_kb([[('Удалить', PREFIX + 'delete_confirm:' +
                                                        (draft['run'] if draft else 'none'))],
                                                      [('⬅ Назад', PREFIX + 'menu')]]))
            return
        if action == 'menu':
            await cb.answer()
            await menu(ctx, cb.message)
            return
        if action == 'delete_confirm':
            if (payload != (draft['run'] if draft else 'none')
                    or (ctx.db.get_meta(SAMPLES_KEY) is None and ctx.db.get_meta(DRAFT_KEY) is None)):
                await cb.answer('Кнопка устарела.', show_alert=True)
                return
            ctx.db.delete_meta(SAMPLES_KEY)
            ctx.db.delete_meta(DRAFT_KEY)
            await cb.answer()
            await cb.message.answer('Примеры и черновик удалены. Стиль сохранён.')
            return
        if (not draft or run != draft['run']
                or (action in ('approve', 'remark', 'redo') and gen != str(draft['gen']))
                or (action not in ('approve', 'remark', 'redo') and payload != run)):
            await cb.answer('Кнопка устарела.', show_alert=True)
            return
        if action != 'cancel' and form_flow.is_busy(ctx):
            await cb.answer('Сначала закончи анкету.', show_alert=True)
            return
        if action == 'resume':
            await cb.answer()
            if draft['step'] == 'sample':
                await _prompt(cb.message, draft)
            elif draft['step'] == 'review':
                await cb.message.answer('Похоже на тебя?', reply_markup=_review(draft))
            elif draft['step'] == 'remark':
                await cb.message.answer('Что не похоже? Напиши замечание.', reply_markup=_cancel(draft))
            else:
                await cb.message.answer('Продолжим?', reply_markup=_kb([
                    [('Повторить', _action('retry', draft))], [('✖ Отменить', _action('cancel', draft))]]))
            return
        if action == 'cancel':
            ctx.db.delete_meta(DRAFT_KEY)
            await cb.answer()
            await cb.message.answer('Шаг отменён. Настроить стиль можно в меню профилей.')
            return
        if action == 'retry' and draft['step'] == 'generate':
            await cb.answer()
            await _generate(ctx, cb.message, draft, draft.get('feedback', ''))
            return
        if action in ('redo', 'remark') and draft['step'] == 'review':
            draft = state.retry(draft, ctx.app.cfg.voice.max_attempts)
            draft.pop('feedback', None)
            if draft['step'] != 'sample' and action == 'remark':
                draft['step'] = 'remark'
            save_draft(ctx.db, draft)
            await cb.answer()
            if draft['step'] == 'sample':
                await cb.message.answer('Пришли примеры заново.')
                await _prompt(cb.message, draft)
            elif draft['step'] == 'remark':
                await cb.message.answer('Что не похоже? Напиши замечание.', reply_markup=_cancel(draft))
            else:
                await _generate(ctx, cb.message, draft)
            return
        if action == 'approve' and draft['step'] == 'review':
            tone = parse_tone(draft['tone'], ctx.app.cfg.voice.tone_limits())
            if not isinstance(tone, Tone):
                await cb.answer('Кнопка устарела.', show_alert=True)
                return
            import part_onboard
            if not part_onboard.profile_allowed(ctx.app.root, ctx.app.cfg.resumes):
                await cb.answer()
                await cb.message.answer('Не удалось обновить профили. Попробуй ещё раз.', reply_markup=_review(draft))
                return
            failures = []
            record = style_record(tone, datetime.now(UTC).isoformat())
            for binding in list(ctx.app.cfg.resumes):
                try:
                    profile = ctx.app.profiles.get(binding.key)
                    if profile is None:
                        _LOG.warning('Profile %s is not loaded', binding.key)
                        failures.append(binding.title or binding.key)
                        continue
                    current = profile.style
                    part_onboard.update_profile_yaml(ctx, binding, {'style': {**current, **record}})
                except Exception as exc:
                    _LOG.warning('Could not update style for profile %s: %s', binding.key, type(exc).__name__)
                    failures.append(binding.title or binding.key)
            if failures:
                await cb.answer()
                await cb.message.answer('Не удалось обновить профили: ' + ', '.join(failures) +
                                        '. Попробуй ещё раз.', reply_markup=_review(draft))
                return
            ctx.db.set_meta(SAMPLES_KEY, json.dumps(draft['samples'], ensure_ascii=False))
            ctx.db.delete_meta(DRAFT_KEY)
            await cb.answer()
            await cb.message.answer('Стиль сохранён.')
            return
        await cb.answer('Кнопка устарела.', show_alert=True)


def register(ctx):
    owner = ctx.notifier.owner_id
    style_gate.set_menu_opener(menu)

    async def message_handler(message):
        await on_message(ctx, message)

    async def callback_handler(cb):
        await on_callback(ctx, cb)

    ctx.notifier.dp.message.register(message_handler, F.from_user.id == owner,
                                     lambda message: not (message.text or '').startswith('/') and _wants_message(ctx))
    ctx.notifier.dp.callback_query.register(callback_handler, F.data.startswith(PREFIX), F.from_user.id == owner)
