import ast
import asyncio
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, Mock, call

from core import diagnostics
from core import settings_menu as menu


def context():
    cfg = NS(hh=NS(search=NS(schedule='remote', professional_role=[]), min_match_score=50,
                   daily_limit=5, screen_enabled=True, nanny_enabled=True),
             tg_monitor=NS(channels=[], min_match_score=40, filter=NS(require_remote=True)),
             tg_outreach=NS(autopilot_min_match=70, autoping=NS(enabled=True)),
             general=NS(autopilot=NS(hh=False, tg_outreach=False, tg_outreach_mode='off')),
             discovery=NS(auto_enabled=False), models=NS(provider='deepseek'), resumes=[],
             onboard=NS(spam_cutoff=0.5, daily_cap=30, starter_general=20))
    dp = NS(message=NS(register=Mock()), callback_query=NS(register=Mock()))
    db = NS(count_candidates=Mock(return_value=0), count_candidates_by_tier=Mock(return_value=0),
            onboard_enqueue=Mock(), get_meta=Mock(return_value=None))
    return NS(app=NS(cfg=cfg), notifier=NS(dp=dp, owner_id=123), db=db, log=Mock())


def callbacks(kb):
    return {button.callback_data for row in kb.inline_keyboard for button in row}


def callback(data, message=None):
    return NS(data='set:' + data, message=message or NS(answer=AsyncMock(), edit_text=AsyncMock(),
                                                        edit_reply_markup=AsyncMock()), answer=AsyncMock())


def router(ctx):
    asyncio.run(menu.setup(ctx))
    return ctx.notifier.dp.callback_query.register.call_args.args[0]


def test_linkedin_panel_and_toggle(monkeypatch):
    ctx = context()
    ctx.app.cfg.linkedin = NS(enabled=False)
    ctx.app.cfg.general.timezone = 'UTC'
    ctx.db.linkedin_count = Mock(side_effect=lambda status: {'pending': 2, 'matched': 3}[status])
    ctx.db.linkedin_deferred = Mock(return_value=[1, 2, 3, 4])
    until = datetime.now(UTC) + timedelta(hours=1)
    ctx.db.get_meta.return_value = until.isoformat()
    override = Mock()
    monkeypatch.setattr(menu, 'set_override', override)
    handler = router(ctx)
    cb = callback('p_li')
    asyncio.run(handler(cb))
    text = cb.message.edit_text.await_args.args[0]
    keyboard = cb.message.edit_text.await_args.kwargs['reply_markup']
    assert '🔗 LinkedIn (гость, только чтение)\nСбор: выкл' in text
    assert f'Пауза после ограничения до {until:%H:%M}' in text
    assert 'Ожидают: 2 · Подошли: 3 · Отложены: 4' in text
    assert callbacks(keyboard) == {'set:p_li_toggle', 'set:do_li_run', 'set:panel'}
    ctx.db.get_meta.return_value = None
    cb = callback('p_li_toggle')
    asyncio.run(handler(cb))
    assert ctx.app.cfg.linkedin.enabled is True
    override.assert_called_with(['linkedin', 'enabled'], True)
    assert 'Сбор: вкл ✅' in cb.message.edit_text.await_args.args[0]
    assert 'Пауза после ограничения' not in cb.message.edit_text.await_args.args[0]
    cb.answer.assert_awaited_once_with(
        'LinkedIn: сбор вкл — проходы по расписанию; сразу — «▶️ Запустить проход сейчас»'
    )
    cb = callback('p_li_toggle')
    asyncio.run(handler(cb))
    override.assert_called_with(['linkedin', 'enabled'], False)
    cb.answer.assert_awaited_once_with('LinkedIn: сбор выкл')


def test_linkedin_panel_manual_run(monkeypatch):
    from part_linkedin import runner

    ctx = context()
    start = AsyncMock(return_value='LinkedIn: проход запущен…')
    monkeypatch.setattr(runner, 'start_manual_pass', start)
    cb = callback('do_li_run')
    asyncio.run(router(ctx)(cb))
    start.assert_awaited_once_with(ctx)
    cb.answer.assert_awaited_once_with('LinkedIn: проход запущен…', show_alert=False)


