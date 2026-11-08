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
