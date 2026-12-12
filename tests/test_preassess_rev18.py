"""Review 18: lifecycle, item isolation, applicant revisions and readable staff mail."""
import base64
import copy
from concurrent.futures import ThreadPoolExecutor

import pytest

from app import main as m, models, preassess_cases as cases, preassess_reviewer_mail as reports
from app.db import SessionLocal
from app.routers import preassess_edition as pe
from test_preassess_edition import actors, client, create, documents, submit, finalize_body, events, fixed_notice_clock
from test_preassess_workspace import collision, detail, upload


def finalize(client, actors, cid, verdict="ready", items=()):
    return client.post(f"/pe/cases/{cid}/finalize", headers=actors["reviewer"]["headers"],
        json=finalize_body(verdict, note="Reviewed", doc_request_items=list(items)))


def complete(did, **fields):
    with SessionLocal() as db:
        doc = db.get(models.DocumentAsset, did)
        doc.confidence = .99
        doc.text_full = "Supplementary evidence"
        doc.fields = fields
        db.commit()


def action_count(client, actors, cid):
    return next(c for c in client.get("/pe/cases", headers=actors["admin"]["headers"]).json()["items"]
                if c["case_id"] == cid)["applicant_action_count"]


@pytest.mark.parametrize("verdict", ["ready", "reject"])
def test_final_history_cannot_be_closed_as_duplicate(client, actors, verdict):
    first, second = collision(client, actors)
    assert finalize(client, actors, first, verdict).status_code == 200
    create(client, actors)  # A later application must leave the finalized history intact.
    old = detail(client, actors, first, "admin")
    assert old["duplicate_cases"] and not old["can_close_duplicate"]
    response = client.post(f"/pe/cases/{first}/close-duplicate", headers=actors["admin"]["headers"],
                           json={"reason": "Later registration collision"})
    assert response.status_code == 409 and response.json()["detail"]["code"] == "ALREADY_FINALIZED"
    assert detail(client, actors, first, "admin")["result"] == old["result"]
    assert not events(first, "pe.closed_duplicate")


def test_close_removes_warning_and_admin_reopens_exact_state_with_audit(client, actors):
    first, second = collision(client, actors)
    with SessionLocal() as db:
        before_status = db.get(models.CaseApplication, second).status
        before_docs = [(d.document_id, d.content_b64, copy.deepcopy(d.fields)) for d in pe._documents(db, second)]
    close_path = f"/pe/cases/{second}/close-duplicate"
    reopen_path = f"/pe/cases/{second}/reopen-duplicate"
    assert client.post(close_path, headers=actors["reviewer"]["headers"], json={"reason": "Duplicate"}).status_code == 200
    assert detail(client, actors, first, "admin")["duplicate_cases"] == []
    assert not detail(client, actors, first, "admin")["can_close_duplicate"]
    listed = client.get("/pe/cases", headers=actors["admin"]["headers"]).json()["items"]
    assert next(row for row in listed if row["case_id"] == first)["duplicate_cases"] == []
    for who in ("reviewer", "other"):
        assert not detail(client, actors, second, who).get("can_reopen_duplicate")
        assert client.post(reopen_path, headers=actors[who]["headers"], json={"reason": "Restore"}).status_code == 403
    assert detail(client, actors, second, "admin")["can_reopen_duplicate"]
    assert client.post(reopen_path, headers=actors["admin"]["headers"], json={"reason": " "}).status_code == 422
    assert client.post(reopen_path, headers=actors["admin"]["headers"], json={"reason": "Ownership verified"}).status_code == 200
    assert client.post(reopen_path, headers=actors["admin"]["headers"], json={"reason": "Again"}).status_code == 409
    current = detail(client, actors, second, "admin")
    assert current["status"] == "in_review" and current["active"] and current["closure"] is None
    with SessionLocal() as db:
        assert db.get(models.CaseApplication, second).status == before_status
        assert [(d.document_id, d.content_b64, d.fields) for d in pe._documents(db, second)] == before_docs
        audit = pe._latest(db, second, "pe.reopened_duplicate")
        assert audit.actor_type == "admin" and audit.actor_id == actors["admin"]["uid"]
        assert audit.payload == {"reason": "Ownership verified", "closure_event_id": pe._latest(db, second, "pe.closed_duplicate").event_id}


