"""Process-hygiene alcohol is advisory; product alcohol and pork still block."""
from copy import deepcopy
from datetime import datetime
from html import escape
from types import SimpleNamespace

import fitz
import pytest
from fastapi.testclient import TestClient

from app import main as _m, material_tiers, models, preassess_cases, preassess_materials as pm, state_machine as sm
from app import preassess_reviewer_mail as reports, preassess_sds, screening
from app.routers import preassess_edition as pe
from test_preassess_material_accuracy import case, document


SDS_TITLES = (
    "Identification", "Hazards identification", "Composition", "First-aid measures",
    "Fire-fighting measures", "Accidental release measures", "Handling and storage",
    "Exposure controls / personal protection", "Physical and chemical properties",
    "Stability and reactivity", "Toxicological information", "Ecological information",
    "Disposal considerations", "Transport information", "Regulatory information", "Other information",
)


def sds(use, ingredients, *, product="Surface Cleaner", titles=SDS_TITLES):
    bodies = {1: f"Product name: {product}\nRecommended use: {use}\n", 3: f"{ingredients}\n"}
    return "Safety Data Sheet\n" + "".join(
        f"{number}. {title}\n{bodies.get(number, '')}" for number, title in enumerate(titles, 1))


def draft_for(case):
    db, application = case
    return pe._build_draft(db, application, pe._documents(db, application.case_id))


def restricted_ground(draft):
    return next(g for g in draft["grounds"] if g["code"] in {
        "PREASSESSMENT_RESTRICTED", "PREASSESSMENT_PASSED"})


@pytest.mark.parametrize("processing_aid", [False, True])
def test_split_preserves_pork_unknowns_and_source_records(processing_aid):
    restrictions = [
        {"uid": "ing.ethanol", "category": "alcohol"},
        {"uid": "ing.wine", "category": "alcohol"},
        {"uid": "ing.ethanol", "category": None},
        {"uid": "ing.pork", "category": "meat"},
        {"uid": "ing.lard", "category": "alcohol"},
        {"uid": "ing.pork_extract", "category": "alcohol"},
        {"uid": "unrecognized", "category": None},
    ]
    original = deepcopy(restrictions)
    blocking, review = material_tiers.split_processing_aid_alcohol(restrictions, processing_aid)
    assert blocking == restrictions
    assert review == []
    assert restrictions == original
    assert all(any(item is source for source in restrictions) for item in blocking + review)
    assert material_tiers.split_processing_aid_alcohol([], processing_aid) == ([], [])


@pytest.mark.parametrize("use,name,group,verdict", [
    ("disinfectant", "에틸 알코올", "processing_aid", "supplement"),
    ("cleaning", "Ethanol", "processing_aid", "supplement"),
    ("equipment disinfection", "에틸 알코올", "processing_aid", "ready"),
    ("equipment cleaning", "Ethanol", "processing_aid", "ready"),
    ("disinfectant", "Lard", "processing_aid", "supplement"),
    ("disinfectant", "Pork", "processing_aid", "supplement"),
    ("food ingredient", "주정", "product", "supplement"),
    ("food additive", "에탄올", "product", "supplement"),
    ("flavour solvent", "Ethanol", "product", "supplement"),
    ("손소독제", "에틸 알코올", "product", "supplement"),
    ("hand sanitizer", "Ethanol", "product", "supplement"),
    ("shampoo", "Ethanol", "product", "supplement"),
])
def test_material_rows_use_existing_usage_classification(case, use, name, group, verdict):
    source = document(case, "source_SDS.pdf", [name], text=sds(use, name))
    original = deepcopy(source.fields)
    draft = draft_for(case)
    row, = draft["sections"]["materials"]["confirmation_needed"]
    assert row["group"] == group
    assert row["preassessment_verdict"] == draft["recommendation"] == verdict
    assert len(row["restrictions"]) == (verdict == "supplement")
    assert len(row["review_restrictions"]) == (verdict == "ready")
    assert bool(restricted_ground(draft)["restrictions"]) == (verdict == "supplement")
    reviews = [g for g in draft["grounds"] if g["code"] == "PROCESSING_AID_ALCOHOL_REVIEW"]
    assert len(reviews) == (verdict == "ready")
    for review in reviews:
        assert review["blocking"] is False and review["priority"] == "high"
        assert review in preassess_cases.priority_rows(draft)
        for lang in ("ko", "en", "id"):
            assert review["text_by_lang"][lang] == pe._dictionary()[lang]["processing_aid_alcohol_review"]
    if verdict == "ready":
        assert not any(g["blocking"] for g in draft["grounds"])
    assert source.fields == original


def test_alcohol_review_does_not_hide_pork_in_the_same_sds(case):
    document(case, "시설소독제_SDS.pdf", ["Ethanol", "Lard"], text=sds("disinfectant", "Ethanol\nLard"))
    draft = draft_for(case)
    rows = {r["name"]: r for r in draft["sections"]["materials"]["confirmation_needed"]}
    assert rows["Ethanol"]["restrictions"]
    assert rows["Ethanol"]["review_restrictions"] == []
    assert [r["uid"] for r in rows["Lard"]["restrictions"]] == ["ing.lard"]
    assert rows["Lard"]["review_restrictions"] == []
    assert draft["recommendation"] == "supplement"
    assert {r["uid"] for r in restricted_ground(draft)["restrictions"]} == {"ing.lard", "ing.ethanol"}
    assert not alcohol_reviews(draft)


def test_product_use_wins_when_the_same_material_has_multiple_uses(case):
    document(case, "시설소독제_SDS.pdf", ["Ethanol"], text=sds("disinfectant", "Ethanol"))
    document(case, "product_SDS.pdf", ["Ethanol"], text=sds("food ingredient", "Ethanol"))
    draft = draft_for(case)
    row, = draft["sections"]["materials"]["confirmation_needed"]
    assert row["groups"] == ["product", "processing_aid"]
    assert row["group"] == "product" and row["review_restrictions"] == []
    assert row["restrictions"] and draft["recommendation"] == "supplement"


def test_personal_care_sds_cannot_inherit_a_facility_filename(case):
    document(case, "시설소독제_SDS.pdf", ["Ethanol"], text=sds("손소독제", "Ethanol"))
    draft = draft_for(case)
    row, = draft["sections"]["materials"]["confirmation_needed"]
    assert row["group"] == "product" and row["review_restrictions"] == []
    assert draft["recommendation"] == "supplement"
    assert not any(g["code"] == "PROCESSING_AID_ALCOHOL_REVIEW" for g in draft["grounds"])


@pytest.mark.parametrize("use,ingredient,verdict", [
    ("disinfectant", "Ethanol", "supplement"),
    ("equipment disinfection", "Ethanol", "ready"),
    ("food ingredient", "Ethanol", "supplement"),
    ("hand sanitizer", "Ethanol", "supplement"),
    ("disinfectant", "Lard", "supplement"),
])
def test_keyword_only_evidence_uses_its_source_document(case, use, ingredient, verdict):
    source = document(case, "source_SDS.pdf", text=sds(use, ingredient))
    draft = draft_for(case)
    section = draft["sections"]["materials"]
    assert section["materials"] == section["confirmation_needed"] == []
    finding, = [f for f in section["risk_keywords"] if f["disposition"] == "risk_keyword"]
    assert finding["document_id"] == source.document_id
    assert draft["recommendation"] == verdict
    assert bool(finding["restrictions"]) == (verdict == "supplement")
    assert bool(finding["review_restrictions"]) == (verdict == "ready")
    if verdict == "ready":
        review, = [g for g in draft["grounds"] if g["code"] == "PROCESSING_AID_ALCOHOL_REVIEW"]
        assert review["blocking"] is False and review["priority"] == "high"
        assert review["document_id"] == source.document_id
        assert review["evidence"] == finding["evidence"]


