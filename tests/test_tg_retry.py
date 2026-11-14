import asyncio
import json
import logging
import sqlite3
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace as NS

import pytest
from aiogram.exceptions import TelegramBadRequest
from aiogram.methods import SendMessage

import part_tg_monitor as monitor
from core.config import NegationCfg
from core.db import DB, SCHEMA
from part_tg_monitor.retry import retry_decision

NOW = datetime(2026, 11, 8, tzinfo=UTC)


def test_retry_decision_boundaries():
    created = NOW - timedelta(hours=1)
    def decide(last, count, now=NOW):
        return retry_decision(
            created, last, count, now, interval_min=20, max_age_h=48, max_attempts=5)
    assert decide(NOW - timedelta(minutes=19), 0) == "wait"
    assert decide(NOW - timedelta(minutes=20), 1) == "due"
    assert decide(NOW - timedelta(minutes=39), 2) == "wait"
    assert decide(NOW - timedelta(minutes=40), 2) == "due"
    assert decide(None, 5) == "cap"
    assert retry_decision(NOW - timedelta(hours=48), None, 0, NOW,
                          interval_min=20, max_age_h=48, max_attempts=5) == "expire"
    assert retry_decision(NOW - timedelta(hours=48), None, 5, NOW,
                          interval_min=20, max_age_h=48, max_attempts=5) == "cap"


@pytest.fixture
def env(tmp_path, monkeypatch):
    db = DB(tmp_path / "retry.db")
    sent = []
    async def send(text, **kwargs):
        sent.append(text)
    cfg = NS(min_match_score=0, low_info_cap=30, retry_interval_minutes=20, retry_max_attempts=2,
             retry_max_age_hours=48, filter=NS(negation=NegationCfg(), stop_words=[], use_llm=False, llm_on_keyword_match_only=True))
    ctx = NS(db=db, textgen=None, notifier=NS(send=send), log=logging.getLogger("test"),
             app=NS(profile=NS(filter_keywords=['recruiter']), cfg=NS(tg_monitor=cfg, discovery=NS(enabled=False),
                           general=NS(timezone="UTC"))))
    monkeypatch.setattr(monitor, "_delivery_lock", asyncio.Lock())
    monkeypatch.setattr(monitor, "_sent_ids", set())
    monkeypatch.setattr(monitor, "_inflight_ids", set())
    yield ctx, sent
    db.close()


def insert(ctx, relevance="error", mid=1, created=NOW - timedelta(hours=1)):
    vac_id = ctx.db.add_tg_vacancy("@jobs", mid, "Recruiter remote", relevance=relevance,
                                    apply_method="none", origin_kind="channel", origin_label="jobs")
    ctx.db.conn.execute("UPDATE tg_vacancies SET created_at=? WHERE id=?", (created.isoformat(), vac_id))
    ctx.db.conn.commit()
    return vac_id


@pytest.mark.parametrize("change_status", [False, True])
def test_failed_delivery_records_retry_only_for_unchanged_row(env, monkeypatch, change_status):
    ctx, _ = env
    vac_id = insert(ctx, "relevant")
    calls = []

    async def deliver(_ctx, row_id, **_kwargs):
        assert not monitor._delivery_lock.locked()
        calls.append(row_id)
        if change_status:
            ctx.db.update_tg_vacancy(row_id, status="digested")
        return "failed"

    monkeypatch.setattr(monitor, "_deliver_row", deliver)
    asyncio.run(monitor._retry_pending(ctx, NOW))
    row = ctx.db.get_tg_vacancy(vac_id)
    assert calls == [vac_id]
    assert row["retry_count"] == (0 if change_status else 1)
    assert row["retry_last_at"] == (None if change_status else NOW.isoformat())
    assert row["status"] == ("digested" if change_status else "new")


def test_retry_success_and_idempotence(env, monkeypatch):
    ctx, sent = env
    vac_id = insert(ctx)
    ctx.db.update_tg_vacancy(vac_id, published_at=(NOW - timedelta(hours=2)).isoformat())
    async def classify(*args):
        return "relevant", "hr", ""
    monkeypatch.setattr(monitor, "_classify", classify)
    async def run():
        await monitor._retry_pending(ctx, NOW)
        await monitor._retry_pending(ctx, NOW + timedelta(hours=1))
    asyncio.run(run())
    assert ctx.db.get_tg_vacancy(vac_id)["status"] == "digested"
    assert len(sent) == 1 and "🔁 Доставлено повторно" in sent[0]
    assert "Опубликовано" in sent[0]


