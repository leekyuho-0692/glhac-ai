"""할랄 인증번호 검증(REQ-CERT-001).

번호가 적혀 있다는 사실만으로 의심(mushbooh)을 할랄로 올리면 안 된다.
발급기관 식별·형식·뒷받침 문서를 확인한다. 공급사 인증서 유효기간은 참고 정보다.
승격 여부는 호출자가 정한다.
"""

import os
import re
from datetime import date, datetime

VERDICTS = (
    "VERIFIED",
    "EXPIRED",
    "MISMATCH",
    "UNVERIFIED_NO_DOCUMENT",
    "UNVERIFIED_EXPIRY",
    "INVALID_FORMAT",
    "ABSENT",
)

# 실사용 데이터와 BPJPH/MUI 스킴에서 도출한 발급기관 패턴.
_PATTERNS = [
    (re.compile(r"^ID\d{17}$", re.IGNORECASE), "BPJPH",
     "인도네시아 국가 할랄 인증번호(ID + 17자리)"),
    (re.compile(r"^LPPOM-\d{8,20}$", re.IGNORECASE), "MUI LPPOM",
     "MUI LPPOM 인증번호"),
    (re.compile(r"^[A-Z]{2,5}[-.][A-Z0-9.\-]{6,}$", re.IGNORECASE), "issuer-prefixed",
     "발급기관 약어 + 구분자 + 번호"),
]

_DIGITS_ONLY = re.compile(r"\d{1,20}")


def normalize(cert_no):
    """인증번호를 비교 가능한 형태로 정규화한다."""
    if cert_no is None:
        return ""
    text = str(cert_no).strip().upper()
    return re.sub(r"\s+", "", text)


def classify_format(cert_no):
    """발급기관 식별과 형식 판정을 돌려준다."""
    n = normalize(cert_no)
    if not n:
        return {"ok": False, "issuer": None, "reason": "인증번호가 없다"}
    for pattern, issuer, note in _PATTERNS:
        if pattern.match(n):
            return {"ok": True, "issuer": issuer, "reason": note}
    if _DIGITS_ONLY.fullmatch(n):
        return {"ok": False, "issuer": None,
                "reason": "숫자만으로는 발급기관을 식별할 수 없다(REQ-CERT-002)"}
    if len(n) < 8:
        return {"ok": False, "issuer": None, "reason": "번호가 너무 짧다"}
    return {"ok": True, "issuer": None, "reason": "형식 미등록 — 발급기관 확인 필요"}


def _is_halal_cert(doc):
    dt = doc.get("doc_type")
    return dt is not None and str(dt).strip().lower() == "halal_certificate"


def _auditor_approved(doc):
    """review_actor is supplied from the current documents.review event, never OCR fields."""
    return (_is_halal_cert(doc) and doc.get("review_status") == "approved"
            and doc.get("review_actor") in ("auditor", "admin"))


