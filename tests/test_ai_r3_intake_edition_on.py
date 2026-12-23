"""R3A: audit4의 정량 28건과 실제 표/OCR/검증 실패를 독립 재현한다.

감사 폴더는 읽기 전용이며 테스트 실행에는 필요하지 않다. 기존 기대값은 수정하지 않는다.
"""

import pytest as _merge_pytest

@_merge_pytest.fixture(autouse=True)
def _merge_edition_mode(monkeypatch):
    monkeypatch.setenv("GLHAC_EDITION", "preassess")

import base64
import io
import json
import sys
import zipfile
from pathlib import Path

import fitz
import pytest
from fastapi.testclient import TestClient
from openpyxl import Workbook

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from app import intake, models
import app.main as m


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    monkeypatch.setattr(m, "_RL_WRITE_HITS", {})
    monkeypatch.setattr(m, "_AUTOPARSE", False)
    monkeypatch.setattr(m, "verify_enqueue", lambda *a, **kw: False)
    monkeypatch.setattr(intake, "_ZIP_LOOKUP", False)
    monkeypatch.setattr(intake.ai_local, "provider", lambda: "none")
    monkeypatch.setattr(intake.ai_local, "llm_json", lambda *a, **kw: {"error": "LLM_UNAVAILABLE"})


@pytest.fixture
def case():
    with m.SessionLocal() as db:
        case = models.CaseApplication(org_id="org_demo", company_name="PT R3A")
        db.add(case)
        db.commit()
        yield db, case


def save_measurements(case, text, filename="CoA.txt", raw=None):
    db, c = case
    parsed = (intake.parse_typed("coa_msds", filename, raw) if raw is not None else
              intake.parse_typed_text("coa_msds", filename, text))
    doc = models.DocumentAsset(case_id=c.case_id, filename=filename, doc_type="coa_msds",
                               fields=parsed["fields"], text_full=parsed.get("text", text), confidence=.9)
    db.add(doc)
    db.flush()
    m._apply_document_measurements(db, c, doc)
    db.commit()
    db.expire_all()
    rows = db.query(models.MaterialMeasurement).filter_by(document_id=doc.document_id).all()
    return doc, rows


# results/new_edges.json의 quant 28개 입력·정답 그대로. 구간 메타를 포함한 저장 판정으로 검증한다.
QUANT_CASES = [
    ('ethanol_high_lod', 'Ethanol: ND (LOD 5%)', 'review'),
    ('ethanol_high_bound', 'Ethanol: < 5%', 'review'),
    ('lead_high_bound', 'Lead: < 10 ppm', 'review'),
    ('lead_high_lod', 'Lead: ND (LOD 5000 ppb)', 'review'),
    ('ethanol_low_lod', 'Ethanol: ND (LOD 0.01%)', 'pass'),
    ('ethanol_low_bound', 'Ethanol: < 0.1%', 'pass'),
    ('lead_low_ppb', 'Lead: 120 ppb', 'pass'),
    ('lead_high_ppb', 'Lead: 3000 ppb', 'fail'),
    ('ethanol_comma', 'Kadar alkohol: 1,5 %', 'fail'),
    ('cas_plain', 'Ethanol (CAS 64-17-5): 40 %', 'fail'),
    ('cas_dots', 'Ethanol (CAS 64-17-5) .... 40 %', 'fail'),
    ('result_after_spec', 'Parameter | Specification | Result\nEthanol | 0.5 % | 3.2 %', 'fail'),
    ('result_before_spec', 'Parameter | Result | Specification\nEthanol | 0.1 % | 0.5 %', 'pass'),
    ('spec_after_positive', 'Parameter | Specification | Result\nLead | 2 ppm | 12 ppm', 'fail'),
    ('two_ethanol_low_first', 'Sample A\nEthanol: 0.1%\nSample B\nEthanol: 3.2%', 'fail'),
    ('two_ethanol_high_first', 'Sample B\nEthanol: 3.2%\nSample A\nEthanol: 0.1%', 'fail'),
    ('two_lead_low_first', 'Lead: 1 ppm\nLead: 12 ppm', 'fail'),
    ('ethanol_gt', 'Ethanol: > 5%', 'fail'),
    ('ethanol_ge', 'Ethanol: ≥ 5%', 'fail'),
    ('ethanol_le', 'Ethanol: ≤ 0.1%', 'pass'),
    ('pork_negative_then_unclear', 'Porcine DNA PCR: Not detected\nPorcine DNA PCR: Inconclusive', 'review'),
    ('pork_unclear_then_negative', 'Porcine DNA PCR: Inconclusive\nPorcine DNA PCR: Not detected', 'review'),
    ('pork_negative_then_positive', 'Porcine DNA PCR: Not detected\nPorcine DNA PCR: Detected', 'review'),
    ('control_detected', 'Porcine DNA PCR: Negative control\nSample result: Detected', 'fail'),
    ('control_not_detected', 'Porcine DNA PCR: Positive control\nSample result: Not detected', 'pass'),
    ('unrelated_alcohol', 'Alcohol-free formula. Contains 12% glycerin', 'unknown'),
    ('unrelated_lead', 'Lead-free pigment contains 10% iron oxide', 'unknown'),
    ('number_next_line', 'Ethanol\n3.2 %', 'fail'),
]


