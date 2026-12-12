"""Edition-only case projections. No extraction, merging, or eligibility decisions."""
import hashlib
import json
from collections import defaultdict

from sqlalchemy import literal_column
from sqlalchemy.orm import load_only


def _pe():
    from .routers import preassess_edition
    return preassess_edition


def event_groups(db, case_ids):
    pe = _pe()
    event = pe._m.models.WorkflowEvent
    query = db.query(event).filter(event.case_id.in_(case_ids))
    order = literal_column("workflow_event.rowid") if db.get_bind().dialect.name == "sqlite" else event.event_id
    grouped = defaultdict(list)
    for row in query.order_by(event.created_at, order):
        grouped[row.case_id].append(row)
    return grouped


def latest(events, action):
    rows = [e for e in events if e.action == action]
    if action == "pe.draft":
        return max(rows, key=lambda e: (bool((e.payload or {}).get("draft_sequence")),
                   (e.payload or {}).get("draft_sequence", 0), e.created_at, e.event_id), default=None)
    return rows[-1] if rows else None


def current_result(events, draft):
    final = latest(events, "pe.finalized")
    return final if final and draft and (final.payload or {}).get("pe_draft_id") == draft.event_id else None


def active(c, events):
    if _pe()._m.sm.is_terminal(c.status):
        return False
    final = current_result(events, latest(events, "pe.draft"))
    # A request for supplements remains the same application and round history.
    return not final or (final.payload or {}).get("verdict") not in ("ready", "reject")


def priority_rows(draft):
    codes = {"HALAL_MEASUREMENT_SUSPECTED_FAIL", "MATERIAL_BLOCKED", "OWNERSHIP_MISMATCH",
             "CERT_EXPIRED", "CERT_NOT_VALID", "CERT_INVALID", "UNRECOGNIZED_DOCUMENT",
             "UNSUPPORTED_FORMAT", "EMPTY_TEXT", "OCR_ERROR", "PARSE_ERROR", "ANALYSIS_FAILED"}
    rows = [g for g in draft.get("grounds", []) if g.get("code") in codes or
            g.get("priority") == "high" or (g.get("section") == "documents" and g.get("blocking") is not False
                and g.get("code") not in ("DOCUMENTS_ANALYZED", "BUSINESS_REGISTRATION_MISSING"))]
    # Expiry/invalidity can be detected by the receipt even without a verify event.
    seen = {r.get("document_id") for r in rows}
    for action in (draft.get("intake_checks", {}).get("ko") or {}).get("actions", []):
        if action.get("code") == "certificate_renewal":
            for doc in action.get("documents", []):
                if doc.get("document_id") not in seen:
                    rows.append({**doc, "code": "certificate_renewal", "text": action.get("text", ""),
                                 "text_by_lang": {lang: next((a.get("text", "") for a in check.get("actions", [])
                                     if a.get("code") == "certificate_renewal" and a.get("reason") == action.get("reason")), "")
                                     for lang, check in draft.get("intake_checks", {}).items()}})
                    seen.add(doc.get("document_id"))
    return rows


def draft_summary(draft):
    check = next(iter(draft.get("intake_checks", {}).values()), {})
    return {"recommendation": draft.get("recommendation"), "missing_required_count": len(check.get("missing", [])),
            "applicant_action_count": len(check.get("actions", [])), "priority_count": len(priority_rows(draft))}


def duplicate_map(db, cases, assignments=None, user=None):
    """Match accepted identities and server-recorded ownership conflicts in bulk."""
    pe = _pe()
    model = pe._m.models
    by_id = {c.case_id: c for c in cases}
    numbers, links = defaultdict(list), defaultdict(set)
    for c in cases:
        number = pe._m.schemas.normalize_nib(c.nib or "")
        if number:
            numbers[number].append(c)
    for group in numbers.values():
        for c in group:
            links[c.case_id].update(o.case_id for o in group if o.org_id != c.org_id)
    # Only load registration fields, never file blobs or source text for the list.
    for doc in db.query(model.DocumentAsset).options(load_only(model.DocumentAsset.case_id, model.DocumentAsset.fields)).filter(
            model.DocumentAsset.case_id.in_(by_id), model.DocumentAsset.doc_type == "nib_business_license"):
        c = by_id[doc.case_id]
        conflicts = ((doc.fields or {}).get("_autofill") or {}).get("conflicts", [])
        for conflict in conflicts:
            other = by_id.get(conflict.get("used_case_id"))
            proposed = next((row.get("proposed") for row in conflicts if row.get("field") == "nib" and
                             row.get("used_case_id") == conflict.get("used_case_id")), (doc.fields or {}).get("nib"))
            if (conflict.get("code") == "NIB_ALREADY_USED" and conflict.get("status") == "pending"
                    and other and other.org_id != c.org_id and other.nib and
                    pe._m.schemas.normalize_nib(proposed or "") == pe._m.schemas.normalize_nib(other.nib)):
                links[c.case_id].add(other.case_id)
                links[other.case_id].add(c.case_id)
    result = {}
    for cid, ids in links.items():
        result[cid] = [{"case_id": oid, "org_id": by_id[oid].org_id,
                        "company_name": None if pe.company_name_pending(by_id[oid].company_name) else by_id[oid].company_name,
                        "href": "/pre/?case=" + oid,
                        "can_open": not user or user["role"] == "admin" or
                            (assignments or {}).get(oid, {}).get("auditor_id") == user["uid"]}
                       for oid in sorted(ids)]
    return result


