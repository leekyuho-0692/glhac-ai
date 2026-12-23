"""Material evidence tiers shared with the pre-assessment edition."""
import re
import unicodedata

from . import intake, screening


_CERTIFICATE_EVIDENCE = {"halal_cert", "halal_slaughter_cert", "halal_slaughter_certificate", "reformulation"}


def certificate_facts(doc, *, review_events=None):
    """Use the pre-assessment receipt checks; supplier expiry is informational."""
    from .cert_verify import certificate_evidence_issues, normalize
    from .state_machine import document_review_actor, document_review_events

    fields, text = doc.fields or {}, doc.text_full or doc.text_excerpt or ""
    if doc.doc_type != "halal_certificate":
        return None
    deterministic = intake._deterministic_fields("halal_certificate", text) or {}
    multiline_number = re.search(r"(?:Certificate\s+Number|Nomor\s+Sertifikat)\s*\n(?:[^\n]*\n)?"
                                 r"\s*(ID\d{6,}|[A-Z][A-Z0-9./-]*\d[A-Z0-9./-]*)", text, re.I)
    number = fields.get("cert_no") or fields.get("certificate_no") or deterministic.get("cert_no")
    if not number and multiline_number:
        number = multiline_number[1]
    issuer = fields.get("issuer") or deterministic.get("issuer")
    if re.search(r"BADAN\s+PENYELENGGARA\s+JAMINAN\s+PRODUK\s+HALAL", text, re.I):
        issuer = "BPJPH"
    if not str(number or "").strip() or not str(issuer or "").strip():
        return None
    if review_events is None:
        from sqlalchemy.orm import object_session
        db = object_session(doc)
        review_events = document_review_events(db, doc.case_id) if db is not None else {}
    issues = certificate_evidence_issues({
        "doc_type": doc.doc_type, "fields": {**fields, "cert_no": number}, "filename": doc.filename,
        "text_full": doc.text_full, "text_excerpt": doc.text_excerpt,
        "review_status": doc.review_status,
        "review_actor": document_review_actor(review_events.get(doc.document_id))})
    labelled = intake._deterministic_fields("halal_certificate", text, explicit_only=True).get("cert_no")
    # 접수 목록의 기존 여러 줄 번호 추출은 유지한다. 명시 번호 불일치와 AI 경고는 차단한다.
    if any(issue != "identifier" or labelled or not multiline_number
           or normalize(number) != normalize(multiline_number[1]) for issue in issues):
        return None
    return {"document_id": doc.document_id, "filename": doc.filename, "number": number,
            "issuer": issuer, "expiry_date": fields.get("expiry_date") or deterministic.get("expiry_date"),
            "review_status": doc.review_status}


def case_certificates(db, case_id, *, links_by_doc=None, review_events=None):
    """Load actual certificate links once for a case's material list."""
    from .models import DocumentAsset, MaterialEvidenceLink
    from .state_machine import document_review_events

    if review_events is None:
        review_events = document_review_events(db, case_id)
    if links_by_doc is None:
        links_by_doc = {}
        for link in db.query(MaterialEvidenceLink).filter_by(case_id=case_id):
            links_by_doc.setdefault(link.document_id, {})[link.material_id] = link.link_type or "DIRECT"
    certificates = {}
    for doc in db.query(DocumentAsset).filter_by(case_id=case_id, doc_type="halal_certificate"):
        facts = certificate_facts(doc, review_events=review_events)
        if not facts:
            continue
        material_ids = {mid for mid, kind in links_by_doc.get(doc.document_id, {}).items()
                        if str(kind or "DIRECT").strip().upper() in ("DIRECT", "INDIRECT")}
        if doc.material_id:
            material_ids.add(doc.material_id)
        for material_id in material_ids:
            certificates.setdefault(material_id, []).append(facts)
    return certificates


def ontology_index(db, *, ontology=None):
    """Index DB identities once per batch, preserving the supplied row order."""
    from .models import IngredientOntology

    if ontology is None:
        ontology = db.query(IngredientOntology).all()
    by_uid, by_e_number, order = {}, {}, {}
    for position, item in enumerate(ontology):
        by_uid[item.ingredient_uid] = item
        order[item.ingredient_uid] = position
        for number in screening.extract_e_numbers(item.e_number or ""):
            by_e_number.setdefault(number, []).append(item)
    return {"by_uid": by_uid, "by_e_number": by_e_number, "order": order}


