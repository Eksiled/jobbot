# part_habr — Хабр Карьера как источник вакансий (read-only, 09.11)

## Назначение
Фоновый сбор удалённых вакансий с career.habr.com из открытого фронтенд-JSON (без логина) →
фильтр по специализации (divisions) → описание из HTML-страницы вакансии (JSON-LD `JobPosting`) →
тот же мультипрофильный LLM-скоринг, что у HH → карточка владельцу. **Отклик — руками** (на Хабре нужен
логин; автоотклика нет). Ценность — профиль `pm_hrtech` (PM/продукт; HR на Хабре почти нет). **Включено по
умолчанию** (#186, 16.11: `habr.enabled=true`; ручное `false` в `data/overrides.yaml` уважается; до первого полного профиля фон ждёт, как остальные
— `core.background` «ждёт профиль»). Кнопка вкл/выкл — `/panel → 🟪 Хабр ▸` (`settings_menu._habr_view`, `p_habr_toggle`: флип + `set_override`, без рестарта — `habr_loop`
перечитывает флаг каждый круг). Первая анкета — Хабр в «🔌 Что бот включил сам» (`core.sources_autoenable.HABR`) с кнопкой «Выключить Хабр»; роли HH, специализации и
проба сети не нужны. Пустой `habr.divisions` (дефолт) → специализации подбираются по `target_roles` профилей (`divisions.effective_divisions`, ниже); не подобрались — фильтра нет, отсев только скоринг профилей. Заданные вручную не трогаются.

Решения пользователя 09.11: опрос раз в 6 ч (джиттер ±20%, только в `habr.hours`); специализации PM + продукт + HR;
описание дочитываем со страницы; карточка «🔗 Открыть» (URL-кнопка) + «📌 Отложить» + «👎 Не интересно»
(отложенные с 11.11 показываются в `/deferred` отдельным блоком — см. `part_hh.show_deferred`); своя таблица `habr_vacancies`; кросс-дедуп с HH —
**помечать, не скрывать**.

## Под-сервисы
### `logic.py` — чистое (без I/O), тесты `tests/test_habr_logic.py`
- `HabrVacancy` (dataclass) · `parse_list(payload, base_url)` — терпимый парсинг элементов списка (без id/title →
  пропуск; `remote = remoteWork is not False` — запрос и так `remote=true`) · `parse_meta(payload) -> (page, total)`.
- `division_matches(vac, wanted)` / `normalize_division` — **структурное точное** совпадение нормализованных названий
  специализаций (casefold, ё→е, тире), НЕ подстрока (класс A).
- `parse_vacancy_page(html) -> str|None` — описание из `<script type="application/ld+json">` с `@type: JobPosting`
  (в т.ч. список/`@graph`), HTML → текст. Нет/пусто → `None`.
- `norm_key(company, title)` (реэкспорт из `core/vacancy_key`) — ключ кросс-дедупа с HH.
- `is_fresh` (нет даты → свежая, не отсекаем на неизвестном) · `scoring_text` (поля + описание, кап 8000) ·
  `format_card(vac, info, hh_status, v2_score=None, v2_warnings=())` (стиль HH-карточки, «🟪 Хабр: … — мэтч N%», при int `v2_score` — «🧪 v2: N%» и под ней предупреждения v2 (12.11), строка «⚠️ Похоже, есть на HH
  (статус: …)», кап 3500 с сохранением ссылки) · `next_sleep_seconds` · `is_transient_analysis`.

