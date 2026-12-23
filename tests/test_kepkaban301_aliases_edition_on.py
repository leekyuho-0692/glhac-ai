"""301 aliases retain source-row identity, ambiguity gates and risk precedence."""

import pytest as _merge_pytest

@_merge_pytest.fixture(autouse=True)
def _merge_edition_mode(monkeypatch):
    monkeypatch.setenv("GLHAC_EDITION", "preassess")

import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from app import models, preassess_materials, screening


DATA = Path(__file__).resolve().parents[1] / "app/data"
MANUAL = [
    ("f", 369, ["Triethanolamine", "트리에탄올아민"]),
    ("f", 3499, ["Titanium Dioxide", "이산화티타늄", "CI 77891", "C.I. 77891"]),
    ("f", 391, ["Silica", "Silicon Dioxide", "실리카", "이산화규소"]),
    ("f", 405, ["Talc", "탈크"]),
    ("f", 3500, ["Iron Oxides", "Iron Oxide", "산화철", "CI 77491", "CI 77492", "CI 77499"]),
    ("d", 1, ["Water", "Aqua", "Purified Water", "Deionized Water", "정제수", "물"]),
]
DENIED = [
    ("f", 382, "Potassium Phosphate"), ("f", 809, "Trimethylene Glycol"),
    ("f", 967, "(+)-Cis-Rose Oxide"), ("f", 984, "CI 15985:1"),
    ("f", 1214, "C18-21 Alkane"), ("f", 1238, "C9-12 Alkane"),
    ("f", 1238, "C9-12-Iso-Alkanes"), ("f", 2680, "Peg-10 Dimethicone"),
    ("f", 2826, "CI 12490"), ("f", 2837, "Pigment Rubine/Lithol Rubine BK"),
    ("f", 2857, "Acid Black 2"), ("f", 2857, "Acid Black 1"),
    ("f", 2857, "CI 20470"), ("f", 2857, "CI 50420"),
    ("f", 2891, "Ferrous Oxide"), ("f", 2891, "CI 77015"),
]


@pytest.fixture(autouse=True)
def isolated_screening(monkeypatch):
    monkeypatch.setenv("GLHAC_EXEMPT_LIST_DATE", "2026-12-15")
    monkeypatch.setattr(screening, "_CACHE", {
        "by_e": {}, "by_alias": {}, "by_kma_name": {}, "alias_tok": [], "negated": None})


@pytest.fixture(scope="module")
def rows():
    return {(r["section"], r["no"]): r
            for r in json.loads((DATA / "kepkaban301.json").read_text(encoding="utf-8"))}


def load_catalogue(tmp_path, rows, aliases=()):
    catalogue = tmp_path / "catalogue.json"
    manual = tmp_path / "aliases.json"
    catalogue.write_text(json.dumps(rows), encoding="utf-8")
    manual.write_text(json.dumps(aliases), encoding="utf-8")
    return screening._load_kepkaban301(catalogue, aliases_path=manual)


def chemical(name, cas=("13463-67-7",), no=1, **extra):
    return dict(no=no, section="f", name_id=name, name_en=None, cas=list(cas), page=35, **extra)


def install(monkeypatch, indexes):
    monkeypatch.setattr(screening, "_KEPKABAN301_NAMES", indexes[0])
    monkeypatch.setattr(screening, "_KEPKABAN301_CAS", indexes[1])


@pytest.mark.parametrize("name", ["Titanium Dioxide", "Water"])
def test_preassess_aliases_require_no_evidence(name):
    status, reasons, tier = preassess_materials.classify_row({
        "name": name, "original_names": [name], "group": "product"})
    assert status == "low_risk"
    assert tier == "none"
    assert "kma1360_only" not in reasons


