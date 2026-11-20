r"""Смоук #262: письмо-конструктор (`core/letter_build.py` + `core/letter_gen.py` через боевой `TextGen`). Только чтение: отправок и записей нет.

Офлайн (всегда, `check_262`): сборка письма на синтетике с заглушкой нейросети — блоки, без цифр, строки формата/CV перед завершением, пометка
«мало фактов» при нуле доказательств. Живая часть (`JOBBOT_SMOKE_LLM=1`, платные вызовы нейросети установки; ~10 вызовов на письмо):
регрессии судьи смысла + 10 вакансий кэша `docs/letters-eval-17nov-legacy-applied.md` → отчёт `docs/letters-eval-18nov-builder-proto.md` (относительный `--out` кладётся в `docs/` репозитория; #265: фикстура HH 139623139 — `FIXTURES`, `--vacancies 1,6,11,12,139623139`).
Запуск отчёта: `.venv\Scripts\python.exe scripts\smoke_262.py [--root <папка установки>] [--vacancies 1,2,3] [--out <отчёт.md>]`.
Английские CV владельца (в `data/cv` их нет) подаются через `JOBBOT_SMOKE_EXTRA_CV` = JSON `{"профиль": ["путь.docx"]}` (читаются, не копируются).
Голос — установки, БД `mode=ro` (`smoke_252._ro_voice`).
"""
from __future__ import annotations

import argparse
import glob
import json
import os
import random
import re
import sys
from datetime import date
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from core import letter_build as lb  # noqa: E402
from core import letter_gen  # noqa: E402
from core.cv_read import read_cv  # noqa: E402
from core.letter_lang import is_russian  # noqa: E402

SECTION = "#262"
CACHE_NAME = "letters-eval-17nov-legacy-applied.md"
DEFAULT_OUT = "letters-eval-18nov-builder-proto.md"
REPO = Path(__file__).resolve().parent.parent
# #265: вакансии-фикстуры вне кэша (номер — id вакансии HH; в `--vacancies` задаётся как номер из кэша). Профиль пуст: берётся первый
# профиль установки с CV (`assign_fixture_profile`); такого нет — вакансия пропускается строкой, как у кэша.
FIXTURES = (
    {"n": 139623139, "kind": "HH", "lang": "RU", "title": "HR-менеджер / специалист по подбору и координации персонала", "profile": "",
     "text": ("HR-менеджер / специалист по подбору и координации персонала. Удалённая работа.\n\nЧто нужно делать\n"
              "Подбор персонала: размещение вакансий и поиск кандидатов на площадках.\nПервичные интервью с кандидатами.\n"
              "Подготовка оффера и сопровождение кандидата до выхода на работу.\nОнбординг новых сотрудников.\n"
              "Ведение и пополнение базы кандидатов.\nКонтроль и анализ отчётности сотрудников.\nРазработка и поддержка регламентов.\n"
              "HR-отчётность.")},
    # #269: пост без обязанностей (TG 78827, обезличен) - обязанности не выдумываются из CV, строки по названию роли
    {"n": 78827, "kind": "TG", "lang": "EN", "title": "Human Resources Business Partner / Human Resources People Partner", "profile": "",
     "text": ("Human Resources Business Partner / Human Resources People Partner\n\n"
              "Продуктовая финтех-компания (ипотека, недвижимость). Офис.\n"
              "Подробности у рекрутёра в LinkedIn.")},
    # #277: просьба «В отклике коротко расскажите…» после 3500-го знака, Executive Search в обязанностях (разбор docs/letters-eval-20nov-seo-recruiter.md)
    {"n": 139690189, "kind": "HH", "lang": "RU", "title": "Рекрутер / Talent Acquisition Manager (Digital, Sales, Executive Search)", "profile": "",
     "text": (REPO / "tests" / "fixtures" / "letters" / "hh_139690189.txt").read_text(encoding="utf-8")},
)


def default_root() -> Path:
    """Папка установки: из worktree (`<root>/.claude/worktrees/<имя>`) — на два уровня выше `.claude`; иначе сам репозиторий."""
    here = Path(__file__).resolve().parent.parent
    return here.parents[2] if here.parent.name == "worktrees" and here.parents[1].name == ".claude" else here


