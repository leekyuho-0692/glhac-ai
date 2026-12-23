"""Review fix regressions: synthetic evidence, no external services or source writes."""
import copy
import json
import subprocess
import threading
import types
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import date

import pytest
from fastapi import BackgroundTasks

from app import cert_verify, intake, main as m, models, preassess_context as pc, preassess_materials as pm
from app.manufacturing_report import parse as parse_report
from app.routers import preassess_edition as pe

_DELIVER_NOTICE = pe._deliver_intake_notice


@pytest.fixture(autouse=True)
def edition_contract(monkeypatch):
    # These regression scenarios exercise the dedicated edition; OFF cases
    # explicitly remove/override this switch and compare the reference commit.
    monkeypatch.setenv('GLHAC_EDITION', 'preassess')


@pytest.fixture
def case(monkeypatch):
    monkeypatch.setenv('GLHAC_EDITION', 'preassess')
    monkeypatch.setenv('GLHAC_PE_REVIEWER', 'admin')
    monkeypatch.setattr(intake.ai_local, 'provider', lambda: 'none')
    monkeypatch.setattr(intake.ai_local, 'llm_json', lambda *a, **k: {'error': 'LLM_UNAVAILABLE'})
    monkeypatch.setattr(pe, '_deliver_intake_notice', lambda *a: None)
    with m.SessionLocal() as db:
        oid = uuid.uuid4().hex
        db.add(models.Org(org_id=oid, name='Example')); db.flush()
        c = models.CaseApplication(org_id=oid, company_name='Example')
        db.add(c); db.commit()
        yield db, c


def doc(case, text='', fields=None, name='source.pdf', kind='coa_msds', **kw):
    db, c = case
    d = models.DocumentAsset(case_id=c.case_id, filename=name, doc_type=kind, text_full=text,
                             confidence=.99, fields=fields or {}, **kw)
    db.add(d); db.commit()
    return d


def project(case):
    return pm.project(pe._intake_sources(*case, pe._documents(case[0], case[1].case_id)))


@pytest.mark.parametrize('text,key,value,verdict', [
    ('납: 0.05 ppm (기준: 1.0 ppm 이하)', 'lead_ppm', .05, 'pass'),
    ('Lead: 0.05 ppm (Limit: max 1.0 ppm)', 'lead_ppm', .05, 'pass'),
    ('Lead: ND (Detection limit: 0.01 ppm)', 'lead_ppm', .01, 'pass'),
    ('에탄올: 2.5% (기준: 0.5% 이하)', 'ethanol_pct', 2.5, 'fail'),
    ('Alcohol: 1.5% v/v (as ethanol)', 'ethanol_pct', 1.5, 'fail'),
    ('에탄올: 2.0% (Ethanol)', 'ethanol_pct', 2, 'fail'),
    ('Ethanol: 0.2% (sample solution)', 'ethanol_pct', .2, 'pass'),
])
def test_b1_gemini_examples_survive_storage(case, text, key, value, verdict):
    fields = {}; intake._measurement_fields(fields, text)
    assert fields['measurements'][key] == value
    d = doc(case, text, fields)
    m._apply_document_measurements(*case, d); case[0].commit()
    rows = case[0].query(models.MaterialMeasurement).filter_by(document_id=d.document_id, param_key=key).all()
    assert len(rows) == 1
    assert rows[0].value == value and rows[0].verdict == 'review'
    assert json.loads(rows[0].note)['measurement_meta']['previous_verdict'] == verdict
    if '(기준:' in text or '(Limit:' in text:
        assert fields['measurements_meta'][key]['limit'] in (.5, 1)


@pytest.mark.parametrize('text,key,value,verdict', [
    ('Lead | 0.05 ppm (Limit max 1.0 ppm)', 'lead_ppm', .05, 'pass'),
    ('Lead | ND (Detection limit: 0.01 ppm)', 'lead_ppm', .01, 'pass'),
    ('에탄올 | 2.5% (기준: 0.5% 이하)', 'ethanol_pct', 2.5, 'fail'),
])
def test_b1_results_column_with_parenthetical_reference(case, text, key, value, verdict):
    text = 'Parameter | Result\n' + text
    fields = {}; intake._measurement_fields(fields, text)
    d = doc(case, text, fields)
    m._apply_document_measurements(*case, d); case[0].commit()
    row = case[0].query(models.MaterialMeasurement).filter_by(document_id=d.document_id, param_key=key).one()
    assert row.value == value and row.verdict == 'review'
    assert json.loads(row.note)['measurement_meta']['previous_verdict'] == verdict
    if 'Detection limit' not in text:
        assert fields['measurements_meta'][key]['limit'] in (.5, 1)


@pytest.mark.parametrize('text', ['Lead | Limit: 1.0 ppm | Result: 0.05 ppm',
                                'Parameter | Specification | Result\nLead | ≤1.0 ppm | 0.05 ppm'])
def test_b1_reference_column_before_result_is_retained_as_limit(text):
    meta = {}
    assert intake.extract_measurements(text, meta)['lead_ppm'] == .05
    assert meta['lead_ppm']['limit'] == 1.0


def test_b1_reference_limits_stay_with_their_analyte_in_a_shared_row():
    text = 'Lead | Limit: 1.0 ppm | Result: 0.05 ppm; Mercury | Limit: 0.1 ppm | Result: 0.02 ppm'
    meta = {}
    assert intake.extract_measurements(text, meta) == {'lead_ppm': .05, 'mercury_ppm': .02}
    assert meta['lead_ppm']['limit'] == 1.0
    assert meta['mercury_ppm']['limit'] == .1


@pytest.mark.parametrize('key,value,text', [
    ('ethanol_pct', 2.5, '에탄올 | 시험방법: GC-FID | 결과 2.50 % v/v'),
    ('ethanol_pct', 2.5, 'Alcohol\n시험방법: GC-FID\nResult: 25000 ppm'),
    ('pork_dna', 1, 'Porcine DNA | 시험방법: PCR (laboratory column) | 1.0'),
    ('pork_dna', 1, 'Porcine DNA | 시험방법: PCR (laboratory column) | Detected'),
    ('lead_ppm', .05, 'Lead | ICP-MS | 0,050 mg / kg'),
])
def test_b1_full_page_evidence_does_not_require_regex_reextraction(case, key, value, text):
    full = ('Introduction\n' * 2000) + '\f' + text
    d = doc(case, full, {'measurements': {key: value}, 'measurements_meta': {key: {'in_source': False, 'evidence': 'stale excerpt'}}},
            text_excerpt='Introduction')
    m._apply_document_measurements(*case, d); case[0].commit()
    rows = case[0].query(models.MaterialMeasurement).filter_by(document_id=d.document_id).all()
    assert any(row.value == value and row.verdict == 'review' for row in rows)
    assert pe._build_draft(*case, [d])['recommendation'] == ('ready' if key == 'lead_ppm' else 'supplement')


@pytest.mark.parametrize('key,value', [('ethanol_pct', 2.5), ('pork_dna', 1)])
def test_b1_ungrounded_halal_values_and_previous_fail_visible(case, key, value):
    d = doc(case, 'Unreadable results', {'measurements': {key: value}})
    for _ in range(2):
        m._apply_document_measurements(*case, d); case[0].commit()
    row = case[0].query(models.MaterialMeasurement).filter_by(document_id=d.document_id).one()
    assert row.value == value and row.verdict == 'review'
    meta = json.loads(row.note)['measurement_meta']
    assert meta['source_review'] == '원문 근거 미확인' and meta['previous_verdict'] == 'fail'
    assert d.fields['measurements'][key] == value
    grounds = pe._build_draft(*case, [d])['grounds']
    assert any('원문 근거 미확인' in g['text'] and 'fail' in g['text'] and str(value) in g['text'] for g in grounds)


def test_b1_reprocessing_unclear_pork_keeps_previous_fail_value(case):
    d = doc(case, 'Porcine DNA: Detected', {'measurements': {'pork_dna': 1}})
    m._apply_document_measurements(*case, d); case[0].commit()
    for _ in range(2):
        d.text_full = 'Porcine DNA: see attached'
        d.fields = {'measurements': {'pork_dna_unclear': True}}
        m._apply_document_measurements(*case, d); case[0].commit()
        rows = case[0].query(models.MaterialMeasurement).filter_by(document_id=d.document_id).all()
        assert any(row.value == 1 and row.verdict == 'review' and
                   json.loads(row.note)['measurement_meta']['previous_verdict'] == 'fail' for row in rows)


