# core/resolve_gate.py — единый гейт резолвов Telegram (#7, анти-бан)

## Назначение
Любой «сетевой» резолв (`client.get_entity(<юзернейм|id>)` = `ResolveUsername`/`GetUsers`) идёт ТОЛЬКО через гейт. Один процесс-широкий
замок, случайная пауза между любыми двумя резолвами, общий суточный бюджет и общий бэкофф по FloodWait: FloodWait одного места
тормозит все. Охранный тест `tests/test_resolve_gate.py::test_no_direct_get_entity_outside_gate` ловит прямой `client.get_entity(` в коде бота.

## Методы и зачем
- `decide(now, last_at, flood_until, used, interactive, limits, gap) -> Decision` — ЧИСТОЕ решение: `deny(flood|budget)` либо `go` с остатком паузы.
- `gate_of(ctx)` → `ResolveGate` (лениво на `ctx.tg_resolve_gate`); `gate.session(ctx, source)` — замок на критическую секцию
  (проверка кэша → `slot.get_entity(client, target)`); `resolve_entity(ctx, client, target, source)` — один резолв под гейтом.
- `Limits` (пороги из конфига через `limits_of(ctx)`) · `background_limit(cap, reserve)` (потолок фона) · `used_today(ctx)` (счётчик за локальный день).
- `can_resolve(ctx, source)` — предпроверка без сети/пауз (чтобы не резервировать под-бюджеты впустую, напр. `screen_candidates`).
- `is_permanent_resolve_error(e, username)` / `is_network_error(e)` — классификаторы (переехали из discovery; discovery реэкспортирует).
- Источники: `SRC_OUTREACH` (ручной, интерактивный), `SRC_MONITOR_SENDER`, `SRC_MONITOR_POOL`, `SRC_DISCOVERY`, `SRC_SIMILAR`, `SRC_ONBOARD`.

## Инварианты
- Отказ гейта — `ResolveDeferred(reason, retry_after)`, НЕ «юзернейма нет» (класс B): вызывающий откладывает, статус/вердикт не пишет.
  У него нарочно нет `.seconds` — `flood_seconds()` не примет отказ за FloodWait.
- Попытка считается в бюджет ДО вызова (сбойная тоже); счётчик — `meta tg_resolves:<начало локального дня UTC>` (переживает рестарт).
  Фон упирается в `daily_cap − interactive_reserve`, ручной аутрич — в `daily_cap`.
- FloodWait из резолва → `set_flood_backoff` (общий `ctx.tg_flood_until`) и исходное исключение летит вызывающему; пока бэкофф — все
  источники получают `ResolveDeferred(flood)` без сети. После паузы бэкофф/бюджет перепроверяются (за паузу мог прийти FloodWait).
- Сетевой вызов под замком ограничен `tg_resolve.call_timeout_seconds` (`wait_for`): таймаут = `TimeoutError` (transient, не вердикт), замок свободен.
- Приоритет: ручной резолв (`SRC_OUTREACH`) считается ждущим; фон не встаёт в очередь за замок, пока ждёт ручной (уже стоящие в очереди фоновые идут как есть — минимальная версия).
- Под замком гейта НЕ брать другие замки; под-лимиты источников остаются (`discovery.screen_resolve_daily_cap`, `tg_monitor.sender_resolve_daily_cap`,
  `discovery.startup_resolve_cap`) — гейт добавляет общий потолок поверх. `DISCOVERY_LOCK`/`tg_onboard_lock` — замки батчей, не резолвов.
- `get_me()` («Избранное») и `get_input_entity` по уже известной сущности/кэшированному peer — не резолв, мимо гейта.
- Скрипты `scripts/*` (catalog_collector, probe_hr_chats, dreamoffer_seed) — отдельные процессы со своим клиентом, гейтом не охвачены.

## Конфиг
`tg_resolve:` (`TgResolveCfg`) — `gap_seconds` [2, 4] · `daily_cap` 150 · `interactive_reserve` 30 (< `daily_cap`) · `call_timeout_seconds` 30 · `vacancy_retry_limit` 3 · `vacancy_retry_base_minutes` 30 (последние два — автопилот аутрича).

## Связи
Зовёт: `core/flood` (`flood_seconds`, `set_flood_backoff`), `core/timeutils`. Зовут: `part_tg_outreach._resolve`, `part_tg_monitor._resolve`/`_sender_username`,
`part_tg_monitor.discovery` (скрининг, `harvest_similar*`), `part_tg_monitor.channel_onboard_io` (join/pull).

## Таблицы
`meta`: `tg_resolves:<день>` (счётчик). Тесты — `tests/test_resolve_gate.py`; смоук — `scripts/smoke_251.py`.