def material_ontology(db, material, *, ontology=None, ontology_index=None):
    """Resolve both stored identities against this DB, independently of the screen cache."""
    from .models import IngredientOntology

    uid = (material.matched_uid or "").strip()
    numbers = set(screening.extract_e_numbers(material.e_number or ""))
    if ontology_index is not None:
        matches = {}
        item = ontology_index["by_uid"].get(uid) if uid or numbers else None
        if item is not None:
            matches[item.ingredient_uid] = item
        for number in numbers:
            for item in ontology_index["by_e_number"].get(number, ()):
                matches[item.ingredient_uid] = item
        return sorted(matches.values(), key=lambda item: ontology_index["order"][item.ingredient_uid])
    if ontology is None:
        if not numbers:
            item = db.get(IngredientOntology, uid) if uid else None
            return [item] if item else []
        ontology = db.query(IngredientOntology).filter(
            (IngredientOntology.ingredient_uid == uid) | IngredientOntology.e_number.isnot(None))
    return [item for item in ontology if item.ingredient_uid == uid
            or numbers.intersection(screening.extract_e_numbers(item.e_number or ""))]


def material_row(db, material, *, certificates_by_material=None, ontology_index=None):
    """Adapt the main assessment's stored fields to the pre-assessment row."""
    from .domain_dict import material_type_code

    if certificates_by_material is None:
        certificates_by_material = case_certificates(db, material.case_id)
    ontology = material_ontology(db, material, ontology_index=ontology_index)
    names = list(dict.fromkeys([material.name, *(item.canonical_name for item in ontology)]))
    return {
        "name": material.name, "original_names": names, "note": material.note,
        "required_evidence": list(dict.fromkeys(code for item in ontology for code in (item.required_evidence or []))),
        "group": "packaging" if material_type_code(material.mat_type) == "packaging" else "product",
        "certificates": certificates_by_material.get(material.material_id, []),
        # This Material's own saved result is not a separate registered assessment.
        "registered_assessments": [],
        "animal_source": material.source == "animal",
        "blocked": material.screen_result == "BLOCK",
        "screen_result": material.screen_result, "screen_status": material.screen_status,
    }


def is_preassessment_restricted(uid, category, status):
    """Shared ontology criterion for pork/alcohol pre-assessment restrictions."""
    return ((category == "alcohol" and (status == "haram" or uid == "ing.ethanol"))
            or (status == "haram" and (uid in ("ing.pork", "ing.lard") or uid.startswith("ing.pork_"))))


def preassessment_restrictions(db, material, *, ontology_index=None):
    """사전심사만 돼지·알코올로 제한한다. 별칭/부정문 처리는 기존 스크리너가 맡는다."""
    identities = {item.ingredient_uid: item for item in
                  material_ontology(db, material, ontology_index=ontology_index)}
    text = f"{material.name or ''}; {material.note or ''}"
    identities.update(screening.scan_text(text))
    restrictions = {uid: {"uid": uid, "category": item.category} for uid, item in identities.items()
                    if is_preassessment_restricted(uid, item.category, item.default_status)}
    # Reuse the merged decision and its masked HIGH1 matches, including aliases
    # resolved by token matching. A separate pre-assessment vocabulary would drift.
    candidates = {text}
    candidates.update(match.group() for key in screening._name_keys(text)
                      for match in screening._RE_HIGH1.finditer(key))
    for candidate in sorted(candidates):
        result = screening.screen_merged(candidate)
        uid = result.get("matched_uid") or ""
        if ((result.get("result") == "BLOCK" or result.get("status") == "haram")
                and (result.get("category") == "alcohol" or uid in ("ing.pork", "ing.lard")
                     or uid.startswith("ing.pork_"))) or uid == "ing.ethanol":
            restrictions[uid] = {"uid": uid, "category": result.get("category")}
    return list(restrictions.values())


def evidence_tier(db, material, *, certificates_by_material=None, ontology_index=None):
    return classify_row(material_row(db, material, certificates_by_material=certificates_by_material,
                                     ontology_index=ontology_index))[2]


def evidence_tiers(db, materials):
    """Batch list/detail responses, loading ontology and each case's links once."""
    materials = list(materials)
    if not materials:
        return {}
    index = ontology_index(db)
    certificates = {case_id: case_certificates(db, case_id) for case_id in {m.case_id for m in materials}}
    return {m.material_id: evidence_tier(db, m, certificates_by_material=certificates[m.case_id],
                                      ontology_index=index)
            for m in materials}


