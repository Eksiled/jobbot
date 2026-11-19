# part_linkedin — LinkedIn как источник вакансий (read-only, гостевой режим, 12.11, M2 #14)

## Назначение
Фоновый сбор вакансий LinkedIn через гостевые HTTP-эндпоинты (без логина и cookie) → дочитывание описания → жёсткий фильтр
удалёнки по профилю → тот же мультипрофильный LLM-скоринг, что у HH/Хабра (v1 + v2 в тени) → карточка владельцу.
**Отклик — руками** (владелец залогинен в своём браузере); Easy Apply, коннекты и сообщения с аккаунта НЕ делаем (основной
аккаунт = главный проф. актив). **Выключено по умолчанию** (`linkedin.enabled=false`). Включает оператор своей установки сам (решение владельца 15.11): `/panel` → «🔗 LinkedIn ▸» → «📥 Сбор (фон)», или `linkedin.enabled: true` в `data/overrides.yaml`; на установке владельца — по слову владельца.
Разведка эндпоинтов — `docs/linkedin_guest_probe.md`.

Решения владельца 12.11: источник — гость (1а), позже возможен браузер с логином (1б) → источник = заменяемый слой;
удалёнка — жёстко по профилю (вариант Б, см. ниже), формат не указан → не отсекаем, пометка «❓ удалёнка не указана»;
гео Worldwide + European Union; компании из `eastern_roots_companies.xlsx` — отдельный следующий слайс; посты — отдельный слайс
под вторым аккаунтом LinkedIn (4б).

## Под-сервисы
### `source.py` — слой источника (I/O)
- `LinkedInVacancy` (dataclass: linkedin_id, title, company, company_slug, location, url `…/jobs/view/<id>/`, posted_at, salary) ·
  `LinkedInDetail` (description, salary, criteria, location).
- `LinkedInSource` (`typing.Protocol`): `search(keywords, location, posted_within, start) -> list[LinkedInVacancy]` и
  `fetch_detail(linkedin_id) -> LinkedInDetail | None` (None = вакансия снята, 404/410). **Зачем:** runner/logic знают только
  протокол → будущий `BrowserSource` (Playwright с логином, 1б/4б) встаёт без переделки.
- `GuestHttpSource` — stdlib `urllib` в `asyncio.to_thread`, таймаут 20 с, браузерный UA, без cookie/личных данных;
  `GET /jobs-guest/jobs/api/seeMoreJobPostings/search?keywords&location&f_TPR&start` и `GET /jobs-guest/jobs/api/jobPosting/<id>`.
  Крошечное тело (< 50 байт) = конец выдачи → `[]`.
- `LinkedInMarkupChanged(LinkedInUnavailable)` — непустая (>50 байт) выдача без челленджа и без единой разобранной карточки = вероятная
  смена вёрстки. Runner считает такие проходы подряд (kv `linkedin_markup_fail_streak`, сброс при любой разобранной странице); на 3-м —
  ОДНО уведомление владельцу в Telegram («проверь selectors.yaml»), флаг kv `linkedin_markup_alerted` не даёт повторять до сброса.
- `LinkedInUnavailable` — 429/5xx/403/999/таймаут/сеть/страница-челлендж: **транзиент** (класс B), проход прерывается, ничего не
  помечается отрицательно.
- `probe_guest_search(opener=urlopen)` / `classify_probe(status, body, network_error)` (#177) — ОДИН запрос гостевого поиска (тот же URL и
  заголовки, без логина, таймаут `PROBE_TIMEOUT`=10 с) для проверки доступности из сети пользователя; блокирующая — звать в потоке.
  Вердикт: `ok` (200; **429 = доступен**, временный лимит), `unreachable` (сеть/таймаут, 401/403/451/999, страница-челлендж),
  `unknown` (5xx и прочее — не вердикт). Зовёт `part_onboard/sources_flow` один раз после первой анкеты.
- `make_source(cfg)` — `cfg.source == 'guest'` → `GuestHttpSource`; иное → `ValueError` (точка подключения `BrowserSource`).

