import asyncio
import logging
import threading
from datetime import UTC, datetime
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, Mock

import pytest
from telethon.tl.types import PeerUser, User

import part_tg_monitor as monitor
from core.config import Config, Profile, TgMonitorCfg, TgResolveCfg
from core.db import DB
from core.relocation import OFFICE_CUT_REASON
from core.resolve_gate import gate_of
from core.timeutils import local_day_start_utc


@pytest.fixture
def env(tmp_path, monkeypatch):
    db = DB(tmp_path / "scope.sqlite")
    monkeypatch.setattr(monitor, "_delivery_lock", asyncio.Lock())
    monkeypatch.setattr(monitor, "_v1_scoring_sem", asyncio.Semaphore(2))
    monkeypatch.setattr(monitor, "_inflight_ids", set())
    monkeypatch.setattr(monitor, "_sent_ids", set())
    cfg = NS(general=NS(timezone="UTC"), tg_monitor=TgMonitorCfg(), tg_resolve=TgResolveCfg(gap_seconds=[0, 0]),
             discovery=NS(enabled=False))
    ctx = NS(db=db, app=NS(cfg=cfg, profile=NS(filter_keywords=['recruiter', 'remote', 'duplicate'])), textgen=None,
             notifier=NS(send=AsyncMock()), log=logging.getLogger("test.scope"),
             tg_client=NS(get_entity=AsyncMock()))
    yield ctx
    db.close()


def insert(ctx, mid, text):
    return ctx.db.add_tg_vacancy("@jobs", mid, text, relevance="relevant",
                                 apply_method="none", origin_kind="channel", origin_label="jobs")


def deliver(ctx, vac_id, mid, text, *, origin="channel", msg=None, sender_id=None):
    return monitor._deliver_row(
        ctx, vac_id, text=text, apply_text=text, source="@jobs", mid=mid, matched="",
        reason="", contact="", apply_method="none", apply_url=None, sender_id=sender_id,
        sender_username=None, origin_kind=origin, origin_label="jobs", published_dt=None, msg=msg)


@pytest.mark.parametrize('scenario', ['no_keywords', 'office', 'delivery'])
def test_stale_delivery_does_not_overwrite_delivered_row(env, scenario):
    ctx = env
    text = {'no_keywords': 'Designer role', 'office': 'Recruiter hybrid in Limassol',
            'delivery': 'Recruiter remote role'}[scenario]
    vac_id = insert(ctx, 199, text)

    async def run():
        async with monitor._delivery_lock:
            task = asyncio.create_task(monitor._deliver_row(
                ctx, vac_id, text=text, apply_text=text, source='@jobs', mid=199,
                matched='', reason='', contact='', apply_method='none', apply_url=None,
                sender_id=None, sender_username=None, origin_kind='channel',
                origin_label='jobs', published_dt=None, retry=True))
            await asyncio.sleep(0)
            assert not task.done()
            ctx.db.update_tg_vacancy(vac_id, status='digested')
        assert await task == 'terminal'

    asyncio.run(run())
    row = ctx.db.get_tg_vacancy(vac_id)
    assert row['status'] == 'digested'
    assert row['relevance'] == 'relevant'
    ctx.notifier.send.assert_not_awaited()


def test_v2_office_is_not_delivered(env, monkeypatch):
    ctx = env
    ctx.app.profile = Profile(filter_keywords=['recruiter'])
    ctx.textgen = NS(match_score=lambda *args: (90, 'match'))
    async def office(_ctx, _text, scores, key, **kwargs):
        return {key: {**scores[key], 'v2': {'score': 80, 'work_format': 'office'}}}
    monkeypatch.setattr(monitor, 'with_v2', office)
    vac_id = insert(ctx, 99, 'Recruiter position')
    assert asyncio.run(deliver(ctx, vac_id, 99, 'Recruiter position')) == 'terminal'
    row = ctx.db.get_tg_vacancy(vac_id)
    assert row['status'] == 'new' and row['relevance'] == 'rejected'
    assert row['matched_keywords'] == OFFICE_CUT_REASON
    assert isinstance(row['match_score'], int) and row['match_score'] > 0
    assert row['match_reason'] != OFFICE_CUT_REASON
    ctx.notifier.send.assert_not_awaited()


