"""Меню настроек бота (/settings) — inline-кнопки для правки параметров без YAML.

Изменения применяются к живому ctx.app.cfg сразу (где возможно) и пишутся в
data/overrides.yaml (переживают перезапуск, мёржатся поверх config.yaml в load_app).

Callback-данные с префиксом "set:". HITL-примитив confirm (префикс "jb:") не трогаем.
"""
from __future__ import annotations

import logging

from aiogram import F
from aiogram.filters import Command
from aiogram.types import (
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
)

from core import catalogs, sources_autoenable
from core.config import read_overrides, set_override
from core.context import AppContext
from core.scoring import effective_roles, set_binding_field, threshold_for_key

# Роли — из динамического каталога.
THRESHOLDS = [0, 25, 40, 50, 70]
PROVIDERS = ["deepseek", "ollama"]   # gemini не в цикле (лимит 20/день)
_role_add_target: str | None = None
_bg_tasks: set = set()

# Путь к выбору профиля для ролей (подсказка в /addrole и справке); кнопки — в _panel_kb и _main_kb
_ROLES_COARSE_HINT = "У HH роли укрупнённые: ищи общим словом"
ROLES_PATH_HINT = "/panel → ⚙️ Настройки → 👔 Роли → профиль"

_HEADER = "⚙️ Настройки Jobbot\n(изменения сохраняются; LLM-провайдер — после перезапуска)"


def _btn(text: str, data: str) -> InlineKeyboardButton:
    return InlineKeyboardButton(text=text, callback_data=f"set:{data}")


HH_ON_NOTE = "✅ Фон HH включён — начну искать вакансии по этой роли."


def _hh_on_first_role(ctx: AppContext) -> bool:
    """#177 (2а, 1а): первая добавленная роль (/addrole или галочка в «Ролях») — включить фон HH, если пользователь
    сам его не трогал. True — включили. Единая точка для `pickroleb:` и `roleb:`."""
    try:
        if not sources_autoenable.should_enable_hh_on_role(read_overrides(), ctx.app.cfg):
            return False
    except Exception:
        logging.getLogger(__name__).warning("Could not read the overrides for the HH auto-enable", exc_info=True)
        return False
    return sources_autoenable.set_source(ctx.app.cfg, sources_autoenable.HH, True, set_override)


async def _source_off(ctx: AppContext, cb: CallbackQuery, source: str) -> None:
    """Кнопка «Выключить <источник>» из сообщения после первой анкеты (#177): явное выключение, не переключатель."""
    keys = sources_autoenable.SOURCE_KEYS.get(source)
    if keys is None:
        await cb.answer("Кнопка устарела")
        return
    if not sources_autoenable.set_source(ctx.app.cfg, source, False, set_override):
        await cb.answer("Не удалось сохранить настройку; проверь лог", show_alert=True)
        return
    try:
        rows = [row for row in cb.message.reply_markup.inline_keyboard
                if all(button.callback_data != cb.data for button in row)]
        await cb.message.edit_reply_markup(
            reply_markup=InlineKeyboardMarkup(inline_keyboard=rows) if rows else None)
    except Exception:
        logging.getLogger(__name__).warning("Could not drop the source button", exc_info=True)
    await cb.answer(f"{sources_autoenable.SOURCE_NAMES[source]}: выключено")


async def _edit_or_send(cb: CallbackQuery, text: str, kb: InlineKeyboardMarkup) -> None:
    """Показать экран: правим текущее сообщение, а если не вышло (старое/без текста) — шлём новое."""
    try:
        await cb.message.edit_text(text, reply_markup=kb)
    except Exception:
        await cb.message.answer(text, reply_markup=kb)


def _main_kb(ctx: AppContext) -> InlineKeyboardMarkup:
    c = ctx.app.cfg
    rows = [
        [_btn("👥 Профили", "prof")],
        [_btn("👔 Роли", "roles")],
        [_btn("📄 Настройка по CV", "do_onboard")],
        [_btn("📌 Отложенные", "do_deferred")],
        [_btn("⏳ Пропущенное", "do_noreact")],
        [_btn(f"🧠 LLM: {c.models.provider}", "llm")],
        [_btn("✖️ Закрыть", "close")],
    ]
    return InlineKeyboardMarkup(inline_keyboard=rows)


