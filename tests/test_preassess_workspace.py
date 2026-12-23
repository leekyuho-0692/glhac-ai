"""Case lifecycle, staff projections, supplements and reviewer report delivery."""
import base64
import copy
import hashlib
import json
import re
import uuid
from concurrent.futures import ThreadPoolExecutor
from html import escape

import fitz
import pytest
from sqlalchemy import event

from app import main as m, models, preassess_cases as cases, preassess_reviewer_mail as reports
from app.db import SessionLocal
from app.routers import preassess_edition as pe
from test_preassess_edition import (actors, client, create, documents, events, submit,
                                   finalize_body, fixed_notice_clock, complete_intake, intake_fallback, upload_and_parse)


def detail(client, actors, cid, who="applicant", lang="ko"):
    response = client.get(f"/pe/cases/{cid}?lang={lang}", headers=actors[who]["headers"])
    assert response.status_code == 200, response.text
    return response.json()


@pytest.mark.parametrize("address_field", ["address", "factory_address"])
def test_facility_alternative_fulfillment_receipt_priority_recommendation_and_list(client, actors, address_field):
    cid = create(client, actors); complete_intake(cid)
    with SessionLocal() as db:
        c = db.get(models.CaseApplication, cid)
        original = pe._build_draft(db, c, pe._documents(db, cid))
        db.query(models.DocumentAsset).filter_by(case_id=cid, doc_type="factory_registration").delete()
        c.address = c.factory_address = None
        setattr(c, address_field, "서울시 생산 시설 주소")
        db.commit()
    # The list before the first draft uses the same evidence rule.
    row = next(r for r in client.get("/pe/cases", headers=actors["admin"]["headers"]).json()["items"] if r["case_id"] == cid)
    assert row["missing_required_count"] == 0
    assert submit(client, actors, cid).status_code == 200
    draft = events(cid, "pe.draft")[-1]
    assert draft["recommendation"] == original["recommendation"]
    assert draft["sections"]["documents"]["verdict"] == original["sections"]["documents"]["verdict"]
    assert draft["list_summary"]["missing_required_count"] == 0
    priority = [r for r in cases.priority_rows(draft) if r["code"] == "PRODUCTION_FACILITY_ADDRESS_REVIEW"]
    assert len(priority) == 1 and priority[0]["blocking"] is False
    for lang in ("ko", "en", "id"):
        tr = pe._dictionary()[lang]
        check = draft["intake_checks"][lang]
        assert check["facility_evidence"]["status"] == "alternative"
        assert check["facility_evidence"]["status_label"] == tr["checklist_alternative"]
        assert check["ok"] and not check["missing"] and not check["actions"]
        public = detail(client, actors, cid, lang=lang)
        assert public["facility_evidence"] == check["facility_evidence"]
        assert not public["supplement_items"] and public["result"] is None and "draft" not in public
        assert priority[0]["text_by_lang"][lang] == tr["production_facility_review"]
        for content in pe._intake_mail(cid, check)[1:]:
            assert tr["intake_action_facility_missing"] not in content
            assert tr["production_facility_review"] not in content
        for content in reports.render(cid, "Example", draft, lang, at="2026-12-14T01:00:00Z")[1:]:
            assert content.count(tr["production_facility_review"]) == 1
            assert tr["intake_action_facility_missing"] not in content
    row = next(r for r in client.get("/pe/cases", headers=actors["admin"]["headers"]).json()["items"] if r["case_id"] == cid)
    assert row["missing_required_count"] == 0 and row["priority_count"] >= 1
    assert not events(cid, "pe.finalized")


@pytest.mark.parametrize("scenario", ["nothing", "address_only", "registration_only", "blank_address", "unreadable_registration", "facility"])
def test_facility_evidence_missing_and_direct_evidence(client, actors, scenario):
    cid = create(client, actors)
    with SessionLocal() as db:
        c = db.get(models.CaseApplication, cid)
        c.address = "Seoul" if scenario in ("address_only", "unreadable_registration") else " \t " if scenario == "blank_address" else None
        if scenario not in ("nothing", "address_only"):
            db.add(models.DocumentAsset(case_id=cid, filename="evidence.pdf", confidence=.99, fields={},
                doc_type="factory_registration" if scenario == "facility" else "nib_business_license",
                text_full="" if scenario == "unreadable_registration" else "Readable registration"))
        db.commit()
        for lang in ("ko", "en", "id"):
            tr = pe._dictionary()[lang]
            check = pe._intake_check(db, c, lang)
            missing = scenario != "facility"
            assert check["facility_evidence"]["status"] == ("missing" if missing else "submitted")
            actions = [a for a in check["actions"] if a.get("doc_type") == "factory_registration"]
            assert len(actions) == int(missing)
            if missing:
                assert actions[0]["text"] == tr["intake_action_facility_missing"]
                for content in pe._intake_mail(cid, check)[1:]:
                    assert tr["intake_action_facility_missing"] in content
                    assert tr["production_facility_evidence"] in content


def test_existing_facility_draft_is_unchanged_until_resubmission(client, actors):
    cid = create(client, actors); complete_intake(cid)
    with SessionLocal() as db:
        c = db.get(models.CaseApplication, cid); c.address = c.factory_address = None
        db.query(models.DocumentAsset).filter_by(case_id=cid, doc_type="factory_registration").delete()
        db.commit()
    assert submit(client, actors, cid).status_code == 200
    with SessionLocal() as db:
        draft = pe._latest(db, cid, "pe.draft")
        legacy = copy.deepcopy(draft.payload)
        for check in legacy["intake_checks"].values():
            check.pop("facility_evidence")
            next(r for r in check["missing"] if r["doc_type"] == "factory_registration")["label"] = "공장등록증"
        draft.payload = legacy
        db.get(models.CaseApplication, cid).address = "Seoul"
        db.commit(); draft_id = draft.event_id
    public = detail(client, actors, cid)
    assert public["facility_evidence"]["status"] == "alternative"
    assert public["intake_check"] == legacy["intake_checks"]["ko"]
    assert public["supplement_items"][0]["label"] == "생산 시설 증빙"
    assert client.get("/pe/config").json()["doc_types"]["ko"]["factory_registration"] == "생산 시설 증빙"
    assert submit(client, actors, cid).status_code == 200
    assert events(cid, "pe.draft")[-1]["intake_checks"]["ko"]["facility_evidence"]["status"] == "alternative"
    with SessionLocal() as db:
        assert db.get(models.WorkflowEvent, draft_id).payload == legacy


