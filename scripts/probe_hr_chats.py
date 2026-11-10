#!/usr/bin/env python3
"""Read-only reconnaissance of public Telegram group chats."""
from __future__ import annotations

import argparse
import asyncio
import json
import logging
import random
import re
import sys
from datetime import UTC, datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from core.catalog import looks_like_job_post  # noqa: E402
from scripts.tg_hashtag import _client, _session_path  # noqa: E402

OUTPUT_DIR = ROOT / "data" / "hr_chats_probe"
log = logging.getLogger(__name__)


def filter_megagroups(chats):
    """Return unique public megagroups, preserving their original order."""
    result, seen = [], set()
    for chat in chats:
        username = getattr(chat, "username", None)
        if not getattr(chat, "megagroup", False) or not username:
            continue
        key = username.casefold()
        if key not in seen:
            seen.add(key)
            result.append(chat)
    return result


def summarize_history(messages, now=None):
    """Summarize the observed history; rates are unavailable for a zero span."""
    messages = list(messages)
    dates = sorted(m.date for m in messages if m.date is not None)
    jobs = [m for m in messages if looks_like_job_post(m.message or "")]
    days = (dates[-1] - dates[0]).total_seconds() / 86400 if len(dates) > 1 else 0
    return {
        "messages_read": len(messages),
        "first_date": dates[0].isoformat() if dates else None,
        "last_date": dates[-1].isoformat() if dates else None,
        "messages_per_day": len(messages) / days if days else None,
        "vacancy_like_count": len(jobs),
        "vacancy_like_per_day": len(jobs) / days if days else None,
        "text_share": (sum(bool((m.message or "").strip()) for m in messages) / len(messages)
                       if messages else None),
        "distinct_vacancy_senders": len({m.sender_id for m in jobs if m.sender_id is not None}),
        "samples": [" ".join((m.message or "").split())[:200] for m in jobs[:5]],
    }


def parse_args(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--session", required=True, help="separate authorized session path")
    sub = parser.add_subparsers(dest="command", required=True)
    search = sub.add_parser("search")
    search.add_argument("queries", nargs="+")
    read = sub.add_parser("read")
    read.add_argument("usernames", nargs="+")
    read.add_argument("--limit", type=int, default=200)
    args = parser.parse_args(argv)
    try:
        _session_path(args.session)
    except ValueError as exc:
        parser.error(str(exc))
    if args.command == "search" and len(args.queries) > 5:
        parser.error("search accepts at most 5 queries")
    if args.command == "read":
        if len(args.usernames) > 3:
            parser.error("read accepts at most 3 usernames")
        if not 1 <= args.limit <= 500:
            parser.error("--limit must be between 1 and 500")
        if any(not re.fullmatch(r"@?[A-Za-z0-9_]+", u) for u in args.usernames):
            parser.error("read accepts usernames only")
        args.usernames = [u.lstrip("@") for u in args.usernames]
    return args


def throttle_calls(client):
    """Throttle each Telethon request, including get_messages pagination."""
    original = client._call
    called = False

    async def throttled(*args, **kwargs):
        nonlocal called
        if called:
            await asyncio.sleep(random.uniform(20, 40))
        called = True
        return await original(*args, **kwargs)

    client._call = throttled


async def run(args):
    from telethon.errors import ChannelPrivateError, ChatAdminRequiredError, FloodWaitError
    from telethon.tl.functions.contacts import SearchRequest

    result = {"command": args.command, "results": [], "flood_wait_seconds": None}
    client = None
    try:
        client = await _client(args.session)
        throttle_calls(client)
        # _client checks authorization via Telegram before returning.
        await asyncio.sleep(random.uniform(20, 40))
        if args.command == "search":
            seen = set()
            for query in args.queries:
                try:
                    response = await client(SearchRequest(q=query, limit=20))
                    for chat in filter_megagroups(response.chats):
                        if chat.username.casefold() in seen:
                            continue
                        seen.add(chat.username.casefold())
                        row = {"username": chat.username, "title": chat.title,
                               "participants_count": getattr(chat, "participants_count", None)}
                        result["results"].append(row)
                        print(f"@{row['username']} | {row['title']} | participants: {row['participants_count']}")
                except FloodWaitError:
                    raise
                except Exception as exc:
                    log.warning("Search %r failed: %s", query, exc)
                    result["results"].append({"query": query, "status": "error", "reason": str(exc)})
        else:
            for username in args.usernames:
                try:
                    entity = await client.get_entity(username)
                    messages = await client.get_messages(entity, limit=args.limit)
                    row = {"username": username, "status": "readable", **summarize_history(messages)}
                except FloodWaitError:
                    raise
                except (ChannelPrivateError, ChatAdminRequiredError) as exc:
                    row = {"username": username, "status": "not readable without join", "reason": str(exc)}
                    log.warning("@%s: %s", username, exc)
                except Exception as exc:
                    row = {"username": username, "status": "error", "reason": str(exc)}
                    log.warning("@%s: %s", username, exc)
                result["results"].append(row)
                print(json.dumps(row, ensure_ascii=False, indent=2))
    except FloodWaitError as exc:
        result["flood_wait_seconds"] = exc.seconds
        print(f"FloodWait: {exc.seconds}s; stopping immediately")
    finally:
        try:
            if client is not None:
                await client.disconnect()
        finally:
            OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
            path = OUTPUT_DIR / f"{args.command}_{datetime.now(UTC):%Y%m%d_%H%M%S}.json"
            with path.open("x", encoding="utf-8") as output:
                json.dump(result, output, ensure_ascii=False, indent=2)
            print(f"Saved: {path}")


def main():
    logging.basicConfig(level=logging.WARNING, format="%(levelname)s: %(message)s")
    asyncio.run(run(parse_args()))


if __name__ == "__main__":
    main()
