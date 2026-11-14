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
    ('web3.career/jobs/123', 'external'), ('cryptojobslist.com/jobs/x', 'external'),
    ('acme.com/careers/1', 'employer'), ('jobs.acme.com/1', 'employer'),
    ('web3.jobs', 'external'), ('shorturl.at/abc', 'external'), ('bit.ly/abc', 'external'),
    ('mailto:hr@mail.ru', 'contact'), ('hr@mail.ru', 'contact'),
    ('tel:+1234567890', 'contact'), ('+1234567890', 'contact'),
    ('tg://resolve?domain=user', 'contact'), ('https://t.me/user', 'contact'),
    ('telegram.dog/user', 'contact'), ('@recruiter', 'contact'),
])
def test_link_kind(value, expected):
    assert link_kind(value, employer_hosts=HOSTS) == expected


@pytest.mark.parametrize(('value', 'expected'), [
    ('skills.Strong', None), ('success.excellent', None),
    ('remotive.com/remote-jobs', 'external'), ('enbek.kz', 'external'),
    ('site.io', 'external'), ('https://foo.excellent/x', 'external'),
    ('www.foo.excellent', 'external'), ('example.COM', None), ('foo.gle', None),
    ('TELEGRAM.DOG/user', 'contact'),
])
def test_bare_url_tld_filter(value, expected):
    assert link_kind(value, employer_hosts=HOSTS) == expected
    assert post_tail_kind({'text': value}, employer_hosts=HOSTS) == (expected or 'none')


def test_bare_sentence_fragment_does_not_hide_previous_link():
    text = 'example.com\nGood communication skills.Strong team player'
    assert post_tail_kind({'text': text}, employer_hosts=HOSTS) == 'external'
    assert post_tail_kind({'text': text.split('\n')[1]}, employer_hosts=HOSTS) == 'none'


@pytest.mark.parametrize(('url', 'expected'), [
    ('https://docs.google.com/forms/../document/d/1', 'external'),
    ('https://docs.google.com/forms/%2e%2e/document/d/1', 'external'),
    ('docs.google.com/forms/d/e/1', 'employer'),
])
def test_neutral_host_path_resolves_dot_segments(url, expected):
    assert link_kind(url, employer_hosts=['docs.google.com/forms']) == expected


@pytest.mark.parametrize(('url', 'expected'), [
    ('max.ru/id123_biz', 'employer'), ('vk.com/x', 'employer'),
    ('instagram.com/x', 'employer'), ('wa.me/123', 'employer'),
    ('forms.gle/x', 'employer'), ('FORMS.GLE/x', 'employer'),
    ('docs.google.com/forms/d/e/1', 'employer'),
    ('sub.docs.google.com/FORMS/d/e/1', 'employer'),
    ('docs.google.com/formsxyz', 'external'), ('docs.google.com/document/d/1', 'external'),
    ('notmax.ru/x', 'external'), ('notdocs.google.com/forms', 'external'),
])
def test_neutral_links_and_path_boundaries(url, expected):
    cfg = OnboardCfg(aggregator_neutral_hosts=[
        ' max.ru/ ', 'vk.com', 'instagram.com', 'wa.me', 'forms.gle', ' WWW.DOCS.GOOGLE.COM/FORMS/ ',
    ])
    assert link_kind(url, employer_hosts=cfg.aggregator_link_hosts) == expected


def test_neutral_hidden_tail_breaks_streak():
    hosts = OnboardCfg(aggregator_neutral_hosts=['max.ru']).aggregator_link_hosts
    neutral = {'id': 'channel/3', 'date': 3, 'text': 'Job\nСледите за нами в MAX',
               'links': [{'text': 'Следите за нами в MAX', 'url': 'https://max.ru/id123_biz'}]}
    assert post_tail_kind(neutral, employer_hosts=hosts) == 'employer'
    posts = [{'id': f'channel/{i}', 'date': i, 'text': 'example.com'} for i in (1, 2, 4, 5)]
    assert aggregator_streak(posts + [neutral], employer_hosts=hosts) == 2


def test_path_prefix_applies_to_employer_hosts():
    hosts = OnboardCfg(employer_link_hosts=['example.com/apply/here']).aggregator_link_hosts
    assert link_kind('https://sub.example.com/APPLY/HERE/1', employer_hosts=hosts) == 'employer'
    assert link_kind('https://example.com/apply/hereafter', employer_hosts=hosts) == 'external'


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
      'buttons': [{'url': 'https://example.com'}]}, 'external'),
])
def test_tail(post, expected):
    assert post_tail_kind(post, employer_hosts=HOSTS) == expected


@pytest.mark.parametrize(('prefix', 'buttons', 'expected'), [
    ('https://site.example.com/x\n', [], 'external'),
    ('', [{'url': 'https://t.me/recruiter'}], 'contact'),
    ('', [], 'none'),
])
def test_unclassifiable_hashtag_anchor_does_not_decide_tail(prefix, buttons, expected):
    post = {
        'text': prefix + '#Business #Administration',
        'links': [{'url': '?q=%23Business', 'text': '#Business'}],
        'buttons': buttons,
    }
    assert post_tail_kind(post, employer_hosts=HOSTS) == expected