def test_old_retry_office_row_is_rejected_before_scoring(env):
    ctx = env
    text = 'Recruiter, hybrid in Limassol'
    vac_id = insert(ctx, 98, text)
    ctx.db.update_tg_vacancy(vac_id, match_score=81, match_reason='previous score')
    result = asyncio.run(monitor._deliver_row(
        ctx, vac_id, text=text, apply_text=text, source='@jobs', mid=98, matched='',
        reason='', contact='', apply_method='none', apply_url=None, sender_id=None,
        sender_username=None, origin_kind='channel', origin_label='jobs', published_dt=None, retry=True))
    row = ctx.db.get_tg_vacancy(vac_id)
    assert result == 'terminal' and row['status'] == 'new' and row['relevance'] == 'rejected'
    assert row['matched_keywords'] == OFFICE_CUT_REASON
    assert row['match_score'] == 81 and row['match_reason'] == 'previous score'
    ctx.notifier.send.assert_not_awaited()


@pytest.mark.parametrize(('preference', 'text', 'expected'), [
    ('hybrid', 'Recruiter hybrid role', True), ('hybrid', 'Recruiter on-site role', False),
    ('any', 'Recruiter on-site role', True),
])
def test_format_filters_profiles_before_scoring(env, preference, text, expected):
    ctx = env
    a = Profile(filter_keywords=['recruiter'], scoring={'format_preference': 'remote_only'})
    b = Profile(filter_keywords=['recruiter'], scoring={'format_preference': preference})
    ctx.app.profile, ctx.app.profiles = a, {'a': a, 'b': b}
    seen = []
    ctx.textgen = NS(match_score=lambda text, profile: (seen.append(profile) or (90, 'match')))
    vac_id = insert(ctx, 101, text)
    asyncio.run(deliver(ctx, vac_id, 101, text))
    assert seen == ([b] if expected else [])


def test_geo_locked_excluded_without_llm(env, monkeypatch):
    ctx = env
    ctx.app.cfg.scoring_v2 = Config().scoring_v2
    ctx.app.profile = Profile(filter_keywords=['remote'], scoring={'location_country': 'Armenia'})
    ctx.textgen = NS(match_score=lambda *args: pytest.fail('must not call LLM'))
    resolve = AsyncMock()
    monkeypatch.setattr(monitor, '_sender_username', resolve)
    text = 'Fully remote within the UK'
    vac_id = insert(ctx, 100, text)
    assert asyncio.run(deliver(
        ctx, vac_id, 100, text, origin='original', msg=NS(id=100), sender_id=123,
    )) == 'terminal'
    row = ctx.db.get_tg_vacancy(vac_id)
    assert row['status'] == 'low_match'
    assert row['match_reason'] == 'удалёнка только united kingdom'
    ctx.notifier.send.assert_not_awaited()
    resolve.assert_not_awaited()


def test_language_cut_does_not_resolve_sender(env, monkeypatch):
    ctx = env
    ctx.app.profile = NS(languages=['English C1'], filter_keywords=['recruiter'])
    ctx.app.cfg.tg_monitor.min_match_score = 50
    ctx.textgen = NS(match_score=lambda *args: (90, 'match'))
    resolve = AsyncMock()
    monkeypatch.setattr(monitor, '_sender_username', resolve)
    text = 'Remote recruiter vacancy. German required.'
    vac_id = insert(ctx, 101, text)
    msg = NS(id=101)
    result = asyncio.run(deliver(ctx, vac_id, 101, text, origin='original', msg=msg, sender_id=123))
    assert result == 'terminal'
    assert ctx.db.get_tg_vacancy(vac_id)['status'] == 'low_match'
    resolve.assert_not_awaited()


def test_agency_cap_keeps_original_raw_gate(env, monkeypatch):
    ctx = env
    first = Profile(agency_cap=75, filter_keywords=['recruiter'])
    second = Profile(filter_keywords=['recruiter'])
    ctx.app.profile = first
    ctx.app.profiles = {'a': first, 'b': second}
    ctx.app.cfg.tg_monitor.min_match_score = 78
    ctx.textgen = NS(match_score=lambda text, profile: (80 if profile is first else 76, 'match'))
    monkeypatch.setattr(monitor, 'agency_verdict', lambda text: monitor.AGENCY)
    monkeypatch.setattr(monitor, 'low_info_post', lambda text: False)
    text = 'Recruiter role with responsibilities and employment details.'
    vac_id = insert(ctx, 102, text)
    assert asyncio.run(deliver(ctx, vac_id, 102, text)) == 'delivered'
    assert ctx.db.get_tg_vacancy(vac_id)['match_score'] == 76


