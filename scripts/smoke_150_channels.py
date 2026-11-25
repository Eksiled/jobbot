"""Смоук #150 К6/К8 (стартовые каналы, имеющиеся подписки) — продолжение `scripts/smoke_150.py`.

Реальные функции бота на временных БД (К6 «набор» — на копии боевой через backup API) с фейковым Telegram.
Пути extra/removed/overrides подменены на временные (`isolated_paths`). Без сети, без записи в `data/`.
"""
from __future__ import annotations

import asyncio
import json
import logging
from pathlib import Path
from types import SimpleNamespace

from scripts.smoke_150 import _P, SECTION, _cfg, _db, _res, _verdict, isolated_paths

# --------------------------- К6: стартовые каналы ---------------------------

class _LifeClient:
    """Фейковый Telethon для цикла онбординга: резолв — из памяти, чтение постов — пусто, всё считается."""

    def __init__(self):
        self.dialogs: list = []
        self.reads: list[int] = []
        self.next_id = 1000

    async def get_dialogs(self):
        return list(self.dialogs)

    async def get_entity(self, name):
        self.next_id += 1
        return SimpleNamespace(id=self.next_id, access_hash=7, username=name)

    async def get_input_entity(self, entity):
        from telethon.tl.types import InputPeerChannel
        return InputPeerChannel(getattr(entity, "id", 1), 7)

    async def __call__(self, request):
        return None

    def iter_messages(self, peer, **kwargs):
        self.reads.append(peer.channel_id)

        async def empty():
            return
            yield   # асинхронный генератор без элементов

        return empty()


def _life_ctx(install, db, client):
    cfg = _cfg(install)
    cfg.onboard.pull_delay_seconds = [0, 0]
    cfg.tg_resolve.gap_seconds = [0, 0]
    sent: list[str] = []

    async def send(text, *a, **kw):
        sent.append(text)

    ctx = SimpleNamespace(
        db=db, app=SimpleNamespace(cfg=cfg, config_file_channels=set(), profiles={}, profile=None),
        notifier=SimpleNamespace(send=send, owner_id=1), log=logging.getLogger("smoke150"),
        tg_flood_until=0, monitoring_active=True, background_status={}, tg_onboard_lock=asyncio.Lock(),
        tg_client=client, tg_onboard_listen=lambda name, entity: None,
        tg_dialogs_cache=None, tg_dialogs_cached_at=0.0, sent=sent, tick={"n": 0})
    return ctx


def _index_by_name(dialogs):
    return {e.username: e for e in dialogs if getattr(e, "username", None)}


def _enqueue_starter(db, names, meta_key="smk150_starter"):
    return db.onboard_enqueue_starter([(n, 50) for n in names], meta_key=meta_key, expected_meta=None,
                                      meta_value=lambda inserted: json.dumps(list(inserted)))


async def _async_true(*args, **kwargs):
    return True


async def _drive_loop(io, ctx, client, join, stop_when, max_ticks):
    """Реальный `onboard_loop`: сон подменён счётчиком тиков, остановка по условию."""
    from unittest import mock

    async def sleep(ctx_, name, delay):
        ctx.tick["n"] += 1
        if stop_when() or ctx.tick["n"] >= max_ticks:
            raise asyncio.CancelledError

    async def idle(*args, **kwargs):
        return False

    with mock.patch.object(io, "background_sleep", sleep), mock.patch.object(io, "maybe_check_manual_unsubscribes", idle):
        try:
            await io.onboard_loop(ctx, client, join, _index_by_name)
        except asyncio.CancelledError:
            pass
    return ctx.tick["n"]


