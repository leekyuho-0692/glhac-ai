"""JilGyungYi regressions: synthetic excerpts only; no customer files or DB."""
import copy
import io
import subprocess
import types
from pathlib import Path

import openpyxl
import pytest

from app import intake, main as m, models, preassess_materials as pm, screening
from app.routers import preassess_edition as pe


PORK_FILE = "2. HYDROLYZED COLLAGEN SOLUTION(H)_Pork Free Statement.pdf"
PORK_TEXT = """Pork free statement
Product name: HYDROLYZED COLLAGEN SOLUTION(H)
We declare that all the materials involved in the product above are not
containing pork and/or its derivatives. Our equipment is free from pork and its derivatives.
"""
CERT_FILE = "2. OLIGO-HA 등 MUI 할랄 인증서.pdf"
CERT_TEXT = """SERTIFIKAT HALAL
Nomor Sertifikat
Certificate Number
ID00410028587300925
BADAN PENYELENGGARA JAMINAN PRODUK HALAL
Daftar Produk / Product Name
No
Nama Produk/ Product Name
15
Bio-Sodium Hyaluronate Powder(HMW)
16
Oligo-HA
17
PF1)Oligo-HA
Hal 2 / Total Produk: 22
"""
INSTRUCTIONS = ["1. 모든 자료는 한글과 영문 동시 기입", "2. 재료 유형 : 원재료 / 첨가제 / 가공보조제 / 세정제 / 포장제 등으로 기입",
                "3. 증빙서류는 보유시 기재 후 별도 파일로 제출", "※ 작성 시 참고사항"]



@pytest.fixture(autouse=True)
def feature_mode(monkeypatch):
    monkeypatch.setenv("GLHAC_EDITION", "preassess")

@pytest.fixture
def case(monkeypatch):
    monkeypatch.setenv("GLHAC_EDITION", "preassess")
    monkeypatch.setattr(intake.ai_local, "provider", lambda: "none")
    monkeypatch.setattr(intake.ai_local, "llm_json", lambda *a, **k: {"error": "LLM_UNAVAILABLE"})
    with m.SessionLocal() as db:
        c = models.CaseApplication(org_id="org_demo", company_name="Synthetic material regression")
        db.add(c); db.commit()
        yield db, c


def document(case, filename, names=(), text="", kind="coa_msds", fields=None):
    db, c = case
    values = {"material_names": list(names), "_sources": {"material_names": "llm"}, **(fields or {})}
    d = models.DocumentAsset(case_id=c.case_id, filename=filename, doc_type=kind,
        fields=values, text_full=text, text_excerpt=text[:300], confidence=.99)
    db.add(d); db.commit()
    return d


def projection(case):
    db, c = case
    return pm.project(pe._intake_sources(db, c, pe._documents(db, c.case_id)))


@pytest.mark.parametrize("kind", ["nib_business_license", "factory_registration", "application_form", "process_flow", "factory_layout", "other"])
def test_01_stored_registration_tail_remains_pending_without_becoming_composition(case, kind):
    hit = {"name": "Dog-derived material", "uid": "ing.dog", "status": "haram", "severity": "high"}
    d = document(case, "사업자등록증.pdf", text="사업자등록증\n개업연월일: 2020년 01월 01일", kind=kind,
                 fields={"_tail_screening": {"verdict": "high", "keyword_risk": "high", "haram_hits": [hit]}})
    assert not screening.screen_text(d.text_full)["haram_hits"]
    assert any(p.get("reason") == "source_risk" for p in m._pending_extractions(case[0], case[1].case_id))
    result = projection(case)
    assert result["rows"] == []
    assert result["risk_keywords"][0]["disposition"] == "not_reproduced"
    assert result["risk_keywords"][0]["needs_confirmation"]
    assert d.fields["_tail_screening"]["haram_hits"] == [hit]


@pytest.mark.parametrize("text", [PORK_TEXT, "pork free", "free from pork", "does not contain pork",
    "무돼지", "돼지 유래 성분 없음", "non-porcine", "Pork (swine) free"])
def test_02_negative_declaration_keeps_evidence_without_haram_hit(text):
    parsed = intake.parse_typed_text("supplier_declaration", PORK_FILE, text)
    scan = parsed["fields"]["_tail_screening"]
    assert not scan["haram_hits"]
    assert scan["negated_hits"] and all(item["evidence"] for item in scan["negated_hits"])
    assert screening.screen_text(text + ". Contains pork.")["haram_hits"]