def _preset_thr_kb(cur, prefix, presets, back='menu') -> InlineKeyboardMarkup:
    row = [_btn(f"{'• ' if t == cur else ''}{t}%", f"{prefix}:{t}") for t in presets]
    return InlineKeyboardMarkup(inline_keyboard=[row, [_btn("⬅ Назад", back)]])


def _thr_kb(ctx: AppContext) -> InlineKeyboardMarkup:
    return _preset_thr_kb(ctx.app.cfg.hh.min_match_score, "thr", THRESHOLDS, "p_hh_set")


def _tg_thr_kb(ctx: AppContext) -> InlineKeyboardMarkup:
    return _preset_thr_kb(ctx.app.cfg.tg_outreach.autopilot_min_match,
                          "tg_thr", [0, 50, 70, 80, 90, 100], "p_tg_set")


def _tg_vac_thr_kb(ctx: AppContext) -> InlineKeyboardMarkup:
    return _preset_thr_kb(ctx.app.cfg.tg_monitor.min_match_score, "tg_vac_thr", THRESHOLDS, "p_tg_set")


def _lim_kb(ctx: AppContext, back='p_hh_set') -> InlineKeyboardMarkup:
    n = ctx.app.cfg.hh.daily_limit
    return InlineKeyboardMarkup(inline_keyboard=[
        [_btn("➖", "lim:dec"), _btn(f"{n} / день", "noop"), _btn("➕", "lim:inc")],
        [_btn("⬅ Назад", back)],
    ])


