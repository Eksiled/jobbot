"""Смоук #150 (онбординг: анкета, напоминания, стиль писем, стартовые каналы, имеющиеся подписки).

Подключается из `scripts/smoke_live_checks.py` (`run_all`). Только чтение боевой установки: реальные функции
бота гоняются на ВРЕМЕННОЙ БД (пустой или копии боевой через backup API), с фейковым Telegram и фиксированным
временем; пути `extra_channels` / `removed_channels` / `overrides` подменены на временные и после проверки
возвращаются. Пороги (24 ч, тихие часы, дневные капы, число стартовых каналов) берутся из конфига установки.
НЕ делает: вызовов Telegram/HH/нейросети, записей в `data/`, остановки/старта бота.
"""
from __future__ import annotations

import asyncio
import contextlib
import logging
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any

SECTION = "#150"
_P = "smk150_"   # префикс тестовых строк


# --------------------------- общие помощники ---------------------------

def _res():
    """Фабрики результатов смоук-скрипта (импорт отложен: скрипт запускается и как __main__, и как модуль)."""
    from scripts import smoke_live_checks as s
    return s


def _verdict(what: str, problems: list[str], detail: str, section: str = SECTION):
    """Вердикт проверки; `section` — для смоуков других задач, переиспользующих этот помощник (#177)."""
    s = _res()
    return s.fail(section, what, "; ".join(problems[:3])) if problems else s.ok(section, what, detail)


@contextlib.contextmanager
def isolated_paths(tmp: Path):
    """Пути, которые бот пишет сам (extra/removed/overrides), — во временный каталог; после — назад."""
    from core import config as c

    saved = (c.EXTRA_CHANNELS_PATH, c.REMOVED_CHANNELS_PATH, c.OVERRIDES_PATH, c.CONFIG_LOCAL_PATH)
    c.EXTRA_CHANNELS_PATH = tmp / "extra_channels.txt"
    c.REMOVED_CHANNELS_PATH = tmp / "removed_channels.txt"
    c.OVERRIDES_PATH = tmp / "overrides.yaml"
    c.CONFIG_LOCAL_PATH = tmp / "config.local.yaml"
    try:
        yield
    finally:
        c.EXTRA_CHANNELS_PATH, c.REMOVED_CHANNELS_PATH, c.OVERRIDES_PATH, c.CONFIG_LOCAL_PATH = saved


def _cfg(install):
    return install.cfg.model_copy(deep=True)


def _db(tmp: Path, name: str = "smoke150.sqlite"):
    from core.db import DB
    return DB(tmp / name)


def _buttons(markup) -> list[str]:
    if markup is None:
        return []
    return [b.text for row in markup.inline_keyboard for b in row]


def _callbacks(messages) -> list[str]:
    return [data for m in messages for row in m.rows for _, data in row]


class _NoAssist:
    """Без нейросети: любой помощник анкеты — «неизвестно»."""

    def check_titles(self, items):
        return None

    def translate(self, roles):
        return None

    def suggest_adjacent(self, roles, profile):
        return None

    def suggest_keywords(self, roles, profile):
        return None


# --------------------------- К3: напоминание о брошенной анкете ---------------------------

class _FixedDatetime(datetime):
    moment: datetime = datetime(2026, 11, 16, 12, tzinfo=UTC)

    @classmethod
    def now(cls, tz=None):
        return cls.moment.astimezone(tz) if tz else cls.moment


def _loud_and_quiet_hours(cfg) -> tuple[list[int], list[int]]:
    from core.autopilot import in_quiet_hours

    q = cfg.tg_outreach
    quiet = [h for h in range(24) if in_quiet_hours(h, q.autopilot_quiet_start, q.autopilot_quiet_end)]
    return [h for h in range(24) if h not in quiet], quiet


class _RemindEnv:
    """Временная БД + фейковый бот; время `remind_tick` — `_FixedDatetime.moment`."""

    def __init__(self, install, tmp: Path):
        from core.timeutils import tz_of
        from part_onboard import form_flow as ff
        from part_onboard import form_state as fs

        self.ff, self.fs = ff, fs
        self.cfg = _cfg(install)
        self.tz = tz_of(self.cfg)
        self.db = _db(tmp, "k3.sqlite")
        self.sent: list[tuple[str, Any]] = []

        async def send_message(chat, text, reply_markup=None, **kw):
            self.sent.append((text, reply_markup))

        self.ctx = SimpleNamespace(app=SimpleNamespace(cfg=self.cfg, root=tmp), db=self.db,
                                   notifier=SimpleNamespace(owner_id=5, bot=SimpleNamespace(send_message=send_message)))

    def at(self, hour: int) -> datetime:
        return datetime(2026, 11, 16, hour, tzinfo=self.tz).astimezone(UTC)

    def draft(self, last_activity: datetime, **extra) -> dict:
        from core.onboard_form import FIELDS

        d = self.fs.new_draft({}, [], "", [], "cv.txt")
        d["field"] = FIELDS[0].key
        d["updated_at"] = last_activity.isoformat()
        d.update(extra)
        self.ff.save_draft(self.db, d)
        return d

    def tick(self, now: datetime) -> int:
        from unittest import mock

        _FixedDatetime.moment = now
        before = len(self.sent)
        with mock.patch.object(self.ff, "datetime", _FixedDatetime):
            asyncio.run(self.ff.remind_tick(self.ctx))
        return len(self.sent) - before

    def close(self):
        self.ff.reset_state()
        self.db.close()