def evidence_verification(doc):
    """공급사 인증서의 기간·AI 참고 의견과 실제 검산 오류를 구분한다.

    저장된 과거 warn에도 적용한다. 다른 서류(발급 인증서·감독자 포함)는 그대로다.
    """
    if os.environ.get("GLHAC_EDITION") == "preassess":
        """Ignore expiry-only extraction warnings on supplier halal certificates."""
        verification = (doc.get("fields") or {}).get("_verify") or {}
        if not _is_halal_cert(doc):
            return verification
        issues = verification.get("field_issues") or []
        remaining = [issue for issue in issues if not isinstance(issue, dict) or issue.get("field") != "expiry_date"]
        advisory = verification.get("advisory") or []
        retained_advisory = ([issue for issue in advisory if not isinstance(issue, dict) or issue.get("field") != "expiry_date"]
                             if isinstance(advisory, list) else advisory)
        if remaining == issues and retained_advisory == advisory:
            return verification
        verification = {**verification, "field_issues": remaining, "advisory": retained_advisory}
        if (not remaining and not retained_advisory and not verification.get("llm_error")
                and verification.get("source") == "llm" and verification.get("doc_type_ok") is True
                and verification.get("verdict") in ("ok", "warn", "fail")):
            verification.update(verdict="ok")
        return verification
    else:
        """공급사 인증서의 기간·AI 참고 의견과 실제 검산 오류를 구분한다.

        저장된 과거 warn에도 적용한다. 다른 서류(발급 인증서·감독자 포함)는 그대로다.
        """
        fields = doc.get("fields") or {}
        verification = fields.get("_verify") or {}
        if not _is_halal_cert(doc) or not verification:
            return verification
        date_fields = {"expiry_date", "expiration_date", "issue_date", "issued_date", "valid_from",
                       "valid_until", "valid_to", "validity", "validity_period", "expiry", "expiration"}

        def date_issue(item):
            return (isinstance(item, dict) and item.get("field") in date_fields
                    and item.get("code") not in ("partial_analysis", "partial_verification", "document_type_mismatch"))

        def positive_advisory(item):
            if isinstance(item, dict) and item.get("code") in (
                    "partial_analysis", "partial_verification", "document_type_mismatch"):
                return False
            message = str(item.get("issue") or "") if isinstance(item, dict) else str(item)
            # 긍정 단어를 포함한 부정 문장까지 버리지 않도록, 긍정 확인 문장 전체만 허용한다.
            ko = (r"(?:원문과\s*)?(?:(?:모든\s*)?(?:항목|값|필드|인증번호|발급기관)[이가은는]?\s*)?"
                  r"(?:원문과\s*)?(?:일치(?:합니다|한다|함)|동일(?:합니다|하다|함)|같(?:습니다|다))")
            en = (r"(?:(?:(?:all\s+)?(?:values|fields|items)|(?:the\s+)?(?:certificate\s+number|issuer))\s+)?"
                  r"(?:match(?:es)?|(?:are|is)\s+(?:identical|consistent))\s+(?:(?:with|to)\s+)?"
                  r"(?:the\s+)?(?:original|source)(?:\s+(?:document|text))?")
            ind = r"(?:(?:semua\s+)?(?:nilai|data)\s+)?sesuai\s+dengan\s+(?:dokumen|teks)\s+asli"
            return bool(re.fullmatch(r"(?:" + ko + "|" + en + "|" + ind + r")[.!。]?", message.strip(), re.I))

        issues = [item for item in verification.get("field_issues") or [] if not date_issue(item)]
        advisory = [item for item in verification.get("advisory") or [] if not date_issue(item)]
        # 값이 원문에 있어도 정지·위조·다른 품목 등의 부정 의견은 미검토 상태에서 차단한다.
        advisory = [item for item in advisory if not positive_advisory(item)]
        result = {**verification, "field_issues": issues, "advisory": advisory}
        filtered = (issues != (verification.get("field_issues") or [])
                    or advisory != (verification.get("advisory") or []))
        if (verification.get("verdict") in ("warn", "fail") and not issues and not advisory
                and not verification.get("llm_error") and verification.get("doc_type_ok") is not False
                and filtered):
            result["verdict"] = "ok"
        elif advisory or verification.get("doc_type_ok") is False:
            if result.get("verdict") not in ("fail", "unknown"):
                result["verdict"] = "warn"
        return result


