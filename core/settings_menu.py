"""Меню настроек бота (/settings) — inline-кнопки для правки параметров без YAML.

Изменения применяются к живому ctx.app.cfg сразу (где возможно) и пишутся в
data/overrides.yaml (переживают перезапуск, мёржатся поверх config.yaml в load_app).

Callback-данные с префиксом "set:". HITL-примитив confirm (префикс "jb:") не трогаем.
"""
from __future__ import annotations

from aiogram import F
from aiogram.filters import Command
from aiogram.types import (
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
)

from core import catalogs
from core.config import set_override
from core.context import AppContext

# Роли/страны — из динамического каталога (дефолты + добавленные через /addrole /addarea).
THRESHOLDS = [0, 25, 40, 50, 70]
PROVIDERS = ["deepseek", "ollama"]   # gemini не в цикле (лимит 20/день)

_HEADER = "⚙️ Настройки Jobbot\n(изменения сохраняются; LLM-провайдер — после перезапуска)"


def _btn(text: str, data: str) -> InlineKeyboardButton:
    return InlineKeyboardButton(text=text, callback_data=f"set:{data}")


async def _edit_or_send(cb: CallbackQuery, text: str, kb: InlineKeyboardMarkup) -> None:
    """Показать экран: правим текущее сообщение, а если не вышло (старое/без текста) — шлём новое."""
    try:
        await cb.message.edit_text(text, reply_markup=kb)
    except Exception:
        await cb.message.answer(text, reply_markup=kb)


def _area_list(cfg) -> list[int]:
    a = cfg.hh.search.area
    if a is None:
        return []
    return list(a) if isinstance(a, list) else [a]


def _main_kb(ctx: AppContext) -> InlineKeyboardMarkup:
    c = ctx.app.cfg
    remote = (c.hh.search.schedule == "remote")
    rows = [
        [_btn(f"🎯 Порог мэтча HH: {c.hh.min_match_score}%", "thr_menu")],
        [_btn(f"🎯 Порог мэтча TG-вакансий: {c.tg_monitor.min_match_score}%", "tg_vac_thr_menu")],
        [_btn(f"🖥 Формат: {'только remote' if remote else 'любой'}", "fmt")],
        [_btn(f"📨 Лимит HH/день: {c.hh.daily_limit}", "lim_menu")],
        [_btn(f"🔎 Скрининг HH (фон): {'вкл ✅' if c.hh.screen_enabled else 'выкл'}", "screen")],
        [_btn(f"🤖 Автопилот HH: {'вкл ✅' if c.general.autopilot.hh else 'выкл'}", "auto_hh")],
        [_btn(f"🤖 Автопилот TG-аутрич: {'вкл ✅' if c.general.autopilot.tg_outreach else 'выкл'}", "auto_tgout")],
        [_btn(f"🎯 Порог автопилота TG: {c.tg_outreach.autopilot_min_match}%", "tg_thr_menu")],
        [_btn(f"👔 Роли HH ({len(c.hh.search.professional_role)})", "roles")],
        [_btn(f"🌍 Страны ({len(_area_list(c))})", "areas")],
        [_btn(f"🧠 LLM: {c.models.provider}", "llm")],
        [_btn("✖️ Закрыть", "close")],
    ]
    return InlineKeyboardMarkup(inline_keyboard=rows)


def _preset_thr_kb(cur, prefix, presets, back='menu') -> InlineKeyboardMarkup:
    row = [_btn(f"{'• ' if t == cur else ''}{t}%", f"{prefix}:{t}") for t in presets]
    return InlineKeyboardMarkup(inline_keyboard=[row, [_btn("⬅ Назад", back)]])


def _thr_kb(ctx: AppContext) -> InlineKeyboardMarkup:
    return _preset_thr_kb(ctx.app.cfg.hh.min_match_score, "thr", THRESHOLDS)


def _tg_thr_kb(ctx: AppContext) -> InlineKeyboardMarkup:
    return _preset_thr_kb(ctx.app.cfg.tg_outreach.autopilot_min_match,
                          "tg_thr", [0, 50, 70, 80, 90, 100])


