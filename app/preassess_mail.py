"""Bounded, applicant-only intake email views; no assessment or database access."""
from html import escape
from urllib.parse import urlsplit


ROW_LIMIT = 15
_FONT = "-apple-system,BlinkMacSystemFont,'Segoe UI','Malgun Gothic','Apple SD Gothic Neo',Arial,sans-serif"
_CELL = "padding:10px 8px;border-bottom:1px solid #dce3eb;text-align:left;vertical-align:top;overflow-wrap:anywhere;word-break:break-word;"
_PALETTES = {"green": ("#e7f5ed", "#14532d"), "orange": ("#fff1dc", "#7c3600"),
             "neutral": ("#edf2f7", "#334155")}


def _value(value):
    # Never stringify nested source/assessment objects accidentally.
    return str(value) if isinstance(value, (str, int, float)) else ""


def _e(value):
    return escape(_value(value), quote=True)


def _more(count, tr):
    return tr["intake_mail_more"].format(count=count) if count > 0 else ""


def _portal_url(value):
    value = _value(value).strip()
    try:
        parsed = urlsplit(value)
        if (parsed.scheme in ("http", "https") and parsed.hostname and not parsed.username
                and not parsed.password and not any(ord(c) < 32 or c.isspace() for c in value)):
            return value
    except ValueError:
        pass
    return ""


def _makers(row):
    return " / ".join(dict.fromkeys(_value(row.get(key)) for key in ("manufacturer", "supplier")
                                   if _value(row.get(key))))


def _material(row, tr):
    group = row.get("group")
    group_key = {"product": "product", "packaging": "packaging", "processing_aid": "processing_aid"}.get(group)
    group_label = tr["intake_mail_group_" + group_key] if group_key else tr["intake_mail_staff"]
    numbers = [_value(n) for n in row.get("certificate_numbers", []) if _value(n)]
    if row.get("certificate_linked"):
        status = tr["intake_certificate_linked"].format(numbers=", ".join(numbers[:ROW_LIMIT]) or "—")
        if len(numbers) > ROW_LIMIT:
            status += " · " + _more(len(numbers) - ROW_LIMIT, tr)
    elif "staff_review" in row.get("reason_codes", []) or group == "processing_aid" or row.get("own_product"):
        status = tr["intake_mail_staff"]
    elif "origin_missing" in row.get("reason_codes", []):
        status = tr["intake_reason_origin_missing"]
    elif row.get("evidence_tier") == "source_documents" or "source_documents_missing" in row.get("reason_codes", []):
        status = tr["intake_reason_source_documents_missing"]
    elif row.get("evidence_tier") == "none":
        status = tr["intake_mail_staff"]
    else:
        status = tr["intake_reason_certificate_missing"]
    return (_value(row.get("name")), group_label, status)


def _action(action, materials, documents, tr, doc_labels):
    """Rebuild known public actions, never render arbitrary action text or reason objects."""
    code = action.get("code")
    label = tr.get("intake_mail_action_" + _value(code), tr["intake_mail_staff"])
    description, headers, rows = label, [], []
    if code == "missing_document":
        if action.get("doc_type") == "factory_registration":
            label = doc_labels.get("factory_registration", tr["production_facility_evidence"])
        description = (tr["intake_action_facility_missing"] if action.get("doc_type") == "factory_registration"
                       else tr["intake_action_missing"].format(label=doc_labels.get(action.get("doc_type"), tr["other"])))
    elif code in ("document_unreadable", "document_failed", "document_unsupported"):
        doc = documents.get(action.get("document_id"), {})
        description = tr["intake_action_" + code.removeprefix("document_")].format(filename=_value(doc.get("filename")) or "—")
    elif code == "identity_check":
        description = tr["nib_check_required"]
        doc = documents.get(action.get("document_id"), {})
        if doc.get("filename"):
            headers, rows = [tr["intake_mail_filename"]], [(_value(doc["filename"]),)]
    elif code == "certificate_renewal":
        reason = action.get("reason")
        key = "intake_action_certificate_invalid_status" if reason == "invalid_status" else None
        rows = [(_value(d.get("filename")), _value(d.get("cert_no")) or "—")
                for d in action.get("documents", [])]
        headers = [tr["intake_mail_filename"], tr["intake_mail_certificate_number"]]
        description = tr[key].format(names="").rstrip(": ") if key else label
    elif code == "material_evidence":
        origin = action.get("evidence_type") == "origin_declaration"
        source = action.get("evidence_type") == "source_documents"
        reason = "origin_missing" if origin else "source_documents_missing" if source else "certificate_missing"
        key = "intake_action_packaging_origin" if origin else "intake_action_source_documents" if source else "intake_action_certificates"
        if origin:
            label = tr["intake_mail_action_packaging_origin"]
        elif source:
            label = tr["intake_mail_action_source_documents"]
        required = tr["intake_mail_origin_document" if origin else "intake_mail_source_document" if source else "intake_mail_halal_document"]
        rows = list(dict.fromkeys((_value(row.get("name")), _makers(row) or "—", required)
                    for row in materials if reason in row.get("reason_codes", [])
                    and not row.get("certificate_linked") and not row.get("own_product")
                    and row.get("group") != "processing_aid"))
        headers = [tr["intake_mail_material"], tr["intake_mail_makers"], tr["intake_mail_required"]]
        description = tr[key].format(names="").rstrip(": ")
    elif code == "material_confirmation":
        rows = [(_value(r.get("name")),) for r in materials if "name_confirmation" in r.get("reason_codes", [])]
        headers = [tr["intake_mail_material"]]
        description = tr["intake_action_material_names"].format(names="").rstrip(": ")
    return {"label": label, "description": description, "headers": headers,
            "rows": rows[:ROW_LIMIT], "more": _more(len(rows) - ROW_LIMIT, tr)}


