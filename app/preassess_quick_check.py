"""Public intake adapter for the existing material classifier and mail transport."""
import hashlib
import hmac
import logging
import os
import re
from types import SimpleNamespace
from typing import Literal

from fastapi import HTTPException
from pydantic import ConfigDict, Field, StrictBool, field_validator, model_validator

from . import auth, mail_delivery, material_tiers, models, preassess_materials, screening
from .mail_features import EmailRequest


log = logging.getLogger(__name__)
MAIL_ROW_LIMIT = 30
MAIL_INGREDIENT_LIMIT = 1000
CATEGORIES = ("food", "cosmetics", "pharmaceuticals", "livestock", "supplements", "other")
DOCUMENT_KEYS = {"none": "material_evidence_none", "source_documents": "intake_mail_source_document",
                 "certificate": "intake_mail_halal_document"}


_LABEL_SPACE = r"[^\S\r\n]*"


def _label_spelling(label):
    return _LABEL_SPACE.join(map(re.escape, label.replace(" ", "")))


_INGREDIENT_START = re.compile(
    r"(?:" + _label_spelling("원재료명") + r"(?:" + _LABEL_SPACE + r"(?:"
    + _label_spelling("및 함량") + r"|[（(][^()（）\r\n]*[)）]|/" + _LABEL_SPACE
    + _label_spelling("함량") + r"))?|"
    + "|".join(_label_spelling(label) for label in ("전성분", "성분명", "성분", "원재료"))
    + r"|(?<![A-Za-z])(?:Ingredients|Komposisi|Bahan)(?![A-Za-z]))", re.IGNORECASE)
_INGREDIENT_END = re.compile(
    r"(?:" + "|".join(_label_spelling(label) for label in (
        "내용량", "영양정보", "영양성분", "보관방법", "유통기한", "소비기한",
        "제조원", "제조사", "판매원", "수입원", "품목보고번호", "사용방법", "사용법", "용량"))
    + r"|(?<![A-Za-z])(?:Net|Nutrition|Storage|Manufactured)(?![A-Za-z]))", re.IGNORECASE)
# Scan full labels together so 영양성분 is not also a 성분 start label.
_INGREDIENT_LABEL = re.compile(
    r"(?P<end>" + _INGREDIENT_END.pattern + r")|(?P<start>" + _INGREDIENT_START.pattern + r")", re.IGNORECASE)
_OFFICE_STRUCTURE = re.compile(
    r"\[(?:원재료목록|원문 시트|전성분표|제품목록|원재료 확인대기|구조:제품×원재료매트릭스|"
    r"(?:제품/시트|시트/제품명):[^\]\r\n]*)\]")
_MATERIAL_MARKERS = {"[원재료목록]", "[원재료 확인대기]"}
_INGREDIENT_MARKERS = _MATERIAL_MARKERS | {"[전성분표]"}
_SHEET_MARKER_LINE = re.compile(r"(?m)^[ \t]*\[시트/제품명:[^\]\r\n]*\][ \t]*\r?$\n?")


def _splits_label_word(text, offset):
    return 0 < offset < len(text) and text[offset - 1].isalpha() and text[offset].isalpha()


def _ingredient_labels(pattern, text):
    for match in pattern.finditer(text):
        inline_colon = text[match.end():match.end() + 1] in (":", "：")
        # Neither side of a label may split a word between the selected and
        # discarded spans. Keep colon-delimited OCR labels glued to Korean text.
        if _splits_label_word(text, match.end()):
            continue
        if _splits_label_word(text, match.start()) and not (
                inline_colon and "가" <= text[match.start() - 1] <= "힣"):
            continue
        # Inline OCR labels need an adjacent colon. A line heading may also
        # have whitespace before its delimiter, a table boundary or line end.
        if inline_colon:
            yield match
            continue
        line_start = text.rfind("\n", 0, match.start()) + 1
        prefix = text[line_start:match.start()]
        if any(not char.isspace() and char not in "|-•※[" for char in prefix):
            continue
        tail = text[match.end():].lstrip(" \t\r")
        if not tail or tail[0] in ":：|\n":
            yield match


def _top_level_ingredient_labels(text, markers=()):
    """Share section boundaries without treating compound-ingredient fields as headings."""
    from . import intake

    intake._check_archive_work()
    labels = {match.start(): match for match in _ingredient_labels(_INGREDIENT_LABEL, text)}
    labels.update((match.start(), match) for match in markers)
    stack = []
    for offset, char in enumerate(text):
        if offset % 4096 == 0:
            intake._check_archive_work()
        if offset in labels and not stack:
            yield labels[offset]
        if char in _BRACKETS:
            stack.append(_BRACKETS[char])
        elif stack and _bracket_matches(stack[-1], char):
            stack.pop()


def ingredient_section(text):
    """Select convenient sections only when the existing analyzer clears every discarded span."""
    full = text.strip()
    sheet_markers = _SHEET_MARKER_LINE.findall(text)
    body = _SHEET_MARKER_LINE.sub("", text)
    if not _OFFICE_STRUCTURE.search(body):
        text = body
    if _OFFICE_STRUCTURE.search(text):
        return full, "full_no_label"
    starts, outside_ends = [], []
    for match in _top_level_ingredient_labels(text):
        (starts if match.lastgroup == "start" else outside_ends).append(match)
    if not starts:
        return full, "full_no_label"
    sections, spans = [], []
    for index, start in enumerate(starts):
        limit = starts[index + 1].start() if index + 1 < len(starts) else len(text)
        line_start = text.rfind("\n", 0, start.start()) + 1
        line_end = text.find("\n", start.end())
        if line_end < 0:
            line_end = len(text)
        table_header = "|" in text[line_start:line_end]
        end = next((end.start() for end in outside_ends if start.end() <= end.start() < limit
                    and not (table_header and end.start() < line_end)), limit)
        begin = start.end()
        delimiter = re.match(_LABEL_SPACE + r"[:：|]", text[begin:])
        if delimiter:
            begin += delimiter.end()
        section = text[begin:end].strip()
        if section:
            sections.append(section)
            spans.append((begin, end))
    if not sections:
        return full, "full_no_label"

    discarded, cursor = list(sheet_markers), 0
    for begin, end in spans:
        discarded.append(text[cursor:begin])
        cursor = end
    discarded.append(text[cursor:])
    outside = "\n".join(discarded).strip()
    if outside and _document_risk_lines(outside):
        return full, "full_risk_outside"
    return "\n".join(sections), "section"


