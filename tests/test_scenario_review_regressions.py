"""First-review counterexamples, checked against the uncommitted scenario fixes."""
import base64

import pytest
from fastapi.testclient import TestClient

from app import intake, main as m, models
from app.biz_doc import _parse_biz_doc
from app.db import SessionLocal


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
        pytest.fail("Review regressions must not call external AI/OCR")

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
        case = models.CaseApplication(org_id="org_demo", company_name="Review counterexamples")
        db.add(case)
        db.commit()
        return case.case_id


BROKEN_TABLES = [
    pytest.param("정제수  SupplierB  대한민국\n대두  SupplierC  대한민국  확인",
                 ["정제수", "대두"], id="empty-last-column"),
    pytest.param("Sodium  Chloride  SupplierB  대한민국  확인\n대두  SupplierC  대한민국  확인",
                 ["Sodium Chloride", "대두"], id="spaces-inside-name"),
    pytest.param("1 / 2\n\f대두  SupplierB  대한민국  확인\n정제수  SupplierC  대한민국  확인",
                 ["대두", "정제수"], id="second-page-without-header"),
    pytest.param("Sodium\nChloride  SupplierB  대한민국  확인",
                 ["Sodium Chloride"], id="wrapped-name-cell"),
]


@pytest.mark.parametrize("tail,names", BROKEN_TABLES)
@pytest.mark.parametrize("source", ["structural", "llm"])
def test_review_1_incomplete_table_never_loses_materials(tail, names, source):
    text = "원재료명  공급사  원산지  비고\n쌀가루  SupplierA  대한민국  확인\n" + tail
    expected = ["쌀가루", *names]
    result = intake.aggregate_fields([{"doc_type": "material_list", "text": text, "fields": {
        "material_names": expected, "_sources": {"material_names": source}}}])
    pending = [x["value"] for x in result["pending"]]
    assert set(expected) <= set(result["materials"] + pending)
    assert not result.get("excluded")
    if source == "structural":
        assert result["materials"] == expected and not pending
    else:
        assert set(names).issubset(pending)


def test_review_1_incomplete_table_keeps_rule_omissions_pending():
    result = intake.aggregate_fields([{"doc_type": "material_list", "text": (
        "원재료명  공급사  원산지  비고\n쌀가루  SupplierA  한국  확인\n정제수  SupplierB  한국"),
        "fields": {"material_names": ["쌀가루"], "_rule_omissions": {"material_names": ["정제수"]}}}])
    assert "정제수" in [x["value"] for x in result["pending"]]
    assert not result.get("excluded")


def test_review_1_structural_names_are_not_reparsed(monkeypatch):
    monkeypatch.setattr(intake, "_material_table_names", lambda *a: pytest.fail("Structural cells are authoritative"))
    result = intake.aggregate_fields([{"doc_type": "material_list", "text": "OCR flattened table", "fields": {
        "material_names": ["정제수", "대두", "Sodium Chloride"], "_sources": {"material_names": "structural"}}}])
    assert result["materials"] == ["정제수", "대두", "Sodium Chloride"]


@pytest.mark.parametrize("name", ["Turkey", "터키", "Turki"])
def test_review_2_country_collision_in_name_column_is_preserved(name):
    result = intake.aggregate_fields([{"doc_type": "material_list", "text": (
        "원재료명|공급사|원산지\n" + name + "|PT Supplier|Turkey\nWater|CV Supplier|Turki"),
        "fields": {"material_names": [name, "Water", "PT Supplier", "CV Supplier", "Turkey", "Turki"]}}])
    assert name in result["materials"] + [x["value"] for x in result["pending"]]
    assert all(x["value"] != name for x in result.get("excluded", []))
    assert not {"PT Supplier", "CV Supplier"}.intersection(result["materials"])


@pytest.mark.parametrize("name,expected", [
    ("혼합간장((주)샘표식품)", "혼합간장((주)샘표식품)"),
    ("복합조미식품(주식회사 진미)", "복합조미식품(주식회사 진미)"),
    ("설탕(주)", "설탕(주)"), ("정제수(주)", "정제수(주)"),
    ("Enzyme PT-100", "Enzyme PT-100"), ("Flavor CV-2", "Flavor CV-2"),
])
@pytest.mark.parametrize("source", ["structural", "llm"])
def test_review_2_company_annotations_and_product_codes_survive(name, expected, source):
    result = intake.aggregate_fields([{"doc_type": "material_list", "text": (
        "원재료명|공급사|원산지\n" + name + "|PT Supplier|Korea"),
        "fields": {"material_names": [name], "_sources": {"material_names": source}}}])
    assert expected in result["materials"] + [x["value"] for x in result["pending"]]
    assert all(x["value"] != name for x in result.get("excluded", []))


@pytest.mark.parametrize("name", ["Turkey", "터키", "Turki", "설탕(주)", "정제수(주)"])
def test_review_2_ambiguous_flat_candidates_wait_for_review(name):
    result = intake.aggregate_fields([{"doc_type": "material_list", "fields": {"material_names": [name]}}])
    assert [x["value"] for x in result["pending"]] == [name]
    assert not result.get("excluded", [])