def check_k6_starter_set(install, src, tmp: Path):
    from core.db import DB
    from core.diagnostics import start_starter_channels
    from part_tg_monitor.channel_onboard import STARTER_META_KEY, starter_same_profile_text

    s = _res()
    what = "К6: стартовые каналы после анкеты (на копии БД, реальный каталог)"
    if src is None:
        return s.skip(SECTION, what, "нет боевой БД для копии")
    if not install.profiles:
        return s.skip(SECTION, what, "профилей нет (чистая установка — до первой анкеты)")
    copy, busy = s.copy_db_with_retry(src, tmp)
    if copy is None:
        return s.skip(SECTION, what, f"боевая БД занята, копия не снялась: {busy}")
    db = DB(copy)
    problems, facts = [], []
    try:
        with isolated_paths(tmp):
            cfg = _cfg(install)
            ctx = SimpleNamespace(db=db, app=SimpleNamespace(cfg=cfg, profiles=dict(install.profiles), profile=None),
                                  log=logging.getLogger("smoke150"))
            db.conn.execute("DELETE FROM kv WHERE key=?", (STARTER_META_KEY,))
            db.conn.execute("DELETE FROM channel_onboard WHERE starter_set IS NOT NULL")
            db.conn.commit()
            quota = cfg.onboard.starter_targeted + cfg.onboard.starter_general
            first = None
            for index, key in enumerate(install.profiles):
                before = {r["username"] for r in db.onboard_list()}
                text = start_starter_channels(ctx, key)
                added = [r for r in db.onboard_list() if r["username"] not in before]
                facts.append(f"{key}: +{len(added)}")
                if index == 0:
                    first = key
                    if not added:
                        problems.append(f"первый профиль {key}: стартовые не поставлены ({text[:70]!r})")
                    if len(added) > quota:
                        problems.append(f"первый профиль: {len(added)} каналов при квоте {quota}")
                    bad = [r["username"] for r in added
                           if (r["mode"], r["status"], r["join_state"]) != ("pull", "queued", "wanted")]
                    if bad:
                        problems.append(f"строки не встали на чтение без подписки (pull/queued/wanted): {bad[:3]}")
                    if len({r["starter_set"] for r in added}) != 1:
                        problems.append("строки одного запуска в разных наборах")
                    if added and not text.startswith("Подключаю стартовые каналы"):
                        problems.append(f"отчёт не тот: {text[:60]!r}")
                elif len(added) > cfg.onboard.starter_targeted:
                    problems.append(f"{key}: {len(added)} новых каналов при квоте направления "
                                    f"{cfg.onboard.starter_targeted} (общие повторно не выдаются)")
            if first is not None:
                before = len(db.onboard_list())
                again = start_starter_channels(ctx, first)
                if again != starter_same_profile_text() or len(db.onboard_list()) != before:
                    problems.append(f"повторная анкета того же профиля: {again[:70]!r}")
    finally:
        db.close()
    return _verdict(what, problems, "на копии боевого каталога: " + ", ".join(facts) +
                    f"; квота {quota}; строки pull/queued/wanted одним набором; повтор того же профиля — «уже подключены»")


