"""SJPH receipt evidence tiers, localized requests and alternative uploads."""
import copy
from html import escape

import pytest

from app import main as _m, models, preassess_cases, preassess_materials as pm, preassess_reviewer_mail, screening
from app.db import SessionLocal
from app.routers import preassess_edition as pe
from test_preassess_edition import actors, client, create, documents, events, submit
from test_preassess_material_accuracy import case, document, projection
from test_preassess_workspace import detail, upload


@pytest.mark.parametrize("name", [
    "Pork", "돼지유래물", "Lard", "Gelatin", "Collagen", "Tallow", "Blood", "Hemoglobin",
    "Rennet", "카제인", "Whey", "유청", "L-Cysteine", "Keratin", "Chondroitin",
    "Carmine", "카민", "Cochineal", "Shellac", "Squalane", "Animal fat", "Porcine", "Bovine",
    "Swine", "Beef", "Wine", "와인", "Ethanol", "Ethyl alcohol", "Alcohol", "에탄올", "알코올",
    "주정", "Peptone", "펩톤", "Enzyme", "효소", "E441", "E920",
])
def test_certificate_tier_for_haram_animal_and_alcohol_names(name):
    status, reasons, tier = pm.classify_row({"name": name, "original_names": [name], "group": "product"})
    assert status == "needs_confirmation"
    assert reasons == (["source_check", "kma1360_only"] if name == "Shellac" else ["source_check"])
    assert tier == "certificate"


@pytest.mark.parametrize("name", [
    "병풀추출물", "코치닐선인장추출물", "Aloe barbadensis leaf extract", "Butylene Glycol", "1,3-BG",
    "Glycerin", "글리세린", "Calcium stearate", "EBS", "Erucamide", "Lactobacillus ferment",
    "유산균발효물", "Unknown material ZQX", "Triethanolamine", "개나리추출물",
])
def test_source_tier_for_dual_origin_unmatched_and_nonrisk_substrings(name):
    status, reasons, tier = pm.classify_row({"name": name, "original_names": [name], "group": "product"})
    if name == "Triethanolamine":
        assert (status, reasons, tier) == ("low_risk", ["low_risk_identity"], "none")
        return
    assert status == "needs_confirmation"
    assert reasons == (["source_check", "kma1360_only"] if name == "Butylene Glycol"
                       else ["source_check"])
    assert tier == "source_documents"


@pytest.mark.parametrize("name", ["Twine resin", "Ethanolamine", "Cochineal cactus extract", "코치닐선인장추출물"])
def test_certificate_keywords_do_not_match_unrelated_substrings(monkeypatch, name):
    # Isolate our name matching; an upstream haram/BLOCK verdict must still win.
    monkeypatch.setattr(screening, "screen_merged", lambda name: {
        "status": "mushbooh", "result": "NEEDS_EVIDENCE", "severity": "low", "decision_by": "unmatched_default"})
    assert pm.classify_row({"name": name, "original_names": [name]})[2] == "source_documents"


NON_ETHANOL_ALCOHOLS = [
    f"{prefix} Alcohol" for prefix in (
        "Cetyl", "Cetearyl", "Stearyl", "Behenyl", "Lauryl", "Myristyl", "Oleyl", "Isostearyl",
        "Benzyl", "Phenethyl", "Isopropyl", "Polyvinyl")
] + [prefix + separator + suffix for prefix in (
    "세틸", "세테아릴", "스테아릴", "베헤닐", "라우릴", "미리스틸", "올레일", "이소스테아릴",
    "벤질", "페네틸", "이소프로필", "폴리비닐")
    for separator in ("", " ") for suffix in ("알코올", "알콜")]
