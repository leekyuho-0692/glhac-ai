"""Closed contract tests; synthetic grids only, no new dependencies or corpus copies."""
import ast
from copy import deepcopy
import io
import itertools
import json
import os
from pathlib import Path
import random
import subprocess
import time
from types import ModuleType, SimpleNamespace
import uuid

import pytest

from app import intake, main as m, models, measurement_context
from app import measurement_evidence as evidence, measurement_tables as tables
from app.routers import preassess_edition as pe


@pytest.fixture(scope="module")
def baseline():
    """Execute only trusted repository code from the requested reference commit."""
    module = ModuleType("app.baseline_intake")
    module.__file__ = str(Path(intake.__file__))
    source = subprocess.check_output(["git", "show", "1ff98d0:app/intake.py"], text=True)
    exec(compile(source, "1ff98d0:app/intake.py", "exec"), module.__dict__)
    return module


def review_variants(start=2160):
    """Q2 review attacks: full upper headers, later method blocks, Sample rows."""
    grids = []
    for lower in ("Positive control", "대조군", "NTC", "PC", "NC", "Spec", "기준", "LOD",
                  "검출한계", "Method", "시험방법", "Result", "Hasil", "Sample", "단위", "Result / Limit"):
        grids.append([["Parameter", "Result (%)", "Result (%)"], ["", "Lot-A", lower],
                      ["Ethanol", "0.0", "2.0"], ["Arsenic", "-", ""]])
    for analyte, result, method in (("Parameter", "Result", "Method"),
                                     ("시험항목", "결과", "시험방법"), ("Target", "Hasil", "Metode")):
        grids.append([[analyte, result + " (%)", "Note"], ["Ethanol", "0.0", "-"],
                      [analyte, method, "Note"], ["Ethanol", "2.0", "GC"], ["Arsenic", "-", ""]])
    for sample, control in itertools.product(("Sample", "시료명", "Lot", "검체명"),
            ("Positive control", "Negative control", "대조군", "양성대조군", "NTC", "PC", "NC", "Kontrol positif")):
        grids.append([[sample, "Target", "Result", "Unit"], ["Lot-A", "Ethanol", "0.0", "%"],
                      [control, "Ethanol", "2.0", "%"], ["Lot-B", "Arsenic", "-", "ppm"]])
    number = start
    for source in grids:
        for order in itertools.permutations(range(3)):
            grid = [[row[i] for i in order] + row[3:] for row in source]
            yield number, grid, "Certificate of Analysis\n" + "\n".join(" | ".join(row) for row in grid)
            number += 1


def variants():
    rng = random.Random(20261211)
    labels = [
        ("시험항목", "결과", "단위", "양성대조군", "규격", "검출한계", "시험방법"),
        ("Parameter", "Sample", "Unit", "Positive control", "Spec", "LOD", "Method"),
        ("Target", "Hasil", "Satuan", "Kontrol positif", "Batas", "LOQ", "Metode"),
    ]
    for number, (language, unit_mode, decoration, control_rows, note, parallel) in enumerate(
            itertools.product(range(3), range(5), range(4), range(3), range(3), range(4))):
        a, result, unit, control, limit, lod, method = labels[language]
        names = ("에탄올", "Ethanol", "Etanol")
        cells = [(a, names[language]), (result, "2.0"), (control, "0"), (limit, "0.5"),
                 (lod, "0.01"), (method, "GC 2026"), ("No.", "1"), ("축종", "제품")]
        if unit_mode == 0:
            cells[1] = (result, "2.0 %")
        elif unit_mode in (1, 2):
            cells.insert(1 if unit_mode == 1 else 3, (unit, "%"))
        elif unit_mode == 3:
            cells[1] = (result + " (%)", "2.0")
        # unit_mode=4 intentionally has no unit.
        rng.shuffle(cells)
        header, row = [c[0] for c in cells], [c[1] for c in cells]
        if parallel:
            header += [a, result, unit]
            row += [("납", "Mercury", "Cadmium")[parallel - 1], ("0.05", "0.02", "0.1")[parallel - 1], "ppm"]
        r = [row]
        control_row = ["" for _ in row]
        control_row[header.index(a)] = "Ethanol " + control
        control_row[next(i for i, h in enumerate(header) if h.startswith(result))] = "95"
        if control_rows:
            r.insert(0 if control_rows == 1 else len(r), control_row)
        sibling = ["" for _ in row]
        sibling[header.index(a)] = "Arsenic"
        sibling[next(i for i, h in enumerate(header) if h.startswith(result))] = ("불검출 (LOQ 5)", "ND (<0.01)", "-")[note]
        r.append(sibling)
        grid = [header, *r]
        if decoration == 0:
            text = "\n".join(" | ".join(row) for row in grid)
        elif decoration == 1:
            text = "\n".join(("| " if note != 1 else "") + " | ".join(row) + (" |" if note != 0 else "") for row in grid)
        elif decoration == 2:
            text = "\n".join(["| " + " | ".join(header) + " |", "|" + "---|" * len(header),
                               *["| " + " | ".join(row) + " |" for row in r]])
        else:
            text = "\n".join("\t".join(row) for row in grid)
        yield number, grid, "Certificate of Analysis\n" + text
    yield from review_variants()


class MemoryDB:
    """Only persistence is replaced; the production draft and gate run unchanged."""
    def __init__(self, doc, rows):
        self.doc, self.rows = doc, rows

    def query(self, model):
        if model is models.IngredientOntology:
            return SimpleNamespace(all=lambda: [])  # Measurement-only fixture has no ingredient identities.
        assert model is models.MaterialMeasurement
        return self

    def filter_by(self, **kw):
        return self

    def __iter__(self):
        return iter(self.rows)

    def get(self, model, key):
        return self.doc if key == self.doc.document_id else None


def draft_runner(monkeypatch):
    monkeypatch.setattr(pe, "_document_data", lambda *a: {"status": "analyzed"})
    monkeypatch.setattr(m, "_problem_document_reasons", lambda *a: [])
    monkeypatch.setattr(pe, "_revision", lambda *a: "synthetic")
    monkeypatch.setattr(pe.preassess_materials, "project", lambda s: {
        "rows": [{"registered": True, "needs_confirmation": False}], "suspects": [], "risk_keywords": [],
        "negative_declarations": [], "context_exclusions": [], "groups": []})


