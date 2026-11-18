# core/letter_cv.py — CV профиля для письма-конструктора (#262)

## Назначение
I/O по краям: найти все файлы CV профиля (`data/cv/<ключ>/`, несколько языков), прочитать, выбрать CV на языке письма. Вложение в TG-аутрич — тот же файл, что взят для письма.

## Методы
- `cv_files(root, cv_path)` — указанный файл первым, затем соседи по папке; пути вне `data/cv` не берутся (`cv_path_allowed`).
- `load_cvs(root, cv_path)` → `[(файл, текст)]`; нечитаемый файл — WARN и пропуск, остальные работают.
- `pick_cv(cvs, russian)` → `(файл, текст, weak)`; `weak=True` — CV на языке письма нет.
- `cv_path_for_language(root, cv_path, russian)` — путь вложения; нет CV на языке — исходный `cv_path`.
- `cv_texts(root, cv_path)` — тексты для `TextGen.cover_letter_draft/outreach_draft`.

## Инварианты
- Кэш чтения `_CACHE` хранит одну последнюю версию на путь (mtime и размер внутри значения): правка CV вытесняет старую запись, кэш не растёт.
- Язык CV определяется по тексту, не по имени файла.

## Связи
`core/cv_read.read_cv`, `core/cv_store.cv_path_allowed`, `core/letter_build.cv_for_language`; зовут `core/text_gen.py`, `part_hh`, `part_tg_outreach`.

## Таблицы
Нет (файлы `data/cv/`).
