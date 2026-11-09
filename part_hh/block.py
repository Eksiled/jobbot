"""Общая долговременная пауза HH после явного блока."""
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

from core.db import utcnow_iso

MARKUP_PAUSE_NOTICE = 'HH поменял разметку — отклики на паузе. Проверь и нажми «Возобновить» или /hh_on.'


def markup_paused(ctx):
    return bool(ctx.db.get_meta('hh_markup_broken'))


def markup_resume_keyboard():
    return InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(
        text='▶️ Возобновить отклики', callback_data='hhmarkup:resume')]])


async def report_markup_broken(ctx, *, text: str, source: str):
    if markup_paused(ctx):
        ctx.log.info('HH markup pause already active')
        return
    ctx.db.set_meta('hh_markup_broken', utcnow_iso())
    ctx.db.set_meta('hh_markup_broken_source', source)
    try:
        await ctx.notifier.send(text, reply_markup=markup_resume_keyboard())
    except Exception:
        ctx.log.warning('HH markup alert delivery failed', exc_info=True)


def clear_markup_pause(ctx):
    ctx.db.set_meta('hh_markup_broken', '')
    ctx.db.set_meta('hh_markup_broken_source', '')


def paused(ctx):
    if ctx.db.get_meta("hh_blocked"):
        ctx.log.info("HH на паузе из-за блока, жду /hh_on")
        return True
    return False


async def report_block(ctx):
    # Между проверкой и записью нет await: задачи одного event loop не прервут их.
    if ctx.db.get_meta("hh_blocked"):
        return
    ctx.db.set_meta("hh_blocked", utcnow_iso())
    try:
        ctx.db.log('hh', 'captcha', result='event')
    except Exception:
        ctx.log.warning('HH captcha event logging failed', exc_info=True)
    await ctx.notifier.send("HH: обнаружена капча/блок. HH-операции на паузе. "
                            "Реши капчу в браузере и включи: /hh_on")


async def report_relogin(ctx):
    """Разлогин сессии HH: та же пауза (meta hh_blocked, снимается /hh_on), но ЯСНОЕ
    сообщение — перелогинься, а не «реши капчу». Дедуп: не спамим каждый тик."""
    if ctx.db.get_meta("hh_blocked"):
        return
    ctx.db.set_meta("hh_blocked", utcnow_iso())
    try:
        ctx.db.log('hh', 'relogin', result='event')
    except Exception:
        ctx.log.warning('HH relogin event logging failed', exc_info=True)
    await ctx.notifier.send(
        "HH: сессия разлогинена — авто-отклик на паузе. Перелогинься: останови бота "
        "(stop_bot.bat), запусти `.\\.venv\\Scripts\\python.exe scripts\\hh_login_wait.py`, "
        "войди в окне, потом подними бота и включи: /hh_on")
