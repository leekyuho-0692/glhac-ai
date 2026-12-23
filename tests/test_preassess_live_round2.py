"""Second live-run defects: generated examples only, no customer data/network."""
import copy
import json
import subprocess
import types

import fitz
import pytest

from app import intake, main as m, models, preassess_context as pc, preassess_materials as pm
from app.preassess_sds import sections
from app.routers import preassess_edition as pe


@pytest.fixture(autouse=True)
def edition(monkeypatch):
    monkeypatch.setenv('GLHAC_EDITION', 'preassess')
    monkeypatch.setattr(intake.ai_local, 'provider', lambda: 'none')
    monkeypatch.setattr(intake.ai_local, 'llm_json', lambda *a, **k: {'error': 'LLM_UNAVAILABLE'})


@pytest.fixture
def case():
    with m.SessionLocal() as db:
        c = models.CaseApplication(org_id='org_demo', company_name='Synthetic bundle')
        db.add(c); db.commit()
        yield db, c


def document(case, text, names=(), fields=None, filename='bundle_MSDS.pdf'):
    db, c = case
    d = models.DocumentAsset(case_id=c.case_id, doc_type='coa_msds', filename=filename,
        text_full=text, fields={'material_names': list(names), **(fields or {})}, confidence=.9)
    db.add(d); db.commit()
    return d


def project(case):
    return pm.project(pe._intake_sources(*case, pe._documents(case[0], case[1].case_id)))


def sds(use, ingredients, product='Example', english=False):
    return ('1. Identification\nProduct name: ' + product + '\nRecommended use: ' + use +
            '\n2. Hazards identification\n3. Composition\n' + ingredients + '\n4. First-aid measures\n') if english else (
        '1. 화학제품과 회사에 관한 정보\n가. 제품명\n' + product +
        '\n나. 제품의 권고 용도와 사용상의 제한\n제품의 권고 용도\n' + use +
        '\n제품의 사용상의 제한\n자료없음\n2. 유해성·위험성\n3. 구성성분의 명칭 및 함유량\n' +
        ingredients + '\n4. 응급조치 요령\n')


@pytest.mark.parametrize('use', ['살충제', '방역용', '구서제', '살서제', '소독제', '살균제', 'insecticide', 'pesticide'])
def test_each_sds_has_its_own_purpose_and_composition(case, use):
    text = ('사업자등록증\n첨부자료\n' + sds('cosmetic skin cleanser', 'Glycerin\nWater', english=True) +
            sds(use, 'Fipronil\nWater') + sds('food ingredient', 'Sugar', english=True))
    d = document(case, text, ['Glycerin', 'Fipronil', 'Sugar', 'Water'])
    original = copy.deepcopy(d.fields)
    rows = {r['name']: r for r in project(case)['rows']}
    assert rows['Fipronil']['group'] == 'processing_aid'
    assert rows['Fipronil']['status'] == 'needs_confirmation'
    assert rows['Fipronil']['sources'][0]['usage_evidence'][0]['purpose']
    assert rows['Glycerin']['group'] == rows['Sugar']['group'] == 'product'
    assert rows['Water']['groups'] == ['product', 'processing_aid']
    assert d.fields == original
    check = pe._intake_check(*case, 'ko')
    assert all('Fipronil' not in str(a) for a in check['actions'])


@pytest.mark.parametrize('use', ['피부 살균제', '손소독제', '화장품 세정제', 'personal care pesticide lotion',
                                  'pesticide residue test', '잔류농약 시험'])
def test_personal_care_and_residue_exceptions(use):
    assert sections(sds(use, 'Chemical'))[0]['group'] == 'product'


def test_coa_boundary_and_unlocated_candidate_do_not_inherit_facility(case):
    text = sds('insecticide', 'Chemical A', english=True) + 'Certificate of Analysis\nIngredients: Chemical B\nPesticide residues: ND'
    d = document(case, text, ['Chemical A', 'Chemical B'])
    assert pm.source_group(d, 'Chemical A')[0] == 'processing_aid'
    assert pm.source_group(d, 'Chemical B')[0] == 'product'
    assert 'Chemical B' not in sections(text)[0]['composition']
    found = project(case)
    assert next(r for r in found['rows'] if r['name'] == 'Chemical B')['usage_review_required']
    assert all('Chemical B' not in str(a) for a in pe._intake_check(*case, 'ko')['actions'])


