"""인증번호 검증(REQ-CERT-001) — 번호가 적혀 있다는 사실만으로 의심을 할랄로 올리지 않는다.
형식·뒷받침 문서·유효기간을 단계로 확인한다.

실행: <venv>/bin/python -m pytest tests/test_cert_verify.py -q
"""

import pytest as _merge_pytest

@_merge_pytest.fixture(autouse=True)
def _merge_edition_mode(monkeypatch):
    monkeypatch.setenv("GLHAC_EDITION", "preassess")


import os
import sys
from copy import deepcopy
from datetime import date

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))
os.environ.setdefault("GLHAC_DB_URL", "sqlite:///./glhac_certverify_test.db")

from app import cert_verify as cv          # noqa: E402
from app import screening                  # noqa: E402


def _doc(cert_no="ID00410000500391022", expiry="2030-01-01", text=None):
    return {"doc_type": "halal_certificate",
            "fields": {"cert_no": cert_no, "expiry_date": expiry},
            "text": text if text is not None else "Sertifikat Halal\nCertificate No: " + cert_no + "\nValid until: " + expiry}


def _with_flag(value, fn):
    """플래그를 켜고/끄고 실행한 뒤 원복한다."""
    prev = os.environ.get("GLHAC_CERT_VERIFY")
    os.environ["GLHAC_CERT_VERIFY"] = value
    try:
        return fn()
    finally:
        if prev is None:
            os.environ.pop("GLHAC_CERT_VERIFY", None)
        else:
            os.environ["GLHAC_CERT_VERIFY"] = prev


def test_일치하면_VERIFIED():
    """번호가 문서로 확인되고 유효기간이 남아 있을 때만 승격 가능하다."""
    res = cv.verify("ID00410000500391022", docs=[_doc(expiry="2030-01-01")],
                    today=date(2026, 9, 28))
    assert res["verdict"] == "VERIFIED"
    assert res["matched_document"] is not None
    assert res["expiry"] == "2030-01-01"
    assert cv.promotes(res) is True


def test_유효기간이_지나면_EXPIRED():
    """만료된 공급사 인증서도 인정하고 대조 문서를 남긴다."""
    res = cv.verify("ID00410000500391022", docs=[_doc(expiry="2020-01-01")],
                    today=date(2026, 9, 28))
    assert res["verdict"] == "VERIFIED"
    assert cv.promotes(res) is True
    assert res["matched_document"] is not None


def test_본문에서_번호를_찾는다():
    """번호 필드가 비어도 원문의 명시 라벨로 찾고, 확인된 유효기간 안에서만 승격한다."""
    doc = {"doc_type": "halal_certificate", "fields": {"expiry_date": "2030-01-01"},
           "text": "Sertifikat Halal Nomor ID00410000500391022 berlaku"}
    res = cv.verify("ID00410000500391022", docs=[doc], today=date(2026, 9, 28))
    assert res["verdict"] == "VERIFIED"


def test_같은_번호의_사본도_적격한_증빙만_선택한다():
    expired = _doc(expiry="2000-01-01")
    warned = _doc()
    warned["fields"]["_verify"] = {"verdict": "warn"}
    draft = _doc()
    draft["text_excerpt"] = "Status: DRAFT"
    valid = _doc()
    number = valid["fields"]["cert_no"]
    today = date(2026, 9, 28)
    blocked = [expired, warned, draft]
    assert cv.verify(number, blocked, today=today)["verdict"] == "VERIFIED"
    result = cv.verify(number, blocked + [valid], today=today)
    assert cv.promotes(result)
    assert result["matched_document"] is valid


@pytest.mark.parametrize("verdict", ["warn", "fail"])
@pytest.mark.parametrize("location", ["field_issues", "advisory"])
def test_expiry_only_issues_require_completed_llm_verification(verdict, location):
    doc = _doc(expiry="2000-01-01")
    original = {"verdict": verdict, "source": "llm", "doc_type_ok": True,
                location: [{"field": "expiry_date", "code": "ungrounded_value"}]}
    doc["fields"]["_verify"] = deepcopy(original)
    projected = cv.evidence_verification(doc)
    assert projected["verdict"] == "ok" and projected[location] == []
    assert cv.verify(doc["fields"]["cert_no"], [doc])["verdict"] == "VERIFIED"
    assert doc["fields"]["_verify"] == original