@pytest.mark.parametrize("initial_status", ["missing", "alternative", "submitted"])
def test_facility_checklist_tracks_upload_and_deletion_without_rewriting_draft(client, actors, intake_fallback, initial_status):
    cid = create(client, actors); documents(cid)
    with SessionLocal() as db:
        if initial_status != "missing":
            db.add(models.DocumentAsset(case_id=cid, filename="evidence.pdf", confidence=.99, fields={},
                doc_type="factory_registration" if initial_status == "submitted" else "nib_business_license",
                text_full="Readable registration"))
        db.get(models.CaseApplication, cid).address = "서울시"
        db.commit()
    assert submit(client, actors, cid).status_code == 200
    snapshot = copy.deepcopy(events(cid, "pe.draft")[-1])
    assert snapshot["intake_checks"]["ko"]["facility_evidence"]["status"] == initial_status
    if initial_status != "submitted":
        with fitz.open() as pdf:
            pdf.new_page().insert_text((40, 60), "공장등록증\n업체명: 아미라\n소재지: 서울시", fontname="korea")
            raw = pdf.tobytes()
        upload_and_parse(client, actors, cid, raw, filename="공장등록증_아미라.pdf")
    for lang in ("ko", "en", "id"):
        public = detail(client, actors, cid, lang=lang)
        assert public["facility_evidence"]["status"] == "submitted"
        assert public["intake_check"] == snapshot["intake_checks"][lang]
    with SessionLocal() as db:
        db.query(models.DocumentAsset).filter_by(case_id=cid, doc_type="factory_registration").delete()
        db.commit()
    assert detail(client, actors, cid)["facility_evidence"]["status"] == ("alternative" if initial_status == "alternative" else "missing")
    with SessionLocal() as db:
        db.query(models.DocumentAsset).filter_by(case_id=cid, doc_type="nib_business_license").delete()
        db.commit()
    for lang in ("ko", "en", "id"):
        public = detail(client, actors, cid, lang=lang)
        assert public["facility_evidence"]["status"] == "missing"
        assert public["intake_check"] == snapshot["intake_checks"][lang]
    assert events(cid, "pe.draft") == [snapshot]


def upload(client, actors, cid, item=None, **extra):
    with fitz.open() as pdf:
        pdf.new_page().insert_text((30, 30), "Supplementary document")
        raw = pdf.tobytes()
    body = {"filename": "supplement.pdf", "file_b64": base64.b64encode(raw).decode(),
            "upload_id": uuid.uuid4().hex, **extra}
    if item:
        body.update(doc_type=item["doc_type"], supplement_item_id=item["item_id"])
    return client.post(f"/cases/{cid}/documents", headers=actors["applicant"]["headers"], json=body), body


@pytest.mark.parametrize("verdict,allowed", [(None, False), ("supplement", False), ("ready", True), ("reject", True)])
def test_one_active_case_and_history_after_final(client, actors, verdict, allowed):
    cid = create(client, actors)
    if verdict:
        documents(cid); assert submit(client, actors, cid).status_code == 200
        response = client.post(f"/pe/cases/{cid}/finalize", headers=actors["reviewer"]["headers"],
            json=finalize_body(verdict, note="Reviewed", doc_request_items=[{"doc_type": "material_list", "note": "Origin"}]))
        assert response.status_code == 200, response.text
    response = client.post("/pe/cases", headers=actors["applicant"]["headers"], json={})
    assert response.status_code == (200 if allowed else 409)
    if not allowed:
        assert response.json()["detail"] == {"code": "ACTIVE_CASE_EXISTS", "case_id": cid}
    items = client.get("/pe/cases", headers=actors["applicant"]["headers"]).json()["items"]
    assert len(items) == (2 if allowed else 1)
    assert next(c for c in items if c["case_id"] == cid)["active"] is not allowed


def test_concurrent_creation_serializes_the_empty_org(client, actors):
    def request(_):
        return client.post("/pe/cases", headers=actors["applicant"]["headers"], json={})
    with ThreadPoolExecutor(max_workers=2) as pool:
        responses = list(pool.map(request, range(2)))
    assert sorted(r.status_code for r in responses) == [200, 409]
    assert next(r for r in responses if r.status_code == 409).json()["detail"]["code"] == "ACTIVE_CASE_EXISTS"


def collision(client, actors):
    first, second = create(client, actors), create(client, actors, "other")
    number = str(uuid.uuid4().int)[:13]
    with SessionLocal() as db:
        db.get(models.CaseApplication, first).nib = number
        db.add(models.DocumentAsset(case_id=second, doc_type="nib_business_license", filename="registration.pdf",
            confidence=.99, text_full="Business registration", fields={"_autofill": {"conflicts": [{
                "code": "NIB_ALREADY_USED", "status": "pending", "field": "nib", "proposed": number,
                "used_case_id": first, "used_by": "Private other company"}]}}))
        db.commit()
    documents(first); documents(second)
    assert submit(client, actors, first).status_code == 200
    assert client.post(f"/pe/cases/{second}/submit", headers=actors["other"]["headers"], json={}).status_code == 200
    return first, second


def test_duplicate_links_are_staff_only_and_close_preserves_evidence(client, actors):
    first, second = collision(client, actors)
    for who in ("reviewer", "admin"):
        data = detail(client, actors, second, who)
        assert data["duplicate_cases"][0]["case_id"] == first
        assert data["duplicate_cases"][0]["href"] == f"/pre/?case={first}"
        listed = client.get("/pe/cases", headers=actors[who]["headers"]).json()["items"]
        assert next(c for c in listed if c["case_id"] == first)["duplicate_cases"][0]["case_id"] == second
    public = detail(client, actors, second, "other")
    for secret in ("duplicate_cases", first, "Private other company", "reviewer_report", "recommendation"):
        assert secret not in json.dumps(public)
    path = f"/pe/cases/{second}/close-duplicate"
    for who in ("applicant", "other", "consultant"):
        assert client.post(path, headers=actors[who]["headers"], json={"reason": "Duplicate"}).status_code == 403
    assert client.post(path, headers=actors["reviewer"]["headers"], json={"reason": " "}).status_code == 422
    with SessionLocal() as db:
        before = db.query(models.DocumentAsset).filter_by(case_id=second).count()
    response = client.post(path, headers=actors["reviewer"]["headers"], json={"reason": "Private resolution " + first})
    assert response.status_code == 200, response.text
    public = detail(client, actors, second, "other")
    assert public["status"] == public["stage"] == "closed" and public["active"] is False
    assert first not in json.dumps(public) and "Private resolution" not in json.dumps(public)
    notices = client.get("/notifications", headers=actors["other"]["headers"]).json()
    assert "Private resolution" not in json.dumps(notices)
    assert client.post(f"/pe/cases/{second}/submit", headers=actors["other"]["headers"], json={}).status_code == 409
    assert client.post(path, headers=actors["reviewer"]["headers"], json={"reason": "Again"}).status_code == 409
    with SessionLocal() as db:
        assert db.get(models.CaseApplication, second).status == "cancelled"
        assert db.query(models.DocumentAsset).filter_by(case_id=second).count() == before
    assert events(second, "pe.closed_duplicate")[-1]["reason"] == "Private resolution " + first
    assert create(client, actors, "other") != second