def check_k3_remind(install, tmp: Path):
    what = "К3: напоминание через remind_after_hours, не в тихие часы, один раз"
    cfg = _cfg(install)
    loud, quiet = _loud_and_quiet_hours(cfg)
    if not loud:
        return _res().skip(SECTION, what, "в конфиге все часы тихие")
    env = _RemindEnv(install, tmp)
    problems = []
    try:
        after = timedelta(hours=env.cfg.onboard.remind_after_hours)
        now = env.at(loud[0])
        env.draft(now - after + timedelta(hours=1))
        if env.tick(now):
            problems.append("напомнил раньше срока")
        env.draft(now - after - timedelta(hours=1))
        if quiet and env.tick(env.at(quiet[0])):
            problems.append("напомнил в тихие часы")
        env.ff.reset_state()
        env.ff._waiting[5] = 1
        if env.tick(now):
            problems.append("напомнил, пока бот ждёт файл CV (человек в анкете)")
        env.ff.reset_state()
        env.cfg.resumes = []
        if env.tick(now) != 1:
            problems.append("не напомнил по истечении срока")
        else:
            text, markup = env.sent[-1]
            if text != env.ff.TEXT_REMIND or _buttons(markup) != ["Продолжить", "Не напоминать"]:
                problems.append(f"текст/кнопки первой анкеты не те: {text[:50]!r} {_buttons(markup)}")
        if env.tick(now + timedelta(minutes=5)):
            problems.append("повторил напоминание сразу (reminded_at не учтён)")
        if env.tick(now + after + timedelta(hours=1)) != 1:
            problems.append("не повторил напоминание через ещё один срок")
        env.draft(now - after - timedelta(hours=1), redo="a")
        if env.tick(now):
            problems.append("напомнил о «пройти заново»")
        env.draft(now - after - timedelta(hours=1))
        env.cfg.resumes = list(install.cfg.resumes) or [SimpleNamespace(key="x")]
        env.sent.clear()
        if env.tick(now) != 1 or env.sent[-1][0] != env.ff.TEXT_REMIND_NEXT:
            problems.append("для 2-го+ профиля нет текста «осталась незаконченная анкета нового профиля»")
    finally:
        env.close()
    return _verdict(what, problems, f"{env.cfg.onboard.remind_after_hours} ч тишины → 1 напоминание с «Продолжить/Не напоминать»; "
                                    "раньше срока, в тихие часы, при активной анкете, повторно сразу и для «заново» — тишина; "
                                    "у 2-го профиля свой текст")


def check_k3_remind_off(install, tmp: Path):
    what = "К3: «Не напоминать» → тишина, в «Профилях» «Продолжить анкету»"
    cfg = _cfg(install)
    loud, _ = _loud_and_quiet_hours(cfg)
    if not loud:
        return _res().skip(SECTION, what, "в конфиге все часы тихие")
    env = _RemindEnv(install, tmp)
    problems = []
    try:
        after = timedelta(hours=env.cfg.onboard.remind_after_hours)
        now = env.at(loud[0])
        d = env.draft(now - after - timedelta(hours=1))
        answers: list[str] = []

        async def answer(text=None, **kw):
            answers.append(text or "")

        async def noop(*a, **kw):
            return None

        cb = SimpleNamespace(answer=noop, message=SimpleNamespace(answer=answer, edit_reply_markup=noop))
        asyncio.run(env.ff._remind_off(env.ctx, cb, d))
        if not answers or "больше не напоминаю" not in answers[-1]:
            problems.append(f"нет ответа «больше не напоминаю»: {answers}")
        if env.tick(now + after * 3):
            problems.append("напомнил после «Не напоминать»")
        if not env.ff.remind_is_off(env.ctx):
            problems.append("remind_is_off=False — кнопка «Продолжить анкету» не появится")
        status, loaded = env.ff.load_draft(env.db)
        if status != "ok" or loaded.get("remind_off") is not True:
            problems.append("флаг remind_off не сохранён в черновике")
    finally:
        env.close()
    return _verdict(what, problems, "флаг сохраняется, напоминаний нет, remind_is_off=True (кнопка «Продолжить анкету» "
                                    "строится по нему в part_onboard.__init__)")


