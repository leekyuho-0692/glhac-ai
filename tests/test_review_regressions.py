"""Gemini review 1–10: synthetic reproductions and 1c99df6 main-mode controls."""
import asyncio
import io
import json
import subprocess
import types
from pathlib import Path

import docx
import openpyxl
import pytest
from sqlalchemy import event

from app import application_form, intake, main as m, models, preassess_materials as pm, screening
from app.routers import preassess_edition as pe


@pytest.fixture
def case(monkeypatch):
    monkeypatch.setenv("GLHAC_EDITION", "preassess")
    monkeypatch.setattr(intake.ai_local, "provider", lambda: "none")
    monkeypatch.setattr(intake.ai_local, "llm_json", lambda *a, **k: {"error": "LLM_UNAVAILABLE"})
    with m.SessionLocal() as db:
        c = models.CaseApplication(org_id="org_demo", company_name="Review regression")
        db.add(c); db.commit()
        yield db, c


def document(case, kind="material_list", text="", fields=None, filename="source.pdf", **kw):
    db, c = case
    d = models.DocumentAsset(case_id=c.case_id, doc_type=kind, filename=filename,
        text_full=text, confidence=.99, fields=fields or {}, **kw)
    db.add(d); db.commit()
    return d


def project(case):
    db, c = case
    return pm.project(pe._intake_sources(db, c, pe._documents(db, c.case_id)))


def workbook(sheets):
    wb = openpyxl.Workbook(); wb.remove(wb.active)
    for title, rows in sheets.items():
        ws = wb.create_sheet(title)
        for row in rows:
            ws.append(row)
    out = io.BytesIO(); wb.save(out); wb.close()
    return out.getvalue()


def origin_module(path, name):
    source = subprocess.check_output(["git", "show", "1c99df6:" + path], text=True)
    module = types.ModuleType(name); module.__package__ = "app"
    module.__file__ = str(Path(__file__).resolve().parents[1] / path)
    exec(compile(source, path, "exec"), module.__dict__)
    return module


@pytest.mark.parametrize("title,header", [
    ("Form.5", ["No", "Nama Bahan", "Produsen", "Negara", "비고"]),
    ("Ingredients", ["번호", "원료명", "INS No.", "용도", "비고"])])
@pytest.mark.parametrize("note", ["※ 할랄인증서 추후 제출", "* 비고: 동물성", "※ 증빙서류 첨부"])
def test_01_name_cell_only_controls_guidance_exclusion(case, title, header, note, monkeypatch):
    monkeypatch.setenv("GLHAC_EDITION", "preassess")
    raw = workbook({title: [header, [1, "정제수"],
        [2, "돼지젤라틴 (Pork Gelatin)", "Supplier", "Korea", note],
        [3, "※ 작성 시 참고사항: Pork 사용 여부 확인"]]})
    text = intake.parse_file("materials.xlsx", raw)
    assert "돼지젤라틴" in text and note in text
    assert "※ 작성 시 참고사항: Pork 사용 여부 확인" in text
    materials = intake._parse_ingredient_markers(text)[1]
    assert "돼지젤라틴 (Pork Gelatin)" in materials
    assert not any(intake._is_form_instruction(name) for name in materials)
    assert intake.classify("materials.xlsx", text)["fields"]["_tail_screening"]["haram_hits"]


@pytest.mark.parametrize("edition", ["", "preassess"])
@pytest.mark.parametrize("kind", ["process_flow", "other", "application_form"])
def test_02_non_material_risks_remain_pending_and_block_ready(case, monkeypatch, edition, kind):
    monkeypatch.setenv("GLHAC_EDITION", edition)
    document(case, fields={"material_names": ["Water"]})
    text = "Step 3: Lubricate cutter with lard (pork fat)"
    fields = intake.classify("scan.txt", text)["fields"]
    document(case, kind, text, fields)
    db, c = case
    baseline = origin_module("app/state_machine.py", "app._review_origin_sm")
    old = {(p["kind"], p["value"]) for p in baseline.pending_extractions(db, c.case_id)}
    now = {(p["kind"], p["value"]) for p in m._pending_extractions(db, c.case_id)}
    assert old <= now and any(p.get("reason") == "source_risk" for p in m._pending_extractions(db, c.case_id))
    result = project(case)
    assert [r["name"] for r in result["rows"]] == ["Water"]
    assert result["risk_keywords"] and all(r["needs_confirmation"] for r in result["risk_keywords"])
    assert pe._build_draft(db, c, pe._documents(db, c.case_id))["sections"]["materials"]["verdict"] != "ready"