ETHANOL_NAMES = [
    "Ethanol", "Alcohol", " alcohol ", "Ethyl alcohol", "Alcohol Denat", "Alcohol Denat.",
    "Denatured alcohol", "SD alcohol", "SD Alcohol 40-B", "Grain alcohol", "Alcohol 96%",
    "Alcohol (CAS 64-17-5)", "(Alcohol)", "에탄올", "에틸알코올", "에틸 알코올", "에틸알콜",
    "알코올", "알콜", "주정", "주류",
    # Unregistered modifiers no longer imply a non-ethanol chemical identity.
    *[prefix + separator + suffix for prefix in ("메틸", "기타물질")
      for separator in ("", " ") for suffix in ("알코올", "알콜")],
]
LIVE_ANIMAL_MATERIALS = ["Beeswax", "밀랍", "Chitosan", "키토산", "Lanolin", "라놀린"]


@pytest.mark.parametrize("name", NON_ETHANOL_ALCOHOLS + ["Benzyl (Alcohol)", "Benzyl Alcohol 99%"])
def test_non_ethanol_alcohols_do_not_require_certificate(name):
    assert not pm._certificate_name_risk(name)
    assert pm.classify_row({"name": name, "original_names": [name], "group": "product"})[2] in {
        "source_documents", "none"}


@pytest.mark.parametrize("name", [
    "Ethanolamine", "Monoethanolamine", "Diethanolamine", "Triethanolamine", "MEA", "TEA",
    "에탄올아민", "모노에탄올아민", "트리에탄올아민",
])
def test_ethanolamine_names_keep_word_boundaries(name):
    assert not pm._CERTIFICATE_CHECK.search(name)
    assert pm.classify_row({"name": name, "original_names": [name], "group": "product"})[2] in {
        "source_documents", "none"}


@pytest.mark.parametrize("name", ETHANOL_NAMES + [
    "Cetyl Alcohol + Ethanol", "Benzyl Alcohol, Alcohol", "세틸알코올/주정",
])
def test_ethanol_aliases_and_separate_ethanol_in_mixtures_require_certificate(name):
    assert pm._CERTIFICATE_CHECK.search(name)
    assert pm.classify_row({"name": name, "original_names": [name], "group": "product"})[2] == "certificate"


@pytest.mark.parametrize("name", LIVE_ANIMAL_MATERIALS)
def test_live_animal_materials_require_source_documents(name):
    assert not pm._CERTIFICATE_CHECK.search(name)
    assert pm.classify_row({"name": name, "original_names": [name], "group": "product"})[2] == "source_documents"


@pytest.mark.parametrize("name", [
    "Cetyl Alcohol", "Benzyl Alcohol", "Polyvinyl Alcohol", "세틸알코올", "세테아릴알코올",
    "벤질알코올", "스테아릴알코올", "Triethanolamine", *LIVE_ANIMAL_MATERIALS,
])
def test_non_ethanol_and_live_animal_receipts_do_not_request_certificate(case, name):
    document(case, "materials.xlsx", [name], kind="material_list", text="Material list")
    row, = projection(case)["rows"]
    expected = "none" if name in {"Benzyl Alcohol", "Triethanolamine"} else "source_documents"
    assert row["evidence_tier"] == expected
    for lang in ("ko", "en", "id"):
        tr = pe._dictionary()[lang]
        check = pe._intake_check(*case, lang)
        if expected == "none":
            assert not any(a["code"] == "material_evidence" for a in check["actions"])
            continue
        action, = [a for a in check["actions"] if a["code"] == "material_evidence"]
        assert action["evidence_type"] == "source_documents"
        assert action["text"] == tr["intake_action_source_documents"].format(names=row["name"])
        assert check["materials"]["needs_confirmation"][0]["reason_codes"] == ["source_documents_missing"]


@pytest.mark.parametrize("name", ["Ethanol", "Alcohol", "Alcohol Denat.", "주정"])
def test_ethanol_receipts_still_request_certificate(case, name):
    document(case, "materials.xlsx", [name], kind="material_list", text="Material list")
    row, = projection(case)["rows"]
    assert row["evidence_tier"] == "certificate"
    for lang in ("ko", "en", "id"):
        check = pe._intake_check(*case, lang)
        action, = [a for a in check["actions"] if a["code"] == "material_evidence"]
        assert "evidence_type" not in action
        assert action["text"] == pe._dictionary()[lang]["intake_action_certificates"].format(names=row["name"])


