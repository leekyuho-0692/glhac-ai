"""Staff-only report mail and durable per-draft delivery journal (edition only)."""
import hashlib
import json
import os
import re
from datetime import datetime, timedelta, timezone
from html import escape
from html.parser import HTMLParser
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from fastapi import HTTPException
from sqlalchemy import literal_column

from . import preassess_cases, preassess_mail as mail


def _pe():
    from .routers import preassess_edition
    return preassess_edition


CELL_LIMIT = 320
FIELD_LIMIT = 5
_FIELD_LABELS = {
    "city": ("도시", "City", "Kota"), "country": ("국가", "Country", "Negara"),
    "zip": ("우편번호", "Postal code", "Kode pos"), "province": ("지역", "Province", "Provinsi"),
    "business_type": ("업종", "Business type", "Jenis usaha"),
    "corporate_reg_no": ("법인등록번호", "Corporate registration", "Nomor badan usaha"),
    "establishment_date": ("설립일", "Established date", "Tanggal pendirian"),
    "total_employee": ("직원 수", "Employees", "Jumlah karyawan"),
    "application_type": ("신청 유형", "Application type", "Jenis permohonan"),
    "marketing_type": ("판매 유형", "Marketing type", "Jenis pemasaran"),
    "product_type": ("제품 유형", "Product type", "Jenis produk"),
    "production_capacity": ("생산 능력", "Production capacity", "Kapasitas produksi"),
    "registration_status": ("등록 상태", "Registration status", "Status pendaftaran"),
    "registration_type": ("등록 유형", "Registration type", "Jenis pendaftaran"),
    "si_halal": ("할랄 등록 정보", "Halal registration", "Pendaftaran halal"),
    "cp_name": ("연락 담당자", "Contact name", "Nama kontak"),
    "cp_title": ("연락 담당자 직책", "Contact title", "Jabatan kontak"),
    "cp_email": ("연락 담당자 이메일", "Contact email", "Email kontak"),
    "cp_phone": ("연락 담당자 전화번호", "Contact phone", "Telepon kontak"),
    "pic_name": ("업무 담당자", "Person in charge", "Penanggung jawab"),
    "pic_title": ("업무 담당자 직책", "Person in charge title", "Jabatan penanggung jawab"),
    "pic_email": ("업무 담당자 이메일", "Person in charge email", "Email penanggung jawab"),
    "pic_phone": ("업무 담당자 전화번호", "Person in charge phone", "Telepon penanggung jawab"),
    "process_steps": ("제조 공정", "Process steps", "Tahapan proses"),
    "cert_no": ("인증서 번호", "Certificate number", "Nomor sertifikat"),
    "expiry_date": ("유효기간", "Expiry date", "Masa berlaku"),
    "issuer": ("발급기관", "Issuer", "Penerbit"), "scope": ("인증 범위", "Scope", "Ruang lingkup"),
    "material_names": ("원재료명", "Material names", "Nama bahan"),
    "product_names": ("제품명", "Product names", "Nama produk"),
    "manufacturer": ("제조사", "Manufacturer", "Produsen"), "supplier": ("공급사", "Supplier", "Pemasok"),
    "document": ("서류 내용", "Document contents", "Isi dokumen"),
    "doc_type": ("서류 유형", "Document type", "Jenis dokumen"),
    "lot_no": ("제조번호", "Lot number", "Nomor lot"),
    "measurements": ("측정값", "Measurements", "Hasil pengukuran"),
    "ethanol_pct": ("에탄올 함량", "Ethanol content", "Kadar etanol"),
    "lead_ppm": ("납 함량", "Lead content", "Kadar timbal"),
    "arsenic_ppm": ("비소 함량", "Arsenic content", "Kadar arsenik"),
    "cadmium_ppm": ("카드뮴 함량", "Cadmium content", "Kadar kadmium"),
    "pork_dna": ("돼지 DNA", "Porcine DNA", "DNA babi"),
}


def _cell(value):
    value = str(value)
    return value if len(value) <= CELL_LIMIT else value[:CELL_LIMIT - 1] + "…"


