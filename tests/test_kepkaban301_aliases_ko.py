"""Evidence-only Korean names, conservative loading and offline MFDS merging."""
import json
from pathlib import Path
import subprocess
import sys
from types import SimpleNamespace

import pytest

from app import models, ontology_seed, screening
from app.ontology_seed import ONTOLOGY
from scripts import build_kepkaban301_ko_aliases as builder


DATA = Path(__file__).resolve().parents[1] / "app/data"
KOREAN = json.loads((DATA / "kepkaban301_aliases_ko.json").read_text(encoding="utf-8"))
# Reviewed pairs only; the private reference files are not needed by tests.
PREASSESS_SOURCE = "사전심사판 한·영 별칭표(preassess_materials.py)"
SUBMISSION_SOURCE = "업체 제출 서류 한·영 병기(사례)"
FOLLOWUP_ALIASES = [
    ("소듐클로라이드", "Sodium Chloride", "e", 16, SUBMISSION_SOURCE),
    ("염화나트륨", "Sodium chloride", "e", 16, PREASSESS_SOURCE),
    ("탄산칼슘", "Calcium carbonate", "f", 167, PREASSESS_SOURCE),
    ("이산화티탄", "Titanium dioxide", "f", 3499, PREASSESS_SOURCE),
]


@pytest.fixture(autouse=True)
def isolated_screening(monkeypatch):
    monkeypatch.setenv("GLHAC_EXEMPT_LIST_DATE", "2026-12-15")
    monkeypatch.setattr(screening, "_CACHE", {
        "by_e": {}, "by_alias": {}, "by_kma_name": {}, "alias_tok": [], "negated": None})


def write_json(path, value):
    path.write_text(json.dumps(value, ensure_ascii=False), encoding="utf-8")
    return path


def chemical(name="Original Alpha", no=1, cas="57-55-6"):
    return dict(section="f", no=no, name_id=name, name_en=None, cas=[cas], page=35)


def ko_entry(alias="시험원료", en="Original Alpha", no=1, **extra):
    return dict(alias=alias, section="f", no=no, source="synthetic test fixture", en=en, **extra)


def tables(tmp_path, rows, korean=(), manual=None):
    catalogue = write_json(tmp_path / "catalogue.json", rows)
    aliases = write_json(tmp_path / "aliases.json", manual if manual is not None else [])
    output = write_json(tmp_path / "kepkaban301_aliases_ko.json", list(korean))
    return catalogue, aliases, output


def load(paths):
    return screening._load_kepkaban301(paths[0], aliases_path=paths[1])


def install(monkeypatch, indexes):
    monkeypatch.setattr(screening, "_KEPKABAN301_NAMES", indexes[0])
    monkeypatch.setattr(screening, "_KEPKABAN301_CAS", indexes[1])


@pytest.mark.parametrize("ontology_loaded", [False, True])
def test_reviewed_aliases_must_pass_the_allowlist(monkeypatch, ontology_loaded):
    if ontology_loaded:
        items = [models.IngredientOntology(**entry) for entry in ontology_seed._load_ontology()]
        screening.load_ontology(SimpleNamespace(query=lambda _: SimpleNamespace(all=lambda: items)))
    expected = {entry["alias"] for entry in KOREAN}
    assert {"소듐클로라이드", "염화나트륨", "석회석", "탄산칼슘", "이산화티탄"} <= expected
    # Already-installed Korean aliases must not count as baseline exemptions.
    for name in expected:
        assert screening._kepkaban301_ko_alias_risk(name) is None
    install(monkeypatch, screening._load_kepkaban301(ko_aliases_path=False))
    for name in expected:
        result = screening.screen_merged(name)
        assert (result["decision_by"], result["matched_uid"], result["v1_risk"]) == (
            "unmatched_default", None, "low")
    assert screening._kepkaban301_ko_alias_risk("프로필렌글라이콜") == (
        "ontology match: ing.propylene_glycol")
    assert screening._match_kepkaban301("프로필렌글라이콜") == []


@pytest.mark.parametrize("entry", KOREAN, ids=lambda e: e["alias"])
def test_korean_alias_source_name_identifies_exactly_one_original_row(entry):
    names, _ = screening._load_kepkaban301(ko_aliases_path=False)
    source_rows = names[screening._kma_key(entry.get("en") or entry["id"])]
    assert {(r["section"], r["no"]) for r in source_rows} == {
        (entry["section"], entry["no"])}


@pytest.mark.parametrize("alias,en,section,no,source", FOLLOWUP_ALIASES)
def test_followup_alias_preserves_reviewed_pair_and_anonymous_source(alias, en, section, no, source):
    assert [entry for entry in KOREAN if entry["alias"] == alias] == [
        dict(alias=alias, en=en, section=section, no=no, source=source)]
    names, _ = screening._load_kepkaban301(ko_aliases_path=False)
    assert screening._kma_key(alias) not in names


def test_korean_table_has_no_duplicates_or_group_level_translations():
    assert KOREAN
    assert len(KOREAN) == len({screening._kma_key(e["alias"]) for e in KOREAN})
    # These ontology records group different chemicals or a water-supply system;
    # sharing an item with a matching English alias does not prove equivalence.
    ambiguous = {"메타인산나트륨", "피로인산나트륨", "푸마르산제일철", "철분제", "상수도", "수돗물", "소금", "정제염"}
    assert not ambiguous & {e["alias"] for e in KOREAN}


def test_limestone_uses_original_batu_kapur_row_without_inventing_english_or_cas():
    entry, = [entry for entry in KOREAN if entry["alias"] == "석회석"]
    assert (entry["section"], entry["no"], entry["id"]) == ("e", 31, "Batu kapur")
    assert "en" not in entry and "cas" not in entry
    assert all(part in entry["source"] for part in ("p.34", "e No.31", "Batu kapur", "석회석/limestone"))
    row, = screening._match_kepkaban301("석회석")
    assert (row["name_id"], row["name_en"], row["cas"], row["page"]) == ("Batu kapur", None, [], 34)
    assert screening.screen_merged("석회석")["sources"] == ["Kepkaban 301/2026 Lampiran e No.31"]
    assert [(r["section"], r["no"]) for r in screening._match_kepkaban301("탄산칼슘")] == [("f", 167)]
    assert screening._match_kepkaban301("석회석 471-34-1") == []
    assert screening._match_kepkaban301("석회석 1317-65-3") == []


