"""운영 패키지 회귀: 실제 추출→집계→재처리/업로드 저장 경로, 외부 AI는 고정 응답."""

import pytest as _merge_pytest

@_merge_pytest.fixture(autouse=True)
def _merge_edition_mode(monkeypatch):
    monkeypatch.setenv("GLHAC_EDITION", "preassess")
    # Exercise shared legacy handlers under the feature policy. The edition
    # allowlist is covered separately by test_preassess_edition; it deliberately
    # hides these legacy routes from the pre-assessment UI.
    from app.routers.preassess_edition import EditionMiddleware
    async def shared_handlers(self, scope, receive, send):
        return await self.app(scope, receive, send)
    monkeypatch.setattr(EditionMiddleware, "__call__", shared_handlers)

import base64
import copy
import io
import json
import os
from time import perf_counter
import zipfile

import pytest
from fastapi.testclient import TestClient
from openpyxl import Workbook

import app.main as m
from app import intake, models

# 20만 자 입력의 처리 시간 상한(선형성 회귀 감시). 3초는 개발 맥 기준이고, 공유 CI 러너는 같은 선형 작업이
# 2배 남짓 느리다(재처리 경로 실측: 맥 2.3초 · GitHub 러너 5.3초). 러너에선 GLHAC_PERF_SCALE 로 배율을 준다 —
# 역추적·이차 시간 회귀는 20만 자에서 수십 초~분 단위라 배율을 줘도 그대로 잡힌다.
PERF_BUDGET = 3.0 * float(os.environ.get('GLHAC_PERF_SCALE', '1'))

KO = '닥토필 프로페셔널 포 페이스'
EN = 'DactorPeel Professional for Face'
PAIR_TEXT = f'Product list\n제품명(국문): {KO}\nProduct name (English): {EN}\n'
NAMES = ['Water', 'Alcohol Denat.', 'Glycerin', 'Butylene Glycol', 'Propanediol',
         'Betaine', 'Niacinamide', 'Panthenol', 'Allantoin', 'Sodium Hyaluronate',
         'Carbomer', 'Arginine', 'Citric Acid', 'Sodium Citrate', 'Disodium EDTA',
         'Ethylhexylglycerin', 'Caprylyl Glycol', 'Pentylene Glycol', 'Sodium PCA',
         'Trehalose', 'Glucose', 'Fructose', 'Sucrose', '1,2-Hexanediol', 'Lactobacillus Ferment Lysate',
         'Sodium Lactate', 'Lactic Acid', 'Adenosine', 'Tocopherol', 'Silica']


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    monkeypatch.setattr(m, '_AUTOPARSE', False)
    monkeypatch.setattr(m, 'verify_enqueue', lambda *a, **kw: False)
    monkeypatch.setattr(intake, '_ZIP_LOOKUP', False)
    monkeypatch.setattr(intake.ai_local, 'provider', lambda: 'openai')
    monkeypatch.setattr(intake.ai_local, 'llm_json', lambda *a, **kw: pytest.fail('가짜 AI 응답 필요'))


@pytest.fixture
def case():
    with m.SessionLocal() as db:
        c = models.CaseApplication(org_id='org_demo', company_name='PT Package Regression')
        db.add(c)
        db.commit()
        yield db, c


def reply(monkeypatch, kind, fields):
    monkeypatch.setattr(intake.ai_local, 'llm_json', lambda *a, **kw: {
        'doc_type': kind, 'confidence': .95, 'fields': copy.deepcopy(fields)})


def reprocess(case, monkeypatch, text, fields, kind='coa_msds', doc=None, apply=True):
    db, c = case
    reply(monkeypatch, kind, fields)
    if doc is None:
        doc = models.DocumentAsset(case_id=c.case_id, filename=('MSDS.txt' if kind=='coa_msds' else 'product_list.txt'),
            doc_type=kind, content_b64=base64.b64encode(text.encode()).decode())
        db.add(doc)
        db.commit()
    result = m._reprocess_doc(db, doc, c, apply=apply)
    return doc, result


