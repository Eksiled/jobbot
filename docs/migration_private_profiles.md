# Миграция: личные профили → вне git (12.11.2026)

Ветка `claude/private-profiles-5de08c` удаляет из git `config/profile.yaml`, `profile.project.yaml`,
`profile.senior_ta.yaml`, `profile.pm_hrtech.yaml` и кладёт обезличенный `config/profile.example.yaml`.
**При вливании в `dev` git УДАЛИТ эти четыре файла из основного чекаута.** Поэтому шаги 1–3 — СТРОГО ДО мержа.
Историю git не переписываем (в старых коммитах профили остаются — решение владельца).

Новая раскладка:
- реальные профили — `config/profile.<key>.local.yaml` (gitignored: `*.local.yaml` + `config/profile*.yaml`);
- single-mode оператора — по-прежнему ровно `config/profile.local.yaml` (имена `profile.<key>.local.yaml` с ним
  не пересекаются: ключ `local` запрещён);
- базовый `config/config.yaml` — `resumes: []`; биндинги владельца живут в `data/overrides.yaml` (как и сейчас).

## Шаги в основном чекауте `C:\Users\1\Desktop\jobbot` (бот может работать)

0. Проверить, что профили в чекауте без локальных правок (иначе мерж откажется):
   `git status --short config/` → пусто.
1. Бэкап (gitignored папка):
   ```powershell
   New-Item -ItemType Directory -Force data\backups\profiles_2026-11-12 | Out-Null
   Copy-Item config\profile*.yaml data\backups\profiles_2026-11-12\
   ```
2. Копии под новые имена (по ключам из `data/overrides.yaml`):
   ```powershell
   Copy-Item config\profile.yaml           config\profile.lead.local.yaml
   Copy-Item config\profile.pm_hrtech.yaml config\profile.pm_hrtech.local.yaml
   Copy-Item config\profile.senior_ta.yaml config\profile.senior_ta.local.yaml
   Copy-Item config\profile.project.yaml   config\profile.project.local.yaml   # в overrides не используется; копия на всякий случай
   ```
3. `data/overrides.yaml`, секция `resumes` — поправить ТОЛЬКО поле `profile:` у трёх биндингов (остальное не трогать):
   - `key: lead` → `profile: config/profile.lead.local.yaml` (было `config/profile.yaml`)
   - `key: pm_hrtech` → `profile: config/profile.pm_hrtech.local.yaml`
   - `key: senior_ta` → `profile: config/profile.senior_ta.local.yaml`

   Бот перечитывает `overrides.yaml` при записи из меню (`set_override` читает файл заново) — правка не затрётся.
4. Проверка путей ДО мержа (старый код, новые пути — должно грузиться; приёмка — шаг 6 на новом коде):
   ```powershell
   .\.venv\Scripts\python.exe -c "from core.config import load_app; a=load_app(); print(sorted(a.profiles), bool(a.profile.name))"
   ```
   Ожидаем `['lead', 'pm_hrtech', 'senior_ta'] True`.
5. Мерж ветки в `dev` (обычный гейт: pytest + ruff + drift на объединённом дереве). Git удалит 4 трекаемых профиля,
   `.local`-копии (ignored) не тронет. Проверить: `git status --short --ignored config/` — четыре `!! …local.yaml`.
6. **Приёмка:** повторить проверку шага 4 на новом коде. Ожидаем тот же вывод и НИ ОДНОГО WARN в выводе
   (ни «Профиль кандидата не найден», ни «legacy»-предупреждения про `config/profile.yaml`).
7. Рестарт бота — по команде владельца (`stop_bot.bat` → `start_bot.bat`). **Между мержем и рестартом не
   добавлять/править/удалять профили из меню**: старый процесс держит в памяти старые пути, hot-reload упадёт
   (WARN, словарь не подменится — данные не теряются, но правка не активируется).

Заметка: после миграции удаление биндинга `lead` из меню уносит `config/profile.lead.local.yaml` в `data/archive/`
(раньше основной `profile.yaml` не архивировался).

## Откат
`Copy-Item data\backups\profiles_2026-11-12\* config\` + вернуть `profile:` в `overrides.yaml` + откатить мерж.

## Новый оператор
`resumes: []` (уже в базе) + свой `config/profile.local.yaml` (через `/onboard` или копией `profile.example.yaml`).
Нет ни одного профиля → бот стартует с WARN и пустым профилем, чтобы `/onboard` мог его создать; на пример-профиль
и тем более на чужой профиль загрузка не падает.