def test_wrapped_chemical_name_with_cas_column_keeps_its_sds_use(case):
    name = '5-Amino-1-(2,6-dichloro-4-trifluoromethylphenyl)-4-trifluoromethylsulfinyl-1H-pyrazole-3-carbonitrile'
    wrapped = ('5-Amino-1-(2,6-dichloro-4-\ntrifluoromethylphenyl)-4-\n'
               '       120068-37-3  0.05\ntrifluoromethylsulfinyl-1H-pyrazole-3-\ncarbonitrile')
    d = document(case, sds('식품 원료', 'Sugar') + sds('살충제', wrapped), [name])
    assert pm.source_group(d, name)[0] == 'processing_aid'


def test_single_sds_keeps_explicit_facility_filename_but_not_personal_care(case):
    d = document(case, sds('자료없음', 'Water'), ['Water'], filename='시설세척제_MSDS.pdf')
    assert pm.source_group(d, 'Water')[0] == 'processing_aid'
    d.text_full = sds('피부 세정제', 'Water')
    assert pm.source_group(d, 'Water')[0] == 'product'


HITS = {
    'ing.pork': ('Pork (swine)', 'haram'),
    'ing.blood_plasma': ('Blood plasma / hemoglobin', 'haram'),
    'ing.ethanol_beverage': ('Alcoholic beverage', 'haram'),
}


def hit(uid):
    name, status = HITS[uid]
    return dict(uid=uid, name=name, status=status, severity='high')


def test_explicit_negative_moves_only_same_document_uid_with_original_hit(case):
    text = '시험성적서\nPork-ID\n음성\nEthanol\n0.2 %'
    fields = {'_truncated': {'kind': 'pages', 'limit': 1, 'actual': 2},
              '_tail_screening': {'risk_hits': [hit('ing.pork')]},
              '_preassess_pdf_context': pc.pdf_evidence(text, 'PORK-ID.pdf')}
    d = document(case, text, fields=fields, filename='PORK-ID.pdf')
    other = document(case, 'Ingredients: pork', filename='second.pdf')
    original = copy.deepcopy(d.fields)
    found = project(case)
    assert not any(h['document_id'] == d.document_id and h.get('uid') == 'ing.pork' for h in found['risk_keywords'])
    assert any(h['document_id'] == other.document_id and h.get('uid') == 'ing.pork' for h in found['risk_keywords'])
    assert any(h['document_id'] == d.document_id and h.get('uid') == 'ing.ethanol' for h in found['risk_keywords'])
    negative, = [h for h in found['negative_declarations'] if h.get('uid') == 'ing.pork']
    assert negative['disposition'] == 'negative_confirmed'
    assert negative['original_hit']['uid'] == 'ing.pork' and '음성' in negative['evidence']
    assert d.fields == original


@pytest.mark.parametrize('tail', ['Pork-ID\nPositive', 'Ingredients: pork', 'Pork-ID\n확인중'])
def test_second_hit_or_unclear_result_survives_negative(case, tail):
    text = '시험결과\nPork-ID\nNegative\n\f시험결과\n' + tail
    document(case, text, fields={'_preassess_pdf_context': pc.pdf_evidence(text, 'PORK-ID.pdf'),
        '_truncated': {'kind': 'pages'}, '_tail_screening': {'risk_hits': [hit('ing.pork')]}})
    assert any(h.get('uid') == 'ing.pork' and h['needs_confirmation'] for h in project(case)['risk_keywords'])


def test_context_exclusions_cover_tail_without_erasing_real_ingredient(case):
    text = ('1. Identification\nRecommended use: disinfectant\n3. Composition\nEthanol\n'
            '11. Toxicological information\n혈장 단백질을 일으킴.\n'
            'Group 1 (in alcoholic beverages)\nProbability of MOD/SEV=0.000\n')
    fields = {'_truncated': {'kind': 'pages'}, '_tail_screening': {'risk_hits': [hit(uid) for uid in HITS]},
              '_preassess_pdf_context': pc.pdf_evidence(text, 'bundle_MSDS.pdf')}
    document(case, text[:85], fields=fields)
    found = project(case)
    assert not {h.get('uid') for h in found['risk_keywords']} & HITS.keys()
    assert 'ing.ethanol' in {h.get('uid') for h in found['risk_keywords']}
    assert set(HITS) <= {h['uid'] for h in found['context_exclusions']}
    assert all(h['evidence'] for h in found['context_exclusions'])