def test_02_unresolved_mushbooh_and_missing_context_need_confirmation(case):
    hit = {"uid": "review.unknown", "name": "Unknown animal source", "status": "mushbooh", "severity": "medium"}
    document(case, "other", "Stored prefix only", {"_truncated": {"kind": "chars", "limit": 20},
        "_tail_screening": {"risk_hits": [hit]}})
    assert project(case)["risk_keywords"][0]["needs_confirmation"]


@pytest.mark.parametrize("truncated", [False, True])
def test_02_old_hit_resolves_only_with_complete_negative_declaration(case, truncated):
    hit = screening.screen_text("Pork")["haram_hits"][0]
    fields = {"_tail_screening": {"risk_hits": [hit]}}
    if truncated:
        fields["_truncated"] = {"kind": "chars", "limit": 40}
    document(case, "other", "We declare that this product does not contain pork.", fields)
    result = project(case)
    assert result["risk_keywords"][0]["needs_confirmation"] is truncated
    assert result["negative_declarations"][0]["evidence"]


def test_03_form3_is_product_list_and_all_sheets_remain_screened(case, monkeypatch):
    monkeypatch.setenv("GLHAC_EDITION", "preassess")
    sheets = {"Form.3 Product List": [["No", "Product Name"], [1, "Sample Product"]]}
    single = intake.parse_file("Form.3.xlsx", workbook(sheets))
    assert "[전성분표]" not in single
    result = intake.classify("Form.3.xlsx", single)
    assert result["doc_type"] == "product_list"
    assert result["fields"]["product_names"] == ["Sample Product"]
    sheets.update({f"Form.{i} Process": [["Pork enzyme"]] for i in range(6, 11)})
    sheets["Notes"] = [["돈지(Lard) 사용"]]
    text = intake.parse_file("combined.xlsx", workbook(sheets))
    assert text.count("Pork enzyme") == 5 and "돈지(Lard) 사용" in text
    assert intake.classify("combined.xlsx", text)["fields"]["_tail_screening"]["haram_hits"]


def test_03_standalone_form3_preserves_bilingual_product_aliases(case, monkeypatch):
    monkeypatch.setenv("GLHAC_EDITION", "preassess")
    text = intake.parse_file("Form.3.xlsx", workbook({"Form.3": [["No", "Product Name", None],
        [None, "KOR", "ENG"], [1, "제품 하나", "Product One"], [2, "제품 둘", "Product Two"]]}))
    result = intake.parse_typed_text("product_list", "Form.3.xlsx", str(text))
    aggregate = intake.aggregate_fields([{**result, "text_full": text}])
    assert len(aggregate["product_aliases"]) == 2
    assert result["doc_type"] == "product_list" and "[전성분표]" not in text


def test_03_form_docx_preserves_paragraphs_in_reading_order(case, monkeypatch):
    monkeypatch.setenv("GLHAC_EDITION", "preassess")
    doc = docx.Document(); doc.add_paragraph("Cover")
    doc.add_table(rows=1, cols=1).cell(0, 0).text = "(Form.1) Client Intake Form\nClient Name\nPerson"
    doc.add_paragraph("공정 보조제로 돈지(Lard) 사용")
    out = io.BytesIO(); doc.save(out)
    text = intake.parse_file("form.docx", out.getvalue())
    assert text.index("Cover") < text.index("Form.1") < text.index("공정 보조제로")
    assert intake.classify("form.docx", text)["fields"]["_tail_screening"]["haram_hits"]


