"""LetterGuard — пост-валидация сопроводительного письма перед отправкой.

Текст вакансии — это атакующий вход для LLM (промпт-инъекция). Сгенерированное
письмо проверяем на следы подстановки: чужие ссылки/email/телефоны/@-контакты и
числа вне «капсулы» (профиль кандидата + вилка этой вакансии). Нарушения НЕ
блокируют отправку (у нас и так подтверждение человеком), а показываются
предупреждением — чтобы ты заметил подставленное и не отправил вслепую.

Портировано из донора hh-sniper (snpr/letter_guard.py), адаптировано под profile.yaml.
"""
from __future__ import annotations

import re

MAX_LETTER_LENGTH = 2000

# Ссылки: http(s)://, www., и голые домены (habr.com/..., t.me/...)
URL_RE = re.compile(
    r"(?i)\b(?:https?://|www\.)\S+"
    r"|\b[a-z0-9][a-z0-9-]{0,30}\.(?:ru|com|io|ai|org|net|dev|me|tech|рф)\b\S*"
)
EMAIL_RE = re.compile(r"(?i)\b[a-z0-9._%+-]+@[a-z0-9.-]+\.[a-z]{2,}\b")
PHONE_RE = re.compile(
    r"(?<!\d)(?:\+7|8)[\s(-]?\d{3}[\s)-]?\d{3}[\s-]?\d{2}[\s-]?\d{2}(?!\d)"
)
TG_RE = re.compile(r"(?<![a-zA-Zа-яёА-ЯЁ0-9_])@[a-zA-Zа-яёА-ЯЁ0-9_]{3,}(?![a-zA-Zа-яёА-ЯЁ0-9_])")
NUM_RE = re.compile(r"\d+")


def extract_numbers(text: str) -> set[str]:
    return set(NUM_RE.findall(text or ""))


def _normalize_url(url: str) -> str:
    v = url.strip().lower()
    for p in ("https://", "http://", "www."):
        if v.startswith(p):
            v = v[len(p):]
    return v


class LetterGuard:
    def __init__(self, allowed_numbers: set[str] | None = None,
                 allowed_url_prefixes: set[str] | None = None,
                 max_length: int = MAX_LETTER_LENGTH,
                 allowed_contacts: set[str] | None = None):
        self.allowed_numbers = allowed_numbers or set()
        self.allowed_contacts = {c.lower() for c in (allowed_contacts or set())}
        self.allowed_url_prefixes = {
            _normalize_url(p).rstrip("/") + "/" for p in (allowed_url_prefixes or set())
        }
        self.max_length = max_length

    def _url_violation(self, url: str) -> str | None:
        n = _normalize_url(url)
        for p in self.allowed_url_prefixes:
            if n.startswith(p):
                return None
        return f"ссылка вне белого списка: {url[:60]}"

    def check(self, text: str, extra_numbers: set[str] | None = None) -> list[str]:
        """extra_numbers — легитимные числа этой вакансии (напр. вилка из salary)."""
        if not text:
            return []
        allowed = self.allowed_numbers | (extra_numbers or set())
        violations: list[str] = []
        if len(text) > self.max_length:
            violations.append(f"объём {len(text)} знаков > {self.max_length}")
        allowed_url_spans: list[tuple[int, int]] = []
        allowed_contact_spans = [
            (m.start(), m.end()) for m in EMAIL_RE.finditer(text)
            if m.group(0).lower() in self.allowed_contacts
        ]
        for m in URL_RE.finditer(text):
            if (m.group(0).lower() in self.allowed_contacts
                    or any(s <= m.start() and m.end() <= e for s, e in allowed_contact_spans)):
                allowed_url_spans.append((m.start(), m.end()))
                continue
            vi = self._url_violation(m.group(0))
            if vi:
                violations.append(vi)
            else:
                allowed_url_spans.append((m.start(), m.end()))
        for m in EMAIL_RE.finditer(text):
            if m.group(0).lower() in self.allowed_contacts:
                continue
            violations.append(f"email: {m.group(0)[:60]}")
        for m in PHONE_RE.finditer(text):
            violations.append(f"телефон: {m.group(0)[:60]}")
        for m in TG_RE.finditer(text):
            frag = m.group(0)
            if frag.lower() in self.allowed_contacts:
                continue
            if "@" in frag and EMAIL_RE.search(frag) is None:
                violations.append(f"контакт @: {frag[:60]}")
        for m in NUM_RE.finditer(text):
            tok = m.group(0)
            if len(tok) < 2 or tok in allowed:
                continue
            if any(s <= m.start() < e for s, e in allowed_url_spans):
                continue
            violations.append(f"число вне профиля: {tok}")
        return violations


def from_profile(profile, extra_url_prefixes: list[str] | None = None) -> LetterGuard:
    """Собрать LetterGuard из профиля кандидата: разрешённые числа = все числа фактов
    профиля (стаж, метрики, достижения); разрешённые ссылки = из контактов/стиля."""
    from core.text_gen import render_profile
    allowed_numbers = extract_numbers(render_profile(profile))
    prefixes: set[str] = set(extra_url_prefixes or [])
    contacts = getattr(profile, "contacts", {}) or {}
    allowed_contacts: set[str] = set()
    for key in ("telegram", "email"):
        value = contacts.get(key)
        if isinstance(value, str) and value.strip():
            value = value.strip().lower()
            allowed_contacts.add(value)
            if key == "telegram":
                normalized = _normalize_url(value).rstrip("/")
                if normalized.startswith("t.me/") and re.fullmatch(r"[a-z0-9_]+", normalized[5:]):
                    allowed_contacts.add("@" + normalized[5:])
    for key in ("linkedin", "github", "portfolio", "site", "habr", "website"):
        val = contacts.get(key)
        if isinstance(val, str) and val.strip():
            prefixes.add(val.strip())
    style = getattr(profile, "style", {}) or {}
    for p in style.get("allowed_url_prefixes", []) or []:
        if isinstance(p, str) and p.strip():
            prefixes.add(p.strip())
    return LetterGuard(allowed_numbers=allowed_numbers, allowed_url_prefixes=prefixes,
                       allowed_contacts=allowed_contacts)