# --------------------------- К4: тень + кнопка автопилота ---------------------------

def check_k4_shadow(install, tmp: Path):
    from core import settings_menu
    from part_onboard import form_flow as ff
    from part_onboard import form_state as fs

    what = "К4: блок «Тень» только при выключенном автопилоте; кнопка автопилота по кругу"
    problems = []
    with isolated_paths(tmp):
        cfg = _cfg(install)
        shown: list[tuple[str, Any]] = []

        async def answer(text, reply_markup=None, **kw):
            shown.append((text, reply_markup))

        message = SimpleNamespace(answer=answer)
        ctx = SimpleNamespace(app=SimpleNamespace(cfg=cfg))
        outcome = {}
        for mode in ("off", "shadow", "on"):
            shown.clear()
            settings_menu.set_tg_autopilot_mode(cfg, mode)
            asyncio.run(ff._offer_shadow(ctx, message))
            outcome[mode] = list(shown)
        if len(outcome["off"]) != 1 or outcome["off"][0][0] != ff.TEXT_SHADOW \
                or _buttons(outcome["off"][0][1]) != ["Включить тень"]:
            problems.append("при выключенном автопилоте нет блока «Тень» с кнопкой «Включить тень»")
        if outcome["shadow"] or outcome["on"]:
            problems.append("блок «Тень» показан при включённой тени/автопилоте")
        settings_menu.set_tg_autopilot_mode(cfg, "off")
        modes = [settings_menu.cycle_tg_autopilot(cfg) for _ in range(3)]
        if modes != ["shadow", "on", "off"]:
            problems.append(f"кнопка автопилота идёт не выкл→тень→вкл→выкл: {modes}")
        if not settings_menu.enable_tg_shadow(cfg) or settings_menu.tg_autopilot_mode(cfg) != "shadow":
            problems.append("«Включить тень» не включила тень")
        settings_menu.set_tg_autopilot_mode(cfg, "on")
        if settings_menu.enable_tg_shadow(cfg) or settings_menu.tg_autopilot_mode(cfg) != "on":
            problems.append("«Включить тень» понизила уже включённый автопилот")
        if not (tmp / "overrides.yaml").is_file():
            problems.append("режим не записан в overrides (не переживёт рестарт)")
    if fs.CB_SHADOW != "oform:shadow":
        problems.append(f"callback «Включить тень» изменился: {fs.CB_SHADOW}")
    return _verdict(what, problems, "off → блок + кнопка; shadow/on → блока нет; цикл выкл→тень→вкл→выкл; "
                                    "«Включить тень» не понижает «вкл»; запись — во временный overrides")


# --------------------------- К2: анкета (продолжение, кривой ввод, старые кнопки) ---------------------------

def _refs(install):
    from part_onboard.form_flow import build_refs
    return build_refs(install.cfg)


def check_k2_resume(install, tmp: Path):
    from core.onboard_form import FIELDS
    from part_onboard import form_flow as ff
    from part_onboard import form_state as fs

    what = "К2: продолжение анкеты после рестарта (шаг валюты, ответ с попыткой)"
    refs = _refs(install)
    db = _db(tmp, "k2.sqlite")
    problems = []
    try:
        def view_text(draft):
            return [m.text for m in fs.current_view(draft, refs)]

        # шаг валюты: сумма без валюты → вопрос про валюту
        d = fs.new_draft({}, [], "llm", [], "cv.txt")
        d.update(field="salary_expectations")
        after_amount = fs.on_text(d, "10", refs, _NoAssist()).draft
        # поле с одной неверной попыткой
        typed = next(item for item in FIELDS if item.key == "location_country")
        d2 = fs.new_draft({}, [], "llm", [], "cv.txt")
        d2.update(field=typed.key)
        after_bad = fs.on_text(d2, "???", refs, _NoAssist()).draft
        for label, draft in (("валюта", after_amount), ("попытка", after_bad)):
            before = view_text(draft)
            ff.save_draft(db, draft)
            ff.reset_state()   # то, что делает рестарт процесса
            status, loaded = ff.load_draft(db)
            if status != "ok" or loaded is None:
                problems.append(f"{label}: черновик не загрузился после «рестарта» ({status})")
                continue
            if view_text(loaded) != before:
                problems.append(f"{label}: после рестарта другой вопрос")
            if loaded["followup"] != draft["followup"] or loaded["attempts"] != draft["attempts"]:
                problems.append(f"{label}: потеряно состояние шага")
            if label == "валюта":
                nxt = fs.on_text(loaded, "usd", refs, _NoAssist())
                if (nxt.draft.get("followup") or {}).get("step") != "confirm_amount":
                    problems.append("после «рестарта» ответ «usd» не продолжил шаг валюты")
        ctx = SimpleNamespace(notifier=SimpleNamespace(owner_id=5), db=db)
        if ff._wants_text(ctx):
            problems.append("после рестарта бот глотает посторонний текст, пока человек не вернулся в анкету")
        entry = fs.existing_view()
        if ("Продолжить", fs.CB_CONTINUE) not in [pair for row in entry.rows for pair in row]:
            problems.append("у «У тебя есть незаконченная анкета» нет кнопки «Продолжить»")
    finally:
        ff.reset_state()
        db.close()
    return _verdict(what, problems, "черновик в kv переживает сброс памяти процесса; тот же вопрос, followup и попытки; "
                                    "посторонний текст не глотается; вход предлагает «Продолжить»")