def _checkbox_kb(items: dict[int, str], selected: list[int], prefix: str,
                 add_cb: str | None = None) -> InlineKeyboardMarkup:
    rows = [[_btn(f"{'✅' if i in selected else '⬜'} {name}", f"{prefix}:{i}")]
            for i, name in items.items()]
    if add_cb:
        rows.append([_btn("➕ Добавить…", add_cb)])
    rows.append([_btn("⬅ Назад", "menu")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def _role_items(selected: list[int]) -> dict[int, str]:
    items = catalogs.added_roles()
    extra = [rid for rid in selected if rid not in items]
    if extra:
        items = {**items, **{rid: _role_name(rid) for rid in extra}}
    return items


def _role_name(rid: int) -> str:
    try:
        return catalogs.all_hh_roles().get(rid, f"роль {rid}")
    except Exception:
        logging.getLogger(__name__).warning("HH role catalog lookup failed", exc_info=True)
        return f"роль {rid}"


def _binding_roles_kb(binding, cfg):
    selected = effective_roles(binding)
    kb = _checkbox_kb(_role_items(selected), selected,
                      f"roleb:{binding.key}", f"addbp:{binding.key}")
    kb.inline_keyboard[-1:] = [
        [_btn(f"🎯 Порог: {threshold_for_key(cfg.hh, cfg.resumes, binding.key)}%", f"thrp:{binding.key}")],
        [_btn("⬅ Назад", "roles")],
    ]
    return kb


def _binding_picker_kb(cfg):
    rows = [[_btn(f"{b.title} ({len(effective_roles(b))})", f"rolesp:{b.key}")]
            for b in cfg.resumes]
    return InlineKeyboardMarkup(inline_keyboard=[*rows, [_btn("⬅ Назад", "menu")]])


def _add_binding_role(resumes, key, rid):
    binding = next((b for b in resumes if b.key == key), None)
    if binding is None:
        return None
    roles = effective_roles(binding)
    if rid not in roles:
        roles.append(rid)
    return set_binding_field(resumes, key, "professional_role", roles)


def _panel_kb() -> InlineKeyboardMarkup:
    """Верхний уровень — по платформам (масштабируемо: новые кнопки идут в свой раздел)."""
    return InlineKeyboardMarkup(inline_keyboard=[
        [_btn("📊 Статус", "do_status"), _btn("📈 Метрики", "do_metrics"),
         _btn("📊 Сводка", "do_summary")],
        [_btn("🩺 Диагностика", "do_health")],
        [_btn("📱 Telegram ▸", "p_tg"), _btn("💼 HH ▸", "p_hh")],
        [_btn("🔗 LinkedIn ▸", "p_li"), _btn("🟪 Хабр ▸", "p_habr")],
        [_btn("🌍 Фиды удалёнки ▸", "p_ats")],
        [_btn("⏸ Стоп", "do_stop"), _btn("▶️ Возобновить", "do_resume")],
        [_btn("⚙️ Настройки ▸", "open"), _btn("🏓 Ping", "do_ping")],
        [_btn("❓ Команды", "do_help"), _btn("✖️ Закрыть", "close")],
    ])


def _linkedin_view(ctx: AppContext) -> tuple[str, InlineKeyboardMarkup]:
    from part_linkedin.runner import backoff_time

    enabled = ctx.app.cfg.linkedin.enabled
    state = 'вкл ✅' if enabled else 'выкл'
    lines = ['🔗 LinkedIn (гость, только чтение)', f'Сбор: {state}']
    until = backoff_time(ctx)
    if until:
        lines.append(f'Пауза после ограничения до {until}')
    lines.append(
        f"Ожидают: {ctx.db.linkedin_count('pending')} · "
        f"Подошли: {ctx.db.linkedin_count('matched')} · "
        f"Отложены: {len(ctx.db.linkedin_deferred())}"
    )
    keyboard = InlineKeyboardMarkup(inline_keyboard=[
        [_btn(f'📥 Сбор (фон): {state}', 'p_li_toggle')],
        [_btn('▶️ Запустить проход сейчас', 'do_li_run')],
        [_btn('⬅ Назад', 'panel')],
    ])
    return '\n'.join(lines), keyboard


def _habr_count(ctx: AppContext, status: str):
    """Счётчик Хабра для экрана; сбой БД — WARN и «?», экран и тумблер всё равно отвечают."""
    try:
        return ctx.db.habr_count(status)
    except Exception:
        logging.getLogger(__name__).warning("Could not count Habr vacancies (%s)", status, exc_info=True)
        return "?"


def _ats_view(ctx: AppContext) -> tuple[str, InlineKeyboardMarkup]:
    state = 'вкл ✅' if ctx.app.cfg.ats.enabled else 'выкл'
    def count(status):
        try:
            return ctx.db.ats_count(status)
        except Exception:
            logging.getLogger(__name__).warning('Could not count ATS vacancies (%s)', status, exc_info=True)
            return '—'
    counts = [count(status) for status in ('pending', 'matched', 'deferred')]
    text = (f'🌍 Фиды удалёнки\nСбор: {state}\n'
            f'Ожидают: {counts[0]} · Подошли: {counts[1]} · Отложены: {counts[2]}\n'
            'Источники: Himalayas, Jobicy')
    keyboard = InlineKeyboardMarkup(inline_keyboard=[
        [_btn(f'📥 Сбор (фон): {state}', 'p_ats_toggle')], [_btn('⬅ Назад', 'panel')],
    ])
    return text, keyboard


def _habr_view(ctx: AppContext) -> tuple[str, InlineKeyboardMarkup]:
    """Раздел «Хабр Карьера» (#186): статус и тумблер фонового сбора (по умолчанию вкл)."""
    from part_habr.divisions import cached_divisions

    habr = ctx.app.cfg.habr
    state = 'вкл ✅' if habr.enabled else 'выкл'
    lines = ['🟪 Хабр Карьера (открытый поиск, отклик — вручную)', f'Сбор: {state}']
    picked = [] if habr.divisions else cached_divisions(ctx)
    if habr.divisions:
        lines.append(f'Специализации (заданы тобой): {", ".join(habr.divisions)}')
    elif picked:
        lines.append(f'Специализации (подобраны по твоим ролям): {", ".join(picked)}')
    else:
        lines.append('Специализации пока не подобраны — смотрю все удалённые вакансии, оцениваю по профилю '
                     '(подберу по ролям на ближайшем проходе; свои — ключ habr.divisions).')
    lines.append(f"Ожидают: {_habr_count(ctx, 'pending')} · Подошли: {_habr_count(ctx, 'matched')}")
    keyboard = InlineKeyboardMarkup(inline_keyboard=[
        [_btn(f'📥 Сбор (фон): {state}', 'p_habr_toggle')],
        [_btn('⬅ Назад', 'panel')],
    ])
    return '\n'.join(lines), keyboard


def _tg_view(ctx: AppContext) -> tuple[str, InlineKeyboardMarkup]:
    """Раздел Telegram: шапка-статус и навигация."""
    c = ctx.app.cfg
    pool = len(c.tg_monitor.channels)
    cand = ctx.db.count_candidates("candidate")
    added = ctx.db.count_candidates("added")
    review = ctx.db.count_candidates_by_tier("review")
    header = (f"📱 Telegram\n"
              f"Пул: {pool} · кандидаты: {cand} · добавлено ботом: {added} · на ревью: {review}")
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [_btn("📥 Очередь каналов ▸", "p_tg_queue")],
        [_btn("🔗 Поиск каналов ▸", "p_tg_disc")],
        [_btn("⚙️ Настройки TG ▸", "p_tg_set")],
        [_btn("💬 Проверить ответы рекрутёров", "do_tg_replies")],
        [_btn("⬅ В панель", "panel")],
    ])
    return header, kb