### `client.py` — HTTP (stdlib `urllib` в `asyncio.to_thread`, таймаут 20 с, браузерный UA, без личных данных)
- `fetch_list_page(base_url, page, per_page, remote_only=False)` → `GET /api/frontend/vacancies?type=all[&remote=true]&per_page&page`;
  `remote=true` и отсев `not vac.remote` — только если ВСЕ полные профили remote_only (`core.scoring_v2.all_remote_only`, #148 п.5), иначе формат
  режет `format_accepting_profiles` по профилям.
- `fetch_vacancy_html(url)` → `GET /vacancies/<id>`; 404/410 → `""` (вакансия снята).
- `HabrUnavailable` — 429/5xx/403/таймаут/сеть/битый JSON: **транзиент**, проход прерывается, ничего не помечается
  отрицательно (класс B).

### `divisions.py` (#186, 1б) — подбор `habr.divisions` по ролям профиля
- Справочник — `config/habr_divisions.json` (снимок страницы career.habr.com/vacancies: `{id, group, title}`, 174 специализации без скрытых; обновление — `scripts/refresh_habr_divisions.py`; `parse_groups(html)`, `load_catalog()` → None при сбое).
- `select_divisions(target_roles, textgen, catalog)` — LLM по образцу `core.onboard.select_hh_roles` (id из справочника; выдуманный id/мусор → None). `[]` = «ничего не подходит», None = не удалось (класс B). `parse_selection` — чистый разбор.
- `effective_divisions(ctx)` — для прохода: ручные `habr.divisions` как есть; иначе роли всех профилей (`profile_roles`) → кэш `ctx.db` meta `habr_divs:<хэш ролей>` (пишется только ответ модели; сбой не кэшируется, следующий проход пробует снова) → иначе `[]`. `cached_divisions(ctx)` — то же без вызова модели (для экрана `/panel → Хабр`).

### `runner.py` — оркестратор
- **#142 (13.11):** сразу после разбора описания, ДО гео и LLM — `core.relocation.office_cut(title + описание)` (НЕ `scoring_text`:
  тот подставляет «Удалённо» из флага API) → `filtered`, счётчики `filtered` + `office_cut`, если формат не принимает ни один профиль (правило 9а, `core.scoring_v2.format_accepting_profiles`;
  иначе оценка только принявших; после v2 режем, если не принимает победитель); после v2 у `matched` — повторно с
  `llm_format=v2.work_format` → `filtered`. Исключение — визовая поддержка/релокационный пакет. **Флаг API `remoteWork=true` = признак
  удалёнки (решение мейна 13.11): такая вакансия НЕ режется** (ни regex, ни LLM); pending создаётся только при remote=true, поэтому на
  практике отсев срабатывает лишь для строк с remote=false. Недоставленные `matched` (`habr_undelivered`) не перепроверяются — описания
  в строке нет.
- 12.11: перед LLM — `core.remote_geo.geo_eligible_profiles` (никого → `filtered`, счётчик `geo_cut`) и после оценки — языковой
  потолок `core.language_req.capped_analysis` (разбор нового победителя), см. `scoring.md`.
- `run_habr_pass(ctx) -> dict` (счётчики): страницы 1..`max_pages` (стоп на `totalPages`/пустой странице; ранний стоп
  «всё уже видели» убран — иначе прерванный проход терял глубокие страницы) → новые id: `filtered` только по явным
  признакам (archived, remoteWork=false, старше `max_age_days`, непустые divisions вне списка); **пустые divisions не
  пишутся** (переоценка в следующем проходе, счётчик `incomplete`) → `pending`. Сначала дослать недоставленные
  `matched`, затем до `max_details` `pending`: HTML → описание (нет → +попытка, на `max_attempts` → `failed`) →
  скоринг `core.scoring.score_profiles` + `textgen.analyze_vacancy` (нераспознанный ответ → +попытка; **исключение LLM
  → стоп обработки БЕЗ траты `attempts`, но +1 к `llm_errors` этой вакансии** (сбой провайдера и сбой на конкретной вакансии
  надёжно не различить — `text_gen` бросает `RuntimeError` в обоих случаях; поэтому щедрый кап `max_llm_errors`=6 ≈ 36 ч, затем
  терминальный `error` + WARN; очередь `pending` сортируется по `llm_errors ASC` → упавшая уходит в конец, poison pill не блокирует)) → порог `scoring.threshold_for_key` (как HH) → `matched`
  (карточка) / `below`. `textgen is None` → WARN, pending остаются. Пауза `request_pause` между ВСЕМИ HTTP-запросами,
  модульный `asyncio.Lock` (один проход). INFO-лог `[habr] unmatched divisions: …` — для сверки дефолтного списка
  специализаций на первом живом прогоне. Итог → `action_log` (`habr`/`pass`).
