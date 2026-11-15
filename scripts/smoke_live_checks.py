"""Дымовая проверка установки бота — только чтение (замена разовому смоуку 15.11).

Запуск (из корня репозитория):
    .\\.venv\\Scripts\\python.exe scripts\\smoke_live_checks.py [--json] [--root ПУТЬ]

Что делает: читает `data/jobbot.log`, БД (только `mode=ro`), конфиг и профили установки и гоняет чистые
функции ядра на фиксированных примерах (отрицание в запрещающих словах, уровни языков, разбор стран,
нейтральное письмо, чистка каналов); `scripts/backup_db.ps1 -DryRun` печатает план бэкапов.
НЕ делает: вызовов Telegram/HH/нейросети, записей в `data/`, остановки/старта бота.
Единственное исключение: `backup_db.ps1 -DryRun` при СОБСТВЕННОЙ ошибке (нет venv python, неверный тег)
может дописать `data/backups/backup.log` — так устроен сам скрипт бэкапа.
Вывод: строка на проверку `✅/❌/⏭ раздел — что — детали`, затем итог; код возврата 0, если нет ❌.
⏭ — проверка неприменима на этой установке (нет лога/БД/слов в профиле), не ошибка.
"""
from __future__ import annotations

import argparse
import json
import re
import sqlite3
import subprocess
import sys
from collections.abc import Callable
from dataclasses import asdict, dataclass, field
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent

OK, FAIL, SKIP = "ok", "fail", "skip"
_ICONS = {OK: "✅", FAIL: "❌", SKIP: "⏭"}

REQUIRED_ONBOARD_COLUMNS = ("join_state", "join_attempts", "starter_set", "read_failures", "requested_at")
REQUIRED_ONBOARD_INDEXES = ("ix_onboard_status_mode", "ix_onboard_starter_set")
_UNLISTEN_KINDS = {"stop", "stop_keep", "leave", "request", None}


@dataclass(frozen=True)
class Result:
    status: str
    section: str
    what: str
    detail: str = ""

    def line(self) -> str:
        tail = f" — {self.detail}" if self.detail else ""
        return f"{_ICONS[self.status]} {self.section} — {self.what}{tail}"


def ok(section: str, what: str, detail: str = "") -> Result:
    return Result(OK, section, what, detail)


def fail(section: str, what: str, detail: str = "") -> Result:
    return Result(FAIL, section, what, detail)


def skip(section: str, what: str, detail: str = "") -> Result:
    return Result(SKIP, section, what, detail)


# --------------------------- чистые части: отчёт и код возврата ---------------------------

def exit_code(results: list[Result]) -> int:
    return 1 if any(r.status == FAIL for r in results) else 0


def summary_line(results: list[Result]) -> str:
    counts = {status: sum(1 for r in results if r.status == status) for status in (OK, FAIL, SKIP)}
    return (f"Итого: {len(results)} проверок · {_ICONS[OK]} {counts[OK]} · {_ICONS[FAIL]} {counts[FAIL]}"
            f" · {_ICONS[SKIP]} {counts[SKIP]} · код возврата {exit_code(results)}")


def format_report(results: list[Result]) -> str:
    return "\n".join([*(r.line() for r in results), "", summary_line(results)])


def json_report(results: list[Result]) -> str:
    payload = {"results": [asdict(r) for r in results], "failed": sum(1 for r in results if r.status == FAIL),
               "exit_code": exit_code(results)}
    return json.dumps(payload, ensure_ascii=False, indent=2)


def run_check(section: str, what: str, func: Callable[[], Result | list[Result]]) -> list[Result]:
    """Класс B: сбой отдельной проверки — ❌ с причиной, а не падение всего скрипта."""
    try:
        outcome = func()
    except Exception as exc:  # noqa: BLE001 — граница проверки, причина уходит в отчёт
        return [fail(section, what, f"сбой проверки: {type(exc).__name__}: {exc}")]
    return outcome if isinstance(outcome, list) else [outcome]


# --------------------------- лог ---------------------------

_START_MARKER = "Jobbot запущен"
_BACKGROUND_MARKER = "[background] started"
_PROFILE_READY_MARKER = "[background] first complete profile"
_CATALOG_RE = re.compile(r"Catalog (?:loaded|autoload)\b[^\n]*")
_INCOMPLETE_RE = re.compile(r"профиль[^\n]*неполный", re.IGNORECASE)
_ERROR_RE = re.compile(r"^\S+ \S+ ERROR\b|^Traceback \(most recent call last\)")


