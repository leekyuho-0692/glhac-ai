"""Adopted second-review counterexamples, reproduced before implementation changes."""
import csv
import io
from datetime import datetime, timedelta
from pathlib import Path
import subprocess

import pytest
from fastapi.testclient import TestClient

from app import intake, main as m, models
from app.biz_doc import _korean_registration_number
from app.db import SessionLocal

REAL_PARSE_FILE = intake.parse_file


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    monkeypatch.setattr(m, "_AUTOPARSE", False)
    monkeypatch.setattr(m, "_DOC_VERIFY", False)
    monkeypatch.setattr(m, "verify_enqueue", lambda *a, **k: False)
    monkeypatch.setattr(m, "autoparse_enqueue", lambda *a, **k: False)
    monkeypatch.setattr(m.ai_local, "provider", lambda *a, **k: "none")
    monkeypatch.setattr(intake, "_lookup_zip", lambda *a, **k: None)
    monkeypatch.setattr(intake, "_material_autofill_allowed", lambda *a: False)

    def forbidden(*args, **kwargs):
        pytest.fail("Final review must not call external AI/OCR")

    monkeypatch.setattr(m.ai_local, "llm_text", forbidden)
    monkeypatch.setattr(m.ai_local, "llm_json", forbidden)
    monkeypatch.setattr(intake, "parse_file", forbidden)


@pytest.fixture
def http():
    with TestClient(m.app) as client:
        response = client.post("/auth/login", json={"username": "admin", "password": "admin"})
        assert response.status_code == 200, response.text
        yield client, {"Authorization": "Bearer " + response.json()["token"]}


@pytest.fixture
def case_id(http):
    with SessionLocal() as db:
        case = models.CaseApplication(org_id="org_demo", company_name="Final review")
        db.add(case)
        db.commit()
        return case.case_id


def material_table(seq, name, delimiter):
    rows = [["No", "원재료명", "공급사", "원산지"],
            ["1", "Water", "PT Supplier", "Korea"],
            [seq, name, "CV Supplier", "Korea"]]
    if delimiter == ",":
        buffer = io.StringIO()
        csv.writer(buffer).writerows(rows)
        return buffer.getvalue()
    return "\n".join(delimiter.join(row) for row in rows)


@pytest.mark.parametrize("name", ["Lard", "Gelatin", "Turkey", "돼지", "알코올"])
@pytest.mark.parametrize("seq,delimiter", [("1-1", "|"), ("", "|"), ("-", ","), ("1\n2", ",")])
@pytest.mark.parametrize("candidate_source", ["llm", "omission", "absent"])
def test_a_skipped_number_rows_keep_name_cells_pending(name, seq, delimiter, candidate_source):
    text = material_table(seq, name, delimiter)
    fields = {"material_names": ["Water"]}
    if candidate_source == "llm":
        fields["material_names"].append(name)
    elif candidate_source == "omission":
        fields["_rule_omissions"] = {"material_names": [name]}
    result = intake.aggregate_fields([{"doc_type": "material_list", "text": text, "fields": fields}])
    assert name in [x["value"] for x in result["pending"]], result
    assert not any(x["value"] == name for x in result.get("excluded", []))
    assert intake._material_table_names(text)[2] is False


def test_a_table_with_only_skipped_rows_still_preserves_names():
    text = "No|원재료명|공급사|원산지\n|Lard|PT Supplier|Korea\n1-1|Gelatin|CV Supplier|Korea"
    result = intake.aggregate_fields([{"doc_type": "material_list", "text": text, "fields": {}}])
    assert {x["value"] for x in result["pending"]} >= {"Lard", "Gelatin"}
    assert intake._material_table_names(text)[2] is False