def test_slow_v1_does_not_block_another_delivery_or_hh(env):
    ctx = env
    started, release = threading.Event(), threading.Event()
    first = "First recruiter vacancy remote"
    second = "Second architect opening remote"
    first_id, second_id = insert(ctx, 1, first), insert(ctx, 2, second)

    def score(text, *_args):
        if text == first:
            started.set()
            if not release.wait(5):
                raise RuntimeError("test scoring timed out")
        return 80, "ok"

    ctx.textgen = NS(match_score=score)

    async def run():
        task = asyncio.create_task(deliver(ctx, first_id, 1, first))
        try:
            assert await asyncio.to_thread(started.wait, 2)
            assert not monitor._delivery_lock.locked()
            await asyncio.wait_for(monitor._delivery_lock.acquire(), 1)
            monitor._delivery_lock.release()
            assert await asyncio.wait_for(deliver(ctx, second_id, 2, second), 2) == "delivered"
            assert ctx.notifier.send.await_count == 1
            assert not task.done()
        finally:
            release.set()
        assert await asyncio.wait_for(task, 2) == "delivered"
        assert ctx.notifier.send.await_count == 2

    asyncio.run(run())


def test_v1_scoring_concurrency_is_bounded(env):
    ctx = env
    release, two_started = threading.Event(), threading.Event()
    guard = threading.Lock()
    active = maximum = 0

    def score(*_args):
        nonlocal active, maximum
        with guard:
            active += 1
            maximum = max(maximum, active)
            if active == 2:
                two_started.set()
        try:
            if not release.wait(5):
                raise RuntimeError("test scoring timed out")
            return 80, "ok"
        finally:
            with guard:
                active -= 1

    ctx.textgen = NS(match_score=score)
    texts = [f"Distinct remote opening number {i} " + word * 8
             for i, word in enumerate(("alpha", "bravo", "charlie", "delta"), 1)]
    ids = [insert(ctx, i, text) for i, text in enumerate(texts, 1)]

    async def run():
        tasks = [asyncio.create_task(deliver(ctx, vac_id, i, text))
                 for i, (vac_id, text) in enumerate(zip(ids, texts, strict=True), 1)]
        try:
            assert await asyncio.to_thread(two_started.wait, 2)
            await asyncio.sleep(0.05)
            assert maximum == 2
        finally:
            release.set()
        assert await asyncio.wait_for(asyncio.gather(*tasks), 5) == ["delivered"] * 4

    asyncio.run(run())
    assert maximum == 2
    assert ctx.notifier.send.await_count == 4


def test_sender_resolves_are_serialized_with_atomic_budget(env):
    ctx = env
    active = 0
    maximum = 0

    async def resolve(sender_id):
        nonlocal active, maximum
        assert not monitor._delivery_lock.locked()
        assert gate_of(ctx).locked()
        active += 1
        maximum = max(maximum, active)
        await asyncio.sleep(0.01)
        active -= 1
        return User(id=sender_id, username=f"user{sender_id}")

    ctx.tg_client.get_entity.side_effect = resolve

    async def run():
        msgs = [NS(sender=None, from_id=PeerUser(i)) for i in (101, 102)]
        return await asyncio.gather(*(monitor._sender_username(ctx, msg, i, None)
                                      for i, msg in zip((101, 102), msgs, strict=True)))

    assert asyncio.run(run()) == ["@user101", "@user102"]
    assert maximum == 1
    key = f"tg_sender_resolves:{local_day_start_utc(ctx.app.cfg)}"
    assert ctx.db.get_meta(key) == "2"


def test_delivery_resolves_outside_delivery_lock(env):
    ctx = env
    text = "Remote recruiter vacancy with benefits"
    vac_id = insert(ctx, 1, text)

    async def resolve(sender_id):
        assert not monitor._delivery_lock.locked()
        assert gate_of(ctx).locked()
        return User(id=sender_id, username="recruiter")

    ctx.tg_client.get_entity.side_effect = resolve
    msg = NS(sender=None, from_id=PeerUser(101))
    assert asyncio.run(deliver(ctx, vac_id, 1, text, origin="original",
                               msg=msg, sender_id=101)) == "delivered"
    assert ctx.db.get_tg_vacancy(vac_id)["sender_username"] == "@recruiter"
    ctx.tg_client.get_entity.assert_awaited_once_with(101)


