"""역할별 시나리오 결함 A — 외부 AI/OCR 없이 API·마이그레이션·v4 회귀."""
import base64
from collections import OrderedDict
from pathlib import Path
import re
import subprocess

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, inspect, text

from app import intake, main as m, models, nav8
from app.db import SessionLocal


ROOT = Path(__file__).resolve().parents[1]
BIZ_TEXT = ("사업자등록증\n등록번호 : 123-45-67890\n상호 : 가상식품\n"
            "대표자 : 홍길동\n사업장소재지 : 서울특별시 중구 세종대로 10\n")


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    monkeypatch.setattr(m, "_AUTOPARSE", False)
    monkeypatch.setattr(m, "_DOC_VERIFY", False)
    monkeypatch.setattr(m, "_OCR_EXTRACT_CACHE", OrderedDict())
    monkeypatch.setattr(m, "_PUBLIC_OCR_HITS", {})
    monkeypatch.setattr(m.auth, "_USERNAME_CHECK_ATTEMPTS", {})
    monkeypatch.setattr(m.ai_local, "provider", lambda: "none")

    def forbidden(*args, **kwargs):
        pytest.fail("외부 AI/OCR 호출 금지")

    monkeypatch.setattr(m.ai_local, "llm_json", forbidden)
    monkeypatch.setattr(intake, "parse_file", forbidden)


@pytest.fixture
def http():
    with TestClient(m.app) as client:
        headers = {}
        for role in ("applicant", "auditor"):
            response = client.post("/auth/login", json={"username": role + "1", "password": "pw"})
            assert response.status_code == 200, response.text
            headers[role] = {"Authorization": "Bearer " + response.json()["token"]}
        yield client, headers


@pytest.fixture
def document(http):
    with SessionLocal() as db:
        case = models.CaseApplication(org_id="org_demo", company_name="Scenario A")
        db.add(case)
        db.flush()
        doc = models.DocumentAsset(case_id=case.case_id, filename="process_flow.pdf",
                                   doc_type="process_flow", fields={})
        db.add(doc)
        db.commit()
        return case.case_id, doc.document_id


def review(http, did, status, **extra):
    client, headers = http
    return client.patch(f"/documents/{did}/review", headers=headers["auditor"],
                        json={"review_status": status, **extra})


def test_d03_rejection_reason_persisted_listed_and_audited(http, document):
    client, headers = http
    cid, did = document
    reason = "공정도 누락 <확인>\n다시 제출해 주세요."
    response = review(http, did, "rejected", reason="  " + reason + "  ")
    assert response.status_code == 200, response.text
    assert response.json()["review_note"] == reason
    for role in ("applicant", "auditor"):
        response = client.get(f"/cases/{cid}/documents", headers=headers[role])
        assert response.status_code == 200, response.text
        doc = next(d for d in response.json() if d["document_id"] == did)
        assert (doc["review_status"], doc["review_note"]) == ("rejected", reason)
    response = client.get(f"/cases/{cid}/preassess/dossier", headers=headers["auditor"])
    assert response.status_code == 200, response.text
    assert response.json()["documents"][0]["review_note"] == reason
    with SessionLocal() as db:
        assert db.get(models.DocumentAsset, did).review_note == reason
        event = db.query(models.WorkflowEvent).filter_by(case_id=cid, action="documents.review").one()
        assert event.payload["reason"] == reason


@pytest.mark.parametrize("extra", [{}, {"reason": None}, {"reason": ""}, {"reason": " \n\t "}])
def test_d03_rejection_requires_reason_without_mutation(http, document, extra):
    cid, did = document
    response = review(http, did, "rejected", **extra)
    assert response.status_code == 422, response.text
    assert response.json()["detail"] == {"code": "REASON_REQUIRED"}
    with SessionLocal() as db:
        doc = db.get(models.DocumentAsset, did)
        assert (doc.review_status, doc.review_note) == ("pending", None)
        assert db.query(models.WorkflowEvent).filter_by(case_id=cid, action="documents.review").count() == 0


@pytest.mark.parametrize("status", ["approved", "pending"])
def test_d03_positive_or_pending_review_clears_reason(http, document, status):
    cid, did = document
    assert review(http, did, "rejected", reason="누락").status_code == 200
    response = review(http, did, status, reason="지워야 하는 이전 사유")
    assert response.status_code == 200, response.text
    assert response.json()["review_note"] is None
    with SessionLocal() as db:
        assert db.get(models.DocumentAsset, did).review_note is None
        events = db.query(models.WorkflowEvent).filter_by(case_id=cid, action="documents.review").all()
        assert next(e for e in events if e.payload["review_status"] == status).payload["reason"] is None


