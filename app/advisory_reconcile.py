"""Conservative, one-time reconciliation of structured AI value observations.

잔여 위험: 미등록 동의어 라벨(예 Certified by) 충돌은 감지하지 않음 — 옮겨진 의견은 삭제되지 않고 오디터 화면 접힌 칸에 남음
"""
import os
import re
import unicodedata

from . import screening


_LABELS = {
    "cert_no": (
        r"halal\s+certificate\s*(?:no\.?|number)", r"certificate\s*(?:no\.?|number)",
        r"cert\.?\s*no\.?", r"nomor\s+sertifikat", r"no\.?\s*sertifikat",
        r"인증\s*번호", r"인증서\s*번호",
    ),
    "issuer": (
        r"issuer", r"issued\s+by", r"penerbit", r"lembaga\s+penerbit",
        r"발급\s*기관", r"인증\s*기관",
    ),
    "company_name": (
        r"halal\s+company\s+name", r"company(?:\s*name)?", r"nama\s+perusahaan",
        r"perusahaan", r"업체명", r"회사명", r"상호",
    ),
    "scope": (
        r"products?(?:\s+name)?", r"produk", r"scope", r"ruang\s+lingkup",
        r"품목", r"제품명", r"인증\s*품목",
    ),
}
RECONCILE_FIELDS = tuple(_LABELS)
_LABEL_PREFIX = r"^\s*(?:[-•*·]|\d{1,2}[.)])?\s*"
_LABEL_PATTERNS = {
    field: re.compile(_LABEL_PREFIX + r"(?:" + "|".join(labels) + r")\s*[:：]\s*(.*?)\s*$")
    for field, labels in _LABELS.items()
}
# Broad occurrences can only veto confirmation, never supply its evidence.
# Count each non-overlapping label, including repeats on the same line. The
# alternatives consume compound labels once. Word fragments anywhere in the
# document count too, regardless of colons, line breaks or table separators.
_BROAD_LABEL_PATTERNS = {
    field: re.compile("(?:" + "|".join(labels) + r")")
    for field, labels in _LABELS.items()
}
_NEXT_LABELS = (
    "issuer", "issued by", "company", "company name", "certificate no",
    "certificate number", "halal certificate no", "product", "product name",
    "products", "scope", "source", "issue date", "date of issue", "expiry date",
    "expiration date", "valid until", "valid from", "status", "email", "e-mail",
    "address", "phone", "tel", "fax", "website", "nama perusahaan", "alamat",
    "nomor sertifikat", "produk", "tanggal terbit", "berlaku sampai",
    "발급기관", "인증기관", "업체명", "회사명", "상호", "인증번호", "인증서 번호",
    "품목", "제품명", "발급일", "만료일", "유효기간", "상태", "주소", "전화", "이메일",
)
_NEXT_LABEL_PATTERN = re.compile(
    _LABEL_PREFIX + r"(?:" + "|".join(re.escape(label) for label in _NEXT_LABELS)
    + r")\s*[:：]\s*\S.*$"
)
_HYPHENS = str.maketrans({char: "-" for char in "‐‑–—−"})
# Korean compounds have no reliable word boundary. Include modifiers and the
# whole label line, even if the short word 술 conservatively keeps a safe note.
_RESTRICTED_KOREAN = re.compile(
    r"돼지|돈육|돈지|돈피|돈골|돈혈|라드|포크|베이컨|알코올|알콜|에탄올|주정|술|"
    r"소주|와인|맥주|청주|미림|막걸리|양주|사케|약주|탁주|럼주|위스키|주류|삼겹살"
)
_RESTRICTED_WORDS = re.compile(
    # Only the exact homonym pigment retains its existing fallback exemption;
    # pigskin and other compounds remain restricted. Ham is not always pork.
    r"\b(?:pork\w*|pig(?!ment\b)\w*|porc\w*|swine|hog\w*|lard\w*|bacon|babi\w*|"
    r"alcohol\w*|alkohol\w*|ethanol\w*|etanol\w*|wine\w*|beer\w*|liquor|rum|vodka|"
    r"whisk(?:e)?y|sake|mirin|khamr|brandy|gin|champagne|arak|tuak|brem|khamar|"
    r"liqueur|cider|soju|makgeolli|cognac|tequila|ale|lager|ang\s+ciu|prosciutto|"
    r"non(?:pork|alcohol)\w*|bioethanol\w*)\b",
    re.I,
)
# Additional vetoes beyond intake.certificate_invalid_marker. All three
# scopes (document, evidence line, extracted value) use _has_unsafe_status.
# Do not match bare "no"/"not", expiry-date labels, or the .invalid test domain.
_UNSAFE_STATUS = re.compile(
    r"exclud\w*|non[-\s]?halal|haram|revok\w*|suspend\w*|expired|invalidat\w*|"
    r"withdrawn|terminated|rejected|forged|fake|unverified|uncertified|no\s+longer|"
    r"except\b|dicabut|dibekukan|batal\w*|ditolak|ditangguhkan|kadaluarsa|kedaluwarsa|palsu|"
    r"cancel\w*|void\w*|forgery|withdrawal|counterfeit|tampered|pending|unapproved|"
    r"\b(?:sample|tidak|bukan)\b|not[\s-]+certified|"
    r"\b(?:not\s+(?:halal|covered|approved)|out\s+of\s+scope|inactive|lapsed|provisional|"
    r"disqualified|belum\s+(?:disetujui|aktif|berlaku)|nonaktif|dikecualikan|berakhir|"
    r"dihentikan|dilarang|sementara|draf|najis)\b|"
    r"비할랄|하람|제외|정지|철회|반려|위조|미인증|만료(?!일)|변조|가짜|실효|해지|미승인|임시",
    re.I,
)
# Check literal invalid before folding dots so the .invalid fixture domain
# cannot turn into a standalone status marker in the veto-only copy.
_LITERAL_INVALID_STATUS = re.compile(r"(?<![\w.])invalid\b", re.I)
_BLANK_VALUES = frozenset({
    "", "n/a", "na", "n.a.", "-", "tbd", "tba", "none", "null", "unknown",
    "pending", "nil", "없음", "미정", "해당없음", "미기재", "kosong", "tidak ada", "belum ada",
})
_ATTACHMENT_REFERENCE = re.compile(
    r"\b(?:see\s+attach(?:ed|ment)|lihat\s+lampiran|refer\s+to\s+annex)\b|별첨|첨부\s*참조"
)
_LEGAL_FORM_ONLY = re.compile(
    r"(?:(?:pt|cv|ltd|co|inc|llc|corp|주식회사|\(주\))(?:[\s.,]+|$))+"
)