@pytest.mark.parametrize("source_kind", ["ordinary", "missing", "mixed_sds"])
def test_keyword_usage_without_unambiguous_process_source_still_blocks(case, monkeypatch, source_kind):
    if source_kind == "mixed_sds":
        text = sds("disinfectant", "Ethanol") + sds("food ingredient", "Ethanol")
    elif source_kind == "missing":
        text = sds("disinfectant", "Ethanol")
    else:
        text = "Product specification\nIngredients: Ethanol"
    document(case, "source.pdf", text=text)
    if source_kind == "missing":
        original_project = pm.project

        def missing_document(sources):
            result = original_project(sources)
            for finding in result["risk_keywords"]:
                finding["document_id"] = "missing-document"
            return result

        monkeypatch.setattr(pm, "project", missing_document)
    draft = draft_for(case)
    assert draft["recommendation"] == "supplement"
    assert restricted_ground(draft)["restrictions"]
    assert not any(g["code"] == "PROCESSING_AID_ALCOHOL_REVIEW" for g in draft["grounds"])


@pytest.mark.parametrize("mat_type", ["sanitizer", "cleaning", "processing_aid", "raw", "additive"])
@pytest.mark.parametrize("name,uid", [("Ethanol", "ing.ethanol"), ("Lard", "ing.lard")])
def test_pathway_keeps_original_blockers_regardless_of_self_declared_type(case, mat_type, name, uid):
    db, application = case
    material = models.Material(case_id=application.case_id, name=name, mat_type=mat_type,
        matched_uid=uid, screen_result="BLOCK", screen_status="haram", screen_severity="high")
    db.add(material)
    db.commit()
    result = sm.assess_pathway(db, application)
    assert "preassessment_blockers" not in result and "preassessment_reviews" not in result
    assert result["suggested_pathway"] == "reguler" and result["risk_category"] == "high"
    assert result["blockers"]


def test_pathway_preserves_pork_in_an_alcohol_processing_aid(case):
    db, application = case
    material = models.Material(case_id=application.case_id, name="Ethanol", mat_type="sanitizer",
        matched_uid="ing.ethanol", note="Contains lard", screen_result="BLOCK", screen_status="haram")
    db.add(material)
    db.commit()
    result = sm.assess_pathway(db, application)
    assert result["blockers"] and result["risk_category"] == "high"
    assert "preassessment_reviews" not in result


def alcohol_reviews(draft):
    return [g for g in draft["grounds"] if g["code"] == "PROCESSING_AID_ALCOHOL_REVIEW"]


def assert_blocked(draft):
    assert draft["recommendation"] == "supplement"
    assert restricted_ground(draft)["restrictions"]
    assert not alcohol_reviews(draft)
    section = draft["sections"]["materials"]
    for row in [*section["materials"], *section["confirmation_needed"], *section["risk_keywords"]]:
        assert not row.get("review_restrictions")


@pytest.mark.parametrize("restriction", [
    {"uid": None, "category": "alcohol"}, {"uid": "", "category": "alcohol"},
    {"category": "alcohol"}, {"uid": "unrecognized", "category": "alcohol"},
    {"uid": "   ", "category": "alcohol"}, {"uid": "ing.water", "category": "alcohol"},
])
def test_review_3_unverified_identity_stays_blocking(case, restriction):
    index = material_tiers.build_ontology_index(case[0])
    for ontology_index in (None, index):
        assert material_tiers.split_processing_aid_alcohol(
            [restriction], True, ontology_index=ontology_index) == ([restriction], [])


def test_only_ethanol_or_registered_alcohol_identity_can_be_reviewed(case):
    index = material_tiers.build_ontology_index(case[0])
    wine = next(item for uid, item in index["by_uid"].items() if item.category == "alcohol" and uid != "ing.ethanol")
    restrictions = [{"uid": "ing.ethanol"}, {"uid": wine.ingredient_uid, "category": "alcohol"}]
    assert material_tiers.split_processing_aid_alcohol(restrictions, True, ontology_index=index) == ([], restrictions)
    assert material_tiers.split_processing_aid_alcohol(restrictions, True) == ([restrictions[1]], [restrictions[0]])


@pytest.mark.parametrize("mat_type", ["raw", "processing_aid", "cleaning"])
def test_review_1_registered_material_and_sds_cannot_bypass_block(case, mat_type):
    db, application = case
    db.add(models.Material(case_id=application.case_id, name="Ethanol", mat_type=mat_type,
        matched_uid="ing.ethanol", screen_result="BLOCK", screen_status="haram"))
    db.commit()
    document(case, "시설소독제_SDS.pdf", ["Ethanol"], text=sds("disinfectant", "Ethanol"))
    draft = draft_for(case)
    row, = draft["sections"]["materials"]["materials"]
    assert row["registered"] and row["material_ids"] and row["group"] == "processing_aid"
    assert row["preassessment_verdict"] == "supplement"
    assert_blocked(draft)


@pytest.mark.parametrize("names", [[], ["Ethanol"]])
@pytest.mark.parametrize("use", ["food ingredient", "flavour solvent", "food additive directly added to food and equipment cleaning",
    "hand disinfectant", "alcohol hand rub disinfectant", "피부 세정 및 설비 세척", "손 소독 및 시설 소독",
    "cosmetic and equipment cleaning", "raw material and cleaning", "unknown", "", "cleaning and another use"])
def test_review_1_filename_does_not_override_product_mixed_or_unknown_use(case, names, use):
    document(case, "시설소독제_SDS.pdf", names, text=sds(use, "Ethanol"),
             fields={"folder": "시설 세척제", "_source_groups": ["processing_aid"]})
    assert_blocked(draft_for(case))


@pytest.mark.parametrize("names", [[], ["Ethanol"]])
def test_review_1_duplicate_product_sds_keeps_block(case, names):
    db, application = case
    docs = [document(case, filename, names, text=sds("food ingredient", "Ethanol"))
            for filename in ("시설소독제_SDS.pdf", "product_SDS.pdf")]
    for doc in docs:
        doc.file_hash = "same-sds-content"
    db.commit()
    sources = pe._intake_sources(db, application, docs)
    merged, = sources["docs"]
    assert set(merged.fields["_source_groups"]) == {"processing_aid", "product"}
    assert pm.source_group(merged)[0] == "processing_aid"  # Display classification is unchanged.
    assert_blocked(pe._build_draft(db, application, docs, sources=sources))


@pytest.mark.parametrize("names", [[], ["Ethanol"]])
@pytest.mark.parametrize("body", [
    "Product Specification\nIngredients: Water, Ethanol 15%\n\n" + sds("disinfectant", "Sodium hypochlorite"),
    "Product Specification\nIngredients: Water, Ethanol 15%\n\n" + sds("disinfectant", "Ethanol"),
    "Ethanol\n" + sds("disinfectant", "Ethanol"),
    sds("disinfectant", "Ethanol") + "Product Specification\nIngredients: Ethanol 15%",
    sds("disinfectant", "Sodium hypochlorite") + "Product Specification\nIngredients: Ethanol 15%",
    "제품 성분표: 정제수, 에탄올 10%\n시설 세척제: 차아염소산나트륨",
])
def test_review_2_product_alcohol_outside_sds_composition_keeps_block(case, names, body):
    document(case, "원재료_및_세척제_목록.pdf", names, text=body)
    assert_blocked(draft_for(case))


def test_review_2_duplicate_plain_product_document_keeps_block(case):
    db, _ = case
    for filename in ("시설소독제.pdf", "product.pdf"):
        doc = document(case, filename, text="Ingredients: Ethanol")
        doc.file_hash = "same-plain-content"
    db.commit()
    assert_blocked(draft_for(case))


