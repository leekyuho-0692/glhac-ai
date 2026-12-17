"""2026-12-16 scenario N01–N03 and the administrator's read-only pre-assessment."""
import base64
from copy import deepcopy
from pathlib import Path
import subprocess
from time import perf_counter

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from app import cert_verify, intake, main, material_tiers, models, ontology_seed, screening, state_machine
from app.db import Base, SessionLocal

ROOT = Path(__file__).resolve().parents[1]
NUMBER = "ID00410000500391026"
OTHER_NUMBER = "ID00410000500999999"


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    monkeypatch.setattr(main, "_AUTOPARSE", False)
    monkeypatch.setattr(main, "_DOC_VERIFY", False)
    monkeypatch.setattr(main.ai_local, "provider", lambda: "none")


@pytest.fixture
def http():
    with TestClient(main.app) as client:
        headers = {}
        for username, password in (("admin", "admin"), ("auditor1", "pw"), ("applicant1", "pw")):
            response = client.post("/auth/login", json={"username": username, "password": password})
            assert response.status_code == 200, response.text
            headers[username] = {"Authorization": "Bearer " + response.json()["token"]}
        yield client, headers


def new_case(client, headers):
    response = client.post("/cases", json={"company_name": "Scenario B hotfix"}, headers=headers["applicant1"])
    assert response.status_code == 200, response.text
    return response.json()["case_id"]


def test_admin_reads_all_preassessment_data_without_mutating_review(http):
    client, headers = http
    cid = new_case(client, headers)
    with SessionLocal() as db:
        case = db.get(models.CaseApplication, cid)
        case.status = "supplementation_required"
        db.commit()
        before = db.query(models.WorkflowEvent).filter_by(case_id=cid).count()
    result = client.get("/cases", headers=headers["admin"])
    assert result.status_code == 200
    assert any(c["case_id"] == cid and c["status"] == "supplementation_required" for c in result.json()["items"])
    for suffix in ("dossier", "review"):
        result = client.get(f"/cases/{cid}/preassess/{suffix}", headers=headers["admin"])
        assert result.status_code == 200, result.text
    with SessionLocal() as db:
        assert db.query(models.WorkflowEvent).filter_by(case_id=cid).count() == before
    # The existing write gates still reject applicants; admin's existing override is not widened or removed.
    for suffix, body in (("review", {"verdict": "ready"}), ("doc-request", {"items": ["certificate"]})):
        result = client.post(f"/cases/{cid}/preassess/{suffix}", headers=headers["applicant1"], json=body)
        assert result.status_code == 403, result.text


@pytest.mark.parametrize("existing", [False, True])
def test_admin_menu_seed_is_additive_and_preserves_customization(existing):
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    with Session(engine) as db:
        if existing:
            db.add(models.SysMenu(menu_code="GRP_ADMIN", menu_type="folder"))
            db.commit()
        main.seed_menus(db)
        menu = db.query(models.SysMenu).filter_by(menu_code="ADM_PRE").one()
        assert menu.route_path == "adm-pre" and menu.system_admin_yn
        labels = db.query(models.SysMenuI18n).filter_by(menu_id=menu.menu_id).all()
        assert {x.language_code for x in labels} == {"ko", "en", "id"}
        assignment = db.query(models.SysRoleMenu).filter_by(menu_id=menu.menu_id).one()
        assert assignment.role_id == "admin"
        permission = db.query(models.SysMenuPermission).filter_by(menu_id=menu.menu_id).one()
        assert permission.can_view
        assert not any(getattr(permission, f"can_{action}") for action in
                       ("create", "update", "delete", "submit", "approve", "sign"))
        # An existing user's choice, including hiding the new entry, survives all later startups.
        assignment.sort_order, assignment.visible_yn = 73, False
        menu.default_sort_order, menu.use_yn = 42, False
        labels[0].menu_name = "Custom label"
        user = models.User(username="menu-test", password_hash="unused", role="admin", org_id="org_demo")
        db.add(user)
        db.flush()
        override = models.SysUserMenu(user_id=user.user_id, menu_id=menu.menu_id,
                                     sort_order=17, visible_yn=False, override_type="REMOVE")
        db.add(override)
        db.commit()
        main._v4nav_put(db, "v4nav:user:" + user.user_id, {"uid": user.user_id, "role": "admin"},
                       {"hidden": ["adm-pre"], "order": ["adm-docs", "adm-stage", "adm-pre"]})
        db.commit()
        config = deepcopy(main._v4nav_get(db, "v4nav:user:" + user.user_id))
        for _ in range(2):
            main.seed_menus(db)
            assert db.query(models.SysMenu).filter_by(menu_code="ADM_PRE").count() == 1
            assert (assignment.sort_order, assignment.visible_yn) == (73, False)
            assert (menu.default_sort_order, menu.use_yn) == (42, False)
            assert labels[0].menu_name == "Custom label"
            assert (override.sort_order, override.visible_yn, override.override_type) == (17, False, "REMOVE")
            assert main._v4nav_get(db, "v4nav:user:" + user.user_id) == config
    engine.dispose()


