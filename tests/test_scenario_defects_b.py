"""Scenario bundle B: deterministic API checks and browser-function regressions."""
from datetime import datetime, timedelta
from pathlib import Path
import re
import subprocess

import pytest
from fastapi.testclient import TestClient

from app import intake, main as m, models
from app.db import SessionLocal

ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    monkeypatch.setattr(m, "_AUTOPARSE", False)
    monkeypatch.setattr(m, "_DOC_VERIFY", False)
    monkeypatch.setattr(m, "autoparse_enqueue", lambda *a, **k: False)
    monkeypatch.setattr(m.ai_local, "provider", lambda *a, **k: "none")
    monkeypatch.setattr(intake, "_lookup_zip", lambda *a, **k: None)

    def forbidden(*args, **kwargs):
        pytest.fail("Scenario B must not call AI/OCR/LLM")

    monkeypatch.setattr(m.ai_local, "llm_text", forbidden)
    monkeypatch.setattr(m.ai_local, "llm_json", forbidden)
    monkeypatch.setattr(intake, "parse_file", forbidden)


@pytest.fixture
def http():
    with TestClient(m.app) as client:
        headers = {}
        for username, password in (("admin", "admin"), ("auditor1", "pw")):
            response = client.post("/auth/login", json={"username": username, "password": password})
            assert response.status_code == 200, response.text
            headers[username] = {"Authorization": "Bearer " + response.json()["token"]}
        yield client, headers


@pytest.fixture
def case_id(http):
    with SessionLocal() as db:
        case = models.CaseApplication(org_id="org_demo", company_name="Scenario B")
        db.add(case)
        db.commit()
        return case.case_id


def record_event(db, case_id, action, payload):
    case = db.get(models.CaseApplication, case_id)
    return m.sm.record_event(db, case, case.status, case.status, action, payload=payload)


def test_d03_legacy_review_sends_reason_and_no_native_prompt():
    source = (ROOT / "app/static/index.html").read_text()
    body = source.split("async function reviewDoc(docId,st){", 1)[1].split("async function bulkReclassify", 1)[0]
    assert re.search(r"JSON.stringify\(\{review_status:st,\s*reason\}", body)
    assert "await dialog(" in body and "st==='rejected'&&!reason" in body
    assert not re.search(r"\bprompt\s*\(", body)
    # All other review writers were checked: v4 uses the bundle A reason helper;
    # package-check only submits approved (there is no rejection path).
    audit = (ROOT / "app/static/v4/js/aud-docproc.js").read_text()
    assert "{ review_status: status, reason }" in audit
    package = (ROOT / "app/static/v4/js/package-check.js").read_text()
    assert "JSON.stringify({review_status:'approved'})" in package


@pytest.mark.parametrize("stored,contract,expected", [
    ("USD", "IDR", "USD"), ("idr", "KRW", "IDR"),
    (None, "IDR", "IDR"), ("", "USD", "USD"),
    (None, "", "KRW"), (None, None, "KRW"),
    ("  ", " idr ", "IDR"), (None, "  ", "KRW"),
])
def test_d04_currency_in_invoice_payment_and_board_apis(http, case_id, stored, contract, expected):
    client, headers = http
    with SessionLocal() as db:
        if contract is not None:
            db.add(models.Contract(case_id=case_id, currency=contract, status="confirmed"))
        inv = models.Invoice(case_id=case_id, currency=stored, total=110, amount=100, ppn=10,
                             status="waiting_payment")
        db.add(inv)
        db.flush()
        payment = models.Payment(case_id=case_id, invoice_id=inv.invoice_id, amount=110, currency="KRW")
        db.add(payment)
        db.flush()
        # Bypass SQLAlchemy's insertion default to emulate a pre-currency legacy row.
        payment.currency = stored
        iid = inv.invoice_id
        db.commit()
    for path, item_key in ((f"/cases/{case_id}/invoices", None),
                           (f"/cases/{case_id}/payments", None), ("/admin/payments", "items")):
        response = client.get(path, headers=headers["admin"])
        assert response.status_code == 200, response.text
        items = response.json()[item_key] if item_key else response.json()
        row = next(x for x in items if x["invoice_id"] == iid)
        assert row["currency"] == expected
    if contract is not None:
        board = client.get("/admin/billing/board", headers=headers["admin"])
        assert board.status_code == 200, board.text
        row = next(x for x in board.json()["items"] if x["case_id"] == case_id)
        assert row["rounds"][0]["currency"] == expected


def test_d04_new_invoice_uses_contract_currency(http, case_id):
    client, headers = http
    with SessionLocal() as db:
        db.add(models.Contract(case_id=case_id, currency="USD", status="confirmed"))
        db.commit()
    response = client.post(f"/cases/{case_id}/invoices", headers=headers["admin"],
                           json={"service_type": "pre_audit", "amount": 100})
    assert response.status_code == 200, response.text
    assert response.json()["currency"] == "USD"


