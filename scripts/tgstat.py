#!/usr/bin/env python3
r"""Клиент TGStat API Search (posts/search, usage/stat).

Пересобран после потери scratchpad-харнеса PoC (04.11). Токен читается из .env
(TGSTAT_API_TOKEN) и НИКОГДА не печатается/не логируется (включая тексты ошибок).

Режим B (за который платим): posts/search читает посты по ключу по ВСЕМУ индексу
TGStat по HTTP — без join/резолва Telegram → мимо FloodWait.

Запуск (из корня проекта):
  .\.venv\Scripts\python.exe scripts\tgstat.py usage
  .\.venv\Scripts\python.exe scripts\tgstat.py search "рекрутер" --pages 20 --out data\tgstat_pool

ВНИМАНИЕ: уникальный ключ-слово за период жжётся НАВСЕГДА. Повтор УЖЕ использованного
слова новых слов не тратит (только запросы). usage/stat — бесплатная проверка квоты.
"""
from __future__ import annotations

import argparse
import json
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
API = "https://api.tgstat.ru"
DEFAULT_OUT = ROOT / "data" / "tgstat_pool"


def _token() -> str:
    env = ROOT / ".env"
    if not env.exists():
        raise SystemExit("нет .env в корне проекта")
    for line in env.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if line.startswith("TGSTAT_API_TOKEN"):
            val = line.split("=", 1)[1].strip().strip('"').strip("'")
            if val:
                return val
    raise SystemExit("TGSTAT_API_TOKEN не найден/пуст в .env")


def _redact(text: str, token: str) -> str:
    return text.replace(token, "***TOKEN***") if token else text


def _get(path: str, params: dict) -> dict:
    token = _token()
    query = urllib.parse.urlencode({**params, "token": token})
    url = f"{API}/{path}?{query}"
    try:
        with urllib.request.urlopen(url, timeout=40) as resp:
            data = json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        # В url/теле ошибки может быть токен — редактируем.
        body = ""
        try:
            body = exc.read().decode("utf-8", "replace")
        except Exception:
            pass
        raise SystemExit(f"HTTP {exc.code}: {_redact(body[:300], token)}") from None
    except urllib.error.URLError as exc:
        raise SystemExit(f"сеть недоступна: {_redact(str(exc.reason), token)}") from None
    if data.get("status") != "ok":
        raise SystemExit(f"API вернул не ok: {_redact(json.dumps(data)[:300], token)}")
    return data.get("response", {})


def cmd_usage(_args) -> None:
    resp = _get("usage/stat", {})
    print(json.dumps(resp, ensure_ascii=False, indent=2))


