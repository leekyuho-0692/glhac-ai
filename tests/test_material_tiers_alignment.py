"""Main assessment uses the pre-assessment tiers and supplier expiry policy."""
import base64
from copy import deepcopy
from datetime import date
from pathlib import Path
import subprocess

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, event
from sqlalchemy.orm import Session

from app import cert_verify, doc_request, intake, material_tiers, models, ontology_seed, screening
from app import main, state_machine
from app.db import Base


@pytest.fixture
def db(monkeypatch):
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    with Session(engine) as session:
        ontology_seed.seed(session)
        monkeypatch.setattr(screening, "_CACHE", {})
        screening.load_ontology(session)
        yield session
    engine.dispose()


@pytest.fixture(scope="module")
def preassessment_classifier():
    source = subprocess.check_output(
        ["git", "show", "4d92cbe:app/preassess_materials.py"],
        cwd=Path(__file__).resolve().parents[1], text=True)
    # Load the merged branch classifier at 4d92cbe without importing receipt-only modules.
    classifier = ("import re\nimport unicodedata\nfrom app import intake, screening\n" +
                  source[source.index("_ALIASES ="):source.index("def source_group(")] +
                  source[source.index("_SOURCE_CHECK ="):source.index("def certificate_products(")])
    namespace = {}
    exec(compile(classifier, "4d92cbe:app/preassess_materials.py", "exec"), namespace)
    return namespace["classify_row"]


TIERS = [
    ("Sodium chloride", "none"), ("소듐벤조에이트", "none"),
    ("Hydrolyzed Collagen", "certificate"), ("Gelatin", "certificate"),
    ("Magnesium Stearate", "source_documents"), ("레몬추출물", "source_documents"),
    ("Unlisted ingredient QZX", "source_documents"),
    ("Soy peptone", "source_documents"), ("Peptone", "certificate"),
    ("Ethanol", "certificate"), ("Benzyl Alcohol", "none"),
    ("Carmine", "certificate"), ("Shellac", "certificate"),
]


@pytest.mark.parametrize("name,expected", TIERS)
def test_same_tiers_as_preassessment(db, preassessment_classifier, name, expected):
    row = {"name": name, "original_names": [name], "group": "product"}
    assert material_tiers.classify_row(row) == preassessment_classifier(row)
    assert material_tiers.classify_row(row)[2] == expected


@pytest.mark.parametrize("name", ["Sodium chloride", "Gelatin", "Soy peptone", "PE", "Unknown QZX"])
@pytest.mark.parametrize("extra", [
    {"group": "packaging"}, {"animal_source": True}, {"blocked": True},
    {"certificates": [{"document_id": "linked"}]},
    {"registered_assessments": [{"screen_result": "NEEDS_EVIDENCE", "source_known": False}]},
    {"original_names": ["Water", "Hydrolyzed Collagen"]},
])
def test_row_context_matches_preassessment(db, preassessment_classifier, name, extra):
    row = {"name": name, "original_names": [name], "group": "product", **extra}
    assert material_tiers.classify_row(deepcopy(row)) == preassessment_classifier(deepcopy(row))


def add_material(db, name, **fields):
    material = models.Material(case_id="tiers", name=name, **fields)
    screening.apply_screen(material)
    db.add(material)
    db.commit()
    return material


def test_unknown_is_requested_and_exempt_is_counted(db):
    unknown = add_material(db, "Unlisted ingredient QZX")
    assert unknown.matched_uid is None
    add_material(db, "Sodium chloride")
    add_material(db, "소듐벤조에이트")
    for all_materials in (False, True):
        sheet = doc_request.build_case_sheet(db, "tiers", unresolved_only=not all_materials)
        assert sheet["exempt"] == 2 and sheet["skipped"] == 0
        assert sheet["material_count"] == sheet["request_count"] == 1
        assert sheet["groups"][0]["code"] == "source_declaration"
        assert sheet["groups"][0]["materials"] == [{"key": unknown.material_id, "name": unknown.name}]


