"""Port d045ccc restrictions to the main app; preserve evidence and auditor policy.

The pre edition's quick-check/mail/PDF tests are adapted to the main app's
pathway assessor and API. The source's 219 review-2 name cases are unchanged.
"""

import pytest as _merge_pytest

@_merge_pytest.fixture(autouse=True)
def _merge_edition_mode(monkeypatch):
    monkeypatch.delenv("GLHAC_EDITION", raising=False)

import json
from pathlib import Path
import subprocess
from types import ModuleType, SimpleNamespace

import pytest
from sqlalchemy import event

from app import intake, material_tiers, models, ontology_seed, screening, state_machine
from app.db import SessionLocal
from test_material_hotfix import http, new_case, offline


PASS = ["젤라틴, 닭햄", "소고기", "알수없는원료xyz", "Blood", "Dog-derived material",
        "무알코올", "무알코올 맥주", "맥주효모", "와인식초", "포크레인", "돼지감자",
        "non-alcoholic beer", "alcohol-free wine", "beer yeast", "wine vinegar",
        "Benzyl Alcohol", "세틸알코올", "Triethanolamine", "no pork or lard"]
RESTRICT = ["베이컨", "포크엑기스", "소주", "에탄올", "삼겹살", "돈피", "라드",
            "돼지젤라틴", "알코올", "음용 알코올", "vodka", "babi", "tuak",
            "복합조미료(정제수, 포크엑기스)", "소스(소주, 정제수)",
            "무알코올 맥주, 베이컨", "와인식초, 소주", "not alcohol-free beer"]
BASIC_EXAMPLES = [(raw, "ready") for raw in PASS] + [(raw, "supplement") for raw in RESTRICT]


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
FIRST_REVIEW_EXAMPLES = [
    pytest.param(raw, verdict, id=f"{issue}-{verdict}-{raw}")
    for issue, restricted, safe in (
        ("1", COMPOUND_RESTRICTED, COMPOUND_SAFE),
        ("2", KOREAN_RESTRICTED, KOREAN_SAFE),
        ("3", HOMONYM_RESTRICTED, HOMONYM_SAFE),
    ) for verdict, names in (("supplement", restricted), ("ready", safe)) for raw in names
]


RESTRICTED = [
    "원료 (알코올)", "소스 (알코올)", "향료 (알코올)", "추출물 (알콜)", "가공식품 (알코올)",
    "Sauce (Alcohol)", "Flavor (Alcohol)", "Vanilla Extract (Alcohol)", "Water (Alcohol)",
    "혼합물(1,3-Butylene Glycol; 소스 (알코올))", "소스(알코올)", "Sauce (Alcohol, Water)",
    "synthetic alcohol", "potable alcohol", "drinking alcohol", "beverage alcohol", "food alcohol",
    "extraction alcohol", "cane alcohol", "plant alcohol", "bio alcohol", "pure alcohol", "neutral alcohol",
    "from alcohol", "contains alcohol", "added alcohol", "residual alcohol", "derived from alcohol",
    "곡물발효알코올", "사탕수수발효알코올", "식물성발효알코올", "무수변성알코올",
    "무수변성에탄올", "곡물발효에탄올", "곡물 발효 알코올", "무수 변성 에탄올",
    "알코올함유", "알코올 함유", "알코올성분", "알코올추출물", "변성알코올함유", "변성알코올40호",
    "알콜함유", "알코올첨가", "알코올원료", "사케", "사케향", "사케추출물",
    "Novelmodifier Alcohol", "Novelmodifier (Alcohol)", "Novelmodifier Alkohol", "Novelmodifier (Alkohol)",
    "새수식어알코올", "새수식어 (알코올)", "새수식어알콜", "새수식어 (알콜)",
    "X alcohol", "X (alcohol)", "메틸알코올", "기타물질알콜", "공업용 알코올",
    "Benzyl (Alcohol), Sauce (Alcohol)", "혼합물(벤질알코올; 소스 (알코올))",
    "Unknown-Benzyl Alcohol", "Unknownbenzyl Alcohol", "Benzyl Alcoholic beverage",
    "Benzil Alkohol, Alkohol", "Setil Alkohol, ethanol", "벤질알코올, 알코올함유",
    "Chicken ham, pork", "Turkey ham, Ham", "Beef ham, lard", "맥주 건조효모, 맥주",
    "Lanolin Alcohol", "Octyldodecyl Alcohol", "Batyl Alcohol", "Caprylic Alcohol",
    "지방알코올", "라놀린 알코올",
    "not non-alcoholic", "non-alcoholic, Alcohol",
]
PREFIXES = [
    ("Benzyl", "Benzil", "벤질"), ("Cetyl", "Setil", "세틸"),
    ("Stearyl", "Stearil", "스테아릴"), ("Cetearyl", "Setearil", "세테아릴"),
    ("Lauryl", "Lauril", "라우릴"), ("Myristyl", "Miristil", "미리스틸"),
    ("Behenyl", "Behenil", "베헤닐"), ("Oleyl", "Oleil", "올레일"),
    ("Isostearyl", "Isostearil", "이소스테아릴"), ("Phenethyl", "Fenetil", "페네틸"),
    ("Isopropyl", "Isopropil", "이소프로필"), ("Polyvinyl", "Polivinil", "폴리비닐"),
]
WHITELIST = [name for en, ind, ko in PREFIXES
             for name in (f"{en} Alcohol", f"{en} (Alcohol)", f"{ind} Alkohol", f"{ind} (Alkohol)",
                          ko + "알코올", ko + "알콜", ko + " (알코올)", ko + " (알콜)")]