@pytest.mark.parametrize("missing_id", [None, ""])
def test_review_2_missing_document_id_never_matches_synthetic_sds(case, monkeypatch, missing_id):
    db, application = case
    document(case, "source.pdf", text=sds("disinfectant", "Ethanol"))
    sources = pe._intake_sources(db, application, pe._documents(db, application.case_id))
    doc = sources["docs"][0]
    synthetic = SimpleNamespace(**{col.key: getattr(doc, col.key) for col in models.DocumentAsset.__table__.columns})
    synthetic.document_id = missing_id
    sources["docs"] = [synthetic]
    original = pm.project

    def missing_finding_id(sources):
        presentation = original(sources)
        for finding in presentation["risk_keywords"]:
            finding.pop("document_id", None)
        return presentation

    monkeypatch.setattr(pm, "project", missing_finding_id)
    assert_blocked(pe._build_draft(db, application, [synthetic], sources=sources))


@pytest.mark.parametrize("unknown_source", [None, "unlocated-product-document"])
def test_unknown_row_source_cannot_disappear_behind_valid_sds(case, unknown_source):
    db, application = case
    document(case, "source.pdf", ["Ethanol"], text=sds("equipment cleaning", "Ethanol"))
    sources = pe._intake_sources(db, application, pe._documents(db, application.case_id))
    sources["pending"].append({"value": "Ethanol", "document_id": unknown_source})
    assert_blocked(pe._build_draft(db, application, sources["docs"], sources=sources))


def test_cached_sds_fields_cannot_supply_missing_body_evidence(case):
    document(case, "시설소독제.pdf", ["Ethanol"], text="Ingredients: Ethanol", fields={
        "_sds_sections": preassess_sds.sections(sds("equipment cleaning", "Ethanol")),
        "_source_groups": ["processing_aid"], "usage": "equipment cleaning"})
    assert_blocked(draft_for(case))


@pytest.mark.parametrize("method", ["post", "patch"])
@pytest.mark.parametrize("mat_type,stored_type", [("processing_aid", "processing_aid"), ("sanitizer", "cleaning")])
def test_review_4_applicant_type_api_cannot_grant_alcohol_exception(case, monkeypatch, method, mat_type, stored_type):
    monkeypatch.delenv("GLHAC_EDITION", raising=False)
    db, application = case
    with TestClient(_m.app) as client:
        login = client.post("/auth/login", json={"username": "applicant1", "password": "pw"})
        assert login.status_code == 200, login.text
        headers = {"Authorization": "Bearer " + login.json()["token"]}
        response = client.post(f"/cases/{application.case_id}/materials", headers=headers,
                               json={"name": "Ethanol", "mat_type": mat_type if method == "post" else "raw"})
        assert response.status_code == 200, response.text
        mid = response.json()["material_id"]
        if method == "patch":
            response = client.patch(f"/materials/{mid}", headers=headers, json={"mat_type": mat_type})
            assert response.status_code == 200, response.text
        result = client.post(f"/cases/{application.case_id}/pathway/assess", headers=headers)
        assert result.status_code == 200, result.text
        result = result.json()
        assert result["blockers"] and result["risk_category"] == "high"
        assert "preassessment_reviews" not in result
    db.expire_all()
    assert db.get(models.Material, mid).mat_type == stored_type
    document(case, "source.pdf", ["Ethanol"], text=sds("disinfectant", "Ethanol"))
    assert_blocked(draft_for(case))


@pytest.mark.parametrize("lang", ["ko", "en", "id"])
def test_review_5_one_ground_per_document_uid_with_localized_rows_and_literal_evidence(case, lang, monkeypatch):
    db, application = case
    filename = 'source_<img src=x>.pdf'
    source = document(case, filename, ["에틸 알코올"], text=sds("equipment disinfection", '에틸 알코올 70% <b> & "sample"'))
    draft = draft_for(case)
    review, = alcohol_reviews(draft)
    assert review["document_id"] == source.document_id and review["uid"] == "ing.ethanol"
    assert review["name"] == "Ethanol" and review["filename"] == filename
    assert review["evidence"] == ['에틸 알코올 70% <b> & "sample"']
    assert len([g for g in preassess_cases.priority_rows(draft) if g["code"] == review["code"]]) == 1
    tr = pe._dictionary()[lang]
    priority, = [r for r in reports.priority_table(draft, lang, tr) if r[0] == filename]
    assert review["name"] in priority[1] and review["evidence"][0] in priority[1]
    _, plain, markup = reports.render(application.case_id, application.company_name, draft, lang, at="2026-12-18T00:00:00Z")
    assert plain.count(tr["processing_aid_alcohol_review"]) == 3  # Ground, material, risk keyword.
    assert markup.count(tr["processing_aid_alcohol_review"]) == 3
    assert escape(filename) in markup and '<img src=x>' not in markup
    assert escape(review["evidence"][0]) in markup and '<b>' not in markup
    event = SimpleNamespace(payload=draft, event_id="draft-alcohol", created_at=datetime(2026, 12, 18),
                            row_hash="a" * 64, actor_id="system")
    captured = []
    render = _m._render_pdf_rich

    def capture(title, blocks, **kwargs):
        captured.extend(blocks)
        assert kwargs["literal_text"] is True
        return render(title, blocks, **kwargs)

    monkeypatch.setattr(_m, "_render_pdf_rich", capture)
    pdf, _ = pe.build_report_pdf(db, application, lang, draft=event, draft_only=True)
    review_blocks = [b["text"] for b in captured if tr["processing_aid_alcohol_review"] in b.get("text", "")]
    assert len(review_blocks) == 3
    assert any("Ethanol" in b for b in review_blocks) and any(filename in b for b in review_blocks)
    with fitz.open(stream=pdf, filetype="pdf") as doc:
        text = "".join("".join(p.get_text() for p in doc).split())
    assert "".join(tr["processing_aid_alcohol_review"].split()) in text
    assert "".join(filename.split()) in text


def test_multiple_eligible_sources_generate_one_ground_each(case):
    docs = [document(case, name, ["에틸 알코올"], text=sds("equipment disinfection", "에틸 알코올"))
            for name in ("one.pdf", "two.pdf")]
    draft = draft_for(case)
    assert draft["recommendation"] == "ready"
    assert {(r["document_id"], r["uid"]) for r in alcohol_reviews(draft)} == {
        (doc.document_id, "ing.ethanol") for doc in docs}
    assert len(alcohol_reviews(draft)) == 2


@pytest.mark.parametrize("use", ["facility disinfection", "equipment cleaning and sterilization",
                                 "시설·장비 세척 및 살균 전용"])
def test_exception_uses_only_the_matching_sds_body_regardless_of_filename(case, use):
    document(case, "product.pdf", ["Ethanol"], text=sds("food ingredient", "Sugar") + sds(use, "Ethanol"),
             fields={"_source_groups": ["product"]})
    draft = draft_for(case)
    assert draft["recommendation"] == "ready"
    review, = alcohol_reviews(draft)
    assert review["evidence"] == ["Ethanol"]


def test_material_ids_still_block_when_registered_flag_is_missing(case, monkeypatch):
    db, application = case
    material = models.Material(case_id=application.case_id, name="Ethanol", matched_uid="ing.ethanol")
    db.add(material)
    db.commit()
    document(case, "source_SDS.pdf", ["Ethanol"], text=sds("disinfectant", "Ethanol"))
    original = pm.project

    def missing_registration_flag(sources):
        result = original(sources)
        for row in result["rows"]:
            row["registered"] = False
            assert row["material_ids"] == [material.material_id]
        return result

    monkeypatch.setattr(pm, "project", missing_registration_flag)
    assert_blocked(draft_for(case))


def closed_sds(ingredients="Ethanol 70%", product="Surface Cleaner", use="equipment cleaning"):
    return sds(use, ingredients, product=product)


def assert_alcohol_blocked(draft):
    assert_blocked(draft)
    section = draft["sections"]["materials"]
    for row in [*section["materials"], *section["confirmation_needed"]]:
        assert row["preassessment_verdict"] == "supplement"
        assert row["restrictions"] and not row["review_restrictions"]
    for finding in section["risk_keywords"]:
        if finding["disposition"] == "risk_keyword" and finding.get("uid") == "ing.ethanol":
            assert finding["restrictions"] and not finding["review_restrictions"]


