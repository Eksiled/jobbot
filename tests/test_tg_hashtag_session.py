import asyncio
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
import telethon

from scripts import tg_hashtag


def test_bot_session_is_rejected():
    with pytest.raises(ValueError):
        tg_hashtag._session_path(str(tg_hashtag.TG_SESSION_PATH))
    with pytest.raises(ValueError):
        tg_hashtag._session_path(f'{tg_hashtag.TG_SESSION_PATH}.session')


def test_relative_session_uses_project_root(monkeypatch, tmp_path):
    root = tmp_path / 'project'
    root.mkdir()
    monkeypatch.setattr(tg_hashtag, 'PROJECT_ROOT', root)
    monkeypatch.chdir(tmp_path)
    client = SimpleNamespace(connect=AsyncMock(), is_user_authorized=AsyncMock(return_value=True),
                             disconnect=AsyncMock())
    factory = Mock(return_value=client)
    monkeypatch.setattr(telethon, 'TelegramClient', factory)
    monkeypatch.setattr(tg_hashtag, 'Settings', lambda: SimpleNamespace(tg_api_id=1, tg_api_hash='hash'))
    expected = str(root / 'data' / 'second')
    assert tg_hashtag._session_path('data/second') == expected
    asyncio.run(tg_hashtag._client('data/second'))
    factory.assert_called_once_with(expected, 1, 'hash', receive_updates=False, flood_sleep_threshold=0)


@pytest.mark.parametrize('name', ['jobbot', 'jobbot.session', 'JOBBOT.SESSION'])
def test_other_checkout_bot_session_is_rejected(tmp_path, name):
    with pytest.raises(ValueError):
        tg_hashtag._session_path(str(tmp_path / name))


def test_separate_session_login_does_not_copy_bot_session(monkeypatch, tmp_path, capsys):
    client = SimpleNamespace(connect=AsyncMock(), is_user_authorized=AsyncMock(return_value=True),
                             disconnect=AsyncMock(),
                             get_me=AsyncMock(return_value=SimpleNamespace(
                                 first_name='Alice', username='alice', id=42)))
    factory = Mock(return_value=client)
    monkeypatch.setattr(telethon, 'TelegramClient', factory)
    monkeypatch.setattr(tg_hashtag, 'Settings', lambda: SimpleNamespace(tg_api_id=1, tg_api_hash='hash'))
    monkeypatch.setattr(tg_hashtag, 'load_string_session', Mock(side_effect=AssertionError('copied')))
    session = str(tmp_path / 'second.session')
    asyncio.run(tg_hashtag.cmd_login(SimpleNamespace(session=session)))
    factory.assert_called_once_with(session, 1, 'hash', receive_updates=False, flood_sleep_threshold=0)
    client.connect.assert_awaited_once()
    client.disconnect.assert_awaited_once()
    assert capsys.readouterr().out == 'Alice @alice 42\n'


def test_qr_login_retries_and_cleans_png(monkeypatch, tmp_path):
    import qrcode
    from telethon.errors import SessionPasswordNeededError

    qr = SimpleNamespace(url='tg://login?token=test', expires=datetime.now(UTC) + timedelta(seconds=30),
                         wait=AsyncMock(side_effect=[TimeoutError(), SessionPasswordNeededError(None)]))
    client = SimpleNamespace(is_user_authorized=AsyncMock(return_value=False), qr_login=AsyncMock(return_value=qr),
                             sign_in=AsyncMock(), disconnect=AsyncMock(),
                             get_me=AsyncMock(return_value=SimpleNamespace(first_name='Alice', username='alice', id=42)))
    image = Mock()
    monkeypatch.setattr(tg_hashtag, '_client', AsyncMock(return_value=client))
    monkeypatch.setattr(tg_hashtag, 'PROJECT_ROOT', tmp_path)
    monkeypatch.setattr(tg_hashtag.getpass, 'getpass', lambda prompt: 'secret')
    monkeypatch.setattr(qrcode, 'QRCode', Mock(return_value=image))
    png = tmp_path / 'data' / 'tg_login_qr.png'
    png.parent.mkdir()
    png.write_text('old')
    asyncio.run(tg_hashtag.cmd_login(SimpleNamespace(session='second.session')))
    assert client.qr_login.await_count == 2
    assert qr.wait.await_count == 2
    client.sign_in.assert_awaited_once_with(password='secret')
    assert image.make_image.return_value.save.call_count == 2
    assert not png.exists()
    client.disconnect.assert_awaited_once()