@pytest.mark.parametrize('medium', ['3 % Acetic acid', '10 % Ethanol', '3 % 시험용액', '3 % 용출 simulant'])
def test_b1_simulant_concentration_never_becomes_a_metal_value(case, medium):
    text = 'Arsenic\n' + medium + '\n10 days at 40 C\nND'
    assert intake.extract_measurements(text).get('arsenic_ppm') is None
    assert intake.extract_measurements('Arsenic | ' + medium + ' | ND').get('arsenic_ppm') is None
    d = doc(case, text, {'measurements': {'arsenic_ppm': 30000}})
    m._apply_document_measurements(*case, d); case[0].commit()
    rows = case[0].query(models.MaterialMeasurement).filter_by(document_id=d.document_id).all()
    assert any(row.value == 30000 and row.verdict == 'review' for row in rows)


@pytest.mark.parametrize('text,expected', [
    ('Berlaku sampai dengan 28 September 2021', '2021-09-28'),
    ('유효기간(Expiry Date): 2021-08-31', '2021-08-31'),
    ('Cert No | Expiry Date\nHQ-1 | 2021-08-31', '2021-08-31'),
    ('Issue Date | Expiry Date\n2020-01-01 | 2021-08-31', '2021-08-31'),
    ('Expiry Date | Issue Date\n2021-08-31 | 2020-01-01', '2021-08-31'),
    ('Valid thru (유효기간): 31/08/2021', '2021-08-31'),
    ('Date of Expiry: 31-Aug-2021', '2021-08-31'),
    ('Valid through: August 31, 2021', '2021-08-31'),
    ('Valid until: 08/31/2021', '2021-08-31'),
    ('Certificate No.: PR-KH/QR260720144457 Issue Date: 20-Jul-2026 Current Cycle Start Date: 31-Jul-2023 Expiry Date: 28-Sep-2026', '2026-09-28'),
])
def test_b2_date_recovery_and_existing_ai_preservation(text, expected):
    for current in (None, '2099-01-01', expected):
        fields = {'expiry_date': current, '_field_meta': {'expiry_date': {'source': 'ai', 'evidence': 'original'}}}
        old_meta = copy.deepcopy(fields['_field_meta']['expiry_date'])
        intake._supplement_halal_fields(fields, text)
        assert fields['expiry_date'] == expected
        assert intake._field_value_grounded('expiry_date', expected, text, doc_type='halal_certificate')
        if current == expected:
            assert fields['_field_meta']['expiry_date'] == old_meta
        assert 'expired' not in cert_verify.certificate_evidence_issues({'doc_type': 'halal_certificate', 'fields': fields, 'text': text}, date(2026, 12, 11))


@pytest.mark.parametrize('text', ['Expiry Date: unreadable\nIssue Date: 2020-01-01',
                                'Expiry Date: 2021-08-31\nValid until: 2022-08-31'])
def test_b2_ambiguous_or_missing_candidates_keep_existing_values(text):
    empty = {}; intake._supplement_halal_fields(empty, text)
    assert not empty.get('expiry_date')
    fields = {'expiry_date': '2021-08-31'}
    intake._supplement_halal_fields(fields, text)
    assert fields['expiry_date'] == '2021-08-31'


@pytest.mark.parametrize('value', ['2021-08-31', '31-Aug-2021', '2021년 8월 31일'])
def test_b2_grounded_existing_dates_survive_without_a_recognized_label(value):
    fields = {'expiry_date': value, '_field_meta': {'expiry_date': {'source': 'ai'}}}
    source = 'Certificate validity details / August 31, 2021'
    intake._supplement_halal_fields(fields, source)
    assert fields['expiry_date'] == value and fields['_field_meta']['expiry_date'] == {'source': 'ai'}
    assert 'expired' not in cert_verify.certificate_evidence_issues({'doc_type': 'halal_certificate', 'fields': fields, 'text': source}, date(2026, 12, 11))


@pytest.mark.parametrize('text', ['Certificate of Analysis\nPesticide residue: ND\nFipronil: ND',
                                'Certificate of Analysis\n3. Composition\nFipronil: ND\nRecommended use: disinfectant'])
def test_b3a_residue_testing_is_not_processing_aid(case, text):
    doc(case, text, {'material_names': ['Collagen']}, name='pesticide_residue_coa.pdf')
    row, = project(case)['rows']
    assert row['group'] == 'product'
    assert any(a['code'] == 'material_evidence' for a in pe._intake_check(*case, 'ko')['actions'])


@pytest.mark.parametrize('name,text,fields', [
    ('disinfectant_MSDS.pdf', '', {}), ('source.pdf', 'Disinfectant\nSafety Data Sheet', {}),
    ('source.pdf', '1. Identification\nRecommended use: cleaning\n2. Hazards', {}),
    ('source.pdf', '1. 화학제품과 회사\n용도(Recommended use): 소독제\n2. 유해성', {}),
    ('source.pdf', 'Safety Data Sheet', {'product_name': '소독 세정제'}),
])
def test_b3a_purpose_sources_allow_processing_aid(case, name, text, fields):
    d = doc(case, text, fields, name=name)
    assert pm.source_group(d)[0] == 'processing_aid'


# Gemini 2차 재검수 차단급 1: 본문·제품명의 일반 단어(세척·세정·소독)는 식품·화장품
# 이름이나 조리 지시일 수 있다. MSDS가 아니면 시설 약품으로 보내지 않는다.
@pytest.mark.parametrize('name,text,fields', [
    ('source.pdf', '', {'product_name': '피부 세정제'}),
    ('source.pdf', '제품명: 세척사과\n원재료명: 사과 100%', {}),
    ('source.pdf', '품목제조보고서\n1 | 원유 | 80% | 2 | 젤라틴 | 20%\n용도·용법 : 세척 후 가열조리', {}),
    ('세척사과_시험성적서.pdf', '시험성적서\n에탄올: 2.5%', {}),
    ('피부세정제_CoA.pdf', 'Certificate of Analysis\nLead: 5.0 ppm', {}),
    ('잔류살충제_시험성적서.pdf', '잔류 살충제 시험성적서\nFipronil: ND', {}),
])
def test_b3a_generic_words_outside_sds_stay_product(case, name, text, fields):
    d = doc(case, text, fields, name=name)
    assert pm.source_group(d)[0] == 'product'


# 차단급 2: 문서 성격은 본문 참조 문장으로 뒤집히지 않는다.
def test_reference_lines_do_not_switch_document_type():
    from app import measurement_context as mc
    sds = 'Safety Data Sheet\n3. Composition\n근거자료: 자체 시험성적서\nEthanol: 95%\n'
    rows = mc.lines(sds, filename='향료_MSDS.pdf')
    assert next(r for r in rows if 'Ethanol' in r['evidence'])['reason'] == 'msds_composition'
    coa = 'Certificate of Analysis\n안전정보: MSDS 참조\nSee SDS\nEthanol: 2.5%\n'
    rows = mc.lines(coa, filename='product_CoA.pdf')
    row = next(r for r in rows if 'Ethanol' in r['evidence'])
    assert row['reason'] is None and row['test_result']


def test_report_keeps_cod_water_parameter_and_coa_ethanol_fail():
    fields = {}
    intake._measurement_fields(fields, 'Certificate of Analysis\nCOD: 12 mg/L\nEthanol: 2.5%', filename='water_CoA.pdf')
    assert fields['measurements']['ethanol_pct'] == 2.5


# 차단급 3: 단위가 별도 열·표 머리글에 있어도 원문 근거로 인정한다.
@pytest.mark.parametrize('observation,text', [
    ({'value': 0.05, 'source_unit': 'ppb'}, '시험항목 | 단위 | 결과\n납 | ppb | 50'),
    ({'value': 2.5}, '항목 | 단위 | 결과\n에탄올 | ppm | 25000'),
    ({'value': 0.05}, 'Parameter | Result (ppb)\nLead | 50'),
])
def test_measurement_grounding_uses_unit_columns(observation, text):
    key = 'ethanol_pct' if '에탄올' in text else 'lead_ppm'
    assert intake.measurement_in_source(key, observation, text)


@pytest.mark.parametrize('name', ['Polyethylene', 'LLDPE UL814', 'PET', 'PVC', 'PVDC', 'Polyolefine',
                                'Titanium dioxide', 'Calcium carbonate', '산화철', 'Aluminium', 'AL(20)', 'Kraft paper', 'MEK', '초산에틸'])
