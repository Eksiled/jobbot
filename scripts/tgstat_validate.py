#!/usr/bin/env python3
r"""Валидация релевантности собранного TGStat-пула боевым пайплайном бота.

Зеркалит part_tg_monitor._classify 1-в-1: content_hash-дедуп → keyword-гейт
(бесплатно) → формат-фильтр (require_remote) → LLM relevance ТОЛЬКО на прошедших
keyword-гейт (с капом --limit для экономии DeepSeek). Печатает воронку + долю
релевантного — проверка «воспроизводим ли ~8% на текущих ключах».

Запуск:
  .\.venv\Scripts\python.exe scripts\tgstat_validate.py data\tgstat_pool\рекрутер_*.jsonl --limit 150
  .\.venv\Scripts\python.exe scripts\tgstat_validate.py "data\tgstat_pool\*.jsonl" --limit 200
"""
from __future__ import annotations

import argparse
import glob
import json
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

# Вывод содержит русский текст/emoji: при редиректе в файл Windows берёт cp1251
# и печать падает (UnicodeEncodeError). Форсим utf-8, не падаем на экзотике.
for _stream in (sys.stdout, sys.stderr):
    try:
        _stream.reconfigure(encoding="utf-8", errors="replace")
    except (AttributeError, OSError):  # не TextIOWrapper / закрытый поток
        pass

from core.config import load_app  # noqa: E402
from core.db import content_hash  # noqa: E402
from core.text_gen import build_textgen  # noqa: E402
from part_tg_monitor.filtering import has_relocation, profile_keyword_gate, work_format  # noqa: E402

_TAGS = re.compile(r"<[^>]+>")


def _clean(text: str) -> str:
    return _TAGS.sub(" ", text or "")


def _gate_keyword(text: str, f, profiles) -> tuple[str, list[str], str]:
    """Дешёвая часть _classify до LLM: -> (stage, matched, reason).
    Ключи и role_exclude — из профилей (filter_keywords/role_exclude), стоп-слова — глобальные."""
    gate = profile_keyword_gate(text, profiles, f.stop_words, f.negation)
    matched = list(gate.matched)
    if gate.stop_word:
        return "stop", matched, gate.reason
    if not gate.passed:
        return "no_kw", matched, gate.reason
    if f.require_remote and work_format(text) == "onsite" and not has_relocation(text):
        return "onsite", matched, "офис без релокации"
    return "kw_pass", matched, ""


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("globs", nargs="+", help="jsonl-файлы пула (можно маску)")
    ap.add_argument("--limit", type=int, default=150, help="макс LLM-вызовов (экономия DeepSeek)")
    ap.add_argument("--show", type=int, default=15, help="сколько релевантных показать")
    args = ap.parse_args()

    files: list[str] = []
    for g in args.globs:
        files.extend(glob.glob(g))
    if not files:
        raise SystemExit("не найдено файлов пула по маске")

    app = load_app()
    f = app.cfg.tg_monitor.filter
    kw_profiles = app.profiles or {"default": app.profile}
    textgen = build_textgen(app.cfg.models, app.settings, profiles=[app.profile, *app.profiles.values()])
    if textgen is None:
        print("⚠️ LLM недоступен (нет ключа) — будет только keyword-воронка, без доли relevant.")

    # Загрузка + дедуп по content_hash.
    seen: set[str] = set()
    posts: list[tuple[str, str]] = []   # (clean_text, channel)
    raw = 0
    for fp in files:
        with open(fp, encoding="utf-8") as fh:
            for line in fh:
                raw += 1
                o = json.loads(line)
                txt = _clean(o.get("text") or "")
                if not txt.strip():
                    continue
                h = content_hash(txt)
                if h in seen:
                    continue
                seen.add(h)
                ch = o.get("channel") or {}
                posts.append((txt, ch.get("username") or ch.get("link")
                              or str(o.get("channel_id"))))

    # Keyword-воронка (бесплатно) по всем уникальным.
    kw_pass: list[tuple[str, str]] = []
    cnt = {"stop": 0, "no_kw": 0, "onsite": 0, "kw_pass": 0}
    for txt, ch in posts:
        stage, _, _ = _gate_keyword(txt, f, kw_profiles)
        cnt[stage] += 1
        if stage == "kw_pass":
            kw_pass.append((txt, ch))

    # LLM relevance только на прошедших keyword-гейт, с капом.
    llm_pool = kw_pass[: args.limit]
    relevant: list[tuple[str, str, str]] = []
    llm_calls = 0
    llm_err = 0
    if textgen is not None:
        for txt, ch in llm_pool:
            llm_calls += 1
            try:
                rel, reason = textgen.relevance(txt, app.profile)
            except Exception:
                llm_err += 1
                continue
            if rel:
                relevant.append((ch, reason, txt))

    uniq = len(posts)
    print("\n================= ВОРОНКА TGStat-пула =================")
    print(f"файлов:                 {len(files)}")
    print(f"сырых постов:           {raw}")
    print(f"уникальных (дедуп):     {uniq}  (-{raw - uniq} дублей)")
    print(f"  стоп-слово:           {cnt['stop']}")
    print(f"  нет ключей:           {cnt['no_kw']}")
    print(f"  офис без релокации:   {cnt['onsite']}")
    print(f"  прошли keyword-гейт:  {cnt['kw_pass']}  ({cnt['kw_pass']/uniq*100:.1f}% от уник.)")
    if textgen is not None:
        print(f"LLM-вызовов:            {llm_calls} (кап {args.limit}; ошибок {llm_err})")
        print(f"RELEVANT (LLM):         {len(relevant)}")
        base = min(len(kw_pass), args.limit)
        if base:
            print(f"  доля relevant от LLM-выборки:  {len(relevant)/base*100:.1f}%")
        print(f"  доля relevant от уникальных:   {len(relevant)/uniq*100:.1f}%")
        print("\n=== примеры RELEVANT ===")
        for ch, reason, txt in relevant[: args.show]:
            print(f"[{ch}] {reason[:70]}")
            print(f"    {txt.replace(chr(10), ' ')[:110]}")


if __name__ == "__main__":
    main()
