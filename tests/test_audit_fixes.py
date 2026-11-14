import asyncio
import threading
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
import yaml
from telethon.tl.types import User
from test_tg_outreach import context

from core.config import Config, Profile, ResumeBinding
from core.cv_store import cv_path_allowed
from core.letter_guard import LetterGuard, from_profile
from core.text_gen import TextGen, render_profile


def generator(raw, fallback=None, db=None):
    gen = object.__new__(TextGen)
    gen.relevance_model = 'test'
    gen.db = db
    gen.fallback = fallback
    gen._call = Mock(return_value=raw)
    return gen


@pytest.mark.parametrize('raw, expected', [
    ('IRRELEVANT', None), ('NOT RELEVANT', False), ('garbage', None),
    ('preamble\nREJECT\nRELEVANT', False), ('RELEVANT\nREJECT', True),
])
def test_relevance_strict(raw, expected):
    assert TextGen._parse_relevance(raw)[0] is expected


def test_relevance_invalid_cache_and_fallback():
    db = SimpleNamespace(cache_get=Mock(return_value='garbage'), cache_set=Mock())
    fallback = SimpleNamespace(relevance=Mock(return_value=(True, 'ok')))
    gen = generator('IRRELEVANT', fallback, db)
    assert gen.relevance('vacancy', Profile()) == (True, 'ok')
    db.cache_set.assert_not_called()
    gen.fallback = None
    with pytest.raises(RuntimeError, match='вердикт'):
        gen.relevance('vacancy', Profile())
    db.cache_set.assert_not_called()


def test_empty_deepseek_falls_back():
    fallback = SimpleNamespace(relevance=Mock(return_value=(True, 'fallback')))
    gen = generator('', fallback)
    gen.provider = 'deepseek'
    gen.request_attempts = 1
    gen.request_timeout_sec = 1
    gen._abandoned_lock = threading.Lock()
    gen._abandoned_workers = []
    gen.client = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(
        create=Mock(return_value=SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=None))])))))
    gen._call = TextGen._call.__get__(gen)
    assert gen.relevance('vacancy', Profile()) == (True, 'fallback')


def test_score_invalid_fallback_and_raise():
    assert TextGen._parse_score('2025')[0] is None
    fallback = SimpleNamespace(match_score=Mock(return_value=(75, 'ok')))
    gen = generator('garbage', fallback)
    assert gen.match_score('v', Profile()) == (75, 'ok')
    gen.fallback = None
    with pytest.raises(RuntimeError):
        gen.match_score('v', Profile())


@pytest.mark.parametrize('raw, expected', [
    ('75\nok', 75), ('**Score: 75**', 75), ('Оценка: 80%', 80),
    ('Match: 100/100', 100), ('I cannot score this 5-year role', None),
    ('2025', None), ('101', None), ('75.5', None),
])
def test_score_requires_leading_number(raw, expected):
    assert TextGen._parse_score(raw)[0] == expected


@pytest.mark.parametrize('raw, expected', [
    ('{"score": 75}', 75), ('{"score": 75.0}', 75),
    ('{"score": " 75 "}', 75), ('{"score": true}', None),
    ('{"score": 75.5}', None), ('{"score": "75.0"}', None),
    ('{"score": 101.0}', None), ('{"score": null}', None),
])
def test_analysis_int_like_scores(raw, expected):
    assert TextGen._parse_analysis(raw)['score'] == expected


def test_analysis_rejects_unrelated_numbers_and_falls_back():
    assert TextGen._parse_analysis('2025')["score"] is None
    assert TextGen._parse_analysis('{"salary": 2025}')["score"] is None
    assert TextGen._parse_analysis('score: 55')["score"] == 55
    assert TextGen._parse_analysis('{"score": 101}')["score"] is None
    fallback = SimpleNamespace(analyze_vacancy=Mock(return_value={'score': 60, 'reason': 'ok'}))
    gen = generator('2025', fallback)
    assert gen.analyze_vacancy('v', Profile())['score'] == 60
    gen.fallback = None
    assert gen.analyze_vacancy('v', Profile())['reason'] == 'ответ LLM не распознан'


def test_contacts_private_and_digits_allowed():
    profile = Profile(contacts={'email': 'candidate.test4821@example.com', 'telegram': '@person4567'})
    assert 'candidate.test4821' not in render_profile(profile)
    assert from_profile(profile).check('candidate.test4821@example.com @person4567') == []
    assert any('4821' in violation for violation in
               from_profile(profile).check('candidate.test4821@example.com 4821'))
    guard = LetterGuard(allowed_contacts={'candidate.test4821@example.com', '@person4567'})
    assert guard.check('candidate.test4821@example.com @person4567') == []


@pytest.mark.parametrize('path', ['../cv.pdf', '/tmp/cv.pdf', '\\tmp\\cv.pdf', 'C:\\temp\\cv.pdf'])
def test_cv_config_rejects_unsafe_paths(path):
    with pytest.raises(ValueError):
        Config(cv_path=path)
    with pytest.raises(ValueError):
        ResumeBinding(key='x', title='x', profile='x', cv_path=path)


def test_cv_path_containment(tmp_path):
    root = tmp_path / 'root'
    (root / 'data' / 'cv').mkdir(parents=True)
    assert cv_path_allowed(root, 'data/cv/a.pdf') == root / 'data' / 'cv' / 'a.pdf'
    assert cv_path_allowed(root, '../outside.pdf') is None
    assert cv_path_allowed(root, str(tmp_path / 'outside.pdf')) is None


