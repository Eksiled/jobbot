# part_hh — HH.ru через Playwright (Часть 2)

## Назначение
Поиск вакансий на HH (залогиненный профиль `.hh_profile`), скоринг под профиль(и), генерация
сопроводительного и отклик — с подтверждением человеком. Фоновый скрининг шлёт карточки мэтчей.
Точка входа `async def setup(ctx)` регистрирует команды `/hh`,`/hh_test`,`/nanny`,`/screen`,`/hh_on`.

## Под-сервисы
### `runner.py` — оркестратор прогона (ядро части)
- `run_hh_cycle(ctx, dry_run, max_apply, preview, screen_only, max_scan)` — поиск → парс → скор →
  (screen_only: карточка с кнопкой; иначе — машина состояний отклика, ниже). Дневной лимит бота
  (`hh_sent_since`), ручные отклики отдельно (в квоту не идут). **Кооперативный стоп:** `hh_running`/
  `hh_stop_requested` проверяются в цикле. `_guarded_page` = лок одного доступа к профилю HH + браузер.
- **Машина состояний отклика (Назад/Отмена на каждом шаге):** цикл `DECIDE → CHOOSE → COVER`.
  DECIDE (`confirm` «Откликнуться?») — Да→CHOOSE, Пропустить→skip. CHOOSE (`choose` резюме, при ≥2
  вариантах с `allow_cancel/allow_back`) — ⬅ Назад→DECIDE, ❌ Отмена→skip; при 1 резюме UI пропускается.
  COVER (`confirm` сопроводительного с `allow_back`) — Отправить→submit, ⬅ Назад→CHOOSE (при 1 резюме→DECIDE),
  Отмена→skip, ✏️ Редактировать. **Письмо кэшируется по ключу резюме** (`cover_cache` на вакансию) — повтор
  того же резюме не зовёт LLM заново. `mark_hh_canonical_delivered` — один раз (флаг `delivered_marked`).
  Инвариант: состояния повторно входятся только явным Назад, Send/Skip/Cancel всегда выходят (без вечного цикла).
- `apply_single(ctx, vac_id, dry_run)` — отклик по одной вакансии (путь кнопки карточки). ⚠️ фоновые
  карточки скрининга зовут `apply_single(dry_run=False)` — реальный путь.
- `_guard_cover` — прогон письма через `letter_guard`; `_cover_header` добавляет пометку «проверь стиль»
  (из `cover_style_warning`), НЕ блокирует. `gate_skip_reason`/`_format_card`/`_apply_kb` — UX.
- **Profile-driven поиск (шаг 8, СДЕЛАНО):** фетч идёт не по плоскому `cfg.search`, а по
  `scoring.build_hh_search(cfg, resumes, profiles, resolve_hh_area)` — роли из всех биндингов,
  `area`/`schedule` производны от формата (remote→все страны). Порог — `scoring.threshold_for_key`
  под профиль-победитель (`best_key`): свежий скоринг → `result.best_key`; recovery-ветка →
  `_recovered_best_key` из сохранённых `match_scores`. `resolve_hh_area(location)` чистит локацию до
  токена города → `catalogs.search_areas`.

### `apply.py` — механика отклика в DOM (анти-бот критично)
- `apply_to_vacancy(page, url, cover, …, resume_hash, resume_title)` → `{status: sent/already/blocked/
  failed/dry_run/questionnaire/relogin/unknown}`. **Инварианты перед submit:** непустой cover (B72);
  `is_login_redirect`/`is_logged_out` → `relogin` (не `failed`, не «вакансий нет» — B73); `_same_vacancy`
  (страница = выбранная вакансия); `is_blocked` → капча/логин; `application_confirmed` → already.
- **dry_run НИКОГДА не кликает «Откликнуться»** — на no-letter-ветке первый клик сам отправляет.
- `_select_resume` — выбор резюме в поповере по `resume_hash`/`resume_title` (из `ResumeBinding`, шаг 6a.2).
- `_send_posted_letter`/`_add_letter_after_sent` — дослать письмо в чат вакансии; `_chat_matches_vacancy`/
  `_trusted_chat_url` — не отправить в чужой чат. `has_questionnaire` — анкета → не автоотклик.

### `parser.py` — поиск и чтение
- `build_search_url(base, search)` — **НЕ текстовый поиск:** `professional_role` + мультистрана `area` +
  `remote`. `collect_vacancies`/`fetch_vacancy_text`/`parse_published_at`/`vacancy_id`. `is_blocked`/
  `blocked_content`/`is_login_redirect`; `HHBlocked`/`HHLoggedOut`.

### `ranking.py` — свежесть и приоритет (чистый)
- `freshness(published, now, max_age)` · `priority(match_score, fresh, cfg)` · `split_and_sort` (мэтчи
  по приоритету) · `is_hot` (горячая = свежая+высокий скор) · `parse_hh_date`.

### `nanny.py` — трекинг исходов
- `run_nanny`/`nanny_loop` — читает страницу откликов HH, классифицирует смену статуса (приглашение/
  отказ/просмотр), `_origin_tag` отделяет бот/ручные. Пишет исходы в БД.

### `block.py` — `paused`/`report_block`/`report_relogin` (пауза по капче/блоку + relogin-алерт, B73).
### `browser.py` — `hh_page`/`launch_hh` (Playwright, персистентный `.hh_profile`), `is_logged_in`/`is_logged_out`.
### `login.py` — разовая интерактивная авторизация в профиль HH.

## Инварианты-грабли (сводно)
- **Отклик ТОЛЬКО с непустым сопроводом + инвариант «страница = та вакансия» перед submit** (B72).
- **Разлогин ≠ «нет вакансий»** — отдельный статус `relogin` + алерт, не `failed`/пустой результат (B73, класс B).
- **dry_run не нажимает отправку** (HH шлёт сразу на безлетровой ветке).
- Анти-бот: человеческие задержки, один доступ к профилю (`_guarded_page` лок), nanny не чаще интервала.
- Идемпотентность: `hh_seen` + канонический ключ против регион-дублей (в т.ч. дедуп внутри батча скрининга).

## Связи
- **Зовёт:** Playwright (`browser`), `core/text_gen` (analyze/cover + letter_guard), `core/scoring`
  (выбор профиля + резюме), `core/notify` (confirm/choose), `core/db` (статусы/лимиты/дедуп), `core/config`.
- **Кто зовёт:** `main.PARTS`; `core/diagnostics`/`settings_menu` (команды/`/screen`); фоновый `_screen_loop`.
