"""Anonymous intake, real material tiers, delivery and supplier evidence policy."""
import hashlib
import json
import subprocess
from datetime import date, datetime, timedelta
from html import escape
from pathlib import Path

import anyio
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import text

from app import cert_verify, mail_features, main as m, models, preassess_quick_check as qc
from app.db import SessionLocal
from app.routers import preassess_edition as pe
from test_preassess_edition import actors


@pytest.fixture(autouse=True)
def isolated_quick_check(monkeypatch):
    monkeypatch.setenv("GLHAC_EDITION", "preassess")
    monkeypatch.setenv("GLHAC_RATE_LIMIT_PER_MIN", "0")
    monkeypatch.delenv("GLHAC_SMTP_HOST", raising=False)
    monkeypatch.setattr(mail_features, "_hits", {})
    monkeypatch.setattr(m, "_RL_WRITE_HITS", {})


@pytest.fixture
def client():
    with TestClient(m.app) as client:
        yield client


def payload(**changes):
    return {"company": "한빛식품", "email": "contact@example.com", "phone": "010-1234-5678",
            "product": "검사제품", "category": "food", "category_other": "",
            "ingredients": "소듐벤조에이트, 젤라틴; 레몬추출물\n알수없는원료xyz", "consent": True,
            "lang": "ko", **changes}


def test_parentheses_children_semicolons_nested_and_duplicates():
    rows = qc.split_ingredients(" 간장(대두, 소맥), 향미증진제(L-글루타민산나트륨); 간장(대두,소맥)\n"
                                "혼합물(소스(대두, 젤라틴), 정제염)\r\n정제수（물,소금）")
    assert [row["name"] for row in rows] == ["간장", "향미증진제", "혼합물", "정제수"]
    assert rows[0]["children"] == ["대두", "소맥"]
    assert rows[1]["children"] == ["L-글루타민산나트륨"]
    assert rows[2]["children"] == ["소스(대두, 젤라틴)", "정제염"]
    assert rows[3]["children"] == ["물", "소금"]
    assert all(row["original_names"] == [] for row in rows)
    assert rows[0]["input_name"] == "간장(대두, 소맥)"
    assert qc.analyze("혼합물(정제수, 젤라틴)")["rows"][0]["tier"] == "certificate"


@pytest.mark.parametrize("lang", ["ko", "en", "id"])
def test_anonymous_three_tiers_persistence_and_ip_hash(client, lang):
    ip = "203.0.113.92"
    response = client.post("/pe/quick-check", json=payload(lang=lang), headers={"X-Forwarded-For": ip})
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["result"]["counts"] == {"total": 4, "none": 1, "source_documents": 2, "certificate": 1}
    assert [row["tier"] for row in body["result"]["rows"]] == ["none", "certificate", "source_documents", "source_documents"]
    assert any(item["key"] == "qc_basis_exempt" and item["name"] for item in body["result"]["rows"][0]["basis"])
    assert any(item == {"key": "qc_basis_unknown"} for item in body["result"]["rows"][-1]["basis"])
    assert any(item["key"] == "qc_basis_risk" and item["name"] == "젤라틴" for item in body["result"]["rows"][1]["basis"])
    assert body["mail_status"] == "not_configured"
    with SessionLocal() as db:
        record = db.get(models.PreassessQuickCheck, body["id"])
        assert record.company == payload()["company"] and record.email == payload()["email"]
        assert record.phone == payload()["phone"] and record.ingredients_raw == payload()["ingredients"]
        assert record.lang == lang and record.created_at and record.result == body["result"]
        assert record.client_ip_hash == hashlib.sha256(ip.encode()).hexdigest()
        raw = db.execute(text("SELECT * FROM preassess_quick_check WHERE id = :id"), {"id": body["id"]}).mappings().one()
        assert ip not in str(dict(raw))
    assert all(ip not in str(key) for key in mail_features._hits)
    assert response.headers["cache-control"] == "no-store"