def test_02_collagen_stays_pending_despite_pork_free(case):
    document(case, PORK_FILE, ["HYDROLYZED COLLAGEN SOLUTION(H)"], PORK_TEXT, "supplier_declaration")
    result = projection(case)
    assert len(result["rows"]) == 1 and result["rows"][0]["status"] == "needs_confirmation"
    assert result["negative_declarations"]
    assert not any(hit["uid"] == "ing.pork" for hit in result["risk_keywords"])


def test_03_ontology_concepts_stay_in_keyword_section_with_file_and_sentence(case):
    text = "Ingredients: Polyethylene\nFIRST AID\nDo not give alcoholic beverage.\nBlood plasma / hemoglobin test.\nBroth / stock (kaldu)."
    document(case, "포장재 정보/1차 포장(제품)_실린지(염료, MY-4582)_MSDS.pdf", ["Polyethylene"], text)
    document(case, "포장재 정보/2차 포장_Lid Paper_MSDS.pdf", text="Blood and kaldu in a warning paragraph.")
    result = projection(case)
    assert [row["name"] for row in result["rows"]] == ["Polyethylene"]
    assert {row["name"] for row in result["risk_keywords"]} >= {"Blood", "Alcoholic beverage"}
    assert all(row["filename"] and row["evidence"] for row in result["risk_keywords"])


def test_03_truncated_tail_detection_is_retained_for_review(case):
    hit = {"name": "Blood", "uid": "ing.blood", "status": "haram", "severity": "high"}
    document(case, "포장재 정보/2차 포장_Lid Paper_MSDS.pdf", text="Stored prefix only",
             fields={"_truncated": {"kind": "chars", "limit": 20000}, "_tail_screening": {
                 "verdict": "high", "keyword_risk": "high", "haram_hits": [hit]}})
    result = projection(case)
    assert result["rows"] == []
    assert result["risk_keywords"][0]["disposition"] == "evidence_unavailable"
    assert result["risk_keywords"][0]["needs_confirmation"]


def test_06_one_row_preserves_every_use_group(case):
    for filename in ["Form 3-10.xlsx", "포장재 정보/실린지_MSDS.pdf", "제조 관련 물질/Cleaning_MSDS.pdf"]:
        document(case, filename, ["Water"], kind="material_list" if filename.endswith("xlsx") else "coa_msds")
    row, = projection(case)["rows"]
    assert row["groups"] == list(pm.GROUPS)
    assert {source["group"] for source in row["sources"]} == set(pm.GROUPS)


def test_06_explicit_sheet_aliases_preserve_row_identity(case):
    document(case, "Form 3-10.xlsx", ["은행나무잎추출물"], kind="material_list", fields={"_sheet_forms": [
        {"form": 5, "sheet": "Form.5 사용재료 목록표", "materials": [{"row": 8,
            "names": ["은행나무잎추출물", "Ginkgo Biloba Leaf Extract"]}]}]})
    row, = projection(case)["rows"]
    assert row["original_names"] == ["은행나무잎추출물", "Ginkgo Biloba Leaf Extract"]
    assert row["status"] == "needs_confirmation"


def test_06_merged_registrations_retain_the_stricter_decision_and_original_records(case):
    db, c = case
    db.add_all([models.Material(case_id=c.case_id, name="Polyethylene", screen_result="PASS", screen_status="halal"),
                models.Material(case_id=c.case_id, name="폴리에틸렌", screen_result="BLOCK", screen_status="haram")])
    db.commit()
    row, = projection(case)["rows"]
    assert row["screen_result"] == "BLOCK" and row["needs_confirmation"]
    assert len(row["registered_assessments"]) == 2 and len(row["material_ids"]) == 2
    assert {m.screen_result for m in db.query(models.Material).filter_by(case_id=c.case_id)} == {"PASS", "BLOCK"}


def test_06_generic_alcohol_is_not_assumed_to_be_ethanol(case):
    document(case, "제조 관련 물질/Cleaning_MSDS.pdf", ["Alcohol", "Ethanol"])
    rows = projection(case)["rows"]
    assert len(rows) == 2 and all(r["status"] == "needs_confirmation" for r in rows)


def workbook(sheets):
    wb = openpyxl.Workbook(); wb.remove(wb.active)
    for title, rows in sheets.items():
        ws = wb.create_sheet(title)
        for row in rows:
            ws.append(row)
    buffer = io.BytesIO(); wb.save(buffer); wb.close()
    return buffer.getvalue()