def test_d04_issue_currency_matches_latest_contract(http, case_id):
    client, headers = http
    with SessionLocal() as db:
        for year, currency in ((2025, "KRW"), (2026, "IDR")):
            db.add(models.Contract(case_id=case_id, currency=currency, created_at=datetime(year, 1, 1)))
        db.commit()
    response = client.get(f"/cases/{case_id}/contract", headers=headers["admin"])
    assert response.status_code == 200, response.text
    assert response.json()["currency"] == "IDR"


def test_d04_mixed_currencies_are_separate_in_settlement_and_reports(http, case_id):
    client, headers = http
    with SessionLocal() as db:
        case = db.get(models.CaseApplication, case_id)
        case.org_id = "scenario_b_currency"
        db.add(models.Org(org_id=case.org_id, name="Currency test"))
        for currency, amount in (("KRW", 1000), ("IDR", 2000)):
            inv = models.Invoice(case_id=case_id, currency=currency, total=amount, status="paid")
            db.add(inv)
            db.flush()
            db.add(models.Payment(invoice_id=inv.invoice_id, case_id=case_id, amount=amount,
                                  currency=currency, status="confirmed"))
        db.commit()
    response = client.get("/admin/settlement?org_id=scenario_b_currency", headers=headers["admin"])
    assert response.status_code == 200, response.text
    rows = {x["currency"]: x for x in response.json()["by_currency"]}
    assert {k: v["net_settled"] for k, v in rows.items()} == {"KRW": 1000, "IDR": 2000}
    response = client.get("/admin/payments/report?group=org", headers=headers["admin"])
    assert response.status_code == 200, response.text
    assert {(x["currency"], x["paid"]) for x in response.json()["rows"]
            if x["key"] == "scenario_b_currency"} == {("KRW", 1000), ("IDR", 2000)}
    response = client.get("/admin/orgs/scenario_b_currency/overview", headers=headers["admin"])
    assert response.status_code == 200, response.text
    assert {x["currency"]: x["revenue_paid"] for x in response.json()["by_currency"]} == {"KRW": 1000, "IDR": 2000}


def test_d04_no_hardcoded_idr_money_in_any_v4_javascript():
    # No intentional IDR exceptions: the server record supplies the currency.
    for file in (ROOT / "app/static/v4").rglob("*"):
        if file.suffix in (".js", ".html") and "vendor" not in file.parts:
            assert not re.search(r"_money\([^;\n]*,\s*['\"]IDR['\"]\s*\)", file.read_text()), file


@pytest.mark.parametrize("decision,expected", [(None, None), ("pass", "pass"), ("fail", "fail"), ("reject", "fail")])
def test_d05_history_exposes_event_kind_and_latest_real_decision(http, case_id, decision, expected):
    client, headers = http
    events = []
    if decision:
        events.append(("mock_audit.decision", {"result": decision, "reason": "actual decision"}))
    events += [("mock_audit.request", {}), ("mock_audit.ai_report", {}),
               ("mock_audit.evidence", {"result": "pass"})]
    with SessionLocal() as db:
        for n, (action, payload) in enumerate(events):
            event = record_event(db, case_id, action, payload)
            event.created_at = datetime(2026, 1, 1) + timedelta(seconds=n)
            db.flush()
        db.commit()
    response = client.get(f"/cases/{case_id}/mock-audit", headers=headers["admin"])
    assert response.status_code == 200, response.text
    data = response.json()
    assert all(x["normalized_result"] is None for x in data["decisions"][:3])
    assert [x["event_kind"] for x in data["decisions"][:3]] == ["evidence", "ai_report", "request"]
    assert [x["result"] for x in data["decisions"][:3]] == ["pass", None, None]
    assert {x["action"] for x in data["decisions"]} == {action for action, _ in events}
    assert (data["latest_decision"]["normalized_result"] if data["latest_decision"] else None) == expected
    assert (data["latest_decision"]["result"] if data["latest_decision"] else None) == decision


def test_d06_education_consent_readable_by_auditor(http, case_id):
    client, headers = http
    with SessionLocal() as db:
        record_event(db, case_id, "education.consent", {"name": "Applicant"})
        db.commit()
    response = client.get(f"/cases/{case_id}/education-docs", headers=headers["auditor1"])
    assert response.status_code == 200, response.text
    assert response.json()["consented"] is True