SAFE = [*WHITELIST, "Phenyl Ethyl Alcohol", "Fenil Etil Alkohol", "Phenyl Ethyl (Alcohol)",
    "Fenil Etil (Alkohol)", "Benzyl(Alcohol)", "Benzil(Alkohol)", "벤질(알코올)",
    "벤질알코올함유", "벤질 알코올2%", "Benzyl-Alcohol", "Benzyl Alcohol 99%",
    "무알코올", "무알코올 맥주", "알코올 프리", "non-alcoholic beer", "alcohol-free wine",
    "non-alcoholic", "non alcoholic", "nonalcoholic",
    "맥주효모", "맥주 건조효모", "건조효모", "beer dried yeast", "와인식초", "wine vinegar",
    "Chicken ham", "Turkey ham", "Beef ham", "포크레인", "그라햄", "돼지감자",
    "페녹시에탄올", "부톡시에탄올", "아미노에탄올", "에탄올아민", "트리에탄올아민",
    "Phenoxyethanol", "Butoxyethanol", "Aminoethanol", "Triethanolamine", "Fatty Alcohol", "fatty alcohols",
]
REVIEW2_EXAMPLES = [(name, "supplement") for name in RESTRICTED] + [(name, "ready") for name in SAFE]


def restrictions(name):
    return material_tiers.preassessment_restrictions(None, SimpleNamespace(
        name=name, note="", matched_uid=None, e_number=None))


@pytest.mark.parametrize("raw,expected", BASIC_EXAMPLES + FIRST_REVIEW_EXAMPLES + REVIEW2_EXAMPLES)
def test_imported_names_in_shared_detector_intake_and_evidence(raw, expected):
    restricted = expected == "supplement"
    matches = restrictions(raw)
    assert bool(matches) is restricted
    assert bool(restrictions(intake._material_scan_text(raw))) is restricted
    assert len(matches) == len({r["uid"] for r in matches})
    if restricted:
        assert any(screening.risk_evidence(raw, r["uid"]) for r in matches)
    else:
        for uid in ("ing.ethanol", "ing.ethanol_beverage"):
            assert screening.risk_evidence(raw, uid) == []


@pytest.mark.parametrize("raw", RESTRICTED)
def test_review2_restrictions_reach_main_pathway_assessment(raw):
    with SessionLocal() as db:
        case = models.CaseApplication(company_name="Restriction port", org_id="org_demo")
        db.add(case)
        db.flush()
        material = models.Material(case_id=case.case_id, name=raw)
        screening.apply_screen(material)
        db.add(material)
        db.flush()
        blockers = state_machine.assess_pathway(db, case)["preassessment_blockers"]
        assert len(blockers) == 1 and blockers[0]["material_id"] == material.material_id