### `logic.py` — чистое (без I/O), тесты `tests/test_linkedin_logic.py`
- `parse_search(html)` — карточки выдачи (`<li>`, id из `urn:li:jobPosting:<id>`, без id/названия → пропуск, никогда не падает) ·
  `is_challenge_page(html)` (meta-refresh на linkedin.com без карточек — ответ анти-бота) · `parse_detail(html)` (описание
  `show-more-less-html__markup`, зарплата, критерии, локация; нет описания → None).
- `SELECTORS` — CSS-классы из `selectors.yaml` (секция `guest:`), битый/нет файла → встроенные дефолты + WARN. LinkedIn меняет
  вёрстку — правим YAML, не код.
- `work_format_of(vac, description)` → remote/hybrid/onsite/unclear: сначала `core.relocation.work_format(название+локация)` (сильный
  сигнал, «Recruiter (Remote, …)»); не ясно → описание через `core.relocation.work_format_signals` (все найденные категории): только remote →
  remote; remote вместе с hybrid/onsite → unclear (не режем, «❓»; иначе «Hybrid role; manage a remote team» = ложная удалёнка); без remote:
  hybrid → hybrid, только onsite → onsite; ничего → unclear.
- `parse_search_with_skipped(html) -> (vacancies, skipped)` — то же, что `parse_search`, + число карточек с id, но без названия/полей;
  `GuestHttpSource.search` пишет WARN при skipped > 0 (вёрстка поменялась → сверить `selectors.yaml`).
- `eligible_profiles` — удалена в #142 (13.11): фильтр по профилю заменён `core.relocation.office_format` + `core.scoring_v2.format_accepting_profiles` (правило 9а) в раннере.
- `parse_posted_within('r<секунды>') -> int|None` — окно поиска в секундах; runner пишет WARN, если полный цикл ротации
  (`rotation_cycle_hours(n_pairs, pages_per_query, max_pages, interval_hours)` = `ceil(пары / (max_pages // min(pages_per_query, max_pages))) × interval_hours`;
  курсор сдвигается только за целую пару, поэтому страниц на пару берётся не больше `max_pages`) длиннее окна (часть вакансий пропадёт — меньше запросов / больше `max_pages`).
  К запросу НЕ добавляется `remote`, если слово уже есть (`remote`, без регистра).
