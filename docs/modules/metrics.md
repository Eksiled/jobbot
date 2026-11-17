# core/metrics.py — воронка, дневные снапшоты, исходы (+ anomaly_job, balance)

## Назначение
Метрики пайплайна: воронка TG+HH, исходы откликов, response-rate по дням, durable-тренд (снапшоты с
тегом версии) и вехи итераций на таймлайне. Команды бота + периодический снапшот из `main`.

## Публичные функции / команды
- `snapshot_today(ctx)` — durable-снапшот дня в `metrics_daily` (тег версии); зовётся из `main`
  каждые 60 мин + стартово.
- `render_metrics(ctx) -> str` — (#116: после воронки строка «📨 Авто-пинги рекрутёрам: сегодня N · всего M» из `db.tg_ping_counts`) текст: заголовок **🎯 Собесы** (всего / за 7 дней по `outcome_at` / офферы),
  воронка «показано → откликнулся (бот · руками · TG, из них руками — авто-детект трекером · Хабр · LinkedIn (12.11)) → ответили → собес → оффер» + отдельно «👁 просмотрено ·
  ❌ отказы» (07.11: отказ и просмотр НЕ входят в «ответили»/response rate — решение юзера), корзина
  **🧺 Без реакции** (старше `metrics.no_reaction_days`; TG — только созданные не раньше `metrics.no_reaction_since`=01.11, до этого дайджесты были без кнопки отклика) + «🔇 тишина после отклика».
- **13.11 (#134) — время событий в `funnel`:** «Сегодня»/«По дням»/снапшот `metrics_daily` считают отклики по времени ОТПРАВКИ (HH `sent_at`, TG `outreach_sent_at`, Хабр/LinkedIn `updated_at` статуса `applied`), исходы/«ответили»/собесы/приглашения — по `outcome_at`; воронка поиска (увидено/релевантно/мэтч/показано/ниже порога/отложено) — по `created_at`. Раньше всё шло по дню НАХОДКИ вакансии → отклики из «📌 Отложенных»/«⏳ Пропущенного» падали в прошлые дни. Новые строки воронки: «🟦 Хабр: увидено → мэтч → откликнулся · LinkedIn: …» и «🧮 Все источники: увидено → мэтч → откликнулся → ответили → собес» (TG+HH+Хабр+LinkedIn) — «увидено» по TG = релевантные HR-вакансии (`tg.relevant`), не все посты (решение владельца 13.11); % ответов (response rate) — только в «Всего за всё время» (`_fmt_funnel(f, show_rate=True)`), в «Сегодня» без процента (ответы и отклики дня считаются по разным событиям); «Показано» включает мэтчи Хабра/LinkedIn. «Всего» (`funnel(..., all_time=True)`): TG «не интересно» += `outreach_status='declined'` без `user_feedback` (отказ из отложенных/пропущенного; метки времени нет → в дневные окна не идёт). С 16.11 (#145) исходы Хабр/LinkedIn ставятся через `/responded habr:<id>` / `/responded li:<id>` и входят в исходы воронки, `daily_summary_counts` и `interviews_since` (колонки `outcome`/`outcome_at` в обеих таблицах, `_MIGRATIONS`).
  **Единое «мэтч» (13.11, #134 п.1):** прошёл порог и доставлен владельцу, включая отложенные/отклонённые им — HH `status IN (matched, needs_manual, drafted, deferred, declined, sent)`, Хабр/LinkedIn `IN (matched, deferred, applied, declined)`; так же в сводке 09:30 (`habr_matched`/`linkedin_matched`/профили). Подтверждение HH-приглашения (`hh_confirm_invite`) обновляет `outcome_at` → собес датируется подтверждением. `APP_VERSION` = «0.3 (метрики по времени события)» — веха смены формулы на таймлайне (снапшоты `metrics_daily` до 13.11 — по старой формуле).
- **✍️ Письма по вариантам (09.11, P0 3 шаг 4)** — блок после «Всего за всё время» (`_fmt_letter_variants(db.letter_variant_stats())`,
  чистый): строка на вариант (с 17.11, #259: `axes` «три оси + манера», `axes_neutral` «три оси, нейтральный тон» — первыми, прежние `manner`/`neutral` ниже с «(прежние)»; с 17.11, #195: `manner` → «манера кандидата», `neutral` → «нейтральный тон»; затем исторические `base`/`voice` эксперимента 50/50 — как есть и исторический `tone` → «тон кандидата (прежний)» (метки `tone` больше не пишутся, старые строки не падают); `None` = «до разметки»): отправлено · правил M (P% из K с парой) ·
  ответили (P%) · собес (P%); + «правленые vs неправленые: собес a/b vs c/d». Нет бот-писем → блока нет. Решения — по
  правкам юзера, A/B только фоном (выборка мала).
- **09.11 (B78):** собесы = только ПОДТВЕРЖДЁННЫЕ (`interview`+`offer`); HH-приглашения без подтверждения — строка
  «приглашения HH: ⏳ ждут подтверждения · 📋 анкеты · ❌ автоотбивки» в воронке и «⏳ ждут подтверждения N» в заголовке.
  Ежедневная сводка: «собесы (подтверждённые)» + блок «⏳ HH-приглашений ждут подтверждения: N — /invites» (текущий тотал
  `db.invite_counts()`, считается в `collect` один раз; пустой день не делает непустым).
- `no_reaction_cutoff(now, days) -> str` — чистая: UTC-граница возраста для корзины «без реакции».
- `_fmt_headline`/`_fmt_funnel`/`_fmt_no_reaction` — чистые форматтеры; терпят старые снапшоты
  `metrics_daily` без новых ключей (выводят собесы из `outcomes.interview+offer`).
- `setup(ctx)` регистрирует: `/metrics` (воронка TG+HH, исходы, rate по дням) · `/responded <id>
  [reply|interview|offer|reject|viewed]` (отметить исход; id: HH vacancy_id, TG id строки, `habr:<id>` / `li:<id>` для Хабра/LinkedIn — префикс строго адресует источник, голый id только HH/TG, т.к. числовые id пересекаются, #145) · `/applied` · `/iter <label>` (веха итерации).
- `_local_day_bounds_utc` — границы локального дня в UTC (корректный суточный срез при TZ).

## 📊 Ежедневная сводка — `core/daily_summary.py` (09.11)
Одно сообщение в день (`metrics.daily_summary_time`=09:30, локальная TZ) за **вчерашний локальный день**; тумблер
`metrics.daily_summary_enabled` (конфиг, по умолчанию вкл). Зачем: set-and-forget без сводки = «бот молчит».
- **Чистое:** `profile_breakdown(score_jsons, habr_best_keys)` (победитель по `best_key_from_scores`) · `avg`/`fmt_delta(value, avg)`
  (↑/↓/= к среднему за 7 дн; нет истории → без дельты) · `is_empty_day(funnel, counts)` · `render_summary(data)` (блоки 📥 Нашёл ·
  📤 Сделано · ⏳ Ждут тебя · ⚠️ Сбои · 🆕 Новые каналы; нулевой блок не выводится; Habr — только при `habr.enabled`; строка «LinkedIn: N → мэтчей M» — только при `linkedin.enabled` (12.11, `profile_breakdown(..., linkedin_best_keys=())`); пустые сутки →
  «работал, новых 0» + ненулевые ⏳/⚠️/🆕) · `failure_lines(hh_blocked, tg_flood_until, now, tz, log, *, events=None)` (10.11, 1a: первой строкой
  «За вчера: FloodWait TG n · капча HH n · разлогин HH n · анализ LLM не распознан n · авто-отложено HH n» — фикс. порядок, только
  ненулевые, из `db.failure_event_counts`; затем ТЕКУЩЕЕ состояние пауз, время в локальной TZ; мусор в meta → WARN) · `should_send(now_local, hhmm, last_sent_date)`.
- **I/O:** `collect(ctx)` (вчера: `db.funnel` + `db.daily_summary_counts`; история −8…−2 дн. тем же способом — дельта откликов по
  времени отправки с обеих сторон) · `send_daily_summary(ctx, force=False)` (лок; текст собирается в `asyncio.to_thread`; meta
  `daily_summary_last` ставится ТОЛЬКО после успешной отправки и НЕ при `force`; сбой → `log.exception` + один алерт в сутки, meta
  `daily_summary_fail_alert`) · `summary_keyboard()` (с 10.11 только [📌 Отложенные] [📊 Подробно]) · `start_no_reaction(ctx)` (10.11: общий старт карточек «без реакции» — сбор в `to_thread` + таск `show_no_reaction`; зовут `dsum:noreact` и ⚙️ «⏳ Пропущенное») · `setup(ctx)`.
- `setup`: cron в `daily_summary_time` (timezone=`tz_of(cfg)`) + догон: interval 30 мин + разовый через 60 с после старта (бот был
  выключен в 09:30 → шлёт при подъёме; meta делает всё идемпотентным, рестарты не дублируют). Кнопки `dsum:deferred` (→
  `part_hh.runner.show_deferred`, таском — блокирует на триаже) · `dsum:noreact` (кнопка УБРАНА из клавиатуры сводки 10.11, колбэк оставлен для старых сообщений → `start_no_reaction`; 10.11: → `db.no_reaction_items` (до 15, лучший `match_score` первым) + `db.no_reaction()['total']` в `to_thread` → таском `part_hh.runner.show_no_reaction` — интерактивные КАРТОЧКИ, как `/deferred`; текстовый список `render_no_reaction_items` удалён; без LLM-перескора) · `dsum:metrics`
  (→ `render_metrics`). Команда `/summary` — сводка вручную (force).
- **Решения юзера 09.11:** окно = вчера целиком (сходится с /metrics «По дням»); догонять пропуск при старте; сбои — пока только
  текущее состояние пауз (meta `hh_blocked`, `tg_flood_until_utc`), запись СОБЫТИЙ FloodWait/капчи/разлогина в `action_log` —
  follow-up после свода hh-canary (она правит `part_hh/block.py`); «⏳ Без реакции» — новый список.
- «📌 Отложено» = текущий размер очереди (HH `status='deferred'` + TG `outreach_status='deferred'`), не событие дня: часть путей
  откладывания (`part_hh/runner.py`) не пишет `action_log`.

## Инварианты-грабли
- **Снапшот обёрнут в `try/except` с `log.exception`** (в `main`) — сбой метрик не роняет цикл.
- Суточные границы считаются по локальной TZ, а не наивным UTC-днём — иначе воронка «съезжает».
- Исходы (`mark_outcome`/`clear_hh_outcome`) идут через `core/db` атомарно.
- **`viewed` (просмотрено) ≠ ответ** (07.11): исход, не статус; в «ответили» = `reply+interview+offer`.
- **Корзина «без реакции» — ВЫЧИСЛЯЕМАЯ, статуса нет:** `deferred`/`declined`/`disliked`/`sent`/`skipped` = реакция,
  в корзину не попадают.
- Воронка HH показывает отдельный бакет **`отложено: N`** (`deferred`) — триаж-отмена не схлопывается с
  `declined`/`skipped` (разные вердикты не путать).

- **🧪 Тестовые записи смоука (`tg_vacancies.is_test=1`, 09.11) не считаются нигде:** `funnel` (через `_count`), `interviews_since`,
  `no_reaction`/`no_reaction_items`, `daily_summary_counts`, `letter_variant_stats` фильтруют `is_test=0` на уровне `core/db`.

## Свёрнутые хелперы
- **`core/anomaly_job.py`** — `check_anomalies(ctx)`: cron 23:55, сравнивает воронку с историей;
  при просадке (напр. `min_scanned`/`consecutive_days` из `AnomaliesCfg`) шлёт алерт. Защита от
  «тихой деградации» (класс B): 0 вакансий N дней подряд — это сигнал, а не норма.
- **`core/anomalies.py`** — чистые правила: `evaluate(today, recent, cfg)` (вердикт по одному правилу; `None` = данных
  недостаточно, состояние алерта НЕ меняем — класс B) и `detect(today, recent, cfg)` → список сработавших. Зовёт `anomaly_job`.
- **`core/balance.py`** — `check_balance(ctx)` (старт) + `setup`: тянет остаток DeepSeek
  (`fetch_balance`/`parse_balance`/`format_balance`), алерт при низком пороге (~$2). Не нудеть сверх порога.
  kv `deepseek_low_balance_alerted` = "1" — алерт уже отправлен (сбрасывается, когда баланс снова выше порога).

## Связи
- **Зовёт:** `core/db` (`funnel`/`interviews_since`/`no_reaction`/`save_daily_metric`/`mark_outcome`/`get_daily_metrics`), `ctx.notifier`.
- **Кто зовёт:** `core/daily_summary` (`render_metrics`, `no_reaction_cutoff`), `main.py` (`metrics_setup` + снапшот-джоб + `check_anomalies` cron + `balance_setup`).

Ежедневная сводка `core/daily_summary.py` включает режим автопилота, вчерашние отправки или статистику теневого сравнения и готовность к включению.
