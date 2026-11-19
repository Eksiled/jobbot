#!/usr/bin/env python3
"""Read-only reconnaissance of public Telegram group chats."""
from __future__ import annotations

import argparse
import asyncio
import copy
import json
import logging
import random
import re
import sys
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from core.catalog import looks_like_job_post  # noqa: E402
from core.config import load_app  # noqa: E402
from core.text_gen import build_textgen  # noqa: E402
from part_tg_monitor import _classify, _entity_urls, _message_origin  # noqa: E402
from part_tg_monitor.filtering import classify_apply, extract_contact, first_telegram_contact  # noqa: E402
from part_tg_outreach.routing import target_username  # noqa: E402
from scripts.tg_hashtag import _client, _session_path  # noqa: E402

OUTPUT_DIR = ROOT / "data" / "hr_chats_probe"
log = logging.getLogger(__name__)


def message_record(username, msg):
    """Extract a message using only cached Telegram data."""
    text = getattr(msg, "message", None) or ""
    if not text.strip():
        return None
    sender_id, sender_username, _, _ = _message_origin(msg)
    date = getattr(msg, "date", None)
    return {"chat": username, "id": msg.id, "date": date.isoformat() if date else None,
            "text": text, "sender_id": sender_id, "sender_username": sender_username,
            "hidden_urls": _entity_urls(msg)}


def write_jsonl(path, records):
    """Write records exclusively as UTF-8 JSON lines."""
    with path.open("x", encoding="utf-8") as output:
        for record in records:
            output.write(json.dumps(record, ensure_ascii=False) + "\n")


def read_jsonl(path):
    """Read records and count malformed nonblank lines."""
    records, skipped = [], 0
    with path.open(encoding="utf-8") as source:
        for number, line in enumerate(source, 1):
            if not line.strip():
                continue
            try:
                record = json.loads(line)
                if not isinstance(record, dict):
                    raise ValueError("expected an object")
                if not isinstance(record.get("chat"), str) or not record["chat"].strip():
                    raise ValueError("chat must be a non-empty string")
                if not isinstance(record.get("text"), str):
                    raise ValueError("text must be a string")
                date = record.get("date")
                if date is not None:
                    if not isinstance(date, str):
                        raise ValueError("date must be an ISO string or null")
                    datetime.fromisoformat(date.replace("Z", "+00:00"))
                sender_id = record.get("sender_id")
                if sender_id is not None and type(sender_id) is not int:
                    raise ValueError("sender_id must be an integer or null")
                sender_username = record.get("sender_username")
                if sender_username is not None and not isinstance(sender_username, str):
                    raise ValueError("sender_username must be a string or null")
                urls = record.get("hidden_urls", [])
                if not isinstance(urls, list) or any(not isinstance(url, str) for url in urls):
                    raise ValueError("hidden_urls must be a list of strings")
                records.append(record)
            except (ValueError, json.JSONDecodeError) as exc:
                skipped += 1
                log.warning("%s line %d: malformed JSONL: %s", path, number, exc)
    return records, skipped


def contact_details(record):
    """Determine contact reachability from the saved message alone."""
    text = record["text"]
    contact = extract_contact(text)
    urls = record.get("hidden_urls") or []
    method, _ = classify_apply("\n".join([text, *urls]), contact, body_text=text)
    if method in ("none", "phone"):
        tg = first_telegram_contact(urls, exclude=record["chat"].lstrip("@"))
        if tg:
            contact = tg
            method = "telegram"
    text_target = target_username(contact, None)
    addressee = target_username(contact, record.get("sender_username"))
    return {"addressee": addressee,
            "addressee_source": "text" if text_target else "author" if addressee else None,
            "apply_method": method,
            "reachable": bool(addressee or method in ("email", "hh", "linkedin", "site"))}


class CountingTextGen:
    """Count and strictly cap relevance attempts, including classifier retries."""

    def __init__(self, textgen, cap):
        self.textgen, self.cap, self.calls = textgen, cap, 0

    def relevance(self, text, profile):
        """Delegate an attempt only while the cap permits it."""
        if self.calls >= self.cap:
            raise RuntimeError("LLM call cap reached")
        self.calls += 1
        return self.textgen.relevance(text, profile)


def _build_probe_textgen(app, log):
    return build_textgen(app.cfg.models.model_copy(update={"request_attempts": 1}), app.settings,
                         db=None, log=log, profiles=[app.profile, *app.profiles.values()],
                         country_names_ru=app.cfg.onboard_form.country_names_ru,
                         country_groups=app.cfg.scoring_v2.country_groups)


async def classify_records(records, app, textgen, *, use_llm, llm_cap, log):
    """Apply the bot classifier in two stages and return verdicts and call count."""
    offline_app = copy.deepcopy(app)
    offline_app.cfg.tg_monitor.filter.use_llm = False
    llm_app = copy.deepcopy(app)
    llm_app.cfg.tg_monitor.filter.use_llm = True
    keyword_ctx = SimpleNamespace(app=offline_app, textgen=None, log=log)
    proxy = CountingTextGen(textgen, llm_cap) if textgen is not None else None
    results = []
    for record in records:
        verdict, _, _ = await _classify(keyword_ctx, record["text"])
        status = "rejected_keyword"
        if verdict == "relevant":
            status = "vacancy"
            if use_llm:
                active = proxy if proxy is not None and proxy.calls < llm_cap else None
                ctx = SimpleNamespace(app=llm_app, textgen=active, log=log)
                calls_before = proxy.calls if proxy else 0
                verdict, _, reason = await _classify(ctx, record["text"])
                if active is None or proxy.calls == calls_before or verdict == "error" or (verdict == "maybe" and "LLM недоступен" in reason):
                    status = "not_evaluated"
                elif verdict == "rejected":
                    status = "rejected_llm"
                elif verdict != "relevant":
                    status = "not_evaluated"
        row = {**record, "status": status}
        if status == "vacancy":
            row.update(contact_details(record))
        results.append(row)
    return results, proxy.calls if proxy else 0


