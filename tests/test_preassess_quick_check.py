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
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import text

from app import cert_verify, intake, mail_features, main as m, models, preassess_quick_check as qc
from app.db import SessionLocal
from app.routers import preassess_edition as pe
from test_preassess_edition import actors


@pytest.fixture(autouse=True)
def isolated_quick_check(monkeypatch):
    monkeypatch.setenv("GLHAC_EDITION", "preassess")
    monkeypatch.setenv("GLHAC_RATE_LIMIT_PER_MIN", "0")
    monkeypatch.delenv("GLHAC_SMTP_HOST", raising=False)
    monkeypatch.setattr(mail_features, "_hits", {})
    monkeypatch.setattr(m, "_RL_WRITE_HITS", {})
    monkeypatch.setattr(m, "_PUBLIC_OCR_HITS", {})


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
    parsed = {"text": "제품명: 검사제품\n원재료명 및 함량：정제수, 돼지젤라틴, 에탄올\n영양정보: 100kcal", "calls": []}
    def parse(filename, raw):
        parsed["calls"].append((filename, raw))
        if parsed.get("error"):
            raise parsed["error"]
        return parsed["text"]
    monkeypatch.setattr(intake, "parse_file", parse)
    return parsed


def test_quick_extract_png_only_fills_ingredients_without_saving(client, extract_parser, monkeypatch):
    analyze, discarded = qc.analyze, []
    def check_outside(raw):
        discarded.append(raw)
        return analyze(raw)
    monkeypatch.setattr(qc, "analyze", check_outside)
    with SessionLocal() as db:
        count = db.query(models.PreassessQuickCheck).count()
    response = client.post("/pe/quick-check/extract", json=extract_payload())
    assert response.status_code == 200
    assert response.json() == {"ok": True, "text": "정제수, 돼지젤라틴, 에탄올", "mode": "section", "truncated": False}
    assert extract_parser["calls"] == [("upload.png", _PNG)]
    assert len(discarded) == 1 and "제품명" in discarded[0] and "영양정보" in discarded[0]
    assert not any(word in discarded[0] for word in ("돼지젤라틴", "에탄올"))
    with SessionLocal() as db:
        assert db.query(models.PreassessQuickCheck).count() == count


@pytest.mark.parametrize("filename", ["label.JPG", "label.JpEg", "label.PDF", "label.Docx", "label.XLSX"])
def test_quick_extract_supported_signatures(client, extract_parser, filename):
    ext = filename.rsplit(".", 1)[-1].lower()
    raw = image_bytes("JPEG") if ext in {"jpg", "jpeg"} else pdf_bytes() if ext == "pdf" else office_bytes(ext)
    response = client.post("/pe/quick-check/extract", json=extract_payload(filename, raw))
    assert response.status_code == 200 and response.json()["ok"] is True
    assert extract_parser["calls"] == [(f"upload.{ext}", raw)]


def test_quick_extract_without_heading_keeps_all_text(client, extract_parser):
    extract_parser["text"] = "정제수, 돼지, 에탄올\n영양성분: 별도 표시\n출처 확인 필요"
    response = client.post("/pe/quick-check/extract", json=extract_payload())
    assert response.status_code == 200
    assert response.json() == {"ok": True, "text": extract_parser["text"], "mode": "full_no_label", "truncated": False}


def test_quick_extract_bilingual_sections_keep_risks_and_stop_at_next_heading(client, extract_parser):
    extract_parser["text"] = ("제품명 검사제품 원재료명 및 함량: 정제수, 돼지, 에탄올 내용량: 100g\n"
                             "Ingredients：pork gelatin, ethanol\nStorage: cool\n"
                             "Komposisi: babi, etanol Nutrition: 10 kcal\nBahan: air\nManufactured: example")
    response = client.post("/pe/quick-check/extract", json=extract_payload())
    assert response.status_code == 200
    assert response.json() == {"ok": True, "text": "정제수, 돼지, 에탄올\npork gelatin, ethanol\nbabi, etanol\nair",
                               "mode": "section", "truncated": False}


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
    ("원재료: \n내용량: 100g", "full_no_label", ["내용량"]),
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
        assert word in result["text"]
    if mode.startswith("full_"):
        assert result["text"] == text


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
                                    "[원재료 확인대기]", "[제품/시트: 제품A]", "[시트/제품명: 제품A]",
                                    "[구조:제품×원재료매트릭스]"])
