"""Read-only material presentation for the pre-assessment edition.

No source candidates, registrations or certification decisions are mutated here.
Identity aliases are exact substance names, never broad ontology risk concepts.
"""
import re
import unicodedata
from functools import lru_cache
from types import SimpleNamespace

from . import intake, screening, preassess_context


GROUPS = ("product", "packaging", "processing_aid")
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


def source_group(doc, name=None):
    fields = doc.fields or {}
    from .preassess_sds import sections, material_uses
    body = doc.text_full or doc.text_excerpt or ""
    segments = fields.get('_sds_sections') or sections(body)
    base = _document_source_group(doc)
    if len(segments) == 1 and segments[0].get('personal_care'):
        return 'product', 'sds_section_1'
    explicit = _document_source_group(SimpleNamespace(filename=doc.filename,
        fields={k: v for k, v in fields.items() if k != '_source_groups'}, text_full='', text_excerpt=''))
    if len(segments) <= 1 and explicit[0] != 'product':
        return explicit
    if segments:
        uses = material_uses(name, segments) if name else segments
        if uses:
            groups = {s['group'] for s in uses}
            return (min(groups, key=GROUPS.index), 'sds_section_1' if len(groups) == 1 else 'sds_mixed_uses')
        if name:
            # An unlocated candidate in a bundle cannot inherit another SDS's purpose.
            return 'product', 'sds_usage_unlocated'
    return base


