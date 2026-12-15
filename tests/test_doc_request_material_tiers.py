"""Source-document requirements reach new and existing ontology databases."""
import copy
import json
from pathlib import Path

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from app import doc_request, models, ontology_seed
from app.db import Base


UIDS = ["ing." + name for name in ("taurine", "l_carnitine", "vitamin_premix", "vitamin_fatsoluble",
    "processed_oil", "milk_protein", "compound_premix", "polishing_agent", "e473", "calcium_lactate_brand")]


@pytest.fixture
def database():
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    with Session(engine) as db:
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
    db.add(models.Material(case_id="tier-case", name=item.canonical_name, matched_uid=uid, screen_result="NEEDS_EVIDENCE"))
    db.commit()
    for lang in ("ko", "en", "id"):
        sheet = doc_request.build_case_sheet(db, "tier-case", lang=lang)
        assert {g["code"] for g in sheet["groups"]} == set(item.required_evidence)
        source = next(g for g in sheet["groups"] if g["code"] == "source_declaration")
        assert "halal_certificate" in {d["doc_type"] for d in source["accepted_doc_types"]}
    if uid in ("ing.vitamin_premix", "ing.vitamin_fatsoluble", "ing.compound_premix"):
        assert "composition_breakdown" in item.required_evidence


def test_seed_sync_is_idempotent_and_preserves_other_requirements_and_columns(database):
    db = database
    for uid in UIDS:
        item = db.get(models.IngredientOntology, uid)
        item.required_evidence = [*item.required_evidence, "halal_cert", "coa"]
        item.canonical_name = "Local " + uid
        item.default_status = "custom"
        item.aliases = {**item.aliases, "local": ["custom " + uid]}
    high_risk = ("ing.gelatin", "ing.collagen", "ing.gelatin_capsule", "ing.tallow")
    before_high = {uid: copy.deepcopy(db.get(models.IngredientOntology, uid).required_evidence) for uid in high_risk}
    db.commit()
    before = {uid: {col.name: copy.deepcopy(getattr(db.get(models.IngredientOntology, uid), col.name))
                    for col in models.IngredientOntology.__table__.columns} for uid in UIDS}
    for _ in range(2):
        assert ontology_seed.seed(db) == 0
        db.expire_all()
        for uid in UIDS:
            item = db.get(models.IngredientOntology, uid)
            after = {col.name: getattr(item, col.name) for col in models.IngredientOntology.__table__.columns}
            assert after == {**before[uid], "required_evidence": [c for c in before[uid]["required_evidence"] if c != "halal_cert"]}
        assert {uid: db.get(models.IngredientOntology, uid).required_evidence for uid in high_risk} == before_high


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
