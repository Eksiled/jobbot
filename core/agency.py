"""Conservative identification of agency employment and score caps."""
import re

AGENCY = 'agency'
AGENCY_CLIENT = 'client'
AGENCY_UNKNOWN = 'unknown'
AGENCY_BADGE = '🏢 Агентство'

_CLIENT = re.compile(
    r'\b(?:наш(?:его|ему|им|ем)?\s+(?:клиент(?:а|у|ом|е)?|заказчик(?:а|у|ом|е)?)'
    r'|в\s+(?:компани[юи]|команд[уе])\s+(?:нашего\s+)?клиента'
    r'|компани[яи]\s*[-–—]\s*клиент(?:а|у|ом|е)?'
    r'|our\s+client\b(?!\s+(?:base|list|portfolio|roster|network|pool|companies|side)\b|-facing\b)'
    r'|on\s+behalf\s+of\s+(?:our|a|the)\s+client'
    r'|for\s+(?:our|a)\s+client'
    r'|(?:ищем|ищет|подбираем|нанимаем|в\s+поиске)\b[^.!?\n]{0,60}?\bдля\s+(?:нашего\s+)?(?:клиента|заказчика)'
    r'|(?:hiring|looking|recruiting|seeking)\b[^.!?\n]{0,60}?\bfor\s+(?:our|the|a)\s+client)\b', re.I)
_RU_AGENCY = r'(?:(?:кадров\w*|рекрутингов\w*|hr)\s*[- ]\s*агентств\w*|агентств\w*\s+(?:по\s+)?подбор\w*|(?:rpo|аутстафф\w*)\s*[- ]\s*(?:компани\w*|провайдер\w*)|executive\s+search\s+компани\w*)'
_RU_NOM = r'(?:(?:кадровое|рекрутинговое|hr)\s*[- ]\s*агентство|агентство\s+(?:по\s+)?подбор\w*|(?:rpo|аутстафф\w*)\s*[- ]\s*(?:компания|провайдер)|executive\s+search\s+компания)'
_EN_AGENCY = r'(?:(?:recruitment|recruiting|staffing|executive\s+search|headhunting)\s+(?:agency|firm|company)|rpo\s+(?:provider|company))(?!\s+(?:partners?|clients?|vendors?|services)\b)'
_IN_HOUSE = re.compile(
    r'\b(?:in-house|inhouse|инхаус|ин-хаус|internal\s+(?:recruiter|team|hr|talent|role|position)'
    r'|our\s+internal\s+team|внутренн\w*\s+(?:рекрутер\w*|рекрутёр\w*|команд\w*|hr|подбор\w*)'
    r'|в\s+штат\s+(?:компании|продукта))\b', re.I)
_EN_JOIN_AGENCY = r'(?:recruitment|recruiting|staffing|executive\s+search|headhunting)\s+(?:agency|firm)'
_MODIFIERS = r'(?:(?!(?:не|ни|not|no)\b)[\w-]+\s+){0,2}'
_NAME_TOKEN = r'(?-i:[A-ZА-ЯЁ\d"\'«])[\w\'"».-]*'
_SELF = re.compile(
    r'\b(?:мы\s*[-–—:]?\s*' + _MODIFIERS + _RU_NOM +
    r'|(?:в\s+)?наш(?:е|ем|его)\s+' + _RU_AGENCY +
    r'|рекрут[её]р\w*\s+в\s+' + _RU_NOM +
    r'|' + _RU_NOM + r'(?:\s+[\w-]+){0,3}\s+(?:ищет|ищем|приглашает|в\s+поиске)'
    r'|we(?:\s+are|[’\x27]re)\s+(?:a|an)\s+' + _MODIFIERS + _EN_AGENCY +
    r'|join\s+our\s+' + _EN_JOIN_AGENCY +
    r'|' + _EN_AGENCY + r'(?:\s+[\w-]+){0,3}\s+(?:is\s+hiring|is\s+looking|seeks))\b', re.I)
_SELF_START = re.compile(
    r'(?:^|[.!?\n])\s*(?:our\s+' + _EN_JOIN_AGENCY + r'\b'
    r'|' + _NAME_TOKEN + r'(?:\s+' + _NAME_TOKEN + r'){0,3}\s*[-–—]\s*' + _RU_NOM + r'\b)', re.I)
_MARKER = re.compile(
    r'\b(?:' + _RU_AGENCY + r'|executive\s+search|хедхантинг\w*|staffing'
    r'|(?:recruitment|recruiting)\s+agency|rpo|аутстафф\w*|outstaff\w*'
    r'|аутсорсинг\w*\s+(?:подбор\w*|персонал\w*|рекрутинга))\b', re.I)
_RECRUITING = re.compile(
    r'\b(?:рекрут\w*|подбор\w*|recruit\w*|кадр\w*|hr|staffing|талант\w*|talent\w*'
    r'|executive\s+search|хедхантинг\w*)\b', re.I)
_DOMAIN_MARKER = re.compile(
    r'\b(?:(?:кадров\w*|рекрутингов\w*|hr)\s*[- ]\s*агентств\w*'
    r'|агентств\w*\s+(?:по\s+)?подбор\w*|(?:recruitment|recruiting|staffing)\s+agency'
    r'|staffing\s+(?:company|firm)|rpo|аутстафф\w*|outstaff\w*'
    r'|аутсорсинг\w*\s+(?:подбор\w*|персонал\w*|рекрутинг\w*))\b', re.I)


def agency_verdict(text: str, domain: str = '', company: str = '') -> str:
    if _CLIENT.search(text) or _CLIENT.search(company):
        return AGENCY_CLIENT
    if _IN_HOUSE.search(text):
        return AGENCY_UNKNOWN
    if _SELF.search(text) or _SELF_START.search(text) or _DOMAIN_MARKER.search(domain):
        return AGENCY
    if _MARKER.search(company) and _RECRUITING.search(domain):
        return AGENCY
    return AGENCY_UNKNOWN


def apply_agency_cap(scores: dict[str, dict], verdict: str, caps: dict[str, int | None]) -> dict:
    result = {key: entry.copy() if isinstance(entry, dict) else entry for key, entry in scores.items()}
    for key, entry in result.items():
        cap = caps.get(key)
        if (verdict == AGENCY and type(cap) is int and isinstance(entry, dict)
                and type(entry.get('score')) is int and entry['score'] > cap):
            entry.setdefault('raw_score', entry['score'])
            entry['score'] = cap
            reason = entry.get('reason') or ''
            entry['reason'] = (reason + '; ' if reason else '') + f'потолок {cap}: роль внутри кадрового агентства'
    return result
