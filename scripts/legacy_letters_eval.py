r"""Прогон СТАРОГО (боевого) модуля писем на настоящих откликах владельца — только чтение.

Берёт из КОПИИ БД (`mode=ro`) вакансии, на которые отклик реально ушёл: HH — `hh_applications.status='sent'`,
TG — `tg_vacancies.outreach_status='sent'` (не тестовые). Для каждой пишет новое письмо тем же кодом, что в бою
(`TextGen.cover_letter` / `TextGen.outreach_draft`, модель установки из config), и кладёт рядом ушедшее письмо.
Результат — Markdown-файл (локальный, в git не добавлять).

HH-БД не хранит текст вакансии: он читается живой страницей `hh.ru/vacancy/<id>` (анонимный браузер без входа,
`part_hh.parser.fetch_vacancy_text`, только чтение; 2–5 с между страницами). Если страница недоступна — вакансия
пропускается и это видно в отчёте.
Профиль: ключ с наивысшим баллом в `match_scores` вакансии (если он есть в профилях установки), иначе первый.
НЕ делает: отправок, откликов, записей в БД и `data/overrides.yaml`, вызовов Telegram, остановки/старта бота.

Запуск (корень установки — где `.env`, `config/`; БД — копия):
`.venv\Scripts\python.exe scripts\legacy_letters_eval.py --root C:\Users\1\Desktop\jobbot --db <копия db.sqlite> --out <файл.md>`
"""
from __future__ import annotations

import argparse
import asyncio
import json
import random
import re
import sqlite3
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
HH_FETCH_POOL = 16   # сколько последних ушедших HH-откликов пробуем прочитать, чтобы выбрать смесь
MAX_CALLS = 80       # жёсткий потолок вызовов нейросети

_FORMAT_LINE = re.compile(r"Рассматриваю\s+удал", re.I)
_CITY_LINE = re.compile(r"Нахожусь\s+в\b", re.I)
_SALARY_LINE = re.compile(r"(?:з/п|зарплат\w*|salary)[^\n]{0,40}\d|(?:^|\n)\s*(?:от|from)\s+\d[\d\s,.]*\s*(?:₽|руб|USD|EUR|\$|€)", re.I)


def best_profile_key(match_scores: str | None, profiles: dict) -> str:
    """Ключ профиля с наивысшим баллом отклика; нет данных или ключа нет в установке — первый профиль."""
    try:
        data = json.loads(match_scores) if match_scores else {}
    except ValueError:
        data = {}
    scored = [(v.get("score"), k) for k, v in data.items()
              if isinstance(v, dict) and isinstance(v.get("score"), (int, float)) and k in profiles]
    return max(scored)[1] if scored else next(iter(profiles))


def load_candidates(db_path: Path) -> tuple[list[dict], list[dict]]:
    """(HH, TG) ушедшие отклики, новые первыми. БД открывается только на чтение."""
    con = sqlite3.connect(f"file:{db_path.as_posix()}?mode=ro", uri=True)
    con.row_factory = sqlite3.Row
    try:
        hh = [dict(r) for r in con.execute(
            "SELECT vacancy_id, title, company, url, cover_letter, match_scores, sent_at FROM hh_applications "
            "WHERE status='sent' ORDER BY sent_at DESC")]
        tg = [dict(r) for r in con.execute(
            "SELECT id, source_channel, text, outreach_text, match_scores, outreach_sent_at AS sent_at FROM tg_vacancies "
            "WHERE outreach_status='sent' AND COALESCE(is_test,0)=0 AND text IS NOT NULL AND text!='' "
            "ORDER BY outreach_sent_at DESC")]
    finally:
        con.close()
    return hh, tg