@pytest.mark.parametrize("lang", ["ko", "en", "id"])
def test_n01_material_dossier_and_request_use_the_same_tiers(http, lang):
    client, headers = http
    cid = new_case(client, headers)
    expected = {"정제수": "none", "레몬추출물": "source_documents", "젤라틴": "certificate"}
    for name in expected:
        result = client.post(f"/cases/{cid}/materials", headers=headers["applicant1"], json={"name": name})
        assert result.status_code == 200, result.text
    material_rows = client.get(f"/cases/{cid}/materials?lang={lang}", headers=headers["auditor1"]).json()
    assert {row["name"]: row["evidence_tier"] for row in material_rows} == expected
    result = client.get(f"/cases/{cid}/preassess/dossier?lang={lang}", headers=headers["admin"])
    assert result.status_code == 200, result.text
    rows = result.json()["materials"]
    assert {row["name"]: row["evidence_tier"] for row in rows} == expected
    sheet = client.get(f"/cases/{cid}/document-requests?lang={lang}&all_materials=true",
                       headers=headers["applicant1"]).json()
    assert sheet["exempt"] == 1
    for row in rows:
        groups = [g for g in sheet["groups"] if any(m["key"] == row["material_id"] for m in g["materials"])]
        assert set(row["required_evidence_codes"]) == {g["code"] for g in groups}
        assert set(row["required_evidence"]) == {g["label"] for g in groups}
        if row["name"] == "레몬추출물":
            assert row["required_evidence_codes"] == ["source_declaration"]
        if row["name"] == "젤라틴":
            assert "halal_cert" in row["required_evidence_codes"]


def test_n02_applicant_15_b_supplement_deadend_without_auditor_request(http):
    client, headers = http
    cid = new_case(client, headers)
    result = client.post(f"/cases/{cid}/materials", headers=headers["applicant1"], json={"name": "베이컨"})
    assert result.status_code == 200, result.text
    with SessionLocal() as db:
        db.get(models.CaseApplication, cid).status = "pathway_determination"
        db.commit()
    confirmed = client.post(f"/cases/{cid}/pathway/confirm", headers=headers["admin"], json={"pathway": "reguler"})
    assert confirmed.status_code == 200, confirmed.text
    assert confirmed.json()["assessment"]["critical_ingredient_count"] > 0
    assert confirmed.json()["next_state"] == "supplementation_required"
    review = client.get(f"/cases/{cid}/preassess/review", headers=headers["applicant1"]).json()
    assert review["review"] is None and review["doc_request"] is None and review["resubmit"] is None
    sheet = client.get(f"/cases/{cid}/document-requests?all_materials=true", headers=headers["applicant1"]).json()
    assert any(g["reason_text"] for g in sheet["groups"])
    listed = client.get("/cases", headers=headers["auditor1"]).json()["items"]
    row = next(row for row in listed if row["case_id"] == cid)
    assert row["status"] == "supplementation_required" and row["step8"] == 1 and row["owner"] == "client"
    result = client.post(f"/cases/{cid}/preassess/resubmit", headers=headers["applicant1"], json={"note": "보완 완료"})
    assert result.status_code == 200 and result.json()["round"] is None, result.text
    with SessionLocal() as db:
        assert db.get(models.CaseApplication, cid).status == "supplementation_submitted"


def certificate(expiry, warning="date"):
    text = f"HALAL CERTIFICATE\nCertificate No: {NUMBER}\nIssuer: BPJPH\nProduct: Gelatin"
    if expiry:
        text += "\nExpiry Date: " + expiry
    advisories = {
        "date": [{"field": "expiry_date", "issue": "만료일이 없거나 만료되었습니다."},
                 {"field": "issue_date", "issue": "발급일·기간 확인이 필요합니다."}],
        "positive": [{"field": "cert_no", "issue": "원문과 인증번호가 일치합니다."},
                     {"field": "issuer", "issue": "원문과 발급기관이 일치합니다."}],
        "contradictory": [{"field": "cert_no", "issue": "번호가 불일치하지만 동일합니다."},
                          {"field": "document", "issue": "회사명이 다릅니다."}],
        "empty": [],
    }
    verify = {"verdict": "warn", "doc_type_ok": True, "field_issues": [],
              "advisory": advisories[warning], "applicant_action_required": False}
    return {"doc_type": "halal_certificate", "review_status": "approved", "filename": "supplier.txt",
            "fields": {"cert_no": NUMBER, "issuer": "BPJPH", "expiry_date": expiry, "_verify": verify},
            "text_full": text, "content_b64": base64.b64encode(text.encode()).decode()}


