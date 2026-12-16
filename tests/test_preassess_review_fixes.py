"""Review 1/2: restriction proposals agree across input, drafts, mail and reports."""
from datetime import datetime
from html import escape
import json
from pathlib import Path
import re
from types import SimpleNamespace

import fitz
import pytest

from app import main as m
from app import material_tiers, models, ontology_seed, preassess_quick_check as qc
from app import preassess_reviewer_mail, screening
from app.db import SessionLocal
from app.routers import preassess_edition as pe
from test_preassess_edition import actors
from test_preassess_material_accuracy import case, document
from test_preassess_quick_check import client, isolated_quick_check, payload


COMPOUND_RESTRICTED = [
    "소스(알코올)", "향료(알콜)", "가공식품(알코올 2%)",
    "혼합물(1,3-Butylene Glycol; 소스(알코올, 정제수))", "Sauce (Alcohol, Water)",
    "소스(알코올, 정제수)", "막걸리(정제수)", "복합조미료(정제수, 포크엑기스)",
    "소스(알코올, 알콜, 에탄올, 돈골)", "정제수(알코올)",
    "Novelmodifier (Alcohol)",
]
COMPOUND_SAFE = [
    "Benzyl (Alcohol)", "소스(정제수)", "향료(벤질알코올)",
    "혼합물(1,3-Butylene Glycol; 소스(정제수))", "Sauce (Water)",
]
KOREAN_RESTRICTED = [
    "돈피젤라틴", "돈피콜라겐", "돈피추출물", "삼겹살시즈닝", "레드와인", "화이트와인",
    "와인향", "맥주향", "소주향", "돈골", "돈골엑기스", "돈골농축액", "변성에탄올",
    "특수변성에탄올", "추출용알코올", "추출용에탄올", "음용알콜", "알코올2%",
    "돈피", "삼겹살", "와인", "맥주", "소주", "위스키", "브랜디", "막걸리", "청주",
    "위스키향", "브랜디향", "막걸리향", "특수 변성 에탄올", "특수변성알코올",
    "음용에탄올", "추출용알콜", "알콜2.5%", "알코올 2%", "추출용알코올2%",
]
KOREAN_SAFE = [
    "막걸리식초", "막걸리 식초", "청주식초", "청주 식초", "와인식초", "맥주식초", "주정식초",
    "무알코올", "무알코올 맥주", "에탄올아민", "트리에탄올아민", "벤질알코올", "세틸알코올",
    "돼지감자", "포크레인", "벤질 알코올2%",
]
HOMONYM_SAFE = [
    "Chicken ham", "Turkey ham", "Beef ham", "Bovine ham", "Duck ham", "Poultry ham", "Mutton ham", "Lamb ham",
    "닭햄", "맥주 건조효모", "beer dried yeast", "맥주효모", "beer yeast", "wine-vinegar", "beer-yeast",
    "wine vinegar", "beer-vinegar", "spirit-vinegars", "brewer's dried yeast", "brewers-dried-yeasts",
    "Benzil Alkohol", "Isopropil Alkohol", "Polivinil Alkohol", "Setil Alkohol", "Fenil Etil Alkohol",
    "Stearil Alkohol", "Setearil Alkohol", "Lauril Alkohol", "Miristil Alkohol", "Behenil Alkohol",
    "Oleil Alkohol", "Isostearil Alkohol", "Fenetil Alkohol", "Benzyl Alcohol", "벤질알코올",
]
HOMONYM_RESTRICTED = [
    "Ham", "Alkohol", "Chicken ham, pork", "Turkey ham, Ham", "Beef ham, lard",
    "맥주 건조효모, 맥주", "beer dried yeast, beer", "wine-vinegar, wine", "beer-yeast, beer",
    "Benzil Alkohol, Alkohol", "Isopropil Alkohol, Alcohol", "Polivinil Alkohol, Ethanol",
    "Setil Alkohol, pork", "Fenil Etil Alkohol, lard",
]
EXAMPLES = [
    pytest.param(raw, verdict, id=f"{issue}-{verdict}-{raw}")
    for issue, restricted, safe in (
        ("1", COMPOUND_RESTRICTED, COMPOUND_SAFE),
        ("2", KOREAN_RESTRICTED, KOREAN_SAFE),
        ("3", HOMONYM_RESTRICTED, HOMONYM_SAFE),
    ) for verdict, names in (("supplement", restricted), ("ready", safe)) for raw in names
]


