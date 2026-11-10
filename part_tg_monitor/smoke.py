"""Synthetic vacancies and side-effect-free smoke assertions."""
import json
import re
from dataclasses import dataclass, field

from core.code_phrase import confirm_lines
from core.relocation import RELOC_ABROAD, apply_relocation_penalty
from core.vacancy_grade import grade_source, vacancy_grade


@dataclass(frozen=True)
class Fixture:
    key: str
    title: str
    text: str


FIXTURES = (
    Fixture('code_phrase', 'Кодовая фраза', 'Вакансия: Рекрутер (IT) — удалённо\nКомпания: финтех-стартап, платёжные сервисы\nЗадачи: полный цикл подбора IT-специалистов, сорсинг в LinkedIn и Telegram, работа с нанимающими менеджерами.\nТребования: опыт IT-рекрутинга от 2 лет.\nФормат: полностью удалённо, от 150 000 ₽.\nВ сопроводительном письме начните со слова «Бирюза» — так мы поймём, что вы прочитали вакансию.\nОтклик: @smoke_recruiter_1'),
    Fixture('hh_link', 'Ссылка на HH', 'Talent Acquisition Partner (Remote) — crypto exchange\nWe are hiring a TA Partner to own full-cycle hiring for product and engineering teams.\nRequirements: 3+ years in tech recruiting, strong sourcing skills, English B2+.\nFully remote, USD salary.\nApply via HH: https://hh.ru/vacancy/100000001'),
    Fixture('phone', 'Телефон вместо TG', 'HR-менеджер / рекрутер — удалённо\nHFT-компания, команда в нескольких странах.\nЗадачи: подбор трейдеров и разработчиков, онбординг, HR-администрирование.\nОпыт в рекрутинге от 2 лет.\nРезюме и вопросы: +7 999 000-00-00 (звонки, WhatsApp)'),
    Fixture('relocation', 'Кипр, офис без релокации', 'Senior Talent Acquisition Specialist\nLocation: Limassol, Cyprus — office, hybrid possible.\nFintech / payments company, 300+ employees.\nYou will run full-cycle hiring for tech and business roles and work closely with hiring managers.\nRequirements: 4+ years in recruitment, fintech experience is a plus.\nContact: @smoke_recruiter_4'),
    Fixture('plain_remote', 'Обычная HR-удалёнка', 'Рекрутер — удалённо\nWeb3-компания, продукт для криптокошельков.\nЗадачи: подбор маркетологов и специалистов поддержки, полный цикл, работа с кандидатами и нанимающими менеджерами.\nУправление командой не требуется.\nФормат: удалённо, гибкий график.\nПишите: @smoke_recruiter_5'),
    Fixture('agency', 'Рекрутёр в кадровое агентство', 'Senior IT-рекрутер — удалённо\nМы — кадровое агентство полного цикла (executive search и IT-подбор), работаем с финтех- и крипто-компаниями.\nЗадачи: закрывать вакансии наших клиентов — от middle до C-level, сорсинг, интервью, презентация кандидатов заказчику.\nТребования: опыт IT-рекрутинга от 3 лет.\nФормат: полностью удалённо, оклад + бонус за закрытие.\nОтклик: @smoke_recruiter_6'),
    Fixture('low_info', 'Короткий пост без деталей', 'Нужен рекрутер на удалёнку, пишите в личку @smoke_recruiter_7'),
)

_LEADERSHIP = re.compile(r'\b(?:возглавил\w*|руководил\w*|led|headed)\b', re.I)
_RELOCATION = re.compile(r'\b(?:relocat\w*|релокац\w*|переезд\w*)\b', re.I)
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


def check_pipeline(fixture, row, *, info=None, penalty=15):
    info = info or {}
    row = dict(row) if row is not None else {}
    relevance = row.get('relevance', info.get('relevance'))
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
    if fixture.key == 'relocation':
        raw = info.get('raw_score')
        expected = apply_relocation_penalty({'winner': {'score': raw}}, {'winner': info.get('verdict')}, penalty)['winner']['score']
        checks.extend([CheckResult('плашка релокации', info.get('verdict') == RELOC_ABROAD and bool(info.get('badge'))),
                       CheckResult('штраф релокации', type(raw) is int and row.get('match_score') == expected)])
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
        paragraphs = [p.strip() for p in re.split(r'\n\s*\n', draft.strip()) if p.strip()]
        sentences = re.split(r'(?<=[.!?])\s+|\n+', '\n'.join(paragraphs[-2:]))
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
    lines = [f'🧪 Смоук: {sum(r.delivered for r in results)}/{len(results)} дошли, проверок {sum(c.passed for c in checks)}/{len(checks)} ✅']
    for n, result in enumerate(results, 1):
        state = '✅ дошла' if result.delivered else '❌ ' + (result.detail or 'не дошла')[:180]
        score = f' · мэтч {result.score}%' if result.score is not None else ''
        if result.raw_score is not None and result.raw_score != result.score:
            difference = result.raw_score - result.score if result.score is not None else None
            score += f' (сырой {result.raw_score}' + (f', −{difference}' if difference is not None and difference > 0 else '') + ')'
        lines.append(f'{n}. {result.fixture.title} — {state}{score}')
        lines.append('   ' + ' · '.join(('✅ ' if c.passed else '❌ ') + c.label for c in result.checks))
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