def _field_label(key, lang, tr):
    key = key.removeprefix("measurements.")
    key = {"company_name_ko": "company_name", "company_name_en": "company_name",
           "responsible_person_en": "responsible_person", "address_en": "address",
           "factory_city": "city", "factory_province": "province", "business_reg_no": "nib",
           "certificate_no": "cert_no", "ingredients": "material_names"}.get(key, key)
    return tr.get("intake_field_" + key) or _FIELD_LABELS.get(key, ("기타 항목", "Other field", "Kolom lainnya"))[
        ("ko", "en", "id").index(lang)]


def _fields_text(fields, lang, tr):
    labels = [_field_label(key, lang, tr) for key in fields]
    value = ", ".join(labels[:FIELD_LIMIT])
    if len(labels) > FIELD_LIMIT:
        value += " " + tr["reviewer_fields_more"].format(count=len(labels) - FIELD_LIMIT)
    return value


def priority_table(draft, lang, tr):
    """Group by file and reason; translate stored fields without exposing codes."""
    groups = {}
    for row in preassess_cases.priority_rows(draft):
        code = row.get("code", "")
        text = (row.get("text_by_lang") or {}).get(lang) or row.get("text", "")
        if row.get("review_restrictions"):
            text = " · ".join(filter(None, [text, row.get("name"), *(row.get("evidence") or [])]))
        conflicts = row.get("conflicts", []) if code == "OWNERSHIP_MISMATCH" else []
        if code == "OWNERSHIP_MISMATCH" and not conflicts:
            # Older snapshots may contain only the rendered field/reason pairs.
            conflicts = [{"field": field, "reason": reason} for field, reason in
                         re.findall(r"([a-z][a-z0-9_.]*)\s*:\s*([A-Za-z][A-Za-z0-9_]*)", row.get("text", ""))]
        entries = [(c.get("code") or c.get("reason") or code, c) for c in conflicts] or [(code, None)]
        for reason, conflict in entries:
            key = (row.get("document_id") or row.get("filename"), reason)
            group = groups.setdefault(key, {"filename": row.get("filename") or "—", "reason": reason,
                "ownership": code == "OWNERSHIP_MISMATCH", "fields": {}, "owners": {}, "texts": []})
            if conflict:
                field = conflict.get("field") or "document"
                group["fields"][(conflict.get("scope"), conflict.get("facility_id"), field)] = field
                owner = conflict.get("used_by") or conflict.get("used_case_id")
                if owner:
                    group["owners"][conflict.get("used_case_id") or owner] = str(owner)
            elif code in ("VERIFY_WARN", "VERIFY_FAILED", "FIELDS_MISSING"):
                raw = (row.get("params") or {}).get("fields")
                if not raw:
                    raw = " ".join(re.findall(r"\(([^()]*)\)", row.get("text", "")))
                for part in re.split(r"[,;/]", raw or ""):
                    field = part.split(":", 1)[0].strip()
                    if re.fullmatch(r"[a-z][a-z0-9_.]*", field):
                        group["fields"][field] = field
            if text and text not in group["texts"]:
                group["texts"].append(text)
    rows = []
    for group in groups.values():
        fields = list(group["fields"].values())
        reason = group["reason"]
        key = {"ownership_unconfirmed": "reviewer_ownership", "value_not_in_text": "reviewer_source_check",
               "VERIFY_WARN": "reviewer_verify_check", "VERIFY_FAILED": "reviewer_verify_failed",
               "FIELDS_MISSING": "reviewer_fields_missing"}.get(reason)
        if reason == "NIB_ALREADY_USED":
            owners = list(group["owners"].values())
            owner = ", ".join(_cell(value)[:80] for value in owners[:3]) or tr["reviewer_other_case"]
            if len(owners) > 3:
                owner += " " + tr["intake_mail_more"].format(count=len(owners) - 3)
            summary = tr["reviewer_nib_used"].format(cases=owner)
        elif key or group["ownership"]:
            summary = tr[key or "reviewer_identity_check"].format(count=len(fields))
        else:
            summary = " / ".join(group["texts"]) or tr["reviewer_verify_check"]
        if fields:
            summary += " (" + _fields_text(fields, lang, tr) + ")"
        rows.append((_cell(group["filename"]), _cell(summary)))
    return rows


