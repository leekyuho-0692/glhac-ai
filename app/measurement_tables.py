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
    "analyte": r"항목|parameter|\btests?\b(?!\s+results?\b)|\bitems?\b|analyte|target|구분|축종|species|유전자|동물종|종\s*판별|jenis",
    "sample_id": r"시료(?:명)?|검체(?:명)?|\bsamples?\b|\bsampel\b|\blot\b",
    "result": r"결과|측정값|\bresults?\b|\bhasil\b",
}


def _roles(label):
    return {key for key, pattern in _LABELS.items() if re.search(pattern, str(label or ""), re.I)}


def role(label):
    # A mixed header, e.g. "Result / Limit", has no unambiguous role.
    # Parentheses may name a control, not just a unit. Keep their role words.
    roles = _roles(label)
    return next(iter(roles)) if len(roles) == 1 else "unknown"


def header_index(rows):
    for index, row in enumerate(rows[:12]):
        roles = [role(cell) for cell in row]
        if "analyte" in roles and any(r in roles for r in ("result", "unit", "control", "limit", "lod", "method", "sample_id")):
            return index
    return None


def _header_blocks(grid, index, external_header=None):
    """Partition vertical blocks; a lower role label always overrides its parent."""
    if index is None:
        return []
    starts = [index]
    levels = {index: []}
    uncertain = set()
    previous_header = index
    for r in range(index + 1, len(grid)):
        if r == previous_header + 1 and any(_roles(c) for c in grid[r]):
            levels[starts[-1]].append(r)
            previous_header = r
        elif header_index([grid[r]]) == 0:
            starts.append(r)
            levels[r] = []
            previous_header = r
        elif any(_roles(c) for c in grid[r]) and all(
                not c or _roles(c) or re.fullmatch(r"notes?|remarks?|비고|[-—]", c, re.I) for c in grid[r]):
            # A later role-only row without an analyte heading is a possible
            # new block, never permission to reuse the earlier result column.
            starts.append(r)
            levels[r] = []
            uncertain.add(r)
            previous_header = r
    blocks = []
    for number, start in enumerate(starts):
        header = list(external_header if start == -1 else grid[start])
        ambiguous = start in uncertain or any(c is None or role(c) == "unknown" and _roles(c) for c in header)
        for r in levels[start]:
            lower = grid[r]
            ambiguous |= len(lower) != len(header)
            resolved = []
            for c in range(max(len(header), len(lower))):
                upper = header[c] if c < len(header) else None
                child = lower[c] if c < len(lower) else None
                upper_role, lower_role = role(upper), role(child)
                # An empty analyte label can inherit the named analyte column.
                # An unnamed sample/result column cannot establish a role.
                inherit = not child and upper_role == "analyte"
                ambiguous |= not inherit and (lower_role == "unknown" or
                    upper_role != "unknown" and upper_role != lower_role)
                resolved.append(upper if inherit else child)
            header = resolved
        blocks.append({"header": header, "header_row": start,
                       "header_end": levels[start][-1] if levels[start] else start,
                       "end_row": starts[number + 1] if number + 1 < len(starts) else len(grid),
                       "ambiguous_header": bool(ambiguous)})
    return blocks


def header_at(table, row):
    """Select only the header block covering this persisted row."""
    blocks = table.get("header_blocks")
    if blocks is None:
        blocks = _header_blocks(table.get("rows", []), table.get("header_row"), table.get("header", []))
    for block in blocks:
        if block["header_row"] <= row < block["end_row"]:
            return block
    if blocks:
        return None
    return {"header": table.get("header", []), "header_row": table.get("header_row"),
            "header_end": table.get("header_row"), "ambiguous_header": table.get("ambiguous_header")}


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
    blocks = _header_blocks(grid, -1 if external else index, chosen if external else None)
    table = {"source": source, "page": page, "sheet": sheet, "bbox": bbox,
             "header": chosen, "header_row": -1 if external else index,
             "rows": grid, "ambiguous_cells": [list(c) for c in ambiguous_cells],
             "header_blocks": blocks,
             "ambiguous_header": any(b["ambiguous_header"] for b in blocks), "truncated": truncated,
             # A header supplied from outside the grid (PDF text above the
             # table border) may be one level of a larger header we cannot see.
             "external_header": bool(header and any(str(c or "").strip() for c in header))}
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
