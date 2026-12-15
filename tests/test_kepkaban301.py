"""301/378 source fidelity, dated exemptions and conservative screening."""
from collections import Counter
from datetime import date
import hashlib
import json
from pathlib import Path
import re
from types import SimpleNamespace

import fitz
import pytest

from app import intake, models, screening
from app.kma1360 import name_exclusion_reasons
from scripts import extract_kepkaban301 as extract


ROOT = Path(__file__).resolve().parents[1]
CATALOGUE = ROOT / "app/data/kepkaban301.json"
COUNTS = {"a": 28, "b": 10, "c": 36, "d": 1, "e": 32, "f": 3548, "g": 16}


@pytest.fixture(scope="module")
def rows():
    return json.loads(CATALOGUE.read_text(encoding="utf-8"))


@pytest.fixture
def empty_ontology(monkeypatch):
    monkeypatch.setattr(screening, "_CACHE", {
        "by_e": {}, "by_alias": {}, "by_kma_name": {}, "alias_tok": [], "negated": None})


def test_schema_numbering_sources_and_cas_checksums(rows):
    assert Counter(r["section"] for r in rows) == COUNTS
    assert sum(COUNTS[s] for s in "efg") == 3596
    assert len(rows) == len({(r["section"], r["no"]) for r in rows}) == 3671
    assert rows == sorted(rows, key=lambda r: (r["section"], r["no"]))
    for section, count in COUNTS.items():
        assert [r["no"] for r in rows if r["section"] == section] == list(range(1, count + 1))
    for row in rows:
        assert set(row) - {"cas_raw"} == {
            "no", "section", "name_id", "name_en", "cas", "page", "source"}
        assert isinstance(row["name_id"], str)
        assert row["name_id"] or (row["section"], row["no"]) == ("f", 1296)
        assert row["name_en"] is None or isinstance(row["name_en"], str)
        assert isinstance(row["cas"], list)
        assert row["cas"] == sorted(set(row["cas"]))
        assert all(extract.valid_cas(cas) and screening._valid_cas(cas) for cas in row["cas"])
        assert row["source"] in {"Kepkaban 301/2026", "Kepkaban 378/2026"}
        assert 5 <= row["page"] <= 201 or (row["source"], row["page"]) == ("Kepkaban 378/2026", 2)
        if "cas_raw" in row:
            assert isinstance(row["cas_raw"], list) and all(row["cas_raw"])
        for name in (row["name_id"], row["name_en"] or ""):
            assert not re.search(
                r"Sekretaris|Deputi Bidang|Kepala Biro|Direktur Standardisasi|"
                r"AHMAD HAIKAL|Chemical Abstract|Rincian Jenis Produk", name, re.I)
            assert not re.fullmatch(r"\s*-\s+\d+\s+-\s*", name)


def test_378_replaces_entire_fishery_detail(rows):
    amended = [r for r in rows if r["source"] == "Kepkaban 378/2026"]
    assert amended == [{
        "no": 7, "section": "b",
        "name_id": "Hasil Perikanan: Cangkang atau kulit kerang Mutiara; Mutiara",
        "name_en": None, "cas": [], "page": 2, "source": "Kepkaban 378/2026"}]
    assert "Pinctada" not in amended[0]["name_id"]


def test_checked_in_catalogue_reproduces_the_reviewed_pdfs(rows):
    for path, checksum in ((extract.DEFAULT_301, "ca6fa01ed142dc0dc291b354a6a36821"),
                           (extract.DEFAULT_378, "dac53bb03a353fecd6cbd725929c865f")):
        if not path.exists():
            pytest.skip("Original review PDFs are not distributed with the repository")
        assert hashlib.md5(path.read_bytes()).hexdigest() == checksum
    regenerated, audit = extract.build_catalogue()
    assert regenerated == rows
    assert json.dumps(regenerated, ensure_ascii=False, indent=2) + "\n" == CATALOGUE.read_text(encoding="utf-8")
    assert {"section": "f", "no": 3008, "page": 172} in audit["page_continuations"]
    assert {"section": "f", "no": 3489, "page": 197} in audit["page_continuations"]
    assert audit["blank_names"] == [{"section": "f", "no": 1296, "page": 97}]
    assert audit["shared_names"] == [{"section": "f", "no": 1943, "page": 124}]


