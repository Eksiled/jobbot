#!/usr/bin/env python3
r"""Наполнение каталога каналов из УЖЕ СОБРАННЫХ данных (0 запросов к TGStat, 0 LLM).

Источники:
  1. `data/tgstat_pool/*.jsonl` — посты из TGStat-поиска. Есть тексты ⇒ канал можно
     оценить ЖАНРОВО (постит ли вакансии вообще, независимо от направления).
  2. `discovered_channels` — кандидаты автодискавери. Текстов нет, только агрегаты.
     Канал с relevant_posts>0 точно постит вакансии (HR-релевантные — подмножество
     job-постов) ⇒ оцениваем по нижней границе. У кого relevant_posts=0, жанровость
     НЕИЗВЕСТНА (не ноль!) — заносим без тира, в очередь на дочитывание.
     Именно так не теряются ~212 job-каналов других направлений.

Запуск (из корня проекта):
  .\.venv\Scripts\python.exe scripts\catalog_build.py
  .\.venv\Scripts\python.exe scripts\catalog_build.py --report-only --top 50
"""
from __future__ import annotations

import argparse
import glob
import json
import logging
import re
import sys
from collections import defaultdict
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

for _s in (sys.stdout, sys.stderr):           # см. ловушку кодировки в tgstat_validate
    try:
        _s.reconfigure(encoding="utf-8", errors="replace")
    except (AttributeError, OSError):
        pass

from core.catalog import (  # noqa: E402
    aggregator_streak,
    broadcast_texts,
    catalog_tier,
    channel_quality,
    channel_spam_share,
    is_aggregator,
    job_rate,
    looks_like_job_post,
    name_suggests_job,
)
from core.config import DB_PATH, OnboardCfg, load_cfg  # noqa: E402
from core.db import DB, connect_readonly  # noqa: E402

_TAGS = re.compile(r"<[^>]+>")
POOL_GLOB = str(ROOT / "data" / "tgstat_pool" / "*.jsonl")
# Все папки, куда проект пишет тексты постов: TGStat-поиск, хэштег-поиск/коллектор
# (`scripts/tg_hashtag.py`, `scripts/catalog_collector.py`) и пробы HR-чатов
# (`scripts/probe_hr_chats.py`). Нет папки — просто нет файлов.
ALL_POOL_GLOBS = (
    POOL_GLOB,
    str(ROOT / "data" / "tg_hashtag_pool" / "*.jsonl"),
    str(ROOT / "data" / "hr_chats_probe" / "*.jsonl"),
)
# Minimum pool sample for rating discovery candidates with no relevant posts.
MIN_PREVIEW_POSTS = 5
log = logging.getLogger(__name__)


def load_onboard_config() -> OnboardCfg:
    return load_cfg().onboard


def _clean(text: str) -> str:
    return _TAGS.sub(" ", text or "")


def _iso(ts: int | None) -> str | None:
    if not ts:
        return None
    try:
        return datetime.fromtimestamp(int(ts), UTC).strftime("%Y-%m-%d %H:%M:%S")
    except (ValueError, OSError, OverflowError):
        return None


def _integer(value: object) -> int | None:
    if value is None or value == "":
        return None
    if isinstance(value, bool) or (isinstance(value, float) and not value.is_integer()):
        raise ValueError("ожидалось целое число")
    return int(value)


def _as_pool_record(it: dict) -> dict:
    """Строка Telegram-пула → форма TGStat-пула (`link`, целочисленная `date`, `links`).

    Хэштег-пул/коллектор пишут `username` + `msg_id`, пробы HR-чатов — `chat` + `id`;
    дата у обоих ISO-строкой. Строки с `link` (TGStat, превью) и строки без канала/номера
    поста (отчёты `similar_*.jsonl`) возвращаются как есть. Номер поста у Telegram
    уникален только внутри канала, поэтому id — сама ссылка. Плохая дата → ValueError.
    """
    if it.get("link"):
        return it
    name = it.get("username") or it.get("chat")
    post = it.get("msg_id") if it.get("msg_id") is not None else it.get("id")
    if not isinstance(name, str) or not name.strip().lstrip("@") or post in (None, ""):
        return it
    link = f"t.me/{name.strip().lstrip('@')}/{post}"
    date = it.get("date")
    if isinstance(date, str) and date:
        date = int(datetime.fromisoformat(date).timestamp())
    urls = it.get("hidden_urls") or []
    return {"id": link, "link": link, "text": it.get("text"), "date": date,
            "views": it.get("views"), "channel_id": it.get("channel_id"),
            "links": [{"url": url} for url in urls if isinstance(url, str)]}