@pytest.mark.parametrize("section", ["Form.3 Product List", "Form.4 Matrix", "Form.5 Materials", "전성분표",
    "공정", "공정도", "Process Flow", "Manufacturing Process"])
def test_03_combined_sections_do_not_short_circuit_as_application(section):
    assert not application_form.is_application_form("(Form.1) Client Intake Form\nCompany\n" + section)
    assert not application_form.is_application_form("\n".join(["Cover"] * 40) + "\n(Form.1) Client Intake Form")


@pytest.mark.parametrize("name", ["병풀추출물", "Ginkgo Biloba Leaf Extract", "Butylene Glycol", "1,3-BG"])
def test_04_extracts_and_fermentable_materials_require_confirmation(case, name):
    document(case, fields={"material_names": [name]})
    assert project(case)["rows"][0]["needs_confirmation"]


@pytest.mark.parametrize("alias", ["Lard", "돈지", "라드", "우지", "tallow", "swine", "porcine",
    "L-Cysteine", "시스테인", "rennet", "레넷", "whey", "유청", "lactose", "유당", "chondroitin",
    "squalane", "lanolin", "keratin", "carmine", "cochineal", "wine", "shellac", "Collagen",
    "gelatin", "glycerin", "Calcium stearate", "Unknown solvent", "Butylene Glycol"])
def test_04_each_bilingual_name_is_screened(case, alias):
    document(case, fields={"material_names": ["정제수"], "_sheet_forms": [{"sheet": "Form.5", "form": 5,
        "materials": [{"row": 3, "names": ["정제수", alias]}]}]})
    rows = project(case)["rows"]
    row = next(r for r in rows if alias in r["original_names"])
    assert row["needs_confirmation"] and alias in row["original_names"]
    assert "정제수" not in row["original_names"]
    assert any("정제수" in r["original_names"] for r in rows)


def test_04_low_risk_requires_every_alias_to_pass_screening(case, monkeypatch):
    monkeypatch.setattr(screening, "screen_merged", lambda name: {"decision": "REVIEW"})
    assert pm.classify_row({"name": "Polyethylene", "original_names": ["Polyethylene"], "certificates": []})[0] != "low_risk"


@pytest.mark.parametrize("result,known", [("REVIEW", True), ("PASS", False), ("CLEARED", False)])
def test_04_registered_assessment_cannot_be_downgraded(case, result, known):
    db, c = case
    db.add(models.Material(case_id=c.case_id, name="Water", screen_result=result, source_known=known)); db.commit()
    assert project(case)["rows"][0]["needs_confirmation"]


def test_04_distinct_sheet_rows_do_not_merge_and_blank_names_disappear(case, monkeypatch):
    monkeypatch.setenv("GLHAC_EDITION", "preassess")
    raw = workbook({"Form.5": [["No", "Nama Bahan", None, "Produsen", "Negara"], [None, "KOR", "ENG"],
        [1, "향료", "Lard"], [2, "향료", "Water"], [3, "-", "N/A"], [4, "none", "해당없음"]]})
    text = intake.parse_file("Form.5.xlsx", raw)
    fields = intake.classify("Form.5.xlsx", text)["fields"]
    document(case, text=str(text), fields=fields)
    rows = project(case)["rows"]
    assert {r["name"] for r in rows} == {"향료", "Lard", "Water"}
    assert not any({"Lard", "Water"} <= set(r["original_names"]) for r in rows)
    assert not any(p["value"] in ("-", "N/A", "none", "해당없음") for p in project(case)["suspects"])


def test_04_repeated_canonical_name_does_not_merge_numbered_rows(case):
    document(case, fields={"material_names": ["정제수"], "_sheet_forms": [{"sheet": "Form.5", "form": 5,
        "materials": [{"row": 3, "names": ["정제수", "Lard"]}, {"row": 4, "names": ["정제수", "Water"]}]}]})
    rows = project(case)["rows"]
    assert len(rows) == 2 and {r["name"] for r in rows} == {"Water", "Lard"}
    assert next(r for r in rows if r["name"] == "Lard")["original_names"] == ["Lard"]
    assert set(next(r for r in rows if r["name"] == "Water")["original_names"]) == {"정제수", "Water"}