OCR_TEXT = 'SURAT KETERANGAN HALAL No: ID00110012345678 PT SUPPLIER GELATIN Berlaku sampai 2027-01-01'


@pytest.mark.parametrize('text', [OCR_TEXT, OCR_TEXT + '\n',
    'SERTIFIKAT HALAL No. Sertifikat: ID00110012345678 Berlaku s/d 2027-01-01 BPJPH'])
@pytest.mark.usefixtures("rule_only_intake")
def test_actual_one_line_ocr_fields(text):
    for result in (intake.classify('Sertifikat Halal.png', text),
                   intake.parse_typed_text('halal_certificate', 'Sertifikat Halal.png', text)):
        assert result['fields']['cert_no'] == 'ID00110012345678'
        assert result['fields']['expiry_date'] == '2027-01-01'
        assert result['confidence'] == .9


@pytest.mark.parametrize('body,count,missing_fields', [
    ('HALAL CERTIFICATE', 0, ['cert_no', 'issuer']),
    ('Certificate No: ID123', 1, ['issuer']),
    ('Certificate No: ID123\nIssuer: BPJPH', 2, []),
    ('Issuer: BPJPH\nValid until: 2027-01-01', 2, ['cert_no'])])
@pytest.mark.usefixtures("rule_only_intake")
@pytest.mark.parametrize('edition', ['preassess'])
def test_certificate_confidence_requires_two_evidence_fields(body, count, missing_fields, monkeypatch, edition):
    monkeypatch.setenv('GLHAC_EDITION', edition)
    extracted_missing = missing_fields
    # OFF required fields are covered by the origin/main test in test_ai_r3_intake.
    result = intake.classify('Halal Certificate.txt', body)
    assert (result['confidence'] == .9) == (count >= 2)
    if count < 2:
        assert result['confidence'] < .5
    if extracted_missing:
        assert result['fields']['_missing_fields'] == extracted_missing
    else:
        assert '_missing_fields' not in result['fields']
    doc = models.DocumentAsset(filename='Halal Certificate.txt', doc_type='halal_certificate', text_full=body,
                               fields=result['fields'], confidence=result['confidence'])
    reasons = m._problem_document_reasons(doc)
    assert ('FIELDS_MISSING' in {r['code'] for r in reasons}) == bool(missing_fields)
    if count < 2:
        assert 'LOW_CONFIDENCE' in {r['code'] for r in reasons}
    for lang in ('ko', 'en', 'id'):
        assert all(m._problem_document_explanation(r, lang) for r in reasons)


