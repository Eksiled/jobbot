# Security review — 2026-10-28

## Scope

Проверен текущий diff и критичные границы проекта: HH Playwright-навигация и отклик, Telegram callback-и,
общая SQLite-БД, секреты в Git, GitHub Actions и закреплённые Python-зависимости.

## Findings and fixes

- HH vacancy links now use a canonical URL built from the configured HH host and the numeric vacancy ID.
- HH state changes use conditional DB transitions. A stale or competing callback cannot overwrite an active/sent application; ambiguous `submitting` state requires manual reconciliation.
- If the cover letter cannot be found or filled in HH's modal, the bot stops before clicking Submit. LetterGuard failures are logged and shown as a manual-check warning.
- GitHub Actions references are pinned to full commit SHAs, and workflow token permissions are limited to `contents: read`; checkout credentials are not persisted.
- `.env`, Telegram session, HH token, SQLite DB and local browser profile are ignored and are not tracked. `profile.yaml` is intentionally tracked in the private repository and contains personal profile data; keep the repository private.

## Dependency audit

`pip-audit -r requirements.lock` completed successfully: no known vulnerabilities were found in the locked dependency set on the audit date. The locked `aiohttp` version is 3.14.5; the October 2026 advisories affecting versions through 3.14.3 are patched in 3.14.4.

## Limits

This is a source and dependency review, not a penetration test of HH, Telegram, Windows, or the logged-in browser profile. Runtime Playwright behavior still needs confirmation on the user's HH account.

## Follow-up: HH chat cover letter

Reviewed the pending apply/runner changes after code review. Fixed two boundaries:

- P1: selecting the first of several visible chats/editors could address the wrong conversation. The combined button/link lookup and editor lookup now require a single visible match. Ambiguity stops delivery before a click or fill; it does not pick a fallback recipient.
- P2: navigation to another site could expose approved cover text. The expected HTTPS origin comes from the vacancy URL; it is checked on the response page, after opening chat, before filling and before submitting. External hosts, non-HTTPS pages and credential-bearing URLs fail closed.

Owner-only callback authorization and confirmation of the actual outgoing draft remain enforced. A submit exception/timeout does not trigger a second message. The confirmed application remains `sent` if attachment delivery is uncertain.

Validation: full pytest, 130 passed (including ambiguous controls and hostile origin navigation); `git diff --check` passed. No dependency changes since the successful dependency audit above. The checked session/token/database/browser-profile paths remain ignored and untracked. No actual employer messages were sent during this review. A live HH UI check is still needed; a legitimate redirect to a different origin will be stopped for manual review.

## Повторное security review после B50/B51

Проведено после code review и его фиксов, как запросил пользователь. Область:
актуальный рабочий дифф, iframe чата, отправка письма, owner-гейт, секреты в Git и зависимости.

- P2 / B52: `exc_info=True` в обработке досылки и текст исключения в результате
  модального `fill` могли сохранять сопроводительное в `jobbot.log`. Playwright
  включает аргументы операций в Call log. Воспроизведено тестовыми sentinel-строками.
  Исправлено: в этих путях логируется только этап и тип исключения; `detail` не
  содержит необработанного исключения. До submit результат остаётся `False`/`failed`,
  после потенциальной отправки — неопределённым без повтора.
- Перепроверены ограничения iframe: точный HTTPS-origin `chatik.hh.ru`, числовой
  `/chat/<id>`, совпадение vacancy URL в заголовке, сохранение идентичности чата
  перед вводом, отправкой и при проверке результата. Чужие и неоднозначные чаты не выбираются.
- Глобальный owner-гейт, подтверждение черновика и блокировка повторов сохранены.
  Проверенные секреты/сессии/SQLite/профиль браузера остаются ignored и untracked.
- Повторный `pip-audit -r requirements.lock`: известных уязвимостей не найдено.

Проверки фиксов: 145 основных тестов, включая три регрессии на утечку текста ошибки;
8 изолированных браузерных сценариев. Отправок работодателям не выполнялось.
Это ревью кода и зависимостей, не пентест HH или ОС и не подтверждение доставки
реального письма. Старые локальные логи не изменялись; код предотвращает дальнейшее
попадание текста письма через исправленные обработчики ошибок.
## Security review 29.10 — текущие изменения

- B59: закрыта граница адресата исходного HH-отклика и модальной формы. Переход
  на другой origin или вакансию до первого клика останавливает отправку; переход
  после потенциальной отправки требует ручной сверки без автоматического повтора.
  Добавлены тесты на редирект после открытия, после клика и после ввода письма.
- Перепроверены owner middleware, точный origin iframe и идентификатор вакансии,
  игнорирование сессии/БД/профиля/секретов, защита от повторной отправки при
  неопределённом результате и отсутствие сетевых проб в `/health`.
- 170 основных тестов и 9 изолированных браузерных сценариев прошли. Никаких
  сообщений работодателям при ревью не отправлялось. Реальная доставка HH после
  предыдущего фикса всё ещё не подтверждена. Это ревью кода, не пентест.
- `pip-audit --no-deps -r requirements.lock`: известных уязвимостей в указанных
  закреплённых версиях не найдено. Проверка без повторного разрешения зависимостей;
  lock-файл без полных хэшей пакетов, на что утилита выдала предупреждение.
## 29.10 — повторное security review восстановления HH

- B62: восстановленные незавершённые вакансии больше не открывают URL из старой
  записи БД: ссылка строится из настроенного HTTPS origin и ASCII-числового ID.
  В проверенных текущих записях подозрительные адреса не обнаружены. Невалидный
  ID или origin останавливает восстановление/отклик. Добавлена регрессия.
- Проверены сохранение отказов, обработка неопределённых исходов, блокировка
  конфликтующей выдачи карточки и owner middleware. Активной отправки работодателю
  при проверке не было. Секреты, сессия, SQLite и браузерный профиль не отслеживаются
  Git и соответствующие пути игнорируются.
- Результаты тестов и перезапуск зафиксированы в CHANGES.log. Последний успешный
  аудит зависимостей в этой сессии — предыдущий `pip-audit --no-deps`; зависимостей
  с тех пор не меняли. Это ревью кода, а не пентест HH, Telegram или компьютера.
