"""Preassessment measurement contract: preserve observations, gate every decision."""
from copy import deepcopy
import json
import math
import re
from types import SimpleNamespace

from . import measurement_tables as tables

HALAL_PARAMETERS = {"ethanol_pct", "pork_dna"}
REASONS = {
    "plain_text_only": "구조화 결과 셀 없음 — 원문 확인 필요",
    "not_test_report": "시험성적서 표제 미확인",
    "not_in_source": "원문 근거 미확인",
    "ambiguous_structure": "병합셀·다단 머리글 또는 열 역할 불명확",
    "unit_unconfirmed": "결과 셀·열의 단위 미확인",
    "conflicting_paths": "구조화 표와 평문/기존 추출값 불일치",
    "unparsed_result": "결과 셀 해석 확인 필요",
    "non_result_control": "대조군 셀 — 시료 결과 아님",
    "non_result_limit": "기준·규격 셀 — 시료 결과 아님",
    "non_result_lod": "검출·정량한계 셀 — 시료 결과 아님",
    "non_result_method": "시험방법 셀 — 시료 결과 아님",
}


def metadata(measurement):
    if isinstance(measurement, dict):
        return dict(measurement.get("measurement_meta") or measurement)
    try:
        return dict(json.loads(measurement.note or "{}").get("measurement_meta", {}))
    except (ValueError, TypeError, AttributeError):
        return {}


def _get(obj, key, default=None):
    return obj.get(key, default) if isinstance(obj, dict) else getattr(obj, key, default)


def _unit(raw):
    from . import intake
    found = {intake._unit_key(m[0]) for m in re.finditer(intake._QUANT_UNIT, raw or "", re.I)}
    if re.fullmatch(r"\s*(?:detect|qualitative|정성|검출/불검출|positive/negative|kualitatif)\s*", raw or "", re.I):
        found.add("detect")
    return found


def _keys(label):
    from . import intake
    keys = []
    label = label or ""
    for key, pattern in intake._QUANT_PATTERNS.items():
        for match in re.finditer(pattern.replace("|납", "|(?<![가-힣])납(?![가-힣])"), label, re.I):
            if match[0].lower() in ("as", "cd", "pb", "hg"):
                # A symbol must be an actual cell/line label, not English "as"
                # in a sentence. Existing regex candidates are still retained.
                if (label[:match.start()].strip(" |\t") or not re.match(
                        r"\s*(?:$|[:|\t(]|[<>≤≥\d.]|ND\b)", label[match.end():], re.I)):
                    continue
            keys.append(key)
            break
    if intake._PORK_MARKER.search(label or ""):
        keys.append("pork_dna")
    return keys


def _parse_cell(key, raw, unit):
    from . import intake
    raw = str(raw or "")
    if key == "pork_dna":
        head = re.split(r"\s*[(\[]", raw.strip(), 1)[0]
        negative = r"ND|not[ -]*detected|non[ -]*detected|negative|negatif|tidak\s+terdeteksi|불\s*검출|음성"
        positive = r"detected|positive|positif|terdeteksi|검출|양성"
        value = (0.0 if re.fullmatch(negative, head, re.I) else
                 1.0 if re.fullmatch(positive, head, re.I) else None)
        if value is not None:
            # Written detection words supply the qualitative unit in this cell.
            tail = raw.strip()[len(head):]
            safe_tail = not tail or bool(re.fullmatch(r"\s*\((?:LO[DQ]\s*)?[<≤]?\s*[\d.,]+(?:\s*\w+)?\)\s*", tail, re.I))
            return value, {"unit": "detect", "source_unit": "detect",
                           **({} if safe_tail else {"reason": "unparsed_result", "qualifier": "unparsed"})}
        if unit == "detect" and re.fullmatch(r"[01](?:\.0+)?", raw.strip()):
            return float(raw), {"unit": "detect", "source_unit": "detect"}
        return None, {"unit": "detect", "qualifier": "unparsed", "reason": "unparsed_result"}
    label = {"ethanol_pct": "Ethanol", "lead_ppm": "Lead", "cadmium_ppm": "Cadmium",
             "mercury_ppm": "Mercury", "arsenic_ppm": "Arsenic"}[key]
    candidate = label + ": " + raw
    match = re.search(intake._QUANT_PATTERNS[key], candidate, re.I)
    parsed = intake._quant_result(key, candidate, match, unit if unit != "detect" else None, strict=True)
    return parsed or intake._quant_review(key, raw)


