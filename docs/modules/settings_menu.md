# core/settings_menu.py — меню настроек и панель управления

## Назначение
Интерактивное меню (`/settings`) и панель кнопок (`/panel`) для правки параметров на лету + команды
расширения пулов HH. Правки пишутся в `data/overrides.yaml` (поверх `config.yaml`, не ломая
комментарии) через `core/config.set_override`. Точка входа — `async def setup(ctx)`.

## Раскладка (перестройка 07.11 — «настройка живёт там, на что она влияет»)
- **🎛 Панель** (`_panel_kb`, `/panel`, `/menu`): Статус · Метрики · 📊 Сводка (`do_summary` = `daily_summary.send_daily_summary(force=True)`, как `/summary`; при `metrics.daily_summary_enabled=false` — алерт «выключена», без отправки: команда тогда не зарегистрирована, кнопки сводки мертвы) · Диагностика · 📱 Telegram ▸ · 💼 HH ▸ ·
  LinkedIn ▸ · 🟪 Хабр ▸ · Стоп/Возобновить · ⚙️ Настройки ▸ · Ping · ❓ Команды · Закрыть.
- **📱 Telegram ▸** (`p_tg`, `_tg_view` = шапка-счётчики + хаб): `📥 Очередь каналов ▸` (`p_tg_queue`,
  `_tg_queue_kb`: `do_onb_channels`/`do_onb_status`/`do_onb_cleanup` = те же `diagnostics.show_onboard`/
  `show_onboard_status`/`show_cleanup`, что и команды; `do_onb_unlisten` — ВРЕМЕННО подсказка «/unlisten @username»,
  пикер списка каналов — позже) · `🔗 Поиск каналов ▸` (`p_tg_disc`, `_tg_disc_kb`: авто-поиск, просветить,
  похожие, ревью, как работает) · `⚙️ Настройки TG ▸` (`p_tg_set`, `_tg_set_kb`: порог TG-вакансий, автопилот
  TG-аутрич, порог автопилота TG) · `💬 Проверить ответы рекрутёров` (`do_tg_replies` = `part_tg_outreach.start_replies_scan(ctx)`, та же фоновая задача, что `/tg_replies`; в хендлере не ждём).