def _field_stops(labels):
    return re.compile(r"(?<![^\s:：|｜,;·/()（）\[\]{}-])(?:"
                      + "|".join(_label_spelling(label) for label in labels) + r")(?=[:：\s])")


_PRODUCT_FIELD_STOP = _field_stops((
    "식품의 유형", "품목유형", "유통기한", "소비기한", "원재료명", "품목제조보고번호", "보고번호", "내용량", "제품명",
    "전성분", "제조사", "제조원", "보관방법", "포장재질", "명칭", "영업등록번호"))
_COMPANY_FIELD_STOP = _field_stops((
    "대표자", "성명", "개업연월일", "법인등록번호", "사업장소재지", "생년월일"))
_PRODUCT_CELL_HEADERS = {"분류", "품목유형", "함량", "규격", "비고", "내용량", "category", "type", "note"}
_FIELD_ANNOTATION = r"(?:[ \t]*[（(][^()（）\r\n]*[)）])?"
_OCR_PRODUCT_LABEL = re.compile(
    r"(?<![가-힣A-Za-z0-9])" + _label_spelling("제품명") + r"(?:[ \t]*[:：|｜][ \t]*|[ \t]+)")
_COSMETICS_TITLE = (r"화장품[ \t]*(?:제조판매|책임판매|제조)[ \t]*(?:업[ \t]*)?"
                    r"(?:등록증|등록필증|신고서|신고증|보고서)")
_BUSINESS_TITLE = _label_spelling("사업자등록증") + r"(?:" + _LABEL_SPACE + r"명)?(?:" + _LABEL_SPACE + r"원)?"
_REPORT_SECTORS = {"축산물": "livestock", "건강기능식품": "supplements", "식품첨가물": "food",
                   "식품": "food", "화장품": "cosmetics", "의약품": None}


def _report_category(evidence):
    compact = re.sub(r"\s+", "", evidence)
    # Longest labels first: 건강기능식품 is one sector, not also 식품.
    sectors = {_REPORT_SECTORS[match[0]] for match in re.finditer(
        "|".join(sorted(_REPORT_SECTORS, key=len, reverse=True)), compact)}
    return sectors.pop() if len(sectors) == 1 else None


def _report_titles(titles):
    from .manufacturing_report import TITLE

    evidence = []
    for line in titles.splitlines():
        if not TITLE.search(line):
            continue
        remainder = re.sub(r"\s+", "", TITLE.sub("", line))
        remainder = re.sub("|".join(sorted(_REPORT_SECTORS, key=len, reverse=True)), "", remainder)
        if not re.sub(r"[()（）·ㆍ/,:：-]|갑|을|앞쪽|뒤쪽|[rR]", "", remainder):
            evidence.append(line)
    return "\n".join(evidence)


def _document_name(value, stops, limit=200):
    if not isinstance(value, str):
        return None
    value = value.strip(" \r\n\t:：|｜·*_\"'•")
    value = stops.split(value, maxsplit=1)[0]
    value = re.split(r"[|｜\t]|\s{2,}|[\r\n]", value, maxsplit=1)[0].strip(" :：|｜·*_\"'•")
    if 0 < len(value) <= limit:
        return value
    return None


_INGREDIENT_PRODUCT_LABEL = (
    r"(?:제품명|품명|상품명|product[ \t]+name)"
    r"(?:[ \t]*(?:\([^()（）\r\n]*\)|（[^()（）\r\n]*）))?[ \t]*[:：|]")
_INGREDIENT_PRODUCT_LINE = re.compile(r"^[ \t•※-]*" + _INGREDIENT_PRODUCT_LABEL, re.IGNORECASE)
_INGREDIENT_PRODUCT_MENTION = re.compile(r"(?<!\w)" + _INGREDIENT_PRODUCT_LABEL, re.IGNORECASE)
_INGREDIENT_PRODUCT_WORDS = set("""
    원재료 원재료명 원료명 성분 성분명 전성분 Ingredients Komposisi Bahan
    내용량 중량 용량 Net weight 유통기한 소비기한 제조원 제조사 판매원 수입원 업소명
    식품유형 영양정보 영양성분 품목보고번호 Manufactured Expiry Lot 제품명 품명 상품명 product name
    유통전문판매원 제조업소 상호 회사명 업체명 사용방법 사용법 보관방법 포장재질 명칭
    영업등록번호 영업허가번호 품목제조보고번호 보고번호 등록요청 요청하는 원산지
    분류 품목유형 함량 규격 비고 브랜드 수량 공급사 규격(g) 함량(%) 원재료명/함량
    식품 유형 영양 정보 유통 전문 소재지
    category type note origin manufacturer company brand description remark remarks
    Nutrition Storage Shelf life Best before date Reg. No. Mfg.
""".casefold().split())
_INGREDIENT_PRODUCT_PLACEHOLDERS = {"-", "—", "해당없음", "해당 없음", "없음", "n/a", "na", "미정"}


