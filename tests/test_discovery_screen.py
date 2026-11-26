
"""Discovery: ручной скрининг не берёт больше пачки (N1 — корень FloodWait),
стоп на флуде. Тиринг «годного» канала — в test_channel_value (v2)."""
from __future__ import annotations

import asyncio
import time
from types import SimpleNamespace

import pytest

import part_tg_monitor.discovery as discovery
from core.config import NegationCfg, TgMonitorCfg, TgResolveCfg
from core.db import DB
from part_tg_monitor.discovery import screen_candidates

# Ключи generic-гейта — из профилей (#148 п.2). Тестовые контексты здесь без профилей,
# поэтому по умолчанию подставляем профиль с ключом "recruiter".
_KW_PROFILES = {'p': SimpleNamespace(filter_keywords=['recruiter'], role_exclude=[])}


@pytest.fixture(autouse=True)
def _profile_keywords(monkeypatch):
    monkeypatch.setattr(discovery, 'gate_profiles', lambda _ctx: _KW_PROFILES)


def test_discovery_directions_all_profiles_without_fallback(caplog):
    from part_tg_monitor.screen_profile import _WARNED, discovery_directions, neutral_screen_profile

    hr = SimpleNamespace(direction='hr')
    product = SimpleNamespace(direction='product')
    unknown = SimpleNamespace(direction='', headline='', target_roles=[])
    app = SimpleNamespace(profiles={'lead': hr, 'pm': product}, profile=product,
                          cfg=SimpleNamespace(hashtag=SimpleNamespace(target_direction=None)))
    assert discovery_directions(app) == ['hr', 'product']
    app.profiles = {}
    assert discovery_directions(app) == ['product']
    app.profiles = {'lead': unknown, 'pm': product}
    assert discovery_directions(app) == ['product']
    app.profiles = {'lead': unknown}
    _WARNED.discard(())
    with caplog.at_level('WARNING'):
        assert neutral_screen_profile(discovery_directions(app)) is None
    assert 'No valid discovery screening directions' in caplog.text
    app.cfg.hashtag.target_direction = 'product'
    assert discovery_directions(app) == []


def test_neutral_screen_profiles_and_warn_once(caplog):
    from core.config import Profile
    from core.direction import MARKERS
    from core.text_gen import RELEVANCE_PROMPT, _matching_fields
    from part_tg_monitor.screen_profile import _WARNED, neutral_screen_profile

    original = Profile(
        target_sphere='Any HR or recruiting vacancy, any grade and work format, including mass hiring',
        relevant_examples=['Recruiter', 'Talent Acquisition', 'Sourcer', 'HRBP', 'HR generalist',
                           'HR manager', 'HRD', 'Compensation and Benefits', 'Learning and Development',
                           'HR Operations', 'People Operations', 'HRIS'],
        reject_examples=['Sales', 'Developer', 'Marketer', 'Designer', 'Accountant',
                         'Non-vacancy content such as salary surveys or industry news'])
    assert neutral_screen_profile(['hr']).model_dump() == original.model_dump()
    assert RELEVANCE_PROMPT.format(vacancy_text='vacancy', **_matching_fields(original)) == (
        RELEVANCE_PROMPT.format(vacancy_text='vacancy', **_matching_fields(neutral_screen_profile(['hr']))))
    for direction in MARKERS:
        assert len(neutral_screen_profile([direction]).relevant_examples) >= 6
    combined = neutral_screen_profile(['product', 'hr'])
    assert 'Product Manager' in combined.relevant_examples and 'Recruiter' in combined.relevant_examples
    assert 'Product Manager' not in combined.reject_examples and 'Recruiter' not in combined.reject_examples
    assert all(label in combined.target_sphere for label in ('Продукт', 'HR'))
    for invalid in ([], ['mixed'], ['other'], ['unknown']):
        _WARNED.discard(tuple(invalid))
        with caplog.at_level('WARNING'):
            assert neutral_screen_profile(invalid) is None
            assert neutral_screen_profile(invalid) is None
    assert caplog.text.count('No valid discovery screening directions') == 4


def test_all_directions_have_screening_roles():
    from core.direction import MARKERS
    from part_tg_monitor.screen_profile import _ROLES

    assert set(MARKERS) <= set(_ROLES)


def test_direction_without_screening_roles_is_not_screened(monkeypatch, caplog):
    from part_tg_monitor import screen_profile

    monkeypatch.setitem(screen_profile.MARKERS, 'new_direction', [])
    screen_profile._WARNED.discard(('new_direction',))
    with caplog.at_level('WARNING'):
        assert screen_profile.neutral_screen_profile(['new_direction']) is None
        assert screen_profile.neutral_screen_profile(['new_direction']) is None
    assert caplog.text.count('No valid discovery screening directions') == 1


@pytest.mark.parametrize('unknown', ['mixed', 'bogus'])
def test_neutral_screen_mixed_directions_warn_once_and_keep_known(unknown, caplog):
    from core.direction import MARKERS
    from part_tg_monitor.screen_profile import _WARNED, neutral_screen_profile

    key = ('product', unknown)
    _WARNED.discard(key)
    with caplog.at_level('WARNING'):
        profile = neutral_screen_profile(list(key))
        assert neutral_screen_profile(list(key)) == profile
    assert profile == neutral_screen_profile(['product'])
    assert len(profile.reject_examples) <= 2 * (len(MARKERS) - 1) + 1
    assert caplog.text.count('ignoring unknown codes') == 1