@pytest.mark.parametrize("name", [
    "Nicotinyl Alcohol Tartrate", "4-Methoxybenzyl Alcohol", "4-Methylbenzyl Alcohol", "Patchouli Alcohol",
    "Beta.-Caryophyllene Alcohol", "2-Cyclohexylethyl Alcohol", "Alcohols, C6-10, Ethoxylated Propoxylated",
    "Alcohols, C8-10-Iso-, C9-Rich", "Dihydro Cuminyl Alcohol", "Isodecyl Alcohol", "P-Hydroxybenzyl Alcohol",
    "Furfuryl Alcohol", "Cinnamyl Alcohol", "4-Isopropylbenzyl Alcohol", "Anisyl Alcohol", "Allyl Alcohol",
    "Isobutyl Alcohol", "Normal Buthyl Alcohol", "2,4-Dichlorobenzyl Alcohol", "Dichlorobenzyl Alcohol",
    "Arachidyl Alcohol", "C9-15 Fluoroalcohol Phosphate",
])
def test_additional_chemical_names_are_existing_kepkaban_entries(name):
    rows = json.loads((Path(__file__).parents[1] / "app/data/kepkaban301.json").read_text())
    assert any(row["section"] == "f" and name in (row.get("name_id"), row.get("name_en")) for row in rows)
    assert restrictions(name) == []
    assert not screening.risk_evidence(name, "ing.ethanol")
    assert restrictions(name + "; Alcohol")
    assert screening.risk_evidence(name + "; Alcohol", "ing.ethanol")
    if name.endswith(" Alcohol"):
        parenthesized = name.removesuffix(" Alcohol") + " (Alcohol)"
        assert restrictions(parenthesized) == []


@pytest.mark.parametrize("name", ["Benzil Alkohol", "Setil Alkohol", "Benzyl Alcohol"])
@pytest.mark.parametrize("extra", [
    {"source": "synthetic"}, {"source": "plant"}, {"note": "supplier detail"},
    {"docs": [SimpleNamespace()]}, {"source_known": False},
])
def test_context_does_not_promote_non_ethanol_alkohol_to_a_beverage(name, extra):
    result = screening.screen_merged(name, **extra)
    assert result["matched_uid"] != "ing.ethanol_beverage"
    assert result["result"] != "BLOCK" and result["status"] != "haram"
    if name == "Benzyl Alcohol":
        assert result["status"] == "mushbooh" and result["decision_by"] == "ontology"
    else:
        assert screening.screen_merged(name + "; Alkohol", **extra)["matched_uid"] == "ing.ethanol_beverage"


@pytest.mark.parametrize("raw,uid,expected_calls,detected", [
    ("wine", "ing.ethanol_beverage", [False], True),
    ("Alkohol", "ing.ethanol_beverage", [False, True], True),
    ("Benzil Alkohol", "ing.ethanol_beverage", [False, True], False),
    ("Alcohol", "ing.ethanol", [True], True),
    ("L a r d", "ing.lard", [False], True),
])
def test_evidence_only_builds_generic_alcohol_keys_when_reached(monkeypatch, raw, uid, expected_calls, detected):
    original, calls = screening._name_keys, []
    def keys(text, *, ethanol_aliases=False):
        calls.append(ethanol_aliases)
        return original(text, ethanol_aliases=ethanol_aliases)
    monkeypatch.setattr(screening, "_name_keys", keys)
    assert screening.risk_evidence(raw, uid) == ([raw] if detected else [])
    assert calls == expected_calls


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


REPRESENTATIVE = [(name, True) for name in (
    "소스 (알코올)", "Sauce (Alcohol)", "contains alcohol", "곡물발효알코올",
    "사케향", "돈피젤라틴", "레드와인", "삼겹살시즈닝",
)] + [(name, False) for name in (
    "벤질알코올", "Benzyl Alcohol", "Benzil Alkohol", "세틸알코올", "무알코올",
    "맥주효모", "와인식초", "Chicken ham", "젤라틴", "닭햄", "포크레인", "그라햄밀가루", "정제수",
)]


