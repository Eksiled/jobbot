"""Дымовая проверка установки бота — только чтение (замена разовому смоуку 15.11).

Запуск (из корня репозитория):
    .\\.venv\\Scripts\\python.exe scripts\\smoke_live_checks.py [--json] [--root ПУТЬ]

Что делает: читает `data/jobbot.log`, БД (только `mode=ro`), конфиг и профили установки и гоняет чистые
функции ядра на фиксированных примерах (отрицание в запрещающих словах, уровни языков, разбор стран,
нейтральное письмо, чистка каналов); `scripts/backup_db.ps1 -DryRun` печатает план бэкапов.
Смоук #164 (заявки на вступление) гоняет реальные функции на КОПИИ БД (backup API из `mode=ro` во временный
каталог, пути channel-файлов подменены на временные) с фейковым Telegram-клиентом — без сети и без записи в `data/`.
Смоук #150 (онбординг: напоминания анкеты, тень, продолжение/кривой ввод/отмена анкеты, гейт до первого онборда, стиль
писем, стартовые каналы, имеющиеся подписки) — `scripts/smoke_150.py` + `scripts/smoke_150_channels.py`: реальные функции
бота на ВРЕМЕННЫХ БД (К6 «набор» — на копии боевой), фейковый Telegram, фиксированное время, пороги из конфига установки.
Смоук #177 (автовключение источников после первой анкеты: фон HH, поиск каналов, LinkedIn; «выключено, включится само» без
ролей и первая роль; не первая анкета; кнопки «Выключить») — `scripts/smoke_177.py`: реальные функции бота на копии конфига
установки в «свежем» состоянии и ВРЕМЕННОМ overrides, фейковое сообщение Telegram, проба LinkedIn — настоящая функция с
фейковым открывателем (запросов в сеть нет).
Смоук #180 (B97, повторы вакансий LinkedIn в разных странах) — `scripts/smoke_180.py`: правило `core/repeat_rule` на синтетике,
миграция `desc_sig` и схлопывание групп `norm_key` на КОПИИ боевой БД (backup API из `mode=ro`); без сети.
Смоук #116 (авто-пинг молчащему рекрутёру) — `scripts/smoke_116.py`: правила на синтетике; отбор и фразы на КОПИИ боевой БД без Telegram-клиента; живая — ≤ 10 вызовов (фразы).
Смоук #102 — миграция и фиды удалёнки на копии БД; сеть только при JOBBOT_SMOKE_ATS=1.
Смоук #273 — копия БД, фейковый источник с 429, без сети; живая проба — 1 запрос только при JOBBOT_SMOKE_LINKEDIN=1.
Смоук #280 — пересчёт оценок из БД только для чтения; пять вызовов нейросети при JOBBOT_SMOKE_LLM=1.
Смоук #279 — живое чтение HH только при JOBBOT_SMOKE_HH=1, с копией профиля браузера.
Смоук #294 — способ отклика TG: фикстуры + реплей `classify_apply` по строкам БД за 14 дней, только чтение.
Расход: полный прогон с `JOBBOT_SMOKE_LLM=1` ≈ 79 платных вызовов нейросети + до 10 на #116 (счётчик печатается в конце); без переменной — 0.
Без явных переключателей не вызывает Telegram/HH/нейросеть; не пишет в `data/`, не останавливает и не запускает бота.
Единственное исключение: `backup_db.ps1 -DryRun` при СОБСТВЕННОЙ ошибке (нет venv python, неверный тег)
может дописать `data/backups/backup.log` — так устроен сам скрипт бэкапа.
Вывод: строка на проверку `✅/❌/⏭ раздел — что — детали`, затем итог; код возврата 0, если нет ❌.
⏭ — проверка неприменима на этой установке (нет лога/БД/слов в профиле), не ошибка.
"""
from __future__ import annotations

import argparse
import json
import os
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


# --------------------------- #164: заявки на вступление (копия БД + фейк Telegram) ---------------------------

SECTION_164 = "#164 заявки"
_P164 = "smk164_"   # префикс тестовых строк в копии БД


def copy_db_to_temp(src: sqlite3.Connection, dest_dir: Path) -> Path:
    """Копия боевой БД через backup API (источник — соединение `mode=ro`) во временный каталог."""
    dest = dest_dir / "db_copy.sqlite"
    target = sqlite3.connect(dest)
    try:
        src.backup(target)
    finally:
        target.close()
    return dest


def copy_db_with_retry(src: sqlite3.Connection, dest_dir: Path, attempts: int = 3, pause: float = 1.0,
                       sleep: Callable[[float], None] | None = None) -> tuple[Path | None, str]:
    """Класс B: «database is locked/busy» у занятой боевой БД — transient, а не вердикт. Повторяем с паузой,
    после исчерпания попыток возвращаем (None, причина) — вызывающий отдаёт ⏭. Прочие ошибки — наружу."""
    import time

    pause_fn = sleep or time.sleep
    reason = ""
    for attempt in range(attempts):
        try:
            return copy_db_to_temp(src, dest_dir), ""
        except sqlite3.OperationalError as exc:
            text = str(exc).lower()
            if "locked" not in text and "busy" not in text:
                raise
            reason = str(exc)
            if attempt + 1 < attempts:
                pause_fn(pause)
    return None, reason


