"""Смоук #177 (автовключение источников после ПЕРВОЙ анкеты установки).

Подключается из `scripts/smoke_live_checks.py` (`run_all`). Только чтение боевой установки: реальные функции бота
(`part_onboard.sources_flow.apply_autoenable`/`send`, `core.settings_menu._hh_on_first_role`/`_source_off`) гоняются на
копии конфига установки в «свежем» состоянии (все три источника выключены) и на ВРЕМЕННОМ `overrides.yaml`; проба
LinkedIn — фейковая (настоящих запросов нет), сообщение уходит в фейковый объект. Настройки установки (пороги, ключи,
тексты) берутся из её конфига, роли — условные числа (в боте роль HH — просто id).
НЕ делает: вызовов Telegram/HH/LinkedIn/нейросети, записей в `data/`, остановки/старта бота.
"""
from __future__ import annotations

import asyncio
import contextlib
import tempfile
from pathlib import Path
from types import SimpleNamespace as NS

SECTION = "#177"
_ROLES = (1, 2)   # условные id ролей HH — значение не важно, важно «есть / нет»


def _res():
    """Фабрики результатов смоук-скрипта (импорт отложен: скрипт запускается и как __main__, и как модуль)."""
    from scripts import smoke_live_checks as s
    return s


def _verdict(what: str, problems: list[str], detail: str):
    s = _res()
    return s.fail(SECTION, what, "; ".join(problems[:3])) if problems else s.ok(SECTION, what, detail)


@contextlib.contextmanager
def _isolated_overrides(tmp: Path):
    """`overrides.yaml` — во временный каталог (бот пишет туда настройки); после проверки путь возвращается."""
    from core import config as c

    saved = c.OVERRIDES_PATH
    c.OVERRIDES_PATH = tmp / "overrides.yaml"
    try:
        yield c.OVERRIDES_PATH
    finally:
        c.OVERRIDES_PATH = saved


def _fresh_ctx(install):
    """Контекст «установка только что поставлена»: конфиг установки, но все источники выключены."""
    cfg = install.cfg.model_copy(deep=True)
    cfg.hh.screen_enabled = False
    cfg.discovery.enabled = cfg.discovery.auto_enabled = False
    cfg.linkedin.enabled = False
    return NS(app=NS(cfg=cfg))


class _Msg:
    """Фейковое сообщение Telegram: запоминает отправленное."""

    def __init__(self):
        self.sent: list[tuple[str, object]] = []

    async def answer(self, text, reply_markup=None):
        self.sent.append((text, reply_markup))


def _probe(result):
    """Фейковая проба LinkedIn: возвращает вердикт или бросает исключение; запросов в сеть нет."""
    calls = []

    def probe():
        calls.append(1)
        if isinstance(result, Exception):
            raise result
        return result
    probe.calls = calls
    return probe


def _run_first(ctx, *, roles=_ROLES, first=True, starter_ok=True, probe="ok"):
    """Прогон шага «после анкеты» как в `form_flow._finish`: apply_autoenable → send. Возвращает (msg, probe)."""
    from core import config as c
    from core.settings_menu import ROLES_PATH_HINT
    from part_onboard import sources_flow

    msg, fake = _Msg(), (probe if callable(probe) else _probe(probe))
    binding = NS(key="smk177", professional_role=list(roles))

    async def go():
        result = await sources_flow.apply_autoenable(
            ctx, binding, first_profile=first, starter_ok=starter_ok, probe=fake,
            write=c.set_override, roles_hint=ROLES_PATH_HINT)
        await sources_flow.send(msg, result)
    asyncio.run(go())
    return msg, fake


def _state(ctx) -> tuple[bool, bool, bool]:
    cfg = ctx.app.cfg
    return (bool(cfg.hh.screen_enabled), bool(cfg.discovery.enabled and cfg.discovery.auto_enabled),
            bool(cfg.linkedin.enabled))


def _buttons(msg) -> list[str]:
    if not msg.sent or msg.sent[0][1] is None:
        return []
    return [b.callback_data for row in msg.sent[0][1].inline_keyboard for b in row]


def _text(msg) -> str:
    return msg.sent[0][0] if msg.sent else ""


def _saved(path: Path) -> dict:
    import yaml
    return (yaml.safe_load(path.read_text(encoding="utf-8")) or {}) if path.is_file() else {}


# --------------------------- проверки ---------------------------