def collect_from_pools(pattern: str) -> dict[str, dict]:
    """jsonl-пулы → агрегаты по каналу. Дедуп постов по id (пулы пересекаются).

    Понимает и строки Telegram-пулов (хэштег-пул, пробы HR-чатов) — см. `_as_pool_record`.
    """
    seen_posts: set[str] = set()
    seen_preview: set[str] = set()
    seen_idless_preview: set[tuple] = set()
    agg: dict[str, dict] = defaultdict(
        lambda: {"texts": [], "views": [], "dates": [], "posts": [], "channel_id": None})
    for path in glob.glob(pattern):
        with open(path, encoding="utf-8") as fh:
            for line_no, line in enumerate(fh, 1):
                try:
                    it = json.loads(line)
                    if not isinstance(it, dict):
                        raise ValueError("ожидался JSON-объект")
                    it = _as_pool_record(it)
                    link = it.get("link") or ""
                    text = it.get("text") or ""
                    if not isinstance(link, str) or not isinstance(text, str):
                        raise ValueError("link и text должны быть строками")
                    views = _integer(it.get("views"))
                    date = _integer(it.get("date"))
                except (ValueError, TypeError, OverflowError) as exc:
                    log.warning("Некорректная строка %s:%d: %s", path, line_no, exc)
                    continue
                pid = str(it.get("id") or "")
                duplicate = bool(pid and pid in seen_posts)
                parts = link.split("/")
                if len(parts) < 2 or not parts[1]:
                    continue
                uname = parts[1].lower()
                # t.me/c/<id>/<post> — ссылка на ПРИВАТНЫЙ канал: публичного username
                # нет, подписаться по нему нельзя. Иначе в каталог попадает мусорный
                # «канал @c», склеенный из всех приватных разом.
                if uname == "c" or uname.isdigit() or uname.startswith("+"):
                    continue
                if duplicate and ('links' not in it or (pid and pid in seen_preview)):
                    continue
                rec = agg[uname]
                preview_key = None
                if 'links' in it and not pid:
                    preview_key = (uname, date, text, link,
                                   tuple(item.get('url') for item in it.get('links') or []),
                                   tuple(item.get('url') for item in it.get('buttons') or []))
                if 'links' in it and (pid not in seen_preview if pid else preview_key not in seen_idless_preview):
                    rec["posts"].append({"id": it.get("id"), "link": link, "date": date, "text": text,
                                         "links": it.get("links") or [], "buttons": it.get("buttons") or []})
                    if pid:
                        seen_preview.add(pid)
                    else:
                        seen_idless_preview.add(preview_key)
                if duplicate:
                    continue
                if pid:
                    seen_posts.add(pid)
                cleaned = _clean(text).strip()
                if cleaned:
                    rec["texts"].append(cleaned)
                if views is not None:
                    rec["views"].append(views)
                if date is not None:
                    rec["dates"].append(date)
                rec["channel_id"] = rec["channel_id"] or str(it.get("channel_id") or "")
    return agg


def load_channel_meta(pattern: str) -> dict[str, dict]:
    """Справочники каналов `*_channels.json`, если их сохранил tgstat.py (extended=1).

    Ключ — username в нижнем регистре. У старых пулов (до фикса 05.11) файлов нет,
    и это не ошибка: каталог просто строится без размера/типа канала.
    """
    meta: dict[str, dict] = {}
    base = Path(pattern).parent
    for path in glob.glob(str(base / "*_channels.json")):
        try:
            with open(path, encoding="utf-8") as fh:
                for ch in json.load(fh).values():
                    uname = (ch.get("username") or "").lstrip("@").lower()
                    if uname:
                        meta[uname] = ch
        except (OSError, json.JSONDecodeError, AttributeError) as e:
            print(f"  ! справочник {path} не прочитан: {e}")
    return meta


_MIN_SPAN_DAYS = 1.0


def _posts_per_day(dates: list[int], posts: int) -> float | None:
    """Темп постинга канала — ТОЛЬКО если наблюдаемое окно не меньше суток.

    Выдача `posts/search` — узкий срез по времени (для широкого ключа буквально минуты:
    у `crypto` окно 3.4 мин). Делить число виденных постов на такой интервал нельзя —
    получаются сотни постов в день на ровном месте, и компонент активности в скоринге
    вырождается в константу: замер 05.11 дал ppd 167–260 у 35 из 46 каналов shortlist,
    что систематически поднимало чаты из широких ключей над каналами из узких.

    Возвращаем None (нет данных), когда окно короче суток. None честнее выдумки:
    `channel_quality` просто не начислит баллы за активность.
    """
    if len(dates) < 2:
        return None
    span_days = (max(dates) - min(dates)) / 86400
    if span_days < _MIN_SPAN_DAYS:
        return None
    return round(posts / span_days, 2)


