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
    from types import SimpleNamespace
    # Recovery is driven explicitly with a fixed clock in these tests.
    monkeypatch.setattr(pe, "_notice_reaper_thread", SimpleNamespace(is_alive=lambda: True))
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
    monkeypatch.delenv("GLHAC_SMTP_HOST", raising=False)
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
    assert cfg.pop("doc_types") == {lang: {**m._intake_doc_names(lang),
        "factory_registration": pe._dictionary()[lang]["production_facility_evidence"]} for lang in ("ko", "en", "id")}
    assert cfg == {"edition": "preassess", "org_name": "Halal Pre-Assessment", "logo_url": None,
                   "default_lang": "ko", "reviewer_configured": True, "upload_max_mb": 20}
    monkeypatch.setenv("GLHAC_PE_ORG_NAME", "Agency")
    monkeypatch.setenv("GLHAC_PE_DEFAULT_LANG", "id")
    assert client.get("/pe/config").json()["default_lang"] == "id"
    for path in ("/", "/ui/", "/ui/v4/index.html"):
        assert client.get(path, follow_redirects=False).headers["location"] == "/pre/"
    for path in ("/pre/", "/pre/app.js", "/pre/i18n.json", "/health", "/auth/me", "/notifications", "/me/profile"):
        assert client.get(path, headers=actors["applicant"]["headers"]).status_code == 200, path


@pytest.mark.parametrize("value, expected", [(None, 20), ("1", 1), ("200", 200), ("201", 20), ("1024", 20),
    ("", 20), (" ", 20), ("abc", 20), ("20.5", 20), ("1e2", 20), ("0", 20), ("-1", 20), ("1025", 20)])
def test_upload_limit_setting_validation(monkeypatch, caplog, value, expected):
    if value is None:
        monkeypatch.delenv("GLHAC_UPLOAD_MAX_MB", raising=False)
    else:
        monkeypatch.setenv("GLHAC_UPLOAD_MAX_MB", value)
    assert m.intake._upload_max_bytes() == expected * 1024 * 1024
    invalid = value not in (None, "1", "200")
    assert ("Invalid GLHAC_UPLOAD_MAX_MB" in caplog.text) is invalid
    if invalid:
        assert any(record.levelname == "WARNING" and "using 20MB" in record.message for record in caplog.records)


@pytest.mark.parametrize("value, expected", [(None, 20), ("200", 200)])
def test_upload_limit_bootstrap_and_original_roundtrip(tmp_path, value, expected):
    """A fresh process uses runtime edition limits throughout original storage."""
    import os
    import subprocess
    import sys
    import textwrap
    env = {**os.environ, "GLHAC_DB_URL": "sqlite:///" + str(tmp_path / "upload.db"),
           "GLHAC_EDITION": "preassess", "GLHAC_PE_REVIEWER": "admin", "GLHAC_RATE_LIMIT_PER_MIN": "0",
           "GLHAC_AUTOPARSE": "0", "GLHAC_DOC_VERIFY": "0", "GLHAC_ENCRYPTION": "1"}
    if value is None:
        env.pop("GLHAC_UPLOAD_MAX_MB", None)
    else:
        env["GLHAC_UPLOAD_MAX_MB"] = value
    result = subprocess.run([sys.executable, "-c", textwrap.dedent('''
        import base64
        import io
        import sys
        import zipfile
        import fitz
        import pytest
        from fastapi.testclient import TestClient
        from app import main as m, intake, models, schemas
        from app.db import SessionLocal

        mb = 1024 * 1024
        expected = int(sys.argv[1])
        assert intake.upload_max_bytes() == m._upload_limit() == expected * mb
        assert m._PUBLIC_UPLOAD_MAX_BYTES == 20 * mb
        assert m._PUBLIC_UPLOAD_BODY_MAX_BYTES == (20 * mb + 2) // 3 * 4 + 64 * 1024
        # Only the AI result is stubbed; PDF/ZIP validation, storage and download are real.
        intake.classify = lambda *a, **kw: {"doc_type": "other", "confidence": .9, "fields": {}}
        with TestClient(m.app) as client:
            assert client.get("/pe/config").json()["upload_max_mb"] == expected
            with SessionLocal() as db:
                db.add(models.Org(org_id="upload-limit-org", name="Upload limit"))
                applicant = models.User(username="upload-limit-user", role="applicant", org_id="upload-limit-org",
                                        password_hash=m.auth.hash_pw("test-pass-123"))
                db.add(applicant); db.commit()
                headers = {"Authorization": "Bearer " + m.auth.make_token(applicant)}
                user = {"uid": applicant.user_id, "role": "applicant", "org_id": applicant.org_id}
            response = client.post("/pe/cases", headers=headers, json={"company_name": "Upload limit"})
            assert response.status_code == 200, response.text
            cid = response.json()["case_id"]
            with fitz.open() as pdf:
                pdf.new_page().insert_text((50, 50), "Original evidence retained in full")
                raw = pdf.tobytes()
            raw = raw.ljust(expected * mb, b" ")
            b64 = base64.b64encode(raw).decode()
            response = client.post(f"/cases/{cid}/documents", headers=headers,
                                   json={"filename": "large.pdf", "file_b64": b64})
            assert response.status_code == 200, response.text
            did = response.json()["document_id"]
            with SessionLocal() as db:
                assert db.get(models.DocumentAsset, did).content_b64 == b64
            assert client.get(f"/documents/{did}/file", headers=headers).content == raw
            parsed = intake._intake_document_result("large.pdf", raw, "", [],
                     {"doc_type": "other", "fields": {"_ocr_error": "TIMEOUT"}})
            assert parsed["content_b64"] == b64
            del parsed
            if expected == 200:
                # A distinct original avoids the existing content-hash deduplication.
                raw = raw[:25 * mb - 1] + bytes([10])
                b64 = base64.b64encode(raw).decode()
                archive = io.BytesIO()
                with zipfile.ZipFile(archive, "w", zipfile.ZIP_STORED) as z:
                    z.writestr("archived.pdf", raw)
                response = client.post(f"/cases/{cid}/intake-zip-stream", headers=headers,
                                       json={"zip_b64": base64.b64encode(archive.getvalue()).decode()})
                assert response.status_code == 200 and '"type": "result"' in response.text, response.text
                with SessionLocal() as db:
                    stored = db.query(models.DocumentAsset).filter_by(case_id=cid, filename="archived.pdf").one()
                    assert stored.content_b64 == b64
                    archived_id = stored.document_id
                assert client.get(f"/documents/{archived_id}/file", headers=headers).content == raw
                archive.close()
            del raw, b64, response
            # Invoke the actual upload handlers to avoid extra HTTP copies of a 201MB payload.
            oversized = base64.b64encode(b"x" * ((25 if expected == 20 else 201) * mb)).decode()
            with SessionLocal() as db:
                before = db.query(models.DocumentAsset).filter_by(case_id=cid).count()
                with pytest.raises(m.HTTPException) as error:
                    m.upload_case_document(cid, {"filename": "too-large.pdf", "file_b64": oversized}, user=user, db=db)
                assert error.value.status_code == 413
                assert error.value.detail == {"code": "UPLOAD_TOO_LARGE", "max_bytes": expected * mb}
                for endpoint in (m.intake_zip_ep, m.intake_zip_stream_ep):
                    with pytest.raises(m.HTTPException) as error:
                        endpoint(cid, schemas.ZipIntakeReq(zip_b64=oversized), user=user, db=db)
                    assert error.value.status_code == 413
                    assert error.value.detail == {"code": "ZIP_TOO_LARGE", "max_bytes": expected * mb,
                                                 "message": f"파일이 너무 큽니다 (최대 {expected}MB)"}
                assert db.query(models.DocumentAsset).filter_by(case_id=cid).count() == before
            del oversized
            # The real max+1-byte boundary crosses JSON/ASGI and reaches decoded-size validation.
            import os
            # Exercise both shared ZIP handlers under the feature's size policy.
            # The edition URL allowlist is tested separately; retain all other middleware.
            from app.routers.preassess_edition import EditionMiddleware
            original_call = EditionMiddleware.__call__
            async def shared_upload_handlers(self, scope, receive, send):
                return await self.app(scope, receive, send)
            EditionMiddleware.__call__ = shared_upload_handlers
            boundary = base64.b64encode(b"x" * (expected * mb + 1)).decode()
            for endpoint, payload in (("documents", {"filename": "too-large.pdf", "file_b64": boundary}),
                                      ("intake-zip", {"zip_b64": boundary}),
                                      ("intake-zip-stream", {"zip_b64": boundary})):
                response = client.post(f"/cases/{cid}/{endpoint}", headers=headers, json=payload)
                assert response.status_code == 413, response.text
                assert response.json()["detail"]["max_bytes"] == expected * mb
            del boundary, payload, response
            EditionMiddleware.__call__ = original_call
            os.environ["GLHAC_EDITION"] = ""
            response = client.post("/auth/ocr-extract", content=b"{}",
                                   headers={"Content-Length": str(m._PUBLIC_UPLOAD_BODY_MAX_BYTES + 1)})
            assert response.status_code == 413
            assert response.json()["detail"]["max_bytes"] == m._PUBLIC_UPLOAD_BODY_MAX_BYTES
            if expected == 200:
                for endpoint, field in (("ocr-extract", "image_b64"), ("register", "biz_doc_b64")):
                    for size in (20 * mb + 1, 21 * mb):
                        body = {field: base64.b64encode(b"x" * size).decode(),
                                "username": "public-limit-user", "password": "test-pass-123",
                                "company_email": "limit@example.invalid", "email_consent": True}
                        response = client.post("/auth/" + endpoint, json=body)
                        assert response.status_code == 413, response.text
                        if size == 20 * mb + 1:
                            assert response.json()["detail"] == {"code": "UPLOAD_TOO_LARGE", "max_bytes": 20 * mb}
                        else:
                            import json
                            payload = json.dumps(body).encode()
                            response = client.post("/auth/" + endpoint,
                                content=iter([payload[:1024], payload[1024:]]),
                                headers={"Content-Type": "application/json", "Content-Length": "1"})
                            assert response.status_code == 413, response.text
                            os.environ["GLHAC_EDITION"] = "preassess"
                            response = client.post("/auth/" + endpoint, json=body)
                            assert response.status_code == 413, response.text
                            os.environ["GLHAC_EDITION"] = ""
                with SessionLocal() as db:
                    assert not db.query(models.User).filter_by(username="public-limit-user").first()
    '''), str(expected)], env=env, cwd=Path(__file__).resolve().parents[1],
        capture_output=True, text=True, timeout=120)
    assert result.returncode == 0, result.stdout + result.stderr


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
    assert r.status_code == 200 and r.json()["submit_requested"]
    with SessionLocal() as db:
        db.get(models.DocumentAsset, did).confidence = .99; db.commit()
    monkeypatch.setattr(m, "_verify_inflight", {did})
    assert submit(client, actors, cid).json()["submit_requested"]
    monkeypatch.setattr(m, "_verify_inflight", set())
    assert submit(client, actors, cid).json() == {"ok": True, "case_id": cid,
        "reviewer": actors["reviewer"]["username"], "draft_status": "draft"}
    assert submit(client, actors, cid).status_code == 200
    assert events(cid, "ops.auditor_assigned") == [{"auditor_id": actors["reviewer"]["uid"],
                                                  "auditor_name": actors["reviewer"]["username"]}]
    drafts = events(cid, "pe.draft")
    assert len(drafts) == 2
    assert [draft.pop("draft_sequence") for draft in drafts] == [1, 2]
    assert drafts[0] == drafts[1]
    assert set(drafts[0]["sections"]) == set(m.PREASSESS_SECTIONS)
    assert drafts[0]["recommendation"] == "ready"
    assert drafts[0]["sections"]["documents"]["review_required"] is True  # Main-assessment guidance.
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
        responses = list(pool.map(lambda _: client.post(f"/pe/cases/{cid}/submit",
            headers=actors['applicant']['headers'], json={'request_id': 'same-click'}), range(2)))
    assert all(r.status_code == 200 for r in responses), [r.text for r in responses]
    assert events(cid, "ops.auditor_assigned") == [{"auditor_id": reviewer["uid"],
                                                  "auditor_name": reviewer["username"]}]
    assert len(events(cid, "pe.draft")) == 1


def test_private_drafts_lists_current_assignment_and_file_abac(client, actors):
    cid = create(client, actors); did = documents(cid); assert submit(client, actors, cid).status_code == 200
    for path in ("/pe/cases", f"/pe/cases/{cid}"):
        data = client.get(path, headers=actors["applicant"]["headers"]).json()
        assert '"draft"' not in json.dumps(data) and '"recommendation"' not in json.dumps(data)
    d = client.get(f"/pe/cases/{cid}", headers=actors["applicant"]["headers"]).json()
    assert d["status"] == "in_review" and d["result"] is None
    assert client.get(f"/pe/cases/{cid}", headers=actors["reviewer"]["headers"]).json()["draft"]
    assert cid in [c["case_id"] for c in client.get("/pe/cases", headers=actors["reviewer"]["headers"]).json()["items"]]
    for who in ("other", "consultant"):
        for path in (f"/pe/cases/{cid}", f"/cases/{cid}/documents", f"/documents/{did}/file", f"/pe/cases/{cid}/report.pdf"):
            assert client.get(path, headers=actors[who]["headers"]).status_code == 403, path
        assert client.post(f"/pe/cases/{cid}/finalize", headers=actors[who]["headers"], json=finalize_body()).status_code == 403
    # 12-21 사용자 지시: 배정되지 않은 오디터도 사전심사를 보고 확정할 수 있다.
    for path in (f"/pe/cases/{cid}", f"/cases/{cid}/documents"):
        assert client.get(path, headers=actors["auditor"]["headers"]).status_code == 200, path
    assert client.get(f"/pe/cases/{cid}", headers=actors["auditor"]["headers"]).json()["can_finalize"]
    assert cid in [c["case_id"] for c in client.get("/pe/cases", headers=actors["auditor"]["headers"]).json()["items"]]
    with SessionLocal() as db:
        c = db.get(models.CaseApplication, cid)
        m.sm.record_event(db, c, c.status, c.status, "ops.auditor_assigned", "admin", actors["admin"]["uid"],
                          {"auditor_id": actors["auditor"]["uid"], "auditor_name": actors["auditor"]["username"]}); db.commit()
    assert client.get(f"/cases/{cid}/documents", headers=actors["reviewer"]["headers"]).status_code == 200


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
    assert draft["recommendation"] == "ready"
    with SessionLocal() as db:
        assert before == {d.document_id: d.fields for d in db.query(models.DocumentAsset).filter_by(case_id=cid)}