@pytest.mark.parametrize("changes", [
    {"company": " "}, {"company": "x" * 201}, {"product": ""}, {"product": "x" * 201},
    {"email": "wrong@address"}, {"email": "a" * 250 + "@example.com"}, {"email": "x@example.com\r\nBcc: a@b.com"},
    {"phone": ""}, {"phone": "01012345678"}, {"phone": "010-12-5678"},
    {"category": "invalid"}, {"category": "other"}, {"category_other": "x" * 201},
    {"ingredients": " , ; \n"}, {"ingredients": "x" * 20001}, {"ingredients": "x" * 301},
    {"ingredients": ",".join(f"item-{i}" for i in range(201))}, {"ingredients": "간장(대두,소맥"},
    {"ingredients": "간장)대두("}, {"ingredients": "()"},
    {"consent": False}, {"consent": "true"}, {"consent": 1}, {"lang": "fr"},
])
def test_validation_uses_existing_422_shape(client, changes):
    response = client.post("/pe/quick-check", json=payload(**changes))
    assert response.status_code == 422, response.text
    assert response.json()["detail"]["code"] == "VALIDATION_ERROR"
    assert not mail_features._hits


@pytest.mark.parametrize("missing", ["company", "email", "phone", "product", "category", "ingredients", "consent"])
def test_missing_required_values(client, missing):
    body = payload(); body.pop(missing)
    assert client.post("/pe/quick-check", json=body).status_code == 422


def test_limits_and_other_category_at_boundary(client):
    body = payload(company="x" * 200, product="x" * 200, category="other", category_other="직접 입력",
                   ingredients=",".join(["x" * 300, *[f"raw-{i}" for i in range(199)]]))
    response = client.post("/pe/quick-check", json=body)
    assert response.status_code == 200, response.text
    assert response.json()["result"]["counts"]["total"] == 200


@pytest.mark.parametrize("limited_by,maximum", [("ip", 10), ("email", 5)])
def test_hourly_rate_limits_and_reset(client, monkeypatch, limited_by, maximum):
    now = [10000.0]
    monkeypatch.setattr(mail_features.time, "time", lambda: now[0])
    def request(index):
        return client.post("/pe/quick-check", json=payload(ingredients="소듐벤조에이트",
            email=f"user{index}@example.com" if limited_by == "ip" else "SAME@example.com" if index % 2 else "same@example.com"),
            headers={"X-Forwarded-For": "203.0.113.9" if limited_by == "ip" else f"203.0.113.{index}"})
    for i in range(maximum):
        assert request(i).status_code == 200
    response = request(maximum)
    assert response.status_code == 429
    assert response.json()["detail"]["code"] == "EMAIL_RATE_LIMIT"
    now[0] += 3601
    assert request(maximum + 1).status_code == 200


def test_staff_list_latest_fifty_and_no_applicant_access(client, actors):
    assert client.get("/pe/quick-checks").status_code == 401
    for role in ("applicant", "consultant"):
        assert client.get("/pe/quick-checks", headers=actors[role]["headers"]).status_code == 403
    start = datetime.utcnow() + timedelta(days=1)
    with SessionLocal() as db:
        for i in range(53):
            db.add(models.PreassessQuickCheck(company=f"company-{i}", email="c@example.com", phone="010-1234-5678",
                product=f"product-{i}", category="food", ingredients_raw="소금", result=qc.analyze("소금"),
                lang="ko", client_ip_hash="a" * 64, created_at=start + timedelta(seconds=i)))
        db.commit()
    for role in ("admin", "auditor"):
        body = client.get("/pe/quick-checks", headers=actors[role]["headers"]).json()
        assert body["total"] >= 53 and len(body["items"]) == 50
        assert [item["company"] for item in body["items"]] == [f"company-{i}" for i in range(52, 2, -1)]
        assert not any(key in body["items"][0] for key in ("email", "phone", "client_ip_hash"))


@pytest.mark.parametrize("lang", ["ko", "en", "id"])
@pytest.mark.parametrize("fails", [False, True])
def test_background_mail_status_escaping_and_existing_document_copy(client, monkeypatch, lang, fails):
    sent = []
    monkeypatch.setattr(pe.mail_delivery, "settings", lambda: ("smtp.invalid", "sender@example.com"))
    def send(*args, **kwargs):
        sent.append((args, kwargs))
        if fails:
            raise RuntimeError("test delivery failure")
    monkeypatch.setattr(pe.mail_delivery, "send", send)
    company = '<script>alert("company")</script>&'
    body = client.post("/pe/quick-check", json=payload(company=company, lang=lang)).json()
    assert body["mail_status"] == "queued"
    args, kwargs = sent[0]
    assert kwargs == {"subject_prefix": ""}
    assert args[0] == payload()["email"]
    assert escape(company) in args[3] and company not in args[3]
    tr = pe._dictionary()[lang]
    assert tr["intake_mail_source_document"] in args[2]
    assert escape(tr["intake_mail_halal_document"]) in args[3]
    assert tr["qc_disclaimer"] in args[2]
    status_url = f"/pe/quick-check/{body['id']}/mail-status"
    assert client.get(status_url).status_code == 404
    assert client.get(status_url, headers={"X-Quick-Check-Token": "invalid"}).status_code == 404
    response = client.get(status_url, headers={"X-Quick-Check-Token": body["mail_token"]})
    assert response.json() == {"mail_status": "failed" if fails else "sent"}
    with SessionLocal() as db:
        assert db.get(models.PreassessQuickCheck, body["id"]).mail_status == response.json()["mail_status"]