def _tg_vac_thr_kb(ctx: AppContext) -> InlineKeyboardMarkup:
    return _preset_thr_kb(ctx.app.cfg.tg_monitor.min_match_score, "tg_vac_thr", THRESHOLDS)


def _lim_kb(ctx: AppContext) -> InlineKeyboardMarkup:
    n = ctx.app.cfg.hh.daily_limit
    return InlineKeyboardMarkup(inline_keyboard=[
        [_btn("➖", "lim:dec"), _btn(f"{n} / день", "noop"), _btn("➕", "lim:inc")],
        [_btn("⬅ Назад", "menu")],
    ])


def _checkbox_kb(items: dict[int, str], selected: list[int], prefix: str,
                 add_cb: str | None = None) -> InlineKeyboardMarkup:
    rows = [[_btn(f"{'✅' if i in selected else '⬜'} {name}", f"{prefix}:{i}")]
            for i, name in items.items()]
    if add_cb:
        rows.append([_btn("➕ Добавить…", add_cb)])
    rows.append([_btn("⬅ Назад", "menu")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def _panel_kb() -> InlineKeyboardMarkup:
    """Верхний уровень — по платформам (масштабируемо: новые кнопки идут в свой раздел)."""
    return InlineKeyboardMarkup(inline_keyboard=[
        [_btn("📊 Статус", "do_status"), _btn("📈 Метрики", "do_metrics")],
        [_btn("🩺 Диагностика", "do_health")],
        [_btn("📱 Telegram ▸", "p_tg"), _btn("💼 HH ▸", "p_hh")],
        [_btn("🔗 LinkedIn ▸", "p_li")],
        [_btn("⏸ Стоп", "do_stop"), _btn("▶️ Возобновить", "do_resume")],
        [_btn("⚙️ Настройки ▸", "open"), _btn("🏓 Ping", "do_ping")],
        [_btn("❓ Команды", "do_help"), _btn("✖️ Закрыть", "close")],
    ])


def _tg_view(ctx: AppContext) -> tuple[str, InlineKeyboardMarkup]:
    """Раздел «Каналы» (Discovery): шапка-статус + кнопки. Счётчики считаем ОДИН раз."""
    c = ctx.app.cfg
    pool = len(c.tg_monitor.channels)
    cand = ctx.db.count_candidates("candidate")
    added = ctx.db.count_candidates("added")
    review = ctx.db.count_candidates_by_tier("review")
    header = (f"📱 Telegram — каналы\n"
              f"Пул: {pool} · кандидаты: {cand} · добавлено ботом: {added} · на ревью: {review}")
    auto = c.discovery.auto_enabled
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [_btn(f"🔗 Авто-поиск каналов (фон): {'вкл ✅' if auto else 'выкл'}", "p_autodisc")],
        [_btn("🔎 Просветить кандидатов", "do_channels")],
        [_btn("🧲 Собрать похожие", "do_similar")],
        [_btn(f"🗂 На ревью ({review})", "do_review")],
        [_btn("❓ Как работает", "do_tg_help")],
        [_btn("⬅ В панель", "panel")],
    ])
    return header, kb


_TG_HELP = (
    "📱 Как работает авторасширение каналов (Discovery v2)\n\n"
    "• Снежный ком: из постов, что и так читаем, собираем упомянутые/форварднутые каналы "
    "и «похожие» (рекомендации Telegram) — в кандидаты.\n"
    "• Скрининг кандидата: тянем последние посты, считаем ценность-за-хит = релевантные "
    "HR-вакансии + домен-фит (крипто/финтех/HFT = плюс) + размер.\n"
    "• Два тира: «точно годный» бот добавляет сам (по одному, с паузами — анти-флуд); "
    "«на грани» → в /review (добавляешь кнопкой); слабые — мимо.\n"
    "• Добавил канал → собираем похожие уже от него (сеть растёт).\n\n"
    "🔗 Авто-поиск (фон) — делает это непрерывно и тихо. Выкл — только по кнопкам "
    "(🔎 Просветить / 🧲 Похожие)."
)


