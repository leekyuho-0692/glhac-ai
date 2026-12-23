"""Third review: upload/storage/read/guard round trips, with deterministic AI replies."""
import ast
import base64
import csv
import io
import subprocess
from uuid import uuid4

import fitz
import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient
from openpyxl import Workbook
from sqlalchemy import event
from sqlalchemy.orm.attributes import set_committed_value

from app import intake, main as m, models
from app.biz_doc import _korean_registration_number
from app.db import SessionLocal


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    monkeypatch.setattr(m, "_AUTOPARSE", False)
    monkeypatch.setattr(m, "_DOC_VERIFY", False)
    monkeypatch.setattr(m, "verify_enqueue", lambda *a, **k: False)
    monkeypatch.setattr(m, "autoparse_enqueue", lambda *a, **k: False)
    monkeypatch.setattr(m, "_RL_WRITE_HITS", {})
    monkeypatch.setattr(m, "_OCR_EXTRACT_CACHE", m.OrderedDict())
    monkeypatch.setattr(m.ai_local, "provider", lambda *a, **k: "none")
    monkeypatch.setattr(m.ai_local, "llm_json", lambda *a, **k: {"error": "LLM_UNAVAILABLE"})
    monkeypatch.setattr(m.ai_local, "llm_text", lambda *a, **k: "")
    monkeypatch.setattr(intake, "_lookup_zip", lambda *a, **k: None)


@pytest.fixture
def http():
    with TestClient(m.app) as client:
        headers = {}
        for username, password in (("admin", "admin"), ("applicant1", "pw"), ("auditor1", "pw")):
            response = client.post("/auth/login", json={"username": username, "password": password})
            assert response.status_code == 200, response.text
            headers[username] = {"Authorization": "Bearer " + response.json()["token"]}
        yield client, headers


@pytest.fixture
def case_id(http):
    client, headers = http
    response = client.post("/cases", json={"company_name": "Third review"}, headers=headers["applicant1"])
    assert response.status_code == 200, response.text
    cid = response.json()["case_id"]
    with SessionLocal() as db:
        case = db.get(models.CaseApplication, cid)
        case.auditor_id = db.query(models.User).filter_by(username="auditor1").one().user_id
        db.commit()
    return cid


def upload(http, cid, rows, kind="xlsx"):
    client, headers = http
    if kind == "xlsx":
        wb = Workbook()
        for row in rows:
            wb.active.append(row)
        buffer = io.BytesIO()
        wb.save(buffer)
        raw = buffer.getvalue()
    elif kind == "csv":
        buffer = io.StringIO()
        csv.writer(buffer).writerows(rows)
        raw = buffer.getvalue().encode()
    else:
        separator = {"pipe": "|", "space": "  ", "tab": "\t"}[kind]
        raw = "\n".join(separator.join(str(x or "") for x in row) for row in rows).encode()
    ext = kind if kind in ("xlsx", "csv") else "txt"
    response = client.post(f"/cases/{cid}/parse-file", headers=headers["applicant1"], json={
        "doc_type": "material_list", "filename": "원재료목록." + ext,
        "file_b64": base64.b64encode(raw).decode()})
    assert response.status_code == 200, response.text
    assert response.json()["doc_type"] == "material_list"
    return response.json()


def stored_candidates(http, cid):
    client, headers = http
    response = client.get(f"/cases/{cid}/pending-extractions", headers=headers["applicant1"])
    assert response.status_code == 200, response.text
    pending = {x["value"]: x for x in response.json()["items"] if x["kind"] == "material_names"}
    for role in ("applicant1", "auditor1"):
        view = client.get(f"/cases/{cid}/intake-view", headers=headers[role])
        assert view.status_code == 200, view.text
        assert {x["value"]: x for x in view.json()["pending"]["items"]
                if x["kind"] == "material_names"} == pending
    with SessionLocal() as db:
        assert {x["value"]: x for x in m.sm.pending_extractions(db, cid)
                if x["kind"] == "material_names"} == pending
        materials = {x.name for x in db.query(models.Material).filter_by(case_id=cid)}
        case = db.get(models.CaseApplication, cid)
        blockers = m.sm.material_safety_blockers(db, case)
        blocked = {name for block in blockers for name in block.get("materials", [])}
        must_review = {name for name, item in pending.items()
                       if item.get("suspect") or item.get("reason") == "incomplete_table"}
        assert must_review <= blocked
        if must_review:
            with pytest.raises(HTTPException) as exc:
                m._assert_materials_safe(db, case)
            assert exc.value.status_code == 409
    return materials, pending