def _ctx(pool_n: int, monitoring: bool = True, flood_until: float = 0.0,
         daily_budget: int = 20):
    meta = {}
    db = SimpleNamespace(asked_limit=None, resolves_used=0, get_meta=meta.get,
                         set_meta=meta.__setitem__, log=lambda *a, **k: None)

    def get_candidates(status=None, limit=200):
        db.asked_limit = limit
        return [{"username": f"c{i}"} for i in range(min(pool_n, limit))]

    db.get_candidates = get_candidates
    db.get_screen_candidates = lambda _hashed, limit: get_candidates(limit=limit)
    old_get_candidates = db.get_screen_candidates
    db.get_screen_candidates = lambda hashed, limit: [
        {**row, "channel_id": None, "access_hash": None}
        for row in old_get_candidates(hashed, limit)]
    def reserve_resolve(_since, daily_cap, _username):
        if db.resolves_used >= min(daily_cap, daily_budget):
            return False, db.resolves_used
        db.resolves_used += 1
        return True, db.resolves_used

    db.reserve_discovery_screen_resolve = reserve_resolve
    dcfg = SimpleNamespace(max_candidates=150, resolve_fail_limit=3, screen_delay_seconds=[0, 0],
                           screen_resolve_daily_cap=daily_budget, screen_hashed_per_tick=8)
    app = SimpleNamespace(cfg=SimpleNamespace(discovery=dcfg, tg_monitor=TgMonitorCfg(),
                                              tg_resolve=TgResolveCfg(gap_seconds=[0, 0]),
                                              onboard=SimpleNamespace(aggregator_streak=5,
                                                  aggregator_link_hosts=[], aggregator_allow_channels=[]),
                                              general=SimpleNamespace(timezone="UTC")))
    return SimpleNamespace(app=app, db=db, monitoring_active=monitoring,
                           tg_flood_until=flood_until,
                           log=SimpleNamespace(info=lambda *args: None))


def test_manual_screen_respects_limit(monkeypatch):
    """limit=10 при пуле 50 -> резолвим ровно 10 (раньше None -> max_candidates=150)."""
    calls = []

    async def fake_screen(ctx, username):
        calls.append(username)
        return {"username": username, "status": "screened"}

    monkeypatch.setattr(discovery, "screen_channel", fake_screen)
    ctx = _ctx(pool_n=50)
    res = asyncio.run(screen_candidates(ctx, limit=10))
    assert ctx.db.asked_limit == 10
    assert len(calls) == 10
    assert len(res) == 10


def test_screen_stops_on_flood(monkeypatch):
    """Как только резолв упёрся в FloodWait — батч останавливается, не хаммерим дальше."""
    calls = []

    async def fake_screen(ctx, username):
        calls.append(username)
        if len(calls) == 3:
            return {"username": username, "status": "candidate", "flood": True}
        return {"username": username, "status": "screened"}

    monkeypatch.setattr(discovery, "screen_channel", fake_screen)
    ctx = _ctx(pool_n=50)
    res = asyncio.run(screen_candidates(ctx, limit=10))
    assert len(calls) == 3        # остановились на флуде
    assert len(res) == 2          # flood-результат в выдачу не попадает


def test_screen_candidates_share_daily_resolve_budget(monkeypatch):
    calls = []

    async def fake_screen(ctx, username):
        calls.append(username)
        return {"username": username, "status": "screened"}

    monkeypatch.setattr(discovery, "screen_channel", fake_screen)
    ctx = _ctx(pool_n=50, daily_budget=3)
    res = asyncio.run(screen_candidates(ctx, limit=10))
    assert len(calls) == 3
    assert len(res) == 3
    assert ctx.db.resolves_used == 3


def test_screen_skipped_during_active_backoff():
    """Пока активен FloodWait-бэкофф — резолв не делаем вовсе."""
    ctx = _ctx(pool_n=50, flood_until=time.monotonic() + 1000)
    res = asyncio.run(screen_candidates(ctx, limit=10))
    assert res == []


class _MetaDB:
    """In-memory заглушка meta-таблицы (similar-троттл персистит сюда)."""
    def __init__(self):
        self._m = {}

    def get_meta(self, key):
        return self._m.get(key)

    def set_meta(self, key, value):
        self._m[key] = value

    def reset_resolve_failures(self, _username):
        pass


def _similar_ctx(client, channels, flood_until=0.0):
    dcfg = SimpleNamespace(similar_source_cap=10, similar_every_hours=6)
    app = SimpleNamespace(cfg=SimpleNamespace(
        discovery=dcfg, tg_monitor=SimpleNamespace(call_timeout_seconds=30, channels=channels)))
    return SimpleNamespace(tg_client=client, db=_MetaDB(), app=app,
                           monitoring_active=True, tg_flood_until=flood_until,
                           log=SimpleNamespace(warning=lambda *a: None, info=lambda *a: None))


def test_similar_halts_and_sets_backoff_on_flood(monkeypatch):
    class FloodWaitError(Exception):
        seconds = 120

    class Client:
        calls = 0

        async def get_entity(self, channel):
            self.calls += 1
            raise FloodWaitError()

    async def no_sleep(_):
        return None
    monkeypatch.setattr(discovery.asyncio, "sleep", no_sleep)
    client = Client()
    ctx = _similar_ctx(client, ["@one", "@two", "@three"])

    result = asyncio.run(discovery.harvest_similar(ctx))

    assert result == {"checked": 0, "added": 0, "flood": True}
    assert client.calls == 1
    assert ctx.tg_flood_until > time.monotonic()


def test_similar_makes_no_requests_during_existing_flood():
    class Client:
        async def get_entity(self, _channel):
            raise AssertionError("must not resolve during FloodWait")

    ctx = _similar_ctx(Client(), ["@one"], flood_until=time.monotonic() + 1000)
    assert asyncio.run(discovery.harvest_similar(ctx)) == {
        "checked": 0, "added": 0, "skipped": True}


def test_similar_stops_if_backoff_starts_during_resolve():
    class Client:
        async def get_entity(self, _channel):
            ctx.tg_flood_until = time.monotonic() + 1000
            return object()
        async def __call__(self, _request):
            raise AssertionError("must not request recommendations during FloodWait")

    ctx = _similar_ctx(Client(), ["@one"])
    assert asyncio.run(discovery.harvest_similar(ctx)) == {
        "checked": 0, "added": 0, "skipped": True}