def test_every_auditor_has_edition_access(client, actors):
    """12-21 사용자 지시: 배정·공동배정과 상관없이 오디터 모두가 사전심사를 보고 확인한다."""
    cid = create(client, actors); did = documents(cid); submit(client, actors, cid)
    with SessionLocal() as db:
        db.add(models.CaseAuditor(case_id=cid, user_id=actors["co"]["uid"], role="co")); db.commit()
    assert cid in [c["case_id"] for c in client.get("/pe/cases", headers=actors["co"]["headers"]).json()["items"]]
    for path in (f"/pe/cases/{cid}", f"/cases/{cid}/documents"):
        assert client.get(path, headers=actors["co"]["headers"]).status_code == 200, path
    assert client.get(f"/pe/cases/{cid}", headers=actors["co"]["headers"]).json()["can_finalize"]
    assert did


def test_main_app_keeps_assignment_rule_for_auditors(client, actors, monkeypatch):
    """사전심사판이 꺼진 본 앱에서는 배정되지 않은 오디터가 여전히 막힌다."""
    cid = create(client, actors); documents(cid); submit(client, actors, cid)
    monkeypatch.delenv("GLHAC_EDITION")
    assert client.get(f"/cases/{cid}/documents", headers=actors["auditor"]["headers"]).status_code == 403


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


@pytest.fixture
def intake_fallback(monkeypatch):
    """Use real parsers and storage with no AI provider or external ZIP lookup."""
    monkeypatch.setattr(m.ai_local, "provider", lambda *a, **kw: "none")
    monkeypatch.setattr(m.ai_local, "llm_json", lambda *a, **kw: {"error": "LLM_UNAVAILABLE"})
    monkeypatch.setattr(m.intake, "_ZIP_LOOKUP", False)
    return Path(__file__).parent / "fixtures" / "preassess_intake"


def account_only_case(client, actors):
    with SessionLocal() as db:
        db.get(models.Org, actors["applicant"]["org_id"]).name = "My Company"
        db.commit()
    response = client.post("/pe/cases", headers=actors["applicant"]["headers"], json={})
    assert response.status_code == 200, response.text
    return response.json()["case_id"]


def test_intake_demo_samples_fallback_receipt_and_ko_mail(
        client, actors, intake_fallback, intake_mail, tmp_path):
    cid = account_only_case(client, actors)
    for filename in ("NIB_PT_Contoh.pdf", "daftar_bahan.xlsx", "sertifikat_halal_gelatin.xlsx"):
        source = "daftar_bahan.xlsx" if filename == "sertifikat_halal_gelatin.xlsx" else filename
        upload_and_parse(client, actors, cid, (intake_fallback / source).read_bytes(), filename=filename)
    response = client.post(f"/cases/{cid}/intake-zip-stream", headers=actors["applicant"]["headers"],
        json={"zip_b64": base64.b64encode((intake_fallback / "서류모음.zip").read_bytes()).decode()})
    assert response.status_code == 200 and '"type": "error"' not in response.text, response.text
    response = client.post(f"/cases/{cid}/documents", headers=actors["applicant"]["headers"],
        json={"filename": "공정영상.mp4", "doc_type": "process_flow",
              "file_b64": base64.b64encode((intake_fallback / "공정영상.mp4").read_bytes()).decode()})
    assert response.status_code == 200, response.text
    with SessionLocal() as db:
        c = db.get(models.CaseApplication, cid)
        assert c.company_name == db.get(models.Org, c.org_id).name == "PT CONTOH HALAL INDONESIA"
        assert (c.nib, c.address, c.responsible_person) == (
            "9120001234567", "Jl. Sudirman No. 10, Jakarta Selatan", "Budi Santoso")
        nib = db.query(models.DocumentAsset).filter_by(case_id=cid, filename="NIB_PT_Contoh.pdf").one()
        assert nib.fields["_field_meta"]["company_name"]["source"] == "fallback"
        before = {d.document_id: copy.deepcopy(d.fields) for d in pe._documents(db, cid)}
        material_before = {r.material_id: (r.cert, r.cert_no, r.screen_result, r.evidence_provided)
                           for r in m.sm.materials(db, cid)}
    assert submit(client, actors, cid).status_code == 200
    draft = events(cid, "pe.draft")[-1]
    expected = {"Gula Pasir": ["ID00110012345"], "Tepung Terigu": ["ID00110054321"],
                "Perisa Vanila": ["LPPOM-0012"], "Gelatin": []}
    for lang in ("ko", "en", "id"):
        check = public_intake(client, actors, cid, lang)["intake_check"]
        registered = check["materials"]["registered"]
        assert len(registered) == 4
        assert {row["name"]: row["certificate_numbers"] for row in registered} == expected
        assert {row["name"] for row in registered if not row["certificate_linked"]} == {"Gelatin"}
        assert check["materials"]["needs_confirmation"] == []
        assert check["materials"]["reviewer_confirmation_count"] > 0
        assert check["facility_evidence"]["status"] == "alternative"
        assert "factory_registration" not in {row["doc_type"] for row in check["missing"]}
        assert len(check["missing"]) == 2 and len(check["actions"]) == 3
        assert [row["code"] for row in check["actions"]] == ["missing_document"] * 2 + ["material_evidence"]
        assert check["actions"][-1]["text"] == pe._dictionary()[lang]["intake_action_certificates"].format(names="Gelatin")
        assert all("document_id" not in row for row in registered)
        assert_receipt_only(check)
    section = draft["sections"]["materials"]
    assert {row["name"]: row.get("certificate_numbers", []) for row in section["materials"]} == expected
    suspects = section["suspect_candidates"]
    assert {"Germany", "ID00110012345", "PT Sugar Labs"} <= {row["value"] for row in suspects}
    assert len({row["document_id"] for row in suspects if row["value"] == "Germany"}) == 1
    assert any(row["status"] == "duplicate" for row in check["documents"])
    assert len(intake_mail) == 1
    mail = intake_mail[0]
    assert "3. 다음 원재료의 공급사 할랄인증서를 올려 주세요" in mail["text"]
    assert "   - Gelatin |" in mail["text"] and "Gelatin" in mail["markup"]
    assert "4. " not in mail["text"]
    actions_text = mail["text"].split("[해야 할 일]", 1)[1].split("[제출 서류 현황]", 1)[0]
    assert all(value not in actions_text for value in ("Germany", "ID00110012345", "Gula Pasir", "원산지로 보임"))
    (tmp_path / "intake_mail_ko.txt").write_text(mail["subject"] + "\n\n" + mail["text"] + "\n", encoding="utf-8")
    with SessionLocal() as db:
        assert before == {d.document_id: d.fields for d in pe._documents(db, cid)}
        assert material_before == {r.material_id: (r.cert, r.cert_no, r.screen_result, r.evidence_provided)
                                   for r in m.sm.materials(db, cid)}


@pytest.mark.parametrize("edition_on", [True, False])
@pytest.mark.parametrize("identity", ["empty", "company", "nib", "org", "history"])
def test_first_nib_without_company_requires_empty_identity_and_no_history(
        client, actors, intake_fallback, monkeypatch, edition_on, identity):
    cid = account_only_case(client, actors)
    nib, old_nib = str(uuid.uuid4().int)[:13], str(uuid.uuid4().int)[:13]
    with fitz.open() as pdf:
        pdf.new_page().insert_text((50, 60), f"NOMOR INDUK BERUSAHA: {nib}\n", fontsize=10)
        raw = pdf.tobytes()
    with SessionLocal() as db:
        c = db.get(models.CaseApplication, cid)
        org = db.get(models.Org, c.org_id)
        if identity == "company": c.company_name = "Existing Company"
        if identity == "org": org.name = "Existing Organization"
        if identity == "nib": c.nib = old_nib
        if identity == "history":
            other = models.CaseApplication(org_id=c.org_id, company_name="My Company")
            db.add(other); db.flush()
            db.add(models.DocumentAsset(case_id=other.case_id, filename="earlier.pdf", doc_type="nib_business_license",
                fields={"_autofill": {"changes": {"nib": {"field": "nib", "scope": "case",
                    "value": "9120001234888", "status": "reverted"}}}}))
        db.commit()
        before_name, before_org, before_nib = c.company_name, org.name, c.nib
    if not edition_on: monkeypatch.delenv("GLHAC_EDITION")
    did = upload_and_parse(client, actors, cid, raw, filename="NIB_without_company.pdf")
    with SessionLocal() as db:
        c = db.get(models.CaseApplication, cid)
        assert c.company_name == before_name and db.get(models.Org, c.org_id).name == before_org
        allowed = edition_on and identity == "empty"
        assert c.nib == (nib if allowed else before_nib)
        assert not c.address and not c.responsible_person
        meta = db.get(models.DocumentAsset, did).fields["_autofill"]
        assert bool(meta["applied"].get("nib")) == allowed
    if edition_on:
        assert public_intake(client, actors, cid)["company_name_pending"] == (identity != "company")


def test_sample_nib_fallback_preserves_existing_real_identity(client, actors, intake_fallback):
    cid = account_only_case(client, actors)
    with SessionLocal() as db:
        c = db.get(models.CaseApplication, cid)
        c.company_name = "Existing Company"; c.nib = "9120001234999"
        db.get(models.Org, c.org_id).name = "Existing Company"; db.commit()
    did = upload_and_parse(client, actors, cid, (intake_fallback / "NIB_PT_Contoh.pdf").read_bytes())
    with SessionLocal() as db:
        c = db.get(models.CaseApplication, cid)
        assert c.company_name == db.get(models.Org, c.org_id).name == "Existing Company"
        assert c.nib == "9120001234999" and not c.address and not c.responsible_person
        assert {row["reason"] for row in db.get(models.DocumentAsset, did).fields["_autofill"]["conflicts"]} == {"nib_conflict"}


@pytest.mark.parametrize("label", ["Nama Pelaku Usaha", "Nama Perusahaan", "Nama Badan Usaha"])
@pytest.mark.parametrize("address_label", ["Alamat Kantor", "Alamat"])
def test_standard_nib_labels_in_both_fallback_entrypoints(intake_fallback, label, address_label):
    text = (f"NOMOR INDUK BERUSAHA: 9120001234567\n{label}: PT CONTOH HALAL INDONESIA\n"
            f"{address_label}: Jl. Sudirman No. 10, Jakarta Selatan\nPenanggung Jawab: Budi Santoso\n")
    expected = {"nib": "9120001234567", "company_name": "PT CONTOH HALAL INDONESIA",
                "address": "Jl. Sudirman No. 10, Jakarta Selatan", "responsible_person": "Budi Santoso"}
    for result in (m.intake.classify("NIB.pdf", text),
                   m.intake.parse_typed_text("nib_business_license", "NIB.pdf", text)):
        assert {key: result["fields"].get(key) for key in expected} == expected


@pytest.mark.parametrize("label", ["상호", "법인명(단체명)"])
def test_korean_registration_labels_in_fallback(intake_fallback, label):
    text = f"사업자등록증\n사업자등록번호: 123-45-67890\n{label}: 예시식품\n대표자: 홍길동\n사업장 소재지: 서울시 중구\n"
    expected = {"nib": "123-45-67890", "company_name": "예시식품", "responsible_person": "홍길동", "address": "서울시 중구"}
    for result in (m.intake.classify("사업자등록증.pdf", text),
                   m.intake.parse_typed_text("nib_business_license", "사업자등록증.pdf", text)):
        assert {key: result["fields"].get(key) for key in expected} == expected


@pytest.mark.parametrize("entrypoint", ["classify", "parse_typed_text"])
def test_nib_fallback_preserves_existing_extraction_and_adds_only_missing_labels(intake_fallback, monkeypatch, entrypoint):
    text = ("NOMOR INDUK BERUSAHA: 9120001234567\nNama Pelaku Usaha: PT NEW COMPANY\n"
            "Alamat Kantor: New Address\nPenanggung Jawab: New Person\n")
    existing = {"nib": "9120001234567", "company_name": "Existing Company", "address": "Existing Address",
                "responsible_person": "", "business_type": "Existing Business"}
    monkeypatch.setattr(m.intake, "_" + entrypoint if entrypoint != "classify" else "_classify_text",
                        lambda *a, **kw: {"doc_type": "nib_business_license", "fields": copy.deepcopy(existing)})
    args = ("NIB.pdf", text) if entrypoint == "classify" else ("nib_business_license", "NIB.pdf", text)
    fields = getattr(m.intake, entrypoint)(*args)["fields"]
    # A successful partial extraction keeps its original approval boundary.
    assert {key: fields[key] for key in existing} == existing
    assert m._parse_biz_doc("Nama Perusahaan: Existing Company\n" + text) == {
        "nib": "9120001234567", "company_name": "Existing Company",
        "address": "New Address", "responsible_person": "New Person"}
    assert m._parse_biz_doc("Nama Perusahaan: Existing Company\nNama Pimpinan: Existing Person\n"
                            "Alamat Perusahaan: Existing Address\n" + text) == {
        "nib": "9120001234567", "company_name": "Existing Company",
        "address": "Existing Address", "responsible_person": "Existing Person"}


def test_intake_normalized_names_deduplicate_and_keep_staff_sources(client, actors, intake_mail):
    cid = create(client, actors); documents(cid)
    with SessionLocal() as db:
        c = db.get(models.CaseApplication, cid)
        water = db.query(models.Material).filter_by(case_id=cid).one()
        water.cert_no = "CERT-WATER"
        fields = {"_material_pending": [{"value": "  WATER  "}, {"value": "New Material"},
                   {"value": "Gelatin"}, {"value": "Germany", "suspect": "country"},
                   {"value": "Column value", "suspect": "non_name_column"}],
                  "_material_cert_mentions": [{"name": "New Material", "value": "HC-4455"}]}
        sources = [models.DocumentAsset(case_id=cid, filename=f"materials-{i}.xlsx", doc_type="material_list",
                       confidence=.99, text_full="Stored candidates", fields=copy.deepcopy(fields)) for i in range(2)]
        sources[1].fields["_material_pending"][1]["value"] = "new-material"
        sources[1].fields["_material_pending"][2]["value"] = "GELATIN"
        sources[1].fields["_material_pending"][3]["value"] = "GERMANY"
        db.add_all(sources); db.commit()
        original = {doc.document_id: copy.deepcopy(doc.fields) for doc in sources}
        docs = pe._documents(db, cid)
        shared = pe._intake_sources(db, c, docs)
        check = pe._intake_check(db, c, "ko", sources=shared)
        draft = pe._build_draft(db, c, docs, sources=shared)
        registered, pending = check["materials"]["registered"], check["materials"]["needs_confirmation"]
        assert len(registered) == 1 and registered[0]["certificate_numbers"] == ["CERT-WATER"]
        assert len(pending) == 2 and {m.intake._norm_key(row["name"]) for row in pending} == {"newmaterial", "gelatin"}
        assert next(row for row in pending if m.intake._norm_key(row["name"]) == "newmaterial")["certificate_numbers"] == ["HC-4455"]
        assert all("document_id" not in row for row in registered + pending)
        assert check["materials"]["reviewer_confirmation_count"] == 3
        evidence = [action for action in check["actions"] if action["code"] == "material_evidence"]
        assert len(evidence) == 1 and evidence[0]["text"].lower().endswith("gelatin")
        assert all("germany" not in row["text"].lower() and "Column value" not in row["text"] for row in check["actions"])
        assert len([row for row in draft["sections"]["materials"]["suspect_candidates"]
                    if str(row["value"]).lower() == "germany"]) == 2
        assert original == {doc.document_id: doc.fields for doc in sources}
        assert draft["sections"]["materials"]["materials"][0]["certificate_numbers"] == ["CERT-WATER"]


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


