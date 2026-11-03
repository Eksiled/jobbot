import asyncio
import logging
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, Mock

from core.db import DB
from part_tg_outreach import setup


def test_skip_callback_is_idempotent_and_reports_write_failure(tmp_path):
    db = DB(tmp_path / "feedback.sqlite")
    vid = db.add_tg_vacancy("@c", 1, "job")
    callbacks = Mock()
    ctx = NS(db=db, log=logging.getLogger(__name__), scheduler=Mock(),
             app=NS(cfg=NS(tg_outreach=NS(autopilot_interval_min=10))),
             notifier=NS(owner_id=42, dp=NS(callback_query=callbacks, message=Mock())))
    asyncio.run(setup(ctx))
    skip = callbacks.register.call_args_list[0].args[0]
    cb = NS(data=f"tgskip:{vid}", answer=AsyncMock(),
            message=NS(edit_reply_markup=AsyncMock()))
    try:
        asyncio.run(skip(cb))
        first = db.get_tg_vacancy(vid)
        assert first["user_feedback"] == "disliked"
        assert first["feedback_at"]
        asyncio.run(skip(cb))
        assert db.get_tg_vacancy(vid)["feedback_at"] == first["feedback_at"]
        cb.answer.assert_awaited_with("Уже отмечено", show_alert=False)
        assert db.conn.execute("SELECT count(*) FROM action_log WHERE action='declined'").fetchone()[0] == 1

        other = db.add_tg_vacancy("@c", 2, "job")
        cb.data = f"tgskip:{other}"
        db.update_tg_vacancy = Mock(side_effect=RuntimeError("write failed"))
        asyncio.run(skip(cb))
        assert db.get_tg_vacancy(other)["user_feedback"] is None
        cb.answer.assert_awaited_with("Не удалось сохранить отметку, попробуйте ещё раз")
    finally:
        db.close()