def render(case_id, company, draft, lang, *, at):
    """Bounded HTML tables and a plain alternative; no external resources."""
    pe = _pe()
    lang = pe._intake_lang(lang)
    tr = pe._dictionary()[lang]
    check = draft.get("intake_checks", {}).get(lang) or {}
    agency = (os.environ.get("GLHAC_PE_ORG_NAME") or "").strip() or "Halal Pre-Assessment"
    view = mail.prepare(case_id, {**check, "lang": lang}, tr, pe._doc_labels(lang), agency=agency,
                        checked_at=pe._report_time(at)[1], public_url=os.environ.get("GLHAC_PE_PUBLIC_URL", ""))
    company = company if not pe.company_name_pending(company) else case_id
    recommendation = draft.get("recommendation", "supplement")
    label = tr.get(draft.get("recommendation_key") or recommendation, tr["supplement"])
    section = draft.get("sections", {}).get("materials", {})
    risk_keywords = section.get("risk_keywords") or []
    materials = section.get("materials", []) + section.get("confirmation_needed", [])
    priorities = preassess_cases.priority_rows(draft)
    priority_rows = priority_table(draft, lang, tr)
    metrics = view["metrics"] + [(tr["reviewer_material_rows"], len(materials)),
        (tr["needs_confirmation"], sum(bool(r.get("needs_confirmation")) for r in materials) + len(section.get("suspect_candidates", []))),
        (tr["reviewer_priority"], len(priority_rows)),
        (tr["reviewer_risk_signals"], len(risk_keywords) + sum(bool(r.get("blocked")) for r in materials) +
         sum(r.get("code") == "HALAL_MEASUREMENT_SUSPECTED_FAIL" for r in priorities))]
    tables = []
    tables.append((tr["reviewer_priority"], [tr["intake_mail_filename"], tr["reason"]],
                   priority_rows))
    actions = []
    for action in view["actions"]:
        description = action["description"]
        if action["rows"]:
            description += "\n" + "\n".join(" / ".join(row) for row in action["rows"])
        if action["more"]:
            description += "\n" + action["more"]
        actions.append((action["label"], description))
    tables.append((tr["intake_mail_actions"], [tr["intake_mail_category"], tr["intake_mail_detail"]], actions))
    groups = section.get("material_groups", [])
    group_rows = [(tr.get("material_group_" + g.get("key", ""), tr["other"]), len(g.get("rows", []))) for g in groups]
    tables.append((tr["reviewer_material_groups"], [tr["intake_mail_category"], tr["reviewer_count"]], group_rows))
    relevant = [r for r in materials if r.get("needs_confirmation") or r.get("certificate_review_required")
                or r.get("blocked") or r.get("preassessment_verdict") == "supplement" or r.get("review_restrictions")]
    tables.append((tr["intake_mail_materials"], [tr["intake_mail_material"], tr["intake_mail_makers"], tr["qc_judgment"],
                                              tr["material_evidence_tier"], tr["reason"]],
        [(r.get("name") or r.get("value", ""), mail._makers(r) or "—",
          tr.get("preassessment_" + (r.get("preassessment_verdict") or ""), "—"),
          tr.get("material_evidence_" + r.get("evidence_tier", ""), "—"),
          " / ".join([*([tr["processing_aid_alcohol_review"]] if r.get("review_restrictions") else []),
                      *(tr.get("risk_" + k, k) for k in r.get("risk_reasons", []))]) or tr["needs_confirmation"])
         for r in relevant]))
    keyword_rows = []
    for finding in risk_keywords:
        if not isinstance(finding, dict):  # Legacy drafts stored keyword strings.
            finding = {"name": str(finding or "")}
        evidence = finding.get("evidence") or []
        if not isinstance(evidence, list):
            evidence = [evidence]
        keyword_rows.append((finding.get("name") or finding.get("uid") or "—",
            finding.get("filename") or "—",
            " / ".join([*([tr["processing_aid_alcohol_review"]] if finding.get("review_restrictions") else []),
                        tr.get("keyword_" + (finding.get("disposition") or ""), "—")]),
            "\n".join(str(value) for value in evidence)))
    if keyword_rows:
        tables.append((tr["risk_keywords"], [tr["intake_mail_material"], tr["intake_mail_filename"],
                                            tr["status"], tr["intake_mail_detail"]], keyword_rows))
    documents = check.get("documents", [])
    counts = {}
    for doc in documents:
        key = doc.get("status", "unrecognized")
        counts[key] = counts.get(key, 0) + 1
    tables.append((tr["reviewer_document_counts"], [tr["status"], tr["reviewer_count"]],
                   [(tr.get("intake_doc_" + k, tr["other"]), n) for k, n in counts.items()]))
    problems = [d for d in documents if d.get("status") not in ("recognized", "duplicate", "attached") or d.get("identity_check")]
    tables.append((tr["reviewer_problem_documents"], [tr["intake_mail_filename"], tr["status"]],
        [(d.get("filename", ""), tr["nib_check_required"] if d.get("identity_check") else
          tr.get("intake_doc_" + d.get("status", ""), tr["other"])) for d in problems]))
    tables.append((tr["reviewer_risk_context"], [tr["intake_mail_category"], tr["reviewer_count"]],
        [(tr[key], len(section.get(key) or [])) for key in ("risk_keywords", "negative_declarations", "context_exclusions")]))
    subject = tr["reviewer_mail_subject"].format(company=" ".join(str(company).splitlines()), recommendation=label)
    lines = [agency, tr["reviewer_mail_title"], str(company), view["case"], view["time"],
             tr["recommendation"] + ": " + label, " | ".join(f"{k}: {n}" for k, n in metrics)]
    palette = {"ready": ("#e7f5ed", "#14532d"), "reject": ("#fee2e2", "#991b1b")}.get(recommendation, ("#fff1dc", "#7c3600"))
    summary = (f'<div style="padding:16px;background-color:{palette[0]};color:{palette[1]};font-weight:700;">'
               + mail._e(tr["recommendation"] + ": " + label) + "</div>" +
               mail._table([tr["item"], tr["reviewer_count"]], metrics))
    if draft.get("recommendation_key"):
        lines.append(tr["preassessment_evidence_hint"])
        summary += mail._paragraph(tr["preassessment_evidence_hint"])
    sections = [mail._section(tr["intake_mail_summary"], summary)]
    for title, headers, rows in tables:
        shown = [tuple(_cell(value) for value in row) for row in rows[:mail.ROW_LIMIT]]
        more = mail._more(len(rows) - len(shown), tr)
        lines += ["", title, " | ".join(headers), *[" | ".join(str(x) for x in row) for row in shown]]
        if not rows:
            lines.append(tr["intake_none"])
        if more:
            lines.append(more)
        content = mail._table(headers, shown) if shown else mail._paragraph(tr["intake_none"])
        if title == tr["intake_mail_actions"] and view["actions_more"]:
            more = view["actions_more"]
            lines.append(more)
        sections.append(mail._section(title, content + mail._paragraph(more)))
    url = view["url"]
    if url:
        parsed = urlsplit(url)
        query = [(k, v) for k, v in parse_qsl(parsed.query) if k != "case"] + [("case", str(case_id))]
        url = urlunsplit((parsed.scheme, parsed.netloc, parsed.path, urlencode(query), ""))
        lines += ["", tr["reviewer_portal"] + ": " + url]
        sections.append(mail._section(tr["reviewer_portal"],
            f'<a href="{mail._e(url)}" style="display:inline-block;padding:12px 18px;background-color:#153b5b;color:#fff;text-decoration:underline;">{mail._e(tr["reviewer_portal"])}</a>'))
    lines += ["", tr["draft_hint"]]
    markup = (f'<!doctype html><html lang="{mail._e(lang)}"><head><meta charset="utf-8">'
        '<meta name="viewport" content="width=device-width,initial-scale=1">'
        f'<title>{mail._e(tr["reviewer_mail_title"])}</title></head>'
        f'<body style="margin:0;padding:20px 8px;background-color:#e9eef3;color:#1f2937;font:14px {mail._FONT};line-height:1.6;">'
        '<table role="presentation" width="100%" align="center" cellpadding="0" cellspacing="0" style="max-width:720px;border-collapse:collapse;background-color:#fff;">'
        '<tr><td style="padding:24px 20px;background-color:#153b5b;color:#fff;overflow-wrap:anywhere;">'
        + "".join(f'<p style="margin:6px 0;">{mail._e(value)}</p>' for value in
                  (agency, tr["reviewer_mail_title"], company, view["case"], view["time"]))
        + "</td></tr>" + "".join(sections) + mail._section(tr["ai_draft"], mail._paragraph(tr["draft_hint"]))
        + "</table></body></html>")
    return subject, "\n".join(lines), markup