@pytest.mark.parametrize("expiry", ["2000-01-01", None])
@pytest.mark.parametrize("warning", ["date", "positive", "contradictory", "empty"])
def test_n03_existing_false_warn_is_accepted_and_not_requested_again(expiry, warning):
    doc = certificate(expiry, warning)
    before = deepcopy(doc)
    reviewed = {**doc, "review_actor": "auditor"}
    assert cert_verify.certificate_evidence_issues(reviewed) == []
    assert cert_verify.verify(NUMBER, [reviewed])["verdict"] == "VERIFIED"
    # Staff diagnostics may retain the AI opinion without requesting expiry correction.
    reasons = main._problem_document_reasons(models.DocumentAsset(**doc))
    assert not {"CERT_EXPIRED", "CERT_EXPIRY_UNKNOWN", "VERIFY_FAILED"}.intersection(
        reason["code"] for reason in reasons)
    assert doc == before  # Reading existing warnings never overwrites audit evidence.


@pytest.mark.parametrize("expiry", ["2000-01-01", None])
@pytest.mark.parametrize("control", ["valid", "number_mismatch", "revoked", "issuer_mismatch", "unapproved"])
def test_n03_material_certificate_link_and_approved_evidence(http, expiry, control):
    client, headers = http
    cid = new_case(client, headers)
    result = client.post(f"/cases/{cid}/materials", headers=headers["applicant1"], json={"name": "Gelatin"})
    mid = result.json()["material_id"]
    values = certificate(expiry)
    if control == "revoked":
        values["text_full"] += "\nStatus: REVOKED"
    if control == "issuer_mismatch":
        values["fields"]["issuer"] = "JAKIM"
    if control == "unapproved":
        values["review_status"] = "pending"
    with SessionLocal() as db:
        doc = models.DocumentAsset(case_id=cid, material_id=mid, **values)
        db.add(doc)
        db.flush()
        material = db.get(models.Material, mid)
        if control != "unapproved":
            state_machine.record_event(db, db.get(models.CaseApplication, cid), "onboarding", "onboarding",
                "documents.review", "auditor", payload={"document_id": doc.document_id,
                "review_status": "approved", "material_scope": [state_machine.material_identity(material)]})
        db.commit()
        assert state_machine.approved_material_evidence(db, material) == (control != "unapproved")
    number = OTHER_NUMBER if control == "number_mismatch" else NUMBER
    response = client.patch(f"/materials/{mid}", headers=headers["applicant1"], json={"cert_no": number})
    assert response.status_code == 200, response.text
    accepted = control in ("valid", "revoked", "issuer_mismatch")
    assert bool(response.json()["screen"].get("cert_promoted")) == accepted, response.json()
    assert response.json()["cert_no"] == (NUMBER if accepted else None)


@pytest.mark.parametrize("field", ["expiry_date", "issue_date", "validity_period"])
def test_n03_date_field_issues_cannot_block_supplier_certificate(field):
    doc = certificate("2000-01-01")
    doc["fields"]["_verify"].update(verdict="fail", field_issues=[
        {"field": field, "code": "ungrounded_value", "issue": "기간 관련 값 불일치"}])
    assert cert_verify.verify(NUMBER, [doc])["verdict"] == "VERIFIED"


@pytest.mark.parametrize("field", ["cert_no", "issuer", "document"])
def test_n03_substantive_verification_failures_still_block(field):
    doc = certificate(None)
    doc["review_status"] = "pending"
    doc["fields"]["_verify"]["field_issues"] = [{"field": field, "code": "ungrounded_value", "issue": "불일치"}]
    assert not cert_verify.promotes(cert_verify.verify(NUMBER, [doc]))


@pytest.mark.parametrize("message", ["모든 항목이 원문과 일치합니다.", "All values match the original."])
def test_n03_positive_only_advisory_without_action_flag_is_not_a_failure(message):
    doc = certificate(None)
    doc["review_status"] = "pending"
    doc["fields"]["_verify"].pop("applicant_action_required")
    doc["fields"]["_verify"]["advisory"] = [{"field": "document", "issue": message}]
    assert cert_verify.verify(NUMBER, [doc])["verdict"] == "VERIFIED"
    # A positive AI statement cannot override the deterministic original-number comparison.
    doc["fields"]["cert_no"] = OTHER_NUMBER
    assert "identifier" in cert_verify.certificate_evidence_issues(doc)
    assert not cert_verify.promotes(cert_verify.verify(OTHER_NUMBER, [doc]))