class _FakeTgClient:
    """Фейк Telethon-клиента: диалоги списком имён, отписки пишутся в `left`, сбой — `fail`."""

    def __init__(self):
        self.dialogs: list[str] = []
        self.fail: Exception | None = None
        self.left: list[str] = []

    async def get_dialogs(self):
        from types import SimpleNamespace
        if self.fail is not None:
            raise self.fail
        return [SimpleNamespace(entity=SimpleNamespace(username=n, id=100 + i, access_hash=7))
                for i, n in enumerate(self.dialogs)]

    async def get_input_entity(self, entity):
        from telethon.tl.types import InputPeerChannel
        return InputPeerChannel(5, 6)

    async def __call__(self, request):
        self.left.append(request.channel.username)


class _Smoke164:
    """Окружение: копия БД, пути channel-файлов подменены на временные, фейковый Telegram. Без сети."""

    def __init__(self, install: Install, db_path: Path, tmp: Path):
        from core import config as c

        self.tmp = tmp
        self.cfg = install.cfg.model_copy(deep=True)
        self.cfg.onboard.cleanup_delay_seconds = [0, 0]
        self.cfg.onboard.pull_delay_seconds = [0, 0]
        self.wait_days = self.cfg.onboard.request_wait_days
        self._saved_paths = (c.EXTRA_CHANNELS_PATH, c.REMOVED_CHANNELS_PATH)
        c.EXTRA_CHANNELS_PATH = tmp / "extra_channels.txt"
        c.REMOVED_CHANNELS_PATH = tmp / "removed_channels.txt"
        try:
            self._init_runtime(db_path)
        except BaseException:
            c.EXTRA_CHANNELS_PATH, c.REMOVED_CHANNELS_PATH = self._saved_paths   # любой сбой — пути назад
            raise

    def _init_runtime(self, db_path: Path) -> None:
        import asyncio
        import logging
        from types import SimpleNamespace

        from core.db import DB

        self.db = DB(db_path)
        self.sent: list[str] = []
        self.answers: list[str] = []
        self.removed: list[str] = []
        self.handlers: dict = {}
        self.client = _FakeTgClient()

        async def send(text, *args, **kwargs):
            self.sent.append(text)

        dp = SimpleNamespace(message=SimpleNamespace(register=self._register),
                             callback_query=SimpleNamespace(register=self._register))
        self.ctx = SimpleNamespace(
            db=self.db, app=SimpleNamespace(cfg=self.cfg, config_file_channels=set()),
            notifier=SimpleNamespace(send=send, dp=dp, owner_id=1),
            log=logging.getLogger("smoke164"), tg_flood_until=0, monitoring_active=True,
            background_status={}, tg_onboard_lock=asyncio.Lock(), tg_client=self.client,
            tg_cleanup_task=None, tg_cleanup_channel=self._cleanup_channel,
            tg_unlisten_channel=self._unlisten_channel)

    def _register(self, handler, *filters):
        self.handlers[handler.__name__] = handler

    def close(self) -> None:
        from core import config as c

        c.EXTRA_CHANNELS_PATH, c.REMOVED_CHANNELS_PATH = self._saved_paths
        self.db.close()

    # Замыкания из part_tg_monitor.setup повторены на тех же реальных помощниках (`_cleanup_channel`,
    # `_leave_from_dialogs`, `_unlisten_may_leave`); сама регистрация в Telethon не воспроизводится.
    def _remove_listening(self, uname, row):
        self.removed.append(uname)

    async def _cleanup_channel(self, username, leave, dialogs):
        from part_tg_monitor import _cleanup_channel
        return await _cleanup_channel(self.ctx, self.client, self._remove_listening, username, leave, dialogs)

    async def _unlisten_channel(self, username, leave, *, last_error=None):
        from core.db import utcnow_iso
        from part_tg_monitor import _leave_from_dialogs, _unlisten_may_leave
        from part_tg_monitor.channel_onboard import normalize

        uname = normalize(username)
        row = next((r for r in self.db.onboard_list() if normalize(r["username"]) == uname), None)
        leave = leave and _unlisten_may_leave(uname, row, getattr(self.ctx.app, "config_file_channels", set()))
        result = "stopped"
        if leave:
            result = "left" if await _leave_from_dialogs(self.ctx, self.client, uname) else "not_found"
        self._remove_listening(uname, row)
        if row is not None:
            self.db.onboard_mark(uname, status="left", left_at=utcnow_iso(), last_error=last_error)
        return result

    def reset_runtime(self, dialogs=(), fail=None) -> None:
        """Свежий снимок диалогов. `dialogs=None` — пустой снимок (так выглядит обрыв связи)."""
        import asyncio

        from part_tg_monitor.channel_onboard_io import invalidate_dialogs
        self.client.dialogs = [] if dialogs is None else [_P164 + "anchor", *dialogs]
        self.client.fail = fail
        self.client.left.clear()
        self.removed.clear()
        self.sent.clear()
        self.answers.clear()
        self.ctx.tg_onboard_lock = asyncio.Lock()
        invalidate_dialogs(self.ctx)

    def add_row(self, name: str, *, mode="push", **fields) -> str:
        name = _P164 + name
        self.db.onboard_enqueue([(name, mode, 1)])
        self.db.onboard_mark(name, **fields)
        return name

    def row(self, name: str):
        return next(r for r in self.db.onboard_list() if r["username"] == name)

    def iso_ago(self, days: float) -> str:
        from datetime import UTC, datetime, timedelta
        return (datetime.now(UTC) - timedelta(days=days)).isoformat()

    async def command(self, name: str, text: str = "") -> int:
        from types import SimpleNamespace

        async def answer(reply, **kwargs):
            self.answers.append(reply)
            return SimpleNamespace(message_id=len(self.answers))
        await self.handlers[name](SimpleNamespace(text=text, answer=answer))
        return len(self.answers)

    async def press(self, data: str, message_id: int) -> None:
        import asyncio
        from types import SimpleNamespace

        from core import diagnostics

        async def noop(*args, **kwargs):
            return None
        cb = SimpleNamespace(data=data, answer=noop,
                             message=SimpleNamespace(message_id=message_id, edit_reply_markup=noop))
        await self.handlers["on_onboard_cb"](cb)
        if diagnostics._bg_tasks:
            await asyncio.gather(*list(diagnostics._bg_tasks))