def names(db, c, model):
    return [row.name for row in db.query(model).filter_by(case_id=c.case_id)]


@pytest.mark.parametrize('name', ['Prosciutto', 'Vodka'])
def test_p1_1_risky_test_row_survives_and_blocks_http(case, monkeypatch, name):
    db, c = case
    risk = m.screening.screen_merged(name)
    uid = {'Prosciutto': 'ing.pork', 'Vodka': 'ing.ethanol_beverage'}[name]
    assert (risk['status'], risk['severity'], risk['matched_uid']) == ('haram', 'high', uid)
    c.status, c.pathway = 'self_declaration_submitted', 'reguler'
    db.commit()
    reprocess(case, monkeypatch, f'Material Safety Data Sheet\nParameter | Result\n{name} | Present',
              {'material_names': [name]})
    assert not names(db, c, models.Material)
    assert name in {x['value'] for x in m._pending_extractions(db, c.case_id)}
    with TestClient(m.app) as client:
        token = client.post('/auth/login', json={'username': 'admin', 'password': 'admin'}).json()['token']
        response = client.post(f'/cases/{c.case_id}/transition',
                               headers={'Authorization': 'Bearer ' + token},
                               json={'to_state': 'committee_verification'})
    assert response.status_code == 409, response.text
    assert any(x['code'] == 'PENDING_CRITICAL_MATERIAL' and name in x['materials']
               for x in response.json()['detail']['blockers'])
    db.refresh(c)
    assert c.status == 'self_declaration_submitted'


def paired_document(ko, en, filename):
    return {'doc_type': 'product_list', 'filename': filename,
            'text_full': f'제품명: {ko} / {en}', 'fields': {'product_names': [ko, en]}}


# 075d114 감사 원재료 엑셀과 같은 50개 표기, 정규화 뒤 47종.
STRUCTURAL_NAMES = [
    'Tepung terigu', 'Gula pasir', 'Lemak babi', 'Gelatin sapi', 'Minyak babi', 'Angciu',
    'Arak masak', 'Rhum', 'Mirin', 'Kuas bulu babi', 'Etanol', 'Alkohol', 'Lard', 'L a r d', 'Lardd',
    'Pork fat', 'Porc', 'Gelatine', 'Gélatine', 'E120', 'E-120', 'E 120', 'E471', 'Karmin', 'Kochineal',
    'Darah', 'Babi', 'B4bi', 'Wine vinegar', 'Cuka anggur', 'Shortening', 'Emulsifier (E471)', 'Rum flavour',
    'Bacon flavour', 'Ham', 'Hamburger', 'Champagne', 'Sake', 'Tuak', 'Brem', 'Khamr', 'Collagen', 'Kolagen',
    'Plasma', 'L-cysteine', 'E920', 'Whey', 'Rennet', 'Pepsin', 'Lipase',
]


def _round3_ingest(case, monkeypatch, route, text, candidates):
    db, c = case
    fields = {'material_names': candidates, '_sources': {'material_names': 'ai'}}
    if route == 'aggregate':
        doc = {'doc_type': 'coa_msds', 'filename': 'MSDS.txt', 'text_full': text, 'fields': fields}
        agg = intake.aggregate_fields([doc])
        applied = m._apply_intake_autofill(db, c, {'classified': [doc], 'extracted': agg},
            base_fields_by_id={did: copy.deepcopy(fields or {}) for did, fields in
                db.query(models.DocumentAsset.document_id, models.DocumentAsset.fields).filter_by(case_id=c.case_id)})
        db.commit()
        return applied
    if route == 'reprocess':
        return reprocess(case, monkeypatch, text, fields)[1]['applied']
    reply(monkeypatch, 'coa_msds', {'material_names': candidates})
    with TestClient(m.app) as client:
        token = client.post('/auth/login', json={'username': 'applicant1', 'password': 'pw'}).json()['token']
        response = client.post(f'/cases/{c.case_id}/parse-file',
            headers={'Authorization': 'Bearer ' + token}, json={
                'doc_type': 'coa_msds', 'filename': 'MSDS.txt',
                'file_b64': base64.b64encode(text.encode()).decode()})
        assert response.status_code == 200, response.text
    db.expire_all()
    applied = response.json()['applied']
    return {'materials': applied['materials_added'], 'pending': applied['materials_pending']}