def test_navigation_keyboards():
    ctx = context()
    assert 'set:do_deferred' not in callbacks(menu._panel_kb())
    assert not {'set:do_deferred', 'set:p_screen', 'set:p_nanny'} & callbacks(menu._hh_kb(ctx))
    assert callbacks(menu._main_kb(ctx)) == {'set:prof', 'set:roles', 'set:do_onboard', 'set:do_deferred', 'set:do_noreact', 'set:llm', 'set:close'}
    assert [row[0].callback_data for row in menu._main_kb(ctx).inline_keyboard][2:6] == [
        'set:do_onboard', 'set:do_deferred', 'set:do_noreact', 'set:llm']
    assert any(b.text == '⏳ Пропущенное' for row in menu._main_kb(ctx).inline_keyboard for b in row)
    assert any(b.text == '👔 Роли' for row in menu._main_kb(ctx).inline_keyboard for b in row)
    expected = [
        (menu._tg_view(ctx)[1], {'p_tg_queue', 'p_tg_disc', 'p_tg_set', 'do_tg_replies', 'panel'}),
        (menu._tg_disc_kb(ctx), {'p_autodisc', 'do_channels', 'do_similar', 'do_review', 'do_tg_help', 'p_tg'}),
        (menu._tg_queue_kb(), {'do_onb_channels', 'do_onb_status', 'do_onb_cleanup', 'do_onb_unlisten', 'p_tg'}),
        (menu._tg_set_kb(ctx), {'tg_vac_thr_menu', 'auto_tgout', 'tg_thr_menu', 'auto_tgping', 'p_tg'}),
        (menu._hh_set_kb(ctx), {'thr_menu', 'lim_menu', 'p_screen', 'p_nanny', 'auto_hh', 'p_hh'}),
    ]
    for kb, values in expected:
        assert callbacks(kb) == {'set:' + x for x in values}
    for kb, parent in [(menu._thr_kb(ctx), 'p_hh_set'), (menu._lim_kb(ctx), 'p_hh_set'),
                       (menu._tg_thr_kb(ctx), 'p_tg_set'), (menu._tg_vac_thr_kb(ctx), 'p_tg_set')]:
        assert kb.inline_keyboard[-1][0].callback_data == 'set:' + parent


def test_action_buttons_and_rows():
    ctx = context()
    panel = menu._panel_kb().inline_keyboard
    hh = menu._hh_kb(ctx).inline_keyboard
    tg = menu._tg_view(ctx)[1].inline_keyboard
    assert [(b.text, b.callback_data) for b in panel[0]] == [
        ('📊 Статус', 'set:do_status'), ('📈 Метрики', 'set:do_metrics'),
        ('📊 Сводка', 'set:do_summary')]
    assert [(b.text, b.callback_data) for b in hh[1]] == [
        ('🧷 Проверить отклики сейчас', 'set:do_nanny'), ('📨 Приглашения', 'set:do_invites')]
    assert [(b.text, b.callback_data) for b in tg[-2]] == [
        ('💬 Проверить ответы рекрутёров', 'set:do_tg_replies')]
    assert tg[-1][0].callback_data == 'set:panel'


def test_action_callbacks_and_owner_filter(monkeypatch):
    import core.daily_summary as daily_summary
    import part_hh.invites_io as invites_io
    import part_tg_outreach as outreach

    ctx = context()
    ctx.app.cfg.metrics = NS(daily_summary_enabled=True)
    summary = AsyncMock()
    invites = AsyncMock()
    scan = Mock()
    monkeypatch.setattr(daily_summary, 'send_daily_summary', summary)
    monkeypatch.setattr(invites_io, 'show_invites', invites)
    monkeypatch.setattr(outreach, 'start_replies_scan', scan)
    handler = router(ctx)
    registration = ctx.notifier.dp.callback_query.register.call_args.args
    for data in ('do_summary', 'do_invites', 'do_tg_replies'):
        cb = callback(data)
        cb.from_user = NS(id=ctx.notifier.owner_id)
        assert all(f.resolve(cb) for f in registration[1:])
        cb.from_user.id += 1
        assert not all(f.resolve(cb) for f in registration[1:])
        asyncio.run(handler(cb))
        cb.answer.assert_awaited_once()
        if data == 'do_summary':
            cb.answer.assert_awaited_once_with('Сводка')
            summary.assert_awaited_once_with(ctx, force=True)
        elif data == 'do_invites':
            invites.assert_awaited_once_with(ctx, cb.message)
        else:
            scan.assert_called_once_with(ctx)