def _tg_disc_kb(ctx: AppContext) -> InlineKeyboardMarkup:
    c = ctx.app.cfg
    review = ctx.db.count_candidates_by_tier("review")
    auto = c.discovery.auto_enabled
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [_btn(f"🔗 Авто-поиск каналов (фон): {'вкл ✅' if auto else 'выкл'}", "p_autodisc")],
        [_btn("🔎 Просветить кандидатов", "do_channels")],
        [_btn("🧲 Собрать похожие", "do_similar")],
        [_btn(f"🗂 На ревью ({review})", "do_review")],
        [_btn("❓ Как работает", "do_tg_help")],
        [_btn("⬅ Назад", "p_tg")],
    ])
    return kb


def _tg_queue_kb() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [_btn("➕ Подобрать каналы из каталога", "do_onb_channels")],
        [_btn("📊 Состояние очереди", "do_onb_status")],
        [_btn("🧹 Убрать добавленные", "do_onb_cleanup")],
        [_btn("🔕 Убрать один канал", "do_onb_unlisten")],
        [_btn("⬅ Назад", "p_tg")],
    ])


TG_AUTOPILOT_NEXT = {'off': 'shadow', 'shadow': 'on', 'on': 'off'}
TG_AUTOPILOT_NAMES = {'off': 'выкл', 'shadow': 'тень', 'on': 'вкл'}


def tg_autopilot_mode(cfg) -> str:
    """Текущий режим автопилота TG (off/shadow/on); старый булев флаг tg_outreach = on."""
    mode = cfg.general.autopilot.tg_outreach_mode
    if mode == 'off' and cfg.general.autopilot.tg_outreach:
        return 'on'
    return mode


def set_tg_autopilot_mode(cfg, mode: str) -> str:
    """Выставить режим автопилота TG в живом конфиге и в overrides (переживёт перезапуск)."""
    cfg.general.autopilot.tg_outreach_mode = mode
    cfg.general.autopilot.tg_outreach = False
    set_override(["general", "autopilot", "tg_outreach_mode"], mode)
    set_override(["general", "autopilot", "tg_outreach"], False)
    return mode


def cycle_tg_autopilot(cfg) -> str:
    """Кнопка в настройках: выкл → тень → вкл → выкл."""
    return set_tg_autopilot_mode(cfg, TG_AUTOPILOT_NEXT[tg_autopilot_mode(cfg)])


def enable_tg_shadow(cfg) -> bool:
    """Включить тень, только если автопилот выключен (не понижает «вкл»). True — включили."""
    if tg_autopilot_mode(cfg) != 'off':
        return False
    set_tg_autopilot_mode(cfg, 'shadow')
    return True


def _tg_set_kb(ctx: AppContext) -> InlineKeyboardMarkup:
    c = ctx.app.cfg
    mode = tg_autopilot_mode(c)
    label = {'off': 'выкл', 'shadow': '👻 тень', 'on': 'вкл ✅'}[mode]
    if ctx.db.get_meta('tg_autopilot_stopped'):
        label += ' (стоп-кран /autopilot_off)'
    return InlineKeyboardMarkup(inline_keyboard=[
        [_btn(f"🎯 Порог мэтча TG-вакансий: {c.tg_monitor.min_match_score}%", "tg_vac_thr_menu")],
        [_btn(f"🤖 Автопилот TG: {label}", "auto_tgout")],
        [_btn(f"🎯 Порог автопилота TG: {c.tg_outreach.autopilot_min_match}%", "tg_thr_menu")],
        [_btn(f"📨 Авто-пинг TG: {'вкл ✅' if c.tg_outreach.autoping.enabled else 'выкл'}", "auto_tgping")],
        [_btn("⬅ Назад", "p_tg")],
    ])


