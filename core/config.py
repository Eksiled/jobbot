"""Загрузка и валидация конфигов.

- Секреты (.env)      -> pydantic-settings (класс Settings)
- Параметры (config.yaml) -> pydantic-модели (класс Config)
- Локальный профиль кандидата -> свободная структура, валидируем мягко

Всё остальное в проекте импортирует отсюда: `from core.config import load_app`.
"""
from __future__ import annotations

import logging
import math
import os
import tempfile
from datetime import UTC, datetime
from pathlib import Path, PureWindowsPath
from typing import Annotated, Any, Literal
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import yaml
from pydantic import (
    AfterValidator,
    BaseModel,
    Field,
    field_validator,
    model_validator,
)
from pydantic_settings import BaseSettings, SettingsConfigDict

from core import letter_build as lb
from core.catalog import DEFAULT_EMPLOYER_HOSTS

PROJECT_ROOT = Path(__file__).resolve().parent.parent
CONFIG_DIR = PROJECT_ROOT / "config"
DB_PATH = PROJECT_ROOT / "data" / "db.sqlite"
CONFIG_PATH = CONFIG_DIR / "config.yaml"
PROFILE_PATH = CONFIG_DIR / "profile.yaml"
ENV_PATH = PROJECT_ROOT / ".env"
# Файл сессии Telethon (Telethon сам допишет .session). Общий для login.py и мониторинга.
TG_SESSION_PATH = PROJECT_ROOT / "data" / "jobbot"


# --------------------------- Секреты (.env) ---------------------------
class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=str(ENV_PATH),
        env_file_encoding="utf-8",
        extra="ignore",
        case_sensitive=False,
    )

    anthropic_api_key: str = ""
    gemini_api_key: str = ""
    deepseek_api_key: str = ""

    tg_api_id: int = 0
    tg_api_hash: str = ""
    tg_phone: str = ""

    tg_bot_token: str = ""
    owner_tg_id: int = 0

    tgstat_token: str = ""   # legacy: TGStat больше не используется (заменён нативным /similar)

    @field_validator("tg_api_id", "owner_tg_id", mode="before")
    @classmethod
    def _empty_to_zero(cls, v: Any) -> Any:
        # пустое значение в .env -> 0 (иначе pydantic не сможет привести "" к int)
        if v is None or (isinstance(v, str) and v.strip() == ""):
            return 0
        return v


# --------------------------- Параметры (config.yaml) ---------------------------
class AutopilotCfg(BaseModel):
    hh: bool = False
    tg_outreach: bool = False
    linkedin: bool = False
    tg_outreach_mode: Literal['off', 'shadow', 'on'] = 'off'


class GeneralCfg(BaseModel):
    timezone: str = "UTC"
    relocation_penalty: int = Field(15, ge=0, le=100)
    language_cap: int = Field(30, ge=0, le=100)
    autopilot: AutopilotCfg = Field(default_factory=AutopilotCfg)


class ModelsCfg(BaseModel):
    deepseek_low_balance_usd: float = Field(default=2.0, ge=0)
    provider: str = "ollama"              # ollama (локально) | anthropic (облако)
    generation: str = "qwen2.5:7b"        # для провайдера: модель генерации
    relevance: str = "qwen2.5:7b"         # модель фильтра релевантности
    ollama_host: str = "http://localhost:11434"
    request_timeout_sec: float = Field(default=60, gt=0)  # cloud request timeout
    connect_timeout_sec: float = Field(default=5, gt=0)
    request_attempts: int = Field(default=3, ge=1)  # total cloud attempts
    retry_pauses_sec: list[float] = Field(default_factory=lambda: [2, 6])
    ollama_timeout_sec: float = Field(default=300, gt=0)  # local cold load

    @field_validator("retry_pauses_sec")
    @classmethod
    def _validate_retry_pauses(cls, values: list[float]) -> list[float]:
        if any(not value >= 0 for value in values):
            raise ValueError("retry pauses must be nonnegative")
        return values


_GLOBAL_KEYWORDS_WARNED = False


class NegationCfg(BaseModel):
    """#158: forbidden words (profile role_exclude, global stop words) under negation are
    not a reject: «без массового подбора», «cold calling not required». Matcher —
    core.text_match.match_negated; markers and exceptions are language data, not logic."""
    before: list[str] = Field(default_factory=lambda: [
        'без', 'не', 'нет', 'ни', 'никаких', 'никакого', 'никакой', 'никакие',
        # owner decision 14.11 «Га»: «Не нужен массовый подбор» (window 0 needs the whole phrase)
        'не нужен', 'не нужна', 'не нужно', 'не нужны', 'не требуется', 'не требуются',
        'no', 'not', 'non', 'without', 'never', 'not required', 'not needed'])
    after: list[str] = Field(default_factory=lambda: [
        'не нужен', 'не нужна', 'не нужно', 'не нужны', 'не требуется', 'не требуются',
        'не будет', 'нет', 'not required', 'not needed', 'not expected'])
    # Look like negation but are not: «не только массовый подбор», «без опыта массового подбора».
    exceptions: list[str] = Field(default_factory=lambda: [
        'не только', 'не просто', 'не менее', 'не более', 'не меньше', 'не больше', 'не ниже',
        'без опыта', 'нет опыта', 'not only', 'not just', 'no less', 'no more', 'not less',
        'without experience', 'no experience'])
    # Owner decision 14.11 (#158, «3б»): negation only right next to the match —
    # «без массового», «не массовый» (0 words); after it — within the same noun group:
    # «массовый подбор не нужен» (1 word: the rest of the phrase), but not
    # «массовый подбор опыт не нужен» (the marker negates another noun).
    # «Да»: the after-window applies only to a one-word forbidden element; a phrase
    # («mass hiring») is already the whole noun group -> after-window 0
    # («Mass hiring experience not required» stays a reject).
    before_gap_words: int = Field(default=0, ge=0)   # words allowed between a `before` marker and the match
    after_gap_words: int = Field(default=1, ge=0)    # one-word element: words between the match and an `after` marker


class TgFilterCfg(BaseModel):
    # Deprecated 14.11 (#148 п.2): ключи keyword-гейта — только Profile.filter_keywords;
    # поле оставлено, чтобы грузился старый YAML (непустое — WARNING один раз); ignored.
    keywords: list[str] = Field(default_factory=list)
    stop_words: list[str] = Field(default_factory=list)
    # Deprecated 14.11 (#148 п.2): нецелевые роли — только Profile.role_exclude; поле
    # оставлено для старого YAML (непустое — WARNING один раз); ignored.
    role_exclude: list[str] = Field(default_factory=list)
    # Negation rules of the keyword gate (TG, discovery, HH): role_exclude and stop words.
    negation: NegationCfg = Field(default_factory=NegationCfg)
    use_llm: bool = True
    llm_on_keyword_match_only: bool = True
    require_remote: bool = False       # Deprecated (#148 п.5); retained for old YAML.

    @model_validator(mode='after')
    def _warn_deprecated_keywords(self):
        global _GLOBAL_KEYWORDS_WARNED
        if (self.keywords or self.role_exclude) and not _GLOBAL_KEYWORDS_WARNED:
            _GLOBAL_KEYWORDS_WARNED = True
            logging.getLogger(__name__).warning(
                'tg_monitor.filter.keywords / role_exclude are deprecated and ignored; '
                'move them to the profile fields filter_keywords / role_exclude')
        return self


class TgMonitorCfg(BaseModel):
    call_timeout_seconds: float = Field(default=90, gt=0)  # выше порога авто-сна Telethon на FloodWait (60 с)
    reconnect_timeout_seconds: float = Field(default=60, gt=0)
    reconnect_alert_after_failures: int = Field(default=2, ge=1)
    pulse_alert_minutes: int = Field(default=15, ge=5)
    backfill_max_hours: int = Field(default=72, ge=1)
    backfill_scan_limit: int = Field(default=300, ge=1, le=1000)
    retry_interval_minutes: int = Field(default=20, ge=1)
    retry_max_attempts: int = Field(default=5, ge=1)
    retry_max_age_hours: int = Field(default=48, ge=1)
    channels: list[str] = Field(default_factory=list)
    digest_chat: str = ""
    filter: TgFilterCfg = Field(default_factory=TgFilterCfg)
    min_match_score: int = 0
    low_info_cap: int = Field(default=30, ge=0, le=100)  # B87: потолок без компании и деталей роли
    sender_resolve_daily_cap: int = Field(default=20, ge=0)


def _validate_float_pair(v: list[float]) -> list[float]:
    if len(v) != 2 or v[0] < 0 or v[0] > v[1]:
        raise ValueError("ожидается [min, max], где 0 <= min <= max")
    return v


FloatPair = Annotated[list[float], AfterValidator(_validate_float_pair)]


class TgResolveCfg(BaseModel):
    """Единый гейт резолвов Telegram (#7, `core/resolve_gate.py`): один замок на процесс для ВСЕХ мест
    (discovery, онборд каналов, мониторинг, аутрич). Источники сверх этого держат свои под-лимиты
    (`discovery.screen_resolve_daily_cap`, `tg_monitor.sender_resolve_daily_cap`, `discovery.startup_resolve_cap`)."""
    gap_seconds: FloatPair = Field(default_factory=lambda: [2.0, 4.0])   # случайная пауза между любыми двумя резолвами
    daily_cap: int = Field(default=150, ge=1)             # общий бюджет резолвов в сутки (все источники)
    # Часть бюджета, которую фон не трогает: ручной аутрич («Написать») не должен упереться в потолок из-за discovery.
    interactive_reserve: int = Field(default=30, ge=0)
    # Таймаут сетевого вызова под замком гейта: зависший get_entity не должен держать резолвы всех мест. Таймаут = transient.
    call_timeout_seconds: float = Field(default=30.0, gt=0)
    # Аутрич-автопилот: транзиентные сбои резолва ОДНОЙ вакансии — не более N раз, между попытками растущая пауза (base·2^n, мин).
    vacancy_retry_limit: int = Field(default=3, ge=1)
    vacancy_retry_base_minutes: int = Field(default=30, ge=1)

    @model_validator(mode="after")
    def _reserve_below_cap(self):
        if self.interactive_reserve >= self.daily_cap:
            raise ValueError("tg_resolve.interactive_reserve должен быть меньше daily_cap")
        return self


class HhSearchCfg(BaseModel):
    text: str = ""
    area: int | list[int] | None = None   # код(ы) региона/страны HH; список = несколько
    professional_role: list[int] = Field(default_factory=list)  # ID ролей HH (точный фильтр)
    salary: int | None = None
    experience: str | None = None
    employment: str | None = None
    schedule: str | None = None  # Deprecated (#148 п.5); retained for old YAML.
    order_by: str = "publication_time"    # сортировка выдачи HH: свежие сверху (дефицит квоты — на свежие)
    extra_params: dict[str, Any] = Field(default_factory=dict)


def _validate_pair(v: list[int]) -> list[int]:
    if len(v) != 2 or v[0] > v[1]:
        raise ValueError("ожидается [min, max], где min <= max")
    return v


# Пара [min, max] с валидацией (задержки, рабочие часы).
IntPair = Annotated[list[int], AfterValidator(_validate_pair)]


class LinkedInCfg(BaseModel):
    enabled: bool = False
    source: str = 'guest'
    queries: list[str] = Field(default_factory=list)
    append_remote: bool = True
    min_match_score: int = Field(70, ge=0, le=100)
    locations: list[str] = Field(default_factory=list)
    location_names: dict[str, str] = Field(default_factory=lambda: {
        'EU': 'European Union', 'UAE': 'United Arab Emirates', 'Georgia': 'Tbilisi, Georgia',
        'Armenia': 'Yerevan, Armenia',
    })
    posted_within: str | None = None
    interval_hours: float = Field(8, gt=0)
    hours: IntPair = Field(default_factory=lambda: [9, 23])
    max_pages: int = Field(6, ge=1, le=20)
    pages_per_query: int = Field(1, ge=1, le=5)
    max_details: int = Field(15, ge=1, le=50)
    request_pause: IntPair = Field(default_factory=lambda: [6, 12])
    backoff_steps_hours: list[Annotated[float, Field(gt=0, allow_inf_nan=False)]] = Field(
        default_factory=lambda: [2, 4, 8], min_length=1,
    )
    max_pending: int = Field(45, ge=1)
    pending_stale_days: float = Field(3, gt=0)
    max_age_days: int = 14
    max_attempts: int = Field(3, ge=1)
    max_llm_errors: int = Field(6, ge=1)
    # B97: повтор вакансии в другой стране (core/repeat_rule.py)
    dedup_window_days: float = Field(7, gt=0)
    dedup_text_words: int = Field(60, ge=8)
    dedup_min_words: int = Field(8, ge=1)
    dedup_text_overlap: float = Field(0.8, gt=0, le=1)
    proxy: str | None = None  # Reserved for a future browser source; unused by guest.