def _ingredient_product_candidate(value):
    """Validate the whole value; never salvage a prefix before another field."""
    if any(char in value for char in ":：|｜"):
        return None
    name = value.strip(" \r\n\t·*_\"'•※-—–")
    words = name.casefold().split()
    if (" ".join(words) in _INGREDIENT_PRODUCT_PLACEHOLDERS
            or _INGREDIENT_PRODUCT_WORDS.intersection(words)
            or not any(char.isalpha() for char in name)):
        return None
    try:
        _split_top_level(name, "")
    except ValueError:
        return None
    # Keep an overlong name until the document's ambiguity check has finished.
    return name


def _ingredient_product_lines(text, markers):
    """Walk boundaries and complete lines once, without manufacturing shorter lines."""
    from . import intake

    boundaries = iter(_top_level_ingredient_labels(text, markers))
    boundary = next(boundaries, None)
    offset, inside = 0, False
    for line in text.splitlines(keepends=True):
        intake._check_archive_work()
        offset += len(line)
        outside, table_header = not inside, False
        while boundary and boundary.start() < offset:
            if boundary.re is _OFFICE_STRUCTURE:
                inside = boundary[0] in _MATERIAL_MARKERS
                outside = False
            elif boundary.lastgroup == "start":
                inside, outside = True, False
                table_header = "|" in line
            elif inside and not table_header:
                inside, outside = False, False
            boundary = next(boundaries, None)
        if outside:
            yield offset - len(line), line


def _ingredient_product_has_extra_label(text, markers, selected_line):
    """Check the full document without promoting hidden labels to candidates."""
    from . import intake

    intake._check_archive_work()
    labels = [*markers, *_INGREDIENT_PRODUCT_MENTION.finditer(text)]
    inside_office_materials = False
    for label in _top_level_ingredient_labels(text, labels):
        intake._check_archive_work()
        if label.re is _OFFICE_STRUCTURE:
            inside_office_materials = label[0] in _MATERIAL_MARKERS
        elif label.re is _INGREDIENT_PRODUCT_MENTION and not inside_office_materials:
            if not (selected_line[0] <= label.start() < selected_line[1]):
                return True
    return False


def _ingredient_product_name(text, markers):
    if "\n" not in text and "\r" not in text:
        return None
    if sum(marker[0].startswith(("[제품/시트:", "[시트/제품명:")) for marker in markers) > 1:
        return None
    names = set()
    selected_line = None
    for offset, line in _ingredient_product_lines(text, markers):
        label = _INGREDIENT_PRODUCT_LINE.match(line)
        if not label:
            # A label buried in prose cannot supply a name or make a previously
            # ambiguous document look like it contains only one product.
            if _INGREDIENT_PRODUCT_MENTION.search(line):
                return None
            continue
        name = _ingredient_product_candidate(line[label.end():])
        if name is None:
            return None
        names.add(name)
        if len(names) > 1:
            return None
        if selected_line is None:
            selected_line = (offset, offset + len(line))
    name = next(iter(names), None)
    if not name or len(name) > 40:
        return None
    return None if _ingredient_product_has_extra_label(text, markers, selected_line) else name


def _inline_document_kind(text):
    """Recognize explicit OCR titles with corroborating fields, without line ends."""
    from .manufacturing_report import TITLE

    if len([line for line in text.splitlines() if line.strip()]) != 1:
        return None
    head = text[:12000]
    def title(pattern):
        match = re.search(r"(?<![가-힣A-Za-z0-9])" + pattern + r"(?=$|[\s:：（(])", head[:300])
        if not match or re.search(r"안내문|체크리스트|거래명세서|계약서|제출서류|상호|대표자|제품명", head[:match.start()]):
            return None
        if re.match(r"\s*[:：]?\s*(?:사본|첨부|제출|필요|해당)", head[match.end():]):
            return None
        return match

    candidates = []
    if (title(_BUSINESS_TITLE)
            and re.search(r"(?<![가-힣A-Za-z0-9])(?:" + _label_spelling("사업자") + r")?"
                          + _label_spelling("등록번호"), head)
            and sum(bool(re.search(pattern, head)) for pattern in (
                _label_spelling("상호") + "|" + _label_spelling("법인명"),
                _label_spelling("대표자"), _label_spelling("사업장소재지"))) >= 2):
        candidates.append("nib_business_license")
    if _OCR_PRODUCT_LABEL.search(head):
        if title(TITLE.pattern):
            candidates.append("manufacturing_report")
        if title(r"(?:제품\s*)?규격서"):
            candidates.append("product_specification")
    if title(_COSMETICS_TITLE) and re.search(
            r"(?:등록번호|상호|대표자|제품명)(?:\s*[:：]\s*|\s+)\S", head):
        candidates.append("cosmetics_registration")
    return candidates[0] if len(candidates) == 1 else None