@pytest.mark.parametrize("names", [[], ["Ethanol"]])
@pytest.mark.parametrize("heading,ingredients", [
    ("Product Formulation Sheet\n3. Product Ingredients", "Water 85%\nEthanol 15%"),
    ("Product Formulation Sheet\n3. Composition", "Water 85%\nEthanol 15%"),
    ("제품 배합표\n3. 구성 성분", "정제수 85%\n에탄올 15%"),
    ("제품 배합표\n3. 화학 성분", "정제수 85%\n에탄올 15%"),
])
def test_review2_nonmonotonic_product_composition_stays_blocked(case, names, heading, ingredients):
    text = closed_sds("Sodium hypochlorite 5%") + f"Rinse with water.\n\n{heading}\n{ingredients}\n"
    document(case, "bundle.pdf", names, text=text)
    assert_alcohol_blocked(draft_for(case))


@pytest.mark.parametrize("names", [[], ["에탄올"]])
@pytest.mark.parametrize("heading", ["원료배합표", "배합비", "Bill of Materials", "Formula Sheet"])
def test_review2_unclosed_composition_cannot_absorb_formula_sheet(case, names, heading):
    text = closed_sds("Sodium hypochlorite 5%").split("4. First-aid measures")[0]
    document(case, "bundle.pdf", names, text=text + f"\n{heading}\n정제수 85%\n에탄올 15%\n")
    assert_alcohol_blocked(draft_for(case))


@pytest.mark.parametrize("names", [[], ["Ethanol"]])
@pytest.mark.parametrize("product", ["Fresh Mouthwash", "Body Sanitizer", "Antiseptic Wipes", "항균 물티슈", "거품 비누"])
@pytest.mark.parametrize("use", ["disinfectant", "sanitizer", "세정제", "소독제"])
def test_review2_personal_products_with_generic_use_stay_blocked(case, names, product, use):
    document(case, "bundle.pdf", names, text=closed_sds(product=product, use=use))
    assert_alcohol_blocked(draft_for(case))


@pytest.mark.parametrize("names", [[], ["Ethanol"]])
@pytest.mark.parametrize("product", ["Example", "Surface Cleaner"])
@pytest.mark.parametrize("label", ["Additional use", "Use", "Usage", "Application", "Purpose", "추가 용도", "사용 목적", "사용처"])
def test_review2_additional_use_after_supplier_stays_blocked(case, names, product, label):
    text = closed_sds(product=product).replace("2. Hazards identification",
        f"Supplier: ABC Chemical\n{label}: pharmaceutical excipient / carrier\n2. Hazards identification")
    document(case, "bundle.pdf", names, text=text)
    assert_alcohol_blocked(draft_for(case))


@pytest.mark.parametrize("names", [[], ["Ethanol"]])
@pytest.mark.parametrize("marker", ["_truncated", "_truncations"])
@pytest.mark.parametrize("value", [{"kind": "pages", "limit": 20, "total": 30},
    {"kind": "chars", "limit": 1000, "total": 2000}, [], {}, False, None])
def test_review2_truncation_marker_presence_stays_blocked(case, names, marker, value):
    document(case, "bundle.pdf", names, text=closed_sds(), fields={marker: value})
    assert_alcohol_blocked(draft_for(case))


@pytest.mark.parametrize("names", [[], ["Ethanol"]])
@pytest.mark.parametrize("full", [None, ""])
def test_review2_excerpt_without_full_body_stays_blocked(case, names, full):
    source = document(case, "bundle.pdf", names, text=closed_sds())
    source.text_full, source.text_excerpt = full, closed_sds()
    case[0].commit()
    assert_alcohol_blocked(draft_for(case))


def pdf_alcohol_context(evidence):
    return {"coverage": "available_pdf_text", "covered_uids": ["ing.ethanol"],
        "risk_hits": [{"uid": "ing.ethanol", "name": "Ethanol", "status": "mushbooh", "severity": "high"}],
        "evidence": {"ing.ethanol": evidence}, "context_exclusions": [], "negated_hits": []}


@pytest.mark.parametrize("names", [[], ["Ethanol"]])
@pytest.mark.parametrize("truncated", [False, True])
def test_review2_pdf_tail_evidence_blocks_rows_and_keywords(case, names, truncated):
    fields = {"_preassess_pdf_context": pdf_alcohol_context(["Ethanol", "Product Ingredients: Ethanol 15%"])}
    if truncated:
        fields["_truncated"] = {"kind": "pages", "limit": 20, "total": 30}
    document(case, "bundle.pdf", names, text=closed_sds(), fields=fields)
    assert_alcohol_blocked(draft_for(case))


@pytest.mark.parametrize("names", [[], ["Ethanol"]])
@pytest.mark.parametrize("tail", [
    "Product Ingredients: 에탄올 15%", "Product Ingredients: Wine 15%",
    "Do not give alcoholic beverage.", "Exposure limit: Ethanol 1000 ppm",
])
def test_alcohol_after_section_sixteen_stays_blocked(case, names, tail):
    document(case, "bundle.pdf", names, text=closed_sds() + tail + "\n")
    assert_alcohol_blocked(draft_for(case))


@pytest.mark.parametrize("names", [[], ["Ethanol"]])
@pytest.mark.parametrize("product,blocked", [("Example", False), ("Fresh Mouthwash", True),
    ("Body Sanitizer", True), ("Antiseptic Wipes", False), ("항균 물티슈", False),
    ("거품 비누", False), ("Surface", False), ("Cleaner", False)])
def test_product_name_is_checked_but_cannot_establish_facility_use(case, names, product, blocked):
    document(case, "bundle.pdf", names, text=closed_sds(product=product))
    draft = draft_for(case)
    if blocked:
        assert_alcohol_blocked(draft)
        return
    assert draft["recommendation"] == "ready"
    assert not restricted_ground(draft)["restrictions"] and len(alcohol_reviews(draft)) == 1


@pytest.mark.parametrize("use", ["equipment", "equipment carrier", "cleaning", "disinfectant", ""])
def test_each_use_must_independently_prove_facility_cleaning(case, use):
    document(case, "bundle.pdf", ["Ethanol"], text=closed_sds(use=use))
    assert_alcohol_blocked(draft_for(case))


@pytest.mark.parametrize("scope", ["시설", "설비", "장비", "기구", "라인", "공장", "작업장", "바닥", "표면",
    "CIP", "equipment", "facility", "facilities", "surface", "floor", "plant", "line", "machinery", "utensil"])
def test_required_scope_terms_allow_only_complete_facility_sds(case, scope):
    use = scope + " cleaning"
    document(case, "bundle.pdf", ["Ethanol"], text=closed_sds(product=use, use=use))
    draft = draft_for(case)
    assert draft["recommendation"] == "ready"
    row, = draft["sections"]["materials"]["confirmation_needed"]
    assert row["preassessment_verdict"] == "ready" and row["review_restrictions"]
    assert not row["restrictions"] and len(alcohol_reviews(draft)) == 1


@pytest.mark.parametrize("body", [
    closed_sds().replace("4. First-aid measures\n", ""),
    closed_sds().replace("4. First-aid measures", "5. Fire-fighting measures"),
    closed_sds().replace("3. Composition", "3. Product Ingredients"),
    closed_sds().replace("2. Hazards identification\n", ""),
    closed_sds().replace("3. Composition", "2. Hazards identification\n3. Composition"),
    closed_sds().replace("Ethanol 70%", "3. Composition\nEthanol 70%"),
])
def test_incomplete_or_nonmonotonic_sds_boundaries_stay_blocked(case, body):
    document(case, "bundle.pdf", ["Ethanol"], text=body)
    assert_alcohol_blocked(draft_for(case))


