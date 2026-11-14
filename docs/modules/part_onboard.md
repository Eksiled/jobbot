# part_onboard — настройка по CV (Часть 4) + движок core/onboard.py

## Назначение
Онбординг оператора из резюме: загрузка CV в бот → извлечение профиля LLM → предложенные
`profile.local.yaml`/`config.local.yaml` → подтверждение кнопкой с гардом перезаписи. Профиль больше
не пишется YAML руками. UI — `part_onboard/__init__.py`; движок — `core/onboard.py`. Чтение файла CV — `core/cv_read.read_cv(path)` (txt/md/docx/pdf → текст; зовут `core/onboard` и `part_onboard`).

## `part_onboard/__init__.py` — бот-UI
- `setup(ctx)` регистрирует `/onboard` (старт), `/onboard_cancel`, приём документа, callback apply/cancel.
- `start_onboard(ctx, message)` (07.11) — модульный старт потока (сброс `_reset_onboard` → ждём файл); его зовут
  и `/onboard`, и кнопка «📄 Настройка по CV» в ⚙️ Настройках (`set:do_onboard`).
- Поток: `/onboard` → «пришли файл» → `on_document` (валидация суффикса `.docx/.pdf/.txt/.md` + размер
  ≤5 МБ) → `onboard(path, PROJECT_ROOT/"config")` в треде → `summary_text` + кнопки → `on_apply`.
- `apply_onboard(result, out_dir)` — пишет `profile.local.yaml` + `config.local.yaml` из `result`
  (реальный вызов передаёт `PROJECT_ROOT/"config"` → файлы ложатся в `config/`).
- `summary_text(result)` — превью: сфера/роли/домены/ключевые слова/HH роли-кандидаты; при `tg_monitor.channels == []` —
  строка «Каналы: пусто — после применения подбери /channels» (11.11). Итог `on_apply` тоже подсказывает `/channels`.
- **Гард перезаписи:** если есть `*.local.yaml` ИЛИ активные `resumes` — apply требует второго
  подтверждения (`onb:apply_force`), т.к. `profile.local` ПЕРЕОПРЕДЕЛЯЕТ текущий профиль.

## Профиль-CRUD из меню — «👥 Профили» (шаг 9, 06.11)
Инкрементальное добавление/удаление ДОП. профиля БЕЗ затирания существующих (в отличие от `/onboard`,
который single-mode бутстрап). Входная точка — раздел `/settings → 👥 Профили` (роутинг в [settings_menu](settings_menu.md)
вызывает `profile_menu`/`start_profile`). Регистрируется в `setup(ctx)` отдельным блоком хендлеров.
- `_profiles_text(resumes, hh)` — чистый рендер списка «👥 Профили (N)»: название + «HH: <hh_title|⚠️ резюме не привязано> · ролей N», БЕЗ техключа (07.11).
- `profile_menu(ctx, cb, action)` — экран списка (`prof`), пикер удаления (`profdel`), подтверждение
  (`profdel:<key>`), само удаление (`profdelok:<key>`): убирает биндинг и пишет ПОЛНЫЙ список `resumes`,
  ЗАТЕМ (07.11) архивирует файлы профиля → `data/archive/<key>_<ts>/` (`profile.<key>.yaml` + `cv/…`), ключ
  освобождается для повторного add-profile. Сбой архивации — WARN + сообщение юзеру, биндинг НЕ откатывается.
- **Edit в CRUD (`profedit*`):** «✏️ Редактировать» → пикер профиля (`profedit`) → меню поля
  (`profedit:<key>`: Название / Headline / Роли). Название (`profedit_title:<key>`) — `model_copy(update={"title"})`
  + `_save_resumes` (ПОЛНЫЙ список). Headline (`profedit_headline:<key>`) — ввод текста → **атомарная**
  перезапись `profile.<key>.yaml` (`tempfile.NamedTemporaryFile` в той же папке → `yaml.safe_dump` →
  `os.replace`, `finally: unlink(missing_ok)`). Роли → существующий `set:rolesp:<key>` (пер-профильный
  редактор в [settings_menu](settings_menu.md)). FSM ввода (`profedit_title`/`profedit_headline`) — через
  `_profile_text`; `_profile_flow` сбрасывается на входе в список (`action=="prof"`) — чистая отмена
  навигации. Гард `_profile_allowed` (не single-mode) обязателен и на правке.