def _is_blank_value(value):
    return (value in _BLANK_VALUES or bool(_ATTACHMENT_REFERENCE.search(value))
            or bool(_LEGAL_FORM_ONLY.fullmatch(value)))


def _normalise(value):
    # Never join lines or compatibility-fold identifiers (e.g. 10² into 102).
    value = unicodedata.normalize("NFC", value)
    # Full casefold also expands compatibility ligatures, even without NFKC.
    value = "".join(char.lower() if unicodedata.decomposition(char).startswith("<")
                    else char.casefold() for char in value)
    return re.sub(r"[^\S\r\n]+", " ", value.translate(_HYPHENS)).strip()


def _has_unsafe_status(text):
    from .intake import certificate_invalid_marker

    text = _normalise(text).replace("_", " ")
    if _LITERAL_INVALID_STATUS.search(text):
        return True
    # Reuse the existing classifier unchanged. Its whole-line exceptions for
    # history/conditions are appropriate for classification, but cannot clear a
    # reconciliation veto. Certificate-labelled word/pair fragments expose its
    # one- and two-word markers anywhere, without copying the marker pattern.
    # Separator folding is veto-only: never use this copy as match evidence.
    separated = re.sub(r"[\s_.-]+", " ", text)
    for candidate in dict.fromkeys((text, separated)):
        if _UNSAFE_STATUS.search(candidate):
            return True
        words = candidate.split()
        for index, word in enumerate(words):
            for fragment in (word, " ".join(words[index:index + 2])):
                if certificate_invalid_marker("", "Certificate: " + fragment):
                    return True
    return False