def test_nonduplicate_cannot_be_closed_and_any_auditor_can_open(client, actors):
    cid = create(client, actors)
    assert client.post(f"/pe/cases/{cid}/close-duplicate", headers=actors["admin"]["headers"],
                       json={"reason": "No collision"}).status_code == 409
    assert client.get(f"/pe/cases/{cid}", headers=actors["auditor"]["headers"]).status_code == 200
    assert client.get(f"/pe/cases/{cid}", headers=actors["consultant"]["headers"]).status_code == 403


def test_staff_list_summary_uses_snapshots_and_constant_query_count(client, actors, monkeypatch):
    cid = create(client, actors); documents(cid); submit(client, actors, cid)
    monkeypatch.setattr(pe, "_intake_sources", lambda *a, **kw: pytest.fail("List must not analyze documents"))
    statements = []
    with SessionLocal() as db:
        engine = db.get_bind()
    def capture(conn, cursor, statement, *args):
        if statement.lstrip().upper().startswith("SELECT"):
            statements.append(statement)
    event.listen(engine, "before_cursor_execute", capture)
    try:
        response = client.get("/pe/cases", headers=actors["reviewer"]["headers"])
        count = len(statements)
        row = next(c for c in response.json()["items"] if c["case_id"] == cid)
        assert row["recommendation"] == "ready" and row["missing_required_count"] > 0
        assert row["recommendation_key"] == "preassessment_ready"
        assert row["applicant_action_count"] > 0 and row["priority_count"] >= 0
        assert row["reviewer_report"]["status"] == "skipped_no_email"
        assert row["applicant_accounts"] == [actors["applicant"]["username"]]
        assert row["updated_at"] >= row["created_at"]
        with SessionLocal() as db:
            for _ in range(10):
                c = models.CaseApplication(org_id=uuid.uuid4().hex, company_name="My Company")
                db.add(c); db.flush()
                m.sm.record_event(db, c, c.status, c.status, "ops.auditor_assigned", payload={
                    "auditor_id": actors["reviewer"]["uid"], "auditor_name": actors["reviewer"]["username"]})
            db.commit()
        statements.clear()
        response = client.get("/pe/cases", headers=actors["reviewer"]["headers"])
        assert len(response.json()["items"]) >= 11 and len(statements) == count
        assert not any("document_asset.content_b64" in sql for sql in statements)
    finally:
        event.remove(engine, "before_cursor_execute", capture)
    own = client.get("/pe/cases", headers=actors["applicant"]["headers"]).json()["items"]
    assert [c["case_id"] for c in own] == [cid]
    assert not {"recommendation", "reviewer_report", "priority_count", "duplicate_cases"} & own[0].keys()


@pytest.mark.parametrize("lang", ["ko", "en", "id"])
def test_supplement_item_upload_hint_and_states(client, actors, lang):
    cid = create(client, actors); documents(cid); submit(client, actors, cid)
    data = detail(client, actors, cid, lang=lang)
    item = next(i for i in data["supplement_items"] if i["doc_type"] == "nib_business_license")
    assert item["status"] == "missing" and item["text"] and item["label"]
    assert data["stage"] == "intake"
    response, body = upload(client, actors, cid, item)
    assert response.status_code == 200, response.text
    did = response.json()["document_id"]
    assert response.json()["doc_type"] == item["doc_type"]
    assert detail(client, actors, cid, lang=lang)["draft_outdated"]
    def current():
        return next(i for i in detail(client, actors, cid, lang=lang)["supplement_items"] if i["item_id"] == item["item_id"])
    assert current()["status"] == "analyzing"
    assert current()["document_ids"] == [did]
    assert client.post(f"/cases/{cid}/documents", headers=actors["applicant"]["headers"], json=body).json()["document_id"] == did
    assert len(events(cid, "pe.supplement_upload")) == 1
    with SessionLocal() as db:
        doc = db.get(models.DocumentAsset, did); doc.confidence = .99; doc.text_full = "Business registration"
        db.commit()
    assert current()["status"] == "submitted"
    with SessionLocal() as db:
        db.get(models.DocumentAsset, did).review_status = "rework"; db.commit()
    assert current()["status"] == "recheck"
    with SessionLocal() as db:
        db.get(models.DocumentAsset, did).review_status = "approved"; db.commit()
    assert current()["status"] == "confirmed"
    assert submit(client, actors, cid).status_code == 200
    assert not detail(client, actors, cid)["draft_outdated"]
    assert current()["status"] == "confirmed"
    assert current()["active"] is False


def test_staff_requests_have_separate_items_and_old_documents_do_not_fulfill_them(client, actors):
    cid = create(client, actors); documents(cid); submit(client, actors, cid)
    requests = [{"doc_type": "process_flow", "note": "Upload a new flow"},
                {"doc_type": "other", "custom": "Packaging origin", "note": "Supplier declaration"}]
    assert client.post(f"/pe/cases/{cid}/finalize", headers=actors["reviewer"]["headers"],
        json=finalize_body("supplement", doc_request_items=requests)).status_code == 200
    rows = [i for i in detail(client, actors, cid)["supplement_items"] if i["code"] == "doc_request"]
    assert len(rows) == 2 and all(i["status"] == "missing" for i in rows)
    assert rows[1]["label"] == "Packaging origin" and rows[1]["doc_type"] == "other"
    response, _ = upload(client, actors, cid, rows[1])
    assert response.status_code == 200 and response.json()["doc_type"] == "other"
    response, _ = upload(client, actors, cid, {"item_id": "request-other-case", "doc_type": "halal_certificate"})
    assert response.status_code == 422