def test_reopen_and_new_application_share_one_active_case_lock(client, actors):
    _, second = collision(client, actors)
    assert client.post(f"/pe/cases/{second}/close-duplicate", headers=actors["admin"]["headers"], json={"reason": "Duplicate"}).status_code == 200
    def request(which):
        if which:
            return client.post("/pe/cases", headers=actors["other"]["headers"], json={})
        return client.post(f"/pe/cases/{second}/reopen-duplicate", headers=actors["admin"]["headers"], json={"reason": "Restore"})
    with ThreadPoolExecutor(max_workers=2) as pool:
        responses = list(pool.map(request, [False, True]))
    assert sorted(r.status_code for r in responses) == [200, 409]
    assert next(r for r in responses if r.status_code == 409).json()["detail"]["code"] == "ACTIVE_CASE_EXISTS"


@pytest.mark.parametrize("verdict", ["ready", "reject"])
def test_previously_closed_final_can_be_restored_without_losing_verdict(client, actors, verdict):
    cid = create(client, actors); documents(cid); submit(client, actors, cid)
    assert finalize(client, actors, cid, verdict).status_code == 200
    with SessionLocal() as db:
        c = m._lock_case(db, cid)
        m.sm.record_event(db, c, c.status, "cancelled", "pe.closed_duplicate", "admin", actors["admin"]["uid"], {"reason": "Old bug"})
        c.status = "cancelled"; db.commit()
    create(client, actors)
    response = client.post(f"/pe/cases/{cid}/reopen-duplicate", headers=actors["admin"]["headers"], json={"reason": "Restore final history"})
    assert response.status_code == 200, response.text
    assert detail(client, actors, cid)["status"] == verdict
    assert not detail(client, actors, cid)["active"]


@pytest.mark.parametrize("kind", ["halal_certificate", "other"])
def test_same_type_requested_items_never_borrow_explicit_uploads(client, actors, kind):
    cid = create(client, actors); documents(cid); submit(client, actors, cid)
    requests = [{"doc_type": kind, "custom": f"Evidence {i}", "note": f"Material {i}"} for i in range(2)]
    assert finalize(client, actors, cid, "supplement", requests).status_code == 200
    rows = [r for r in detail(client, actors, cid)["supplement_items"] if r["code"] == "doc_request"]
    response, _ = upload(client, actors, cid, rows[0]); did = response.json()["document_id"]
    current = {r["item_id"]: r for r in detail(client, actors, cid)["supplement_items"]}
    assert current[rows[0]["item_id"]]["document_ids"] == [did]
    assert current[rows[1]["item_id"]]["document_ids"] == []
    assert current[rows[1]["item_id"]]["status"] == "missing"
    assert events(cid, "pe.supplement_upload")[-1]["item_id"] == rows[0]["item_id"]
    # Untargeted uploads keep the existing type-based matching behavior.
    general, _ = upload(client, actors, cid, doc_type=kind)
    current = {r["item_id"]: r for r in detail(client, actors, cid)["supplement_items"]}
    assert current[rows[1]["item_id"]]["document_ids"] == [general.json()["document_id"]]


def test_intake_renewal_and_material_evidence_are_isolated(client, actors):
    cid = create(client, actors); documents(cid)
    with SessionLocal() as db:
        db.add(models.DocumentAsset(case_id=cid, filename="expired.pdf", doc_type="halal_certificate", confidence=.99,
            text_full="Halal Certificate\nCertificate No: CERT-A\nValid until: 2020-01-01",
            fields={"cert_no": "CERT-A", "expiry_date": "2020-01-01"}))
        db.add(models.DocumentAsset(case_id=cid, filename="ingredients.xlsx", doc_type="material_list", confidence=.99,
            text_full="Material Gelatin", fields={"_material_pending": [{"value": "Gelatin"}]}))
        db.commit()
    submit(client, actors, cid)
    rows = [r for r in detail(client, actors, cid)["supplement_items"] if r["doc_type"] == "halal_certificate"]
    renewal = next(r for r in rows if r["code"] == "certificate_renewal")
    material = next(r for r in rows if r["code"] == "material_evidence")
    response, _ = upload(client, actors, cid, renewal)
    current = {r["item_id"]: r for r in detail(client, actors, cid)["supplement_items"]}
    assert current[renewal["item_id"]]["document_ids"] == [response.json()["document_id"]]
    assert current[material["item_id"]]["status"] == "missing"


def test_item_uses_every_uploaded_file_status(client, actors):
    cid = create(client, actors); documents(cid); submit(client, actors, cid)
    assert finalize(client, actors, cid, "supplement", [{"doc_type": "process_flow"}]).status_code == 200
    item = next(r for r in detail(client, actors, cid)["supplement_items"] if r["code"] == "doc_request")
    first, _ = upload(client, actors, cid, item)
    second, _ = upload(client, actors, cid, item)
    one, two = first.json()["document_id"], second.json()["document_id"]
    def status():
        return next(r for r in detail(client, actors, cid)["supplement_items"] if r["item_id"] == item["item_id"])["status"]
    complete(two)
    assert status() == "analyzing"
    complete(one, _parse_error="FAILED")
    assert status() == "recheck"
    complete(one)
    assert status() == "submitted"


