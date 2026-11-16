"""Смоук #177 (автовключение источников после ПЕРВОЙ анкеты установки).

Подключается из `scripts/smoke_live_checks.py` (`run_all`). Только чтение боевой установки: реальные функции бота
(`part_onboard.sources_flow.apply_autoenable`/`send`, настоящий обработчик колбэков `core.settings_menu` (`pickroleb:`, `roleb:`, `srcoff:`)) гоняются на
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
    from scripts import smoke_150
    return smoke_150._verdict(what, problems, detail, SECTION)


@contextlib.contextmanager
def _isolated_overrides(tmp: Path):
    """Пути, которые бот пишет сам, — во временный каталог (`smoke_150.isolated_paths`); отдаёт путь overrides."""
    from scripts import smoke_150
    with smoke_150.isolated_paths(tmp):
        yield tmp / "overrides.yaml"


def _fresh_ctx(install):
    """Контекст «установка только что поставлена»: конфиг установки, но все источники выключены."""
    cfg = install.cfg.model_copy(deep=True)
    cfg.hh.screen_enabled = False
    cfg.discovery.enabled = cfg.discovery.auto_enabled = False
    cfg.linkedin.enabled = False
    cfg.habr.enabled = type(cfg.habr)().enabled   # Хабр (#186) в свежей установке — по умолчанию (вкл)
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
        if _buttons(msg) != ["set:srcoff:hh", "set:srcoff:disc", "set:srcoff:li", "set:srcoff:habr"]:
            problems.append(f"кнопки «Выключить»: {_buttons(msg)}")
        if any(len(b.encode()) > 64 for b in _buttons(msg)):
            problems.append("callback_data длиннее 64 байт")
        saved = _saved(path)
        if not (saved.get("hh", {}).get("screen_enabled") is True and saved.get("linkedin", {}).get("enabled") is True
                and saved.get("discovery", {}).get("auto_enabled") is True
                and "habr" not in saved):   # Хабр включён по умолчанию — в overrides не пишется (#186, 2а)
            problems.append(f"overrides: {saved}")
        if len(probe.calls) != 1:
            problems.append(f"проб LinkedIn: {len(probe.calls)} (нужна ровно одна)")
    return _verdict("1. первая анкета: HH + каналы + LinkedIn включены, сообщение и кнопки", problems,
                    "3 источника записаны в overrides, Хабр (вкл по умолчанию) не записан, 4 кнопки «Выключить», проба 1 раз")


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


def _role_callbacks(ctx):
    """Настоящий обработчик колбэков `core.settings_menu` на конфиге `ctx`: возвращает `call(data) -> [тексты ответов]`.

    Каталог ролей HH подменён заглушкой (иначе `catalogs.add_role` писал бы в `data/`); запись настроек идёт во
    временный overrides (путь подменён вызывающим)."""
    from unittest.mock import AsyncMock, Mock, patch

    from core import settings_menu
    from core.config import ResumeBinding

    ctx.app.cfg.resumes = [ResumeBinding(key="smk177", title="smk177", profile="smk177.yaml")]
    dp = NS(message=NS(register=Mock()), callback_query=NS(register=Mock()))
    full = NS(notifier=NS(dp=dp, owner_id=1), app=NS(cfg=ctx.app.cfg, profiles={}), log=Mock())

    def catalog():
        return (patch.object(settings_menu.catalogs, "add_role", Mock()),
                patch.object(settings_menu.catalogs, "all_hh_roles", lambda: {7: "role7"}))

    add_role, all_roles = catalog()
    with add_role, all_roles:
        asyncio.run(settings_menu.setup(full))
    handler = dp.callback_query.register.call_args.args[0]

    def call(data):
        cb = NS(data=f"set:{data}", answer=AsyncMock(), message=NS(answer=AsyncMock(), edit_text=AsyncMock()))
        add_role, all_roles = catalog()
        with add_role, all_roles:
            asyncio.run(handler(cb))
        return [c.args[0] for c in cb.message.answer.call_args_list]
    return call


def check_no_roles_then_first_role(install, tmp: Path):
    """3. Профиль без ролей HH → «Фон HH выключен…»; первая роль (/addrole или галочка) → «✅ Фон HH включён…» один раз."""
    from core import settings_menu

    note = "Фон HH включён"
    problems = []
    for index, (way, add, again) in enumerate((
            ("/addrole (pickroleb:)", "pickroleb:smk177:7", "pickroleb:smk177:7"),
            ("галочка (roleb:)", "roleb:smk177:7", "roleb:smk177:8"))):
        with _isolated_overrides(tmp / f"way{index}") as path:
            ctx = _fresh_ctx(install)
            ctx.app.cfg.hh.screen_enabled = True   # как в общем config.yaml: без ролей фон всё равно гасится
            msg, _ = _run_first(ctx, roles=())
            if ctx.app.cfg.hh.screen_enabled:
                problems.append(f"{way}: без ролей фон HH остался включён")
            if "Фон HH выключен" not in _text(msg) or "после этого фон включится сам" not in _text(msg):
                problems.append(f"{way}: нет текста «Фон HH выключен… включится сам»")
            if "hh" in _saved(path):
                problems.append(f"{way}: ключ hh записан в overrides (первая роль не сможет включить фон)")
            call = _role_callbacks(ctx)
            first = call(add)
            if not any(note in t for t in first) or not ctx.app.cfg.hh.screen_enabled:
                problems.append(f"{way}: первая роль не включила фон HH и не написала «✅ Фон HH включён…»")
            if _saved(path).get("hh", {}).get("screen_enabled") is not True:
                problems.append(f"{way}: включение не записано в overrides")
            if any(note in t for t in call(again)):
                problems.append(f"{way}: повторная роль снова написала «Фон HH включён»")
    with _isolated_overrides(tmp / "user_off") as path:   # владелец сам выключил HH → роль фон не трогает
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("hh:\n  screen_enabled: false\n", encoding="utf-8")
        ctx = _fresh_ctx(install)
        call = _role_callbacks(ctx)
        texts = call("pickroleb:smk177:7") + call("roleb:smk177:8")
        if any(note in t for t in texts) or ctx.app.cfg.hh.screen_enabled:
            problems.append("роль включила фон, который пользователь выключил сам")
    if not settings_menu.HH_ON_NOTE.startswith("✅ Фон HH включён"):
        problems.append("текст «✅ Фон HH включён…» изменился")
    return _verdict("3. без ролей HH → «выключен»; первая роль (/addrole, галочка) → «✅ включён», повтор молчит", problems,
                    "фон гасится без записи в overrides; настоящие колбэки pickroleb:/roleb: включают и пишут; "
                    "повтор и ручное «выкл» — не трогают")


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
    return _verdict("5. кнопки «Выключить» гасят свой источник и убирают свою кнопку", problems,
                    "каналы → HH → LinkedIn по очереди; соседи не тронуты; в overrides всё false; устаревшая кнопка отвечена")


def check_source_keys_in_config(install, tmp: Path):
    """6. Каждый ключ источника из `SOURCE_KEYS` существует в конфиге установки и это флаг (иначе автовключение упадёт)."""
    from core import sources_autoenable as sa

    problems = []
    checked = 0
    for source, keys in sa.SOURCE_KEYS.items():
        for key_path in keys:
            node, missing = install.cfg, None
            for part in key_path:
                if not hasattr(node, part):
                    missing = part
                    break
                node = getattr(node, part)
            checked += 1
            if missing is not None:
                problems.append(f"{sa.SOURCE_NAMES[source]}: нет ключа {'.'.join(key_path)} (обрыв на «{missing}»)")
            elif not isinstance(node, bool):
                problems.append(f"{sa.SOURCE_NAMES[source]}: {'.'.join(key_path)} не флаг ({type(node).__name__})")
    return _verdict("6. ключи источников есть в конфиге установки", problems, f"ключей проверено: {checked}, все — флаги")


def _settings_handler(ctx):
    """Настоящий обработчик колбэков `core.settings_menu` (+ фейковая БД: счётчики Хабра): `call(data) -> cb`."""
    from unittest.mock import AsyncMock, Mock

    from core import settings_menu

    dp = NS(message=NS(register=Mock()), callback_query=NS(register=Mock()))
    db = NS(habr_count=lambda status: 0)
    full = NS(notifier=NS(dp=dp, owner_id=1), app=NS(cfg=ctx.app.cfg, profiles={}), log=Mock(), db=db)
    asyncio.run(settings_menu.setup(full))
    handler = dp.callback_query.register.call_args.args[0]

    def call(data):
        cb = NS(data=f"set:{data}", answer=AsyncMock(), message=NS(answer=AsyncMock(), edit_text=AsyncMock()))
        asyncio.run(handler(cb))
        return cb
    return call


def check_habr_first_profile(install, tmp: Path):
    """7. Хабр (#186): по умолчанию вкл; первая анкета без ролей HH — Хабр всё равно в «🔌» с кнопкой; без `divisions` не падает."""
    from core.config import HabrCfg
    from part_habr.logic import division_matches, parse_list

    problems = []
    if HabrCfg().enabled is not True:
        problems.append("HabrCfg.enabled по умолчанию не True")
    with _isolated_overrides(tmp) as path:
        ctx = _fresh_ctx(install)
        ctx.app.cfg.habr.divisions = []
        msg, _ = _run_first(ctx, roles=())   # без ролей HH: Хабру роли не нужны
        if "set:srcoff:habr" not in _buttons(msg) or "Хабр Карьера включён" not in _text(msg):
            problems.append(f"нет Хабра в сообщении/кнопках: {_buttons(msg)}")
        if "подберу по твоим ролям" not in _text(msg):
            problems.append("текст не говорит про подбор специализаций по ролям")
        if not ctx.app.cfg.habr.enabled or "habr" in _saved(path):
            problems.append(f"Хабр не включён или записан в overrides, хотя включён по умолчанию: {_saved(path)}")
    vac = parse_list({"list": [{"id": 1, "title": "T", "divisions": [{"title": "Любая"}]}]}, "https://career.habr.com")[0]
    if not division_matches(vac, []):
        problems.append("пустой habr.divisions режет вакансии")
    return _verdict("7. Хабр: по умолчанию вкл, в «🔌 Что бот включил» без ролей HH и без divisions", problems,
                    "enabled=True по умолчанию; сообщение + кнопка «Выключить Хабр»; запись в overrides; пустые divisions фильтра не дают")


def check_habr_respects_user_off(install, tmp: Path):
    """8. Хабр, вручную выключенный в overrides, остаётся выкл (ни сообщение, ни кнопка его не включают)."""
    problems = []
    with _isolated_overrides(tmp) as path:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("habr:\n  enabled: false\n", encoding="utf-8")
        ctx = _fresh_ctx(install)
        ctx.app.cfg.habr.enabled = False   # так бот читает overrides при старте
        msg, _ = _run_first(ctx)
        if ctx.app.cfg.habr.enabled or _saved(path)["habr"]["enabled"] is not False:
            problems.append("Хабр включился поверх ручного «выкл»")
        if "set:srcoff:habr" in _buttons(msg) or "Хабр Карьера: ты уже настроил сам" not in _text(msg):
            problems.append("сообщение не отражает, что Хабр настроен пользователем")
    return _verdict("8. ручное «habr.enabled: false» уважается при первой анкете", problems,
                    "Хабр выкл, в overrides false, кнопки «Выключить Хабр» нет, строка «ты уже настроил сам»")


def check_habr_buttons(install, tmp: Path):
    """9. Хабр: кнопка «Выключить Хабр» из «🔌» и тумблер /panel → «🟪 Хабр» (настоящий обработчик) пишут overrides."""
    from unittest.mock import AsyncMock

    from core import settings_menu
    from core import sources_autoenable as sa

    problems = []
    with _isolated_overrides(tmp) as path:
        ctx = _fresh_ctx(install)
        msg, _ = _run_first(ctx)
        cb = NS(data=f"set:{sa.CB_OFF_PREFIX}{sa.HABR}",
                message=NS(reply_markup=msg.sent[0][1], edit_reply_markup=AsyncMock()), answer=AsyncMock())
        asyncio.run(settings_menu._source_off(ctx, cb, sa.HABR))
        if ctx.app.cfg.habr.enabled or _saved(path).get("habr", {}).get("enabled") is not False:
            problems.append("«Выключить Хабр» не выключил/не записал")
        call = _settings_handler(ctx)
        panel = [b.callback_data for row in settings_menu._panel_kb().inline_keyboard for b in row]
        if "set:p_habr" not in panel:
            problems.append("в /panel нет кнопки Хабра")
        shown = call("p_habr")
        if "Сбор: выкл" not in shown.message.edit_text.await_args.args[0]:
            problems.append("экран Хабра не показал «Сбор: выкл»")
        on = call("p_habr_toggle")
        if (not ctx.app.cfg.habr.enabled or _saved(path)["habr"]["enabled"] is not True
                or "Сбор: вкл" not in on.message.edit_text.await_args.args[0]):
            problems.append("тумблер не включил Хабр / не записал")
        call("p_habr_toggle")
        if ctx.app.cfg.habr.enabled or _saved(path)["habr"]["enabled"] is not False:
            problems.append("тумблер не выключил Хабр обратно")
    return _verdict("9. Хабр: «Выключить Хабр» и тумблер в /panel пишут overrides и применяются без рестарта", problems,
                    "кнопка из «🔌» → выкл; /panel → «🟪 Хабр» → вкл → выкл; overrides сходятся с живым конфигом")


def check_habr_waits_for_profile(install, tmp: Path):
    """10. Фон Хабра (включён по умолчанию) до первого полного профиля не стартует — цикл откладывается («ждёт профиль»)."""
    from unittest.mock import Mock

    from core.background import start_background_loop

    ctx = NS(background_ready=False, background_status={}, log=Mock())
    task = start_background_loop(ctx, "habr", lambda: None)
    problems = []
    if (task is not None or ctx.background_status.get("habr", {}).get("state") != "ждёт профиль"
            or "habr" not in ctx.background_deferred):
        problems.append(f"цикл не отложен: {ctx.background_status}")
    return _verdict("10. фон Хабра ждёт первый полный профиль", problems,
                    "start_background_loop при background_ready=False → отложен, статус «ждёт профиль»")


CHECKS = (
    ("1 всё включено", check_all_on),
    ("2 LinkedIn недоступен", check_linkedin_unavailable),
    ("3 без ролей → первая роль", check_no_roles_then_first_role),
    ("4 не первая анкета", check_not_first_profile),
    ("5 кнопки «Выключить»", check_off_buttons),
    ("6 ключи источников", check_source_keys_in_config),
    ("7 Хабр: первая анкета", check_habr_first_profile),
    ("8 Хабр: ручное «выкл»", check_habr_respects_user_off),
    ("9 Хабр: кнопки", check_habr_buttons),
    ("10 Хабр: ждёт профиль", check_habr_waits_for_profile),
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