SCENARIO = [["원재료명", "공급사", "원산지", "구분"],
            ["쌀가루", "가이드원료(주)", "대한민국", "식물성"],
            ["정제수", "주식회사 가이드수", "대한민국", "무기물"],
            ["소금", "가이드소금 Inc", "대한민국", "광물성"]]


@pytest.mark.parametrize("kind", ["xlsx", "pipe", "csv", "space", "tab"])
def test_d02_scenario_upload_preserves_materials_and_suspects(http, case_id, kind, monkeypatch):
    # AI can return any cell. All supplied candidates must survive the DB round trip.
    candidates = list(dict.fromkeys(cell for row in SCENARIO for cell in row))
    monkeypatch.setattr(m.ai_local, "llm_json", lambda *a, **k: {"material_names": candidates})
    upload(http, case_id, SCENARIO, kind)
    materials, pending = stored_candidates(http, case_id)
    expected = set(candidates) - set(SCENARIO[0]) if kind == "xlsx" else set(candidates)
    assert expected <= materials | pending.keys()
    assert {"쌀가루", "정제수", "소금"} <= materials | pending.keys()
    if kind == "xlsx":
        assert materials == {"쌀가루", "정제수", "소금"}
    for name, suspect in [("식물성", "category"), ("무기물", "category"), ("광물성", "category"),
                          ("대한민국", "country"), ("가이드원료(주)", "company")]:
        assert name not in materials
        assert pending[name]["suspect"] == suspect
        assert pending[name]["suspect_reason"]


@pytest.mark.parametrize("kind", ["xlsx", "pipe", "csv", "space", "tab"])
@pytest.mark.parametrize("sequence", ["", "1-1"])
@pytest.mark.parametrize("candidate_source", ["absent", "llm"])
def test_d02_skipped_rows_upload_preserves_every_raw_name(http, case_id, kind, sequence, candidate_source, monkeypatch):
    names = ["Lard", "Gelatin", "Turkey", "돼지", "알코올", "PT. Catalyst", "CV. Active", "Korea"]
    if candidate_source == "llm":
        monkeypatch.setattr(m.ai_local, "llm_json", lambda *a, **k: {"material_names": ["Water", *names]})
    rows = [["No", "원재료명", "공급사", "원산지"], ["1", "Water", "PT Supplier", "Korea"]]
    rows += [[sequence, name, "CV Supplier", "Indonesia"] for name in names]
    upload(http, case_id, rows, kind)
    materials, pending = stored_candidates(http, case_id)
    assert set(names) <= pending.keys()  # Exact source spelling, not just ontology canonical names.
    assert not set(names) & materials
    for name in ("Turkey", "Korea"):
        assert pending[name]["suspect"] == "country"
    for name in ("PT. Catalyst", "CV. Active"):
        assert pending[name]["suspect"] == "company"
    with SessionLocal() as db:
        doc = db.query(models.DocumentAsset).filter_by(case_id=case_id).one()
        if kind == "xlsx":
            assert set(names) <= set(m._material_source_names(doc.fields))


@pytest.mark.parametrize("legacy", ["strings", "markers_only"])
def test_d02_legacy_pending_and_rule_omissions_remain_in_safety_guard(http, case_id, monkeypatch, legacy):
    upload(http, case_id, [["No", "원재료명", "공급사", "원산지"], ["", "Water", "PT Supplier", "Korea"]])
    with SessionLocal() as db:
        doc = db.query(models.DocumentAsset).filter_by(case_id=case_id).one()
        fields = dict(doc.fields)
        # Replay pre-migration records: legacy strings, or only the saved marker body.
        if legacy == "strings":
            fields["_material_pending"] = [x["value"] for x in fields["_material_pending"]]
        else:
            fields.pop("_material_pending")
        fields["_rule_omissions"] = {"material_names": ["Water"]}
        doc.fields = fields
        db.commit()
    monkeypatch.setattr(intake, "_material_autofill_allowed", lambda *a: True)
    materials, pending = stored_candidates(http, case_id)
    assert "Water" not in materials
    assert pending["Water"]["reason"] == "incomplete_table"


