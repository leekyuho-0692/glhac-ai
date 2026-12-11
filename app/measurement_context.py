"""Source context for measurements; excluded numbers remain inspectable evidence."""
import re
import os
from types import SimpleNamespace


EXCLUSIONS = "_measurement_context_exclusions"
_SDS = re.compile(r"(?<![a-z])(?:MSDS|SDS)(?![a-z])|(?:material\s+)?safety\s+data\s+sheet|물질\s*안전\s*보건\s*자료", re.I)
# Test reports only: a specification or ingredient list (규격서, 전성분표) may
# describe a facility chemical's own concentration and is not a test result.
_REPORT = re.compile(r"(?<![a-z])CoA(?![a-z])|certificate\s+of\s+analysis|(?:test|analytical|analysis)\s+report|"
                     r"성적서|품목\s*제조\s*보고서", re.I)
_SECTION = re.compile(
    r"^\s*(?:section\s*)?(1[0-6]|[1-9])\s*[.:)．-]?\s*(?:화학|유해|구성|응급|폭발|화재|소화|누출|"
    r"취급|노출|물리|안정|독성|환경|생태|폐기|운송|법적|그\s*밖|chemical|product|identification|hazard|"
    r"composition|first|fire|accidental|handling|exposure|physical|stability|toxic|ecolog|disposal|transport|regulat|other)", re.I)
_TOXIC = re.compile(r"\b(?:TWA|STEL|[LE]C\s*50|LD\s*50)\b|노출\s*기준|독성|"
                    r"\b(?:toxicity|toxicological|exposure\s+limits?)\b", re.I)
# BOD/COD are also ordinary water-test parameters (and "cod" is a fish), so they
# are matched in upper case only and never inside a declared test report.
_ECO = re.compile(r"\b(?:BOD\s*\d*|COD)\b")
# A document-type switch inside a combined PDF must be a heading, not a
# reference such as "분석성적서 참조", "See SDS" or "Source: OECD test report".
_TITLE_STOP = re.compile(r"참조|참고|근거|보유|별도|제출|첨부|동봉|기준|\bsee\b|\brefer|\bsource\b|"
                         r"\baccording\b|\bper\b|\bavailable\b|\brequest\b|\battached\b|\benclosed\b|"
                         r"\bOECD\b|\bno\.?\s*[:：]?\s*\w", re.I)
_ATTACHMENT = re.compile(r"^(?:첨부|별첨|부속|attachment|appendix|annex)\s*\d+\s*[.)．:-]?\s*", re.I)
# Section titles that exist only in an SDS (GHS number + its standard title),
# e.g. "4. 응급조치 요령", "11. Toxicological information". A test report's
# "2. 유해중금속 시험결과" is not one: the number must match the GHS title.
_SDS_ONLY_TITLES = {
    2: r"유해\s*(?:성|·|ㆍ|\s)*\s*위험성|hazards?\s+identification",
    4: r"응급\s*조치|first[- ]aid\s+measures",
    5: r"폭발\s*[·ㆍ/,]?\s*화재|화재\s*시\s*대처|fire[- ]?fighting\s+measures",
    6: r"누출\s*사고|accidental\s+release",
    7: r"취급\s*(?:및|과)\s*저장|handling\s+and\s+storage",
    8: r"노출\s*방지|exposure\s+controls",
    11: r"독성\s*에\s*관한|toxicological\s+information",
    12: r"환경\s*에\s*미치는|ecological\s+information",
    13: r"폐기\s*시|disposal\s+considerations",
    14: r"운송\s*에\s*필요한|transport\s+information",
    15: r"법적\s*규제|regulatory\s+information",
}


def _sds_only_section(line):
    match = re.match(r"^\s*(?:section\s*)?(1[0-6]|[2-9])\s*[.:)．-]?\s*(.*)$", line, re.I)
    title = _SDS_ONLY_TITLES.get(int(match[1])) if match else None
    return bool(title and re.match(r"(?:" + title + r")", match[2].strip(), re.I))