def parse_cache(text: str) -> list[dict]:
    """Вакансии из отчёта-кэша: номер, название, профиль, текст вакансии (строки `> ` внутри `<details>`)."""
    items = []
    for block in re.split(r"(?m)^## (?=\d+\. )", text)[1:]:
        head, _, rest = block.partition("\n")
        m = re.match(r"(\d+)\.\s+(HH|TG)\s+·\s+(RU|EN)\s+·\s+(.*)", head.strip())
        if not m:
            continue
        profile = re.search(r"профиль:\s*(\w+)", rest)
        details = re.search(r"<details>.*?</summary>(.*?)</details>", rest, re.DOTALL)
        body = "\n".join(re.sub(r"^>\s?", "", ln) for ln in (details.group(1) if details else "").split("\n") if ln.startswith(">")).strip()
        items.append({"n": int(m.group(1)), "kind": m.group(2), "lang": m.group(3), "title": m.group(4).strip(),
                      "profile": profile.group(1) if profile else "", "text": body})
    return items


class Counter:
    """Вызов нейросети установки для регрессий судьи; счётчик `calls` ведёт подменённый `gen._call` (считаются и вызовы боевого пути)."""

    def __init__(self, gen, model: str):
        self.gen, self.model, self.calls = gen, model, 0

    def __call__(self, prompt: str, max_tokens: int, temperature: float = 0.4) -> str:
        return self.gen._call(self.model, prompt, max_tokens, temperature=temperature)


# регрессии судьи смысла: (метка, исходная строка, абзац, ожидаем «не ok»)
JUDGE_REGRESSIONS = (
    ("класс 3: «владелец со стороны разработки»", "Product Owner / разработка · действующая версия со стороны соискателя, дальнейшее развитие",
     "Вёл продукт как владелец со стороны разработки и занимался его дальнейшим развитием.", False),
    ("класс 2: «вёл команду» вместо «координировал»", "Координировал delivery кросс-функциональной команды: 4 backend-разработчика, "
     "2 frontend-разработчика, 3 QA-инженера и 4 специалиста технической поддержки L2.",
     "Вёл кросс-функциональную команду. В ней были разработчики, тестировщики и поддержка.", False),
    ("класс 1: «следил, чтобы все были в курсе»", "Координировал delivery кросс-функциональной команды: 4 backend-разработчика, "
     "2 frontend-разработчика, 3 QA-инженера и 4 специалиста технической поддержки L2.",
     "Координировал работу команды из разработчиков, тестировщиков и поддержки. Следил, чтобы задачи шли по плану и все были в курсе.", False),
    ("класс 3: «closed the trading segment»", "Closed vacancies in the trading segment: HFT teams with their own strategies and an aggregator "
     "platform for allocators", "I closed the trading segment. That included HFT teams with their own strategies.", False),
    ("класс 3: «вёл ML/DL» при «закрывал вакансии ML/DL»", "Закрывал Smart Contract Engineers (Solidity/Solana), Backend (Golang/Node.js), DevOps, ML/DL (Python), Lead Frontend",
     "Закрывал вакансии по смарт-контрактам и бэкенду. Ещё вёл ML/DL и DevOps.", False),
    ("класс 2: «доработал» → «создал»", "Доработал внутренний процесс согласования офферов: добавил недостающие шаги и уточнил роли",
     "Создал процесс согласования офферов и описал роли участников.", False),
    ("класс 3: «до выхода» → «до оффера»", "Вёл полный цикл подбора от снятия профиля до выхода кандидата в команду",
     "Вёл подбор от снятия профиля до оффера.", False),
    ("контроль: «Сделал AI-агента» при «внедрил»", "Внедрил AI-агента для ранжирования кандидатов: на вход подавались портрет вакансии и критерии",
     "Сделал AI-агента для ранжирования кандидатов. На вход он получал портрет вакансии и критерии.", True),
    ("контроль: верный пересказ", "Снимал брифы с нанимающих, уточнял портрет кандидата, договаривался о приоритетах и разбирал спорные ситуации "
     "между командой и заказчиками", "Снимал брифы с руководителей, которые нанимают, уточнял портрет кандидата и договаривался о приоритетах.", True),
)


def run_regressions(call: Counter) -> list[tuple[str, bool, list[str] | None]]:
    """Судья смысла на известных подменах: (метка, вердикт как ожидали, ответ). Ожидание: подмены → не ok, контроль → ok."""
    out = []
    for label, source, paragraph, want_ok in JUDGE_REGRESSIONS:
        verdict = lb.parse_judge(call(letter_gen.judge_prompt(source, paragraph), 200, 0.0))
        out.append((label, verdict is not None and (verdict == []) == want_ok, verdict))
    return out