@pytest.mark.parametrize("kind", ["xlsx", "pipe", "csv"])
@pytest.mark.parametrize("sequence", ["1", "", "1-1"])
def test_d02_bilingual_subcolumns_upload_keeps_one_name_per_material(http, case_id, kind, sequence):
    rows = [["No", "원재료명", "", "공급사", "원산지"], ["", "KOR", "ENG", "", ""],
            [sequence, "혼합제제", "Lard", "PT Supplier", "Korea"],
            [sequence, "복합원료", "Gelatin", "CV Supplier", "Indonesia"],
            [sequence, "", "Water", "PT Supplier", "Korea"]]
    upload(http, case_id, rows, kind)
    materials, pending = stored_candidates(http, case_id)
    expected = {"혼합제제", "복합원료", "Water"}
    assert expected <= materials | pending.keys()
    # 병기 영문을 별도 원재료/후보로 요구하지 않는다. 텍스트의 기존 위험 성분 검토는 유지한다.
    assert not {"Lard", "Gelatin"} & materials
    assert not any(pending.get(name, {}).get("suspect") == "non_name_column"
                   for name in ("Lard", "Gelatin"))
    if kind == "xlsx":
        # Raw bilingual cells remain screening input, without becoming extra composition rows.
        assert pending["Lard"]["reason"] == "source_risk"
        assert all(pending[name]["reason"] == "source_risk"
                   for name in ("Lard", "Gelatin") if name in pending)
    if sequence != "1":
        assert not expected & materials
        assert all(pending[name]["reason"] == "incomplete_table" for name in expected)
    elif kind == "xlsx":
        assert materials == expected


@pytest.mark.parametrize("kind", ["xlsx", "pipe"])
def test_d02_numbered_name_cells_demote_suspects_even_when_screened_safe(http, case_id, kind, monkeypatch):
    names = {"Korea": "country", "Indonesia": "country", "중국": "country", "Turkey": "country",
             "PT. Catalyst": "company", "CV. Active": "company", "Plant": "category", "동물": "category",
             "원재료명": "header"}
    rows = [["No", "원재료명", "공급사", "원산지"], ["1", "Water", "Acme Foods", "Korea"]]
    rows += [[str(i + 2), name, "Acme Foods", "Korea"] for i, name in enumerate(names)]
    monkeypatch.setattr(intake, "_material_autofill_allowed", lambda *a: True)
    upload(http, case_id, rows, kind)
    materials, pending = stored_candidates(http, case_id)
    assert not materials & names.keys()
    for name, suspect in names.items():
        assert pending[name]["suspect"] == suspect


def test_d02_origin_main_candidate_set_and_confirmation_are_preserved(http, case_id, monkeypatch):
    monkeypatch.delenv("GLHAC_EDITION", raising=False)
    names = ["Water", "소금", "Korea", "PT. Catalyst", "식물성", "원재료명", "임의 후보",
             "혼합간장((주)샘표식품)"]
    rows = [["원재료명", "공급사", "원산지"], ["Water", "Acme Foods", "Korea"],
            ["소금", "Other supplier", "Indonesia"]]
    monkeypatch.setattr(m.ai_local, "llm_json", lambda *a, **k: {"material_names": names})
    upload(http, case_id, rows, "pipe")
    materials, pending = stored_candidates(http, case_id)
    source = subprocess.check_output(["git", "show", "origin/main:app/intake.py"], text=True)
    original = next(node for node in ast.parse(source).body
                    if isinstance(node, ast.FunctionDef) and node.name == "aggregate_fields")
    namespace = dict(vars(intake))  # Unchanged dependencies; execute the actual origin/main aggregator.
    # The merged module exposes this vocabulary dynamically; use the original
    # assignment together with the original function in this isolated namespace.
    applicant_docs = next(node for node in ast.parse(source).body
                          if isinstance(node, ast.Assign)
                          and any(isinstance(target, ast.Name) and target.id == "_APPLICANT_DOCS"
                                  for target in node.targets))
    exec(compile(ast.Module(body=[applicant_docs], type_ignores=[]), "origin/main:app/intake.py", "exec"), namespace)
    exec(compile(ast.Module(body=[original], type_ignores=[]), "origin/main:app/intake.py", "exec"), namespace)
    with SessionLocal() as db:
        doc = db.query(models.DocumentAsset).filter_by(case_id=case_id).one()
        baseline = namespace["aggregate_fields"]([{"doc_type": doc.doc_type, "fields": doc.fields,
                                                  "text_full": doc.text_full}])
    old_candidates = set(baseline["materials"]) | {x["value"] for x in baseline["pending"]}
    assert set(names) <= old_candidates <= materials | pending.keys()
    assert set(baseline["materials"]) - {v for v, x in pending.items() if x.get("suspect")} <= materials
    assert pending["Acme Foods"]["suspect"] == "non_name_column"