class _PDFHTML(HTMLParser):
    """Flatten only the email's layout table so sections can cross PDF pages."""

    def __init__(self, markup):
        super().__init__()
        self.parts, self.tables, self.wrapped = [], [], []
        self.text_depth = 0
        self.lang = "ko"
        self.feed(markup)
        self.close()

    def handle_starttag(self, tag, attrs):
        source_tag = tag
        if tag in ("td", "th", "p"):
            self.text_depth += 1
        attrs = dict(attrs)
        if tag == "html":
            self.lang = attrs.get("lang", "ko")
        if tag == "body":
            attrs["style"] = "margin:0;padding:0;color:#1f2937;font-family:sans-serif;font-size:10pt;line-height:1.5;"
        if tag == "table":
            self.tables.append(attrs.get("role") == "presentation")
            if self.tables[-1]:
                attrs = {"style": "background-color:#fff;"}
        if self.tables and self.tables[-1] and tag in ("table", "thead", "tbody", "tr", "td"):
            tag = "div"
        if "style" in attrs:
            # Story treats CSS pixels as points; preserve the email's 96-dpi scale.
            attrs["style"] = re.sub(r"([\d.]+)px\b", lambda m: f"{float(m[1]) * .75:g}pt", attrs["style"])
        padding = None
        if "background-color" in attrs.get("style", ""):
            padding = re.search(r"\bpadding:([^;]+)", attrs["style"])
            if padding:
                # MuPDF repeats coloured padding on later pages (PyMuPDF #5110).
                # An uncoloured inner block keeps the spacing without the artefact.
                attrs["style"] = re.sub(r"\bpadding:[^;]+", "padding:0", attrs["style"])
        self.parts.append("<" + tag + "".join(
            f' {key}="{escape(value, quote=True)}"' for key, value in attrs.items() if value is not None) + ">")
        if source_tag not in ("meta", "br", "hr", "img", "link", "input"):
            self.wrapped.append(bool(padding))
        if padding:
            self.parts.append(f'<div style="padding:{escape(padding[1], quote=True)};">')

    def handle_endtag(self, tag):
        if tag in ("td", "th", "p"):
            self.text_depth -= 1
        if self.wrapped.pop():
            self.parts.append("</div>")
        output = "div" if self.tables and self.tables[-1] and tag in ("table", "thead", "tbody", "tr", "td") else tag
        if tag == "table":
            self.tables.pop()
        self.parts.append(f"</{output}>")

    def handle_data(self, data):
        text = escape(data)
        if self.text_depth:
            # Story collapses newlines even with the email's white-space:pre-line.
            text = text.replace("\n", "<br>")
        self.parts.append(text)