@pytest.mark.parametrize("lang", ["ko", "en", "id"])
def test_material_and_packaging_evidence_use_their_canonical_upload_types(client, actors, lang):
    cid = create(client, actors); documents(cid)
    with SessionLocal() as db:
        for filename, name in (("ingredients.xlsx", "Gelatin"), ("packaging.xlsx", "EBS")):
            db.add(models.DocumentAsset(case_id=cid, filename=filename, doc_type="material_list",
                confidence=.99, text_full="Stored material candidates", fields={"_material_pending": [{"value": name}]}))
        db.commit()
    assert submit(client, actors, cid).status_code == 200
    items = [i for i in detail(client, actors, cid, lang=lang)["supplement_items"] if i["code"] == "material_evidence"]
    assert {i["doc_type"] for i in items} == {"origin_certificate", "halal_certificate"}
    assert len({i["item_id"] for i in items}) == 2
    for item in items:
        assert item["text"] and item["label"] and item["status"] == "missing"
        response, _ = upload(client, actors, cid, item, filename=item["doc_type"] + ".pdf")
        assert response.status_code == 200, response.text
        assert response.json()["doc_type"] == item["doc_type"]
        current = next(i for i in detail(client, actors, cid, lang=lang)["supplement_items"] if i["item_id"] == item["item_id"])
        assert current["document_ids"] == [response.json()["document_id"]]


@pytest.mark.parametrize("kind", ["verification", "autofill", "version", "material", "duplicate_marker", "filename_normalization"])
def test_internal_writes_do_not_show_applicant_document_changed(client, actors, kind):
    cid = create(client, actors); did = documents(cid); submit(client, actors, cid)
    with SessionLocal() as db:
        doc = db.get(models.DocumentAsset, did)
        if kind == "version":
            doc.row_version = (doc.row_version or 0) + 1
        elif kind == "material":
            db.query(models.Material).filter_by(case_id=cid).first().screen_status = "needs_review"
        elif kind == "filename_normalization":
            import unicodedata
            doc.filename = unicodedata.normalize("NFD", doc.filename)
        else:
            key = {"verification": "_verify", "autofill": "_autofill", "duplicate_marker": "_duplicate_document_ids"}[kind]
            doc.fields = {**doc.fields, key: {"revision": "internal"} if kind != "duplicate_marker" else [did]}
        db.commit()
    assert detail(client, actors, cid)["draft_outdated"] is False
    assert detail(client, actors, cid, "reviewer")["review_outdated"] is False
    assert client.post(f"/pe/cases/{cid}/finalize", headers=actors["reviewer"]["headers"], json=finalize_body()).status_code == 200


@pytest.fixture(autouse=True)
def only_this_test_staff(monkeypatch, request):
    """시험 DB를 여러 시험이 함께 쓴다. 보고서 받는 사람은 이 시험이 만든 계정으로만 센다."""
    if "actors" not in request.fixturenames:
        return
    people = request.getfixturevalue("actors")
    mine = {person["uid"] for person in people.values()}
    original = reports.recipients
    monkeypatch.setattr(reports, "recipients", lambda db, reviewer: [p for p in original(db, reviewer) if p[0] in mine])


@pytest.fixture
def smtp(monkeypatch, actors):
    messages = []
    with SessionLocal() as db:
        db.get(models.User, actors["reviewer"]["uid"]).contact_email = "reviewer@example.test"
        db.commit()
    monkeypatch.setenv("GLHAC_SMTP_HOST", "smtp.example.test")
    monkeypatch.setenv("GLHAC_SMTP_FROM", "reports@example.test")
    monkeypatch.setenv("GLHAC_PE_PUBLIC_URL", "https://example.test/pre/")
    class SMTP:
        def __init__(self, *args, **kwargs): pass
        def __enter__(self): return self
        def __exit__(self, *args): pass
        def starttls(self, **kwargs): pass
        def login(self, *args): pass
        def send_message(self, message): messages.append(message); return {}
    monkeypatch.setattr(pe.mail_delivery.smtplib, "SMTP", SMTP)
    monkeypatch.setattr(pe, "_logo", lambda url: None)
    return messages


def _pdf_id_bytes(value):
    """Decode both hex or escaped literal strings in MuPDF's trailer ID array."""
    string = r"(?:<[0-9a-fA-F\s]*>|\((?:\\[\s\S]|[^\\()])*\))"
    match = re.fullmatch(r"\[\s*(" + string + r")\s*(" + string + r")\s*\]", value)
    assert match is not None, "Expected a two-string trailer ID"
    escapes = {"n": "\n", "r": "\r", "t": "\t", "b": "\b", "f": "\f",
               "(": "(", ")": ")", "\\": "\\"}

    def unescape(match):
        escaped = match.group(1)
        if escaped[0] in "01234567":
            return chr(int(escaped, 8) & 0xff)
        return escapes.get(escaped, escaped)

    values = []
    for token in match.groups():
        if token.startswith("<"):
            hex_value = "".join(token[1:-1].split())
            values.append(bytes.fromhex(hex_value + "0" * (len(hex_value) % 2)))
        else:
            values.append(re.sub(r"\\([0-7]{1,3}|[\s\S])", unescape, token[1:-1]).encode("latin1"))
    return tuple(values)


