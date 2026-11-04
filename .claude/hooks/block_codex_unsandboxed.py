"""PreToolUse-хук: блокирует любой запуск Codex без песочницы.

Решение пользователя 05.11.2026: Codex НЕ получает полного доступа к машине
(см. AGENTS.md / CLAUDE.md, раздел запуска Codex). Permission-правила в
settings.local.json сопоставляются по ПРЕФИКСУ команды, поэтому опасный флаг,
стоящий не сразу после `exec`, они не видят. Этот хук проверяет вхождение в
текст команды целиком — любая позиция, любое написание пути, в т.ч. обход
через `-c sandbox_mode=...`.

Читает JSON хука со stdin, при совпадении печатает deny-решение и выходит 0.
"""

import json
import sys

# Признаки запуска Codex (любое написание пути/обёртки).
CODEX_MARKERS = ("codex", "codex.cmd", "codex.exe")

# Признаки отключённой песочницы / полного доступа.
DANGER_MARKERS = (
    "dangerously-bypass-approvals-and-sandbox",
    "dangerously-bypass-hook-trust",
    "danger-full-access",
    "sandbox_mode",
    "sandbox_permissions",
)

# ASCII: текст уходит в консоль, которая декодирует не в UTF-8 (кириллица = кракозябры).
REASON = (
    "Unsandboxed Codex runs are forbidden (user decision 2026-11-05; see AGENTS.md / CLAUDE.md). "
    "Allowed: --approve-for-me (workspace-write) and -s read-only only. "
    "Claude runs pytest after Codex edits. "
    "Only the user may lift this, by editing .claude/settings.local.json."
)


def main() -> int:
    try:
        payload = json.load(sys.stdin)
    except (json.JSONDecodeError, ValueError):
        return 0  # не наше дело — не блокируем

    tool_input = payload.get("tool_input") or {}
    command = tool_input.get("command")
    if not isinstance(command, str):
        return 0

    low = command.lower()
    if not any(marker in low for marker in CODEX_MARKERS):
        return 0
    if "codex-headless" not in low and not any(m in low for m in DANGER_MARKERS):
        return 0

    json.dump(
        {
            "hookSpecificOutput": {
                "hookEventName": "PreToolUse",
                "permissionDecision": "deny",
                "permissionDecisionReason": REASON,
            },
            "systemMessage": "Blocked: unsandboxed Codex run.",
        },
        sys.stdout,
        ensure_ascii=False,
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