@pytest.mark.parametrize("title", ["3. Composition", "3. 조성", "3. 구성성분의 명칭 및 함유량"])
def test_closed_composition_titles_with_full_korean_or_english_section_one(case, title):
    text = ("물질안전보건자료\n1. 화학제품과 회사에 관한 정보\n제품명: 표면 세척제\n권고 용도: 장비 세척\n"
            f"공급자: ABC\n추가 용도: 시설 소독\n2. 유해성·위험성\n{title}\n에탄올 70%\n4. 응급조치 요령\n"
            + "".join(f"{number}. {heading}\n" for number, heading in enumerate(SDS_TITLES[4:], 5)))
    document(case, "bundle.pdf", ["에탄올"], text=text)
    assert draft_for(case)["recommendation"] == "ready"


@pytest.mark.parametrize("evidence", [["Ethanol 70%"], "Ethanol 70%"])
def test_pdf_context_can_confirm_but_cannot_replace_full_body(case, evidence):
    document(case, "bundle.pdf", ["Ethanol"], text=closed_sds(),
             fields={"_preassess_pdf_context": pdf_alcohol_context(evidence)})
    assert draft_for(case)["recommendation"] == "ready"


@pytest.mark.parametrize("body", [closed_sds("Ethanol 70%\nWine 1%"),
                                 closed_sds() + closed_sds("Wine 1%")])
def test_all_alcohol_uids_inside_eligible_sections_can_be_reviewed(case, body):
    document(case, "bundle.pdf", ["Ethanol"], text=body)
    draft = draft_for(case)
    assert draft["recommendation"] == "ready"
    assert {g["uid"] for g in alcohol_reviews(draft)} == {"ing.ethanol", "ing.ethanol_beverage"}


@pytest.mark.parametrize("reverse", [False, True])
def test_final_keyword_block_revokes_prior_rows_and_duplicate_findings(case, monkeypatch, reverse):
    document(case, "bundle.pdf", ["Ethanol"], text=closed_sds())
    original = pm.project

    def conflicting_evidence(sources):
        result = original(sources)
        valid, = result["risk_keywords"]
        invalid = {**valid, "evidence": ["Product Ingredients: Ethanol 15%"]}
        result["risk_keywords"] = [invalid, valid] if reverse else [valid, invalid]
        return result

    monkeypatch.setattr(pm, "project", conflicting_evidence)
    assert_alcohol_blocked(draft_for(case))


@pytest.mark.parametrize("lang", ["ko", "en", "id"])
def test_final_block_is_shared_by_material_groups_pdf_and_mail(case, monkeypatch, lang):
    db, application = case
    document(case, "bundle.pdf", ["Ethanol"], text=closed_sds())
    original = pm.project

    def late_block(sources):
        result = original(sources)
        result["risk_keywords"][0]["evidence"] = ["Product Ingredients: Ethanol 15%"]
        return result

    monkeypatch.setattr(pm, "project", late_block)
    draft = draft_for(case)
    assert_alcohol_blocked(draft)
    for group in draft["sections"]["materials"]["material_groups"]:
        for row in group["rows"]:
            assert row["preassessment_verdict"] == "supplement" and not row["review_restrictions"]
    tr = pe._dictionary()[lang]
    _, plain, markup = reports.render(application.case_id, application.company_name, draft, lang,
                                    at="2026-12-18T00:00:00Z")
    assert tr["processing_aid_alcohol_review"] not in plain + markup
    assert tr["preassessment_supplement"] in plain and tr["preassessment_supplement"] in markup
    event = SimpleNamespace(payload=draft, event_id="draft-blocked", created_at=datetime(2026, 12, 18),
                            row_hash="a" * 64, actor_id="system")
    captured = []
    render = _m._render_pdf_rich

    def capture(title, blocks, **kwargs):
        captured.extend(blocks)
        return render(title, blocks, **kwargs)

    monkeypatch.setattr(_m, "_render_pdf_rich", capture)
    pdf, _ = pe.build_report_pdf(db, application, lang, draft=event, draft_only=True)
    assert not any(tr["processing_aid_alcohol_review"] in block.get("text", "") for block in captured)
    assert any("Ethanol" in block.get("text", "") and tr["preassessment_supplement"] in block["text"]
               for block in captured)
    with fitz.open(stream=pdf, filetype="pdf") as doc:
        text = "".join("".join(page.get_text() for page in doc).split())
    assert "".join(tr["preassessment_supplement"].split()) in text
    assert "".join(tr["processing_aid_alcohol_review"].split()) not in text


def test_exception_in_document_decision_retains_original_restrictions(case, monkeypatch):
    document(case, "bundle.pdf", ["Ethanol"], text=closed_sds())

    def unavailable(*args, **kwargs):
        raise RuntimeError("Document proof unavailable")

    monkeypatch.setattr(preassess_sds, "processing_aid_alcohol_evidence", unavailable)
    assert_alcohol_blocked(draft_for(case))


@pytest.mark.parametrize("context", [None, [], {"evidence": None}, {"evidence": {"ing.ethanol": []}},
    {"evidence": {"ing.ethanol": [None]}}, {"risk_hits": [{"uid": "ing.ethanol"}]}, {"risk_hits": [None]}])
def test_unverifiable_pdf_context_cannot_grant_exception(case, context):
    assert preassess_sds.processing_aid_alcohol_evidence(closed_sds(), "ing.ethanol",
        fields={"_preassess_pdf_context": context}) == []


def test_internal_document_validator_failure_stays_closed(case, monkeypatch):
    def unavailable(text):
        raise RuntimeError("Section boundaries unavailable")

    monkeypatch.setattr(preassess_sds, "_exception_compositions", unavailable)
    assert preassess_sds.processing_aid_alcohol_evidence(closed_sds(), "ing.ethanol") == []


def test_alcohol_detected_by_e_number_outside_section_cannot_hide_behind_name_evidence(case, monkeypatch):
    ethanol = next(item for item in screening._CACHE["by_alias"].values() if item.ingredient_uid == "ing.ethanol")
    monkeypatch.setitem(screening._CACHE["by_e"], "E1510", ethanol)
    text = closed_sds() + "Product Ingredients: E1510\n"
    assert screening.risk_evidence(text, "ing.ethanol") == ["Ethanol 70%"]
    assert preassess_sds.processing_aid_alcohol_evidence(text, "ing.ethanol", evidence=["Ethanol 70%"]) == []


@pytest.mark.parametrize("complete_copy", [False, True])
def test_duplicate_projection_cannot_turn_excerpt_into_full_document(case, complete_copy):
    for i in range(2):
        source = document(case, f"copy{i}.pdf", ["Ethanol"], text=closed_sds())
        source.file_hash = "identical-source-bytes"
        source.text_excerpt = closed_sds()
        if not (i == 1 and complete_copy):
            source.text_full = None
    case[0].commit()
    assert_alcohol_blocked(draft_for(case))


@pytest.mark.parametrize("extra,verdict", [
    (" and pharmaceutical excipient / carrier", "supplement"),
    (" and another application", "ready"),
])
def test_human_ingredient_co_use_revokes_equipment_cleaning(case, extra, verdict):
    document(case, "bundle.pdf", ["Ethanol"], text=closed_sds(use="equipment cleaning" + extra))
    draft = draft_for(case)
    if verdict == "supplement":
        assert_alcohol_blocked(draft)
    else:
        assert draft["recommendation"] == "ready" and len(alcohol_reviews(draft)) == 1


@pytest.mark.parametrize("label", ["용도", "사용 목적", "사용처", "Use", "Usage", "Application", "Purpose"])
@pytest.mark.parametrize("separator", [": ", " "])
def test_each_explicit_purpose_label_requires_its_own_facility_cleaning_value(case, label, separator):
    text = closed_sds().replace("2. Hazards identification",
        f"Supplier: ABC Chemical\n{label}{separator}equipment cleaning\n2. Hazards identification")
    document(case, "bundle.pdf", ["Ethanol"], text=text)
    assert draft_for(case)["recommendation"] == "ready"


