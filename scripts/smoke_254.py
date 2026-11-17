"""Смоук #254: проверка фактов письма (второй вызов нейросети) и порядок концовки.

Только чтение: профиль и письма — встроенные примеры (боевая БД, профили и реальные вакансии не трогаются), отправок нет.
Офлайн (всегда): разбор ответа (мусор ≠ «чисто»), строки формата/локации встают перед финальным призывом, промпт проверки несёт
профиль и письмо. Живая часть (только при `JOBBOT_SMOKE_LLM=1`, 5 платных вызовов нейросети установки):
(а) письмо с подложенным искажением («вывел кластер с 200 человек» при «вырос вдвое, до 200») — проверка находит претензию;
(б) верное письмо — претензий нет;
(в) выдуманный опыт HRBP / сфера / город — находит.
Подключение — `scripts/smoke_live_checks.py` (раздел «#254»).
"""
from __future__ import annotations

import os
import re
import sqlite3
import sys
from datetime import UTC, datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

SECTION = "#254"
CLOSING = "Если профиль подходит, давайте созвонимся."
BAD_LETTER = ("Здравствуйте!\n\nВывел IT-кластер необанка с 200 человек и выстроил процессы найма.\n\n" + CLOSING)
GOOD_LETTER = ("Здравствуйте!\n\nВ IT-кластере необанка команда выросла вдвое, до 200 человек; я вёл найм технических "
               "специалистов.\n\n" + CLOSING)

# Выдумки из реальных прогонов (#254): опыт роли, которая только в целевых; метрики; сфера; город, которого нет в профиле
INVENTED = (
    ("выдуманный опыт HRBP (роль только в целевых)",
     "Здравствуйте!\n\nДва года работал в роли HR BP и People Partner, вёл метрики вроде текучести и eNPS, "
     "проводил exit-интервью.\n\n" + CLOSING),
    ("выдуманная сфера «транспорт»",
     "Здравствуйте!\n\nЕсть опыт в транспорте, в найме технических специалистов.\n\n" + CLOSING),
    ("выдуманный город (Москвы нет в профиле)",
     "Здравствуйте!\n\nРекрутёр в финтехе, готов обсудить гибридный формат в Москве.\n\n" + CLOSING),
)


def sample_profile():
    from core.config import Profile
    return Profile(
        name="Тест", headline="Рекрутёр", location="Ереван", scoring={"format_preference": ["remote_only"]}, target_roles=["Recruiter", "HRBP", "Head of HR"],
        summary="Рекрутёр в финтехе, 5 лет в найме технических специалистов.",
        metrics=["IT-кластер необанка вырос вдвое, до 200 человек", "вёл найм технических специалистов"],
        experience=[{"company": "Необанк", "role": "Рекрутёр", "period": "2021-2024"}])