def test_05_form2_never_supplies_applicant_name_and_fields_are_bounded():
    fields = application_form.parse_fields("(Form.2) Facility Data Form\nManufacturer Name: OEM Factory Ltd.")
    assert fields == {"factory_company_name": "OEM Factory Ltd."}
    fields = application_form.parse_fields("(Form.1) Client Intake Form\nClient Name: " + "x" * 201)
    assert not fields or max(map(len, fields.values())) <= 200
    fields = application_form.parse_fields("(Form.1) Client Intake Form\nRegistration Status: □ New □ Renewal")
    assert not fields.get("registration_status")


@pytest.mark.parametrize("label,value", [("Email Address", "not-an-email"), ("PIC Email Address", "bad@"),
    ("Office Phone", "call later"), ("Cell Phone", "12"), ("Total Employee", "many")])
def test_05_form_verification_checks_format_not_only_parser_equality(case, label, value):
    text = "(Form.1) Client Intake Form\n" + label + ": " + value
    fields = application_form.parse_fields(text)
    result = intake.verify_extraction("application_form", "form.docx", text, fields)
    assert result["verdict"] == "fail" and result["field_issues"]


@pytest.mark.parametrize("edition,text,photo", [("", "xx", False), ("", "", False),
    ("PREASSESS", "xx", False), (" preassess ", "xx", False),
    ("preassess", "", False), ("preassess", "xx", True),
    ("preassess", "성분: 정제수, 돈지, 에탄올", False), ("preassess", "Halal certificate", False),
    ("preassess", "Registration", False), ("preassess", "Label", False)])
def test_06_sparse_photo_is_edition_only_and_never_hides_evidence(case, monkeypatch, edition, text, photo):
    monkeypatch.setenv("GLHAC_EDITION", edition)
    result = intake.classify("IMG_0042.jpg", text)
    assert (result["doc_type"] == "product_photo") is photo
    if not text:
        assert result["fields"]["_empty"] and result["confidence"] == 0
    if not edition:
        old = origin_module("app/intake.py", "app._review_origin_intake")
        assert result["doc_type"] == old.classify("IMG_0042.jpg", text)["doc_type"]


def test_06_typed_text_preserves_stored_ocr_failure(case, monkeypatch):
    monkeypatch.setenv("GLHAC_EDITION", "preassess")
    result = intake.parse_typed_text("other", "IMG_0042.jpg", "xx", fields={"_ocr_error": "CORRUPT"})
    assert result["fields"]["_ocr_error"] == "CORRUPT" and result["confidence"] == 0
    assert result["doc_type"] != "product_photo"


def test_06_legacy_blank_photo_is_unreadable_in_receipt_and_draft(case):
    doc = document(case, "product_photo", "", {"_empty": True}, filename="IMG_0042.jpg")
    assert pe._document_data(doc, "ko")["status"] == "unreadable"
    db, c = case
    draft = pe._build_draft(db, c, [doc])
    assert any(g.get("document_id") == doc.document_id for g in draft["sections"]["documents"]["grounds"])


