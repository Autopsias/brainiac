"""XLSX handler — openpyxl. One `## Sheet: <name>` section per sheet, rendered
as a Markdown table (headers retained). Formula collapse (HARDENED, per the
session brief): prefer the last-computed CACHED value (``data_only=True``); a
formula with no cached value (never opened in Excel) falls back to the raw
formula text tagged `(formula, uncomputed)` rather than crashing or silently
dropping the cell."""
from __future__ import annotations

import logging
from pathlib import Path
from typing import Any

from .base import (
    ExtractResult, Handler, density_gate, encrypted_office_gate, ooxml_expansion_gate,
)
from ...security.concealment import SheetWalk
from .tables import rows_to_markdown

logger = logging.getLogger(__name__)

try:
    import openpyxl
    from openpyxl.reader import drawings as _drawings

    # read_only skips the pictures of a normal sheet, but NOT those of a sheet
    # without cells: openpyxl gives them to Pillow with every decoder on. We never
    # use them, and this is openpyxl's own "no Pillow, drop images" switch.
    setattr(_drawings, "PILImage", None)  # noqa: B010 — a plain assignment is a type error
    _HAS_OPENPYXL = True
except ImportError:  # pragma: no cover
    _HAS_OPENPYXL = False

MAX_XLSX_BYTES = 100 * 1024 * 1024
MAX_ROWS_PER_SHEET = 20_000  # cap runaway sheets rather than hang
# openpyxl pads every row to the DECLARED sheet width (up to 16,384 columns), so
# a 4.8 KB file declaring A1:XFD1048576 took 37-58 s; cap the width we read.
MAX_COLS_PER_SHEET = 200


def _open_workbooks(path: Path) -> tuple[Any, Any | None] | ExtractResult:
    try:
        size = path.stat().st_size
    except OSError:
        size = 0
    if size > MAX_XLSX_BYTES:
        return ExtractResult.quarantine("file_too_large")
    locked = encrypted_office_gate(path)
    if locked is not None:
        return locked
    bomb = ooxml_expansion_gate(path)
    if bomb is not None:
        return bomb
    try:
        values = openpyxl.load_workbook(str(path), data_only=True, read_only=True)
    except Exception as exc:  # noqa: BLE001 — quarantines the file as xlsx_extraction_error, admitting no text
        return ExtractResult.quarantine(
            "xlsx_extraction_error",
            warnings=[f"{type(exc).__name__}: {exc}"],
        )
    try:
        formulas = openpyxl.load_workbook(str(path), data_only=False, read_only=True)
    except Exception:  # fail-open: formulas are optional; cached values were already read  # noqa: BLE001 — logs and continues without formulas
        logger.debug("xlsx formula workbook could not be opened; formulas skipped", exc_info=True)
        formulas = None
    return values, formulas


def _sheet_rows(
    values_sheet: Any,
    formulas_sheet: Any | None,
    name: str,
    warnings: list[str],
    walk: SheetWalk,
) -> list[list[object]]:
    rows: list[list[object]] = []
    # Read one column more than we keep: a file can leave out the width of its sheets.
    read = MAX_COLS_PER_SHEET + 1
    too_wide = (values_sheet.max_column or 0) > MAX_COLS_PER_SHEET
    if formulas_sheet is not None:
        row_pairs = zip(
            values_sheet.iter_rows(max_col=read), formulas_sheet.iter_rows(max_col=read))
    else:
        row_pairs = ((row, None) for row in values_sheet.iter_rows(max_col=read))
    for row_index, (value_row, formula_row) in enumerate(row_pairs, start=1):
        if row_index > MAX_ROWS_PER_SHEET:
            warnings.append(f"sheet {name!r} truncated at {MAX_ROWS_PER_SHEET} rows")
            break
        too_wide = too_wide or any(
            cell.value is not None for cell in value_row[MAX_COLS_PER_SHEET:])
        value_row = value_row[:MAX_COLS_PER_SHEET]
        shown = [
            _cell_value(cell.value, formula_row, column_index)
            for column_index, cell in enumerate(value_row)
        ]
        for cell, value in zip(value_row, shown):
            walk.cell(cell, value)
        rows.append(shown)
    if too_wide:
        warnings.append(f"sheet {name!r} is wider than {MAX_COLS_PER_SHEET} columns; "
                        "the columns after that are not read")
    elif values_sheet.max_column is None:
        warnings.append(f"sheet {name!r} does not record its width; "
                        f"columns after {MAX_COLS_PER_SHEET} are not read, if there are any")
    return rows


def _cell_value(value: object, formula_row: Any | None, column_index: int) -> object:
    if value is not None or formula_row is None or column_index >= len(formula_row):
        return value
    formula = formula_row[column_index].value
    if isinstance(formula, str) and formula.startswith("="):
        return f"{formula} (formula, uncomputed)"
    return value


def _render_workbooks(values: Any, formulas: Any | None) -> ExtractResult:
    sections: list[str] = []
    warnings: list[str] = []
    walk = SheetWalk()
    try:
        for number, name in enumerate(values.sheetnames, start=1):
            if values[name] not in values.worksheets:  # only a diagram
                warnings.append(f"sheet {name!r} has no cells, only a diagram; it is not read")
                continue
            walk.sheet(values[name], number)
            formula_sheet = formulas[name] if formulas is not None else None
            rows = _sheet_rows(values[name], formula_sheet, name, warnings, walk)
            sections.append(f"## Sheet: {name}\n\n" + rows_to_markdown(rows))
    except Exception as exc:  # noqa: BLE001 — quarantines the file as xlsx_extraction_error, admitting no text
        return ExtractResult.quarantine(
            "xlsx_extraction_error",
            warnings=[f"{type(exc).__name__}: {exc}"],
        )
    finally:
        values.close()
        if formulas is not None:
            formulas.close()
    body = "\n".join(sections)
    reason = density_gate(body)
    if reason:
        return ExtractResult.quarantine(reason)
    return ExtractResult(
        markdown=body,
        warnings=warnings,
        metadata={"sheet_count": len(sections), "concealed": walk.runs},
    )


class XlsxHandler(Handler):
    # .xlsm is the same package plus a VBA part; openpyxl reads it and never
    # runs the macros (keep_vba defaults to False).
    extensions = (".xlsx", ".xlsm")
    dependency_name = "openpyxl"

    @classmethod
    def available(cls) -> bool:
        return _HAS_OPENPYXL

    @classmethod
    def extract(cls, path: Path) -> ExtractResult:
        if not _HAS_OPENPYXL:
            return ExtractResult.quarantine("missing_dependency:openpyxl")
        workbooks = _open_workbooks(path)
        if isinstance(workbooks, ExtractResult):
            return workbooks
        return _render_workbooks(*workbooks)
