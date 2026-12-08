"""Opt-in pre-assessment edition; persistence uses the existing workflow journal.

The shared upload endpoints still own extraction. No LLM calls, schema changes,
or certification transitions are introduced by the edition.
"""
import base64
import hashlib
import json
import os
import re
from datetime import datetime, timezone
from functools import lru_cache
from io import BytesIO
from pathlib import Path
from urllib.parse import unquote, urlsplit
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import JSONResponse, RedirectResponse, Response
from pydantic import Field, model_validator
from starlette.concurrency import run_in_threadpool
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.routing import get_route_path

from .. import main as _m


def enabled():
    return os.environ.get("GLHAC_EDITION") == "preassess"


def company_name_pending(name):
    # Only the registration default is replaceable; real names containing words
    # such as "Demo" or "Test" must remain intact in this edition.
    return (name or "").strip() in ("", "My Company")


def require_edition():
    if not enabled():
        raise HTTPException(404, {"code": "NOT_FOUND"})


router = APIRouter(prefix="/pe", dependencies=[Depends(require_edition)], include_in_schema=False)
_STATIC = Path(__file__).resolve().parents[1] / "static" / "preassess"
_AUTH = {
    ("POST", "/auth/login"), ("POST", "/auth/register"),
    ("POST", "/auth/logout"), ("POST", "/auth/refresh"),
    ("POST", "/auth/change-password"), ("POST", "/auth/ocr-extract"),
    ("GET", "/auth/me"), ("GET", "/auth/check-username"),
}
_PERSONAL = {
    ("GET", "/notifications"), ("GET", "/notifications/unread-count"),
    ("POST", "/notifications/read-all"), ("GET", "/me/profile"),
    ("PATCH", "/me/profile"), ("PATCH", "/me/contact"),
}
# Exact method + full path, never a /cases/* prefix. These are the v4 intake APIs.
_INTAKE = re.compile(r"/cases/([^/]+)/(documents|intake-zip-stream)")
_FILE = re.compile(r"/documents/([^/]+)/file")


@lru_cache(maxsize=1)
def _dictionary():
    return json.loads((_STATIC / "i18n.json").read_text(encoding="utf-8"))


def _ground(section, code, key, **params):
    texts = {lang: copy[key].format(**params) for lang, copy in _dictionary().items()}
    return {"section": section, "code": code, "text": texts["ko"], "text_by_lang": texts}


def _role(user, *roles):
    if user["role"] not in roles:
        raise HTTPException(403, {"code": "NOT_AUTHORIZED"})


def _assignment(db, case_id):
    return _m._ops_latest_assignment(db, [case_id]).get(case_id, {})


def _case(db, case_id, user, *, finalize=False):
    c = _m._get_case(db, case_id)
    role = user["role"]
    if role == "admin":
        return c
    if role == "applicant" and not finalize and bool(c.org_id) and c.org_id == user.get("org_id"):
        return c
    if role == "auditor":
        assigned = _assignment(db, case_id).get("auditor_id") == user["uid"]
        if assigned:
            return c
    raise HTTPException(403, {"code": "NOT_ASSIGNED" if role == "auditor" else "NOT_AUTHORIZED"})


def _guard_intake(path, method, authorization):
    """Apply the edition's narrower ABAC before reusing legacy upload/file APIs."""
    with _m.SessionLocal() as db:
        user = _m.auth.get_current_user(authorization, db)
        _role(user, "applicant", "auditor", "admin")
        match = _INTAKE.fullmatch(path)
        if match:
            if method == "POST":
                _role(user, "applicant")
            _case(db, match[1], user)
            if method == "POST":
                guard_submission(db, match[1])
        else:
            match = _FILE.fullmatch(path)
            if match:
                doc = db.get(_m.models.DocumentAsset, match[1])
                if not doc:
                    raise HTTPException(404, {"code": "FILE_NOT_AVAILABLE"})
                _case(db, doc.case_id, user)


