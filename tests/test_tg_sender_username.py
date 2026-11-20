import asyncio
import logging
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, Mock

import pytest
from telethon.errors import FloodWaitError
from telethon.tl.types import PeerChannel, PeerUser, User

import part_tg_monitor as monitor
from core.config import TgMonitorCfg
from core.db import DB
from core.flood import in_flood_backoff


@pytest.fixture
def env(tmp_path, monkeypatch):
    db = DB(tmp_path / "sender.sqlite")
    sent = []
    client = NS(get_entity=AsyncMock())

    async def classify(*args):
        return "relevant", "hr", ""

    async def send(text, **kwargs):
        sent.append(text)
        ctx.markup = kwargs.get("reply_markup")

    monkeypatch.setattr(monitor, "_classify", classify)
    monkeypatch.setattr(monitor, "_delivery_lock", asyncio.Lock())
    ctx = NS(db=db, tg_client=client, textgen=None, notifier=NS(send=send),
             log=logging.getLogger("test.sender"),
             app=NS(profile=NS(filter_keywords=['recruiter']), cfg=NS(general=NS(timezone="UTC"), discovery=NS(enabled=False),
                           tg_monitor=TgMonitorCfg())))

    def deliver(mid, sender=None, sender_id=123, peer=None, text=None, forward=None):
        msg = NS(id=mid, message=text or f"Recruiter remote vacancy {mid}", entities=[],
                 date=None, sender=sender, sender_id=sender_id,
                 from_id=peer or PeerUser(123), forward=forward)
        return asyncio.run(monitor._process_message(ctx, client, None, set(),
                                                    NS(username="channel"), msg))

    yield ctx, client, sent, deliver
    db.close()


def test_entity_collectible_username_selection():
    active = NS(username="hirix_milana", active=True)
    assert monitor._entity_username(NS(username=None, usernames=[active])) == "@hirix_milana"
    assert monitor._entity_username(NS(username=None, usernames=[NS(username="inactive", active=False)])) is None
    assert monitor._entity_username(NS(username="legacy", usernames=[active])) == "@legacy"
    assert monitor._entity_username(NS(username="bad-name", usernames=[NS(username="bad-name", active=True), active])) == "@hirix_milana"


def test_hidden_contact_takes_precedence_over_phone(env, monkeypatch):
    ctx, _, _, deliver = env
    monkeypatch.setattr(monitor, '_entity_links', lambda msg: [(0, 1, 'https://t.me/hr_lisa')])
    assert deliver(1, text='Remote recruiter vacancy: +79990000000')
    row = ctx.db.conn.execute(
        'SELECT apply_method, apply_url, recruiter_contact FROM tg_vacancies'
    ).fetchone()
    assert tuple(row) == ('telegram', '+79990000000', '@hr_lisa')


def test_collectible_author_promotes_telegram_response(env):
    ctx, client, sent, deliver = env
    sender = NS(username=None, usernames=[NS(username="hirix_milana", active=True)])
    assert deliver(1, sender, text="Recruiter remote vacancy: напишите в ЛС")
    assert "👤 Опубликовал: @hirix_milana" in sent[-1]
    assert "📨 отклик: Telegram" in sent[-1]
    row = ctx.db.conn.execute("SELECT apply_method, apply_url FROM tg_vacancies").fetchone()
    # apply_url остаётся None (входит в ключ контент-дедупа); адресат — из sender_username
    assert row[0] == "telegram" and row[1] is None
    assert any(button.text == "✍️ Откликнуться в TG" for row in ctx.markup.inline_keyboard for button in row)
    client.get_entity.assert_not_awaited()


def test_phone_promotes_original_author_to_telegram(env):
    ctx, _, sent, deliver = env
    assert deliver(1, NS(username="recruiter"), text="Recruiter remote vacancy: +79990000000")
    row = ctx.db.conn.execute("SELECT apply_method, apply_url FROM tg_vacancies").fetchone()
    assert tuple(row) == ("telegram", "+79990000000")
    assert "📨 отклик: Telegram" in sent[-1]
    assert any(button.text == "✍️ Откликнуться в TG" for row in ctx.markup.inline_keyboard for button in row)


@pytest.mark.parametrize("sender_id,peer,forward", [
    (-100123, PeerChannel(123), None),
    (123, PeerUser(123), NS(chat=None, sender=None, from_name="Original")),
])
def test_channel_and_forward_do_not_promote_response(env, sender_id, peer, forward):
    ctx, _, _, deliver = env
    assert deliver(1, NS(username="channel_name"), sender_id=sender_id, peer=peer, forward=forward)
    assert ctx.db.conn.execute("SELECT apply_method FROM tg_vacancies").fetchone()[0] == "none"
    assert all(button.text != "✍️ Откликнуться в TG" for row in ctx.markup.inline_keyboard for button in row)


def test_message_username_needs_no_resolve(env):
    ctx, client, sent, deliver = env
    assert deliver(1, User(id=123, username="recruiter"))
    assert "👤 Опубликовал: @recruiter" in sent[-1]
    client.get_entity.assert_not_awaited()


def test_message_username_does_not_repeat_database_update(env, monkeypatch):
    ctx, client, sent, deliver = env
    update = Mock(wraps=ctx.db.update_tg_vacancy)
    monkeypatch.setattr(ctx.db, "update_tg_vacancy", update)
    assert deliver(1, User(id=123, username="recruiter"))
    assert all("sender_username" not in call.kwargs for call in update.call_args_list)
    assert "👤 Опубликовал: @recruiter" in sent[-1]


