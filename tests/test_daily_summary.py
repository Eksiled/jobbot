import asyncio
import logging
from datetime import UTC, datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
from pydantic import ValidationError

from core import daily_summary as ds
from core.config import MetricsCfg
from core.db import DB


def funnel(seen=0, relevant=0, scanned=0, matched=0, applied=0):
    return {'tg': {'seen': seen, 'relevant': relevant}, 'hh': {'scanned': scanned, 'matched': matched}, 'applied': applied}


def data():
    return {'date': '2026-11-08', 'funnel': funnel(), 'counts': {}, 'history': [],
            'profiles': {}, 'habr_enabled': False, 'no_reaction': {}, 'no_reaction_days': 3, 'failures': []}


def test_profiles_bad_json_and_ties():
    scores = ['bad', None, '{}', '{"hr":{"score":5},"pm":{"score":5}}', '{"pm":{"score":8}}']
    assert ds.profile_breakdown(scores, ['hr', None, '']) == {'hr': 2, 'pm': 1}


def test_delta():
    assert ds.avg([1, 2]) == 1.5
    assert ds.fmt_delta(1, None) == ds.fmt_delta(0, 0) == ''
    assert '↑' in ds.fmt_delta(2, 1)
    assert '↓' in ds.fmt_delta(1, 2)
    assert ds.fmt_delta(1, 1.04) == ' (= ср. 7д)'


def test_empty_day_and_failures():
    d = data()
    assert ds.is_empty_day(d['funnel'], d['counts'])
    assert ds.render_summary(d) == '🤖 Сводка за 2026-11-08: работал, новых 0.'
    d['failures'] = ['failure']
    assert '\n\n⚠️ Сбои\n  failure' in ds.render_summary(d)
    d['counts'] = {'deferred': 2, 'new_channels': {'discovery': 1}}
    d['no_reaction'] = {'total': 1}
    text = ds.render_summary(d)
    assert ds.is_empty_day(d['funnel'], d['counts'])
    assert '\n\n⏳ Ждут тебя' in text and '  📌 Отложено: 2' in text
    assert '\n\n⚠️ Сбои' in text and '\n\n🆕 Новые каналы' in text
    assert '📤 Сделано' not in text
    d['no_reaction'] = {}
    assert '⏳ Ждут тебя' in ds.render_summary(d)


def test_full_render_and_omissions():
    d = data()
    d.update(funnel=funnel(10, 4, 6, 3), history=[{'funnel': funnel(relevant=2, matched=5, applied=99), 'applied': 2}],
             counts={'hh_sent_bot': 1, 'tg_email': 2, 'deferred': 1, 'habr_seen': 2, 'habr_matched': 1,
                     'outcomes': {'reply': 1}, 'needs_manual': 1,
                     'new_channels': {'discovery': 1, 'hashtag': 0, 'onboarded': 1}},
             profiles={'pm': 1, 'hr': 3}, habr_enabled=True, no_reaction={'total': 2, 'silence': 1}, failures=['oops'])
    text = ds.render_summary(d)
    for part in ('📥 Нашёл', '📤 Сделано', '⏳ Ждут тебя', '⚠️ Сбои', '🆕 Новые каналы',
                 'Habr: 2', 'hr 3 · pm 1', '↑ к ср. 7д 2.0', '↓ к ср. 7д 5.0', '📌 Отложено: 1'):
        assert part in text
    assert text.count('Отложено:') == 1
    assert 'email 2 · по ссылке 0 (↑ к ср. 7д 2.0)' in text
    d['habr_enabled'] = False
    assert 'Habr:' not in ds.render_summary(d)
    d = data()
    d['funnel'] = funnel(seen=1)
    text = ds.render_summary(d)
    assert '📥 Нашёл' in text
    assert all(block not in text for block in ('📤 Сделано', '⏳ Ждут тебя', '⚠️ Сбои', '🆕 Новые каналы'))


