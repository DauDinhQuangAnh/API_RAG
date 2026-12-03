from __future__ import annotations

import io
import re
from typing import Any

from docx import Document
from fastapi import HTTPException
from openpyxl import load_workbook
import pdfplumber

def _extract_non_pdf_document_text(
    file_name: str, raw_content: bytes, extension: str
) -> str:
    try:
        if extension == ".docx":
            return _extract_docx_text(raw_content)
        if extension == ".xlsx":
            return _extract_xlsx_text(raw_content)
        if extension in {".txt", ".text", ".md"}:
            return _decode_text_file(raw_content)
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(
            status_code=400,
            detail=f"Failed to read {extension.lstrip('.').upper()} file: {exc}",
        ) from exc

    raise HTTPException(status_code=400, detail=f"Unsupported file type: {file_name}")


def _extract_pdf_pages(raw_content: bytes) -> list[tuple[int, str]]:
    pages: list[tuple[int, str]] = []
    with pdfplumber.open(io.BytesIO(raw_content)) as pdf:
        for page_number, page in enumerate(pdf.pages, start=1):
            page_text = page.extract_text(x_tolerance=1, y_tolerance=3) or ""
            page_text = _clean_pdf_page_text(page_text)
            if page_text:
                pages.append((page_number, page_text))
    return pages


def _extract_pdf_pages_with_tables(raw_content: bytes) -> list[dict[str, Any]]:
    pages: list[dict[str, Any]] = []
    with pdfplumber.open(io.BytesIO(raw_content)) as pdf:
        for page_number, page in enumerate(pdf.pages, start=1):
            page_text = page.extract_text(x_tolerance=1, y_tolerance=3) or ""
            page_text = _clean_pdf_page_text(page_text)
            try:
                raw_tables = page.extract_tables() or []
            except Exception:
                raw_tables = []

            tables = [
                {"table_index": table_index, "rows": table}
                for table_index, table in enumerate(raw_tables, start=1)
                if table
            ]
            if page_text or tables:
                pages.append(
                    {
                        "page_number": page_number,
                        "text": page_text,
                        "tables": tables,
                    }
                )
    return pages


def _clean_pdf_page_text(text: str) -> str:
    lines: list[str] = []

    for raw_line in text.splitlines():
        line = re.sub(r"[ \t]+", " ", raw_line).strip()
        if not line:
            continue
        if re.fullmatch(r"Trang\s+\d+\s*/\s*\d+", line, flags=re.IGNORECASE):
            continue
        if re.fullmatch(r"[•●○▪\-–—]+", line):
            continue
        lines.append(line)

    paragraphs: list[str] = []
    current = ""
    for line in lines:
        if not current:
            current = line
            continue

        if _should_join_pdf_line(current, line):
            current = f"{current} {line}"
        else:
            paragraphs.append(current)
            current = line

    if current:
        paragraphs.append(current)

    cleaned = "\n".join(paragraphs)
    cleaned = re.sub(r"[ \t]{2,}", " ", cleaned)
    cleaned = re.sub(r"\n{3,}", "\n\n", cleaned)
    return cleaned.strip()


def _should_join_pdf_line(previous: str, current: str) -> bool:
    if re.fullmatch(r"\d+\.", previous):
        return True
    if previous.endswith(("/", "-", "–", "—")):
        return True
    if re.search(r"[.!?;:]$", previous):
        return False
    if re.match(r"^\d+\.|^[a-zA-Z]\)", current):
        return False
    return True


def _extract_docx_text(raw_content: bytes) -> str:
    document = Document(io.BytesIO(raw_content))
    blocks: list[str] = []

    blocks.extend(paragraph.text.strip() for paragraph in document.paragraphs)
    for table in document.tables:
        for row in table.rows:
            cells = [cell.text.strip() for cell in row.cells if cell.text.strip()]
            if cells:
                blocks.append(" | ".join(cells))

    return "\n\n".join(block for block in blocks if block)


def _extract_xlsx_text(raw_content: bytes) -> str:
    workbook = load_workbook(io.BytesIO(raw_content), data_only=True, read_only=True)
    try:
        blocks: list[str] = []
        for sheet in workbook.worksheets:
            rows: list[str] = []
            for row in sheet.iter_rows(values_only=True):
                cells = [
                    str(cell).strip()
                    for cell in row
                    if cell is not None and str(cell).strip()
                ]
                if cells:
                    rows.append(" | ".join(cells))
            if rows:
                blocks.append(f"[Sheet: {sheet.title}]\n" + "\n".join(rows))
        return "\n\n".join(blocks)
    finally:
        workbook.close()


def _decode_text_file(raw_content: bytes) -> str:
    for encoding in ("utf-8-sig", "utf-16", "cp1258", "latin-1"):
        try:
            return raw_content.decode(encoding)
        except UnicodeDecodeError:
            continue

    raise HTTPException(status_code=400, detail="Failed to decode text file.")
