"""Telegram handlers for HH invitation confirmation."""
from part_hh.invites import (
    LABELS,
    human_outcome,
    invite_card_text,
    invite_keyboard,
    parse_invite_callback,
)


async def handle_invite_callback(ctx, cb):
    parsed = parse_invite_callback(cb.data)
    if not parsed:
        await cb.answer("Некорректная кнопка", show_alert=True)
        return
    vid, outcome = parsed
    status, current = ctx.db.hh_confirm_invite(vid, outcome)
    if status == "missing":
        await cb.answer("Отклик не найден")
    elif status == "locked":
        await cb.answer(f"Исход уже «{human_outcome(current)}» — кнопки его не меняют. Поправить: /responded {vid} interview|reject|…", show_alert=True)
    elif status == "same":
        await cb.answer(f"Уже отмечено: {LABELS[current]}")
    else:
        ctx.db.log("hh", "invite_confirm", target=vid, result=current)
        await cb.answer(f"Отмечено: {LABELS[current]}")
        try:
            row = ctx.db.hh_get(vid)
            if row is None:
                ctx.log.warning("[hh] invite row disappeared before card edit: %s", vid)
                return
            await cb.message.edit_text(invite_card_text(row["title"], row["company"], row["url"], row["outcome"]),
                                       reply_markup=invite_keyboard(vid))
        except Exception:
            ctx.log.warning("[hh] failed to edit invite card", exc_info=True)


async def show_invites(ctx, msg):
    rows = ctx.db.hh_pending_invites(limit=20)
    count = ctx.db.hh_pending_invites_count()
    if not count:
        await msg.answer("Нет приглашений, ждущих подтверждения.")
        return
    header = f"📨 Ждут подтверждения: {count}"
    if count > len(rows):
        header += f"\n…и ещё {count - len(rows)}"
    await msg.answer(header)
    for row in rows:
        await msg.answer(invite_card_text(row["title"], row["company"], row["url"]),
                         reply_markup=invite_keyboard(row["vacancy_id"]))
