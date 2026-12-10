"""Synthetic GLHAC form excerpts and sparse-image regressions; no customer files."""
from io import BytesIO
from time import perf_counter

import docx
import pytest

from app import intake


FORM_ROWS = [
    ("Client Organization / Company Name 고객 기관/회사 이름", "JILGYUNGYI CO., LTD."),
    ("Client Name 고객 이름", "CHOI WON SEOG"),
    ("Office Phone 사무실 전화번호", "+82-2-1234-5678"),
    ("Cell Phone 핸드폰 전화번호", "+82-10-1234-5678"),
    ("Email Address 메일 주소", "office@example.test"),
    ("Address 회사 주소", "10 Example Road, Seoul, Republic of Korea"),
    ("City 도시", "Seoul"), ("Country 국가", "Republic of Korea"), ("ZIP Code 우편번호", "06725"),
    ("Person In Charge (PIC) Name 담당자 이름", "PARK TEST"),
    ("PIC Title 담당자 직책", "Quality Leader"),
    ("PIC MobilePhone 담당자 핸드폰 전화번호", "+82-10-1111-2222"),
    ("PIC Email Address 담당자 메일 주소", "pic@example.test"),
    ("Contact Person (CP) Name 업무담당자 이름", "LEE TEST"),
    ("CP Title 업무 담당자 직책", "Manager"),
    ("CP Mobile Phone 업무 담당자 핸드폰 전화번호", "+82-10-3333-4444"),
    ("CP Email Address 업무 담당자 메일 주소", "cp@example.test"),
    ("Registration Type 등록유형", "(Manufacturing industry / restaurant / cosmetic /\ncatering)\nCosmetic"),
    ("Aplication Type 신청유형", "(Regular / UAE / GSO)\nRegular"),
    ("Registration Status 등록현황", "(New / Renew / Development)\nRenew"),
    ("Product Type 제품유형", "(see on table Type Information)\nCosmetic"),
    ("Total Employee 총 직원 수", "39"),
    ("Production Capacity 생산능력", "Liquid Line: 200,000 units/month\nTablet Line: 2,500,000 tablets/month"),
]
FORM_TEXT = ("Notice\nGLHAC\nHeader\n(Form.1) Client Intake Form 고객 접수 양식\n" +
             "\n".join(label + "\n" + value for label, value in FORM_ROWS) +
             "\n(Form.2) Facility Data Form 시설 데이터 양식\nManufacturer Name 제조업체 이름\n"
             "JILGYUNGYI CO., LTD.\nManufacturer Address 제조업체 주소\n20 Factory Road, Uiwang, Korea\n")


@pytest.fixture
def ai_calls(monkeypatch):
    calls = []
    monkeypatch.setattr(intake.ai_local, "provider", lambda: "openai")
    monkeypatch.setattr(intake.ai_local, "llm_json", lambda *a, **kw: calls.append(a) or {
        "doc_type": "other", "confidence": .2, "fields": {}})
    return calls


@pytest.mark.parametrize("typed", [False, True])
def test_form12_titles_and_fields_are_deterministic(ai_calls, typed):
    result = (intake.parse_typed_text("application_form", "fORM 1 -2.docx", FORM_TEXT) if typed
              else intake.classify("fORM 1 -2.docx", FORM_TEXT))
    assert result["doc_type"] == "application_form"
    fields = result["fields"]
    assert fields["company_name"] == "JILGYUNGYI CO., LTD."
    assert fields["responsible_person"] == "CHOI WON SEOG"
    assert fields["address"] == "10 Example Road, Seoul, Republic of Korea"
    assert fields["office_phone"] == "+82-2-1234-5678"
    assert fields["phone"] == "+82-10-1234-5678"
    assert fields["email"] == "office@example.test"
    assert fields["pic_name"] == "PARK TEST" and fields["cp_email"] == "cp@example.test"
    assert fields["registration_type"] == fields["product_type"] == "Cosmetic"
    assert fields["application_type"] == "Regular" and fields["registration_status"] == "Renew"
    assert fields["employee_count"] == "39"
    assert "Tablet Line" in fields["production_capacity"]
    assert fields["factory_address"] == "20 Factory Road, Uiwang, Korea"
    assert not ai_calls