_ALIASES = {
    "Polyethylene": ("PE", "폴리에틸렌", "에텐 단일중합체", "Ethene homopolymer", "Ethene polymer"),
    "Titanium dioxide": ("TiO2", "이산화티타늄", "이산화티탄"),
    "Calcium carbonate": ("CaCO3", "Limestone", "탄산칼슘", "석회석"),
    "Ethylene bis stearamide (EBS)": ("EBS", "Ethylene bis stearamide", "Ethylene bisstearamide",
        "N,N'-Ethylenebisstearamide", "N,N′-Ethylenebis(stearamide)", "에틸렌비스스테아라마이드",
        "에틸렌 비스 스테아르아미드", "에틸렌 비스 스테아라마이드", "N,N'-에틸렌 다이스테아라마이드",
        "아크라왁스", "아크라왁스 C", "Acrawax", "Acrawax C"),
    "Butylene Glycol": ("1,3-BG", "1,3-Butylene Glycol", "1,3-Butanediol", "부틸렌글라이콜", "부틸렌글리콜"),
    "Polyethylene terephthalate (PET)": ("PET", "Polyethylene terephthalate", "Poly(ethylene terephthalate)",
        "폴리에틸렌테레프탈레이트", "폴리에틸렌 테레프탈레이트", "폴리에틸렌 테레프탈산"),
    "Ethanol": ("Ethyl alcohol", "에탄올", "에틸알코올", "에틸 알코올"),
    "Water": ("정제수", "Purified water", "Aqua", "물"),
    "Sodium chloride": ("소듐클로라이드", "염화나트륨"),
    "Zinc stearate": ("Zn-St", "스테아르산 아연", "스테아린산아연"),
    "Calcium stearate": ("칼슘 스테아레이트", "스테아르산 칼슘", "스테아린산칼슘", "칼슘 디스테어산", "Calcium distearate"),
    "Glycerin": ("Glycerol", "글리세린", "글리세롤"),
}


def _key(name):
    return intake._norm_key(unicodedata.normalize("NFKC", str(name or "")))


_IDENTITIES = {_key(alias): canonical for canonical, aliases in _ALIASES.items() for alias in (canonical, *aliases)}


def identity(name):
    canonical = _IDENTITIES.get(_key(name), str(name or "").strip())
    bilingual = re.fullmatch(r"(.+?)\s*\((.+)\)", str(name or "").strip(), re.S)
    if bilingual:
        left, right = (_IDENTITIES.get(_key(part)) for part in bilingual.groups())
        if left and left == right:
            canonical = left
    return _key(canonical), canonical


_SOURCE_CHECK = re.compile(r"collagen|콜라겐|gelatin|젤라틴|stear|스테아|glycer|글리세|\bebs\b|"
    r"acrawax|아크라왁스|zn[ -]?st|peptone|펩톤|배지|배양|유산균|lacto|ferment|발효|"
    r"ethanol|ethyl\s*alcohol|\balcohol\b|에탄올|알코올|주정|animal|동물|porcine|pork|돼지|"
    r"tallow|beef|bovine|turkey|duck|mutton|lamb|blood|혈액|hemoglobin|casein|카제인|enzyme|효소|"
    r"lard|돈지|라드|우지|swine|rennet|레넷|whey|유청|유당|cysteine|시스테인|"
    r"chondroitin|콘드로이틴|squalane|스쿠알란|lanolin|라놀린|keratin|케라틴|"
    r"carmine|카민|cochineal|코치닐|wine|와인|shellac|셸락|쉘락|erucamide|oleamide|에루카|올레아|"
    r"amide|아미드|아마이드|fatty\s*acid|지방산|oleate|올리에이트|palmitate|팔미테이트|polysorbate|폴리소르베이트|"
    r"sorbitan|소르비탄|beeswax|밀랍|chitosan|키토산|lecithin|레시틴|bone|"
    r"fragrance|flavou?r|향료|unknown|미상|혼합|mixture|blend", re.I)