@pytest.mark.parametrize("cached", [False, True])
@pytest.mark.parametrize("verdict", [True, False, None])
@pytest.mark.parametrize("direction", ['hr', 'product', 'unknown'])
def test_screen_counts_generic_onsite_with_neutral_llm(monkeypatch, cached, verdict, direction, caplog):
    class FakeChannel:
        broadcast = True
        title = "Test"
        participants_count = 1000

    class Client:
        async def get_entity(self, _):
            return FakeChannel()

        async def get_messages(self, *_args, **_kwargs):
            return [SimpleNamespace(id=1, message="Vacancy: recruiter, mass hiring, onsite"),
                    SimpleNamespace(id=2, message="ordinary chatter")]

    class LLM:
        calls = []

        def relevance(self, text, profile):
            self.calls.append((text, profile))
            if verdict is None:
                raise TimeoutError("LLM unavailable")
            return verdict, "verdict"

    saved = {}
    monkeypatch.setattr(discovery, "Channel", FakeChannel)
    monkeypatch.setattr(discovery.channel_value, "count_domain_posts", lambda *_: 0)
    monkeypatch.setattr(discovery.channel_value, "value_score",
                        lambda **kw: float(kw["relevant_posts"]))
    monkeypatch.setattr(discovery.channel_value, "classify_tier", lambda *_: "skip")
    dcfg = SimpleNamespace(screen_posts=10, value_domain_keywords=[], value_relevant_full=5)
    filt = SimpleNamespace(negation=NegationCfg(), keywords=["recruiter"], stop_words=[], role_exclude=["mass hiring"],
                           require_remote=True)
    db = _MetaDB()
    db.update_candidate = lambda _u, **kw: saved.update(kw)
    llm = LLM()
    from part_tg_monitor import screen_profile
    screen_profile._WARNED.discard(())
    ctx = SimpleNamespace(
        app=SimpleNamespace(cfg=SimpleNamespace(
            tg_monitor=SimpleNamespace(call_timeout_seconds=30, filter=filt), discovery=dcfg,
            hashtag=SimpleNamespace(target_direction=None),
            onboard=SimpleNamespace(aggregator_streak=5, aggregator_link_hosts=[], aggregator_allow_channels=[])), profiles={},
            profile=SimpleNamespace(direction=direction, headline='', target_roles=[])),
        tg_client=Client(), textgen=llm, db=db,
        log=SimpleNamespace(warning=lambda *args: None),
    )
    if direction == 'hr':
        ctx.app.profiles = {
            'lead': SimpleNamespace(direction='hr'),
            'pm': SimpleNamespace(direction='product'),
        }

    peer = {"channel_id": 1, "access_hash": 2, "title": "Test", "subscribers": 1000}
    result = asyncio.run(discovery.screen_channel(ctx, "test_channel", peer if cached else None))

    if direction == 'unknown':
        assert llm.calls == []
        assert result == {"username": "test_channel", "status": "candidate", "retry": True}
        assert not saved
        return
    expected = discovery.neutral_screen_profile(['hr', 'product'] if direction == 'hr' else [direction])
    assert llm.calls == [("Vacancy: recruiter, mass hiring, onsite", expected)]
    assert llm.calls[0][1] is not ctx.app.profile
    if verdict is None:
        assert result == {"username": "test_channel", "status": "candidate", "retry": True}
        assert not saved
    else:
        assert result["status"] == "screened" and result["rate"] == (0.5 if verdict else 0)
        assert saved
        assert db.get_meta(discovery._SCREEN_RULES_KEY) <= saved["screened_at"]


@pytest.mark.parametrize("use_llm", [False, True])
def test_screen_caps_relevant_posts_and_keeps_full_sample_rate(monkeypatch, use_llm):
    class Client:
        async def get_messages(self, *_args, **_kwargs):
            return [SimpleNamespace(id=i, message=text) for i, text in enumerate((
                "chatter", "vacancy one", "vacancy two", "vacancy three"))]

    calls = []
    def relevance(text, _profile):
        calls.append(text)
        return True, "verdict"

    saved = {}
    db = _MetaDB()
    db.update_candidate = lambda _u, **kw: saved.update(kw)
    dcfg = SimpleNamespace(screen_posts=10, value_domain_keywords=[], value_relevant_full=2)
    ctx = SimpleNamespace(
        app=SimpleNamespace(cfg=SimpleNamespace(
            tg_monitor=SimpleNamespace(call_timeout_seconds=30, filter=object()), discovery=dcfg,
            onboard=SimpleNamespace(aggregator_streak=5, aggregator_link_hosts=[], aggregator_allow_channels=[])), profiles={},
            profile=SimpleNamespace(direction='hr')),
        tg_client=Client(), textgen=SimpleNamespace(relevance=relevance) if use_llm else None,
        db=db, log=SimpleNamespace(warning=lambda *args: None),
    )
    monkeypatch.setattr(discovery, "generic_vacancy", lambda text, *_: text.startswith("vacancy"))
    profile_calls = []
    original_profile = discovery.neutral_screen_profile

    def count_profile(directions):
        profile_calls.append(directions)
        return original_profile(directions)

    monkeypatch.setattr(discovery, 'neutral_screen_profile', count_profile)
    monkeypatch.setattr(discovery.channel_value, "value_score", lambda **kw: kw["relevant_posts"])
    monkeypatch.setattr(discovery.channel_value, "classify_tier", lambda *_: "auto")
    peer = {"channel_id": 1, "access_hash": 2, "title": "Test", "subscribers": 1000}

    result = asyncio.run(discovery.screen_channel(ctx, "test_channel", peer))

    assert result["status"] == "screened"
    assert (saved["relevant_posts"], saved["screened_posts"], saved["relevance_rate"]) == (2, 4, 0.5)
    assert calls == (["vacancy one", "vacancy two"] if use_llm else [])
    assert profile_calls == ([['hr']] if use_llm else [])


def test_auto_add_rescreens_old_and_missing_timestamps(tmp_path):
    db = DB(tmp_path / "discovery.sqlite")
    try:
        db.set_meta(discovery._SCREEN_RULES_KEY, "2026-01-02T00:00:00+00:00")
        for name, screened_at in [("old", "2026-01-01T00:00:00+00:00"),
                                  ("missing", None), ("new", "2026-01-03T00:00:00+00:00")]:
            db.add_candidate(name, "similar")
            db.update_candidate(name, status="screened", tier="auto", screened_at=screened_at)
        calls = []

        async def add(username):
            calls.append(username)
            return False

        ctx = _ctx(0)
        ctx.db, ctx.tg_add_channel = db, add
        ctx.app.cfg.discovery.auto_add_delay_seconds = [0, 0]
        ctx.app.cfg.discovery.auto_daily_cap = 0
        assert asyncio.run(discovery.add_auto_tier(ctx, limit=1)) == 0
        assert calls == ["new"]
        rows = {row["username"]: row for row in db.get_candidates()}
        assert all(rows[name]["status"] == "candidate" and rows[name]["tier"] is None
                   for name in ("old", "missing"))
        assert rows["new"]["status"] == "screened"
    finally:
        db.close()


