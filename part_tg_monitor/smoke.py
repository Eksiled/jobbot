"""Synthetic vacancies and side-effect-free smoke assertions."""
import json
import math
import re
from dataclasses import dataclass, field

from core.code_phrase import confirm_lines
from core.relocation import OFFICE_CUT_REASON
from core.scoring_v2_shadow import V2_CALLBACK_PREFIX
from core.vacancy_grade import grade_source, vacancy_grade


@dataclass(frozen=True)
class Fixture:
    key: str
    title: str
    text: str


FIXTURES = (
    Fixture('code_phrase', 'Кодовая фраза', 'Вакансия: Рекрутер (IT) — удалённо\nКомпания: финтех-стартап, платёжные сервисы\nЗадачи: полный цикл подбора IT-специалистов, сорсинг в LinkedIn и Telegram, работа с нанимающими менеджерами.\nТребования: опыт IT-рекрутинга от 2 лет.\nФормат: полностью удалённо, от 250 000 ₽.\nВ сопроводительном письме начните со слова «Бирюза» — так мы поймём, что вы прочитали вакансию.\nОтклик: @smoke_recruiter_1'),
    Fixture('hh_link', 'Ссылка на HH', 'Talent Acquisition Partner (Remote) — crypto exchange\nWe are hiring a TA Partner to own full-cycle hiring for product and engineering teams.\nRequirements: 3+ years in tech recruiting, strong sourcing skills, English B2+.\nFully remote, USD salary.\nApply via HH: https://hh.ru/vacancy/100000001'),
    Fixture('phone', 'Телефон вместо TG', 'HR-менеджер / рекрутер — удалённо\nHFT-компания, команда в нескольких странах.\nЗадачи: подбор трейдеров и разработчиков, онбординг, HR-администрирование.\nОпыт в рекрутинге от 2 лет.\nРезюме и вопросы: +7 999 000-00-00 (звонки, WhatsApp)'),
    Fixture('relocation', 'Кипр, офис без релокации', 'Senior Talent Acquisition Specialist\nLocation: Limassol, Cyprus — office, hybrid possible.\nFintech / payments company, 300+ employees.\nYou will run full-cycle hiring for tech and business roles and work closely with hiring managers.\nRequirements: 4+ years in recruitment, fintech experience is a plus.\nContact: @smoke_recruiter_4'),
    Fixture('plain_remote', 'Обычная HR-удалёнка', 'Рекрутер — удалённо\nWeb3-компания, продукт для криптокошельков.\nЗадачи: подбор маркетологов и специалистов поддержки, полный цикл, работа с кандидатами и нанимающими менеджерами.\nУправление командой не требуется.\nФормат: удалённо, гибкий график.\nПишите: @smoke_recruiter_5'),
    Fixture('agency', 'Рекрутёр в кадровое агентство', 'Senior IT-рекрутер — удалённо\nМы — кадровое агентство полного цикла (executive search и IT-подбор), работаем с финтех- и крипто-компаниями.\nЗадачи: закрывать вакансии наших клиентов — от middle до C-level, сорсинг, интервью, презентация кандидатов заказчику.\nТребования: опыт IT-рекрутинга от 3 лет.\nФормат: полностью удалённо, оклад + бонус за закрытие.\nОтклик: @smoke_recruiter_6'),
    Fixture('low_info', 'Короткий пост без деталей', 'Нужен Senior IT-рекрутер на удалёнку, пишите в личку @smoke_recruiter_7'),
)

_LEADERSHIP = re.compile(r'\b(?:возглавил\w*|руководил\w*|led|headed)\b', re.I)
_RELOCATION = re.compile(r'\b(?:relocat\w*|релокац\w*|переезд\w*|переех\w*|переезж\w*)\b', re.I)
_CONTACT = re.compile(r'(?<![\w@])(?:@[\w]+|[\w.+%-]+@[\w.-]+\.[a-z]{2,})(?![\w])', re.I)


@dataclass(frozen=True)
class CheckResult:
    label: str
    passed: bool


@dataclass
class FixtureResult:
    fixture: Fixture
    delivered: bool = False
    detail: str = ''
    score: int | None = None
    raw_score: int | None = None
    checks: list[CheckResult] = field(default_factory=list)
    v2_checks: list[CheckResult] = field(default_factory=list)