def draft(fields, text):
    doc = SimpleNamespace(document_id="doc", fields=fields, text_full=text, text_excerpt="", filename="CoA.xlsx", doc_type="coa_msds")
    rows = [SimpleNamespace(param_key=key, value=item.get("value"), unit=m.QUANT_CRITERIA[key]["unit"],
        document_id="doc", measurement_id=str(i), recorded_by="ai", verdict="fail",
        note=json.dumps({"measurement_meta": item})) for i, (key, item) in enumerate(evidence.field_observations(fields))]
    sources = {"docs": [doc], "all_docs": [doc], "aggregate": {"materials": []}, "pending": []}
    return pe._build_draft(MemoryDB(doc, rows), SimpleNamespace(case_id="case"), [doc], sources=sources), doc, rows


def test_2466_table_variants_i1_i2_i3_and_main_parity(monkeypatch, baseline):
    draft_runner(monkeypatch)
    start, count = time.monotonic(), 0
    for number, grid, text in variants():
        monkeypatch.setenv("GLHAC_EDITION", "preassess")
        fields = {}
        tables.append_table(fields, grid, source="xlsx")
        fields = evidence.collect(fields, text, filename="CoA.xlsx")
        result, doc, rows = draft(fields, text)
        observed = list(evidence.field_observations(fields))
        assert any(k == "ethanol_pct" and v.get("raw") in ("2.0", "2.0 %") for k, v in observed), number
        assert any(k == "arsenic_ppm" and v.get("raw") in ("불검출 (LOQ 5)", "ND (<0.01)", "-")
                   for k, v in observed), number
        # I1: every analyte-linked native candidate survives, including nonresults.
        for key, original in evidence.observations({"_tables": fields["_tables"]}):
            assert any(k == key and v.get("raw") == original["raw"] and v.get("cell") == original["cell"]
                       for k, v in observed), (number, original)
        strong_fail = False
        for row in rows:
            meta = evidence.metadata(row)
            strong = evidence.strong_evidence(row, doc)
            if meta.get("column_role") in ("control", "limit", "lod", "method", "sample_id", "unknown"):
                assert not strong, (number, meta)
            if number >= 2160 and row.param_key == "ethanol_pct" and row.value == 2:
                assert not strong, (number, meta)
            if not strong:
                assert pe._edition_measurement_verdict(MemoryDB(doc, rows), row) == "review"
            strong_fail |= row.param_key in evidence.HALAL_PARAMETERS and strong and evidence.numeric_verdict(row) == "fail"
        assert result["recommendation"] == ("supplement" if strong_fail else "ready"), number
        # Plain text may not become strong by looking like markdown/a table.
        plain = evidence.collect({}, text, filename="CoA.txt")
        plain_result, plain_doc, plain_rows = draft(plain, text)
        assert plain_result["recommendation"] != "reject", number
        assert all(not evidence.strong_evidence(row, plain_doc) for row in plain_rows)
        monkeypatch.delenv("GLHAC_EDITION")
        actual_meta, expected_meta = {}, {}
        assert intake.extract_measurements(text, actual_meta) == baseline.extract_measurements(text, expected_meta), number
        assert actual_meta == expected_meta, number
        count += 1
    assert count == 2466
    assert time.monotonic() - start < 60 * float(os.environ.get("GLHAC_PERF_SCALE", "1"))


@pytest.mark.parametrize("key,label,raw,unit", [
    ("ethanol_pct", "Ethanol", "2.0", "%"), ("pork_dna", "Porcine DNA", "Detected", "detect")])
def test_standard_coa_halal_fail_is_strong_and_rejects(monkeypatch, key, label, raw, unit):
    monkeypatch.setenv("GLHAC_EDITION", "preassess")
    draft_runner(monkeypatch)
    for order in itertools.permutations(range(3)):
        grid = [[("Parameter", "Result", "Unit")[i] for i in order], [(label, raw, unit)[i] for i in order]]
        fields = {}; tables.append_table(fields, grid, source="xlsx")
        text = "Certificate of Analysis\n" + "\n".join(" | ".join(row) for row in grid)
        fields = evidence.collect(fields, text, filename="CoA.xlsx")
        result, doc, rows = draft(fields, text)
        assert any(row.param_key == key and evidence.strong_evidence(row, doc) for row in rows)
        # 측정값은 자동 확정하지 않는다(사용자 결정 2026-12-11): 보완 요청 + 부적합 의심 근거.
        assert result["recommendation"] == "supplement"
        assert any(g["code"] == "HALAL_MEASUREMENT_SUSPECTED_FAIL" and g["param_key"] == key and g["priority"] == "high"
                   for g in result["grounds"])


@pytest.mark.parametrize("fmt", ["pdf", "xlsx", "docx"])
def test_native_file_readers_preserve_cells_and_are_off_in_main(monkeypatch, fmt):
    grid = [["Parameter", "Result", "Unit"], ["Ethanol", "2.0", "%"]]
    if fmt == "xlsx":
        import openpyxl
        book = openpyxl.Workbook(); sheet = book.active
        sheet.append(["Certificate of Analysis"])
        for row in grid: sheet.append(row)
        stream = io.BytesIO(); book.save(stream); data = stream.getvalue()
    elif fmt == "docx":
        from docx import Document
        book = Document(); book.add_paragraph("Certificate of Analysis")
        table = book.add_table(rows=2, cols=3)
        for i, row in enumerate(grid):
            for j, value in enumerate(row): table.cell(i, j).text = value
        stream = io.BytesIO(); book.save(stream); data = stream.getvalue()
    else:
        import fitz
        book = fitz.open(); page = book.new_page()
        page.insert_text((50, 35), "Certificate of Analysis")
        for x in (50, 200, 350, 500): page.draw_line((x, 50), (x, 130))
        for y in (50, 90, 130): page.draw_line((50, y), (500, y))
        for i, row in enumerate(grid):
            for j, value in enumerate(row): page.insert_text((55 + 150*j, 75 + 40*i), value)
        data = book.tobytes(); book.close()
    monkeypatch.setenv("GLHAC_EDITION", "preassess")
    parsed = intake.parse_file("CoA." + fmt, data)
    assert parsed.parse_fields["_tables"]
    fields = evidence.collect({}, parsed, filename="CoA." + fmt)
    doc = SimpleNamespace(fields=fields, text_full=str(parsed), filename="CoA." + fmt)
    assert any(evidence.strong_evidence({"param_key": key, **item}, doc) for key, item in evidence.field_observations(fields))
    monkeypatch.delenv("GLHAC_EDITION")
    assert "_tables" not in getattr(intake.parse_file("CoA." + fmt, data), "parse_fields", {})


@pytest.fixture
def case(monkeypatch):
    monkeypatch.setenv("GLHAC_EDITION", "preassess")
    with m.SessionLocal() as db:
        org = models.Org(org_id=uuid.uuid4().hex, name="Synthetic")
        db.add(org); db.flush()
        c = models.CaseApplication(org_id=org.org_id, company_name="Synthetic")
        db.add(c); db.commit()
        yield db, c