def check_all_on(install, tmp: Path):
    """1. Первая анкета, роли HH есть, стартовые каналы поставились, LinkedIn доступен → всё включено + кнопки."""
    with _isolated_overrides(tmp) as path:
        ctx = _fresh_ctx(install)
        msg, probe = _run_first(ctx)
        problems = []
        if _state(ctx) != (True, True, True):
            problems.append(f"включено {_state(ctx)} вместо (HH, каналы, LinkedIn) = все")
        if len(msg.sent) != 1 or not _text(msg).startswith("🔌 Что бот включил сам после анкеты"):
            problems.append(f"итоговое сообщение: {_text(msg)[:60]!r}")
        if _buttons(msg) != ["set:srcoff:hh", "set:srcoff:disc", "set:srcoff:li"]:
            problems.append(f"кнопки «Выключить»: {_buttons(msg)}")
        if any(len(b.encode()) > 64 for b in _buttons(msg)):
            problems.append("callback_data длиннее 64 байт")
        saved = _saved(path)
        if not (saved.get("hh", {}).get("screen_enabled") is True and saved.get("linkedin", {}).get("enabled") is True
                and saved.get("discovery", {}).get("auto_enabled") is True):
            problems.append(f"overrides: {saved}")
        if len(probe.calls) != 1:
            problems.append(f"проб LinkedIn: {len(probe.calls)} (нужна ровно одна)")
    return _verdict("1. первая анкета: HH + каналы + LinkedIn включены, сообщение и кнопки", problems,
                    "3 источника включены и записаны в overrides, 3 кнопки «Выключить», проба 1 раз")


def check_linkedin_unavailable(install, tmp: Path):
    """2. LinkedIn недоступен (блок / таймаут) → остаётся выкл + «нужен прокси»; сбой пробы ≠ вердикт."""
    from urllib.error import HTTPError, URLError

    from part_linkedin.source import probe_guest_search

    def failing_opener(error):   # настоящая проба `probe_guest_search`, но «сеть» — фейковый открыватель
        def opener(request, timeout):
            raise error
        return lambda: probe_guest_search(opener)

    problems = []
    for label, error in (("блок 999", HTTPError("u", 999, "blocked", {}, None)), ("обрыв сети", URLError("reset")),
                         ("таймаут", TimeoutError())):
        with _isolated_overrides(tmp / label) as path:
            ctx = _fresh_ctx(install)
            msg, _ = _run_first(ctx, probe=failing_opener(error))
            if _state(ctx) != (True, True, False):
                problems.append(f"{label}: включено {_state(ctx)}, ждали HH+каналы без LinkedIn")
            if "LinkedIn недоступен из вашей сети — нужен прокси" not in _text(msg):
                problems.append(f"{label}: нет текста про прокси")
            if "set:srcoff:li" in _buttons(msg):
                problems.append(f"{label}: есть кнопка «Выключить LinkedIn» у выключенного источника")
            if "linkedin" in _saved(path):
                problems.append(f"{label}: LinkedIn записан в overrides")
    with _isolated_overrides(tmp / "crash"):   # падение самой пробы — не «заблокировано»
        ctx = _fresh_ctx(install)
        msg, _ = _run_first(ctx, probe=RuntimeError("boom"))
        if ctx.app.cfg.linkedin.enabled or "нужен прокси" in _text(msg):
            problems.append("сбой пробы выдан за вердикт")
    return _verdict("2. LinkedIn недоступен → выключен, «нужен прокси»", problems,
                    "блок/обрыв/таймаут (настоящая проба, фейковая сеть): LinkedIn выкл, текст про прокси, без кнопки; падение пробы ≠ «нужен прокси»")


def check_no_roles_then_first_role(install, tmp: Path):
    """3. Профиль без ролей HH → «Фон HH выключен…»; первая роль → «✅ Фон HH включён…» один раз."""
    from core import settings_menu

    with _isolated_overrides(tmp) as path:
        ctx = _fresh_ctx(install)
        ctx.app.cfg.hh.screen_enabled = True   # как в общем config.yaml: без ролей фон всё равно гасится
        msg, _ = _run_first(ctx, roles=())
        problems = []
        if ctx.app.cfg.hh.screen_enabled:
            problems.append("без ролей фон HH остался включён")
        if "Фон HH выключен" not in _text(msg) or "после этого фон включится сам" not in _text(msg):
            problems.append("нет текста «Фон HH выключен… включится сам»")
        if "hh" in _saved(path):
            problems.append("ключ hh записан в overrides (первая роль не сможет включить фон)")
        first = settings_menu._hh_on_first_role(ctx)     # путь /addrole (pickroleb:) и галочка (roleb:) — одна функция
        if not first or not ctx.app.cfg.hh.screen_enabled:
            problems.append("первая роль не включила фон HH")
        if _saved(path).get("hh", {}).get("screen_enabled") is not True:
            problems.append("включение не записано в overrides")
        if not settings_menu.HH_ON_NOTE.startswith("✅ Фон HH включён"):
            problems.append("текст «✅ Фон HH включён…» изменился")
        if settings_menu._hh_on_first_role(ctx):
            problems.append("повторная роль снова «включила» фон (сообщение пришло бы дважды)")
    with _isolated_overrides(tmp / "user_off") as path:   # владелец сам выключил HH → роль не трогает
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("hh:\n  screen_enabled: false\n", encoding="utf-8")
        ctx = _fresh_ctx(install)
        if settings_menu._hh_on_first_role(ctx) or ctx.app.cfg.hh.screen_enabled:
            problems.append("роль включила фон, который пользователь выключил сам")
    return _verdict("3. без ролей HH → «выключен»; первая роль → «✅ включён», повтор молчит", problems,
                    "фон гасится без записи в overrides; первая роль включает и пишет; повтор и ручное «выкл» — не трогает")


