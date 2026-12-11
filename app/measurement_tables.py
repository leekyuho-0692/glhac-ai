"""Bounded native cell grids. Plain text never acquires native-table provenance."""
import logging
import re

log = logging.getLogger(__name__)
MAX_TABLES = 80
MAX_ROWS = 400
MAX_COLUMNS = 32
MAX_CELL_CHARS = 2000
MAX_CHARS = 200000
MAX_CELLS = 20000

_LABELS = {
    "control": r"control|kontrol|대조(?:군)?|\bNTC\b|\b[PN]C\b",
    "lod": r"\bLO[DQ]\b|검출\s*한계|정량\s*한계|detection\s+limit|quantitation\s+limit",
    "limit": r"\bspec(?:ification)?s?\b|\blimits?\b|\bmax(?:imum)?\b|기준|규격|batas|syarat",
    "method": r"methods?|시험\s*방법|검사\s*방법|metode",
    "unit": r"\bunits?\b|단위|satuan",
    "analyte": r"항목|parameter|\btests?\b|\bitems?\b|analyte|target|구분|축종|species|유전자|동물종|종\s*판별|jenis",
    "result": r"결과|시료|검체|판정|\bresults?\b|\bsamples?\b|\bhasil\b|\bsampel\b",
}


def role(label):
    # A mixed header, e.g. "Result / Limit", has no unambiguous role.
    # Parentheses may name a control, not just a unit. Keep their role words.
    label = str(label or "")
    roles = {key for key, pattern in _LABELS.items() if re.search(pattern, label, re.I)}
    return next(iter(roles)) if len(roles) == 1 else "unknown"


def header_index(rows):
    for index, row in enumerate(rows[:12]):
        roles = [role(cell) for cell in row]
        if "analyte" in roles and any(r in roles for r in ("result", "unit", "control", "limit", "lod")):
            return index
    return None


def append_table(fields, rows, *, source, page=None, sheet=None, bbox=None, header=None,
                 ambiguous_cells=()):
    """Retain exact strings (including whitespace); mark any cut/merge as uncertain."""
    tables = fields.setdefault("_tables", [])
    used_chars = sum(sum(len(c or "") for r in t["rows"] for c in r) +
                     sum(len(c or "") for c in t["header"]) for t in tables)
    used_cells = sum(sum(len(r) for r in t["rows"]) for t in tables)
    if len(tables) >= MAX_TABLES or used_chars >= MAX_CHARS or used_cells >= MAX_CELLS:
        fields["_tables_truncated"] = True
        return
    grid, truncated = [], False
    for row in rows:
        if len(grid) >= MAX_ROWS or used_chars >= MAX_CHARS or used_cells >= MAX_CELLS:
            truncated = True
            break
        cells = []
        for cell in row:
            if len(cells) >= MAX_COLUMNS or used_cells >= MAX_CELLS:
                truncated = True
                break
            value = None if cell is None else str(cell)
            if value is not None:
                budget = min(MAX_CELL_CHARS, MAX_CHARS - used_chars)
                if len(value) > budget:
                    value, truncated = value[:budget], True
                used_chars += len(value)
            cells.append(value)
            used_cells += 1
        grid.append(cells)
    if not grid:
        return
    index = header_index(grid)
    external = index is None and header and header_index([header]) == 0
    chosen = list(header) if external else grid[index] if index is not None else []
    bounded_header = []
    for cell in chosen[:MAX_COLUMNS]:
        value = None if cell is None else str(cell)
        if value is not None:
            budget = min(MAX_CELL_CHARS, max(0, MAX_CHARS - used_chars))
            if len(value) > budget:
                value, truncated = value[:budget], True
            used_chars += len(value)
        bounded_header.append(value)
    truncated |= len(chosen) > MAX_COLUMNS
    chosen = bounded_header
    # No propagation of merged headers. Multiple header levels are deliberately
    # review-only; a later feature may resolve them without weakening the gate.
    multi = index is not None and index + 1 < len(grid) and any(
        role(c) == "result" for c in grid[index + 1])
    if index is not None:
        # A worksheet can contain several differently arranged tables. Never
        # apply the first result header to a later specification/control block.
        multi |= any(header_index([row]) == 0 and [role(c) for c in row] != [role(c) for c in chosen]
                     for row in grid[index + 1:])
    table = {"source": source, "page": page, "sheet": sheet, "bbox": bbox,
             "header": chosen, "header_row": -1 if external else index,
             "rows": grid, "ambiguous_cells": [list(c) for c in ambiguous_cells],
             "ambiguous_header": bool(multi or any(c is None for c in chosen)), "truncated": truncated}
    tables.append(table)
    if truncated:
        fields["_tables_truncated"] = True


def pdf_page(fields, page):
    if len(fields.get("_tables", [])) >= MAX_TABLES:
        fields["_tables_truncated"] = True
        return
    try:
        for table in page.find_tables().tables:
            append_table(fields, table.extract(), source="pdf", page=page.number + 1,
                         bbox=list(table.bbox), header=table.header.names if table.header.external else None)
    except Exception as exc:
        # Native extraction failure cannot invalidate text/OCR already read.
        log.info("Native table extraction unavailable on page %s: %s", page.number + 1, type(exc).__name__)
        fields["_tables_error"] = "native_table_extraction_failed"


def xlsx(fields, workbook):
    for ws in workbook.worksheets:
        append_table(fields, ws.iter_rows(values_only=True), source="xlsx", sheet=ws.title)
        if fields.get("_tables_truncated"):
            break


def docx(fields, document):
    for number, table in enumerate(document.tables, 1):
        rows, merged, seen = [], [], {}
        for r, row in enumerate(table.rows[:MAX_ROWS + 1]):
            values = []
            for c, cell in enumerate(row.cells[:MAX_COLUMNS + 1]):
                # python-docx exposes a merged cell at several grid coordinates.
                if cell._tc in seen:
                    merged.extend([seen[cell._tc], (r, c)])
                else:
                    seen[cell._tc] = (r, c)
                values.append(cell.text)
            rows.append(values)
        append_table(fields, rows, source="docx", page=None, sheet=str(number), ambiguous_cells=merged)
        if fields.get("_tables_truncated"):
            break
