"""Check the rendered Story layout, not just the presence of PDF text."""
import hashlib
import re
import unicodedata
from datetime import datetime
from html import escape
from types import SimpleNamespace

import fitz
import pytest

from app import main as _m, preassess_mail as mail, preassess_quick_check as qc
from app.preassess_reviewer_mail import render_pdf
from app.routers import preassess_edition as pe


def record_fixture(lang):
    raw = "Water\nGlycerin\nL-Arginine\nEthanol\nLard\nCitric Acid\nGelatin\n정제수\nSodium Hyaluronate"
    return SimpleNamespace(id="1234abcd5678", created_at=datetime(2026, 12, 23, 16, 2),
        company="Company <b>&", email="a@example.test", phone="010-0000-0000", product="Cream",
        category="cosmetics", category_other="", ingredients_raw=raw, result=qc.analyze(raw), lang=lang)


def pdf_for(record, tr):
    title, _, markup = qc.render_mail(record, tr, for_pdf=True)
    return fitz.open(stream=render_pdf(markup, title=title, document_no=qc._document_no(record),
        digest=hashlib.sha256(markup.encode()).hexdigest(), draft=False), filetype="pdf")


@pytest.mark.parametrize("lang", ["ko", "en", "id"])
def test_story_evidence_width_metrics_and_request_columns(lang):
    record, tr = record_fixture(lang), pe._dictionary()[lang]
    with pdf_for(record, tr) as pdf:
        # The 22px metric numbers become 16.5pt in the real PDF renderer.
        numbers = [(page.number, span) for page in pdf for block in page.get_text("dict")["blocks"]
                   for line in block.get("lines", []) for span in line["spans"]
                   if abs(span["size"] - 16.5) < .1 and span["text"].isdigit()]
        assert len(numbers) == 4
        assert {page for page, _ in numbers} == {0}
        assert [span["text"] for _, span in numbers] == [str(n) for n in record.result["counts"].values()]
        ys = [span["bbox"][1] for _, span in numbers]
        assert max(ys) - min(ys) < .5
        xs = [(span["bbox"][0] + span["bbox"][2]) / 2 for _, span in numbers]
        gaps = [right - left for left, right in zip(xs, xs[1:])]
        assert min(gaps) > 80 and max(gaps) - min(gaps) < 3

        # Restrict inspection to column 3 so a correct copy in column 4 cannot
        # hide the old one-character-per-line evidence tier regression.
        first = pdf[0]
        evidence = first.search_for(tr["material_evidence_tier"])
        required = first.search_for(tr["intake_mail_required"])
        assert evidence and required
        left, right = min(r.x0 for r in evidence), min(r.x0 for r in required)
        table_top = max(r.y1 for r in evidence)
        needle = "".join(tr["qc_tier_certificate"].split())
        hits = []
        for page in pdf:
            chars = [char for block in page.get_text("rawdict")["blocks"]
                     for line in block.get("lines", []) for span in line["spans"] for char in span["chars"]
                     if left - .5 <= char["bbox"][0] < right - 8
                     and (page.number > 0 or char["bbox"][1] > table_top)
                     and not char["c"].isspace()]
            # Story shapes fi as a ligature in certificate / sertifikat.
            # Expand its text while retaining the original glyph coordinates.
            chars = [{**char, "c": letter} for char in chars
                     for letter in unicodedata.normalize("NFKC", char["c"])]
            joined = "".join(char["c"] for char in chars)
            for match in re.finditer(re.escape(needle), joined):
                glyphs = chars[match.start():match.end()]
                baselines = {round(char["origin"][1], 1) for char in glyphs}
                assert 1 <= len(baselines) <= 2
                assert max(char["bbox"][2] for char in glyphs) <= right - 5
                hits.append((page.number, baselines))
        assert len(hits) == sum(row["tier"] == "certificate" for row in record.result["rows"])
        assert len(hits) >= 1

        # Request labels should take roughly 30%, never the old half-page.
        company = next((page, page.search_for(tr["qc_company"])[0]) for page in pdf
                       if page.search_for(tr["qc_company"]))
        page, label = company
        value = page.search_for(record.company)
        value = [r for r in value if abs(r.y0 - label.y0) < 2]
        assert value
        assert 100 < value[0].x0 - label.x0 < 180


