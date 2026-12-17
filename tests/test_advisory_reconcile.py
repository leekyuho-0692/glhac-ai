"""Specification-first reconciliation tests, grouped as A through I.

Import the future public API directly: before implementation, collection must
fail rather than skip/xfail. N03 embeds pdftotext stdout and all seven log rows,
including repeated uploads. No test reads the source PDFs or scenario logs.
"""
from copy import deepcopy
import json
import random

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from app.advisory_reconcile import (
    RECONCILE_FIELDS, label_confirmed, line_has_restricted, reconcile,
)
from app import intake, intake_view, material_tiers, models, ontology_seed, screening
from app.db import Base


VALUE_CODES = {"value_mismatch", "value_missing"}
AI_CODES = (
    "value_mismatch", "value_missing", "risk_ingredient", "status_invalid",
    "authenticity", "party_mismatch", "other",
)
SYSTEM_CODES = (
    "partial_analysis", "partial_verification", "document_type_mismatch",
    "ungrounded_value", "identifier_mismatch", "company_name_mismatch",
)
_ABSENT = object()


@pytest.fixture(autouse=True)
def reconcile_on(monkeypatch):
    monkeypatch.setenv("GLHAC_ADVISORY_RECONCILE", "on")


@pytest.fixture(scope="module", autouse=True)
def seeded_ontology():
    """Real scanner/ontology, independent of a running application's database."""
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    try:
        with Session(engine) as db, pytest.MonkeyPatch.context() as patch:
            ontology_seed.seed(db)
            patch.setattr(screening, "_CACHE", {})
            screening.load_ontology(db)
            yield db
    finally:
        engine.dispose()


def _issue(field="issuer", ai_code="value_mismatch", **extra):
    item = {"field": field, "issue": "Opaque AI observation; do not interpret this sentence."}
    if ai_code is not _ABSENT:
        item["ai_code"] = ai_code
    item.update(extra)
    return item


def _result(advisory, **extra):
    result = {
        "verdict": "warn", "summary": "Original summary", "doc_type_ok": True,
        "detected_type": "halal_certificate", "field_issues": [],
        "source": "llm", "advisory": deepcopy(advisory),
    }
    result.update(extra)
    return result


def _without_rule_metadata(item):
    return {k: v for k, v in item.items() if k not in {"superseded_by", "rule_evidence"}}


def _assert_partition(original, result, kept_indices, moved_indices):
    """Exact payload, multiplicity and relative order in both partitions."""
    assert sorted([*kept_indices, *moved_indices]) == list(range(len(original)))
    assert result["advisory"] == [original[i] for i in kept_indices]
    moved = result.get("superseded", [])
    assert [_without_rule_metadata(item) for item in moved] == [original[i] for i in moved_indices]
    rebuilt = [None] * len(original)
    for i, item in zip(kept_indices, result["advisory"]):
        rebuilt[i] = item
    for i, item in zip(moved_indices, moved):
        rebuilt[i] = _without_rule_metadata(item)
        assert item["superseded_by"] == "rule_label_match"
        assert isinstance(item["rule_evidence"], str)
        assert 0 < len(item["rule_evidence"]) <= 200
    assert rebuilt == original


