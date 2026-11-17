"""Прототип #262: письмо-конструктор на вакансиях кэша (только чтение, бот не трогается, отправок нет).

Запуск: `.venv\\Scripts\\python.exe scripts\\proto_262.py [--root <папка установки>] [--vacancies 2,3,4,7,10] [--out <отчёт.md>]`.
Платные вызовы нейросети установки. Профили/CV/голос — установки (голос — `mode=ro`, как в `smoke_256`).
Вызовов на письмо: 1 (выбор строк CV и сила совпадения) + по 1–2 на каждое доказательство (перефраз и один повтор).
"""
from __future__ import annotations

import argparse
import glob
import json
import random
import re
import sys
from datetime import date
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from core import letter_build as lb  # noqa: E402
from core.cv_read import read_cv  # noqa: E402
from core.letter_lang import is_russian  # noqa: E402

# Английские CV для прототипа (читаются напрямую, только чтение). Допущение: Docs\Viktor_Safonov_CV_EN.docx отнесён к профилю lead (уточняется).
EXTRA_CV = {
    "pm_hrtech": [Path(r"C:\Users\1\Desktop\My CV\My\Viktor_Safonov_HRTech_PM_CV_EN.docx")],
    "lead": [Path(r"C:\Users\1\Desktop\My CV\My\Docs\Viktor_Safonov_CV_EN.docx")],
}
CACHE_NAME = "letters-eval-17nov-legacy-applied.md"
DEFAULT_OUT = "letters-eval-18nov-builder-proto.md"
SELECT_TOKENS, PARAPHRASE_TOKENS = 400, 300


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
    """Обёртка над нейросетью установки: считает вызовы."""

    def __init__(self, gen, model: str):
        self.gen, self.model, self.calls = gen, model, 0

    def __call__(self, prompt: str, max_tokens: int, temperature: float = 0.4) -> str:
        self.calls += 1
        return self.gen._call(self.model, prompt, max_tokens, temperature=temperature)


def select_prompt(vacancy: str, title: str, facts: list[lb.Fact], specialty: str) -> str:
    lines = "\n".join(f"{f.number}. {f.text}" for f in facts)
    return (
        "Ты помогаешь кандидату выбрать из его резюме факты для отклика. Вакансия:\n"
        f"---\n{vacancy[:3500]}\n---\n\nСтроки резюме (номер. текст):\n{lines}\n\n"
        f"Специальность кандидата: {specialty}. Название вакансии: {title}.\n"
        "Выбери до 6 строк резюме, которые прямо отвечают ЗАДАЧАМ вакансии, то есть тому, что человек будет делать на этой должности (лучшие первыми; код отсеет почти одинаковые и возьмёт сколько нужно). "
        "Сила совпадения считается по задачам вакансии, а не по общим словам. Строку, которая не отвечает ни одной задаче вакансии (другая должность, другой тип работы, например найм технических специалистов для вакансии про управление проектом), "
        "НЕ выбирай, даже чтобы набрать больше строк: лучше меньше, но по делу (допустимо вернуть пустой список). Ничего не придумывай, "
        "выбирай только по номерам. Оцени, насколько кандидат подходит вакансии по этим строкам: score от 0 до 100 "
        "(0 нет совпадения, 40 среднее, 70 высокое). Если вакансия на другую должность, чем специальность кандидата (смежную по "
        "функциям, а не ту же), оценивай строже и ставь adjacent=true; та же специальность (в том числе названная на другом языке) - false.\n"
        "Если две-три из выбранных строк говорят по сути об одном и том же (тот же опыт, другими словами), перечисли их номера группой.\n"
        'Ответ - ТОЛЬКО JSON без пояснений: {"lines": [номера], "score": число, "adjacent": true или false, "groups": [[номера одного смысла]]}')