def test_collect_history_uses_sent_event_counts(monkeypatch):
    from core import timeutils

    monkeypatch.setattr(timeutils, 'local_day_bounds_utc', lambda cfg, offset: (str(offset), str(offset + 1), 'date'))

    class FakeDB:
        def __init__(self):
            self.counted = []
            self.invite_calls = 0

        def invite_counts(self):
            self.invite_calls += 1
            return {'pending': 2}

        def daily_summary_counts(self, start, until):
            self.counted.append((start, until))
            return {'hh_sent_bot': 1, 'hh_sent_manual': 2, 'tg_dm': 3, 'tg_email': 4, 'ext_manual': 0,
                    'profile_scores': [], 'habr_best_keys': []}

        def funnel(self, start, until):
            return funnel(applied=99)

        def no_reaction(self, *args):
            return {}

        def get_meta(self, key):
            return None

        def failure_event_counts(self, start, until):
            assert (start, until) == ('-1', '0')
            return {'captcha': 2}

    db = FakeDB()
    cfg = SimpleNamespace(general=SimpleNamespace(timezone='UTC'), habr=SimpleNamespace(enabled=False),
                          metrics=SimpleNamespace(no_reaction_days=3, no_reaction_since=''))
    result = ds.collect(SimpleNamespace(app=SimpleNamespace(cfg=cfg), db=db, log=logging.getLogger(__name__)))
    assert db.counted == [('-1', '0')] + [(str(i), str(i + 1)) for i in range(-8, -1)]
    assert len(result['history']) == 7
    assert db.invite_calls == 1 and result['invites'] == {'pending': 2}
    assert result['failures'] == ['За вчера: капча HH 2']
    assert all(day['applied'] == 10 and day['funnel']['applied'] == 99 for day in result['history'])


def test_failures_and_send_time():
    now = datetime(2026, 11, 9, 10, tzinfo=UTC)
    tz = timezone(timedelta(hours=4))

    class FakeLogger:
        def __init__(self):
            self.warnings = []

        def warning(self, *args):
            self.warnings.append(args)

    log = FakeLogger()
    assert ds.failure_lines('2026-11-08T12:00:00', '2026-11-09T11:00:00+00:00', now, tz, log) == [
        'HH на паузе (капча/разлогин) с 08.11 16:00 — /hh_on после решения',
        'TG: пауза FloodWait до 09.11 15:00',
    ]
    assert ds.failure_lines(None, '2026-11-09T09:00:00+00:00', now, tz, log) == []
    assert ds.failure_lines('garbage', 'garbage', now, tz, log) == [
        'HH на паузе (капча/разлогин) — /hh_on после решения',
    ]
    assert len(log.warnings) == 2
    assert not ds.should_send(now.replace(hour=9, minute=29), '09:30', None)
    assert not ds.should_send(now, '09:30', '2026-11-09')
    assert ds.should_send(now, '09:30', None)


@pytest.mark.parametrize('value', ['9:3', '24:00', '12:60'])
def test_invalid_time(value):
    with pytest.raises(ValidationError):
        MetricsCfg(daily_summary_time=value)


def test_database_event_counts_and_items(tmp_path):
    db = DB(tmp_path / 'summary.sqlite')
    con = db.conn
    s, u = '2026-11-08T00:00:00+00:00', '2026-11-09T00:00:00+00:00'
    old = '2026-11-01T00:00:00+00:00'
    inside = '2026-11-08T12:00:00+00:00'
    con.execute("INSERT INTO hh_applications (vacancy_id,status,created_at,sent_at,applied_by,outcome,outcome_at) VALUES ('a','sent',?,?, 'bot','reply',?)", (old, inside, inside))
    con.execute("INSERT INTO hh_applications (vacancy_id,status,created_at,sent_at,applied_by) VALUES ('b','sent',?,?, 'manual')", (inside, u))
    for ident, method, sent in [(1, 'email', inside), (2, 'telegram', inside), (3, 'email', u)]:
        con.execute("INSERT INTO tg_vacancies (source_channel,message_id,text,status,created_at,apply_method,outreach_status,outreach_sent_at) VALUES ('c',?,'Post','digested',?,?,'sent',?)", (ident, old, method, sent))
    con.execute("INSERT INTO action_log (ts,module,action) VALUES (?,'hh','deferred')", (inside,))
    con.execute("INSERT INTO action_log (ts,module,action) VALUES (?,'tg','deferred')", (u,))
    con.execute("INSERT INTO hh_applications (vacancy_id,status,created_at) VALUES ('deferred','deferred',?)", (old,))
    con.execute("INSERT INTO tg_vacancies (source_channel,message_id,text,status,created_at,outreach_status) VALUES ('c',5,'Deferred','digested',?,'deferred')", (old,))
    for status in ('matched', 'drafted', 'sent', 'needs_manual', 'deferred', 'declined', 'skipped'):
        con.execute("INSERT INTO hh_applications (vacancy_id,status,created_at,match_scores) VALUES (?,?,?,?)",
                    (f'profile-{status}', status, inside, status))
    counts = db.daily_summary_counts(s, u)
    assert (counts['hh_sent_bot'], counts['hh_sent_manual'], counts['tg_email'], counts['tg_dm'], counts['deferred']) == (1, 0, 1, 1, 3)
    assert db.daily_summary_counts(u, '2026-11-10T00:00:00+00:00')['deferred'] == 3
    assert counts['outcomes']['reply'] == 1
    assert set(counts['profile_scores']) == {None, 'matched', 'drafted', 'sent', 'needs_manual', 'deferred', 'declined'}
    con.execute("INSERT INTO tg_vacancies (source_channel,message_id,text,status,created_at) VALUES ('c',4,?,'digested',?)", (' \n\t\n  ' + 'x' * 90 + '\nSecond', old))
    con.execute("INSERT INTO tg_vacancies (source_channel,message_id,text,status,created_at) VALUES ('c',6,?,'digested',?)", (' \n\t', old))
    con.execute("INSERT INTO hh_applications (vacancy_id,title,status,created_at) VALUES ('c','HH role','matched',?)", ('2026-11-02T00:00:00+00:00',))
    items = db.no_reaction_items(s, '2026-11-03T00:00:00+00:00', 1)
    assert len(items) == 1 and items[0]['source'] == 'hh'
    items = db.no_reaction_items(s, '', 2)
    assert [item['source'] for item in items] == ['hh', 'tg']
    titles = [item['title'] for item in db.no_reaction_items(s) if item['source'] == 'tg']
    assert 'x' * 80 in titles
    assert '(без текста)' in titles