@pytest.mark.parametrize(('post', 'expected'), [
    ({'id': 'Our_Jobs/123', 'text': 'site.com/vac | @our_jobs'}, 'external'),
    ({'id': 'our_jobs/123', 'text': 'site.com/vac | @other'}, 'contact'),
    ({'link': 'https://t.me/Our_Jobs/123', 'text': '@our_jobs'}, 'none'),
    ({'id': 'our_jobs/123', 'text': 'site.com/vac\n@OUR_JOBS'}, 'external'),
    ({'id': 'our_jobs/123', 'text': 'Apply',
      'links': [{'text': 'Apply', 'url': 'https://t.me/our_jobs/123'}]}, 'none'),
    ({'id': 'our_jobs/123', 'text': 'Job',
      'buttons': [{'url': 'https://telegram.me/s/OUR_JOBS'}]}, 'none'),
])
def test_self_channel_references(post, expected):
    assert post_tail_kind(post, employer_hosts=HOSTS) == expected


@pytest.mark.parametrize('url', ['t.me/our_jobs', 't.me/our_jobs/123',
                                 't.me/s/our_jobs', 'telegram.me/our_jobs/123'])
def test_self_channel_visible_link(url):
    post = {'id': 'our_jobs/123', 'text': url}
    assert post_tail_kind(post, employer_hosts=HOSTS) == 'none'
    post['text'] = f'site.com/vac | {url}'
    assert post_tail_kind(post, employer_hosts=HOSTS) == 'external'


def test_channel_override_and_streak():
    post = {'id': 'other/1', 'text': 'site.com/vac | @SELF'}
    assert post_tail_kind(post, employer_hosts=HOSTS, channel='@self') == 'external'
    assert post_tail_kind(post, employer_hosts=HOSTS) == 'contact'
    posts = [{'id': f'self/{i}', 'date': i, 'text': 'site.com/vac | @self'}
             for i in range(1, 7)]
    assert aggregator_streak(posts, employer_hosts=HOSTS) == 6


@pytest.mark.parametrize('value', ['100 000 - 150 000', '2024-2025', '150000-200000 руб'])
def test_salary_and_year_ranges_are_not_contacts(value):
    assert post_tail_kind({'text': value}, employer_hosts=HOSTS) == 'none'


@pytest.mark.parametrize('value', ['+1 (234) 567-8901', 'тел. 123 456 7890',
                                   'TEL: 123 456 7890', 'phone 123-456-7890',
                                   'ТЕЛЕФОН: 123 456 7890', 'tel:1234567890',
                                   '1234567890', '@username'])
def test_phone_and_mention_contacts(value):
    assert post_tail_kind({'text': value}, employer_hosts=HOSTS) == 'contact'


@pytest.mark.parametrize('url', [
    'https://example.com/jobs/1234567890',
    'https://example.com/+1234567890',
    'https://example.com/phone1234567890',
    '1234567890.example.com/path',
])
def test_phone_like_url_parts_are_not_contacts(url):
    assert link_kind(url, employer_hosts=HOSTS) == 'external'
    assert post_tail_kind({'text': url}, employer_hosts=HOSTS) == 'external'
    assert post_tail_kind({'text': f'{url} hr@example.com'}, employer_hosts=HOSTS) == 'contact'


def test_streak_resets_at_large_id_gap():
    def posts(ids):
        return [{'id': f'channel/{i}', 'date': i, 'text': 'example.com'} for i in ids]
    assert aggregator_streak(posts([1, 2, 3, 500, 501, 502]), employer_hosts=HOSTS) == 3
    assert aggregator_streak(posts(range(1, 7)), employer_hosts=HOSTS) == 6


@pytest.mark.parametrize('first_id', ['channel/1', 1])
def test_streak_keeps_last_numeric_id_across_idless_post(first_id):
    posts = [{'id': first_id, 'date': 1, 'text': 'example.com'},
             {'date': 2, 'text': 'example.com'},
             {'id': 'channel/500', 'date': 3, 'text': 'example.com'}]
    assert aggregator_streak(posts, employer_hosts=HOSTS) == 2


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


def test_preview_parser_ignores_reply_text_and_links():
    html = '''<div data-post="example/1">
      <div class="tgme_widget_message_reply"><div class="tgme_widget_message_text">
        Quoted <a href="https://quoted.example">link</a></div></div>
      <div class="tgme_widget_message_text">Own <a href="https://own.example">link</a></div>
    </div>'''
    post = parse_preview_html(html)[0]
    assert post['text'] == 'Own link'
    assert post['links'] == [{'url': 'https://own.example', 'text': 'link'}]


@pytest.mark.parametrize('tag', ['<img class="tgme_widget_message_reply">',
                                 '<br class="tgme_widget_message_reply" />'])
def test_void_reply_tag_does_not_hide_post(tag):
    html = f'''<div data-post="example/1">{tag}
      <div class="tgme_widget_message_text">Own <a href="https://own.example">link</a></div>
    </div>'''
    post = parse_preview_html(html)[0]
    assert post['text'] == 'Own link'
    assert post['links'] == [{'url': 'https://own.example', 'text': 'link'}]


