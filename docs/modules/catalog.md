# core/catalog.py — каталог каналов (жанровая оценка)

> Модуль-доки по жёсткому шаблону: назначение · публичные методы · инварианты-грабли ·
> связи · таблицы БД. Держать в синхроне событийно (правка структуры модуля → правка этого файла).

## Назначение
Чистые функции (без сети/БД/LLM) для **жанровой** оценки канала: «постит ли канал вакансии
вообще», независимо от направления (HR/PM/dev/marketing…). Из этой оценки строится каталог по
ВСЕМ направлениям, откуда при онборде выдаётся выборка под профиль.

**Контраст с `part_tg_monitor/channel_value.py`:** тот судит канал под ОДИН профиль (HR-релевантность
конкретного пользователя) и ставил `tier=skip` — так были выброшены 212 job-каналов других
направлений (@blockchain_vacancies и т.п.). Здесь оценка жанровая, направление проставляется
отдельным шагом (`core/direction.py`).

## Публичные функции
- Скрипт разметки применяет `onboard.direction_min_job_share` из `config.yaml` к доле уникальных вакансий для всех направлений, не меняя домен и попадания маркеров.
- `job_signal(text) -> int` — сколько РАЗНЫХ жанровых маркеров в посте. Считает разные маркеры,
  не вхождения: одно «job» не делает пост вакансией, «обязанности»+«зарплата»+«требования» — делает.
  **Намеренно НЕ менялся 09.11** — это гейт хэштег-discovery (порог 1); в `looks_like_job_post` он только фолбэк.
- `looks_like_job_post(text, *, min_signals=2) -> bool` — пост похож на вакансию. **С 09.11 — СТРУКТУРНЫЙ детектор**
  (до этого «≥2 разных маркера в любом месте», и HR-блоги проходили: «вакансия/вакансии/вакансию» считались
  ТРЕМЯ маркерами + «резюме»/«требования» в прозе → 6 HR-контент-каналов давали 31–55% «вакансий»). Порядок:
  анти-жанр `NOT_JOB_MARKERS` → соискатель (первая непустая строка начинается с `#резюме/#resume/#cv/#rezyume…`,
  или «ish joyi kerak») → **анти-жанр** (`features["anti_genre"]`, 09.11 вечер: adult-набор и OTC-спам маскировались
  под вакансии рекрутера и лезли в hr-каталог — @onlyboardtg/@onlyfasly/@onlyfans_live_board/@happy_freelanc): площадки
  onlyfans/only fans/fansly/manyvids/chaturbate/stripchat/вебкам (НЕ «вебкамера» — требование к ПК; webcam только
  как «webcam studio/model») · «модел…» рядом (≤80 симв.) со скаут/чаттер/чат-оператор/«смена модели»/«оператор
  стримов» (ML-/бизнес-модели не задевает) · «чат-оператор» (любые дефис/тире/пробел) ВСЕГДА и связка
  «рекрутер / чат-менеджер» (разделитель / | \ или тире) — шаблон «Ищем рекрутера / чат-оператора! Не колл-центр…
  жильё, переезд» (решение юзера 09.11); одиночный «чат-менеджер» и «оператор чата»/«онлайн-чат оператор» — легит,
  НЕ вето · обмен: fiat first/we pay fiat/USDT⇄/P2P-арбитраж/связки P2P — ВСЕГДА;
  «обмен/продажа USDT» и OTC+USDT+fiat/курс — только если в посте НЕТ CORE-полей (легальный криптоброкер с «Что важно:»
  остаётся вакансией; цена — спам с полем «Условия:» проходит) → **вето статьи**: первая строка = заголовок статьи («как/почему/N ошибок/кейс/топ…»),
  вопрос (`?❓⁉` в конце) или анонс (вебинар/курс/эфир/подкаст… — точные словоформы) и в ней НЕТ маркера вакансии →
  нужна сильная структура (core+карточка+контакт+зарплата+формат ≥4) → **якорь** (head / emoji-карточка / поле
  CORE кроме pay) → балл `head + duty + min(core,3) + card + support ≥ min_signals`, фолбэк — маркеры прозы
  (`job_signal` после склейки форм «вакансия» в одну) ≥ `min_signals`. Без якоря: support≥1 и проза ≥ `min_signals`.
- `job_post_features(text) -> dict` — признаки для `looks_like_job_post` (и отладки): `groups` (поля-метки: CORE
  duties/reqs/offer/format/pay/stack, AUX company/apply — в начале строки с `:`/тире/короткой строкой, или inline
  `метка:`), `head` (фраза найма в первых 3 строках, «Роль @ Компания» в первой, job-хэштег где угодно),
  `first_line_marker`, `salary` (число+валюта), `contact` (контакт + слово отклика в одной строке), `card`
  (≥2 разных 📍💼🏢 или одна + 💰💵💲 в начале строк), `format_inline`, `duty_inline` («вам предстоит», «you will» —
  балл, но не якорь), `article_title`/`question_title`/`event_title`, `seeker`, `prose_markers`. `None`/"" → нули.
