"""Round-three regressions: synthetic sources only, no mail/model/network calls."""
import copy
from datetime import date
import json
import subprocess
import types
import uuid

import fitz
import pytest

from app import cert_verify, intake, main as m, models, preassess_materials as pm
from app.manufacturing_report import parse as report_parse
from app.routers import preassess_edition as pe


NUMBER = 'ID01234567890123456'
BPJPH = ('SERTIFIKAT HALAL\nNomor Sertifikat\nCertificate Number\n' + NUMBER + 'العربية\n'
         'BADAN PENYELENGGARA JAMINAN PRODUK HALAL\nDiterbitkan 23 September 2025\n'
         'Daftar Produk / Product Name\nNama Produk/ Product Name\n1\nHyaluronic Acid')
REPORT = ('발급번호: SAMPLE-100\n식품ㆍ식품첨가물 품 목 제 조 보 고 서\n'
          '명칭(상호) 예시유업 (EXAMPLE MILK)  영업허가번호 1234\n'
          '제품명 발효유  등록요청 품목제조보고번호 12345\n'
          '원재료명 또는 성분명 및 배합비율\n'
          '1 |우유  95.00%\n2 | 젤라틴  5.00%\n'
          '2. 영양성분\n1 |콜레스테롤  10 mg\n')


@pytest.fixture(autouse=True)
def edition_contract(monkeypatch):
    # These regression scenarios exercise the dedicated edition; OFF cases
    # explicitly remove/override this switch and compare the reference commit.
    monkeypatch.setenv('GLHAC_EDITION', 'preassess')


@pytest.fixture
def case(monkeypatch):
    monkeypatch.setenv('GLHAC_EDITION', 'preassess')
    monkeypatch.setattr(intake.ai_local, 'provider', lambda: 'none')
    monkeypatch.setattr(intake.ai_local, 'llm_json', lambda *a, **k: {'error': 'LLM_UNAVAILABLE'})
    with m.SessionLocal() as db:
        oid = uuid.uuid4().hex
        db.add(models.Org(org_id=oid, name='예시유업')); db.flush()
        c = models.CaseApplication(org_id=oid, company_name='예시유업')
        db.add(c); db.commit()
        yield db, c


def save(case, name, result, text, **kwargs):
    db, c = case
    d = models.DocumentAsset(case_id=c.case_id, filename=name, doc_type=result['doc_type'],
        confidence=result.get('confidence', .99), fields=result['fields'], text_full=text, **kwargs)
    db.add(d); db.commit()
    return d


def codes(doc):
    return {r['code'] for r in m._problem_document_reasons(doc)}


@pytest.mark.parametrize('label', ['Expiry Date', 'Valid until', 'Berlaku sampai', '유효기간', '만료일'])
@pytest.mark.parametrize('token', ['28-Sep-2026', '28/09/2026', '2026-09-28', '2026년 9월 28일', '28 September 2026'])
def test_labelled_expiry_formats_and_evidence(label, token):
    text = f'Certificate No.: HQ-12345678\nIssue Date: 20-Jul-2026 Current Cycle Start Date: 31-Jul-2023 {label}: {token}\nHFA'
    fields = {'expiry_date': None, '_field_meta': {'expiry_date': {'source': 'ai', 'accepted': False}},
              '_missing_fields': ['expiry_date']}
    r = intake._parsed_result({'doc_type': 'halal_certificate', 'confidence': .99, 'fields': fields}, text)
    f = r['fields']
    assert f['expiry_date'] == '2026-09-28'
    assert f['_field_meta']['expiry_date']['evidence'] == f'{label}: {token}'
    assert f['_field_meta']['expiry_date']['checks']['in_source'] is True
    assert not f.get('_missing_fields')
    assert 'expired' in cert_verify.certificate_evidence_issues({'doc_type': 'halal_certificate', 'text': text, 'fields': f}, date(2026, 12, 11))


@pytest.mark.parametrize('token,expected', [('12 Mei 2027', '2027-05-12'), ('12 Agustus 2027', '2027-08-12'),
                                         ('12 Oktober 2027', '2027-10-12'), ('12 Desember 2027', '2027-12-12')])
def test_indonesian_months(token, expected):
    assert intake._deterministic_fields('halal_certificate', 'Berlaku sampai ' + token)['expiry_date'] == expected