def test_mail_is_enqueued_not_sent_in_request_handler(client, monkeypatch):
    tasks = []
    monkeypatch.setattr(pe.mail_delivery, "settings", lambda: ("smtp.invalid", "sender@example.com"))
    monkeypatch.setattr(pe.BackgroundTasks, "add_task", lambda self, fn, *args, **kw: tasks.append((fn, args)))
    monkeypatch.setattr(pe.mail_delivery, "send", lambda *a, **k: pytest.fail("synchronous mail"))
    body = client.post("/pe/quick-check", json=payload()).json()
    assert body["mail_status"] == "queued" and tasks[0][0] == qc.deliver
    assert tasks[0][1][0] == body["id"]


def test_public_endpoints_still_require_preassess_edition(client, monkeypatch):
    monkeypatch.delenv("GLHAC_EDITION")
    assert client.post("/pe/quick-check", json=payload()).status_code == 404
    assert client.get("/pe/quick-checks").status_code == 404
    assert client.get("/pe/quick-check/unknown/mail-status").status_code == 404


@pytest.mark.parametrize("expiry", ["2000-01-01", None, "unreadable"])
def test_supplier_certificate_expiry_does_not_block_evidence_or_request_renewal(expiry):
    number = "HC-12345678"
    fields = {"cert_no": number, "issuer": "KMF", "expiry_date": expiry, "material_names": ["Gelatin"],
              "_missing_fields": ["expiry_date"],
              "_verify": {"verdict": "warn", "doc_type_ok": True, "source": "llm",
                          "field_issues": [{"field": "expiry_date", "issue": "expired or unreadable"}]}}
    source = "HALAL CERTIFICATE\nCertificate No: " + number + "\nKMF\nProduct name: Gelatin"
    view = {"doc_type": "halal_certificate", "fields": fields, "text": source, "review_status": "approved"}
    assert cert_verify.certificate_evidence_issues(view, date(2026, 12, 15)) == []
    assert cert_verify.verify(number, [view])["verdict"] == "VERIFIED"
    with SessionLocal() as db:
        org = models.Org(org_id=models.uid(), name="Certificate policy test"); db.add(org); db.flush()
        case = models.CaseApplication(org_id=org.org_id, company_name="Certificate policy test")
        db.add(case); db.flush()
        material = models.Material(case_id=case.case_id, name="Gelatin", source="animal", source_known=True)
        db.add(material); db.flush()
        doc = models.DocumentAsset(case_id=case.case_id, material_id=material.material_id,
            filename="supplier.pdf", doc_type="halal_certificate", fields=fields, text_full=source,
            confidence=.99, content_b64="cGRm", review_status="approved")
        db.add(doc); db.flush()
        m.sm.record_event(db, case, case.status, case.status, "documents.review", "auditor", None,
                          {"document_id": doc.document_id, "review_status": "approved",
                           "material_scope": [m.sm.material_identity(material)]})
        db.commit()
        assert m.sm.approved_material_evidence(db, material)
        assert not m._problem_document_reasons(doc)
        assert not any(a["code"] == "certificate_renewal" for a in pe._intake_check(db, case, "ko")["actions"])
        doc.fields = {**fields, "_cert_not_valid": True}; db.commit()
        assert not m.sm.approved_material_evidence(db, material)
        assert any(a["code"] == "certificate_renewal" and a["reason"] == "invalid_status"
                   for a in pe._intake_check(db, case, "ko")["actions"])


def test_non_supplier_expiry_stays_an_issue():
    assert "expired" in cert_verify.certificate_evidence_issues({"doc_type": "quality_cert",
        "fields": {"expiry_date": "2000-01-01"}})