def list_items(db, cases, user):
    pe = _pe()
    m = pe._m
    grouped = event_groups(db, [c.case_id for c in cases])
    assignments = {c.case_id: (e.payload or {}) if (e := latest(grouped[c.case_id], "ops.auditor_assigned")) else {}
                   for c in cases}
    staff = user["role"] in ("auditor", "admin")
    duplicates = duplicate_map(db, cases, assignments, user) if staff else {}
    accounts = defaultdict(list)
    for org_id, username in db.query(m.models.User.org_id, m.models.User.username).filter(
            m.models.User.role == "applicant", m.models.User.org_id.in_({c.org_id for c in cases})).order_by(m.models.User.username):
        accounts[org_id].append(username)
    documents = defaultdict(list)
    for row in db.query(m.models.DocumentAsset.case_id, m.models.DocumentAsset.doc_type, m.models.DocumentAsset.created_at).filter(
            m.models.DocumentAsset.case_id.in_([c.case_id for c in cases])):
        documents[row.case_id].append(row)
    items = []
    for c in cases:
        asg = assignments[c.case_id]
        if user["role"] == "auditor" and asg.get("auditor_id") != user["uid"]:
            continue
        events = grouped[c.case_id]
        draft = latest(events, "pe.draft")
        final = current_result(events, draft)
        closed = m.sm.is_terminal(c.status)
        item = {"case_id": c.case_id, "company_name": None if pe.company_name_pending(c.company_name) else c.company_name,
                "company_name_pending": pe.company_name_pending(c.company_name), "nib": c.nib,
                "applicant_accounts": accounts[c.org_id], "created_at": c.created_at.isoformat(),
                "status": "closed" if closed else (final.payload or {})["verdict"] if final else "in_review" if draft else "draft_pending",
                "active": active(c, events), "reviewer": asg.get("auditor_name"), "result": pe._event_data(final),
                "updated_at": max([c.created_at, *[e.created_at for e in events],
                                   *[d.created_at for d in documents[c.case_id]]]).isoformat()}
        if staff:
            summary = ((draft.payload or {}).get("list_summary") or draft_summary(draft.payload or {})) if draft else {
                "recommendation": None, "missing_required_count": len(set(pe._required_doc_types(c)) -
                    {d.doc_type for d in documents[c.case_id]}), "applicant_action_count": 0, "priority_count": 0}
            summary = dict(summary)
            request = latest(events, "preassess.doc_request")
            if item["active"] and request:
                summary["applicant_action_count"] += len((request.payload or {}).get("items", []))
            elif not item["active"]:
                summary["applicant_action_count"] = 0
            reports = [e for e in events if e.action == "pe.reviewer_report" and draft and
                       (e.payload or {}).get("pe_draft_id") == draft.event_id]
            item.update(summary, duplicate_cases=duplicates.get(c.case_id, []),
                        reviewer_report=report_status(reports[-1] if reports else None))
        items.append(item)
    return items


def report_status(event):
    if not event:
        return None
    return {**{k: (event.payload or {}).get(k) for k in ("status", "attempts", "reason", "lang")},
            "at": event.created_at.isoformat(), "event_id": event.event_id}


def document_revision(docs):
    # A parse, verification, autofill, duplicate representative, or screening
    # write never changes this fingerprint. Original uploads do.
    raw = sorted((d.document_id, d.file_hash or "", d.filename) for d in docs)
    return hashlib.sha256(json.dumps(raw, ensure_ascii=False).encode()).hexdigest()


def documents_changed(db, c, draft, docs):
    if not draft:
        return False
    payload = draft.payload or {}
    if payload.get("upload_revision"):
        changed = payload["upload_revision"] != document_revision(docs)
    else:
        # Legacy drafts have no original-upload fingerprint. Do not compare the
        # unstable parse revision or representative IDs to manufacture a warning.
        changed = any(d.created_at > draft.created_at for d in docs)
    return changed