@pytest.mark.parametrize("lang", ["ko", "en", "id"])
def test_draft_sends_pdf_rendered_from_mail_html(client, actors, smtp, monkeypatch, lang):
    monkeypatch.setenv("GLHAC_PE_DEFAULT_LANG", lang)
    cid = create(client, actors); documents(cid); assert submit(client, actors, cid).status_code == 200
    assert len(smtp) == 1
    message = smtp[0]
    assert message["To"] == "reviewer@example.test"
    assert message["Subject"].startswith(pe._dictionary()[lang]["reviewer_mail_subject"].split("{company}")[0])
    assert message.get_body(preferencelist=("plain",)).get_content()
    markup = message.get_body(preferencelist=("html",)).get_content()
    assert "<table" in markup and f"case={cid}" in markup and "<script>" not in markup
    attachment, = message.iter_attachments()
    endpoint = client.get(f"/pe/cases/{cid}/report.pdf?lang={lang}", headers=actors["reviewer"]["headers"])
    assert endpoint.status_code == 200
    attached_pdf = attachment.get_payload(decode=True)
    with SessionLocal() as db:
        draft = pe._latest(db, cid, "pe.draft")
        company = db.get(models.CaseApplication, cid).company_name
        subject, plain, html = reports.render(cid, draft.payload.get("report_company_name", company),
                                              draft.payload, lang, at=draft.created_at.isoformat())
        with fitz.open(stream=endpoint.content, filetype="pdf") as download:
            document_no = download.metadata["subject"]
        assert markup.rstrip() == html
        assert attached_pdf == reports.render_pdf(html, title=pe._dictionary()[lang]["reviewer_mail_title"],
                                                  document_no=document_no, digest=draft.row_hash)
        expected_hash = hashlib.sha256(json.dumps([draft.event_id, ["reviewer@example.test"], lang,
            subject, plain, html, hashlib.sha256(attached_pdf).hexdigest()], ensure_ascii=False).encode()).hexdigest()
        assert reports._current(db, cid, draft.event_id).payload["content_hash"] == expected_hash
    assert attached_pdf != endpoint.content
    assert attachment.get_filename().startswith("PE-") and attachment.get_filename().endswith(f"_{cid}.pdf")
    with fitz.open(stream=attached_pdf, filetype="pdf") as pdf:
        extracted = " ".join(" ".join(p.get_text() for p in pdf).split())
        assert "초안 / DRAFT" in extracted
        assert pe._dictionary()[lang]["reviewer_mail_title"] in extracted
    assert detail(client, actors, cid, "reviewer")["reviewer_report"]["status"] == "sent"
    assert "reviewer_report" not in detail(client, actors, cid)
    assert client.get(f"/pe/cases/{cid}/report.pdf", headers=actors["applicant"]["headers"]).status_code == 409


@pytest.mark.parametrize("row_hash,expected", [
    ("0123456789ABCDEF" * 2, "0123456789ABCDEF" * 2),
    ("old:k2:" + "0123456789abcdef" * 4, "0123456789abcdef" * 4),
    (None, None), ("", None), ("k2:", None), ("k2:" + "a" * 31, None),
    ("k2:" + "a" * 63 + "g", None), ("a" * 64 + "\n", None),
])
def test_report_digest_validates_hash_and_preserves_json_fallback(row_hash, expected):
    data = {"company": "한빛식품", "at": "2026-12-12T01:00:00", "sections": {}}
    if expected is None:
        expected = hashlib.sha256(json.dumps(data, sort_keys=True, ensure_ascii=False).encode()).hexdigest()
    assert pe._report_digest(row_hash, data) == expected


@pytest.mark.parametrize("row_hash", ["k2:" + "0123456789abcdef" * 4, "0123456789abcdef" * 4, "k2:invalid"])
def test_report_hash_is_normalized_for_download_and_attachment(client, actors, smtp, monkeypatch, row_hash):
    monkeypatch.setattr(pe.BackgroundTasks, "add_task", lambda *a, **kw: None)
    cid = create(client, actors); documents(cid)
    assert submit(client, actors, cid).status_code == 200
    assert not smtp
    with SessionLocal() as db:
        draft = pe._latest(db, cid, "pe.draft")
        draft.row_hash = row_hash
        db.commit()
        draft_id = draft.event_id
        data = pe._event_data(draft)
        digest = (hashlib.sha256(json.dumps(data, sort_keys=True, ensure_ascii=False).encode()).hexdigest()
                  if row_hash == "k2:invalid" else "0123456789abcdef" * 4)
        expected_no = "PE-" + pe._report_time(data["at"])[0].strftime("%Y%m%d") + "-" + digest[:8]
        downloaded, document_no = pe.build_report_pdf(db, db.get(models.CaseApplication, cid), "ko", draft=draft)
    reports.deliver(cid, draft_id)
    assert len(smtp) == 1
    attachment, = smtp[0].iter_attachments()
    assert document_no == expected_no and ":" not in document_no
    assert attachment.get_filename() == f"{expected_no}_{cid}.pdf"
    assert ":" not in attachment.get_filename()
    for raw in (downloaded, attachment.get_payload(decode=True)):
        with fitz.open(stream=raw, filetype="pdf") as pdf:
            assert pdf.metadata["subject"] == expected_no
            assert pdf.metadata["keywords"] == "sha256:" + digest
            assert _pdf_id_bytes(pdf.xref_get_key(-1, "ID")[1]) == (bytes.fromhex(digest[:32]),) * 2
    assert events(cid, "pe.reviewer_report")[-1]["status"] == "sent"


@pytest.mark.parametrize("digest", ["k2:" + "0123456789abcdef" * 4, "a" * 63 + "g", "a" * 31, ""])
def test_pdf_renderer_hashes_invalid_digest_before_metadata_and_trailer(digest):
    expected = hashlib.sha256(digest.encode()).hexdigest()
    kwargs = dict(title="Report", document_no="PE-20261212-01234567", digest=digest)
    raw = reports.render_pdf("<html><body><p>Report</p></body></html>", **kwargs)
    assert raw == reports.render_pdf("<html><body><p>Report</p></body></html>", **kwargs)
    with fitz.open(stream=raw, filetype="pdf") as pdf:
        assert pdf.metadata["keywords"] == "sha256:" + expected
        assert _pdf_id_bytes(pdf.xref_get_key(-1, "ID")[1]) == (bytes.fromhex(expected[:32]),) * 2


def test_pdf_id_bytes_decodes_named_and_short_octal_escapes():
    value = r"[(\n\r\t\b\f\(\)\\\1\12\1234)<00 ff>]"
    assert _pdf_id_bytes(value) == (b"\n\r\t\b\f()\\\x01\x0aS4", b"\x00\xff")


@pytest.mark.parametrize("digest,opening", [
    ("0cfb433cae7e4a3e767bdd523665c7dd" + "0" * 32, "[("),
    ("0123456789abcdef" * 4, "[<"),
    ("28295c" + "41" * 13 + "0" * 32, "[("),
])
def test_pdf_renderer_trailer_id_preserves_bytes_in_both_notations(digest, opening):
    raw = reports.render_pdf("<html><body><p>Report</p></body></html>",
                             title="Report", document_no="PE-20261212-01234567", digest=digest)
    with fitz.open(stream=raw, filetype="pdf") as pdf:
        kind, value = pdf.xref_get_key(-1, "ID")
        assert kind == "array" and value.startswith(opening)
        assert _pdf_id_bytes(value) == (bytes.fromhex(digest[:32]),) * 2


