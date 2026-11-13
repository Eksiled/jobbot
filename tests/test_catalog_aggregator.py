import json
import sqlite3
import sys
from datetime import UTC, datetime
from types import SimpleNamespace

import pytest
import yaml

from core import config
from core.catalog import (
    DEFAULT_EMPLOYER_HOSTS,
    aggregator_streak,
    is_aggregator,
    link_kind,
    post_tail_kind,
)
from core.config import OnboardCfg
from core.db import DB
from part_tg_monitor.channel_preview import parse_preview_html
from part_tg_monitor.post_search import preview_eligible
from scripts import catalog_build, catalog_cleanup

HOSTS = DEFAULT_EMPLOYER_HOSTS


@pytest.mark.parametrize(('value', 'expected'), [
    ('https://job-boards.eu.greenhouse.io/company', 'employer'),
    ('https://notgreenhouse.io/openings', 'external'),
    ('careers.acme.com/apply', 'employer'), ('jobs.acme.io', 'employer'),
    ('web3.jobs', 'external'), ('shorturl.at/abc', 'external'), ('bit.ly/abc', 'external'),
    ('mailto:hr@mail.ru', 'contact'), ('hr@mail.ru', 'contact'),
    ('tel:+1234567890', 'contact'), ('+1234567890', 'contact'),
    ('tg://resolve?domain=user', 'contact'), ('https://t.me/user', 'contact'),
    ('telegram.dog/user', 'contact'), ('@recruiter', 'contact'),
])
def test_link_kind(value, expected):
    assert link_kind(value, employer_hosts=HOSTS) == expected


@pytest.mark.parametrize(('post', 'expected'), [
    ({'text': 'Job\nApply: example.com/path'}, 'external'),
    ({'text': 'example.com\nbody\nbody'}, 'external'),
    ({'text': 'Job\nhr@mail.ru'}, 'contact'),
    ({'text': 'Job\n@hr example.com'}, 'contact'),
    ({'text': 'Job\nApply', 'links': [{'url': 'https://example.com', 'text': 'Apply'}]}, 'external'),
    ({'text': 'Apply\nbody\nbody', 'links': [{'url': 'https://example.com', 'text': 'Apply'}]}, 'external'),
    ({'text': 'Job', 'buttons': [{'url': 'https://example.com', 'text': 'Apply'}]}, 'external'),
    ({'text': 'Job\nhttps://jobs.acme.com'}, 'employer'),
    ({'text': 'Job\n@hr https://jobs.acme.com'}, 'contact'),
    ({'text': 'Job\n@hr https://jobs.acme.com example.com'}, 'contact'),
    ({'text': 'example.com\n@hr\n#jobs\n✨', 'buttons': [{'url': 'https://example.com'}]}, 'contact'),
    ({'text': 'example.com\nhttps://company.com/careers', 'buttons': [{'url': 'https://example.com'}]}, 'employer'),
    ({'text': 'example.com\nbody\nbody\nbody'}, 'none'),
    ({'text': 'Job\n#jobs', 'buttons': [{'url': 'https://t.me/recruiter'}]}, 'contact'),
    ({'text': 'Job\nApply here', 'links': [{'url': 'https://example.com', 'text': 'he'}]}, 'none'),
    ({'text': 'Job\nApply (here)', 'links': [{'url': 'https://example.com', 'text': 'here'}]}, 'external'),
    ({'text': 'Job\nApply', 'links': [{'url': 'https://example.com', 'text': ''}]}, 'none'),
    ({'text': 'Apply', 'links': [{'url': 'unknown', 'text': 'Apply'}],
      'buttons': [{'url': 'https://example.com'}]}, 'none'),
])
def test_tail(post, expected):
    assert post_tail_kind(post, employer_hosts=HOSTS) == expected


def test_streak_order_empty_and_threshold():
    posts = [{'id': f'channel/{i}', 'date': 10, 'text': 'example.com'} for i in range(1, 7)]
    posts.insert(2, {'id': 'channel/3', 'date': 9, 'text': ''})
    posts.reverse()
    assert aggregator_streak(posts, employer_hosts=HOSTS) == 6
    assert not is_aggregator(5, min_streak_exclusive=5)
    assert is_aggregator(6, min_streak_exclusive=5)
    posts.append({'id': 'channel/4', 'date': 10, 'text': '@contact'})
    assert aggregator_streak(posts, employer_hosts=HOSTS) < 6