def test_adjacent_dates_invalid_dates_and_existing_values():
    text = 'Expiry Date: 28-Sep-2026 Issue Date: 20-Jul-2026\nValid until: 28-Sep-2026'
    assert intake._deterministic_fields('halal_certificate', text)['expiry_date'] == '2026-09-28'
    for token in ('31-Feb-2026', 'unreadable Issue Date: 2026-09-28', '\nIssue Date: 2026-09-28'):
        assert not intake._deterministic_fields('halal_certificate', 'Expiry Date: ' + token).get('expiry_date')
    assert intake._deterministic_fields('halal_certificate', '유효기간: 2023-01-01 ~ 2026-09-28')['expiry_date'] == '2026-09-28'
    f = {'expiry_date': '2099-01-01', '_llm_error': 'TIMEOUT', '_missing_fields': ['expiry_date']}
    r = intake._parsed_result({'doc_type': 'halal_certificate', 'confidence': .1, 'fields': f}, text)
    assert r['fields']['expiry_date'] == '2026-09-28'
    assert r['fields']['_llm_error'] == 'TIMEOUT' and r['confidence'] == 0
    assert r['fields']['_field_meta']['expiry_date']['previous']['value'] == '2099-01-01'
    original = {'expiry_date': '2026-09-28', '_field_meta': {'expiry_date': {'source': 'ai', 'evidence': text}}}
    copy_fields = copy.deepcopy(original)
    intake._supplement_halal_fields(copy_fields, text)
    assert copy_fields['_field_meta']['expiry_date'] == original['_field_meta']['expiry_date']


@pytest.mark.parametrize('value', [None, '2099-01-01'])
def test_ai_response_with_field_metadata_is_supplemented(case, monkeypatch, value):
    text = 'HALAL CERTIFICATE\nCertificate No: HQ-12345678\nExpiry Date: 28-Sep-2026\nHFA'
    monkeypatch.setattr(intake.ai_local, 'provider', lambda: 'openai')
    monkeypatch.setattr(intake.ai_local, 'llm_json', lambda *a, **k: {
        'doc_type': 'halal_certificate', 'confidence': .9,
        'fields': {'cert_no': 'HQ-12345678', 'issuer': 'HFA', 'expiry_date': value}})
    r = intake.parse_typed_text('halal_certificate', 'halal.pdf', text)
    assert r['fields']['expiry_date'] == '2026-09-28'
    assert r['fields']['_field_meta']['expiry_date']['checks']['in_source'] is True
    assert not r['fields'].get('_missing_fields')
    monkeypatch.setattr(intake.ai_local, 'provider', lambda: 'none')
    verified = intake.verify_extraction('halal_certificate', 'halal.pdf', text, r['fields'])
    assert not any(i.get('field') == 'expiry_date' for i in verified.get('field_issues', []))


def test_conflicting_expiry_labels_keep_every_source():
    text = 'Expiry Date: 2026-09-28\nExpiry Date: 2027-09-28'
    fields = {}
    intake._supplement_halal_fields(fields, text)
    assert not fields.get('expiry_date')
    assert len(fields['_certificate_expiry_candidates']) == 2


def test_bpjph_number_format_nonblocking_and_link_unchanged(case):
    r = intake.parse_typed_text('halal_certificate', 'halal.pdf', BPJPH)
    assert r['fields']['cert_no'] == NUMBER and r['fields']['issuer'] == 'BPJPH'
    assert not r['fields'].get('_missing_fields') and r['confidence'] >= .5
    d = save(case, 'halal.pdf', r, BPJPH)
    assert 'CERT_EXPIRY_UNKNOWN' not in codes(d)
    assert 'FIELDS_MISSING' not in codes(d)
    assert pm.certificate_products(d) == ['Hyaluronic Acid']
    assert pm.certificate_facts(d)['validity'] == 'not_verified'
    result = cert_verify.verify(NUMBER, [{'doc_type': d.doc_type, 'fields': d.fields, 'text': BPJPH}])
    assert not cert_verify.promotes(result)
    draft = pe._build_draft(*case, [d])
    note = next(g for g in draft['grounds'] if g['code'] == 'CERT_NO_EXPIRY_BPJPH')
    assert note['blocking'] is False and note['severity'] == 'info'
    # No document issue: absence of other required documents is a separate condition.
    assert not any(g['code'] in ('CERT_EXPIRY_UNKNOWN', 'FIELDS_MISSING') for g in draft['grounds'])
    check = pe._intake_check(*case, 'ko')
    assert 'CERT_NO_EXPIRY_BPJPH' not in json.dumps(check)
    assert not any(a['code'] == 'certificate_renewal' for a in check['actions'])


