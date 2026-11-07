#!/usr/bin/env python3
"""Разведка нативного поиска постов Telegram по хэштегу (channels.searchPosts).

  --session PATH uses a separate account session; --session PATH login authorizes it
  interactively. Never use the bot's own session path for this option.

Перенесено из пробников сессии 07.11 (см. память `tg-hashtag-search-probe`, ROADMAP «Хэштег-discovery»).

Подкоманды:
  quota [--query Q]          — остаток квоты поиска (checkSearchPostsFlood; read-only, квоту НЕ тратит)
  search TAG [--pages N]     — N страниц по 50 постов по хэштегу, паузы 20–40 с, стоп на FloodWait
  analyze [FILE ...]         — разбор сохранённых JSONL: реальные каналы (views>20 И не бродкаст), новые vs каталог

Безопасность:
  * путь `hashtag=` бесплатный (проверено 07.11, 22 вызова); текстовый `query=` ПЛАТНЫЙ — тут не используется;
  * `allow_paid_stars` не передаётся никогда → списать Stars невозможно;
  * живой `data/jobbot.session` не трогается: auth key копируется в память (sqlite backup → StringSession),
    `receive_updates=False`. Бот может работать параллельно (это не второй экземпляр бота: не поллит aiogram,
    не пишет в БД бота и в файл сессии).
Сырьё пишется в `data/tg_hashtag_pool/` (в .gitignore) ДО печати.
"""
from __future__ import annotations

import argparse
import asyncio
import getpass
import json
import random
import sqlite3
import sys
from collections import Counter
from datetime import UTC, datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

for _s in (sys.stdout, sys.stderr):
    try:
        _s.reconfigure(encoding="utf-8", errors="replace")
    except (AttributeError, OSError):
        pass

from core.config import PROJECT_ROOT, TG_SESSION_PATH, Settings, load_app  # noqa: E402
from part_tg_monitor.hashtag_discovery import (  # noqa: E402
    broadcast_keys,
    clean_tag,
    post_rows,
    real_rows,
)

POOL_DIR = PROJECT_ROOT / "data" / "tg_hashtag_pool"
DB_PATH = PROJECT_ROOT / "data" / "db.sqlite"
PAGE_LIMIT = 50
MIN_VIEWS = 20
BROADCAST_MIN_CHANNELS = 3


# ---------- чистая логика (без сети) ----------

def channel_key(r: dict) -> str:
    return r.get("username") or f"id:{r.get('channel_id')}"


# ---------- I/O ----------

def load_string_session():
    from telethon.crypto import AuthKey
    from telethon.sessions import StringSession

    src = sqlite3.connect(f"file:{TG_SESSION_PATH}.session?mode=ro", uri=True)
    mem = sqlite3.connect(":memory:")
    try:
        src.backup(mem)
        row = mem.execute("select dc_id, server_address, port, auth_key from sessions").fetchone()
    finally:
        src.close()
        mem.close()
    if not row:
        raise SystemExit("в файле сессии нет записи sessions")
    dc_id, addr, port, key = row
    ss = StringSession()
    ss.set_dc(dc_id, addr, port)
    ss.auth_key = AuthKey(key)
    return ss


def _session_path(path: str) -> str:
    resolved = (PROJECT_ROOT / path).resolve()
    session_file = Path(str(resolved) if path.endswith('.session') else str(resolved) + '.session')
    bot_file = Path(f"{TG_SESSION_PATH}.session").resolve()
    if (session_file == bot_file or session_file.name.casefold() == bot_file.name.casefold()
            or Path(path).name.casefold() == bot_file.name.casefold()):
        raise ValueError("--session must not use the bot's session file")
    return str(resolved)


async def _client(session=None, *, login=False):
    from telethon import TelegramClient

    s = Settings()
    # flood_sleep_threshold=0: любой FloodWait поднимается исключением (иначе Telethon молча спит и ретраит
    # флуды до 60 с — противоречит правилу «стоп на флуде»).
    client = TelegramClient(_session_path(session) if session else load_string_session(), s.tg_api_id, s.tg_api_hash,
                            receive_updates=False, flood_sleep_threshold=0)
    try:
        await client.connect()
        if not login and not await client.is_user_authorized():
            raise SystemExit("Telethon-сессия не авторизована")
    except BaseException:
        await client.disconnect()
        raise
    return client