# Certificate-required risks are narrower than source checks. In particular,
# glycerin/stearates and fermentation media need origin evidence, not a cert.
# Bound Latin names so ethanolamine/twine do not match ethanol/wine; cochineal
# cactus is a plant, unlike the cochineal insect.
# Bare alcohol must be a whole ingredient, not the suffix of a different
# chemical (Benzyl Alcohol, 세틸 알코올). Only ethanol aliases are critical.
_CERTIFICATE_CHECK = re.compile(
    r"(?:^|[;,/+])\s*[\[(]?\s*(?:\d+(?:\.\d+)?\s*%\s*)?(?:alcohol|알코올|알콜)"
    r"(?=\s*(?:$|[)\];,/+(])|\s+\d+(?:\.\d+)?\s*%)|"
    r"\b(?:ethyl\s+alcohol|alcohol\s+denat(?:ured)?|denatured\s+alcohol|sd\s+alcohol|grain\s+alcohol)\b|"
    + screening._KOREAN_ETHANOL.pattern + r"|(?<![\w-])ethanol\b|"
    r"\b(?:collagen|gelatine?|alcoholic|animal|porcine|pork|swine|"
    r"tallow|beef|bovine|blood|ha?emoglobin|casein(?:ates?)?|enzymes?|peptone|"
    r"lard|rennet|renin|whey|lactose|cysteine|chondroitin|squalane|keratin|"
    r"carmine|cochineal(?!\s+cactus)|wine|beer|khamr|shellac|bone|"
    r"pepsin|lipase|canine|dog|human|chicken|turkey|poultry|lamb|mutton|goat|duck|meat|suet|elastin|cystine|squalene)\b|"
    r"콜라겐|젤라틴|주정|주류|동물|돼지|혈액|헤모글로빈|"
    r"카제인|효소|펩톤|돈지|라드|우지|레넷|레닛|유청|유당|시스테인|콘드로이틴|"
    r"스쿠알란|케라틴|카민|코치닐(?!\s*선인장)|와인|맥주|셸락|쉘락|"
    r"골탄|골인산|펩신|리파아제|개\s*(?:고기|유래|지방)|인체\s*유래|"
    r"닭고기|계육|가금류|소고기|쇠고기|우육|우골|사골|돈육|돈골|돈피|양고기|염소고기|오리고기|"
    r"육류|식육|시스틴|엘라스틴|스쿠알렌", re.I)
_PLANT_PEPTONE = re.compile(
    r"(?<!\w)(?:soy|soya|soybean|대두|콩|vegetable|plant|식물성|wheat|밀|pea|완두)"
    r"[\s-]*(?:(?:derived|유래)[\s-]*)?(?:peptone\b|펩톤)", re.I)


def _safe_exempt(name):
    try:
        return bool(screening.exempt_matches(name)) and intake._material_screening_safe(screening.screen_merged(name))
    except Exception:
        return False


def _certificate_name_risk(name):
    key = screening._without_negated_risks(screening._norm_key(name))
    key = screening._NONRISK_HOMONYMS.sub(" ", key)
    key = screening._without_non_ethanol_alcohols(key)
    key = _PLANT_PEPTONE.sub(" ", key)
    return bool(_CERTIFICATE_CHECK.search(key)) and not _safe_exempt(name)


_SYNTHETIC = {_key(n) for n in (
    "Polyethylene", "Polyethylene terephthalate (PET)", "Polypropylene", "PP",
    "PVC", "PVDC", "Polyvinyl chloride", "Polyvinylidene chloride", "HDPE", "LDPE", "LLDPE",
    "1-Butene polymer with ethene", "폴리염화비닐", "폴리염화비닐리덴", "MEK", "Methyl ethyl ketone",
    "Ethyl acetate", "초산에틸", "Aluminium", "Aluminum", "Al foil", "알루미늄", "Lead chromate", "크롬산 연")}
_PACKAGING_LOW = re.compile(r"(?:polyethylene|polypropylene|polyester|polyolefine?|polyvinyl\s*chloride|"
    r"polyvinylidene\s*chloride|polyethylene\s*terephthalate(?:\s*\(PET\))?|ethylene\s*copolymer|"
    r"폴리에틸렌|폴리프로필렌|폴리에스터|폴리올레핀|LLDPE|HDPE|LDPE|PET|PVC|PVDC|PE|PP|"
    r"titanium\s*dioxide|이산화\s*티타(?:늄|니움)|이산화티탄|산화철|iron\s*oxide|calcium\s*carbonate|탄산칼슘|"
    r"lead\s*chromate|크롬산\s*연|(?:(?:kraft|lid)\s*)?paper|종이|alumini?um|알루미늄|AL|"
    r"MEK|methyl\s*ethyl\s*ketone|메틸\s*에틸\s*케톤|ethyl\s*acetate|초산\s*에틸)"
    r"(?:\s*\(\d+\)|\s+(?:grade\s+)?[A-Z]*\d+[A-Z0-9.-]*)?", re.I)