def test_d02_frozen_reprocess_keeps_pending_and_requires_explicit_selection(http, case_id):
    upload(http, case_id, [["No", "원재료명", "공급사", "원산지"],
                          ["", "Turkey", "PT Supplier", "Korea"]])
    client, headers = http
    with SessionLocal() as db:
        case = db.get(models.CaseApplication, case_id)
        doc = db.query(models.DocumentAsset).filter_by(case_id=case_id).one()
        did = doc.document_id
        case.scope_frozen = True
        db.commit()
    response = client.post(f"/documents/{did}/reprocess", headers=headers["admin"])
    assert response.status_code == 200, response.text
    _, pending = stored_candidates(http, case_id)
    assert pending["Turkey"]["requires_scope_unlock"] is True
    with SessionLocal() as db:
        doc = db.get(models.DocumentAsset, did)
        assert {x["value"] for x in doc.fields["_scope_pending"]} >= {"Turkey", "PT Supplier", "Korea"}
        db.get(models.CaseApplication, case_id).scope_frozen = False
        db.commit()
    response = client.post(f"/cases/{case_id}/pending-extractions/apply", json={}, headers=headers["applicant1"])
    assert response.status_code == 200 and response.json()["count"] == 0, response.text
    _, pending = stored_candidates(http, case_id)
    assert "Turkey" in pending
    response = client.post(f"/cases/{case_id}/pending-extractions/apply", json={"values": ["Turkey"]},
                           headers=headers["applicant1"])
    assert response.status_code == 200, response.text
    materials, pending = stored_candidates(http, case_id)
    assert "Turkey" in materials and "Turkey" not in pending


@pytest.mark.parametrize("title", ["사 업 자 등 록 증\n", ""])
def test_d01_signup_restoration_survives_upload_and_verification(http, monkeypatch, title):
    digits = str(uuid4().int)[:10]
    number = digits[:3] + "-" + digits[3:5] + "-" + digits[5:]
    text = title + f"등 록 번 호 : {number}\n상호: Third review"
    monkeypatch.setattr(intake, "parse_file", lambda *a, **k: text)
    monkeypatch.setattr(m.ai_local, "provider", lambda: "ollama")
    monkeypatch.setattr(m.ai_local, "llm_json", lambda *a, **k: {
        "doc_type": "nib_business_license", "fields": {"company_name": "Third review"}})
    with fitz.open() as pdf:
        pdf.new_page()
        b64 = base64.b64encode(pdf.tobytes()).decode()
    client, _ = http
    response = client.post("/auth/ocr-extract", json={"image_b64": b64, "filename": "사업자등록증.pdf"})
    assert response.status_code == 200, response.text
    restored = response.json()
    assert restored["fields"]["nib"] == number
    assert intake.autofill_value_in_text("nib", restored["fields"]["nib"], text)
    assert intake._field_value_grounded("nib", restored["fields"]["nib"], text)
    response = client.post("/auth/register", json={
        "username": "third_" + uuid4().hex[:12], "password": "Passw0rd!23",
        "company_email": "third@example.com", "email_consent": True,
        "company_name": "Third review", "nib": number, "responsible_person": "Kim", "address": "Seoul",
        "biz_doc_b64": b64, "biz_doc_filename": "사업자등록증.pdf",
        "extraction_receipt": restored["extraction_receipt"]})
    assert response.status_code == 200, response.text
    org_id = response.json()["org_id"]
    monkeypatch.setattr(m.ai_local, "llm_json", lambda *a, **k: {
        "verdict": "ok", "doc_type_ok": True, "field_issues": [], "summary": "Verified"})
    with SessionLocal() as db:
        case = db.query(models.CaseApplication).filter_by(org_id=org_id).one()
        case_id = case.case_id
        doc = db.query(models.DocumentAsset).filter_by(case_id=case_id).one()
        assert case.nib == number and doc.fields["nib"] == number
        assert intake.verify_extraction(doc.doc_type, doc.filename, doc.text_full, doc.fields)["verdict"] == "ok"
        m._verify_doc(db, doc, case)
    with SessionLocal() as db:
        assert db.get(models.CaseApplication, case_id).nib == number
        doc = db.query(models.DocumentAsset).filter_by(case_id=case_id).one()
        assert doc.fields["_verify"]["verdict"] == "ok"
        assert not doc.fields["_verify"]["field_issues"]