- `states_salary(text) -> bool` (10.11) — число с валютой или ограниченная границами слова метка зарплаты с числом в той же строке; пустой текст → `False`.
- `low_info_post(text) -> bool` (B87, 10.11) — короткий (≤ `LOW_INFO_MAX_CHARS`=400) пост БЕЗ идентифицируемого работодателя
  И БЕЗ деталей роли → `True`. Детали: CORE-группы, `salary`, `card`, `duty_inline`, `_LOW_INFO_DETAIL_MARKERS` (подмножество
  `JOB_MARKERS_BODY` без отклик/формат-маркеров), требование опыта, оплата/занятость с числом, часы в день/неделю. Компания: группа
  `company`, `_HEAD_AT`, «X is a/is hiring» (не местоимение), «компания/банк/… Имя», предлог + «Имя», строка «в X — …», корпоративный
  e-mail (не бесплатный домен). Голое «удалённо» деталью НЕ считается. Пустой/длинный → `False`. Калибровка 10.11: 27/475 релевантных.
  **ВРЕМЕННО (решение владельца 10.11):** пост со ссылкой на LinkedIn → всегда `False` (детали по ссылке, мы их пока не читаем);
  одна точка правки — первая проверка в `low_info_post`, убрать, когда бот сам начнёт обрабатывать LinkedIn.
- `has_linkedin_link(text) -> bool` (B87, 10.11) — структурный матч URL по хосту (`_LINKEDIN_URL`): `linkedin.com` с
  поддоменами и `lnkd.in`, со схемой или без; слева не `[\w.@/-]` (не `notlinkedin.com`, не e-mail, не путь чужого URL),
  справа `/?#:`/пробел/`,;!)]`/конец или `.` не перед буквой (не `linkedin.community`). Слово «LinkedIn» без URL → `False`.
- `normalize_post(text) -> str` — стабильный ключ шаблона: копии одного объявления сводятся к одному
  тексту (срезаны url/@/t.me/пунктуация/числа). Нужен для детекта массовых рассылок.
- `broadcast_texts(channel_posts, *, min_channels=3) -> set[str]` — тексты, встречающиеся в ≥3 каналах
  (сигнатура бродкаст-спама: один пост «Вакансия: Рекрутер» размножен по десяткам релеев).
- `channel_spam_share(posts, broadcast_set) -> float` — доля постов канала из набора рассылок (0..1).
- `job_rate(posts, *, min_signals=2) -> float` — доля job-подобных постов канала (0..1).
- `confidence(posts_seen, *, full_at=10) -> float` — доверие к оценке по размеру выборки (0..1):
  канал с 1 постом (1/1=100% job_rate) — шум, не основание судить.
- `channel_quality(*, job_posts, posts_seen, avg_views, posts_per_day, subscribers=None,
  is_chat=False, …) -> float` — качество как ИСТОЧНИКА вакансий, 0..100. Состав: жанровость (0..55,
  = 75% объём-по-логшкале + 25% чистота) + размер (0..25) + активность (0..20), всё ×`confidence`;
  чаты ×0.6. ГЕЙТ: нет job-постов → 0.
- `name_suggests_job(username, title) -> bool` — слабый сигнал по имени/названию. НЕ оценка качества:
  только приоритет дочитывания каналов без текстов (из discovery).
- `catalog_tier(score, *, shortlist_min=35, keep_min=12, spam_share=0, spam_cutoff=0.5) -> str` →
  `shortlist`/`keep`/`drop`. `keep` намеренно: канал другого направления/со слабой выборкой держим,
  но на подписку не предлагаем. Спам-релеи (`spam_share ≥ cutoff`) капаются из shortlist в keep.