def parse_select(reply: str) -> tuple[list[int], float, bool | None, list[list[int]]]:
    m = re.search(r"\{.*\}", reply or "", re.DOTALL)
    if not m:
        return [], 0.0, None, []
    try:
        data = json.loads(m.group())
        numbers = [int(x) for x in data.get("lines", []) if str(x).lstrip("-").isdigit()]
        adjacent = data.get("adjacent")
        groups = [[int(x) for x in g if str(x).lstrip("-").isdigit()] for g in data.get("groups", []) if isinstance(g, list)]
        return numbers, float(data.get("score", 0)), adjacent if isinstance(adjacent, bool) else None, groups
    except (ValueError, TypeError):
        return [], 0.0, None, []


def paraphrase_prompt(fact: lb.Fact, russian: bool, manner: str, problems: list[str]) -> str:
    lang = "на русском" if russian else "in English"
    retry = (f"\nПрошлая попытка не прошла проверку: {'; '.join(problems)}. Исправь именно это.\n" if problems else "")
    return (
        f"Расскажи ОДИН факт из резюме {lang} так, как человек рассказывает про себя рекрутёру: 1–2 КОРОТКИЕ фразы, разговорно, своими словами.\n"
        "Не пересказывай строку резюме перечнем и не копируй её обороты (никакого канцелярита вроде «приоритизация с учётом ценности»): "
        "скажи, что ты делал, простыми словами.\n"
        f"ФАКТ ИЗ РЕЗЮМЕ: {fact.text}\n\n"
        "Жёсткие правила:\n"
        "- Говори ТОЛЬКО то, что прямо есть в этом факте. Ничего не добавляй от себя: никаких оценок и усилителей "
        "(быстро, успешно, эффективно, стабильно, в сжатые сроки, без потери темпа, directly и т.п.), никаких выводов и мотивов.\n"
        "- Никаких новых названий, должностей, отраслей, компаний, инструментов.\n"
        "- Не связывай факт с вакансией и не упоминай вакансию, компанию-адресата и её сферу.\n"
        "- Без цифр и чисел словом (ни сроков, ни количества, ни процентов).\n"
        "- Все глаголы в прошедшем времени (даже если факт про текущую работу).\n"
        "- Не больше 3 однородных элементов в перечислении: из длинного перечня выбери 2-3 главных, остальное опусти.\n"
        "- Термины и обороты резюме, непонятные без контекста или переведённые дословно (например «аудит как есть» из AS-IS), "
        "перескажи простыми словами на языке письма или опусти.\n"
        "- Без тире любого вида, без двоеточий, без противопоставления «не X, а Y», без пафоса.\n"
        "- Без приветствия, без обращения, без заключения. Только сам абзац.\n"
        "- Манера ниже определяет длину фраз и степень неформальности: следуй ей реально, она важнее гладкости.\n"
        f"{retry}\n{manner}\n\nОтвет: только текст абзаца.")


def judge_prompt(source: str, paragraph: str) -> str:
    return (
        "Ты проверяешь один абзац сопроводительного письма на точность. Есть ТОЛЬКО два текста.\n"
        f"ИСХОДНАЯ СТРОКА РЕЗЮМЕ: {source}\n"
        f"АБЗАЦ ПИСЬМА: {paragraph}\n\n"
        "Ищи ТОЛЬКО три класса расхождений:\n"
        "1) НОВЫЙ ФАКТ: абзац называет то, чего нет в строке: домен, задачу, инструмент, роль, результат, обязанность, мотив "
        "(«следил, чтобы все были в курсе», «работал в финтехе», когда в строке этого нет).\n"
        "2) ЗАВЫШЕНИЕ: роль, уровень или ответственность выше, чем в строке («координировал» → «руководил/вёл команду», участие → "
        "единоличное владение, «помогал» → «отвечал»).\n"
        "3) ПОДМЕНА или ПЕРЕВОРОТ СМЫСЛА: тот же набор слов, но другой смысл («со стороны соискателя» → «со стороны разработки», "
        "«closed vacancies in the trading segment» → «closed the trading segment»).\n"
        "Пример 3б: строка «закрывал вакансии ML/DL» → абзац «вёл ML/DL» это класс 3 (занимался подбором или обслуживал такие задачи, а не руководил направлением).\n"
        "НЕ считай расхождением: синонимы глаголов без смены уровня («внедрил / сделал / занимался / запустил»), перефраз другими словами, "
        "пропуск деталей (абзац короче строки), смена порядка слов, расшифровка слова из той же строки без смены смысла («нанимающие» → «те, кто нанимает»). Такое в issues НЕ пиши.\n"
        'Ответ - ТОЛЬКО JSON: {"ok": true или false, "issues": [{"class": 1 или 2 или 3, "text": "коротко, что именно", '
        '"is_discrepancy": true или false}]}. is_discrepancy=true только если это именно расхождение одного из трёх классов; '
        "при ok=true issues пустой.")


