"""Automatic identity conflicts and exhausted parser failures must not strand intake."""
import ast
import base64
import json
import queue
import subprocess
import uuid
from types import SimpleNamespace

import fitz
import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient

from app import main as m, models
from app.routers import preassess_edition as pe


class DrainQueue(queue.Queue):
    def get(self, *args, **kwargs):
        if self.empty():
            raise StopIteration
        return super().get(*args, **kwargs)


@pytest.fixture
def intake_case(monkeypatch):
    monkeypatch.setenv("GLHAC_EDITION", "preassess")
    monkeypatch.setenv("GLHAC_RATE_LIMIT_PER_MIN", "0")
    monkeypatch.setenv("GLHAC_NOTIFY_WORKER", "0")
    monkeypatch.setattr(pe, "_notice_reaper_thread", SimpleNamespace(is_alive=lambda: True))
    monkeypatch.setattr(pe, "_deliver_intake_notice", lambda *a: None)
    monkeypatch.setattr(m, "_AUTOPARSE", True)
    monkeypatch.setattr(m, "_autoparse_q", DrainQueue())
    monkeypatch.setattr(m, "_autoparse_inflight", set())
    monkeypatch.setattr(m, "_verify_inflight", set())
    monkeypatch.setattr(m, "_autoparse_state", dict(queued=0, done=0, failed=0, running=None, dropped=0))
    monkeypatch.setattr(m, "verify_enqueue", lambda *a, **kw: False)
    monkeypatch.setattr(m, "_notify_package_gaps", lambda *a, **kw: None)
    monkeypatch.setattr(m.intake, "_ZIP_LOOKUP", False)
    monkeypatch.setattr(m.intake.ai_local, "provider", lambda: "none")
    monkeypatch.setattr(m.intake.ai_local, "llm_json", lambda *a, **kw: {})
    nib = str(uuid.uuid4().int)[:13]
    company = "RETURNING APPLICANT"
    fields = {"nib": nib, "company_name": company, "address": "Jl. Returning No. 10 Jakarta"}
    monkeypatch.setattr(m.intake, "classify", lambda *a, **kw: {
        "doc_type": "nib_business_license", "confidence": .97, "fields": dict(fields)})
    monkeypatch.setattr(m.intake, "parse_typed_text", lambda *a, **kw: {"fields": dict(fields)})
    with m.SessionLocal() as db:
        org = models.Org(org_id=uuid.uuid4().hex, name="My Company")
        other_org = models.Org(org_id=uuid.uuid4().hex, name="PRIVATE PREVIOUS OWNER")
        db.add_all([org, other_org]); db.flush()
        applicant = models.User(username="parse-" + uuid.uuid4().hex, role="applicant", org_id=org.org_id,
                                password_hash="unused")
        reviewer = models.User(username="review-" + uuid.uuid4().hex, role="auditor", org_id="org_demo",
                               password_hash="unused")
        case = models.CaseApplication(org_id=org.org_id, company_name="My Company", status="onboarding")
        other = models.CaseApplication(org_id=other_org.org_id, company_name=other_org.name, nib=nib)
        db.add_all([applicant, reviewer, case, other]); db.commit()
        monkeypatch.setenv("GLHAC_PE_REVIEWER", reviewer.username)
        result = SimpleNamespace(cid=case.case_id, other_id=other.case_id, org_id=org.org_id,
            other_name=other.company_name, company=company, fields=fields,
            applicant={"Authorization": "Bearer " + m.auth.make_token(applicant)},
            reviewer={"Authorization": "Bearer " + m.auth.make_token(reviewer)})
    result.client = TestClient(m.app)
    with fitz.open() as pdf:
        page = pdf.new_page()
        page.insert_text((40, 60), "NOMOR INDUK BERUSAHA (NIB)\nNama Perusahaan: " + company +
                         "\nNIB: " + nib + "\nAlamat: " + fields["address"])
        result.pdf = base64.b64encode(pdf.tobytes()).decode()
    yield result
    result.client.close()


def upload(case):
    response = case.client.post(f"/cases/{case.cid}/documents", headers=case.applicant,
                               json={"filename": "registration.pdf", "file_b64": case.pdf})
    assert response.status_code == 200, response.text
    assert response.json()["autoparse_queued"]
    return response.json()["document_id"]


