"""Edition opt-in, private drafts, reuse, ABAC, single-review publication and PDF regression."""
import base64
import copy
import json
import uuid
import zipfile
from io import BytesIO
from pathlib import Path

import fitz
import pytest
from fastapi.testclient import TestClient

from app import main as m, models
from app.db import SessionLocal
from app.routers import preassess_edition as pe


@pytest.fixture
def actors(monkeypatch):
    suffix = uuid.uuid4().hex[:10]
    users = {}
    with SessionLocal() as db:
        for key, role, org in (("applicant", "applicant", "company"), ("other", "applicant", "other"),
                               ("reviewer", "auditor", "staff"), ("auditor", "auditor", "staff"),
                               ("co", "auditor", "staff"), ("admin", "admin", "staff"),
                               ("consultant", "consultant", "staff")):
            u = models.User(username="pe-" + key + "-" + suffix, role=role, org_id=org + suffix,
                            password_hash=m.auth.hash_pw("test-pass-123"))
            db.add(u); db.flush()
            users[key] = {"uid": u.user_id, "role": role, "username": u.username, "org_id": u.org_id,
                          "headers": {"Authorization": "Bearer " + m.auth.make_token(u)}}
        for org in {u["org_id"] for u in users.values()}:
            db.add(models.Org(org_id=org, name="PE Company"))
        db.commit()
    monkeypatch.setenv("GLHAC_EDITION", "preassess")
    monkeypatch.setenv("GLHAC_PE_REVIEWER", users["reviewer"]["username"])
    monkeypatch.setenv("GLHAC_RATE_LIMIT_PER_MIN", "0")
    monkeypatch.delenv("GLHAC_TWO_PERSON", raising=False)
    monkeypatch.setattr(m, "autoparse_enqueue", lambda *a, **kw: False)
    monkeypatch.setattr(m, "verify_enqueue", lambda *a, **kw: False)
    return users


@pytest.fixture
def client(actors):
    with TestClient(m.app) as client:
        yield client


def create(client, actors, who="applicant"):
    r = client.post("/pe/cases", headers=actors[who]["headers"], json={"company_name": "PE Co <script>"})
    assert r.status_code == 200, r.text
    return r.json()["case_id"]


def documents(cid, *, pending=False, suspect=False):
    with SessionLocal() as db:
        doc = models.DocumentAsset(case_id=cid, filename="공정도 <img>.pdf", doc_type="process_flow",
            fields={"process_steps": ["입고", "배합", "포장"]}, confidence=None if pending else .99,
            text_full="Manufacturing process flow: receiving blending packing", text_excerpt="Process flow")
        db.add(doc)
        if suspect:
            db.add(models.DocumentAsset(case_id=cid, filename="materials.pdf", doc_type="material_list",
                confidence=.99, text_full="Material name: Korea", fields={"material_names": ["Korea"],
                    "_sources": {"material_names": "llm"},
                    "_material_pending": [{"value": "Korea", "suspect": "country"}]}))
        db.add(models.Material(case_id=cid, name="Water", source="mineral", source_known=True,
                               screen_result="PASS", screen_status="halal"))
        db.commit()
        return doc.document_id


def submit(client, actors, cid):
    return client.post(f"/pe/cases/{cid}/submit", headers=actors["applicant"]["headers"], json={})


def finalize_body(verdict="ready", **extra):
    return {"verdict": verdict, "sections": {key: {"ok": True, "note": "Checked"} for key in m.PREASSESS_SECTIONS},
            "note": "", **extra}


def events(cid, action):
    with SessionLocal() as db:
        return [copy.deepcopy(e.payload) for e in db.query(models.WorkflowEvent)
                .filter_by(case_id=cid, action=action).order_by(models.WorkflowEvent.created_at).all()]


@pytest.mark.parametrize("edition", [None, "", "other", "PREASSESS"])
def test_disabled_preserves_legacy_and_hides_edition(client, actors, monkeypatch, edition):
    if edition is None: monkeypatch.delenv("GLHAC_EDITION", raising=False)
    else: monkeypatch.setenv("GLHAC_EDITION", edition)
    for path in ("/pe", "/pe/config", "/pe/cases", "/pre/", "/pre/app.js"):
        assert client.get(path).status_code == 404
    assert client.get("/health").status_code == 200
    assert client.get("/ui/", follow_redirects=False).status_code == 200
    assert client.get("/cases", headers=actors["applicant"]["headers"]).status_code == 200
    assert client.post("/cases", headers=actors["applicant"]["headers"], json={}).status_code == 200
    # Added routes and models do not change the existing OpenAPI contract.
    assert not any(path == "/pe" or path.startswith("/pe/") for path in m.app.openapi()["paths"])


@pytest.mark.parametrize("path", ["/cases", "/docs", "/openapi.json", "/contracts", "/invoices", "/billing",
    "/mock-audit/queue", "/audit/queue", "/fatwa/dashboard", "/certificates", "/sihalal/lookup",
    "/auth/staff-signup", "/auth/consultants/search", "/auth/handoff/issue", "/auth/demo-accounts",
    "/approvals", "/consultations", "/me/v4-nav", "/cases/abc/documents/reprocess-pending",
    "/cases/abc/preassess/review", "/cases/abc/intake-view", "/cases/abc/transition"])
def test_whitelist_blocks_unrelated_paths(client, actors, path):
    for method in ("GET", "POST"):
        response = client.request(method, path, headers=actors["admin"]["headers"])
        assert response.status_code == 404, (path, response.text)
        assert response.json() == {"code": "NOT_IN_EDITION"}


def test_config_static_auth_personal_and_redirects(client, actors, monkeypatch):
    cfg = client.get("/pe/config").json()
    assert cfg.pop("timezone") == "Asia/Seoul"
    assert cfg.pop("doc_types") == {lang: m._intake_doc_names(lang) for lang in ("ko", "en", "id")}
    assert cfg == {"edition": "preassess", "org_name": "Halal Pre-Assessment", "logo_url": None,
                   "default_lang": "ko", "reviewer_configured": True}
    monkeypatch.setenv("GLHAC_PE_ORG_NAME", "Agency")
    monkeypatch.setenv("GLHAC_PE_DEFAULT_LANG", "id")
    assert client.get("/pe/config").json()["default_lang"] == "id"
    for path in ("/", "/ui/", "/ui/v4/index.html"):
        assert client.get(path, follow_redirects=False).headers["location"] == "/pre/"
    for path in ("/pre/", "/pre/app.js", "/pre/i18n.json", "/health", "/auth/me", "/notifications", "/me/profile"):
        assert client.get(path, headers=actors["applicant"]["headers"]).status_code == 200, path


@pytest.mark.parametrize("invalid", ["", "missing-account", "consultant", "applicant"])
def test_reviewer_configuration_failure_is_explicit(client, actors, monkeypatch, invalid, caplog):
    monkeypatch.setenv("GLHAC_PE_REVIEWER", actors[invalid]["username"] if invalid in actors else invalid)
    assert client.get("/pe/config").json()["reviewer_configured"] is False
    pe.startup_warning()
    assert "PE_REVIEWER_NOT_CONFIGURED" in caplog.text
    assert "existing auditor or admin" in caplog.text
    cid = create(client, actors); documents(cid)
    r = submit(client, actors, cid)
    assert r.status_code == 503 and r.json() == {"code": "PE_REVIEWER_NOT_CONFIGURED"}
    assert not events(cid, "ops.auditor_assigned") and not events(cid, "pe.draft")


@pytest.mark.parametrize("reviewer_key", ["reviewer", "admin"])
def test_suspended_reviewer_is_not_configured_and_submit_returns_503(client, actors, monkeypatch, caplog, reviewer_key):
    reviewer = actors[reviewer_key]
    monkeypatch.setenv("GLHAC_PE_REVIEWER", reviewer["username"])
    with SessionLocal() as db:
        assert pe._reviewer(db).user_id == reviewer["uid"]
        db.add(models.WorkflowEvent(case_id="users:" + reviewer["uid"], action="user.status",
                                    payload={"status": "suspended"}))
        db.commit()
        assert pe._reviewer(db) is None
    assert client.get("/pe/config").json()["reviewer_configured"] is False
    pe.startup_warning()
    assert "PE_REVIEWER_NOT_CONFIGURED" in caplog.text
    cid = create(client, actors); documents(cid)
    response = submit(client, actors, cid)
    assert response.status_code == 503 and response.json() == {"code": "PE_REVIEWER_NOT_CONFIGURED"}
    assert not events(cid, "ops.auditor_assigned") and not events(cid, "pe.draft")