def cmd_search(args) -> None:
    out_dir = Path(args.out) if args.out else DEFAULT_OUT
    out_dir.mkdir(parents=True, exist_ok=True)
    stamp = f"{datetime.now():%Y%m%d_%H%M%S}"
    safe_key = "".join(c if c.isalnum() else "_" for c in args.keyword)[:40]
    out_path = out_dir / f"{safe_key}_{stamp}.jsonl"

    seen_ids: set = set()
    channels: set = set()
    # Справочник каналов из extended=1. Раньше ВЫБРАСЫВАЛСЯ — и каталог оставался без
    # размера/категории/типа канала (замер 05.11: views есть лишь у 7% постов, 53%
    # каналов приходят одним постом ⇒ оценить канал по постам нечем). Метаданные
    # приходят в том же ответе бесплатно, поэтому сохраняем их рядом с пулом.
    chan_meta: dict[str, dict] = {}
    kept = 0
    with_text = 0
    requests_made = 0
    meta_path = out_path.with_name(out_path.stem + "_channels.json")

    def _dump_meta() -> None:
        """Сохранить справочник каналов. Вызывается и при нормальном конце, и при
        обрыве: `_get` на сетевой/HTTP-ошибке поднимает SystemExit, а посты к этому
        моменту уже записаны в jsonl — без этого метаданные уже оплаченных запросов
        терялись, и их пришлось бы выкупать заново из месячной квоты."""
        if chan_meta:
            meta_path.write_text(
                json.dumps(chan_meta, ensure_ascii=False, indent=1), encoding="utf-8")

    try:
        with out_path.open("w", encoding="utf-8") as fh:
            for page in range(args.pages):
                params = {
                    "q": args.keyword,
                    "limit": 50,
                    "offset": page * 50,
                }
                if args.extended:
                    params["extended"] = 1          # инфо о канале в ОТВЕТЕ (не язык запроса)
                if args.minus:
                    params["minusWords"] = args.minus  # через ПРОБЕЛ; взаимоискл. с extendedSyntax
                if args.lang:
                    params["language"] = args.lang
                if args.hide_forwards:
                    params["hideForwards"] = 1
                if args.strong:
                    params["strongSearch"] = 1
                resp = _get("posts/search", params)
                requests_made += 1
                for ch in (resp.get("channels") or []):
                    cid = str(ch.get("id") or "")
                    if cid:
                        chan_meta[cid] = ch
                items = resp.get("items") or []
                if not items:
                    break
                new_on_page = 0
                for it in items:
                    pid = str(it.get("id") or it.get("post_id") or "")
                    if pid and pid in seen_ids:
                        continue
                    if pid:
                        seen_ids.add(pid)
                    new_on_page += 1
                    kept += 1
                    text = it.get("text") or ""
                    if text.strip():
                        with_text += 1
                    ch = it.get("channel") or {}
                    ch_id = ch.get("id") or it.get("channel_id")
                    if ch_id is not None:
                        channels.add(str(ch_id))
                    fh.write(json.dumps(it, ensure_ascii=False) + "\n")
                print(f"  стр {page} (offset {page*50}): items={len(items)}, новых={new_on_page}")
                if len(items) < 50:
                    break

    finally:
        _dump_meta()


    print("\n=== ИТОГ ===")
    print(f"ключ:            {args.keyword!r}")
    print(f"запросов:        {requests_made}")
    print(f"собрано (уник):  {kept}")
    print(f"уник. каналов:   {len(channels)}")
    print(f"с непустым text: {with_text}/{kept}")
    print(f"файл пула:       {out_path}")
    if chan_meta:
        print(f"метаданные:      {meta_path}  ({len(chan_meta)} каналов)")
    elif not args.extended:
        print("метаданные:      НЕ собраны (запущено с --no-extended)")
    else:
        print("метаданные:      НЕ собраны (API не вернул массив channels)")


def main() -> None:
    ap = argparse.ArgumentParser(description="TGStat API Search client")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("usage", help="usage/stat — квота/тариф (бесплатно, слов не жжёт)")
    sp = sub.add_parser("search", help="posts/search по ключу с пагинацией, сохранить пул")
    sp.add_argument("keyword")
    sp.add_argument("--pages", type=int, default=20, help="страниц по 50 постов (default 20 = до 1000)")
    # store_true + default=True делало флаг невыключаемым. Справочник каналов нужен
    # почти всегда (без него каталог слеп), поэтому он включён по умолчанию, а отключить
    # можно явным --no-extended (например, чтобы не тянуть лишний трафик на большом прогоне).
    sp.add_argument("--no-extended", dest="extended", action="store_false", default=True,
                    help="НЕ запрашивать extended=1 (инфо о канале); по умолчанию запрашиваем")
    sp.add_argument("--out", default=str(DEFAULT_OUT), help="папка для jsonl-пула")
    sp.add_argument("--minus", default="", help="minusWords: слова-исключения через ПРОБЕЛ")
    sp.add_argument("--lang", default="", help="language фильтр, напр. ru")
    sp.add_argument("--hide-forwards", action="store_true", help="hideForwards=1 (без репостов)")
    sp.add_argument("--strong", action="store_true", help="strongSearch=1 (строгий, без морфологии)")
    args = ap.parse_args()
    {"usage": cmd_usage, "search": cmd_search}[args.cmd](args)


if __name__ == "__main__":
    main()