@pytest.mark.parametrize("targeted", [True, False])
@pytest.mark.parametrize("same_time", [True, False])
def test_full_intake_request_resubmit_review_finalize_flow(client, actors, monkeypatch, targeted, same_time):
    cid = create(client, actors); documents(cid)
    if same_time:
        fixed_notice_clock(monkeypatch, cid)
    submit(client, actors, cid)
    initial = detail(client, actors, cid)
    assert initial["stage"] == "intake"
    for item in initial["supplement_items"]:
        assert item["code"] == "missing_document"
        response, _ = upload(client, actors, cid, item)
        complete(response.json()["document_id"])
    assert submit(client, actors, cid).status_code == 200
    assert detail(client, actors, cid)["stage"] == "review"
    assert action_count(client, actors, cid) == 0
    assert finalize(client, actors, cid, "supplement", [{"doc_type": "process_flow", "note": "New process"}]).status_code == 200
    item = next(r for r in detail(client, actors, cid)["supplement_items"] if r["code"] == "doc_request")
    assert item["active"] and item["status"] == "missing" and action_count(client, actors, cid) == 1
    response, _ = upload(client, actors, cid, item if targeted else None, doc_type="process_flow")
    did = response.json()["document_id"]; complete(did, process_steps=["Updated process"])
    assert submit(client, actors, cid).status_code == 200
    for who in ("applicant", "reviewer", "admin"):
        current = detail(client, actors, cid, who)
        assert current["status"] == "in_review" and current["stage"] == "review"
        assert not current["draft_outdated"] and not any(r["active"] for r in current["supplement_items"])
        old = next(r for r in current["supplement_items"] if r["item_id"] == item["item_id"])
        assert old["status"] == "submitted" and old["document_ids"] == [did]
    assert action_count(client, actors, cid) == 0
    assert upload(client, actors, cid, item)[0].status_code == 422
    # A new request round cannot reuse the preceding round's documents.
    assert finalize(client, actors, cid, "supplement", [{"doc_type": "process_flow", "note": "Second request"}]).status_code == 200
    newest = next(r for r in detail(client, actors, cid)["supplement_items"] if r["code"] == "doc_request" and r["active"])
    assert newest["item_id"] != item["item_id"] and newest["status"] == "missing"
    response, _ = upload(client, actors, cid, newest if targeted else None, doc_type="process_flow")
    complete(response.json()["document_id"], process_steps=["Final process"])
    old = next(r for r in detail(client, actors, cid)["supplement_items"] if r["item_id"] == item["item_id"])
    assert old["document_ids"] == [did]
    submit(client, actors, cid)
    assert finalize(client, actors, cid).status_code == 200
    assert detail(client, actors, cid)["status"] == "ready" and action_count(client, actors, cid) == 0


@pytest.mark.parametrize("role", ["applicant", "auditor", "system"])
@pytest.mark.parametrize("changed", [False, True])
@pytest.mark.parametrize("legacy", [False, True])
def test_only_changed_applicant_reanalysis_invalidates_both_views(client, actors, monkeypatch, role, changed, legacy):
    cid = create(client, actors); did = documents(cid)
    with SessionLocal() as db:
        d = db.get(models.DocumentAsset, did)
        d.content_b64 = base64.b64encode(b"stored original").decode()
        d.text_full = "Original process"; d.fields = {"process_steps": ["Original"]}; db.commit()
    if legacy:
        original = m.sm.record_event
        def old_snapshot(*args, **kwargs):
            if len(args) > 7 and args[4] == "pe.draft":
                payload = dict(args[7]); payload.pop("applicant_document_revision", None)
                args = (*args[:7], payload)
            return original(*args, **kwargs)
        monkeypatch.setattr(m.sm, "record_event", old_snapshot)
    submit(client, actors, cid)
    monkeypatch.setattr(m.intake, "parse_file", lambda *a, **kw: "Changed process" if changed else "Original process")
    parsed = {"doc_type": "process_flow", "confidence": .99, "fields": {"process_steps": ["Changed" if changed else "Original"]}}
    monkeypatch.setattr(m.intake, "classify", lambda *a, **kw: copy.deepcopy(parsed))
    monkeypatch.setattr(m.intake, "parse_typed_text", lambda *a, **kw: copy.deepcopy(parsed))
    with SessionLocal() as db:
        m._reprocess_doc(db, db.get(models.DocumentAsset, did), db.get(models.CaseApplication, cid), apply=False,
                         actor_role=role, actor_id=actors["applicant"]["uid"], keep_doc_type=True)
    expected = changed and role == "applicant"
    applicant, staff = detail(client, actors, cid), detail(client, actors, cid, "reviewer")
    assert applicant["draft_outdated"] == staff["draft_outdated"] == staff["review_outdated"] == expected
    response = finalize(client, actors, cid)
    if expected:
        assert response.status_code == 409 and response.json()["detail"]["code"] == "DRAFT_OUTDATED"
        submit(client, actors, cid)
        assert not detail(client, actors, cid, "reviewer")["review_outdated"]
        assert finalize(client, actors, cid).status_code == 200
    else:
        assert response.status_code == 200, response.text