@pytest.mark.parametrize("key,value,text", [
    ("ethanol_pct", 95, "MSDS\n11. Toxicological information\nEthanol: 95 %"),
    ("lead_ppm", 8, "No readable results"), ("pork_dna", 1, "Unreadable")])
def test_no_deletion_or_null_on_context_grounding_failure_and_reparse(case, key, value, text):
    db, c = case
    d = models.DocumentAsset(case_id=c.case_id, filename="source.pdf", doc_type="coa_msds", text_full=text,
                             fields={"measurements": {key: value}}, confidence=.99)
    db.add(d); db.commit()
    for _ in range(2):
        m._apply_document_measurements(db, c, d); db.commit()
    rows = db.query(models.MaterialMeasurement).filter_by(document_id=d.document_id).all()
    assert any(row.value == value and row.verdict == "review" for row in rows)
    initial_ids = {row.measurement_id for row in rows}
    for row in rows:
        if row.value == value:
            meta = evidence.metadata(row)
            assert meta["previous_verdict"] == "fail" and meta["filename"] == "source.pdf"
            assert meta["state"] in ("needs_review", "context_noted")
    from app.intake_write_service import document_snapshot, write_document_fields
    write_document_fields(db, d, base_fields=document_snapshot(d), new_fields={}, source="test_reparse")
    d.text_full = "Unreadable replacement"
    m._apply_document_measurements(db, c, d); db.commit()
    rows = db.query(models.MaterialMeasurement).filter_by(document_id=d.document_id).all()
    assert initial_ids <= {row.measurement_id for row in rows}
    assert any(row.value == value and row.verdict == "review" for row in rows)
    assert pe._build_draft(db, c, [d])["recommendation"] == "ready"


def test_conflicting_paths_and_modified_cell_never_confirm(monkeypatch):
    monkeypatch.setenv("GLHAC_EDITION", "preassess")
    draft_runner(monkeypatch)
    fields = {"measurements": {"ethanol_pct": 99}}
    tables.append_table(fields, [["Test", "Result", "Unit"], ["Ethanol", "2", "%"]], source="xlsx")
    fields = evidence.collect(fields, "Certificate of Analysis\nEthanol 2%", filename="CoA.xlsx")
    result, doc, rows = draft(fields, "Certificate of Analysis\nEthanol 2%")
    assert {2, 99} <= {row.value for row in rows}
    assert result["recommendation"] == "ready"
    assert all(not evidence.strong_evidence(row, doc) for row in rows)
    fields = {}; tables.append_table(fields, [["Test", "Result", "Unit"], ["Ethanol", "2", "%"]], source="xlsx")
    fields = evidence.collect(fields, "Certificate of Analysis", filename="CoA.xlsx")
    _, doc, rows = draft(fields, "Certificate of Analysis")
    row = next(row for row in rows if evidence.strong_evidence(row, doc))
    doc.fields["_tables"][0]["rows"][1][1] = "0"
    assert not evidence.strong_evidence(row, doc)


def test_merged_and_multilevel_headers_are_review_and_size_is_bounded(monkeypatch):
    monkeypatch.setenv("GLHAC_EDITION", "preassess")
    for grid in [
        [["Test", "Result (%)", None], ["Ethanol", "2", "3"]],
        [["Test", "Result (%)", "Result (%)"], ["구분", "Sample 1", "Sample 2"], ["Ethanol", "2", "3"]],
    ]:
        fields = {}; tables.append_table(fields, grid, source="pdf")
        fields = evidence.collect(fields, "Certificate of Analysis", filename="CoA.pdf")
        doc = SimpleNamespace(fields=fields, text_full="Certificate of Analysis", filename="CoA.pdf")
        assert list(evidence.field_observations(fields))
        assert not any(evidence.strong_evidence({"param_key": k, **v}, doc) for k, v in evidence.field_observations(fields))
    fields = {}
    tables.append_table(fields, itertools.repeat(["x" * 10000] * 50, 1000), source="xlsx")
    assert fields["_tables_truncated"]
    assert sum(len(c or "") for t in fields["_tables"] for row in t["rows"] for c in row) <= tables.MAX_CHARS

    fields = {}; tables.append_table(fields, [["Test", "Result", "Unit"], ["Ethanol", "2", "%"],
                                             [None, "3 %", "%"]], source="xlsx")
    fields = evidence.collect(fields, "Certificate of Analysis", filename="CoA.xlsx")
    assert any(v.get("raw") == "3 %" and v["state"] == "needs_review" for k, v in evidence.field_observations(fields))


def test_main_extraction_storage_and_verdict_match_reference(case, monkeypatch, baseline):
    monkeypatch.delenv("GLHAC_EDITION")
    db, c = case
    source = subprocess.check_output(["git", "show", "1ff98d0:app/main.py"], text=True)
    function = next(n for n in ast.parse(source).body if isinstance(n, ast.FunctionDef) and n.name == "_apply_document_measurements")
    function.decorator_list = []
    namespace = dict(vars(m))
    exec(compile(ast.Module(body=[function], type_ignores=[]), "1ff98d0:app/main.py", "exec"), namespace)
    for text in ["Ethanol: 2.5%", "Lead: 8 ppm", "Lead: ND (Detection limit: 0.01 ppm)",
                 "MSDS\n11. Toxicological information\nEthanol: 95%", "Arsenic: <0.5 ppm",
                 "Lead: max 10 ppm", "Ethanol: 1 - 3 %", "Porcine DNA: Detected",
                 "Test | Result (ppb) | LOD\nLead | 8000 | 5",
                 "Ethanol: 2.5 % Ethanol", "Alcohol: 2.5 % Ethanol"]:
        stored = []
        for parser, writer in [(baseline, namespace["_apply_document_measurements"]), (intake, m._apply_document_measurements)]:
            fields = {}; parser._measurement_fields(fields, text)
            d = models.DocumentAsset(case_id=c.case_id, filename="CoA.pdf", doc_type="coa_msds", fields=fields, text_full=text)
            db.add(d); db.commit(); writer(db, c, d); db.commit()
            rows = db.query(models.MaterialMeasurement).filter_by(document_id=d.document_id).all()
            stored.append((d.fields, sorted((row.param_key, row.value, row.unit, row.verdict,
                row.note, m._measurement_verdict(row)) for row in rows)))
        assert stored[0] == stored[1], text