@pytest.mark.parametrize("name", ["Ectoin", "1,2-Hexanediol", "Hexylene Glycol"])
@pytest.mark.parametrize("registered", [False, True])
def test_1360_only_materials_show_staff_reason_and_request_source_documents(case, name, registered):
    db, c = case
    if registered:
        db.add(models.Material(case_id=c.case_id, name=name, source_known=True,
                               screen_result="PASS", screen_status="halal", screen_severity="low"))
        db.commit()
    else:
        document(case, "materials.xlsx", [name], kind="material_list", text="Material list")
    row, = projection(case)["rows"]
    if name in {"1,2-Hexanediol", "Hexylene Glycol"}:
        assert not row.get("kma1360_only")
        assert "kma1360_only" not in row["risk_reasons"]
        assert (row["evidence_tier"], row["status"]) == ("none", "low_risk")
        for lang in ("ko", "en", "id"):
            assert not [a for a in pe._intake_check(*case, lang)["actions"] if a["code"] == "material_evidence"]
        return
    assert row["kma1360_only"] is True
    assert "kma1360_only" in row["risk_reasons"]
    assert row["evidence_tier"] == "source_documents"
    assert row["status"] == "needs_confirmation"
    for lang in ("ko", "en", "id"):
        check = pe._intake_check(*case, lang)
        action, = [a for a in check["actions"] if a["code"] == "material_evidence"]
        assert action["evidence_type"] == "source_documents"
        assert action["text"] == pe._dictionary()[lang]["intake_action_source_documents"].format(names=row["name"])
        assert pe._dictionary()[lang]["risk_kma1360_only"]


@pytest.mark.parametrize("result", [None, {}, [], {"error": "SCREENING_UNAVAILABLE"}])
def test_legacy_marker_preserves_source_review_when_screening_is_invalid(monkeypatch, result):
    monkeypatch.setattr(screening, "screen_merged", lambda name: result)
    assert pm.classify_row({"name": "Unknown material ZQX", "original_names": ["Unknown material ZQX"]}) == (
        "needs_confirmation", ["source_check"], "source_documents")


@pytest.mark.parametrize("extra,reason", [
    ({"blocked": True}, "blocked"), ({"animal_source": True}, "animal"),
    ({"registered_assessments": [{"screen_result": "BLOCK", "source_known": True}]}, "source_check"),
    ({"registered_assessments": [{"screen_result": "NEEDS_EVIDENCE", "screen_status": "haram", "source_known": True}]}, "source_check"),
    ({"original_names": ["Bovine collagen"]}, "source_check"),
])
def test_row_and_alias_risks_keep_certificate_tier(extra, reason):
    row = {"name": "Unknown material ZQX", "original_names": ["Unknown material ZQX"], **extra}
    assert pm.classify_row(row) == ("needs_confirmation", [reason], "certificate")


@pytest.mark.parametrize("screen", [{"status": "haram", "result": "NEEDS_EVIDENCE"},
                                  {"status": "mushbooh", "result": "BLOCK"}])
def test_screening_risk_is_checked_even_for_plant_or_usage_review(monkeypatch, screen):
    monkeypatch.setattr(screening, "screen_merged", lambda name: screen)
    row = {"name": "병풀추출물", "original_names": ["병풀추출물"], "usage_review_required": True}
    assert pm.classify_row(row) == ("needs_confirmation", ["source_check"], "certificate")