def render_pdf(markup, *, title, document_no, digest, draft=True):
    """Render the mail body as paginated, searchable and deterministic A4 PDF."""
    import fitz

    # Direct callers must also supply hexadecimal metadata and trailer IDs.
    if not re.fullmatch(r"[0-9a-fA-F]{32,}", digest):
        digest = hashlib.sha256(digest.encode()).hexdigest()
    html = _PDFHTML(markup)
    tr = _pe()._dictionary()[_pe()._intake_lang(html.lang)]
    page_rect = fitz.paper_rect("a4")
    content_rect = page_rect + (36, 36, -36, -36)
    # Story supports only a subset of email CSS. Explicit cell borders and
    # spacing preserve the report tables without keeping an unsplittable shell.
    css = """
        table { width:100%; border-collapse:collapse; border-spacing:0; }
        th, td { border:0.5pt solid #dce3eb; padding:7.5pt 6pt; vertical-align:top; }
        th { background-color:#edf2f7; text-align:left; }
        h2, thead, thead tr { page-break-after:avoid; }
    """
    story = fitz.Story("".join(html.parts), user_css=css)
    with story.write_with_links(lambda *_: (page_rect, content_rect, None)) as document:
        fontbuffer = fitz.Font("korea").buffer
        for number, page in enumerate(document, 1):
            page.insert_font(fontname="pe-korea", fontbuffer=fontbuffer)
            page.insert_text((36, page.rect.height - 19), tr["document_no"] + ": " + document_no,
                             fontname="pe-korea", fontsize=8, color=(.38, .43, .48))
            page.insert_textbox(fitz.Rect(page.rect.width - 110, page.rect.height - 28,
                                         page.rect.width - 36, page.rect.height - 12),
                                f"{number} / {len(document)}", fontsize=8, align=fitz.TEXT_ALIGN_RIGHT,
                                color=(.38, .43, .48))
            if draft:
                point = fitz.Point(95, page.rect.height / 2)
                page.insert_text(point, "초안 / DRAFT", fontname="pe-korea", fontsize=48,
                                 color=(.7, .2, .2), fill_opacity=.18, morph=(point, fitz.Matrix(30)))
        document.set_metadata({"title": title, "subject": document_no, "keywords": "sha256:" + digest,
                               "creationDate": "", "modDate": ""})
        document.xref_set_key(-1, "ID", f"[<{digest[:32]}> <{digest[:32]}>]")
        return document.tobytes(garbage=4, deflate=True, no_new_id=True)