ROUND4_HEADINGS = [
    'FIRST AID', 'Test solution', 'Solubility', 'Pertolongan pertama',
    'first aid', 'test solution', 'solubility', 'pertolongan pertama',
    'First aid:', '응급조치', 'Sifat fisik', 'sifat fisik',
    'Unlisted heading', '알 수 없는 제목', 'Judul lain',
]


@pytest.fixture
def round4_http():
    with TestClient(m.app) as client:
        headers = {}
        for role in ('applicant', 'operator'):
            response = client.post('/auth/login', json={'username': role + '1', 'password': 'pw'})
            assert response.status_code == 200, response.text
            headers[role] = {'Authorization': 'Bearer ' + response.json()['token']}
        yield client, headers


def _round4_product_request(case, monkeypatch, http, route, text, fields,
                            kind='coa_msds', doc_id=None, apply=True):
    db, c = case
    client, headers = http
    reply(monkeypatch, kind, fields)
    if route == 'reprocess':
        response = client.post(f'/documents/{doc_id}/reprocess?apply={str(apply).lower()}',
                               headers=headers['operator'])
    else:
        if route.startswith('intake-zip'):
            out = io.BytesIO()
            with zipfile.ZipFile(out, 'w') as archive:
                archive.writestr('MSDS.txt', text)
                archive.writestr('MSDS-copy.txt', text + '\n')
            body = {'zip_b64': base64.b64encode(out.getvalue()).decode()}
        else:
            body = {'doc_type': kind, 'filename': 'MSDS.txt' if kind == 'coa_msds' else 'product_list.txt',
                    'file_b64': base64.b64encode(text.encode()).decode()}
        response = client.post(f'/cases/{c.case_id}/{route}', headers=headers['applicant'], json=body)
    assert response.status_code == 200, response.text
    if route.endswith('-stream'):
        events = [json.loads(line[6:]) for line in response.text.splitlines() if line.startswith('data: ')]
        assert events[-1]['type'] == 'result', response.text
        assert not any(event['type'] == 'error' for event in events), response.text
    db.expire_all()
    return response


def _round4_pending_products(case, http):
    _, c = case
    client, headers = http
    response = client.get(f'/cases/{c.case_id}/pending-extractions', headers=headers['applicant'])
    assert response.status_code == 200, response.text
    return [item['value'] for item in response.json()['items'] if item['kind'] == 'product_names']


def _round5_material_http(case, monkeypatch, http, route, text, candidates):
    db, c = case
    doc_id = None
    if route == 'reprocess':
        doc = models.DocumentAsset(case_id=c.case_id, filename='MSDS.txt', doc_type='coa_msds',
                                   content_b64=base64.b64encode(text.encode()).decode())
        db.add(doc)
        db.commit()
        doc_id = doc.document_id
    return _round4_product_request(case, monkeypatch, http, route, text,
                                   {'material_names': candidates}, doc_id=doc_id)


FLAT_MSDS_NAMES = ['Lactobacillus Ferment Lysate', 'Water', 'Olive Oil PEG-8 Esters',
                   'Alcohol Denat.', 'Glycerin', 'Niacinamide', 'Limonene', 'Citral']
