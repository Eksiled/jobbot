# core/scoring.py — мультипрофильный выбор по оценкам вакансии

## Назначение
Чистая логика выбора профиля-победителя по сохранённым оценкам вакансии (`match_scores` JSON) и
подготовки вариантов для пикера (`choose`). Связывает профиль ↔ HH-резюме. Без сети/БД (берёт данные
из переданного `ctx`/`vacancy`-строки).

## Публичные функции
- `match_lines(scores, profiles=None, score=None) -> list[str]` — строки карточки с оценкой победителя, ключом профиля, его headline и короткой причиной; при битых оценках — только переданный int score.
- `ctx_profiles(ctx)` — профили из `ctx.app.profiles` или `None`, если `ctx.app` нет (тестовые/урезанные контексты): рендер карточки не должен падать — фолбэк «только ключ».
- `reason_line(reason)` — общая строка «💬 причина» (одна строка, ≤160 симв., «…»); зовут `match_lines` и HH `_format_card` (фолбэк на `info.reason`, если в `match_scores` причины нет).
- `score_profiles(score_fn, text, profiles) -> ProfileScores` — прогоняет `score_fn(text, profile)`
  по всем профилям, возвращает `scores`/`best_key`/`best_score`/`best_reason`. При равенстве — первый
  по порядку. Пустые `profiles` → `ValueError` (нечего скорить — не молчать).
- `best_key_from_scores(scores) -> str|None` — ключ с макс. `score`. **Только `type(score) is int`**
  участвует (не `bool`, не `float`, не строки) — битые/частичные оценки не влияют на выбор.
  **Ничья по `score` (09.11)** — побеждает больший `entry['raw_score']` (int; иначе берётся сам `score`); `raw_score` пишет
  `core.agency.apply_agency_cap` при срезе потолком, поэтому профиль с сырым 95 обходит профиль с сырым 80 при обоих 75 — и
  воспроизводимо из сохранённого `match_scores`. Полная ничья — первый, как раньше.
- `apply_low_info_cap(scores, low_info, cap) -> dict` / `LOW_INFO_BADGE` «⚠️ мало данных» (B87, 10.11) — при `low_info` срезает
  каждый int `score > cap` до `cap`, пишет `raw_score`, дописывает причину; вход не мутирует. Контракт как у `apply_agency_cap`. Пост со ссылкой на LinkedIn сюда приходит с `low_info=False` (временно, `core.catalog.low_info_post`).
- `profile_for_vacancy(ctx, vacancy, tag) -> Profile` — профиль-победитель по `match_scores`;
  дефолт при отсутствии/битом JSON (WARN в лог, не падаем).
- `profile_choices_for_vacancy(ctx, vacancy, tag) -> (options, best_key)` — варианты для пикера.
  **ГЕЙТ по `ctx.app.profiles` (НЕ `cfg.resumes`!)** — иначе в режиме `profile.local` письмо локального
  профиля ушло бы с чужим резюме (High-находка ревью 6a.3). Пустые `profiles`/нет пересечения
  биндингов → `([], None)` (пикер не показывается). Сортировка: сначала со скором (убыв.), потом без.
- `resume_binding_for_key(ctx, key) -> (hh_id, hh_title)` — HH-резюме под выбранный профиль; нет
  соответствия при непустых `resumes` → WARN. ID из runtime-кэша имеет приоритет над конфигурацией.
- `resolve_resume_ids(resumes, entries)` — чистое точное сопоставление названий HH; отсутствующие и
  неоднозначные названия не разрешаются.
- `binding_for_key(ctx, key) -> ResumeBinding|None` — общий lookup биндинга по ключу (пустой ключ →
  `None`); переиспользуется `effective_cv_path` и `resume_binding_for_key`.
- `effective_cv_path(ctx, key) -> str` — путь к CV профиля, который реально выберет `App.profile_for`.
  **Зеркалит `profile_for`:** при активных `profiles` неизвестный/None-ключ → первый биндинг (дефолт-
  профиль), в single-profile/local-режиме (`profiles` пуст) → верхнеуровневый `cfg.cv_path` (пишет
  `/onboard`; пусто → `''`, без вложения). Гарантирует, что
  приложенный CV соответствует профилю черновика (TG-аутрич).