async def _remains(client, label: str, query: str | None = None) -> None:
    from telethon.tl.functions.channels import CheckSearchPostsFloodRequest

    r = await client(CheckSearchPostsFloodRequest(query=query))
    print(f"[quota {label}] query={query!r} remains={r.remains}/{r.total_daily} "
          f"query_is_free={r.query_is_free} stars={r.stars_amount} wait_till={r.wait_till}")


async def cmd_quota(args) -> None:
    client = await _client(args.session)
    try:
        await _remains(client, "now", args.query)
    finally:
        await client.disconnect()


async def cmd_search(args) -> None:
    from telethon.errors import FloodWaitError
    from telethon.tl.functions.channels import SearchPostsRequest
    from telethon.tl.types import InputPeerChannel, InputPeerEmpty

    tag = clean_tag(args.tag)
    if tag is None:
        raise SystemExit(f"недопустимый хэштег: {args.tag!r}")
    POOL_DIR.mkdir(parents=True, exist_ok=True)
    fn = POOL_DIR / f"{tag}_pages_{datetime.now(UTC):%Y%m%d_%H%M%S}.jsonl"
    if fn.resolve().parent != POOL_DIR.resolve():
        raise SystemExit("путь вывода вне data/tg_hashtag_pool")
    saved = 0
    flooded = False
    client = await _client(args.session)
    try:
        await _remains(client, "before")
        rate, peer, oid = 0, InputPeerEmpty(), 0
        for page in range(1, args.pages + 1):
            try:
                res = await client(SearchPostsRequest(
                    offset_rate=rate, offset_peer=peer, offset_id=oid, limit=PAGE_LIMIT, hashtag=tag))
            except FloodWaitError as e:
                print(f"page {page}: FloodWait {e.seconds}s -> STOP")
                flooded = True
                break
            chats = {c.id: c for c in res.chats}
            rows = post_rows(res.messages, res.chats)
            for row in rows:
                row['page'] = page
            with fn.open("a", encoding="utf-8") as f:
                for r in rows:
                    f.write(json.dumps(r, ensure_ascii=False) + "\n")
            saved += len(rows)
            dates = sorted(r["date"] for r in rows if r["date"])
            print(f"page {page}: {len(rows)} posts, total_count={getattr(res, 'count', None)}, "
                  f"{dates[0] if dates else '-'} .. {dates[-1] if dates else '-'}")
            if not rows or not getattr(res, "next_rate", None):
                print("no more pages")
                break
            last = res.messages[-1]
            ch = chats.get(getattr(last.peer_id, "channel_id", None))
            if ch is None or getattr(ch, "access_hash", None) is None:
                # без верного offset_peer пагинация может повторить/пропустить выдачу — не гадаем
                print(f"page {page}: нет peer/access_hash последнего поста -> STOP пагинации")
                break
            rate = res.next_rate
            peer = InputPeerChannel(ch.id, ch.access_hash)
            oid = last.id
            if page < args.pages:
                await asyncio.sleep(random.uniform(20, 40))
        if not flooded:  # после флуда — никаких лишних вызовов
            await _remains(client, "after")
    finally:
        await client.disconnect()
    if not saved:
        print("ничего не сохранено")
        return
    print("saved:", fn)
    analyze([fn])