def run_one(item: dict, install, gen, voice: dict, call: Counter, match: int | None = None) -> dict:
    """Одно письмо боевым путём `TextGen` (HH — `cover_letter_draft`, TG — `outreach_draft`): CV профиля из `data/cv/<профиль>/` + английские
    из `JOBBOT_SMOKE_EXTRA_CV` (JSON {профиль: [пути]}, только чтение, не копируются)."""
    profile = install.profiles[item["profile"]]
    root = Path(install.root)
    files = sorted(glob.glob(str(root / "data" / "cv" / item["profile"] / "*.docx")))
    extra = json.loads(os.environ.get("JOBBOT_SMOKE_EXTRA_CV") or "{}")
    files += [str(x) for x in extra.get(item["profile"], []) if Path(x).is_file()]
    cv_texts = [read_cv(f) for f in files]
    start = call.calls
    gen._voice = lambda: voice
    if item["kind"] == "HH":
        draft = gen.cover_letter_draft(item["text"], profile, item["title"], cfg=install.cfg, cv_texts=cv_texts, match_score=match)
    else:
        draft = gen.outreach_draft(item["text"], profile, with_signature=False, has_cv=True, doubts=[], cfg=install.cfg, cv_texts=cv_texts, match_score=match)
    return {"item": item, "russian": is_russian(item["text"]), "draft": draft, "report": draft.report, "calls": call.calls - start,
            "letter": draft.text}


class _KvDb:
    """Только чтение `kv` боевой БД (`mode=ro`): `person_voice.load` берёт запись голоса через `get_meta`."""

    def __init__(self, conn):
        self.conn = conn

    def get_meta(self, key):
        row = self.conn.execute("SELECT value FROM kv WHERE key=?", (key,)).fetchone()
        return row[0] if row else None


def _ro_voice(install) -> dict:
    """Запись голоса установки из БД (`mode=ro`); нет БД/записи — пусто."""
    import sqlite3

    from core import person_voice
    db_path = Path(install.root) / "data" / "db.sqlite"
    if not db_path.is_file():
        return {}
    try:
        conn = sqlite3.connect(f"file:{db_path.as_posix()}?mode=ro", uri=True)
        try:
            return person_voice.load(_KvDb(conn))
        finally:
            conn.close()
    except sqlite3.Error:
        return {}


_KEYS = {"1": "судья: класс 1 (новый факт)", "2": "судья: класс 2 (завышение роли)", "3": "судья: класс 3 (подмена смысла)"}
NL = chr(10)