class HabrCfg(BaseModel):
    enabled: bool = True   # #186: по умолчанию вкл; ручное «false» в data/overrides.yaml уважается
    base_url: str = "https://career.habr.com"
    interval_hours: float = Field(6, gt=0)
    hours: IntPair = Field(default_factory=lambda: [9, 23])
    per_page: int = Field(25, ge=1, le=100)
    max_pages: int = Field(4, ge=1, le=20)
    max_details: int = Field(15, ge=1, le=50)
    request_pause: IntPair = Field(default_factory=lambda: [4, 9])
    max_age_days: int = 14
    max_attempts: int = Field(3, ge=1)
    max_llm_errors: int = Field(6, ge=1)
    divisions: list[str] = Field(default_factory=list)


class AtsCfg(BaseModel):
    enabled: bool = False
    feeds: list[str] = Field(default_factory=lambda: ['himalayas', 'jobicy'])
    interval_hours: float = Field(6, gt=0)
    hours: IntPair = Field(default_factory=lambda: [9, 23])
    request_pause: IntPair = Field(default_factory=lambda: [4, 9])
    max_requests_per_day: int = Field(80, ge=1)
    himalayas_max_queries: int = Field(6, ge=1, le=20)
    himalayas_max_pages: int = Field(2, ge=1, le=5)
    jobicy_count: int = Field(100, ge=1, le=100)
    jobicy_max_pages: int = Field(3, ge=1, le=10)
    max_details: int = Field(15, ge=1, le=50)
    max_age_days: int = 14
    max_attempts: int = Field(3, ge=1)
    max_llm_errors: int = Field(6, ge=1)
    backoff_steps_hours: list[Annotated[float, Field(gt=0, allow_inf_nan=False)]] = Field(
        default_factory=lambda: [2, 4, 8], min_length=1,
    )
    dedup_window_days: float = Field(14, gt=0)
    dedup_text_words: int = Field(60, ge=8)
    dedup_min_words: int = Field(8, ge=1)
    dedup_text_overlap: float = Field(0.8, gt=0, le=1)
    region_aliases: dict[str, list[str]] = Field(default_factory=lambda: {
        'europe': ['EU'], 'emea': ['EU', 'MENA'],
    })
    anywhere_words: list[str] = Field(default_factory=lambda: ['anywhere', 'worldwide', 'global', 'remote'])


class HhCfg(BaseModel):
    browser_locale: str = ""
    browser_timezone: str = ""

    @field_validator('browser_timezone')
    @classmethod
    def validate_browser_timezone(cls, value):
        value = value.strip()
        if value:
            try:
                ZoneInfo(value)
            except (ZoneInfoNotFoundError, ValueError):
                logging.getLogger(__name__).warning('Invalid HH browser timezone %r; using system timezone', value)
                return ''
        return value

    canary_enabled: bool = True
    canary_hours: IntPair = Field(default_factory=lambda: [10, 20])
    canary_keep_runs: int = Field(default=7, ge=1)

    @field_validator('canary_hours')
    @classmethod
    def validate_canary_hours(cls, value):
        if not 0 <= value[0] < value[1] <= 24:
            raise ValueError('canary_hours must satisfy 0 <= start < end <= 24')
        return value

    dedup_region_days: int = Field(default=14, ge=0)
    base_url: str = "https://hh.ru"
    search: HhSearchCfg = Field(default_factory=HhSearchCfg)
    stop_words: list[str] = Field(default_factory=list)
    daily_limit: int = 20    # дневная квота АВТО-откликов бота (ручные на HH считаются отдельно)
    delay_seconds: IntPair = Field(default_factory=lambda: [15, 90])
    min_match_score: int = 0    # вакансии с match-скором ниже — пропускать (0 = показывать все)
    # --- Приоритет откликов при дневной квоте: ранжирование свежесть×мэтч + «горящая» ---
    vacancy_max_age_days: int = 14        # горизонт свежести: старше → freshness 0 (НЕ отсекаем жёстко, просто в конце)
    priority_match_weight: float = 0.6    # вес мэтча в приоритете показа
    priority_freshness_weight: float = 0.4  # вес свежести в приоритете показа
    hot_max_age_hours: int = 24           # «горящая»: не старше стольких часов
    hot_min_match: int = 70               # «горящая»: мэтч не ниже — мгновенный пинг в обход батча
    screen_enabled: bool = False   # фоновый скрининг: батчами искать мэтчи и слать карточки
    screen_batch: int = 12         # сколько вакансий просматривать за один батч (с джиттером)
    screen_pause_min: int = 30     # базовая пауза между батчами, минут (рандомизируется ×1..1.6)
    screen_hours: IntPair = Field(default_factory=lambda: [9, 23])  # скринить только в эти часы (локально)
    max_pages_per_pass: int = Field(default=5, ge=1, le=20)  # потолок страниц выдачи за проход скрининга
    page_delay_seconds: IntPair = Field(default_factory=lambda: [15, 45])  # пауза между страницами выдачи (анти-бан)
    stop_seen_share: float = Field(default=1.0, gt=0, le=1)  # доля уже виденных на странице, после которой стоп

    @field_validator('page_delay_seconds')
    @classmethod
    def validate_page_delay_seconds(cls, value):
        if min(value) < 1:
            raise ValueError('пауза между страницами должна быть не менее 1 секунды')
        return value

    nanny_enabled: bool = True             # HH-няня: читать статусы откликов (приглашения/отказы)
    nanny_every_hours: int = 4             # как часто няня проверяет страницу откликов
    nanny_max_pages: int = Field(default=6, ge=1)
    selectors_file: str = "part_hh/selectors.yaml"


class TgRepliesCfg(BaseModel):
    max_classify_failures: int = Field(default=3, ge=1)
    pre_ingest_grace_hours: int = Field(default=48, ge=0)
    enabled: bool = True
    every_hours: int = Field(default=3, ge=1)
    dialogs_limit: int = Field(default=300, ge=10)
    messages_per_dialog: int = Field(default=100, ge=1)
    delay_seconds: IntPair = Field(default_factory=lambda: [1, 3])


class TgAutopingCfg(BaseModel):
    """#116: авто-пинг молчащему рекрутёру. Не зависит от автопилота откликов: свой флаг, свои тихие часы."""
    enabled: bool = True                                 # решение владельца 17.11: работает сразу; выключатель — в «⚙️ Настройки TG»
    silence_days: float = Field(default=3, gt=0)         # «3б»
    max_pings: int = Field(default=1, ge=1)              # «1а» — один пинг на аутрич
    interval_min: int = Field(default=60, ge=1)
    daily_limit: int = Field(default=3, ge=0)
    quiet_start: int = Field(default=22, ge=0, le=23)    # тихие часы (как у автопилота)
    quiet_end: int = Field(default=9, ge=0, le=23)
    max_chars: int = Field(default=80, ge=10)            # кодовая проверка фразы нейросети
    # запасные фразы по языку аутрича (если у профиля нет своих `ping_phrases`); ротация по кругу. Без тире (маркер нейросети)
    fallback_phrases: dict[str, list[str]] = Field(default_factory=lambda: {
        "ru": ["Добрый день! Актуально?", "Актуально?", "Пинг", "Напоминаю о себе, вакансия ещё актуальна?"],
        "en": ["Hi! Is this still relevant?", "Still relevant?", "Ping", "Just a quick reminder about my message, is the role still open?"]})


class TgOutreachCfg(BaseModel):
    replies: TgRepliesCfg = Field(default_factory=TgRepliesCfg)
    autoping: TgAutopingCfg = Field(default_factory=TgAutopingCfg)
    daily_limit: int = 15
    delay_seconds: IntPair = Field(default_factory=lambda: [120, 600])
    autopilot_min_match: int = Field(default=80, ge=0, le=100)
    shadow_min_match: int = Field(default=70, ge=0, le=100)
    autopilot_min_salary_rub: int | None = None
    autopilot_min_salary_usd: int | None = None
    autopilot_interval_min: int = Field(default=20, ge=1)
    autopilot_daily_limit: int = Field(default=4, ge=0)
    autopilot_quiet_start: int = Field(default=22, ge=0, le=23)
    autopilot_quiet_end: int = Field(default=9, ge=0, le=23)
    autopilot_style_notice_hours: int = Field(default=24, ge=1)  # how often to say «autopilot idle: style not approved»
    shadow_silence_days: int = Field(default=3, ge=1)
    shadow_window_days: int = Field(default=7, ge=1)
    shadow_min_samples: int = Field(default=10, ge=1)
    shadow_target: float = Field(default=0.9, gt=0, le=1)


class DiscoveryCfg(BaseModel):
    """Авторасширение пула каналов (снежный ком + «похожие каналы» через /similar)."""
    enabled: bool = True
    snowball: bool = True                 # собирать упомянутые/форварднутые каналы из потока
    min_subscribers: int = 500            # флор авто-добавления: мельче — не 'auto', а в 'review'
    screen_posts: int = 30                # сколько последних постов анализировать (выборка стабильнее)
    # Фоновое авторасширение пула: тихо чекает похожие/кандидатов и САМ добавляет годные.
    auto_enabled: bool = True             # фоновый discovery без аппрувов
    auto_interval_min: int = 20           # тик цикла, минут (= и пауза между авто-добавлениями)
    auto_daily_cap: int = 0               # дневной лимит авто-добавлений (0 = без лимита)
    screen_per_tick: int = 8              # сколько кандидатов просвечивать за тик (резолв юзернеймов flood-лимитится — щадяще)
    screen_hashed_per_tick: int = Field(default=8, ge=0)  # лимит кандидатов с сохранённым peer
    screen_resolve_daily_cap: int = Field(default=20, ge=1)  # общий бюджет резолвов кандидатов/сутки
    # #178: после стольких transient-сбоев резолва юзернейма кандидат -> invalid (не жжём бюджет вечно)
    resolve_fail_limit: int = Field(default=3, ge=1)
    # Анти-флуд держат: интервал между подписками (auto_interval_min) + авто-бэкофф по FloodWait.
    similar_source_cap: int = Field(default=5, ge=1)
    similar_every_hours: int = 6          # как часто обновлять «похожие каналы»
    # Авто-пруннинг: убирать из пула каналы без вакансий по профилям дольше prune_days (продан/затих).
    prune_enabled: bool = True
    prune_days: float = 17.5              # 2.5 недели без релевантных постов -> удалить
    prune_every_hours: int = 24           # как часто проверять пул на пруннинг
    max_candidates: int = 150             # верхняя граница выборки кандидатов из БД
    manual_screen_cap: int = 25           # /new_channels: предел резолвов за ручной прогон (анти-флуд)
    startup_resolve_cap: int = 10         # старт: предел точечных резолвов каналов НЕ из диалогов (анти-флуд)
    screen_delay_seconds: IntPair = Field(default_factory=lambda: [2, 5])
    # --- Discovery v2: ценность-за-хит + два тира (auto / review / skip) ---
    value_relevant_min: int = 1           # МИНИМУМ вакансий по профилям, чтобы канал вообще имел ценность (нет хитов → нет ценности, домен/размер не спасают)
    value_relevant_full: int = 5          # столько вакансий по профилям в выборке → полный балл релевантности (0..60)
    value_domain_full: int = 3            # informational only since B85 — not used in score
    value_size_full: int = 50000          # подписчиков на «полный» размер-балл (лог-шкала, 0..10)
    auto_add_min_score: float = 55.0      # скор ≥ этого → тир 'auto' (авто-добавление)
    review_min_score: float = 30.0        # скор в [review, auto) → тир 'review' (очередь ревью); ниже → skip
    auto_add_delay_seconds: IntPair = Field(default_factory=lambda: [8, 20])  # пауза между подписками (join бан-чувствителен)
    manual_add_cap: int = 5               # /new_channels: сколько 'auto'-каналов добавить за ручной прогон
    # Целевые домены (крипто/финтех/HFT и web3) повышают ценность;
    # iGaming/gambling/affiliate нейтральны.
    value_domain_keywords: list[str] = Field(default_factory=lambda: [
        "crypto", "web3", "blockchain", "defi", "nft", "fintech", "hft",
        "high-frequency", "high frequency",   # обе формы: дефисная и пробельная (HFT — топ-цель)
        "крипт", "блокчейн", "финтех",
    ])


