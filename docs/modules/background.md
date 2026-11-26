# core/background.py — супервизор долгоживущих asyncio-петель

## Назначение
Жизненный цикл фоновых задач: именованный запуск, трекинг прогресса и **перезапуск после
необработанного сбоя** (класс B — «тихий крэш» не теряется). Состояние живёт в
`ctx.background_tasks`/`ctx.background_status`.

## Публичные функции
- `start_background_loop(ctx, name, factory, retry_delay=30.0) -> Task` — запустить и трекать петлю.
  Идемпотентно: если задача с этим `name` жива — возвращает её (не плодит дубли). Оборачивает `factory`
  в супервизор `_run_supervised`.
- `stop_background_loops(ctx)` — отменить все, дождаться (`gather(return_exceptions=True)`), очистить реестр.
- `mark_progress(ctx, name, phase, *, delay, error)` — отметить РЕАЛЬНУЮ работу/чекпоинт (не таймер,
  делающий вид, что застрявшая задача жива). Пишет `phase`/`last_progress`/`next_run` в status.
- `background_sleep(ctx, name, seconds, phase)` — сон с одновременной отметкой прогресса.
- `call_with_timeout(awaitable, timeout)` (#300 / B115) — ждать не дольше `timeout`, даже если операция глушит отмену: по таймауту задачу отменяем и БРОСАЕМ (не ждём, исключение гасит колбэк) → `TimeoutError`. Чужая отмена задачи (реконнект Telethon, B86) → `ConnectionError`, отмена самого вызывающего — пробрасывается. Обёртка для КАЖДОГО фонового await Telethon.
- `collect_async(iterator)` — собрать async-итератор в список (чтобы `iter_messages`/`iter_dialogs` шли под `call_with_timeout`).

## Отложенный запуск до первого полного профиля (#150 К5, 14.11)
- `ctx.background_ready` (ставит `main.py` = `profiles_ready(app)` до setup частей; по умолчанию `True`) и реестр
  `ctx.background_deferred`. Пока `False`: `start_background_loop` задачу НЕ создаёт, кладёт `(factory, retry_delay)` в реестр,
  статус `"ждёт профиль"`, возвращает `None`.
- `defer_until_ready(ctx, name, callback)` — выполнить сразу, если готово, иначе отложить (так отложены живой обработчик постов и
  стартовый догон `part_tg_monitor`, джобы `tg_health`/`tg_pulse`/`tg_retry`/`tg_replies`/`tg_outreach_autopilot`, ежедневная сводка).
  Корутина → `create_task` с ссылкой и WARN при сбое.
- `release_deferred(ctx) -> bool` — один раз: если уже готово или полного профиля всё ещё нет → `False`; иначе
  `background_ready=True`, запускает всё отложенное по порядку (сбой одного — WARN, остальные идут), чистит реестр. Зовёт
  `part_onboard._reload_profiles` после записи профиля → фон поднимается без перезапуска. Обратно (удалили все профили) фон не
  гасится. `stop_background_loops` чистит и реестр.
- Сбой отложенного запуска (исключение или упавшая корутина, напр. стартовый догон TG) — WARN и повтор с бэкофом
  30 с → ×2 до 15 мин, до `RETRY_ATTEMPTS=5` попыток, потом алерт в Telegram; задачи повторов в `ctx.background_retry_tasks`,
  `stop_background_loops` их отменяет. Успешные не повторяются.
- `refresh_profiles_ready(ctx) -> bool` — кэш готовности `ctx.profiles_ready_cached` (`onboard_gate.profiles_ready`): считается
  на старте (`main.py`) и в `part_onboard._reload_profiles`; middleware блокировки, `/status` и `/start` читают кэш —
  `missing_fields` не гоняется на каждый апдейт, WARN про сломанный профиль — раз на пересчёт.

## Инварианты-грабли
- **`_run_supervised` ловит `Exception` → лог + Telegram-алерт + рестарт** через `retry_delay`; НЕ
  трактует падение как штатное завершение. `CancelledError` при `current_task().cancelling() > 0`
  означает остановку и пробрасывается; чужой `CancelledError` считается сбоем: лог WARNING с traceback,
  алерт и рестарт. Отмена во время ожидания рестарта тоже устанавливает `stopped`.
- Даже «штатный» выход `factory()` считается неожиданным (`"exited unexpectedly; restarting"`) — петли
  не должны завершаться сами.
- `status["restarts"]` растёт — виден в `/health` (`core/health`), чтобы заметить флаппинг.
- Алерт об упавшей задаче сам в `try/except` — сбой нотификации не роняет супервизор.

## Связи
- **Зовёт:** `ctx.notifier.send` (алерт), `ctx.log`.
- **Кто зовёт:** части, поднимающие петли (`part_tg_monitor` discovery/screen, `part_tg_outreach`
  autopilot и т.п.) — через `start_background_loop`; `main.py` (`stop_background_loops` в shutdown);
  `core/health` читает `background_status`.
