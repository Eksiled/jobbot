# part_hh — HH.ru через Playwright (Часть 2)

## Назначение
Поиск вакансий на HH (залогиненный профиль `.hh_profile`), скоринг под профиль(и), генерация
сопроводительного и отклик — с подтверждением человеком. Фоновый скрининг шлёт карточки мэтчей.
Точка входа `async def setup(ctx)` регистрирует команды `/hh`,`/hh_test`,`/nanny`,`/screen`,`/hh_on`,`/invites` (+колбэк `hhinv:`, B78)
и колбэки фоновой карточки (`_apply_kb`): `hhapply:` (→`hh_begin_apply`+`apply_single`), `hhskip:`
(→`hh_decline_if_pre_send`), **`hhdefer:` (`on_defer_cb`, 07.11, «📌 Отложить» на первой карточке) → `hh_defer_if_matched`
только из `matched`** (`drafted` = отклик уже начат, отложка затёрлась бы `hh_save_cover_draft`); повтор →
«Уже в отложенных», иной статус → алерт «Статус уже изменился»; успех убирает кнопки, метрика `hh/deferred`.
**Кнопки ручного отклика (12.11):** сообщения «📋 анкета работодателя» и «⚠️ Проверь отклик вручную» (статус `needs_manual`,
пакетный прогон + `_handle_apply_result`) несут `manual_needed_keyboard(vac_id)`: `hhmanual:` (`on_manual_cb` →
`hh_mark_manual_if_needs_manual`, статус `sent`, `applied_by='manual'`, метрика `hh/manual_applied`) и `hhmdecline:`
(`on_manual_decline_cb` → `hh_decline_if_needs_manual`, метрика `hh/declined`). Только из `needs_manual`, иначе алерт
«Статус уже изменился.»; под `_HH_CARD_LOCK`; успех убирает кнопки. TG-карточку-источник не обновляют (решение владельца).

## Под-сервисы
### `runner.py` — оркестратор прогона (ядро части)
- `ensure_resume_ids(ctx, page)` — загружает кэш ID из meta БД и при необходимости читает список
  резюме HH; пустой результат/сбой допускает повтор, настроенный ID остаётся запасным вариантом.
- `list_hh_resumes(ctx) -> list[(title, id)]` (07.11) — живой список резюме для меню профилей: если `_HH_LOCK`
  занят → `HHBusy` СРАЗУ (не ждёт скрининг/отклик); иначе `_guarded_page` (`HHPaused` при паузе) +
  `parser.collect_resume_ids`. `HHBlocked`/`HHLoggedOut` пробрасываются. Зовёт `part_onboard` (фоновый таск).