@pytest.mark.parametrize("name", ["소금", "정제염", "Salt", "Garam"])
@pytest.mark.parametrize("cas", ["", " 7647-14-5"])
def test_food_salt_names_are_not_chemical_exemptions(name, cas):
    assert screening._match_kepkaban301(name + cas) == []
    result = screening.screen_merged(name + cas)
    assert result["result"] != "PASS" and result["v1_cert"] != "exempt"


@pytest.mark.parametrize("entry", KOREAN, ids=lambda e: e["alias"])
def test_korean_alias_exempts_with_its_source_row_and_same_row_cas(entry):
    name = entry["alias"]
    matched = screening._match_kepkaban301(name)
    assert [(r["section"], r["no"]) for r in matched] == [(entry["section"], entry["no"])]
    result = screening.screen_merged(name)
    assert (result["result"], result["decision_by"], result["v1_cert"]) == ("PASS", "kepkaban301", "exempt")
    assert result["sources"] == [f"Kepkaban 301/2026 Lampiran {entry['section']} No.{entry['no']}"]
    assert result["required_evidence"] == []
    for cas in matched[0]["cas"]:
        assert screening._match_kepkaban301(f"{name} {cas}") == matched
    wrong_cas = next(cas for cas in ("13463-67-7", "7647-14-5") if cas not in matched[0]["cas"])
    assert screening._match_kepkaban301(f"{name} {wrong_cas}") == []
    wrong_result = screening.screen_merged(f"{name} {wrong_cas}")
    assert wrong_result["decision_by"] != "kepkaban301" and wrong_result["v1_cert"] != "exempt"


@pytest.mark.parametrize("alias,english,section,no,cas", [
    ("칼슘", "Calcium", "e", 6, "7440-70-2"),
    ("카올린", "Kaolin", "e", 10, None),
    ("소듐바이카보네이트", "Sodium Bicarbonate", "f", 231, None),
    ("다이메티콘크로스폴리머", "Dimethicone Crosspolymer", "f", 3370, None),
    ("보론나이트라이드", "Boron Nitride", "f", 3422, "10043-11-5"),
])
def test_reviewed_mfds_examples_preserve_evidence_and_exempt(alias, english, section, no, cas):
    entry, = [e for e in KOREAN if e["alias"] == alias]
    assert (entry["en"], entry["section"], entry["no"]) == (english, section, no)
    if cas is None:
        assert "cas" not in entry and entry["source"] == builder.SOURCE_MISSING_CAS
    else:
        assert entry["cas"] == cas and entry["source"] == builder.SOURCE
    result = screening.screen_merged(alias)
    assert (result["result"], result["decision_by"], result["v1_cert"]) == ("PASS", "kepkaban301", "exempt")
    assert result["sources"] == [f"Kepkaban 301/2026 Lampiran {section} No.{no}"]


@pytest.mark.parametrize("alias", [
    "우레아", "이미다졸리디닐우레아", "디아졸리디닐우레아", "세틸아세테이트", "세트리모늄클로라이드",
    "에틸리시놀리에이트", "에틸살리실레이트", "에틸아세테이트", "아세틱애씨드", "파이루빅애씨드",
    "다이하이드록시아세톤", "다이소듐우리딘포스페이트", "하이드록시엑토인", "셀룰로오스",
    "폴리쿼터늄-10", "옥소티아졸리딘카복실릭애씨드", "폴리아크릴레이트크로스폴리머-11",
    "트라이에틸글라이콜",
])
def test_mfds_source_review_withholds_suspect_aliases_with_a_manual_deny(alias):
    # Persist source-review exclusions so later MFDS merges cannot restore them.
    assert alias not in {e["alias"] for e in KOREAN}
    manual = json.loads((DATA / "kepkaban301_aliases.json").read_text())
    assert builder.name_key(alias) in {builder.name_key(e["alias"]) for e in manual["deny"]}
    assert screening._match_kepkaban301(alias) == []
    result = screening.screen_merged(alias)
    assert result["decision_by"] != "kepkaban301" and result["v1_cert"] != "exempt"


RISKY_NAMES = [
    "돼지", "돼지고기", "돼지기름", "돼지젤라틴", "젤라틴", "콜라겐", "에탄올", "에틸알코올", "우지", "동물성지방",
    "변성알코올", "에틸 알코올", "무수에탄올", "발효에탄올", "특수 변성 알코올", "글리세린", "글리세롤",
    "스테아르산 아연", "스테아린산아연",
    "칼슘 스테아레이트", "스테아르산 칼슘", "스테아린산칼슘", "칼슘 디스테어산", "스테아린산 칼슘",
    # Review A: all ontology statuses/severities must be excluded.
    "트리아세틴", "글리세라이드", "디글리세라이드", "골탄", "향료", "레시틴", "라놀린", "밀랍", "셸락",
    "알란토인", "글리신", "달팽이점액여과물", "히알루론산",
    # Review B: short Korean aliases and stems inside compounds.
    "변성에탄올", "돈피젤라틴", "가수분해 콜라겐", "우지지방산", "펩신처리원료",
]


@pytest.mark.parametrize("name", RISKY_NAMES)
def test_risky_korean_names_are_not_exempt(name):
    assert screening._match_kepkaban301(name) == []
    result = screening.screen_merged(name)
    assert result["result"] != "PASS"
    assert result["decision_by"] != "kepkaban301"
    assert result["v1_cert"] != "exempt"


@pytest.mark.parametrize("name", [
    "락토리얼", "밀락골드", "아크라왁스", "아크라왁스 C", "기타가공품 [유산균]",
    "유함유가공품[밀락골드]", "식품첨가물[소르빈산칼륨]", "폴리에틸렌", "에텐 단일중합체",
    "부틸렌글라이콜", "부틸렌글리콜", "폴리에틸렌테레프탈레이트", "정제포도당", "설탕", "원당",
    "가공소금", "상수도", "옥수수전분",
])
def test_submission_brands_descriptions_and_unmatched_names_are_not_added(name):
    assert name not in {entry["alias"] for entry in KOREAN}
    assert screening._match_kepkaban301(name) == []
    result = screening.screen_merged(name)
    assert result["decision_by"] != "kepkaban301" and result["v1_cert"] != "exempt"


@pytest.mark.parametrize("changes", [
    {"no": 999}, {"section": "a"}, {"en": "Original"}, {"en": "Other Name"},
    {"cas": "7647-14-5"}, {"cas": "57-55-7"}, {"cas": ["57-55-6"]}, {"cas": ""},
    {"source": ""}, {"en": None}, {"alias": ""}, {"alias": "English only"}, {"no": True},
])
def test_loader_rejects_invalid_evidence_without_changing_base_indexes(tmp_path, changes):
    paths = tables(tmp_path, [chemical()], [dict(ko_entry(), **changes)])
    assert load(paths) == screening._load_kepkaban301(paths[0], aliases_path=paths[1], ko_aliases_path=False)