@pytest.mark.parametrize('text,fields', [
    (BPJPH + '\nExpiry Date:', {}), (BPJPH + '\nBerlaku sampai tidak terbaca', {}),
    (BPJPH.replace('BADAN PENYELENGGARA JAMINAN PRODUK HALAL', 'MUI'), {}),
    (BPJPH.replace(NUMBER, NUMBER + '9'), {}), (BPJPH.replace(NUMBER, NUMBER[:-1]), {}),
    (BPJPH, {'_ocr_error': 'TIMEOUT'}), (BPJPH, {'_truncated': {'pages': 1}}),
    (BPJPH, {'_analysis': {'partial': True}}), (BPJPH, {'_cert_not_valid': 'void'}),
    (BPJPH, {'expiry_date': 'bad value'})])
def test_bpjph_exception_requires_complete_source(text, fields):
    assert not intake.bpjph_no_expiry_format(text, fields)
    assert 'expiry_unknown' in cert_verify.certificate_evidence_issues({'doc_type': 'halal_certificate', 'text': text, 'fields': fields})


def test_bpjph_expired_and_ai_errors_remain(case):
    text = BPJPH + '\nExpiry Date: 2021-08-31'
    r = intake.parse_typed_text('halal_certificate', 'halal.pdf', text)
    r['fields']['_llm_error'] = 'BAD_RESPONSE'
    d = save(case, 'halal.pdf', r, text)
    assert {'AI_ERROR', 'CERT_EXPIRED'} <= codes(d)
    assert not intake.bpjph_no_expiry_format(text, d.fields)


@pytest.mark.parametrize('lang', ['ko', 'en', 'id'])
def test_renewal_actions_and_mail_include_expired_invalid_once(case, lang):
    text = 'HALAL CERTIFICATE\nCertificate No: HQ-12345678\nExpiry Date: 2021-08-31\nHFA'
    r = intake.parse_typed_text('halal_certificate', 'expired.pdf', text)
    save(case, 'expired.pdf', r, text, file_hash='same')
    save(case, 'duplicate.pdf', r, text, file_hash='same')
    invalid = 'VOID HALAL CERTIFICATE\nCertificate No: HQ-98765432'
    save(case, 'void-halal.pdf', intake.parse_typed_text('halal_certificate', 'void-halal.pdf', invalid), invalid)
    check = pe._intake_check(*case, lang)
    actions = [a for a in check['actions'] if a['code'] == 'certificate_renewal']
    assert len(actions) == 2
    expired = next(a for a in actions if a['reason'] == 'expired')
    assert len(expired['documents']) == 1
    assert 'expired.pdf / HQ-12345678' in expired['text']
    _, body, markup = pe._intake_mail(case[1].case_id, check)
    for action in actions:
        for document in action['documents']:
            assert document['filename'] in body and document['cert_no'] in body
            assert document['filename'] in markup and document['cert_no'] in markup
    assert pe._dictionary()[lang]['intake_mail_action_certificate_renewal'] in body
    assert not any(w in json.dumps(actions, ensure_ascii=False).lower() for w in ('haram', 'mushbooh', '위험', 'reject', 'verdict'))


def test_manufacturing_report_type_materials_owner_and_product_evidence(case):
    r = intake.classify('upload.pdf', REPORT)
    assert r['doc_type'] == 'coa_msds'
    assert r['fields']['material_names'] == ['우유', '젤라틴']
    assert 'product_names' not in r['fields']
    d = save(case, 'own-report.pdf', r, REPORT)
    sources = pe._intake_sources(*case, [d])
    assert '발효유' in sources['aggregate']['products']
    check = pe._intake_check(*case, 'ko')
    assert 'product_list' in check['documents'][0]['auxiliary_doc_types']
    assert 'product_list' not in {row['doc_type'] for row in check['missing']}
    case[1].company_name = '다른업체'; case[0].commit()
    assert not pe._report_products(d, case[1].company_name)
    assert '발효유' not in pe._intake_sources(*case, [d])['aggregate']['products']
    assert any('젤라틴' in row['original_names'] for row in pm.project(sources)['rows'])