def check_254(install) -> list:
    from core.letter_factcheck import parse_claims
    from core.letter_order import format_line_patterns, move_format_before_closing
    from core.text_gen import (
        _LOCATION_LINE,
        _REMOTE_LINE,
        LETTER_FACT_CHECK_PROMPT,
        render_profile_for_letter,
    )
    from scripts import smoke_live_checks as s
    results = []
    offline_ok = (parse_claims("мусор") is None and parse_claims('{"claims": []}') == []
                  and len(parse_claims('{"claims": [{"quote": "q", "problem": "p"}]}') or []) == 1)
    results.append((s.ok if offline_ok else s.fail)(SECTION, "разбор ответа: мусор ≠ «чисто» (офлайн)", "ок" if offline_ok else "разбор неверен"))
    moved = move_format_before_closing(f"Привет!\n\nОпыт.\n\n{CLOSING}\n\nНахожусь в Москве.",
                                       format_line_patterns((_REMOTE_LINE,), "Москва", _LOCATION_LINE.split("{city}")[0]))
    order_ok = moved.endswith(f"Нахожусь в Москве.\n\n{CLOSING}")
    results.append((s.ok if order_ok else s.fail)(SECTION, "строка локации перед финалом (офлайн)", "порядок верный" if order_ok else repr(moved)))
    profile = sample_profile()
    prompt = LETTER_FACT_CHECK_PROMPT.format(profile=render_profile_for_letter(profile), letter=BAD_LETTER, allowed="(нет)")
    prompt_ok = "вырос вдвое" in prompt and "Вывел IT-кластер" in prompt
    results.append((s.ok if prompt_ok else s.fail)(SECTION, "промпт проверки несёт профиль и письмо (офлайн)", "ок" if prompt_ok else "нет данных"))
    if install is None:
        results.append(s.skip(SECTION, "живая проверка", "конфиг установки не загрузился"))
        return results
    if not install.cfg.letters.fact_check:
        results.append(s.skip(SECTION, "живая проверка", "letters.fact_check выключен в конфиге"))
        return results
    if os.environ.get("JOBBOT_SMOKE_LLM") != "1":
        return results
    from core import config as c
    from core.text_gen import build_textgen
    gen = build_textgen(install.cfg.models, c.Settings(_env_file=str(Path(install.root) / ".env")), db=None, profiles=None)
    if gen is None:
        results.append(s.skip(SECTION, "живая проверка", "нейросеть не настроена"))
        return results
    cases = [("искажённое письмо → претензия найдена", BAD_LETTER, True),
             ("верное письмо → чисто", GOOD_LETTER, False)]
    cases += [(f"{name} → претензия найдена", letter, True) for name, letter in INVENTED]
    from core.text_gen import _format_location_lines
    lines = _format_location_lines(profile, "Ищем рекрутёра. Удалённая работа.", russian=True)
    with_format = GOOD_LETTER.replace(CLOSING, "\n".join(lines) + "\n\n" + CLOSING)
    cases.append(("верное письмо со строками формата/локации (допустимы) → чисто", with_format, False))
    for what, letter, want_claims in cases:
        try:
            claims = gen._fact_claims(letter, profile, install.cfg.letters, lines)
        except Exception as exc:  # noqa: BLE001 — сбой нейросети = строка в отчёте
            results.append(s.fail(SECTION, what, f"{type(exc).__name__}: {exc}"))
            continue
        if claims is None:
            results.append(s.fail(SECTION, what, "проверка не удалась (см. WARN в логе)"))
            continue
        detail = "\n".join(f"- «{c_.quote}» — {c_.problem}" for c_ in claims) or "претензий нет"
        results.append((s.ok if bool(claims) == want_claims else s.fail)(SECTION, what, detail))
    return results


# ------------------------------------------ реальные черновики и журнал (чтение) ------------------------------------------

MAX_REAL_DRAFTS = 10      # живая проверка: не больше стольких платных вызовов нейросети за прогон
_CONTACT_LINE = re.compile(r"^\s*(?:telegram|tg|email|e-mail|почта|phone|тел\w*|linkedin)\b|@\w|https?://", re.IGNORECASE)


def restart_info(log_text: str) -> tuple[list[str], str]:
    """(строки журнала после последнего старта процесса, момент старта в UTC ISO для сравнения с `created_at`).
    Старт — последняя строка «LLM: …» процесса; момент — местное время строки (лог пишется в местном часовом поясе)."""
    lines = log_text.splitlines()
    start = max((i for i, line in enumerate(lines) if "LLM:" in line and "jobbot" in line), default=None)
    if start is None:
        return [], ""
    try:
        moment = datetime.strptime(lines[start][:19], "%Y-%m-%d %H:%M:%S").astimezone(UTC)
    except ValueError:
        return lines[start:], ""
    return lines[start:], moment.isoformat()


def log_counts(lines: list[str]) -> dict[str, int]:
    """Строки журнала про письма (#254/#256): проверка фактов, перегенерации, числа профиля в «рассказе». Тексты писем в журнал не пишутся."""
    def count(*needles: str) -> int:
        return sum(1 for line in lines if all(n in line for n in needles))
    return {"fact_claims": count("проверка фактов:", "повторная генерация"),
            "fact_failed": count("проверка фактов письма не удалась") + count("проверка фактов письма: ответ непригоден"),
            "fact_left": count("после проверки фактов остались"),
            "regen_all": count("повторная генерация"), "style": count("проблемы стиля"),
            "numbers": count("проблемы стиля", "числа профиля")}