# Synthetic excerpts: the NTS notice precedes the title in PDF extraction order.
KOREAN_REGISTRATION = """국세청 증명 원본 확인 안내
발급번호 또는 바코드로 확인할 수 있습니다.
Forgery detection is available through Hometax.
민원사무처리규정 서식
사업자등록증명
Certificate of Business Registration
상 호 (법 인 명): 주식회사질경이
사업자 등록 번호: 264-81-15047
대표자: 최원석
개업연월일: 2010년 1월 1일
사업장 소재지: 서울시 서초구 테스트로 10
법인등록번호: 110111-1234567
"""
KOREAN_REGISTRATION_FIELDS = {"company_name": "주식회사질경이", "nib": "264-81-15047"}


@pytest.mark.parametrize("title", ["사업자등록증명", "사업자등록증", "사 업 자 등 록 증"])
def test_korean_registration_after_notice_is_confirmed_from_body(title, monkeypatch):
    monkeypatch.setenv("GLHAC_EDITION", "preassess")
    text = KOREAN_REGISTRATION.replace("사업자등록증명", title)
    assert m.intake.refine_doctype_reason("", None, text)[0] == "nib_business_license"
    assert m.intake.autofill_value_in_text("company_name", "주식회사질경이", text)
    assert m.intake.autofill_value_in_text("nib", "264-81-15047", text)


@pytest.fixture
def late_registration(client, actors):
    response = client.post("/auth/register", json={"username": "late-" + uuid.uuid4().hex[:12],
        "password": "Late-test-123!", "company_email": "late@example.com", "email_consent": True})
    assert response.status_code == 200, response.text
    headers = {"Authorization": "Bearer " + response.json()["token"]}
    response = client.post("/pe/cases", headers=headers, json={})
    assert response.status_code == 200, response.text
    cid = response.json()["case_id"]
    with SessionLocal() as db:
        case = db.get(models.CaseApplication, cid)
        assert case.company_name == db.get(models.Org, case.org_id).name == "My Company"
        doc = models.DocumentAsset(case_id=cid, filename="사업자등록증.pdf", doc_type="nib_business_license",
            text_full=KOREAN_REGISTRATION, confidence=.9, fields={})
        db.add(doc); db.flush()
        assert m._apply_owned_autofill(db, case, doc) == {"skipped": "no_nib"}
        # Extraction completes after that first attempt; verification does not extract fields.
        doc.fields = copy.deepcopy(KOREAN_REGISTRATION_FIELDS)
        db.commit()
        did = doc.document_id
    yield cid, did, headers
    with SessionLocal() as db:
        db.get(models.CaseApplication, cid).nib = None
        db.commit()


@pytest.mark.parametrize("edition", [True, False])
@pytest.mark.parametrize("verdict", ["ok", "warn", "fail"])
def test_late_registration_is_applied_after_verification_only_in_edition(late_registration, monkeypatch, edition, verdict):
    cid, did, _ = late_registration
    if not edition:
        monkeypatch.delenv("GLHAC_EDITION")
    monkeypatch.setattr(m.intake, "verify_extraction", lambda *a: {
        "verdict": verdict, "doc_type_ok": True, "field_issues": [], "summary": "Checked"})
    with SessionLocal() as db:
        case, doc = db.get(models.CaseApplication, cid), db.get(models.DocumentAsset, did)
        m._verify_doc(db, doc, case)
        expected = edition and verdict != "fail"
        assert case.company_name == ("주식회사질경이" if expected else "My Company")
        assert case.nib == ("264-81-15047" if expected else None)
        assert db.get(models.Org, case.org_id).name == case.company_name
        if expected:
            before = copy.deepcopy(doc.fields["_autofill"])
            m._verify_doc(db, doc, case)
            assert doc.fields["_autofill"] == before


@pytest.mark.parametrize("guard", [None, "real_name", "verify_fail", "verify_missing", "verify_unknown", "number_conflict"])
def test_submit_recovers_registration_only_for_pending_company(client, late_registration, guard):
    cid, did, headers = late_registration
    with SessionLocal() as db:
        case, doc = db.get(models.CaseApplication, cid), db.get(models.DocumentAsset, did)
        if guard != "verify_missing":
            doc.fields = {**doc.fields, "_verify": {"verdict": "unknown" if guard == "verify_unknown" else "ok"}}
        if guard == "real_name":
            case.company_name = "Existing Company"
        elif guard == "verify_fail":
            doc.fields = {**doc.fields, "_verify": {"verdict": "fail"}}
        elif guard == "number_conflict":
            case.nib = "123-45-67890"
        db.commit()
    for _ in range(2):
        response = client.post(f"/pe/cases/{cid}/submit", headers=headers, json={})
        assert response.status_code == 200, response.text
        with SessionLocal() as db:
            case, doc = db.get(models.CaseApplication, cid), db.get(models.DocumentAsset, did)
            assert case.company_name == ("Existing Company" if guard == "real_name" else
                                         "My Company" if guard else "주식회사질경이")
            assert case.nib == ("123-45-67890" if guard == "number_conflict" else None if guard else "264-81-15047")
            if guard == "number_conflict":
                assert any(row["reason"] == "nib_conflict" for row in doc.fields["_autofill"]["conflicts"])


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


def registration_pdf(fields):
    text = ("NOMOR INDUK BERUSAHA (NIB)\nNama Perusahaan: " + fields["company_name"] +
            "\nNIB: " + fields["nib"] + "\nAlamat: " + fields["address"])
    with fitz.open() as pdf:
        pdf.new_page().insert_text((50, 60), text, fontsize=10)
        return pdf.tobytes()


@pytest.mark.parametrize("name", ["Demo Foods", "Test Kitchen"])
@pytest.mark.parametrize("edition_on", [True, False])
def test_real_demo_test_name_establishes_ownership_without_seeded_nib(
        client, actors, registration_extract, monkeypatch, name, edition_on):
    state, _ = registration_extract
    state["fields"]["company_name"] = name
    with SessionLocal() as db:
        db.get(models.Org, actors["applicant"]["org_id"]).name = "My Company"
        db.commit()
    response = client.post("/pe/cases", headers=actors["applicant"]["headers"], json={"company_name": name})
    assert response.status_code == 200, response.text
    cid = response.json()["case_id"]
    with SessionLocal() as db:
        assert db.get(models.CaseApplication, cid).nib is None
    if not edition_on:
        monkeypatch.delenv("GLHAC_EDITION")
    did = upload_and_parse(client, actors, cid, registration_pdf(state["fields"]))
    with SessionLocal() as db:
        c = db.get(models.CaseApplication, cid)
        assert c.company_name == name
        assert c.nib == (state["fields"]["nib"] if edition_on else None)
        assert c.address == (state["fields"]["address"] if edition_on else None)
        conflicts = db.get(models.DocumentAsset, did).fields["_autofill"]["conflicts"]
        assert not conflicts if edition_on else any(row["reason"] == "ownership_unconfirmed" for row in conflicts)


@pytest.mark.parametrize("name", ["Demo Foods", "Test Kitchen"])
@pytest.mark.parametrize("org_name", ["", "My Company"])
def test_first_real_name_connects_factory_rejects_other_company_and_allows_next_case(
        client, actors, registration_extract, name, org_name):
    state, _ = registration_extract
    state["fields"]["company_name"] = name
    registration = copy.deepcopy(state)
    raw = registration_pdf(state["fields"])
    with SessionLocal() as db:
        db.get(models.Org, actors["applicant"]["org_id"]).name = org_name
        db.commit()
    response = client.post("/pe/cases", headers=actors["applicant"]["headers"], json={"company_name": ""})
    assert response.status_code == 200, response.text
    cid = response.json()["case_id"]
    did = upload_and_parse(client, actors, cid, raw)
    with SessionLocal() as db:
        c = db.get(models.CaseApplication, cid)
        assert c.company_name == db.get(models.Org, c.org_id).name == name
        assert c.nib == registration["fields"]["nib"]
        assert db.get(models.DocumentAsset, did).fields["_autofill"]["changes"]["company_name"]["pe_org_name_before"] == org_name
    state.update(doc_type="factory_registration", fields={"company_name": name,
        "factory_reg_no": "FACTORY-100", "factory_address": "Jl. Pabrik Kami 1, Bogor"})
    def factory_pdf(company):
        with fitz.open() as pdf:
            pdf.new_page().insert_text((50, 60), f"FACTORY REGISTRATION\nCompany: {company}\n"
                "Registration: FACTORY-100\nAddress: Jl. Pabrik Kami 1, Bogor", fontsize=10)
            return pdf.tobytes()
    upload_and_parse(client, actors, cid, factory_pdf(name), filename="factory.pdf")
    with SessionLocal() as db:
        c = db.get(models.CaseApplication, cid)
        facility_ids = list(c.facility_ids or [])
        assert len(facility_ids) == 1
        assert db.get(models.Facility, facility_ids[0]).name == name
        assert c.factory_reg_no == "FACTORY-100"
    # A different field value ensures an ownership conflict must be reported.
    state["fields"].update(company_name="Other Foods", factory_address="Jl. Other 2, Bogor")
    foreign = upload_and_parse(client, actors, cid, factory_pdf("Other Foods"), filename="other-factory.pdf")
    with SessionLocal() as db:
        c = db.get(models.CaseApplication, cid)
        assert c.facility_ids == facility_ids and c.factory_address == "Jl. Pabrik Kami 1, Bogor"
        assert any(row["reason"] == "company_conflict" for row in
                   db.get(models.DocumentAsset, foreign).fields["_autofill"]["conflicts"])
    # The accepted identity is inherited by a reassessment after staff finalizes
    # this application; a second active application is no longer permitted.
    assert client.post("/pe/cases", headers=actors["applicant"]["headers"], json={}).status_code == 409
    assert submit(client, actors, cid).status_code == 200
    assert client.post(f"/pe/cases/{cid}/finalize", headers=actors["reviewer"]["headers"], json=finalize_body()).status_code == 200
    response = client.post("/pe/cases", headers=actors["applicant"]["headers"], json={"company_name": ""})
    assert response.status_code == 200, response.text
    second_id = response.json()["case_id"]
    state.update(registration)
    upload_and_parse(client, actors, second_id, raw)
    with SessionLocal() as db:
        second = db.get(models.CaseApplication, second_id)
        assert second.company_name == name and second.nib == registration["fields"]["nib"]


@pytest.mark.parametrize("with_registration", [False, True])
def test_submit_without_registration_is_allowed_and_marks_document_draft(client, actors, with_registration):
    cid = create(client, actors); documents(cid)
    if with_registration:
        with SessionLocal() as db:
            db.add(models.DocumentAsset(case_id=cid, filename="registration.pdf", doc_type="nib_business_license",
                confidence=.99, text_full="Business registration", fields={})); db.commit()
    assert submit(client, actors, cid).status_code == 200
    draft = events(cid, "pe.draft")[-1]
    assert draft["sections"]["documents"]["ok"] is True
    assert draft["sections"]["documents"]["review_required"] is not with_registration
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
        # Only an actual source upload/change triggers the applicant warning.
        doc = db.get(models.DocumentAsset, did); doc.file_hash = "changed-source-bytes"; db.commit()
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


def test_draft_groups_suspects_excludes_blank_and_cleans_process_delimiters(client, actors):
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
    assert suspects == dict(zip(values[:6], ["country", "country", "company", "company", "certificate", "certificate"]))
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
def test_draft_pdf_excludes_null_and_blank_suspects(client, actors, lang):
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
        assert pe._dictionary()[lang]["empty_value"] not in text
        assert "None" not in text and "- · " not in text and "12345" in text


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
        assert required == [key for key in m.intake.REQUIRED_DOCS if key != "sjph_manual"]
        assert not set(types) & {"logistics_scope", "warehouse_layout", "vehicle_list", "cleaning_sop"}
        assert {"material_list", "product_list", "halal_certificate"} <= set(types)
    else:
        assert required == [key for key in m.intake.logistics_required_docs(scope) if key != "sjph_manual"]
        assert set(required) <= set(types)
        assert not set(types) & {"material_list", "product_list", "factory_registration"}
        if scope: assert "warehouse_layout" not in types


@pytest.mark.parametrize("lang", ["ko", "en", "id"])
def test_preassess_requires_factory_but_never_requests_sjph(client, actors, lang):
    cid = create(client, actors); documents(cid)
    detail = client.get(f"/pe/cases/{cid}?lang={lang}", headers=actors["applicant"]["headers"]).json()
    assert "sjph_manual" not in detail["required_doc_types"]
    assert "sjph_manual" not in detail["request_doc_types"]
    assert "factory_registration" in detail["required_doc_types"]
    with SessionLocal() as db:
        check = pe._intake_check(db, db.get(models.CaseApplication, cid), lang)
    assert "sjph_manual" not in {row["doc_type"] for row in check["missing"]}
    assert "factory_registration" in {row["doc_type"] for row in check["missing"]}
    assert "sjph_manual" not in {row.get("doc_type") for row in check["actions"]}
    _, body, markup = pe._intake_mail(cid, check)
    for content in (body, markup):
        assert pe._doc_label("sjph_manual", lang) not in content
        assert pe._doc_label("factory_registration", lang) in content


def test_main_required_documents_and_empty_intake_keep_origin_contract(monkeypatch):
    monkeypatch.delenv("GLHAC_EDITION", raising=False)
    # origin/main 1c99df6, product/reguler/Korea requirements and empty intake result.
    expected = ["nib_business_license", "factory_registration", "product_list", "process_flow",
                "material_list", "halal_certificate", "sjph_manual"]
    assert m.intake.doc_requirements("reguler", "KR", False)["required"] == expected
    result = m.intake.intake_zip(b"", files=[])
    assert [row["doc_type"] for row in result["checklist"]] == expected
    assert result["missing"] == [m.intake.DOC_KO[key] for key in expected]
    assert result["complete"] is False
    for lang, label in (("ko", "공장등록증"), ("en", "Factory registration"), ("id", "Registrasi pabrik")):
        assert pe._doc_label("factory_registration", lang) == pe._dictionary()[lang]["production_facility_evidence"]
        assert m._intake_doc_names(lang)["factory_registration"] == label