def main() -> None:
    ap = argparse.ArgumentParser(description="Наполнить каталог каналов из собранных данных")
    ap.add_argument("--pools", default=POOL_GLOB, help="маска jsonl-пулов TGStat")
    ap.add_argument("--top", type=int, default=40, help="сколько показать в отчёте")
    ap.add_argument("--report-only", action="store_true", help="не писать в БД, только отчёт")
    ap.add_argument("--new-source", default="tgstat", help="source for new pool channels")
    args = ap.parse_args()
    if not re.fullmatch(r"[a-z][a-z0-9_]{1,31}", args.new_source):
        ap.error("--new-source must match ^[a-z][a-z0-9_]{1,31}$")

    try:
        onboard = load_onboard_config()
    except Exception as exc:
        log.error("Cannot load config: %s", exc)
        raise SystemExit(2) from exc
    db = None if args.report_only else DB(DB_PATH)
    pools = collect_from_pools(args.pools)
    aggregators = {name for name, rec in pools.items()
                   if name not in onboard.aggregator_allow_channels and
                   is_aggregator(aggregator_streak(rec['posts'], employer_hosts=onboard.aggregator_link_hosts),
                                 min_streak_exclusive=onboard.aggregator_streak)}
    pool_jobs = {uname: [text for text in rec["texts"] if looks_like_job_post(text)]
                 for uname, rec in pools.items()}
    broadcasts = broadcast_texts(pool_jobs, min_channels=3)
    meta = load_channel_meta(args.pools)
    if args.report_only:
        with closing(connect_readonly(DB_PATH)) as conn:
            rows = conn.execute(
                "SELECT * FROM discovered_channels ORDER BY relevance_rate DESC LIMIT ?",
                (100000,)).fetchall()
            catalog = conn.execute(
                "SELECT * FROM channel_catalog ORDER BY quality_score DESC, job_posts DESC LIMIT ?",
                (100000,)).fetchall()
    else:
        rows = db.get_candidates(limit=100000)
        catalog = db.get_catalog(limit=100000)
    candidates = {(r["username"] or "").strip().lstrip("@").lower(): r
                  for r in rows if (r["username"] or "").strip().lstrip("@")}
    existing = {(r["username"] or "").strip().lstrip("@").lower(): r for r in catalog}
    print(f"пулы TGStat: {len(pools)} уникальных каналов "
          f"(метаданные есть у {sum(1 for u in pools if u in meta)})")

    new_cnt = upd_cnt = 0
    tiers: dict[str, int] = defaultdict(int)
    processed_pools: set[str] = set()

    # --- 1. каналы с текстами: полноценная жанровая оценка ---
    for uname, rec in pools.items():
        texts = rec["texts"]
        candidate = candidates.get(uname)
        # Override a larger discovery sample only with a sufficient preview.
        if candidate and (not texts or (
            (candidate["screened_posts"] or 0) > len(texts)
            and ((candidate["relevant_posts"] or 0) > 0
                 or len(texts) < MIN_PREVIEW_POSTS)
        )):
            continue
        processed_pools.add(uname)
        job_posts = pool_jobs[uname]
        jobs = len(job_posts)
        spam = channel_spam_share(job_posts, broadcasts) if job_posts else None
        avg_views = (sum(rec["views"]) / len(rec["views"])) if rec["views"] else None
        ppd = _posts_per_day(rec["dates"], len(texts))
        m = dict(meta.get(uname) or {})
        old = existing.get(uname)
        for field, old_field in (("participants_count", "subscribers"), ("peer_type", "peer_type")):
            if m.get(field) is None and old:
                m[field] = old[old_field]
        score = channel_quality(job_posts=jobs, posts_seen=len(texts),
                                avg_views=avg_views, posts_per_day=ppd,
                                subscribers=m.get("participants_count"),
                                is_chat=(m.get("peer_type") == "chat"))
        tier = 'drop' if uname in aggregators else catalog_tier(score, spam_share=spam or 0.0) if texts else None
        tiers[tier or "не оценён"] += 1
        if args.report_only:
            continue
        metadata = {key: value for key, value in {
            "channel_id": rec["channel_id"] or None, "title": m.get("title"),
            "subscribers": m.get("participants_count"), "peer_type": m.get("peer_type"),
            "category": m.get("category"), "language": m.get("language"),
            "country": m.get("country")}.items() if value is not None}
        is_new = db.upsert_catalog_channel(
            uname, **({"source": args.new_source} if uname not in existing else {}), **metadata,
            posts_seen=len(texts), job_posts=jobs,
            job_rate=round(job_rate(texts), 3), avg_views=avg_views, posts_per_day=ppd,
            first_post_ts=_iso(min(rec["dates"])) if rec["dates"] else None,
            last_post_ts=_iso(max(rec["dates"])) if rec["dates"] else None,
            quality_score=score, tier=tier, **({"spam_share": spam} if spam is not None else {}))
        new_cnt += is_new
        upd_cnt += (not is_new)

    # --- 2. кандидаты discovery: текстов нет, оцениваем по нижней границе ---
    unrated = 0
    for uname, r in candidates.items():
        if uname in processed_pools:
            continue
        screened = r["screened_posts"] or 0
        relevant = r["relevant_posts"] or 0
        job_posts = pool_jobs.get(uname, [])
        spam = channel_spam_share(job_posts, broadcasts) if job_posts else None
        old = existing.get(uname)
        pool_meta = meta.get(uname) or {}
        subscribers = r["subscribers"]
        if subscribers is None:
            subscribers = pool_meta.get("participants_count")
        if subscribers is None and old:
            subscribers = old["subscribers"]
        if relevant > 0:
            # HR-релевантные посты — это заведомо job-посты ⇒ нижняя граница жанровости.
            score = channel_quality(job_posts=relevant, posts_seen=screened or relevant,
                                    avg_views=None, posts_per_day=None,
                                    subscribers=subscribers)
            tier = catalog_tier(score, spam_share=spam or 0.0)
        else:
            # Жанровость НЕИЗВЕСТНА (relevant=0 значит «нет HR», а не «нет вакансий»).
            # Не ставим тир — канал ждёт дочитывания, а не выбрасывается.
            score, tier = 0.0, None
            unrated += 1
        if uname in aggregators:
            tier = 'drop'
        tiers[tier or "не оценён"] += 1
        if args.report_only:
            continue
        metadata = {key: value for key, value in {
            "title": r["title"] or pool_meta.get("title"), "subscribers": subscribers,
            "peer_type": pool_meta.get("peer_type"), "category": pool_meta.get("category"),
            "language": pool_meta.get("language"), "country": pool_meta.get("country"),
            "channel_id": pools.get(uname, {}).get("channel_id") or None,
            "spam_share": spam,
        }.items() if value is not None}
        is_new = db.upsert_catalog_channel(
            uname, **({"source": "discovery"} if uname not in existing else {}), **metadata,
            posts_seen=screened, job_posts=relevant,
            job_rate=round(relevant / screened, 3) if screened else 0.0,
            quality_score=score, tier=tier)
        new_cnt += is_new
        upd_cnt += (not is_new)

    print(f"aggregator drops: {len(aggregators)}")
    print(f"кандидаты discovery: {len(rows)} (без жанровой оценки: {unrated})")
    print(f"\nзаписей: новых {new_cnt}, обновлено {upd_cnt}")
    print("по тирам: " + ", ".join(f"{k}={v}" for k, v in sorted(tiers.items())))

    if not args.report_only:
        stats = db.catalog_stats()
        print(f"\nВСЕГО В КАТАЛОГЕ: {stats['total']} (размечено по направлению: {stats['labeled']})")

        print(f"\n=== ТОП-{args.top} НА ПОДПИСКУ (tier=shortlist) ===")
        print(f"  {'score':>5}  {'канал':<26} {'job':>8}  {'подп':>7}  {'тип':<8} категория")
        for row in db.get_catalog(tier="shortlist", limit=args.top, exclude_rejected=True):
            subs = f"{row['subscribers']:,}" if row["subscribers"] else "-"
            print(f"  {row['quality_score']:>5.1f}  @{row['username']:<25} "
                  f"{row['job_posts']:>3}/{row['posts_seen']:<4}  {subs:>7}  "
                  f"{(row['peer_type'] or '-'):<8} {(row['category'] or '-')[:22]}")

        print(f"\n=== ТОП-{args.top} КАНАЛОВ БЕЗ ЧАТОВ (то, что реально в пул) ===")
        print(f"  {'score':>5}  {'канал':<26} {'job':>8}  {'подп':>7}  категория")
        for row in db.get_catalog(limit=args.top, exclude_chats=True, exclude_rejected=True):
            if (row["tier"] or "") not in ("shortlist", "keep"):
                continue
            subs = f"{row['subscribers']:,}" if row["subscribers"] else "-"
            print(f"  {row['quality_score']:>5.1f}  @{row['username']:<25} "
                  f"{row['job_posts']:>3}/{row['posts_seen']:<4}  {subs:>7}  "
                  f"{(row['category'] or '-')[:26]}")

        # Очередь на дочитывание: имя намекает на работу, но текстов не было.
        pending = [r for r in db.get_catalog(limit=100000, exclude_rejected=True)
                   if r["tier"] is None and name_suggests_job(r["username"], r["title"])]
        print(f"\n=== ОЧЕРЕДЬ НА ДОЧИТЫВАНИЕ: {len(pending)} каналов ===")
        print("  (имя намекает на job-канал, но постов не видели — читать через t.me/s/<name>)")
        for row in pending[:15]:
            print(f"  @{row['username']:<28} {(row['title'] or '')[:40]}")

    if db is not None:
        db.close()


if __name__ == "__main__":
    main()
