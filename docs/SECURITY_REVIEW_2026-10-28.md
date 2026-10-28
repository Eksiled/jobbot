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