def _document_source_group(doc):
    fields = doc.fields or {}
    body = doc.text_full or doc.text_excerpt or ''
    if fields.get("_source_groups"):
        return min(fields["_source_groups"], key=GROUPS.index), "duplicate_uses"
    # Individual uploads may only retain the basename. Packaging/application
    # descriptions in parsed fields provide the same explicit usage evidence.
    context = " ".join(str(v or "") for v in (doc.filename, fields.get("folder"), fields.get("source_path"),
        fields.get("material_type"), fields.get("category"), fields.get("usage")))
    # Only labelled usage statements supplement missing archive paths. General
    # safety paragraphs mention cleaning/packaging even for product ingredients.
    # Titles/product labels and section 1 uses describe the material's purpose.
    # Pesticide residues anywhere else in a CoA are test results, not its use.
    named = " ".join(str(fields.get(k) or "") for k in ("title", "product_name"))
    head = [line for line in body.splitlines() if line.strip()][:20]
    title = head[0] if head else ""
    if not re.search(r"residue|시험항목|\bND\b|[:|]", title, re.I):
        named += " " + title
    # Facility chemicals are submitted as safety data sheets. Generic words such
    # as 세척/세정/소독 also name foods ("세척사과"), directions ("세척 후 가열")
    # and halal-relevant cosmetics ("피부 세정제"), so they count only for an
    # SDS that is not a test report, and only from its section-1 use.
    from . import measurement_context as _mc
    # Filename/fields/title name the document; body lines count only as headings
    # (not "근거자료: 자체 시험성적서" or "SDS No.: 123").
    labels = " ".join([context, named])
    sds = bool(_mc._SDS.search(labels) or any(_mc._heading(_mc._SDS, line) for line in head[:5]) or
               # GHS section 1 heading ("1. Identification", "1. 화학제품과 회사에 관한 정보").
               any(re.match(r"\s*(?:section\s*)?1\s*[.:)．-]?\s*(?:identification|product\s+and\s+company|"
                            r"화학\s*제품과|제품\s*및\s*회사)", line, re.I) for line in head))
    report = bool(_mc._REPORT.search(labels) or any(_mc._heading(_mc._REPORT, line) for line in head[:5]))
    use = ""
    if sds and not report:
        parts = re.split(r"(?m)^\s*(?:section\s*)?(?:[2-9]|1[0-6])\s*[.)．:-]\s*", body, maxsplit=1, flags=re.I)
        section_one = parts[0] if len(parts) > 1 else "\n".join(head)
        use = " ".join(re.findall(
            r"(?:recommended\s*use|identified\s*use|권고\s*용도|제품의\s*용도|용도)"
            r"\s*(?:\(\s*(?:recommended\s*use|권고\s*용도|용도)\s*\))?\s*[)）]?\s*[:：]\s*([^\n]+)",
            section_one, re.I))
    strong = (r"제조\s*관련\s*물질|살충|방역|시설관리|유한락스|퐁퐁|latex|구서제|insecticide|rodenticide|"
              r"pest[_ -]|pesticide(?![\s_-]+residue)|윤활|lubricant|machinery|facility chemical")
    # Names/filenames need the chemical noun ("CIP세척제", "시설소독제", "소독약품");
    # "세척사과" or "세척 후 가열" are foods and directions. An SDS section-1
    # use statement may state the purpose generically ("Recommended use: cleaning").
    weak_noun = (r"세정제|세척제|소독제|소독약|살균제|(?<!상)세제(?![품조])|detergent|disinfectant|saniti[sz]er|"
                 r"cleaner|cleaning\s+agent|cleaning\s+chemical")
    weak_use = weak_noun + r"|세정|세척|소독|살균|cleaning|disinfection|sanitation"
    # A test report's title may name the residues it tested ("잔류 살충제 시험성적서").
    residue = r"잔류\s*(?:살충제|농약|방역제)|pesticides?[\s_-]+residues?|residues?\s+of\s+pesticides?"
    strip = lambda value: re.sub(residue, " ", value, flags=re.I)
    context, named, use = strip(context), strip(named), strip(use)
    # Personal-care and cosmetic products (피부/구강 세정제, 손소독제, 샴푸 …) are
    # halal-assessed products even when submitted with an SDS.
    personal_care = re.search(r"피부|구강|외음부|여성|청결제|(?<!비)인체(?:용)?(?!\s*에\s*무해)|바디|얼굴|페이셜|헤어|두피|샴푸|클렌징|클렌저|폼\s*클렌|가글|치약|"
                              r"feminine|intimate|personal\s*care|"
                              r"손\s*(?:소독|세정)|hand\s*(?:saniti[sz]er|wash|soap)|\bskin\b|\boral\b|mouth\s*wash|"
                              r"facial|body\s*wash|\bhair\b|shampoo|cosmetic|화장품",
                              " ".join([context, named, use]), re.I)
    if (re.search(strong, " ".join([context, use] + ([] if report else [named])), re.I)
            # Filename/folder/explicit fields ("소독약품.pdf", "세정제/") are the
            # uploader's own label; body text counts only for an SDS.
            or (not report and not personal_care
                and (re.search(weak_noun, " ".join([context] + ([named] if sds else [])), re.I)
                     or (sds and re.search(weak_use, use, re.I))))):
        return "processing_aid", "manufacturing_document"
    context += " " + named
    if re.search(r"포장|packaging|lid\s*paper|al\s*foil|실린지|syringe|pvdc\s*film", context, re.I):
        return "packaging", "packaging_document"
    return "product", "material_document"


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
    if status == "certificate_linked":
        return status, reasons, "none"
    assessments = [row, *row.get("registered_assessments", [])]
    certificate = (row.get("blocked") or row.get("animal_source")
        or any(a.get("screen_status") == "haram" or a.get("screen_result") == "BLOCK" for a in assessments)
        or any(_certificate_name_risk(name) for name in names))
    if not certificate:
        try:
            certificate = any(s.get("status") == "haram" or s.get("result") == "BLOCK" for s in screens)
            # Reuse the actual match, including compound names and translated
            # aliases. High severity alone does not require a halal certificate.
            identities = [screening._by_uid(s.get("matched_uid")) for s in screens]
            certificate = certificate or any(it and (
                {"halal_cert", "halal_slaughter_cert", "halal_slaughter_certificate", "reformulation"}
                .intersection(it.required_evidence or [])
                or (it.category in {"animal_protein", "alcohol"} and it.severity == "high")) for it in identities)
            # Preserve existing exact risk-name aliases (e.g. E920 = cysteine).
            # This does not promote a fuzzy match solely for its canonical name.
            aliases = [screening._CACHE["by_alias"].get(screening._norm_key(name))
                       or screening._CACHE["by_e"].get(screening.extract_e_number(name)) for name in names]
            certificate = certificate or any(it and _certificate_name_risk(it.canonical_name) for it in aliases)
        except Exception:
            # Unavailable screening is an origin check, like an unmatched name.
            pass
    if status == "low_risk":
        if not certificate:
            return status, reasons, "none"
        # A 301 alias cannot bypass certificate requirements on another name.
        status, reasons = "needs_confirmation", ["source_check"]
    return status, reasons, "certificate" if certificate else "source_documents"