def check_not_first_profile(install, tmp: Path):
    """4. Не первая анкета (установка уже онбордена) → ничего не включается и не пишется, проба не гоняется."""
    with _isolated_overrides(tmp) as path:
        ctx = _fresh_ctx(install)
        msg, probe = _run_first(ctx, first=False)
        problems = []
        if _state(ctx) != (False, False, False):
            problems.append(f"включено {_state(ctx)}")
        if msg.sent:
            problems.append("сообщение отправлено")
        if path.exists():
            problems.append("overrides записан")
        if probe.calls:
            problems.append("проба LinkedIn вызвана")
    return _verdict("4. не первая анкета → ничего не включено и не написано", problems,
                    "конфиг не тронут, сообщений нет, overrides не создан, проб нет")


def check_off_buttons(install, tmp: Path):
    """5. Кнопка «Выключить» выключает соответствующий источник (остальные не трогает) и убирает свою кнопку."""
    from unittest.mock import AsyncMock

    from core import config as c
    from core import settings_menu
    from core import sources_autoenable as sa

    problems = []
    with _isolated_overrides(tmp) as path:
        ctx = _fresh_ctx(install)
        msg, _ = _run_first(ctx)
        markup = msg.sent[0][1]
        for source, expected in ((sa.DISCOVERY, (True, False, True)), (sa.HH, (False, False, True)),
                                 (sa.LINKEDIN, (False, False, False))):
            data = f"set:{sa.CB_OFF_PREFIX}{source}"
            message = NS(reply_markup=markup, edit_reply_markup=AsyncMock())
            cb = NS(data=data, message=message, answer=AsyncMock())
            asyncio.run(settings_menu._source_off(ctx, cb, source))
            if _state(ctx) != expected:
                problems.append(f"«{sa.SOURCE_NAMES[source]}»: состояние {_state(ctx)}, ждали {expected}")
            kept = message.edit_reply_markup.await_args.kwargs["reply_markup"]
            kept_data = [b.callback_data for row in (kept.inline_keyboard if kept else []) for b in row]
            if data in kept_data:
                problems.append(f"«{sa.SOURCE_NAMES[source]}»: кнопка осталась")
            markup = kept
        saved = _saved(path)
        if not (saved["hh"]["screen_enabled"] is False and saved["discovery"]["enabled"] is False
                and saved["discovery"]["auto_enabled"] is False and saved["linkedin"]["enabled"] is False):
            problems.append(f"overrides: {saved}")
        stale = NS(data="set:srcoff:zzz", message=NS(), answer=AsyncMock())   # старая кнопка → без записи
        asyncio.run(settings_menu._source_off(ctx, stale, "zzz"))
        if stale.answer.await_args.args != ("Кнопка устарела",):
            problems.append("неизвестный источник не отвечен как «устарела»")
        # «Выключить» читает ключи источника из `SOURCE_KEYS` — каждый ключ должен существовать в конфиге установки
        for source, keys in sa.SOURCE_KEYS.items():
            for key_path in keys:
                try:
                    sa.get_cfg_path(c.Config(), key_path)
                except AttributeError:
                    problems.append(f"ключ {'.'.join(key_path)} источника {source} не найден в Config")
    return _verdict("5. кнопки «Выключить» гасят свой источник и убирают свою кнопку", problems,
                    "каналы → HH → LinkedIn по очереди; соседи не тронуты; в overrides всё false; устаревшая кнопка отвечена")


CHECKS = (
    ("1 всё включено", check_all_on),
    ("2 LinkedIn недоступен", check_linkedin_unavailable),
    ("3 без ролей → первая роль", check_no_roles_then_first_role),
    ("4 не первая анкета", check_not_first_profile),
    ("5 кнопки «Выключить»", check_off_buttons),
)


def check_177(install) -> list:
    """Все смоуки #177: реальные функции бота на копии конфига и временных overrides, без сети и без записи в `data/`."""
    s = _res()
    if install is None:
        return [s.skip(SECTION, "смоук #177", "конфиг установки не загрузился")]
    results = []
    with tempfile.TemporaryDirectory(prefix="jobbot_smoke177_") as tmpname:
        tmp = Path(tmpname)
        for index, (what, func) in enumerate(CHECKS):
            sub = tmp / f"c{index}"
            sub.mkdir()
            results += s.run_check(SECTION, what, lambda f=func, d=sub: f(install, d))
    return results
