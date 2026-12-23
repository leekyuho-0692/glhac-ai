"""Same-row certificate metadata must not change operational intake candidates."""
import copy
import csv
import io
import subprocess
import types
from pathlib import Path

import pytest

from app import intake
from app.intake_write_service import FIELD_POLICIES, normalize_document_fields
from test_form_tables_and_llm_failure import _form5, _xlsx
from test_intake_cost import ID_LIST, MATRIX
from test_provider_parity import LLM, STRUCT
from test_scenario_review_final import material_table
from test_scenario_review_regressions import BROKEN_TABLES
from test_scenario_review_third import SCENARIO


@pytest.fixture(scope="module")
def origin_intake():
    """Load the full baseline module, retaining its own function globals."""
    source = subprocess.check_output(
        ["git", "show", "origin/main:app/intake.py"],
        cwd=Path(__file__).resolve().parents[1], text=True)
    module = types.ModuleType("app._intake_origin_main")
    module.__file__ = intake.__file__
    module.__package__ = "app"
    exec(compile(source, "origin/main:app/intake.py", "exec"), vars(module))
    return module


@pytest.fixture(autouse=True)
def offline_operational_intake(monkeypatch, origin_intake):
    monkeypatch.delenv("GLHAC_EDITION", raising=False)
    monkeypatch.setattr(intake.ai_local, "provider", lambda *a, **k: "none")
    monkeypatch.setattr(intake.ai_local, "llm_json", lambda *a, **k: {"error": "LLM_UNAVAILABLE"})
    for module in (intake, origin_intake):
        monkeypatch.setattr(module, "_lookup_zip", lambda *a, **k: None)


# The only authorized policy differences in the comparison corpus. Keep this
# explicit: deriving it from the new implementation could hide regressions.
ALLOWED_SUSPECTS = {
    "ID004": "certificate", "ID005": "certificate", "ID006": "certificate",
    "LPPOM-0012": "certificate", "ID12345": "certificate",
    "-": "empty", "N/A": "empty", "Supplier AG": "company", "Supplier GmbH": "company",
}


def assert_operational_parity(actual, expected):
    def candidates(result):
        return sorted(result["materials"] + [item["value"] for item in result["pending"]
                                              if item["kind"] == "material_names"])

    # Counts and exact spellings must survive, including all allowed suspects.
    assert candidates(actual) == candidates(expected)
    for value in set(candidates(actual)) & ALLOWED_SUSPECTS.keys():
        assert value not in actual["materials"]
        assert any(item["value"] == value and item.get("suspect") == ALLOWED_SUSPECTS[value]
                   for item in actual["pending"] if item["kind"] == "material_names")
    compared = []
    for result in (actual, expected):
        result = copy.deepcopy(result)
        result["materials"] = [name for name in result["materials"] if name not in ALLOWED_SUSPECTS]
        result["pending"] = [item for item in result["pending"]
                             if item["kind"] != "material_names" or item["value"] not in ALLOWED_SUSPECTS]
        compared.append(result)
    assert compared[0] == compared[1]


def test_mixed_certificate_csv_does_not_change_shared_table_detection(origin_intake):
    text = ("Nama Bahan, 할랄 인증번호\nPerisa Vanila, LPPOM-0012\n\n"
            "No | Nama Bahan | Produsen | Negara\n1 | Water | Bogasari | Indonesia")
    doc = {"doc_type": "material_list", "fields": {}, "text_full": text}
    expected = origin_intake.aggregate_fields([doc])
    actual = intake.aggregate_fields([doc])
    assert actual == expected
    assert "Water" in actual["materials"] + [item["value"] for item in actual["pending"]]
    assert next(item for item in actual["pending"] if item["value"] == "Bogasari")["suspect"] == "non_name_column"
    assert intake._material_certificate_mentions(text) == [{"name": "Perisa Vanila", "value": "LPPOM-0012"}]


