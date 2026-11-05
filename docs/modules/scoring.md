# core/scoring.py — мультипрофильный выбор по оценкам вакансии

## Назначение
Чистая логика выбора профиля-победителя по сохранённым оценкам вакансии (`match_scores` JSON) и
подготовки вариантов для пикера (`choose`). Связывает профиль ↔ HH-резюме. Без сети/БД (берёт данные
из переданного `ctx`/`vacancy`-строки).

## Публичные функции
- `score_profiles(score_fn, text, profiles) -> ProfileScores` — прогоняет `score_fn(text, profile)`
  по всем профилям, возвращает `scores`/`best_key`/`best_score`/`best_reason`. При равенстве — первый
  по порядку. Пустые `profiles` → `ValueError` (нечего скорить — не молчать).
- `best_key_from_scores(scores) -> str|None` — ключ с макс. `score`. **Только `type(score) is int`**
  участвует (не `bool`, не `float`, не строки) — битые/частичные оценки не влияют на выбор.
- `profile_for_vacancy(ctx, vacancy, tag) -> Profile` — профиль-победитель по `match_scores`;
  дефолт при отсутствии/битом JSON (WARN в лог, не падаем).
- `profile_choices_for_vacancy(ctx, vacancy, tag) -> (options, best_key)` — варианты для пикера.
  **ГЕЙТ по `ctx.app.profiles` (НЕ `cfg.resumes`!)** — иначе в режиме `profile.local` письмо локального
  профиля ушло бы с чужим резюме (High-находка ревью 6a.3). Пустые `profiles`/нет пересечения
  биндингов → `([], None)` (пикер не показывается). Сортировка: сначала со скором (убыв.), потом без.
- `resume_binding_for_key(ctx, key) -> (hh_id, hh_title)` — HH-резюме под выбранный профиль; нет
  соответствия при непустых `resumes` → WARN.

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