def document_fields(text, *, ingredient_mode=None):
    """Public, rules-only document hints. Never enter intake's AI dispatchers."""
    from . import intake, manufacturing_report
    from .biz_doc import _parse_biz_doc

    kind, _ = intake.refine_doctype_reason("", None, text)
    kind = kind or "other"
    report = manufacturing_report.parse(text)
    # Only explicit document titles support a category; ingredient names and
    # filenames are not evidence that a product belongs to a particular sector.
    titles = "\n".join([line.strip() for line in text.splitlines() if line.strip()][:12])
    report_titles = _report_titles(titles)
    cosmetics = bool(re.search(r"(?m)^[ \t]*" + _COSMETICS_TITLE + r"[ \t]*$", titles))
    specification = bool(re.search(
        r"(?im)^\s*(?:(?:제품\s*)?규격서|제품\s*설명서|product[ _-]+(?:specification|description)|spesifikasi\s+produk)\s*[:：]?\s*$", titles))
    category = None
    if report or report_titles:
        kind = "manufacturing_report"
        category = _report_category(report_titles or report["title"])
    elif cosmetics:
        kind, category = "cosmetics_registration", "cosmetics"
    elif specification:
        kind = "product_specification"

    inline_kind = None
    if not (report or report_titles or cosmetics or specification):
        # A short, flattened Korean scan can match intake's broad title rule.
        # Require the same corroboration as a long flattened scan in that case.
        korean_business = re.search(_BUSINESS_TITLE, text)
        business_title = re.search(
            r"(?m)^[ \t]*" + _BUSINESS_TITLE + _FIELD_ANNOTATION + r"[ \t\r]*$", text)
        if kind == "nib_business_license" and korean_business and not business_title:
            kind = "other"
        if kind != "nib_business_license":
            inline_kind = _inline_document_kind(text)
            if inline_kind:
                kind = inline_kind
                category = (_report_category(text[:120]) if kind == "manufacturing_report"
                            else "cosmetics" if kind == "cosmetics_registration" else None)

    limit = 60 if inline_kind else 200
    biz = _parse_biz_doc(text) if kind == "nib_business_license" else {}
    company = _document_name(biz.get("company_name") or biz.get("company_name_en"), _COMPANY_FIELD_STOP, limit)
    if not company and kind == "nib_business_license":
        matches = re.finditer(r"(?<![가-힣A-Za-z0-9])상\s*호(?:\s*[（(]\s*법인명\s*[)）])?"
                              r"\s*[:：]?\s*([^\r\n]+)", text)
        names = list(dict.fromkeys(value for match in matches
                                  if (value := _document_name(match[1], _COMPANY_FIELD_STOP, 60))))
        if len(names) == 1:
            company = names[0]

    def product_name(value, maximum=limit):
        name = _document_name(value, _PRODUCT_FIELD_STOP, maximum)
        return name if name and name.casefold() not in _PRODUCT_CELL_HEADERS else None

    product = product_name(report.get("product_name")) if report else None
    if not product and kind in {"product_specification", "manufacturing_report", "material_list", "product_list"}:
        names = list(dict.fromkeys(name for match in intake._SOURCE_PRODUCT_LABEL.finditer(text)
                                  if (name := product_name(match["name"]))))
        if len(names) == 1:
            product = names[0]
        elif not names and kind in {"manufacturing_report", "product_specification"}:
            names = list(dict.fromkeys(name for match in _OCR_PRODUCT_LABEL.finditer(text)
                                      if (name := product_name(text[match.end():].split("\n", 1)[0], 60))))
            if len(names) == 1:
                product = names[0]
    elif not product and kind != "nib_business_license":
        markers = list(_OFFICE_STRUCTURE.finditer(text))
        has_ingredients = any(marker[0] in _INGREDIENT_MARKERS for marker in markers) or (
            ingredient_mode if ingredient_mode is not None else ingredient_section(text)[1]
        ) in {"section", "full_risk_outside"}
        if has_ingredients:
            product = _ingredient_product_name(text, markers)
    # Other intake types remain useful internally but share a generic UI label.
    named = {"nib_business_license", "manufacturing_report", "cosmetics_registration",
             "product_specification", "material_list", "product_list"}
    return {"kind": kind, "kind_key": "qc_kind_" + (kind if kind in named else "other"),
            "company_name": company, "product_name": product, "category": category}


def _document_line_parts(line):
    """Recover flat OCR at delimiters, then word boundaries; never cut a word."""
    try:
        split_ingredients(line)
        return [line]
    except ValueError as error:
        if str(error) == "qc_error_item_count":
            return [part.strip() for part in _split_top_level(line, ",;\n\r") if part.strip()]
        if str(error) not in {"qc_error_item_length", "qc_error_parentheses", "qc_error_ingredients"}:
            return [line]

    # A broken group must not make an otherwise balanced compound split at
    # its internal commas. Matched inner groups remain protected as well.
    stack, spans = [], []
    for index, char in enumerate(line):
        if char in _BRACKETS:
            stack.append((index, _BRACKETS[char]))
        elif char in _BRACKETS.values():
            if stack and _bracket_matches(stack[-1][1], char):
                spans.append((stack.pop()[0], index))
            else:
                stack.clear()
    spans.sort()
    pieces, cursor, span_index, protected_end = [], 0, 0, -1
    for separator in re.finditer(r"(?<![0-9]),|,(?![0-9])|[;；，|｜\t]|\.\s+", line):
        while span_index < len(spans) and spans[span_index][0] <= separator.start():
            protected_end = max(protected_end, spans[span_index][1])
            span_index += 1
        if separator.start() > protected_end:
            pieces.append(line[cursor:separator.start()])
            cursor = separator.end()
    pieces.append(line[cursor:])
    parts = []
    for piece in pieces:
        if not piece.strip():
            continue
        words = piece.split()
        if len(piece.strip()) <= 300 or len(words) < 2:
            parts.append(piece.strip() if len(pieces) > 1 else piece)
            continue
        # Treat balanced groups up to the item limit as indivisible units.
        # Even inside an oversized/broken outer group, protect bounded children.
        compact = " ".join(words)
        group_stack, groups = [], {}
        for index, char in enumerate(compact):
            if char in _BRACKETS:
                group_stack.append((index, _BRACKETS[char]))
            elif char in _BRACKETS.values():
                if group_stack and _bracket_matches(group_stack[-1][1], char):
                    start, _ = group_stack.pop()
                    if index + 1 - start <= 300:
                        groups[start] = index + 1
                else:
                    group_stack.clear()
        units, start = [], 0
        while start < len(compact):
            if compact[start] == " ":
                start += 1
                continue
            end = groups.get(start, start + 1)
            if start not in groups:
                while end < len(compact) and compact[end] != " " and end not in groups:
                    end += 1
            # Keep a compound name attached to its group when the item fits.
            if units and units[-1][1] == start and end - units[-1][0] <= 300:
                units[-1] = (units[-1][0], end)
            else:
                units.append((start, end))
            start = end
        chunk = ""
        for start, end in units:
            word = compact[start:end]
            gap = " " if chunk and start and compact[start - 1] == " " else ""
            if chunk and len(chunk) + len(gap) + len(word) > 200:
                parts.append(chunk)
                chunk, gap = "", ""
            chunk += gap + word
        if chunk:
            parts.append(chunk)
    return parts


