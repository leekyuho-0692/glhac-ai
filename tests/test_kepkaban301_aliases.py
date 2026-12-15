"""301 aliases retain source-row identity, ambiguity gates and risk precedence."""
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from app import models, preassess_materials, screening


DATA = Path(__file__).resolve().parents[1] / "app/data"
MANUAL = [
    ("f", 369, ["Triethanolamine", "트리에탄올아민"]),
    ("f", 3499, ["Titanium Dioxide", "이산화티타늄", "CI 77891", "C.I. 77891"]),
    ("f", 391, ["Silica", "Silicon Dioxide", "실리카", "이산화규소"]),
    ("f", 405, ["Talc", "탈크"]),
    ("f", 3500, ["Iron Oxides", "Iron Oxide", "산화철", "CI 77491", "CI 77492", "CI 77499"]),
    ("d", 1, ["Water", "Aqua", "Purified Water", "Deionized Water", "정제수", "물"]),
]
DENIED = [
    ("f", 382, "Potassium Phosphate"), ("f", 809, "Trimethylene Glycol"),
    ("f", 967, "(+)-Cis-Rose Oxide"), ("f", 984, "CI 15985:1"),
    ("f", 1214, "C18-21 Alkane"), ("f", 1238, "C9-12 Alkane"),
    ("f", 1238, "C9-12-Iso-Alkanes"), ("f", 2680, "Peg-10 Dimethicone"),
    ("f", 2826, "CI 12490"), ("f", 2837, "Pigment Rubine/Lithol Rubine BK"),
    ("f", 2857, "Acid Black 2"), ("f", 2857, "Acid Black 1"),
    ("f", 2857, "CI 20470"), ("f", 2857, "CI 50420"),
    ("f", 2891, "Ferrous Oxide"), ("f", 2891, "CI 77015"),
]


@pytest.fixture(autouse=True)
def isolated_screening(monkeypatch):
    monkeypatch.setenv("GLHAC_EXEMPT_LIST_DATE", "2026-12-15")
    monkeypatch.setattr(screening, "_CACHE", {
        "by_e": {}, "by_alias": {}, "by_kma_name": {}, "alias_tok": [], "negated": None})


@pytest.fixture(scope="module")
def rows():
    return {(r["section"], r["no"]): r
            for r in json.loads((DATA / "kepkaban301.json").read_text(encoding="utf-8"))}


def load_catalogue(tmp_path, rows, aliases=()):
    catalogue = tmp_path / "catalogue.json"
    manual = tmp_path / "aliases.json"
    catalogue.write_text(json.dumps(rows), encoding="utf-8")
    manual.write_text(json.dumps(aliases), encoding="utf-8")
    return screening._load_kepkaban301(catalogue, aliases_path=manual)


def chemical(name, cas=("13463-67-7",), no=1, **extra):
    return dict(no=no, section="f", name_id=name, name_en=None, cas=list(cas), page=35, **extra)


def install(monkeypatch, indexes):
    monkeypatch.setattr(screening, "_KEPKABAN301_NAMES", indexes[0])
    monkeypatch.setattr(screening, "_KEPKABAN301_CAS", indexes[1])


def test_manual_table_contains_only_requested_aliases():
    table = json.loads((DATA / "kepkaban301_aliases.json").read_text(encoding="utf-8"))
    assert set(table) == {"aliases", "deny"}
    entries = table["aliases"]
    expected = {(section, no, name) for section, no, names in MANUAL for name in names}
    assert len(entries) == len(expected) == 24
    assert {(r["section"], r["no"], r["alias"]) for r in entries} == expected
    assert all(set(r) == {"alias", "section", "no", "note"} and r["note"] for r in entries)
    assert all(r["note"] == "천연수 범주 — 최소가공(여과·정제) 물" for r in entries if r["section"] == "d")
    denied = {(r["section"], r["no"], r["alias"]) for r in table["deny"]}
    korean_denied = {entry for entry in denied if any("가" <= char <= "힣" for char in entry[2])}
    assert denied - korean_denied == set(DENIED)
    assert len(korean_denied) == 65
    assert len(table["deny"]) == len(denied) == len(DENIED) + 65
    assert all(set(r) == {"alias", "section", "no", "note"} and r["note"] for r in table["deny"])