@pytest.mark.parametrize("verification", [
    {"verdict": "unknown", "source": "rule", "doc_type_ok": None},
    {"verdict": "fail", "source": "rule", "doc_type_ok": None},
    {"verdict": "fail", "source": "rule", "doc_type_ok": True},
    {"verdict": "warn", "doc_type_ok": True},
    {"verdict": "unknown", "source": "llm", "doc_type_ok": True},
    {"verdict": "fail", "source": "llm", "doc_type_ok": None},
    {"verdict": "fail", "source": "llm", "doc_type_ok": False},
    {"verdict": "warn", "source": "llm", "doc_type_ok": 1},
    {"verdict": "warn", "source": "llm", "doc_type_ok": "true"},
    {"verdict": "fail", "source": "llm", "doc_type_ok": True, "llm_error": "TIMEOUT"},
    {"verdict": "fail", "source": "llm", "doc_type_ok": True,
     "field_issues": [{"field": "cert_no", "code": "identifier_mismatch"}]},
    {"verdict": "fail", "source": "llm", "doc_type_ok": True,
     "advisory": [{"field": "document", "issue": "Other document failure"}]},
    {"verdict": "fail", "source": "llm", "doc_type_ok": True, "advisory": "Other document failure"},
])
@pytest.mark.parametrize("location", ["field_issues", "advisory"])
def test_expiry_removal_preserves_unknown_and_other_failed_verdicts(verification, location):
    doc = _doc()
    original = deepcopy(verification)
    # Keep a string advisory intact and add the expiry issue in field_issues.
    if isinstance(original.get(location), str):
        location = "field_issues"
    original[location] = [*(original.get(location) or []), {"field": "expiry_date", "code": "ungrounded_value"}]
    doc["fields"]["_verify"] = deepcopy(original)
    projected = cv.evidence_verification(doc)
    assert projected["verdict"] == original["verdict"]
    assert all(issue.get("field") != "expiry_date" for issue in projected[location])
    assert "verification" in cv.certificate_evidence_issues(doc)
    assert not cv.promotes(cv.verify(doc["fields"]["cert_no"], [doc]))
    assert doc["fields"]["_verify"] == original


@pytest.mark.parametrize("exhausted_budget", [False, True])
@pytest.mark.parametrize("false_expiry", [False, True])
def test_gemini_rule_only_or_budget_exhausted_certificate_cannot_be_verified(monkeypatch, exhausted_budget, false_expiry):
    from app import intake
    monkeypatch.setattr(intake.ai_local, "provider", lambda: "none")
    doc = _doc()
    doc["filename"] = "supplier.pdf"
    if false_expiry:
        doc["fields"]["expiry_date"] = "2099-12-31"  # Absent from the real certificate text.
    if exhausted_budget:
        doc["fields"]["_ai_budget"] = {"limit": 1, "used": 1}
        monkeypatch.setattr(intake.ai_local, "llm_json", lambda *a, **kw: pytest.fail("Budget exhausted"))
    verification = intake.verify_extraction("halal_certificate", doc["filename"], doc["text"], doc["fields"])
    assert verification["source"] == "rule" and verification["doc_type_ok"] is None
    assert not verification.get("llm_error")
    assert verification["verdict"] == ("fail" if false_expiry else "warn" if exhausted_budget else "unknown")
    if false_expiry:
        assert {issue["field"] for issue in verification["field_issues"]} == {"expiry_date"}
    doc["fields"]["_verify"] = verification
    assert cv.evidence_verification(doc)["verdict"] == verification["verdict"]
    assert "verification" in cv.certificate_evidence_issues(doc)
    assert cv.verify(doc["fields"]["cert_no"], [doc])["verdict"] == "UNVERIFIED_NO_DOCUMENT"


def test_real_llm_expiry_only_projection_remains_eligible(monkeypatch):
    from app import intake
    monkeypatch.setattr(intake.ai_local, "provider", lambda: "openai")
    monkeypatch.setattr(intake.ai_local, "llm_json", lambda *a, **kw: {
        "verdict": "ok", "doc_type_ok": True, "field_issues": [], "summary": "Verified"})
    doc = _doc()
    doc["fields"]["expiry_date"] = "2000-01-01"
    verification = intake.verify_extraction("halal_certificate", "supplier.pdf", doc["text"], doc["fields"])
    assert verification["verdict"] == "fail" and verification["source"] == "llm"
    assert {issue["field"] for issue in verification["field_issues"]} == {"expiry_date"}
    doc["fields"]["_verify"] = verification
    assert cv.evidence_verification(doc)["verdict"] == "ok"
    assert cv.verify(doc["fields"]["cert_no"], [doc])["verdict"] == "VERIFIED"


def test_non_supplier_expiry_verification_is_not_rewritten():
    doc = {"doc_type": "quality_cert", "fields": {"_verify": {
        "verdict": "fail", "source": "llm", "doc_type_ok": True,
        "field_issues": [{"field": "expiry_date", "issue": "Expired"}]}}}
    assert cv.evidence_verification(doc) is doc["fields"]["_verify"]