@dataclass
class LogReport:
    boundary: bool = False
    lines_after_start: int = 0
    background_started: int = 0
    catalog_line: str = ""
    incomplete: list[str] = field(default_factory=list)
    profile_ready: bool = False
    errors: list[str] = field(default_factory=list)


def parse_log(text: str) -> LogReport:
    """Разбор лога после ПОСЛЕДНЕГО старта. Старт — строка «Jobbot запущен»; блок запуска (профили, фоновые
    задачи) логируется ДО неё и начинается первой строкой процесса («LLM: …»). Если граница не определяется
    однозначно (нет строки старта; назад до «LLM:» упёрлись в прежний «Jobbot запущен»/«Start|Run polling» или
    в начало файла — лог обрезан) — boundary=False, чужие прогоны в отчёт не попадают."""
    lines = text.splitlines()
    start = max((i for i, line in enumerate(lines) if _START_MARKER in line), default=None)
    report = LogReport()
    if start is None:
        return report
    begin = start
    while begin >= 0 and not _is_process_first_line(lines[begin]):
        if begin < start and _is_previous_run_line(lines[begin]):
            return report
        begin -= 1
    if begin < 0:
        return report
    report.boundary = True
    tail = lines[begin:]
    report.lines_after_start = len(tail)
    for line in tail:
        if _PROFILE_READY_MARKER in line:
            report.profile_ready = True
            report.incomplete.clear()   # строки до первого полного профиля — норма чистой установки
        if _BACKGROUND_MARKER in line:
            report.background_started += 1
        if match := _CATALOG_RE.search(line):
            report.catalog_line = match.group(0)
        if _INCOMPLETE_RE.search(line):
            report.incomplete.append(line.strip()[:200])
        if _ERROR_RE.search(line):
            report.errors.append(line.strip()[:200])
    if not report.profile_ready and not report.background_started:
        report.incomplete.clear()   # фон ещё ждёт первую анкету: «неполный» — ожидаемо, не сбой
    return report


def _is_process_first_line(line: str) -> bool:
    return "LLM:" in line and "jobbot" in line


def _is_previous_run_line(line: str) -> bool:
    return _START_MARKER in line or "Start polling" in line or "Run polling" in line


def check_log(path: Path, profile_complete: bool | None = None) -> list[Result]:
    """`profile_complete`: есть ли у установки полный профиль (None — не известно → фон без задач = ❌)."""
    section = "лог"
    if not path.is_file():
        return [skip(section, "data/jobbot.log", "лога нет — бот на этой установке ещё не запускался")]
    report = parse_log(path.read_text(encoding="utf-8", errors="replace"))
    if not report.boundary:
        return [skip(section, "граница последнего старта",
                     "в логе нет строки «Jobbot запущен» с началом процесса (лог обрезан или бот не стартовал)")]
    results = [
        fail(section, "ошибки ERROR/Traceback", f"{len(report.errors)} после последнего старта: "
             + "; ".join(report.errors[:3]))
        if report.errors else ok(section, "ошибки ERROR/Traceback", "нет после последнего старта"),
        fail(section, "профиль неполный", "; ".join(report.incomplete[:3]))
        if report.incomplete else ok(section, "профиль неполный", "строк «профиль … неполный» нет"),
        ok(section, "[background] started", f"запущено фоновых задач: {report.background_started}")
        if report.background_started else
        skip(section, "[background] started", "фон ждёт анкету: полного профиля ещё нет")
        if profile_complete is False and not report.profile_ready else
        fail(section, "[background] started", "после старта нет ни одной фоновой задачи"),
        ok(section, "автозагрузка каталога", report.catalog_line) if report.catalog_line
        else skip(section, "автозагрузка каталога", "строки «Catalog loaded/autoload» нет в этом прогоне"),
    ]
    return results


# --------------------------- БД (только чтение) ---------------------------