@pytest.mark.parametrize("result,requested", [(None, True), ("REVIEW", True),
    ("NEEDS_EVIDENCE", True), ("PASS", True), ("CLEARED", False)])
def test_unresolved_filter_includes_unmatched_and_unset_results(db, result, requested):
    material = add_material(db, "Unlisted ingredient QZX")
    material.screen_result = result
    db.commit()
    sheet = doc_request.build_case_sheet(db, "tiers")
    assert bool(sheet["request_count"]) is requested
    assert doc_request.build_case_sheet(db, "tiers", unresolved_only=False)["request_count"] == 1


def test_certificate_tier_keeps_other_ontology_requirements(db):
    material = add_material(db, "Gelatin")
    ontology = db.get(models.IngredientOntology, material.matched_uid)
    ontology.required_evidence = ["animal_source_declaration", "coa"]
    db.commit()
    sheet = doc_request.build_case_sheet(db, "tiers")
    assert {g["code"] for g in sheet["groups"]} == {"halal_cert", "animal_source_declaration", "coa"}


def certificate_doc(expiry):
    number = "ID00410000500391022"
    return {"doc_type": "halal_certificate", "review_status": "approved",
            "fields": {"cert_no": number, "issuer": "BPJPH", "expiry_date": expiry},
            "text_full": "HALAL CERTIFICATE\nCertificate No: " + number + "\nIssuer: BPJPH"}


@pytest.mark.parametrize("doc_type", ["supplier_declaration", "coa_msds", "halal_certificate"])
@pytest.mark.parametrize("result", ["NEEDS_EVIDENCE", "PASS"])
def test_submitted_source_evidence_is_not_requested_again(db, doc_type, result):
    material = add_material(db, "Unlisted ingredient QZX")
    material.screen_result = result
    doc = certificate_doc("2000-01-01") if doc_type == "halal_certificate" else {
        "doc_type": doc_type, "fields": {"source": "plant"},
        "text_full": "Manufacturer declaration: plant origin; no animal ingredients."}
    db.add(models.DocumentAsset(case_id="tiers", material_id=material.material_id,
        filename="evidence.txt", text_excerpt="Document cover page", **doc))
    db.commit()
    assert doc_request.build_case_sheet(db, "tiers")["request_count"] == 0
    assert "halal_certificate" in doc_request._accepted_doc_types("source_declaration")


def test_material_adapter_uses_real_packaging_source_assessment_and_links(db):
    material = add_material(db, "PE", mat_type="KEMASAN", source="animal", source_known=False)
    material.screen_result = "BLOCK"
    direct = models.DocumentAsset(case_id="tiers", material_id=material.material_id,
        filename="direct.txt", **certificate_doc(None))
    shared = models.DocumentAsset(case_id="tiers", filename="shared.txt", **certificate_doc("2000-01-01"))
    unrelated = models.DocumentAsset(case_id="other", filename="other.txt", **certificate_doc(None))
    db.add_all([direct, shared, unrelated])
    db.flush()
    db.add(models.MaterialEvidenceLink(case_id="tiers", material_id=material.material_id,
        document_id=shared.document_id, link_type="DIRECT"))
    db.commit()
    row = material_tiers.material_row(db, material)
    assert row["name"] == "PE" and row["original_names"] == ["PE"]
    assert row["group"] == "packaging" and row["animal_source"] and row["blocked"]
    assert row["registered_assessments"] == []
    assert {d["document_id"] for d in row["certificates"]} == {direct.document_id, shared.document_id}