def drain(worker=None):
    with pytest.raises(StopIteration):
        (worker or m._autoparse_worker)()
    assert m._autoparse_q.unfinished_tasks == 0
    assert not m._autoparse_inflight


def request_submission(case):
    result = case.client.post(f"/pe/cases/{case.cid}/submit", headers=case.applicant, json={})
    assert result.status_code == 200, result.text
    assert result.json()["draft_status"] == "analysis_pending"


@pytest.mark.parametrize("same_company", [False, True])
def test_nib_conflict_preserves_analysis_and_completes_draft(intake_case, same_company):
    case = intake_case
    if same_company:
        with m.SessionLocal() as db:
            db.get(models.CaseApplication, case.other_id).company_name = case.company
            db.commit()
        case.other_name = case.company
    did = upload(case)
    request_submission(case)
    drain()
    assert m._autoparse_state["done"] == 1 and m._autoparse_state["failed"] == 0
    with m.SessionLocal() as db:
        doc = db.get(models.DocumentAsset, did)
        current = db.get(models.CaseApplication, case.cid)
        assert doc.doc_type == "nib_business_license" and doc.confidence == .97
        assert doc.fields["nib"] == case.fields["nib"] and doc.text_full
        assert current.nib is None and current.company_name == "My Company" and not current.address
        assert db.get(models.Org, case.org_id).name == "My Company"
        assert not (current.profile_ext or {}).get("company_name_en")
        conflicts = doc.fields["_autofill"]["conflicts"]
        assert conflicts and not doc.fields["_autofill"]["applied"] and not doc.fields["_autofill"]["changes"]
        assert all(row["code"] == "NIB_ALREADY_USED" and row["used_by"] == case.other_name
                   and row["used_case_id"] == case.other_id for row in conflicts)
        assert not pe._busy([doc])
        assert pe._latest(db, case.cid, "pe.submit_completed")
        draft = pe._latest(db, case.cid, "pe.draft")
        ground = next(g for g in draft.payload["grounds"] if g["code"] == "OWNERSHIP_MISMATCH")
        assert "NIB_ALREADY_USED" in ground["text"] and case.other_id in ground["text"]
    public = case.client.get(f"/pe/cases/{case.cid}", headers=case.applicant).json()
    assert public["status"] == "in_review" and not public["analysis_pending"]
    assert public["documents"][0]["identity_message"] == "사업자번호 확인이 필요합니다"
    assert "draft" not in public and case.other_id not in json.dumps(public)
    staff = case.client.get(f"/pe/cases/{case.cid}", headers=case.reviewer).json()
    assert case.other_id in json.dumps(staff["draft"])
    shared = case.client.get(f"/cases/{case.cid}/documents", headers=case.applicant)
    assert shared.status_code == 200
    assert case.other_id not in shared.text and '"used_by"' not in shared.text
    if not same_company:
        assert case.other_name not in shared.text and case.other_name not in json.dumps(public)
    assert pe.resume_requested_submissions(case.cid) == 0


@pytest.mark.parametrize("who", ["applicant", "reviewer"])
def test_worker_exception_is_terminal_then_authorized_retry_recovers(intake_case, monkeypatch, who):
    case = intake_case
    did = upload(case)
    request_submission(case)
    real = m.intake.classify
    def fail(*args, **kwargs):
        raise RuntimeError("sensitive upstream details " + case.other_id)
    monkeypatch.setattr(m.intake, "classify", fail)
    drain()
    with m.SessionLocal() as db:
        doc = db.get(models.DocumentAsset, did)
        assert doc.confidence == 0 and doc.fields["_parse_error"] == "AUTOPARSE_FAILED"
        assert not pe._busy([doc])
        assert any(g["code"] == "PARSE_FAILED" for g in pe._latest(db, case.cid, "pe.draft").payload["grounds"])
        assert pe._latest(db, case.cid, "pe.submit_completed")
    assert m._autoparse_recover_pending() == 0
    public = case.client.get(f"/pe/cases/{case.cid}", headers=case.applicant)
    assert public.status_code == 200 and case.other_id not in public.text
    assert public.json()["documents"][0]["status_label"] == "분석 실패 — 담당자 확인"
    assert not public.json()["analysis_pending"]
    endpoint = f"/pe/cases/{case.cid}/documents/{did}/reprocess"
    monkeypatch.setattr(m.intake, "classify", real)
    assert case.client.post(endpoint, headers=getattr(case, who)).status_code == 200
    assert case.client.get(f"/pe/cases/{case.cid}", headers=case.reviewer).json()["analysis_pending"]
    drain()
    with m.SessionLocal() as db:
        doc = db.get(models.DocumentAsset, did)
        assert "_parse_error" not in doc.fields and doc.confidence == .97
        assert pe._document_data(doc, "ko")["status"] == "recognized"