class EditionMiddleware(BaseHTTPMiddleware):
    async def __call__(self, scope, receive, send):
        # Disabled edition is a literal ASGI pass-through for all legacy paths.
        if not enabled() and scope["type"] == "http":
            path = get_route_path(scope)
            if path in ("/pe", "/pre") or path.startswith(("/pe/", "/pre/")):
                return await JSONResponse({"detail": "Not Found"}, status_code=404)(scope, receive, send)
            return await self.app(scope, receive, send)
        return await super().__call__(scope, receive, send)

    async def dispatch(self, request, call_next):
        path, method = get_route_path(request.scope), request.method
        edition_path = path in ("/pe", "/pre") or path.startswith(("/pe/", "/pre/"))
        if not enabled():
            if edition_path:
                return JSONResponse({"detail": "Not Found"}, status_code=404)
            return await call_next(request)
        # ASGI normally decodes once. Decode residual encodings as well, without
        # allowing encoded slashes or dot segments to widen the allowlist.
        while True:
            decoded = unquote(path)
            if decoded == path:
                break
            path = decoded
        parts = path.split("/")[1:]
        if parts and parts[-1] == "":
            parts.pop()  # One conventional trailing slash is valid.
        if any(part in ("", ".", "..") for part in parts):
            return JSONResponse({"code": "NOT_IN_EDITION"}, status_code=404)
        edition_path = path in ("/pe", "/pre") or path.startswith(("/pe/", "/pre/"))
        if path == "/" or path == "/ui" or path.startswith("/ui/"):
            return RedirectResponse("/pre/", status_code=307)
        # Match normalized trailing slash, but never broaden a method or subtree.
        path = path.rstrip("/") or "/"
        match = _INTAKE.fullmatch(path)
        intake_ok = bool(match and (method == "POST" or (method == "GET" and match[2] == "documents")))
        file_ok = bool(method == "GET" and _FILE.fullmatch(path))
        personal = (method, path) in _PERSONAL or bool(
            method == "POST" and re.fullmatch(r"/notifications/[^/]+/read", path))
        allowed = edition_path or (method, path) in _AUTH or personal or intake_ok or file_ok
        if (method, path) == ("GET", "/health"):
            allowed = True
        if not allowed:
            return JSONResponse({"code": "NOT_IN_EDITION"}, status_code=404)
        try:
            if intake_ok or file_ok or personal:
                await run_in_threadpool(_guard_intake, path, method, request.headers.get("authorization"))
            if (method, path) == ("POST", "/auth/register"):
                # Bound the original body before discarding legacy signup fields.
                limit = (_m._PUBLIC_UPLOAD_BODY_MAX_BYTES if path in _m._PUBLIC_UPLOAD_PATHS
                         else _m._PUBLIC_BODY_MAX_BYTES)
                too_large = JSONResponse({"detail": {"code": "REQUEST_TOO_LARGE", "max_bytes": limit}}, status_code=413)
                for value in request.headers.getlist("content-length"):
                    try:
                        if int(value) > limit:
                            return too_large
                    except ValueError:
                        pass
                raw = bytearray()
                async for chunk in request.stream():
                    if len(raw) + len(chunk) > limit:
                        return too_large
                    raw.extend(chunk)
                request._body = bytes(raw)  # Starlette cached request replays it to the existing handler.
                try:
                    body = json.loads(raw)
                except (ValueError, TypeError):
                    body = None  # Existing validation owns malformed JSON.
                if isinstance(body, dict):
                    allowed_fields = {"username", "password", "company_email", "email_consent"}
                    request._body = json.dumps({k: v for k, v in body.items() if k in allowed_fields}).encode()
                    request.scope["headers"] = [(k, v) for k, v in request.scope["headers"]
                                                if k.lower() != b"content-length"] + [
                        (b"content-length", str(len(request._body)).encode())]
        except HTTPException as exc:
            return JSONResponse({"detail": exc.detail}, status_code=exc.status_code)
        response = await call_next(request)
        if path == "/pe" or path.startswith("/pe/"):
            response.headers["Cache-Control"] = "no-store"
        return response


def _reviewer(db):
    name = os.environ.get("GLHAC_PE_REVIEWER", "").strip()
    reviewer = (db.query(_m.models.User).filter_by(username=name)
                .filter(_m.models.User.role.in_(("auditor", "admin"))).first()) if name else None
    return reviewer if reviewer is not None and not _m._user_suspended(db, reviewer.user_id) else None


def _report_zone():
    try:
        return ZoneInfo(os.environ.get("GLHAC_PE_TZ", "").strip() or "Asia/Seoul")
    except (ZoneInfoNotFoundError, ValueError):
        return ZoneInfo("Asia/Seoul")


def _settings(db):
    lang = os.environ.get("GLHAC_PE_DEFAULT_LANG", "ko")
    return {"edition": "preassess",
            "org_name": os.environ.get("GLHAC_PE_ORG_NAME") or "Halal Pre-Assessment",
            "logo_url": os.environ.get("GLHAC_PE_LOGO_URL") or None,
            "default_lang": lang if lang in ("ko", "en", "id") else "ko",
            "timezone": _report_zone().key,
            "doc_types": {lang: _doc_labels(lang) for lang in ("ko", "en", "id")},
            "reviewer_configured": _reviewer(db) is not None}


def _doc_labels(lang):
    # The same domain-backed labels used by the operational intake screens.
    return _m._intake_doc_names(lang)


def _doc_label(value, lang):
    if value == "other":
        return _dictionary()[lang]["other"]
    label = _doc_labels(lang).get(value)
    # Unknown internal codes must not leak; custom "other" descriptions remain literal.
    return label or (_dictionary()[lang]["other"] if re.fullmatch(r"[a-z][a-z0-9]*(?:_[a-z0-9]+)+", value or "") else value)