def check_k6_lifecycle(install, tmp: Path):
    from unittest import mock

    from part_tg_monitor import channel_onboard_io as io
    from part_tg_monitor.channel_onboard import JoinOutcome, JoinResult

    what = "К6: вступления по одному, догон ровно раз, заявка читается без подписки, «завершён» сгруппирован"
    problems = []
    detail = ""
    with isolated_paths(tmp):
        db = _db(tmp, "k6.sqlite")
        client = _LifeClient()
        ctx = _life_ctx(install, db, client)
        cfg = ctx.app.cfg
        names = [_P + n for n in ("join_a", "join_b", "closed", "flaky", "asked")]
        a, b, closed, flaky, asked = names
        try:
            _enqueue_starter(db, names)
            join_ticks: list[int] = []
            seen_statuses: list[set] = []

            async def join(name, *, peer_id=None, access_hash=None, locked=False, **kw):
                join_ticks.append(ctx.tick["n"])
                seen_statuses.append({r["status"] for r in db.onboard_list() if r["username"] in names})
                if name in (a, b):
                    return JoinResult(JoinOutcome.JOINED, settings_ok=True)
                if name == closed:
                    return JoinResult(JoinOutcome.JOIN_FAILED, error="ChannelPrivateError")
                if name == asked:
                    return JoinResult(JoinOutcome.JOIN_FAILED, error="InviteRequestSentError")
                return JoinResult(JoinOutcome.JOIN_FAILED, error="RPCError")

            def settled():
                return bool(ctx.sent)

            ticks = asyncio.run(_drive_loop(io, ctx, client, join, settled, 12 * len(names) + 20))
            rows = {r["username"]: r for r in db.onboard_list()}
            if not join_ticks:
                problems.append("ни одного вступления за весь прогон")
            if any(seen & {"queued", "joining"} for seen in seen_statuses):
                problems.append("вступление началось, пока не весь набор встал на чтение")
            if len(join_ticks) != len(set(join_ticks)):
                problems.append(f"два вступления в одном тике: {join_ticks}")
            for n in (a, b):
                if (rows[n]["mode"], rows[n]["join_state"]) != ("push", "final_read"):
                    problems.append(f"{n}: после вступления ждали push+final_read, "
                                    f"есть {rows[n]['mode']}/{rows[n]['join_state']}")
            if rows[closed]["join_state"] is not None or rows[closed]["mode"] != "pull":
                problems.append("закрытый канал не остался на чтении без подписки")
            if rows[flaky]["join_state"] is not None or (rows[flaky]["join_attempts"] or 0) < cfg.onboard.starter_join_max_attempts:
                problems.append(f"сбойный канал: попыток {rows[flaky]['join_attempts']}, join_state={rows[flaky]['join_state']}")
            if (rows[asked]["status"], rows[asked]["join_state"]) != ("requested", "wanted"):
                problems.append(f"заявка: {rows[asked]['status']}/{rows[asked]['join_state']}")
            done = [t for t in ctx.sent if t.startswith("Онбординг каналов завершён")]
            if len(done) != 1:
                problems.append(f"«Онбординг завершён» пришёл {len(done)} раз")
            elif "канал закрыт" not in done[0] or "читаю без подписки" not in done[0]:
                problems.append(f"отказы не сгруппированы по причине: {done[0][-160:]!r}")

            async def process_message(*args, **kwargs):
                return None

            def run_pass():
                client.reads.clear()
                with mock.patch.object(io, "pull_pause", lambda *a, **k: 0):
                    asyncio.run(io.pull_pass(ctx, client, None, set(), process_message))
                return {r["username"]: r["peer_id"] for r in db.onboard_list()}, list(client.reads)

            peers, reads1 = run_pass()
            reads_a_b = [peers[n] for n in (a, b)]
            if any(reads1.count(p) != 1 for p in reads_a_b):
                problems.append("догон a/b в первом проходе не ровно один")
            if peers[asked] not in reads1:
                problems.append("канал с заявкой не читается без подписки")
            _, reads2 = run_pass()
            if any(p in reads2 for p in reads_a_b):
                problems.append("a/b читаются повторно как pull после догона")
            if any(r["join_state"] == "final_read" for r in db.onboard_list()):
                problems.append("join_state=final_read не снят после догона")

            client.dialogs = [SimpleNamespace(id=peers[asked], access_hash=7, username=asked)]
            ctx.tg_dialogs_cache = None
            with mock.patch.object(io, "apply_settings", _async_true):
                asyncio.run(io.check_requested(ctx, client, _index_by_name, db.onboard_list(status="requested")[0]))
            row = next(r for r in db.onboard_list() if r["username"] == asked)
            if (row["status"], row["mode"], row["join_state"]) != ("active", "push", "final_read"):
                problems.append(f"одобренная заявка: {row['status']}/{row['mode']}/{row['join_state']}")
            _, reads3 = run_pass()
            if reads3.count(peers[asked]) != 1:
                problems.append("после одобрения нет ровно одного догона")
            _, reads4 = run_pass()
            if peers[asked] in reads4:
                problems.append("после одобрения канал продолжает читаться как pull")
            detail = (f"{ticks} тиков; {len(join_ticks)} вступлений в разных тиках, только после чтения всего набора; "
                      "a/b догон ровно раз; заявка читается без подписки, после одобрения — один догон; «завершён» 1 раз "
                      "с «канал закрыт» / «читаю без подписки»")
        finally:
            db.close()
    return _verdict(what, problems, detail)


def check_k6_cap(install, tmp: Path):
    from part_tg_monitor import channel_onboard_io as io

    what = "К6: дневной лимит активаций onboard.daily_cap"
    problems = []
    with isolated_paths(tmp):
        db = _db(tmp, "k6cap.sqlite")
        client = _LifeClient()
        ctx = _life_ctx(install, db, client)
        cap = ctx.app.cfg.onboard.daily_cap
        total = cap + 5
        try:
            _enqueue_starter(db, [f"{_P}cap{i:03d}" for i in range(total)], "smk150_cap")

            async def join(*a, **kw):   # набор недочитан — вступлений быть не должно
                problems.append("вступление при недочитанном наборе")
                raise AssertionError

            asyncio.run(_drive_loop(io, ctx, client, join, lambda: False, total * 3 + 10))
            attempts = db.onboard_attempts_since("2000")
            queued = [r for r in db.onboard_list() if r["status"] == "queued"]
            if attempts != cap:
                problems.append(f"активаций за день {attempts}, лимит {cap}")
            if len(queued) != total - cap:
                problems.append(f"в очереди осталось {len(queued)}, ждали {total - cap}")
        finally:
            db.close()
    return _verdict(what, problems, f"{total} каналов в очереди → активировано ровно {cap} (daily_cap), остальные ждут")