def test_loader_cannot_rescue_excluded_row_or_bootstrap_english_evidence(tmp_path):
    paths = tables(tmp_path, [chemical(), chemical("Other mixture", no=2)], [
        ko_entry(), ko_entry(alias="재번역", en="시험원료"), ko_entry(alias="혼합원료", en="Other mixture", no=2),
    ])
    names, _ = load(paths)
    assert names[screening._kma_key("시험원료")] == [chemical()]
    assert screening._kma_key("재번역") not in names
    assert screening._kma_key("혼합원료") not in names


@pytest.mark.parametrize("same_cas", [False, True])
@pytest.mark.parametrize("reverse", [False, True])
def test_loader_discards_all_korean_contributions_to_multiple_rows(tmp_path, same_cas, reverse):
    rows = [chemical(), chemical("Original Beta", no=2, cas="57-55-6" if same_cas else "7647-14-5")]
    entries = [ko_entry(), ko_entry(en="Original Beta", no=2)]
    paths = tables(tmp_path, rows, entries[::-1] if reverse else entries)
    assert screening._kma_key("시험원료") not in load(paths)[0]


def test_loader_keeps_existing_manual_alias_on_korean_collision(tmp_path):
    rows = [chemical(), chemical("Original Beta", no=2, cas="7647-14-5")]
    paths = tables(tmp_path, rows, [ko_entry()], [
        dict(alias="시험원료", section="f", no=2, note="existing reviewed mapping")])
    assert load(paths)[0][screening._kma_key("시험원료")] == [rows[1]]


def test_loader_keeps_original_name_on_korean_collision(tmp_path):
    rows = [chemical(), chemical("시험원료", no=2)]
    paths = tables(tmp_path, rows, [ko_entry()])
    assert load(paths)[0][screening._kma_key("시험원료")] == [rows[1]]


@pytest.mark.parametrize("denied", ["시험원료", "  ＯＲＩＧＩＮＡＬ   ALPHA  "])
def test_loader_applies_deny_to_korean_and_english_names(tmp_path, denied):
    paths = tables(tmp_path, [chemical()], [ko_entry()], {
        "aliases": [], "deny": [dict(alias=denied, section="f", no=1, note="ambiguous")],
    })
    assert screening._kma_key("시험원료") not in load(paths)[0]
    assert load(paths)[0]["original alpha"] == [chemical()]


@pytest.mark.parametrize("payload", [None, {}, "invalid json"])
def test_missing_or_invalid_korean_file_preserves_old_index(tmp_path, payload):
    paths = tables(tmp_path, [chemical()])
    if payload is None:
        paths[2].unlink()
    elif isinstance(payload, str):
        paths[2].write_text(payload, encoding="utf-8")
    else:
        write_json(paths[2], payload)
    assert load(paths) == screening._load_kepkaban301(paths[0], aliases_path=paths[1], ko_aliases_path=False)


@pytest.mark.parametrize("missing", [False, True])
def test_korean_file_requires_available_manual_deny_table(tmp_path, missing):
    paths = tables(tmp_path, [chemical()], [ko_entry()])
    if missing:
        paths[1].unlink()
    else:
        paths[1].write_text("invalid json", encoding="utf-8")
    assert screening._kma_key("시험원료") not in load(paths)[0]
    assert load(paths)[0]["original alpha"] == [chemical()]


@pytest.mark.parametrize("name", RISKY_NAMES + ["시험원료 pork", "시험원료 ethanol"])
@pytest.mark.parametrize("ontology_loaded", [False, True])
def test_korean_alias_rejects_risky_text_before_indexing(tmp_path, monkeypatch, caplog, name, ontology_loaded):
    if ontology_loaded:
        items = [models.IngredientOntology(**entry) for entry in ONTOLOGY]
        screening.load_ontology(SimpleNamespace(query=lambda _: SimpleNamespace(all=lambda: items)))
    before = screening.screen_merged(name)
    paths = tables(tmp_path, [chemical()], [ko_entry(alias=name)])
    install(monkeypatch, load(paths))
    assert screening._kma_key(name) not in screening._KEPKABAN301_NAMES
    assert screening._match_kepkaban301(name) == []
    assert any(record.levelname == "WARNING" and name in record.getMessage()
               and "risky" in record.getMessage() for record in caplog.records)
    result = screening.screen_merged(name)
    assert result["result"] != "PASS" and result["decision_by"] != "kepkaban301"
    assert result["v1_cert"] != "exempt"
    assert {key: result[key] for key in ("result", "decision_by", "severity")} == {
        key: before[key] for key in ("result", "decision_by", "severity")}


@pytest.mark.parametrize("status", ["haram", "mushbooh", "halal"])
def test_korean_alias_keeps_high_risk_ontology_precedence(status):
    item = models.IngredientOntology(
        ingredient_uid="ing.ko_alias_conflict", canonical_name="propylene glycol",
        aliases={"ko": ["프로필렌글라이콜"]}, default_status=status, severity="high", category="test",
        sources=["animal"], required_evidence=["halal_cert"])
    screening.load_ontology(SimpleNamespace(query=lambda _: SimpleNamespace(all=lambda: [item])))
    result = screening.screen_merged("프로필렌글라이콜")
    assert (result["decision_by"], result["status"], result["matched_uid"]) == (
        "ontology", status, "ing.ko_alias_conflict")
    assert result["severity"] == "high" and "halal_cert" in result["required_evidence"]


def mfds(ko="가상원료", en="Original Alpha", cas="57-55-6", **extra):
    return dict(INGR_KOR_NAME=ko, INGR_ENG_NAME=en, CAS_NO=cas, **extra)


def run_builder(paths, payload, *options):
    source = write_json(paths[0].parent / "mfds.json", payload)
    result = subprocess.run([
        sys.executable, str(Path(builder.__file__)), str(source),
        "--catalogue", str(paths[0]), "--manual-aliases", str(paths[1]), "--output", str(paths[2]), *options,
    ], capture_output=True, text=True, check=True)
    return json.loads(result.stdout)