def _request_doc_types(c):
    if c.scheme == "logistics":
        types = _m.intake.logistics_required_docs(c.logistics_scope) + ["quality_cert"]
    else:
        logistics = {"logistics_scope", "warehouse_layout", "vehicle_list", "cleaning_sop"}
        types = [key for key in _m.intake.DOC_TYPES if key not in logistics]
    return list(dict.fromkeys(key for key in types if key != "other")) + ["other"]


def _required_doc_types(c):
    profile = c.profile_ext or {}
    required = _m.intake.doc_requirements(c.pathway, profile.get("country"), c.is_msme,
        c.scheme or "product", c.logistics_scope, profile.get("sector"))["required"]
    return list(dict.fromkeys(["nib_business_license", *required]))


def startup_warning():
    if enabled():
        with _m.SessionLocal() as db:
            if _reviewer(db) is None:
                _m.log.warning("PE_REVIEWER_NOT_CONFIGURED: GLHAC_PE_REVIEWER must name an existing auditor or admin")


def install(app):
    app.include_router(router)
    app.add_middleware(EditionMiddleware)
    app.router.add_event_handler("startup", startup_warning)
    app.mount("/pre", _m.NoCacheStaticFiles(directory=str(_STATIC), html=True), name="preassess")


def _latest(db, case_id, action):
    return (db.query(_m.models.WorkflowEvent).filter_by(case_id=case_id, action=action)
            .order_by(_m.models.WorkflowEvent.created_at.desc(), _m.models.WorkflowEvent.event_id.desc()).first())


def guard_submission(db, case_id, *, locked=False):
    """Called at the boundary and again in the upload write transaction."""
    c = None if locked else _m._lock_case(db, case_id)
    final = _latest(db, case_id, "pe.finalized")
    if final and (final.payload or {}).get("verdict") in ("ready", "reject"):
        raise HTTPException(409, {"code": "ALREADY_FINALIZED"})
    return c


def _documents(db, case_id):
    return (db.query(_m.models.DocumentAsset).filter_by(case_id=case_id)
            .order_by(_m.models.DocumentAsset.created_at, _m.models.DocumentAsset.document_id).all())


def _busy(docs):
    # NULL confidence also covers queue overflow / disabled / other worker processes.
    return _m._problem_documents_busy(docs) or any(
        d.confidence is None and not (d.fields or {}).get("_ocr_error") for d in docs)


def _revision(db, case_id, docs):
    materials = _m.sm.materials(db, case_id)
    value = {"documents": [[d.document_id, d.row_version, d.file_hash, d.confidence, d.fields]
                           for d in docs],
             "materials": sorted([[m.material_id, m.name, m.screen_result, m.screen_status,
                                    m.evidence_provided, m.source_known, m.source, m.cert] for m in materials]),
             "quant": _m._quant_blockers(db, case_id)}
    return hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=False, default=str).encode()).hexdigest()


