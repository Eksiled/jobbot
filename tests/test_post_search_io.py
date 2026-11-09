import asyncio
import logging
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

from core.config import PostSearchDiscoveryCfg
from core.db import DB
from part_tg_monitor import post_search_io as io
from part_tg_monitor.post_search import build_card


class FakeDB:
    def __init__(self):
        self.meta = {}
        self.actions = []
        self.enqueued = []
        self.catalog = []

    def get_meta(self, key):
        return self.meta.get(key)

    def set_meta(self, key, value):
        self.meta[key] = value

    def log(self, module, action, **kwargs):
        self.actions.append((module, action, kwargs))

    def post_search_action_count_since(self, action, since):
        return sum(entry[1] == action for entry in self.actions)

    def insert_hashtag_catalog_channel(self, name, **fields):
        self.catalog.append((name, fields))

    def onboard_enqueue_with_peer(self, rows):
        self.enqueued.extend(rows)
        return len(rows)


def context():
    cfg = SimpleNamespace(post_search=PostSearchDiscoveryCfg(page_delay_seconds=[0, 0]),
                          general=SimpleNamespace(timezone='UTC'))
    return SimpleNamespace(db=FakeDB(), app=SimpleNamespace(cfg=cfg),
                           tg_onboard_lock=asyncio.Lock(), log=logging.getLogger(__name__),
                           notifier=SimpleNamespace(send=AsyncMock()))


def stats():
    return dict(queries=0, pages=0, posts=0, remains_before=None, remains_after=None)


def page(date):
    chat = SimpleNamespace(id=1, access_hash=2, username='example', title='HR', broadcast=True)
    msg = SimpleNamespace(id=5, peer_id=SimpleNamespace(channel_id=1), date=date,
                          views=100, message='Вакансия рекрутер')
    return SimpleNamespace(messages=[msg], chats=[chat], next_rate=1)


def test_quota_zero_stops_before_search(monkeypatch):
    async def scenario():
        ctx = context()
        monkeypatch.setattr(io, '_check_remains_locked', AsyncMock(return_value=0))
        client = AsyncMock()
        rows, stop = await io.search_query(ctx, client, 'рекрутер', stats())
        assert not rows and stop == 'quota'
        client.assert_not_awaited()

    asyncio.run(scenario())


def test_paid_guard_stops_first_page(monkeypatch):
    async def scenario():
        ctx = context()
        monkeypatch.setattr(io, '_check_remains_locked', AsyncMock(side_effect=[10, 8]))
        client = AsyncMock(return_value=page(datetime.now(UTC)))
        _, stop = await io.search_query(ctx, client, 'рекрутер', stats())
        assert stop == 'paid' and ctx.db.get_meta('post_search_paid_guard')
        assert client.await_count == 1
        ctx.notifier.send.assert_awaited_once()

    asyncio.run(scenario())


def test_paging_stops_on_oldest_post(monkeypatch):
    async def scenario():
        ctx = context()
        monkeypatch.setattr(io, '_check_remains_locked', AsyncMock(side_effect=[10, 9]))
        client = AsyncMock(return_value=page(datetime.now(UTC) - timedelta(days=61)))
        counts = stats()
        rows, stop = await io.search_query(ctx, client, 'рекрутер', counts)
        assert stop is None and client.await_count == 1
        assert not rows and counts['posts'] == 0

    asyncio.run(scenario())


def test_flood_stops_and_sets_backoff(monkeypatch):
    async def scenario():
        ctx = context()
        monkeypatch.setattr(io, '_check_remains_locked', AsyncMock(side_effect=RuntimeError('flood')))
        monkeypatch.setattr(io, 'flood_seconds', lambda exc: 42)
        backoff = []
        monkeypatch.setattr(io, 'set_flood_backoff', lambda ctx, seconds: backoff.append(seconds))
        _, stop = await io.search_query(ctx, AsyncMock(), 'рекрутер', stats())
        assert stop == 'flood' and backoff == [42]

    asyncio.run(scenario())


