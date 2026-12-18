"""Section-scoped SDS purpose evidence; never infer use from toxicology."""
import re
import unicodedata
from functools import lru_cache

from . import measurement_context as mc

_ONE = re.compile(r"^\s*(?:section\s*)?1\s*[.:)．-]?\s*(?:identification|product\s+and\s+company|"
                  r"화학\s*제품과|제품\s*및\s*회사)", re.I)
_LABEL = re.compile(r"^\s*(?:[가-힣a-z][.)]\s*|[-○•]\s*)?(?:제품명|product\s*name|"
                    r"(?:제품의\s*)?(?:권고\s*)?용도|recommended\s*use|identified\s*use)"
                    r"\s*(?:\([^\n)]*\))?\s*[:：]?\s*(.*)$", re.I)
_END_USE = re.compile(r"사용상\s*주의|일반적\s*주의|제품의\s*사용상의\s*제한|^사용상의\s*제한|"
                      r"공급자|제조자|회사명|긴급\s*(?:전화|연락)|supplier|manufacturer|"
                      r"restrictions?\s+(?:on\s+)?use|uses?\s+advised\s+against", re.I)
_PERSONAL = re.compile(r"피부|구강|외음부|여성|청결제|(?<!비)인체|바디|얼굴|헤어|두피|샴푸|클렌|가글|치약|"
                       r"손\s*(?:소독|세정)|hand\s*(?:saniti[sz]er|wash|soap)|\bskin\b|\boral\b|"
                       r"feminine|intimate|personal\s*care|facial|body\s*wash|shampoo|cosmetic|화장품", re.I)
_FACILITY = re.compile(r"살충|방역|구서|살서|살생물제|개미의\s*구제|해충\s*(?:포획|유인)|쥐\s*및\s*해충|insecticide|rodenticide|"
                       r"pesticide(?![\s_-]+residue)|소독제|살균제|소독약|세정제|세척제|"
                       r"시설|기계|기구|detergent|disinfectant|saniti[sz]er|cleaning|disinfection|"
                       r"세척|세정|소독|살균", re.I)
_RESIDUE = re.compile(r"잔류\s*(?:살충제|농약|방역제)|pesticides?[\s_-]+residues?|"
                     r"residues?\s+of\s+pesticides?", re.I)


@lru_cache(maxsize=64)
def sections(text):
    """Read every GHS section 1 and retain its own composition, including bundles.

    Layout-sorted PDF text is used by the caller when labels and values occupy
    separate columns. No whole-file facility classification leaks into a sibling SDS.
    """
    result, item, section, collecting = [], None, None, False
    for number, line in enumerate(text.splitlines(), 1):
        stripped = line.strip()
        if _ONE.match(line):
            item = {"section": len(result) + 1, "line": number, "purpose": [], "composition": []}
            result.append(item)
            section, collecting = 1, False
            continue
        if (mc._heading(mc._REPORT, line) or re.fullmatch(r"사\s*업\s*자\s*등\s*록\s*증.*", stripped)):
            item, section, collecting = None, None, False
        if item is None:
            continue
        if heading := mc._SECTION.match(line):
            section, collecting = int(heading[1]), False
        if section == 1:
            label = _LABEL.match(line)
            if _END_USE.search(re.sub(r'^[-○•]\s*', '', stripped)) and not (label and '용도와' in line):
                collecting = False
            elif label:
                collecting = True
                item['purpose'].append(stripped)
            elif collecting and stripped:
                item['purpose'].append(stripped)
        elif section == 3:
            item['composition'].append(line)
    for item in result:
        item['purpose'] = '\n'.join(item['purpose'])
        item['composition'] = '\n'.join(item['composition'])
        purpose = _RESIDUE.sub(' ', item['purpose'])
        item['personal_care'] = bool(_PERSONAL.search(purpose))
        item['group'] = ('processing_aid' if purpose and _FACILITY.search(purpose)
                         and not item['personal_care'] else 'product')
    return result