def _hh_kb(ctx: AppContext) -> InlineKeyboardMarkup:
    on = ctx.app.cfg.hh.screen_enabled
    nanny = ctx.app.cfg.hh.nanny_enabled
    return InlineKeyboardMarkup(inline_keyboard=[
        [_btn("🧪 Тест (dry-run)", "do_hhtest"), _btn("🟥 Реальный прогон", "do_hhreal")],
        [_btn(f"🔎 Скрининг (фон): {'вкл ✅' if on else 'выкл'}", "p_screen")],
        [_btn(f"🧷 Няня-статусы (фон): {'вкл ✅' if nanny else 'выкл'}", "p_nanny")],
        [_btn("🧷 Проверить отклики сейчас", "do_nanny")],
        [_btn("⬅ В панель", "panel")],
    ])


_PANEL_HEADER = "🎛 Панель управления Jobbot"


async def setup(ctx: AppContext) -> None:
    dp = ctx.notifier.dp
    owner = ctx.notifier.owner_id

    async def on_panel(msg: Message) -> None:
        await msg.answer(_PANEL_HEADER, reply_markup=_panel_kb())

    async def on_settings(msg: Message) -> None:
        await msg.answer(_HEADER, reply_markup=_main_kb(ctx))

    async def on_cb(cb: CallbackQuery) -> None:
        data = cb.data[len("set:"):]
        c = ctx.app.cfg
        toast = "ok"
        kb: InlineKeyboardMarkup | None = None

        if data == "noop":
            await cb.answer()
            return
        if data == "open":                      # из /help — открыть меню настроек
            await cb.message.answer(_HEADER, reply_markup=_main_kb(ctx))
            await cb.answer()
            return
        if data == "do_status":                 # из /help — показать статус
            from core.diagnostics import _status_text
            await cb.message.answer(_status_text(ctx))
            await cb.answer("Статус")
            return
        if data == "do_health":
            await cb.answer("Проверяю локальное состояние")
            from core.health import health_report
            await ctx.notifier.send(await health_report(ctx))
            return
        if data == "do_hhtest":                 # из /help — запустить HH-тест
            import asyncio

            from part_hh.runner import run_hh_cycle
            await cb.message.answer("HH: тестовый прогон (dry-run)…")
            asyncio.create_task(run_hh_cycle(ctx, dry_run=True, max_apply=1, preview=True))
            await cb.answer("Запускаю HH-тест")
            return
        if data == "panel":
            await _edit_or_send(cb, _PANEL_HEADER, _panel_kb())
            await cb.answer()
            return
        if data == "p_hh":
            await _edit_or_send(cb, "🟥 HH — действия", _hh_kb(ctx))
            await cb.answer()
            return
        if data == "p_tg":
            header, kb = _tg_view(ctx)
            await _edit_or_send(cb, header, kb)
            await cb.answer()
            return
        if data == "p_li":
            await cb.answer("🔗 LinkedIn — скоро (заглушка)", show_alert=True)
            return
        if data == "p_autodisc":
            c.discovery.auto_enabled = not c.discovery.auto_enabled
            set_override(["discovery", "auto_enabled"], c.discovery.auto_enabled)
            header, kb = _tg_view(ctx)   # обновляем и шапку (статус), и кнопки
            await _edit_or_send(cb, header, kb)
            await cb.answer("Авто-поиск " + ("вкл" if c.discovery.auto_enabled else "выкл"))
            return
        if data == "do_similar":
            import asyncio

            from core.diagnostics import _run_similar
            await cb.message.answer("🧲 Собираю «похожие каналы» Telegram из текущих…")
            asyncio.create_task(_run_similar(ctx))
            await cb.answer()
            return
        if data == "do_review":
            import asyncio

            from core.diagnostics import _run_review
            asyncio.create_task(_run_review(ctx))
            await cb.answer("Открываю ревью")
            return
        if data == "do_tg_help":
            await cb.message.answer(_TG_HELP)
            await cb.answer()
            return
        if data == "p_screen":
            c.hh.screen_enabled = not c.hh.screen_enabled
            set_override(["hh", "screen_enabled"], c.hh.screen_enabled)
            try:
                await cb.message.edit_reply_markup(reply_markup=_hh_kb(ctx))
            except Exception:
                pass
            await cb.answer("Скрининг " + ("вкл" if c.hh.screen_enabled else "выкл"))
            return
        if data == "p_nanny":
            c.hh.nanny_enabled = not c.hh.nanny_enabled
            set_override(["hh", "nanny_enabled"], c.hh.nanny_enabled)
            try:
                await cb.message.edit_reply_markup(reply_markup=_hh_kb(ctx))
            except Exception:
                pass
            await cb.answer("Няня " + ("вкл" if c.hh.nanny_enabled else "выкл"))
            return
        if data == "do_nanny":
            import asyncio

            from part_hh.nanny import run_nanny
            await cb.message.answer("🧷 HH-няня: читаю страницу откликов HH…")
            asyncio.create_task(run_nanny(ctx, announce=True))
            await cb.answer()
            return
        if data == "do_stop":
            if ctx.do_stop:
                await ctx.do_stop()
            await cb.answer("Останавливаю")
            return
        if data == "do_resume":
            if ctx.do_resume:
                await ctx.do_resume()
            await cb.answer("Возобновляю")
            return
        if data == "do_hhreal":
            import asyncio

            from part_hh.runner import run_hh_cycle
            await cb.message.answer("🟥 HH: реальный прогон — отклики по подтверждению.")
            asyncio.create_task(run_hh_cycle(ctx, dry_run=False))
            await cb.answer("Запускаю HH")
            return
        if data == "do_metrics":
            from core.metrics import render_metrics
            await cb.message.answer(render_metrics(ctx))
            await cb.answer("Метрики")
            return
        if data == "do_channels":
            import asyncio

            from core.diagnostics import _run_new_channels
            await cb.message.answer("🔎 Просвечиваю новых кандидатов-каналов…")
            asyncio.create_task(_run_new_channels(ctx))
            await cb.answer()
            return
        if data == "do_ping":
            await cb.message.answer("pong ✅ на связи")
            await cb.answer()
            return
        if data == "do_help":
            from core.diagnostics import _HELP
            await cb.message.answer(_HELP)
            await cb.answer()
            return
        if data == "add_role":
            await cb.message.answer("Чтобы добавить роль, пришли: /addrole <слово>\n"
                                    "напр. /addrole подбор  ·  /addrole аналитик")
            await cb.answer()
            return
        if data == "add_area":
            await cb.message.answer("Чтобы добавить страну/регион, пришли: /addarea <слово>\n"
                                    "напр. /addarea грузия  ·  /addarea кипр")
            await cb.answer()
            return
        if data.startswith("pickrole:"):
            rid = int(data.split(":")[1])
            name = catalogs.all_hh_roles().get(rid, f"роль {rid}")
            catalogs.add_role(rid, name)
            lst = list(c.hh.search.professional_role)
            if rid not in lst:
                lst.append(rid)
            c.hh.search.professional_role = lst
            set_override(["hh", "search", "professional_role"], lst)
            try:
                await cb.message.edit_text(f"✅ Роль добавлена в пул и включена: {name}")
            except Exception:
                pass
            await cb.answer("Добавлено")
            return
        if data.startswith("pickarea:"):
            aid = int(data.split(":")[1])
            name = catalogs.all_hh_areas().get(aid, f"регион {aid}")
            catalogs.add_area(aid, name)
            lst = _area_list(c)
            if aid not in lst:
                lst.append(aid)
            c.hh.search.area = lst
            set_override(["hh", "search", "area"], lst)
            try:
                await cb.message.edit_text(f"✅ Страна/регион добавлен в пул и включён: {name}")
            except Exception:
                pass
            await cb.answer("Добавлено")
            return
        if data == "close":
            try:
                await cb.message.edit_text("Меню закрыто. /settings — открыть снова.")
            except Exception:
                pass
            await cb.answer()
            return
        if data == "menu":
            kb = _main_kb(ctx)
        elif data == "thr_menu":
            kb = _thr_kb(ctx)
        elif data.startswith("thr:"):
            v = int(data.split(":")[1])
            c.hh.min_match_score = v
            set_override(["hh", "min_match_score"], v)
            toast = f"Порог: {v}%"
            kb = _thr_kb(ctx)
        elif data == "tg_vac_thr_menu":
            kb = _tg_vac_thr_kb(ctx)
        elif data.startswith("tg_vac_thr:"):
            v = int(data.split(":")[1])
            if v not in THRESHOLDS:
                await cb.answer("Некорректный порог")
                return
            c.tg_monitor.min_match_score = v
            set_override(["tg_monitor", "min_match_score"], v)
            toast = f"Порог TG-вакансий: {v}%"
            kb = _tg_vac_thr_kb(ctx)
        elif data == "tg_thr_menu":
            kb = _tg_thr_kb(ctx)
        elif data.startswith("tg_thr:"):
            v = int(data.split(":")[1])
            if v not in (0, 50, 70, 80, 90, 100):
                await cb.answer("Некорректный порог")
                return
            c.tg_outreach.autopilot_min_match = v
            set_override(["tg_outreach", "autopilot_min_match"], v)
            toast = f"Порог TG: {v}%"
            kb = _tg_thr_kb(ctx)
        elif data == "auto_tgout":
            c.general.autopilot.tg_outreach = not c.general.autopilot.tg_outreach
            set_override(["general", "autopilot", "tg_outreach"], c.general.autopilot.tg_outreach)
            toast = f"Автопилот TG: {'вкл' if c.general.autopilot.tg_outreach else 'выкл'}"
            kb = _main_kb(ctx)
        elif data == "fmt":
            remote = c.hh.search.schedule == "remote"
            c.hh.search.schedule = None if remote else "remote"
            set_override(["hh", "search", "schedule"], c.hh.search.schedule)
            toast = "Формат: любой" if remote else "Формат: только remote"
            kb = _main_kb(ctx)
        elif data == "lim_menu":
            kb = _lim_kb(ctx)
        elif data in ("lim:inc", "lim:dec"):
            n = c.hh.daily_limit + (1 if data.endswith("inc") else -1)
            c.hh.daily_limit = max(1, min(50, n))
            set_override(["hh", "daily_limit"], c.hh.daily_limit)
            toast = f"Лимит: {c.hh.daily_limit}/день"
            kb = _lim_kb(ctx)
        elif data == "auto_hh":
            c.general.autopilot.hh = not c.general.autopilot.hh
            set_override(["general", "autopilot", "hh"], c.general.autopilot.hh)
            toast = f"Автопилот HH: {'вкл' if c.general.autopilot.hh else 'выкл'}"
            kb = _main_kb(ctx)
        elif data == "screen":
            c.hh.screen_enabled = not c.hh.screen_enabled
            set_override(["hh", "screen_enabled"], c.hh.screen_enabled)
            toast = (f"Скрининг: вкл (батч {c.hh.screen_batch}/пауза {c.hh.screen_pause_min}м)"
                     if c.hh.screen_enabled else "Скрининг выкл")
            kb = _main_kb(ctx)
        elif data == "roles":
            kb = _checkbox_kb(catalogs.roles(), c.hh.search.professional_role, "role", "add_role")
        elif data.startswith("role:"):
            rid = int(data.split(":")[1])
            lst = list(c.hh.search.professional_role)
            lst.remove(rid) if rid in lst else lst.append(rid)
            c.hh.search.professional_role = lst
            set_override(["hh", "search", "professional_role"], lst)
            toast = f"Ролей выбрано: {len(lst)}"
            kb = _checkbox_kb(catalogs.roles(), lst, "role", "add_role")
        elif data == "areas":
            kb = _checkbox_kb(catalogs.areas(), _area_list(c), "area", "add_area")
        elif data.startswith("area:"):
            aid = int(data.split(":")[1])
            lst = _area_list(c)
            lst.remove(aid) if aid in lst else lst.append(aid)
            c.hh.search.area = lst
            set_override(["hh", "search", "area"], lst)
            toast = f"Стран выбрано: {len(lst)}"
            kb = _checkbox_kb(catalogs.areas(), lst, "area", "add_area")
        elif data == "llm":
            cur = c.models.provider
            nxt = PROVIDERS[(PROVIDERS.index(cur) + 1) % len(PROVIDERS)] \
                if cur in PROVIDERS else PROVIDERS[0]
            c.models.provider = nxt
            set_override(["models", "provider"], nxt)
            toast = f"LLM: {nxt} — применится после перезапуска"
            kb = _main_kb(ctx)
        else:
            await cb.answer()
            return

        if kb is not None:
            try:
                await cb.message.edit_reply_markup(reply_markup=kb)
            except Exception:
                pass
        await cb.answer(toast, show_alert=False)

    async def on_addrole(msg: Message) -> None:
        q = (msg.text or "").split(maxsplit=1)
        if len(q) < 2:
            await msg.answer("Формат: /addrole <слово>, напр. /addrole обучение")
            return
        try:
            hits = catalogs.search_roles(q[1])
        except Exception:
            await msg.answer("Не удалось получить справочник ролей HH (сеть?). Позже.")
            return
        if not hits:
            await msg.answer(
                "Ничего не нашёл. Справочник ролей HH — на РУССКОМ, ищи русским словом (по части слова): "
                "/addrole персонал · /addrole подбор · /addrole аналитик · /addrole продаж.\n"
                "Talent Acquisition / HRBP / Sourcer в HH отдельной роли НЕ имеют — это "
                "«Рекрутер/подбор» и «Менеджер по персоналу», они у тебя уже включены.")
            return
        kb = InlineKeyboardMarkup(inline_keyboard=[
            [_btn(f"➕ {name}", f"pickrole:{i}")] for i, name in hits.items()])
        await msg.answer(f"Роли по «{q[1]}» — выбери, что добавить:", reply_markup=kb)

    async def on_addarea(msg: Message) -> None:
        q = (msg.text or "").split(maxsplit=1)
        if len(q) < 2:
            await msg.answer("Формат: /addarea <слово>, напр. /addarea грузия")
            return
        try:
            hits = catalogs.search_areas(q[1])
        except Exception:
            await msg.answer("Не удалось получить справочник регионов HH (сеть?). Позже.")
            return
        if not hits:
            await msg.answer("Ничего не нашёл.")
            return
        kb = InlineKeyboardMarkup(inline_keyboard=[
            [_btn(f"➕ {name}", f"pickarea:{i}")] for i, name in hits.items()])
        await msg.answer(f"Регионы по «{q[1]}» — выбери:", reply_markup=kb)

    async def on_autodiscover(msg: Message) -> None:
        c = ctx.app.cfg
        c.discovery.auto_enabled = not c.discovery.auto_enabled
        set_override(["discovery", "auto_enabled"], c.discovery.auto_enabled)
        if c.discovery.auto_enabled:
            lim = f"до {c.discovery.auto_daily_cap}/день, " if c.discovery.auto_daily_cap else ""
            await msg.answer(
                f"🔗 Авто-поиск каналов ВКЛючён: тихо чекаю похожие/кандидатов и сам "
                f"добавляю годные (раз в {c.discovery.auto_interval_min} мин, {lim}"
                f"анти-флуд: авто-пауза на FloodWait). Без аппрувов.")
        else:
            await msg.answer("🔗 Авто-поиск каналов ВЫКЛючен. /new_channels — ручной режим.")

    dp.message.register(on_settings, Command("settings"))
    dp.message.register(on_panel, Command("panel"))
    dp.message.register(on_panel, Command("menu"))
    dp.message.register(on_addrole, Command("addrole"))
    dp.message.register(on_addarea, Command("addarea"))
    dp.message.register(on_autodiscover, Command("autodiscover"))
    dp.callback_query.register(on_cb, F.data.startswith("set:"), F.from_user.id == owner)
    ctx.log.info("[settings] меню /settings + /addrole /addarea зарегистрированы")
