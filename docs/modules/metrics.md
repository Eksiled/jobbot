# core/metrics.py — воронка, дневные снапшоты, исходы (+ anomaly_job, balance)

## Назначение
Метрики пайплайна: воронка TG+HH, исходы откликов, response-rate по дням, durable-тренд (снапшоты с
тегом версии) и вехи итераций на таймлайне. Команды бота + периодический снапшот из `main`.

## Публичные функции / команды
- `snapshot_today(ctx)` — durable-снапшот дня в `metrics_daily` (тег версии); зовётся из `main`
  каждые 60 мин + стартово.
- `render_metrics(ctx) -> str` — текст: заголовок **🎯 Собесы** (всего / за 7 дней по `outcome_at` / офферы),
  воронка «показано → откликнулся (бот · руками · TG, из них руками — авто-детект трекером) → ответили → собес → оффер» + отдельно «👁 просмотрено ·
  ❌ отказы» (07.11: отказ и просмотр НЕ входят в «ответили»/response rate — решение юзера), корзина
  **🧺 Без реакции** (старше `metrics.no_reaction_days`; TG — только созданные не раньше `metrics.no_reaction_since`=01.11, до этого дайджесты были без кнопки отклика) + «🔇 тишина после отклика».
- **✍️ Письма по вариантам (09.11, P0 3 шаг 4)** — блок после «Всего за всё время» (`_fmt_letter_variants(db.letter_variant_stats())`,
  чистый): строка на вариант (`base`, `voice`, прочие, `None` = «до разметки»): отправлено · правил M (P% из K с парой) ·
  ответили (P%) · собес (P%); + «правленые vs неправленые: собес a/b vs c/d». Нет бот-писем → блока нет. Решения — по
  правкам юзера, A/B только фоном (выборка мала).
- `no_reaction_cutoff(now, days) -> str` — чистая: UTC-граница возраста для корзины «без реакции».
- `_fmt_headline`/`_fmt_funnel`/`_fmt_no_reaction` — чистые форматтеры; терпят старые снапшоты
  `metrics_daily` без новых ключей (выводят собесы из `outcomes.interview+offer`).
- `setup(ctx)` регистрирует: `/metrics` (воронка TG+HH, исходы, rate по дням) · `/responded <id>
  [reply|interview|offer|reject|viewed]` (отметить исход) · `/applied` · `/iter <label>` (веха итерации).
- `_local_day_bounds_utc` — границы локального дня в UTC (корректный суточный срез при TZ).

## Инварианты-грабли
- **Снапшот обёрнут в `try/except` с `log.exception`** (в `main`) — сбой метрик не роняет цикл.
- Суточные границы считаются по локальной TZ, а не наивным UTC-днём — иначе воронка «съезжает».
- Исходы (`mark_outcome`/`clear_hh_outcome`) идут через `core/db` атомарно.
- **`viewed` (просмотрено) ≠ ответ** (07.11): исход, не статус; в «ответили» = `reply+interview+offer`.
- **Корзина «без реакции» — ВЫЧИСЛЯЕМАЯ, статуса нет:** `deferred`/`declined`/`disliked`/`sent`/`skipped` = реакция,
  в корзину не попадают.
- Воронка HH показывает отдельный бакет **`отложено: N`** (`deferred`) — триаж-отмена не схлопывается с
  `declined`/`skipped` (разные вердикты не путать).

## Свёрнутые хелперы
- **`core/anomaly_job.py`** — `check_anomalies(ctx)`: cron 23:55, сравнивает воронку с историей;
  при просадке (напр. `min_scanned`/`consecutive_days` из `AnomaliesCfg`) шлёт алерт. Защита от
  «тихой деградации» (класс B): 0 вакансий N дней подряд — это сигнал, а не норма.
- **`core/anomalies.py`** — чистые правила: `evaluate(today, recent, cfg)` (вердикт по одному правилу; `None` = данных
  недостаточно, состояние алерта НЕ меняем — класс B) и `detect(today, recent, cfg)` → список сработавших. Зовёт `anomaly_job`.
- **`core/balance.py`** — `check_balance(ctx)` (старт) + `setup`: тянет остаток DeepSeek
  (`fetch_balance`/`parse_balance`/`format_balance`), алерт при низком пороге (~$2). Не нудеть сверх порога.

## Связи
- **Зовёт:** `core/db` (`funnel`/`interviews_since`/`no_reaction`/`save_daily_metric`/`mark_outcome`/`get_daily_metrics`), `ctx.notifier`.
- **Кто зовёт:** `main.py` (`metrics_setup` + снапшот-джоб + `check_anomalies` cron + `balance_setup`).