def test_expiry_only_warning_never_erases_other_verification_issues():
    fields = {"cert_no": "HC-12345678", "_verify": {"verdict": "warn", "doc_type_ok": True,
        "field_issues": [{"field": "expiry_date", "issue": "unreadable"}],
        "advisory": [{"field": "issuer", "issue": "unknown issuer"}]}}
    doc = {"doc_type": "halal_certificate", "fields": fields, "text": "Certificate No: HC-12345678"}
    assert "verification" in cert_verify.certificate_evidence_issues(doc)
    assert fields["_verify"]["field_issues"][0]["field"] == "expiry_date"  # Read-only projection.
    fields["_verify"] = {"verdict": "warn", "source": "llm", "doc_type_ok": True,
                         "advisory": [{"field": "expiry_date", "issue": "expired"}]}
    assert cert_verify.certificate_evidence_issues(doc) == []


def test_saved_expiry_requests_are_not_current_actions_or_mail():
    from app import preassess_cases
    check = {"actions": [{"code": "certificate_renewal", "reason": "expired", "documents": [{"filename": "old.pdf"}]},
                         {"code": "certificate_renewal", "reason": "invalid_status", "documents": [{"filename": "void.pdf"}]}]}
    actions = preassess_cases.receipt_actions(check)
    assert len(actions) == 1 and actions[0]["reason"] == "invalid_status"
    draft = {"intake_checks": {"ko": check}}
    assert preassess_cases.draft_summary(draft)["applicant_action_count"] == 1
    assert all(row["filename"] != "old.pdf" for row in preassess_cases.priority_rows(draft))


@pytest.mark.parametrize("raw", [
    "복합조미료(정제수, 포크엑기스)", "소시지(염화나트륨, 베이컨)", "막걸리(정제수)",
    "복합원료(소듐벤조에이트, 알수없는원료xyz)", "간장(대두, 소맥)", "복합조미료(정제수; 포크엑기스)",
])
def test_gemini_compounds_never_inherit_one_childs_exemption(raw, monkeypatch):
    original = qc.preassess_materials.classify_row
    calls = []
    def classify(row):
        calls.append(row.copy())
        return original(row)
    monkeypatch.setattr(qc.preassess_materials, "classify_row", classify)
    row = qc.analyze(raw)["rows"][0]
    assert row["tier"] in ("source_documents", "certificate")
    assert calls[0]["name"] == raw
    assert all(call["original_names"] == [] for call in calls)
    if row["children"]:
        assert [sub["input_name"] for sub in row["sub_results"]] == row["children"]
        assert all(sub["basis"] and sub["document_key"] for sub in row["sub_results"])


@pytest.mark.parametrize("raw,child", [
    ("소스(알코올)", "알코올"), ("향료(알콜)", "알콜"), ("가공식품(알코올 2%)", "알코올 2%"),
])
def test_unspaced_parenthesized_alcohol_requires_certificate(raw, child):
    row = qc.analyze(raw)["rows"][0]
    assert row["children"] == [child]
    assert row["tier"] == "certificate"
    assert [(sub["input_name"], sub["tier"]) for sub in row["sub_results"]] == [(child, "certificate")]


@pytest.mark.parametrize("raw,sauce_name", [
    ("혼합물(소스(정제수, 젤라틴), 소금)", "소스(정제수, 젤라틴)"),
    ("혼합물(소스(정제수; 젤라틴); 소금)", "소스(정제수; 젤라틴)"),
])
def test_nested_child_risk_propagates_without_flattening_names(raw, sauce_name):
    row = qc.analyze(raw)["rows"][0]
    assert row["tier"] == "certificate"
    sauce = row["sub_results"][0]
    assert sauce["input_name"] == sauce_name and sauce["tier"] == "certificate"
    assert [sub["input_name"] for sub in sauce["sub_results"]] == ["정제수", "젤라틴"]
    assert sauce["sub_results"][1]["tier"] == "certificate"