def check_k2_bad_input(install, tmp: Path):
    from core.onboard_form import FIELDS
    from part_onboard import form_state as fs

    what = "К2: три неверных ответа → «Пропустить пока» → «не заполнено», без «Да, дальше»"
    refs = _refs(install)
    item = next(i for i in FIELDS if i.key == "location_country")
    problems = []
    d = fs.new_draft({}, [], "llm", [], "cv.txt")
    d.update(field=item.key)
    for n in range(item.max_attempts):
        view = fs.current_view(d, refs)[0]
        if any(c.endswith(":p") for c in _callbacks([view])):
            problems.append(f"«Пропустить пока» появилась уже после {n} неверных ответов (ждали {item.max_attempts})")
        d = fs.on_text(d, "???", refs, _NoAssist()).draft
    skip = [c for c in _callbacks(fs.current_view(d, refs)) if c.endswith(":p")]
    if not skip:
        problems.append(f"после {item.max_attempts} неверных ответов нет «Пропустить пока»")
    else:
        d = fs.on_button(d, skip[0], refs, _NoAssist()).draft
        if item.key not in d["skipped"]:
            problems.append("поле не попало в skipped")
    d["step"], d["field"], d["followup"] = fs.STEP_SUMMARY, None, None
    summary = fs.summary_view(d, refs)
    if "Не заполнено:" not in summary.text:
        problems.append("в сводке нет «Не заполнено»")
    if any(c.startswith(fs.CB_FINISH) for c in _callbacks([summary])):
        problems.append("в сводке с незаполненным полем есть кнопка «Да, дальше»")
    if fs.CB_FIX not in _callbacks([summary]):
        problems.append("в сводке нет «Исправить поле»")
    picked = fs.on_button(d, fs.CB_FIX, refs, _NoAssist())
    if picked.draft["step"] != fs.STEP_FIX_PICK:
        problems.append("«Исправить поле» не открыло выбор поля")
    return _verdict(what, problems, f"{item.max_attempts} неверных → «Пропустить пока» → в сводке «Не заполнено», "
                                    "«Да, дальше» нет, «Исправить поле» открывает выбор")


def check_k2_stale_and_buttons(install, tmp: Path):
    from core import onboard_gate
    from part_onboard import form_flow as ff
    from part_onboard import form_state as fs

    what = "К2: «Отменить анкету» (подтверждение, удаление), старые кнопки → «устарела», onb: не задет"
    problems = []
    db = _db(tmp, "k2cb.sqlite")
    shown: list[tuple[str, Any]] = []
    alerts: list[str] = []

    async def answer(text=None, reply_markup=None, **kw):
        shown.append((text or "", reply_markup))

    async def noop(*a, **kw):
        return None

    def press(data):
        async def cb_answer(text=None, **kw):
            if text:
                alerts.append(text)

        cb = SimpleNamespace(data=data, answer=cb_answer, message=SimpleNamespace(answer=answer, edit_reply_markup=noop))
        asyncio.run(ff.on_callback(ctx, cb))

    try:
        ctx = SimpleNamespace(app=SimpleNamespace(cfg=install.cfg, root=tmp), db=db, notifier=SimpleNamespace(owner_id=5))
        d = fs.new_draft({}, [], "llm", [], "cv.txt")
        d.update(step=fs.STEP_SUMMARY, field=None)
        ff.save_draft(db, d)
        press(fs.CB_CANCEL)
        if "Да, удалить черновик" not in (_buttons(shown[-1][1]) if shown else []):
            problems.append("«Отменить анкету» не просит подтверждения")
        press(f"{fs.CB_CANCEL_YES}:deadbeef")
        if fs.TEXT_STALE not in alerts or ff.load_draft(db)[0] != "ok":
            problems.append("кнопка удаления от чужого черновика не «устарела» или удалила черновик")
        alerts.clear()
        press(f"{fs.CB_FINISH}:deadbeef")
        if fs.TEXT_STALE not in alerts:
            problems.append("«Да, дальше» от чужого черновика не «устарела»")
        shown.clear()
        press(f"{fs.CB_CANCEL_YES}:{d['id']}")
        if ff.load_draft(db)[0] != "none" or not shown or "Анкета удалена" not in shown[-1][0]:
            problems.append("подтверждённая отмена не удалила черновик")
        alerts.clear()
        press(f"{fs.CB_CANCEL_YES}:{d['id']}")
        if not alerts:
            problems.append("после удаления старая кнопка не получила ответ «анкета не найдена»")
    finally:
        ff.reset_state()
        db.close()
    if fs.PREFIX == "onb:" or "onb:".startswith(fs.PREFIX) or fs.PREFIX.startswith("onb:"):
        problems.append(f"префикс анкеты {fs.PREFIX!r} пересекается с префиксом каналов onb:")
    if onboard_gate.decide(ready=False, kind="callback", callback_data="onb:go") != onboard_gate.BLOCK:
        problems.append("до профиля кнопка каналов onb: не блокируется гейтом (ожидали BLOCK)")
    return _verdict(what, problems, "«Отменить» → «Да, удалить» удаляет черновик; чужие id → «устарела»; после удаления — "
                                    "«анкета не найдена»; oform: ≠ onb:")