_PLANTS = re.compile(r"^(?:병풀|레몬|보검선인장|싸리나무껍질|도둑놈의지팡이뿌리|알로에|녹차|"
    r"알로에베라잎|은행나무잎|참당귀뿌리|코치닐선인장|티트리잎|페퍼민트잎|"
    r"centella\s+asiatica|citrus\s+limon|aloe(?:\s+barbadensis)?|camellia\s+sinensis)\s*"
    r"(?:추출물|(?:leaf\s*|fruit\s*|root\s*)?extract)$", re.I)

# Match the complete chemical name, never an arbitrary product containing a safe
# substring. Source/animal, extract and screening checks still take precedence.
_CHEMICAL = r"[\w\s,.'′’()\[\]{}:+/−–-]+"
_PACKAGING_CHEMICAL = re.compile(
    r"(?:" + _CHEMICAL + r"\b(?:co)?polymers?\s+(?:with|of)\s+" + _CHEMICAL +
    r"|(?:co)?polymers?\s+of\s+" + _CHEMICAL +
    r"|poly\([\w\s,.'′()\[\]:+−–-]+\)"
    r"|[가-힣\w\s,().-]+(?:공중합체|중합체)"
    r"|C\.?\s*I\.?\s*(?:Pigment\s+(?:Blue|Red|Yellow|Green|Black|White|Violet|Orange|Brown)|"
    r"색소\s*(?:청색|적색|황색|녹색|흑색|백색|자색))\s*\d+(?::\d+)?"
    r"|(?:azo|phthalocyanine|아조|프탈로시아닌)\s*(?:pigment|안료)(?:\s+\d+)?"
    r"|(?:copper\s+)?phthalocyanine"
    r"|(?:Benzenesulfonic\s+acid,|\d+-클로로-)" + _CHEMICAL +
    r"(?:diazenyl|일라조)" + _CHEMICAL + r"(?:calcium\s+salt\s*\(1:1\)|칼슘\s*솔트))", re.I)


def _packaging_low(name):
    canonical = identity(name)[1]
    return (_key(name) in _SYNTHETIC or _PACKAGING_LOW.fullmatch(canonical)
            or _PACKAGING_CHEMICAL.fullmatch(canonical))


def _classify_status(row):
    names = list(dict.fromkeys([row["name"], *row["original_names"]]))
    if row.get("blocked"):
        return "needs_confirmation", ["blocked"]
    if row.get('usage_review_required'):
        return 'needs_confirmation', ['source_check']
    if any(a.get("screen_result") not in ("PASS", "CLEARED") or not a.get("source_known")
           for a in row.get("registered_assessments", [])):
        return "needs_confirmation", ["animal" if row.get("animal_source") else "source_check"]
    canonical = row["name"]
    if (row.get("animal_source") or any(_certificate_name_risk(n)
            or (_SOURCE_CHECK.search(n) and not _safe_exempt(n)) or _PLANTS.fullmatch(n)
            or re.search(r"추출물|\bextract\b", n, re.I) or identity(n)[1] == "Butylene Glycol"
            for n in names)):
        return "needs_confirmation", ["animal" if row.get("animal_source") else "source_check"]
    try:
        screens = [screening.screen_merged(n) for n in names]
    except Exception:
        return "needs_confirmation", ["source_check"]
    if not all(intake._material_screening_valid(s) for s in screens):
        return "needs_confirmation", ["source_check"]
    if any(s.get("status") == "haram"
           or (s.get("status") == "mushbooh" and s.get("decision_by") != "unmatched_default")
           or s.get("result") == "BLOCK" or s.get("severity") in ("high", "medium")
           or s.get("v1_risk") in ("high", "medium") for s in screens):
        return "needs_confirmation", ["source_check"]
    if row.get("certificates"):
        # Receipt linkage is not a validity decision. The label deliberately says linked.
        return "certificate_linked", ["certificate_document_linked"]
    if row.get("kma1360_only") or any(s.get("kma1360_only") for s in screens):
        return "needs_confirmation", ["source_check"]
    if row.get("group") == "packaging" and all(_packaging_low(n) for n in names):
        return "low_risk", ["synthetic_or_mineral_packaging"]
    try:
        # One 301 identity covers untranslated aliases on the same row. Only a
        # plain unmatched result may accompany it; actual risk still wins.
        if (all(intake._material_screening_safe(s)
                or (s.get("decision_by") == "unmatched_default" and not s.get("matched_uid"))
                for s in screens)
                and any(s.get("decision_by") == "kepkaban301"
                        or any(m.get("source") == "Kepkaban 301/2026" for m in screening.exempt_matches(n))
                        for n, s in zip(names, screens))):
            return "low_risk", ["synthetic_or_plant" if _key(canonical) in _SYNTHETIC else "low_risk_identity"]
    except Exception:
        pass
    if row.get("group") == "packaging":
        return "needs_confirmation", ["source_check"]
    try:
        if names and all(intake._material_screening_safe(s) for s in screens):
            return "low_risk", ["synthetic_or_plant" if _key(canonical) in _SYNTHETIC else "low_risk_identity"]
    except Exception:
        pass
    return "needs_confirmation", ["source_check"]


