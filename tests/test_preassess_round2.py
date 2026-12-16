"""Second production review: synthetic data, isolated DB, no supplier originals."""
import base64
import io
import subprocess
import types
import uuid

import openpyxl
import pytest
from fastapi import BackgroundTasks, HTTPException

from app import intake, main as m, models, preassess_materials as pm, screening
from app.routers import preassess_edition as pe


@pytest.fixture
def case(monkeypatch):
    monkeypatch.setenv('GLHAC_EDITION', 'preassess')
    monkeypatch.setenv('GLHAC_PE_REVIEWER', 'admin')
    monkeypatch.setattr(intake.ai_local, 'provider', lambda: 'none')
    monkeypatch.setattr(intake.ai_local, 'llm_json', lambda *a, **k: {'verdict': 'ok', 'field_issues': []})
    with m.SessionLocal() as db:
        oid = uuid.uuid4().hex
        db.add(models.Org(org_id=oid, name='My Company')); db.flush()
        c = models.CaseApplication(org_id=oid, company_name='My Company')
        db.add(c); db.commit()
        yield db, c


def doc(case, text='', fields=None, name='source.pdf', kind='coa_msds', **kwargs):
    db, c = case
    d = models.DocumentAsset(case_id=c.case_id, doc_type=kind, filename=name,
        text_full=text, confidence=.99, fields=fields or {}, **kwargs)
    db.add(d); db.commit()
    return d


def project(case):
    db, c = case
    return pm.project(pe._intake_sources(db, c, pe._documents(db, c.case_id)))


def workbook(sheets):
    wb = openpyxl.Workbook(); wb.remove(wb.active)
    for name, rows in sheets.items():
        ws = wb.create_sheet(name)
        for row in rows: ws.append(row)
    out = io.BytesIO(); wb.save(out); wb.close()
    return out.getvalue()


def origin(path):
    mod = types.ModuleType('app._round2_origin'); mod.__package__ = 'app'
    mod.__file__ = m.__file__
    exec(compile(subprocess.check_output(['git', 'show', '1c99df6:' + path], text=True), path, 'exec'), mod.__dict__)
    return mod


@pytest.mark.parametrize('worker', ['parse', 'verify', 'restart'])
def test_01_durable_request_completes_without_token(case, monkeypatch, worker):
    db, c = case
    d = doc(case, 'Material: Water', {'material_names': ['Water']}, content_b64=base64.b64encode(b'synthetic').decode())
    d.confidence = None; db.commit()
    actor = {'role': 'applicant', 'uid': 'saved-applicant-id', 'org_id': c.org_id}
    result = pe.submit(c.case_id, BackgroundTasks(), pe.SubmitRequest(lang='ko'), actor, db)
    assert result['submit_requested'] and pe._latest(db, c.case_id, 'pe.submit_requested')
    assert pe.submit(c.case_id, BackgroundTasks(), None, actor, db)['submit_requested']
    assert db.query(models.WorkflowEvent).filter_by(case_id=c.case_id, action='pe.submit_requested').count() == 1
    cid, did = c.case_id, d.document_id
    db.rollback()
    monkeypatch.setattr(m.auth, 'get_current_user', lambda *a, **k: pytest.fail('Completion must not require a token'))
    if worker == 'restart':
        d.confidence = .99; db.commit()
        monkeypatch.setattr(pe, '_start_intake_notice_reaper', lambda: None)
        pe.startup_warning()
    else:
        pending = iter([(did, False)] if worker == 'parse' else [did])
        queue = types.SimpleNamespace(get=lambda: next(pending), task_done=lambda: None)
        def complete(session, document, application, **kw):
            document.confidence = .99; session.commit()
        if worker == 'parse':
            monkeypatch.setattr(m, '_autoparse_q', queue)
            monkeypatch.setattr(m, '_reprocess_doc', complete)
            monkeypatch.setattr(m, '_autoparse_inflight', {did})
            fn = m._autoparse_worker
        else:
            monkeypatch.setattr(m, '_verify_q', queue)
            monkeypatch.setattr(m, '_verify_doc', complete)
            monkeypatch.setattr(m, '_verify_inflight', {did})
            fn = m._verify_worker
        with pytest.raises(StopIteration): fn()
    db.expire_all()
    assert pe._latest(db, cid, 'pe.draft')
    assert pe._latest(db, cid, 'pe.intake_notice')
    assert pe._assignment(db, cid)['auditor_name'] == 'admin'
    assert not pe._pending_submit_request(db, cid)
    assert pe.resume_requested_submissions(cid) == 0
    assert db.query(models.WorkflowEvent).filter_by(case_id=cid, action='pe.draft').count() == 1