@pytest.mark.parametrize("reason,expected", [(None, None), ("  보완 요청  ", "보완 요청")])
def test_d03_rework_reason_optional(http, document, reason, expected):
    _, did = document
    response = review(http, did, "rework", reason=reason)
    assert response.status_code == 200, response.text
    with SessionLocal() as db:
        assert db.get(models.DocumentAsset, did).review_note == expected


def test_d03_reason_length_limit(http, document):
    _, did = document
    assert review(http, did, "rejected", reason="가" * 2000).status_code == 200
    assert review(http, did, "rejected", reason="가" * 2001).status_code == 422


def test_d03_existing_database_review_note_backfill(monkeypatch):
    legacy = create_engine("sqlite://")
    try:
        with legacy.begin() as conn:
            conn.execute(text("CREATE TABLE document_asset (document_id TEXT PRIMARY KEY, filename TEXT, review_status TEXT)"))
            conn.execute(text("INSERT INTO document_asset VALUES ('old', 'old.pdf', 'rejected')"))
        monkeypatch.setattr(m, "engine", legacy)
        m._migrate()
        m._migrate()  # 기존 경량 마이그레이션은 반복 기동에도 안전해야 한다.
        columns = {c["name"]: c for c in inspect(legacy).get_columns("document_asset")}
        assert str(columns["review_note"]["type"]) == "TEXT"
        with legacy.connect() as conn:
            assert conn.execute(text("SELECT filename, review_status, review_note FROM document_asset")).one() == (
                "old.pdf", "rejected", None)
    finally:
        legacy.dispose()


def ocr_result(http, monkeypatch, source, ai_fields=None, evidence=None):
    import fitz

    client, _ = http
    # _guide_out은 로컬 재현 산출물이라 Git 제외 대상이다. 테스트는 독립적인 PDF를 쓴다.
    with fitz.open() as pdf:
        pdf.new_page()
        raw = pdf.tobytes()
    calls = []

    def parse(filename, content):
        assert filename == "upload.pdf" and content == raw
        calls.append(filename)
        return source

    monkeypatch.setattr(intake, "parse_file", parse)
    if ai_fields is not None:
        monkeypatch.setattr(m.ai_local, "provider", lambda: "ollama")
        monkeypatch.setattr(m.ai_local, "llm_json", lambda *a, **k: {
            "doc_type": "nib_business_license", "fields": ai_fields, "evidence": evidence or {}})
    response = client.post("/auth/ocr-extract", json={"image_b64": base64.b64encode(raw).decode()})
    assert response.status_code == 200, response.text
    assert calls == ["upload.pdf"]
    return response.json()


@pytest.mark.parametrize("ai_fields,evidence", [
    (None, None),
    ({"company_name": "가상식품"}, None),
    ({"nib": "123-45-67890"}, {"nib": "원문에 없는 인용"}),
    ({"nib": "999-99-99999"}, {"nib": "999-99-99999"}),
])
def test_d01_korean_nib_survives_ai_omission_or_rejection(http, monkeypatch, ai_fields, evidence):
    result = ocr_result(http, monkeypatch, BIZ_TEXT, ai_fields, evidence)
    assert result["fields"]["nib"] == "123-45-67890"
    assert "nib" in result["filled"] and "nib" not in result["missing"]
    assert result["field_meta"]["nib"]["accepted"] is True
    assert result["field_sources"]["nib"] == "rule"
    from app.document_extraction import receipt_metadata
    receipt = receipt_metadata(result["extraction_receipt"], result["fields"], m.auth.SECRET)
    assert receipt["nib"]["source"] == "rule" and receipt["nib"]["accepted"] is True


@pytest.mark.parametrize("label", ["등록번호", "등 록 번 호", "사업자등록번호"])
def test_d01_registration_label_wins_over_earlier_number(http, monkeypatch, label):
    source = "참고 번호 234-56-78901\n" + BIZ_TEXT.replace("등록번호", label)
    result = ocr_result(http, monkeypatch, source, {"nib": "234-56-78901"})
    assert result["fields"]["nib"] == "123-45-67890"