def test_low_match_skips_sender_resolution(env, monkeypatch):
    ctx, client, sent, deliver = env
    ctx.app.profile = NS(filter_keywords=['recruiter'])
    ctx.app.cfg.tg_monitor.min_match_score = 50
    ctx.textgen = NS(match_score=lambda *_: (10, "low"))
    resolve = AsyncMock()
    monkeypatch.setattr(monitor, "_sender_username", resolve)
    assert not deliver(1, User(id=123, first_name="Alice"))
    assert ctx.db.conn.execute("SELECT status FROM tg_vacancies").fetchone()[0] == "low_match"
    assert not sent
    resolve.assert_not_awaited()
    client.get_entity.assert_not_awaited()


def test_resolve_persists_username_and_cache(env):
    ctx, client, sent, deliver = env
    client.get_entity.return_value = User(id=123, username="recruiter")
    assert deliver(1, User(id=123, first_name="Alice"))
    assert deliver(2, User(id=123, first_name="Alice"))
    assert all("👤 Опубликовал: @recruiter" in card for card in sent)
    assert ctx.db.get_meta("tg_user_uname:123") == "@recruiter"
    assert [r[0] for r in ctx.db.conn.execute("SELECT sender_username FROM tg_vacancies")] == ["@recruiter", "@recruiter"]
    client.get_entity.assert_awaited_once_with(123)


def test_no_username_is_cached(env):
    ctx, client, sent, deliver = env
    client.get_entity.return_value = User(id=123)
    assert deliver(1, User(id=123, first_name="Alice"))
    assert deliver(2, User(id=123, first_name="Alice"))
    assert "👤 Опубликовал: Alice" in sent[-1]
    assert ctx.db.get_meta("tg_user_uname:123") == "<no username>"
    client.get_entity.assert_awaited_once()


def test_backoff_and_daily_cap_skip_resolve(env):
    ctx, client, sent, deliver = env
    ctx.tg_flood_until = float("inf")
    assert deliver(1, User(id=123, first_name="Alice"))
    ctx.tg_flood_until = 0
    ctx.app.cfg.tg_monitor.sender_resolve_daily_cap = 0
    assert deliver(2, User(id=123, first_name="Alice"))
    assert all("👤 Опубликовал: Alice" in card for card in sent)
    client.get_entity.assert_not_awaited()


def test_daily_budget_persists_and_counts_failed_attempts(env):
    ctx, client, sent, deliver = env
    ctx.app.cfg.tg_monitor.sender_resolve_daily_cap = 1
    client.get_entity.side_effect = RuntimeError("offline")
    assert deliver(1, User(id=123, first_name="Alice"))
    assert deliver(2, User(id=123, first_name="Alice"))
    client.get_entity.assert_awaited_once()
    assert ctx.db.get_meta("tg_user_uname:123") is None


def test_failed_resolve_retries_only_next_day(env, monkeypatch):
    import core.timeutils

    ctx, client, sent, deliver = env
    day = ["day-one"]
    monkeypatch.setattr(core.timeutils, "local_day_start_utc", lambda cfg: day[0])
    client.get_entity.side_effect = [RuntimeError("offline"), User(id=123, username="recruiter")]
    assert deliver(1, User(id=123, first_name="Alice"))
    assert ctx.db.get_meta("tg_user_uname_fail:123:day-one") == "1"
    assert ctx.db.get_meta("tg_user_uname:123") is None
    assert deliver(2, User(id=123, first_name="Alice"))
    client.get_entity.assert_awaited_once()
    assert ctx.db.get_meta("tg_sender_resolves:day-one") == "1"
    day[0] = "day-two"
    assert deliver(3, User(id=123, first_name="Alice"))
    assert client.get_entity.await_count == 2
    assert ctx.db.get_meta("tg_sender_resolves:day-two") == "1"
    assert ctx.db.get_meta("tg_user_uname:123") == "@recruiter"


def test_uncached_peer_user_can_be_resolved(env):
    ctx, client, sent, deliver = env
    client.get_entity.return_value = User(id=123, username="recruiter")
    assert deliver(1)
    assert "👤 Опубликовал: @recruiter" in sent[-1]
    client.get_entity.assert_awaited_once_with(123)


def test_flood_and_other_errors_are_not_cached(env, caplog, monkeypatch):
    import core.timeutils

    ctx, client, sent, deliver = env
    monkeypatch.setattr(core.timeutils, "local_day_start_utc", lambda cfg: "today")
    client.get_entity.side_effect = FloodWaitError(request=None, capture=60)
    assert deliver(1, User(id=123, first_name="Alice"))
    assert in_flood_backoff(ctx)
    assert ctx.db.get_meta("tg_user_uname:123") is None
    assert ctx.db.get_meta("tg_user_uname_fail:123:today") is None
    ctx.tg_flood_until = 0
    client.get_entity.side_effect = RuntimeError("network failure")
    with caplog.at_level(logging.WARNING):
        assert deliver(2, User(id=123, first_name="Alice"))
    assert "network failure" in caplog.text
    assert ctx.db.get_meta("tg_user_uname:123") is None
    assert all("👤 Опубликовал: Alice" in card for card in sent)


def test_channel_missing_id_forward_and_duplicate_skip_resolve(env):
    ctx, client, sent, deliver = env
    assert deliver(1, sender_id=-100123, peer=PeerChannel(123))
    assert deliver(2, sender_id=None)
    assert deliver(3, User(id=123), forward=NS(chat=None, sender=None, from_name="Original"))
    assert deliver(4, User(id=123, username="known"), text="Identical recruiter vacancy")
    assert not deliver(5, User(id=123), text="Identical recruiter vacancy")
    client.get_entity.assert_not_awaited()