def test_mfds_cli_dry_run_merge_collision_exclusions_and_idempotence(tmp_path):
    rows = [chemical(), chemical("Original Beta", no=2, cas="7647-14-5"),
            chemical("Shared English", no=3), chemical("Shared English", no=4)]
    existing = [ko_entry(alias="보존별칭", en="Original Beta", no=2, note="keep metadata")]
    paths = tables(tmp_path, rows, existing, [dict(alias="수기별칭", section="f", no=2, note="reviewed")])
    payload = {"response": {"body": {"items": {"item": [
        mfds(), mfds("잘못된번호", cas="7647-14-5"), mfds("다중행", en="Shared English"),
        mfds("보존별칭"), mfds("수기별칭"), mfds("같은한글"),
        mfds("같은한글", en="Original Beta", cas="7647-14-5"), mfds("부분명", en="Original"),
        mfds("비검증번호", cas="57-55-7"),
    ]}}}}
    before = paths[2].read_bytes()
    stats = run_builder(paths, payload, "--dry-run")
    assert (stats["added"], stats["conflicts"], stats["excluded"]) == (1, 4, 3)
    assert stats["dry_run"] is True and paths[2].read_bytes() == before
    stats = run_builder(paths, payload)
    assert stats["added"] == 1 and stats["dry_run"] is False
    saved = json.loads(paths[2].read_text(encoding="utf-8"))
    assert saved == existing + [dict(ko_entry(alias="가상원료", cas="57-55-6"), source=builder.SOURCE)]
    assert load(paths)[0][screening._kma_key("가상원료")] == [rows[0]]
    before = paths[2].read_bytes()
    assert run_builder(paths, payload)["added"] == 0
    assert paths[2].read_bytes() == before


def test_mfds_synonyms_require_flag_and_custom_keys_accept_nested_single_record(tmp_path):
    paths = tables(tmp_path, [chemical()])
    payload = [{"response": {"body": {"items": {"item": {
        "한글": "표준이름", "영어": "Original Alpha", "번호": "57-55-6", "별칭": ["다른이름", "추가이름"],
    }}}}}]
    options = ("--ko-key", "한글", "--en-key", "영어", "--cas-key", "번호", "--synonym-key", "별칭")
    assert run_builder(paths, payload, *options)["added"] == 1
    assert {e["alias"] for e in json.loads(paths[2].read_text())} == {"표준이름"}
    assert run_builder(paths, payload, *options, "--include-synonyms")["added"] == 2
    assert {e["alias"] for e in json.loads(paths[2].read_text())} == {"표준이름", "다른이름", "추가이름"}


def test_mfds_requires_cas_and_synonym_strings_are_conservative(tmp_path):
    paths = tables(tmp_path, [chemical(), chemical("Original Beta", no=2, cas="7647-14-5")])
    payload = [mfds(cas=None, ORIGIN_MAJOR_KOR_NAME="이명하나;이명둘|이명셋\n이명넷"),
               mfds("복수번호", cas="57-55-6;7647-14-5"),
               mfds("같은이명", ORIGIN_MAJOR_KOR_NAME="충돌이명"),
               mfds("다른표준명", en="Original Beta", cas="7647-14-5", ORIGIN_MAJOR_KOR_NAME="충돌이명")]
    stats = run_builder(paths, payload, "--include-synonyms")
    assert (stats["added"], stats["conflicts"], stats["excluded"]) == (2, 1, 6)
    assert stats["excluded_reasons"] == {"invalid_or_multiple_cas": 1, "missing_cas": 5}
    saved = json.loads(paths[2].read_text())
    assert {e["alias"] for e in saved} == {"같은이명", "다른표준명"}
    assert all(e["cas"] for e in saved)
    names, _ = load(paths)
    assert all(screening._kma_key(entry["alias"]) in names for entry in saved)


def test_mfds_cas_can_disambiguate_english_but_not_a_korean_name_across_records(tmp_path):
    rows = [chemical("Shared English"), chemical("Shared English", no=2, cas="7647-14-5")]
    paths = tables(tmp_path, rows)
    payload = [mfds(en="Shared English"), mfds("다중행", en="Shared English", cas=None)]
    stats = run_builder(paths, payload)
    assert stats["added"] == 1 and stats["conflicts"] == 0
    assert stats["excluded_reasons"] == {"missing_cas": 1}
    assert load(paths)[0][screening._kma_key("가상원료")] == [rows[0]]


@pytest.mark.parametrize("denied", ["가상원료", "Original Alpha"])
def test_mfds_applies_manual_deny(tmp_path, denied):
    paths = tables(tmp_path, [chemical()], manual={
        "aliases": [], "deny": [dict(alias=denied, section="f", no=1, note="ambiguous")],
    })
    stats = run_builder(paths, [mfds()])
    assert stats["added"] == 0 and stats["excluded_reasons"] == {"denied": 1}


def test_reviewed_korean_deny_survives_mfds_remerge(tmp_path):
    manual = json.loads((DATA / "kepkaban301_aliases.json").read_text(encoding="utf-8"))
    paths = tables(tmp_path, [chemical("Acetic Acid", no=36), chemical("Original Beta", no=2)],
                   [ko_entry(alias="보존별칭", en="Original Beta", no=2)], manual)
    payload = [mfds("아세틱애씨드", en="Acetic Acid", cas=None),
               mfds("보존별칭", en="Original Beta")]
    before = paths[2].read_bytes()
    for options in [("--dry-run",), (), ()]:
        stats = run_builder(paths, payload, "--allow-missing-cas", *options)
        assert (stats["added"], stats["removed"], stats["conflicts"], stats["unchanged"]) == (0, 0, 0, 1)
        assert stats["excluded_reasons"] == {"denied": 1}
        assert paths[2].read_bytes() == before


def test_mfds_deny_cannot_disambiguate_multiple_english_rows(tmp_path):
    paths = tables(tmp_path, [chemical("Shared English"), chemical("Shared English", no=2)], manual={
        "aliases": [], "deny": [dict(alias="Shared English", section="f", no=1, note="ambiguous")],
    })
    stats = run_builder(paths, [mfds(en="Shared English")])
    assert stats["added"] == 0 and stats["excluded_reasons"] == {"denied": 1}
    assert json.loads(paths[2].read_text()) == []


@pytest.mark.parametrize("options", [(), ("--allow-missing-cas",)])
def test_mfds_fallback_keys_do_not_treat_supplied_cas_as_absent(tmp_path, options):
    paths = tables(tmp_path, [chemical()])
    payload = [dict(INGR_KOR_NM="가상원료", INGR_ENG_NM="Original Alpha", CAS_NO=" ", CAS_NUMBER="7647-14-5")]
    stats = run_builder(paths, payload, *options)
    assert stats["added"] == 0 and stats["excluded_reasons"] == {"cas_mismatch": 1}