def test_pool_deduplicates_idless_preview_across_files(tmp_path):
    post = {'link': 't.me/channel/1', 'date': 1, 'text': 'example.com', 'links': []}
    for name in ('one.jsonl', 'two.jsonl'):
        (tmp_path / name).write_text(json.dumps(post), encoding='utf-8')
    assert len(catalog_build.collect_from_pools(str(tmp_path / '*.jsonl'))['channel']['posts']) == 1


def test_pool_keeps_idless_previews_with_distinct_links(tmp_path):
    base = {'link': 't.me/channel/1', 'date': 1, 'text': 'Apply',
            'links': [{'url': 'https://one.example', 'text': 'Apply'}],
            'buttons': [{'url': 'https://button.example'}]}
    rows = [base, {**base, 'link': 't.me/channel/2'},
            {**base, 'links': [{'url': 'https://two.example', 'text': 'Apply'}]},
            {**base, 'buttons': [{'url': 'https://other.example'}]}, base]
    path = tmp_path / 'pool.jsonl'
    path.write_text('\n'.join(map(json.dumps, rows)), encoding='utf-8')
    assert len(catalog_build.collect_from_pools(str(path))['channel']['posts']) == 4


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
    assert OnboardCfg().aggregator_neutral_hosts == []
    assert OnboardCfg(aggregator_neutral_hosts=[' WWW.Example.COM/Path/ ']).aggregator_neutral_hosts == [
        'example.com/path']
    with pytest.raises(ValueError):
        OnboardCfg(aggregator_streak=0)


@pytest.mark.parametrize('segment', ['careers', 'career', 'vacancies',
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


def test_onboard_starter_fields_and_removed_keys(tmp_path, monkeypatch):
    cfg = OnboardCfg()
    assert (cfg.starter_targeted, cfg.starter_general, cfg.weak_label_min_posts) == (10, 20, 5)
    for removed in ('push_count', 'push_per_direction', 'mixed_push'):
        assert removed not in OnboardCfg.model_fields
    with pytest.raises(ValueError):
        OnboardCfg(starter_targeted=-1)
    base = tmp_path / 'base.yaml'
    base.write_text('onboard:\n  push_count: 30\n  push_per_direction: 15\n  mixed_push: 10\n'
                    '  starter_general: 7\n', encoding='utf-8')
    monkeypatch.setattr(config, 'OVERRIDES_PATH', tmp_path / 'missing-overrides.yaml')
    loaded = config.load_cfg(base, tmp_path / 'missing-local.yaml').onboard
    assert loaded.starter_general == 7 and loaded.starter_targeted == 10
    assert not hasattr(loaded, 'push_count')


def test_shared_config_loads_neutral_hosts_and_other_defaults(tmp_path, monkeypatch):
    monkeypatch.setattr(config, 'OVERRIDES_PATH', tmp_path / 'missing-overrides.yaml')
    cfg = config.load_cfg(config.CONFIG_PATH, tmp_path / 'missing-local.yaml')
    assert 'max.ru' in cfg.onboard.aggregator_link_hosts
    assert set(HOSTS).issubset(cfg.onboard.aggregator_link_hosts)
    actual = cfg.onboard.model_dump(exclude={'aggregator_neutral_hosts'})
    assert actual == OnboardCfg().model_dump(exclude={'aggregator_neutral_hosts'})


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


def test_cleanup_neutral_tails_are_not_aggregators(tmp_path, monkeypatch, capsys):
    pool = tmp_path / 'pool.jsonl'
    rows = [{'id': f'channel/{i}', 'link': f't.me/channel/{i}', 'date': i,
             'text': 'Job\nFollow', 'links': [{'text': 'Follow', 'url': 'https://max.ru/id123_biz'}]}
            for i in range(1, 7)]
    pool.write_text('\n'.join(map(json.dumps, rows)), encoding='utf-8')
    path = tmp_path / 'db.sqlite'
    db = DB(path)
    db.upsert_catalog_channel('channel', posts_seen=6, job_posts=6)
    db.close()
    monkeypatch.setattr(catalog_cleanup, 'load_onboard_config',
                        lambda: OnboardCfg(aggregator_neutral_hosts=['max.ru']))
    assert catalog_cleanup.main(['--db', str(path), '--pools', str(pool), '--reasons', 'aggregator']) == 0
    assert 'aggregator: 0' in capsys.readouterr().out


def test_preview_eligible_optional_threshold():
    now = datetime(2026, 1, 1, tzinfo=UTC)
    stats = {'posts_in_preview': 6, 'last_post_date': now.isoformat(), 'hr_vacancy_share': 1,
             'ad_share': 0, 'aggregator_streak': 6}
    cfg = SimpleNamespace(max_silence_days=30, min_hr_share=0.1, max_ad_share=0.5)
    assert preview_eligible(stats, cfg, now)
    assert not preview_eligible(stats, cfg, now, aggregator_streak_max=5)
    assert preview_eligible(stats, cfg, now, aggregator_streak_max=6)
