"""Task D: reproduce review inputs against seeded screening and receipt uploads."""
import copy
from types import SimpleNamespace

import pytest

from app import main as _m, models, ontology_seed, preassess_cases, preassess_materials as pm, screening
from app.db import SessionLocal
from app.routers import preassess_edition as pe
from test_preassess_edition import actors, client, create, documents, events, submit
from test_preassess_material_accuracy import case, document, projection
from test_preassess_workspace import detail, upload


def classify(name):
    return pm.classify_row({"name": name, "original_names": [name], "group": "product", "animal_source": False})


@pytest.mark.parametrize("name", [
    "변성알코올", "변성 알코올", "변성알콜", "무수알코올", "발효알코올", "특수 변성알코올",
    "곡물알코올", "식용알콜", "닭고기", "Chicken", "Poultry", "L-Cystine", "시스틴",
    "소고기 추출물", "쇠고기 분말", "Kolagen Hidrolisat", "Etanol 96%", "Alkohol Etil 95%",
    "Lemak Hewani Sapi", "양고기", "Lamb", "오리고기", "육류", "Meat", "육수", "Broth",
    "Elastin", "Suet", "Squalene", "E120", "E920", "E542", "E904", "Karmin", "Kasein", "Renet", "Enzim",
])
def test_d1_unregistered_animal_and_ethanol_names_require_certificate(name):
    assert classify(name)[2] == "certificate"


@pytest.mark.parametrize("required,category,severity,expected", [
    ([code], "additive", "medium", "certificate") for code in (
        "halal_cert", "halal_slaughter_cert", "halal_slaughter_certificate", "reformulation")
] + [
    ([], "animal_protein", "high", "certificate"),
    ([], "alcohol", "high", "certificate"),
    (["source_declaration"], "additive", "high", "source_documents"),
    (["source_declaration"], "animal_protein", "medium", "source_documents"),
])
def test_d1_uses_matched_uid_requirements_not_severity_alone(monkeypatch, required, category, severity, expected):
    item = SimpleNamespace(ingredient_uid="ing.review_probe", canonical_name="Review probe",
                           required_evidence=required, category=category, severity=severity)
    monkeypatch.setitem(screening._CACHE, "by_alias", {"review probe": item})
    monkeypatch.setattr(screening, "screen_merged", lambda name: {
        "matched_uid": item.ingredient_uid, "result": "NEEDS_EVIDENCE", "status": "mushbooh",
        "severity": severity, "decision_by": "ontology"})
    assert classify("Unregistered compound name")[2] == expected


@pytest.mark.parametrize("uid", sorted(ontology_seed._SOURCE_DOCUMENT_UIDS))
def test_d1_ten_source_document_ontology_items_stay_source_documents(uid):
    item = screening._by_uid(uid)
    assert item is not None and "halal_cert" not in item.required_evidence
    assert classify(item.canonical_name)[2] == "source_documents"


@pytest.mark.parametrize("name", [
    "페녹시에탄올", "페녹시에탄올 (Phenoxyethanol)", "2-페녹시에탄올", "부톡시에탄올", "2-아미노에탄올",
    "2-(4-Methyl-2-Nitroanilino) Ethanol", "2,4 Diaminophenoxy-Ethanol", "Indigo Carmine", "인디고카민",
    "Alcohol, Cetyl", "Alcohol, Benzyl", "Glycerin (non-animal)", "Glycerin (animal-free)",
    "비동물성 글리세린", "Vanilla Extract (ethanol-free)", "무에탄올 바닐라추출물",
    "돼지감자추출물", "돼지호박추출물", "코카민옥사이드", "글루카민", "우지녹차추출물",
])
def test_d3_nonrisk_names_and_negative_declarations_do_not_require_certificate(case, name):
    assert classify(name)[2] in {"source_documents", "none"}
    document(case, "materials.xlsx", [name], kind="material_list", text="Material list")
    check = pe._intake_check(*case, "ko")
    assert all("certificate_missing" not in row["reason_codes"] for row in check["materials"]["needs_confirmation"])
    assert not any(a["code"] == "material_evidence" and not a.get("evidence_type") for a in check["actions"])


@pytest.mark.parametrize("name", ["Benzyl Alcohol", "Isopropyl Alcohol", "Behenyl Alcohol", "Phenoxyethanol"])
def test_d4_301_non_ethanol_alcohols_are_exempt_on_receipt(case, name):
    assert screening.exempt_matches(name)
    assert screening.screen_merged(name)["decision_by"] == "kepkaban301"
    assert classify(name) == ("low_risk", ["low_risk_identity"], "none")
    document(case, "materials.xlsx", [name], kind="material_list", text="Material list")
    assert projection(case)["rows"][0]["evidence_tier"] == "none"
    assert not any(a["code"] == "material_evidence" for a in pe._intake_check(*case, "ko")["actions"])