class OnboardCfg(BaseModel):
    enabled: bool = True
    # #164: сколько дней ждать одобрения заявки до перехода на чтение без подписки.
    request_wait_days: int = Field(default=7, ge=1)
    # #150 К3: напоминание о брошенной анкете — через сколько часов тишины, как часто проверять (тихие часы — tg_outreach.autopilot_quiet_*).
    remind_after_hours: int = Field(default=24, ge=1)
    remind_check_minutes: int = Field(default=30, ge=1)
    aggregator_streak: int = Field(default=5, ge=1)
    aggregator_allow_channels: list[str] = Field(default_factory=list)
    employer_link_hosts: list[str] = Field(default_factory=lambda: list(DEFAULT_EMPLOYER_HOSTS))
    aggregator_neutral_hosts: list[str] = Field(default_factory=list)

    @field_validator('aggregator_neutral_hosts')
    @classmethod
    def normalize_aggregator_neutral_hosts(cls, value):
        return [host.strip().lower().removeprefix('www.').rstrip('/') for host in value]

    @property
    def aggregator_link_hosts(self) -> list[str]:
        return self.employer_link_hosts + self.aggregator_neutral_hosts

    @field_validator('aggregator_allow_channels')
    @classmethod
    def normalize_aggregator_allow_channels(cls, value):
        return [name.strip().lstrip('@').lower() for name in value]
    # Доля job-постов среди просмотренных, ниже — direction=other.
    direction_min_job_share: float = Field(default=0.3, ge=0, le=1)
    # Стартовый набор /channels (#153) и стартовые каналы после анкеты (#150 К6): целевых каналов на каждое направление профилей +
    # общих (purpose_direction=mixed) на всех; нехватка целевых добавляется к общим.
    starter_targeted: int = Field(default=10, ge=0)
    starter_general: int = Field(default=20, ge=0)
    # #150 К6: попыток вступить в стартовый канал при временных сбоях; после — только чтение.
    starter_join_max_attempts: int = Field(default=3, ge=1)
    # #150 К6 (1а): сколько неудачных попыток подключить стартовый канал на чтение ждём,
    # прежде чем вступать в остальные каналы того же набора.
    starter_read_wait_attempts: int = Field(default=3, ge=1)
    # Чат с меньшим числом просмотренных постов — метка ненадёжна, в конец очереди.
    weak_label_min_posts: int = Field(default=5, ge=0)
    daily_cap: int = Field(default=30, ge=1, le=60)
    tick_minutes: int = 40
    tick_jitter_minutes: int = 10
    pull_interval_min: int = 30
    pull_first_hours: int = 24
    pull_read_limit: int = 50
    spam_cutoff: float = 0.5
    # Проверка каналов, на которые пользователь уже подписан.
    existing_job_words: list[str] = Field(default_factory=lambda: [
        'вакансия', 'вакансии', 'вакансий', 'вакан*', 'работа', 'работу',
        'job', 'jobs', 'hiring', 'vacancy', 'vacancies', 'career', 'careers',
        'удаленка', 'удалёнка', 'remote', 'найм', 'рекрутинг', 'hr'])
    existing_read_posts: int = Field(default=30, ge=5, le=100)
    existing_min_posts: int = Field(default=5, ge=1)
    existing_delay_seconds: IntPair = Field(default_factory=lambda: [20, 60])
    existing_max_attempts: int = Field(default=3, ge=1)
    existing_pending_backoff_max_minutes: int = Field(default=720, ge=1)
    existing_pending_max_attempts: int = Field(default=5, ge=1)
    existing_daily_cap: int = Field(default=100, ge=1)
    liveness_active_days: int = Field(default=30, ge=1)
    liveness_recent_days: int = Field(default=90, ge=1)

    @model_validator(mode='after')
    def validate_liveness_days(self):
        if self.liveness_active_days > self.liveness_recent_days:
            raise ValueError('liveness active days must not exceed recent days')
        return self

    @field_validator('existing_delay_seconds')
    @classmethod
    def validate_existing_delay(cls, value):
        if value[0] < 0:
            raise ValueError('existing delay must be nonnegative')
        return value

    cleanup_delay_seconds: IntPair = Field(default_factory=lambda: [5, 15])
    pull_delay_seconds: IntPair = Field(default_factory=lambda: [2, 5])
    pull_max_requests_per_min: float = Field(default=3.0, gt=0)
    pull_prune_days: float = Field(default=14, gt=0)


class PostSearchDiscoveryCfg(BaseModel):
    enabled: bool = False
    queries: list[str] = Field(default_factory=list)
    daily_queries: int = Field(default=10, ge=1, le=100)
    run_hour_local: int = Field(default=11, ge=0, le=23)
    jitter_minutes: int = Field(default=40, ge=0, le=180)
    max_age_days: int = Field(default=60, ge=1)
    max_pages: int = Field(default=30, ge=1, le=100)
    page_delay_seconds: IntPair = Field(default_factory=lambda: [3, 8])
    preview_cap: int = Field(default=20, ge=0, le=100)
    card_max: int = Field(default=10, ge=1, le=10)
    min_hr_share: float = Field(default=0.15, ge=0, le=1)
    max_ad_share: float = Field(default=0.5, ge=0, le=1)
    max_silence_days: int = Field(default=30, ge=1)
    @field_validator('page_delay_seconds')
    @classmethod
    def validate_page_delay(cls, value):
        if value[0] < 0:
            raise ValueError('page delay must be nonnegative')
        return value


class HashtagDiscoveryCfg(BaseModel):
    enabled: bool = False
    tags: list[str] = Field(default_factory=lambda: [
        'вакансия', 'вакансии', 'vacancy', 'job', 'hiring', 'remote',
        'удаленка', 'работа', 'рекрутер', 'hr', 'cryptojobs', 'web3jobs'])
    pages_per_run: int = Field(default=5, ge=1, le=20)
    interval_hours: float = Field(default=2, gt=0)
    interval_jitter_minutes: int = Field(default=20, ge=0)
    page_delay_seconds: IntPair = Field(default_factory=lambda: [20, 40])
    daily_call_cap: int = Field(default=60, ge=1, le=200)
    min_views: int = 20
    broadcast_min_channels: int = Field(default=3, ge=1)
    min_job_signal: int = Field(default=1, ge=0)
    target_direction: str | None = 'hr'
    # tags always controls target_direction; direction_tags supplies other directions.
    direction_tags: dict[str, list[str]] = Field(default_factory=lambda: {
        'product': ['productmanager', 'product_manager', 'projectmanager', 'project_manager',
                    'pm', 'продакт', 'проджект', 'hrtech']})
    direction_weights: dict[str, float] = Field(default_factory=lambda: {'hr': 0.6, 'product': 0.4})
    auto_enqueue_daily_cap: int = Field(default=25, ge=0, le=100)

    @field_validator('target_direction')
    @classmethod
    def validate_target_direction(cls, value):
        from core.direction import DIRECTIONS

        if value is not None and (value not in DIRECTIONS or value in ('other', 'mixed')):
            raise ValueError('target_direction must be a concrete supported direction')
        return value

    @field_validator('direction_tags', 'direction_weights')
    @classmethod
    def validate_directions(cls, value, info):
        from core.direction import MARKERS

        if any(key not in MARKERS for key in value):
            raise ValueError('unsupported direction')
        if info.field_name == 'direction_weights' and any(not math.isfinite(v) or v <= 0 for v in value.values()):
            raise ValueError('direction weights must be positive and finite')
        return value


def _validate_cv_path(value: str) -> str:
    if value and (Path(value).is_absolute() or PureWindowsPath(value).root
                  or PureWindowsPath(value).drive or ".." in PureWindowsPath(value).parts
                  or ".." in Path(value).parts):
        raise ValueError("Путь к CV должен быть относительным и не содержать '..'")
    return value


class ResumeBinding(BaseModel):
    """Привязка одного HH-резюме к profile-файлу (вариант «профиль-на-резюме»)."""
    key: str = Field(min_length=1)       # идентификатор резюме (lead/project), непустой
    title: str                           # имя для кнопок бота
    profile: str = Field(min_length=1)   # YAML-файл профиля относительно корня проекта
    cv_path: str = ""                    # CV относительно корня проекта
    hh_title: str = ""                   # точное название в поповере отклика HH (для Playwright)
    hh_id: str = ""                      # id резюме на HH (опционально)
    professional_role: list[int] = Field(default_factory=list)
    min_match_score: int | None = None

    _cv_path_validator = field_validator("cv_path")(_validate_cv_path)

    @field_validator("key")
    @classmethod
    def _validate_key(cls, value: str) -> str:
        if len(value.encode("utf-8")) > 32 or ":" in value or any(char.isspace() for char in value):
            raise ValueError("key must be at most 32 UTF-8 bytes and contain no colons or whitespace")
        return value


class AnomaliesCfg(BaseModel):
    enabled: bool = True
    min_scanned: int = Field(default=10, ge=1)
    consecutive_days: int = Field(default=2, ge=1)


class MetricsCfg(BaseModel):
    daily_summary_enabled: bool = True
    daily_summary_time: str = "09:30"

    @field_validator("daily_summary_time")
    @classmethod
    def _validate_daily_summary_time(cls, value: str) -> str:
        import re
        if not re.fullmatch(r"(?:[01][0-9]|2[0-3]):[0-5][0-9]", value):
            raise ValueError("daily_summary_time must be HH:MM")
        return value

    no_reaction_days: int = Field(default=3, ge=1)
    no_reaction_since: str = "2026-11-01T00:00:00+00:00"

    @field_validator("no_reaction_since")
    @classmethod
    def _validate_no_reaction_since(cls, value: str) -> str:
        if value:
            dt = datetime.fromisoformat(value)
            dt = dt.replace(tzinfo=UTC) if dt.tzinfo is None else dt.astimezone(UTC)
            return dt.isoformat()
        return value


class VoiceCfg(BaseModel):
    """Limits for a writing sample of the manner step (see core.voice.check_sample)."""
    min_chars: int = Field(default=200, ge=0)
    min_words: int = Field(default=30, ge=0)
    max_chars: int = Field(default=3000, gt=0)
    min_letter_share: float = Field(default=0.5, ge=0, le=1)
    duplicate_ratio: float = Field(default=0.85, ge=0, le=1)

    @model_validator(mode="after")
    def validate_lengths(self):
        if self.min_chars >= self.max_chars:
            raise ValueError("min_chars must be less than max_chars")
        return self

    def sample_limits(self):
        from core.voice import SampleLimits
        return SampleLimits(self.max_chars, self.min_letter_share, self.duplicate_ratio,
                            self.min_chars, self.min_words)


# --------------------------- Скоринг v2 (веса считает код) ---------------------------
_EU_COUNTRIES = [
    "Austria", "Belgium", "Bulgaria", "Croatia", "Cyprus", "Czechia", "Denmark", "Estonia", "Finland",
    "France", "Germany", "Greece", "Hungary", "Ireland", "Italy", "Latvia", "Lithuania", "Luxembourg",
    "Malta", "Netherlands", "Poland", "Portugal", "Romania", "Slovakia", "Slovenia", "Spain", "Sweden",
]

# Стандартные короткие английские названия стран (+ канонические цели алиасов, например «UAE»).
_KNOWN_COUNTRIES = [
    "Afghanistan", "Albania", "Algeria", "Andorra", "Angola", "Antigua and Barbuda", "Argentina", "Armenia",
    "Australia", "Austria", "Azerbaijan", "Bahamas", "Bahrain", "Bangladesh", "Barbados", "Belarus", "Belgium",
    "Belize", "Benin", "Bhutan", "Bolivia", "Bosnia and Herzegovina", "Botswana", "Brazil", "Brunei", "Bulgaria",
    "Burkina Faso", "Burundi", "Cabo Verde", "Cambodia", "Cameroon", "Canada", "Central African Republic", "Chad",
    "Chile", "China", "Colombia", "Comoros", "Congo", "Costa Rica", "Croatia", "Cuba", "Cyprus",
    "Czechia", "Democratic Republic of the Congo", "Denmark", "Djibouti", "Dominica", "Dominican Republic",
    "Ecuador", "Egypt", "El Salvador", "Equatorial Guinea", "Eritrea", "Estonia", "Eswatini", "Ethiopia", "Fiji",
    "Finland", "France", "Gabon", "Gambia", "Georgia", "Germany", "Ghana", "Greece", "Grenada", "Guatemala",
    "Guinea", "Guinea-Bissau", "Guyana", "Haiti", "Honduras", "Hong Kong", "Hungary", "Iceland", "India",
    "Indonesia", "Iran", "Iraq", "Ireland", "Israel", "Italy", "Ivory Coast", "Jamaica", "Japan", "Jordan",
    "Kazakhstan", "Kenya", "Kiribati", "Kosovo", "Kuwait", "Kyrgyzstan", "Laos", "Latvia", "Lebanon", "Lesotho",
    "Liberia", "Libya", "Liechtenstein", "Lithuania", "Luxembourg", "Madagascar", "Malawi", "Malaysia", "Maldives",
    "Mali", "Malta", "Marshall Islands", "Mauritania", "Mauritius", "Mexico", "Micronesia", "Moldova", "Monaco",
    "Mongolia", "Montenegro", "Morocco", "Mozambique", "Myanmar", "Namibia", "Nauru", "Nepal", "Netherlands",
    "New Zealand", "Nicaragua", "Niger", "Nigeria", "North Korea", "North Macedonia", "Norway", "Oman", "Pakistan",
    "Palau", "Palestine", "Panama", "Papua New Guinea", "Paraguay", "Peru", "Philippines", "Poland", "Portugal",
    "Qatar", "Romania", "Russia", "Rwanda", "Saint Kitts and Nevis", "Saint Lucia",
    "Saint Vincent and the Grenadines", "Samoa", "San Marino", "Sao Tome and Principe", "Saudi Arabia", "Senegal",
    "Serbia", "Seychelles", "Sierra Leone", "Singapore", "Slovakia", "Slovenia", "Solomon Islands", "Somalia",
    "South Africa", "South Korea", "South Sudan", "Spain", "Sri Lanka", "Sudan", "Suriname", "Sweden",
    "Switzerland", "Syria", "Taiwan", "Tajikistan", "Tanzania", "Thailand", "Timor-Leste", "Togo", "Tonga",
    "Trinidad and Tobago", "Tunisia", "Turkey", "Turkmenistan", "Tuvalu", "UAE", "Uganda", "Ukraine",
    "United Kingdom", "United States", "Uruguay", "Uzbekistan", "Vanuatu", "Vatican City", "Venezuela", "Vietnam",
    "Yemen", "Zambia", "Zimbabwe",
]