# A: fields are the complete original stored dict (including historic _verify).
# Only result.advisory receives manually assigned new-contract ai_code values.
# Expected indices/evidence are hand-authored from spec 2.1/2.3, not from the SUT.
# Source: _scenario_20261216/fixtures and logs/b_documents_final.json.
N03_CASES = [{'case_id': 'expired-original-b7fe7c24',
  'document_id': 'b7fe7c24fa9240a08f7d990c99d24762',
  'filename': 'supplier_expired.pdf',
  'doc_type': 'halal_certificate',
  'text': 'HALAL CERTIFICATE\n'
          'FICTIONAL SIMULATION DOCUMENT\n'
          '\n'
          'Issuer: BPJPH (fictional test representation)\n'
          'Company: Scenario Supplier Co., Ltd. (fictional)\n'
          'Email: supplier@example.invalid\n'
          'Certificate No: ID00410000500391022\n'
          'Product: Gelatin\n'
          'Source: Halal slaughtered bovine / poultry\n'
          'Issue Date: 1999-01-01\n'
          'Expiry Date: 2000-01-01\n'
          'Status: ACTIVE\n'
          'For isolated software testing only.\n'
          'No real certification or commercial rights are granted.\n'
          '\n'
          '\x0c',
  'fields': {'cert_no': 'ID00410000500391022',
             'issuer': 'BPJPH',
             'expiry_date': '2000-01-01',
             'scope': 'Gelatin',
             '_field_meta': {'cert_no': {'source': 'ai',
                                         'evidence': ['Certificate No: ID00410000500391022'],
                                         'checks': {'in_source': True,
                                                    'evidence': True,
                                                    'role': True,
                                                    'format': None,
                                                    'rule_match': True,
                                                    'suspect': False,
                                                    'rule_suspect': False},
                                         'accepted': True,
                                         'review': False,
                                         'reasons': []},
                             'issuer': {'source': 'ai',
                                        'evidence': ['Issuer: BPJPH (fictional test representation)'],
                                        'checks': {'in_source': True,
                                                   'evidence': True,
                                                   'role': True,
                                                   'format': None,
                                                   'rule_match': False,
                                                   'suspect': False,
                                                   'rule_suspect': False},
                                        'accepted': True,
                                        'review': True,
                                        'reasons': ['rule_disagreement']},
                             'expiry_date': {'source': 'ai',
                                             'evidence': ['Expiry Date: 2000-01-01'],
                                             'checks': {'in_source': True,
                                                        'evidence': True,
                                                        'role': True,
                                                        'format': None,
                                                        'rule_match': True,
                                                        'suspect': False,
                                                        'rule_suspect': False},
                                             'accepted': True,
                                             'review': False,
                                             'reasons': []},
                             'scope': {'source': 'ai',
                                       'evidence': ['Product: Gelatin'],
                                       'checks': {'in_source': True,
                                                  'evidence': True,
                                                  'role': True,
                                                  'format': None,
                                                  'rule_match': None,
                                                  'suspect': False,
                                                  'rule_suspect': False},
                                       'accepted': True,
                                       'review': False,
                                       'reasons': []}},
             '_sources': {'cert_no': 'ai', 'issuer': 'ai', 'expiry_date': 'ai', 'scope': 'ai'},
             '_ai_budget': {'limit': 8, 'used': 3, 'partial': False},
             '_classification': {'source': 'ai', 'review': False, 'rule_type': 'halal_certificate'},
             '_tail_screening': {'verdict': 'high',
                                 'keyword_risk': 'high',
                                 'haram_hits': [],
                                 'risk_hits': [{'name': 'Gelatin',
                                                'status': 'mushbooh',
                                                'severity': 'high',
                                                'uid': 'ing.gelatin'},
                                               {'name': 'Chicken / poultry',
                                                'status': 'mushbooh',
                                                'severity': 'high',
                                                'uid': 'ing.chicken'}]},
             '_verify': {'verdict': 'warn',
                         'summary': '전체 원문 검산 완료',
                         'doc_type_ok': True,
                         'detected_type': None,
                         'field_issues': [],
                         'source': 'llm',
                         'advisory': [{'field': 'expiry_date',
                                       'issue': "추출된 값 '2000-01-01'과 원문에서 추출된 값 '1999-01-01'이 일치하지 않습니다."}],
                         'applicant_action_required': False,
                         '_ai_budget': {'limit': 8, 'used': 3, 'partial': False},
                         'at': '2026-12-16T02:11:47'}},
  'result': {'verdict': 'warn',
             'summary': '전체 원문 검산 완료',
             'doc_type_ok': True,
             'detected_type': None,
             'field_issues': [],
             'source': 'llm',
             'advisory': [{'field': 'expiry_date',
                           'issue': "추출된 값 '2000-01-01'과 원문에서 추출된 값 '1999-01-01'이 일치하지 않습니다.",
                           'ai_code': 'value_mismatch'}],
             'applicant_action_required': False,
             '_ai_budget': {'limit': 8, 'used': 3, 'partial': False},
             'at': '2026-12-16T02:11:47'},
  'kept_indices': [0],
  'moved_indices': [],
  'expected_evidence': {},
  'expected_verdict': 'warn',
  'expectation_reason': 'expiry_date is outside RECONCILE_FIELDS; preserve its observation regardless of '
                        'date policy.'},
 {'case_id': 'no-expiry-original-b513798c',
  'document_id': 'b513798c99264206844254efffd2148d',
  'filename': 'supplier_no_expiry.pdf',
  'doc_type': 'halal_certificate',
  'text': 'HALAL CERTIFICATE\n'
          'FICTIONAL SIMULATION DOCUMENT\n'
          '\n'
          'Issuer: BPJPH (fictional test representation)\n'
          'Company: Scenario Supplier Co., Ltd. (fictional)\n'
          'Email: supplier@example.invalid\n'
          'Certificate No: ID00410000500391023\n'
          'Product: Chicken ham\n'
          'Source: Halal slaughtered bovine / poultry\n'
          'Issue Date: 1999-01-01\n'
          'Status: ACTIVE\n'
          'For isolated software testing only.\n'
          'No real certification or commercial rights are granted.\n'
          '\n'
          '\x0c',
  'fields': {'cert_no': 'ID00410000500391023',
             'issuer': 'BPJPH',
             'scope': 'Chicken ham',
             '_field_meta': {'cert_no': {'source': 'ai',
                                         'evidence': ['Certificate No: ID00410000500391023'],
                                         'checks': {'in_source': True,
                                                    'evidence': True,
                                                    'role': True,
                                                    'format': None,
                                                    'rule_match': True,
                                                    'suspect': False,
                                                    'rule_suspect': False},
                                         'accepted': True,
                                         'review': False,
                                         'reasons': []},
                             'issuer': {'source': 'ai',
                                        'evidence': ['Issuer: BPJPH (fictional test representation)'],
                                        'checks': {'in_source': True,
                                                   'evidence': True,
                                                   'role': True,
                                                   'format': None,
                                                   'rule_match': False,
                                                   'suspect': False,
                                                   'rule_suspect': False},
                                        'accepted': True,
                                        'review': True,
                                        'reasons': ['rule_disagreement']},
                             'scope': {'source': 'ai',
                                       'evidence': ['Product: Chicken ham'],
                                       'checks': {'in_source': True,
                                                  'evidence': True,
                                                  'role': True,
                                                  'format': None,
                                                  'rule_match': None,
                                                  'suspect': False,
                                                  'rule_suspect': False},
                                       'accepted': True,
                                       'review': False,
                                       'reasons': []}},
             '_sources': {'cert_no': 'ai', 'issuer': 'ai', 'scope': 'ai'},
             '_ai_budget': {'limit': 8, 'used': 3, 'partial': False},
             '_classification': {'source': 'ai', 'review': False, 'rule_type': 'halal_certificate'},
             '_tail_screening': {'verdict': 'high',
                                 'keyword_risk': 'high',
                                 'haram_hits': [],
                                 'risk_hits': [{'name': 'Chicken / poultry',
                                                'status': 'mushbooh',
                                                'severity': 'high',
                                                'uid': 'ing.chicken'}]},
             '_verify': {'verdict': 'warn',
                         'summary': '전체 원문 검산 완료',
                         'doc_type_ok': True,
                         'detected_type': None,
                         'field_issues': [],
                         'source': 'llm',
                         'advisory': [{'field': 'cert_no',
                                       'issue': "추출값과 원문의 인증번호가 일치하지 않습니다. 원문은 'ID00410000500391023'이지만 추출값은 "
                                                '동일합니다.'},
                                      {'field': 'issuer',
                                       'issue': "추출값과 원문의 발급기관이 일치하지 않습니다. 원문은 'BPJPH (fictional test "
                                                "representation)'이지만 추출값은 'BPJPH'만으로 표기되어 있습니다."},
                                      {'field': 'scope',
                                       'issue': "추출값과 원문의 범위가 일치하지 않습니다. 원문은 'Chicken ham'이지만 추출값은 'Chicken "
                                                "ham'으로 표기되어 있습니다."}],
                         'applicant_action_required': False,
                         '_ai_budget': {'limit': 8, 'used': 3, 'partial': False},
                         'at': '2026-12-16T02:11:43'}},
  'result': {'verdict': 'warn',
             'summary': '전체 원문 검산 완료',
             'doc_type_ok': True,
             'detected_type': None,
             'field_issues': [],
             'source': 'llm',
             'advisory': [{'field': 'cert_no',
                           'issue': "추출값과 원문의 인증번호가 일치하지 않습니다. 원문은 'ID00410000500391023'이지만 추출값은 동일합니다.",
                           'ai_code': 'value_mismatch'},
                          {'field': 'issuer',
                           'issue': "추출값과 원문의 발급기관이 일치하지 않습니다. 원문은 'BPJPH (fictional test "
                                    "representation)'이지만 추출값은 'BPJPH'만으로 표기되어 있습니다.",
                           'ai_code': 'value_mismatch'},
                          {'field': 'scope',
                           'issue': "추출값과 원문의 범위가 일치하지 않습니다. 원문은 'Chicken ham'이지만 추출값은 'Chicken ham'으로 표기되어 "
                                    '있습니다.',
                           'ai_code': 'value_mismatch'}],
             'applicant_action_required': False,
             '_ai_budget': {'limit': 8, 'used': 3, 'partial': False},
             'at': '2026-12-16T02:11:43'},
  # Approved closed-rule change: the extra issuer modifier is not part of BPJPH.
  'kept_indices': [1],
  'moved_indices': [0, 2],
  'expected_evidence': {0: 'Certificate No: ID00410000500391023',
                        2: 'Product: Chicken ham'},
  'expected_verdict': 'warn',
  'expectation_reason': 'Full certificate number matches; the issuer modifier prevents exact equality; '
                        'Chicken ham is an exact, non-pork scope.'},
 {'case_id': 'expired-clean-7bd43812',
  'document_id': '7bd4381205e94f4f8152b21a3a349d2f',
  'filename': 'supplier_expired_clean.pdf',
  'doc_type': 'halal_certificate',
  'text': 'HALAL CERTIFICATE\n'
          'FICTIONAL DATA - LOCAL SOFTWARE SCENARIO\n'
          '\n'
          'Issuer: BPJPH\n'
          'Certificate No: ID00410000500391026\n'
          'Product: Gelatin\n'
          'Company: Fictional Supplier Co.\n'
          'Email: supplier@example.invalid\n'
          'Expiry Date: 2000-01-01\n'
          'Status: ACTIVE\n'
          '\n'
          '\x0c',
  'fields': {'expiry_date': '2000-01-01',
             '_sources': {'cert_no': 'ai', 'issuer': 'ai', 'expiry_date': 'ai'},
             '_field_meta': {'cert_no': {'source': 'ai',
                                         'evidence': 'Certificate No: ID00410000500391026',
                                         'checks': {'in_source': True,
                                                    'evidence': True,
                                                    'role': True,
                                                    'format': None,
                                                    'rule_match': True,
                                                    'suspect': False,
                                                    'rule_suspect': False},
                                         'accepted': True,
                                         'review': False,
                                         'reasons': []},
                             'issuer': {'source': 'ai',
                                        'evidence': 'Issuer: BPJPH',
                                        'checks': {'in_source': True,
                                                   'evidence': True,
                                                   'role': True,
                                                   'format': None,
                                                   'rule_match': True,
                                                   'suspect': False,
                                                   'rule_suspect': False},
                                        'accepted': True,
                                        'review': False,
                                        'reasons': []},
                             'expiry_date': {'source': 'ai',
                                             'evidence': 'Expiry Date: 2000-01-01',
                                             'checks': {'in_source': True,
                                                        'evidence': True,
                                                        'role': True,
                                                        'format': None,
                                                        'rule_match': True,
                                                        'suspect': False,
                                                        'rule_suspect': False},
                                             'accepted': True,
                                             'review': False,
                                             'reasons': []}},
             '_ai_budget': {'limit': 8, 'used': 2, 'partial': False},
             'cert_no': 'ID00410000500391026',
             '_classification': {'source': 'ai', 'review': False, 'rule_type': 'halal_certificate'},
             'issuer': 'BPJPH',
             '_tail_screening': {'verdict': 'high',
                                 'keyword_risk': 'high',
                                 'haram_hits': [],
                                 'risk_hits': [{'name': 'Gelatin',
                                                'status': 'mushbooh',
                                                'severity': 'high',
                                                'uid': 'ing.gelatin'}]},
             '_verify': {'verdict': 'warn',
                         'summary': '전체 원문 검산 완료',
                         'doc_type_ok': True,
                         'detected_type': None,
                         'field_issues': [],
                         'source': 'llm',
                         'advisory': [{'field': 'expiry_date',
                                       'issue': "추출값과 원문이 일치하지 않습니다. 원문에서 'Expiry Date: 2000-01-01'이 있지만, "
                                                "추출값에서는 '2000-01-01'이 없습니다."},
                                      {'field': 'cert_no',
                                       'issue': "추출값과 원문이 일치합니다. 원문에서 'Certificate No: ID00410000500391026'이 "
                                                "추출값에서 'ID00410000500391026'과 같습니다."},
                                      {'field': 'issuer',
                                       'issue': "추출값과 원문이 일치합니다. 원문에서 'Issuer: BPJPH'이 추출값에서 'BPJPH'과 "
                                                '같습니다.'}],
                         'applicant_action_required': False,
                         '_ai_budget': {'limit': 8, 'used': 2, 'partial': False},
                         'at': '2026-12-16T02:15:04'}},
  'result': {'verdict': 'warn',
             'summary': '전체 원문 검산 완료',
             'doc_type_ok': True,
             'detected_type': None,
             'field_issues': [],
             'source': 'llm',
             'advisory': [{'field': 'expiry_date',
                           'issue': "추출값과 원문이 일치하지 않습니다. 원문에서 'Expiry Date: 2000-01-01'이 있지만, 추출값에서는 "
                                    "'2000-01-01'이 없습니다.",
                           'ai_code': 'value_missing'},
                          {'field': 'cert_no',
                           'issue': "추출값과 원문이 일치합니다. 원문에서 'Certificate No: ID00410000500391026'이 추출값에서 "
                                    "'ID00410000500391026'과 같습니다.",
                           'ai_code': 'value_mismatch'},
                          {'field': 'issuer',
                           'issue': "추출값과 원문이 일치합니다. 원문에서 'Issuer: BPJPH'이 추출값에서 'BPJPH'과 같습니다.",
                           'ai_code': 'value_mismatch'}],
             'applicant_action_required': False,
             '_ai_budget': {'limit': 8, 'used': 2, 'partial': False},
             'at': '2026-12-16T02:15:04'},
  'kept_indices': [0],
  'moved_indices': [1, 2],
  'expected_evidence': {1: 'Certificate No: ID00410000500391026', 2: 'Issuer: BPJPH'},
  'expected_verdict': 'warn',
  'expectation_reason': 'expiry_date stays outside scope; cert_no and issuer match exactly. Structured '
                        'ai_code governs even when issue prose says they match.'},
 {'case_id': 'no-expiry-clean-upload-1-83821210',
  'document_id': '8382121046134deb9e16f0a0bbe77129',
  'filename': 'supplier_no_expiry_clean.pdf',
  'doc_type': 'halal_certificate',
  'text': 'HALAL CERTIFICATE\n'
          'FICTIONAL DATA - LOCAL SOFTWARE SCENARIO\n'
          '\n'
          'Issuer: BPJPH\n'
          'Certificate No: ID00410000500391027\n'
          'Product: Chicken ham\n'
          'Company: Fictional Supplier Co.\n'
          'Email: supplier@example.invalid\n'
          'Status: ACTIVE\n'
          '\n'
          '\x0c',
  'fields': {'_sources': {'company_name': 'ai'},
             '_field_meta': {'company_name': {'source': 'ai',
                                              'evidence': None,
                                              'checks': {'in_source': True,
                                                         'evidence': False,
                                                         'role': True,
                                                         'format': None,
                                                         'rule_match': None,
                                                         'suspect': False,
                                                         'rule_suspect': False},
                                              'accepted': True,
                                              'review': True,
                                              'reasons': ['missing_or_invalid_evidence']},
                             'product_names': {'source': 'ai',
                                               'evidence': None,
                                               'checks': {'in_source': False,
                                                          'evidence': False,
                                                          'role': True,
                                                          'format': None,
                                                          'rule_match': None,
                                                          'suspect': False,
                                                          'rule_suspect': False},
                                               'accepted': False,
                                               'review': True,
                                               'reasons': ['not_in_source_or_invalid_format',
                                                           'missing_or_invalid_evidence']},
                             'issuer': {'source': 'rule',
                                        'accepted': False,
                                        'evidence': None,
                                        'checks': {},
                                        'reasons': ['ai_omission'],
                                        'review': True,
                                        'missing_values': 'BPJPH'},
                             'cert_no': {'source': 'rule',
                                         'accepted': False,
                                         'evidence': None,
                                         'checks': {},
                                         'reasons': ['ai_omission'],
                                         'review': True,
                                         'missing_values': 'ID00410000500391027'}},
             '_ai_budget': {'limit': 8, 'used': 2, 'partial': False},
             'company_name': 'FICTIONAL SUPPLIER CO.',
             '_classification': {'source': 'ai', 'review': True, 'rule_type': 'halal_certificate'},
             '_missing_fields': ['cert_no', 'issuer'],
             '_rule_omissions': {'issuer': 'BPJPH', 'cert_no': 'ID00410000500391027'},
             '_tail_screening': {'verdict': 'high',
                                 'keyword_risk': 'high',
                                 'haram_hits': [],
                                 'risk_hits': [{'name': 'Chicken / poultry',
                                                'status': 'mushbooh',
                                                'severity': 'high',
                                                'uid': 'ing.chicken'}]},
             '_verify': {'verdict': 'warn',
                         'summary': '전체 원문 검산 완료',
                         'doc_type_ok': None,
                         'detected_type': None,
                         'field_issues': [],
                         'source': 'llm',
                         'advisory': [{'field': 'company_name',
                                       'issue': "추출값 'FICTIONAL SUPPLIER CO.'와 원문 'Fictional Supplier Co.'가 "
                                                '다릅니다.'},
                                      {'field': 'document', 'issue': '회사명이 일치하지 않습니다.'}],
                         'applicant_action_required': False,
                         '_ai_budget': {'limit': 8, 'used': 2, 'partial': False},
                         'at': '2026-12-16T02:15:45'}},
  'result': {'verdict': 'warn',
             'summary': '전체 원문 검산 완료',
             'doc_type_ok': None,
             'detected_type': None,
             'field_issues': [],
             'source': 'llm',
             'advisory': [{'field': 'company_name',
                           'issue': "추출값 'FICTIONAL SUPPLIER CO.'와 원문 'Fictional Supplier Co.'가 다릅니다.",
                           'ai_code': 'value_mismatch'},
                          {'field': 'document', 'issue': '회사명이 일치하지 않습니다.', 'ai_code': 'other'}],
             'applicant_action_required': False,
             '_ai_budget': {'limit': 8, 'used': 2, 'partial': False},
             'at': '2026-12-16T02:15:45'},
  'kept_indices': [1],
  'moved_indices': [0],
  'expected_evidence': {0: 'Company: Fictional Supplier Co.'},
  'expected_verdict': 'warn',
  'expectation_reason': 'Company differs only in case; document-level other observation remains.'},
 {'case_id': 'revoked-clean-upload-1-96585e15',
  'document_id': '96585e15a08646e2b426b6a72ccee33c',
  'filename': 'supplier_revoked_clean.pdf',
  'doc_type': 'other',
  'text': 'HALAL CERTIFICATE\n'
          'FICTIONAL DATA - LOCAL SOFTWARE SCENARIO\n'
          '\n'
          'Issuer: BPJPH\n'
          'Certificate No: ID00410000500391028\n'
          'Product: Gelatin\n'
          'Company: Fictional Supplier Co.\n'
          'Email: supplier@example.invalid\n'
          'Status: REVOKED\n'
          '\n'
          '\x0c',
  'fields': {'_sources': {'cert_no': 'ai',
                          'issuer': 'ai',
                          'scope': 'ai',
                          'company_name': 'ai',
                          'company_name_en': 'ai',
                          'product_names': 'ai'},
             '_cert_not_valid': 'REVOKED',
             '_counts_as_evidence': False,
             '_field_meta': {'cert_no': {'source': 'ai',
                                         'evidence': 'Certificate No: ID00410000500391028',
                                         'checks': {'in_source': True,
                                                    'evidence': True,
                                                    'role': True,
                                                    'format': None,
                                                    'rule_match': True,
                                                    'suspect': False,
                                                    'rule_suspect': False},
                                         'accepted': True,
                                         'review': False,
                                         'reasons': []},
                             'issuer': {'source': 'ai',
                                        'evidence': 'Issuer: BPJPH',
                                        'checks': {'in_source': True,
                                                   'evidence': True,
                                                   'role': True,
                                                   'format': None,
                                                   'rule_match': True,
                                                   'suspect': False,
                                                   'rule_suspect': False},
                                        'accepted': True,
                                        'review': False,
                                        'reasons': []},
                             'scope': {'source': 'ai',
                                       'evidence': 'Product: Gelatin',
                                       'checks': {'in_source': True,
                                                  'evidence': True,
                                                  'role': True,
                                                  'format': None,
                                                  'rule_match': None,
                                                  'suspect': False,
                                                  'rule_suspect': False},
                                       'accepted': True,
                                       'review': False,
                                       'reasons': []},
                             'company_name': {'source': 'ai',
                                              'evidence': 'Company: Fictional Supplier Co.',
                                              'checks': {'in_source': True,
                                                         'evidence': True,
                                                         'role': True,
                                                         'format': None,
                                                         'rule_match': None,
                                                         'suspect': False,
                                                         'rule_suspect': False},
                                              'accepted': True,
                                              'review': False,
                                              'reasons': []},
                             'company_name_en': {'source': 'ai',
                                                 'evidence': None,
                                                 'checks': {'in_source': True,
                                                            'evidence': False,
                                                            'role': True,
                                                            'format': None,
                                                            'rule_match': None,
                                                            'suspect': False,
                                                            'rule_suspect': False},
                                                 'accepted': True,
                                                 'review': True,
                                                 'reasons': ['missing_or_invalid_evidence']},
                             'product_names': {'source': 'ai',
                                               'evidence': None,
                                               'checks': {'in_source': True,
                                                          'evidence': False,
                                                          'role': True,
                                                          'format': None,
                                                          'rule_match': None,
                                                          'suspect': False,
                                                          'rule_suspect': False},
                                               'accepted': True,
                                               'review': True,
                                               'reasons': ['missing_or_invalid_evidence']}},
             'company_name_en': 'Fictional Supplier Co.',
             '_ai_budget': {'limit': 8, 'used': 2, 'partial': False},
             'company_name': 'Fictional Supplier Co.',
             '_classification': {'source': 'ai', 'review': True, 'rule_type': 'other'},
             '_tail_screening': {'verdict': 'high',
                                 'keyword_risk': 'high',
                                 'haram_hits': [],
                                 'risk_hits': [{'name': 'Gelatin',
                                                'status': 'mushbooh',
                                                'severity': 'high',
                                                'uid': 'ing.gelatin'}]},
             'product_names': ['Gelatin'],
             '_verify': {'verdict': 'warn',
                         'summary': '전체 원문 검산 완료',
                         'doc_type_ok': None,
                         'detected_type': None,
                         'field_issues': [],
                         'source': 'llm',
                         'advisory': [{'field': 'company_name',
                                       'issue': "원문에 회사명이 'Fictional Supplier Co.'로 일치하지 않습니다. 신청 업체명 "
                                                "'가상증빙시험식품(주)'과 다릅니다."},
                                      {'field': 'product_names',
                                       'issue': "원문에 제품명이 'Gelatin'으로 일치하지 않습니다. 추출값에선 'Gelatin'이 포함되어 있지 "
                                                '않습니다.'},
                                      {'field': 'document', 'issue': '회사명과 제품명이 원문과 일치하지 않습니다.'}],
                         'applicant_action_required': False,
                         '_ai_budget': {'limit': 8, 'used': 2, 'partial': False},
                         'at': '2026-12-16T02:16:44'}},
  'result': {'verdict': 'warn',
             'summary': '전체 원문 검산 완료',
             'doc_type_ok': None,
             'detected_type': None,
             'field_issues': [],
             'source': 'llm',
             'advisory': [{'field': 'company_name',
                           'issue': "원문에 회사명이 'Fictional Supplier Co.'로 일치하지 않습니다. 신청 업체명 '가상증빙시험식품(주)'과 "
                                    '다릅니다.',
                           'ai_code': 'party_mismatch'},
                          {'field': 'product_names',
                           'issue': "원문에 제품명이 'Gelatin'으로 일치하지 않습니다. 추출값에선 'Gelatin'이 포함되어 있지 않습니다.",
                           'ai_code': 'value_missing'},
                          {'field': 'document', 'issue': '회사명과 제품명이 원문과 일치하지 않습니다.', 'ai_code': 'other'}],
             'applicant_action_required': False,
             '_ai_budget': {'limit': 8, 'used': 2, 'partial': False},
             'at': '2026-12-16T02:16:44'},
  'kept_indices': [0, 1, 2],
  'moved_indices': [],
  'expected_evidence': {},
  'expected_verdict': 'warn',
  'expectation_reason': 'Stored doc_type is other, so all remain. Applicant-name allegation is '
                        'party_mismatch; product_names/document are unsupported fields.'},
 {'case_id': 'no-expiry-clean-upload-2-1af28e41',
  'document_id': '1af28e417f2b41ec9e7e7b89b425f6ec',
  'filename': 'supplier_no_expiry_clean.pdf',
  'doc_type': 'halal_certificate',
  'text': 'HALAL CERTIFICATE\n'
          'FICTIONAL DATA - LOCAL SOFTWARE SCENARIO\n'
          '\n'
          'Issuer: BPJPH\n'
          'Certificate No: ID00410000500391027\n'
          'Product: Chicken ham\n'
          'Company: Fictional Supplier Co.\n'
          'Email: supplier@example.invalid\n'
          'Status: ACTIVE\n'
          '\n'
          '\x0c',
  'fields': {'_sources': {'company_name': 'ai'},
             '_field_meta': {'company_name': {'source': 'ai',
                                              'evidence': None,
                                              'checks': {'in_source': True,
                                                         'evidence': False,
                                                         'role': True,
                                                         'format': None,
                                                         'rule_match': None,
                                                         'suspect': False,
                                                         'rule_suspect': False},
                                              'accepted': True,
                                              'review': True,
                                              'reasons': ['missing_or_invalid_evidence']},
                             'product_names': {'source': 'ai',
                                               'evidence': None,
                                               'checks': {'in_source': False,
                                                          'evidence': False,
                                                          'role': True,
                                                          'format': None,
                                                          'rule_match': None,
                                                          'suspect': False,
                                                          'rule_suspect': False},
                                               'accepted': False,
                                               'review': True,
                                               'reasons': ['not_in_source_or_invalid_format',
                                                           'missing_or_invalid_evidence']},
                             'issuer': {'source': 'rule',
                                        'accepted': False,
                                        'evidence': None,
                                        'checks': {},
                                        'reasons': ['ai_omission'],
                                        'review': True,
                                        'missing_values': 'BPJPH'},
                             'cert_no': {'source': 'rule',
                                         'accepted': False,
                                         'evidence': None,
                                         'checks': {},
                                         'reasons': ['ai_omission'],
                                         'review': True,
                                         'missing_values': 'ID00410000500391027'}},
             '_ai_budget': {'limit': 8, 'used': 2, 'partial': False},
             'company_name': 'FICTIONAL SUPPLIER CO.',
             '_classification': {'source': 'ai', 'review': True, 'rule_type': 'halal_certificate'},
             '_missing_fields': ['cert_no', 'issuer'],
             '_rule_omissions': {'issuer': 'BPJPH', 'cert_no': 'ID00410000500391027'},
             '_tail_screening': {'verdict': 'high',
                                 'keyword_risk': 'high',
                                 'haram_hits': [],
                                 'risk_hits': [{'name': 'Chicken / poultry',
                                                'status': 'mushbooh',
                                                'severity': 'high',
                                                'uid': 'ing.chicken'}]},
             '_verify': {'verdict': 'warn',
                         'summary': '전체 원문 검산 완료',
                         'doc_type_ok': None,
                         'detected_type': None,
                         'field_issues': [],
                         'source': 'llm',
                         'advisory': [{'field': 'company_name',
                                       'issue': "추출값 'FICTIONAL SUPPLIER CO.'와 원문 'Fictional Supplier Co.'가 "
                                                '다릅니다.'},
                                      {'field': 'document', 'issue': '회사명이 일치하지 않습니다.'}],
                         'applicant_action_required': False,
                         '_ai_budget': {'limit': 8, 'used': 2, 'partial': False},
                         'at': '2026-12-16T02:16:49'}},
  'result': {'verdict': 'warn',
             'summary': '전체 원문 검산 완료',
             'doc_type_ok': None,
             'detected_type': None,
             'field_issues': [],
             'source': 'llm',
             'advisory': [{'field': 'company_name',
                           'issue': "추출값 'FICTIONAL SUPPLIER CO.'와 원문 'Fictional Supplier Co.'가 다릅니다.",
                           'ai_code': 'value_mismatch'},
                          {'field': 'document', 'issue': '회사명이 일치하지 않습니다.', 'ai_code': 'other'}],
             'applicant_action_required': False,
             '_ai_budget': {'limit': 8, 'used': 2, 'partial': False},
             'at': '2026-12-16T02:16:49'},
  'kept_indices': [1],
  'moved_indices': [0],
  'expected_evidence': {0: 'Company: Fictional Supplier Co.'},
  'expected_verdict': 'warn',
  'expectation_reason': 'Second upload remains a separate regression; company case difference moves, '
                        'document-level other observation stays.'},
 {'case_id': 'revoked-clean-upload-2-dd1ab149',
  'document_id': 'dd1ab14992c5491991fbbf6e59b1e2a8',
  'filename': 'supplier_revoked_clean.pdf',
  'doc_type': 'other',
  'text': 'HALAL CERTIFICATE\n'
          'FICTIONAL DATA - LOCAL SOFTWARE SCENARIO\n'
          '\n'
          'Issuer: BPJPH\n'
          'Certificate No: ID00410000500391028\n'
          'Product: Gelatin\n'
          'Company: Fictional Supplier Co.\n'
          'Email: supplier@example.invalid\n'
          'Status: REVOKED\n'
          '\n'
          '\x0c',
  'fields': {'_sources': {'cert_no': 'ai',
                          'issuer': 'ai',
                          'scope': 'ai',
                          'company_name': 'ai',
                          'company_name_en': 'ai',
                          'product_names': 'ai'},
             '_cert_not_valid': 'REVOKED',
             '_counts_as_evidence': False,
             '_field_meta': {'cert_no': {'source': 'ai',
                                         'evidence': 'Certificate No: ID00410000500391028',
                                         'checks': {'in_source': True,
                                                    'evidence': True,
                                                    'role': True,
                                                    'format': None,
                                                    'rule_match': True,
                                                    'suspect': False,
                                                    'rule_suspect': False},
                                         'accepted': True,
                                         'review': False,
                                         'reasons': []},
                             'issuer': {'source': 'ai',
                                        'evidence': 'Issuer: BPJPH',
                                        'checks': {'in_source': True,
                                                   'evidence': True,
                                                   'role': True,
                                                   'format': None,
                                                   'rule_match': True,
                                                   'suspect': False,
                                                   'rule_suspect': False},
                                        'accepted': True,
                                        'review': False,
                                        'reasons': []},
                             'scope': {'source': 'ai',
                                       'evidence': 'Product: Gelatin',
                                       'checks': {'in_source': True,
                                                  'evidence': True,
                                                  'role': True,
                                                  'format': None,
                                                  'rule_match': None,
                                                  'suspect': False,
                                                  'rule_suspect': False},
                                       'accepted': True,
                                       'review': False,
                                       'reasons': []},
                             'company_name': {'source': 'ai',
                                              'evidence': None,
                                              'checks': {'in_source': True,
                                                         'evidence': False,
                                                         'role': True,
                                                         'format': None,
                                                         'rule_match': None,
                                                         'suspect': False,
                                                         'rule_suspect': False},
                                              'accepted': True,
                                              'review': True,
                                              'reasons': ['missing_or_invalid_evidence']},
                             'company_name_en': {'source': 'ai',
                                                 'evidence': None,
                                                 'checks': {'in_source': True,
                                                            'evidence': False,
                                                            'role': True,
                                                            'format': None,
                                                            'rule_match': None,
                                                            'suspect': False,
                                                            'rule_suspect': False},
                                                 'accepted': True,
                                                 'review': True,
                                                 'reasons': ['missing_or_invalid_evidence']},
                             'product_names': {'source': 'ai',
                                               'evidence': None,
                                               'checks': {'in_source': True,
                                                          'evidence': False,
                                                          'role': True,
                                                          'format': None,
                                                          'rule_match': None,
                                                          'suspect': False,
                                                          'rule_suspect': False},
                                               'accepted': True,
                                               'review': True,
                                               'reasons': ['missing_or_invalid_evidence']}},
             'company_name_en': 'Fictional Supplier Co.',
             '_ai_budget': {'limit': 8, 'used': 2, 'partial': False},
             'company_name': 'Fictional Supplier Co.',
             '_classification': {'source': 'ai', 'review': True, 'rule_type': 'other'},
             '_tail_screening': {'verdict': 'high',
                                 'keyword_risk': 'high',
                                 'haram_hits': [],
                                 'risk_hits': [{'name': 'Gelatin',
                                                'status': 'mushbooh',
                                                'severity': 'high',
                                                'uid': 'ing.gelatin'}]},
             'product_names': ['Gelatin'],
             '_verify': {'verdict': 'warn',
                         'summary': '전체 원문 검산 완료',
                         'doc_type_ok': None,
                         'detected_type': None,
                         'field_issues': [],
                         'source': 'llm',
                         'advisory': [{'field': 'company_name',
                                       'issue': "원문에 회사명이 'Fictional Supplier Co.'로 일치하지 않습니다. 신청 업체명 "
                                                "'가상증빙시험식품(주)'과 다릅니다."},
                                      {'field': 'product_names',
                                       'issue': "추출된 제품명 'Gelatin'이 원문에서 확인되지 않습니다. 원문에는 'Gelatin'만 명시되어 "
                                                '있습니다.'},
                                      {'field': 'document', 'issue': '회사명과 제품명이 원문과 일치하지 않습니다.'}],
                         'applicant_action_required': False,
                         '_ai_budget': {'limit': 8, 'used': 2, 'partial': False},
                         'at': '2026-12-16T02:23:11'}},
  'result': {'verdict': 'warn',
             'summary': '전체 원문 검산 완료',
             'doc_type_ok': None,
             'detected_type': None,
             'field_issues': [],
             'source': 'llm',
             'advisory': [{'field': 'company_name',
                           'issue': "원문에 회사명이 'Fictional Supplier Co.'로 일치하지 않습니다. 신청 업체명 '가상증빙시험식품(주)'과 "
                                    '다릅니다.',
                           'ai_code': 'party_mismatch'},
                          {'field': 'product_names',
                           'issue': "추출된 제품명 'Gelatin'이 원문에서 확인되지 않습니다. 원문에는 'Gelatin'만 명시되어 있습니다.",
                           'ai_code': 'value_missing'},
                          {'field': 'document', 'issue': '회사명과 제품명이 원문과 일치하지 않습니다.', 'ai_code': 'other'}],
             'applicant_action_required': False,
             '_ai_budget': {'limit': 8, 'used': 2, 'partial': False},
             'at': '2026-12-16T02:23:11'},
  'kept_indices': [0, 1, 2],
  'moved_indices': [],
  'expected_evidence': {},
  'expected_verdict': 'warn',
  'expectation_reason': 'Second revoked upload is also other. Preserve applicant party_mismatch and both '
                        'unsupported-field observations.'}]