def test_cached_retry_stops_screen_batch(monkeypatch):
    ctx = _ctx(0)
    ctx.db.get_screen_candidates = lambda *_: [
        {"username": name, "channel_id": 1, "access_hash": 2} for name in ("first", "second")]
    calls = []

    async def retry(_ctx, username, _row):
        calls.append(username)
        return {"username": username, "status": "candidate", "retry": True}

    monkeypatch.setattr(discovery, "screen_channel", retry)
    assert asyncio.run(screen_candidates(ctx)) == []
    assert calls == ["first"]


def test_message_flood_wait_keeps_candidate_validity_unknown(monkeypatch):
    class FloodWaitError(Exception):
        seconds = 300

    class FakeChannel:
        broadcast = True
        title = "Test"
        participants_count = 1000

    class Client:
        async def get_entity(self, _):
            return FakeChannel()

        async def get_messages(self, *_args, **_kwargs):
            raise FloodWaitError()

    updates = []
    monkeypatch.setattr(discovery, "Channel", FakeChannel)
    dcfg = SimpleNamespace(screen_posts=10)
    filt = SimpleNamespace()
    ctx = SimpleNamespace(
        app=SimpleNamespace(cfg=SimpleNamespace(
            tg_monitor=SimpleNamespace(call_timeout_seconds=30, filter=filt), discovery=dcfg,
            general=SimpleNamespace(timezone="UTC"), tg_resolve=TgResolveCfg(gap_seconds=[0, 0]))),
        tg_client=Client(), tg_flood_until=0.0, textgen=None,
        db=SimpleNamespace(update_candidate=lambda u, **kw: updates.append((u, kw)),
                           reset_resolve_failures=lambda _u: None,
                           get_meta=lambda _k: None, set_meta=lambda *_a: None, log=lambda *a, **k: None),
        log=SimpleNamespace(warning=lambda *args: None, info=lambda *args: None),
    )

    result = asyncio.run(discovery.screen_channel(ctx, "test_channel"))

    assert result == {"username": "test_channel", "status": "candidate", "flood": True}
    assert updates == []
    assert ctx.tg_flood_until > time.monotonic()


def test_transient_resolve_error_keeps_candidate(monkeypatch):
    class Client:
        async def get_entity(self, _):
            raise TimeoutError("temporary network issue")

    updates = []
    ctx = SimpleNamespace(
        app=SimpleNamespace(cfg=SimpleNamespace(
            tg_monitor=SimpleNamespace(call_timeout_seconds=30, filter=SimpleNamespace(
                keywords=[], stop_words=[], role_exclude=[])),
            discovery=SimpleNamespace(screen_posts=10, resolve_fail_limit=3),
            general=SimpleNamespace(timezone="UTC"), tg_resolve=TgResolveCfg(gap_seconds=[0, 0]))),
        tg_client=Client(), textgen=None,
        db=SimpleNamespace(update_candidate=lambda u, **kw: updates.append((u, kw)),
                           get_meta=lambda _k: None, set_meta=lambda *_a: None, log=lambda *a, **k: None),
        log=SimpleNamespace(warning=lambda *args: None, info=lambda *args: None),
    )

    result = asyncio.run(discovery.screen_channel(ctx, "test_channel"))

    assert result == {"username": "test_channel", "status": "candidate", "retry": True, "network": True}
    assert updates == []


def test_hung_screen_fetch_is_transient(monkeypatch):
    monkeypatch.setattr(discovery, 'gate_profiles', lambda ctx: _KW_PROFILES)
    class Client:
        async def get_messages(self, *args, **kwargs):
            await asyncio.Event().wait()
    updates = []
    ctx = SimpleNamespace(
        app=SimpleNamespace(cfg=SimpleNamespace(
            tg_monitor=SimpleNamespace(filter=object(), call_timeout_seconds=0.03),
            discovery=SimpleNamespace(screen_posts=10))),
        tg_client=Client(), textgen=None,
        db=SimpleNamespace(update_candidate=lambda *a, **kw: updates.append(kw)),
        log=SimpleNamespace(warning=lambda *a, **kw: None))
    peer = {'channel_id': 1, 'access_hash': 2, 'title': 'Test', 'subscribers': 100}
    result = asyncio.run(discovery.screen_channel(ctx, 'test_channel', peer))
    assert result['status'] == 'candidate' and result['deferred']
    assert all('status' not in update for update in updates)


def test_recommendation_peer_insert_and_backfill(tmp_path):
    db = DB(tmp_path / "discovery.sqlite")
    try:
        db.add_candidate("old", "snowball")
        chats = [SimpleNamespace(username="old", id=10, access_hash=11, broadcast=True),
                 SimpleNamespace(username="new", id=20, access_hash=21, broadcast=True)]
        ctx = SimpleNamespace(db=db)
        assert discovery._ingest_recommendations(ctx, SimpleNamespace(chats=chats), set(), "src") == 1
        rows = {r["username"]: r for r in db.get_candidates()}
        assert (rows["old"]["channel_id"], rows["old"]["access_hash"]) == (10, 11)
        assert (rows["new"]["channel_id"], rows["new"]["access_hash"]) == (20, 21)
        assert discovery._ingest_recommendations(ctx, SimpleNamespace(chats=chats), set(), "src") == 0
    finally:
        db.close()


def test_screen_batches_prioritize_peers_without_starving_resolves(tmp_path):
    db = DB(tmp_path / "discovery.sqlite")
    try:
        db.add_candidate("resolve", "snowball")
        for i in range(4):
            db.add_candidate(f"peer{i}", "similar", channel_id=i, access_hash=i)
        rows = db.get_screen_candidates(2, 1)
        assert len(rows) == 3
        assert all(row["access_hash"] is not None for row in rows[:2])
        assert rows[2]["username"] == "resolve"
    finally:
        db.close()