def test_unknown_amendment_fails_closed(tmp_path):
    path = tmp_path / "different378.pdf"
    path.write_bytes(b"different source")
    with pytest.raises(ValueError, match="Unreviewed 378"):
        extract.apply_amendment([], path)


def test_source_anomalies_and_continuations_are_preserved(rows):
    by_key = {(r["section"], r["no"]): r for r in rows}
    assert by_key["f", 1296]["name_id"] == ""
    assert by_key["f", 1296]["cas"] == ["22629-48-7"]
    assert by_key["f", 1942]["name_id"] == by_key["f", 1943]["name_id"] == "Methyl 3-Hexenoate"
    assert by_key["f", 1942]["cas_raw"] == ["Trans (13894-\n2396-78-3"]
    assert by_key["f", 3008]["name_id"].endswith("/ CI 42090")
    assert by_key["f", 3489]["cas"] == ["12032-36-9", "1314-04-1", "20548-54-3", "21109-95-5"]
    assert by_key["c", 32]["name_id"].endswith("(Ambon)/Gracilaria Seaweeds")
    assert "persetujuan keamanan pangan" in by_key["a", 27]["name_id"]
    assert "Acetylated Clove Terpenes/Terpenoids" in by_key["a", 28]["name_id"]
    assert "Nerolidyl Acetate (Isomer Unspecified)" in by_key["a", 28]["name_id"]
    assert "merged_chemical_names" in name_exclusion_reasons(by_key["f", 448]["name_id"])
    assert by_key["f", 3541]["cas"] == []
    assert by_key["f", 3541]["cas_raw"] == ["7758-01-02."]
    assert by_key["e", 16]["name_en"] == "Sodium Chloride"


def test_wrapped_name_and_cas_across_pages_use_same_row():
    with fitz.open() as document:
        for page_number in (1, 2):
            page = document.new_page(width=612, height=936)
            if page_number == 1:
                page.insert_text((71, 60), "f. Produk dan Bahan berasal dari bahan kimia")
            xs, ys = (71, 105, 245, 540), (90, 120, 165, 210)
            for x in xs:
                page.draw_line((x, ys[0]), (x, ys[-1]))
            for y in ys:
                page.draw_line((xs[0], y), (xs[-1], y))
            for x, value in zip(xs, ("No", "Chemical Abstract Service (CAS)", "Jenis Bahan")):
                page.insert_text((x + 3, 108), value, fontsize=8)
            if page_number == 1:
                for x, value in zip(xs, ("1.", "1310-", "Natrium Hidroksida (Sodium")):
                    page.insert_text((x + 3, 140), value, fontsize=10)
            else:
                page.insert_text((108, 140), "73-2", fontsize=10)
                page.insert_text((248, 140), "Hydroxide)", fontsize=10)
                for x, value in zip(xs, ("2.", "7440-22-4", "Silver")):
                    page.insert_text((x + 3, 185), value, fontsize=10)
        extracted, audit = extract.extract_document(document)
    assert extracted == [
        {"no": 1, "section": "f", "name_id": "Natrium Hidroksida", "name_en": "Sodium Hydroxide",
         "cas": ["1310-73-2"], "page": 1, "source": "Kepkaban 301/2026"},
        {"no": 2, "section": "f", "name_id": "Silver", "name_en": None,
         "cas": ["7440-22-4"], "page": 2, "source": "Kepkaban 301/2026"}]
    assert audit["page_continuations"] == [{"section": "f", "no": 1, "page": 2}]