def test_04_form_guidance_is_excluded_at_numbered_row_boundary():
    raw = workbook({"Form.5 사용재료 목록표": [
        ["No", "Nama Bahan (Material Name)\n재료명", "Produsen", "Negara"],
        [1, "1,3-BG", "Synthetic Supplier", "Japan"],
        *[[None, note] for note in INSTRUCTIONS], [2, "Water", "Supplier", "Korea"]]})
    parsed = intake.parse_file("Form 3-10.xlsx", raw)
    assert intake._parse_ingredient_markers(parsed)[1] == ["1,3-BG", "Water"]
    assert all(note in parsed for note in INSTRUCTIONS)
    assert not any(note in intake._parse_ingredient_markers(parsed)[1] for note in INSTRUCTIONS)


def test_04_legacy_guidance_and_suspects_are_retained_with_reasons(case, monkeypatch):
    monkeypatch.setenv("GLHAC_EDITION", "preassess")
    values = INSTRUCTIONS + ["Korea", "-", "", None]
    doc = document(case, "Form 3-10.xlsx", kind="material_list", fields={"_material_pending": [{"value": v} for v in values]})
    before = copy.deepcopy(doc.fields)
    result = projection(case)
    assert result["rows"] == []
    assert set(INSTRUCTIONS + ["Korea"]) == {p["value"] for p in result["suspects"]}
    assert all(p["suspect"] == "form_instruction" for p in result["suspects"] if p["value"] in INSTRUCTIONS)
    assert doc.fields == before


def test_05_groups_follow_documents_and_animal_additives_stay_pending(case):
    document(case, "Form 3-10.xlsx", ["정제수"], kind="material_list")
    document(case, "포장재 정보/2차 포장_PET_MSDS.pdf", ["PET", "EBS", "칼슘 스테아레이트", "Zn-St", "아크라왁스"])
    document(case, "제조 관련 물질/8.2 Cleaning Alcohol/Ethyl alcohol_MSDS.pdf", ["Ethanol"])
    result = projection(case)
    assert {g["key"] for g in result["groups"] if g["count"]} == set(pm.GROUPS)
    assert next(r for r in result["rows"] if r["name"] == "Ethanol")["group"] == "processing_aid"
    additives = [r for r in result["rows"] if any(n in ("EBS", "칼슘 스테아레이트", "Zn-St", "아크라왁스") for n in r["original_names"])]
    assert len(additives) == 3 and all(r["status"] == "needs_confirmation" for r in additives)


@pytest.mark.parametrize("names", [
    ["Polyethylene", "폴리에틸렌", "에텐 단일중합체"], ["TiO2", "이산화티타늄", "Titanium dioxide"],
    ["CaCO3", "Limestone"], ["EBS", "Ethylene bis stearamide", "N,N'-Ethylenebisstearamide", "아크라왁스"],
    ["1,3-BG", "Butylene Glycol"], ["PET", "Polyethylene terephthalate", "Poly(ethylene terephthalate)", "폴리에틸렌테레프탈레이트"],
    ["EBS", "아크라왁스 C(ACRAWAX C)", "N,N'-에틸렌 다이스테아라마이드", "에틸렌 비스-스테아라마이드(ETHYLENE BIS-STEARAMIDE)"],
    ["Polyethylene", "에텐, 단일중합체(Ethene, homopolymer)"],
    ["Ethanol", "Ethyl alcohol"],
])
def test_06_synonyms_are_one_row_with_every_original_name_and_source(case, names):
    for i, name in enumerate(names):
        document(case, f"포장재 정보/{i}_MSDS.pdf", [name])
    result = projection(case)
    assert len(result["rows"]) == 1
    row = result["rows"][0]
    assert set(row["original_names"]) == set(names) and len(row["sources"]) == len(names)
    receipt = pe._intake_check(*case, "ko")
    assert len(receipt["materials"]["needs_confirmation"]) == 1


@pytest.mark.parametrize("name", ["정제수", "Titanium dioxide", "소듐클로라이드", "CaCO3"])
def test_07_known_low_risk_materials_remain_visible_without_blanket_certificate_request(case, name):
    document(case, "Form 3-10.xlsx", [name], kind="material_list")
    row, = projection(case)["rows"]
    assert row["status"] == "low_risk" and not row["needs_confirmation"]
    assert not [a for a in pe._intake_check(*case, "ko")["actions"] if a["code"] == "material_evidence"]