@pytest.mark.parametrize("reviewer_key", ["reviewer", "admin"])
def test_configured_reviewer_assignment_notifications_and_publication(client, actors, monkeypatch, caplog, reviewer_key):
    reviewer = actors[reviewer_key]
    monkeypatch.setenv("GLHAC_PE_REVIEWER", reviewer["username"])
    assert client.get("/pe/config").json()["reviewer_configured"] is True
    pe.startup_warning()
    assert "PE_REVIEWER_NOT_CONFIGURED" not in caplog.text
    with SessionLocal() as db:
        peer = models.User(username=reviewer["username"] + "-peer", role=reviewer["role"],
                          org_id=reviewer["org_id"], password_hash=m.auth.hash_pw("test-pass-123"))
        db.add(peer); db.commit()
        peer_headers = {"Authorization": "Bearer " + m.auth.make_token(peer)}
    cid = create(client, actors); documents(cid)
    unread_before = client.get("/notifications/unread-count", headers=reviewer["headers"]).json()["count"]
    for _ in range(2):
        response = submit(client, actors, cid)
        assert response.status_code == 200, response.text
        assert response.json()["reviewer"] == reviewer["username"]
    assert events(cid, "ops.auditor_assigned") == [{"auditor_id": reviewer["uid"],
                                                  "auditor_name": reviewer["username"]}]
    with SessionLocal() as db:
        notices = db.query(models.Notification).filter_by(case_id=cid, event_type="pe.draft").all()
        assert len(notices) == 2
        assert all(n.role == reviewer["role"] and n.payload == {"recipient_user_id": reviewer["uid"]}
                   for n in notices)
        notice_ids = {n.notification_id for n in notices}
    # The edition's Notifications button calls this personal endpoint.
    response = client.get("/notifications?lang=ko", headers=reviewer["headers"])
    assert response.status_code == 200
    received = [n for n in response.json() if n["case_id"] == cid and n["event_type"] == "pe.draft"]
    assert {n["id"] for n in received} == notice_ids
    assert all(n["title"] == "Pre-assessment review requested" and not n["read"] for n in received)
    assert client.get("/notifications/unread-count", headers=reviewer["headers"]).json()["count"] == unread_before + 2
    for headers in (peer_headers, actors["auditor"]["headers"], actors["applicant"]["headers"]):
        response = client.get("/notifications?lang=ko", headers=headers)
        assert response.status_code == 200
        assert not any(n["id"] in notice_ids for n in response.json())
    assert cid in [c["case_id"] for c in client.get("/pe/cases", headers=reviewer["headers"]).json()["items"]]
    detail = client.get(f"/pe/cases/{cid}", headers=reviewer["headers"]).json()
    assert detail["can_finalize"] and detail["draft"]["reviewer"] == reviewer["username"]
    assert client.get(f"/pe/cases/{cid}", headers=actors["applicant"]["headers"]).json()["result"] is None
    response = client.post(f"/pe/cases/{cid}/finalize", headers=reviewer["headers"], json=finalize_body())
    assert response.status_code == 200, response.text
    detail = client.get(f"/pe/cases/{cid}", headers=actors["applicant"]["headers"]).json()
    assert detail["status"] == "ready" and detail["result"]["finalized_by"] == reviewer["username"]
    assert len(events(cid, "pe.finalized")) == len(events(cid, "preassess.review")) == 1
    response = client.get(f"/pe/cases/{cid}/report.pdf", headers=actors["applicant"]["headers"])
    assert response.status_code == 200 and response.headers["content-type"] == "application/pdf"
    with fitz.open(stream=response.content, filetype="pdf") as pdf:
        text = "".join(page.get_text() for page in pdf)
        assert reviewer["username"] in text and "DRAFT" not in text


def test_submit_guards_then_idempotent_assignment_and_new_drafts(client, actors, monkeypatch):
    cid = create(client, actors)
    assert submit(client, actors, cid).json()["detail"]["code"] == "NO_DOCUMENTS"
    did = documents(cid, pending=True)
    r = submit(client, actors, cid)
    assert r.status_code == 409 and r.json()["detail"]["code"] == "ANALYSIS_IN_PROGRESS"
    with SessionLocal() as db:
        db.get(models.DocumentAsset, did).confidence = .99; db.commit()
    monkeypatch.setattr(m, "_verify_inflight", {did})
    assert submit(client, actors, cid).status_code == 409
    monkeypatch.setattr(m, "_verify_inflight", set())
    assert submit(client, actors, cid).json() == {"ok": True, "case_id": cid,
        "reviewer": actors["reviewer"]["username"], "draft_status": "draft"}
    assert submit(client, actors, cid).status_code == 200
    assert events(cid, "ops.auditor_assigned") == [{"auditor_id": actors["reviewer"]["uid"],
                                                  "auditor_name": actors["reviewer"]["username"]}]
    drafts = events(cid, "pe.draft")
    assert len(drafts) == 2 and drafts[0] == drafts[1]
    assert set(drafts[0]["sections"]) == set(m.PREASSESS_SECTIONS)
    assert drafts[0]["recommendation"] == "supplement"
    assert drafts[0]["sections"]["documents"]["ok"] is False  # No business registration yet.
    with SessionLocal() as db:
        assert db.query(models.CaseAuditor).filter_by(case_id=cid).count() == 0
        notices = db.query(models.Notification).filter_by(case_id=cid, event_type="pe.draft").all()
        assert len(notices) == 2 and all(n.payload["recipient_user_id"] == actors["reviewer"]["uid"] for n in notices)


def test_create_calls_existing_function_and_ignores_foreign_org(client, actors, monkeypatch):
    called = []; original = m.create_case
    def track(body, user, db):
        called.append(True); return original(body, user, db)
    monkeypatch.setattr(m, "create_case", track)
    response = client.post("/pe/cases", headers=actors["applicant"]["headers"], json={"org_id": actors["other"]["org_id"]})
    assert response.status_code == 200 and called == [True]
    with SessionLocal() as db:
        assert db.get(models.CaseApplication, response.json()["case_id"]).org_id == actors["applicant"]["org_id"]


@pytest.mark.parametrize("reviewer_key", ["reviewer", "admin"])
def test_concurrent_submit_assigns_once(client, actors, monkeypatch, reviewer_key):
    from concurrent.futures import ThreadPoolExecutor
    reviewer = actors[reviewer_key]
    monkeypatch.setenv("GLHAC_PE_REVIEWER", reviewer["username"])
    cid = create(client, actors); documents(cid)
    with ThreadPoolExecutor(max_workers=2) as pool:
        responses = list(pool.map(lambda _: submit(client, actors, cid), range(2)))
    assert all(r.status_code == 200 for r in responses), [r.text for r in responses]
    assert events(cid, "ops.auditor_assigned") == [{"auditor_id": reviewer["uid"],
                                                  "auditor_name": reviewer["username"]}]
    assert len(events(cid, "pe.draft")) == 2


def test_private_drafts_lists_current_assignment_and_file_abac(client, actors):
    cid = create(client, actors); did = documents(cid); assert submit(client, actors, cid).status_code == 200
    for path in ("/pe/cases", f"/pe/cases/{cid}"):
        data = client.get(path, headers=actors["applicant"]["headers"]).json()
        assert '"draft"' not in json.dumps(data) and '"recommendation"' not in json.dumps(data)
    d = client.get(f"/pe/cases/{cid}", headers=actors["applicant"]["headers"]).json()
    assert d["status"] == "in_review" and d["result"] is None
    assert client.get(f"/pe/cases/{cid}", headers=actors["reviewer"]["headers"]).json()["draft"]
    assert cid in [c["case_id"] for c in client.get("/pe/cases", headers=actors["reviewer"]["headers"]).json()["items"]]
    for who in ("other", "auditor", "consultant"):
        for path in (f"/pe/cases/{cid}", f"/cases/{cid}/documents", f"/documents/{did}/file", f"/pe/cases/{cid}/report.pdf"):
            assert client.get(path, headers=actors[who]["headers"]).status_code == 403, path
        assert client.post(f"/pe/cases/{cid}/finalize", headers=actors[who]["headers"], json=finalize_body()).status_code == 403
    with SessionLocal() as db:
        c = db.get(models.CaseApplication, cid)
        m.sm.record_event(db, c, c.status, c.status, "ops.auditor_assigned", "admin", actors["admin"]["uid"],
                          {"auditor_id": actors["auditor"]["uid"], "auditor_name": actors["auditor"]["username"]}); db.commit()
    assert client.get(f"/cases/{cid}/documents", headers=actors["reviewer"]["headers"]).status_code == 403


def test_finalize_validation_and_supplement_resubmit(client, actors):
    cid = create(client, actors); documents(cid); submit(client, actors, cid)
    path = f"/pe/cases/{cid}/finalize"; headers = actors["reviewer"]["headers"]
    for body, code in ((finalize_body("reject"), "REASON_REQUIRED"),
                       (finalize_body("supplement"), "ITEMS_REQUIRED"),
                       (finalize_body("other"), "INVALID_VERDICT")):
        r = client.post(path, headers=headers, json=body)
        assert r.status_code == 422 and r.json()["detail"]["code"] == code, r.text
    r = client.post(path, headers=headers, json=finalize_body("supplement", note="More evidence", doc_request_items=[
        {"doc_type": "material_list", "note": "Origin declaration"}]))
    assert r.status_code == 200, r.text
    assert len(events(cid, "preassess.doc_request")) == 1
    detail = client.get(f"/pe/cases/{cid}", headers=actors["applicant"]["headers"]).json()
    assert detail["status"] == "supplement" and detail["result"]["finalized_by"] == actors["reviewer"]["username"]
    assert len(detail["doc_request_history"]) == 1
    assert submit(client, actors, cid).status_code == 200
    after = client.get(f"/pe/cases/{cid}", headers=actors["applicant"]["headers"]).json()
    assert after["status"] == "in_review" and after["result"] is None and "draft" not in after
    assert len(events(cid, "pe.draft")) == 2 and len(events(cid, "ops.auditor_assigned")) == 1
    assert client.get(f"/pe/cases/{cid}/report.pdf", headers=actors["applicant"]["headers"]).status_code == 409


def test_pdf_draft_watermark_final_labels_and_logo(client, actors, monkeypatch):
    cid = create(client, actors); documents(cid); submit(client, actors, cid)
    path = f"/pe/cases/{cid}/report.pdf"
    assert client.get(path, headers=actors["applicant"]["headers"]).status_code == 409
    r = client.get(path, headers=actors["reviewer"]["headers"])
    assert r.status_code == 200 and r.content.startswith(b"%PDF"), r.text[:100]
    with fitz.open(stream=r.content, filetype="pdf") as pdf:
        assert all("DRAFT" in page.get_text() for page in pdf)
    monkeypatch.setenv("GLHAC_PE_ORG_NAME", "기관 Agency £ € ₩ Rp")
    # One pixel PNG, served through the same decoder for the UI and PDF.
    pix = fitz.Pixmap(fitz.csRGB, fitz.IRect(0, 0, 30, 10), False); pix.clear_with(150)
    monkeypatch.setenv("GLHAC_PE_LOGO_URL", "data:image/png;base64," + base64.b64encode(pix.tobytes("png")).decode())
    assert client.get("/pe/logo").headers["content-type"] == "image/png"
    result = client.post(f"/pe/cases/{cid}/finalize", headers=actors["reviewer"]["headers"], json=finalize_body("reject", note="원재료 사유"))
    assert result.status_code == 200, result.text
    for lang in ("ko", "en", "id"):
        response = client.get(path + "?lang=" + lang, headers=actors["applicant"]["headers"])
        assert response.status_code == 200 and response.headers["content-type"] == "application/pdf"
        with fitz.open(stream=response.content, filetype="pdf") as pdf:
            text = "".join(page.get_text() for page in pdf)
            assert "DRAFT" not in text and "원재료 사유" in text and "기관" in text
            assert actors["reviewer"]["username"] in text
            assert any(page.get_images() for page in pdf)