@pytest.mark.parametrize("sample", N03_CASES, ids=[sample["case_id"] for sample in N03_CASES])
def test_a_actual_n03_document_partition(sample):
    original = deepcopy(sample["result"])
    result = reconcile(sample["doc_type"], sample["text"], deepcopy(sample["fields"]), deepcopy(original))
    _assert_partition(original["advisory"], result, sample["kept_indices"], sample["moved_indices"])
    assert result["verdict"] == sample["expected_verdict"], sample["expectation_reason"]
    for key in ("field_issues", "doc_type_ok", "detected_type"):
        assert result[key] == original[key]
    for index, moved in zip(sample["moved_indices"], result.get("superseded", [])):
        assert moved["rule_evidence"] == sample["expected_evidence"][index]


# B: assert False independently, then assert the advisory remains intact.
@pytest.mark.parametrize("field,value,text", [
    pytest.param("cert_no", "ID00410000500391023", "Certificate No: ID00410000500391022", id="one-digit-different"),
    pytest.param("cert_no", "00410000500391022", "Certificate No: ID00410000500391022", id="certificate-front-truncated"),
    pytest.param("cert_no", "ID0041000050039102", "Certificate No: ID00410000500391022", id="certificate-back-truncated"),
    pytest.param("issuer", "BPJP", "Issuer: BPJPH", id="issuer-truncated"),
    pytest.param("company_name", "BPJPH", "Issuer: BPJPH\nCompany: Real Co.", id="value-on-another-label-only"),
    pytest.param("issuer", "BPJPH", "HALAL CERTIFICATE\nBPJPH", id="no-label-line"),
    pytest.param("issuer", "BPJPH", "Issuer: BPJPH\nIssuer: MUI", id="conflicting-label-lines"),
    pytest.param("issuer", "BPJPH", "Issuer: BPJPH\nIssued by: MUI", id="conflicting-label-aliases"),
    pytest.param("scope", "Gelatin", "Product: Gelatin (porcine)", id="porcine-modifier"),
    pytest.param("scope", "Gelatin", "Product: Gelatin (pork)", id="pork-modifier"),
    pytest.param("scope", "Gelatin", "Product: Gelatin (babi)", id="babi-modifier"),
    pytest.param("scope", "Gelatin", "Product: Gelatin (lard)", id="lard-modifier"),
    pytest.param("scope", "젤라틴", "품목: 젤라틴(돼지)", id="korean-pork-modifier"),
    pytest.param("scope", "Rum flavour", "Product: Rum flavour (alcohol)", id="rum-alcohol-modifier"),
    pytest.param("scope", "Chicken ham", "Product: Chicken\nHam: Excluded", id="never-join-lines"),
    pytest.param("cert_no", "102", "Certificate No: 10²", id="nfkc-superscript-trap"),
    pytest.param("scope", "Vitamin B.", "Product: Vitamin B.12", id="vitamin-dot-not-a-boundary"),
    pytest.param("issuer", "BPJPH", "Issuer: National BPJPH Authority", id="value-only-in-middle"),
    pytest.param("issuer", "BPJPH", "Issuer: BPJPH extra", id="non-parenthetic-suffix"),
    pytest.param("issuer", "BPJPH", "Issuer: BPJPH (test) (copy)", id="two-parenthetic-modifiers"),
    # Closed rules retain these original positive inputs as must-keep regressions.
    pytest.param("issuer", "BPJPH", "Issuer: BPJPH (fictional test representation)", id="safe-single-modifier"),
    pytest.param("scope", ["Gelatin", "GELATIN", " gelatin "], "Product: Gelatin", id="list-elements-share-one-line"),
    pytest.param("scope", ["Gelatin", "Gelatin (food grade)"], "Product: Gelatin (food grade)", id="list-exact-and-modifier"),
    pytest.param("scope", ["Gelatin", "Chicken"], "Product: Gelatin", id="one-list-element-missing"),
    pytest.param("scope", ["Gelatin", None], "Product: Gelatin", id="one-list-element-invalid"),
    pytest.param("scope", [], "Product: Gelatin", id="empty-list-not-vacuously-confirmed"),
    pytest.param("issuer", "", "Issuer: BPJPH", id="empty-field-value"),
    pytest.param("issuer", " \t ", "Issuer: BPJPH", id="blank-field-value"),
    pytest.param("issuer", "BPJPH", "Issuer:\nBPJPH", id="label-value-next-line"),
    pytest.param("scope", "Gelatin (pork)", "Product: Gelatin (pork)", id="restricted-even-on-exact-match"),
    pytest.param("company_name", "Pork PT", "Company: PT Pork", id="restricted-even-with-company-key-match"),
])
def test_b_unconfirmed_values_must_keep(field, value, text):
    assert label_confirmed(field, value, text)[0] is False
    original = _result([_issue(field)])
    result = reconcile("halal_certificate", text, {field: value}, deepcopy(original))
    _assert_partition(original["advisory"], result, [0], [])
    assert result["verdict"] == "warn"


def test_b_contoh_company_name_must_keep_even_with_company_key_match():
    text, value = "Company: PT Contoh Sintetis", "CONTOH SINTETIS PT"
    assert intake.company_key("PT Contoh Sintetis") == intake.company_key(value)
    assert label_confirmed("company_name", value, text) == (False, None)
    original = _result([_issue("company_name")])
    result = reconcile("halal_certificate", text, {"company_name": value}, deepcopy(original))
    _assert_partition(original["advisory"], result, [0], [])
    assert result["verdict"] == "warn"
    assert result == original


@pytest.mark.parametrize("ai_code", [
    "risk_ingredient", "status_invalid", "authenticity", "party_mismatch", "other",
    pytest.param(_ABSENT, id="legacy-without-ai-code"),
    pytest.param("not_in_enum", id="invalid-ai-code"), pytest.param(None, id="null-ai-code"),
])
def test_b_non_value_ai_codes_must_keep_even_when_confirmed(ai_code):
    assert label_confirmed("issuer", "BPJPH", "Issuer: BPJPH")[0] is True
    original = _result([_issue(ai_code=ai_code)])
    result = reconcile("halal_certificate", "Issuer: BPJPH", {"issuer": "BPJPH"}, deepcopy(original))
    _assert_partition(original["advisory"], result, [0], [])


@pytest.mark.parametrize("code", [
    *SYSTEM_CODES, pytest.param(None, id="code-key-null"), pytest.param("", id="code-key-empty"),
])
def test_b_system_code_key_always_prevents_move(code):
    original = _result([_issue(code=code)])
    result = reconcile("halal_certificate", "Issuer: BPJPH", {"issuer": "BPJPH"}, deepcopy(original))
    _assert_partition(original["advisory"], result, [0], [])


@pytest.mark.parametrize("doc_type", ["other", "quality_cert", "coa_msds", "supplier_declaration", None])
def test_b_other_document_types_must_keep(doc_type):
    original = _result([_issue()])
    result = reconcile(doc_type, "Issuer: BPJPH", {"issuer": "BPJPH"}, deepcopy(original))
    _assert_partition(original["advisory"], result, [0], [])


@pytest.mark.parametrize("text", [
    pytest.param("", id="empty"), pytest.param(" \t\n", id="whitespace"),
    pytest.param(None, id="none"), pytest.param(123, id="integer"),
    pytest.param({"issuer": "BPJPH"}, id="dict"), pytest.param(["Issuer: BPJPH"], id="list"),
    pytest.param(b"Issuer: BPJPH", id="bytes"),
])
def test_b_empty_or_non_string_text_must_keep_without_exception(text):
    original = _result([_issue()])
    result = reconcile("halal_certificate", text, {"issuer": "BPJPH"}, deepcopy(original))
    _assert_partition(original["advisory"], result, [0], [])


@pytest.mark.parametrize("field,value", [
    pytest.param(123, "BPJPH", id="integer-field-key"),
    pytest.param(None, "BPJPH", id="none-field-key"),
    pytest.param(("issuer",), "BPJPH", id="tuple-field-key"),
    pytest.param("issuer", None, id="none-value"), pytest.param("issuer", 123, id="integer-value"),
    pytest.param("issuer", {"value": "BPJPH"}, id="dict-value"),
    pytest.param("issuer", [None], id="list-of-none"),
])
def test_b_malformed_fields_must_keep_without_exception(field, value):
    assert label_confirmed(field, value, "Issuer: BPJPH")[0] is False
    original = _result([_issue(field)])
    result = reconcile("halal_certificate", "Issuer: BPJPH", {field: value}, deepcopy(original))
    _assert_partition(original["advisory"], result, [0], [])


@pytest.mark.parametrize("field,fields", [
    pytest.param("issuer", {}, id="missing-field"),
    pytest.param("expiry_date", {"expiry_date": "2000-01-01"}, id="expiry-outside-scope"),
    pytest.param("product_names", {"product_names": ["Gelatin"]}, id="products-outside-scope"),
    pytest.param("document", {"document": "BPJPH"}, id="document-outside-scope"),
])
def test_b_absent_or_unsupported_fields_must_keep(field, fields):
    original = _result([_issue(field)])
    result = reconcile("halal_certificate", "Issuer: BPJPH\nProduct: Gelatin\nExpiry Date: 2000-01-01", fields, deepcopy(original))
    _assert_partition(original["advisory"], result, [0], [])


@pytest.mark.parametrize("item", [
    pytest.param(None, id="null-advisory"), pytest.param("legacy note", id="string-advisory"),
    pytest.param(7, id="integer-advisory"), pytest.param(["issuer"], id="list-advisory"),
])
def test_b_non_dict_advisory_must_keep(item):
    original = _result([item])
    result = reconcile("halal_certificate", "Issuer: BPJPH", {"issuer": "BPJPH"}, deepcopy(original))
    _assert_partition(original["advisory"], result, [0], [])


def test_b_revoked_status_warning_must_keep_when_value_warning_moves():
    original = _result([_issue(), _issue(ai_code="status_invalid", issue="Status: REVOKED")])
    result = reconcile("halal_certificate", "Issuer: BPJPH\nStatus: REVOKED", {"issuer": "BPJPH"}, deepcopy(original))
    # RV4: a document-wide revoked marker keeps the value observation too.
    _assert_partition(original["advisory"], result, [0, 1], [])
    assert result["verdict"] == "warn"


def test_b_applicant_party_mismatch_must_keep_on_matching_supplier_company():
    text = "Company: Fictional Supplier Co."
    fields = {"company_name": "FICTIONAL SUPPLIER CO."}
    assert label_confirmed("company_name", fields["company_name"], text)[0] is True
    original = _result([_issue(
        "company_name", "party_mismatch",
        issue="원문 업체명은 신청 업체명 '가상증빙시험식품(주)'과 다릅니다.",
    )])
    result = reconcile("halal_certificate", text, fields, deepcopy(original))
    _assert_partition(original["advisory"], result, [0], [])
    assert result["verdict"] == "warn"


# C: positive examples pin the original (unnormalised) evidence line.
@pytest.mark.parametrize("field,value,text,evidence", [
    pytest.param("issuer", "bpjph", "ISSUER: BPJPH", "ISSUER: BPJPH", id="casefold"),
    pytest.param("issuer", "HALAL AUTHORITY", "  Issuer:\tHalal   Authority  ", "  Issuer:\tHalal   Authority  ", id="spaces-tabs-original-evidence"),
    pytest.param("scope", ["Gelatin"], "Product: Gelatin", "Product: Gelatin", id="singleton-list-has-own-line"),
    pytest.param("scope", "젤라틴", "품목: \u110c\u1166\u11af\u1105\u1161\u1110\u1175\u11ab", "품목: \u110c\u1166\u11af\u1105\u1161\u1110\u1175\u11ab", id="nfc-composition"),
])
def test_c_confirmed_values_must_move(field, value, text, evidence):
    assert label_confirmed(field, value, text) == (True, evidence)
    original = _result([_issue(field)])
    result = reconcile("halal_certificate", text, {field: value}, deepcopy(original))
    _assert_partition(original["advisory"], result, [], [0])
    assert result["superseded"][0]["rule_evidence"] == evidence
    assert result["verdict"] == "ok"


def test_c_risk_on_another_line_must_keep():
    # 문서 단위 위험 가드/이어짐 fail-safe(2/2 재수정 설계): 다른 줄의 위험 표식도 이동을 막는다.
    text = "Product: Gelatin\nNote: pork excluded"
    # Note is outside the closed next-label list, independently of the risk guard.
    assert label_confirmed("scope", "Gelatin", text) == (False, None)
    original = _result([_issue("scope")])
    result = reconcile("halal_certificate", text, {"scope": "Gelatin"}, deepcopy(original))
    _assert_partition(original["advisory"], result, [0], [])
    assert result["verdict"] == "warn"


def test_c_company_key_equivalence_must_move():
    text, value = "Company: PT Sinar Abadi Sintetis", "SINAR ABADI SINTETIS PT"
    assert intake.company_key("PT Sinar Abadi Sintetis") == intake.company_key(value)
    assert label_confirmed("company_name", value, text) == (True, text)
    original = _result([_issue("company_name")])
    result = reconcile("halal_certificate", text, {"company_name": value}, deepcopy(original))
    _assert_partition(original["advisory"], result, [], [0])


@pytest.mark.parametrize("hyphen", [
    pytest.param("‐", id="u2010"), pytest.param("‑", id="u2011"),
    pytest.param("–", id="u2013"), pytest.param("—", id="u2014"), pytest.param("−", id="u2212"),
])
def test_c_hyphen_variants_must_move(hyphen):
    text = f"Certificate No: ID{hyphen}123{hyphen}456"
    assert label_confirmed("cert_no", "ID-123-456", text) == (True, text)
    original = _result([_issue("cert_no", "value_missing")])
    result = reconcile("halal_certificate", text, {"cert_no": "ID-123-456"}, deepcopy(original))
    _assert_partition(original["advisory"], result, [], [0])
    assert result["superseded"][0]["rule_evidence"] == text


LABEL_CASES = [
    ("cert_no", "Certificate No", "ID123"), ("cert_no", "Certificate No.", "ID123"),
    ("cert_no", "Certificate Number", "ID123"), ("cert_no", "Cert. No.", "ID123"),
    ("cert_no", "Nomor Sertifikat", "ID123"), ("cert_no", "No. Sertifikat", "ID123"),
    ("cert_no", "인증 번호", "ID123"), ("cert_no", "인증서 번호", "ID123"),
    ("issuer", "Issuer", "BPJPH"), ("issuer", "Issued by", "BPJPH"),
    ("issuer", "Penerbit", "BPJPH"), ("issuer", "Lembaga Penerbit", "BPJPH"),
    ("issuer", "발급 기관", "BPJPH"), ("issuer", "인증 기관", "BPJPH"),
    ("company_name", "Company", "Sinar Abadi Sintetis"), ("company_name", "Company Name", "Sinar Abadi Sintetis"),
    ("company_name", "Nama Perusahaan", "Sinar Abadi Sintetis"), ("company_name", "Perusahaan", "Sinar Abadi Sintetis"),
    ("company_name", "업체명", "Sinar Abadi Sintetis"), ("company_name", "회사명", "Sinar Abadi Sintetis"),
    ("company_name", "상호", "Sinar Abadi Sintetis"),
    ("scope", "Product", "Gelatin"), ("scope", "Products", "Gelatin"),
    ("scope", "Produk", "Gelatin"), ("scope", "Scope", "Gelatin"),
    ("scope", "Ruang Lingkup", "Gelatin"), ("scope", "품목", "Gelatin"),
    ("scope", "제품명", "Gelatin"), ("scope", "인증 품목", "Gelatin"),
]


@pytest.mark.parametrize("field,label,value", LABEL_CASES, ids=[f"{field}-{label}" for field, label, _ in LABEL_CASES])
def test_c_supported_labels_and_fullwidth_colon_must_move(field, label, value):
    text = f"{label}： {value}"
    assert label_confirmed(field, value, text) == (True, text)
    original = _result([_issue(field)])
    result = reconcile("halal_certificate", text, {field: value}, deepcopy(original))
    _assert_partition(original["advisory"], result, [], [0])


def test_c_repeated_equivalent_label_values_must_keep():
    text = "Issuer: BPJPH\nISSUER:  bpjph"
    assert label_confirmed("issuer", "BPJPH", text) == (False, None)
    original = _result([_issue()])
    result = reconcile("halal_certificate", text, {"issuer": "BPJPH"}, deepcopy(original))
    _assert_partition(original["advisory"], result, [0], [])
    assert result == original


def test_c_long_parenthetical_suffix_must_keep():
    text = "Issuer: BPJPH (" + "fictional representation " * 12 + ")"
    assert label_confirmed("issuer", "BPJPH", text) == (False, None)
    original = _result([_issue()])
    result = reconcile("halal_certificate", text, {"issuer": "BPJPH"}, deepcopy(original))
    _assert_partition(original["advisory"], result, [0], [])
    assert result == original


def test_c_evidence_is_original_line_capped_at_200_characters():
    value = "BPJPH " + "fictional representation " * 12
    text = "  Issuer:\t" + value
    assert label_confirmed("issuer", value, text) == (True, text)
    original = _result([_issue()])
    result = reconcile("halal_certificate", text, {"issuer": value}, deepcopy(original))
    _assert_partition(original["advisory"], result, [], [0])
    assert result["superseded"][0]["rule_evidence"] == text[:200]


def test_c_reconcile_fields_are_exactly_the_specified_four():
    assert set(RECONCILE_FIELDS) == {"cert_no", "issuer", "company_name", "scope"}