def test_form12_docx_merged_cells_are_not_repeated(ai_calls):
    document = docx.Document()
    document.add_paragraph("GLHAC")
    title = document.add_table(rows=1, cols=3)
    title.cell(0, 0).merge(title.cell(0, 2)).text = "(Form.1) Client Intake Form 고객 접수 양식"
    for label, value in FORM_ROWS:
        table = document.add_table(rows=1, cols=3)
        table.cell(0, 0).merge(table.cell(0, 2)).text = label + "\n" + value
    buf = BytesIO(); document.save(buf)
    text = intake.parse_file("fORM 1 -2.docx", buf.getvalue())
    assert text.count("JILGYUNGYI CO., LTD.") == 1
    assert intake.classify("fORM 1 -2.docx", text)["fields"]["registration_type"] == "Cosmetic"
    assert not ai_calls


@pytest.mark.parametrize("text", ["(Form.2) Facility Data Form 시설 데이터 양식\nManufacturer Name\nExample Co",
    "(Form.1) Client Intake Form 고객 접수 양식\nClient Name\nExample Person"])
def test_form_titles_are_recognized_individually(text):
    assert intake.refine_doctype_reason("scan.docx", None, text)[0] == "application_form"


@pytest.mark.parametrize("filename,text", [("JilGyungYi Pro.jpg", "역X3 70091X 2262"),
    ("JilGyungY 2Xi Innerbalance.jpg", "xx"),
    ("4.제품사진/JilGyungYi Pro.jpg", "xx")])
def test_sparse_product_images_are_photos_not_catalogues(ai_calls, monkeypatch, filename, text):
    monkeypatch.setenv("GLHAC_EDITION", "preassess")
    result = intake.classify(filename, text)
    assert result["doc_type"] == "product_photo"
    assert 0 < result["confidence"] < .5
    assert result["fields"]["_classification"]["review"] is True
    assert not result["fields"].get("product_names")
    assert not result["fields"].get("_empty")
    assert not ai_calls


def test_sparse_photo_fallback_never_hides_pdf_or_image_read_errors(ai_calls):
    assert intake.classify("empty.pdf", "")["doc_type"] == "other"
    text = intake._ParsedText("", {"_ocr_error": "CORRUPT"})
    result = intake.classify("broken.jpg", text)
    assert result["doc_type"] != "product_photo" and result["fields"]["_ocr_error"] == "CORRUPT"


def test_sparse_photo_guess_does_not_override_explicit_document_type(ai_calls):
    result = intake.parse_typed_text("nib_business_license", "scan.jpg", "")
    assert result["doc_type"] == "nib_business_license"
    assert result["fields"]["_empty"] and result["confidence"] == 0


@pytest.mark.parametrize("prefix", ["", "Form", "Form.1"])
def test_form_title_search_handles_long_whitespace_without_backtracking(prefix):
    from app.application_form import is_application_form
    text = "Ingredients\nWater | " + prefix + " " * 20000 + "x"
    started = perf_counter()
    assert not is_application_form(text)
    assert perf_counter() - started < .5


def test_form_verification_rechecks_labelled_strings_without_numeric_coercion(ai_calls):
    fields = intake.classify("fORM 1 -2.docx", FORM_TEXT)["fields"]
    fields["_autofill"] = {"changes": {"profile.office_phone": {
        "scope": "profile", "field": "office_phone", "value": fields["office_phone"], "status": "applied"}}}
    result = intake.verify_extraction("application_form", "fORM 1 -2.docx", FORM_TEXT, fields, "JILGYUNGYI CO., LTD.")
    assert result["verdict"] == "ok", result
    assert not ai_calls
    fields["employee_count"] = "999"
    result = intake.verify_extraction("application_form", "fORM 1 -2.docx", FORM_TEXT, fields)
    assert result["verdict"] == "fail"
    assert any(row["field"] == "employee_count" for row in result["field_issues"])


def test_korean_registration_references_cannot_override_msds_or_checklists():
    body = "\n".join(["Notice", "Notice", "Notice", "사업자등록증", "상호(법인명)", "대표자"])
    assert intake.refine_doctype_reason("", None, body)[0] is None
    body += "\n등록번호: 123-45-67890\n사업장 소재지: Example Road"
    assert intake.refine_doctype_reason("", None, "Material Safety Data Sheet\n" + body)[0] == "coa_msds"