def _run164(env: _Smoke164, scenario, dialogs=()):
    import asyncio
    env.reset_runtime(dialogs=dialogs)
    return asyncio.run(scenario())


def _verdict(what: str, problems: list[str], detail: str) -> Result:
    return fail(SECTION_164, what, "; ".join(problems[:3])) if problems else ok(SECTION_164, what, detail)


def check164_cleanup(env: _Smoke164) -> Result:
    what = "/cleanup: «ждут одобрения заявки» и убрать заявку"
    half = env.wait_days / 2
    fresh = env.add_row("fresh", status="requested", requested_at=env.iso_ago(half))
    shown = env.add_row("fresh2", status="requested", requested_at=env.iso_ago(half))

    async def scenario():
        from core.diagnostics import _run_onboard_cleanup
        await env.command("on_cleanup")
        text = env.answers[-1]
        await _run_onboard_cleanup(env.ctx, "queue", {fresh})
        return text

    text = _run164(env, scenario)
    problems = []
    if "из них ждут одобрения заявки:" not in text or f"@{fresh}" not in text or f"@{shown}" not in text:
        problems.append("в тексте /cleanup нет строки «из них ждут одобрения заявки: N — @…»")
    after = env.row(fresh)
    if after["status"] != "left" or fresh not in env.removed:
        problems.append(f"заявка не снята: status={after['status']}, снята с прослушки={fresh in env.removed}")
    if env.client.left:
        problems.append(f"бот отписывался от канала, где только заявка: {env.client.left}")
    return _verdict(what, problems, "строка «из них ждут одобрения заявки» есть; после «убрать» status=left, отписок 0")


def check164_unlisten(env: _Smoke164) -> Result:
    what = "/unlisten @канал с заявкой"
    name = env.add_row("ask", status="requested", requested_at=env.iso_ago(env.wait_days / 2))

    async def scenario():
        message_id = await env.command("on_unlisten", f"/unlisten @{name}")
        preview = env.answers[-1]
        await env.press(f"onb:unl:go:{name}", message_id)
        return preview

    preview = _run164(env, scenario)
    problems = []
    if "заявка на вступление ждёт одобрения — перестану её ждать" not in preview:
        problems.append(f"предпросмотр без «перестану её ждать»: {preview[:80]!r}")
    if f"✅ @{name} убран: заявку больше не жду." not in env.sent:
        problems.append(f"нет итога «убран: заявку больше не жду» (сообщения: {env.sent[:2]})")
    if env.row(name)["status"] != "left":
        problems.append("статус не left")
    return _verdict(what, problems, "«перестану её ждать» → «убран: заявку больше не жду», status=left")


