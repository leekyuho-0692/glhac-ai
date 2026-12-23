"""Korean meat stems favor recall; only explicit homonyms are masked."""

import pytest as _merge_pytest

@_merge_pytest.fixture(autouse=True)
def _merge_edition_mode(monkeypatch):
    monkeypatch.setenv("GLHAC_EDITION", "preassess")

import copy
import json

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from app import mail_features, models, ontology_seed, preassess_materials, screening
from app.db import Base, SessionLocal


MEAT_ALIASES = {
    "ing.pork": ["베이컨", "포크", "돈까스", "돈가스"],
    "ing.beef": ["비프"],
    "ing.chicken": ["치킨"],
    "ing.meat_generic": ["햄", "소시지", "육포", "미트볼", "햄버거"],
}
CERTIFICATE_CASES = [
    ("베이컨", "ing.pork"), ("햄", "ing.meat_generic"), ("소시지", "ing.meat_generic"),
    ("포크엑기스", "ing.pork"), ("비프", "ing.beef"), ("비프시즈닝", "ing.beef"),
    ("치킨엑기스", "ing.chicken"), ("치킨분말", "ing.chicken"),
    ("훈제햄", "ing.meat_generic"), ("햄슬라이스", "ing.meat_generic"),
    ("돈까스", "ing.pork"), ("육포", "ing.meat_generic"), ("미트볼", "ing.meat_generic"),
    ("프레스햄", "ing.meat_generic"), ("혼합프레스햄", "ing.meat_generic"),
    ("로스햄", "ing.meat_generic"), ("런천햄", "ing.meat_generic"),
    ("스모크햄", "ing.meat_generic"), ("비엔나소시지", "ing.meat_generic"),
    ("후랑크소시지", "ing.meat_generic"), ("치킨너겟", "ing.chicken"),
    ("치킨까스", "ing.chicken"), ("비프스테이크", "ing.beef"), ("비프저키", "ing.beef"),
    ("우육포", "ing.meat_generic"), ("포크소시지", "ing.pork"),
    ("치킨소시지", "ing.meat_generic"), ("닭가슴살햄", "ing.meat_generic"),
    ("햄10%", "ing.meat_generic"), ("소시지15%", "ing.meat_generic"),
    ("치킨 무항생제", "ing.chicken"), ("치킨무스", "ing.chicken"),
    ("닭햄", "ing.meat_generic"), ("소햄", "ing.meat_generic"),
    ("치킨햄", "ing.chicken"), ("비프소시지", "ing.meat_generic"),
    ("채소햄버거", "ing.meat_generic"), ("비건햄", "ing.meat_generic"),
    ("돼지고기", "ing.pork"),
]
HOMONYMS = [
    "햄프씨드오일", "그라햄밀가루", "그래햄가루", "그래햄크래커",
    "소시지나무열매추출물", "아포크린", "포크베리추출물", "포크위드", "리포크림", "포크레인",
    "치킨무", "치킨무즙", "치킨무국", "비프로폴리스", "비프로스트", "비프리",
]


@pytest.fixture(autouse=True)
def loaded_ontology(monkeypatch):
    monkeypatch.setenv("GLHAC_EXEMPT_LIST_DATE", "2026-12-15")
    monkeypatch.setattr(screening, "_CACHE", {})
    with SessionLocal() as db:
        screening.load_ontology(db)


def classify(name):
    return preassess_materials.classify_row({
        "name": name, "original_names": [], "group": "product",
    })


def test_quick_check_reports_certificate_tiers_and_actual_basis_for_all_cases(monkeypatch):
    from app import main

    monkeypatch.setenv("GLHAC_EDITION", "preassess")
    monkeypatch.setenv("GLHAC_RATE_LIMIT_PER_MIN", "0")
    monkeypatch.delenv("GLHAC_SMTP_HOST", raising=False)
    monkeypatch.setattr(main, "_RL_WRITE_HITS", {})
    monkeypatch.setattr(mail_features, "_hits", {})
    names = [name for name, _ in CERTIFICATE_CASES] + HOMONYMS
    with TestClient(main.app) as client:
        response = client.post("/pe/quick-check", json={
            "company": "육가공품 검사", "email": "meat-aliases@example.com", "phone": "010-1234-5678",
            "product": "혼합원료", "category": "food", "consent": True, "lang": "ko",
            "ingredients": ", ".join(names),
        })
    assert response.status_code == 200, response.text
    assert response.json()["mail_status"] == "not_configured"
    rows = response.json()["result"]["rows"]
    assert [row["name"] for row in rows] == names
    for row, (_, uid) in zip(rows, CERTIFICATE_CASES):
        assert row["tier"] == "certificate"
        assert any(basis["key"] == "qc_basis_risk" and basis.get("matched_uid") == uid
                   for basis in row["basis"])
        assert not any(basis["key"] == "qc_basis_unknown" for basis in row["basis"])
    assert all(row["tier"] != "certificate" for row in rows[len(CERTIFICATE_CASES):])