@pytest.mark.parametrize('error', [OSError, RuntimeError])
def test_cv_path_resolution_error_propagates(tmp_path, monkeypatch, error):
    monkeypatch.setattr(Path, 'resolve', Mock(side_effect=error('failure')))
    with pytest.raises(error):
        cv_path_allowed(tmp_path, 'data/cv/a.pdf')


@pytest.mark.parametrize('error', [OSError, RuntimeError])
def test_deliver_cv_path_resolution_error_stops_send(tmp_path, monkeypatch, error):
    import part_tg_outreach as outreach

    ctx = context()
    ctx.app.root = tmp_path
    monkeypatch.setattr(outreach, 'cv_path_allowed', Mock(side_effect=error('failure')))
    asyncio.run(outreach._deliver(ctx, 1, User(id=123), '@recruiter', 'draft',
                                  cv_path='data/cv/a.pdf'))
    assert ctx.db.row['outreach_status'] == 'needs_manual'
    ctx.tg_client.send_message.assert_not_awaited()
    ctx.tg_client.send_file.assert_not_awaited()
    assert ctx.notifier.send.await_args.args[0] == (
        f'Не удалось проверить путь CV ({error.__name__}) — отправка остановлена.')


def test_cv_path_rejects_symlink_escape(tmp_path):
    root = tmp_path / 'root'
    cv_dir = root / 'data' / 'cv'
    cv_dir.mkdir(parents=True)
    outside = tmp_path / 'outside.pdf'
    outside.write_bytes(b'cv')
    try:
        (cv_dir / 'link.pdf').symlink_to(outside)
    except OSError:
        pytest.skip('symlink creation unavailable')
    assert cv_path_allowed(root, 'data/cv/link.pdf') is None


def test_set_override_atomic(tmp_path, monkeypatch):
    import core.config as config
    target = tmp_path / 'overrides.yaml'
    monkeypatch.setattr(config, 'OVERRIDES_PATH', target)
    config.set_override(['general', 'value'], 7)
    assert yaml.safe_load(target.read_text(encoding='utf-8')) == {'general': {'value': 7}}
    assert list(tmp_path.iterdir()) == [target]
    monkeypatch.setattr(config.os, 'replace', Mock(side_effect=OSError('failure')))
    with pytest.raises(OSError):
        config.set_override(['general', 'value'], 8)
    assert yaml.safe_load(target.read_text(encoding='utf-8'))['general']['value'] == 7
    assert list(tmp_path.iterdir()) == [target]


def test_keyword_reexports():
    from core import direction, text_match
    from part_tg_monitor import filtering
    assert filtering._kw_hit is text_match._kw_hit is direction._kw_hit
    assert filtering.kw_pattern is text_match.kw_pattern
    assert not filtering._kw_hit('through', 'hr')


def test_login_uses_getpass():
    import part_tg_monitor.login as login
    source = Path(login.__file__).read_text(encoding='utf-8')
    assert 'getpass.getpass(' in source
    assert 'будет виден' not in source


def test_autopilot_blocks_injection(monkeypatch):
    import part_tg_outreach as outreach
    ctx = context()
    ctx.app.cfg.general.autopilot.tg_outreach = True
    ctx.db.tg_outreach_autopilot_candidates = lambda *a, **kw: [ctx.db.row.copy()]
    ctx.textgen.outreach.return_value = 'visit https://evil.example.com/steal'
    monkeypatch.setattr(outreach, '_resolve', AsyncMock(return_value=User(id=123)))
    asyncio.run(outreach.autopilot_tick(ctx))
    assert ctx.db.row['outreach_status'] == 'needs_manual'
    ctx.tg_client.send_message.assert_not_awaited()
    assert 'подозрительное содержимое' in ctx.notifier.send.await_args.args[0]


def test_manual_guard_warning(monkeypatch):
    import part_tg_outreach as outreach
    ctx = context()
    ctx.textgen.outreach.return_value = 'visit https://evil.example.com/steal'
    monkeypatch.setattr(outreach, '_resolve', AsyncMock(return_value=User(id=123)))
    asyncio.run(outreach.outreach_task(ctx, 1))
    assert 'Проверь письмо' in ctx.notifier.confirm.await_args.kwargs['header']


def test_mail_guard_exception_warns(monkeypatch):
    import part_tg_outreach as outreach
    ctx = context()
    ctx.db.row['apply_method'] = 'email'
    monkeypatch.setattr(outreach, 'from_profile', Mock(side_effect=ValueError('bad profile')))
    asyncio.run(outreach.mail_task(ctx, 1))
    assert 'не удалось проверить письмо (ValueError)' in ctx.notifier.send.await_args.args[0]


def test_send_status_order_and_outside_cv(tmp_path):
    import part_tg_outreach as outreach
    ctx = context()
    ctx.app.root = tmp_path
    async def send(*args):
        assert ctx.db.row['outreach_status'] == 'sending'
    ctx.tg_client.send_message.side_effect = send
    asyncio.run(outreach._deliver(ctx, 1, User(id=123), '@recruiter', 'draft'))
    assert ctx.db.row['outreach_status'] == 'sent'
    ctx = context()
    ctx.app.root = tmp_path
    asyncio.run(outreach._deliver(ctx, 1, User(id=123), '@recruiter', 'draft', cv_path='../outside.pdf'))
    assert ctx.db.row['outreach_status'] == 'needs_manual'
    ctx.tg_client.send_message.assert_not_awaited()
    ctx.tg_client.send_file.assert_not_awaited()