def _build_draft(db, c, docs):
    """Read the existing deterministic intake/material/measurement verdicts only.

    The mock report's HPAS seeding and mock-audit sections do not belong here.
    In particular, pending/suspect extraction candidates are retained verbatim.
    """
    aggregate = _m.aggregate_document_fields(docs)
    pending = [dict(item) for item in _m._pending_extractions(db, c.case_id)
               if item.get("kind") == "material_names"]
    # Also retain raw candidates if a legacy dismissal hid them from pending_extractions.
    known = {(p.get("document_id"), p.get("value")) for p in pending}
    for doc in docs:
        fields = doc.fields or {}
        raw_candidates = [dict(v) if isinstance(v, dict) else {"value": v}
                          for v in fields.get("_material_pending") or []]
        raw_candidates += list(fields.get("_scope_pending") or [])
        raw_candidates += [{"value": name} for name in _m._material_source_names(fields)]
        if isinstance(fields.get("material_names"), list):
            raw_candidates += [{"value": name} for name in fields["material_names"] if isinstance(name, str)]
        for candidate in raw_candidates:
            if candidate.get("kind", "material_names") != "material_names":
                continue
            name = candidate.get("value")
            flags = ({k: candidate[k] for k in ("suspect", "suspect_reason") if k in candidate}
                     if candidate.get("suspect") else _m.intake._material_suspicion(name))
            if flags and (doc.document_id, name) not in known:
                pending.append({"kind": "material_names", "value": name,
                                "document_id": doc.document_id, **flags})
                known.add((doc.document_id, name))
    for item in pending:
        if not item.get("suspect"):
            item.update(_m.intake._material_suspicion(item.get("value")))
        item.update(status="needs_confirmation", label="확인 필요")
    # A number in the same material-table row is only a mention, never proof of
    # certificate validity. Keep the number as a separate suspect candidate too.
    certificate_numbers = {}
    for doc in docs:
        if doc.doc_type not in _m.intake._MATERIAL_SRC:
            continue
        mentions = list((doc.fields or {}).get("_material_cert_mentions") or [])
        mentions += _m.intake._material_certificate_mentions(doc.text_full or doc.text_excerpt or "")
        for mention in mentions:
            if not isinstance(mention, dict) or not all(isinstance(mention.get(key), str) and mention[key].strip()
                                                       for key in ("name", "value")):
                continue
            name, number = _m.intake._norm_key(mention["name"]), mention["value"]
            numbers = certificate_numbers.setdefault(name, [])
            if number not in numbers:
                numbers.append(number)
            if (doc.document_id, number) not in known:
                pending.append({"kind": "material_names", "value": number, "document_id": doc.document_id,
                                "suspect": "certificate", "status": "needs_confirmation", "label": "확인 필요"})
                known.add((doc.document_id, number))
            for item in pending:
                if (item.get("document_id"), item.get("value")) == (doc.document_id, number) and not item.get("suspect"):
                    item["suspect"] = "certificate"
    for item in pending:
        numbers = certificate_numbers.get(_m.intake._norm_key(str(item.get("value") or "")), [])
        if numbers and not item.get("suspect"):
            item.update(certificate_numbers=numbers, risk_reasons=["cert_number_present"])
    pending.sort(key=lambda item: (str(item.get("document_id", "")), str(item.get("value", ""))))
    materials = _m.sm.materials(db, c.case_id)
    material_rows = [{"material_id": m.material_id, "name": m.name,
                      "screen_result": m.screen_result, "screen_status": m.screen_status,
                      "evidence_provided": bool(m.evidence_provided),
                      "risk_reasons": (["animal"] if m.source == "animal" else []) +
                          (["no_halal_cert"] if m.cert != "certified" and not m.evidence_provided and
                            (m.source == "animal" or m.screen_result not in ("PASS", "CLEARED")) else []) +
                          (["source_unknown"] if not m.source_known else []) +
                          (["blocked"] if m.screen_result == "BLOCK" else []),
                      **_m.intake._material_suspicion(m.name),
                      "needs_confirmation": m.screen_result not in ("PASS", "CLEARED") or not m.source_known}
                     for m in sorted(materials, key=lambda m: (m.name, m.material_id))]
    for row in material_rows:
        numbers = certificate_numbers.get(_m.intake._norm_key(row["name"]), [])
        if numbers:
            row["certificate_numbers"] = numbers
            row["risk_reasons"] = [reason for reason in row["risk_reasons"] if reason != "no_halal_cert"] + ["cert_number_present"]
            row["needs_confirmation"] = True
    reasons = []
    doc_issues = []
    for doc in docs:
        for issue in _m._problem_document_reasons(doc):
            reason = {"section": "documents", "code": issue["code"],
                      "document_id": doc.document_id, "filename": doc.filename,
                      "text": _m._problem_document_explanation(issue, "ko"),
                      "text_by_lang": {lang: _m._problem_document_explanation(issue, lang)
                                       for lang in ("ko", "en", "id")}}
            doc_issues.append(reason)
    reasons.extend(doc_issues)
    registration_missing = not any(d.doc_type == "nib_business_license" for d in docs)
    if registration_missing:
        reasons.append(_ground("documents", "BUSINESS_REGISTRATION_MISSING", "business_registration_missing"))
    reasons.append(_ground("documents", "DOCUMENTS_ANALYZED", "documents_analyzed", count=len(docs)))
    blocked = any(m.screen_result == "BLOCK" for m in materials)
    quant = _m._case_quant_verdict(db, c.case_id)
    material_verdict = "reject" if blocked or quant == "fail" else "ready"
    if material_verdict == "ready" and (not materials or pending or
            any(r["needs_confirmation"] for r in material_rows) or quant == "review"):
        material_verdict = "supplement"
    if material_verdict != "ready":
        reasons.append(_ground("materials", "MATERIAL_BLOCKED" if blocked else "MATERIAL_REVIEW", "material_review"))
    for issue in _m._quant_blockers(db, c.case_id):
        reasons.append({**_ground("materials", issue["code"], "measurement_review", parameter=issue["param_key"]),
                        "document_id": issue["document_id"], "measurement_id": issue["measurement_id"]})
    reasons.append(_ground("materials", "MATERIAL_RESULTS", "material_results", count=len(materials)))
    process_steps = list(dict.fromkeys(clean for d in docs if d.doc_type == "process_flow"
        for step in _m.intake._normalise_names((d.fields or {}).get("process_steps"))
        if (clean := " · ".join(part.strip() for part in step.split("|") if part.strip()))))
    process_docs = [d.document_id for d in docs if d.doc_type == "process_flow"]
    process_ok = bool(process_docs and process_steps) and not any(
        r["document_id"] in process_docs for r in doc_issues)
    if not process_ok:
        reasons.append(_ground("process", "PROCESS_REVIEW", "process_review"))
    else:
        reasons.append(_ground("process", "PROCESS_EXTRACTED", "process_extracted", count=len(process_steps)))
    verdicts = {"documents": "supplement" if doc_issues or registration_missing else "ready",
                "materials": material_verdict, "process": "ready" if process_ok else "supplement"}
    sections = {key: {"verdict": verdicts[key], "ok": verdicts[key] == "ready", "note": "",
                      "grounds": [r for r in reasons if r["section"] == key]}
                for key in _m.PREASSESS_SECTIONS}
    sections["materials"].update(materials=[r for r in material_rows if not r.get("suspect")],
        confirmation_needed=[p for p in pending if not p.get("suspect")],
        suspect_candidates=[p for p in pending if p.get("suspect")] +
            [{**r, "value": r["name"]} for r in material_rows if r.get("suspect")])
    sections["process"].update(process_steps=process_steps, document_ids=process_docs)
    overall = "reject" if "reject" in verdicts.values() else (
        "supplement" if "supplement" in verdicts.values() else "ready")
    return {"draft_status": "draft", "sections": sections, "recommendation": overall,
            "grounds": reasons, "source_revision": _revision(db, c.case_id, docs),
            "document_ids": [d.document_id for d in docs],
            "extracted_material_names": aggregate.get("materials", [])}