_TG_HELP = (
    "📱 Как работает авторасширение каналов (Discovery v2)\n\n"
    "• Снежный ком: из постов, что и так читаем, собираем упомянутые/форварднутые каналы "
    "и «похожие» (рекомендации Telegram) — в кандидаты.\n"
    "• Скрининг кандидата: тянем последние посты, считаем ценность-за-хит = релевантные "
    "вакансии по профилю + домен-фит (ключи discovery.value_domain_keywords, информативно) + размер.\n"
    "• Два тира: «точно годный» бот добавляет сам (по одному, с паузами — анти-флуд); "
    "«на грани» → в /review (добавляешь кнопкой); слабые — мимо.\n"
    "• Добавил канал → собираем похожие уже от него (сеть растёт).\n\n"
    "🔗 Авто-поиск (фон) — делает это непрерывно и тихо. Выкл — только по кнопкам "
    "(🔎 Просветить / 🧲 Похожие)."
)


def _hh_kb(ctx: AppContext) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [_btn("🧪 Тест (dry-run)", "do_hhtest"), _btn("🟥 Реальный прогон", "do_hhreal")],
        [_btn("🧷 Проверить отклики сейчас", "do_nanny"), _btn("📨 Приглашения", "do_invites")],
        [_btn("⚙️ Настройки HH ▸", "p_hh_set")],
        [_btn("⬅ В панель", "panel")],
    ])