def test_each_draft_once_even_when_tasks_reverse_and_replay(client, actors, smtp, monkeypatch):
    cid = create(client, actors); documents(cid)
    tasks = []
    monkeypatch.setattr(pe.BackgroundTasks, "add_task", lambda self, fn, *a, **kw: tasks.append((fn, a, kw)))
    for _ in range(2):
        assert submit(client, actors, cid).status_code == 200
    assert not smtp
    assert [p["status"] for p in events(cid, "pe.reviewer_report")] == ["queued", "queued"]
    for fn, args, kwargs in reversed(tasks): fn(*args, **kwargs)
    reports.deliver_pending(cid); reports.reap()
    assert len(smtp) == 2
    sent = [e for e in events(cid, "pe.reviewer_report") if e["status"] == "sent"]
    assert len({e["content_hash"] for e in sent}) == len({e["pe_draft_id"] for e in sent}) == 2


def test_reviewer_missing_email_is_logged_without_failing_submission(client, actors, caplog):
    cid = create(client, actors); documents(cid)
    assert submit(client, actors, cid).status_code == 200
    assert events(cid, "pe.reviewer_report")[-1]["status"] == "skipped_no_email"
    assert "PE_REVIEWER_REPORT_NO_EMAIL" in caplog.text


def test_report_failed_delivery_retries_to_limit(client, actors, smtp, monkeypatch):
    cid = create(client, actors); documents(cid)
    clock = fixed_notice_clock(monkeypatch, cid)
    attempts = []
    def fail(*args, **kwargs): attempts.append(True); raise RuntimeError("smtp failed")
    monkeypatch.setattr(pe.mail_delivery, "send", fail)
    assert submit(client, actors, cid).status_code == 200
    assert len(attempts) == 1
    for number in (2, 3):
        reports.reap(); assert len(attempts) == number - 1
        clock.advance(60); reports.reap()
        assert len(attempts) == number
    assert events(cid, "pe.reviewer_report")[-1]["reason"] == "retry_exhausted"
    clock.advance(600); reports.reap(); reports.deliver_pending(cid)
    assert len(attempts) == 3


def test_report_queue_and_abandoned_lease_recover(client, actors, smtp, monkeypatch):
    cid = create(client, actors); documents(cid)
    clock = fixed_notice_clock(monkeypatch, cid)
    monkeypatch.setattr(pe.BackgroundTasks, "add_task", lambda *a, **kw: None)
    assert submit(client, actors, cid).status_code == 200
    reports.reap(); assert not smtp
    class Crash(BaseException): pass
    with monkeypatch.context() as patch:
        patch.setattr(pe.mail_delivery, "send", lambda *a, **kw: (_ for _ in ()).throw(Crash()))
        clock.advance(30)
        with pytest.raises(Crash): reports.reap()
    assert events(cid, "pe.reviewer_report")[-1]["status"] == "sending"
    clock.advance(119); reports.reap(); assert not smtp
    clock.advance(1); reports.reap(); assert len(smtp) == 1
    assert events(cid, "pe.reviewer_report")[-1]["attempts"] == 2


def test_report_resend_permissions_and_live_lease(client, actors, smtp, monkeypatch):
    cid = create(client, actors); documents(cid); submit(client, actors, cid)
    path = f"/pe/cases/{cid}/reviewer-report/resend"
    for who in ("applicant", "other", "consultant"):
        assert client.post(path, headers=actors[who]["headers"]).status_code == 403
    assert client.post(path, headers=actors["reviewer"]["headers"]).status_code == 200
    assert len(smtp) == 2
    with SessionLocal() as db:
        c = m._lock_case(db, cid); draft = pe._latest(db, cid, "pe.draft")
        payload = copy.deepcopy(reports._current(db, cid, draft.event_id).payload)
        payload.update(status="sending", lease_until=pe.datetime.now(pe.timezone.utc).timestamp() + 120)
        reports._record(db, c, payload, actors["reviewer"]["uid"]); db.commit()
    assert client.post(path, headers=actors["admin"]["headers"]).status_code == 409


@pytest.mark.parametrize("lang", ["ko", "en", "id"])
def test_reviewer_renderer_escapes_caps_lists_and_rejects_unsafe_links(monkeypatch, lang):
    from test_preassess_mail import receipt, MailHTML
    check = receipt(lang)
    name = '<script>alert("name")</script>'
    grounds = [{"code": "HALAL_MEASUREMENT_SUSPECTED_FAIL", "document_id": str(i), "filename": name, "text": name}
               for i in range(18)]
    draft = {"recommendation": "supplement", "grounds": grounds, "intake_checks": {lang: check},
             "sections": {"materials": {"materials": [{"name": name, "manufacturer": name, "supplier": name,
                 "needs_confirmation": True, "risk_reasons": []}]}}}
    monkeypatch.setenv("GLHAC_PE_PUBLIC_URL", "javascript:alert(1)")
    subject, text, markup = reports.render(name, name, draft, lang, at="2026-12-12T01:00:00Z")
    assert name in text and escape(name) in markup and "<script>" not in markup
    # Retired supplier-expiry actions do not add a renewal priority.
    assert pe._dictionary()[lang]["intake_mail_more"].format(count=3) in text
    assert "javascript:" not in markup and "<img" not in markup and "<style" not in markup
    assert all("src" not in attrs and not any(k.startswith("on") for k in attrs) for _, attrs in MailHTML(markup).tags)
    assert pe._dictionary()[lang]["reviewer_mail_title"] in text


def test_supplement_renewals_and_identity_have_public_checklist_hints(client, actors):
    cid, duplicate = collision(client, actors)
    with SessionLocal() as db:
        for i in range(2):
            db.add(models.DocumentAsset(case_id=duplicate, filename=f'expired-{i}.pdf', doc_type='halal_certificate',
                confidence=.99, text_full='Halal Certificate\nCertificate No: CERT-A\nValid until: 2020-01-01',
                fields={'cert_no': 'CERT-A', 'expiry_date': '2020-01-01'}))
        db.commit()
    assert client.post(f'/pe/cases/{duplicate}/submit', headers=actors['other']['headers'], json={}).status_code == 200
    for lang in ('ko', 'en', 'id'):
        items = detail(client, actors, duplicate, 'other', lang)['supplement_items']
        assert not any(i['code'] == 'certificate_renewal' for i in items)
        identity = next(i for i in items if i['code'] == 'identity_check')
        assert identity['doc_type'] == 'nib_business_license' and cid not in identity['text']
        assert identity['active'] and identity['status'] == 'missing'