@pytest.mark.parametrize("strict", [False, True])
@pytest.mark.parametrize("has_co", [False, True])
@pytest.mark.parametrize("who", ["reviewer", "admin"])
@pytest.mark.parametrize("verdict", ["ready", "reject", "supplement"])
def test_single_finalize_publishes_immediately_with_two_person_settings(client, actors, monkeypatch, strict, has_co, who, verdict):
    cid = create(client, actors); documents(cid); submit(client, actors, cid)
    if strict: monkeypatch.setenv("GLHAC_TWO_PERSON", "strict")
    if has_co:
        with SessionLocal() as db:
            db.add(models.CaseAuditor(case_id=cid, user_id=actors["co"]["uid"], role="co")); db.commit()
    def forbidden_gate(*args, **kwargs):
        pytest.fail("Edition finalize must never call the two-person gate")
    monkeypatch.setattr(m, "_two_person_gate", forbidden_gate)
    response = client.post(f"/pe/cases/{cid}/finalize", headers=actors[who]["headers"],
        json=finalize_body(verdict, note="Reviewed", doc_request_items=[{"doc_type": "material_list"}]))
    assert response.status_code == 200 and not response.json().get("pending"), response.text
    detail = client.get(f"/pe/cases/{cid}", headers=actors["applicant"]["headers"]).json()
    assert detail["status"] == verdict and detail["result"]["finalized_by"] == actors[who]["username"]
    assert "approval_pending" not in detail
    assert len(events(cid, "pe.finalized")) == len(events(cid, "preassess.review")) == 1
    assert len(events(cid, "preassess.doc_request")) == (1 if verdict == "supplement" else 0)
    assert client.get(f"/pe/cases/{cid}/report.pdf", headers=actors["applicant"]["headers"]).status_code == 200
    with SessionLocal() as db:
        assert db.query(models.ApprovalRequest).filter_by(case_id=cid).count() == 0


@pytest.mark.parametrize("has_co", [False, True])
def test_general_review_still_requires_two_person_confirmation(client, actors, monkeypatch, has_co):
    cid = create(client, actors); documents(cid); submit(client, actors, cid)
    monkeypatch.delenv("GLHAC_EDITION")
    monkeypatch.setenv("GLHAC_TWO_PERSON", "strict")
    if has_co:
        with SessionLocal() as db:
            db.add(models.CaseAuditor(case_id=cid, user_id=actors["co"]["uid"], role="co")); db.commit()
    response = client.post(f"/cases/{cid}/preassess/review", headers=actors["reviewer"]["headers"], json=finalize_body())
    if not has_co:
        assert response.status_code == 409 and response.json()["detail"]["code"] == "CO_AUDITOR_REQUIRED"
    else:
        assert response.status_code == 200 and response.json()["pending"] is True, response.text
        assert not events(cid, "preassess.review")
        aid = response.json()["approval_id"]
        approved = client.post(f"/approvals/{aid}/approve", headers=actors["co"]["headers"], json={})
        assert approved.status_code == 200, approved.text
        assert len(events(cid, "preassess.review")) == 1
    assert not events(cid, "pe.finalized")


@pytest.mark.parametrize("who", ["applicant", "reviewer", "co", "admin"])
def test_edition_approval_routes_are_removed(client, actors, who):
    for method, path in (("GET", "/pe/approvals"), ("POST", "/pe/approvals/id/approve"),
                         ("POST", "/pe/approvals/id/reject")):
        assert client.request(method, path, headers=actors[who]["headers"], json={}).status_code == 404


def test_suspect_candidates_are_retained_without_mutating_sources(client, actors):
    cid = create(client, actors); documents(cid, suspect=True)
    with SessionLocal() as db:
        before = {d.document_id: copy.deepcopy(d.fields) for d in db.query(models.DocumentAsset).filter_by(case_id=cid)}
    assert submit(client, actors, cid).status_code == 200
    draft = events(cid, "pe.draft")[0]
    candidates = draft["sections"]["materials"]["suspect_candidates"]
    assert any(c["value"] == "Korea" and c["label"] == "확인 필요" and c["suspect"] == "country" for c in candidates)
    assert draft["recommendation"] == "supplement"
    with SessionLocal() as db:
        assert before == {d.document_id: d.fields for d in db.query(models.DocumentAsset).filter_by(case_id=cid)}


def test_co_assignment_does_not_grant_edition_access(client, actors):
    cid = create(client, actors); did = documents(cid); submit(client, actors, cid)
    with SessionLocal() as db:
        db.add(models.CaseAuditor(case_id=cid, user_id=actors["co"]["uid"], role="co")); db.commit()
    assert client.get("/pe/cases", headers=actors["co"]["headers"]).json()["items"] == []
    for path in (f"/pe/cases/{cid}", f"/cases/{cid}/documents", f"/documents/{did}/file", f"/pe/cases/{cid}/report.pdf"):
        assert client.get(path, headers=actors["co"]["headers"]).status_code == 403
    assert client.post(f"/pe/cases/{cid}/finalize", headers=actors["co"]["headers"], json=finalize_body()).status_code == 403


def test_upload_endpoint_is_reused_and_finalize_rejects_stale_document(client, actors):
    cid = create(client, actors); documents(cid); submit(client, actors, cid)
    with fitz.open() as pdf:
        pdf.new_page().insert_text((50, 50), "Additional evidence")
        b64 = base64.b64encode(pdf.tobytes()).decode()
    r = client.post(f"/cases/{cid}/documents", headers=actors["applicant"]["headers"],
                    json={"filename": "extra.pdf", "file_b64": b64})
    assert r.status_code == 200 and r.json()["document_id"], r.text
    assert client.get(f"/documents/{r.json()['document_id']}/file", headers=actors["applicant"]["headers"]).content.startswith(b"%PDF")
    r = client.post(f"/pe/cases/{cid}/finalize", headers=actors["reviewer"]["headers"], json=finalize_body())
    assert r.status_code == 409 and r.json()["detail"]["code"] == "DRAFT_OUTDATED"


@pytest.mark.parametrize("extras", [{}, {
    "company_name": "Ignored Company", "company_name_en": "Ignored", "nib": "9120001234567",
    "address": "Ignored address", "contacts": {"pic": {"name": "Ignored contact"}},
    "sectors": ["warehouse"], "role": "admin", "requested_role": "auditor",
    "consultant_id": "missing-consultant", "invite_code": "IGNORED",
    "biz_doc_filename": "registration.pdf", "biz_doc_b64": "not even base64",
    "extraction_receipt": "untrusted"}, {
    "company_name": [], "nib": {}, "contacts": "invalid", "consultant_id": [],
    "invite_code": {}, "biz_doc_b64": {"invalid": True}}])
def test_company_signup_only_and_login(client, actors, monkeypatch, extras):
    def unexpected(*args, **kwargs):
        pytest.fail("Edition signup must not process attachments or referrals")
    monkeypatch.setattr(m, "_save_signup_document", unexpected)
    monkeypatch.setattr(m, "_signup_consultant", unexpected)
    body = {"username": "pe-signup-" + uuid.uuid4().hex[:8], "password": "password-123",
            "company_email": "office@example.com", "email_consent": True}
    r = client.post("/auth/register", json={**body, **extras})
    assert r.status_code == 200 and r.json()["role"] == "applicant", r.text
    assert r.json()["referral"] is None
    assert client.post("/auth/login", json={"username": body["username"], "password": body["password"]}).status_code == 200
    with SessionLocal() as db:
        user = db.query(models.User).filter_by(username=body["username"]).one()
        org = db.get(models.Org, user.org_id)
        assert org.name == "My Company" and org.address is None and org.consultant_id is None
        assert set(org.profile_ext) == {"company_email", "email_consent"}
        assert org.profile_ext["company_email"] == body["company_email"]
        assert org.profile_ext["email_consent"]["agreed"] is True
        assert db.query(models.CaseApplication).filter_by(org_id=user.org_id).count() == 0
        assert db.query(models.DocumentAsset).filter_by(uploaded_by=user.user_id).count() == 0
    headers = {"Authorization": "Bearer " + r.json()["token"]}
    case = client.post("/pe/cases", headers=headers, json={})
    assert case.status_code == 200, case.text
    assert case.json()["company_name_pending"] is True and case.json()["company_name"] is None


@pytest.mark.parametrize("change", [{"password": "short"}, {"company_email": "invalid"},
                                    {"email_consent": False}])
def test_simple_signup_keeps_required_validation(client, change):
    response = client.post("/auth/register", json={"username": "pe-invalid-" + uuid.uuid4().hex[:8],
        "password": "password-123", "company_email": "office@example.com", "email_consent": True, **change})
    assert response.status_code == 422


@pytest.mark.parametrize("edition", [None, "", "other", "PREASSESS"])
def test_disabled_registration_keeps_company_profile_and_initial_case(client, monkeypatch, edition):
    if edition is None: monkeypatch.delenv("GLHAC_EDITION", raising=False)
    else: monkeypatch.setenv("GLHAC_EDITION", edition)
    body = {"username": "legacy-" + uuid.uuid4().hex[:8], "password": "password-123",
            "company_email": "legacy@example.com", "email_consent": True, "company_name": "Legacy Company",
            "address": "Original address", "contacts": {"pic": {"name": "Original contact"}},
            "sectors": ["warehouse"], "invite_code": "UNKNOWN"}
    response = client.post("/auth/register", json=body)
    assert response.status_code == 200, response.text
    assert response.json()["referral"] == {"invite_error": "NOT_FOUND"}
    with SessionLocal() as db:
        org = db.get(models.Org, response.json()["org_id"])
        case = db.query(models.CaseApplication).filter_by(org_id=org.org_id).one()
        assert org.name == case.company_name == body["company_name"]
        assert org.address == case.address == body["address"]
        assert case.profile_ext["pic_name"] == "Original contact"
        assert case.scheme == "logistics" and case.profile_ext["sector"] == "warehouse"


def test_frontend_node_suite():
    import subprocess
    result = subprocess.run(["node", "--test", "tests/preassess_edition.test.cjs"],
                            cwd=Path(__file__).resolve().parents[1], capture_output=True, text=True)
    assert result.returncode == 0, result.stdout + result.stderr