def material_uses(name, sections):
    from . import intake
    def composition(section):
        # A narrow CAS/concentration-only column may interrupt a wrapped IUPAC
        # name in sorted PDF text. Preserve the original and join only hyphenated
        # continuations after removing those numeric-only rows for matching.
        text = re.sub(r'(?m)^\s*\d{2,7}-\d{2}-\d\s+[0-9.]+\s*$', '', section['composition'])
        return re.sub(r'-\s*\n\s*(?=\w)', '-', text)
    return [section for section in sections if intake._material_in_source(name, composition(section))]


# This exception is deliberately narrower than the presentation classifier above.
# Human/product-ingredient uses and incomplete provenance retain the block.
# Broad product-use terms only veto the alcohol exception; shared source
# grouping keeps its existing personal-care vocabulary above.
_PRODUCT_USE = re.compile(
    r"(?P<personal>피부|구강|외음부|여성|청결제|(?<!비)인체|"
    r"바디|얼굴|페이셜|헤어|두피|샴푸|클렌|폼\s*클렌|가글|치약|화장|(?<![가-힣])손|"
    r"hand\s*(?:saniti[sz]er|wash|soap|rub)|\bskin\b|\boral\b|mouth\s*wash|"
    r"feminine|intimate|personal\s*(?:care|hygiene)|facial|\bbody(?:\s*wash)?\b|\bhair\b|shampoo|cosmetic|개인\s*위생)|"
    r"식용|음료|향료|향수|용제|용매|원료|의약|제약|"
    r"식품(?:에\s*|\s+)(?:직접\s*)?(?:사용|첨가(?!\s*물)|투입|배합|혼합)|"
    r"식품\s*첨가물로\s*직접\s*(?:사용|첨가|투입)|"
    r"\b(?:beverages?|ingredients?|raw|solvents?|hands?|rub|pharmaceuticals?|"
    r"medicinal|medicines?|drugs?|excipients?|carriers?)\b|"
    r"\b(?:use[ds]?|add(?:ed|ition)?)\s+(?:directly\s+)?(?:to|in)\s+food\b|"
    r"flavou?r|fragranc", re.I)


def has_product_use(text, *, personal_only=False):
    normalized = re.sub(r"[-‐‑‒–—_]+", " ", unicodedata.normalize("NFKC", text))
    return any(not personal_only or match["personal"] is not None
               for match in _PRODUCT_USE.finditer(normalized))


_CLEANING_USE = re.compile(r"세척|세정|소독|살균|멸균|"
                           r"\b(?:cleaning|cleaners?|detergents?|disinfectants?|disinfection|"
                           r"saniti[sz]ers?|saniti[sz]ation|sanitation|sterili[sz]ation)\b", re.I)
_FACILITY_SCOPE = re.compile(r"시설|설비|장비|기계|기구|용기|배수관|물체|도구|라인|공장|작업장|바닥|표면|"
                            r"\b(?:CIP|equipment|facility|facilities|surfaces?|floors?|plants?|"
                            r"lines?|machinery|utensils?|containers?|drains?|objects?|tools?)\b", re.I)
_USE_PREFIX = r"^\s*(?:[가-힣a-z][.)]\s*|[-○•]\s*)?"
_PRODUCT_NAME = re.compile(_USE_PREFIX + r"(?:제품\s*명|product\s*(?:name|identifier))", re.I)
_USE_LINE = re.compile(_USE_PREFIX + r"(?:(?:제품의\s*)?(?:권고\s*|추가\s*)?"
                       r"(?:용도|(?:사용\s*)?목적|사용처)|"
                       r"(?:(?:recommended|identified|additional)\s+)?"
                       r"(?:uses?|usages?|applications?|purposes?)\b)\s*[:：]?\s*", re.I)
_EXCEPTION_END_USE = re.compile(_END_USE.pattern + r"|용도\s*외\s*사용\s*금지", re.I)
_EXCEPTION_SECTION = re.compile(r"^\s*(?:(?:section|bagian)\s*)?(\d{1,2})"
                                r"(?:\s*[.:)．-]\s*(?!\d)|\s+)(\S.*?)\s*$", re.I)
