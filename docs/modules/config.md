# core/config.py — конфиг + профили + сборка App

## Назначение
Единая точка доступа к настройкам. Три слоя: `.env`-секреты (`Settings`, pydantic-settings) ·
параметры `config.yaml` (строгие pydantic-модели `Config`) · профиль(и) кандидата (`Profile`,
**мягкая** валидация, `extra="allow"`). `load_app()` собирает всё в `App` и раздаётся частям
через `AppContext.app`.

## Публичные сущности
- `OnboardCfg.direction_min_job_share` — порог доли вакансий для направления каталога (0..1, по умолчанию 0.3); задаётся в `config.yaml` в секции `onboard`.
- `load_app(config_path, profile_path, config_local_path, profile_local_path) -> App` — сборка.
  Порядок мёржа: `config.yaml` → `config.local.yaml` (оператор) → `data/overrides.yaml` (меню бота,
  поверх всего). Затем домёрживает `data/extra_channels.txt` и вычитает `data/removed_channels.txt`.
- `load_profiles(root, resumes) -> dict[str, Profile]` (07.11) — профили биндингов (`root / binding.profile`);
  дубль ключа → `ValueError`, нет файла → `FileNotFoundError`. Её зовёт `load_app` (с `PROJECT_ROOT`).
- `is_single_mode(root) -> bool` (07.11) — есть `config/profile.local.yaml`; единое правило для `reload_profiles` и
  гарда `part_onboard._profile_allowed`.
- `reload_profiles(app) -> bool` (07.11) — **hot-reload** без рестарта: single-mode (`config/profile.local.yaml`)
  → no-op/True; иначе собирает НОВЫЙ словарь целиком и подменяет `app.profiles` ОДНИМ присваиванием (атомарно
  для asyncio, идущие операции доживают на старом снимке). Сбой → старый словарь остаётся, WARN, `False`.
  `app.profile` (основной) НЕ трогает — решение юзера 07.11, обновится по рестарту. Зовёт `part_onboard`.
- `App` — `settings`/`cfg`/`profile`/`profiles`/`root`/`db_path`. Метод `profile_for(resume_key)` →
  профиль выбранного резюме или дефолтный (ключ не найден/`None` → `self.profile`).
- `Config` — секции `general/models/tg_monitor/hh/tg_outreach/linkedin/discovery/onboard/hashtag/anomalies/metrics` +
  `resumes: list[ResumeBinding]` + `cv_path: str = ""` (верхний уровень — CV **single-mode**, пишет `/onboard`
  в `config.local.yaml` как `data/cv/local/<имя>`; в режиме биндингов не используется — там `ResumeBinding.cv_path`).
- `TgMonitorCfg.low_info_cap` (B87, 10.11) = 30 (0..100) — потолок мэтча TG-поста без компании и без деталей роли (`core.catalog.low_info_post`).
- `TgMonitorCfg` ретрай (A1, 08.11): `retry_interval_minutes`=20 (интервал job `tg_retry` и база бэкоффа) ·
  `retry_max_attempts`=5 · `retry_max_age_hours`=48 (старше — `failed` без доставки).
- `GeneralCfg.relocation_penalty` (`cfg.general.relocation_penalty`=15, 0..100, 09.11) — штраф к мэтчу за офис/гибрид за
  рубежом без релокации (`core/relocation.py`; TG и HH).
- `HabrCfg` (`cfg.habr`, 09.11) — источник Хабр Карьера (`part_habr`): `enabled`=**false** · `base_url` · `interval_hours`=6 ·
  `hours`=[9,23] · `per_page`=25 · `max_pages`=4 · `max_details`=15 · `request_pause`=[4,9] · `max_age_days`=14 · `max_attempts`=3 · `max_llm_errors`=6 ·
  `divisions` (PM/продукт/HR, точное совпадение названий; сверить по INFO-логу первого прогона). См. `part_habr.md`.
- `HashtagDiscoveryCfg` (`cfg.hashtag`, 07.11, P0.1) — хэштег-discovery каналов: `enabled`=**false** (вкл. после живого
  прогона) · `tags` (вакансия, вакансии, vacancy, job, hiring, remote, удаленка, работа, рекрутер, hr, cryptojobs, web3jobs) ·
  `pages_per_run`=5 · `interval_hours`=2 ±`interval_jitter_minutes`=20 · `page_delay_seconds`=[20,40] · `daily_call_cap`=60 ·
  `min_views`=20 · `broadcast_min_channels`=3 · `min_job_signal`=1 · `target_direction`=`hr` (направление из `DIRECTIONS`, кроме `other` и `mixed`; `None` отключает фильтр) · `auto_enqueue_daily_cap`=25. В `OnboardCfg` добавлены
  `pull_max_requests_per_min`=3.0 и `pull_prune_days`=14.
- `OnboardCfg` (`cfg.onboard`, 07.11) — очередь онбординга каналов: `enabled` · `push_count`=30 (резервный режим) · `push_per_direction`=15 · `mixed_push`=10 (обе квоты ≥0) ·
  `daily_cap`=30 (1..60) · `tick_minutes`=40 ± `tick_jitter_minutes`=10 · `pull_interval_min`=30 ·
  `pull_first_hours`=24 · `pull_read_limit`=50 · `spam_cutoff`=0.5 · `cleanup_delay_seconds`=[5,15] ·
  `pull_delay_seconds`=[2,5].
- `App.config_file_channels` — каналы из самого `config.yaml` (до домёрживания `extra_channels.txt`) = личные каналы
  владельца: `/unlisten` их только снимает с прослушки, никогда не отписывает.