def check_k2_single_and_clean_install(install, tmp: Path):
    import yaml

    from part_onboard import form_flow as ff

    what = "К2: одиночный профиль — анкета не стартует; первая анкета чистой установки отключает каналы config.yaml"
    problems = []
    db = _db(tmp, "k2s.sqlite")
    answers: list[str] = []

    async def answer(text=None, reply_markup=None, **kw):
        answers.append(text or "")

    message = SimpleNamespace(answer=answer)
    try:
        with isolated_paths(tmp):
            root = tmp / "single"
            (root / "config").mkdir(parents=True)
            (root / "config" / "profile.local.yaml").write_text("{}" + chr(10), encoding="utf-8")
            ctx = SimpleNamespace(app=SimpleNamespace(cfg=_cfg(install), root=root, config_file_channels=set()),
                                  db=db, notifier=SimpleNamespace(owner_id=5))
            asyncio.run(ff.start(ctx, message))
            if answers[-1:] != [ff.TEXT_SINGLE_MODE] or 5 in ff._waiting:
                problems.append("при config/profile.local.yaml анкета не отказала с объяснением")
            ff.reset_state()
            ctx.app.root = tmp
            asyncio.run(ff.start(ctx, message))
            if answers[-1:] != [ff.TEXT_ASK_CV] or 5 not in ff._waiting:
                problems.append("без одиночного файла анкета не попросила CV")
            # первая анкета чистой установки: каналы общего config.yaml отключаются
            ctx.app.config_file_channels = {"shared"}
            ctx.app.cfg.tg_monitor.channels = ["shared", "mine"]
            note = ff._clear_inherited_channels(ff._po(), ctx)
            saved = yaml.safe_load((tmp / "overrides.yaml").read_text(encoding="utf-8")) if (tmp / "overrides.yaml").is_file() else {}
            if note != ff.TEXT_CHANNELS_CLEARED or saved.get("tg_monitor", {}).get("channels") != []:
                problems.append(f"overrides без tg_monitor.channels: [] ({note[:40]!r}, {saved})")
            if ctx.app.cfg.tg_monitor.channels != ["mine"]:
                problems.append(f"живой конфиг не очищен от каналов config.yaml: {ctx.app.cfg.tg_monitor.channels}")
            # оператор задал каналы сам — не трогаем
            (tmp / "overrides.yaml").write_text("tg_monitor:" + chr(10) + "  channels: [own]" + chr(10), encoding="utf-8")
            ctx.app.cfg.tg_monitor.channels = ["shared", "own"]
            if ff._clear_inherited_channels(ff._po(), ctx) != "" or ctx.app.cfg.tg_monitor.channels != ["shared", "own"]:
                problems.append("каналы, заданные оператором, тронуты")
    finally:
        ff.reset_state()
        db.close()
    return _verdict(what, problems, "одиночный файл → отказ; чистая установка → в overrides tg_monitor.channels: [] "
                                    "и из живого конфига убраны каналы config.yaml; свои каналы оператора не трогаются")


# --------------------------- К5: гейт до первого онборда ---------------------------