@pytest.mark.parametrize("owner", ["matched", "alias", "other", "pending"])
def test_form12_autofill_keeps_ownership_and_existing_values(client, actors, owner):
    cid = create(client, actors)
    text = ("(Form.1) Client Intake Form 고객 접수 양식\n"
            "Client Organization / Company Name 고객 기관/회사 이름\nJILGYUNGYI CO., LTD.\n"
            "Client Name 고객 이름\nCHOI WON SEOG\nEmail Address 메일 주소\nform@example.test\n"
            "Office Phone 사무실 전화번호\n+82-2-1234-5678\nCell Phone 핸드폰 전화번호\n+82-10-1234-5678\n"
            "Address 회사 주소\n10 Test Road, Seoul\nPerson In Charge (PIC) Name 담당자 이름\nPARK TEST\n"
            "Contact Person (CP) Name 업무담당자 이름\nLEE TEST\nRegistration Type 등록유형\nCosmetic\n"
            "Product Type 제품유형\nCosmetic\nTotal Employee 총 직원 수\n39\n"
            "(Form.2) Facility Data Form 시설 데이터 양식\nManufacturer Name 제조업체 이름\n"
            "JILGYUNGYI CO., LTD.\nManufacturer Address 제조업체 주소\n20 Factory Road\n")
    with SessionLocal() as db:
        case = db.get(models.CaseApplication, cid)
        case.company_name = {"matched": "JILGYUNGYI CO., LTD.", "alias": "주식회사질경이",
                             "other": "Another Company", "pending": "My Company"}[owner]
        if owner == "alias":
            case.profile_ext = {"company_name_en": "JILGYUNGYI CO., LTD."}
        db.get(models.Org, case.org_id).name = case.company_name
        case.email = "manual@example.test"
        # Mimic deterministic extraction; the integration must enforce ownership independently.
        fields = {"company_name": "JILGYUNGYI CO., LTD.", "responsible_person": "CHOI WON SEOG",
            "office_phone": "+82-2-1234-5678", "phone": "+82-10-1234-5678",
            "email": "form@example.test", "address": "10 Test Road, Seoul", "pic_name": "PARK TEST",
            "cp_name": "LEE TEST", "registration_type": "Cosmetic", "product_type": "Cosmetic",
            "employee_count": "39", "factory_company_name": "JILGYUNGYI CO., LTD.", "factory_address": "20 Factory Road"}
        doc = models.DocumentAsset(case_id=cid, filename="fORM 1 -2.docx", doc_type="application_form",
            text_full=text, confidence=.99, fields=fields)
        db.add(doc); db.commit()
        m._apply_owned_autofill(db, case, doc); db.commit()
        m._verify_doc(db, doc, case)
        assert case.email == "manual@example.test"
        if owner in ("matched", "alias"):
            assert case.address == "10 Test Road, Seoul" and case.factory_address == "20 Factory Road"
            assert case.responsible_person == "CHOI WON SEOG"
            assert case.profile_ext["office_phone"] == "+82-2-1234-5678" and case.phone == "+82-10-1234-5678"
            assert case.profile_ext["pic_name"] == "PARK TEST" and case.profile_ext["cp_name"] == "LEE TEST"
            assert case.profile_ext["registration_type"] == case.profile_ext["product_type"] == "Cosmetic"
            assert case.profile_ext["total_employee"] == "39"
            assert any(row["field"] == "email" and row["reason"] == "value_conflict"
                       for row in doc.fields["_autofill"]["conflicts"])
        else:
            assert case.address is None and case.factory_address is None
            assert not (case.profile_ext or {}).get("pic_name")
            assert doc.fields["_autofill"]["conflicts"]


def test_form12_foreign_factory_stays_pending(client, actors):
    cid = create(client, actors)
    with SessionLocal() as db:
        case = db.get(models.CaseApplication, cid)
        case.company_name = "Applicant Co"
        text = ("(Form.1) Client Intake Form\nClient Organization / Company Name\nApplicant Co\n"
                "Address\nApplicant Road\n(Form.2) Facility Data Form\nManufacturer Name\nForeign Co\n"
                "Manufacturer Address\nForeign Road\n")
        fields = m.intake.classify("form.docx", text)["fields"]
        doc = models.DocumentAsset(case_id=cid, filename="form.docx", doc_type="application_form",
                                   text_full=text, fields=fields, confidence=.99)
        db.add(doc); db.commit()
        m._apply_owned_autofill(db, case, doc); db.commit()
        assert case.address == "Applicant Road" and case.factory_address is None
        assert any(row["field"] == "factory_address" and row["reason"] == "company_conflict"
                   for row in doc.fields["_autofill"]["conflicts"])


@pytest.mark.parametrize("lang", ["ko", "en", "id"])
def test_unknown_files_and_photos_need_staff_review_not_reupload(client, actors, lang):
    cid = create(client, actors)
    with SessionLocal() as db:
        case = db.get(models.CaseApplication, cid)
        docs = [models.DocumentAsset(case_id=cid, filename=name, doc_type=kind, text_full=text,
            confidence=confidence, fields={}) for name, kind, text, confidence in [
                ("unclassified.pdf", "other", "Readable unknown", .2),
                ("JilGyungYi Pro.jpg", "product_photo", "Product", .3),
                ("empty.pdf", "other", "", 0)]]
        db.add_all(docs); db.commit()
        check = pe._intake_check(db, case, lang)
        actions = {row.get("document_id") for row in check["actions"]}
        assert docs[0].document_id not in actions and docs[1].document_id not in actions
        assert docs[2].document_id in actions
        assert {row["filename"]: row["status"] for row in check["documents"]} == {
            "unclassified.pdf": "unrecognized", "JilGyungYi Pro.jpg": "attached", "empty.pdf": "unreadable"}
        assert check["documents"][1]["status_label"] == pe._dictionary()[lang]["intake_doc_photo_review"]
        draft = pe._build_draft(db, case, docs)
        assert any(row.get("document_id") == docs[0].document_id and row["code"] == "UNRECOGNIZED_DOCUMENT"
                   for row in draft["sections"]["documents"]["grounds"])
        _, body, markup = pe._intake_mail(cid, check)
        request_lines = "\n".join(line for line in body.splitlines() if line[:1].isdigit())
        assert "unclassified.pdf" not in request_lines and "JilGyungYi Pro.jpg" not in request_lines
        assert "empty.pdf" in request_lines
        assert pe._dictionary()[lang]["intake_mail_staff"] in markup


@pytest.mark.parametrize("photo_first", [False, True])
def test_product_photo_links_by_filename_in_either_upload_order(client, actors, photo_first):
    cid = create(client, actors)
    with SessionLocal() as db:
        case = db.get(models.CaseApplication, cid)
        photo = models.DocumentAsset(case_id=cid, filename="JilGyungYi Pro.jpg", doc_type="product_photo",
            text_full="역X3", fields={}, confidence=.3)
        db.add(photo); db.commit()
        if photo_first:
            m._apply_agg_to_case(db, case, {"products": [], "materials": [], "pending": []}, documents=[photo])
            assert photo.product_id is None
        catalog = models.DocumentAsset(case_id=cid, filename="products.txt", doc_type="product_list", confidence=.99,
            text_full="Product list\nJilGyungYi Pro", fields={"product_names": ["JilGyungYi Pro"],
                                                             "_sources": {"product_names": "structural"}})
        db.add(catalog); db.commit()
        m._apply_agg_to_case(db, case, {"products": ["JilGyungYi Pro"], "materials": [], "pending": []}, documents=[catalog])
        if not photo_first:
            m._apply_agg_to_case(db, case, {"products": [], "materials": [], "pending": []}, documents=[photo])
        db.commit()
        product = db.query(models.Product).filter_by(case_id=cid).one()
        assert photo.product_id == product.product_id


@pytest.mark.parametrize("text", ["", "역X3 70091X 2262"])
def test_sparse_photo_upload_and_reprocess_uses_photo_status(client, actors, monkeypatch, text):
    from PIL import Image
    buf = BytesIO(); Image.new("RGB", (16, 16), "white").save(buf, format="JPEG")
    cid = create(client, actors)
    monkeypatch.setattr(m.intake, "parse_file", lambda *a, **k: m.intake._ParsedText(text, {}))
    def no_llm(*a, **k):
        raise AssertionError("A sparse photograph must not call the text LLM")
    monkeypatch.setattr(m.intake.ai_local, "llm_json", no_llm)
    response = client.post(f"/cases/{cid}/documents", headers=actors["applicant"]["headers"],
        json={"filename": "JilGyungYi Pro.jpg", "file_b64": base64.b64encode(buf.getvalue()).decode()})
    assert response.status_code == 200, response.text
    with SessionLocal() as db:
        case = db.get(models.CaseApplication, cid)
        doc = db.query(models.DocumentAsset).filter_by(case_id=cid).one()
        result = m._reprocess_doc(db, doc, case)
        if text:
            assert result["doc_type"] == "product_photo" and result["confidence"] == .3
            assert not result["fields"].get("_empty")
            assert pe._document_data(doc, "ko")["status"] == "attached"
            before = copy.deepcopy(doc.fields)
            m._verify_doc(db, doc, case)
            assert doc.fields == before
        else:
            assert result["confidence"] == 0 and result["fields"]["_empty"]
            assert pe._document_data(doc, "ko")["status"] == "unreadable"


def test_photo_linking_preserves_manual_links_and_leaves_ambiguous_names(client, actors):
    cid = create(client, actors)
    other_cid = create(client, actors, "other")
    with SessionLocal() as db:
        case = db.get(models.CaseApplication, cid)
        products = [models.Product(case_id=cid, name=name) for name in ("Product A", "Product B")]
        foreign = models.Product(case_id=other_cid, name="Foreign Product")
        db.add_all([*products, foreign]); db.flush()
        case.profile_ext = {"product_aliases": {p.product_id: ["Shared Alias"] for p in products}}
        photos = [models.DocumentAsset(case_id=cid, filename=name, doc_type="product_photo", confidence=.3)
                  for name in ("Shared Alias.jpg", "Foreign Product.jpg", "Product A.jpg")]
        photos[-1].product_id = products[-1].product_id
        db.add_all(photos); db.commit()
        m._apply_agg_to_case(db, case, {"products": [], "materials": [], "pending": []}, documents=photos)
        db.commit()
        assert [p.product_id for p in photos] == [None, None, products[-1].product_id]


def test_late_registration_does_not_apply_a_stale_verification(late_registration, monkeypatch):
    cid, did, _ = late_registration
    def changed_while_verifying(*args):
        with SessionLocal() as other:
            doc = other.get(models.DocumentAsset, did)
            doc.fields = {"company_name": "Changed by reviewer"}
            other.commit()
        return {"verdict": "ok", "doc_type_ok": True, "field_issues": [], "summary": "Old input"}
    monkeypatch.setattr(m.intake, "verify_extraction", changed_while_verifying)
    with SessionLocal() as db:
        case, doc = db.get(models.CaseApplication, cid), db.get(models.DocumentAsset, did)
        m._verify_doc(db, doc, case)
        assert case.company_name == "My Company" and case.nib is None
        assert doc.fields == {"company_name": "Changed by reviewer"}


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
        assert m.intake._material_certificate_mentions(doc.text_full) == doc.fields["_material_cert_mentions"]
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


@pytest.fixture
def intake_mail(actors, monkeypatch):
    """Capture delivery without ever connecting to an SMTP service."""
    monkeypatch.setenv("GLHAC_SMTP_HOST", "smtp.example.test")
    monkeypatch.setenv("GLHAC_SMTP_FROM", "notice@example.test")
    monkeypatch.setenv("GLHAC_PE_ORG_NAME", "접수기관")
    monkeypatch.setenv("GLHAC_PE_DEFAULT_LANG", "ko")
    monkeypatch.delenv("GLHAC_PE_PUBLIC_URL", raising=False)
    with SessionLocal() as db:
        org = db.get(models.Org, actors["applicant"]["org_id"])
        org.profile_ext = {"company_email": "joined@example.test"}
        db.commit()
    messages = []
    def capture(recipient, subject, text, markup=None, **kwargs):
        messages.append({"to": recipient, "subject": subject, "text": text,
                         "markup": markup, **kwargs})
    monkeypatch.setattr(pe.mail_delivery, "send", capture)
    return messages


def complete_intake(cid):
    """Real stored checklist documents, applicant profile and a registered material."""
    documents(cid)
    with SessionLocal() as db:
        c = db.get(models.CaseApplication, cid)
        c.nib = f"{int(cid[:12], 16) % 10**10:010d}"; c.address = "서울시"; c.responsible_person = "대표자"
        c.profile_ext = {"office_phone": "02-123-4567"}
        # This document email must never replace the registration address for delivery.
        c.email = "document@example.test"
        material = db.query(models.Material).filter_by(case_id=cid).one()
        existing = {d.doc_type for d in pe._documents(db, cid)}
        for kind in dict.fromkeys([*pe._required_doc_types(c), "halal_certificate"]):
            if kind not in existing:
                db.add(models.DocumentAsset(case_id=cid, filename=kind + ".pdf", doc_type=kind,
                    confidence=.99, text_full="Stored document content",
                    material_id=material.material_id if kind == "halal_certificate" else None,
                    fields={"cert_no": "ID00123456"} if kind == "halal_certificate" else {}))
        db.commit()


def public_intake(client, actors, cid, lang="ko", who="applicant"):
    response = client.get(f"/pe/cases/{cid}?lang={lang}", headers=actors[who]["headers"])
    assert response.status_code == 200, response.text
    return response.json()


def assert_receipt_only(value):
    """Recursive public allowlist boundary: no assessment or raw extraction fields."""
    forbidden = {"recommendation", "draft", "draft_status", "screen_result", "screen_status",
                 "risk_reasons", "verdict", "grounds", "suspect_reason", "_verify", "fields"}
    if isinstance(value, dict):
        assert not forbidden.intersection(value)
        for child in value.values(): assert_receipt_only(child)
    elif isinstance(value, list):
        for child in value: assert_receipt_only(child)


@pytest.mark.parametrize("lang", ["ko", "en", "id"])
def test_intake_ok_notice_is_receipt_only_and_uses_signup_email(client, actors, intake_mail, monkeypatch, lang):
    cid = create(client, actors); complete_intake(cid)
    def no_llm(*args, **kwargs):
        raise AssertionError("Receipt checks must not call an LLM")
    monkeypatch.setattr(m.intake.ai_local, "llm_json", no_llm)
    # A stored main-assessment BLOCK neither restricts Water nor leaks into the receipt.
    with SessionLocal() as db:
        material = db.query(models.Material).filter_by(case_id=cid).one()
        material.screen_result = "BLOCK"; material.screen_status = "PRIVATE_HALAL_CONCLUSION"
        material.source_known = False
        db.commit()
        before = {d.document_id: copy.deepcopy(d.fields) for d in pe._documents(db, cid)}
    assert public_intake(client, actors, cid)["intake_check"] is None
    response = client.post(f"/pe/cases/{cid}/submit", headers=actors["applicant"]["headers"], json={"lang": lang})
    assert response.status_code == 200, response.text
    check = public_intake(client, actors, cid, lang)["intake_check"]
    assert check["ok"] is True and check["actions"] == [] and check["missing"] == []
    assert all(row["status"] == "recognized" for row in check["documents"])
    assert check["materials"]["registered"][0]["certificate_numbers"] == ["ID00123456"]
    assert check["materials"]["needs_confirmation"] == []
    company = {row["field"]: row["value"] for row in check["company"]["filled"]}
    assert company["nib"] == f"{int(cid[:12], 16) % 10**10:010d}" and company["office_phone"] == "02-123-4567"
    assert "factory_reg_no" in {row["field"] for row in check["company"]["empty"]}
    assert len(intake_mail) == 1
    mail = intake_mail[0]; tr = pe._dictionary()[lang]
    assert mail["to"] == "joined@example.test" and mail["markup"].startswith("<!doctype html>") and mail["subject_prefix"] == ""
    assert mail["subject"] == tr["intake_mail_subject"].format(agency="접수기관", case_id=cid)
    assert tr["intake_received"] in mail["text"] and "Water" in mail["text"] and "ID00123456" in mail["text"]
    assert "http" not in mail["text"]
    for body in (mail["text"], mail["markup"]):
        assert tr["intake_mail_disclaimer"] in body
        for internal in ("PRIVATE_HALAL_CONCLUSION", "BLOCK", "reject", "recommendation", "할랄 판정", "AI 초안"):
            assert internal not in body.replace(tr["intake_mail_disclaimer"], "")
    data = public_intake(client, actors, cid, lang)
    assert "draft" not in data and data["result"] is None
    assert_receipt_only(data["intake_check"])
    assert set(data["intake_notice"]) == {"lang", "ok", "action_count", "status", "at", "event_id"}
    assert data["intake_notice"]["status"] == "sent" and data["intake_notice"]["action_count"] == 0
    record = events(cid, "pe.intake_notice")[-1]
    assert record["to"] == "joined@example.test" and record["lang"] == lang
    assert len(record["content_hash"]) == 64 and record["ok"] is True
    assert events(cid, "pe.draft")[0]["recommendation"] == "ready"
    with SessionLocal() as db:
        assert before == {d.document_id: d.fields for d in pe._documents(db, cid)}


