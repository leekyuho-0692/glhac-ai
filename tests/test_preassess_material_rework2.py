"""Task E: upload chronology and ethanol modifier regressions."""
from datetime import timedelta

import pytest

from app import main as _m, models, preassess_cases, screening
from app.db import SessionLocal
from app.routers import preassess_edition as pe
from test_preassess_edition import actors, client, submit
from test_preassess_material_rework import _material_case, _parsed_upload, classify
from test_preassess_workspace import detail


@pytest.mark.parametrize("approved", [False, True])
@pytest.mark.parametrize("problem,explicit", [
    (problem, True) for problem in ("rejected", "rework", "failed", "unreadable", "unsupported",
                                  "unrecognized", "identity_check", "CERT_EXPIRED", "CERT_NOT_VALID")
] + [(problem, False) for problem in ("rejected", "unreadable", "CERT_EXPIRED")])
def test_e1_source_problem_requires_strictly_later_replacement(client, actors, approved, problem, explicit):
    cid = _material_case(client, actors, ["Glycerin", "Butylene Glycol"])

    def current():
        return next(i for i in detail(client, actors, cid)["supplement_items"]
                    if i.get("evidence_type") == "source_documents")

    did1 = _parsed_upload(client, actors, cid, "coa_msds", "Glycerin_MSDS.pdf")
    with SessionLocal() as db:
        first = db.get(models.DocumentAsset, did1)
        first.review_status = "approved" if approved else None
        db.commit()
        uploaded_at = first.created_at
    assert submit(client, actors, cid).status_code == 200
    did2 = _parsed_upload(client, actors, cid, "supplier_declaration", "BG_Declaration.pdf",
                          current() if explicit else None)
    with SessionLocal() as db:
        second = db.get(models.DocumentAsset, did2)
        if problem in {"rejected", "rework"}:
            second.review_status = problem
        elif problem == "failed":
            second.fields = {"_parse_error": "test failure"}
        elif problem == "unreadable":
            second.fields = {"_ocr_error": "ERROR"}
        elif problem == "unsupported":
            second.filename = "BG_Declaration.hwp"
        elif problem == "unrecognized":
            second.doc_type = "other"
        elif problem == "identity_check":
            second.fields = {"_autofill": {"conflicts": [{"code": "NIB_ALREADY_USED", "status": "pending"}]}}
        else:
            second.doc_type = "halal_certificate"
            second.fields = {"cert_no": "HC-E-01", "issuer": "KMF", "expiry_date": "2000-01-01"}
            if problem == "CERT_NOT_VALID":
                second.fields = {**second.fields, "expiry_date": "2099-12-31", "_cert_not_valid": True}
        db.commit()
        if problem.startswith("CERT_"):
            assert (problem in {r["code"] for r in _m._problem_document_reasons(second)}) is (problem != "CERT_EXPIRED")
        elif problem not in {"rejected", "rework", "identity_check"}:
            assert pe._document_data(second, "ko")["status"] == problem

    # Same timestamps never supersede a problem, regardless of upload event order.
    for seconds, expected in [(1, "recheck"), (0, "recheck"), (-1, "confirmed" if approved else "submitted")]:
        with SessionLocal() as db:
            db.get(models.DocumentAsset, did2).created_at = uploaded_at + timedelta(seconds=seconds)
            db.commit()
        item = current()
        assert set(item["document_ids"]) == {did1, did2}
        assert item["status"] == ("submitted" if problem == "CERT_EXPIRED" else expected), (problem, approved, seconds, item["status"])