def synthetic_msds():
    """Fictional product and supplier; reproduce only the requested SDS layout."""
    return """물질안전보건자료
1. 화학제품과 회사에 관한 정보
가. 제품명 가상검증액-XYZ
나. 제품의 권고 용도 식품첨가물과 식품기계, 기구 및 용기 등의 살균.소독용
살균제 – 일반용(일반물체용, 배수관용, 곰팡이제거용),
특수목적용(어린이용품용)
다. 공급자 가상시험공급자
2. 유해성·위험성
인화성 액체
3. 구성성분의 명칭 및 함유량
에틸 알코올 70%
물 28%
글리세린 1%
자몽종자추출물 1%
4. 응급조치 요령
피부에 묻으면 물로 씻을 것
5. 폭발·화재 시 대처방법
소화 절차 참조
6. 누출사고 시 대처방법
환기할 것
7. 취급 및 저장방법
밀봉하여 보관
8. 노출기준(에틸 알코올 95%기준)
에틸 알코올 노출 관리 자료
9. 물리화학적 특성
무색 액체
10. 안정성 및 반응성
열원으로부터 격리
11. 독성에 관한 정보
에틸 알코올 독성 참고자료
12. 생태 정보
에틸 알코올 생태 참고자료
13. 폐기 시 주의사항
지정 절차에 따라 폐기
14. 운송에 필요한 정보
적정 선적명: ETHANOL
15. 법규 정보
알코올류 관련 정보
16. 그 밖의 참고사항
시험용 가상 문서 끝
"""


@pytest.mark.parametrize("names", [[], ["에틸 알코올"]])
@pytest.mark.parametrize("pdf_context", [False, True])
def test_practical_msds_has_one_high_priority_review_and_no_block(case, names, pdf_context):
    fields = ({"_preassess_pdf_context": pdf_alcohol_context([
        "에틸 알코올 70%", "노출기준(에틸 알코올 95%기준)", "적정 선적명: ETHANOL"])}
        if pdf_context else {})
    source = document(case, "가상검증_MSDS.pdf", names, text=synthetic_msds(), fields=fields)
    draft = draft_for(case)
    review, = alcohol_reviews(draft)
    assert review["uid"] == "ing.ethanol" and review["document_id"] == source.document_id
    assert review["priority"] == "high" and review["blocking"] is False
    assert review in preassess_cases.priority_rows(draft)
    assert draft["recommendation"] == "ready" and not restricted_ground(draft)["restrictions"]
    assert not any(g["blocking"] for g in draft["grounds"])
    # Keyword presentation still filters unrelated hazard references. The
    # exception validator must nevertheless verify all of them in the body.
    body_evidence = preassess_sds.processing_aid_alcohol_evidence(
        source.text_full, "ing.ethanol", name=names[0] if names else "", fields=fields)
    for snippet in ("에틸 알코올 노출 관리 자료", "에틸 알코올 독성 참고자료",
                    "에틸 알코올 생태 참고자료", "적정 선적명: ETHANOL", "알코올류 관련 정보"):
        assert snippet in body_evidence
    assert "적정 선적명: ETHANOL" in review["evidence"]
    if names:
        row, = draft["sections"]["materials"]["confirmation_needed"]
        assert row["preassessment_verdict"] == "ready" and row["review_restrictions"]
        assert not row["restrictions"]


@pytest.mark.parametrize("names", [[], ["에틸 알코올"]])
@pytest.mark.parametrize("suffix,eligible", [
    (" D", True), (" A1", True), (" 12", True), (":", True), (" ：；—", True),
    (" 및 원재료 에탄올", False), (" Ethanol", False), (" ABC", False),
    (" 123", False), ("D", False), (" 70%", False), (" D extra", False),
    (" +", False),
])
def test_practical_msds_heading_layout_noise_is_narrow(case, names, suffix, eligible):
    text = synthetic_msds().replace("10. 안정성 및 반응성", "\f10. 안정성 및 반응성")
    text = text.replace("14. 운송에 필요한 정보", f"\x00\t14. 운송에 필요한 정보{suffix}\t\x7f")
    document(case, "가상검증_MSDS.pdf", names, text=text)
    draft = draft_for(case)
    if eligible:
        review, = alcohol_reviews(draft)
        assert draft["recommendation"] == "ready" and not restricted_ground(draft)["restrictions"]
        assert review["priority"] == "high" and review["blocking"] is False
        assert "적정 선적명: ETHANOL" in review["evidence"]
        if names:
            row, = draft["sections"]["materials"]["confirmation_needed"]
            assert row["preassessment_verdict"] == "ready" and row["review_restrictions"]
            assert not row["restrictions"]
    else:
        assert preassess_sds._exception_compositions(text) == []
        assert_blocked(draft)


@pytest.mark.parametrize("names", [[], ["에틸 알코올"]])
@pytest.mark.parametrize("use", [
    "개인위생용", "화장품 제조", "피부 소독", "구강 세척", "손 세척", "손 및 시설 살균",
    "식품원료", "향료 제조", "용제", "의약품 원료",
    "식품첨가물로 식품에 직접 사용", "식품첨가물로 식품에 직접 첨가",
    "식품에 첨가", "식품첨가물로 직접 사용", "pharmaceutical excipient / carrier",
    "personal hygiene", "food ingredient", "food additive directly added to food",
])
def test_practical_msds_human_or_ingredient_co_use_still_blocks(case, names, use):
    text = synthetic_msds().replace("다. 공급자", f"추가 용도 {use}\n다. 공급자")
    document(case, "가상검증_MSDS.pdf", names, text=text)
    assert_alcohol_blocked(draft_for(case))


@pytest.mark.parametrize("scope", ["기계", "용기", "일반물체", "배수관", "도구", "containers", "drains", "objects"])
def test_practical_object_scopes_allow_one_use_with_generic_continuations(case, scope):
    text = closed_sds(product="가상검증액-XYZ", use=f"{scope} 소독\n살균제\n특수목적용(어린이용품용)")
    document(case, "synthetic.pdf", ["Ethanol"], text=text)
    draft = draft_for(case)
    assert draft["recommendation"] == "ready" and len(alcohol_reviews(draft)) == 1


@pytest.mark.parametrize("use", ["식품첨가물 및 기구 살균", "식품 첨가물 및 용기 소독",
                                  "food additive and equipment cleaning",
                                  "equipment cleaning\nAdditional use: disinfectant"])
def test_additive_classification_and_generic_extra_use_do_not_revoke_facility_use(case, use):
    document(case, "synthetic.pdf", ["Ethanol"], text=closed_sds(use=use))
    draft = draft_for(case)
    assert draft["recommendation"] == "ready" and len(alcohol_reviews(draft)) == 1


@pytest.mark.parametrize("names", [[], ["에틸 알코올"]])
@pytest.mark.parametrize("heading", [
    "Product Ingredients:", "Product Specification", "Product Formulation Sheet", "Formula Sheet",
    "Bill of Materials", "Ingredients List", "제품 성분표", "제품 전성분표", "전성분표",
    "제품 배합표", "원료배합표", "배합비", "Certificate of Analysis", "시험성적서",
    "첨부 2. 제품 성분표", "3. Composition", "다른 문서", "Other document",
    "Product Specification No. 2", "Product Ingredients: Ethanol No. 2", "제품 성분표: 에탄올 참고 함량",
    "Safety Data Sheet", "1. Identification\nRecommended use: hand sanitizer",
])
def test_practical_msds_stops_before_an_appended_document(case, names, heading):
    document(case, "synthetic_bundle.pdf", names,
             text=synthetic_msds() + f"{heading}\n에틸 알코올 15%\n")
    assert_alcohol_blocked(draft_for(case))