def test_unknown_legacy_tail_without_coverage_remains(case):
    document(case, 'prefix', fields={'_truncated': {'kind': 'pages'},
        '_tail_screening': {'risk_hits': [hit('ing.pork')]}, '_preassess_pdf_context': pc.pdf_evidence('prefix', 'bundle.pdf')})
    assert project(case)['risk_keywords'][0]['disposition'] == 'evidence_unavailable'


def test_report_after_safety_section_retains_its_result_risk():
    text = '11. Toxicological information\nBlood plasma\nCertificate of Analysis\nBlood plasma: Positive'
    contextual, excluded, _ = pc.prepare(text, 'coa_msds', 'bundle_MSDS.pdf')
    assert 'Blood plasma: Positive' in contextual and excluded
    result = 'Certificate of Analysis\nMedium: blood\nPesticide residues: ND'
    assert pc.prepare(result, 'coa_msds', 'report.pdf')[0] == result


@pytest.mark.parametrize('name', [
    '1,3-Benzenedicarboxylic acid polymer with 1,4-benzenedicarboxylic acid and 1,2-ethanediol',
    'Poly(ethylene terephthalate-isophthalate)', 'Poly(vinylidene dichloride)',
    'Copolymers of ethylene glycol and isophthalic acid with terephthalic acid',
    '말레인 산, 클로로에틸렌과 아세트산 비닐과의 중합체',
    'C.I. Pigment Blue 29', 'C.I. 색소 청색 29', 'Azo pigment', 'Copper phthalocyanine',
    'Benzenesulfonic acid, 4-chloro-2-(2-(4,5-dihydro-3-methyl-5-oxo-1-(3-sulfophenyl)-1H-pyrazol-4-yl)diazenyl)-5-methyl-, calcium salt (1:1)',
    '4-클로로-2-[5-하이드록시-3-메틸-1-(3-설포페닐)피라졸-4-일라조]-5-메틸벤젠 설포닉 산, 칼슘 솔트',
])
def test_packaging_chemical_full_names(name):
    row = {'name': name, 'original_names': [name], 'group': 'packaging'}
    assert pm.classify_row(row)[0] == 'low_risk'
    assert 'synthetic_or_mineral_packaging' not in pm.classify_row({**row, 'group': 'product'})[1]


@pytest.mark.parametrize('name', ['PEG sorbitan oleate', 'Poly(ethylene) animal fat coated',
    'C.I. Pigment Red 2 animal fat coated', 'Poly(stearate)', 'Poly(amide)', 'Poly(glycerol)',
    'Poly(tallow)', 'Poly(fatty acid)', 'Poly(ethylene) mixture', 'Unknown polymer',
    'PIGMENT', 'RED 122', 'BLUE 51', 'synthetic resin contains gelatin', 'not polyethylene',
    'C.I. Pigment carmine 4', 'my polymer product', 'Poly(ethylene) plus additive'])
def test_source_keywords_and_partial_names_keep_confirmation(name):
    assert pm.classify_row({'name': name, 'original_names': [name], 'group': 'packaging'})[0] == 'needs_confirmation'


def test_animal_or_conflicting_alias_precedes_packaging_chemical():
    row = {'name': 'C.I. Pigment Blue 29', 'original_names': ['C.I. Pigment Blue 29'], 'group': 'packaging'}
    assert pm.classify_row({**row, 'animal_source': True})[0] == 'needs_confirmation'
    assert pm.classify_row({**row, 'original_names': ['animal fat coated']})[0] == 'needs_confirmation'