@pytest.mark.parametrize("name", ["Collagen", "Calcium stearate", "Glycerin", "Peptone", "유산균 배양액", "Ethanol", "Unknown synthetic blend",
    "병풀추출물", "Butylene Glycol", "PET", "알로에베라잎추출물", "은행나무잎추출물",
    "참당귀뿌리추출물", "코치닐선인장추출물", "티트리잎추출물", "페퍼민트잎추출물"])
def test_07_animal_fermentation_alcohol_and_unknowns_require_confirmation(case, name):
    document(case, "Form 3-10.xlsx", [name], kind="material_list")
    assert projection(case)["rows"][0]["status"] == "needs_confirmation"


def test_08_certificate_matches_body_product_and_preserves_receipt_only_boundary(case):
    document(case, "Form 3-10.xlsx", ["OLIGO-HA", "Unlisted material"], kind="material_list")
    cert = document(case, CERT_FILE, text=CERT_TEXT, kind="halal_certificate")
    rows = {r["name"]: r for r in projection(case)["rows"]}
    row = rows["OLIGO-HA"]
    assert row["status"] == "certificate_linked"
    assert row["certificates"][0]["number"] == "ID00410028587300925"
    assert row["certificates"][0]["issuer"] == "BPJPH"
    assert row["certificates"][0]["document_id"] == cert.document_id
    assert row["certificate_review_required"] and row["certificates"][0]["validity"] == "not_verified"
    assert not rows["Unlisted material"]["certificates"]
    receipt = pe._intake_check(*case, "ko")
    linked = next(r for r in receipt["materials"]["needs_confirmation"] if r["name"] == "OLIGO-HA")
    assert linked["certificate_linked"] and linked["certificate_issuers"] == ["BPJPH"]
    assert "screen_result" not in linked and "status" not in linked


@pytest.mark.parametrize("text", ["SERTIFIKAT HALAL\nCertificate No: ID00410028587300925\nIssuer: MUI\nProduct Name: OTHER",
                                    "Application for Halal Certificate\nProduct Name: OLIGO-HA"])
def test_08_filename_or_application_alone_cannot_link_certificate(case, text):
    document(case, "Form 3-10.xlsx", ["OLIGO-HA"], kind="material_list")
    document(case, CERT_FILE, text=text, kind="halal_certificate")
    assert not projection(case)["rows"][0]["certificates"]


def test_09_only_halal_measurements_drive_draft_warnings(case):
    db, c = case
    document(case, "Form 3-10.xlsx", ["Water"], kind="material_list")
    for key in ("arsenic_ppm", "cadmium_ppm", "lead_ppm", "mercury_ppm"):
        db.add(models.MaterialMeasurement(case_id=c.case_id, param_key=key, value=None, verdict="review"))
    db.commit()
    draft = pe._build_draft(db, c, pe._documents(db, c.case_id))
    section = draft["sections"]["materials"]
    assert len(section["other_measurements"]) == 4 and section["verdict"] == "ready"
    assert not [g for g in draft["grounds"] if g["code"].startswith("MEASUREMENT_")]
    assert len(m._quant_blockers(db, c.case_id)) == 4  # Main assessment policy is unchanged.
    db.add(models.MaterialMeasurement(case_id=c.case_id, param_key="ethanol_pct", value=None, verdict="review")); db.commit()
    draft = pe._build_draft(db, c, pe._documents(db, c.case_id))
    assert draft["sections"]["materials"]["verdict"] == "ready"
    assert [g for g in draft["grounds"] if g["code"].startswith("MEASUREMENT_")]
    assert not any(g["blocking"] for g in draft["grounds"])