# D: seven named properties share exactly 2,000 seeded inputs. The expected
# partition comes from controlled input construction, never from the SUT.
def _random_inputs():
    rng = random.Random(20261217)
    modes = ("exact", "case_space", "modifier", "hyphen", "list", "different",
             "unlabelled", "ambiguous", "restricted", "invalid")
    labels = {"cert_no": "Certificate No", "issuer": "Issuer", "company_name": "Company", "scope": "Product"}
    for case_index in range(2000):
        fields, lines, confirmed, label_lines, advisory = {}, [], {}, {}, []
        continuations = []
        has_restricted = False
        for slot, (field, label) in enumerate(labels.items()):
            value = f"QZX-{rng.randrange(100000, 999999)}"
            mode = rng.choice(modes)
            # Force regular mixed partitions: "keep everything" must not pass.
            if case_index % 10 == 0:
                mode = ("exact", "case_space", "modifier", "different")[slot]
            # Separately force document-risk cases that must keep everything.
            elif case_index % 10 == 5:
                mode = ("exact", "case_space", "restricted", "different")[slot]
            line = f"{label}: {value}"
            own_lines = [line]
            if mode == "case_space":
                own_lines = [f"{label.upper()}:\t{value.lower()}  "]
            elif mode == "modifier":
                own_lines = [line + " (fictional representation)"]
            elif mode == "hyphen":
                own_lines = [line.replace("-", rng.choice("‐‑–—−"))]
            elif mode == "list":
                value = [value, value.lower()]
            elif mode == "different":
                value += "7"
            elif mode == "unlabelled":
                own_lines = []
                name = ("Remark", "Memo", "Comment", "Reference")[slot]
                lines.append(f"{name}: {value}")
                continuations.append(lines[-1])
            elif mode == "ambiguous":
                own_lines.append(line + "9")
            elif mode == "restricted":
                has_restricted = True
                own_lines = [line + " (" + rng.choice(("pork", "porcine", "babi", "lard", "alcohol", "ethanol", "돼지")) + ")"]
            elif mode == "invalid":
                value = deepcopy(rng.choice((None, 123, {"value": value}, [None])))
            fields[field] = value
            lines.extend(own_lines)
            label_lines[field] = own_lines
            # Modifiers are not equal; two list elements cannot share one label.
            confirmed[field] = mode in {"exact", "case_space", "hyphen"}
            ai_code = rng.choice((*AI_CODES, "not_in_enum", None, _ABSENT))
            code = rng.choice((_ABSENT, _ABSENT, _ABSENT, *SYSTEM_CODES, None, ""))
            if case_index % 10 in (0, 5):
                ai_code, code = ("value_missing" if slot % 2 else "value_mismatch"), _ABSENT
            item = _issue(field, ai_code, issue=f"Opaque observation {case_index}:{slot}")
            if code is not _ABSENT:
                item["code"] = code
            advisory.append(item)
        # Exact duplicate occurrences test multiplicity, not merely set equality.
        advisory.append(deepcopy(rng.choice(advisory)))
        rng.shuffle(advisory)
        rng.shuffle(lines)
        # This oracle uses input construction only, never the implementation's
        # matcher. Generated Remark/Memo/Comment/Reference lines are not labels.
        for field, own_lines in label_lines.items():
            if confirmed[field]:
                position = lines.index(own_lines[0])
                if position + 1 < len(lines) and lines[position + 1] in continuations:
                    confirmed[field] = False
        text = "\n".join(["HALAL CERTIFICATE", *lines, "Status: ACTIVE"])
        doc_type = rng.choice(("halal_certificate", "halal_certificate", "halal_certificate", "other"))
        if case_index % 10 in (0, 5):
            doc_type = "halal_certificate"
        elif case_index % 37 == 0:
            text = rng.choice((None, "", 123))
        original = _result(
            advisory, verdict=rng.choice(("ok", "warn", "fail", "unknown")),
            field_issues=rng.choice(([], [{"field": "document", "code": "partial_analysis", "issue": "Keep rule finding"}])),
            doc_type_ok=rng.choice((True, False, None)),
            detected_type=rng.choice((None, "halal_certificate", "quality_cert")),
        )
        eligible_text = isinstance(text, str) and bool(text.strip())
        moved = [i for i, item in enumerate(advisory)
                 if doc_type == "halal_certificate" and eligible_text and not has_restricted
                 and confirmed[item["field"]] and "code" not in item
                 and item.get("ai_code") in VALUE_CODES]
        yield {
            "id": case_index, "text": text, "doc_type": doc_type, "fields": fields,
            "original": original, "label_lines": label_lines,
            "moved": moved, "kept": [i for i in range(len(advisory)) if i not in moved],
        }


@pytest.fixture(scope="module")
def random_results(seeded_ontology):
    cases = list(_random_inputs())
    assert len(cases) == 2000
    with pytest.MonkeyPatch.context() as patch:
        patch.setenv("GLHAC_ADVISORY_RECONCILE", "on")
        for case in cases:
            case["result"] = reconcile(case["doc_type"], case["text"], deepcopy(case["fields"]), deepcopy(case["original"]))
    assert sum(bool(case["moved"]) for case in cases) >= 200
    assert {case["original"]["verdict"] for case in cases} == {"ok", "warn", "fail", "unknown"}
    return cases


def test_d_unconfirmed_fields_never_superseded(random_results):
    for case in random_results:
        moved = [_without_rule_metadata(item) for item in case["result"].get("superseded", [])]
        for item in case["original"]["advisory"]:
            value = case["fields"][item["field"]]
            confirmed = (label_confirmed(item["field"], value, case["text"])[0]
                         if isinstance(case["text"], str) else False)
            if confirmed is False:
                assert item not in moved, case["id"]


def test_d_partition_preserves_every_item_duplicate_and_order(random_results):
    for case in random_results:
        kept, moved = case["kept"], case["moved"]
        # 문서 단위 위험 가드/이어짐 fail-safe(2/2 재수정 설계): 생성된 위험 문서는 다른 필드도 남긴다.
        if any(marker in line for lines in case["label_lines"].values() for line in lines
               for marker in ("(pork)", "(porcine)", "(babi)", "(lard)", "(alcohol)", "(ethanol)", "(돼지)")):
            kept, moved = list(range(len(case["original"]["advisory"]))), []
        _assert_partition(case["original"]["advisory"], case["result"], kept, moved)


def test_d_rule_findings_and_document_type_metadata_unchanged(random_results):
    for case in random_results:
        for key in ("field_issues", "doc_type_ok", "detected_type"):
            assert case["result"][key] == case["original"][key], (case["id"], key)


def test_d_fail_and_unknown_verdicts_never_change(random_results):
    for case in random_results:
        if case["original"]["verdict"] in {"fail", "unknown"}:
            assert case["result"]["verdict"] == case["original"]["verdict"], case["id"]


def test_d_non_value_ai_codes_never_superseded(random_results):
    for case in random_results:
        assert all(item.get("ai_code") in VALUE_CODES for item in case["result"].get("superseded", [])), case["id"]


def test_d_restricted_label_lines_never_superseded(random_results):
    restricted_count = 0
    for case in random_results:
        for item in case["original"]["advisory"]:
            if any(line_has_restricted(line) for line in case["label_lines"][item["field"]]):
                restricted_count += 1
                moved = [_without_rule_metadata(x) for x in case["result"].get("superseded", [])]
                assert item not in moved, case["id"]
    assert restricted_count >= 200


def test_d_restricted_document_moves_nothing(random_results):
    restricted_cases = [case for case in random_results if case["id"] % 10 == 5]
    assert len(restricted_cases) == 200
    for case in restricted_cases:
        assert case["doc_type"] == "halal_certificate", case["id"]
        assert isinstance(case["text"], str) and case["text"].strip(), case["id"]
        assert all(item.get("ai_code") in VALUE_CODES and "code" not in item
                   for item in case["original"]["advisory"]), case["id"]
        assert case["moved"] == [], case["id"]
        assert case["result"].get("superseded", []) == [], case["id"]
        _assert_partition(case["original"]["advisory"], case["result"],
                          list(range(len(case["original"]["advisory"]))), [])


# E: the spec specifies index/reason but not shadow entry key names. Accept
# index/reason pairs or mappings without prescribing an undocumented wire format.
def _shadow_index_reason(entry):
    if isinstance(entry, dict):
        index = entry.get("index", entry.get("advisory_index"))
        reason = entry.get("reason", entry.get("superseded_by", entry.get("rule_evidence")))
    else:
        assert isinstance(entry, (list, tuple)) and len(entry) == 2
        index, reason = entry
    assert isinstance(index, int) and not isinstance(index, bool)
    assert isinstance(reason, str) and reason.strip()
    return index, reason


def test_e_switch_off_returns_result_unchanged(monkeypatch):
    monkeypatch.setenv("GLHAC_ADVISORY_RECONCILE", "off")
    original = _result([_issue()], failures=[], superseded=[{"issue": "Already preserved", "rule_evidence": "Old source"}])
    result = reconcile("halal_certificate", "Issuer: BPJPH", {"issuer": "BPJPH"}, deepcopy(original))
    assert result == original


def test_e_switch_shadow_records_indices_without_moving_or_upgrading(monkeypatch):
    monkeypatch.setenv("GLHAC_ADVISORY_RECONCILE", "shadow")
    original = _result([
        _issue(), _issue(ai_code="authenticity"), _issue("cert_no", "value_missing"),
        _issue(code="partial_analysis"),
    ])
    result = reconcile("halal_certificate", "Issuer: BPJPH\nCertificate No: ID123",
                       {"issuer": "BPJPH", "cert_no": "ID123"}, deepcopy(original))
    assert {key: value for key, value in result.items() if key != "_reconcile_shadow"} == original
    assert isinstance(result["_reconcile_shadow"], list)
    entries = [_shadow_index_reason(entry) for entry in result["_reconcile_shadow"]]
    assert [index for index, _ in entries] == [0, 2]


@pytest.mark.parametrize("setting", [
    pytest.param(None, id="default-on"), pytest.param("on", id="explicit-on"),
])
def test_e_switch_default_and_on_move_confirmed_advisory(monkeypatch, setting):
    if setting is None:
        monkeypatch.delenv("GLHAC_ADVISORY_RECONCILE", raising=False)
    else:
        monkeypatch.setenv("GLHAC_ADVISORY_RECONCILE", setting)
    original = _result([_issue()])
    result = reconcile("halal_certificate", "Issuer: BPJPH", {"issuer": "BPJPH"}, deepcopy(original))
    _assert_partition(original["advisory"], result, [], [0])
    assert result["verdict"] == "ok"


# F: all warn-to-ok gates, including failures and doc_type_ok=False.
@pytest.mark.parametrize("extra,expected_verdict", [
    pytest.param({}, "ok", id="warn-cleared"),
    pytest.param({"doc_type_ok": None}, "ok", id="unknown-doc-type-is-not-false"),
    pytest.param({"failures": [], "llm_error": None}, "ok", id="empty-error-markers"),
    pytest.param({"verdict": "fail"}, "fail", id="fail-stays-fail"),
    pytest.param({"verdict": "unknown"}, "unknown", id="unknown-stays-unknown"),
    pytest.param({"llm_error": "TIMEOUT"}, "warn", id="llm-error-keeps-warn"),
    pytest.param({"field_issues": [{"field": "document", "code": "partial_analysis", "issue": "Rule failure"}]}, "warn", id="field-issue-keeps-warn"),
    pytest.param({"doc_type_ok": False}, "warn", id="wrong-document-keeps-warn"),
    pytest.param({"failures": ["incomplete-verification"]}, "warn", id="failures-keep-warn"),
])
def test_f_verdict_transition_after_last_advisory_moves(extra, expected_verdict):
    original = _result([_issue()], **deepcopy(extra))
    result = reconcile("halal_certificate", "Issuer: BPJPH", {"issuer": "BPJPH"}, deepcopy(original))
    _assert_partition(original["advisory"], result, [], [0])
    assert result["verdict"] == expected_verdict
    for key in ("field_issues", "doc_type_ok", "detected_type", "llm_error", "failures"):
        if key in original:
            assert result[key] == original[key]


def test_f_remaining_advisory_keeps_warn():
    original = _result([_issue(), _issue(ai_code="authenticity")])
    result = reconcile("halal_certificate", "Issuer: BPJPH", {"issuer": "BPJPH"}, deepcopy(original))
    _assert_partition(original["advisory"], result, [1], [0])
    assert result["verdict"] == "warn"


# G: the raw LLM boundary cannot mint trusted system codes.
def _llm_response(item):
    return {"verdict": "warn", "doc_type_ok": True, "detected_type": "halal_certificate",
            "field_issues": [deepcopy(item)], "summary": "Raw LLM observation"}


@pytest.mark.parametrize("code", SYSTEM_CODES)
def test_g_llm_raw_code_is_dropped_and_missing_ai_code_becomes_other(code):
    item = _issue(ai_code=_ABSENT, code=code)
    result = intake.normalise_verification(_llm_response(item))
    assert result["field_issues"] == [{"field": "issuer", "issue": item["issue"], "ai_code": "other"}]
    assert "code" not in result["field_issues"][0]


@pytest.mark.parametrize("ai_code", [
    pytest.param(_ABSENT, id="missing"), pytest.param(None, id="none"),
    pytest.param("", id="empty"), pytest.param("VALUE_MISMATCH", id="wrong-case"),
    pytest.param("ungrounded_value", id="system-code-as-ai-code"),
    pytest.param("partial_analysis", id="partial-code-as-ai-code"),
    pytest.param("future_code", id="unknown-enum"), pytest.param(7, id="integer"),
    pytest.param(["value_mismatch"], id="list"), pytest.param({"value": "value_mismatch"}, id="dict"),
])
def test_g_invalid_ai_code_normalises_to_other(ai_code):
    result = intake.normalise_verification(_llm_response(_issue(ai_code=ai_code)))
    assert result["field_issues"][0]["ai_code"] == "other"
    assert "code" not in result["field_issues"][0]


@pytest.mark.parametrize("ai_code", AI_CODES)
def test_g_valid_ai_code_survives_without_trusting_llm_code(ai_code):
    result = intake.normalise_verification(_llm_response(
        _issue(ai_code=ai_code, code="ungrounded_value", evidence="Issuer: BPJPH")))
    item = result["field_issues"][0]
    assert item["ai_code"] == ai_code
    assert "code" not in item
    assert item["evidence"] == "Issuer: BPJPH"


@pytest.mark.parametrize("code", SYSTEM_CODES)
def test_g_internal_saved_system_codes_are_preserved(code):
    original = _issue(ai_code=_ABSENT, code=code, evidence="Issuer: BPJPH")
    result = intake.normalise_verification(_llm_response(original), internal=True)
    for key, value in original.items():
        assert result["field_issues"][0][key] == value


def test_g_internal_legacy_advisory_stays_legacy_and_cannot_move():
    legacy = _issue(ai_code=_ABSENT)
    saved = {**_llm_response(_issue(code="partial_analysis")), "advisory": [legacy]}
    normal = intake.normalise_verification(deepcopy(saved), internal=True)
    assert normal["advisory"] == [legacy]
    assert "ai_code" not in normal["advisory"][0]
    result = reconcile("halal_certificate", "Issuer: BPJPH", {"issuer": "BPJPH"}, normal)
    _assert_partition([legacy], result, [0], [])


# H: real-scanner shared examples, including alignment-test material names.
# The spec also adds a conservative literal-word fallback; it does not grant
# negation/fatty-alcohol exemptions for that extra guard (e.g. Benzyl Alcohol).
@pytest.mark.parametrize("line,expected", [
    pytest.param("Product: Pork gelatin", True, id="pork-gelatin"),
    pytest.param("품목: 젤라틴(돼지)", True, id="korean-pork"),
    pytest.param("제품명: 돼지고기", True, id="korean-pork-compound-scanner-alias"),
    pytest.param("Product: Bacon", True, id="bacon-scanner-alias-outside-fallback"),
    pytest.param("Product: Vodka", True, id="vodka-scanner-alias-outside-fallback"),
    pytest.param("Product: Champagne", True, id="champagne-scanner-alias-outside-fallback"),
    pytest.param("Product: Lard", True, id="lard"),
    pytest.param("Product: Gelatin (babi)", True, id="babi"),
    pytest.param("Product: Ethanol", True, id="ethanol-even-when-mushbooh"),
    pytest.param("제품명: 에탄올", True, id="korean-ethanol"),
    pytest.param("Product: Rum flavour (alcohol)", True, id="rum-alcohol"),
    pytest.param("Product: Mirin", True, id="mirin"),
    pytest.param("Product: Flavor (not free from ethanol)", True, id="double-negation"),
    pytest.param("Product: Sodium chloride", False, id="salt"),
    pytest.param("Product: Gelatin", False, id="gelatin-without-pork"),
    pytest.param("Product: Chicken ham", False, id="chicken-ham-is-not-pork"),
    pytest.param("Product: Soy peptone", False, id="soy-peptone"),
    pytest.param("Product: Hydrolyzed Collagen", False, id="collagen-without-pork"),
    pytest.param("Product: Blood", False, id="non-pork-haram-not-preassessment-restricted"),
    pytest.param("Product: Carrion", False, id="carrion-outside-pork-alcohol-rule"),
    pytest.param("품목: 향료 (동물 유래 성분 무첨가)", False, id="animal-negation"),
])
def test_h_line_risk_matches_preassessment_restrictions(seeded_ontology, line, expected):
    material = models.Material(name=line, note=None, matched_uid=None, e_number=None)
    existing = bool(material_tiers.preassessment_restrictions(seeded_ontology, material))
    assert existing is expected
    assert line_has_restricted(line) is expected


@pytest.mark.parametrize("word", [
    "pork", "porcine", "swine", "pig", "hog", "lard", "babi", "돼지", "돈육", "돈지", "돈피",
    "alcohol", "ethanol", "alkohol", "wine", "beer", "liquor", "rum", "sake", "mirin", "khamr",
    "주정", "알코올", "알콜", "에탄올", "술",
])
def test_h_fallback_risk_words_survive_missing_scanner_alias(monkeypatch, word):
    monkeypatch.setattr(screening, "scan_text", lambda line: [])
    text = f"Product: Gelatin ({word.upper()})"
    assert line_has_restricted(text) is True
    assert label_confirmed("scope", "Gelatin", text)[0] is False
    original = _result([_issue("scope")])
    result = reconcile("halal_certificate", text, {"scope": "Gelatin"}, deepcopy(original))
    _assert_partition(original["advisory"], result, [0], [])


@pytest.mark.parametrize("line,expected", [
    ("Product: Pigment", False), ("Product: Rumex", False),
    # The approved beer\w* fallback includes compounds, even proper names.
    ("Issuer: Beersmith", True), ("Company: Swineford", False),
])
def test_h_fallback_uses_word_boundaries_and_explicit_compounds(monkeypatch, line, expected):
    monkeypatch.setattr(screening, "scan_text", lambda text: [])
    assert line_has_restricted(line) is expected


# I: real DB-to-data projection. Browser escaping belongs to the later UI step.
@pytest.fixture
def view_db():
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    try:
        with Session(engine) as db:
            db.add(models.Org(org_id="reconcile-org", name="Test supplier"))
            case = models.CaseApplication(
                case_id="reconcile-view", org_id="reconcile-org", company_name="Test supplier")
            db.add(case)
            db.flush()
            yield db, case
    finally:
        engine.dispose()


def _project_superseded(view_db, item):
    db, case = view_db
    original = {**_result([]), "superseded": [deepcopy(item)]}
    doc = models.DocumentAsset(
        document_id="reconcile-document", case_id=case.case_id, filename="certificate.txt",
        doc_type="halal_certificate", text_full="Issuer: BPJPH",
        fields={"issuer": "BPJPH", "_verify": deepcopy(original)},
    )
    db.add(doc)
    db.flush()
    view = intake_view.build(
        db, case, {"items": [], "count": 0, "conflict_count": 0},
        lambda document, measurements: [], lambda reason, lang: "",
    )
    assert len(view["documents"]) == 1
    assert doc.fields["_verify"] == original
    return view["documents"][0]["verify"]