def test_mfds_conflicts_across_files_are_independent_of_order(tmp_path, capsys):
    paths = tables(tmp_path, [chemical(), chemical("Original Beta", no=2, cas="7647-14-5")])
    first = write_json(tmp_path / "first.json", [mfds()])
    second = write_json(tmp_path / "second.json", [mfds(en="Original Beta", cas="7647-14-5")])
    for inputs in ((first, second), (second, first)):
        assert builder.main([str(path) for path in inputs] + [
            "--catalogue", str(paths[0]), "--manual-aliases", str(paths[1]), "--output", str(paths[2]),
        ]) == 0
        stats = json.loads(capsys.readouterr().out)
        assert stats["added"] == 0 and stats["conflicts"] == 1
        assert json.loads(paths[2].read_text()) == []


def test_mfds_dry_run_does_not_create_output(tmp_path):
    paths = tables(tmp_path, [chemical()])
    paths[2].unlink()
    assert run_builder(paths, [mfds()], "--dry-run")["added"] == 1
    assert not paths[2].exists()


def test_loader_keeps_d1_water_manual_only(tmp_path, monkeypatch):
    path = write_json(tmp_path / "ko.json", [
        dict(alias="수돗물", section="d", no=1, en="Water", source="MFDS"),
    ])
    baseline = screening._load_kepkaban301(ko_aliases_path=False)
    indexes = screening._load_kepkaban301(ko_aliases_path=path)
    assert indexes == baseline
    assert [(r["section"], r["no"]) for r in indexes[0]["water"]] == [("d", 1)]
    install(monkeypatch, indexes)
    assert screening._match_kepkaban301("수돗물") == []
    assert screening.screen_merged("수돗물")["v1_cert"] != "exempt"


@pytest.mark.parametrize("cas", [None, "1309-37-1"])
def test_loader_rejects_multi_cas_iron_oxide_alias_and_all_cross_matches(tmp_path, monkeypatch, cas):
    entry = ko_entry(alias="적색산화철", en="Iron Oxides", no=3500)
    if cas is not None:
        entry["cas"] = cas
    path = write_json(tmp_path / "ko.json", [entry])
    indexes = screening._load_kepkaban301(ko_aliases_path=path)
    assert indexes == screening._load_kepkaban301(ko_aliases_path=False)
    install(monkeypatch, indexes)
    for suffix in ("", " 1309-37-1", " 1317-61-9", " 51274-00-1"):
        assert screening._match_kepkaban301("적색산화철" + suffix) == []
        assert screening.screen_merged("적색산화철" + suffix)["v1_cert"] != "exempt"


@pytest.mark.parametrize("supplied", ["57-55-6", "7647-14-5"])
def test_loader_supplied_cas_must_belong_to_the_target_row(tmp_path, monkeypatch, supplied):
    rows = [chemical("Shared English"), chemical("Shared English", no=2, cas="7647-14-5")]
    paths = tables(tmp_path, rows, [ko_entry(en="Shared English", cas=supplied)])
    install(monkeypatch, load(paths))
    expected = [rows[0]] if supplied == "57-55-6" else []
    assert screening._match_kepkaban301("시험원료") == expected
    assert screening._match_kepkaban301("시험원료 57-55-6") == expected
    assert screening._match_kepkaban301("시험원료 7647-14-5") == []


@pytest.mark.parametrize("changes", [
    {"id": "Other name"}, {"id": ""}, {"id": None},
    {"id": "Original Alpha", "en": "Other name"},
])
def test_loader_indonesian_evidence_must_be_the_original_row_name(tmp_path, changes):
    entry = dict(alias="시험원료", section="f", no=1, source="reviewed source", **changes)
    paths = tables(tmp_path, [chemical()], [entry])
    assert load(paths) == screening._load_kepkaban301(paths[0], aliases_path=paths[1], ko_aliases_path=False)


@pytest.mark.parametrize("status,severity,evidence", [
    ("haram", "low", []), ("halal", "high", []),
    ("halal", "low", ["halal_cert"]), ("halal", "low", ["reformulation"]),
    ("mushbooh", "medium", []), ("mushbooh", "low", []), ("halal", "low", []),
])
def test_loader_rejects_each_live_ontology_risk_signal(tmp_path, caplog, status, severity, evidence):
    item = models.IngredientOntology(
        ingredient_uid="ing.review_risk", canonical_name="Review substance", aliases={"ko": ["검토원료"]},
        default_status=status, severity=severity, required_evidence=evidence, category="test")
    screening.load_ontology(SimpleNamespace(query=lambda _: SimpleNamespace(all=lambda: [item])))
    paths = tables(tmp_path, [chemical()], [ko_entry(alias="검토원료")])
    assert screening._kma_key("검토원료") not in load(paths)[0]
    assert any("ontology match: ing.review_risk" in record.getMessage() for record in caplog.records)
    merged, stats = builder.merge_aliases([mfds(ko="검토원료")], [], {"original alpha": [chemical()]}, set())
    assert merged == [] and stats["excluded_reasons"] == {"risky_korean_name": 1}


@pytest.mark.parametrize("cas", [None, "", "   ", []])
def test_mfds_excludes_records_with_missing_cas(cas):
    merged, stats = builder.merge_aliases([mfds(cas=cas)], [], {"original alpha": [chemical()]}, set())
    assert merged == [] and stats["excluded_reasons"] == {"missing_cas": 1}


def test_mfds_excludes_records_without_a_cas_field():
    record = mfds()
    del record["CAS_NO"]
    merged, stats = builder.merge_aliases([record], [], {"original alpha": [chemical()]}, set())
    assert merged == [] and stats["excluded_reasons"] == {"missing_cas": 1}


@pytest.mark.parametrize("cas_fields", [
    {}, {"CAS_NO": None}, {"CAS_NO": ""}, {"CAS_NO": " \t "}, {"CAS_NO": []},
])
@pytest.mark.parametrize("row_cas", [[], ["57-55-6"]])
@pytest.mark.parametrize("section", ["e", "f", "g"])
def test_mfds_missing_cas_opt_in_requires_unique_chemical_row(cas_fields, row_cas, section):
    record = dict(INGR_KOR_NAME="가상원료", INGR_ENG_NAME=" ORIGINAL   ALPHA ", **cas_fields)
    row = dict(chemical(), section=section, cas=row_cas)
    # Repeated index references are still the same original row.
    names = {"original alpha": [row, row]}
    assert builder.merge_aliases([record], [], names, set())[0] == []
    merged, stats = builder.merge_aliases([record], [], names, set(), allow_missing_cas=True)
    assert stats["added"] == 1 and stats["excluded"] == stats["conflicts"] == 0
    assert merged == [dict(alias="가상원료", section=section, no=1, en="ORIGINAL   ALPHA",
                           source="MFDS 화장품 원료성분정보 (영문 표준명 일치, CAS 미기재)")]