@pytest.mark.parametrize("ref", ["1c99df6", "10b43a8", "origin/main", None], ids=["1c99df6", "10b43a8", "main-off", "feat-on"])
def test_reference_pipeline_preserves_each_edition(intake_case, monkeypatch, ref):
    case = intake_case
    monkeypatch.setenv("GLHAC_EDITION", "" if ref else "preassess")
    if not ref:
        from app.routers.preassess_edition import EditionMiddleware
        async def shared_handlers(self, scope, receive, send):
            return await self.app(scope, receive, send)
        monkeypatch.setattr(EditionMiddleware, "__call__", shared_handlers)
    with m.SessionLocal() as db:
        db.get(models.CaseApplication, case.cid).company_name = case.company
        db.get(models.Org, case.org_id).name = case.company
        db.commit()
    did = upload(case)
    worker = None
    if ref:
        # Execute the four exact historical pipeline functions against the same
        # isolated DB/parser fixture, without importing another FastAPI app or listeners.
        source = subprocess.check_output(["git", "show", ref + ":app/main.py"], text=True)
        names = {"_apply_owned_autofill", "_apply_agg_to_case", "_reprocess_doc", "_autoparse_worker"}
        nodes = [node for node in ast.parse(source).body if isinstance(node, ast.FunctionDef) and node.name in names]
        assert {node.name for node in nodes} == names
        namespace = dict(m.__dict__)
        exec(compile(ast.Module(body=nodes, type_ignores=[]), ref + ":app/main.py", "exec"), namespace)
        worker = namespace["_autoparse_worker"]
    drain(worker)
    with m.SessionLocal() as db:
        doc = db.get(models.DocumentAsset, did)
        assert db.get(models.CaseApplication, case.cid).nib is None
        if ref:
            assert doc.confidence is None and not doc.fields
            assert doc.doc_type == "other" and m._autoparse_state["failed"] == 1
        else:
            assert doc.confidence == .97 and doc.doc_type == "nib_business_license"
            assert any(row["code"] == "NIB_ALREADY_USED" for row in doc.fields["_autofill"]["conflicts"])
            assert m._autoparse_state["failed"] == 0
    if not ref:
        pending = case.client.get(f"/cases/{case.cid}/pending-extractions", headers=case.applicant)
        assert pending.status_code == 200 and case.other_id not in pending.text and case.other_name not in pending.text
        assert all(row["message"] == "사업자번호 확인이 필요합니다" for row in pending.json()["conflicts"])
        # Explicit writes still reject the duplicate. Automatic deferral must not
        # become a bypass for manual profile writes or candidate confirmation.
        manual = case.client.patch(f"/cases/{case.cid}/profile", headers=case.applicant,
                                   json={"nib": case.fields["nib"]})
        assert manual.status_code == 409 and manual.json()["detail"]["code"] == "NIB_ALREADY_USED"
        assert case.other_name not in manual.text and case.other_id not in manual.text
        with m.SessionLocal() as db:
            conflict = next(row for row in m._pending_autofill(db, case.cid) if row["field"] == "nib")
        confirmed = case.client.post(f"/cases/{case.cid}/pending-extractions/apply", headers=case.applicant,
            json={"autofill_choices": [{"conflict_id": conflict["conflict_id"], "value": conflict["proposed"]}]})
        assert confirmed.status_code == 409 and confirmed.json()["detail"]["code"] == "NIB_ALREADY_USED"
        assert case.other_name not in confirmed.text and case.other_id not in confirmed.text
        with m.SessionLocal() as db:
            assert db.get(models.CaseApplication, case.cid).nib is None


