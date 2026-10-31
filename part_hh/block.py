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
