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
  «проверь стиль» если `cover_style_warning` → `confirm(allow_back=True)` → `_deliver`. **⬅ Назад** на
  confirm → пере-выбор профиля (перегенерация письма). **Отмена** (CHOOSE_CANCEL на выборе ИЛИ skip на
  confirm) → **триаж** `triage(TG_TRIAGE_OPTIONS)`: Написать→рестарт диалога; Отложить→`outreach_status='deferred'`;
  Не интересно→`'declined'`. Статусную запись триажа держит `_send_lock` + ре-чек `expected_status`
  (не затирает решение, принятое во время in-flight отправки); уведомления — вне лока.
  **Предупреждение, если контакту уже писали** (`tg_outreach_contacted:<key>` в meta).
  Черновик генерится `outreach(..., with_signature=False)` (в ЛС подпись не нужна); CV профиля-победителя
  (`effective_cv_path(ctx, chosen)`) прокидывается в `_deliver(cv_path=...)`.
- **Колбэк `tgdefer:` (`on_defer_cb`, 07.11 — «📌 Отложить» на карточке мониторинга):** гард `_active`
  (дабл-клик + открытый `tgout`-диалог → «Уже обрабатывается»); под `_send_lock` `outreach_status`
  `None`/`pending`/`no_contact` → `deferred`; уже `deferred` → «Уже в отложенных»; иное (sending/sent/declined/
  skipped/needs_manual) → алерт «Статус уже изменился». Гонку с начатым ручным аутричем закрывает гейт
  `expected_status` в `_deliver`; автопилот берёт только `None`/`pending`. `_prepare(silent=True)` после
  `await _resolve` пишет `needs_manual` только если статус ВСЁ ЕЩЁ `None`/`pending` (не затирает свежий `deferred`;
  локальный хелпер `mark_needs_manual_if_pending`).
- `tg_deferred_card(row)` / `TG_TRIAGE_OPTIONS` — толерантный рендер карточки (обрезка `text` до 300) и
  набор триаж-кнопок; переиспользуются `part_hh.show_deferred` для TG-строк в едином `/deferred`.
- `_prepare(ctx, vacancy, *, silent)` — гейты до отправки: метод = telegram и не forward; статус не
  sent/needs_manual; есть юзернейм (`target_username`); доступность (`_available`); резолв
  (`_resolve`, троттлинг 2с + лок); маршрут (`entity_route` = send только для живого юзера, не бот/канал/группа).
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
- `autopilot_tick(ctx)` — фон: кандидаты с `match ≥ autopilot_min_match`, `silent`-подготовка, НЕ писать
  повторно тому же контакту; пустой черновик → до 3 попыток → needs_manual. Только при
  `cfg.general.autopilot.tg_outreach`. Ключ-победитель (`best_key_from_scores(_scores_of(...))`) считается ОДИН раз →
  из него и профиль черновика (`ctx.app.profile_for(best_key)`), и CV (`effective_cv_path(ctx, best_key)`).
- `mail_task` — черновик письма для email-вакансий (отправку делает человек).

### `routing.py` — чистые маршрутные решения
- `contact_key(username)` — нормализованный ключ контакта (для дедупа «уже писали»).
- `target_username(contact, sender)` — юзернейм из контакта, фолбэк на отправителя поста.
- `entity_route(is_user, is_bot, is_group)` → `send`/`open` (ЛС только живому человеку).
- `button_route(method, url, vac_id, origin_kind)` → кнопка карточки: TG-аутрич (не forward) /
  email-черновик / внешняя ссылка (hh/linkedin/site, только http(s)).

## Инварианты-грабли
- **Анти-бан:** резолв троттлится (2с + лок, `_resolve`); отправка под `_send_lock`; дневной лимит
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
- **Зовёт:** Telethon (`send_message`/**`send_file`**/`get_entity`), `core/text_gen.outreach`+`cover_style_warning`,
  `core/scoring` (`profile_choices_for_vacancy`/`profile_for_vacancy`/**`effective_cv_path`**/`best_key_from_scores`/`_scores_of`), `core/notify` (confirm/choose/**triage**),
  `core/db` (статусы/meta/лимиты/`tg_deferred`), `core/flood`.
- **Кто зовёт:** `main.PARTS`; карточки вакансий `part_tg_monitor` (кнопка `tgout:`); автопилот-джоб;
  **`part_hh.show_deferred`** (ленивый импорт `outreach_task`/`tg_deferred_card`/`TG_TRIAGE_OPTIONS` для единого
  `/deferred` — новое межмодульное ребро part_hh→part_tg_outreach, без цикла благодаря ленивому импорту).