- `habr_loop(ctx)` — фон (`core.background`): старт через 120 с; выключено/мониторинг на паузе → 10 мин; вне часов →
  15 мин; иначе проход и сон ~6 ч; сбой → 30 мин.
- `habr_card(ctx, row)` (11.11) — текст карточки из строки БД (`format_card` + v1 из `analysis_info`/`best_score`, строка v2
  из `match_scores`, пометка HH-дубля); общий для `_deliver` и `/deferred`, чтобы карточки не разъехались.
- `habr_card_minimal(row)` (11.11) — запасная карточка БЕЗ разбора JSON («🟪 Хабр: <title> (#id)», компания, ссылка) для
  `/deferred`, когда `habr_card` падает на битой строке: вакансию всё равно можно отметить/убрать, а не держать вечно.
- `card_kb(habr_id, url, scores=None)` — клавиатура карточки; при v2 у победителя (`scores` — разобранный `match_scores`) третий ряд — «🧪 разбивка v2» (`v2b:habr:<id>`).

### `card_state.py` (12.11, #5) — кнопки исходной карточки после действия из `/deferred`
- kv-ключ **`habr_card:<habr_id>`** → `message_id` доставленной карточки (чат всегда владельца — `notifier.owner_id`). Без миграции.
- `remember_card(ctx, habr_id, message_id)` — из `_deliver` после `notifier.send` (он возвращает `message_id`); перечитывает статус и,
  если он уже финальный (не `matched`/`deferred` — гонка с кликом по карточке), сразу стирает ключ. Сбой — WARN, доставку не ломает.
- `final_card_markup(url)` — ЕДИНАЯ финальная разметка «🔗 Открыть» (нет url → `None`, кнопки убираются); её же использует прямой клик.
- `forget_card(ctx, habr_id)` — `db.delete_meta`; зовётся при финальном статусе (прямой клик applied/skip, после `refresh_card`).
- `refresh_card(ctx, habr_id, url)` — из `/deferred` после applied/decline: ключа нет (карточка до 12.11/уже стёрт) → молча; битый id →
  стереть; иначе `bot.edit_message_reply_markup(owner_id, message_id, final_card_markup(url))`; любая ошибка (удалено/старое/«not
  modified») → WARN, без исключения; ключ стирается в любом случае. «📌 Отложить» исходную карточку не трогает.

### `__init__.py`
- `habr_mark(ctx, ident, action, allowed_from)` (11.11) — ЕДИНЫЙ переход статуса для `habrdefer`/`habrskip`/`habrapplied`:
  атомарный `db.habr_set_status` из `allowed_from` + метрика `habr/deferred|declined|applied_manual` (сбой метрики — WARN).
  Зовут колбэк карточки и блок Хабра в `/deferred` (там `allowed_from=('deferred',)`). False = статус уже другой.
- `HABR_DEFERRED_OPTIONS` — варианты триажа в `/deferred`: `applied` «✅ Откликнулся вручную» / `defer` «📌 Отложить» / `decline` «👎 Не интересно».
- `habr.divisions` по умолчанию ПУСТО = без фильтра по разделам (#148 п.5, 13.11; список под владельца убран — свои разделы в `config.local`);
  `missing_default_divisions` и предупреждение о «пропавших дефолтах» удалены.
- `setup(ctx)` — колбэки `habrdefer:<id>` (`matched`→`deferred`), `habrskip:<id>` (`matched|deferred`→`declined`) и
  `habrapplied:<id>` (11.11, «✅ Откликнулся вручную»: `matched|deferred`→`applied` — новое значение TEXT-статуса, без
  миграции; повтор → «Уже отмечено как отклик»; `action_log` `habr/applied_manual`)
  через атомарный `db.habr_set_status`; id валидируется строгим regex (`parse_habr_callback`); после skip/applied на карточке
  остаётся только «🔗 Открыть», после defer — «🔗 Открыть» + «✅ Откликнулся вручную» (отложенную можно отметить и
  из `/deferred`). Статус `applied` считается в `habr_matched`, «по ссылке» (сводка, по
  `updated_at`) и воронке (`applied_by.habr`, по `created_at`). Запуск фон-петли `habr`.
  При включённом Habr предупреждает в логе и одним уведомлением о дефолтных специализациях, отсутствующих в настроенном списке: overrides заменяет список целиком. Ошибка отправки не прерывает запуск.

## Инварианты-грабли
- **Класс B:** сеть/HTTP/LLM-сбой ≠ вердикт. `below`/`filtered` ставятся только по реальному результату/признаку.
- **Анти-бан:** ≤ `max_pages` + `max_details` запросов за проход (дефолт 4 + 15), пауза 4–9 с между запросами, раз в ~6 ч.
- **Доставка at-least-once:** `delivered_at` ставится после `send`; крэш между ними → карточка повторится (осознанно:
  лучше дубль, чем потеря).
- Дефолтный список `habr.divisions` — по разведке + догадка для HR-названий; **сверить по INFO-логу** на первом прогоне.
- Кросс-дедуп с HH только аннотирует карточку (статус ПОСЛЕДНЕЙ строки `hh_applications` с тем же ключом).

## Конфиг — `habr:` (`core/config.HabrCfg`)
`enabled` (true, #186) · `base_url` · `interval_hours` (6) · `hours` ([9,23]) · `per_page` (25) · `max_pages` (4) ·
`max_details` (15) · `request_pause` ([4,9]) · `max_age_days` (14) · `max_attempts` (3) · `max_llm_errors` (6) · `divisions`.

## Связи
- **Зовёт:** `core/scoring` (`score_profiles`, `threshold_for_key`), `core/text_gen` (`analyze_vacancy`), `core/notify`
  (`send` с клавиатурой), `core/db` (`habr_*`, `hh_status_by_key`), `core/background`, `core/timeutils`, `core/vacancy_key`.
- **Кто зовёт:** `main.PARTS` (после `part_hh`).

## Таблицы БД
`habr_vacancies` (habr_id UNIQUE; статусы `pending/filtered/matched/below/deferred/declined/gone/failed/error`; attempts, llm_errors;
match_scores/best_key/best_score/analysis_info; delivered_at; `outcome`/`outcome_at` — с 16.11 (#145), исход отклика через
`/responded habr:<id>`, ALTER в `_migrate`). Индекс `ix_habr_status` — в `_migrate`. Методы:
`habr_seen_ids`, `habr_insert`, `habr_pending`, `habr_undelivered`, `habr_count`, `habr_bump_attempt`, `habr_bump_llm_error`, `habr_save_score`,
`habr_mark_delivered`, `habr_set_status`, `habr_get`; read-only `hh_status_by_key` по `hh_applications`.

## Скоринг v2 в тени (11.11, кусок В)
- **Когда считается — на АНАЛИЗЕ, не на доставке:** в `run_habr_pass` после оценки v1, только при статусе `matched`
  (ниже порога → `below`, v2 не считается), ДО `habr_save_score`. Причина: `habr_save_score` пишет `match_scores` один раз
  (условие `status='pending'`), а карточка может доставляться позже из `habr_undelivered` — к тому моменту v2 уже лежит в
  строке, повторного LLM-вызова при повторной доставке нет.
- `_deliver` читает `match_scores` строки: `format_card(vac, info, hh_status, v2_score=None)` добавляет строку
  «🧪 v2: N%» второй строкой (только `int`), `card_kb` — кнопку разбивки. Сбой v2 → карточка как раньше.