@pytest.mark.parametrize("name", ["Pork", "Gelatin", "Ethanol", "알코올", "Peptone", "Carmine"])
def test_risk_material_receipt_requests_certificate(case, name):
    document(case, "materials.xlsx", [name], kind="material_list", text="Material list")
    row, = projection(case)["rows"]
    assert row["evidence_tier"] == "certificate"
    for lang in ("ko", "en", "id"):
        check = pe._intake_check(*case, lang)
        action, = [a for a in check["actions"] if a["code"] == "material_evidence"]
        assert "evidence_type" not in action  # Legacy action IDs remain stable.
        assert action["text"] == pe._dictionary()[lang]["intake_action_certificates"].format(names=row["name"])
        assert check["materials"]["needs_confirmation"][0]["reason_codes"] == ["certificate_missing"]


@pytest.mark.parametrize("name", ["병풀추출물", "Butylene Glycol", "Glycerin", "Unknown material ZQX", "유산균발효물"])
@pytest.mark.parametrize("registered", [False, True])
def test_source_material_receipt_requests_only_alternative_source_documents(case, name, registered):
    db, c = case
    if registered:
        db.add(models.Material(case_id=c.case_id, name=name, source_known=False,
                               screen_result="NEEDS_EVIDENCE", screen_status="mushbooh"))
        db.commit()
    else:
        document(case, "materials.xlsx", [name], kind="material_list", text="Material list")
    for lang in ("ko", "en", "id"):
        tr = pe._dictionary()[lang]
        check = pe._intake_check(*case, lang)
        action, = [a for a in check["actions"] if a["code"] == "material_evidence"]
        row, = check["materials"]["registered" if registered else "needs_confirmation"]
        assert row["evidence_tier"] == action["evidence_type"] == "source_documents"
        assert row["reason_codes"] == ["source_documents_missing"]
        assert action["text"] == tr["intake_action_source_documents"].format(names=row["name"])
        for content in pe._intake_mail(c.case_id, check)[1:]:
            assert tr["intake_reason_certificate_missing"] not in content
            assert tr["intake_action_certificates"].format(names="").rstrip(": ") not in content


@pytest.mark.parametrize("name,filename,linked", [("Water", "materials.xlsx", False),
    ("Sodium chloride", "materials.xlsx", False), ("Polyethylene", "packaging.xlsx", False),
    ("Water", "materials.xlsx", True), ("Gelatin", "materials.xlsx", True)])
def test_low_risk_exempt_and_linked_materials_have_no_request(case, name, filename, linked):
    document(case, filename, [name], kind="material_list", text="Material list")
    if linked:
        document(case, "certificate.pdf", kind="halal_certificate", fields={"cert_no": "HC-TIER-01", "issuer": "KMF"},
                 text=f"Halal certificate\nProducts: {name}\n")
    row, = projection(case)["rows"]
    if name != "Gelatin":
        assert row["evidence_tier"] == "none"
        assert row["status"] == ("certificate_linked" if linked else "low_risk")
    check = pe._intake_check(*case, "ko")
    assert not any(a["code"] == "material_evidence" for a in check["actions"])


@pytest.mark.parametrize("extra", [{"own_product": True}, {"usage_review_required": True}, {"group": "processing_aid"}])
def test_request_exceptions_still_apply_to_source_and_certificate_tiers(case, monkeypatch, extra):
    document(case, "materials.xlsx", ["Glycerin", "Gelatin"], kind="material_list", text="Material list")
    projected = projection(case)
    for row in projected["rows"]:
        row.update(extra)
    monkeypatch.setattr(pm, "project", lambda sources: projected)
    assert not any(a["code"] == "material_evidence" for a in pe._intake_check(*case, "ko")["actions"])