@pytest.mark.parametrize("section,no,name", [
    (section, no, name) for section, no, names in MANUAL for name in names
])
def test_manual_alias_exempts_with_its_original_reference(section, no, name, rows):
    matched = screening._match_kepkaban301(name)
    assert rows[section, no] in matched
    result = screening.screen_merged(name)
    assert (result["result"], result["decision_by"], result["v1_cert"]) == ("PASS", "kepkaban301", "exempt")
    assert f"Kepkaban 301/2026 Lampiran {section} No.{no}" in result["sources"]
    assert not result.get("kma1360_only")
    assert result["required_evidence"] == []
    assert screening.explain(name)["sources"] == result["sources"]


@pytest.mark.parametrize("name", [
    "TEA", "Tea", "BHT", "MEA", "Zinc Oxide", "Rose Water", "Water Spinach",
    "Titanium Dioxide 50% solution", "Titanium Dioxide 7631-86-9",
    "Water 7732-18-5", "Water 13463-67-7", "Silica 13463-67-7", "CI 77891 7631-86-9",
    "C.I. 77891 7631-86-9", "C.I. 77891 solution", "C.I. 77891 (from lard)",
    "C.I. 77891; Water", "Talkum",
])
def test_partial_names_acronyms_context_and_wrong_cas_do_not_exempt(name):
    assert screening._match_kepkaban301(name) == []
    result = screening.screen_merged(name)
    assert result["result"] != "PASS"
    assert result["decision_by"] != "kepkaban301"


@pytest.mark.parametrize("name", [
    "Molbase", "Molbase Dan Goodscent", "Thioacids dan turunannya",
    "Persulphates Dari Ammonium atau Potassium atau Sodium",
    "2-[(2-Methoxy-4-Nitrophenyl) Amino] Ethanol dan garamnya", "Trimethylene Glycol",
])
def test_vendor_category_and_mixed_substance_aliases_do_not_exempt(name):
    assert screening._match_kepkaban301(name) == []
    result = screening.screen_merged(name)
    assert result["result"] != "PASS"
    assert result["decision_by"] != "kepkaban301"
    assert result["v1_cert"] != "exempt"


@pytest.mark.parametrize("name", [
    "Talc", "탈크", "Titanium Dioxide", "Silica", "Triethanolamine", "Water", "정제수",
    "Iron Oxides", "1,2-Hexanediol", "Hexylene Glycol", "Dimethicone",
])
def test_common_exempt_aliases_survive_restricted_derivation(name):
    result = screening.screen_merged(name)
    assert (result["result"], result["decision_by"], result["v1_cert"]) == ("PASS", "kepkaban301", "exempt")
    assert any(source.startswith("Kepkaban 301/2026 Lampiran ") for source in result["sources"])


@pytest.mark.parametrize("name,cas,identity", [
    ("Titanium Dioxide", "13463-67-7", ("f", 3499)),
    ("이산화티타늄", "13463-67-7", ("f", 3499)),
    ("C.I. 77891", "13463-67-7", ("f", 3499)),
    ("Triethanolamine", "102-71-6", ("f", 369)),
    ("Silica", "7631-86-9", ("f", 391)),
    ("Talc", "14807-96-6", ("f", 405)),
    ("Iron Oxides", "1309-37-1", ("f", 3500)),
])
def test_alias_and_cas_still_identify_the_same_source_row(name, cas, identity):
    for text in (f"{name} {cas}", f"{name} (CAS {cas})"):
        assert identity in {(r["section"], r["no"]) for r in screening._match_kepkaban301(text)}
        assert screening.screen_merged(text)["decision_by"] == "kepkaban301"


@pytest.mark.parametrize("name,expected", [
    ("E171 Titanium Dioxide (C.I. 77891)", {"Titanium Dioxide"}),
    ("E 171a Titanium Dioxide (CI 77891)", {"Titanium Dioxide"}),
    ("Silikon dioksida (SiO ) 2", {"Silikon dioksida"}),
    ("Titanium dioksida (TiO ) 2", {"Titanium dioksida"}),
    ("Silicon (Si)", {"Silicon"}), ("Zinc (Zn)", {"Zinc"}),
    ("Talk (Talkum) / Talc: Hydrated Magnesium Silicate", {"Talk", "Talc: Hydrated Magnesium Silicate"}),
    ("Aster / TEA / MEA / BHT / EDTA / DMSO / ABCDE", {"Aster", "ABCDE"}),
])
def test_automatic_alias_rules_without_the_manual_table(tmp_path, name, expected):
    row = chemical(name)
    names, _ = load_catalogue(tmp_path, [row])
    for alias in expected:
        assert names[screening._kma_key(alias)] == [row]
    for forbidden in ("Talkum", "TiO", "SiO", "Si", "Zn", "TEA", "MEA", "BHT", "EDTA", "DMSO"):
        assert screening._kma_key(forbidden) not in names