def _cell(key, table, r, c, a):
    """Re-read roles, units and value from the persisted grid, never cached claims."""
    block = tables.header_at(table, r)
    if block is None:
        return None
    header, rows = block["header"], table.get("rows", [])
    try:
        row, label, raw = rows[r], rows[r][a], rows[r][c]
    except (IndexError, TypeError):
        return None
    if not isinstance(raw, str) or key not in _keys(label):
        return None
    roles = [tables.role(h) for h in header]
    role = roles[c] if c < len(roles) else "unknown"
    analytes = [i for i, role in enumerate(roles) if role == "analyte"]
    # A single analyte column can be anywhere. In parallel tables the next
    # analyte header ends this subtable; never borrow its result/unit column.
    start, end = (0, len(row)) if len(analytes) <= 1 else (
        a, next((i for i in analytes if i > a), len(row)))
    merged = {tuple(cell) for cell in table.get("ambiguous_cells", [])}
    header_row, header_end = block["header_row"], block["header_end"]
    bad = (table.get("truncated") or table.get("ambiguous_header") or block.get("ambiguous_header") or header_row is None
           or r <= header_end or len(header) != len(row) or a not in analytes or not start <= c < end
           or (r, c) in merged or (r, a) in merged
           or any(header_row <= mr <= header_end for mr, mc in merged) or len(_keys(label)) != 1)
    if key == "pork_dna":
        from . import intake
        # A combined species label cannot attribute one result to pork alone.
        # Unknown target words remain review evidence instead of being guessed.
        remainder = intake._PORK_TEST_MARKER.sub("", intake._PORK_MARKER.sub("", str(label)))
        bad |= bool(re.sub(r"[\W_\d]+", "", remainder))
    # Row labels identify controls; a positive control below/above the sample
    # is evidence, but cannot establish the sample's outcome.
    if any(re.search(tables._LABELS["control"], str(cell or ""), re.I)
           for cell in row):
        role = "control"
    units = _unit(raw)
    if c < len(header):
        units |= _unit(header[c])
    for i in range(start, min(end, len(roles))):
        if roles[i] == "unit":
            units |= _unit(row[i])
            bad |= (r, i) in merged
    unit = next(iter(units)) if len(units) == 1 else None
    value, meta = _parse_cell(key, raw, unit)
    if key == "pork_dna" and meta.get("source_unit") == "detect" and not units:
        unit = "detect"
    reason = ("non_result_" + role if role in ("control", "limit", "lod", "method") else
              "ambiguous_structure" if bad or role != "result" else
              "unit_unconfirmed" if not unit else meta.get("reason"))
    return {"value": value, **meta, "raw": raw, "source_unit": unit,
            "evidence": " | ".join(str(v or "") for v in row), "reason": reason,
            "column_role": role, "origin": "table", "page": table.get("page"), "sheet": table.get("sheet"),
            "cell": {"row": r, "column": c, "analyte_column": a}}