@pytest.mark.parametrize("raw,name,children", [
    ("소스(알코올)", "소스", ["알코올"]),
    ("향료(알콜)", "향료", ["알콜"]),
    ("가공식품(알코올 2%)", "가공식품", ["알코올 2%"]),
    ("향미증진제(L-글루타민산나트륨)", "향미증진제", ["L-글루타민산나트륨"]),
    ("복합조미료(정제수; 포크엑기스)", "복합조미료", ["정제수", "포크엑기스"]),
    ("1,3-Butylene Glycol", "1,3-Butylene Glycol", []),
    ("1,3-Butanediol", "1,3-Butanediol", []),
    ("1,2-헥산다이올", "1,2-헥산다이올", []),
    ("Poly(ethylene terephthalate)", "Poly", ["ethylene terephthalate"]),
    ("L-(+)-주석산", "L--주석산", ["+"]),
    ("혼합제제(L-(+)-주석산, 정제수)", "혼합제제", ["L-(+)-주석산", "정제수"]),
    ("식물성유지(팜유(말레이시아산) 100%)", "식물성유지", ["팜유(말레이시아산) 100%"]),
    ("(소금)", "소금", []),
    ("((소금))", "소금", []),
    ("혼합물(1,3-Butylene Glycol, 소금)", "혼합물", ["1,3-Butylene Glycol", "소금"]),
    ("혼합물 (소스(대두, 젤라틴); 정제염)", "혼합물", ["소스(대두, 젤라틴)", "정제염"]),
    ("혼합물(1,3-Butylene Glycol; 소스(알코올, 정제수))", "혼합물", ["1,3-Butylene Glycol", "소스(알코올, 정제수)"]),
])
def test_gemini_split_examples_and_complete_name_classification(raw, name, children):
    parsed = qc.split_ingredients(raw)
    assert parsed == [{"input_name": raw, "name": name, "original_names": [], "children": children}]
    result = qc.analyze(raw)
    assert result["counts"]["total"] == 1
    direct = qc._classify_name(raw)
    if direct["tier"] == "none":
        assert result["rows"][0]["tier"] == "none"
        assert result["rows"][0]["sub_results"] == []


@pytest.mark.parametrize("raw", [
    "301 화학명(별칭, 표기)", "Poly(ethylene terephthalate)", "L-(+)-주석산",
])
def test_whole_name_exemption_is_checked_before_components(monkeypatch, raw):
    calls = []
    def classify(row):
        calls.append(row)
        assert row["name"] == raw and row["original_names"] == []
        return "low_risk", ["low_risk_identity"], "none"
    monkeypatch.setattr(qc.preassess_materials, "classify_row", classify)
    row = qc.analyze(raw)["rows"][0]
    assert row["tier"] == "none" and row["sub_results"] == []
    assert len(calls) == 1


@pytest.mark.parametrize("raw", ["Poly(ethylene terephthalate)", "L-(+)-주석산", "1,3-Butylene Glycol"])
def test_known_chemical_tiers_match_complete_names(raw):
    assert qc.analyze(raw)["rows"][0]["tier"] == qc._classify_name(raw)["tier"]


@pytest.mark.parametrize("tiers,expected", [
    (("certificate", "none", "none"), "certificate"),
    (("source_documents", "certificate", "none"), "certificate"),
    (("source_documents", "none", "certificate"), "certificate"),
    (("source_documents", "none", "none"), "source_documents"),
])
def test_strictest_whole_outer_or_child_tier_is_retained(monkeypatch, tiers, expected):
    by_name = dict(zip(["복합원료(성분)", "복합원료", "성분"], tiers))
    def classify(row):
        tier = by_name[row["name"]]
        return "low_risk" if tier == "none" else "needs_confirmation", [], tier
    monkeypatch.setattr(qc.preassess_materials, "classify_row", classify)
    assert qc.analyze("복합원료(성분)")["rows"][0]["tier"] == expected