def restrictions(raw):
    return material_tiers.preassessment_restrictions(None, SimpleNamespace(
        name=raw, note="", matched_uid=None, e_number=None))


@pytest.mark.parametrize("raw,expected", EXAMPLES)
def test_review_examples_agree_in_detector_draft_public_api_and_mail(case, client, raw, expected):
    assert bool(restrictions(raw)) == (expected == "supplement")
    names = [p["input_name"] for p in qc.split_ingredients(raw)]
    document(case, "review-materials.txt", names, text="Ingredients: " + raw, kind="material_list")
    draft = pe._build_draft(*case, pe._documents(case[0], case[1].case_id))
    assert draft["recommendation"] == expected
    response = client.post("/pe/quick-check", json=payload(ingredients=raw))
    assert response.status_code == 200, response.text
    result = response.json()["result"]
    assert result["recommendation"] == expected
    assert result["recommendation_key"] == draft["recommendation_key"] == "preassessment_" + expected
    for row in result["rows"]:
        uids = {r["uid"] for r in row["restrictions"]}
        assert len(uids) == len(row["restrictions"])
        assert row["preassessment_verdict"] == ("supplement" if uids else "ready")
        assert all({r["uid"] for r in child["restrictions"]} <= uids for child in row["sub_results"])
    with SessionLocal() as db:
        record = db.get(models.PreassessQuickCheck, response.json()["id"])
        assert record.result == result
        _, plain, markup = qc.render_mail(record, pe._dictionary()["ko"])
    tr = pe._dictionary()["ko"]
    for body in (plain, markup):
        assert tr["preassessment_" + expected] in body
        for row in result["rows"]:
            assert escape(row["input_name"]) in markup
            assert f'{row["input_name"]} | {tr["preassessment_" + row["preassessment_verdict"]]}' in plain


@pytest.mark.parametrize("raw", ["소스(알코올)", "혼합물(1,3-Butylene Glycol; 소스(알코올, 정제수))",
                                  "막걸리(정제수)", "소스(알코올, 알콜, 에탄올, 돈골)"])
def test_outer_and_child_restrictions_survive_a_whole_name_miss(monkeypatch, raw):
    original = material_tiers.preassessment_restrictions
    monkeypatch.setattr(material_tiers, "preassessment_restrictions",
        lambda db, material, **kw: [] if "(" in material.name else original(db, material, **kw))
    result = qc.analyze(raw)
    row, = result["rows"]
    assert result["recommendation"] == row["preassessment_verdict"] == "supplement"
    uids = [r["uid"] for r in row["restrictions"]]
    assert uids and len(uids) == len(set(uids))
    if "돈골" in raw:
        assert {"ing.pork", "ing.ethanol"} <= set(uids)


def test_pork_bone_alias_is_in_seed_and_shipped_ontology():
    data = json.loads((Path(__file__).parents[1] / "app/ontology_data.json").read_text())
    for catalogue in (ontology_seed.ONTOLOGY, data):
        pork = next(item for item in catalogue if item["ingredient_uid"] == "ing.pork")
        assert "돈골" in pork["aliases"]["ko"]
    assert "ing.pork" in dict(screening.scan_text("돈골농축액"))


@pytest.mark.parametrize("raw,uid", [("Chicken ham", "ing.chicken"), ("Beef ham", "ing.beef"),
                                    ("Poultry ham", "ing.chicken"), ("Ham", "ing.pork")])
def test_species_evidence_is_preserved_when_ham_is_disambiguated(raw, uid):
    assert uid in dict(screening.scan_text(raw))
    assert screening.screen_merged(raw)["matched_uid"] == uid