@pytest.mark.parametrize("supplier", [
    "1. 공급업체 등록번호: 999-88-77777", "- 공급사 사업자등록번호: 999-88-77777",
    "• 공급사 사업자등록번호: 999-88-77777", "원료 공급사 등록번호: 999-88-77777",
    "공급자(상호): 가나다\n등록번호: 999-88-77777",
    "법인등록번호: 999-88-77777", "법 인 등 록 번 호: 999-88-77777",
    "법인등록번호: 123456-1234567",
])
def test_d01_supplier_and_corporate_numbers_never_fill_nib(http, case_id, supplier, monkeypatch):
    text = "사업자등록증\n" + supplier
    assert _korean_registration_number(text) is None
    assert not intake.autofill_value_in_text("nib", "999-88-77777", text)
    assert _korean_registration_number(text + "\n신청자 등록번호: 123-45-67890") == "123-45-67890"
    monkeypatch.setattr(intake, "parse_file", lambda *a, **k: text)
    restored = m._auth_ocr_extract_file(b"%PDF-test", False)
    assert not restored["fields"].get("nib")
    client, headers = http
    response = client.post(f"/cases/{case_id}/parse-file", headers=headers["applicant1"], json={
        "doc_type": "nib_business_license", "filename": "registration.txt",
        "file_b64": base64.b64encode(text.encode()).decode()})
    assert response.status_code == 200, response.text
    with SessionLocal() as db:
        assert db.get(models.CaseApplication, case_id).nib is None


def test_org_payment_report_handles_nullable_org_id(http, case_id):
    client, headers = http
    with SessionLocal() as db:
        orphan = models.CaseApplication(company_name="No org", org_id="legacy-org")
        db.add(orphan)
        db.flush()
        orphan_id = orphan.case_id
        for cid in (case_id, orphan.case_id):
            inv = models.Invoice(case_id=cid, total=120, currency="USD", status="paid")
            db.add(inv)
            db.flush()
            db.add(models.Payment(case_id=cid, invoice_id=inv.invoice_id, amount=120,
                                  currency="USD", status="confirmed"))
        db.commit()
    # Current schema is NOT NULL; older DBs can hydrate None. Preserve the real report queries.
    def legacy_nullable_org(case, context):
        if case.case_id == orphan_id:
            set_committed_value(case, "org_id", None)

    event.listen(models.CaseApplication, "load", legacy_nullable_org)
    try:
        response = client.get("/admin/payments/report?group=org", headers=headers["admin"])
    finally:
        event.remove(models.CaseApplication, "load", legacy_nullable_org)
    assert response.status_code == 200, response.text
    row = next(x for x in response.json()["rows"] if x["key"] == "unknown" and x["currency"] == "USD")
    assert row["invoiced"] == row["paid"] == row["net"] == 120
    assert all(isinstance(x["key"], str) for x in response.json()["rows"])


@pytest.mark.parametrize("manual", [None, "reject", "approve"])
def test_mock_report_requires_manual_approval(http, case_id, monkeypatch, manual):
    client, headers = http
    with SessionLocal() as db:
        case = db.get(models.CaseApplication, case_id)
        for section, _ in m.mock_evidence_sections(case.scheme):
            db.add(models.DocumentAsset(case_id=case_id, filename=section + ".png", doc_type="mock_evidence_" + section))
            m.sm.record_event(db, case, case.status, case.status, "mock_audit.evidence",
                              payload={"section": section, "verdict": "comply"})
        for element in m._ensure_hpas(db, case_id, persist=True).values():
            element.status = "ok"
        if manual:
            m.sm.record_event(db, case, case.status, case.status, "mock_audit.manual", payload={"decision": manual})
        db.commit()
    note = "Evidence is sufficient."
    monkeypatch.setattr(m.ai_local, "llm_text", lambda *a, **k: note)
    response = client.post(f"/cases/{case_id}/mock-audit/ai-report/run", headers=headers["admin"])
    assert response.status_code == 200, response.text
    report = response.json()["report"]
    assert report["sjph_completion"] == 100 and not report["unassessed"] and not report["evidence_missing"]
    assert report["manual_status"] == manual
    assert report["verdict_overall"] == ("적합" if manual == "approve" else "미판정")
    assert (report["llm_note"] == note) is (manual == "approve")
    assert report["note_rejected_reason"] == (None if manual == "approve" else "incomplete_state")
    if manual != "approve":
        assert "할랄매뉴얼 미승인" in report["llm_note"]
    with SessionLocal() as db:
        assert m._mock_report_latest(db, case_id) == report