FLAT_MSDS = (
    'Material Safety Data Sheet 1. PRODUCT IDENTIFICATION Product name : Face Serum '
    '2. COMPOSITION/INFORMATION ON INGREDIENTS Ingredients : ' + ', '.join(FLAT_MSDS_NAMES) +
    ' 3. HAZARDS IDENTIFICATION Main Hazards : None '
    '4. First-AID MEASURES Eye contact : Rins immediately with plenty of water. '
    'INGESTION : Give to drink water. 9. PHYSICAL AND CHEMICAL PROPERTIES Solubility : water.'
)


def _single_product_ingest(case, monkeypatch, http, route, candidates, *, source_name=None):
    text = 'Ingredients: ' + ', '.join(candidates) + ' 3. HAZARDS IDENTIFICATION'
    if source_name:
        text = f'Product name: {source_name}\n' + text
    if route in ('aggregate', 'parse-file', 'reprocess'):
        return _round3_ingest(case, monkeypatch, route, text, candidates)
    if route != 'apply':
        return _round4_product_request(case, monkeypatch, http, route, text, {'material_names': candidates})
    db, c = case
    reprocess(case, monkeypatch, text, {'material_names': candidates}, apply=False)
    client, headers = http
    response = client.post(f'/cases/{c.case_id}/pending-extractions/apply',
        headers=headers['applicant'], json={'values': candidates})
    assert response.status_code == 200, response.text
    db.expire_all()
    return response.json()['applied']


P1_ROUTES = ['aggregate', 'parse-file', 'reprocess', 'intake-zip', 'intake-zip-stream', 'apply']


def _p1_ingest(case, monkeypatch, http, route, text, fields):
    db, c = case
    if route == 'aggregate':
        doc = {'doc_type': 'coa_msds', 'filename': 'MSDS.txt', 'text_full': text, 'fields': fields}
        result = m._apply_intake_autofill(db, c, {
            'classified': [doc], 'extracted': intake.aggregate_fields([doc])},
            base_fields_by_id={did: copy.deepcopy(fields or {}) for did, fields in
                db.query(models.DocumentAsset.document_id, models.DocumentAsset.fields).filter_by(case_id=c.case_id)})
        db.commit()
        return result
    if route == 'reprocess':
        return reprocess(case, monkeypatch, text, fields)[1]['applied']
    if route == 'apply':
        reprocess(case, monkeypatch, text, fields, apply=False)
        client, headers = http
        response = client.post(f'/cases/{c.case_id}/pending-extractions/apply',
            headers=headers['applicant'], json={'values': fields['material_names']})
        assert response.status_code == 200, response.text
        db.expire_all()
        return response.json()['applied']
    return _round4_product_request(case, monkeypatch, http, route, text, fields)


INCI_60 = NAMES + [
    'Camellia Sinensis Leaf Extract', 'Centella Asiatica Extract', 'Chamomilla Recutita Flower Extract',
    'Ceramide NP', 'Aloe Barbadensis Extract', 'Sodium Acetylated Hyaluronate',
    'Glycyrrhiza Glabra Root Extract', 'Ceramide AP', 'Polygonum Cuspidatum Root Extract',
    'Portulaca Oleracea Extract', 'Houttuynia Cordata Extract', 'Ceramide EOP',
    'Lavandula Angustifolia Oil', 'Palmitoyl Tripeptide-1', 'Sodium Hyaluronate Crosspolymer',
    'Acrylates/C10-30 Alkyl Acrylate', 'Saccharomyces Ferment Filtrate', 'Bifida Ferment Lysate',
    'Galactomyces Ferment Filtrate', 'Hydrolyzed Hyaluronic Acid', 'Hydrolyzed Collagen',
    'Cetearyl Ethylhexanoate', 'Caprylic/Capric Triglyceride', 'Polyglyceryl-10 Laurate',
    'Polyglyceryl-10 Myristate', 'PEG-60 Hydrogenated Castor Oil', 'Acrylates Copolymer',
    'Sodium Polyacrylate', 'Cyclomethicone', 'Chlorphenesin',
]