def test_screen_batch_order_and_deferred_rotation(tmp_path, monkeypatch):
    db = DB(tmp_path / "discovery.sqlite")
    try:
        for name in ("first", "second", "third"):
            db.add_candidate(name, "similar", channel_id=1, access_hash=2)
        for name in ("low", "high"):
            db.add_candidate(name, "snowball")
        db.update_candidate("low", relevance_rate=0.2, subscribers=1000)
        db.update_candidate("high", relevance_rate=0.8, subscribers=1)
        for index, name in enumerate(("first", "second", "third")):
            db.conn.execute("UPDATE discovered_channels SET first_seen=? WHERE username=?",
                            (f"2026-01-0{index + 1}", name))
        db.conn.commit()
        ctx = SimpleNamespace(db=db, log=SimpleNamespace(warning=lambda *args: None))
        monkeypatch.setattr(discovery, "utcnow_iso", lambda: "2026-02-01")
        discovery._defer_cached_peer(ctx, "first", TimeoutError())
        rows = db.get_screen_candidates(3, 2)
        assert [row["username"] for row in rows] == ["second", "third", "first", "high", "low"]
        assert rows[2]["screened_at"] == "2026-02-01"
        assert rows[2]["status"] == "candidate"
        assert [row["username"] for row in db.get_screen_candidates(1, 0)] == ["second"]
    finally:
        db.close()


def test_cached_screen_and_rejection_fallback(tmp_path, monkeypatch):
    class Client:
        reject = False
        resolves = 0

        async def get_entity(self, _username):
            self.resolves += 1
            raise TimeoutError()

        async def get_messages(self, peer, **_kwargs):
            assert isinstance(peer, discovery.InputPeerChannel)
            if self.reject:
                raise ValueError("stale peer")
            return []

    db = DB(tmp_path / "discovery.sqlite")
    try:
        db.add_candidate("peer", "similar", title="Peer", subscribers=100,
                         channel_id=10, access_hash=11)
        ctx = _ctx(0)
        ctx.db = db
        ctx.tg_client = Client()
        ctx.textgen = None
        ctx.log.warning = lambda *args: None
        ctx.app.cfg.tg_monitor = SimpleNamespace(filter=SimpleNamespace(), call_timeout_seconds=30)
        ctx.app.cfg.discovery.screen_posts = 10
        ctx.app.cfg.discovery.value_domain_keywords = []
        monkeypatch.setattr(discovery.channel_value, "count_domain_posts", lambda *_: 0)
        monkeypatch.setattr(discovery.channel_value, "value_score", lambda **_: 1)
        monkeypatch.setattr(discovery.channel_value, "classify_tier", lambda *_: "auto")
        assert len(asyncio.run(screen_candidates(ctx, limit=1))) == 1
        assert ctx.tg_client.resolves == 0
        assert db.discovery_screen_resolves_since("2000") == 0
        db.update_candidate("peer", status="candidate")
        # Reject before scoring, then retry via username on the next batch.
        ctx.tg_client.reject = True
        assert asyncio.run(screen_candidates(ctx, limit=1)) == []
        row = db.get_candidates()[0]
        assert row["status"] == "candidate" and row["access_hash"] is None
        assert ctx.tg_client.resolves == 0
        assert db.discovery_screen_resolves_since("2000") == 0
        asyncio.run(screen_candidates(ctx, limit=1))
        assert ctx.tg_client.resolves == 1
        assert db.discovery_screen_resolves_since("2000") == 1
    finally:
        db.close()


def test_cached_screen_flood_preserves_peer_and_budget(tmp_path):
    class FloodWaitError(Exception):
        seconds = 300

    class Client:
        async def get_entity(self, _):
            raise AssertionError("cached peer must not resolve")

        async def get_messages(self, *_args, **_kwargs):
            raise FloodWaitError()

    db = DB(tmp_path / "discovery.sqlite")
    try:
        db.add_candidate("peer", "similar", subscribers=100, channel_id=10, access_hash=11)
        ctx = _ctx(0)
        ctx.db = db
        ctx.tg_client = Client()
        ctx.textgen = None
        ctx.log.warning = lambda *args: None
        ctx.app.cfg.tg_monitor = SimpleNamespace(filter=SimpleNamespace(), call_timeout_seconds=30)
        ctx.app.cfg.discovery.screen_posts = 10
        assert asyncio.run(screen_candidates(ctx, limit=1)) == []
        assert db.get_candidates()[0]["access_hash"] == 11
        assert db.discovery_screen_resolves_since("2000") == 0
        assert ctx.tg_flood_until > time.monotonic()
    finally:
        db.close()


@pytest.mark.parametrize("error_name", ["PeerIdInvalidError", "ChannelInvalidError",
                                        "ChannelPrivateError", "ValueError", "TypeError"])
@pytest.mark.parametrize("stage", ["build", "subscribers", "messages"])
def test_cached_peer_rejection_is_remembered(tmp_path, monkeypatch, error_name, stage):
    error_type = {"ValueError": ValueError, "TypeError": TypeError}.get(error_name)
    error_type = error_type or type(error_name, (Exception,), {})
    original_peer = discovery.InputPeerChannel

    def build_peer(*args):
        if stage == "build":
            raise error_type()
        return original_peer(*args)

    class Client:
        async def __call__(self, _request):
            raise error_type()

        async def get_messages(self, *_args, **_kwargs):
            raise error_type()

    monkeypatch.setattr(discovery, "InputPeerChannel", build_peer)
    db = DB(tmp_path / "discovery.sqlite")
    try:
        db.add_candidate("peer", "similar", subscribers=None if stage == "subscribers" else 100,
                         channel_id=10, access_hash=11)
        ctx = _ctx(0)
        ctx.db, ctx.tg_client = db, Client()
        ctx.textgen = None
        ctx.log.warning = lambda *args: None
        ctx.app.cfg.tg_monitor = SimpleNamespace(filter=SimpleNamespace(), call_timeout_seconds=30)
        ctx.app.cfg.discovery.screen_posts = 10
        assert asyncio.run(screen_candidates(ctx, limit=0)) == []
        row = db.get_candidates()[0]
        assert row["status"] == "candidate"
        assert row["channel_id"] is None and row["access_hash"] is None
        assert row["peer_rejected_at"] is not None
        db.add_candidate("peer", "similar", channel_id=10, access_hash=11)
        assert db.get_candidates()[0]["access_hash"] is None
    finally:
        db.close()