def test_review_2_non_material_structure_does_not_revive_ambiguous_candidates():
    result = intake.aggregate_fields([{"doc_type": "material_list", "fields": {
        "material_names": ["Turkey", "설탕(주)"], "_sources": {"material_names": "structural_reject"}}}])
    assert not result["materials"] and not result["pending"]


@pytest.mark.parametrize("note", [
    "적합하지 않습니다.", "준비가 완료되지 않았습니다.", "충분하지 않습니다.", "충분치 않습니다.",
    "증빙이 불충분합니다.", "not ready", "not sufficient", "not compliant", "not adequate",
    "belum siap", "tidak memadai", "tidak cukup", "belum sesuai", "kurang cukup", "kurang memadai",
    "적합 3건, 부적합 1건으로 종합 부적합입니다.",
    "일부 증빙은 적합하지만 종합적으로 준비가 완료되지 않았습니다.",
    "현장심사 진행 가능 여부는 미평가 항목을 확인한 뒤 결정해야 합니다.",
    "The evidence is not ready or sufficient.", "Semua bukti belum siap dan memadai.",
])
def test_review_3_negative_or_counted_notes_are_preserved(note):
    # 미완료 상태는 자유 문장 대신 템플릿만 허용한다. 기존 문장 검증은 완료 상태에서 유지.
    report = {"unassessed": 0, "evidence_missing": [], "nonconformity": 0, "sjph_completion": 100, "manual_status": "approve"}
    assert m._mock_ai_note_checked(report, note) == (note, None)


@pytest.mark.parametrize("note", [
    "종합적으로 준비 완료입니다.", "모두 적합합니다.", "현장심사 진행 가능합니다.",
    "미평가가 남아 있지만 모두 적합하며 현장심사 진행 가능합니다.",
    "All evidence is ready for the onsite audit.", "Semua bukti siap dan memadai.",
])
def test_review_3_overall_positive_claim_still_blocked(note):
    report = {"unassessed": 1, "evidence_missing": ["missing"], "nonconformity": 0, "sjph_completion": 100}
    checked, reason = m._mock_ai_note_checked(report, note)
    assert checked != note and reason == "incomplete_state"


def test_review_3_incomplete_summary_uses_the_same_deterministic_template(case_id):
    with SessionLocal() as db:
        report = m._mock_ai_report_build(db, db.get(models.CaseApplication, case_id))
    assert report["unassessed"] and report["evidence_missing"]
    checked, reason = m._mock_ai_note_checked(report, report["summary"])
    assert (checked, reason) == m._mock_ai_note_checked(report, "")
    assert reason == "incomplete_state" and "심사원 확인 필요" in checked


@pytest.mark.parametrize("number", ["234-56-78901", "021-55-12345"])
@pytest.mark.parametrize("allow_ai", [False, True])
def test_review_4_unlabelled_numbers_are_not_accepted(monkeypatch, number, allow_ai):
    text = "사업자등록증\n참고 번호 " + number + "\n상호 : 가상식품"
    monkeypatch.setattr(intake, "parse_file", lambda *a, **k: text)
    if allow_ai:
        monkeypatch.setattr(m.ai_local, "provider", lambda: "ollama")
        monkeypatch.setattr(m.ai_local, "llm_json", lambda *a, **k: {
            "doc_type": "nib_business_license", "fields": {"company_name": "가상식품"}})
    result = m._auth_ocr_extract_file(b"%PDF-test", allow_ai)
    assert result["field_meta"].get("nib", {}).get("accepted") is not True
    assert not _parse_biz_doc(text).get("nib")


@pytest.mark.parametrize("label", ["등록번호", "등 록 번 호", "사업자등록번호"])
def test_review_4_supplier_first_applicant_number_is_selected(monkeypatch, label):
    text = ("사업자등록증\n공급사: " + label + " : 999-88-77777\n"
            "신청자: " + label + " : 123-45-67890\n상호 : 가상식품")
    monkeypatch.setattr(intake, "parse_file", lambda *a, **k: text)
    monkeypatch.setattr(m.ai_local, "provider", lambda: "ollama")
    monkeypatch.setattr(m.ai_local, "llm_json", lambda *a, **k: {
        "doc_type": "nib_business_license", "fields": {"company_name": "가상식품"}})
    result = m._auth_ocr_extract_file(b"%PDF-test", True)
    assert result["fields"].get("nib") == "123-45-67890"
    assert result["field_meta"]["nib"]["accepted"] is True
    assert _parse_biz_doc(text)["nib"] == "123-45-67890"


def test_review_4_existing_indonesian_nib_priority_is_unchanged(monkeypatch):
    text = ("Nama Perusahaan : PT Sample\nNomor Induk Berusaha : 1234567890123\n"
            "등록번호 : 123-45-67890")
    monkeypatch.setattr(intake, "parse_file", lambda *a, **k: text)
    result = m._auth_ocr_extract_file(b"%PDF-test", False)
    assert result["fields"].get("nib") == "1234567890123"