def _document_restricted(text):
    """Pre-assessment restricts pork and alcohol only; other review terms stay in the main audit."""
    from . import intake

    intake._check_archive_work()  # Every caller stops at the deadline.
    try:
        try:
            rows = list(analyze(text)["rows"])
        except ValueError:
            # Broken brackets or oversized items: judge the original text itself.
            return bool(material_tiers.preassessment_restrictions(None, SimpleNamespace(
                name=text, note="", matched_uid=None, e_number=None)))
        while rows:
            row = rows.pop()
            if row.get("restrictions"):
                return True
            rows.extend(row.get("sub_results", []))
        return False
    except (intake.ArchiveError, intake.CancelledError, TimeoutError):
        raise
    except Exception:
        # Only an unavailable judgment keeps the text; a parsing failure alone does not.
        return True


def _document_line_restricted(line, parts):
    """Judge the parts and, when a line had to be cut, overlapping windows of the original."""
    windows = [] if parts == [line] else [line[start:start + 2000] for start in range(0, len(line), 1800)]
    return any(text.strip() and _document_restricted(text) for text in (*parts, *windows))


def _document_continues(line, following):
    """The next line starts mid-sentence. Table rows are never continued."""
    return bool(line and not any(char in line + following for char in "|\t") and re.match(r"[a-z]", following))


def _document_wrapped(line, following):
    """Wrapped prose for display; titles and short items such as "Water" stay separate."""
    if _document_continues(line, following):
        return len(line.split()) >= 4 and not line.isupper()
    return bool(re.match(r"[가-힣]", following) and "|" not in line + following
                and min(len(line), len(following)) >= 20 and not re.search(r"[.!?。]$", line))


def _document_risk_lines(text, *, chips=False):
    """Pork/alcohol lines only. Review text keeps whole lines with their wrapped neighbours;
    chips keep the readable restricted parts so unrelated cells are not added as ingredients."""
    lines = [line.strip() for line in text.splitlines()]
    parts = [_document_line_parts(line) if line else [] for line in lines]
    hits = [bool(line) and _document_line_restricted(line, parts[n]) for n, line in enumerate(lines)]
    # An expression split by the line break itself ("not / free from pork").
    split = {n for n in range(len(lines) - 1) if not (hits[n] or hits[n + 1])
             and _document_continues(lines[n], lines[n + 1])
             and _document_restricted(lines[n][-200:] + " " + lines[n + 1][:200])}
    risks = []
    if chips:
        for n, line in enumerate(lines):
            if hits[n]:
                risks.extend([part for part in parts[n] if _document_restricted(part)] or [line])
            elif n in split:
                risks.append(line + " " + lines[n + 1])
        return "\n".join(dict.fromkeys(risks))

    joined = [_document_wrapped(line, following) for line, following in zip(lines, lines[1:])] + [False]
    shown = {line for n in split for line in (n, n + 1)}
    for n in (n for n, hit in enumerate(hits) if hit):
        first, last = n, n + joined[n]
        while first and n - first < 2 and joined[first - 1]:
            first -= 1
        shown.update(range(first, last + 1))
    for n in sorted(shown):
        if n - 1 in shown and (joined[n - 1] or n - 1 in split):
            risks[-1] += " " + lines[n]
        else:
            risks.append(lines[n])
    return "\n".join(dict.fromkeys(risks))


def _document_marked_ingredients(text):
    from . import intake

    markers = list(_OFFICE_STRUCTURE.finditer(text))
    if not any(marker[0] in _INGREDIENT_MARKERS for marker in markers):
        return None
    materials, outside = [], [text[:markers[0].start()]]
    for index, marker in enumerate(markers):
        intake._check_archive_work()
        end = markers[index + 1].start() if index + 1 < len(markers) else len(text)
        body = text[marker.end():end]
        outside.append(marker[0])
        if marker[0] in _MATERIAL_MARKERS:
            # The shared parser expects both markers and excludes form hints.
            # Feed each material block separately, including pending OCR names.
            _, names = intake._parse_ingredient_markers("[전성분표]\n[원재료목록]\n" + body)
            materials.extend(names)
            accepted = set(names)
            outside.extend(line for line in body.splitlines() if line.strip() not in accepted)
        else:
            outside.append(body)
    return "\n".join(dict.fromkeys(materials)), "\n".join(outside)


def document_ingredients(text, *, labeler=None):
    """Use material sections first, optionally label otherwise unlabelled lines."""
    from . import intake
    from .preassess_line_labels import _validated_labels

    ai_truncated = False
    marked = _document_marked_ingredients(text)
    if marked is not None:
        selected, outside = marked
        mode = "section" if selected else "full_no_label"
        risk_text = _document_risk_lines(outside, chips=bool(selected))
    else:
        selected, mode = ingredient_section(text)
        risk_text = ""
        if mode == "full_no_label":
            selected, outside = "", text
            if labeler is not None:
                intake._check_archive_work()
                lines = [line for line in text.splitlines() if line.strip()]
                try:
                    labels = _validated_labels(labeler(text), range(1, min(len(lines), 400) + 1))
                except Exception:
                    labels = None
                intake._check_archive_work()
                if labels:
                    ingredients, remaining, size = [], [], 0
                    for n, line in enumerate(lines, 1):
                        intake._check_archive_work()
                        value = line.strip().strip('/,;· \t\r\n')
                        added = len(value) + bool(ingredients)
                        if labels.get(n) == "ingredient" and value and size + added <= 20000:
                            ingredients.append(value)
                            size += added
                            remaining.append("")  # Keep a removed ingredient from joining its neighbours.
                        else:
                            remaining.append(line)
                            if labels.get(n) == "ingredient" and value and size + added > 20000:
                                ai_truncated = True
                    if ingredients:
                        selected, outside = "\n".join(ingredients), "\n".join(remaining)
                        mode = "ai_labeled"
                    else:
                        ai_truncated = False
            risk_text = _document_risk_lines(outside)
    return {"ingredients_text": selected[:20000], "risk_text": risk_text[:20000], "mode": mode,
            "truncated": ai_truncated or len(selected) > 20000 or len(risk_text) > 20000}


