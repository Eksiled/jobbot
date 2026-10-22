"""ЧАСТЬ 4 — LinkedIn (самая агрессивная по банам, минимальные объёмы).

Статус: заглушка каркаса. Реализуется последней.
План: Playwright + персистентная сессия + резидентный прокси твоего гео.
Коннекты/сообщения/Easy Apply с очень консервативными лимитами и
подтверждением владельца. Автокомментарии — под вопросом (риск для бренда).
Селекторы — в part_linkedin/selectors.yaml.
"""
from __future__ import annotations

from core.context import AppContext


async def setup(ctx: AppContext) -> None:
    ctx.log.info("[part_linkedin] заглушка — ещё не реализовано")