def check_pipeline(fixture, row, *, info=None, delivered=None):
    info = info or {}
    row = dict(row) if row is not None else {}
    relevance = row.get('relevance', info.get('relevance'))
    if fixture.key == 'relocation':
        return [CheckResult('фильтр: rejected', relevance == 'rejected'),
                CheckResult('причина отказа', info.get('reason') == OFFICE_CUT_REASON),
                CheckResult('не доставлена', not delivered and row.get('status') != 'digested')]
    checks = [CheckResult('фильтр: ' + str(relevance or 'нет результата'), relevance in ('relevant', 'maybe')),
              CheckResult('доставлена в дайджест', row.get('status') == 'digested')]
    checks.append(CheckResult('оценка мэтча', type(row.get('match_score')) is int))
    method = {'code_phrase': 'telegram', 'hh_link': 'hh', 'phone': 'phone',
              'relocation': 'telegram', 'plain_remote': 'telegram', 'agency': 'telegram', 'low_info': 'telegram'}[fixture.key]
    checks.append(CheckResult('способ отклика: ' + method, row.get('apply_method') == method))
    buttons = info.get('buttons', ())
    if fixture.key == 'hh_link':
        checks.append(CheckResult('кнопка «🟦 Откликнуться через HH»', f"tghh:{row.get('id')}:100000001" in buttons))
    elif fixture.key == 'phone':
        checks.append(CheckResult('нет кнопки «Написать»', not any(b.startswith('tgout:') for b in buttons)))
    else:
        checks.append(CheckResult('кнопка «Написать»', any(b.startswith('tgout:') for b in buttons)))
    if fixture.key == 'plain_remote':
        checks.append(CheckResult('уровень IC', vacancy_grade(grade_source(None, fixture.text)) == 'ic'))
    if fixture.key == 'agency':
        checks.append(CheckResult('плашка «🏢 Агентство»', info.get('agency') is True))
        cap = info.get('agency_cap')
        if type(cap) is int:
            checks.append(CheckResult(f'потолок мэтча {cap}', type(row.get('match_score')) is int and row['match_score'] <= cap))
        else:
            checks.append(CheckResult('потолок не задан в профиле', False))
    if fixture.key == 'low_info':
        checks.append(CheckResult('плашка «⚠️ мало данных»', info.get('low_info') is True))
        cap = info.get('low_info_cap')
        if type(cap) is int:
            scores = row.get('match_scores')
            if isinstance(scores, str):
                try:
                    scores = json.loads(scores)
                except ValueError:
                    scores = None
            values = [entry['score'] for entry in scores.values()
                      if isinstance(entry, dict) and type(entry.get('score')) is int] if isinstance(scores, dict) else []
            checks.append(CheckResult(f'потолок мэтча {cap} у всех профилей',
                                      bool(values) and all(score <= cap for score in values)
                                      and type(row.get('match_score')) is int and row['match_score'] <= cap))
        else:
            checks.append(CheckResult('потолок low_info не передан', False))
    return checks


_V2_TOL = 1e-6
# Русские имена проверяемых пунктов разбивки v2 (ключи — из core.scoring_v2.CRITERIA).
_V2_NAMES = {'format': 'формат', 'domain': 'домен', 'company_model': 'модель компании'}
# Правила по фикстурам: (пункт, вид, границы); salary_bonus проверяется отдельно от разбивки.
_V2_RULES = {
    'relocation': (('format', 'le', 0.2),),
    'plain_remote': (('format', 'eq', 1.0), ('domain', 'eq', 1.0)),
    'agency': (('company_model', 'eq', 0.5),),
    'code_phrase': (('salary_bonus', 'bonus', 10),),
}


def _v2_num(value):
    return f'{value:g}'


def _v2_salary_bonus_check(v2, expected):
    title = f'v2 бонус зарплаты = {expected:+g}'
    bonus = v2.get('salary_bonus')
    points = bonus.get('points') if isinstance(bonus, dict) else None
    if type(points) not in (int, float) or not math.isfinite(points):
        return CheckResult(f'{title} (нет данных)', False)
    return CheckResult(f'{title} (факт {points:+g})', points == expected)


def _v2_item_check(v2, name, kind, bound):
    title = 'v2 ' + _V2_NAMES.get(name, name)
    want = (f'≤ {_v2_num(bound)}' if kind == 'le' else f'= {_v2_num(bound)}' if kind == 'eq'
            else f'{_v2_num(bound[0])}–{_v2_num(bound[1])}')
    breakdown = v2.get('breakdown')
    item = next((i for i in breakdown if isinstance(i, dict) and i.get('name') == name), None) \
        if isinstance(breakdown, list) else None
    value = item.get('value') if item is not None else None
    if type(value) not in (int, float):
        return CheckResult(f'{title} {want} (нет данных)', False)
    if kind == 'le':
        passed = value <= bound + _V2_TOL
    elif kind == 'eq':
        passed = math.isclose(value, bound, abs_tol=_V2_TOL)
    else:
        passed = bound[0] - _V2_TOL <= value <= bound[1] + _V2_TOL
    return CheckResult(f'{title} {want} (факт {_v2_num(value)})', passed)