@pytest.mark.parametrize("raw", ["1310-73-3", "01310-73-2", "7758-01-02.", "471-341-1",
                                 "X1310-73-2", "1310-73-2-X", "99999991310-73-2"])
def test_invalid_cas_never_gets_repaired(raw):
    assert extract.parse_cas([raw]) == ([], [raw])


def test_valid_cas_tokens_are_kept_beside_invalid_source_text():
    assert extract.parse_cas(["1310-\n73-2 / 100-51-6 / 1310-73-3"]) == (
        ["100-51-6", "1310-73-2"], ["1310-\n73-2 / 100-51-6 / 1310-73-3"])


@pytest.mark.parametrize("day", [date(2026, 8, 30), date(2026, 8, 31), date(2026, 9, 1)])
@pytest.mark.parametrize("name,old,new", [("Ectoin", True, False), ("Silver", False, True),
                                         ("Sodium Hydroxide", True, True)])
def test_real_catalogue_transition(day, name, old, new, monkeypatch, empty_ontology):
    assert bool(screening._match_kma1360(name)) == old
    assert bool(screening._match_kepkaban301(name)) == new
    expected = (["Kepkaban 301/2026"] if new else [])
    if old and day < date(2026, 8, 31):
        expected.append("KMA 1360/2021")
    assert [r["source"] for r in screening.exempt_matches(name, today=day)] == expected
    monkeypatch.setenv("GLHAC_EXEMPT_LIST_DATE", day.isoformat())
    assert [r["source"] for r in screening.exempt_matches(name)] == expected
    assert screening.is_kma1360(name) == bool(expected)
    result = screening.screen_merged(name)
    assert (result["result"] == "PASS") == bool(expected)
    assert result["decision_by"] == ("kepkaban301" if new else "kma1360" if expected else "unmatched_default")
    expected_sources = [f"{r['source']} Lampiran {r['section']} No.{r['no']}"
                        for r in screening.exempt_matches(name)]
    if old and not expected:
        expected_sources += [f"KMA 1360/2021 Lampiran {r['section']} No.{r['no']} (Kepkaban 301/2026 미수록)"
                             for r in screening._match_kma1360(name)]
        assert result["kma1360_only"] is True
    else:
        assert not result.get("kma1360_only")
    assert result["sources"] == expected_sources


def test_effective_constant_and_explicit_today_override(monkeypatch):
    assert screening.KEPKABAN301_EFFECTIVE == date(2026, 8, 31)
    monkeypatch.setenv("GLHAC_EXEMPT_LIST_DATE", "invalid")
    assert screening.exempt_matches("Ectoin", today=date(2026, 8, 30))
    assert not screening.exempt_matches("Ectoin", today=date(2026, 8, 31))


@pytest.mark.parametrize("invalid", ["", "2027-2-28", "20270228", "2027-02-30", "yesterday"])
def test_invalid_date_override_cannot_silently_reenable_old_list(invalid, monkeypatch):
    monkeypatch.setenv("GLHAC_EXEMPT_LIST_DATE", invalid)
    with pytest.raises(ValueError):
        screening.exempt_matches("Ectoin")


def test_default_date_is_read_at_call_time(monkeypatch):
    class FrozenDate(date):
        @classmethod
        def today(cls):
            return date(2026, 12, 14)
    monkeypatch.delenv("GLHAC_EXEMPT_LIST_DATE", raising=False)
    monkeypatch.setattr(screening, "date", FrozenDate)
    assert not screening.exempt_matches("Ectoin")
    assert screening.exempt_matches("Silver")