def check_k6_final_text(install, tmp: Path):
    from part_tg_monitor.channel_onboard import completion_text, gave_up_line

    what = "К6: «Онбординг завершён» — отказы по причинам"
    problems = []
    line = gave_up_line([("a", "ChannelPrivateError"), ("b", "UsernameNotOccupiedError"), ("c", "attempts"),
                         ("d", "RPCError")])
    for needle in ("@a — канал закрыт", "@b — канал не найден", "@c, @d — читаю без подписки"):
        if needle not in line:
            problems.append(f"в «Не удалось подписаться» нет {needle!r}")
    text = completion_text(3, {("push", "active"): 2, ("pull", "active"): 1}, 3, [("a", "ChannelPrivateError")])
    if "+3 новых" not in text or "канал закрыт" not in text:
        problems.append(f"completion_text без счётчика/причины: {text[:120]!r}")
    return _verdict(what, problems, "«канал закрыт» / «канал не найден» / «читаю без подписки» сгруппированы")


# --------------------------- К8: имеющиеся подписки ---------------------------

def _k8_entity(name, title="Jobs", **kwargs):
    fields = dict(username=name, title=title, broadcast=True, megagroup=False, access_hash=123,
                  id=abs(hash(name)) % 10**6 + 1)
    fields.update(kwargs)
    return SimpleNamespace(**fields)


class _K8Client:
    def __init__(self, entities):
        self.entities = entities
        self.message_calls = 0
        self.dialog_calls = 0

    async def get_dialogs(self):
        self.dialog_calls += 1
        return list(self.entities)

    async def get_messages(self, peer, limit=None):
        self.message_calls += 1
        return []

    async def __call__(self, request):
        raise AssertionError("в этом смоуке запросы вида GetFullChannel не ожидаются")


def _k8_ctx(install, tmp, entities, name="k8.sqlite"):
    cfg = _cfg(install)
    cfg.onboard.enabled = True
    cfg.tg_monitor.channels = []
    db = _db(tmp, name)
    sent: list[str] = []

    async def send(text, *a, **kw):
        sent.append(text)

    ctx = SimpleNamespace(
        db=db, app=SimpleNamespace(cfg=cfg, profiles={}, profile=None), tg_onboard_lock=asyncio.Lock(),
        monitoring_active=True, tg_flood_until=0, tg_dialogs_cache=None, tg_dialogs_cached_at=0.0,
        tg_onboard_listen=lambda n, e: None, notifier=SimpleNamespace(send=send), log=logging.getLogger("smoke150"),
        background_status={"tg_existing_subs": {}}, sent=sent)
    return ctx, _K8Client(entities)