def test_b3b_complete_packaging_allowlist(case, name):
    doc(case, fields={'material_names': [name]}, name='포장재.pdf')
    assert project(case)['rows'][0]['status'] == 'low_risk'
    mail = pe._intake_mail(case[1].case_id, pe._intake_check(*case, 'ko'))[1]
    assert '공급사 원료 기원' not in mail


@pytest.mark.parametrize('name', ['Polyethylene glycol sorbitan monooleate', '폴리에틸렌글리콜 지방산에스테르',
    'Chitosan polymer', 'Paper coated with animal fat', 'PE + EBS', 'Polysorbate 80', 'Sodium palmitate',
    'Beeswax', '밀랍', '레시틴', 'Bone powder', 'Oleate', 'Tallow'])
def test_b3b_packaging_origin_and_ontology_risks_survive(case, name):
    doc(case, fields={'material_names': [name]}, name='포장재.pdf')
    assert project(case)['rows'][0]['needs_confirmation']
    assert any(a.get('evidence_type') == 'origin_declaration' for a in pe._intake_check(*case, 'ko')['actions'])


def test_b3c_duplicate_union_quality_and_all_uses(case):
    bad = doc(case, 'Water', {'_ocr_error': 'timeout', 'material_names': ['Water']}, name='세정제.pdf', kind='other', file_hash='same')
    good = doc(case, 'Ingredients: Collagen', {'material_names': ['Collagen']}, name='원재료.pdf', file_hash='same')
    third = doc(case, 'Ingredients: Lard', {'material_names': ['Lard']}, name='copy.pdf', file_hash='same')
    db, c = case
    db.add(models.MaterialMeasurement(case_id=c.case_id, document_id=bad.document_id, param_key='ethanol_pct', value=95, verdict='fail'))
    db.commit()
    sources = pe._intake_sources(*case, [bad, good, third])
    assert sources['docs'][0].document_id == good.document_id
    assert len(sources['docs']) == 1 and len(sources['duplicates']) == 2
    result = pm.project(sources)
    assert {'Water', 'Collagen', 'Lard'} == {r['name'] for r in result['rows']}
    assert all(r['groups'] == ['product', 'processing_aid'] for r in result['rows'])
    assert {'Collagen', 'Lard'} <= {h['name'] for h in result['risk_keywords']}
    draft = pe._build_draft(*case, [bad, good, third])
    assert draft['recommendation'] == 'supplement' and len(draft['document_ids']) == 1
    assert any(g['code'] == 'HALAL_MEASUREMENT_SOURCE_REVIEW' and g['filename'] == '세정제.pdf'
               for g in draft['grounds'])
    assert any(a['code'] == 'material_evidence' for a in pe._intake_check(*case, 'ko')['actions'])


def test_b3c_duplicate_measurement_values_are_a_union(case):
    docs = [doc(case, 'Ethanol: 0.1%\nEthanol: 2.5%', {'measurements': {'ethanol_pct': value}},
                name=f'copy-{index}.pdf', file_hash='same') for index, value in enumerate((.1, 2.5, 2.5))]
    merged, _ = pe._unique_documents(docs)
    assert merged[0].fields['measurements']['ethanol_pct'] == 2.5
    assert {o['value'] for o in merged[0].fields['measurements_meta']['ethanol_pct']['observations']} == {.1, 2.5}
    assert len(merged[0].fields['measurements_meta']['ethanol_pct']['observations']) == 2


def test_b3c_legacy_risk_from_two_copies_is_counted_once(case):
    for index in range(2):
        doc(case, 'Unreadable saved source', {'_tail_screening': {'risk_hits': [{
            'uid': 'ing.collagen', 'name': 'Collagen', 'status': 'mushbooh', 'severity': 'high',
            'document_id': f'old-copy-{index}'}]}}, name=f'copy-{index}.pdf', file_hash='same')
    risks = project(case)['risk_keywords']
    assert len(risks) == 1 and risks[0]['name'] == 'Collagen' and risks[0]['needs_confirmation']


def test_b3d_manufacturer_rows_and_certificate_linkage(case):
    doc(case, fields={'_sheet_forms': [{'form': 5, 'sheet': 'Form.5', 'materials': [
        {'row': 2, 'names': ['Special material'], 'manufacturer': 'Maker A'},
        {'row': 3, 'names': ['Special material'], 'manufacturer': 'Maker B'}]}]}, kind='material_list')
    doc(case, 'Manufacturer: Maker A\nProducts:\nSpecial material',
        {'cert_no': 'HQ-12345678', 'issuer': 'MUI', 'manufacturer': 'Maker A'}, kind='halal_certificate')
    rows = project(case)['rows']
    assert len(rows) == 2
    assert {r['manufacturer']: r['certificate_linked'] for r in rows} == {'Maker A': True, 'Maker B': False}
    assert any(a['code'] == 'material_evidence' for a in pe._intake_check(*case, 'ko')['actions'])
    action = next(a for a in pe._intake_check(*case, 'ko')['actions'] if a['code'] == 'material_evidence')
    assert 'Maker B' in action['text'] and 'Maker A' not in action['text']


def test_b3d_supplier_only_differences_and_same_maker_repeats(case):
    doc(case, fields={'_sheet_forms': [{'form': 5, 'sheet': 'Form.5', 'materials': [
        {'row': 2, 'names': ['Collagen'], 'supplier': 'Supplier A'},
        {'row': 3, 'names': ['Collagen'], 'supplier': 'Supplier B'},
        {'row': 4, 'names': ['Collagen'], 'supplier': 'Supplier A'}]}]}, kind='material_list')
    rows = project(case)['rows']
    assert len(rows) == 2
    assert {r['supplier']: len(r['sources']) for r in rows} == {'Supplier A': 2, 'Supplier B': 1}


def test_b3d_unlisted_alias_cannot_hide_lard(case):
    doc(case, fields={'_sheet_forms': [{'form': 5, 'sheet': 'Form.5', 'materials': [
        {'row': 2, 'names': ['Polyethylene', 'Lard']}, {'row': 3, 'names': ['Polyethylene']}]}]}, name='포장재.xlsx', kind='material_list')
    rows = project(case)['rows']
    lard = next(r for r in rows if r['name'] == 'Lard')
    assert lard['needs_confirmation'] and lard['original_names'] == ['Lard']
    assert all('Lard' not in r['original_names'] for r in rows if r is not lard)


def test_b3e_product_named_ingredient_stays_and_blocked_stays(case):
    doc(case, fields={'_sheet_forms': [{'form': 5, 'sheet': 'Form.5', 'materials': [{'row': 2, 'names': ['Lard']}],
                                       'products': [{'names': ['Lard']}]}]}, kind='material_list')
    db, c = case
    db.add(models.Material(case_id=c.case_id, name='Lard', screen_result='BLOCK', source='animal')); db.commit()
    row, = project(case)['rows']
    assert row['blocked'] and row['own_product'] and 'product_material_conflict' in row['risk_reasons']
    assert pe._build_draft(*case, pe._documents(db, c.case_id))['recommendation'] == 'supplement'
    assert not any(a['code'] == 'material_evidence' for a in pe._intake_check(*case, 'ko')['actions'])


def test_b3e_old_product_role_flag_does_not_hide_a_form5_row(case):
    doc(case, fields={'_material_pending': [{'value': 'Kefir', 'sheet': 'Form.5', 'row': 2,
                                           'suspect': 'product_material_conflict'}],
                      '_sheet_forms': [{'form': 5, 'sheet': 'Form.5', 'materials': [{'row': 2, 'names': ['Kefir']}],
                                        'products': [{'names': ['Kefir']}]}]}, kind='material_list')
    row, = project(case)['rows']
    assert row['own_product'] and row['name'] == 'Kefir'


def test_b3f_both_columns_unnumbered_and_header_exact_match():
    text = ('품목제조보고서\n원재료명 또는 성분명 및 배합비율\n'
            '1 | 원유 | 80% | 2 | 젤라틴 | 5%\n비타민제제(영양강화용도) | 5%\n냉동보관 원료 | 10%\n'
            '용도\n원재료가 아닌 설명')
    report = parse_report(text)
    assert [i['name'] for i in report['ingredients']] == ['원유', '젤라틴', '비타민제제(영양강화용도)', '냉동보관 원료']
    assert report['composition_read']


