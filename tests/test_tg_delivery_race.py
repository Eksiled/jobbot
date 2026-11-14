import asyncio
import threading
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

import part_tg_monitor as monitor
from core.config import NegationCfg
from core.db import DB


@pytest.mark.parametrize("second_id", [1, 2])
def test_live_and_backfill_do_not_send_same_post_twice(tmp_path, monkeypatch, second_id):
    db = DB(tmp_path / "race.sqlite")
    sent = []

    async def classify(_ctx, _text):
        await asyncio.sleep(0)
        return "relevant", "hr", ""

    async def send(text, **_kwargs):
        await asyncio.sleep(0.01)  # allow the other handler to reach delivery
        sent.append(text)

    monkeypatch.setattr(monitor, "_classify", classify)
    monkeypatch.setattr(monitor, "_delivery_lock", asyncio.Lock())
    monkeypatch.setattr(monitor, "_v1_scoring_sem", asyncio.Semaphore(2))
    both_scoring = threading.Barrier(2)

    def score(*_args):
        if second_id == 2:
            both_scoring.wait(timeout=5)
        return 75, "reason"

    scorer = Mock(side_effect=score)
    ctx = SimpleNamespace(db=db, textgen=SimpleNamespace(match_score=scorer), notifier=SimpleNamespace(send=send),
        app=SimpleNamespace(cfg=SimpleNamespace(general=SimpleNamespace(timezone="UTC"),
            discovery=SimpleNamespace(enabled=False), tg_monitor=SimpleNamespace(min_match_score=0, low_info_cap=30, filter=SimpleNamespace(negation=NegationCfg(), stop_words=[], use_llm=False, llm_on_keyword_match_only=True))),
            profile=SimpleNamespace(filter_keywords=['recruiter'])),
        log=SimpleNamespace(info=lambda *args: None, exception=lambda *args: None))
    chat = SimpleNamespace(username="cyprusithr")
    msg = SimpleNamespace(id=1, message="Recruiter remote @recruiter", entities=[], date=None)
    second = SimpleNamespace(id=second_id, message=msg.message, entities=[], date=None)

    async def run():
        return await asyncio.gather(
            monitor._process_message(ctx, None, None, set(), chat, msg),
            monitor._process_message(ctx, None, None, set(), chat, second, backfill=True))

    try:
        assert sorted(asyncio.run(run())) == [False, True]
        assert len(sent) == 1
        # Same ID stops at tg_seen; distinct rows both score before locked dedup.
        assert scorer.call_count == (1 if second_id == 1 else 2)
        statuses = [row[0] for row in db.conn.execute("SELECT status FROM tg_vacancies ORDER BY id")]
        # Either task can acquire the delivery lock first.
        assert sorted(statuses) == (["digested"] if second_id == 1 else ["digested", "duplicate"])
    finally:
        db.close()