def _event_data(event):
    return {**(event.payload or {}), "event_id": event.event_id,
            "at": event.created_at.isoformat(), "actor_id": event.actor_id} if event else None


def _current_result(db, case_id, draft):
    final = _latest(db, case_id, "pe.finalized")
    return final if final and draft and (final.payload or {}).get("pe_draft_id") == draft.event_id else None


def _case_data(db, c, user, *, detail=False):
    draft = _latest(db, c.case_id, "pe.draft")
    final = _current_result(db, c.case_id, draft)
    status = (final.payload or {})["verdict"] if final else "in_review" if draft else "draft_pending"
    asg = _assignment(db, c.case_id)
    pending_name = company_name_pending(c.company_name)
    data = {"case_id": c.case_id, "company_name": None if pending_name else c.company_name,
            "company_name_pending": pending_name,
            "created_at": c.created_at.isoformat(), "status": status,
            "reviewer": asg.get("auditor_name"), "result": _event_data(final)}
    if detail:
        docs = _documents(db, c.case_id)
        data.update(scheme=c.scheme or "product", request_doc_types=_request_doc_types(c),
                    required_doc_types=_required_doc_types(c),
                    documents=[{"document_id": d.document_id, "filename": d.filename,
                                "doc_type": d.doc_type, "has_file": bool(d.content_b64),
                                "analysis_pending": _busy([d]),
                                "recognized": bool(d.doc_type in _m.intake.DOC_TYPES_ALL and d.doc_type != "other"
                                    and not _busy([d]) and not (d.fields or {}).get("_ocr_error")),
                                "file_url": "/documents/" + d.document_id + "/file"} for d in docs],
                    analysis_pending=_busy(docs), doc_request_history=_m._preassess_doc_requests(db, c.case_id),
                    draft_outdated=bool(draft and not final and
                        (draft.payload or {}).get("source_revision") != _revision(db, c.case_id, docs)))
        if user["role"] in ("auditor", "admin"):
            data["draft"] = _event_data(draft)
            data["can_finalize"] = user["role"] == "admin" or asg.get("auditor_id") == user["uid"]
    return data


@router.get("/config")
def config(db=Depends(_m.get_db)):
    return _settings(db)


@router.post("/cases")
def create_case(body: _m.schemas.CaseCreate, user=Depends(_m.auth.get_current_user), db=Depends(_m.get_db)):
    _role(user, "applicant")
    created = _m.create_case(body, user, db)
    return _case_data(db, _m._get_case(db, created["case_id"]), user, detail=True)


@router.get("/cases")
def list_cases(user=Depends(_m.auth.get_current_user), db=Depends(_m.get_db)):
    _role(user, "applicant", "auditor", "admin")
    query = db.query(_m.models.CaseApplication)
    if user["role"] == "applicant":
        if not user.get("org_id"):
            return {"items": []}
        query = query.filter_by(org_id=user["org_id"])
    cases = query.order_by(_m.models.CaseApplication.created_at.desc()).all()
    if user["role"] == "auditor":
        assignments = _m._ops_latest_assignment(db, [c.case_id for c in cases])
        cases = [c for c in cases if assignments.get(c.case_id, {}).get("auditor_id") == user["uid"]]
    return {"items": [_case_data(db, c, user) for c in cases]}