def test_01_ready_immediate_and_final_guard(case):
    db, c = case
    doc(case, 'Water', {'material_names': ['Water']})
    actor = {'role': 'applicant', 'uid': 'applicant', 'org_id': c.org_id}
    body = pe.SubmitRequest(request_id='one-click')
    assert pe.submit(c.case_id, BackgroundTasks(), body, actor, db)['draft_status'] == 'draft'
    assert pe.submit(c.case_id, BackgroundTasks(), body, actor, db)['idempotent']
    m.sm.record_event(db, c, c.status, c.status, 'pe.finalized', payload={'verdict': 'ready'}); db.commit()
    with pytest.raises(HTTPException) as exc: pe.submit(c.case_id, BackgroundTasks(), None, actor, db)
    assert exc.value.detail['code'] == 'ALREADY_FINALIZED'


@pytest.mark.parametrize('phrase', ['does not exceed', 'not more than', 'less than', 'max', 'limit', '이하', '기준'])
def test_02a_regulatory_limit_is_not_a_result(phrase):
    metadata = {}
    result = intake.extract_measurements('Lead: ' + phrase + ' 100 ppm', metadata)
    assert result.get('lead_ppm') is None
    if metadata: assert metadata['lead_ppm']['qualifier'] == 'unparsed'
    # A word before the analyte is not a modifier between the analyte and result.
    assert intake.extract_measurements(phrase + ' Lead: 100 ppm').get('lead_ppm') == 100


def test_02a_pdf_simulant_does_not_become_30000_ppm(case):
    text = 'Arsenic\n3 % Acetic acid\n10 days at 40 C\nND\n(≤ 0.01 ppm)\ncomplies'
    fields = {}; intake._measurement_fields(fields, text)
    assert fields['measurements']['arsenic_ppm'] is None
    d = doc(case, text, fields)
    m._apply_document_measurements(*case, d); case[0].commit()
    row = case[0].query(models.MaterialMeasurement).filter_by(document_id=d.document_id).one()
    assert row.value is None and row.verdict == 'review'


def test_02a_original_crlf_evidence_preserves_a_real_result(case):
    text = 'Lead\r\n0.1 ppm\r\n'
    fields = {}; intake._measurement_fields(fields, text)
    d = doc(case, text, fields)
    m._apply_document_measurements(*case, d); case[0].commit()
    row = case[0].query(models.MaterialMeasurement).filter_by(document_id=d.document_id).one()
    assert row.value == .1 and row.verdict == 'review'
    assert fields['measurements_meta']['lead_ppm']['evidence'] in text


@pytest.mark.parametrize('fields', [
    {'measurements': {'lead_ppm': 30000}},
    {'measurements': {'lead_ppm': 30000}, 'measurements_meta': {'lead_ppm': {'qualifier': 'ND'}}},
    {'measurements': {'lead_ppm': None}, 'measurements_meta': {'lead_ppm': {'qualifier': 'ND', 'lod': 30000}}},
    {'measurements': {'lead_ppm': None}, 'measurements_meta': {'lead_ppm': {'qualifier': 'interval', 'lower': 30000, 'upper': 40000}}},
])
def test_02a_numeric_storage_requires_original_evidence(case, fields):
    d = doc(case, 'Lead 0.1 ppm', fields)
    m._apply_document_measurements(*case, d); case[0].commit()
    rows = case[0].query(models.MaterialMeasurement).filter_by(document_id=d.document_id).all()
    original = fields['measurements']['lead_ppm']
    assert any(row.value == original and row.verdict == 'review' for row in rows)
    original_meta = fields.get('measurements_meta', {}).get('lead_ppm', {})
    observations = d.fields['measurements_meta']['lead_ppm']['observations']
    assert any(o.get('value') == original and all(o.get(k) == v for k, v in original_meta.items()) for o in observations)
    assert all(row.verdict == 'review' for row in rows)