def open_ro(path: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    return conn


def check_schema(conn: sqlite3.Connection) -> list[Result]:
    section = "БД"
    columns = {row["name"] for row in conn.execute("PRAGMA table_info(channel_onboard)")}
    if not columns:
        return [fail(section, "таблица channel_onboard", "таблицы нет")]
    missing = [name for name in REQUIRED_ONBOARD_COLUMNS if name not in columns]
    indexes = {row["name"] for row in conn.execute("PRAGMA index_list(channel_onboard)")}
    missing_idx = [name for name in REQUIRED_ONBOARD_INDEXES if name not in indexes]
    return [
        fail(section, "колонки channel_onboard", f"нет: {', '.join(missing)}") if missing
        else ok(section, "колонки channel_onboard", ", ".join(REQUIRED_ONBOARD_COLUMNS)),
        fail(section, "индексы channel_onboard", f"нет: {', '.join(missing_idx)}") if missing_idx
        else ok(section, "индексы channel_onboard", ", ".join(REQUIRED_ONBOARD_INDEXES)),
    ]


def check_rejected_not_queued(conn: sqlite3.Connection) -> Result:
    from part_tg_monitor.channel_onboard import normalize

    section, what = "каталог", "rejected не в очереди онборда"
    rejected = {normalize(row["username"]) for row in
                conn.execute("SELECT username FROM channel_catalog WHERE status='rejected'")}
    if not rejected:
        return skip(section, what, "в каталоге нет каналов со статусом rejected")
    queued = [normalize(row["username"]) for row in
              conn.execute("SELECT username FROM channel_onboard WHERE status IN ('queued','joining')")]
    leaked = sorted(name for name in queued if name in rejected)
    if leaked:
        return fail(section, what, f"в очереди {len(leaked)} rejected: {', '.join('@' + n for n in leaked[:5])}")
    return ok(section, what, f"rejected в каталоге {len(rejected)}, в очереди онборда из них 0 (ждут: {len(queued)})")


def check_cleanup_and_unlisten(conn: sqlite3.Connection, extra_channels: list[str]) -> Result:
    from part_tg_monitor.channel_onboard import classify_unlisten, cleanup_sets, normalize

    section, what = "каналы", "cleanup_sets / classify_unlisten на строках БД"
    rows = list(conn.execute("SELECT * FROM channel_onboard"))
    if not rows:
        return skip(section, what, "channel_onboard пуста")
    queue, legacy = cleanup_sets(rows, extra_channels)
    known = {normalize(row["username"]) for row in rows}
    problems = []
    if not queue <= known:
        problems.append("очередь чистки содержит каналы вне channel_onboard")
    if legacy & known:
        problems.append("«старые» каналы пересекаются с channel_onboard")
    kinds: dict = {}
    for row in rows:
        kind = classify_unlisten(row["username"], rows, [], extra_channels)
        kinds[kind] = kinds.get(kind, 0) + 1
        if kind not in _UNLISTEN_KINDS:
            problems.append(f"@{row['username']}: неожиданный вид {kind!r}")
        if row["status"] == "requested" and kind != "request":
            problems.append(f"@{row['username']}: заявка → {kind!r}, ждали 'request'")
        if row["status"] == "active" and row["mode"] == "pull" and kind != "stop":
            problems.append(f"@{row['username']}: pull → {kind!r}, ждали 'stop'")
    if problems:
        return fail(section, what, "; ".join(problems[:3]))
    shown = ", ".join(f"{k}: {v}" for k, v in sorted(kinds.items(), key=lambda p: str(p[0])))
    return ok(section, what, f"строк {len(rows)}, к чистке {len(queue)}, старых {len(legacy)}; unlisten — {shown}")


# --------------------------- конфиг и профили ---------------------------

@dataclass
class Install:
    root: Path
    cfg: object
    profiles: dict


def load_install(root: Path) -> Install:
    """Конфиг и профили установки `root` без побочных эффектов (в отличие от load_app: ни Settings, ни .env,
    ни записей). Порядок слияния — как в core.config.load_cfg: config.yaml ← config.local.yaml ← overrides."""
    from core import config as c

    raw = c._read_yaml(root / "config" / "config.yaml")
    for extra in (root / "config" / "config.local.yaml", root / "data" / "overrides.yaml"):
        if extra.is_file():
            c._deep_merge(raw, c._read_yaml(extra))
    cfg = c.Config.model_validate(raw)
    single = root / "config" / "profile.local.yaml"
    if single.is_file():
        profiles = {"default": c.Profile.model_validate(c._read_yaml(single))}
    else:
        profiles = c.load_profiles(root, cfg.resumes) if cfg.resumes else {}
    return Install(root, cfg, profiles)


def check_profiles(install: Install) -> list[Result]:
    from core.onboard_form import missing_fields

    section = "профили"
    if not install.profiles:
        return [skip(section, "профили грузятся", "профилей нет (чистая установка — до первой анкеты)")]
    results = []
    for key, profile in install.profiles.items():
        missing = missing_fields(profile)
        results.append(fail(section, f"профиль {key}", f"не заполнено: {', '.join(missing)}") if missing
                       else ok(section, f"профиль {key}", "заполнен, грузится"))
    return results


def _profile_complete(install: Install | None) -> bool | None:
    """Есть ли хоть один полный профиль (как `core.onboard_gate.has_complete_profile`); нет данных об установке — None."""
    from core.onboard_form import missing_fields

    if install is None:
        return None
    return any(not missing_fields(profile) for profile in install.profiles.values())


def check_negation(install: Install) -> list[Result]:
    """#158: на реальном однословном элементе role_exclude профиля — отрицание снимает отказ, не-отрицание — нет."""
    from core.text_match import forbidden_hit

    section = "отрицание"
    rules = install.cfg.tg_monitor.filter.negation
    results = []
    for key, profile in install.profiles.items():
        listed = [w.strip() for w in profile.role_exclude if w and w.strip()]
        if not listed:
            results.append(skip(section, f"профиль {key}", "пропущено: в профиле нет запрещающих слов"))
            continue
        # окно «после» (массовый подбор НЕ нужен) действует только для однословного элемента
        words = [w for w in listed if len(w.split()) == 1]
        if not words:
            results.append(skip(section, f"профиль {key}", "пропущено: в профиле нет однословных запрещающих слов"))
            continue
        word = words[0].strip()
        should_pass = [f"Рекрутер, без {word}", f"Не нужен {word}", f"Recruiter without {word}"]
        should_reject = [f"Рекрутер: {word}", f"Не боишься {word}", f"{word}, опыт не нужен"]
        wrong = [f"«{t}» отсечён" for t in should_pass if forbidden_hit(t, word, rules)]
        wrong += [f"«{t}» пропущен" for t in should_reject if not forbidden_hit(t, word, rules)]
        results.append(fail(section, f"профиль {key}: «{word}»", "; ".join(wrong)) if wrong
                       else ok(section, f"профиль {key}: «{word}»",
                               f"{len(should_pass)} с отрицанием проходят, {len(should_reject)} без — отсекаются"))
    return results


def check_stop_words(install: Install) -> Result:
    from core.text_match import first_forbidden

    section, what = "стоп-слова", "отсекаются как раньше"
    words = [w for w in [*install.cfg.tg_monitor.filter.stop_words, *install.cfg.hh.stop_words] if w and w.strip()]
    if not words:
        return skip(section, what, "пропущено: в конфиге нет стоп-слов")
    rules = install.cfg.tg_monitor.filter.negation
    missed = [w for w in words if first_forbidden(f"Приглашаем: {w}", [w], rules) is None]
    if missed:
        return fail(section, what, f"не отсекаются: {', '.join(missed[:5])}")
    return ok(section, what, f"проверено слов: {len(set(words))}")


# --------------------------- анкета: языки и страны ---------------------------

def check_languages(install: Install) -> list[Result]:
    from core.onboard_form import FollowUp, Reject, parse_languages

    section = "языки"
    words = install.cfg.onboard_form.language_level_words
    results = []
    for text, level, word in (("английский upper-intermediate", "B2", "upper-intermediate"),
                              ("English C1 (Advanced)", "C1", None)):
        what = f"«{text}» → {level}"
        if word and word not in {w.lower() for w in words}:
            results.append(skip(section, what, f"в language_level_words нет «{word}»"))
            continue
        got = parse_languages(text, level_words=words)
        results.append(ok(section, what, str(got)) if isinstance(got, list) and got[0].endswith(f" {level}")
                       else fail(section, what, f"получили {got!r}"))
    got = parse_languages("English B2 C1", level_words=words)
    results.append(ok(section, "«English B2 C1» → отказ", "Reject") if isinstance(got, Reject)
                   else fail(section, "«English B2 C1» → отказ", f"получили {got!r}"))
    got = parse_languages("разговорный", level_words=words)
    results.append(ok(section, "«разговорный» → уровень кнопками", "FollowUp") if isinstance(got, FollowUp)
                   else fail(section, "«разговорный» → уровень кнопками", f"получили {got!r}"))
    return results


def check_countries(install: Install) -> list[Result]:
    from core.onboard_form import Reject, field_by_key, resolve_countries
    from part_onboard.form_flow import build_refs

    section = "страны"
    refs = build_refs(install.cfg)
    limit = field_by_key("relocation_ready").list_limit
    results = []

    typo = resolve_countries("Грузия, Вьетнм, Кипр", refs, limit=limit)
    good = resolve_countries("Грузия, Вьетнам, Кипр", refs, limit=limit)
    what = "опечатка «Вьетнм» → пример и исправление одного пункта"
    if isinstance(typo, Reject) and typo.index == 1 and not isinstance(good, Reject) and len(good) == 3:
        results.append(ok(section, what, f"Reject(index=1), после правки: {', '.join(good)}"))
    else:
        results.append(fail(section, what, f"опечатка → {typo!r}; исправленный → {good!r}"))

    groups = resolve_countries("Европа, Латам", refs, limit=limit, allow_groups=True)
    results.append(ok(section, "группы по-русски «Европа, Латам»", ", ".join(groups)) if isinstance(groups, list)
                   else fail(section, "группы по-русски «Европа, Латам»", f"отказ: {groups.reason}"))
    group_typo = resolve_countries("Евросоюзз", refs, limit=limit, allow_groups=True)
    results.append(ok(section, "«Евросоюзз» → отказ с примером", f"пример: {group_typo.example}")
                   if isinstance(group_typo, Reject) else fail(section, "«Евросоюзз» → отказ с примером",
                                                               f"принято: {group_typo!r}"))

    names = sorted(refs.known_countries)[:limit + 1]
    what = f"{limit + 1} стран → отказ по лимиту"
    if len(names) <= limit:
        results.append(skip(section, what, "в справочнике стран слишком мало записей"))
    else:
        too_many = resolve_countries(", ".join(names), refs, limit=limit)
        results.append(ok(section, what, "Reject") if isinstance(too_many, Reject)
                       else fail(section, what, "принято"))

    disputed = ("США", "ОАЭ", "ЮАР", "Кот-д’Ивуар")
    bad = [name for name in disputed if isinstance(resolve_countries(name, refs, limit=limit), Reject)]
    results.append(fail(section, "спорные написания", f"не распознаны: {', '.join(bad)}") if bad
                   else ok(section, "спорные написания", ", ".join(disputed)))
    results.append(skip(section, "регион HH для страны",
                        "локального справочника регионов HH нет (core.catalogs берёт его запросом к HH) — ручной пункт"))
    return results


# --------------------------- письма без тона ---------------------------

def check_letter_tone(install: Install) -> list[Result]:
    from core.text_gen import letter_variant, profile_tone, tone_rules

    section = "письма"
    results = []
    neutral = tone_rules(None, russian=True)
    english = tone_rules(None, russian=False)
    broken = [name for name, text in (("ru", neutral), ("en", english)) if "нейтральн" not in text]
    broken += ["«Буду рад» в нейтральном тоне"] if "Буду рад" in neutral else []
    results.append(fail(section, "нейтральный тон без тона кандидата", "; ".join(broken)) if broken
                   else ok(section, "нейтральный тон без тона кандидата", "ru/en: приветствие без имени, без рода"))
    for key, profile in install.profiles.items():
        tone = profile_tone(profile, install.cfg)
        variant = letter_variant(tone)
        if tone is None:
            results.append(ok(section, f"профиль {key}", f"тон не одобрен → вариант «{variant}»")
                           if variant == "neutral" else fail(section, f"профиль {key}", f"вариант {variant!r}"))
        else:
            results.append(ok(section, f"профиль {key}", f"тон одобрен → вариант «{variant}»")
                           if variant == "tone" and "ТОН КАНДИДАТА" in tone_rules(tone, russian=True)
                           else fail(section, f"профиль {key}", "тон одобрен, а промпт не по тону"))
    return results


# --------------------------- бэкапы: план без изменений ---------------------------

def decode_console(data: bytes | None) -> str:
    """Вывод PowerShell: UTF-8, иначе OEM-кодовая страница консоли (кириллица без мусора)."""
    if not data:
        return ""
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError:
        pass
    try:
        import ctypes
        codepage = f"cp{ctypes.windll.kernel32.GetOEMCP()}"  # type: ignore[attr-defined]
        return data.decode(codepage, errors="replace")
    except (AttributeError, OSError, LookupError):
        return data.decode("utf-8", errors="replace")


def judge_backup_output(returncode: int, stdout: str, stderr: str) -> Result:
    """Чистая оценка: ненулевой код или «failed» в выводе (скрипт бэкапа глотает сбой ротации) — ❌."""
    what = "backup_db.ps1 -DryRun"
    output = " ".join(f"{stdout} {stderr}".split())
    if returncode != 0:
        return fail("бэкап", what, f"код {returncode}: {output[:200]}")
    if re.search(r"\bfailed\b", output, re.IGNORECASE):
        return fail("бэкап", what, f"код 0, но сбой в выводе: {output[:200]}")
    return ok("бэкап", what, output[-200:] or "план напечатан")


def check_backup_dry_run(root: Path) -> Result:
    section, what = "бэкап", "backup_db.ps1 -DryRun"
    script = root / "scripts" / "backup_db.ps1"
    if not script.is_file():
        return skip(section, what, "scripts/backup_db.ps1 не найден")
    try:
        proc = subprocess.run(
            ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(script), "-DryRun"],
            capture_output=True, timeout=90, cwd=root, check=False)
    except FileNotFoundError:
        return skip(section, what, "powershell не найден (не Windows)")
    except subprocess.TimeoutExpired:
        return fail(section, what, "не уложился в 90 секунд")
    return judge_backup_output(proc.returncode, decode_console(proc.stdout), decode_console(proc.stderr))