def make_judge(call: Counter):
    def judge(fact: lb.Fact, paragraph: str):
        try:
            return lb.parse_judge(call(judge_prompt(fact.text, paragraph), 200, 0.0))
        except Exception as exc:  # noqa: BLE001 — сбой вызова ≠ «чисто»: абзац не подтверждён
            print(f"WARN: судья смысла не ответил ({type(exc).__name__}); абзац строки {fact.number} выбрасывается", file=sys.stderr)
            return None
    return judge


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
    ("контроль: «Сделал AI-агента» при «внедрил»", "Внедрил AI-агента для ранжирования кандидатов: на вход подавались портрет вакансии и критерии",
     "Сделал AI-агента для ранжирования кандидатов. На вход он получал портрет вакансии и критерии.", True),
    ("контроль: верный пересказ", "Снимал брифы с нанимающих, уточнял портрет кандидата, договаривался о приоритетах и разбирал спорные ситуации "
     "между командой и заказчиками", "Снимал брифы с руководителей, которые нанимают, уточнял портрет кандидата и договаривался о приоритетах.", True),
)


def run_regressions(call: Counter) -> list[tuple[str, bool, list[str] | None]]:
    """Судья смысла на известных подменах: (метка, вердикт как ожидали, ответ). Ожидание: подмены → не ok, контроль → ok."""
    out = []
    for label, source, paragraph, want_ok in JUDGE_REGRESSIONS:
        verdict = lb.parse_judge(call(judge_prompt(source, paragraph), 200, 0.0))
        out.append((label, verdict is not None and (verdict == []) == want_ok, verdict))
    return out


def title_prompt(vacancy: str) -> str:
    return (f"Вот пост с вакансией:\n---\n{vacancy[:3000]}\n---\n"
            "Назови название должности/роли, на которую ищут человека, в именительном падеже (как название вакансии). Бери только слова "
            "из поста, ничего не добавляй, не заменяй и не переводи; меняй только падеж и число. Если названия роли в посте нет, "
            "верни пустую строку.\n"
            'Ответ - ТОЛЬКО JSON: {"title": "..."}')


def extract_title(call: Counter, vacancy: str) -> str:
    """Название роли из поста TG: нейросеть выдаёт, код принимает только дословное совпадение с текстом вакансии."""
    m = re.search(r"\{.*\}", call(title_prompt(vacancy), 100, 0.0) or "", re.DOTALL)
    if not m:
        return ""
    try:
        return lb.verified_title(str(json.loads(m.group()).get("title", "")), vacancy)
    except ValueError:
        return ""