def test_main_matches_reference_and_three_fixes_are_edition_only(monkeypatch, baseline):
    # Q3: 메인 판독은 날짜 역할까지 1c99df6과 동일하며 보강은 전용판에만 적용한다.
    monkeypatch.delenv("GLHAC_EDITION", raising=False)
    controls = "Target | Result | Positive control\nPorcine DNA | Not detected | Detected"
    for text in ["Arsenic\n3 % Acetic acid", "Lead | 10 % Ethanol simulant",
                 "Arsenic | 3 % Acetic acid | 5 ppm", "Lead | 10 % Ethanol | 8 ppm", "Ethanol\n2.5 % Ethanol", controls]:
        expected_meta, actual_meta = {}, {}
        assert intake.extract_measurements(text, actual_meta) == baseline.extract_measurements(text, expected_meta), text
        assert actual_meta == expected_meta, text
    monkeypatch.setenv("GLHAC_EDITION", "preassess")
    for text in ["Arsenic\n3 % Acetic acid", "Lead | 10 % Ethanol simulant"]:
        key = "arsenic_ppm" if text.startswith("Arsenic") else "lead_ppm"
        assert intake.extract_measurements(text).get(key) not in (30000, 100000)
    assert intake.extract_measurements(controls) == {"pork_dna": 0}
    monkeypatch.delenv("GLHAC_EDITION", raising=False)
    for note in ("Quality control reviewed", "Quality control | Approved"):
        ordinary = note + "\nTarget | Result\nPorcine DNA | 0"
        assert intake.extract_measurements(ordinary) == baseline.extract_measurements(ordinary)
    role = "Expiry Date: Issue Date: 2024-01-01"
    assert baseline._field_value_grounded("expiry_date", "2024-01-01", role)
    bpjph = "BPJPH\nCertificate Number: ID01234567890123456\nDiterbitkan: 2024-01-01"
    for text in (role, bpjph):
        assert intake._field_value_grounded("expiry_date", "2024-01-01", text, doc_type="halal_certificate") == baseline._field_value_grounded("expiry_date", "2024-01-01", text)
    # Date-format recovery and unrelated grounding changes are edition-only.
    for text in ["Expiry Date: 28-Sep-2026", "Expiry Date: 2021-08-31", "Lead: ND (Detection limit: 0.01 ppm)"]:
        assert intake._deterministic_fields("halal_certificate", text) == baseline._deterministic_fields("halal_certificate", text)
    assert intake._field_value_grounded("expiry_date", "2026-09-28", "Expiry Date: 28-Sep-2026", doc_type="halal_certificate") == baseline._field_value_grounded("expiry_date", "2026-09-28", "Expiry Date: 28-Sep-2026")
    monkeypatch.setenv("GLHAC_EDITION", "preassess")
    # ON grounding accepts the mixed expiry label; the return boundary rejects
    # its conflicting issue-date role before exposing the extracted fields.
    assert intake._field_value_grounded("expiry_date", "2024-01-01", role, doc_type="halal_certificate")
    assert not intake._field_value_grounded("expiry_date", "2024-01-01", bpjph, doc_type="halal_certificate")
    for text in (role, bpjph):
        specialized = intake._parsed_result({"doc_type": "halal_certificate",
            "fields": {"expiry_date": "2024-01-01"}}, text)
        assert "expiry_date" not in specialized["fields"]
        rejected = specialized["fields"]["_field_meta"]["expiry_date"]
        assert rejected["accepted"] is False
        assert rejected["previous"]["value"] == "2024-01-01"


def test_certificate_supplement_does_not_change_main_ai_or_rule_paths(monkeypatch, baseline):
    monkeypatch.setattr(intake.ai_local, "llm_json", lambda *a, **k: {})
    for provider in ("none", "openai"):
        monkeypatch.setattr(intake.ai_local, "provider", lambda: provider)
        for label in ("Certificate No:", "Certificate No. |", "Nomor Sertifikat Halal:\n"):
            text = "HALAL CERTIFICATE\n" + label + " HC123\nIssuer: BPJPH\nValid until: 2027-01-01"
            monkeypatch.delenv("GLHAC_EDITION", raising=False)
            expected = baseline.parse_typed_text("halal_certificate", "Halal Certificate.txt", text)
            actual = intake.parse_typed_text("halal_certificate", "Halal Certificate.txt", text)
            assert actual["fields"] == expected["fields"], (provider, label)
            monkeypatch.setenv("GLHAC_EDITION", "preassess")
            supplemented = intake.parse_typed_text("halal_certificate", "Halal Certificate.txt", text)
            assert supplemented["fields"]["cert_no"] == "HC123"
            assert supplemented["fields"]["issuer"] == "BPJPH"
            assert supplemented["fields"]["expiry_date"] == "2027-01-01"
            assert "_missing_fields" not in supplemented["fields"]


@pytest.mark.parametrize("sample,control,expected", [("Not detected", "Detected", 0), ("Detected", "Not detected", 1),
                                                   ("ND (<0.01)", "1.0", 0), ("-", "Detected", None)])
def test_pork_control_limit_lod_and_method_cells_cannot_confirm(monkeypatch, sample, control, expected):
    monkeypatch.setenv("GLHAC_EDITION", "preassess")
    for order in itertools.permutations(range(4)):
        header = ["Target", "Result", "Unit", "Positive control"]
        row = ["Porcine DNA", sample, "detect", control]
        grid = [[header[i] for i in order] + ["Spec", "LOD", "Method"],
                [row[i] for i in order] + ["0", "1", "PCR 2026"]]
        fields = {}; tables.append_table(fields, grid, source="xlsx")
        text = "Certificate of Analysis\n" + "\n".join(" | ".join(r) for r in grid)
        fields = evidence.collect(fields, text, filename="CoA.xlsx")
        doc = SimpleNamespace(fields=fields, text_full=text, filename="CoA.xlsx")
        native = [(k, v) for k, v in evidence.field_observations(fields) if v.get("origin") == "table"]
        assert any(v.get("raw") == sample and v.get("value") == expected for k, v in native)
        for key, item in native:
            if item.get("column_role") != "result":
                assert not evidence.strong_evidence({"param_key": key, **item}, doc)


def test_report_title_alone_and_qualitative_numeric_cell_cannot_confirm(monkeypatch):
    monkeypatch.setenv("GLHAC_EDITION", "preassess")
    for filename, text, grid in [
        ("spec.xlsx", "Specification", [["Test", "Result", "Unit"], ["Ethanol", "2", "%"]]),
        ("CoA.xlsx", "Certificate of Analysis", [["Test", "Result"], ["Porcine DNA", "1"]]),
        ("품목제조보고서.xlsx", "품목제조보고서", [["Test", "Result", "Unit"], ["Ethanol", "2", "%"]]),
    ]:
        fields = {}; tables.append_table(fields, grid, source="xlsx")
        fields = evidence.collect(fields, text, filename=filename)
        doc = SimpleNamespace(fields=fields, text_full=text, filename=filename)
        assert all(not evidence.strong_evidence({"param_key": k, **v}, doc) for k, v in evidence.field_observations(fields))