def test_cap_aggregates_and_excludes_rejected(env, monkeypatch):
    ctx, sent = env
    ids = [insert(ctx, mid=i) for i in (1, 2)]
    rejected = insert(ctx, "rejected", 3)
    expired = insert(ctx, mid=4, created=NOW - timedelta(hours=49))
    async def classify(*args):
        return "error", "", ""
    monkeypatch.setattr(monitor, "_classify", classify)
    async def run():
        await monitor._retry_pending(ctx, NOW)
        await monitor._retry_pending(ctx, NOW + timedelta(minutes=20))
        await monitor._retry_pending(ctx, NOW + timedelta(hours=2))
    asyncio.run(run())
    assert all(ctx.db.get_tg_vacancy(i)["status"] == "failed" for i in ids)
    assert ctx.db.get_tg_vacancy(expired)["status"] == "failed"
    assert ctx.db.get_tg_vacancy(rejected)["status"] == "new"
    assert len(sent) == 2
    assert "1 — устарели" in sent[0] and "2 — исчерпаны попытки" in sent[1]


def test_expired_alert_and_status(env, caplog):
    ctx, sent = env
    vac_id = insert(ctx, created=NOW - timedelta(hours=49))
    with caplog.at_level(logging.WARNING):
        asyncio.run(monitor._retry_pending(ctx, NOW))
    assert ctx.db.get_tg_vacancy(vac_id)["status"] == "failed"
    assert len(sent) == 1 and "1 — устарели (старше 48 ч" in sent[0]
    assert "https://t.me/jobs/1" in sent[0]
    assert "[tg_retry] expired 1 vacancies" in caplog.text


def test_mixed_cap_and_expire_alert(env):
    ctx, sent = env
    capped = insert(ctx, mid=1)
    expired = insert(ctx, mid=2, created=NOW - timedelta(hours=49))
    ctx.db.update_tg_vacancy(capped, retry_count=2)
    asyncio.run(monitor._retry_pending(ctx, NOW))
    assert ctx.db.get_tg_vacancy(expired)["status"] == "failed"
    assert len(sent) == 1 and "2 вакансий" in sent[0]
    assert "1 — исчерпаны попытки" in sent[0] and "1 — устарели" in sent[0]
    assert "https://t.me/jobs/1" in sent[0] and "https://t.me/jobs/2" in sent[0]


def test_legacy_pending_alert_counts_as_cap(env):
    ctx, sent = env
    ctx.db.set_meta(monitor._RETRY_ALERT_KEY, json.dumps([
        {"id": 999, "source": "@jobs", "mid": 1, "total": 52, "last_id": 998},
    ]))
    insert(ctx, mid=2, created=NOW - timedelta(hours=49))
    asyncio.run(monitor._retry_pending(ctx, NOW))
    assert len(sent) == 1 and "53 вакансий" in sent[0]
    assert "52 — исчерпаны попытки" in sent[0] and "1 — устарели" in sent[0]


def test_expired_alert_send_failure_resends(env):
    ctx, sent = env
    vac_id = insert(ctx, created=NOW - timedelta(hours=49))
    async def offline(*args, **kwargs):
        raise OSError("offline")
    original_send = ctx.notifier.send
    ctx.notifier.send = offline
    asyncio.run(monitor._retry_pending(ctx, NOW))
    pending = json.loads(ctx.db.get_meta(monitor._RETRY_ALERT_KEY))
    assert ctx.db.get_tg_vacancy(vac_id)["status"] == "failed"
    assert pending[0]["reason"] == "expire" and pending[0]["expired_total"] == 1
    ctx.notifier.send = original_send
    asyncio.run(monitor._retry_pending(ctx, NOW))
    assert len(sent) == 1 and "1 — устарели" in sent[0]
    assert ctx.db.get_meta(monitor._RETRY_ALERT_KEY) == "[]"