### Profile-driven HH-поиск (шаг 8, чистое)
- `effective_roles(binding, hh_cfg) -> list[int]` — роли биндинга с **наследованием**: его
  `professional_role`, а если пусто — глобальный `hh_cfg.search.professional_role` (дефолт-наследование);
  результат дедуплицирован (`dict.fromkeys`), свежий список. **Модель:** per-binding роли — источник
  истины; пустой биндинг наследует глобальную базу; правка из меню «материализует» набор на биндинг.
- `build_hh_search(hh_cfg, resumes, profiles, resolve_area=None) -> HhSearchCfg` — собирает
  ЭФФЕКТИВНЫЙ поиск: `professional_role` = объединение `effective_roles` по всем биндингам (пустой
  `resumes` → глобальный список). `area`/`schedule` **производны от формата работы** — любой активный
  профиль remote (или глоб. `schedule=="remote"`) → `area=None` (все страны) + `schedule="remote"`; все
  office/hybrid → `area` из локаций профилей через `resolve_area` (при пустой локации / нерезолве /
  исключении — **фолбэк на глобальный `area`**, не сужаем; класс B) + `schedule=None`.
  **Зачем:** профиль драйвит не только скоринг, но и ПОИСК (новый профиль сам приносит роли/гео).
  Поведение идентично до первой правки биндинга (все пусты → наследуют базу → union = база).
- `threshold_for_key(hh_cfg, resumes, best_key) -> int` — порог биндинга-победителя, иначе глобальный
  `hh_cfg.min_match_score`. Только `type is int` (битый/None/неизвестный ключ → глобальный, класс B).
- `set_binding_field(resumes, key, field, value) -> list[ResumeBinding]` — ИММУТАБЕЛЬНЫЙ апдейт поля
  (`professional_role`/`min_match_score`) одного биндинга; используется меню для персиста в overrides.

## Инварианты-грабли
- **`match_scores` — JSON из строки БД, может быть `None`/битым** → все парсеры (`_scores_of`,
  `profile_for_vacancy`) в `try/except` с WARN, возвращают `{}`, а не падают (класс B).
- **Строгая проверка `type(score) is int`** намеренна — защищает выбор профиля от `bool`
  (`True==1`) и частично заполненных записей.
- Фолбэк на первый биндинг при битых скорах — осознанный (письмо + резюме всё равно из ОДНОГО профиля).

## Связи
- **Зовёт:** `ctx.app.profiles` / `ctx.app.profile_for` / `ctx.app.cfg.resumes` (`core/config`).
- **Кто зовёт:** `part_hh` (выбор профиля перед письмом + резюме для поповера), `part_tg_outreach`
  (выбор профиля перед ЛС), где нужен `choose`. Оценки (`match_scores`) пишет пайплайн через `core/db`.

`core/autopilot.py`: чистые правила `is_mass_hiring`, `remote_negated`, `pre_score_block`, `in_quiet_hours`, `owner_decision`, `shadow_stats`, `shadow_ready`, `effective_mode` для фильтра автопилота и слепого сравнения.

`core.autopilot.Check` — результат именованной проверки; `autopilot_checks` возвращает полный
упорядоченный набор, `first_failure` находит первый отказ, `extract_salary` извлекает максимум
зарплатного диапазона и валюту. `shadow_threshold_table` сравнивает решения владельца при
разных порогах мэтча, исключая старые записи без проверок.
Набор проверок `autopilot_checks` (порядок = порядок отказа): `full_time` · `not_mass` · `format` (явная удалёнка или релокация) ·
`grade` · `salary` (порог по умолчанию выключен) · `single_vacancy` · `languages` · `no_location_restriction` · `no_scam` ·
`match` (≥ `autopilot_min_match`=80). Режим — `general.autopilot.tg_outreach_mode` = off (дефолт) | shadow | on; лимиты
TG-автопилота — `autopilot_daily_limit`=4/д, тихие часы `autopilot_quiet_start/end` = 22–09, окно тени `shadow_window_days`=7.