- **Правило «агрегатор» (владелец 13.11):** канал, у которого БОЛЬШЕ `onboard.aggregator_streak` (=5) постов ПОДРЯД заканчиваются ссылкой на сторонний сайт вместо контакта рекрутёра, — агрегатор.
  - `link_kind(url, *, employer_hosts) -> 'contact'|'employer'|'external'|None` — по ХОСТУ (равен или поддомен, не подстрока): t.me/telegram, mailto/tel/tg, e-mail, телефон → contact;
    `employer_hosts` (ATS greenhouse/lever/ashby/recruitee/…, HH, Хабр Карьера, LinkedIn), поддомен `careers.`/`jobs.`, путь `/careers`, `/career`, `/vacancies`, `/vacancy`, `/вакансии`, `/karriere`, `/join-us` → employer (путь `/jobs` НЕ исключение — он у досок-агрегаторов; списка «известных досок» в коде нет); остальное (в т.ч. сокращатели) → external.
    Запись списка вида `хост/путь` (напр. `docs.google.com/forms`) матчит хост (равен/поддомен) И префикс сегментов пути (`/document/...` — нет). Вызовы правила передают `OnboardCfg.aggregator_link_hosts` = employer + `aggregator_neutral_hosts` (мессенджеры/соцсети/формы из `config/config.yaml`, решение владельца 14.11: «мы в MAX» в хвосте — не сторонний сайт; классифицируются как employer, НЕ как контакт). Путь нормализуется (`.`/`..`, в т.ч. `%2e%2e`) до сравнения.
    Голый домен без `http(s)://`/`www.` (класс A: «skills.Strong», «success.excellent» в тексте) — ссылка, только если хост известный (Telegram / из списков хостов) или зона в нижнем регистре и 2-буквенная либо из `_BARE_URL_TLDS` (com/net/org/io/ai/app/…).
    Телефон — только с `+`, «тел/tel/phone/телефон», `tel:` или 10–15 цифр подряд; зарплаты/годы («100 000 - 150 000», «2024-2025») и цифры внутри URL — не контакт. `@username` = контакт через `_mention_is_contact`, КРОМЕ упоминания самого канала (решение владельца 13.11: «Подписывайтесь @our_jobs» — не контакт рекрутёра); ссылки t.me на сам канал (`_self_telegram_link`, в тексте/скрытых ссылках/кнопках) тоже игнорируются. Канал берётся из `id`/`link` поста или `post_tail_kind(..., channel=)`.
  - `post_tail_kind(post, *, employer_hosts)` — с конца текста до 3 непустых строк, пропуская строки без ссылок/контактов; решающая строка: контакт > external > employer
    (есть ЛС рекрутёра — не агрегатор); скрытая ссылка относится к строке, только если её текст стоит там целым токеном; кнопки решают, только если решающей строки нет.
  - `aggregator_streak(posts, *, employer_hosts) -> int` — самая длинная серия `external` по хронологии (пустые посты пропускаются); серия рвётся при разрыве id сообщений > `AGGREGATOR_MAX_ID_GAP`=20 (превью разных дат — не «подряд»); `is_aggregator(streak, *, min_streak_exclusive)`.
  - Серия считается ТОЛЬКО по постам из превью t.me/s (в записи пула есть ключ `links`): посты TGStat-поиска — выборка, не «подряд». Нет таких постов → вердикта нет.
  - Где применяется: `catalog_build.py` → `tier='drop'`; `catalog_cleanup.py` → причина `aggregator`; `run_post_search` → кандидат не берётся. Исключения — `onboard.aggregator_allow_channels`.

## Инварианты-грабли
- **Класс A (матч по границе слова, не подстрокой):** все маркеры матчатся через `kw_pattern`/
  `_kw_hit` из `filtering.py`, а не `in`. `NOT_JOB_MARKERS` держать узким и точным.
- **Детектор вакансии — структура, не слова прозы (09.11).** Грабли, на которых ловились при настройке
  (каждая — с тестом): `kw_pattern` — префикс, поэтому «релокация» НЕ ловит «релокацией» → в инлайн-списках
  русские ОСНОВЫ («релокаци», «удалённ»); событийные слова, наоборот, — ТОЧНЫЕ формы («эфир» ловил «Эфириум»);
  «вакансия» в head-фразах НЕТ (в блогах она в заголовке прозы) — head = «ищем/требуется/в поиске/hiring/…kerak»
  или job-хэштег; «открытая вакансия» НЕ head (фраза из HR-блогов); неоднозначные метки (опыт/задачи/формат/pay/
  rate…) — только строгая форма «Метка:»/короткая строка; «Топ-менеджер» ≠ статья «Топ…»; вето статьи снимается
  маркером вакансии в первой строке («🎙 Вакансия: редактор подкастов»). Скорость ~1–2 мс/пост (prose ленивый,
  `_SALARY` с якорем против O(n²)).
- **Объём важнее плотности (урок «ценность-за-хит»):** жанровость = 75% объём + 25% чистота. Канал
  с 44 вакансиями из 117 полезнее чата с 15/15 — шум отфильтруем сами, вакансии взять больше неоткуда.
- **Clamp `rate = min(1, job_posts/posts_seen)` ОБЯЗАТЕЛЕН:** в ветке discovery это `relevant_posts`
  и `screened_posts` из разных источников, их согласованность не гарантирована; без clamp `rate>1`
  выносит шкалу за потолок 55.
- **Гейт `job_posts<=0 → 0`:** иначе в каталог лезут крупные новостники (та же ошибка, что ловил
  `value_score`).
- Размер: подписчики надёжнее просмотров (views есть лишь у ~7% постов TGStat) → при наличии
  `subscribers` используются они, иначе фолбэк на `avg_views`.