def test_cached_transient_error_continues_batch(tmp_path, monkeypatch):
    class Client:
        async def get_messages(self, peer, **_kwargs):
            if peer.channel_id == 10:
                raise TimeoutError()
            return []

    monkeypatch.setattr(discovery.channel_value, "count_domain_posts", lambda *_: 0)
    monkeypatch.setattr(discovery.channel_value, "value_score", lambda **_: 1)
    monkeypatch.setattr(discovery.channel_value, "classify_tier", lambda *_: "auto")
    db = DB(tmp_path / "discovery.sqlite")
    try:
        db.add_candidate("first", "similar", subscribers=200, channel_id=10, access_hash=11)
        db.add_candidate("second", "similar", subscribers=100, channel_id=20, access_hash=21)
        ctx = _ctx(0)
        ctx.db, ctx.tg_client, ctx.textgen = db, Client(), None
        warnings = []
        ctx.log.warning = lambda *args: warnings.append(args)
        ctx.app.cfg.tg_monitor = SimpleNamespace(filter=SimpleNamespace(), call_timeout_seconds=30)
        ctx.app.cfg.discovery.screen_posts = 10
        ctx.app.cfg.discovery.value_domain_keywords = []
        results = asyncio.run(screen_candidates(ctx, limit=0))
        rows = {row["username"]: row for row in db.get_candidates(status=None)}
        assert warnings and rows["first"]["status"] == "candidate"
        assert rows["first"]["access_hash"] == 11
        assert [result["username"] for result in results] == ["second"]
    finally:
        db.close()


def test_username_success_refreshes_rejected_peer(tmp_path, monkeypatch):
    class FakeChannel:
        broadcast = True
        id = 30
        access_hash = 31
        title = "Fresh"
        participants_count = 100

    class Client:
        async def get_entity(self, _username):
            return FakeChannel()

        async def get_messages(self, *_args, **_kwargs):
            return []

    monkeypatch.setattr(discovery, "Channel", FakeChannel)
    monkeypatch.setattr(discovery.channel_value, "count_domain_posts", lambda *_: 0)
    monkeypatch.setattr(discovery.channel_value, "value_score", lambda **_: 1)
    monkeypatch.setattr(discovery.channel_value, "classify_tier", lambda *_: "auto")
    db = DB(tmp_path / "discovery.sqlite")
    try:
        db.add_candidate("peer", "similar")
        db.update_candidate("peer", peer_rejected_at="2026-01-01")
        ctx = _ctx(0)
        ctx.db, ctx.tg_client, ctx.textgen = db, Client(), None
        ctx.app.cfg.tg_monitor = SimpleNamespace(filter=SimpleNamespace(), call_timeout_seconds=30)
        ctx.app.cfg.discovery.screen_posts = 10
        ctx.app.cfg.discovery.value_domain_keywords = []
        assert asyncio.run(screen_candidates(ctx, limit=1))[0]["status"] == "screened"
        row = db.get_candidates(status=None)[0]
        assert (row["channel_id"], row["access_hash"], row["peer_rejected_at"]) == (30, 31, None)
    finally:
        db.close()


def test_recommendations_cache_only_broadcast_channels(tmp_path):
    db = DB(tmp_path / "discovery.sqlite")
    try:
        chats = [SimpleNamespace(username="channel", id=1, access_hash=2, broadcast=True),
                 SimpleNamespace(username="group", id=3, access_hash=4, megagroup=True),
                 SimpleNamespace(username="both", id=5, access_hash=6, broadcast=True, megagroup=True),
                 SimpleNamespace(username="chat", id=7, access_hash=8)]
        discovery._ingest_recommendations(SimpleNamespace(db=db), SimpleNamespace(chats=chats), set(), "src")
        rows = {row["username"]: row for row in db.get_candidates()}
        assert (rows["channel"]["channel_id"], rows["channel"]["access_hash"]) == (1, 2)
        for name in ("group", "both", "chat"):
            assert rows[name]["channel_id"] is None and rows[name]["access_hash"] is None
    finally:
        db.close()


def test_screen_deferred_without_profile_keywords_before_resolve(monkeypatch):
    """Нет filter_keywords ни у одного профиля: скрининг откладывается до резолва
    (класс B, анти-бан: не тратим get_entity и не пишем «нерелевантен»)."""
    from core.scoring import gate_profiles
    monkeypatch.setattr(discovery, 'gate_profiles', gate_profiles)   # реальные профили контекста

    class Client:
        async def get_entity(self, _):
            raise AssertionError("must not resolve")

    updates = []
    ctx = SimpleNamespace(
        app=SimpleNamespace(cfg=SimpleNamespace(
            tg_monitor=SimpleNamespace(call_timeout_seconds=30, filter=SimpleNamespace(stop_words=[])),
            discovery=SimpleNamespace(screen_posts=10)), profiles={},
            profile=SimpleNamespace(filter_keywords=[], role_exclude=[])),
        tg_client=Client(),
        db=SimpleNamespace(update_candidate=lambda u, **kw: updates.append((u, kw)),
                           reset_resolve_failures=lambda _u: None),
        log=SimpleNamespace(warning=lambda *args: None),
    )
    result = asyncio.run(discovery.screen_channel(ctx, "test_channel"))
    assert result == {"username": "test_channel", "status": "candidate", "retry": True}
    assert updates == []

    batch = _ctx(3)
    batch.app.profile = SimpleNamespace(filter_keywords=[])
    batch.app.profiles = {}
    batch.log = SimpleNamespace(info=lambda *a: None, warning=lambda *a: None)
    assert asyncio.run(screen_candidates(batch)) == []
    assert batch.db.resolves_used == 0