def test_legacy_hardcoded_terms_obey_transition(monkeypatch):
    monkeypatch.setenv("GLHAC_EXEMPT_LIST_DATE", "2026-08-30")
    assert screening.is_kma1360("Water")
    assert screening.v1_rule("Water", "chemical", None) == ("exempt", "low")
    monkeypatch.setenv("GLHAC_EXEMPT_LIST_DATE", "2026-08-31")
    assert screening.is_kma1360("Water")  # Reviewed 301 d.1 alias survives the transition.
    assert screening.v1_rule("Water", "chemical", None) == ("exempt", "low")
    assert screening.is_kma1360("Sodium Hydroxide")


def test_both_lists_use_actual_ordered_references_and_explanation(empty_ontology):
    result = screening.screen_merged("Sodium Hydroxide")
    assert result["decision_by"] == "kepkaban301"
    assert result["sources"] == ["Kepkaban 301/2026 Lampiran f No.323"]
    assert result["v1_cert"] == "exempt"
    assert result["required_evidence"] == []
    explanation = screening.explain("Sodium Hydroxide")
    assert explanation["status"] == "halal"
    assert explanation["sources"] == result["sources"]
    assert all(reference in explanation["explanation"] for reference in result["sources"])


@pytest.mark.parametrize("name,section,no", [
    ("Ectoin", "c.2", 3900), ("1,2-Hexanediol", "c.2", 3831),
    ("Hexylene Glycol", "c.2", 3909),
])
def test_today_keeps_1360_only_materials_pending_with_audit_reference(name, section, no, monkeypatch, empty_ontology):
    monkeypatch.delenv("GLHAC_EXEMPT_LIST_DATE", raising=False)
    result = screening.screen_merged(name)
    if name in {"1,2-Hexanediol", "Hexylene Glycol"}:
        # Single-CAS slash synonyms now identify the 301 row directly.
        number = 965 if name == "1,2-Hexanediol" else 733
        assert (result["result"], result["severity"], result["decision_by"]) == ("PASS", "low", "kepkaban301")
        assert result["sources"] == [f"Kepkaban 301/2026 Lampiran f No.{number}"]
        assert not result.get("kma1360_only")
        assert result["required_evidence"] == []
        assert result["v1_cert"] == "exempt"
        assert intake._material_autofill_allowed(name)
        assert screening.explain(name)["sources"] == result["sources"]
        return
    assert (result["result"], result["severity"], result["decision_by"]) == (
        "NEEDS_EVIDENCE", "low", "unmatched_default")
    assert result["kma1360_only"] is True
    assert result["required_evidence"] == ["source_declaration"]
    assert result["v1_cert"] != "exempt"
    reference = f"KMA 1360/2021 Lampiran {section} No.{no} (Kepkaban 301/2026 미수록)"
    assert result["sources"] == [reference]
    assert not intake._material_autofill_allowed(name)
    explanation = screening.explain(name)
    assert explanation["kma1360_only"] is True
    assert explanation["sources"] == [reference]
    assert reference in explanation["explanation"]


@pytest.mark.parametrize("name", ["Silver", "Sodium Hydroxide", "Benzyl Alcohol"])
def test_today_allows_301_fallback_through_intake(name, monkeypatch, empty_ontology):
    monkeypatch.delenv("GLHAC_EXEMPT_LIST_DATE", raising=False)
    result = screening.screen_merged(name)
    assert result["decision_by"] == "kepkaban301"
    assert result["result"] == "PASS"
    assert all(source.startswith("Kepkaban 301/2026 Lampiran ") for source in result["sources"])
    assert not result.get("kma1360_only")
    assert intake._material_screening_safe(result)
    assert intake._material_autofill_allowed(name)


@pytest.mark.parametrize("text", ["Silver", "  ＳＩＬＶＥＲ  ", "7440-22-4", "Silver (CAS 7440-22-4)"])
def test_301_matches_only_complete_identity(text):
    assert [(r["section"], r["no"]) for r in screening._match_kepkaban301(text)] == [("e", 20)]