@pytest.mark.parametrize("reverse", [False, True])
@pytest.mark.parametrize("separator", ["\n\n", "\r\n \t\r\n"])
def test_certificate_csv_detection_is_per_blank_line_block(reverse, separator):
    blocks = ["Nama Bahan,할랄 인증번호\nPerisa Vanila,LPPOM-0012",
              "Nama Bahan | No. Sertifikat Halal\nGelatin | HC-2345",
              "Nama Bahan\tSertifikat Halal\nFlavor Blend\t778899"]
    if reverse:
        blocks.reverse()
    mentions = intake._material_certificate_mentions(separator.join(blocks))
    assert {tuple(item.items()) for item in mentions} == {
        (("name", "Perisa Vanila"), ("value", "LPPOM-0012")),
        (("name", "Gelatin"), ("value", "HC-2345")),
        (("name", "Flavor Blend"), ("value", "778899")),
    }
    assert intake._material_certificate_mentions(blocks[0] + separator + "Unrelated | HC-9999") == mentions[:1]


@pytest.mark.parametrize("header", ["No. Sertifikat Halal", "Sertifikat Halal"])
def test_xlsx_preserves_certificate_mentions_in_metadata_and_original_text(origin_intake, header, monkeypatch):
    monkeypatch.setenv("GLHAC_EDITION", "preassess")
    raw = _xlsx({"Daftar Bahan": [["No", "Nama Bahan", "Produsen", "Negara", header],
                                [1, "Perisa Vanila", "PT Supplier", "Indonesia", "LPPOM-0012"]]})
    parsed = intake.parse_file("materials.xlsx", raw)
    baseline = origin_intake.parse_file("materials.xlsx", raw)
    assert str(parsed).split("[원문 시트]", 1)[0].rstrip() == str(baseline).rstrip()
    mentions = [{"name": "Perisa Vanila", "value": "LPPOM-0012"}]
    assert intake._material_certificate_mentions(str(parsed)) == mentions
    assert parsed.parse_fields["_material_cert_mentions"] == mentions
    for parse_method in ("classify", "parse_typed_text"):
        args = ("materials.xlsx", parsed) if parse_method == "classify" else ("material_list", "materials.xlsx", parsed)
        result = getattr(intake, parse_method)(*args)
        expected = getattr(origin_intake, parse_method)(*args[:-1], baseline)
        assert result["fields"]["_material_cert_mentions"] == mentions
        assert_operational_parity(intake.aggregate_fields([result]), origin_intake.aggregate_fields([expected]))
        without_mentions = copy.deepcopy(result)
        without_mentions["fields"].pop("_material_cert_mentions")
        assert intake.aggregate_fields([result]) == intake.aggregate_fields([without_mentions])
        assert FIELD_POLICIES["_material_cert_mentions"] == "replace"
        saved = normalize_document_fields(result["fields"])
        assert saved["_material_cert_mentions"] == mentions


def test_xlsx_mentions_keep_sheet_boundaries_and_skip_ambiguous_columns():
    header = ["No", "Nama Bahan", "Produsen", "Negara", "Sertifikat Halal"]
    row = [1, "Perisa Vanila", "PT Supplier", "Indonesia", 778899]
    raw = _xlsx({"First": [header, row, row],
                 "No header": [[2, "Gelatin", "PT Supplier", "Indonesia", "HC-unrelated"]],
                 "Ambiguous": [["Nama Bahan", "Material name", "Produsen", "Negara", "Sertifikat Halal"],
                               ["Gelatin", "Flavor Blend", "PT Supplier", "Indonesia", "HC-ambiguous"]]})
    parsed = intake.parse_file("materials.xlsx", raw)
    assert parsed.parse_fields["_material_cert_mentions"] == [{"name": "Perisa Vanila", "value": "778899"}]