def test_changed_header_block_and_separate_control_row_label(monkeypatch, baseline):
    monkeypatch.setenv("GLHAC_EDITION", "preassess")
    draft_runner(monkeypatch)
    grids = [
        [["Parameter", "Result", "Unit"], ["Ethanol", "0.1", "%"],
         ["Parameter", "Spec", "Unit"], ["Ethanol", "99", "%"]],
        [["Parameter", "Result (%)", "Result (Positive control)", "Unit"],
         ["Ethanol", "0.1", "99", "%"]],
        [["Type", "Target", "Result", "Unit"], ["Sample", "Porcine DNA", "Not detected", "detect"],
         ["Positive control", "Porcine DNA", "Detected", "detect"]],
    ]
    for grid in grids:
        fields = {}; tables.append_table(fields, grid, source="xlsx")
        text = "Certificate of Analysis\n" + "\n".join(" | ".join(row) for row in grid)
        fields = evidence.collect(fields, text, filename="CoA.xlsx")
        result, doc, rows = draft(fields, text)
        assert result["recommendation"] != "reject"
        risky = [row for row in rows if row.value in (99, 1)]
        assert risky and all(not evidence.strong_evidence(row, doc) for row in risky)
    monkeypatch.delenv("GLHAC_EDITION")
    # 메인은 1c99df6 판독 그대로(범위 축소).
    assert intake.extract_measurements(text) == baseline.extract_measurements(text)


def test_native_fail_persists_and_reprocessing_keeps_every_row_id(case):
    db, c = case
    fields = {}; tables.append_table(fields, [["Parameter", "Result", "Unit"], ["Ethanol", "2", "%"]], source="xlsx")
    d = models.DocumentAsset(case_id=c.case_id, filename="CoA.xlsx", doc_type="coa_msds", confidence=.99,
        text_full="Certificate of Analysis\nParameter | Result | Unit\nEthanol | 2 | %", fields=fields)
    db.add(d); db.commit()
    m._apply_document_measurements(db, c, d); db.commit()
    rows = db.query(models.MaterialMeasurement).filter_by(document_id=d.document_id).all()
    ids = {row.measurement_id for row in rows}
    assert any(row.verdict == "review" and evidence.strong_evidence(row, d) for row in rows)
    drafted = pe._build_draft(db, c, [d])
    assert drafted["recommendation"] == "supplement"
    grounds = [g for g in drafted["grounds"] if g["code"] == "HALAL_MEASUREMENT_SUSPECTED_FAIL"]
    assert grounds and grounds[0]["param_key"] == "ethanol_pct" and grounds[0]["filename"] == "CoA.xlsx"
    assert "Ethanol | 2 | %" in grounds[0]["text"]
    m._apply_document_measurements(db, c, d); db.commit()
    assert ids == {row.measurement_id for row in db.query(models.MaterialMeasurement).filter_by(document_id=d.document_id)}
    d.filename, d.text_full = "MSDS.xlsx", "SDS\n3. Composition\nEthanol 2%"
    m._apply_document_measurements(db, c, d); db.commit()
    assert all(db.get(models.MaterialMeasurement, mid).value == 2 for mid in ids)
    assert all(db.get(models.MaterialMeasurement, mid).verdict == "review" for mid in ids)
    assert pe._build_draft(db, c, [d])["recommendation"] == "supplement"


def test_combined_species_result_stays_visible_without_confirming_pork(monkeypatch):
    monkeypatch.setenv("GLHAC_EDITION", "preassess")
    draft_runner(monkeypatch)
    for label in ("Porcine / Bovine DNA", "돼지 / 소 DNA", "Babi / Sapi DNA"):
        grid = [["Target", "Result", "Unit"], [label, "Detected", "detect"]]
        fields = {}; tables.append_table(fields, grid, source="xlsx")
        text = "Certificate of Analysis\n" + "\n".join(" | ".join(row) for row in grid)
        fields = evidence.collect(fields, text, filename="CoA.xlsx")
        result, doc, rows = draft(fields, text)
        assert any(row.value == 1 and evidence.metadata(row).get("raw") == "Detected" for row in rows)
        assert all(not evidence.strong_evidence(row, doc) for row in rows)
        assert result["recommendation"] == "ready"


@pytest.mark.parametrize("edition", ["", "preassess"])
@pytest.mark.parametrize("has_meta", [False, True])
def test_wrong_role_and_bpjph_ai_expiry_rejected_at_return_boundary(monkeypatch, baseline, edition, has_meta):
    monkeypatch.setenv("GLHAC_EDITION", edition)
    for text in ["Expiry Date: Issue Date: 2024-01-01",
                 "BPJPH\nCertificate Number: ID01234567890123456\nDiterbitkan: 2024-01-01"]:
        fields = {"expiry_date": "2024-01-01"}
        if has_meta:
            fields["_field_meta"] = {"expiry_date": {"source": "ai"}}
        source = {"doc_type": "halal_certificate", "fields": fields}
        result = intake._parsed_result(deepcopy(source), text)
        if not edition:
            assert result == baseline._parsed_result(deepcopy(source), text)
            assert result["fields"]["expiry_date"] == "2024-01-01"
            continue
        assert not result["fields"].get("expiry_date")
        meta = result["fields"]["_field_meta"]["expiry_date"]
        assert meta["accepted"] is False and meta["previous"]["value"] == "2024-01-01"
        if not has_meta and "BPJPH" in text:
            assert result["fields"]["cert_no"] == "ID01234567890123456"
            assert result["fields"]["issuer"] == "BPJPH"


@pytest.mark.parametrize("label", ["Sample", "시료명", "Lot", "검체명", "Sampel"])
def test_identifiers_are_not_result_columns(label):
    assert tables.role(label) == "sample_id"
    for result in ("결과", "Result", "Hasil", "측정값", "검사결과", "Test result"):
        assert tables.role(result) == "result"
    assert tables.role("판정") != "result"