def test_applicant_reprocess_authorization_and_worker_identity(client, actors, monkeypatch):
    import queue
    cid = create(client, actors); did = documents(cid)
    with SessionLocal() as db:
        db.get(models.DocumentAsset, did).content_b64 = base64.b64encode(b"stored").decode(); db.commit()
    submit(client, actors, cid)
    monkeypatch.setattr(m, "autoparse_enqueue", original_enqueue)
    monkeypatch.setattr(m, "_AUTOPARSE", True)
    monkeypatch.setattr(m, "_autoparse_q", queue.Queue())
    monkeypatch.setattr(m, "_autoparse_inflight", set())
    path = f"/pe/cases/{cid}/documents/{did}/reprocess"
    for who in ("other", "auditor", "consultant"):
        assert client.post(path, headers=actors[who]["headers"]).status_code == 403
    assert client.post(path, headers=actors["applicant"]["headers"]).status_code == 200
    item = m._autoparse_q.get_nowait()
    assert item == (did, True, {"actor_role": "applicant", "actor_id": actors["applicant"]["uid"]})
    pending = iter([item]); seen = []
    monkeypatch.setattr(m._autoparse_q, "get", lambda: next(pending))
    monkeypatch.setattr(m, "_reprocess_doc", lambda *a, **kw: seen.append(kw))
    with pytest.raises(StopIteration):
        m._autoparse_worker()
    assert seen == [{"keep_doc_type": True, "actor_role": "applicant", "actor_id": actors["applicant"]["uid"]}]
    assert finalize(client, actors, cid).status_code == 200
    assert client.post(path, headers=actors["applicant"]["headers"]).status_code == 409


original_enqueue = m.autoparse_enqueue


def test_applicant_revision_advances_even_when_reusing_an_earlier_content_hash(client, actors, monkeypatch):
    cid = create(client, actors); did = documents(cid)
    with SessionLocal() as db:
        db.get(models.DocumentAsset, did).content_b64 = base64.b64encode(b"stored").decode(); db.commit()
    parsed = {"doc_type": "process_flow", "confidence": .99, "fields": {"process_steps": ["Applicant revision"]}}
    monkeypatch.setattr(m.intake, "parse_file", lambda *a, **kw: "Applicant revision")
    monkeypatch.setattr(m.intake, "classify", lambda *a, **kw: copy.deepcopy(parsed))
    monkeypatch.setattr(m.intake, "parse_typed_text", lambda *a, **kw: copy.deepcopy(parsed))
    def reprocess():
        with SessionLocal() as db:
            m._reprocess_doc(db, db.get(models.DocumentAsset, did), db.get(models.CaseApplication, cid), apply=False,
                             actor_role="applicant", actor_id=actors["applicant"]["uid"], keep_doc_type=True)
    reprocess(); submit(client, actors, cid)
    with SessionLocal() as db:
        db.get(models.DocumentAsset, did).text_full = "Internal parsing revision"; db.commit()
    assert not detail(client, actors, cid)["draft_outdated"]
    submit(client, actors, cid)
    reprocess()
    assert detail(client, actors, cid, "reviewer")["review_outdated"]


def test_legacy_request_keeps_general_upload_after_resubmission(client, actors, monkeypatch):
    original = m.sm.record_event
    def old_snapshot(*args, **kwargs):
        if len(args) > 7 and args[4] in ("pe.draft", "preassess.doc_request"):
            payload = dict(args[7])
            keys = ("submitted_request_round", "supplement_submissions", "applicant_document_revision") if args[4] == "pe.draft" else ("document_ids", "pe_draft_id")
            for key in keys:
                payload.pop(key, None)
            args = (*args[:7], payload)
        return original(*args, **kwargs)
    monkeypatch.setattr(m.sm, "record_event", old_snapshot)
    cid = create(client, actors); documents(cid); submit(client, actors, cid)
    assert finalize(client, actors, cid, "supplement", [{"doc_type": "process_flow"}]).status_code == 200
    response, _ = upload(client, actors, cid, doc_type="process_flow")
    did = response.json()["document_id"]; complete(did)
    submit(client, actors, cid)
    item = next(row for row in detail(client, actors, cid)["supplement_items"] if row["code"] == "doc_request")
    assert not item["active"] and item["status"] == "submitted" and item["document_ids"] == [did]