@pytest.fixture
def registration_extract(monkeypatch):
    fields = {"company_name": "PT FIRST HALAL FOODS", "nib": str(uuid.uuid4().int)[:13],
              "address": "Jl. Sudirman No. 24, Jakarta Selatan"}
    state = {"doc_type": "nib_business_license", "fields": fields, "confidence": .99}
    monkeypatch.setattr(m.intake, "_ZIP_LOOKUP", False)
    monkeypatch.setattr(m.intake, "classify", lambda *a, **kw: copy.deepcopy(state))
    monkeypatch.setattr(m.intake, "parse_typed_text", lambda *a, **kw: copy.deepcopy(state))
    monkeypatch.setattr(m.intake.ai_local, "llm_json", lambda *a, **kw: None)
    text = ("NOMOR INDUK BERUSAHA (NIB)\nNama Perusahaan: " + fields["company_name"] +
            "\nNIB: " + fields["nib"] + "\nAlamat: " + fields["address"])
    with fitz.open() as pdf:
        pdf.new_page().insert_text((50, 60), text, fontsize=10)
        raw = pdf.tobytes()
    return state, raw


def upload_and_parse(client, actors, cid, raw, *, route="single", filename="registration.pdf"):
    headers = actors["applicant"]["headers"]
    if route == "zip":
        archive = BytesIO()
        with zipfile.ZipFile(archive, "w") as zipped:
            zipped.writestr(filename, raw)
        response = client.post(f"/cases/{cid}/intake-zip-stream", headers=headers,
            json={"zip_b64": base64.b64encode(archive.getvalue()).decode()})
        assert response.status_code == 200, response.text
        stream = [json.loads(line[6:]) for line in response.text.splitlines() if line.startswith("data: ")]
        assert any(item["type"] == "result" for item in stream), response.text
        assert not any(item["type"] == "error" for item in stream), response.text
        with SessionLocal() as db:
            return db.query(models.DocumentAsset).filter_by(case_id=cid, filename=filename).one().document_id
    response = client.post(f"/cases/{cid}/documents", headers=headers,
        json={"filename": filename, "file_b64": base64.b64encode(raw).decode()})
    assert response.status_code == 200, response.text
    did = response.json()["document_id"]
    # Exercise the real background-worker path synchronously, with only extraction mocked.
    with SessionLocal() as db:
        m._reprocess_doc(db, db.get(models.DocumentAsset, did), db.get(models.CaseApplication, cid))
    return did


@pytest.mark.parametrize("route", ["single", "zip"])
@pytest.mark.parametrize("name", [None, "", "My Company"])
def test_registration_upload_fills_only_pending_case_and_org_names(client, actors, registration_extract, route, name):
    state, raw = registration_extract
    with SessionLocal() as db:
        db.get(models.Org, actors["applicant"]["org_id"]).name = "My Company"; db.commit()
    response = client.post("/pe/cases", headers=actors["applicant"]["headers"], json={})
    assert response.status_code == 200, response.text
    cid = response.json()["case_id"]
    with SessionLocal() as db:
        db.get(models.CaseApplication, cid).company_name = name; db.commit()
    did = upload_and_parse(client, actors, cid, raw, route=route)
    with SessionLocal() as db:
        case = db.get(models.CaseApplication, cid)
        assert case.company_name == db.get(models.Org, case.org_id).name == state["fields"]["company_name"]
        assert case.nib == state["fields"]["nib"]
        change = db.get(models.DocumentAsset, did).fields["_autofill"]["changes"]["company_name"]
        assert change["before"] == name and change["pe_org_name_before"] == "My Company"
    detail = client.get(f"/pe/cases/{cid}", headers=actors["applicant"]["headers"]).json()
    assert detail["company_name_pending"] is False
    assert detail["documents"][0]["doc_type"] == "nib_business_license"
    assert detail["documents"][0]["recognized"] is True


@pytest.mark.parametrize("route", ["single", "zip"])
@pytest.mark.parametrize("name", ["Established Foods", "Demo Foods", "Test Kitchen"])
def test_registration_never_overwrites_real_names_even_with_matching_number(client, actors, registration_extract, route, name):
    state, raw = registration_extract
    cid = create(client, actors)
    with SessionLocal() as db:
        case = db.get(models.CaseApplication, cid)
        case.company_name, case.nib = name, state["fields"]["nib"]
        db.get(models.Org, case.org_id).name = name; db.commit()
    did = upload_and_parse(client, actors, cid, raw, route=route)
    with SessionLocal() as db:
        case = db.get(models.CaseApplication, cid)
        assert case.company_name == db.get(models.Org, case.org_id).name == name
        conflicts = db.get(models.DocumentAsset, did).fields["_autofill"]["conflicts"]
        assert any(x["field"] == "company_name" and x["reason"] == "value_conflict" for x in conflicts)


@pytest.mark.parametrize("guard", ["other_document", "ungrounded_name", "ungrounded_number", "wrong_type", "existing_org"])
def test_first_registration_keeps_evidence_and_ownership_guards(client, actors, registration_extract, guard):
    state, raw = registration_extract
    cid = create(client, actors)
    org_name = "Existing Organization" if guard == "existing_org" else "My Company"
    with SessionLocal() as db:
        case = db.get(models.CaseApplication, cid); case.company_name = "My Company"
        db.get(models.Org, case.org_id).name = org_name; db.commit()
    if guard == "other_document": state["doc_type"] = "coa_msds"
    if guard == "ungrounded_name": state["fields"]["company_name"] = "Invented Company"
    if guard == "ungrounded_number": state["fields"]["nib"] = "9" * 13
    if guard == "wrong_type":
        with fitz.open() as pdf:
            pdf.new_page().insert_text((50, 60), "Material safety data sheet\nManufacturer: " +
                state["fields"]["company_name"] + "\nNIB: " + state["fields"]["nib"])
            raw = pdf.tobytes()
    upload_and_parse(client, actors, cid, raw)
    with SessionLocal() as db:
        case = db.get(models.CaseApplication, cid)
        assert case.company_name == "My Company"
        assert db.get(models.Org, case.org_id).name == org_name


@pytest.mark.parametrize("manual_org", [False, True])
def test_failed_registration_verification_reverts_only_its_initial_org_name(client, actors, registration_extract, manual_org):
    state, raw = registration_extract
    cid = create(client, actors)
    with SessionLocal() as db:
        case = db.get(models.CaseApplication, cid); case.company_name = "My Company"
        db.get(models.Org, case.org_id).name = "My Company"; db.commit()
    did = upload_and_parse(client, actors, cid, raw)
    with SessionLocal() as db:
        case, doc = db.get(models.CaseApplication, cid), db.get(models.DocumentAsset, did)
        if manual_org:
            db.get(models.Org, case.org_id).name = "Manually confirmed organization"; db.commit()
        m._revert_failed_autofill(db, case, doc); db.commit()
        assert case.company_name == "My Company"
        assert db.get(models.Org, case.org_id).name == ("Manually confirmed organization" if manual_org else "My Company")
        assert doc.fields["_autofill"]["changes"]["company_name"]["status"] == "reverted"


@pytest.mark.parametrize("existing_name", ["My Company", "Existing Company"])
def test_company_autofill_keeps_legacy_rules_when_disabled(client, actors, registration_extract, monkeypatch, existing_name):
    state, raw = registration_extract
    cid = create(client, actors)
    with SessionLocal() as db:
        case = db.get(models.CaseApplication, cid); case.company_name = existing_name
        if existing_name != "My Company": case.nib = state["fields"]["nib"]
        db.get(models.Org, case.org_id).name = existing_name; db.commit()
    monkeypatch.delenv("GLHAC_EDITION")
    upload_and_parse(client, actors, cid, raw)
    with SessionLocal() as db:
        case = db.get(models.CaseApplication, cid)
        # Legacy first-identity ownership gate and matching-number canonical update both remain.
        assert case.company_name == (existing_name if existing_name == "My Company" else state["fields"]["company_name"])
        assert db.get(models.Org, case.org_id).name == existing_name


def test_registration_fills_pending_case_but_preserves_real_org_name(client, actors, registration_extract):
    state, raw = registration_extract
    cid = create(client, actors)
    with SessionLocal() as db:
        case = db.get(models.CaseApplication, cid)
        case.company_name, case.nib = "My Company", state["fields"]["nib"]
        db.get(models.Org, case.org_id).name = "Established Organization"; db.commit()
    upload_and_parse(client, actors, cid, raw)
    with SessionLocal() as db:
        case = db.get(models.CaseApplication, cid)
        assert case.company_name == state["fields"]["company_name"]
        assert db.get(models.Org, case.org_id).name == "Established Organization"


@pytest.mark.parametrize("with_registration", [False, True])
def test_submit_without_registration_is_allowed_and_marks_document_draft(client, actors, with_registration):
    cid = create(client, actors); documents(cid)
    if with_registration:
        with SessionLocal() as db:
            db.add(models.DocumentAsset(case_id=cid, filename="registration.pdf", doc_type="nib_business_license",
                confidence=.99, text_full="Business registration", fields={})); db.commit()
    assert submit(client, actors, cid).status_code == 200
    draft = events(cid, "pe.draft")[-1]
    assert draft["sections"]["documents"]["ok"] is with_registration
    missing = [r for r in draft["sections"]["documents"]["grounds"] if r["code"] == "BUSINESS_REGISTRATION_MISSING"]
    assert bool(missing) is not with_registration
    if missing:
        assert missing[0]["text"] == "사업자등록증 미확인"
        assert set(missing[0]["text_by_lang"]) == {"ko", "en", "id"}


@pytest.mark.parametrize("lang", ["ko", "en", "id"])
def test_pending_company_name_is_hidden_in_lists_details_and_pdf(client, actors, lang):
    cid = create(client, actors); documents(cid)
    with SessionLocal() as db:
        db.get(models.CaseApplication, cid).company_name = "My Company"; db.commit()
    assert submit(client, actors, cid).status_code == 200
    for who in ("applicant", "reviewer", "admin"):
        headers = actors[who]["headers"]
        detail = client.get(f"/pe/cases/{cid}", headers=headers).json()
        listed = next(c for c in client.get("/pe/cases", headers=headers).json()["items"] if c["case_id"] == cid)
        for item in (detail, listed):
            assert item["company_name"] is None and item["company_name_pending"] is True
    for final in (False, True):
        if final:
            assert client.post(f"/pe/cases/{cid}/finalize", headers=actors["reviewer"]["headers"],
                json=finalize_body()).status_code == 200
        response = client.get(f"/pe/cases/{cid}/report.pdf?lang={lang}",
            headers=actors["applicant" if final else "reviewer"]["headers"])
        assert response.status_code == 200
        with fitz.open(stream=response.content, filetype="pdf") as pdf:
            text = "".join(page.get_text() for page in pdf)
            assert "My Company" not in text
            assert pe._dictionary()[lang]["company_pending"].replace(" ", "") in "".join(text.split())