# Варианты написания → каноническое название (сравнение без учёта регистра, обе стороны).
_COUNTRY_ALIASES = {
    "Latin America": "LATAM", "LatAm": "LATAM", "Asia-Pacific": "APAC", "Asia Pacific": "APAC",
    "Middle East and North Africa": "MENA",
    "United Arab Emirates": "UAE", "U.A.E.": "UAE", "Emirates": "UAE",
    "USA": "United States", "US": "United States", "U.S.": "United States", "U.S.A.": "United States",
    "United States of America": "United States",
    "UK": "United Kingdom", "U.K.": "United Kingdom", "Great Britain": "United Kingdom",
    "Britain": "United Kingdom",
    "Czech Republic": "Czechia", "Russian Federation": "Russia", "Turkiye": "Turkey", "Türkiye": "Turkey",
    "Republic of Korea": "South Korea", "Korea": "South Korea", "The Netherlands": "Netherlands",
    "Holland": "Netherlands", "Viet Nam": "Vietnam", "Republic of Cyprus": "Cyprus",
    "Cote d'Ivoire": "Ivory Coast", "Côte d'Ivoire": "Ivory Coast",
    "European Union": "EU",
}

# Questionnaire-only names: these must not enter vacancy-text matching.
_ONBOARD_COUNTRY_ALIASES = {
    "Афганистан": "Afghanistan", "Албания": "Albania", "Алжир": "Algeria", "Андорра": "Andorra",
    "Ангола": "Angola", "Антигуа и Барбуда": "Antigua and Barbuda", "Аргентина": "Argentina",
    "Армения": "Armenia", "Австралия": "Australia", "Австрия": "Austria", "Азербайджан": "Azerbaijan",
    "Багамы": "Bahamas", "Бахрейн": "Bahrain", "Бангладеш": "Bangladesh", "Барбадос": "Barbados",
    "Беларусь": "Belarus", "Белоруссия": "Belarus", "Бельгия": "Belgium", "Белиз": "Belize",
    "Бенин": "Benin", "Бутан": "Bhutan", "Боливия": "Bolivia", "Босния и Герцеговина": "Bosnia and Herzegovina",
    "Ботсвана": "Botswana", "Бразилия": "Brazil", "Бруней": "Brunei", "Болгария": "Bulgaria",
    "Буркина-Фасо": "Burkina Faso", "Бурунди": "Burundi", "Кабо-Верде": "Cabo Verde", "Камбоджа": "Cambodia",
    "Камерун": "Cameroon", "Канада": "Canada", "Центральноафриканская Республика": "Central African Republic",
    "Чад": "Chad", "Чили": "Chile", "Китай": "China", "Колумбия": "Colombia", "Коморы": "Comoros",
    "Конго": "Congo", "Коста-Рика": "Costa Rica", "Хорватия": "Croatia", "Куба": "Cuba", "Кипр": "Cyprus",
    "Чехия": "Czechia", "Чешская Республика": "Czechia", "Демократическая Республика Конго": "Democratic Republic of the Congo",
    "Дания": "Denmark", "Джибути": "Djibouti", "Доминика": "Dominica", "Доминикана": "Dominican Republic",
    "Доминиканская Республика": "Dominican Republic", "Эквадор": "Ecuador", "Египет": "Egypt",
    "Сальвадор": "El Salvador", "Экваториальная Гвинея": "Equatorial Guinea", "Эритрея": "Eritrea",
    "Эстония": "Estonia", "Эсватини": "Eswatini", "Эфиопия": "Ethiopia", "Фиджи": "Fiji",
    "Финляндия": "Finland", "Франция": "France", "Габон": "Gabon", "Гамбия": "Gambia",
    "Грузия": "Georgia", "Германия": "Germany", "Гана": "Ghana", "Греция": "Greece", "Гренада": "Grenada",
    "Гватемала": "Guatemala", "Гвинея": "Guinea", "Гвинея-Бисау": "Guinea-Bissau", "Гайана": "Guyana",
    "Гаити": "Haiti", "Гондурас": "Honduras", "Гонконг": "Hong Kong", "Венгрия": "Hungary",
    "Исландия": "Iceland", "Индия": "India", "Индонезия": "Indonesia", "Иран": "Iran", "Ирак": "Iraq",
    "Ирландия": "Ireland", "Израиль": "Israel", "Италия": "Italy", "Кот-д’Ивуар": "Ivory Coast",
    "Кот-д'Ивуар": "Ivory Coast", "Ямайка": "Jamaica", "Япония": "Japan", "Иордания": "Jordan",
    "Казахстан": "Kazakhstan", "Кения": "Kenya", "Кирибати": "Kiribati", "Косово": "Kosovo",
    "Кувейт": "Kuwait", "Кыргызстан": "Kyrgyzstan", "Киргизия": "Kyrgyzstan", "Лаос": "Laos",
    "Латвия": "Latvia", "Ливан": "Lebanon", "Лесото": "Lesotho", "Либерия": "Liberia", "Ливия": "Libya",
    "Лихтенштейн": "Liechtenstein", "Литва": "Lithuania", "Люксембург": "Luxembourg", "Мадагаскар": "Madagascar",
    "Малави": "Malawi", "Малайзия": "Malaysia", "Мальдивы": "Maldives", "Мали": "Mali", "Мальта": "Malta",
    "Маршалловы Острова": "Marshall Islands", "Мавритания": "Mauritania", "Маврикий": "Mauritius",
    "Мексика": "Mexico", "Микронезия": "Micronesia", "Молдова": "Moldova", "Молдавия": "Moldova",
    "Монако": "Monaco", "Монголия": "Mongolia", "Черногория": "Montenegro", "Марокко": "Morocco",
    "Мозамбик": "Mozambique", "Мьянма": "Myanmar", "Намибия": "Namibia", "Науру": "Nauru", "Непал": "Nepal",
    "Нидерланды": "Netherlands", "Голландия": "Netherlands", "Новая Зеландия": "New Zealand",
    "Никарагуа": "Nicaragua", "Нигер": "Niger", "Нигерия": "Nigeria", "Северная Корея": "North Korea",
    "Северная Македония": "North Macedonia", "Норвегия": "Norway", "Оман": "Oman", "Пакистан": "Pakistan",
    "Палау": "Palau", "Палестина": "Palestine", "Панама": "Panama", "Папуа — Новая Гвинея": "Papua New Guinea",
    "Парагвай": "Paraguay", "Перу": "Peru", "Филиппины": "Philippines", "Польша": "Poland",
    "Португалия": "Portugal", "Катар": "Qatar", "Румыния": "Romania", "Россия": "Russia", "РФ": "Russia",
    "Российская Федерация": "Russia", "Руанда": "Rwanda", "Сент-Китс и Невис": "Saint Kitts and Nevis",
    "Сент-Люсия": "Saint Lucia", "Сент-Винсент и Гренадины": "Saint Vincent and the Grenadines",
    "Самоа": "Samoa", "Сан-Марино": "San Marino", "Сан-Томе и Принсипи": "Sao Tome and Principe",
    "Саудовская Аравия": "Saudi Arabia", "Сенегал": "Senegal", "Сербия": "Serbia", "Сейшелы": "Seychelles",
    "Сьерра-Леоне": "Sierra Leone", "Сингапур": "Singapore", "Словакия": "Slovakia", "Словения": "Slovenia",
    "Соломоновы Острова": "Solomon Islands", "Сомали": "Somalia", "ЮАР": "South Africa",
    "Южно-Африканская Республика": "South Africa", "Южная Корея": "South Korea", "Южный Судан": "South Sudan",
    "Испания": "Spain", "Шри-Ланка": "Sri Lanka", "Судан": "Sudan", "Суринам": "Suriname",
    "Швеция": "Sweden", "Швейцария": "Switzerland", "Сирия": "Syria", "Тайвань": "Taiwan",
    "Таджикистан": "Tajikistan", "Танзания": "Tanzania", "Таиланд": "Thailand", "Тимор-Лешти": "Timor-Leste",
    "Того": "Togo", "Тонга": "Tonga", "Тринидад и Тобаго": "Trinidad and Tobago", "Тунис": "Tunisia",
    "Турция": "Turkey", "Туркменистан": "Turkmenistan", "Тувалу": "Tuvalu", "ОАЭ": "UAE", "Эмираты": "UAE",
    "Объединённые Арабские Эмираты": "UAE", "Уганда": "Uganda", "Украина": "Ukraine",
    "Великобритания": "United Kingdom", "Англия": "United Kingdom", "Британия": "United Kingdom",
    "США": "United States", "Штаты": "United States", "Америка": "United States",
    "Соединённые Штаты Америки": "United States", "Уругвай": "Uruguay", "Узбекистан": "Uzbekistan",
    "Вануату": "Vanuatu", "Ватикан": "Vatican City", "Венесуэла": "Venezuela", "Вьетнам": "Vietnam",
    "Йемен": "Yemen", "Замбия": "Zambia", "Зимбабве": "Zimbabwe",
    "ЕС": "EU", "Евросоюз": "EU", "Европейский союз": "EU", "Латинская Америка": "LATAM",
    "Азиатско-Тихоокеанский регион": "APAC", "Ближний Восток и Северная Африка": "MENA",
    # Short everyday names of the country groups (relocation answers like «Европа» or «Латам»).
    "Европа": "EU", "Europe": "EU", "Латам": "LATAM", "АТР": "APAC",
    "Ближний Восток": "MENA", "Middle East": "MENA",
}