@pytest.mark.parametrize('parameter,expected', [('lead_ppm','supplement'),('ethanol_pct','supplement'),('pork_dna','supplement')])
def test_02b_rejection_only_for_halal_parameters(case, parameter, expected):
    db, c = case; d = doc(case, 'Certificate of Analysis\nLead: 100 ppm\nEthanol: 100%\nPorcine DNA: 100')
    db.add(models.MaterialMeasurement(case_id=c.case_id, document_id=d.document_id,
                                     param_key=parameter, value=100, verdict='fail')); db.commit()
    draft = pe._build_draft(db, c, [d])
    assert draft['recommendation'] == expected
    if parameter == 'lead_ppm':
        assert any('할랄 외 측정값 원문 확인 필요' in g['text'] and 'source.pdf' in g['text'] for g in draft['grounds'])


@pytest.mark.parametrize('edition', ['', 'preassess'])
def test_03_rule_classification_and_verified_placeholder(case, monkeypatch, edition):
    db, c = case; monkeypatch.setenv('GLHAC_EDITION', edition)
    text = '국세청 사 업 자 등 록 증 (일반과세자)\n등록번호: 123-45-67890\n상호: Example Milk\n대표자: Owner\n사업장소재지: 서울시 종로구 1'
    fields = {'company_name': 'Example Milk', 'nib': '1234567890', 'responsible_person': 'Owner',
              'address': '서울시 종로구 1', '_classification': {'rule_type': 'nib_business_license'},
              '_verify': {'verdict': 'warn', 'field_issues': [{'field': 'company_name', 'code': 'company_name_mismatch'}]}}
    d = doc(case, text, fields, kind='nib_business_license')
    assert intake.refine_doctype_reason('', None, text)[0] is None
    result = m._apply_owned_autofill(db, c, d); db.commit()
    assert c.company_name == ('Example Milk' if edition else 'My Company')
    if edition:
        assert (c.nib, c.responsible_person, c.address) == ('1234567890', 'Owner', '서울시 종로구 1')
        assert not any(r['code'] == 'OWNERSHIP_MISMATCH' for r in m._problem_document_reasons(d))
        assert not any(i['code'] == 'company_name_mismatch' for i in intake.verify_extraction(
            d.doc_type, d.filename, text, fields, 'My Company')['field_issues'])
    else: assert result['skipped'] == 'unconfirmed_document_type'


def test_04_identical_names_merge_with_all_sources_and_one_request(case):
    for n in ('one.xlsx', 'two.xlsx'):
        doc(case, fields={'_sheet_forms': [{'form': 5, 'sheet':'Form.5', 'materials':[
            {'row':8,'names':['Collagen']}, {'row':9,'names':['Collagen']}]}]}, name=n, kind='material_list')
    row, = project(case)['rows']
    assert row['name'] == 'Collagen' and len(row['sources']) == 4
    check = pe._intake_check(*case, 'ko')
    action, = [a for a in check['actions'] if a['code'] == 'material_evidence']
    assert action['text'].count('Collagen') == 1
    _, text, markup = pe._intake_mail(case[1].case_id, check)
    action_text = text.split('[해야 할 일]', 1)[1].split('[제출 서류 현황]', 1)[0]
    assert action_text.count('Collagen') == 1
    assert markup.count('>Collagen</td>') == 2  # One request row and one material-status row.


@pytest.mark.parametrize('name,text', [('pest_MSDS.pdf','Fipronil'),('Latex_MSDS.pdf',''),
    ('유한락스_MSDS.pdf',''),('퐁퐁_MSDS.pdf','')])
def test_05_facility_chemical_is_staff_review_without_halal_certificate_request(case, name, text):
    doc(case, text, {'material_names':['Synthetic cleaner']}, name=name)
    row, = project(case)['rows']; assert row['group'] == 'processing_aid'
    assert not any(a['code'] == 'material_evidence' for a in pe._intake_check(*case,'ko')['actions'])