def prepare(case_id, check, tr, doc_labels, *, agency, checked_at, public_url):
    """Project only fields already approved by _intake_check, with localized enums."""
    docs = check.get("documents", [])
    materials = check.get("materials", {})
    all_materials = materials.get("registered", []) + materials.get("needs_confirmation", [])
    doc_map = {d.get("document_id"): d for d in docs}
    # Saved receipts may predate the supplier-certificate expiry policy.
    actions = [a for a in check.get("actions", [])
               if not (a.get("code") == "certificate_renewal" and a.get("reason") == "expired")]
    regular = [d for d in docs if d.get("status") != "duplicate"]
    duplicates = [d for d in docs if d.get("status") == "duplicate"]
    recognized_count = sum(d.get("status") == "recognized" and not d.get("identity_check") for d in regular)
    staff_count = sum(d.get("status") not in ("recognized", "pending") or bool(d.get("identity_check")) for d in regular)
    status_keys = {"recognized": ("recognized", "green"), "pending": ("pending", "neutral"),
                   "failed": ("failed", "orange"), "unreadable": ("unreadable", "orange"),
                   "duplicate": ("duplicate", "neutral")}
    document_rows = []
    for doc in regular[:ROW_LIMIT]:
        key, tone = status_keys.get(doc.get("status"), ("staff", "neutral"))
        if doc.get("identity_check"):
            key, tone = "staff", "orange"
        document_rows.append((_value(doc.get("filename")), doc_labels.get(doc.get("doc_type"), tr["other"]),
                              tr["intake_mail_" + key], tone))
    groups = []
    for key, title in (("registered", "intake_registered"), ("needs_confirmation", "intake_confirmation")):
        items = materials.get(key, [])
        groups.append({"title": tr[title], "rows": [_material(r, tr) for r in items[:ROW_LIMIT]],
                       "more": _more(len(items) - ROW_LIMIT, tr)})
    company = next((_value(r.get("value")) for r in check.get("company", {}).get("filled", [])
                    if r.get("field") == "company_name"), "")
    return {"lang": check["lang"], "tr": tr, "agency": agency, "company": company,
            "case": tr["intake_mail_case"].format(case_id=_value(case_id)),
            "time": tr["intake_mail_checked_at"].format(time=checked_at or "—"),
            "ok": not actions, "url": _portal_url(public_url),
            "metrics": [(tr["intake_mail_uploaded"], len(docs)),
                        (tr["intake_mail_recognized"], recognized_count),
                        (tr["intake_mail_staff"], staff_count),
                        (tr["intake_mail_duplicate"], len(duplicates))],
            "action_count": tr["intake_mail_action_count"].format(count=len(actions)),
            "actions": [_action(a, all_materials, doc_map, tr, doc_labels) for a in actions[:ROW_LIMIT]],
            "actions_more": _more(len(actions) - ROW_LIMIT, tr),
            "documents": document_rows, "documents_more": _more(len(regular) - ROW_LIMIT, tr),
            "duplicate_title": tr["files_count_duplicate"].format(count=len(duplicates)),
            "duplicates": [_value(d.get("filename")) for d in duplicates[:ROW_LIMIT]],
            "duplicates_more": _more(len(duplicates) - ROW_LIMIT, tr), "materials": groups,
            "reviewer_values": tr["intake_reviewer_values"].format(count=materials.get("reviewer_confirmation_count", 0))
                               if materials.get("reviewer_confirmation_count") else ""}