def test_summary_disabled(monkeypatch):
    import core.daily_summary as daily_summary

    ctx = context()
    ctx.app.cfg.metrics = NS(daily_summary_enabled=False)
    summary = AsyncMock()
    monkeypatch.setattr(daily_summary, 'send_daily_summary', summary)
    cb = callback('do_summary')

    asyncio.run(router(ctx)(cb))

    summary.assert_not_called()
    cb.answer.assert_awaited_once_with('Ежедневная сводка выключена в конфиге', show_alert=True)


def test_start_replies_scan_and_command(monkeypatch):
    import part_tg_outreach as outreach

    ctx = context()
    ctx.scheduler = NS(add_job=Mock())
    ctx.app.cfg.tg_outreach.autopilot_interval_min = 10
    monkeypatch.setattr(outreach, 'replies_config', lambda cfg: NS(every_hours=1))
    job = AsyncMock()
    monkeypatch.setattr(outreach, '_replies_job', job)

    async def check():
        task = outreach.start_replies_scan(ctx)
        assert task in outreach._reply_tasks
        await task
        job.assert_awaited_once_with(ctx, announce=True)
        await asyncio.sleep(0)
        assert task not in outreach._reply_tasks
        await outreach.setup(ctx)
        command = ctx.notifier.dp.message.register.call_args_list[0].args[0]
        start = Mock()
        monkeypatch.setattr(outreach, 'start_replies_scan', start)
        await command(NS())
        start.assert_called_once_with(ctx)

    asyncio.run(check())


def test_hh_autopilot_is_disabled(monkeypatch):
    ctx = context()
    override = Mock()
    monkeypatch.setattr(menu, 'set_override', override)
    button = next(b for row in menu._hh_set_kb(ctx).inline_keyboard for b in row
                  if b.callback_data == 'set:auto_hh')
    assert 'не реализован' in button.text
    cb = callback('auto_hh')
    asyncio.run(router(ctx)(cb))
    assert ctx.app.cfg.general.autopilot.hh is False
    override.assert_not_called()
    assert cb.answer.await_args.kwargs['show_alert']


def test_tg_autopilot_menu_cycle_and_legacy(monkeypatch):
    ctx = context()
    override = Mock()
    monkeypatch.setattr(menu, 'set_override', override)
    handler = router(ctx)
    for mode, label, toast in [('shadow', '👻 тень', 'тень'), ('on', 'вкл ✅', 'вкл'),
                               ('off', 'выкл', 'выкл')]:
        cb = callback('auto_tgout')
        asyncio.run(handler(cb))
        assert ctx.app.cfg.general.autopilot.tg_outreach_mode == mode
        assert ctx.app.cfg.general.autopilot.tg_outreach is False
        assert menu._tg_set_kb(ctx).inline_keyboard[1][0].text == f'🤖 Автопилот TG: {label}'
        cb.answer.assert_awaited_once_with(f'Автопилот TG: {toast}')
        assert override.call_args_list[-2:] == [call(['general', 'autopilot', 'tg_outreach_mode'], mode),
                                               call(['general', 'autopilot', 'tg_outreach'], False)]
    ctx.app.cfg.general.autopilot.tg_outreach = True
    ctx.db.get_meta.return_value = 'stopped'
    assert menu._tg_set_kb(ctx).inline_keyboard[1][0].text == (
        '🤖 Автопилот TG: вкл ✅ (стоп-кран /autopilot_off)')
    asyncio.run(handler(callback('auto_tgout')))
    assert ctx.app.cfg.general.autopilot.tg_outreach_mode == 'off'
    assert ctx.app.cfg.general.autopilot.tg_outreach is False