@pytest.mark.parametrize("name,fields", [
    ("PE", {"mat_type": "packaging"}), ("PET", {"mat_type": "KEMASAN"}),
    ("PE", {"mat_type": "포장재"}),
    ("소듐벤조에이트", {"source": "synthetic"}),
    ("Sodium chloride", {"note": "정제염"}),
])
@pytest.mark.parametrize("result", [None, "NEEDS_EVIDENCE", "PASS"])
def test_saved_screen_does_not_short_circuit_packaging_or_301(db, name, fields, result):
    material = add_material(db, name, **fields)
    material.screen_result = result
    db.commit()
    assert material_tiers.material_row(db, material)["registered_assessments"] == []
    assert material_tiers.evidence_tier(db, material) == "none"
    for unresolved_only in (True, False):
        sheet = doc_request.build_case_sheet(db, "tiers", unresolved_only=unresolved_only)
        assert sheet["exempt"] == 1 and sheet["request_count"] == 0


@pytest.mark.parametrize("name,number,uid", [
    ("밀가루 개량제", "E920", "ing.l_cysteine"),
    ("보존제", "E1105", "ing.e1105"),
    ("응고제", "E441", "ing.gelatin"),
])
@pytest.mark.parametrize("keep_uid", [True, False])
def test_generic_names_keep_certificate_risks_from_e_numbers(db, name, number, uid, keep_uid):
    material = add_material(db, name, e_number=number)
    assert material.matched_uid == uid
    if not keep_uid:
        material.matched_uid = None
        db.commit()
    row = material_tiers.material_row(db, material)
    assert db.get(models.IngredientOntology, uid).canonical_name in row["original_names"]
    assert material_tiers.evidence_tier(db, material) == "certificate"
    sheet = doc_request.build_case_sheet(db, "tiers")
    assert "halal_cert" in {group["code"] for group in sheet["groups"]}


def test_matched_canonical_name_keeps_risk_without_evidence_metadata(db):
    item = db.get(models.IngredientOntology, "ing.gelatin")
    item.required_evidence = []
    material = models.Material(case_id="tiers", name="피막제 QZX", matched_uid=item.ingredient_uid,
                               screen_result="PASS", screen_status="halal")
    db.add(material)
    db.commit()
    assert item.canonical_name in material_tiers.material_row(db, material)["original_names"]
    assert material_tiers.evidence_tier(db, material) == "certificate"
    assert "halal_cert" in {g["code"] for g in doc_request.build_case_sheet(db, "tiers")["groups"]}


@pytest.mark.parametrize("name", ["Sodium chloride", "Unlisted ingredient QZX"])
def test_note_risk_requires_certificate_even_with_safe_name_or_receipt_link(db, name):
    material = add_material(db, name, note="소 젤라틴 코팅")
    material.screen_result = "PASS"
    material.screen_status = "halal"
    db.commit()
    for certificates in ({}, {material.material_id: [{"document_id": "linked"}]}):
        assert material_tiers.evidence_tier(db, material, certificates_by_material=certificates) == "certificate"
    assert "halal_cert" in {g["code"] for g in doc_request.build_case_sheet(db, "tiers")["groups"]}


@pytest.mark.parametrize("required", ["halal_cert", "halal_slaughter_cert", "reformulation"])
@pytest.mark.parametrize("lookup", ["matched_uid", "e_number"])
@pytest.mark.parametrize("cache", ["unloaded", "stale"])
def test_db_certificate_requirements_win_over_missing_or_stale_cache(db, monkeypatch, required, lookup, cache):
    item = models.IngredientOntology(ingredient_uid="ing.custom_qzx", canonical_name="Custom additive QZX",
        e_number="E9999", category="additive", default_status="halal", severity="low",
        required_evidence=[required, "coa"])
    db.add(item)
    identity = {"matched_uid": item.ingredient_uid} if lookup == "matched_uid" else {"e_number": "INS 9999"}
    material = models.Material(case_id="tiers", name="등록 상품 QZX", screen_result="PASS", **identity)
    db.add(material)
    db.commit()
    # The fixture cache predates the custom row; an unloaded cache is also valid.
    if cache == "unloaded":
        monkeypatch.setattr(screening, "_CACHE", {"by_e": {}, "by_alias": {}, "alias_tok": [], "negated": None})
    row = material_tiers.material_row(db, material)
    assert item.canonical_name in row["original_names"]
    assert material_tiers.evidence_tier(db, material) == "certificate"
    assert material_tiers.evidence_tier(db, material,
        certificates_by_material={material.material_id: [{"document_id": "linked"}]}) == "certificate"
    codes = {g["code"] for g in doc_request.build_case_sheet(db, "tiers")["groups"]}
    assert {"halal_cert", "coa"} <= codes
    assert "source_declaration" not in codes