@pytest.mark.parametrize("lang", ["ko", "en", "id"])
def test_intake_supplement_notice_lists_missing_unreadable_and_suspect_items(client, actors, intake_mail, monkeypatch, lang):
    cid = create(client, actors); documents(cid, suspect=True)
    monkeypatch.setenv("GLHAC_PE_PUBLIC_URL", "https://example.test/pre/")
    with SessionLocal() as db:
        db.add_all([
            models.DocumentAsset(case_id=cid, filename="<script>alert(1)</script>.pdf", doc_type="other",
                confidence=0, text_full="", fields={"_ocr_error": "CORRUPT"}),
            models.DocumentAsset(case_id=cid, filename="unclassified.pdf", doc_type="other",
                confidence=.9, text_full="Readable but unidentified", fields={}),
            models.DocumentAsset(case_id=cid, filename="parse-failed.pdf", doc_type="factory_registration",
                confidence=.9, text_full="partial text", fields={"_ocr_error": "CORRUPT",
                    "_verify": {"summary": "PRIVATE_ERROR_DETAIL", "verdict": "fail"}}),
            models.DocumentAsset(case_id=cid, filename="empty.pdf", doc_type="other",
                confidence=.9, text_full="  ", fields={}),
        ])
        db.commit()
        before = {d.document_id: copy.deepcopy(d.fields) for d in pe._documents(db, cid)}
    assert client.post(f"/pe/cases/{cid}/submit", headers=actors["applicant"]["headers"], json={"lang": lang}).status_code == 200
    data = public_intake(client, actors, cid, lang); check = data["intake_check"]
    assert not check["ok"]
    assert "nib_business_license" in {d["doc_type"] for d in check["missing"]}
    by_name = {d["filename"]: d for d in check["documents"]}
    assert by_name["<script>alert(1)</script>.pdf"]["status"] == "unreadable"
    assert by_name["parse-failed.pdf"]["status"] == by_name["empty.pdf"]["status"] == "unreadable"
    assert by_name["unclassified.pdf"]["status"] == "unrecognized"
    assert check["materials"]["needs_confirmation"] == []
    assert check["materials"]["reviewer_confirmation_count"] == 1
    assert [row["name"] for row in check["materials"]["registered"]] == ["Water"]
    tr = pe._dictionary()[lang]
    assert any(row["value"] == "Korea" for row in events(cid, "pe.draft")[-1]["sections"]["materials"]["suspect_candidates"])
    mail = intake_mail[0]["text"]
    assert "Korea" not in mail and tr["intake_reason_country"] not in mail
    # Low-risk Water has no evidence request; do not imply a missing certificate.
    assert tr["intake_mail_staff"] in mail and tr["material_evidence_none"] not in mail
    assert tr["intake_reason_certificate_missing"] not in mail
    assert not any(a["code"] == "material_evidence" for a in check["actions"])
    assert tr["intake_resubmit"] in mail and "https://example.test/pre/" in mail
    assert pe._doc_labels(lang)["nib_business_license"] in mail
    assert "<script>alert(1)</script>.pdf" in mail  # Literal plain text, never markup.
    for i, action in enumerate(check["actions"], 1):
        assert f"{i}. {action['text']}" in mail
    assert "&lt;script&gt;alert(1)&lt;/script&gt;.pdf" in intake_mail[0]["markup"]
    for body in (mail, intake_mail[0]["markup"]):
        for internal in ("PRIVATE_ERROR_DETAIL", "screen_result", "recommendation", "할랄 판정", "AI 초안"):
            assert internal not in body.replace(tr["intake_mail_disclaimer"], "")
    assert data["intake_notice"]["action_count"] == len(check["actions"])
    assert_receipt_only(check)
    with SessionLocal() as db:
        assert before == {d.document_id: d.fields for d in pe._documents(db, cid)}
        assert db.query(models.Material).filter_by(case_id=cid).count() == 1


def test_intake_notice_deduplicates_sent_content_and_resends_changed_content(client, actors, intake_mail):
    cid = create(client, actors); documents(cid)
    assert submit(client, actors, cid).status_code == 200
    initial = events(cid, "pe.intake_notice")[-1]
    assert submit(client, actors, cid).status_code == 200
    assert len(intake_mail) == 1
    deduplicated = events(cid, "pe.intake_notice")[-1]
    assert deduplicated["status"] == "sent" and deduplicated["deduplicated"] is True
    with SessionLocal() as db:
        assert deduplicated["pe_draft_id"] == pe._latest(db, cid, "pe.draft").event_id
    with SessionLocal() as db:
        db.add(models.DocumentAsset(case_id=cid, filename="registration.pdf", doc_type="nib_business_license",
            confidence=.99, text_full="Business registration", fields={}))
        db.commit()
    assert submit(client, actors, cid).status_code == 200
    changed = events(cid, "pe.intake_notice")[-1]
    assert len(intake_mail) == 2 and changed["content_hash"] != initial["content_hash"]
    assert changed["action_count"] == initial["action_count"] - 1
    assert "nib_business_license" not in {row["doc_type"] for row in public_intake(client, actors, cid)["intake_check"]["missing"]}


def test_intake_html_only_change_is_hashed_and_identical_next_day_is_deduplicated(client, actors, intake_mail, monkeypatch):
    cid = create(client, actors); documents(cid)
    clock = fixed_notice_clock(monkeypatch, cid)
    assert submit(client, actors, cid).status_code == 200
    first = events(cid, "pe.intake_notice")[-1]
    render = pe.preassess_mail.render_html
    monkeypatch.setattr(pe.preassess_mail, "render_html", lambda view: render(view).replace("border-radius:4px", "border-radius:5px"))
    assert submit(client, actors, cid).status_code == 200
    second = events(cid, "pe.intake_notice")[-1]
    assert len(intake_mail) == 2
    assert intake_mail[0]["text"] == intake_mail[1]["text"]
    assert intake_mail[0]["markup"] != intake_mail[1]["markup"]
    assert first["content_hash"] != second["content_hash"]
    mail = intake_mail[1]
    assert second["content_hash"] == pe._intake_mail_hash(mail["to"], "ko", mail["subject"], mail["text"], mail["markup"])
    clock.advance(86400)
    assert submit(client, actors, cid).status_code == 200
    latest = events(cid, "pe.intake_notice")[-1]
    assert len(intake_mail) == 2 and latest["deduplicated"] is True
    assert latest["content_hash"] == second["content_hash"] and latest["checked_at"] == second["checked_at"]


def test_intake_retry_preserves_timestamp_and_both_bodies(client, actors, intake_mail, monkeypatch):
    cid = create(client, actors); documents(cid)
    clock = fixed_notice_clock(monkeypatch, cid)
    attempts = []
    def send(recipient, subject, text, markup, **kwargs):
        attempts.append((recipient, subject, text, markup))
        if len(attempts) == 1:
            raise OSError("synthetic failure")
    monkeypatch.setattr(pe.mail_delivery, "send", send)
    assert submit(client, actors, cid).status_code == 200
    failed = events(cid, "pe.intake_notice")[-1]
    assert failed["status"] == "failed"
    clock.advance(86400)
    assert client.post(f"/pe/cases/{cid}/intake-notice/resend", headers=actors["reviewer"]["headers"]).status_code == 200
    sent = events(cid, "pe.intake_notice")[-1]
    assert sent["status"] == "sent" and sent["attempts"] == 1  # Manual resend starts a new attempt budget.
    assert len(attempts) == 2 and attempts[0] == attempts[1] and "<table" in attempts[1][3]
    assert sent["content_hash"] == failed["content_hash"] and sent["checked_at"] == failed["checked_at"]


@pytest.mark.parametrize("failure", ["no_smtp", "no_email", "exception"])
def test_intake_notice_failure_never_fails_submission_and_retry_is_possible(client, actors, intake_mail, monkeypatch, failure):
    cid = create(client, actors); documents(cid)
    original = pe.mail_delivery.send
    if failure == "no_smtp":
        monkeypatch.delenv("GLHAC_SMTP_HOST")
    elif failure == "no_email":
        with SessionLocal() as db:
            org = db.get(models.Org, actors["applicant"]["org_id"]); org.profile_ext = {}; db.commit()
    else:
        def fail(*a, **kw): raise RuntimeError("PRIVATE SMTP CREDENTIAL DETAILS")
        monkeypatch.setattr(pe.mail_delivery, "send", fail)
    response = submit(client, actors, cid)
    assert response.status_code == 200 and response.json()["ok"] is True
    data = public_intake(client, actors, cid)
    expected = "failed" if failure == "exception" else "skipped_" + failure
    assert data["intake_notice"]["status"] == expected
    assert events(cid, "pe.intake_notice")[-1]["status"] == expected
    assert data["status"] == "in_review" and len(events(cid, "ops.auditor_assigned")) == 1
    assert "PRIVATE SMTP" not in json.dumps(data) and intake_mail == []
    monkeypatch.setenv("GLHAC_SMTP_HOST", "smtp.example.test")
    monkeypatch.setattr(pe.mail_delivery, "send", original)
    with SessionLocal() as db:
        org = db.get(models.Org, actors["applicant"]["org_id"])
        org.profile_ext = {"company_email": "joined@example.test"}; db.commit()
    assert submit(client, actors, cid).status_code == 200
    assert len(intake_mail) == 1 and events(cid, "pe.intake_notice")[-1]["status"] == "sent"