@pytest.mark.parametrize('rows', ['1 | 원유 | 90%\n3 | 젤라틴 | 10%', '1 | 원유 | 90%\n2 | [판독불가',
                                 '1 | 원유 | 90%\n2 | 용도 | 젤라틴 | 10%'])
def test_b3f_unread_or_missing_rows_require_staff(case, rows):
    text = '품목제조보고서\n원재료명 또는 성분명\n' + rows
    report = parse_report(text)
    assert not report['composition_read'] and report['unread_rows']
    d = doc(case, text, {'_manufacturing_report': report})
    assert 'MANUFACTURING_COMPOSITION_UNREAD' in {g['code'] for g in pe._build_draft(*case, [d])['grounds']}


def test_b3f_empty_structural_parser_falls_back_to_ai(case, monkeypatch):
    text = '품목제조보고서\n제품명 젤라틴\n원재료명 또는 성분명\n뒤쪽에 기재'
    assert intake._form_or_photo('report.pdf', text) is None
    calls = []
    monkeypatch.setattr(intake.ai_local, 'provider', lambda: 'openai')
    def llm(*args, **kwargs):
        calls.append(True)
        return {'doc_type': 'coa_msds', 'confidence': .8, 'fields': {'material_names': ['젤라틴']}}
    monkeypatch.setattr(intake.ai_local, 'llm_json', llm)
    result = intake.classify('report.pdf', text)
    assert calls and result['fields']['material_names'] == ['젤라틴']
    assert not result['fields']['_manufacturing_report']['composition_read']


def test_b3f_ambiguous_footer_remains_unread_evidence_not_an_ingredient():
    text = ('품목제조보고서\n원재료명 또는 성분명 및 배합비율\n1 | 원유 | 95%\n젤라틴\n'
            '용도 용법 설명 일부 판독\n발급번호: EXAMPLE\n종이+폴리에틸렌(포장)\n')
    report = parse_report(text)
    assert [i['name'] for i in report['ingredients']] == ['원유', '젤라틴']
    assert not report['composition_read'] and len(report['unread_rows']) == 3


def test_b3f_declared_row_count_cannot_silently_truncate():
    report = parse_report('품목제조보고서\n원재료명 및 함량 (총 3종)\n1 | 원유 | 95%\n2 | 젤라틴 | 5%\n용도')
    assert not report['composition_read']
    assert any(r['reason'] == 'row_count_mismatch' for r in report['unread_rows'])


@pytest.mark.parametrize('header', ['원재료명', '원재료명 및 함량', '전성분', '성분명', 'Ingredients', 'Komposisi', 'Bahan'])
def test_b3g_ingredient_headers_end_exclusions(header):
    text = '영양성분표\n콜레스테롤 10 mg\n' + header + '\n콜레스테롤\nCheese'
    prepared, exclusions, _ = pc.prepare(text, 'other', 'catalogue.pdf')
    assert '콜레스테롤\nCheese' in prepared
    assert sum(e['reason'] == 'nutrition_label' for e in exclusions) == 1


@pytest.mark.parametrize('title', ['6. 누출 사고 시 대처방법', '6 Accidental release measures'])
def test_m4_sixth_msds_section_ends_safety_exclusion(title):
    prepared, excluded, _ = pc.prepare('5. Fire fighting\nBlood\n' + title + '\nBlood', 'coa_msds', 'msds.pdf')
    assert prepared.count('Blood') == 1 and excluded


@pytest.mark.parametrize('titles', [
    ['화학제품과 회사에 관한 정보', '유해성 위험성', '구성성분의 명칭 및 함유량', '응급조치 요령',
     '폭발 화재시 대처방법', '누출 사고 시 대처방법', '취급 및 저장방법', '노출방지 및 개인보호구',
     '물리화학적 특성', '안정성 및 반응성', '독성에 관한 정보', '환경에 미치는 영향', '폐기시 주의사항',
     '운송에 필요한 정보', '법적규제 현황', '그 밖의 참고사항'],
    ['Chemical product identification', 'Hazards identification', 'Composition', 'First aid', 'Fire fighting',
     'Accidental release measures', 'Handling and storage', 'Exposure controls', 'Physical properties',
     'Stability and reactivity', 'Toxicological information', 'Ecological information', 'Disposal considerations',
     'Transport information', 'Regulatory information', 'Other information']])
def test_m4_all_msds_section_headings(titles):
    assert all(pc._SECTION.match(f'{number}. {title}') for number, title in enumerate(titles, 1))


@pytest.mark.parametrize('gap', ['\n시험방법: PCR (ISO)\nResult: ', ' | (시험법) PCR | '])
def test_m5_pork_id_nearby_200_character_result(case, gap):
    text = 'Pork-ID' + gap + 'ND'
    assert intake.extract_measurements(text)['pork_dna'] == 0
    assert pc.prepare(text, 'coa_msds', 'report.pdf')[2]


@pytest.mark.parametrize('negative', ['음성', '불검출', 'Negative', 'Not detected', 'ND'])
@pytest.mark.parametrize('positive', ['', ' | Positive', ' | 양성', ' | Detected'])
def test_m5_pork_id_columns_nearby_negative_with_positive_veto(case, negative, positive):
    text = 'Pork-ID | 시험방법 PCR (column 3) | ' + negative + positive
    result = intake.extract_measurements(text)
    prepared, _, declarations = pc.prepare(text, 'coa_msds', 'Pork-ID.pdf')
    assert bool(declarations) is (not positive)
    assert (result.get('pork_dna') == 0) is (not positive)
    assert ('Pork-ID' in prepared) is bool(positive)


def test_m3_placeholder_uses_shared_function(case, monkeypatch):
    monkeypatch.setattr(pe, 'company_name_pending', lambda value: value == 'Pending company')
    verification = intake.verify_extraction('nib_business_license', 'registration.pdf', '상호: Example',
                                            {'company_name': 'Example'}, 'Pending company')
    assert not any(i['code'] == 'company_name_mismatch' for i in verification['field_issues'])


def test_m1_double_click_and_worker_race_have_one_completion_and_immediate_delivery(case, monkeypatch):
    db, c = case
    d = doc(case, 'Water', {'material_names': ['Water']})
    d.confidence = None; db.commit()
    cid, did = c.case_id, d.document_id
    actor = {'role': 'applicant', 'uid': 'applicant', 'org_id': c.org_id}
    body = pe.SubmitRequest(request_id='one-click')
    barrier = threading.Barrier(2)
    def click():
        with m.SessionLocal() as session:
            barrier.wait(timeout=10)
            return pe.submit(cid, BackgroundTasks(), body, actor, session)
    db.rollback()
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(lambda _: click(), range(2)))
    assert all(r['submit_requested'] for r in results)
    assert db.query(models.WorkflowEvent).filter_by(case_id=cid, action='pe.submit_requested').count() == 1
    d = db.get(models.DocumentAsset, did); d.confidence = .99; db.commit()
    sent = []; monkeypatch.setattr(pe, '_deliver_intake_notice', lambda value: sent.append(value))
    barrier = threading.Barrier(2)
    def worker():
        barrier.wait(timeout=10)
        return pe.resume_requested_submissions(cid)
    with ThreadPoolExecutor(max_workers=2) as pool:
        a, b = pool.submit(click), pool.submit(worker)
        response, completed = a.result(timeout=30), b.result(timeout=30)
    db.expire_all()
    assert db.query(models.WorkflowEvent).filter_by(case_id=cid, action='pe.draft').count() == 1
    assert db.query(models.WorkflowEvent).filter_by(case_id=cid, action='pe.submit_completed').count() == 1
    assert len(sent) == completed
    if completed:
        assert sent == [cid]


def test_m1_auto_completion_immediately_attempts_mail_and_keeps_failed_retry(case, monkeypatch):
    db, c = case
    org = db.get(models.Org, c.org_id); org.profile_ext = {'company_email': 'applicant@example.test'}; db.commit()
    d = doc(case, 'Water', {'material_names': ['Water']})
    d.confidence = None; db.commit()
    actor = {'role': 'applicant', 'uid': 'applicant', 'org_id': c.org_id}
    pe.submit(c.case_id, BackgroundTasks(), pe.SubmitRequest(request_id='automatic'), actor, db)
    d.confidence = .99; db.commit()
    monkeypatch.setattr(pe, '_deliver_intake_notice', _DELIVER_NOTICE)
    monkeypatch.setattr(pe.mail_delivery, 'settings', lambda: {})
    attempts = []
    def send(*args, **kwargs):
        attempts.append(True)
        if len(attempts) == 1:
            raise TimeoutError('synthetic mail failure')
    monkeypatch.setattr(pe.mail_delivery, 'send', send)
    assert pe.resume_requested_submissions(c.case_id) == 1
    db.expire_all()
    assert len(attempts) == 1 and pe._notice_events(db, c.case_id)[0].payload['status'] == 'failed'
    background = BackgroundTasks()
    pe.resend_intake_notice(c.case_id, background, {'role': 'admin', 'uid': 'admin'}, db)
    for task in background.tasks:
        task.func(*task.args, **task.kwargs)
    db.expire_all()
    assert len(attempts) == 2 and pe._notice_events(db, c.case_id)[0].payload['status'] == 'sent'
    assert db.query(models.WorkflowEvent).filter_by(case_id=c.case_id, action='pe.draft').count() == 1