def test_keyboard_callbacks_have_router_branches():
    ctx = context()
    keyboards = [menu._panel_kb(), menu._main_kb(ctx), menu._hh_kb(ctx), menu._hh_set_kb(ctx),
                 menu._tg_view(ctx)[1], menu._tg_disc_kb(ctx), menu._tg_queue_kb(), menu._tg_set_kb(ctx),
                 menu._thr_kb(ctx), menu._lim_kb(ctx), menu._tg_thr_kb(ctx), menu._tg_vac_thr_kb(ctx),
                 menu._checkbox_kb({1: 'test'}, [1], 'role', 'add_role'),
                 menu._binding_picker_kb(NS(resumes=[])),
                 menu._preset_thr_kb(0, 'thrpset:key', [0], 'rolesp:key')]
    source = Path(menu.__file__).read_text(encoding='utf-8')
    tree = ast.parse(source)
    handler = next(n for n in ast.walk(tree) if isinstance(n, ast.AsyncFunctionDef) and n.name == 'on_cb')
    literals = {n.value for n in ast.walk(handler) if isinstance(n, ast.Constant) and isinstance(n.value, str)}
    for kb in keyboards:
        for value in callbacks(kb):
            data = value.removeprefix('set:')
            assert data in literals or any(data.startswith(prefix) for prefix in literals if prefix.endswith(':')), data


def test_legacy_screen_callback(monkeypatch):
    ctx = context()
    override = Mock()
    monkeypatch.setattr(menu, 'set_override', override)
    asyncio.run(router(ctx)(callback('screen')))
    assert ctx.app.cfg.hh.screen_enabled is False
    override.assert_called_once_with(['hh', 'screen_enabled'], False)


def test_legacy_menu_callback_redraws_global_settings():
    ctx = context()
    cb = callback('menu')
    asyncio.run(router(ctx)(cb))
    kb = cb.message.edit_reply_markup.await_args.kwargs['reply_markup']
    assert kb == menu._main_kb(ctx)


def test_start_onboard_cancels_profile_flow(monkeypatch, tmp_path):
    import part_onboard
    from part_onboard import form_flow
    ctx = context()
    ctx.app.root = tmp_path
    owner = ctx.notifier.owner_id
    monkeypatch.setattr(part_onboard, '_profile_flow', {owner: {'step': 'profedit_title', 'key': 'a'}})
    form_flow.reset_state()
    message = NS(answer=AsyncMock())
    asyncio.run(part_onboard.start_onboard(ctx, message))
    assert owner not in part_onboard._profile_flow
    assert owner in form_flow._waiting
    assert 'Пришли файл CV' in message.answer.await_args.args[0]
    form_flow.reset_state()


def test_queue_preview_confirmation_and_hint(monkeypatch):
    ctx = context()
    rows = [('example', 'push', 1)]
    monkeypatch.setattr(diagnostics, '_onboard_candidates',
                        lambda ctx, with_breakdown=False: (rows, None, 0) if with_breakdown else rows)
    monkeypatch.setattr(diagnostics, '_onboard_still_eligible', lambda ctx: {'example'})
    asyncio.run(diagnostics.setup(ctx))
    onb = next(c.args[0] for c in ctx.notifier.dp.callback_query.register.call_args_list
               if c.args[0].__name__ == 'on_onboard_cb')
    handler = router(ctx)
    sent = NS(message_id=9123, edit_reply_markup=AsyncMock())
    message = NS(answer=AsyncMock(return_value=sent))
    asyncio.run(handler(callback('do_onb_channels', message)))
    kb = message.answer.await_args.kwargs['reply_markup']
    assert kb.inline_keyboard[0][0].callback_data == 'onb:go'
    confirm = NS(data='onb:go', message=sent, answer=AsyncMock())
    asyncio.run(onb(confirm))
    ctx.db.onboard_enqueue.assert_called_once_with(rows)
    asyncio.run(handler(callback('do_onb_unlisten', message)))
    assert message.answer.await_args.args[0] == 'Чтобы убрать канал из прослушки, пришли: /unlisten @username'


def test_queue_preview_direction_breakdown(monkeypatch):
    ctx = context()
    rows = [('example', 'push', 1)]
    monkeypatch.setattr(diagnostics, '_onboard_candidates',
                        lambda ctx, with_breakdown=False: (rows, {'hr': 1, 'mixed': 2}, 0))
    message = NS(answer=AsyncMock(return_value=NS(message_id=9124)))
    asyncio.run(diagnostics.show_onboard(ctx, message))
    text = message.answer.await_args.args[0]
    assert 'по направлениям: HR / рекрутинг 1 · Смешанные 2' in text
    assert 'целевых 1, общих 2 (по меткам каталога: вакансии, живые; spam < ' in text
    assert 'pull' not in text and 'tier' not in text