def check164_expiry(env: _Smoke164) -> Result:
    from part_tg_monitor import _index_dialogs_by_username
    from part_tg_monitor import channel_onboard_io as io

    what = f"срок request_wait_days={env.wait_days} дн.: истёкшая заявка → pull + request_expired"
    old = env.iso_ago(env.wait_days + 1)
    cached = env.add_row("expc", status="requested", requested_at=old, peer_id=11, access_hash=12)
    uncached = env.add_row("expu", status="requested", requested_at=old)
    young = env.add_row("young", status="requested", requested_at=env.iso_ago(env.wait_days / 2))

    async def scenario():
        for name in (cached, uncached, young):
            await io.check_requested(env.ctx, env.client, _index_dialogs_by_username, env.row(name))

    _run164(env, scenario)
    problems = []
    rows = {n: env.row(n) for n in (cached, uncached, young)}
    if (rows[cached]["status"], rows[cached]["mode"]) != ("active", "pull") or rows[cached]["done_at"] is not None:
        problems.append("истёкшая с peer не стала pull active без done_at")
    if (rows[uncached]["status"], rows[uncached]["mode"]) != ("queued", "pull"):
        problems.append("истёкшая без peer не стала pull в очереди")
    if rows[young]["status"] != "requested":
        problems.append("свежая заявка тронута до срока")
    logged = {r["target"]: r["detail"] for r in env.db.conn.execute(
        "SELECT target, detail FROM action_log WHERE action='request_expired'")}
    if logged.get(cached) != "pull" or logged.get(uncached) != "queued" or young in logged:
        problems.append(f"журнал request_expired неверен: { {k: v for k, v in logged.items() if k.startswith(_P164)} }")
    return _verdict(what, problems, "с peer → pull active, без peer → pull в очереди, свежая не тронута; "
                                    "в журнале request_expired")


def check164_approved_late(env: _Smoke164) -> Result:
    from part_tg_monitor import _index_dialogs_by_username
    from part_tg_monitor import channel_onboard_io as io
    from part_tg_monitor.channel_onboard import row_may_leave

    what = "одобрили после срока: отписка только от подписки бота, was_member не трогается"
    late = env.add_row("late", mode="pull", requested_at=env.iso_ago(env.wait_days + 1), bot_joined=1)
    own = env.add_row("own", mode="pull", bot_joined=0)

    async def scenario():
        from core.diagnostics import _run_onboard_cleanup
        problems = []
        for name in (late, own):   # активация pull-строки: канал уже в диалогах
            await io.process_one(env.ctx, env.client, env.row(name), None, _index_dialogs_by_username)
        rows = {n: env.row(n) for n in (late, own)}
        if rows[late]["was_member"] != 0 or not row_may_leave(rows[late]):
            problems.append("одобренная после срока заявка записана как своя подписка")
        if rows[own]["was_member"] != 1 or row_may_leave(rows[own]):
            problems.append("собственная подписка потеряла was_member")
        await env.command("on_unlisten", f"/unlisten @{late}")
        if "отпишусь, если подписка есть" not in env.answers[-1]:
            problems.append(f"/unlisten без «отпишусь, если подписка есть»: {env.answers[-1][:70]!r}")
        env.client.left.clear()
        await _run_onboard_cleanup(env.ctx, "queue", {late, own})
        return problems

    problems = _run164(env, scenario, dialogs=(late, own))
    if env.client.left != [late]:
        problems.append(f"/cleanup отписался от {env.client.left}, ждали только [{late}]")
    if env.row(own)["was_member"] != 1:
        problems.append("was_member своей подписки изменён")
    return _verdict(what, problems, "late: was_member=0, отписка есть; own: was_member=1, отписки нет")


def check164_connection_loss(env: _Smoke164) -> Result:
    import asyncio

    what = "обрыв связи при /cleanup: «Отписку от N … отложил»"
    asked = env.add_row("lostask", status="requested", requested_at=env.iso_ago(1))
    own = env.add_row("lostown", mode="pull", status="active", bot_joined=0, was_member=1)

    async def scenario():
        from core.diagnostics import _run_onboard_cleanup
        await _run_onboard_cleanup(env.ctx, "queue", {asked, own})
        deferred = list(env.sent)
        env.reset_runtime(dialogs=(), fail=ConnectionError("fake network down"))
        await _run_onboard_cleanup(env.ctx, "queue", {asked})
        return deferred, list(env.sent)

    env.reset_runtime(dialogs=None)    # пустой снимок диалогов — так выглядит обрыв связи
    deferred, raised = asyncio.run(scenario())
    problems = []
    text = deferred[-1] if deferred else ""
    if "Отписку от 1 канал отложил — не удалось проверить подписки, повтори позже" not in text:
        problems.append(f"нет «Отписку от 1 канал отложил…»: {text[:120]!r}")
    if env.row(own)["status"] != "left":
        problems.append("канал без нужды в отписке не снят с прослушки")
    if env.row(asked)["status"] != "requested":
        problems.append("заявка, требующая отписки, снята без проверки подписок")
    if not raised or "Очистка не начата" not in raised[-1]:
        problems.append(f"ошибка соединения: нет «Очистка не начата» ({raised[-1:]})")
    if env.client.left:
        problems.append("при обрыве выполнена отписка")
    return _verdict(what, problems, "пустой снимок: 1 отложен, ненужный снят с прослушки; "
                                    "ConnectionError: «Очистка не начата», отписок 0")