def test_n03_new_ai_verification_uses_supplier_policy_only(monkeypatch):
    monkeypatch.setattr(intake.ai_local, "llm_json", lambda *args, **kwargs: {
        "verdict": "warn", "doc_type_ok": True, "field_issues": [
            {"field": "expiry_date", "issue": "유효기간이 지났습니다."},
            {"field": "cert_no", "issue": "원문과 일치합니다."}]})
    values = certificate("2000-01-01")
    fields = {k: v for k, v in values["fields"].items() if not k.startswith("_")}
    result = intake.verify_extraction("halal_certificate", "supplier.txt", values["text_full"], fields)
    assert result["verdict"] == "ok" and not result["field_issues"]
    assert {item["field"] for item in result["advisory"]} == {"expiry_date", "cert_no"}
    values["fields"]["_verify"] = result
    assert cert_verify.certificate_evidence_issues(values) == []
    for doc_type in ("penyelia_certificate", "quality_cert", "issued_certificate"):
        other = {**values, "doc_type": doc_type}
        assert cert_verify.evidence_verification(other) is other["fields"]["_verify"]
        assert "expired" in cert_verify.certificate_evidence_issues(other)


def test_n03_date_extraction_diagnostics_do_not_block_supplier_evidence(monkeypatch):
    monkeypatch.setattr(intake.ai_local, "llm_json", lambda *args, **kwargs: {
        "verdict": "ok", "doc_type_ok": True, "field_issues": []})
    doc = certificate(None)
    doc["text_full"] += "\nIssue date: 2099-01-01\nValid until: 2025-01-01"
    doc["fields"]["expiry_date"] = "2099-01-01"
    fields = {key: value for key, value in doc["fields"].items() if not key.startswith("_")}
    result = intake.verify_extraction("halal_certificate", "supplier.txt", doc["text_full"], fields)
    assert result["verdict"] == "fail"
    assert any(item["field"] == "expiry_date" for item in result["field_issues"])
    doc["fields"]["_verify"] = result
    assert cert_verify.verify(NUMBER, [doc])["verdict"] == "VERIFIED"


def test_v4_material_hotfix_regressions():
    result = subprocess.run(["node", "--test", "tests/material_hotfix.test.cjs"], cwd=ROOT,
                            text=True, capture_output=True)
    assert result.returncode == 0, result.stdout + result.stderr


@pytest.mark.parametrize("names,restricted", [
    (["젤라틴", "닭햄"], False), (["소고기"], False), ([], False),
    (["베이컨"], True), (["포크엑기스"], True), (["에탄올(주류)"], True),
    (["babi"], True), (["lard"], True), (["돼지젤라틴"], True), (["khamr"], True),
    (["에탄올"], True), (["Cetyl Alcohol"], False), (["Benzyl Alcohol"], False),
    (["pork-free gelatin"], False), (["혈액"], False),
    (["젤라틴; 주류"], True),
])
def test_b1_only_pork_or_alcohol_requires_preassessment_supplementation(http, names, restricted):
    client, headers = http
    cid = new_case(client, headers)
    for name in names:
        response = client.post(f"/cases/{cid}/materials", headers=headers["applicant1"], json={"name": name})
        assert response.status_code == 200, response.text
    before = client.get(f"/cases/{cid}/document-requests?all_materials=true", headers=headers["applicant1"]).json()
    with SessionLocal() as db:
        db.get(models.CaseApplication, cid).status = "pathway_determination"
        db.commit()
    response = client.post(f"/cases/{cid}/pathway/confirm", headers=headers["admin"], json={"pathway": "reguler"})
    assert response.status_code == 200, response.text
    result = response.json()
    assert result["next_state"] == ("supplementation_required" if restricted else "consultant_review")
    assert bool(result["assessment"]["preassessment_blockers"]) is restricted
    after = client.get(f"/cases/{cid}/document-requests?all_materials=true", headers=headers["applicant1"]).json()
    assert before["groups"] == after["groups"]
    if names == ["젤라틴", "닭햄"]:
        assert result["assessment"]["critical_ingredient_count"] > 0
        assert result["assessment"]["evidence_complete"] is False
        assert any(g["code"] == "halal_cert" for g in after["groups"])