def _events(db, case_id):
    model = _pe()._m.models.WorkflowEvent
    query = db.query(model).filter_by(case_id=case_id, action="pe.reviewer_report")
    tie = literal_column("workflow_event.rowid") if db.get_bind().dialect.name == "sqlite" else model.event_id
    rows = query.order_by(model.created_at, tie).all()
    return sorted(rows, key=lambda e: ((e.payload or {}).get("notice_seq", 0), e.created_at))


def _current(db, case_id, draft_id):
    return next((e for e in reversed(_events(db, case_id)) if (e.payload or {}).get("pe_draft_id") == draft_id), None)


def _record(db, c, payload, actor):
    pe = _pe()
    seq = max([0, *[(e.payload or {}).get("notice_seq", 0) for e in _events(db, c.case_id)]]) + 1
    return pe._m.sm.record_event(db, c, c.status, c.status, "pe.reviewer_report", "system", actor,
                                {**payload, "notice_seq": seq})


def queue(db, c, draft, reviewer, actor, *, manual=False):
    old = _current(db, c.case_id, draft.event_id)
    if old and not manual:
        return
    payload = {"status": "queued", "pe_draft_id": draft.event_id, "reviewer_id": reviewer.user_id if reviewer else None,
               "lang": _pe()._intake_lang(), "attempts": 0, "delivery_id": _pe()._m.models.uid()}
    _record(db, c, payload, actor)


def recipients(db, reviewer):
    """보고서를 받을 사람: 활성 admin·오디터 중 메일을 등록한 사람(배정 담당자가 먼저).

    2026-12-21 사용자 지시 — 각자 등록한 메일로 보낸다. 같은 주소는 한 번만.
    """
    pe = _pe()
    users = (pe._m.models.User,)
    rows = db.query(*users).filter(pe._m.models.User.role.in_(("admin", "auditor"))).all()
    rows.sort(key=lambda u: (not reviewer or u.user_id != reviewer.user_id, u.role != "admin", u.username))
    seen, found = set(), []
    for user in rows:
        email = (user.contact_email or "").strip()
        if not email or email.lower() in seen or pe._m._user_suspended(db, user.user_id):
            continue
        seen.add(email.lower())
        found.append((user.user_id, email))
    return found


