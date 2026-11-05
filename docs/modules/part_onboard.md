# part_onboard — настройка по CV (Часть 4) + движок core/onboard.py

## Назначение
Онбординг оператора из резюме: загрузка CV в бот → извлечение профиля LLM → предложенные
`profile.local.yaml`/`config.local.yaml` → подтверждение кнопкой с гардом перезаписи. Профиль больше
не пишется YAML руками. UI — `part_onboard/__init__.py`; движок — `core/onboard.py`.

## `part_onboard/__init__.py` — бот-UI
- `setup(ctx)` регистрирует `/onboard` (старт), `/onboard_cancel`, приём документа, callback apply/cancel.
- Поток: `/onboard` → «пришли файл» → `on_document` (валидация суффикса `.docx/.pdf/.txt/.md` + размер
  ≤5 МБ) → `onboard(path, PROJECT_ROOT/"config")` в треде → `summary_text` + кнопки → `on_apply`.
- `apply_onboard(result, out_dir)` — пишет `profile.local.yaml` + `config.local.yaml` из `result`
  (реальный вызов передаёт `PROJECT_ROOT/"config"` → файлы ложатся в `config/`).
- `summary_text(result)` — превью: сфера/роли/домены/ключевые слова/HH роли-кандидаты.
- **Гард перезаписи:** если есть `*.local.yaml` ИЛИ активные `resumes` — apply требует второго
  подтверждения (`onb:apply_force`), т.к. `profile.local` ПЕРЕОПРЕДЕЛЯЕТ текущий профиль.

## `core/onboard.py` — движок (чистый, кроме LLM/HH-каталога)
- `onboard(cv_path, out_dir=PROJECT_ROOT/"config", textgen) -> dict` — читает CV → `extract_from_cv`
  (LLM) → `build_profile_yaml` + `build_config_suggestions` + `resolve_hh_roles`. Пишет
  `*.local.proposed.yaml` в `config/` (предложение, не авторитетный файл), возвращает
  `{profile, config, hh_roles, proposed_paths}`. Дефолт `out_dir` = `config/` (прод-вызовы пишут туда же).
- `extract_from_cv(cv_text, textgen)` — LLM-извлечение структуры из текста резюме.
- `resolve_hh_roles(names, catalog)` → для каждой роли ≤3 кандидата из каталога HH
  (`api.hh.ru/professional_roles`). **Включение ТОЛЬКО по точному/подстрочному совпадению**; overlap
  общих слов — лишь для сортировки, не для включения (иначе «руководитель/отдела» тащит чужие роли).
  Сбой загрузки каталога → `[]` (WARN), не падаем.

## Инварианты-грабли
- **`onboard` пишет `.proposed.yaml`, а apply — `.local.yaml`.** Разделение намеренное: предложение
  отделено от авторитетного файла, применение — явный шаг с гардом.
- **`profile.local.yaml` авторитетен** (см. [config](config.md)): перекрывает `resumes` → гард перед перезаписью обязателен.
- После apply нужен **рестарт бота** (`load_app` читает профиль на старте) — UI это прямо говорит;
  `professional_role` для HH оператор добавляет `/addrole` (кандидаты показаны).
- `resolve_hh_roles` — класс A по смыслу: не включать роль по общим словам (over-match ловит чужие роли).
- Защита от гонок генераций (`_generation`): отменённый/перезапущенный онбординг не применит старый результат.

## Связи
- **Зовёт:** `core/onboard` (движок), `core/text_gen` (extract), `core/config` (`PROJECT_ROOT`, пути local),
  `api.hh.ru/professional_roles` (каталог ролей), `ctx.notifier` (кнопки).
- **Кто зовёт:** `main.PARTS` (первым — ставит `/onboard`). Результат (`*.local.yaml`) читает `load_app`
  при следующем старте; роли-кандидаты → `/addrole` (`core/settings_menu`).
