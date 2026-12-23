"""Main-edition review fixes: item boundaries, Turkey evidence and line offsets."""
from pathlib import Path
import subprocess
from types import ModuleType, SimpleNamespace

import pytest

from app import main as _m
from app import intake, material_tiers, models, preassess_materials as pm
from app import preassess_quick_check as qc, screening
from app.db import SessionLocal
from app.routers import preassess_edition as pe
from test_preassess_edition import actors, client, create, documents, events, finalize_body, submit
from test_preassess_material_accuracy import case, document


COMMA_LISTS = [
    "Ingredients: Water, Alcohol, Benzyl Benzoate",
    "Water, Alcohol, Cetyl Palmitate",
    "Water, Alcohol, Fatty Acids",
    "전성분: 정제수, 알코올, 벤질 벤조에이트",
    "Ingredients: Water, Alcohol, Cetyl Palmitate",
    "Ingredients: Water, Alcohol, Fatty Acids",
    "Alcohol, Fatty Acids",
    "알코올, 벤질 벤조에이트",
    "Alcohol, Cetyl, Stearyl Alcohol",
    "Alcohol, Benzyl Benzoate, Cetyl Alcohol",
    "Water, Alcohol, Cetyl",
    "Alcohol, Benzyl (Benzoate)",
    "Water, Alcohol, Benzyl",
    "Alcohol, Cetyl (Palmitate)",
    "Alcohol, Cetyl (2.5% ethanol)",
]


def restrictions(text):
    return material_tiers.preassessment_restrictions(None, SimpleNamespace(
        name=text, note="", matched_uid=None, e_number=None))


@pytest.mark.parametrize("text", COMMA_LISTS)
def test_comma_list_keeps_separate_ethanol(text):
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
    assert pm._certificate_name_risk(text)
    assert pm.classify_row({"name": text, "original_names": [text], "group": "product"})[2] == "certificate"
    fields = {}
    intake._scan_tail(fields, text, risks_only=True)
    assert "ing.ethanol" in {hit["uid"] for hit in fields["_tail_screening"]["risk_hits"]}


@pytest.mark.parametrize("text", [
    "Alcohol, Cetyl", "(Alcohol, Cetyl)", "[Alcohol, Cetyl]", "Alcohol, Cetyl; Water",
    "Alcohol, Cetyl / Water", "Alcohol, Cetyl + Water", "Alcohol, Cetyl 2.5%",
    "Alcohol, Cetyl (2.5%)", "Water; Alcohol, Cetyl", "Water / Alcohol, Cetyl",
    "Water + Alcohol, Cetyl", "Water\nAlcohol, Cetyl",
])
def test_single_inverted_chemical_stays_non_ethanol(text):
    assert "ing.ethanol" not in dict(screening.scan_text(text))
    assert screening.risk_evidence(text, "ing.ethanol") == []
    assert restrictions(text) == []
    assert pm.classify_row({"name": text, "original_names": [text], "group": "product"})[2] != "certificate"
    scan = screening.screen_text(intake._material_scan_text(text))
    assert "ing.ethanol" not in {hit["uid"] for hit in scan["ontology_hits"]}
    assert scan["keyword_risk"] == "low"


@pytest.mark.parametrize("text", ["no Benzyl Alcohol ethanol", "no Alcohol, Cetyl + Alcohol"])
def test_chemical_item_boundary_stops_negation_spreading(text):
    assert "ing.ethanol" in dict(screening.scan_text(text))
    assert screening.risk_evidence(text, "ing.ethanol") == [text]
    assert screening.screen_text(text)["keyword_risk"] == "medium"
    assert "ing.ethanol" in {hit["uid"] for hit in restrictions(text)}


@pytest.mark.parametrize("text", [
    "Turkey", "Turkey ham", "Duck", "Duck ham", "Mutton", "Mutton ham", "Lamb", "Lamb ham",
])
def test_non_pork_species_keeps_main_assessment_certificate(text):
    result = screening.screen_merged(text)
    assert (result["result"], result["status"], result["severity"]) == ("NEEDS_EVIDENCE", "mushbooh", "high")
    assert screening.analyze_text_risk(text) == "high"
    scan = screening.screen_text(text)
    assert (scan["keyword_risk"], scan["verdict"]) == ("high", "high")
    assert "ing.pork" not in dict(screening.scan_text(text))
    assert screening.risk_evidence(text, "ing.pork") == []
    assert restrictions(text) == []
    assert pm._SOURCE_CHECK.search(text)
    assert pm.classify_row({"name": text, "original_names": [text], "group": "product"})[2] == "certificate"