@pytest.mark.parametrize("name,restricted", REPRESENTATIVE)
def test_representative_21_in_main_api_without_changing_evidence_tiers(http, name, restricted):
    client, headers = http
    cid = new_case(client, headers)
    response = client.post(f"/cases/{cid}/materials", headers=headers["applicant1"], json={"name": name})
    assert response.status_code == 200, response.text
    before = client.get(f"/cases/{cid}/document-requests?all_materials=true", headers=headers["applicant1"]).json()
    with SessionLocal() as db:
        material = db.query(models.Material).filter_by(case_id=cid).one()
        assert bool(material_tiers.preassessment_restrictions(db, material)) is restricted
        if name in ("Chicken ham", "젤라틴", "닭햄"):
            assert material_tiers.evidence_tier(db, material) == "certificate"
        db.get(models.CaseApplication, cid).status = "pathway_determination"
        db.commit()
    response = client.post(f"/cases/{cid}/pathway/confirm", headers=headers["admin"], json={"pathway": "reguler"})
    assert response.status_code == 200, response.text
    result = response.json()
    assert result["next_state"] == ("supplementation_required" if restricted else "consultant_review")
    assert bool(result["assessment"]["preassessment_blockers"]) is restricted
    after = client.get(f"/cases/{cid}/document-requests?all_materials=true", headers=headers["applicant1"]).json()
    assert before["groups"] == after["groups"]


@pytest.mark.parametrize("raw,uid,detected", [
    ("L a r d", "ing.lard", True), ("P.O.R.K", "ing.pork", True),
    ("A l c o h o l", "ing.ethanol", True), ("알코올2%", "ing.ethanol", True),
    ("Alkohol", "ing.ethanol_beverage", True),
    ("no L a r d", "ing.lard", False), ("P.O.R.K-free", "ing.pork", False),
    ("Benzyl Alcohol", "ing.ethanol", False), ("벤질알코올", "ing.ethanol", False),
    ("Benzil Alkohol", "ing.ethanol_beverage", False),
])
def test_document_risk_evidence_uses_detector_normalization(raw, uid, detected):
    assert screening.risk_evidence(raw, uid) == ([raw] if detected else [])
    hits = {h["uid"] for h in screening.screen_text(raw)["ontology_hits"]}
    assert (uid in hits) is detected


@pytest.mark.parametrize("identity", ["uid", "e_number", "note"])
def test_stored_identity_or_note_cannot_be_hidden_by_safe_name(identity):
    with SessionLocal() as db:
        extra = {"matched_uid": "ing.pork"} if identity == "uid" else (
            {"e_number": "E9999"} if identity == "e_number" else {"note": "contains pork extract"})
        if identity == "e_number":
            pork = db.get(models.IngredientOntology, "ing.pork")
            pork.e_number = "E9999"
            db.flush()
        material = models.Material(name="Water", source_known=True, screen_result="PASS", **extra)
        for index in (None, material_tiers.ontology_index(db)):
            assert "ing.pork" in {r["uid"] for r in material_tiers.preassessment_restrictions(
                db, material, ontology_index=index)}


def test_main_pathway_queries_ontology_once_for_registered_e_numbers():
    with SessionLocal() as db:
        case = models.CaseApplication(company_name="Ontology index", org_id="org_demo")
        db.add(case)
        db.flush()
        db.get(models.IngredientOntology, "ing.pork").e_number = "E9999"
        for i in range(3):
            db.add(models.Material(case_id=case.case_id, name=f"Water {i}", e_number="E9999"))
        db.flush()
        selects = []

        def capture(conn, cursor, statement, parameters, context, executemany):
            if statement.lstrip().upper().startswith("SELECT") and "ingredient_ontology" in statement.lower():
                selects.append(statement)

        event.listen(db.bind, "before_cursor_execute", capture)
        try:
            result = state_machine.assess_pathway(db, case)
            assert len(result["preassessment_blockers"]) == 3
            assert len(selects) == 1
        finally:
            event.remove(db.bind, "before_cursor_execute", capture)


@pytest.mark.parametrize("name,tier,result", [
    ("Sodium chloride", "none", "PASS"), ("Gelatin", "certificate", "NEEDS_EVIDENCE"),
    ("Unlisted ingredient QZX", "source_documents", "NEEDS_EVIDENCE"), ("Blood", "certificate", "BLOCK"),
])
def test_main_evidence_and_non_pork_screening_remain_independent(name, tier, result):
    assert restrictions(name) == []
    assert screening.screen_merged(name)["result"] == result
    assert material_tiers.classify_row({"name": name, "original_names": [name], "group": "product"})[2] == tier


@pytest.mark.parametrize("name", [
    "Lanolin Alcohol", "Octyldodecyl Alcohol", "Batyl Alcohol", "Caprylic Alcohol",
    "Novelmodifier Alcohol", "Novelmodifier (Alcohol)", "지방알코올", "라놀린 알코올",
    "새수식어알콜", "공업용 알코올",
] + [prefix + space + alcohol for prefix in ("메틸", "기타물질")
     for space in ("", " ") for alcohol in ("알코올", "알콜")])