_BRACKETS = {"(": ")", "（": "）", "[": "]", "{": "}"}
_ROUND_BRACKET_NORMALIZATION = str.maketrans("（）", "()")


def _bracket_matches(expected, actual):
    return expected.translate(_ROUND_BRACKET_NORMALIZATION) == actual.translate(_ROUND_BRACKET_NORMALIZATION)


def _split_top_level(raw, separators):
    """Retain numeric commas and nested names; reject unmatched brackets."""
    stack, parts, start = [], [], 0
    for index, char in enumerate(raw):
        if char in _BRACKETS:
            stack.append(_BRACKETS[char])
        elif char in _BRACKETS.values():
            if not stack or not _bracket_matches(stack.pop(), char):
                raise ValueError("qc_error_parentheses")
        numeric_comma = (char == "," and index > 0 and index + 1 < len(raw)
                         and raw[index - 1] in "0123456789" and raw[index + 1] in "0123456789")
        if char in separators and not stack and not numeric_comma:
            parts.append(raw[start:index])
            start = index + 1
    if stack:
        raise ValueError("qc_error_parentheses")
    return [*parts, raw[start:]]


def _ingredient_parts(value):
    # Scan only the outermost groups. Nested parentheses belong to their child.
    while True:
        groups, depth, start = [], 0, 0
        for index, char in enumerate(value):
            if char in _BRACKETS:
                if not depth:
                    start = index
                depth += 1
            elif char in _BRACKETS.values():
                depth -= 1
                if not depth:
                    groups.append((start, index))
        if groups == [(0, len(value) - 1)]:
            value = value[1:-1].strip()
        else:
            break
    outer, children, cursor = [], [], 0
    for start, end in groups:
        outer.append(value[cursor:start])
        inside = value[start + 1:end]
        children.extend(part.strip() for part in _split_top_level(inside, ",;") if part.strip())
        cursor = end + 1
    outer.append(value[cursor:])
    name = "".join(outer).strip()
    if not name:
        raise ValueError("qc_error_ingredients")
    return name, list(dict.fromkeys(children))


def split_ingredients(raw):
    """Parse item names and components without treating components as aliases."""
    result, seen = [], set()
    for part in _split_top_level(raw, ",;\n\r"):
        value = part.strip()
        if not value:
            continue
        if len(part) > 300:
            raise ValueError("qc_error_item_length")
        name, children = _ingredient_parts(value)
        key = tuple(re.sub(r"\s*([(),;\[\]{}])\s*", r"\1", n.lower().translate(_ROUND_BRACKET_NORMALIZATION))
                    for n in [name, *children])
        if key not in seen:
            seen.add(key)
            result.append({"input_name": value, "name": name, "original_names": [], "children": children})
    if not result:
        raise ValueError("qc_error_ingredients")
    if len(result) > 200:
        raise ValueError("qc_error_item_count")
    return result


class QuickCheckInput(EmailRequest):
    model_config = ConfigDict(str_strip_whitespace=True, extra="forbid")
    company: str = Field(min_length=1, max_length=200)
    phone: str = Field(min_length=1, max_length=20)
    product: str = Field(min_length=1, max_length=200)
    category: Literal["food", "cosmetics", "pharmaceuticals", "livestock", "supplements", "other"]
    category_other: str = Field(default="", max_length=200)
    ingredients: str = Field(min_length=1, max_length=20000)
    consent: StrictBool
    lang: Literal["ko", "en", "id"] = "ko"

    @field_validator("company", "email", "phone", "product", "category_other", "ingredients", mode="before")
    @classmethod
    def raw_length_limits(cls, value, info):
        maximum = {"company": 200, "email": 254, "phone": 20, "product": 200,
                   "category_other": 200, "ingredients": 20000}[info.field_name]
        if isinstance(value, str):
            if len(value) > maximum:
                raise ValueError("qc_error_ingredients_length" if info.field_name == "ingredients" else "qc_error_length")
            if info.field_name == "ingredients":
                split_ingredients(value)  # Also bound each item before stripping padding.
        return value

    @field_validator("phone")
    @classmethod
    def phone_format(cls, value):
        if not re.fullmatch(r"[0-9]{2,3}-[0-9]{3,4}-[0-9]{4}", value):
            raise ValueError("qc_error_phone_format")
        return value

    @field_validator("consent")
    @classmethod
    def consent_required(cls, value):
        if value is not True:
            raise ValueError("qc_error_consent")
        return value

    @field_validator("ingredients")
    @classmethod
    def ingredient_limits(cls, value):
        split_ingredients(value)
        return value

    @model_validator(mode="after")
    def other_required(self):
        if self.category == "other" and not self.category_other:
            raise ValueError("qc_error_category_other")
        if self.category != "other":
            self.category_other = ""
        return self