def test_both_stored_ontology_identities_preserve_certificate_requirements(db):
    material = add_material(db, "첨가제 QZX", e_number="E1105")
    material.matched_uid = "ing.l_cysteine"
    db.get(models.IngredientOntology, "ing.e1105").required_evidence = ["halal_cert", "coa"]
    db.commit()
    row = material_tiers.material_row(db, material)
    assert {db.get(models.IngredientOntology, uid).canonical_name
            for uid in ("ing.l_cysteine", "ing.e1105")} <= set(row["original_names"])
    assert {"halal_cert", "coa", "source_declaration"} <= {
        g["code"] for g in doc_request.build_case_sheet(db, "tiers")["groups"]}


@pytest.mark.parametrize("uid,number", [
    (None, None), (" ", " "), ("missing", "E9995"), (" index.z ", None),
    (None, "INS 9996"), ("index.z", "E9996"), ("index.m", "E9996"),
    ("index.m", "E9997 / E9996"), ("missing", "E9997"),
    (None, "e9996 / E9996; INS 9997"),
])
def test_ontology_index_preserves_legacy_matches_rows_and_tiers(db, uid, number):
    # Shared/multiple E numbers and a separate UID must form an ordered union.
    for key, name, numbers, required in [
        ("index.z", "Indexed source QZX", "E9996 / E9997", ["coa", "source_declaration"]),
        ("index.a", "Indexed certificate QZX", "E9996", ["halal_cert", "coa"]),
        ("index.m", "Indexed UID QZX", None, ["source_declaration"]),
    ]:
        db.add(models.IngredientOntology(ingredient_uid=key, canonical_name=name,
            e_number=numbers, category="additive", default_status="halal", severity="low",
            required_evidence=required))
    db.flush()
    material = models.Material(material_id="indexed", case_id="tiers", name="Indexed material QZX",
                               matched_uid=uid, e_number=number, screen_result="PASS")
    expected = material_tiers.material_ontology(db, material)
    onto = db.query(models.IngredientOntology).all()
    for items in (onto, list(reversed(onto))):
        index = material_tiers.ontology_index(None, ontology=iter(items))
        assert material_tiers.material_ontology(None, material, ontology_index=index) == (
            material_tiers.material_ontology(None, material, ontology=items))
    index = material_tiers.ontology_index(None, ontology=onto)
    matches = material_tiers.material_ontology(None, material, ontology_index=index)
    assert matches == expected
    assert len(matches) == len({item.ingredient_uid for item in matches})
    for certificates in ({}, {"indexed": [{"document_id": "linked"}]}):
        assert material_tiers.material_row(None, material, certificates_by_material=certificates,
            ontology_index=index) == material_tiers.material_row(db, material,
                certificates_by_material=certificates)
        assert material_tiers.evidence_tier(None, material, certificates_by_material=certificates,
            ontology_index=index) == material_tiers.evidence_tier(db, material,
                certificates_by_material=certificates)
    empty_index = material_tiers.ontology_index(None, ontology=[])
    assert material_tiers.material_ontology(None, material, ontology_index=empty_index) == []
    assert material_tiers.material_row(None, material, certificates_by_material={},
        ontology_index=empty_index)["original_names"] == [material.name]