def observations(fields):
    for t, table in enumerate(fields.get("_tables", [])):
        if table.get("source") not in ("pdf", "xlsx", "docx"):
            continue
        previous_labels = {}
        for r, row in enumerate(table.get("rows", [])):
            block = tables.header_at(table, r)
            if block is None or (block["header_row"] is not None and r <= block["header_row"]
                                 and not any(_keys(label) for label in row)):
                previous_labels = {}
                continue
            roles = [tables.role(h) for h in block["header"]]
            analytes = [a for a, label in enumerate(row) if _keys(label) and (
                block.get("ambiguous_header") or a >= len(roles) or roles[a] in ("analyte", "unknown"))]
            for a, keys in previous_labels.items():
                if a >= len(row) or row[a] is not None:
                    continue
                for c, raw in enumerate(row):
                    if not raw or c >= len(roles) or roles[c] != "result":
                        continue
                    for key in keys:
                        value, meta = _parse_cell(key, raw, None)
                        yield key, {**meta, "value": value, "raw": raw, "origin": "table",
                            "reason": "ambiguous_structure", "column_role": "unknown",
                            "evidence": " | ".join(str(v or "") for v in row),
                            "cell": {"table": t, "row": r, "column": c, "analyte_column": a}}
            previous_labels = {a: _keys(row[a]) for a in analytes}
            for a in analytes:
                for key in _keys(row[a]):
                    for c, raw in enumerate(row):
                        if c == a or not raw or (not block.get("ambiguous_header") and
                                               c < len(roles) and roles[c] in ("analyte", "unit")):
                            continue
                        if not re.search(r"\d|不|불|검출|음성|양성|ND\b|detect|posit|negat|terdeteksi|^\s*[-+]\s*$", raw, re.I):
                            continue
                        item = _cell(key, table, r, c, a)
                        if item:
                            item["cell"]["table"] = t
                            yield key, item


def _report(document, table=None):
    from . import measurement_context as context
    text = _get(document, "text_full") or _get(document, "text_excerpt") or ""
    filename = _get(document, "filename", "") or ""
    # Manufacturing reports are ingredient evidence, not analytical reports.
    if re.search(r"품목\s*제조\s*보고서", filename):
        return False
    report = bool(context._REPORT.search(filename) and not context._SDS.search(filename))
    pages = text.split("\f")
    page = table.get("page") if table else None
    if page:
        if type(page) is not int or not 1 <= page <= len(pages):
            # Missing page boundaries cannot disprove an earlier SDS heading.
            return False if context._SDS.search(text) else report
        pages = pages[:page]
    for number, content in enumerate(pages):
        headings = [line for line in content.splitlines() if line.strip()][:20]
        if number == len(pages) - 1 and any(context._heading(context._SDS, line) for line in headings):
            return False  # mixed/unresolved headings on the table's page
        for line in headings:
            if context._heading(context._SDS, line):
                report = False
            elif context._heading(context._REPORT, line):
                report = not bool(re.search(r"품목\s*제조\s*보고서", line))
    return report


def _simple_table(table):
    """Strong evidence only from a plain standard report table.

    Exactly one header block, a single header row with one unambiguous role per
    labelled cell, no role labels in the row directly above it (a parent or
    merged header), and no header-like row inside the data area. Anything else
    — multi-level headers, stacked method/control/limit blocks, composite
    labels such as "Spec / LOD" — stays needs_review.
    """
    rows = table.get("rows", []) or []
    header_row = table.get("header_row")
    # The header must be a row inside the grid; an external (PDF text) header,
    # used or merely offered, may hide parent levels — never strong.
    if header_row is None or header_row < 0 or table.get("external_header"):
        return False
    blocks = table.get("header_blocks")
    if blocks is None:
        blocks = tables._header_blocks(rows, header_row, table.get("header", []))
    if len(blocks) != 1:
        return False
    block = blocks[0]
    if block.get("ambiguous_header") or block["header_row"] != block["header_end"]:
        return False
    if any(len(tables._roles(cell)) > 1 for cell in block["header"] if cell):
        return False
    # Any role label above the header (a vertically merged parent group or a
    # third header level, e.g. "Positive control"/"Spec" spanning rows 1-2)
    # makes column meaning depend on rows we do not resolve.
    if any(tables._roles(cell) for row in rows[:header_row] for cell in row if cell):
        return False
    header_like = {"result", "unit", "control", "limit", "lod", "method"}
    for row in rows[block["header_end"] + 1:]:
        # Data rows carry values and an analyte/sample label. A role label in the
        # data area ("Spec / LOD", "Method", "Positive control") means another
        # header block or a control row: the table is not a plain report table.
        if any(cell and (len(tables._roles(cell)) > 1 or tables._roles(cell) & header_like) for cell in row):
            return False
    return True