def test_send_failure_and_force_do_not_mark(monkeypatch):
    class FakeDB:
        def __init__(self):
            self.meta = {}

        def get_meta(self, key):
            return self.meta.get(key)

        def set_meta(self, key, value):
            self.meta[key] = value

    class Notifier:
        def __init__(self):
            self.alerts = []

        async def send(self, *args, **kwargs):
            self.alerts.append(args[0])

    db, notifier = FakeDB(), Notifier()
    cfg = SimpleNamespace(general=SimpleNamespace(timezone='UTC'), metrics=SimpleNamespace(daily_summary_time='00:00'))
    ctx = SimpleNamespace(app=SimpleNamespace(cfg=cfg), db=db, notifier=notifier, log=logging.getLogger(__name__))
    def fail_collect(ctx):
        raise RuntimeError('collection failed')

    monkeypatch.setattr(ds, 'collect', fail_collect)
    assert not asyncio.run(ds.send_daily_summary(ctx, force=True))
    assert notifier.alerts == []
    assert db.meta == {}
    assert not asyncio.run(ds.send_daily_summary(ctx))
    assert not asyncio.run(ds.send_daily_summary(ctx))
    assert not asyncio.run(ds.send_daily_summary(ctx, force=True))
    assert len(notifier.alerts) == 1
    assert db.meta == {'daily_summary_fail_alert': datetime.now(UTC).date().isoformat()}


def test_autopilot_optional_blocks():
    d = data()
    d['autopilot'] = {'mode': 'off'}
    assert 'Автопилот TG' not in ds.render_summary(d)
    d['autopilot'] = {'mode': 'on', 'sent': 2}
    assert 'отправил вчера 2' in ds.render_summary(d)
    d['autopilot'] = {'mode': 'shadow', 'window': 7, 'ready': True,
                      'shadow': {'would_send': 4, 'agreed': 3, 'decided': 4,
                                 'precision': .75, 'missed': 1, 'blocked': 2}}
    assert 'Тень автопилота (7 дн)' in ds.render_summary(d)
    assert '✅ можно включать' in ds.render_summary(d)


def test_linkedin_summary_counts_and_profile_breakdown(tmp_path):
    db = DB(tmp_path / 'summary.sqlite')
    db.linkedin_insert({'linkedin_id': '1'}, 'matched')
    db.linkedin_insert({'linkedin_id': '2'}, 'pending')
    db.conn.execute("UPDATE linkedin_vacancies SET best_key='hr' WHERE linkedin_id='1'")
    db.conn.commit()
    counts = db.daily_summary_counts('0000', '9999')
    assert counts['linkedin_seen'] == 2
    assert counts['linkedin_matched'] == 1
    assert counts['linkedin_best_keys'] == ['hr']
    assert ds.profile_breakdown([], [], counts['linkedin_best_keys']) == {'hr': 1}
    d = data()
    d.update(counts=counts, linkedin_enabled=True, habr_enabled=True)
    text = ds.render_summary(d)
    assert '  Habr: 0 → мэтчей 0\n  LinkedIn: 2 → мэтчей 1' in text
    d['linkedin_enabled'] = False
    assert 'LinkedIn:' not in ds.render_summary(d)
    db.close()