- **Без ролей HH поиск не идёт (#126, 13.11, решение 2а):** если у собранного поиска (`build_hh_search`) пустой `professional_role`
  (`_hh_search_has_roles`) — `collect_vacancies` не зовётся, WARN + ОДНО уведомление «⚠️ Роли HH не заданы…» за процесс
  (`_roles_missing_notified` ставится только после успешной отправки). Иначе HH отдавал бы ВСЕ удалённые вакансии региона.
- `run_hh_cycle(ctx, dry_run, max_apply, preview, screen_only, max_scan)` — поиск → парс → скор →
  (screen_only: карточка с кнопкой; иначе — машина состояний отклика, ниже). Дневной лимит бота
  (`hh_sent_since`), ручные отклики отдельно (в квоту не идут). **Кооперативный стоп:** `hh_running`/
  `hh_stop_requested` проверяются в цикле. `_guarded_page` = лок одного доступа к профилю HH + браузер.
- **`run_apply_dialog(ctx, page, *, vac_id, url, title, decide_card, triage_card, salary, score,
  canonical_key, include_decide, text)` — ЕДИНЫЙ диалог отклика (Назад/Отмена + триаж), общий для
  `run_hh_cycle` И `apply_single`.** Машина состояний `DECIDE → CHOOSE → COVER`:
  DECIDE (`triage(DECIDE_OPTIONS)` «Откликнуться?», только при `include_decide`) — Да→CHOOSE, Пропустить→skip,
  **📌 Отложить (07.11) → `hh_update_pre_send(status='deferred')`, результат проверяется** (False → «статус уже
  изменился», без ложного «Отложено»); Пропустить тоже через гард `hh_update_pre_send`; карточка-фолбэк
  `title
url`, `_fit_card` ужимает до 3500 с сохранением ссылки (triage режет >4000);
  `mark_hh_canonical_delivered` один раз, если `canonical_key` задан. CHOOSE (`choose` резюме, при ≥2
  вариантах; `allow_back=include_decide`) — ⬅ Назад→DECIDE, ❌ Отмена→триаж; при 1 резюме UI пропускается.
  COVER (`confirm` письма с `allow_back`) — Отправить→`submit`, ⬅ Назад→CHOOSE (при 1 резюме→DECIDE, а
  без DECIDE→триаж), Отмена→триаж. Письмо кэшируется по ключу резюме (`cover_cache`). Возвращает
  `ApplyDialogOutcome(action='submit'|'handled'|'stopped', chosen_key, cover_text)`.
- **Триаж по отмене:** при отмене (не skip) шлётся `nf.triage` с карточкой Откликнуться/Отложить/Не
  интересно. Откликнуться→повтор с CHOOSE; Отложить→`status='deferred'` (`hh_update_pre_send`);
  Не интересно→`hh_decline_if_pre_send` (гард допускает `deferred`→`declined`, не затирает `sent`/`submitting`).
  Карточка триажа строится лениво (при отмене) из свежей строки БД, фолбэк `title`/`url` (не пустая).
  /stop в момент отмены → терминальный `skipped` + `stopped`. `include_decide=False` (фон) — нет DECIDE и
  нет Назад на выборе резюме; `CHOOSE_BACK` не утекает в COVER.
- **Гео и язык (12.11):** `_analyze_profiles` до LLM зовёт `core.remote_geo.geo_eligible_profiles`; все профили исключены → `HHGeoLocked(countries)`
  → вакансия пропускается с `skip_reason` «удалёнка только …» без LLM. Языковой потолок `core.language_req` — `info['language_gate_score']`, порог =
  min(raw итогового победителя, языковой гейт); неязыковые потолки — как в dev. См. `scoring.md`.
- **`show_deferred(ctx)` — ЕДИНЫЙ просмотр отложенных HH+TG+Хабр (`/deferred`/кнопка 📌):** реентранс-гард
  `hh_deferred_active` (атомарный, второй запуск отбивается); фоновые таски держатся в `_bg_tasks`
  вызывающих модулей (GC). Сначала HH-строки (`hh_deferred()`, префикс «🌐 HH: », триаж → `apply_single`),
  затем TG-строки (`db.tg_deferred()`, префикс «✈️ TG: », триаж → `outreach_task`/`tg_deferred_open`/`mail_task` (по `tg_deferred_options`)/decline через
  `update_tg_vacancy('declined')`). TG-зависимости (`outreach_task`/`mail_task`/`tg_deferred_card`/`tg_deferred_options`/`tg_deferred_open`)
  импортируются ЛЕНИВО из `part_tg_outreach` (нет цикла). Блоки внешних источников (12.11) — общий хелпер `_show_external_deferred(...)` (строки, getter БД, карточка + запасная карточка, варианты, mark-функция, действия applied/decline, подпись источника для логов/сообщений, колонка id, необязательный `on_final(ctx, id, url)` — зовётся только после успешного applied/decline): сначала Хабр (`on_final=refresh_card`), затем LinkedIn (`db.linkedin_deferred()`, `part_linkedin.runner.linkedin_card`/`linkedin_card_minimal`, `LINKEDIN_DEFERRED_OPTIONS`, `part_linkedin.linkedin_mark(…, ('deferred',))`, `on_final=None`); поведение и тексты Хабра не изменились. Блок Хабра (11.11; `db.habr_deferred()`, карточка `part_habr.runner.habr_card` с «🟪 Хабр:», v1 и строкой
  v2; URL-кнопка «🌐 Открыть» в `extra_rows`; варианты `HABR_DEFERRED_OPTIONS`: applied/decline → `part_habr.habr_mark(…, ('deferred',))`,
  при успехе → `part_habr.card_state.refresh_card` (12.11, #5: исходная карточка в чате → только «🔗 Открыть»; сбой правки — WARN, статус не откатывается)
  — тот же путь, что `habrapplied:`/`habrskip:`; defer → перечитать статус; гонка (статус сменили кнопкой исходной карточки) →
  «Статус вакансии уже изменился.»; битая строка (`habr_card` падает) → WARN + `habr_card_minimal` с теми же действиями; сбой до/при
  показе карточки → WARN + уведомление со ссылкой; сбой сохранения выбора (`habr_mark`/перечитка) → WARN + «Не удалось сохранить
  выбор…» со ссылкой; сбой отправки подтверждения после действия → только WARN (без ложного алерта);
  цикл идёт дальше; импорты ленивые). Пусто во
  всех трёх → «📭 Отложенных вакансий нет.», пустой Хабр — блока нет. `_deferred_card` толерантна к неполной строке. Карточки скоринга, отложенного и `apply_from_tg` показывают профиль-победитель и причину через `match_lines`.
  Флаг `hh_stop_requested` сохраняет /stop между элементами (проверяется до каждого диспатча).
- **`show_no_reaction(ctx, items, total, days)` (10.11) — карточки «⏳ Без реакции» (⚙️ Настройки → «⏳ Пропущенное» `set:do_noreact`; старый колбэк сводки `dsum:noreact` жив):** тот же
  реентранс-гард `hh_deferred_active`, что у `show_deferred` (один просмотр за раз); пусто → `NO_REACTION_EMPTY`; шапка с `total`
  («показываю N лучших по мэтчу», если больше лимита); элементы в порядке `db.no_reaction_items` (HH и TG вперемешку). HH — `_deferred_card`
  + `TRIAGE_OPTIONS` (apply→`apply_single`, defer→`hh_update_pre_send('deferred')`, decline→`hh_decline_if_pre_send`); TG — `tg_deferred_card`/`tg_deferred_options`.
  Для `needs_manual` в TG только две кнопки: отметить ручной отклик или убрать вакансию. Для `needs_manual` в HH (16.11, #132): «✅ Откликнулся вручную», «❌ Не интересно» + URL-кнопка «🌐 Открыть на HH» через `extra_rows`
  `triage` (как `_show_external_deferred`); `extra_rows=None` без url. «🔁 Попробовать откликнуться ботом» — ТОЛЬКО если
  `can_retry_manual(skip_reason)` (allowlist точных причин `_RETRY_SAFE_MANUAL_REASONS` = `MANUAL_REASON_FOREIGN`; не подстрока). Без кнопки:
  анкета работодателя (`MANUAL_REASON_QUESTIONNAIRE`), «отклик мог уйти» (капча `sent_possible`, `unknown` с произвольным detail,
  прерванный процесс `recover_interrupted_outbound`) и любая нераспознанная/пустая причина. Повтор — `_retry_manual_apply`: ДО requeue
  проверка `markup_paused`/`paused` (пауза → сообщение, статус не тронут; `hh_stop_requested` проверяется в цикле раньше), затем
  `hh_requeue_if_needs_manual` → `matched` → `apply_single`. Если после него статус остался `matched`/`failed`/`drafted` (отклик не ушёл,
  нового осмысленного статуса нет) — `hh_restore_needs_manual` возвращает `needs_manual` с ПРЕЖНЕЙ причиной (гард «только из этих
  статусов»); `sent`/`skipped`/`declined`/`deferred`/новый `needs_manual` не перезаписываются. Гонка → «Статус вакансии уже изменился.»
  Перед показом TG — `_tg_still_no_reaction(row)` (та же корзина, что в `db.no_reaction`), после триажа — перепроверка предиката + неизменного `outreach_status` и manual/defer/decline ПОД `part_tg_outreach._send_lock` (гонка с автопилотом). Без LLM.
- **A4 (10.11): диалог с человеком — ВНЕ `_HH_LOCK`.** `run_apply_dialog(ctx, *, …)` больше не принимает `page` (фолбэк чтения
  текста в COVER — короткий `_guarded_page`). Браузерная работа под локом, ожидание кнопок — без лока; отправка —
  `_submit_locked(ctx, vac_id, url, cover, chosen_key, *, dry_run, release_claim=False)`: заново берёт лок, перечитывает статус
  (только `matched`/`drafted`, иначе «статус уже изменился» → `None`), проверяет паузу разметки, зовёт `apply_to_vacancy`. Пауза
  (HHPaused/разметка) → сентинел `_SUBMIT_PAUSED`: `drafted` → `deferred` + событие `auto_deferred` (для `apply_from_tg`
  `release_claim=True` → захват назад в `matched`). `_dialog_guarded` + `_DIALOG_ACTIVE` — второй диалог по той же вакансии
  отбивается «уже открыт диалог отклика». Двойной отклик закрыт CAS `hh_set_apply_status('submitting')` + перечиткой под локом.
  **Интерактивный `/hh` — две фазы:** фаза 1 под локом сканирует/скорит и копит мэтчи (стоп при `len ≥ remaining`/`max_apply`;
  `batch_keys` в интерактиве не копится — дубль-регион проверяется `hh_canonical_seen` перед диалогом фазы 2), фаза 2 без лока —
  диалог → `_submit_locked` → разбор результата; `_SUBMIT_PAUSED` → стоп фазы. Недошедшие карточки → `db.hh_release_recommendations`.
  ⚠️ Остаток: `ctx.hh_running=True` на всю фазу 2 → скрининг/няня/канарейка по-прежнему ждут интерактивный `/hh` (флаг держит
  семантику /stop); для `apply_single`/`apply_from_tg` (кнопки карточек) фон свободен.
- **A5 (10.11, класс B): нераспознанный анализ ≠ 0%.** `_analysis_unparsed(info)` (не dict / reason «ответ LLM не распознан» / score
  не int) → `_analyze_profiles` бросает `HHAnalysisUnparsed`, если сбой хоть у одного профиля. `run_hh_cycle`: любой сбой анализа →
  WARN + событие `hh/analysis_unparsed`, счётчик `_ANALYSIS_FAILS[vac_id]` (на процесс): <3 → `found` + `last_attempt_run=NULL`
  (повтор в следующем цикле), 3-й → `failed` «анализ LLM не распознан (3 попытки)» (повтор после рестарта); 3 сбоя ПОДРЯД в цикле →
  стоп цикла (LLM лежит — не жжём страницы HH). `apply_from_tg` — как «сбой скоринга» (без мэтча, диалог идёт) + событие.
- **Капча посреди отклика (10.11, п.16):** `apply_to_vacancy` проверяет `is_blocked` в поллинге после «Откликнуться»
  (`_wait_for_response_state` → `'blocked'`), в модалке (перед выбором резюме, перед письмом, перед «Отправить») и в поллинге после
  «Отправить». Результат `blocked` несёт `sent_possible`: False (до клика/в модалке до submit) → `submitting→drafted→deferred`
  (`skip_reason='капча HH'`, событие `auto_deferred`) + «🧩 … отклик НЕ ушёл … /deferred»; True (после клика без формы / после
  submit) → `needs_manual` + «⚠️ … отклик мог уйти. Проверь «Мои отклики»». Переход статуса — ДО `report_block` (сбой алерта не
  оставит `submitting`). `is_blocked=None` посреди шага — WARN, поток продолжается (не вердикт).
- `apply_single(ctx, vac_id, dry_run)` — отклик по одной вакансии (путь кнопки карточки), через
  `run_apply_dialog(include_decide=False)` — **паритет с ручным `/hh`**: отмена → триаж, не «пропущено».
  ⚠️ фоновые карточки скрининга зовут `apply_single(dry_run=False)` — реальный путь.
- **`apply_from_tg(ctx, tg_vac_id, hh_id)` (08.11, P1 11b+11c) — «🟦 Откликнуться через HH» с TG-карточки.** Колбэк
  `tghh:<tg_id>:<hh_id>` регистрирует `part_hh/__init__` (`parse_tg_hh_callback` — строгий regex; гард дабл-клика
  `_TG_HH_ACTIVE` по hh_id, ставится ДО `cb.answer`; таск держится в `_TG_HH_TASKS`; кнопки карточки НЕ снимаются).
  Первым делом читает TG-строку: нет → «Вакансия не найдена»; **`is_test=1` (историческая 🧪-строка; `/smoke` удалён 13.11) → алерт «маршрут работает,
  отклик НЕ выполняется» и выход ДО паузы/`apply_from_tg`/любой записи HH**.
  `hh_already_applied(rows)` (11.11, `core/hh_delivery`) — общий предикат «на HH уже откликались» (`sent`/`submitting`/`skipped`+«уже откликались»), на нём `tg_hh_block_reason` и запрет ручной кнопки «✅ Откликнулся вручную» на TG-карточке со ссылкой на эту HH-вакансию.
  Поток: дедуп `tg_hh_block_reason(row)` (чистая, живёт в `core/hh_delivery`, реэкспорт из runner; та же функция скрывает 🟦-кнопку на TG-карточке для уже откликнутых; `sent`/`submitting`/`skipped`+«уже откликались» → «уже откликались»,
  `needs_manual` → «требует ручной проверки»; остальное, включая авто-`skipped`/`declined`/`deferred`, — можно: явный клик
  владельца) ДО браузера и повторно после чтения страницы → `_guarded_page` → `fetch_vacancy_text` (пусто → «не удалось
  прочитать», в БД ничего) + `parser.read_vacancy_header` (title/company) → `add_hh` + `db.hh_reopen_for_manual_apply`
  (занимает вакансию статусом `drafted`; уже `drafted` = отклик с HH-карточки или прерванный диалог → «заверши его или /hh»; исключение ПОСЛЕ захвата, но ДО `apply_to_vacancy` → захват снимается `drafted→matched`, можно нажать снова; сброс устаревшего `hh_stop_requested`, если HH-цикл не идёт) → скоринг
  `_analyze_profiles` (общий с `run_hh_cycle`; без порога и keyword-гейта; сбой → WARN, без скоров) → **11c `_link_check`**
  → `run_apply_dialog(include_decide=False, warning=...)` → `apply_to_vacancy` → `_handle_apply_result` (общий с `apply_single`).
  **11c сверка пост↔вакансия (`part_hh/link_check.py`, чистое):** `build_link_check_prompt` (сравнение по должности/
  обязанностям, НЕ по компании/бренду/юрлицу — кейс Sharmax Motors ↔ «БАРС…»; тексты в разделителях как недоверенные
  данные), `parse_link_check` (первая строка ровно `SAME`/`DIFFERENT`, иначе `None`), `link_check_warning` (DIFFERENT →
  «⚠️ По ссылке другая вакансия: …»; `None`/сбой LLM → «⚠️ Не удалось сверить…» — класс B, сбой ≠ вердикт). Предупреждение
  идёт в карточку и префиксом в заголовок `confirm` письма (`run_apply_dialog(warning=)`); **отклик НЕ блокирует**.
- **Пара черновик→итог (09.11):** черновик — `hh_save_cover_draft(..., variant=<text_gen.letter_variant(voice)>)` (`manner`/`neutral`; с #195 без `tone`; метка
- **#190 Ч3:** `hh_save_cover_draft(..., profile_key=chosen)` пишет `letter_profile`; после `status=sent` (`_run`-цикл и `_handle_apply_result`) вызывается `voice_learning_flow.schedule(ctx, ключ профиля)` — фоновая проверка правок (не ждёт кнопок).
  кэшируется вместе с письмом на профиль, в confirm скрыт); при `sent` (`run_hh_cycle` и
  `_handle_apply_result(ctx, vac_id, title, url, res, cover_text)`) — `cover_letter=` итог;
  письмо генерится `textgen.cover_letter(text, profile, title=title, salary=, cfg=)` (блок голоса — манера из `person_voice` или нейтральный, #195) — заголовок задаёт рамку грейда (lead/IC), подпись без Email (09.11); без письма → `letter_variant='undelivered'`.
- `_guard_cover(ctx, cover, salary_text, vacancy_text, profile)` — `letter_guard` + строка «стиль: …» (`cover_gap_warning`) +
  «нейро: …» (`letter_flags.warning_lines`, финал профиля-победителя не флагается); `_cover_header` — guard первыми, кап 10
  + «… и ещё N» (08.11). НЕ блокирует. 09.11: + пункты кодовых фраз (`code_phrase.confirm_lines`), кодовые фразы — в
  `allowed_phrases` детектора; строки «🔑 …» (`phrase_keys`) — над вопросом confirm, после блока ⚠️. `gate_skip_reason`/`_format_card`/`_apply_kb` — UX. **Релокация (09.11):** `_analyze_profiles` штрафует скоры профилей с
  `RELOC_ABROAD` (по тексту описания; локацию со страницы HH не читаем) и кладёт в `info` `raw_score` (сырой скор победителя) +
  `relocation_flag`; порог `threshold_for_key` и skip_reason — по `raw_score`; плашка `RELOCATION_BADGE` в `_format_card`,
  `_deferred_card` (из `recommendation_data`) и карточке `apply_single`.
  **Отсев офиса/гибрида (#142, 13.11):** `run_hh_cycle` сразу после keyword-гейта, ДО LLM — `core.relocation.office_cut(текст описания)` →
  `skipped`, `skip_reason=OFFICE_CUT_REASON`; regex-отсев только если `parser.fetch_vacancy_text` нашёл блок описания (атрибут
  `description_found` у возвращённой строки; фолбэк `main, body` — без regex-отсева: шум страницы); повторно перед карточкой (интерактив)
  и в `_send_screen_results` (фон) — только LLM-ветка при наличии v2 `work_format` → `skipped`. Восстановленные из БД `matched`/`drafted`
  (текста в строке нет) не перепроверяются. **Правило 9а:** режем, только если формат не принимает ни один профиль
  (`core.scoring_v2.format_accepting_profiles`); `_analyze_profiles` оценивает только принявшие профили, никого → `HHOfficeCut`
  (в цикле → `skipped`; в отклике по кнопке из TG — `skipped` + сообщение «Отклик не запускаю: формат вакансии — офис/гибрид…»);
  поздние LLM-проверки режут, если не принимает победитель. Независимо от `hh.search.schedule`; исключение —
  визовая поддержка/релокационный пакет. Штраф/плашка релокации на новых вакансиях после этого практически не срабатывают.
  **Потолок агентства (09.11):** `_analyze_profiles` — `agency_verdict(text, analysis.domain, analysis.company)` по каждому
  анализу; AGENCY только если хоть один AGENCY и ни одного CLIENT (противоречие → без потолка); `apply_agency_cap` ДО штрафа
  релокации; `info['agency_flag']` → `recommendation_data`; плашка `AGENCY_BADGE` в `_format_card`, `_deferred_card`, карточке
  `apply_from_tg` (при сбое скоринга — по тексту, без записи в БД). Кейс #7470 (IT SCOUT, domain «…(кадровое агентство)»).
- **Profile-driven поиск (шаг 8, СДЕЛАНО):** фетч идёт не по плоскому `cfg.search`, а по
  `scoring.build_hh_search(cfg, resumes, profiles, resolve_hh_area)` — роли из всех биндингов,
  `area`/`schedule` производны от формата (remote→все страны). Порог — `scoring.threshold_for_key`
  под профиль-победитель (`best_key`): свежий скоринг → `result.best_key`; recovery-ветка →
  `_recovered_best_key` из сохранённых `match_scores`. `resolve_hh_area(country, country_names_ru)` (#160, решение «1а»):
  страна анкеты `scoring.location_country` → русское название из `cfg.onboard_form.country_names_ru` → id регионов HH с ТОЧНО
  совпадающим именем (`catalogs.all_hh_areas`, без подстроки); нет названия / совпадения → `[]` (поиск по глобальному `area`).

### `apply.py` — механика отклика в DOM (анти-бот критично)
- `apply_to_vacancy(page, url, cover, …, resume_hash, resume_title, on_foreign_modal)` → `{status: sent/already/blocked/
  failed/dry_run/questionnaire/relogin/unknown/foreign_declined}`. **Инварианты перед submit:** непустой cover (B72);
  `is_login_redirect`/`is_logged_out` → `relogin` (не `failed`, не «вакансий нет» — B73); `_same_vacancy`
  (страница = выбранная вакансия; региональный поддомен `*.hh.ru` — тот же источник по регистрируемому
  домену, B93; чужой домен/`http`/креды/порт — не вакансия); `is_blocked` → капча/логин; `application_confirmed` → already.
  **Модалка «другая страна» (#170):** `has_foreign_modal` — чистый детект по полной фразе HH; кнопка
  «Все равно откликнуться» нажимается ТОЛЬКО после `True` от колбэка `on_foreign_modal` (HITL-запрос
  владельца, `_ask_foreign_apply` в runner, таймаут 300 с); без колбэка/молчание/ошибка → `foreign_declined`
  (fail-safe, отклик не отправлен).
- **dry_run НИКОГДА не кликает «Откликнуться»** — на no-letter-ветке первый клик сам отправляет.
- `_select_resume` — выбор резюме в поповере по `resume_hash`/`resume_title` (из `ResumeBinding`, шаг 6a.2).
- `_send_posted_letter`/`_add_letter_after_sent` — дослать письмо в чат вакансии; `_chat_matches_vacancy`/
  `_trusted_chat_url` — не отправить в чужой чат. `has_questionnaire` — анкета → не автоотклик.
- **Строгость origin (B93):** `_same_origin` — точный origin (на нём `_trusted_chat_url` = строго
  `chatik.hh.ru`), НЕ ослаблять под поддомены. Послабление по регистрируемому домену `hh.ru` живёт
  только в `_same_vacancy`. Досылке после мгновенного отклика передаётся фактический `page.url`
  (страница могла быть на региональном поддомене); при `failed` «не та вакансия» в лог пишется
  фактический `page.url`.

### `parser.py` — поиск и чтение
- `build_search_url(base, search)` — **НЕ текстовый поиск:** `professional_role` + мультистрана `area` +
  `remote`; `page=N` (0-based) для страниц >0, перекрывает `extra_params`. **`collect_vacancies(page, base, search, *, is_seen,
  max_pages, page_delay, stop_seen_share, sleep)`** (#279/B110, 20.11) — листает выдачу (свежие сверху) до страницы, где доля
  уже виденных (`is_seen` = есть в `hh_applications`) ≥ `hh.stop_seen_share`, либо пустой страницы, либо потолка
  `hh.max_pages_per_pass`; между страницами пауза `hh.page_delay_seconds`; дедуп id между страницами; капча/логин на любой
  странице — исключение, проход стоп без повторов; INFO «выдача: страниц N, карточек M, новых K, стоп: …». Решение «где
  стоп» — чистая **`page_stop_reason(pages_read, page_ids, seen_ids, *, max_pages, stop_seen_share)`** → `empty`/`seen`/
  `max_pages`/None. `stats=` (dict) — те же цифры структурно (для смоука). В `run_hh_cycle` «виденная» = есть в `hh_applications` ИЛИ в
  `ctx.hh_pending` (собрана прошлыми проходами, но не обработана из-за `screen_batch`); такие карточки идут в поток ПОСЛЕ свежих,
  в конце прохода `hh_pending` пересчитывается (что так и не попало в БД; кап `_HH_PENDING_MAX`=500 через `_pending_cards`, INFO
  «очередь необработанных: N, отброшено по лимиту: K»; теряется при рестарте; сброс при смене URL поиска — `ctx.hh_pending_key`).
  **Капча/разлогин/HHCheckUnknown на странице ≥2** (решение «52а», 20.11): собранное кладётся в `exc.collected`, стоп в логе
  `captcha`/`logged_out`/`unknown`, исключение пробрасывается; `run_hh_cycle` переносит собранное в начало `hh_pending` и
  дальше обрабатывает блок как раньше (report_block/relogin/skip) — страниц вакансий в этом проходе не открывает.
  `fetch_vacancy_text`/`parse_published_at`/`vacancy_id`. `is_blocked`/
  `blocked_content`/`is_login_redirect`/`CAPTCHA_SELECTORS`; `HHBlocked`/`HHLoggedOut`. `read_vacancy_header(page)` (08.11) — (заголовок, компания)
с уже открытой страницы вакансии (нет элемента → ""). **`collect_resume_ids(page, base_url)`** —
  читает живой список резюме HH (`/applicant/resumes`): пары (заголовок↔id) для авто-резолва `hh_id`.

### `ranking.py` — свежесть и приоритет (чистый)
- `freshness(published, now, max_age)` · `priority(match_score, fresh, cfg)` · `split_and_sort` (мэтчи
  по приоритету) · `is_hot` (горячая = свежая+высокий скор) · `parse_hh_date`.

### `nanny.py` — трекинг исходов
- `run_nanny`/`nanny_loop` — читает страницы откликов HH, классифицирует смену статуса (приглашение/
  отказ/просмотр), `_origin_tag` отделяет бот/ручные. Пишет исходы в БД.
- **07.11:** «просмотрен(о)» → исход **`viewed`** (раньше `reply` — завышал response rate). **Пагинация**
  `?page=N` до `hh.nanny_max_pages` (6) с паузой 2–4 с, стоп когда страница не дала новых откликов; проверки
  логина/капчи на КАЖДОЙ странице (блок/сбой на стр. >0 → обрабатываем уже собранное, `blocked`/`partial`) (раньше читала 1 страницу = 20 карточек при 58 откликах → 13 без исхода).
  `_merge_page(collected, items)` (чистая, дедуп по id), `_unknown_badges(items)` (чистая) → WARN
  `[nanny] unknown badges` с короткими надписями карточек без известного бейджа (диагностика, не вердикт; только новые id за процесс).
  Бейдж «ожидание/не просмотрен» снимает ТОЛЬКО исход `viewed` — ручные `reply/interview/offer/reject` не трёт.
- **09.11 (B78): бейдж «Приглашение» ≠ собес.** Бейдж пишет НЕ `interview`, а **`invite_pending`** (`db.hh_set_invite_pending(vid, prev)`,
  compare-and-set от увиденного `prev`; повторный бейдж на строке из invite-семейства — без изменений и без карточки,
  `nanny_invite_decision`). После сводного алерта — по карточке на каждое новое приглашение «Это реальный собес?» с 3 кнопками;
  сбой сводного алерта не мешает карточкам, сбой карточки → WARN + подсказка «открой /invites».

### `invites.py` (чистое) + `invites_io.py` (aiogram) — подтверждение HH-приглашений (09.11, B78)
- Исходы invite-семейства: `invite_pending` (ждёт) → кнопка **✅ Реальный собес** = `interview` · **📋 Анкета/тест** = `invite_form` ·
  **❌ Нет / автоотбивка** = `invite_auto`. В «ответили»/собесы идёт ТОЛЬКО `interview` (+`offer`); остальные — отдельной строкой.
- Чистое: `parse_invite_callback(data)` (`hhinv:<vacancy_id>:r|f|n`, fullmatch) · `invite_keyboard(vid)` · `invite_card_text(title, company,
  url, current_outcome=None)` · `nanny_invite_decision(prev)` · `human_outcome(value)` (подпись исхода для алерта) · константы
  `INVITE_FAMILY`/`CHOICES`/`LABELS`/`OUTCOME_HUMAN`.
- I/O: `handle_invite_callback(ctx, cb)` — персистентный хендлер `hhinv:` (owner-фильтр), состояние в БД → **кнопки живут после
  рестарта** (НЕ `notifier.confirm()`); `db.hh_confirm_invite` атомарный: переход из `invite_pending` и **переклик внутри семейства
  разрешён** (решение юзера 09.11), повтор той же кнопки → «Уже отмечено», исход вне семейства (reject/offer/viewed…) → «locked», кнопки
  не меняют (правка — `/responded`). Карточка перерисовывается по текущему исходу из БД, клавиатура остаётся.
  `show_invites(ctx, msg)` — команда **`/invites`**: список `invite_pending` (≤20 карточек + «…и ещё N»).
- `outcome_at` при подтверждении НЕ меняется (время приглашения — решение юзера 09.11).

### `block.py` — `paused`/`report_block`/`report_relogin` (пауза по капче/блоку + relogin-алерт, B73).
- **События (10.11, 1a):** при НОВОЙ паузе (после дедупа) `report_block` пишет `action_log hh/captcha`, `report_relogin` — `hh/relogin`
  (`result='event'`, до отправки алерта; сбой записи → WARN). Авто-откладывания ботом (`_defer_markup_draft`, пауза при submit, капча) —
  `hh/auto_deferred` (клик владельца «Отложить» — НЕ событие). Считает `db.failure_event_counts` → строка «За вчера» в «⚠️ Сбои».
- **Пауза «только отправка» по разметке (09.11, канарейка):** meta `hh_markup_broken` (+ `hh_markup_broken_source` =
  `canary`|`modal`). `markup_paused(ctx)` · `report_markup_broken(ctx, *, text, source)` (дедуп: уже на паузе → тихо; сбой
  доставки → WARN, пауза остаётся) · `clear_markup_pause(ctx)` · `markup_resume_keyboard()` (кнопка `hhmarkup:resume`) ·
  `MARKUP_PAUSE_NOTICE`. Блокирует ТОЛЬКО реальную отправку: колбэки `hhapply:`/`tghh:` (алерт, кнопки карточки остаются),
  `run_hh_cycle(dry_run=False)`, `apply_single`, `apply_from_tg` (гарды на входе И перед `apply_to_vacancy`; черновик
  `drafted` → `deferred` + «найдёшь в /deferred», TG-захват → `matched`). Скрининг, няня, `/hh_test`, канарейка, `list_hh_resumes`
  работают. Снимается кнопкой «▶️ Возобновить отклики» или `/hh_on` (он же снимает `hh_blocked`).

### `canary.py` (чистое) + `canary_io.py` (Playwright) — ежедневная самопроверка разметки (09.11, ROADMAP P1)
- **Зачем:** HH меняет DOM (B72 04.11: пропал тоггл письма → отклики без письма). Раз в сутки read-only открыть свои страницы и
  убедиться, что ключевые `data-qa` на месте; нет → алерт + пауза отправки, чтобы не слать брак.
- kv `hh_markup_recovered_notified` — метка паузы, о снятии которой уже сообщили (не дублировать «разметка снова в порядке»).
- **Чистое `canary.py`:** `Marker`, `MARKERS` (vacancy: `vacancy-title`/`vacancy-description`/`vacancy-response-link-top`;
  negotiations: `negotiations-item` + действия `negotiations-delete`/`open_chat`/`negotiations-decline` (как у няни); resumes:
  `a[href*='/resume/']`), `APPLICANT_MENU` (логин-признак, не вердикт разметки), `MODAL_LETTER_MARKER`, `PAGE_TITLES`;
  `PageFacts` (counts/http_status/not_found/archived/already_applied/expect_items/error) → `evaluate` → `PageVerdict(status, code,
  missing, reason)`; `CanaryReport.status` (broken > inconclusive > ok); тексты `format_broken_alert`/`format_inconclusive`/
  `format_ok`/`format_recovered`/`format_modal_alert`; `vacancy_page_flags` (архив/удалена, граница слова); расписание
  `pick_run_time` (случайный момент окна `hh.canary_hours`, по умолчанию 10–20 локально) + `should_retry`; ротация
  `run_stamp`/`runs_to_delete` (только папки `canary_YYYYmmdd-HHMM`, ручные снимки 08.11 не трогает).
- **I/O `canary_io.py`:** `run_canary(ctx, manual=False, retry=False)` — под `_guarded_page` (лок одного доступа): вакансия-кандидат
  из `db.hh_canary_candidates(limit=3)` (свежая без отклика, канонический URL `/vacancy/<id>`) → `/applicant/negotiations` →
  `/applicant/resumes`; пауза 20–60 с между страницами, 3 открытия (4 — только для подтверждения пропажи кнопки). Снимки HTML →
  `data/hh_snapshots/canary_<stamp>/`, хранится `hh.canary_keep_runs` (7) прогонов. Вердикт broken → `report_markup_broken(source=
  'canary')` ДО отпускания лока (иначе ждущий отклик проскочит). `canary_loop` — фон `hh_canary`: раз в локальные сутки (`kv.
  hh_canary_last_date` пишется ДО прогона — рестарт/крэш не даёт второго прогона), пропуск при `/stop`, «HH занят» → повтор через
  8–15 мин (не тратит повтор), прочее inconclusive → один повтор через 60–120 мин, потом одно сообщение; занят весь день → одно
  сообщение. `/hh_canary` — ручной прогон, всегда отвечает вердиктом (не двигает `hh_canary_last_date`).
- **Класс B (инварианты):** сбой загрузки/HTTP≠2xx/нет меню соискателя/`is_blocked` None/капча (`report_block`)/разлогин
  (`report_relogin`)/вакансия архивная-удалена-уже откликались/пусто в БД (`hh_has_sent`, кэш `hh_resume_ids`) → `inconclusive`,
  пауза НЕ ставится. Пропажа кнопки «Откликнуться» = broken только если подтверждена на ВТОРОЙ вакансии. Пропажа описания при
  заголовке — broken сразу.
- **Модалка (тоггл/поле письма/выбор резюме) read-only НЕ видна** — она только после клика «Откликнуться», а клик на безлетровой
  ветке сам шлёт отклик. Поэтому пассивно: `apply_to_vacancy` при открытой модалке без поля письма (тоггл нажался без исключения)
  возвращает `markup_missing='letter_field'` → runner ставит паузу `source='modal'` + `format_modal_alert`. Успешная канарейка
  такую паузу НЕ объявляет «починенной» (она модалку не видит).
### `browser.py` — `hh_page`/`launch_hh` (Playwright, персистентный `.hh_profile`; `user_data_dir=` — другой каталог профиля, для смоука #279 на копии), `is_logged_in`/`is_logged_out`.
### `login.py` — разовая интерактивная авторизация в профиль HH.

## Инварианты-грабли (сводно)
- **Запрещающие слова с отрицанием (#158, 14.11):** `hh.stop_words` (заголовок + компания, через перевод строки — разные части
  предложения) и `role_exclude` профиля (через `profile_keyword_gate`) матчатся ТОЛЬКО `core.text_match.first_forbidden`; правила
  отрицания — общие с TG: `run_hh_cycle` и `_manual_apply_profiles` (ручной отклик) берут `tg_monitor.filter.negation` (`NegationCfg`). «Без массового подбора» — не отказ.
- **Пустой профиль (`core.config.profile_is_empty`, 12.11) — блок откликов:** `apply_single`/`apply_from_tg` → `core.onboard_gate.PROFILE_REQUIRED_TEXT` (#150 К5)
  до генерации письма; `_submit_locked` — до браузера, захват (`release_claim`) возвращается в `matched`, статус не портится;
  интерактивный цикл `run_hh_cycle` не откликается, уведомление/WARN — раз за процесс (не на каждом тике). dry-run не блокируется.
- Няня распознаёт отклики по действиям карточки (`negotiations-delete`, `open_chat`, `negotiations-decline`) или точной надписи кнопки; текст описания не является признаком отклика. Статус извлекается внутри той же карточки.
- `is_blocked` возвращает `True` (блок), `False` (проверка пройдена) или `None` (ошибка проверки): неизвестное состояние останавливает текущую операцию с WARN. Текст описания вакансии не является маркером капчи; учитываются URL, DOM капчи и заголовок либо текст страницы без вакансии. DOM капчи = `CAPTCHA_SELECTORS` (HH `data-qa`/form + Яндекс SmartCaptcha: iframe `smartcaptcha`/`captcha-api.yandex`, `[class*="smart-captcha"]`), считается только видимый элемент; «я не робот» — слабый маркер (на странице вакансии — только title/h1), B76. `_goto_guarded` при `None` бросает `HHCheckUnknown` (RuntimeError): вызывающие ловят его раньше общего except — WARN «пропуск прогона» без крэш-алерта; `apply_to_vacancy` → `check_unknown` (захват `drafted` снимается, сообщение с вакансией).
- **Отклик ТОЛЬКО с непустым сопроводом + инвариант «страница = та вакансия» перед submit** (B72).
- **Смена разметки ≠ сбой загрузки/капча/разлогин** (канарейка, класс B): пауза разметки (`hh_markup_broken`) блокирует только отправку.
- **Разлогин ≠ «нет вакансий»** — отдельный статус `relogin` + алерт, не `failed`/пустой результат (B73, класс B).
- **dry_run не нажимает отправку** (HH шлёт сразу на безлетровой ветке).
- Анти-бот: человеческие задержки, один доступ к профилю (`_guarded_page` лок), nanny не чаще интервала.
- Идемпотентность: `hh_seen` + канонический ключ против регион-дублей (в т.ч. дедуп внутри батча скрининга).
- **Алерт «нет ролей HH» (#148, 14.11):** `missing_roles_alert_decision(bindings, single_roles, alerted) -> (pending, cleared)` (чистая) +
  `_alert_missing_roles(ctx)` в начале `run_hh_cycle`: по ОДНОМУ сообщению на биндинг без `professional_role` («⚠️ У профиля «…» не заданы
  роли HH — на HH он не ищется…»; single-режим без глобальных ролей — «⚠️ Роли HH не заданы — поиск на HH пропущен…», ключ `__single__`),
  пока роли не появятся; состояние — kv `hh_roles_missing_alerted` (JSON-список ключей), появились роли → ключ снимается (повторное
  удаление снова алертит), сбой отправки → WARN, не помечается.
  **Известное ограничение (принято 14.11):** ключ снимается только на следующем цикле HH — если роли добавили и снова удалили
  между циклами (например, при паузе HH), повторного алерта не будет. В мульти-режиме текст ведёт только в /panel → ⚙️ Настройки → 👔 Роли
  (`/addrole` без профиля там не работает).
- **Ручной отклик из TG-карточки (`apply_from_tg`, решение владельца «а», 14.11):** `_manual_apply_profiles(ctx, hh_text, title, tg_text)` —
  скорятся профили, прошедшие keyword-гейт по описанию HH, иначе — по тексту TG-поста; отклик НЕ блокируется (крайний случай: ни один —
  все профили).
- **Канонический ключ «компания|название» (`core/hh_dedup.py`, B69 + перевыкладка 12.11):** `hh_canonical_key` нормализует название (`_normalize_title`): снимает «полного цикла»/full-cycle, «удалённо»/remote как уточнение (в конце, в скобках, в начале через запятую/тире, в т.ч. «–»), пунктуацию (скобки с содержимым остаются, пустые выкидываются). Метки IT (IT-/ИТ-/айти-, отдельное слово, «(IT)», «в IT»/«in IT» в конце) снимаются ТОЛЬКО если после снятия в названии есть роль из `target_roles`/`adjacent_roles` профилей (#148 п.9, решение владельца «6а», 14.11; `_HR_ROLE` удалён): `hh_canonical_key(company, title, roles=())`, роли — `dedup_roles(profiles)` (target_roles + `effective_scoring(p).adjacent_roles`, без дублей), считаются раз за `run_hh_cycle`; роль матчится целым словом/фразой, без учёта регистра, IT-метки снимаются и в самой роли. «IT-директор» ≠ «Директор», если «Директор» не роль профиля; словоформы больше не ловятся («IT персонала» ≠ «персонала»). **Грейд-слова (senior/junior/lead/старший/младший/ведущий…) — значимые** (решение владельца 12.11, вариант 1, «1а»). Перевыкладка «IT-рекрутер» → «Рекрутер» (Доксинбокс, 03.11 → 12.11) в окне `dedup_region_days` (14 дн) скрывается молча. `DB.hh_canonical_seen` — точный поиск по ключу. ⚠️ Совместимости со старыми ключами нет (решение «2в», 12.11): в течение 14 дн после обновления перевыкладка вакансии, показанной ДО обновления, может прийти один раз (старый ключ хранится без нормализации). Тесты — `tests/test_hh_dedup.py`.

## Связи
- **Зовёт:** Playwright (`browser`), `core/text_gen` (analyze/cover + letter_guard), `core/scoring`
  (выбор профиля + резюме), `core/notify` (confirm/choose), `core/db` (статусы/лимиты/дедуп), `core/config`.
- **Кто зовёт:** `main.PARTS`; `core/diagnostics`/`settings_menu` (команды/`/screen`); фоновый `_screen_loop`;
  `part_onboard` (`list_hh_resumes` + `report_block`/`report_relogin` — привязка HH-резюме из меню профилей, 07.11);
  TG-карточка `part_tg_monitor` (кнопка `tghh:` → `apply_from_tg`, 08.11). `apply_from_tg` читает `db.get_tg_vacancy` (текст поста для 11c).

## Скоринг v2 в тени (11.11, кусок В)
- `_shadow_v2(ctx, vac_id, text, scores, best_key)` — считает v2 победителя (`with_v2`) и дописывает в
  `hh_applications.match_scores` через `hh_update_pre_send`; возвращает оценки с v2, только если запись удалась (статус уже
  сменился → WARN, исходные оценки). Не бросает.
- **v2 считается в момент ОТПРАВКИ карточки, не при сборе батча** (правка по ревью 11.11): `_ensure_v2(ctx, vac_id, text)` —
  в интерактивном цикле `run_hh_cycle` прямо перед `_format_card` (после проверок стопа/квоты/регион-дубля), в
  `_send_screen_results` — после проверок статуса/доставки/регион-дубля (текст вакансии едет 6-м элементом кортежа
  `matched_cards`; старые 5-элементные кортежи допустимы — тогда v2 не считается). Отсеянный дубль или выход по стопу/квоте
  LLM не тратят. **Идемпотентно:** у победителя уже есть v2 (в т.ч. восстановленная карточка) → вызова нет; нет текста
  (восстановленная без v2) → пропуск. После досчёта в `_send_screen_results` строка перечитывается и статус перепроверяется
  — см. ниже про лок.
- `apply_from_tg`: вызов ПОСЛЕ блока `try/except` оценки v1 (сбой v2 не должен выглядеть как сбой v1); карточка
  «🟦 …» получает кнопку разбивки через `reply_markup`.
- Карточка: строка «🧪 v2: N%» приходит из `match_lines(..., show_v2=True)` — `_format_card` и карточка `apply_from_tg`; отложенная `_deferred_card` строку НЕ показывает (у неё нет кнопки разбивки).
  Кнопка «🧪 разбивка v2» (`v2b:hh:<vacancy_id>`): фоновая карточка — второй ряд `_apply_kb(vac_id, scores)`;
  интерактивный диалог — `extra_rows` у `triage` на шаге DECIDE (`_v2_row_for(ctx, vac_id)` читает строку из БД).
- `recommendation_data` (`info`) ключ `v2` не получает; порог, сортировка свежесть×мэтч и выбор резюме — по v1.

- **v2 в `_send_screen_results` считается ДО лока доставки (правка 11.11):** `_screen_card_pending(ctx, v, cfg)` — дешёвая
  проверка без записей (строка `matched`, не доставлена, не регион-дубль), затем `_ensure_v2` вне `_HH_CARD_LOCK`
  (= общий `delivery_lock`), и только потом лок с прежними полными проверками — они же перепроверка после LLM-вызова
  (статус сменился за время вызова → карточка не шлётся). Пока v2 висит, другие карточки TG/HH доставляются.
- Кнопка «🧪 разбивка v2» в интерактивном диалоге остаётся на сообщении и после выбора варианта (`Notifier._mark` убирает
  только кнопки выбора).
- **Известное ограничение (не чинится):** восстановленная после рестарта карточка (анализ взят из `recommendation_data`,
  текста вакансии нет) без сохранённого v2 его не получает — страницу HH ради v2 не открываем. Со сохранённым v2 — берёт его.


Метка письма — `letter_variant(style_gate.voice_of(ctx))` (с 18.11 всегда `builder`, #262), проверка `_guard_cover(ctx, cover, salary, text)` без тона (#195).

**Правило 4б (К7г, 15.11):** `run_apply_dialog` в состоянии COVER без манеры (`style_gate.style_missing(ctx)`; тон с #195 удалён) зовёт `core.style_gate.ask` (раз на профиль за диалог): «Настроить манеру» / «Не сейчас» → исход `ApplyDialogOutcome('style')` (цикл и `apply_single` — без смены статуса, `apply_from_tg` возвращает занятую вакансию в `matched`, `run_hh_cycle` в конце прогона снимает отметку доставки — карточка вернётся в следующем цикле); «Всё равно откликнуться» → письмо нейтральное (`letter_variant='neutral'`). См. [voice](voice.md).

**Письмо-конструктор (#262, 18.11):** состояние COVER зовёт `ctx.textgen.cover_letter_draft(text, profile, title=, cfg=, cv_texts=)` (CV профиля — `_cv_texts(ctx, key)` = `letter_cv.cv_texts` по `effective_cv_path`; язык письма выбирается по тексту CV). Метка варианта теперь всегда `builder`. `low_facts` (ни одной принятой строки CV) → в шапку карточки подтверждения `LOW_FACTS_WARNING` («Мало фактов для письма…»); отправка — только по кнопке человека, как всегда (отдельного HH-автопилота отправки нет). Параметра `salary=` у генерации больше нет; `_guard_cover` по-прежнему получает з/п вакансии для LetterGuard.