def test_ontology_index_parses_ontology_e_numbers_only_once(monkeypatch):
    items = [models.IngredientOntology(ingredient_uid="index.first", e_number="E9996 / E9997"),
             models.IngredientOntology(ingredient_uid="index.second", e_number="INS 9996")]
    material = models.Material(matched_uid="index.first", e_number="E9996")
    calls = []
    extract = screening.extract_e_numbers

    def counted_extract(text):
        calls.append(text)
        return extract(text)

    monkeypatch.setattr(screening, "extract_e_numbers", counted_extract)
    index = material_tiers.ontology_index(None, ontology=items)
    for _ in range(200):
        assert material_tiers.material_ontology(None, material, ontology_index=index) == items
    for item in items:
        assert calls.count(item.e_number) == 1


@pytest.mark.parametrize("consumer", ["evidence_tiers", "list_materials", "build_case_sheet"])
@pytest.mark.parametrize("size", [1, 200])
def test_material_batches_query_ontology_once(db, consumer, size):
    db.add(models.CaseApplication(case_id="tiers", org_id="org_batch", company_name="Ontology batch"))
    expected = {}
    for i in range(size):
        uid, number, mid = f"ing.batch_{i}", f"E{8000 + i}", f"batch_{i}"
        required = ["halal_cert"] if i % 3 == 0 else ["source_declaration"]
        db.add(models.IngredientOntology(ingredient_uid=uid, canonical_name=f"Batch additive QZX {i}",
            e_number=number, category="additive", default_status="halal", severity="low",
            required_evidence=required))
        # Distinct rows exercise both UID-only and E-number-only lookups.
        db.add(models.Material(material_id=mid, case_id="tiers", name=f"Batch material QZX {i}",
            matched_uid=uid if i % 2 else None, e_number=number if not i % 2 else None,
            screen_result="NEEDS_EVIDENCE"))
        expected[mid] = "certificate" if i % 3 == 0 else "source_documents"
    db.commit()
    # The identity map must not hide per-material UID queries.
    db.expunge_all()
    materials = db.query(models.Material).filter_by(case_id="tiers").all()
    queries = []

    def count_ontology_queries(conn, cursor, statement, parameters, context, executemany):
        if statement.lstrip().upper().startswith("SELECT") and "ingredient_ontology" in statement.lower():
            queries.append(statement)

    engine = db.get_bind()
    event.listen(engine, "before_cursor_execute", count_ontology_queries)
    try:
        if consumer == "evidence_tiers":
            assert material_tiers.evidence_tiers(db, iter(materials)) == expected
        elif consumer == "list_materials":
            rows = main.list_materials("tiers", lang="ko", user=None, db=db)
            assert {row["material_id"]: row["evidence_tier"] for row in rows} == expected
        else:
            sheet = doc_request.build_case_sheet(db, "tiers")
            assert sheet["material_count"] == sheet["request_count"] == size
            assert sheet["exempt"] == 0
            codes = {"certificate": "halal_cert", "source_documents": "source_declaration"}
            assert {group["code"]: {item["key"] for item in group["materials"]}
                    for group in sheet["groups"]} == {
                codes[tier]: {mid for mid, value in expected.items() if value == tier}
                for tier in set(expected.values())}
    finally:
        event.remove(engine, "before_cursor_execute", count_ontology_queries)
    assert len(queries) == 1, f"{consumer}, {size} materials: {len(queries)} ontology queries"


@pytest.mark.parametrize("tier", ["source_documents", "none"])
def test_request_sheet_never_overwrites_db_halal_cert_requirement(db, monkeypatch, tier):
    add_material(db, "보존제", e_number="E1105")
    monkeypatch.setattr(material_tiers, "evidence_tier", lambda *args, **kwargs: tier)
    sheet = doc_request.build_case_sheet(db, "tiers")
    assert sheet["exempt"] == 0
    assert "halal_cert" in {g["code"] for g in sheet["groups"]}