def test_frontend_and_server_share_split_results_and_errors():
    inputs = ["복합조미료(정제수, 포크엑기스)", "소시지(염화나트륨, 베이컨)", "막걸리(정제수)",
        "소스(알코올)", "향료(알콜)", "가공식품(알코올 2%)", "향미증진제(L-글루타민산나트륨)",
        "복합조미료(정제수; 포크엑기스)", "혼합물(1,3-Butylene Glycol; 소스(알코올, 정제수))", "L-(+)-주석산",
        "복합원료(소듐벤조에이트, 알수없는원료xyz)", "간장(대두, 소맥), 간장(대두,소맥)",
        "1,3-Butylene Glycol, 1,3-Butanediol; 1,2-헥산다이올", "Poly(ethylene terephthalate)",
        "혼합제제(L-(+)-주석산, 정제수)", "식물성유지(팜유(말레이시아산) 100%)", "(소금)",
        "((소금))", "정제수（물,소금）", "혼합물 (소스(대두, 젤라틴); 정제염)", "혼합물(1,3-BG, 소금)",
        "소금, 소금", "소금, (소금)", "소금)대두(", "간장(대두]", "간장(대두", "()", " , ; \n",
        "소금" + " " * 299, ",".join(f"item-{i}" for i in range(201)), "😀" * 300]
    script = """
const fs = require('node:fs'), vm = require('node:vm');
const source = fs.readFileSync('app/static/preassess/app.js', 'utf8');
const parse = vm.runInNewContext(source.slice(source.indexOf('  function quickParts('),
  source.indexOf('  function quickMailText(')) + '; quickParts');
process.stdout.write(JSON.stringify(JSON.parse(fs.readFileSync(0, 'utf8')).map(parse)));
"""
    frontend = json.loads(subprocess.run(["node", "-e", script], input=json.dumps(inputs),
        text=True, capture_output=True, check=True, cwd=Path(__file__).resolve().parents[1]).stdout)
    for raw, js in zip(inputs, frontend):
        try:
            rows = qc.split_ingredients(raw)
        except ValueError as exc:
            assert js["error"] == str(exc), raw
        else:
            assert js["error"] == "" and js["rows"] == rows, raw
            assert js["parts"] == [row["input_name"] for row in rows]


def test_parenthesized_name_is_accepted_by_endpoint(client):
    response = client.post("/pe/quick-check", json=payload(ingredients="(소금)"))
    assert response.status_code == 200
    assert response.json()["result"]["rows"][0]["name"] == "소금"


def test_rotating_bearer_tokens_cannot_bypass_public_ip_budget(client, monkeypatch):
    monkeypatch.setenv("GLHAC_RATE_LIMIT_PER_MIN", "2")
    monkeypatch.setenv("GLHAC_PUBLIC_RATE_LIMIT_PER_MIN", "2")
    for index in range(3):
        token = m.auth.make_token(models.User(user_id=f"qc-{index}", username="test", role="applicant", org_id="test"))
        response = client.post("/pe/quick-check", json=payload(email=f"user{index}@example.com"),
            headers={"Authorization": "Bearer " + token, "X-Forwarded-For": f"203.0.113.{index + 1}"})
        assert response.status_code == (200 if index < 2 else 429)
    assert response.json()["code"] == "RATE_LIMITED"
    assert len(m._RL_WRITE_HITS) == 1 and next(iter(m._RL_WRITE_HITS)).startswith("public:ip:")


def test_ip_limit_trusts_nginx_appended_last_address(client):
    for index in range(11):
        response = client.post("/pe/quick-check", json=payload(email=f"user{index}@example.com"),
            headers={"X-Forwarded-For": f"198.51.100.{index}, 203.0.113.92"})
        assert response.status_code == (200 if index < 10 else 429)
    assert response.json()["detail"]["code"] == "EMAIL_RATE_LIMIT"


@pytest.mark.parametrize("domain", ["example.com", "gmail.com"])
def test_email_rate_budget_covers_case_plus_tags_and_gmail_dots(client, domain):
    addresses = (["Victim+1", "victim+2", "VICTIM", "victim+3", "victim", "Victim+4"] if domain == "example.com"
                 else ["Vic.tim+1", "v.ictim+2", "VICTIM", "vic.t.i.m+3", "victim", "V.i.c.t.i.m+4"])
    for index, local in enumerate(addresses):
        alias_domain = "GOOGLEMAIL.COM" if domain == "gmail.com" and index % 2 else domain.upper()
        response = client.post("/pe/quick-check", json=payload(email=f"{local}@{alias_domain}"),
            headers={"X-Forwarded-For": f"203.0.113.{index}"})
        assert response.status_code == (200 if index < 5 else 429)
    assert response.json()["detail"]["code"] == "EMAIL_RATE_LIMIT"
    assert qc.normalized_mail_recipient("First.Last+tag@Example.com") == "first.last@example.com"