def status(db, case_id, draft):
    return preassess_cases.report_status(_current(db, case_id, draft.event_id)) if draft else None


def resend(db, c, draft, user):
    pe = _pe()
    event = _current(db, c.case_id, draft.event_id)
    payload = (event.payload or {}) if event else {}
    if payload.get("status") == "sending" and payload.get("lease_until", 0) > pe.datetime.now(timezone.utc).timestamp():
        raise HTTPException(409, {"code": "REVIEWER_REPORT_SENDING"})
    reviewer = db.get(pe._m.models.User, pe._assignment(db, c.case_id).get("auditor_id"))
    queue(db, c, draft, reviewer, user["uid"], manual=True)


def _due(payload, now, *, queued=True):
    return ((queued and payload.get("status") == "queued") or
            payload.get("status") == "sending" and payload.get("lease_until", 0) <= now or
            payload.get("status") == "failed" and payload.get("attempts", 0) < 3 and payload.get("retry_at", 0) <= now)


def deliver(case_id, draft_id):
    pe = _pe()
    if not pe.enabled():
        return
    try:
        with pe._m.SessionLocal() as db:
            c = pe._m._lock_case(db, case_id)
            event = _current(db, case_id, draft_id)
            if not c or not event:
                return
            payload = dict(event.payload or {})
            actor = event.actor_id
            now = pe.datetime.now(timezone.utc).timestamp()
            if not _due(payload, now):
                return
            draft = db.get(pe._m.models.WorkflowEvent, draft_id)
            if not draft or draft.case_id != case_id or draft.action != "pe.draft":
                return
            reviewer_id = pe._assignment(db, case_id).get("auditor_id")
            reviewer = db.get(pe._m.models.User, reviewer_id) if reviewer_id else None
            people = recipients(db, reviewer)
            recipient = ", ".join(email for _, email in people)
            payload.update(reviewer_id=reviewer_id, to=recipient, recipient_ids=[uid for uid, _ in people])
            if pe._m.sm.is_terminal(c.status):
                payload.update(status="skipped_closed")
            elif not reviewer or reviewer.role not in ("admin", "auditor") or pe._m._user_suspended(db, reviewer.user_id):
                payload.update(status="skipped_no_reviewer")
            elif not recipient:
                payload.update(status="skipped_no_email")
                pe._m.log.warning("PE_REVIEWER_REPORT_NO_EMAIL case=%s reviewer=%s", case_id, reviewer_id)
            elif payload.get("attempts", 0) >= 3:
                payload.update(status="failed", reason="retry_exhausted")
            else:
                try:
                    pe.mail_delivery.settings()
                except HTTPException:
                    payload.update(status="skipped_no_smtp")
                else:
                    payload.update(status="sending", attempts=payload.get("attempts", 0) + 1,
                                   attempt_id=pe._m.models.uid(), lease_until=now + 120)
            _record(db, c, payload, actor)
            db.commit()
        if payload["status"] != "sending":
            return
        # Rendering and SMTP run outside the claim transaction. Failures in
        # either phase consume an attempt and are recoverable by the same lease.
        try:
            with pe._m.SessionLocal() as db:
                c = db.get(pe._m.models.CaseApplication, case_id)
                draft = db.get(pe._m.models.WorkflowEvent, draft_id)
                data = pe._event_data(draft)
                digest = pe._report_digest(draft.row_hash, data)
                document_no = "PE-" + pe._report_time(data["at"])[0].strftime("%Y%m%d") + "-" + digest[:8]
                subject, text, markup = render(case_id, (draft.payload or {}).get("report_company_name", c.company_name),
                                               draft.payload or {}, payload["lang"], at=draft.created_at.isoformat())
            pdf = render_pdf(markup, title=pe._dictionary()[payload["lang"]]["reviewer_mail_title"],
                             document_no=document_no, digest=digest)
            payload["content_hash"] = hashlib.sha256(json.dumps([draft_id, sorted(e for _, e in people), payload["lang"], subject, text, markup,
                hashlib.sha256(pdf).hexdigest()], ensure_ascii=False).encode()).hexdigest()
            with pe._m.SessionLocal() as db:
                c = pe._m._lock_case(db, case_id)
                current = _current(db, case_id, draft_id)
                if not current or (current.payload or {}).get("attempt_id") != payload["attempt_id"]:
                    return
                if pe._m.sm.is_terminal(c.status):
                    payload["status"] = "skipped_closed"
                elif pe._assignment(db, case_id).get("auditor_id") != payload["reviewer_id"]:
                    # Reclaim for the new assignee; never send a prepared report
                    # to somebody whose access was removed during rendering.
                    payload["status"] = "queued"
                else:
                    payload["lease_until"] = pe.datetime.now(timezone.utc).timestamp() + 120
                _record(db, c, payload, actor)
                db.commit()
            if payload["status"] != "sending":
                return
            # 받는 사람마다 따로 보낸다. 이미 받은 사람은 다시 시도할 때 건너뛴다.
            delivered = list(payload.get("delivered") or [])
            failed = False
            for uid, email in people:
                if uid in delivered:
                    continue
                try:
                    pe.mail_delivery.send(email, subject, text, markup, subject_prefix="", attachments=[{
                        "filename": f"{document_no}_{case_id}.pdf", "content_type": "application/pdf", "data": pdf}])
                    delivered.append(uid)
                except Exception:
                    failed = True
                    pe._m.log.exception("PE_REVIEWER_REPORT_SEND_FAILED case=%s recipient=%s", case_id, uid)
            payload["delivered"] = delivered
            result = "failed" if failed else "sent"
        except Exception:
            result = "failed"
            pe._m.log.exception("PE_REVIEWER_REPORT_SEND_FAILED case=%s", case_id)
        for retry in range(3):
            try:
                with pe._m.SessionLocal() as db:
                    c = pe._m._lock_case(db, case_id)
                    current = _current(db, case_id, draft_id)
                    if not current or (current.payload or {}).get("attempt_id") != payload["attempt_id"]:
                        return
                    payload.update(status=result)
                    if result == "failed":
                        payload["retry_at"] = pe.datetime.now(timezone.utc).timestamp() + 60
                        if payload["attempts"] >= 3:
                            payload["reason"] = "retry_exhausted"
                    _record(db, c, payload, actor)
                    db.commit()
                return
            except Exception:
                if retry == 2:
                    raise
                pe.time.sleep(.5)
    except Exception:
        pe._m.log.exception("PE_REVIEWER_REPORT_FAILED case=%s", case_id)


