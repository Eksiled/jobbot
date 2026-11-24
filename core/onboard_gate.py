"""Profile readiness and pre-onboarding access decisions."""
import logging
import re
from enum import Enum

from core.config import profile_is_empty
from core.onboard_form import missing_fields

FORM_CALLBACK_PREFIX = "oform:"
CB_START = FORM_CALLBACK_PREFIX + "start"
DRAFT_KV_KEY = "onboard_draft"
ALLOWED_COMMANDS = frozenset({"start", "help", "status", "ping", "health", "onboard", "onboard_cancel"})
GATE_TEXT = "Сначала настроим профиль: нажми «Начать» (или /onboard) — попрошу резюме и задам несколько вопросов."
START_LABEL = "Начать"
WELCOME_TEXT = "Привет! Я помогу тебе искать работу. Начнём с анкеты и твоего CV."
READY_HELP_TEXT = "Бот работает.\n/panel — панель управления\n/help — все команды\n/status — состояние"
PROFILE_REQUIRED_TEXT = ("⚠️ Профиль кандидата не заполнен — пройди анкету: /onboard. "
                         "До этого отклики и сообщения рекрутёрам не отправляются.")


class Verdict(Enum):
    ALLOW = 1
    BLOCK = 2
    ALLOW_IF_HANDLED = 3


ALLOW, BLOCK, ALLOW_IF_HANDLED = Verdict.ALLOW, Verdict.BLOCK, Verdict.ALLOW_IF_HANDLED


def app_profiles(app) -> list:
    profiles = getattr(app, "profiles", {})
    if profiles:
        return list(profiles.values())
    profile = getattr(app, "profile", None)
    return [] if profile_is_empty(profile) else [profile]


def has_complete_profile(profiles) -> bool:
    for profile in profiles:
        try:
            if not missing_fields(profile, require_letter_samples=False):
                return True
        except Exception:
            logging.getLogger(__name__).warning("Could not check profile completeness", exc_info=True)
    return False


def profiles_ready(app) -> bool:
    return has_complete_profile(app_profiles(app))


def command_name(text: str | None) -> str | None:
    match = re.match(r"^/(\w+)(?:@[A-Za-z0-9_]+)?(?=\s|$)", text or "")
    return match.group(1).lower() if match else None


def decide(*, ready: bool, kind: str, text: str | None = None,
           callback_data: str | None = None) -> Verdict:
    if ready:
        return ALLOW
    if kind == "callback":
        return ALLOW if (callback_data or "").startswith(FORM_CALLBACK_PREFIX) else BLOCK
    if kind == "message":
        command = command_name(text)
        return (ALLOW if command in ALLOWED_COMMANDS else BLOCK) if command else ALLOW_IF_HANDLED
    return ALLOW


def status_line(*, ready: bool, draft_exists: bool) -> str | None:
    if ready:
        return None
    line = ("⚠️ Анкета профиля не закончена — продолжить: /onboard" if draft_exists
            else "⚠️ Профиль не настроен — начни с /start")
    return line + ". Фоновые задачи ждут профиль."
