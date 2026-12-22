"""Public intake adapter for the existing material classifier and mail transport."""
import hashlib
import hmac
import re
from html import escape
from types import SimpleNamespace
from typing import Literal

from fastapi import HTTPException
from pydantic import ConfigDict, Field, StrictBool, field_validator, model_validator

from . import auth, mail_delivery, material_tiers, models, preassess_materials, screening
from .mail_features import EmailRequest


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


def ingredient_section(text):
    """Select convenient sections only when the existing analyzer clears every discarded span."""
    full = text.strip()
    if _OFFICE_STRUCTURE.search(text):
        return full, "full_no_label"
    labels = {match.start(): match for match in _ingredient_labels(_INGREDIENT_LABEL, text)}
    stack, starts, outside_ends = [], [], []
    for offset, char in enumerate(text):
        if offset in labels and not stack:
            match = labels[offset]
            (starts if match.lastgroup == "start" else outside_ends).append(match)
        if char in _BRACKETS:
            stack.append(_BRACKETS[char])
        elif stack and char == stack[-1]:
            stack.pop()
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

    discarded, cursor = [], 0
    for begin, end in spans:
        discarded.append(text[cursor:begin])
        cursor = end
    discarded.append(text[cursor:])
    outside = "\n".join(discarded).strip()
    if outside:
        try:
            rows = list(analyze(outside)["rows"])
            while rows:
                row = rows.pop()
                if row.get("restrictions") or any(item.get("key") == "qc_basis_risk"
                                                  for item in row.get("basis", [])):
                    return full, "full_risk_outside"
                rows.extend(row.get("sub_results", []))
        except Exception:
            return full, "full_risk_outside"
    return "\n".join(sections), "section"


_BRACKETS = {"(": ")", "（": "）", "[": "]", "{": "}"}


def _split_top_level(raw, separators):
    """Retain numeric commas and nested names; reject unmatched brackets."""
    stack, parts, start = [], [], 0
    for index, char in enumerate(raw):
        if char in _BRACKETS:
            stack.append(_BRACKETS[char])
        elif char in _BRACKETS.values():
            if not stack or stack.pop() != char:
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
        key = tuple(re.sub(r"\s*([(),;\[\]{}（）])\s*", r"\1", n.lower()) for n in [name, *children])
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


def render_mail(record, tr):
    def translated(key, **values):
        return tr[key].format(**values)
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
    text = "\n".join([title, conclusion, hint, counts, *[" | ".join(row) for row in [headers, *rows]],
                      tr["qc_request_summary"], *[f"{key}: {value}" for key, value in summary], disclaimer])
    table = "<table><thead><tr>" + "".join("<th>" + escape(v) + "</th>" for v in headers) + "</tr></thead><tbody>"
    table += "".join("<tr>" + "".join("<td>" + escape(v) + "</td>" for v in row) + "</tr>" for row in rows)
    markup = ("<!doctype html><html><body><h1>" + escape(title) + "</h1><p>" + escape(conclusion)
              + "</p><p>" + escape(hint) + "</p><p>" + escape(counts) + "</p>"
              + table + "</tbody></table><h2>" + escape(tr["qc_request_summary"]) + "</h2><dl>"
              + "".join("<dt>" + escape(key) + "</dt><dd>" + escape(value) + "</dd>" for key, value in summary)
              + "</dl><p>" + escape(disclaimer) + "</p></body></html>")
    return title, text, markup


def deliver(request_id, session_factory, dictionary):
    """FastAPI background task, using the same transport as intake notifications."""
    with session_factory() as db:
        record = db.get(models.PreassessQuickCheck, request_id)
        if not record or record.mail_status != "queued":
            return
        record.mail_status = "sending"
        recipient = record.email
        subject, text, markup = render_mail(record, dictionary[record.lang])
        db.commit()
    try:
        mail_delivery.send(recipient, subject, text, markup, subject_prefix="")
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