def _heading(regex, line):
    stripped = line.strip()
    # An explicit attachment heading ("첨부 2. 시험성적서") names the next document.
    attachment = _ATTACHMENT.match(stripped)
    if attachment:
        stripped = stripped[attachment.end():]
    if not stripped or len(stripped) > 60 or "|" in stripped or "\t" in stripped or _TITLE_STOP.search(stripped):
        return False
    # "SDS No.: 123", "MSDS: 별도제출", "CoA: Available on request" are fields,
    # not headings; a heading has nothing after a label colon.
    if re.search(r"[:：]\s*\S", stripped):
        return False
    match = regex.search(stripped)
    return bool(match and match.start() <= 6)


_COMPOSITION = re.compile(r"성분|함량|농도|composition|ingredients?|concentration|content|%|ppm|mg\s*/\s*(?:kg|l)", re.I)
REASONS = {"msds_toxic_exposure": "MSDS 독성/노출 문맥",
           "msds_composition": "MSDS 구성성분 문맥",
           "facility_chemical_concentration": "시설 약품 성분 농도"}


def source_group(text, filename, fields):
    # Reuse the existing purpose classifier, including labelled section 1 uses.
    from .preassess_materials import source_group as classify
    explicit = {fields.get(k) for k in ("source_group", "group", "material_type", "category")
                if isinstance(fields.get(k), str)}
    if explicit & {"processing_aid", "facility"}:
        return "processing_aid"
    return classify(SimpleNamespace(fields=fields, filename=filename, text_full=text, text_excerpt=""))[0]


def lines(text, doc_type="coa_msds", filename="", fields=None):
    from . import intake
    fields = fields or {}
    filename = filename or ""
    group = source_group(text, filename, fields)
    sds = bool(_SDS.search(filename))
    report = bool(_REPORT.search(filename)) and not sds
    section, result, previous = None, [], ""
    for number, line in enumerate(text.splitlines(keepends=True), 1):
        # A combined PDF may contain a real CoA after an SDS (or vice versa).
        if _heading(_SDS, line):
            sds, report, section = True, False, None
        elif _heading(_REPORT, line):
            sds, report, section = False, True, None
        if match := _SECTION.match(line):
            section = int(match[1])
            if report and _sds_only_section(line):
                sds, report = True, False  # an SDS continues after a stray report mention
        reason = None
        toxic = (lambda text: bool(_TOXIC.search(text) or _ECO.search(text)))
        continuation = bool(toxic(previous) and (line.lstrip().startswith('(') or
                            re.fullmatch(r"\s*(?:" + _TOXIC.pattern + r")\s*[:：]?\s*", previous, re.I)))
        # A declared test report keeps every numeric result; only SDS/unknown
        # documents can carry toxicology, exposure or facility-chemical context.
        if not report and (toxic(line) or continuation):
            reason = "msds_toxic_exposure"
        elif sds and section in (2, 3, 8, 11, 12):
            reason = "msds_composition" if section in (2, 3) else "msds_toxic_exposure"
        elif not report and group == "processing_aid" and (_COMPOSITION.search(line) or
                any(re.search(pattern, line, re.I) for pattern in intake._QUANT_PATTERNS.values())):
            reason = "facility_chemical_concentration"
        result.append({"line": number, "evidence": line, "reason": reason,
                       "test_result": report and not sds and group == "product" and not reason})
        previous = line
    return result