# Russian display name of each known country (one per country, unlike the aliases above): the questionnaire
# the HH area lookup translates the selected country to its Russian area name.
_ONBOARD_COUNTRY_NAMES_RU = {
    "Afghanistan": "Афганистан", "Albania": "Албания", "Algeria": "Алжир", "Andorra": "Андорра", "Angola": "Ангола",
    "Antigua and Barbuda": "Антигуа и Барбуда", "Argentina": "Аргентина", "Armenia": "Армения",
    "Australia": "Австралия", "Austria": "Австрия", "Azerbaijan": "Азербайджан", "Bahamas": "Багамы",
    "Bahrain": "Бахрейн", "Bangladesh": "Бангладеш", "Barbados": "Барбадос", "Belarus": "Беларусь",
    "Belgium": "Бельгия", "Belize": "Белиз", "Benin": "Бенин", "Bhutan": "Бутан", "Bolivia": "Боливия",
    "Bosnia and Herzegovina": "Босния и Герцеговина", "Botswana": "Ботсвана", "Brazil": "Бразилия",
    "Brunei": "Бруней", "Bulgaria": "Болгария", "Burkina Faso": "Буркина-Фасо", "Burundi": "Бурунди",
    "Cabo Verde": "Кабо-Верде", "Cambodia": "Камбоджа", "Cameroon": "Камерун", "Canada": "Канада",
    "Central African Republic": "Центральноафриканская Республика", "Chad": "Чад", "Chile": "Чили", "China": "Китай",
    "Colombia": "Колумбия", "Comoros": "Коморы", "Congo": "Конго", "Costa Rica": "Коста-Рика", "Croatia": "Хорватия",
    "Cuba": "Куба", "Cyprus": "Кипр", "Czechia": "Чехия",
    "Democratic Republic of the Congo": "Демократическая Республика Конго", "Denmark": "Дания",
    "Djibouti": "Джибути", "Dominica": "Доминика", "Dominican Republic": "Доминиканская Республика",
    "Ecuador": "Эквадор", "Egypt": "Египет", "El Salvador": "Сальвадор",
    "Equatorial Guinea": "Экваториальная Гвинея", "Eritrea": "Эритрея", "Estonia": "Эстония", "Eswatini": "Эсватини",
    "Ethiopia": "Эфиопия", "Fiji": "Фиджи", "Finland": "Финляндия", "France": "Франция", "Gabon": "Габон",
    "Gambia": "Гамбия", "Georgia": "Грузия", "Germany": "Германия", "Ghana": "Гана", "Greece": "Греция",
    "Grenada": "Гренада", "Guatemala": "Гватемала", "Guinea": "Гвинея", "Guinea-Bissau": "Гвинея-Бисау",
    "Guyana": "Гайана", "Haiti": "Гаити", "Honduras": "Гондурас", "Hong Kong": "Гонконг", "Hungary": "Венгрия",
    "Iceland": "Исландия", "India": "Индия", "Indonesia": "Индонезия", "Iran": "Иран", "Iraq": "Ирак",
    "Ireland": "Ирландия", "Israel": "Израиль", "Italy": "Италия", "Ivory Coast": "Кот-д’Ивуар", "Jamaica": "Ямайка",
    "Japan": "Япония", "Jordan": "Иордания", "Kazakhstan": "Казахстан", "Kenya": "Кения", "Kiribati": "Кирибати",
    "Kosovo": "Косово", "Kuwait": "Кувейт", "Kyrgyzstan": "Кыргызстан", "Laos": "Лаос", "Latvia": "Латвия",
    "Lebanon": "Ливан", "Lesotho": "Лесото", "Liberia": "Либерия", "Libya": "Ливия", "Liechtenstein": "Лихтенштейн",
    "Lithuania": "Литва", "Luxembourg": "Люксембург", "Madagascar": "Мадагаскар", "Malawi": "Малави",
    "Malaysia": "Малайзия", "Maldives": "Мальдивы", "Mali": "Мали", "Malta": "Мальта",
    "Marshall Islands": "Маршалловы Острова", "Mauritania": "Мавритания", "Mauritius": "Маврикий",
    "Mexico": "Мексика", "Micronesia": "Микронезия", "Moldova": "Молдова", "Monaco": "Монако",
    "Mongolia": "Монголия", "Montenegro": "Черногория", "Morocco": "Марокко", "Mozambique": "Мозамбик",
    "Myanmar": "Мьянма", "Namibia": "Намибия", "Nauru": "Науру", "Nepal": "Непал", "Netherlands": "Нидерланды",
    "New Zealand": "Новая Зеландия", "Nicaragua": "Никарагуа", "Niger": "Нигер", "Nigeria": "Нигерия",
    "North Korea": "Северная Корея", "North Macedonia": "Северная Македония", "Norway": "Норвегия", "Oman": "Оман",
    "Pakistan": "Пакистан", "Palau": "Палау", "Palestine": "Палестина", "Panama": "Панама",
    "Papua New Guinea": "Папуа — Новая Гвинея", "Paraguay": "Парагвай", "Peru": "Перу", "Philippines": "Филиппины",
    "Poland": "Польша", "Portugal": "Португалия", "Qatar": "Катар", "Romania": "Румыния", "Russia": "Россия",
    "Rwanda": "Руанда", "Saint Kitts and Nevis": "Сент-Китс и Невис", "Saint Lucia": "Сент-Люсия",
    "Saint Vincent and the Grenadines": "Сент-Винсент и Гренадины", "Samoa": "Самоа", "San Marino": "Сан-Марино",
    "Sao Tome and Principe": "Сан-Томе и Принсипи", "Saudi Arabia": "Саудовская Аравия", "Senegal": "Сенегал",
    "Serbia": "Сербия", "Seychelles": "Сейшелы", "Sierra Leone": "Сьерра-Леоне", "Singapore": "Сингапур",
    "Slovakia": "Словакия", "Slovenia": "Словения", "Solomon Islands": "Соломоновы Острова", "Somalia": "Сомали",
    "South Africa": "ЮАР", "South Korea": "Южная Корея", "South Sudan": "Южный Судан", "Spain": "Испания",
    "Sri Lanka": "Шри-Ланка", "Sudan": "Судан", "Suriname": "Суринам", "Sweden": "Швеция",
    "Switzerland": "Швейцария", "Syria": "Сирия", "Taiwan": "Тайвань", "Tajikistan": "Таджикистан",
    "Tanzania": "Танзания", "Thailand": "Таиланд", "Timor-Leste": "Тимор-Лешти", "Togo": "Того", "Tonga": "Тонга",
    "Trinidad and Tobago": "Тринидад и Тобаго", "Tunisia": "Тунис", "Turkey": "Турция",
    "Turkmenistan": "Туркменистан", "Tuvalu": "Тувалу", "UAE": "ОАЭ", "Uganda": "Уганда", "Ukraine": "Украина",
    "United Kingdom": "Великобритания", "United States": "США", "Uruguay": "Уругвай", "Uzbekistan": "Узбекистан",
    "Vanuatu": "Вануату", "Vatican City": "Ватикан", "Venezuela": "Венесуэла", "Vietnam": "Вьетнам",
    "Yemen": "Йемен", "Zambia": "Замбия", "Zimbabwe": "Зимбабве",
    # Country groups (relocation only): shown in examples of a rejection.
    "EU": "Евросоюз", "LATAM": "Латинская Америка", "APAC": "Азиатско-Тихоокеанский регион",
    "MENA": "Ближний Восток и Северная Африка",
}

_ONBOARD_CITY_HINTS = {
    "Москва": "Russia", "Moscow": "Russia", "Санкт-Петербург": "Russia", "Питер": "Russia", "Saint Petersburg": "Russia",
    "Белград": "Serbia", "Belgrade": "Serbia", "Берлин": "Germany", "Berlin": "Germany",
    "Лондон": "United Kingdom", "London": "United Kingdom", "Дубай": "UAE", "Dubai": "UAE",
    "Тбилиси": "Georgia", "Tbilisi": "Georgia", "Ереван": "Armenia", "Yerevan": "Armenia",
    "Алматы": "Kazakhstan", "Almaty": "Kazakhstan", "Астана": "Kazakhstan", "Astana": "Kazakhstan",
    "Минск": "Belarus", "Minsk": "Belarus", "Киев": "Ukraine", "Kyiv": "Ukraine",
    "Варшава": "Poland", "Warsaw": "Poland", "Лиссабон": "Portugal", "Lisbon": "Portugal",
    "Стамбул": "Turkey", "Istanbul": "Turkey", "Нью-Йорк": "United States", "New York": "United States",
    "Париж": "France", "Paris": "France", "Рим": "Italy", "Rome": "Italy", "Мадрид": "Spain", "Madrid": "Spain",
    "Амстердам": "Netherlands", "Amsterdam": "Netherlands", "Прага": "Czechia", "Prague": "Czechia",
    "Вена": "Austria", "Vienna": "Austria", "Токио": "Japan", "Tokyo": "Japan", "Сеул": "South Korea", "Seoul": "South Korea",
    "Пекин": "China", "Beijing": "China", "Шанхай": "China", "Shanghai": "China", "Дели": "India", "Delhi": "India",
    "Торонто": "Canada", "Toronto": "Canada", "Сидней": "Australia", "Sydney": "Australia",
    "Баку": "Azerbaijan", "Baku": "Azerbaijan", "Ташкент": "Uzbekistan", "Tashkent": "Uzbekistan",
    "Бишкек": "Kyrgyzstan", "Bishkek": "Kyrgyzstan", "Рига": "Latvia", "Riga": "Latvia",
    "Вильнюс": "Lithuania", "Vilnius": "Lithuania", "Таллин": "Estonia", "Tallinn": "Estonia",
    "Хельсинки": "Finland", "Helsinki": "Finland", "Стокгольм": "Sweden", "Stockholm": "Sweden",
    "Бангкок": "Thailand", "Bangkok": "Thailand", "Мехико": "Mexico", "Mexico City": "Mexico",
    "Буэнос-Айрес": "Argentina", "Buenos Aires": "Argentina", "Сан-Паулу": "Brazil", "São Paulo": "Brazil",
}

_DEFAULT_ONBOARD_KEYWORDS = [
    'product', 'продукт', 'project', 'проект', 'manager', 'менеджер', 'metrics', 'метрики',
    'roadmap', 'discovery', 'analytics', 'аналитика', 'e-commerce', 'ecommerce', 'growth',
    'strategy', 'стратегия', 'management', 'управление', 'маркетинг', 'marketing', 'дизайн', 'design',
    'finance', 'финансы', 'финанс', 'trading', 'торговля', 'sales', 'продажи', 'ux', 'ui',
    'accounting', 'бухгалтерия', 'data', 'данные', 'security', 'безопасность', 'support', 'поддержка',
    'legal', 'content', 'контент', 'education', 'образование', 'operations',
    'работа', 'вакансия', 'job', 'work', 'vacancy',
]

def _default_scoring_presets() -> dict[str, Any]:
    """Пресеты скоринга v2 по ролям. Все числа шкал живут ЗДЕСЬ, не в core/scoring_v2.py.

    Веса — каждый независимо в 0..1 (сумма не обязана быть 1, движок нормирует).
    Значения, помеченные «ТЕСТОВЫЕ», — стартовые, под калибровку на живых вакансиях.
    """
    presets = {
        "hr": {
            "weights": {
                "role_grade": 0.20, "tasks": 0.16, "format": 0.14, "domain": 0.10,
                "company_tier": 0.06, "company_model": 0.04, "employment": 0.04, "currency": 0.02,
                "stack": 0.02,
            },
            # Бонусы вне нормировки: вес × 100 = баллы сверху.
            "bonuses": {"relocation": 0.07, "benefits": 0.02},
            "scales": {
                "grade_ladder": ["intern", "junior", "middle", "senior", "lead", "head", "c_level"],
                # ТЕСТОВЫЕ: все значения, кроме same/other.
                "role_grade": {
                    "same": 1.0, "above_1": 0.7, "below_1": 0.6, "above_2plus": 0.4, "below_2plus": 0.3,
                    "grade_unknown": 0.5, "other": 0.0,
                },
                # ТЕСТОВОЕ: роль (target/adjacent) = max(оценка по названию, tasks_fit × role_tasks_cap).
                "role_tasks_cap": 0.8,
                # Зарплата от low_ratio добавляет баллы; ниже — снижает, если не обсуждается.
                "salary": {
                    "hours_per_month": 160, "period_guess_low": 0.2, "period_guess_high": 5,
                    "low_ratio": 0.80, "bonus_match": 10, "bonus_below": -10,
                },
                "format": {
                    "remote_only": {"remote": 1.0, "hybrid": 0.2, "office": 0.1},
                    "hybrid": {"remote": 0.6, "hybrid": 1.0, "office": 0.85},
                    "office": {"remote": 0.5, "hybrid": 0.9, "office": 1.0},
                },
                # Офис/гибрид в стране, куда кандидат не готов ехать.
                "format_foreign_office": 0.0,
                "domain": {
                    "crypto": 1.0, "fintech": 1.0, "banking": 1.0, "hft": 1.0, "web3": 1.0, "it": 0.6,
                    "igaming": 0.5, "affiliate": 0.5, "other": 0.3,
                },
                # ТЕСТОВЫЕ.
                "company_tier": {
                    "faang": 1.0, "mid": 0.8, "corp_venture": 0.65, "corporate": 0.55, "startup": 0.4,
                    "government": 0.2,
                },
                "startup_risk_domains": ["crypto", "web3", "igaming"],
                "startup_risk_penalty": 0.15,
                # ТЕСТОВЫЕ: outsource/outstaff.
                "company_model": {"product": 1.0, "outsource": 0.3, "outstaff": 0.3, "agency": 0.5},
                # Неизвестный срок контракта не приносит баллов.
                "employment": {
                    "full_time": 1.0, "contract_long": 0.8, "contract_short": 0.4, "contract_unknown": 0.0,
                    "project": 0.4, "part_time": 0.2, "contract_long_months": 3,
                },
                # ТЕСТОВЫЕ.
                "currency": {
                    "abroad": {"fiat_foreign": 1.0, "crypto": 0.7, "rub": 0.3},
                    "ru": {"rub": 1.0, "fiat_foreign": 0.7, "crypto": 0.4},
                },
                # Потолок итогового балла по детальности вакансии (после бонусов).
                "detail_caps": {"empty": 30, "medium": 70},
            },
        },
    }
    from copy import deepcopy

    presets["neutral"] = deepcopy(presets["hr"])
    presets["neutral"]["scales"]["domain"] = {
        key: 0.5 for key in presets["hr"]["scales"]["domain"]
    }
    presets["neutral"]["scales"]["startup_risk_domains"] = []
    return presets


class ScoringV2Cfg(BaseModel):
    """Скоринг v2. Типы намеренно свободные: кривой yaml не роняет разбор Config,
    о проблемах сообщает `core.scoring_v2.validate_scoring_v2`."""
    presets: Any = Field(default_factory=_default_scoring_presets)
    # ТЕСТОВЫЕ курсы: сколько USD за единицу валюты.
    fx_to_usd: Any = Field(default_factory=lambda: {"USD": 1.0, "USDT": 1.0, "EUR": 1.08, "RUB": 0.011})
    # Группы стран для relocation_ready (например «EU» = любая страна ЕС).
    country_groups: Any = Field(default_factory=lambda: {
        "EU": list(_EU_COUNTRIES),
        "LATAM": ["Mexico", "Guatemala", "Belize", "Honduras", "El Salvador", "Nicaragua",
                  "Costa Rica", "Panama", "Cuba", "Dominican Republic", "Argentina", "Bolivia",
                  "Brazil", "Chile", "Colombia", "Ecuador", "Paraguay", "Peru", "Uruguay", "Venezuela"],
        "APAC": ["Australia", "New Zealand", "Japan", "South Korea", "North Korea", "China", "Hong Kong",
                 "Taiwan", "Mongolia", "Singapore", "Malaysia", "Indonesia", "Philippines", "Thailand",
                 "Vietnam", "Brunei", "Cambodia", "Laos", "Myanmar", "Timor-Leste", "India", "Pakistan",
                 "Bangladesh", "Bhutan", "Nepal", "Sri Lanka", "Maldives", "Afghanistan", "Fiji", "Kiribati",
                 "Marshall Islands", "Micronesia", "Nauru", "Palau", "Papua New Guinea", "Samoa",
                 "Solomon Islands", "Tonga", "Tuvalu", "Vanuatu"],
        "MENA": ["UAE", "Saudi Arabia", "Qatar", "Bahrain", "Kuwait", "Oman", "Israel", "Jordan",
                 "Lebanon", "Egypt", "Morocco", "Tunisia", "Algeria", "Libya", "Iran", "Iraq",
                 "Palestine", "Syria", "Yemen"],
    })
    # Варианты написания страны → каноническое название.
    country_aliases: Any = Field(default_factory=lambda: dict(_COUNTRY_ALIASES))
    # Известные страны: офис в стране не из списка — «не распознана», а не вердикт.
    known_countries: Any = Field(default_factory=lambda: list(_KNOWN_COUNTRIES))