def certificate_products(doc):
    """Exact rows under certificate product headings; filenames are never proof."""
    text = doc.text_full or doc.text_excerpt or ""
    fields = doc.fields or {}
    names, in_products, description_table, next_product = [], False, False, False
    for line in text.splitlines():
        line = line.strip()
        if re.search(r"daftar\s*produk|nama\s*produk\s*/\s*product\s*name|^products?\s*[:：]|"
                     r"^product\s*name\s*[:：]|^제품명\s*[:：]|^DESCRIPTION\s*:", line, re.I):
            in_products = True
            description_table = bool(re.match(r"^DESCRIPTION\s*:", line, re.I))
            inline = re.split(r"[:：]", line, maxsplit=1)
            if len(inline) == 2 and inline[1].strip():
                names.append(inline[1].strip())
            continue
        if in_products and re.match(r"^(?:Hal\s+\d|Page\s+\d|Diterbitkan|Issued\s|KEPALA|REPUBLIK|"
                                    r"Nomor|Certificate\s*Number|Nama\s*Pelaku|Company|Factory|Alamat|"
                                    r"This\s+certificate|Terms|Conditions|Validity)", line, re.I):
            in_products = False
        if in_products and description_table:
            if re.fullmatch(r"\d{1,3}", line):
                next_product = True
            elif re.match(r"^\d{1,3}[.)]?\s+\D", line):
                names.append(re.sub(r"^\d+[.)]?\s+", "", line))
                next_product = False
            elif next_product and line and not re.fullmatch(r"\d+|CODE:", line, re.I):
                names.append(line)
                next_product = False
            continue
        if in_products and line and not re.fullmatch(r"\d+|no\.?|nama\s*produk.*|product\s*name", line, re.I):
            names.append(re.sub(r"^\d+[.)]?\s+", "", line))
    # Structured fields still need an exact name in the body (not a filename).
    for name in intake._product_candidate_names(fields) + intake._normalise_names(fields.get("scope")):
        if intake._material_in_source(name, text):
            names.append(name)
    return list(dict.fromkeys(names))


def certificate_facts(doc):
    fields, text = doc.fields or {}, doc.text_full or doc.text_excerpt or ""
    if doc.doc_type != "halal_certificate" or fields.get("_cert_not_valid") or fields.get("_counts_as_evidence") is False:
        return None
    if intake.certificate_invalid_marker(doc.filename, text):
        return None
    deterministic = intake._deterministic_fields("halal_certificate", text) or {}
    number = fields.get("cert_no") or fields.get("certificate_no") or deterministic.get("cert_no")
    if not number:
        # PDF labels and bilingual labels often occupy separate lines.
        match = re.search(r"(?:Certificate\s+Number|Nomor\s+Sertifikat)\s*\n(?:[^\n]*\n)?"
                          r"\s*(ID\d{6,}|[A-Z][A-Z0-9./-]*\d[A-Z0-9./-]*)", text, re.I)
        if match:
            number = match[1]
    issuer = fields.get("issuer") or deterministic.get("issuer")
    if re.search(r"BADAN\s+PENYELENGGARA\s+JAMINAN\s+PRODUK\s+HALAL", text, re.I):
        issuer = "BPJPH"
    if not number or not issuer:
        return None
    return {"document_id": doc.document_id, "filename": doc.filename, "number": number,
            "issuer": issuer, "expiry_date": fields.get("expiry_date") or deterministic.get("expiry_date"),
            "link_basis": "certificate_product_name", "validity": "not_verified"}


