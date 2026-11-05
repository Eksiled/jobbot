# part_tg_outreach — аутрич рекрутёру в Telegram (Часть 3)

## Назначение
По вакансии с telegram-контактом пишет рекрутёру в ЛС (Telethon, user-аккаунт) — по подтверждению
кнопкой (ручной путь) или по флагу автопилота. Генерация через `text_gen.outreach` на языке вакансии,
выбор профиля пикером (`choose`). Точка входа `async def setup(ctx)` (кнопка `tgout:` на карточке
вакансии + команды `/outreach_on`,`/no_contact`).

## Под-сервисы
### `__init__.py` — задачи и доставка
- `outreach_task(ctx, vac_id)` — ручной путь: `_prepare` (валидация+резолв) → пикер профиля
  (`profile_choices_for_vacancy` + `choose`) → `outreach` черновик → пометка «проверь стиль» если
  `cover_style_warning` → `confirm` → `_deliver`. **Предупреждение, если контакту уже писали**
  (`tg_outreach_contacted:<key>` в meta).
- `_prepare(ctx, vacancy, *, silent)` — гейты до отправки: метод = telegram и не forward; статус не
  sent/needs_manual; есть юзернейм (`target_username`); доступность (`_available`); резолв
  (`_resolve`, троттлинг 2с + лок); маршрут (`entity_route` = send только для живого юзера, не бот/канал/группа).
- `_deliver(ctx, …, auto)` — под `_send_lock`. **Статус пишется в БД ДО уведомления** (сбой нотификации
  не вызовет повторную отправку). Обработка ошибок отправки: `PeerFloodError` → спам-флаг
  `tg_outreach_disabled` + отключить аутрич (ждёт `/outreach_on`); `UserPrivacyRestricted`/`UserIsBlocked`
  → needs_manual; FloodWait → бэкофф + статус pending (ретраибельно); иначе needs_manual.
- `autopilot_tick(ctx)` — фон: кандидаты с `match ≥ autopilot_min_match`, `silent`-подготовка, НЕ писать
  повторно тому же контакту; пустой черновик → до 3 попыток → needs_manual. Только при
  `cfg.general.autopilot.tg_outreach`.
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
- Шаг 7 роадмапа: masked-mention `tg://user?id=<число>` (без юзернейма) — ЛС без резолва невозможна (B71).

## Связи
- **Зовёт:** Telethon (`send_message`/`get_entity`), `core/text_gen.outreach`+`cover_style_warning`,
  `core/scoring` (`profile_choices_for_vacancy`/`profile_for_vacancy`), `core/notify` (confirm/choose),
  `core/db` (статусы/meta/лимиты), `core/flood`.
- **Кто зовёт:** `main.PARTS`; карточки вакансий `part_tg_monitor` (кнопка `tgout:`); автопилот-джоб.