@pytest.mark.parametrize("name,fields", [
    ("Butylene Glycol", {}), ("부틸렌글라이콜", {}),
    ("Unlisted ingredient QZX", {"source": "plant"}),
    ("Unlisted ingredient QZX", {"source": "mineral"}),
    ("Unlisted ingredient QZX", {"source": "unknown", "source_known": False}),
])
def test_pass_without_evidence_still_requests_source_documents(db, name, fields):
    material = add_material(db, name, **fields)
    material.screen_result = "PASS"  # Includes legacy rows saved before the 301 switch.
    db.commit()
    assert not material.evidence_provided
    assert material_tiers.evidence_tier(db, material) == "source_documents"
    sheet = doc_request.build_case_sheet(db, "tiers")
    assert sheet["request_count"] == sheet["material_count"] == 1
    assert sheet["groups"][0]["code"] == "source_declaration"
    assert sheet["groups"][0]["materials"] == [{"key": material.material_id, "name": name}]


@pytest.mark.parametrize("change", [
    {"fields": {"_cert_not_valid": "void"}}, {"fields": {"_counts_as_evidence": False}},
    {"filename": "VOID halal certificate.txt"}, {"text_excerpt": "DRAFT"},
    {"text_full": "HALAL CERTIFICATE\nVOID"},
    {"fields": {"cert_no": None}, "text_full": "HALAL CERTIFICATE\nIssuer: BPJPH"},
    {"fields": {"issuer": None}, "text_full": "HALAL CERTIFICATE\nCertificate No: ID00410000500391022"},
    {"fields": {"issuer": " "}},
    {"fields": {"cert_no": "OTHER-123456"}},
    {"review_status": "rejected"}, {"review_status": "rework"},
])
@pytest.mark.parametrize("binding", ["material_id", "DIRECT"])
def test_ineligible_certificate_never_exempts_or_satisfies_material(db, change, binding):
    material = add_material(db, "Unlisted ingredient QZX")
    material.screen_result = "PASS"
    values = {"filename": "certificate.txt", **certificate_doc("2000-01-01"), "review_status": "pending"}
    for key, value in change.items():
        values[key] = {**values[key], **value} if key == "fields" else value
    doc = models.DocumentAsset(case_id="tiers",
        material_id=material.material_id if binding == "material_id" else None, **values)
    db.add(doc)
    db.flush()
    if binding == "DIRECT":
        db.add(models.MaterialEvidenceLink(case_id="tiers", material_id=material.material_id,
            document_id=doc.document_id, link_type="DIRECT"))
    db.commit()
    assert material_tiers.case_certificates(db, "tiers") == {}
    assert material_tiers.evidence_tier(db, material) == "source_documents"
    for unresolved_only in (True, False):
        sheet = doc_request.build_case_sheet(db, "tiers", unresolved_only=unresolved_only)
        assert sheet["exempt"] == 0 and sheet["request_count"] == 1
        assert sheet["groups"][0]["code"] == "source_declaration"


@pytest.mark.parametrize("link_type,expected", [("DIRECT", "none"), ("INDIRECT", "none"),
                                              ("INFERRED", "source_documents")])
def test_certificate_links_preserve_binding_type_in_cached_and_db_paths(db, link_type, expected):
    material = add_material(db, "Unlisted ingredient QZX")
    material.screen_result = "PASS"
    doc = models.DocumentAsset(case_id="tiers", filename="certificate.txt", **certificate_doc("2000-01-01"))
    db.add(doc)
    db.flush()
    db.add(models.MaterialEvidenceLink(case_id="tiers", material_id=material.material_id,
        document_id=doc.document_id, link_type=link_type))
    db.commit()
    for links in (None, {doc.document_id: {material.material_id: link_type}}):
        certificates = material_tiers.case_certificates(db, "tiers", links_by_doc=links)
        assert material_tiers.evidence_tier(db, material, certificates_by_material=certificates) == expected
    sheet = doc_request.build_case_sheet(db, "tiers")
    assert sheet["exempt"] == int(expected == "none")
    assert sheet["request_count"] == int(expected == "source_documents")