def action_id(action):
    keys = ("code", "doc_type", "document_id", "reason", "evidence_type")
    raw = {k: action.get(k) for k in keys}
    raw["documents"] = sorted(d.get("document_id", "") for d in action.get("documents", []))
    return "action-" + hashlib.sha256(json.dumps(raw, sort_keys=True).encode()).hexdigest()[:20]


def supplement_items(db, c, draft, final, docs, lang):
    pe = _pe()
    lang = pe._intake_lang(lang)
    tr = pe._dictionary()[lang]
    checks = (draft.payload or {}).get("intake_checks", {}) if draft else {}
    check = checks.get(lang, {})
    by_doc = {d.document_id: d for d in docs}
    items = {}
    for action in check.get("actions", []):
        item_id = action_id(action)
        doc = by_doc.get(action.get("document_id"))
        kind = action.get("doc_type") or (doc.doc_type if doc else None)
        if action["code"] in ("certificate_renewal", "material_evidence"):
            kind = "origin_certificate" if action.get("evidence_type") == "origin_declaration" else "halal_certificate"
        kind = kind or ("nib_business_license" if action["code"] == "identity_check" else "material_list")
        items[item_id] = {"item_id": item_id, "code": action["code"], "doc_type": kind,
            "text": action.get("text", ""), "active": True,
            "text_by_lang": {lng: next((a.get("text", "") for a in ch.get("actions", []) if action_id(a) == item_id), "")
                             for lng, ch in checks.items()},
            "issue_count": max(1, len(action.get("documents", [])))}
    history = pe._m._preassess_doc_requests(db, c.case_id)
    if history:
        request = history[-1]
        for i, row in enumerate(request["items"]):
            item_id = f"request-{request['round']}-{i}"
            kind = row.get("doc_type", "other")
            items[item_id] = {"item_id": item_id, "code": "doc_request", "doc_type": kind if kind in pe._request_doc_types(c) else "other",
                "label": pe._doc_label(kind, lang), "text": row.get("note") or request.get("message") or tr["supplement_staff_reason"],
                "active": not final or (final.payload or {}).get("verdict") == "supplement", "issue_count": 1,
                "requested_at": request["at"]}
    uploads = defaultdict(list)
    for event in event_groups(db, [c.case_id])[c.case_id]:
        if event.action != "pe.supplement_upload":
            continue
        payload = event.payload or {}
        item_id = payload.get("item_id")
        if payload.get("document_id") not in by_doc:
            continue
        uploads[item_id].append(by_doc[payload["document_id"]])
        if item_id not in items and payload.get("item"):
            items[item_id] = {**payload["item"], "active": False}
    baseline = set((draft.payload or {}).get("submitted_document_ids", (draft.payload or {}).get("document_ids", []))) if draft else set()
    terminal_result = final and (final.payload or {}).get("verdict") in ("ready", "reject")
    for key, item in items.items():
        linked = uploads[key]
        if not linked:
            linked = [d for d in docs if d.document_id not in baseline and d.doc_type == item["doc_type"] and
                      (not item.get("requested_at") or d.created_at.isoformat() > item["requested_at"])]
        item["document_ids"] = list(dict.fromkeys(d.document_id for d in linked))
        status = "missing"
        if linked:
            latest_doc = max(linked, key=lambda d: (d.created_at, d.document_id))
            reading_row = pe._document_data(latest_doc, lang)
            reading = reading_row["status"]
            renewal_needed = any(reason["code"] in ("CERT_EXPIRED", "CERT_NOT_VALID")
                                 for reason in pe._m._problem_document_reasons(latest_doc))
            if reading == "pending":
                status = "analyzing"
            elif (reading in ("failed", "unreadable", "unsupported", "unrecognized") or renewal_needed or
                    reading_row.get("identity_check") or latest_doc.review_status in ("rejected", "rework")):
                status = "recheck"
            elif latest_doc.review_status == "approved" or final and (final.payload or {}).get("verdict") == "ready":
                status = "confirmed"
            else:
                status = "submitted"
        if terminal_result or pe._m.sm.is_terminal(c.status):
            item["active"] = False
        if final and (final.payload or {}).get("verdict") == "ready":
            status = "confirmed"
        item.update(status=status, label=item.get("label") or pe._doc_label(item["doc_type"], lang),
                    text=(item.get("text_by_lang") or {}).get(lang) or item.get("text", ""))
    return list(items.values())