def test_reviewed_expectations_for_unlisted_alcohol_modifiers(name):
    # These names are outside the explicit whitelist. Request evidence without
    # asserting that an unknown chemical has been established to be ethanol.
    assert restrictions(name)
    assert material_tiers.classify_row({"name": name, "original_names": [name], "group": "product"})[2] == "certificate"


def test_vinegar_does_not_mask_separately_declared_crude_alcohol():
    assert {"ing.vinegar", "ing.ethanol"} <= set(dict(screening.scan_text("Vinegar crude alcohol")))


@pytest.mark.parametrize("text", [
    "Ingredients: Water, Alcohol, Benzyl Benzoate",
    "Water, Alcohol, Cetyl Palmitate",
    "Water, Alcohol, Fatty Acids",
    "Ingredients: Water, Alcohol, Cetyl Palmitate",
    "Ingredients: Water, Alcohol, Fatty Acids",
    "전성분: 정제수, 알코올, 벤질 벤조에이트",
    "Alcohol, Fatty Acids",
    "알코올, 벤질 벤조에이트",
    "Alcohol, Cetyl, Stearyl Alcohol",
    "Alcohol, Benzyl Benzoate, Cetyl Alcohol",
    "Water, Alcohol, Cetyl",
    "Alcohol, Benzyl (Benzoate)",
    "Water, Alcohol, Benzyl",
    "Alcohol, Cetyl (Palmitate)",
    "Alcohol, Cetyl (2.5% ethanol)",
])
def test_review_comma_list_keeps_separate_ethanol(text):
    for scanned in (text, intake._material_scan_text(text)):
        assert "ing.ethanol" in dict(screening.scan_text(scanned))
        result = screening.screen_merged(scanned)
        assert result["matched_uid"] == "ing.ethanol"
        assert (result["status"], result["severity"]) == ("mushbooh", "high")
        scan = screening.screen_text(scanned)
        assert "ing.ethanol" in {hit["uid"] for hit in scan["ontology_hits"]}
        if "Alcohol" in text:
            assert scan["keyword_risk"] in ("medium", "high")
        assert "ing.ethanol" in {hit["uid"] for hit in restrictions(scanned)}
    assert screening.risk_evidence(text, "ing.ethanol") == [text]
    assert material_tiers._certificate_name_risk(text)
    row = {"name": text, "original_names": [text], "group": "product"}
    assert material_tiers.classify_row(row)[2] == "certificate"
    fields = {}
    intake._scan_tail(fields, text, risks_only=True)
    assert "ing.ethanol" in {hit["uid"] for hit in fields["_tail_screening"]["risk_hits"]}


@pytest.mark.parametrize("text", [
    "Alcohol, Cetyl", "(Alcohol, Cetyl)", "[Alcohol, Cetyl]", "Alcohol, Cetyl; Water",
    "Alcohol, Cetyl / Water", "Alcohol, Cetyl + Water", "Alcohol, Cetyl 2.5%",
    "Alcohol, Cetyl (2.5%)", "Water; Alcohol, Cetyl", "Water / Alcohol, Cetyl",
    "Water + Alcohol, Cetyl", "Water\nAlcohol, Cetyl",
])
def test_review_single_inverted_chemical_stays_non_ethanol(text):
    assert "ing.ethanol" not in dict(screening.scan_text(text))
    assert screening.risk_evidence(text, "ing.ethanol") == []
    assert restrictions(text) == []
    assert material_tiers.classify_row({"name": text, "original_names": [text], "group": "product"})[2] != "certificate"
    scan = screening.screen_text(intake._material_scan_text(text))
    assert "ing.ethanol" not in {hit["uid"] for hit in scan["ontology_hits"]}
    assert scan["keyword_risk"] == "low"


@pytest.mark.parametrize("text", ["no Benzyl Alcohol ethanol", "no Alcohol, Cetyl + Alcohol"])
def test_review_chemical_item_boundary_stops_negation_spreading(text):
    # Moving chemical disambiguation ahead of punctuation must not make a
    # preceding "no" apply to the next, separately named ethanol ingredient.
    assert "ing.ethanol" in dict(screening.scan_text(text))
    assert screening.risk_evidence(text, "ing.ethanol") == [text]
    assert screening.screen_text(text)["keyword_risk"] == "medium"
    assert "ing.ethanol" in {hit["uid"] for hit in restrictions(text)}


