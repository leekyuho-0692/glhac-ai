"""Anonymous intake, real material tiers, delivery and supplier evidence policy."""
import base64
import hashlib
import json
import re
import struct
import subprocess
import zipfile
import zlib
from contextlib import contextmanager
from datetime import date, datetime, timedelta
from html import escape
from io import BytesIO
from pathlib import Path

import anyio
import fitz
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import text

from app import cert_verify, intake, mail_features, main as m, models, preassess_quick_check as qc
from app.db import SessionLocal
from app.routers import preassess_edition as pe
from test_preassess_edition import actors


@pytest.fixture(autouse=True)
def isolated_quick_check(monkeypatch):
    monkeypatch.delenv("GLHAC_QC_LINE_LABELS", raising=False)
    monkeypatch.setenv("GLHAC_EDITION", "preassess")
    monkeypatch.setenv("GLHAC_RATE_LIMIT_PER_MIN", "0")
    monkeypatch.delenv("GLHAC_SMTP_HOST", raising=False)
    monkeypatch.setattr(mail_features, "_hits", {})
    monkeypatch.setattr(m, "_RL_WRITE_HITS", {})
    monkeypatch.setattr(m, "_PUBLIC_OCR_HITS", {})


def test_document_ai_labels_use_only_original_lines():
    text = ("INCI Name\n\n /Water; \nGlycerin\n1,2-Hexanediol\nBeta-Glucan\n"
            "Brassica Oleracea Italica (Broccoli) Extract /\nAppearance: clear")
    result = qc.document_ingredients(text, labeler=lambda _: {
        1: "meta", **{n: "ingredient" for n in range(2, 7)}, 7: "spec"})
    assert result["mode"] == "ai_labeled"
    assert result["ingredients_text"] == ("Water\nGlycerin\n1,2-Hexanediol\nBeta-Glucan\n"
        "Brassica Oleracea Italica (Broccoli) Extract")


@pytest.mark.parametrize("role", ["statement", "spec", "meta", "other", "ingredient"])
def test_document_ai_labels_never_remove_risk(role):
    text = "Water\ncontains pork gelatin\n에탄올"
    baseline = qc.document_ingredients(text)
    result = qc.document_ingredients(text, labeler=lambda _: {1: "ingredient", 2: role})
    assert result["mode"] == "ai_labeled"
    if role == "ingredient":
        assert result["ingredients_text"] == "Water\ncontains pork gelatin"
        assert result["risk_text"] == "에탄올"
        rows = qc.analyze(result["ingredients_text"])["rows"]
        assert any(row.get("restrictions") or any(b["key"] == "qc_basis_risk"
                   for b in row.get("basis", [])) for row in rows)
    else:
        assert result["ingredients_text"] == "Water"
        assert result["risk_text"] == baseline["risk_text"]


@pytest.mark.parametrize("result", [None, {}, "bad JSON", {999: "ingredient"}, {True: "ingredient"},
    {1: "unknown"}, {"labels": [{"n": 1, "role": "ingredient"}]}])
def test_document_invalid_labeler_matches_baseline(result):
    text = "Water\ncontains pork gelatin"
    assert qc.document_ingredients(text, labeler=lambda _: result) == qc.document_ingredients(text)


@pytest.mark.parametrize("text,labels", [
    ("사업자등록증\n등록번호: 123-45-67890\n상호: 한빛식품", {1: "meta", 2: "meta", 3: "meta"}),
    ("Water\ncontains pork gelatin", {2: "statement"}),
    ("///\ncontains pork gelatin", {1: "ingredient", 2: "statement"}),
])
def test_document_ai_labels_without_ingredients_match_baseline(text, labels):
    baseline = qc.document_ingredients(text)
    assert baseline["mode"] == "full_no_label"
    assert baseline["ingredients_text"] == ""
    assert qc.document_ingredients(text, labeler=lambda _: labels) == baseline


def test_document_ai_empty_ingredient_at_size_limit_is_not_truncated():
    ingredient = "a" * 20000
    result = qc.document_ingredients(ingredient + "\n///", labeler=lambda _: {
        1: "ingredient", 2: "ingredient"})
    assert result == {"ingredients_text": ingredient, "risk_text": qc._document_risk_lines("///"),
                      "mode": "ai_labeled", "truncated": False}


def test_document_labeler_exception_matches_baseline():
    def fail(text):
        raise TimeoutError("private diagnostic")
    text = "Water\ncontains pork gelatin"
    assert qc.document_ingredients(text, labeler=fail) == qc.document_ingredients(text)


@pytest.mark.parametrize("text", ["Ingredients: Water", "Ingredients: Water\nStorage: contains pork gelatin",
    "[원재료목록]\n정제수\n[제품목록]\n제품명 | 제품"])
def test_document_sections_do_not_call_labeler(text):
    baseline = qc.document_ingredients(text)
    assert baseline["mode"] in {"section", "full_risk_outside"}
    assert qc.document_ingredients(text, labeler=lambda _: pytest.fail("Section called GPT")) == baseline


def test_document_unseen_tail_and_oversized_ingredients_keep_risks(monkeypatch):
    # Isolate the partition from the classifier: every line is a risk here.
    monkeypatch.setattr(qc, "_document_risk_lines", lambda text: "\n".join(
        line for line in text.splitlines() if line.strip()))
    lines = ["x" * 299 + "/"] * 100 + ["contains pork gelatin"]
    result = qc.document_ingredients("\n".join(lines), labeler=lambda _: {n: "ingredient" for n in range(1, 102)})
    assert len(result["ingredients_text"]) <= 20000
    assert result["truncated"] is True
    assert len(result["ingredients_text"].splitlines()) + len(result["risk_text"].splitlines()) == len(lines)
    assert all(line == "x" * 299 or line == "contains pork gelatin"
               for line in result["ingredients_text"].splitlines())
    assert qc.document_ingredients("\n".join(["Water"] * 400 + ["contains pork gelatin"]),
        labeler=lambda _: {1: "ingredient", 401: "ingredient"})["risk_text"].endswith("contains pork gelatin")


@pytest.mark.parametrize("elapsed,expected_timeout", [(0, 25), (40, 15), (50, 5), (51, None)])
def test_quick_extract_ai_budget(client, extract_parser, monkeypatch, elapsed, expected_timeout):
    from types import SimpleNamespace
    from app import preassess_line_labels

    now = [pe.time.monotonic()]
    monkeypatch.setattr(pe, "time", SimpleNamespace(monotonic=lambda: now[0]))
    text = "INCI Name\nWater /\ncontains pork gelatin"
    def parse(*args, **kwargs):
        now[0] += elapsed
        return text
    monkeypatch.setattr(intake, "parse_file", parse)
    calls = []
    def labeler(text, *, timeout):
        calls.append(timeout)
        return {2: "ingredient", 3: "statement"}
    monkeypatch.setattr(preassess_line_labels, "label_lines", labeler)
    response = client.post("/pe/quick-check/extract", json=extract_payload())
    assert response.status_code == 200
    assert calls == ([] if expected_timeout is None else [expected_timeout])
    assert response.json()["risk_text"] == "contains pork gelatin"
    assert response.json()["mode"] == ("full_no_label" if expected_timeout is None else "ai_labeled")
    assert response.json()["ingredients_text"] == ("" if expected_timeout is None else "Water")


@pytest.mark.parametrize("response", ["broken JSON", '{"labels":[{"n":999,"role":"ingredient"}]}',
    '{"labels":[{"n":2,"role":"ingredient","text":"invented"},{"n":3,"role":"statement"}]}'])
def test_quick_extract_mock_gpt_contract(client, extract_parser, monkeypatch, response):
    text = "INCI Name\nWater /\ncontains pork gelatin"
    extract_parser["text"] = text
    baseline = qc.document_ingredients(text)
    monkeypatch.setenv("GLHAC_QC_LINE_LABELS", "1")
    monkeypatch.setattr(intake.ai_local, "provider", lambda: "openai")
    calls = []
    def chat(*args):
        calls.append(args)
        return response
    monkeypatch.setattr(intake.ai_local, "_openai_chat", chat)
    result = client.post("/pe/quick-check/extract", json=extract_payload()).json()
    assert len(calls) == 1
    if "invented" in response:
        assert result["mode"] == "ai_labeled" and result["ingredients_text"] == "Water"
        assert result["risk_text"] == "contains pork gelatin"
    else:
        assert {key: result[key] for key in baseline} == baseline


@pytest.fixture
def client():
    with TestClient(m.app) as client:
        yield client


def payload(**changes):
    return {"company": "한빛식품", "email": "contact@example.com", "phone": "010-1234-5678",
            "product": "검사제품", "category": "food", "category_other": "",
            "ingredients": "소듐벤조에이트, 젤라틴; 레몬추출물\n알수없는원료xyz", "consent": True,
            "lang": "ko", **changes}


def image_bytes(format="PNG"):
    from PIL import Image
    output = BytesIO()
    Image.new("RGB", (2, 2), "white").save(output, format=format)
    return output.getvalue()


def pdf_bytes(pages=1, encrypted=False, restricted=False):
    import fitz
    with fitz.open() as document:
        for _ in range(pages):
            document.new_page().insert_text((72, 72), "Ingredients: water")
        options = {"encryption": fitz.PDF_ENCRYPT_AES_256, "owner_pw": "owner",
                   "user_pw": "reader" if encrypted else "", "permissions": fitz.PDF_PERM_ACCESSIBILITY
                   } if encrypted or restricted else {}
        return document.tobytes(**options)


def office_bytes(ext):
    output = BytesIO()
    if ext == "docx":
        from docx import Document
        document = Document()
        document.add_paragraph("Ingredients: water")
        document.save(output)
    else:
        from openpyxl import Workbook
        workbook = Workbook()
        workbook.active.append(["Ingredients", "water"])
        workbook.save(output)
        workbook.close()
    return output.getvalue()


_PNG = image_bytes()


def extract_payload(filename="ingredients.png", raw=_PNG):
    return {"filename": filename, "file_b64": base64.b64encode(raw).decode()}


@pytest.fixture
def extract_parser(monkeypatch):
    def no_ai(*args, **kwargs):
        pytest.fail("Public extraction must never enter an AI path")
    for name in ("provider", "llm_json"):
        monkeypatch.setattr(intake.ai_local, name, no_ai)
    for name in ("classify", "_classify_text", "parse_typed_text", "_parse_typed_text"):
        monkeypatch.setattr(intake, name, no_ai)
    parsed = {"text": "제품명: 검사제품\n원재료명 및 함량：정제수, 돼지젤라틴, 에탄올\n영양정보: 100kcal", "calls": []}
    def parse(filename, raw, *, ocr_sink=None):
        parsed["calls"].append((filename, raw))
        if parsed.get("error"):
            raise parsed["error"]
        return parsed["text"]
    monkeypatch.setattr(intake, "parse_file", parse)
    return parsed


def extracted(ingredients_text="", **changes):
    return {"ok": True, "ingredients_text": ingredients_text, "risk_text": "", "mode": "section",
            "truncated": False, "kind": "other", "kind_key": "qc_kind_other",
            "company_name": None, "product_name": None, "category": None, **changes}


def test_quick_extract_png_fills_product_and_ingredients_without_saving(client, extract_parser, monkeypatch):
    analyze, discarded = qc.analyze, []
    def check_outside(raw):
        discarded.append(raw)
        return analyze(raw)
    monkeypatch.setattr(qc, "analyze", check_outside)
    with SessionLocal() as db:
        count = db.query(models.PreassessQuickCheck).count()
    response = client.post("/pe/quick-check/extract", json=extract_payload())
    assert response.status_code == 200
    assert response.json() == extracted("정제수, 돼지젤라틴, 에탄올", product_name="검사제품")
    assert extract_parser["calls"] == [("upload.png", _PNG)]
    assert {"제품명: 검사제품", "영양정보: 100kcal"} <= set(discarded)
    assert not any(word in chunk for chunk in discarded for word in ("돼지젤라틴", "에탄올"))
    with SessionLocal() as db:
        assert db.query(models.PreassessQuickCheck).count() == count


@pytest.mark.parametrize("filename", ["label.JPG", "label.JpEg", "label.PDF", "label.Docx", "label.XLSX"])
def test_quick_extract_supported_signatures(client, extract_parser, filename):
    ext = filename.rsplit(".", 1)[-1].lower()
    raw = image_bytes("JPEG") if ext in {"jpg", "jpeg"} else pdf_bytes() if ext == "pdf" else office_bytes(ext)
    response = client.post("/pe/quick-check/extract", json=extract_payload(filename, raw))
    assert response.status_code == 200 and response.json()["ok"] is True
    assert extract_parser["calls"] == [(f"upload.{ext}", raw)]


def test_quick_extract_without_heading_keeps_only_risk_lines(client, extract_parser):
    extract_parser["text"] = "정제수, 돼지, 에탄올\n영양성분: 별도 표시\n출처 확인 필요"
    response = client.post("/pe/quick-check/extract", json=extract_payload())
    assert response.status_code == 200
    assert response.json() == extracted(mode="full_no_label", risk_text="정제수, 돼지, 에탄올")


def test_quick_extract_bilingual_sections_keep_risks_and_stop_at_next_heading(client, extract_parser):
    extract_parser["text"] = ("제품명 검사제품 원재료명 및 함량: 정제수, 돼지, 에탄올 내용량: 100g\n"
                             "Ingredients：pork gelatin, ethanol\nStorage: cool\n"
                             "Komposisi: babi, etanol Nutrition: 10 kcal\nBahan: air\nManufactured: example")
    response = client.post("/pe/quick-check/extract", json=extract_payload())
    assert response.status_code == 200
    assert response.json() == extracted("정제수, 돼지, 에탄올\npork gelatin, ethanol\nbabi, etanol\nair")


@pytest.mark.parametrize("company,risk", [("한빛식품", ""), ("돼지국밥 상사", "상호: 돼지국밥 상사")])
def test_quick_extract_business_registration_only_fills_company_and_keeps_risks(client, extract_parser, company, risk):
    extract_parser["text"] = f"사업자등록증\n등록번호: 123-45-67890\n상호: {company}\n대표자: 홍길동\n사업장 소재지: 서울"
    response = client.post("/pe/quick-check/extract", json=extract_payload())
    assert response.status_code == 200
    assert response.json() == extracted(mode="full_no_label", kind="nib_business_license",
        kind_key="qc_kind_nib_business_license", company_name=company, risk_text=risk)


@pytest.mark.parametrize("text,kind,product,category", [
    ("식품(식품첨가물) 품목제조보고서\n제품명: 합성쿠키\n원재료명: 밀가루, 설탕",
     "manufacturing_report", "합성쿠키", "food"),
    ("식품 품목제조보고서\n제품명: 합성쿠키\n원재료명: 밀가루, 설탕",
     "manufacturing_report", "합성쿠키", "food"),
    ("품목제조보고서\n제품명: 합성제품\n원재료명: 정제수", "manufacturing_report", "합성제품", None),
    ("제품 규격서\n제품명: 합성로션\n전성분: 정제수", "product_specification", "합성로션", None),
    ("Product specification\nProduct name: Example cream\nIngredients: water", "product_specification", "Example cream", None),
    ("Spesifikasi produk\nNama produk: Krim contoh\nKomposisi: air", "product_specification", "Krim contoh", None),
    ("화장품 제조판매업 등록증\n상호: 합성회사", "cosmetics_registration", None, "cosmetics"),
    ("제품 규격서\n제품명: 합성원료\n화장품 제조판매업 등록번호: 123",
     "product_specification", "합성원료", None),
    ("제품 규격서\n제품명: A\n제품명: B\n원재료명: 정제수", "product_specification", None, None),
    ("설명 자료\n제품명: 식품과 화장품\n연락처: 010-0000-0000", "other", None, None),
])
def test_quick_extract_rules_only_document_hints(client, extract_parser, text, kind, product, category):
    extract_parser["text"] = text
    result = client.post("/pe/quick-check/extract", json=extract_payload("사업자등록증.png")).json()
    assert result["ok"] and result["kind"] == kind
    assert result["product_name"] == product and result["category"] == category
    assert result["company_name"] is None
    assert "email" not in result and "phone" not in result
    assert "text" not in result and "label_found" not in result


@pytest.mark.parametrize("label", ["제품명", "품명", "상품명", "Product name"])
@pytest.mark.parametrize("separator", ["\n", " "])
def test_quick_extract_ingredient_label_fills_product(client, extract_parser, label, separator):
    ingredients = "소맥분, 양배추, 돼지고기" if separator == "\n" else "소맥분, 돼지고기"
    extract_parser["text"] = separator.join([
        f"{label}: 시험용 만두", f"원재료명: {ingredients}", "내용량: 500g"])
    response = client.post("/pe/quick-check/extract", json=extract_payload())
    assert response.status_code == 200
    assert response.json() == extracted(ingredients, product_name="시험용 만두" if separator == "\n" else None)


@pytest.mark.parametrize("heading,product", [
    ("표시사항 제품명: 시험용 만두", None),
    ("제품명 | 시험용 만두 | 내용량 | 500g", None),
    ("Product name (Korean): 시험용 만두", "시험용 만두"),
    ("제품명: A만두\n제품명: B만두", None),
    ("제품명: A만두 제품명: B만두", None),
    ("제품명: A만두\n표시사항 제품명: B만두", None),
    ("제품명: A만두 품명: B만두", None),
    ("제품명 | 분류 | 비고", None),
    ("품명 | Category | Note", None),
])
def test_quick_extract_ingredient_product_candidates(client, extract_parser, heading, product):
    extract_parser["text"] = heading + "\n원재료명: 소맥분, 돼지고기\n내용량: 500g"
    result = client.post("/pe/quick-check/extract", json=extract_payload()).json()
    assert result == extracted("소맥분, 돼지고기", product_name=product)


def test_quick_extract_ingredient_product_keeps_outside_risk(client, extract_parser):
    extract_parser["text"] = "제품명: 시험용 만두\n돼지\n원재료명: 소맥분\n내용량: 500g"
    result = client.post("/pe/quick-check/extract", json=extract_payload()).json()
    assert result == extracted(extract_parser["text"], mode="full_risk_outside", product_name="시험용 만두")


@pytest.mark.parametrize("marker", ["[원재료목록]", "[원재료 확인대기]", "[전성분표]"])
def test_document_product_uses_office_ingredient_markers_for_other_kind(monkeypatch, extract_parser, marker):
    monkeypatch.setattr(intake, "refine_doctype_reason", lambda *args: ("other", None))
    text = f"제품명: 시험용 만두\n{marker}\n소맥분, 돼지고기"
    assert qc.ingredient_section(text)[1] == "full_no_label"
    result = qc.document_fields(text)
    assert result["kind"] == "other" and result["product_name"] == "시험용 만두"


@pytest.mark.parametrize("label", ["제품명", "품명", "상품명", "Product name"])
@pytest.mark.parametrize("separator", ["\n", " "])
def test_business_document_never_fills_ingredient_product(extract_parser, label, separator):
    text = separator.join(["사업자등록증", "등록번호: 123-45-67890", "상호: 한빛식품",
        "대표자: 홍길동", "사업장 소재지: 서울", f"{label}: 시험용 만두", "원재료명: 소맥분"])
    result = qc.document_fields(text)
    assert result["kind"] == "nib_business_license" and result["product_name"] is None


