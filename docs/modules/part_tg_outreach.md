# part_tg_outreach — аутрич рекрутёру в Telegram (Часть 3)

## Назначение
По вакансии с telegram-контактом пишет рекрутёру в ЛС (Telethon, user-аккаунт) — по подтверждению
кнопкой (ручной путь) или по флагу автопилота. Генерация через `text_gen.outreach` на языке вакансии,
выбор профиля пикером (`choose`). Точка входа `async def setup(ctx)` (кнопка `tgout:` на карточке
вакансии + команды `/outreach_on`,`/no_contact`).

## Под-сервисы
### `__init__.py` — задачи и доставка
- `outreach_task(ctx, vac_id)` — ручной путь, **цикл состояний choose→confirm (паритет с HH-отк­ликом)**:
  `_prepare` (валидация+резолв) → `choose(allow_cancel=True)` пикер профиля → `outreach` черновик →
  `_draft_warnings` (08.11: guard + «стиль: …» по `cover_gap_warning` + «нейро: …» из `letter_flags`, в одном блоке ⚠️,
  кап 10; автопилот флаги только логирует INFO, `_blocking_violations` их игнорирует; 09.11 + пункты кодовых фраз
  `code_phrase.confirm_lines`, строки «🔑» `phrase_keys` над заголовком, и в `mail_task` тоже) → `confirm(allow_back=True)` → `_deliver`. **⬅ Назад** на
  confirm → пере-выбор профиля (перегенерация письма). **Отмена** (CHOOSE_CANCEL на выборе ИЛИ skip на
  confirm) → **триаж** `triage(TG_TRIAGE_OPTIONS)`: Написать→рестарт диалога; Отложить→`outreach_status='deferred'`;
  Не интересно→`'declined'`. Статусную запись триажа держит `_send_lock` + ре-чек `expected_status`
  (не затирает решение, принятое во время in-flight отправки); уведомления — вне лока.
  **Предупреждение, если контакту уже писали** (`tg_outreach_contacted:<key>` в meta).
  **С 12.11 (#108):** ручной «Написать» и email-черновик зовут `outreach_draft(...)` — в шапке confirm/уведомления блок
  «🧭 Сомнения рекрутёра» (до 3 строк «сомнение → чем снять / нечем снять — подумай»; только владельцу, в отправляемый текст и
  `bot_draft` не попадает); `has_cv` = есть ли файл CV (`effective_cv_path`, в автопилоте путь берётся ОДИН раз и для генерации, и для
  `_deliver`; email — `has_cv=False`). Длинный текст (> подписи) уходит первым, CV вторым: если CV не отправилось — алерт владельцу
  «⚠️ Текст ушёл, а CV не отправилось — пришли CV @… вручную» + WARN.
  Черновик генерится `outreach(..., with_signature=False)` (в ЛС подпись не нужна; рамка грейда — по первым 3 строкам поста, 09.11); CV профиля-победителя
  (`effective_cv_path(ctx, chosen)`) прокидывается в `_deliver(cv_path=...)`.
- **Колбэк `tgdefer:` (`on_defer_cb`, 07.11 — «📌 Отложить» на карточке мониторинга):** гард `_active`
  (дабл-клик + открытый `tgout`-диалог → «Уже обрабатывается»); под `_send_lock` `outreach_status`
  `None`/`pending`/`no_contact` → `deferred`; уже `deferred` → «Уже в отложенных»; иное (sending/sent/declined/
  skipped/needs_manual) → алерт «Статус уже изменился». Гонку с начатым ручным аутричем закрывает гейт
  `expected_status` в `_deliver`; автопилот берёт только `None`/`pending`. `_prepare(silent=True)` после
  `await _resolve` пишет `needs_manual` только если статус ВСЁ ЕЩЁ `None`/`pending` (не затирает свежий `deferred`;
  локальный хелпер `mark_needs_manual_if_pending`).
- **Колбэк `tgapplied:` (`on_applied_cb`, 11.11 — «✅ Откликнулся вручную» на карточке-ссылке):** гард `_active`
  (дабл-клик / открытый `tgout` → «Уже обрабатывается»); под `_send_lock`: `user_feedback` не NULL или статус вне
  `None`/`pending`/`no_contact`/`needs_manual`/`deferred` → «Статус уже изменился»; `sent` → «Уже отмечено как отклик»
  (идемпотентно, без записи и лога); по ссылкам hh.ru поста уже есть HH-отклик (`tg_hh_already_applied(ctx, row)` —
  `extract_hh_ids` из text+apply_url → `hh_already_applied`) → «На HH уже есть отклик — не дублирую» (та же проверка в
  `/deferred` и «без реакции»; там 'manual' принимается только из `needs_manual` или если вариант есть в
  `tg_deferred_options` текущей строки); иначе `db.tg_mark_applied_manual` (`sent`+`outreach_by='manual'`) → `action_log`
  `tg/applied_manual` (не для is_test), на карточке остаются только url-кнопки, «✅ Отметил как отклик». Строка уходит из
  `/deferred` и «без реакции», в сводке — «по ссылке», в воронке — TG (руками).
- `tg_deferred_options(row)`: для action `open` (внешняя ссылка) добавляет `('manual', '✅ Откликнулся вручную')` —
  `show_deferred`/`show_no_reaction` (`part_hh`) по нему зовут `tg_mark_applied_manual` под `_send_lock`.
- `tg_deferred_card(row, candidate_location='', profiles=None)` / `TG_TRIAGE_OPTIONS` — толерантный рендер карточки (мэтч с ключом профиля, headline и причиной через `match_lines`; плашка `RELOCATION_BADGE` после
  мэтча, если `relocation_verdict(text, location) == RELOC_ABROAD`; location — профиль-победитель через `profile_for_vacancy`, 09.11; + `AGENCY_BADGE` «🏢 Агентство», если `agency_verdict(text) == AGENCY`, 09.11; + `LOW_INFO_BADGE` «⚠️ мало данных», если `low_info_post(text + apply_url)` — признак в БД не хранится, вход как у ретрая, B87 10.11; полный `text`, обрезка только чтобы вся карточка ≤3800 символов, 07.11; фолбэк `match_score`, битое → без строки; `deferred_action("phone")` → `show`: без «Написать», номер виден в карточке) и
  набор триаж-кнопок; переиспользуются `part_hh.show_deferred` для TG-строк в едином `/deferred`.
- **`tg_deferred_options(row)` / `tg_deferred_open(ctx, row)` (07.11, «Открыть» в `/deferred`):** первая кнопка
  триажа по `routing.deferred_action` — `email` → «✉️ Черновик письма» (`mail`, зовёт `mail_task`; mailto Telegram в
  URL-кнопке не принимает); hh/linkedin/site с валидным http(s) → «🌐 Открыть»/«🟥 Открыть на HH»/«💼 Открыть LinkedIn»
  (`open`: триаж умеет только колбэки, поэтому по нажатию шлётся отдельное сообщение с URL-кнопкой; отказ Telegram
  при отправке → WARN + ссылка текстом); иначе (telegram/none/forward/битый URL) — «✍️ Написать» как раньше.
  Статус после open/mail остаётся `deferred`.
  `deferred_mail(ctx, vac_id)` — обёртка `mail_task` с тем же гардом `_active` (`('tgmail', id)`), что и колбэк карточки
  (нет двойного черновика). Сбои отправки/черновика/отклика в `/deferred` → WARN + уведомление, цикл не обрывается.
  Колбэк `tgout:`/`tgmail:` занимает `_active` ДО `await cb.answer()` (без окна гонки). Тип контакта НЕ перепарсивается — берётся `apply_method`/`apply_url`,
  посчитанные при приёме (`filtering.classify_apply`).
- `_prepare(ctx, vacancy, *, silent)` — гейты до отправки: метод = telegram и не forward; статус не
  sent/needs_manual; есть юзернейм (`target_username`); доступность (`_available`); резолв
  (`_resolve` → общий гейт `core/resolve_gate`: замок + пауза + общий суточный бюджет; `ResolveDeferred` = отложить, статус не трогаем); маршрут (`entity_route` = send только для живого юзера, не бот/канал/группа).
- `_deliver(ctx, …, auto, expected_status=None, cv_path="")` — под `_send_lock`. **Статус пишется в БД ДО уведомления**
  (сбой нотификации не вызовет повторную отправку). Ручной путь: гейт `current != expected_status` (TOCTOU —
  не слать, если статус сменился во время диалога). Обработка ошибок отправки: `PeerFloodError` → спам-флаг
  `tg_outreach_disabled` + отключить аутрич (ждёт `/outreach_on`); `UserPrivacyRestricted`/`UserIsBlocked`
  → needs_manual; FloodWait → бэкофф + статус pending (ретраибельно), **но при `expected_status=='deferred'`
  остаётся `deferred`** (переоткрытая отложенная не становится autopilot-eligible); иначе needs_manual.
  **CV-аттач:** `cv_path` (из биндинга-победителя через `effective_cv_path`; в single-mode — `cfg.cv_path`;
  оба пути пишет онборд сам, см. [part_onboard](part_onboard.md)) → `send_file(ent, path, caption=text)`;
  пусто → как раньше `send_message`. **Нет файла** по пути → WARN+алерт+`needs_manual` БЕЗ отправки (класс B —
  не слать молча без обещанного CV). Длина caption меряется в UTF-16 (`_tg_len`, лимит Telegram 1024): при
  >1024 текст шлётся сообщением и коммитится ОДИН раз (sent+мета+счётчик), CV досылается `send_file` best-effort;
  при сбое досыла — мягкий алерт БЕЗ реверта в pending (анти-задвоение). `_tg_len(s)=len(s.encode('utf-16-le'))//2`.
- **Метка письма (#298, 24.11; раньше — `manner`/`neutral`, ещё раньше — `builder`):** `outreach_task`/`autopilot_tick` берут
  `text_gen.letter_variant(style_gate.voice_of(ctx))`, которая всегда возвращает `whole`; `_deliver(letter_variant=)` пишет её в
  БД; в confirm не показывается; `mail_task` метку не пишет. Детектор флагов (`_draft_warnings(ctx, profile, draft, vacancy_text)`, `_autopilot_draft_block`) получает только кодовые фразы вакансии (`safe_phrases`); концовок тона больше нет (#195). `validation_warnings(result)` добавляет в ручную карточку ошибки проверок и замечания судьи, а в автопилоте и тени любая такая строка блокирует черновик до ручной проверки.
- **Пара черновик→итог (09.11):** `_deliver(..., *, letter_variant, bot_draft=None)` — ручной путь и автопилот передают сгенерированный черновик,
- **#190 Ч3:** `_deliver(..., letter_profile=None)` пишет `letter_profile` вместе с `bot_draft` (ручной путь — выбранный профиль, автопилот — `best_key`) и после успешной отправки (не `is_test`) зовёт `voice_learning_flow.schedule(ctx, letter_profile)`.
  при `sent` пишутся `bot_draft` + `letter_variant` (обязательная метка из вызова; итог — `outreach_text`); `mail_task` не пишет.
- **🧪 Тестовые вакансии (`is_test=1`, исторические строки; `/smoke` удалён 13.11):** `outreach_task` не зовёт `_prepare`/`_resolve` — адресат `me`
  (Избранное), заголовок confirm «🧪 Смоук: письмо уйдёт в Избранное (Saved Messages), НЕ рекрутёру»; `_available(skip_limit=True)`
  (спам-флаг и флуд проверяются, дневной лимит — нет); при `sent` НЕ пишутся `tg_outreach_contacted:*` и дневной счётчик. Второй
  барьер в `_deliver`: тестовая строка + адресат не `me` ИЛИ `auto` → ERROR + уведомление, отправки нет. `autopilot_tick` отбрасывает
  тестовую, даже если запрос её вернул. `tgdefer:`/`tgskip:` меняют статус, но не пишут `action_log`. CV-аттач — как у живых.
- `autopilot_tick(ctx)` — фон: кандидаты с `match ≥ autopilot_min_match` (по умолчанию 80); `autopilot_checks` до `_prepare` проверяет полноту профиля, массовый подбор и формат по профилю-победителю (см. scoring.md «autopilot»). Неполный профиль или отсутствующий победитель → пропуск без изменения статуса и записи в тень, один WARN на ключ профиля за тик. Другие блокировки в live → `needs_manual` под `_send_lock` и уведомление; ручная отправка не гейтится. Повторный контакт исключён, пустой черновик после трёх попыток → `needs_manual`; общая проверка черновика блокирует утечку образца, кодовую фразу и подозрительное содержимое. Профиль и CV берутся по одному ключу-победителю; победитель обязан быть активным профилем, в single-mode используется дефолтный профиль.
- Решение юзера 10.11 (для профиля `remote_only`): страны «готов к переезду» автопилоту НЕ достаточны — офис/гибрид за рубежом без явной релокации → блок (needs_manual).
  С #148 п.5 (13.11) для профилей `hybrid`/`office`/`any` офис/гибрид проходит, если страна офиса распознана и входит в `location_country`/`relocation_ready` профиля.
- `effective_mode` выбирает `off`/`shadow`/`on`: legacy `tg_outreach=true` включает `on`, когда режим `off`; meta `tg_autopilot_stopped` принудительно выключает. `/autopilot_off` ставит стоп, `/autopilot_on` снимает, меню циклически меняет конфигурацию. Тихие часы и отдельный суточный лимит проверяются повторно под `_send_lock` в `_deliver`.
- `shadow` слепо записывает решения в `tg_autopilot_shadow`, без вызовов Telegram и записей в `tg_vacancies`; использует те же проверки черновика и `_can_send`. При симулированном дневном лимите строка не записывается и кандидат оценивается позже в пределах `shadow_silence_days`. `/shadow` сравнивает решения с действиями владельца.
- `mail_task` — черновик письма для email-вакансий (отправку делает человек).

### `routing.py` — чистые маршрутные решения
- `contact_key(username)` — нормализованный ключ контакта (для дедупа «уже писали»).
- `target_username(contact, sender)` — юзернейм из контакта, фолбэк на отправителя поста.
- `entity_route(is_user, is_bot, is_group)` → `send`/`open` (ЛС только живому человеку).
- `button_route(method, url, vac_id, origin_kind)` → кнопка карточки: TG-аутрич (не forward) /
  email-черновик / внешняя ссылка (hh/linkedin/site, только http(s)).
- `manual_applied_allowed(route, hh_route, hh_applied=False)` (11.11) → показывать ли «✅ Откликнулся вручную»: url-маршрут, нет кнопки HH-отклика и на HH ещё не откликались.
- `tgskip:` (`on_skip_cb`) на уже учтённом отклике (`outreach_status='sent'`) → «Статус уже изменился», без записи.
- `hh_apply_route(hh_ids, vac_id, apply_url=None)` (08.11, P1 11b) → `("🟦 Откликнуться через HH", "callback",
  "tghh:<vac_id>:<hh_id>")` или None: hh_id из `apply_url`, если он среди `hh_ids`, иначе первый. Колбэк обрабатывает
  `part_hh` (`apply_from_tg`), не этот модуль.
- `deferred_action(method, url, origin_kind)` → `("write"|"mail"|"open", details)` для `/deferred`: email → mail,
  url-маршрут `button_route` → open (label, url), иначе write; битый URL (`urlsplit` ValueError) → write, не падение.

### `autoping.py` + `autoping_io.py` — авто-пинг молчащему рекрутёру (#116, 18.11)
Один короткий пинг рекрутёру, не ответившему на наш ЛС-аутрич ни разу. Включён по умолчанию (`tg_outreach.autoping.enabled`, кнопка в «⚙️ Настройки TG»), не зависит от автопилота откликов (свой флаг, свои тихие часы, `/autopilot_off` не гасит). Режима «тень» нет.
- **Чистое (`autoping.py`, без I/O):** типы `PingRow` (строка аутрича: vac_id, контакт, sent_at, ping_count, ping_last_at, outcome, feedback) и `PingTarget` (кого пингуем: vac_id, контакт, silent_days, pings_before); `eligible_pings(rows, replied_contacts, now, *, silence_days, max_pings, not_before)` — контакт без ответа (нет в `tg_threads`, нет исходов reply/interview/offer/reject и `user_feedback` ни у одной его вакансии), тишина ≥ N дней от последнего НАШЕГО сообщения (аутрич или пинг), пингов контакту < max, последний аутрич отправлен не раньше `not_before` (момент первого тика); один пинг на контакт (вакансия последнего аутрича), самые тихие первыми. `has_incoming(messages)` — в диалоге есть входящее (живая проверка перед отправкой). `phrase_problem(phrase, russian, outreach_text, max_chars)` — кодовая проверка фразы: длина, ≤ 2 предложений, язык аутрича (`letter_lang.is_russian`), без цифр/ссылок/@ и без тире «—»/«–», без имён, которых не было в аутриче; `build_ping_prompt` (манера человека + 2 образца голоса, текст аутрича — недоверенные данные), `clean_phrase`, `fallback_phrases(profile_phrases, cfg_phrases, russian)` (профиль → конфиг), `pick_fallback(phrases, counter)` (ротация по кругу).
- **I/O (`autoping_io.py`):** `autoping_tick(ctx)` — задача планировщика `tg_autoping` (интервал `autoping.interval_min`, тихие часы `autoping.quiet_*`); первый тик пишет kv `tg_autoping_started` — пингуем только аутрич, отправленный после него; не более `MAX_TRIES_PER_TICK`=3 кандидатов за тик, один пинг. `_send_ping` → `SENT`/`NEXT`/`STOP`: резолв через общий гейт `resolve_gate` (`ResolveDeferred`/FloodWait → `STOP`, прочий сбой → `NEXT`), маршрут «живой юзер», read-only чтение последних 30 сообщений диалога (входящее → мета `tg_autoping_skip:<контакт>`), `make_phrase`, под `send_lock`: ре-чек вакансии, `tg_mark_ping` ДО `send_message`; при ЛЮБОМ сбое отправки, кроме `UserPrivacyRestricted`/`UserIsBlocked`/`PeerFlood`, отметка откатывается (сбой ≠ вердикт); FloodWait → `set_flood_backoff` + `STOP`; `PeerFloodError` → `tg_outreach_disabled` + `STOP`. Пинг уходит МОЛЧА (решение «8б»: без уведомления; алерт только про PeerFlood); итог — строка «📨 Авто-пинги рекрутёрам: сегодня N · всего M» в `/metrics`. Суточный счётчик мета `tg_autoping_sent:<день>`. `make_phrase(ctx, profile, outreach_text) → (фраза, 'llm'|'fallback'|'none')`: нейросеть через публичный `textgen.classify_short(prompt, 80)` (решение владельца «1а»; манера — `person_voice`/`letter_manner.manner_rules`), не прошла проверку (в т.ч. «—»/«–») или недоступна → запасная фраза с ротацией (мета `tg_autoping_rotation`); фраз нет — пинга нет.
- Пингуем только: `outreach_by='bot'` ЛС по ОПУБЛИКОВАННОМУ контакту (`target_username(..., allow_author=False)`, как автопилот #251). Смоук — `scripts/smoke_116.py`.

### `replies.py` + `replies_io.py` — трекер TG-откликов и ответов (07.11, Слайс 2 авто-статистики)
Свой аккаунт = видим обе стороны ЛС с рекрутёром. **Только чтение, 0 резолвов:** пиры — через `iter_dialogs`
(`tg_replies.dialogs_limit`), история читается ТОЛЬКО у личных диалогов, чей username (`entity.username`/`usernames`)
совпал с контактом вакансии (`target_username`/`contact_key`); пауза 1–3 с между диалогами; FloodWait → `set_flood_backoff`, стоп.
- **Чистое (`replies.py`):** `has_interview_link(text)``has_link_word(text)` / `invites_to_interview(text)` (#116: слово «ссылка/ссылку» по границе слова = собес, КРОМЕ «ссылку на (своё) резюме/CV/портфолио/LinkedIn»; в `plan_dialog` `interview_link` = `invites_to_interview` ПОСЛЕДНЕГО входящего, `link_seen` = приглашение было в любом из новых; в `scan_replies` итог `reply` при `link_seen` → `interview` (позднее нейтральное «жду вас» собес не теряет; позднее `reject` от LLM побеждает; новых вызовов LLM нет)),  (хосты Zoom/Meet/Calendly/Telemost по разбору URL, класс A —
  `notzoom.us`/`zoom.us.evil.com` не матчатся) · `pick_vacancy(candidates, msg_at)` (самая свежая вакансия контакта,
  опубликованная ДО сообщения) · `build_classify_prompt`/`parse_classification` (ровно один токен
  INTERVIEW/REJECT/OFFER/QUESTION; мусор → `None`, не вердикт; B88: мягкий отказ — «скрининг на паузе / собрали пул / напишем, если изменится / резюме в базе / выбрали других» = REJECT, но приглашение/оффер в том же сообщении важнее; простое «спасибо, посмотрим» = QUESTION) · `merge_outcome(prev, new)` (не понижает; `reject`
  перебивает всё, кроме `offer`; поверх `reject` — только `interview` или `offer`) · `plan_dialog(...)` → `DialogPlan` (первое
  исходящее после вакансии → «откликнулся вручную», если бот ещё не слал; входящие → вакансия ПОСЛЕДНЕГО исходящего;
  медиа-only исходящее (CV без подписи) = отклик; медиа-only входящее = `reply` без LLM; сервисные — игнор;
  входящие до сохранённого `last_in_msg_id` включительно пропускаются для соответствующей вакансии).
  Сообщение диалога на входе `plan_dialog` — тип `Msg` из `replies.py` (`id`, `at_iso`, `out`, `text`, `media`, `service`;
  не путать с `form_state.Msg` анкеты онборда).
- **I/O (`replies_io.py`):** `scan_replies(ctx, announce=False)` — под локом; пропуск, если выключено/нет клиента/
  флуд/мониторинг на паузе. Курсор на пира `kv tg_replies_cursor:<peer>` + текущая вакансия `tg_replies_current:<peer>`
  (двигаются ТОЛЬКО если диалог обработан без сбоя классификатора — класс B: сбой LLM ≠ вердикт, перечитаем). Ссылка
  созвона в последнем текстовом сообщении → `interview` без LLM; если после ссылки пришёл текст, сообщения идут по порядку
  в `TextGen.classify_short`, промпт отдаёт приоритет последнему. Обработанные входящие не классифицируются повторно,
  а несохранённые при сбое повторяются. Запись исхода — compare-and-set `tg_set_outcome_if`
  с одной повторной попыткой. Тексты сообщений НЕ логируются и НЕ кэшируются (уходят только в LLM — решение юзера 07.11).
  Одно сгруппированное уведомление «📬 TG-отклики»; сбой уведомления = WARN, не ошибка скана.
- **Новое сообщение без смены итога (#143, 13.11):** если в уже идущем диалоге пришло новое входящее, а итог вакансии не
  изменился, — отдельное уведомление «💬 @user написал(а) по вакансии «<первая строка текста вакансии>»: <~150 символов, обрезка
  по слову с «…»>» + кнопка «Открыть диалог» (`https://t.me/<username>`; без валидного username — без кнопки). Чистое:
  `snippet(text, limit=150)` · `vacancy_title(text, vac_id)` (нет текста → `#id`) · `new_message_notice(username, title, text)`
  (медиа-only → «📎 вложение без текста») · `dialog_url(username)` · `should_notify(last_in_id, notified_id, outcome_changed)`.
  I/O: `_send_notice(...)`; kv `tg_replies_notified:<peer>:<vacancy>` = id последнего входящего, о котором владелец уже знает
  (итог сменился → ставится без «💬», его покрыла сводка). Первый прогон (ключа нет): база = курсор пира (то, что было
  обработано ДО выката; новые сообщения выше курсора — уведомляются), у ни разу не сканированного пира — последнее входящее
  (историю не заливаем). База пишется в kv `tg_replies_pending:<peer>:<vacancy>` ДО `tg_thread_upsert` (крэш между записью и
  отправкой не теряет уведомление). Сбой отправки (класс B) → WARN (только имя класса исключения), ключ не ставится, pending остаётся;
  следующий скан перечитывает ОДНО сообщение `client.get_messages(entity, ids=last_in_msg_id)` у уже полученного из `iter_dialogs`
  entity (это чтение истории, не резолв) и повторяет. FloodWait на перечитке → общий бэкофф. В `result` и логе — `notices`;
  при `announce=True` и отправленных «💬» сообщение «без изменений» не шлётся. Текст сообщения НЕ сохраняется — только id.
- **Проводка:** джоб `tg_replies` каждые `tg_outreach.replies.every_hours` (3 ч), первый запуск через 5 мин после старта;
  команда `/tg_replies` и кнопка панели `do_tg_replies` (ручной прогон отдельной задачей через общий `start_replies_scan(ctx)` → `_replies_job(announce=True)`, задача трекается в `_reply_tasks`). `_deliver` ставит `outreach_by='bot'`.
- **После `/code-review high` (07.11):** окно «до индексации» `pre_ingest_grace_hours=48` (сообщение рекрутёру, написанное
  до того, как бот увидел пост, тоже считается); после `max_classify_failures=3` подряд сбоев классификатора по пиру —
  фолбэк `reply` (факт ответа) и курсор двигается (иначе диалог «слепнет» навсегда); отметка «вручную» — под общим
  `part_tg_outreach/locks.send_lock` с перечиткой статуса (гонка с ботовой отправкой); Saved Messages (`is_self`)
  игнорируются; промпт классификатора — тексты в разделителях как недоверенные данные (prompt-injection); в WARN
  сбоя — только имя класса исключения.
- **Грабли #143 (приняты 13.11):** доставка «💬» — «хотя бы раз»: крэш между отправкой и записью ключа даст дубль при повторе (узкое окно); после простоя, если новых сообщений больше `messages_per_dialog`, одна пачка рекрутёра может дать 2+ «💬» за несколько сканов.
- **Известное ограничение:** если рекрутёр опубликовал новую вакансию, пока вы переписываетесь по старой, следующее
  исходящее припишется НОВОЙ (эвристика «свежайшая до сообщения»); вакансия, ещё не `digested` на момент скана, может
  пропустить сообщения (курсор общий на пира).

## Инварианты-грабли
- **Пустой профиль (`core.config.profile_is_empty(ctx.app.profile)`, 12.11) — блок отправки:** кнопки `tgout:`/`tgmail:` →
  алерт «Профиль не найден — пройди /onboard» (без LLM); `outreach_task`/`mail_task`/`_deliver` → `core.onboard_gate.PROFILE_REQUIRED_TEXT` (#150 К5),
  `outreach_status` НЕ меняется; `autopilot_tick` (тень и вкл) — тихий выход, WARN раз за процесс (`_profile_missing_logged`).
- **Анти-бан:** резолв — через общий гейт `core/resolve_gate` (замок, пауза `tg_resolve.gap_seconds`, общий бюджет с резервом для ручного аутрича, FloodWait тормозит все места; #7/#251); сбой резолва ≠ вердикт: `needs_manual` только при постоянной ошибке (`is_permanent_resolve_error`), сеть/«Request was unsuccessful»/таймаут/отказ гейта — статус не меняется; автопилот при транзиентных сбоях пробует вакансию не более `tg_resolve.vacancy_retry_limit` раз с растущей паузой (meta `tg_outreach_resolve_retry:<id>` = «сбоев|epoch»; `resolve_retry_state`, `resolve_retry_next` в `routing`), по исчерпании — `needs_manual` с явным текстом «не значит, что юзернейма нет». Адресат (#251 п.1, решение «1в» 17.11): `target_username(contact, sender, allow_author=)` — опубликованный `@контакт`; автор поста (`sender_username`) — ТОЛЬКО в ручном аутриче, в заголовке диалога пометка «контакт не опубликован — пишем автору поста» (`author_only`); автопилот и тень зовут с `allow_author=False`: такие вакансии пропускают (в тени причина «контакт не опубликован (только автор поста)», статус не меняется); отправка под `_send_lock`; дневной лимит
  (`_limited`); FloodWait → общий бэкофф; PeerFlood → жёсткий стоп аутрича до ручного включения.
- **Класс B:** транзиентные сбои (FloodWait) → pending/бэкофф (ретраибельно), НЕ needs_manual; статус
  до нотификации (идемпотентность отправки).
- **`confirm`/`choose` — из задач, не из хендлера сообщений** (дедлок). `tgout:` кнопка запускает `outreach_task` таской.
- Дедуп по контакту: одному рекрутёру не пишем дважды (ни ручной, ни автопилот).
- **Отложенные/отклонённые защищены тройным барьером** (зеркало HH-инварианта «не возвращать отложку в поток»):
  `_prepare` блокирует `declined`; `autopilot_tick` ранний return, если статус не `None`/`pending` (первичная
  защита — SQL-фильтр кандидатов `IS NULL OR ='pending'`); `_run` при `kind='tgout'` не даёт карточке
  переоткрыть `deferred`/`declined`. Единственный путь к `deferred` — `/deferred`→`outreach_task` напрямую.
- Шаг 7 роадмапа: masked-mention `tg://user?id=<число>` (без юзернейма) — ЛС без резолва невозможна (B71).

## Связи
- **Зовёт:** Telethon (`send_message`/**`send_file`**/`get_entity`), `core/text_gen.outreach`+`cover_gap_warning`, `core/letter_flags`,
  `core/scoring` (`profile_choices_for_vacancy`/`profile_for_vacancy`/**`effective_cv_path`**/`best_key_from_scores`/`_scores_of`), `core/notify` (confirm/choose/**triage**),
  `core/db` (статусы/meta/лимиты/`tg_deferred`; трекер — `tg_reply_candidates`/`tg_thread_upsert`/`tg_threads_for_peer`/
  `tg_mark_applied_manual`/`tg_set_outcome_if`), `core/flood`, `core/text_gen.classify_short`; Telethon `iter_dialogs`/`iter_messages` (чтение).
- **Кто зовёт:** `main.PARTS`; карточки вакансий `part_tg_monitor` (кнопка `tgout:`); автопилот-джоб;
  **`part_hh.show_deferred`** (ленивый импорт `outreach_task`/`mail_task`/`tg_deferred_card`/`tg_deferred_options`/`tg_deferred_open` для единого
  `/deferred` — новое межмодульное ребро part_hh→part_tg_outreach, без цикла благодаря ленивому импорту).

Автопилот использует положительный набор проверок: занятость, массовый подбор, формат,
грейд, зарплата, одна вакансия, языки, ограничения места, подозрительные условия и мэтч.
Shadow рассматривает вакансии от 70, сохраняет все проверки и проверяет черновик при
успешных детерминированных проверках кроме мэтча. `/shadow` показывает сравнение порогов
70/75/80/85 и разбивку отказов; фактический порог отправки остаётся настроечным.


Параметра `tone` у генерации/проверок нет (#195): блок голоса берёт `TextGen` из `person_voice`, метка — `letter_variant(voice)`.

**Правило 4б (К7г, 15.11, `core/style_gate.py`):** `outreach_task` и `mail_task` без манеры (`style_gate.style_missing(ctx)`) до генерации спрашивают «Настроить манеру» / «Всё равно откликнуться» / «Не сейчас» (на каждый ручной отклик); `autopilot_tick` в режиме `on` до цикла по кандидатам проверяет `style_missing` и завершает тик (текст «Автопилот не отправляет: манера письма не настроена.» + кнопка «✍️ Настроить манеру») (WARN раз за процесс, статусы не меняются) и раз в сутки (`autopilot_style_notice_hours`, kv `tg_autopilot_style_notice`) пишет владельцу — только если есть кандидаты на отправку (нет кандидатов — тишина); тень не гейтится. См. [voice](voice.md).

**Письмо целиком (#298, 24.11):** `_letter_inputs(ctx, key, vacancy_text) -> (cv_path для вложения, cv_texts)`: письмо и вложение — CV языка письма (`letter_cv.cv_path_for_language`: один файл, не оба; нет CV на языке — исходный). `outreach_task`/`mail_task` берут `outreach_draft(..., cv_texts=)` (сомнения рекрутёра — только для карточки, в письмо не идут), автопилот и тень — `outreach_draft(doubts=[])`. Генерация использует `Profile.letter_samples`; у старого профиля без образцов — нейтральный текст с предупреждением. `validation_warnings(result)` добавляет в ручную карточку строки `проверка: …`, `судья: …` и предупреждение о пустом/языково неподходящем CV (`weak_cv`); автопилот переводит такой черновик в `needs_manual`, тень пишет вердикт `block` с той же причиной. Метка варианта — `whole`.
