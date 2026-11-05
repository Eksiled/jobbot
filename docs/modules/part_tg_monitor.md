# part_tg_monitor — мониторинг TG-каналов (Часть 1) + discovery

## Назначение
Слушает подписанные TG-каналы (Telethon, user-аккаунт), фильтрует посты в вакансии (двухгейт:
роль И сфера), пишет в БД и пересылает в дайджест-чат. Внутри — авторасширение пула каналов
(discovery). Точка входа `async def setup(ctx)`; ставит рантайм-колбэки в `ctx` (`tg_client`,
`tg_pause/resume`, `tg_add/remove_channel`, `tg_backfill`).

## Под-сервисы
### `__init__.py` — хендлер и жизненный цикл
- `setup` поднимает Telethon, **берёт entity из `get_dialogs()` (НЕ пачка `get_entity`)** — корень
  рецидивных FloodWait (B29); мониторинг встаёт даже во время resolve-флуда. Недостающие каналы —
  точечный резолв, щадяще (кап `startup_resolve_cap`, стоп на первом FloodWait).
- `_process_message` — общий путь live + backfill: фильтр → `tg_seen` дедуп → `add_tg_vacancy` →
  пересылка. Live также зовёт discovery `harvest` (snowball).
- `_classify` → `(relevance, matched, reason)`: `keyword_match` (стоп-слово = финальный отказ) →
  фильтр формата (режем только явный офис без релокации) → LLM `relevance` (1 ретрай; устойчивый
  сбой = `error`, НЕ пересылаем — класс B, не мусорим в дайджест).
- `add_channel`/`remove_channel`/`resume_backfill`/`_health_check` — горячее добавление+mute, пруннинг,
  досмотр пропущенных суток, алерт о деградации пула (урезанный старт не должен быть тихим).

### `filtering.py` — ДВИЖОК матча (класс A), чистый
- `kw_pattern(kw)` — ключ как ПРЕФИКС слова: `\bрекрут\w*` ловит рекрутер/рекрутинг, `\bhr\w*` ловит
  HR/HRBP, но НЕ `through`/`hryvnia`. В фразах суффикс у последнего и кириллических нефинальных слов
  (склонения); EN-нефинальные матчатся точно (`ta manager` ≠ `task manager`). **Базовый `_kw_hit`
  переиспользуют `catalog`/`direction`/`channel_value`.**
- `keyword_match(text, keywords, stop_words)` → `(decision, matched, reason)`. Стоп-слова = подстрока;
  ключи = по границе слова. **@упоминания вырезаются перед матчем ключей** (контакт `@recruiterX` не
  должен ловиться на `recruit`).
- `work_format` (remote приоритетен) · `has_relocation` · `extract_contact`/`extract_emails`/
  `extract_urls` · `classify_apply` → канал отклика (telegram→hh→linkedin→email→site→none, под job-seeker:
  прямой контакт > формы) · `first_telegram_contact` (контакт из скрытой гиперссылки).

### `channel_value.py` — ценность-за-хит под профиль (чистый)
- `value_score` 0..100 = релевантность (0..60, по АБСОЛЮТНОМУ числу HR-постов, не плотности) +
  домен-фит (0..30) + размер (0..10). **ГЕЙТ: `relevant_posts < value_relevant_min` → 0** (крипто-игра
  без HR-постов не лезет в ревью на домене+размере).
- `classify_tier` → `auto`/`review`/`skip`; крошечные каналы (< `min_subscribers`) понижаются auto→review.
- **Контраст с `core/catalog.py`:** здесь оценка под ОДИН профиль (HR); catalog — жанрово по всем направлениям.

### `discovery.py` — авторасширение пула
- `discovery_loop` — фон (супервизор `background`): harvest similar → `screen_candidates` пачкой
  (`screen_per_tick`) → `add_auto_tier` (по одному + пауза) → `prune_stale_channels`. Под `DISCOVERY_LOCK`
  (не пересекаться с ручными триггерами), с `mark_progress` на каждом шаге.
- `screen_channel` — резолв → посты → фильтр → rate, пишет в БД. **FloodWait на резолве → `set_flood_backoff`
  + выход, канал НЕ помечается invalid** (класс B: сбой резолва ≠ вердикт по каналу). Только permanent-ошибки
  → invalid.
- `harvest`/`harvest_similar`/`snowball` — сбор упомянутых/похожих в кандидаты; `backfill_tiers` — переоценка без резолвов.

### `login.py` — разовая авторизация Telethon (`python -m part_tg_monitor.login`).

## Инварианты-грабли (сводно)
- **Резолв троттлится всегда** (`get_dialogs` на старте, кап на ручном, бэкофф в discovery) — анти-бан №1.
- **Класс A** во всех классификаторах (через `_kw_hit`), не подстрокой.
- **Класс B:** LLM-сбой → `error` (не пересылаем); FloodWait → бэкофф (не invalid); урезанный пул → алерт, не тишина.
- Дедуп по `content_hash`/`tg_seen`.

## Связи
- **Зовёт:** Telethon, `core/text_gen` (relevance), `core/db`, `core/background`, `core/flood`, `ctx.notifier`.
- **Кто зовёт:** `main.PARTS`; `core/diagnostics` (`/new_channels`,`/similar`,`/review` → discovery);
  `part_tg_outreach` читает вакансии из БД, что пишет монитор.