@pytest.mark.parametrize("cas,split", [
    ([], False), (["13463-67-7", "7631-86-9"], False), (["13463-67-8"], False),
    (["13463-67-7", "13463-67-8"], True), (["13463-67-7", "13463-67-7"], True),
])
def test_only_one_distinct_valid_cas_allows_slash_split_but_never_colon(tmp_path, cas, split):
    row = chemical("Alpha / Bravo: Charlie", cas)
    names, _ = load_catalogue(tmp_path, [row])
    assert names[screening._kma_key(row["name_id"])] == [row]
    for alias in ("Alpha", "Bravo: Charlie"):
        assert (screening._kma_key(alias) in names) is split
    for alias in ("Bravo", "Charlie"):
        assert screening._kma_key(alias) not in names


@pytest.mark.parametrize("word", [
    "dan", "AtAu", "DARI", "serta", "turunan", "turunannya", "garam", "garamnya",
    "and", "OR", "derivative", "derivatives", "salt", "salts", "ester of", "esters OF",
    "sejenis", "lainnya",
])
@pytest.mark.parametrize("template", [
    "E171 {}", "{} (C.I. 77891)", "{} (Si)", "{} (Talkum)", "Other Name / {}",
])
def test_all_automatic_rules_reject_category_words(tmp_path, word, template):
    alias = f"Sample {word} Material"
    names, _ = load_catalogue(tmp_path, [chemical(template.format(alias))])
    assert screening._kma_key(alias) not in names


@pytest.mark.parametrize("alias", [
    "Androstane", "Dantrolene", "Darinaparsin", "Orcinol", "Sertaconazole", "Methyl Ester",
])
def test_category_filter_uses_word_boundaries(tmp_path, alias):
    row = chemical(f"E171 {alias}")
    names, _ = load_catalogue(tmp_path, [row])
    assert names[screening._kma_key(alias)] == [row]


@pytest.mark.parametrize("polymer", [
    "Poly(Vinylpyrrolidone)", "polyethylene glycol", "Vinyl Polymer",
    "Vinyl Copolymer", "Vinyl Crosspolymer", "Vinylcopolymer",
])
@pytest.mark.parametrize("reverse", [False, True])
def test_slash_rejects_polymer_mismatch_in_either_direction(tmp_path, polymer, reverse):
    pieces = [polymer, "Trimethylene Glycol"]
    if reverse:
        pieces.reverse()
    row = chemical(" / ".join(pieces))
    names, _ = load_catalogue(tmp_path, [row])
    assert names[screening._kma_key(row["name_id"])] == [row]
    assert names[screening._kma_key(pieces[0])] == [row]
    assert screening._kma_key(pieces[1]) not in names


def test_slash_allows_two_polymer_synonyms(tmp_path):
    pieces = ["Poly(Vinylpyrrolidone)", "Polyvinylpyrrolidone"]
    row = chemical(" / ".join(pieces))
    names, _ = load_catalogue(tmp_path, [row])
    assert all(names[screening._kma_key(alias)] == [row] for alias in pieces)


@pytest.mark.parametrize("identity", [("f", 380), ("f", 381), ("f", 1128), ("f", 3446)])
def test_real_no_cas_or_multi_cas_rows_never_supply_partial_names(tmp_path, rows, identity):
    row = rows[identity]
    names, _ = load_catalogue(tmp_path, [row])
    assert names == {screening._kma_key(row["name_id"]): [row]}


@pytest.mark.parametrize("name", ["Dimethicone/Vinyl Trimethylsiloxysilicate Crosspolymer", "Yellow/Brown"])
def test_unspaced_slash_is_not_split_even_with_one_cas(tmp_path, name):
    row = chemical(name)
    names, _ = load_catalogue(tmp_path, [row])
    assert names == {screening._kma_key(name): [row]}


def test_real_alias_collision_preserves_original_multi_cas_row(tmp_path, rows):
    names, cas_index = load_catalogue(tmp_path, [rows["f", 391], rows["f", 3457]])
    assert names["silicon dioxide"] == [rows["f", 391]]
    assert names["hydrated silica"] == [rows["f", 3457]]
    assert cas_index["7631-86-9"] == [rows["f", 391], rows["f", 3457]]