def certificate_evidence_issues(doc, today=None, *, check_expiry=True, honor_review=True):
    """추출 필드의 존재와 증빙 적격성을 구분하는 공통 판정(승격·문서 안내)."""
    if os.environ.get("GLHAC_EDITION") == "preassess":
        """추출 필드의 존재와 증빙 적격성을 구분하는 공통 판정(승격·문서 안내)."""
        from .intake import certificate_invalid_marker, _deterministic_fields
        fields = doc.get("fields") or {}
        text = doc.get("text_full") or doc.get("text") or doc.get("text_excerpt") or ""
        # 번호는 전문의 명시 라벨로 확인하되 무효 표시는 모든 제공 문맥에서 찾는다.
        context = "\n".join(str(doc.get(k) or "") for k in ("text", "text_full", "text_excerpt"))
        issues = []
        if fields.get("_cert_not_valid") or certificate_invalid_marker(doc.get("filename"), context):
            issues.append("invalid_status")
        if fields.get("_counts_as_evidence") is False:
            issues.append("excluded")
        if fields.get("_ocr_error") or fields.get("_empty") or fields.get("_llm_error") or fields.get("_parse_error"):
            issues.append("unreadable")
        if doc.get("review_status") not in (None, "approved"):
            issues.append("unapproved")
        verification = evidence_verification(doc)
        if (verification.get("llm_error") or verification.get("verdict") in ("warn", "fail", "unknown")
                or verification.get("doc_type_ok") is False or verification.get("field_issues")):
            issues.append("verification")
        if _is_halal_cert(doc):
            labelled = _deterministic_fields("halal_certificate", text, explicit_only=True).get("cert_no")
            candidate = fields.get("cert_no") or labelled
            if (not isinstance(candidate, str) or not labelled
                    or normalize(candidate) != normalize(labelled)):
                issues.append("identifier")
        # Uploaded halal certificates are supplier evidence. Issued HalalCertificate
        # records and supervisor qualifications have separate expiry policies.
        if check_expiry and not _is_halal_cert(doc) and fields.get("expiry_date"):
            expiry = _expiry_of(doc)
            if expiry is None:
                issues.append("expiry_unknown")
            elif expiry < (today or date.today()):
                issues.append("expired")
        return issues
    else:
        """추출 필드의 존재와 증빙 적격성을 구분하는 공통 판정(승격·문서 안내)."""
        from .intake import certificate_invalid_marker, _deterministic_fields
        fields = doc.get("fields") or {}
        text = doc.get("text_full") or doc.get("text") or doc.get("text_excerpt") or ""
        # 번호는 전문의 명시 라벨로 확인하되 무효 표시는 모든 제공 문맥에서 찾는다.
        context = "\n".join(str(doc.get(k) or "") for k in ("text", "text_full", "text_excerpt"))
        issues = []
        if fields.get("_cert_not_valid") or certificate_invalid_marker(doc.get("filename"), context):
            issues.append("invalid_status")
        if fields.get("_counts_as_evidence") is False:
            issues.append("excluded")
        if fields.get("_ocr_error") or fields.get("_empty"):
            issues.append("unreadable")
        if doc.get("review_status") not in (None, "pending", "approved"):
            issues.append("unapproved")
        verification = evidence_verification(doc)
        if (fields.get("_llm_error") or verification.get("llm_error")
                or verification.get("verdict") in ("warn", "fail", "unknown")
                or verification.get("doc_type_ok") is False or verification.get("field_issues")):
            issues.append("verification")
        if _is_halal_cert(doc):
            deterministic = _deterministic_fields("halal_certificate", text, explicit_only=True)
            labelled = deterministic.get("cert_no")
            candidate = fields.get("cert_no") or labelled
            if (not isinstance(candidate, str) or not labelled
                    or normalize(candidate) != normalize(labelled)):
                issues.append("identifier")
            # AI 의견의 유무와 무관하게 원문의 발급기관 대조는 유지한다.
            issuer = fields.get("issuer")
            source_issuer = deterministic.get("issuer")
            if issuer:
                from .intake import _field_value_grounded
                if not _field_value_grounded("issuer", issuer, source_issuer or text):
                    issues.append("issuer")
        if check_expiry and not _is_halal_cert(doc) and fields.get("expiry_date"):
            expiry = _expiry_of(doc)
            if expiry is None:
                issues.append("expiry_unknown")
            elif expiry < (today or date.today()):
                issues.append("expired")
        if honor_review and _auditor_approved(doc):
            # 오디터의 공급사 인증서 승인은 경고보다 우선한다. 원본 경고는 수정하지 않는다.
            overridden = {"verification", "invalid_status", "identifier", "issuer"}
            if "invalid_status" in issues:
                overridden.add("excluded")  # 무효 표시로 자동 제외된 인증서도 승인 판단을 따른다.
            issues = [issue for issue in issues if issue not in overridden]
        return issues


def document_context_valid(doc):
    """번호 검증의 모든 호출자가 같은 부정 문맥·증빙 제외 조건을 사용한다."""
    if not isinstance(doc, dict) or not _is_halal_cert(doc):
        return False
    fields = doc.get("fields") or {}
    if not isinstance(fields, dict):
        return False
    # 공급사 할랄 인증서의 만료일은 증빙 적격성을 제한하지 않는다.
    return not certificate_evidence_issues(doc, check_expiry=False)


def _doc_numbers(docs):
    """할랄 인증서 문서에서 후보 번호를 모아 (정규화 번호, 문서) 쌍으로 돌려준다."""
    if os.environ.get("GLHAC_EDITION") == "preassess":
        """할랄 인증서 문서에서 후보 번호를 모아 (정규화 번호, 문서) 쌍으로 돌려준다."""
        from .intake import _deterministic_fields
        pairs = []
        for doc in docs or []:
            if not document_context_valid(doc):
                continue
            candidates = []
            fields = doc.get("fields") or {}
            if not isinstance(fields, dict):
                continue
            text = doc.get("text_full") or doc.get("text") or doc.get("text_excerpt") or ""
            labelled = _deterministic_fields("halal_certificate", str(text), explicit_only=True).get("cert_no")
            if not labelled:
                continue
            if isinstance(fields, dict):
                value = fields.get("cert_no")
                if value is not None and str(value).strip():
                    if isinstance(value, str) and normalize(value) == normalize(labelled):
                        candidates.append(value)
                elif labelled:
                    candidates.append(labelled)
            for candidate in candidates:
                n = normalize(candidate)
                if n:
                    pairs.append((n, doc))
        return pairs
    else:
        """할랄 인증서 문서에서 후보 번호를 모아 (정규화 번호, 문서) 쌍으로 돌려준다."""
        from .intake import _deterministic_fields
        pairs = []
        for doc in docs or []:
            if not document_context_valid(doc):
                continue
            candidates = []
            fields = doc.get("fields") or {}
            if not isinstance(fields, dict):
                continue
            text = doc.get("text_full") or doc.get("text") or doc.get("text_excerpt") or ""
            labelled = _deterministic_fields("halal_certificate", str(text), explicit_only=True).get("cert_no")
            approved = _auditor_approved(doc)
            if not labelled and not approved:
                continue
            if isinstance(fields, dict):
                value = fields.get("cert_no")
                if value is not None and str(value).strip():
                    if isinstance(value, str) and (approved or normalize(value) == normalize(labelled)):
                        candidates.append(value)
                elif labelled:
                    candidates.append(labelled)
            for candidate in candidates:
                n = normalize(candidate)
                if n:
                    pairs.append((n, doc))
        return pairs