@pytest.mark.parametrize("number", ["", "법인등록번호 : 110111-1234567", "등록번호 : 9123-45-678900"])
def test_d01_no_korean_nib_without_original_number(http, monkeypatch, number):
    source = BIZ_TEXT.replace("등록번호 : 123-45-67890", number)
    result = ocr_result(http, monkeypatch, source, {"nib": "123-45-67890"}, {"nib": "등록번호 : 123-45-67890"})
    assert not result["fields"].get("nib")
    assert "nib" in result["missing"]


def test_d01_does_not_restore_supplier_number(http, monkeypatch):
    source = "사업자등록증\n공급사: 등록번호 : 123-45-67890\n신청자: 상호 : 가상식품"
    result = ocr_result(http, monkeypatch, source, {"company_name": "가상식품"})
    assert not result["fields"].get("nib")


@pytest.mark.parametrize("ai_fields,expected", [(None, "1234567890123"), ({"company_name": "PT Sample"}, None)])
def test_d01_indonesian_nib_path_unchanged(http, monkeypatch, ai_fields, expected):
    source = "Nama Perusahaan : PT Sample\nNomor Induk Berusaha : 1234567890123\nAlamat Perusahaan : Jakarta"
    result = ocr_result(http, monkeypatch, source, ai_fields)
    assert result["fields"].get("nib") == expected


def test_d13_formal_required_markers_match_server():
    source = (ROOT / "app/static/v4/js/formal-app.js").read_text()
    ids = dict(zip(m.FORMAL_REQUIRED, ("fa-process", "fa-mgmt", "fa-period", "fa-signer")))
    assert set(ids) == {"process_summary", "halal_management", "preferred_audit_period", "signer_name"}
    for element_id in [*ids.values(), "fa-pledge", "fa-pad"]:
        field = re.search(r'<div class="field">(?:(?!<div class="field">).)*?id="' + element_id + r'".*?</div>', source)
        assert field and '<span class="req">*</span>' in field.group(), element_id
    for element_id in ("fa-nonhalal", "fa-sales"):
        line = next(line for line in source.splitlines() if f'id="{element_id}"' in line)
        assert 'class="req"' not in line


@pytest.mark.parametrize("formal_flow", ["0", "1"])
def test_d09_pathway_wait_owner_and_next_action(http, document, monkeypatch, formal_flow):
    client, headers = http
    cid, _ = document
    monkeypatch.setenv("GLHAC_FORMAL_FLOW", formal_flow)
    with SessionLocal() as db:
        case = db.get(models.CaseApplication, cid)
        case.status = "pathway_determination"
        db.commit()
        nav = nav8.compute_step8(db, case)
        assert nav["owner"] == "consultant" and nav["step"] == 1
        assert nav["next_action"] == "컨설턴트 경로 확정 대기"
        case.status = "supplementation_submitted"
        assert nav8.compute_step8(db, case)["owner"] == "auditor"
        db.rollback()
    response = client.get("/cases", headers=headers["applicant"])
    assert response.status_code == 200, response.text
    case = next(row for row in response.json()["items"] if row["case_id"] == cid)
    assert case["owner"] == "consultant" and case["next_action"] == nav["next_action"]


@pytest.mark.parametrize("training,expiry", [("SJPH 교육 2026-11 이수 <인증>", "2027-11-30"), (None, None)])
def test_d11_supervisor_training_round_trip(http, training, expiry):
    client, headers = http
    response = client.post("/orgs/org_demo/penyelia", headers=headers["applicant"],
                           json={"name": "테스트 감독자", "training_cert": training, "cert_expiry": expiry})
    assert response.status_code == 200, response.text
    did = response.json()["penyelia_id"]
    response = client.get("/orgs/org_demo/penyelia", headers=headers["applicant"])
    assert response.status_code == 200, response.text
    row = next(row for row in response.json()["items"] if row["penyelia_id"] == did)
    assert row["training_cert"] == training and row["cert_expiry"] == expiry
    assert row["status"] == "active"


@pytest.mark.parametrize("defect", ["D03", "D12", "D09", "D10", "D11"])
def test_v4_scenario_defects(defect):
    result = subprocess.run(["node", "--test", "--test-name-pattern=" + defect,
                             str(ROOT / "tests/scenario_defects_a.test.cjs")],
                            capture_output=True, text=True, timeout=30)
    assert result.returncode == 0, result.stdout + result.stderr