@pytest.mark.parametrize("note", [
    "증거 섹션이 모두 적합하게 준비되었습니다.", "모든 증빙 준비 완료.", "증빙이 충분합니다.",
    "All evidence is compliant and fully prepared.", "Semua bukti sudah siap dan memadai.",
])
@pytest.mark.parametrize("evaluated,submitted", [(False, False), (True, False), (False, True)])
def test_d07_affirmative_note_rejected_and_saved(http, case_id, monkeypatch, note, evaluated, submitted):
    client, headers = http
    with SessionLocal() as db:
        for section, _ in m.MOCK_EVIDENCE_SECTIONS:
            if evaluated:
                record_event(db, case_id, "mock_audit.evidence", {"section": section, "verdict": "comply"})
            if submitted:
                db.add(models.DocumentAsset(case_id=case_id, filename=section + ".png",
                                            doc_type="mock_evidence_" + section))
        db.commit()
    prompts = []

    def llm(system, prompt, **kwargs):
        prompts.append(prompt)
        return note

    monkeypatch.setattr(m.ai_local, "llm_text", llm)
    response = client.post(f"/cases/{case_id}/mock-audit/ai-report/run", headers=headers["admin"])
    assert response.status_code == 200, response.text
    report = response.json()["report"]
    count = len(m.MOCK_EVIDENCE_SECTIONS)
    assert report["unassessed"] == (0 if evaluated else count)
    assert len(report["evidence_missing"]) == (0 if submitted else count)
    assert report["verdict_overall"] == "미판정"
    assert "미평가 %d" % report["unassessed"] in prompts[0]
    assert "미제출 %d" % len(report["evidence_missing"]) in prompts[0]
    assert report["note_rejected_reason"] == "incomplete_state"
    assert report["llm_note_raw"] == note
    assert report["llm_note"] != note and "심사원 확인 필요" in report["llm_note"]
    detail = client.get(f"/cases/{case_id}/mock-audit/detail", headers=headers["admin"]).json()
    assert detail["ai_report"]["llm_note"] == report["llm_note"]
    assert detail["ai_report"]["note_rejected_reason"] == report["note_rejected_reason"]


@pytest.mark.parametrize("complete", [False, True])
def test_d07_consistent_notes_preserved_only_when_complete(http, case_id, monkeypatch, complete):
    client, headers = http
    if complete:
        with SessionLocal() as db:
            for section, _ in m.MOCK_EVIDENCE_SECTIONS:
                record_event(db, case_id, "mock_audit.evidence", {"section": section, "verdict": "comply"})
                db.add(models.DocumentAsset(case_id=case_id, filename=section + ".png",
                                            doc_type="mock_evidence_" + section))
            for element in m._ensure_hpas(db, case_id, persist=True).values():
                element.status = "ok"
            record_event(db, case_id, "mock_audit.manual", {"decision": "approve"})
            db.commit()
    note = "모든 증빙 섹션이 적합합니다." if complete else "증빙 섹션은 미평가 상태이며 심사원 확인이 필요합니다."
    monkeypatch.setattr(m.ai_local, "llm_text", lambda *a, **k: note)
    response = client.post(f"/cases/{case_id}/mock-audit/ai-report/run", headers=headers["admin"])
    assert response.status_code == 200, response.text
    report = response.json()["report"]
    assert (report["llm_note"] == note) is complete
    assert report["note_rejected_reason"] == (None if complete else "incomplete_state")
    assert report["llm_note_raw"] == note


@pytest.mark.parametrize("delimiter", [" | ", "\t", "  ", ","])
@pytest.mark.parametrize("source", ["llm", "structural"])
def test_d02_scenario_table_confirms_only_three_materials_and_keeps_suspects(monkeypatch, delimiter, source):
    rows = [["원재료명", "공급사", "원산지", "구분"],
            ["쌀가루", "가이드원료(주)", "대한민국", "식물성"],
            ["정제수", "주식회사 가이드수", "대한민국", "무기물"],
            ["소금", "가이드소금 Inc", "대한민국", "광물성"]]
    text = "\n".join(delimiter.join(row) for row in rows)
    candidates = list(dict.fromkeys(v for row in rows for v in row))
    monkeypatch.setattr(intake, "_material_autofill_allowed", lambda *a: True)
    result = intake.aggregate_fields([{"doc_type": "material_list", "text_full": text,
                                      "field_sources": {"material_names": source},
                                      "fields": {"material_names": candidates,
                                                 "_rule_omissions": {"material_names": ["합성", "대한민국"]}}}])
    # 운영 기준: 구조 목록만 즉시 확정. LLM 목록은 기존 원문/위험 검산을 통과해야 한다.
    assert result["materials"] == (["쌀가루", "정제수", "소금"] if source == "structural" else [])
    pending = {x["value"]: x for x in result["pending"]}
    assert set(candidates + ["합성"]) <= set(result["materials"]) | pending.keys()
    assert pending["대한민국"]["suspect"] == "country"
    assert pending["가이드원료(주)"]["suspect"] == "company"
    assert pending["식물성"]["suspect"] == "category"
    assert pending["원재료명"]["suspect"] == "header"
    assert not result.get("excluded")


