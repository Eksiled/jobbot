# core/context.py (+ main.py) — спина: AppContext и точка входа

## Назначение
`AppContext` — единый контейнер зависимостей + рантайм-состояния, который `main.py` собирает и
передаёт каждой части. Каждая часть реализует `async def setup(ctx: AppContext) -> None` и в нём
регистрирует задачи в `ctx.scheduler` и/или хендлеры в `ctx.notifier.dp`.

## AppContext — поля
- **Зависимости:** `app` (конфиг+профили) · `db` · `notifier` · `textgen` (`None`, если провайдер не
  сконфигурен → только keyword-фильтр) · `scheduler` (APScheduler) · `log` · `run_id` (uuid прогона).
- **Telegram-рантайм (ставит `part_tg_monitor`):** `tg_client` (Telethon) · `tg_pause`/`tg_resume`
  (снять/вернуть обработчик) · `tg_add_channel`/`tg_remove_channel` (подписка+горячее добавление /
  отписка+пруннинг) · `tg_backfill` · `do_stop`/`do_resume` · `monitoring_active`.
  **Очередь онбординга каналов (07.11):** `tg_onboard_join` (join+mute+archive → `JoinResult`) ·
  `tg_cleanup_channel(username, leave, dialogs)` (стоп чтения + отписка для `/cleanup`) · `tg_onboard_lock`
  (`asyncio.Lock` — сериализует join/pull/cleanup) · `tg_cleanup_task` (идущая очистка, защита от двойного
  запуска) · `tg_onboard_listen` (добавить в live-хендлер) · `tg_dialogs_cache`/`tg_dialogs_cached_at` (TTL-кэш
  индекса диалогов). · `tg_unlisten_channel(username, leave)` (`/unlisten` и автоснятие ручной отписки) · `tg_unsubscribe_checked_at`
  (время последней завершённой проверки ручных отписок).
- **HH-рантайм:** `hh_pending` — id → карточка выдачи, собранная, но не обработанная из-за лимита батча скрининга (только в памяти, #279; кап `runner._HH_PENDING_MAX`=500) · `hh_pending_key` — URL поиска, под который собрана очередь (сменился → очередь сброшена) · `hh_running` · `hh_stop_requested` — кооперативная остановка прогона из `/stop`
  (part_hh проверяет между вакансиями). **Резолв id резюме (авто-резолв):** `resume_ids` (ключ биндинга →
  резолвнутый hh_id из живого списка HH) · `hh_resume_ids_resolved` · `hh_resume_ids_attempts` (кап попыток;
  ставит `part_hh.ensure_resume_ids`, имеет приоритет над конфиг-`hh_id`).
- **Анти-бан:** `tg_flood_until` (monotonic-дедлайн паузы авто-подписок по FloodWait) · `tg_resolve_gate` (единый гейт резолвов, лениво через `core.resolve_gate.gate_of`, см. `resolve_gate.md`).
- **Фоновые петли:** `background_tasks`/`background_status` — именованные, трекаются и
  перезапускаются после необработанного сбоя (см. `core/background`, `core/health`).

## main.py — что делает при старте (по порядку)
1. `setup_logging` → `load_app`; **гейт TG-секретов** (`TG_BOT_TOKEN`/`OWNER_TG_ID`) — без них останов.
2. `DB` → `Notifier` → `build_textgen(cfg.models, settings)` (фабрика провайдера) → `AppContext`.
3. `restore_flood_backoff` + `track_scheduler`.
   (`core/flood`: `set_flood_backoff(ctx, secs)` — общий бэкофф резолва/подписок + meta `tg_flood_until_utc`; с 10.11 пишет
   событие `action_log tg/flood_wait result='event'` для «⚠️ Сбои» сводки, сбой записи → WARN, бэкофф не ломается.)
4. **Восстановление прерванного:** `db.recover_interrupted_outbound()` — неоднозначные отклики НЕ
   повторяет авто, шлёт владельцу «проверь вручную» (класс B).
5. **Глобальный `set_exception_handler`** — проглоченные крэши asyncio-задач (баг B11) пишутся в лог
   И в Telegram (рейт-лимит 30 мин/тип, без спама).
6. `balance_setup` + `check_balance`; затем `diagnostics` → `settings` → `metrics` → `daily_summary` (в try/except) → `PARTS`
   (`part_onboard`, `part_tg_monitor`, `part_hh`, `part_habr`, `part_tg_outreach`, `part_linkedin`).
7. Прогрев LLM (только Ollama: initial + keepwarm 25 мин). Снапшот метрик (60 мин) + аномалии (cron 23:55).
8. `scheduler.start()` → `set_my_commands` (`/panel`,`/onboard`) → стартовое уведомление →
   `notifier.start_polling()` (блокирует). `finally`: shutdown scheduler + `stop_background_loops` +
   disconnect Telethon + `db.close`.

## Инварианты-грабли
- Регистрация части обёрнута в `try/except` с `log.exception` — падение одной части не роняет бот.
- `textgen is None` — легальное состояние (нет провайдера): потребители обязаны это пережить.
- Порядок `PARTS` значим: `part_tg_monitor` ставит рантайм-колбэки, которыми пользуются другие.

## Связи
- **Зовёт (main):** `core/config`, `core/db`, `core/notify`, `core/text_gen`, `core/diagnostics`,
  `core/settings_menu`, `core/metrics`, `core/anomaly_job`, `core/balance`, `core/flood`,
  `core/health`, `core/background`, все `part_*`.
- **Кто зовёт:** все части получают `ctx` в `setup`. БД — только через `ctx.db`.

## Скоринг v2 в тени (11.11)
- Поле `AppContext.scoring_v2_enabled: bool = False` — `True` только после успешной проверки конфигурации на старте
  (`core/scoring_v2_shadow_io.init_scoring_v2`, зовётся через `setup` из `main.py` сразу после `metrics_setup`, в
  `try/except` — сбой не мешает запуску). Читать через `getattr(ctx, "scoring_v2_enabled", False)`: тестовые/урезанные
  контексты без атрибута = v2 выключен. Ошибки конфигурации → WARN + одно уведомление владельцу, бот работает на v1.
  Описание — `scoring.md`, раздел «Скоринг v2 в тени».
- `AppContext.scoring_v2_disabled_profiles: frozenset[str]` (#148, 13.11) — профили, выключенные из v2 (неполные или с ошибкой
  в своём блоке); остальные профили считаются. `scoring_v2_invalid_profiles: dict[str, tuple[str, ...]]` — последние ошибки
  кривых профилей (уведомление при изменении). Ставит `init_scoring_v2`/`revalidate_scoring_v2`.

- **Флаг меняется и после старта (11.11):** `part_onboard` после перечитывания профилей зовёт
  `core.scoring_v2_shadow_io.revalidate_scoring_v2(ctx)` (до первой анкеты — профиля нет, `app.profiles` пуст и `app.profile` пустышка — WARN «профиль неполный» не пишется, 15.11) — `scoring_v2_enabled` переключается в обе стороны без рестарта.
