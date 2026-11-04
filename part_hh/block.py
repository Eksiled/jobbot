"""Общая долговременная пауза HH после явного блока."""
from core.db import utcnow_iso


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
    await ctx.notifier.send("HH: обнаружена капча/блок. HH-операции на паузе. "
                            "Реши капчу в браузере и включи: /hh_on")


async def report_relogin(ctx):
    """Разлогин сессии HH: та же пауза (meta hh_blocked, снимается /hh_on), но ЯСНОЕ
    сообщение — перелогинься, а не «реши капчу». Дедуп: не спамим каждый тик."""
    if ctx.db.get_meta("hh_blocked"):
        return
    ctx.db.set_meta("hh_blocked", utcnow_iso())
    await ctx.notifier.send(
        "HH: сессия разлогинена — авто-отклик на паузе. Перелогинься: останови бота "
        "(stop_bot.bat), запусти `.\\.venv\\Scripts\\python.exe scripts\\hh_login_wait.py`, "
        "войди в окне, потом подними бота и включи: /hh_on")