def test_screen_deferred_without_direction_before_network_and_budget(monkeypatch):
    from unittest.mock import AsyncMock, Mock

    from core.scoring import gate_profiles

    monkeypatch.setattr(discovery, 'gate_profiles', gate_profiles)
    ctx = _ctx(3)
    ctx.app.cfg.tg_monitor = SimpleNamespace(filter=SimpleNamespace(), call_timeout_seconds=30)
    ctx.app.profiles = {}
    ctx.app.profile = SimpleNamespace(
        direction='', headline='', target_roles=[], filter_keywords=['recruiter'], role_exclude=[])
    ctx.textgen = Mock()
    ctx.tg_client = SimpleNamespace(get_entity=AsyncMock(), get_messages=AsyncMock())
    ctx.log = SimpleNamespace(info=Mock(), warning=Mock())
    reserve = Mock(wraps=ctx.db.reserve_discovery_screen_resolve)
    ctx.db.reserve_discovery_screen_resolve = reserve
    result = asyncio.run(discovery.screen_channel(ctx, 'test_channel'))
    assert result == {'username': 'test_channel', 'status': 'candidate', 'retry': True}
    ctx.log.warning.assert_called_once_with(
        '[discovery] %s screening deferred: no profile direction', 'test_channel')
    ctx.tg_client.get_entity.assert_not_awaited()
    ctx.tg_client.get_messages.assert_not_awaited()
    reserve.assert_not_called()

    ctx.log.warning.reset_mock()
    assert asyncio.run(screen_candidates(ctx)) == []
    ctx.log.warning.assert_called_once_with('[discovery] screening skipped: no profile direction')
    ctx.tg_client.get_entity.assert_not_awaited()
    ctx.tg_client.get_messages.assert_not_awaited()
    reserve.assert_not_called()


# ---- #178 / B96: ValueError от get_entity и вечный повтор резолва ----

def _not_occupied_value_error(username):
    class UsernameNotOccupiedError(Exception):
        pass
    err = ValueError(f'No user has "{username}" as username')
    err.__cause__ = UsernameNotOccupiedError()
    return err


@pytest.mark.parametrize("error,permanent", [
    (_not_occupied_value_error("mpcstart"), True),
    (ValueError('Cannot find any entity corresponding to "mpcstart"'), True),
    (ValueError('Cannot find any entity corresponding to "other"'), False),
    (ValueError('Request was unsuccessful 5 time(s)'), False),
    (ValueError('about "mpcstart" Cannot find any entity corresponding to "mpcstart"'), False),
    (ValueError('No user has "mpcstart" as username'), False),   # без __cause__ — не доверяем тексту
    (ConnectionError("boom"), False),
])
def test_is_permanent_resolve_error(error, permanent):
    assert discovery.is_permanent_resolve_error(error, "mpcstart") is permanent


def _resolve_ctx(tmp_path, error, limit=3):
    class Client:
        async def get_entity(self, _):
            raise error

    db = DB(tmp_path / "d.sqlite")
    db.add_candidate("mpcstart", source="snowball")
    ctx = SimpleNamespace(
        app=SimpleNamespace(cfg=SimpleNamespace(
            tg_monitor=SimpleNamespace(call_timeout_seconds=30, filter=SimpleNamespace(stop_words=[])),
            discovery=SimpleNamespace(screen_posts=10, resolve_fail_limit=limit)),
            profiles={}, profile=SimpleNamespace(filter_keywords=[], role_exclude=[])),
        tg_client=Client(), textgen=None, db=db,
        log=SimpleNamespace(warning=lambda *a: None),
    )
    return ctx, db


def test_value_error_username_missing_is_invalid(tmp_path):
    ctx, db = _resolve_ctx(tmp_path, _not_occupied_value_error("mpcstart"))
    try:
        res = asyncio.run(discovery.screen_channel(ctx, "mpcstart"))
        assert res["status"] == "invalid"
        assert db.count_candidates("invalid") == 1
    finally:
        db.close()


def test_network_error_not_counted_and_stops_batch(tmp_path):
    ctx, db = _resolve_ctx(tmp_path, ConnectionError("net"), limit=1)
    try:
        for _ in range(3):
            res = asyncio.run(discovery.screen_channel(ctx, "mpcstart"))
            assert res == {"username": "mpcstart", "status": "candidate", "retry": True, "network": True}
        assert db.record_resolve_failure("x") == 1   # у mpcstart журнал пуст: счётчик не рос
        assert db.count_candidates("candidate") == 1
    finally:
        db.close()


def test_non_network_transient_defers_then_invalid_at_limit(tmp_path):
    ctx, db = _resolve_ctx(tmp_path, ValueError("Request was unsuccessful 5 time(s)"), limit=3)
    try:
        for _ in range(2):
            res = asyncio.run(discovery.screen_channel(ctx, "mpcstart"))
            assert res == {"username": "mpcstart", "status": "candidate", "deferred": True}
        assert db.count_candidates("candidate") == 1
        res = asyncio.run(discovery.screen_channel(ctx, "mpcstart"))
        assert res["status"] == "invalid" and "3 сбоев" in res["reason"]
        assert db.count_candidates("invalid") == 1
    finally:
        db.close()


def test_flood_wait_resolve_not_counted_as_failure(tmp_path, monkeypatch):
    class FloodWaitError(Exception):
        seconds = 300
    ctx, db = _resolve_ctx(tmp_path, FloodWaitError())
    monkeypatch.setattr(discovery, "set_flood_backoff", lambda *_: None)
    try:
        res = asyncio.run(discovery.screen_channel(ctx, "mpcstart"))
        assert res == {"username": "mpcstart", "status": "candidate", "flood": True}
        assert db.record_resolve_failure("x") == 1
        assert db.count_candidates("candidate") == 1
    finally:
        db.close()


def test_successful_resolve_resets_fail_counter(tmp_path):
    db = DB(tmp_path / "d.sqlite")
    try:
        assert db.record_resolve_failure("a") == 1
        assert db.record_resolve_failure("a") == 2
        db.reset_resolve_failures("a")
        assert db.record_resolve_failure("a") == 1
        # без несброшенных сбоев отметка успеха не раздувает журнал
        db.reset_resolve_failures("b")
        assert db.conn.execute("SELECT COUNT(*) FROM action_log WHERE target='b'").fetchone()[0] == 0
    finally:
        db.close()


def test_failed_candidate_goes_to_queue_tail_and_returns_after_reset(tmp_path):
    db = DB(tmp_path / "d.sqlite")
    try:
        db.add_candidate("bad", source="snowball")
        db.add_candidate("good", source="snowball")
        db.update_candidate("bad", relevance_rate=0.9)
        db.update_candidate("good", relevance_rate=0.1)
        order = lambda: [r["username"] for r in db.get_screen_candidates(0, 10)]   # noqa: E731
        assert order() == ["bad", "good"]
        db.record_resolve_failure("bad")
        assert order() == ["good", "bad"]
        db.reset_resolve_failures("bad")
        assert order() == ["bad", "good"]
    finally:
        db.close()