- `ResumeBinding` — привязка «профиль-на-резюме»: `key` (lead/project; валидируется — без `:`/пробелов,
  ≤32, т.к. уходит в callback_data меню) · `title` (кнопки бота) · `profile` (YAML-файл) · `hh_title`
  (точное имя в поповере HH для Playwright) · `hh_id` · `cv_path` (путь к CV относительно корня
  проекта; прикладывается к TG-аутричу этого профиля; пусто → без вложения; хранится вне git в
  `data/cv/<key>/<оригинальное_имя>`; с 07.11 заполняется САМ при «➕ Добавить профиль из CV», см.
  [part_onboard](part_onboard.md)) · `professional_role` (роли HH этого профиля,
  объединяются в поиск) · `min_match_score` (пер-профиль порог; `None` → глобальный).
- `Profile` — свободная структура (`target_roles`/`target_sphere`/`target_domains`/`seniority`/
  `relevant_examples`/`reject_examples`/`salary_expectation`/`work_format`/`location`/`style`…), драйвит
  скоринг, генерацию И поиск HH (`work_format` remote/office/hybrid + `location` → `area` в `build_hh_search`).
- `set_override(keys, value)` / `append_extra_channel` / `add_removed_channel` — запись в
  `data/*.yaml|txt` из меню бота (идемпотентно).

## Инварианты-грабли
- **`profile.local.yaml` — АВТОРИТЕТНЫЙ single-profile режим.** Если файл есть, он перекрывает
  `resumes`-биндинги целиком, а `profiles` остаётся ПУСТЫМ. Иначе второй оператор, забыв `resumes: []`
  в `config.local.yaml`, молча работал бы на профиле владельца. Потребители (`score_profiles`,
  `profile_choices_for_vacancy`) обязаны корректно падать на `{"default": profile}` при пустом `profiles`.
- **Дубликат `key` в `resumes` → `ValueError`; отсутствующий файл профиля → `FileNotFoundError`** —
  падаем на старте, а не молча работаем не на том профиле (класс B: не глушить).
- Мягкая валидация `Profile` намеренна (CV-онбординг пишет свободные поля); строгая — только у `Config`.

## Связи
- **Зовёт:** `_read_yaml`, `_deep_merge` (внутренние); pydantic.
- **Кто зовёт:** `main.load_app`, `part_onboard` (`reload_profiles` после CRUD профилей, 07.11), `core/context` (`App` в `AppContext`), `core/scoring`
  (`app.profiles`/`app.profile_for`), `core/settings_menu` (`set_override`), все части через `ctx.app`.

## Пути/секреты (константы модуля)
Конфиги/профили — в каталоге **`config/`**: `config/config.yaml` · `config/profile.yaml` ·
`config/profile.project.yaml` · `config/config.local.yaml` · `config/profile.local.yaml`
(+ `*.proposed.yaml` онборда там же). Прочее `PROJECT_ROOT`-относительное: `data/db.sqlite` ·
`data/jobbot`(.session) · `data/overrides.yaml` · `data/extra_channels.txt` ·
`data/removed_channels.txt` · `.env`. **`*.local`/`*.proposed`/`.env`/`.session` — НЕ в git**
(паттерны `.gitignore` без слэша матчат и внутри `config/`). `resumes.profile` в `config.yaml` указывает
`config/profile*.yaml` (резолв `PROJECT_ROOT/binding.profile`). БД не трогает.
- **07.11:** `MetricsCfg.no_reaction_days=3` (порог корзины «без реакции» в `/metrics`) + `MetricsCfg.no_reaction_since="2026-11-01T00:00:00+00:00"` (нижняя граница TG-части корзины; валидатор нормализует в UTC, naive = UTC, пусто = без границы), `HhCfg.nanny_max_pages=6`; **09.11:** `HhCfg.canary_enabled=True`, `canary_hours=[10,20]` (валидатор `validate_canary_hours`: 0 ≤ start < end ≤ 24), `canary_keep_runs=7` — канарейка разметки HH (см. part_hh.md)
  (сколько страниц откликов HH читает няня).
- **07.11:** `TgOutreachCfg.replies: TgRepliesCfg` — `enabled=True`, `every_hours=3`, `dialogs_limit=300`,
  `messages_per_dialog=100`, `delay_seconds=[1,3]`, `pre_ingest_grace_hours=48`, `max_classify_failures=3` (трекер TG-ответов `/tg_replies`).

- `Profile.direction` — направление профиля; некорректное значение заменяется пустым с предупреждением.
- `Profile.agency_cap` (`int|None`, 09.11) — потолок мэтча для роли ВНУТРИ кадрового агентства (`core/agency.py`); у всех
  профилей юзера в `config/profile*.yaml` = 75; нет поля → без потолка (новые профили из онборда — без поля, осознанно);
  невалидное (не int / bool / вне 0..100) → WARN + `None`. CRUD-редактирование профиля (`_update_profile_yaml`) поле сохраняет.
- `HashtagDiscoveryCfg.direction_tags` и `direction_weights` — теги и доли запросов по направлениям. Для `target_direction` всегда используются `tags`; `direction_tags` задаёт теги остальных направлений.
- **09.11:** `LettersCfg` (`Config.letters`): `variant_mode` = `split`|`base`|`voice` (дефолт `split` — случайно base/voice на каждое письмо; `voice` — голос дефолтом одной строкой), `voice_share=0.5` (0..1, доля voice в split). P0 3 шаг 5.
