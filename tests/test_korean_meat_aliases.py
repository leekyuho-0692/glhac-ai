"""Korean meat stems favor recall; only explicit homonyms are masked."""

import pytest as _merge_pytest

@_merge_pytest.fixture(autouse=True)
def _merge_edition_mode(monkeypatch):
    monkeypatch.delenv("GLHAC_EDITION", raising=False)

import copy
import json

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from app import material_tiers, models, ontology_seed, screening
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
    return material_tiers.classify_row({
        "name": name, "original_names": [], "group": "product",
    })


@pytest.mark.parametrize("name,uid", CERTIFICATE_CASES)
def test_meat_names_require_certificate_with_correct_status(name, uid):
    assert classify(name)[2] == "certificate"
    result = screening.screen_merged(name)
    assert result["matched_uid"] == uid
    assert result["severity"] == result["v1_risk"] == "high"
    if uid == "ing.pork":
        assert (result["result"], result["status"]) == ("BLOCK", "haram")
    else:
        assert (result["result"], result["status"]) == ("NEEDS_EVIDENCE", "mushbooh")
        assert "halal_slaughter_cert" in result["required_evidence"]
        assert "ing.pork" not in dict(screening.scan_text(name))
    assert result["v1_cert"] != "exempt"
    assert screening._match_kepkaban301(name) == []
    assert uid in dict(screening.scan_text(name))


@pytest.mark.parametrize("name", HOMONYMS)
def test_explicit_homonyms_do_not_raise_meat_risk(name):
    assert classify(name)[2] != "certificate"
    result = screening.screen_merged(name)
    assert result["result"] != "BLOCK" and result["status"] != "haram"
    assert result["severity"] != "high"
    assert screening.analyze_text_risk(name) == "low"
    assert result["matched_uid"] not in MEAT_ALIASES
    assert not set(MEAT_ALIASES).intersection(dict(screening.scan_text(name)))


@pytest.mark.parametrize("name,uid", [
    (name, uid) for uid, aliases in MEAT_ALIASES.items() for name in aliases
])
@pytest.mark.parametrize("template", ["혼합{}원료", "{}15%", "원료[{}]", "abc{}xyz"])
def test_stems_match_substrings_without_affix_or_digit_restrictions(name, uid, template):
    text = template.format(name)
    assert screening.screen_merged(text)["matched_uid"] == uid
    assert uid in dict(screening.scan_text(text))
    assert screening.analyze_text_risk(text) == "high"
    assert classify(text)[2] == "certificate"


@pytest.mark.parametrize("name,uid", [
    ("소고기 햄버거", "ing.beef"), ("치킨 햄버거", "ing.chicken"),
    ("비프소시지", "ing.beef"), ("치킨소시지", "ing.chicken"),
])
def test_species_aliases_remain_visible_alongside_generic_meat(name, uid):
    hits = dict(screening.scan_text(name))
    assert uid in hits and "ing.meat_generic" in hits
    assert "ing.pork" not in hits
    assert screening.screen_merged(name)["status"] == "mushbooh"
    assert classify(name)[2] == "certificate"


@pytest.mark.parametrize("suffix", [
    "", " ", ",원료", ";원료", "(무 절임)", ")", "/원료", "절임", "피클", "즙", "국", "우", "액", "채",
])
def test_chicken_radish_is_masked_only_with_allowed_following_context(suffix):
    name = "치킨무" + suffix
    assert screening.analyze_text_risk(name) == "low"
    assert "ing.chicken" not in dict(screening.scan_text(name))
    assert classify(name)[2] != "certificate"


@pytest.mark.parametrize("name", [
    "치킨 무", "치킨 무즙", "치킨 무항생제", "치킨 무염", "치킨 무뼈", "치킨 무가당",
    "치킨 무색소", "치킨 무방부제", "치킨 무스", "치킨무스", "치킨무분말", "치킨무10%",
    "비프로틴", "비프로스테이크", "비프로엑기스", "비프로(폴리스)",
])
def test_radish_and_beef_homonyms_do_not_mask_unlisted_risk_words(name):
    uid = "ing.chicken" if name.startswith("치킨") else "ing.beef"
    assert screening.screen_merged(name)["matched_uid"] == uid
    assert uid in dict(screening.scan_text(name))
    assert screening.analyze_text_risk(name) == "high"
    assert classify(name)[2] == "certificate"