@pytest.mark.parametrize("text", [
    "67701-36-4", "CAS No. 67701-36-4", "54717-12-3", "22629-48-7", "13058-12-3",
])
def test_d2_unsafe_catalogue_rows_cannot_exempt_cas_only_queries(text):
    assert not screening._match_kepkaban301(text)
    result = screening.screen_merged(text)
    assert result["result"] != "PASS"
    assert result["decision_by"] != "kepkaban301"


@pytest.mark.parametrize("name_id,name_en", [
    ("", None), (" ", " "), ("Silver solution", "Silver"),
    ("Silver", "Mixture of silver and other metals"),
    ("Silver 55%", None), ("Silver (Approx. 55%)", None),
    ("Hexanoic Acid, Methyl Ester 2-Methyl-1-Butanol", "Silver"),
])
def test_d2_loader_excludes_entire_unsafe_row_from_both_indexes(tmp_path, name_id, name_en):
    row = {"no": 1, "section": "f", "name_id": name_id, "name_en": name_en,
           "cas": ["7440-22-4"], "page": 10}
    path = tmp_path / "catalogue.json"
    path.write_text(json.dumps([row]), encoding="utf-8")
    assert screening._load_kepkaban301(path) == ({}, {})


@pytest.mark.parametrize("text", [
    "Silver solution", "Silver mixture", "Silver with Sodium Hydroxide", "Silver (from lard)",
    "Silver (CAS 1310-73-2)", "Silver 7440-22-4 7440-22-4", "Silver (95%)", "X7440-22-4",
    "07440-22-4", "7440-22-40", "7440-22-5", "Sodium Chloride; Silver", "Hydroxide",
    "5,6-Dihydroxyhexane", "1,2-Hexanediol",  # reviewed single-CAS synonyms now match
    "Ionone Mixed Isomers", "Nerolidol (Isomer Unspecified)",
    "Larutan Topikal Hidrogen Peroksida (Hydrogen Peroxide Solution Topical)",
    "Ionone Mixed Isomers (CAS 8013-90-9)",
])
def test_301_rejects_partial_mixture_annotation_and_mismatched_cas(text):
    matches = screening._match_kepkaban301(text)
    assert [(r["section"], r["no"]) for r in matches] == (
        [("f", 965)] if text in {"5,6-Dihydroxyhexane", "1,2-Hexanediol"} else [])


def test_loader_keeps_category_descriptions_out_of_identity_indexes(rows):
    names, cas_index = screening._load_kepkaban301()
    water_keys = {screening._kma_key(n) for n in ("Water", "Aqua", "Purified Water", "Deionized Water", "정제수", "물")}
    for key, matches in names.items():
        assert all(r["section"] in "efg" or ((r["section"], r["no"]) == ("d", 1) and key in water_keys)
                   for r in matches)
    for matches in cas_index.values():
        assert all(r["section"] in "efg" for r in matches)
    water = next(r for r in rows if (r["section"], r["no"]) == ("d", 1))
    assert screening._kma_key(water["name_id"]) not in names
    for row in rows:
        for field in ("name_id", "name_en"):
            if row[field] and name_exclusion_reasons(row[field]):
                assert row not in names.get(screening._kma_key(row[field]), [])
    # An unnamed row is retained in the source data, but neither index may exempt it.
    assert "" not in names
    assert "22629-48-7" not in cas_index


@pytest.mark.parametrize("content", [None, "{invalid", "{}", '[{"section":"f"}]'])
def test_loader_unavailable_or_malformed_fails_closed(content, tmp_path):
    path = tmp_path / "kepkaban301.json"
    if content is not None:
        path.write_text(content, encoding="utf-8")
    assert screening._load_kepkaban301(path) == ({}, {})