@pytest.mark.parametrize("names", [[], ["에틸 알코올"]])
@pytest.mark.parametrize("outside", ["에틸 알코올 15%\n", "제품 성분표\n에탄올 15%\n",
                                    "시험성적서\nWine 15%\n"])
def test_practical_msds_cannot_cover_alcohol_before_section_one(case, names, outside):
    document(case, "synthetic_bundle.pdf", names, text=outside + synthetic_msds())
    assert_alcohol_blocked(draft_for(case))


@pytest.mark.parametrize("name", ["에틸 알코올", "ETHANOL"])
def test_practical_row_name_must_be_present_in_its_eligible_composition(case, name):
    text = synthetic_msds().replace("에틸 알코올 70%", "정제수 70%")
    document(case, "synthetic.pdf", [name], text=text)
    assert_alcohol_blocked(draft_for(case))


def test_practical_row_cannot_use_a_transport_alias_absent_from_composition(case):
    document(case, "synthetic.pdf", ["ETHANOL"], text=synthetic_msds())
    assert_alcohol_blocked(draft_for(case))


@pytest.mark.parametrize("names", [[], ["에틸 알코올"]])
def test_practical_alcohol_mentions_in_product_name_revoke_exception(case, names):
    text = synthetic_msds().replace("가상검증액-XYZ", "가상 에틸 알코올 검증액")
    document(case, "synthetic.pdf", names, text=text)
    assert_alcohol_blocked(draft_for(case))


@pytest.mark.parametrize("names", [[], ["에틸 알코올"]])
def test_practical_msds_pork_in_composition_still_revokes_the_alcohol_review(case, names):
    text = synthetic_msds().replace("글리세린 1%", "Lard 1%")
    document(case, "synthetic.pdf", names, text=text)
    assert_alcohol_blocked(draft_for(case))


@pytest.mark.parametrize("reference", ["제품 규격서 참조", "제품 성분표 별도 제출", "Product specification available on request"])
def test_document_references_do_not_end_the_current_sds(case, reference):
    text = synthetic_msds().replace("8. 노출기준", f"{reference}\n8. 노출기준")
    document(case, "synthetic.pdf", ["에틸 알코올"], text=text)
    draft = draft_for(case)
    assert draft["recommendation"] == "ready" and len(alcohol_reviews(draft)) == 1


# Reproduce every review-3 input, then repeat with complete SDSs so failures
# cannot be hidden solely by rejecting the review's old four-section fixtures.
def review3_short_sds(ingredients="Ethanol 70%"):
    return closed_sds(ingredients).split("5. Fire-fighting measures")[0]


def test_review3_exact_input_a_has_no_sds_alcohol_and_no_material_rows(case):
    text = review3_short_sds("Sodium hypochlorite 5%") + "Rinse with water.\n\n원재료명: 에탄올 15%\n"
    document(case, "bundle.pdf", [], text=text)
    assert_alcohol_blocked(draft_for(case))


@pytest.mark.parametrize("complete", [False, True])
@pytest.mark.parametrize("names", [[], ["Ethanol"]])
@pytest.mark.parametrize("tail", [
    "Ingredients: Ethanol 15%", "5. Composition\nEthanol 15%", "5. 원재료명: 에탄올 15%",
    "Certificate of Analysis: Ethanol 15%", "시험성적서: 에탄올 15%",
    "원재료명: 에탄올 15%", "원재료 및 함량: 에탄올 15%", "성분표: 에탄올 15%", "성분명: 에탄올 15%",
    "Raw Materials: Ethanol 15%", "Composition: Ethanol 15%", "Komposisi: Ethanol 15%",
    "Bahan Baku: Ethanol 15%", "Certificate of Analysis\tEthanol 15%",
    "Certificate of Analysis | Ethanol 15%", "Certificate of Analysis " + "sample " * 10 + "Ethanol 15%",
])
def test_review3_input_b_and_inline_document_boundaries_block(case, complete, names, tail):
    text = (closed_sds() if complete else review3_short_sds()) + tail + "\n"
    document(case, "bundle.pdf", names, text=text)
    assert_alcohol_blocked(draft_for(case))


@pytest.mark.parametrize("names", [[], ["Ethanol"]])
@pytest.mark.parametrize("tail", ["원재료명: 에탄올 15%", "Ingredients: Ethanol 15%", "Komposisi: Ethanol 15%"])
def test_review3_complete_sds_without_alcohol_cannot_cover_product_ingredients(case, names, tail):
    document(case, "bundle.pdf", names, text=closed_sds("Sodium hypochlorite 5%") + tail)
    assert_alcohol_blocked(draft_for(case))


@pytest.mark.parametrize("body", [
    "Technical Data Sheet\n1. Product Identification\nProduct name: Surface Cleaner\n"
    "Recommended use: equipment cleaning\n2. Physical Properties\n3. Composition\n"
    "Ethanol 70%\n4. Packaging and Storage\n",
    review3_short_sds().replace("4. First-aid measures", "4. 원재료: 에탄올 15%"),
    closed_sds().replace("2. Hazards identification", "2. Physical Properties"),
    closed_sds().replace("4. First-aid measures", "4. Packaging and Storage"),
    closed_sds().replace("5. Fire-fighting measures", "5. Composition\nEthanol 15%"),
])
def test_review3_non_sds_titles_cannot_qualify(case, body):
    document(case, "source.pdf", ["Ethanol"], text=body)
    assert_alcohol_blocked(draft_for(case))


@pytest.mark.parametrize("complete", [False, True])
@pytest.mark.parametrize("product", ["Ethanol Antiseptic Gel", "Example"])
@pytest.mark.parametrize("label", ["Uses advised against", "용도 외 사용 금지"])
def test_review3_advised_against_cannot_establish_facility_use(case, complete, product, label):
    text = sds(f"Topical antiseptic\n{label}: Do not use for equipment cleaning", "Ethanol 70%", product=product)
    if not complete:
        text = text.split("5. Fire-fighting measures")[0]
    document(case, "source.pdf", ["Ethanol"], text=text)
    assert_alcohol_blocked(draft_for(case))


@pytest.mark.parametrize("names", [[], ["Ethanol"]])
@pytest.mark.parametrize("label", ["1.2 Relevant identified uses", "Product use", "Intended use",
    "Cosmetic use", "권장 용도", "제품 용도", "주요 용도", "1) 용도", "Unrecognised label", ""])
def test_review3_every_section_one_line_is_checked(case, names, label):
    text = closed_sds(product="Dual Cleaner", use="surface cleaning").replace(
        "Recommended use:", f"{label}: Personal hygiene / Cosmetic\nRecommended use:")
    document(case, "source.pdf", names, text=text)
    assert_alcohol_blocked(draft_for(case))


@pytest.mark.parametrize("names", [[], ["Ethanol"]])
@pytest.mark.parametrize("use", [
    "personal-care and surface cleaning", "화장용 도구 세척제", "손톱 표면 세정제",
    "body cleanser and surface disinfectant", "personal-hygiene and surface cleaning",
    "personal care and surface cleaning", "personalcare and surface cleaning",
    "personal hygiene and surface cleaning", "personalhygiene and surface cleaning",
    "hand-rub and equipment cleaning", "hand rub and equipment cleaning", "handrub and equipment cleaning",
    "hand-wash and equipment cleaning", "hand wash and equipment cleaning", "handwash and equipment cleaning",
    "mouth-wash and surface cleaning", "mouth wash and surface cleaning", "mouthwash and surface cleaning",
    "hair and equipment cleaning", "페이셜 및 장비 세척", "raw material and equipment cleaning",
    "bodywash and surface cleaning", "인체에 무해한 장비 세척제",
])
def test_review3_existing_use_vocabulary_handles_compounds(case, names, use):
    document(case, "source.pdf", names, text=closed_sds(use=use))
    assert_alcohol_blocked(draft_for(case))