@pytest.mark.parametrize("approved", [False, True])
@pytest.mark.parametrize("problem", [
    "negative", "grounded_negative", "mixed_negative", "doc_type", "partial", "number", "revoked", "issuer_header", "date", "positive",
])
def test_b2_approval_overrides_warning_without_erasing_diagnostics(approved, problem):
    doc = certificate(None, "date" if problem == "date" else "positive")
    doc["review_status"] = "approved" if approved else "pending"
    verification = doc["fields"]["_verify"]
    if problem in ("negative", "grounded_negative"):
        verification["advisory"] = [{"field": "issuer" if problem == "grounded_negative" else "document",
                                     "issue": "Issuer matches but certificate SUSPENDED / WITHDRAWN; 위조 의심"}]
    elif problem == "mixed_negative":
        verification["advisory"] = [{"field": "document", "issue": "All values match the original. Wrong product."}]
    elif problem == "doc_type":
        verification.update(doc_type_ok=False, advisory=[])
    elif problem == "partial":
        verification["advisory"] = [{"field": "document", "code": "partial_analysis", "issue": "부분 분석"}]
    elif problem == "number":
        doc["fields"]["cert_no"] = OTHER_NUMBER
    elif problem == "revoked":
        doc["text_excerpt"] = "Status: REVOKED"
        doc["fields"].update(_cert_not_valid="revoked", _counts_as_evidence=False)
    elif problem == "issuer_header":
        doc["text_full"] = doc["text_full"].replace("Issuer: BPJPH", "BPJPH")
        doc["fields"]["issuer"] = "JAKIM"
    before = deepcopy(doc)
    event = models.WorkflowEvent(action="documents.review", actor_type="auditor",
                                 payload={"review_status": doc["review_status"]})
    reviewed = {**doc, "review_actor": state_machine.document_review_actor(event)}
    reviews = {None: event}
    accepted = approved or problem in ("date", "positive")
    assert (not cert_verify.certificate_evidence_issues(reviewed)) is accepted
    assert (cert_verify.verify(doc["fields"]["cert_no"], [reviewed])["verdict"] == "VERIFIED") is accepted
    assert bool(material_tiers.certificate_facts(models.DocumentAsset(**doc), review_events=reviews)) is accepted
    if problem == "number":
        alias_doc = deepcopy(doc)
        alias_doc["fields"]["certificate_no"] = alias_doc["fields"].pop("cert_no")
        assert bool(material_tiers.certificate_facts(models.DocumentAsset(**alias_doc), review_events=reviews)) is accepted
    if problem not in ("date", "positive"):
        assert cert_verify.certificate_evidence_issues(doc, honor_review=False)
        assert main._problem_document_reasons(models.DocumentAsset(**doc))
    assert doc == before


def test_b2_unlabelled_issuer_header_is_checked_against_original():
    doc = certificate(None)
    doc["review_status"] = "pending"
    doc["text_full"] = doc["text_full"].replace("Issuer: BPJPH", "BPJPH")
    assert cert_verify.verify(NUMBER, [doc])["verdict"] == "VERIFIED"
    doc["fields"]["issuer"] = "JAKIM"
    assert "issuer" in cert_verify.certificate_evidence_issues(doc)
    assert cert_verify.verify(NUMBER, [doc])["verdict"] != "VERIFIED"


@pytest.mark.parametrize("doc_type_ok,code", [(False, "document_type_mismatch"), (True, "partial_analysis")])
def test_b2_new_verification_preserves_type_and_partial_warnings(monkeypatch, doc_type_ok, code):
    monkeypatch.setattr(intake.ai_local, "llm_json", lambda *args, **kwargs: {
        "verdict": "warn", "doc_type_ok": doc_type_ok,
        "summary": "할랄 인증서가 아님" if not doc_type_ok else "부분 분석",
        "field_issues": [] if not doc_type_ok else [{"field": "document", "code": code, "issue": "부분 분석"}]})
    doc = certificate(None)
    fields = {k: v for k, v in doc["fields"].items() if not k.startswith("_")}
    result = intake.verify_extraction("halal_certificate", "supplier.txt", doc["text_full"], fields)
    assert result["verdict"] == "warn" and result["doc_type_ok"] is doc_type_ok
    if doc_type_ok:
        # Raw LLM codes cannot impersonate system-generated partial-analysis markers.
        assert {"field": "document", "issue": "부분 분석", "ai_code": "other"} in result["advisory"]
        assert all("code" not in item for item in result["advisory"])
    else:
        assert any(item.get("code") == code for item in result["advisory"])
    doc["fields"]["_verify"] = result
    doc["review_status"] = "pending"
    assert cert_verify.verify(NUMBER, [doc])["verdict"] != "VERIFIED"
    doc["review_status"] = "approved"
    doc["review_actor"] = "auditor"
    assert cert_verify.verify(NUMBER, [doc])["verdict"] == "VERIFIED"


@pytest.mark.parametrize("name", [
    "알코올", "알콜", "에틸 알코올", "에틸  알코올", "에틸 알콜", "음용 알코올",
    "와인", "맥주", "소주", "위스키", "브랜디", "사케", "막걸리", "미림", "맛술", "청주",
    "에탄올", "추출용 에탄올", "ethyl alcohol", "ethanol", "water with alcohol",
    "돈피", "삼겹살", "돼지젤라틴", "베이컨", "돈까스", "포크엑기스", "pork", "pig", "hog",
    "vodka", "whisky", "whiskey", "brandy", "champagne", "liquor", "sake", "mirin",
    "prosciutto", "pancetta", "pepperoni", "chorizo", "gammon", "ham", "lard",
])
@pytest.mark.parametrize("in_note", [False, True])
def test_c1_preassessment_uses_merged_screening_for_aliases(monkeypatch, name, in_note):
    # A missing scan_text alias must not bypass the merged/token/HIGH1 decision path.
    monkeypatch.setattr(screening, "scan_text", lambda text: [])
    material = models.Material(name="Water" if in_note else name, note=name if in_note else "")
    with SessionLocal() as db:
        restricted = material_tiers.preassessment_restrictions(db, material)
    assert restricted, (name, in_note)
    assert all(r["category"] == "alcohol" or r["uid"] == "ing.lard"
               or r["uid"].startswith("ing.pork") for r in restricted)