def strong_evidence(measurement, document):
    """I2/I3: report title AND exact native result cell AND its unit AND role.

    A plain-text observation, unknown/mixed/merged column, contextual number,
    conflicting path or altered cell can never be strong.
    """
    if document is None:
        return False
    meta = metadata(measurement)
    key, value = _get(measurement, "param_key"), _get(measurement, "value")
    proof = meta.get("cell")
    if meta.get("origin") != "table" or not isinstance(proof, dict) or meta.get("conflict") or meta.get("context_reason"):
        return False
    try:
        table = (_get(document, "fields", {}) or {}).get("_tables", [])[proof["table"]]
        if any(type(proof[k]) is not int or proof[k] < 0 for k in ("table", "row", "column", "analyte_column")):
            return False
        if table.get("source") not in ("pdf", "xlsx", "docx") or not _report(document, table):
            return False
        if not _simple_table(table):
            return False
        actual = _cell(key, table, proof["row"], proof["column"], proof["analyte_column"])
    except (KeyError, IndexError, TypeError, ValueError):
        return False
    if not actual or actual.get("reason") or not actual.get("source_unit") or actual["column_role"] != "result":
        return False
    if actual["raw"] != meta.get("raw") or actual.get("value") != value:
        return False
    return all(actual.get(k) == meta.get(k) for k in ("qualifier", "lod", "lower", "upper", "source_unit"))


def _identity(item):
    identity = {k: item.get(k) for k in ("value", "qualifier", "lod", "lower", "upper", "raw", "cell", "evidence", "line")}
    # SQL Float returns 1.0 for an original integer 1; reprocessing must not
    # create a second observation merely because JSON spells that differently.
    for key in ("value", "lod", "lower", "upper"):
        if isinstance(identity[key], (int, float)) and not isinstance(identity[key], bool):
            identity[key] = float(identity[key])
    return json.dumps(identity, sort_keys=True, ensure_ascii=False)


def _append(group, key, item):
    items = group.setdefault(key, [])
    identity = _identity(item)
    for prior in items:
        if _identity(prior) == identity:
            if item.get("previous_verdict") == "fail":
                prior["previous_verdict"] = "fail"
            return
    items.append(dict(item))


def field_observations(fields):
    for key, value in (fields.get("measurements") or {}).items():
        if key == "pork_dna_unclear":
            if value:
                yield "pork_dna", {"value": None, "qualifier": "unparsed", "reason": "unparsed_result"}
            continue
        meta = (fields.get("measurements_meta") or {}).get(key) or {}
        items = meta.get("observations") or [{**meta, "value": value}]
        yield from ((key, dict(v)) for v in items)
        if value is not None and not any(v.get("value") == value for v in items):
            yield key, {"value": value, "origin": "existing", "reason": "conflicting_paths"}


def _pack(fields, group):
    values, metas = {}, {}
    for key, items in group.items():
        # Prefer a numeric observation before an unparsed native result cell.
        representative = max(items, key=lambda v: (isinstance(v.get("value"), (int, float)),
            v.get("origin") == "table" and v.get("column_role") == "result",
            v.get("value") if isinstance(v.get("value"), (int, float)) else float('-inf')))
        values[key] = representative.get("value")
        metas[key] = {**{k: v for k, v in representative.items() if k != "value"}, "observations": items}
    if group:
        fields.update(measurements=values, measurements_meta=metas)