def test_header_blocks_keep_lower_roles_and_boundaries(monkeypatch):
    monkeypatch.setenv("GLHAC_EDITION", "preassess")
    for lower, role in (("Positive control", "control"), ("Spec", "limit"), ("LOD", "lod"), ("Method", "method")):
        fields = {}
        tables.append_table(fields, [["Parameter", "Result (%)", "Result (%)"], ["", "Lot-A", lower],
                                    ["Ethanol", "0.0", "2.0"]], source="xlsx")
        table = fields["_tables"][0]
        assert table["ambiguous_header"]
        assert evidence._cell("ethanol_pct", table, 2, 2, 0)["column_role"] == role
    grid = [["Parameter", "Result (%)", "Note"], ["Ethanol", "0.0", "-"],
            ["Parameter", "Method", "Note"], ["Ethanol", "2.0", "GC"],
            ["Parameter", "Result (%)", "Note"], ["Ethanol", "0.1", "-"]]
    fields = {}; tables.append_table(fields, grid, source="xlsx")
    table = fields["_tables"][0]
    assert len(table["header_blocks"]) == 3
    assert tables.header_index([["Parameter", "Method", "Note"]]) == 0
    for row, role in ((1, "result"), (3, "method"), (5, "result")):
        item = evidence._cell("ethanol_pct", table, row, 1, 0)
        assert item["column_role"] == role
        assert bool(item["reason"]) == (role == "method")
    # Persisted grids from before this fix have no precomputed block ranges.
    del table["header_blocks"]
    assert evidence._cell("ethanol_pct", table, 3, 1, 0)["column_role"] == "method"
    fields = {}; tables.append_table(fields, grid[:2] + [["", "Method", "Note"], ["Ethanol", "2.0", "GC"]], source="xlsx")
    table = fields["_tables"][0]
    assert table["ambiguous_header"]
    assert evidence._cell("ethanol_pct", table, 3, 1, 0)["reason"]


@pytest.mark.parametrize("sample", ["Sample", "시료명", "Lot", "검체명"])
@pytest.mark.parametrize("control", ["대조군", "control", "NTC", "PC", "NC"])
def test_control_in_any_cell_blocks_numeric_and_dna_results(monkeypatch, sample, control):
    monkeypatch.setenv("GLHAC_EDITION", "preassess")
    for label, raw, unit, key in (("Ethanol", "2.0", "%", "ethanol_pct"),
                                 ("Porcine DNA", "Detected", "detect", "pork_dna")):
        for column in (0, 4):
            row = ["Lot-A", label, raw, unit, ""]
            row[column] = control
            fields = {}; tables.append_table(fields, [[sample, "Target", "Result", "Unit", "Note"], row], source="xlsx")
            text = "Certificate of Analysis\n" + " | ".join(row)
            fields = evidence.collect(fields, text, filename="CoA.xlsx")
            doc = SimpleNamespace(fields=fields, text_full=text, filename="CoA.xlsx")
            native = [v for k, v in evidence.field_observations(fields) if k == key and v.get("raw") == raw]
            assert native and all(v["column_role"] == "control" for v in native)
            assert all(not evidence.strong_evidence({"param_key": key, **v}, doc) for v in native)


def test_manufacturing_classification_and_explicit_parse_match_main_reference(monkeypatch, baseline):
    monkeypatch.delenv("GLHAC_EDITION", raising=False)
    text = "품목제조보고서\n제품명: 샘플\n원재료명 및 배합비율\n정제수 95%\n에탄올 5%"
    from app.manufacturing_report import parse
    assert parse(text)["ingredients"]
    for provider in ("none", "openai"):
        monkeypatch.setattr(intake.ai_local, "provider", lambda: provider)
        monkeypatch.setattr(intake.ai_local, "llm_json", lambda *a, **kw: {})
        for name in ("품목제조보고서.txt", "report.txt"):
            assert intake.classify(name, text) == baseline.classify(name, text)
            for doc_type in ("halal_certificate", "coa_msds", "supplier_declaration"):
                expected = baseline.parse_typed_text(doc_type, name, text)
                assert intake.parse_typed_text(doc_type, name, text) == expected
                with monkeypatch.context() as edition_patch:
                    edition_patch.setenv("GLHAC_EDITION", "preassess")
                    specialized = intake.parse_typed_text(doc_type, name, text)
                    assert specialized["doc_type"] == "coa_msds"
                    assert specialized["fields"]["_manufacturing_report"] == parse(text)
                    assert specialized["fields"]["material_names"] == ["정제수", "에탄올"]


@pytest.mark.parametrize("text,clean,key,value", [
    ("Arsenic | 3 % Acetic acid | 5 ppm", "Arsenic | | 5 ppm", "arsenic_ppm", 5.0),
    ("Lead | 10 % Ethanol | 8 ppm", "Lead | | 8 ppm", "lead_ppm", 8.0),
    ("Arsenic\n3 % Acetic acid", "Arsenic\n", "arsenic_ppm", None),
])
def test_main_simulant_mask_preserves_actual_values_and_storage(case, monkeypatch, baseline, text, clean, key, value):
    # 범위 축소: 시뮬란트 마스킹은 전용판 전용. 메인은 1c99df6 판독과 동일.
    monkeypatch.delenv("GLHAC_EDITION", raising=False)
    expected_meta, actual_meta = {}, {}
    assert intake.extract_measurements(text, actual_meta) == baseline.extract_measurements(text, expected_meta)
    assert actual_meta == expected_meta
    monkeypatch.setenv("GLHAC_EDITION", "preassess")
    actual = intake._extract_measurements(text)
    expected = baseline.extract_measurements(clean)
    assert actual.get(key) == expected.get(key) == value
    monkeypatch.delenv("GLHAC_EDITION", raising=False)


@pytest.mark.parametrize("prefix", ["", "Sample | ", "시료명 | "])
@pytest.mark.parametrize("suffix", ["", " | 판정"])
def test_main_dna_control_mask_reuses_reference_for_every_remaining_cell(monkeypatch, baseline, prefix, suffix):
    # 범위 축소: 대조군 마스킹은 전용판 전용. 메인은 1c99df6 판독과 동일.
    monkeypatch.delenv("GLHAC_EDITION", raising=False)
    text = (prefix + "Target | Result | Positive control" + suffix + "\n" +
            ("Lot-1 | " if prefix else "") + "Porcine DNA | Not detected | Detected" + (" | 적합" if suffix else ""))
    masked = intake._mask_pork_controls(text)
    assert masked != text
    assert "Not detected" in masked and "Detected" not in masked
    assert ("Lot-1" in masked) == bool(prefix)
    assert ("적합" in masked) == bool(suffix)
    assert intake.extract_measurements(text) == baseline.extract_measurements(text)
    monkeypatch.setenv("GLHAC_EDITION", "preassess")
    assert intake.extract_measurements(text) == baseline.extract_measurements(masked) == {"pork_dna": 0}
    for positive in ("Target | Result\nPorcine DNA | Detected", "Sample B Porcine DNA PCR: Detected"):
        for combined in (text + "\n" + positive, positive + "\n" + text):
            assert positive in intake._mask_pork_controls(combined)
            assert baseline.extract_measurements(intake._mask_pork_controls(combined)) == {"pork_dna_unclear": True}
            assert intake.extract_measurements(combined) == {"pork_dna": 1}
    # No controls: main keeps the reference reading.
    monkeypatch.delenv("GLHAC_EDITION", raising=False)
    ordinary = "Porcine DNA: Not detected\nPorcine DNA: Detected"
    assert intake.extract_measurements(ordinary) == baseline.extract_measurements(ordinary)