def check164_expired_counters(env: _Smoke164, tmp: Path) -> Result:
    import asyncio
    from types import SimpleNamespace
    from unittest import mock

    from core.db import DB
    from part_tg_monitor import channel_onboard_io as io

    what = "истёкшая заявка не в «+N новых» и без лишнего «онбординг завершён»"
    problems = []
    since, done, old = env.iso_ago(1), env.iso_ago(0), env.iso_ago(env.wait_days + 1)
    expired = env.add_row("cnt_exp", mode="pull", status="active", done_at=done)
    env.add_row("cnt_new", mode="pull", status="active", done_at=done)
    plain = env.db.onboard_done_since(since)
    env.db.onboard_mark(expired, requested_at=old)
    with_mark = env.db.onboard_done_since(since)
    if with_mark != plain - 1:
        problems.append(f"истёкшая заявка учтена в «+N новых»: без метки {plain}, с меткой {with_mark}")

    loop_db = DB(tmp / "loop.sqlite")    # отдельная пустая БД: в копии могут быть боевые строки очереди
    ctx = SimpleNamespace(**{**vars(env.ctx), "db": loop_db})
    loop_name = _P164 + "loop_exp"
    loop_db.onboard_enqueue([(loop_name, "pull", 1)])
    loop_db.onboard_mark(loop_name, requested_at=old, bot_joined=1)
    ticks: list[str] = []

    async def activate(ctx_, client, row, join, index_dialogs):
        ticks.append(row["username"])
        loop_db.onboard_mark(row["username"], status="active", done_at=io.utcnow_iso())

    async def stop_after_tick(ctx_, name, delay):
        if ticks:
            raise asyncio.CancelledError

    async def idle(*args, **kwargs):
        return None

    env.reset_runtime()
    ctx.tg_onboard_lock = env.ctx.tg_onboard_lock
    try:
        with mock.patch.object(io, "process_one", activate), \
                mock.patch.object(io, "background_sleep", stop_after_tick), \
                mock.patch.object(io, "maybe_check_manual_unsubscribes", idle):
            try:
                asyncio.run(io.onboard_loop(ctx, None, None, None))
            except asyncio.CancelledError:
                pass
        if ticks != [loop_name]:
            problems.append(f"истёкшая заявка не обработана циклом: {ticks}")
        if env.sent:
            problems.append(f"лишнее сообщение «онбординг завершён»: {env.sent[0][:60]!r}")
        if loop_db.get_meta("onboard_batch_started") is not None:
            problems.append("истёкшая заявка открыла пакет онбординга")
    finally:
        loop_db.close()
    return _verdict(what, problems, "done_since не считает истёкшую; цикл обработал её без «завершён» и без пакета")


def check_164(install: Install | None, src: sqlite3.Connection | None) -> list[Result]:
    """Смоук #164 на КОПИИ боевой БД (backup API из mode=ro) во временном каталоге; пути channel-файлов
    подменены на временные, Telegram — фейк. Боевая БД и data/ не меняются."""
    import tempfile

    if install is None:
        return [skip(SECTION_164, "смоук #164", "конфиг установки не загрузился")]
    if src is None:
        return [skip(SECTION_164, "смоук #164", "нет боевой БД для копии")]
    with tempfile.TemporaryDirectory(prefix="jobbot_smoke164_") as tmpname:
        tmp = Path(tmpname)
        env = None
        try:
            copy, busy = copy_db_with_retry(src, tmp)
            if copy is None:
                return [skip(SECTION_164, "смоук на копии БД", f"боевая БД занята, копия не снялась: {busy}")]
            env = _Smoke164(install, copy, tmp)
            import asyncio

            from core.diagnostics import setup
            asyncio.run(setup(env.ctx))
            results: list[Result] = []
            for what, func in (
                ("/cleanup: заявки", lambda: check164_cleanup(env)),
                ("/unlisten: заявка", lambda: check164_unlisten(env)),
                ("срок и request_expired", lambda: check164_expiry(env)),
                ("одобрили после срока", lambda: check164_approved_late(env)),
                ("обрыв связи при /cleanup", lambda: check164_connection_loss(env)),
                ("счётчики истёкшей заявки", lambda: check164_expired_counters(env, tmp)),
            ):
                results += run_check(SECTION_164, what, func)
            return results
        except Exception as exc:  # noqa: BLE001 — сбой подготовки = ❌ с причиной
            return [fail(SECTION_164, "подготовка копии БД", f"{type(exc).__name__}: {exc}")]
        finally:
            if env is not None:
                env.close()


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


# --------------------------- письма: нейтральный блок и манера (#195) ---------------------------

