"""J1: mask known harmless substrings without losing HIGH2 partial matches."""
from collections import Counter
import json
from pathlib import Path
import re

import pytest

from app import screening


@pytest.mark.parametrize("name", [
    "Magnesium sulfate", "Sodium sulfate", "Zinc sulfate", "Sodium lauryl sulfate",
    "Magnesium sulphate", "Sodium bisulfate", "Sodium bisulphate",
    "Sodium thiosulfate", "Sodium thiosulphate", "Natrium Sulfat",
    "Natrium Tiosulfat", "Klopidogrel Bisulfat", "Neostigmine Methylsulfate",
    "Behentrimonium Methosulfate", "Natrium Fosfat", "Kalium Metafosfat",
    "Ferri Pirofosfat", "Zink Posfat", "Na-Heksametaposfat",
    "Kalium Metaf osfat", "Ferric Bulfate", "Cowberry", "Cowberry extract",
    "Collard Greens",
])
def test_embedded_english_words_do_not_raise_text_risk(name):
    assert screening.analyze_text_risk(name) != "high"
    assert screening.screen_text(name)["keyword_risk"] != "high"


@pytest.mark.parametrize("name", [
    "Magnesium sulfate", "Sodium sulfate", "Zinc sulfate", "Sodium lauryl sulfate",
    "Cowberry extract",
])
def test_benign_names_do_not_raise_merged_risk(name):
    result = screening.screen_merged(name)
    assert result["severity"] != "high"
    assert result["v1_risk"] != "high"


@pytest.mark.parametrize("name", [
    "Animal fat", "Fat", "Lard", "Lard oil", "fatty acid", "Fatty acids",
    "Sucrose esters of fatty acids", "돼지기름", "첨가물(돼지기름)",
    "Edible fats", "fats", "bones", "skins", "animals", "meats", "cows",
    "bovines", "chickens", "gelatins", "collagens", "tallows", "rennets",
    "Gelatine", "Gélatine", "Gelatina", "fatty-acid", "fatty-acids", "pigskin",
    "animalfat", "butterfat", "milkfat", "bonemeal", "Sodium tallowate",
    *screening._HIGH1_LATIN, *screening._HIGH2_WORDS,
])
def test_risk_words_and_their_substring_variants_remain_high(name):
    assert screening.analyze_text_risk(name) == "high"
    result = screening.screen_text(name)
    assert result["keyword_risk"] == "high"
    assert result["verdict"] == "high"


@pytest.mark.parametrize("name,note", [
    ("Edible fats", ""), ("Calcined bones", ""), ("fatty-acid", ""),
    ("pigskin", ""), ("Rice with edible fats", ""), ("Rice with butterfat", ""),
    ("Rice", "fried in fats"), ("Water", "filtered with bones"),
    ("Water", "gelatine"), ("Rice", "fatty-acid"), ("Water", "pigskin"),
    ("Water", "sodium tallowate"),
])
def test_review_reproductions_cannot_pass_merged_screening(name, note):
    if name in {"Rice", "Water"}:
        assert screening.screen_merged(name)["result"] == "PASS"
    result = screening.screen_merged(name, note=note)
    assert result["result"] in {"NEEDS_EVIDENCE", "BLOCK"}
    assert result["status"] in {"mushbooh", "haram"}
    assert result["severity"] == "high"
    assert result["v1_risk"] == "high"
    if name in {"Rice", "Water", "Rice with edible fats", "Rice with butterfat"}:
        assert result["decision_by"] == "v1_high"
        assert "source_declaration" in result["required_evidence"]


@pytest.mark.parametrize("benign", [
    "Sodium sulfate", "Magnesium sulphate", "Natrium Fosfat", "Zink Posfat",
    "Kalium Metaf osfat", "Ferric Bulfate", "Cowberry extract",
])
@pytest.mark.parametrize("risk", [
    "fat", "animal fat", "fatty acid", "fatty-acid", "pigskin", "bonemeal",
    "Sodium tallowate", "cow",
])
def test_each_mask_preserves_separate_and_attached_risks(benign, risk):
    # A mask must remove just its own substring, even inside a compound token.
    for text in (f"{benign}; {risk}", f"{risk}; {benign}",
                 f"{benign}{risk}", f"{risk}{benign}"):
        assert screening.analyze_text_risk(text) == "high", text
        assert screening.screen_text(text)["verdict"] == "high", text
    result = screening.screen_merged("Water", note=f"{benign}; {risk}")
    assert result["result"] != "PASS"
    assert result["severity"] == "high"
    assert result["v1_risk"] == "high"
    # HIGH1 still sees the original input and must retain its blocking verdict.
    blocked = screening.screen_merged(benign, note="pork")
    assert blocked["result"] == "BLOCK"


@pytest.mark.parametrize("catalogue,counts", [
    ("kepkaban301", {"fat": 61, "cow": 1}),
    ("kma1360", {"fat": 66}),
])
def test_all_catalogue_names_with_embedded_high2_words(catalogue, counts):
    rows = json.loads((Path(__file__).resolve().parents[1] / "app/data" / f"{catalogue}.json").read_text())
    bounded = {word: re.compile(r"\b" + re.escape(word) + r"\b") for word in screening._HIGH2_WORDS}
    found = Counter()
    for row in rows:
        for field in ("name_id", "name_en"):
            name = row.get(field)
            if not name:
                continue
            keys = screening._name_keys(name)
            partial = [word for word in screening._HIGH2_WORDS
                       if any(word in key for key in keys)
                       and not any(bounded[word].search(key) for key in keys)]
            if partial:
                found.update(partial)
                identity = (row["section"], row["no"], field, name)
                assert screening.analyze_text_risk(name) != "high", identity
                # Recheck all 128 original false positives while retaining a
                # real risk in the same name/note text after the harmless part.
                assert screening.analyze_text_risk(f"{name}; animal fat") == "high", identity
    assert found == counts
