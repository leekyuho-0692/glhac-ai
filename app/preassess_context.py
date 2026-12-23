"""Document-context exclusions for the edition, with original evidence retained."""
import re

from . import intake, screening, measurement_context as mc


_SAFETY = re.compile(r"^(?:section\s*)?(4|5|8|11|12)\s*[.:)．-]?\s*(?:응급|폭발|화재|소화|노출|독성|환경|생태|"
                     r"first|fire|exposure|toxic|ecolog)", re.I)
_SECTION = re.compile(r"^(?:section\s*)?(?:1[0-6]|[1-9])\s*[.:)．-]?\s*(?:화학|유해|구성|응급|폭발|화재|소화|누출|"
    r"취급|노출|물리|안정|독성|환경|생태|폐기|운송|법적|그\s*밖|chemical|product|identification|hazard|composition|first|fire|"
    r"accidental|handling|exposure|physical|stability|toxic|ecolog|disposal|transport|regulat|other)", re.I)
_INGREDIENT_HEADER = re.compile(
    r"(?<![가-힣A-Za-z])(?:원재료명(?:\s*및\s*함량)?|원재료|원료|전성분|성분명|성분|"
    r"ingredients?|komposisi|bahan)(?=\s|[:：|]|$)", re.I)
_SAFETY_WORDS = re.compile(r"alcoholic\s+beverages?|alcohol|ethanol|blood(?:\s+plasma)?|hemoglobin|"
                           r"헤모글로빈|혈장\s*단백질|혈액|에탄올|알코올|guinea\s+pig", re.I)
_SAFETY_SENTENCE = re.compile(r"do\s+not\s+give\s+milk|alcohol[ -]resistant\s+foam|"
                              r"(?:medium|lead\s+in)\s*:?\s*blood|\bblood\s+(?:Pb|lead)\b", re.I)


def prepare(text, doc_type, filename, products=()):
    """Mask occurrences, never a whole concept/document; a real second hit survives."""
    exclusions, declarations, output = [], [], []
    safety = False
    nutrition = False
    ingredient_list = False
    report = bool(mc._REPORT.search(filename or '') and not mc._SDS.search(filename or ''))
    certificate_rows = {intake._norm_key(p) for p in products}
    pork_result = intake._pork_measurement(text) if re.search(r"pork[ -]*id", text, re.I) else {}
    pork_negative = pork_result.get("pork_dna") == 0 and not pork_result.get("pork_dna_unclear")
    catalogue = bool(re.search(r"카탈로그|catalog|каталог", filename or "", re.I))

    def exclude(pattern, line, reason):
        original = line.strip()
        def mask(match):
            for _, item in screening.scan_text(match[0]):
                if item.default_status in ("haram", "mushbooh") or item.severity == "high":
                    exclusions.append({"uid": item.ingredient_uid, "name": item.canonical_name,
                        "evidence": original, "reason": reason, "disposition": "context_excluded"})
            return ' ' * len(match[0])
        return pattern.sub(mask, line)

    for line in text.splitlines(keepends=True):
        stripped = line.strip()
        if mc._heading(mc._REPORT, line):
            report = True
            safety = False
            ingredient_list = False
        elif mc._heading(mc._SDS, line) or mc._sds_only_section(line):
            report = False
        if _SECTION.match(stripped):
            safety = bool(_SAFETY.match(stripped))
            ingredient_list = False
        if _INGREDIENT_HEADER.search(stripped):
            ingredient_list = True
            nutrition = False
        elif re.match(r"(?:product\s*(?:name)?|제품명)\s*[:：]", stripped, re.I):
            ingredient_list = False
        if doc_type == "coa_msds" and not report and (safety or _SAFETY_SENTENCE.search(line)):
            # Explicit composition/use assertions still require review even in a
            # misnumbered safety section or mixed document.
            if not ingredient_list and not re.search(r"used\s+in\s+production", line, re.I):
                line = exclude(_SAFETY_WORDS, line, "msds_safety_section")
        if re.search(r"영양\s*성분|nutrition(?:al)?\s*(?:facts|information)", stripped, re.I):
            nutrition = True
        if nutrition and _INGREDIENT_HEADER.search(stripped):
            nutrition = False
        if nutrition and re.search(r"콜레스테롤|cholesterol", stripped, re.I):
            line = exclude(re.compile(r"콜레스테롤|cholesterol", re.I), line, "nutrition_label")
        if catalogue and not ingredient_list and not re.search(r"ingredients?|원재료|성분", stripped, re.I):
            line = exclude(re.compile(r"\bcheese\b|치즈", re.I), line, "catalogue_product")
        if doc_type == "halal_certificate" and intake._norm_key(re.sub(r"^\d+[.)]?\s+", "", stripped)) in certificate_rows:
            line = exclude(re.compile(r".+"), line, "certified_product")
        if intake._is_form_instruction(stripped):
            line = exclude(re.compile(r".+"), line, "form_instruction")
        if pork_negative and re.search(r"pork[ -]*id", line, re.I):
            evidence = next((e for e in intake._pork_id_evidence(text) if e["values"] == {0.0}), None)
            if evidence:
                declarations.append({"declaration": "Pork-ID negative", "evidence": evidence["evidence"],
                                     "reason": "negative_test_result", "uid": "ing.pork"})
                line = re.sub(r"pork[ -]*id", "       ", line, flags=re.I)
        output.append(line)
    declarations = list({(item['uid'], item['evidence']): item for item in declarations}.values())
    return ''.join(output), exclusions, declarations


def pdf_evidence(text, filename):
    """Account for all available PDF text, even outside the OCR/LLM prefix.

    This is evidence for display only. Raw tail hits and every measurement stay
    untouched. Unknown saved hits outside this coverage must still be reviewed.
    """
    contextual, exclusions, declarations = prepare(text, 'coa_msds', filename)
    raw = screening.screen_text(intake._material_scan_text(text))
    scan = screening.screen_text(intake._material_scan_text(contextual))
    exclusions += scan.get('context_exclusions', [])
    declarations += scan.get('negated_hits', [])
    hits = [h for h in scan['ontology_hits'] if h['status'] in ('haram', 'mushbooh') or h['severity'] == 'high']
    covered = {h['uid'] for h in raw['ontology_hits']}
    covered.update(e['uid'] for e in exclusions if e.get('uid'))
    covered.update(e['uid'] for e in declarations if e.get('uid'))
    return {'coverage': 'available_pdf_text', 'covered_uids': sorted(covered), 'risk_hits': hits,
            'evidence': {h['uid']: screening.risk_evidence(contextual, h['uid']) for h in hits},
            'context_exclusions': exclusions, 'negated_hits': declarations}