_HEADING_PADDING = re.compile(r"^[\s\x00-\x1f\x7f-\x9f]+|[\s\x00-\x1f\x7f-\x9f]+$")
_SECTION_TITLES = tuple(re.compile(r"(?:" + title + r")", re.I) for title in (
    r"(?:product\s+)?identification(?:\s+of\s+the\s+substance/mixture\s+and\s+of\s+the\s+company/undertaking)?|"
    r"product\s+and\s+company\s+identification|(?:화학\s*제품과|제품\s*및)\s*회사(?:에\s*관한)?\s*정보|"
    r"identifikasi(?:\s+(?:produk|bahan|senyawa)(?:\s*\(tunggal\s+atau\s+campuran\))?)?(?:\s+dan\s+perusahaan)?",
    r"hazards?(?:\s+identification)?|유해성\s*[·ㆍ/,]?\s*위험성|identifikasi\s+bahaya",
    r"composition(?:\s*/\s*information\s+on\s+ingredients)?|조성|구성\s*성분(?:의\s*명칭\s*및\s*함유량)?|"
    r"komposisi(?:\s*/\s*informasi\s+(?:tentang\s+)?bahan(?:\s+penyusun)?)?",
    r"first[- ]?aid(?:\s+measures)?|응급\s*조치(?:\s*요령)?|tindakan\s+pertolongan\s+pertama(?:\s+pada\s+kecelakaan)?",
    r"fire[- ]?fighting(?:\s+measures)?|폭발\s*[·ㆍ/,]?\s*화재(?:\s*시\s*대처\s*방법)?|화재\s*시\s*대처\s*방법|tindakan\s+pemadaman\s+kebakaran",
    r"accidental\s+release(?:\s+measures)?|누출(?:\s*사고)?(?:\s*시\s*대처\s*방법)?|tindakan\s+penanggulangan\s+jika\s+terjadi\s+kebocoran",
    r"handling\s+and\s+storage|취급\s*(?:및|과|[·ㆍ/])\s*저장(?:\s*방법)?|penanganan\s+dan\s+penyimpanan",
    r"exposure\s+controls(?:\s*/\s*personal\s+protection)?|노출\s*방지(?:\s*및\s*개인\s*보호구)?|노출\s*기준|"
    r"(?:kontrol|pengendalian)\s+paparan(?:\s*/\s*perlindungan\s+diri)?",
    r"physical\s+and\s+chemical(?:\s+properties)?|물리\s*화학적(?:\s*특성)?|sifat\s+fisika\s+dan\s+kimia",
    r"stability(?:\s+and\s+reactivity)?|안정성\s*(?:및|[·ㆍ/])\s*반응성|stabilitas\s+dan\s+reaktivitas",
    r"toxicological(?:\s+information)?|독성(?:\s*에\s*관한\s*정보)?|informasi\s+toksikologi",
    r"ecological(?:\s+information)?|환경(?:\s*에\s*미치는\s*영향)?|생태\s*정보|informasi\s+ekologi",
    r"disposal(?:\s+considerations)?|폐기(?:\s*시\s*주의\s*사항)?|pembuangan\s+limbah|pertimbangan\s+pembuangan",
    r"transport(?:\s+information)?|운송(?:\s*에\s*필요한\s*정보)?|informasi\s+(?:pengangkutan|transportasi)",
    r"regulatory(?:\s+information)?|법적\s*규제(?:\s*현황)?|법규\s*정보|informasi\s+peraturan",
    r"other(?:\s+information)?|그\s*밖의\s*참고\s*사항|informasi\s+lain(?:nya)?",
))
_OTHER_DOCUMENT = re.compile(r"^(?:\d+\s*[.)．-]\s*)?(?:"
                             r"(?:제품|원료)\s*(?:배합표|배합비|(?:전\s*)?성분표|규격서)|"
                             r"전\s*성분표|배합비|다른\s*문서|사\s*업\s*자\s*등\s*록\s*증|"
                             r"(?:(?:product\s+)?(?:formulation|formula|specification)(?:\s+sheet)?|"
                             r"product\s+(?:ingredients?|composition)|bill\s+of\s+materials|"
                             r"ingredients?\s+(?:list|statement)|other\s+document)\b)", re.I)