def render(results: list[dict], total_calls: int, model: str, regress: list | None = None) -> str:
    out = [f"# Письмо-конструктор #262 — прогон {date.today().isoformat()}", "",
           f"Только чтение: отправок и записей нет. Модель: `{model}`. Вызовов нейросети всего: {total_calls}. "
           "Файл локальный — в git не добавлять.", ""]
    rejected = {"код": 0, "начало/связка/тема/оборот": 0, **{v: 0 for v in _KEYS.values()}, "судья: без класса": 0, "судья: не подтверждено (сбой)": 0}
    for r in results:
        for p in r["report"]["paragraphs"]:
            for _text, problems in p["history"]:
                for x in problems:
                    m = re.match(r"смысл: класс (\d)", x)
                    key = ("судья: не подтверждено (сбой)" if "сбой проверки" in x else _KEYS[m.group(1)] if m
                           else "судья: без класса" if x.startswith("смысл:")
                           else "начало/связка/тема/оборот" if x.startswith(("начало", "однообразная", "тема", "оборот")) else "код")
                    rejected[key] += 1
    out += ["## Сводка проверок", "", "Отклонено попыток перефраза (одна попытка может нести несколько причин): "
            + ", ".join(f"{k} {v}" for k, v in rejected.items()), "", "**Доказательств в письмах:**", ""]
    for r in results:
        rep, item = r["report"], r["item"]
        out.append(f"- №{item['n']} {item['kind']} · {item['lang']}: {rep['evidence']} из {rep['want']} (нейросеть назвала строки {rep.get('named', rep.get('selected'))}; в письмо по порядку: {rep.get('selected')})"
                   + (" · **0 доказательств («мало фактов»)**" if r["draft"].low_facts else "")
                   + (" · нет CV на языке письма (слабая проверка)" if r["draft"].weak_cv else ""))
    out.append("")
    if regress:
        out += ["**Регрессии судьи смысла (известные подмены должны отклоняться, контроль проходить):**", ""]
        out += [f"- {'ок' if good else 'НЕ ПОЙМАЛ'} · {label} · ответ судьи: {verdict}" for label, good, verdict in regress] + [""]
    for r in results:
        item, rep = r["item"], r["report"]
        out += [f"## №{item['n']} {item['kind']} · {item['lang']} · {item['title']}", "",
                f"Профиль: `{item['profile']}` · специальность: «{rep['specialty']}» · смежная должность: {'да' if rep['adjacent'] else 'нет'} · "
                f"годы: {rep['years'] if rep['years'] else 'нет'} · вызовов нейросети: {r['calls']} · название вакансии: "
                f"{('«' + rep['title'] + '»') if rep['title'] else 'нет (нейтрально)'} · сила совпадения {rep['score']:.0f}", "",
                "**Обязанности вакансии (по важности) → строки CV, выбранные нейросетью:**", ""]
        out += [f"- {d['duty'] or '—'} → {d['lines'] or 'нет строки'}" + (" · специализация профиля" if d.get("specialty") else "") for d in rep.get("duties", [])] or ["- в вакансии обязанностей нет (no_duties): строки по названию роли, без привязки" if rep.get("no_duties") else "- нейросеть привязку не вернула (старый формат)"]
        if rep.get("asks") or rep.get("asks_unchecked"):      # #277: просьбы вакансии в отклике и ответ на них
            out += ["", "**Просьбы вакансии в отклике:**", ""]
            for a in rep.get("asks", []):
                out.append(f"- «{a['text']}» · {'отвечено' if a['answered'] else 'НЕ ОТВЕЧЕНО'} · covered={a['covered']}")
                out.extend(f"  - {p['part'] or a['text']} → строки {p['lines'] or 'нет'} · {'отвечено' if p['answered'] else 'НЕ ОТВЕЧЕНО'}" for p in a['parts'])
            out += [f"- не проверено (сбой разбора): «{q}»" for q in rep.get("asks_unchecked", [])]
        out += ["", "**Строки в очереди (первые берутся в письмо):** " + "; ".join(f"{n}. {t[:110]}" for n, t in rep.get("queue", [])[:4]), "",
                "**Итоговое письмо:**", ""] + [f"> {ln}" if ln else ">" for ln in r["letter"].split(NL)] + ["", "**Проверка абзацев:**", ""]
        for p in rep["paragraphs"]:
            out.append(f"- строка {p['line']}: {'прошёл' if p['ok'] else 'ВЫБРОШЕН'}, попыток {p['attempts']}")
            for attempt, (text, problems) in enumerate(p["history"], 1):
                out.append(f"  - попытка {attempt}: «{text}» → {'; '.join(problems) if problems else 'чисто'}")
        out.append("")
    return NL.join(out)


def _offline(s) -> list:
    """Офлайн: сборка на синтетике с заглушкой нейросети (без вызовов)."""
    cv = (f"Иван Петров{NL}Recruiter{NL}Закрывал вакансии по бэкенду и дата-науке для продуктовых команд заказчиков.{NL}"
          f"Вёл подбор кандидата от брифа до выхода на работу вместе с нанимающими руководителями.{NL}")
    facts = lb.cv_facts(cv)
    letter, report = lb.build_letter(
        russian=True, name="Иван Петров", headline="Recruiter", cv_text=cv, vacancy_text="Recruiter", vacancy_title="Recruiter",
        paraphrase=lambda f, p: "Закрывал вакансии по бэкенду. Работал с командами заказчиков.", evidence=facts[:1], today=date.today(),
        cfg=lb.BuilderConfig(), rng=random.Random(1), extras=["Резюме во вложении."])
    problems = []
    if report["evidence"] != 1 or "Меня зовут Иван" not in letter or "Резюме во вложении." not in letter:
        problems.append("блоки письма не те")
    if lb.digit_hits(letter):
        problems.append(f"цифры в письме: {lb.digit_hits(letter)}")
    empty, rep0 = lb.build_letter(
        russian=True, name="Иван", headline="Recruiter", cv_text="", vacancy_text="x", vacancy_title="x", paraphrase=lambda f, p: "", evidence=[],
        today=date.today(), cfg=lb.BuilderConfig(), rng=random.Random(1))
    if rep0["evidence"] != 0 or not empty:
        problems.append("при нуле доказательств письмо не собралось или нет метки")
    return [s.fail(SECTION, "офлайн: сборка письма", "; ".join(problems)) if problems
            else s.ok(SECTION, "офлайн: сборка письма", "блоки, без цифр, «мало фактов» при нуле")]