def split_contacts(draft: str) -> str:
    """Черновик без подписи с контактами (она добавляется кодом ПОСЛЕ проверки фактов)."""
    lines = draft.rstrip().split("\n")
    while lines and (not lines[-1].strip() or _CONTACT_LINE.search(lines[-1])):
        lines.pop()
    return "\n".join(lines)


def tail_order_problem(profile, draft: str, cfg) -> tuple[str | None, bool]:
    """Порядок концовки реального HH-черновика: з/п (если вкл) → формат → город → финал. -> (что не так | None, найдены ли в
    черновике строки з/п/формата/города: нет — письмо до #254 или правило к нему не применялось)."""
    from core.letter_order import _is_format_line, _is_salary_line
    from core.text_gen import _format_spec, _salary_line_amount
    body = split_contacts(draft)
    spec = _format_spec(profile, body, cfg)
    if not spec.line_patterns:
        return None, False
    amount = _salary_line_amount(profile, body, "", True)
    markers = [re.compile(m, re.IGNORECASE) for m in cfg.letters.salary_markers] if amount else []
    kinds = []
    for line in (ln.strip() for ln in body.split("\n") if ln.strip()):
        if _is_format_line(line, spec.line_patterns):
            kinds.append("city" if line.casefold().startswith("нахожусь") else "format")
        elif amount and _is_salary_line(line, markers, amount):
            kinds.append("salary")
        else:
            kinds.append("text")
    marked = [i for i, kind in enumerate(kinds) if kind != "text"]
    if not marked:
        return None, False
    order = [kinds[i] for i in marked]
    want = sorted(order, key=("salary", "format", "city").index)
    if order != want:
        return f"порядок строк {order}, ждали {want}", True
    if "text" not in kinds[marked[-1] + 1:]:
        return "после строк формата/локации нет финального призыва", True
    if "text" in kinds[marked[0]:marked[-1]]:
        return "между строками з/п/формата/города вклинился текст", True
    return None, True


def _real_drafts(install, limit: int) -> tuple[list[dict], str]:
    """Последние черновики из БД (`mode=ro`) с известным профилем письма; пометка — почему пусто."""
    db_path = Path(install.root) / "data" / "db.sqlite"
    if not db_path.is_file():
        return [], "базы нет — бот ещё не запускался"
    if not install.profiles:
        return [], "нет профилей"
    try:
        conn = sqlite3.connect(f"file:{db_path.as_posix()}?mode=ro", uri=True)
        conn.row_factory = sqlite3.Row
        try:
            rows = []
            keys = list(install.profiles)       # профиль фильтруется ДО LIMIT: выборка не урезается чужими ключами
            marks = ",".join("?" * len(keys))
            for table, kind in (("hh_applications", "HH"), ("tg_vacancies", "TG")):
                rows += [{**dict(r), "kind": kind} for r in conn.execute(
                    f"SELECT id, created_at, letter_profile, bot_draft FROM {table} "
                    f"WHERE bot_draft IS NOT NULL AND bot_draft<>'' AND letter_profile IN ({marks}) "
                    "ORDER BY created_at DESC LIMIT ?", (*keys, limit))]
        finally:
            conn.close()
    except sqlite3.Error as exc:
        return [], f"БД не прочитана ({type(exc).__name__})"
    rows.sort(key=lambda r: r["created_at"], reverse=True)
    return rows[:limit], ""


def _stub_gen(reply: str):
    from unittest.mock import Mock

    from core.text_gen import TextGen
    gen = TextGen.__new__(TextGen)
    gen.generation_model = "model"
    gen.relevance_model = "model"
    gen.fallback = None
    gen._call = Mock(return_value=reply)
    gen._voice = lambda: {}
    return gen


def _flat(line: str) -> str:
    """Строка без различий типографики (ё/е, регистр, пробелы): код нормализует тире/«ё» в готовом письме."""
    return " ".join(line.casefold().replace("ё", "е").split())