def test_10_multisheet_reads_form3_and_preserves_form5_and_operating_boundaries(monkeypatch):
    monkeypatch.setenv("GLHAC_EDITION", "preassess")
    monkeypatch.setattr(intake.ai_local, "provider", lambda: "none")
    form5 = [["Form.5 List of materials used"], ["No", "Nama Bahan\n재료명", None, "Produsen", "Negara"],
             [None, "KOR", "ENG"], [1, "정제수", "Water", "Supplier", "Korea"], [2, "OLIGO-HA", "OLIGO-HA", "Supplier", "Korea"]]
    sheets = {"Form.3 제품 목록": [["Form.3 List of all products produced"],
        ["NO", "Product Name / Brand\n제품명", None, "Apply for halal certification"], [None, "KOR", "ENG"],
        [1, "질경이 프로", "JilGyungYi Pro", "YES"], [2, "질경이 이너밸런스", "JilGyungYi Innerbalance", "YES"]],
        "Form.5 사용재료 목록표": form5, "Form.9 재료 보관 기록": [["Form.9 Ingredient Storage Records"],
        ["No", "Ingredient Name", "Brand & Manufacturer", "Quantity"], [1, "Storage only ingredient", "Supplier", 20]]}
    single = intake.parse_file("Form 5.xlsx", workbook({"Form.5 사용재료 목록표": form5}))
    parsed = intake.parse_file("Form 3-10.xlsx", workbook(sheets))
    prods, mats = intake._parse_ingredient_markers(parsed)
    assert mats == intake._parse_ingredient_markers(single)[1] == ["정제수", "OLIGO-HA"]
    assert prods == ["질경이 프로", "JilGyungYi Pro", "질경이 이너밸런스", "JilGyungYi Innerbalance"]
    result = intake.classify("Form 3-10.xlsx", parsed)
    assert result["fields"]["product_names"] == prods
    assert {row["form"] for row in result["fields"]["_sheet_forms"]} == {3, 5, 9}
    aggregate = intake.aggregate_fields([{**result, "text_full": parsed}])
    assert len(aggregate["product_aliases"]) == 2
    assert "Storage only ingredient" not in str(aggregate)


def origin_module(path, name):
    source = subprocess.check_output(["git", "show", "origin/main:" + path], cwd=Path(__file__).resolve().parents[1], text=True)
    module = types.ModuleType(name); module.__file__ = str(Path(__file__).resolve().parents[1] / path)
    module.__package__ = "app"
    exec(compile(source, "origin/main:" + path, "exec"), vars(module))
    return module


def test_origin_main_shared_boundary_comparison(case):
    old = origin_module("app/screening.py", "app._accuracy_origin_screening")
    old.load_ontology(case[0])
    # Existing positive and negative cases preserve the full material decision.
    for name in ["Pork", "Collagen", "Ethanol", "Water", "Polyethylene", "non-porcine gelatin",
                 "free from pork, contains lard", "개업연월일"]:
        assert screening.screen_merged(name) == old.screen_merged(name), name
    # The shared main screener now masks these declarations too.
    assert screening.screen_text(PORK_TEXT)["haram_hits"] == old.screen_text(PORK_TEXT)["haram_hits"] == []
    old_intake = origin_module("app/intake.py", "app._accuracy_origin_intake")
    raw = workbook({"Form.5 사용재료 목록표": [["No", "Nama Bahan", "Produsen", "Negara"], [1, "Water", "Supplier", "Korea"]]})
    assert old_intake._parse_ingredient_markers(old_intake.parse_file("Form 5.xlsx", raw)) == intake._parse_ingredient_markers(intake.parse_file("Form 5.xlsx", raw))


def test_origin_main_non_material_and_guidance_differences_are_explicit(case):
    old_sm = origin_module("app/state_machine.py", "app._accuracy_origin_state_machine")
    hit = {"name": "Dog-derived material", "uid": "ing.dog", "status": "haram", "severity": "high"}
    document(case, "사업자등록증.pdf", text="개업연월일: 2020-01-01", kind="nib_business_license",
        fields={"_tail_screening": {"verdict": "high", "keyword_risk": "high", "haram_hits": [hit]}})
    db, c = case
    assert any(p["value"] == hit["name"] for p in old_sm.pending_extractions(db, c.case_id))
    assert m._pending_extractions(db, c.case_id) == old_sm.pending_extractions(db, c.case_id)
    old = origin_module("app/intake.py", "app._accuracy_origin_intake_guidance")
    raw = workbook({"Form.5 사용재료 목록표": [["No", "Nama Bahan", "Produsen", "Negara"],
        [1, "Water", "Supplier", "Korea"], [None, INSTRUCTIONS[0]]]})
    before = old.parse_file("Form 3-10.xlsx", raw)
    after = intake.parse_file("Form 3-10.xlsx", raw)
    assert INSTRUCTIONS[0] in before and INSTRUCTIONS[0] in after
    assert old._parse_ingredient_markers(before)[1] == intake._parse_ingredient_markers(after)[1] == ["Water"]