def test_manufacturing_title_requires_top_lines_and_is_not_a_reference(case):
    assert intake.refine_doctype_reason('anything.pdf', 'product_list', REPORT)[0] == 'coa_msds'
    assert report_parse(REPORT.replace('품 목 제 조 보 고 서', '품 목\n제 조\n보 고 서'))
    assert not report_parse('참고 자료\n첨부서류: 품목제조보고서\n' + REPORT.split('\n', 2)[2])
    assert not report_parse(('일반 본문\n' * 12) + REPORT)
    assert report_parse(('일반 본문\n' * 30) + '\f' + REPORT)
    text = '품목제조보고서\n제품명 사과식초\n원재료명 또는 성분명\n뒤쪽에 기재'
    r = intake.classify('upload.pdf', text)
    assert not r['fields'].get('material_names')
    d = save(case, 'front-only.pdf', r, text)
    assert 'MANUFACTURING_COMPOSITION_UNREAD' in {g['code'] for g in pe._build_draft(*case, [d])['grounds']}


def test_manufacturing_table_preserves_bracketed_composition_and_review_rows():
    text = ('품목제조보고서\n원재료명 또는 성분명 및 배합비율\n'
            '1 | 혼합소금 [천일염(호주산) 100%]  80%\n2 | 정제염(중국산)  20%혼합\n'
            '3 | 젤라틴 [일부 판독\n용도 용법\n1 |영양성분 10%')
    report = report_parse(text)
    assert [i['name'] for i in report['ingredients']] == ['혼합소금 [천일염(호주산) 100%]', '정제염(중국산)']
    assert report['unread_rows'] and not report['composition_read']


def test_report_pdf_wrapper_ocr_is_limited_to_requested_document(monkeypatch):
    with fitz.open() as pdf:
        pg = pdf.new_page()
        # Native print header plus embedded image, like a printed email attachment.
        pg.insert_text((50, 30), '2025-12-11 14:14 https://mail.example.test 1/1')
        import base64
        png = base64.b64decode('iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+jRZkAAAAASUVORK5CYII=')
        pg.insert_image(fitz.Rect(50, 50, 200, 200), stream=png)
        raw = pdf.tobytes()
    calls = []
    monkeypatch.setattr(intake, '_ocr_bytes', lambda *a: calls.append(True) or REPORT)
    normal = intake.parse_file('ordinary.pdf', raw)
    assert not calls and 'mail.example' in normal
    report = intake.parse_file('품목제조보고서.pdf', raw)
    assert calls == [True] and report_parse(report)


def test_main_off_origin_unchanged_and_explicit_deltas(monkeypatch):
    monkeypatch.delenv('GLHAC_EDITION', raising=False)
    monkeypatch.setattr(intake.ai_local, 'provider', lambda: 'none')
    origin = types.ModuleType('app._round3_origin'); origin.__package__ = 'app'
    origin.__file__ = intake.__file__
    exec(compile(subprocess.check_output(['git', 'show', '1c99df6:app/intake.py'], text=True), 'origin_intake.py', 'exec'), origin.__dict__)
    for name, text in [('MSDS.pdf', 'Safety Data Sheet\nWater'), ('공정도.pdf', 'Mix -> Pack'),
                       ('ordinary.pdf', 'Generic notes'), ('할랄 인증서.pdf', 'HALAL CERTIFICATE\nCertificate No: HQ-12345678\nExpiry Date: 2099-01-01\nMUI')]:
        assert intake.refine_doctype_reason(name, None, text) == origin.refine_doctype_reason(name, None, text)
    standard = 'Certificate No: HQ-12345678\nExpiry Date: 2099-01-01\nMUI'
    assert intake._deterministic_fields('halal_certificate', standard) == origin._deterministic_fields('halal_certificate', standard)
    changed = standard.replace('2099-01-01', '28-Sep-2026')
    assert not origin._deterministic_fields('halal_certificate', changed).get('expiry_date')
    assert intake._deterministic_fields('halal_certificate', changed) == origin._deterministic_fields('halal_certificate', changed)
    assert origin.refine_doctype_reason('upload.pdf', 'other', REPORT)[0] == 'other'
    assert intake.refine_doctype_reason('upload.pdf', 'other', REPORT) == origin.refine_doctype_reason('upload.pdf', 'other', REPORT)


def test_i18n_new_keys_match_all_languages():
    dictionary = pe._dictionary()
    for key in ('intake_action_certificate_expired', 'intake_action_certificate_invalid_status',
                'certificate_no_expiry_bpjph', 'manufacturing_report_evidence', 'manufacturing_composition_unread'):
        assert all(dictionary[lang][key] for lang in ('ko', 'en', 'id'))