def test_preview_parser_links_and_buttons():
    html = '''<div class="tgme_widget_message" data-post="example/3">
      <a href="https://outside.example">outside</a>
      <div class="tgme_widget_message_text">Job<br>Apply <a href="https://hidden.example/x"><b>here</b></a></div>
      <div class="tgme_widget_message_inline_keyboard"><a href="https://button.example">Apply now</a></div>
      <a class="tgme_widget_message_inline_button" href="https://other.example">Other</a>
    </div>'''
    post = parse_preview_html(html)[0]
    assert post['text'] == 'Job\nApply here'
    assert post['links'] == [{'url': 'https://hidden.example/x', 'text': 'here'}]
    assert post['buttons'] == [{'url': 'https://button.example', 'text': 'Apply now'},
                               {'url': 'https://other.example', 'text': 'Other'}]
    assert parse_preview_html('<div data-post="a/1">empty</div>')[0]['links'] == []


def pool_file(tmp_path):
    path = tmp_path / 'pool.jsonl'
    rows = [{'id': f'{name}/{i}', 'link': f't.me/{name}/{i}', 'date': i,
             'text': 'Job\nApply', 'links': [{'url': 'https://example.com', 'text': 'Apply'}],
             'buttons': []} for name in ('aggregated', 'allowed') for i in range(1, 7)]
    path.write_text('\n'.join(map(json.dumps, rows)), encoding='utf-8')
    return path


def test_pool_and_build_allowlist(tmp_path, monkeypatch):
    pool = pool_file(tmp_path)
    assert catalog_build.collect_from_pools(str(pool))['aggregated']['posts'][0]['links'][0]['text'] == 'Apply'
    path = tmp_path / 'db.sqlite'
    db = DB(path)
    db.close()
    monkeypatch.setattr(catalog_build, 'DB_PATH', path)
    monkeypatch.setattr(catalog_build, 'load_onboard_config', lambda: OnboardCfg(aggregator_allow_channels=['@Allowed']))
    monkeypatch.setattr(catalog_build, 'catalog_tier', lambda *args, **kwargs: 'keep')
    monkeypatch.setattr(sys, 'argv', ['catalog_build', '--pools', str(pool)])
    catalog_build.main()
    with sqlite3.connect(path) as conn:
        tiers = dict(conn.execute('SELECT username, tier FROM channel_catalog'))
    assert tiers['aggregated'] == 'drop'
    assert tiers['allowed'] == 'keep'


def test_config_defaults_and_validation():
    cfg = OnboardCfg(aggregator_allow_channels=[' @Example '])
    assert cfg.aggregator_allow_channels == ['example']
    assert cfg.employer_link_hosts == list(HOSTS)
    assert OnboardCfg().aggregator_allow_channels == []
    with pytest.raises(ValueError):
        OnboardCfg(aggregator_streak=0)


@pytest.mark.parametrize('segment', ['careers', 'career', 'jobs', 'job', 'vacancies',
                                     'vacancy', 'вакансии', 'karriere', 'join-us', 'joinus'])
def test_employer_path_segments(segment):
    assert link_kind(f'https://company.com/{segment.upper()}/123', employer_hosts=HOSTS) == 'employer'
    assert link_kind(f'https://company.com/{segment}extra', employer_hosts=HOSTS) == 'external'
    assert link_kind('https://company.com', employer_hosts=HOSTS) == 'external'


def test_load_cfg_merges_without_settings_or_profiles(tmp_path, monkeypatch):
    base, local, overrides = (tmp_path / name for name in ('base.yaml', 'local.yaml', 'overrides.yaml'))
    base.write_text('onboard:\n  aggregator_streak: 3\n  aggregator_allow_channels: [Base]\n', encoding='utf-8')
    local.write_text('onboard:\n  aggregator_allow_channels: [Local]\n', encoding='utf-8')
    overrides.write_text('onboard:\n  aggregator_streak: 7\n', encoding='utf-8')
    monkeypatch.setattr(config, 'OVERRIDES_PATH', overrides)
    monkeypatch.setattr(config, 'Settings', lambda: pytest.fail('Settings must not be loaded'))
    cfg = config.load_cfg(base, local)
    assert cfg.onboard.aggregator_streak == 7
    assert cfg.onboard.aggregator_allow_channels == ['local']