@pytest.mark.parametrize('name,text,expected', [
    ('HACCP 인증서.pdf', 'Company: Example\nAddress: Example\nDate: 2026-01-01\n안전관리인증(HACCP) 적용인증서', 'quality_cert'),
    ('우유_품목제조보고서.pdf', '발급번호: TEST\n품목제조보고서\n제품명: 우유\n원재료명: 뒷장에 기재', 'coa_msds'),
    ('식초_품목제조보고서.pdf', '12. 11. 오후\n식품 · 식품첨가물 품목제조보고서\n제품명: 식초', 'coa_msds'),
    ('HACCP 인증서.pdf', '제출 목록\nHACCP 인증서 제출 필요', 'other'),
    ('품목제조보고서.pdf', '원문 판독 불가', 'other'),
    ('HACCP 신청서.pdf', '안전관리인증(HACCP) 적용인증서\n신청서', 'other'),
])
def test_source_title_does_not_depend_on_ai_type(monkeypatch, name, text, expected):
    monkeypatch.setattr(intake.ai_local, 'provider', lambda: 'openai')
    monkeypatch.setattr(intake.ai_local, 'llm_json', lambda *a, **k: {'doc_type': 'other', 'confidence': .9, 'fields': {}})
    assert intake.classify(name, text)['doc_type'] == expected


def test_origin_previous_number_and_current_cancellation():
    header = 'Certificate No.\n12345678901234\nCERTIFICATE OF ORIGIN\n5. Remarks\n'
    previous = header + 'Certificate No. 98765432109876 Dated NOV 11, 2024 is cancelled'
    assert not intake.certificate_invalid_marker('시험성적서.pdf', previous)
    assert intake.certificate_invalid_marker('시험성적서.pdf', previous.replace('98765432109876','12345678901234'))
    assert intake.certificate_invalid_marker('시험성적서.pdf', 'CERTIFICATE OF ORIGIN\nStatus: cancelled')
    assert not intake.certificate_invalid_marker('시험성적서.pdf', previous.replace('Certificate No.\n12345678901234', '12345678901234\nCertificate No.'))


def test_manufacturing_page_boundary_stops_footer_and_unclear_ocr_stays_staff(case):
    from app.manufacturing_report import parse
    text = ('품목제조보고서\n원재료명 및 배합비율\n뒤쪽에 기재\n용도 용법 뒷장에 기재\n'
            '\f\n88 unrelated garbage\n\f\n원재료명 및 배합비율\n1 | 원유[세균수 71% 1급4] | 100%')
    report = parse(text)
    assert len(report['ingredients']) == 1
    result = intake.classify('우유_품목제조보고서.pdf', text)
    assert result['doc_type'] == 'coa_msds'
    assert not result['fields']['material_names']
    assert result['fields']['_scope_pending'][0]['evidence']
    document(case, text, fields=result['fields'], filename='우유_품목제조보고서.pdf')
    assert project(case)['suspects']
    assert all('71%' not in str(a) for a in pe._intake_check(*case, 'ko')['actions'])


def test_context_metadata_and_negative_proof_are_staff_only(case):
    text = sds('살충제', 'Fipronil')
    fields = {'_sds_sections': sections(text), '_preassess_pdf_context': pc.pdf_evidence(text, 'MSDS.pdf'),
              '_ocr_rotations': [{'page': 1, 'degrees': 90}], 'measurements': {'lead_ppm': 8}}
    nested = {'fields': fields, 'history': [fields]}
    original = copy.deepcopy(nested)
    assert m._document_visible_fields(nested, 'admin') == original
    assert m._document_visible_fields(nested, 'applicant') == {
        'fields': {'measurements': {'lead_ppm': 8}}, 'history': [{'measurements': {'lead_ppm': 8}}]}
    assert nested == original


def test_pdf_tail_sections_and_context_are_available_without_expanding_ocr_limit(monkeypatch):
    monkeypatch.setattr(intake, 'PDF_MAX_PAGES', 1)
    with fitz.open() as pdf:
        for text in ['Cover sheet with no purpose or composition', sds('insecticide', 'Fipronil', english=True),
                     '11. Toxicological information\nProbability of MOD/SEV=0.000\nBlood plasma']:
            pdf.new_page().insert_text((30, 30), text)
        raw = pdf.tobytes()
    parsed = intake.parse_file('bundle_MSDS.pdf', raw)
    assert 'Fipronil' not in str(parsed)
    assert parsed.parse_fields['_truncated']['kind'] == 'pages'
    assert parsed.parse_fields['_sds_sections'][0]['group'] == 'processing_aid'
    context = parsed.parse_fields['_preassess_pdf_context']
    assert 'ing.pork' in context['covered_uids']
    assert not context['risk_hits']
    assert context['context_exclusions']