@pytest.mark.parametrize("expiry", ["2000-01-01", None, "not-a-date"])
@pytest.mark.parametrize("review_status", ["pending", "approved"])
def test_eligible_receipt_link_does_not_require_expiry_or_approval(db, expiry, review_status):
    material = add_material(db, "Unlisted ingredient QZX")
    values = {**certificate_doc(expiry), "review_status": review_status}
    values["text_full"] += "\nBPJPH"
    db.add(models.DocumentAsset(case_id="tiers", material_id=material.material_id,
        filename="certificate.txt", **values))
    db.commit()
    assert material_tiers.evidence_tier(db, material) == "none"
    sheet = doc_request.build_case_sheet(db, "tiers")
    assert sheet["exempt"] == 1 and sheet["request_count"] == 0


def test_certificate_facts_keep_preassessment_multiline_number_and_issuer_fallback(db):
    material = add_material(db, "Unlisted ingredient QZX")
    doc = models.DocumentAsset(case_id="tiers", material_id=material.material_id,
        filename="certificate.txt", doc_type="halal_certificate", fields={},
        text_full="HALAL CERTIFICATE\nCertificate Number\nNomor Sertifikat\nID00410000500391022\n"
                  "BADAN PENYELENGGARA JAMINAN PRODUK HALAL")
    db.add(doc)
    db.commit()
    facts = material_tiers.case_certificates(db, "tiers")[material.material_id][0]
    assert facts["number"] == "ID00410000500391022" and facts["issuer"] == "BPJPH"


@pytest.mark.parametrize("name", [
    "향료 (동물 유래 성분 무첨가)", "향료 (동물 성분 불포함)", "향료 (동물 유래 미함유)",
    "Flavor (not containing alcohol)", "Flavor (is not containing alcohol)",
    "Flavor (does not\ncontain alcohol)", "Flavor (are not\ncontaining alcohol)",
])
def test_expanded_negation_matches_preassessment_and_requests_only_origin(db, preassessment_classifier, name):
    row = {"name": name, "original_names": [name], "group": "product"}
    assert material_tiers.classify_row(row) == preassessment_classifier(row)
    material = add_material(db, name)
    assert material_tiers.evidence_tier(db, material) == "source_documents"
    assert {g["code"] for g in doc_request.build_case_sheet(db, "tiers")["groups"]} == {"source_declaration"}


@pytest.mark.parametrize("name", [
    "Flavor (not containing alcohol); gelatin", "Flavor (not free from ethanol)",
    "향료 (동물 유래 성분 무첨가); 소 젤라틴 코팅",
])
def test_expanded_negation_keeps_separate_risks_and_double_negation(db, preassessment_classifier, name):
    row = {"name": name, "original_names": [name], "group": "product"}
    assert preassessment_classifier(row)[2] == "certificate"
    material = add_material(db, name)
    assert material_tiers.evidence_tier(db, material) == "certificate"