@pytest.mark.parametrize("seq", ["", "1-1", "1\n2"])
@pytest.mark.parametrize("name", ["Lard", "Gelatin", "Turkey", "돼지", "알코올"])
def test_a_xlsx_skipped_rows_survive_structural_markers(monkeypatch, seq, name):
    from openpyxl import Workbook

    workbook = Workbook()
    sheet = workbook.active
    sheet.append(["No", "Nama Bahan", "Produsen", "Negara"])
    sheet.append(["1", "Water", "PT Supplier", "Korea"])
    sheet.append([seq, name, "CV Supplier", "Korea"])
    buffer = io.BytesIO()
    workbook.save(buffer)
    monkeypatch.setattr(intake, "parse_file", REAL_PARSE_FILE)
    text = intake.parse_file("materials.xlsx", buffer.getvalue())
    assert name in text
    parsed = intake.parse_typed_text("material_list", "materials.xlsx", text)
    result = intake.aggregate_fields([parsed])
    assert name in [x["value"] for x in result["pending"]], result
    assert not any(x["value"] == name for x in result.get("excluded", []))


@pytest.mark.parametrize("name", ["animal", "plant", "동물", "식물", "no", "원재료명"])
@pytest.mark.parametrize("header", ["Nama Bahan", "원료명"])
def test_a_xlsx_category_and_header_collisions_stay_pending(monkeypatch, name, header):
    from openpyxl import Workbook

    workbook = Workbook()
    workbook.active.append(["No", header, "Produsen", "Negara"])
    workbook.active.append(["1", name, "PT Supplier", "Korea"])
    buffer = io.BytesIO()
    workbook.save(buffer)
    monkeypatch.setattr(intake, "parse_file", REAL_PARSE_FILE)
    text = intake.parse_file("materials.xlsx", buffer.getvalue())
    parsed = intake.parse_typed_text("material_list", "materials.xlsx", text)
    result = intake.aggregate_fields([parsed])
    assert name in [x["value"] for x in result["pending"]], result
    assert not any(x["value"] == name for x in result.get("excluded", []))


@pytest.mark.parametrize("name", ["animal", "plant", "동물", "식물", "no", "원재료명"])
def test_a_category_or_header_in_name_cell_waits_for_review(name):
    text = material_table("2", name, "|")
    result = intake.aggregate_fields([{"doc_type": "material_list", "text": text,
                                      "fields": {"material_names": ["Water", name]}}])
    assert name in [x["value"] for x in result["pending"]], result
    assert not any(x["value"] == name for x in result.get("excluded", []))


@pytest.mark.parametrize("name", ["Pt catalyst", "PT 100", "CV active"])
@pytest.mark.parametrize("column", ["unknown", "name", "supplier"])
def test_a_undotted_company_prefix_needs_column_evidence(name, column):
    text = (material_table("2", name, "|") if column == "name" else
            "원재료명|공급사|원산지\nWater|" + name + "|Korea" if column == "supplier" else "")
    result = intake.aggregate_fields([{"doc_type": "material_list", "text": text,
                                      "fields": {"material_names": [name]}}])
    candidate = next(x for x in result["pending"] if x["value"] == name)
    assert candidate["suspect"] == "company"
    assert not result.get("excluded")


@pytest.mark.parametrize("note", ["Evidence is sufficient.", "Ready for onsite audit.",
                                  "전반적으로 적합합니다.", "Bukti sudah lengkap."])
@pytest.mark.parametrize("state", ["unassessed", "evidence_missing", "nonconformity", "sjph_completion"])
def test_b_any_incomplete_dimension_uses_only_deterministic_note(note, state):
    report = {"unassessed": 0, "evidence_missing": [], "nonconformity": 0, "sjph_completion": 100}
    report[state] = ["material_storage"] if state == "evidence_missing" else 80 if state == "sjph_completion" else 1
    checked, reason = m._mock_ai_note_checked(report, note)
    assert checked != note
    assert reason == "incomplete_state"
    assert f"미평가 {report['unassessed']}" in checked
    assert f"미제출 {len(report['evidence_missing'])}" in checked
    assert f"부적합 {report['nonconformity']}" in checked
    assert f"{report['sjph_completion']}%" in checked


