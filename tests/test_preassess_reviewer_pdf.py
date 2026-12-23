"""HTML report attachments preserve layout, Korean text and reproducible bytes."""
import fitz
import pytest

from app import main as _m, preassess_reviewer_mail as reports
from app.routers import preassess_edition as pe
from test_preassess_mail import receipt


DIGEST = "0123456789abcdef" * 4
DOCUMENT_NO = "PE-20261212-01234567"


def report_fixture(lang):
    check = receipt(lang)
    for doc, name in zip(check["documents"], ["원재료목록.pdf", "사업자등록증.pdf", "중복서류.pdf", "제조공정.pdf", "공장등록증.pdf"]):
        doc["filename"] = name
    check["actions"][4]["documents"] = [{"filename": "할랄인증서.pdf", "cert_no": "HC-2025-001"}]
    check["materials"]["needs_confirmation"][0].update(name="젤라틴", manufacturer="한빛원료", supplier="한빛유통")
    material = {"name": "젤라틴", "manufacturer": "한빛원료", "supplier": "한빛유통",
                "needs_confirmation": True, "risk_reasons": ["animal"]}
    return {"recommendation": "supplement", "intake_checks": {lang: check},
            "grounds": [{"code": "VERIFY_WARN", "section": "documents", "document_id": "reg",
                         "filename": "사업자등록증.pdf", "params": {"fields": "company_name, address"}}],
            "sections": {"materials": {"materials": [material],
                         "material_groups": [{"key": "product", "rows": [material]}], "risk_keywords": ["gelatin"]}}}


def render_report(lang="ko", draft=None):
    return reports.render("SAMPLE-001", "한빛식품 주식회사", draft or report_fixture(lang), lang,
                          at="2026-12-12T01:00:00Z")[2]


@pytest.mark.parametrize("lang", ["ko", "en", "id"])
def test_facility_review_and_missing_request_labels_survive_pdf(lang):
    import unicodedata
    tr = pe._dictionary()[lang]
    draft = report_fixture(lang)
    draft["grounds"] = [{**pe._ground("documents", "PRODUCTION_FACILITY_ADDRESS_REVIEW", "production_facility_review"),
                         "blocking": False, "priority": "high"}]
    draft["intake_checks"][lang]["actions"] = []
    assert reports.priority_table(draft, lang, tr) == [("—", tr["production_facility_review"])]
    for alternative in (True, False):
        if not alternative:
            draft["grounds"] = []
            draft["intake_checks"][lang]["actions"] = [{"code": "missing_document", "doc_type": "factory_registration"}]
        markup = render_report(lang, draft)
        raw = reports.render_pdf(markup, title="Report", document_no=DOCUMENT_NO, digest=DIGEST)
        with fitz.open(stream=raw, filetype="pdf") as pdf:
            text = "".join(unicodedata.normalize("NFKC", "".join(page.get_text() for page in pdf)).split())
        expected = ["production_facility_review"] if alternative else ["production_facility_evidence", "intake_action_facility_missing"]
        for key in expected:
            assert "".join(tr[key].split()) in text


@pytest.mark.parametrize("lang", ["ko", "en", "id"])
@pytest.mark.parametrize("draft", [True, False])
def test_html_pdf_is_searchable_paginated_and_deterministic(monkeypatch, lang, draft):
    monkeypatch.setenv("GLHAC_PE_PUBLIC_URL", "https://example.test/pre/")
    tr = pe._dictionary()[lang]
    markup = render_report(lang)
    kwargs = dict(title=tr["reviewer_mail_title"], document_no=DOCUMENT_NO, digest=DIGEST, draft=draft)
    raw = reports.render_pdf(markup, **kwargs)
    assert raw == reports.render_pdf(markup, **kwargs)
    with fitz.open(stream=raw, filetype="pdf") as pdf:
        assert len(pdf) > 1
        assert pdf.metadata["title"] == tr["reviewer_mail_title"]
        assert pdf.metadata["subject"] == DOCUMENT_NO
        assert pdf.metadata["keywords"] == "sha256:" + DIGEST
        assert not pdf.metadata["creationDate"] and not pdf.metadata["modDate"]
        assert pdf.xref_get_key(-1, "ID")[1].lower() == f"[<{DIGEST[:32]}><{DIGEST[:32]}>]"
        text = " ".join(" ".join(page.get_text() for page in pdf).split())
        for expected in ["한빛식품 주식회사", "사업자등록증.pdf", "젤라틴", "한빛원료", "한빛유통",
                         *[tr[key] for key in ("reviewer_mail_title", "intake_mail_summary", "reviewer_priority",
                           "intake_mail_actions", "reviewer_material_groups", "intake_mail_materials",
                           "reviewer_document_counts", "reviewer_problem_documents", "reviewer_risk_context")]]:
            assert " ".join(expected.split()) in text
        for number, page in enumerate(pdf, 1):
            assert page.rect == fitz.paper_rect("a4")
            footer = page.get_text(clip=fitz.Rect(0, page.rect.height - 35, page.rect.width, page.rect.height))
            assert tr["document_no"] + ": " + DOCUMENT_NO in footer
            assert f"{number} / {len(pdf)}" in footer
            assert ("초안 / DRAFT" in page.get_text()) is draft
        # The original email is still the source, including its staff portal.
        assert "role=\"presentation\"" in markup and "case=SAMPLE-001" in markup
        assert any(link["uri"].endswith("?case=SAMPLE-001") for page in pdf for link in page.get_links())