@pytest.mark.parametrize("text", [
    "Turkey", "Turkey ham", "Duck", "Duck ham", "Mutton", "Mutton ham", "Lamb", "Lamb ham",
])
def test_review_non_pork_species_keeps_main_assessment_certificate(text):
    result = screening.screen_merged(text)
    assert (result["result"], result["status"], result["severity"]) == ("NEEDS_EVIDENCE", "mushbooh", "high")
    assert screening.analyze_text_risk(text) == "high"
    scan = screening.screen_text(text)
    assert (scan["keyword_risk"], scan["verdict"]) == ("high", "high")
    assert "ing.pork" not in dict(screening.scan_text(text))
    assert screening.risk_evidence(text, "ing.pork") == []
    assert restrictions(text) == []
    assert material_tiers._SOURCE_CHECK.search(text)
    row = {"name": text, "original_names": [text], "group": "product"}
    assert material_tiers.classify_row(row)[2] == "certificate"


@pytest.mark.parametrize("text", ["Turkey ham", "Duck ham", "Mutton ham", "Lamb ham"])
def test_review_non_pork_ham_passes_pathway_with_certificate_request(http, text):
    client, headers = http
    cid = new_case(client, headers)
    response = client.post(f"/cases/{cid}/materials", headers=headers["applicant1"], json={"name": text})
    assert response.status_code == 200, response.text
    with SessionLocal() as db:
        material = db.query(models.Material).filter_by(case_id=cid).one()
        assert material_tiers.evidence_tier(db, material) == "certificate"
        assert material_tiers.preassessment_restrictions(db, material) == []
        db.get(models.CaseApplication, cid).status = "pathway_determination"
        db.commit()
    before = client.get(f"/cases/{cid}/document-requests?all_materials=true", headers=headers["applicant1"]).json()
    response = client.post(f"/cases/{cid}/pathway/confirm", headers=headers["admin"], json={"pathway": "reguler"})
    assert response.status_code == 200, response.text
    assert response.json()["next_state"] == "consultant_review"
    assert response.json()["assessment"]["preassessment_blockers"] == []
    after = client.get(f"/cases/{cid}/document-requests?all_materials=true", headers=headers["applicant1"]).json()
    assert before["groups"] == after["groups"]


@pytest.mark.parametrize("chemical", ["Phenyl\nEthyl Alcohol", "Alcohol,\nCetyl"])
@pytest.mark.parametrize("newline", ["\n", "\r\n"])
def test_review_chemical_mask_preserves_line_offsets(chemical, newline):
    text = ("Ingredients:\n" + chemical + "\nWater\nAlcohol\n").replace("\n", newline)
    scanned = intake._material_scan_text(text)
    assert len(scanned) == len(text)
    assert [(i, ch) for i, ch in enumerate(scanned) if ch in "\r\n"] == [
        (i, ch) for i, ch in enumerate(text) if ch in "\r\n"]
    first, second = chemical.splitlines()
    assert scanned.splitlines()[1:3] == [";" + " " * (len(first) - 1), " " * len(second)]
    assert scanned.splitlines()[-2:] == ["Water", "Alcohol"]
    assert screening.risk_evidence(scanned, "ing.ethanol") == ["Alcohol"]
    assert "ing.ethanol" in dict(screening.scan_text(scanned))


@pytest.mark.parametrize("chemical", [
    "Benzyl–Alcohol", "4–Methoxybenzyl Alcohol", "Ｂｅｎｚｙｌ Ａｌｃｏｈｏｌ",
    "４－Ｍｅｔｈｏｘｙｂｅｎｚｙｌ Ａｌｃｏｈｏｌ",
])
def test_review_unicode_document_chemical_mask_agrees_with_detector(chemical):
    text = "Ingredients:\n" + chemical + "\nWater"
    for scanned in (text, intake._material_scan_text(text)):
        scan = screening.screen_text(scanned)
        assert scan["keyword_risk"] == "low"
        assert "ing.ethanol" not in {hit["uid"] for hit in scan["ontology_hits"]}
        mixed = screening.screen_text(scanned + "\nAlcohol")
        assert mixed["keyword_risk"] == "medium"
        assert "ing.ethanol" in {hit["uid"] for hit in mixed["ontology_hits"]}
    fields = {}
    intake._scan_tail(fields, text)
    assert fields["_tail_screening"]["keyword_risk"] == "low"