@pytest.mark.parametrize("raw", ["Benzil Alkohol", "Setil Alkohol", "Benzyl Alcohol"])
def test_direct_ontology_identity_is_not_erased_by_generic_alcohol_mask(monkeypatch, raw):
    pork = screening._by_uid("ing.pork")
    monkeypatch.setitem(screening._CACHE, "by_alias", {
        **screening._CACHE["by_alias"], screening._norm_key(raw): pork})
    assert screening.screen_merged(raw)["matched_uid"] == "ing.pork"
    assert "ing.pork" in {r["uid"] for r in restrictions(raw)}


@pytest.mark.parametrize("raw,uid,detected", [
    ("L a r d", "ing.lard", True), ("P.O.R.K", "ing.pork", True),
    ("A l c o h o l", "ing.ethanol", True), ("알코올2%", "ing.ethanol", True),
    ("Alkohol", "ing.ethanol_beverage", True),
    ("no L a r d", "ing.lard", False), ("P.O.R.K-free", "ing.pork", False),
    ("Benzyl Alcohol", "ing.ethanol", False), ("벤질알코올", "ing.ethanol", False),
    ("Benzil Alkohol", "ing.ethanol_beverage", False),
])
def test_document_risk_evidence_uses_the_same_normalization_and_masks(case, raw, uid, detected):
    assert screening.risk_evidence(raw, uid) == ([raw] if detected else [])
    doc = document(case, "source-body.txt", ["Water"], text="Ingredients: Water\n" + raw,
                   kind="material_list")
    draft = pe._build_draft(*case, [doc])
    assert draft["recommendation"] == ("supplement" if detected else "ready")
    matching = [r for r in draft["sections"]["materials"]["risk_keywords"]
                if r["uid"] == uid and r["disposition"] == "risk_keyword"]
    assert bool(matching) is detected
    if detected:
        assert raw in matching[0]["evidence"]


@pytest.mark.parametrize("disposition,expected", [("risk_keyword", "supplement"),
    ("not_reproduced", "ready"), ("negative_declaration", "ready"), ("evidence_unavailable", "ready")])
def test_only_reproduced_keyword_uid_can_restrict_without_text(case, monkeypatch, disposition, expected):
    original = pe.preassess_materials.project
    def project(sources):
        presentation = original(sources)
        presentation["risk_keywords"] = [{"uid": "ing.lard", "name": "Lard", "filename": "body.txt",
                                          "disposition": disposition, "evidence": []}]
        return presentation
    monkeypatch.setattr(pe.preassess_materials, "project", project)
    assert pe._build_draft(*case, [])["recommendation"] == expected


@pytest.mark.parametrize("lang", ["ko", "en", "id"])
@pytest.mark.parametrize("identity", ["uid", "e_number", "note", "safe"])
def test_reviewer_mail_includes_registered_restrictions_even_without_confirmation(case, lang, identity):
    db, c = case
    extra = {"matched_uid": "ing.pork"} if identity == "uid" else (
        {"e_number": "E9999"} if identity == "e_number" else {"note": "contains pork extract"}
        if identity == "note" else {})
    pork = db.get(models.IngredientOntology, "ing.pork")
    previous = pork.e_number
    if identity == "e_number":
        pork.e_number = "E9999"
        db.flush()
    db.add(models.Material(case_id=c.case_id, name="Water", source_known=True, screen_result="PASS", **extra))
    db.flush()
    try:
        draft = pe._build_draft(db, c, [])
        row, = draft["sections"]["materials"]["materials"]
        assert not row["needs_confirmation"]
        assert row["preassessment_verdict"] == ("ready" if identity == "safe" else "supplement")
        _, plain, markup = preassess_reviewer_mail.render(c.case_id, c.company_name, draft, lang,
                                                         at="2026-12-16T00:00:00Z")
        table = plain.split(pe._dictionary()[lang]["intake_mail_materials"] + "\n", 1)[1].split("\n\n", 1)[0]
        if identity == "safe":
            assert "Water |" not in table
        else:
            assert "Water | — | " + pe._dictionary()[lang]["preassessment_supplement"] in table
            row_html = next(r for r in re.findall(r"<tr[^>]*>.*?</tr>", markup, re.S) if ">Water</td>" in r)
            assert pe._dictionary()[lang]["preassessment_supplement"] in row_html
    finally:
        pork.e_number = previous
        db.flush()