def test_multiple_zip_and_later_single_uploads_accumulate(client, actors, monkeypatch):
    monkeypatch.setattr(m.intake, "_ZIP_LOOKUP", False)
    monkeypatch.setattr(m.intake.ai_local, "llm_json", lambda *a, **kw: None)
    cid = create(client, actors)
    def raw(name):
        with fitz.open() as pdf:
            pdf.new_page().insert_text((50, 60), "Additional evidence: " + name)
            return pdf.tobytes()
    headers = actors["applicant"]["headers"]
    for name in ("first.pdf", "second.pdf"):
        response = client.post(f"/cases/{cid}/documents", headers=headers,
            json={"filename": name, "file_b64": base64.b64encode(raw(name)).decode()})
        assert response.status_code == 200, response.text
    archive = BytesIO()
    with zipfile.ZipFile(archive, "w") as zipped:
        for name in ("packed-one.pdf", "packed-two.pdf"): zipped.writestr(name, raw(name))
    response = client.post(f"/cases/{cid}/intake-zip-stream", headers=headers,
        json={"zip_b64": base64.b64encode(archive.getvalue()).decode()})
    assert response.status_code == 200 and '"type": "result"' in response.text and '"type": "error"' not in response.text
    response = client.post(f"/cases/{cid}/documents", headers=headers,
        json={"filename": "later.pdf", "file_b64": base64.b64encode(raw("later")).decode()})
    assert response.status_code == 200, response.text
    docs = client.get(f"/pe/cases/{cid}", headers=headers).json()["documents"]
    assert {d["filename"] for d in docs} == {"first.pdf", "second.pdf", "packed-one.pdf", "packed-two.pdf", "later.pdf"}
    assert all(d["has_file"] for d in docs)


@pytest.mark.parametrize("verdict", ["ready", "reject"])
def test_final_results_block_submit_and_both_uploads_after_lock(client, actors, monkeypatch, verdict):
    cid = create(client, actors); documents(cid); submit(client, actors, cid)
    assert client.post(f"/pe/cases/{cid}/finalize", headers=actors["reviewer"]["headers"],
                       json=finalize_body(verdict, note="Reviewed")).status_code == 200
    locked = []; original = m._lock_case
    def lock(db, case_id):
        locked.append(case_id)
        return original(db, case_id)
    monkeypatch.setattr(m, "_lock_case", lock)
    before = events(cid, "pe.draft")
    for path in (f"/pe/cases/{cid}/submit", f"/cases/{cid}/documents", f"/cases/{cid}/intake-zip-stream"):
        locked.clear()
        r = client.post(path, headers=actors["applicant"]["headers"], json={})
        assert r.status_code == 409 and r.json()["detail"]["code"] == "ALREADY_FINALIZED", r.text
        assert cid in locked
    assert before == events(cid, "pe.draft")
    assert client.get(f"/pe/cases/{cid}", headers=actors["applicant"]["headers"]).json()["status"] == verdict


def test_upload_rechecks_finalization_at_write_boundary(client, actors, monkeypatch):
    cid = create(client, actors); documents(cid); submit(client, actors, cid)
    # A finalization wins after middleware validation but before the upload saves.
    original = pe._guard_intake
    def racing_guard(path, method, authorization):
        original(path, method, authorization)
        if method == "POST":
            with SessionLocal() as db:
                c = m._lock_case(db, cid)
                draft = pe._latest(db, cid, "pe.draft")
                m.sm.record_event(db, c, c.status, c.status, "pe.finalized", "auditor", actors["reviewer"]["uid"],
                                  {"verdict": "ready", "pe_draft_id": draft.event_id})
                db.commit()
    monkeypatch.setattr(pe, "_guard_intake", racing_guard)
    with fitz.open() as pdf:
        pdf.new_page().insert_text((50, 50), "Evidence")
        encoded = base64.b64encode(pdf.tobytes()).decode()
    r = client.post(f"/cases/{cid}/documents", headers=actors["applicant"]["headers"],
                    json={"filename": "late.pdf", "file_b64": encoded})
    assert r.status_code == 409 and r.json()["detail"]["code"] == "ALREADY_FINALIZED", r.text
    with SessionLocal() as db:
        assert not db.query(models.DocumentAsset).filter_by(case_id=cid, filename="late.pdf").first()


def test_finalize_locks_before_validation_and_records_in_same_transaction(client, actors, monkeypatch):
    cid = create(client, actors); documents(cid); submit(client, actors, cid)
    order = []; lock = m._lock_case; validate = pe.validate_finalization; record = pe.record_finalization
    def track_lock(db, case_id):
        order.append("lock"); return lock(db, case_id)
    def track_validate(db, c, actor, body):
        assert order[-1] == "lock"
        order.append("validate"); return validate(db, c, actor, body)
    def track_record(db, c, actor, body):
        assert order[-1] == "validate"
        order.append("record"); return record(db, c, actor, body)
    monkeypatch.setattr(m, "_lock_case", track_lock)
    monkeypatch.setattr(pe, "validate_finalization", track_validate)
    monkeypatch.setattr(pe, "record_finalization", track_record)
    response = client.post(f"/pe/cases/{cid}/finalize", headers=actors["reviewer"]["headers"], json=finalize_body())
    assert response.status_code == 200, response.text
    assert order[-3:] == ["lock", "validate", "record"]


@pytest.mark.parametrize("section", m.PREASSESS_SECTIONS)
def test_ready_requires_every_section_ok(client, actors, section):
    cid = create(client, actors); documents(cid); submit(client, actors, cid)
    body = finalize_body(); body["sections"][section]["ok"] = False
    r = client.post(f"/pe/cases/{cid}/finalize", headers=actors["reviewer"]["headers"], json=body)
    assert r.status_code == 422 and r.json()["detail"]["code"] == "SECTIONS_NOT_OK"
    assert not events(cid, "pe.finalized") and not events(cid, "preassess.review")
    body["verdict"] = "supplement"; body["doc_request_items"] = [{"doc_type": "material_list"}]
    assert client.post(f"/pe/cases/{cid}/finalize", headers=actors["reviewer"]["headers"], json=body).status_code == 200


def test_concurrent_finalize_publishes_once(client, actors):
    from concurrent.futures import ThreadPoolExecutor
    cid = create(client, actors); documents(cid); submit(client, actors, cid)
    def finalize(_):
        return client.post(f"/pe/cases/{cid}/finalize", headers=actors["reviewer"]["headers"], json=finalize_body())
    with ThreadPoolExecutor(max_workers=2) as pool:
        responses = list(pool.map(finalize, range(2)))
    assert sorted(r.status_code for r in responses) == [200, 409], [r.text for r in responses]
    assert len(events(cid, "pe.finalized")) == len(events(cid, "preassess.review")) == 1


@pytest.mark.parametrize("verdict", ["ready", "reject", "supplement"])
def test_document_requests_are_bounded_and_minimized(client, actors, verdict):
    cid = create(client, actors); documents(cid); submit(client, actors, cid)
    items = [{"doc_type": "한" * 110, "note": "x" * 1100, "hidden": "private"}] * 50
    path = f"/pe/cases/{cid}/finalize"
    if verdict == "supplement":
        r = client.post(path, headers=actors["reviewer"]["headers"],
                        json=finalize_body(verdict, doc_request_items=items + [items[0]]))
        assert r.status_code == 422
    r = client.post(path, headers=actors["reviewer"]["headers"],
                    json=finalize_body(verdict, note="Reviewed", doc_request_items=items))
    assert r.status_code == 200, r.text
    saved = events(cid, "pe.finalized")[0]["doc_request_items"]
    assert saved == ([{"doc_type": "한" * 100, "note": "x" * 1000}] * 50 if verdict == "supplement" else [])
    if verdict == "supplement":
        assert events(cid, "preassess.doc_request")[0]["items"] == saved


@pytest.mark.parametrize("empty_org", [None, ""])
def test_empty_organization_cannot_list_or_access_cases(client, actors, empty_org):
    cid = create(client, actors)
    with SessionLocal() as db:
        c = db.get(models.CaseApplication, cid); c.org_id = ""; db.commit()
        # NULL is not persistable in the current schema; still check legacy/in-memory rows.
        with db.no_autoflush:
            c.org_id = empty_org
            applicant = {**actors["applicant"], "org_id": empty_org}
            assert pe.list_cases(applicant, db) == {"items": []}
            with pytest.raises(m.HTTPException) as exc:
                pe._case(db, cid, applicant)
            assert exc.value.status_code == 403
            applicant.pop("org_id")
            assert pe.list_cases(applicant, db) == {"items": []}
            with pytest.raises(m.HTTPException): pe._case(db, cid, applicant)


def test_changed_documents_expose_resubmission_and_clear_after_submit(client, actors):
    cid = create(client, actors); did = documents(cid); submit(client, actors, cid)
    with SessionLocal() as db:
        doc = db.get(models.DocumentAsset, did); doc.fields = {**doc.fields, "process_steps": ["Changed"]}; db.commit()
    for who in ("applicant", "reviewer"):
        detail = client.get(f"/pe/cases/{cid}", headers=actors[who]["headers"]).json()
        assert detail["status"] == "in_review" and detail["draft_outdated"] is True
    assert submit(client, actors, cid).status_code == 200
    assert not client.get(f"/pe/cases/{cid}", headers=actors["applicant"]["headers"]).json()["draft_outdated"]
    assert client.post(f"/pe/cases/{cid}/finalize", headers=actors["reviewer"]["headers"], json=finalize_body()).status_code == 200