@router.get("/cases/{case_id}")
def get_case(case_id: str, user=Depends(_m.auth.get_current_user), db=Depends(_m.get_db)):
    return _case_data(db, _case(db, case_id, user), user, detail=True)


@router.post("/cases/{case_id}/submit")
def submit(case_id: str, user=Depends(_m.auth.get_current_user), db=Depends(_m.get_db)):
    _role(user, "applicant")
    _case(db, case_id, user)
    c = guard_submission(db, case_id)
    _m._assert_case_open(c)
    docs = _documents(db, case_id)
    if not docs:
        raise HTTPException(422, {"code": "NO_DOCUMENTS"})
    if _busy(docs):
        raise HTTPException(409, {"code": "ANALYSIS_IN_PROGRESS"})
    reviewer = _reviewer(db)
    if not reviewer:
        return JSONResponse({"code": "PE_REVIEWER_NOT_CONFIGURED"}, status_code=503)
    if _assignment(db, case_id).get("auditor_id") != reviewer.user_id:
        _m.sm.record_event(db, c, c.status, c.status, "ops.auditor_assigned", user["role"], user["uid"],
                           {"auditor_id": reviewer.user_id, "auditor_name": reviewer.username})
    draft = _build_draft(db, c, docs)
    draft["reviewer"] = reviewer.username
    _m.sm.record_event(db, c, c.status, c.status, "pe.draft", user["role"], user["uid"], draft)
    notice = _m._notify(db, c, "pe.draft", "Pre-assessment review requested", role=reviewer.role)
    notice.payload = {"recipient_user_id": reviewer.user_id}
    db.commit()
    return {"ok": True, "case_id": case_id, "reviewer": reviewer.username, "draft_status": "draft"}


class FinalizeRequest(_m.schemas.PreassessReviewReq):
    doc_request_items: list[dict] = Field(default_factory=list, max_length=50)
    pe_draft_id: str | None = None

    @model_validator(mode="before")
    @classmethod
    def relevant_requests(cls, value):
        if isinstance(value, dict) and str(value.get("verdict", "")).lower() != "supplement":
            value = {**value, "doc_request_items": []}
        return value


def validate_finalization(db, c, actor, body):
    _case(db, c.case_id, actor, finalize=True)
    if body.get("verdict") == "ready" and any(
            (body.get("sections", {}).get(key) or {}).get("ok") is not True for key in _m.PREASSESS_SECTIONS):
        raise HTTPException(422, {"code": "SECTIONS_NOT_OK"})
    draft = _latest(db, c.case_id, "pe.draft")
    if not draft or body.get("pe_draft_id") != draft.event_id:
        raise HTTPException(409, {"code": "DRAFT_OUTDATED"})
    docs = _documents(db, c.case_id)
    if _busy(docs) or (draft.payload or {}).get("source_revision") != _revision(db, c.case_id, docs):
        raise HTTPException(409, {"code": "DRAFT_OUTDATED"})
    if _current_result(db, c.case_id, draft):
        raise HTTPException(409, {"code": "ALREADY_FINALIZED"})


def record_finalization(db, c, actor, body):
    """Publish the single review in the locked _do_preassess_review transaction."""
    if body["verdict"] == "supplement":
        _m._do_preassess_doc_request(db, c, actor, _m.schemas.PreassessDocRequestReq(
            items=body["doc_request_items"], message=body.get("note")), commit=False)
    payload = {k: body.get(k) for k in ("pe_draft_id", "verdict", "sections", "note", "doc_request_items")}
    account = db.get(_m.models.User, actor["uid"])
    payload["finalized_by"] = account.username if account else actor.get("username") or actor["uid"]
    _m.sm.record_event(db, c, c.status, c.status, "pe.finalized", actor["role"], actor["uid"], payload)
    _m._notify(db, c, "pe.finalized", "Pre-assessment result available", role="applicant")