class OnboardFormCfg(BaseModel):
    # Words accepted as language levels; override this dictionary for other vocabularies.
    language_level_words: dict[str, str] = Field(default_factory=lambda: {
        "beginner": "A1", "начальный": "A1", "elementary": "A2", "pre-intermediate": "A2",
        "intermediate": "B1", "средний": "B1", "upper-intermediate": "B2", "выше среднего": "B2",
        "advanced": "C1", "продвинутый": "C1", "fluent": "C1", "свободный": "C1",
        "proficient": "C2", "native": "родной", "родной": "родной", "родная": "родной",
    })
    country_aliases: dict[str, str] = Field(default_factory=lambda: dict(_ONBOARD_COUNTRY_ALIASES))
    city_hints: dict[str, str] = Field(default_factory=lambda: dict(_ONBOARD_CITY_HINTS))
    country_names_ru: dict[str, str] = Field(default_factory=lambda: dict(_ONBOARD_COUNTRY_NAMES_RU))
    generic_keywords: list[str] = Field(default_factory=lambda: list(_DEFAULT_ONBOARD_KEYWORDS))
    salary_min_usd: float = Field(default=100, gt=0, allow_inf_nan=False)
    salary_max_usd: float = Field(default=100000, gt=0, allow_inf_nan=False)

    @field_validator("language_level_words")
    @classmethod
    def validate_language_level_words(cls, value):
        from core.onboard_form import LANGUAGE_LEVELS

        if any(not key.strip() or level not in LANGUAGE_LEVELS for key, level in value.items()):
            raise ValueError("language level words must have nonempty keys and known levels")
        return value

    @model_validator(mode='after')
    def validate_salary_bounds(self):
        if self.salary_min_usd >= self.salary_max_usd:
            raise ValueError('salary_min_usd must be less than salary_max_usd')
        return self


class LettersGreetingCfg(BaseModel):
    ru: dict[str, str] = Field(default_factory=lambda: {"morning": "Доброе утро", "day": "Добрый день", "evening": "Добрый вечер"})
    en: str = "Hey"
    hours: dict[str, int] = Field(default_factory=lambda: {"morning": 5, "day": 12, "evening": 18})  # начало периода, локальное время

    @field_validator("ru", mode="before")
    @classmethod
    def _validate_ru(cls, value):
        keys = ("morning", "day", "evening")
        if isinstance(value, dict) and set(value) == set(keys) and all(isinstance(v, str) and v.strip() for v in value.values()):
            return value
        logging.getLogger(__name__).warning("Invalid letters.greeting.ru %r; using defaults", value)
        return {"morning": "Доброе утро", "day": "Добрый день", "evening": "Добрый вечер"}

    @field_validator("hours", mode="before")
    @classmethod
    def _validate_hours(cls, value):
        ok = (isinstance(value, dict) and set(value) == {"morning", "day", "evening"}
              and all(type(h) is int and 0 <= h <= 23 for h in value.values())
              and value["morning"] < value["day"] < value["evening"])
        if ok:
            return value
        logging.getLogger(__name__).warning("Invalid letters.greeting.hours %r; using defaults", value)
        return {"morning": 5, "day": 12, "evening": 18}


class LettersBuilderCfg(BaseModel):
    """Письмо-конструктор (#262): `core/letter_build.py`. Значения по умолчанию — общие, не под конкретного человека."""
    greetings: dict[str, list[str]] = Field(default_factory=lambda: {k: list(v) for k, v in lb.GREETINGS.items()})
    ask_markers: dict[str, list[str]] = Field(default_factory=lambda: {k: list(v) for k, v in lb.ASK_MARKERS.items()})
    ask_max: int = Field(3, ge=0)
    ask_max_chars: int = Field(300, ge=1)
    numeric_result_patterns: list[str] = Field(default_factory=lambda: list(lb.NUMERIC_RESULT_PATTERNS))
    closings: dict[str, list[str]] = Field(default_factory=lambda: {k: list(v) for k, v in lb.CLOSINGS.items()})
    adjacent_intro: dict[str, list[str]] = Field(default_factory=lambda: {k: list(v) for k, v in lb.ADJACENT_INTRO.items()})
    vacancy_lines: dict[str, list[list[str]]] = Field(default_factory=lambda: {k: [list(x) for x in v] for k, v in lb.VACANCY_LINES.items()})
    strength_steps: list[list[int]] = Field(default_factory=lambda: [list(x) for x in lb.STRENGTH_STEPS])   # [порог силы 0..100, число доказательств]
    max_evidence: int = Field(3, ge=1)           # доказательств в письме не больше
    length_caps: dict[str, int] = Field(default_factory=lambda: dict(lb.LENGTH_CAPS))      # `length` манеры → потолок доказательств (short 1 / medium 2 / long 3)
    length_default: str = "medium"               # нет манеры или значения нет в length_caps: потолок как у этого значения
    verbatim_fallback: bool = True               # #266: все попытки перефраза строки отклонены — абзац из самой строки CV почти дословно, а не следующая строка
    min_fact_words: int = Field(6, ge=1)         # строка CV короче — не факт
    max_sentences: int = Field(2, ge=1)          # фраз в абзаце-доказательстве
    abbreviations: list[str] = Field(default_factory=lambda: list(lb.ABBREVIATIONS))      # точка после них не конец предложения (урезание перечней)
    allowed_capitalized: list[str] = Field(default_factory=lambda: list(lb.ALLOWED_CAPITALIZED))      # слова с заглавной посреди текста, не имена (наборы установки)
    self_emphasis: list[str] = Field(default_factory=lambda: list(lb.SELF_EMPHASIS))      # «сам/лично/myself…»: в абзаце только если есть в строке CV
    max_list_items: int = Field(4, ge=2)         # перечень в строке CV длиннее — урезается кодом до 3; в абзаце — отказ
    single_whole_line: bool = True               # #270: в письме 1 факт (слабый мэтч) — абзац из строки CV целиком, длиннее обычного
    single_max_sentences: int = Field(2, ge=1)   # #270: фраз в абзаце при одном факте
    single_max_list_items: int = Field(8, ge=2)  # #270: перечень при одном факте не урезается до 3, пока не длиннее стольких элементов
    max_connectives: int = Field(1, ge=0)        # связка «Ещё/Also» не чаще раза на письмо
    connective_words: list[str] = Field(default_factory=lambda: list(lb.CONNECTIVE_WORDS))
    repeat_shared_min: int = Field(2, ge=1)      # общих «содержательных» слов с другим абзацем: с этого числа — повтор темы
    repeat_stop_stems: list[str] = Field(default_factory=lambda: list(lb.REPEAT_STOP_STEMS))
    select_max_tokens: int = Field(800, ge=100)      # выбор строк CV: обязанности + привязка + сила совпадения
    paraphrase_max_tokens: int = Field(300, ge=100)
    judge_max_tokens: int = Field(200, ge=50)
    title_max_tokens: int = Field(100, ge=20)        # название роли из поста TG
    select_vacancy_chars: int = Field(3500, ge=500)  # сколько знаков вакансии видит выбор строк

    @model_validator(mode="after")
    def _check_single_limits(self):
        """#270: режим одного факта не строже обычного — иначе фича работает наоборот. Меньше обычного — поднимается до обычного (WARN), старт не падает."""
        for single, regular in (("single_max_sentences", "max_sentences"), ("single_max_list_items", "max_list_items")):
            if getattr(self, single) < getattr(self, regular):
                logging.getLogger(__name__).warning("letters.builder.%s=%s меньше %s=%s: поднято до %s", single, getattr(self, single), regular, getattr(self, regular), getattr(self, regular))
                setattr(self, single, getattr(self, regular))
        return self

    @model_validator(mode="after")
    def _check_evidence_tables(self):
        """Согласованность таблиц числа доказательств: иначе письмо молча выходит без доказательств."""
        for step in self.strength_steps:
            if len(step) != 2 or not 0 <= step[0] <= 100 or step[1] < 1:
                raise ValueError(f"letters.builder.strength_steps: шаг {step} должен быть [порог 0..100, число доказательств >= 1]")
            if step[1] > self.max_evidence:
                raise ValueError(f"letters.builder.strength_steps: {step[1]} доказательств больше max_evidence={self.max_evidence}")
        for name, cap in self.length_caps.items():
            if cap < 1:
                raise ValueError(f"letters.builder.length_caps['{name}']={cap}: потолок должен быть >= 1")
            if cap > self.max_evidence:
                raise ValueError(f"letters.builder.length_caps['{name}']={cap} больше max_evidence={self.max_evidence}")
        if self.length_default not in self.length_caps:
            raise ValueError(f"letters.builder.length_default='{self.length_default}' нет в length_caps")
        return self


