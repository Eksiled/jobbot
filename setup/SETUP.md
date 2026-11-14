# Установка и запуск бота (для второго оператора)

> **Второй разработчик / его AI-агент:** порядок шагов, безопасный конфиг первого старта, секреты, проверки CI и цикл задачи —
> в [`setup/PARTNER_START.md`](PARTNER_START.md) (читать первым). Этот файл — справочник команд, на который он ссылается.

Бот локальный: крутится на ТВОЁМ компьютере, читает твои Telegram-ленты и HH под твоим аккаунтом, шлёт
черновики откликов тебе в Telegram-бота на подтверждение. Движок **profile-driven** — он ищет ровно под твою
специальность (профиль задаётся резюме, см. §6), поэтому код трогать для настройки НЕ нужно.

Все твои данные (`.env`, `config/profile.local.yaml` / `config/profile.<key>.local.yaml`, `config/config.local.yaml`, `*.session`, БД, `.hh_profile`) живут только
у тебя и **в git не уходят** (gitignore). Код тянешь из общей ветки `dev`.

---

## 0. Что понадобится (разово)
- **Python 3.11+** (лучше 3.12) — `python -V`.
- **Google Chrome** (системный) — бот ходит на HH через реальный Chrome, не Chromium.
- **git**.
- **Telegram:** твой аккаунт (для чтения каналов) + отдельный **бот** (создать у [@BotFather](https://t.me/BotFather),
  получить токен) + твой user-id (узнать у [@userinfobot](https://t.me/userinfobot)).
- **LLM-ключ:** DeepSeek ([platform.deepseek.com](https://platform.deepseek.com)) — основной, дешёвый. (Либо общий
  ключ, если договоришься с владельцем.)
- **Доступ к репе:** владелец добавляет тебя коллаборатором в приватную `github.com/Eksiled/jobbot`
  (GitHub → repo → Settings → Collaborators).
- Своё резюме (CV) файлом `.docx`/`.pdf`/`.txt`.

## 1. Клонирование
```bash
git clone https://github.com/Eksiled/jobbot.git
cd jobbot
git checkout dev          # рабочая ветка
```

## 2. Окружение и зависимости (PowerShell)
```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -r requirements.lock
python -m playwright install chrome   # системный Google Chrome (channel=chrome), НЕ Chromium
```
Быстрая проверка без секретов: `python -m core.config` (прочитает конфиг) и `python -m core.db` (создаст БД).

## 3. Секреты (`.env`)
```powershell
Copy-Item .env.example .env
```
Заполни в `.env`:
- `DEEPSEEK_API_KEY` — твой ключ LLM (или общий). *(Если используешь Anthropic/Gemini — впиши их ключ и смени
  `models.provider` в `config/config.local.yaml`, см. §7.)*
- `TG_API_ID`, `TG_API_HASH` — с [my.telegram.org](https://my.telegram.org) → API development tools.
- `TG_PHONE` — необязателен: вход по QR (§4) телефон не использует.
- `TG_BOT_TOKEN` — токен твоего бота от @BotFather.
- `OWNER_TG_ID` — твой личный Telegram user-id (куда бот шлёт черновики). Тут «owner» = ТЫ, оператор этого инстанса.

## 4. Логины источников (один раз)
```bash
python -m part_tg_monitor.login   # Telethon: вход по QR (запускать в своём окне — печатает QR-токен в терминал) (откроется data/qr_login.png → Telegram → Настройки → Устройства → Подключить устройство)
python -m part_hh.login           # HH: залогинься вручную в открывшемся Chrome (сессия сохранится в .hh_profile)
```

## 5. Первый запуск
> Перед первым стартом: `Copy-Item setup\overrides.safe.yaml data\overrides.yaml` — подробности в [`setup/PARTNER_START.md` §4.1](PARTNER_START.md)
> (иначе бот стартует на HR-настройках владельца: HH-скрининг его ролей, няня, его каналы).

```bash
python main.py
```
Бот напишет тебе «🤖 Jobbot запущен». Останов — Ctrl+C. Кнопка **Menu → /panel** — всё управление кнопками.

## 6. Профиль по резюме — `/onboard` (ГЛАВНОЕ)
Движок ищет под профиль из `config/profile.local.yaml`. Проще всего сгенерировать его из CV прямо в боте:
1. В своём боте: **`/onboard`** → «пришли файл резюме».
2. Отправь боту файл CV (.docx/.pdf/.txt) **одним сообщением**.
3. Бот покажет извлечённые **целевую сферу / роли / домены / ключевые слова** + кандидатов HH-ролей.
4. Нажми **✅ Применить** → бот запишет `config/profile.local.yaml` и `config/config.local.yaml`.
5. **Перезапусти бота** (Ctrl+C → `python main.py`, или `stop_bot.bat`→`start_bot.bat`), чтобы он загрузил новый профиль.

*(Альтернатива вручную: `python -m core.onboard <путь_к_CV>` — запишет `config/*.proposed.yaml`, проверь и переименуй в
`config/profile.local.yaml` / `config/config.local.yaml`. Либо скопируй пример `config/profile.example.yaml`→`config/profile.local.yaml` и отредактируй поля
`target_sphere` / `target_roles` / `relevant_examples` / `reject_examples` / `seniority` / `target_domains` под себя.)*

## 7. Донастройка `config/config.local.yaml`
`/onboard` уже положил в `config/config.local.yaml` ключевые слова фильтра, `resumes: []` и `schedule: remote`. Доделай руками:
- **Каналы** — добавь СВОИ целевые Telegram-каналы (под свою специальность) в `tg_monitor.channels`. Это тёплый
  старт; дальше бот сам растит сеть (discovery). Твои каналы ≠ каналы владельца, бери свои.
- **HH-роль** — в боте команда **`/addrole <слово по-русски>`** (напр. `/addrole проект`, `/addrole продукт`) →
  выбери кнопкой нужную роль. (Кандидатов бот также показал в сводке `/onboard`.)
- **Регионы HH** — `/addarea <слово>` при необходимости (по умолчанию — СНГ + зарубеж/интл-remote).
- **Часовой пояс** — укажи свой: `general: {timezone: "Europe/Moscow"}` (IANA-имя) в `config/config.local.yaml`. В общей
  базе стоит `UTC`; от пояса зависят расписания (сводка, поиск, скрининг HH) и границы «дня» в статистике.
- Приоритет конфигов: `config/config.yaml` (общая база в репе) → **`config/config.local.yaml` (твой, перекрывает)** →
  `data/overrides.yaml` (твои настройки из меню бота). Списки заменяются целиком. `resumes: []` обязателен,
  иначе наследуются резюме-биндинги владельца.

## 8. Автозапуск (опц., Windows)
`start_bot.bat` / `stop_bot.bat` — обёртки над задачей Планировщика «Jobbot». Создай задачу один раз под СВОИ пути
(`pythonw.exe` + путь к `main.py`) — см. [docs/PROJECT.md §7](../docs/PROJECT.md) (там же про устойчивость к сну ОС).
Бэкап БД: задача «Jobbot DB Backup» → `scripts/backup_db.ps1` (путь определяется автоматически).

## 9. Совместная разработка (git-воркфлоу)
- Обкатка идёт на **`dev`** — она уже на GitHub. Обновить код: `git pull origin dev` (твои `.local`/`.env`/сессии
  НЕ трогаются — gitignore). Нашёл баг → в чат владельцу → фиксим на dev → `git pull` снова.
- Свою работу над кодом веди в **фиче-ветке** и пушь её на GitHub. **Вливает в `dev` владелец** после своего ревью
  (см. §10). Так `dev` остаётся рабочим для обоих.
- `master` — стабильный бэкап/релиз, промоутится из `dev` ПОСЛЕ обкатки (не место тестирования); промоушен делает владелец.

## 10. Второй разработчик (соразработка кода)
Если ты не только запускаешь бота, но и пишешь код вместе с владельцем:
- **Где что лежит:**
  - решения и договорённости проекта (почему сделано так, а не иначе) — [`docs/DECISIONS.md`](../docs/DECISIONS.md);
  - правила агентов второго разработчика — `setup/PARTNER_RULES.md` (`AGENTS.md`/`CLAUDE.md` — правила агентов владельца, не твои);
  - карта системы — `docs/MAP.md`; устройство модулей — `docs/modules/<module>.md`, обзор — `docs/PROJECT.md`, реестр багов — `docs/BUGS.md`.
- **Первое сообщение агенту** (любому) — [`setup/FIRST_MESSAGE.md`](FIRST_MESSAGE.md).
- **Роли и инструменты:** любой агент в ролях «пульт / кодер / ревьюер» — см. [`setup/PARTNER_START.md` §1](PARTNER_START.md);
  инженерные правила — [`setup/PARTNER_RULES.md`](PARTNER_RULES.md) (`QWEN.md` — только указатель). Архитектура, карта системы,
  финальное ревью и вливание в `dev` — у владельца. Перед крупной фичей или архитектурной развилкой согласуй её с владельцем.
- **Цикл задачи** — [`setup/PARTNER_START.md` §7](PARTNER_START.md). В `dev` и `master` сам не вливай.
- **Проверки перед коммитом** (все зелёные):
  ```powershell
  .\.venv\Scripts\python.exe -m pip install ruff==0.17.3   # разово, версия как в CI
  .\.venv\Scripts\python.exe -m pytest -q
  .\.venv\Scripts\python.exe -m ruff check -q .
  .\.venv\Scripts\python.exe scripts/check_docs_drift.py
  .\.venv\Scripts\python.exe scripts/check_mandates_sync.py
  ```
- **Ключ DeepSeek для бота** (в `.env`). Владелец передаёт его лично, вне git. Вписывай только в свой `.env`, не в код, доки, логи или
  сообщения коммитов.
- **Каталог каналов от владельца** (нужен `/channels`; в git его нет — файл `catalog.json` владелец передаёт лично). Сначала
  проверка без записи, потом загрузка; существующие каналы не перезаписываются, повторный запуск безопасен:
  файл держать ВНЕ папки проекта (в корне его git не игнорирует): `.\.venv\Scripts\python.exe scripts/catalog_import.py $HOME\Downloads\catalog.json --dry-run`, затем то же без `--dry-run`.
  Файл несёт метки каналов (что это / для чего / живой ли / направление) и образцы постов; повторный импорт свежего файла дописывает
  их в уже загруженный каталог только там, где пусто, ничего не перезаписывая.
- `CHANGES.log` и карту системы при вливании ведёт владелец; в своей ветке опиши изменения в сообщении коммита.

## Что приватно (в git НЕ идёт)
`.env`, `config/profile.local.yaml`, `config/profile.<key>.local.yaml`, `config/config.local.yaml`, `config/*.proposed.yaml`, `*.session`,
`data/*.sqlite`, `.hh_profile`. Не переноси чужие сессии/логины — у каждого свои (первый логин на своей машине).

## Траблшутинг
- Шквал `Cannot connect` / `Sleep for N` в логе = безобидная потеря инета, не баг.
- «новых вакансий — 0» на прогоне HH = в этом окне не было НОВЫХ постингов (уже виденные не дублируются) — норма.
- Профиль не подхватился после `/onboard` → перезапусти бота (конфиг грузится на старте).
- В логе WARN «Профиль кандидата не найден» → профиля ещё нет: сделай `/onboard` (§6) или скопируй `config/profile.example.yaml`.
  Реальные профили в git не коммитятся (`.gitignore` пропускает только `profile.example.yaml`).
- HH открывается не тем браузером → `python -m playwright install chrome` + убедись, что Google Chrome установлен.
- `TG_API_ID = 0` (или другой ключ «пустой»), хотя в `.env` значение верное и `dotenv_values` читает его правильно → в Windows задана
  ПЕРЕМЕННАЯ ОКРУЖЕНИЯ с тем же именем: pydantic-settings ставит переменные окружения ВЫШЕ `.env`. Проверка (делает человек сам, значение агенту не показывать): `echo $env:TG_API_ID`;
  убрать на сессию — `Remove-Item Env:TG_API_ID`, насовсем — «Изменение переменных среды» (пользователь и система), потом новое окно
  терминала. Проверить заодно `TG_API_HASH`, `OWNER_TG_ID`, `TG_BOT_TOKEN`, `DEEPSEEK_API_KEY`. Валидатор `_empty_to_zero` ни при чём
  (в 0 превращает только пустое значение) — не править. (Сетап партнёра 12.11.)
- `playwright … EPERM: operation not permitted, mkdtemp …\Temp\playwright-artifacts-…` (HH-логин или HH в боте). Две известные причины:
  1. **Метка целостности Low на папке проекта** (найдено у партнёра 12.11 — основная причина): процессы из такой папки работают
     с пониженными правами и не пишут в обычный `Temp` (Windows запускает `python.exe` с меткой Low на пониженном уровне, кто бы его ни
     запускал). Источник метки у партнёра не установлен; найти: `whoami /groups | findstr /i "Mandatory"` в своём терминале и в терминале
     агента (норма — Medium; Low у агента = файлы, созданные им, получают Low), `icacls` на родительских папках. Проверка (делает человек):
     `icacls .` в корне проекта → в выводе `Mandatory Label\Low Mandatory Level`. Снять — человек сам, это настройка безопасности
     Windows: `icacls . /setintegritylevel (OI)(CI)M /T` (рекурсивно ставит Medium = обычный уровень), потом новое окно терминала.
  2. Кириллица в имени пользователя (`C:\Users\Олег` → короткое `XXXX~1`): обход — `TEMP`/`TMP` на латинскую папку:
     `mkdir C:\pwtemp -Force; $env:TEMP="C:\pwtemp"; $env:TMP="C:\pwtemp"` в том же окне (насовсем — переменные пользователя). (B92.)
- `part_hh.login` запущен агентом в фоне → «Не вижу явных признаков входа»: скрипт ждёт Enter, у фона нет клавиатуры — запускать
  самому в своём окне.
- Два процесса `pythonw.exe main.py` — это НОРМА (venv-редиректор), не два бота.