@pytest.mark.parametrize("phrase", [
    "개업연월일", "개 업 일", "개 업 년 월 일", "roll stock", "ROLL STOCK", "Probability", "probability",
])
def test_review_pre_context_phrases_agree_in_scan_and_evidence(phrase):
    scan = screening.screen_text(phrase)
    assert scan["ontology_hits"] == []
    assert scan["haram_hits"] == []
    assert scan["keyword_risk"] == "low"
    assert screening.risk_evidence(phrase, "ing.pork") == []
    for material, uid in (("pork", "ing.pork"), ("Alcohol", "ing.ethanol")):
        text = phrase + "; " + material
        assert uid in {hit["uid"] for hit in screening.screen_text(text)["ontology_hits"]}
        assert screening.risk_evidence(text, uid) == [text]
    exclusions = screening.screen_text(phrase + "\npork")["context_exclusions"]
    assert all(item["evidence"] == phrase and item["disposition"] == "context_excluded" for item in exclusions)


@pytest.mark.parametrize("text,canonical,uid,risk", [
    ("ta11ow", "tallow", "ing.tallow", "high"),
    ("ge1atin", "gelatin", "ing.gelatin", "high"),
    ("co11agen", "collagen", "ing.collagen", "high"),
    ("ethano1", "ethanol", "ing.ethanol", "medium"),
    ("a1cohol", "alcohol", "ing.ethanol", "medium"),
    ("1ard", "lard", "ing.lard", "high"),
])
def test_review2_document_preserves_both_one_confusable_variants(text, canonical, uid, risk):
    assert canonical in screening._name_keys(text)
    for raw in (text, "Benzyl Alcohol; " + text, "Ｂｅｎｚｙｌ Ａｌｃｏｈｏｌ; " + text):
        for scanned in (raw, intake._material_scan_text(raw)):
            result = screening.screen_text(scanned)
            assert result["keyword_risk"] == risk
            assert result["verdict"] == risk
            hit = next(hit for hit in result["ontology_hits"] if hit["uid"] == uid)
            assert hit["severity"] == "high"
        fields = {}
        intake._scan_tail(fields, raw, risks_only=True)
        assert uid in {hit["uid"] for hit in fields["_tail_screening"]["risk_hits"]}


@pytest.mark.parametrize("text,uid,risk", [
    ("no Benzyl Alcohol pork", "ing.pork", "high"),
    ("no Benzyl Alcohol ethanol", "ing.ethanol", "medium"),
    ("without Cetyl Alcohol lard", "ing.lard", "high"),
    ("no Probability pork", "ing.pork", "high"),
    ("no Probability ethanol", "ing.ethanol", "medium"),
    ("no roll stock lard", "ing.lard", "high"),
    ("without 개업연월일 pork", "ing.pork", "high"),
    ("no Benzyl Alcohol Probability pork", "ing.pork", "high"),
])
def test_review2_mask_boundaries_keep_separate_risks(text, uid, risk):
    masked = intake._material_scan_text(text)
    assert len(masked) == len(text)
    for scanned in (text, masked):
        result = screening.screen_text(scanned)
        assert result["keyword_risk"] == risk
        assert result["verdict"] == risk
        assert uid in {hit["uid"] for hit in result["ontology_hits"]}
        assert screening.risk_evidence(scanned, uid) == [scanned]
        if uid != "ing.ethanol":
            assert uid in {hit["uid"] for hit in result["haram_hits"]}
        assert uid in {hit["uid"] for hit in restrictions(scanned)}
    fields = {}
    intake._scan_tail(fields, text, risks_only=True)
    assert fields["_tail_screening"]["keyword_risk"] == risk
    assert uid in {hit["uid"] for hit in fields["_tail_screening"]["risk_hits"]}


@pytest.mark.parametrize("text", ["no pork", "no ethanol", "without lard", "no pork or lard"])
def test_review2_explicit_negations_still_apply(text):
    assert restrictions(text) == []
    assert screening.screen_text(intake._material_scan_text(text))["keyword_risk"] == "low"