def test_b_sjph_only_incomplete_report_is_not_compliant_and_raw_is_saved(http, case_id, monkeypatch):
    client, headers = http
    with SessionLocal() as db:
        case = db.get(models.CaseApplication, case_id)
        for section, _ in m.mock_evidence_sections(case.scheme):
            db.add(models.DocumentAsset(case_id=case_id, filename=section + ".png", doc_type="mock_evidence_" + section))
            m.sm.record_event(db, case, case.status, case.status, "mock_audit.evidence",
                              payload={"section": section, "verdict": "comply"})
        db.commit()
    note = " \nEvidence is sufficient.\n "
    monkeypatch.setattr(m.ai_local, "llm_text", lambda *a, **k: note)
    response = client.post(f"/cases/{case_id}/mock-audit/ai-report/run", headers=headers)
    assert response.status_code == 200, response.text
    report = response.json()["report"]
    assert report["sjph_completion"] < 100 and report["unassessed"] == 0
    assert not report["evidence_missing"] and not report["nonconformity"]
    assert report["verdict_overall"] == "미판정"
    assert report["llm_note"] != note and report["llm_note_raw"] == note
    assert report["note_rejected_reason"] == "incomplete_state"
    with SessionLocal() as db:
        assert m._mock_report_latest(db, case_id)["llm_note_raw"] == note
    detail = client.get(f"/cases/{case_id}/mock-audit/detail", headers=headers)
    assert detail.json()["ai_report"] == report


@pytest.mark.parametrize("role,visible", [("auditor", True), ("admin", True),
                                         ("operator", False), ("consultant", False), ("applicant", False)])
def test_b_raw_note_is_not_returned_to_non_auditing_roles(case_id, monkeypatch, role, visible):
    with SessionLocal() as db:
        case = db.get(models.CaseApplication, case_id)
        m.sm.record_event(db, case, case.status, case.status, "mock_audit.ai_report",
                          payload={"llm_note": "심사원 확인 필요", "llm_note_raw": "Evidence is sufficient."})
        db.commit()
        # Case access is tested separately; exercise the field-level visibility for each role.
        monkeypatch.setattr(m, "_get_case", lambda *a: case)
        report = m.mock_audit_detail(case_id, user={"role": role}, db=db)["ai_report"]
        assert ("llm_note_raw" in report) is visible
        assert "llm_note_raw" in m._mock_report_latest(db, case_id)


@pytest.mark.parametrize("stored,normalized", [("pass", "pass"), ("reject", "fail"), ("fail", "fail")])
def test_c_stored_result_is_unchanged_and_non_decisions_are_not_verdicts(http, case_id, stored, normalized):
    client, headers = http
    with SessionLocal() as db:
        case = db.get(models.CaseApplication, case_id)
        for n, (action, payload) in enumerate([
            ("mock_audit.decision", {"result": stored}),
            ("mock_audit.evidence", {"result": "pass"}),
            ("mock_audit.request", {}),
        ]):
            event = m.sm.record_event(db, case, case.status, case.status, action, payload=payload)
            event.created_at = datetime(2026, 1, 1) + timedelta(seconds=n)
            db.flush()
        db.commit()
    response = client.get(f"/cases/{case_id}/mock-audit", headers=headers)
    assert response.status_code == 200, response.text
    data = response.json()
    request, evidence, decision = data["decisions"]
    assert decision["result"] == stored
    assert decision["normalized_result"] == normalized and decision["event_kind"] == "decision"
    assert request["result"] is None and evidence["result"] == "pass"
    assert request["normalized_result"] is None and evidence["normalized_result"] is None
    assert (request["event_kind"], evidence["event_kind"]) == ("request", "evidence")
    assert data["latest_decision"] == decision