def collect(fields, text, doc_type="coa_msds", filename=""):
    """Merge native, fallback and pre-existing candidates, without overwriting one."""
    from . import intake
    fields = deepcopy(fields)
    native = getattr(text, "parse_fields", {})
    for key in ("_tables", "_tables_truncated", "_tables_error"):
        if key in native:
            fields[key] = deepcopy(native[key])
    group = {}
    for key, item in field_observations(fields):
        _append(group, key, item)
    for key, item in observations(fields):
        _append(group, key, item)
    meta = {}
    values = intake._extract_measurements(text, meta)
    lines = text.splitlines()
    for key, item in field_observations({"measurements": values, "measurements_meta": meta}):
        item.setdefault("origin", "plain_text")
        if not item.get("evidence"):
            line = item.get("line")
            item["evidence"] = lines[line - 1] if line and line <= len(lines) else next(
                (line for line in lines if key in _keys(line)), "")
        _append(group, key, item)
    # A regex that cannot parse a labelled result still leaves the source line
    # for review, including ND notes, controls and unknown/misaligned tables.
    for number, line in enumerate(lines, 1):
        keys = _keys(line)
        # C① masks the concentration in the main parser. The edition must
        # still retain an analyte followed by a wrapped medium as review.
        if keys and number < len(lines) and intake._mask_test_media(lines[number]) != lines[number]:
            line = line + "\n" + lines[number]
        for key in keys:
            if (not re.search(r"\d|ND\b|검출|음성|양성|detect|posit|negat|terdeteksi|[|:]\s*[-+]", line, re.I)
                    or any(item.get("evidence") == line.strip() or item.get("evidence") == line
                           for item in group.get(key, []))):
                continue
            _append(group, key, {"value": None, "raw": line, "evidence": line, "line": number,
                                 "origin": "plain_text", "qualifier": "unparsed", "reason": "unparsed_result"})
    # Only cross-path differences count here, not the control/LOD/spec cells.
    for items in group.values():
        native_values = {v["value"] for v in items if v.get("origin") == "table"
                         and v.get("column_role") == "result" and v.get("value") is not None and not v.get("reason")}
        other_values = {v["value"] for v in items if v.get("origin") != "table" and v.get("value") is not None}
        if native_values and other_values - native_values:
            for item in items:
                if item.get("column_role", "result") == "result":
                    item["conflict"] = True
    _pack(fields, group)
    return annotate(fields, text, doc_type, filename)


def annotate(fields, text, doc_type, filename):
    from . import intake, measurement_context as context, main
    fields, contexts = context.filter_fields(fields, text, doc_type, filename)
    document = SimpleNamespace(fields=fields, text_full=text, filename=filename, doc_type=doc_type)
    group = {}
    for key, item in field_observations(fields):
        if key not in main.QUANT_CRITERIA:
            _append(group, key, item)
            continue
        previous = item.get("previous_verdict") or main._quant_verdict(key, item.get("value"), item)
        strong = strong_evidence({"param_key": key, **item}, document)
        grounded = strong or intake.measurement_in_source(key, item, text)
        if item.get("context_reason"):
            reason = item["context_reason"]
        elif item.get("conflict"):
            reason = "conflicting_paths"
        elif (item.get("reason") or "").startswith("non_result_"):
            reason = item["reason"]
        elif any(item.get(k) is not None for k in ("value", "lod", "lower", "upper")) and not grounded:
            reason = "not_in_source"
        elif item.get("origin") == "table":
            reason = "not_test_report" if not _report(document) else item.get("reason") or "ambiguous_structure"
        else:
            reason = "plain_text_only"
        if strong:
            reason = None
        confirmed = strong and main._quant_verdict(key, item.get("value"), item) in ("pass", "fail")
        if strong and not confirmed:
            reason = "unconfirmed_result"
        item.update(state="context_noted" if item.get("context_reason") else "confirmed" if confirmed else "needs_review",
                    filename=filename, in_source=bool(grounded), reason=reason,
                    reason_text=context.REASONS.get(reason) or REASONS.get(reason, reason or ""))
        if not strong:
            item["previous_verdict"] = previous
            if reason == "not_in_source":
                item.update(source_review="원문 근거 미확인", previous_value=item.get("value"))
        if not item.get("evidence"):
            source = context.locate(key, item, text, contexts)
            item["evidence"] = source.get("evidence") or item.get("raw") or ""
        _append(group, key, item)
    _pack(fields, group)
    return fields