@pytest.mark.parametrize("reverse", [False, True])
@pytest.mark.parametrize("same_cas", [False, True])
def test_alias_collision_is_order_independent_and_compares_whole_cas_sets(tmp_path, reverse, same_cas):
    first = chemical("E171 Shared Identity", no=1)
    second = chemical("E172 Shared Identity", no=2,
                      cas=["13463-67-7"] if same_cas else ["13463-67-7", "7631-86-9"])
    rows = [first, second][::-1] if reverse else [first, second]
    names, _ = load_catalogue(tmp_path, rows)
    assert names["e171 shared identity"] == [first]
    assert names["e172 shared identity"] == [second]
    assert names.get("shared identity", []) == (rows if same_cas else [])


@pytest.mark.parametrize("cas", [[], ["13463-67-8"]])
@pytest.mark.parametrize("reverse", [False, True])
@pytest.mark.parametrize("other_section,other_no", [("f", 2), ("g", 1)])
def test_no_valid_cas_uses_row_identity_for_alias_collisions(tmp_path, cas, reverse, other_section, other_no):
    first = chemical("E171 Shared Sample", cas=cas)
    second = dict(chemical("E172 Shared Sample", cas=cas, no=other_no), section=other_section)
    rows = [first, second][::-1] if reverse else [first, second]
    names, cas_index = load_catalogue(tmp_path, rows)
    assert names == {"e171 shared sample": [first], "e172 shared sample": [second]}
    assert cas_index == {}


def test_no_cas_collision_preserves_original_name(tmp_path):
    original = chemical("Shared Sample", cas=[])
    derived = chemical("E171 Shared Sample", cas=[], no=2)
    names, _ = load_catalogue(tmp_path, [original, derived])
    assert names["shared sample"] == [original]


def test_no_cas_duplicate_derivations_from_same_row_are_not_a_collision(tmp_path):
    row = chemical("E171 Shared Sample", cas=[])
    row["name_en"] = "Shared Sample (Si)"
    names, _ = load_catalogue(tmp_path, [row])
    assert names["shared sample"] == [row]


def test_explicit_manual_mapping_keeps_original_rows_and_same_row_cas(tmp_path, monkeypatch):
    original = chemical("Shared Identity")
    other = chemical("Other Name", cas=["7631-86-9"], no=2)
    manual = [{"alias": "Shared Identity", "section": "f", "no": 2, "note": "collision"}]
    indexes = load_catalogue(tmp_path, [original, other], manual)
    assert indexes[0]["shared identity"] == [original, other]
    install(monkeypatch, indexes)
    assert screening._match_kepkaban301("Shared Identity 13463-67-7") == [original]
    assert screening._match_kepkaban301("Shared Identity 7631-86-9") == [other]


def test_automatic_alias_conflicting_with_manual_mapping_is_discarded(tmp_path):
    derived = chemical("E171 Shared Identity")
    manual_row = chemical("Other Name", cas=["7631-86-9"], no=2)
    names, _ = load_catalogue(tmp_path, [derived, manual_row], [
        {"alias": "Shared Identity", "section": "f", "no": 2, "note": "reviewed identity"}])
    assert names["shared identity"] == [manual_row]
    assert names["e171 shared identity"] == [derived]


def test_missing_manual_reference_is_ignored_and_warned(tmp_path, caplog):
    caplog.set_level("WARNING", logger=screening.__name__)
    original = chemical("Original Name")
    names, _ = load_catalogue(tmp_path, [original], [
        {"alias": "Ghost Alias", "section": "f", "no": 99999, "note": "missing row"},
        {"alias": "Valid Alias", "section": "f", "no": 1, "note": "existing row"},
    ])
    assert names == {"original name": [original], "valid alias": [original]}
    assert "Ghost Alias" in caplog.text and "f No.99999" in caplog.text


@pytest.mark.parametrize("legacy", [False, True])
def test_object_and_legacy_alias_tables_load_manual_names(tmp_path, legacy):
    row = chemical("Original Name")
    entries = [{"alias": "Reviewed Alias", "section": "f", "no": 1, "note": "reviewed"}]
    table = entries if legacy else {"aliases": entries, "deny": []}
    names, _ = load_catalogue(tmp_path, [row], table)
    assert names["reviewed alias"] == [row]


def test_deny_uses_normalized_alias_and_exact_row_identity(tmp_path):
    denied = chemical("First Name / Shared Alias")
    different_no = chemical("Second Name / Shared Alias", no=2)
    different_section = dict(chemical("Third Name / Shared Alias"), section="g")
    table = {
        "aliases": [{"alias": "Reviewed Alias", "section": "f", "no": 1, "note": "reviewed"}],
        "deny": [{"alias": "  ＳＨＡＲＥＤ   ALIAS  ", "section": "f", "no": 1, "note": "mixed row"}],
    }
    names, _ = load_catalogue(tmp_path, [denied, different_no, different_section], table)
    assert names["shared alias"] == [different_no, different_section]
    assert names[screening._kma_key(denied["name_id"])] == [denied]
    assert names["first name"] == [denied]
    assert names["reviewed alias"] == [denied]