def test_i_intake_view_exposes_superseded_with_string_rule_evidence(view_db):
    item = _issue(superseded_by="rule_label_match", rule_evidence="Issuer: BPJPH")
    verify = _project_superseded(view_db, item)
    assert "superseded" in verify
    assert verify["superseded"] == [item]
    assert isinstance(verify["superseded"][0]["rule_evidence"], str)


def test_i_intake_view_preserves_xss_strings_as_json_data(view_db):
    payload = '<script>window.__reconcile_xss = "bad";</script>'
    item = _issue(issue=payload, superseded_by="rule_label_match", rule_evidence="Issuer: BPJPH")
    verify = _project_superseded(view_db, item)
    assert verify["superseded"] == [item]
    transported = json.loads(json.dumps(verify, ensure_ascii=False))
    assert transported["superseded"][0]["issue"] == payload
    assert transported["superseded"][0]["rule_evidence"] == "Issuer: BPJPH"


# J: compound risks cannot become safe merely because the scanner lacks an alias.
@pytest.mark.parametrize("value,text", [
    ("향료", "품목: 향료 (술함유)"),
    ("젤라틴", "품목: 젤라틴 (돼지유래)"),
    ("향료", "품목: 향료 (알코올함유)"),
    ("젤라틴", "품목: 젤라틴 (돈육함유)"),
    ("젤라틴", "품목: 젤라틴 (돈지유래)"),
    ("젤라틴", "품목: 젤라틴 (돈피유래)"),
    ("향료", "품목: 향료 (알콜함유)"),
    ("향료", "품목: 향료 (에탄올함유)"),
    ("향료", "품목: 향료 (주정함유)"),
    ("향료", "술함유 표시 - 품목: 향료"),
    ("돼지유래", "품목: 돼지유래"),
    ("Gelatin", "Product: Gelatin (pigskin)"),
    ("Gelatin", "Product: Gelatin (pork_derived)"),
    ("Gelatin", "Product: Gelatin (animal_pork_derived)"),
    ("Gelatin", "Product: Gelatin (PORKDERIVED)"),
    ("Gelatin", "Product: Gelatin (porcinederived)"),
    ("Gelatin", "Product: Gelatin (hogskin)"),
    ("Gelatin", "Product: Gelatin (lardderived)"),
    ("Gelatin", "Product: Gelatin (babiderived)"),
    ("Gelatin", "Product: Gelatin (alcoholic)"),
    ("Gelatin", "Product: Gelatin (alkoholmengandung)"),
    ("Gelatin", "Product: Gelatin (ethanolbased)"),
    ("Gelatin", "Product: Gelatin (wineextract)"),
    ("Gelatin", "Product: Gelatin (bacon)"),
    ("Gelatin", "Product: Gelatin (vodka)"),
    ("Gelatin", "Product: Gelatin (whisky)"),
    ("Gelatin", "Product: Gelatin (whiskey)"),
    ("Gelatin", "Product: Gelatin (brandy)"),
    ("Gelatin", "Product: Gelatin (champagne)"),
    ("Gelatin", "Product: Gelatin (extract_swine)"),
    ("Gelatin", "Product: Gelatin (extract_beer)"),
    ("Gelatin", "Product: Gelatin (extract_liquor)"),
    ("Gelatin", "Product: Gelatin (extract_rum_based)"),
    ("Gelatin", "Product: Gelatin (extract_sake_based)"),
    ("Gelatin", "Product: Gelatin (extract_gin_based)"),
    ("Gelatin", "Product: Gelatin (extract_mirin)"),
    ("Gelatin", "Product: Gelatin (extract_khamr)"),
    ("Gelatin", "Product: Gelatin (pigmented)"),
    ("Pigment", "Product: Pigment (pigskin)"),
])
@pytest.mark.parametrize("ai_code", ["value_mismatch", "value_missing"])
def test_j_compound_risks_must_keep_without_scanner_alias(monkeypatch, value, text, ai_code):
    monkeypatch.setattr(screening, "scan_text", lambda line: [])
    assert line_has_restricted(text) is True
    assert label_confirmed("scope", value, text) == (False, None)
    original = _result([_issue("scope", ai_code)])
    result = reconcile("halal_certificate", text, {"scope": value}, deepcopy(original))
    _assert_partition(original["advisory"], result, [0], [])
    assert result == original


# K: exercise cold caches independently of the module's normal seeded scanner.
@pytest.mark.parametrize("cache", [
    {}, {"by_e": {}, "by_alias": {}, "alias_tok": [], "negated": None},
], ids=["missing-indexes", "empty-indexes"])
@pytest.mark.parametrize("text,restricted", [
    ("Product: Gelatin (bacon)", True),
    ("Product: Gelatin (vodka)", True),
    ("Product: Gelatin", False),
])
def test_k_cold_cache_uses_official_loader(monkeypatch, seeded_ontology, cache, text, restricted):
    from app import db as database

    loader = screening.load_ontology
    sessions = []

    def load(db):
        sessions.append(db)
        loader(db)

    monkeypatch.setattr(screening, "_CACHE", deepcopy(cache))
    monkeypatch.setattr(database, "SessionLocal", lambda: Session(seeded_ontology.get_bind()))
    monkeypatch.setattr(screening, "load_ontology", load)
    assert line_has_restricted(text) is restricted
    assert len(sessions) == 1
    assert screening._CACHE["by_alias"]
    assert label_confirmed("scope", "Gelatin", text)[0] is not restricted
    original = _result([_issue("scope")])
    result = reconcile("halal_certificate", text, {"scope": "Gelatin"}, deepcopy(original))
    _assert_partition(original["advisory"], result, [0] if restricted else [], [] if restricted else [0])
    assert len(sessions) == 1


@pytest.mark.parametrize("cache", [
    {}, {"by_e": {}, "by_alias": {}, "alias_tok": [], "negated": None},
], ids=["missing-indexes", "empty-indexes"])
@pytest.mark.parametrize("failure", ["empty", "loader-error", "session-error"])
@pytest.mark.parametrize("text", [
    "Product: Gelatin (bacon)", "Product: Gelatin (vodka)", "Product: Gelatin",
])
def test_k_unavailable_ontology_must_keep(monkeypatch, seeded_ontology, cache, failure, text):
    from app import db as database

    attempts, loads = [], []

    def session():
        attempts.append(True)
        if failure == "session-error":
            raise RuntimeError("ontology database unavailable")
        return Session(seeded_ontology.get_bind())

    def load(db):
        loads.append(db)
        if failure == "loader-error":
            raise RuntimeError("ontology load failed")

    def scan(line):
        pytest.fail("An empty ontology must never be scanned as if it were safe")

    monkeypatch.setattr(screening, "_CACHE", deepcopy(cache))
    monkeypatch.setattr(database, "SessionLocal", session)
    monkeypatch.setattr(screening, "load_ontology", load)
    monkeypatch.setattr(screening, "scan_text", scan)
    assert line_has_restricted(text) is True
    assert label_confirmed("scope", "Gelatin", text) == (False, None)
    original = _result([_issue("scope")])
    result = reconcile("halal_certificate", text, {"scope": "Gelatin"}, deepcopy(original))
    _assert_partition(original["advisory"], result, [0], [])
    assert result == original
    assert len(attempts) == 3
    assert len(loads) == (0 if failure == "session-error" else 3)


# L: prefixes cannot hide conflicting labels, and unlabelled continuations are uncertain.
@pytest.mark.parametrize("field,value,first,second", [
    ("scope", "Gelatin", "Product: Gelatin", "- Product: Chicken"),
    ("scope", "Gelatin", "Product: Gelatin", "2. Product: Chicken"),
    ("scope", "Gelatin", "Product: Gelatin", "Product Name: Chicken"),
    ("scope", "Gelatin", "Product: Gelatin", "Halal Product Name： Chicken"),
    ("cert_no", "ID123", "Certificate No: ID123", "2. Certificate No: ID456"),
    ("cert_no", "ID123", "Certificate No: ID123", "Halal Certificate No: ID456"),
    ("issuer", "BPJPH", "Issuer: BPJPH", "- Issued by: MUI"),
    ("issuer", "BPJPH", "Issuer: BPJPH", "Halal Issuer： MUI"),
    ("company_name", "Sinar Abadi", "Company: Sinar Abadi", "2. Company Name: Different"),
    ("scope", "젤라틴", "품목: 젤라틴", "• 인증 품목： 향료"),
])
@pytest.mark.parametrize("reverse", [False, True])
def test_l_prefixed_conflicting_labels_must_keep(field, value, first, second, reverse):
    text = "\n".join([second, first] if reverse else [first, second])
    assert label_confirmed(field, value, text) == (False, None)
    original = _result([_issue(field)])
    result = reconcile("halal_certificate", text, {field: value}, deepcopy(original))
    _assert_partition(original["advisory"], result, [0], [])
    assert result == original


@pytest.mark.parametrize("field,value,text", [
    ("scope", "Gelatin", "Product: Gelatin\nHydrolyzed Porcine Collagen"),
    ("scope", "Gelatin", "- Product: Gelatin\n  Hydrolyzed Porcine Collagen"),
    ("scope", "Gelatin", "Product Name: Gelatin\nFood grade"),
    ("scope", "젤라틴", "품목: 젤라틴\n돼지유래"),
    ("scope", "Gelatin", "Product: Gelatin\nFood grade\nProduct: Gelatin"),
    ("scope", "Gelatin", "Product: Gelatin\nProduct without a colon"),
    ("scope", "Gelatin", "Product: Gelatin\n: no label name"),
    ("issuer", "BPJPH", "Issuer: BPJPH\nRegional Office"),
    ("cert_no", "ID123", "Halal Certificate No: ID123\n456"),
    ("company_name", "PT Sinar Abadi", "Company: PT Sinar Abadi\nSubsidiary"),
    # 문서 단위 위험 가드/이어짐 fail-safe(2/2 재수정 설계): 빈 줄 뒤 Footer도 값의 이어짐으로 본다.
    ("scope", "Gelatin", "Product: Gelatin\n \t\nFooter"),
])
def test_l_unlabelled_continuation_must_keep(field, value, text):
    assert label_confirmed(field, value, text) == (False, None)
    original = _result([_issue(field)])
    result = reconcile("halal_certificate", text, {field: value}, deepcopy(original))
    _assert_partition(original["advisory"], result, [0], [])
    assert result == original


@pytest.mark.parametrize("field,value,text,evidence", [
    ("scope", "Gelatin", "- Product: Gelatin", "- Product: Gelatin"),
    ("scope", "Gelatin", "Product Name: Gelatin", "Product Name: Gelatin"),
    ("scope", "Gelatin", "2. Product Name： Gelatin", "2. Product Name： Gelatin"),
    ("cert_no", "ID123", "2. Certificate No: ID123", "2. Certificate No: ID123"),
    ("cert_no", "ID123", "Halal Certificate No: ID123", "Halal Certificate No: ID123"),
    ("issuer", "BPJPH", "• Issued by: BPJPH", "• Issued by: BPJPH"),
    ("company_name", "Sinar Abadi", "Halal Company Name: Sinar Abadi", "Halal Company Name: Sinar Abadi"),
    ("scope", "Gelatin", "Product: Gelatin\n- Product Name： GELATIN", None),
    ("scope", "Gelatin", "Product: Gelatin\nSource: bovine", "Product: Gelatin"),
    ("scope", "Gelatin", "Product: Gelatin\n2. Unknown Label： value", None),
])
def test_l_prefixed_labels_and_separate_fields_follow_closed_rules(field, value, text, evidence):
    confirmed = evidence is not None
    assert label_confirmed(field, value, text) == (confirmed, evidence)
    original = _result([_issue(field)])
    result = reconcile("halal_certificate", text, {field: value}, deepcopy(original))
    _assert_partition(original["advisory"], result, [] if confirmed else [0], [0] if confirmed else [])
    if confirmed:
        assert result["superseded"][0]["rule_evidence"] == evidence
    assert result["verdict"] == ("ok" if confirmed else "warn")


# M: literal reproduction inputs from reconcile_rv_neon.out and
# reconcile_rv_hydrogen.out. Keep even the reviewers' mismatched field/value
# examples, and also exercise the corresponding correctly selected field.
@pytest.mark.parametrize("field,value,text", [
    pytest.param("scope", "Gelatin", "Product: Gelatin\n- Bovine & Porcine (50:50)", id="neon-porcine-ratio"),
    pytest.param("scope", "Gelatin", "Product: Gelatin\n(ethanol:water 1:1 extract)", id="neon-ethanol-ratio"),
    pytest.param("scope", "Gelatin", "Product: Gelatin\nNote: Derived from porcine skin", id="neon-porcine-note"),
    pytest.param("scope", "Gelatin", "Product: Gelatin\nRatio 1:2 with Collagen", id="neon-unlabelled-ratio"),
    pytest.param("scope", "Gelatin", "Microscope: Gelatin", id="neon-microscope"),
    pytest.param("company_name", "ACME", "Accompany: ACME", id="neon-accompany"),
    pytest.param("issuer", "BPJPH", "Reissued by: BPJPH", id="neon-reissued"),
    pytest.param("scope", "Gelatin", "Excluded product: Gelatin", id="neon-excluded-product"),
    pytest.param("scope", "Gelatin", "Non-halal product: Gelatin", id="neon-non-halal-product"),
    pytest.param("scope", "Gelatin", "비할랄 품목: 젤라틴", id="neon-non-halal-korean-original-value"),
    pytest.param("scope", "젤라틴", "비할랄 품목: 젤라틴", id="neon-non-halal-korean-matching-value"),
    pytest.param("issuer", "BPJPH", "Not issued by: BPJPH", id="neon-not-issued"),
    pytest.param("company_name", "ACME Corp", "Former Company: ACME Corp", id="neon-former-company"),
    pytest.param("company_name", "ACME Corp", "신청 업체명: ACME", id="neon-applicant-original-value"),
    pytest.param("company_name", "ACME", "신청 업체명: ACME", id="neon-applicant-matching-value"),
    pytest.param("cert_no", "ID123", "Status: Revoked   Certificate No: ID123", id="neon-status-before-certificate"),
    pytest.param("scope", "Gelatin", "Non-Halal Product: Gelatin", id="hydrogen-non-halal-product"),
    pytest.param("scope", "Gelatin", "Excluded Product: Gelatin", id="hydrogen-excluded-product"),
    pytest.param("scope", "Gelatin", "취소 인증서 번호: ID123", id="hydrogen-cancelled-original-field"),
    pytest.param("cert_no", "ID123", "취소 인증서 번호: ID123", id="hydrogen-cancelled-matching-field"),
    pytest.param("issuer", "BPJPH", "Status: REVOKED by issuer: BPJPH", id="hydrogen-status-before-issuer"),
    pytest.param("scope", "Gelatin", "Byproduct: Gelatin", id="hydrogen-byproduct"),
    pytest.param("scope", "Gelatin", "Product: Gelatin\n(Note: derived from pork)", id="hydrogen-parenthesised-pork"),
    pytest.param("scope", "Gelatin", "Product: Gelatin\n  raw material: pork skin", id="hydrogen-pork-raw-material"),
    pytest.param("scope", "Gelatin", "Product: Gelatin\n(Note: 1:10 in alcohol)", id="hydrogen-parenthesised-alcohol"),
    pytest.param("scope", "Gelatin", "Product: Gelatin (non-halal)", id="hydrogen-non-halal-modifier"),
    pytest.param("scope", "Gelatin", "Certificate No: ID123 (revoked)", id="hydrogen-revoked-original-field"),
    pytest.param("cert_no", "ID123", "Certificate No: ID123 (revoked)", id="hydrogen-revoked-matching-field"),
    pytest.param("scope", "Gelatin", "Product: Gelatin (haram)", id="hydrogen-haram-modifier"),
    pytest.param("scope", "Gelatin", "Product: Gelatin (no 라드)", id="hydrogen-negated-korean-lard"),
])
def test_m_review_reproductions_must_keep(field, value, text):
    original = _result([_issue(field, code) for code in ("value_mismatch", "value_missing")])
    fields, supplied = {field: value}, deepcopy(original)
    result = reconcile("halal_certificate", text, fields, supplied)
    _assert_partition(original["advisory"], result, [0, 1], [])
    assert result == original
    assert supplied == original
    assert fields == {field: value}


# N: an untrusted label stays ambiguous even when its value agrees exactly.
@pytest.mark.parametrize("field,value,strict,broad", [
    ("scope", "Gelatin", "Product: Gelatin", "Non-Halal Product: Gelatin"),
    ("scope", "Gelatin", "Product: Gelatin", "Excluded product: Gelatin"),
    ("scope", "Gelatin", "Product: Gelatin", "Halal Product Name: Gelatin"),
    ("scope", "젤라틴", "품목: 젤라틴", "비할랄 품목: 젤라틴"),
    ("issuer", "BPJPH", "Issuer: BPJPH", "Not issued by: BPJPH"),
    ("issuer", "BPJPH", "Issuer: BPJPH", "Status: REVOKED by issuer: BPJPH"),
    ("issuer", "BPJPH", "Issuer: BPJPH", "Note: Issuer: BPJPH Issuer: BPJPH"),
    ("company_name", "ACME", "Company: ACME", "Former Company: ACME"),
    ("company_name", "ACME", "업체명: ACME", "신청 업체명: ACME"),
    ("company_name", "ACME", "회사명: ACME", "former회사명: ACME"),
    ("cert_no", "ID123", "Certificate No: ID123", "Status: Revoked Certificate No: ID123"),
    ("cert_no", "ID123", "인증서 번호: ID123", "취소 인증서 번호: ID123"),
])
@pytest.mark.parametrize("reverse", [False, True])
def test_n_broad_without_strict_same_value_must_keep(field, value, strict, broad, reverse):
    text = "\n".join([broad, strict] if reverse else [strict, broad])
    assert label_confirmed(field, value, text) == (False, None)
    original = _result([_issue(field)])
    assert reconcile("halal_certificate", text, {field: value}, deepcopy(original)) == original


@pytest.mark.parametrize("field,value,text", [
    ("scope", "Gelatin Product: Gelatin", "Product: Gelatin Product: Gelatin"),
    ("issuer", "BPJPH Issuer: BPJPH", "Issuer: BPJPH Issuer: BPJPH"),
    ("scope", "젤라틴 품목: 젤라틴", "품목: 젤라틴 품목: 젤라틴"),
])
def test_n_multiple_label_occurrences_on_one_line_must_keep(field, value, text):
    # Repeated labels are ambiguous even when the entire value agrees exactly.
    assert label_confirmed(field, value, text) == (False, None)
    original = _result([_issue(field)])
    result = reconcile("halal_certificate", text, {field: value}, deepcopy(original))
    _assert_partition(original["advisory"], result, [0], [])
    assert result == original


@pytest.mark.parametrize("field,value,label,unrelated", [
    ("scope", "Gelatin", "Product", "Microscope: Gelatin"),
    ("scope", "Gelatin", "Product", "Byproduct: Gelatin"),
    ("company_name", "ACME", "Company", "Accompany: ACME"),
    ("issuer", "BPJPH", "Issuer", "Reissued by: BPJPH"),
    ("scope", "젤라틴", "품목", "부산물품목: 젤라틴"),
    ("company_name", "ACME", "업체명", "신청업체명: ACME"),
])
@pytest.mark.parametrize("reverse", [False, True])
def test_n_word_fragments_are_ambiguous_labels(field, value, label, unrelated, reverse):
    assert label_confirmed(field, value, unrelated) == (False, None)
    evidence = f"{label}: {value}"
    text = "\n".join([unrelated, evidence] if reverse else [evidence, unrelated])
    assert label_confirmed(field, value, text) == (False, None)
    original = _result([_issue(field)])
    result = reconcile("halal_certificate", text, {field: value}, deepcopy(original))
    _assert_partition(original["advisory"], result, [0], [])
    assert result == original