def line_has_restricted(line):
    """Use the pre-assessment ontology criterion plus conservative literal words."""
    from .material_tiers import is_preassessment_restricted

    if not isinstance(line, str):
        return True
    try:
        # scan_text does not load its own ontology: an empty scan is otherwise
        # indistinguishable from a safe line before application startup.
        if not screening._CACHE.get("by_alias"):
            from .db import SessionLocal

            with SessionLocal() as db:
                screening.load_ontology(db)
            if not screening._CACHE.get("by_alias"):
                return True
        literal_line = unicodedata.normalize("NFC", line).replace("_", " ")
        korean_line = re.sub(r"(?<=[가-힣])\s+(?=[가-힣])", "", literal_line)
        if _RESTRICTED_KOREAN.search(korean_line) or _RESTRICTED_WORDS.search(literal_line):
            return True
        return any(is_preassessment_restricted(uid, item.category, item.default_status)
                   for uid, item in dict(screening.scan_text(line)).items())
    except Exception:
        # An unavailable/malformed scanner cannot establish a safe label match.
        return True


def _company_key(value):
    # Inputs are already NFC-normalised. The shared company_key uses NFKC,
    # which would erase meaningful fullwidth/compatibility differences here.
    name = re.sub(r"주\s*식\s*회\s*사|유\s*한\s*(?:책\s*임\s*)?회\s*사", " ", value)
    name = re.sub(r"\bco(?:mpany)?[.,\s]+(?:ltd|limited)\b\.?", " ", name)
    name = re.sub(r"\b(?:p[.\s]*t|c[.\s]*v|tbk|inc|incorporated|limited|ltd)\b\.?", " ", name)
    name = re.sub(r"\bco[.,]?\s*$", " ", name)
    # Preserve compatibility symbols such as ㈜ as well as fullwidth letters;
    # treating every non-word character as punctuation would erase them.
    return "".join(char for char in name if char.isalnum()
                   or unicodedata.decomposition(char).startswith("<"))


def _value_matches(field, value, rest):
    if rest == value:
        return True
    if field == "company_name":
        # Only letters/digits, Korean, whitespace, dots and commas can use the
        # key path. Other symbols on either side require the exact path above.
        if not re.fullmatch(r"[a-z0-9가-힣\s.,]+", value + rest):
            return False
        key = _company_key(value)
        return bool(key and key == _company_key(rest))
    return False


def label_confirmed(field, value, text):
    """Return an unambiguous matching label's original line, never AI prose."""
    if (not isinstance(field, str) or field not in _LABEL_PATTERNS
            or not isinstance(text, str) or not text.strip()):
        return False, None
    values = value if isinstance(value, list) else [value]
    # Each list element needs its own label line, but the ambiguity rule permits
    # only one strict label per field. Reusing one line for duplicates is unsafe.
    if len(values) != 1 or any(not isinstance(item, str) or not item.strip()
                              or len(item.splitlines()) != 1 for item in values):
        return False, None
    values = [_normalise(item) for item in values]
    if _is_blank_value(values[0]):
        return False, None
    labels = []
    lines = text.splitlines()
    normalised_lines = [_normalise(line) for line in lines]
    broad_count = sum(1 for _ in _BROAD_LABEL_PATTERNS[field].finditer("\n".join(normalised_lines)))
    for index, line in enumerate(normalised_lines):
        match = _LABEL_PATTERNS[field].fullmatch(line)
        if match:
            labels.append((index, match[1]))
    if len(labels) != 1 or broad_count != 1:
        return False, None
    index, rest = labels[0]
    if _is_blank_value(rest):
        return False, None
    if any(_has_unsafe_status(candidate)
           for candidate in (normalised_lines[index], values[0])):
        return False, None
    # Blank lines never end a wrapped value. Only a strict label from the closed
    # certificate vocabulary can establish where the confirmed value ends.
    following = next((line for line in normalised_lines[index + 1:] if line), "")
    if following and not _NEXT_LABEL_PATTERN.fullmatch(following):
        return False, None
    if line_has_restricted(lines[index]):
        return False, None
    if not _value_matches(field, values[0], rest):
        return False, None
    return True, lines[index]