def run_one(item: dict, install, voice: dict, call: Counter, today: date) -> dict:
    from core.text_gen import voice_block
    profile = install.profiles[item["profile"]]
    russian = is_russian(item["text"])
    files = sorted(glob.glob(str(Path(install.root) / "data" / "cv" / item["profile"] / "*.docx")))
    files += [str(x) for x in EXTRA_CV.get(item["profile"], []) if Path(x).is_file()]      # чужие CV только для чтения, не копируются
    texts = {f: read_cv(f) for f in files}
    cv = lb.cv_for_language(list(texts.values()), russian)
    weak = False
    if cv is None:
        weak = True
        cv = next(iter(texts.values()))
        print(f"WARN: у профиля {item['profile']} нет CV на языке письма ({'ru' if russian else 'en'}); проверка слабее", file=sys.stderr)
    cv_file = next(f for f, t in texts.items() if t == cv)
    cfg = lb.BuilderConfig()
    facts = lb.cv_facts(cv, cfg.min_fact_words, cfg.excluded_labels, cfg.summary_patterns)
    specialty = lb.specialty_label(profile.headline)
    start = call.calls
    title = item["title"] if item["kind"] == "HH" else extract_title(call, item["text"])      # HH: заголовок; TG: роль из поста или ""
    reply = call(select_prompt(item["text"], title or "не указано", facts, specialty), SELECT_TOKENS, 0.0)
    numbers, score, adjacent, groups = parse_select(reply)
    evidence = lb.rank_evidence(numbers, facts, groups=groups)
    want = min(lb.evidence_count(score, cfg.strength_steps), cfg.max_evidence)
    manner = voice_block(voice, russian=russian, with_closing=False)

    def paraphrase(fact, problems):
        return call(paraphrase_prompt(fact, russian, manner, problems), PARAPHRASE_TOKENS, 0.5)

    from core.text_gen import (  # названий работодателей в письме нет (правило бота)
        _replace_company_names,
        letter_company_leaks,
    )
    generic = None if russian else "a previous company"

    def mask(text: str) -> str:
        return _replace_company_names(text, profile, generic=generic)

    letter, report = lb.build_letter(
        russian=russian, name=profile.name, headline=profile.headline, cv_text=cv, vacancy_text=item["text"], vacancy_title=item["title"],
        paraphrase=paraphrase, evidence=evidence, today=today, cfg=cfg, rng=random.Random(item["n"]), adjacent=adjacent, want=want, title=title, judge=make_judge(call), mask=mask,
        leaks=lambda text: letter_company_leaks(text, profile))
    return {"item": item, "russian": russian, "score": score, "selected": numbers, "evidence": evidence, "want": want, "letter": letter,
            "report": report, "calls": call.calls - start, "cv_file": cv_file, "facts": facts, "weak": weak, "title": title}