def test_queue_preview_omits_empty_breakdown(monkeypatch):
    ctx = context()
    rows = [('example', 'push', 1)]
    monkeypatch.setattr(diagnostics, '_onboard_candidates',
                        lambda ctx, with_breakdown=False: (rows, {}, 0))
    message = NS(answer=AsyncMock(return_value=NS(message_id=9125)))
    asyncio.run(diagnostics.show_onboard(ctx, message))
    assert 'по направлениям:' not in message.answer.await_args.args[0]


def _preview_text(monkeypatch, breakdown, dropped=0, message_id=9126):
    ctx = context()
    rows = [('example', 'push', 1)]
    monkeypatch.setattr(diagnostics, '_onboard_candidates',
                        lambda ctx, with_breakdown=False: (rows, breakdown, dropped))
    message = NS(answer=AsyncMock(return_value=NS(message_id=message_id)))
    asyncio.run(diagnostics.show_onboard(ctx, message))
    return message.answer.await_args.args[0], message.answer.await_args.kwargs['reply_markup']


def test_queue_preview_hides_zero_directions(monkeypatch):
    text, kb = _preview_text(monkeypatch, {'hr': 0, 'product': 1, 'mixed': 0})
    assert 'по направлениям: Продукт / проекты 1\n' in text
    assert 'HR / рекрутинг' not in text and 'Смешанные' not in text
    assert kb.inline_keyboard[0][0].callback_data == 'onb:go'
    text, _ = _preview_text(monkeypatch, {'hr': 0, 'mixed': 0})
    assert 'по направлениям:' not in text


def test_queue_preview_explains_general_above_quota(monkeypatch):
    text, kb = _preview_text(monkeypatch, {'hr': 2, 'mixed': 23}, dropped=4)
    assert 'Общих больше 20: целевых каналов не хватило, недостающие 3 добраны общими.' in text
    assert 'Общих меньше' not in text
    assert kb.inline_keyboard[0][0].callback_data == 'onb:go'
    text, _ = _preview_text(monkeypatch, {'hr': 10, 'mixed': 20})
    assert 'Общих больше' not in text and 'Общих меньше' not in text


def test_queue_preview_explains_general_below_quota_by_words(monkeypatch):
    text, _ = _preview_text(monkeypatch, {'hr': 10, 'mixed': 5}, dropped=7)
    assert 'Общих меньше 20: в остальных общих каналах нет вакансий по словам профиля.' in text
    assert 'Общих больше' not in text
    # Fewer general rows without irrelevant drops: the catalog simply has no more.
    text, _ = _preview_text(monkeypatch, {'hr': 10, 'mixed': 5}, dropped=0)
    assert 'Общих меньше' not in text


def test_queue_preview_empty_catalog_without_labels(monkeypatch):
    ctx = context()
    monkeypatch.setattr(diagnostics, '_onboard_candidates',
                        lambda ctx, with_breakdown=False: ([], {}, 0))
    for labeled, expected in ((0, 'В каталоге нет размеченных каналов — каталог приходит с кодом и '
                                  'загружается при старте бота: обнови код (git pull) и '
                                  'перезапусти бота. Если не помогло — при старте был сбой '
                                  'загрузки каталога, посмотри уведомление или лог.'),
                              (5, 'Подходящих каналов для очереди не найдено.')):
        ctx.db.catalog_labeled_count = Mock(return_value=labeled)
        message = NS(answer=AsyncMock())
        asyncio.run(diagnostics.show_onboard(ctx, message))
        assert message.answer.await_args.args[0] == expected


def test_onboard_command_and_panel_share_start(monkeypatch):
    import part_onboard
    ctx = context()
    ctx.notifier.bot = Mock()
    ctx.textgen = None
    ctx.scheduler = Mock()
    ctx.app.cfg.onboard.remind_check_minutes = 30
    start = AsyncMock()
    monkeypatch.setattr(part_onboard, 'start_onboard', start)
    asyncio.run(part_onboard.setup(ctx))
    command = next(c.args[0] for c in ctx.notifier.dp.message.register.call_args_list
                   if c.args[0].__name__ == 'start')
    msg = NS(answer=AsyncMock())
    asyncio.run(command(msg))
    asyncio.run(router(ctx)(callback('do_onboard', msg)))
    assert start.await_args_list == [call(ctx, msg), call(ctx, msg)]