def origin(path):
    module = types.ModuleType('app._fix1_origin'); module.__package__ = 'app'; module.__file__ = intake.__file__
    exec(compile(subprocess.check_output(['git', 'show', '1ff98d0:' + path], text=True), '1ff98d0:' + path, 'exec'), module.__dict__)
    return module


def test_b4_main_off_matches_current_main_bpjph_missing_expiry(monkeypatch):
    monkeypatch.delenv('GLHAC_EDITION', raising=False)
    text = 'BPJPH\nCertificate Number: ID01234567890123456\nDiterbitkan: 23 September 2025'
    fields = {'cert_no': 'ID01234567890123456', 'issuer': 'BPJPH'}
    source = {'doc_type': 'halal_certificate', 'text': text, 'fields': copy.deepcopy(fields)}
    old_cert, old_intake = origin('app/cert_verify.py'), origin('app/intake.py')
    assert cert_verify.certificate_evidence_issues(source) == [
        issue for issue in old_cert.certificate_evidence_issues(source) if issue != 'expiry_unknown']
    result = {'doc_type': 'halal_certificate', 'confidence': .9, 'fields': fields}
    before = old_intake._parsed_result(copy.deepcopy(result), text)['fields']
    after = intake._parsed_result(copy.deepcopy(result), text)['fields']
    assert '_missing_fields' not in before
    assert after == before
    monkeypatch.setenv('GLHAC_EDITION', 'preassess')
    supplemented = intake._parsed_result(copy.deepcopy(result), text)['fields']
    assert supplemented['cert_no'] == fields['cert_no']
    assert supplemented['issuer'] == fields['issuer']
    assert '_missing_fields' not in supplemented
    assert 'expiry_date' not in supplemented
    assert 'expiry_unknown' not in cert_verify.certificate_evidence_issues(source)


def test_b1_b2_shared_normal_results_and_explicit_improvements_against_1c99df6(monkeypatch):
    monkeypatch.delenv('GLHAC_EDITION', raising=False)
    old = origin('app/intake.py')
    for text in ['Lead 0.1 ppm', '에탄올: 2.5% (기준: 0.5% 이하)', 'Alcohol: 1.5% v/v (as ethanol)',
                 'Porcine DNA: Negative', 'Porcine DNA: Detected']:
        assert intake.extract_measurements(text) == old.extract_measurements(text)
    # 범위 축소: 메인은 1c99df6 판독 그대로, 규제 한도·시험용액 수정은 전용판에서만.
    for text in ['Lead: max 10 ppm', 'Arsenic\n3 % Acetic acid']:
        assert intake.extract_measurements(text) == old.extract_measurements(text)
    monkeypatch.setenv('GLHAC_EDITION', 'preassess')
    for text in ['Lead: max 10 ppm', 'Arsenic\n3 % Acetic acid']:
        assert intake._extract_measurements(text).get('lead_ppm' if text.startswith('Lead') else 'arsenic_ppm') is None
    monkeypatch.delenv('GLHAC_EDITION', raising=False)
    assert old.extract_measurements('Arsenic\n3 % Acetic acid')['arsenic_ppm'] == 30000
    detection_limit = 'Lead: ND (Detection limit: 0.01 ppm)'
    assert old.extract_measurements(detection_limit)['lead_ppm'] is None
    assert intake.extract_measurements(detection_limit) == old.extract_measurements(detection_limit)
    standard = 'Expiry Date: 2021-08-31'
    assert intake._deterministic_fields('halal_certificate', standard) == old._deterministic_fields('halal_certificate', standard)
    changed = 'Expiry Date: 28-Sep-2026'
    assert not old._deterministic_fields('halal_certificate', changed).get('expiry_date')
    assert intake._deterministic_fields('halal_certificate', changed) == old._deterministic_fields('halal_certificate', changed)
    table = 'Issue Date | Expiry Date\n2020-01-01 | 2021-08-31'
    assert not old._deterministic_fields('halal_certificate', table).get('expiry_date')
    assert intake._deterministic_fields('halal_certificate', table) == old._deterministic_fields('halal_certificate', table)


def test_b2_malformed_stored_date_does_not_borrow_its_three_numbers():
    fields = {'expiry_date': 'unknown reference 2021-08-31 draft'}
    assert 'expiry_unknown' not in cert_verify.certificate_evidence_issues({'doc_type': 'halal_certificate', 'fields': fields})


MSDS_REFERENCES = [
    'TWA - 1000ppm 1900mg/m3 (에틸 알코올 95%기준)',
    'TWA 1000 ppm (에틸 알코올 95%기준)',
    'LD50 6200 ㎎/㎏ Rat (에틸 알코올 95%기준)',
    'LC50 20000 ppm 10 hr Rat (에틸 알코올 95%기준)',
    'LC50 42 ㎎/ℓ 96 hr Oncorhynchus mykiss (에틸 알코올 95%기준)',
    'EC50 2 ㎎/ℓ 48 hr Daphnia magna (에틸 알코올 95%기준)',
    'BOD5/COD 0.57 (에틸 알코올 95%기준)',
]


def test_msds_context_seven_references_are_visible_not_measurements(case):
    text = '물질안전보건자료\n' + '\n'.join(MSDS_REFERENCES)
    fields = {}; intake._measurement_fields(fields, text, filename='17-1 MSDS 자료.pdf')
    assert fields.get('measurements')
    d = doc(case, text, fields, name='17-1 MSDS 자료.pdf')
    for _ in range(2):
        assert m._apply_document_measurements(*case, d) > 0
        case[0].commit()
    rows = case[0].query(models.MaterialMeasurement).filter_by(document_id=d.document_id).all()
    assert rows and all(row.verdict == 'review' for row in rows)
    draft = pe._build_draft(*case, [d])
    excluded = [e for e in draft['sections']['materials']['context_exclusions'] if e.get('kind') == 'measurement']
    assert len(excluded) == 7
    assert {e['evidence'] for e in excluded} == set(MSDS_REFERENCES)
    assert all(e['param_key'] == 'ethanol_pct' and e['value'] == 95 and e['filename'] == d.filename
               and e['reason_text'] == 'MSDS 독성/노출 문맥' for e in excluded)
    assert draft['recommendation'] == 'supplement'
    grounds = [g for g in draft['grounds'] if g['code'] == 'HALAL_MEASUREMENT_SOURCE_REVIEW']
    assert len(grounds) == 7 and all('할랄 관련 수치 원문 확인 필요' in g['text'] and d.filename in g['text'] for g in grounds)


@pytest.mark.parametrize('heading', ['2. 유해성', '3. 구성성분', '8. 노출방지', '11. 독성', '12. 환경에 미치는 영향',
    'Section 2. Hazards identification', '3. Composition/information on ingredients',
    '8. Exposure controls', '11. Toxicological information', '12. Ecological information'])
@pytest.mark.parametrize('marker', ['MSDS', 'Safety Data Sheet', '물질안전보건자료'])
def test_msds_context_sections_exclude_quantitative_values(heading, marker):
    fields = {}; text = marker + '\n' + heading + '\nEthanol: 95%\nLead: 10 ppm'
    intake._measurement_fields(fields, text)
    assert fields.get('measurements')
    assert {(i['param_key'], i['value']) for i in fields['_measurement_context_exclusions']} == {
        ('ethanol_pct', 95), ('lead_ppm', 10)}


@pytest.mark.parametrize('marker', ['TWA', 'STEL', 'LD50', 'LC50', 'EC50', 'BOD', 'COD', '노출기준', '독성'])
def test_msds_context_sentence_without_document_marker(marker):
    fields = {}; intake._measurement_fields(fields, marker + ': Ethanol 95%')
    assert fields.get('measurements')
    assert fields['_measurement_context_exclusions'][0]['value'] == 95