- **«🔗 HH-резюме» (`profedit_hh:<key>`, 07.11 — фикс бага «нельзя привязать после „Позже“»):** привязать/
  перепривязать резюме любому профилю. Живой список читается в ФОНОВОМ таске (`_fetch_hh_resumes`, ссылка в
  `_bg_tasks`) через `part_hh.runner.list_hh_resumes` → кнопки `profile:hhpick:<i>` (в callback только индекс —
  лимит 64 байта) + `profile:hhcancel`; список/ключ/`prompt_id` — в `_profile_flow` (шаг `profedit_hh_pick`),
  чужой/устаревший `message_id` → «Эта кнопка устарела.». **Фолбэк (решение юзера):** HH занят (`HHBusy`) / на
  паузе / капча-разлогин / пусто / ошибка → причина одной строкой + ручной ввод точного названия (шаг
  `profedit_hh`). Капча → `report_block`, разлогин → `report_relogin` (как в runner: HH встаёт на паузу).
  `_save_hh_title`: выбор из списка → `hh_title` + `hh_id=<id выбранного>` (фолбэк `scoring` при неоднозначном
  названии; дубль названий на HH → предупреждение); ручной ввод → `hh_id=""` + предупреждение «название не сверено».
  → `_save_resumes` (ПОЛНЫЙ список) → сброс `ctx.hh_resume_ids_resolved/attempts`, `ctx.resume_ids[key]` и meta
  `hh_resume_ids` = выбранный id (ручной ввод — ключ удаляется; иначе `ensure_resume_ids` восстановит старый id
  из кэша). Сбой записи кэша → WARN + предупреждение в ответе. **Идёт прогон HH (`_HH_LOCK` занят)** → в
  хендлере не сохраняем и не ждём: фоновый таск `async with _HH_LOCK` → то же сохранение (перепроверка биндинга)
  после прогона, ответ «привязка сохранится сразу после него».
- **Hot-reload (07.11):** после КАЖДОЙ успешной мутации (add / delete / название / headline / HH-резюме) —
  `core.config.reload_profiles(ctx.app)` → подмена `app.profiles` одним присваиванием; новый профиль сразу
  участвует в скоринге, правка headline видна сразу. Фраз «перезапусти бота» в сообщениях больше нет; если
  reload не удался: **add/headline** (меняют файлы профиля) — профиль сначала валидируется `Profile.model_validate`,
  после записи при сбое reload — ОТКАТ (add: прежний `resumes` + удаление yaml/CV; если восстановить `resumes` не
  вышло — файлы НЕ удаляются, «откат не завершён»; headline: прежний текст файла атомарно) → «файл профиля
  невалиден — изменение отменено». **Название/HH/удаление** файлы не трогают → без отката, явное «⚠️ один из
  файлов профилей невалиден — при перезапуске бот не поднимется» (load_app строгий). `app.profile` (основной)
  не перечитывается (решение юзера) — по рестарту.
- `start_profile(ctx, cb)` — гард single-mode → ставит FSM `_profile_flow[owner] = {step:"document"}` → просит CV.
- FSM приёма (`_profile_document` → `_profile_text` → `_profile_review` → `_profile_callback`): CV (валидация
  суффикс/размер, обработка в фоновой задаче, ссылка держится в `_bg_tasks`) → ключ (валидация `_binding`:
  `ResumeBinding` + `[A-Za-z0-9_-]`, не «local»; коллизия ключа/файла → переспрос) → точный `hh_title`
  (или «Привязать позже») → инлайн-ревью → аппенд биндинга.
- `_save_resumes(cfg, resumes)` — пишет ВЕСЬ список: `set_override(["resumes"], [b.model_dump() …])`.
- `_profile_allowed(root, resumes)` — гард: `resumes` непусты И не `core.config.is_single_mode(root)`.