@pytest.mark.parametrize("expiry", ["2000-01-01", None, "not-a-date"])
def test_supplier_certificate_expiry_does_not_block_evidence(db, monkeypatch, expiry):
    monkeypatch.setenv("GLHAC_CERT_VERIFY", "strict")
    doc = certificate_doc(expiry)
    doc["text_full"] += "\nBPJPH"
    number = doc["fields"]["cert_no"]
    assert cert_verify.certificate_evidence_issues(doc) == []
    result = cert_verify.verify(number, [doc], today=date(2100, 1, 1))
    assert result["verdict"] == "VERIFIED" and cert_verify.promotes(result)
    assert result["expiry"] == (expiry if expiry == "2000-01-01" else None)
    screened = screening.screen_merged("Gelatin", cert_no=number, docs=[doc])
    assert screened["cert_promoted"] and screened["result"] == "CLEARED"
    material = add_material(db, "Gelatin")
    asset = models.DocumentAsset(case_id="tiers", material_id=material.material_id,
        filename="certificate.txt", content_b64=base64.b64encode(doc["text_full"].encode()).decode(), **doc)
    db.add(asset)
    db.flush()
    db.add(models.WorkflowEvent(case_id="tiers", action="documents.review", actor_type="auditor",
        payload={"document_id": asset.document_id, "review_status": "approved",
                 "material_scope": [state_machine.material_identity(material)]}))
    db.commit()
    assert state_machine.approved_material_evidence(db, material, today=date(2100, 1, 1))
    assert not {r["code"] for r in main._problem_document_reasons(asset)} & {"CERT_EXPIRED", "CERT_EXPIRY_UNKNOWN"}
    asset.fields = {**asset.fields, "_missing_fields": ["expiry_date"]}
    assert not main._problem_document_reasons(asset)


@pytest.mark.parametrize("change,issue", [
    ({"text_excerpt": "DRAFT"}, "invalid_status"),
    ({"fields": {"cert_no": "OTHER-123456"}}, "identifier"),
    ({"review_status": "rejected"}, "unapproved"),
    ({"fields": {"_ocr_error": "CORRUPT"}}, "unreadable"),
    ({"fields": {"_verify": {"verdict": "warn"}}}, "verification"),
])
def test_non_expiry_certificate_issues_are_preserved(change, issue):
    doc = certificate_doc("2000-01-01")
    doc["review_status"] = "pending"
    for key, value in change.items():
        doc[key] = {**doc[key], **value} if key == "fields" else value
    assert issue in cert_verify.certificate_evidence_issues(doc)
    assert not cert_verify.promotes(cert_verify.verify("ID00410000500391022", [doc]))


def test_supplier_parser_does_not_require_expiry():
    body = "HALAL CERTIFICATE\nCertificate No: ID00410000500391022\nIssuer: BPJPH"
    parsed = intake._parsed_result({"doc_type": "halal_certificate", "fields": {}, "confidence": 1.0}, body)
    assert "expiry_date" not in parsed["fields"].get("_missing_fields", [])


def test_material_api_returns_tiers_for_list_and_detail():
    with TestClient(main.app) as client:
        login = client.post("/auth/login", json={"username": "applicant1", "password": "pw"})
        headers = {"Authorization": "Bearer " + login.json()["token"]}
        case = client.post("/cases", headers=headers, json={"company_name": "Tier alignment"})
        cid = case.json()["case_id"]
        expected = {}
        for name, tier in TIERS[:7]:
            response = client.post(f"/cases/{cid}/materials", headers=headers, json={"name": name})
            assert response.status_code == 200, response.text
            assert response.json()["evidence_tier"] == tier
            expected[response.json()["material_id"]] = tier
        response = client.get(f"/cases/{cid}/materials", headers=headers)
        assert {row["material_id"]: row["evidence_tier"] for row in response.json()} == expected
        for path in (f"/cases/{cid}/matrix", f"/cases/{cid}/export.json"):
            response = client.get(path, headers=headers)
            assert response.status_code == 200, response.text
            assert {row["material_id"]: row["evidence_tier"] for row in response.json()["materials"]} == expected
        response = client.get("/orgs/materials/catalog", headers=headers)
        assert response.status_code == 200, response.text
        assert {row["name"]: row["evidence_tier"] for row in response.json()["items"]} == dict(TIERS[:7])
        for mid, tier in expected.items():
            response = client.get(f"/materials/{mid}/auditor-note", headers=headers)
            assert response.status_code == 200, response.text
            assert response.json()["evidence_tier"] == tier