@pytest.mark.parametrize('fields,name,body', [({'group': 'processing_aid'}, 'source.pdf', ''),
    ({'material_type': 'facility'}, 'source.pdf', ''), ({}, '소독약품.pdf', ''),
    ({}, 'source.pdf', '1. Identification\nRecommended use: disinfectant\n')])
def test_msds_context_facility_concentration_is_visible(case, fields, name, body):
    text = body + 'Ingredients\nEthanol: 70%'
    parsed = dict(fields); intake._measurement_fields(parsed, text, filename=name)
    assert parsed.get('measurements')
    # AI/legacy fields must pass the same check as deterministic extraction.
    d = doc(case, text, {**fields, 'measurements': {'ethanol_pct': 70}}, name=name)
    assert m._apply_document_measurements(*case, d) > 0
    case[0].commit()
    item, = d.fields['_measurement_context_exclusions']
    assert item['value'] == 70 and item['filename'] == name and item['reason'] == 'facility_chemical_concentration'


@pytest.mark.parametrize('value', [2.5, 95])
def test_msds_context_mixed_pdf_retains_real_coa_result(case, value):
    text = 'SDS\n3. Composition\nEthanol: 95%\nCertificate of Analysis\nSample: Food ingredient\nEthanol: ' + str(value) + '%'
    fields = {}; intake._measurement_fields(fields, text, filename='combined_MSDS.pdf')
    assert {95, value} <= {o['value'] for o in fields['measurements_meta']['ethanol_pct']['observations']}
    d = doc(case, text, fields, name='combined_MSDS.pdf')
    m._apply_document_measurements(*case, d); case[0].commit()
    rows = case[0].query(models.MaterialMeasurement).filter_by(document_id=d.document_id).all()
    assert {95, value} <= {row.value for row in rows}
    assert all(row.verdict == 'review' for row in rows)
    assert pe._build_draft(*case, [d])['recommendation'] == 'supplement'


@pytest.mark.parametrize('key,text,value', [('ethanol_pct', 'Ethanol: 2.5%', 2.5), ('pork_dna', 'Porcine DNA: Detected', 1)])
@pytest.mark.parametrize('name,title,expected', [('product_CoA.pdf', '', 'reject'),
    ('원료 시험성적서.pdf', '', 'reject'), ('source.pdf', 'Certificate of Analysis\n', 'reject'),
    ('source.pdf', '', 'supplement'), ('MSDS.pdf', 'SDS\n9. Physical properties\n', 'supplement'),
    ('supplier_declaration.pdf', 'Supplier declaration\n', 'supplement')])
def test_msds_context_draft_requires_product_test_source(case, key, text, value, name, title, expected):
    d = doc(case, title + text, {'measurements': {key: value}}, name=name)
    m._apply_document_measurements(*case, d); case[0].commit()
    rows = case[0].query(models.MaterialMeasurement).filter_by(document_id=d.document_id).all()
    assert any(row.value == value for row in rows) and all(row.verdict == 'review' for row in rows)
    draft = pe._build_draft(*case, [d]); assert draft['recommendation'] == 'supplement'
    if draft['recommendation'] == 'supplement':
        assert any(g['code'] == 'HALAL_MEASUREMENT_SOURCE_REVIEW' and name in g['text'] and text in g['text']
                   for g in draft['grounds'])


@pytest.mark.parametrize('key,text,value', [('ethanol_pct', 'Ethanol: 0.1%', .1), ('pork_dna', 'Porcine DNA: Negative', 0)])
def test_msds_context_unconfirmed_passing_values_still_need_source_review(case, key, text, value):
    d = doc(case, text, {'material_names': ['Water'], 'measurements': {key: value}}, name='declaration.pdf')
    m._apply_document_measurements(*case, d); case[0].commit()
    draft = pe._build_draft(*case, [d])
    assert draft['sections']['materials']['verdict'] == 'supplement'
    assert any(g['code'] == 'HALAL_MEASUREMENT_SOURCE_REVIEW' and text in g['text'] for g in draft['grounds'])


def test_msds_context_legacy_fail_moves_to_exclusions_without_erasing_manual_rows(case):
    db, c = case; text = 'SDS\n11. Toxicological information\n' + MSDS_REFERENCES[2]
    d = doc(case, text, {'measurements': {'ethanol_pct': 95}}, name='MSDS.pdf')
    for who in ('ai', 'reviewer'):
        db.add(models.MaterialMeasurement(case_id=c.case_id, document_id=d.document_id,
            param_key='ethanol_pct', value=95, verdict='fail', recorded_by=who))
    db.commit()
    assert pe._build_draft(*case, [d])['recommendation'] == 'ready'
    for _ in range(2):
        # Re-extraction preserves context values and old rows for review.
        fields = {}; intake._measurement_fields(fields, text, filename=d.filename); d.fields = fields
        assert m._apply_document_measurements(*case, d) > 0; db.commit()
    rows = db.query(models.MaterialMeasurement).filter_by(document_id=d.document_id).all()
    assert any(row.recorded_by == 'reviewer' and row.value == 95 for row in rows)
    assert any(row.recorded_by == 'ai' and row.value == 95 and row.verdict == 'review' for row in rows)
    assert len(d.fields['_measurement_context_exclusions']) == 1


def test_msds_context_unconfirmed_95_does_not_hide_product_coa_fail(case):
    for name, text in [('declaration.pdf', 'Ethanol: 95%'), ('raw-material_CoA.pdf', 'Ethanol: 2.5%')]:
        fields = {}; intake._measurement_fields(fields, text, filename=name)
        d = doc(case, text, fields, name=name); m._apply_document_measurements(*case, d)
    case[0].commit(); docs = pe._documents(case[0], case[1].case_id)
    draft = pe._build_draft(*case, docs)
    assert draft['recommendation'] == 'supplement'
    assert any(g['code'] == 'HALAL_MEASUREMENT_SOURCE_REVIEW' and 'declaration.pdf' in g['text'] for g in draft['grounds'])


def test_msds_context_main_off_1c99df6_product_fail_retained_and_msds_not_stored(case, monkeypatch):
    monkeypatch.delenv('GLHAC_EDITION', raising=False)
    old = origin('app/intake.py')
    coa = 'Certificate of Analysis\n에탄올: 2.5% (기준: 0.5% 이하)'
    assert old.extract_measurements(coa)['ethanol_pct'] == intake.extract_measurements(coa)['ethanol_pct'] == 2.5
    fields = {}; intake._measurement_fields(fields, coa, filename='product_CoA.pdf')
    d = doc(case, coa, fields, name='product_CoA.pdf'); m._apply_document_measurements(*case, d)
    toxic = 'MSDS\n11. 독성\n' + MSDS_REFERENCES[2]
    assert 'ethanol_pct' in old.extract_measurements(toxic)
    fields = {}; intake._measurement_fields(fields, toxic, filename='MSDS.pdf')
    sds = doc(case, toxic, fields, name='MSDS.pdf'); m._apply_document_measurements(*case, sds); case[0].commit()
    rows = case[0].query(models.MaterialMeasurement).filter_by(case_id=case[1].case_id).all()
    assert {(row.value, row.verdict) for row in rows} == {(2.5, 'fail'), (95, 'fail')}
    assert '_measurement_context_exclusions' not in sds.fields


@pytest.mark.parametrize('text,filename,fields', [
    ('TWA:\nEthanol: 95%', 'source.pdf', {}),
    ('LD50 6200 mg/kg Rat\n(에틸 알코올 95%기준)', 'source.pdf', {}),
    ('Ethanol\n70 %', 'source.pdf', {'group': 'facility'}),
    ('3. Composition\nEthanol: 95%', 'SDS.pdf', {}),
])
def test_msds_context_wrapped_and_filename_sources(case, text, filename, fields):
    parsed = dict(fields); intake._measurement_fields(parsed, text, filename=filename)
    assert parsed.get('measurements')
    assert len(parsed['_measurement_context_exclusions']) == 1
    value = parsed['_measurement_context_exclusions'][0]['value']
    d = doc(case, text, {**fields, 'measurements': {'ethanol_pct': value}}, name=filename)
    assert m._apply_document_measurements(*case, d) > 0