@pytest.mark.parametrize("key", ["_ocr_error", "_llm_error", "_parse_error", "_empty"])
def test_error_marker_without_confidence_is_not_pending(key):
    doc = SimpleNamespace(document_id="legacy-failure", filename="registration.pdf", file_hash=None,
                          doc_type="other", confidence=None, fields={key: "failed"})
    assert not pe._busy([doc])


def test_failure_marker_does_not_overwrite_a_completed_parse(intake_case):
    did = upload(intake_case)
    drain()
    with m.SessionLocal() as db:
        doc = db.get(models.DocumentAsset, did)
        before = dict(doc.fields)
        m._autoparse_mark_failed(db, did, intake_case.cid)
        db.refresh(doc)
        assert doc.confidence == .97 and doc.fields == before


def test_verification_completion_also_defers_nib_and_resumes_submission(intake_case, monkeypatch):
    case = intake_case
    monkeypatch.setattr(m, "_verify_q", DrainQueue())
    monkeypatch.setattr(m, "_verify_state", dict(queued=0, done=0, failed=0))
    def enqueue(did):
        m._verify_inflight.add(did)
        m._verify_q.put(did)
    monkeypatch.setattr(m, "verify_enqueue", enqueue)
    monkeypatch.setattr(m.intake, "verify_extraction", lambda *a, **kw: {
        "verdict": "ok", "doc_type_ok": True, "field_issues": []})
    did = upload(case)
    request_submission(case)
    drain()
    with m.SessionLocal() as db:
        assert pe._busy([db.get(models.DocumentAsset, did)])
        assert pe._latest(db, case.cid, "pe.draft") is None
    drain(m._verify_worker)
    with m.SessionLocal() as db:
        doc = db.get(models.DocumentAsset, did)
        assert doc.fields["_verify"]["verdict"] == "ok"
        assert not pe._busy([doc]) and pe._latest(db, case.cid, "pe.submit_completed")
        assert db.get(models.CaseApplication, case.cid).nib is None
        assert any(row["used_case_id"] == case.other_id for row in doc.fields["_autofill"]["conflicts"])
    assert m._verify_state["failed"] == 0 and m._verify_q.unfinished_tasks == 0


def test_identity_conflict_rolls_back_partial_autofill_only(intake_case, monkeypatch):
    case = intake_case
    with m.SessionLocal() as db:
        db.get(models.CaseApplication, case.other_id).nib = None
        db.commit()
        version = db.get(models.CaseApplication, case.cid).row_version
    original = m.write_case
    def failed_write(*args, **kwargs):
        result = original(*args, **kwargs)
        if kwargs["source"] == "owned_autofill":
            raise HTTPException(409, {"code": "IDENTITY_CHANGE_REQUIRES_RENEWAL"})
        return result
    monkeypatch.setattr(m, "write_case", failed_write)
    did = upload(case)
    drain()
    with m.SessionLocal() as db:
        doc = db.get(models.DocumentAsset, did)
        current = db.get(models.CaseApplication, case.cid)
        assert current.nib is None and current.company_name == "My Company" and current.row_version == version
        assert db.get(models.Org, case.org_id).name == "My Company"
        assert doc.confidence == .97 and doc.fields["nib"] == case.fields["nib"]
        assert all(row["code"] == "IDENTITY_CHANGE_REQUIRES_RENEWAL" for row in doc.fields["_autofill"]["conflicts"])


def test_unrelated_conflict_is_a_parse_failure_not_an_ownership_deferral(intake_case, monkeypatch):
    original = m.write_case
    def failed_write(*args, **kwargs):
        if kwargs["source"] == "owned_autofill":
            raise HTTPException(409, {"code": "CONCURRENT_CHANGE_RETRY"})
        return original(*args, **kwargs)
    monkeypatch.setattr(m, "write_case", failed_write)
    did = upload(intake_case)
    drain()
    with m.SessionLocal() as db:
        doc = db.get(models.DocumentAsset, did)
        assert doc.confidence == 0 and doc.fields["_parse_error"] == "AUTOPARSE_FAILED"
        assert not doc.fields.get("_autofill")