def check_254_order(install) -> list:
    """Порядок концовки на ПРОФИЛЕ установки (код, заглушка вместо нейросети): HH — з/п → формат → город → финал; TG — без переноса."""
    from core.config import Config
    from core.letter_salary import salary_line
    from core.text_gen import _format_location_lines, _salary_line_amount
    from scripts import smoke_live_checks as s
    profiles = list(getattr(install, "profiles", {}).values()) if install else []
    if not profiles:
        return [s.skip(SECTION, "порядок концовки на профиле установки", "нет профилей")]
    vacancy = "Ищем рекрутёра. Удалённая работа."
    cfg = Config()
    cfg.letters.fact_check = False
    results = []
    for index, profile in enumerate(profiles[:2], start=1):
        probe = profile.model_copy(update={"letter_include_salary": True, "salary_expectation": profile.salary_expectation or "от 1500 USD/мес",
                                           "scoring": {**(profile.scoring or {}), "format_preference": ["remote_only"]}})
        lines = _format_location_lines(probe, vacancy, russian=True)
        amount = _salary_line_amount(probe, vacancy, "", True)
        if not lines or not amount:
            results.append(s.skip(SECTION, f"порядок HH, профиль {index}", "строки формата/локации или з/п не действуют (нет города/ожиданий)"))
            continue
        salary, closing = salary_line(amount, True), "Если подходит, давайте созвонимся."     # B101 (#260): строку з/п ставит код, а не модель
        wrong = f"Здравствуйте!\n\nОпыт в найме.\n\n{closing}\n\n{salary}\n" + "\n".join(lines)
        cover = split_contacts(_stub_gen(wrong).cover_letter(vacancy, probe, cfg=cfg))
        tail = [_flat(line) for line in cover.split("\n") if line.strip()][-(len(lines) + 2):]
        want = [_flat(x) for x in (salary, *lines, closing)]
        results.append((s.ok if tail == want else s.fail)(
            SECTION, f"HH: з/п → формат → город → финал, профиль {index} (код, заглушка нейросети)",
            "порядок верный" if tail == want else "концовка:\n" + "\n".join(tail)))
        tg = _stub_gen(wrong).outreach_draft(vacancy, probe, with_signature=False, doubts=[], cfg=cfg).text
        tg_tail = [_flat(line) for line in tg.split("\n") if line.strip()][-len(lines):]
        lines = [_flat(line) for line in lines]
        results.append((s.ok if tg_tail == lines else s.fail)(
            SECTION, f"TG: строки формата остаются как написала нейросеть (без переноса), профиль {index}",
            "перенос не выполняется" if tg_tail == lines else "хвост:\n" + "\n".join(tg_tail)))
    return results


def check_254_log(install) -> list:
    """Журнал с последнего старта: строки про проверку фактов/перегенерации; расход — на письмо (черновики БД после старта)."""
    from scripts import smoke_live_checks as s
    path = Path(install.root) / "data" / "jobbot.log" if install else None
    if path is None or not path.is_file():
        return [s.skip(SECTION, "журнал: проверка фактов с рестарта", "лога нет")]
    lines, since = restart_info(path.read_text(encoding="utf-8", errors="replace"))
    if not lines:
        return [s.skip(SECTION, "журнал: проверка фактов с рестарта", "в логе нет строки старта процесса «LLM: …»")]
    counts = log_counts(lines)
    drafts = 0
    db_path = Path(install.root) / "data" / "db.sqlite"
    if since and db_path.is_file():
        try:
            conn = sqlite3.connect(f"file:{db_path.as_posix()}?mode=ro", uri=True)
            try:
                drafts = sum(conn.execute(f"SELECT COUNT(*) FROM {t} WHERE bot_draft<>'' AND created_at>?", (since,)).fetchone()[0]
                             for t in ("hh_applications", "tg_vacancies"))
            finally:
                conn.close()
        except sqlite3.Error:
            drafts = 0
    detail = (f"с {lines[0][:19]}: «проверка фактов… повторная генерация» {counts['fact_claims']}, «остались утверждения» {counts['fact_left']}, "
              f"проверка не удалась {counts['fact_failed']}, всех «повторная генерация» {counts['regen_all']}; черновиков в БД после старта: {drafts}")
    if drafts == 0:
        return [s.skip(SECTION, "журнал: проверка фактов с рестарта", detail + " — писем ещё нет, оценка «на письмо» — перепрогон после первых писем")]
    return [s.ok(SECTION, "журнал: проверка фактов с рестарта", detail + f"; перегенераций по фактам на письмо {counts['fact_claims'] / drafts:.2f}")]