## Автосохранение CV (07.11) — `core/cv_store.py` + оба флоу
CV, загруженный в бот, сохраняется как файл для TG-аутрича под **исходным именем** (его видит рекрутёр),
`cv_path` руками больше не прописывается.
- `core/cv_store.py` (чистое + одна IO-функция):
  - `safe_cv_filename(raw_name, suffix)` — имя из Telegram = **недоверенный ввод**: только последний компонент
    (сплит по `/` и `\`), выкинуты управляющие (`Cc`) и форматирующие (`Cf`: bidi-override/zero-width —
    против подмены видимого расширения) символы и `<>:"/\|?*`, срезаны хвостовые точки/пробелы, расширение
    принудительно = провалидированный `suffix`, длина ≤120 с сохранением расширения, кириллица сохраняется;
    пусто → `cv<suffix>`; зарезервированное имя → префикс `_`.
  - `is_windows_reserved(name)` — `CON/PRN/AUX/NUL/COM1-9/LPT1-9` + `COM¹²³/LPT¹²³`, без учёта регистра,
    в т.ч. с расширением (`con.docx`). Используется и для имени файла, и для **ключа профиля** (`_binding`).
  - `cv_target(root, key, filename)` → `root/data/cv/<key>/<filename>`; `ValueError`, если resolved-путь не
    строго внутри `data/cv/<key>` (ключ — `[A-Za-z0-9_-]+`).
  - `cv_path_allowed(root, rel) -> Path | None` (08.11, аудит) — resolved-путь CV, только если он строго внутри
    `root/data/cv` (абсолютные, `..`, symlink-побег → `None`); IO-ошибки резолва НЕ глотаются (пробрасываются).
    Зовёт `part_tg_outreach._deliver` перед `send_file`: вне `data/cv` → `needs_manual`, файл не уходит (защита от
    отправки рекрутёру `data/jobbot.session` и т.п. по опечатке в `cv_path`). Плюс валидатор `cv_path` в `core/config`
    (`ResumeBinding`/`Config`): абсолютный/корневой путь или `..` → ошибка конфига.
  - `cv_rel_path(root, path)` — POSIX-путь относительно корня (то, что пишется в конфиг).
  - `write_cv_atomic(path, data)` — temp-файл в той же папке → `os.replace`, temp чистится в `finally`.
  - `plan_profile_archive(root, key, profile, remaining, now=None)` → `(archive, moves, cv_dir|None)` — чистый
    план без записи: переносится ТОЛЬКО `config/profile.<key>.local.yaml` или legacy `config/profile.<key>.yaml` (casefold-сравнение, Windows-регистр) и файлы
    `data/cv/<key>/`; пропуск, если оставшийся биндинг алиасит ключ/профиль/CV-папку без учёта регистра; база
    `profile.yaml`/`profile.local.yaml`/чужие файлы не трогаются; симлинки/выход из папки → `ValueError`.
  - `execute_profile_archive(archive, moves, cv_dir)` → `moved` — эксклюзивное создание папки архива с ретраем
    суффикса (`_2`, `_3`…), перенос по одному файлу (`shutil.move`), затем удаление пустой `data/cv/<key>/`;
    нечего переносить → папку архива не создаёт. Зачем: удалённый профиль не держит ключ занятым навсегда.
- **add-profile:** ключ вводится ПОСЛЕ загрузки → байты CV (≤5 МБ) + санитизированное имя держатся в
  `_profile_flow` (`cv_bytes`/`cv_name`) до «✅ Добавить»; ревью показывает `CV: data/cv/<key>/<имя>`.
  Apply: `profile.<key>.local.yaml` (gitignored, 12.11) → CV (атомарно) → `_save_resumes` (ПОЛНЫЙ список, биндинг с `cv_path`). Сбой на
  любом шаге → откат созданного (CV, пустая созданная папка, yaml), каждый шаг отката отдельно с WARN, затем
  исходное исключение → алерт. Резолв пути/проверки — внутри guarded-блока (сбой ФС → алерт, не падение хендлера).
- **Занятая папка = занятый ключ (решение пользователя 07.11):** непустая `data/cv/<key>/` → «ключ занят,
  введи другой», НИЧЕГО не удаляется (как с `profile.<key>.yaml`). Пустая папка — ок.
- **`/onboard` (single-mode):** байты + имя лежат в `_pending[owner]["_cv"]` (в YAML не дампится). Apply (после
  гарда перезаписи): запомнить старые файлы `data/cv/local/` → записать новый CV → `apply_onboard(..., cv_path=)`
  (кладёт верхнеуровневый `cv_path` в копию config → `config.local.yaml`) → ТОЛЬКО ПОСЛЕ успеха удалить старые
  файлы (сбой удаления — WARN, не провал). Сбой `apply_onboard` → новый CV удаляется (если не перезаписал
  одноимённый старый), старые целы, алерт. Это единственное место, где онборд удаляет CV: повторный `/onboard`
  — явная, дважды подтверждённая замена single-mode профиля.
- Известные ограничения (осознанно вне задачи): symlink/junction внутри `data/cv` не проверяются (локальная
  машина, один пользователь); `set_override`/`apply_onboard` пишут YAML неатомарно (существующее поведение).

## `core/onboard.py` — движок (чистый, кроме LLM/HH-каталога)
- `onboard(cv_path, out_dir=PROJECT_ROOT/"config", textgen) -> dict` — читает CV → `extract_from_cv`
  (LLM) → `build_profile_yaml` + `build_config_suggestions` + `select_hh_roles`. Пишет
  `*.local.proposed.yaml` в `config/` (предложение, не авторитетный файл), возвращает
  `{profile, config, hh_roles, proposed_paths}`. Дефолт `out_dir` = `config/` (прод-вызовы пишут туда же).
- `extract_from_cv(cv_text, textgen)` — LLM-извлечение структуры из текста резюме. **С 08.11 (P0 3 шаг 1)**
  извлекает и ФАКТЫ: `metrics` (достижения «Компания: факт») и `experience` (`company/role/period/highlights`) —
  только из текста CV, ничего не выдумывать, один факт = одно место работы (иначе письма склеивают опыт разных
  компаний, кейс <работодатель-2>/SaaS ↔ RaaS). Битые `metrics` → `[]`, битые элементы `experience` выкидываются (WARN),
  онбординг не падает. `build_profile_yaml` переносит оба поля в профиль (их рендерит `text_gen.render_profile`).
- **Постобработка экстракции (11.11, онборд второго оператора):**
  - `extract_contacts(cv_text) -> dict` — детерминированный фолбэк контактов: telegram (сначала `Telegram:/TG:/Телеграм:`,
    затем ссылка `t.me/<handle>` — служебные пути из `core.text_match.TG_SERVICE_PATHS` исключены) и первый e-mail. **Голый
    `@handle` без метки Telegram/TG/тг НЕ берётся** (решение мейна 11.11: лучше пусто, чем чужой канал из опыта в подписи). **С 12.11 (#107) контакты LLM НЕ видит и НЕ извлекает:** `extract_from_cv` строит промпт из `core.privacy.mask_all_contacts(cv_text)` (почта/телефон/TG/ссылки → заглушки), ключа `contacts` в `ONBOARD_PROMPT` больше нет, `_clean_contacts` удалён; контакты профиля — из кодового извлечения по исходному CV (правила — `text_gen.md`, раздел `core/privacy.py`). Голый `@handle` берётся (первый в CV), если нет метки/`t.me` — решение владельца 12.11, отменяет решение 11.11.
  - `_clean_rejects` — из `reject_examples` выкидывается роль, совпадающая ЦЕЛИКОМ с headline / `experience[].role` /
    `target_roles` / `relevant_examples`, либо входящая/включающая её как фразу по границе слова, если вложенная фраза ≥2 слов
    (однословная «Manager» в опыте НЕ выбивает «Sales Manager»). Сравнение — по последовательностям основ слов (лёгкий
    стеммер: снятие суффиксов EN `ement/ment/er/ing/s…`, RU окончаний `ов/а/ы…`, основа ≥4 букв; `ion` НЕ снимается), поэтому
    «Product Management Lead» при роли «Product Manager» выкидывается, а «Production Manager» остаётся (класс A, без подстрок).
  - `_clean_keywords` — `filter_keywords` = только роли/профессии: выкидывает (WARN) общие слова и названия сфер `_GENERIC_KEYWORDS`
    (product, метрики, roadmap, маркетинг, trading, finance, ux…; стоп-лист сильнее ролевого маркера), а также домены
    (`map_target_domains`) и элементы `skills`/`*_domains` — КРОМЕ ключей с ролевым маркером `direction.MARKERS`; точное
    совпадение с target_roles/relevant_examples спасает всегда («crypto recruiter», «маркетолог», «hr» остаются). Пусто после
    чистки → фолбэк на target_roles+relevant_examples (пустой список ключей = keyword-гейт пропускает всё, класс B).
- `build_config_suggestions` пишет `tg_monitor.channels: []` (11.11): `_deep_merge` заменяет списки → новый оператор НЕ
  наследует HR-каналы владельца из `config.yaml`; каналы — через `/channels`. CLI `main()` печатает ту же подсказку.
  Режим добавления профиля (`/addprofile`, биндинги `resumes`) `build_config_suggestions` не зовёт → каналы владельца не трогает.
- `select_hh_roles(target_roles, hh_role_names, textgen, catalog=None) -> {roles: [{id, name}], source: llm|fallback|unavailable}` (#126, 13.11) — роли HH для профиля:
  ОДИН вызов LLM со ВСЕМ справочником `api.hh.ru/professional_roles` («id: name») + `target_roles` профиля (подсказки — `hh_role_names`;
  ≤10 пунктов по ≤80 симв., ответ `max_tokens=500`) → JSON-массив ID; назначаются ВСЕ выбранные (без капа), синонимы допустимы
  (QA → «Тестировщик»). Валидация строгая: не массив целых / хоть один ID вне справочника → ответ негоден целиком (WARN) →
  консервативный фолбэк `_fallback_hh_role_matches` (точная фраза по границе слов; одиночное общее слово из `_HH_GENERIC_WORDS` —
  «менеджер/руководитель/…» — не матчит; QA-инженер в фолбэке не находится — принято). Валидный `[]` = «ролей нет» (INFO, без фолбэка).
  Справочник не загрузился → `[]` (WARN). Зовут `onboard()` и `_extract_profile` (добавление профиля); ID → `professional_role` биндинга.
  `_hh_catalog(catalog)` — справочник через `core.catalogs.all_hh_roles()` (кэш на процесс, UA; пустой ответ НЕ кэшируется). Сбой ВЫЗОВА LLM
  (любое исключение провайдера) → WARN+фолбэк; сбой РАЗБОРА — узкий набор (ValueError/TypeError/JSON); прочее (построение промпта) не глушится.
  `source != llm` → в сводке `/onboard` и в карточке добавления профиля предупреждение (`_roles_warning`) + кнопка «🔁 Подобрать ещё раз»
  (`onb:reroles` / `profile:reroles`): заново только подбор ролей (`asyncio.to_thread`), токен `_reroles_seq` + проверка message_id/генерации —
  устаревший или конкурирующий повтор не применяется и не отменяет экран «перезаписать?»; результат не изменился → одна строка «Роли не изменились».
- `resolve_hh_roles(names, catalog)` (продовых вызовов с 13.11 нет, держим под тесты) → кандидаты из каталога HH
  (`api.hh.ru/professional_roles`). **Включение ТОЛЬКО по точному/подстрочному совпадению**; overlap
  общих слов — лишь для сортировки, не для включения (иначе «руководитель/отдела» тащит чужие роли).
  Сбой загрузки каталога → `[]` (WARN), не падаем. Кандидаты дедуплицируются по `id` с сохранением порядка ДО среза top-3
  (11.11: одна роль в нескольких категориях каталога давала «Руководитель проектов (ID 107)» ×3).

## `core/onboard_form.py` — ядро анкеты онборда (#150 К1, 14.11)
Чистый модуль (без I/O, БД, Telegram и нейросети): описание анкеты одним списком + разбор и проверка ответов.
**К боту пока НЕ подключён** — сценарий вопросов, черновик в `kv` и вызовы нейросети делает К2 (`part_onboard/form_flow.py`).

**Анкета — список `FIELDS`** (14 записей `Field` в порядке шагов): `direction` → `target_roles` → `grade` →
`adjacent_roles` → `filter_keywords` → `format_preference` → `location_country` → `relocation_ready` → `citizenship` →
`employment_preference` → `salary_expectations` → `languages` (12 обязательных вопросов блока 5) → `target_domains`
(целевые сферы, решение 4а) → `contacts` (Telegram/почта для подписи, решение 3а). Два последних — необязательные и
спрашиваются отдельным шагом, только если их нет в черновике из CV (`ask_if`), но в сводке и в «Исправить поле» видны
всегда. Добавить/убрать/переставить поле или сменить текст = правка ОДНОЙ записи (требование владельца). Тексты 12
вопросов — согласованные с владельцем (issue #150, блок 5), на «ты»; остальные тексты (вопросы без подстановки, доп.
шаги, отказы, два новых вопроса) владельцем ещё не согласованы.
- `Field` — запись поля: `key`, `title` (подпись в сводке), `question` (может содержать `{prefill}`) и
  `question_no_prefill`, `kind` (`KIND_*`), `covers` (какие ключи `REQUIRED_SCORING_FIELDS` поле заполняет), `options`
  (кнопки — функция, строит их из справочника в момент вызова), `extra_buttons` («Всё верно», «Нет таких»), `prefill`
  (значение из черновика CV; по умолчанию = `read`), `parse` (текст → значение | `Reject` | `FollowUp`), `validate`
  (для кнопок — проверка, что значение из списка), `followups` (`FollowUpSpec`: перевод ролей, процент смежной роли,
  страны переезда, валюта, «точно?», уровень языка), `list_limit`, `llm_check` (нужна проверка нейросетью «это название
  должности» — только флаг, вызов в К2), `required`, `condition` (поле скрыто совсем), `ask_if` (спрашивать ли шагом;
  в сводке поле остаётся), `read` / `store` (где поле лежит в профиле), `render` (значение → текст сводки),
  `max_attempts` = 3. `parse` принимает `(text, refs, limit)`; лимит списка берётся ТОЛЬКО из `list_limit` записи —
  вызывать через `parse_answer(field, text, refs)`.
- `Option(value, label)` — кнопка; `FollowUpSpec(step, question, options)` — доп. шаг поля (`FOLLOWUP_*`).
- `Reject(reason, example, suggestions)` — отказ: что не так + пример (+ похожие варианты для кнопок).
  `FollowUp(step, value, options)` — ответ принят частично, нужен доп. вопрос кнопками. Функции разбора возвращают
  значение, `Reject` или `FollowUp`; на кривом вводе не падают и не возвращают `None`.
- `Refs` — справочники, которые передаёт вызывающий код (в модуле их НЕТ): `known_countries`, `country_aliases`,
  `country_groups` (только для переезда), `city_hints` (город → страна), `generic_keywords`, `fx_to_usd`,
  `salary_min_usd` / `salary_max_usd` (100 / 100 000).

**Разбор и проверки:**
- `parse_list(text, *, limit, min_len=2, max_len=60, example=...)` — единый разборщик списков анкеты: делит по запятой
  (также `;` и перенос строки), обрезает, убирает дубли без учёта регистра; отказ на пусто, ссылку, `@`, длину пункта
  вне 2–60, превышение лимита. Зачем: один формат ввода «через запятую» на всю анкету.
- `validate_keywords(items, generic)` — ключевые слова: запрещены пункты короче 4 символов (кроме сокращений заглавными
  — `HR`, `QA` — и пунктов с цифрой/знаком — `C++`, `1C`) и пункты, целиком совпадающие с общим словом из `generic`
  (фраза, содержащая общее слово, проходит). В отказе — все плохие пункты и причина.
- `resolve_country(text, refs, *, allow_groups=False)` — страна по справочнику и синонимам (без учёта регистра, `ё`=`е`)
  → каноническое название; город из `city_hints` → отказ «нужна страна» с подсказкой; не узнал → отказ с похожими
  (`difflib`, до 5). `resolve_countries(text, refs, *, limit=10, allow_groups=False)` — то же для списка (гражданство,
  страны переезда; группы вроде «EU» — только при `allow_groups`).
- `region_for(country)` — регион (`ru` / `abroad`) из страны проживания (`REGION_BY_COUNTRY`); отдельного вопроса нет.
- `parse_salary(text, refs, *, confirmed=False)` — «число + валюта» → `{amount, currency, period: "month"}`; валюты —
  только `scoring_v2.PLANK_CURRENCIES` (+ написания из `CURRENCY_ALIASES` / `CURRENCY_STEMS`); нет валюты →
  `FollowUp(FOLLOWUP_CURRENCY)`; чужая валюта, два числа, ноль → отказ; сумма вне 100–100 000 USD/мес по `fx_to_usd` →
  `FollowUp(FOLLOWUP_CONFIRM_AMOUNT)`, с `confirmed=True` принимается. `salary_with_currency(amount, currency, refs, *,
  confirmed=False)` — то же после кнопки валюты. Понимает «от 2000 USD в месяц», «150 тыс руб», «150к руб», «150000 р»,
  «2000$» (`SALARY_MONTH_MARKERS`, `SALARY_THOUSAND_MARKERS`); другой период («в год», «в час» —
  `SALARY_OTHER_PERIOD_MARKERS`) → отказ «укажи сумму за месяц». Курс или пороги не число / курс ≤ 0 → проверка
  «странной суммы» пропускается (не падает и не переспрашивает из-за битого конфига).
- `parse_contacts(text)` — контакты для подписи: Telegram (`@имя`, `t.me/имя`) и/или почта → `{telegram, email}`;
  нераспознанный кусок, два контакта одного вида, пусто → отказ. Запись в профиль дополняет `contacts`, не затирая
  `phone` / `linkedin`.
- `parse_languages(text, *, limit=10)` — «язык + уровень» (`LANGUAGE_LEVELS`: A1–C2, «родной»; уровень кириллицей «В2»
  понимается) → строки вида «английский B2»; язык из `language_req.LANGUAGES` приводится к названию из
  `LANGUAGE_NAMES`, язык не из справочника принимается как есть; нет уровня → `FollowUp(FOLLOWUP_LANGUAGE_LEVEL)` с
  парами (язык, уровень|None). `format_languages(pairs)` — итоговые строки после выбора уровней.
- `adjacent_with_pct(pairs)` — смежные роли с процентом из `ADJACENT_PCT_OPTIONS` (10/20/40/60/80) → `[{name, pct}]`;
  пустой список — допустимый ответ («Нет таких»). `merge_roles(roles, translations)` — роли + перевод одним списком.

**Функции над `FIELDS`:**
- `field_by_key(key)`, `active_fields(draft)` (поля, чьё `condition` выполнено), `question_fields(draft)` (поля, которые
  надо спросить шагом: активные и с выполненным `ask_if`), `parse_answer(field, text, refs)` (разбор текстового ответа
  поля с лимитом из записи), `question_text(field, draft)` (вопрос с подстановкой понятого из CV; пустая подстановка →
  `question_no_prefill`).
- `profile_values(profile)` — значения всех полей из профиля (объект `Profile` или словарь); `apply_answers(profile_dict,
  values)` — копия словаря профиля с записанными ответами (вход не меняется).
- `summary_lines(values, draft=None)` — строки сводки «подпись: значение»; пропущенное — «не заполнено» (`NOT_FILLED`).
- `unfilled_required(values, draft=None)` — ключи незаполненных обязательных полей; `can_finish(values, draft=None)` —
  можно ли нажать «Да, дальше» (решение 16а: после «Пропустить пока» анкета идёт дальше, но закончить нельзя, пока
  есть незаполненное обязательное поле). `missing_fields(profile)` — то же по готовому профилю.

**Инварианты:**
- Кнопки — ссылка на справочник, не копия: подписи (`GRADE_LABELS`, `FORMAT_LABELS`, `EMPLOYMENT_LABELS`) накладываются
  на `scoring_v2.GRADES` / `FORMAT_PREFERENCES` / `EMPLOYMENT_PREFERENCES`; ключ подписи вне справочника → `ValueError`.
  Направления — `DIRECTION_LABELS` без «Смешанные» + «Другое».
- «Другое» в направлении пишет `direction: ""` и `scoring.preset: neutral` (`Profile.direction` принимает только коды
  из `core.direction.MARKERS`); выбор настоящего направления убирает этот запасной пресет, смена направления — любой
  пресет (он выводится из направления). Чтение: пустое `direction` + явный пресет, который через
  `scoring_v2.DIRECTION_PRESETS` однозначно соответствует одному направлению (`preset: hr`) → это направление; пресет
  без однозначного направления → «Сфера» не заполнена.
- Переезд «Да» (`True`) — не значение: `validate` возвращает `FollowUp` на страны, в профиль пишется только `False` или
  непустой список. Синоним страны принимается, только если ведёт на известную страну (на группу — лишь для переезда).
- Значение неверной формы (render падает) в сводке показывается «не заполнено» и считается незаполненным.
  Ограничение: проверки допустимости самого значения тут нет — значения должны приходить из `parse` / `validate`.
- Один список обязательных полей: тест сверяет, что каждый ключ `scoring_v2.REQUIRED_SCORING_FIELDS` покрыт `covers`
  какого-то поля анкеты. Страна проживания в анкете обязательна всегда (в `scoring_v2` при «только удалёнка» — нет).
- `False` (переезд «Нет») и `[]` (смежные «Нет таких») — заполненные значения, не «пусто».
- Матч — по целому пункту или границе слова, не подстрокой (класс A). Значений под владельца в модуле нет.

## Инварианты-грабли
- **`onboard` пишет `.proposed.yaml`, а apply — `.local.yaml`.** Разделение намеренное: предложение
  отделено от авторитетного файла, применение — явный шаг с гардом.
- **Профиль-CRUD пишет ВСЕГДА полный список `resumes`** (класс B: `_deep_merge` ЗАМЕНЯЕТ списки — дельта
  потеряет остальные профили). Не создаёт `profile.local.yaml` (иначе включит single-mode); профили —
  `profile.<key>.local.yaml` + биндинг (ключ занят, если есть `.local`- или legacy `profile.<key>.yaml` — хелпер
  `_profile_file_taken(root, key)`, единый для ввода ключа, apply и освобождения ключа после удаления).
  **Удаление биндинга, в т.ч. основного `lead`, уносит его собственный `profile.<key>.local.yaml` в `data/archive/`** (если
  файл есть и не делится с другим биндингом — правила `plan_profile_archive`) (12.11: раньше
  основной профиль лежал в `config/profile.yaml` и не архивировался) — восстановление: вернуть файл из архива + биндинг. Движок шага 8 (`build_hh_search`/`effective_roles`) и TG-фильтр не трогаются.
  Активация добавленного профиля — сразу (hot-reload `reload_profiles`, 07.11).
- ⚠️ (#148 → #150: по решению владельца 13.11 новый профиль НЕ должен ничего наследовать — недостающее добивает анкета; пока не исправлено) **Новый профиль наследует `contacts` текущего дефолтного биндинга `ctx.app.profiles[cfg.resumes[0].key]`** (12.11: словарь обновляется hot-reload'ом; фолбэк — `ctx.app.profile`, он по рестарту; раньше — файл `config/profile.yaml`) (`build_profile_yaml(data, base_contacts)`),
  когда CV-экстракция их не дала: один пользователь → один telegram/email на все CV. Файл не читается;
  не-dict/пустые контакты → `base_contacts=None` (онборд НЕ падает — класс B). Без этого письма нового профиля подписывались выдуманным контактом
  (регресс B67, см. `core/text_gen._finalize_contacts`). Кривой необязательный `contacts` от LLM в
  `extract_from_cv` — игнорируется (не рушит экстракцию).
  Удаление мутирует `cfg.resumes` сразу (скоринг `scoring.py:100` итерирует по нему → удалённый не выбирается).
- **`profile.local.yaml` авторитетен** (см. [config](config.md)): перекрывает `resumes` → гард перед перезаписью обязателен.
- После apply `/onboard` (single-mode) нужен **рестарт бота** (`load_app` читает профиль на старте) — UI это прямо говорит;
  роли HH назначены автоматически (`select_hh_roles`), правка — `/panel → HH → 👔 Роли` или `/addrole`. Ничего не подобрано: single-mode —
  «роли не подобраны: /addrole»; добавление профиля — текст «будут использованы базовые роли HH» УСТАРЕЛ (с #148 п.2/9 база не наследуется, профиль без ролей не ищется на HH) — к правке. С 14.11 онбординг и `/addprofile` пишут `filter_keywords`/`role_exclude` из CV в профиль; `build_config_suggestions` больше не пишет `tg_monitor.filter.keywords`.
- `resolve_hh_roles` — класс A по смыслу: не включать роль по общим словам (over-match ловит чужие роли).
- Защита от гонок генераций (`_generation`): отменённый/перезапущенный онбординг не применит старый результат.

## Связи
- **Зовёт:** `core/onboard` (движок), `core/config.reload_profiles` (hot-reload), `part_hh.runner.list_hh_resumes` +
  `part_hh.block.report_block/report_relogin` (привязка HH-резюме), `core/cv_store` (санитизация/путь/атомарная запись CV),
  `core/text_gen` (extract), `core/config` (`PROJECT_ROOT`, пути local),
  `api.hh.ru/professional_roles` (каталог ролей), `ctx.notifier` (кнопки).
- **Кто зовёт:** `main.PARTS` (первым — ставит `/onboard`). Результат (`*.local.yaml`) читает `load_app`
  при следующем старте; роли-кандидаты → `/addrole` (`core/settings_menu`).

- Онбординг извлекает и показывает `direction`; меню профиля сохраняет его атомарно с перезагрузкой профилей.
- `_update_profile_yaml(ctx, binding, changes)` объединяет проверку и атомарное обновление YAML для headline и направления; при неудачной перезагрузке восстанавливает исходный файл. Названия направлений берутся из `core.direction`.

## Скоринг v2: перепроверка после правки профилей (11.11)
Все перечитывания профилей идут через `_reload_profiles(ctx)` = `core.config.reload_profiles(ctx.app)` +
`core.scoring_v2_shadow_io.revalidate_scoring_v2(ctx)` (`_reload_note(ctx)` — тоже через неё): правка профиля, добавление,
удаление, привязка HH-резюме. Сломанный `scoring:` выключает скоринг v2 с одним уведомлением владельцу, исправленный —
включает обратно. На результат самого перечитывания и на v1 перепроверка не влияет и не бросает.
