"""Логин Telethon под твоим user-аккаунтом через QR-код.

Запусти ОДИН РАЗ в терминале:
    python -m part_tg_monitor.login

Откроется картинка с QR (data/qr_login.png). В Telegram:
    Настройки -> Устройства -> Подключить устройство -> сканируй QR.
После сканирования (и ввода облачного пароля, если включена 2FA) создаётся
файл сессии data/jobbot.session — дальше бот использует его сам.
"""
from __future__ import annotations

import asyncio
import getpass
import os

import qrcode
from telethon import TelegramClient
from telethon.errors import PasswordHashInvalidError, SessionPasswordNeededError

from core.config import PROJECT_ROOT, TG_SESSION_PATH, load_app

QR_PNG = PROJECT_ROOT / "data" / "qr_login.png"


def _show_qr(url: str, first: bool) -> None:
    img = qrcode.make(url)
    img.save(QR_PNG)
    # дублируем ASCII-версией прямо в терминал (на случай, если картинка не открылась)
    qr = qrcode.QRCode()
    qr.add_data(url)
    qr.print_ascii(invert=True)
    if first:
        try:
            os.startfile(str(QR_PNG))  # откроем картинку в просмотрщике (Windows)
        except Exception:
            pass
    print(f"QR также сохранён: {QR_PNG}")


async def main() -> None:
    app = load_app()
    s = app.settings
    if not s.tg_api_id or not s.tg_api_hash:
        print("Сначала заполни TG_API_ID и TG_API_HASH в .env.")
        return

    client = TelegramClient(str(TG_SESSION_PATH), s.tg_api_id, s.tg_api_hash)
    await client.connect()

    if await client.is_user_authorized():
        me = await client.get_me()
        print(f"Уже авторизован как {me.first_name}. Сессия: {TG_SESSION_PATH}.session")
        await client.disconnect()
        return

    print("Открой Telegram -> Настройки -> Устройства -> Подключить устройство "
          "-> наведи камеру на QR ниже.\n")

    qr_login = await client.qr_login()
    authorized = False
    first = True
    while not authorized:
        _show_qr(qr_login.url, first)
        first = False
        print("Жду сканирования... (QR обновляется автоматически)\n")
        try:
            await qr_login.wait(timeout=40)
            authorized = True
        except TimeoutError:
            await qr_login.recreate()  # токен QR истёк — показываем новый
        except SessionPasswordNeededError:
            # QR уже принят, нужен только облачный пароль 2FA. Повторяем, пока не верный.
            while not authorized:
                pwd = getpass.getpass("Включена 2FA. Введи облачный пароль: ").strip()
                try:
                    await client.sign_in(password=pwd)
                    authorized = True
                except PasswordHashInvalidError:
                    print("Неверный пароль. Проверь раскладку/регистр и попробуй снова.\n")

    me = await client.get_me()
    uname = f"@{me.username}" if getattr(me, "username", None) else "(без username)"
    print(f"\nГотово. Авторизован как {me.first_name} {uname}.")
    print(f"Сессия сохранена: {TG_SESSION_PATH}.session")
    try:
        QR_PNG.unlink(missing_ok=True)  # QR больше не нужен
    except Exception:
        pass
    await client.disconnect()


if __name__ == "__main__":
    asyncio.run(main())