def test_changed_review_inputs_do_not_become_an_applicant_upload_warning(client, actors):
    cid = create(client, actors); did = documents(cid); submit(client, actors, cid)
    with SessionLocal() as db:
        doc = db.get(models.DocumentAsset, did)
        doc.fields = {**doc.fields, '_verify': {'verdict': 'fail', 'field_issues': [{'field': 'document', 'code': 'document_type_mismatch'}]}}
        db.commit()
    assert detail(client, actors, cid)['draft_outdated'] is False
    assert detail(client, actors, cid, 'reviewer')['review_outdated'] is False
    response = client.post(f'/pe/cases/{cid}/finalize', headers=actors['reviewer']['headers'], json=finalize_body())
    assert response.status_code == 200


def test_legacy_draft_housekeeping_never_causes_false_public_staleness(client, actors):
    cid = create(client, actors); did = documents(cid)
    with SessionLocal() as db:
        c = m._lock_case(db, cid)
        old = pe._build_draft(db, c, pe._documents(db, cid))
        m.sm.record_event(db, c, c.status, c.status, 'pe.draft', payload=old)
        db.commit()
        doc = db.get(models.DocumentAsset, did); doc.row_version = 20
        doc.fields = {**doc.fields, '_autofill': {'refresh': True}}; db.commit()
    assert detail(client, actors, cid)['draft_outdated'] is False
    response, _ = upload(client, actors, cid)
    assert response.status_code == 200 and detail(client, actors, cid)['draft_outdated'] is True


def test_authorized_final_pdf_snapshot_survives_concurrent_resubmission(client, actors, monkeypatch):
    cid = create(client, actors); documents(cid); submit(client, actors, cid)
    assert client.post(f'/pe/cases/{cid}/finalize', headers=actors['reviewer']['headers'],
        json=finalize_body('supplement', doc_request_items=[{'doc_type': 'material_list', 'note': 'Origin'}])).status_code == 200
    original = pe.build_report_pdf
    seen = []
    def render(db, c, lang, **kwargs):
        seen.append(kwargs)
        assert kwargs['result'].payload['verdict'] == 'supplement'
        assert submit(client, actors, cid).status_code == 200
        return original(db, c, lang, **kwargs)
    monkeypatch.setattr(pe, 'build_report_pdf', render)
    response = client.get(f'/pe/cases/{cid}/report.pdf', headers=actors['applicant']['headers'])
    assert response.status_code == 200 and seen
    with fitz.open(stream=response.content, filetype='pdf') as pdf:
        assert 'DRAFT' not in ''.join(p.get_text() for p in pdf)


def test_auto_submission_completion_queues_reviewer_report(client, actors, smtp):
    cid = create(client, actors); did = documents(cid, pending=True)
    response = submit(client, actors, cid)
    assert response.status_code == 200 and response.json()['submit_requested']
    assert not events(cid, 'pe.reviewer_report') and not smtp
    with SessionLocal() as db:
        db.get(models.DocumentAsset, did).confidence = .99; db.commit()
    assert pe.resume_requested_submissions(cid) == 1 and len(smtp) == 1
    assert pe.resume_requested_submissions(cid) == 0 and len(smtp) == 1


def test_report_queue_is_atomic_with_draft(client, actors, smtp, monkeypatch):
    cid = create(client, actors); documents(cid)
    def fail(*args, **kwargs): raise RuntimeError('Report queue unavailable')
    monkeypatch.setattr(reports, 'queue', fail)
    with pytest.raises(RuntimeError, match='Report queue unavailable'):
        submit(client, actors, cid)
    assert not events(cid, 'pe.draft') and not events(cid, 'pe.intake_notice') and not smtp


def test_report_success_commit_retries_without_sending_again(client, actors, smtp, monkeypatch):
    from sqlalchemy.exc import OperationalError
    cid = create(client, actors); documents(cid)
    failures = []
    def sessions():
        db = SessionLocal(); commit = db.commit
        def flaky():
            if smtp and len(failures) < 2:
                failures.append(True)
                raise OperationalError('COMMIT', {}, RuntimeError('locked'))
            return commit()
        db.commit = flaky
        return db
    monkeypatch.setattr(m, 'SessionLocal', sessions)
    assert submit(client, actors, cid).status_code == 200
    assert len(smtp) == 1 and len(failures) == 2
    assert events(cid, 'pe.reviewer_report')[-1]['status'] == 'sent'


def test_report_crashes_exhaust_three_claims(client, actors, smtp, monkeypatch):
    cid = create(client, actors); documents(cid)
    clock = fixed_notice_clock(monkeypatch, cid)
    monkeypatch.setattr(pe.BackgroundTasks, 'add_task', lambda *a, **kw: None)
    submit(client, actors, cid)
    class Crash(BaseException): pass
    attempts = []
    def crash(*args, **kwargs): attempts.append(True); raise Crash()
    monkeypatch.setattr(pe.mail_delivery, 'send', crash)
    clock.advance(30)
    for _ in range(3):
        with pytest.raises(Crash): reports.reap()
        assert events(cid, 'pe.reviewer_report')[-1]['content_hash']
        clock.advance(120)
    reports.reap(); reports.reap()
    assert len(attempts) == 3 and events(cid, 'pe.reviewer_report')[-1]['reason'] == 'retry_exhausted'


def test_reviewer_assignment_change_during_render_does_not_send_to_previous_staff(client, actors, smtp, monkeypatch):
    cid = create(client, actors); documents(cid)
    original = reports.render_pdf
    def render(markup, **kwargs):
        result = original(markup, **kwargs)
        with SessionLocal() as other:
            current = m._lock_case(other, cid)
            m.sm.record_event(other, current, current.status, current.status, 'ops.auditor_assigned', payload={
                'auditor_id': actors['auditor']['uid'], 'auditor_name': actors['auditor']['username']})
            other.commit()
        return result
    monkeypatch.setattr(reports, 'render_pdf', render)
    assert submit(client, actors, cid).status_code == 200
    assert not smtp and events(cid, 'pe.reviewer_report')[-1]['status'] == 'queued'