def test_report_rotates_only_until_title_evidence(monkeypatch):
    with fitz.open() as pdf:
        pdf.new_page(width=800, height=600)
        raw = pdf.tobytes()
    calls = []
    def ocr(*args):
        calls.append(1)
        return intake._ParsedText('품목제조보고서\n제품명: 우유' if len(calls) == 2 else 'rotated illegible text')
    monkeypatch.setattr(intake, '_ocr_bytes', ocr)
    parsed = intake.parse_file('우유_품목제조보고서.pdf', raw)
    assert len(calls) == 2 and parsed.parse_fields['_ocr_rotations'] == [{'page': 1, 'degrees': 90}]
    assert intake.classify('우유_품목제조보고서.pdf', parsed)['doc_type'] == 'coa_msds'


@pytest.fixture
def main_reference():
    module = types.ModuleType('app.round2_main_reference')
    module.__package__ = 'app'
    exec(compile(subprocess.check_output(['git','show','10b43a8:app/intake.py'], text=True), '10b43a8', 'exec'), module.__dict__)
    return module


@pytest.mark.parametrize('provider', ['none', 'openai'])
def test_main_off_matches_10b43a8_for_changed_classification_and_measurements(monkeypatch, main_reference, provider):
    monkeypatch.delenv('GLHAC_EDITION', raising=False)
    monkeypatch.setattr(intake.ai_local, 'provider', lambda: provider)
    monkeypatch.setattr(intake.ai_local, 'llm_json', lambda *a, **k: (
        {'doc_type':'other','confidence':.85,'fields':{}} if provider=='openai' else {'error':'LLM_UNAVAILABLE'}))
    for name,text in [('HACCP 인증서.pdf','안전관리인증(HACCP) 적용인증서'),
                      ('품목제조보고서.pdf','식품 · 식품첨가물 품목제조보고서\n제품명: Example'),
                      ('시험성적서.pdf','Pork-ID\nNegative\nEthanol: 2.5 %'),
                      ('MSDS.pdf',sds('insecticide','Fipronil',english=True))]:
        assert intake.classify(name,text) == main_reference.classify(name,text)
        actual, expected = {}, {}
        assert intake.extract_measurements(text, actual) == main_reference.extract_measurements(text, expected)
        assert actual == expected
    with fitz.open() as pdf:
        pdf.new_page().insert_text((20,20),'Safety data sheet\nProbability of MOD/SEV=0.000')
        raw=pdf.tobytes()
    actual, expected = intake.parse_file('MSDS.pdf',raw),main_reference.parse_file('MSDS.pdf',raw)
    assert str(actual)==str(expected) and actual.parse_fields == expected.parse_fields
    old_reference = 'Certificate No.\n12345678901234\nCERTIFICATE OF ORIGIN\n5. Remarks\nCertificate No.98765432109876 Dated 2024 is cancelled'
    assert intake.certificate_invalid_marker('report.pdf',old_reference) == main_reference.certificate_invalid_marker('report.pdf',old_reference)


def test_sds_ocr_layout_is_supplementary_and_legacy_measurements_survive(monkeypatch, main_reference):
    with fitz.open() as pdf:
        pdf.new_page()
        raw = pdf.tobytes()
    lines = ['Safety data sheet', '11. Toxicological information', 'Arsenic: unknown', 'Blood plasma']
    def ocr(data, ext, sink=None):
        if sink is not None:
            sink.extend({'text': line, 'confidence': 1} for line in lines)
        return intake._ParsedText(' '.join(lines))
    monkeypatch.setattr(intake, '_ocr_bytes', ocr)
    monkeypatch.setattr(main_reference, '_ocr_bytes', ocr)
    actual = intake.parse_file('MSDS.pdf', raw)
    expected = main_reference.parse_file('MSDS.pdf', raw)
    assert str(actual) == str(expected) == ' '.join(lines) + '\f\n'
    assert intake.extract_measurements(actual) == main_reference.extract_measurements(expected)
    assert actual.parse_fields['_preassess_pdf_context']['context_exclusions']