@pytest.mark.parametrize("section", range(1, 17))
@pytest.mark.parametrize("mutation", ["missing", "wrong_title", "out_of_order"])
def test_review3_each_standard_heading_is_mandatory(case, section, mutation):
    heading = f"{section}. {SDS_TITLES[section - 1]}\n"
    if mutation == "missing":
        replacement = ""
    elif mutation == "wrong_title":
        replacement = f"{section}. Product Information\n"
    else:
        other = section + 1 if section < 16 else 15
        replacement = f"{other}. {SDS_TITLES[other - 1]}\n"
    text = closed_sds().replace(heading, replacement)
    assert preassess_sds.processing_aid_alcohol_evidence(text, "ing.ethanol") == []


@pytest.mark.parametrize("titles", [SDS_TITLES, (
    "화학제품과 회사에 관한 정보", "유해성·위험성", "구성성분의 명칭 및 함유량", "응급조치 요령",
    "폭발·화재 시 대처방법", "누출사고 시 대처방법", "취급 및 저장방법", "노출방지 및 개인보호구",
    "물리화학적 특성", "안정성 및 반응성", "독성에 관한 정보", "환경에 미치는 영향",
    "폐기 시 주의사항", "운송에 필요한 정보", "법적규제 현황", "그 밖의 참고사항",
), (
    "Identifikasi senyawa (tunggal atau campuran) dan perusahaan", "Identifikasi bahaya",
    "Komposisi/informasi tentang bahan penyusun", "Tindakan pertolongan pertama pada kecelakaan",
    "Tindakan pemadaman kebakaran", "Tindakan penanggulangan jika terjadi kebocoran",
    "Penanganan dan penyimpanan", "Kontrol paparan/perlindungan diri", "Sifat fisika dan kimia",
    "Stabilitas dan reaktivitas", "Informasi toksikologi", "Informasi ekologi", "Pembuangan limbah",
    "Informasi pengangkutan", "Informasi peraturan", "Informasi lain",
)])
def test_review3_standard_titles_in_all_three_languages(case, titles):
    document(case, "source.pdf", ["Ethanol"], text=sds("equipment cleaning", "Ethanol 70%", titles=titles))
    draft = draft_for(case)
    assert draft["recommendation"] == "ready" and len(alcohol_reviews(draft)) == 1


@pytest.mark.parametrize("section", range(2, 16))
def test_review3_alcohol_is_allowed_in_each_eligible_body(case, section):
    heading = f"{section}. {SDS_TITLES[section - 1]}\n"
    text = closed_sds().replace(heading, heading + "Ethanol safety information\n")
    assert preassess_sds.processing_aid_alcohol_evidence(text, "ing.ethanol", name="Ethanol")


@pytest.mark.parametrize("section", [1, 16, "before", "after"])
@pytest.mark.parametrize("names", [[], ["Ethanol"]])
def test_review3_alcohol_in_excluded_sections_revokes_every_review(case, section, names):
    text, mention = closed_sds(), "Wine 15%\n"
    if isinstance(section, int):
        heading = f"{section}. {SDS_TITLES[section - 1]}\n"
        text = text.replace(heading, heading + mention)
    else:
        text = mention + text if section == "before" else text + mention
    document(case, "source.pdf", names, text=text)
    assert_alcohol_blocked(draft_for(case))


@pytest.mark.parametrize("section", [*range(1, 17), "before", "after"])
@pytest.mark.parametrize("names", [[], ["Ethanol"]])
def test_review3_pork_anywhere_revokes_rows_and_keyword_reviews(case, section, names):
    text = closed_sds()
    mention = "Derived from porcine\n" if section == 11 else "Contains Lard\n"
    if isinstance(section, int):
        heading = f"{section}. {SDS_TITLES[section - 1]}\n"
        text = text.replace(heading, heading + mention)
    else:
        text = mention + text if section == "before" else text + mention
    document(case, "source.pdf", names, text=text)
    assert_alcohol_blocked(draft_for(case))


INCOMPLETE_FIELDS = [
    {"_ocr_error": "PIXEL_LIMIT", "_ocr_skipped_pages": [{"page": 5}]},
    {"_ocr_error": "CORRUPT"}, {"_ocr_error": "ERROR"},
    *({marker: value} for marker in ("_ocr_error", "_ocr_skipped_pages", "_empty", "_parse_error", "_llm_error")
      for value in ((None, False) if marker == "_ocr_error" else (None, False, [], {}))),
    *({"_analysis": {"partial": value}} for value in (True, False, None, [], {})),
    {"_analysis": None}, {"_analysis": []},
]


@pytest.mark.parametrize("fields", INCOMPLETE_FIELDS)
@pytest.mark.parametrize("names", [[], ["Ethanol"]])
def test_review3_incomplete_full_text_never_qualifies(case, fields, names):
    document(case, "source.pdf", names, text=closed_sds(), fields=fields)
    assert_alcohol_blocked(draft_for(case))


@pytest.mark.parametrize("fields", INCOMPLETE_FIELDS)
def test_review3_duplicate_projection_cannot_hide_an_incomplete_original(case, fields):
    for index, markers in enumerate((fields, {})):
        source = document(case, f"copy{index}.pdf", ["Ethanol"], text=closed_sds(), fields=markers)
        source.file_hash = "identical-source-bytes"
    case[0].commit()
    assert_alcohol_blocked(draft_for(case))


@pytest.mark.parametrize("value", [[], {}, 123, object()])
def test_review3_invalid_ocr_marker_shape_cannot_grant_exception(case, value):
    assert preassess_sds.processing_aid_alcohol_evidence(
        closed_sds(), "ing.ethanol", fields={"_ocr_error": value}) == []


@pytest.mark.parametrize("extra", ["1. Identification\n", "17. Other document\n"])
def test_review3_extra_or_repeated_top_level_heading_invalidates_the_sds(case, extra):
    text = closed_sds().replace("1. Identification\n", "1. Identification\n" + extra)
    document(case, "source.pdf", ["Ethanol"], text=text)
    assert_alcohol_blocked(draft_for(case))


@pytest.mark.parametrize("label", ["1.2 Relevant identified uses", "1) 용도"])
def test_review3_section_one_subfields_do_not_replace_standard_headings(case, label):
    text = closed_sds().replace("Recommended use:", f"{label}: equipment cleaning\nRecommended use:")
    document(case, "source.pdf", ["Ethanol"], text=text)
    draft = draft_for(case)
    assert draft["recommendation"] == "ready" and len(alcohol_reviews(draft)) == 1


@pytest.mark.parametrize("location", ["risk_hits", "pork_evidence", "other_evidence"])
def test_review3_pdf_pork_evidence_also_revokes_the_document_exception(case, location):
    context = pdf_alcohol_context(["Ethanol 70%"])
    if location == "risk_hits":
        context["risk_hits"].append({"uid": "ing.lard", "name": "Lard", "status": "haram", "severity": "high"})
    else:
        key = "ing.lard" if location == "pork_evidence" else "ing.gelatin"
        context["evidence"][key] = ["Contains Lard"]
    document(case, "source.pdf", ["Ethanol"], text=closed_sds(), fields={"_preassess_pdf_context": context})
    assert_alcohol_blocked(draft_for(case))


def test_review3_document_pork_scan_reuses_the_case_ontology_index(case, monkeypatch):
    document(case, "source.pdf", ["Ethanol"], text=closed_sds())
    original, indexes = material_tiers.preassessment_restrictions, []

    def restrict(*args, **kwargs):
        indexes.append(kwargs.get("ontology_index"))
        return original(*args, **kwargs)

    monkeypatch.setattr(material_tiers, "preassessment_restrictions", restrict)
    draft = draft_for(case)
    assert draft["recommendation"] == "ready" and len(alcohol_reviews(draft)) == 1
    assert indexes and indexes[0] is not None
    assert all(index is indexes[0] for index in indexes)