@pytest.mark.parametrize("lang", ["ko", "en", "id"])
def test_source_request_applicant_and_reviewer_mail_tables(case, lang):
    document(case, "materials.xlsx", ["병풀추출물", "Glycerin"], kind="material_list", text="Material list")
    db, c = case
    draft = pe._build_draft(db, c, pe._documents(db, c.case_id))
    check = pe._intake_check(db, c, lang)
    draft["intake_checks"] = {lang: check}
    tr = pe._dictionary()[lang]
    action, = [a for a in pe._intake_mail_view(c.case_id, check)["actions"] if a["label"] == tr["intake_mail_action_source_documents"]]
    assert {r[0] for r in action["rows"]} == {"병풀추출물", "Glycerin"}
    assert all(r[2] == tr["intake_mail_source_document"] for r in action["rows"])
    reviewer = preassess_reviewer_mail.render(c.case_id, c.company_name, draft, lang, at="2026-12-14T01:00:00Z")
    for render in (pe._intake_mail(c.case_id, check), reviewer):
        _, text, markup = render
        for key in ("intake_mail_action_source_documents", "intake_mail_source_document"):
            assert tr[key] in text and escape(tr[key], quote=True) in markup
    assert tr["material_evidence_tier"] in reviewer[1]


@pytest.mark.parametrize("kind", ["supplier_declaration", "coa_msds", "origin_certificate", "halal_certificate"])
@pytest.mark.parametrize("explicit", [False, True])
def test_source_supplement_accepts_four_types_and_preserves_history(client, actors, kind, explicit):
    cid = create(client, actors)
    documents(cid)
    with SessionLocal() as db:
        db.add(models.DocumentAsset(case_id=cid, filename="materials.xlsx", doc_type="material_list", confidence=.99,
            text_full="Material list", fields={"material_names": ["Glycerin"]}))
        db.commit()
    assert submit(client, actors, cid).status_code == 200
    item, = [i for i in detail(client, actors, cid)["supplement_items"] if i.get("evidence_type") == "source_documents"]
    assert item["doc_type"] == "supplier_declaration" and item["status"] == "missing"
    assert set(item["acceptable_doc_types"]) == {"supplier_declaration", "coa_msds", "origin_certificate", "halal_certificate"}
    assert item["item_id"] == preassess_cases.action_id({"code": "material_evidence", "evidence_type": "source_documents"})
    response, _ = upload(client, actors, cid, {**item, "doc_type": kind} if explicit else None, doc_type=kind)
    assert response.status_code == 200, response.text
    did = response.json()["document_id"]
    assert response.json()["doc_type"] == kind

    def current():
        return next(i for i in detail(client, actors, cid)["supplement_items"] if i["item_id"] == item["item_id"])

    assert current()["document_ids"] == [did] and current()["status"] == "analyzing"
    with SessionLocal() as db:
        doc = db.get(models.DocumentAsset, did)
        doc.confidence = .99
        doc.text_full = "Manufacturer source declaration: Glycerin, vegetable origin"
        doc.fields = {"source": "plant", "manufacturer": "Example"}
        if kind == "halal_certificate":
            doc.text_full = "Halal certificate\nProducts: Glycerin\nManufacturer: Example"
            doc.fields = {"cert_no": "HC-TIER-02", "issuer": "KMF", "expiry_date": "2099-12-31"}
        db.commit()
    assert current()["status"] == "submitted"
    with SessionLocal() as db:
        db.get(models.DocumentAsset, did).review_status = "approved"
        db.commit()
    assert current()["status"] == "confirmed"
    before = copy.deepcopy(events(cid, "pe.supplement_upload"))
    assert submit(client, actors, cid).status_code == 200
    assert current()["document_ids"] == [did] and current()["status"] == "confirmed"
    assert events(cid, "pe.supplement_upload") == before
    if kind == "halal_certificate":
        assert current()["active"] is False  # Frozen submission survives a resolved action.


def test_source_supplement_rejects_unrelated_type(client, actors):
    cid = create(client, actors)
    documents(cid)
    with SessionLocal() as db:
        db.add(models.DocumentAsset(case_id=cid, filename="materials.xlsx", doc_type="material_list", confidence=.99,
            text_full="Material list", fields={"material_names": ["Glycerin"]}))
        db.commit()
    assert submit(client, actors, cid).status_code == 200
    item = next(i for i in detail(client, actors, cid)["supplement_items"] if i.get("evidence_type") == "source_documents")
    response, _ = upload(client, actors, cid, {**item, "doc_type": "nib_business_license"})
    assert response.status_code == 422