@pytest.mark.parametrize("benign", HOMONYMS)
@pytest.mark.parametrize("template,uid", [
    ("{} + 베이컨칩", "ing.pork"), ("{}(포크엑기스)", "ing.pork"),
    ("비프시즈닝{}", "ing.beef"), ("햄{}", "ing.meat_generic"),
])
def test_homonym_masks_preserve_separate_and_attached_meat(benign, template, uid):
    text = template.format(benign)
    assert classify(text)[2] == "certificate"
    assert screening.screen_merged(text)["matched_uid"] == uid
    assert uid in dict(screening.scan_text(text))
    assert screening.analyze_text_risk(text) == "high"


@pytest.mark.parametrize("name", ["햄 무첨가", "베이컨 불포함", "비프 미함유", "치킨 없음", "소시지 무첨가"])
def test_meat_aliases_keep_existing_negation_rules(name):
    assert classify(name)[2] != "certificate"
    assert screening.analyze_text_risk(name) != "high"


def test_keyword_rules_keep_generic_meat_out_of_haram_without_ontology(monkeypatch):
    monkeypatch.setattr(screening, "_CACHE", {
        "by_e": {}, "by_alias": {}, "by_kma_name": {}, "alias_tok": [], "negated": None,
    })
    for name, uid in CERTIFICATE_CASES:
        result = screening.screen_merged(name)
        assert result["matched_uid"] is None, name
        assert result["severity"] == result["v1_risk"] == "high", name
        expected = ("BLOCK", "haram") if uid == "ing.pork" else ("NEEDS_EVIDENCE", "mushbooh")
        assert (result["result"], result["status"]) == expected, name


@pytest.mark.parametrize("ontology_loaded", [False, True])
def test_meat_aliases_cannot_enter_kepkaban301_exemptions(tmp_path, monkeypatch, ontology_loaded):
    if not ontology_loaded:
        monkeypatch.setattr(screening, "_CACHE", {
            "by_e": {}, "by_alias": {}, "by_kma_name": {}, "alias_tok": [], "negated": None,
        })
    catalogue = tmp_path / "catalogue.json"
    manual = tmp_path / "aliases.json"
    korean = tmp_path / "kepkaban301_aliases_ko.json"
    catalogue.write_text(json.dumps([
        {"section": "f", "no": 1, "name_id": "Original Alpha", "name_en": None,
         "cas": ["57-55-6"], "page": 35},
    ]), encoding="utf-8")
    manual.write_text("[]", encoding="utf-8")
    korean.write_text(json.dumps([
        {"alias": name, "section": "f", "no": 1, "en": "Original Alpha", "source": "test fixture"}
        for name, _ in CERTIFICATE_CASES
    ], ensure_ascii=False), encoding="utf-8")
    indexes = screening._load_kepkaban301(catalogue, aliases_path=manual, ko_aliases_path=korean)
    assert "original alpha" in indexes[0]
    for name, _ in CERTIFICATE_CASES:
        assert screening._kepkaban301_ko_alias_risk(name) is not None
        assert screening._kma_key(name) not in indexes[0]