class LettersCfg(BaseModel):
    """Модуль писем v2 (#185). `engine: legacy` — работает старый `core/text_gen.py`; ключи читают letter_* модули."""
    engine: Literal["legacy", "v2"] = "legacy"
    max_chars: int = Field(600, ge=1)       # знаки без переводов строк
    retries: int = Field(1, ge=0)           # повторов LLM-2 на блокирующую находку
    greeting: LettersGreetingCfg = Field(default_factory=LettersGreetingCfg)
    closings: dict[str, dict[str, list[str]]] = Field(default_factory=lambda: {
        "tg": {"ru": ["Актуально?", "У меня есть несколько вопросов — когда будет удобно созвониться?",
                      "Подскажите, вакансия ещё открыта?", "Могу рассказать подробнее, если интересно.",
                      "Буду рад, если мой профиль подойдёт."],
               "en": ["Still open?", "I have a few questions — when would be a good time for a quick call?",
                      "Happy to share more if it's relevant."]},
        "hh": {"ru": ["У меня есть несколько вопросов — когда будет удобно созвониться?",
                      "Могу рассказать подробнее, если интересно.", "Буду рад, если мой профиль подойдёт."],
               "en": ["I have a few questions — when would be a good time for a quick call?",
                      "Happy to share more if it's relevant."]},
    })
    banned_phrases: list[str] = Field(default_factory=lambda: [
        "резюме во вложении", "cv attached", "надеюсь на сотрудничество"])
    bureaucratese: list[str] = Field(default_factory=lambda: ["в рамках", "осуществлял", "данной вакансии", "являюсь"])
    # признание пробела (regex без учёта регистра)
    gap_patterns: list[str] = Field(default_factory=lambda: [
        r"опыта[^.!?\n]{0,60}\bнет\b", r"\bнет\s+опыта\b", r"\bбез\s+опыта\b",
        r"\bno\s+(?:\w+\s+){0,3}experience\s+in\b", r"\bno\s+experience\b",
        r"\bdon['’]t\s+have\s+(?:any\s+)?experience\b", r"\black\s+of\s+experience\b"])
    # строка формата/локации — только если вакансия спрашивает
    format_templates: dict[str, dict[str, str]] = Field(default_factory=lambda: {
        "ru": {"format": "Формат работы: {format}.", "location": "Нахожусь: {location}.",
               "both": "Формат работы: {format}. Нахожусь: {location}."},
        "en": {"format": "Work format: {format}.", "location": "Based in: {location}.",
               "both": "Work format: {format}. Based in: {location}."},
    })
    format_names: dict[str, dict[str, str]] = Field(default_factory=lambda: {
        "ru": {"remote_only": "только удалённо", "remote": "удалённо", "hybrid": "гибрид", "office": "офис"},
        "en": {"remote_only": "remote only", "remote": "remote", "hybrid": "hybrid", "office": "on-site"},
    })
    numbers_as_words: list[str] = Field(default_factory=lambda: [
        "один", "одного", "одну", "два", "две", "двух", "три", "трёх", "трех", "четыре", "четырёх", "четырех", "пять",
        "пяти", "шесть", "шести", "семь", "семи", "восемь", "восьми", "девять", "девяти", "десять", "десяти", "сорок",
        "сто", "one", "two", "three", "four", "five", "six", "seven", "eight", "nine", "ten", "hundred"])
    repeat_min_words: int = Field(6, ge=2)  # столько слов подряд, общих с письмом той же компании = повтор
    facts_max: int = Field(2, ge=1)
    key_terms_max: int = Field(3, ge=1)
    addressee_hiring: bool = True           # подача для фаундера/нанимающего только по дословному самоназванию
    builder: LettersBuilderCfg = Field(default_factory=LettersBuilderCfg)      # письмо-конструктор (#262)
    manner_samples: int = Field(3, ge=1)    # образцов в шаге «манера письма»
    manner_min_chars: int = Field(60, ge=1)            # минимум знаков образца в шаге «манера письма»
    manner_min_words: int = Field(10, ge=1)            # минимум слов образца
    manner_perfect_min_chars: int = Field(400, ge=1)   # с этой длины «идеальная пунктуация» — признак текста нейросети
    manner_perfect_min_words: int = Field(60, ge=1)
    manner_ai_min_flags: int = Field(2, ge=1)          # сколько разных ИИ-признаков нужно, чтобы отклонить образец
    # Маркеры денег/зарплаты (#253): ответы-сомнения с ними отбрасываются (в письмах з/п нет, решение 18.11)
    # до подстановки в промпт письма (regex без учёта регистра, по границе слова; суммы с валютой — структурно).
    salary_markers: list[str] = Field(default_factory=lambda: [
        r"(?<!\w)з\s*/\s*п(?!\w)", r"\bзарплат\w*", r"\bзаработн\w*", r"\bоклад\w*", r"\bвилк\w*", r"\bгонорар\w*",
        r"\bsalary\b", r"\bcompensation\b", r"\bremuneration\b", r"\bpay\s+(?:expectations?|range)\b",
        r"\bexpected\s+pay\b", r"\bожидани\w*\s+по\s+(?:оплат|деньг|доход)\w*",
        r"[$€£₽]\s*\d", r"\d+(?:[\s.,]\d+)*\s?(?:k|к|тыс\w*|млн|m)?\s?(?:usd|eur|rub|gbp|руб\w*|долл\w*|евро|[$€£₽])(?!\w)"])
    voice_rules_min: int = Field(3, ge=1)              # правил голоса минимум в ответе нейросети (меньше — повтор, #190 Ч2)
    voice_rules_max: int = Field(6, ge=1)              # …и максимум за одно предложение
    voice_rule_min_chars: int = Field(15, ge=1)        # длина одного правила, знаков
    voice_rule_max_chars: int = Field(160, ge=1)
    voice_rules_copy_words: int = Field(4, ge=2)       # столько слов подряд из образца в правиле = цитата, правило отбрасывается
    voice_rules_dup_ratio: float = Field(0.7, gt=0, le=1)  # доля общих слов, с которой правила считаются дублями
    # Измерения, уже заданные параметрами манеры (#252): правило голоса с маркером (regex без учёта регистра, по границе слова)
    # отсеивается до показа человеку. Ключ — измерение, значение — маркеры обоих языков (RU/EN).
    voice_rules_dimension_markers: dict[str, list[str]] = Field(default_factory=lambda: {
        "capitals": [r"\bзаглавн\w*", r"\bпрописн\w*", r"\bстрочн\w*", r"\bрегистр\w*", r"\bс\s+(?:маленьк|больш)\w+\s+букв\w*",
                     r"\bcapitali[sz]\w*", r"\b(?:lower|upper)\s?case\b", r"\bcapital\s+letters?\b"],
        # «обращай внимание» — лексика, не обращение: «обращ*» целиком не маркер, только «обращение к/на» (форма обращения)
        # только ФОРМА обращения: «на ты/вы», «обращайся к/на/по…», «тыкай/выкай»; голые «ты/вы/вам», «формальный» — не маркеры
        # (местоимение в цитате или «официальных оборотов» — лексика)
        "address": [r"\bна\s+[«\"“]?(?:ты|вы)\b", r"\bобращ(?:айся|айтесь|аться)\s+(?:на|к|по)\b", r"\bобращени[еяю]\s+(?:к|на)\b",
                    r"\b(?:тыкай|выкай|тыкать|выкать)\w*", r"\baddress(?:ing)?\s+(?:them|him|her|the\s+\w+)\s+(?:as|with|by)\b",
                    r"\bfirst-name\s+basis\b", r"\b(?:use|using)\s+(?:formal|informal)\s+you\b"],
        "informality": [r"\bнеформальн\w*", r"\bсленг\w*", r"\bразговорн\w*", r"\bпанибрат\w*",
                        r"\b(?:тон|стиль)\w*\s+(?:формальн|неформальн|дружелюбн|строг|деловой|разговорн|официальн)\w*",
                        r"\b(?:дружелюбн|строг|деловой|формальн|неформальн|официальн)\w*\s+(?:тон|стил)\w*",
                        r"\binformal\w*", r"\bcasual\w*", r"\bslang\w*", r"\bcolloquial\w*",
                        r"\b(?:friendly|strict|chatty|business|formal|informal|casual)\s+(?:tone|style|register)\b"],
        "punctuation": [r"\bскобк\w*", r"\bмноготочи\w*", r"\bтире\b", r"\bдефис\w*", r"\bвосклицательн\w*", r"\bзапят\w*",
                        r"\bточк\w*\s+(?:в\s+конце|после|вместо)\b", r"\b(?:ставь|ставить|убирай|опускай|пропускай|без)\s+(?:\w+\s+)?точк\w*",
                        r"\bпунктуац\w*", r"\bзнак\w*\s+препинани\w*", r"\bparenthes\w*", r"\bbrackets?\b",
                        r"\bellips\w*", r"\bdash\w*", r"\bhyphen\w*", r"\bexclamation\b", r"\bcommas?\b", r"\bperiods?\b",
                        r"\bfull\s+stops?\b", r"\bpunctuation\b", r"[«\"“]\s*[()]+\s*[»\"”]", r"[:;]-?[()]"],
        "emoji": [r"\bэмодзи\b", r"\bсмайл\w*", r"\bэмотикон\w*", r"\bemoji\w*", r"\bsmileys?\b", r"\bemoticon\w*",
                  "[\U0001F300-\U0001FAFF]"],
        # длина ФРАЗ: «короткие фразы/строки/предложения»; «короткими абзацами», «длинные слова» — построение/лексика, не маркер
        "length": [r"\b(?:коротк|длинн|лаконичн|развёрнут|развернут)\w*\s+(?:фраз|строк|предложени|сообщени)\w*",
                   r"\b(?:фраз|предложени|строк)\w*\s+(?:коротк|длинн|развёрнут|развернут)\w*", r"\bдлин\w*\s+(?:фраз|предложени|строк|сообщени)\w*",
                   r"\b(?:short|long|brief|terse)\s+(?:sentences?|phrases?|lines?|messages?)\b", r"\bsentence\s+length\b"],
        "gender": [r"\b(?:мужск|женск)\w*", r"\bрод[аеу]?\b", r"\bgender\b"],
    })
    voice_learn_every: int = Field(2, ge=1)           # новых правленых писем на профиль до разбора «что человек меняет» (#190 Ч3)
    voice_learn_max_rules: int = Field(3, ge=1)        # правил за один разбор правок
    voice_learn_pairs_max: int = Field(8, ge=1)        # сколько последних пар «черновик → отправлено» идёт в промпт
    voice_draft_ttl_hours: int = Field(72, ge=1)       # через сколько часов неотвеченный экран правил голоса перестаёт блокировать новые (#190 Ч3)
    voice_learn_pair_chars: int = Field(1500, ge=100)  # обрезка каждого текста пары в промпте, знаков
    # Самоназвание автора поста в 1-м лице с ролью (regex без учёта регистра): подача для нанимающего — только по такой цитате.
    addressee_markers: dict[str, list[str]] = Field(default_factory=lambda: {
        "ru": [r"\bя\s+(?:основатель|фаундер|сооснователь|ceo|cto|руководитель)\b",
               r"\bищу\s+в\s+(?:свою|мою)\s+команду\b", r"\bв\s+мою\s+команду\b"],
        "en": [r"\bi['’]?m\s+(?:the\s+)?(?:founder|co-founder|ceo|cto|hiring\s+manager|head\s+of)\b",
               r"\bjoin\s+my\s+team\b", r"\bhiring\s+for\s+my\s+team\b"],
    })

    @field_validator("addressee_markers")
    @classmethod
    def _validate_markers(cls, value):
        import re
        for lang, items in value.items():
            for raw in items:
                try:
                    re.compile(raw)
                except re.error as exc:
                    raise ValueError(f"addressee_markers.{lang}: bad regex {raw!r}: {exc}") from exc
        return value

    @field_validator("voice_rules_dimension_markers")
    @classmethod
    def _validate_dimension_markers(cls, value):
        import re
        for dimension, items in value.items():
            for raw in items:
                try:
                    re.compile(raw)
                except re.error as exc:
                    raise ValueError(f"voice_rules_dimension_markers.{dimension}: bad regex {raw!r}: {exc}") from exc
        return value

    @field_validator("closings")
    @classmethod
    def _validate_closings(cls, value):
        for platform, langs in value.items():
            for lang, items in langs.items():
                if not [x for x in items if isinstance(x, str) and x.strip()]:
                    raise ValueError(f"closings.{platform}.{lang}: empty set")
        return value


class Config(BaseModel):
    voice: VoiceCfg = Field(default_factory=VoiceCfg)
    letters: LettersCfg = Field(default_factory=LettersCfg)
    scoring_v2: ScoringV2Cfg = Field(default_factory=ScoringV2Cfg)
    onboard_form: OnboardFormCfg = Field(default_factory=OnboardFormCfg)

    @field_validator("scoring_v2", mode="before")
    @classmethod
    def _lenient_scoring_v2(cls, value):
        if isinstance(value, (dict, ScoringV2Cfg)):
            return value
        logging.getLogger(__name__).warning("Invalid config scoring_v2 %r; using defaults", value)
        return ScoringV2Cfg()

    # `letters:` is the letters v2 module (#185); the old variant_mode/voice_share keys (deprecated 2026-11-14) are ignored.
    metrics: MetricsCfg = Field(default_factory=MetricsCfg)
    cv_path: str = ""  # Single-mode CV relative to project root; bindings use ResumeBinding.cv_path.
    anomalies: AnomaliesCfg = Field(default_factory=AnomaliesCfg)
    general: GeneralCfg = Field(default_factory=GeneralCfg)
    models: ModelsCfg = Field(default_factory=ModelsCfg)
    tg_monitor: TgMonitorCfg = Field(default_factory=TgMonitorCfg)
    hh: HhCfg = Field(default_factory=HhCfg)
    habr: HabrCfg = Field(default_factory=HabrCfg)
    ats: AtsCfg = Field(default_factory=AtsCfg)
    linkedin: LinkedInCfg = Field(default_factory=LinkedInCfg)
    tg_outreach: TgOutreachCfg = Field(default_factory=TgOutreachCfg)
    discovery: DiscoveryCfg = Field(default_factory=DiscoveryCfg)
    tg_resolve: TgResolveCfg = Field(default_factory=TgResolveCfg)
    onboard: OnboardCfg = Field(default_factory=OnboardCfg)
    hashtag: HashtagDiscoveryCfg = Field(default_factory=HashtagDiscoveryCfg)
    post_search: PostSearchDiscoveryCfg = Field(default_factory=PostSearchDiscoveryCfg)
    resumes: list[ResumeBinding] = Field(default_factory=list)

    _cv_path_validator = field_validator("cv_path")(_validate_cv_path)




def profile_is_empty(profile) -> bool:
    def blank(value):
        if isinstance(value, str):
            return not value.strip()
        if isinstance(value, (list, tuple, set)):
            return all(blank(item) for item in value)
        return not value

    return all(blank(getattr(profile, field, None)) for field in
               ("name", "headline", "summary", "target_sphere", "target_roles"))


# --------------------------- Профиль кандидата ---------------------------
LEGACY_PROFILE_KEYS = ("location", "salary_expectation", "seniority")
_warned_obsolete_profile_keys: set[str] = set()


