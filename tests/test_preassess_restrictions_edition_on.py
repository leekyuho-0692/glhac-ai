"""Pork/alcohol-only proposals; evidence tiers and staff decisions stay independent."""

import pytest as _merge_pytest

@_merge_pytest.fixture(autouse=True)
def _merge_edition_mode(monkeypatch):
    monkeypatch.setenv("GLHAC_EDITION", "preassess")

from types import SimpleNamespace
from datetime import datetime

import fitz
import pytest

from app import main as m
from app import material_tiers, models, preassess_cases, preassess_quick_check as qc
from app import preassess_reviewer_mail, screening
from app.db import SessionLocal
from app.routers import preassess_edition as pe
from test_preassess_edition import actors, create, documents, events, finalize_body, submit
from test_preassess_material_accuracy import case, document
from test_preassess_quick_check import client, isolated_quick_check, payload


PASS = ["젤라틴, 닭햄", "소고기", "알수없는원료xyz", "Blood", "Dog-derived material",
        "무알코올", "무알코올 맥주", "맥주효모", "와인식초", "포크레인", "돼지감자",
        "non-alcoholic beer", "alcohol-free wine", "beer yeast", "wine vinegar",
        "Benzyl Alcohol", "세틸알코올", "Triethanolamine", "no pork or lard"]
RESTRICT = ["베이컨", "포크엑기스", "소주", "에탄올", "삼겹살", "돈피", "라드",
            "돼지젤라틴", "알코올", "음용 알코올", "vodka", "babi", "tuak",
            "복합조미료(정제수, 포크엑기스)", "소스(소주, 정제수)",
            "무알코올 맥주, 베이컨", "와인식초, 소주", "not alcohol-free beer"]
CASES = [(raw, "ready") for raw in PASS] + [(raw, "supplement") for raw in RESTRICT]


@pytest.mark.parametrize("raw,expected", CASES)
def test_shared_restrictions_draft_and_quick_check_agree(case, raw, expected):
    db, c = case
    names = [p["input_name"] for p in qc.split_ingredients(raw)]
    document(case, "materials.txt", names, text="Ingredients: " + raw, kind="material_list")
    matches = material_tiers.preassessment_restrictions(db, SimpleNamespace(
        name=raw, note="", matched_uid=None, e_number=None))
    assert bool(matches) == (expected == "supplement")
    draft = pe._build_draft(db, c, pe._documents(db, c.case_id))
    assert draft["recommendation"] == draft["sections"]["materials"]["verdict"] == expected
    assert draft["recommendation_key"] == "preassessment_" + expected
    # Missing registration/process documents and main-assessment evidence remain visible.
    assert draft["sections"]["documents"]["review_required"]
    assert draft["sections"]["process"]["review_required"]
    if expected == "ready":
        assert not any(ground["blocking"] for ground in draft["grounds"])
    summary = preassess_cases.draft_summary(draft)
    assert summary["recommendation"] == expected and summary["recommendation_key"] == draft["recommendation_key"]
    assert any(row["code"] == "PREASSESSMENT_RESTRICTED" for row in preassess_cases.priority_rows(draft)) == (expected == "supplement")
    result = qc.analyze(raw)
    assert result["recommendation"] == expected
    assert result["recommendation_key"] == draft["recommendation_key"]
    assert all(row["preassessment_verdict"] in ("ready", "supplement") for row in result["rows"])


@pytest.mark.parametrize("raw,expected", CASES)
def test_public_api_uses_the_same_policy(client, raw, expected):
    response = client.post("/pe/quick-check", json=payload(ingredients=raw))
    assert response.status_code == 200, response.text
    result = response.json()["result"]
    assert result["recommendation"] == expected
    with SessionLocal() as db:
        assert db.get(models.PreassessQuickCheck, response.json()["id"]).result == result