- `auto_tgout` циклически меняет конфигурацию `off → shadow → on → off`, сохраняет режим и сбрасывает legacy bool; активный стоп-кран отображается в подписи.
- **🟪 Хабр ▸** (`p_habr`, `_habr_view`, #186 16.11): «Сбор: вкл/выкл», специализации («заданы тобой» / «подобраны по твоим ролям» из `divisions.cached_divisions` / «пока не подобраны»), счётчики `habr_count` (`_habr_count`: сбой БД → WARN и «?», экран и тумблер отвечают); кнопка `p_habr_toggle` — флип `habr.enabled` + `set_override(['habr','enabled'])`, без рестарта (`habr_loop` перечитывает флаг). Хабр по умолчанию вкл.
- **🔗 LinkedIn ▸** (`p_li`, `_linkedin_view`, 12.11 — вместо заглушки): шапка «🔗 LinkedIn (гость, только чтение)», «Сбор: вкл/выкл»,
  «Пауза после ограничения до HH:MM» при активном бэкоффе 429 (`part_linkedin.runner.backoff_time`), счётчики ожидают/подошли/отложены;
  кнопки `p_li_toggle` (флип `linkedin.enabled` + `set_override`; без рестарта — `linkedin_loop` перечитывает флаг каждый круг, при выключенном
  спит ≤10 мин; после прохода/бэкоффа может спать дольше, поэтому ответ «проходы по расписанию; сразу — ▶️ Запустить проход сейчас»), `do_li_run` (`part_linkedin.runner.start_manual_pass`, импорт лениво), «⬅ Назад» → `panel`.
- **💼 HH ▸** (`p_hh`, `_hh_kb`): только действия — тест, реальный прогон, проверить отклики + `📨 Приглашения` (`do_invites` = `part_hh.invites_io.show_invites(ctx, cb.message)`, как `/invites`), `⚙️ Настройки HH ▸`
  (`p_hh_set`, `_hh_set_kb`: порог HH, лимит/день, скрининг фон, няня фон, «🤖 Автопилот HH: не реализован»). **С 07.11 `auto_hh` ничего не переключает и
  не пишет overrides** — только алерт «отклики всегда требуют подтверждения» (runner флаг не читает; поле
  `general.autopilot.hh` в конфиге сохранено под будущий автоотклик).
- **⚙️ Настройки** (`_main_kb`, `/settings`, `open`/`menu`) — ТОЛЬКО общее для аккаунта/профиля: 👥 Профили ·
  👔 Роли · 🖥 Формат · 📄 Настройка по CV (`do_onboard` → `part_onboard.start_onboard`, тот же старт, что `/onboard`) ·
  📌 Отложенные (`do_deferred`, единый HH+TG) · ⏳ Пропущенное (`do_noreact`, 10.11 → `core.daily_summary.start_no_reaction`, те же карточки «без реакции», что были кнопкой сводки) · 🧠 LLM · Закрыть.
- **Back-таргеты:** подменю порогов/лимита возвращают в свой раздел (`_preset_thr_kb(back=)`, `_lim_kb(back=)`);
  тумблеры перерисовывают свой раздел (`p_hh_set`/`p_tg_set`/`p_tg_disc`).
- **Совместимость:** все старые `set:*` (`menu`, `screen`, `thr_menu`, `lim:*`, `auto_*`, `tg_*`, `p_screen`, `p_nanny`…)
  продолжают работать — в чате остаются старые сообщения. Регресс-тест `tests/test_panel_menu.py` обходит ВСЕ
  клавиатуры и проверяет, что каждый `set:`-колбэк обрабатывается в `on_cb`.
- Нативное меню команд Telegram (`main.py set_my_commands`) — только `/panel`; прочие команды работают текстом.

## Команды/функции
- **`core/catalogs.py` (хелпер меню «👔 Роли»/регионов):** `added_roles()` — роли, добавленные `/addrole` (`data/catalogs.json`; зашитых ролей владельца НЕТ с 13.11, #126); `areas()` — дефолты регионов + добавленное;
  `add_role`/`add_area` — дописать; `all_hh_roles`/`all_hh_areas` — справочники `api.hh.ru/professional_roles` и `/areas`
  (сеть; сбой → «Не удалось получить справочник… Позже»); `search_roles`/`search_areas(query, limit=8)` — поиск для `/addrole` (выбор кнопкой, без знания ID). Пустой результат `search_roles` → `search_roles_nearest` = чистая `nearest_roles(query, roles)`: ближайшие роли по ОСНОВЕ слова (общий префикс ≥ `NEAREST_MIN_PREFIX`=5 букв по границам слов, не подстрока) + подсказка «У HH роли укрупнённые: ищи общим словом (например «<слово из найденной роли>»)»; нет и ближайших — прежний текст + та же подсказка (15.11, находка партнёра #20).
- **«🖥 Формат» удалён (#148 п.5, 13.11):** формат работы — только `scoring.format_preference` профиля; `hh.search.schedule` и
  `tg_monitor.filter.require_remote` остались в конфиге для совместимости старого yaml, но формат не решают.
- **«👔 Роли» — ПЕР-ПРОФИЛЬНОЕ** (по сути роли поиска HH `professional_role`; подпись без «HH» — решение юзера 07.11) (гейт по непустому `c.resumes`, НЕ по `ctx.app.profiles` — чтобы
  онборженный `profile.local`-биндинг тоже правился из меню и совпадал с `build_hh_search`): пикер
  профиля → роли (`roleb:`) + порог биндинга (`thrp:`/`thrpset:`), персист всего `resumes` в overrides
  (`set_override(["resumes"],…)`). Показываются **роли биндинга** (`effective_roles`, без наследования глобальной базы — #148 п.2/9, 14.11):
  пустой биндинг = ни одной галочки; снятие всех → тост «Все сняты → профиль не ищется на HH». Чекбоксы — `_role_items` = добавленные `/addrole` ∪ выбранные (названия выбранных —
  из справочника HH). Счётчик профиля = эффективное число.
  `/addrole` без выбранного профиля (`pickrole:`, в глобальный `hh.search.professional_role`) — только single-режим; при `resumes` (14.11)
  отвечает подсказкой выбрать профиль: `ROLES_PATH_HINT` = /panel → ⚙️ Настройки → 👔 Роли → профиль (тест сверяет путь с кнопками `_panel_kb`/`_main_kb`).
  Добавление роли из редактора (`addbp:`→`pickroleb:<key>:<rid>`) пишет в БИНДИНГ, не в глобальные роли
  (стейл-таргет `_role_add_target` сбрасывается при входе в пикер/редактор и после `pickroleb`). Пустой
  `c.resumes` → прежнее глобальное меню ролей.
- **«👥 Профили» (шаг 9 + Edit)** — добавление/удаление/**редактирование** профиля. Роутинг: callback-экшены
  `prof`, `profadd`, `profdel`, `profdel:<key>`, `profdelok:<key>`, **`profedit`, `profedit:<key>`,
  `profedit_title:<key>`, `profedit_headline:<key>`, `profedit_hh:<key>`** (07.11) в `on_cb` делегируются в `part_onboard`
  (`profile_menu`/`start_profile`) — сама логика и FSM живут там (см. [part_onboard](part_onboard.md)).
- **«📌 Отложенные» (`do_deferred`) — в ⚙️ Настройках** (с 07.11; раньше в HH-субпанели) →
  `part_hh.runner.show_deferred` (таск в `_bg_tasks`). Дублирует команду `/deferred`.
  Settings_menu держит только пункт меню + диспетчеризацию.
- `/panel` (и `/menu`) — единая панель: все действия кнопками (нативное меню Telegram ведёт сюда).
- `/addrole <слово>` — добавить `professional_role` HH (поиск по справочнику `core/catalogs`).
  (`/addarea` УДАЛЁН в шаге 8 — страна производная.)
- `/autodiscover` — вкл/выкл авто-дискавери каналов.

- **`_hh_on_first_role(ctx)` (#177, 2а):** после добавления роли в профиль (`pickroleb:` — /addrole, и `roleb:` — галочка в «Ролях»; снятие галочки не трогает) включает фон HH (`hh.screen_enabled`), если ключа нет в `data/overrides.yaml` (пользователь не трогал) и фон сейчас выключен (`sources_autoenable.should_enable_hh_on_role`); подтверждение — `HH_ON_NOTE` «Фон HH включён…» (у галочки отдельным сообщением). Повтор и явный `false` пользователя — не трогаются.
- **`_source_off(ctx, cb, source)` (#177):** кнопка «Выключить …» из итогового сообщения после первой анкеты (`set:srcoff:hh|disc|li`;
  ключи — `core.sources_autoenable.SOURCE_KEYS`): явно выставляет `false` в живом конфиге и `data/overrides.yaml`, убирает свою кнопку.
  Неизвестный источник → «Кнопка устарела».

## Инварианты-грабли
- **Оверрайды идемпотентны и отделены от `config.yaml`** — меню не переписывает YAML с комментариями,
  а кладёт слой `data/overrides.yaml` (мёржится в `load_app` поверх config + config.local).
- **Часть правок требует рестарта** (напр. смена LLM-провайдера строит клиент в `main`): предупреждать.
- `/addrole` валидирует по справочнику (`catalogs`), а не пишет произвольную строку — иначе HH-поиск
  уйдёт в пустоту.
- Все команды под owner-гейтом `Notifier` (middleware) — отдельной проверки прав не требуют.

- **Автопилот TG — функции режима (#150 К4, 15.11):** `tg_autopilot_mode(cfg)` (off/shadow/on; старый флаг `tg_outreach` = on),
  `set_tg_autopilot_mode(cfg, mode)` (живой cfg + `set_override`), `cycle_tg_autopilot(cfg)` (кнопка `auto_tgout`: выкл → тень → вкл),
  `enable_tg_shadow(cfg)` (только из off; не понижает «вкл»; зовёт и анкета — `form_flow._shadow_on`).
- **Авто-пинг TG (#116):** `cycle_tg_autoping(cfg)` (кнопка `auto_tgping` в «⚙️ Настройки TG», под порогом автопилота: выкл → тень → вкл → выкл; `general.autopilot.tg_autoping_mode` в живом cfg и `set_override`); стоп-кран `/autopilot_off` гасит и авто-пинг.

## Связи
- **Зовёт:** `core/config.set_override` (+ пути `data/overrides.yaml`), `core/catalogs` (справочники
  ролей/стран), `ctx.notifier` (кнопки/меню), `ctx.app.cfg` (текущие значения).
- **Кто зовёт:** `main.py` (`settings_setup(ctx)`). Делит панель с `diagnostics` (кнопки `/stop`/`/resume`,
  очередь каналов `show_onboard`/`show_onboard_status`/`show_cleanup`) и `part_onboard` (`start_onboard`,
  `profile_menu`/`start_profile`).