def check_letter_block(install: Install) -> list[Result]:
    from core.letter_manner import Manner, manner_to_dict
    from core.text_gen import letter_variant, neutral_block, voice_block

    section = "письма"
    results = []
    neutral = neutral_block(russian=True)
    english = neutral_block(russian=False)
    broken = [name for name, text in (("ru", neutral), ("en", english)) if "нейтральн" not in text]
    broken += ["«Буду рад» в нейтральном тоне"] if "Буду рад" in neutral else []
    broken += ["voice_block без манеры не равен нейтральному"] if voice_block({}, russian=True) != neutral else []
    results.append(fail(section, "нейтральный блок без манеры", "; ".join(broken)) if broken
                   else ok(section, "нейтральный блок без манеры", "ru/en: приветствие без имени, без рода"))
    voice = {"manner": {**manner_to_dict(Manner("lower", "none", True, "short", "vy", "light", None)),
                        "stats": {}, "updated_at": "smoke"}}
    with_manner = voice_block(voice, russian=True)
    problems = []
    if letter_variant(voice) != "builder" or letter_variant({}) != "builder":
        problems.append("метка письма не builder (#262)")
    if "МАНЕРА КАНДИДАТА" not in with_manner or "нейтральный (тон кандидата не настроен)" in with_manner:
        problems.append("с манерой промпт не по манере")
    results.append(fail(section, "блок с манерой", "; ".join(problems)) if problems
                   else ok(section, "блок с манерой", "метка «builder», блок манеры вытесняет нейтральный"))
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


def check_150(install: Install | None, src: sqlite3.Connection | None) -> list[Result]:
    """Смоук #150 (онбординг) — сценарии в `scripts/smoke_150.py` и `smoke_150_channels.py`, здесь подключение."""
    from scripts import smoke_150
    return smoke_150.check_150(install, src)


def check_177(install: Install | None) -> list[Result]:
    """Смоук #177 (автовключение источников) — сценарии в `scripts/smoke_177.py`, здесь подключение."""
    from scripts import smoke_177
    return smoke_177.check_177(install)


def check_180(install: Install | None) -> list[Result]:
    """Смоук #180 (повторы LinkedIn) — сценарии в `scripts/smoke_180.py`, здесь подключение."""
    from scripts import smoke_180
    return smoke_180.check_180(install) + smoke_180.check_180_delivered(install)


def check_145(install: Install | None) -> list[Result]:
    """Смоук #145 (/responded Хабр/LinkedIn, миграция на копии БД) — сценарии в `scripts/smoke_145.py`, здесь подключение."""
    from scripts import smoke_145
    return smoke_145.check_145(install)


def check_190(install: Install | None) -> list[Result]:
    """Смоук #190 Ч2 (правила голоса: обучение, поток) — сценарии в `scripts/smoke_190.py`; живая часть — при `JOBBOT_SMOKE_LLM=1`."""
    from scripts import smoke_190
    return smoke_190.check_190_voice(install) + smoke_190.check_190_learning(install) + smoke_190.check_190_flow(install)


def check_252(install: Install | None) -> list[Result]:
    """Смоук #252 (правила голоса не трогают параметры манеры; БД `mode=ro`) — сценарии в `scripts/smoke_252.py`; живая часть — `JOBBOT_SMOKE_LLM=1`."""
    from scripts import smoke_252
    return smoke_252.check_252(install)


def check_262(install: Install | None) -> list[Result]:
    """Смоук #262 (письмо-конструктор: офлайн на синтетике + живая часть 10 вакансий кэша, отчёт `docs/letters-eval-18nov-builder-proto.md`) — `scripts/smoke_262.py`;
    живая часть — `JOBBOT_SMOKE_LLM=1`."""
    from scripts import smoke_262
    return smoke_262.check_262(install)


def check_296(install: Install | None) -> list[Result]:
    from scripts import smoke_296
    return smoke_296.check_296(install)


def check_251(install: Install | None) -> list[Result]:
    """Смоук #7/#251 (единый гейт резолвов Telegram; аутрич без контакта; офлайн, БД `mode=ro`) — сценарии в `scripts/smoke_251.py`."""
    from scripts import smoke_251
    return smoke_251.check_251(install)


def check_116(install: Install | None) -> list[Result]:
    """Смоук #116 (авто-пинг молчащему рекрутёру: правила + отбор и фразы на копии БД) — `scripts/smoke_116.py`; живая часть — `JOBBOT_SMOKE_LLM=1`."""
    from scripts import smoke_116
    return smoke_116.check_116(install)


def check_272(install: Install | None) -> list[Result]:
    from scripts import smoke_272
    return smoke_272.check_272(install)


def check_102(install: Install | None) -> list[Result]:
    from scripts import smoke_102
    return smoke_102.check_102(install)


def check_273(install: Install | None) -> list[Result]:
    from scripts import smoke_273
    return smoke_273.check_273(install)


def check_275(install: Install | None) -> list[Result]:
    from scripts import smoke_275
    return smoke_275.check_275(install)


