"""Document generation, template support, reading, and reopen-based structural verification."""

from __future__ import annotations

import asyncio
import csv
import re
from pathlib import Path
from typing import Any, Literal

import docx
import openpyxl
from openpyxl.styles import Font as XlFont
from openpyxl.styles import PatternFill as XlFill
from openpyxl.utils import get_column_letter
from pptx import Presentation
from pptx.util import Inches
from pydantic import BaseModel, Field
from pypdf import PdfReader
from reportlab.lib import colors
from reportlab.lib.pagesizes import LETTER
from reportlab.lib.styles import getSampleStyleSheet
from reportlab.platypus import Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle

from backend.app.config import Settings
from backend.core.permissions import PermissionEngine

DocumentFormat = Literal["docx", "xlsx", "pptx", "pdf", "csv"]


class DocxSectionSpec(BaseModel):
    heading: str = ""
    paragraphs: list[str] = Field(default_factory=list)
    bullets: list[str] = Field(default_factory=list)
    table_headers: list[str] = Field(default_factory=list)
    table_rows: list[list[str]] = Field(default_factory=list)


class ExcelSheetSpec(BaseModel):
    name: str = Field(min_length=1, max_length=31)
    headers: list[str] = Field(default_factory=list)
    rows: list[list[Any]] = Field(default_factory=list)
    freeze_header: bool = True


class PptxSlideSpec(BaseModel):
    title: str
    bullets: list[str] = Field(default_factory=list)
    notes: str = ""
    table_headers: list[str] = Field(default_factory=list)
    table_rows: list[list[str]] = Field(default_factory=list)


class DocumentGenerationResult(BaseModel):
    format: DocumentFormat
    path: str
    title: str
    size_bytes: int
    verified: bool
    verification: dict[str, Any]


class DocumentInspectionResult(BaseModel):
    path: str
    format: str
    size_bytes: int
    text: str
    metadata: dict[str, Any] = Field(default_factory=dict)


def _safe_filename(name: str, ext: str) -> str:
    stem = Path(name).stem if "." in name else name
    cleaned = re.sub(r"[^A-Za-z0-9._-]+", "_", stem.strip()).strip("._") or "document"
    return f"{cleaned}.{ext.lstrip('.')}"


