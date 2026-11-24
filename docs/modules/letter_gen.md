# core/letter_gen.py — удалён (#298)

I/O-обёртка конструктора #262 удалена 24.11 вместе с `generate`, `select_prompt`, `paraphrase_prompt`, `make_judge`, `extract_title` и `LetterResult`. Поля `low_facts`, `unanswered`, `unchecked`, `intro` и `company_leak` больше не входят в результаты писем.

Актуальная генерация и её публичный API описаны в [core/letter_whole.py](letter_whole.md). Результаты `LetterDraft`/`OutreachDraft` содержат `check_failures`, `judge_warnings` и `report`; единые пометки формирует `core/text_gen.validation_warnings`.