@pytest.mark.parametrize("lang", ["ko", "en", "id"])
@pytest.mark.parametrize("raw,expected", [("젤라틴", "ready"), ("베이컨", "supplement")])
def test_reviewer_material_table_distinguishes_verdict_from_certificate_guidance(case, lang, raw, expected):
    document(case, "materials.txt", [raw], text="Ingredients: " + raw, kind="material_list")
    draft = pe._build_draft(*case, pe._documents(case[0], case[1].case_id))
    tr = pe._dictionary()[lang]
    _, plain, markup = preassess_reviewer_mail.render(case[1].case_id, "Review", draft, lang,
                                                     at="2026-12-16T00:00:00Z")
    assert raw + " | — | " + tr["preassessment_" + expected] in plain
    row_html = next(r for r in re.findall(r"<tr[^>]*>.*?</tr>", markup, re.S) if f">{raw}</td>" in r)
    assert tr["preassessment_" + expected] in row_html
    assert tr["material_evidence_certificate"] in row_html


@pytest.mark.parametrize("lang", ["ko", "en", "id"])
@pytest.mark.parametrize("raw,expected", [("L a r d", "supplement"), ("P.O.R.K", "supplement"),
                                          ("no L a r d", "ready"), ("P.O.R.K-free", "ready")])
def test_draft_pdf_explains_body_only_restrictions_with_filename_and_source(case, lang, raw, expected):
    doc = document(case, "body-evidence.txt", ["Water"], text="Ingredients: Water\n" + raw,
                   kind="material_list")
    draft = pe._build_draft(*case, [doc])
    assert draft["recommendation"] == expected
    rows = draft["sections"]["materials"]["confirmation_needed"]
    assert rows and all(row["preassessment_verdict"] == "ready" for row in rows)
    event = SimpleNamespace(payload=draft, row_hash="0123456789abcdef" * 4, event_id="review-draft",
                            created_at=datetime(2026, 12, 16), actor_id="test")
    raw_pdf, _ = pe.build_report_pdf(*case, lang, draft=event, draft_only=True)
    with fitz.open(stream=raw_pdf, filetype="pdf") as pdf:
        text = "".join("".join(page.get_text() for page in pdf).split())
    tr = pe._dictionary()[lang]
    assert "".join(tr["preassessment_" + expected].split()) in text
    if expected == "supplement":
        assert "".join(tr["risk_keywords"].split()) in text
        assert "body-evidence.txt" in text and "".join(raw.split()) in text
    else:
        assert "".join(tr["preassessment_supplement"].split()) not in text


@pytest.mark.parametrize("role", ["admin", "auditor"])
@pytest.mark.parametrize("raw,expected", [("젤라틴", "ready"), ("베이컨", "supplement"), ("소금", None)])
def test_recent_quick_checks_return_saved_proposals_and_keep_legacy_unknown(client, actors, role, raw, expected):
    result = qc.analyze(raw)
    if expected is None:
        result.pop("recommendation")
        result.pop("recommendation_key")
    with SessionLocal() as db:
        record = models.PreassessQuickCheck(company="review-list", email="c@example.com", phone="010-1234-5678",
            product="Product", category="food", ingredients_raw=raw, result=result, lang="ko", client_ip_hash="a" * 64)
        db.add(record); db.commit()
        record_id = record.id
    response = client.get("/pe/quick-checks", headers=actors[role]["headers"])
    assert response.status_code == 200
    row = next(r for r in response.json()["items"] if r["id"] == record_id)
    assert row["recommendation"] == expected
    assert row["recommendation_key"] == ("preassessment_" + expected if expected else None)
    assert row["counts"] == result["counts"]