@pytest.mark.parametrize("group", ["month", "org"])
def test_d_pdf_totals_and_rows_use_currency_buckets(http, monkeypatch, group):
    client, headers = http
    totals = [dict(currency=currency, invoiced=amount, paid=amount, refunded=0,
                   net_settled=amount, outstanding=0, invoice_count=1)
              for currency, amount in [("KRW", 33000), ("IDR", 22000), ("USD", 110.5)]]
    rows = [dict(key="bucket-" + t["currency"], currency=t["currency"], count=1,
                 invoiced=t["invoiced"], paid=t["paid"], refunded=0, net=t["net_settled"]) for t in totals]
    mixed = dict(invoiced=55110.5, paid=55110.5, refunded=0, net_settled=55110.5,
                 outstanding=0, invoice_count=3, by_currency=totals)
    monkeypatch.setattr(m, "payments_report", lambda **kw: {"rows": rows, "totals": mixed})
    rendered = []
    monkeypatch.setattr(m, "_render_pdf", lambda title, body, **kw: rendered.append(body) or b"%PDF-test")
    response = client.get("/admin/payments/report.pdf?group=" + group, headers=headers)
    assert response.status_code == 200, response.text
    text = rendered[0]
    assert "55,110" not in text, text
    for currency, amount in [("KRW", "33,000"), ("IDR", "22,000"), ("USD", "110.50")]:
        assert currency in text, text
        total_text, rows_text = text.split("별 집계]", 1)
        assert amount in total_text
        row = next(line for line in rows_text.splitlines() if "bucket-" + currency in line)
        assert amount in row and currency in row
        if currency != "IDR":
            assert "Rp" not in row


@pytest.mark.parametrize("label", ["공급사", "공급자", "공급업체", "제조사", "제조업체", "제조원"])
def test_e_supplier_labels_with_plain_nouns_do_not_own_applicant_number(label):
    text = f"사업자등록증\n{label} 사업자등록번호 999-88-77777\n신청자 사업자등록번호 123-45-67890"
    assert _korean_registration_number(text) == "123-45-67890"
    assert not intake.autofill_value_in_text("nib", "999-88-77777", text)
    assert intake.autofill_value_in_text("nib", "123-45-67890", text)


@pytest.mark.parametrize("detected,expected_nib", [
    ("nib_business_license", "123-45-67890"),
    ("factory_registration", "123-45-67890"),
    ("other", None), ("coa_msds", None),
])
def test_e_signup_restores_labelled_korean_number_only_for_applicant_types(monkeypatch, detected, expected_nib):
    text = "사업자등록증\n등록번호 : 123-45-67890\n상호 : 가상식품"
    monkeypatch.setattr(intake, "parse_file", lambda *a, **k: text)
    monkeypatch.setattr(m.ai_local, "provider", lambda: "ollama")
    monkeypatch.setattr(m.ai_local, "llm_json", lambda *a, **k: {
        "doc_type": detected, "fields": {"company_name": "가상식품"}})
    result = m._auth_ocr_extract_file(b"%PDF-test", True)
    assert result["doc_type"] == detected
    assert result["signup_document"]["doc_type"] == detected
    assert result["fields"].get("nib") == expected_nib, result
    assert result["signup_document"]["fields"].get("nib") == expected_nib
    if expected_nib:
        assert result["field_meta"]["nib"]["accepted"] is True
        assert result["field_sources"]["nib"] == "rule"
    else:
        assert result["fields"] == {}


@pytest.mark.parametrize("text", [
    "사업자등록증\n참고 123-45-67890", "안내문\n등록번호 : 123-45-67890",
    "사업자등록증\n공급업체 사업자등록번호 999-88-77777",
])
def test_e_factory_number_restoration_requires_certificate_label_and_applicant_owner(monkeypatch, text):
    monkeypatch.setattr(intake, "parse_file", lambda *a, **k: text)
    monkeypatch.setattr(m.ai_local, "provider", lambda: "ollama")
    monkeypatch.setattr(m.ai_local, "llm_json", lambda *a, **k: {"doc_type": "factory_registration", "fields": {}})
    result = m._auth_ocr_extract_file(b"%PDF-test", True)
    assert result["doc_type"] == "factory_registration"
    assert not result["fields"].get("nib")


def test_frontend_final_review_regressions():
    script = Path(__file__).with_name("scenario_review_final.test.cjs")
    result = subprocess.run(["node", "--test", str(script)], capture_output=True, text=True, timeout=40)
    assert result.returncode == 0, result.stdout + result.stderr