@pytest.mark.parametrize("text", ["Turkey ham", "Duck ham", "Mutton ham", "Lamb ham"])
def test_non_pork_ham_draft_and_quick_check_pass_with_certificate_request(case, text):
    document(case, "materials.txt", [text], text="Ingredients: " + text, kind="material_list")
    draft = pe._build_draft(*case, pe._documents(case[0], case[1].case_id))
    assert draft["recommendation"] == draft["sections"]["materials"]["verdict"] == "ready"
    row, = draft["sections"]["materials"]["confirmation_needed"]
    assert row["preassessment_verdict"] == "ready"
    assert row["evidence_tier"] == "certificate"
    result = qc.analyze(text)
    assert result["recommendation"] == "ready"
    assert result["counts"]["certificate"] == 1
    assert result["rows"][0]["restrictions"] == []


@pytest.mark.parametrize("chemical", ["Phenyl\nEthyl Alcohol", "Alcohol,\nCetyl"])
@pytest.mark.parametrize("newline", ["\n", "\r\n"])
def test_chemical_mask_preserves_line_offsets(chemical, newline):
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
def test_unicode_document_chemical_mask_agrees_with_detector(chemical):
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


@pytest.mark.parametrize("text,expected", [(text, "supplement") for text in COMMA_LISTS[:4]]
                         + [("Alcohol, Cetyl", "ready")])
def test_comma_cases_reach_preassessment_draft(case, text, expected):
    document(case, "materials.txt", [text], text=text, kind="material_list")
    draft = pe._build_draft(*case, pe._documents(case[0], case[1].case_id))
    assert draft["recommendation"] == draft["sections"]["materials"]["verdict"] == expected
    row, = draft["sections"]["materials"]["confirmation_needed"]
    assert row["preassessment_verdict"] == expected
    assert (row["evidence_tier"] == "certificate") == (expected == "supplement")


@pytest.mark.parametrize("text,proposal,final", [
    ("Turkey ham", "ready", "supplement"),
    (COMMA_LISTS[0], "supplement", "ready"),
])
def test_staff_keeps_final_authority(client, actors, text, proposal, final):
    cid = create(client, actors)
    documents(cid)
    with SessionLocal() as db:
        db.add(models.Material(case_id=cid, name=text, source_known=False, screen_result="NEEDS_EVIDENCE"))
        db.commit()
    assert submit(client, actors, cid).status_code == 200
    assert events(cid, "pe.draft")[-1]["recommendation"] == proposal
    response = client.post(f"/pe/cases/{cid}/finalize", headers=actors["admin"]["headers"],
        json=finalize_body(final, note="Staff reviewed original evidence",
                           doc_request_items=[{"doc_type": "material_list"}]))
    assert response.status_code == 200, response.text
    detail = client.get(f"/pe/cases/{cid}", headers=actors["applicant"]["headers"]).json()
    assert detail["status"] == final and detail["result"]["verdict"] == final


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
    assert not pm._certificate_name_risk(chemical)
    mixed = chemical + "; 에탄올"
    assert "ing.ethanol" in dict(screening.scan_text(mixed))
    assert screening.risk_evidence(mixed, "ing.ethanol") == [mixed]
    assert "ing.ethanol" in {hit["uid"] for hit in restrictions(mixed)}
    assert pm._certificate_name_risk(mixed)
    fields = {}
    intake._scan_tail(fields, mixed, risks_only=True)
    assert "ing.ethanol" in {hit["uid"] for hit in fields["_tail_screening"]["risk_hits"]}


@pytest.fixture(scope="module")
def production_screening(fresh_db_per_module):
    """Execute the production detector without checking out or changing files."""
    root = Path(__file__).resolve().parents[1]
    source = subprocess.check_output(
        ["git", "show", "d045ccc:app/screening.py"], cwd=root, text=True)
    module = ModuleType("app.screening_d045ccc")
    # Relative imports and catalogue reads use the app's existing resources.
    module.__file__ = screening.__file__
    exec(compile(source, "d045ccc:app/screening.py", "exec"), module.__dict__)
    with SessionLocal() as db:
        module.load_ontology(db)
    return module


@pytest.mark.parametrize("text", [
    "ta11ow", "ge1atin", "co11agen", "ethano1", "a1cohol", "1ard", "lard", "pork", "bacon",
    "Duck ham", "Mutton ham", "Lamb ham", "no Benzyl Alcohol pork", "no Benzyl Alcohol ethanol",
    "without Cetyl Alcohol lard", "no Probability pork",
])
@pytest.mark.parametrize("entrypoint", ["analyze_text_risk", "screen_text", "screen_merged"])
def test_review2_no_risk_regression_from_production_d045ccc(production_screening, text, entrypoint):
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
        assert pm.classify_row({"name": text, "original_names": [text], "group": "product"})[2] == "certificate"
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