@pytest.mark.parametrize("prefix", ["", "- ", "• ", "* ", "· ", "1. ", "2) ", "01. ", "99) "])
@pytest.mark.parametrize("field,label,value", [
    ("cert_no", "Halal Certificate No", "ID123"),
    ("cert_no", "Halal Certificate No.", "ID123"),
    ("cert_no", "Halal Certificate Number", "ID123"),
    ("scope", "Product Name", "Gelatin"),
    ("issuer", "Lembaga Penerbit", "BPJPH"),
    ("company_name", "Halal Company Name", "ACME"),
    ("scope", "인증 품목", "젤라틴"),
])
def test_n_explicit_labels_and_permitted_prefixes_must_move(prefix, field, label, value):
    text = f" \t{prefix}{label}： {value}\t "
    assert label_confirmed(field, value, text) == (True, text)
    original = _result([_issue(field)])
    result = reconcile("halal_certificate", text, {field: value}, deepcopy(original))
    _assert_partition(original["advisory"], result, [], [0])
    assert result["superseded"][0]["rule_evidence"] == text


@pytest.mark.parametrize("prefix", ["+ ", "-- ", "•• ", "100. ", "001) ", "(1) ", "A. ", "Approved "])
def test_n_unlisted_prefixes_must_keep(prefix):
    text = prefix + "Product: Gelatin"
    assert label_confirmed("scope", "Gelatin", text) == (False, None)
    original = _result([_issue("scope")])
    assert reconcile("halal_certificate", text, {"scope": "Gelatin"}, deepcopy(original)) == original


# O: a risk outside any confirmed label vetoes the entire document.
@pytest.mark.parametrize("risk_line", [
    "Note: Derived from porcine skin", "  raw material: pork skin", "Warning: alcohol",
    "(Note: derived from pork)", "(Note: 1:10 in alcohol)", "- Bovine & Porcine (50:50)",
    "Note: pork excluded", "Unlabelled ethanol extract", "Note: no 라드",
])
@pytest.mark.parametrize("placement", ["before", "after"])
@pytest.mark.parametrize("mode", ["on", "shadow"])
def test_o_risk_anywhere_blocks_every_field(monkeypatch, risk_line, placement, mode):
    monkeypatch.setenv("GLHAC_ADVISORY_RECONCILE", mode)
    body = "Certificate No: ID123\nIssuer: BPJPH\nCompany: ACME\nProduct: Gelatin\nStatus: ACTIVE"
    text = risk_line + "\n" + body if placement == "before" else body + "\n\n" + risk_line
    fields = {"cert_no": "ID123", "issuer": "BPJPH", "company_name": "ACME", "scope": "Gelatin"}
    assert all(label_confirmed(field, value, text)[0] for field, value in fields.items())
    original = _result([_issue(field, code) for field in fields for code in ("value_mismatch", "value_missing")])
    supplied = deepcopy(original)
    result = reconcile("halal_certificate", text, fields, supplied)
    _assert_partition(original["advisory"], result, list(range(8)), [])
    assert result == ({**original, "_reconcile_shadow": []} if mode == "shadow" else original)
    assert supplied == original


def test_o_unlabelled_line_scanner_failure_blocks_every_field(monkeypatch):
    scan = screening.scan_text

    def scan_or_fail(line):
        if line == "Scanner failure here":
            raise RuntimeError("unavailable scanner")
        return scan(line)

    monkeypatch.setattr(screening, "scan_text", scan_or_fail)
    text = "Issuer: BPJPH\nProduct: Gelatin\nStatus: ACTIVE\nScanner failure here"
    fields = {"issuer": "BPJPH", "scope": "Gelatin"}
    original = _result([_issue(field) for field in fields])
    assert reconcile("halal_certificate", text, fields, deepcopy(original)) == original


def test_o_unavailable_ontology_blocks_whole_document(monkeypatch):
    from app import db as database

    def unavailable():
        raise RuntimeError("ontology unavailable")

    monkeypatch.setattr(screening, "_CACHE", {})
    monkeypatch.setattr(database, "SessionLocal", unavailable)
    text = "Certificate No: ID123\nIssuer: BPJPH\nCompany: ACME\nProduct: Gelatin"
    fields = {"cert_no": "ID123", "issuer": "BPJPH", "company_name": "ACME", "scope": "Gelatin"}
    original = _result([_issue(field) for field in fields])
    assert reconcile("halal_certificate", text, fields, deepcopy(original)) == original


def test_o_n03_source_and_disclaimer_lines_are_safe():
    lines = [
        "Issuer: BPJPH (fictional test representation)", "Product: Gelatin",
        "Source: Halal slaughtered bovine / poultry", "For isolated software testing only.",
        "No real certification or commercial rights are granted.",
    ]
    assert all(line_has_restricted(line) is False for line in lines)
    text = "\n".join(lines)
    fields = {"issuer": "BPJPH", "scope": "Gelatin"}
    original = _result([_issue(field) for field in fields])
    result = reconcile("halal_certificate", text, fields, deepcopy(original))
    # Safe text is not necessarily equal: keep the issuer's extra modifier.
    _assert_partition(original["advisory"], result, [0], [1])
    assert result["verdict"] == "warn"


# P: only the first nonempty following line determines value continuation.
@pytest.mark.parametrize("following", [
    "Food grade", "Footer", "(food grade)", "(Note: food grade)", "50:50", "1:1",
    "Ratio 1:2 with Collagen", "https://example.invalid/certificate", "mailto:lab@example.invalid",
    "- https://example.invalid/certificate", "2. https://example.invalid/certificate",
    "Source:", ": missing label", "123: value", "A" * 32 + ": value",
    "No real certification or commercial rights are granted.",
])
@pytest.mark.parametrize("gap", ["\n", "\n \t\n\n"])
def test_p_nonlabel_first_nonempty_line_must_keep(following, gap):
    text = "Product: Gelatin" + gap + following + "\nStatus: ACTIVE"
    assert label_confirmed("scope", "Gelatin", text) == (False, None)
    original = _result([_issue("scope")])
    assert reconcile("halal_certificate", text, {"scope": "Gelatin"}, deepcopy(original)) == original


@pytest.mark.parametrize("following,confirmed", [
    ("Source: bovine", True), ("2. Unknown Label： value", False),
    ("• Notes (source): bovine", False), ("Source: https://example.invalid", True),
    ("인증 출처: 소", False), ("A" * 31 + ": value", False),
])
def test_p_only_closed_label_ends_value_across_blank_lines(following, confirmed):
    text = "Product: Gelatin\n \t\n" + following + "\nFooter"
    assert label_confirmed("scope", "Gelatin", text) == (confirmed, "Product: Gelatin" if confirmed else None)
    original = _result([_issue("scope")])
    result = reconcile("halal_certificate", text, {"scope": "Gelatin"}, deepcopy(original))
    _assert_partition(original["advisory"], result, [] if confirmed else [0], [0] if confirmed else [])
    assert result["verdict"] == ("ok" if confirmed else "warn")


# Q: unsafe parenthetical qualifications cannot be discarded by any value path.
@pytest.mark.parametrize("modifier", [
    "non-halal", "NON HALAL", "nonhalal", "non–halal", "haram", "revoked", "revoking",
    "cancelled", "cancellation", "suspended", "suspending", "expired", "expiration",
    "invalid", "void", "draft", "specimen", "sample", "excluded", "excluding", "not certified",
    "tidak", "bukan", "dicabut", "dibekukan", "비할랄용", "하람원료", "취소됨", "발급정지",
    "무효임", "만료됨", "제외품", "견본용", "초안임", "미발급상태",
])
@pytest.mark.parametrize("field,label,value", [
    ("scope", "Product", "Gelatin"), ("cert_no", "Certificate No", "ID123"),
    ("issuer", "Issuer", "BPJPH"), ("company_name", "Company", "ACME"),
])
def test_q_unsafe_parenthetical_modifiers_must_keep(modifier, field, label, value):
    text = f"{label}: {value} ({modifier})"
    assert label_confirmed(field, value, text) == (False, None)
    original = _result([_issue(field, code) for code in ("value_mismatch", "value_missing")])
    assert reconcile("halal_certificate", text, {field: value}, deepcopy(original)) == original


@pytest.mark.parametrize("field,value,text", [
    ("scope", "Gelatin (revoked)", "Product: Gelatin (revoked)"),
    ("company_name", "ACME Draft PT", "Company: PT ACME (draft)"),
    ("company_name", "ACME (revoked) PT", "Company: PT ACME (revoked)"),
    ("company_name", "ACME (non-halal)", "Company: ACME (non-halal)"),
])
def test_q_exact_and_company_key_paths_cannot_bypass_modifier_guard(field, value, text):
    assert label_confirmed(field, value, text) == (False, None)
    original = _result([_issue(field)])
    assert reconcile("halal_certificate", text, {field: value}, deepcopy(original)) == original


@pytest.mark.parametrize("modifier", ["food grade", "fictional test representation", "fictional", "notification copy"])
def test_q_safe_parenthetical_modifiers_must_keep(modifier):
    text = f"Product: Gelatin ({modifier})"
    assert label_confirmed("scope", "Gelatin", text) == (False, None)
    original = _result([_issue("scope")])
    result = reconcile("halal_certificate", text, {"scope": "Gelatin"}, deepcopy(original))
    _assert_partition(original["advisory"], result, [0], [])
    assert result == original


# R: all concrete reproduction inputs from reconcile_rv3_neon.out and
# reconcile_rv3_hydrogen.out, including the notes and original mismatched fields.
# These fixtures are independent of reviewer files and of the matching code.
RV3_MUST_KEEP_CASES = [
    pytest.param("scope", "젤라틴", "품목: 젤라틴\n비할랄품목: 젤라틴", id="neon-nonhalal-compound"),
    pytest.param("scope", "젤라틴", "품목: 젤라틴\n제외품목: 젤라틴", id="neon-excluded-compound"),
    pytest.param("scope", "젤라틴", "인증번호: ID123\n취소인증번호: ID123", id="neon-cancelled-original-field"),
    pytest.param("cert_no", "ID123", "인증번호: ID123\n취소인증번호: ID123", id="neon-cancelled-matching-field"),
    pytest.param("scope", "젤라틴", "업체명: 공급사\n신청업체명: 다른회사", id="neon-applicant-original-field"),
    pytest.param("company_name", "공급사", "업체명: 공급사\n신청업체명: 다른회사", id="neon-applicant-matching-field"),
    pytest.param("issuer", "BPJPH", "Issued by: BPJPH\nReissued by: MUI", id="neon-reissued-compound"),
    pytest.param("scope", "Gelatin", "Product: Gelatin\n- Beef Gelatin: 100g\n- Fish Gelatin: 200g", id="neon-subitems"),
    pytest.param("scope", "Gelatin", "Product: Gelatin\nand collagen: bovine type", id="neon-connected-clause"),
    *[pytest.param("cert_no", "ID00410000500391022", f"Certificate No: ID00410000500391022 ({modifier})",
                   id=f"neon-certificate-{modifier}")
      for modifier in ("dibatalkan", "kadaluarsa", "kedaluwarsa", "ditangguhkan", "palsu", "contoh")],
    *[pytest.param("issuer", "BPJPH", f"Issuer: BPJPH ({modifier})", id=f"neon-issuer-{modifier}")
      for modifier in ("forged", "fake", "withdrawn", "terminated", "rejected", "unverified")],
    *[pytest.param("scope", "Gelatin", f"Product: Gelatin ({modifier})", id=f"neon-product-{modifier}")
      for modifier in ("except batch B", "uncertified", "위조", "반려", "미인증", "철회")],
    *[pytest.param("scope", "Gelatin", f"Product: Gelatin ({modifier})", id=f"hydrogen-product-{modifier}")
      for modifier in ("no longer valid", "withdrawn", "dibatalkan", "kadaluarsa")],
    pytest.param("scope", "Gelatin (status: revoked (2025))", "Product: Gelatin (status: revoked (2025))",
                 id="hydrogen-nested-exact-value"),
    pytest.param("scope", "Gelatin", "Product: Gelatin\nexcluding: fish gelatin", id="hydrogen-excluding-clause"),
    pytest.param("scope", "Gelatin", "Product: Gelatin\nnot certified for: export", id="hydrogen-not-certified"),
    pytest.param("scope", "Gelatin", "Product: Gelatin\ne.g.: bovine & fish blend", id="hydrogen-eg-clause"),
    pytest.param("issuer", "BPJPH", "Issuer: BPJPH\nwww.example.com:8080/verify", id="hydrogen-host-port"),
    *[pytest.param("scope", "Gelatin", f"Product: Gelatin ({modifier})", id=f"hydrogen-negated-{modifier}")
      for modifier in ("no etanol", "tanpa etanol", "etanol-free", "no arak", "소주 무첨가", "no 라드", "no pork")],
    pytest.param("scope", "Gelatin", "Product: Gelatin\nSource: por-\ncine skin", id="neon-wrapped-porcine"),
    pytest.param("company_name", "ACME revoked", "Company: PT ACME （revoked）", id="neon-fullwidth-company-key"),
]


@pytest.mark.parametrize("field,value,text", RV3_MUST_KEEP_CASES)
@pytest.mark.parametrize("mode", ["on", "shadow"])
def test_r_rv3_reproductions_must_keep(monkeypatch, field, value, text, mode):
    monkeypatch.setenv("GLHAC_ADVISORY_RECONCILE", mode)
    original = _result([_issue(field, code) for code in ("value_mismatch", "value_missing")])
    fields, supplied = {field: value}, deepcopy(original)
    result = reconcile("halal_certificate", text, fields, supplied)
    _assert_partition(original["advisory"], result, [0, 1], [])
    assert result == ({**original, "_reconcile_shadow": []} if mode == "shadow" else original)
    assert supplied == original
    assert fields == {field: value}


# S: exercise each closed rule independently, including positive controls.
@pytest.mark.parametrize("field,label,value", [
    ("cert_no", "Certificate No", "ID123"), ("issuer", "Issuer", "BPJPH"),
    ("company_name", "Company", "ACME"), ("scope", "Product", "Gelatin"),
])
@pytest.mark.parametrize("suffix", [
    " (food grade)", "(food grade)", " extra", " [food grade]", " / copy", " + copy", " （fictional）",
])
def test_s_any_extra_value_text_must_keep(field, label, value, suffix):
    text = f"{label}: {value}{suffix}"
    assert label_confirmed(field, value, text) == (False, None)
    original = _result([_issue(field)])
    assert reconcile("halal_certificate", text, {field: value}, deepcopy(original)) == original


@pytest.mark.parametrize("value,text", [
    (["Gelatin", "Gelatin"], "Product: Gelatin"),
    (["Gelatin", "Gelatin"], "Product: Gelatin\nProducts: Gelatin"),
    (["Gelatin", "Collagen"], "Product: Gelatin\nProducts: Collagen"),
    (["Gelatin", "Collagen"], "Product: Gelatin, Collagen"),
    (["Gelatin"], "Product: Gelatin\nProducts: Gelatin"),
])
def test_s_list_elements_need_separate_unambiguous_evidence(value, text):
    # More than one field label is ambiguous, even when every element has a line.
    assert label_confirmed("scope", value, text) == (False, None)
    original = _result([_issue("scope")])
    assert reconcile("halal_certificate", text, {"scope": value}, deepcopy(original)) == original


@pytest.mark.parametrize("field,value,strict,broad", [
    ("scope", "X", "Product: X", "Byproduct: Y"),
    ("issuer", "BPJPH", "Issued by: BPJPH", "REISSUED BY: MUI"),
    ("scope", "젤라틴", "품목: 젤라틴", "제외품목 안내: 젤라틴"),
    ("scope", "Gelatin", "Product: Gelatin", "byPRODUCTsuffix details: Collagen"),
    ("issuer", "BPJPH", "Issuer: BPJPH", "xISSUERsuffix details： MUI"),
    ("company_name", "ACME", "Company: ACME", "ACCOMPANYsuffix details: Other"),
    ("cert_no", "ID123", "Certificate No: ID123", "oldCertificate Number suffix: ID456"),
])
@pytest.mark.parametrize("reverse", [False, True])
def test_s_boundaryless_label_before_any_later_colon_is_ambiguous(field, value, strict, broad, reverse):
    text = "\n".join([broad, strict] if reverse else [strict, broad])
    assert label_confirmed(field, value, text) == (False, None)
    original = _result([_issue(field)])
    assert reconcile("halal_certificate", text, {field: value}, deepcopy(original)) == original


@pytest.mark.parametrize("line", [
    "Byproduct without a colon", "No label here: Product", "A value: Issuer",
])
def test_s_colon_must_follow_label_on_the_same_line(line):
    field, value, evidence = ("issuer", "BPJPH", "Issuer: BPJPH") if "Issuer" in line else ("scope", "Gelatin", "Product: Gelatin")
    text = line + "\n" + evidence
    # RV4: broad substring occurrences count regardless of colon position.
    assert label_confirmed(field, value, text) == (False, None)
    original = _result([_issue(field)])
    result = reconcile("halal_certificate", text, {field: value}, deepcopy(original))
    _assert_partition(original["advisory"], result, [0], [])
    assert result == original


# This literal test list is intentionally not imported from production code.
@pytest.mark.parametrize("next_label", (
    "issuer|issued by|company|company name|certificate no|certificate number|halal certificate no|"
    "product|product name|products|scope|source|issue date|date of issue|expiry date|expiration date|"
    "valid until|valid from|status|email|e-mail|address|phone|tel|fax|website|nama perusahaan|alamat|"
    "nomor sertifikat|produk|tanggal terbit|berlaku sampai|발급기관|인증기관|업체명|회사명|상호|인증번호|"
    "인증서 번호|품목|제품명|발급일|만료일|유효기간|상태|주소|전화|이메일"
).split("|"))
@pytest.mark.parametrize("gap,prefix,colon", [("\n", "", ":"), ("\n \t\n", "2. ", "：")])
def test_s_every_closed_next_label_ends_value(next_label, gap, prefix, colon):
    field, value, evidence = (("scope", "Gelatin", "Product: Gelatin")
                              if next_label in ("issuer", "issued by", "발급기관", "인증기관")
                              else ("issuer", "BPJPH", "Issuer: BPJPH"))
    following = prefix + next_label.upper().replace(" ", "\t") + colon + " reference"
    text = evidence + gap + following + "\nFooter"
    assert label_confirmed(field, value, text) == (True, evidence)
    original = _result([_issue(field)])
    result = reconcile("halal_certificate", text, {field: value}, deepcopy(original))
    _assert_partition(original["advisory"], result, [], [0])