def test_native_commands_only_panel():
    tree = ast.parse(Path('main.py').read_text(encoding='utf-8'))
    commands = next(n.args[0] for n in ast.walk(tree) if isinstance(n, ast.Call)
                    and isinstance(n.func, ast.Attribute) and n.func.attr == 'set_my_commands')
    assert len(commands.elts) == 1
    assert next(k.value.value for k in commands.elts[0].keywords if k.arg == 'command') == 'panel'


def test_roles_path_hint_matches_real_buttons():
    """Подсказка «/panel → ⚙️ Настройки → 👔 Роли → профиль» должна вести по реально существующим кнопкам."""
    parts = [p.strip() for p in menu.ROLES_PATH_HINT.split('→')]
    assert parts[0] == '/panel' and len(parts) == 4
    panel_texts = [b.text for row in menu._panel_kb().inline_keyboard for b in row]
    main_texts = [b.text for row in menu._main_kb(context()).inline_keyboard for b in row]
    assert any(t.startswith(parts[1]) for t in panel_texts)   # «⚙️ Настройки ▸»
    assert parts[2] in main_texts                             # «👔 Роли»
    # в справке мульти-профильного режима путь тот же, старого («HH → Роли») нет
    helped = diagnostics.help_text(NS(resumes=[1]))
    assert menu.ROLES_PATH_HINT in helped and 'HH → 👔 Роли' not in helped


def test_habr_panel_and_toggle(monkeypatch):
    """#186: кнопка Хабра в /panel, экран со статусом, тумблер пишет override и применяется без рестарта."""
    ctx = context()
    ctx.app.cfg.habr = NS(enabled=True, divisions=[])
    ctx.db.habr_count = Mock(side_effect=lambda status: {'pending': 4, 'matched': 1}[status])
    override = Mock()
    monkeypatch.setattr(menu, 'set_override', override)
    assert 'set:p_habr' in callbacks(menu._panel_kb())
    handler = router(ctx)
    cb = callback('p_habr')
    asyncio.run(handler(cb))
    text = cb.message.edit_text.await_args.args[0]
    assert 'Сбор: вкл ✅' in text and 'Ожидают: 4 · Подошли: 1' in text
    assert 'Специализации пока не подобраны' in text and 'habr.divisions' in text
    assert callbacks(cb.message.edit_text.await_args.kwargs['reply_markup']) == {'set:p_habr_toggle', 'set:panel'}
    cb = callback('p_habr_toggle')
    asyncio.run(handler(cb))
    assert ctx.app.cfg.habr.enabled is False
    override.assert_called_with(['habr', 'enabled'], False)
    assert 'Сбор: выкл' in cb.message.edit_text.await_args.args[0]
    ctx.app.cfg.habr.divisions = ['Рекрутинг']
    cb = callback('p_habr_toggle')
    asyncio.run(handler(cb))
    assert ctx.app.cfg.habr.enabled is True
    override.assert_called_with(['habr', 'enabled'], True)
    assert 'Специализации (заданы тобой): Рекрутинг' in cb.message.edit_text.await_args.args[0]


def test_habr_panel_survives_db_failure_and_shows_picked_divisions(monkeypatch):
    """#186: сбой БД при счётчиках — WARN и «?», тумблер отвечает; подобранные по ролям специализации — на экране."""
    ctx = context()
    ctx.app.cfg.habr = NS(enabled=True, divisions=[])
    ctx.app.profiles = {'p': NS(target_roles=['Recruiter'])}
    ctx.db.habr_count = Mock(side_effect=RuntimeError('database is locked'))
    from part_habr import divisions as habr_divisions
    ctx.db.get_meta = Mock(return_value='["Рекрутинг"]')
    override = Mock()
    monkeypatch.setattr(menu, 'set_override', override)
    handler = router(ctx)
    cb = callback('p_habr_toggle')
    asyncio.run(handler(cb))
    text = cb.message.edit_text.await_args.args[0]
    assert 'Ожидают: ? · Подошли: ?' in text and 'подобраны по твоим ролям): Рекрутинг' in text
    cb.answer.assert_awaited_once()
    ctx.db.get_meta.assert_called_with(habr_divisions._cache_key(['Recruiter']))