def test_resolve_is_skipped_for_low_match_and_duplicate(env, monkeypatch):
    ctx = env
    ctx.app.cfg.tg_monitor.min_match_score = 90
    ctx.textgen = NS(match_score=Mock(return_value=(10, "low")))
    msg = NS(sender=None, from_id=PeerUser(101))
    resolve = AsyncMock(return_value="@user101")
    monkeypatch.setattr(monitor, "_sender_username", resolve)
    text = "Remote recruiter role with distinct details"
    low_id = insert(ctx, 1, text)
    assert asyncio.run(deliver(ctx, low_id, 1, text, origin="original", msg=msg, sender_id=101)) == "terminal"
    assert ctx.db.get_tg_vacancy(low_id)["status"] == "low_match"
    monkeypatch.setattr(ctx.db, "tg_content_digested", lambda *_: True)
    dup_id = insert(ctx, 2, "Different duplicate post")
    assert asyncio.run(deliver(ctx, dup_id, 2, "Different duplicate post",
                               origin="original", msg=msg, sender_id=101)) == "terminal"
    resolve.assert_not_awaited()
    assert ctx.textgen.match_score.call_count == 1


def test_retry_skips_inflight_row(env):
    ctx = env
    vac_id = insert(ctx, 1, "Remote recruiter opening")
    monitor._inflight_ids.add(vac_id)
    asyncio.run(monitor._retry_pending(ctx, datetime.now(UTC)))
    assert ctx.db.get_tg_vacancy(vac_id)["status"] == "new"
    ctx.notifier.send.assert_not_awaited()


def test_retry_classification_failure_skips_newly_inflight_row(env, monkeypatch):
    ctx = env
    vac_id = insert(ctx, 1, "Remote recruiter opening")
    ctx.db.update_tg_vacancy(vac_id, relevance="error")
    before = ctx.db.get_tg_vacancy(vac_id)["retry_count"]

    async def classify(*_args):
        monitor._inflight_ids.add(vac_id)
        raise RuntimeError("classification failed")

    monkeypatch.setattr(monitor, "_classify", classify)
    asyncio.run(monitor._retry_pending(ctx, datetime.now(UTC)))
    row = ctx.db.get_tg_vacancy(vac_id)
    assert row["retry_count"] == before
    assert row["status"] == "new"


def test_duplicate_appearing_during_scoring_skips_resolve(env, monkeypatch):
    ctx = env
    text = "Remote recruiter vacancy with benefits"
    vac_id = insert(ctx, 1, text)
    digested = threading.Event()
    monkeypatch.setattr(ctx.db, "tg_content_digested", lambda *_: digested.is_set())

    def score(*_args):
        digested.set()
        return 80, "ok"

    ctx.textgen = NS(match_score=score)
    resolve = AsyncMock(return_value="@user101")
    monkeypatch.setattr(monitor, "_sender_username", resolve)
    msg = NS(sender=None, from_id=PeerUser(101))
    assert asyncio.run(deliver(ctx, vac_id, 1, text, origin="original",
                               msg=msg, sender_id=101)) == "terminal"
    resolve.assert_not_awaited()
    ctx.tg_client.get_entity.assert_not_awaited()
    assert ctx.db.get_tg_vacancy(vac_id)["status"] == "duplicate"


def test_precheck_duplicate_that_disappears_continues_delivery(env, monkeypatch, caplog):
    ctx = env
    text = "Remote recruiter opening"
    vac_id = insert(ctx, 1, text)
    monkeypatch.setattr(ctx.db, "tg_content_digested", Mock(side_effect=[True, False, False]))
    monkeypatch.setattr(ctx.db, "tg_similar_digested", lambda *_: False)
    monkeypatch.setattr(ctx.db, "tg_contained_digested", lambda *_: False)
    ctx.textgen = NS(match_score=Mock(return_value=(80, "ok")))
    with caplog.at_level(logging.WARNING):
        assert asyncio.run(deliver(ctx, vac_id, 1, text)) == "delivered"
    row = ctx.db.get_tg_vacancy(vac_id)
    assert row["status"] == "digested"
    assert row["match_score"] is not None
    assert row["retry_last_at"] is None
    ctx.textgen.match_score.assert_called_once()
    ctx.notifier.send.assert_awaited_once()
    assert "duplicate precheck changed" in caplog.text


def test_sender_cache_hit_does_not_wait_for_gate_lock(env):
    """Находка 5: кэшированный автор отдаётся ДО общего замка — не ждёт чужих резолвов."""
    ctx = env
    ctx.db.set_meta("tg_user_uname:101", "@cached")

    async def run():
        gate = gate_of(ctx)
        async with gate.session(ctx, "discovery"):        # замок занят «чужим» резолвом
            return await asyncio.wait_for(
                monitor._sender_username(ctx, NS(sender=None, from_id=PeerUser(101)), 101, None), 0.5)

    assert asyncio.run(run()) == "@cached"
    ctx.tg_client.get_entity.assert_not_awaited()