def classify_row(row):
    """Keep receipt statuses/reasons; separately choose the evidence to request."""
    status, reasons = _classify_status(row)
    names = list(dict.fromkeys([row["name"], *row["original_names"]]))
    try:
        screens = [screening.screen_merged(name) for name in names]
    except Exception:
        screens = []
    if row.get("kma1360_only") or any(isinstance(s, dict) and s.get("kma1360_only") for s in screens):
        reasons.append("kma1360_only")
    assessments = [row, *row.get("registered_assessments", [])]
    certificate = (row.get("blocked") or row.get("animal_source")
        or bool(_CERTIFICATE_EVIDENCE.intersection(row.get("required_evidence") or []))
        or any(a.get("screen_status") == "haram" or a.get("screen_result") == "BLOCK" for a in assessments)
        or any(_certificate_name_risk(name) for name in [*names, row.get("note") or ""]))
    if not certificate:
        try:
            certificate = any(s.get("status") == "haram" or s.get("result") == "BLOCK" for s in screens)
            # Reuse the actual match, including compound names and translated
            # aliases. High severity alone does not require a halal certificate.
            identities = [screening._by_uid(s.get("matched_uid")) for s in screens]
            certificate = certificate or any(it and (
                _CERTIFICATE_EVIDENCE.intersection(it.required_evidence or [])
                or (it.category in {"animal_protein", "alcohol"} and it.severity == "high")) for it in identities)
            # Preserve existing exact risk-name aliases (e.g. E920 = cysteine).
            # This does not promote a fuzzy match solely for its canonical name.
            aliases = [screening._CACHE["by_alias"].get(screening._norm_key(name))
                       or screening._CACHE["by_e"].get(screening.extract_e_number(name)) for name in names]
            certificate = certificate or any(it and _certificate_name_risk(it.canonical_name) for it in aliases)
        except Exception:
            # Unavailable screening is an origin check, like an unmatched name.
            pass
    if status in ("low_risk", "certificate_linked"):
        if not certificate:
            return status, reasons, "none"
        # A safe alias or receipt link cannot bypass explicit certificate risks.
        status, reasons = "needs_confirmation", ["source_check"]
    return status, reasons, "certificate" if certificate else "source_documents"




def build_ontology_index(db):
    """Read identities and E numbers once for all materials in a case draft."""
    from .models import IngredientOntology

    index = {"by_uid": {}, "by_e_number": {}, "order": {}}
    for position, item in enumerate(db.query(IngredientOntology).all()):
        index["by_uid"][item.ingredient_uid] = item
        index["order"][item.ingredient_uid] = position
        for number in screening.extract_e_numbers(item.e_number or ""):
            index["by_e_number"].setdefault(number, []).append(item)
    return index



def _is_preassessment_alcohol(uid, category, status):
    return category == "alcohol" and (status == "haram" or uid == "ing.ethanol")



def is_pork(uid):
    return uid in ("ing.pork", "ing.lard") or str(uid or "").startswith("ing.pork_")



def split_processing_aid_alcohol(restrictions, processing_aid: bool, *, ontology_index=None):
    """Only verified alcohol identities may use the separately proven SDS exception."""
    restrictions = list(restrictions)
    if not processing_aid or any(is_pork(r.get("uid")) for r in restrictions):
        return restrictions, []
    blocking, review = [], []
    by_uid = (ontology_index or {}).get("by_uid", {})
    for restriction in restrictions:
        uid = restriction.get("uid") or ""
        item = by_uid.get(uid)
        alcohol = bool(uid and (uid == "ing.ethanol" or item and item.category == "alcohol"))
        target = review if alcohol else blocking
        target.append(restriction)
    return blocking, review