def test_mfds_missing_cas_cli_dry_run_load_and_idempotence(tmp_path):
    rows = [chemical(), dict(chemical("Original Beta", no=2), cas=[])]
    paths = tables(tmp_path, rows)
    payload = [mfds(cas=None, INGR_SYNONYM="출력하지않는이명"),
               mfds("추가원료", en="Original Beta", cas="")]
    before = paths[2].read_bytes()
    stats = run_builder(paths, payload, "--allow-missing-cas", "--dry-run")
    assert stats["added"] == 2 and stats["dry_run"] is True
    assert paths[2].read_bytes() == before
    stats = run_builder(paths, payload, "--allow-missing-cas")
    assert stats["added"] == 2 and stats["dry_run"] is False
    saved = json.loads(paths[2].read_text())
    assert {e["alias"] for e in saved} == {"가상원료", "추가원료"}
    assert all(e["source"] == builder.SOURCE_MISSING_CAS and "cas" not in e for e in saved)
    names, _ = load(paths)
    assert names[builder.name_key("가상원료")] == [rows[0]]
    assert names[builder.name_key("추가원료")] == [rows[1]]
    before = paths[2].read_bytes()
    stats = run_builder(paths, payload, "--allow-missing-cas")
    assert stats["added"] == 0 and stats["unchanged"] == 2
    assert paths[2].read_bytes() == before


@pytest.mark.parametrize("second_cas", [[], ["57-55-6"], ["7647-14-5"]])
@pytest.mark.parametrize("reverse", [False, True])
def test_mfds_missing_cas_rejects_multiple_rows_even_with_deny(second_cas, reverse):
    rows = [chemical(), dict(chemical(no=2), cas=second_cas)]
    names = {"original alpha": rows[::-1] if reverse else rows}
    denied = {("f", 2, builder.name_key("가상원료"))}
    merged, stats = builder.merge_aliases([mfds(cas=None)], [], names, denied, allow_missing_cas=True)
    assert merged == [] and stats["excluded_reasons"] == {"multiple_english_rows": 1}


@pytest.mark.parametrize("english", [None, "", "Original", "Unlisted substance"])
def test_mfds_missing_cas_still_requires_exact_english_index_key(english):
    merged, stats = builder.merge_aliases([mfds(en=english, cas=None)], [],
                                          {"original alpha": [chemical()]}, set(), allow_missing_cas=True)
    assert merged == [] and stats["excluded"] == 1


def test_mfds_allow_missing_cas_preserves_cas_disambiguation_and_mismatch_rejection():
    rows = [chemical(), chemical(no=2, cas="7647-14-5")]
    merged, stats = builder.merge_aliases([
        mfds(), mfds("불일치한글", cas="13463-67-7"), mfds("영문불일치", en="Unlisted substance"),
    ], [], {"original alpha": rows}, set(), allow_missing_cas=True)
    assert merged == [dict(alias="가상원료", section="f", no=1, source=builder.SOURCE,
                           en="Original Alpha", cas="57-55-6")]
    assert stats["excluded_reasons"] == {"cas_mismatch": 1, "english_not_indexed": 1}


@pytest.mark.parametrize("allow_missing_cas", [False, True])
def test_mfds_cas_typo_in_original_row_cannot_identify_another_english_name(allow_missing_cas):
    names, _ = screening._load_kepkaban301(ko_aliases_path=False)
    assert any(row["cas"] == ["26172-55-4"] for row in names[builder.name_key("P-Chloro-M-Cresol")])
    merged, stats = builder.merge_aliases([
        mfds("메틸클로로이소치아졸리논", en="Methylchloroisothiazolinone", cas="26172-55-4"),
    ], [], names, set(), allow_missing_cas=allow_missing_cas)
    assert merged == [] and stats["excluded_reasons"] == {"english_not_indexed": 1}


@pytest.mark.parametrize("row_cas", [[], ["57-55-6", "7647-14-5"]])
def test_mfds_supplied_cas_does_not_fall_back_to_name_only(row_cas):
    row = dict(chemical(), cas=row_cas)
    merged, stats = builder.merge_aliases([mfds()], [], {"original alpha": [row]}, set(),
                                          allow_missing_cas=True)
    assert merged == [] and stats["excluded"] == 1


def test_mfds_missing_cas_rejects_multi_cas_row():
    row = dict(chemical(), cas=["57-55-6", "7647-14-5"])
    merged, stats = builder.merge_aliases([mfds(cas=None)], [], {"original alpha": [row]}, set(),
                                          allow_missing_cas=True)
    assert merged == [] and stats["excluded_reasons"] == {"multiple_cas_row": 1}


@pytest.mark.parametrize("denied", ["가상원료", "Original Alpha"])
def test_mfds_missing_cas_applies_manual_deny(denied):
    merged, stats = builder.merge_aliases([mfds(cas=None)], [], {"original alpha": [chemical()]},
                                          {("f", 1, builder.name_key(denied))}, allow_missing_cas=True)
    assert merged == [] and stats["excluded_reasons"] == {"denied": 1}


@pytest.mark.parametrize("name", RISKY_NAMES)
def test_mfds_missing_cas_applies_same_korean_risk_checks(name):
    merged, stats = builder.merge_aliases([mfds(ko=name, cas=None)], [],
                                          {"original alpha": [chemical()]}, set(), allow_missing_cas=True)
    assert merged == [] and stats["excluded_reasons"] == {"risky_korean_name": 1}


@pytest.mark.parametrize("reverse", [False, True])
@pytest.mark.parametrize("include_synonyms", [False, True])
def test_mfds_ingr_synonym_conflicts_even_with_missing_cas(reverse, include_synonyms):
    records = [mfds(cas=None), mfds("다른표준명", en="Unlisted substance", cas=None,
                                   INGR_SYNONYM="가상원료;별도이명", ORIGIN_MAJOR_KOR_NAME="원료 설명")]
    merged, stats = builder.merge_aliases(records[::-1] if reverse else records, [],
                                          {"original alpha": [chemical()]}, set(),
                                          include_synonyms=include_synonyms, allow_missing_cas=True)
    assert merged == [] and stats["conflicts"] == 1