@pytest.mark.parametrize("stored", [None, "", "  "])
@pytest.mark.parametrize("endpoint", ["list", "settlement", "report"])
def test_review_6_2_payment_falls_back_to_invoice_before_contract(http, case_id, stored, endpoint):
    client, headers = http
    org_id = "review_" + case_id
    with SessionLocal() as db:
        db.add(models.Org(org_id=org_id, name="Invoice currency test"))
        db.get(models.CaseApplication, case_id).org_id = org_id
        db.add(models.Contract(case_id=case_id, currency="IDR"))
        inv = models.Invoice(case_id=case_id, currency="USD", total=110, status="paid")
        db.add(inv)
        db.flush()
        payment = models.Payment(case_id=case_id, invoice_id=inv.invoice_id, currency="KRW",
                                 amount=110, status="confirmed")
        db.add(payment)
        db.flush()
        payment.currency = stored
        db.commit()
    if endpoint == "list":
        response = client.get(f"/cases/{case_id}/payments", headers=headers)
        assert response.status_code == 200, response.text
        assert response.json()[0]["currency"] == "USD"
    else:
        url = f"/admin/settlement?org_id={org_id}" if endpoint == "settlement" else "/admin/payments/report?group=org"
        response = client.get(url, headers=headers)
        assert response.status_code == 200, response.text
        rows = response.json()["by_currency"] if endpoint == "settlement" else [
            row for row in response.json()["rows"] if row["key"] == org_id]
        assert [(x["currency"], x["invoiced"], x["paid"])
                for x in rows] == [("USD", 110, 110)]


def test_review_6_2_new_payment_uses_invoice_currency(http, case_id):
    client, headers = http
    with SessionLocal() as db:
        db.add(models.Contract(case_id=case_id, currency="IDR"))
        inv = models.Invoice(case_id=case_id, currency="USD", total=110, status="waiting_payment")
        db.add(inv)
        db.commit()
        iid = inv.invoice_id
    response = client.post(f"/invoices/{iid}/payment", headers=headers, json={"method": "manual", "amount": 110})
    assert response.status_code == 200, response.text
    assert response.json()["currency"] == "USD"


@pytest.mark.parametrize("currency", ["USD", " idr "])
def test_review_6_3_quote_only_board_uses_quote_currency(http, case_id, currency):
    client, headers = http
    with SessionLocal() as db:
        case = db.get(models.CaseApplication, case_id)
        m.sm.record_event(db, case, case.status, case.status, "quote.issued",
                          payload={"total": 110, "currency": currency})
        db.commit()
    response = client.get("/admin/billing/board", headers=headers)
    assert response.status_code == 200, response.text
    row = next(x for x in response.json()["items"] if x["case_id"] == case_id)
    assert row["contract_id"] is None and row["quote_total"] == 110
    assert row["currency"] == currency.strip().upper()


def test_review_9_3_reprocess_keeps_review_and_new_upload_has_no_note(case_id, monkeypatch):
    content = base64.b64encode(b"original").decode()
    monkeypatch.setattr(intake, "parse_file", lambda *a, **k: "reference text")
    monkeypatch.setattr(intake, "classify", lambda *a, **k: {"doc_type": "other", "fields": {}, "confidence": 1})
    monkeypatch.setattr(m, "_notify_package_gaps", lambda *a, **k: None)
    with SessionLocal() as db:
        case = db.get(models.CaseApplication, case_id)
        doc = models.DocumentAsset(case_id=case_id, filename="reference.txt", doc_type="other", fields={},
                                   content_b64=content, file_hash=m._sha256_b64(content),
                                   review_status="rejected", review_note="원본 보완 필요")
        db.add(doc)
        db.commit()
        did = doc.document_id
        m._reprocess_doc(db, doc, case, apply=False)
        db.refresh(doc)
        assert (doc.review_status, doc.review_note) == ("rejected", "원본 보완 필요")
        for payload, duplicate in [(content, True), (base64.b64encode(b"replacement").decode(), False)]:
            res = {"classified": [{"filename": "reference.txt", "doc_type": "other", "fields": {},
                                   "content_b64": payload, "text_full": "reference text", "confidence": 1}],
                   "extracted": {}}
            m._apply_intake_autofill(db, case, res, {did: m.document_snapshot(doc)})
            db.commit()
            if duplicate:
                assert db.query(models.DocumentAsset).filter_by(case_id=case_id).count() == 1
                assert (doc.review_status, doc.review_note) == ("rejected", "원본 보완 필요")
            else:
                fresh = db.query(models.DocumentAsset).filter(
                    models.DocumentAsset.case_id == case_id, models.DocumentAsset.document_id != did).one()
                assert (fresh.review_status, fresh.review_note) == ("pending", None)