@pytest.mark.parametrize("name", [
    "Soy peptone", "Soya peptone", "Soybean peptone", "대두 펩톤", "콩 펩톤", "Vegetable peptone",
    "Plant peptone", "식물성 펩톤", "Wheat peptone", "밀 펩톤", "Pea peptone", "완두 펩톤",
])
def test_d7_explicit_plant_peptones_require_source_documents(name):
    assert classify(name)[2] == "source_documents"


@pytest.mark.parametrize("name", [
    "Peptone", "펩톤", "Casein peptone", "Meat peptone", "Animal peptone", "Soy peptone + Meat peptone",
    "Soy peptone + Peptone", "Glycerin (non-animal) + Gelatin", "Vanilla Extract (ethanol-free) + Ethanol",
    "돼지감자추출물 + 돼지고기", "Indigo Carmine + Carmine", "Alcohol, Cetyl + Ethanol",
    "페녹시에탄올 + 에탄올", "Benzyl Alcohol + Ethanol", "Phenoxyethanol + Pork",
])
def test_d3_d7_exceptions_do_not_hide_separate_risky_ingredients(name):
    assert classify(name)[2] == "certificate"


def _material_case(client, actors, names, packaging=False):
    cid = create(client, actors)
    documents(cid)
    with SessionLocal() as db:
        db.add(models.DocumentAsset(case_id=cid, filename="materials.xlsx", doc_type="material_list",
            confidence=.99, text_full="Material list", fields={"material_names": names}))
        if packaging:
            db.add(models.DocumentAsset(case_id=cid, filename="packaging.xlsx", doc_type="material_list",
                confidence=.99, text_full="Material list", fields={"material_names": ["Glycerin coating"]}))
        db.commit()
    assert submit(client, actors, cid).status_code == 200
    return cid


def _parsed_upload(client, actors, cid, kind, filename, item=None):
    response, _ = upload(client, actors, cid, {**item, "doc_type": kind} if item else None,
                         doc_type=kind, filename=filename)
    assert response.status_code == 200, response.text
    did = response.json()["document_id"]
    with SessionLocal() as db:
        doc = db.get(models.DocumentAsset, did)
        doc.confidence = .99
        doc.text_full = "Manufacturer source document"
        doc.fields = {"source": "plant", "manufacturer": "Example"}
        if kind == "halal_certificate":
            doc.text_full = "Halal certificate\nProducts: Gelatin\nManufacturer: Example"
            doc.fields = {"cert_no": "HC-REWORK-01", "issuer": "KMF", "expiry_date": "2099-12-31"}
        db.commit()
    return did


@pytest.mark.parametrize("explicit", [False, True])
@pytest.mark.parametrize("rejected", [False, True])
def test_d5_resubmission_merges_prior_generic_and_new_source_documents(client, actors, explicit, rejected):
    cid = _material_case(client, actors, ["Glycerin", "Butylene Glycol"])

    def current():
        return next(i for i in detail(client, actors, cid)["supplement_items"]
                    if i.get("evidence_type") == "source_documents")

    did1 = _parsed_upload(client, actors, cid, "coa_msds", "Glycerin_MSDS.pdf")
    assert current()["document_ids"] == [did1]
    assert submit(client, actors, cid).status_code == 200
    previous = copy.deepcopy(events(cid, "pe.draft"))
    if rejected:
        with SessionLocal() as db:
            db.get(models.DocumentAsset, did1).review_status = "rejected"
            db.commit()
        assert current()["status"] == "recheck"
    did2 = _parsed_upload(client, actors, cid, "supplier_declaration", "BG_Declaration.pdf",
                          current() if explicit else None)
    assert set(current()["document_ids"]) == {did1, did2}
    assert current()["status"] == "submitted"
    assert submit(client, actors, cid).status_code == 200
    assert set(current()["document_ids"]) == {did1, did2}
    assert current()["status"] == "submitted"
    assert events(cid, "pe.draft")[:-1] == previous


@pytest.mark.parametrize("kind", ["halal_certificate", "origin_certificate"])
def test_d6_generic_document_is_reserved_for_dedicated_request(client, actors, kind):
    cid = _material_case(client, actors, ["Gelatin", "Glycerin"] if kind == "halal_certificate" else ["Glycerin"],
                         packaging=kind == "origin_certificate")
    did = _parsed_upload(client, actors, cid, kind, "Gelatin_Halal.pdf" if kind == "halal_certificate" else "Packaging_Origin.pdf")
    items = detail(client, actors, cid)["supplement_items"]
    source = next(i for i in items if i.get("evidence_type") == "source_documents")
    dedicated = next(i for i in items if i["code"] == "material_evidence" and i["doc_type"] == kind)
    assert dedicated["document_ids"] == [did] and dedicated["status"] == "submitted"
    assert source["document_ids"] == [] and source["status"] == "missing"
    assert sum(did in i["document_ids"] for i in items) == 1