_DOCUMENT_REFERENCE = re.compile(r"[:：]?\s*(?:참조|참고|보유|별도\s*(?:제출|첨부)|첨부|동봉|"
                                 r"available\s+on\s+request|attached|enclosed)\s*\.?", re.I)


def _matches_section_title(number, title):
    if not 1 <= number <= 16:
        return False
    standard = _SECTION_TITLES[number - 1]
    # PDF extraction may leave a short marker or punctuation after a title.
    if standard.fullmatch(title) or standard.fullmatch(re.sub(r"\s+[A-Za-z0-9]{1,2}$", "", title)):
        return True
    while title and (title[-1].isspace() or unicodedata.category(title[-1]).startswith("P")):
        title = title[:-1]
        if standard.fullmatch(title):
            return True
    return False


def _facility_only_use(section_one):
    # Every section-1 line is purpose evidence against the exception, including
    # product names, unrecognised labels and text after supplier details.
    if has_product_use(section_one):
        return False
    uses, collecting = [], False
    for line in section_one.splitlines():
        # Product names cannot establish a use. Keep wrapped uses and resume
        # at every explicit use label, even after supplier/contact details.
        if _PRODUCT_NAME.match(line):
            collecting = False
        elif _EXCEPTION_END_USE.search(line):
            collecting = False
        elif match := _USE_LINE.match(line):
            uses.append(line[match.end():])
            collecting = True
        elif collecting and line.strip():
            uses[-1] += "\n" + line.strip()
    # 겸용 SDS 일부가 차단 대신 확인필요(담당자 높은 우선순위)로 갈 수 있음 — 사용자 수용 2026-12-18
    return any(_FACILITY_SCOPE.search(use) and _CLEANING_USE.search(use) for use in uses)


@lru_cache(maxsize=64)
def _exception_compositions(text):
    """Require all sixteen standard headings; cover only sections 2–15."""
    result, headings, offset, invalid = [], [], 0, False
    for line in text.splitlines(keepends=True):
        start, offset = offset, offset + len(line)
        # Normalize only the heading candidate; evidence uses original offsets.
        heading = _EXCEPTION_SECTION.match(_HEADING_PADDING.sub("", line))
        if heading:
            number, title = int(heading[1]), heading[2]
            if len(headings) == 1 and number == 1 and _USE_LINE.match(title):
                continue  # "1) 용도:" is a section-1 field, not another SDS.
            # The accepted practical MSDS puts an exposure-limit qualifier on
            # its section-8 heading line. Keep that inline body text covered.
            if number == 8:
                title = re.sub(r"\s*\([^()]*\)\s*$", "", title)
            valid = _matches_section_title(number, title.strip())
            if invalid or not valid or (number == 1 and headings):
                headings, invalid = [], True
            elif number == 1:
                headings = [(start, offset)]
            elif headings and number == len(headings) + 1:
                headings.append((start, offset))
                if number == 16:
                    result.append({
                        "composition": text[headings[2][1]:headings[3][0]],
                        "facility_only": _facility_only_use(text[headings[0][1]:headings[1][0]]),
                        "spans": [(headings[1][0], start)],
                    })
                    headings = []
            else:
                headings, invalid = [], True
            continue
        document_heading = mc._ATTACHMENT.sub("", line.strip())
        other_document = _OTHER_DOCUMENT.match(document_heading)
        # Only a standalone reference status can suppress a document title;
        # document numbers or words within ingredient data must not hide it.
        reference = (other_document and _DOCUMENT_REFERENCE.fullmatch(
            document_heading[other_document.end():].strip()))
        if (mc._heading(mc._REPORT, line) or mc._heading(mc._SDS, line)
                or (other_document and not reference)):
            headings, invalid = [], False
    return result