def test_intake_notice_pending_concurrent_submits_deliver_latest_once(client, actors, intake_mail, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    cid = create(client, actors); documents(cid)
    tasks = []
    monkeypatch.setattr(pe.BackgroundTasks, "add_task", lambda self, fn, *a, **kw: tasks.append((fn, a, kw)))
    with ThreadPoolExecutor(max_workers=2) as pool:
        responses = list(pool.map(lambda _: client.post(f"/pe/cases/{cid}/submit",
            headers=actors["applicant"]["headers"], json={"request_id": "same-browser-click"}), range(2)))
    assert all(r.status_code == 200 for r in responses)
    with ThreadPoolExecutor(max_workers=2) as pool:
        list(pool.map(lambda task: task[0](*task[1], **task[2]), tasks))
    assert len(intake_mail) == 1
    with SessionLocal() as db:
        drafts = pe._drafts(db, cid)
        assert len(drafts) == 1
        assert pe._intake_notice_data(db, cid, drafts[-1])["status"] == "sent"


def test_intake_notice_is_scheduled_after_draft_commit(client, actors, intake_mail, monkeypatch):
    cid = create(client, actors); documents(cid)
    tasks = []
    def schedule(self, function, *args, **kwargs):
        assert events(cid, "pe.draft") and events(cid, "ops.auditor_assigned")
        assert events(cid, "pe.intake_notice")[-1]["status"] == "queued"
        assert function is pe._deliver_intake_notice and args == (cid,)
        tasks.append((function, args, kwargs))
    monkeypatch.setattr(pe.BackgroundTasks, "add_task", schedule)
    assert submit(client, actors, cid).status_code == 200
    assert len(tasks) == 1 and not intake_mail
    assert public_intake(client, actors, cid)["intake_notice"]["status"] == "queued"
    function, args, kwargs = tasks[0]; function(*args, **kwargs)
    assert len(intake_mail) == 1 and events(cid, "pe.intake_notice")[-1]["status"] == "sent"
    with SessionLocal() as db:
        assert events(cid, "pe.intake_notice")[-1]["pe_draft_id"] == pe._latest(db, cid, "pe.draft").event_id


def test_resubmission_notice_waits_for_its_own_draft_even_when_deduplicated(client, actors, intake_mail, monkeypatch):
    cid = create(client, actors); documents(cid)
    assert submit(client, actors, cid).status_code == 200
    previous = events(cid, "pe.intake_notice")[-1]
    tasks = []
    monkeypatch.setattr(pe.BackgroundTasks, "add_task", lambda self, fn, *a, **kw: tasks.append((fn, a, kw)))
    assert submit(client, actors, cid).status_code == 200
    assert public_intake(client, actors, cid)["intake_notice"]["status"] == "queued"
    fn, args, kwargs = tasks[0]; fn(*args, **kwargs)
    current = events(cid, "pe.intake_notice")[-1]
    assert current["pe_draft_id"] != previous["pe_draft_id"]
    assert current["status"] == "sent" and current["deduplicated"] is True
    assert public_intake(client, actors, cid)["intake_notice"]["status"] == "sent"
    assert len(intake_mail) == 1


def test_intake_notice_retries_h1_after_h2_failed(client, actors, intake_mail, monkeypatch):
    cid = create(client, actors); did = documents(cid)
    assert submit(client, actors, cid).status_code == 200
    h1 = events(cid, "pe.intake_notice")[-1]["content_hash"]
    with SessionLocal() as db:
        doc = db.get(models.DocumentAsset, did)
        original_name = doc.filename
        doc.filename = "changed.pdf"; db.commit()
    original_send = pe.mail_delivery.send
    def fail(*a, **kw): raise RuntimeError("SMTP unavailable")
    monkeypatch.setattr(pe.mail_delivery, "send", fail)
    assert submit(client, actors, cid).status_code == 200
    failed = events(cid, "pe.intake_notice")[-1]
    assert failed["status"] == "failed" and failed["content_hash"] != h1
    with SessionLocal() as db:
        db.get(models.DocumentAsset, did).filename = original_name; db.commit()
    monkeypatch.setattr(pe.mail_delivery, "send", original_send)
    assert submit(client, actors, cid).status_code == 200
    retried = events(cid, "pe.intake_notice")[-1]
    assert retried["status"] == "sent" and retried["content_hash"] == h1
    assert not retried.get("deduplicated") and len(intake_mail) == 2


def test_smtp_releases_lock_and_superseded_completion_writes_nothing(client, actors, intake_mail, monkeypatch):
    cid = create(client, actors); documents(cid)
    fixed_notice_clock(monkeypatch, cid)
    tasks, writes = [], []
    monkeypatch.setattr(pe.BackgroundTasks, "add_task", lambda self, fn, *a, **kw: tasks.append((fn, a, kw)))
    assert submit(client, actors, cid).status_code == 200
    old_draft = events(cid, "pe.intake_notice")[-1]["pe_draft_id"]
    original_send = pe.mail_delivery.send
    def send(*args, **kwargs):
        if not writes:
            with SessionLocal() as db:
                db.connection().exec_driver_sql("PRAGMA busy_timeout=250")
                c = m._lock_case(db, cid)
                c.phone = "02-999-8888"
                db.commit(); writes.append(True)
            assert submit(client, actors, cid).status_code == 200
            assert public_intake(client, actors, cid)["intake_notice"]["status"] == "queued"
        original_send(*args, **kwargs)
    monkeypatch.setattr(pe.mail_delivery, "send", send)
    fn, args, kwargs = tasks[0]; fn(*args, **kwargs)
    assert writes == [True] and len(intake_mail) == 1
    assert [n["status"] for n in events(cid, "pe.intake_notice") if n["pe_draft_id"] == old_draft] == ["queued", "sending"]
    fn, args, kwargs = tasks[1]; fn(*args, **kwargs)
    assert len(intake_mail) == 2  # The first SMTP call was already in flight when superseded.
    assert public_intake(client, actors, cid)["intake_notice"]["status"] == "sent"
    with SessionLocal() as db:
        assert db.get(models.CaseApplication, cid).phone == "02-999-8888"
        assert pe._intake_notice_data(db, cid, pe._drafts(db, cid)[0]) is None


def test_expired_sending_lease_retries_and_late_completion_cannot_overwrite(client, actors, intake_mail, monkeypatch):
    cid = create(client, actors); documents(cid)
    clock = fixed_notice_clock(monkeypatch, cid)
    tasks, calls = [], []
    monkeypatch.setattr(pe.BackgroundTasks, "add_task", lambda self, fn, *a, **kw: tasks.append((fn, a, kw)))
    assert submit(client, actors, cid).status_code == 200
    fn, args, kwargs = tasks[0]
    def send(*a, **kw):
        calls.append(True)
        if len(calls) == 1:
            fn(*args, **kwargs)
            assert len(calls) == 1
            clock.advance(120)
            fn(*args, **kwargs)
        else:
            raise RuntimeError("Reclaimed attempt failed")
    monkeypatch.setattr(pe.mail_delivery, "send", send)
    fn(*args, **kwargs)
    assert len(calls) == 2
    notices = events(cid, "pe.intake_notice")
    assert [row["status"] for row in notices] == ["queued", "sending", "sending", "failed"]
    assert notices[1]["attempt_id"] != notices[2]["attempt_id"] == notices[3]["attempt_id"]
    assert notices[-1]["attempts"] == 2
    assert public_intake(client, actors, cid)["intake_notice"]["status"] == "failed"


@pytest.mark.parametrize("lang", ["ko", "en", "id"])
def test_reading_status_matches_detail_intake_and_mail_for_all_formats(client, actors, intake_mail, lang):
    cid = create(client, actors); complete_intake(cid)
    cases = [("blank.pdf", "  ", "stale excerpt", {}, .9, "unreadable"),
             ("error.png", "partial text", None, {"_ocr_error": "CORRUPT"}, .9, "unreadable"),
             ("excerpt.txt", None, "Readable text", {}, .9, "recognized")]
    cases += [("video" + ext, "", None, {"_ocr_error": "EMPTY_TEXT"}, None, "attached")
              for ext in (".mp4", ".MOV", ".webm", ".m4v")]
    cases += [("legacy" + ext, "", None, {}, None, "unsupported") for ext in (".hwp", ".DOC", ".xls")]
    with SessionLocal() as db:
        for filename, text, excerpt, fields, confidence, _ in cases:
            db.add(models.DocumentAsset(case_id=cid, filename=filename, doc_type="process_flow",
                text_full=text, text_excerpt=excerpt, fields=fields, confidence=confidence))
        db.commit()
    assert client.post(f"/pe/cases/{cid}/submit", headers=actors["applicant"]["headers"], json={"lang": lang}).status_code == 200
    data = public_intake(client, actors, cid, lang)
    detail = {d["filename"]: d for d in data["documents"]}
    check = data["intake_check"]
    checked = {d["filename"]: d for d in check["documents"]}
    assert not data["analysis_pending"]
    for filename, _, _, _, _, status in cases:
        row = detail[filename]
        assert row["status"] == checked[filename]["status"] == status
        assert row["status_label"] == checked[filename]["status_label"] == pe._dictionary()[lang]["intake_doc_" + status]
        assert row["recognized"] is (status == "recognized") and not row["analysis_pending"]
        mail_status = pe._dictionary()[lang]["intake_mail_" + (status if status in ("recognized", "unreadable") else "staff")]
        if filename in [d["filename"] for d in check["documents"][:pe.preassess_mail.ROW_LIMIT]]:
            assert f"{filename} | {row['label']} | {mail_status}" in intake_mail[0]["text"]
        else:
            assert pe._dictionary()[lang]["intake_mail_more"].format(
                count=len(check["documents"]) - pe.preassess_mail.ROW_LIMIT) in intake_mail[0]["text"]
        actions = [a for a in check["actions"] if a.get("document_id") == row["document_id"]]
        if status in ("recognized", "attached"):
            assert actions == []
        else:
            assert len(actions) == 1 and actions[0]["code"] == "document_" + status
            assert filename in actions[0]["text"]
            if status == "unsupported":
                assert "PDF" in actions[0]["text"] and "xlsx" in actions[0]["text"]


@pytest.mark.parametrize("lang", ["ko", "en", "id"])
def test_video_attachment_does_not_request_supplement(client, actors, intake_mail, lang):
    cid = create(client, actors); complete_intake(cid)
    with SessionLocal() as db:
        db.add(models.DocumentAsset(case_id=cid, filename="production.mp4", doc_type="other", confidence=None))
        db.commit()
    assert client.post(f"/pe/cases/{cid}/submit", headers=actors["applicant"]["headers"], json={"lang": lang}).status_code == 200
    check = public_intake(client, actors, cid, lang)["intake_check"]
    assert check["ok"] and not check["actions"]
    assert pe._dictionary()[lang]["intake_received"] in intake_mail[0]["text"]
    assert pe._dictionary()[lang]["intake_supplement"] not in intake_mail[0]["text"]


@pytest.mark.parametrize("edition_on", [True, False])
@pytest.mark.parametrize("reason", ["CERT_EXPIRED", "CERT_NOT_VALID", "QUANT_FAIL"])
def test_legacy_notification_worker_and_problem_queue_are_disabled_only_in_edition(
        client, actors, monkeypatch, edition_on, reason):
    import threading
    monkeypatch.setenv("GLHAC_NOTIFY_WORKER", "1")
    cid = create(client, actors)
    response = client.post(f"/cases/{cid}/documents", headers=actors["applicant"]["headers"],
        json={"filename": "certificate.txt", "doc_type": "halal_certificate",
              "file_b64": base64.b64encode(b"Halal certificate expired 2001-01-01").decode()})
    assert response.status_code == 200, response.text
    with SessionLocal() as db:
        c = db.get(models.CaseApplication, cid)
        c.email = "applicant@example.test"; c.notify_consent = True
        doc = db.get(models.DocumentAsset, response.json()["document_id"])
        doc.confidence = .99; doc.text_full = "Halal certificate content"
        doc.fields = {"expiry_date": "2001-01-01"} if reason == "CERT_EXPIRED" else {
            "expiry_date": "2099-01-01", "_cert_not_valid": reason == "CERT_NOT_VALID"}
        if reason == "QUANT_FAIL":
            db.add(models.MaterialMeasurement(case_id=cid, document_id=doc.document_id,
                                              param_key="ethanol_pct", value=1.0, verdict="fail"))
        db.commit()
        measurements = db.query(models.MaterialMeasurement).filter_by(case_id=cid).all()
        expected_reason = "QUANT_REVIEW" if reason == "QUANT_FAIL" else "VERIFY_WARN" if reason == "CERT_EXPIRED" else reason
        assert expected_reason in {r["code"] for r in m._problem_document_reasons(doc, measurements)}
        assert "CERT_EXPIRED" not in {r["code"] for r in m._problem_document_reasons(doc, measurements)}
    starts = []
    class Thread:
        def __init__(self, *, target, daemon): self.target = target
        def start(self): starts.append(self.target)
    monkeypatch.setenv("GLHAC_PROBLEM_DOC_NOTIFY_DELAY_S", "0")
    monkeypatch.setattr(threading, "Thread", Thread)
    monkeypatch.setattr(m, "_autoparse_start", lambda: None)
    monkeypatch.setattr(m, "_verify_start", lambda: None)
    if not edition_on:
        monkeypatch.delenv("GLHAC_EDITION")
    m._startup()
    assert (m._notify_worker_loop in starts) is (not edition_on)
    with SessionLocal() as db:
        queued = m.queue_problem_document_notifications(db)
        notices = db.query(models.Notification).filter_by(case_id=cid, event_type="problem.documents", role="applicant").all()
        if edition_on:
            assert queued == 0 and notices == []
        elif reason == "CERT_EXPIRED":
            assert notices == []  # A missing identifier remains a staff warning; expiry is not an applicant action.
        else:
            assert queued >= 1 and len(notices) == 1 and "email" in notices[0].channels


@pytest.mark.parametrize("edition_on", [True, False])
def test_package_gap_applicant_notice_is_replaced_only_in_edition(client, actors, monkeypatch, edition_on):
    cid = create(client, actors)
    if not edition_on:
        monkeypatch.delenv("GLHAC_EDITION")
    with SessionLocal() as db:
        c = db.get(models.CaseApplication, cid)
        check = m._notify_package_gaps(db, c, force=True); db.commit()
        assert check["gaps"]
        notes = db.query(models.Notification).filter_by(case_id=cid, event_type="package.gap").all()
        assert {n.role for n in notes} == (set() if edition_on else {"applicant", "operator", "consultant"})


@pytest.mark.parametrize("default, expected", [("en", "en"), ("id", "id"), ("invalid", "ko")])
def test_intake_notice_language_fallback_without_body(client, actors, intake_mail, monkeypatch, default, expected):
    monkeypatch.setenv("GLHAC_PE_DEFAULT_LANG", default)
    cid = create(client, actors); documents(cid)
    response = client.post(f"/pe/cases/{cid}/submit", headers=actors["applicant"]["headers"])
    assert response.status_code == 200, response.text
    assert events(cid, "pe.intake_notice")[0]["lang"] == expected
    assert pe._dictionary()[expected]["intake_supplement"] in intake_mail[0]["text"]
    assert "https://" not in intake_mail[0]["text"]
    # Read the same submission in another language without sending mail again.
    check = public_intake(client, actors, cid, "ko")["intake_check"]
    assert check["lang"] == "ko" and check["documents"][0]["status_label"] == "인식됨"
    assert len(intake_mail) == 1


def test_intake_notice_other_company_cannot_read_or_submit(client, actors, intake_mail):
    cid = create(client, actors); documents(cid); submit(client, actors, cid)
    for who in ("other", "consultant"):
        assert client.get(f"/pe/cases/{cid}?lang=ko", headers=actors[who]["headers"]).status_code == 403
        assert client.post(f"/pe/cases/{cid}/submit", headers=actors[who]["headers"], json={}).status_code == 403
    assert client.post(f"/pe/cases/{cid}/submit", headers=actors["auditor"]["headers"], json={}).status_code == 403
    assert public_intake(client, actors, cid, who="reviewer")["intake_notice"]["status"] == "sent"
    assert len(intake_mail) == 1


def test_intake_upload_does_not_send_and_disabled_mode_preserves_legacy(client, actors, intake_mail, monkeypatch):
    cid = create(client, actors)
    response = client.post(f"/cases/{cid}/documents", headers=actors["applicant"]["headers"],
        json={"filename": "intake.txt", "file_b64": base64.b64encode(b"Readable intake document").decode()})
    assert response.status_code == 200, response.text
    assert not intake_mail and not events(cid, "pe.intake_notice")
    monkeypatch.delenv("GLHAC_EDITION")
    assert client.post(f"/pe/cases/{cid}/submit", headers=actors["applicant"]["headers"], json={}).status_code == 404
    assert client.get(f"/pe/cases/{cid}", headers=actors["applicant"]["headers"]).status_code == 404
    assert client.get(f"/cases/{cid}", headers=actors["applicant"]["headers"]).status_code == 200
    assert not intake_mail and not events(cid, "pe.intake_notice")


def test_optional_plain_text_delivery_and_existing_mail_defaults_are_unchanged(monkeypatch):
    from app import mail_delivery
    captured = []
    class SMTP:
        def __init__(self, *args, **kwargs): pass
        def __enter__(self): return self
        def __exit__(self, *args): pass
        def starttls(self, **kwargs): pass
        def login(self, *args): pass
        def send_message(self, message): captured.append(message); return {}
    monkeypatch.setenv("GLHAC_SMTP_HOST", "smtp.example.test")
    monkeypatch.setenv("GLHAC_SMTP_FROM", "notice@example.test")
    monkeypatch.setenv("GLHAC_SMTP_PORT", "587")
    monkeypatch.setattr(mail_delivery.smtplib, "SMTP", SMTP)
    mail_delivery.send("office@example.test", "[기관] 접수 점검", "<script>literal</script>", None, subject_prefix="")
    mail_delivery.send("office@example.test", "Existing", "Existing text", "<p>Existing HTML</p>")
    assert captured[0]["Subject"] == "[기관] 접수 점검"
    assert captured[0].get_content_type() == "text/plain" and not captured[0].is_multipart()
    assert "<script>literal</script>" in captured[0].get_content()
    assert captured[1]["Subject"] == "[GL-HAC] Existing"
    assert captured[1].get_body(preferencelist=("html",)).get_content().strip() == "<p>Existing HTML</p>"


def test_intake_check_retains_all_suspect_candidates_and_uses_existing_certificate_links(client, actors, intake_mail):
    cid = create(client, actors); documents(cid)
    values = ["Korea", "PT Supplier", "원재료명", "Food Additives", "ID0012345", "-", "", None]
    with SessionLocal() as db:
        material = db.query(models.Material).filter_by(case_id=cid).one()
        cert = models.DocumentAsset(case_id=cid, filename="linked.pdf", doc_type="halal_certificate",
            confidence=.99, text_full="Certificate number", fields={"cert_no": "ID0012345"})
        candidates = models.DocumentAsset(case_id=cid, filename="candidates.pdf", doc_type="material_list",
            confidence=.99, text_full="Stored candidates", fields={"_material_pending": [
                {"value": value, **({"suspect": "category"} if value == "Food Additives" else {})} for value in values] +
                [{"value": "Column value", "suspect": "non_name_column"}]})
        db.add_all([cert, candidates]); db.flush()
        db.add(models.MaterialEvidenceLink(case_id=cid, document_id=cert.document_id,
            material_id=material.material_id, link_type="DIRECT", match_basis="manual"))
        db.commit()
        c = db.get(models.CaseApplication, cid)
        check = pe._intake_check(db, c, "ko")
        assert check == pe._intake_check(db, c, "ko")
        row = check["materials"]["registered"][0]
        assert row["certificate_linked"] and row["certificate_numbers"] == ["ID0012345"]
        assert check["materials"]["needs_confirmation"] == []
        assert check["materials"]["reviewer_confirmation_count"] == 6
        assert all(action["code"] == "missing_document" for action in check["actions"])
        draft = pe._build_draft(db, c, pe._documents(db, cid))
        assert set(values[:5] + ["Column value"]) == {row["value"] for row in draft["sections"]["materials"]["suspect_candidates"]}
        assert candidates.fields["_material_pending"][-2]["value"] is None
        assert_receipt_only(check)


def abandon_intake_notice(client, actors, cid, monkeypatch, *, delivered=False):
    """A worker dies after its sending claim was committed, before any result."""
    class WorkerStopped(BaseException):
        pass
    tasks = []
    original_send = pe.mail_delivery.send
    with monkeypatch.context() as patch:
        patch.setattr(pe.BackgroundTasks, "add_task", lambda self, fn, *a, **kw: tasks.append((fn, a, kw)))
        assert submit(client, actors, cid).status_code == 200
        def crash(*a, **kw):
            if delivered:
                original_send(*a, **kw)
            raise WorkerStopped()
        patch.setattr(pe.mail_delivery, "send", crash)
        fn, args, kwargs = tasks[0]
        with pytest.raises(WorkerStopped):
            fn(*args, **kwargs)
    return events(cid, "pe.intake_notice")[-1]


def expire_notice_clock(monkeypatch, claim):
    from datetime import datetime, timezone
    boundary = datetime.fromtimestamp(claim["lease_until"], timezone.utc)
    class ExpiredClock(datetime):
        @classmethod
        def now(cls, tz=None): return boundary
    monkeypatch.setattr(pe, "datetime", ExpiredClock)


@pytest.mark.parametrize("edition_on", [True, False])
def test_intake_reaper_starts_once_and_repeats_every_sixty_seconds(client, actors, monkeypatch, edition_on):
    from types import SimpleNamespace
    starts, ticks, waits = [], [], []
    class Thread:
        def __init__(self, *, target, daemon):
            assert daemon is True
            self.target = target
        def start(self): starts.append(self.target)
        def is_alive(self): return True
    monkeypatch.setattr(pe, "_notice_reaper_thread", None)
    monkeypatch.setattr(pe, "threading", SimpleNamespace(Thread=Thread))
    if not edition_on:
        monkeypatch.delenv("GLHAC_EDITION")
    pe.startup_warning(); pe.startup_warning()
    assert len(starts) == int(edition_on)
    if not edition_on:
        monkeypatch.setattr(m, "SessionLocal", lambda: pytest.fail("Disabled recovery must not open the DB"))
        pe._reap_intake_notices(); pe._deliver_intake_notice("unused")
        return
    class StopLoop(BaseException): pass
    def wait(seconds):
        waits.append(seconds)
        if len(waits) == 3: raise StopLoop()
    monkeypatch.setattr(pe, "_reap_intake_notices", lambda: ticks.append(True))
    monkeypatch.setattr(pe, "time", SimpleNamespace(sleep=wait))
    with pytest.raises(StopLoop): starts[0]()
    assert len(ticks) == 3 and waits == [60, 60, 60]


@pytest.mark.parametrize("who", ["applicant", "other", "auditor", "co", "consultant", "reviewer", "admin"])
def test_manual_resend_checks_assignment_active_lease_and_dedup(client, actors, intake_mail, monkeypatch, who):
    cid = create(client, actors); complete_intake(cid)
    claim = abandon_intake_notice(client, actors, cid, monkeypatch)
    url = f"/pe/cases/{cid}/intake-notice/resend"
    allowed = who in ("reviewer", "admin", "auditor", "co")  # 12-21: 오디터 모두
    assert client.post(url, headers=actors[who]["headers"]).status_code == (409 if allowed else 403)
    assert not intake_mail  # Even an authorized resend cannot steal an active lease.
    expire_notice_clock(monkeypatch, claim)
    assert client.post(url, headers=actors[who]["headers"]).status_code == (200 if allowed else 403)
    assert len(intake_mail) == int(allowed)
    if allowed:
        assert public_intake(client, actors, cid)["intake_notice"]["status"] == "sent"
        with SessionLocal() as db:
            assert pe._notice_events(db, cid)[0].actor_id == actors[who]["uid"]
        assert events(cid, "pe.intake_notice")[-1]["attempt_id"] != claim["attempt_id"]
        assert client.post(url, headers=actors[who]["headers"]).status_code == 200
        assert len(intake_mail) == 1 and len(events(cid, "pe.draft")) == 1


@pytest.mark.parametrize("failures", [1, 2, 3])
def test_notice_result_commit_retries_without_resending_mail(client, actors, intake_mail, monkeypatch, failures):
    from types import SimpleNamespace
    from sqlalchemy.exc import OperationalError
    # This fault injection targets the intake completion commit only. Reviewer
    # journal commits are covered independently in test_preassess_workspace.
    monkeypatch.setattr(pe.preassess_reviewer_mail, "deliver_pending", lambda cid: None)
    cid = create(client, actors); documents(cid)
    sleeps, commits = [], []
    monkeypatch.setattr(pe, "time", SimpleNamespace(sleep=sleeps.append))
    def sessions():
        db = SessionLocal()
        commit = db.commit
        def flaky_commit():
            if intake_mail:
                commits.append(True)
                if len(commits) <= failures:
                    raise OperationalError("COMMIT", {}, RuntimeError("database locked"))
            commit()
        db.commit = flaky_commit
        return db
    monkeypatch.setattr(m, "SessionLocal", sessions)
    assert submit(client, actors, cid).status_code == 200
    assert len(intake_mail) == 1 and len(commits) == min(failures + 1, 3)
    assert sleeps == [0.5] * min(failures, 2)
    notice = public_intake(client, actors, cid)["intake_notice"]
    assert notice["status"] == ("sending" if failures == 3 else "sent")
    if failures == 3:
        expire_notice_clock(monkeypatch, events(cid, "pe.intake_notice")[-1])
        pending = public_intake(client, actors, cid)["intake_notice"]
        assert pending["status"] == "sending" and pending["timed_out"] is True



def fixed_notice_clock(monkeypatch, cid):
    from datetime import datetime, timedelta, timezone
    # Keep this test's recovery window separate from earlier tests in the shared DB.
    with SessionLocal() as db:
        last = (db.query(models.WorkflowEvent).filter_by(action="pe.draft")
                .order_by(models.WorkflowEvent.created_at.desc()).first())
        fixed = max(datetime(2030, 1, 1, tzinfo=timezone.utc),
                    last.created_at.replace(tzinfo=timezone.utc) + timedelta(days=8)) if last else datetime(2030, 1, 1, tzinfo=timezone.utc)
    class Clock(datetime):
        @classmethod
        def now(cls, tz=None): return fixed
        @classmethod
        def utcnow(cls): return fixed.replace(tzinfo=None)
        @classmethod
        def advance(cls, seconds):
            nonlocal fixed
            fixed += timedelta(seconds=seconds)
    monkeypatch.setattr(pe, "datetime", Clock)
    monkeypatch.setattr(m.sm, "datetime", Clock)
    original, count = m.sm.record_event, 0
    def record(*args, **kwargs):
        nonlocal count
        event = original(*args, **kwargs)
        count += 1
        # Deliberately invert UUID ordering: later results/drafts sort first ASC.
        event.event_id = f"{cid}-{10000 - count:05}"
        args[0].flush()
        return event
    monkeypatch.setattr(m.sm, "record_event", record)
    return Clock


@pytest.mark.parametrize("first_status", ["sent", "failed"])
def test_fixed_clock_completion_precedes_sending_and_retries_use_new_attempt(client, actors, intake_mail, monkeypatch, first_status):
    cid = create(client, actors); documents(cid)
    fixed_notice_clock(monkeypatch, cid)
    original = pe.mail_delivery.send
    if first_status == "failed":
        def fail(*a, **kw): raise RuntimeError("delivery failed")
        monkeypatch.setattr(pe.mail_delivery, "send", fail)
    assert submit(client, actors, cid).status_code == 200
    assert public_intake(client, actors, cid)["intake_notice"]["status"] == first_status
    monkeypatch.setattr(pe.mail_delivery, "send", original)
    if first_status == "failed":
        assert client.post(f"/pe/cases/{cid}/intake-notice/resend", headers=actors["reviewer"]["headers"]).status_code == 200
    assert submit(client, actors, cid).status_code == 200
    assert len(intake_mail) == 1
    with SessionLocal() as db:
        drafts = pe._drafts(db, cid)
        assert [d.payload["draft_sequence"] for d in drafts] == [1, 2]
        assert pe._latest(db, cid, "pe.draft").event_id == drafts[-1].event_id
        assert pe._intake_notice_data(db, cid, drafts[0]) is None
        assert pe._intake_notice_data(db, cid, drafts[-1])["status"] == "sent"


def test_fixed_clock_late_old_completion_does_not_suppress_h1_after_h2(client, actors, intake_mail, monkeypatch):
    cid = create(client, actors); did = documents(cid)
    fixed_notice_clock(monkeypatch, cid)
    tasks, sends = [], []
    monkeypatch.setattr(pe.BackgroundTasks, "add_task", lambda self, fn, *a, **kw: tasks.append((fn, a, kw)))
    assert submit(client, actors, cid).status_code == 200
    original = pe.mail_delivery.send
    def send(*args, **kwargs):
        sends.append(True)
        if len(sends) == 1:
            with SessionLocal() as db:
                doc = db.get(models.DocumentAsset, did)
                old_name = doc.filename; doc.filename = "new-process.pdf"; db.commit()
            assert submit(client, actors, cid).status_code == 200
            fn, a, kw = tasks[1]; fn(*a, **kw)  # D2 completes before D1.
            with SessionLocal() as db:
                db.get(models.DocumentAsset, did).filename = old_name; db.commit()
        original(*args, **kwargs)
    monkeypatch.setattr(pe.mail_delivery, "send", send)
    fn, args, kwargs = tasks[0]; fn(*args, **kwargs)
    assert len(intake_mail) == 2
    with SessionLocal() as db:
        current = pe._latest(db, cid, "pe.draft")
        assert current.payload["draft_sequence"] == 2
        assert pe._intake_notice_data(db, cid, current)["status"] == "sent"
    assert submit(client, actors, cid).status_code == 200
    fn, args, kwargs = tasks[2]; fn(*args, **kwargs)
    assert len(intake_mail) == 3
    assert intake_mail[0]["text"] != intake_mail[1]["text"] == intake_mail[2]["text"]


@pytest.mark.parametrize("different_language", [False, True])
def test_reversed_background_tasks_only_deliver_latest_submission(client, actors, intake_mail, monkeypatch, different_language):
    cid = create(client, actors); documents(cid)
    tasks = []
    monkeypatch.setattr(pe.BackgroundTasks, "add_task", lambda self, fn, *a, **kw: tasks.append((fn, a, kw)))
    assert submit(client, actors, cid).status_code == 200
    assert client.post(f"/pe/cases/{cid}/submit", headers=actors["applicant"]["headers"],
                       json={"lang": "en" if different_language else "ko"}).status_code == 200
    for fn, args, kwargs in reversed(tasks):
        fn(*args, **kwargs)
    assert len(intake_mail) == 1
    with SessionLocal() as db:
        drafts = pe._drafts(db, cid)
        assert pe._intake_notice_data(db, cid, drafts[0]) is None
        assert pe._intake_notice_data(db, cid, drafts[-1])["status"] == "sent"
        assert [n["status"] for n in events(cid, "pe.intake_notice") if n["pe_draft_id"] == drafts[0].event_id] == ["queued"]


@pytest.mark.parametrize("ext", ["mp4", "MOV", "webm", "m4v", "hwp", "DOC", "xls"])
@pytest.mark.parametrize("edition_on", [True, False])
def test_real_attachment_upload_is_stable_before_submit_only_in_edition(client, actors, monkeypatch, ext, edition_on):
    from test_r7_f3 import compound_document
    cid = create(client, actors); draft_ready_documents(cid)
    if not edition_on:
        monkeypatch.delenv("GLHAC_EDITION")
    queued = []
    monkeypatch.setattr(m, "autoparse_enqueue", lambda did, **kw: queued.append(did) or True)
    status = "unsupported" if ext.lower() in ("hwp", "doc", "xls") else "attached"
    raw = (compound_document(ext.lower()) if status == "unsupported" else
           b"\x1a\x45\xdf\xa3webm" if ext == "webm" else b"\x00\x00\x00\x18ftypmp42\x00\x00\x00\x00mp42isom")
    response = client.post(f"/cases/{cid}/documents", headers=actors["applicant"]["headers"],
        json={"filename": "process." + ext, "doc_type": "process_flow", "file_b64": base64.b64encode(raw).decode()})
    assert response.status_code == 200, response.text
    did = response.json()["document_id"]
    assert response.json()["autoparse_queued"] is (not edition_on)
    assert queued == ([] if edition_on else [did])
    with SessionLocal() as db:
        doc = db.get(models.DocumentAsset, did)
        version = doc.row_version
        assert doc.confidence == (0.0 if edition_on else None)
        assert doc.fields == {}
    if not edition_on:
        return
    assert submit(client, actors, cid).status_code == 200
    draft = events(cid, "pe.draft")[-1]
    issues = [r for r in draft["grounds"] if r.get("document_id") == did]
    assert [r["code"] for r in issues] == (["UNSUPPORTED_FORMAT"] if status == "unsupported" else [])
    for section in ("documents", "process"):
        assert draft["sections"][section]["verdict"] == "ready"
        assert draft["sections"][section]["review_required"] is (status == "unsupported")
    with SessionLocal() as db:
        m._verify_doc(db, db.get(models.DocumentAsset, did), db.get(models.CaseApplication, cid))
        db.commit()
        assert db.get(models.DocumentAsset, did).row_version == version
    data = public_intake(client, actors, cid, who="reviewer")
    assert not data["draft_outdated"] and not data["analysis_pending"]
    response = client.post(f"/pe/cases/{cid}/finalize", headers=actors["reviewer"]["headers"],
                           json=finalize_body(pe_draft_id=data["draft"]["event_id"]))
    assert response.status_code == 200, response.text


def draft_ready_documents(cid):
    documents(cid)
    with SessionLocal() as db:
        db.add(models.DocumentAsset(case_id=cid, filename="registration.pdf", doc_type="nib_business_license",
                                   confidence=.99, text_full="Business registration", fields={}))
        db.commit()


def test_video_only_process_has_attachment_ground_instead_of_empty_text(client, actors):
    cid = create(client, actors); draft_ready_documents(cid)
    with SessionLocal() as db:
        doc = db.query(models.DocumentAsset).filter_by(case_id=cid, doc_type="process_flow").one()
        doc.filename = "process.mp4"; doc.text_full = ""; doc.confidence = 0.0; doc.fields = {}
        doc.content_b64 = base64.b64encode(b"video").decode()
        db.commit()
    assert submit(client, actors, cid).status_code == 200
    draft = events(cid, "pe.draft")[-1]
    assert draft["sections"]["documents"]["verdict"] == draft["sections"]["process"]["verdict"] == "ready"
    assert [r["code"] for r in draft["sections"]["process"]["grounds"]] == ["PROCESS_ATTACHED"]


@pytest.mark.parametrize("ext", ["mp4", "hwp"])
def test_zip_attachments_do_not_change_submitted_revision_in_verify_worker(client, actors, monkeypatch, ext):
    from test_r7_f3 import compound_document
    cid = create(client, actors); draft_ready_documents(cid)
    monkeypatch.setattr(m.intake, "classify", lambda *a, **kw:
                        {"doc_type": "process_flow", "confidence": 0.0, "fields": {}})
    raw = (compound_document(ext) if ext == "hwp" else
           b"\x00\x00\x00\x18ftypmp42\x00\x00\x00\x00mp42isom")
    did = upload_and_parse(client, actors, cid, raw, route="zip", filename="process." + ext)
    assert submit(client, actors, cid).status_code == 200
    with SessionLocal() as db:
        doc = db.get(models.DocumentAsset, did)
        before = (doc.row_version, copy.deepcopy(doc.fields), doc.confidence)
        m._verify_doc(db, doc, db.get(models.CaseApplication, cid)); db.commit()
        assert (doc.row_version, doc.fields, doc.confidence) == before
    data = public_intake(client, actors, cid, who="reviewer")
    assert not data["draft_outdated"]
    for section in ("documents", "process"):
        assert data["draft"]["sections"][section]["verdict"] == "ready"
        assert data["draft"]["sections"][section]["review_required"] is (ext != "mp4")


@pytest.mark.parametrize("agency", ["", "   \n\t", "  기관  "])
def test_agency_name_strips_before_fallback_in_config_and_mail(client, actors, intake_mail, monkeypatch, agency):
    monkeypatch.setenv("GLHAC_PE_ORG_NAME", agency)
    expected = agency.strip() or "Halal Pre-Assessment"
    assert client.get("/pe/config").json()["org_name"] == expected
    cid = create(client, actors); documents(cid)
    assert submit(client, actors, cid).status_code == 200
    assert intake_mail[0]["subject"].startswith("[" + expected + "]")


@pytest.mark.parametrize("order", ["serial", "forward", "reverse"])
def test_identical_d0_d1_d2_send_once_in_any_task_order(client, actors, intake_mail, monkeypatch, order):
    cid = create(client, actors); documents(cid)
    fixed_notice_clock(monkeypatch, cid)
    assert submit(client, actors, cid).status_code == 200  # D0 was sent.
    tasks = []
    monkeypatch.setattr(pe.BackgroundTasks, "add_task", lambda self, fn, *a, **kw: tasks.append((fn, a, kw)))
    for _ in range(2):
        assert submit(client, actors, cid).status_code == 200
        assert public_intake(client, actors, cid)["intake_notice"]["status"] == "queued"
        if order == "serial":
            fn, args, kwargs = tasks[-1]; fn(*args, **kwargs)
            assert events(cid, "pe.intake_notice")[-1]["deduplicated"] is True
    for fn, args, kwargs in (reversed(tasks) if order == "reverse" else tasks):
        assert args == (cid,)
        fn(*args, **kwargs)
    assert len(intake_mail) == 1
    assert events(cid, "pe.intake_notice")[-1]["deduplicated"] is True
    with SessionLocal() as db:
        drafts = pe._drafts(db, cid)
        assert len(drafts) == 3
        assert all(pe._intake_notice_data(db, cid, d) is None for d in drafts[:-1])
        assert pe._intake_notice_data(db, cid, drafts[-1])["status"] == "sent"


def test_reaper_never_revives_superseded_sending_draft(client, actors, intake_mail, monkeypatch):
    cid = create(client, actors); documents(cid)
    clock = fixed_notice_clock(monkeypatch, cid)
    claim = abandon_intake_notice(client, actors, cid, monkeypatch, delivered=True)
    old_events = events(cid, "pe.intake_notice")
    assert client.post(f"/pe/cases/{cid}/submit", headers=actors["applicant"]["headers"], json={"lang": "en"}).status_code == 200
    assert len(intake_mail) == 2
    clock.advance(120)
    pe._reap_intake_notices(); pe._reap_intake_notices()
    assert len(intake_mail) == 2
    assert [n for n in events(cid, "pe.intake_notice") if n["pe_draft_id"] == claim["pe_draft_id"]] == old_events
    assert public_intake(client, actors, cid)["intake_notice"]["lang"] == "en"


def test_committed_queue_recovers_after_thirty_seconds_using_current_email(client, actors, intake_mail, monkeypatch):
    cid = create(client, actors); documents(cid)
    clock = fixed_notice_clock(monkeypatch, cid)
    monkeypatch.setattr(pe.BackgroundTasks, "add_task", lambda *a, **kw: None)
    assert submit(client, actors, cid).status_code == 200
    queued = events(cid, "pe.intake_notice")[-1]
    assert queued["status"] == "queued" and queued["attempts"] == 0
    assert_receipt_only(public_intake(client, actors, cid)["intake_notice"])
    with SessionLocal() as db:
        db.get(models.Org, actors["applicant"]["org_id"]).profile_ext = {"company_email": "current@example.test"}
        db.commit()
    pe._reap_intake_notices()
    clock.advance(29); pe._reap_intake_notices()
    assert not intake_mail
    clock.advance(1); pe._reap_intake_notices()
    assert [mail["to"] for mail in intake_mail] == ["current@example.test"]
    staff = public_intake(client, actors, cid, who="reviewer")
    assert staff["draft"]["intake_delivery"] == {"to": "joined@example.test", "lang": "ko"}
    assert events(cid, "pe.intake_notice")[-1]["attempts"] == 1
    assert public_intake(client, actors, cid)["intake_notice"]["status"] == "sent"


def test_immediate_restart_waits_for_sending_lease_then_recovers(client, actors, intake_mail, monkeypatch):
    cid = create(client, actors); documents(cid)
    clock = fixed_notice_clock(monkeypatch, cid)
    claim = abandon_intake_notice(client, actors, cid, monkeypatch)
    assert claim["lease_until"] == clock.now().timestamp() + 120
    # The immediate startup pass cannot take the live lease; later periodic passes can.
    pe._reap_intake_notices()
    clock.advance(119); pe._reap_intake_notices()
    assert not intake_mail
    assert public_intake(client, actors, cid)["intake_notice"]["status"] == "sending"
    with SessionLocal() as db:
        db.get(models.Org, actors["applicant"]["org_id"]).profile_ext = {"company_email": "new@example.test"}
        db.commit()
    clock.advance(1); pe._reap_intake_notices()
    assert [mail["to"] for mail in intake_mail] == ["new@example.test"]
    latest = events(cid, "pe.intake_notice")[-1]
    assert latest["status"] == "sent" and latest["attempts"] == 2
    assert latest["attempt_id"] != claim["attempt_id"]
    clock.advance(120); pe._reap_intake_notices()
    assert len(intake_mail) == 1


@pytest.mark.parametrize("last_crashes", [True, False])
def test_three_attempts_exhaust_recovery_without_more_sends(client, actors, intake_mail, monkeypatch, last_crashes):
    cid = create(client, actors); documents(cid)
    clock = fixed_notice_clock(monkeypatch, cid)
    monkeypatch.setattr(pe.BackgroundTasks, "add_task", lambda *a, **kw: None)
    assert submit(client, actors, cid).status_code == 200
    attempts = []
    class Crash(BaseException): pass
    def fail(*a, **kw):
        attempts.append(True)
        if len(attempts) == 3 and not last_crashes:
            raise RuntimeError("SMTP delivery failed")
        raise Crash()
    monkeypatch.setattr(pe.mail_delivery, "send", fail)
    clock.advance(30)
    for attempt in range(1, 4):
        if attempt == 3 and not last_crashes:
            pe._reap_intake_notices()
        else:
            with pytest.raises(Crash): pe._reap_intake_notices()
        assert events(cid, "pe.intake_notice")[-1]["attempts"] == attempt
        clock.advance(120)
    pe._reap_intake_notices()
    exhausted = events(cid, "pe.intake_notice")[-1]
    assert exhausted["status"] == "failed" and exhausted["reason"] == "retry_exhausted"
    assert exhausted["attempts"] == 3 and len(attempts) == 3
    count = len(events(cid, "pe.intake_notice"))
    for _ in range(3):
        clock.advance(120); pe._reap_intake_notices(); pe._deliver_intake_notice(cid)
    assert len(attempts) == 3 and len(events(cid, "pe.intake_notice")) == count


@pytest.mark.parametrize("verdict", ["ready", "reject", "supplement"])
def test_finalized_latest_draft_blocks_reaper_resend_and_pending_task(client, actors, intake_mail, monkeypatch, verdict):
    cid = create(client, actors); documents(cid)
    clock = fixed_notice_clock(monkeypatch, cid)
    monkeypatch.setattr(pe.BackgroundTasks, "add_task", lambda *a, **kw: None)
    assert submit(client, actors, cid).status_code == 200
    body = finalize_body(verdict, note="Reviewed", doc_request_items=[{"doc_type": "material_list", "note": "Origin"}])
    response = client.post(f"/pe/cases/{cid}/finalize", headers=actors["reviewer"]["headers"], json=body)
    assert response.status_code == 200, response.text
    clock.advance(120); pe._reap_intake_notices()
    assert events(cid, "pe.intake_notice")[-1]["status"] == "queued"
    for who in ("reviewer", "admin"):
        assert client.post(f"/pe/cases/{cid}/intake-notice/resend", headers=actors[who]["headers"]).status_code == 409
    pe._deliver_intake_notice(cid)
    assert not intake_mail
    assert events(cid, "pe.intake_notice")[-1]["status"] == "skipped_finalized"
    notice = public_intake(client, actors, cid)["intake_notice"]
    assert notice["status"] == "skipped_finalized" and notice["action_count"] > 0


def test_resend_commits_queue_before_scheduling_and_recovery_handles_lost_task(client, actors, intake_mail, monkeypatch):
    cid = create(client, actors); documents(cid)
    clock = fixed_notice_clock(monkeypatch, cid)
    with monkeypatch.context() as patch:
        def fail(*a, **kw): raise RuntimeError("delivery failed")
        patch.setattr(pe.mail_delivery, "send", fail)
        assert submit(client, actors, cid).status_code == 200
    assert events(cid, "pe.intake_notice")[-1]["status"] == "failed"
    tasks = []
    def schedule(self, fn, *args, **kwargs):
        assert events(cid, "pe.intake_notice")[-1]["status"] == "queued"
        tasks.append((fn, args, kwargs))
    monkeypatch.setattr(pe.BackgroundTasks, "add_task", schedule)
    response = client.post(f"/pe/cases/{cid}/intake-notice/resend", headers=actors["reviewer"]["headers"])
    assert response.status_code == 200 and response.json() == {"ok": True, "case_id": cid}
    assert len(tasks) == 1 and tasks[0][1] == (cid,)
    assert public_intake(client, actors, cid)["intake_notice"]["status"] == "queued"
    clock.advance(30); pe._reap_intake_notices()
    assert len(intake_mail) == 1 and len(events(cid, "pe.draft")) == 1


def test_submission_rolls_back_draft_if_queued_notice_cannot_commit(client, actors, intake_mail, monkeypatch):
    cid = create(client, actors); documents(cid)
    fixed_notice_clock(monkeypatch, cid)
    queue = pe._queue_intake_notice
    def fail(*args, **kwargs):
        queue(*args, **kwargs)
        raise RuntimeError("queue commit failure")
    monkeypatch.setattr(pe, "_queue_intake_notice", fail)
    with pytest.raises(RuntimeError, match="queue commit failure"):
        submit(client, actors, cid)
    assert not events(cid, "pe.draft") and not events(cid, "pe.intake_notice") and not intake_mail


def test_same_timestamp_legacy_notice_uses_row_insertion_order(client, actors, intake_mail, monkeypatch):
    cid = create(client, actors); documents(cid)
    fixed_notice_clock(monkeypatch, cid)
    monkeypatch.setattr(pe.BackgroundTasks, "add_task", lambda *a, **kw: None)
    assert submit(client, actors, cid).status_code == 200
    with SessionLocal() as db:
        c = m._lock_case(db, cid)
        draft = pe._latest(db, cid, "pe.draft")
        inserted = [m.sm.record_event(db, c, c.status, c.status, "pe.intake_notice", payload={
            "pe_draft_id": draft.event_id, "status": status}) for status in ("sending", "failed", "queued")]
        db.commit()
        assert len({e.created_at for e in inserted}) == 1
        assert inserted[0].event_id > inserted[-1].event_id
        assert pe._intake_notice_data(db, cid, draft)["status"] == "queued"
        assert pe._notice_events(db, cid)[0].event_id == inserted[-1].event_id


def test_reaper_limits_batch_to_twenty_and_excludes_old_drafts_without_json_sql(client, actors, intake_mail, monkeypatch):
    from sqlalchemy import event
    cid = create(client, actors); documents(cid)
    clock = fixed_notice_clock(monkeypatch, cid)
    monkeypatch.setattr(pe.BackgroundTasks, "add_task", lambda *a, **kw: None)
    assert submit(client, actors, cid).status_code == 200
    clock.advance(8 * 86400)
    recent = []
    for _ in range(21):
        # Legacy history can contain several active cases in the same org.
        # Seed those rows through the shared factory, outside the edition guard.
        with SessionLocal() as db:
            current = m.create_case(m.schemas.CaseCreate(company_name="PE Co <script>"), actors["applicant"], db)["case_id"]
        documents(current)
        assert submit(client, actors, current).status_code == 200
        recent.append(current)
    clock.advance(30)
    statements = []
    with SessionLocal() as db: engine = db.get_bind()
    def capture(conn, cursor, statement, *args): statements.append(statement.lower())
    event.listen(engine, "before_cursor_execute", capture)
    try:
        pe._reap_intake_notices()
    finally:
        event.remove(engine, "before_cursor_execute", capture)
    assert len(intake_mail) == 20
    assert not any("json_" in sql for sql in statements)
    assert any("workflow_event.created_at >=" in sql and "distinct" in sql for sql in statements)
    pe._reap_intake_notices()
    assert len(intake_mail) == 21
    assert events(cid, "pe.intake_notice")[-1]["status"] == "queued"
    assert all(events(current, "pe.intake_notice")[-1]["status"] == "sent" for current in recent)
