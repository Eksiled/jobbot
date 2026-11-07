import json
from types import SimpleNamespace as NS

from core.diagnostics import _channels_status, _hashtag_status, _read_hashtag_status


def test_channels_only_active():
    text = _channels_status(6, 4, {('push', 'active'): 2, ('pull', 'active'): 3,
                                ('push', 'joining'): 9, ('pull', 'left'): 8})
    assert '📢 Каналы: слушаю 6' in text
    assert '   конфиг 4 · авто-добавленные 2' in text
    assert '   очередь: подписан 2 · без подписки 3' in text
    assert 'авто-добавленные 0' in _channels_status(2, 4, {})


def test_hashtag_format_states():
    assert 'выключен' in _hashtag_status(False, None, 0, 5, 0, 10, None)
    assert 'ещё не было запусков' in _hashtag_status(True, None, 0, 5, 0, 10, None)
    run = dict(tag='jobs', time='12:00', posts=12, passed=3, new_channels=2,
               remains_before=5, remains_after=4, stopped='paid')
    text = _hashtag_status(True, run, 1, 5, 2, 10, 7)
    assert '#jobs' in text and '12 →' in text and 'paid' in text
    assert 'новых каналов 2 · остановка: paid' in text
    assert '1/5' in text and '2/10' in text and '7 мин' in text
    run['tag'] = ''
    assert '#' not in _hashtag_status(True, run, 1, 5, 2, 10, 7)


def test_bad_meta_is_safe_and_warns(caplog):
    cfg = NS(hashtag=NS(enabled=True, auto_enqueue_daily_cap=5, daily_call_cap=10),
             general=NS(timezone='UTC'))
    ctx = NS(app=NS(cfg=cfg), db=NS(get_meta=lambda key: json.dumps({'ts': None})
                                     if key == 'hashtag_last_run' else None,
                                     hashtag_action_count_since=lambda *_: 0),
             background_status={})
    assert 'нет данных' in _read_hashtag_status(ctx)
    assert '[status] invalid hashtag_last_run' in caplog.text


def test_read_status_with_empty_tag():
    cfg = NS(hashtag=NS(enabled=True, auto_enqueue_daily_cap=5, daily_call_cap=10),
             general=NS(timezone='UTC'))
    run = dict(ts='2026-11-07T12:00:00+00:00', tag='', pages=0, posts=0, passed=0,
               new_channels=0, enqueued=0, remains_before=10, remains_after=9, stopped='paid')
    ctx = NS(app=NS(cfg=cfg), db=NS(get_meta=lambda key: json.dumps(run)
                                     if key == 'hashtag_last_run' else None,
                                     hashtag_action_count_since=lambda *_: 0),
             background_status={})
    text = _read_hashtag_status(ctx)
    assert 'paid' in text and '10 → 9' in text and '#' not in text
    assert '07.11 12:00' in text and '2026' not in text


def test_paid_guard_status_hides_next_run():
    cfg = NS(hashtag=NS(enabled=True, auto_enqueue_daily_cap=5, daily_call_cap=10),
             general=NS(timezone='UTC'))
    run = dict(ts='2026-11-07T12:00:00+00:00', tag='jobs', pages=1, posts=2, passed=1,
               new_channels=1, enqueued=0, remains_before=10, remains_after=9, stopped='paid')
    meta = {'hashtag_paid_guard': 'paid', 'hashtag_last_run': json.dumps(run)}
    ctx = NS(app=NS(cfg=cfg), db=NS(get_meta=meta.get, hashtag_action_count_since=lambda *_: 0),
             background_status={'tg_hashtag': {'next_run': 9999999999}})
    text = _read_hashtag_status(ctx)
    assert '🏷 Хэштег-поиск: ⛔ остановлен — поиск начал тратить платную квоту' in text
    assert '#jobs' in text and '10 → 9' in text
    assert 'Следующий запуск' not in text
