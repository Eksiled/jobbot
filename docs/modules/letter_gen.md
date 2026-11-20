# core/letter_gen.py — вызовы нейросети письма-конструктора (#262)

## Назначение
Тонкая I/O-обёртка вокруг чистого `core/letter_build.py`: четыре вызова нейросети (выбор строк CV, перефраз одной строки, судья смысла, название роли из поста TG) и сборка через `build_letter`. Что сказать решает код, нейросеть только выбирает и перефразирует.

## Методы
- `generate(*, call, cfg, name, headline, cv_texts, vacancy_text, title, russian, manner, today, rng, mask, leaks, extras=, recruiter_name=, title_from_post=, strip_names=, finalize=, length=, voice=, match_score=) -> LetterResult` — полный путь письма. `call(prompt, max_tokens, temperature) -> str`. `mask`/`leaks` ОБЯЗАТЕЛЬНЫ: без них правило «названий компаний в письме нет» молча отключилось бы. Число доказательств = `min(evidence_count(basis), evidence_cap(length))`, где `basis` = `match_score` (общий мэтч бота 0..100 из карточки, #264, решение 1а), если передан, иначе оценка конструктора при выборе строк; в `report`: `count_score`, `count_score_source` (`match`/`builder`); наборы приветствий/завершений — `letter_phrases.apply_sets(cfg, voice)`.
- `select_prompt` / `parse_select` -> `Selection(numbers, score, adjacent, groups, duties, no_duties)` (#265, один вызов): нейросеть выделяет 3–5 главных обязанностей вакансии по важности и привязывает к каждой номера строк CV (`duties: [{duty, lines}]`), плюс `score`, `adjacent`, `groups`; порядок и отбор делает код (`lb.rank_evidence(duties=)`), обязанности — в `report["duties"]` (+ `named` = ответ нейросети, `selected` = очередь после порядка, `queue` = маскированный текст); оборванный JSON — разбор по частям + WARN. Старый ответ (плоский `lines`) разбирается без привязки; непонятный ответ → пусто (сила 0, «мало фактов»). #269: обязанности только из текста вакансии (промпт запрещает брать их из резюме); в вакансии их нет — `no_duties` (флаг модели или пустые обязанности): `duties` отбрасываются, строки по названию роли без привязки, в `report["no_duties"]`.
- #277 просьбы вакансии: `generate` берёт `lb.ask_candidates` по всему тексту вакансии и передаёт в `select_prompt(asks=)` (тот же вызов, без лишних); ответ `asks: [{ask, request, experience, lines}]` → `Selection.asks` (номер числом или строкой в диапазоне, флаги true/false или строкой; дубль номера — не проверено) + `asks_ok`; строки-ответы — отдельной очередью `build_letter(answers=)` (одно место, 8а). `report["asks"]` ({text, request, experience, lines, answered}), `report["unanswered"]` — ЛЮБЫЕ прямые просьбы (request) без принятого абзаца-ответа, в т.ч. зарплата/портфолио (10б; ответ не выдумывается, 6а); просьба, которую нейросеть пропустила или вернула битой, CV пуст — WARN + `report["asks_unchecked"]` (R2). `LetterDraft/OutreachDraft.unanswered`/`unchecked` → `text_gen.unanswered_warnings`/`unchecked_warnings` строками в «⚠️ Проверь письмо» (HH, ручные карточки TG). Автопилот TG (11б): неотвеченная или непроверенная просьба → не шлёт, `needs_manual` + сообщение владельцу; тень — вердикт block «просьба вакансии без ответа». `report["duties"][i]["specialty"]` — обязанность поднята по специализации (`lb.specialty_first`, заголовок без названий компаний).
- #277 решение 2а: `LetterDraft/OutreachDraft.intro` (представление конструктора) уходит в `detect_flags(allowed_phrases)` в HH `_guard_cover` и TG `_draft_warnings`: свой «Меня зовут…» не даёт `template_open`; тот же зачин от нейросети или после правки человека — даёт (маскируется только точная фраза).
- `paraphrase_prompt` — один факт → 1–2 фразы в манере; запреты: цифры, тире, «Ещё»; перечни сохраняются целиком (#277, 9в; `check_paragraph` допускает перечень строки CV +1 — вводная часть). `whole=(фраз, элементов)` (#270): при ОДНОМ факте от слабого мэтча (`want==1` и потолок манеры >1; короткая манера «1 фраза» — выбор человека, режим не включается) промпт просит строку CV целиком, до `single_max_sentences` фраз, перечень не сокращать до 2–3; `generate` передаёт `single` в `build_letter`, `report["single"]`.
- `judge_prompt` + `make_judge(call, max_tokens)` — судья смысла (новый факт / завышение / подмена, `is_discrepancy`); сбой вызова → `None` (абзац выбрасывается: сбой ≠ «чисто»).
- `title_prompt` / `extract_title` — название роли из поста TG; принимается только то, что проходит `lb.verified_title` (слова из поста).
- `LetterResult(text, evidence, weak_cv, report)`; `low_facts` = `evidence == 0`.

## Инварианты
- `RuntimeError` вызова нейросети поднимается наверх (фолбэк в `TextGen`); судья его не превращает в «чисто».
- Нет CV на языке письма → `weak_cv=True` + WARN; нет CV вообще → письмо без доказательств.
- Названия работодателей не попадают ни в выбор строк, ни в перефраз, ни к судье (`mask`).

## Связи
`core/text_gen.py` (`_letter`) → `generate` → `core/letter_build.py` (домен), `core/letter_phrases.py` (наборы установки), `core/config.LettersBuilderCfg`. CV подаёт `core/letter_cv.py`.

## Таблицы
Нет.