- `default_queries(profiles)` (объединение `target_roles` всех профилей, дедуп без учёта регистра) · `profile_locations(profiles, location_names)` (13.11, #137: локации поиска = объединение `relocation_ready` + `location_country` всех профилей через `effective_scoring`, имена через `location_names`, дедуп) · `remote_anywhere(*texts)` (явное «remote anywhere / work from anywhere / remote worldwide / anywhere in the world / location: worldwide / global remote», по границе слова) · `profile_country_set(profiles, cfg)` (целевые страны всех профилей через публичный `core.remote_geo.allowed_countries`, один раз за проход) · `location_in_profile_countries(location, allowed, resolver)` (три исхода: True — целевая страна / False — известная нецелевая / None — не распознано; страна = последний распознанный сегмент «Город, Регион, Страна», «United States» без учёта регистра и `US`/`USA` с учётом → США, так «Atlanta, Georgia, United States» ≠ Грузия) · `query_plan(queries, locations)`
  (декартово произведение) · `scoring_text` (кап 8000) · `format_card(vac, info, *, unclear_format, dup_status, v2_score, v2_warnings)`
  («🟦 LinkedIn: … — мэтч N%», «🧪 v2: N%» + предупреждения, «❓ удалёнка не указана», «⚠️ Похоже, уже есть: HH/Хабр (статус: …)»,
  строка «💰 з/п»: зарплата из выдачи, иначе со страницы вакансии (`detail_salary`), иначе из разбора LLM; кап 3500 с сохранением ссылки) · реэкспорт `norm_key`, `is_fresh`, `is_transient_analysis`, `next_sleep_seconds` из Хабра/ядра.

### `core/repeat_rule.py` — правило повтора (чистое, без I/O; B97/#180, тесты `tests/test_repeat_rule.py`; переиспользуется в #181)
- `is_repeat(a, b, *, window_days=7, min_words=8, min_overlap=0.8) -> True|False|None` — одна вакансия, опубликованная дважды. Порядок: компания (`company_slug`, иначе название) и позиция равны по словам → начало описания (множества слов, доля общих от меньшей подписи) → дата. Расхождение компании/позиции — уверенное `False` и без текста/даты; нет данных → `None`.
- `text_head(text, limit)` — подпись описания (первые `limit` слов, casefold, ё→е, без пунктуации); `words(value)` — слова строки.

### `runner.py` — оркестратор
- `run_linkedin_pass(ctx, source=None) -> dict` (счётчики pages/new/filtered/scored/sent/pending/errors/remote_cut/unclear + result):
  пары (запрос × локация), запросы = `cfg.queries` или `default_queries`, при `append_remote` к запросу добавляется слово `remote`
  (гостю фильтр `f_WT` НЕ работает — разведка). **Ротация:** курсор kv `linkedin_query_cursor` — проход начинает с курсора и берёт
  не больше `max_pages` страниц выдачи суммарно, курсор сдвигается на число обработанных пар. Новые id → `pending` (старше
  `max_age_days` → `filtered`). Сначала дослать недоставленные `matched`, затем до `max_details` `pending`: карточка (None → `gone`;
  нет описания → +попытка, кап → `failed`) → формат → **#142:** `core.relocation.office_cut(название+локация+описание, fmt=work_format_of)` — hybrid/onsite без визовой
  поддержки/релокационного пакета → `filtered`, `remote_cut`, если формат не принимает ни один профиль (правило 9а, `format_accepting_profiles`) → скоринг только
  принявших профилей (`score_profiles` + `analyze_vacancy`; нераспознанный ответ → +попытка; исключение LLM → `llm_errors`+1 и стоп,
  кап `max_llm_errors` → `error`) → потолок языка (`core.language_req.cap_profiles`, 12.11) → порог `threshold_for_key` → `matched` (+ v2 в тени `with_v2`) / `below`;
  формат пишется в строку. **Гео (12.11):** после фильтра удалёнки — `core.remote_geo.geo_eligible_profiles(..., location=vac.location)`;
  никого не осталось → `filtered`, `geo_cut`. **Охват поиска (13.11, #137):** `cfg.locations` пуст → локации = `profile_locations` + `Worldwide` (нет стран → только Worldwide + WARN). Вакансия, найденная только Worldwide-запросом (`search_origin != country`, в т.ч. NULL у старых строк), проходит, лишь если `location_in_profile_countries` или `remote_anywhere` (название/локация/описание); иначе `filtered` + `search_origin=scope_cut`, счётчик `geo_scope_cut` — ДО вызова LLM; если локация карточки — известная нецелевая страна и в названии/локации нет remote anywhere, отсечение ещё ДО запроса страницы вакансии (анти-бан). «anywhere in Spain / within Europe» — не anywhere. **#140 (13.11):** проверка страны — для ЛЮБОЙ выдачи: известная нецелевая страна карточки (или карточка и страница вакансии обе нецелевые) без remote anywhere → `scope_cut` (LinkedIn резолвит «Armenia» в город Armenia, Колумбия); нераспознанная локация у страновой выдачи проходит. Страна — `location_country(location, resolver)`: по ПОСЛЕДНЕМУ сегменту через запятую («Paris, Texas» → неизвестно, не Франция), без запятой — алиас в любом месте («Greater Hamburg Area» → Германия). Нераспознанная локация в ручном списке → WARN и для страновой выдачи отсечение по стране выключено на проход (Worldwide-правило остаётся). Целевые страны = страны профилей ∪ страны из ручного `linkedin.locations`. Порог доставки — свой `linkedin.min_match_score` (70), НЕ порог HH/резюме. Встреча из страновой выдачи → `linkedin_country_origin_many(ids)` (одним UPDATE на страницу): pending или `scope_cut` → `country` + обратно в `pending`. **Фильтр «1б» (12.11; #142 — без условия на профиль):** `office_cut(..., llm_format=v2.work_format, fmt=fmt)`: текстовый формат `unclear`, а v2 (факты LLM) говорит `office`/`hybrid`, и в тексте нет remote-сигнала (иначе «remote or hybrid» не режем) → `filtered` (только при `fmt == 'unclear'` и наличии LLM-формата; недоставленные `matched` из `linkedin_undelivered` не перепроверяются — описания в строке нет), счётчик `remote_cut_llm`, INFO «офис по разбору LLM»;
  v2 выключен / фактов нет / формат None → как раньше (карточка с «❓»). В итоге ручного прохода `remote_cut_llm` входит в «отсечено (офис/гибрид)».
  Пауза `request_pause` между ВСЕМИ HTTP-запросами, модульный `asyncio.Lock`. `LinkedInUnavailable` → стоп, результат `unavailable`,
  kv `linkedin_backoff_until` = сейчас + ступень `backoff_steps_hours` по счётчику подряд-недоступностей kv `linkedin_backoff_streak`
  (`backoff_hours_for(streak, steps)`: 2→4→8 ч, дальше последняя ступень; успешный проход с запросами сбрасывает счётчик в 0, #273). Сбой разбора
  вёрстки (`LinkedInMarkupChanged`) — не лимит: пауза = первая ступень, счётчик 429 не трогается, алерт о вёрстке как раньше; активный бэкофф
  проверяется и в начале прохода (результат `backoff`, 0 запросов).
  **Очередь (#273, 19.11):** в начале прохода `pending` старше `pending_stale_days` (по `posted_at`, нет/не разбирается — `created_at`;
  обе даты не разбираются → остаётся `pending`, класс B) → статус `stale` одним UPDATE (`is_stale_pending`, `linkedin_pending_ages`,
  `linkedin_mark_stale(ids)` — пачки по 500, один коммит); то же правило при вставке результата поиска. LinkedIn отдаёт `posted_at` датой без
  времени: такая дата сравнивается по календарным дням (`сегодня − дата > pending_stale_days`), день считается в часовом поясе `general.timezone` (`tz_of`), не в UTC; иначе разбор как полночь UTC старил бы
  вакансию до суток и край окна поиска сразу уходил бы в `stale`; полные метки — `now − t > дней`. Счётчик `stale` —
  НЕ отказ, в воронку/метрики не входит. Затем `pending > max_pending` → поиск в этом проходе пропущен (счётчик `search_skipped`,
  курсор не двигается), дочитывание идёт. `linkedin_pending` — сначала свежие (`created_at DESC`), чтобы карточки не отставали на дни.
  Курсор ротации сдвигается только за ПОЛНОСТЬЮ обработанные пары (оборванная лимитом `max_pages` пара — первая в следующем проходе);
  пустой список пар → WARN, поиск пропущен. Итог → `action_log` (`linkedin`/`pass`).
- Счётчики прохода включают `found` (всего карточек в выдаче за проход) и `matched` (подошло за проход) — для итога ручного запуска.
- `start_manual_pass(ctx) -> str` (12.11) — ручной проход вне расписания и вне `hours`, работает и при `enabled=false` (явная команда
  владельца), но с теми же лимитами/паузами/бэкоффом (тот же `run_linkedin_pass`). Идёт проход (`_LOCK`) или висит ручная задача (`_MANUAL_TASKS`)
  → «проход уже идёт»; активен бэкофф 429 → «пауза … до HH:MM», не запускает; иначе фон-задача (хендлер не ждёт прохода) и ответ «проход запущен…».
  По завершении — ОДНО сообщение «найдено · новых · подошло · отсечено (офис/гибрид)» (+ ошибки / остановка по ограничению с временем паузы);
  исключение → WARN + «ошибка ручного прохода». Зовут `/linkedin` и кнопка панели `do_li_run`.
- `run_linkedin_pass(..., skip_if_busy=True)` (так зовут и цикл, и ручная задача): если проход уже идёт — сразу `result='busy'` без запросов
  (иначе второй ждал бы `_LOCK` и сразу гнал лишний полный проход); цикл на `busy` спит 10 мин, ручной запуск пишет «проход уже идёт (фоновый)».
- `backoff_time(ctx) -> str|None` — конец активного бэкоффа в часовом поясе владельца (HH:MM), иначе None.
- `linkedin_loop(ctx)` — фон (`core.background`, имя `linkedin`): старт через 180 с; выключено/мониторинг на паузе → 10 мин; вне
  `hours` → 15 мин; активный бэкофф → сон до его конца (мин. 10 мин); после успешного прохода (kv `linkedin_last_pass_at`, пишется только
  при результате `ok`, в т.ч. ручного) не прошло `interval_hours` → сон до срока (`last_pass_due(last, now, interval_hours) -> (state, seconds)` — один разбор метки, не больше `interval_hours`;
  кривая метка → WARN и проход, метка в будущем (>60 с) → WARN, метка перезаписывается текущим временем и сон `interval_hours` — класс B, цикл не засыпает молча) —
  рестарт бота не даёт внеочередного прохода (#273); иначе проход и сон ~`interval_hours` (джиттер ±20%); сбой → 30 мин.
- `linkedin_card(ctx, row)` / `linkedin_card_minimal(row)` — карточка из строки БД (общая для доставки и `/deferred`) и запасная без
  разбора JSON. Кросс-дубль: `hh_status_by_key`, иначе `habr_status_by_key` по `norm_key` — **помечаем, не скрываем**.
- `card_kb(linkedin_id, url, scores=None)` — «🔗 Открыть» (URL) + «✅ Откликнулся вручную» (`liapplied:`), «📌 Отложить» (`lidefer:`)
  + «👎 Не интересно» (`liskip:`), при v2 — ряд «🧪 разбивка v2» (`v2b:linkedin:<id>`).

### `__init__.py`
- `linkedin_mark(ctx, ident, action, allowed_from)` — единый переход статуса (`lidefer` matched→deferred, `liskip` matched|deferred→
  declined, `liapplied` matched|deferred→applied) через атомарный `db.linkedin_set_status` + `action_log` `linkedin/deferred|declined|
  applied_manual`. Зовут колбэк карточки и блок LinkedIn в `/deferred`.
- `parse_linkedin_callback(data)` — строгий `fullmatch` `(lidefer|liskip|liapplied):[0-9]{1,20}`. `LINKEDIN_DEFERRED_OPTIONS` — триаж в `/deferred`.
- `setup(ctx)` — команда `/linkedin` (только владелец → `start_manual_pass`) и колбэки (только владелец), после действия на карточке остаётся «🔗 Открыть» (+ «✅» после defer); старт фон-петли.

## Инварианты-грабли
- **Класс B:** сеть/HTTP/челлендж/LLM ≠ вердикт; `filtered`/`below`/`gone` — только по реальному признаку.
- **Анти-бан:** ≤ `max_pages` + `max_details` запросов за проход (дефолт 6 + 15), пауза 6–12 с, раз в ~8 ч, бэкофф 2 ч на 429.
  429 ловили уже на 2-м запросе разведки — порог непредсказуем.
- **Класс A:** формат работы — регэкспы по границе слова (`core.relocation`), не подстрока.
- Гостю НЕ отдаётся ссылка на внешний ATS и нет поля «формат работы» — только текст.
- Доставка at-least-once (как Хабр): `delivered_at` после `send`.
- **Повтор в другой стране (B97, #180, 16.11):** LinkedIn публикует одну вакансию отдельным объявлением (свой `linkedin_id`) на страну. Перед отправкой `_deliver` сверяет строку с уже доставленными той же пары `norm_key` (компания+позиция) чистым правилом `core/repeat_rule.is_repeat`: компания и позиция равны по словам, начало описания (`desc_sig` — первые `dedup_text_words` слов, пишется при дочитывании карточки) совпадает на ≥`dedup_text_overlap` общих слов, `posted_at` (нет — `created_at`) различается меньше `dedup_window_days`. Повтор → статус `repeat`, карточка не шлётся, сноски нет. Нет данных (пустая/короткая подпись, нет даты, у старых доставленных строк нет `desc_sig`) → `None` → шлём (класс B). Гео-фильтр каждой страны работает как раньше (отсев — только на доставке).
- Старая таблица `linkedin_actions` (заглушка эпохи коннектов/Easy Apply) не используется этим модулем.

## Конфиг — `linkedin:` (`core/config.LinkedInCfg`)
`enabled` (false) · `source` ('guest') · `queries` ([] → из профилей) · `append_remote` (true) · `locations` ([] → страны профилей + Worldwide; непустой = ручной список) · `location_names` (EU→European Union, UAE→United Arab Emirates, Georgia→«Tbilisi, Georgia» — иначе LinkedIn берёт штат США, Armenia→«Yerevan, Armenia» — иначе город в Колумбии) · `min_match_score` (70, #140) ·
`posted_within` (None → окно выводится из `pending_stale_days`: `effective_posted_within` → 'r259200' при 3 днях, чтобы окно и срок устаревания не разъезжались; явное значение — переопределение; параметр `f_TPR`; повторы режет дедуп по linkedin_id) · `interval_hours` (8) · `hours` ([9,23]) · `max_pages` (6) · `pages_per_query` (1) ·
`max_details` (15) · `request_pause` ([6,12]) · `backoff_steps_hours` ([2,4,8], #273; заменил `backoff_hours`) · `max_pending` (45 — длиннее очередь → поиск пропускается) · `pending_stale_days` (3 — старше → `stale`; решение владельца «4б» 19.11) · `max_age_days` (14) · `max_attempts` (3) · `max_llm_errors` (6) · `dedup_window_days` (7) · `dedup_text_words` (60) · `dedup_min_words` (8) · `dedup_text_overlap` (0.8) ·
`proxy` (None, зарезервировано под браузерный источник). kv: `linkedin_query_cursor`, `linkedin_backoff_until`, `linkedin_backoff_streak`, `linkedin_last_pass_at`, `linkedin_markup_fail_streak`, `linkedin_markup_alerted`.

## Связи
- **Зовёт:** `core/relocation` (`work_format`), `core/scoring_v2` (`effective_scoring`), `core/scoring` (`score_profiles`,
  `threshold_for_key`), `core/scoring_v2_shadow(_io)` (`with_v2`, `v2_button_row`), `core/text_gen` (`analyze_vacancy`), `core/notify`,
  `core/db` (`linkedin_*`, `hh_status_by_key`, `habr_status_by_key`, kv), `core/background`, `core/timeutils`, `core/vacancy_key`,
  `part_habr.logic` (общие чистые хелперы).
- **Кто зовёт:** `main.PARTS` (после `part_habr`); `part_hh.runner.show_deferred` (блок LinkedIn); `core/scoring_v2_shadow_io`
  (разбивка v2 по `linkedin_vacancies`).

## Таблицы БД
`linkedin_vacancies` (linkedin_id UNIQUE; title, company, company_slug, location, url, posted_at, salary, work_format, norm_key;
статусы `pending/filtered/matched/below/deferred/declined/applied/gone/failed/error/repeat/stale` (`stale` — #273, устарела в очереди, не отказ); attempts, llm_errors; match_scores/best_key/best_score/
analysis_info; delivered_at; `detail_salary` — с 12.11, ALTER в `_migrate`, пишется при дочитывании карточки для любого исхода; `desc_sig` — с 16.11 (B97), начало нормализованного описания, ALTER в `_migrate`; `search_origin` — с 13.11, `worldwide`/`country`, ALTER в `_migrate`; `outcome`/`outcome_at` — с 16.11 (#145), исход отклика через `/responded li:<id>`, ALTER в `_migrate`). Индекс `ix_linkedin_status` — в `_migrate`. Методы: `linkedin_seen_ids`, `linkedin_insert`,
`linkedin_pending` (свежие первыми, #273), `linkedin_pending_ages`, `linkedin_mark_stale(ids)` (#273), `linkedin_undelivered`, `linkedin_count`, `linkedin_bump_attempt`, `linkedin_bump_llm_error`, `linkedin_save_score`
(+ work_format), `linkedin_mark_delivered`, `linkedin_set_status`, `linkedin_get`, `linkedin_deferred`, `linkedin_save_detail(id, salary, desc_sig)` (вместо `linkedin_save_detail_salary`), `linkedin_delivered_peers(norm_key, exclude_id)`, `linkedin_country_origin(id)` / `linkedin_country_origin_many(ids)` (13.11: строка pending или `scope_cut` увидена страновым запросом → `search_origin=country`, `status=pending`); `linkedin_save_score(..., search_origin=None)`; read-only `habr_status_by_key`.