## core/catalog_transfer.py — перенос каталога между операторами (11.11)
Чистые функции (без файлов/БД): выгрузка `channel_catalog` владельца в JSON и загрузка в БД другого оператора.
Зачем: партнёру с пустой БД нужен размеченный каталог для `/channels`, а копия базы унесла бы личные данные.
- `FORMAT_NAME="jobbot.channel_catalog"`, `FORMAT_VERSION=1` — конверт файла (`format`, `version`, `exported_at`, `columns`, `rows`).
- `EXPORT_COLUMNS` — **белый список** публичных полей канала: `username, channel_id, title, subscribers, peer_type,
  category, language, country, posts_seen, job_posts, job_rate, spam_share, avg_views, posts_per_day, first_post_ts,
  last_post_ts, direction, domain, quality_score, tier, sample_posts, kind, purpose, purpose_direction, liveness, labeled_at`
  (`sample_posts` — с 14.11, #153: JSON-текст как в БД; метки #152 `kind…labeled_at` — с 14.11, второй заход #153;
  `FORMAT_VERSION` не поднят — старые файлы без этих колонок импортируются, старые боты лишние колонки игнорируют).
  `direction_hits` убран из выгрузки 14.11 (deprecated, никем не читается) — в старых файлах ключ просто игнорируется. НЕ выгружаются (состояние/действия владельца):
  `source, status, first_seen, updated_at` и **любая будущая колонка** — новое поле попадёт в файл, только если его явно
  вписать сюда (регресс-тест `test_catalog_transfer.py` добавляет колонку в схему и проверяет, что её нет в выгрузке).
  `COLUMN_TYPES` — допустимые python-типы на импорте (bool как int отклоняется).
- `build_export(rows, *, exported_at) -> dict` — только поля белого списка, сортировка по username.
- `parse_payload(payload) -> list` — проверка конверта ДО записи; чужой формат/версия/нет `rows` → `CatalogFormatError` (понятный текст).
- `normalize_row(raw) -> (row|None, reason|None)` — username `@X`→`x`, regex `^[a-z][a-z0-9_]{3,31}$`; неверный тип → отказ;
  ключи вне белого списка молча отбрасываются (файл не может проставить `status`/`source`/даты).