@pytest.mark.parametrize('edition', ['', 'preassess'])
def test_msds_context_public_parse_paths_and_staff_only_evidence(case, monkeypatch, edition):
    monkeypatch.setenv('GLHAC_EDITION', edition)
    text = 'SDS\n3. Composition\nEthanol: 95%'
    for result in (intake.classify('disinfectant_MSDS.pdf', text),
                   intake.parse_typed_text('coa_msds', 'disinfectant_MSDS.pdf', text)):
        fields = result['fields']
        assert fields.get('measurements')
        if edition:
            assert fields['_measurement_context_exclusions'][0]['value'] == 95
            assert '_measurement_context_exclusions' in m._document_visible_fields(fields, 'auditor')
        else:
            assert '_measurement_context_exclusions' not in fields
        assert '_measurement_context_exclusions' not in m._document_visible_fields(fields, 'applicant')


def test_msds_context_reprocessing_mixed_legacy_rows_preserves_real_result_id(case):
    db, c = case
    text = 'SDS\n3. Composition\nEthanol: 95%\nCertificate of Analysis\nEthanol: 2.5%'
    fields = {}; intake._measurement_fields(fields, text, filename='mixed.pdf')
    d = doc(case, text, fields, name='mixed.pdf')
    rows = []
    for index, (line, value) in enumerate([(3, 95), (5, 2.5)]):
        row = models.MaterialMeasurement(case_id=c.case_id, document_id=d.document_id,
            param_key='ethanol_pct', value=value, verdict='fail', recorded_by='ai',
            note=json.dumps({'occurrence': index, 'measurement_meta': {'line': line, 'evidence': text.splitlines()[line-1]}}))
        db.add(row); rows.append(row)
    db.commit(); real_id = rows[1].measurement_id
    for _ in range(2):
        assert m._apply_document_measurements(*case, d) >= 2; db.commit()
    kept = db.get(models.MaterialMeasurement, real_id)
    assert kept.value == 2.5 and kept.verdict == 'review'
    assert db.get(models.MaterialMeasurement, rows[0].measurement_id).value == 95
    assert d.fields['_measurement_context_exclusions'][0]['value'] == 95
    assert pe._build_draft(*case, [d])['recommendation'] == 'supplement'


@pytest.mark.parametrize('result,value', [('Porcine DNA PCR\nDetected', 1),
                                         ('Porcine DNA\nMethod: PCR\nDetected', None)])
def test_msds_context_wrapped_pork_result_keeps_excluded_evidence(case, result, value):
    text = 'MSDS\n11. Toxicological information\n' + result
    fields = {}; intake._measurement_fields(fields, text, filename='reference_MSDS.pdf')
    assert fields.get('measurements')
    item, = fields['_measurement_context_exclusions']
    assert item['param_key'] == 'pork_dna' and item['value'] == value
    assert item['evidence'] == result
    d = doc(case, text, fields, name='reference_MSDS.pdf')
    assert m._apply_document_measurements(*case, d) > 0


def test_msds_context_same_sentence_keeps_each_file_source(case):
    db, c = case; docs = []
    for name in ('first_MSDS.pdf', 'second_MSDS.pdf'):
        d = doc(case, 'SDS\n11. Toxicity\nEthanol: 95%', {'measurements': {'ethanol_pct': 95}}, name=name)
        db.add(models.MaterialMeasurement(case_id=c.case_id, document_id=d.document_id,
            param_key='ethanol_pct', value=95, verdict='fail', recorded_by='ai'))
        docs.append(d)
    db.commit(); draft = pe._build_draft(*case, docs)
    excluded = [item for item in draft['sections']['materials']['context_exclusions'] if item.get('kind') == 'measurement']
    assert len(excluded) == 2 and {item['filename'] for item in excluded} == {'first_MSDS.pdf', 'second_MSDS.pdf'}


# ── Gemini 3차 검수(Claude 수정분) 지적 고정 ─────────────────────────────
@pytest.mark.parametrize('key,observation,text,grounded', [
    # 단위 칸이 있으면 미환산 숫자로는 근거가 되지 않는다(둔갑 방지).
    ('ethanol_pct', {'value': 50.0}, '항목 | 단위 | 결과\n에탄올 | ppm | 50', False),
    ('lead_ppm', {'value': 50.0}, '항목 | 단위 | 결과\n납 | ppb | 50', False),
    ('ethanol_pct', {'value': 0.00025, 'source_unit': 'ppm'}, '항목 | 단위 | 결과\n에탄올 | % | 2.5\n납 | ppm | 0.1', False),
    ('ethanol_pct', {'value': 2.5}, '항목 | 단위 | 결과\n에탄올 | % | 2.5\n납 | ppm | 0.1', True),
    # 다른 행의 단위를 빌리지 않는다.
    ('lead_ppm', {'value': 0.05}, 'Ethanol | 0.1 %\nLead | 50\nArsenic | 10 ppb', False),
    # 머리글 단위(구분선 포함)
    ('lead_ppm', {'value': 0.05}, 'Parameter | Result (ppb)\n---|---\nLead | 50', True),
])
def test_unit_grounding_is_row_or_header_scoped(key, observation, text, grounded):
    assert intake.measurement_in_source(key, observation, text) is grounded


def test_combined_pdf_keeps_real_expiry_even_if_another_certificate_is_labelled():
    text = ('HALAL CERTIFICATE A\nCert No: MY-1\nTarikh Tamat 2025-05-01\n\n'
            'HALAL CERTIFICATE B\nCert No: MY-2\nValid Until: 2028-05-01')
    assert intake._field_value_grounded('expiry_date', '2025-05-01', text, doc_type='halal_certificate')


def test_issue_date_cannot_be_expiry():
    text = 'Issue date: 2099-01-01\nValid until: 2025-01-01'
    assert not intake._field_value_grounded('expiry_date', '2099-01-01', text, doc_type='halal_certificate')


@pytest.mark.parametrize('text', [
    'Test | Sample | Positive control | Negative control\n---|---|---|---\nPorcine DNA PCR | Negative | Positive | Negative',
    'Target | Sample | Positive control | Negative control\nBovine DNA | Negative | Positive | Negative\n'
    'Porcine DNA | Negative | Positive | Negative',
])
def test_dna_control_columns_with_separator_or_sibling_rows(text):
    assert intake.measurement_in_source('pork_dna', {'value': 0}, text)
    assert not intake.measurement_in_source('pork_dna', {'value': 1}, text)


@pytest.mark.parametrize('name', ['세척사과_시험검사성적서.pdf', '구강세정제_제품규격서.pdf', '피부세정제_전성분표.pdf'])
def test_report_like_filenames_with_generic_words_stay_product(case, name):
    assert pm.source_group(doc(case, 'Ethanol: 2.5%', {}, name=name))[0] == 'product'


@pytest.mark.parametrize('line', ['SDS No.: 12345', 'MSDS: 별도제출', 'CoA: Available on request',
                                  'Test report: OECD 401', '자체 시험성적서 보유'])
def test_field_lines_do_not_switch_document_type(line):
    from app import measurement_context as mc
    assert not mc._heading(mc._SDS, line) and not mc._heading(mc._REPORT, line)


@pytest.mark.parametrize('line', ['첨부 2. 시험성적서', 'Certificate of Analysis', '물질안전보건자료'])
def test_real_headings_switch(line):
    from app import measurement_context as mc
    assert mc._heading(mc._REPORT, line) or mc._heading(mc._SDS, line)


# ── Gemini 4차 검수(Claude 재수정분) 지적 고정 ────────────────────────────
@pytest.mark.parametrize('text,value,grounded', [
    # 대조군이 '행'으로 먼저 나오는 표: 시료 결과 열이 가려지면 안 된다.
    ('시험항목 | 결과\n대조군 | 양성대조군 적합\nPorcine DNA | 검출', 1, True),
    ('Test | Result\nAssay Control | Positive Control Valid\nPorcine DNA | Detected', 1, True),
    # 세로형 표: 분석 행 아래 대조군 행의 '검출'은 시료 결과가 아니다.
    ('구분 | Porcine DNA\n시료 | 불검출\n양성대조군 | 검출', 0, True),
])
def test_dna_control_rows_never_mask_or_create_results(text, value, grounded):
    assert intake.measurement_in_source('pork_dna', {'value': value}, text) is grounded


def test_vertical_table_positive_control_is_not_sample_result():
    text = '구분 | Porcine DNA\n시료 | 불검출\n양성대조군 | 검출'
    assert not intake.measurement_in_source('pork_dna', {'value': 1}, text)