def numeric_verdict(measurement):
    """What the number alone suggests (pass/fail/review) — never a decision."""
    from . import main
    numeric = main._quant_verdict(_get(measurement, "param_key"), _get(measurement, "value"), metadata(measurement))
    return numeric if numeric in ("pass", "fail") else "review"


def verdict(measurement, document):
    """Pre-assessment never confirms a measurement (사용자 결정 2026-12-11).

    Every measurement verdict is "review": a suspected fail is surfaced to the
    reviewer as a prominent ground, and the reviewer decides. strong_evidence
    stays available as supporting information only.
    """
    return "review"


def apply(db, case, document):
    """Store every candidate and legacy row through the existing write boundary."""
    from . import main, models
    from .intake_write_service import document_snapshot, write_document_fields
    main.lock_chain_tail(db, "measurements:" + case.case_id)
    db.flush()
    fields = deepcopy(document.fields or {})
    existing = db.query(models.MaterialMeasurement).filter_by(
        case_id=case.case_id, document_id=document.document_id, recorded_by="ai").all()
    group = {}
    for key, item in field_observations(fields):
        _append(group, key, item)
    for row in existing:
        meta = metadata(row)
        meta.setdefault("previous_verdict", row.verdict)
        _append(group, row.param_key, {**meta, "value": row.value})
    _pack(fields, group)
    text = document.text_full or document.text_excerpt or ""
    fields = collect(fields, text, document.doc_type, document.filename)
    write_document_fields(db, document, base_fields=document_snapshot(document), new_fields=fields,
                          source="measurement_evidence")
    materials = db.query(models.Material).filter_by(case_id=case.case_id).all()
    material_id = next((m.material_id for m in materials if m.material_id == document.material_id), None)
    if material_id is None:
        def words(value):
            return " " + re.sub(r"[\W_]+", " ", (value or "").casefold()).strip() + " "
        source = words((document.filename or "") + "\n" + text)
        matches = [m.material_id for m in materials if m.name and words(m.name) in source]
        if len(matches) == 1:
            material_id = matches[0]
    by_identity = {}
    for row in existing:
        by_identity.setdefault((row.param_key, _identity({**metadata(row), "value": row.value})), []).append(row)
    count, seen = 0, set()
    for key, item in field_observations(fields):
        if key not in main.QUANT_CRITERIA:
            continue
        identity = (key, _identity(item))
        matches = by_identity.get(identity, [])
        row = matches.pop(0) if matches else models.MaterialMeasurement(
            case_id=case.case_id, document_id=document.document_id, param_key=key, recorded_by="ai")
        db.add(row)
        row.material_id, row.value = material_id, item.get("value")
        row.unit = main.QUANT_CRITERIA[key]["unit"]
        row.lab_name = fields.get("issuer")
        row.note = json.dumps({"measurement_meta": {k: v for k, v in item.items() if k != "value"},
                               "occurrence": count}, ensure_ascii=False)
        row.verdict = verdict(row, document)
        seen.add(row)
        count += 1
    # Duplicate legacy rows retain their value and evidence as review records.
    for row in existing:
        if row not in seen:
            meta = metadata(row)
            meta.update(previous_verdict=meta.get("previous_verdict") or row.verdict,
                        state="needs_review", reason="not_in_source", filename=document.filename)
            row.note = json.dumps({"measurement_meta": meta}, ensure_ascii=False)
            row.verdict = "review"
    db.flush()
    return count