@pytest.mark.parametrize("prefix,suffix", [
    ("페녹시", "에탄올"), ("부톡시", "에탄올"), ("아미노", "에탄올"),
    ("모노", "에탄올아민"), ("디", "에탄올아민"), ("트리", "에탄올아민"),
])
@pytest.mark.parametrize("separator", ["", " ", "\t"])
def test_review2_korean_derivative_spacing_keeps_separate_ethanol(prefix, suffix, separator):
    chemical = prefix + separator + suffix
    for scanned in (chemical, intake._material_scan_text(chemical)):
        assert "ing.ethanol" not in dict(screening.scan_text(scanned))
        assert screening.risk_evidence(scanned, "ing.ethanol") == []
        assert screening.screen_text(scanned)["keyword_risk"] == "low"
        assert restrictions(scanned) == []
    assert not material_tiers._certificate_name_risk(chemical)
    mixed = chemical + "; 에탄올"
    assert "ing.ethanol" in dict(screening.scan_text(mixed))
    assert screening.risk_evidence(mixed, "ing.ethanol") == [mixed]
    assert "ing.ethanol" in {hit["uid"] for hit in restrictions(mixed)}
    assert material_tiers._certificate_name_risk(mixed)
    fields = {}
    intake._scan_tail(fields, mixed, risks_only=True)
    assert "ing.ethanol" in {hit["uid"] for hit in fields["_tail_screening"]["risk_hits"]}


@pytest.fixture(scope="module")
def production_screening(fresh_db_per_module):
    """Execute the production detector without checking out or changing files."""
    root = Path(__file__).resolve().parents[1]
    source = subprocess.check_output(
        ["git", "show", "8e84d8d:app/screening.py"], cwd=root, text=True)
    module = ModuleType("app.screening_8e84d8d")
    # Relative imports and catalogue reads use the app's existing resources.
    module.__file__ = screening.__file__
    exec(compile(source, "8e84d8d:app/screening.py", "exec"), module.__dict__)
    with SessionLocal() as db:
        module.load_ontology(db)
    return module


@pytest.mark.parametrize("text", [
    "ta11ow", "ge1atin", "co11agen", "ethano1", "a1cohol", "1ard", "lard", "pork", "bacon",
    "Duck ham", "Mutton ham", "Lamb ham", "no Benzyl Alcohol pork", "no Benzyl Alcohol ethanol",
    "without Cetyl Alcohol lard", "no Probability pork",
])
@pytest.mark.parametrize("entrypoint", ["analyze_text_risk", "screen_text", "screen_merged"])
def test_review2_no_risk_regression_from_production_8e84d8d(production_screening, text, entrypoint):
    rank = {"low": 0, "medium": 1, "high": 2}
    previous = getattr(production_screening, entrypoint)(text)
    current = getattr(screening, entrypoint)(text)
    if entrypoint == "analyze_text_risk":
        assert rank[current] >= rank[previous]
    elif entrypoint == "screen_text":
        for field in ("keyword_risk", "verdict"):
            assert rank[current[field]] >= rank[previous[field]], field
    else:
        for field in ("v1_risk", "severity"):
            assert rank[current[field]] >= rank[previous[field]], field
    # Named non-pork ham is intentionally not classified as pork, but must
    # retain production's high risk and the main assessment's certificate.
    if text in {"Duck ham", "Mutton ham", "Lamb ham"}:
        result = screening.screen_merged(text)
        assert (result["result"], result["status"], result["severity"]) == ("NEEDS_EVIDENCE", "mushbooh", "high")
        assert material_tiers.classify_row({"name": text, "original_names": [text], "group": "product"})[2] == "certificate"
    elif entrypoint == "screen_text":
        previous_risks = {hit["uid"] for hit in previous["ontology_hits"]
                          if hit["severity"] == "high" or hit["status"] == "haram"}
        current_risks = {hit["uid"] for hit in current["ontology_hits"]
                         if hit["severity"] == "high" or hit["status"] == "haram"}
        assert previous_risks <= current_risks
        assert {hit["uid"] for hit in previous["haram_hits"]} <= {hit["uid"] for hit in current["haram_hits"]}
    elif entrypoint == "screen_merged":
        status_rank = {"halal": 0, "mushbooh": 1, "haram": 2}
        assert status_rank[current["status"]] >= status_rank[previous["status"]]
        if previous["status"] == "haram":
            assert current["result"] == "BLOCK"