def locate(key, observation, text, contexts):
    """Prefer the exact observation; otherwise keep any plausible genuine result."""
    from . import intake
    candidates, exact = [], []
    evidence = observation.get("evidence")
    own_line = observation.get("line")
    for index, context in enumerate(contexts):
        sentence = context["evidence"].strip()
        pattern = intake._QUANT_PATTERNS.get(key, intake._PORK_MARKER.pattern if key == "pork_dna" else None)
        if not sentence or not pattern or not re.search(pattern, sentence, re.I):
            continue
        # A labelled assay may wrap across method/result rows. Do not cross
        # another numbered section or a different source context.
        block = context["evidence"]
        for following in contexts[index + 1:index + 4]:
            if (_SECTION.match(following["evidence"]) or following["reason"] != context["reason"]
                    or following["test_result"] != context["test_result"]):
                break
            if (intake.measurement_in_source(key, observation, block) and
                    (key != "pork_dna" or observation.get("value") is not None or intake._pork_result_words(block))):
                break
            block += following["evidence"]
            if len(block) > 300:
                break
        if not intake.measurement_in_source(key, observation, block):
            continue
        candidate = {**context, "evidence": block.strip()}
        # Metadata is useful only if it still matches the original source.
        if evidence and evidence in text:
            if own_line == context["line"] and block.strip().startswith(evidence.strip()):
                return candidate
            if evidence.strip() == candidate["evidence"]:
                exact.append(candidate)
        candidates.append(candidate)
    candidates = exact or candidates
    return next((item for item in candidates if not item["reason"] and item["test_result"]),
                next((item for item in candidates if not item["reason"]), candidates[0] if candidates else
                     {"evidence": evidence if evidence and evidence in text else "", "reason": None,
                      "test_result": False}))


def exclusion(key, observation, context, filename):
    value = observation.get("value")
    unit = observation.get("unit") or ("%" if key == "ethanol_pct" else "" if key == "pork_dna" else "ppm")
    return {"kind": "measurement", "param_key": key, "value": value, "unit": unit,
            "name": f"{key}: {value if value is not None else '—'} {unit}".strip(), "filename": filename,
            "evidence": context["evidence"].strip(), "line": context.get("line"),
            "reason": context["reason"], "reason_text": REASONS[context["reason"]],
            "disposition": "context_noted", "state": "context_noted"}


def append_exclusion(items, item):
    identity = lambda entry: tuple(entry.get(k) for k in
        ("document_id", "filename", "param_key", "value", "evidence", "reason", "line"))
    for index, existing in enumerate(items):
        if identity(existing) == identity(item):
            items[index] = {**existing, **item}
            return
    items.append(item)


def filter_fields(fields, text, doc_type, filename):
    """Annotate context without removing a value, observation or prior evidence."""
    from copy import deepcopy
    if os.environ.get("GLHAC_EDITION") != "preassess":
        return dict(fields), []
    fields = deepcopy(fields)
    values, metadata = dict(fields.get("measurements") or {}), dict(fields.get("measurements_meta") or {})
    contexts = lines(text, doc_type, filename, fields)
    excluded = [dict(item, filename=filename) for item in fields.get(EXCLUSIONS, [])]
    for key, value in values.items():
        if key == "pork_dna_unclear":
            continue
        meta = metadata.get(key) or {}
        observations = meta.get("observations") or [{**meta, "value": value}]
        retained = []
        for observation in observations:
            observation = dict(observation)
            context = locate(key, observation, text, contexts)
            # Native cell text may not occur contiguously in PDF reading order.
            # Its source section still supplies context, never a strong verdict.
            if not context.get("evidence") and observation.get("evidence"):
                context = next((item for item in contexts if item["reason"] and
                    str(observation.get("raw") or "") in item["evidence"]), context)
            if context["reason"]:
                append_exclusion(excluded, exclusion(key, observation, context, filename))
                observation.update(state="context_noted", context_reason=context["reason"],
                    reason=context["reason"], reason_text=REASONS[context["reason"]], filename=filename,
                    context_evidence=context["evidence"].strip(), line=context.get("line"))
                observation.setdefault("evidence", context["evidence"].strip())
            retained.append(observation)
        metadata[key] = {**meta, "observations": retained}
    if "measurements_meta" in fields or metadata:
        fields["measurements_meta"] = metadata
    if excluded:
        fields[EXCLUSIONS] = excluded
    return fields, contexts