def check_k8_cap_pause_summary(install, tmp: Path):
    from core.diagnostics import queue_existing_subscriptions
    from part_tg_monitor.channel_onboard import (
        EXISTING_SUBS_KEY,
        existing_channels,
        parse_existing_state,
    )
    from part_tg_monitor.channel_onboard_io import existing_subs_once

    what = "К8: приватное не тронуто, лимит existing_daily_cap, пауза, итог одним сообщением"
    problems = []
    with isolated_paths(tmp):
        cap = install.cfg.onboard.existing_daily_cap
        total = cap + 3
        entities = [_k8_entity(f"{_P}ex{i:03d}", "Вакансии jobs") for i in range(total)]
        noise = [_k8_entity(None), _k8_entity(f"{_P}group", megagroup=True), _k8_entity(f"{_P}chat", broadcast=False),
                 _k8_entity(f"{_P}nohash", access_hash=None)]
        if len(existing_channels(entities + noise)) != total:
            problems.append("в выборку попали приватные каналы/чаты/группы")
        ctx, client = _k8_ctx(install, tmp, entities + noise)

        def once():
            return asyncio.run(existing_subs_once(ctx, client, _index_by_name))

        def state():
            return parse_existing_state(ctx.db.get_meta(EXISTING_SUBS_KEY))

        try:
            text = asyncio.run(queue_existing_subscriptions(ctx, "p"))
            if "Проверю твои подписки в фоне" not in text:
                problems.append(f"точка входа не ответила «Проверю твои подписки в фоне»: {text!r}")
            ctx.monitoring_active = False   # /stop: ничего не читаем, заявка не теряется
            if once() is not False or client.dialog_calls:
                problems.append("в паузе бот обращался к Telegram")
            if state()["pending"] != ["p"]:
                problems.append("в паузе потеряна заявка на проверку подписок")
            ctx.monitoring_active = True
            once()
            if state()["pending"] or len(state()["queue"]) != total:
                problems.append(f"после возобновления очередь {len(state()['queue'])} из {total}, pending={state()['pending']}")
            starts = [t for t in ctx.sent if t.startswith("Ещё ")]
            if len(starts) != 1:
                problems.append(f"отчёт о постановке пришёл {len(starts)} раз")
            ctx.sent.clear()
            first = 0
            while once() and first < total + 5:
                first += 1
            if first != cap or client.message_calls != cap or len(state()["queue"]) != total - cap:
                problems.append(f"за сутки проверено {first} (чтений {client.message_calls}), лимит {cap}, "
                                f"в очереди {len(state()['queue'])}")
            if ctx.sent:
                problems.append("итог пришёл до конца очереди")
            snap = state()
            snap["day"] = "2000-01-01"   # наступили следующие сутки
            ctx.db.set_meta(EXISTING_SUBS_KEY, json.dumps(snap))
            second = 0
            while once() and second < 10:
                second += 1
            once()
            once()
            summary = [t for t in ctx.sent if t.startswith("Проверка твоих подписок завершена")]
            if second != total - cap or len(summary) != 1:
                problems.append(f"на следующие сутки проверено {second}, итогов {len(summary)} (ждали {total - cap} и 1)")
        finally:
            ctx.db.close()
    return _verdict(what, problems, f"{total} подписок: приватное/группы не берутся; пауза ничего не читает и не теряет заявку; "
                                    f"за сутки ровно {cap}, остаток — на следующие; итог одним сообщением")


def check_k8_catalog_hit(install, tmp: Path):
    from part_tg_monitor.channel_onboard import classify_unlisten, cleanup_sets
    from part_tg_monitor.channel_onboard_io import (
        enqueue_existing_subscriptions,
        start_existing_subscriptions,
    )

    what = "К8: канал из каталога с вакансиями слушается сразу, /cleanup его не предлагает"
    problems = []
    with isolated_paths(tmp):
        name = _P + "catalog"
        ctx, client = _k8_ctx(install, tmp, [_k8_entity(name)], "k8c.sqlite")
        listened: list[str] = []
        ctx.tg_onboard_listen = lambda n, e: listened.append(n)
        try:
            ctx.db.upsert_catalog_channel(name, quality_score=10)
            ctx.db.conn.execute("UPDATE channel_catalog SET kind='channel', purpose='vacancies' WHERE username=?", (name,))
            ctx.db.conn.commit()
            attempts = ctx.db.onboard_attempts_since("2000")
            asyncio.run(enqueue_existing_subscriptions(ctx, "p"))
            asyncio.run(start_existing_subscriptions(ctx, client, _index_by_name, "p"))
            rows = ctx.db.onboard_list()
            if len(rows) != 1 or (rows[0]["mode"], rows[0]["status"], rows[0]["was_member"]) != ("push", "active", 1):
                problems.append(f"строка не push/active/was_member: {[dict(r) for r in rows][:1]}")
            if listened != [name]:
                problems.append("канал не поставлен на живое чтение")
            if ctx.db.onboard_attempts_since("2000") != attempts:
                problems.append("слушание канала потратило дневной лимит активаций")
            if rows and cleanup_sets(rows, [name]) != (set(), set()):
                problems.append("/cleanup предлагает убрать собственную подписку")
            if rows and classify_unlisten(name, rows, [], []) != "stop_keep":
                problems.append("/unlisten для собственной подписки не «снять с прослушки, не отписываясь»")
        finally:
            ctx.db.close()
    return _verdict(what, problems, "push/active/was_member=1, лимит не тронут, /cleanup пуст, /unlisten не отписывает")


CHECKS = (
    ("К6 набор", check_k6_starter_set, True),
    ("К6 цикл", check_k6_lifecycle, False),
    ("К6 лимит", check_k6_cap, False),
    ("К6 итог", check_k6_final_text, False),
    ("К8 лимит/пауза", check_k8_cap_pause_summary, False),
    ("К8 каталог", check_k8_catalog_hit, False),
)
