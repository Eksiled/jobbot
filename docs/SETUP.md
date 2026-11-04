# Настройка на своём компьютере

1. Клонируйте репозиторий и перейдите в его каталог.
2. Скопируйте `.env.example` в `.env` и заполните свои данные: ключ LLM-провайдера (`DEEPSEEK_API_KEY` — DeepSeek основной по умолчанию; либо `ANTHROPIC_API_KEY`/`GEMINI_API_KEY`, если выбран их провайдер в `config.yaml` → `models.provider`), `TG_API_ID`, `TG_API_HASH`, `TG_PHONE`, `TG_BOT_TOKEN` и `OWNER_TG_ID`.
3. Скопируйте `profile.yaml` в `profile.local.yaml` и полностью замените данные на свои: CV, `target_roles`, `domains` и контакты.
4. Скопируйте `config.yaml` в `config.local.yaml` и настройте каналы, ключевые слова фильтра, HH `professional_role`/`area` и домены. Если присутствует `profile.local.yaml` — он АВТОРИТЕТЕН: используется как единственный профиль и перекрывает `resumes`-биндинги из `config.yaml` (т.е. бот не будет молча работать на профиле владельца). Рекомендуется всё же задать `resumes: []` в `config.local.yaml` — чтобы заодно убрать HH-привязки резюме владельца (`hh_title`/`hh_id`). Можно оставить в локальном конфиге только изменяемые поля: остальные наследуются из `config.yaml` и значений по умолчанию. Списки заменяются целиком. Приоритет: `config.yaml` → `config.local.yaml` → `data/overrides.yaml` (настройки меню бота). Скопированный целиком конфиг закрепляет все его значения локально.
5. Установите Python 3.12, создайте окружение и зависимости (PowerShell):

   ```powershell
   python -m venv .venv
   .\.venv\Scripts\Activate.ps1
   pip install -r requirements.lock
   python -m playwright install chrome   # бот использует системный Google Chrome (channel=chrome), НЕ Chromium
   ```

6. Создайте свою Telegram-сессию: `python -m part_tg_monitor.login` и войдите через QR. Для HH запустите `python -m part_hh.login` и войдите в своём браузерном профиле.
7. Запустите `python main.py`.

`.env`, локальные `profile.local.yaml`, `config.local.yaml`, `profile.project.local.yaml`, файлы `*.session`, `data/*.sqlite` и `.hh_profile` хранятся отдельно у каждого оператора и исключены из git. Не переносите чужие сессии или логины.

**Автозапуск (опц., Windows).** `start_bot.bat` / `stop_bot.bat` в репе — это обёртки `schtasks` над задачей Планировщика «Jobbot». Саму задачу нужно создать один раз под СВОИ пути (`pythonw.exe` + путь к `main.py`) — см. [docs/PROJECT.md §7](PROJECT.md). Там же — устойчивость к сну ОС. Бэкап БД: задача «Jobbot DB Backup» → `scripts/backup_db.ps1` (путь к проекту определяется автоматически, хардкода нет).

Двухгейтовый фильтр и промпты скоринга пока ориентированы на HR/рекрутинг (см. `core/text_gen.py`); обобщение для PM запланировано на фазу 2. В фазе 1 конфиг и профиль уже можно разделить.