def check_k5_gate(install, tmp: Path):
    from core import onboard_gate as g

    what = "К5: гейт — без профиля команды блокируются, анкета/помощь доступны; с профилем всё открыто"
    problems = []
    for command in ("/panel", "/hh", "/channels", "/cleanup"):
        if g.decide(ready=False, kind="message", text=command) != g.BLOCK:
            problems.append(f"{command} не блокируется до профиля")
    for command in ("/start", "/help", "/status", "/ping", "/health", "/onboard", "/onboard_cancel"):
        if g.decide(ready=False, kind="message", text=command) != g.ALLOW:
            problems.append(f"{command} заблокирована до профиля")
    if g.decide(ready=False, kind="callback", callback_data=g.CB_START) != g.ALLOW:
        problems.append("кнопка «Начать» заблокирована")
    if g.decide(ready=False, kind="message", text="просто текст") != g.ALLOW_IF_HANDLED:
        problems.append("свободный текст не отдан хендлеру анкеты")
    if g.decide(ready=True, kind="message", text="/panel") != g.ALLOW:
        problems.append("с профилем /panel не открыта")
    if g.profiles_ready(SimpleNamespace(profiles={}, profile=None)):
        problems.append("пустая установка считается готовой")
    if g.status_line(ready=True, draft_exists=False) is not None:
        problems.append("строка «фон ждёт» показана при готовом профиле")
    waiting = g.status_line(ready=False, draft_exists=False) or ""
    if "Фоновые задачи ждут профиль" not in waiting:
        problems.append("нет строки «фон ждёт профиль» для чистой установки")
    if install.profiles and not g.profiles_ready(SimpleNamespace(profiles=install.profiles, profile=None)):
        problems.append("профили этой установки не проходят гейт (бот не стартовал бы фон)")
    return _verdict(what, problems, "чистая установка: /panel,/hh,/channels,/cleanup → блок; /start,/help,/status,/ping,/health,"
                                    "/onboard → открыты; профили установки (если есть) гейт проходят")


# --------------------------- К7в/К7г: стиль писем ---------------------------

def check_k7v_samples(install, tmp: Path):
    from core import voice
    from part_onboard import style_state as ss

    what = "К7в: проверка примеров (не текст / пересланное / короткое / ссылка) и слоты"
    problems = []
    limits = install.cfg.voice.sample_limits()
    normal = ("Привет! Смотрю твою вакансию и хочу коротко рассказать, чем занимаюсь: последние годы закрываю "
              "позиции в продуктовых командах, сама веду поиск, договариваюсь с нанимающими менеджерами и "
              "собираю обратную связь по кандидатам. Если удобно, давай созвонимся на этой неделе и обсудим "
              "детали, мне важно понять задачи и команду до первого разговора.")
    cases = (
        ("голос/стикер", voice.SampleInput(None, "other", False), True),
        ("пересланное", voice.SampleInput(normal, "text", True), True),
        ("короткое", voice.SampleInput("ок", "text", False), True),
        ("со ссылкой", voice.SampleInput(normal + " https://example.com/page", "text", False), True),
        ("нормальный", voice.SampleInput(normal, "text", False), False),
    )
    for label, sample, must_reject in cases:
        got = voice.check_sample(sample, [], limits)
        if isinstance(got, voice.Reject) != must_reject:
            problems.append(f"{label}: {'принят' if must_reject else 'отклонён'} ({getattr(got, 'reason', '')[:40]})")
    dup = voice.check_sample(voice.SampleInput(normal, "text", False), [normal], limits)
    if not isinstance(dup, voice.Reject):
        problems.append("повтор прежнего примера принят")
    # слоты: английский — только при английском от min_level
    voice_cfg = install.cfg.voice
    plans = {}
    for label, langs in (("без английского", [[]]), ("английский B2", [["English B2"]])):
        plans[label] = ss.new_draft(voice_cfg.slot_counts, langs, voice_cfg.english_min_level)["plan"]
    if voice.ENGLISH not in plans["английский B2"]:
        problems.append("английский слот не появился при английском B2")
    if voice.ENGLISH in plans["без английского"]:
        problems.append("английский слот без английского в профиле")
    return _verdict(what, problems, "голос/пересланное/короткое/со ссылкой/повтор → отказ; нормальный → принят; "
                                    "английский слот не появляется без английского")