@pytest.mark.parametrize("heading,product", [
    ("Product name: Test Dumpling Ingredients: wheat flour, pork", None),
    ("Product name: Cream Ingredients: water", None),
    ("품명: 시험용 만두 원재료: 소맥분, 돼지고기", None),
    ("품명: 시험용 만두 원재료: 소맥분", None),
    ("제품명: 시험용 만두 원재료명/함량: 소맥분, 돼지고기", None),
    ("제품명: 시험용 만두 원재료명(함량): 소맥분", None),
    ("제품명: 시험용 만두 판매원: 한빛식품 원재료명: 소맥분", None),
    ("제품명: 시험용 만두 판매원: 한빛식품", None),
    ("제품명: 시험용 만두 품목보고번호: 202012345678 원재료명: 소맥분", None),
    ("제품명: 시험용 만두 원재료명|소맥분", None),
    ("제품명: A만두 품명: 비고", None),
    ("제품명: 시험용 만두 품명: ", None),
    ("제품명: A만두 제품명: B만두 Ingredients: wheat flour, sugar, salt, palm oil, yeast, pork gelatin", None),
    ("No | 품명 | 원산지 | 제조사", None),
    ("No | 제품명 | 업체명 | 비고", None),
    ("Product name | Ingredients | Net weight", None),
    ("제품명 | 품명 | 비고", None),
    ("제품명 | 원재료 | 함량", None),
    ("품명 | 원료명 | 원산지", None),
    ("제품명 | 성분 | 함량", None),
    ("제품명 | 회사명 | 원재료명", None),
    ("제품명 | 품명 | 원재료명", None),
    ("Product name | Ingredients | Origin", None),
    ("제품명 표시 안내", None),
    ("See product name on back", None),
    ("품명 확인 요망", None),
    ("Product name required", None),
    ("제품명 / 내용량: 500g", None),
    ("표시사항 Product name (Korean): 시험용 만두", None),
    ("표시사항 제품명 (국문): 시험용 만두", None),
    ("품명 (Korean): 시험용 만두", "시험용 만두"),
    ("품명(국문): 시험용 만두", "시험용 만두"),
    ("품명: -", None),
    ("품명: 해당없음", None),
    ("Product name: N/A", None),
])
def test_document_product_review_examples(extract_parser, heading, product):
    # All concrete product-name counterexamples from both review_qc_product files.
    text = heading + "\n원재료명: 소맥분\n내용량: 500g"
    assert qc.document_fields(text)["product_name"] == product


@pytest.mark.parametrize("field", [
    "성분", "성분명", "원료명", "Ingredients", "INGREDIENTS", "Komposisi", "Bahan",
    "유통전문판매원", "수입원", "업소명", "제조업소", "상호", "회사명", "업체명", "식품유형",
    "영양정보", "영양성분", "용량", "중량", "사용방법", "영업허가번호", "등록요청",
    "검수담당(성명)", "Batch (internal)",
])
def test_ingredient_product_rejects_any_next_field(extract_parser, field):
    text = f"제품명： 시험용 만두 {field}： 별도표시\n원재료명: 소맥분"
    assert qc.document_fields(text)["product_name"] is None


@pytest.mark.parametrize("value", [
    "분류", "품목유형", "함량", "규격", "비고", "내용량", "Category", "TYPE", "Note",
    "원재료", "원재료명", "원료명", "성분", "성분명", "원산지", "제조사", "제조원", "업체명",
    "회사명", "상호", "품명", "상품명", "제품명", "판매원", "수입원", "Ingredients", "Origin",
    "Net weight", "Manufacturer", "Company", "Product name",
    "-", "—", "해당없음", "해당 없음", "없음", "n/a", "NA", "미정", "12345", "123 / 45 %", "※ / •",
])
def test_ingredient_product_rejects_headers_and_empty_values(extract_parser, value):
    assert qc.document_fields(f"품명: {value}\n원재료명: 소맥분")["product_name"] is None


@pytest.mark.parametrize("row,product", [
    ("  제품명 | 시험용 만두 | 내용량 | 500g", None),
    ("PRODUCT NAME | Cream | Origin | Korea", None),
    ("제품명 | 시험용 만두 | 깨진칸", None),
    ("제품명 | 시험용 만두 | 내용량 |", None),
    ("제품명 | 시험용 만두 | 123 | 500g", None),
    ("No | 제품명 | 시험용 만두 | 내용량 | 500g", None),
    ("제품명 | A만두 | 품명 | B만두", None),
    ("제품명 | A만두 제품명: B만두 | 내용량 | 500g", None),
    ("제품명 | A만두 | 품명 | A만두", None),
])
def test_ingredient_product_rejects_tables_with_more_than_two_cells(extract_parser, row, product):
    assert qc.document_fields(row + "\n원재료명: 소맥분")["product_name"] == product


@pytest.mark.parametrize("body", [
    "원재료명: 소맥분, 복합조미식품(제품명: 맛베이스), 소금",
    "원재료명: 복합조미식품(품명: 만능육수), 소맥분",
    "Ingredients: flour, mixture(Product name: Base), salt",
    "원재료명: 소맥분, 복합조미식품(내용량: 100g, 상품명: 맛베이스), 소금",
    "원재료명 | 함량 | 제조사\n복합조미식품(제품명: 맛베이스) | 10% | 예시",
    "[원재료목록]\n소맥분\n복합조미식품(제품명: 맛베이스)",
])
@pytest.mark.parametrize("position", ["missing", "before", "after"])
def test_ingredient_product_labels_stay_outside_material_sections(extract_parser, body, position):
    text = body + "\n내용량: 500g"
    if position == "before":
        text = "제품명: 시험용 만두\n" + text
    elif position == "after":
        text += "\n제품명: 시험용 만두"
    assert qc.document_fields(text)["product_name"] == (None if position == "missing" else "시험용 만두")


@pytest.mark.parametrize("label", ["제품명", "품명", "상품명", "pRoDuCt NaMe"])
@pytest.mark.parametrize("size", [1, 40, 41, 60, 61])
def test_ingredient_product_length_limit_discards_without_truncation(extract_parser, label, size):
    name = "가" * size
    text = f"{label} (국문)： {name}\n원재료명: 소맥분"
    assert qc.document_fields(text)["product_name"] == (name if size <= 40 else None)


@pytest.mark.parametrize("name,product", [
    ('"' + "가" * 60 + '"', None),
    ('"' + "가" * 40 + '"', "가" * 40),
    ("가" + " " * 59 + "나", None),
    ("시험용  만두", "시험용  만두"),
])
def test_ingredient_product_length_uses_value_after_edge_cleanup(extract_parser, name, product):
    assert qc.document_fields(f"품명: {name}\n원재료명: 소맥분")["product_name"] == product


@pytest.mark.parametrize("separator", [" ", "\n", " | 품명 | "])
@pytest.mark.parametrize("long_first", [False, True])
def test_ingredient_product_counts_candidates_before_length_filter(extract_parser, separator, long_first):
    names = ["A만두", "B만두" + "긴이름" * 30]
    if long_first:
        names.reverse()
    heading = (f"제품명 | {names[0]}{separator}{names[1]}" if separator.startswith(" | ")
               else f"제품명: {names[0]}{separator}품명: {names[1]}")
    assert qc.document_fields(heading + "\n원재료명: 소맥분")["product_name"] is None


@pytest.mark.parametrize("product_line", [
    "제품명: 만두 영업허가번호: 123",
    "제품명: 만두 등록요청",
    "제품명:\n만두 요청하는 품목",
])
def test_manufacturing_report_product_precedes_footer_labels(extract_parser, product_line):
    text = f"품목제조보고서\n{product_line}\n원재료명: 소맥분\n※ 작성방법: 제품명 란에 …"
    assert qc.document_fields(text)["product_name"] == "만두"


@pytest.mark.parametrize("kind", ["manufacturing_report", "product_specification", "material_list", "product_list"])
def test_source_product_label_precedes_ingredient_fallback(monkeypatch, extract_parser, kind):
    monkeypatch.setattr(intake, "refine_doctype_reason", lambda *args: (kind, None))
    text = "Product name (English): Cream\n표시사항 품명: 참고제품\n원재료명: 정제수"
    assert qc.document_fields(text)["product_name"] == "Cream"


@pytest.mark.parametrize("title", ["사업자등록증 (법인사업자)", "사업자등록증 (일반과세자)"])
def test_business_title_annotation_cannot_enable_product_fallback(extract_parser, title):
    text = f"{title}\n등록번호: 123-45-67890\n상호: 한빛식품\n대표자: 홍길동\n사업장 소재지: 서울\n제품명: 만두\n원재료명: 소맥분"
    result = qc.document_fields(text)
    assert result["kind"] == "nib_business_license" and result["product_name"] is None


@pytest.mark.parametrize("sheet_label", ["제품/시트", "시트/제품명"])
@pytest.mark.parametrize("extra_sheet", [False, True])
def test_ingredient_product_sheet_markers_do_not_hide_multiple_products(monkeypatch, extract_parser, extra_sheet, sheet_label):
    monkeypatch.setattr(intake, "refine_doctype_reason", lambda *args: ("other", None))
    text = f"[전성분표]\n[{sheet_label}: 성분표]\n제품명: 시험용 만두\n[원재료목록]\n소맥분"
    if extra_sheet:
        text += f"\n[{sheet_label}: 다른 제품]\n[원재료목록]\n정제수"
    assert qc.document_fields(text)["product_name"] == (None if extra_sheet else "시험용 만두")
    assert qc.document_fields("[전성분표]\n[제품/시트: 성분표]\n[원재료목록]\n정제수")["product_name"] is None


@pytest.mark.parametrize("separator", ["\n", " "])
def test_repeated_product_scan_checks_cancellation(monkeypatch, extract_parser, separator):
    text = ("제품명: 시험용 만두" + separator) * 10000 + "원재료명: 소맥분"
    checks = 0
    def cancelled():
        nonlocal checks
        checks += 1
        if checks == 100:
            raise TimeoutError("product scan cancelled")
    monkeypatch.setattr(intake, "_check_archive_work", cancelled)
    if separator == "\n":
        with pytest.raises(TimeoutError, match="product scan cancelled"):
            qc.document_fields(text, ingredient_mode="section")
    else:
        assert qc.document_fields(text, ingredient_mode="section")["product_name"] is None
        assert checks < 100


@pytest.mark.parametrize("heading", [
    "Product name: Test Dumpling Net weight: 500g",
    "Product name: Cream Manufactured by: Hanbit",
    "제품명: 시험용 만두 원재료 및 함량: 소맥분",
    "제품명: 시험용 만두 업소명 및 소재지: 한빛식품",
    "제품명: 시험용 만두 식품 유형: 만두류",
    "제품명: 시험용 만두 영양 정보: 100kcal",
    "제품명: 시험용 만두 유통 전문 판매원: 한빛식품",
    "품명: 시험용 만두 원재료|소맥분",
    "Product name: Cream Ingredients|water",
    "제품명 | 식품유형 | 내용량 | 제조사\n시험용 만두 | 만두류 | 500g | 한빛식품",
    "제품명 | 용량 | 유통기한 | 비고\n시험용 만두 | 500g | 2027-01 | -",
    "제품명 | 업소명 | 내용량 | 비고",
    "Product name | Brand | Net weight | Origin",
    "제품명: A만두/품명: B만두",
    "Product name: Byproduct name",
    "Product name: Cream Net weight: 100g",
    "Product name: Cream Expiry date: 2026-12",
    "Product name: Cream Company name: Hanbit",
    "제품명: 시험용 만두 유통전문 판매원: 한빛식품",
    "제품명: 시험용 만두 Lot No.: 123",
    "제품명: 시험용 만두 Reg. No.: 123",
    "제품명: 시험용 만두 Mfg. Date: 2026-12",
    "Product name: Cream Ingredients water",
    "제품명: 시험용 만두 원재료 소맥분",
    "제품명: 시험용 만두 (중량: 500g)",
    "제품명 | 시험용 만두 | 원재료명 | 소맥분",
    "제품명 | 시험용 만두 | 원재료명: 소맥분",
    "제품명 | 식품유형 | 제조원 | 비고",
    "제품명 | 공급사 | 함량 | 비고",
    "제품명 | 규격(g) | 함량 | 비고",
    "제품명 | 브랜드 | 함량 | 비고",
    "제품명 | 함량(%) | 함량 | 비고",
    "표시사항 Product name (Korean): 시험용 만두",
])
@pytest.mark.parametrize("ingredients", ["원재료명: 소맥분", "Ingredients: water"])
def test_document_product_second_review_rejects_whole_ambiguous_line(extract_parser, heading, ingredients):
    # Both review_qc_product2 files: no truncation at a following label or column.
    assert qc.document_fields(heading + "\n" + ingredients)["product_name"] is None


@pytest.mark.parametrize("heading,product", [
    ("제품명: 시험용 만두", "시험용 만두"),
    ("제품명: 일품명", "일품명"),
    ("제품명: 일품명 만두", "일품명 만두"),
    ("제품명: 표준명칭", "표준명칭"),
    ("Product name: Byproduct", "Byproduct"),
    ("Product name (Korean): 시험용 만두", "시험용 만두"),
    ("제품명 | 시험용 만두", "시험용 만두"),
    ("제품명: 시험용 만두\n품명: 시험용 만두", None),
    ("제품명: 시험용 만두\n품명: 다른 만두", None),
])
def test_document_product_clean_lines_and_whole_words(extract_parser, heading, product):
    assert qc.document_fields(heading + "\n원재료명: 소맥분")["product_name"] == product


@pytest.mark.parametrize("label", ["제품명", "품명", "상품명", "pRoDuCt NaMe"])
@pytest.mark.parametrize("prefix", ["", "  ", "- ", " • ", "※"])
@pytest.mark.parametrize("delimiter", [":", "：", "|"])
def test_ingredient_product_accepts_clean_label_at_line_start(extract_parser, label, prefix, delimiter):
    text = f"{prefix}{label}(국문){delimiter} • 시험용 만두(국산) •\n원재료명: 소맥분"
    assert qc.document_fields(text)["product_name"] == "시험용 만두(국산)"


@pytest.mark.parametrize("word", [
    "원재료", "원재료명", "원료명", "성분", "성분명", "전성분", "Ingredients", "Komposisi", "Bahan",
    "내용량", "중량", "용량", "Net", "weight", "유통기한", "소비기한", "제조원", "제조사", "판매원",
    "수입원", "업소명", "식품유형", "영양정보", "영양성분", "품목보고번호", "Manufactured", "Expiry",
    "Lot", "제품명", "품명", "상품명", "product", "name", "Shelf", "life", "Best", "before", "Storage",
])
@pytest.mark.parametrize("delimiter", [":", "|"])
def test_ingredient_product_rejects_label_words_anywhere(extract_parser, word, delimiter):
    text = f"제품명 {delimiter} 시험용 {word.swapcase()} 만두\n원재료명: 소맥분"
    assert qc.document_fields(text)["product_name"] is None


@pytest.mark.parametrize("value", [
    "시험용 만두:", "：시험용 만두", "시험용 만두|", "|시험용 만두", "시험용 만두｜추가",
    "시험용 만두(", "시험용 만두)", "시험용 만두（", "시험용 만두）", "시험용 만두[",
    "시험용 만두{", "시험용 만두([)]", "시험용 만두(국산]",
])
@pytest.mark.parametrize("delimiter", [":", "|"])
def test_ingredient_product_rejects_punctuation_before_cleanup(extract_parser, value, delimiter):
    assert qc.document_fields(f"제품명 {delimiter} {value}\n원재료명: 소맥분")["product_name"] is None


@pytest.mark.parametrize("value", ["시험용 만두(국산）", "시험용 만두（국산)"])
@pytest.mark.parametrize("delimiter", [":", "|"])
def test_ingredient_product_accepts_mixed_round_brackets(extract_parser, value, delimiter):
    assert qc.document_fields(f"제품명 {delimiter} {value}\n원재료명: 소맥분")["product_name"] == value


@pytest.mark.parametrize("text", [
    "제품명: 시험용 만두 원재료명: 소맥분 내용량: 500g",
    "제품명:시험용만두원재료명:소맥분내용량:500g",
    "제품명 | 시험용 만두 | 원재료명 | 소맥분",
    "Product name: Test Dumpling Ingredients: wheat flour, pork",
])
def test_ingredient_product_never_fills_flattened_scans(extract_parser, text):
    assert qc.document_fields(text)["product_name"] is None


def test_ingredient_product_office_title_is_outside_material_body(monkeypatch, extract_parser):
    monkeypatch.setattr(intake, "refine_doctype_reason", lambda *args: ("other", None))
    text = "[전성분표]\n제품명: 시험용 만두\n[원재료목록]\n소맥분\n제품명: 원료의 제품명"
    assert qc.document_fields(text)["product_name"] == "시험용 만두"


@pytest.mark.parametrize("body", [
    "원재료명: 소맥분\n제품명: 원료용 만두",
    "원재료명: 복합원료(\n제품명: 맛베이스\n), 소금",
    "[원재료목록]\n소맥분\n제품명: 원료용 만두",
])
def test_ingredient_product_rejects_standalone_labels_inside_materials(monkeypatch, extract_parser, body):
    # A material_list keeps its legacy source-label behavior; exercise only the new fallback.
    monkeypatch.setattr(intake, "refine_doctype_reason", lambda *args: ("other", None))
    assert qc.document_fields(body + "\n내용량: 500g")["product_name"] is None


@pytest.mark.parametrize("text", [
    "제품명: A만두\n제품명: B만두 내용량: 500g\n원재료명: 소맥분",
    "제품명 | A만두 | 내용량 | 500g\n제품명: B만두\n원재료명: 소맥분",
    "제품명: A만두\n제품명: B만두 품명: C만두\n원재료명: 소맥분",
    "제품명: A만두\n제품명: B만두 (중량: 500g)\n원재료명: 소맥분",
    "제품명: A만두\n원재료명: 소맥분, 양배추\n제품명: B만두\n원재료명: 쌀가루, 돼지고기",
    "제품명: A만두\n원재료명: 소맥분\n내용량: 500g 제품명: B만두\n원재료명: 쌀가루",
], ids=["invalid-field", "invalid-table", "invalid-names", "invalid-parentheses",
        "inside-ingredients", "on-end-boundary"])
def test_ingredient_product_third_review_rejects_two_products(client, extract_parser, text):
    extract_parser["text"] = text
    assert qc.document_fields(text)["product_name"] is None
    response = client.post("/pe/quick-check/extract", json=extract_payload())
    assert response.status_code == 200 and response.json()["product_name"] is None


@pytest.mark.parametrize("label", ["제품명:", "품명 (국문)：", "상품명（국문）|", "pRoDuCt NaMe (Korean):"])
@pytest.mark.parametrize("extra", [
    "{label} B만두",
    "표시사항 {label} B만두",
    "내용량: 500g {label} B만두",
    "원재료명: 소맥분 {label} B만두",
    "원재료명: 복합원료(품명: 맛베이스), 소금 {label} B만두",
])
@pytest.mark.parametrize("position", ["before", "after"])
def test_ingredient_product_rejects_other_top_level_labels(extract_parser, label, extra, position):
    text = "원재료명: 소맥분\n" + extra.format(label=label) + "\n원재료명: 쌀가루\n내용량: 500g"
    heading = "제품명: 시험용 만두"
    text = heading + "\n" + text if position == "before" else text + "\n" + heading
    assert qc.document_fields(text)["product_name"] is None


@pytest.mark.parametrize("value", ["", "분류", "미정", "B만두(", "B만두 |"])
@pytest.mark.parametrize("invalid_first", [False, True])
def test_ingredient_product_invalid_label_cannot_be_skipped(extract_parser, value, invalid_first):
    headings = ["제품명: 시험용 만두", f"제품명: {value}"]
    if invalid_first:
        headings.reverse()
    assert qc.document_fields("\n".join(headings) + "\n원재료명: 소맥분")["product_name"] is None