def test_unchanged_applicant_reanalysis_ignores_automatic_application_metadata(client, actors, monkeypatch):
    cid = create(client, actors); did = documents(cid)
    with SessionLocal() as db:
        d = db.get(models.DocumentAsset, did)
        d.content_b64 = base64.b64encode(b"stored").decode()
        parsed = {"doc_type": d.doc_type, "confidence": d.confidence, "fields": copy.deepcopy(d.fields)}
        text = d.text_full; db.commit()
    submit(client, actors, cid)
    monkeypatch.setattr(m.intake, "parse_file", lambda *a, **kw: text)
    monkeypatch.setattr(m.intake, "classify", lambda *a, **kw: copy.deepcopy(parsed))
    monkeypatch.setattr(m.intake, "parse_typed_text", lambda *a, **kw: copy.deepcopy(parsed))
    def automatic_application(db, c, agg, *, documents, **kwargs):
        d = documents[0]
        d.fields = {**d.fields, "_scope_pending": [{"kind": "material_names", "value": "Water"}]}
        return {"skipped": True}
    monkeypatch.setattr(m, "_apply_agg_to_case", automatic_application)
    with SessionLocal() as db:
        m._reprocess_doc(db, db.get(models.DocumentAsset, did), db.get(models.CaseApplication, cid),
                         actor_role="applicant", actor_id=actors["applicant"]["uid"], keep_doc_type=True)
    assert events(cid, "documents.reprocess")[-1]["content_changed"] is False
    assert not detail(client, actors, cid)["draft_outdated"]
    assert not detail(client, actors, cid, "reviewer")["review_outdated"]
    assert finalize(client, actors, cid).status_code == 200


@pytest.mark.parametrize("lang", ["ko", "en", "id"])
def test_staff_priority_groups_reasons_translates_fields_caps_and_escapes(lang):
    fields = ["company_name", "address", "nib", "email", "phone", "responsible_person"] + [f"field_{i}" for i in range(24)]
    conflicts = [{"field": f, "reason": "ownership_unconfirmed"} for f in fields]
    conflicts += [{"field": f, "code": "NIB_ALREADY_USED", "used_case_id": "case-A", "used_by": "<script>Company</script>"} for f in fields]
    row = {"code": "OWNERSHIP_MISMATCH", "document_id": "doc-A", "filename": "<img>" + "x" * 800,
           "text": "company_name: ownership_unconfirmed; nib: NIB_ALREADY_USED", "conflicts": conflicts}
    warning = {"code": "VERIFY_WARN", "section": "documents", "document_id": "doc-B", "filename": "flow.pdf",
               "params": {"fields": "process_steps, measurements.ethanol_pct"}}
    draft = {"grounds": [row, copy.deepcopy(row), warning, copy.deepcopy(warning)]}
    original = copy.deepcopy(draft)
    tr = pe._dictionary()[lang]
    rows = reports.priority_table(draft, lang, tr)
    assert len(rows) == 3
    assert tr["reviewer_ownership"].format(count=30) in rows[0][1]
    assert tr["reviewer_fields_more"].format(count=25) in rows[0][1]
    assert all(len(cell) <= reports.CELL_LIMIT for row in rows for cell in row)
    _, plain, markup = reports.render("case", "Company", draft, lang, at="2026-12-12T01:00:00Z")
    assert "ownership_unconfirmed" not in plain and "NIB_ALREADY_USED" not in markup
    assert "company_name" not in plain and "measurements.ethanol_pct" not in plain
    assert "<script>" not in markup and "&lt;script&gt;" in markup
    assert draft == original


def test_legacy_priority_text_is_human_readable_and_duplicate_rows_merge():
    draft = {"grounds": [{"code": "VERIFY_WARN", "section": "documents", "filename": "old.pdf",
        "text": "서류 확인 필요(company_name, address, city, zip, phone, issuer)."}] * 3}
    rows = reports.priority_table(draft, "ko", pe._dictionary()["ko"])
    assert len(rows) == 1 and "회사명" in rows[0][1] and "외 1개" in rows[0][1]
    assert "company_name" not in rows[0][1]