@pytest.mark.parametrize("name,tier", [
    ("와인식초", "source_documents"), ("와인 식초", "source_documents"),
    ("wine vinegar", "source_documents"), ("맥주효모", "source_documents"),
    ("맥주 효모", "source_documents"), ("brewer's yeast", "source_documents"),
    ("알코올 프리", "source_documents"), ("무알코올", "source_documents"),
    ("무알콜", "source_documents"), ("alcohol-free", "source_documents"),
    ("무알코올 맥주", "source_documents"), ("non-alcoholic beer", "source_documents"),
    ("alcohol-free wine", "source_documents"), ("포크레인", None), ("그라햄", None),
    ("돼지감자", None), ("Benzyl Alcohol", "none"), ("세틸 알코올", None),
    ("소고기", "certificate"), ("닭햄", "certificate"), ("혈액", "certificate"),
])
def test_c1_homonyms_and_non_beverages_keep_existing_evidence_policy(name, tier):
    material = models.Material(name=name)
    screening.apply_screen(material)
    if "식초" in name or "vinegar" in name:
        assert material.matched_uid == "ing.vinegar"
    with SessionLocal() as db:
        assert material_tiers.preassessment_restrictions(db, material) == []
        if tier:
            assert material_tiers.evidence_tier(db, material) == tier


@pytest.mark.parametrize("name", ["와인식초; 돼지", "맥주효모; 맥주", "무알코올; 소주",
                                  "not alcohol-free beer", "혈액; hog", "포크레인; 베이컨"])
def test_c1_masks_do_not_hide_independent_or_double_negated_risks(name):
    with SessionLocal() as db:
        assert material_tiers.preassessment_restrictions(db, models.Material(name=name))


@pytest.fixture
def review_db():
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    with Session(engine) as db:
        case = models.CaseApplication(case_id="review2", org_id="review2-org",
                                      company_name="Review boundary", status="onboarding")
        material = models.Material(material_id="review2-material", case_id=case.case_id, name="Gelatin")
        db.add_all([case, material])
        db.commit()
        yield db, case, material
    engine.dispose()


def reviewed_asset(db, case, material, *, role="auditor", problem="clean", doc_type="halal_certificate"):
    values = certificate(None, "positive")
    values["doc_type"] = doc_type
    if problem == "warning":
        values["fields"]["_verify"] = {"verdict": "fail", "field_issues": [{"field": "document", "issue": "Wrong product"}]}
    elif problem in ("revoked", "draft"):
        values["text_excerpt"] = "Status: " + problem.upper()
        values["fields"].update(_cert_not_valid=problem, _counts_as_evidence=False)
    elif problem == "number":
        values["fields"]["cert_no"] = OTHER_NUMBER
    elif problem == "issuer":
        values["fields"]["issuer"] = "JAKIM"
    elif problem == "unlabelled":
        values["text_full"] = "HALAL CERTIFICATE\nIssuer: BPJPH"
    elif problem == "excluded":
        values["fields"]["_counts_as_evidence"] = False
    elif problem == "unreadable":
        values["fields"]["_ocr_error"] = "CORRUPT"
    # Neither extracted metadata nor an uploader's role grants a review override.
    values["fields"]["review_actor"] = "auditor"
    doc = models.DocumentAsset(case_id=case.case_id, material_id=material.material_id,
                               uploader_role="admin", **values)
    db.add(doc)
    db.flush()
    if role:
        state_machine.record_event(db, case, case.status, case.status, "documents.review", role,
            payload={"document_id": doc.document_id, "review_status": "approved",
                     "material_scope": [state_machine.material_identity(material)]})
    db.commit()
    return doc


@pytest.mark.parametrize("role", ["auditor", "admin", "consultant", "operator", "fatwa_liaison", None])
@pytest.mark.parametrize("problem", ["clean", "warning", "revoked", "draft", "number", "issuer",
                                     "unlabelled", "excluded", "unreadable"])
def test_c3_only_current_auditor_review_waives_certificate_issues(review_db, role, problem):
    db, case, material = review_db
    doc = reviewed_asset(db, case, material, role=role, problem=problem)
    before = deepcopy(doc.fields)
    accepted = problem == "clean" or role in ("auditor", "admin") and problem not in ("excluded", "unreadable")
    assert bool(material_tiers.certificate_facts(doc)) is accepted
    assert bool(material_tiers.case_certificates(db, case.case_id)) is accepted
    assert state_machine.approved_material_evidence(db, material) is (accepted and role is not None)
    number = doc.fields["cert_no"]
    result, _, docs = main._material_certificate_input(db, case.case_id, number, material_id=material.material_id)
    assert bool(result) is accepted and bool(docs) is accepted
    assert doc.fields == before


