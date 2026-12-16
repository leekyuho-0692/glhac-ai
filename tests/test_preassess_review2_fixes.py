"""Review 2: only explicitly named non-ethanol chemicals can mask alcohol."""
from html import escape
import json
from pathlib import Path
from types import SimpleNamespace

import pytest
from sqlalchemy import event

from app import main as m
from app import intake, material_tiers, models, preassess_quick_check as qc, preassess_reviewer_mail, screening
from app.routers import preassess_edition as pe
from test_preassess_material_accuracy import case, document
from test_preassess_quick_check import client, isolated_quick_check, payload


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
EXAMPLES = [(name, "supplement") for name in RESTRICTED] + [(name, "ready") for name in SAFE]


def restrictions(name):
    return material_tiers.preassessment_restrictions(None, SimpleNamespace(
        name=name, note="", matched_uid=None, e_number=None))


@pytest.mark.parametrize("raw,expected", EXAMPLES)
def test_review2_examples_in_shared_detector_quick_check_and_evidence(raw, expected):
    assert bool(restrictions(raw)) == (expected == "supplement")
    assert bool(restrictions(intake._material_scan_text(raw))) == (expected == "supplement")
    result = qc.analyze(raw)
    assert result["recommendation"] == expected
    for row in result["rows"]:
        assert row["preassessment_verdict"] == ("supplement" if row["restrictions"] else "ready")
        assert len(row["restrictions"]) == len({r["uid"] for r in row["restrictions"]})
    if expected == "ready":
        for uid in ("ing.ethanol", "ing.ethanol_beverage"):
            assert screening.risk_evidence(raw, uid) == []
    else:
        assert any(screening.risk_evidence(raw, r["uid"]) for r in restrictions(raw))


@pytest.mark.parametrize("raw", RESTRICTED)
def test_review2_restrictions_reach_draft_and_public_api(case, client, raw):
    document(case, "review2-materials.txt", [raw], text="Ingredients: " + raw, kind="material_list")
    draft = pe._build_draft(*case, pe._documents(case[0], case[1].case_id))
    assert draft["recommendation_key"] == "preassessment_supplement"
    response = client.post("/pe/quick-check", json=payload(ingredients=raw))
    assert response.status_code == 200, response.text
    assert response.json()["result"]["recommendation_key"] == draft["recommendation_key"]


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
        assert qc.analyze(parenthesized)["recommendation"] == "ready"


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


@pytest.mark.parametrize("lang", ["ko", "en", "id"])
@pytest.mark.parametrize("raw", ["L a r d", "P.O.R.K", "소스 (알코올)", "사케향"])
def test_mail_explains_body_only_restrictions_even_with_legacy_none_verdict(case, lang, raw):
    doc = document(case, "body-evidence.txt", ["Water"], text="Ingredients: Water\n" + raw, kind="material_list")
    draft = pe._build_draft(*case, [doc])
    assert draft["recommendation"] == "supplement"
    section = draft["sections"]["materials"]
    for row in section["materials"] + section["confirmation_needed"]:
        assert row["preassessment_verdict"] == "ready"
        row.update(preassessment_verdict=None, needs_confirmation=True)
    tr = pe._dictionary()[lang]
    _, plain, markup = preassess_reviewer_mail.render(case[1].case_id, "Review", draft, lang, at="2026-12-16T00:00:00Z")
    for body in (plain, markup):
        assert tr["preassessment_supplement"] in body
        assert tr["risk_keywords"] in body and "body-evidence.txt" in body and raw in body
        assert tr["preassessment_evidence_hint"] in body
        assert any(finding["name"] in body for finding in section["risk_keywords"])
    table = plain.split(tr["intake_mail_materials"] + "\n", 1)[1].split("\n\n", 1)[0]
    assert "Water | — | — |" in table


@pytest.mark.parametrize("evidence", [["<script>alert(1)</script>"], "<b>contains alcohol</b>", None])
def test_mail_keyword_cells_escape_evidence_and_accept_scalar_or_none(case, evidence):
    draft = pe._build_draft(*case, [])
    draft["sections"]["materials"]["risk_keywords"] = [{
        "name": "<Alkohol>", "filename": "<body>.txt", "disposition": None, "evidence": evidence}]
    _, plain, markup = preassess_reviewer_mail.render(case[1].case_id, "Review", draft, "en", at="2026-12-16T00:00:00Z")
    assert "<Alkohol>" in plain and "&lt;Alkohol&gt;" in markup
    assert "<body>.txt" in plain and "&lt;body&gt;.txt" in markup
    if evidence:
        text = evidence[0] if isinstance(evidence, list) else evidence
        assert text in plain and escape(text) in markup and text not in markup


def test_case_draft_queries_ontology_once_for_materials_and_body_keywords(case, monkeypatch):
    db, c = case
    pork = db.get(models.IngredientOntology, "ing.pork")
    previous = pork.e_number
    pork.e_number = "E9999"
    for i in range(3):
        db.add(models.Material(case_id=c.case_id, name=f"Water {i}", e_number="E9999", source_known=True))
    db.flush()
    doc = document(case, "body.txt", ["Water"], text="Water\nL a r d", kind="material_list")
    passed_indexes, selects = [], []
    original = material_tiers.preassessment_restrictions
    def restrict(*args, **kwargs):
        passed_indexes.append(kwargs.get("ontology_index"))
        return original(*args, **kwargs)
    def capture(conn, cursor, statement, parameters, context, executemany):
        if statement.lstrip().upper().startswith("SELECT") and "ingredient_ontology" in statement.lower():
            selects.append(statement)
    monkeypatch.setattr(material_tiers, "preassessment_restrictions", restrict)
    event.listen(db.bind, "before_cursor_execute", capture)
    try:
        draft = pe._build_draft(db, c, [doc])
        assert draft["recommendation"] == "supplement"
        assert len(selects) == 1
        assert len(passed_indexes) > 3 and passed_indexes[0] is not None
        assert all(index is passed_indexes[0] for index in passed_indexes)
        assert "ing.pork" in {r["uid"] for g in draft["grounds"] for r in g.get("restrictions", [])}
    finally:
        event.remove(db.bind, "before_cursor_execute", capture)
        pork.e_number = previous
        db.flush()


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