@pytest.mark.parametrize("lang", ["ko", "en", "id"])
@pytest.mark.parametrize("raw,expected", [("젤라틴, 닭햄", "ready"), ("베이컨, 소주", "supplement")])
def test_mail_reports_explain_conclusion_separately_from_evidence(case, lang, raw, expected):
    db, c = case
    document(case, "materials.txt", raw.split(", "), text="Ingredients: " + raw, kind="material_list")
    draft = pe._build_draft(db, c, pe._documents(db, c.case_id))
    draft["intake_checks"] = {lang: pe._intake_check(db, c, lang)}
    tr = pe._dictionary()[lang]
    for body in preassess_reviewer_mail.render(c.case_id, c.company_name, draft, lang, at="2026-12-16T00:00:00Z"):
        assert tr["preassessment_" + expected] in body
    result = qc.analyze(raw)
    record = SimpleNamespace(**{k: v for k, v in payload(ingredients=raw, lang=lang).items() if k != "ingredients"},
                             id="1234abcd", created_at=datetime(2026, 12, 23), ingredients_raw=raw, result=result)
    _, text, markup = qc.render_mail(record, tr)
    for body in (text, markup):
        assert tr["preassessment_" + expected] in body
        assert tr["preassessment_evidence_hint"] in body
        assert tr["qc_tier_certificate"] in body
    assert result["counts"]["certificate"] == 2


@pytest.mark.parametrize("identity", ["uid", "e_number", "note"])
def test_registered_identity_and_notes_cannot_be_hidden_by_safe_names(case, identity):
    db, c = case
    extra = {"matched_uid": "ing.pork"} if identity == "uid" else (
        {"e_number": "E9999"} if identity == "e_number" else {"note": "contains pork extract"})
    if identity == "e_number":
        item = db.get(models.IngredientOntology, "ing.pork")
        previous = item.e_number
        item.e_number = "E9999"
        db.flush()
    material = models.Material(case_id=c.case_id, name="Water", source_known=True,
                               screen_result="PASS", **extra)
    db.add(material); db.flush()
    try:
        draft = pe._build_draft(db, c, [])
        assert draft["recommendation"] == "supplement"
    finally:
        if identity == "e_number":
            item.e_number = previous
            db.flush()


@pytest.mark.parametrize("raw,proposal,final", [("젤라틴", "ready", "reject"), ("베이컨", "supplement", "ready"),
                                                ("닭햄", "ready", "supplement")])
def test_admin_keeps_final_authority(client, actors, raw, proposal, final):
    cid = create(client, actors)
    documents(cid)
    with SessionLocal() as db:
        db.add(models.Material(case_id=cid, name=raw, source_known=False, screen_result="NEEDS_EVIDENCE"))
        db.commit()
    assert submit(client, actors, cid).status_code == 200
    assert events(cid, "pe.draft")[-1]["recommendation"] == proposal
    report = client.get(f"/pe/cases/{cid}/report.pdf", headers=actors["admin"]["headers"])
    assert report.status_code == 200
    with fitz.open(stream=report.content, filetype="pdf") as pdf:
        text = "".join("".join(page.get_text() for page in pdf).split())
    assert "".join(pe._dictionary()["ko"]["preassessment_" + proposal].split()) in text
    response = client.post(f"/pe/cases/{cid}/finalize", headers=actors["admin"]["headers"],
        json=finalize_body(final, note="Staff reviewed original evidence", doc_request_items=[{"doc_type": "material_list"}]))
    assert response.status_code == 200, response.text
    detail = client.get(f"/pe/cases/{cid}", headers=actors["applicant"]["headers"]).json()
    assert detail["status"] == final and detail["result"]["verdict"] == final


def test_nonrestricted_main_block_and_evidence_tiers_are_advisory(case):
    db, c = case
    db.add(models.Material(case_id=c.case_id, name="Blood", screen_result="BLOCK", screen_status="haram"))
    db.commit()
    draft = pe._build_draft(db, c, [])
    row = draft["sections"]["materials"]["materials"][0]
    assert draft["recommendation"] == row["preassessment_verdict"] == "ready"
    assert row["blocked"] and row["evidence_tier"] == "certificate"
    result = qc.analyze("소듐벤조에이트, 젤라틴, 알수없는원료xyz")
    assert result["recommendation"] == "ready"
    assert [row["tier"] for row in result["rows"]] == ["none", "certificate", "source_documents"]
    assert screening.screen_merged("Blood")["result"] == "BLOCK"
