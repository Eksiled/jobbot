# core/metrics.py — воронка, дневные снапшоты, исходы (+ anomaly_job, balance)

## Назначение
Метрики пайплайна: воронка TG+HH, исходы откликов, response-rate по дням, durable-тренд (снапшоты с
тегом версии) и вехи итераций на таймлайне. Команды бота + периодический снапшот из `main`.

## Публичные функции / команды
- `snapshot_today(ctx)` — durable-снапшот дня в `metrics_daily` (тег версии); зовётся из `main`
  каждые 60 мин + стартово.
- `render_metrics(ctx) -> str` — текст воронки/исходов/response-rate.
- `setup(ctx)` регистрирует: `/metrics` (воронка TG+HH, исходы, rate по дням) · `/responded <id>
  [reply|interview|offer|reject]` (отметить исход) · `/applied` · `/iter <label>` (веха итерации).
- `_local_day_bounds_utc` — границы локального дня в UTC (корректный суточный срез при TZ).

## Инварианты-грабли
- **Снапшот обёрнут в `try/except` с `log.exception`** (в `main`) — сбой метрик не роняет цикл.
- Суточные границы считаются по локальной TZ, а не наивным UTC-днём — иначе воронка «съезжает».
- Исходы (`mark_outcome`/`clear_hh_outcome`) идут через `core/db` атомарно.
- Воронка HH показывает отдельный бакет **`отложено: N`** (`deferred`) — триаж-отмена не схлопывается с
  `declined`/`skipped` (разные вердикты не путать).

## Свёрнутые хелперы
- **`core/anomaly_job.py`** — `check_anomalies(ctx)`: cron 23:55, сравнивает воронку с историей;
  при просадке (напр. `min_scanned`/`consecutive_days` из `AnomaliesCfg`) шлёт алерт. Защита от
  «тихой деградации» (класс B): 0 вакансий N дней подряд — это сигнал, а не норма.
- **`core/balance.py`** — `check_balance(ctx)` (старт) + `setup`: тянет остаток DeepSeek
  (`fetch_balance`/`parse_balance`/`format_balance`), алерт при низком пороге (~$2). Не нудеть сверх порога.

## Связи
- **Зовёт:** `core/db` (`funnel`/`save_daily_metric`/`mark_outcome`/`get_daily_metrics`), `ctx.notifier`.
- **Кто зовёт:** `main.py` (`metrics_setup` + снапшот-джоб + `check_anomalies` cron + `balance_setup`).
