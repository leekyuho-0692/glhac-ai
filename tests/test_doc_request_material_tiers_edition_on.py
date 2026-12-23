"""Evidence requirements reach new and existing ontology databases."""

import pytest as _merge_pytest

@_merge_pytest.fixture(autouse=True)
def _merge_edition_mode(monkeypatch):
    monkeypatch.setenv("GLHAC_EDITION", "preassess")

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
        assert {g["code"] for g in sheet["groups"]} == set(item.required_evidence)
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
        assert {group["code"] for group in sheet["groups"]} == set(expected)