@pytest.mark.parametrize("lang,labels", [
    ("ko", ("분석 요약", "원재료 판정", "통과", "보완 필요", "이 메일은 자동 발송되었습니다.")),
    ("en", ("Analysis summary", "Ingredient assessment", "Passed", "Needs review", "This email was sent automatically.")),
    ("id", ("Ringkasan analisis", "Penilaian bahan baku", "Lulus", "Perlu dilengkapi", "Email ini dikirim secara otomatis.")),
])
def test_quick_mail_copy_and_escaped_source_linebreaks(lang, labels):
    record, tr = record_fixture(lang), pe._dictionary()[lang]
    source_lines = ['SOURCE-A <script>&', 'SOURCE-B "quoted"', 'SOURCE-C > end']
    record.ingredients_raw = source_lines[0] + "\r\n" + source_lines[1] + "\r" + source_lines[2]
    _, plain, markup = qc.render_mail(record, tr)
    summary, assessment, ready, supplement, automated = labels
    assert summary in markup and assessment in markup
    assert mail._badge(ready, "green") in markup
    assert mail._badge(supplement, "orange") in markup
    for verdict in ("ready", "supplement"):
        assert tr["preassessment_" + verdict] in plain
    assert escape(tr[record.result["recommendation_key"]]) in markup
    assert automated in markup and plain.endswith(automated)
    assert tr["intake_mail_automated"] not in markup and tr["intake_mail_automated"] not in plain
    assert tr["intake_mail_summary"] not in markup
    assert "<br>".join(escape(line) for line in source_lines) in markup
    assert record.ingredients_raw in plain and "<script>" not in markup
    with pdf_for(record, tr) as pdf:
        positions = [next((page.number, page.search_for(line)[0]) for page in pdf if page.search_for(line))
                     for line in source_lines]
        assert len({page for page, _ in positions}) == 1
        assert positions[0][1].y0 < positions[1][1].y0 < positions[2][1].y0
        assert max(r.x0 for _, r in positions) - min(r.x0 for _, r in positions) < .5


@pytest.mark.parametrize("zone,instant,expected", [
    ("Asia/Seoul", "2026-12-23T14:59:59", "20261223"),
    ("Asia/Seoul", "2026-12-23T15:00:00", "20261224"),
    ("Asia/Seoul", "2026-12-31T16:02:00+00:00", "20270101"),
    ("Asia/Jakarta", "2026-12-23T16:02:00+00:00", "20261223"),
    ("America/New_York", "2026-12-23T01:00:00+00:00", "20261222"),
    ("UTC", "2026-12-23T23:00:00", "20261223"),
    ("invalid-zone", "2026-12-23T16:02:00", "20261224"),
])
def test_document_date_uses_analysis_timezone(monkeypatch, zone, instant, expected):
    monkeypatch.setenv("GLHAC_PE_TZ", zone)
    record = record_fixture("ko")
    record.created_at = datetime.fromisoformat(instant)
    document_no = "QC-" + expected + "-1234ABCD"
    assert qc._document_no(record) == document_no
    _, plain, markup = qc.render_mail(record, pe._dictionary()["ko"])
    display_date = f"{expected[:4]}-{expected[4:6]}-{expected[6:]}"
    assert document_no in plain and document_no in markup
    assert display_date in plain and display_date in markup
    with pdf_for(record, pe._dictionary()["ko"]) as pdf:
        assert pdf.metadata["subject"] == document_no
        assert document_no in pdf[0].get_text()