def _document_has_restricted(text):
    lines = text.splitlines()
    if any(line_has_restricted(line) for line in lines):
        return True
    # Adjacent lines can split a multiword alias (minuman\nkeras, ang\nciu).
    # Joining is only a risk veto, never evidence for confirming a value.
    if any(line_has_restricted(first + " " + second)
           for first, second in zip(lines, lines[1:])):
        return True
    # PDF word wrapping can split a risk token (por-\ncine). Joining is only
    # allowed to veto a document, never to supply label/value match evidence.
    unwrapped = re.sub(r"(?<=\w)[-‐‑–—−\u00ad][ \t]*(?:\r\n|[\r\n])[ \t]*(?=\w)", "", text)
    return unwrapped != text and line_has_restricted(unwrapped)


def confirmable_fields(doc_type, text, fields, *, include_shadow=False):
    """Return field -> original evidence only when every confirmation gate passes.

    Shadow candidates are available solely for reconciliation's dry-run log;
    prompt callers use the default, which never suppresses observations in shadow.
    """
    mode = os.environ.get("GLHAC_ADVISORY_RECONCILE", "on").strip().lower()
    if (mode != "on" and not (include_shadow and mode == "shadow")
            or doc_type != "halal_certificate" or not isinstance(fields, dict)
            or not isinstance(text, str) or not text.strip()):
        return {}
    # Both document vetoes cover the full source, including unrelated fields.
    if _document_has_restricted(text) or _has_unsafe_status(text):
        return {}
    confirmed = {}
    for field in RECONCILE_FIELDS:
        if field in fields:
            matches, line = label_confirmed(field, fields[field], text)
            if matches:
                confirmed[field] = line
    return confirmed


def reconcile(doc_type, text, fields, result):
    """Partition new-contract AI value notes without changing stored inputs."""
    mode = os.environ.get("GLHAC_ADVISORY_RECONCILE", "on").strip().lower()
    if (mode not in ("on", "shadow") or doc_type != "halal_certificate"
            or not isinstance(text, str) or not text.strip()
            or not isinstance(fields, dict) or not isinstance(result, dict)
            or not isinstance(result.get("advisory"), list)
            or not isinstance(result.get("superseded", []), list)):
        return result
    confirmed = confirmable_fields(doc_type, text, fields, include_shadow=True)
    if not confirmed:
        return {**result, "_reconcile_shadow": []} if mode == "shadow" else result
    kept, moved, shadow = [], [], []
    for index, item in enumerate(result["advisory"]):
        field = item.get("field") if isinstance(item, dict) else None
        if (not isinstance(item, dict) or "code" in item
                or item.get("ai_code") not in ("value_mismatch", "value_missing")
                or not isinstance(field, str) or field not in RECONCILE_FIELDS
                or field not in fields):
            kept.append(item)
            continue
        if field not in confirmed:
            kept.append(item)
            continue
        line = confirmed[field]
        moved.append({**item, "superseded_by": "rule_label_match", "rule_evidence": line[:200]})
        shadow.append({"index": index, "reason": "rule_label_match"})
    if mode == "shadow":
        return {**result, "_reconcile_shadow": shadow}
    if not moved:
        return result
    updated = {**result, "advisory": kept, "superseded": [*result.get("superseded", []), *moved]}
    if (updated.get("verdict") == "warn" and not kept and not updated.get("field_issues")
            and not updated.get("llm_error") and updated.get("doc_type_ok") is not False
            and not updated.get("failures")):
        updated["verdict"] = "ok"
    return updated