@pytest.mark.parametrize("doc_type", ["quality_cert", "slaughter_cert", "supplier_declaration"])
@pytest.mark.parametrize("problem,issue", [("warning", "verification"), ("revoked", "invalid_status"),
                                           ("draft", "invalid_status")])
def test_c4_non_halal_documents_never_receive_warning_override(review_db, doc_type, problem, issue):
    db, case, material = review_db
    doc = reviewed_asset(db, case, material, problem=problem, doc_type=doc_type)
    assert issue in cert_verify.certificate_evidence_issues({
        "doc_type": doc_type, "review_status": "approved", "review_actor": "auditor",
        "fields": doc.fields, "text_full": doc.text_full, "text_excerpt": doc.text_excerpt})
    assert not state_machine.approved_material_evidence(db, material)


@pytest.mark.parametrize("action", ["documents.reclassify", "documents.reprocess", "documents.review"])
def test_c2_later_change_or_consultant_review_invalidates_auditor_override(review_db, action):
    db, case, material = review_db
    doc = reviewed_asset(db, case, material, problem="warning")
    assert state_machine.approved_material_evidence(db, material)
    state_machine.record_event(db, case, case.status, case.status, action, "consultant",
        payload={"document_id": doc.document_id, "review_status": "approved",
                 "material_scope": [state_machine.material_identity(material)]})
    db.commit()
    # Even a legacy row still marked approved cannot reuse the earlier auditor event.
    assert not material_tiers.certificate_facts(doc)
    assert not state_machine.approved_material_evidence(db, material)
    assert main._material_certificate_input(db, case.case_id, NUMBER, material_id=material.material_id)[0] is None
    state_machine.record_event(db, case, case.status, case.status, "documents.review", "auditor",
        payload={"document_id": doc.document_id, "review_status": "approved",
                 "material_scope": [state_machine.material_identity(material)]})
    db.commit()
    assert material_tiers.certificate_facts(doc)
    assert state_machine.approved_material_evidence(db, material)


@pytest.mark.parametrize("bulk", [False, True])
def test_c2_reclassification_resets_review_and_requires_new_auditor_approval(http, monkeypatch, bulk):
    client, headers = http
    cid = new_case(client, headers)
    with SessionLocal() as db:
        case = db.get(models.CaseApplication, cid)
        material = models.Material(case_id=cid, name="Gelatin")
        db.add(material)
        db.flush()
        doc = reviewed_asset(db, case, material, problem="revoked", doc_type="quality_cert")
        doc.review_note = "Old type reviewed"
        db.commit()
        did, mid = doc.document_id, material.material_id
    if bulk:
        monkeypatch.setattr(intake, "refine_doctype_reason", lambda filename, current: ("halal_certificate", "certificate filename"))
        response = client.post(f"/cases/{cid}/documents/re-classify", headers=headers["admin"])
        assert response.status_code == 200 and response.json()["changed_count"] == 1, response.text
    else:
        response = client.patch(f"/documents/{did}/reclassify", headers=headers["applicant1"],
                                json={"doc_type": "halal_certificate"})
        assert response.status_code == 200, response.text
    with SessionLocal() as db:
        doc = db.get(models.DocumentAsset, did)
        assert (doc.doc_type, doc.review_status, doc.review_note) == ("halal_certificate", "pending", None)
        event = state_machine.document_review_events(db, cid)[did]
        assert event.action == "documents.reclassify"
        assert not material_tiers.certificate_facts(doc)
        assert not state_machine.approved_material_evidence(db, db.get(models.Material, mid))
        assert main._material_certificate_input(db, cid, NUMBER, material_id=mid)[0] is None
    response = client.patch(f"/documents/{did}/review", headers=headers["auditor1"], json={"review_status": "approved"})
    assert response.status_code == 200, response.text
    with SessionLocal() as db:
        assert material_tiers.certificate_facts(db.get(models.DocumentAsset, did))
        assert state_machine.approved_material_evidence(db, db.get(models.Material, mid))


@pytest.mark.parametrize("approved", [False, True])
@pytest.mark.parametrize("warning", ["date", "positive"])
@pytest.mark.parametrize("verdict", ["warn", "fail", "ok"])
def test_c5_pending_certificate_diagnostics_filter_date_and_positive_advisories(approved, warning, verdict):
    doc = certificate(None, warning)
    doc["review_status"] = "approved" if approved else "pending"
    doc["fields"]["_verify"]["verdict"] = verdict
    if warning == "date":
        doc["fields"]["_verify"]["field_issues"] = [{"field": "expiry_date", "issue": "Expired"}]
    before = deepcopy(doc)
    reasons = main._problem_document_reasons(models.DocumentAsset(**doc))
    assert bool({r["code"] for r in reasons} & {"VERIFY_WARN", "VERIFY_FAILED"}) is approved
    assert doc == before