def middleware_request(path, *, root_path="", chunks=(), headers=(), method="GET"):
    """Raw ASGI paths avoid HTTP clients normalizing dot segments before the test."""
    import anyio
    from starlette.requests import Request
    from starlette.responses import JSONResponse
    seen = {"reads": 0, "downstream": 0}
    body_chunks = list(chunks) or [b""]
    async def receive():
        seen["reads"] += 1
        chunk = body_chunks.pop(0)
        return {"type": "http.request", "body": chunk, "more_body": bool(body_chunks)}
    async def downstream(request):
        seen["downstream"] += 1
        return JSONResponse({"ok": True})
    async def run():
        request = Request({"type": "http", "method": method, "path": path, "root_path": root_path,
                           "headers": list(headers), "query_string": b"", "scheme": "http",
                           "server": ("localhost", 80)}, receive)
        return await pe.EditionMiddleware(downstream).dispatch(request, downstream)
    return anyio.run(run), seen


@pytest.mark.parametrize("path", ["/pre/../cases", "/pre/./app.js", "/pe//config", "/pre//", "/pe/%2e%2e/cases",
    "/pe/%252e%252e/cases", "/pe%2f%2fconfig", "/pre/%2F../cases", "/ui/../cases", "//pe/config"])
def test_middleware_rejects_ambiguous_segments_before_routing(actors, path):
    for root in ("", "/gateway"):
        response, seen = middleware_request(root + path, root_path=root)
        assert response.status_code == 404 and json.loads(response.body) == {"code": "NOT_IN_EDITION"}
        assert seen == {"reads": 0, "downstream": 0}


def test_middleware_uses_route_path_under_edition_named_root(actors):
    response, seen = middleware_request("/pe/cases", root_path="/pe")
    assert response.status_code == 404 and seen["downstream"] == 0
    for path in ("/gateway/pe/config", "/gateway/pre/", "/gateway/pre/app.js"):
        response, seen = middleware_request(path, root_path="/gateway")
        assert response.status_code == 200 and seen["downstream"] == 1


def test_registration_body_bound_checks_headers_before_reading_and_counts_chunks(actors, monkeypatch):
    monkeypatch.setattr(m, "_PUBLIC_UPLOAD_BODY_MAX_BYTES", 128)
    response, seen = middleware_request("/auth/register", method="POST", chunks=[b"{}"],
                                        headers=[(b"content-length", b"129")])
    assert response.status_code == 413 and seen["reads"] == 0
    for headers in ([], [(b"content-length", b"1")], [(b"content-length", b"invalid")]):
        response, seen = middleware_request("/auth/register", method="POST", headers=headers,
                                            chunks=[b" " * 70, b" " * 70, b"should not be read"])
        assert response.status_code == 413 and seen["reads"] == 2 and seen["downstream"] == 0
        assert json.loads(response.body)["detail"] == {"code": "REQUEST_TOO_LARGE", "max_bytes": 128}


@pytest.mark.parametrize("edition", [True, False])
def test_signup_ignores_large_attachment_only_in_edition(client, monkeypatch, edition):
    if not edition: monkeypatch.delenv("GLHAC_EDITION")
    with fitz.open() as pdf:
        pdf.new_page().insert_text((50, 50), "Business registration")
        raw = pdf.tobytes()
    raw += b" " * (2 * 1024 * 1024 - len(raw))
    monkeypatch.setattr(m, "_cached_auth_ocr_extract", lambda *a, **kw: {"ocr_available": True,
        "signup_document": {"doc_type": "nib_business_license", "fields": {}, "confidence": .99,
                            "text": "Business registration", "excerpt": "Business registration"}})
    body = {"username": "pe-large-" + uuid.uuid4().hex[:8], "password": "password-123",
            "company_name": "Attachment company", "company_email": "office@example.com", "email_consent": True,
            "biz_doc_filename": "registration.pdf", "biz_doc_b64": base64.b64encode(raw).decode()}
    response = client.post("/auth/register", json=body)
    assert response.status_code == 200, response.text
    with SessionLocal() as db:
        user = db.query(models.User).filter_by(username=body["username"]).one()
        docs = db.query(models.DocumentAsset).filter_by(uploaded_by=user.user_id).all()
        if edition:
            assert docs == []
            assert db.query(models.CaseApplication).filter_by(org_id=user.org_id).count() == 0
        else:
            assert len(docs) == 1 and len(base64.b64decode(docs[0].content_b64)) == 2 * 1024 * 1024


def test_draft_groups_suspects_retains_blank_and_cleans_process_delimiters(client, actors):
    cid = create(client, actors); did = documents(cid)
    values = ["Germany", "Indonesia", "PT Bogasari", "Gelita AG", "ID00112345", "LPPOM-0012", "-", ""]
    with SessionLocal() as db:
        process = db.get(models.DocumentAsset, did)
        process.fields = {"process_steps": ["| Penerimaan bahan", " | Blending | Packing | "]}
        db.add(models.DocumentAsset(case_id=cid, filename="ingredients.pdf", doc_type="material_list", confidence=.99,
            text_full="Materials and sources", fields={"material_names": values + ["Gelatin", "Gula Pasir"],
                "_material_pending": [{"value": v} for v in values + ["Gelatin", "Gula Pasir"]]}))
        db.add(models.Material(case_id=cid, name="Gelatin", source="animal", cert="unknown",
                              evidence_provided=False, screen_result="REVIEW", source_known=False))
        db.commit()
        before = {d.document_id: copy.deepcopy(d.fields) for d in pe._documents(db, cid)}
    assert submit(client, actors, cid).status_code == 200
    draft = events(cid, "pe.draft")[0]; section = draft["sections"]["materials"]
    suspects = {p["value"]: p["suspect"] for p in section["suspect_candidates"]}
    assert suspects == dict(zip(values, ["country", "country", "company", "company", "certificate", "certificate", "empty", "empty"]))
    assert not any(p["value"] in suspects for p in section["confirmation_needed"])
    assert ({p["value"] for p in section["confirmation_needed"]} |
            {p["name"] for p in section["materials"]}) >= {"Gelatin", "Gula Pasir"}
    gelatin = next(row for row in section["materials"] if row["name"] == "Gelatin")
    assert gelatin["needs_confirmation"] and set(gelatin["risk_reasons"]) >= {"animal", "no_halal_cert", "source_unknown"}
    assert draft["sections"]["process"]["process_steps"] == ["Penerimaan bahan", "Blending · Packing"]
    with SessionLocal() as db:
        assert before == {d.document_id: d.fields for d in pe._documents(db, cid)}


@pytest.mark.parametrize("zone, expected", [("Asia/Seoul", "2026-12-08 10:50 (UTC+9)"),
    ("Asia/Jakarta", "2026-12-08 08:50 (UTC+7)"), ("Asia/Kolkata", "2026-12-08 07:20 (UTC+5:30)"),
    ("America/New_York", "2026-12-07 20:50 (UTC-5)")])
def test_report_timezone_is_configurable_to_minute(monkeypatch, zone, expected):
    monkeypatch.setenv("GLHAC_PE_TZ", zone)
    assert pe._report_time("2026-12-08T01:50:36.965138")[1] == expected
    assert pe._report_time("2026-12-08T01:50:36.965138+00:00")[1] == expected


@pytest.mark.parametrize("lang", ["ko", "en", "id"])
@pytest.mark.parametrize("verdict", ["ready", "reject", "supplement"])
def test_pdf_revision_table_labels_spacing_and_metadata(client, actors, monkeypatch, lang, verdict):
    import os
    import re
    cid = create(client, actors); documents(cid); submit(client, actors, cid)
    monkeypatch.setenv("GLHAC_PE_ORG_NAME", "기관 Halal Assessment Office")
    monkeypatch.setenv("GLHAC_PE_TZ", "Asia/Seoul")
    body = finalize_body(verdict, note="검토 완료 / Review completed" if verdict != "ready" else "",
        sections={key: {"ok": verdict == "ready", "note": ""} for key in m.PREASSESS_SECTIONS},
        doc_request_items=[{"doc_type": "halal_certificate", "note": "인증서 / Certificate"}])
    assert client.post(f"/pe/cases/{cid}/finalize", headers=actors["reviewer"]["headers"], json=body).status_code == 200
    original = pe._event_data
    monkeypatch.setattr(pe, "_event_data", lambda event: {**original(event), "at": "2026-12-08T01:50:36.965138"})
    response = client.get(f"/pe/cases/{cid}/report.pdf?lang={lang}", headers=actors["applicant"]["headers"])
    assert response.status_code == 200, response.text[:100]
    tr = pe._dictionary()[lang]
    with fitz.open(stream=response.content, filetype="pdf") as pdf:
        text = "".join(page.get_text() for page in pdf)
        assert "2026-12-08 10:50 (UTC+9)" in text and "965138" not in text
        assert all(tr[key] in text for key in ("item", "decision", "comments", "documents", "materials", "process"))
        assert re.search(r"PE-20261208-[0-9a-f]{8}", text)
        assert cid not in text and not re.search(r"[0-9a-f]{32,}", text)
        assert re.fullmatch(r"sha256:[0-9a-f]{64}", pdf.metadata["keywords"])
        assert not any(line.strip() == "-" for line in text.splitlines())
        if verdict == "supplement":
            assert tr["doc_requests"] in text and pe._doc_labels(lang)["halal_certificate"] in text
        else:
            assert tr["doc_requests"] not in text
        assert "halal_certificate" not in text
        if verdict != "ready": assert tr["section_issue"] in text
        # Report heading and result label must use the same metrics as body/table.
        spans = [s for b in pdf[0].get_text("dict")["blocks"] if "lines" in b
                 for line in b["lines"] for s in line["spans"]]
        fonts = set()
        for value in ("기관 Halal Assessment Office", tr["report"], tr["result"] + ":", tr["documents"]):
            span = next(s for s in spans if s["text"].strip() == value)
            fonts.add(span["font"])
            width = fitz.Font("korea").text_length(span["text"], fontsize=span["size"])
            assert abs(span["bbox"][2] - span["bbox"][0] - width) < .2, span
        assert len(fonts) == 1
        if os.environ.get("GLHAC_PE_QA_DIR"):
            out = Path(os.environ["GLHAC_PE_QA_DIR"]); out.mkdir(parents=True, exist_ok=True)
            (out / f"{verdict}-{lang}.pdf").write_bytes(response.content)
            for i, page in enumerate(pdf): page.get_pixmap(matrix=fitz.Matrix(1.5, 1.5)).save(str(out / f"{verdict}-{lang}-{i + 1}.png"))