def _basis(row, tier):
    """Describe actual screening matches without introducing another tier rule."""
    evidence = [{"key": "qc_basis_unknown"}] if row.get("usage_review_required") else []
    for name in dict.fromkeys([row["name"], *row["original_names"]]):
        before = len(evidence)
        try:
            screen = screening.screen_merged(name)
            matches = screening.exempt_matches(name) if tier == "none" else []
        except Exception:
            continue  # Match the classifier's conservative unavailable-screening fallback.
        if tier == "none":
            for match in matches:
                if match.get("source") == "Kepkaban 301/2026":
                    evidence.append({"key": "qc_basis_exempt", "name": match.get("name_en") or match.get("name_id")
                                     or match.get("name") or name, "source": match["source"],
                                     "section": match.get("section"), "no": match.get("no")})
        if screen.get("matched_uid") or screen.get("decision_by") not in (None, "unmatched_default", "kepkaban301", "kma1360"):
            matched = screening._by_uid(screen.get("matched_uid"))
            key = ("qc_basis_risk" if screen.get("status") == "haram" or screen.get("result") == "BLOCK"
                   or screen.get("severity") in ("high", "medium") else "qc_basis_screening")
            evidence.append({"key": key, "name": name, "matched_name": matched.canonical_name if matched else name,
                             "decision_by": screen.get("decision_by"), "matched_uid": screen.get("matched_uid")})
        if len(evidence) == before and tier == "certificate" and preassess_materials._certificate_name_risk(name):
            evidence.append({"key": "qc_basis_risk", "name": name})
    if not evidence:
        evidence.append({"key": "qc_basis_unknown"})
    return [entry for i, entry in enumerate(evidence) if entry not in evidence[:i]]


def _classify_name(name):
    row = {"name": name, "original_names": [], "group": "ingredient", "certificates": [],
           "registered_assessments": [], "blocked": False, "usage_review_required": False,
           "animal_source": False, "kma1360_only": False, "screen_status": None, "screen_result": None}
    if any(char in name for char in _BRACKETS):
        # The shared screener also matches tokens inside parentheses. A safe
        # child (e.g. 정제수 in 막걸리(정제수)) is not a whole-name identity.
        # Keep exact catalogue/ontology identities, including chemical names.
        try:
            canonical = preassess_materials.identity(name)[1]
            row["usage_review_required"] = not (screening.exempt_matches(name) or any(
                screening._CACHE["by_alias"].get(screening._norm_key(candidate))
                for candidate in (name, canonical)))
        except Exception:
            row["usage_review_required"] = True
    status, reasons, tier = preassess_materials.classify_row(row)
    return {"tier": tier, "status": status, "reason_codes": reasons,
            "document_key": DOCUMENT_KEYS[tier], "basis": _basis(row, tier)}


def _analyze_ingredient(parsed):
    decision = _classify_name(parsed["input_name"])
    restrictions = {r["uid"]: r for r in material_tiers.preassessment_restrictions(None, SimpleNamespace(
        name=parsed["input_name"], note="", matched_uid=None, e_number=None))}
    sub_results = []
    # Only a complete whitelisted chemical name owns its parenthesized suffix.
    # Unknown modifiers and a separate ingredient list must still be recursed.
    folded = screening._fold_unicode(parsed["input_name"])
    chemical_suffix = (len(parsed["children"]) == 1
                       and screening._fold_unicode(parsed["children"][0]) in {"alcohol", "alkohol", "알코올", "알콜"}
                       and screening._NON_ETHANOL_ALCOHOLS.fullmatch(folded.strip()) is not None)
    if decision["tier"] != "none" and parsed["children"] and not chemical_suffix:
        outer = _analyze_ingredient({"input_name": parsed["name"], "name": parsed["name"],
                                     "original_names": [], "children": []})
        for child in parsed["children"]:
            name, children = _ingredient_parts(child)
            sub_results.append(_analyze_ingredient({"input_name": child, "name": name,
                                                   "original_names": [], "children": children}))
        for row in [outer, *sub_results]:
            restrictions.update((r["uid"], r) for r in row["restrictions"])
        rank = {"none": 0, "source_documents": 1, "certificate": 2}
        decision = max([decision, outer, *sub_results], key=lambda row: rank[row["tier"]])
    return {**parsed, **{key: decision[key] for key in ("tier", "status", "reason_codes", "document_key", "basis")},
            "preassessment_verdict": "supplement" if restrictions else "ready", "restrictions": list(restrictions.values()),
            "sub_results": sub_results}


def analyze(raw):
    rows = [_analyze_ingredient(parsed) for parsed in split_ingredients(raw)]
    counts = {"total": 0, "none": 0, "source_documents": 0, "certificate": 0}
    for row in rows:
        counts[row["tier"]] += 1
    counts["total"] = len(rows)
    recommendation = "supplement" if any(row["restrictions"] for row in rows) else "ready"
    return {"counts": counts, "rows": rows, "recommendation": recommendation,
            "recommendation_key": "preassessment_" + recommendation}


def normalized_mail_recipient(email):
    local, domain = email.casefold().rsplit("@", 1)
    local = local.split("+", 1)[0]
    if domain in ("gmail.com", "googlemail.com"):
        local, domain = local.replace(".", ""), "gmail.com"
    return local + "@" + domain


def mail_token(request_id):
    # A capability for delivery status only; it never grants access to contact data.
    return hmac.new(auth.SECRET, ("pe.quick-check-mail:" + request_id).encode(), hashlib.sha256).hexdigest()


def _document_no(record):
    from .routers.preassess_edition import _report_time

    local, _ = _report_time(record.created_at.isoformat())
    return f"QC-{local:%Y%m%d}-{record.id[:8].upper()}"