@router.post("/cases/{case_id}/finalize")
def finalize(case_id: str, body: FinalizeRequest, user=Depends(_m.auth.get_current_user), db=Depends(_m.get_db)):
    _case(db, case_id, user, finalize=True)
    c = _m._lock_case(db, case_id)
    _m._assert_case_open(c)
    # The edition validates the same verdicts but publishes a single review.
    if set(body.sections) != set(_m.PREASSESS_SECTIONS) or any(
            not isinstance(s, dict) or type(s.get("ok")) is not bool or
            not isinstance(s.get("note", ""), str) for s in body.sections.values()):
        raise HTTPException(422, {"code": "BAD_SECTION"})
    body.verdict = body.verdict.lower()
    if body.verdict not in ("ready", "supplement", "reject"):
        raise HTTPException(422, {"code": "INVALID_VERDICT"})
    if body.verdict == "reject" and not (body.note or "").strip():
        raise HTTPException(422, {"code": "REASON_REQUIRED"})
    if body.verdict != "supplement":
        body.doc_request_items = []
    if body.verdict == "supplement" and not body.doc_request_items:
        raise HTTPException(422, {"code": "ITEMS_REQUIRED"})
    if any(not isinstance(i.get("doc_type"), str) or not i["doc_type"].strip() or
           not isinstance(i.get("note", ""), str) for i in body.doc_request_items):
        raise HTTPException(422, {"code": "INVALID_DOC_REQUEST"})
    items = []
    for item in body.doc_request_items:
        doc_type = item["doc_type"].strip()
        if doc_type == "other":
            custom = item.get("custom")
            if not isinstance(custom, str) or not custom.strip():
                raise HTTPException(422, {"code": "CUSTOM_REQUIRED"})
            doc_type = custom.strip()
        items.append({"doc_type": doc_type[:100], "note": item.get("note", "").strip()[:1000]})
    body.doc_request_items = items
    draft = _latest(db, case_id, "pe.draft")
    if not draft:
        raise HTTPException(409, {"code": "DRAFT_REQUIRED"})
    # A client may send its viewed draft id to protect against another tab submitting.
    body.pe_draft_id = body.pe_draft_id or draft.event_id
    # Only reviewed section fields become public. Never echo hidden draft fields.
    body.sections = {k: {"ok": s["ok"], "note": s.get("note", "")} for k, s in body.sections.items()}
    return _m._do_preassess_review(db, c, user, body.model_dump())


def _logo(url):
    if not url:
        return None
    try:
        return _load_logo(url)
    except Exception:
        _m.log.warning("PE_LOGO_UNAVAILABLE: configured logo could not be decoded")
        return None


@lru_cache(maxsize=8)
def _load_logo(url):
    """Exceptions are not cached: transient failures can recover on the next request."""
    if url.startswith("/pre/"):
        path = (_STATIC / unquote(urlsplit(url).path[len("/pre/"):])).resolve()
        if not path.is_relative_to(_STATIC.resolve()) or path.stat().st_size > 2_000_000:
            raise ValueError("Logo bounds")
        raw = path.read_bytes()
    elif re.match(r"data:image/(png|jpeg);base64,", url):
        encoded = url.split(",", 1)[1]
        if len(encoded) > (2_000_000 + 2) // 3 * 4:
            raise ValueError("Logo bounds")
        raw = base64.b64decode(encoded, validate=True)
    elif urlsplit(url).scheme in ("https", "http"):
        import httpx
        with httpx.stream("GET", url, timeout=5, follow_redirects=False) as response:
            response.raise_for_status()
            raw = bytearray()
            for chunk in response.iter_bytes():
                if len(raw) + len(chunk) > 2_000_000:
                    raise ValueError("Logo bounds")
                raw.extend(chunk)
            raw = bytes(raw)
    else:
        raise ValueError("Logo scheme")
    if len(raw) > 2_000_000:
        raise ValueError("Logo bounds")
    # Pillow reads the dimensions from the header without allocating a pixel map.
    from PIL import Image
    with Image.open(BytesIO(raw)) as header:
        if header.width * header.height > 10_000_000:
            raise ValueError("Logo dimensions")
    import fitz
    return fitz.Pixmap(raw).tobytes("png")


@router.get("/logo")
def logo():
    data = _logo(os.environ.get("GLHAC_PE_LOGO_URL", ""))
    if not data:
        raise HTTPException(404, {"code": "LOGO_UNAVAILABLE"})
    return Response(data, media_type="image/png")


def _report_time(value):
    instant = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if instant.tzinfo is None:
        instant = instant.replace(tzinfo=timezone.utc)
    local = instant.astimezone(_report_zone())
    minutes = int(local.utcoffset().total_seconds() / 60)
    hours, minute = divmod(abs(minutes), 60)
    offset = ("+" if minutes >= 0 else "-") + str(hours) + (f":{minute:02d}" if minute else "")
    return local, local.strftime("%Y-%m-%d %H:%M") + f" (UTC{offset})"