def test_pdf_html_shaping_escapes_title_heading_kv_and_table(monkeypatch):
    seen = []; original = fitz.Page.insert_htmlbox
    def capture(page, rect, text, **kw):
        seen.append(text)
        return original(page, rect, text, **kw)
    monkeypatch.setattr(fitz.Page, "insert_htmlbox", capture)
    text = 'عربي <img src="https://invalid.test/x"> & <b>literal</b>'
    pdf = m._render_pdf_rich(text, [{"type": "heading", "text": text},
        {"type": "kv", "label": text, "value": text}, {"type": "para", "text": text},
        {"type": "table", "headers": ["Label"], "rows": [[text]]}],
        fontbuffer=fitz.Font("korea").buffer, literal_text=True)
    assert pdf.startswith(b"%PDF") and len(seen) >= 6
    assert all("<img" not in text and "<b>" not in text for text in seen)
    assert sum("&lt;img" in text for text in seen) >= 5
    assert any("&quot;" in text and "&amp;" in text for text in seen)


def test_logo_retries_failure_and_caches_only_success(monkeypatch, tmp_path):
    monkeypatch.setattr(pe, "_STATIC", tmp_path); pe._load_logo.cache_clear()
    url = "/pre/recovery.png"
    assert pe._logo(url) is None
    pix = fitz.Pixmap(fitz.csRGB, fitz.IRect(0, 0, 30, 10), False); pix.clear_with(150)
    (tmp_path / "recovery.png").write_bytes(pix.tobytes("png"))
    data = pe._logo(url); assert data and pe._load_logo.cache_info().currsize == 1
    (tmp_path / "recovery.png").unlink()
    assert pe._logo(url) == data
    pe._load_logo.cache_clear()


def test_logo_checks_header_dimensions_before_decoding(monkeypatch):
    import struct
    import zlib
    # Valid PNG header declaring 16 million pixels; no raster allocation needed.
    ihdr = struct.pack(">IIBBBBB", 4000, 4000, 8, 2, 0, 0, 0)
    raw = b"\x89PNG\r\n\x1a\n" + struct.pack(">I", len(ihdr)) + b"IHDR" + ihdr
    raw += struct.pack(">I", zlib.crc32(b"IHDR" + ihdr)) + b"\x00\x00\x00\x00IDAT"
    decoded = []
    monkeypatch.setattr(fitz, "Pixmap", lambda *a, **kw: decoded.append(True))
    pe._load_logo.cache_clear()
    assert pe._logo("data:image/png;base64," + base64.b64encode(raw).decode()) is None
    assert decoded == [] and pe._load_logo.cache_info().currsize == 0


def test_report_long_section_comments_continue_on_pages(client, actors):
    cid = create(client, actors); documents(cid); submit(client, actors, cid)
    body = finalize_body()
    body["sections"]["documents"]["note"] = "Evidence checked / 원문 검토. " * 240 + "END-OF-COMMENTS"
    assert client.post(f"/pe/cases/{cid}/finalize", headers=actors["reviewer"]["headers"], json=body).status_code == 200
    r = client.get(f"/pe/cases/{cid}/report.pdf?lang=en", headers=actors["applicant"]["headers"])
    with fitz.open(stream=r.content, filetype="pdf") as pdf:
        assert len(pdf) > 1
        text = "".join(page.get_text() for page in pdf)
        assert "END-OF-COMMENTS" in text and "Manufacturing process" in text
        for page in pdf:
            assert "Comments" in page.get_text()
            for block in page.get_text("dict")["blocks"]:
                if "lines" in block: assert block["bbox"][3] < page.rect.height - 40


@pytest.mark.parametrize("status", ["in_review", "supplement"])
def test_upload_and_resubmit_remain_available_before_terminal_verdict(client, actors, status):
    cid = create(client, actors); documents(cid); submit(client, actors, cid)
    if status == "supplement":
        r = client.post(f"/pe/cases/{cid}/finalize", headers=actors["reviewer"]["headers"],
            json=finalize_body("supplement", doc_request_items=[{"doc_type": "halal_certificate"}]))
        assert r.status_code == 200
    with fitz.open() as pdf:
        pdf.new_page().insert_text((50, 50), "Additional evidence")
        encoded = base64.b64encode(pdf.tobytes()).decode()
    r = client.post(f"/cases/{cid}/documents", headers=actors["applicant"]["headers"],
                    json={"filename": "supplement.pdf", "file_b64": encoded})
    assert r.status_code == 200, r.text
    with SessionLocal() as db:
        db.get(models.DocumentAsset, r.json()["document_id"]).confidence = .99; db.commit()
    assert submit(client, actors, cid).status_code == 200
    detail = client.get(f"/pe/cases/{cid}", headers=actors["applicant"]["headers"]).json()
    assert detail["status"] == "in_review" and not detail["draft_outdated"]


@pytest.mark.parametrize("custom", [None, "", " \t ", 123])
def test_other_document_requires_custom_input(client, actors, custom):
    cid = create(client, actors); documents(cid); submit(client, actors, cid)
    item = {"doc_type": "other", "note": "Evidence"}
    if custom is not None: item["custom"] = custom
    response = client.post(f"/pe/cases/{cid}/finalize", headers=actors["reviewer"]["headers"],
        json=finalize_body("supplement", doc_request_items=[item]))
    assert response.status_code == 422 and response.json()["detail"]["code"] == "CUSTOM_REQUIRED"
    assert not events(cid, "pe.finalized") and not events(cid, "preassess.doc_request")


def test_other_document_custom_input_is_bounded_and_other_labels_are_localized(client, actors):
    cid = create(client, actors); documents(cid); submit(client, actors, cid)
    response = client.post(f"/pe/cases/{cid}/finalize", headers=actors["reviewer"]["headers"],
        json=finalize_body("supplement", doc_request_items=[{"doc_type": "other", "custom": " " + "증" * 120,
                                                          "note": " Request ", "hidden": "private"}]))
    assert response.status_code == 200, response.text
    assert events(cid, "pe.finalized")[0]["doc_request_items"] == [{"doc_type": "증" * 100, "note": "Request"}]
    for lang, label in (("ko", "기타"), ("en", "Other"), ("id", "Lainnya")):
        assert pe._doc_label("other", lang) == label


@pytest.mark.parametrize("zone", ["", "  ", "Invalid/Zone", "/Asia/Seoul", "../Asia/Seoul"])
def test_invalid_timezone_falls_back_in_config_and_pdf(client, actors, monkeypatch, zone):
    monkeypatch.setenv("GLHAC_PE_TZ", zone)
    assert client.get("/pe/config").json()["timezone"] == "Asia/Seoul"
    assert pe._report_time("2026-12-08T01:50:36.965138")[1] == "2026-12-08 10:50 (UTC+9)"
    cid = create(client, actors); documents(cid); submit(client, actors, cid)
    response = client.get(f"/pe/cases/{cid}/report.pdf", headers=actors["reviewer"]["headers"])
    assert response.status_code == 200, response.text[:100]
    with fitz.open(stream=response.content, filetype="pdf") as pdf:
        assert "(UTC+9)" in "".join(page.get_text() for page in pdf)


@pytest.mark.parametrize("lang", ["ko", "en", "id"])
def test_draft_pdf_uses_empty_value_for_null_and_blank_suspects(client, actors, lang):
    cid = create(client, actors); documents(cid)
    with SessionLocal() as db:
        db.add(models.DocumentAsset(case_id=cid, filename="blank.pdf", doc_type="material_list", confidence=.99,
            text_full="Empty candidates", fields={"_material_pending": [{"value": v} for v in (None, "", "-")]
                + [{"value": 12345, "suspect": "certificate"}]}))
        db.commit()
    assert submit(client, actors, cid).status_code == 200
    response = client.get(f"/pe/cases/{cid}/report.pdf?lang={lang}", headers=actors["reviewer"]["headers"])
    assert response.status_code == 200, response.text[:100]
    with fitz.open(stream=response.content, filetype="pdf") as pdf:
        text = "".join(page.get_text() for page in pdf)
        assert text.count(pe._dictionary()[lang]["empty_value"]) == 2
        assert "None" not in text and "- · " in text and "12345" in text


@pytest.mark.parametrize("scheme, scope", [("product", []), ("logistics", []), ("logistics", ["pendistribusian"])])
def test_request_document_choices_follow_case_scheme(client, actors, scheme, scope):
    cid = create(client, actors)
    with SessionLocal() as db:
        case = db.get(models.CaseApplication, cid); case.scheme = scheme; case.logistics_scope = scope; db.commit()
    detail = client.get(f"/pe/cases/{cid}", headers=actors["applicant"]["headers"]).json()
    types = detail["request_doc_types"]
    required = detail["required_doc_types"]
    assert required[0] == "nib_business_license" and len(required) == len(set(required))
    assert "other" not in required
    assert detail["scheme"] == scheme and types[-1] == "other" and types.count("other") == 1
    assert len(types) == len(set(types))
    for lang in ("ko", "en", "id"):
        labels = [pe._doc_label(key, lang) for key in types]
        assert labels.count(pe._dictionary()[lang]["other"]) == 1
        assert all(key in pe._doc_labels(lang) for key in types)
    if scheme == "product":
        assert required == m.intake.REQUIRED_DOCS
        assert not set(types) & {"logistics_scope", "warehouse_layout", "vehicle_list", "cleaning_sop"}
        assert {"material_list", "product_list", "halal_certificate"} <= set(types)
    else:
        assert required == m.intake.logistics_required_docs(scope)
        assert set(m.intake.logistics_required_docs(scope)) <= set(types)
        assert not set(types) & {"material_list", "product_list", "factory_registration"}
        if scope: assert "warehouse_layout" not in types


@pytest.mark.parametrize("header, delimiter", [
    ("No. Sertifikat Halal", " | "), ("Halal Certificate No.", "\t"), ("할랄 인증번호", ",")])
