# Jobbot — локальный бот-ассистент для поиска работы

Локальный бот (запускается на твоём компьютере): мониторинг Telegram-каналов,
автоотклик на HH по подтверждению, аутрич рекрутерам, LinkedIn. Принцип по
умолчанию — **human-in-the-loop**: перед любой отправкой наружу бот показывает
черновик в Telegram и ждёт твоего подтверждения кнопкой.

> 📖 **Вся документация — в [docs/PROJECT.md](docs/PROJECT.md)**
> (архитектура, модули, команды, конфиг, эксплуатация, версии, бэклог).
> Живой список задач — [ROADMAP.md](ROADMAP.md), история изменений — [CHANGELOG.md](CHANGELOG.md).
> Этот файл — только быстрый старт.
>
> 🧭 **Второй разработчик / оператор (и его AI-агент, любой):** всё про развёртывание — в папке [`setup/`](setup/README.md),
> начинать с [`setup/PARTNER_START.md`](setup/PARTNER_START.md).

## Требования
- **Python 3.11+** (`py -V` или `python -V`)
- Windows / macOS / Linux

## Установка

```bash
# 1. Виртуальное окружение (из папки jobbot/)
py -m venv .venv
.\.venv\Scripts\Activate.ps1        # PowerShell. Bash: source .venv/bin/activate

# 2. Зависимости
pip install -r requirements.lock

# 3. Браузер для Части 2 (HH): бот использует СИСТЕМНЫЙ Google Chrome (channel=chrome),
#    НЕ bundled-Chromium. Установите Google Chrome, либо скачайте его через Playwright:
python -m playwright install chrome
#    (Chromium нужен только для CI.)

# 4. Секреты
copy .env.example .env               # PowerShell: Copy-Item .env.example .env
#   затем заполни .env (ключи LLM, Telegram api_id/hash, токен бота, твой id)

# 5. Параметры и профиль (в каталоге config/)
#   отредактируй config/config.yaml (каналы, параметры поиска, лимиты)
#   профиль: в боте /onboard -> CV файлом -> анкета -> config/profile.<key>.local.yaml + привязка resumes (без перезапуска)
#   (вручную: скопируй config/profile.example.yaml -> config/profile.<key>.local.yaml и добавь привязку в resumes;
#    реальные профили gitignored; одиночный config/profile.local.yaml бот больше не создаёт)
```

## Проверка без секретов

```bash
python -m core.config      # прочитает config/config.yaml и профиль (profile.local.yaml / resumes)
python -m core.db          # создаст data/db.sqlite и покажет таблицы
```

## Логин источников (один раз)

```bash
python -m part_tg_monitor.login   # Telethon: вход по QR (data/qr_login.png → Telegram: Настройки → Устройства → Подключить устройство)
python -m part_hh.login           # HH: залогинься в открывшемся браузере (.hh_profile)
```

## Запуск

```bash
python main.py             # нужен заполненный .env; останов — Ctrl+C
```

Автозапуск и устойчивость к сну ОС — см. [docs/PROJECT.md §7](docs/PROJECT.md#7-эксплуатация-запуск-автозапуск-сон-ос).

## Ключи и где их взять
| Переменная | Где взять |
|---|---|
| `DEEPSEEK_API_KEY` | platform.deepseek.com (основной LLM) |
| `TG_API_ID`, `TG_API_HASH` | my.telegram.org → API development tools |
| `TG_BOT_TOKEN` | @BotFather |
| `OWNER_TG_ID` | @userinfobot (твой личный id) |

## Команды бота
Единая точка входа — кнопка **Menu** → `/panel` (всё кнопками).
Полный список команд — [docs/PROJECT.md §4](docs/PROJECT.md#4-команды-и-панель-бота).