def test_edition_off_keeps_shared_uploads_and_disables_report_tasks(client, actors, smtp, monkeypatch):
    cid = create(client, actors)
    monkeypatch.delenv('GLHAC_EDITION')
    response, _ = upload(client, actors, cid, {'item_id': 'not-an-edition-item', 'doc_type': 'process_flow'})
    assert response.status_code == 200 and response.json()['doc_type'] == 'process_flow'
    assert not events(cid, 'pe.supplement_upload')
    reports.deliver_pending(cid); reports.reap()
    assert not smtp


def test_stale_ownership_conflict_does_not_warn_about_a_different_number(client, actors):
    first, second = collision(client, actors)
    with SessionLocal() as db:
        db.get(models.CaseApplication, first).nib = str(uuid.uuid4().int)[:13]
        db.commit()
    assert detail(client, actors, second, 'reviewer')['duplicate_cases'] == []


def test_uploaded_expired_replacement_needs_recheck(client, actors):
    cid = create(client, actors); documents(cid); submit(client, actors, cid)
    assert client.post(f'/pe/cases/{cid}/finalize', headers=actors['reviewer']['headers'],
        json=finalize_body('supplement', doc_request_items=[{'doc_type': 'halal_certificate', 'note': 'Renew certificate'}])).status_code == 200
    item = next(i for i in detail(client, actors, cid)['supplement_items'] if i['code'] == 'doc_request')
    response, _ = upload(client, actors, cid, item)
    with SessionLocal() as db:
        doc = db.get(models.DocumentAsset, response.json()['document_id'])
        doc.confidence = .99
        doc.text_full = 'Halal Certificate\nCertificate No: CERT-A\nValid until: 2020-01-01'
        doc.fields = {'cert_no': 'CERT-A', 'expiry_date': '2020-01-01'}
        db.commit()
    current = next(i for i in detail(client, actors, cid)['supplement_items'] if i['item_id'] == item['item_id'])
    assert current['status'] == 'submitted'


def test_final_round_with_equal_timestamps_controls_creation_and_detail(client, actors, monkeypatch):
    cid = create(client, actors); documents(cid)
    fixed_notice_clock(monkeypatch, cid)
    submit(client, actors, cid)
    assert client.post(f'/pe/cases/{cid}/finalize', headers=actors['reviewer']['headers'],
        json=finalize_body('supplement', doc_request_items=[{'doc_type': 'material_list', 'note': 'Origin'}])).status_code == 200
    submit(client, actors, cid)
    assert client.post(f'/pe/cases/{cid}/finalize', headers=actors['reviewer']['headers'], json=finalize_body()).status_code == 200
    data = detail(client, actors, cid)
    assert data['status'] == 'ready' and all(not i['active'] and i['status'] == 'confirmed' for i in data['supplement_items'])
    assert client.post('/pe/cases', headers=actors['applicant']['headers'], json={}).status_code == 200


def test_other_account_in_same_org_cannot_start_second_active_case(client, actors):
    cid = create(client, actors)
    with SessionLocal() as db:
        colleague = models.User(username='colleague-' + uuid.uuid4().hex, role='applicant',
            org_id=actors['applicant']['org_id'], password_hash=m.auth.hash_pw('test-pass-123'))
        db.add(colleague); db.commit()
        headers = {'Authorization': 'Bearer ' + m.auth.make_token(colleague)}
    response = client.post('/pe/cases', headers=headers, json={})
    assert response.status_code == 409 and response.json()['detail']['case_id'] == cid
    assert [c['case_id'] for c in client.get('/pe/cases', headers=headers).json()['items']] == [cid]


def test_list_action_count_includes_current_staff_requests(client, actors):
    cid = create(client, actors); documents(cid); submit(client, actors, cid)
    def count():
        return next(c for c in client.get('/pe/cases', headers=actors['reviewer']['headers']).json()['items'] if c['case_id'] == cid)['applicant_action_count']
    before = count()
    assert client.post(f'/pe/cases/{cid}/finalize', headers=actors['reviewer']['headers'],
        json=finalize_body('supplement', doc_request_items=[{'doc_type': 'material_list', 'note': 'Origin'}])).status_code == 200
    assert count() == before + 1
    submit(client, actors, cid)
    assert client.post(f'/pe/cases/{cid}/finalize', headers=actors['reviewer']['headers'], json=finalize_body()).status_code == 200
    assert count() == 0


def test_report_goes_to_each_staff_email_once(client, actors, smtp, monkeypatch):
    """12-21 사용자 지시: admin·오디터 각자 등록한 메일로 따로 간다. 배정 담당자가 먼저, 같은 주소는 한 번,
    메일 없는 사람·정지된 사람·신청자는 받지 않는다. 일부 실패 뒤 다시 보낼 때 이미 받은 사람은 건너뛴다."""
    with SessionLocal() as db:
        db.get(models.User, actors["admin"]["uid"]).contact_email = "admin@example.test"
        db.get(models.User, actors["auditor"]["uid"]).contact_email = "auditor@example.test"
        db.get(models.User, actors["co"]["uid"]).contact_email = "REVIEWER@example.test"  # 같은 주소
        db.get(models.User, actors["applicant"]["uid"]).contact_email = "applicant@example.test"
        db.commit()
    failing = {"auditor@example.test"}
    real = pe.mail_delivery.send
    def send(to, *args, **kwargs):
        if to in failing:
            raise RuntimeError("smtp failed once")
        return real(to, *args, **kwargs)
    monkeypatch.setattr(pe.mail_delivery, "send", send)
    cid = create(client, actors); documents(cid)
    clock = fixed_notice_clock(monkeypatch, cid)
    assert submit(client, actors, cid).status_code == 200
    assert [m["To"] for m in smtp] == ["reviewer@example.test", "admin@example.test"]
    report = events(cid, "pe.reviewer_report")[-1]
    assert report["status"] == "failed" and report["delivered"] == [actors["reviewer"]["uid"], actors["admin"]["uid"]]
    failing.clear()
    clock.advance(60); reports.reap()
    assert [m["To"] for m in smtp] == ["reviewer@example.test", "admin@example.test", "auditor@example.test"]
    assert events(cid, "pe.reviewer_report")[-1]["status"] == "sent"