def render_text(view):
    tr = view["tr"]
    lines = [view["agency"], tr["intake_mail_title"], view["case"], view["time"]]
    if view["company"]:
        lines.append(tr["intake_field_company_name"] + ": " + view["company"])
    lines += ["", "[" + tr["intake_mail_summary"] + "]", tr["intake_mail_complete" if view["ok"] else "intake_mail_supplement"],
              tr["intake_received" if view["ok"] else "intake_supplement"],
              " · ".join(f"{label}: {count}" for label, count in view["metrics"]), view["action_count"]]
    if view["actions"]:
        lines += ["", "[" + tr["intake_mail_actions"] + "]"]
        for i, action in enumerate(view["actions"], 1):
            lines += [f"{i}. {action['description']}", "   " + tr["intake_mail_category"] + ": " + action["label"]]
            if action["rows"]:
                lines.append("   " + " | ".join(action["headers"]))
                lines.extend("   - " + " | ".join(row) for row in action["rows"])
            if action["more"]:
                lines.append("   " + action["more"])
        if view["actions_more"]:
            lines.append(view["actions_more"])
    lines += ["", "[" + tr["intake_mail_documents"] + "]",
              "  " + " | ".join(tr[k] for k in ("intake_mail_filename", "intake_mail_doc_type", "status"))]
    lines.extend("  - " + " | ".join(row[:3]) for row in view["documents"])
    if not view["documents"]:
        lines.append("  " + tr["intake_none"])
    if view["documents_more"]:
        lines.append("  " + view["documents_more"])
    if view["duplicates"]:
        lines.append("  " + view["duplicate_title"])
        lines.extend("    - " + filename for filename in view["duplicates"])
        if view["duplicates_more"]:
            lines.append("  " + view["duplicates_more"])
    lines += ["", "[" + tr["intake_mail_materials"] + "]"]
    for group in view["materials"]:
        lines += [group["title"], "  " + " | ".join(tr[k] for k in ("intake_mail_material", "intake_mail_category", "intake_mail_evidence_status"))]
        lines.extend("  - " + " | ".join(row) for row in group["rows"])
        if not group["rows"]:
            lines.append("  " + tr["intake_none"])
        if group["more"]:
            lines.append("  " + group["more"])
    if view["reviewer_values"]:
        lines.append(view["reviewer_values"])
    lines += ["", "[" + tr["intake_mail_next"] + "]", tr["intake_mail_next_complete" if view["ok"] else "intake_resubmit"]]
    if view["url"]:
        lines.append(tr["intake_access"].format(url=view["url"]))
    lines += ["", tr["intake_mail_disclaimer"], tr["intake_mail_automated"]]
    return "\n".join(lines)


def _badge(label, tone="neutral"):
    bg, fg = _PALETTES[tone]
    return f'<span style="display:inline-block;padding:3px 7px;background-color:{bg};color:{fg};border-radius:4px;font-size:12px;font-weight:700;">{_e(label)}</span>'


def _table(headers, rows, *, status=False, status_column=None, column_widths=None):
    # Email uses percentages; Story needs absolute CSS lengths to respect ratios.
    # Keep widths on headers so body content does not overwrite Story's sizing.
    widths = [""] * len(headers) if column_widths is None else [
        f"width:{_e(width)};" for width in column_widths]
    if len(widths) != len(headers):
        raise ValueError("column_widths must match headers")
    heading = "".join(f'<th scope="col" style="{width}{_CELL}background-color:#edf2f7;color:#334155;font-size:12px;">{_e(h)}</th>'
                      for h, width in zip(headers, widths))
    body = []
    for row in rows:
        cells = [_e(cell) for cell in (row[:3] if status else row[:-1] if status_column is not None else row)]
        if status:
            cells[2] = _badge(row[2], row[3])
        elif status_column is not None:
            cells[status_column] = _badge(row[status_column], row[-1])
        body.append("<tr>" + "".join(f'<td style="{_CELL}">{cell}</td>' for cell in cells) + "</tr>")
    return ('<table width="100%" cellpadding="0" cellspacing="0" style="width:100%;border-collapse:collapse;table-layout:fixed;font-size:13px;color:#1f2937;background-color:#ffffff;">'
            + "<thead><tr>" + heading + "</tr></thead><tbody>" + "".join(body) + "</tbody></table>")