def test_same_row_certificate_mentions_are_display_only_and_keep_suspects(client, actors, header, delimiter):
    cid = create(client, actors); documents(cid)
    rows = [["No", "Nama Bahan", "Produsen", "Negara", header],
            ["1", "Perisa Vanila", "PT Supplier", "Indonesia", "LPPOM-0012"],
            ["2", "Gelatin", "PT Supplier", "Germany", "-"],
            ["3", "Pending Material", "PT Supplier", "Indonesia", "ID00123"]]
    with SessionLocal() as db:
        doc = models.DocumentAsset(case_id=cid, filename="materials.csv", doc_type="material_list", confidence=.99,
            text_full="\n".join(delimiter.join(row) for row in rows), fields={"_material_pending": [
                {"value": "LPPOM-0012", "suspect": "certificate"}, {"value": "Pending Material"}]})
        db.add(doc)
        for name in ("Perisa Vanila", "Gelatin"):
            db.add(models.Material(case_id=cid, name=name, source="animal", cert="unknown", source_known=False,
                                  screen_result="NEEDS_EVIDENCE", screen_status="mushbooh", evidence_provided=False))
        db.commit(); doc_id = doc.document_id
        fields_before = copy.deepcopy(doc.fields)
        materials_before = [(row.material_id, row.cert, row.screen_result, row.screen_status, row.evidence_provided)
                            for row in m.sm.materials(db, cid)]
    assert submit(client, actors, cid).status_code == 200
    section = events(cid, "pe.draft")[0]["sections"]["materials"]
    vanilla = next(row for row in section["materials"] if row["name"] == "Perisa Vanila")
    gelatin = next(row for row in section["materials"] if row["name"] == "Gelatin")
    assert vanilla["certificate_numbers"] == ["LPPOM-0012"]
    assert "cert_number_present" in vanilla["risk_reasons"] and "no_halal_cert" not in vanilla["risk_reasons"]
    assert vanilla["needs_confirmation"] and vanilla["screen_result"] == "NEEDS_EVIDENCE" and not vanilla["evidence_provided"]
    assert "no_halal_cert" in gelatin["risk_reasons"] and not gelatin.get("certificate_numbers")
    candidate = next(row for row in section["confirmation_needed"] if row["value"] == "Pending Material")
    assert candidate["certificate_numbers"] == ["ID00123"]
    for number in ("LPPOM-0012", "ID00123"):
        assert any(row["value"] == number and row["suspect"] == "certificate" for row in section["suspect_candidates"])
    response = client.get(f"/pe/cases/{cid}/report.pdf", headers=actors["reviewer"]["headers"])
    with fitz.open(stream=response.content, filetype="pdf") as pdf:
        text = "".join(page.get_text() for page in pdf)
        assert pe._dictionary()["ko"]["risk_cert_number_present"] in text and text.count("LPPOM-0012") >= 2
    with SessionLocal() as db:
        assert db.get(models.DocumentAsset, doc_id).fields == fields_before
        assert [(row.material_id, row.cert, row.screen_result, row.screen_status, row.evidence_provided)
                for row in m.sm.materials(db, cid)] == materials_before


def test_legacy_pending_approval_does_not_block_edition_submission_or_uploads(client, actors):
    import io
    import zipfile
    cid = create(client, actors); documents(cid); submit(client, actors, cid)
    with SessionLocal() as db:
        db.add(models.ApprovalRequest(case_id=cid, action_type="preassess.review", status="pending",
            requested_by=actors["reviewer"]["uid"], requester_role="auditor", payload={"pe_draft_id": "old"}))
        db.commit()
    assert submit(client, actors, cid).status_code == 200
    with fitz.open() as pdf:
        pdf.new_page().insert_text((50, 50), "Additional evidence")
        raw = pdf.tobytes()
    response = client.post(f"/cases/{cid}/documents", headers=actors["applicant"]["headers"],
        json={"filename": "additional.pdf", "file_b64": base64.b64encode(raw).decode()})
    assert response.status_code == 200, response.text
    archive = io.BytesIO()
    with zipfile.ZipFile(archive, "w") as zip_file: zip_file.writestr("archive-evidence.pdf", raw)
    response = client.post(f"/cases/{cid}/intake-zip-stream", headers=actors["applicant"]["headers"],
        json={"zip_b64": base64.b64encode(archive.getvalue()).decode()})
    assert response.status_code == 200 and '"type": "error"' not in response.text, response.text
    detail = client.get(f"/pe/cases/{cid}", headers=actors["applicant"]["headers"]).json()
    assert "approval_pending" not in detail


@pytest.mark.parametrize("delimiter", [" | ", "\t", ","])
def test_certificate_mentions_need_explicit_same_row_columns(delimiter):
    rows = [["Nama Bahan", "No. Sertifikat Halal"], ["Perisa Vanila", "LPPOM-0012"],
            ["Gelatin", ""], ["Water", "-"], ["Salt", "없음"], ["Flour", "tidak ada"],
            ["Nama Bahan", "Quality certificate number"], ["Gelatin", "ISO-9001"]]
    text = "\n".join(delimiter.join(row) for row in rows)
    assert m.intake._material_certificate_mentions(text) == [{"name": "Perisa Vanila", "value": "LPPOM-0012"}]
    assert m.intake._material_certificate_mentions("Perisa Vanila LPPOM-0012") == []


@pytest.mark.parametrize("header", ["No. Sertifikat Halal", "Sertifikat Halal"])
def test_xlsx_same_row_certificate_survives_upload_parse_and_draft(client, actors, monkeypatch, header):
    from test_form_tables_and_llm_failure import _xlsx

    monkeypatch.setattr(m.ai_local, "provider", lambda *a, **k: "none")
    monkeypatch.setattr(m.ai_local, "llm_json", lambda *a, **k: {"error": "LLM_UNAVAILABLE"})
    cid = create(client, actors); documents(cid)
    raw = _xlsx({"Daftar Bahan": [["No", "Nama Bahan", "Produsen", "Negara", header],
                                [1, "Perisa Vanila", "PT Supplier", "Indonesia", "LPPOM-0012"]]})
    response = client.post(f"/cases/{cid}/documents", headers=actors["applicant"]["headers"],
        json={"filename": "Daftar Bahan.xlsx", "doc_type": "material_list",
              "file_b64": base64.b64encode(raw).decode()})
    assert response.status_code == 200, response.text
    doc_id = response.json()["document_id"]
    with SessionLocal() as db:
        # The upload queue and manual reparse use this same storage path.
        doc = db.get(models.DocumentAsset, doc_id)
        m._reprocess_doc(db, doc, db.get(models.CaseApplication, cid), keep_doc_type=True)
        db.refresh(doc)
        assert doc.fields["_material_cert_mentions"] == [{"name": "Perisa Vanila", "value": "LPPOM-0012"}]
        assert m.intake._material_certificate_mentions(doc.text_full) == []
        before = copy.deepcopy(doc.fields)
        material = db.query(models.Material).filter_by(case_id=cid, name="Perisa Vanila").one()
        material_before = (material.cert, material.screen_result, material.screen_status, material.evidence_provided)
        assert material.cert != "certified" and not material.evidence_provided
    assert submit(client, actors, cid).status_code == 200
    section = events(cid, "pe.draft")[0]["sections"]["materials"]
    vanilla = next(row for row in section["materials"] if row["name"] == "Perisa Vanila")
    assert vanilla["certificate_numbers"] == ["LPPOM-0012"]
    assert "cert_number_present" in vanilla["risk_reasons"] and "no_halal_cert" not in vanilla["risk_reasons"]
    assert vanilla["needs_confirmation"] and not vanilla["evidence_provided"]
    assert any(row["value"] == "LPPOM-0012" and row["suspect"] == "certificate"
               for row in section["suspect_candidates"])
    response = client.get(f"/pe/cases/{cid}/report.pdf", headers=actors["reviewer"]["headers"])
    assert response.status_code == 200
    with fitz.open(stream=response.content, filetype="pdf") as pdf:
        text = "".join(page.get_text() for page in pdf)
        assert "인증번호 기재됨(확인 필요)" in text and "LPPOM-0012" in text
    with SessionLocal() as db:
        assert db.get(models.DocumentAsset, doc_id).fields == before
        material = db.query(models.Material).filter_by(case_id=cid, name="Perisa Vanila").one()
        assert (material.cert, material.screen_result, material.screen_status, material.evidence_provided) == material_before


@pytest.mark.parametrize("mention_source", ["text", "fields"])
def test_existing_pending_certificate_gets_suspect_without_duplicate(client, actors, monkeypatch, mention_source):
    cid = create(client, actors); documents(cid)
    fields = {"_material_pending": [{"value": "HC-7788"}, {"value": "778899", "suspect": "non_name_column"}]}
    text = "Nama Bahan | No. Sertifikat Halal\nPerisa Vanila | HC-7788\nGelatin | 778899"
    if mention_source == "fields":
        fields["_material_cert_mentions"] = [
            {"name": "Perisa Vanila", "value": "HC-7788"}, {"name": "Gelatin", "value": "778899"}]
        text = "[전성분표]\n[원재료목록]\nPerisa Vanila\nGelatin"
    with SessionLocal() as db:
        doc = models.DocumentAsset(case_id=cid, filename="materials.txt", doc_type="material_list",
                                   confidence=.99, text_full=text, fields=fields)
        db.add(doc); db.commit(); doc_id = doc.document_id
        before = copy.deepcopy(doc.fields)
    pending = [{"kind": "material_names", "document_id": doc_id, "value": "HC-7788"},
               {"kind": "material_names", "document_id": doc_id, "value": "778899", "suspect": "non_name_column"},
               {"kind": "material_names", "document_id": "another-document", "value": "HC-7788"}]
    monkeypatch.setattr(m, "_pending_extractions", lambda *a: copy.deepcopy(pending))
    assert submit(client, actors, cid).status_code == 200
    section = events(cid, "pe.draft")[0]["sections"]["materials"]
    matches = [row for row in section["suspect_candidates"]
               if row.get("document_id") == doc_id and row["value"] == "HC-7788"]
    assert len(matches) == 1 and matches[0]["suspect"] == "certificate"
    assert any(row["value"] == "778899" and row["suspect"] == "non_name_column"
               for row in section["suspect_candidates"])
    assert any(row["document_id"] == "another-document" and row["value"] == "HC-7788"
               for row in section["confirmation_needed"])
    with SessionLocal() as db:
        assert db.get(models.DocumentAsset, doc_id).fields == before