def check_k7v_state_and_menu(install, tmp: Path):
    from part_onboard import style_flow as sf
    from part_onboard import style_state as ss

    what = "К7в: продолжить/начать заново, 4-я перегенерация → примеры заново, «Удалить мои примеры»"
    problems = []
    db = _db(tmp, "k7v.sqlite")
    try:
        voice_cfg = install.cfg.voice
        draft = ss.new_draft(voice_cfg.slot_counts, [[]], voice_cfg.english_min_level)
        sf.save_draft(db, draft)
        loaded = sf.load_draft(db)
        if loaded is None or loaded["run"] != draft["run"]:
            problems.append("черновик стиля не пережил сохранение (продолжение после перерыва)")
        d = draft
        for slot in draft["plan"]:
            d = ss.accept(d, f"пример {slot}")
        if d["step"] != "generate":
            problems.append("после всех примеров шаг не перешёл к генерации")
        d = ss.review(d, {"formality": "neutral"})
        max_attempts = voice_cfg.max_attempts
        for _ in range(max_attempts):
            d = ss.retry(d, max_attempts)
            if d["step"] != "generate":
                break
            d = ss.review(d, {"formality": "neutral"})
        d = ss.retry(d, max_attempts)
        if d["samples"] or d["step"] != "sample" or d["attempts"] != 0:
            problems.append("после лимита перегенераций примеры не сброшены («Пришли примеры заново»)")
        # меню: «Продолжить»/«Начать заново» при черновике, «Удалить мои примеры» при сохранённом
        cfg = _cfg(install)
        if not cfg.resumes:   # чистая установка: меню стиля доступно только при профилях — подставляем привязки для смоука
            from core.config import ResumeBinding
            cfg.resumes = [ResumeBinding(key=k, title=k, profile=f"config/profile.{k}.local.yaml")
                           for k in install.profiles] or [ResumeBinding(key="smk", title="smk", profile="x.yaml")]
        ctx = SimpleNamespace(db=db, app=SimpleNamespace(cfg=cfg, root=tmp, profiles=install.profiles, profile=None),
                              notifier=SimpleNamespace(owner_id=5))
        shown: list[tuple[str, Any]] = []

        async def answer(text, reply_markup=None, **kw):
            shown.append((text, reply_markup))

        sf.save_draft(db, draft)
        asyncio.run(sf.menu(ctx, SimpleNamespace(answer=answer)))
        labels = _buttons(shown[-1][1]) if shown else []
        if "▶️ Продолжить" not in labels or "Начать заново" not in labels:
            problems.append(f"меню при брошенном шаге без «Продолжить»/«Начать заново»: {labels}")
        if "🗑 Удалить мои примеры" not in labels:
            problems.append("меню без «Удалить мои примеры» при сохранённом черновике")
    finally:
        db.close()
    return _verdict(what, problems, "черновик переживает сохранение; после лимита перегенераций — заново; "
                                    "меню даёт «Продолжить»/«Начать заново»/«Удалить мои примеры»")


def _style_ctx(profiles: dict, cfg):
    return SimpleNamespace(app=SimpleNamespace(cfg=cfg, profiles=profiles, profile=None),
                           db=SimpleNamespace(get_meta=lambda key: None))      # #193: манера — в БД, не в профиле


def check_k7g_gate(install, tmp: Path):
    from core import style_gate as sg

    what = "К7г: тон общий для профилей; без тона — предупреждение; три выбора"
    problems = []
    profiles = dict(install.profiles)
    approved_keys = [k for k, p in profiles.items() if sg._cached_tone(p, install.cfg) is not None]
    if not approved_keys:
        return _res().skip(SECTION, what, "в профилях установки нет одобренного стиля (сначала пройди шаг «✍️ Стиль писем»)")
    donor = profiles[approved_keys[0]]
    bare = {k: p.model_copy(update={"style": None}) for k, p in profiles.items()}
    ctx_none = _style_ctx(bare, install.cfg)
    if not sg.person_style_missing(ctx_none) or not all(sg.style_missing(ctx_none, p) for p in bare.values()):
        problems.append("без одобренного стиля у всех профилей гейт не срабатывает")
    one_approved = dict(bare)
    one_approved[approved_keys[0]] = donor
    ctx_one = _style_ctx(one_approved, install.cfg)
    if sg.person_style_missing(ctx_one):
        problems.append("при одном одобренном профиле человек считается без стиля")
    others = [p for k, p in one_approved.items() if k != approved_keys[0]]
    if others and any(sg.effective_tone(ctx_one, p) != sg.effective_tone(ctx_one, donor) for p in others):
        problems.append("второй профиль пишет не одобренным тоном первого")
    if others and any(sg.style_missing(ctx_one, p) for p in others):
        problems.append("второй профиль предупреждает, хотя тон уже одобрен на другом")

    answers = {"go": sg.GO, "style": sg.STYLE, "later": sg.LATER}
    for label, choice in (("go", sg.GO), ("style", sg.STYLE), ("later", sg.LATER)):
        opened: list[Any] = []
        sent: list[str] = []

        async def triage(text, options, header=None, _choice=choice):
            triage.options = [key for key, _ in options]
            return _choice

        async def send(text, reply_markup=None, _sent=sent, **kw):
            _sent.append(text)

        async def opener(ctx, reply, _opened=opened):
            _opened.append(reply)

        ctx = SimpleNamespace(notifier=SimpleNamespace(triage=triage, send=send), log=logging.getLogger("smoke150"))
        prev, prev_manner = sg._menu_opener, sg._manner_opener
        sg.set_menu_opener(opener)
        sg.set_manner_opener(None)          # кнопку манеры (#190) проверяют тесты гейта; здесь — три базовых выбора
        try:
            got = asyncio.run(sg.ask(ctx))
        finally:
            sg.set_menu_opener(prev)
            sg.set_manner_opener(prev_manner)
        if got != answers[label]:
            problems.append(f"выбор {label}: ask вернул {got}")
        if label == "style" and (not opened or sg.STYLE_RETRY_TEXT not in sent):
            problems.append("«Настроить стиль» не открыла меню/не объяснила повтор")
        if label != "style" and opened:
            problems.append(f"выбор {label} открыл меню стиля")
        if sorted(triage.options) != sorted([sg.GO, sg.STYLE, sg.LATER]):
            problems.append(f"кнопки предупреждения не те: {triage.options}")
    return _verdict(what, problems, "один одобренный профиль → второй пишет тем же тоном и не предупреждает; "
                                    "без тона все предупреждают; «Настроить стиль»/«Всё равно»/«Не сейчас» отдают STYLE/GO/LATER")