@pytest.mark.parametrize('failures', [2, 3])
def test_login_retries_password_and_cleans_up(monkeypatch, tmp_path, capsys, failures):
    import qrcode
    from telethon.errors import PasswordHashInvalidError, SessionPasswordNeededError

    qr = SimpleNamespace(url='tg://login?token=test', expires=datetime.now(UTC) + timedelta(seconds=30),
                         wait=AsyncMock(side_effect=SessionPasswordNeededError(None)))
    errors = [PasswordHashInvalidError(None) for _ in range(failures)]
    client = SimpleNamespace(is_user_authorized=AsyncMock(return_value=False), qr_login=AsyncMock(return_value=qr),
                             sign_in=AsyncMock(side_effect=errors + [None]), disconnect=AsyncMock(),
                             get_me=AsyncMock(return_value=SimpleNamespace(first_name='Alice', username='alice', id=42)))
    monkeypatch.setattr(tg_hashtag, '_client', AsyncMock(return_value=client))
    monkeypatch.setattr(tg_hashtag, 'PROJECT_ROOT', tmp_path)
    monkeypatch.setattr(tg_hashtag.getpass, 'getpass', lambda prompt: 'secret')
    monkeypatch.setattr(qrcode, 'QRCode', Mock())
    png = tmp_path / 'data' / 'tg_login_qr.png'
    png.parent.mkdir()
    png.write_text('old')
    asyncio.run(tg_hashtag.cmd_login(SimpleNamespace(session='second.session')))
    output = capsys.readouterr().out
    assert output.count('Неверный пароль') == failures
    assert 'secret' not in output
    assert client.sign_in.await_count == 3
    assert client.get_me.await_count == (1 if failures == 2 else 0)
    if failures == 3:
        assert 'Три неверные попытки' in output
    assert not png.exists()
    client.disconnect.assert_awaited_once()


def test_login_requires_session(monkeypatch):
    monkeypatch.setattr('sys.argv', ['tg_hashtag.py', 'login'])
    with pytest.raises(SystemExit):
        tg_hashtag.main()


@pytest.mark.parametrize('failure', ['timeouts', 'exception', 'connect'])
def test_login_cleans_png_on_failure(monkeypatch, tmp_path, failure):
    import qrcode

    qr = SimpleNamespace(url='tg://login?token=test', expires=datetime.now(UTC) + timedelta(seconds=30),
                         wait=AsyncMock(side_effect=TimeoutError if failure == 'timeouts' else RuntimeError))
    client = SimpleNamespace(is_user_authorized=AsyncMock(return_value=False), qr_login=AsyncMock(return_value=qr),
                             disconnect=AsyncMock())
    connect = AsyncMock(side_effect=RuntimeError) if failure == 'connect' else AsyncMock(return_value=client)
    monkeypatch.setattr(tg_hashtag, '_client', connect)
    monkeypatch.setattr(tg_hashtag, 'PROJECT_ROOT', tmp_path)
    monkeypatch.setattr(qrcode, 'QRCode', Mock())
    png = tmp_path / 'data' / 'tg_login_qr.png'
    png.parent.mkdir()
    png.write_text('old')
    if failure == 'timeouts':
        asyncio.run(tg_hashtag.cmd_login(SimpleNamespace(session='second.session')))
        assert qr.wait.await_count == 10
    else:
        with pytest.raises(RuntimeError):
            asyncio.run(tg_hashtag.cmd_login(SimpleNamespace(session='second.session')))
    assert not png.exists()
    if failure != 'connect':
        client.disconnect.assert_awaited_once()