def test_choices_persist_peer_and_rejection():
    async def scenario():
        ctx = context()
        candidate = dict(username='example', peer_id=1, access_hash=2, title='HR',
                         posts_in_preview=3, hr_vacancy_share=0.5, avg_views=100)
        io._save_json(ctx, 'post_search_pending', {'example': candidate, 'other': candidate})
        assert await io.handle_post_search_choice(ctx, 'add', 'example') == 'добавлен в чтение'
        assert ctx.db.enqueued == [('example', 50.0, 1, 2)]
        assert ctx.db.catalog[0][1]['source'] == 'tg_post_search'
        await io.handle_post_search_choice(ctx, 'no', 'other')
        assert io._read_json(ctx, 'post_search_rejected', list) == ['other']
        assert not io._read_json(ctx, 'post_search_pending', dict)

    asyncio.run(scenario())


def test_card_escapes_text_and_has_owner_choice_buttons():
    candidate = dict(username='example', title='<HR>', distinct_queries=2, hits=3,
                     hr_vacancy_share=0.5, remote_share=0, ad_share=0,
                     last_post_date='2026-11-10', language='ru', examples=['<job>'])
    text, buttons = build_card([candidate])
    assert '&lt;HR&gt;' in text and '&lt;job&gt;' in text
    assert 'язык: ru' in text
    assert buttons[0][0][1] == 'psd:add:example'
    assert buttons[0][1][1] == 'psd:no:example'

def test_later_page_quota_drop_triggers_guard(monkeypatch):
    async def scenario():
        ctx = context()
        monkeypatch.setattr(io, '_check_remains_locked', AsyncMock(side_effect=[10, 9, 9, 8]))
        client = AsyncMock(return_value=page(datetime.now(UTC)))
        _, stop = await io.search_query(ctx, client, 'рекрутер', stats())
        assert stop == 'paid' and client.await_count == 2
        assert ctx.db.get_meta('post_search_paid_guard') == 'paid'

    asyncio.run(scenario())


def test_quota_changed_between_pages_stops_without_guard(monkeypatch, caplog):
    async def scenario():
        ctx = context()
        monkeypatch.setattr(io, '_check_remains_locked', AsyncMock(side_effect=[10, 9, 8]))
        client = AsyncMock(return_value=page(datetime.now(UTC)))
        _, stop = await io.search_query(ctx, client, 'рекрутер', stats())
        assert stop == 'quota_changed' and client.await_count == 1
        assert not ctx.db.get_meta('post_search_paid_guard')
        assert 'quota changed between pages' in caplog.text

    asyncio.run(scenario())


def test_zero_quota_can_continue_when_unchanged(monkeypatch):
    async def scenario():
        ctx = context()
        ctx.app.cfg.post_search.max_pages = 2
        monkeypatch.setattr(io, '_check_remains_locked', AsyncMock(side_effect=[1, 0, 0, 0]))
        client = AsyncMock(return_value=page(datetime.now(UTC)))
        _, stop = await io.search_query(ctx, client, 'рекрутер', stats())
        assert stop is None and client.await_count == 2
        assert not ctx.db.get_meta('post_search_paid_guard')

    asyncio.run(scenario())


def test_paid_rpc_error_triggers_guard(monkeypatch):
    async def scenario():
        ctx = context()
        monkeypatch.setattr(io, '_check_remains_locked', AsyncMock(return_value=10))
        client = AsyncMock(side_effect=RuntimeError('STARS_REQUIRED'))
        _, stop = await io.search_query(ctx, client, 'рекрутер', stats())
        assert stop == 'paid' and ctx.db.get_meta('post_search_paid_guard') == 'paid'
        ctx.notifier.send.assert_awaited_once()

    asyncio.run(scenario())