def check_k7g_autopilot_notice(install, tmp: Path):
    import part_tg_outreach as po

    what = "К7г: автопилот без тона — одно сообщение в сутки с «Настроить стиль»"
    problems = []
    cfg = _cfg(install)
    db = _db(tmp, "k7g.sqlite")
    sent: list[tuple[str, Any]] = []
    fail = {"on": False}

    async def send(text, reply_markup=None, **kw):
        if fail["on"]:
            raise ConnectionError("fake")
        sent.append((text, reply_markup))

    ctx = SimpleNamespace(app=SimpleNamespace(cfg=cfg), db=db, notifier=SimpleNamespace(send=send),
                          log=logging.getLogger("smoke150"))
    try:
        hours = cfg.tg_outreach.autopilot_style_notice_hours
        asyncio.run(po._style_idle_notice(ctx))
        if len(sent) != 1 or sent[0][0] != po.style_gate.AUTOPILOT_NOTICE_TEXT \
                or po.style_gate.STYLE_LABEL not in _buttons(sent[0][1]):
            problems.append(f"первое уведомление не то: {[s[0] for s in sent]}")
        asyncio.run(po._style_idle_notice(ctx))
        if len(sent) != 1:
            problems.append("второе уведомление ушло в тот же срок")
        old = (datetime.now(UTC) - timedelta(hours=hours + 1)).isoformat()
        db.set_meta(po.STYLE_NOTICE_KEY, old)
        db.set_meta(po.STYLE_NOTICE_TRY_KEY, old)
        asyncio.run(po._style_idle_notice(ctx))
        if len(sent) != 2:
            problems.append(f"через {hours} ч уведомление не повторилось")
        db.set_meta(po.STYLE_NOTICE_KEY, old)
        db.set_meta(po.STYLE_NOTICE_TRY_KEY, old)
        fail["on"] = True
        asyncio.run(po._style_idle_notice(ctx))
        fail["on"] = False
        asyncio.run(po._style_idle_notice(ctx))
        if len(sent) != 2:
            problems.append("после сбоя отправки повтор пошёл раньше чем через час")
    finally:
        db.close()
    return _verdict(what, problems, f"1-е уведомление с «Настроить стиль», повтор — не раньше {cfg.tg_outreach.autopilot_style_notice_hours} ч; "
                                    "сбой отправки не считается «отправлено», повтор не чаще раза в час")


# --------------------------- точка входа ---------------------------

def check_150(install, src) -> list:
    """Все смоуки #150 на временных БД; боевая БД открыта `mode=ro` только как источник копии (К6 «набор»)."""
    import tempfile

    from scripts import smoke_150_channels as channels

    s = _res()
    if install is None:
        return [s.skip(SECTION, "смоук #150", "конфиг установки не загрузился")]
    plain = (
        ("К3 напоминание", check_k3_remind),
        ("К3 «Не напоминать»", check_k3_remind_off),
        ("К4 тень", check_k4_shadow),
        ("К2 продолжение", check_k2_resume),
        ("К2 кривой ввод", check_k2_bad_input),
        ("К2 старые кнопки", check_k2_stale_and_buttons),
        ("К2 одиночный/чистая установка", check_k2_single_and_clean_install),
        ("К5 гейт", check_k5_gate),
        ("К7в примеры", check_k7v_samples),
        ("К7в шаг", check_k7v_state_and_menu),
        ("К7г гейт", check_k7g_gate),
        ("К7г автопилот", check_k7g_autopilot_notice),
    )
    results = []
    with tempfile.TemporaryDirectory(prefix="jobbot_smoke150_") as tmpname:
        tmp = Path(tmpname)
        jobs = [(what, lambda t, f=func: f(install, t)) for what, func in plain]
        jobs += [(what, (lambda t, f=func, needs=needs_src: f(install, src, t) if needs else f(install, t)))
                 for what, func, needs_src in channels.CHECKS]
        for index, (what, func) in enumerate(jobs):
            sub = tmp / f"c{index}"
            sub.mkdir()
            results += s.run_check(SECTION, what, lambda f=func, d=sub: f(d))
    return results