def test_live_error_and_failed_delivery_retry(env, monkeypatch):
    ctx, sent = env
    chat = NS(username="jobs")
    msg = NS(id=1, message="Recruiter remote", entities=[], date=None)
    async def classify(*args):
        return "error", "", ""
    monkeypatch.setattr(monitor, "_classify", classify)
    asyncio.run(monitor._process_message(ctx, None, None, set(), chat, msg))
    row = ctx.db.tg_retry_candidates()[0]
    assert row["relevance"] == "error" and row["retry_last_at"] and not sent

    async def relevant(*args):
        return "relevant", "hr", ""
    async def broken(*args, **kwargs):
        raise OSError("offline")
    monkeypatch.setattr(monitor, "_classify", relevant)
    ctx.notifier.send = broken
    msg.id = 2
    asyncio.run(monitor._process_message(ctx, None, None, set(), chat, msg))
    row = ctx.db.conn.execute("SELECT * FROM tg_vacancies WHERE message_id=2").fetchone()
    assert row["status"] == "new" and row["retry_last_at"]
    async def send(text, **kwargs):
        sent.append(text)
    ctx.notifier.send = send
    asyncio.run(monitor._retry_pending(ctx, datetime.now(UTC) + timedelta(minutes=21)))
    assert ctx.db.get_tg_vacancy(row["id"])["status"] in ("digested", "duplicate")
    assert len(sent) == 1


def test_migrate_old_tg_table(tmp_path):
    path = tmp_path / "old.db"
    conn = sqlite3.connect(path)
    conn.execute(SCHEMA[0])
    conn.execute("INSERT INTO tg_vacancies (source_channel,message_id,relevance,created_at) "
                 "VALUES ('@old',1,'error',?)", (NOW.isoformat(),))
    conn.commit()
    conn.close()
    db = DB(path)
    try:
        row = db.tg_retry_candidates()[0]
        assert row["retry_count"] == 0 and row["retry_last_at"] is None and row["published_at"] is None
    finally:
        db.close()


def test_live_and_retry_content_dedup_under_lock(env, monkeypatch):
    ctx, sent = env
    old = insert(ctx, "relevant")
    async def classify(*args):
        await asyncio.sleep(0)
        return "relevant", "hr", ""
    async def send(text, **kwargs):
        await asyncio.sleep(0)
        sent.append(text)
    monkeypatch.setattr(monitor, "_classify", classify)
    ctx.notifier.send = send
    msg = NS(id=2, message="Recruiter remote", entities=[], date=None)
    async def run():
        await asyncio.gather(monitor._retry_pending(ctx, NOW),
                             monitor._process_message(ctx, None, None, set(),
                                                      NS(username="other"), msg))
    asyncio.run(run())
    assert len(sent) == 1
    statuses = {r["status"] for r in ctx.db.conn.execute("SELECT status FROM tg_vacancies")}
    assert statuses == {"digested", "duplicate"}
    assert ctx.db.get_tg_vacancy(old)["status"] in statuses


def test_bad_request_falls_back_without_markup(env):
    ctx, _ = env
    vac_id = insert(ctx, "relevant")
    calls = []
    async def send(text, **kwargs):
        calls.append(kwargs)
        if len(calls) == 1:
            raise TelegramBadRequest(method=SendMessage(chat_id=1, text="x"), message="bad markup")
    ctx.notifier.send = send
    asyncio.run(monitor._retry_pending(ctx, NOW))
    assert len(calls) == 2 and "reply_markup" in calls[0] and "reply_markup" not in calls[1]
    assert ctx.db.get_tg_vacancy(vac_id)["status"] == "digested"


def test_network_error_does_not_fallback(env, monkeypatch):
    ctx, _ = env
    calls = []
    async def send(text, **kwargs):
        calls.append(kwargs)
        raise OSError("offline")
    ctx.notifier.send = send
    msg = NS(id=1, message="Recruiter remote", entities=[], date=None)
    async def classify(*args):
        return "relevant", "hr", ""
    monkeypatch.setattr(monitor, "_classify", classify)
    assert not asyncio.run(monitor._process_message(ctx, None, None, set(), NS(username="jobs"), msg))
    row = ctx.db.tg_retry_candidates()[0]
    assert len(calls) == 1 and row["status"] == "new" and row["retry_last_at"]


