# part_tg_monitor — мониторинг TG-каналов (Часть 1) + discovery

## Назначение
Карточка дайджеста показывает профиль-победитель и короткую причину оценки через `core.scoring.match_lines` (строки экранируются для HTML).
Слушает подписанные TG-каналы (Telethon, user-аккаунт), фильтрует посты в вакансии (двухгейт:
роль И сфера), пишет в БД и пересылает в дайджест-чат. Внутри — авторасширение пула каналов
(discovery). Точка входа `async def setup(ctx)`; ставит рантайм-колбэки в `ctx` (`tg_client`,
`tg_pause/resume`, `tg_add/remove_channel`, `tg_backfill`).

## Под-сервисы
### `tg_cancel.py` — отмена запроса при реконнекте (B86)
- `RequestCancelled` — подкласс `ConnectionError` для запроса Telegram, отменённого реконнектом клиента.
- `reconnect_cancel_as_network()` преобразует такую отмену во временную сетевую ошибку, а настоящую
  отмену задачи пробрасывает. Используется в `post_search_io`, `hashtag_discovery_io` и `channel_onboard_io`.

### `post_search.py` — чистые правила поиска каналов по постам
- `phrase_matches(text, query)` требует все слова фразы по границе слова с нормализацией ё/е.
- `generic_vacancy(text, filter_cfg, profiles)` (живёт в `filtering.py`) применяет объединение `filter_keywords` ВСЕХ
  профилей, глобальные стоп-слова и жанровый сигнал вакансии; `role_exclude`, формат не участвуют. Ни у одного профиля нет
  ключей → `False` (#148 п.2, 14.11).
- Запросы post_search (#148 п.2, 14.11): `post_search.queries` по умолчанию пуст → `target_roles` всех профилей
  (`part_linkedin.logic.default_queries`, общий хелпер); явный список в конфиге перекрывает; пусто → поиск не идёт + WARN.
- `aggregate_hits(rows, filter_cfg, ...)` исключает известные каналы и межканальные повторы, собирает
  статистику уникальных постов и запросов с сохранением peer_id/access_hash.
- `ad_share(posts)` — доля рекламных постов (казино/ставки/займы, регэксп `_AD_RE`; общий для `preview_stats` и К8). `preview_stats(posts, filter_cfg, *, employer_hosts)` считает доли HR-вакансий, удалёнки и рекламы (+ `aggregator_streak`, 13.11); `preview_eligible(stats, cfg, now, *, aggregator_streak_max=None)` (серия > max → не берём; `run_post_search` передаёт `onboard.aggregator_streak`, кроме каналов из `aggregator_allow_channels`)
  применяет общие отсечения, не отбрасывая каналы по доле удалёнки. Это чистые функции без I/O и БД.

### `post_search_io.py` + `channel_preview.py` — поиск каналов по постам
Назначение: раз в день собрать кандидатов по общим HR-вакансиям и показать владельцу одну карточку;
включение `PostSearchDiscoveryCfg.enabled` по умолчанию выключено. `/post_search` запускает вручную.
- `build_card(candidates, card_max)` в `post_search.py` — legacy-карточка «добавить/отклонить» (оставлена для старых сообщений/тестов).
- `build_notice(candidates, failed, card_max)` (чистое, 11.11) — уведомление «➕ Добавил на чтение N каналов из поиска по постам:»
  + та же статистика превью; у добавленного канала кнопка `psd:rm:<name>` «🗑 убрать», у недобавленного — строка
  «⚠️ не добавлен (причина)» + `psd:add:<name>` (ручной повтор). Обрезка до 3900 — по худшему случаю (все с причиной).
  Порядок — общий `card_order(candidates, card_max)` (им же сортирует `run_post_search`); заголовок со склонением
  `channels_word(n)` (канал/канала/каналов), 0 добавленных → «⚠️ Не удалось добавить каналы…». Отмена во время отправки
  уведомления всё равно пишет `card_sent` (день израсходован).
- `search_query(ctx, client, query, stats)` постранично вызывает `SearchPostsRequest(query=...)`, с
  общей блокировкой Telethon и проверкой остатка до первого вызова и после каждой страницы.
- `run_post_search(ctx, client)` применяет дневной лимит, обогащает публичным превью и сохраняет статистику.
- **Авто-добавление (решение владельца 11.11, 1б-2 + 5а):** `run_post_search` после отбора (`preview_eligible` → сортировка →
  `card_max`) КАЖДОГО прошедшего кандидата сразу кладёт в каталог + pull-очередь общим хелпером `_add_candidate` (тот же путь, что
  `psd:add`; peer из статистики поиска, БЕЗ резолва). Мусор потом снимает `prune_silent_pull` (14 дн без релевантных). Сбой постановки
  ≠ вердикт: WARN, в `post_search_rejected` НЕ пишется, канал остаётся в `post_search_pending` с кнопкой `psd:add`. Ушла 0 строк
  (уже в очереди) = успех. `stats.added` — сколько добавлено. Не ушло уведомление → текстовый алерт через очередь `_queue_run_alert`.
- `handle_post_search_remove(ctx, username)` — кнопка `psd:rm:<name>`: сразу пишет в `post_search_rejected` (больше не
  предлагать), фоновой таской под `tg_onboard_lock` → `ctx.tg_unlisten_channel(name, False, last_error='post_search_removed')`
  (как `/unlisten` для pull: снять прослушку + `removed_channels.txt` + `left`; pull никогда не отписывает). Строки нет / уже `left` →
  тост «Уже убран» (повтор безопасен); нет мониторинга → «Не удалось снять (мониторинг недоступен), повтори»;
  сбой таски → алерт. «Уже убран» решается ТОЛЬКО по строке onboard, не по rejected — повтор при не-`left` строке снова снимает.
- `handle_post_search_choice(ctx, action, username)` сохраняет отказ либо добавляет в каталог и pull-очередь с peer.
  Кнопки старых карточек (работают и после 11.11): `psd:add:<name>` → `channel_catalog` (`source=tg_post_search`) + `onboard_enqueue_with_peer` (quality 50, pull);
  `psd:no:<name>` → kv `post_search_rejected` (больше не предлагается); `psd:resume` — снять paid-guard («Это был я»).
  Фоновая петля в супервизоре — имя `tg_post_search`.
  kv: `post_search_last_run` (итог последнего прогона — запросы/страницы/посты/кандидаты/остаток квоты), `post_search_pending`
  (кандидаты под карточкой), `post_search_paid_guard` = "paid" (стоп: квота могла уйти в Stars; снимает `psd:resume`),
  `post_search_guard_alert_pending` (алерт guard ещё не доставлен), `post_search_retry_at` (повтор при квоте 0, #147).
- `register_post_search_handlers(ctx)` регистрирует только для владельца команду и кнопки, включая сброс guard.
- `post_search_loop(ctx, client)` запускает поиск по локальному времени с jitter через общий background supervisor.
- **Перенос при квоте 0 (#147, 13.11):** бесплатная квота поиска (10) восстанавливается через ~24 ч после расхода, не в полночь.
  Проверка квоты на странице 0 — `_check_flood_locked(client)` (в `hashtag_discovery_io.py`: `(remains, wait_till_utc)` из ОДНОГО
  ответа; `_check_remains_locked` — обёртка, возвращает только `remains`); при `remains=0` (стоп `'quota'`) `wait_till` → `stats['quota_wait_till']` (ISO UTC). Петля ставит ОДИН повтор на `wait_till` + 1–5 мин (`_retry_at`; граница —
  местный полдень следующего дня (DST-безопасно); только если прогон не успел сделать ни одного запроса (`queries == 0`), дальше → WARN, без переноса) в kv `post_search_retry_at` = `{at, day}`.
  Выбор пробуждения — `_next_wake` → `(target, mode)`, mode `daily`/`retry`/`drop` (плановый раньше → повтор молча снимается)/`invalid` (битый/просроченный → WARN+снять); ключ читается и валидируется только в петле. Ключ снимается ДО
  запуска повтора (крэш/отмена не зацикливают); повтор снова получил 0 → WARN, обратно к дневному расписанию (без цепочки).
  Рестарт: ключ читается на каждой итерации; `at` прошло, но в границе → повтор через 1–5 мин; за границей/битый JSON → WARN, снять.
  Нет `wait_till` → как раньше + WARN. Ручной `/post_search` при квоте 0
  пишет в итоге «Квота поиска вернётся ~ДД.ММ ЧЧ:ММ (местное время)» / «Telegram не сообщил», повтор не ставит.
- `send_run_alert_pending(ctx)` дошлёт владельцу отложенный алерт о прерванном прогоне (`kv.post_search_run_alert_pending`);
  при неудаче ключ остаётся, `post_search_loop` повторяет каждые 10 мин ожидания и при старте цикла (B86).
  Хвосты B86: итог/ошибка ручного `/post_search` идут через ту же очередь (`_queue_run_alert`), не теряются;
  отправка под `_ALERT_SEND_LOCK`, после успеха снимается только отправленный префикс (дописанное параллельно
  остаётся); очередь кап 10 записей / 3500 симв. (старые выпадают в шапку «…и ещё K более ранних уведомлений»,
  K копится), легаси-текст >4000 шлётся хвостом. `stats['card_already_sent']` — отдельный флаг: при частичной
  остановке (`network`/`error`) в итоге и алерте видны и причина, и «карточка уже была сегодня».
- `parse_preview_html(html)` разбирает публичные посты (13.11: + `links` — скрытые ссылки `{url,text}` из текста поста, `buttons` — URL-кнопки под постом; блок цитаты ответа `tgme_widget_message_reply` в `text`/`links` НЕ попадает); `fetch_preview(username, ...)` загружает страницу;
  их также использует совместимый CLI `scripts/fetch_channel_preview.py`.
- `DB.post_search_action_count_since(action, since)` считает дневные запросы по action_log.

Инварианты: никогда не передавать `allow_paid_stars` и не платить Stars; неожиданный расход квоты —
постоянный guard и уведомление с кнопкой сброса, неизвестная квота и FloodWait — остановка без вердикта. Обрыв связи / отмена висящего запроса (Telethon-реконнект) посреди прогона
(B86) → `stopped='network'` (прочие сбои — `'error'`): запросы прекращаются, но уже собранные посты агрегируются и
обрабатываются как при `cap`/`quota`; `paid`/`flood`/`quota_changed` по-прежнему выходят без агрегации. Настоящая
отмена задачи (`current_task().cancelling()`) пробрасывается, в статистике `stopped='cancelled'`.
Личные фильтры, предпочтение удалёнки и LLM не отбрасывают каналы. До кнопки владельца подписок и
очереди нет. Связи: `core/flood`, `core/background`, `ctx.notifier`, Telethon, публичный t.me/s.
Таблицы: `action_log`, `kv` (pending, rejected, guard, last_run), `channel_catalog`, `channel_onboard`.
### `__init__.py` — хендлер и жизненный цикл
- `setup` поднимает Telethon, **берёт entity из `get_dialogs()` (НЕ пачка `get_entity`)** — корень
  рецидивных FloodWait (B29); мониторинг встаёт даже во время resolve-флуда. Недостающие каналы —
  точечный резолв, щадяще (кап `startup_resolve_cap`, стоп на первом FloodWait).
- `_process_message` — общий путь live + backfill: `tg_seen` дедуп → **деление подборки** → по каждой вакансии фильтр → `add_tg_vacancy_parts` →
  пересылка. **Подборки (#278/B109, 20.11, решение «12а»):** чистый `digest_split.split_digest(text, links)` → `list[DigestPart(index, text, urls)]`;
  подборка = ≥2 блоков с маркерами 1..N подряд в начале строки (`1️⃣`, `1.`, `1)`, `1 -`, `🔟`), у каждого блока своя цель отклика (url/email/@контакт/
  скрытая ссылка внутри блока; смещения entities — в UTF-16 через `_entity_links`), и цели не все одинаковые. Иначе `[]` → старый путь, одна строка `part_no=0`.
  Шапка и хвост последнего блока без целей (хэштеги) — не в вакансиях; маркер номера срезан (кросс-канальный дедуп по тексту).
  Каждая вакансия — своя строка `part_no=1..N`, свой `_classify`/оценка/карточка (строка «📑 Вакансия k из N в подборке»);
  `mark_hh_delivered` — только hh-id отправленной части; контент-дедуп частей не сравнивает их с соседями того же поста (`exclude_post`).
  Повторное чтение поста — `tg_seen`, дублей нет. Шапка подборки (`DigestPart.header`, решения «54а»/«55а») — ТОЛЬКО контекст v1-оценки нейросетью
  (`_deliver_row(context=…)` → `score_text` в `score_profiles`); `_classify`, гейт ключей, стоп-слова, офис-срезы (и `llm_cut` — v2 получает текст части),
  агентство, low_info, релокация, гео, языки — по тексту части; в карточку, дедуп и hh-id шапка не идёт. Повтор доставки (`_retry_pending`) шапки не
  знает (не хранится); для части `part_no>0` с relevance relevant/maybe ключи заново не перепроверяются (решение «56а», `trust_relevance=True`:
  «нет ключей» → профили с ключевыми словами (`profiles_with_keywords`, решение «72а»), кроме отсечённых `role_exclude`; стоп-слово и `role_exclude` отсекают и на повторе — решение «68а»).
  Следствие «55а» (решение «70а» — так и оставлено): вакансия подборки без своего ключевого слова профиля (напр. «People Partner») под HR-шапкой
  отсекается в `_classify` — шапка в гейт не идёт. Стиль маркеров — самый ранний квалифицированный (вложенные списки других стилей остаются внутри блока).
  Не делим: (1) строка перед первым маркером — заголовок раздела: после срезки ведущих эмодзи/маркеров/markdown и хвостовых `*_`/`:—-.`
  равна слову из `_SECTION_HEADINGS` («требования», «обязанности», «задачи», «условия», «мы предлагаем», «что делать», «что нужно», «ожидаем»,
  requirements, responsibilities, what you, we offer, tasks, duties, benefits) ИЛИ начинается с него, после него не больше `_HEADING_EXTRA_WORDS` = 2 слов и строка кончается на `:`/`—`/` -`
  (решение «69а»: «Требования к кандидату:» — заголовок, «Задачи для рекрутеров на этой неделе:» — нет, подборка делится);
  (2) все блоки однострочные и не у каждого есть вакансийная цель (`_vacancy_target`: hh `/vacancy/N`, LinkedIn, email, @контакт кроме своего
  канала и инвайтов, url с сегментом из `_JOB_SEGMENTS`: job/jobs/vacanc/vakans/career/careers/position/apply). Хвост последнего блока
  срезается, если в нём нет целей, кроме своего канала (`source`), инвайтов `t.me/+…` и хэштегов; чужой @контакт остаётся. Live также зовёт discovery `harvest` (snowball). Карточка: кнопка отклика (`button_route`) +
  в том же ряду **«🟦 Откликнуться через HH» (`tghh:<tg_id>:<hh_id>`, 08.11, P1 11b)**, если в посте есть ссылка
  hh.ru/vacancy (`hh_apply_route` по уже посчитанным `hh_ids`; ряд строит `_vacancy_button_row`; хендлер — в `part_hh`) +
  ряд **«📌 Отложить» (`tgdefer:`, 07.11) / «👎 Не интересно» (`tgskip:`)** — хендлеры в `part_tg_outreach`.
  **«✅ Откликнулся вручную» (`tgapplied:<id>`, 11.11)** — в первом ряду, ТОЛЬКО если `button_route` дал url-кнопку
  (`apply_method` site/linkedin/hh с валидным http(s) URL: «🌐 Открыть»/«💼 Открыть LinkedIn»/«🟥 Открыть на HH») И нет
  `hh_apply_route` (решает чистый `routing.manual_applied_allowed(route, hh_route)`); для telegram/email/none — нет.
- `_classify` → `(relevance, matched, reason)`: `profile_keyword_gate` по профилям (стоп-слово = финальный отказ; #148 п.2, 14.11 —
  ключи ТОЛЬКО из профилей, причина отказа «в посте нет ключевых слов профиля») →
  фильтр формата → LLM `relevance` ПО ПРОФИЛЯМ, прошедшим keyword-гейт (по порядку, до первого «да»; при
  `llm_on_keyword_match_only=False` и без прохода — профили с ключами без сработавшего `role_exclude`; сбой любого и нет «да» → `error`)
  (1 ретрай на профиль; устойчивый
  сбой = `error`, НЕ пересылаем — класс B, не мусорим в дайджест). **Фильтр формата (#142, 13.11):** `core.relocation.office_cut(text)` —
  офис/гибрид режутся (`rejected`, причина `OFFICE_CUT_REASON`), если формат не принимает НИ ОДИН профиль (правило 9а, `core.scoring_v2.format_accepting_profiles`;
  см. text_gen.md «core/relocation»), (`require_remote` в боте формат больше не решает, #148 п.5); в `_deliver_row` оценка только по принявшим профилям; пост-v2 — режем, если не принимает победитель; исключение —
  визовая поддержка/релокационный пакет. Второй рубеж — `_deliver_row` после v2: `office_cut(apply_text, llm_format=v2.work_format, fmt='unclear')` (только при
  наличии LLM-формата) → `relevance='rejected'`, `matched_keywords=OFFICE_CUT_REASON`, `status='new'` (как у отказа фильтра; `match_score`/
  `match_reason` сохраняются, в «низкий мэтч» не считается), карточки нет. Ретрай (`_deliver_row(retry=True)`, старые строки из БД, в т.ч.
  оценённые до #142) — полный `office_cut(text)` в начале → тот же `rejected`. тумблер «🖥 Формат» удалён (#148 п.5).
- **Гео и язык в `_deliver_row` (12.11):** до LLM и до `_sender_username` — `core.remote_geo.geo_eligible_profiles` (все исключены →
  `low_match`, «удалёнка только …») и языковой гейт `core.language_req` (срезанное ниже порога не резолвит username). См. `scoring.md`.
- **`core/relocation.work_format_signals(text)` (12.11):** множество ВСЕХ найденных форматов (remote/hybrid/onsite) с теми же исключениями
  «офис опционально», что у `work_format` (общий хелпер `_valid_onsite_match`); `work_format` (первая категория по порядку remote→hybrid→onsite)
  не изменился. Зовёт `part_linkedin.logic.work_format_of`.
- **Релокация в скоринге (09.11):** `_deliver_row` после `score_profiles` — вердикт `relocation_verdict(apply_text, profile_country(profile))` (#160: страна анкеты)
  на каждый профиль → `apply_relocation_penalty` (−`general.relocation_penalty`) → победитель пересчитан; порог `min_match_score`
  (`low_match`) — по СЫРОМУ скору (решение юзера: в ленте остаются), хранится/показывается штрафованный; карточка +
  `RELOCATION_BADGE`.
- **Потолок агентства (09.11):** `_deliver_row` ДО скоринга считает `agency_verdict(apply_text)` (только текст поста; плашка
  работает и при сбое LLM); скоры → `apply_agency_cap` (`Profile.agency_cap` каждого профиля) → `apply_relocation_penalty`;
  порог `min_match_score` — по СЫРОМУ; при AGENCY на карточке `AGENCY_BADGE` «🏢 Агентство» (после плашки релокации).
- **Потолок «мало данных» (B87, 10.11):** `_deliver_row` считает `low_info_post(apply_text)` (без LLM); после штрафа релокации —
  `apply_low_info_cap(..., cfg.tg_monitor.low_info_cap)` ПОСЛЕДНИМ, до выбора победителя → `match_scores`, `match_score` и гейт
  автопилота ≤ потолка; порог `min_match_score` — по сырому (пост доставляется); плашка `LOW_INFO_BADGE` после плашки агентства; Карточка отложенного (`tg_deferred_card`) показывает ту же плашку (10.11). Пост со ссылкой на LinkedIn —
  НЕ low-info (временное исключение в `low_info_post`, см. catalog.md).
- **Ретрай транзиентов (A1, 08.11, B75):** `_deliver_row` — общий хвост доставки (HH-дедуп → контент-дедуп →
  мэтч → апгрейд метода → карточка → send → `digested`), зовётся из live-пути и из ретрая БЕЗ лока — лок берёт сам (A2, см. ниже);
  возвращает `delivered`/`terminal` (duplicate/low_match)/`failed` (строка остаётся `new`). `_retry_pending` — job
  APScheduler `tg_retry` (каждые `retry_interval_minutes`, `max_instances=1`): берёт `status='new'` с relevance
  `error/relevant/maybe` (`db.tg_retry_candidates`), решение — чистый `retry.retry_decision` →
  `wait`/`due`/`expire` (старше `retry_max_age_hours`=48 → `failed` + алерт)/`cap` (≥`retry_max_attempts`=5 →
  `failed` + алерт). Сводный алерт отдельно считает причины, включая накопленные при сбое отправки. Бэкофф `interval·2^(n-1)`. `error` переклассифицируется ВНЕ лока, доставка — под локом с CAS-
  перечиткой строки (`status`/`retry_count`/`relevance`). Не больше `_RETRY_BATCH=10` due-строк за тик. Карточка
  помечена «🔁 Доставлено повторно», дата из `published_at`. Без Telethon: `apply_text`=text+apply_url (скрытые
  entity-ссылки и резолв автора на повторе недоступны — решение юзера 08.11). Сводный алерт копится в kv
  `tg_retry_alert_pending` и шлётся каждый тик до успеха. Фолбэк «без кнопки» — только на `TelegramBadRequest`
  (сеть → `failed` → ретрай, не дубль); send ок + сбой учёта → `_sent_ids` (в памяти) не даёт переслать.
- **Границы `_delivery_lock` (A2, 11.11):** лок общий с доставкой HH-карточек (`core/hh_delivery.delivery_lock`), `asyncio.Lock`
  НЕ реентерабельный → `_deliver_row` нельзя звать, держа лок (дедлок). Порядок в `_deliver_row`: (1) БЕЗ лока — дедуп read-only
  (`_dedup(write=False)`); дубль → сразу под лок на авторитетный `_dedup()` (дубль → `terminal`; «предпроверка сказала дубль, а под
  локом нет» → WARN и обычный путь дальше, без ретрая); (2) БЕЗ лока — v1-скоринг `score_profiles` (N вызовов LLM; не больше
  `_V1_SCORING_CONCURRENCY`=2 постов одновременно — семафор `_v1_scoring_sem`, чтобы всплеск постов не давал 429 → карточку без оценки) и, только
  если карточка пойдёт (нет скоринга или сырой ≥ `min_match_score`), пост оригинальный и повторный read-only дедуп после скоринга
  всё ещё «не дубль», резолв автора `_sender_username`;
  (3) ПОД локом — авторитетный дедуп, `low_match`/запись скоров, **v2-тень (`with_v2`, `_V2_TIMEOUT`=15 с) — осталась под локом
  сознательно**, запись `sender_username`, апгрейд метода, карточка, send, учёт. `_process_message` под локом держит только
  перепроверку `tg_seen` + `add_tg_vacancy` + лог ingest. Кэш/маркер сбоя/бэкофф/под-бюджет проверяются ДО замка (`_sender_plan`), замок — только на сетевой резолв. Резолвы автора идут через общий гейт `core/resolve_gate` (`gate.session(ctx, SRC_MONITOR_SENDER)`; анти-бан: не
  параллельно, пауза, общий бюджет; отказ гейта → возврат бюджета, НЕ `fail_key`; RMW дневного бюджета `tg_sender_resolves:<день>` атомарен). `_inflight_ids` (в памяти) — строки, которые сейчас
  доставляет live-путь или ретрай: `_retry_pending` их пропускает; после `failed` ретрай пишет `_retry_failure` под локом только при
  CAS (`status='new'` и тот же `retry_count`). Цена: копии одного поста, пришедшие одновременно из разных каналов, обе проходят
  предпроверку и обе тратят v1-скоринг (дубль отсекается под локом). **Порядок карточек ≠ порядок постов — осознанно** (решение владельца 11.11): карточка уходит, когда закончен её скоринг, быстрый пост может обогнать медленный. **v2-тень под локом (≤15 с) — оставлена до разбора v2 ~18.11** (решение владельца 11.11). Тесты `tests/test_tg_delivery_lock_scope.py`.
- `add_channel`/`remove_channel`/`resume_backfill`/`_health_check` — горячее добавление+mute, пруннинг,
  досмотр пропущенных суток, алерт о деградации пула (урезанный старт не должен быть тихим).
- **Связь и догон (#300 / B115, 26.11).** Состояние — `_HealthState` в `ctx.tg_health` (счётчик сбоев, флаги алертов, замок и задача
  догона, задача переподключения, `last_pulse`, `outage_seq`, время повтора догона). `_health_tick(ctx, client, resume_backfill, state)` — тело
  джобы `tg_health` (раз в 3 мин, `max_instances=1, coalesce`): пинг `get_me` под `call_timeout_seconds` → `last_pulse`, маркер
  `tg_last_seen` (только если догон не идёт и не числится недоделанным), повтор недоделанного догона по бэкоффу
  (`retry_interval_minutes`·2ⁿ, ≤240 мин). Пинг упал → `outage_seq += 1`, догон помечается недоделанным, переподключение
  (`disconnect`→`connect`→`is_user_authorized`; причина упавшего пинга — в WARN) одной задачей под `reconnect_timeout_seconds`; прошлая зависшая попытка ещё жива →
  новую не запускаем (сбой «ещё висит»). Сбой → WARN; на `reconnect_alert_after_failures`-м подряд — ОДИН алерт «TG-монитор не может
  переподключиться…» (флаг ставится только при успешной отправке); успех → «🔄 Связь Telegram восстановлена…», догон.
  Догон health-check НЕ ждёт: `_start_backfill` — одна отслеживаемая задача; все догоны (старт, реконнект, `/resume`) идут по одному
  через `_serialized_backfill` (замок). `_backfill_result` — итог прохода: полный → сброс бэкоффа; нет → повтор позже; обрыв во время
  прохода (`outage_seq` сменился) → проход не полный, повтор сразу. **Флуд:** пока идёт общий бэкофф `core/flood` (`in_flood_backoff`),
  догон не стартует и в Telegram не ходит — переносится на конец бэкоффа (FloodWait внутри догона — повтор не раньше конца бэкоффа).
  Стартовый догон — тоже через `_start_backfill` (один механизм повтора — бэкофф health-check, без повторов отложенного запуска).
  `/resume` (`ctx.tg_backfill`) — обёртка: сбой переподключения → WARN + сообщение владельцу, повтор — тем же бэкоффом.
- **Сторож пульса** `_pulse_tick` (джоба `tg_pulse`, раз в 5 мин) + чистый `_pulse_verdict(now, last_pulse, backfill_progress_age_s,
  threshold_min, alerted)`: нет успешного пинга `pulse_alert_minutes` мин → «⚠️ TG-монитор молчит…» (если health-check уже сам
  предупредил об обрыве — не дублирует); догон идёт, но `mark_progress("tg_backfill")` не двигался столько же → «⚠️ Догон истории TG
  не двигается…»; вернулось → «✅ TG-монитор снова на связи.». На паузе (`/stop`) молчит и сдвигает `last_pulse`.
- **Окно догона** `_backfill`: от `tg_last_seen` до сейчас, потолок `tg_monitor.backfill_max_hours` (72 ч; было 24 константой). Канал
  читается от новых к старым до границы окна, не больше `backfill_scan_limit` (300; Telethon берёт по 100 за запрос — тихий канал =
  1 запрос), под `call_timeout_seconds` × число страниц; пауза 1 с между каналами. Сетевой сбой/таймаут/FloodWait по каналу →
  проход не полный, маркер стоит (FloodWait — ещё и общий бэкофф + стоп прохода); прочая ошибка канала (приватный, удалён) — WARN и
  пропуск, маркер не держит. Окно урезано потолком / канал упёрся в лимит → WARN + строка «⚠️ …» в итоговом сообщении.

### `filtering.py` — ДВИЖОК матча (класс A), чистый
- `kw_pattern(kw)` — ключ как ПРЕФИКС слова: `\bрекрут\w*` ловит рекрутер/рекрутинг, `\bhr\w*` ловит
  HR/HRBP, но НЕ `through`/`hryvnia`. В фразах суффикс у последнего и кириллических нефинальных слов
  (склонения); EN-нефинальные матчатся точно (`ta manager` ≠ `task manager`). **Базовый `_kw_hit`
  переиспользуют `catalog`/`direction`/`channel_value`.**
- **Запрещающие слова с отрицанием (#158, 14.11) — ЕДИНЫЙ матчер в `core/text_match.py`, чистый:** `forbidden_pattern(word)` —
  семантика `kw_pattern` (начало слова + падежи), для слова с не-буквенным началом (`#резюме`) левая граница `(?<!\w)`;
  `match_negated(text, start, end, rules)` — совпадение под отрицанием: маркер `rules.before` не дальше `before_gap_words` слов до
  совпадения или `rules.after` не дальше `after_gap_words` слов после — ТОЛЬКО в той же части предложения (границы: `.!?;,`, скобки,
  `•`, `|`, перевод строки, тире с пробелами); `rules.exceptions` («не только», «без опыта») вырезаются до проверки;
  `forbidden_hit(text, word, rules)` — есть вхождение НЕ под отрицанием; `first_forbidden(text, words, rules)` — первое такое слово.
  Правила — `NegationCfg` (`tg_monitor.filter.negation`, маркеры из конфига). Через `first_forbidden` идут ВСЕ списки запрещающих
  слов: `role_exclude` профиля и глобальные `stop_words` (TG-гейт, discovery/pull/post_search через `generic_vacancy`), HH — стоп-слова
  `hh.stop_words` по заголовку+компании и `role_exclude` через `profile_keyword_gate`. Хабр и LinkedIn запрещающих списков не применяют.
  Совпадение под отрицанием — не отказ и на карточке НЕ показывается (решение владельца 14.11 «1а»). Окна: до — 0 слов, после — 1
  (решение «3б»), у многословного совпадения (фраза) после — 0 (решение «Да»). `negation` — ОБЯЗАТЕЛЬНЫЙ параметр гейтов (без молчаливых дефолтов); тест-страж проверяет каждый вызов в коде (с учётом псевдонимов импорта; чужие одноимённые методы не считаются).
- `keyword_match(text, keywords, stop_words, negation)` → `(decision, matched, reason)`. Стоп-слова — `first_forbidden`
  (до #158 — подстрока; теперь начало слова: вхождение внутри другого слова не ловится);
  ключи = по границе слова. **@упоминания вырезаются перед матчем ключей** (контакт `@recruiterX` не
  должен ловиться на `recruit`).
- **Keyword-гейт по профилям (#148 п.2, 14.11, решение владельца «1б/2б»):** `profile_keyword_gate(text, profiles, stop_words, negation) ->
  ProfileGateResult` (`profiles` прошедших по порядку, `matched` — объединение, `stop_word`, `excluded` профиль→слово, `reason`, `.passed`).
  Текст проходит, если для ХОТЯ БЫ ОДНОГО профиля есть его ключ (`Profile.filter_keywords`) и нет его `role_exclude`; профиль без
  `filter_keywords` ничего не пропускает (он неполный, `filter_keywords` — в `REQUIRED_SCORING_FIELDS`). Глобальные `stop_words` —
  для всех; `stop_words` и `role_exclude` — `first_forbidden` (с отрицанием, #158; `negation` обязателен — `tg_monitor.filter.negation`), ключи — по началу слова (`role_exclude` раньше был подстрокой — принято 14.11: вхождение внутри слова больше не ловится, учитывать при переносе списков). Причины: «стоп-слово: X»,
  «role_exclude: X», `NO_PROFILE_KEYWORDS_REASON`; TG показывает `TG_NO_KEYWORDS_REASON` «в посте нет ключевых слов профиля».
  **Скорятся и режутся по формату ТОЛЬКО профили, прошедшие гейт** (решение владельца 14.11, HH и TG): `gate_eligible_profiles(text,
  profiles, stop_words, *, llm_without_keywords, negation) -> dict` — прошедшие; если никто и `llm_without_keywords` (TG `llm_on_keyword_match_only=False`)
  — профили с ключами без сработавшего `role_exclude`; стоп-слово → `{}`. TG пересчитывает набор из текста поста при доставке/ретрае
  (в БД не хранится; `eligible_from_gate(gate, profiles, *, llm_without_keywords)` — тот же отбор по уже посчитанному `ProfileGateResult`,
  чтобы отказ по глобальному стоп-слову сохранялся как «стоп-слово: X»), HH — один раз на вакансию у гейта (текст гейта = заголовок + описание, работает и при пустом описании).
  Хелперы: `profile_filter_keywords`, `profile_role_exclude`, `profiles_with_keywords`, `union_keywords`; профили для гейта —
  `core.scoring.gate_profiles(ctx)`. Глобальные `tg_monitor.filter.keywords`/`role_exclude` выведены из употребления: старый yaml
  грузится, списки игнорируются, при непустых — однократный WARN «перенесите в профиль». Нет ключей ни у одного профиля → discovery
  откладывает скрининг (до резолва и бюджета), пруннинг мониторинга и pull ничего не удаляют (WARN) — «нет вердикта» ≠ «нерелевантен».
- `work_format` (remote приоритетен) · `has_relocation` (оба — ре-экспорт из `core/relocation.py`, 09.11) · `extract_contact`/`extract_emails`/
  `extract_urls` · `classify_apply` → канал отклика (telegram→hh→linkedin→email→site→**phone**→none; telegram — только при валидном @username в контакте, телефон = `phone` (только показ «📞», без кнопки и авто-ЛС; скрытая t.me и автор-юзер с username поднимают phone до telegram; `apply_url` для phone = вся строка контакта — ключ дедупа не меняется, 07.11), под job-seeker:
  прямой контакт > формы) · `first_telegram_contact` (контакт из скрытой гиперссылки).

### `channel_value.py` — ценность HR-канала (чистый)
- `value_score` 0..70 = релевантность (0..60, по АБСОЛЮТНОМУ числу HR-постов, не плотности) +
  размер (0..10). **ГЕЙТ: `relevant_posts < value_relevant_min` → 0**. `domain_posts` и
  `value_domain_full` информационные и на оценку не влияют.
- `classify_tier` → `auto`/`review`/`skip`; крошечные каналы (< `min_subscribers`) понижаются auto→review.
- **Контраст с `core/catalog.py`:** здесь оценка под ОДИН профиль (HR); catalog — жанрово по всем направлениям.

### `discovery.py` — авторасширение пула
- Входы кандидатов: `harvest(msg)` / `harvest_usernames(msg)` (snowball: юзернеймы и t.me из постов прослушки),
  `harvest_similar` (рекомендации по пулу, раз в `similar_every_hours`), `harvest_similar_from(channel)` (рекомендации
  от только что добавленного канала, с FloodWait-гардом). Выбор после скрининга: `auto_tier_candidates` (тир `auto` → авто-
  добавление), `review_candidates` (тир `review` → `/review`).
- `discovery_loop` — фон (супервизор `background`): harvest similar → `screen_candidates` пачкой
  (`screen_per_tick` для резолвов, `screen_hashed_per_tick` для peer, по умолчанию 8) → `add_auto_tier` (по одному + пауза) → `prune_stale_channels`. Под `DISCOVERY_LOCK`
  (не пересекаться с ручными триггерами), с `mark_progress` на каждом шаге.
- `screen_channel` — резолв → посты → фильтр → rate, пишет в БД. **FloodWait на резолве → `set_flood_backoff`
  + выход, канал НЕ помечается invalid** (класс B: сбой резолва ≠ вердикт по каналу). Только permanent-ошибки
  → invalid. **Классификатор `is_permanent_resolve_error(e, username)` (чистый, класс A, B96/#178; живёт в `core/resolve_gate`, discovery реэкспортирует):** постоянный отказ =
  RPC-имя из `_PERMANENT_CHANNEL_ERRORS` ИЛИ `ValueError` с `__cause__` `UsernameNotOccupiedError` ИЛИ сообщение РОВНО
  `Cannot find any entity corresponding to "<username>"` (Telethon `get_entity(str)` бросает ValueError, не RPC); прочие
  ValueError («Request was unsuccessful N time(s)») и сетевые — transient. **Инвариант (класс B):** сетевые сбои (`is_network_error`: `OSError`/`ConnectionError`/`TimeoutError`) в счётчик НЕ идут — `{retry, network}`, стоп батча, кандидат не тронут. Прочий transient («Request was unsuccessful N time(s)») → `db.record_resolve_failure(username)` (запись `discovery/resolve_fail` в `action_log` без миграции + число сбоев после последнего успеха): < `discovery.resolve_fail_limit` (по умолч. 3) → `{deferred}` (батч идёт дальше, кандидат уходит в конец очереди — `get_screen_candidates` сортирует по времени последнего несброшенного сбоя), на пороге → `invalid`. Успешный резолв → `db.reset_resolve_failures` (отметка `resolve_ok`, только если сбои были) — счётчик «подряд». Резолв резервирует дневной бюджет ДО вызова, поэтому без лимита один кандидат жёг бюджет вечно. FloodWait в счётчик не идёт. Тест-канарейка гоняет реальный `telethon` из venv: упадёт при смене текстов `ValueError`.
- **Агрегатор (B108/#275):** после `get_messages` и ДО фильтра/нейросети `screen_channel` строит посты `telethon_post_dict` (`channel_onboard_io`: текст, скрытые ссылки, кнопки) и считает `core.catalog.aggregator_streak` с хостами `onboard.aggregator_link_hosts`; `is_aggregator(streak, min_streak_exclusive=onboard.aggregator_streak)` и канал не в `onboard.aggregator_allow_channels` → `status='rejected'`, `tier='skip'`, `value_score=0` + `action_log` `discovery/reject` `result='aggregator'` `detail='streak=N'` (поля причины в `discovered_channels` нет — без миграции); возврат `{status:'rejected', reason:'aggregator'}`. Та же проверка, что вердикт `aggregator` онборда каталога и `post_search`. **Класс B:** сбой разбора постов/серии → WARN + `{candidate, retry}`, без вердикта.
- `harvest`/`harvest_similar`/`snowball` — сбор упомянутых/похожих в кандидаты; `backfill_tiers` — переоценка без резолвов.
- Рекомендации сохраняют `channel_id` и `access_hash`, включая старых кандидатов без peer. Скрининг сначала использует сохранённый peer без дневного бюджета резолвов; при отклонении peer очищается и повтор идёт через username в следующей попытке. FloodWait останавливает пакет и включает общий backoff.
- kv для `/similar`-обхода: `similar_cursor` (с какого канала продолжать круг), `similar_last_started` (время старта, троттлинг), `similar_flood_count` (счётчик флудов подряд, ≤8 → растущий бэкофф).

### `channel_onboard.py` + `channel_onboard_io.py` — очередь онбординга каналов (шаг 4, 07.11)
Зачем: каталог `channel_catalog` наконец встаёт в мониторинг — постепенно, с анти-бан темпом.
- **Чистое (`channel_onboard.py`):** `JoinOutcome`/`JoinResult` (JOINED/ALREADY_MEMBER/JOIN_FAILED/FLOOD/
  NOT_RESOLVED/REMOVED, `settings_ok`, `join_attempt_failed`) · `normalize` · `select_candidates` (минус
  мониторимые/removed/уже в очереди) · `starter_set` / `word_match` / `words_pattern` (стартовый набор, ниже) ·
  `may_process` (дневной кап + флуд) · `next_tick_seconds` · `next_onboard_action(start, available)` →
  `(kind, next_start)` — round-robin тика по `activation`/`settings`/`requested`/`join` (#150 К6) (чтобы ретрай mute или проверка
  заявки не голодили подключение новых каналов) · `cleanup_sets` → `(queue_block, legacy_block)` (#164: в очередь входят и `requested`) · `classify_unlisten` (#164: `requested` → действие `request`) · `expired_request_fields(row)` (#164: истёкшая заявка → с кэшем peer `active`+`pull`, без кэша `queued`+`pull` — обычная активация с капом, без немедленного резолва; `join_state=NULL`, `last_error='request_expired'`; `done_at` НЕ ставится — Р1) · `joined_by_bot(row)` (колонка `bot_joined`, Ц1: подписку/заявку оформил бот; ставится при `JOINED`, отправке заявки, одобрении в `check_requested`) · `row_may_leave(row)` (единое правило отписки для `/cleanup`, `/unlisten`, `cleanup_channel`: `was_member` — никогда; push без `was_member`/`requested` — да; pull — только `bot_joined`, т.к. заявку отправил бот, а одобрили после срока, О2; ручная подписка владельца на pull не снимается) · `classify_unlisten` для pull с `bot_joined` → `leave_if` (Ш1: «перестану читать; отпишусь, если подписка есть», без запросов к Telegram на превью) ·
  `progress_text` («Слушаю N из M (push a, pull b) · в очереди K · ошибок F»). `completion_text(new, counts, total)` (12.11) — текст уведомления «Онбординг каналов завершён: +N новых · всего на чтении M · ошибок F» + строка «Подробно: …»; `new` не int → без «+N новых». `new` = `DB.onboard_done_since(<начало пакета>)`, начало пакета хранится в kv `onboard_batch_started` (переживает рестарт посреди пакета; ставится, когда появилась работа, удаляется после уведомления; сбой kv → WARN). Одобренная в этом пакете заявка из прошлого пакета тоже считается новой (осознанно).
- **Стартовый набор по меткам каталога (#153, 14.11).** `starter_set(candidates, directions, *, words,
  domain_priority, targeted_per_direction, general_count, weak_min_posts) -> (assigned, breakdown, dropped)` — зачем:
  `/channels` даёт новичку не сотни каналов, а небольшой точный набор под его профили. Кандидаты уже отобраны БД
  по меткам (`DB.onboard_catalog_candidates`) и очищены `select_candidates`. **Целевой** канал = `purpose_direction`
  равен направлению профиля (`core.direction.profile_direction`), **общий** = `purpose_direction='mixed'`; прочие
  (другие направления / `other` / NULL) не берутся. Квоты: `onboard.starter_targeted` на КАЖДОЕ направление +
  `onboard.starter_general` общих; нехватка целевых добавляется к общей квоте, нехватка общих — просто меньше каналов
  (других фолбэков нет). **Общие — только релевантные профилю (14.11, решение владельца):** `mixed`-строка с образцами
  постов берётся, только если слово профиля (набор `mixed`) есть в title/username ИЛИ хотя бы в одном посте; строки без
  образцов (`sample_posts` NULL / пустой список / битый JSON) берутся по качеству, как раньше; отсеянные считаются в `dropped`
  (для пояснения в превью). Пустой набор слов `mixed` → без фильтра. Целевые корзины не фильтруются. Порядок внутри корзины: (а) слабо размеченные чаты (`kind='chat'` и `posts_seen <
  weak_label_min_posts`) — в конец; (б) слово профиля в title/username (`_` = пробел); (в) доля `sample_posts` со
  словом профиля; (г) приоритет доменов `profile_target_domains`; (д) tier shortlist → keep → прочие; (е)
  `quality_score`; (ж) username. Все строки → `('username', 'push', quality_score)` (целевые по направлениям, затем
  общие); `breakdown = {direction: n, …, 'mixed': n}`; `dropped` — число отсеянных общих. Дедуп по нормализованному username.
  Слова: `core.direction.profile_word_sets` (направление → `target_roles`+`filter_keywords`; `mixed` — объединение).
  `words_pattern(words)` — ОДНА скомпилированная альтернатива с семантикой `kw_pattern` (граница слова + префикс,
  класс A: `qa` не ловит `aquarium`/`squad`, `hr` — `through`), `None` для пустого набора (нейтрально).
  `word_match(row, pattern) -> (title_hit, post_share)`. Битый `sample_posts` (не JSON-массив строк) = «постов нет»
  + ОДИН WARN на вызов (класс B: не падаем и не считаем вердиктом). Повторный `/channels` даёт следующую партию
  (поставленные в очередь исключает `select_candidates`).
- **Стартовые каналы после анкеты (#150 К6, 14.11).** Чистое: `STARTER_META_KEY` (kv `onboard_starter` =
  `{"directions": [...], "general": bool}`) · `parse_starter_state(raw)` (NULL → ничего не выдано; битый JSON —
  класс B: считаем, что общие уже выданы, WARN) · `starter_quota(state, direction, *, targeted, general)` →
  `(targeted, general)` или `None` (направление получает целевые один раз; общие — один раз на установку, первому
  профилю; нехватку целевых второго профиля `starter_set` всё равно добирает общими — уже стоящие в очереди исключены, дублей нет) ·
  `starter_state_after(state, direction, profile_key, *, targeted_given, general_given)` (направление / общие помечаются выданными,
  только если реально встал хоть один канал этого вида) · `split_starter(assigned, breakdown, direction)` → (целевые,
  общие) · `starter_report_text(targeted, general, direction_name, *, tick_minutes, daily_cap)` — отчёт списком ·
  `starter_already_text(direction_name)` — «уже подключены для другого твоего профиля — новых не добавляю» (2а) ·
  `starter_same_profile_text()` — повтор анкеты того же профиля: «каналы под этот профиль уже подключены» (2б;
  состояние хранит `profiles` = {профиль: направление}; `starter_same_profile(state, key, direction)` — «тот же» только при
  том же направлении: повтор анкеты с ДРУГИМ направлением получает набор под новое, общие не дублируются — Жа) ·
  `prune_starter_profiles(state, keys)` — удалённые / переименованные профили выпадают из состояния ·
  `gave_up_line(gave_up)` — «Не удалось подписаться: @x — читаю без подписки; @y — канал закрыт; @z — канал не
  найден» (группы по причине, Зб) ·
  `join_step(outcome, error, permanent)` → `push`/`paused`/`requested`/`stop`/`retry` · `counts_as_join_attempt(outcome)` (своя
  подписка / removed — запроса не было, лимит не тратится) · `final_catch_up(row)` (push-строка ждёт догона). Режим 4а — строка ставится `mode='pull'`, `join_state='wanted'`
  (`DB.onboard_enqueue_starter`): pull-активация (один резолв за тик, под дневным капом) → чтение без подписки →
  **вступления — только когда ВСЕ строки набора на чтении** (1в, 14.11: `DB.onboard_next_join(read_wait_attempts)`
  молчит, пока есть строка ЭТОГО набора — колонка `starter_set`, id одного прогона — в `queued`/`joining`; так
  вступления не тормозят подключение на чтение, а набор второго профиля не держит первый; строка, не подключившаяся на
  чтение за `onboard.starter_read_wait_attempts` неудач `read_failures` (их считает `_record_error` только для
  стартовых строк и без FloodWait), перестаёт держать набор — 1а) →
  `join_one(ctx, row, join)` (I/O; новое действие `join` в round-robin тика, только при `may_process` и без
  `onboard_push_paused`; ТОЛЬКО по кэшу `peer_id`+`access_hash` — без резолва; лог `activation_attempt` detail=`join` —
  общий дневной кап, пишется после результата и только если запрос мог уйти в Telegram) → успех: `mode='push'`, `join_state='final_read'`, живой слушатель (через `join` из `__init__`),
  не-свой канал → `extra_channels.txt` → следующий `pull_pass` читает строку ОДИН раз (догон дыры с прошлого чтения),
  ставит `join_state=NULL` — дальше только живой поток. Пересечение догона и живого потока гасит дедуп `tg_seen`.
  Отказы: `ChannelsTooMuch` → пауза подписок + алерт; `InviteRequestSent` (Ла) → обычный статус `requested`
  (`join_state` остаётся `wanted`; пока ждёт — канал по-прежнему читается pull, его отдаёт `DB.onboard_pull_active`;
  `ChannelPrivate` при таком чтении → `join_state='request_only'`, чтение прекращается, заявка остаётся; решение — по ТЕКУЩЕЙ строке
  под `tg_onboard_lock`, не по снимку: одобрение во время чтения не получает `request_only`, #164),
  `check_requested` раз в 6 ч: после успешной проверки диалогов неодобренная заявка старше `onboard.request_wait_days` → `expired_request_fields`,
  иначе при `request_only` → снова `wanted`: следующий `pull_pass` пробует одно чтение (#164);
  + `action_log tg_onboard/request_expired` (detail `pull`/`queued`); заявка в Telegram остаётся (отозвать свою нельзя);
  `/cleanup` и `/unlisten` видят `requested` и снимают их (отписка — только если канал уже в диалогах, т.е. одобрили и `was_member=0`); то же для pull-строки с отметкой заявки (одобрили ПОСЛЕ срока, О2, `row_may_leave`); пустой снимок диалогов при отписке → `RuntimeError`, а `/cleanup` при пустом снимке снимает с прослушки только строки без отписки (`was_member`, pull без `bot_joined`), требующие отписки (в т.ч. legacy-каналы без строки — это подписки бота) откладывает и сообщает «отписку от N канал/канала/каналов отложил — не удалось проверить подписки, повтори позже» (класс B, Ю2); **известное ограничение (Э1, решение владельца 15.11):** `bot_joined` ставится при отправке заявки, поэтому ручная подписка владельца уже после срока / во время ожидания заявки неотличима от одобрения и будет снята `/cleanup`/`/unlisten`; `process_one` у строки с `bot_joined` не ставит `was_member` по диалогам (канал в диалогах = заявку одобрили); истёкшая заявка не в «+N новых» и не даёт «онбординг завершён» (Р1: `onboard_done_since`, `onboard_next_queued(batch_only)`); одобрено → `active` + `mode='push'` + живой слушатель,
  у стартовой строки `join_state='final_read'` (один догон за время ожидания), `/cleanup`/`/unlisten` видят подписку
  бота; permanent / removed → `join_state=NULL`, канал остаётся в pull (кроме removed — `action_log
  tg_onboard/join_gave_up` с именем ошибки, Зб); транзиентная → `join_attempts+1` (свой счётчик, не `attempts` резолва),
  повтор позже; на `onboard.starter_join_max_attempts` (3а) — `join_state=NULL` + WARN + `action_log`
  `tg_onboard/join_gave_up` (detail `attempts`), канал только на чтении; такие каналы пакета
  (`DB.onboard_join_gave_up_since`) — строкой `gave_up_line` в `completion_text(new, counts, total, gave_up=())`.
  Закрытый канал на догоне (`ChannelPrivate` при `final_read`) — строка остаётся active push (подписку бота видят
  `/cleanup`/`/unlisten`), снимается только догон. `onboard_has_work(db)` — есть ли работа для уведомления
  «онбординг завершён»; вступления на паузе подписок работой не считаются. Пауза подписок и запись в
  `extra_channels.txt` — общие хелперы `_pause_push` / `_persist_extra` (и `process_one`, и `join_one`).
  Точка входа — `core.diagnostics.start_starter_channels(ctx, profile_key)` (см. `diagnostics.md`).
- **Имеющиеся подписки (#150 К8, 14.11):** каналы, на которые аккаунт УЖЕ подписан — только из `get_dialogs`
  (`dialogs_index`), без резолвов и вступлений; приватные (без username), чаты, мегагруппы — не рассматриваются вовсе.
  Чистое (`channel_onboard.py`): `existing_channels(entities, excluded)` (публичные broadcast с peer/hash, минус
  известные) · `job_words_match(text, words)` (слова `onboard.existing_job_words` целым словом, `*` в конце — префикс,
  ё=е) · `existing_words_match(text, words, profile_words)` (+ `filter_keywords` профилей с семантикой `kw_pattern`) ·
  `existing_verdict(posts, …)` — стандартный отсев каталога: `too_few` (< `existing_min_posts`), `dead` (> 90 дн),
  `low_jobs` (`job_rate` < `direction_min_job_share`=0.3), `spam` (`post_search.ad_share` ≥ `spam_cutoff`),
  `aggregator` (серия > `aggregator_streak`, кроме `aggregator_allow_channels`), `ok` · состояние `parse_existing_state`
  (битое → пустое + WARN, кривые пункты очереди отбрасываются) / `existing_finish` / `existing_retry` ·
  `existing_report_text(listened, queued)` / `existing_summary_text(state)` (только текущая партия: `reported`; после
  итога «отчитанными» становятся все проверенные, в т.ч. `gave_up`; повторная постановка снимает отметку).
  Пороги «живости» — `onboard.liveness_active_days`/`liveness_recent_days` через `core.catalog_labels.liveness`
  (`dead` = вердикт «мёртвый»). Посты без текста, но со ссылкой/кнопкой идут в правило «агрегатор»; доля вакансий,
  реклама и минимум постов — только по текстовым.
  **Лимит (решение владельца «Па», 14.11):** `onboard.existing_daily_cap`=100 каналов в местные сутки (поля состояния
  `day`/`checked`; канал с `about`+`read` — один раз); исчерпан — ждём следующих суток. **Отложенный запуск («Ра»):**
  мониторинг на паузе / FloodWait-бэкофф / FloodWait на `get_dialogs` → ключ профиля остаётся в `pending`; фоновый цикл, когда мониторинг работает, запускает его один раз и шлёт отчёт. Сбой отложенного запуска (не пауза и не
  FloodWait) — бэкофф по ключу (`pending_fail`: `existing_pending_next_at` — от `tick_minutes` ×2 до
  `existing_pending_backoff_max_minutes`; `existing_pending_due`), не наступивший ключ пропускается, очередь идёт; на
  `existing_pending_max_attempts` ключ снимается + WARN + одно сообщение «Проверить твои подписки не получилось — несколько попыток подряд упали, подробности в логе.» (без обещания ручного запуска — его нет).
  Пороги «живости» в `existing_verdict` — обязательные аргументы, только из конфига. **Направление («Сб»):**
  прошедшие отсев получают `purpose_direction` = направление профиля, для которого шла проверка (`profile_direction`).
  I/O (`channel_onboard_io.py`): `enqueue_existing_subscriptions(ctx, profile_key)` — без Telegram: ключ в `pending`
  (чистый `existing_enqueue(state, key)`; уже есть — ничего не меняет, `pending_fail` не сбрасывает), под
  `tg_onboard_lock`, если он есть (нет части Telegram — ключ ждёт в БД). Запуск проверки — только фоновым циклом:
  `start_existing_subscriptions(ctx, client, index_dialogs, profile_key)` (только для ключа из `pending`, иначе `None`; отложенный — остаётся в `pending`, `None`) — любой сбой (не только
  FloodWait) → бэкофф по `pending_fail` и повтор. Внутри: канал каталога `purpose='vacancies'`, `kind='channel'`, не `rejected`, спам ниже
  порога → сразу строка `channel_onboard` push/active/`was_member=1` + `tg_onboard_listen`; размеченный иначе — не
  трогаем; нет в каталоге / без разметки → в очередь kv `existing_subs_state` (по названию совпало — `read`, иначе —
  `about`). `existing_subs_loop` (фон `tg_existing_subs`) → `existing_subs_once`: ОДИН канал за шаг под
  `tg_onboard_lock`, пауза `existing_delay_seconds`; `about` — `GetFullChannelRequest` по peer/hash (описание),
  `read` — последние `existing_read_posts` постов по peer/hash. `ok` → перепроверка (подписан ли ещё, нет ли строки
  онборда/removed) → каталог (`source='tg_existing'`, метки `kind=channel`/`purpose=vacancies`/liveness,
  `purpose_direction` = NULL) → повторная проверка каталога → строка `was_member=1` → прослушка. Сбой — не вердикт:
  повтор до `existing_max_attempts`, потом `gave_up` (повторный запуск ставит снова); FloodWait — бэкофф без траты
  попытки; закрытый канал — `unavailable`. Пустая очередь после работы → одно итоговое сообщение.
  **Инварианты:** К8-строки не пишут `activation_attempt` → вне `daily_cap` (30/д); `was_member=1` = «подписка была до
  бота» → `/cleanup` и `/unlisten` не отписывают, mute/архив не применяются, в `extra_channels.txt` не пишутся.
  Точка входа — `core.diagnostics.queue_existing_subscriptions(ctx, profile_key)` (анкета, `form_flow._finish`).
- **I/O (`channel_onboard_io.py`):** `join_channel` (dialogs → ОДИН `get_entity` → `JoinChannelRequest` →
  сразу `apply_settings` = mute навсегда + archive folder_id=1) · `process_one` (ОДИН канал за вызов) ·
  `retry_one_settings` (дозаливка mute/archive из диалогов, без резолва) · `onboard_loop` (фон `tg_onboard`,
  тик `tick_minutes`±jitter, кап `daily_cap`) · `pull_pass`/`pull_loop` (фон `tg_pull`, чтение БЕЗ подписки
  по кэшу `InputPeerChannel(peer_id, access_hash)`, `min_id`-курсор, `reverse`, кап 500, первое чтение —
  `pull_first_hours`).
- **В `__init__.setup`:** `join_channel` (под `ctx.tg_onboard_lock`, ставит `joining` перед join),
  `add_channel` — обёртка с прежним bool-контрактом (discovery / ручное добавление; при неудачном join всё
  равно слушает + алерт «подпишись вручную»), `cleanup_channel(username, leave, dialogs)` (тонкая обёртка над модульным `_cleanup_channel`, 15.11), `_prune_membership`
  в `remove_channel`. Активные push-строки очереди домёрживаются в `cfg.channels` на старте.
- **Команды (`core/diagnostics.py`):** `/channels` (превью стартового набора: «Найдено N каналов: целевых T, общих G
  (по меткам каталога: вакансии, живые; spam < X)» + строка по направлениям (без нулевых) + пояснение квоты общих + кнопка
  `onb:go` (лёгкая перепроверка без ранжирования, см. `diagnostics.md`); ставит в очередь
  только по кнопке), `/channels_status`, `/cleanup` (два блока — очередь / «ранее добавленные» из
  `extra_channels.txt` с предупреждением; кнопки `onb:clean:queue|legacy`; выполнение — фоновой таской, по
  одному с паузой `cleanup_delay_seconds`, один снапшот `get_dialogs`, отписка + стоп чтения + `removed_channels.txt`).
- **Инварианты:** (1) никаких пачек резолва — один канал за тик, флуд → бэкофф, строка остаётся `queued`;
  (2) транзиентная ошибка НИКОГДА не даёт `failed` (класс B) — только явные permanent (`ChannelPrivate`,
  `UsernameNotOccupied/Invalid`, `InviteRequestSent`, `ChannelsTooMuch`, `ChannelInvalid`); попытки → в
  конец очереди (`ORDER BY attempts`); при равном числе попыток push идёт перед pull, затем качество по убыванию,
  время постановки и username; `joining` всегда обрабатывается первым; (3) `was_member=1` (канал был в диалогах ДО попытки) → не трогаем
  настройки, `/cleanup` и пруннинг НЕ отписывают; (4) `joining` переживает крэш: после рестарта найденный в
  диалогах `joining`-канал = подписан БОТОМ (`was_member=0`); (5) mute/archive применяются ко ВСЕМ
  подпискам бота (discovery/ручное — решение юзера 07.11); (6) pull-каналы не в live-хендлере и не в
  `cfg.channels` (пруннинг их не трогает и никогда не отписывает).
- **После `/code-review high` (07.11):** `ChannelsTooMuchError` (лимит подписок) = аккаунт-уровень → meta
  `onboard_push_paused` + один алерт, push на паузе (pull идёт), снимается, когда `/cleanup` убрал push-канал;
  дневной кап считает ПОПЫТКИ (`action_log` `tg_onboard/activation_attempt`, `onboard_attempts_since`), не
  активации; `pull_pass` держит лок только на fetch, LLM-обработка — вне лока; пруннинг — без `get_entity`
  (entity из диалогов), с паузой и стопом на флуде, `left` только после успешной отписки; кэш индекса
  диалогов `dialogs_index` (TTL 120 с, пустой снимок диалогов не кэшируется — сбой ≠ вердикт; `invalidate_dialogs` после join/leave); при флуде на join кэшируются
  peer_id+access_hash (повтор без резолва); `InviteRequestSent` → статус `requested`, проверка раз в 6 ч из
  диалогов (одобрено → `active` + `mode='push'`); неоднозначная (не-RPC/сетевая) ошибка join оставляет `joining`; обновление строки — под тем же
  локом, что join (`locked=True`, без повторного захвата); снятие слушателя и по channel id; тик — round-robin
  (активация / дозаливка mute+archive / проверка заявок); канал пропал из диалогов → `settings_ok=2`, ретрай
  прекращается; превью `/channels`/`/cleanup` одноразовые и ограничены.
- **Pull без резолва + темп + чистка (07.11, P0.1):** `cached_pull(row)` (pull с `peer_id`+`access_hash`, напр. из
  хэштег-discovery) активируется БЕЗ `get_entity` и **в обход дневного капа** (`may_activate`; лог `activation_cached`,
  кап считает только `activation_attempt`; по-прежнему один канал за тик и не во флуде). Пауза между pull-каналами =
  `pull_pause` = max(`pull_delay_seconds`, 60/`pull_max_requests_per_min`=3) — проход растягивается с ростом пула вместо
  капа на число каналов. `prune_silent_pull(ctx, read_ok)` (раз в сутки, ТОЛЬКО по каналам, реально прочитанным в этом `pull_pass` — `pull_pass`
  возвращает их множество; сбой чтения/непройденный канал не судится, не при остановленном
  мониторинге/флуде, снапшот вакансий под локом): активный pull-канал старше `pull_prune_days`=14 без `relevant`-вакансии
  за этот срок (`silent_pull_rows`) → `left` (`last_error='pruned_silent'`) + `removed_channels.txt` + одно уведомление.
  Push-строки не трогаются.
- **Ручная отписка и `/unlisten` (07.11, после живого прогона):** `detect_manual_unsubscribes` (чистое; сверка по
  username И `peer_id`; пустой/подозрительный снапшот — >50% при ≥3 — не вердикт) → `reconcile_manual_unsubscribes`
  на старте (по результату стартового `get_dialogs`, до матчинга/резолвов) и `maybe_check_manual_unsubscribes` раз в
  6 ч (СВЕЖИЙ `get_dialogs`, отметка времени — только после завершённой проверки). **Правило двух проверок:** канал
  снимается, только если его нет в двух РАЗНЫХ снапшотах подряд (`missing_in_dialogs` + `missing_observed_at`,
  порядок снапшотов — `db.next_onboard_observation`); на первом страйке на старте канал лишь не резолвится. Снятие —
  `left` + `removed_channels.txt` + одно уведомление. `/unlisten @канал` (`classify_unlisten` →
  leave / stop / stop_keep): подтверждение кнопкой (`onb:unl:go:<name>` / `onb:unl:no`), фоновая таска под
  `tg_onboard_lock` → `ctx.tg_unlisten_channel(username, leave)`; каналы из `config.yaml` (`App.config_file_channels`)
  и `was_member=1`/pull НИКОГДА не отписываются; решение об отписке — по свежему индексу диалогов, нет в нём → честный
  ответ «снял только с прослушки». Принято без фикса: совпадение username/числового id с ДРУГИМ чатом может помешать
  автоснятию (безопасная сторона — подстрахуют пруннинг и `/cleanup`).

### `hashtag_discovery.py` + `hashtag_discovery_io.py` — хэштег-discovery каналов (P0.1, 07.11)
После попытки тега тик сохраняет в meta `hashtag_last_run` JSON: UTC `ts`, `tag`,
`pages` (вызовы), `posts`, `passed`, `new_channels`, `enqueued`, `remains_before`,
`remains_after`, `stopped` (`flood`/`paid`/`cap`/`error` или null). Эти данные
использует `/status`; дневные лимиты по-прежнему считаются по action_log.
Зачем: similar/snowball замкнуты на свой пул (≈0 новых/день), а нативный глобальный поиск постов TG по хэштегу
(`channels.SearchPostsRequest(hashtag=…)`) **бесплатен** и отдаёт посты ВСЕХ публичных каналов сразу с `access_hash`
→ новые job-каналы встают в pull-чтение без единого резолва. Разведка — память `tg-hashtag-search-probe`.
- **Грабли выбора тегов (09.11, данные 2-го акка — `data/tgstat_runs.md`):** (1) СПАМ-ЗАХВАТ: популярные теги (#productmanager
  #projectmanager #pm #talentacquisition #sourcer #hrbp) — свежие посты = крипто-курс-боты/реклама с 0 просмотров, гейт их режет
  целиком → тег тратит квоту впустую; (2) крипто-теги (#cryptojobs #web3jobs) HR не дают вообще — там только dev; (3) широкие
  (#hr #recruitment #hrd) — ≈0 HR-постов после гейта. **Правило:** новый тег сначала проверять на 2-м акке (`scripts/tg_hashtag.py
  --session data/second.session search TAG --pages 2` → `analyze`; бесплатно, без упора), в бой (`data/overrides.yaml
  hashtag.tags` / `direction_tags`) — только давшие новые каналы через тот же гейт.
- **Чистое (`hashtag_discovery.py`):** `clean_tag` (`\w{1,64}`, без `#`, lower; мусор → None) · `next_tag(tags, index)`
  (round-robin) · `post_rows(messages, chats)` (страница выдачи → строки с `channel_id/access_hash/username/views/text/
  is_broadcast`) · `norm_text`/`broadcast_keys` (первые 120 норм. символов в ≥3 каналах = бродкаст-спам) ·
  **`real_rows`** — ГЕЙТ поста: `views > min_views` И не бродкаст И `catalog.job_signal ≥ min_job_signal` (=1; офлайн-
  проверка 07.11: `looks_like_job_post` ≥2 маркеров резал реальные UA/UZ/короткие вакансии — он только в скоринг) И
  маркер `target_direction` в тексте без хэштегов и контактного контекста (`direction_hit` использует
  `core.direction.direction_hit_post` и `POST_MARKERS`, по умолчанию HR; `None` отключает гейт) ·
  `channel_candidates` (только `broadcast`-каналы с username; `posts_seen/job_posts/real_posts/avg_views/spam_share`) ·
  `score_candidate` (`channel_quality`/`catalog_tier`; тир информативный, очередь по нему НЕ гейтится) · `select_new`
  (минус каталог/мониторинг/`removed_channels.txt`/любая строка `channel_onboard`) · `quota_verdict(before, after)` /
  **`attribute_quota(before, page_remains)`** → `(verdict, external_drops)` (11d, 08.11: окно страницы k = remains до/после
  неё; окно без падения при `before>0` = доказательство «наш хэштег-поиск бесплатен» → `ok`, падения в других окнах —
  ЧУЖИЕ; падение во всех известных окнах → `paid`; нет известных окон → `unknown`; рост = суточный сброс, нейтрально) ·
  `calls_left` · `enqueue_room`.
- **I/O (`hashtag_discovery_io.py`):** `check_remains(ctx, client)` (`CheckSearchPostsFlood()` без query — квоту не
  тратит; сбой → None, FloodWait → общий бэкофф; внутренний `_check_remains_locked` — без лока, для вызова изнутри
  уже взятого лока) · `search_tag` (пагинация `next_rate` + `InputPeerChannel` последнего
  поста + id; стоп без `access_hash`; каждый запрос под `ctx.tg_onboard_lock`, НЕ во время пауз 20–40 с;
  `flood_sleep_threshold=0`; учёт вызова в `action_log tg_hashtag/search_call`; **сразу после каждой страницы в том же
  локе — одна проверка квоты**, remains → meta `hashtag_quota_baseline`; сбой проверки → стоп пагинации, FloodWait →
  бэкофф; возвращает 5-й элемент `page_remains`) · `hashtag_tick` · `register_hashtag_handlers(ctx)` (колбэк
  `htg:resume`, только владелец; регистрируется в начале `part_tg_monitor.setup`) · `hashtag_loop`
  (фон `tg_hashtag`, `interval_hours`±jitter; стартует из `setup` только при `cfg.hashtag.enabled` и `onboard.enabled`).
- **Тик:** гейты (enabled, мониторинг, флуд, meta `hashtag_paid_guard`, дневной кап вызовов) → `remains` ДО (None →
  пропуск тика, класс B) → сверка с неразрешённым baseline → тег по кругу (meta `hashtag_next_index`) → `pages_per_run`
  страниц (квота после каждой) → `attribute_quota` → фильтр → новые каналы: запись в `channel_catalog` (`insert_hashtag_catalog_channel`,
  `source='tg_hashtag'`, существующие строки НЕ трогаются) + в очередь **pull** с `peer_id`/`access_hash`
  (`onboard_enqueue_with_peer`) — ТОЛЬКО пока есть место в дневном капе автопостановки (сверх — не пишем вовсе, найдутся
  следующим проходом) → одно сводное уведомление.
- **Защита от платного поиска (атрибуция, 11d 08.11):** `query=` и `allow_paid_stars` не используются никогда. Квота
  проверяется до тика и после КАЖДОЙ страницы (pages+1 проверок, лишних нет). Инцидент 07.11: ручной поиск юзера по
  постам с того же акка во время такта уронил remains 10→9 → бот отключился. Теперь: падение не на нашем вызове —
  до первого вызова (baseline > `before`) или в окне, когда другое окно доказало бесплатность — WARN в лог, поиск НЕ
  выключается. Падение во всех окнах (в т.ч. единственная страница — неоднозначно) → meta `hashtag_paid_guard` + алерт
  с цифрами и кнопкой **«Это был я — включить обратно»** (`htg:resume` → сброс `hashtag_paid_guard` +
  `hashtag_quota_baseline`, `action_log tg_hashtag/guard_reset`, сообщение-подтверждение; цикл не останавливается,
  тики с guard — no-op, поэтому рестарт не нужен). Алерт не доставлен (сбой Bot API) → guard остаётся (fail-closed),
  детали в meta `hashtag_guard_alert_pending`, тик с guard переотправляет алерт с кнопкой, пока не уйдёт.
  `hashtag_quota_baseline` пишется ДО первого запроса и после каждой страницы (защита от крэша), при `ok` = последний
  известный remains (чтобы следующий тик увидел чужое падение между тактами → WARN). Остаточный риск (принят): окно
  первой страницы включает ожидание `tg_onboard_lock` после стартовой проверки — чужой поиск в эти секунды на
  1-страничном такте даст guard (снимается кнопкой); на ≥2 страницах разрулит окно-доказательство. Совет юзеру: ручной поиск по постам — со 2-го акка.
- Конфиг `cfg.hashtag` (`HashtagDiscoveryCfg`), **по умолчанию `enabled: false`** — включается после живого прогона.
- `scripts/tg_hashtag.py` импортирует чистые функции отсюда (единый источник фильтра).

### `catalog_collector.py` + `scripts/catalog_collector.py` — сборщик ШИРОКОГО каталога со 2-го акка (09.11, ROADMAP P1)
Вне процесса бота: отдельная Telethon-сессия 2-го аккаунта (`--session data/second`, бот-сессия `jobbot.session` отвергается)
гоняет бесплатный `SearchPostsRequest(hashtag=…)` по тегам всех направлений (`config/catalog_collector_tags.yaml`, без hr/product)
и пишет новые job-каналы ТОЛЬКО в `channel_catalog` (`source='tg_hashtag2'`, `direction` = направление тега как предварительная
метка; без подписок/мониторинга/очереди/action_log/сообщений; `access_hash` в БД НЕ пишется — он per-account).
- **Чистое (`part_tg_monitor/catalog_collector.py`):** `load_tag_map` (направления из `core.direction.DIRECTIONS`, тег — ровно в
  одном направлении) · `tag_plan(tag_map, directions)` · `rotate` · `tag_result(rows, direction, catalog_names)` (гейт `real_rows`
  с `direction`, `channel_candidates`/`select_new`; `zero_view_share` — сигнал спам-захвата; `catalog_names=None` → метрики «новых»
  неизвестны, класс B) · `verdict` keep/spam/dead/unknown · `catalog_fields(candidate, direction)` (скоринг `score_candidate`) ·
  `daily_calls_left` · `flood_blocked`.
- **CLI (`scripts/catalog_collector.py`):** `--root` (база `data/` и `.env`; нужен при запуске из worktree) · `validate --pages 2`
  (БД read-only, отчёт `data/tg_hashtag_pool/collector_validate_<ts>.json`) · `collect --pages 3 --max-calls 100 --daily-cap 300
  [--dry-run]` (ротация `next_index`, каждый тег ≤1 раза за прогон). Хелперы: `session_path`, `catalog_names`, `load_state`/
  `save_state` (`collector_state.json`: date/calls/next_index/flood_until/last_call_at, атомарно после каждого вызова),
  `open_catalog` (соединение без миграций `DB.__init__` — запись в живую БД только INSERT OR IGNORE), `insert_candidate`
  (inserted/exists/locked, ретрай `database is locked` 3×), `run`, `main_async`, `main`.
- **Анти-бан:** пауза 20–40 с между любыми вызовами и между запусками (`last_call_at`); квота `CheckSearchPostsFlood()` до и после
  каждой страницы — падение относительно предыдущего значения → стоп; FloodWait → стоп + `flood_until` (оба режима); иная RPC-ошибка →
  WARN, тег пропущен; БД недоступна → стоп до вызовов; locked после ретраев → стоп без сдвига ротации.
- Дальше штатно: `fetch_channel_preview.py --source tg_hashtag2 [--since]` → `catalog_build` → `catalog_label_directions`.
- **`similar` (13.11) — похожие каналы со 2-го акка:** `similar --seeds a,b [--seed-file] [--max-seeds 8] [--daily-cap 20] [--delay 20,40]
  [--dry-run]`. На seed — РОВНО один `get_entity` + один `GetChannelRecommendationsRequest`; результаты НЕ резолвятся (берём `chats` ответа).
  Отдельный state `data/tg_hashtag_pool/similar_state.json` (date/resolves/flood_until/done): дневной кап резолвов (резолв резервируется
  в state ДО вызова — крэш не обходит кап), seed из `done` за 7 дней пропускается, FloodWait → `flood_until` + стоп всего прогона,
  будущий `flood_until` → 0 вызовов; иная RPC/ValueError → WARN, следующий seed; сеть/`locked` после ретраев → стоп (не вердикт).
  В каталог — только broadcast-каналы с публичным username, нет в каталоге, не сам seed: `source='tg_similar2'`, `direction` NULL.
  Отчёт `similar_<ts>.jsonl` (строка на seed до печати). `--dry-run` — план без подключения и записей.
  Межпроцессный лок `similar.lock` (`<pid> <iso>`): занят → STOP; старше 6 ч (по времени в файле, у битого — по mtime) →
  WARN и снимается (после жёсткого выключения ПК); снятие — `unlink(missing_ok=True)`. Seed — не канал (user/bot) → `error: not a channel`,
  WARN, следующий seed (резолв засчитан). Сеть при прогоне → `STOP: network`, exit 1 (не ошибка аргументов). Хелперы `stale_lock_reason`, `run_similar_cli`.
  Чистое: `parse_seeds(seeds, file_text)` · `rollover_similar_state(state, today)` · `select_similar_seeds(seeds, state, now, max_seeds,
  daily_cap)` → `[(seed, run|done|cap, detail)]` · `similar_candidates(chats, seed, existing)` (duck-typing, без импорта Telethon). I/O: `load_similar_state`, `run_similar`;
  `insert_candidate(db, candidate, direction=None, source=None)` — с `source` пишет title/subscribers/channel_id + source, direction NULL.
- `scripts/catalog_build.py --new-source NAME` (13.11; slug, по умолчанию `tgstat`) — источник ТОЛЬКО для новых каналов из пулов
  (веб-поиск → `web_search`); существующие строки и проход discovery-кандидатов не меняются.

- **`/smoke` удалён из бота (#148 п.8, 13.11, решение владельца «должен быть локальным»):** `smoke.py`/`smoke_io.py`, команда,
  параметры `smoke_title`/`smoke_info` в `_process_message`/`_deliver_row` убраны. Остатки на стороне БД (`is_test`, `delete_test_tg_vacancies`)
  и защита исторических тестовых строк в HH/аутриче оставлены.
- **`is_test` в общем пути (исторические строки):** `_process_message`/`_deliver_row(is_test=True)` — без discovery `harvest`, без `_sender_username`,
  без записи `action_log`, контент-/similar-дедуп обходится, `mark_hh_delivered` не ставится, карточка с 🧪-заголовком; HH-дедуп,
  скоринг, штраф/плашка релокации, порог по сырому и кнопки — как у живых. Ретрая нет (тестовые вне `tg_retry_candidates`).

### `login.py` — разовая авторизация Telethon (`python -m part_tg_monitor.login`).

### Общий хелпер доставки — `core/hh_delivery.py`
`delivery_lock` (общий asyncio-лок HH-карточек и TG-доставки — одна карточка за раз), `extract_hh_ids(text)` (id HH-вакансий
из ссылок в посте), `delivery_decision(ids, shown, statuses)` — не слать TG-пост, если та же HH-вакансия уже показана/обработана
(B56: дубль HH↔TG). Зовут `part_tg_monitor/__init__` и `part_hh.runner` (поздний импорт против цикла).

## Инварианты-грабли (сводно)
- **До первого полного профиля ничего не читаем (#150 К5, 14.11):** Telethon подключается в `setup`, но живой обработчик
  (`_register`), стартовый догон (`resume_backfill`), джобы `tg_health`/`tg_pulse`/`tg_retry` и все петли части отложены через
  `core.background.defer_until_ready`/`start_background_loop` и стартуют после анкеты без перезапуска (`release_deferred`).
  Перед регистрацией обработчика и догоном `_filter_inherited_channels(entities, monitored, config_file_channels, current)` (чистая)
  убирает каналы конфиг-файлов, которых уже нет в текущем `cfg.tg_monitor.channels` (сброс унаследованных на первом профиле);
  горячее добавление канала теперь сначала пишет его в `cfg.channels`, чтобы фильтр его не выкинул.
- **Фоновые вызовы Telethon, покрытые #300 / B115, #301 и #305, — с таймаутом:** через `core.background.call_with_timeout`
  (итераторы — через корутинный сборщик): health-check, догон, discovery (`GetFullChannelRequest`, `get_messages`,
  `GetChannelRecommendationsRequest`), `part_tg_outreach/replies_io.scan_replies`, `pull_pass`, онборд/`existing_subs`
  (включая `get_dialogs`, join/mute/archive), `post_search_io` и хэштег-поиск (`SearchPostsRequest` и проверки квоты), старт `setup`
  (`connect` с ретраями, `is_user_authorized`, `get_dialogs`), `/cleanup`/`/unlisten`/`_prune_membership` (`LeaveChannelRequest`),
  история авто-пинга (`iter_messages`). Таймаут = transient (класс B): WARN + retry/skip, не вердикт; `tg_onboard_lock`
  освобождается. Таймаут стартовой проверки авторизации ≠ «не авторизован»: WARN и остановка setup без ложного совета логина.
  Резолвы — таймаутом гейта `core/resolve_gate`.
- **Резолв троттлится всегда** (`get_dialogs` на старте, кап на ручном, бэкофф в discovery) — анти-бан №1.
- **Класс A** во всех классификаторах (через `_kw_hit`), не подстрокой.
- **Класс B:** LLM-сбой/сбой доставки → `error`/`new` + ретрай-job (`retry_count`, бэкофф, кап → `failed` + алерт), не вердикт; FloodWait → бэкофф (не invalid); урезанный пул → алерт, не тишина.
- Дедуп по `content_hash`/`tg_seen`; в `_deliver_row` (не для `is_test`) — `tg_content_digested` → `tg_similar_digested` →
  `tg_contained_digested` (B79: тот же пост из другого канала с промо-хвостом/шапкой ≤20%, числа совпадают в общей части, окно 48 ч) →
  `status='duplicate'`. Известный предел: нечисловая приписка ≤20% (другая компания в шапке) схлопнется
  (зафиксировано тестом). Цифры в хвосте/шапке (`@hr_top24`) дубль НЕ блокируют.
- **B80 — хвост-@канал ≠ способ отклика:** `classify_apply(text, contact, body_text=)` — если TG-контакты только в последних
  `APPLY_TAIL_LINES=2` непустых строках видимого текста (`_telegram_contacts_only_in_tail`) и есть hh/linkedin/site-ссылка →
  отклик по ссылке; `@` в теле → telegram как раньше; строка хвоста с призывом (`_RE_APPLY_CTA`, без учёта самих @/t.me;
  подъём вверх через строки без слов до `APPLY_CTA_LOOKBACK_LINES`=3, строка со словами/ссылкой останавливает; слова призыва — без
  ссылок; значки `_APPLY_CTA_SYMBOLS` 📩 ✉) → telegram. B113 (#294): почта в хвосте рядом с @/t.me-контактом (не ссылкой на пост
  `t.me/канал/123`) → личный контакт, telegram; в промо-ветке порядок hh → linkedin → почта → сайт. Рекламная/админская строка
  (`_is_promo_admin_line`, «89а») в правиле почты не участвует и почту для отклика не даёт.
- **Хэштег-поиск:** только `hashtag=`, никогда `query=`/`allow_paid_stars`; падение `remains` на НАШИХ вызовах (во всех
  окнах страниц) = стоп + алерт с кнопкой «Это был я»; чужое падение (вне наших вызовов) = WARN, не стоп.

## Связи
- **Зовёт:** Telethon, `core/text_gen` (relevance), `core/db`, `core/background`, `core/flood`, `ctx.notifier`.
- **Кто зовёт:** `main.PARTS`; `core/diagnostics` (`/new_channels`,`/similar`,`/review` → discovery;
  `/channels`,`/channels_status`,`/cleanup` → очередь онбординга через `ctx.tg_cleanup_channel`/`tg_onboard_lock`);
  `part_tg_outreach` читает вакансии из БД, что пишет монитор.

- `pick_direction(active, weights, calls_today)` выбирает направление по отставанию от доли; вызывающий исключает направления без тегов. Индексы тегов раздельны, старый индекс переносится для target_direction; общий лимит сохраняется.
- `direction_tag_lists(cfg, directions)` выбирает списки тегов с хотя бы одним валидным тегом; `target_shares(active, weights)` нормализует веса доступных направлений. Их используют тик и диагностика. Отсутствие валидных тегов логируется не более раза на направление за процесс.


### Сигнал пула каналов (B85)
Discovery проверяет посты через `generic_vacancy` (ключи, общие стоп-слова и `job_signal`), затем через LLM с нейтральным профилем НАПРАВЛЕНИЯ ОСНОВНОГО профиля без персональных ограничений (11.11, `part_tg_monitor/screen_profile.py`, чистый): `discovery_directions(app) -> list[str]` — направления ВСЕХ профилей (`profile_direction`, без дублей; #148 п.2, 14.11 — отменяет решение 11.11 «только основной»), профиль без направления пропускается с однократным WARN, фолбэка на `hashtag.target_direction` нет; `neutral_screen_profile(directions) -> Profile | None` — «любая вакансия направления, любой грейд/формат», примеры ролей из `_ROLES`, reject = по 2 роли других направлений + не-вакансии. Для `['hr']` — РОВНО прежний `NEUTRAL_HR_PROFILE` (регресс-тест). Неизвестные коды выкидываются; не осталось ни одного → `None` + однократный WARN, без HR-фолбэка: канал НЕ судится (остаётся кандидатом на повтор). Профиль считается ОДИН раз на канал (до цикла постов); направления проверяются по `_ROLES` (направление из `MARKERS` без примеров ролей = неизвестное, тест `set(MARKERS) <= set(_ROLES)`). Служебные пути t.me `_SKIP` = `core.text_match.TG_SERVICE_PATHS` (общий с `core/onboard`). **Известное ограничение (решение владельца 11.11):** `SCREEN_RULES_VERSION` не зависит от направления — при смене направления основного профиля прежние вердикты скрининга НЕ пересчитываются (пересчёт = массовые резолвы → риск FloodWait); без textgen совпадения считаются релевантными без LLM. Проверка останавливается на `value_relevant_full` релевантных постах, а доля считается по всей выборке непустых постов. Ошибка LLM оставляет кандидата без сохранения результата для повторного скрининга. Перед авто-добавлением `SCREEN_RULES_VERSION = 3` (v3 — проверка агрегатора, #275 19.11) проверяется по `screened_at` и постоянной границе `kv.discovery_screen_rules_v3_since`; старые и недатированные auto-строки возвращаются в очередь скрининга. `value_score` не учитывает домен; `domain_posts` остаётся информационным. `has_recent_generic_vacancy(posts, cutoff, filter_cfg)` определяет активность по времени публикации (если оно отсутствует — сохранения); наивное время трактуется как UTC, некорректное — как не свежее. Pruning мониторинга и pull сохраняет канал при свежей общей HR-вакансии или прежнем релевантном сигнале; ограничения срока наблюдения, read_ok и FloodWait сохраняются.

## Скоринг v2 в тени (11.11, кусок В)
- `_deliver_row`: после оценки v1 и проверки порога (`low_match` → терминал, v2 НЕ считается) зовёт
  `core.scoring_v2_shadow_io.with_v2(ctx, apply_text, scores, best_key)` — только профиль-победитель. Результат дописывается
  в `tg_vacancies.match_scores` (`update_tg_vacancy`, в `try/except` + WARN); при сбое записи карточка идёт без v2.
- Карточка: строка «🧪 v2: N%» из `match_lines(..., show_v2=True)` (отложенная карточка `tg_deferred_card` строку не показывает); под рядом «📌 Отложить / 👎 Не интересно» — ряд с кнопкой
  «🧪 разбивка v2» (`v2b:tg:<vac_id>`), только когда v2 есть. Обработчик — в `core/scoring_v2_shadow_io.setup`.
- На порог, статус, `match_score`, выбор профиля и доставку v2 не влияет.
- **v2 считается ПОД локом доставки, как v1 (решение 11.11, заход 3):** лок не отпускается и повторных проверок строки/
  дедупа после v2 нет — поведение v1 то же, что до v2. Чтобы зависший провайдер не держал очередь карточек, TG передаёт
  `with_v2(..., timeout=_V2_TIMEOUT)` = 15 с (константа модуля; общий `V2_LLM_TIMEOUT` = 20 с — для HH/Хабра), а вызов идёт
  в отдельном пуле v2 (пул занят → `None` сразу). Таймаут → карточка уходит без строки и кнопки v2, лок освобождается
  обычным порядком. HH-дедуп и контент-дедуп вынесены в локальную `_dedup()` и зовутся один раз в начале.
