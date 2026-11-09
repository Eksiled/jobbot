"""Pure HH invitation decisions and card rendering."""
import re

from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

INVITE_PENDING = "invite_pending"
INTERVIEW = "interview"
INVITE_FORM = "invite_form"
INVITE_AUTO = "invite_auto"
INVITE_FAMILY = {INVITE_PENDING, INTERVIEW, INVITE_FORM, INVITE_AUTO}
CHOICES = {"r": INTERVIEW, "f": INVITE_FORM, "n": INVITE_AUTO}
LABELS = {INTERVIEW: "✅ Реальный собес", INVITE_FORM: "📋 Анкета/тест",
          INVITE_AUTO: "❌ Нет / автоотбивка", INVITE_PENDING: "⏳ ждёт подтверждения"}
OUTCOME_HUMAN = {None: "без исхода", "reply": "ответ", "viewed": "просмотрено",
                 "reject": "отказ", "offer": "оффер"}


def human_outcome(value):
    return OUTCOME_HUMAN.get(value, LABELS.get(value, value))


def parse_invite_callback(data) -> tuple[str, str] | None:
    match = re.fullmatch(r"hhinv:([0-9]+):([rfn])", data or "")
    return (match[1], CHOICES[match[2]]) if match else None


def invite_keyboard(vacancy_id) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text=LABELS[outcome], callback_data=f"hhinv:{vacancy_id}:{key}")]
        for key, outcome in CHOICES.items()])


def invite_card_text(title, company, url, current_outcome=None) -> str:
    lines = ["📨 HH: приглашение", (title or "")[:120]]
    if company:
        lines.append(company)
    lines.extend([url or "", "", "Это реальный собес?"])
    if current_outcome in CHOICES.values():
        lines.append(f"Отмечено: {LABELS[current_outcome]}")
    return "\n".join(lines)


def nanny_invite_decision(prev_outcome) -> bool:
    return prev_outcome not in INVITE_FAMILY