def test_applicant_measurement_keys_never_exceed_reference(monkeypatch, baseline):
    source = subprocess.check_output(["git", "show", "1ff98d0:app/main.py"], text=True)
    function = next(n for n in ast.parse(source).body if isinstance(n, ast.FunctionDef) and n.name == "_document_visible_fields")
    namespace = dict(vars(m))
    exec(compile(ast.Module(body=[function], type_ignores=[]), "1ff98d0:app/main.py", "exec"), namespace)
    monkeypatch.setenv("GLHAC_EDITION", "preassess")
    fields = {}
    baseline._measurement_fields(fields, "Test | Result (ppm)\nLead | 8\nCadmium | ND (LOD 0.01)\n"
                                 "Mercury | 0.01 - 0.02 ppm\nArsenic | invalid")
    legacy = namespace["_document_visible_fields"](fields, "applicant")
    internal = {"previous_verdict": "fail", "state": "confirmed", "context_reason": "msds_composition",
                "context_evidence": "private", "reason_text": "private", "source_review": "private",
                "cell": {"table": 1}, "column_role": "result", "origin": "table", "future_internal": True}
    enriched = deepcopy(fields)
    for meta in enriched["measurements_meta"].values():
        meta.update(internal)
        for item in meta["observations"]:
            item.update(internal)
    enriched.update(_tables=[{"private": True}], _tables_error="private", _tables_future=True)
    snapshot = deepcopy(enriched)
    assert m._document_visible_fields(enriched, "applicant") == legacy
    wrapped = {"fields": enriched, "extracted": enriched, "history": [{"before": enriched, "after": enriched}]}
    visible = m._document_visible_fields(wrapped, "applicant")
    assert visible == {"fields": legacy, "extracted": legacy, "history": [{"before": legacy, "after": legacy}]}
    assert m._document_visible_fields(wrapped, "auditor") == wrapped
    assert enriched == snapshot
    original_note = json.dumps({"measurement_meta": next(iter(legacy["measurements_meta"].values())), "occurrence": 0})
    note = json.dumps({"measurement_meta": next(iter(enriched["measurements_meta"].values())), "occurrence": 0})
    assert json.loads(m._measurement_visible_note(note, "applicant")) == json.loads(original_note)
    assert m._measurement_visible_note(original_note, "applicant") == original_note
    assert m._measurement_visible_note(note, "auditor") == note


def test_applicant_measurement_endpoint_filters_stored_note(case, monkeypatch):
    db, c = case
    note = json.dumps({"measurement_meta": {"unit": "%", "value": 2, "state": "confirmed", "previous_verdict": "fail",
                                          "cell": {"row": 1}, "origin": "table"}})
    row = models.MaterialMeasurement(case_id=c.case_id, param_key="ethanol_pct", value=2, verdict="review", note=note)
    db.add(row); db.commit()
    monkeypatch.setattr(m, "_get_case", lambda *a: c)
    result = m.list_measurements(c.case_id, user={"role": "applicant"}, db=db)
    assert json.loads(result["items"][0]["note"]) == {"measurement_meta": {"unit": "%"}}
    assert db.get(models.MaterialMeasurement, row.measurement_id).note == note


def test_numeric_representative_and_typed_native_status_are_preserved(monkeypatch):
    monkeypatch.setenv("GLHAC_EDITION", "preassess")
    group = {"ethanol_pct": [{"value": None, "raw": "-", "origin": "table", "column_role": "result"},
                             {"value": 2.5, "raw": "2.5 %", "origin": "plain_text"}]}
    fields = {}; evidence._pack(fields, group)
    assert fields["measurements"]["ethanol_pct"] == 2.5
    assert fields["measurements_meta"]["ethanol_pct"]["observations"] == group["ethanol_pct"]
    monkeypatch.setattr(intake.ai_local, "provider", lambda: "none")
    for status in ({"_tables": [], "_tables_truncated": True, "_tables_error": "native_table_extraction_failed"},
                   {"_tables_truncated": True, "_tables_error": "native_table_extraction_failed"}):
        result = intake.parse_typed_text("coa_msds", "CoA.txt", "Certificate of Analysis\nEthanol: 2%", fields=status)
        assert all(result["fields"][key] == value for key, value in status.items())


def test_sds_heading_persists_to_later_pdf_pages_until_new_report(monkeypatch):
    monkeypatch.setenv("GLHAC_EDITION", "preassess")
    fields = {}
    for page in (2, 3, 4):
        tables.append_table(fields, [["Parameter", "Result", "Unit"], ["Ethanol", "2", "%"]], source="pdf", page=page)
    text = "SDS\f9. Physical properties\nEthanol 2%\fCertificate of Analysis\nEthanol 2%\fEthanol 2%"
    fields = evidence.collect(fields, text, filename="CoA.pdf")
    doc = SimpleNamespace(fields=fields, text_full=text, filename="CoA.pdf")
    native = [item for key, item in evidence.field_observations(fields) if item.get("origin") == "table"]
    assert {item["page"] for item in native} == {2, 3, 4}
    for item in native:
        assert evidence.strong_evidence({"param_key": "ethanol_pct", **item}, doc) == (item["page"] >= 3)


# ── Gemini 근본안 재검수(2/2) Q2 지적 고정: 단순 표만 strong ───────────────
@pytest.mark.parametrize("grid", [
    # 분석항목 라벨이 아래 머리글 줄에 있고 위 줄에 대조군/기준/방법 라벨(병합 상위 머리글)
    [["", "Positive control", "Spec"], ["Parameter", "Result (%)", "Result (%)"], ["Ethanol", "2.0", "0.5"]],
    [["", "기준 및 시험방법", ""], ["시험항목", "결과", "단위"], ["에탄올", "2.0", "%"]],
    # 하단 블록이 복합 역할 라벨 + 일반 열
    [["Parameter", "Result", "Unit"], ["Ethanol", "0.1", "%"],
     ["No.", "Spec / LOD", "판정"], ["Ethanol", "2.0", "적합"]],
    # 머리글 자체가 복합 라벨
    [["Parameter", "Result / Limit", "Unit"], ["Ethanol", "2.0", "%"]],
])
def test_only_simple_tables_can_be_strong(monkeypatch, grid):
    monkeypatch.setenv("GLHAC_EDITION", "preassess")
    draft_runner(monkeypatch)
    fields = {}; tables.append_table(fields, grid, source="xlsx")
    text = "Certificate of Analysis\n" + "\n".join(" | ".join(row) for row in grid)
    fields = evidence.collect(fields, text, filename="CoA.xlsx")
    result, doc, rows = draft(fields, text)
    assert result["recommendation"] != "reject"
    assert all(not evidence.strong_evidence(row, doc) for row in rows)