class OfficeDocumentEngine:
    """Generates, reads, and structurally verifies Word, Excel, PowerPoint, PDF, and CSV files."""

    def __init__(self, settings: Settings, permissions: PermissionEngine) -> None:
        self._settings = settings
        self._permissions = permissions

    def resolve_output_path(self, output_path: str, ext: str) -> Path:
        raw = output_path.strip()
        if not raw:
            raise ValueError("Output path or filename cannot be empty.")
        candidate = Path(raw)
        if not candidate.is_absolute():
            # Allow filenames or relative subpaths under JARVIS office output dir
            candidate = self._settings.office_output_dir / candidate
        if candidate.suffix.lower() != f".{ext.lstrip('.')}":
            candidate = Path(f"{candidate}.{ext.lstrip('.')}")
        resolved = self._permissions.validate_write_path(str(candidate))
        self._permissions._assert_not_protected_path(resolved)
        resolved.parent.mkdir(parents=True, exist_ok=True)
        return resolved

    def resolve_read_path(self, file_path: str) -> Path:
        resolved = self._permissions.validate_read_path(file_path)
        self._permissions._assert_not_protected_path(resolved)
        if not resolved.is_file():
            raise FileNotFoundError(f"Document '{resolved}' does not exist.")
        return resolved

    @staticmethod
    def _replace_docx_placeholders(doc: docx.Document, placeholders: dict[str, str]) -> None:
        if not placeholders:
            return
        for para in doc.paragraphs:
            for k, v in placeholders.items():
                token = f"{{{{{k}}}}}"
                if token in para.text:
                    para.text = para.text.replace(token, v)
        for table in doc.tables:
            for row in table.rows:
                for cell in row.cells:
                    for k, v in placeholders.items():
                        token = f"{{{{{k}}}}}"
                        if token in cell.text:
                            cell.text = cell.text.replace(token, v)

    async def create_docx(
        self,
        *,
        filename: str,
        title: str,
        subtitle: str = "",
        sections: list[DocxSectionSpec] | None = None,
        template_path: str | None = None,
        placeholders: dict[str, str] | None = None,
        required_terms: list[str] | None = None,
    ) -> DocumentGenerationResult:
        out_path = self.resolve_output_path(filename, "docx")
        tpl_path = self.resolve_read_path(template_path) if template_path else None
        sec_list = list(sections or [])
        tokens = dict(placeholders or {})
        must_contain = [title, *(required_terms or [])]

        def _build_and_verify() -> dict[str, Any]:
            doc = docx.Document(str(tpl_path)) if tpl_path else docx.Document()
            if tpl_path and tokens:
                self._replace_docx_placeholders(doc, tokens)
            if title and (not tpl_path or "title" not in tokens):
                doc.add_heading(title, level=0)
            if subtitle:
                doc.add_paragraph(subtitle)
            for sec in sec_list:
                if sec.heading:
                    doc.add_heading(sec.heading, level=1)
                for p in sec.paragraphs:
                    doc.add_paragraph(p)
                for b in sec.bullets:
                    doc.add_paragraph(b, style="List Bullet")
                if sec.table_headers or sec.table_rows:
                    cols = len(sec.table_headers) or (
                        len(sec.table_rows[0]) if sec.table_rows else 1
                    )
                    table = doc.add_table(rows=0, cols=cols)
                    table.style = "Table Grid"
                    if sec.table_headers:
                        hdr_cells = table.add_row().cells
                        for idx, h in enumerate(sec.table_headers):
                            hdr_cells[idx].text = str(h)
                    for r in sec.table_rows:
                        row_cells = table.add_row().cells
                        for idx in range(min(cols, len(r))):
                            row_cells[idx].text = str(r[idx])
            doc.save(str(out_path))

            # Independent verification: reopen with python-docx and inspect text/tables
            reopened = docx.Document(str(out_path))
            para_text = "\n".join(p.text for p in reopened.paragraphs if p.text.strip())
            table_text = "\n".join(
                cell.text for tbl in reopened.tables for row in tbl.rows for cell in row.cells
            )
            full_text = f"{para_text}\n{table_text}"
            missing = [t for t in must_contain if t and t not in full_text]
            return {
                "paragraphs": len(reopened.paragraphs),
                "tables": len(reopened.tables),
                "missing_terms": missing,
                "verified": len(missing) == 0 and len(reopened.paragraphs) > 0,
            }

        ver = await asyncio.to_thread(_build_and_verify)
        size = await asyncio.to_thread(lambda: out_path.stat().st_size)
        return DocumentGenerationResult(
            format="docx",
            path=str(out_path),
            title=title,
            size_bytes=size,
            verified=bool(ver["verified"]),
            verification=ver,
        )

    async def create_xlsx(
        self,
        *,
        filename: str,
        title: str,
        sheets: list[ExcelSheetSpec],
        template_path: str | None = None,
    ) -> DocumentGenerationResult:
        if not sheets:
            raise ValueError("At least one Excel sheet specification is required.")
        out_path = self.resolve_output_path(filename, "xlsx")
        tpl_path = self.resolve_read_path(template_path) if template_path else None

        def _build_and_verify() -> dict[str, Any]:
            wb = openpyxl.load_workbook(str(tpl_path)) if tpl_path else openpyxl.Workbook()
            if not tpl_path and wb.active is not None:
                wb.remove(wb.active)

            header_fill = XlFill(start_color="1F4E78", end_color="1F4E78", fill_type="solid")
            header_font = XlFont(bold=True, color="FFFFFF")

            for spec in sheets:
                ws = wb[spec.name] if spec.name in wb.sheetnames else wb.create_sheet(spec.name)
                if spec.headers:
                    ws.append(spec.headers)
                    hdr_row_idx = ws.max_row
                    for col_idx in range(1, len(spec.headers) + 1):
                        cell = ws.cell(row=hdr_row_idx, column=col_idx)
                        cell.fill = header_fill
                        cell.font = header_font
                    if spec.freeze_header:
                        ws.freeze_panes = f"A{hdr_row_idx + 1}"
                for row in spec.rows:
                    ws.append(list(row))
                for col in ws.columns:
                    col_letter = get_column_letter(col[0].column)
                    max_len = max((len(str(c.value or "")) for c in col), default=8)
                    ws.column_dimensions[col_letter].width = min(max(max_len + 4, 10), 48)

            wb.save(str(out_path))
            wb.close()

            # Reopen cleanly via openpyxl and check sheet structure & non-empty rows
            reopened = openpyxl.load_workbook(str(out_path), data_only=False)
            try:
                expected_names = [s.name for s in sheets]
                missing_sheets = [
                    name for name in expected_names if name not in reopened.sheetnames
                ]
                sheet_stats = {
                    name: {
                        "rows": reopened[name].max_row,
                        "columns": reopened[name].max_column,
                    }
                    for name in expected_names
                    if name in reopened.sheetnames
                }
                verified = not missing_sheets and all(
                    sheet_stats[s.name]["rows"] >= (len(s.rows) + (1 if s.headers else 0))
                    for s in sheets
                )
                return {
                    "sheets": reopened.sheetnames,
                    "missing_sheets": missing_sheets,
                    "sheet_stats": sheet_stats,
                    "verified": verified,
                }
            finally:
                reopened.close()

        ver = await asyncio.to_thread(_build_and_verify)
        size = await asyncio.to_thread(lambda: out_path.stat().st_size)
        return DocumentGenerationResult(
            format="xlsx",
            path=str(out_path),
            title=title,
            size_bytes=size,
            verified=bool(ver["verified"]),
            verification=ver,
        )

    async def create_pptx(
        self,
        *,
        filename: str,
        title: str,
        subtitle: str = "",
        slides: list[PptxSlideSpec],
        template_path: str | None = None,
    ) -> DocumentGenerationResult:
        out_path = self.resolve_output_path(filename, "pptx")
        tpl_path = self.resolve_read_path(template_path) if template_path else None

        def _build_and_verify() -> dict[str, Any]:
            prs = Presentation(str(tpl_path)) if tpl_path else Presentation()
            if not tpl_path:
                title_slide = prs.slides.add_slide(prs.slide_layouts[0])
                if title_slide.shapes.title:
                    title_slide.shapes.title.text = title
                if subtitle and len(title_slide.placeholders) > 1:
                    title_slide.placeholders[1].text = subtitle

            for s in slides:
                layout_idx = 1 if len(prs.slide_layouts) > 1 else 0
                slide = prs.slides.add_slide(prs.slide_layouts[layout_idx])
                if slide.shapes.title:
                    slide.shapes.title.text = s.title
                if s.bullets and len(slide.placeholders) > 1:
                    tf = slide.placeholders[1].text_frame
                    tf.text = s.bullets[0]
                    for item in s.bullets[1:]:
                        p = tf.add_paragraph()
                        p.text = item
                        p.level = 0
                if s.table_headers or s.table_rows:
                    cols = len(s.table_headers) or (len(s.table_rows[0]) if s.table_rows else 1)
                    total_rows = (1 if s.table_headers else 0) + len(s.table_rows)
                    tbl_shape = slide.shapes.add_table(
                        total_rows, cols, Inches(0.8), Inches(4.0), Inches(8.2), Inches(2.2)
                    )
                    table = tbl_shape.table
                    r_offset = 0
                    if s.table_headers:
                        for c_idx, h in enumerate(s.table_headers):
                            table.cell(0, c_idx).text = str(h)
                        r_offset = 1
                    for r_idx, row in enumerate(s.table_rows):
                        for c_idx in range(min(cols, len(row))):
                            table.cell(r_offset + r_idx, c_idx).text = str(row[c_idx])
                if s.notes:
                    slide.notes_slide.notes_text_frame.text = s.notes

            prs.save(str(out_path))

            # Independent reopen verification via python-pptx
            reopened = Presentation(str(out_path))
            slide_titles = [
                sl.shapes.title.text for sl in reopened.slides if sl.shapes.title is not None
            ]
            expected_min = len(slides) + (0 if tpl_path else 1)
            missing_titles = [s.title for s in slides if s.title not in slide_titles]
            return {
                "slide_count": len(reopened.slides),
                "slide_titles": slide_titles,
                "missing_titles": missing_titles,
                "verified": len(reopened.slides) >= expected_min and len(missing_titles) == 0,
            }

        ver = await asyncio.to_thread(_build_and_verify)
        size = await asyncio.to_thread(lambda: out_path.stat().st_size)
        return DocumentGenerationResult(
            format="pptx",
            path=str(out_path),
            title=title,
            size_bytes=size,
            verified=bool(ver["verified"]),
            verification=ver,
        )

    async def create_pdf(
        self,
        *,
        filename: str,
        title: str,
        subtitle: str = "",
        sections: list[DocxSectionSpec] | None = None,
        required_terms: list[str] | None = None,
    ) -> DocumentGenerationResult:
        out_path = self.resolve_output_path(filename, "pdf")
        sec_list = list(sections or [])
        must_contain = [title, *(required_terms or [])]

        def _build_and_verify() -> dict[str, Any]:
            styles = getSampleStyleSheet()
            story: list[Any] = [
                Paragraph(title, styles["Title"]),
                Spacer(1, 8),
            ]
            if subtitle:
                story.append(Paragraph(subtitle, styles["Normal"]))
                story.append(Spacer(1, 10))
            for sec in sec_list:
                if sec.heading:
                    story.append(Paragraph(sec.heading, styles["Heading2"]))
                    story.append(Spacer(1, 4))
                for p in sec.paragraphs:
                    story.append(Paragraph(p, styles["Normal"]))
                    story.append(Spacer(1, 4))
                for b in sec.bullets:
                    story.append(Paragraph(f"&bull; {b}", styles["Normal"]))
                    story.append(Spacer(1, 2))
                if sec.table_headers or sec.table_rows:
                    data: list[list[str]] = []
                    if sec.table_headers:
                        data.append([str(h) for h in sec.table_headers])
                    for row in sec.table_rows:
                        data.append([str(c) for c in row])
                    tbl = Table(data, repeatRows=1 if sec.table_headers else 0)
                    tbl.setStyle(
                        TableStyle(
                            [
                                ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#1F4E78")),
                                ("TEXTCOLOR", (0, 0), (-1, 0), colors.whitesmoke),
                                ("GRID", (0, 0), (-1, -1), 0.5, colors.grey),
                                ("FONTNAME", (0, 0), (-1, 0), "Helvetica-Bold"),
                                ("PADDING", (0, 0), (-1, -1), 5),
                            ]
                        )
                    )
                    story.append(Spacer(1, 6))
                    story.append(tbl)
                    story.append(Spacer(1, 8))

            doc = SimpleDocTemplate(str(out_path), pagesize=LETTER, title=title)
            doc.build(story)

            # Independent reopen verification via pypdf
            reader = PdfReader(str(out_path))
            extracted = "\n".join((page.extract_text() or "") for page in reader.pages)
            missing = [t for t in must_contain if t and t not in extracted]
            return {
                "page_count": len(reader.pages),
                "extracted_chars": len(extracted),
                "missing_terms": missing,
                "verified": len(reader.pages) >= 1 and len(missing) == 0,
            }

        ver = await asyncio.to_thread(_build_and_verify)
        size = await asyncio.to_thread(lambda: out_path.stat().st_size)
        return DocumentGenerationResult(
            format="pdf",
            path=str(out_path),
            title=title,
            size_bytes=size,
            verified=bool(ver["verified"]),
            verification=ver,
        )

    async def create_csv(
        self,
        *,
        filename: str,
        title: str,
        headers: list[str],
        rows: list[list[Any]],
    ) -> DocumentGenerationResult:
        out_path = self.resolve_output_path(filename, "csv")

        def _build_and_verify() -> dict[str, Any]:
            with out_path.open("w", newline="", encoding="utf-8") as fh:
                writer = csv.writer(fh)
                if headers:
                    writer.writerow(headers)
                for row in rows:
                    writer.writerow(["" if v is None else v for v in row])

            with out_path.open("r", newline="", encoding="utf-8") as fh:
                parsed = list(csv.reader(fh))
            expected_rows = len(rows) + (1 if headers else 0)
            headers_ok = not headers or (len(parsed) > 0 and parsed[0] == headers)
            return {
                "row_count": len(parsed),
                "headers": parsed[0] if parsed else [],
                "verified": headers_ok and len(parsed) == expected_rows,
            }

        ver = await asyncio.to_thread(_build_and_verify)
        size = await asyncio.to_thread(lambda: out_path.stat().st_size)
        return DocumentGenerationResult(
            format="csv",
            path=str(out_path),
            title=title,
            size_bytes=size,
            verified=bool(ver["verified"]),
            verification=ver,
        )

    async def inspect_document(
        self, file_path: str, *, max_chars: int = 20000
    ) -> DocumentInspectionResult:
        """Read and extract text & structural metadata from supported office documents."""
        resolved = self.resolve_read_path(file_path)
        ext = resolved.suffix.lower()

        def _extract() -> tuple[str, dict[str, Any]]:
            if ext == ".docx":
                doc = docx.Document(str(resolved))
                chunks = [p.text for p in doc.paragraphs if p.text.strip()]
                for tbl in doc.tables:
                    for row in tbl.rows:
                        chunks.append(" | ".join(c.text.strip() for c in row.cells))
                return "\n".join(chunks), {
                    "paragraphs": len(doc.paragraphs),
                    "tables": len(doc.tables),
                }
            if ext == ".xlsx":
                wb = openpyxl.load_workbook(str(resolved), data_only=False)
                try:
                    lines: list[str] = []
                    for name in wb.sheetnames:
                        ws = wb[name]
                        lines.append(f"[Sheet: {name}]")
                        for row in ws.iter_rows(values_only=True):
                            if any(v is not None for v in row):
                                lines.append(" | ".join("" if v is None else str(v) for v in row))
                    return "\n".join(lines), {"sheets": wb.sheetnames}
                finally:
                    wb.close()
            if ext == ".pptx":
                prs = Presentation(str(resolved))
                lines = []
                for idx, slide in enumerate(prs.slides, start=1):
                    lines.append(f"[Slide {idx}]")
                    for shape in slide.shapes:
                        if (
                            getattr(shape, "has_text_frame", False)
                            and shape.text_frame.text.strip()
                        ):
                            lines.append(shape.text_frame.text.strip())
                return "\n".join(lines), {"slides": len(prs.slides)}
            if ext == ".pdf":
                reader = PdfReader(str(resolved))
                pages = [(p.extract_text() or "").strip() for p in reader.pages]
                return "\n\n".join(p for p in pages if p), {"pages": len(reader.pages)}
            if ext == ".csv":
                with resolved.open("r", newline="", encoding="utf-8") as fh:
                    rows = list(csv.reader(fh))
                return "\n".join(", ".join(r) for r in rows), {"rows": len(rows)}
            if ext in {".txt", ".md", ".json", ".log", ".yaml", ".yml"}:
                txt = resolved.read_text(encoding="utf-8", errors="replace")
                return txt, {"lines": len(txt.splitlines())}
            raise ValueError(f"Unsupported document format '{ext}'.")

        raw_text, meta = await asyncio.to_thread(_extract)
        size = await asyncio.to_thread(lambda: resolved.stat().st_size)
        return DocumentInspectionResult(
            path=str(resolved),
            format=ext.lstrip("."),
            size_bytes=size,
            text=raw_text[:max_chars],
            metadata=meta,
        )