@lru_cache(maxsize=128)
def _document_scan(text, ontology_token, doc_type="", filename="", products=()):
    """Polling the receipt and draft must not rescan unchanged long MSDS bodies."""
    contextual, exclusions, declarations = preassess_context.prepare(text, doc_type, filename, products)
    scan = screening.screen_text(intake._material_scan_text(contextual))
    scan["context_exclusions"] = exclusions + scan.get("context_exclusions", [])
    scan["negated_hits"] = declarations + scan.get("negated_hits", [])
    hits = [h for h in scan["ontology_hits"] if h["status"] in ("haram", "mushbooh") or h["severity"] == "high"]
    return scan, {h["uid"]: screening.risk_evidence(contextual, h["uid"]) for h in hits}


def project(sources):
    """One normalized row per substance, with all names, uses and source records."""
    docs = sources["docs"]
    ontology_token = (id(screening._CACHE["by_alias"]), id(screening._CACHE["negated"]))
    by_doc = {d.document_id: d for d in docs}
    rows, suspects, findings, declarations, exclusions = {}, [], [], [], []
    resolved_findings = set()
    raw, seen_raw = [], set()
    # Only names on the same numbered row are bilingual aliases. A shared generic
    # name on another row must not connect two different substances transitively.
    sheet_rows, sheet_names, conflicting_rows = {}, {}, set()
    sheet_details, manufacturers = {}, {}
    product_names = {_key(n) for d in docs for f in (d.fields or {}).get("_sheet_forms", [])
                     for row in f.get("products", []) for n in row["names"]}
    product_names.update(_key(n) for n in sources["aggregate"].get("products", []))
    for doc in docs:
        for form in (doc.fields or {}).get("_sheet_forms", []):
            for material in form.get("materials", []):
                names = [n for n in material["names"] if not intake._blank_material_name(n)]
                if not names:
                    continue
                canonical = next((_IDENTITIES[_key(n)] for n in names if _key(n) in _IDENTITIES), names[0])
                location = (doc.document_id, form["sheet"], material["row"])
                sheet_rows[location] = identity(canonical)
                details = {k: material[k] for k in ("material_type", "manufacturer", "supplier") if material.get(k)}
                sheet_details[location] = details
                maker = tuple(_key(details.get(k)) for k in ("manufacturer", "supplier"))
                if any(maker):
                    for name in [canonical, *names]:
                        manufacturers.setdefault(identity(name)[0], set()).add(maker)
                known = {it.ingredient_uid for n in names
                         if (it := screening._CACHE['by_alias'].get(screening._norm_key(n)))}
                risky = any(_SOURCE_CHECK.search(n) or ((s := screening.screen_merged(n)).get("status") in ("haram", "mushbooh")
                                                      and s.get("decision_by") != "unmatched_default")
                            for n in names)
                if len(known) > 1 or (len({identity(n)[0] for n in names}) > 1 and risky):
                    conflicting_rows.add(location)
                for name in names:
                    sheet_names.setdefault((doc.document_id, _key(name)), set()).add(location)

    def remember(item):
        value = item.get("value", item.get("name"))
        key = (item.get("document_id"), value, item.get("material_id"),
               item.get("reason") == "source_risk", item.get("sheet"), item.get("row"))
        if key not in seen_raw:
            seen_raw.add(key)
            raw.append({**item, "value": value})

    for item in sources["pending"]:
        remember(item)
    for doc in docs:
        fields = doc.fields or {}
        for name in intake._normalise_names(fields.get("material_names")):
            remember({"value": name, "document_id": doc.document_id})
        for item in fields.get("_material_pending") or []:
            remember({**(item if isinstance(item, dict) else {"value": item}), "document_id": doc.document_id})
        for item in fields.get("_scope_pending") or []:
            if item.get("kind") == "material_names":
                remember({**item, "document_id": doc.document_id})
        for form in fields.get("_sheet_forms") or []:
            for material in form.get("materials", []):
                for name in material["names"]:
                    remember({"value": name, "document_id": doc.document_id, "sheet": form["sheet"],
                              "row": material["row"]})
        text = doc.text_full or doc.text_excerpt or ""
        can_scan = bool(text and screening._CACHE["by_alias"])
        scan, evidence = (_document_scan(text, ontology_token, doc.doc_type, doc.filename,
            tuple(certificate_products(doc)) if doc.doc_type == "halal_certificate" else ()) if can_scan
            else (fields.get("_tail_screening", {}), {}))
        # Native text beyond the OCR/LLM prefix was scanned during PDF parsing.
        # Resolve only UIDs covered by that evidence; unknown legacy hits survive.
        pdf_context = fields.get('_preassess_pdf_context') or {}
        covered = set(pdf_context.get('covered_uids', [])) if pdf_context.get('coverage') == 'available_pdf_text' else set()
        if covered:
            scan = {**scan,
                    'context_exclusions': [*scan.get('context_exclusions', []), *pdf_context.get('context_exclusions', [])],
                    'negated_hits': [*scan.get('negated_hits', []), *pdf_context.get('negated_hits', [])]}
            evidence = {**evidence, **pdf_context.get('evidence', {})}
        context_exclusions = list(scan.get("context_exclusions", []))
        context_exclusions.extend(item for item in (fields.get("_tail_screening") or {}).get("context_exclusions", [])
                                  if item not in context_exclusions)
        exclusions.extend({**item, "document_id": doc.document_id, "filename": doc.filename}
                          for item in context_exclusions)
        excluded_uids = {item['uid'] for item in context_exclusions}
        old_hits = (fields.get("_tail_screening") or {}).get("risk_hits",
                    (fields.get("_tail_screening") or {}).get("haram_hits", []))
        current_hits = scan.get("risk_hits", scan.get("haram_hits", []) if not can_scan else
                                [h for h in scan.get("ontology_hits", [])
                                 if h["status"] in ("haram", "mushbooh") or h["severity"] == "high"])
        if covered:
            current_hits = [h for h in current_hits if h['uid'] not in covered] + pdf_context.get('risk_hits', [])
        current = {h["uid"] for h in current_hits}
        negated = {item.ingredient_uid for declaration in scan.get("negated_hits", [])
                   for alias, item in screening._CACHE["by_alias"].items()
                   if screening._contains_alias(screening._norm_key(declaration["declaration"]), alias, item)}
        negated.update(item['uid'] for item in scan.get('negated_hits', []) if item.get('uid'))
        for hit in [*current_hits, *[h for h in old_hits if h["uid"] not in current]]:
            missing_context = (not can_scan or fields.get("_truncated") or fields.get("_truncations")) and hit['uid'] not in covered
            resolved = not missing_context and hit["uid"] in negated and hit["uid"] not in current
            if resolved:
                resolved_findings.add((doc.document_id, hit['name']))
            if resolved and any(item.get("uid") == hit["uid"] and item.get("reason") == "negative_test_result"
                                for item in scan.get("negated_hits", [])):
                declarations.extend({**item, 'name': hit['name'], 'disposition': 'negative_confirmed',
                    'needs_confirmation': False, 'original_hit': dict(hit),
                    'document_id': doc.document_id, 'filename': doc.filename}
                    for item in scan['negated_hits'] if item.get('uid') == hit['uid'] and item.get('reason') == 'negative_test_result')
                continue
            if not missing_context and hit["uid"] in excluded_uids and hit["uid"] not in current:
                continue  # Full source sentence is retained in context_exclusions.
            disposition = ("negative_declaration" if resolved else
                           "evidence_unavailable" if missing_context and (not can_scan or hit["uid"] not in current) else
                           "not_reproduced" if hit["uid"] not in current else "risk_keyword")
            findings.append({**hit, "document_id": doc.document_id, "filename": doc.filename,
                "evidence": evidence.get(hit["uid"]) or screening.risk_evidence(text, hit["uid"]), "disposition": disposition,
                "needs_confirmation": not resolved and (hit.get("status") in ("haram", "mushbooh")
                                                        or hit.get("severity") == "high")})
        declarations.extend({**item, "document_id": doc.document_id, "filename": doc.filename}
                            for item in scan.get("negated_hits", []) if not any(
                                d.get('document_id') == doc.document_id and d.get('uid') == item.get('uid')
                                and d.get('evidence') == item.get('evidence') for d in declarations))

    for material in sorted(sources["materials"], key=lambda m: (m.name, m.material_id)):
        remember({"value": material.name, "material_id": material.material_id,
                  "screen_result": material.screen_result, "screen_status": material.screen_status,
                  "evidence_provided": bool(material.evidence_provided), "source_known": material.source_known,
                  "animal_source": material.source == "animal"})

    for item in raw:
        name = item["value"]
        doc = by_doc.get(item.get("document_id"))
        # A tail risk is an ontology concept, not an extracted composition row.
        if item.get("reason") == "source_risk":
            if (item.get('document_id'), name) in resolved_findings:
                continue
            if not any(f.get("name") == name and f["document_id"] == item.get("document_id") for f in findings + exclusions):
                unavailable = not doc or not (doc.text_full or doc.text_excerpt) or (doc.fields or {}).get("_truncated")
                findings.append({"name": name, "document_id": item.get("document_id"),
                    "filename": doc.filename if doc else item.get("filename"), "evidence": [],
                    "disposition": "evidence_unavailable" if unavailable else "not_reproduced",
                    "needs_confirmation": True})
            continue
        if intake._blank_material_name(name):
            continue
        location = (item.get("document_id"), item.get("sheet"), item.get("row"))
        if location not in sheet_rows:
            locations = sheet_names.get((item.get("document_id"), _key(name)), set())
            if locations:
                # Flat field/pending copies have no row identity; numbered rows below
                # already preserve each occurrence and its exact bilingual pair.
                continue
        flags = intake._material_suspicion(name)
        own_product = _key(name) in product_names
        stale_role_flag = (location in sheet_rows and doc and doc.doc_type in intake._MATERIAL_SRC and
                           item.get("suspect") in ("product_material_conflict", "non_material_document"))
        if item.get("suspect") and not stale_role_flag:
            flags = {**flags, "suspect": item["suspect"], "suspect_reason": item.get("suspect_reason")
                     or flags.get("suspect_reason") or intake._MATERIAL_SUSPECT_REASONS.get(item["suspect"], "원문 확인 필요")}
        if doc and doc.doc_type not in intake._MATERIAL_SRC:
            flags = {"suspect": "non_material_document", "suspect_reason": "원재료 목록이 아닌 문서에서 추출됨"}
        if flags:
            suspect = {**item, **flags, "filename": doc.filename if doc else None,
                       "status": "needs_confirmation", "label": "확인 필요"}
            if suspect not in suspects:
                suspects.append(suspect)
            continue
        key, canonical = sheet_rows.get(location, identity(name))
        # Exact normalized identities merge across documents/sheets. Conflicting
        # bilingual pairs cannot create a transitive alias bridge (Water ↔ Lard).
        if location in conflicting_rows:
            key, canonical = identity(name)
        details = sheet_details.get(location, {})
        maker = tuple(_key(details.get(k) or item.get(k) or ((doc.fields or {}).get(k) if doc else None))
                      for k in ("manufacturer", "supplier"))
        if not any(maker) and len(manufacturers.get(key, set())) == 1:
            maker = next(iter(manufacturers[key]))
        storage_key = (key, maker)
        row = rows.setdefault(storage_key, {"normalized_name": key, "name": canonical, "value": canonical,
            "document_id": item.get("document_id"),
            "original_names": [], "sources": [], "groups": [], "material_ids": [], "risk_reasons": [],
            "registered_assessments": [],
            "certificate_numbers": [], "certificates": [], "registered": False, "needs_confirmation": True})
        row["manufacturer_key"], row["supplier_key"] = maker
        for field in ("manufacturer", "supplier"):
            if details.get(field):
                row[field] = details[field]
        if own_product:
            row["own_product"] = True
            row["risk_reasons"].append("product_material_conflict")
        if location in conflicting_rows:
            row["risk_reasons"].append("source_check")
        if name not in row["original_names"]:
            row["original_names"].append(name)
        if doc:
            group, basis = source_group(doc, name)
            if basis == 'sds_usage_unlocated':
                row['usage_review_required'] = True
            from .preassess_sds import sections, material_uses
            segments = (doc.fields or {}).get('_sds_sections') or sections(doc.text_full or doc.text_excerpt or '')
            sds_uses = material_uses(name, segments)
            for use in ([s['group'] for s in sds_uses] if len(segments) > 1 and sds_uses else
                        [group] if sds_uses else (doc.fields or {}).get("_source_groups", [group])):
                if use not in row["groups"]:
                    row["groups"].append(use)
            source = {"document_id": doc.document_id, "filename": doc.filename, "group": group,
                      "group_reason": basis, "original_name": name,
                      **sheet_details.get(location, {}),
                      **{k: item[k] for k in ("sheet", "row") if k in item}}
            if sds_uses:
                source['usage_evidence'] = [{k: s[k] for k in ('section', 'line', 'purpose', 'group')} for s in sds_uses]
            if source not in row["sources"]:
                row["sources"].append(source)
        elif not item.get("material_id"):
            # Keep unresolved provenance: another SDS must not hide this source.
            source = {"document_id": item.get("document_id"), "filename": item.get("filename"),
                      "original_name": name, "group": "product", "group_reason": "source_unavailable"}
            if source not in row["sources"]:
                row["sources"].append(source)
        if item.get("material_id"):
            row["material_ids"].append(item["material_id"])
            row.update(registered=True, material_id=row["material_ids"][0])
            row["registered_assessments"].append({k: item.get(k) for k in
                ("material_id", "value", "screen_result", "screen_status", "evidence_provided", "source_known")})
            rank = {"PASS": 0, "CLEARED": 0, "BLOCK": 3}
            if "screen_result" not in row or rank.get(item.get("screen_result"), 2) > rank.get(row["screen_result"], 2):
                row.update(screen_result=item.get("screen_result"), screen_status=item.get("screen_status"))
            row["evidence_provided"] = row.get("evidence_provided", True) and item.get("evidence_provided", False)
            row["blocked"] = row.get("blocked", False) or item.get("screen_result") == "BLOCK"
            row["animal_source"] = row.get("animal_source", False) or item.get("animal_source", False)
            if not item.get("source_known"):
                row["risk_reasons"].append("source_unknown")
        # Name-only certificate mentions cannot establish a supplier-specific link.
        numbers = sources["certificate_numbers"].get(intake._norm_key(name), []) if not any(maker) else []
        for number in numbers:
            if number not in row["certificate_numbers"]:
                row["certificate_numbers"].append(number)

    certs = [(doc, certificate_facts(doc), certificate_products(doc)) for doc in docs if doc.doc_type == "halal_certificate"]
    for row in rows.values():
        if not row["groups"]:
            row["groups"] = ["product"]
        row["groups"].sort(key=GROUPS.index)
        row["group"] = row["groups"][0]
        for doc, facts, products in certs:
            if not facts:
                continue
            explicit = any(doc.material_id == mid or (doc.document_id, mid) in sources["certificate_links"]
                           for mid in row["material_ids"])
            row_names = {identity(n)[0] for n in row["original_names"]}
            matches = [name for name in products if identity(name)[0] in row_names]
            maker_keys = {row.get("manufacturer_key"), row.get("supplier_key")} - {None, ""}
            if maker_keys:
                fields = doc.fields or {}
                cert_makers = {_key(fields.get(k)) for k in ("manufacturer", "supplier", "company_name") if fields.get(k)}
                cert_makers.update(_key(v) for v in re.findall(
                    r"(?:manufacturer|supplier|company(?:\s*name)?|제조사|공급사|업체명)\s*[:：]\s*([^\n|]+)",
                    doc.text_full or doc.text_excerpt or "", re.I))
                if (cert_makers and not maker_keys & cert_makers) or (not cert_makers and not explicit):
                    continue
            if matches or explicit:
                row["certificates"].append({**facts, "matched_names": matches,
                                            "link_basis": "explicit_link" if explicit else facts["link_basis"]})
                if facts["number"] not in row["certificate_numbers"]:
                    row["certificate_numbers"].append(facts["number"])
        status, reasons, row["evidence_tier"] = classify_row(row)
        if "kma1360_only" in reasons:
            row["kma1360_only"] = True
        row["status"], row["needs_confirmation"] = status, status == "needs_confirmation"
        row["certificate_review_required"] = bool(row["certificates"])
        row["certificate_linked"] = bool(row["certificates"] or row["certificate_numbers"])
        row["label"] = {"low_risk": "저위험(인증 불요 후보)", "certificate_linked": "인증서 연결(유효성 검토 대상)",
                        "needs_confirmation": "확인 필요"}[status]
        if row["certificate_numbers"]:
            reasons.append("cert_number_present")
        elif row["needs_confirmation"]:
            reasons.append("no_halal_cert")
        row["risk_reasons"] = list(dict.fromkeys(row["risk_reasons"] + reasons))
    ordered = sorted(rows.values(), key=lambda r: (GROUPS.index(r["group"]), r["normalized_name"]))
    # Legacy saved hits may carry the original copy's document_id. After hash
    # projection they are one finding, with every distinct evidence sentence.
    unique_findings = {}
    for finding in findings:
        key = (finding.get("document_id"), finding.get("uid") or finding["name"])
        if key not in unique_findings:
            unique_findings[key] = finding
            continue
        previous = unique_findings[key]
        previous["needs_confirmation"] |= finding.get("needs_confirmation", False)
        for evidence in finding.get("evidence") or []:
            if evidence not in previous.setdefault("evidence", []):
                previous["evidence"].append(evidence)
    findings = list(unique_findings.values())
    exclusions = [item for i, item in enumerate(exclusions) if item not in exclusions[:i]]
    unique_declarations = {}
    for item in declarations:
        key = (item.get('document_id'), item.get('uid'), item.get('declaration'), item.get('evidence'))
        previous = unique_declarations.get(key)
        if previous and previous.get('original_hit') and item.get('original_hit'):
            item = {**item, 'original_hit': {**previous['original_hit'], **item['original_hit']}}
        unique_declarations[key] = item
    declarations = list(unique_declarations.values())
    return {"rows": ordered, "groups": [{"key": group, "count": sum(r["group"] == group for r in ordered),
            "rows": [r for r in ordered if r["group"] == group]} for group in GROUPS],
            "suspects": suspects, "risk_keywords": findings, "negative_declarations": declarations,
            "context_exclusions": exclusions}