# --------------------------- сборка прогона ---------------------------

def read_extra_channels(root: Path) -> list[str]:
    path = root / "data" / "extra_channels.txt"
    if not path.is_file():
        return []
    return [ln.strip() for ln in path.read_text(encoding="utf-8", errors="replace").splitlines()
            if ln.strip() and not ln.lstrip().startswith("#")]


def run_all(root: Path) -> list[Result]:
    try:
        install = load_install(root)
    except Exception as exc:  # noqa: BLE001 — без конфига остальные проверки неприменимы
        install = None
        install_error = f"{type(exc).__name__}: {exc}"
    results = run_check("лог", "data/jobbot.log",
                        lambda: check_log(root / "data" / "jobbot.log", _profile_complete(install)))
    db_path = root / "data" / "db.sqlite"
    if db_path.is_file():
        try:
            conn = open_ro(db_path)
        except sqlite3.Error as exc:
            results.append(fail("БД", "открытие только для чтения", f"{type(exc).__name__}: {exc}"))
            conn = None
    else:
        results.append(skip("БД", "data/db.sqlite", "базы нет — бот ещё не запускался"))
        conn = None
    if conn is not None:
        try:
            results += run_check("БД", "схема channel_onboard", lambda: check_schema(conn))
            results += run_check("каталог", "rejected не в очереди онборда", lambda: check_rejected_not_queued(conn))
            extra = read_extra_channels(root)
            results += run_check("каналы", "cleanup_sets / classify_unlisten",
                                 lambda: check_cleanup_and_unlisten(conn, extra))
        finally:
            conn.close()
    if install is None:
        results.append(fail("профили", "конфиг и профили грузятся", install_error))
    else:
        for section, what, func in (
            ("профили", "профили грузятся", lambda: check_profiles(install)),
            ("отрицание", "role_exclude с отрицанием", lambda: check_negation(install)),
            ("стоп-слова", "отсекаются как раньше", lambda: check_stop_words(install)),
            ("языки", "уровни словами", lambda: check_languages(install)),
            ("страны", "разбор стран и групп", lambda: check_countries(install)),
            ("письма", "тон не одобрен → нейтральный", lambda: check_letter_tone(install)),
        ):
            results += run_check(section, what, func)
    results += run_check("бэкап", "backup_db.ps1 -DryRun", lambda: check_backup_dry_run(root))
    return results


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Дымовая проверка установки Jobbot (только чтение).")
    parser.add_argument("--json", action="store_true", help="вывести отчёт в JSON")
    parser.add_argument("--root", type=Path, default=REPO_ROOT,
                        help="корень установки с data/ и config/ (по умолчанию — корень этого репозитория)")
    args = parser.parse_args(argv)
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    sys.path.insert(0, str(REPO_ROOT))
    results = run_all(args.root.resolve())
    print(json_report(results) if args.json else format_report(results))
    return exit_code(results)


if __name__ == "__main__":
    sys.exit(main())