@pytest.mark.parametrize('name', ['Polyethylene','LLDPE','HDPE','PET','폴리에스터','PVC','PVDC','Polyolefin',
    'Ethylene copolymer','Titanium dioxide','산화철','Calcium carbonate','크롬산 연','Lid paper','알루미늄',
    '메틸 에틸 케톤','초산 에틸'])
def test_06_low_risk_packaging(case, name):
    doc(case, fields={'material_names':[name]}, name='포장재_MSDS.pdf')
    assert project(case)['rows'][0]['status'] == 'low_risk'


@pytest.mark.parametrize('name', ['Calcium stearate','EBS','erucamide','oleamide','glycerol ester','우지','라놀린','카제인'])
def test_06_animal_origin_packaging_still_needs_declaration(case, name):
    doc(case, fields={'material_names':[name]}, name='포장재_MSDS.pdf')
    assert project(case)['rows'][0]['needs_confirmation']
    action, = [a for a in pe._intake_check(*case,'ko')['actions'] if a['code']=='material_evidence']
    assert '공급사 원료 기원(동물성 미사용) 확인서' in action['text'] and '할랄인증서' not in action['text']


@pytest.mark.parametrize('text', ['개 업 연 월 일: 2020', '개 업연 월 일: 2020', 'roll stock', 'Probability of MOD/SEV=0.000'])
def test_07_common_false_positive_is_retained_as_context(text):
    result = screening.screen_text(text)
    assert not result['haram_hits']
    assert result['context_exclusions'] and all(x['evidence'] for x in result['context_exclusions'])


@pytest.mark.parametrize('section', [4,5,8,11,12])
def test_07_msds_safety_context_retained_but_ingredient_risk_survives(case, section):
    titles = {4:'First aid',5:'Fire fighting',8:'Exposure controls',11:'Toxicological information',12:'Ecological information'}
    text = f'3. Composition\nIngredients: pork fat\n{section}. {titles[section]}\nDo not give milk or alcoholic beverages.\nMedium: blood\n혈장 단백질\n'
    doc(case, text)
    result = project(case)
    assert any(h['name']=='Pork (swine)' for h in result['risk_keywords'])
    assert result['context_exclusions'] and not any(h['name']=='Blood' for h in result['risk_keywords'])
    assert all(x['filename'] and x['evidence'] for x in result['context_exclusions'])


@pytest.mark.parametrize('text,kind,name', [
    ('영양성분\n콜레스테롤 10 mg','other','nutrition.pdf'),
    ('Cheese\n코티지 치즈','other','catalogue.pdf'),
    ('Halal Certificate\nProducts:\nChocolate Dessert Whip','halal_certificate','certificate.pdf'),
    ('Halal Certificate\nDESCRIPTION:\nCODE:\n1\nChocolate Dessert Whip\n123456\nThis certificate confirms certification',
     'halal_certificate','certificate.pdf'),
])
def test_07_other_context_exclusions(case,text,kind,name):
    doc(case,text,kind=kind,name=name)
    result=project(case)
    assert not result['risk_keywords'] and result['context_exclusions']


def test_07_catalogue_actual_ingredients_remain_a_risk(case):
    doc(case, 'Product: Cheese\nIngredients:\nCheese\nCollagen', name='catalogue.pdf', kind='other')
    result = project(case)
    assert {'Cheese', 'Collagen'} <= {h['name'] for h in result['risk_keywords']}
    assert any(h['name'] == 'Cheese' for h in result['context_exclusions'])


@pytest.mark.parametrize('result,negative', [('음성',True),('불검출',True),('Negative',True),('확인중',False),('Positive',False)])
def test_07_pork_id_results(case,result,negative):
    doc(case,'시험결과\nPork-ID\n'+result,name='PORK-ID.pdf')
    found=project(case)
    assert bool(found['negative_declarations']) is negative
    assert bool([h for h in found['risk_keywords'] if h['needs_confirmation']]) is not negative


