import asyncio
import logging
import sqlite3
from types import SimpleNamespace as NS
from unittest.mock import Mock

import pytest

import part_tg_monitor as monitor
from core.config import TgMonitorCfg
from core.db import DB, SCHEMA


@pytest.mark.parametrize("score,threshold,delivered", [(85, 0, True), (50, 0, True),
                                                     (50, 70, False), (0, 0, True)])
def test_match_card_persistence_and_threshold(tmp_path, monkeypatch, score, threshold, delivered):
    db = DB(tmp_path / "match.sqlite")
    sent = []
    profile = NS(filter_keywords=['recruiter'])
    scorer = Mock(return_value=(score, "reason <fit> & more"))

    async def classify(*args):
        return "relevant", "hr", ""

    async def send(text, **kwargs):
        sent.append((text, kwargs))

    monkeypatch.setattr(monitor, "_classify", classify)
    monkeypatch.setattr(monitor, "_delivery_lock", asyncio.Lock())
    cfg = NS(general=NS(timezone="UTC"), discovery=NS(enabled=False),
             tg_monitor=TgMonitorCfg(min_match_score=threshold))
    ctx = NS(db=db, textgen=NS(match_score=scorer), notifier=NS(send=send),
             log=logging.getLogger(__name__), app=NS(cfg=cfg, profile=profile))
    msg = NS(id=1, message="Recruiter remote\nОбязанности: подбор", entities=[], date=None)
    try:
        assert asyncio.run(monitor._process_message(ctx, None, None, set(),
                                                   NS(username="channel"), msg)) is delivered
        row = db.conn.execute("SELECT match_score, match_reason, status FROM tg_vacancies").fetchone()
        assert tuple(row) == (score, "reason <fit> & more", "digested" if delivered else "low_match")
        assert bool(sent) is delivered
        if delivered:
            assert f"🎯 Мэтч: {score}% · default" in sent[0][0]
            assert "💬 reason &lt;fit&gt; &amp; more" in sent[0][0]
            rows = sent[0][1]["reply_markup"].inline_keyboard
            assert len(rows) == 1
            assert [button.callback_data for button in rows[0]] == ["tgdefer:1", "tgskip:1"]
        scorer.assert_called_once_with(msg.message, profile)
    finally:
        db.close()


@pytest.mark.parametrize("failure", [False, True])
def test_missing_or_failing_scorer_still_delivers(tmp_path, monkeypatch, caplog, failure):
    db = DB(tmp_path / "failure.sqlite")
    sent = []

    async def classify(*args):
        return "maybe", "hr", ""

    async def send(text, **kwargs):
        sent.append(text)

    monkeypatch.setattr(monitor, "_classify", classify)
    monkeypatch.setattr(monitor, "_delivery_lock", asyncio.Lock())
    cfg = NS(general=NS(timezone="UTC"), discovery=NS(enabled=False),
             tg_monitor=TgMonitorCfg(min_match_score=70))
    textgen = NS(match_score=Mock(side_effect=RuntimeError("unavailable"))) if failure else None
    ctx = NS(db=db, textgen=textgen, notifier=NS(send=send),
             log=logging.getLogger(__name__), app=NS(cfg=cfg, profile=NS(filter_keywords=['recruiter'])))
    msg = NS(id=1, message="Recruiter remote", entities=[], date=None)
    try:
        with caplog.at_level(logging.WARNING):
            assert asyncio.run(monitor._process_message(ctx, None, None, set(),
                                                       NS(username="channel"), msg))
        assert "Мэтч с CV" not in sent[0]
        assert tuple(db.conn.execute("SELECT match_score, match_reason, status FROM tg_vacancies").fetchone()) == (None, None, "digested")
        assert ("не удалось оценить мэтч" in caplog.text) is failure
    finally:
        db.close()


def test_existing_database_gets_match_columns(tmp_path):
    path = tmp_path / "legacy.sqlite"
    conn = sqlite3.connect(path)
    conn.execute(SCHEMA[0])
    conn.execute("INSERT INTO tg_vacancies (source_channel, message_id, created_at) VALUES ('@old', 1, 'old')")
    conn.commit()
    conn.close()
    db = DB(path)
    try:
        # DB(path) уже выполнил init()->_migrate в __init__ — миграция доустановила все новые колонки.
        assert tuple(db.conn.execute("SELECT match_score, match_reason FROM tg_vacancies").fetchone()) == (None, None)
        assert tuple(db.conn.execute("SELECT user_feedback, feedback_at FROM tg_vacancies").fetchone()) == (None, None)
    finally:
        db.close()