def _hh_set_kb(ctx: AppContext) -> InlineKeyboardMarkup:
    c = ctx.app.cfg
    return InlineKeyboardMarkup(inline_keyboard=[
        [_btn(f"🎯 Порог мэтча HH: {c.hh.min_match_score}%", "thr_menu")],
        [_btn(f"📨 Лимит HH/день: {c.hh.daily_limit}", "lim_menu")],
        [_btn(f"🔎 Скрининг (фон): {'вкл ✅' if c.hh.screen_enabled else 'выкл'}", "p_screen")],
        [_btn(f"🧷 Няня-статусы (фон): {'вкл ✅' if c.hh.nanny_enabled else 'выкл'}", "p_nanny")],
        [_btn("🤖 Автопилот HH: не реализован", "auto_hh")],
        [_btn("⬅ Назад", "p_hh")],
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
        global _role_add_target
        data = cb.data[len("set:"):]
        c = ctx.app.cfg
        toast = "ok"
        kb: InlineKeyboardMarkup | None = None

        if data in ("prof", "profdel", "profedit") or data.startswith(
                ("profdel:", "profdelok:", "profedit:", "profedit_title:", "profedit_headline:", "profedit_hh:", "profedit_dir:", "profdir:", "profredo:")):
            from part_onboard import profile_menu
            await profile_menu(ctx, cb, data)
            return
        if data == "profadd":
            from part_onboard import start_profile
            await start_profile(ctx, cb)
            return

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
        if data in ("p_tg_disc", "p_tg_queue", "p_tg_set", "p_hh_set"):
            text, keyboard = {
                "p_tg_disc": ("🔗 Поиск каналов", lambda: _tg_disc_kb(ctx)),
                "p_tg_queue": ("📥 Очередь каналов", _tg_queue_kb),
                "p_tg_set": ("⚙️ Настройки TG", lambda: _tg_set_kb(ctx)),
                "p_hh_set": ("⚙️ Настройки HH", lambda: _hh_set_kb(ctx)),
            }[data]
            await _edit_or_send(cb, text, keyboard())
            await cb.answer()
            return
        if data in ("do_onb_channels", "do_onb_status", "do_onb_cleanup"):
            from core import diagnostics
            handler = {"do_onb_channels": diagnostics.show_onboard,
                       "do_onb_status": diagnostics.show_onboard_status,
                       "do_onb_cleanup": diagnostics.show_cleanup}[data]
            await handler(ctx, cb.message)
            await cb.answer()
            return
        if data == "do_onb_unlisten":
            await cb.message.answer("Чтобы убрать канал из прослушки, пришли: /unlisten @username")
            await cb.answer()
            return
        if data == "do_onboard":
            from part_onboard import start_onboard
            await start_onboard(ctx, cb.message)
            await cb.answer()
            return
        if data in ("p_li", "p_li_toggle"):
            if data == "p_li_toggle":
                c.linkedin.enabled = not c.linkedin.enabled
                set_override(["linkedin", "enabled"], c.linkedin.enabled)
            text, keyboard = _linkedin_view(ctx)
            await _edit_or_send(cb, text, keyboard)
            if data == "p_li_toggle":
                state = (
                    "вкл — проходы по расписанию; сразу — «▶️ Запустить проход сейчас»"
                    if c.linkedin.enabled else "выкл"
                )
                await cb.answer(f"LinkedIn: сбор {state}")
            else:
                await cb.answer()
            return
        if data in ("p_ats", "p_ats_toggle"):
            if data == "p_ats_toggle":
                c.ats.enabled = not c.ats.enabled
                set_override(["ats", "enabled"], c.ats.enabled)
            text, keyboard = _ats_view(ctx)
            await _edit_or_send(cb, text, keyboard)
            await cb.answer()
            return
        if data in ("p_habr", "p_habr_toggle"):
            if data == "p_habr_toggle":
                c.habr.enabled = not c.habr.enabled
                set_override(["habr", "enabled"], c.habr.enabled)
            text, keyboard = _habr_view(ctx)
            await _edit_or_send(cb, text, keyboard)
            if data == "p_habr_toggle":
                await cb.answer("Хабр: сбор " + ("вкл — проход по расписанию (раз в ~6 ч)" if c.habr.enabled else "выкл"))
            else:
                await cb.answer()
            return
        if data == "do_li_run":
            from part_linkedin.runner import start_manual_pass

            await cb.answer(await start_manual_pass(ctx), show_alert=False)
            return
        if data == "p_autodisc":
            c.discovery.auto_enabled = not c.discovery.auto_enabled
            set_override(["discovery", "auto_enabled"], c.discovery.auto_enabled)
            await _edit_or_send(cb, "🔗 Поиск каналов", _tg_disc_kb(ctx))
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
        if data.startswith(sources_autoenable.CB_OFF_PREFIX):
            await _source_off(ctx, cb, data[len(sources_autoenable.CB_OFF_PREFIX):])
            return
        if data == "p_screen":
            c.hh.screen_enabled = not c.hh.screen_enabled
            set_override(["hh", "screen_enabled"], c.hh.screen_enabled)
            await _edit_or_send(cb, "⚙️ Настройки HH", _hh_set_kb(ctx))
            await cb.answer("Скрининг " + ("вкл" if c.hh.screen_enabled else "выкл"))
            return
        if data == "p_nanny":
            c.hh.nanny_enabled = not c.hh.nanny_enabled
            set_override(["hh", "nanny_enabled"], c.hh.nanny_enabled)
            await _edit_or_send(cb, "⚙️ Настройки HH", _hh_set_kb(ctx))
            await cb.answer("Няня " + ("вкл" if c.hh.nanny_enabled else "выкл"))
            return
        if data == "do_deferred":
            import asyncio

            from part_hh.runner import show_deferred
            task = asyncio.create_task(show_deferred(ctx))
            _bg_tasks.add(task)
            task.add_done_callback(_bg_tasks.discard)
            await cb.answer()
            return
        if data == "do_noreact":
            from core.daily_summary import start_no_reaction
            await cb.answer()
            await start_no_reaction(ctx)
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
        if data == "do_summary":
            if not ctx.app.cfg.metrics.daily_summary_enabled:
                await cb.answer("Ежедневная сводка выключена в конфиге", show_alert=True)
                return
            from core.daily_summary import send_daily_summary
            await cb.answer("Сводка")
            await send_daily_summary(ctx, force=True)
            return
        if data == "do_invites":
            from part_hh.invites_io import show_invites
            await show_invites(ctx, cb.message)
            await cb.answer()
            return
        if data == "do_tg_replies":
            from part_tg_outreach import start_replies_scan
            start_replies_scan(ctx)
            await cb.answer()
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
            from core.diagnostics import help_text
            await cb.message.answer(help_text(c))
            await cb.answer()
            return
        if data.startswith("addbp:"):
            key = data.split(":", 1)[1]
            if not c.resumes or not any(b.key == key for b in c.resumes):
                await cb.answer("Профиль не найден")
                return
            _role_add_target = key
        if data == "add_role" or data.startswith("addbp:"):
            await cb.message.answer("Чтобы добавить роль, пришли: /addrole <слово>\n"
                                    "напр. /addrole подбор  ·  /addrole аналитик")
            await cb.answer()
            return
        if data.startswith("pickroleb:"):
            parts = data.split(":")
            try:
                if len(parts) != 3:
                    raise ValueError
                rid = int(parts[2])
            except ValueError:
                await cb.answer("Некорректная роль")
                return
            _, key, _ = parts
            updated = _add_binding_role(c.resumes, key, rid) if c.resumes else None
            if updated is None:
                await cb.answer("Профиль не найден")
                return
            name = _role_name(rid)
            catalogs.add_role(rid, name)
            c.resumes = updated
            set_override(["resumes"], [b.model_dump() for b in c.resumes])
            _role_add_target = None
            note = "\n✅ Фон HH включён — начну искать вакансии по этой роли." if _hh_on_first_role(ctx) else ""
            await cb.message.answer(f"✅ Роль добавлена в профиль: {name}{note}")
            await cb.answer("Добавлено")
            return
        if data.startswith("pickrole:"):
            if c.resumes:
                await cb.answer(f"Выберите профиль: {ROLES_PATH_HINT}", show_alert=True)
                return
            try:
                rid = int(data.split(":")[1])
            except (ValueError, IndexError):
                await cb.answer("Некорректно")
                return
            name = _role_name(rid)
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
            mode = cycle_tg_autopilot(c)
            toast = f"Автопилот TG: {TG_AUTOPILOT_NAMES[mode]}"
            await _edit_or_send(cb, "⚙️ Настройки TG", _tg_set_kb(ctx))
            await cb.answer(toast)
            return
        elif data == "auto_tgping":
            # #116: независимый от автопилота выключатель авто-пинга (вкл по умолчанию)
            c.tg_outreach.autoping.enabled = not c.tg_outreach.autoping.enabled
            set_override(["tg_outreach", "autoping", "enabled"], c.tg_outreach.autoping.enabled)
            await _edit_or_send(cb, "⚙️ Настройки TG", _tg_set_kb(ctx))
            await cb.answer("Авто-пинг TG: " + ("вкл" if c.tg_outreach.autoping.enabled else "выкл"))
            return
        elif data == "lim_menu":
            kb = _lim_kb(ctx)
        elif data in ("lim:inc", "lim:dec"):
            n = c.hh.daily_limit + (1 if data.endswith("inc") else -1)
            c.hh.daily_limit = max(1, min(50, n))
            set_override(["hh", "daily_limit"], c.hh.daily_limit)
            toast = f"Лимит: {c.hh.daily_limit}/день"
            kb = _lim_kb(ctx)
        elif data == "auto_hh":
            await cb.answer("Автопилот HH пока не реализован: отклики всегда требуют подтверждения.",
                            show_alert=True)
            return
        elif data == "screen":
            c.hh.screen_enabled = not c.hh.screen_enabled
            set_override(["hh", "screen_enabled"], c.hh.screen_enabled)
            toast = (f"Скрининг: вкл (батч {c.hh.screen_batch}/пауза {c.hh.screen_pause_min}м)"
                     if c.hh.screen_enabled else "Скрининг выкл")
            kb = _main_kb(ctx)
        elif data == "roles":
            _role_add_target = None
            if c.resumes:
                kb = _binding_picker_kb(c)
            else:
                selected = c.hh.search.professional_role
                kb = _checkbox_kb(_role_items(selected), selected, "role", "add_role")
        elif data.startswith(("rolesp:", "roleb:", "thrp:", "thrpset:")):
            parts = data.split(":")
            try:
                if len(parts) < 2 or (parts[0] in ("roleb", "thrpset") and len(parts) != 3):
                    raise ValueError
                if parts[0] in ("roleb", "thrpset"):
                    value = int(parts[2])
            except ValueError:
                await cb.answer("Некорректные данные")
                return
            action, key = parts[0], parts[1]
            if action == "rolesp":
                _role_add_target = None
            binding = next((b for b in c.resumes if b.key == key), None)
            if not c.resumes or binding is None:
                await cb.answer("Профиль не найден")
                return
            if action in ("roleb", "thrpset"):
                role_added = False
                if action == "roleb":
                    roles = effective_roles(binding)
                    role_added = value not in roles
                    roles.remove(value) if value in roles else roles.append(value)
                    field, value = "professional_role", roles
                else:
                    if value not in THRESHOLDS:
                        await cb.answer("Некорректный порог")
                        return
                    field = "min_match_score"
                c.resumes = set_binding_field(c.resumes, key, field, value)
                set_override(["resumes"], [b.model_dump() for b in c.resumes])
                binding = next(b for b in c.resumes if b.key == key)
                if action == "roleb":
                    toast = (f"Ролей выбрано: {len(value)}" if value else
                             "Все сняты → профиль не ищется на HH")
                    if role_added and _hh_on_first_role(ctx):   # снятие галочки фон не трогает
                        try:
                            await cb.message.answer(HH_ON_NOTE)
                        except Exception:
                            logging.getLogger(__name__).warning("Could not send the HH switched-on note", exc_info=True)
            if action == "thrp":
                kb = _preset_thr_kb(threshold_for_key(c.hh, c.resumes, key),
                                    f"thrpset:{key}", THRESHOLDS, f"rolesp:{key}")
            else:
                kb = _binding_roles_kb(binding, c)
        elif data.startswith("role:"):
            try:
                rid = int(data.split(":")[1])
            except (ValueError, IndexError):
                await cb.answer("Некорректно")
                return
            lst = list(c.hh.search.professional_role)
            lst.remove(rid) if rid in lst else lst.append(rid)
            c.hh.search.professional_role = lst
            set_override(["hh", "search", "professional_role"], lst)
            toast = f"Ролей выбрано: {len(lst)}"
            kb = _checkbox_kb(_role_items(lst), lst, "role", "add_role")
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
        global _role_add_target
        if ctx.app.cfg.resumes and not _role_add_target:
            await msg.answer(f"Выберите профиль: {ROLES_PATH_HINT}")
            return
        q = (msg.text or "").split(maxsplit=1)
        if len(q) < 2:
            await msg.answer("Формат: /addrole <слово>, напр. /addrole обучение")
            return
        try:
            hits = catalogs.search_roles(q[1])
            nearest = {} if hits else catalogs.search_roles_nearest(q[1])
        except Exception:
            await msg.answer("Не удалось получить справочник ролей HH (сеть?). Позже.")
            return
        if not hits and not nearest:
            await msg.answer(
                "Ничего не нашёл. Справочник ролей HH — на РУССКОМ, ищи русским словом (по части слова): "
                "/addrole аналитик · /addrole продаж · /addrole персонал.\n"
                "Английских названий ролей в справочнике HH нет — ищи русский аналог.\n"
                + _ROLES_COARSE_HINT + ".")
            return
        header = f"Роли по «{q[1]}» — выбери, что добавить:"
        if not hits:
            hits = nearest
            example = (next(iter(nearest.values())).split()[0].lower())
            header = (f"Точного совпадения нет — ближайшие роли справочника по «{q[1]}»:\n"
                      + f"{_ROLES_COARSE_HINT} (например «{example}»).")
        target = _role_add_target
        kb = InlineKeyboardMarkup(inline_keyboard=[
            [_btn(f"➕ {name}", f"pickroleb:{target}:{i}" if target else f"pickrole:{i}")]
            for i, name in hits.items()])
        await msg.answer(header, reply_markup=kb)
        _role_add_target = None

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
    dp.message.register(on_autodiscover, Command("autodiscover"))
    dp.callback_query.register(on_cb, F.data.startswith("set:"), F.from_user.id == owner)
    ctx.log.info("[settings] меню /settings + /addrole зарегистрированы")