def test_simple_standard_table_is_strong(monkeypatch):
    monkeypatch.setenv("GLHAC_EDITION", "preassess")
    draft_runner(monkeypatch)
    grid = [["Parameter", "Result", "Unit"], ["Ethanol", "2.5", "%"]]
    fields = {}; tables.append_table(fields, grid, source="xlsx")
    text = "Certificate of Analysis\n" + "\n".join(" | ".join(row) for row in grid)
    fields = evidence.collect(fields, text, filename="CoA.xlsx")
    result, doc, rows = draft(fields, text)
    assert any(evidence.strong_evidence(row, doc) for row in rows if row.param_key == "ethanol_pct")
    assert result["recommendation"] == "supplement"
    assert any(g["code"] == "HALAL_MEASUREMENT_SUSPECTED_FAIL" for g in result["grounds"])


@pytest.mark.parametrize("text", ["Lead | 10 % Ethanol | 8 ppm", "Ethanol\n2.5 % Ethanol",
                                  "Arsenic | 3 % Acetic acid | 5 ppm"])
def test_main_xlsx_raw_sheet_and_simulant_are_reference(monkeypatch, baseline, text):
    monkeypatch.delenv("GLHAC_EDITION", raising=False)
    assert intake.extract_measurements(text) == baseline.extract_measurements(text)
    raw_sheet = "[원재료목록]\n정제수\n[원문 시트]\n에탄올 | 30 %"
    fields, expected = {}, {}
    intake._measurement_fields(fields, raw_sheet)
    baseline._measurement_fields(expected, raw_sheet)
    assert fields == expected
    assert fields["measurements"] == {"ethanol_pct": 30.0}
    monkeypatch.setenv("GLHAC_EDITION", "preassess")
    specialized = {}
    intake._measurement_fields(specialized, raw_sheet)
    # HEAD ON retains the value as a review candidate, with source metadata.
    observation = {
        "value": 30.0, "unit": "%", "source_unit": "%", "line": 4,
        "evidence": "에탄올 | 30 %", "in_source": True, "origin": "plain_text",
        "state": "needs_review", "filename": "", "reason": "plain_text_only",
        "reason_text": "구조화 결과 셀 없음 — 원문 확인 필요", "previous_verdict": "fail",
    }
    metadata = {key: value for key, value in observation.items() if key != "value"}
    assert specialized == {
        "measurements": {"ethanol_pct": 30.0},
        "measurements_meta": {"ethanol_pct": {**metadata, "observations": [observation]}},
    }


@pytest.mark.parametrize("grid", [
    # 엑셀 1~2행 세로 병합 상위 머리글(openpyxl 은 병합 아래 칸을 None 으로 읽음) + 3행 열 머리글
    [["", "Sample", "Positive control"], [None, None, None], ["Parameter", "Result (%)", "Result (%)"],
     ["Ethanol", "0.0", "2.0"]],
    # 3단 머리글
    [["", "기준", ""], ["", "Result", "Result"], ["Parameter", "Lot-A (%)", "Spec (%)"], ["Ethanol", "0.0", "2.0"]],
])
def test_parent_headers_two_or_more_rows_above_are_never_strong(monkeypatch, grid):
    monkeypatch.setenv("GLHAC_EDITION", "preassess")
    draft_runner(monkeypatch)
    grid = [["" if cell is None else cell for cell in row] for row in grid]
    fields = {}; tables.append_table(fields, grid, source="xlsx")
    text = "Certificate of Analysis\n" + "\n".join(" | ".join(row) for row in grid)
    fields = evidence.collect(fields, text, filename="CoA.xlsx")
    result, doc, rows = draft(fields, text)
    assert result["recommendation"] != "reject"
    assert all(not evidence.strong_evidence(row, doc) for row in rows)


@pytest.mark.parametrize("grid,header", [
    # 외부(표 테두리 위) 상위 그룹 머리글 + 격자 안 하위 머리글
    ([["Target", "Result", "Result"], ["Porcine DNA", "Not detected", "Detected"]], ["", "Sample", "Positive control"]),
    ([["Parameter", "Result (%)", "Result (%)"], ["Ethanol", "0.0", "2.5"]], ["", "Sample", "Spec"]),
    # 머리글 전체가 격자 밖(header_row == -1)
    ([["Ethanol", "0.0", "2.5"], ["Lead", "0.1", "0.2"]], ["Parameter", "Result (%)", "Result (%)"]),
])
def test_pdf_external_headers_are_never_strong(monkeypatch, grid, header):
    monkeypatch.setenv("GLHAC_EDITION", "preassess")
    draft_runner(monkeypatch)
    fields = {}; tables.append_table(fields, grid, source="pdf", header=header, page=1)
    text = "Certificate of Analysis\n" + "\n".join(" | ".join(row) for row in [header] + grid)
    fields = evidence.collect(fields, text, filename="CoA.pdf")
    result, doc, rows = draft(fields, text)
    assert result["recommendation"] != "reject"
    assert all(not evidence.strong_evidence(row, doc) for row in rows)


def test_every_suspected_halal_fail_is_a_priority_ground(case, monkeypatch):
    """Gemini 최종 검수: 대표값 하나가 아니라 모든 기준 초과 행이 우선 근거로 보여야 한다."""
    monkeypatch.setenv("GLHAC_EDITION", "preassess")
    db, c = case
    docs = []
    for name, value in (("A_CoA.xlsx", 0.1), ("B_CoA.xlsx", 2.0), ("C_CoA.xlsx", 3.0)):
        d = models.DocumentAsset(case_id=c.case_id, filename=name, doc_type="coa_msds", confidence=.99,
                                 text_full=f"Certificate of Analysis\nEthanol: {value}%", fields={})
        db.add(d); db.flush(); docs.append(d)
        db.add(models.MaterialMeasurement(case_id=c.case_id, document_id=d.document_id, param_key="ethanol_pct",
                                          value=value, verdict="review", recorded_by="ai"))
    db.commit()
    drafted = pe._build_draft(db, c, docs)
    flagged = {g["filename"] for g in drafted["grounds"] if g["code"] == "HALAL_MEASUREMENT_SUSPECTED_FAIL"}
    assert flagged == {"B_CoA.xlsx", "C_CoA.xlsx"}
    assert drafted["recommendation"] == "supplement"