def test_c1_alias_seed_sync_preserves_local_aliases_and_is_idempotent(review_db):
    db, _, _ = review_db
    ontology_seed.seed(db)
    uids = ("ing.pork", "ing.ethanol", "ing.ethanol_beverage")
    for uid in uids:
        db.get(models.IngredientOntology, uid).aliases = {"en": ["local-alias-" + uid]}
    db.commit()
    ontology_seed.seed(db)
    current = {uid: deepcopy(db.get(models.IngredientOntology, uid).aliases) for uid in uids}
    ontology_seed.seed(db)
    for uid in uids:
        assert db.get(models.IngredientOntology, uid).aliases == current[uid]
        assert "local-alias-" + uid in current[uid]["en"]
    assert {"돈피", "삼겹살"} <= set(current["ing.pork"]["ko"])
    assert {"알코올", "알콜", "에틸 알코올"} <= set(current["ing.ethanol"]["ko"])
    assert {"와인", "맥주", "미림"} <= set(current["ing.ethanol_beverage"]["ko"])


@pytest.mark.parametrize("bulk", [False, True])
def test_c2_same_type_reclassification_keeps_the_current_review(http, monkeypatch, bulk):
    client, headers = http
    cid = new_case(client, headers)
    with SessionLocal() as db:
        case = db.get(models.CaseApplication, cid)
        material = models.Material(case_id=cid, name="Gelatin")
        db.add(material)
        db.flush()
        doc = reviewed_asset(db, case, material, problem="warning")
        did = doc.document_id
        old_event = state_machine.document_review_events(db, cid)[did].event_id
    if bulk:
        monkeypatch.setattr(intake, "refine_doctype_reason", lambda filename, current: (current, "same type"))
        response = client.post(f"/cases/{cid}/documents/re-classify", headers=headers["admin"])
        assert response.status_code == 200 and response.json()["changed_count"] == 0, response.text
    else:
        response = client.patch(f"/documents/{did}/reclassify", headers=headers["applicant1"],
                                json={"doc_type": "halal_certificate"})
        assert response.status_code == 200, response.text
    with SessionLocal() as db:
        doc = db.get(models.DocumentAsset, did)
        assert doc.review_status == "approved"
        assert state_machine.document_review_events(db, cid)[did].event_id == old_event
        assert material_tiers.certificate_facts(doc)


@pytest.mark.parametrize("problem", ["clean", "warning", "revoked"])
def test_c3_consultant_review_endpoint_keeps_general_approval_without_override(http, problem):
    client, headers = http
    response = client.post("/auth/login", json={"username": "consultant1", "password": "pw"})
    assert response.status_code == 200, response.text
    consultant_headers = {"Authorization": "Bearer " + response.json()["token"]}
    cid = new_case(client, headers)
    with SessionLocal() as db:
        case = db.get(models.CaseApplication, cid)
        material = models.Material(case_id=cid, name="Gelatin")
        db.add(material)
        db.flush()
        doc = reviewed_asset(db, case, material, role=None, problem=problem)
        doc.review_status = "pending"
        db.commit()
        did, mid = doc.document_id, material.material_id
    response = client.patch(f"/documents/{did}/review", headers=consultant_headers, json={"review_status": "approved"})
    assert response.status_code == 200 and response.json()["review_status"] == "approved", response.text
    with SessionLocal() as db:
        assert state_machine.document_review_events(db, cid)[did].actor_type == "consultant"
        assert bool(material_tiers.certificate_facts(db.get(models.DocumentAsset, did))) is (problem == "clean")
        assert state_machine.approved_material_evidence(db, db.get(models.Material, mid)) is (problem == "clean")


@pytest.mark.parametrize("problem", ["negative", "type", "partial"])
def test_c5_substantive_pending_warnings_still_appear_in_problem_documents(problem):
    doc = certificate(None, "contradictory")
    doc["review_status"] = "pending"
    if problem == "type":
        doc["fields"]["_verify"].update(doc_type_ok=False, advisory=[])
    elif problem == "partial":
        doc["fields"]["_verify"]["advisory"] = [{"field": "document", "code": "partial_analysis", "issue": "Partial"}]
    assert "VERIFY_WARN" in {r["code"] for r in main._problem_document_reasons(models.DocumentAsset(**doc))}


@pytest.mark.parametrize("repeat", ["A-", "가-"])
def test_c1_non_ethanol_mask_handles_long_text_without_backtracking(repeat):
    text = "Benzyl Alcohol; " + repeat * 100000
    started = perf_counter()
    assert "ing.ethanol" not in dict(screening.scan_text(text))
    assert perf_counter() - started < 3.0