def _expiry_of(doc):
    """문서의 유효기간을 date 로 읽는다. 실패하면 None."""
    if os.environ.get("GLHAC_EDITION") == "preassess":
        """문서의 유효기간을 date 로 읽는다. 실패하면 None."""
        if not isinstance(doc, dict):
            return None
        fields = doc.get("fields") or {}
        if not isinstance(fields, dict):
            return None
        raw = fields.get("expiry_date")
        if raw is None:
            return None
        text = str(raw).strip()
        if not text:
            return None
        for fmt in ("%Y-%m-%d", "%Y/%m/%d", "%d-%m-%Y"):
            try:
                return datetime.strptime(text, fmt).date()
            except ValueError:
                continue
        if os.environ.get("GLHAC_EDITION") == "preassess" and _is_halal_cert(doc):
            from .intake import _certificate_date
            if normalized := _certificate_date(text):
                return date.fromisoformat(normalized)
        return None
    else:
        """문서의 유효기간을 date 로 읽는다. 실패하면 None."""
        if not isinstance(doc, dict):
            return None
        fields = doc.get("fields") or {}
        if not isinstance(fields, dict):
            return None
        raw = fields.get("expiry_date")
        if raw is None:
            return None
        text = str(raw).strip()
        if not text:
            return None
        for fmt in ("%Y-%m-%d", "%Y/%m/%d", "%d-%m-%Y"):
            try:
                return datetime.strptime(text, fmt).date()
            except ValueError:
                continue
        return None


def verify(cert_no, docs=None, today=None):
    """공급사 인증번호의 형식·문서를 확인하고 만료일은 참고로 반환한다."""
    if today is None:
        today = date.today()
    n = normalize(cert_no)

    result = {"verdict": "ABSENT", "issuer": None, "normalized": n,
              "reason": "", "matched_document": None, "expiry": None}

    if not n:
        result["reason"] = "인증번호가 적혀 있지 않다"
        return result

    fmt = classify_format(n)
    result["issuer"] = fmt["issuer"]
    if not fmt["ok"]:
        result["verdict"] = "INVALID_FORMAT"
        result["reason"] = fmt["reason"]
        return result

    pairs = _doc_numbers(docs)
    if not pairs:
        result["verdict"] = "UNVERIFIED_NO_DOCUMENT"
        result["reason"] = "번호는 적혀 있으나 할랄 인증서 문서가 제출되지 않았다"
        return result

    matches = [doc for number, doc in pairs if number == n]
    if not matches:
        result["verdict"] = "MISMATCH"
        result["reason"] = "제출된 할랄 인증서의 번호와 일치하지 않는다"
        return result

    # 같은 번호라면 기간이 남은 사본을 우선 표시하되 만료/불명도 증빙으로 인정한다.
    matched = next((doc for doc in matches if (_expiry_of(doc) or date.min) >= today), matches[0])
    result["matched_document"] = matched
    expiry = _expiry_of(matched)
    result["expiry"] = expiry.isoformat() if expiry else None

    result["verdict"] = "VERIFIED"
    result["reason"] = "할랄 인증서 문서로 번호가 확인됐다"
    return result


def promotes(result):
    """VERIFIED 판정일 때만 mushbooh 원재료를 halal 로 올릴 수 있다."""
    return result.get("verdict") == "VERIFIED"


MODES = ("off", "format", "strict")


def may_promote(result, mode="off"):
    """인증 판정 결과를 승격 여부로 변환한다.

    off     기존 동작 — 번호가 있으면 승격한다(판정은 기록만).
    format  형식 불량(INVALID_FORMAT)만 차단한다. 발급기관을 식별할 수 없는 번호로는 올리지 않는다.
    strict  VERIFIED 만 승격한다(REQ-CERT-001 완전 적용).

    알 수 없는 mode 값은 의도적으로 "off" 로 떨어진다. 환경변수 오타가 인증 판정을
    조용히 바꾸면 안 되기 때문이다.
    """
    verdict = result.get("verdict")
    if mode == "strict":
        return verdict == "VERIFIED"
    if mode == "format":
        return verdict != "INVALID_FORMAT"
    return True