def render_mail(record, tr, *, pdf_attached=False, for_pdf=False):
    from . import preassess_mail as mail
    from .routers.preassess_edition import _report_time

    def translated(key, **values):
        return tr[key].format(**values)

    def column_widths(*percentages):
        # Story does not resolve percentage cell widths. Its A4 mail table has
        # about 480pt available, including 13pt padding/border per column.
        content_width = 480 - 13 * len(percentages)
        return [f"{p * content_width / 100:g}pt" if for_pdf else f"{p}%" for p in percentages]
    category = tr["qc_category_" + record.category]
    if record.category == "other":
        category += " (" + record.category_other + ")"
    summary = [(tr["qc_" + key], getattr(record, key)) for key in ("company", "email", "phone", "product")]
    summary += [(tr["qc_category"], category), (tr["qc_ingredients"], record.ingredients_raw)]
    headers = [tr[key] for key in ("qc_input_name", "qc_judgment", "material_evidence_tier", "intake_mail_required", "qc_basis")]
    rows = [[row["input_name"], tr["preassessment_" + row["preassessment_verdict"]] if row.get("preassessment_verdict") else "—",
             tr["qc_tier_" + row["tier"]], tr[row["document_key"]],
             " / ".join(translated(item["key"], **{k: v for k, v in item.items() if k != "key"})
                        for item in row["basis"])] for row in record.result["rows"]]
    counts = " / ".join(translated("qc_count_" + key, count=value) for key, value in record.result["counts"].items())
    title, disclaimer = tr["qc_result_title"], tr["qc_disclaimer"]
    conclusion = tr[record.result["recommendation_key"]] if record.result.get("recommendation_key") else ""
    hint = tr["preassessment_evidence_hint"]
    view = {"tr": tr, "lang": record.lang, "company": record.company,
            "agency": (os.getenv("GLHAC_PE_ORG_NAME") or "").strip() or "Halal Pre-Assessment",
            "case": tr["document_no"] + ": " + _document_no(record),
            "time": tr["qc_mail_analyzed_at"].format(time=_report_time(record.created_at.isoformat())[1])}
    text = "\n".join([view["agency"], title, record.company, view["case"], view["time"],
                      conclusion, hint, counts, *[" | ".join(row) for row in [headers, *rows]],
                      tr["qc_request_summary"], *[f"{key}: {value}" for key, value in summary],
                      disclaimer, tr["qc_mail_automated"]])
    tones = {"ready": "green", "supplement": "orange"}
    metrics = [(tr["qc_ingredients" if key == "total" else "qc_tier_" + key], value)
               for key, value in record.result["counts"].items()]
    sections = [mail._section(tr["qc_mail_summary"], mail._summary(conclusion, hint, metrics, pdf_metrics=True,
        tone={"preassessment_" + key: tone for key, tone in tones.items()}.get(
            record.result.get("recommendation_key"), "neutral")))]
    shown = rows[:MAIL_ROW_LIMIT] if pdf_attached else rows
    html_rows = [[row[0], tr["qc_mail_verdict_" + source["preassessment_verdict"]]
                 if source.get("preassessment_verdict") else "—", *row[2:],
                 tones.get(source.get("preassessment_verdict"), "neutral")]
                for row, source in zip(shown, record.result["rows"])]
    table = mail._table(headers, html_rows, status_column=1, column_widths=column_widths(20, 18, 15, 20, 27))
    if len(shown) < len(rows):
        table += mail._paragraph(tr["intake_mail_more"].format(count=len(rows) - len(shown)), muted=True)
    if pdf_attached:
        table += mail._paragraph(tr["qc_mail_full_pdf"], muted=True)
        if len(record.ingredients_raw) > MAIL_INGREDIENT_LIMIT:
            summary[-1] = (tr["qc_ingredients"], record.ingredients_raw[:MAIL_INGREDIENT_LIMIT] + "…")
    sections.append(mail._section(tr["qc_mail_assessment"], table))
    # A PDF table cell cannot span pages. Keep the unbounded source in a
    # flowing paragraph so even a multi-page ingredient list remains complete.
    sections.append(mail._section(tr["qc_request_summary"],
        mail._table([tr["intake_mail_category"], tr["intake_mail_detail"]], summary[:-1], column_widths=column_widths(30, 70))
        + mail._paragraph(summary[-1][0]) + mail._paragraph(summary[-1][1], preserve_lines=True)))
    markup = mail._frame(view, sections, title=title, disclaimer=disclaimer, automated=tr["qc_mail_automated"])
    return title, text, markup


def deliver(request_id, session_factory, dictionary):
    """FastAPI background task, using the same transport as intake notifications."""
    with session_factory() as db:
        record = db.get(models.PreassessQuickCheck, request_id)
        if not record or record.mail_status != "queued":
            return
        record.mail_status = "sending"
        # Snapshot loaded fields before commit expires the ORM instance. Rendering
        # and PDF generation must not keep a database session open.
        snapshot = SimpleNamespace(**{key: getattr(record, key) for key in (
            "id", "created_at", "company", "email", "phone", "product", "category",
            "category_other", "ingredients_raw", "result", "lang")})
        db.commit()
    try:
        tr = dictionary[snapshot.lang]
        subject, text, markup = render_mail(snapshot, tr)
        attachments = []
        try:
            from .preassess_reviewer_mail import render_pdf

            document_no = _document_no(snapshot)
            pdf_markup = render_mail(snapshot, tr, for_pdf=True)[2]
            pdf = render_pdf(pdf_markup, title=subject, document_no=document_no,
                             digest=hashlib.sha256(pdf_markup.encode("utf-8")).hexdigest(), draft=False)
            attachments = [{"filename": document_no + ".pdf", "content_type": "application/pdf", "data": pdf}]
        except Exception:
            # Exception messages may contain contact details; log only the ID.
            log.warning("QUICK_CHECK_PDF_FAILED id=%s", request_id)
        if attachments:
            subject, text, markup = render_mail(snapshot, tr, pdf_attached=True)
        mail_delivery.send(snapshot.email, subject, text, markup, subject_prefix="", attachments=attachments)
        status = "sent"
    except HTTPException as exc:
        status = "not_configured" if isinstance(exc.detail, dict) and exc.detail.get("code") == "EMAIL_UNAVAILABLE" else "failed"
    except Exception:
        status = "failed"
    with session_factory() as db:
        record = db.get(models.PreassessQuickCheck, request_id)
        if record:
            record.mail_status = status
            db.commit()