@pytest.mark.parametrize("body", [
    "원재료명: 소맥분, 복합조미식품(제품명: 맛베이스), 소금",
    "원재료명: 복합조미식품（상품명（원료）|맛베이스）, 소금",
    "원재료명: 복합조미식품(양념（Product name: Base）), 소금",
    "원재료명: 복합조미식품(\n품명: 맛베이스\n), 소금",
])
def test_ingredient_product_preserves_name_with_nested_material_labels(extract_parser, body):
    text = "제품명: 시험용 만두\n" + body + "\n내용량: 500g"
    assert qc.document_fields(text)["product_name"] == "시험용 만두"


@pytest.mark.parametrize("marker", ["[원재료목록]", "[원재료 확인대기]"])
@pytest.mark.parametrize("body", ["제품명: 원료용 만두", "내용량: 500g 제품명: 원료용 만두"])
def test_ingredient_product_extra_label_scan_ignores_office_materials(monkeypatch, extract_parser, marker, body):
    monkeypatch.setattr(intake, "refine_doctype_reason", lambda *args: ("other", None))
    text = f"제품명: 시험용 만두\n{marker}\n소맥분\n{body}"
    assert qc.document_fields(text)["product_name"] == "시험용 만두"
    text += "\n[원문 시트]\n원재료명: 쌀가루 품명: B만두"
    assert qc.document_fields(text)["product_name"] is None


@pytest.mark.parametrize("title,kind", [("품목제조보고서", "manufacturing_report"),
    ("제품 규격서", "product_specification")])
@pytest.mark.parametrize("separator", ["\n", " "])
def test_legacy_document_product_preserves_name_word(title, kind, separator):
    result = qc.document_fields(separator.join([title, "제품명: 일품명", "원재료명: 소맥분"]))
    assert result["kind"] == kind and result["product_name"] == "일품명"


@pytest.mark.parametrize("title,kind", [("품목제조보고서", "manufacturing_report"),
    ("제품 규격서", "product_specification")])
@pytest.mark.parametrize("delimiter", [" ", " | "])
def test_legacy_document_flattened_noncolon_product_labels(title, kind, delimiter):
    result = qc.document_fields(title + " 제품명" + delimiter + "시험용 만두 내용량: 500g")
    assert result["kind"] == kind and result["product_name"] == "시험용 만두"


@pytest.mark.parametrize("row", [{"restrictions": ["pork"]},
    {"sub_results": [{"restrictions": ["alcohol"]}]}])
def test_unlabelled_risk_lines_use_existing_recursive_analyzer(monkeypatch, row):
    monkeypatch.setattr(qc, "analyze", lambda text: {"rows": [row] if text == "위험 줄" else []})
    assert qc.document_ingredients("서류 제목\n위험 줄\n일반 줄") == {
        "ingredients_text": "", "risk_text": "위험 줄", "mode": "full_no_label", "truncated": False}


def test_unlabelled_analyzer_failure_cannot_silently_drop_text(monkeypatch):
    def fail(text):
        raise ValueError("unreadable")
    monkeypatch.setattr(qc, "analyze", fail)
    assert qc.document_ingredients("상호: 돼지국밥 상사")["risk_text"] == "상호: 돼지국밥 상사"


@pytest.mark.parametrize("markers", [
    "[전성분표]\n[제품/시트: 쿠키]\n[원재료목록]\n정제수\n소맥분\n팜유\n글리세린",
    "[전성분표]\n[원재료 확인대기]\n글리세린\n[원재료목록]\n정제수\n소맥분\n팜유",
    "[원재료목록]\n정제수\n소맥분\n팜유\n[원재료 확인대기]\n글리세린",
])
def test_quick_extract_office_markers_preserve_all_materials_and_outside_risks(
        client, extract_parser, monkeypatch, markers):
    original, calls = intake._parse_ingredient_markers, []
    def parse(text):
        calls.append(text)
        return original(text)
    monkeypatch.setattr(intake, "_parse_ingredient_markers", parse)
    extract_parser["text"] = markers + "\n[원문 시트]\n[시트/제품명: 성분표]\n1) 판독 오류\n일반 안내\n돼지"
    response = client.post("/pe/quick-check/extract", json=extract_payload("ingredients.xlsx", office_bytes("xlsx")))
    result = response.json()
    assert response.status_code == 200 and result["ok"]
    assert set(result["ingredients_text"].splitlines()) == {"정제수", "소맥분", "팜유", "글리세린"}
    assert result["risk_text"].splitlines() == ["돼지"]
    assert calls and result["truncated"] is False


def test_quick_extract_plain_sheet_marker_and_product_only_document():
    result = qc.document_ingredients("[시트/제품명: 성분표]\n원재료명: 정제수, 소맥분")
    assert [row["input_name"] for row in qc.split_ingredients(result["ingredients_text"])] == ["정제수", "소맥분"]
    assert result["risk_text"] == ""
    assert qc.document_ingredients("[제품목록]\n[제품/시트: 쿠키]\n제품명 | 쿠키")["ingredients_text"] == ""


@pytest.mark.parametrize("sheet,mode", [("돼지불고기", "full_risk_outside"),
    ("알코올 원료", "full_risk_outside"), ("성분표", "section")])
def test_sheet_title_is_checked_before_discarding(sheet, mode, monkeypatch):
    original, inspected = qc.analyze, []
    def inspect(text):
        inspected.append(text)
        return original(text)
    monkeypatch.setattr(qc, "analyze", inspect)
    text = f"[시트/제품명: {sheet}]\n원재료명: 정제수, 간장, 설탕"
    selected, actual_mode = qc.ingredient_section(text)
    assert actual_mode == mode
    assert selected == (text if mode == "full_risk_outside" else "정제수, 간장, 설탕")
    assert any(f"[시트/제품명: {sheet}]" in outside for outside in inspected)


@pytest.mark.parametrize("extension", ["png", "jpg", "jpeg"])
@pytest.mark.parametrize("company", ["한빛식품", "돼지국밥 상사"])
def test_image_ocr_sink_keeps_filtered_line_boundaries(client, extract_parser, monkeypatch, extension, company):
    lines = ["사업자등록증", "등록번호: 123-45-67890", f"상호: {company}",
             "대표자: 홍길동", "사업장 소재지: 서울", "일반 안내 " * 50]
    ocr = [{"text": line, "confidence": 1.0} for line in lines]
    ocr.insert(3, {"text": "오인식 에탄올", "confidence": 0.0})
    def parse(filename, raw, *, ocr_sink=None):
        if ocr_sink is not None:
            ocr_sink.extend(ocr)
        return intake._ParsedText(" ".join(lines), {"_truncated": True})
    observed, original = [], qc.document_fields
    def fields(text, **kwargs):
        observed.append(text)
        return original(text, **kwargs)
    monkeypatch.setattr(intake, "parse_file", parse)
    monkeypatch.setattr(qc, "document_fields", fields)
    raw = _PNG if extension == "png" else image_bytes("JPEG")
    result = client.post("/pe/quick-check/extract", json=extract_payload(f"scan.{extension}", raw)).json()
    assert result["ok"] and result["kind"] == "nib_business_license"
    assert result["company_name"] == company and result["truncated"] is True
    assert observed == ["\n".join(lines)]
    assert result["risk_text"].splitlines() == ([f"상호: {company}"] if "돼지" in company else [])


@pytest.mark.parametrize("separator", [", ", "; ", ". "])
def test_long_flat_document_keeps_only_separate_risk_and_broken_fragments(separator):
    normal = "일반 안내 " * 100
    text = separator.join([normal, "돼지", "판독 오류(", "정제수"])
    assert len(text) > 600
    assert qc._document_risk_lines(text, chips=True).splitlines() == ["돼지"]
    assert qc.document_ingredients(text)["risk_text"] == text  # The whole source line, never a cut.


def test_oversized_document_item_count_still_checks_individual_risks():
    text = ", ".join(["돼지", *(f"일반안내{i}" for i in range(200))])
    assert qc._document_risk_lines(text, chips=True) == "돼지"
    assert qc.document_ingredients(text)["risk_text"] == text


def test_flat_ocr_fallback_keeps_balanced_compounds_and_numeric_commas():
    text = "판독 오류(, 간장(대두, 돼지), 1,3-Butylene Glycol, 정제수"
    assert qc._document_risk_lines(text, chips=True).splitlines() == ["간장(대두, 돼지)"]
    assert qc.document_ingredients(text)["risk_text"] == text