@pytest.mark.parametrize('key,observation,text,grounded', [
    ('lead_ppm', {'value': 50.0}, '시험항목 | 결과 (ppb)\n비소 | 불검출\n납 | 50', False),
    ('lead_ppm', {'value': 0.05}, '시험항목 | 결과 (ppb)\n비소 | 불검출\n납 | 50', True),
    ('lead_ppm', {'value': 50.0}, '납 | ppb | 50\n카드뮴 | ppb | 50', False),
    ('ethanol_pct', {'value': 0.00025}, '시험항목 | 정량한계 (ppm) | 결과 (%)\n에탄올 | 10 | 2.5', False),
    ('ethanol_pct', {'value': 2.5}, '시험항목 | 정량한계 (ppm) | 결과 (%)\n에탄올 | 10 | 2.5', True),
    ('ethanol_pct', {'value': 0.00025}, '에탄올 | % | 2.5 | 납 | ppm | 0.1', False),
    ('ethanol_pct', {'value': 2.5}, '에탄올 | % | 2.5 | 납 | ppm | 0.1', True),
])
def test_units_are_column_scoped(key, observation, text, grounded):
    assert intake.measurement_in_source(key, observation, text) is grounded


@pytest.mark.parametrize('text,value', [
    ('Sah sehingga tanggal: 2025-05-01', '2025-05-01'),
    ('Tanggal Tamat: 2025-05-01', '2025-05-01'),
    ('Issued by JAKIM, Tarikh Tamat: 2025-05-01', '2025-05-01'),
])
def test_bare_date_words_do_not_block_real_expiry(text, value):
    assert intake._field_value_grounded('expiry_date', value, text, doc_type='halal_certificate')


def test_bpjph_certificate_never_grounds_an_expiry():
    text = ('SERTIFIKAT HALAL\nNomor Sertifikat ID00410028587300925\n'
            'Badan Penyelenggara Jaminan Produk Halal\nDiterbitkan di Jakarta pada\n  2024-05-12\nJakarta, 2024-05-12')
    assert not intake._field_value_grounded('expiry_date', '2024-05-12', text, doc_type='halal_certificate')


@pytest.mark.parametrize('line', ['전성분 및 함량', 'CoA attached', '성적서 첨부', '규격서 기준', 'MSDS 첨부',
                                  'SDS attached', '비고 | MSDS 동봉'])
def test_reference_lines_never_switch(line):
    from app import measurement_context as mc
    assert not mc._heading(mc._REPORT, line) and not mc._heading(mc._SDS, line)


def test_sds_returns_after_stray_report_heading():
    from app import measurement_context as mc
    text = 'Safety Data Sheet\nCertificate of Analysis\n3. Composition\n11. Toxicological information\nEthanol: 95%\n'
    row = next(r for r in mc.lines(text, filename='x.pdf') if 'Ethanol' in r['evidence'])
    assert row['reason'] and not row['test_result']


@pytest.mark.parametrize('name,text,expected', [
    ('피부세정제_MSDS.pdf', 'Safety Data Sheet', 'product'),
    ('구강세정제_배합비.pdf', '', 'product'),
    ('손소독제_MSDS.pdf', 'Safety Data Sheet', 'product'),
    ('CIP세척제_전성분표.pdf', '', 'processing_aid'),
    ('시설소독제_규격서.pdf', '', 'processing_aid'),
])
def test_personal_care_vs_facility_chemicals(case, name, text, expected):
    assert pm.source_group(doc(case, text, {}, name=name))[0] == expected


# ── Gemini 5차 검수 지적 고정 ─────────────────────────────────────────────
@pytest.mark.parametrize('heading', ['2. 유해중금속 시험결과', '3. 유해물질 분석', '8. 노출 시험'])
def test_report_section_titles_do_not_return_to_sds(heading):
    from app import measurement_context as mc
    text = 'Certificate of Analysis\n' + heading + '\nEthanol: 2.5%\n'
    row = next(r for r in mc.lines(text, filename='coa.pdf') if 'Ethanol' in r['evidence'])
    assert row['reason'] is None and row['test_result']


@pytest.mark.parametrize('heading', ['4. 응급조치 요령', '11. 독성에 관한 정보', '11. Toxicological information',
                                     '2. 유해성·위험성'])
def test_real_sds_titles_return_to_sds(heading):
    from app import measurement_context as mc
    assert mc._sds_only_section(heading)


@pytest.mark.parametrize('key,observation,text,grounded', [
    ('ethanol_pct', {'value': 2.5}, '시험항목 | 기준 (%) | 시험결과\n에탄올 | 0.5 | 2.5', True),
    ('lead_ppm', {'value': 0.05}, '시험항목 | 시료 1 (ppb)\n납 | 50', True),
    ('lead_ppm', {'value': 50.0}, '시험항목 | 시료 1 (ppb)\n납 | 50', False),
    ('lead_ppm', {'value': 0.05}, '시험항목 | 기준 (1.0 ppm 이하) | 결과 (ppb)\n납 | 1.0 | 50', True),
])
def test_partial_and_numbered_header_units(key, observation, text, grounded):
    assert intake.measurement_in_source(key, observation, text) is grounded


@pytest.mark.parametrize('text,value,grounded', [
    ('| 시험항목 | 시료 | 양성대조군 |\n|---|---|---|\n| Porcine DNA | 불검출 | 검출 |', 0, True),
    ('| 시험항목 | 시료 | 양성대조군 |\n|---|---|---|\n| Porcine DNA | 불검출 | 검출 |', 1, False),
    ('번호 | 시험항목 | 시료 | 양성대조군\n1 | Porcine DNA | 불검출 | 검출', 0, True),
    ('No. | Target | Sample | Positive control\n1 | Porcine DNA | Not detected | Detected', 1, False),
    ('| 구분 | Porcine DNA |\n|---|---|\n| 시료 | 검출 |', 1, True),
])
def test_markdown_and_numbered_pcr_tables(text, value, grounded):
    assert intake.measurement_in_source('pork_dna', {'value': value}, text) is grounded


@pytest.mark.parametrize('name,text,expected', [
    ('세척사과_규격서.pdf', '', 'product'),
    ('여성세정제_MSDS.pdf', 'Safety Data Sheet', 'product'),
    ('CIP세척제.pdf', '', 'processing_aid'),
])
def test_food_and_intimate_care_names(case, name, text, expected):
    assert pm.source_group(doc(case, text, {}, name=name))[0] == expected


# ── Gemini 6차 검수 지적 고정 ─────────────────────────────────────────────
@pytest.mark.parametrize('text,value,grounded', [
    ('축종 | 시험항목 | 시료 | 양성대조군\n돼지 | Porcine DNA | 불검출 | 검출', 1, False),
    ('축종 | 시험항목 | 시료 | 양성대조군\n돼지 | Porcine DNA | 불검출 | 검출', 0, True),
    ('시험항목 | 결과 | 음성대조군 | 기준\nPorcine DNA | 검출 | 0 | 0', 0, False),
    ('시험항목 | 결과 | 음성대조군 | 기준\nPorcine DNA | 검출 | 0 | 0', 1, True),
    ('시험항목 | 결과 | LOD\nPorcine DNA | 불검출 | 1.0', 1, False),
])
def test_dna_numbers_never_override_written_results(text, value, grounded):
    assert intake.measurement_in_source('pork_dna', {'value': value}, text) is grounded


@pytest.mark.parametrize('name,expected', [
    ('원료_상세제품규격서.pdf', 'product'), ('상세제조공정도.pdf', 'product'),
    ('비인체용_소독제_규격서.pdf', 'processing_aid'), ('중성세제_MSDS.pdf', 'processing_aid'),
])
def test_boundary_words(case, name, expected):
    assert pm.source_group(doc(case, '', {}, name=name))[0] == expected


@pytest.mark.parametrize('key,observation,text,grounded', [
    ('lead_ppm', {'value': 0.05}, '시험항목 | 시험방법 | 결과 (ppb)\n비소 | ICP | 불검출 (LOQ 5)\n납 | ICP | 50', True),
    ('lead_ppm', {'value': 50.0}, '시험항목 | 시험방법 | 결과 (ppb)\n비소 | ICP | 불검출 (LOQ 5)\n납 | ICP | 50', False),
    ('lead_ppm', {'value': 0.05}, '시험항목 | 규격 | 결과 (ppb)\n비소 | - | ND (<0.01)\n납 | - | 50', True),
])
def test_sibling_rows_with_annotated_results(key, observation, text, grounded):
    assert intake.measurement_in_source(key, observation, text) is grounded