def test_ingredient_section_office_structure_keeps_everything(marker, monkeypatch):
    monkeypatch.setattr(qc, "analyze", lambda _: pytest.fail("Structured Office text must not be sectioned"))
    text = f"{marker}\n돼지젤라틴\n원재료명: 정제수\n제조사: A사"
    assert qc.ingredient_section(text) == (text, "full_no_label")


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


@pytest.mark.parametrize("row", [
    {"restrictions": [{"uid": "restricted"}], "basis": []},
    {"restrictions": [], "basis": [{"key": "qc_basis_risk"}]},
    {"restrictions": [], "basis": [], "sub_results": [{"basis": [{"key": "qc_basis_risk"}]}]},
])
def test_ingredient_section_uses_all_analyzer_rows_and_all_discarded_spans(monkeypatch, row):
    text = "앞부분\n원재료: 정제수\n내용량: 사이부분\nIngredients: water\nStorage: 뒷부분"
    checked = []
    def analyze(raw):
        checked.append(raw)
        return {"rows": [{"restrictions": [], "basis": []}, row]}
    monkeypatch.setattr(qc, "analyze", analyze)
    assert qc.ingredient_section(text) == (text, "full_risk_outside")
    assert len(checked) == 1 and all(word in checked[0] for word in ("앞부분", "사이부분", "뒷부분"))
    assert "정제수" not in checked[0] and "water" not in checked[0]


def test_ingredient_section_analyzer_failure_keeps_full_text(monkeypatch):
    def unavailable(_):
        raise ValueError("Cannot parse discarded text")
    monkeypatch.setattr(qc, "analyze", unavailable)
    text = "앞부분\n원재료: 정제수\n내용량: 100g"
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
    assert response.json() == {"ok": True, "text": text[:20000], "mode": "section", "truncated": True}
    assert len(response.json()["text"]) == 20000


def test_quick_extract_hourly_ip_budget(client, extract_parser):
    for index in range(31):
        response = client.post("/pe/quick-check/extract", json=extract_payload(),
            headers={"X-Forwarded-For": f"198.51.100.{index}, 203.0.113.92"})
        assert response.status_code == (200 if index < 30 else 429)
    assert response.json()["detail"] == {"code": "RATE_LIMITED"}
    assert len(extract_parser["calls"]) == 30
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
    def timeout(name, raw):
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
    monkeypatch.setattr(intake, "parse_file", lambda *a: "원재료: 정제수")
    assert client.post("/pe/quick-check/extract", json=extract_payload()).json()["ok"]


def test_quick_extract_preserves_parser_truncation(client, extract_parser):
    extract_parser["text"] = intake._ParsedText("원재료명: 정제수", {"_truncated": {"kind": "chars", "limit": 20000}})
    response = client.post("/pe/quick-check/extract", json=extract_payload())
    assert response.status_code == 200
    assert response.json() == {"ok": True, "text": "정제수", "mode": "section", "truncated": True}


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
    def parse(name, raw):
        assert timers[0].seconds == 60 and timers[0].started and timers[0].daemon
        if cancel:
            timers[0].callback()
        intake._check_intake_stopped()  # The same check used while waiting for OCR.
        return "원재료: 정제수"
    monkeypatch.setattr(pe.threading, "Timer", Timer)
    monkeypatch.setattr(intake, "parse_file", parse)
    response = client.post("/pe/quick-check/extract", json=extract_payload())
    assert response.status_code == 200
    assert response.json() == ({"ok": False, "code": "QC_TIMEOUT"} if cancel else {
        "ok": True, "text": "정제수", "mode": "section", "truncated": False})
    assert timers[0].cancelled
    assert pe._QC_EXTRACT_SEMAPHORE.acquire(blocking=False)
    pe._QC_EXTRACT_SEMAPHORE.release()


@pytest.mark.parametrize("stage", ["decode", "office", "pdf", "validate", "section"])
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
        if stage != "section":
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
    assert kwargs == {"subject_prefix": ""}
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