def test_material_api_reports_certificate_tiers_and_actual_matches_for_all_cases(monkeypatch):
    from app import main

    monkeypatch.setenv("GLHAC_RATE_LIMIT_PER_MIN", "0")
    monkeypatch.setattr(main, "_RL_WRITE_HITS", {})
    names = [name for name, _ in CERTIFICATE_CASES] + HOMONYMS
    created = {}
    with TestClient(main.app) as client:
        response = client.post("/auth/login", json={"username": "applicant1", "password": "pw"})
        assert response.status_code == 200, response.text
        headers = {"Authorization": "Bearer " + response.json()["token"]}
        response = client.post("/cases", headers=headers, json={"company_name": "육가공품 검사"})
        assert response.status_code == 200, response.text
        case_id = response.json()["case_id"]
        for name in names:
            response = client.post(f"/cases/{case_id}/materials", headers=headers, json={"name": name})
            assert response.status_code == 200, response.text
            created[name] = response.json()
        response = client.get(f"/cases/{case_id}/materials", headers=headers)
        assert response.status_code == 200, response.text
        rows = response.json()
    assert len(rows) == len(names)
    listed = {row["name"]: row for row in rows}
    assert set(listed) == set(names)
    for name, uid in CERTIFICATE_CASES:
        row = created[name]
        assert row["evidence_tier"] == "certificate", name
        result = row["screen"]
        assert result["matched_uid"] == uid, name
        assert result["severity"] == result["v1_risk"] == "high", name
        expected = ("BLOCK", "haram") if uid == "ing.pork" else ("NEEDS_EVIDENCE", "mushbooh")
        assert (result["result"], result["status"]) == expected, name
        if uid != "ing.pork":
            assert "halal_slaughter_cert" in result["required_evidence"], name
    for name in HOMONYMS:
        row = created[name]
        assert row["evidence_tier"] != "certificate", name
        result = row["screen"]
        assert result["result"] != "BLOCK" and result["status"] != "haram", name
        assert result["severity"] != "high", name
        assert result["matched_uid"] not in MEAT_ALIASES, name
    for name, row in created.items():
        assert listed[name]["material_id"] == row["material_id"], name
        assert listed[name]["evidence_tier"] == row["evidence_tier"], name
        for key in ("matched_uid", "result", "status", "severity", "v1_risk"):
            assert listed[name][key] == row["screen"][key], name


@pytest.mark.parametrize("catalogue", ["json", "fallback"])
@pytest.mark.parametrize("alias_shape", ["list", "scalar", "missing"])
def test_seed_reassigns_legacy_ham_idempotently_without_losing_local_edits(
        monkeypatch, catalogue, alias_shape):
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    try:
        with Session(engine) as db:
            def seed_database():
                with monkeypatch.context() as patch:
                    if catalogue == "fallback":
                        patch.setattr("os.path.exists", lambda path: False)
                    return ontology_seed.seed(db)

            seed_database()
            before = {}
            for uid in MEAT_ALIASES:
                item = db.get(models.IngredientOntology, uid)
                if alias_shape == "missing":
                    item.aliases = None
                else:
                    ko = ["현장원료 " + uid]
                    if uid == "ing.pork":
                        ko = [" 햄 ", "햄", *ko, "돼지전용별칭"]
                    en = [" PORK " if uid == "ing.pork" else "Local " + uid]
                    item.aliases = {
                        "ko": ko if alias_shape == "list" else ko[0],
                        "en": en if alias_shape == "list" else en[0],
                        "local": "사용자 별칭", "custom": ["기존 별칭"],
                    }
                item.canonical_name = "현장 이름 " + uid
                item.sources = ["local source"]
                item.required_evidence = [*item.required_evidence, "local_evidence"]
                before[uid] = {column.name: copy.deepcopy(getattr(item, column.name))
                               for column in models.IngredientOntology.__table__.columns}
            db.commit()
            previous = None
            for _ in range(2):
                assert seed_database() == 0
                with Session(engine) as persisted:
                    after = {}
                    for uid, required in MEAT_ALIASES.items():
                        item = persisted.get(models.IngredientOntology, uid)
                        aliases = item.aliases
                        assert set(required) <= set(aliases["ko"])
                        if uid == "ing.pork":
                            assert "햄" not in {value.strip() for value in aliases["ko"]}
                        for language, original in (before[uid]["aliases"] or {}).items():
                            if language in {"ko", "en"}:
                                original = original if isinstance(original, list) else [original]
                                if uid == "ing.pork" and language == "ko":
                                    original = [value for value in original if value.strip() != "햄"]
                                assert aliases[language][:len(original)] == original
                            else:
                                assert aliases[language] == original
                        for language in ("ko", "en"):
                            values = [value.strip().casefold() for value in aliases[language]]
                            assert len(values) == len(set(values))
                        after[uid] = {column.name: copy.deepcopy(getattr(item, column.name))
                                      for column in models.IngredientOntology.__table__.columns}
                        assert after[uid] == {**before[uid], "aliases": aliases}
                    if previous is not None:
                        assert after == previous
                    previous = after
                    screening.load_ontology(persisted)
                    for name, uid in CERTIFICATE_CASES:
                        assert classify(name)[2] == "certificate", name
                        result = screening.screen_merged(name)
                        assert result["matched_uid"] == uid, name
                        assert result["status"] == ("haram" if uid == "ing.pork" else "mushbooh"), name
    finally:
        engine.dispose()