@pytest.mark.parametrize("fixture", ["indonesian", "matrix", "form5", "scenario"])
@pytest.mark.parametrize("format", ["xlsx", "csv", "pipe", "tab", "space"])
@pytest.mark.parametrize("edition", ["", "preassess"])
def test_existing_table_fixtures_match_origin_main(origin_intake, fixture, format, monkeypatch, edition):
    monkeypatch.setenv("GLHAC_EDITION", edition)
    if fixture == "form5":
        import openpyxl
        wb = openpyxl.load_workbook(io.BytesIO(_form5(45)))
        try:
            rows = list(wb.active.values)
        finally:
            wb.close()
    else:
        rows = {"indonesian": ID_LIST, "matrix": MATRIX, "scenario": SCENARIO}[fixture]
    if format == "xlsx":
        raw = _xlsx({"Daftar Bahan": rows})
    elif format == "csv":
        buffer = io.StringIO()
        csv.writer(buffer).writerows(rows)
        raw = buffer.getvalue().encode()
    else:
        separator = {"pipe": " | ", "tab": "\t", "space": "  "}[format]
        raw = "\n".join(separator.join(str(cell) if cell is not None else "" for cell in row)
                        for row in rows).encode()
    filename = "Daftar Bahan." + (format if format in ("xlsx", "csv") else "txt")
    results = []
    for module in (intake, origin_intake):
        text = module.parse_file(filename, raw)
        result = module.parse_typed_text("material_list", filename, text)
        results.append((str(text), module.aggregate_fields([{**result, "text_full": text}])))
    actual_text, expected_text = results[0][0], results[1][0]
    if edition == "preassess" and format == "xlsx" and "[전성분표]" in expected_text:
        # The structured prefix is unchanged; raw cells now remain available to screening.
        assert actual_text.split("[원문 시트]", 1)[0].rstrip() == expected_text.rstrip()
        assert "[원문 시트]" in actual_text
        assert all(str(cell) in actual_text for row in rows for cell in row if cell is not None)
    else:
        assert actual_text == expected_text
    assert_operational_parity(results[0][1], results[1][1])


@pytest.mark.parametrize("tail,names", BROKEN_TABLES)
@pytest.mark.parametrize("source", ["structural", "llm"])
def test_existing_incomplete_table_fixtures_match_origin_main(origin_intake, tail, names, source):
    doc = {"doc_type": "material_list",
           "text": "원재료명  공급사  원산지  비고\n쌀가루  SupplierA  대한민국  확인\n" + tail,
           "fields": {"material_names": ["쌀가루", *names], "_sources": {"material_names": source}}}
    assert_operational_parity(intake.aggregate_fields([doc]), origin_intake.aggregate_fields([doc]))


@pytest.mark.parametrize("name", ["Lard", "Gelatin", "Turkey", "돼지", "알코올"])
@pytest.mark.parametrize("seq,delimiter", [("1-1", "|"), ("", "|"), ("-", ","), ("1\n2", ",")])
def test_existing_skipped_row_fixtures_match_origin_main(origin_intake, name, seq, delimiter):
    doc = {"doc_type": "material_list", "text": material_table(seq, name, delimiter),
           "fields": {"material_names": ["Water", name]}}
    assert_operational_parity(intake.aggregate_fields([doc]), origin_intake.aggregate_fields([doc]))


@pytest.mark.parametrize("docs", [[STRUCT], [LLM], [STRUCT, LLM], [LLM, STRUCT]])
def test_existing_provider_fixtures_match_origin_main(origin_intake, docs):
    assert_operational_parity(intake.aggregate_fields(docs), origin_intake.aggregate_fields(docs))


def test_allowed_suspicion_changes_preserve_every_candidate(origin_intake):
    names = ["Water", *ALLOWED_SUSPECTS]
    doc = {"doc_type": "material_list", "fields": {
        "material_names": names, "_sources": {"material_names": "structural"}}}
    assert_operational_parity(intake.aggregate_fields([doc]), origin_intake.aggregate_fields([doc]))