async def fetch_hh_texts(items: list[dict], log) -> None:
    """Дописывает `text` в карточки HH (анонимно, только чтение); недоступные остаются без текста."""
    from playwright.async_api import async_playwright

    from part_hh.parser import fetch_vacancy_text

    async with async_playwright() as pw:
        browser = await pw.chromium.launch(headless=True)
        page = await (await browser.new_context(locale="ru-RU")).new_page()
        try:
            for item in items:
                try:
                    text = await fetch_vacancy_text(page, item["url"])
                    item["text"] = str(text) if getattr(text, "description_found", False) else ""
                except Exception as exc:  # noqa: BLE001 — сбой чтения = пропуск вакансии, не вердикт
                    item["text"] = ""
                    log(f"HH {item['vacancy_id']}: не прочитана ({type(exc).__name__})")
                await asyncio.sleep(random.uniform(2.0, 5.0))
        finally:
            await browser.close()


def pick_mix(hh: list[dict], tg: list[dict], limit: int) -> list[dict]:
    """Смесь HH/TG и RU/EN: сначала недостающие категории, потом самые новые."""
    from core.letter_lang import is_russian

    pool = [{**x, "kind": "hh"} for x in hh if x.get("text")] + [{**x, "kind": "tg"} for x in tg]
    for x in pool:
        x["russian"] = is_russian(x["text"])
    chosen: list[dict] = []

    def take(pred, count):
        for x in pool:
            if len([c for c in chosen if pred(c)]) >= count:
                break
            if x not in chosen and pred(x) and len(chosen) < limit:
                chosen.append(x)

    take(lambda x: x["kind"] == "hh", limit // 2)
    take(lambda x: x["kind"] == "tg", limit // 2)
    take(lambda x: not x["russian"], 3)
    for x in pool:
        if len(chosen) < limit and x not in chosen:
            chosen.append(x)
    return chosen[:limit]


def line_report(letter: str, vacancy: str) -> dict:
    """Какие строки формата/города/зарплаты остались в письме (`vacancy` оставлен для совместимости вызовов)."""
    return {"format": bool(_FORMAT_LINE.search(letter)), "city": bool(_CITY_LINE.search(letter)),
            "salary": bool(_SALARY_LINE.search(letter))}


def bare_ending(letter: str) -> bool:
    """Последний абзац письма (без подписи с контактами) короче 4 слов — «голая» концовка."""
    paragraphs = [p.strip() for p in re.split(r"\n\s*\n", letter) if p.strip()]
    paragraphs = [p for p in paragraphs if not re.match(r"(?i)^(?:telegram|email)\s*:", p)]
    return bool(paragraphs) and len(re.findall(r"\w+", paragraphs[-1])) < 4


_LACK_START = re.compile(r"не\s+работал\w*|нет\s+опыта|не\s+име\w+\s+опыта|не\s+было\s+опыта|не\s+сталкивал\w*|"
                         r"no\s+experience|haven't\s+worked|new\s+to\b", re.I)


def _unquote(block: str) -> str:
    return "\n".join(ln[2:] if ln.startswith("> ") else ln.lstrip(">") for ln in block.splitlines())


def parse_cache(md: Path) -> list[dict]:
    """Вакансии из отчёта прошлого прогона (без повторного чтения HH): текст, ушедшее письмо, профиль."""
    items: list[dict] = []
    for block in re.split(r"(?m)^## \d+\. ", md.read_text(encoding="utf-8"))[1:]:
        head, _, rest = block.partition("\n")
        meta = re.search(r"профиль: (\w+)", rest)
        text = re.search(r"<summary>текст вакансии</summary>\n\n(.*?)\n\n</details>", rest, re.S)
        sent = re.search(r"\*\*Ушедшее письмо\*\*\n\n(.*?)\n\n\*\*Новое письмо", rest, re.S)
        items.append({"kind": head.split(" · ")[0].strip().lower(), "title": head.split(" · ", 2)[-1].strip(),
                      "profile": meta.group(1) if meta else "",
                      "text": _unquote(text.group(1)) if text else "", "sent": _unquote(sent.group(1)) if sent else ""})
    return [i for i in items if i["text"]]


def prompt_from_draft(path: Path) -> str:
    """Текст промпта — первый fenced-блок после заголовка «Текст промпта»."""
    body = path.read_text(encoding="utf-8").split("Текст промпта", 1)[1]
    return re.search(r"```\n(.*?)\n```", body, re.S).group(1)


def run_prompt_ab(args) -> int:
    """A/B промптов: A — COVER_PROMPT ветки, B — из черновика. Зарплата выключена в обоих (NO_SALARY_RULE).
    Все письма — через `cover_letter` (TG-вакансии тоже), иначе OUTREACH_PROMPT не зависел бы от COVER_PROMPT."""
    from core import config as c
    from core import text_gen
    from core.text_gen import build_textgen, profile_tone
    from scripts import smoke_live_checks as s

    root = args.root.resolve()
    install = s.load_install(root)
    items = parse_cache(args.cache_md)
    prompts = {"A": text_gen.COVER_PROMPT, "B": prompt_from_draft(args.prompt_file)}
    gen = build_textgen(install.cfg.models, c.Settings(_env_file=str(root / ".env")), db=None, profiles=None)
    if gen is None:
        print("нейросеть недоступна")
        return 2
    gen.fallback = None
    text_gen.salary_rule = lambda *a, **k: text_gen.NO_SALARY_RULE   # зарплату не пишем ни в одном варианте
    results = []
    for item in items:
        profile = install.profiles.get(item["profile"]) or next(iter(install.profiles.values()))
        row = {**item}
        for name, template in prompts.items():
            text_gen.COVER_PROMPT = template
            try:
                row[name] = gen.cover_letter(item["text"], profile, title=item["title"], cfg=install.cfg,
                                             tone=profile_tone(profile, install.cfg))
            except Exception as exc:  # noqa: BLE001 — сбой нейросети = строка в отчёте
                row[name] = ""
                row[name + "_err"] = f"{type(exc).__name__}: {exc}"
        results.append(row)
        print(item["kind"], len(row["A"]), len(row["B"]), flush=True)
    text_gen.COVER_PROMPT = prompts["A"]

    def stat(name):
        pairs = [(r, r[name]) for r in results if r[name]]
        rep = [line_report(x, r["text"]) for r, x in pairs]
        return {"n": len(pairs), "len": round(sum(len(x.replace("\n", "")) for _, x in pairs) / max(1, len(pairs))),
                "salary": sum(p["salary"] for p in rep), "format": sum(p["format"] for p in rep),
                "city": sum(p["city"] for p in rep), "dash": sum("—" in x for _, x in pairs),
                "lack": sum(bool(_LACK_START.search(x[:200])) for _, x in pairs)}
    st = {k: stat(k) for k in prompts}
    out = ["# A/B промптов письма на настоящих откликах — 2026-11-17", "",
           "Только чтение. Модель установки, без Ollama-фолбэка; `data/overrides.yaml` не менялся. Вакансии и ушедшие письма — из "
           f"`{args.cache_md.name}`. **A** — нынешний `COVER_PROMPT`; **B** — `{args.prompt_file.name}`.", "",
           "- **Зарплата выключена в обоих вариантах** (`NO_SALARY_RULE`), решение владельца 17.11.",
           "- Формат работы и локация — как в промпте (решение владельца: пишем всегда).",
           "- Все письма сгенерированы через `cover_letter` (в т.ч. по TG-вакансиям), иначе промпт не влиял бы на TG-путь; "
           "в бою TG пишет `outreach_draft` (3 фразы).", "",
           "| | A | B |", "|---|---|---|"]
    for label, key in (("Писем", "n"), ("Средняя длина без переносов, знаков", "len"), ("С зарплатой", "salary"),
                       ("С форматом работы", "format"), ("С городом", "city"), ("С длинным тире «—»", "dash"),
                       ("Начало с нехватки опыта", "lack")):
        out.append(f"| {label} | {st['A'][key]} | {st['B'][key]} |")
    out.append("")
    for i, r in enumerate(results, 1):
        out += [f"## {i}. {r['kind'].upper()} · {r['title']}", "", f"*профиль: {r['profile']}*", ""]
        for label, key, body in (("Ушедшее", "S", r["sent"]), ("A — нынешний промпт", "A", r["A"]),
                                 ("B — новый промпт", "B", r["B"])):
            out += [f"**{label}**" + (f" · {len(body.replace(chr(10), ''))} знаков" if body else ""), ""]
            out += ["> " + ln for ln in body.splitlines()] if body else [f"> {r.get(key + '_err') or '(нет в БД)'}"]
            out.append("")
    args.out.write_text("\n".join(out), encoding="utf-8")
    print("отчёт:", args.out)
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Прогон старого модуля писем на настоящих откликах (только чтение).")
    parser.add_argument("--root", type=Path, required=True, help="корень установки (.env, config/, data/overrides.yaml)")
    parser.add_argument("--prompt-file", type=Path, help="режим A/B: черновик промпта (блок «Текст промпта»)")
    parser.add_argument("--cache-md", type=Path, help="режим A/B: отчёт прошлого прогона с текстами вакансий")
    parser.add_argument("--db", type=Path, help="КОПИЯ db.sqlite (открывается mode=ro)")
    parser.add_argument("--out", type=Path, required=True, help="куда записать отчёт .md (локально, не в git)")
    parser.add_argument("--limit", type=int, default=12)
    parser.add_argument("--no-hh-fetch", action="store_true", help="не читать страницы HH (только TG)")
    args = parser.parse_args(argv)
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    sys.path.insert(0, str(REPO_ROOT))
    if args.prompt_file:
        if not args.cache_md:
            parser.error("--prompt-file требует --cache-md")
        return run_prompt_ab(args)
    if not args.db:
        parser.error("--db обязателен без --prompt-file")
    from core import config as c
    from core.text_gen import build_textgen, profile_tone
    from scripts import smoke_live_checks as s

    def log(msg: str) -> None:
        print(msg, flush=True)

    root = args.root.resolve()
    install = s.load_install(root)
    if not install.profiles:
        log("нет профилей установки")
        return 2
    hh, tg = load_candidates(args.db)
    log(f"в БД ушедших откликов: HH {len(hh)}, TG {len(tg)}")
    pool_hh = [x for x in hh if x.get("cover_letter")][:HH_FETCH_POOL]
    if not args.no_hh_fetch:
        asyncio.run(fetch_hh_texts(pool_hh, log))
    log(f"HH с прочитанным текстом: {sum(1 for x in pool_hh if x.get('text'))} из {len(pool_hh)}")
    mix = pick_mix(pool_hh, tg, args.limit)

    settings = c.Settings(_env_file=str(root / ".env"))
    gen = build_textgen(install.cfg.models, settings, db=None, profiles=None)
    if gen is None:
        log("нейросеть недоступна (нет ключа в .env)")
        return 2
    gen.fallback = None   # без Ollama: прогон проверяет основной провайдер
    calls: list[int] = []
    original = gen._call

    def counted(*a, **k):
        if len(calls) >= MAX_CALLS:
            raise RuntimeError("потолок вызовов нейросети")
        calls.append(1)
        return original(*a, **k)
    gen._call = counted

    rows = []
    for item in mix:
        key = best_profile_key(item.get("match_scores"), install.profiles)
        profile = install.profiles[key]
        tone = profile_tone(profile, install.cfg)
        before = len(calls)
        try:
            if item["kind"] == "hh":
                letter = gen.cover_letter(item["text"], profile, title=item.get("title") or "", cfg=install.cfg, tone=tone)
            else:
                letter = gen.outreach_draft(item["text"], profile, with_signature=True, has_cv=True,
                                            cfg=install.cfg, tone=tone).text
            error = ""
        except Exception as exc:  # noqa: BLE001 — сбой нейросети = строка в отчёте
            letter, error = "", f"{type(exc).__name__}: {exc}"
        rows.append({**item, "profile": key, "letter": letter, "error": error, "calls": len(calls) - before})
        log(f"{item['kind']} · {key} · {len(letter)} знаков · вызовов {len(calls) - before}")

    written = [r for r in rows if r["letter"]]
    flat = [len(r["letter"].replace("\n", "")) for r in written]
    reports = [(r, line_report(r["letter"], r["text"])) for r in written]
    n_fmt = [r for r, rep in reports if rep["format"]]
    n_city = [r for r, rep in reports if rep["city"]]
    n_sal = [r for r, rep in reports if rep["salary"]]

    def why(r, rep):
        return "; ".join(name for name, key in (("формат", "format"), ("город", "city"), ("зарплата", "salary")) if rep[key])

    out = ["# Прогон старого модуля писем на настоящих откликах — 2026-11-17", "",
           "Только чтение: БД — копия `mode=ro`, отправок и записей нет. Модель: "
           f"`{install.cfg.models.provider}` / `{install.cfg.models.generation}` (Ollama-фолбэк выключен). "
           "Файл локальный — в git не добавлять.", "",
           f"- **Вакансий:** {len(rows)} (HH {sum(1 for r in rows if r['kind'] == 'hh')}, TG {sum(1 for r in rows if r['kind'] == 'tg')}); "
           f"RU {sum(1 for r in rows if r['russian'])}, EN {sum(1 for r in rows if not r['russian'])}",
           f"- **Писем написано:** {len(written)} из {len(rows)}; вызовов нейросети {len(calls)}",
           f"- **Средняя длина без переносов:** {round(sum(flat) / len(flat)) if flat else 0} знаков "
           f"(ушедшие: {round(sum(len((r.get('cover_letter') or r.get('outreach_text') or '').replace(chr(10), '')) for r in rows) / len(rows))})",
           f"- **Строки формата / города / зарплаты в новых письмах:** {len(n_fmt)} / {len(n_city)} / {len(n_sal)}",
           f"- **Голая концовка (последний абзац < 4 слов):** {sum(1 for r in written if bare_ending(r['letter']))}", ""]
    for r, rep in reports:
        if rep["format"] or rep["city"] or rep["salary"]:
            out.append(f"  - {r['kind'].upper()} {r.get('title') or r.get('source_channel')}: {why(r, rep)}")
    out.append("")
    for i, r in enumerate(rows, 1):
        title = r.get("title") or r.get("source_channel")
        src = r["url"] if r["kind"] == "hh" else f"TG {r['source_channel']} (id {r['id']})"
        sent_letter = (r.get("cover_letter") if r["kind"] == "hh" else r.get("outreach_text")) or ""
        out += [f"## {i}. {r['kind'].upper()} · {'RU' if r['russian'] else 'EN'} · {title}", "",
                f"*Источник: {src} · ушло: {r.get('sent_at')} · профиль: {r['profile']} · вызовов: {r['calls']}*", "",
                "<details><summary>текст вакансии</summary>", ""]
        out += ["> " + ln for ln in r["text"].splitlines()] + ["", "</details>", ""]
        out += ["**Ушедшее письмо**" if sent_letter else "**Ушедшее письмо:** нет в БД", ""]
        if sent_letter:
            out += ["> " + ln for ln in sent_letter.splitlines()] + [""]
        if r["error"]:
            out += [f"**Новое письмо:** не написано — {r['error']}", ""]
        else:
            out += [f"**Новое письмо** · {len(r['letter'].replace(chr(10), ''))} знаков", ""]
            out += ["> " + ln for ln in r["letter"].splitlines()] + [""]
    args.out.write_text("\n".join(out), encoding="utf-8")
    log(f"отчёт: {args.out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
