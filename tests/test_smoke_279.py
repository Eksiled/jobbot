import asyncio
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

from core.config import Config
from part_hh import browser
from scripts import smoke_279
from scripts import smoke_live_checks as live


def _install(root):
    return live.Install(root=Path(root), cfg=Config(), profiles={})


def test_offline_and_live_disabled(tmp_path, monkeypatch):
    monkeypatch.delenv('JOBBOT_SMOKE_HH', raising=False)
    results = smoke_279.check_279(_install(tmp_path))
    assert [result.status for result in results] == [live.OK, live.OK, live.SKIP]
    assert 'JOBBOT_SMOKE_HH=1' in results[-1].detail


def test_live_skips_open_profile(tmp_path, monkeypatch):
    monkeypatch.setenv('JOBBOT_SMOKE_HH', '1')
    profile = tmp_path / 'part_hh' / '.hh_profile'
    profile.mkdir(parents=True)
    (profile / 'SingletonLock').touch()
    results = smoke_279.check_279(_install(tmp_path))
    assert results[-1].status == live.SKIP
    assert 'профиль HH сейчас открыт ботом' in results[-1].detail


def test_copy_ignore():
    names = list(smoke_279._IGNORED) + ['BrowserMetrics-123', 'Cookies', 'Default']
    ignored = smoke_279._copy_ignore('profile', names)
    assert ignored == set(names) - {'Cookies', 'Default'}


def test_live_skips_windows_lockfile(tmp_path, monkeypatch):
    monkeypatch.setenv('JOBBOT_SMOKE_HH', '1')
    profile = tmp_path / 'part_hh' / '.hh_profile'
    profile.mkdir(parents=True)
    (profile / 'lockfile').touch()
    results = smoke_279.check_279(_install(tmp_path))
    assert results[-1].status == live.SKIP
    assert 'профиль HH сейчас открыт ботом — повторить позже' in results[-1].detail


def test_live_skips_failed_profile_copy(tmp_path, monkeypatch):
    from core import scoring
    from part_hh import runner

    monkeypatch.setenv('JOBBOT_SMOKE_HH', '1')
    profile = tmp_path / 'part_hh' / '.hh_profile'
    profile.mkdir(parents=True)
    (profile / 'Cookies').touch()
    db = tmp_path / 'data' / 'db.sqlite'
    db.parent.mkdir()
    db.touch()
    monkeypatch.setattr(scoring, 'build_hh_search', lambda *args: object())
    monkeypatch.setattr(runner, '_hh_search_has_roles', lambda search: True)
    monkeypatch.setattr(smoke_279.shutil, 'copy2', lambda src, dst: (_ for _ in ()).throw(OSError()))
    collect = AsyncMock()
    monkeypatch.setattr(smoke_279, '_collect', collect)

    results = smoke_279.check_279(_install(tmp_path))
    assert results[-1].status == live.SKIP
    assert results[-1].detail == 'профиль HH занят: не скопировано 1 файлов — повторить позже'
    collect.assert_not_called()


def test_profile_cleanup_retries_and_warns(tmp_path, monkeypatch, caplog):
    from core import scoring
    from part_hh import runner

    monkeypatch.setenv('JOBBOT_SMOKE_HH', '1')
    profile = tmp_path / 'part_hh' / '.hh_profile'
    profile.mkdir(parents=True)
    (profile / 'Cookies').touch()
    db = tmp_path / 'data' / 'db.sqlite'
    db.parent.mkdir()
    db.touch()
    monkeypatch.setattr(scoring, 'build_hh_search', lambda *args: object())
    monkeypatch.setattr(runner, '_hh_search_has_roles', lambda search: True)
    monkeypatch.setattr(smoke_279.shutil, 'copy2', lambda src, dst: (_ for _ in ()).throw(OSError()))
    monkeypatch.setattr(smoke_279.time, 'sleep', lambda delay: None)
    real_rmtree = smoke_279.shutil.rmtree
    attempts = []

    def retry_rmtree(path):
        attempts.append(path)
        if len(attempts) < 3:
            raise OSError('locked')
        real_rmtree(path)

    monkeypatch.setattr(smoke_279.shutil, 'rmtree', retry_rmtree)
    results = smoke_279.check_279(_install(tmp_path))
    assert len(attempts) == 3
    assert 'WARN:' not in results[-1].detail

    attempts.clear()

    def locked_rmtree(path):
        attempts.append(path)
        raise OSError('locked')

    monkeypatch.setattr(smoke_279.shutil, 'rmtree', locked_rmtree)
    results = smoke_279.check_279(_install(tmp_path))
    assert len(attempts) == 5
    assert results[-1].status == live.FAIL
    assert f'WARN: копия профиля HH с куками осталась: {attempts[0]} — удалить вручную' in results[-1].detail
    assert 'копия профиля HH с куками осталась' in caplog.text
    real_rmtree(attempts[0])


def test_launch_hh_profile_default_and_custom(tmp_path, monkeypatch):
    default = tmp_path / 'default'
    custom = tmp_path / 'custom'
    monkeypatch.setattr(browser, 'HH_PROFILE_DIR', default)
    context = SimpleNamespace(add_init_script=AsyncMock())
    launch = AsyncMock(return_value=context)
    pw = SimpleNamespace(chromium=SimpleNamespace(launch_persistent_context=launch))
    monkeypatch.setattr(browser, 'async_playwright', lambda: SimpleNamespace(start=AsyncMock(return_value=pw)))

    asyncio.run(browser.launch_hh())
    assert launch.call_args.kwargs['user_data_dir'] == str(default)
    asyncio.run(browser.launch_hh(user_data_dir=custom))
    assert launch.call_args.kwargs['user_data_dir'] == str(custom)
