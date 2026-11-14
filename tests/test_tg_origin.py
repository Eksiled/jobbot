import asyncio
from datetime import UTC
from types import SimpleNamespace as NS

import part_tg_monitor as monitor
from core.config import NegationCfg
from core.db import DB


def test_original_sender_and_missing_username():
    msg = NS(sender=NS(username="recruiter"), sender_id=123, forward=None)
    assert monitor._message_origin(msg) == (123, "@recruiter", "original", "@recruiter")
    msg.sender = NS(username=None, first_name="Ирина", last_name="HR")
    assert monitor._message_origin(msg) == (123, None, "original", "Ирина HR")
    msg.sender = NS(username=None, first_name="@not_a_username")
    assert monitor._message_origin(msg) == (123, None, "original", "@not_a_username")


def test_forward_source_is_not_confused_with_sender():
    msg = NS(sender=NS(username="reposter"), sender_id=123,
             forward=NS(chat=NS(username="original_channel"), sender=None, channel_post=42))
    assert monitor._message_origin(msg) == (
        123, "@reposter", "forward", "@original_channel — https://t.me/original_channel/42")
    msg.forward = NS(chat=None, sender=NS(username="original_author"))
    assert monitor._message_origin(msg)[3] == "@original_author"
    msg.forward = NS(chat=None, sender=None, from_name="Скрытый автор")
    assert monitor._message_origin(msg)[3] == "Скрытый автор"
    msg.forward = NS(chat=None, sender=None)
    assert monitor._message_origin(msg)[3] == "скрыт или недоступен"
    msg.forward = NS(chat=NS(username=None, title="@not_a_username"),
                     sender=None, channel_post=42)
    assert monitor._message_origin(msg)[3] == "@not_a_username"


def test_real_telethon_forward_channel_metadata():
    from datetime import datetime

    from telethon import utils
    from telethon.tl.custom.forward import Forward
    from telethon.tl.types import Channel, MessageFwdHeader, PeerChannel

    peer = PeerChannel(123)
    channel = Channel(id=123, title="Original", photo=None, date=datetime.now(UTC),
                      username="original_channel")
    header = MessageFwdHeader(date=datetime.now(UTC), from_id=peer, channel_post=42)
    client = NS(_mb_entity_cache=NS())
    forward = Forward(client, header, {utils.get_peer_id(peer): channel})
    msg = NS(sender=NS(username="reposter"), sender_id=456, forward=forward)
    assert monitor._message_origin(msg) == (
        456, "@reposter", "forward", "@original_channel — https://t.me/original_channel/42")


def test_origin_is_saved_and_escaped_in_delivered_card(tmp_path, monkeypatch):
    db = DB(tmp_path / "db.sqlite")
    sent = []

    async def classify(*args):
        return "relevant", "hr", ""

    async def send(text, **kwargs):
        sent.append((text, kwargs))

    monkeypatch.setattr(monitor, "_classify", classify)
    monkeypatch.setattr(monitor, "_delivery_lock", asyncio.Lock())
    ctx = NS(db=db, textgen=None, notifier=NS(send=send), log=NS(info=lambda *a: None),
             app=NS(profile=NS(filter_keywords=['recruiter']), cfg=NS(general=NS(timezone="UTC"), discovery=NS(enabled=False),
                           tg_monitor=NS(low_info_cap=30, filter=NS(negation=NegationCfg(), stop_words=[], use_llm=False, llm_on_keyword_match_only=True)))))
    msg = NS(id=1, message="Recruiter remote\nОбязанности: подбор", entities=[], date=None,
             sender=NS(username="reposter"), sender_id=123,
             forward=NS(chat=None, sender=None, from_name="A <B> & C"))
    try:
        assert asyncio.run(monitor._process_message(ctx, None, None, set(),
                                                   NS(username="channel"), msg))
        row = db.conn.execute("SELECT sender_id, sender_username, origin_kind, origin_label "
                              "FROM tg_vacancies").fetchone()
        assert tuple(row) == (123, "@reposter", "forward", "A <B> & C")
        assert "🔁 Исходный источник: A &lt;B&gt; &amp; C" in sent[0][0]
        assert sent[0][1]["parse_mode"] == "HTML"
    finally:
        db.close()