def test_main_risk_detection_matches_origin_across_document_and_truncation_boundaries(case, monkeypatch):
    monkeypatch.delenv("GLHAC_EDITION", raising=False)
    old = origin_module("app/intake.py", "app._review_origin_risks")
    old_screening = origin_module("app/screening.py", "app._review_origin_screening")
    old_screening.load_ontology(case[0])
    for text in ("Step 3: Lubricate cutter with lard (pork fat)", "Contains blood and gelatin.",
                 "Halal Certified: Not\nContaining Pork", "pork free, but contains lard"):
        expected = {h["uid"] for h in old_screening.screen_text(text)["haram_hits"]}
        actual = {h["uid"] for h in intake.classify("scan.txt", text)["fields"]["_tail_screening"]["haram_hits"]}
        assert expected <= actual
    raw = workbook({"Form.5": [["No", "Nama Bahan", "Produsen", "Negara"], [1, "Water", "Supplier", "Korea"],
        [2, "Pork Gelatin", "Supplier", "Korea", "※ 할랄인증서 추후 제출"]],
        "Form.6": [["Pork enzyme"]], "Notes": [["Lard used in process"]]})
    monkeypatch.setattr(intake, "OFFICE_MAX_TEXT_CHARS", 80)
    monkeypatch.setattr(old, "OFFICE_MAX_TEXT_CHARS", 80)
    before = old.classify("materials.xlsx", old.parse_file("materials.xlsx", raw))
    parsed = intake.parse_file("materials.xlsx", raw)
    after = intake.classify("materials.xlsx", parsed)
    assert after["fields"]["_truncated"]
    assert {h["uid"] for h in before["fields"]["_tail_screening"]["haram_hits"]} <= {
        h["uid"] for h in after["fields"]["_tail_screening"]["haram_hits"]}


def test_07_public_receipt_is_neutral_and_requests_only_unlinked_confirmation(case):
    document(case, fields={"material_names": ["Water", "병풀추출물", "Glycerin", "Titanium dioxide"]})
    document(case, "halal_certificate", "SERTIFIKAT HALAL\nProducts:\nGlycerin\nTitanium dioxide", {
        "cert_no": "ID12345678", "issuer": "BPJPH"}, filename="certificate.pdf")
    db, c = case
    check = pe._intake_check(db, c, "ko")
    rows = check["materials"]["registered"] + check["materials"]["needs_confirmation"]
    linked = [r for r in rows if r["certificate_linked"]]
    assert len(linked) == 2 and all(not r.get("reason_codes") for r in linked)
    assert not any(a["code"] == "material_confirmation" for a in check["actions"])
    requests = [a["text"] for a in check["actions"] if a["code"] == "material_evidence"]
    assert requests and "병풀추출물" in requests[0] and "Water" not in requests[0]
    _, mail, markup = pe._intake_mail(c.case_id, check)
    for body in (mail, markup):
        assert "요청 없음" not in body and "면제" not in body
        assert not any(value in body for value in ("low_risk", "blocked", "source_check"))
    assert not any(key in json.dumps(check) for key in ("low_risk", "blocked", "source_check"))


@pytest.mark.parametrize("verdict", ["ready", "reject", "supplement"])
def test_08_late_verification_cannot_mutate_finalized_case(case, monkeypatch, verdict):
    monkeypatch.setenv("GLHAC_EDITION", "preassess")
    db, c = case
    doc = document(case, "application_form", "(Form.1) Client Intake Form\nClient Name: Person", {"responsible_person": "Person"})
    cid = c.case_id
    def verify(*args):
        with m.SessionLocal() as other:
            latest = other.get(models.CaseApplication, cid)
            latest.profile_ext = {"concurrent": "preserved"}
            m.sm.record_event(other, latest, latest.status, latest.status, "pe.finalized", "auditor", "test", {"verdict": verdict})
            other.commit()
        return {"verdict": "ok", "doc_type_ok": True, "field_issues": []}
    applied = []
    monkeypatch.setattr(intake, "verify_extraction", verify)
    monkeypatch.setattr(m, "_apply_owned_autofill", lambda *a: applied.append(True))
    m._verify_doc(db, doc, c)
    assert not applied and "_verify" not in db.get(models.DocumentAsset, doc.document_id).fields
    assert db.get(models.CaseApplication, cid).profile_ext == {"concurrent": "preserved"}


def test_08_photo_locks_have_deterministic_order(case):
    db, c = case
    statements = []
    def capture(conn, cursor, statement, *args):
        statements.append(statement)
    event.listen(db.get_bind(), "before_cursor_execute", capture)
    try:
        m._link_product_photos(db, c)
    finally:
        event.remove(db.get_bind(), "before_cursor_execute", capture)
    sql = next(s for s in statements if "document_asset" in s.lower())
    assert "ORDER BY document_asset.document_id" in sql