_BROKEN_DOCUMENT_LINES = [
    ("원재료명: 정제수, (), 돼지고기", ["정제수", "()", "돼지고기"]),
    ("원재료명: 소맥분, (국산)(50%), 에탄올", ["소맥분", "(국산)(50%)", "에탄올"]),
    ("일반안내, [], 상호: 돼지국밥 상사", ["일반안내", "[]", "상호: 돼지국밥 상사"]),
]
_DOCUMENT_BOUNDARY_GROUPS = [
    "(서울특별시 강남구 테헤란로 123)", "(주식회사 한빛식품)",
    "복합조미료(정제수 간장 돼지)", "（서울특별시 강남구 테헤란로 123）",
    "[서울특별시 강남구 테헤란로 123]", "{서울특별시 강남구 테헤란로 123}",
    "복합조미료(정제수 간장[대두 돼지])",
    "복합조미료(정제수 간장 돼지）", "복합조미료（정제수 간장 돼지)",
    *("(" + "가 " * ((size - 3) // 2) + "나" * (size - 2 - 2 * ((size - 3) // 2)) + ")"
      for size in (200, 201, 250, 300)),
]


def _document_boundary_case(group, character="가"):
    prefix = character * (199 - len(group.split()[0]))
    suffix = "후" * 150
    text = f"{prefix} {group} {suffix}, 돼지국밥 상사, 에탄올"
    expected = [prefix, *([f"{group} {suffix}"] if len(group) + 151 <= 200 else [group, suffix]),
                "돼지국밥 상사", "에탄올"]
    return text, expected


@pytest.mark.parametrize("text,expected", _BROKEN_DOCUMENT_LINES)
def test_document_empty_group_does_not_trap_risk(client, extract_parser, text, expected):
    extract_parser["text"] = text
    result = client.post("/pe/quick-check/extract", json=extract_payload()).json()
    selected, _ = qc.ingredient_section(text)
    parts = qc._document_line_parts(selected)
    assert parts == expected
    assert qc._document_risk_lines(selected, chips=True).splitlines() == expected[2:]
    assert qc._document_risk_lines(selected) == selected
    assert result["ok"]
    assert result["ingredients_text"] == (selected if text.startswith("원재료명:") else "")
    assert result["risk_text"] == ("" if text.startswith("원재료명:") else text)
    with pytest.raises(ValueError, match="qc_error_ingredients"):
        qc.split_ingredients("\n".join(parts))
    response = client.post("/pe/quick-check", json=payload(ingredients="\n".join([parts[0], parts[2]])))
    assert response.status_code == 200
    risk = next(row for row in response.json()["result"]["rows"] if row["input_name"] == expected[2])
    assert risk["tier"] == "certificate"


@pytest.mark.parametrize("group", _DOCUMENT_BOUNDARY_GROUPS)
@pytest.mark.parametrize("character", ["가", "😀"])
def test_document_word_chunks_keep_bounded_groups_whole(group, character):
    text, expected = _document_boundary_case(group, character)
    assert len(text) > 300
    parts = qc._document_line_parts(text)
    assert parts == expected
    assert any(group in part for part in parts)
    assert all(len(part) <= 300 and qc.split_ingredients(part) for part in parts)
    risks = qc._document_risk_lines(text, chips=True).splitlines()
    assert risks[-2:] == ["돼지국밥 상사", "에탄올"]
    assert all(qc.split_ingredients(part) for part in risks)
    display = qc.document_ingredients(text)["risk_text"]
    assert display == text
    assert qc._document_line_parts(" ".join([group, "후" * 150])) == (
        [group, "후" * 150] if len(group) + 151 > 300 else [group + " " + "후" * 150])


def test_document_only_oversized_groups_allow_internal_word_cuts():
    group = "(" + "가 " * 149 + "나)"
    assert len(group) == 301
    text = group + ", 돼지국밥 상사, 에탄올"
    parts = qc._document_line_parts(text)
    assert len(parts) > 3 and parts[-2:] == ["돼지국밥 상사", "에탄올"]
    assert " ".join(parts[:-2]) == group
    assert all(len(part) <= 200 for part in parts)
    assert qc._document_risk_lines(text, chips=True).splitlines()[-2:] == parts[-2:]
    assert qc.document_ingredients(text)["risk_text"] == text


def test_document_line_recovery_matches_frontend():
    cases = [(qc.ingredient_section(text)[0], expected) for text, expected in _BROKEN_DOCUMENT_LINES]
    cases += [_document_boundary_case(group, character)
              for group in _DOCUMENT_BOUNDARY_GROUPS for character in ("가", "😀")]
    cases += [("(" + "가 " * 149 + "나), 돼지국밥 상사, 에탄올", None)]
    script = """
const fs = require('node:fs'), vm = require('node:vm');
const source = fs.readFileSync('app/static/preassess/app.js', 'utf8');
const parse = source.slice(source.indexOf('  function quickParts('), source.indexOf('  function quickMailText('));
const recover = source.slice(source.indexOf('      function lineParts('), source.indexOf('      // A bad OCR fragment'));
const lineParts = vm.runInNewContext(parse + recover + '; lineParts');
process.stdout.write(JSON.stringify(JSON.parse(fs.readFileSync(0, 'utf8')).map(lineParts)));
"""
    frontend = json.loads(subprocess.run(["node", "-e", script], input=json.dumps([raw for raw, _ in cases]),
        text=True, capture_output=True, check=True, cwd=Path(__file__).resolve().parents[1]).stdout)
    for (raw, expected), actual in zip(cases, frontend):
        assert actual == qc._document_line_parts(raw), raw
        if expected is not None:
            assert actual == expected, raw


@pytest.mark.parametrize("separator", ["\n", " "])
@pytest.mark.parametrize("title", ["사업자등록증명", "사업자등록증명원", "사 업 자 등 록 증 명 원"])
def test_business_certificate_title_variants(separator, title):
    result = qc.document_fields(separator.join([title, "등록번호: 123-45-67890", "상호: 한빛식품",
        "대표자: 홍길동", "사업장 소재지: 서울"]))
    assert result["kind"] == "nib_business_license"
    assert result["company_name"] == "한빛식품"


@pytest.mark.parametrize("separator", ["\n", " "])
@pytest.mark.parametrize("prefix,category", [("축산물", "livestock"), ("건강기능식품", "supplements"),
    ("식품", "food"), ("식품첨가물", "food"), ("식품(식품첨가물)", "food"), ("화장품", "cosmetics"),
    ("", None), ("식품·화장품", None), ("축산물 건강기능식품", None), ("의약품", None), ("의약품 식품", None)])
def test_report_category_uses_unambiguous_title_sector(separator, prefix, category):
    result = qc.document_fields(separator.join([prefix + " 품목제조보고서", "제품명: 합성제품", "원재료명: 정제수"]))
    assert result["kind"] == "manufacturing_report"
    assert result["category"] == category
    assert result["product_name"] == "합성제품"


@pytest.mark.parametrize("sector", ["축산물", "건강기능식품", "식품", "화장품"])
@pytest.mark.parametrize("separator", ["\n", " "])
def test_report_body_sector_does_not_autofill_category(separator, sector):
    result = qc.document_fields(separator.join(["품목제조보고서", "제품명: 합성제품", "내용량: 100g",
        "일반 안내 " * 30, sector + " 관련 안내"]))
    assert result["kind"] == "manufacturing_report"
    assert result["category"] is None


def test_inline_report_category_does_not_extend_the_120_character_evidence_window():
    text = "민원 서류 발급번호 " + "1234 " * 30 + "식품 품목제조보고서 제품명: 합성제품 내용량: 100g"
    result = qc.document_fields(text)
    assert result["kind"] == "manufacturing_report" and result["product_name"] == "합성제품"
    assert result["category"] is None


@pytest.mark.parametrize("separator", ["\n", " "])
@pytest.mark.parametrize("mention", ["사업자등록증 첨부", "화장품 제조판매업 등록증 사본(해당 시)"])
def test_document_title_mentions_do_not_override_checklists(separator, mention):
    result = qc.document_fields(separator.join(["제출서류 체크리스트", "등록번호: 123-45-67890",
        "상호: 공급사", "대표자: 홍길동", mention]))
    assert result["kind"] == "other"
    assert result["category"] is None and result["company_name"] is None


@pytest.mark.parametrize("company", ["삼성명가", "화성명과", "성명무역", "대표자상사"])
def test_company_stop_labels_need_both_boundaries(company):
    text = f"사업자등록증 등록번호: 123-45-67890 상호: {company} 대표자: 홍길동 사업장소재지: 서울"
    assert qc.document_fields(text)["company_name"] == company


@pytest.mark.parametrize("label", ["전성분", "제조사", "제조원", "보관방법", "포장재질", "명칭", "영업등록번호"])
def test_product_stop_labels_after_inline_product_name(label):
    assert qc.document_fields(f"제품 규격서 제품명: 김치라면 {label}: 별도표시")["product_name"] == "김치라면"


def test_quick_extract_real_xlsx_sheet_marker(client, monkeypatch):
    from openpyxl import Workbook
    workbook, output = Workbook(), BytesIO()
    workbook.active.title = "성분표"
    workbook.active.append(["원재료명: 정제수, 소맥분"])
    workbook.save(output)
    workbook.close()
    monkeypatch.setattr(intake.ai_local, "llm_json", lambda *a, **kw: pytest.fail("No AI"))
    result = client.post("/pe/quick-check/extract", json=extract_payload("ingredients.xlsx", output.getvalue())).json()
    assert result["ok"]
    assert [row["input_name"] for row in qc.split_ingredients(result["ingredients_text"])] == ["정제수", "소맥분"]


@pytest.mark.parametrize("filename", ["scan.png", "scan.pdf"])
@pytest.mark.parametrize("text,kind,company,product,category", [
    ("사업자등록증 등록번호 : 123-45-67890 상호(법인명) : 합성식품 주식회사 대표자 : 홍길동 "
     "개업연월일 : 2020년 01월 02일 사업장소재지 : 서울", "nib_business_license", "합성식품 주식회사", None, None),
    ("사업자등록증 사업자등록번호 : 123-45-67890 상호 : 합성회사 생년월일 : 1980년 "
     "대표자 : 홍길동 사업장소재지 : 서울", "nib_business_license", "합성회사", None, None),
    ("품목제조보고서 제품명 : 합성쿠키 식품의 유형 : 과자 소비기한 : 6개월 원재료명 : 밀가루, 설탕",
     "manufacturing_report", None, "합성쿠키", "food"),
    ("식품(식품첨가물) 품목제조보고서 제품명 : 합성쿠키 품목유형 : 과자 내용량 : 120g",
     "manufacturing_report", None, "합성쿠키", "food"),
    ("제품 규격서 제품명 : 합성로션 내용량 : 120g 원재료명 : 정제수",
     "product_specification", None, "합성로션", None),
    ("화장품 제조판매업 등록증 등록번호 : 제123호 상호 : 합성회사 대표자 : 홍길동",
     "cosmetics_registration", None, None, "cosmetics"),
    ("설명 자료 제품명 : 식품과 화장품 화장품 제조판매업 등록번호 : 123", "other", None, None, None),
])
def test_quick_extract_one_line_ocr_hints(client, extract_parser, filename, text, kind, company, product, category):
    extract_parser["text"] = text
    result = client.post("/pe/quick-check/extract", json=extract_payload(
        filename, pdf_bytes() if filename.endswith("pdf") else _PNG)).json()
    assert result["ok"] and result["kind"] == kind
    assert (result["company_name"], result["product_name"], result["category"]) == (company, product, category)


@pytest.mark.parametrize("text,kind,company,product,category", [
    ("사업자등록증 등록번호 : 123-45-67890 상호 : 합성식품 대표자 : 홍길동 사업장소재지 : 서울",
     "nib_business_license", "합성식품", None, None),
    ("품목제조보고서 제품명 : 합성쿠키 식품의 유형 : 과자 원재료명 : 밀가루",
     "manufacturing_report", None, "합성쿠키", "food"),
    ("제품 규격서 제품명 : 합성로션 내용량 : 120g",
     "product_specification", None, "합성로션", None),
    ("화장품 책임판매업 등록필증 등록번호 : 제123호 상호 : 합성회사",
     "cosmetics_registration", None, None, "cosmetics"),
    ("화장품 제조업 등록필증 등록번호 제123호 상호 합성회사",
     "cosmetics_registration", None, None, "cosmetics"),
])
def test_inline_document_titles_after_ocr_preface(text, kind, company, product, category):
    result = qc.document_fields("민원 서류 발급번호 1234 " + text)
    assert result["kind"] == kind
    assert (result["company_name"], result["product_name"], result["category"]) == (company, product, category)


@pytest.mark.parametrize("title,category", [("식품 품목제조보고서", "food"), ("제품 규격서", None)])
def test_inline_product_field_falls_back_after_existing_title_match(title, category):
    result = qc.document_fields(title + "\n보고번호: 123 제품명: 합성쿠키 소비기한: 6개월 원재료명: 밀가루")
    assert result["product_name"] == "합성쿠키" and result["category"] == category


@pytest.mark.parametrize("separator", [" | ", " ｜ ", "\t", "  "])
@pytest.mark.parametrize("name", ["김치라면", "분류", "품목유형", "함량", "규격", "비고", "내용량", "Category", "Type", "Note"])
def test_document_product_name_stops_at_first_cell(separator, name):
    result = qc.document_fields("제품 규격서\n제품명: " + name + separator + "내용량" + separator + "120g")
    assert result["product_name"] == (name if name == "김치라면" else None)


def test_document_product_table_header_is_not_a_name():
    assert qc.document_fields("제품 목록\n제품명 | 분류 | 비고\n김치라면 | 면류 | -")["product_name"] in (None, "김치라면")
    assert qc.document_fields("제품 규격서\n제품명 | 김치라면 | 내용량 | 120g")["product_name"] == "김치라면"


@pytest.mark.parametrize("text", [
    "사업자등록증 등록번호: 123-45-67890 상호(법인명): 합성회사",
    "사업자등록증 법인등록번호: 123456-1234567 상호: 합성회사 대표자: 홍길동",
    "안내문: 품목제조보고서와 제품명 정보를 제출하세요",
    "안내문: 화장품 제조판매업 등록증 사본을 제출하세요",
    "품목제조보고서 제품명: A 제품명: B 내용량: 120g",
    "제품 규격서 제품명: " + "가" * 61 + " 내용량: 120g",
])
def test_ambiguous_inline_document_fields_remain_empty(text):
    result = qc.document_fields(text)
    assert result["company_name"] is None and result["product_name"] is None
    if text.startswith("안내문"):
        assert result["category"] is None


@pytest.mark.parametrize("broken", ["긴" * 301, "소금" + " " * 299, "  판독 오류(  "])
def test_document_risk_lines_keep_errors_separate_from_real_risks(broken):
    text = "1) 판독 오류\n정제수\n돼지\n" + broken + "\n에탄올"
    assert qc.document_ingredients(text)["risk_text"].splitlines() == ["돼지", "에탄올"]


@pytest.mark.parametrize("label", ["원재료명 및 함량", "원재료명", "원재료", "전성분", "성분명", "성분",
                                  "Ingredients", "INGREDIENTS", "Komposisi", "Bahan",
                                  "원재료명(함량)", "원재료명/함량", "원 재 료 명", "원 재 료 명 및 함 량"])
def test_ingredient_section_start_labels(label):
    assert qc.ingredient_section(f"제품 안내 {label}： 돼지, 에탄올\n보관 방법: 냉장") == ("돼지, 에탄올", "section")


@pytest.mark.parametrize("label", ["내용량", "영양정보", "영양성분", "보관방법", "보관 방법", "유통기한", "소비기한",
                                  "제조원", "제조사", "판매원", "수입원", "품목보고번호",
                                  "사용방법", "사용법", "용량", "Net", "Nutrition", "Storage", "Manufactured"])
def test_ingredient_section_end_labels(label):
    assert qc.ingredient_section(f"원재료: 돼지, 에탄올\n{label}: 별도 표시") == ("돼지, 에탄올", "section")


def test_ingredient_section_keeps_repeated_lists_and_ambiguous_words():
    assert qc.ingredient_section("원재료: 돼지\nIngredients: ethanol") == ("돼지\nethanol", "section")
    text = "Nettle, 영양성분효모, 돼지, 에탄올\n\n알레르기유발원료"
    assert qc.ingredient_section("원재료: " + text) == (text, "section")
    unlabelled = "영양성분: 에탄올\n불명확한 성분표/돼지"
    assert qc.ingredient_section(unlabelled) == (unlabelled, "full_no_label")


@pytest.mark.parametrize("text,mode,contains", [
    ("원재료명: 소맥분, 양배추\n알레르기 유발물질: 돼지고기, 대두 함유\n내용량: 500g",
     "section", ["돼지고기"]),
    ("돼지고기 75%\n원재료명: 소맥분", "full_risk_outside", ["돼지고기"]),
    ("주정 함유\n성분: 정제수", "full_risk_outside", ["주정"]),
    ("제품 성분 검사서\n제품명: 라면\n내용량: 120g\n정제수, 돼지젤라틴, 주정",
     "full_no_label", ["돼지젤라틴", "주정"]),
    ("정제수, 돼지젤라틴, 에탄올\n원재료명:\n내용량: 100g", "full_no_label", ["돼지젤라틴", "에탄올"]),
    ("원재료: \n내용량: 100g", "full_no_label", []),
    ("원재료명(함량): 정제수, 돼지고기", "section", ["돼지고기"]),
    ("원재료명 | 함량(%) | 제조사\n정제수 | 50 | A사\n돼지젤라틴 | 5 | B사", "section", ["돼지젤라틴"]),
    ("원재료명 | 제조사: 공급업체\n돼지젤라틴 | B사", "section", ["돼지젤라틴"]),
    ("Ingredients: water, gelatin (manufactured from pork), ethanol Net: 100ml", "section", ["pork", "ethanol"]),
    ("원재료명: 정제수, 닭고기(제조사: A사), 돼지고기", "section", ["(제조사: A사)", "돼지고기"]),
    ("원재료: 정제수\n주의사항: 돼지고기·주정 사용 시설에서 제조\n내용량: 500g", "section", ["돼지고기", "주정"]),
    ("원재료: 정제수\n내용량: 100g\n돼지고기 함유", "full_risk_outside", ["돼지고기"]),
    ("원재료: 정제수\n내용량: 100g\n주정 함유\nIngredients: water", "full_risk_outside", ["주정"]),
])
def test_quick_extract_keeps_risk_text(client, extract_parser, text, mode, contains):
    extract_parser["text"] = text
    response = client.post("/pe/quick-check/extract", json=extract_payload())
    assert response.status_code == 200
    result = response.json()
    assert result["ok"] and result["mode"] == mode and "label_found" not in result
    for word in contains:
        assert word in result["ingredients_text"] + result["risk_text"]
    if mode == "full_risk_outside":
        assert result["ingredients_text"] == text
    if mode == "full_no_label":
        assert result["ingredients_text"] == ""


def test_ingredient_section_safe_packaging_still_selects_only_ingredients():
    assert qc.ingredient_section("제품명: 쿠키\n원재료명: 밀가루, 설탕, 버터\n내용량: 100g\n보관방법: 서늘한 곳") == (
        "밀가루, 설탕, 버터", "section")


def test_ingredient_section_inline_ocr_colons_do_not_require_word_spacing():
    assert qc.ingredient_section("제품명:쿠키원재료명:밀가루내용량:100g") == ("밀가루", "section")


@pytest.mark.parametrize("ingredients", [
    "milk, salt, rennet: 0.1%, starter",
    "water, cabernet: 2%, sugar",
    "water, internet: example.com, sugar, salt",
    "water, fernet: 2%, sugar",
    "water, tambahan: vanila, gula",
])
def test_ingredient_section_preserves_whole_words_containing_english_labels(ingredients):
    assert qc.ingredient_section("Ingredients: " + ingredients) == (ingredients, "section")


@pytest.mark.parametrize("label", ["Ingredients", "Komposisi", "Bahan", "Net", "Nutrition", "Storage", "Manufactured"])
@pytest.mark.parametrize("word", ["x{}", "{}x"])
def test_ingredient_section_english_labels_need_both_letter_boundaries(label, word):
    ingredients = "water, " + word.format(label) + ": sugar, salt"
    assert qc.ingredient_section("Ingredients: " + ingredients) == (ingredients, "section")


@pytest.mark.parametrize("label", ["원재료명", "성분", "내용량", "영양성분"])
def test_ingredient_section_korean_labels_cannot_split_english_words(label):
    ingredients = f"정제수, word{label}: 설탕, 소금"
    assert qc.ingredient_section("원재료명: " + ingredients) == (ingredients, "section")


@pytest.mark.parametrize("label", ["Net", "Nutrition", "Storage", "Manufactured", "내용량"])
@pytest.mark.parametrize("colon", [":", "："])
def test_ingredient_section_keeps_korean_glued_ocr_end_labels(label, colon):
    assert qc.ingredient_section(f"제품명:쿠키원재료명:밀가루{label}{colon}100g") == ("밀가루", "section")


@pytest.mark.parametrize("text", ["rennet: 0.1%", "Netwater:", "물Netwater:", "물Net : 100g"])
def test_ingredient_label_span_guard_also_rejects_word_splits_without_regex_boundaries(text):
    assert not list(qc._ingredient_labels(re.compile("net", re.IGNORECASE), text))


@pytest.mark.parametrize("ingredients", [
    "정제수, 소스(성분: 대두, 돼지고기)",
    "정제수, 복합조미식품(주성분: 소맥분, 돼지고기), 설탕",
    "tepung, perisa (tambahan: vanila), gula",
    "정제수, 소스（성분: 대두, 돼지고기）",
    "정제수, 소스[성분: 대두, 돼지고기]",
    "정제수, 소스{성분: 대두, 돼지고기}",
    "정제수, 소스(혼합물[Ingredients: soy, pork])",
])
def test_ingredient_section_ignores_start_labels_inside_brackets(ingredients):
    assert qc.ingredient_section("원재료명: " + ingredients) == (ingredients, "section")


def test_ingredient_section_bracketed_start_alone_keeps_full_text():
    text = "소스(성분: 대두, 돼지고기)"
    assert qc.ingredient_section(text) == (text, "full_no_label")


def test_ingredient_section_removes_table_delimiter():
    assert qc.ingredient_section("원재료명 | 밀가루, 설탕") == ("밀가루, 설탕", "section")


@pytest.mark.parametrize("marker", ["[원재료목록]", "[원문 시트]", "[전성분표]", "[제품목록]",
                                    "[원재료 확인대기]", "[제품/시트: 제품A]",
                                    "[구조:제품×원재료매트릭스]"])
def test_ingredient_section_office_structure_keeps_everything(marker, monkeypatch):
    monkeypatch.setattr(qc, "analyze", lambda _: pytest.fail("Structured Office text must not be sectioned"))
    text = f"{marker}\n돼지젤라틴\n원재료명: 정제수\n제조사: A사"
    assert qc.ingredient_section(text) == (text, "full_no_label")


def test_ingredient_section_plain_sheet_marker_keeps_outside_risk():
    text = "[시트/제품명: 제품A]\n돼지젤라틴\n원재료명: 정제수\n제조사: A사"
    assert qc.ingredient_section(text) == (text, "full_risk_outside")


@pytest.mark.parametrize("label", ["성분 검사서", "Bahan pengemas: plastik", "All ingredients are halal"])
def test_ingredient_section_does_not_treat_prose_as_labels(label):
    text = f"{label}\n정제수, 돼지젤라틴, 주정"
    assert qc.ingredient_section(text) == (text, "full_no_label")


@pytest.mark.parametrize("prefix", ["  ", "| ", "- ", "• ", "※ "])
@pytest.mark.parametrize("boundary", [": ", "： ", "\n", " |\n"])
def test_ingredient_section_line_heading_boundaries(prefix, boundary):
    selected, mode = qc.ingredient_section(f"{prefix}원재료명{boundary}정제수\n내용량: 100g")
    assert mode == "section" and "정제수" in selected and "내용량" not in selected


@pytest.mark.parametrize("label", ["Manufactured from pork", "Net weight 5%", "보관방법 안내"])
def test_ingredient_section_end_labels_require_boundary(label):
    text = f"정제수\n{label}, 에탄올"
    assert qc.ingredient_section("원재료: " + text) == (text, "section")


@pytest.mark.parametrize("row,restricted", [
    ({"restrictions": [{"uid": "ing.pork"}], "basis": []}, True),
    ({"sub_results": [{"restrictions": [{"uid": "ing.ethanol"}]}]}, True),
    ({"restrictions": [], "basis": [{"key": "qc_basis_risk"}]}, False),
    ({"restrictions": [], "basis": [], "sub_results": [{"basis": [{"key": "qc_basis_risk"}]}]}, False),
])
def test_ingredient_section_uses_all_analyzer_rows_and_all_discarded_spans(monkeypatch, row, restricted):
    text = "앞부분\n원재료: 정제수\n내용량: 사이부분\nIngredients: water\nStorage: 뒷부분"
    checked = []
    def analyze(raw):
        checked.append(raw)
        return {"rows": [{"restrictions": [], "basis": []}, row]}
    monkeypatch.setattr(qc, "analyze", analyze)
    assert qc.ingredient_section(text) == ((text, "full_risk_outside") if restricted else ("정제수\nwater", "section"))
    assert all("\n" not in chunk and len(chunk) <= 2000 for chunk in checked)
    assert all("정제수" not in chunk and "water" not in chunk for chunk in checked)
    assert all(any(word in chunk for chunk in checked) for word in ("앞부분", "사이부분", "뒷부분"))


def test_ingredient_section_analyzer_failure_keeps_full_text(monkeypatch):
    def unavailable(_):
        raise ValueError("Cannot parse discarded text")
    monkeypatch.setattr(qc, "analyze", unavailable)
    text = "앞부분\n원재료: 정제수\n내용량: 100g"
    assert qc.ingredient_section(text) == ("정제수", "section")
    restricted = text + "\nPork (gelatin"
    assert qc.ingredient_section(restricted) == (restricted, "full_risk_outside")
    def failed_judgment(*args):
        raise RuntimeError("Cannot judge discarded text")
    monkeypatch.setattr(qc.material_tiers, "preassessment_restrictions", failed_judgment)
    assert qc.ingredient_section(text) == (text, "full_risk_outside")


@pytest.mark.parametrize("filename", ["label.exe", "label.txt", "label.PNG.exe", "label"])
def test_quick_extract_rejects_file_types(client, extract_parser, filename):
    response = client.post("/pe/quick-check/extract", json=extract_payload(filename))
    assert response.status_code == 422 and response.json()["detail"] == {"code": "QC_FILE_TYPE"}
    assert not extract_parser["calls"]


@pytest.mark.parametrize("filename", ["label.jpg", "label.jpeg", "label.png", "label.pdf", "label.docx", "label.xlsx"])
def test_quick_extract_rejects_signature_mismatch(client, extract_parser, filename):
    response = client.post("/pe/quick-check/extract", json=extract_payload(filename, b"unrelated bytes"))
    assert response.status_code == 422 and response.json()["detail"] == {"code": "QC_FILE_INVALID"}
    assert not extract_parser["calls"]


@pytest.mark.parametrize("encoded", ["", "!!!", "YWJj$", "한글", "data:image/png;base64,aGVsbG8="])
def test_quick_extract_rejects_empty_and_invalid_base64(client, extract_parser, encoded):
    response = client.post("/pe/quick-check/extract", json={**extract_payload(), "file_b64": encoded})
    assert response.status_code == 422 and response.json()["detail"] == {"code": "QC_FILE_INVALID"}
    assert not extract_parser["calls"]


@pytest.mark.parametrize("changes", [{"filename": ""}, {"filename": "x" * 197 + ".png"},
                                     {"filename": 123}, {"file_b64": 123}, {"unexpected": "field"}])
def test_quick_extract_request_schema(client, extract_parser, changes):
    response = client.post("/pe/quick-check/extract", json={**extract_payload(), **changes})
    assert response.status_code == 422
    assert not extract_parser["calls"]


@pytest.mark.parametrize("excess", [0, 1])
def test_quick_extract_20mb_decoded_limit_and_large_json_allowance(client, extract_parser, excess):
    raw = _PNG + b"\x00" * (m._PUBLIC_UPLOAD_MAX_BYTES + excess - len(_PNG))
    response = client.post("/pe/quick-check/extract", json=extract_payload(raw=raw))
    if excess:
        assert response.status_code == 413 and response.json()["detail"] == {"code": "QC_FILE_TOO_LARGE"}
        assert not extract_parser["calls"]
    else:
        assert response.status_code == 200 and response.json()["ok"] is True
        assert len(extract_parser["calls"]) == 1


def test_quick_extract_busy_then_available(client, extract_parser):
    assert pe._QC_EXTRACT_SEMAPHORE.acquire(blocking=False)
    try:
        response = client.post("/pe/quick-check/extract", json=extract_payload())
        assert response.status_code == 429 and response.json()["detail"] == {"code": "QC_EXTRACT_BUSY"}
        assert not extract_parser["calls"]
    finally:
        pe._QC_EXTRACT_SEMAPHORE.release()
    assert client.post("/pe/quick-check/extract", json=extract_payload()).json()["ok"] is True


def test_quick_extract_parser_exception_releases_semaphore_without_leaking_content(client, extract_parser, caplog):
    extract_parser["error"] = RuntimeError("private document content")
    response = client.post("/pe/quick-check/extract", json=extract_payload())
    assert response.status_code == 200 and response.json() == {"ok": False, "code": "QC_NO_TEXT"}
    assert "private document content" not in caplog.text
    del extract_parser["error"]
    assert client.post("/pe/quick-check/extract", json=extract_payload()).json()["ok"] is True


@pytest.mark.parametrize("parsed,ocr_error", [("", False), (" \n\t", False),
    (intake._ParsedText("", {"_ocr_error": "private diagnostics"}), True),
    (intake._ParsedText("incomplete text", {"_ocr_error": "private diagnostics"}), True)])
def test_quick_extract_no_text_and_private_ocr_errors(client, extract_parser, parsed, ocr_error):
    extract_parser["text"] = parsed
    response = client.post("/pe/quick-check/extract", json=extract_payload())
    expected = {"ok": False, "code": "QC_NO_TEXT", **({"ocr_error": True} if ocr_error else {})}
    assert response.status_code == 200 and response.json() == expected
    extract_parser["text"] = "원재료: 에탄올"
    assert client.post("/pe/quick-check/extract", json=extract_payload()).json()["ok"] is True


def test_quick_extract_truncates_at_20000_characters(client, extract_parser):
    text = "돼지, 에탄올," * 3000
    extract_parser["text"] = "원재료명: " + text
    response = client.post("/pe/quick-check/extract", json=extract_payload())
    assert response.status_code == 200
    assert response.json() == extracted(text[:20000], truncated=True)
    assert len(response.json()["ingredients_text"]) == 20000


def test_quick_extract_hourly_ip_budget(client, extract_parser):
    for index in range(61):
        response = client.post("/pe/quick-check/extract", json=extract_payload(),
            headers={"X-Forwarded-For": f"198.51.100.{index}, 203.0.113.92"})
        assert response.status_code == (200 if index < 60 else 429)
    assert response.json()["detail"] == {"code": "RATE_LIMITED"}
    assert len(extract_parser["calls"]) == 60
    assert list(mail_features._hits) == [("pe-quick-extract-ip", hashlib.sha256(b"203.0.113.92").hexdigest())]


@pytest.mark.parametrize("budget", ["ocr", "public"])
def test_quick_extract_minute_budgets_ignore_rotating_tokens(client, extract_parser, monkeypatch, budget):
    monkeypatch.setenv("GLHAC_RATE_LIMIT_PER_MIN", "120")
    monkeypatch.setenv("GLHAC_PUBLIC_RATE_LIMIT_PER_MIN", "1" if budget == "public" else "120")
    monkeypatch.setenv("GLHAC_PUBLIC_OCR_RPM", "1" if budget == "ocr" else "120")
    for index in range(2):
        response = client.post("/pe/quick-check/extract", json=extract_payload(),
            headers={"Authorization": f"Bearer token-{index}", "X-Forwarded-For": f"203.0.113.{index + 1}"})
        assert response.status_code == (200 if index == 0 else 429)
    result = response.json()
    assert (result.get("detail") if isinstance(result.get("detail"), dict) else result)["code"] == "RATE_LIMITED"
    assert len(extract_parser["calls"]) == 1


def test_quick_extract_disabled_outside_edition(client, extract_parser, monkeypatch):
    monkeypatch.delenv("GLHAC_EDITION")
    response = client.post("/pe/quick-check/extract", json=extract_payload())
    assert response.status_code == 404
    assert not extract_parser["calls"] and not mail_features._hits


@pytest.mark.parametrize("headers,expected_reads", [([(b"content-length", b"129")], 0),
                                                     ([], 2), ([(b"content-length", b"1")], 2)])
def test_quick_extract_upload_body_limit_counts_streamed_bytes(monkeypatch, headers, expected_reads):
    monkeypatch.setattr(m, "_PUBLIC_UPLOAD_BODY_MAX_BYTES", 128)
    chunks, messages, reads = [b"x" * 64, b"x" * 65], [], []
    async def receive():
        reads.append(True)
        return {"type": "http.request", "body": chunks.pop(0), "more_body": True}
    async def downstream(scope, receive, send):
        pytest.fail("Oversized upload reached JSON parsing")
    async def send(message):
        messages.append(message)
    async def run():
        await m._PublicBodyLimitMiddleware(downstream)({"type": "http", "method": "POST",
            "path": "/pe/quick-check/extract/", "headers": headers}, receive, send)
    anyio.run(run)
    assert len(reads) == expected_reads and messages[0]["status"] == 413
    assert json.loads(messages[1]["body"])["detail"] == {"code": "REQUEST_TOO_LARGE", "max_bytes": 128}


def test_quick_extract_checks_type_and_base64_length_before_semaphore_and_decode(client, extract_parser, monkeypatch):
    class Unavailable:
        def acquire(self, **kwargs):
            pytest.fail("Oversized base64 must be rejected before acquiring the semaphore")
    monkeypatch.setattr(pe, "_QC_EXTRACT_SEMAPHORE", Unavailable())
    monkeypatch.setattr(m, "_PUBLIC_UPLOAD_MAX_BYTES", 12)
    monkeypatch.setattr(pe.base64, "b64decode", lambda *a, **kw: pytest.fail("Must not decode oversized base64"))
    for filename, code, status in [("x.exe", "QC_FILE_TYPE", 422), ("x.png", "QC_FILE_TOO_LARGE", 413)]:
        response = client.post("/pe/quick-check/extract", json={"filename": filename, "file_b64": "A" * 20})
        assert response.status_code == status and response.json()["detail"] == {"code": code}
    assert not extract_parser["calls"]


def test_quick_extract_busy_rejects_before_decoding(client, extract_parser, monkeypatch):
    body = extract_payload()
    assert pe._QC_EXTRACT_SEMAPHORE.acquire(blocking=False)
    try:
        monkeypatch.setattr(pe.base64, "b64decode", lambda *a, **kw: pytest.fail("Busy upload must not decode"))
        response = client.post("/pe/quick-check/extract", json=body)
        assert response.status_code == 429 and response.json()["detail"] == {"code": "QC_EXTRACT_BUSY"}
        assert not extract_parser["calls"]
    finally:
        pe._QC_EXTRACT_SEMAPHORE.release()


def assert_extract_invalid(client, extract_parser, raw, filename="label.docx", code="QC_FILE_INVALID"):
    response = client.post("/pe/quick-check/extract", json=extract_payload(filename, raw))
    assert response.status_code == 422 and response.json()["detail"] == {"code": code}
    assert not extract_parser["calls"]
    assert pe._QC_EXTRACT_SEMAPHORE.acquire(blocking=False)
    pe._QC_EXTRACT_SEMAPHORE.release()


def replace_office_parts(raw, replacements, compression=zipfile.ZIP_DEFLATED):
    output = BytesIO()
    with zipfile.ZipFile(BytesIO(raw)) as original, zipfile.ZipFile(output, "w", compression=compression) as archive:
        for name in original.namelist():
            archive.writestr(name, replacements.get(name, original.read(name)))
    return output.getvalue()


@pytest.mark.parametrize("ext", ["docx", "xlsx"])
@pytest.mark.parametrize("size", [65536, 65600, 70 * 1024, 2 * 65536, 3 * 65536, 200 * 1024])
def test_quick_extract_accepts_large_deflated_office_entries(client, extract_parser, ext, size):
    raw = office_bytes(ext)
    part = "word/document.xml" if ext == "docx" else "xl/worksheets/sheet1.xml"
    with zipfile.ZipFile(BytesIO(raw)) as archive:
        original = archive.read(part)
    # Whitespace after the root is valid XML and exercises buffered LZ77 output.
    raw = replace_office_parts(raw, {part: original + b" " * (size - len(original))})
    with zipfile.ZipFile(BytesIO(raw)) as archive:
        assert archive.getinfo(part).file_size == size
        assert archive.getinfo(part).compress_type == zipfile.ZIP_DEFLATED
    response = client.post("/pe/quick-check/extract", json=extract_payload(f"label.{ext}", raw))
    assert response.status_code == 200 and response.json()["ok"]
    assert extract_parser["calls"] == [(f"upload.{ext}", raw)]


@pytest.mark.parametrize("ext", ["docx", "xlsx"])
def test_quick_extract_drains_output_after_consuming_all_compressed_bytes(client, extract_parser, ext):
    output = BytesIO(office_bytes(ext))
    with zipfile.ZipFile(output, "a", compression=zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("padding.xml", b"<x/>" + b" " * (65537 - 4))
    raw = output.getvalue()
    response = client.post("/pe/quick-check/extract", json=extract_payload(f"label.{ext}", raw))
    assert response.status_code == 200 and response.json()["ok"]
    assert extract_parser["calls"] == [(f"upload.{ext}", raw)]


@pytest.mark.parametrize("violation", [None, "size", "crc", "incomplete", "trailing"])
def test_quick_extract_bounded_drain_checks_every_output_chunk(monkeypatch, violation):
    data = b"<x/>" + b" " * (200 * 1024 - 4)
    output = BytesIO()
    with zipfile.ZipFile(output, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("padding.xml", data)
    calls = []
    class BufferedInflater:
        # Model a decoder that consumes all input while retaining output.
        eof, unconsumed_tail, unused_data = False, b"", b""
        pending = data + b"extra" if violation == "size" else data
        def decompress(self, compressed, max_length):
            assert max_length == 65536
            calls.append(compressed)
            chunk, self.pending = self.pending[:max_length], self.pending[max_length:]
            if violation == "crc":
                chunk = chunk.replace(b" ", b"x")
            self.eof = not self.pending and violation != "incomplete"
            if self.eof and violation == "trailing":
                self.unused_data = b"extra compressed bytes"
            return chunk
    monkeypatch.setattr(pe.zlib, "decompressobj", lambda *a: BufferedInflater())
    if violation:
        with pytest.raises(pe.HTTPException) as caught:
            pe._quick_check_office_limits(output.getvalue())
        assert caught.value.status_code == 422 and caught.value.detail == {"code": "QC_FILE_INVALID"}
    else:
        pe._quick_check_office_limits(output.getvalue())
    assert calls[0] and all(chunk == b"" for chunk in calls[1:]) and len(calls) >= 4


def worksheet_cells(count, first_cell_offset=None):
    prefix = (b'<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
              b'<cols><col min="1" max="100" width="10" customWidth="1"/></cols><sheetData>')
    if first_cell_offset is not None:
        prefix += b" " * (first_cell_offset - len(prefix) - len(b"<row>"))
    rows = b"".join(b"<row>" + b"<c/>" * min(100, count - offset) + b"</row>"
                    for offset in range(0, count, 100))
    return prefix + rows + b"</sheetData></worksheet>"


@pytest.mark.parametrize("count", [100_000, 100_001])
def test_quick_extract_xlsx_public_cell_limit(client, extract_parser, monkeypatch, count):
    raw = replace_office_parts(office_bytes("xlsx"), {"xl/worksheets/sheet1.xml": worksheet_cells(count)})
    if count > 100_000:
        monkeypatch.setattr(m, "_validate_upload_type", lambda *a: pytest.fail("Too many cells reached shared validation"))
        assert_extract_invalid(client, extract_parser, raw, "label.xlsx")
    else:
        response = client.post("/pe/quick-check/extract", json=extract_payload("label.xlsx", raw))
        assert response.status_code == 200 and response.json()["ok"]
        assert extract_parser["calls"] == [("upload.xlsx", raw)]


@pytest.mark.parametrize("compression", [zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED])
@pytest.mark.parametrize("offset", [65534, 65535])
def test_quick_extract_xlsx_counts_cells_split_across_output_chunks(client, extract_parser, monkeypatch, compression, offset):
    sheet = worksheet_cells(100_001, first_cell_offset=offset)
    assert sheet[offset:offset + 4] == b"<c/>"
    raw = replace_office_parts(office_bytes("xlsx"), {"xl/worksheets/sheet1.xml": sheet}, compression)
    monkeypatch.setattr(m, "_validate_upload_type", lambda *a: pytest.fail("Split cells bypassed the public limit"))
    assert_extract_invalid(client, extract_parser, raw, "label.xlsx")


def test_quick_extract_xlsx_cell_limit_counts_all_sheets(client, extract_parser, monkeypatch):
    from openpyxl import Workbook
    output = BytesIO()
    workbook = Workbook()
    workbook.create_sheet("Second")
    workbook.save(output)
    workbook.close()
    raw = replace_office_parts(output.getvalue(), {
        "xl/worksheets/sheet1.xml": worksheet_cells(50_000),
        "xl/worksheets/sheet2.xml": worksheet_cells(50_001),
    })
    monkeypatch.setattr(m, "_validate_upload_type", lambda *a: pytest.fail("Combined cell count bypassed the public limit"))
    assert_extract_invalid(client, extract_parser, raw, "label.xlsx")


@pytest.mark.parametrize("ext", ["docx", "xlsx"])
def test_quick_extract_rejects_forged_zip_size_even_with_matching_prefix_crc(client, extract_parser, monkeypatch, ext):
    output = BytesIO(office_bytes(ext))
    with zipfile.ZipFile(output, "a", compression=zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("bomb.xml", b"A" * (31 * 1024 * 1024))
        entry = archive.getinfo("bomb.xml")
    raw = bytearray(output.getvalue())
    crc = zlib.crc32(b"A")
    struct.pack_into("<I", raw, entry.header_offset + 14, crc)
    struct.pack_into("<I", raw, entry.header_offset + 22, 1)
    central = raw.index(b"PK\x01\x02")
    while raw[central + 46:central + 54] != b"bomb.xml":
        name, extra, comment = struct.unpack_from("<HHH", raw, central + 28)
        central += 46 + name + extra + comment
    struct.pack_into("<I", raw, central + 16, crc)
    struct.pack_into("<I", raw, central + 24, 1)
    # Standard ZIP streaming silently returns only the forged declared prefix.
    with zipfile.ZipFile(BytesIO(raw)) as archive:
        assert archive.read("bomb.xml") == b"A"
    monkeypatch.setattr(m, "_validate_upload_type", lambda *a: pytest.fail("Bomb reached the shared Office parser"))
    assert_extract_invalid(client, extract_parser, bytes(raw), f"label.{ext}")


@pytest.mark.parametrize("violation", ["entries", "total_size", "crc", "declared_size"])
def test_quick_extract_office_limits_precede_shared_validation(client, extract_parser, monkeypatch, violation):
    output = BytesIO()
    with zipfile.ZipFile(output, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        if violation == "entries":
            for index in range(2001):
                archive.writestr(f"entry{index}.xml", b"")
        else:
            archive.writestr("entry.xml", b"A" * (31 * 1024 * 1024 if violation == "total_size" else 100))
    raw = bytearray(output.getvalue())
    if violation in {"crc", "declared_size"}:
        central = raw.index(b"PK\x01\x02")
        local_offset, central_offset, value = (14, 16, 0) if violation == "crc" else (22, 24, 101)
        struct.pack_into("<I", raw, local_offset, value)
        struct.pack_into("<I", raw, central + central_offset, value)
    monkeypatch.setattr(m, "_validate_upload_type", lambda *a: pytest.fail("Invalid ZIP reached shared validation"))
    assert_extract_invalid(client, extract_parser, bytes(raw))


@pytest.mark.parametrize("ext", ["docx", "xlsx"])
def test_quick_extract_rejects_zip_without_office_structure(client, extract_parser, ext):
    output = BytesIO()
    with zipfile.ZipFile(output, "w") as archive:
        archive.writestr("unrelated.txt", "water")
    assert_extract_invalid(client, extract_parser, output.getvalue(), f"label.{ext}")


@pytest.mark.parametrize("kind", ["too_many_pages", "encrypted", "corrupt", "repaired"])
def test_quick_extract_pdf_limits(client, extract_parser, kind):
    raw = pdf_bytes(pages=11 if kind == "too_many_pages" else 1, encrypted=kind == "encrypted")
    if kind == "corrupt":
        raw = b"%PDF-1.7\nnot a PDF"
    elif kind == "repaired":
        raw = raw.split(b"startxref")[0] + b"%%EOF\n"
    code = "QC_FILE_TOO_MANY_PAGES" if kind == "too_many_pages" else "QC_FILE_INVALID"
    assert_extract_invalid(client, extract_parser, raw, "label.pdf", code)


def test_quick_extract_ten_page_pdf_and_normalized_filename(client, extract_parser, monkeypatch):
    raw, validated = pdf_bytes(pages=10), []
    validate = m._validate_upload_type
    def record(data, filename):
        validated.append(filename)
        return validate(data, filename)
    monkeypatch.setattr(m, "_validate_upload_type", record)
    response = client.post("/pe/quick-check/extract", json=extract_payload("품목제조보고서\nprivate-name.PDF", raw))
    assert response.status_code == 200 and response.json()["ok"]
    assert validated == ["upload.pdf"] and extract_parser["calls"] == [("upload.pdf", raw)]


def test_quick_extract_accepts_pdf_with_only_owner_print_restrictions(client, extract_parser):
    import fitz
    raw = pdf_bytes(restricted=True)
    with fitz.open(stream=raw, filetype="pdf") as document:
        assert not document.needs_pass and not document.permissions & fitz.PDF_PERM_PRINT
    response = client.post("/pe/quick-check/extract", json=extract_payload("label.pdf", raw))
    assert response.status_code == 200 and response.json()["ok"]
    assert extract_parser["calls"] == [("upload.pdf", raw)]


def test_quick_extract_pdf_encryption_flag_alone_is_not_a_password_gate(monkeypatch):
    from types import SimpleNamespace
    @contextmanager
    def document(**kwargs):
        yield SimpleNamespace(needs_pass=False, is_encrypted=True, is_repaired=False, page_count=1)
    monkeypatch.setattr(intake, "pdf_document", document)
    pe._quick_check_pdf_limits(b"owner-restricted PDF")


def test_quick_extract_png_pixel_limit(client, extract_parser):
    raw = bytearray(_PNG)
    struct.pack_into(">II", raw, 16, 10000, 5000)
    struct.pack_into(">I", raw, 29, zlib.crc32(raw[12:29]))
    assert_extract_invalid(client, extract_parser, bytes(raw), "huge.png")


@pytest.mark.parametrize("failure", ["file_deadline", "total_deadline", "timeout_error"])
def test_quick_extract_timeout_restores_control_and_releases_semaphore(client, extract_parser, monkeypatch, failure):
    control, contexts = intake._intake_control, []
    @contextmanager
    def record_control(*args):
        previous = (intake._ARCHIVE_CONTROL.get(), intake._INTAKE_TOTAL_DEADLINE.get(), intake._INTAKE_STOPPED.get())
        try:
            with control(*args):
                yield
        finally:
            contexts.append((intake._ARCHIVE_CONTROL.get(), intake._INTAKE_TOTAL_DEADLINE.get(), intake._INTAKE_STOPPED.get()))
            assert contexts[-1] == previous
    def timeout(name, raw, *, ocr_sink=None):
        stopped, deadline = intake._ARCHIVE_CONTROL.get()
        assert not stopped.is_set() and 59 <= deadline - pe.time.monotonic() <= 60
        assert intake._INTAKE_TOTAL_DEADLINE.get() == deadline
        if failure == "timeout_error":
            raise TimeoutError("private timeout details")
        variable = intake._ARCHIVE_CONTROL if failure == "file_deadline" else intake._INTAKE_TOTAL_DEADLINE
        expired = pe.time.monotonic() - 1
        token = variable.set((stopped, expired) if failure == "file_deadline" else expired)
        try:
            intake._check_archive_work()
        finally:
            variable.reset(token)
    monkeypatch.setattr(intake, "_intake_control", record_control)
    monkeypatch.setattr(intake, "parse_file", timeout)
    response = client.post("/pe/quick-check/extract", json=extract_payload())
    assert response.status_code == 200 and response.json() == {"ok": False, "code": "QC_TIMEOUT"}
    assert len(contexts) == 1
    assert pe._QC_EXTRACT_SEMAPHORE.acquire(blocking=False)
    pe._QC_EXTRACT_SEMAPHORE.release()
    monkeypatch.setattr(intake, "parse_file", lambda *a, **kw: "원재료: 정제수")
    assert client.post("/pe/quick-check/extract", json=extract_payload()).json()["ok"]


def test_quick_extract_preserves_parser_truncation(client, extract_parser):
    extract_parser["text"] = intake._ParsedText("원재료명: 정제수", {"_truncated": {"kind": "chars", "limit": 20000}})
    response = client.post("/pe/quick-check/extract", json=extract_payload())
    assert response.status_code == 200
    assert response.json() == extracted("정제수", truncated=True)


@pytest.mark.parametrize("cancel", [True, False])
def test_quick_extract_deadline_signals_existing_ocr_cancellation_and_cleans_timer(client, extract_parser, monkeypatch, cancel):
    timers = []
    class Timer:
        def __init__(self, seconds, callback):
            self.seconds, self.callback = seconds, callback
            self.started = self.cancelled = False
            timers.append(self)
        def start(self):
            self.started = True
        def cancel(self):
            self.cancelled = True
    def parse(name, raw, *, ocr_sink=None):
        assert timers[0].seconds == 60 and timers[0].started and timers[0].daemon
        if cancel:
            timers[0].callback()
        intake._check_intake_stopped()  # The same check used while waiting for OCR.
        return "원재료: 정제수"
    monkeypatch.setattr(pe.threading, "Timer", Timer)
    monkeypatch.setattr(intake, "parse_file", parse)
    response = client.post("/pe/quick-check/extract", json=extract_payload())
    assert response.status_code == 200
    assert response.json() == ({"ok": False, "code": "QC_TIMEOUT"} if cancel else extracted("정제수"))
    assert timers[0].cancelled
    assert pe._QC_EXTRACT_SEMAPHORE.acquire(blocking=False)
    pe._QC_EXTRACT_SEMAPHORE.release()


@pytest.mark.parametrize("stage", ["decode", "office", "pdf", "validate", "section", "fields"])
@pytest.mark.parametrize("expire", [False, True])
def test_quick_extract_deadline_covers_all_work_after_semaphore(client, extract_parser, monkeypatch, stage, expire):
    timers, checked = [], []
    class Timer:
        def __init__(self, seconds, callback):
            assert seconds == 60
            self.callback, self.started, self.cancelled = callback, False, False
            timers.append(self)
        def start(self):
            self.started = True
        def cancel(self):
            self.cancelled = True
    owner, attribute = {
        "decode": (pe.base64, "b64decode"), "office": (pe, "_quick_check_office_limits"),
        "pdf": (pe, "_quick_check_pdf_limits"), "validate": (m, "_validate_upload_type"),
        "section": (qc, "ingredient_section"),
        "fields": (qc, "document_fields"),
    }[stage]
    original = getattr(owner, attribute)
    def run(*args, **kwargs):
        stopped, deadline = intake._ARCHIVE_CONTROL.get()
        assert stopped is intake._INTAKE_STOPPED.get()
        assert intake._INTAKE_TOTAL_DEADLINE.get() == deadline
        assert 59 <= deadline - pe.time.monotonic() <= 60
        assert timers[0].started and timers[0].daemon
        assert not pe._QC_EXTRACT_SEMAPHORE.acquire(blocking=False)
        checked.append(stage)
        result = original(*args, **kwargs)
        if expire:
            timers[0].callback()
        return result
    raw = office_bytes("xlsx") if stage == "office" else pdf_bytes() if stage == "pdf" else _PNG
    filename = "label.xlsx" if stage == "office" else "label.pdf" if stage == "pdf" else "label.png"
    monkeypatch.setattr(pe.threading, "Timer", Timer)
    monkeypatch.setattr(owner, attribute, run)
    response = client.post("/pe/quick-check/extract", json=extract_payload(filename, raw))
    assert response.status_code == 200 and checked == [stage]
    if expire:
        assert response.json() == {"ok": False, "code": "QC_TIMEOUT"}
        if stage not in {"section", "fields"}:
            assert not extract_parser["calls"]
    else:
        assert response.json()["ok"]
    assert timers[0].cancelled
    assert pe._QC_EXTRACT_SEMAPHORE.acquire(blocking=False)
    pe._QC_EXTRACT_SEMAPHORE.release()


@pytest.mark.parametrize("stage", ["pdf", "validate"])
@pytest.mark.parametrize("failure", [intake.IntakeFileTimeout, intake.IntakeTotalTimeout, TimeoutError])
def test_quick_extract_prevalidation_timeout_does_not_become_invalid(client, extract_parser, monkeypatch, stage, failure):
    @contextmanager
    def blocked_pdf():
        assert intake._ARCHIVE_CONTROL.get()[1] is not None
        raise failure()
        yield
    def blocked_validation(*args):
        assert intake._ARCHIVE_CONTROL.get()[1] is not None
        raise failure()
    if stage == "pdf":
        monkeypatch.setattr(intake, "pdf_access", blocked_pdf)
    else:
        monkeypatch.setattr(m, "_validate_upload_type", blocked_validation)
    response = client.post("/pe/quick-check/extract", json=extract_payload("label.pdf", pdf_bytes()))
    assert response.status_code == 200 and response.json() == {"ok": False, "code": "QC_TIMEOUT"}
    assert not extract_parser["calls"]
    assert pe._QC_EXTRACT_SEMAPHORE.acquire(blocking=False)
    pe._QC_EXTRACT_SEMAPHORE.release()


@pytest.mark.parametrize("stage", ["pdf", "validate"])
def test_quick_extract_cancels_pdf_lock_wait_during_prevalidation(client, extract_parser, monkeypatch, stage):
    attempts = []
    class HeldLock:
        def acquire(self, timeout):
            attempts.append(timeout)
            stopped, deadline = intake._ARCHIVE_CONTROL.get()
            assert deadline is not None
            stopped.set()
            return False
        def release(self):
            pytest.fail("A lock held by another request must not be released")
    monkeypatch.setattr(intake, "PDF_LOCK", HeldLock())
    if stage == "validate":
        monkeypatch.setattr(pe, "_quick_check_pdf_limits", lambda raw: None)
    response = client.post("/pe/quick-check/extract", json=extract_payload("label.pdf", pdf_bytes()))
    assert response.status_code == 200 and response.json() == {"ok": False, "code": "QC_TIMEOUT"}
    assert attempts == [0.1] and not extract_parser["calls"]
    assert pe._QC_EXTRACT_SEMAPHORE.acquire(blocking=False)
    pe._QC_EXTRACT_SEMAPHORE.release()


def test_parentheses_children_semicolons_nested_and_duplicates():
    rows = qc.split_ingredients(" 간장(대두, 소맥), 향미증진제(L-글루타민산나트륨); 간장(대두,소맥)\n"
                                "혼합물(소스(대두, 젤라틴), 정제염)\r\n정제수（물,소금）")
    assert [row["name"] for row in rows] == ["간장", "향미증진제", "혼합물", "정제수"]
    assert rows[0]["children"] == ["대두", "소맥"]
    assert rows[1]["children"] == ["L-글루타민산나트륨"]
    assert rows[2]["children"] == ["소스(대두, 젤라틴)", "정제염"]
    assert rows[3]["children"] == ["물", "소금"]
    assert all(row["original_names"] == [] for row in rows)
    assert rows[0]["input_name"] == "간장(대두, 소맥)"
    assert qc.analyze("혼합물(정제수, 젤라틴)")["rows"][0]["tier"] == "certificate"


@pytest.mark.parametrize("raw,name,child", [
    ("Chloride (Cl）", "Chloride", "Cl"), ("铁（Fe)", "铁", "Fe"),
])
def test_mixed_width_round_brackets_split_and_analyze(client, raw, name, child):
    parsed = qc.split_ingredients(raw)
    assert parsed[0]["input_name"] == raw
    assert parsed[0]["name"] == name and parsed[0]["children"] == [child]
    assert qc.analyze(raw)["rows"][0]["input_name"] == raw
    response = client.post("/pe/quick-check", json=payload(ingredients=raw))
    assert response.status_code == 200, response.text


def test_coa_mixed_brackets_and_recovery_preserve_groups():
    # Transcribed from COA_L-Arginine(250903676H); no local PDF dependency in CI.
    coa = "Chloride (Cl），% max 0.05 ＜0.05\n铁（Fe),% ≤ 0.003 ＜0.003\nHeavy metals（Pb）,% max 0.0015"
    assert qc.split_ingredients(coa)
    assert qc.analyze(coa)["rows"]
    assert qc.document_ingredients(coa)["mode"] == "full_no_label"
    for line in coa.splitlines():
        assert qc._document_line_parts(line) == [line]
    # Force recovery with a broken outer fragment; mixed inner groups stay intact.
    assert qc._document_line_parts("broken], blend（water, salt), blend(water, salt）") == [
        "broken]", "blend（water, salt)", "blend(water, salt）"]
    # A mixed closing bracket must also release ingredient-section label scanning.
    assert qc.ingredient_section("원재료명: 혼합물（물, 소금)\n보관방법: 서늘한 곳")[0] == "혼합물（물, 소금)"


def test_mixed_nested_brackets_deduplicate_without_changing_display():
    raw = "blend（sauce(water, salt）); blend(sauce（water,salt)); blend(sauce(water,salt))"
    rows = qc.split_ingredients(raw)
    assert len(rows) == 1 and rows[0]["input_name"] == raw.split(';')[0]


@pytest.mark.parametrize("name,risk", [
    ("Colorless", "low"), ("Colourless", "low"), ("COLORLESS", "low"),
    ("Color", "medium"), ("Colorant", "medium"), ("Colour", "medium"),
    ("Colourant", "medium"), ("food color", "medium"), ("Colorless alcohol", "medium"),
])
def test_colorless_does_not_weaken_color_or_other_risk_detection(name, risk):
    from app.screening import analyze_text_risk

    assert analyze_text_risk(name) == risk
    assert qc.document_ingredients(name)["risk_text"] == (name if name == "Colorless alcohol" else "")


@pytest.mark.parametrize("text,expected", [
    ("The product has NOT been tested on animals", ""),
    ("contains no animal products and/or ethyl alcohol", "contains no animal products and/or ethyl alcohol"),
])
def test_unlabelled_negative_animal_statements_remain_visible_in_contract(text, expected):
    assert qc.document_ingredients(text) == {
        "ingredients_text": "", "risk_text": expected, "mode": "full_no_label", "truncated": False}


@pytest.mark.parametrize("lang", ["ko", "en", "id"])
def test_anonymous_three_tiers_persistence_and_ip_hash(client, lang):
    ip = "203.0.113.92"
    response = client.post("/pe/quick-check", json=payload(lang=lang), headers={"X-Forwarded-For": ip})
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["result"]["counts"] == {"total": 4, "none": 1, "source_documents": 2, "certificate": 1}
    assert [row["tier"] for row in body["result"]["rows"]] == ["none", "certificate", "source_documents", "source_documents"]
    assert any(item["key"] == "qc_basis_exempt" and item["name"] for item in body["result"]["rows"][0]["basis"])
    assert any(item == {"key": "qc_basis_unknown"} for item in body["result"]["rows"][-1]["basis"])
    assert any(item["key"] == "qc_basis_risk" and item["name"] == "젤라틴" for item in body["result"]["rows"][1]["basis"])
    assert body["mail_status"] == "not_configured"
    with SessionLocal() as db:
        record = db.get(models.PreassessQuickCheck, body["id"])
        assert record.company == payload()["company"] and record.email == payload()["email"]
        assert record.phone == payload()["phone"] and record.ingredients_raw == payload()["ingredients"]
        assert record.lang == lang and record.created_at and record.result == body["result"]
        assert record.client_ip_hash == hashlib.sha256(ip.encode()).hexdigest()
        raw = db.execute(text("SELECT * FROM preassess_quick_check WHERE id = :id"), {"id": body["id"]}).mappings().one()
        assert ip not in str(dict(raw))
    assert all(ip not in str(key) for key in mail_features._hits)
    assert response.headers["cache-control"] == "no-store"


@pytest.mark.parametrize("changes", [
    {"company": " "}, {"company": "x" * 201}, {"product": ""}, {"product": "x" * 201},
    {"email": "wrong@address"}, {"email": "a" * 250 + "@example.com"}, {"email": "x@example.com\r\nBcc: a@b.com"},
    {"phone": ""}, {"phone": "01012345678"}, {"phone": "010-12-5678"},
    {"category": "invalid"}, {"category": "other"}, {"category_other": "x" * 201},
    {"ingredients": " , ; \n"}, {"ingredients": "x" * 20001}, {"ingredients": "x" * 301},
    {"ingredients": ",".join(f"item-{i}" for i in range(201))}, {"ingredients": "간장(대두,소맥"},
    {"ingredients": "간장)대두("}, {"ingredients": "()"},
    {"consent": False}, {"consent": "true"}, {"consent": 1}, {"lang": "fr"},
])
def test_validation_uses_existing_422_shape(client, changes):
    response = client.post("/pe/quick-check", json=payload(**changes))
    assert response.status_code == 422, response.text
    assert response.json()["detail"]["code"] == "VALIDATION_ERROR"
    assert not mail_features._hits


@pytest.mark.parametrize("missing", ["company", "email", "phone", "product", "category", "ingredients", "consent"])
def test_missing_required_values(client, missing):
    body = payload(); body.pop(missing)
    assert client.post("/pe/quick-check", json=body).status_code == 422


def test_limits_and_other_category_at_boundary(client):
    body = payload(company="x" * 200, product="x" * 200, category="other", category_other="직접 입력",
                   ingredients=",".join(["x" * 300, *[f"raw-{i}" for i in range(199)]]))
    response = client.post("/pe/quick-check", json=body)
    assert response.status_code == 200, response.text
    assert response.json()["result"]["counts"]["total"] == 200


@pytest.mark.parametrize("limited_by,maximum", [("ip", 10), ("email", 5)])
def test_hourly_rate_limits_and_reset(client, monkeypatch, limited_by, maximum):
    now = [10000.0]
    monkeypatch.setattr(mail_features.time, "time", lambda: now[0])
    def request(index):
        return client.post("/pe/quick-check", json=payload(ingredients="소듐벤조에이트",
            email=f"user{index}@example.com" if limited_by == "ip" else "SAME@example.com" if index % 2 else "same@example.com"),
            headers={"X-Forwarded-For": "203.0.113.9" if limited_by == "ip" else f"203.0.113.{index}"})
    for i in range(maximum):
        assert request(i).status_code == 200
    response = request(maximum)
    assert response.status_code == 429
    assert response.json()["detail"]["code"] == "EMAIL_RATE_LIMIT"
    now[0] += 3601
    assert request(maximum + 1).status_code == 200


def test_staff_list_latest_fifty_and_no_applicant_access(client, actors):
    assert client.get("/pe/quick-checks").status_code == 401
    for role in ("applicant", "consultant"):
        assert client.get("/pe/quick-checks", headers=actors[role]["headers"]).status_code == 403
    start = datetime.utcnow() + timedelta(days=1)
    with SessionLocal() as db:
        for i in range(53):
            db.add(models.PreassessQuickCheck(company=f"company-{i}", email="c@example.com", phone="010-1234-5678",
                product=f"product-{i}", category="food", ingredients_raw="소금", result=qc.analyze("소금"),
                lang="ko", client_ip_hash="a" * 64, created_at=start + timedelta(seconds=i)))
        db.commit()
    for role in ("admin", "auditor"):
        body = client.get("/pe/quick-checks", headers=actors[role]["headers"]).json()
        assert body["total"] >= 53 and len(body["items"]) == 50
        assert [item["company"] for item in body["items"]] == [f"company-{i}" for i in range(52, 2, -1)]
        assert not any(key in body["items"][0] for key in ("email", "phone", "client_ip_hash"))


@pytest.mark.parametrize("lang", ["ko", "en", "id"])
@pytest.mark.parametrize("fails", [False, True])
def test_background_mail_status_escaping_and_existing_document_copy(client, monkeypatch, lang, fails):
    sent = []
    monkeypatch.setattr(pe.mail_delivery, "settings", lambda: ("smtp.invalid", "sender@example.com"))
    def send(*args, **kwargs):
        sent.append((args, kwargs))
        if fails:
            raise RuntimeError("test delivery failure")
    monkeypatch.setattr(pe.mail_delivery, "send", send)
    company = '<script>alert("company")</script>&'
    body = client.post("/pe/quick-check", json=payload(company=company, lang=lang)).json()
    assert body["mail_status"] == "queued"
    args, kwargs = sent[0]
    with SessionLocal() as db:
        record = db.get(models.PreassessQuickCheck, body["id"])
        local, _ = pe._report_time(record.created_at.isoformat())
        document_no = f"QC-{local:%Y%m%d}-{record.id[:8].upper()}"
    assert set(kwargs) == {"subject_prefix", "attachments"} and kwargs["subject_prefix"] == ""
    assert len(kwargs["attachments"]) == 1
    attachment = kwargs["attachments"][0]
    assert set(attachment) == {"filename", "content_type", "data"}
    assert attachment["filename"] == document_no + ".pdf"
    assert attachment["content_type"] == "application/pdf"
    with fitz.open(stream=attachment["data"], filetype="pdf") as pdf:
        pdf_text = "".join("".join(page.get_text() for page in pdf).split())
        assert pdf.metadata["subject"] == document_no
        assert "DRAFT" not in pdf_text
        for row in body["result"]["rows"]:
            assert "".join(row["input_name"].split()) in pdf_text
    assert args[0] == payload()["email"]
    assert escape(company) in args[3] and company not in args[3]
    tr = pe._dictionary()[lang]
    assert tr["intake_mail_source_document"] in args[2]
    assert escape(tr["intake_mail_halal_document"]) in args[3]
    assert tr["qc_disclaimer"] in args[2]
    status_url = f"/pe/quick-check/{body['id']}/mail-status"
    assert client.get(status_url).status_code == 404
    assert client.get(status_url, headers={"X-Quick-Check-Token": "invalid"}).status_code == 404
    response = client.get(status_url, headers={"X-Quick-Check-Token": body["mail_token"]})
    assert response.json() == {"mail_status": "failed" if fails else "sent"}
    with SessionLocal() as db:
        assert db.get(models.PreassessQuickCheck, body["id"]).mail_status == response.json()["mail_status"]


@pytest.mark.parametrize("lang", ["ko", "en", "id"])
@pytest.mark.parametrize("recommendation,tone", [("ready", "green"), ("supplement", "orange"), (None, "neutral")])
def test_quick_mail_design_and_all_input_escaping(monkeypatch, lang, recommendation, tone):
    from app import preassess_mail as mail
    from test_preassess_mail import MailHTML

    unsafe = '<script>alert("value")</script>&'
    result = qc.analyze("소금")
    result["recommendation_key"] = "preassessment_" + recommendation if recommendation else None
    result["rows"][0].update(input_name=unsafe, preassessment_verdict=recommendation,
                              basis=[{"key": "qc_basis_risk", "name": unsafe}])
    record = models.PreassessQuickCheck(id="1234abcd" + "0" * 24, created_at=datetime(2026, 12, 23, 16, 2),
        company=unsafe, email=unsafe, phone=unsafe, product=unsafe, category="other", category_other=unsafe,
        ingredients_raw=unsafe, result=result, lang=lang)
    monkeypatch.setenv("GLHAC_PE_ORG_NAME", unsafe)
    monkeypatch.setenv("GLHAC_PE_TZ", "Asia/Seoul")
    tr = pe._dictionary()[lang]
    title, plain, markup = qc.render_mail(record, tr)
    assert title == tr["qc_result_title"]
    assert unsafe in plain and unsafe not in markup
    assert markup.count(escape(unsafe)) >= 10
    assert '2026-12-24 01:02 (UTC+9)' in plain and '2026-12-24 01:02 (UTC+9)' in markup
    assert "QC-20261224-1234ABCD" in plain and "QC-20261224-1234ABCD" in markup
    assert "max-width:640px" in markup and "<!--[if mso]>" in markup and "#153b5b" in markup
    bg, fg = mail._PALETTES[tone]
    assert f"padding:16px;background-color:{bg};color:{fg};" in markup
    verdict = tr["qc_mail_verdict_" + recommendation] if recommendation else "—"
    assert mail._badge(verdict, tone) in markup
    table = re.search(r"<thead>(.*?)</thead><tbody>(.*?)</tbody>", markup)
    assert len(re.findall(r"<th ", table[1])) == 5
    assert len(re.findall(r"<td ", table[2])) == 5
    for key in ("qc_input_name", "qc_judgment", "material_evidence_tier", "intake_mail_required", "qc_basis",
                "qc_request_summary", "qc_disclaimer", "qc_mail_automated", "preassessment_evidence_hint"):
        assert escape(tr[key]) in markup and tr[key] in plain
    parsed = MailHTML(markup)
    assert parsed.tags[0] == ("html", {"lang": lang})
    assert not {"script", "style", "link", "img", "iframe", "form"}.intersection(t for t, _ in parsed.tags)
    assert all(not k.lower().startswith("on") for _, attrs in parsed.tags for k in attrs)
    monkeypatch.setenv("GLHAC_PE_ORG_NAME", " ")
    assert "Halal Pre-Assessment" in qc.render_mail(record, tr)[2]


@pytest.mark.parametrize("lang", ["ko", "en", "id"])
@pytest.mark.parametrize("pdf_fails", [False, True])
def test_quick_mail_full_pdf_bounded_html_and_failure_fallback(client, monkeypatch, caplog, lang, pdf_fails):
    from app import preassess_reviewer_mail as reports

    monkeypatch.setenv("GLHAC_PE_TZ", "Asia/Seoul")
    names = [f"Ingredient-{i:03d}" for i in range(100)]
    raw = "\n".join(names) + "\n" + "원문 확인 " * 200 + "RAW-END"
    result = qc.analyze("소금")
    result["rows"] = [{**result["rows"][0], "input_name": name} for name in names]
    result["counts"].update(total=100, none=100)
    request_id = "1234abcd" + hashlib.sha256(f"{lang}-{pdf_fails}".encode()).hexdigest()[:24]
    with SessionLocal() as db:
        db.add(models.PreassessQuickCheck(id=request_id, created_at=datetime(2026, 12, 23, 16, 2),
            company='Company <script>&', email="private@example.com", phone="010-1234-5678", product="Product",
            category="food", category_other="", ingredients_raw=raw, result=result, lang=lang,
            client_ip_hash="test", mail_status="queued"))
        db.commit()
    active_sessions, rendered, sent = [], [], []

    @contextmanager
    def session_factory():
        with SessionLocal() as db:
            active_sessions.append(db)
            try:
                yield db
            finally:
                active_sessions.pop()

    render_pdf = reports.render_pdf
    def pdf(markup, **kwargs):
        assert not active_sessions
        assert kwargs == {"title": pe._dictionary()[lang]["qc_result_title"],
            "document_no": "QC-20261224-1234ABCD", "digest": hashlib.sha256(markup.encode()).hexdigest(), "draft": False}
        assert all(name in markup for name in names) and "RAW-END" in markup
        rendered.append((markup, kwargs))
        if pdf_fails:
            raise RuntimeError("private@example.com 010-1234-5678")
        return render_pdf(markup, **kwargs)

    def send(*args, **kwargs):
        assert not active_sessions
        with SessionLocal() as db:
            assert db.get(models.PreassessQuickCheck, request_id).mail_status == "sending"
        sent.append((args, kwargs))

    monkeypatch.setattr(reports, "render_pdf", pdf)
    monkeypatch.setattr(qc.mail_delivery, "send", send)
    qc.deliver(request_id, session_factory, pe._dictionary())
    assert len(rendered) == len(sent) == 1
    args, kwargs = sent[0]
    assert args[0] == "private@example.com"
    assert kwargs["subject_prefix"] == ""
    plain, markup = args[2:4]
    assert raw in plain and all(name in plain for name in names)
    table = re.search(r"<thead>(.*?)</thead><tbody>(.*?)</tbody>", markup)
    limit = 100 if pdf_fails else 30
    assert len(re.findall(r"<th ", table[1])) == 5
    assert table[2].count("<tr>") == limit and table[2].count("<td ") == 5 * limit
    for index, name in enumerate(names):
        assert (name in table[2]) == (index < limit)
    tr = pe._dictionary()[lang]
    if pdf_fails:
        assert kwargs["attachments"] == []
        assert "width:20%;" in markup and "width:83pt;" in rendered[0][0]
        assert escape(raw).replace("\n", "<br>") in markup and "PDF" not in markup
        assert tr["qc_mail_full_pdf"] not in markup
        records = [r for r in caplog.records if r.name == qc.__name__]
        assert [r.getMessage() for r in records] == ["QUICK_CHECK_PDF_FAILED id=" + request_id]
        assert all(r.exc_info is None for r in records)
        assert "private@example.com" not in caplog.text and "010-1234-5678" not in caplog.text
    else:
        assert len(markup.encode()) < 102 * 1024
        assert escape(tr["intake_mail_more"].format(count=70)) in markup
        assert escape(tr["qc_mail_full_pdf"]) in markup and "RAW-END" not in markup
        assert escape(raw[:qc.MAIL_INGREDIENT_LIMIT] + "…").replace("\n", "<br>") in markup
        assert len(kwargs["attachments"]) == 1
        attachment = kwargs["attachments"][0]
        assert attachment == {"filename": "QC-20261224-1234ABCD.pdf", "content_type": "application/pdf",
                              "data": attachment["data"]}
        with fitz.open(stream=attachment["data"], filetype="pdf") as document:
            pdf_text = "".join("".join(page.get_text(clip=fitz.Rect(0, 0, page.rect.width, page.rect.height - 36))
                                      for page in document).split())
            assert all(name in pdf_text for name in names)
            assert "".join(raw.split()) in pdf_text
            assert "DRAFT" not in pdf_text
            assert document.metadata["keywords"] == "sha256:" + rendered[0][1]["digest"]
        # Same content yields the same document bytes and identity.
        assert attachment["data"] == render_pdf(rendered[0][0], **rendered[0][1])
    with SessionLocal() as db:
        assert db.get(models.PreassessQuickCheck, request_id).mail_status == "sent"
    qc.deliver(request_id, session_factory, pe._dictionary())
    assert len(rendered) == len(sent) == 1


def test_mail_is_enqueued_not_sent_in_request_handler(client, monkeypatch):
    tasks = []
    monkeypatch.setattr(pe.mail_delivery, "settings", lambda: ("smtp.invalid", "sender@example.com"))
    monkeypatch.setattr(pe.BackgroundTasks, "add_task", lambda self, fn, *args, **kw: tasks.append((fn, args)))
    monkeypatch.setattr(pe.mail_delivery, "send", lambda *a, **k: pytest.fail("synchronous mail"))
    body = client.post("/pe/quick-check", json=payload()).json()
    assert body["mail_status"] == "queued" and tasks[0][0] == qc.deliver
    assert tasks[0][1][0] == body["id"]


def test_public_endpoints_still_require_preassess_edition(client, monkeypatch):
    monkeypatch.delenv("GLHAC_EDITION")
    assert client.post("/pe/quick-check", json=payload()).status_code == 404
    assert client.get("/pe/quick-checks").status_code == 404
    assert client.get("/pe/quick-check/unknown/mail-status").status_code == 404


@pytest.mark.parametrize("expiry", ["2000-01-01", None, "unreadable"])
def test_supplier_certificate_expiry_does_not_block_evidence_or_request_renewal(expiry):
    number = "HC-12345678"
    fields = {"cert_no": number, "issuer": "KMF", "expiry_date": expiry, "material_names": ["Gelatin"],
              "_missing_fields": ["expiry_date"],
              "_verify": {"verdict": "warn", "doc_type_ok": True, "source": "llm",
                          "field_issues": [{"field": "expiry_date", "issue": "expired or unreadable"}]}}
    source = "HALAL CERTIFICATE\nCertificate No: " + number + "\nKMF\nProduct name: Gelatin"
    view = {"doc_type": "halal_certificate", "fields": fields, "text": source, "review_status": "approved"}
    assert cert_verify.certificate_evidence_issues(view, date(2026, 12, 15)) == []
    assert cert_verify.verify(number, [view])["verdict"] == "VERIFIED"
    with SessionLocal() as db:
        org = models.Org(org_id=models.uid(), name="Certificate policy test"); db.add(org); db.flush()
        case = models.CaseApplication(org_id=org.org_id, company_name="Certificate policy test")
        db.add(case); db.flush()
        material = models.Material(case_id=case.case_id, name="Gelatin", source="animal", source_known=True)
        db.add(material); db.flush()
        doc = models.DocumentAsset(case_id=case.case_id, material_id=material.material_id,
            filename="supplier.pdf", doc_type="halal_certificate", fields=fields, text_full=source,
            confidence=.99, content_b64="cGRm", review_status="approved")
        db.add(doc); db.flush()
        m.sm.record_event(db, case, case.status, case.status, "documents.review", "auditor", None,
                          {"document_id": doc.document_id, "review_status": "approved",
                           "material_scope": [m.sm.material_identity(material)]})
        db.commit()
        assert m.sm.approved_material_evidence(db, material)
        assert not m._problem_document_reasons(doc)
        assert not any(a["code"] == "certificate_renewal" for a in pe._intake_check(db, case, "ko")["actions"])
        doc.fields = {**fields, "_cert_not_valid": True}; db.commit()
        assert not m.sm.approved_material_evidence(db, material)
        assert any(a["code"] == "certificate_renewal" and a["reason"] == "invalid_status"
                   for a in pe._intake_check(db, case, "ko")["actions"])


def test_non_supplier_expiry_stays_an_issue():
    assert "expired" in cert_verify.certificate_evidence_issues({"doc_type": "quality_cert",
        "fields": {"expiry_date": "2000-01-01"}})


def test_expiry_only_warning_never_erases_other_verification_issues():
    fields = {"cert_no": "HC-12345678", "_verify": {"verdict": "warn", "doc_type_ok": True,
        "field_issues": [{"field": "expiry_date", "issue": "unreadable"}],
        "advisory": [{"field": "issuer", "issue": "unknown issuer"}]}}
    doc = {"doc_type": "halal_certificate", "fields": fields, "text": "Certificate No: HC-12345678"}
    assert "verification" in cert_verify.certificate_evidence_issues(doc)
    assert fields["_verify"]["field_issues"][0]["field"] == "expiry_date"  # Read-only projection.
    fields["_verify"] = {"verdict": "warn", "source": "llm", "doc_type_ok": True,
                         "advisory": [{"field": "expiry_date", "issue": "expired"}]}
    assert cert_verify.certificate_evidence_issues(doc) == []


def test_saved_expiry_requests_are_not_current_actions_or_mail():
    from app import preassess_cases
    check = {"actions": [{"code": "certificate_renewal", "reason": "expired", "documents": [{"filename": "old.pdf"}]},
                         {"code": "certificate_renewal", "reason": "invalid_status", "documents": [{"filename": "void.pdf"}]}]}
    actions = preassess_cases.receipt_actions(check)
    assert len(actions) == 1 and actions[0]["reason"] == "invalid_status"
    draft = {"intake_checks": {"ko": check}}
    assert preassess_cases.draft_summary(draft)["applicant_action_count"] == 1
    assert all(row["filename"] != "old.pdf" for row in preassess_cases.priority_rows(draft))


@pytest.mark.parametrize("raw", [
    "복합조미료(정제수, 포크엑기스)", "소시지(염화나트륨, 베이컨)", "막걸리(정제수)",
    "복합원료(소듐벤조에이트, 알수없는원료xyz)", "간장(대두, 소맥)", "복합조미료(정제수; 포크엑기스)",
])
def test_gemini_compounds_never_inherit_one_childs_exemption(raw, monkeypatch):
    original = qc.preassess_materials.classify_row
    calls = []
    def classify(row):
        calls.append(row.copy())
        return original(row)
    monkeypatch.setattr(qc.preassess_materials, "classify_row", classify)
    row = qc.analyze(raw)["rows"][0]
    assert row["tier"] in ("source_documents", "certificate")
    assert calls[0]["name"] == raw
    assert all(call["original_names"] == [] for call in calls)
    if row["children"]:
        assert [sub["input_name"] for sub in row["sub_results"]] == row["children"]
        assert all(sub["basis"] and sub["document_key"] for sub in row["sub_results"])


@pytest.mark.parametrize("raw,child", [
    ("소스(알코올)", "알코올"), ("향료(알콜)", "알콜"), ("가공식품(알코올 2%)", "알코올 2%"),
])
def test_unspaced_parenthesized_alcohol_requires_certificate(raw, child):
    row = qc.analyze(raw)["rows"][0]
    assert row["children"] == [child]
    assert row["tier"] == "certificate"
    assert [(sub["input_name"], sub["tier"]) for sub in row["sub_results"]] == [(child, "certificate")]


@pytest.mark.parametrize("raw,sauce_name", [
    ("혼합물(소스(정제수, 젤라틴), 소금)", "소스(정제수, 젤라틴)"),
    ("혼합물(소스(정제수; 젤라틴); 소금)", "소스(정제수; 젤라틴)"),
])
def test_nested_child_risk_propagates_without_flattening_names(raw, sauce_name):
    row = qc.analyze(raw)["rows"][0]
    assert row["tier"] == "certificate"
    sauce = row["sub_results"][0]
    assert sauce["input_name"] == sauce_name and sauce["tier"] == "certificate"
    assert [sub["input_name"] for sub in sauce["sub_results"]] == ["정제수", "젤라틴"]
    assert sauce["sub_results"][1]["tier"] == "certificate"


@pytest.mark.parametrize("raw,name,children", [
    ("소스(알코올)", "소스", ["알코올"]),
    ("향료(알콜)", "향료", ["알콜"]),
    ("가공식품(알코올 2%)", "가공식품", ["알코올 2%"]),
    ("향미증진제(L-글루타민산나트륨)", "향미증진제", ["L-글루타민산나트륨"]),
    ("복합조미료(정제수; 포크엑기스)", "복합조미료", ["정제수", "포크엑기스"]),
    ("1,3-Butylene Glycol", "1,3-Butylene Glycol", []),
    ("1,3-Butanediol", "1,3-Butanediol", []),
    ("1,2-헥산다이올", "1,2-헥산다이올", []),
    ("Poly(ethylene terephthalate)", "Poly", ["ethylene terephthalate"]),
    ("L-(+)-주석산", "L--주석산", ["+"]),
    ("혼합제제(L-(+)-주석산, 정제수)", "혼합제제", ["L-(+)-주석산", "정제수"]),
    ("식물성유지(팜유(말레이시아산) 100%)", "식물성유지", ["팜유(말레이시아산) 100%"]),
    ("(소금)", "소금", []),
    ("((소금))", "소금", []),
    ("혼합물(1,3-Butylene Glycol, 소금)", "혼합물", ["1,3-Butylene Glycol", "소금"]),
    ("혼합물 (소스(대두, 젤라틴); 정제염)", "혼합물", ["소스(대두, 젤라틴)", "정제염"]),
    ("혼합물(1,3-Butylene Glycol; 소스(알코올, 정제수))", "혼합물", ["1,3-Butylene Glycol", "소스(알코올, 정제수)"]),
])
def test_gemini_split_examples_and_complete_name_classification(raw, name, children):
    parsed = qc.split_ingredients(raw)
    assert parsed == [{"input_name": raw, "name": name, "original_names": [], "children": children}]
    result = qc.analyze(raw)
    assert result["counts"]["total"] == 1
    direct = qc._classify_name(raw)
    if direct["tier"] == "none":
        assert result["rows"][0]["tier"] == "none"
        assert result["rows"][0]["sub_results"] == []


@pytest.mark.parametrize("raw", [
    "301 화학명(별칭, 표기)", "Poly(ethylene terephthalate)", "L-(+)-주석산",
])
def test_whole_name_exemption_is_checked_before_components(monkeypatch, raw):
    calls = []
    def classify(row):
        calls.append(row)
        assert row["name"] == raw and row["original_names"] == []
        return "low_risk", ["low_risk_identity"], "none"
    monkeypatch.setattr(qc.preassess_materials, "classify_row", classify)
    row = qc.analyze(raw)["rows"][0]
    assert row["tier"] == "none" and row["sub_results"] == []
    assert len(calls) == 1


@pytest.mark.parametrize("raw", ["Poly(ethylene terephthalate)", "L-(+)-주석산", "1,3-Butylene Glycol"])
def test_known_chemical_tiers_match_complete_names(raw):
    assert qc.analyze(raw)["rows"][0]["tier"] == qc._classify_name(raw)["tier"]


@pytest.mark.parametrize("tiers,expected", [
    (("certificate", "none", "none"), "certificate"),
    (("source_documents", "certificate", "none"), "certificate"),
    (("source_documents", "none", "certificate"), "certificate"),
    (("source_documents", "none", "none"), "source_documents"),
])
def test_strictest_whole_outer_or_child_tier_is_retained(monkeypatch, tiers, expected):
    by_name = dict(zip(["복합원료(성분)", "복합원료", "성분"], tiers))
    def classify(row):
        tier = by_name[row["name"]]
        return "low_risk" if tier == "none" else "needs_confirmation", [], tier
    monkeypatch.setattr(qc.preassess_materials, "classify_row", classify)
    assert qc.analyze("복합원료(성분)")["rows"][0]["tier"] == expected


def test_frontend_and_server_share_split_results_and_errors():
    inputs = ["복합조미료(정제수, 포크엑기스)", "소시지(염화나트륨, 베이컨)", "막걸리(정제수)",
        "소스(알코올)", "향료(알콜)", "가공식품(알코올 2%)", "향미증진제(L-글루타민산나트륨)",
        "복합조미료(정제수; 포크엑기스)", "혼합물(1,3-Butylene Glycol; 소스(알코올, 정제수))", "L-(+)-주석산",
        "복합원료(소듐벤조에이트, 알수없는원료xyz)", "간장(대두, 소맥), 간장(대두,소맥)",
        "1,3-Butylene Glycol, 1,3-Butanediol; 1,2-헥산다이올", "Poly(ethylene terephthalate)",
        "혼합제제(L-(+)-주석산, 정제수)", "식물성유지(팜유(말레이시아산) 100%)", "(소금)",
        "((소금))", "정제수（물,소금）", "혼합물 (소스(대두, 젤라틴); 정제염)", "혼합물(1,3-BG, 소금)",
        "Chloride (Cl）\n铁（Fe)", "blend（sauce(water, salt）); blend(sauce（water,salt))",
        "소금, 소금", "소금, (소금)", "소금)대두(", "간장(대두]", "간장(대두", "()", " , ; \n",
        "소금" + " " * 299, ",".join(f"item-{i}" for i in range(201)), "😀" * 300]
    script = """
const fs = require('node:fs'), vm = require('node:vm');
const source = fs.readFileSync('app/static/preassess/app.js', 'utf8');
const parse = vm.runInNewContext(source.slice(source.indexOf('  function quickParts('),
  source.indexOf('  function quickMailText(')) + '; quickParts');
process.stdout.write(JSON.stringify(JSON.parse(fs.readFileSync(0, 'utf8')).map(parse)));
"""
    frontend = json.loads(subprocess.run(["node", "-e", script], input=json.dumps(inputs),
        text=True, capture_output=True, check=True, cwd=Path(__file__).resolve().parents[1]).stdout)
    for raw, js in zip(inputs, frontend):
        try:
            rows = qc.split_ingredients(raw)
        except ValueError as exc:
            assert js["error"] == str(exc), raw
        else:
            assert js["error"] == "" and js["rows"] == rows, raw
            assert js["parts"] == [row["input_name"] for row in rows]


def test_parenthesized_name_is_accepted_by_endpoint(client):
    response = client.post("/pe/quick-check", json=payload(ingredients="(소금)"))
    assert response.status_code == 200
    assert response.json()["result"]["rows"][0]["name"] == "소금"


def test_rotating_bearer_tokens_cannot_bypass_public_ip_budget(client, monkeypatch):
    monkeypatch.setenv("GLHAC_RATE_LIMIT_PER_MIN", "2")
    monkeypatch.setenv("GLHAC_PUBLIC_RATE_LIMIT_PER_MIN", "2")
    for index in range(3):
        token = m.auth.make_token(models.User(user_id=f"qc-{index}", username="test", role="applicant", org_id="test"))
        response = client.post("/pe/quick-check", json=payload(email=f"user{index}@example.com"),
            headers={"Authorization": "Bearer " + token, "X-Forwarded-For": f"203.0.113.{index + 1}"})
        assert response.status_code == (200 if index < 2 else 429)
    assert response.json()["code"] == "RATE_LIMITED"
    assert len(m._RL_WRITE_HITS) == 1 and next(iter(m._RL_WRITE_HITS)).startswith("public:ip:")


def test_ip_limit_trusts_nginx_appended_last_address(client):
    for index in range(11):
        response = client.post("/pe/quick-check", json=payload(email=f"user{index}@example.com"),
            headers={"X-Forwarded-For": f"198.51.100.{index}, 203.0.113.92"})
        assert response.status_code == (200 if index < 10 else 429)
    assert response.json()["detail"]["code"] == "EMAIL_RATE_LIMIT"


@pytest.mark.parametrize("domain", ["example.com", "gmail.com"])
def test_email_rate_budget_covers_case_plus_tags_and_gmail_dots(client, domain):
    addresses = (["Victim+1", "victim+2", "VICTIM", "victim+3", "victim", "Victim+4"] if domain == "example.com"
                 else ["Vic.tim+1", "v.ictim+2", "VICTIM", "vic.t.i.m+3", "victim", "V.i.c.t.i.m+4"])
    for index, local in enumerate(addresses):
        alias_domain = "GOOGLEMAIL.COM" if domain == "gmail.com" and index % 2 else domain.upper()
        response = client.post("/pe/quick-check", json=payload(email=f"{local}@{alias_domain}"),
            headers={"X-Forwarded-For": f"203.0.113.{index}"})
        assert response.status_code == (200 if index < 5 else 429)
    assert response.json()["detail"]["code"] == "EMAIL_RATE_LIMIT"
    assert qc.normalized_mail_recipient("First.Last+tag@Example.com") == "first.last@example.com"


@pytest.mark.parametrize("limited_by,maximum", [("domain", 20), ("global", 60)])
def test_mail_caps_keep_analysis_and_persist_rate_limited_status(client, monkeypatch, limited_by, maximum):
    now, sent = [10000.0], []
    monkeypatch.setattr(mail_features.time, "time", lambda: now[0])
    monkeypatch.setattr(pe.mail_delivery, "settings", lambda: ("smtp.invalid", "sender@example.com"))
    monkeypatch.setattr(pe.mail_delivery, "send", lambda *a, **kw: sent.append(a))
    def request(index):
        domain = ("gmail.com" if index % 2 else "GOOGLEMAIL.COM") if limited_by == "domain" else f"domain{index // 20}.example"
        return client.post("/pe/quick-check", json=payload(email=f"user{index}@{domain}", ingredients="소금"),
                           headers={"X-Forwarded-For": f"203.0.113.{index + 1}"})
    for index in range(maximum):
        response = request(index)
        assert response.status_code == 200 and response.json()["mail_status"] == "queued"
    assert len(sent) == maximum
    response = request(maximum)
    assert response.status_code == 200
    body = response.json()
    assert body["mail_status"] == "rate_limited" and body["result"]["counts"]["total"] == 1
    assert len(sent) == maximum
    with SessionLocal() as db:
        assert db.get(models.PreassessQuickCheck, body["id"]).mail_status == "rate_limited"
    status = client.get(f"/pe/quick-check/{body['id']}/mail-status", headers={"X-Quick-Check-Token": body["mail_token"]})
    assert status.json() == {"mail_status": "rate_limited"}
    now[0] += 3601
    assert request(maximum + 1).json()["mail_status"] == "queued"
    assert len(sent) == maximum + 1


@pytest.mark.parametrize("changes", [
    {"company": "x" + " " * 200}, {"product": "x" + " " * 200},
    {"category_other": "x" + " " * 200}, {"email": "a@example.com" + " " * 242},
    {"phone": "010-1234-5678" + " " * 8}, {"ingredients": "소금" + " " * 19999},
    {"ingredients": "소금" + " " * 299}, {"ingredients": "물," + " " * 300 + "소금"},
    {"unrecognized": "extra"},
])
def test_raw_padding_and_extra_fields_are_rejected_before_normalization(client, changes):
    response = client.post("/pe/quick-check", json=payload(**changes))
    assert response.status_code == 422
    assert response.json()["detail"]["code"] == "VALIDATION_ERROR"
    assert not mail_features._hits


@pytest.mark.parametrize("oversized", [
    {"company": "x" + " " * 65536}, {"extra": "x" * 65536}, {"extra": "한" * 22000},
])
def test_large_json_is_rejected_by_byte_count_before_validation(client, oversized):
    raw = json.dumps(payload(**oversized), ensure_ascii=False).encode()
    response = client.post("/pe/quick-check", content=raw, headers={"Content-Type": "application/json"})
    assert len(raw) > 65536 and response.status_code == 413
    assert response.json()["detail"] == {"code": "REQUEST_TOO_LARGE", "max_bytes": 65536}
    assert not mail_features._hits


def test_exact_64k_body_is_accepted(client):
    raw = json.dumps(payload()).encode()
    response = client.post("/pe/quick-check", content=raw + b" " * (65536 - len(raw)),
                           headers={"Content-Type": "application/json"})
    assert response.status_code == 200


@pytest.mark.parametrize("headers,expected_reads", [
    ([(b"content-length", b"65537")], 0), ([], 2),
    ([(b"content-length", b"1")], 2), ([(b"content-length", b"invalid")], 2),
])
def test_streaming_body_limit_rejects_before_downstream_parses(headers, expected_reads):
    seen, messages = {"reads": 0, "downstream": 0}, []
    chunks = [b" " * 32768, b" " * 32769, b"must not be read"]
    async def receive():
        seen["reads"] += 1
        return {"type": "http.request", "body": chunks.pop(0), "more_body": True}
    async def downstream(scope, receive, send):
        seen["downstream"] += 1
        pytest.fail("Oversized bytes reached JSON parsing")
    async def send(message):
        messages.append(message)
    async def run():
        await m._PublicBodyLimitMiddleware(downstream)({"type": "http", "method": "POST",
            "path": "/pe/quick-check", "headers": headers}, receive, send)
    anyio.run(run)
    assert seen == {"reads": expected_reads, "downstream": 0}
    assert messages[0]["status"] == 413
    assert json.loads(messages[1]["body"])["detail"]["code"] == "REQUEST_TOO_LARGE"


_HALAL_WRAPPED = (
    "We hereby confirm that the supplied botanical product contains no\n"
    "animal products and/or ethyl alcohol ( *residual extraction solvent or natural). The source\n"
    "of the botanical material is plant based.")


@pytest.fixture
def seeded_document_restrictions():
    # Explicitly prove that this regression is not passing against an empty cache.
    from app import screening
    with SessionLocal() as db:
        assert db.query(models.IngredientOntology).count() > 0
        screening.load_ontology(db)
    assert qc._document_restricted("pork")
    assert qc._document_restricted("ethanol")


@pytest.mark.parametrize("line", [
    "contains pork gelatin", "porcine gelatin and lard", "Lard", "돼지 젤라틴이 함유되어 있습니다",
    "돈지 사용", "Contains ethyl alcohol 5%", "extracted with ethanol", "에탄올로 추출한 원료입니다",
    "주정 함유", "Mengandung babi", "mengandung alkohol", "wine extract", "may contain pork",
    "Pork (gelatin",
])
def test_document_pork_alcohol_lines_survive(seeded_document_restrictions, line):
    assert qc._document_risk_lines(line) == line
    text = "Ingredients: Water\nStorage: cool\n" + line
    assert qc.ingredient_section(text) == (text, "full_risk_outside")


@pytest.mark.parametrize("line", [
    "NOT been tested on animals", "we do not use Animal-derived raw materials", "fermentation process",
    "by fermentation technology", "Glycerin", "contains no pork", "알코올 무첨가", "Cetyl Alcohol",
    "Beef gelatin", "solvent", "colour", "Glycerin (", "판독 오류(", "x" * 301,
])
def test_document_other_lines_do_not_survive(seeded_document_restrictions, line):
    assert qc._document_risk_lines(line) == ""
    assert qc.ingredient_section("Ingredients: Water\nStorage: cool\n" + line) == ("Water", "section")


def test_broken_line_is_judged_as_a_whole_and_shown_uncut(seeded_document_restrictions):
    for line in ("P. O. R. K. gelatin (broken, ethanol", "P. O. R. K. (broken",
                 "An extraction statement " + "x" * 301 + " with ethanol ("):
        assert qc._document_risk_lines(line) == line


@pytest.mark.parametrize("text", [
    "We confirm that the product contains ethanol. We cannot guarantee\nfree from pork in the finished product.",
    "We hereby confirm that we cannot guarantee\nfree from pork. The product also contains ethanol.",
    "Ethanol is present. However, we are not\nfree from pork in the finished product.",
])
def test_wrapped_negation_next_to_another_restriction_stays_complete(seeded_document_restrictions, text):
    assert qc.document_ingredients("HALAL DECLARATION\n" + text)["risk_text"] == text.replace("\n", " ")


@pytest.mark.parametrize("document,expected", [
    ("HALAL DECLARATION\n" + _HALAL_WRAPPED, " ".join(_HALAL_WRAPPED.splitlines())),
    ("ANIMAL TESTING STATEMENT\nThe product has NOT been tested on animals.\n"
     "We do not use Animal-derived raw materials.", ""),
    ("MANUFACTURING STATEMENT\nThe material is produced by fermentation technology.\n"
     "A controlled fermentation process is used.", ""),
    ("CERTIFICATE OF ANALYSIS\nAppearance: clear\nColour: colourless\n"
     "Solvent: water\nPurity: 99%", ""),
    ("PRODUCT SPECIFICATION\nGlycerin\nCetyl Alcohol\nBeef gelatin", ""),
    ("SUPPLIER DECLARATION\nThe product contains no pork.\n알코올 무첨가", ""),
])
def test_six_synthetic_documents_only_show_halal_sentence(seeded_document_restrictions, document, expected):
    result = qc.document_ingredients(document)
    assert result["ingredients_text"] == ""
    assert result["risk_text"] == expected
    assert len(result["risk_text"].splitlines()) == bool(expected)


def test_document_marked_ingredients_are_sentence_boundaries(seeded_document_restrictions):
    text = "[전성분표]\n[원재료목록]\nWater\n[원문 시트]\n" + _HALAL_WRAPPED
    result = qc.document_ingredients(text)
    assert result["ingredients_text"] == "Water"
    assert result["mode"] == "section"
    assert result["risk_text"] == _HALAL_WRAPPED.splitlines()[1]


def test_office_risk_chip_preserves_positive_source_line(seeded_document_restrictions):
    line = "pork gelatin or ethyl alcohol in the finished product."
    text = "[전성분표]\n[원재료목록]\nWater\n[원문 시트]\nWe hereby confirm this product contains no\n" + line
    result = qc.document_ingredients(text)
    assert result == {"ingredients_text": "Water", "risk_text": line, "mode": "section", "truncated": False}
    assert qc.analyze(result["ingredients_text"] + "\n" + result["risk_text"])["recommendation"] == "supplement"


@pytest.mark.parametrize("prefix,line,suffix", [
    ("HALAL QUALITY ASSURANCE STATEMENT", "This product contains pork gelatin.", ""),
    ("Sodium Lauryl Ether Sulfate\nButylene Glycol Cosmetic Grade", "This product contains ethyl alcohol.", ""),
    ("We supply a botanical product", "This product contains ethyl alcohol.", "For cosmetic use only."),
    ("HALAL QUALITY ASSURANCE STATEMENT", "this product contains pork gelatin.", ""),
    ("Product Quality Certificate", "this product contains pork gelatin.", ""),
    ("이 제품은 식물성 원료를 사용합니다", "이 제품에는 돼지 젤라틴이 포함됩니다.", "별도 서류를 확인하세요."),
])
def test_document_sentence_boundaries_do_not_absorb_neighbors(seeded_document_restrictions, prefix, line, suffix):
    assert qc._document_risk_lines("\n".join((prefix, line, suffix))) == line


@pytest.mark.parametrize("failure", [intake.ArchiveError, intake.IntakeFileTimeout,
    intake.IntakeTotalTimeout, intake.CancelledError, TimeoutError])
@pytest.mark.parametrize("stage", ["check", "analyze", "fallback"])
def test_document_restriction_checks_propagate_work_abort(monkeypatch, failure, stage):
    def fail(*args, **kwargs):
        raise failure()
    if stage == "check":
        monkeypatch.setattr(intake, "_check_archive_work", fail)
    elif stage == "analyze":
        monkeypatch.setattr(qc, "analyze", fail)
    else:
        monkeypatch.setattr(qc.material_tiers, "preassessment_restrictions", fail)
    with pytest.raises(failure):
        qc._document_risk_lines("Pork (gelatin")
    with pytest.raises(failure):
        qc.ingredient_section("Ingredients: Water\nStorage: Pork (gelatin")


@pytest.mark.parametrize("line,expression", [
    ("We use ethanol as an extraction solvent for the botanical extract during manufacturing and after "
     "vacuum drying the residual solvent level is carefully monitored in each production batch and we "
     "are not free from alcohol in all finished lots supplied for cosmetic and food manufacturing "
     "applications worldwide.", "not free from alcohol"),
    ("The sauce contains wine" + " with natural plant seasoning" * 5 +
     " and traditional fermented ang ciu used in small quantities during cooking of the base sauce "
     "for culinary applications and seasoning blends.", "ang ciu"),
    ("1) pork, " + "aaaa " * 79 + "not free from pork", "not free from pork"),
])
@pytest.mark.parametrize("mode", ["full_no_label", "ai_labeled"])
def test_review_same_uid_fragments_stay_in_one_original_excerpt(
        seeded_document_restrictions, line, expression, mode):
    text = "Water\n" + line if mode == "ai_labeled" else line
    result = qc.document_ingredients(text, labeler=(lambda _: {1: "ingredient"}) if mode == "ai_labeled" else None)
    assert result["mode"] == mode
    assert result["risk_text"] == line
    assert any(expression in item for item in result["risk_text"].splitlines())


@pytest.mark.parametrize("padding", range(150, 261))
@pytest.mark.parametrize("expression", ["not free from pork", "ang ciu", "pork gelatin"])
@pytest.mark.parametrize("mode", ["full_no_label", "ai_labeled"])
def test_every_fragment_boundary_keeps_expression_in_one_display_item(
        seeded_document_restrictions, padding, expression, mode):
    # Include an earlier hit of the same UID and move every subsequent cut by one character.
    filler = ("aaaa " * 52)[:padding - 1] + " "
    line = "1) pork, wine, " + filler + expression + " " + "bbbb " * 70
    text = "Water\n" + line if mode == "ai_labeled" else line
    result = qc.document_ingredients(text, labeler=(lambda _: {1: "ingredient"}) if mode == "ai_labeled" else None)
    assert result["mode"] == mode
    items = result["risk_text"].splitlines()
    assert any(expression in item for item in items), (padding, expression, items)
    assert all(item in line for item in items)


@pytest.mark.parametrize("body", [
    "We hereby confirm that the supplied product is not\nfree from pork in the finished product.",
    "We hereby confirm that we cannot guarantee\nfree from pork in the finished product.",
    "This product uses traditional rice wine ang\nciu in manufacturing.",
    "not\nfree from pork", "cannot guarantee\nfree from pork", "ang\nciu",
])
@pytest.mark.parametrize("mode", ["full_no_label", "section", "ai_labeled"])
def test_review_wrapped_expressions_are_one_item(seeded_document_restrictions, body, mode):
    prefix = {"full_no_label": "HALAL DECLARATION\n", "ai_labeled": "Water\nHALAL DECLARATION\n",
              "section": "[전성분표]\n[원재료목록]\nWater\n[원문 시트]\n"}[mode]
    result = qc.document_ingredients(prefix + body,
        labeler=(lambda _: {1: "ingredient"}) if mode == "ai_labeled" else None)
    # The review's rice-wine example already has a positive first line. Chips
    # keep that line; only display mode restores its prose continuation.
    expected = body.splitlines()[0] if mode == "section" and "rice wine" in body else body.replace("\n", " ")
    assert result == {"ingredients_text": "" if mode == "full_no_label" else "Water",
                      "risk_text": expected, "mode": mode, "truncated": False}


def test_review_office_long_rows_keep_only_risky_cells_before_cap(seeded_document_restrictions):
    text = ("[전성분표]\n[원재료목록]\nWater\n[원문 시트]\n" +
            "\n".join(f"행{i} | " + "공정설명 " * 65 + "| 에탄올" for i in range(60)) +
            "\n비고 | 돼지젤라틴")
    assert qc.document_ingredients(text) == {"ingredients_text": "Water", "mode": "section",
        "risk_text": "에탄올\n비고 | 돼지젤라틴", "truncated": False}


def test_review_office_broken_parenthesis_excludes_harmless_cell(seeded_document_restrictions):
    text = "[전성분표]\n[원재료목록]\nWater\n[원문 시트]\n공정메모(미완성 | 돼지젤라틴"
    assert qc.document_ingredients(text) == {"ingredients_text": "Water", "mode": "section",
        "risk_text": "돼지젤라틴", "truncated": False}


@pytest.mark.parametrize("mode", ["full_no_label", "section", "ai_labeled"])
def test_unique_risks_over_cap_report_truncation(seeded_document_restrictions, mode):
    prefix = {"full_no_label": "", "section": "[전성분표]\n[원재료목록]\nWater\n[원문 시트]\n",
              "ai_labeled": "Water\n"}[mode]
    body = "\n".join(f"{n}) ethanol " + "aaaa " * 44 + "aaaa" for n in range(100))
    result = qc.document_ingredients(prefix + body,
        labeler=(lambda _: {1: "ingredient"}) if mode == "ai_labeled" else None)
    assert result["mode"] == mode
    assert result["risk_text"] == body[:20000]
    assert result["truncated"] is True


@pytest.mark.parametrize("outside", ["ang\nciu", "not\nfree from pork", "cannot guarantee\nfree from pork"])
def test_ingredient_outside_checks_adjacent_lines(seeded_document_restrictions, outside):
    text = "Ingredients: Water\nStorage:\n" + outside
    assert qc.ingredient_section(text) == (text, "full_risk_outside")


@pytest.mark.parametrize("multiline", [True, False], ids=["multiline", "single-line"])
@pytest.mark.parametrize("budget", [0.1, 20.0], ids=["deadline", "completion"])
def test_large_parenthesis_documents_bound_work(seeded_document_restrictions, multiline, budget):
    import threading
    import time

    text = ("Ingredients: Water\nStorage:\n" + "\n".join(f"item{i} (val{i})" for i in range(10000))
            if multiline else " ".join(f"item{i}(val{i})" for i in range(10000)))
    started = time.monotonic()
    token = intake._ARCHIVE_CONTROL.set((threading.Event(), started + budget))
    aborted = False
    try:
        try:
            result = qc.document_ingredients(text)
            assert result["risk_text"] == ""
            assert result["ingredients_text"] == ("Water" if multiline else "")
        except intake.ArchiveError:
            aborted = True
    finally:
        intake._ARCHIVE_CONTROL.reset(token)
    elapsed = time.monotonic() - started
    print(f"\nparentheses-10000 {'multiline' if multiline else 'single-line'} "
          f"budget={budget:.1f}s elapsed={elapsed:.3f}s aborted={aborted} "
          f"deadline_lag={max(0, elapsed - budget):.3f}s")
    assert elapsed < budget + 1 if aborted else elapsed < 20
    if budget == 0.1:
        assert aborted


@pytest.mark.parametrize("text,chips,allowed", [
    ("\n".join(["item one"] * 50), False, 50),  # Abort while checking expressions split by line breaks.
    ("\n".join(["에탄올 (, 정제수, 카보머"] * 50), True, 50),  # Abort while selecting chip parts.
])
def test_every_judgment_stops_at_the_deadline(seeded_document_restrictions, monkeypatch, text, chips, allowed):
    calls = []
    def check():
        calls.append(1)
        if len(calls) > allowed:
            raise intake.IntakeTotalTimeout()
    judged, original = [], qc.analyze
    monkeypatch.setattr(qc, "analyze", lambda raw: judged.append(raw) or original(raw))
    monkeypatch.setattr(intake, "_check_archive_work", check)
    with pytest.raises(intake.IntakeTotalTimeout):
        qc._document_risk_lines(text, chips=chips)
    assert len(judged) == allowed
