"""Staff-only report mail and durable per-draft delivery journal (edition only)."""
import hashlib
import json
import os
from datetime import datetime, timedelta, timezone
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from fastapi import HTTPException
from sqlalchemy import literal_column

from . import preassess_cases, preassess_mail as mail


def _pe():
    from .routers import preassess_edition
    return preassess_edition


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
    label = tr.get(recommendation, tr["supplement"])
    section = draft.get("sections", {}).get("materials", {})
    materials = section.get("materials", []) + section.get("confirmation_needed", [])
    priorities = preassess_cases.priority_rows(draft)
    metrics = view["metrics"] + [(tr["reviewer_material_rows"], len(materials)),
        (tr["needs_confirmation"], sum(bool(r.get("needs_confirmation")) for r in materials) + len(section.get("suspect_candidates", []))),
        (tr["reviewer_priority"], len(priorities)),
        (tr["reviewer_risk_signals"], len(section.get("risk_keywords", [])) + sum(bool(r.get("blocked")) for r in materials) +
         sum(r.get("code") == "HALAL_MEASUREMENT_SUSPECTED_FAIL" for r in priorities))]
    tables = []
    tables.append((tr["reviewer_priority"], [tr["intake_mail_filename"], tr["reason"]],
        [(r.get("filename") or "—", ((r.get("text_by_lang") or {}).get(lang) or r.get("text") or r.get("code", ""))[:2000])
         for r in priorities]))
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
    relevant = [r for r in materials if r.get("needs_confirmation") or r.get("certificate_review_required") or r.get("blocked")]
    tables.append((tr["intake_mail_materials"], [tr["intake_mail_material"], tr["intake_mail_makers"], tr["reason"]],
        [(r.get("name") or r.get("value", ""), mail._makers(r) or "—",
          " / ".join(tr.get("risk_" + k, k) for k in r.get("risk_reasons", [])) or tr["needs_confirmation"])
         for r in relevant]))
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
        [(tr[key], len(section.get(key, []))) for key in ("risk_keywords", "negative_declarations", "context_exclusions")]))
    subject = tr["reviewer_mail_subject"].format(company=" ".join(str(company).splitlines()), recommendation=label)
    lines = [agency, tr["reviewer_mail_title"], str(company), view["case"], view["time"],
             tr["recommendation"] + ": " + label, " | ".join(f"{k}: {n}" for k, n in metrics)]
    palette = {"ready": ("#e7f5ed", "#14532d"), "reject": ("#fee2e2", "#991b1b")}.get(recommendation, ("#fff1dc", "#7c3600"))
    summary = (f'<div style="padding:16px;background-color:{palette[0]};color:{palette[1]};font-weight:700;">'
               + mail._e(tr["recommendation"] + ": " + label) + "</div>" +
               mail._table([tr["item"], tr["reviewer_count"]], metrics))
    sections = [mail._section(tr["intake_mail_summary"], summary)]
    for title, headers, rows in tables:
        shown = rows[:mail.ROW_LIMIT]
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
            recipient = (reviewer.contact_email or "").strip() if reviewer else ""
            payload.update(reviewer_id=reviewer_id, to=recipient)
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
                pdf, document_no = pe.build_report_pdf(db, c, payload["lang"], draft=draft, draft_only=True)
                subject, text, markup = render(case_id, (draft.payload or {}).get("report_company_name", c.company_name),
                                               draft.payload or {}, payload["lang"], at=draft.created_at.isoformat())
            payload["content_hash"] = hashlib.sha256(json.dumps([draft_id, recipient, payload["lang"], subject, text, markup,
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
            pe.mail_delivery.send(recipient, subject, text, markup, subject_prefix="", attachments=[{
                "filename": f"{document_no}_{case_id}.pdf", "content_type": "application/pdf", "data": pdf}])
            result = "sent"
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