def analyze(files: list[Path]) -> None:
    rows = []
    for f in files:
        rows += [json.loads(line) for line in f.read_text(encoding="utf-8").splitlines() if line.strip()]
    # класс B: без каталога/списка мониторинга вердикт «NEW» был бы ложным — тогда не сравниваем вовсе
    cat: set[str] | None = None
    if DB_PATH.is_file():
        try:
            con = sqlite3.connect(f"file:{DB_PATH}?mode=ro", uri=True)
            try:
                cat = {u.lower() for (u,) in con.execute(
                    "select username from channel_catalog where username is not null")}
            finally:
                con.close()
        except sqlite3.Error as e:
            print("WARN: каталог недоступен:", e)
    else:
        print("WARN: нет", DB_PATH)
    mon: set[str] | None
    try:
        mon = {c.lower().lstrip("@") for c in load_app().cfg.tg_monitor.channels}
    except Exception as e:
        print("WARN: список мониторинга недоступен:", e)
        mon = None
    compare = cat is not None and mon is not None
    cat, mon = cat or set(), mon or set()
    if not compare:
        print("WARN: сравнение с каталогом/мониторингом НЕДОСТУПНО — метки NEW/CAT/MON не выводятся")
    good = real_rows(rows, min_job_signal=0)
    per = Counter(channel_key(r) for r in good)
    new = set(per) - cat - mon
    print(f"\nposts {len(rows)} | channels {len({channel_key(r) for r in rows})} | "
          f"broadcast texts {len(broadcast_keys(rows))} | real posts {len(good)} | "
          f"real channels {len(per)} | NEW {len(new) if compare else 'n/a'}")
    for u, n in per.most_common():
        tag = ("MON" if u in mon else ("CAT" if u in cat else "NEW")) if compare else "?"
        sample = next(r for r in good if channel_key(r) == u)
        print(f"  {tag} @{u} x{n} views={sample.get('views')} | "
              f"{(sample.get('text') or '')[:110].replace(chr(10), ' ')}")


async def cmd_login(args) -> None:
    import qrcode
    from telethon.errors import PasswordHashInvalidError, SessionPasswordNeededError

    if not args.session:
        raise ValueError('login requires --session')
    qr_path = PROJECT_ROOT / 'data' / 'tg_login_qr.png'
    client = None
    try:
        client = await _client(args.session, login=True)
        if not await client.is_user_authorized():
            for _ in range(10):
                qr = await client.qr_login()
                image = qrcode.QRCode(border=1)
                image.add_data(qr.url)
                image.print_ascii(invert=True)
                qr_path.parent.mkdir(parents=True, exist_ok=True)
                image.make_image().save(qr_path)
                print(f'QR: {qr_path}')
                print('Телефон со вторым аккаунтом → Настройки → Устройства → Подключить устройство → отсканируй QR')
                timeout = max(0, (qr.expires - datetime.now(UTC)).total_seconds())
                try:
                    await qr.wait(timeout=timeout)
                except TimeoutError:
                    continue
                except SessionPasswordNeededError:
                    for _ in range(3):
                        try:
                            await client.sign_in(password=getpass.getpass('Облачный пароль: '))
                            break
                        except PasswordHashInvalidError:
                            print('Неверный пароль')
                    else:
                        print('Три неверные попытки. Запустите login снова.')
                        return
                break
            else:
                print('QR-код истёк 10 раз. Запустите login снова.')
                return
        me = await client.get_me()
        print(f"{me.first_name or ''} @{me.username or ''} {me.id}")
    finally:
        try:
            qr_path.unlink(missing_ok=True)
        finally:
            if client is not None:
                await client.disconnect()


def main() -> None:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument('--session', help='separate account session path')
    sub = p.add_subparsers(dest="cmd", required=True)
    sub.add_parser('login')
    q = sub.add_parser("quota")
    q.add_argument("--query", default=None)
    s = sub.add_parser("search")
    s.add_argument("tag")
    s.add_argument("--pages", type=int, default=10)
    a = sub.add_parser("analyze")
    a.add_argument("files", nargs="*", type=Path)
    args = p.parse_args()
    if args.cmd == 'login' and not args.session:
        p.error('login requires --session')
    if args.session:
        try:
            _session_path(args.session)
        except ValueError as exc:
            p.error(str(exc))
    if args.cmd == 'login':
        asyncio.run(cmd_login(args))
    elif args.cmd == "quota":
        asyncio.run(cmd_quota(args))
    elif args.cmd == "search":
        if not 1 <= args.pages <= 50:
            raise SystemExit("--pages: 1..50")
        asyncio.run(cmd_search(args))
    else:
        files = args.files or sorted(POOL_DIR.glob("*_pages_*.jsonl"))
        if not files:
            raise SystemExit(f"нет файлов в {POOL_DIR}")
        analyze(files)


if __name__ == "__main__":
    main()