def test_08_10_matrix_products_and_milk_are_separate_from_finished_product(case):
    raw=workbook({'Form.4':[['No','Nama Bahan',None,'All production products'],
        [None,'KOR','ENG','Product A\nKefir'],[1,'우유','MILK','V'],[2,'Kefir',None,'V']],
        'Form.5':[['No','Nama Bahan',None,'Jenis Bahan','Produsen','Negara'],[None,'KOR','ENG'],
            [1,'우유','MILK','국산원유(우유100%)','Example Milk','Korea'],[2,'Kefir','Kefir','Dairy','Example Milk','Korea']]})
    parsed=intake.parse_file('combined.xlsx',raw)
    doc(case,str(parsed),parsed.parse_fields,name='combined.xlsx',kind='material_list')
    result=project(case)
    assert {r['name'] for r in result['rows']}=={'우유', 'Kefir'}
    milk = next(r for r in result['rows'] if r['name'] == '우유')
    assert any(s.get('material_type')=='국산원유(우유100%)' for s in milk['sources'])
    kefir = next(r for r in result['rows'] if r['name'] == 'Kefir')
    assert kefir['own_product'] and 'product_material_conflict' in kefir['risk_reasons']
    assert 'product_list' not in {x['doc_type'] for x in pe._intake_check(*case,'ko')['missing']}


def test_09_identical_hash_has_one_evidence_and_visible_duplicate(case):
    for name in ('folderA.pdf','folderB.pdf'):
        doc(case,'Collagen',{'material_names':['Collagen']},name=name,file_hash='same-sha256')
    result=project(case); assert len(result['rows'][0]['sources'])==1 and len(result['risk_keywords'])==1
    check=pe._intake_check(*case,'ko')
    assert len(check['documents'])==2 and check['documents'][1]['status']=='duplicate'
    assert '중복 파일' in pe._intake_mail(case[1].case_id,check)[1]
    assert len(pe._build_draft(*case, pe._documents(case[0],case[1].case_id))['document_ids'])==1
    db, c = case
    docs = pe._documents(db, c.case_id)
    revision = pe._revision(db, c.case_id, docs)
    db.add(models.MaterialMeasurement(case_id=c.case_id, document_id=docs[1].document_id,
                                     param_key='ethanol_pct', value=95, verdict='fail')); db.commit()
    assert pe._revision(db, c.case_id, docs) != revision
    draft = pe._build_draft(db, c, docs)
    assert draft['recommendation'] == 'ready'
    assert not any(g['blocking'] for g in draft['grounds'])
    assert any(g['code'] == 'HALAL_MEASUREMENT_SOURCE_REVIEW' for g in draft['grounds'])


def test_shared_main_mode_control_against_1c99df6(monkeypatch):
    monkeypatch.delenv('GLHAC_EDITION',raising=False)
    old=origin('app/intake.py')
    for text in ('Lead 0.1 ppm','Ethanol result: 0.2%','Porcine DNA: Detected','Porcine DNA: Negative','PORK-ID: Negative'):
        assert intake.extract_measurements(text)==old.extract_measurements(text)
    bad='Arsenic\n3 % Acetic acid'
    assert old.extract_measurements(bad)['arsenic_ppm']==30000
    # 범위 축소(2026-12-11 사용자 결정): 메인은 1c99df6 판독 그대로, 수정은 전용판에서만.
    assert intake.extract_measurements(bad)==old.extract_measurements(bad)
    monkeypatch.setenv('GLHAC_EDITION','preassess')
    assert intake._extract_measurements(bad).get('arsenic_ppm') is None
    monkeypatch.delenv('GLHAC_EDITION',raising=False)
    previous=origin('app/screening.py'); previous._CACHE=screening._CACHE
    for text in ('Contains pork fat','Collagen','Magnesium stearate','Yeast culture medium'):
        assert screening.screen_text(text)['ontology_hits']==previous.screen_text(text)['ontology_hits']
    # Review 2 whitelist: unregistered 'crude' cannot mask alcohol, even beside vinegar.
    assert {h['uid'] for h in screening.screen_text('Vinegar crude alcohol')['ontology_hits']} == {
        'ing.vinegar', 'ing.ethanol'}
    for text in ('개 업 연 월 일','Probability of MOD/SEV=0.000'):
        assert previous.screen_text(text)['haram_hits'] and not screening.screen_text(text)['haram_hits']