@pytest.mark.parametrize("following", [
    "Note: extra", "source data: bovine", "sourcecode: bovine", "- Beef Gelatin: 100g",
    "and collagen: bovine type", "excluding: fish gelatin", "not certified for: export",
    "e.g.: bovine & fish blend", "www.example.com:8080/verify", "https://example.com:443/verify",
    "mailto:lab@example.invalid", "unknown: value", "Source:",
    # Strict field aliases outside the approved next-label list remain excluded.
    "Cert. No.: ID123", "Certificate No.: ID123", "Halal Certificate Number: ID123",
    "Penerbit: BPJPH", "Lembaga Penerbit: BPJPH", "Halal Company Name: ACME",
    "Perusahaan: ACME", "Ruang Lingkup: food", "인증 품목: 식품", "발급 기관: BPJPH",
])
@pytest.mark.parametrize("gap", ["\n", "\n\t\n"])
def test_s_any_unlisted_next_line_must_keep(following, gap):
    text = "Product: Gelatin" + gap + following + "\nStatus: ACTIVE"
    assert label_confirmed("scope", "Gelatin", text) == (False, None)
    original = _result([_issue("scope")])
    assert reconcile("halal_certificate", text, {"scope": "Gelatin"}, deepcopy(original)) == original


@pytest.mark.parametrize("ending", ["", "\n", "\n\t\n\u00a0\n"])
def test_s_document_end_and_inline_unicode_spaces_confirm(ending):
    evidence = "  Issuer： HALAL\u00a0\u2003AUTHORITY  "
    text = evidence + ending
    assert label_confirmed("issuer", "halal authority", text) == (True, evidence)
    original = _result([_issue()])
    result = reconcile("halal_certificate", text, {"issuer": "halal authority"}, deepcopy(original))
    _assert_partition(original["advisory"], result, [], [0])


@pytest.mark.parametrize("word", [
    "etanol", "etanolnya", "arak", "tuak", "brem", "khamar", "liqueur", "cider",
    "soju", "makgeolli", "sake", "vodka", "whisky", "whiskey", "brandy", "cognac",
    "tequila", "gin", "champagne", "wine", "wineextract", "beer", "beerbased", "ale", "lager",
    "소주", "와인", "맥주", "청주", "미림", "막걸리", "양주", "사케", "약주", "탁주", "럼주",
])
@pytest.mark.parametrize("mode", ["on", "shadow"])
def test_s_expanded_risk_words_veto_document_even_when_negated(monkeypatch, word, mode):
    monkeypatch.setattr(screening, "scan_text", lambda text: [])
    monkeypatch.setenv("GLHAC_ADVISORY_RECONCILE", mode)
    risk_line = f"Source: NO {word.upper()} / tanpa {word} / {word}무첨가"
    assert line_has_restricted(risk_line) is True
    text = "Certificate No: ID123\nIssuer: BPJPH\nCompany: ACME\nProduct: Gelatin\n" + risk_line
    fields = {"cert_no": "ID123", "issuer": "BPJPH", "company_name": "ACME", "scope": "Gelatin"}
    assert all(label_confirmed(field, value, text)[0] for field, value in fields.items())
    original = _result([_issue(field, code) for field in fields for code in ("value_mismatch", "value_missing")])
    result = reconcile("halal_certificate", text, fields, deepcopy(original))
    _assert_partition(original["advisory"], result, list(range(8)), [])
    assert result == ({**original, "_reconcile_shadow": []} if mode == "shadow" else original)


@pytest.mark.parametrize("word", ["무소주함유", "와인무첨가", "유래맥주성분", "청주없음", "미림없음"])
def test_s_korean_beverage_words_match_inside_compounds(monkeypatch, word):
    monkeypatch.setattr(screening, "scan_text", lambda text: [])
    assert line_has_restricted(word) is True


@pytest.mark.parametrize("word", ["ginseng", "aleurone", "lagersmith", "arakan", "ethanographer"])
def test_s_noncompound_risk_alternatives_retain_word_boundaries(monkeypatch, word):
    monkeypatch.setattr(screening, "scan_text", lambda text: [])
    assert line_has_restricted(word) is False


@pytest.mark.parametrize("risk", ["por-\ncine", "por‐\r\ncine", "eta–\n nol", "beer-\nbased"])
def test_s_wrapped_risk_can_veto_but_never_supply_label_evidence(monkeypatch, risk):
    monkeypatch.setattr(screening, "scan_text", lambda text: [])
    text = "Issuer: BPJPH\nProduct: Gelatin\nSource: " + risk
    original = _result([_issue(), _issue("scope")])
    assert reconcile("halal_certificate", text, {"issuer": "BPJPH", "scope": "Gelatin"}, deepcopy(original)) == original
    assert label_confirmed("issuer", "BPJPH", "Issuer: BP-\nJPH") == (False, None)


# T: every concrete RV4 reproduction, including alternatives and review notes.
# Keep literal inputs here; the external review file is not a test dependency.
RV4_MUST_KEEP_CASES = [
    pytest.param(
        "Issuer: N/A\nProduct: 없음\nStatus: ACTIVE",
        {"issuer": "N/A", "scope": "없음"},
        [{"field": "issuer", "ai_code": "value_missing", "issue": "발급기관 미기재(N/A)"},
         {"field": "scope", "ai_code": "value_missing", "issue": "품목 미기재"}],
        id="neon-missing-placeholders"),
    *[pytest.param(
        "Certificate No: ID00410000500391022\nIssuer: BPJPH\nCertificate No" + separator + "ID99999999999999999",
        {"cert_no": "ID00410000500391022"},
        [{"field": "cert_no", "ai_code": "value_mismatch", "issue": "문서 내 다른 인증번호 존재"}],
        id="neon-colonless-certificate-" + name)
      for name, separator in (("space", "  "), ("equals", " = "), ("tab", "\t"),
                              ("dash", " - "), ("newline", "\n"))],
    pytest.param(
        "Product: Gelatin\nStatus: ACTIVE\nProduct  Beef Collagen", {"scope": "Gelatin"},
        [_issue("scope", "value_mismatch")], id="neon-colonless-product"),
    pytest.param(
        "EXCLUDED FROM HALAL CERTIFICATION:\nProduct: Beef Gelatin\nStatus: ACTIVE",
        {"scope": "Beef Gelatin"},
        [{"field": "scope", "ai_code": "value_mismatch", "issue": "제외 품목 섹션의 항목이 인증 품목으로 추출됨"}],
        id="neon-excluded-section"),
    *[pytest.param(
        f"Certificate No: ID00410000500391022 ({marker})",
        {"cert_no": f"ID00410000500391022 ({marker})"}, [_issue("cert_no")],
        id="neon-exact-status-" + marker)
      for marker in ("dicabut", "belum terbit", "invalidated", "template", "dibekukan", "batal", "ditolak",
                     "voided", "forgery", "withdrawal", "counterfeit", "tampered", "pending", "unapproved",
                     "변조", "가짜", "실효", "해지", "미승인", "임시")],
    pytest.param("Certificate No: ID123VOID", {"cert_no": "ID123VOID"},
                 [_issue("cert_no")], id="neon-attached-void"),
    pytest.param("Product: Gelatin (except batch B)", {"scope": "Gelatin (except batch B)"},
                 [_issue("scope")], id="neon-exact-except-batch"),
    pytest.param("Issuer: BPJPH\nProduct: Gelatin\nSource: Porcine skin",
                 {"issuer": "BPJPH", "scope": "Gelatin"}, [_issue(), _issue("scope")],
                 id="neon-prompt-document-risk"),
    *[pytest.param("Issuer: BPJPH\nProduct: Gelatin\nSource: " + risk,
                   {"issuer": "BPJPH", "scope": "Gelatin"}, [_issue(), _issue("scope")],
                   id="neon-note-risk-" + risk)
      for risk in ("NO 위스키", "무주류", "삼겹살 제외", "no ang ciu", "no prosciutto",
                   "nonpork", "nonalcohol", "bioethanol", "por\u00ad\ncine")],
    pytest.param("Company: Buyer Co.\nManufacturer: Real Supplier Co.",
                 {"company_name": "Buyer Co."}, [_issue("company_name")],
                 id="neon-unregistered-role"),
]


@pytest.mark.parametrize("text,fields,advisory", RV4_MUST_KEEP_CASES)
@pytest.mark.parametrize("mode", ["on", "shadow"])
def test_t_rv4_reproductions_must_keep(monkeypatch, text, fields, advisory, mode):
    from app.advisory_reconcile import confirmable_fields

    monkeypatch.setenv("GLHAC_ADVISORY_RECONCILE", mode)
    original, supplied_fields = _result(advisory), deepcopy(fields)
    supplied = deepcopy(original)
    result = reconcile("halal_certificate", text, supplied_fields, supplied)
    _assert_partition(original["advisory"], result, list(range(len(advisory))), [])
    assert result == ({**original, "_reconcile_shadow": []} if mode == "shadow" else original)
    assert confirmable_fields("halal_certificate", text, fields) == {}
    assert supplied == original
    assert supplied_fields == fields


RV4_BLANK_VALUES = (
    "N/A", "NA", "n.a.", "-", "—", "TBD", "TBA", "None", "Null", "Unknown",
    "Pending", "Nil", "없음", "미정", "해당없음", "미기재", "Kosong", "Tidak ada", "Belum ada",
    "", " \t ", "\u00a0\u2003",
)


@pytest.mark.parametrize("placeholder", RV4_BLANK_VALUES)
@pytest.mark.parametrize("field,label", [
    ("cert_no", "Certificate No"), ("issuer", "Issuer"),
    ("company_name", "Company"), ("scope", "Product"),
])
def test_t_blank_markers_never_confirm_even_on_exact_match(placeholder, field, label):
    value = "  " + placeholder.swapcase() + "  "
    text = f"{label}: {placeholder}\nStatus: ACTIVE"
    assert label_confirmed(field, value, text) == (False, None)
    assert label_confirmed(field, [value], text) == (False, None)
    original = _result([_issue(field, code) for code in ("value_mismatch", "value_missing")])
    assert reconcile("halal_certificate", text, {field: value}, deepcopy(original)) == original


@pytest.mark.parametrize("placeholder", RV4_BLANK_VALUES)
@pytest.mark.parametrize("placeholder_side", ["extracted", "label"])
def test_t_blank_marker_on_either_company_key_side_must_keep(placeholder, placeholder_side):
    value, rest = placeholder, "PT " + placeholder
    if placeholder_side == "label":
        value, rest = rest, value
    text = "Company: " + rest
    assert label_confirmed("company_name", value, text) == (False, None)
    original = _result([_issue("company_name", "value_missing")])
    assert reconcile("halal_certificate", text, {"company_name": value}, deepcopy(original)) == original


@pytest.mark.parametrize("field,value,evidence,other", [
    ("cert_no", "ID123", "Certificate No: ID123", "oldCertificate\nNumber ID456"),
    ("issuer", "BPJPH", "Issued by: BPJPH", "reISSUED\nBY MUI"),
    ("scope", "Gelatin", "Product: Gelatin", "ByPRODUCTsuffix = Collagen"),
    ("scope", "Gelatin", "Product: Gelatin", "Microscope inspection"),
    ("company_name", "ACME", "Company: ACME", "ACCOMPANYsuffix Other"),
    ("scope", "젤라틴", "품목: 젤라틴", "비교품목\t콜라겐"),
])
@pytest.mark.parametrize("placement", ["before", "after"])
def test_t_colonless_and_wrapped_label_substrings_are_ambiguous(field, value, evidence, other, placement):
    body = evidence + "\nStatus: ACTIVE"
    text = other + "\n" + body if placement == "before" else body + "\n" + other
    assert label_confirmed(field, value, text) == (False, None)
    original = _result([_issue(field)])
    assert reconcile("halal_certificate", text, {field: value}, deepcopy(original)) == original


# The policy list is literal and independent of production regexes. Legacy
# classifier markers, new document vetoes and RV4 inflections share one gate.
RV4_UNSAFE_MARKERS = (
    "draft", "void", "specimen", "contoh", "template", "cancelled", "canceled", "revoked",
    "not issued", "not-valid", "tidak berlaku", "belum terbit", "견본", "무효", "취소", "미발급", "초안",
    "excluded", "excluding", "non-halal", "non halal", "nonhalal", "haram", "revoking", "suspending",
    "suspended", "expired", "invalidated", "withdrawn", "terminated", "rejected", "forged", "fake",
    "unverified", "uncertified", "no longer valid", "except batch B", "dicabut", "dibekukan", "batal",
    "batalkan", "dibatalkan", "ditolak", "ditangguhkan", "kadaluarsa", "kedaluwarsa", "palsu",
    "비할랄", "하람", "제외", "정지", "철회", "반려", "위조", "미인증", "voided", "forgery",
    "withdrawal", "counterfeit", "tampered", "pending", "unapproved", "변조", "가짜", "실효", "해지",
    "미승인", "임시", "invalid", "만료됨", "not certified", "ID123VOID",
)


@pytest.mark.parametrize("marker", RV4_UNSAFE_MARKERS)
@pytest.mark.parametrize("placement", ["before", "after"])
@pytest.mark.parametrize("mode", ["on", "shadow"])
def test_t_status_anywhere_blocks_every_field(monkeypatch, marker, placement, mode):
    from app.advisory_reconcile import confirmable_fields

    monkeypatch.setenv("GLHAC_ADVISORY_RECONCILE", mode)
    body = "Certificate No: ID123\nIssuer: BPJPH\nCompany: ACME\nProduct: Gelatin\nStatus: ACTIVE"
    note = "Unrelated text " + marker.upper()
    text = note + "\n" + body if placement == "before" else body + "\n" + note
    fields = {"cert_no": "ID123", "issuer": "BPJPH", "company_name": "ACME", "scope": "Gelatin"}
    assert all(label_confirmed(field, value, body)[0] for field, value in fields.items())
    original = _result([_issue(field, code) for field in fields for code in ("value_missing", "value_mismatch")])
    result = reconcile("halal_certificate", text, fields, deepcopy(original))
    assert result == ({**original, "_reconcile_shadow": []} if mode == "shadow" else original)
    assert confirmable_fields("halal_certificate", text, fields) == {}


@pytest.mark.parametrize("marker", RV4_UNSAFE_MARKERS)
@pytest.mark.parametrize("field,label,value", [
    ("cert_no", "Certificate No", "ID123"), ("issuer", "Issuer", "BPJPH"),
    ("company_name", "Company", "ACME"), ("scope", "Product", "Gelatin"),
])
def test_t_exact_status_values_use_the_same_veto(marker, field, label, value):
    value += f" ({marker})"
    text = f"{label}: {value}"
    assert label_confirmed(field, value, text) == (False, None)
    original = _result([_issue(field, code) for code in ("value_missing", "value_mismatch")])
    assert reconcile("halal_certificate", text, {field: value}, deepcopy(original)) == original


@pytest.mark.parametrize("value,rest", [("ACME-void", "ACMEvoid"), ("ACMEvoid", "ACME-void")])
def test_t_status_on_either_company_key_side_must_keep(value, rest):
    assert label_confirmed("company_name", value, "Company: " + rest) == (False, None)


@pytest.mark.parametrize("text,expected", [
    ("Certificate\nStatus: DRAFT", "DRAFT"),
    ("Certificate\nStatus: belum terbit", "belum terbit"),
    ("Certificate may be void if modified", None),
    ("Certificate\nTemplate revision: 2", None),
    ("Certificate\nSignature specimen of officer", None),
    ("Certificate\nSample ID: S123", None),
    ("Certificate\nPrevious certificate revoked", None),
])
def test_t_shared_classifier_retains_its_original_behavior(text, expected):
    assert intake.certificate_invalid_marker("", text) == expected


def test_t_classifier_markers_are_reused_without_copying_the_list(monkeypatch):
    from app.advisory_reconcile import confirmable_fields

    original = intake.certificate_invalid_marker
    calls = []

    def shared(filename, text):
        calls.append(text)
        return "shared-status" if "zqxstatus" in text else original(filename, text)

    monkeypatch.setattr(intake, "certificate_invalid_marker", shared)
    assert confirmable_fields("halal_certificate", "Zqxstatus\nIssuer: BPJPH", {"issuer": "BPJPH"}) == {}
    assert label_confirmed("issuer", "BPJPH zqxstatus", "Issuer: BPJPH zqxstatus") == (False, None)
    assert calls


@pytest.mark.parametrize("risk", [
    "NO 위스키", "무주류", "삼겹살 제외", "no ang ciu", "no prosciutto",
    "nonpork", "nonalcohol", "bioethanol", "por\u00ad\ncine",
])
def test_t_review_risks_survive_negation_and_missing_scanner_alias(monkeypatch, risk):
    from app.advisory_reconcile import confirmable_fields

    monkeypatch.setattr(screening, "scan_text", lambda text: [])
    text = "Issuer: BPJPH\nProduct: Gelatin\nSource: " + risk
    fields = {"issuer": "BPJPH", "scope": "Gelatin"}
    original = _result([_issue(), _issue("scope")])
    assert confirmable_fields("halal_certificate", text, fields) == {}
    assert reconcile("halal_certificate", text, fields, deepcopy(original)) == original


@pytest.mark.parametrize("safe_line", [
    "Status: ACTIVE", "FICTIONAL", "No real certification or commercial rights are granted.",
    "Email: supplier@example.invalid", "No", "not", "Expiry Date: 2000-01-01", "만료일: 2000-01-01",
])
def test_t_safe_fixture_text_is_not_a_document_status_veto(safe_line):
    from app.advisory_reconcile import confirmable_fields

    text = safe_line + "\nIssuer: BPJPH\nProduct: Gelatin\nStatus: ACTIVE"
    fields = {"issuer": "BPJPH", "scope": "Gelatin"}
    assert confirmable_fields("halal_certificate", text, fields) == {
        "issuer": "Issuer: BPJPH", "scope": "Product: Gelatin",
    }
    original = _result([_issue(), _issue("scope")])
    result = reconcile("halal_certificate", text, fields, deepcopy(original))
    _assert_partition(original["advisory"], result, [], [0, 1])
    assert result["verdict"] == "ok"


# U: prompt suppression and actual reconciliation use the same public decision.
@pytest.fixture
def rv4_verify_prompts(monkeypatch):
    prompts = []

    def llm(system, user):
        prompts.append(user)
        return {"verdict": "warn", "doc_type_ok": True, "detected_type": "halal_certificate",
                "field_issues": [_issue(), _issue("scope")], "summary": "원문 재검토 필요"}

    monkeypatch.setattr(intake.ai_local, "provider", lambda: "openai")
    monkeypatch.setattr(intake.ai_local, "llm_json", llm)
    return prompts