def _paragraph(value, *, muted=False, preserve_lines=False):
    color = "#475569" if muted else "#1f2937"
    content = _e(value)
    wrap = ""
    if preserve_lines:
        content = content.replace("\r\n", "\n").replace("\r", "\n").replace("\n", "<br>")
        wrap = "overflow-wrap:anywhere;word-break:break-word;"  # 띄어쓰기 없는 긴 원문이 화면을 넘지 않게
    return f'<p style="margin:10px 0;line-height:1.65;color:{color};{wrap}">{content}</p>' if value else ""


def _section(title, content):
    return ('<tr><td style="padding:22px 20px 4px;background-color:#ffffff;color:#1f2937;">'
            f'<h2 style="margin:0 0 12px;font-size:18px;line-height:1.4;color:#172b4d;">{_e(title)}</h2>{content}</td></tr>')


def _summary(label, hint, metrics, *, tone, detail="", pdf_metrics=False):
    bg, fg = _PALETTES[tone]
    metric_width = "width:25%;" if pdf_metrics else ""
    metrics = "".join(f'<td width="25%" style="{metric_width}padding:12px 4px;text-align:center;vertical-align:top;background-color:#f1f5f9;color:#334155;font-size:11px;">'
                      f'<strong style="display:block;font-size:22px;line-height:1.4;color:#172b4d;">{_e(count)}</strong>{_e(label)}</td>'
                      for label, count in metrics)
    metrics_role = "" if pdf_metrics else ' role="presentation"'
    return (f'<table role="presentation" width="100%" cellpadding="0" cellspacing="0" style="border-collapse:collapse;">'
               f'<tr><td style="padding:16px;background-color:{bg};color:{fg};">'
               f'<strong style="font-size:18px;">{_e(label)}</strong>'
               f'<p style="margin:8px 0 0;line-height:1.6;">{_e(hint)}</p>'
               + (f'<p style="margin:8px 0 0;font-weight:700;">{_e(detail)}</p>' if detail else "")
               + '</td></tr></table>'
               f'<table{metrics_role} width="100%" cellpadding="0" cellspacing="0" style="margin-top:8px;border-collapse:collapse;table-layout:fixed;"><tr>{metrics}</tr></table>')


