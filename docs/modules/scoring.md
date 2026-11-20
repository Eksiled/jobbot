# core/scoring.py — мультипрофильный выбор по оценкам вакансии

## Назначение
Чистая логика выбора профиля-победителя по сохранённым оценкам вакансии (`match_scores` JSON) и
подготовки вариантов для пикера (`choose`). Связывает профиль ↔ HH-резюме. Без сети/БД (берёт данные
из переданного `ctx`/`vacancy`-строки).

## Публичные функции
- `match_lines(scores, profiles=None, score=None, show_v2=False) -> list[str]` — строки карточки с оценкой победителя, ключом профиля, его headline и короткой причиной; при битых оценках — только переданный int score. **Скоринг v2 (11.11, кусок В):** при `show_v2=True` сразу после строки «🎯 Мэтч» добавляется «🧪 v2: N%», если в записи победителя есть `v2.score` строго `int` (не `bool`/`None`/строка); иначе строки нет; сразу после неё — строки `v2.warnings` (только `list` из `str`, 12.11). `show_v2=True` передают карточки с кнопкой разбивки (TG-карточка, HH `_format_card` и карточка `apply_from_tg`; Хабр/LinkedIn рисуют строку сами) и с 19.11 (#272/B106) карточки разбора `_deferred_card` / `tg_deferred_card` — «📌 Отложенные», «⏳ Пропущенное», «Отклик/Аутрич отменён» (строка есть, кнопки разбивки там нет); черновики аутрича строку не показывают. На выбор победителя ключ `v2` не влияет.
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

### `core/language_req.py` — обязательный язык (12.11, решение владельца «2а»; чистое, без LLM)
Потолок `general.language_cap` (30) на мэтч, если вакансия ЯВНО требует язык, которого нет у кандидата. Работает во ВСЕХ источниках
(TG, HH, Хабр, LinkedIn) ДО порога — вакансия ниже порога не приходит. Повод: LinkedIn 4488401325 (Мюнхен, «Fluent German required») — v1 72 / v2 87.
- **13.11 (#136, ч.1):** `required_languages` ловит и уровни владения: «fluent/fluency/proficient/proficiency in <Lang>», «<Lang> fluency/proficiency»,
  «<Lang> (native/fluent/B2/C1/C2)», «bilingual (in) X/Y», «X and Y bilingual», списки из 3+ языков (защита союзов «and/и/,»), прилагательные
  native/advanced/strong/excellent/business-level — только перед «language/skills/level/proficiency/communication/(written and spoken)/is required»
  или концом фразы («excellent German cars» — НЕ требование); «native <Lang> speaker» — только с явным required/must/обязател/требуется;
  RU: «свободн\w* (владение) <яз>», «<яз> — свободно», «<яз> на уровне B2/C1/C2». Отрицание (`_NEGATED`: not required / no need for / не требуется /
  необязательно) и «speakers welcome» → не требование; начальный уровень (basic/A1/A2/начальн) гасит только СВОЙ язык (`_BEGINNER_LANGUAGE`), не всю фразу.
  **Ч.2 (13.11):** `ANALYZE_PROMPT` возвращает `required_languages` (коды ISO 639-1 из `LANGUAGES`, только обязательные); `analyze_vacancy`
  валидирует (не список/не строки → `[]` + WARN, неизвестные коды выкидываются, дедуп). `merge_required(text_required, analyses, text)` — объединение
  регэкспа и LLM-наборов из доступных анализов; код от LLM принимается, только если язык НАЗВАН в тексте вакансии (`_LANGUAGE_PATTERNS`, защита от галлюцинации «язык объявления»); обёртка `required_for(text, analyses)` (= регэксп + `merge_required`) применяется в HH (`_analyze_profiles`), Хабре и LinkedIn (+ тень v2). Список кодов в промпте строится из `LANGUAGES`; отсутствие поля в ответе LLM — молча `[]`, WARN только на неверный тип. TG-мониторинг — только
  регэксп (там скоринг без `analyze_vacancy`). Новых вызовов LLM нет.
- `required_languages(text) -> set[str]` — только обязательные требования, явными шаблонами по границе слова (класс A): «<Lang> (is) required /
  a must / mandatory / essential / needed», «must speak / be fluent in <Lang>», «<Lang>-speaking role/position», «<Lang> speaker required»,
  «Deutschkenntnisse», «fließend Deutsch», «verhandlungssicher Deutsch», «немецк\w* (язык\w*) обязател/необходим/требуется», «требуется/обязательно
  знание <яз>», обратный порядок «обязател\w*/необходим\w*/требуется/нужно + знание/владение/уровень (\w+) <яз>» или «… <яз> язык\w*» («Обязателен
  немецкий язык», «Необходим уровень английского B2», #120). Без «язык»/«знание» НЕ требование — «Обязательно немецкое гражданство»,
  «Требуется испанский NIE» потолок не дают (цена: «Требуется английский для работы с клиентами» тоже не ловится — осторожный выбор);
  с «не » перед маркером — НЕ требование. Пробелы (NBSP, табы, двойные) перед разбором схлопываются в один. Фраза (до . ; ! ? или новой строки) с «plus / nice to have / advantage / preferred / bonus / желательно / будет плюсом /
  приветствуется / как преимущество» пропускается ЦЕЛИКОМ (осторожно: лишнего не режем, но обязательный язык в той же фразе тоже не увидим).
  Голое «fluent German» без маркера обязательности — НЕ требование. Язык, на котором написана вакансия, — не требование.
- `candidate_languages(profile) -> set|None` — коды из `Profile.languages` («Английский — C1», «Russian (native)»); уровни A1/A2/basic/
  начальный не считаются; **без наследования** (#148 п.1, 13.11: пустой список НЕ берётся у первого профиля); пусто ИЛИ ни одна запись не распознана как язык («B2», «родной») → None = неизвестно.
- `missing_languages(text, profile)` — требуемые минус известные; неизвестно → пусто (класс B: «не знаем» ≠ «не говорит»).
- `apply_language_cap(scores, missing_by_profile, cap)` — контракт `apply_agency_cap` (копия, `raw_score`, причина «⚠️ нужен немецкий»);
  `cap_profiles(scores, required, profiles, cap)` — то же по всем профилям (требования считаются ОДИН раз на вакансию и передаются
  дальше, в т.ч. в v2); `language_warning(missing)` — текст пометки. Регулярки собраны при импорте.
- Разбор по КЛАУЗАМ (точка, `;`, `,`, and/but/и/но/а): маркер «plus / nice to have / preferred / желательно…» гасит только свою клаузу;
  «advantage» необязательно только в «is/would be/as an advantage», не в «take advantage of» («German required, Spanish is a plus» → {de}).
- Общие хелперы: `language_settings(cfg, profiles) -> cap` (13.11: базовый профиль больше не возвращает); `capped_analysis(result, text, profiles, cap, analyses)` — потолок +
  пересчёт победителя + разбор LLM НОВОГО победителя (Хабр/LinkedIn; нет разбора для нового победителя → WARN и фолбэк на прежний / пустой,
  НЕ сбой LLM — класс B); `language_gate_score(raw, capped, best_score)` — языковой гейт.
- Встраивание: TG (`_deliver_row`) и HH (`_analyze_profiles`) — рядом с `apply_agency_cap`; у них порог считается по `raw_score`, поэтому для
  языка отдельный «гейт»-балл (`language_gate_score` = min(raw, cap)) — без него потолок не мешал бы доставке. Гейт берётся у ИТОГОВОГО победителя после потолка (иначе победитель A 90→30 и новый B 40 проходили бы порог по 90 A). Неязыковые
  потолки гейтят КАК В dev (решение мейна): TG — по максимуму raw (`result.best_score`), HH — по raw итогового победителя; порог HH =
  min(raw победителя, языковой гейт). Если языковой потолок задел хоть один профиль, языковой гейт = ИТОГОВЫЙ балл победителя после ВСЕХ потолков (язык + агентство + релокация/low-info) — иначе A 90→30 (язык) при B 80→20 (агентство) проходил бы по 80. В TG языковой гейт считается ДО `_sender_username` (срезанные вакансии не тратят ResolveUsername). Хабр/LinkedIn — после оценки,
  перед `threshold_for_key`, с пересчётом победителя. v2 (`compute_v2`): не покрыт язык → балл v2 = cap, `raw_language` = прежний, предупреждение
  «⚠️ нужен …» в `warnings` (видно в разбивке).

### `core/remote_geo.py` — «удалёнка только из страны X» (12.11, решения владельца «1б» — все источники, «2а» — отсекать; чистое)
Повод: из 9 доставленных LinkedIn-карточек 6 были «remote», но с привязкой к стране (UK-remote, «US citizenship», India, Ontario, Philippines),
кандидат — в Армении. Если удалёнка ЯВНО привязана к стране/региону, куда кандидату нельзя, профиль исключается ДО LLM; не осталось профилей —
вакансия отсекается без вызова LLM.
- `country_resolver(cfg)` — кэшируется по содержимому словарей конфига (пересобирается только при их изменении), скомпилированные шаблоны —
  тоже один раз; `remote_geo_lock` считается ОДИН раз на вакансию, профили только сравнивают множества. Публичные хелперы, на которые
  опирается модуль: `core.relocation.alias_pattern(alias)` (шаблон алиаса страны со склонениями) и `core.scoring_v2.country_key(name, preset)`
  (каноническое имя страны через `country_aliases`).
- `country_resolver(cfg)` — распознаватель стран из СУЩЕСТВУЮЩИХ словарей: `scoring_v2` пресет `country_aliases` / `known_countries` /
  `country_groups` (EU…) + русские/ISO алиасы `core.relocation.COUNTRY_ALIASES`; новых словарей стран нет.
- `remote_geo_lock(text, location=None, *, countries) -> set|None` — страны/группы, которыми ограничена удалёнка, только при явном маркере
  (по границе слова): «<C>[- ]only», «remote within/in <C>», «<C>-based candidates/applicants/talent/residents», «must be <C>-based» (просто «US-based company» — НЕ привязка, это локация работодателя), «must be based/reside/live in <C>», «authorized / eligible /
  right to work in <C>», «<C> work authorization», «<C> citizenship», «green card», «no visa sponsorship» + страна, рус. «удалённо (только) из/по <C>»,
  «только для резидентов/граждан <C>», «гражданство <C> обязательно». НЕ привязка: часовой пояс («US time zone overlap», «CET hours»),
  «worldwide/anywhere/из любой точки», «clients in the US», «US market», страна без маркера, простое упоминание граждан («We help US citizens
  relocate») — `<C> citizen` только как требование («must be a US citizen», «US citizenship required/only»). Отрицание гасит ТОЛЬКО ту привязку, что попала
  в саму фразу отрицания, и только если там есть гео-слово (location/based/reside/citizenship/work authorization/visa/residency, рус. стемы
  гражданств\w*/резидент\w*/виз\w*/местонахожден\w*/проживан\w*/разрешени\w* на работу) или страна, привязанная к такому слову («US citizenship is
  not required», «No UK work authorization needed», «гражданство РФ не требуется» → не режем); «UK only — no degree required» / «UK only — US
  citizenship not required» / «UK only — no experience with US clients required» → UK-привязка остаётся. «РФ» — в `core.relocation.COUNTRY_ALIASES`; «no visa sponsorship» — НЕ отрицание,
  а сам признак привязки (но в клаузе с отрицанием ничего не добавляет). «remote position in Ontario, Canada» — следующая клауза
  смотрится, только если в ней одно название страны. Все шаблоны — по клаузам (`core.text_norm.split_clauses`). Клаузы режутся по . ; ! ? и новой строке с защитой сокращений U.S./U.K. (иначе «clients in the US. No visa sponsorship» склеивалось в привязку). Двухбуквенные коды (US/UK) — с учётом регистра (решение мейна 12.11), чтобы местоимение «us» не читалось как США; **ограничение:** строчное «within the uk» не ловится. None = привязки нет/неясно (класс B).
  `location` (LinkedIn) — только подсказка, какая страна имелась в виду («authorized to work in this country»); одна страна в location без
  текстового маркера НЕ режет.
- `remote_geo_requirements(text, location=None, *, countries) -> dict[str, set[str]]|None` (#120) — то же, но с ВИДОМ требования на страну:
  `citizenship` («must be a <C> citizen», «<C> citizenship required/only», «requires <C> citizenship», «green card», «только (для) граждан <C>»,
  «гражданство <C> обязательно/требуется», «требуется/обязательно/необходимо/нужно гражданство <C>» — с «не » перед маркером не считается),
  `either` дополнительно — «Remote (<C>)» / «Remote (<C> only)» (решение владельца 2б, 13.11: гражданство ИЛИ проживание; вложенное «<C> only» внутри скобок отдельно не считается); `residence` («<C> only», «remote within/in/from <C>», «<C>-based candidates», «must be based/reside/live in», «удалённо из/по/в <C>»,
  «только для резидентов <C>», «находиться / проживать в <C>»; причастие «проживающ\w* в <C>» — только как требование: сразу после «(не-)только/исключительно/обязательно
  (для) (кандидатов/специалистов)», или в начале клаузы после «только (для) граждан <X>,» — «Для кандидатов, проживающих в РФ, — по ТК»,
  «Не обязательно проживающим в РФ» НЕ режут), `either` (work authorization / authorized / right·eligible to work in <C>,
  «no visa sponsorship» + страна, «authorized to work in this country» + location). `remote_geo_lock` = ключи этого словаря (контракт прежний).
  Шаблоны — пары `(вид, шаблон)` в `_TEMPLATES`. Название «Middle East and North Africa» защищено от разреза клауз по «and» (ограничение: прочие названия с «and» — «Bosnia and
  Herzegovina only» — режутся `split_clauses` и привязкой не ловятся). Пробелы (NBSP, двойные) перед разбором схлопываются.
  «Remote (<C>)» — для ЛЮБОЙ страны, не только регионов (ждёт решения владельца, находка /code-review №6).
- (14.11, #150 К2) `candidate_citizenship` понимает и русские названия стран из `cfg.onboard_form.country_aliases` («Россия» = `Russia`; только сторона профиля, тексты вакансий матчатся как раньше); обязательное поле `languages` в `missing_scoring_fields` считается заполненным при любом непустом списке (язык не из справочника допустим — решение владельца 14.11; на проверку языковых требований вакансий в `core/language_req` это не влияет).
- `candidate_citizenship(profile, cfg) -> set|None` — `Profile.citizenship` (пусто → неизвестно; без наследования от первого профиля, #148 п.1), имена через `country_resolver`
  («Россия»/«РФ»/«Russia» → russia), группы раскрываются; «Российская Федерация» — общий алиас RU в `core.relocation.COUNTRY_ALIASES`, «Russian»/«RF» — алиасы ТОЛЬКО для
  гражданства (`_CITIZENSHIP_ALIASES`, в словари вакансий не идут: иначе «Russian language» стал бы упоминанием страны); casefold-резолвер
  кэшируется (`_casefold_resolver`). Хоть одна запись не распознана → None (неизвестно) + WARN один раз на значение.
- Решение по профилю (`_locked_out`): по каждой стране привязки (с раскрытием групп) все её виды должны выполниться; профиль остаётся, если
  выполнена ХОТЬ ОДНА страна (как раньше — «любое пересечение»; ограничение: «US citizenship; remote within EU» читается как ИЛИ).
  `residence` — пересечение с `allowed_countries` (пустая география → не применяется); `citizenship` — с гражданством, а если оно неизвестно —
  прежнее поведение (по странам проживания); `either` — гражданство неизвестно → вердикт по проживанию; география пуста → только «да» по
  гражданству, иначе не применяется; оба известны → ИЛИ. Неизвестное никогда не превращается в «нет» сверх прежнего (класс B).
- Группы регионов (`core/config.py` `ScoringV2Cfg.country_groups`): EU, LATAM, APAC, MENA (+ алиасы «Latin America»/«LatAm», «Asia-Pacific»/
  «Asia Pacific», «Middle East and North Africa»): «LATAM only», «Remote (LATAM)», «Latin America only» → привязка {latam}.
- `expand_countries(countries, cfg)` (13.11, #140) — публичная обёртка `_expand_lock`: раскрыть группы стран (EU → страны ЕС); зовёт `part_linkedin` для стран из ручного `linkedin.locations`.
- `allowed_countries(profile, cfg)` — допустимые страны кандидата: СВОИ (без наследования) `location_country` + `relocation_ready` с группами через
  общий `core.scoring_v2.allowed_scoring_countries` (его же зовёт v2 `_score_format`). Пустая география → правило не применяется.
- `geo_locked_out(text, profile, cfg, location=None)` — набор привязки, если профиль надо исключить (ни одна страна/группа не пересекается
  с допустимыми), иначе None (в т.ч. когда география кандидата неизвестна). `geo_confirmed_eligible(text, profile, cfg) -> bool`
  (#148 п.9, 14.11) — True ТОЛЬКО если ограничение распознано до конкретных стран И гражданство/`location_country` кандидата известны
  и подходят; зовёт автопилот (`no_location_restriction`): иначе блок как раньше (неизвестно ≠ подходит, класс B). `geo_eligible_profiles(profiles, text, cfg, location=None) -> (profiles, lock)` — оставшиеся профили + привязка.
- Встраивание (одна реализация на все источники): TG `_deliver_row` — ДО LLM и ДО `_sender_username`/ResolveUsername (анти-бан), всех исключило →
  `status='low_match'`, `match_reason` «удалёнка только …», без карточки. HH `_analyze_profiles` — исключение `HHGeoLocked(countries)` → пропуск
  с `skip_reason` «удалёнка только …» без LLM. Хабр/LinkedIn — `filtered`, счётчик `geo_cut`, INFO «удалёнка только …» (LinkedIn — после
  фильтра удалёнки, `location=vac.location`; в итоге ручного прохода «· отсечено по стране N» при N > 0).

### Profile-driven HH-поиск (шаг 8, чистое)
- `effective_roles(binding) -> list[int]` — ТОЛЬКО свои `professional_role` биндинга, дедуп (`dict.fromkeys`).
  **#148 п.2/9 (14.11): наследования глобального `hh.search.professional_role` нет** — пустой биндинг не ищется на HH
  (однократный WARN на ключ). Глобальный список работает только в single-режиме (нет `resumes`). Итоговый список ролей пуст →
  цикл HH поиск не запускает (WARN в лог, без Telegram), чтобы не искать по всему HH без фильтра.
- `gate_profiles(ctx) -> dict` / `app_gate_profiles(app) -> dict` — профили для keyword-гейтов (мульти-профиль или `{'default': профиль}`;
  вторая — по `app`, её зовёт post_search).
- `relocation_ready_codes(profile, cfg) -> frozenset[str]` (`core/remote_geo.py`, 14.11) — `scoring.relocation_ready` → v1-коды стран
  (`core/relocation.py`) с раскрытием групп гео-пресета («EU» → страны ЕС) и алиасов; нераспознанное — WARN один раз на значение; результат и обратная карта алиасов кэшируются: ключ конфига считается один раз на объект `cfg` (новый объект или замена контейнера
  пресета → новый ключ). **Известное ограничение (14.11):** правка вложенных списков/словарей гео-пресета НА МЕСТЕ кэш не сбрасывает — бот
  такие поля на лету не меняет. `cfg=None` → `ValueError`. v1-справочник `COUNTRY_ALIASES` содержит все 27 стран ЕС (14.11; столицы
  добавлены только новым странам — «София»/«Рим» как имена дали бы ложные срабатывания). Тот же
  `relocation_ready` учитывают письма (`core/text_gen`) и бейдж релокации в аутриче/отложенных карточках (`tg_deferred_card(..., cfg=)`).
  Передаётся в `relocation_verdict(text, location, relocation_ready=codes)` (HH `_analyze_profiles`, TG доставка, автопилот, rescore):
  страна вакансии в наборе → `RELOC_OK` (без штрафа/блока).
- `build_hh_search(hh_cfg, resumes, profiles, resolve_area=None) -> HhSearchCfg` — собирает
  ЭФФЕКТИВНЫЙ поиск: `professional_role` = объединение `effective_roles` по всем биндингам (пустой
  `resumes` → глобальный список). `area`/`schedule` **производны от формата работы** (#148 п.5, 13.11: только из
  `scoring.format_preference`, глобальный `schedule` и свободное `work_format` больше не решают) — ВСЕ полные профили
  remote_only (`core.scoring_v2.all_remote_only`) → `area=None` (все страны) + `schedule="remote"` (производный `schedule` важнее `extra_params.schedule`); иначе (есть
  hybrid/office/any; неполные профили не участвуют) → `area` из стран профилей (`scoring_v2.profile_country` = `scoring.location_country`, #160) через `resolve_area` (при пустой стране / нерезолве /
  исключении — **фолбэк на глобальный `area`**, не сужаем; класс B) + `schedule=None`.
  **Зачем:** профиль драйвит не только скоринг, но и ПОИСК (новый профиль сам приносит роли/гео).
  Поведение идентично до первой правки биндинга (все пусты → наследуют базу → union = база).
- `threshold_for_key(hh_cfg, resumes, best_key) -> int` — порог биндинга-победителя, иначе глобальный
  `hh_cfg.min_match_score`. Только `type is int` (битый/None/неизвестный ключ → глобальный, класс B).
- `set_binding_field(resumes, key, field, value) -> list[ResumeBinding]` — ИММУТАБЕЛЬНЫЙ апдейт поля
  (`professional_role`/`min_match_score`) одного биндинга; используется меню для персиста в overrides.

### `core/scoring_v2.py` — движок весов скоринга v2 (11.11, кусок А; чистое, без сети/LLM/БД)
**Зачем:** целостная LLM-оценка v1 плавает и слипает линейный HR в 35. В v2 LLM только ИЗВЛЕКАЕТ факты (кусок Б,
`core/text_gen.py`), а итог по весам юзера считает этот модуль — объяснимо по пунктам, тестируемо, правка весов без
платных перепрогонов. С 11.11 (кусок В) считается В ТЕНИ рядом с v1 — см. раздел «Скоринг v2 в тени» ниже.
- `CRITERIA` — `role_grade, tasks, format, domain, company_tier, company_model, employment, currency, stack`
  (с 13.11, #144, `salary` — НЕ критерий, а бонус вне нормировки, см. ниже); `BONUSES` — `relocation, benefits`. Плюс кортежи-перечисления контракта фактов (`GRADES`, `DOMAINS`, `WORK_FORMATS`…).
- `score_v2(facts, profile_scoring, preset) -> V2Result` — итог. **Формула #144 (решение владельца 13.11):**
  `raw = Σ(w·v по пунктам с данными) / Σ(w ВСЕХ взвешенных пунктов) × 100` — пункт без данных (`None`) даёт 0 баллов,
  его вес остаётся в делителе (раньше выпадал и вес перераспределялся → пост из трёх строк набирал ≈100). Нет данных ни
  по одному пункту с весом > 0 → `score=None`, `raw=None` (класс B, не 0). Бонусы вне нормировки: релок +7 при
  `relocation_offered is True`, бенефиты +2 при `benefits is True` (вес×100) и **бонус з/п** `_salary_bonus` (±10, см.
  шкалы) → итог `clamp(raw + бонусы, 0, 100)` → потолок детальности (`empty` ≤30 — только если нет НИ роли, НИ компании
  (25в, #280, `has_role_or_company`), `medium` ≤70, ПОСЛЕ бонусов) →
  округление half-up (`floor(x+0.5)`, 72.5→73).
- `V2Result` — `score:int|None` · `raw` · `cap` (потолок, если `detail_level` empty/medium) · `bonuses` (реально
  начисленные баллы релока/бенефитов) · `salary_bonus: float` (баллы з/п: +10/−10/0) · `salary_note: str` (пометка з/п,
  она же в `reason`) · `breakdown: list[CriterionScore]` (все 9 пунктов в порядке `CRITERIA`; `contribution` — баллы
  в `raw`, сумма = `raw`) · `reason` (русские пометки через «; ») · `warnings: tuple[str]` (12.11 — строки-предупреждения для карточки, пока только «з/п обсуждается»). `CriterionScore` — `name/weight/value/contribution/note`.
- `ScoringProfile` — настройки кандидата (из `Profile.scoring` + `Profile.skills`); с 14.11 (#163) грейды и форматы — НАБОРЫ:
  `grades: tuple` (порядок `GRADES`) и `format_preferences: tuple` (порядок `FORMAT_CHOICES` = remote_only/hybrid/office).
  В профиле `scoring.grade` / `scoring.format_preference` — строка (старая форма, читается как набор из одного) или непустой
  список (анкета пишет список); `any` = все три формата (раскрывается при чтении, строка `format.any` в шкалах больше не нужна
  и не читается; лишняя строка в конфиге — не ошибка).
- `read_selection(value, choices, *, grade=False, drop=None) -> tuple` — разбор строки/списка в набор (`any` раскрывается у
  форматов и занятости; грейд — строка И каждый пункт списка через синонимы/регистр `_parse_grade`; кривой пункт → `drop` + отброшен). Его же берут анкета и `text_gen`.
-  `Preset` — веса/бонусы/шкалы
  пресета + копии `fx_to_usd`/`country_groups` из конфига (у `score_v2` нет `cfg`).
- `employment_preference` — обязательное поле профиля (#148, см. `REQUIRED_SCORING_FIELDS`): строка или (с #163) непустой список из
  `full_time`, `part_time`, `contract`, `project`; `any` = все четыре; в `ScoringProfile` — `employment_preferences: tuple`.
  Используется для письма (фраза «полную занятость» — только при наборе ровно `{full_time}`) и автопилота (блок
  частичной занятости — если в наборе есть `full_time` и нет `part_time`); на расчёт `score_v2` не влияет.
- `format_accepting_profiles(profiles, cut_format) -> dict` (#142, правило 9а) — профили, чей СОБСТВЕННЫЙ `format_preference` (без
  наследования с #148; нет поля → профиль не принимает офис/гибрид) принимает формат офиса/гибрида (пересечение набора): hybrid ← hybrid/office, onsite ← office (`any` уже раскрыт); `None` → все; пусто → источник режет.
- `effective_scoring(profile) -> ScoringProfile` — настройки ТОЛЬКО этого профиля (#148 п.1, 13.11: наследования от
  первого профиля нет — ни `scoring`, ни `skills`), поверх `derived_scoring_raw`. Мягко: кривое значение → отброшено + WARN.
  `relocation_ready: false` = пустой список («не готов к переезду»).
- `derived_scoring_raw(profile) -> dict` — сырой блок `scoring` профиля + то, что выводится структурно (НЕ из свободного
  текста): `preset` — явный, иначе по ЗАПОЛНЕННОМУ `Profile.direction` через `DIRECTION_PRESETS` (`{"hr": "hr"}`), прочие
  направления → `FALLBACK_PRESET` = `neutral` (свои пресеты — #148 п.7); нет direction и пресета → нет пресета. `grade` —
  нормализация явного `scoring.grade` синонимами (`_GRADE_PATTERNS`: `mid`→middle, `jr`→junior, «тимлид»→lead, `vp`/`cto`→c_level…;
  значение — только синонимы через разделители `/ , ; | + -`, «or»/«или»; посторонние слова («not senior», «Executive Search») →
  ошибка; несколько → ВЫСШИЙ). `seniority` НЕ разбирается. Для пресета `neutral` без явных `domain_tiers` — домены из
  `Profile.target_domains` по `DOMAIN_PATTERNS` (граница слова; распознанные → 1.0, иначе плоская шкала 0.5). Домены v2 — свой список
  `DOMAINS` (+`banking`, 15.11, #20: шкала пресета `hr` — 1.0, как у fintech (решение владельца 15.11); `neutral` — 0.5;
  в `startup_risk_domains` не входит; `банк`/`bank` ушли из шаблона `fintech` в `banking`; LLM-извлечение фактов знает `banking` —
  `MATCH_FACTS_ENUMS` и промпт). Остальные сферы анкеты (edtech, healthtech… — таксономия `direction.DOMAINS`) в v2 пока не
  отображаются на домены v2 — это #144/Б-1.
- **`REQUIRED_SCORING_FIELDS`** (единственное место списка, решение владельца 13.11 «анкета должна добивать все не закрытые поля»):
  preset, grade, format_preference, location_region, location_country, employment_preference, salary_expectations (≥1 планка),
  relocation_ready, adjacent_roles, languages (распознан ≥1 язык), citizenship (непусто). `CONDITIONAL_SCORING_FIELDS`:
  `location_country` не нужен, если набор форматов ровно `{remote_only}`. Необязательны: `weight_overrides`, `domain_tiers` (из пресета).
  Явный `[]` у `relocation_ready`/`adjacent_roles` (и `false` у relocation) = ответ «нет»; нет ключа/`None` = не заполнено.
- `missing_scoring_fields(profile) -> list[str]` — незаполненные обязательные поля в порядке константы (чистая; её возьмёт анкета
  онборда #150). Неполный профиль в v2/тени не участвует (выключается только он).
- `ProfileCheck(missing: tuple, invalid: tuple)` — результат проверки одного профиля.
- `all_remote_only(profiles) -> bool` (#148 п.5) — у всех ПОЛНЫХ профилей набор форматов ровно `{remote_only}` (неполные не участвуют;
  полных нет → False). Одно решение для HH `schedule=remote` (`build_hh_search`) и Хабра `remote=true` (`run_habr_pass`).
- `resolve_preset(cfg, sp) -> Preset|None` — пресет по имени + `weight_overrides` поверх (на критерии и бонусы);
  нет/неизвестный пресет → `None`; битый вес → 0 + WARN.
- `validate_scoring_v2_split(cfg, profiles) -> (global_errors, {key: ProfileCheck})` (#148 п.1б) — глобальные ошибки (пресеты,
  курсы, страны) отдельно от профильных: неполнота (`missing`) и кривые явные значения (`invalid`); исключение при разборе ОДНОГО
  профиля → его `invalid`, не глобальная ошибка.
- `validate_scoring_v2(cfg, profiles) -> list[str]` — то же плоским списком (совместимость): веса/бонусы
  вне [0,1] или `bool`, неизвестные критерии/поля, структура и диапазоны `scales`, курсы всех валют, `country_groups`,
  у каждого профиля (только его собственный блок) — существующий `preset`, enum-поля,
  планки з/п, `adjacent_roles` (pct 0..100), `weight_overrides`/`domain_tiers`. Проверяет СЫРЫЕ словари (то, что
  `effective_scoring` молча отбрасывает, тоже видно). Глобальные ошибки → v2 выключен для всех; профильные → только для этого профиля.
  Single-mode (`app.profiles` пуст) — передавать `{"default": app.profile}`.

**Шкалы (числа — в `Config.scoring_v2.presets.<имя>.scales`, не в коде; ТЕСТОВЫЕ помечены в `core/config.py`):**
роль+грейд — **правило 11.11 «название вторично, если функционал совпадает»:** для target/adjacent
`max(оценка по названию, tasks_fit × role_tasks_cap)` (0.8, ТЕСТОВОЕ; когда побеждают задачи — пометка «роль оценена по
задачам»); по названию: target — свой грейд 1.0 / +1 0.7 / −1 0.6 / ≥+2 0.4 / ≤−2 0.3 (#163: совпадение с ЛЮБЫМ выбранным грейдом = свой; иначе — расстояние до БЛИЖАЙШЕГО выбранного, при равенстве выше/ниже — большее значение), грейд не указан (вакансии или
кандидата) 0.5 (#144, 13.11; было 0.8); adjacent — `pct/100` из `adjacent_roles` (имя без регистра), не из списка/None → 0 (только через задачи;
без `tasks_fit` → None); **other — всегда 0.0, задачи НЕ поднимают** (медиабаинг в CV ≠ цель). Пункт «задачи» считается
отдельно — двойной счёт осознанный (решение владельца) ·
задачи — `tasks_fit` как есть · **з/п — бонус вне нормировки (#144, 13.11; было взвешенным пунктом)**: `salary_max` или
`salary_min` к месяцу (year/12, hour×`hours_per_month`=160); планка в валюте вакансии (USDT=USD), иначе ПЕРВАЯ планка через
`fx_to_usd`. ratio ≥ `low_ratio` (0.80) → `bonus_match` **+10** «зарплата соответствует ожиданиям или выше» · ratio < `low_ratio`
→ `bonus_below` **−10** «зарплата ниже ожиданий», НО при `salary_negotiable is True` → **0** «з/п ниже ожиданий, но
обсуждается» + предупреждение карточки `V2Result.warnings` «⚠️ указано 800–1000 USD, но з/п обсуждается» · не указана /
валюта `other`/нет / нет планок / нет курса / период неясен (сумма вне 0.2×…5× месячной планки) → **0** с пометкой. Числа ±10
и порог — в `scales.salary` пресета (`low_ratio`, `bonus_match`, `bonus_below`), не в коде. Валидатор: `hours_per_month/
low_ratio/period_guess_*` > 0, `bonus_match` 0..100, `bonus_below` −100..0 (`bool` — не число); прочие ключи `scales.salary`
(старые `high_ratio/high/below`) терпятся; `weights.salary` пресета и `weight_overrides.salary` профиля → ошибка «неизвестное
имя 'salary'; зарплата теперь бонус: scales.salary.bonus_match/bonus_below» (v2 выключается — молча не игнорируем) · формат — матрица
по `format_preference` (remote_only 1/0.2/0.1 · hybrid 0.6/1/0.85 · office 0.5/0.9/1); при нескольких форматах — МАКСИМУМ по выбранным (#163); офис/гибрид в
`office_country` вне `relocation_ready`+`location_country` (с группами `country_groups`, напр. EU) → 0.0 при ЛЮБОМ
предпочтении (страны — через `country_aliases`; не из `known_countries` → «страна офиса не распознана», по матрице;
география профиля пуста → правило не применяется) · домен — тиры пресета, `domain_tiers` профиля поверх по ключу · тип компании; стартап в
`startup_risk_domains` (crypto/web3/igaming) −0.15 · продукт 1.0 / аутсорс-аутстафф 0.3 / агентство 0.5 (#144, 13.11; было 0.3) · занятость
full 1.0 / контракт ≥3 мес 0.8 / <3 мес или project 0.4 / контракт без срока 0.0 (#144, 13.11; было 0.6) / part_time 0.2 ·
валюта по `location_region` · стек — доля пунктов `stack_vacancy`, найденных в `skills` (точное совпадение без
регистра; только если непусты оба). У HR-профиля `skills` — фразы, стек почти всегда ≈0 (вес 0.02, осознанно).

- **Формат не указан (#144, 13.11, решение владельца; отменяет 3а от 12.11):** `_score_format` при неизвестном формате → `None`
  с пометкой «формат не указан» для ЛЮБОГО `format_preference` (по формуле #144 это 0 баллов; раньше remote_only давал 0.5).
  Именно `None`, а не 0.0: так пустой пост остаётся «нет данных» (`score=None`), а не получает 0.
- **Пост только с з/п (#144):** зарплата — бонус, не пункт → если по 9 пунктам данных нет, `score=None`, бонус не начисляется.

### Скоринг v2 в тени (11.11, кусок В) — `core/scoring_v2_shadow.py` (чистое) + `core/scoring_v2_shadow_io.py` (I/O)
- С 12.11 запись `v2_entry` несёт `work_format` из фактов LLM (remote/hybrid/office/None; старые записи без ключа — `.get`), его использует фильтр LinkedIn «1б».
- С 20.11 (#280) запись несёт `facts` — очищенные факты LLM (`role_title` ≤200 симв., `company_tier`, `company_model`,
  `detail_level`, `work_format`, `salary_min/max`, `salary_currency`; невалидное → `None`; факты не dict → `{}`) — для пересчёта без
  нейросети и сводки «📝» в слайсе 2. Старые записи без `facts` читаются как раньше.
**Зачем:** сравнить v2 с v1 на живых вакансиях, ничего не меняя в работе бота. v2 НЕ влияет на доставку, пороги, сортировку,
выбор профиля (`best_key`) и автопилот; (`/smoke` удалён из бота 13.11, #148 п.8). Считается ПОСЛЕ v1, только для профиля-победителя и только для вакансии,
которая реально идёт в карточку (после отсева по порогу) — один LLM-вызов `extract_match_facts` на вакансию.
**Хранение (без миграции):** `match_scores[<победитель>]["v2"] = {score, raw, cap, bonuses, salary_bonus:{points, note},
breakdown:[{name, weight, value, contribution}], reason, preset, work_format, facts}` (`facts` — с #280, 20.11) (`salary_bonus` — с #144, 13.11; старые записи без него и с
пунктом `salary` в `breakdown` рендерятся как раньше — `CRITERION_LABELS` хранит «Зарплата»); остальные ключи записи и записи других профилей не меняются. Кнопка разбивки читает это из
БД и НЕ пересчитывает.

Чистое (`core/scoring_v2_shadow.py`):
- `check_scoring_v2(cfg, profiles, default_profile) -> list[str]` — обёртка над `validate_scoring_v2` для старта: пустые
  `profiles` (single-режим) → `{"default": default_profile}`; исключение проверки превращается в ошибку из списка.
- `check_scoring_v2_split(cfg, profiles, default_profile) -> (global_errors, {key: ProfileCheck})` (#148) — то же раздельно;
  исключение → глобальная ошибка.
- `v2_warnings(entry) -> list[str]` (12.11) — строки-предупреждения сохранённой v2-записи (только `str` из списка `warnings`, иначе `[]`); общий фильтр для `match_lines`, `format_breakdown` и Хабр-карточки.
- `v2_entry(result, preset_name, facts=None) -> dict|None` — `V2Result` → сериализуемая запись (с 12.11 + `warnings: list[str]`; с 20.11
  `work_format` и `facts` берутся из фактов, #280); `score` не `int` → `None`.
- `attach_v2(scores, best_key, entry) -> dict` — копия `scores` с `v2` у победителя (вход не мутирует); нет записи
  победителя → возвращает исходный объект.
- `v2_of(scores) -> dict|None` — запись v2 победителя (по `best_key_from_scores`) из разобранного `match_scores`.
- `format_breakdown(entry) -> str|None` — текст сообщения-разбивки: по пункту «название — вес% × оценка%» или
  «(нет данных)», бонусы, строка «Зарплата (бонус): +10 / −10 / 0 — <пометка>» (только при
  валидном `salary_bonus` записи, с #144), балл до бонусов и потолка, потолок детальности, пометки. Русские названия пунктов —
  `CRITERION_LABELS`, бонусов — `BONUS_LABELS`. Битая запись → `None`.
- `v2_callback_data(src, ident) -> str|None` / `parse_v2_callback(data) -> (src, id)|None` — кнопка **`v2b:<src>:<id>`**,
  `src` ∈ `tg|hh|habr|linkedin` (`V2_SOURCES`), `id` — только цифры (1–20), разбор `fullmatch`. Константы: `V2_KEY`,
  `V2_CALLBACK_PREFIX`, `V2_BUTTON_TEXT` «🧪 разбивка v2», `NO_V2_TEXT` «Для этой вакансии нет оценки v2».

I/O (`core/scoring_v2_shadow_io.py`):
- `breakdown_text(ctx, src, ident) -> str|None` — текст разбивки по сохранённой записи (`format_breakdown(v2_of(<match_scores
  из БД>))`, без пересчёта); нет строки/v2 → `None`, ошибка чтения БД летит наружу. Рендер для обработчика кнопки
  `v2b:` (и для локальных проверок разработчика).
- `revalidate_scoring_v2(ctx) -> bool` — перепроверка после перечитывания профилей на лету (зовёт `part_onboard`):
  ставит `ctx.scoring_v2_enabled` (глобально) и `ctx.scoring_v2_disabled_profiles` (по профилю, #148). Глобально сломали → выкл +
  WARN + ОДНО уведомление (только при переходе вкл→выкл); профиль стал кривым ИЛИ его ошибки изменились (`ctx.scoring_v2_invalid_profiles`)
  → уведомление «v2 выключен для профиля <key>»; неполный профиль — одна WARN-строка «профиль 'x' неполный — v2 для него выключен;
  не заполнено: …» БЕЗ уведомления (анкета #150); починили → строка в лог. `init_scoring_v2` — то же на старте, возвращает
  «v2 включён глобально». Синхронная, не бросает; контекст без атрибута `scoring_v2_enabled` (тесты) не трогает.
- `scoring_v2_enabled(ctx) -> bool` — `getattr(ctx, "scoring_v2_enabled", False) is True`; контекст без атрибута = выключено.
- `scoring_v2_enabled_for(ctx, key) -> bool` (#148) — глобально включён И профиль `key` не в `scoring_v2_disabled_profiles`.
- `compute_v2(ctx, vacancy_text, winner_profile, timeout=None, *, required=None, profile_key=None) -> dict|None` — (`timeout` — потолок ожидания LLM, `None` → `V2_LLM_TIMEOUT`; TG передаёт 15 с)  v2 выключен или `ctx.textgen is None` → `None` БЕЗ вызова
  LLM. Иначе `asyncio.to_thread(ctx.textgen.extract_match_facts, …)` → перепроверка ТЕКУЩЕЙ конфигурации по профилю `profile_key` (`with_v2` передаёт `best_key`; глобальная ошибка или ошибка/неполнота этого профиля → `None` без LLM; кривой профиль — WARN, неполный — DEBUG, чтобы не засорять лог на каждой вакансии) → `effective_scoring(profile)` →
  `resolve_preset` → `score_v2` → `v2_entry`. Любой сбой (исключение, факты не распознаны, нет пресета, нет балла) →
  `None` + WARN; никогда 0. **Таймаут:** LLM-вызов обёрнут в `asyncio.wait_for(..., V2_LLM_TIMEOUT)` (20 с, константа
  модуля) — зависший провайдер не держит доставку TG (`_delivery_lock`), HH и Хабра; таймаут → `None` + WARN.
  **Перепроверка конфигурации:** ДО LLM-вызова на ТЕКУЩИХ `ctx.app.profiles` зовётся `check_scoring_v2` — профиль,
  сломанный правкой на лету (`/onboard`), даёт `None` + WARN без траты вызова; стартовый флаг остаётся внешним гейтом.
- `with_v2(ctx, vacancy_text, scores, best_key, timeout=None) -> dict` — (`timeout` пробрасывается в `compute_v2`)  `scores` с v2 у победителя или ТОТ ЖЕ объект `scores`, если v2
  нет (вызывающий сравнивает `is`); не бросает. Сохраняет в БД вызывающий.
- `scores_from_json(raw) -> dict|None` — `match_scores` из строки БД; битое → `None`.
- `v2_button_row(src, ident, scores) -> list` — ряд с кнопкой разбивки, только если у победителя есть v2 (`scores` — dict
  или JSON-строка); иначе `[]`.
- `init_scoring_v2(ctx) -> bool` — проверка на старте: ошибки → WARN по каждой + ОДНО уведомление владельцу (первые 5,
  отправка в `try/except`), `ctx.scoring_v2_enabled = False`; иначе `True`. Старт не блокирует.
- `setup(ctx)` — зовётся из `main.py` после `metrics_setup`: `init_scoring_v2` + регистрация обработчика `v2b:` (фильтр
  `F.from_user.id == owner`, как у Хабра). Нажатие: бот шлёт разбивку отдельным сообщением (сбой отправки → WARN + тост `SEND_FAILED_TEXT` «Не удалось отправить разбивку v2»); нет данных (старая карточка,
  битый JSON, сбой чтения БД) → тост `NO_V2_TEXT`.

**Где считается:** TG — `_deliver_row` после проверки порога `low_match` (не для смоука `is_test`); HH — в момент отправки
карточки (`part_hh.runner._ensure_v2` в `run_hh_cycle`/`_send_screen_results`) и `apply_from_tg` после оценки; Хабр — `run_habr_pass` до
`habr_save_score`, только при статусе `matched`; LinkedIn — так же в `run_linkedin_pass` (12.11). Подробности — в доках частей.

## Инварианты-грабли
- **Скоринг v2 в тени не трогает v1.** Сбой v2 → карточка уходит без строки и кнопки v2; запись v2 лежит только у
  победителя.
- **v2 и общий лок доставки** (`core.hh_delivery.delivery_lock` = `_delivery_lock` в TG = `_HH_CARD_LOCK` в HH): HH считает
  v2 ДО захвата лока; TG считает под локом (как v1), но с коротким таймаутом 15 с и через отдельный пул v2 — зависший
  вызов держит очередь карточек не дольше таймаута. Схемы «сначала отправить карточку, потом отредактировать» нет.
- **Свой пул потоков v2.** `_V2_EXECUTOR` (`V2_MAX_WORKERS`=2) + семафор `_V2_SLOTS`: зависшие вызовы v2 не занимают общий
  пул `asyncio.to_thread`, которым пользуется v1. Слот освобождается, когда поток реально закончил (не по таймауту
  ожидания); оба слота заняты → `compute_v2` сразу возвращает `None` + WARN, в очередь не встаёт.
- **Правка профилей на лету.** `part_onboard` после каждого перечитывания профилей зовёт `revalidate_scoring_v2(ctx)` — флаг
  меняется в обе стороны (сломали → выкл + одно уведомление; починили → вкл + строка в лог). Проверка перед каждым
  LLM-вызовом в `compute_v2` остаётся второй линией.
- **Известное ограничение:** восстановленные HH-карточки (после рестарта, из `recommendation_data`) без сохранённого v2
  его не получают — текста вакансии в этот момент нет, страницу ради v2 не открываем (см. part_hh.md).
- **Скоринг v2: `None` = «нет данных», не вердикт (класс B).** Все пункты без данных → `score=None`, не 0; бонусы и
  потолок тогда не применяются. `bool` — не число; значения вне enum/чужие типы → None. Движок не бросает на кривых
  фактах/конфиге (WARN + None по пункту).
- **`match_scores` — JSON из строки БД, может быть `None`/битым** → все парсеры (`_scores_of`,
  `profile_for_vacancy`) в `try/except` с WARN, возвращают `{}`, а не падают (класс B).
- **Строгая проверка `type(score) is int`** намеренна — защищает выбор профиля от `bool`
  (`True==1`) и частично заполненных записей.
- Фолбэк на первый биндинг при битых скорах — осознанный (письмо + резюме всё равно из ОДНОГО профиля).

## Связи
- **Зовёт:** `ctx.app.profiles` / `ctx.app.profile_for` / `ctx.app.cfg.resumes` (`core/config`).
- **Кто зовёт:** `part_hh` (выбор профиля перед письмом + резюме для поповера), `part_tg_outreach`
  (выбор профиля перед ЛС), где нужен `choose`. Оценки (`match_scores`) пишет пайплайн через `core/db`.

`core/autopilot.py`: чистые правила `is_mass_hiring`, `remote_negated`, `in_quiet_hours`, `owner_decision`, `shadow_stats`, `shadow_ready`, `effective_mode` для фильтра автопилота и слепого сравнения.

`core.autopilot.Check` — результат именованной проверки; `autopilot_checks(text, profile, cfg, *, profiles, score, username=None)` (#148 п.5–6: профиль-победитель + все профили) возвращает полный
упорядоченный набор, `first_failure` находит первый отказ, `extract_salary` извлекает максимум
зарплатного диапазона и валюту. `shadow_threshold_table` сравнивает решения владельца при
разных порогах мэтча, исключая старые записи без проверок.
Набор проверок `autopilot_checks` (порядок = порядок отказа): `profile_complete` (#148: неполный профиль по
`missing_scoring_fields` → вакансия пропускается без изменения статуса и записи в тень; отсутствующий победитель обрабатывается так же; один WARN на ключ профиля за тик) ·
`full_time` · `not_mass` · `format` (`_format_block(text, profile, cfg)`: для всех профилей смешанные сигналы удалёнки и
гибрида/офиса считаются гибридом/офисом, только если гибрид/офис ТРЕБУЕТСЯ (локальный хелпер автопилота поверх `work_format_signals`:
отрицание и «по желанию/для желающих/опционально/возможен/optional/not required» рядом с упоминанием его гасят, «офис … обязателен»/«office … required»
добавляет; `core.relocation` не меняется); профиль `remote_only` — явная удалёнка или
релокация, вердикт релокации по `scoring.location_country` (`profile_country`, #160); `hybrid`/`office`/`any` — удалёнка и явное предложение релокации проходят, офис/гибрид без предложения — только если формат
принимается (таблица `format_accepting_profiles`) И страна офиса распознана (ровно одна страна в клаузах с маркером офиса/гибрида/локации — «office in», «Локация:», «based in»…; упоминание клиентов/HQ в другой клаузе не считается) И входит
в `core.remote_geo.allowed_countries(profile, cfg)` с раскрытием групп; иначе «страна офиса не распознана» / «офис вне стран
профиля») · `grade` (по МЛАДШЕМУ из выбранных грейдов `effective_scoring(profile).grades` (#163): middle+ — блок junior/intern; junior — блок только
стажёрских сигналов `_GRADE`; intern — без блока; «ассистент/помощник/assistant» в первых двух строках `_ASSISTANT_GRADE` = junior) ·
`salary` (порог по умолчанию выключен) · `single_vacancy` (детектор мульти-вакансии: роли = `target_roles` + `adjacent_roles[].name`
всех профилей, `_profile_roles(profiles)`, строгие границы слов и русские окончания последнего кириллического слова, с кэшем
`_role_patterns`) · `languages` (#148 п.6: вакансия требует язык, которого нет в `Profile.languages` — `core.language_req.missing_languages`;
глобальный список `autopilot_forbidden_languages` удалён) · `no_location_restriction` · `no_scam` ·
`match` (≥ `autopilot_min_match`=80). Режим — `general.autopilot.tg_outreach_mode` = off (дефолт) | shadow | on; лимиты
TG-автопилота — `autopilot_daily_limit`=4/д, тихие часы `autopilot_quiet_start/end` = 22–09, окно тени `shadow_window_days`=7.