def test_09_recovery_excludes_final_failures_before_500_limit(case, monkeypatch):
    monkeypatch.setenv("GLHAC_EDITION", "preassess")
    monkeypatch.setattr(m, "_AUTOPARSE", True)
    monkeypatch.setattr(m, "_autoparse_q", object())
    queued = []
    monkeypatch.setattr(m, "autoparse_enqueue", lambda did, **kw: queued.append(did) or True)
    db, c = case
    from datetime import datetime
    for i in range(501):
        db.add(models.DocumentAsset(case_id=c.case_id, filename="video.mp4" if i % 2 else "broken.pdf",
            fields={} if i % 2 else {"_ocr_error": "CORRUPT"}, content_b64="eA==", created_at=datetime(2020, 1, 1)))
    valid = models.DocumentAsset(case_id=c.case_id, filename="pending.pdf", fields={}, content_b64="eA==")
    db.add(valid); db.commit()
    try:
        assert m._autoparse_recover_pending() == 1 and queued == [valid.document_id]
    finally:
        db.query(models.DocumentAsset).filter_by(case_id=c.case_id).delete(); db.commit()


@pytest.mark.parametrize("path", ["documents", "intake-zip-stream"])
def test_09_small_requests_bypass_slots_and_zip_releases_after_receive(monkeypatch, path):
    monkeypatch.setenv("GLHAC_EDITION", "preassess")
    monkeypatch.setattr(m, "_UPLOAD_MAX_BYTES", 100 * 1024 * 1024)
    async def scenario():
        finished = asyncio.Event(); sent = []
        async def downstream(scope, receive, send):
            await receive()
            await send({"type": "http.response.start", "status": 200, "headers": []})
            await finished.wait()
        guard = m._UploadMemoryGuardMiddleware(downstream)
        async def receive():
            return {"type": "http.request", "body": b"{}", "more_body": False}
        async def send(message):
            sent.append(message)
        base = {"type": "http", "method": "POST", "headers": []}
        tasks = [asyncio.create_task(guard({**base, "path": "/cases/test/" + path}, receive, send)) for _ in range(2)]
        await asyncio.sleep(0)
        tasks.append(asyncio.create_task(guard({**base, "path": "/cases/test/documents",
            "headers": [(b"content-length", b"10240")]}, receive, send)))
        await asyncio.sleep(0)
        try:
            assert len(sent) == 3 and all(s["status"] == 200 for s in sent)
            if path == "intake-zip-stream":
                assert guard.slots.acquire(blocking=False) and guard.slots.acquire(blocking=False)
                guard.slots.release(); guard.slots.release()
            else:
                assert not guard.slots.acquire(blocking=False)
        finally:
            finished.set(); await asyncio.gather(*tasks)
    asyncio.run(scenario())


def test_10_crlf_registration_and_cross_field_negation(case):
    text = "사업자등록증\r\n등록번호: 123-45-67890\r\n상호: Example\r\n대표자: Person"
    assert intake._korean_business_registration(text)
    assert screening.screen_text("Halal Certified: Not\nContaining Pork")["haram_hits"]
    assert not screening.screen_text("does not\ncontain pork")["haram_hits"]


def test_10_non_halal_quantitative_fail_requires_visible_supplement(case, monkeypatch):
    db, c = case
    document(case, fields={"material_names": ["Water"]})
    db.add(models.MaterialMeasurement(case_id=c.case_id, param_key="lead_ppm", value=100, verdict="fail")); db.commit()
    draft = pe._build_draft(db, c, pe._documents(db, c.case_id))
    section = draft["sections"]["materials"]
    monkeypatch.delenv("GLHAC_EDITION", raising=False)
    assert m._case_quant_verdict(db, c.case_id) == "fail" and section["verdict"] == "ready"
    monkeypatch.setenv("GLHAC_EDITION", "preassess")
    assert m._case_quant_verdict(db, c.case_id) == "review"
    assert not any(g["blocking"] for g in draft["grounds"])
    assert section["other_measurements"][0]["verdict"] == "review"
    assert any(g.get("parameter") == "lead_ppm" for g in draft["grounds"])