def test_translated_alias_cannot_erase_a_mixture_or_note(tmp_path):
    row = {"no": 1, "section": "f", "name_id": "Compound mixture", "name_en": "Clean Alias",
           "cas": ["1310-73-2"], "page": 35, "source": "Kepkaban 301/2026"}
    path = tmp_path / "kepkaban301.json"
    path.write_text(json.dumps([row]), encoding="utf-8")
    names, cas_index = screening._load_kepkaban301(path)
    assert names == {}
    # A translated name or checksum-valid CAS cannot turn a mixture into one substance.
    assert cas_index == {}


def test_duplicate_row_ids_cannot_join_unrelated_names_and_cas(tmp_path):
    first = {"no": 1, "section": "f", "name_id": "First Name", "name_en": None,
             "cas": ["1310-73-2"], "page": 35, "source": "Kepkaban 301/2026"}
    second = dict(first, name_id="Other Name", cas=["7440-22-4"])
    path = tmp_path / "kepkaban301.json"
    path.write_text(json.dumps([first, second]), encoding="utf-8")
    assert screening._load_kepkaban301(path) == ({}, {})


@pytest.mark.parametrize("extra", [
    {"note": "neutral note"}, {"source": "chemical"}, {"e_number": "E9999"},
    {"cert_no": "pending"}, {"docs": [object()]}, {"source_known": False},
])
def test_301_cannot_bypass_extra_context(extra, empty_ontology):
    assert screening.screen_merged("Silver", **extra)["decision_by"] != "kepkaban301"


@pytest.mark.parametrize("name,risk,result", [("Pork", "high", "BLOCK"),
                                            ("Glycerin", "medium", "NEEDS_EVIDENCE")])
def test_list_cannot_override_risk_keywords(name, risk, result, monkeypatch, empty_ontology):
    row = {"no": 1, "section": "f", "name_id": name, "name_en": None,
           "cas": [], "page": 35, "source": "Kepkaban 301/2026"}
    monkeypatch.setattr(screening, "_KEPKABAN301_NAMES", {screening._kma_key(name): [row]})
    assert screening.exempt_matches(name)
    actual = screening.screen_merged(name)
    assert actual["v1_risk"] == risk
    assert actual["result"] == result
    assert actual["decision_by"] != "kepkaban301"


@pytest.mark.parametrize("query", ["Silver", "7440-22-4", "Silver (CAS 7440-22-4)"])
@pytest.mark.parametrize("status", ["haram", "mushbooh", "halal"])
def test_301_cannot_override_ontology_including_cas_synonyms(query, status, monkeypatch, empty_ontology):
    item = models.IngredientOntology(
        ingredient_uid="ing.301_conflict", canonical_name="Silver", aliases={},
        default_status=status, severity="high", category="test", sources=["mineral"],
        required_evidence=["source_declaration"])
    screening.load_ontology(SimpleNamespace(query=lambda _: SimpleNamespace(all=lambda: [item])))
    monkeypatch.setenv("GLHAC_EXEMPT_LIST_DATE", "2027-03-01")
    result = screening.screen_merged(query)
    assert (result["decision_by"], result["status"], result["matched_uid"]) == (
        "ontology", status, "ing.301_conflict")


def test_cas_never_connects_a_name_from_a_different_list(monkeypatch):
    # Same section/no cannot accidentally cross the two independent indexes.
    old = {"section": "c.2", "no": 1, "name_id": "Old Name", "cas": ["1310-73-2"]}
    new = {"section": "f", "no": 1, "name_id": "New Name", "cas": ["7440-22-4"]}
    monkeypatch.setattr(screening, "_KMA1360_NAMES", {"old name": [old]})
    monkeypatch.setattr(screening, "_KMA1360_CAS", {"1310-73-2": [old]})
    monkeypatch.setattr(screening, "_KEPKABAN301_NAMES", {"new name": [new]})
    monkeypatch.setattr(screening, "_KEPKABAN301_CAS", {"7440-22-4": [new]})
    assert screening.exempt_matches("Old Name (CAS 7440-22-4)") == []
    assert screening.exempt_matches("New Name (CAS 1310-73-2)") == []