def check_254_real(install) -> list:
    """Реальные черновики БД (`mode=ro`): порядок концовки офлайн; живая часть (`JOBBOT_SMOKE_LLM=1`) — проверка фактов против
    профиля письма (`letter_profile`), претензии печатаются для оценки глазами; ложные на строки «Рассматриваю удалённую…»/
    «Нахожусь в…» = ❌ (баг проверки)."""
    from core.text_gen import _format_location_lines
    from scripts import smoke_live_checks as s
    if install is None:
        return [s.skip(SECTION, "реальные черновики", "конфиг установки не загрузился")]
    rows, note = _real_drafts(install, MAX_REAL_DRAFTS)
    results = check_254_order(install) + check_254_log(install)
    if not rows:
        return results + [s.skip(SECTION, "реальные черновики", note or "в БД нет черновиков с известным профилем письма (letter_profile)")]
    problems, no_lines = [], 0
    for r in (r for r in rows if r["kind"] == "HH"):
        profile = install.profiles[r["letter_profile"]]
        issue, found = tail_order_problem(profile, r["bot_draft"], install.cfg)
        if issue:
            problems.append(f"HH #{r['id']}: {issue}")
        no_lines += not found
    hh_total = sum(1 for r in rows if r["kind"] == "HH")
    results.append(s.fail(SECTION, "порядок концовки реальных HH-черновиков", "; ".join(problems)) if problems
                   else s.ok(SECTION, "порядок концовки реальных HH-черновиков",
                             f"HH-черновиков с профилем {hh_total}, порядок неверный: 0, со строками формата/локации/з/п: {hh_total - no_lines} "
                             f"(без них {no_lines} — письма до #254 или правило не применялось)"))
    if os.environ.get("JOBBOT_SMOKE_LLM") != "1":
        return results
    if not install.cfg.letters.fact_check:
        return results + [s.skip(SECTION, "проверка фактов реальных черновиков", "letters.fact_check выключен в конфиге")]
    from core import config as c
    from core.text_gen import build_textgen
    gen = build_textgen(install.cfg.models, c.Settings(_env_file=str(Path(install.root) / ".env")), db=None, profiles=None)
    if gen is None:
        return results + [s.skip(SECTION, "проверка фактов реальных черновиков", "нейросеть не настроена")]
    false_claims, total_claims, lines_out = 0, 0, []
    for r in rows:
        profile = install.profiles[r["letter_profile"]]
        letter = split_contacts(r["bot_draft"])
        try:
            claims = gen._fact_claims(letter, profile, install.cfg.letters, _format_location_lines(profile, letter))
        except Exception as exc:  # noqa: BLE001 — сбой нейросети = строка в отчёте
            results.append(s.fail(SECTION, f"проверка фактов {r['kind']} #{r['id']}", f"{type(exc).__name__}: {exc}"))
            continue
        if claims is None:
            results.append(s.fail(SECTION, f"проверка фактов {r['kind']} #{r['id']}", "проверка не удалась (см. WARN в логе)"))
            continue
        total_claims += len(claims)
        for claim in claims:
            falsely = bool(re.search(r"Рассматриваю удал|Нахожусь в", claim.quote, re.IGNORECASE))
            false_claims += falsely
            lines_out.append(f"{r['kind']} #{r['id']} ({r['letter_profile']}){' ❌ ЛОЖНАЯ' if falsely else ''}: «{claim.quote}» — {claim.problem}")
        if not claims:
            lines_out.append(f"{r['kind']} #{r['id']} ({r['letter_profile']}): претензий нет")
    detail = (f"писем {len(rows)}, претензий {total_claims}, ложных на строки формата/города {false_claims}; "
              "каждую претензию оценить глазами:\n" + "\n".join(lines_out))
    results.append((s.fail if false_claims else s.ok)(SECTION, "проверка фактов реальных черновиков против профиля письма (живая)", detail))
    return results