def test_pdf_action_description_and_material_are_on_separate_lines():
    markup = render_report()
    description = "공급사 할랄인증서를 올려 주세요"
    material = "젤라틴 / 한빛원료 / 한빛유통"
    assert f"{description}\n{material}" in markup
    raw = reports.render_pdf(markup, title="Report", document_no=DOCUMENT_NO, digest=DIGEST, draft=False)
    with fitz.open(stream=raw, filetype="pdf") as pdf:
        text = "".join(page.get_text() for page in pdf)
        assert f"{description}\n{material}" in text
    assert render_report() == markup


@pytest.mark.parametrize("tag", ["td", "th", "p"])
def test_pdf_preserves_text_newlines_and_escaping_inside_cells_and_paragraphs(tag):
    content = ("First &amp; &lt;br&gt; &quot;quote&quot;\n"
               "<strong>Second&#10;Third</strong><br>Fourth\nFifth")
    element = f"<{tag}>{content}</{tag}>"
    if tag != "p":
        element = f"<table><tr>{element}</tr></table>"
    markup = f"<html><body>{element}<div>Outside\ntext</div></body></html>"
    raw = reports.render_pdf(markup, title="Report", document_no=DOCUMENT_NO, digest=DIGEST, draft=False)
    with fitz.open(stream=raw, filetype="pdf") as pdf:
        lines = [line.strip() for page in pdf for line in page.get_text().splitlines()]
        assert lines[:5] == ['First & <br> "quote"', "Second", "Third", "Fourth", "Fifth"]
        assert "Outside text" in lines


@pytest.mark.parametrize("recommendation,background", [
    ("supplement", "fff1dc"), ("ready", "e7f5ed"), ("reject", "fee2e2")])
def test_pdf_preserves_header_recommendation_and_table_backgrounds(recommendation, background):
    draft = report_fixture("ko")
    draft["recommendation"] = recommendation
    raw = reports.render_pdf(render_report(draft=draft), title="Report", document_no=DOCUMENT_NO, digest=DIGEST)
    with fitz.open(stream=raw, filetype="pdf") as pdf:
        fills = [drawing["fill"] for page in pdf for drawing in page.get_drawings() if drawing["fill"]]
        for color in ("153b5b", background, "edf2f7"):
            rgb = tuple(int(color[i:i + 2], 16) / 255 for i in (0, 2, 4))
            assert any(all(abs(a - b) < .005 for a, b in zip(fill, rgb)) for fill in fills)


def test_long_tables_continue_without_losing_rows():
    draft = report_fixture("ko")
    filenames = [f"검토서류-{i:02d}.pdf" for i in range(15)]
    draft["grounds"] = [{"code": "VERIFY_WARN", "section": "documents", "document_id": str(i),
                         "filename": name, "params": {"fields": "company_name, address, cp_email"}}
                        for i, name in enumerate(filenames)]
    draft["sections"]["materials"]["materials"] *= 15
    raw = reports.render_pdf(render_report(draft=draft), title="긴 보고서", document_no=DOCUMENT_NO, digest=DIGEST)
    with fitz.open(stream=raw, filetype="pdf") as pdf:
        assert len(pdf) >= 3
        text = "".join(page.get_text() for page in pdf)
        assert all(text.count(name) == 1 for name in filenames)
        assert "문맥상 제외" in text  # The final table was not truncated.
        assert text.count("문서번호: " + DOCUMENT_NO) == len(pdf)


def test_coloured_padding_does_not_leave_empty_stripes_on_later_pages():
    raw = reports.render_pdf(render_report(), title="Report", document_no=DOCUMENT_NO, digest=DIGEST, draft=False)
    with fitz.open(stream=raw, filetype="pdf") as pdf:
        for number, page in enumerate(pdf):
            words = [fitz.Rect(word[:4]) for word in page.get_text("words")]
            for drawing in page.get_drawings():
                rect, fill = drawing["rect"], drawing["fill"]
                if not fill or rect.width < 10 or rect.height < 1 or fill == (1, 1, 1):
                    continue
                # Every coloured block contains real content. MuPDF #5110 used
                # to repaint only the padding from finished blocks on later pages.
                assert any(rect.intersects(word) for word in words), (number, rect, fill)
                if fill[0] < .1:  # The navy mail header occurs on page one only.
                    assert number == 0
