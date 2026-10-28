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