def complete_document(text, fields):
    """Error-marker presence revokes proof, even when its value is empty."""
    fields = {} if fields is None else fields
    if (not isinstance(text, str) or not text.strip() or not isinstance(fields, dict)
            or any(key in fields for key in ("_truncated", "_truncations", "_ocr_error",
                "_ocr_skipped_pages", "_empty", "_parse_error", "_llm_error"))):
        return False
    analysis = fields.get("_analysis", {})
    return isinstance(analysis, dict) and "partial" not in analysis


def processing_aid_alcohol_evidence(text, uid, *, name="", evidence=None, fields=None, ontology_index=None):
    """Validate the full document, including every alcohol UID and PDF-tail evidence.

    ``text`` must be text_full, never an excerpt. Fields can only revoke an
    exception; cached purposes, source groups and filenames cannot grant it.
    """
    from types import SimpleNamespace
    from . import material_tiers, screening

    try:
        fields = {} if fields is None else fields
        if not uid or not complete_document(text, fields):
            return []
        identities = {item.ingredient_uid: item for item in screening._CACHE["by_alias"].values()}
        alcohol_uids = {key for key, item in identities.items() if item.category == "alcohol"}
        detected = {key for key, item in screening.scan_text(text) if item.category == "alcohol"}
        if uid not in detected:
            return []
        restrictions = material_tiers.preassessment_restrictions(None, SimpleNamespace(
            name=text, note="", matched_uid=None, e_number=None), ontology_index=ontology_index)
        if any(material_tiers.is_pork(r["uid"]) for r in restrictions):
            return []
        eligible = [s for s in _exception_compositions(text) if s["facility_only"]]
        if not eligible:
            return []
        # Rows must name a constituent in section 3. Keyword findings provide
        # sentence evidence instead and may legitimately originate in SDS 8–15.
        if name and evidence is None and not material_uses(name, eligible):
            return []
        spans = [span for s in eligible for span in s["spans"]]
        outside, offset = [], 0
        for start, end in spans:
            outside.extend((text[offset:start], "\n;\n"))
            offset = end
        outside.append(text[offset:])
        if any(item.category == "alcohol" for _, item in screening.scan_text("".join(outside))):
            return []

        def located(snippets):
            if isinstance(snippets, str):
                snippets = [snippets]
            if not isinstance(snippets, (list, tuple)) or not snippets:
                return False
            for snippet in snippets:
                if not isinstance(snippet, str) or not snippet.strip():
                    return False
                matches = list(re.finditer(re.escape(snippet.strip()), text))
                if not matches or any(not any(start <= m.start() and m.end() <= end for start, end in spans)
                                      for m in matches):
                    return False
            return True

        # Do not replace full-body evidence with the requesting row's/finding's
        # subset. A different alcohol outside eligible SDS bodies revokes every UID.
        body_evidence = {key: screening.risk_evidence(text, key) for key in detected}
        if not all(located(snippets) for snippets in body_evidence.values()):
            return []
        context = fields.get("_preassess_pdf_context", {})
        if not isinstance(context, dict):
            return []
        pdf_evidence = context.get("evidence", {})
        if not isinstance(pdf_evidence, dict):
            return []
        for hit in context.get("risk_hits", []):
            if hit["uid"] not in identities or material_tiers.is_pork(hit["uid"]):
                return []
            if hit["uid"] in alcohol_uids and not located(pdf_evidence.get(hit["uid"])):
                return []
        for key, snippets in pdf_evidence.items():
            values = [snippets] if isinstance(snippets, str) else snippets
            if not isinstance(values, (list, tuple)) or any(not isinstance(s, str) for s in values):
                return []
            if material_tiers.is_pork(key) or any(material_tiers.is_pork(found)
                    for snippet in values for found, _ in screening.scan_text(snippet)):
                return []
            if (key in alcohol_uids or any(item.category == "alcohol" for s in values
                                          for _, item in screening.scan_text(s))) and not located(values):
                return []
        if evidence is not None and not located(evidence):
            return []
        snippets = body_evidence[uid] if evidence is None else evidence
        return list(dict.fromkeys([snippets] if isinstance(snippets, str) else snippets))
    except Exception:
        # Failure to prove document-wide coverage must preserve the restriction.
        return []
