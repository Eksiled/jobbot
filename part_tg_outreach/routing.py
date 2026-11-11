"""Pure routing decisions for Telegram vacancy cards."""
import re
from urllib.parse import urlsplit

from core.hh_delivery import extract_hh_ids

_USERNAME = r"[A-Za-z][A-Za-z0-9_]{4,31}"


def hh_apply_route(hh_ids, vac_id, apply_url=None):
    if not hh_ids or vac_id is None:
        return None
    preferred = next((i for i in extract_hh_ids(apply_url) if i in hh_ids), hh_ids[0])
    return ("🟦 Откликнуться через HH", "callback", f"tghh:{vac_id}:{preferred}")


def manual_applied_allowed(route, hh_route, hh_applied=False):
    return bool(route and route[1] == 'url' and not hh_route and not hh_applied)


def contact_key(username):
    return username.lstrip("@").lower()


def target_username(contact, sender_username):
    match = re.search(r"(?<![\w@])@(" + _USERNAME + r")(?![\w])", contact or "")
    if match:
        return "@" + match.group(1)
    sender = (sender_username or "").strip()
    if re.fullmatch(r"@?" + _USERNAME, sender):
        return "@" + sender.lstrip("@")
    return None


def entity_route(is_user, is_bot, is_group):
    return "send" if is_user and not is_bot and not is_group else "open"


def button_route(method, url, vac_id, origin_kind=None):
    if method == "telegram" and origin_kind != "forward":
        return ("✍️ Откликнуться в TG", "callback", f"tgout:{vac_id}")
    if method == "email":
        return ("✉️ Черновик письма", "callback", f"tgmail:{vac_id}")
    labels = {"hh": "🟥 Открыть на HH", "linkedin": "💼 Открыть LinkedIn", "site": "🌐 Открыть"}
    if method in labels and url:
        parsed = urlsplit(url)
        if parsed.scheme in ("http", "https") and parsed.netloc:
            return (labels[method], "url", url)
    return None


def deferred_action(method, url, origin_kind=None):
    if method == "phone":
        return ("show", url)
    if method == "email":
        return ("mail", None)
    try:
        route = button_route(method, url, None, origin_kind)
    except (ValueError, TypeError):
        return ("write", None)
    if route and route[1] == "url":
        return ("open", (route[0], route[2]))
    return ("write", None)
