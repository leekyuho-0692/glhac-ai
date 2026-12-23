"""Evidence requirements reach new and existing ontology databases."""

import pytest as _merge_pytest

@_merge_pytest.fixture(autouse=True)
def _merge_edition_mode(monkeypatch):
    monkeypatch.delenv("GLHAC_EDITION", raising=False)

import copy
import json
from pathlib import Path

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from app import doc_request, models, ontology_seed
from app.db import Base


ADDITIVE_UIDS = ["ing." + name for name in (
    "e304", "e306", "e430", "e431", "e432", "e433", "e434", "e435", "e436", "e442", "e445",
    "e472a", "e472b", "e472c", "e472e", "e474", "e475", "e476", "e477", "e482", "e483",
    "e492", "e570b", "e572", "e627", "e628", "e630", "e632", "e633", "e634")]
UIDS = ["ing." + name for name in ("taurine", "l_carnitine", "vitamin_premix", "vitamin_fatsoluble",
    "processed_oil", "milk_protein", "compound_premix", "polishing_agent", "e473", "calcium_lactate_brand")] + ADDITIVE_UIDS


@pytest.fixture
def database(request, monkeypatch):
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    with Session(engine) as db:
        with monkeypatch.context() as patch:
            if getattr(request, "param", "json") == "fallback":
                patch.setattr("os.path.exists", lambda path: False)
            ontology_seed.seed(db)
        yield db
    engine.dispose()


@pytest.mark.parametrize("uid", UIDS)
def test_doc_request_requires_source_and_composition_without_halal_cert(database, uid):
    db = database
    item = db.get(models.IngredientOntology, uid)
    fallback = next(r for r in ontology_seed.ONTOLOGY if r["ingredient_uid"] == uid)
    assert "halal_cert" not in fallback["required_evidence"]
    assert "halal_cert" not in item.required_evidence and "source_declaration" in item.required_evidence
    if uid in ADDITIVE_UIDS:
        assert item.required_evidence == fallback["required_evidence"] == ["source_declaration"]
    db.add(models.Material(case_id="tier-case", name=item.canonical_name, matched_uid=uid, screen_result="NEEDS_EVIDENCE"))
    db.commit()
    for lang in ("ko", "en", "id"):
        sheet = doc_request.build_case_sheet(db, "tier-case", lang=lang)
        # Source tier requests one alternative origin document, including premixes.
        assert {g["code"] for g in sheet["groups"]} == {"source_declaration"}
        source = next(g for g in sheet["groups"] if g["code"] == "source_declaration")
        assert "halal_certificate" in {d["doc_type"] for d in source["accepted_doc_types"]}
    if uid in ("ing.vitamin_premix", "ing.vitamin_fatsoluble", "ing.compound_premix"):
        assert "composition_breakdown" in item.required_evidence


@pytest.mark.parametrize("database", ["json", "fallback"], indirect=True)
@pytest.mark.parametrize("uid,expected", [
    ("ing.l_cysteine", ["source_declaration", "halal_cert"]),
    ("ing.carmine", ["source_declaration"]),
    ("ing.shellac", ["source_declaration"]),
])
def test_l_cysteine_and_insect_doc_request_requirements(database, uid, expected):
    item = database.get(models.IngredientOntology, uid)
    assert item.required_evidence == expected
    database.add(models.Material(case_id="cysteine-insect-case", name=item.canonical_name,
                                 matched_uid=uid, screen_result="NEEDS_EVIDENCE"))
    database.commit()
    for lang in ("ko", "en", "id"):
        sheet = doc_request.build_case_sheet(database, "cysteine-insect-case", lang=lang)
        # The aligned risk classifier also requires certificates for insect derivatives.
        assert {group["code"] for group in sheet["groups"]} == set(expected) | {"halal_cert"}