def test_deferred_candidate_does_not_stop_batch(monkeypatch):
    ctx = _ctx(0)
    ctx.db.get_screen_candidates = lambda *_: [
        {"username": n, "channel_id": None, "access_hash": None} for n in ("first", "second")]
    calls = []

    async def fake(_ctx, username, _row=None):
        calls.append(username)
        if username == "first":
            return {"username": username, "status": "candidate", "deferred": True}
        return {"username": username, "status": "screened"}

    monkeypatch.setattr(discovery, "screen_channel", fake)
    assert len(asyncio.run(screen_candidates(ctx))) == 1
    assert calls == ["first", "second"]


def test_telethon_canary_not_found_messages():
    """Канарейка: реальный telethon из venv бросает ValueError, который мы считаем постоянным.
    Упадёт при смене формулировок/структуры в обновлённом Telethon."""
    from telethon import errors, types
    from telethon.client.users import UserMethods

    class Session:
        def get_input_entity(self, _):
            raise ValueError("not in cache")

    def stub(result):
        class Stub:
            session = Session()

            async def __call__(self, _request):
                if isinstance(result, Exception):
                    raise result
                return result
        return Stub()

    resolved = types.contacts.ResolvedPeer(peer=types.PeerChannel(1), chats=[], users=[])
    for result in (errors.UsernameNotOccupiedError(request=None), resolved):
        with pytest.raises(ValueError) as exc:
            asyncio.run(UserMethods._get_entity_from_string(stub(result), "mpcstart"))
        assert discovery.is_permanent_resolve_error(exc.value, "mpcstart"), str(exc.value)


_FAIL_INDEX = "ix_action_log_module_action_target"


def _index_names(db):
    return {r["name"] for r in db.conn.execute("PRAGMA index_list(action_log)")}


def test_action_log_target_index_created_and_migration_idempotent(tmp_path):
    path = tmp_path / "m.sqlite"
    db = DB(path)
    assert _FAIL_INDEX in _index_names(db)
    db.close()
    # уже существующая БД без индекса (апгрейд) + повторный старт без ошибок
    db = DB(path)
    db.conn.execute(f"DROP INDEX {_FAIL_INDEX}")
    db.conn.commit()
    assert _FAIL_INDEX not in _index_names(db)
    db.close()
    db = DB(path)
    assert _FAIL_INDEX in _index_names(db)
    db.close()
    DB(path).close()


def test_resolve_fail_queries_use_action_log_index(tmp_path):
    db = DB(tmp_path / "q.sqlite")
    try:
        db.add_candidate("a", source="snowball")
        db.record_resolve_failure("a")
        plans = []
        fail_sql = ("SELECT COUNT(*) FROM action_log WHERE module='discovery' AND action='resolve_fail' "
                    "AND target=? AND id > COALESCE((SELECT MAX(id) FROM action_log "
                    "WHERE module='discovery' AND action='resolve_ok' AND target=?), 0)")
        plans.append(db.conn.execute("EXPLAIN QUERY PLAN " + fail_sql, ("a", "a")).fetchall())
        plans.append(db.conn.execute(
            "EXPLAIN QUERY PLAN SELECT 1 WHERE EXISTS(SELECT 1 FROM action_log WHERE module='discovery' "
            "AND action='resolve_fail' AND target=? AND id > COALESCE((SELECT MAX(id) FROM action_log "
            "WHERE module='discovery' AND action='resolve_ok' AND target=?), 0))", ("a", "a")).fetchall())
        plans.append(db.conn.execute(
            "EXPLAIN QUERY PLAN SELECT * FROM discovered_channels WHERE status='candidate' "
            f"ORDER BY {discovery_db_last_fail()} IS NOT NULL", ()).fetchall())
        for plan in plans:
            details = " | ".join(r["detail"] for r in plan)
            assert "SCAN action_log" not in details, details
            assert _FAIL_INDEX in details, details
    finally:
        db.close()


def discovery_db_last_fail():
    from core.db import _LAST_RESOLVE_FAIL
    return _LAST_RESOLVE_FAIL


# ---- второй заход (находки ревью 3, 4): гейт и скрининг кандидатов ----
def test_exhausted_gate_budget_still_screens_hashed_candidates_but_not_username_resolves(monkeypatch):
    from core.resolve_gate import _day_key
    calls = []

    async def fake_screen(ctx, username, row=None):
        calls.append((username, row is not None))
        return {"username": username, "status": "screened"}

    monkeypatch.setattr(discovery, "screen_channel", fake_screen)
    ctx = _ctx(pool_n=4)
    old = ctx.db.get_screen_candidates
    ctx.db.get_screen_candidates = lambda h, limit: [
        {**row, "channel_id": 1 if i % 2 == 0 else None, "access_hash": 2 if i % 2 == 0 else None}
        for i, row in enumerate(old(h, limit))]
    ctx.db.set_meta(_day_key(ctx), str(ctx.app.cfg.tg_resolve.daily_cap))   # общий бюджет гейта исчерпан
    asyncio.run(screen_candidates(ctx, limit=10))
    assert [hashed for _u, hashed in calls] == [True, True]    # peer есть — сеть не нужна — идут; по юзернейму — нет
    assert ctx.db.resolves_used == 0                           # под-бюджет discovery не тронут


def test_gate_denial_refunds_discovery_sub_budget(monkeypatch):
    released = []

    async def fake_screen(ctx, username, row=None):
        return {"username": username, "status": "candidate", "retry": True, "gate": True}

    monkeypatch.setattr(discovery, "screen_channel", fake_screen)
    ctx = _ctx(pool_n=3)
    ctx.db.release_discovery_screen_resolve = released.append
    asyncio.run(screen_candidates(ctx, limit=10))
    assert released == ["c0"]                                  # резерв возвращён, батч остановлен


def test_release_discovery_screen_resolve_removes_only_latest_started(tmp_path):
    db = DB(tmp_path / "rel.sqlite")
    try:
        assert db.reserve_discovery_screen_resolve("2000-01-01", 5, "a")[0]
        assert db.reserve_discovery_screen_resolve("2000-01-01", 5, "a")[0]
        db.release_discovery_screen_resolve("a")
        assert db.discovery_screen_resolves_since("2000-01-01") == 1
        db.release_discovery_screen_resolve("nobody")
        assert db.discovery_screen_resolves_since("2000-01-01") == 1
    finally:
        db.close()