- `FILL_COLUMNS = ("sample_posts", "kind", "purpose", "purpose_direction", "liveness", "labeled_at")` (14.11, #153) — колонки,
  которые импорт ДОПИСЫВАЕТ в уже существующие строки, но только где локальное значение NULL — **по каждой колонке отдельно**
  (`COALESCE`; локальная метка не перезаписывается). Новые строки получают их при вставке. Строка считается в `filled` один раз,
  если дописана хоть одна колонка; dry-run и реальный прогон считают одинаково (тест — БД, где NULL только часть меток).
- `LABEL_VALUES` — допустимые значения меток на импорте: `kind` ∈ `catalog_labels.KINDS`, `purpose` ∈ `PURPOSES`, `liveness` ∈
  `LIVENESS`, `purpose_direction` ∈ `core.direction.DIRECTIONS`; иное → строка отклоняется (`invalid <колонка>`), мусорные метки
  не пишутся (онборд отбирает каналы по ним). `labeled_at` — любая строка.
- `valid_sample_posts(value) -> bool` — `sample_posts` должен быть JSON-массивом строк; иначе `normalize_row` отклоняет строку
  (`invalid sample_posts`). `fillable(row, local) -> bool` — заполнит ли строка файла хоть одну NULL-колонку `FILL_COLUMNS` (для dry-run).
- `plan_import(raw_rows, existing_usernames) -> ImportPlan(to_add, skipped_existing, rejected, to_fill)` — существующие НЕ
  перезаписываются; существующие с непустыми `FILL_COLUMNS` → `to_fill` (дозаполнение NULL), остальные — пропуск;
  дубль внутри файла → отклонён.

**Скрипты (I/O):**
- `scripts/catalog_export.py --out <file.json> [--db] [--overwrite] [--include-rejected]` — БД только через `connect_readonly`
  (`mode=ro`), явный список колонок (пересечение белого списка со схемой, без `SELECT *`); запись через temp + replace.
  **По умолчанию строки `status='rejected'` в файл НЕ идут** (14.11, #156, решение владельца: статус в файл не входит, и мусор
  после чистки #149 встал бы у другого оператора как `candidate`); `--include-rejected` — выгрузить все строки. Итог:
  `Exported N rows (rejected skipped: M); …`. Существующий `--out` без `--overwrite` не перезаписывается (exit 2);
  `--overwrite` заменяет файл атомарно — так обновляется файл каталога в репозитории.
- `scripts/catalog_import.py <file.json> [--db] [--dry-run]` — битый JSON/чужая версия → exit 2, ничего не записано; схема — через
  `DB(path)` (без своих DDL); вставка `DB.import_catalog_rows` одной транзакцией, `source='import'`, `status` по умолчанию
  `candidate`; `to_fill` — тем же вызовом (`fill=`, `COALESCE`). Итог: `added` / `filled` / пропущено как существующие / отклонено
  (+ до 10 причин); `filled` печатается и в dry-run (по локальным значениям через `connect_readonly`). `--dry-run` БД не создаёт и не пишет.
- Файл каталога с 14.11 (#156) лежит **в репозитории** — `data/catalog/channel_catalog.json`, бот грузит его сам при старте
  (раздел ниже). `scripts/catalog_import.py` остаётся ручным инструментом (проверка `--dry-run`, загрузка стороннего файла).

## core/catalog_autoload.py — автозагрузка каталога из репозитория при старте (14.11, #156)
Зачем: партнёр и будущие пользователи получают каталог каналов вместе с кодом (`git pull` + рестарт), без передачи файла из рук в руки.
- `BUNDLED_CATALOG_PATH` = `<корень>/data/catalog/channel_catalog.json`; `BACKUP_TAG="pre_catalog_autoload"`.
- kv-ключи (новых колонок/миграций нет):
  **`catalog_autoload`** (`META_KEY`) — отметка последней успешной загрузки, JSON `{sha256, exported_at, loaded_at, added, filled}`;
  **`catalog_autoload_backup`** (`BACKUP_META_KEY`) — факт сделанного бэкапа `{filename, timestamp}`, пишется сразу после бэкапа и
  не зависит от успеха загрузки (бэкап ровно один раз на базу, даже если первая загрузка потом упала);
  **`catalog_autoload_skipped`** (`SKIPPED_META_KEY`) — sha256 последнего пропущенного «не новее» файла.
- Чистое: `decide(stored, sha256, exported_at) -> "load" | "skip_same" | "skip_older"` — «файл новее» = sha256 отличается от
  сохранённого **и** `exported_at` файла строго позже загруженного (решение владельца 14.11); более старый файл (откат кода)
  не грузится. `parse_exported_at(payload) -> str` — `exported_at` обязан быть ISO-датой, иначе `CatalogFormatError` (дата без
  зоны = UTC). `parse_stored(raw) -> dict | None` — битая отметка **или отметка с битой/пустой датой** = «отметки нет» (WARN в лог).
- `load_bundled_catalog(db, path=BUNDLED_CATALOG_PATH) -> AutoloadResult(status, added, filled, rejected, backup, error)` —
  синхронный I/O, зовётся из потока. Порядок: sha256 файла → совпал с отметкой → `skipped_same` **без разбора JSON** (повторный
  старт ~0,01 с) → совпал с `catalog_autoload_skipped` → `skipped_older` тоже без разбора → `parse_payload` + `parse_exported_at`
  → `decide`; `skip_older` (отпечаток другой, дата та же или раньше): ничего не грузится, отпечаток запоминается, **WARN в лог
  один раз на отпечаток** («файл отличается от загруженного, но его exported_at не позже — НЕ загружен; перевыгрузи
  `scripts/catalog_export.py`»), без сообщения владельцу → **бэкап БД один раз** (нет ни отметки загрузки, ни
  `catalog_autoload_backup`; `core.db.backup_database`, `data/backups/db.sqlite.<ts>.pre_catalog_autoload`) →
  `DB.import_catalog_with_marker` — снимок имён, `plan_import`, вставка/дозаполнение и отметка в **одной транзакции под одним
  локом** (та же логика, что у ручного импорта: новые добавляются, пустые `FILL_COLUMNS` дозаполняются, значения оператора —
  `status`, свои метки, статистика — не трогаются; сбой записи отметки откатывает и строки). Разбор JSON и бэкап — вне лока.
- **Класс B:** нет файла / битый JSON / чужой формат или версия / нет `exported_at` / занятая БД / сбой бэкапа → `status="failed"`,
  исключение наружу не идёт, **отметка НЕ пишется** (следующий старт повторит); сбой бэкапа → импорт не выполняется.
  Нет файла = сбой с сообщением при каждом старте, пока файл не появится (решение владельца 14.11).
- `autoload_catalog(ctx, path=BUNDLED_CATALOG_PATH) -> AutoloadResult` — обёртка для `main.py`: `asyncio.to_thread` (не в цикле
  событий), успех/пропуск — только лог (INFO; отклонённые строки файла — WARN), сбой — WARN + сообщение владельцу «⚠️ Каталог
  каналов из файла репозитория не загружен: <ошибка>. Бот работает дальше, загрузка повторится при следующем старте.». Никогда
  не бросает (неожиданное исключение → `log.exception` + то же сообщение).
- `stop_autoload(task, timeout=2.0)` — остановка при выходе: отмена задачи + ожидание не дольше `timeout`, никогда не бросает
  (`None`/завершённая задача — ничего не делает). `main.py` создаёт задачу первой строкой внутри `try` вокруг `start_polling`
  (старт её не ждёт) и зовёт `stop_autoload` в `finally` — остальная очистка выполняется в любом случае.
- Первый старт на базе с непустым каталогом: бэкап всей БД (у владельца ~100 МБ, разово), каналы из файла, которых нет в базе,
  добавляются как `candidate`; локальные `rejected` остаются `rejected`.
- **Обновление файла — вручную владельцем, не автоматически:**
  `.\.venv\Scripts\python.exe scripts/catalog_export.py --out data/catalog/channel_catalog.json --overwrite` (база только на
  чтение, `rejected` не выгружаются) → проверить строку итога → `git add data/catalog/channel_catalog.json` → коммит → пуш.
  У остальных операторов файл подхватится после `git pull` и рестарта. Каждая версия (~10 МБ) остаётся в истории git;
  в образцах постов есть контакты из публичных вакансий — допустимо в приватной репе, при открытии репы файл убрать из истории.

**Чистка мусора — `core/catalog_cleanup.py` (чистое) + `scripts/catalog_cleanup.py` (I/O), #149, 13.11:**
- `classify_junk(row, *, now, network=frozenset(), dead_days=90, spam_min=0.5, no_jobs_min_posts=30) -> list[str]` — причины
  в порядке `REASONS`: `dead` (posts_seen=0 и last_post_ts старше dead_days), `dead_nodata` (posts_seen=0 и last_post_ts пуст —
  отдельная причина: строка могла быть просто НЕ просмотрена, считается и показывается в отчёте, но в отбор по умолчанию НЕ входит — `DEFAULT_REASONS`, решение владельца 13.11 «1б»; включать только явно `--reasons dead_nodata,…`), `spam` (spam_share ≥ spam_min И posts_seen ≥ `SPAM_MIN_POSTS`=5 — решение владельца 13.11 «2б»: вердикт по 1–4 постам не выносим; `--spam-min-posts`),
  `no_jobs` (posts_seen ≥ 30 и job_posts = 0), `aggregator` (13.11: серия по превью-постам из пулов `--pools` > `onboard.aggregator_streak`, кроме `aggregator_allow_channels`; чтение пулов — до транзакции записи), `network` (имя из файла-списка оператора И posts_seen > 0 И job_posts = 0).
  Класс B: `None`/непарсящаяся дата — НЕ вердикт (причины нет); `network` не срабатывает на непросмотренных (0/0 — дефолт колонок).
  **Причины по меткам #152 (14.11, `LABEL_REASONS`, только явно через `--reasons`, в `DEFAULT_REASONS` не входят):** только для строк с `labeled_at`
  (неразмеченные — без вердикта) и кроме защищённых (`purpose=vacancies` + `liveness` active_30d/active_90d + `kind` channel/chat/personal — personal с 14.11, решение владельца 3а).
  Цифры против метки (решение 1а, 14.11): при posts_seen ≥ `JOB_SHARE_MIN_POSTS`=5 и job_posts/posts_seen ≥ `JOB_SHARE_GUARD`=0.3 причины из `JOB_SHARE_GUARDED`
  (news_content/ads_spam/other/personal) не ставятся (`--job-share-guard`, `--job-share-min-posts`); dead/unavailable/bot/aggregator_label не затрагиваются. Причины:
  `unavailable` (kind пуст И канала нет в `with_posts` — каналы, у которых `core.catalog_labels.select_samples` по пулам непуст; kind NULL пишется
  и при сбое/невалидном ответе LLM, поэтому без доказательства «постов нет» — не вердикт; нет файлов пулов → `with_posts=None` → не срабатывает),
  `ads_spam`/`news_content`/`other` (purpose), `personal`/`bot` (kind), `aggregator_label` (purpose=aggregator, кроме `aggregator_allow_channels`,
  kw `aggregator_allow`); `dead` дополнительно при `liveness=dead`. На `--apply` строкам с `unavailable` ставится `kind='unavailable'` в той же
  транзакции (`reject_catalog_channels(..., set_kind=)`, `COALESCE` — существующий kind не перезаписывается). `--shortlist-report` — все tier=shortlist
  строки с выбранными причинами.
- `parse_network_list(text) -> frozenset[str]` — имена по строке (`@`, `t.me/…` срезаются, `#` — комментарий).
- `summarize(rows, *, now, …, examples=10) -> dict` — счёт по причинам, примеры (по username), пересечения, union, `matches`;
  только `status='candidate'` (остальные — `skipped_non_candidate`).
- Скрипт: по умолчанию **dry-run** через `connect_readonly` (без миграций и записи); `--apply` — `DB(path)` (миграция `reject_reason`),
  затем `DB.reject_catalog_channels(select, before=backup)`: внутри `BEGIN IMMEDIATE` сначала бэкап
  `data/backups/db.sqlite.<ts>.pre_catalog_cleanup` (отдельное read-only соединение + sqlite backup API; под нашей блокировкой записи
  другие писатели ждут → бэкап = ровно состояние до пометки, без окна потери чужих вставок; сбой → ROLLBACK, exit 2, частичный файл
  удаляется), потом отбор и UPDATE (только `candidate` → `status='rejected'`, `reject_reason` = причины через запятую), COMMIT;
  отчёт печатается ПОСЛЕ коммита (бот не ждёт вывод в консоль). Повтор = 0. Без DELETE, без Telegram. Имён каналов в коде нет —
  список сетки передаётся файлом `--network-file`. Непарсящийся `last_post_ts` → WARN в лог + счётчик `unparsed_ts` в отчёте.
- Rejected-строки исключены из онборда (`DB.onboard_catalog_candidates`) и из отчётных списков `catalog_build.py`
  (`get_catalog(..., exclude_rejected=True)`); полный пересчёт метрик и разметка направлений их по-прежнему обновляют.

**Метки «что это / для чего / живое ли» — `core/catalog_labels.py` (чистое) + `scripts/catalog_labels.py` (I/O), #152, 13.11:**
Зачем: владелец хочет видеть по КАЖДОМУ кандидату каталога, что это за источник, для чего он и жив ли — и долю мусора.
- Константы `KINDS` (channel/chat/personal/bot/unavailable), `PURPOSES` (vacancies/aggregator/news_content/ads_spam/other),
  `LIVENESS` (active_30d/active_90d/dead/no_data).
- `liveness(post_dates, last_post_ts, *, now, active_days=30, recent_days=90) -> str` — по самой свежей дате из пулов и
  `last_post_ts`; без LLM. Класс B: нет дат / непарсящаяся дата → `no_data`, НЕ `dead`; дата в будущем — активен.
- `build_prompt(username, title, peer_type, posts) -> str` — до 6 разных постов по 500 симв.; метки определены в промпте
  общо (без ролей/доменов/каналов владельца); `unavailable` модели не предлагается (только для нечитаемых каналов).
- `select_samples(pool, *, limit=6) -> list[str]` — образцы для промпта: есть `posts` нового парсера превью (дата, ссылки, кнопки;
  в т.ч. перечитка `recheck_preview_*.jsonl` — берётся общей маской пулов) → 6 САМЫХ СВЕЖИХ разных постов + строка `Links:` с хостами
  ссылок/кнопок (`t.me/<имя>` отдельно — контакт ≠ сторонний сайт; до 5 хостов); меньше 6 — добор из `texts`; порядок детерминирован (дата, затем id/текст — ключ кэша не зависит от порядка файлов); битые поля пропускаются. Пусто → канал `no_posts`.
- `parse_labels(answer) -> dict|None` — первый JSON-объект; неизвестный kind/purpose → `None` (не пишется, не кэшируется);
  `direction` (из `core.direction.DIRECTIONS`) только для vacancies/aggregator, иначе `None`.
- `resolve_kind(llm_kind, peer_type, username)` — поправка только `peer_type='chat'` → chat (имя на `bot` НЕ доказательство бота — канал «jobsrobot»; регресс-тест).
- `summarize(labels) -> dict` — счёт по kind/purpose/liveness/purpose_direction + `junk_criteria`: ОТДЕЛЬНЫЕ числа по
  критериям мусора (ads_spam, news_content, other, personal, dead, no_data, unclassified) — без одного общего процента (решение мейна 13.11).
- Скрипт: только `status='candidate'`; посты — `collect_from_pools` (`--pools`); без постов в пулах → LLM не зовётся, пишется
  только liveness (обычно `no_data`; дочитка превью — отдельный шаг). DeepSeek `deepseek-chat`, `--workers` (1..8, деф. 4,
  только HTTP в потоках, БД — главный поток), 3 попытки с бэкоффом 2/4 с (внутренние ретраи OpenAI SDK выключены `max_retries=0` — иначе кап обходится), невалидный JSON — 1 повтор; `--llm-cap` (деф. 4000)
  считает реальные вызовы API, не попадания кэша (кэш `llm_cache`, ключ `catalog_labels_v1`). Сбой/невалид/кап → kind/purpose
  НЕ перезаписываются (класс B), пишется только liveness; `no_data` не затирает уже известную живость. Исключение в главном цикле
  (напр. БД занята) → флаг stop + `cancel_futures`, платные вызовы из очереди не идут. По умолчанию dry-run: каталог читается через `connect_readonly` (без миграций),
  но LLM зовётся — поэтому без `--limit`/`--usernames` отказ; кэш `llm_cache` и в dry-run читается/пишется отдельным соединением
  (оплаченный пробный прогон не платится повторно); сбой кэша — WARN, не вердикт; `--limit 20` печатает строку на канал; `--apply` — сначала бэкап `data/backups/db.sqlite.<ts>.pre_catalog_labels`
  (sqlite backup API; сбой → exit 2, ничего не записано), затем `DB.set_catalog_labels` пачками по 50 (остаток дописывается в `finally` — и при падении посреди прогона). `--usernames`, `--report-json`.
  `status`/`tier`/`direction` не трогаются; направление вакансий от LLM — в отдельной колонке `purpose_direction`
  (`direction` ведёт `catalog_label_directions.py`). Колонки меток входят в экспорт каталога (`EXPORT_COLUMNS`/`FILL_COLUMNS`,
  с 14.11) — партнёр получает размеченный каталог файлом.
- `sample_posts(pool, *, limit=20, max_chars=500) -> list[str]` (14.11, #153) — свежие разные тексты постов канала для колонки
  `channel_catalog.sample_posts` (без строки `Links:`), порядок и дедуп — общий хелпер `_fresh_distinct` с `select_samples`;
  детерминировано. Зачем: ранжирование стартового набора `/channels` по словам профиля (`starter_set`) одинаково у всех операторов.

**Образцы постов в БД — `scripts/catalog_samples.py` (I/O, #153, 14.11):** `--pools` (glob, повторяемый), `--db`. По умолчанию
(без `--pools`) читает ВСЕ папки, куда проект пишет тексты постов — `scripts/catalog_build.ALL_POOL_GLOBS`: `data/tgstat_pool/*.jsonl`,
`data/tg_hashtag_pool/*.jsonl` (хэштег-поиск/коллектор), `data/hr_chats_probe/*.jsonl` (пробы HR-чатов); нет папки — просто нет файлов.
Строки Telegram-пулов (`username`+`msg_id` / `chat`+`id`, ISO-дата) `collect_from_pools` приводит к форме TGStat хелпером
`_as_pool_record` (id = ссылка `t.me/<канал>/<номер>`: номер поста уникален только внутри канала; битая дата → WARN, строка пропущена;
отчёты `similar_*.jsonl` без канала/номера пропускаются).
По умолчанию dry-run через `connect_readonly`: сколько строк каталога (все не-`rejected`) получат образцы / останутся без них.
`--apply` — сначала бэкап `data/backups/db.sqlite.<ts>.pre_catalog_samples` (sqlite backup API; сбой → exit 2, ничего не записано),
затем `DB.set_catalog_samples`. `collect_samples(patterns, usernames)` — объединяет пулы всех масок. Без LLM, без Telegram.

## Связи
- **Зовёт:** `core.text_match` (`_kw_hit`, `kw_pattern`) — единый движок матча по границе слова (до 08.11 жил в `part_tg_monitor.filtering`, там остался ре-экспорт).
- **Кто зовёт:** `scripts/catalog_build.py` (наполнение каталога), `scripts/catalog_label_directions.py`
  (разметка направлений и домена, спам-кап; LLM уточняет направление и домен независимыми полями JSON; кэш `direction_domain`), `scripts/fetch_channel_preview.py` (дочитка через `t.me/s/`; `--source`/`--since`/`--db` — выборка по источнику, напр. `tg_hashtag2`; 11.11 `--unlabeled` — каналы без `direction` и без текстов в пулах, чаты пропускаются, `--out` обязателен и должен быть НОВЫМ файлом (гонка → данные в `<out>.<ns>.partial`), HTTP 429 → бэкофф `--backoff-base` 60/120/240 с, ×3 (с 13.11 — во ВСЕХ режимах, не только `--unlabeled`; итог всегда печатает «ограничено по частоте»), без превью — счётчик, не ошибка), `part_tg_monitor/catalog_collector.py` (сборщик 2-го акка, 09.11),
  `core/settings_menu.py` (команды каталога в боте). `part_tg_monitor/hashtag_discovery.py` (07.11: гейт `job_signal`,
  скоринг `channel_quality`/`catalog_tier`, `looks_like_job_post` — только в `job_posts`). Результаты пишутся в БД через `core/db.py`.

## Таблицы БД
Сам модуль БД **не трогает** (чистые функции). Его выходы персистятся в таблицу **`channel_catalog`**
через `core/db.py`: `upsert_catalog_channel()`, читаются `get_catalog()` / `catalog_stats()`.
Ключевые колонки: `quality_score`, `tier`, `direction`, `domain`, `spam_share`, `job_posts`, `posts_seen` (`direction_hits` —
deprecated 14.11, не пишется и не читается).
Индексы (`ix_catalog_tier/direction/score`) создаются в `_migrate` ПОСЛЕ ALTER, не в SCHEMA.