@pytest.mark.parametrize("delimiter", ["|", "\t", "  ", ","])
def test_d02_name_column_can_move_and_unmarked_supplier_is_flagged(delimiter, monkeypatch):
    monkeypatch.setattr(intake, "_material_autofill_allowed", lambda *a: True)
    source = "공급사|원산지|원재료명|구분\nAcme Foods|Indonesia|Water|천연\nOther supplier|Korea|소금|광물성".replace("|", delimiter)
    result = intake.aggregate_fields([{"doc_type": "material_list", "text": source, "fields": {
        "material_names": ["Acme Foods", "Other supplier", "Water", "소금"]}}])
    pending = {x["value"]: x for x in result["pending"]}
    assert {"Water", "소금"} <= pending.keys()
    assert not pending["Water"].get("suspect") and not pending["소금"].get("suspect")
    assert {x["value"] for x in result["pending"] if x.get("suspect") == "non_name_column"} >= {"Acme Foods", "Other supplier"}


def test_d02_pending_api_preserves_saved_extractions_with_suspect_metadata(http, case_id):
    client, headers = http
    text = ("원재료명|공급사|원산지|구분\n쌀가루|가이드원료(주)|대한민국|식물성\n"
            "정제수|가이드원료(주)|대한민국|무기물\n소금|가이드원료(주)|대한민국|광물성")
    with SessionLocal() as db:
        db.add(models.DocumentAsset(case_id=case_id, filename="materials_list.txt", doc_type="material_list",
                                    text_full=text, fields={"material_names": [
                                        "쌀가루", "정제수", "소금", "식물성", "무기물", "광물성", "대한민국", "가이드원료(주)"]}))
        db.commit()
    response = client.get(f"/cases/{case_id}/pending-extractions", headers=headers["admin"])
    assert response.status_code == 200, response.text
    pending = {x["value"]: x for x in response.json()["items"]}
    assert {"쌀가루", "정제수", "소금", "식물성", "무기물", "광물성", "대한민국", "가이드원료(주)"} <= pending.keys()
    assert all(pending[value].get("suspect") for value in ("가이드원료(주)", "대한민국", "식물성"))


def test_d02_oversized_csv_cell_falls_back_to_pending(monkeypatch):
    text = '원재료명,공급사,원산지,구분\nWater,"' + 'x' * 140000 + '",Korea,천연'
    monkeypatch.setattr(intake, "_material_autofill_allowed", lambda *a: False)
    result = intake.aggregate_fields([{"doc_type": "material_list", "text": text,
                                      "fields": {"material_names": ["Water", "Korea", "천연"]}}])
    assert {x["value"] for x in result["pending"]} == {"Water", "Korea", "천연"}
    assert {x["value"] for x in result["pending"] if x.get("suspect")} == {"Korea", "천연"}


@pytest.mark.parametrize("source", ["llm", "structural"])
def test_d02_suspect_flags_keep_flat_candidates_and_omissions(monkeypatch, source):
    keep = ["쌀가루", "정제수", "소금", "Water", "Mineral Water", "천연소금", "식물성오일"]
    remove = ["식물성", "동물성", "무기물", "광물성", "합성", "천연", "대한민국", "South Korea", "Indonesia",
              "㈜가이드", "주식회사 가이드", "PT. Guide", "P.T. Guide",
              "C.V. Guide", "Guide Co.,Ltd", "Guide Inc.", "원산지", "공급사", "원재료명"]
    ambiguous = ["가이드원료(주)", "PT Guide", "CV Guide"]
    monkeypatch.setattr(intake, "_material_autofill_allowed", lambda *a: False)
    result = intake.aggregate_fields([{"doc_type": "material_list", "fields": {
        # 열 문맥 없는 후행 (주)는 법인명/주원료 각주가 모호하므로 사람이 확인한다.
        "material_names": keep + remove + ambiguous, "_sources": {"material_names": source},
        "_rule_omissions": {"material_names": remove + ambiguous}}}])
    assert set(result["materials"] + [x["value"] for x in result["pending"]]) == set(keep + remove + ambiguous)
    assert set(ambiguous).issubset(x["value"] for x in result["pending"])
    assert {x["value"] for x in result["pending"] if x.get("suspect")} == set(remove + ambiguous)


@pytest.mark.parametrize("defect", ["D03", "D04", "D05", "D06", "D14"])
def test_browser_regressions(defect):
    result = subprocess.run(["node", "--test", "--test-name-pattern=" + defect,
                             str(ROOT / "tests/scenario_defects_b.test.cjs")],
                            capture_output=True, text=True, timeout=40)
    assert result.returncode == 0, result.stdout + result.stderr