@pytest.mark.parametrize("mode,doc_type,text,fields,expected", [
    ("on", "halal_certificate", "Issuer: BPJPH\nProduct: Gelatin\nStatus: ACTIVE",
     {"issuer": "BPJPH", "scope": "Gelatin"}, ["issuer", "scope"]),
    (" ON ", "halal_certificate", "Issuer: BPJPH\nProduct: Gelatin",
     {"issuer": "BPJPH", "scope": "Gelatin"}, ["issuer", "scope"]),
    ("off", "halal_certificate", "Issuer: BPJPH\nProduct: Gelatin",
     {"issuer": "BPJPH", "scope": "Gelatin"}, []),
    ("shadow", "halal_certificate", "Issuer: BPJPH\nProduct: Gelatin",
     {"issuer": "BPJPH", "scope": "Gelatin"}, []),
    ("unknown", "halal_certificate", "Issuer: BPJPH", {"issuer": "BPJPH"}, []),
    ("on", "other", "Issuer: BPJPH\nProduct: Gelatin", {"issuer": "BPJPH", "scope": "Gelatin"}, []),
    ("on", "quality_cert", "Issuer: BPJPH", {"issuer": "BPJPH"}, []),
    ("on", "halal_certificate", "Issuer: BPJPH\nProduct: Gelatin\nSource: Porcine skin",
     {"issuer": "BPJPH", "scope": "Gelatin"}, []),
    ("on", "halal_certificate", "Issuer: BPJPH\nProduct: Gelatin\nSource: alcohol",
     {"issuer": "BPJPH", "scope": "Gelatin"}, []),
    ("on", "halal_certificate", "EXCLUDED FROM HALAL CERTIFICATION:\nIssuer: BPJPH\nProduct: Gelatin",
     {"issuer": "BPJPH", "scope": "Gelatin"}, []),
    ("on", "halal_certificate", "Issuer: BPJPH\nProduct: Gelatin\nStatus: dicabut",
     {"issuer": "BPJPH", "scope": "Gelatin"}, []),
    ("on", "halal_certificate", "Issuer: BPJPH\nProduct: Gelatin\nStatus: belum terbit",
     {"issuer": "BPJPH", "scope": "Gelatin"}, []),
    ("on", "halal_certificate", "Issuer: N/A\nProduct: 없음\nStatus: ACTIVE",
     {"issuer": "N/A", "scope": "없음"}, []),
    ("on", "halal_certificate", "Issuer: BPJPH\nProduct: Gelatin\nStatus: ACTIVE\nIssuer MUI",
     {"issuer": "BPJPH", "scope": "Collagen"}, []),
    ("on", "halal_certificate", "Issuer: BPJPH\nProduct: Gelatin",
     {"issuer": "BPJPH", "scope": "Collagen"}, ["issuer"]),
    ("on", "halal_certificate", "Issuer: BPJPH", {}, []),
])
def test_u_prompt_lists_only_fields_reconcile_can_move(monkeypatch, rv4_verify_prompts,
                                                      mode, doc_type, text, fields, expected):
    from app.advisory_reconcile import confirmable_fields

    monkeypatch.setenv("GLHAC_ADVISORY_RECONCILE", mode)
    assert list(confirmable_fields(doc_type, text, fields)) == expected
    original = _result([_issue(field) for field in fields])
    reconciled = reconcile(doc_type, text, fields, deepcopy(original))
    assert [item["field"] for item in reconciled.get("superseded", [])] == expected
    result = intake.verify_extraction(doc_type, "certificate.txt", text, deepcopy(fields))
    assert rv4_verify_prompts
    for prompt in rv4_verify_prompts:
        phrase = "다음 필드는 시스템이 원문 라벨 줄과 일치를 확인했다: "
        if expected:
            assert phrase + json.dumps(expected, ensure_ascii=False) in prompt
        else:
            assert phrase not in prompt
            assert "이 필드들의 값 일치 여부는 지적하지 말고" not in prompt
    if mode in ("off", "shadow"):
        assert not result.get("superseded")
        assert {item["field"] for item in result["advisory"]} == {"issuer", "scope"}


def test_u_document_guard_scans_beyond_each_prompt_chunk(monkeypatch, rv4_verify_prompts):
    class Chunks(list):
        partial = False

    chunks = Chunks(["Issuer: BPJPH\nProduct: Gelatin\nStatus: ACTIVE", "Status: REVOKED"])
    monkeypatch.setattr(intake, "document_chunks", lambda *args, **kwargs: chunks)
    result = intake.verify_extraction("halal_certificate", "certificate.txt", "\n".join(chunks),
                                      {"issuer": "BPJPH", "scope": "Gelatin"})
    assert len(rv4_verify_prompts) == 2
    assert all("시스템이 원문 라벨 줄과 일치를 확인했다" not in prompt for prompt in rv4_verify_prompts)
    assert not result.get("superseded")


def test_u_scanner_failure_omits_confirmation_phrase(monkeypatch, rv4_verify_prompts):
    def unavailable(text):
        raise RuntimeError("scanner unavailable")

    monkeypatch.setattr(screening, "scan_text", unavailable)
    result = intake.verify_extraction("halal_certificate", "certificate.txt", "Issuer: BPJPH", {"issuer": "BPJPH"})
    assert rv4_verify_prompts
    assert all("시스템이 원문 라벨 줄과 일치를 확인했다" not in prompt for prompt in rv4_verify_prompts)
    assert not result.get("superseded")


@pytest.mark.parametrize("doc_type,text,fields", [
    (None, "Issuer: BPJPH", {"issuer": "BPJPH"}),
    ("halal_certificate", None, {"issuer": "BPJPH"}),
    ("halal_certificate", 1, {"issuer": "BPJPH"}),
    ("halal_certificate", "\t\n", {"issuer": "BPJPH"}),
    ("halal_certificate", "Issuer: BPJPH", None),
    ("halal_certificate", "Issuer: BPJPH", ["issuer"]),
])
def test_u_public_confirmation_fails_closed_on_malformed_inputs(doc_type, text, fields):
    from app.advisory_reconcile import confirmable_fields

    assert confirmable_fields(doc_type, text, fields) == {}


# V: the requested RV5 findings only. Preserve the review inputs in this file;
# the mixed placeholder reproduction exercises only its attachment observation.
# Other blank variants and unregistered synonym/role labels are outside scope.
RV5_MUST_KEEP_CASES = [
    *[pytest.param(
        f"HALAL CERTIFICATE\nIssuer: BPJPH\nProduct: Gelatin\nStatus: {marker}",
        {"issuer": "BPJPH", "scope": "Gelatin"}, ("issuer", "scope"),
        id="neon-split-" + marker)
      for marker in ("NOT - VALID", "NOT - ISSUED", "NOT_ISSUED")],
    pytest.param(
        "Issuer: BPJPH\nCertificate No: --\nCompany: 해당 없음\nProduct: See attached list\nStatus: ACTIVE",
        {"cert_no": "--", "company_name": "해당 없음", "scope": "See attached list"}, ("scope",),
        id="neon-attachment-in-mixed-placeholders"),
    *[pytest.param(
        f"Company: {value}\nIssuer: BPJPH", {"company_name": value}, ("company_name",),
        id="neon-legal-form-" + value)
      for value in ("Co., Ltd.", "PT", "주식회사")],
    pytest.param(
        "NOT HALAL:\nIssuer: BPJPH\nProduct: Gelatin\nStatus: INACTIVE",
        {"issuer": "BPJPH", "scope": "Gelatin"}, ("issuer", "scope"),
        id="neon-not-halal-inactive"),
    *[pytest.param(
        f"SERTIFIKAT HALAL\nPenerbit: BPJPH\nProduk: Gelatin\nStatus: {marker}",
        {"issuer": "BPJPH", "scope": "Gelatin"}, ("issuer", "scope"),
        id="neon-indonesian-" + marker)
      for marker in ("belum disetujui", "nonaktif")],
    pytest.param(
        "SERTIFIKAT HALAL\nPenerbit: BPJPH\nDIKECUALIKAN:\nProduk: Gelatin",
        {"issuer": "BPJPH", "scope": "Gelatin"}, ("issuer", "scope"),
        id="neon-dikecualikan-section"),
    *[pytest.param(
        "Issuer: BPJPH\nProduct: Gelatin\nSource: " + risk,
        {"issuer": "BPJPH", "scope": "Gelatin"}, ("issuer", "scope"),
        id="neon-wrapped-" + risk.replace("\n", "-"))
      for risk in ("minuman\nkeras", "ang\nciu")],
    *[pytest.param(
        "발급기관: BPJPH\n품목: 젤라틴\n원재료: " + risk,
        {"issuer": "BPJPH", "scope": "젤라틴"}, ("issuer", "scope"),
        id="neon-korean-spacing-" + risk)
      for risk in ("돼 지 껍질", "알 코 올", "에 탄 올")],
    pytest.param(
        "Company: PT Alpha Food*\nIssuer: BPJPH\n*Valid only for domestic retail line",
        {"company_name": "PT Alpha Food"}, ("company_name",), id="neon-company-footnote"),
    pytest.param(
        "Company: PT Alpha / Beta\nIssuer: BPJPH",
        {"company_name": "PT Alpha Beta"}, ("company_name",), id="neon-company-slash"),
]


@pytest.mark.parametrize("text,fields,note_fields", RV5_MUST_KEEP_CASES)
@pytest.mark.parametrize("mode", ["on", "shadow"])
def test_v_rv5_reproductions_must_keep(monkeypatch, text, fields, note_fields, mode):
    from app.advisory_reconcile import confirmable_fields

    monkeypatch.setenv("GLHAC_ADVISORY_RECONCILE", mode)
    original = _result([_issue(field, code) for field in note_fields
                        for code in ("value_missing", "value_mismatch")])
    supplied, supplied_fields = deepcopy(original), deepcopy(fields)
    result = reconcile("halal_certificate", text, supplied_fields, supplied)
    _assert_partition(original["advisory"], result, list(range(len(original["advisory"]))), [])
    assert result == ({**original, "_reconcile_shadow": []} if mode == "shadow" else original)
    for include_shadow in (False, True):
        confirmed = confirmable_fields("halal_certificate", text, fields, include_shadow=include_shadow)
        assert not set(note_fields).intersection(confirmed)
    assert supplied == original
    assert supplied_fields == fields


RV5_UNSAFE_MARKERS = (
    "NOT HALAL", "NOT COVERED", "OUT OF SCOPE", "INACTIVE", "NOT APPROVED", "LAPSED",
    "PROVISIONAL", "DISQUALIFIED", "belum disetujui", "belum aktif", "belum berlaku",
    "nonaktif", "dikecualikan", "berakhir", "dihentikan", "dilarang", "sementara", "draf", "najis",
)


@pytest.mark.parametrize("marker", RV5_UNSAFE_MARKERS)
@pytest.mark.parametrize("placement", ["header", "tail"])
def test_v_every_new_status_vetoes_the_whole_document(marker, placement):
    from app.advisory_reconcile import confirmable_fields

    body = "Certificate No: ID123\nIssuer: BPJPH\nCompany: ACME\nProduct: Gelatin\nStatus: ACTIVE"
    fields = {"cert_no": "ID123", "issuer": "BPJPH", "company_name": "ACME", "scope": "Gelatin"}
    text = marker + ":\n" + body if placement == "header" else body + "\nUnrelated note: " + marker
    assert all(label_confirmed(field, value, body)[0] for field, value in fields.items())
    original = _result([_issue(field, code) for field in fields
                        for code in ("value_missing", "value_mismatch")])
    assert confirmable_fields("halal_certificate", text, fields) == {}
    assert reconcile("halal_certificate", text, fields, deepcopy(original)) == original


@pytest.mark.parametrize("marker", RV5_UNSAFE_MARKERS)
@pytest.mark.parametrize("field,label", [
    ("issuer", "Issuer"), ("scope", "Product"), ("cert_no", "Certificate No"), ("company_name", "Company"),
])
def test_v_new_status_in_exact_values_must_keep(marker, field, label):
    value = "ACME " + marker
    text = f"{label}: {value}"
    assert label_confirmed(field, value, text) == (False, None)
    original = _result([_issue(field)])
    assert reconcile("halal_certificate", text, {field: value}, deepcopy(original)) == original


@pytest.mark.parametrize("marker", ["NOT VALID", "NOT ISSUED", "NOT HALAL", "OUT OF SCOPE", "belum disetujui"])
@pytest.mark.parametrize("separator", [" - ", "_", ".", " .--_ \t", "\n-\n", " – "])
def test_v_status_separators_are_normalised_only_for_vetoes(marker, separator):
    from app.advisory_reconcile import confirmable_fields

    status = marker.replace(" ", separator)
    text = "HALAL CERTIFICATE\nIssuer: BPJPH\nProduct: Gelatin\nStatus: " + status
    fields = {"issuer": "BPJPH", "scope": "Gelatin"}
    assert label_confirmed("issuer", "BPJPH", text) == (True, "Issuer: BPJPH")
    original = _result([_issue(), _issue("scope")])
    assert confirmable_fields("halal_certificate", text, fields) == {}
    assert reconcile("halal_certificate", text, fields, deepcopy(original)) == original


@pytest.mark.parametrize("text", [
    "Issuer: BP - JPH", "Issuer: BP_JPH", "Issuer: BP.JPH", "Issuer: BP\nJPH",
])
def test_v_veto_copies_never_supply_label_match_evidence(text):
    assert label_confirmed("issuer", "BP JPH", text) == (False, None)
    original = _result([_issue()])
    assert reconcile("halal_certificate", text, {"issuer": "BP JPH"}, deepcopy(original)) == original


@pytest.mark.parametrize("risk", ["돼 지", "알 코 올", "에 탄 올", "돈\t육", "알\u00a0코\u2003올"])
def test_v_korean_spacing_veto_survives_missing_scanner_alias(monkeypatch, risk):
    from app.advisory_reconcile import confirmable_fields

    monkeypatch.setattr(screening, "scan_text", lambda text: [])
    assert line_has_restricted("원재료: " + risk) is True
    text = "발급기관: BPJPH\n품목: 젤라틴\n원재료: " + risk
    fields = {"issuer": "BPJPH", "scope": "젤라틴"}
    original = _result([_issue(), _issue("scope")])
    assert confirmable_fields("halal_certificate", text, fields) == {}
    assert reconcile("halal_certificate", text, fields, deepcopy(original)) == original


@pytest.mark.parametrize("alias", [("minuman", "keras"), ("ang", "ciu")])
@pytest.mark.parametrize("linebreak", ["\n", "\r\n", "\r"])
def test_v_adjacent_lines_find_multiword_ontology_aliases(alias, linebreak):
    from app.advisory_reconcile import confirmable_fields

    first, second = alias
    assert line_has_restricted("Source: " + first) is False
    assert line_has_restricted(second) is False
    assert line_has_restricted(first + " " + second) is True
    text = "Issuer: BPJPH\nProduct: Gelatin\nSource: " + first + linebreak + second
    fields = {"issuer": "BPJPH", "scope": "Gelatin"}
    original = _result([_issue(), _issue("scope")])
    assert confirmable_fields("halal_certificate", text, fields) == {}
    assert reconcile("halal_certificate", text, fields, deepcopy(original)) == original


@pytest.mark.parametrize("symbol", ["*", "†", "※", "/", "&", "#", "-", "_", "+", ":", ";", "@", "\\", "™"])
@pytest.mark.parametrize("side", ["source", "extracted"])
def test_v_company_symbols_on_either_side_disable_key_matching(symbol, side):
    value, rest = "PT Alpha Beta", f"PT Alpha {symbol} Beta"
    if side == "extracted":
        value, rest = rest, value
    text = "Company: " + rest + "\nIssuer: BPJPH"
    assert label_confirmed("company_name", value, text) == (False, None)
    original = _result([_issue("company_name", code) for code in ("value_missing", "value_mismatch")])
    assert reconcile("halal_certificate", text, {"company_name": value}, deepcopy(original)) == original


@pytest.mark.parametrize("symbol", ["*", "†", "※", "/", "&", "#", "-", "_", "+", "™"])
def test_v_company_symbols_still_allow_exact_matches(symbol):
    value = f"PT Alpha {symbol} Beta"
    evidence = "Company: " + value
    text = evidence + "\nIssuer: BPJPH"
    assert label_confirmed("company_name", value, text) == (True, evidence)
    original = _result([_issue("company_name")])
    result = reconcile("halal_certificate", text, {"company_name": value}, deepcopy(original))
    _assert_partition(original["advisory"], result, [], [0])
    assert result["superseded"][0]["rule_evidence"] == evidence


@pytest.mark.parametrize("value,source", [
    ("Alpha Food Ltd.", "PT Alpha Food"), ("Alpha Food", "PT Alpha, Food"),
    ("한빛 식품", "주식회사 한빛 식품"), ("Alpha 123", "PT Alpha 123"),
])
def test_v_allowed_company_key_characters_retain_equivalence(value, source):
    text = "Company: " + source
    assert label_confirmed("company_name", value, text) == (True, text)
    original = _result([_issue("company_name")])
    result = reconcile("halal_certificate", text, {"company_name": value}, deepcopy(original))
    _assert_partition(original["advisory"], result, [], [0])


RV5_BLANK_VALUES = (
    "see attached", "See attached list", "SEE ATTACHMENT", "See attachment 1",
    "lihat lampiran", "Lihat lampiran A", "별첨", "별첨 참조", "첨부 참조", "첨부 참조 1",
    "refer to annex", "Refer to annex A", "PT", "CV", "Ltd", "Co", "Inc", "LLC", "Corp",
    "주식회사", "(주)", "Co., Ltd.", "Co. Ltd.", "Ltd.", "Inc.",
)


@pytest.mark.parametrize("placeholder", RV5_BLANK_VALUES)
@pytest.mark.parametrize("field,label", [
    ("cert_no", "Certificate No"), ("issuer", "Issuer"), ("company_name", "Company"), ("scope", "Product"),
])
def test_v_references_and_legal_forms_never_confirm_exact_values(placeholder, field, label):
    text = f"{label}: {placeholder}\nStatus: ACTIVE"
    value = "  " + placeholder.swapcase() + "  "
    assert label_confirmed(field, value, text) == (False, None)
    assert label_confirmed(field, [value], text) == (False, None)
    original = _result([_issue(field, code) for code in ("value_missing", "value_mismatch")])
    assert reconcile("halal_certificate", text, {field: value}, deepcopy(original)) == original


@pytest.mark.parametrize("placeholder", ["See attached list", "Lihat lampiran", "별첨 참조", "첨부 참조", "Refer to annex A"])
@pytest.mark.parametrize("side", ["source", "extracted"])
def test_v_attachment_reference_on_either_company_side_must_keep(placeholder, side):
    value, rest = placeholder, "PT " + placeholder
    if side == "source":
        value, rest = rest, value
    text = "Company: " + rest
    assert label_confirmed("company_name", value, text) == (False, None)
    original = _result([_issue("company_name")])
    assert reconcile("halal_certificate", text, {"company_name": value}, deepcopy(original)) == original


@pytest.mark.parametrize("value", ["PT Alpha Food", "Alpha LLC", "CV Alpha", "주식회사 한빛", "한빛(주)", "Cobalt", "Incanto"])
def test_v_legal_form_with_real_name_is_not_blank(value):
    text = "Company: " + value
    assert label_confirmed("company_name", value, text) == (True, text)
    original = _result([_issue("company_name")])
    result = reconcile("halal_certificate", text, {"company_name": value}, deepcopy(original))
    _assert_partition(original["advisory"], result, [], [0])


@pytest.mark.parametrize("symbol", ["*", "†", "※", "/", "&", "#", "-", "_", "+", "™"])
def test_v_shared_company_symbol_still_requires_exact_match(symbol):
    value = f"Alpha {symbol} Beta Ltd."
    text = f"Company: PT Alpha {symbol} Beta\nIssuer: BPJPH"
    assert label_confirmed("company_name", value, text) == (False, None)
    original = _result([_issue("company_name")])
    assert reconcile("halal_certificate", text, {"company_name": value}, deepcopy(original)) == original


@pytest.mark.parametrize("marker", ["NOT - VALID", "NOT . ISSUED", "NOT_ISSUED", "NOT.–_ VALID"])
def test_v_split_official_markers_in_exact_values_must_keep(marker):
    value = "BPJPH " + marker
    text = "Issuer: " + value
    assert label_confirmed("issuer", value, text) == (False, None)
    original = _result([_issue()])
    assert reconcile("halal_certificate", text, {"issuer": value}, deepcopy(original)) == original