@pytest.mark.parametrize('error', [yaml.YAMLError('bad yaml'), ValueError('bad config')])
def test_scripts_stop_on_config_failure(tmp_path, monkeypatch, capsys, error):
    def fail():
        raise error
    monkeypatch.setattr(catalog_cleanup, 'load_onboard_config', fail)
    assert catalog_cleanup.main(['--db', str(tmp_path / 'missing'), '--apply']) == 2
    assert 'bad ' in capsys.readouterr().err
    monkeypatch.setattr(catalog_build, 'load_onboard_config', fail)
    monkeypatch.setattr(catalog_build, 'DB', lambda *_: pytest.fail('DB must not be opened'))
    monkeypatch.setattr(sys, 'argv', ['catalog_build'])
    with pytest.raises(SystemExit) as exc:
        catalog_build.main()
    assert exc.value.code != 0


@pytest.mark.parametrize('preview_first', [False, True])
def test_pool_streak_uses_preview_and_preserves_statistics(tmp_path, preview_first):
    sampled = {'id': 'channel/1', 'link': 't.me/channel/1', 'date': 1,
               'text': 'sampled.example', 'views': 10}
    preview = dict(sampled, text='@recruiter', views=20, links=[], buttons=[])
    records = [preview, sampled] if preview_first else [sampled, preview]
    records += [{'id': 'other/1', 'link': 't.me/other/1', 'date': 1, 'text': 'example.com'}]
    path = tmp_path / 'pool.jsonl'
    path.write_text('\n'.join(map(json.dumps, records)), encoding='utf-8')
    pools = catalog_build.collect_from_pools(str(path))
    channel = pools['channel']
    assert len(channel['posts']) == 1 and channel['posts'][0]['text'] == '@recruiter'
    assert channel['texts'] == [records[0]['text']]
    assert channel['views'] == [records[0]['views']] and channel['dates'] == [1]
    assert aggregator_streak(pools['other']['posts'], employer_hosts=HOSTS) == 0


def test_cleanup_dry_run_and_apply(tmp_path, monkeypatch, capsys):
    pool = pool_file(tmp_path)
    path = tmp_path / 'db.sqlite'
    db = DB(path)
    for name in ('aggregated', 'allowed', 'unknown'):
        db.upsert_catalog_channel(name, posts_seen=6, job_posts=6)
    db.close()
    monkeypatch.setattr(catalog_cleanup, 'load_onboard_config', lambda: OnboardCfg(aggregator_allow_channels=['@Allowed']))
    args = ['--db', str(path), '--pools', str(pool), '--reasons', 'aggregator']
    assert catalog_cleanup.main(args) == 0
    assert 'aggregator: 1' in capsys.readouterr().out
    with sqlite3.connect(path) as conn:
        assert conn.execute("SELECT status FROM channel_catalog WHERE username='aggregated'").fetchone()[0] == 'candidate'
    assert catalog_cleanup.main(args + ['--apply']) == 0
    assert 'streak=6' in capsys.readouterr().out
    with sqlite3.connect(path) as conn:
        rows = dict(conn.execute('SELECT username, status FROM channel_catalog'))
    assert rows == {'aggregated': 'rejected', 'allowed': 'candidate', 'unknown': 'candidate'}


def test_preview_eligible_optional_threshold():
    now = datetime(2026, 1, 1, tzinfo=UTC)
    stats = {'posts_in_preview': 6, 'last_post_date': now.isoformat(), 'hr_vacancy_share': 1,
             'ad_share': 0, 'aggregator_streak': 6}
    cfg = SimpleNamespace(max_silence_days=30, min_hr_share=0.1, max_ad_share=0.5)
    assert preview_eligible(stats, cfg, now)
    assert not preview_eligible(stats, cfg, now, aggregator_streak_max=5)
    assert preview_eligible(stats, cfg, now, aggregator_streak_max=6)
