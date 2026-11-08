# core/direction.py — классификатор направления канала

## Назначение
Чистый классификатор направления вакансий канала (11 категорий: hr/engineering/data/product/design/
marketing/sales/finance/support_ops/mixed/other), **независимо от жанра и бизнес-домена**. Ось отдельная от
`catalog.py` (тот судит «постит ли вакансии вообще»): здесь — «вакансии КОГО постит». Нужен для разметки
каталога по всем направлениям, из которого при онборде берётся выборка под профиль.

## Публичные функции
- `direction_scores(posts) -> dict[str,int]` — сколько ПОСТОВ с маркером направления (не повторения
  слова внутри поста). Матч по границе слова через `_kw_hit`.
- `classify_direction(posts, *, min_hits=2, min_margin=0.34) -> (direction, confidence)` — выбирает
  направление при достаточном числе постов И отрыве от второго места; при нескольких направлениях без
  лидера — `("mixed", 0.0)`, при недостатке сигналов — `("other", 0.0)`.
  Уверенность = (доля лидера среди всех попаданий) × (относительный отрыв от второго).

## Инварианты-грабли
- **Класс A: матч по границе слова** (`_kw_hit`), не подстрокой.
- **Маркеры — только профессии/специализации, НЕ домены** (`crypto`/`fintech` НЕ маркеры): сфера
  компании не говорит, кого она нанимает. `media buyer` → marketing, `trader` → finance.
- **Порог отрыва `min_margin` намеренный:** криптоканал с HR и dev вакансиями НЕ должен принудительно
  попасть в одну категорию — при неоднозначности отдаём `mixed`.
- `domain_scores(posts)` считает посты по доменным маркерам; `classify_domain(posts, category=None, *,
  min_hits=2, min_share=0.2)` выбирает домен по числу и доле постов, при равенстве — по порядку
  `DOMAINS` (hft, fintech, crypto, web3, igaming, none). Иначе категория TGStat «Криптовалюты» /
  «Букмекерство» даёт crypto / igaming, либо none. `TARGET_DOMAINS` исключает igaming. Вместо `defi`
  используется `defi protocol`: префикс `defi` ошибочно совпадает с definition. Для HFT и fintech
  используются уточнённые фразы quantitative trading/trader, merchant acquiring и payment provider/processing/gateway
  или payments company; `dapp` исключён из-за совпадения с dapper. `crypto` и `крипт` сохранены.
- `hr` вперёд не приоритизируется — все направления равны (урок: HR-центричность выбрасывала 212 job-каналов).

## Связи
- **Зовёт:** `core.text_match._kw_hit` (08.11: `kw_pattern`/`_kw_hit` вынесены из `part_tg_monitor.filtering` в чистый `core/text_match.py` — ядро больше не зависит от части; `filtering` их ре-экспортирует).
- **Кто зовёт:** `scripts/catalog_label_directions.py` (keyword-метка + LLM-уточнение shortlist).
  Результат пишется в колонку `channel_catalog.direction` через `core/db`.

- `profile_direction(profile)` — явное или выведенное по ролям направление профиля.
- `active_directions(app)` — текущие направления профилей с резервным target_direction.
- `DIRECTION_LABELS` и `direction_label(direction)` — русские названия для интерфейса; неизвестный код возвращается без изменений.