def check_278(root: Path) -> list[Result]:
    """Digest parsing, migration and ingestion on temporary databases only."""
    import asyncio
    import logging
    import tempfile
    from contextlib import closing
    from types import SimpleNamespace

    from telethon.tl.types import MessageEntityTextUrl

    import part_tg_monitor as monitor
    from core.config import Settings
    from core.db import DB
    from core.text_gen import build_textgen
    from part_tg_monitor.digest_split import split_digest

    text = (REPO_ROOT / 'tests/fixtures/tg_digest_recruiters.txt').read_text(encoding='utf-8')
    titles = ('Head of Recruitment / Talent Acquisition Lead | Плати по всему миру',
              'Senior Technical Recruiter | Selecty', 'IT-рекрутер | GRI',
              'IT-рекрутер | METRO', 'Рекрутер коммерческих позиций | Платёжный сервис А3')
    ids = ('139480306', '139536283', '100000003', '100000004', '100000005')
    units = lambda value: len(value.encode('utf-16-le')) // 2  # noqa: E731
    links = [(units(text[:text.index(title)]), units(title), f'https://hh.ru/vacancy/{ident}')
             for title, ident in zip(titles, ids, strict=True)]
    parts = split_digest(text, links, source='channel')
    results = [(ok if len(parts) == 5 else fail)('#278', 'разбор подборки',
               f'{len(parts)}: ' + ' | '.join(part.text.splitlines()[0] for part in parts))]
    try:
        install = load_install(root)
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            temp = Path(tmp)
            live = root / 'data' / 'db.sqlite'
            if live.is_file():
                with closing(open_ro(live)) as src:
                    copy, reason = copy_db_with_retry(src, temp)
                if not copy:
                    return results + [fail('#278', 'копия БД', str(reason))]
                with closing(sqlite3.connect(copy)) as snapshot:
                    old_count = snapshot.execute('SELECT count(*) FROM tg_vacancies').fetchone()[0]
                    old_columns = {row[1] for row in snapshot.execute('PRAGMA table_info(tg_vacancies)')}
                for _ in range(2):
                    db = DB(copy)
                    db.close()
                with closing(DB(copy)) as db:
                    count = db.conn.execute('SELECT count(*) FROM tg_vacancies').fetchone()[0]
                    indexes = {row['name'] for row in db.conn.execute('PRAGMA index_list(tg_vacancies)')}
                    zero = db.conn.execute('SELECT count(*) FROM tg_vacancies WHERE part_no<>0').fetchone()[0]
                    valid = count == old_count and 'ux_tg_vac_part' in indexes and 'ux_tg_vac' not in indexes
                    valid = valid and ('part_no' in old_columns or zero == 0)
                    for number in range(1, 4):
                        db.add_tg_vacancy('__smoke_278__', -278, str(number), part_no=number)
                    valid = valid and db.conn.execute("SELECT count(*) FROM tg_vacancies WHERE source_channel='__smoke_278__' AND message_id=-278").fetchone()[0] == 3
                    results.append((ok if valid else fail)('#278', 'миграция копии БД', f'строк: {old_count} → {count}; ненулевых частей: {zero}'))

            else:
                results.append(skip('#278', 'миграция копии БД', 'базы нет'))
            if not install.profiles:
                return results + [skip('#278', 'обработка', 'нет профилей')]
            with closing(DB(temp / 'flow.sqlite')) as db:
                log = logging.getLogger('smoke_278')
                settings = Settings(_env_file=str(root / '.env'))
                textgen = build_textgen(install.cfg.models, settings, db=db, log=log,
                                        profiles=list(install.profiles.values()))
                if textgen is None:
                    return results + [skip('#278', 'обработка', 'нейросеть недоступна')]
                cards = []

                async def send(card, **kwargs):
                    cards.append(card)

                app = SimpleNamespace(cfg=install.cfg, profiles=install.profiles,
                                      profile=next(iter(install.profiles.values())))
                ctx = SimpleNamespace(app=app, db=db, textgen=textgen,
                                      notifier=SimpleNamespace(send=send), log=log)
                msg = SimpleNamespace(id=278, message=text, date=None,
                                      entities=[MessageEntityTextUrl(offset=o, length=n, url=u) for o, n, u in links])
                asyncio.run(monitor._process_message(ctx, None, None, set(), SimpleNamespace(username='smoke278'), msg,
                                                     backfill=True))
                rows = db.conn.execute('SELECT part_no,relevance,match_score,status FROM tg_vacancies ORDER BY part_no').fetchall()
                delivered = [row[0] for row in db.conn.execute('SELECT vacancy_id FROM hh_delivered')]
                detail = '; '.join(f'{r[0]}: {r[1]}, {r[2]}, {r[3]}' for r in rows)
                results.append((ok if len(rows) == 5 else fail)('#278', 'обработка',
                               f'{detail}; карточек: {len(cards)}; HH: {delivered}'))
    except Exception as exc:  # noqa: BLE001
        results.append(fail('#278', 'смоук подборок', f'{type(exc).__name__}: {exc}'))
    return results