def render_html(view):
    tr = view["tr"]
    summary = _summary(tr["intake_mail_complete" if view["ok"] else "intake_mail_supplement"],
                       tr["intake_received" if view["ok"] else "intake_supplement"], view["metrics"],
                       tone="green" if view["ok"] else "orange", detail=view["action_count"])
    sections = [_section(tr["intake_mail_summary"], summary)]
    if view["actions"]:
        rows = []
        for i, action in enumerate(view["actions"], 1):
            detail = _paragraph(action["description"])
            if action["rows"]:
                detail += _table(action["headers"], action["rows"])
            detail += _paragraph(action["more"], muted=True)
            rows.append(f'<tr><td style="{_CELL}">{i}</td><td style="{_CELL}font-weight:700;">{_e(action["label"])}</td><td style="{_CELL}">{detail}</td></tr>')
        headers = "".join(f'<th scope="col" width="{width}" style="{_CELL}background-color:#edf2f7;color:#334155;font-size:12px;">{_e(tr[key])}</th>'
                          for width, key in (("7%", "intake_mail_number"), ("20%", "intake_mail_category"), ("73%", "intake_mail_detail")))
        content = ('<table width="100%" cellpadding="0" cellspacing="0" style="border-collapse:collapse;table-layout:fixed;width:100%;font-size:13px;background-color:#ffffff;color:#1f2937;">'
                   + "<thead><tr>" + headers + "</tr></thead><tbody>" + "".join(rows) + "</tbody></table>"
                   + _paragraph(view["actions_more"], muted=True))
        sections.append(_section(tr["intake_mail_actions"], content))
    content = (_table([tr[k] for k in ("intake_mail_filename", "intake_mail_doc_type", "status")], view["documents"], status=True)
               if view["documents"] else _paragraph(tr["intake_none"]))
    content += _paragraph(view["documents_more"], muted=True)
    if view["duplicates"]:
        content += f'<h3 style="margin:16px 0 8px;font-size:14px;color:#334155;">{_e(view["duplicate_title"])}</h3>'
        content += '<ul style="margin:0;padding-left:20px;color:#475569;">' + "".join(
            f'<li style="margin:4px 0;overflow-wrap:anywhere;word-break:break-word;">{_e(name)}</li>' for name in view["duplicates"]) + "</ul>"
        content += _paragraph(view["duplicates_more"], muted=True)
    sections.append(_section(tr["intake_mail_documents"], content))
    content = ""
    for group in view["materials"]:
        content += f'<h3 style="margin:16px 0 8px;font-size:14px;color:#334155;">{_e(group["title"])}</h3>'
        content += (_table([tr[k] for k in ("intake_mail_material", "intake_mail_category", "intake_mail_evidence_status")], group["rows"])
                    if group["rows"] else _paragraph(tr["intake_none"]))
        content += _paragraph(group["more"], muted=True)
    content += _paragraph(view["reviewer_values"], muted=True)
    sections.append(_section(tr["intake_mail_materials"], content))
    content = _paragraph(tr["intake_mail_next_complete" if view["ok"] else "intake_resubmit"])
    if view["url"]:
        content += ('<table role="presentation" cellpadding="0" cellspacing="0" style="margin:16px 0;border-collapse:collapse;"><tr>'
                    f'<td bgcolor="#153b5b" style="padding:12px 18px;background-color:#153b5b;border-radius:5px;">'
                    f'<a href="{_e(view["url"])}" style="display:inline-block;color:#ffffff;text-decoration:underline;font-weight:700;">{_e(tr["intake_mail_portal"])}</a></td></tr></table>')
    sections.append(_section(tr["intake_mail_next"], content))
    return _frame(view, sections, title=tr["intake_mail_title"], disclaimer=tr["intake_mail_disclaimer"])


def _frame(view, sections, *, title, disclaimer, automated=None):
    """Shared inline-only mail shell; content sections are already escaped HTML."""
    return (f'<!doctype html><html lang="{_e(view["lang"])}"><head><meta charset="utf-8">'
            '<meta name="viewport" content="width=device-width, initial-scale=1.0">'
            f'<title>{_e(title)}</title></head>'
            f'<body style="margin:0;padding:0;background-color:#e9eef3;color:#1f2937;font-family:{_FONT};font-size:14px;line-height:1.6;">'
            '<table role="presentation" width="100%" cellpadding="0" cellspacing="0" bgcolor="#e9eef3" style="width:100%;border-collapse:collapse;background-color:#e9eef3;"><tr><td align="center" style="padding:20px 8px;">'
            '<!--[if mso]><table role="presentation" width="640" cellpadding="0" cellspacing="0"><tr><td><![endif]-->'
            '<table role="presentation" width="100%" cellpadding="0" cellspacing="0" align="center" bgcolor="#ffffff" style="width:100%;max-width:640px;border-collapse:collapse;background-color:#ffffff;">'
            '<tr><td bgcolor="#153b5b" style="padding:26px 20px;background-color:#153b5b;color:#ffffff;overflow-wrap:anywhere;word-break:break-word;">'
            f'<p style="margin:0 0 8px;color:#dbeafe;font-size:13px;">{_e(view["agency"])}</p>'
            f'<h1 style="margin:0 0 14px;font-size:24px;line-height:1.4;color:#ffffff;">{_e(title)}</h1>'
            f'<p style="margin:0;color:#ffffff;">{_e(view["case"])}</p>'
            f'<p style="margin:4px 0 0;color:#e2e8f0;font-size:12px;">{_e(view["time"])}</p>'
            + (f'<p style="margin:8px 0 0;color:#ffffff;">{_e(view["company"])}</p>' if view["company"] else "")
            + "</td></tr>" + "".join(sections)
            + '<tr><td style="padding:20px;background-color:#f1f5f9;color:#475569;font-size:12px;">'
            + _paragraph(disclaimer, muted=True) + _paragraph(
                view["tr"]["intake_mail_automated"] if automated is None else automated, muted=True)
            + '</td></tr></table><!--[if mso]></td></tr></table><![endif]--></td></tr></table></body></html>')
