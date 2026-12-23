"""Keep non-alcohol source classification independent of the alcohol exception."""
from types import SimpleNamespace

import pytest

from app import preassess_materials as pm, preassess_sds


@pytest.mark.parametrize("filename", ["화장실_세정제_MSDS.pdf", "손상방지_설비세척제.pdf"])
def test_facility_filename_stems_keep_head_source_group(filename):
    doc = SimpleNamespace(filename=filename, fields={}, text_full="", text_excerpt="")
    expected = ("processing_aid", "manufacturing_document")
    assert pm._document_source_group(doc) == expected
    assert pm.source_group(doc) == expected
    assert pm.source_group(doc, "Water") == expected


@pytest.mark.parametrize("filename,product,use", [
    ("화장실_세정제_MSDS.pdf", "화장실 세정제", "equipment cleaning"),
    ("손상방지_설비세척제.pdf", "손상방지 설비세척제", "equipment cleaning"),
    ("source_SDS.pdf", "Tank Cleaner", "Tank body cleaning"),
])
def test_facility_section_stems_keep_head_source_group(filename, product, use):
    text = (f"Safety Data Sheet\n1. Identification\nProduct name: {product}\n"
            f"Recommended use: {use}\n2. Hazards identification\n"
            "3. Composition\nWater\n4. First-aid measures\n")
    doc = SimpleNamespace(filename=filename, fields={}, text_full=text, text_excerpt=text)
    section, = preassess_sds.sections(text)
    assert section["personal_care"] is False
    assert section["group"] == "processing_aid"
    assert pm._document_source_group(doc)[0] == "processing_aid"
    assert pm.source_group(doc)[0] == "processing_aid"
    assert pm.source_group(doc, "Water")[0] == "processing_aid"


def test_exception_use_boundary_does_not_change_shared_personal_care():
    text = ("1. Identification\nRecommended use: equipment cleaning\n"
            "용도 외 사용 금지: skin care\n2. Hazards identification\n"
            "3. Composition\nWater\n4. First-aid measures\n")
    doc = SimpleNamespace(filename="source_SDS.pdf", fields={}, text_full=text, text_excerpt=text)
    section, = preassess_sds.sections(text)
    assert section["personal_care"] is True
    assert section["group"] == "product"
    assert pm.source_group(doc, "Water")[0] == "product"