def test_invalid_meta_defaults_and_resets_pending(caplog):
    ctx = context()
    ctx.db.set_meta('post_search_pending', '[1]')
    ctx.db.set_meta('post_search_rejected', '{broken')
    assert io._read_json(ctx, 'post_search_pending', dict) == {}
    assert ctx.db.get_meta('post_search_pending') == '{}'
    assert io._read_json(ctx, 'post_search_rejected', list) == []
    assert 'invalid post_search_pending' in caplog.text
    assert 'invalid post_search_rejected' in caplog.text


def test_card_sent_skips_previews(monkeypatch):
    async def scenario():
        ctx = context()
        ctx.app.cfg.post_search.queries = []
        ctx.app.cfg.tg_monitor = SimpleNamespace(filter=None, channels=[])
        ctx.app.cfg.hashtag = SimpleNamespace(min_views=20, broadcast_min_channels=3)
        ctx.db.onboard_list = lambda: []
        ctx.db.log('tg_post_search', 'card_sent')
        fetch = AsyncMock()
        monkeypatch.setattr(io, 'fetch_preview', fetch)
        monkeypatch.setattr(io, 'aggregate_hits', lambda *args, **kwargs: [])
        result = await io.run_post_search(ctx, object())
        assert result['stopped'] == 'card_already_sent'
        fetch.assert_not_called()

    asyncio.run(scenario())


def test_catalog_tier_lookup(tmp_path):
    db = DB(tmp_path / 'catalog.sqlite')
    db.upsert_catalog_channel('example', tier='keep')
    assert db.catalog_tier('@EXAMPLE') == 'keep'
    assert db.catalog_tier('missing') is None


def test_manual_search_runs_in_background_and_rejects_duplicate(monkeypatch):
    async def scenario():
        ctx = context()
        handlers = []

        def register(*args):
            def decorator(handler):
                handlers.append(handler)
                return handler
            return decorator

        ctx.notifier.dp = SimpleNamespace(callback_query=register, message=register)
        ctx.notifier.owner_id = 1
        ctx.tg_client = object()
        release = asyncio.Event()

        async def search(ctx, client):
            await release.wait()
            return dict(queries=1, pages=2, posts=3, hits=4, candidates=5,
                        previewed=6, carded=7, stopped=None)

        monkeypatch.setattr(io, 'run_post_search', search)
        io.register_post_search_handlers(ctx)
        message = SimpleNamespace(answer=AsyncMock())
        await asyncio.wait_for(handlers[1](message), timeout=1)
        message.answer.assert_awaited_with('Поиск по постам запущен…')
        await handlers[1](message)
        message.answer.assert_awaited_with('Поиск по постам уже идёт')
        task = next(iter(io._MANUAL_TASKS))
        release.set()
        await task
        summary = ctx.notifier.send.await_args.args[0]
        assert all(value in summary for value in ('запросов: 1', 'страниц: 2', 'постов: 3',
                   'совпадений: 4', 'кандидатов: 5', 'превью: 6', 'в карточке: 7',
                   'остановка: нет'))
        await asyncio.sleep(0)
        assert not io._MANUAL_TASKS

    asyncio.run(scenario())


def test_manual_search_reports_exception(monkeypatch):
    async def scenario():
        ctx = context()
        handlers = []

        def register(*args):
            def decorator(handler):
                handlers.append(handler)
                return handler
            return decorator

        ctx.notifier.dp = SimpleNamespace(callback_query=register, message=register)
        ctx.notifier.owner_id = 1
        ctx.tg_client = object()
        monkeypatch.setattr(io, 'run_post_search', AsyncMock(side_effect=RuntimeError('failed')))
        io.register_post_search_handlers(ctx)
        await handlers[1](SimpleNamespace(answer=AsyncMock()))
        await next(iter(io._MANUAL_TASKS))
        ctx.notifier.send.assert_awaited_once_with('Ошибка поиска по постам')
        await asyncio.sleep(0)

    asyncio.run(scenario())