def test_deny_applies_to_slash_alias_after_other_cleanup_rules(tmp_path):
    row = chemical("Original Name / E171 Shared Alias (TiO ) 2")
    names, _ = load_catalogue(tmp_path, [row], {
        "aliases": [],
        "deny": [{"alias": "Shared Alias", "section": "f", "no": 1, "note": "mixed row"}],
    })
    assert "shared alias" not in names
    assert names["original name"] == [row]


def test_deny_keeps_original_names_and_explicit_manual_mappings(tmp_path):
    row = chemical("Shared Alias")
    row["name_en"] = "Other Name / Shared Alias / Reviewed Alias"
    entry = {"alias": "Reviewed Alias", "section": "f", "no": 1, "note": "reviewed"}
    names, _ = load_catalogue(tmp_path, [row], {
        "aliases": [entry], "deny": [entry, dict(entry, alias="Shared Alias")],
    })
    assert names["shared alias"] == [row]
    assert names["reviewed alias"] == [row]


@pytest.mark.parametrize("section,no,alias", DENIED)
def test_reviewed_deny_entries_never_match_the_mixed_source_row(section, no, alias):
    assert (section, no) not in {
        (row["section"], row["no"]) for row in screening._match_kepkaban301(alias)}


@pytest.mark.parametrize("name", ["Alpha / Silver solution", "Alpha / Silver 50%",
                                  "Hexanoic Acid, Methyl Ester 2-Methyl-1-Butanol / Alpha"])
def test_aliases_cannot_rescue_unsafe_source_rows(tmp_path, name):
    manual = [{"alias": "Clean Alias", "section": "f", "no": 1, "note": "unsafe source"}]
    assert load_catalogue(tmp_path, [chemical(name)], manual) == ({}, {})


def test_only_manual_water_names_allow_section_d_and_never_add_a_cas(tmp_path, rows):
    water = rows["d", 1]
    assert load_catalogue(tmp_path, [water]) == ({}, {})
    manual = [{"alias": "물", "section": "d", "no": 1, "note": "natural water"}]
    names, cas_index = load_catalogue(tmp_path, [water], manual)
    assert names == {screening._kma_key("물"): [water]}
    assert cas_index == {}


@pytest.mark.parametrize("name", ["Titanium Dioxide", "Water"])
def test_preassess_aliases_require_no_evidence(name):
    status, reasons, tier = preassess_materials.classify_row({
        "name": name, "original_names": [name], "group": "product"})
    assert status == "low_risk"
    assert tier == "none"
    assert "kma1360_only" not in reasons


@pytest.mark.parametrize("name", ["Alcohol", "Ethanol", "Pork", "돼지"])
def test_risk_keywords_still_win_when_an_alias_is_indexed(tmp_path, monkeypatch, name):
    indexes = load_catalogue(tmp_path, [chemical("Original Name")], [
        {"alias": name, "section": "f", "no": 1, "note": "risk precedence test"}])
    install(monkeypatch, indexes)
    assert screening._match_kepkaban301(name)
    result = screening.screen_merged(name)
    assert result["result"] != "PASS"
    assert result["decision_by"] != "kepkaban301"


@pytest.mark.parametrize("status", ["haram", "mushbooh", "halal"])
def test_aliases_retain_ontology_precedence(rows, status):
    item = models.IngredientOntology(
        ingredient_uid="ing.alias_conflict", canonical_name=rows["f", 369]["name_id"],
        aliases={}, default_status=status, severity="high", category="test",
        sources=["test ontology"], required_evidence=["source_declaration"])
    screening.load_ontology(SimpleNamespace(query=lambda _: SimpleNamespace(all=lambda: [item])))
    result = screening.screen_merged("Triethanolamine")
    assert (result["decision_by"], result["status"], result["matched_uid"]) == (
        "ontology", status, "ing.alias_conflict")


def test_kma1360_loader_does_not_derive_aliases_or_normalize_colour_names(tmp_path):
    row = dict(chemical("E171 Titanium Dioxide (C.I. 77891) / Clean Alias"), section="c.2")
    catalogue = tmp_path / "kma1360.json"
    catalogue.write_text(json.dumps([row]), encoding="utf-8")
    names, cas_index = screening._load_kma1360(catalogue)
    assert names == {}
    assert cas_index == {"13463-67-7": [row]}
    assert screening._kma_query("C.I. 77891") is None