@pytest.mark.parametrize("explicit", [False, True])
def test_e1_equal_time_source_documents_keep_event_or_document_order(client, actors, explicit):
    cid = _material_case(client, actors, ["Glycerin", "Butylene Glycol"])
    source = next(i for i in detail(client, actors, cid)["supplement_items"]
                  if i.get("evidence_type") == "source_documents")
    did1 = _parsed_upload(client, actors, cid, "coa_msds", "first.pdf", source if explicit else None)
    did2 = _parsed_upload(client, actors, cid, "supplier_declaration", "second.pdf", source if explicit else None)
    with SessionLocal() as db:
        first, second = [db.get(models.DocumentAsset, did) for did in (did1, did2)]
        second.created_at = first.created_at
        first.review_status, second.review_status = "rejected", "approved"
        for event in db.query(models.WorkflowEvent).filter_by(case_id=cid, action="pe.supplement_upload"):
            event.created_at = first.created_at
        db.commit()
        c = db.get(models.CaseApplication, cid)
        draft = preassess_cases.latest(preassess_cases.event_groups(db, [cid])[cid], "pe.draft")
        # Supply reversed documents: explicit links must still follow the journal.
        docs = [second, first]
        for _ in range(2):
            item = next(i for i in preassess_cases.supplement_items(db, c, draft, None, docs, "ko")
                        if i.get("evidence_type") == "source_documents")
            assert item["document_ids"] == ([did1, did2] if explicit else [did2, did1])
            assert item["status"] == "recheck"


@pytest.mark.parametrize("name", [
    "Phenethyl Alcohol", "Benzyl Alcohol", "Isopropyl Alcohol", "Behenyl Alcohol", "Fatty Alcohol",
])
def test_e3_registered_non_ethanol_modifiers_use_general_screening(name):
    result = screening.screen_merged(name)
    assert result["matched_uid"] != "ing.ethanol", (name, result)
    assert classify(name)[2] == ("none" if result["result"] == "PASS" else "source_documents")


@pytest.mark.parametrize("name", [
    "발효에탄올", "식물성에탄올", "식물에탄올", "바이오에탄올", "합성에탄올", "곡물에탄올", "식용에탄올",
    "사탕수수에탄올", "주정에탄올", "발효 에탄올", "무수에탄올",
    "95% 알코올", "70% 알콜", "99.5% 알코올", "95 % 알코올", "95%알코올", "(70% 알콜)",
])
def test_e2_korean_ethanol_and_leading_concentration_require_certificate(name):
    assert classify(name)[2] == "certificate", (name, classify(name))


@pytest.mark.parametrize("name", [
    "Lanolin Alcohol", "Octyldodecyl Alcohol", "Batyl Alcohol", "Caprylic Alcohol",
    "Novelmodifier Alcohol", "Novelmodifier (Alcohol)", "지방알코올", "라놀린 알코올", "새수식어알콜",
    "공업용 알코올",
])
def test_e3_unregistered_alcohol_modifiers_require_certificate(name):
    # Review 2 policy: an unregistered modifier cannot mask generic alcohol.
    assert classify(name)[2] == "certificate"


@pytest.mark.parametrize("name", [
    "Ethyl Alcohol", "Denat Alcohol", "Denatured Alcohol", "SD Alcohol", "Grain Alcohol", "Absolute Alcohol",
    "Anhydrous Alcohol", "Fermented Alcohol", "95% Alcohol", "Alcohol Denat.", "에틸알코올", "변성알코올",
    "특수 변성알코올", "특수변성알코올", "특수변성알콜", "Ethyl-Alcohol", "SD-Alcohol",
    "무수알코올", "발효알코올", "곡물알코올", "식용알코올", "주정알코올",
    "Tallow Alcohol", "Lard Alcohol", "Wine Alcohol", "Animal Alcohol", "우지알코올", "돈지알콜", "동물 알코올",
    "Fatty Alcohol + Ethanol", "Lanolin Alcohol, Alcohol", "Fatty Alcohol + Wine", "지방알코올 + 에탄올",
])
def test_e3_ethanol_markers_and_independent_risks_still_require_certificate(name):
    assert classify(name)[2] == "certificate", (name, classify(name))


@pytest.mark.parametrize("name", ["페녹시에탄올", "부톡시에탄올", "아미노에탄올", "2-페녹시에탄올",
                                 "2-아미노에탄올", "Phenoxyethanol", "Butoxyethanol", "Ethanolamine"])
def test_e2_chemical_ethanol_derivatives_stay_non_ethanol(name):
    assert screening.screen_merged(name)["matched_uid"] != "ing.ethanol"
    assert classify(name)[2] in {"none", "source_documents"}