def deliver_pending(case_id):
    pe = _pe()
    if not pe.enabled():
        return
    with pe._m.SessionLocal() as db:
        ids = list(dict.fromkeys((e.payload or {}).get("pe_draft_id") for e in _events(db, case_id)))
    for draft_id in ids:
        if draft_id:
            deliver(case_id, draft_id)


def reap():
    pe = _pe()
    if not pe.enabled():
        return
    now = pe.datetime.now(timezone.utc)
    try:
        with pe._m.SessionLocal() as db:
            model = pe._m.models.WorkflowEvent
            ids = [row[0] for row in db.query(model.case_id).filter(model.action == "pe.reviewer_report",
                model.created_at >= (now - timedelta(days=7)).replace(tzinfo=None)).distinct().order_by(model.case_id)]
        handled = 0
        for case_id in ids:
            with pe._m.SessionLocal() as db:
                current = {}
                for event in _events(db, case_id):
                    current[(event.payload or {}).get("pe_draft_id")] = event
                due = [draft_id for draft_id, e in current.items() if _due(e.payload or {}, now.timestamp(),
                    queued=e.created_at.replace(tzinfo=timezone.utc).timestamp() <= now.timestamp() - 30)]
            for draft_id in due:
                deliver(case_id, draft_id)
                handled += 1
                if handled >= 20:
                    return
    except Exception:
        pe._m.log.exception("PE_REVIEWER_REPORT_RECOVERY_FAILED")