def test_mfds_missing_cas_cannot_override_an_existing_alias_row():
    existing = [ko_entry(alias="가상원료", en="Original Beta", no=2)]
    merged, stats = builder.merge_aliases([mfds(cas=None)], existing,
                                          {"original alpha": [chemical()]}, set(), allow_missing_cas=True)
    assert merged == existing and stats["conflicts"] == 1


@pytest.mark.parametrize("allow_missing_cas", [False, True])
@pytest.mark.parametrize("cas", ["57-55-6;7647-14-5", ["57-55-6"], "57-55-7", 57556, {}, False, "-"])
def test_mfds_excludes_invalid_or_multiple_cas_values(cas, allow_missing_cas):
    merged, stats = builder.merge_aliases([mfds(cas=cas)], [], {"original alpha": [chemical()]}, set(),
                                          allow_missing_cas=allow_missing_cas)
    assert merged == [] and stats["excluded_reasons"] == {"invalid_or_multiple_cas": 1}


@pytest.mark.parametrize("section", ["a", "b", "c", "d", "d.1"])
@pytest.mark.parametrize("cas", [None, "57-55-6"])
def test_mfds_only_accepts_chemical_sections(section, cas):
    row = dict(chemical(), section=section)
    merged, stats = builder.merge_aliases([mfds(cas=cas)], [], {"original alpha": [row]}, set(),
                                          allow_missing_cas=True)
    assert merged == [] and stats["excluded_reasons"] == {"non_chemical_section": 1}


@pytest.mark.parametrize("section", ["e", "f", "g"])
def test_mfds_accepts_single_cas_chemical_rows(section):
    row = dict(chemical(), section=section)
    merged, stats = builder.merge_aliases([mfds()], [], {"original alpha": [row]}, set())
    assert stats["added"] == 1
    assert (merged[0]["section"], merged[0]["cas"]) == (section, "57-55-6")


def test_mfds_rejects_original_water_and_multi_cas_iron_oxide_rows():
    names, _ = screening._load_kepkaban301(ko_aliases_path=False)
    merged, stats = builder.merge_aliases([
        mfds("수돗물", en="Water", cas=""),
        mfds("적색산화철", en="Iron Oxides", cas="1309-37-1"),
    ], [], names, set())
    assert merged == []
    assert stats["excluded_reasons"] == {"missing_cas": 1, "multiple_cas_row": 1}


@pytest.mark.parametrize("other", [
    {"cas": "7647-14-5"}, {"cas": None}, {"cas": "57-55-6;7647-14-5"},
    {"cas": ["57-55-6"]}, {"cas": "57-55-7"}, {"en": None},
    {"en": "Pork Collagen", "cas": "9007-34-5"}, {"en": "Unlisted substance"},
    {"en": "Alternate English"},
])
@pytest.mark.parametrize("reverse", [False, True])
@pytest.mark.parametrize("allow_missing_cas", [False, True])
def test_mfds_conflicts_include_records_excluded_for_any_reason(other, reverse, allow_missing_cas):
    row = chemical()
    names = {"original alpha": [row], "alternate english": [row]}
    records = [mfds(ko="동명이명"), mfds(ko="동명이명", **other)]
    if reverse:
        records.reverse()
    merged, stats = builder.merge_aliases(records, [], names, set(), allow_missing_cas=allow_missing_cas)
    assert merged == [] and stats["added"] == 0 and stats["conflicts"] == 1


def test_mfds_review_reproduction_missing_cas_and_mismatching_cas_conflict():
    records = [mfds(ko="동명이명", cas=None), mfds(ko="동명이명", cas="7647-14-5")]
    merged, stats = builder.merge_aliases(records, [], {"original alpha": [chemical()]}, set())
    assert merged == [] and stats["conflicts"] == 1


@pytest.mark.parametrize("include_synonyms", [False, True])
@pytest.mark.parametrize("reverse", [False, True])
def test_mfds_unlisted_synonym_conflicts_even_without_emitting_synonyms(include_synonyms, reverse):
    records = [mfds(ko="공통한글명"), mfds(ko="다른표준명", en="Pork Collagen", cas="9007-34-5",
                                          ORIGIN_MAJOR_KOR_NAME=[" 공통한글명 "])]
    if reverse:
        records.reverse()
    merged, stats = builder.merge_aliases(records, [], {"original alpha": [chemical()]}, set(),
                                          include_synonyms=include_synonyms)
    assert merged == [] and stats["conflicts"] == 1


@pytest.mark.parametrize("name", RISKY_NAMES + ["시험원료 pork", "시험원료 ethanol"])
@pytest.mark.parametrize("ontology_loaded", [False, True])
def test_mfds_rejects_risky_standard_names_and_synonyms(name, ontology_loaded):
    if ontology_loaded:
        items = [models.IngredientOntology(**entry) for entry in ONTOLOGY]
        screening.load_ontology(SimpleNamespace(query=lambda _: SimpleNamespace(all=lambda: items)))
    names = {"original alpha": [chemical()]}
    merged, stats = builder.merge_aliases([mfds(ko=name)], [], names, set())
    assert merged == [] and stats["excluded_reasons"] == {"risky_korean_name": 1}
    merged, stats = builder.merge_aliases([mfds(ORIGIN_MAJOR_KOR_NAME=[name])], [], names, set(),
                                          include_synonyms=True)
    assert [entry["alias"] for entry in merged] == ["가상원료"]
    assert stats["excluded_reasons"] == {"risky_korean_name": 1}


def test_mfds_same_english_and_cas_duplicates_are_not_conflicts():
    merged, stats = builder.merge_aliases([mfds(), mfds(en=" ORIGINAL   ALPHA ", cas=" 57-55-6 ")],
                                          [], {"original alpha": [chemical()]}, set())
    assert len(merged) == 1 and stats["added"] == 1 and stats["conflicts"] == 0


def test_mfds_conflicting_input_removes_existing_alias_only_on_write(tmp_path):
    existing = [ko_entry(alias="동명이명"), ko_entry(alias="보존별칭")]
    paths = tables(tmp_path, [chemical()], existing)
    payload = [mfds(ko="동명이명"), mfds(ko="동명이명", en="Pork Collagen", cas="9007-34-5")]
    before = paths[2].read_bytes()
    stats = run_builder(paths, payload, "--dry-run")
    assert (stats["added"], stats["conflicts"], stats["removed"]) == (0, 1, 1)
    assert paths[2].read_bytes() == before
    assert run_builder(paths, payload)["removed"] == 1
    assert json.loads(paths[2].read_text()) == [existing[1]]