def test_sent_bookkeeping_failure_does_not_resend(env, monkeypatch):
    ctx, sent = env
    vac_id = insert(ctx, "relevant")
    original = ctx.db.update_tg_vacancy
    def update(vac_id, **fields):
        if fields.get("status") == "digested" and not getattr(update, "failed", False):
            update.failed = True
            raise OSError("db unavailable")
        return original(vac_id, **fields)
    monkeypatch.setattr(ctx.db, "update_tg_vacancy", update)
    async def run():
        await monitor._retry_pending(ctx, NOW)
        assert ctx.db.get_tg_vacancy(vac_id)["status"] == "new"
        await monitor._retry_pending(ctx, NOW + timedelta(hours=1))
    asyncio.run(run())
    assert len(sent) == 1 and ctx.db.get_tg_vacancy(vac_id)["status"] == "digested"


def test_sent_during_classification_is_not_resent(env, monkeypatch):
    ctx, sent = env
    vac_id = insert(ctx)

    async def classify(*args):
        monitor._sent_ids.add(vac_id)
        return "relevant", "hr", ""

    monkeypatch.setattr(monitor, "_classify", classify)
    asyncio.run(monitor._retry_pending(ctx, NOW))
    assert not sent
    assert ctx.db.get_tg_vacancy(vac_id)["status"] == "digested"
    assert vac_id not in monitor._sent_ids


def test_lowered_cap_alert_persists_until_sent(env):
    ctx, sent = env
    vac_id = insert(ctx, "relevant")
    ctx.db.update_tg_vacancy(vac_id, retry_count=2)
    attempts = []
    async def send(text, **kwargs):
        attempts.append(text)
        if len(attempts) == 1:
            raise OSError("offline")
        sent.append(text)
    ctx.notifier.send = send
    async def run():
        await monitor._retry_pending(ctx, NOW)
        assert ctx.db.get_tg_vacancy(vac_id)["status"] == "failed"
        await monitor._retry_pending(ctx, NOW)
        await monitor._retry_pending(ctx, NOW)
    asyncio.run(run())
    assert len(attempts) == 2 and len(sent) == 1 and "https://t.me/jobs/1" in sent[0]
    assert ctx.db.get_meta("tg_retry_alert_pending") == "[]"


def test_batch_limit(env):
    ctx, sent = env
    ids = []
    for i in range(1, 13):
        vac_id = insert(ctx, "relevant", i)
        ctx.db.conn.execute("UPDATE tg_vacancies SET text=? WHERE id=?", (f"unique recruiter vacancy {i}", vac_id))
        ids.append(vac_id)
    ctx.db.conn.commit()
    async def run():
        await monitor._retry_pending(ctx, NOW)
        assert len(sent) == 10
        assert all(ctx.db.get_tg_vacancy(i)["retry_count"] == 0 for i in ids[10:])
        await monitor._retry_pending(ctx, NOW)
    asyncio.run(run())
    assert len(sent) == 12


def test_alert_stores_at_most_50_and_reports_total(env):
    ctx, sent = env
    for i in range(1, 53):
        created = NOW - timedelta(hours=49) if i == 52 else NOW - timedelta(hours=1)
        vac_id = insert(ctx, "relevant", i, created=created)
        if i != 52:
            ctx.db.update_tg_vacancy(vac_id, retry_count=2)
    async def offline(*args, **kwargs):
        raise OSError("offline")
    ctx.notifier.send = offline
    asyncio.run(monitor._retry_pending(ctx, NOW))
    pending = json.loads(ctx.db.get_meta("tg_retry_alert_pending"))
    assert len(pending) == 50 and pending[0]["total"] == 52
    async def send(text, **kwargs):
        sent.append(text)
    ctx.notifier.send = send
    asyncio.run(monitor._retry_pending(ctx, NOW))
    assert len(sent) == 1 and "52 вакансий" in sent[0]
    assert "51 — исчерпаны попытки" in sent[0] and "1 — устарели" in sent[0]


def test_row_exception_does_not_stop_tick(env, monkeypatch):
    ctx, sent = env
    first, second = insert(ctx, "relevant", 1), insert(ctx, "relevant", 2)
    original = monitor._deliver_row
    async def deliver(ctx, vac_id, **kwargs):
        if vac_id == first:
            raise RuntimeError("row failure")
        return await original(ctx, vac_id, **kwargs)
    monkeypatch.setattr(monitor, "_deliver_row", deliver)
    asyncio.run(monitor._retry_pending(ctx, NOW))
    assert ctx.db.get_tg_vacancy(first)["retry_count"] == 1
    assert ctx.db.get_tg_vacancy(second)["status"] == "digested" and len(sent) == 1
