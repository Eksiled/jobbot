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

## Профиль-CRUD из меню — «👥 Профили» (шаг 9, 06.11)
Инкрементальное добавление/удаление ДОП. профиля БЕЗ затирания существующих (в отличие от `/onboard`,
который single-mode бутстрап). Входная точка — раздел `/settings → 👥 Профили` (роутинг в [settings_menu](settings_menu.md)
вызывает `profile_menu`/`start_profile`). Регистрируется в `setup(ctx)` отдельным блоком хендлеров.
- `profile_menu(ctx, cb, action)` — экран списка (`prof`), пикер удаления (`profdel`), подтверждение
  (`profdel:<key>`), само удаление (`profdelok:<key>`): убирает биндинг и пишет ПОЛНЫЙ список `resumes`.
- **Edit в CRUD (`profedit*`):** «✏️ Редактировать» → пикер профиля (`profedit`) → меню поля
  (`profedit:<key>`: Название / Headline / Роли). Название (`profedit_title:<key>`) — `model_copy(update={"title"})`
  + `_save_resumes` (ПОЛНЫЙ список). Headline (`profedit_headline:<key>`) — ввод текста → **атомарная**
  перезапись `profile.<key>.yaml` (`tempfile.NamedTemporaryFile` в той же папке → `yaml.safe_dump` →
  `os.replace`, `finally: unlink(missing_ok)`). Роли → существующий `set:rolesp:<key>` (пер-профильный
  редактор в [settings_menu](settings_menu.md)). FSM ввода (`profedit_title`/`profedit_headline`) — через
  `_profile_text`; `_profile_flow` сбрасывается на входе в список (`action=="prof"`) — чистая отмена
  навигации. Гард `_profile_allowed` (не single-mode) обязателен и на правке. Название меняется в памяти
  (`cfg.resumes`), headline в `app.profiles` — по рестарту (UI говорит «перезапусти бота»).
- `start_profile(ctx, cb)` — гард single-mode → ставит FSM `_profile_flow[owner] = {step:"document"}` → просит CV.
- FSM приёма (`_profile_document` → `_profile_text` → `_profile_review` → `_profile_callback`): CV (валидация
  суффикс/размер, обработка в фоновой задаче, ссылка держится в `_bg_tasks`) → ключ (валидация `_binding`:
  `ResumeBinding` + `[A-Za-z0-9_-]`, не «local»; коллизия ключа/файла → переспрос) → точный `hh_title`
  (или «Привязать позже») → инлайн-ревью → аппенд биндинга.
- `_save_resumes(cfg, resumes)` — пишет ВЕСЬ список: `set_override(["resumes"], [b.model_dump() …])`.
- `_profile_allowed(root, resumes)` — гард: `resumes` непусты И нет `config/profile.local.yaml`.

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
- **Профиль-CRUD пишет ВСЕГДА полный список `resumes`** (класс B: `_deep_merge` ЗАМЕНЯЕТ списки — дельта
  потеряет остальные профили). Не создаёт `profile.local.yaml` (иначе включит single-mode); профили —
  `profile.<key>.yaml` + биндинг. Движок шага 8 (`build_hh_search`/`effective_roles`) и TG-фильтр не трогаются.
  Активация добавленного профиля — по рестарту (`app.profiles` грузится на старте; in-memory hot-reload отложен).
- **Новый профиль наследует `contacts` из базового `config/profile.yaml`** (`build_profile_yaml(data, base_contacts)`),
  когда CV-экстракция их не дала: один пользователь → один telegram/email на все CV. Чтение базы в
  `_profile_callback` защищено (`OSError/UnicodeDecodeError/yaml.YAMLError` + не-dict → `base_contacts=None`,
  WARN, онборд НЕ падает — класс B). Без этого письма нового профиля подписывались выдуманным контактом
  (регресс B67, см. `core/text_gen._finalize_contacts`). Кривой необязательный `contacts` от LLM в
  `extract_from_cv` — игнорируется (не рушит экстракцию).
  Удаление мутирует `cfg.resumes` сразу (скоринг `scoring.py:100` итерирует по нему → удалённый не выбирается).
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
