"""Pure rules for the HH markup canary."""
import re
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Literal


@dataclass(frozen=True)
class Marker:
    key: str
    label: str
    selector: str


APPLICANT_MENU = Marker('applicant_menu', 'меню соискателя (логин)', "[data-qa='mainmenu_applicantProfile'], a[href*='/applicant/resumes'], [data-qa='mainmenu-userName']")
MARKERS = {
    'vacancy': (Marker('vacancy_title', 'заголовок вакансии', "[data-qa='vacancy-title']"), Marker('vacancy_description', 'описание вакансии', "[data-qa='vacancy-description']"), Marker('respond_button', 'кнопка «Откликнуться»', "[data-qa='vacancy-response-link-top']")),
    'negotiations': (Marker('negotiations_item', 'карточка отклика', "[data-qa='negotiations-item']"), Marker('negotiations_action', 'действие в карточке отклика (чат/удалить/отказаться)', "[data-qa='negotiations-delete'], [data-qa='open_chat'], [data-qa='negotiations-decline']")),
    'resumes': (Marker('resume_link', 'ссылка на резюме', "a[href*='/resume/']"),),
}
MODAL_LETTER_MARKER = Marker('letter_field', 'поле сопроводительного письма', "[data-qa='vacancy-response-popup-form-letter-input'], textarea[data-qa*='letter'], textarea[name='text']")
PAGE_TITLES = {'vacancy': 'страница вакансии', 'negotiations': 'мои отклики', 'resumes': 'мои резюме'}


@dataclass(frozen=True)
class PageFacts:
    kind: str
    counts: dict[str, int]
    http_status: int | None
    not_found: bool
    archived: bool
    already_applied: bool
    error: str = ''
    expect_items: bool = True


@dataclass(frozen=True)
class PageVerdict:
    kind: str
    status: Literal['ok', 'broken', 'inconclusive']
    missing: tuple[Marker, ...]
    reason: str
    code: str


def evaluate(facts: PageFacts) -> PageVerdict:
    reason = facts.error
    code = 'error'
    if not reason and facts.http_status is not None and not 200 <= facts.http_status < 300:
        reason = f'HTTP {facts.http_status}'
        code = 'http'
    if not reason and not facts.counts.get('applicant_menu', 0):
        reason = 'нет меню соискателя — возможно разлогин/недогрузка'
        code = 'no_menu'
    if not reason and facts.kind == 'vacancy':
        if facts.not_found or facts.archived or facts.already_applied or not facts.counts.get('vacancy_title', 0):
            reason = 'вакансия недоступна, архивная, уже откликались или нет заголовка'
            code = 'vacancy_unavailable'
    if not reason and facts.kind in ('negotiations', 'resumes') and not facts.expect_items:
        reason = 'нет данных для сверки (пусто в БД)'
        code = 'no_data'
    if reason:
        return PageVerdict(facts.kind, 'inconclusive', (), reason, code)
    markers = MARKERS[facts.kind][1:] if facts.kind == 'vacancy' else MARKERS[facts.kind]
    missing = tuple(m for m in markers if not facts.counts.get(m.key, 0))
    code = 'broken' if missing else 'ok'
    return PageVerdict(facts.kind, code, missing, '', code)


@dataclass(frozen=True)
class CanaryReport:
    verdicts: tuple[PageVerdict, ...]

    @property
    def status(self):
        if any(v.status == 'broken' for v in self.verdicts):
            return 'broken'
        if not self.verdicts or any(v.status == 'inconclusive' for v in self.verdicts):
            return 'inconclusive'
        return 'ok'

    @property
    def missing(self):
        return tuple((v.kind, marker) for v in self.verdicts for marker in v.missing)


_PAUSE = 'Авто-отклик на паузе: отправка откликов заблокирована, скрининг и няня работают.'


def format_broken_alert(report, snapshot_dir: str) -> str:
    lines = [f'нет «{m.label}» ({PAGE_TITLES[k]})' for k, m in report.missing]
    first = f'⚠️ HH поменял разметку: {lines[0]}' if len(lines) == 1 else '⚠️ HH поменял разметку:\n' + '\n'.join(f'• {line}' for line in lines)
    return f'{first}\n{_PAUSE}\nСнимок: {snapshot_dir}'


def format_inconclusive(report) -> str:
    reasons = '; '.join(v.reason for v in report.verdicts if v.status == 'inconclusive')
    return f'ℹ️ Канарейка HH: проверка не выполнена ({reasons}). Авто-отклик не трогаю.'


def format_ok(report) -> str:
    titles = ', '.join(PAGE_TITLES[v.kind] for v in report.verdicts if v.status == 'ok')
    return f'✅ Канарейка HH: разметка на месте ({titles}).'


def format_recovered() -> str:
    return '✅ Канарейка HH: разметка снова на месте. Авто-отклик всё ещё на паузе — сними кнопкой или /hh_on.'


def format_modal_alert(vacancy_url, snapshot: str) -> str:
    return f'⚠️ HH поменял разметку: нет «поле сопроводительного письма» (форма отклика)\n{_PAUSE}\nВакансия: {vacancy_url}' + (f'\nСкриншот: {snapshot}' if snapshot else '')


def vacancy_page_flags(body_text: str) -> tuple[bool, bool]:
    missing = re.search(r'\b(?:такой\s+страницы\s+нет|страница\s+не\s+найдена|вакансия\s+удалена)\b', body_text, re.I)
    archived = re.search(r'\b(?:вакансия\s+в\s+архиве|вакансия\s+закрыта|больше\s+не\s+принимает\s+отклики)\b', body_text, re.I)
    return bool(missing), bool(archived)


def pick_run_time(now: datetime, last_run_date: str | None, hours: list[int], rng) -> datetime:
    start = now.replace(hour=0, minute=0, second=0, microsecond=0) + timedelta(hours=hours[0])
    end = now.replace(hour=0, minute=0, second=0, microsecond=0) + timedelta(hours=hours[1])
    if last_run_date == now.date().isoformat() or now >= end:
        start += timedelta(days=1)
        end += timedelta(days=1)
    start = max(start, now)
    return start + timedelta(seconds=rng.uniform(0, (end - start).total_seconds()))


def should_retry(report_status) -> bool:
    return report_status == 'inconclusive'


def run_stamp(now) -> str:
    return now.strftime('%Y%m%d-%H%M')


def runs_to_delete(dir_names: list[str], keep: int) -> list[str]:
    names = sorted(n for n in dir_names if re.fullmatch(r'canary_\d{8}-\d{4}', n))
    return names[:-keep] if keep > 0 else names