@pytest.mark.parametrize("cysteine_evidence,expected_evidence", [
    (["source_declaration", "coa"], ["source_declaration", "coa", "halal_cert"]),
    (["source_declaration", "halal_cert", "coa"], ["source_declaration", "halal_cert", "coa"]),
    ([], ["halal_cert"]),
    (None, ["halal_cert"]),
])
def test_seed_sync_is_idempotent_and_preserves_other_requirements_and_columns(
        database, cysteine_evidence, expected_evidence):
    db = database
    for uid in [*UIDS, "ing.l_cysteine"]:
        item = db.get(models.IngredientOntology, uid)
        if uid == "ing.l_cysteine":
            item.required_evidence = copy.deepcopy(cysteine_evidence)
        else:
            item.required_evidence = [*item.required_evidence, "halal_cert", "coa"]
        item.canonical_name = "Local " + uid
        item.default_status = "custom"
        item.aliases = {**item.aliases, "local": ["custom " + uid]}
    db.commit()
    before = {item.ingredient_uid: {col.name: copy.deepcopy(getattr(item, col.name))
                                   for col in models.IngredientOntology.__table__.columns}
              for item in db.query(models.IngredientOntology).all()}
    for _ in range(2):
        assert ontology_seed.seed(db) == 0
        db.expire_all()
        for uid in before:
            item = db.get(models.IngredientOntology, uid)
            after = {col.name: getattr(item, col.name) for col in models.IngredientOntology.__table__.columns}
            expected = copy.deepcopy(before[uid])
            if uid in UIDS:
                expected["required_evidence"] = [c for c in expected["required_evidence"] if c != "halal_cert"]
            elif uid == "ing.l_cysteine":
                expected["required_evidence"] = expected_evidence
            assert after == expected


@pytest.mark.parametrize("uid", ["ing.e1105", "ing.e921", "ing.gelatin"])
def test_high_risk_additives_still_request_halal_cert(database, uid):
    item = database.get(models.IngredientOntology, uid)
    assert "halal_cert" in item.required_evidence
    database.add(models.Material(case_id="high-risk-case", name=item.canonical_name,
                                 matched_uid=uid, screen_result="NEEDS_EVIDENCE"))
    database.commit()
    sheet = doc_request.build_case_sheet(database, "high-risk-case")
    assert "halal_cert" in {group["code"] for group in sheet["groups"]}


@pytest.mark.parametrize("uid", ["ing.carmine", "ing.shellac", "ing.l_cysteine"])
def test_existing_high_risk_cert_requirements_are_preserved(database, uid):
    # A certificate required by an existing DB must never be removed by J1.
    item = database.get(models.IngredientOntology, uid)
    item.required_evidence = ["source_declaration", "halal_cert", "coa"]
    database.add(models.Material(case_id="existing-high-risk", name=item.canonical_name,
                                 matched_uid=uid, screen_result="NEEDS_EVIDENCE"))
    database.commit()
    before = {col.name: copy.deepcopy(getattr(item, col.name))
              for col in models.IngredientOntology.__table__.columns}
    for _ in range(2):
        assert ontology_seed.seed(database) == 0
        database.expire_all()
        assert {col.name: getattr(item, col.name)
                for col in models.IngredientOntology.__table__.columns} == before
        sheet = doc_request.build_case_sheet(database, "existing-high-risk")
        assert "halal_cert" in {group["code"] for group in sheet["groups"]}


@pytest.mark.parametrize("name,e_number", [
    ("Magnesium stearate", "E570b"), ("Magnesium stearate", "E572"),
    ("Polysorbate 80", None), ("E471", None), ("E472a", None), ("E472e", None),
])
def test_screened_additive_requests_only_source_document(database, monkeypatch, name, e_number):
    from app import screening

    monkeypatch.setattr(screening, "_CACHE", {})
    screening.load_ontology(database)
    material = models.Material(case_id="screened-tier-case", name=name, e_number=e_number)
    result = screening.apply_screen(material)
    assert result["result"] == "NEEDS_EVIDENCE"
    assert result["required_evidence"] == ["source_declaration"]
    database.add(material)
    database.commit()
    sheet = doc_request.build_case_sheet(database, "screened-tier-case")
    assert {group["code"] for group in sheet["groups"]} == {"source_declaration"}


def test_catalogue_overlay_changes_only_selected_evidence_and_fallback_matches(monkeypatch):
    rows = json.loads(Path(ontology_seed.__file__).with_name("ontology_data.json").read_text())
    loaded = ontology_seed._load_ontology()
    assert len(rows) == len(loaded)
    for original, updated in zip(rows, loaded):
        expected = copy.deepcopy(original)
        if original["ingredient_uid"] in UIDS:
            expected["required_evidence"] = [c for c in expected["required_evidence"] if c != "halal_cert"]
        assert updated == expected
    monkeypatch.setattr("os.path.exists", lambda path: False)
    fallback = {r["ingredient_uid"]: r for r in ontology_seed._load_ontology()}
    for uid in UIDS:
        assert "halal_cert" not in fallback[uid]["required_evidence"]