class Profile(BaseModel):
    """Мягкая валидация: допускаем лишние поля, ничего не обязательно."""
    model_config = {"extra": "allow"}

    # deprecated 2026-11-19 (#160): discard legacy free-text questionnaire fields.
    @model_validator(mode="before")
    @classmethod
    def discard_obsolete_fields(cls, value):
        if isinstance(value, dict):
            value = value.copy()
            for key in LEGACY_PROFILE_KEYS:
                if key in value:
                    value.pop(key)
                    if key not in _warned_obsolete_profile_keys:
                        _warned_obsolete_profile_keys.add(key)
                        logging.getLogger(__name__).warning(
                            "Profile key %r is obsolete (#160, 2026-11-19) and ignored; "
                            "questionnaire fields scoring.grade / scoring.salary_expectations / "
                            "scoring.location_country are used", key)
        return value

    name: str = ""
    filter_keywords: list[str] = Field(default_factory=list)
    role_exclude: list[str] = Field(default_factory=list)
    headline: str = ""
    direction: str = ""
    agency_cap: int | None = None

    @field_validator('agency_cap', mode='before')
    @classmethod
    def validate_agency_cap(cls, value):
        if value is None or (type(value) is int and 0 <= value <= 100):
            return value
        logging.getLogger(__name__).warning('Invalid profile agency_cap %r; cap disabled', value)
        return None

    @field_validator('direction', mode='before')
    @classmethod
    def validate_direction(cls, value):
        from core.direction import MARKERS
        if value == '' or (isinstance(value, str) and value in MARKERS):
            return value
        logging.getLogger(__name__).warning('Invalid profile direction %r; using automatic inference', value)
        return ''
    summary: str = ""
    # Готовые фразы «где нахожусь» для письма; пусто — строка не добавляется.
    location_phrase_ru: str = ""
    location_phrase_en: str = ""
    # work_format: removed 2026-11-14 (no consumer; format lives in scoring.format_preference); old yaml keys are ignored
    target_roles: list[str] = Field(default_factory=list)
    target_sphere: str = ""
    relevant_examples: list[str] = Field(default_factory=list)
    reject_examples: list[str] = Field(default_factory=list)
    target_domains: list[str] = Field(default_factory=list)
    contacts: dict[str, Any] = Field(default_factory=dict)
    # #116: запасные фразы авто-пинга по языку аутрича {ru: [...], en: [...]}; пусто → tg_outreach.autoping.fallback_phrases
    ping_phrases: dict[str, list[str]] = Field(default_factory=dict)
    domains: list[str] = Field(default_factory=list)
    skills: list[str] = Field(default_factory=list)
    metrics: list[str] = Field(default_factory=list)
    experience: list[dict[str, Any]] = Field(default_factory=list)
    education: list[str] = Field(default_factory=list)
    languages: list[str] = Field(default_factory=list)
    # Страны гражданства кандидата; пусто = неизвестно.
    citizenship: list[str] = Field(default_factory=list)
    # Letter style. `extra_ban_phrases` (list[str]) — optional extra banned phrases. deprecated 2026-11-18 (#262): `letter_include_salary` (з/п в письме не пишется) is ignored.
    # The manner itself is per person, not here (core.person_voice). deprecated 2026-11-17 (#195): `tone` +
    # `approved_at` (the removed tone step) and, since 2026-11-14, `max_len_cover`, `max_len_outreach`,
    # `anglicism_max_ratio`, `closing_cover` are ignored — nothing reads them (kept only so old yaml loads).
    style: dict[str, Any] = Field(default_factory=dict)
    # Скоринг v2: пресет, грейд, ожидания и т.п. (разбирает core.scoring_v2, мягко).
    scoring: dict[str, Any] = Field(default_factory=dict)

    @field_validator("style", mode="before")
    @classmethod
    def validate_style(cls, value):
        if value is None:
            return {}
        if not isinstance(value, dict):
            logging.getLogger(__name__).warning("Invalid profile style; using empty mapping")
            return {}
        return value

    @field_validator('citizenship', mode='before')
    @classmethod
    def validate_citizenship(cls, value):
        return [item for item in value if isinstance(item, str)] if isinstance(value, list) else []

    @field_validator('scoring', mode='before')
    @classmethod
    def validate_scoring(cls, value):
        if isinstance(value, dict):
            # Нестроковые ключи yaml (например `5: x`) приводим к строке: о них сообщит validate_scoring_v2.
            return {key if isinstance(key, str) else str(key): item for key, item in value.items()}
        if value is not None:
            logging.getLogger(__name__).warning('Invalid profile scoring %r; ignored', value)
        return {}


# --------------------------- Сборка ---------------------------
class App(BaseModel):
    """Единая точка доступа ко всем конфигам + вычисленные пути."""
    model_config = {"arbitrary_types_allowed": True}

    settings: Settings
    cfg: Config
    profile: Profile
    profiles: dict[str, Profile] = Field(default_factory=dict)
    config_file_channels: set[str] = Field(default_factory=set)
    root: Path = PROJECT_ROOT
    db_path: Path = DB_PATH

    def profile_for(self, resume_key: str | None) -> Profile:
        """Профиль выбранного резюме или прежний профиль по умолчанию."""
        return self.profiles.get(resume_key, self.profile) if resume_key is not None else self.profile


def _read_yaml(path: Path) -> dict[str, Any]:
    if not path.exists():
        return {}
    with path.open("r", encoding="utf-8") as fh:
        return yaml.safe_load(fh) or {}


def read_overrides() -> dict[str, Any]:
    """Содержимое data/overrides.yaml (пусто, если файла нет). Ошибки чтения — наверх."""
    data = _read_yaml(OVERRIDES_PATH)
    return data if isinstance(data, dict) else {}


# Каналы, добавленные ботом через discovery (чтобы не трогать комментированный yaml).
EXTRA_CHANNELS_PATH = PROJECT_ROOT / "data" / "extra_channels.txt"
# Каналы, убранные из пула авто-пруннингом (исключаются при загрузке, переживают рестарт).
REMOVED_CHANNELS_PATH = PROJECT_ROOT / "data" / "removed_channels.txt"

# Оверрайды параметров, выставленные из меню бота (/settings). Отдельный файл,
# чтобы не ломать комментарии config.yaml. Мёржится поверх config.yaml в load_app.
OVERRIDES_PATH = PROJECT_ROOT / "data" / "overrides.yaml"
CONFIG_LOCAL_PATH = CONFIG_DIR / "config.local.yaml"
PROFILE_LOCAL_PATH = CONFIG_DIR / "profile.local.yaml"


def _deep_merge(base: dict, over: dict) -> dict:
    for k, v in (over or {}).items():
        if isinstance(v, dict) and isinstance(base.get(k), dict):
            _deep_merge(base[k], v)
        else:
            base[k] = v
    return base


def set_override(keys: list[str], value: Any) -> None:
    """Записать параметр в data/overrides.yaml (вложенный ключ). Идемпотентно."""
    data = _read_yaml(OVERRIDES_PATH)
    d = data
    for k in keys[:-1]:
        if not isinstance(d.get(k), dict):
            d[k] = {}
        d = d[k]
    d[keys[-1]] = value
    OVERRIDES_PATH.parent.mkdir(parents=True, exist_ok=True)
    temp_path = None
    try:
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=OVERRIDES_PATH.parent,
                                         delete=False) as fh:
            temp_path = Path(fh.name)
            yaml.safe_dump(data, fh, allow_unicode=True, sort_keys=False)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(temp_path, OVERRIDES_PATH)
    finally:
        if temp_path is not None:
            temp_path.unlink(missing_ok=True)


def operator_defines_channels(config_local_path: Path, overrides_path: Path) -> bool:
    """True when the operator's own settings set `tg_monitor.channels` (an empty list counts).

    Only the raw files are checked for the key: the shared `config.yaml` is not the operator's own list.
    Read errors propagate to the caller.
    """
    for path in (config_local_path, overrides_path):
        data = _read_yaml(path)
        monitor = data.get("tg_monitor") if isinstance(data, dict) else None
        if isinstance(monitor, dict) and "channels" in monitor:
            return True
    return False


def load_profiles(root: Path, resumes) -> dict[str, Profile]:
    profiles = {}
    for binding in resumes:
        if binding.key in profiles:
            raise ValueError(f"Повторяющийся ключ резюме: {binding.key!r}")
        path = root / binding.profile
        if not path.is_file():
            raise FileNotFoundError(f"Профиль резюме {binding.key!r} не найден: {path}")
        profiles[binding.key] = Profile.model_validate(_read_yaml(path))
    return profiles


def is_single_mode(root: Path) -> bool:
    return (root / "config" / "profile.local.yaml").exists()


def reload_profiles(app, textgen=None) -> bool:
    from core.privacy import refresh_private_values
    try:
        if is_single_mode(app.root):
            refresh_private_values(textgen, [app.profile])
            return True
        profiles = load_profiles(app.root, app.cfg.resumes)
        app.profiles = profiles
        if profile_is_empty(app.profile) and app.cfg.resumes:
            app.profile = profiles[app.cfg.resumes[0].key]
        refresh_private_values(textgen, [app.profile, *profiles.values()])
        return True
    except Exception:
        logging.getLogger(__name__).warning("Не удалось перезагрузить профили", exc_info=True)
        return False


def load_cfg(config_path: Path = CONFIG_PATH, config_local_path: Path | None = None) -> Config:
    # Дефолт резолвится в момент вызова, а не при импорте (#125): иначе monkeypatch
    # констант в тестах не действовал бы и тесты зависели от реальных файлов оператора.
    if config_local_path is None:
        config_local_path = CONFIG_LOCAL_PATH
    raw = _read_yaml(config_path)
    if config_local_path.is_file():
        _deep_merge(raw, _read_yaml(config_local_path))
    _deep_merge(raw, _read_yaml(OVERRIDES_PATH))
    return Config.model_validate(raw)


def load_app(
    config_path: Path = CONFIG_PATH,
    profile_path: Path | None = None,
    config_local_path: Path | None = None,
    profile_local_path: Path | None = None,
) -> App:
    # Дефолты local-путей — в момент вызова (та же причина, что в load_cfg, #125).
    if config_local_path is None:
        config_local_path = CONFIG_LOCAL_PATH
    if profile_local_path is None:
        profile_local_path = PROFILE_LOCAL_PATH
    explicit = profile_path is not None
    profile_path = profile_path or PROFILE_PATH
    settings = Settings()
    cfg = load_cfg(config_path, config_local_path)
    profiles: dict[str, Profile] = {}
    if profile_local_path.is_file():
        # Локальный профиль оператора — АВТОРИТЕТНЫЙ single-profile режим: перекрывает
        # resumes-биндинги из конфига. Локальные профили на резюме хранятся отдельно;
        # profiles остаётся пустым, потребители используют {"default": profile}.
        profile = Profile.model_validate(_read_yaml(profile_local_path))
    elif cfg.resumes:
        profiles = load_profiles(PROJECT_ROOT, cfg.resumes)
        profile = profiles[cfg.resumes[0].key]
    elif profile_path.is_file():
        if not explicit:
            logging.getLogger(__name__).warning(
                "Устаревший профиль %s находится в игнорируемом git расположении. "
                "Переименуй его в config/profile.local.yaml для одного профиля или в "
                "config/profile.<key>.local.yaml и добавь привязку resumes.", profile_path,
            )
        profile = Profile.model_validate(_read_yaml(profile_path))
    else:
        logging.getLogger(__name__).warning(
            "Профиль кандидата не найден: нет config/profile.local.yaml, resumes пуст и нет %s. "
            "Создай профиль из config/profile.example.yaml или через /onboard в боте.", profile_path,
        )
        profile = Profile()

    config_file_channels = {c.strip().lstrip('@').lower() for c in cfg.tg_monitor.channels}
    # домёрживаем каналы, добавленные ботом (data/extra_channels.txt)
    if EXTRA_CHANNELS_PATH.exists():
        existing = {c.lstrip("@").lower() for c in cfg.tg_monitor.channels}
        for line in EXTRA_CHANNELS_PATH.read_text(encoding="utf-8").splitlines():
            ch = line.strip()
            if ch and not ch.startswith("#") and ch.lstrip("@").lower() not in existing:
                cfg.tg_monitor.channels.append(ch)
                existing.add(ch.lstrip("@").lower())

    # исключаем каналы, убранные авто-пруннингом (data/removed_channels.txt)
    removed = removed_channels()
    if removed:
        cfg.tg_monitor.channels = [c for c in cfg.tg_monitor.channels
                                   if c.lstrip("@").lower() not in removed]

    return App(settings=settings, cfg=cfg, profile=profile, profiles=profiles,
               config_file_channels=config_file_channels)


def append_extra_channel(username: str) -> None:
    """Дописать канал в data/extra_channels.txt (идемпотентно)."""
    uname = "@" + username.lstrip("@")
    EXTRA_CHANNELS_PATH.parent.mkdir(parents=True, exist_ok=True)
    existing = set()
    if EXTRA_CHANNELS_PATH.exists():
        existing = {l.strip().lstrip("@").lower()
                    for l in EXTRA_CHANNELS_PATH.read_text(encoding="utf-8").splitlines()
                    if l.strip()}
    if uname.lstrip("@").lower() not in existing:
        with EXTRA_CHANNELS_PATH.open("a", encoding="utf-8") as fh:
            fh.write(uname + "\n")


def removed_channels() -> set[str]:
    if not REMOVED_CHANNELS_PATH.exists():
        return set()
    return {line.strip().lstrip('@').lower()
            for line in REMOVED_CHANNELS_PATH.read_text(encoding='utf-8').splitlines()
            if line.strip() and not line.strip().startswith('#')}


def add_removed_channel(username: str) -> None:
    """Пометить канал как убранный из пула (data/removed_channels.txt), идемпотентно."""
    uname = "@" + username.lstrip("@")
    REMOVED_CHANNELS_PATH.parent.mkdir(parents=True, exist_ok=True)
    existing = removed_channels()
    if uname.lstrip("@").lower() not in existing:
        with REMOVED_CHANNELS_PATH.open("a", encoding="utf-8") as fh:
            fh.write(uname + "\n")


if __name__ == "__main__":
    # Быстрая проверка: python -m core.config
    app = load_app()
    print("Конфиг и профиль прочитаны успешно.")
    print("Модель генерации:", app.cfg.models.generation)
    print("Модель релевантности:", app.cfg.models.relevance)
    print("Каналов в мониторинге:", len(app.cfg.tg_monitor.channels))
    print("ANTHROPIC_API_KEY задан:", bool(app.settings.anthropic_api_key))
    print("OWNER_TG_ID задан:", bool(app.settings.owner_tg_id))
