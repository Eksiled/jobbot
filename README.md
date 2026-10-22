# Jobbot — локальный бот-ассистент для поиска работы

Локальный бот (запускается на твоём компьютере) для поиска работы:
мониторинг Telegram-каналов, автоотклик на HH, аутрич рекрутерам, LinkedIn.
Принцип по умолчанию — **human-in-the-loop**: перед любой отправкой наружу
бот показывает черновик в Telegram и ждёт твоего подтверждения кнопкой.

> Статус: **каркас готов**, части подключаются по очереди
> (см. [Порядок разработки](#порядок-разработки)).

## Что уже есть (каркас)
- `core/config.py` — загрузка и валидация `config.yaml`, `profile.yaml`, `.env`
- `core/db.py` — SQLite-схема: вакансии, отклики, журнал действий, кэш LLM
- `core/text_gen.py` — генерация сопроводительных/аутрича + фильтр релевантности (Claude)
- `core/notify.py` — уведомления владельцу и подтверждение черновика кнопками
- `main.py` — планировщик (APScheduler) + поллинг бота; части пока заглушки

## Требования
- **Python 3.11+** (проверь: `py -V` или `python -V`)
- Windows / macOS / Linux

## Установка

```bash
# 1. Виртуальное окружение (из папки jobbot/)
py -m venv .venv
.\.venv\Scripts\Activate.ps1        # PowerShell. Bash: source .venv/bin/activate

# 2. Зависимости
pip install -r requirements.txt

# 3. Браузеры для Playwright (нужны для Части 2 и 4)
python -m playwright install chromium

# 4. Секреты
copy .env.example .env               # PowerShell: Copy-Item .env.example .env
#   затем заполни .env (ключ Anthropic, Telegram api_id/hash, токен бота, твой id)

# 5. Параметры и профиль
#   отредактируй config.yaml (каналы, параметры поиска, лимиты)
#   заполни profile.yaml (CV-факты, метрики, домены, контакты)
```

## Проверка каркаса (без секретов)

```bash
python -m core.config      # прочитает config.yaml и profile.yaml
python -m core.db          # создаст data/db.sqlite и покажет таблицы
```

## Запуск

```bash
python main.py             # нужен заполненный .env; останов — Ctrl+C
```

## Ключи и где их взять
| Переменная | Где взять |
|---|---|
| `ANTHROPIC_API_KEY` | console.anthropic.com |
| `TG_API_ID`, `TG_API_HASH` | my.telegram.org -> API development tools |
| `TG_BOT_TOKEN` | @BotFather |
| `OWNER_TG_ID` | @userinfobot (твой личный id) |

## Структура
```
jobbot/
├── config.yaml            # параметры поиска, лимиты, каналы
├── profile.yaml           # CV-факты, метрики, стиль
├── .env                   # секреты (не в git)
├── requirements.txt
├── core/
│   ├── config.py          # конфиги + валидация
│   ├── db.py              # SQLite
│   ├── text_gen.py        # генерация через Claude
│   ├── notify.py          # уведомления + подтверждение
│   ├── context.py         # общий контекст для частей
│   └── logging_setup.py
├── part_tg_monitor/       # Часть 1 — TG-мониторинг
├── part_hh/               # Часть 2 — HH (Playwright)
├── part_tg_outreach/      # Часть 3 — TG-аутрич
├── part_linkedin/         # Часть 4 — LinkedIn
├── data/                  # db.sqlite, логи, скриншоты
└── main.py
```

## Часть 1 — TG-мониторинг: запуск
1. В `.env` заполни `TG_API_ID` и `TG_API_HASH` (my.telegram.org → API development tools).
2. Один раз авторизуй Telethon (введёшь код из Telegram):
   ```bash
   python -m part_tg_monitor.login
   ```
3. В `config.yaml` → `tg_monitor.channels` укажи каналы, на которые подписан аккаунт.
   `digest_chat` по умолчанию `"me"` — релевантное летит в твои «Избранные».
4. (Опционально) заполни `ANTHROPIC_API_KEY` — включится точный LLM-фильтр.
   Без него прошедшие по ключевым словам помечаются `maybe` и всё равно пересылаются.
5. Запусти `python main.py` — бот начнёт слушать каналы.

## Порядок разработки
1. ✅ **Каркас** — БД, text_gen, уведомления, конфиги
2. ✅ **Часть 1** — TG-мониторинг (нулевой риск)
3. ⬜ **Часть 2** — HH (режим Б, с подтверждением)
4. ⬜ **Часть 3** — TG-аутрич (жёсткие лимиты)
5. ⬜ **Часть 4** — LinkedIn (прокси, минимальные объёмы)

## Риски (из ТЗ)
- HH (режим Б) и LinkedIn — риск бана; снижаем лимитами, задержками, прокси (LI).
- TG-аутрич — риск флуд-бана при превышении лимитов.
- Капчи/антибот — бот **останавливается и зовёт тебя**, не пытается пробить.