def render(results: list[dict], total_calls: int, model: str, regress: list | None = None) -> str:
    out = [f"# Прототип письма-конструктора #262 — прогон {date.today().isoformat()}", "",
           f"Только чтение: бот не менялся, отправок и записей нет. Модель: `{model}`. Вызовов нейросети всего: {total_calls}. "
           "Файл локальный — в git не добавлять.", ""]
    rejected = {"код": 0, "начало": 0, "судья: класс 1 (новый факт)": 0, "судья: класс 2 (завышение роли)": 0,
                "судья: класс 3 (подмена смысла)": 0, "судья: без класса": 0, "судья: не подтверждено (сбой)": 0}
    for r in results:
        for p in r["report"]["paragraphs"]:
            for _text, problems in p["history"]:
                for x in problems:
                    m = re.match(r"смысл: класс (\d)", x)
                    key = ("судья: не подтверждено (сбой)" if "сбой проверки" in x
                           else {"1": "судья: класс 1 (новый факт)", "2": "судья: класс 2 (завышение роли)",
                                 "3": "судья: класс 3 (подмена смысла)"}[m.group(1)] if m
                           else "судья: без класса" if x.startswith("смысл:")
                           else "начало" if x.startswith("начало") else "код")
                    rejected[key] += 1
    out += ["## Сводка проверок", "", "Отклонено попыток перефраза (одна попытка может нести несколько причин): "
            + ", ".join(f"{k} {v}" for k, v in rejected.items()), ""]
    out += ["**Доказательств в письмах:**", ""]
    for r in results:
        got = sum(1 for p in r["report"]["paragraphs"] if p["ok"])
        out.append(f"- №{r['item']['n']} {r['item']['kind']} · {r['item']['lang']}: {got} из {r['want']} (строки в очереди: {len(r['evidence'])})"
                   + (" · **0 доказательств**" if got == 0 else ""))
    out.append("")
    if regress:
        out += ["**Регрессии судьи смысла (известные подмены должны отклоняться, контроль проходить):**", ""]
        out += [f"- {'ок' if good else 'НЕ ПОЙМАЛ'} · {label} · ответ судьи: {verdict}" for label, good, verdict in regress] + [""]
    for r in results:
        item, rep = r["item"], r["report"]
        out += [f"## №{item['n']} {item['kind']} · {item['lang']} · {item['title']}", "",
                f"Профиль: `{item['profile']}` · специальность в представлении: «{rep['specialty']}» · смежная должность: "
                f"{'да' if rep['adjacent'] else 'нет'} · годы в представлении: {rep['years'] if rep['years'] else 'нет (вакансия не требует срок или в CV нет подходящих периодов)'} · "
                f"вызовов нейросети: {r['calls']} · название вакансии в письме: {('«' + r['title'] + '»') if r['title'] else 'нет (нейтрально)'} · CV: `{Path(r['cv_file']).name}`"
                + (" · **нет CV на языке письма, проверка слабее (WARN)**" if r["weak"] else ""), "",
                f"**Сила совпадения (оценка нейросети):** {r['score']:.0f} → доказательств по порогам: {lb.evidence_count(r['score'])}; "
                f"нейросеть назвала строки {r['selected']}", "", "**Очередь строк CV (лучшие первыми; нужно доказательств: " + str(r["want"]) + "):**", ""]
        out += [f"- {f.number}. {f.text}" for f in r["evidence"]] or ["- (нет)"]
        out += ["", "**Итоговое письмо:**", ""] + [f"> {ln}" if ln else ">" for ln in r["letter"].split("\n")] + [""]
        out.append("**Проверка абзацев:**")
        out.append("")
        for p in rep["paragraphs"]:
            out.append(f"- строка {p['line']}: {'прошёл' if p['ok'] else 'ВЫБРОШЕН'}, попыток {p['attempts']}")
            for attempt, (text, problems) in enumerate(p["history"], 1):
                out.append(f"  - попытка {attempt}: «{text}» → {'; '.join(problems) if problems else 'чисто'}")
        out.append("")
    return "\n".join(out)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--root", default=str(default_root()))
    ap.add_argument("--vacancies", default="1,2,3,5,6,7,8,9,10,11")
    ap.add_argument("--out", default="")
    args = ap.parse_args()
    root = Path(args.root)
    from core import config as c
    from core.text_gen import build_textgen
    from scripts.smoke_256 import _ro_voice
    from scripts.smoke_live_checks import load_install
    install = load_install(root)
    gen = build_textgen(install.cfg.models, c.Settings(_env_file=str(root / ".env")), db=None, profiles=None)
    if gen is None:
        print("нейросеть не настроена")
        return 1
    voice = _ro_voice(install)
    wanted = {int(x) for x in args.vacancies.split(",")}
    items = [i for i in parse_cache((root / "docs" / CACHE_NAME).read_text(encoding="utf-8")) if i["n"] in wanted]
    call = Counter(gen, install.cfg.models.generation)
    today = date.today()
    regress = run_regressions(call)
    results = [run_one(i, install, voice, call, today) for i in items]
    report = render(results, call.calls, install.cfg.models.generation, regress)
    out = Path(args.out) if args.out else root / "docs" / DEFAULT_OUT
    out.write_text(report, encoding="utf-8")
    print(f"отчёт: {out}; вызовов {call.calls}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
