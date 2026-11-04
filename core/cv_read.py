"""Извлечение текста резюме из локальных файлов."""
from pathlib import Path
import re

from docx import Document
from docx.table import Table
from docx.text.paragraph import Paragraph
from pypdf import PdfReader


def _docx_text(path: Path) -> str:
    doc = Document(path)

    def blocks(parent):
        for child in parent._element.body.iterchildren() if hasattr(parent._element, "body") else parent._tc.iterchildren():
            if child.tag.endswith("}p"):
                yield Paragraph(child, parent).text
            elif child.tag.endswith("}tbl"):
                table = Table(child, parent)
                for row in table.rows:
                    for cell in row.cells:
                        yield from blocks(cell)

    return "\n".join(blocks(doc))


def read_cv(path: str | Path) -> str:
    path = Path(path)
    if not path.is_file():
        raise FileNotFoundError(f"Файл CV не найден: {path}")
    suffix = path.suffix.lower()
    if suffix not in {".docx", ".pdf", ".txt", ".md"}:
        raise ValueError(f"Неподдерживаемый формат CV: {suffix}")
    try:
        if suffix == ".docx":
            text = _docx_text(path)
        elif suffix == ".pdf":
            text = "\n".join(page.extract_text() or "" for page in PdfReader(path).pages)
        else:
            try:
                text = path.read_text(encoding="utf-8-sig")
            except UnicodeDecodeError:
                text = path.read_text(encoding="cp1251")
    except OSError:
        raise
    except Exception as exc:
        raise ValueError(f"Не удалось прочитать CV: {path}") from exc
    text = re.sub(r"[^\S\r\n]+", " ", text)
    text = re.sub(r"\s*\n\s*", "\n", text).strip()
    if len(re.sub(r"\s", "", text)) < 50:
        raise ValueError("CV пустой или не распознан")
    return text