def check_280(install: Install | None, *, root=None) -> list[Result]:
    from scripts import smoke_280
    return smoke_280.check_280(install, root=root)


def check_279(install: Install | None) -> list[Result]:
    from scripts import smoke_279
    return smoke_279.check_279(install)


def check_294(install: Install | None) -> list[Result]:
    from scripts import smoke_294
    return smoke_294.check_294(install)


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
            results += run_check(SECTION_164, "смоук на копии БД", lambda: check_164(install, conn))
            results += run_check("#150", "смоук онбординга", lambda: check_150(install, conn))
        finally:
            conn.close()
    results += run_check("#177", "смоук автовключения источников", lambda: check_177(install))
    results += run_check("#180", "смоук повторов LinkedIn", lambda: check_180(install))
    results += run_check("#145", "смоук миграции outcome Хабр/LinkedIn", lambda: check_145(install))
    results += run_check("#190", "смоук правил голоса (обучение, поток)", lambda: check_190(install))
    results += run_check("#262", "смоук письма-конструктора (блоки, проверки, судья; живая часть — 10 вакансий)", lambda: check_262(install))
    results += run_check("#296", "смоук: стаж по специальности в представлении письма (живая часть — JOBBOT_SMOKE_LLM=1)", lambda: check_296(install))
    results += run_check("#252", "смоук: правила голоса не дублируют параметры манеры", lambda: check_252(install))
    results += run_check("#7/#251", "смоук: гейт резолвов Telegram и аутрич без контакта", lambda: check_251(install))
    results += run_check("#116", "смоук: авто-пинг (правила, фразы на копии БД)", lambda: check_116(install))
    results += run_check("#272", "смоук: строка v2 в «Отложенных» и «Пропущенном» (копия БД)",
                         lambda: check_272(install))
    results += run_check("#102", "смоук: фиды удалёнки (копия БД)", lambda: check_102(install))
    results += run_check("#273", "смоук: очередь LinkedIn (копия БД)", lambda: check_273(install))
    results += run_check("#275", "смоук: discovery aggregator", lambda: check_275(install))
    results += run_check("#280", "смоук: потолок «мало деталей» по 25в (офлайн по БД) + факты нейросетью", lambda: check_280(install, root=root))
    results += run_check("#279", "смоук: HH несколько страниц выдачи (живая часть — JOBBOT_SMOKE_HH=1)",
                         lambda: check_279(install))
    results += run_check("#294", "смоук: способ отклика при контакте в хвосте поста (БД mode=ro)",
                         lambda: check_294(install))
    if install is None:
        results.append(fail("профили", "конфиг и профили грузятся", install_error))
    else:
        for section, what, func in (
            ("профили", "профили грузятся", lambda: check_profiles(install)),
            ("отрицание", "role_exclude с отрицанием", lambda: check_negation(install)),
            ("стоп-слова", "отсекаются как раньше", lambda: check_stop_words(install)),
            ("языки", "уровни словами", lambda: check_languages(install)),
            ("страны", "разбор стран и групп", lambda: check_countries(install)),
            ("письма", "без манеры → нейтральный, с манерой → манера", lambda: check_letter_block(install)),
        ):
            results += run_check(section, what, func)
    results += run_check("бэкап", "backup_db.ps1 -DryRun", lambda: check_backup_dry_run(root))
    return results


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Дымовая проверка установки Jobbot (только чтение).")
    parser.add_argument("--json", action="store_true", help="вывести отчёт в JSON")
    parser.add_argument("--check278", action="store_true", help="смоук #278 на временной БД (возможны вызовы LLM)")
    parser.add_argument("--root", type=Path, default=REPO_ROOT,
                        help="корень установки с data/ и config/ (по умолчанию — корень этого репозитория)")
    args = parser.parse_args(argv)
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    sys.path.insert(0, str(REPO_ROOT))
    calls = _count_llm_calls() if os.environ.get("JOBBOT_SMOKE_LLM") == "1" else None
    results = (run_check('#278', 'смоук подборок', lambda: check_278(args.root.resolve()))
               if args.check278 else run_all(args.root.resolve()))
    print(json_report(results) if args.json else format_report(results))
    if calls is not None:
        print(f"Вызовов нейросети за прогон: {calls[0]} (ориентир — не больше ~30)", file=sys.stderr if args.json else sys.stdout)
    return exit_code(results)


def _count_llm_calls() -> list[int]:
    """Счётчик платных вызовов нейросети за прогон (`TextGen._call`; заглушки подменяют его на экземпляре и не считаются)."""
    from core.text_gen import TextGen
    counter = [0]
    real = TextGen._call

    def counted(self, *args, **kwargs):
        counter[0] += 1
        return real(self, *args, **kwargs)

    TextGen._call = counted
    return counter


if __name__ == "__main__":
    sys.exit(main())