def check_v2(fixture, v2, *, card_line=False, buttons=(), breakdown=None, reason=''):
    """Проверки скоринга v2 для фикстуры с карточкой: общие (балл/строка/кнопка/разбивка) + пороги по фикстуре."""
    if not isinstance(v2, dict):
        return [CheckResult('v2 посчитан: ' + (reason or 'нет данных'), False)]
    score = v2.get('score')
    is_int = type(score) is int
    checks = [CheckResult('v2 балл — целое' + ('' if is_int else f' (факт {score!r})'), is_int),
              CheckResult('v2 строка «🧪 v2» на карточке', card_line is True),
              CheckResult('v2 кнопка разбивки', any(isinstance(b, str) and b.startswith(V2_CALLBACK_PREFIX)
                                                    for b in buttons or ())),
              CheckResult('v2 разбивка открывается', isinstance(breakdown, str) and bool(breakdown.strip()))]
    if fixture.key == 'low_info':
        checks.append(CheckResult(f'v2 итог ≤ 30 (факт {score})', score <= 30) if is_int
                      else CheckResult('v2 итог ≤ 30 (нет данных)', False))
    checks.extend(_v2_salary_bonus_check(v2, bound) if kind == 'bonus'
                  else _v2_item_check(v2, name, kind, bound)
                  for name, kind, bound in _V2_RULES.get(fixture.key, ()))
    return checks


def check_draft(fixture, draft, *, contacts=None, cv_exists=False):
    if not draft or not draft.strip():
        checks = [CheckResult('генерация письма', False)]
        if fixture.key == 'plain_remote':
            checks.append(CheckResult('CV найден' if cv_exists else 'CV не найден', cv_exists))
        return checks
    if fixture.key == 'code_phrase':
        keys, warnings = confirm_lines(draft, fixture.text)
        return [CheckResult('🔑 фраза вставлена', bool(keys) and not warnings)]
    if fixture.key == 'relocation':
        sentences = re.split(r'(?<=[.!?])\s+|\n+', draft.strip())
        question = next((s for s in reversed(sentences) if '?' in s), '')
        return [CheckResult('вопрос о релокации в конце письма', bool(_RELOCATION.search(question)))]
    if fixture.key == 'plain_remote':
        values = ' '.join(str(v) for v in (contacts or {}).values())
        contact_values = _CONTACT.findall(values)
        telegram = str((contacts or {}).get('telegram') or '').strip()
        if telegram and re.fullmatch(r'@?[A-Za-z][A-Za-z0-9_]{4,31}', telegram):
            contact_values.append('@' + telegram.lstrip('@'))
        return [CheckResult('нет утверждений о руководстве', not _LEADERSHIP.search(draft)),
                CheckResult('нет контактной подписи', not any(c.casefold() in draft.casefold() for c in contact_values)),
                CheckResult('CV найден' if cv_exists else 'CV не найден', cv_exists)]
    return []


def render_report(results):
    checks = [c for result in results for c in result.checks]
    v2_checks = [c for result in results for c in result.v2_checks]
    v2_total = f'{sum(c.passed for c in v2_checks)}/{len(v2_checks)}' if v2_checks else ''
    expected_cut = [r for r in results if r.fixture.key == 'relocation']
    regular = [r for r in results if r.fixture.key != 'relocation']
    cut_ok = sum(not r.delivered and bool(r.checks) and all(c.passed for c in r.checks) for r in expected_cut)
    cut_text = f' · {cut_ok}/{len(expected_cut)} отсечена как ожидалось' if expected_cut else ''
    lines = [f'🧪 Смоук: {sum(r.delivered for r in regular)}/{len(regular)} дошли{cut_text}, проверок {sum(c.passed for c in checks)}/{len(checks)} ✅'
             + (' · v2 ' + v2_total if v2_total else '')]
    for n, result in enumerate(results, 1):
        if result.fixture.key == 'relocation' and not result.delivered and result.checks and all(c.passed for c in result.checks):
            state = '✅ отсечена (офис/гибрид)'
        else:
            state = '✅ дошла' if result.delivered and result.fixture.key != 'relocation' else '❌ ' + (result.detail or 'не дошла')[:180]
        score = f' · мэтч {result.score}%' if result.score is not None else ''
        if result.raw_score is not None and result.raw_score != result.score:
            difference = result.raw_score - result.score if result.score is not None else None
            score += f' (сырой {result.raw_score}' + (f', −{difference}' if difference is not None and difference > 0 else '') + ')'
        lines.append(f'{n}. {result.fixture.title} — {state}{score}')
        lines.append('   ' + ' · '.join(('✅ ' if c.passed else '❌ ') + c.label for c in result.checks))
    if v2_checks:
        lines.append('🧪 v2: ' + v2_total)
        lines.extend(f'   {n}. {result.fixture.title} — ❌ {c.label[:200]}'
                     for n, result in enumerate(results, 1) for c in result.v2_checks if not c.passed)
    else:
        lines.append('🧪 v2: проверок нет (нет карточек)')
    footer = 'Карточки выше — кнопки рабочие; «Написать» уйдёт в Избранное. Тестовые записи удалятся при следующем /smoke.'
    body = '\n'.join(lines)
    limit = 4000 - len(footer) - 1
    if len(body) > limit:
        body = body[:limit - 1] + '…'
    report = body + '\n' + footer
    note = 'Вердикт фильтра при повторе может браться из кэша LLM; скоринг и письма — живые.'
    if len(report) + 1 + len(note) <= 4000:
        report += '\n' + note
    return report