@pytest.mark.parametrize("limited_by,maximum", [("domain", 20), ("global", 60)])
def test_mail_caps_keep_analysis_and_persist_rate_limited_status(client, monkeypatch, limited_by, maximum):
    now, sent = [10000.0], []
    monkeypatch.setattr(mail_features.time, "time", lambda: now[0])
    monkeypatch.setattr(pe.mail_delivery, "settings", lambda: ("smtp.invalid", "sender@example.com"))
    monkeypatch.setattr(pe.mail_delivery, "send", lambda *a, **kw: sent.append(a))
    def request(index):
        domain = ("gmail.com" if index % 2 else "GOOGLEMAIL.COM") if limited_by == "domain" else f"domain{index // 20}.example"
        return client.post("/pe/quick-check", json=payload(email=f"user{index}@{domain}", ingredients="소금"),
                           headers={"X-Forwarded-For": f"203.0.113.{index + 1}"})
    for index in range(maximum):
        response = request(index)
        assert response.status_code == 200 and response.json()["mail_status"] == "queued"
    assert len(sent) == maximum
    response = request(maximum)
    assert response.status_code == 200
    body = response.json()
    assert body["mail_status"] == "rate_limited" and body["result"]["counts"]["total"] == 1
    assert len(sent) == maximum
    with SessionLocal() as db:
        assert db.get(models.PreassessQuickCheck, body["id"]).mail_status == "rate_limited"
    status = client.get(f"/pe/quick-check/{body['id']}/mail-status", headers={"X-Quick-Check-Token": body["mail_token"]})
    assert status.json() == {"mail_status": "rate_limited"}
    now[0] += 3601
    assert request(maximum + 1).json()["mail_status"] == "queued"
    assert len(sent) == maximum + 1


@pytest.mark.parametrize("changes", [
    {"company": "x" + " " * 200}, {"product": "x" + " " * 200},
    {"category_other": "x" + " " * 200}, {"email": "a@example.com" + " " * 242},
    {"phone": "010-1234-5678" + " " * 8}, {"ingredients": "소금" + " " * 19999},
    {"ingredients": "소금" + " " * 299}, {"ingredients": "물," + " " * 300 + "소금"},
    {"unrecognized": "extra"},
])
def test_raw_padding_and_extra_fields_are_rejected_before_normalization(client, changes):
    response = client.post("/pe/quick-check", json=payload(**changes))
    assert response.status_code == 422
    assert response.json()["detail"]["code"] == "VALIDATION_ERROR"
    assert not mail_features._hits


@pytest.mark.parametrize("oversized", [
    {"company": "x" + " " * 65536}, {"extra": "x" * 65536}, {"extra": "한" * 22000},
])
def test_large_json_is_rejected_by_byte_count_before_validation(client, oversized):
    raw = json.dumps(payload(**oversized), ensure_ascii=False).encode()
    response = client.post("/pe/quick-check", content=raw, headers={"Content-Type": "application/json"})
    assert len(raw) > 65536 and response.status_code == 413
    assert response.json()["detail"] == {"code": "REQUEST_TOO_LARGE", "max_bytes": 65536}
    assert not mail_features._hits


def test_exact_64k_body_is_accepted(client):
    raw = json.dumps(payload()).encode()
    response = client.post("/pe/quick-check", content=raw + b" " * (65536 - len(raw)),
                           headers={"Content-Type": "application/json"})
    assert response.status_code == 200


@pytest.mark.parametrize("headers,expected_reads", [
    ([(b"content-length", b"65537")], 0), ([], 2),
    ([(b"content-length", b"1")], 2), ([(b"content-length", b"invalid")], 2),
])
def test_streaming_body_limit_rejects_before_downstream_parses(headers, expected_reads):
    seen, messages = {"reads": 0, "downstream": 0}, []
    chunks = [b" " * 32768, b" " * 32769, b"must not be read"]
    async def receive():
        seen["reads"] += 1
        return {"type": "http.request", "body": chunks.pop(0), "more_body": True}
    async def downstream(scope, receive, send):
        seen["downstream"] += 1
        pytest.fail("Oversized bytes reached JSON parsing")
    async def send(message):
        messages.append(message)
    async def run():
        await m._PublicBodyLimitMiddleware(downstream)({"type": "http", "method": "POST",
            "path": "/pe/quick-check", "headers": headers}, receive, send)
    anyio.run(run)
    assert seen == {"reads": expected_reads, "downstream": 0}
    assert messages[0]["status"] == 413
    assert json.loads(messages[1]["body"])["detail"]["code"] == "REQUEST_TOO_LARGE"