@router.get("/cases/{case_id}/report.pdf")
def report(case_id: str, lang: str = "ko", user=Depends(_m.auth.get_current_user), db=Depends(_m.get_db)):
    c = _case(db, case_id, user)
    draft = _latest(db, case_id, "pe.draft")
    final = _current_result(db, case_id, draft)
    if not final and user["role"] == "applicant":
        raise HTTPException(409, {"code": "REVIEW_NOT_FINALIZED"})
    if not final and not draft:
        raise HTTPException(409, {"code": "DRAFT_REQUIRED"})
    settings = _settings(db)
    data = _event_data(final or draft)
    # Use the same dictionary as the SPA, including all three report languages.
    dictionary = _dictionary()
    lang = lang if lang in dictionary else settings["default_lang"]
    tr = dictionary[lang]
    local, formatted_time = _report_time(data["at"])
    event = final or draft
    digest = event.row_hash or hashlib.sha256(json.dumps(data, sort_keys=True, ensure_ascii=False).encode()).hexdigest()
    document_no = "PE-" + local.strftime("%Y%m%d") + "-" + digest[:8]
    blocks = []
    logo_data = _logo(settings["logo_url"])
    if logo_data:
        blocks.append({"type": "image", "data": logo_data, "width": 90})
    verdict = data.get("verdict") or data.get("recommendation")
    blocks += [{"type": "heading", "text": tr["report"]},
               {"type": "para", "text": tr["company_pending"] if company_name_pending(c.company_name) else c.company_name},
               {"type": "kv", "label": tr["result"], "value": tr[verdict]},
               {"type": "kv", "label": tr["finalized_by"], "value": data.get("finalized_by") or tr["ai_draft"]},
               {"type": "kv", "label": tr["date"], "value": formatted_time}]
    # Empty comments are blank cells, with no orphan '-' paragraph or comment row.
    blocks.append({"type": "table", "headers": [tr["item"], tr["decision"], tr["comments"]],
        "widths": [.24, .31, .45], "rows": [
            [tr[key], tr["section_ok" if data["sections"].get(key, {}).get("ok") else "section_issue"],
             data["sections"].get(key, {}).get("note") or ""] for key in _m.PREASSESS_SECTIONS]})
    for key in _m.PREASSESS_SECTIONS:
        section = data["sections"].get(key, {})
        if not final:
            blocks.append({"type": "heading", "text": tr[key], "level": 2})
            for ground in section.get("grounds", []):
                blocks.append({"type": "para", "text": (ground.get("text_by_lang") or {}).get(lang) or ground.get("text") or ground["code"]})
            if key == "materials":
                blocks.append({"type": "heading", "text": tr["material_judgments"], "level": 2})
            for item in section.get("materials", []):
                reasons = [tr["risk_" + code] for code in item.get("risk_reasons", [])]
                blocks.append({"type": "para", "text": " · ".join([item["name"],
                    tr["needs_confirmation"] if item["needs_confirmation"] else "PASS", *reasons,
                    *item.get("certificate_numbers", [])])})
            for item in section.get("confirmation_needed", []):
                blocks.append({"type": "para", "text": " · ".join([str(item.get("value", "")),
                    tr["needs_confirmation"], *[tr["risk_" + code] for code in item.get("risk_reasons", [])],
                    *item.get("certificate_numbers", [])])})
            if section.get("suspect_candidates"):
                blocks.append({"type": "heading", "text": tr["suspect_candidates"], "level": 2})
                for item in section["suspect_candidates"]:
                    value = item.get("value")
                    label = tr["empty_value"] if value is None or value == "" else str(value)
                    blocks.append({"type": "para", "text": label + " · " +
                        tr.get("suspect_" + item["suspect"], tr["needs_confirmation"])})
            for step in section.get("process_steps", []):
                blocks.append({"type": "para", "text": step})
    if (data.get("note") or "").strip():
        blocks += [{"type": "heading", "text": tr["reason"], "level": 2},
                   {"type": "para", "text": data["note"]}]
    if verdict == "supplement" and data.get("doc_request_items"):
        blocks.append({"type": "heading", "text": tr["doc_requests"], "level": 2})
        for item in data["doc_request_items"]:
            blocks.append({"type": "para", "text": _doc_label(item.get("doc_type", ""), lang) + " · " + item.get("note", "")})
    import fitz
    pdf = _m._render_pdf_rich(settings["org_name"], blocks, footer=tr["document_no"] + ": " + document_no,
                            fontbuffer=fitz.Font("korea").buffer, literal_text=True)
    with fitz.open(stream=pdf, filetype="pdf") as document:
        document.set_metadata({**document.metadata, "title": tr["report"],
            "subject": document_no, "keywords": "sha256:" + digest})
        if not final:
            for page in document:
                page.insert_font(fontname="pe-korea", fontbuffer=fitz.Font("korea").buffer)
                page.insert_text((95, page.rect.height / 2), "초안 / DRAFT", fontname="pe-korea",
                                 fontsize=48, color=(.7, .2, .2), fill_opacity=.18,
                                 morph=(fitz.Point(95, page.rect.height / 2), fitz.Matrix(30)))
        pdf = document.tobytes(garbage=4, deflate=True)
    return Response(pdf, media_type="application/pdf", headers={
        "Content-Disposition": 'inline; filename="preassess_%s.pdf"' % case_id,
        "Cache-Control": "no-store"})