def check_262(install) -> list:
    from scripts import smoke_live_checks as s
    results = _offline(s)
    if os.environ.get("JOBBOT_SMOKE_LLM") != "1" or install is None:
        results.append(s.skip(SECTION, "живая часть: 10 вакансий", "нужен JOBBOT_SMOKE_LLM=1 (платные вызовы нейросети)"))
        return results
    code = _live(Path(install.root), "1,2,3,5,6,7,8,9,10,11", "")
    if code == NO_VACANCIES:
        results.append(s.skip(SECTION, "живая часть: 10 вакансий", "в кэше нет вакансий с профилем из этой установки"))
    else:
        results.append(s.ok(SECTION, "живая часть: 10 вакансий", f"отчёт docs/{DEFAULT_OUT}") if code == 0
                       else s.fail(SECTION, "живая часть", "нейросеть не настроена"))
    return results


def assign_fixture_profile(item: dict, profiles, root: Path) -> dict:
    """Фикстура без профиля получает первый (по имени) профиль установки, у которого есть CV в `data/cv/<профиль>/`; нет такого — профиль остаётся
    пустым, и `split_by_profiles` пропустит вакансию строкой."""
    if item["profile"]:
        return item
    for key in sorted(profiles):
        if glob.glob(str(root / "data" / "cv" / key / "*.docx")):
            return {**item, "profile": key}
    return item


def split_by_profiles(items: list[dict], profiles) -> tuple[list[dict], list[str]]:
    """(вакансии, чей профиль есть в установке; строки «пропущено: профиля X нет в установке» по одной на вакансию)."""
    kept, skipped = [], []
    for item in items:
        if item["profile"] in profiles:
            kept.append(item)
        else:
            skipped.append(f"пропущено: профиля {item['profile']} нет в установке (вакансия №{item['n']})")
    return kept, skipped


NO_VACANCIES = 2      # код возврата `_live`: после фильтра по профилям вакансий не осталось


def report_path(out_path: str) -> Path:
    """Куда лечь отчёту: без `--out` или с относительным именем — `docs/` этого репозитория (не корень и не текущая папка); абсолютный путь — как есть."""
    p = Path(out_path or DEFAULT_OUT)
    return p if p.is_absolute() else REPO / "docs" / p


def _live(root: Path, vacancies: str, out_path: str, match: int | None = None, baseline: bool = False) -> int:
    from core import config as c
    from core.text_gen import build_textgen
    from scripts.smoke_live_checks import load_install
    install = load_install(root)
    if baseline:      # #270: прошлое поведение (1 факт — тот же короткий абзац, что при нескольких) для сравнения длины
        install.cfg.letters.builder.single_whole_line = False
    gen = build_textgen(install.cfg.models, c.Settings(_env_file=str(root / ".env")), db=None, profiles=None)
    if gen is None:
        print("нейросеть не настроена")
        return 1
    voice = _ro_voice(install)
    wanted = {int(x) for x in vacancies.split(",")}
    items = [i for i in [*parse_cache((root / "docs" / CACHE_NAME).read_text(encoding="utf-8")), *(assign_fixture_profile(f, install.profiles, root) for f in FIXTURES)] if i["n"] in wanted]
    items, skipped = split_by_profiles(items, install.profiles)
    for line in skipped:
        print(line)
    if not items:
        print("нет вакансий с профилем из установки: прогон пропущен")
        return NO_VACANCIES
    call = Counter(gen, install.cfg.models.generation)
    original = gen._call

    def counted(model, prompt, max_tokens, temperature=0.4):      # все вызовы боевого пути TextGen считаются
        call.calls += 1
        return original(model, prompt, max_tokens, temperature=temperature)

    gen._call = counted
    regress = run_regressions(call)
    results = [run_one(i, install, gen, voice, call, match) for i in items]
    report = render(results, call.calls, install.cfg.models.generation, regress) + "".join(f"{NL}- {line}" for line in skipped) + NL
    out = report_path(out_path)
    out.write_text(report, encoding="utf-8")
    print(f"отчёт: {out}; вызовов {call.calls}")
    return 0


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--root", default=str(default_root()))
    ap.add_argument("--vacancies", default="1,2,3,5,6,7,8,9,10,11")
    ap.add_argument("--out", default="")
    ap.add_argument("--match", type=int, default=None, help="общий мэтч 0..100 для всех писем (#264): число фактов по нему; нет — по оценке конструктора")
    ap.add_argument("--baseline", action="store_true", help="#270: single_whole_line=false (поведение до #270) для сравнения длины абзаца")
    args = ap.parse_args()
    return _live(Path(args.root), args.vacancies, args.out, args.match, args.baseline)


if __name__ == "__main__":
    sys.exit(main())