@pytest.mark.parametrize("stem", [
    "돼지", "돈피", "돈지", "돈육", "젤라틴", "콜라겐", "알코올", "알콜", "에탄올", "주정", "우지", "라드",
    "혈액", "혈장", "동물", "육류", "스테아", "글리세", "레닛", "카제인", "유청", "시스테인", "케라틴",
    "카민", "코치닐", "셸락", "스쿠알", "펩톤", "효소", "와인", "맥주", "술",
])
@pytest.mark.parametrize("ontology_loaded", [False, True])
def test_every_korean_risk_stem_blocks_compounds(tmp_path, stem, ontology_loaded):
    if ontology_loaded:
        items = [models.IngredientOntology(**entry) for entry in ONTOLOGY]
        screening.load_ontology(SimpleNamespace(query=lambda _: SimpleNamespace(all=lambda: items)))
    name = f"전처리{stem}원료"
    assert screening._kepkaban301_ko_alias_risk(name) == "source-dependent Korean name"
    paths = tables(tmp_path, [chemical()], [ko_entry(alias=name)])
    assert screening._kma_key(name) not in load(paths)[0]
    merged, stats = builder.merge_aliases([mfds(ko=name)], [], {"original alpha": [chemical()]}, set())
    assert merged == [] and stats["excluded_reasons"] == {"risky_korean_name": 1}


@pytest.mark.parametrize("alias", ["밀랍", "beeswax", "구연산", "pg"])
def test_seed_ko_and_en_substrings_are_checked_without_db_or_json(tmp_path, monkeypatch, alias):
    # The canonical JSON may replace ONTOLOGY; seed aliases must still be denied.
    monkeypatch.setattr(ontology_seed, "_load_ontology", lambda: [])
    monkeypatch.setattr(screening, "_kepkaban301_ko_ontology_aliases",
                        screening._kepkaban301_ko_ontology_aliases.__wrapped__)
    name = f"전처리{alias}원료"
    assert screening._kepkaban301_ko_alias_risk(name).startswith("ontology match:")
    paths = tables(tmp_path, [chemical()], [ko_entry(alias=name)])
    assert screening._kma_key(name) not in load(paths)[0]
    merged, stats = builder.merge_aliases([mfds(ko=name)], [], {"original alpha": [chemical()]}, set())
    assert merged == [] and stats["excluded_reasons"] == {"risky_korean_name": 1}


@pytest.mark.parametrize("name", ["돼지감자", "우지녹차", "인디고카민", "알코올프리", "원료 gelatin-free"])
def test_alias_admission_does_not_mask_negations_or_homonyms(name):
    assert screening._kepkaban301_ko_alias_risk(name) is not None


@pytest.mark.parametrize("status,severity", [("mushbooh", "medium"), ("mushbooh", "low"), ("halal", "low")])
def test_allowlist_rejects_live_token_matches_even_without_a_substring(tmp_path, status, severity):
    item = models.IngredientOntology(
        ingredient_uid="ing.reordered", canonical_name="Review substance",
        aliases={"ko": ["검토명 가상명"]}, default_status=status, severity=severity,
        required_evidence=[], category="test")
    screening.load_ontology(SimpleNamespace(query=lambda _: SimpleNamespace(all=lambda: [item])))
    name = "가상명 검토명"
    result = screening.screen_merged(name)
    assert (result["decision_by"], result["matched_uid"], result["v1_risk"]) == (
        "ontology", "ing.reordered", "low")
    assert screening._kepkaban301_ko_alias_risk(name).startswith("screening decision: ontology")
    paths = tables(tmp_path, [chemical()], [ko_entry(alias=name)])
    assert screening._kma_key(name) not in load(paths)[0]
    merged, stats = builder.merge_aliases([mfds(ko=name)], [], {"original alpha": [chemical()]}, set())
    assert merged == [] and stats["excluded_reasons"] == {"risky_korean_name": 1}


def test_allowlist_rejects_an_existing_non_korean_catalogue_decision(tmp_path, monkeypatch):
    name = "검증기질"
    row = dict(chemical(), section="c.2")
    monkeypatch.setenv("GLHAC_EXEMPT_LIST_DATE", "2026-08-30")
    monkeypatch.setattr(screening, "_KMA1360_NAMES", {screening._kma_key(name): [row]})
    monkeypatch.setattr(screening, "_KMA1360_CAS", {"57-55-6": [row]})
    assert screening._kepkaban301_ko_alias_risk(name).startswith("screening decision: kma1360")
    paths = tables(tmp_path, [chemical()], [ko_entry(alias=name)])
    assert screening._kma_key(name) not in load(paths)[0]
    merged, stats = builder.merge_aliases([mfds(ko=name)], [], {"original alpha": [chemical()]}, set())
    assert merged == [] and stats["excluded_reasons"] == {"risky_korean_name": 1}


def test_allowlist_baseline_does_not_change_runtime_indexes_or_ontology(monkeypatch):
    indexes = screening._load_kepkaban301()
    install(monkeypatch, indexes)
    cache = screening._CACHE
    snapshot = json.dumps(indexes, sort_keys=True)
    before = screening.screen_merged("석회석")
    assert before["decision_by"] == "kepkaban301"
    assert screening._kepkaban301_ko_alias_risk("석회석") is None
    assert screening._KEPKABAN301_NAMES is indexes[0]
    assert screening._KEPKABAN301_CAS is indexes[1]
    assert screening._CACHE is cache
    assert json.dumps(indexes, sort_keys=True) == snapshot
    assert screening.screen_merged("석회석") == before


def test_mfds_removes_preexisting_risky_aliases_only_on_write(tmp_path):
    existing = [ko_entry(alias=name) for name in (
        "변성에탄올", "트리아세틴", "프로필렌글라이콜", "보존별칭")]
    paths = tables(tmp_path, [chemical()], existing)
    before = paths[2].read_bytes()
    stats = run_builder(paths, [mfds()], "--dry-run")
    assert (stats["added"], stats["removed"], stats["excluded"]) == (1, 3, 3)
    assert stats["excluded_reasons"] == {"risky_korean_name": 3}
    assert paths[2].read_bytes() == before
    assert run_builder(paths, [mfds()])["removed"] == 3
    saved = json.loads(paths[2].read_text())
    assert {entry["alias"] for entry in saved} == {"보존별칭", "가상원료"}