def summarize_filtered(records, *, llm=True, llm_calls_used=0, llm_cap=150):
    """Aggregate verdicts by chat and across the complete observation window."""
    def summarize(rows):
        vacancies = [r for r in rows if r["status"] == "vacancy"]
        dates = sorted(datetime.fromisoformat(r["date"].replace("Z", "+00:00"))
                       for r in rows if r.get("date"))
        days = (dates[-1] - dates[0]).total_seconds() / 86400 if len(dates) > 1 else 0
        return {"messages_read": len(rows),
                "keyword_passed": sum(r["status"] != "rejected_keyword" for r in rows),
                "vacancies": len(vacancies), "llm_passed": len(vacancies) if llm else None, "llm": llm,
                "rejected_llm": sum(r["status"] == "rejected_llm" for r in rows),
                "not_evaluated": sum(r["status"] == "not_evaluated" for r in rows),
                "first_date": dates[0].isoformat() if dates else None,
                "last_date": dates[-1].isoformat() if dates else None,
                "days_span": days, "vacancies_per_day": len(vacancies) / days if days else None,
                "unique_senders": len({r.get("sender_id") for r in vacancies if r.get("sender_id") is not None}),
                "reachable_vacancies": sum(bool(r.get("reachable")) for r in vacancies),
                "addressee_from_text": sum(r.get("addressee_source") == "text" for r in vacancies),
                "addressee_from_author": sum(r.get("addressee_source") == "author" for r in vacancies),
                "samples": [{"date": r.get("date"), "sender_username": r.get("sender_username"),
                             "addressee": r.get("addressee"), "apply_method": r.get("apply_method"),
                             "text": " ".join(r["text"].split())[:300]} for r in vacancies[:5]]}

    records = list(records)
    chats = {}
    for record in records:
        chats.setdefault(record["chat"], []).append(record)
    return {"chats": {chat: summarize(rows) for chat, rows in chats.items()},
            "totals": summarize(records), "llm_calls_used": llm_calls_used, "llm_cap": llm_cap}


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
    parser.add_argument("--session", help="separate authorized session path")
    sub = parser.add_subparsers(dest="command", required=True)
    search = sub.add_parser("search")
    search.add_argument("queries", nargs="+")
    read = sub.add_parser("read")
    read.add_argument("usernames", nargs="+")
    read.add_argument("--limit", type=int, default=200)
    filtering = sub.add_parser("filter")
    filtering.add_argument("jsonl", nargs="+", type=Path)
    filtering.add_argument("--no-llm", action="store_true")
    filtering.add_argument("--llm-cap", type=int, default=150)
    args = parser.parse_args(argv)
    if args.command in ("search", "read"):
        if not args.session:
            parser.error("--session is required for search and read")
        try:
            _session_path(args.session)
        except ValueError as exc:
            parser.error(str(exc))
    if args.command == "filter" and args.llm_cap < 0:
        parser.error("--llm-cap must be nonnegative")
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
                    OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
                    path = OUTPUT_DIR / f"messages_{username}_{datetime.now(UTC):%Y%m%d_%H%M%S_%f}.jsonl"
                    records = (record for msg in messages if (record := message_record(username, msg)))
                    write_jsonl(path, records)
                    row = {"username": username, "status": "readable", **summarize_history(messages),
                           "messages_file": str(path)}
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


async def run_filter(args):
    """Classify saved JSONL files without creating a Telegram client or database."""
    records, skipped = [], 0
    for path in args.jsonl:
        rows, count = read_jsonl(path)
        records.extend(rows)
        skipped += count
    app = load_app()
    textgen = None if args.no_llm else _build_probe_textgen(app, log)
    verdicts, calls = await classify_records(records, app, textgen, use_llm=not args.no_llm,
                                             llm_cap=args.llm_cap, log=log)
    report = summarize_filtered(verdicts, llm=not args.no_llm, llm_calls_used=calls, llm_cap=args.llm_cap)
    report["skipped_lines"] = skipped
    report["records"] = verdicts
    print("Chat | Messages | Keyword | Vacancies | Not evaluated | Vacancies/day")
    for chat, row in report["chats"].items():
        rate = row["vacancies_per_day"]
        print(f"{chat} | {row['messages_read']} | {row['keyword_passed']} | {row['vacancies']} | "
              f"{row['not_evaluated']} | {rate:.2f}" if rate is not None else
              f"{chat} | {row['messages_read']} | {row['keyword_passed']} | {row['vacancies']} | "
              f"{row['not_evaluated']} | n/a")
    OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
    path = OUTPUT_DIR / f"filter_{datetime.now(UTC):%Y%m%d_%H%M%S_%f}.json"
    with path.open("x", encoding="utf-8") as output:
        json.dump(report, output, ensure_ascii=False, indent=2)
    print(f"Saved: {path}")


def main():
    logging.basicConfig(level=logging.WARNING, format="%(levelname)s: %(message)s")
    args = parse_args()
    asyncio.run(run_filter(args) if args.command == "filter" else run(args))


if __name__ == "__main__":
    main()
