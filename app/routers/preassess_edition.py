"""Opt-in pre-assessment edition; persistence uses the existing workflow journal.

The shared upload endpoints still own extraction. No LLM calls, schema changes,
or certification transitions are introduced by the edition.
"""
import base64
import binascii
import hashlib
import hmac
import json
import os
import re
import struct
import threading
import time
import zipfile
import zlib
from copy import deepcopy
from datetime import datetime, timedelta, timezone
from functools import lru_cache
from io import BytesIO
from pathlib import Path
from urllib.parse import unquote, urlsplit
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from fastapi import APIRouter, BackgroundTasks, Depends, Header, HTTPException, Request
from fastapi.responses import JSONResponse, RedirectResponse, Response
from pydantic import BaseModel, ConfigDict, Field, model_validator
from sqlalchemy import literal_column
from typing import Literal
from types import SimpleNamespace
from starlette.concurrency import run_in_threadpool
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.routing import get_route_path

from .. import main as _m, mail_delivery, preassess_materials, measurement_context, measurement_evidence
from .. import preassess_mail, preassess_cases, preassess_reviewer_mail, preassess_facility
from .. import mail_features, material_tiers, preassess_sds, preassess_quick_check as quick_check
from .. import intake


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
_QC_EXTRACT_SEMAPHORE = threading.BoundedSemaphore(1)


@lru_cache(maxsize=1)
def _dictionary():
    return json.loads((_STATIC / "i18n.json").read_text(encoding="utf-8"))


@router.post("/quick-check")
def submit_quick_check(body: quick_check.QuickCheckInput, request: Request,
                       background_tasks: BackgroundTasks, db=Depends(_m.get_db)):
    ip_hash = hashlib.sha256(mail_features._client_ip(request).encode()).hexdigest()
    recipient = quick_check.normalized_mail_recipient(body.email)
    email_hash = hashlib.sha256(recipient.encode()).hexdigest()
    mail_features.rate_limit(("pe-quick-ip", ip_hash), 10)
    mail_features.rate_limit(("pe-quick-email", email_hash), 5)
    result = quick_check.analyze(body.ingredients)
    try:
        mail_delivery.settings()
        mail_status = "queued"
    except HTTPException:
        mail_status = "not_configured"
    if mail_status == "queued":
        domain_hash = hashlib.sha256(recipient.rsplit("@", 1)[1].encode()).hexdigest()
        try:
            mail_features.rate_limit(("pe-quick-domain", domain_hash), 20)
            mail_features.rate_limit(("pe-quick-global",), 60)
        except HTTPException as exc:
            if exc.status_code != 429:
                raise
            mail_status = "rate_limited"
    record = _m.models.PreassessQuickCheck(
        **body.model_dump(exclude={"ingredients", "consent"}), ingredients_raw=body.ingredients,
        result=result, client_ip_hash=ip_hash, mail_status=mail_status)
    db.add(record)
    db.commit()
    db.refresh(record)
    if mail_status == "queued":
        background_tasks.add_task(quick_check.deliver, record.id, _m.SessionLocal, _dictionary())
    return {"id": record.id, "result": result, "mail_status": mail_status,
            "mail_token": quick_check.mail_token(record.id)}


class QuickCheckExtractInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    filename: str = Field(min_length=1, max_length=200)
    file_b64: str


def _quick_check_office_limits(raw):
    """Count actual ZIP output before allowing the shared Office parsers to run.

    ZipExtFile stops at the declared file_size, so reading it alone cannot
    detect a stream whose central-directory size and prefix CRC were forged.
    OOXML uses stored or deflated entries; reject other compression methods.
    """
    maximum, chunk_size, total = 30 * 1024 * 1024, 64 * 1024, 0
    cells = 0
    cell_tag = re.compile(rb"<c(?=[\t\r\n />])")
    header = struct.Struct("<4s5H3I2H")
    try:
        with BytesIO(raw) as source, zipfile.ZipFile(source) as archive:
            infos = archive.infolist()
            if len(infos) > 2000 or sum(info.file_size for info in infos) > maximum:
                raise ValueError("Office archive limit")
            for info in infos:
                intake._check_archive_work()
                if info.flag_bits & 1 or info.compress_type not in (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED):
                    raise ValueError("Unsupported Office entry")
                source.seek(info.header_offset)
                fields = header.unpack(source.read(header.size))
                if fields[0] != b"PK\x03\x04" or fields[2] != info.flag_bits or fields[3] != info.compress_type:
                    raise ValueError("Inconsistent ZIP header")
                if not info.flag_bits & 8 and (fields[6] != info.CRC
                        or fields[7] not in (info.compress_size, 0xffffffff)
                        or fields[8] not in (info.file_size, 0xffffffff)):
                    raise ValueError("Inconsistent ZIP sizes")
                source.seek(fields[9] + fields[10], 1)
                if source.tell() + info.compress_size > len(raw):
                    raise ValueError("Incomplete ZIP entry")
                inflater = zlib.decompressobj(-zlib.MAX_WBITS) if info.compress_type == zipfile.ZIP_DEFLATED else None
                remaining, actual, crc = info.compress_size, 0, 0
                is_sheet = info.filename.startswith("xl/worksheets/") and info.filename.endswith(".xml")
                cell_tail = b""

                def count_output(chunk):
                    nonlocal actual, total, crc, cells, cell_tail
                    intake._check_archive_work()
                    actual += len(chunk)
                    total += len(chunk)
                    if total > maximum or actual > info.file_size:
                        raise ValueError("Office expanded size limit")
                    crc = zlib.crc32(chunk, crc)
                    if is_sheet:
                        # Retain '<c' across output chunks; do not count <cols>
                        # or <conditionalFormatting> as cells.
                        scan = cell_tail + chunk
                        cells += len(cell_tag.findall(scan))
                        cell_tail = scan[-2:]
                        if cells > 100_000:
                            raise ValueError("Office cell limit")

                while remaining:
                    compressed = source.read(min(chunk_size, remaining))
                    if not compressed:
                        raise ValueError("Incomplete ZIP stream")
                    remaining -= len(compressed)
                    pending = compressed
                    while pending:
                        chunk = inflater.decompress(pending, chunk_size) if inflater else pending
                        pending = inflater.unconsumed_tail if inflater else b""
                        count_output(chunk)
                        if inflater and inflater.eof and (inflater.unused_data or pending or remaining):
                            raise ValueError("Trailing ZIP stream")
                if inflater:
                    while not inflater.eof:
                        chunk = inflater.decompress(b"", chunk_size)
                        count_output(chunk)
                        if not chunk and not inflater.eof:
                            raise ValueError("Incomplete ZIP stream")
                    if inflater.unused_data:
                        raise ValueError("Trailing ZIP stream")
                if actual != info.file_size or crc != info.CRC:
                    raise ValueError("Inconsistent ZIP output")
    except (ValueError, OSError, EOFError, struct.error, zipfile.BadZipFile, zlib.error):
        raise HTTPException(422, {"code": "QC_FILE_INVALID"}) from None


def _quick_check_pdf_limits(raw):
    try:
        # Hold the reentrant lock through close, so cleanup cannot start another
        # uncancellable lock wait after the page-count check times out.
        with intake.pdf_access(), intake.pdf_document(stream=raw, filetype="pdf") as document:
            if document.needs_pass or document.is_repaired or document.page_count < 1:
                raise HTTPException(422, {"code": "QC_FILE_INVALID"})
            if document.page_count > 10:
                raise HTTPException(422, {"code": "QC_FILE_TOO_MANY_PAGES"})
    except (HTTPException, intake.IntakeFileTimeout, intake.IntakeTotalTimeout, intake.CancelledError, TimeoutError):
        raise
    except Exception:
        raise HTTPException(422, {"code": "QC_FILE_INVALID"}) from None


@router.post("/quick-check/extract")
def extract_quick_check(body: QuickCheckExtractInput, request: Request):
    _m._check_public_ocr_rate_limit(request)
    ip_hash = hashlib.sha256(mail_features._client_ip(request).encode()).hexdigest()
    try:
        mail_features.rate_limit(("pe-quick-extract-ip", ip_hash), 60)
    except HTTPException as exc:
        if exc.status_code != 429:
            raise
        raise HTTPException(429, {"code": "RATE_LIMITED"}) from None
    ext = Path(body.filename).suffix.lower().lstrip(".")
    if ext not in {"jpg", "jpeg", "png", "pdf", "docx", "xlsx"}:
        raise HTTPException(422, {"code": "QC_FILE_TYPE"})
    if len(body.file_b64) > (_m._PUBLIC_UPLOAD_MAX_BYTES + 2) // 3 * 4:
        raise HTTPException(413, {"code": "QC_FILE_TOO_LARGE"})
    if not _QC_EXTRACT_SEMAPHORE.acquire(blocking=False):
        raise HTTPException(429, {"code": "QC_EXTRACT_BUSY"})
    try:
        deadline = time.monotonic() + 60
        stopped = threading.Event()
        # OCR waits poll the existing cancellation event, not archive deadlines.
        timer = threading.Timer(60, stopped.set)
        timer.daemon = True
        try:
            timer.start()
            with intake._intake_control(stopped, stopped, deadline, deadline):
                try:
                    raw = base64.b64decode(body.file_b64, validate=True)
                except (binascii.Error, ValueError):
                    raise HTTPException(422, {"code": "QC_FILE_INVALID"}) from None
                intake._check_archive_work()
                if len(raw) > _m._PUBLIC_UPLOAD_MAX_BYTES:
                    raise HTTPException(413, {"code": "QC_FILE_TOO_LARGE"})
                if not raw:
                    raise HTTPException(422, {"code": "QC_FILE_INVALID"})
                # Public limits, PDF lock waits and shared validation all use
                # the same deadline. Never pass an untrusted filename onward.
                filename = f"upload.{ext}"
                if ext in {"docx", "xlsx"}:
                    _quick_check_office_limits(raw)
                if ext == "pdf":
                    _quick_check_pdf_limits(raw)
                intake._check_archive_work()
                try:
                    _m._validate_upload_type(raw, filename)
                except HTTPException:
                    intake._check_archive_work()
                    raise HTTPException(422, {"code": "QC_FILE_INVALID"}) from None
                intake._check_archive_work()
                ocr_lines = []
                parsed = (intake.parse_file(filename, raw, ocr_sink=ocr_lines) if ext in {"jpg", "jpeg", "png"}
                          else intake.parse_file(filename, raw))
                intake._check_archive_work()
                parse_fields = getattr(parsed, "parse_fields", {}) or {}
                if parse_fields.get("_ocr_error"):
                    return {"ok": False, "code": "QC_NO_TEXT", "ocr_error": True}
                if ocr_lines:
                    parsed = "\n".join(intake._ocr_kept(ocr_lines))
                if not parsed or not parsed.strip():
                    return {"ok": False, "code": "QC_NO_TEXT"}
                def labeler(text):
                    from ..preassess_line_labels import label_lines

                    intake._check_archive_work()
                    remaining = deadline - time.monotonic()
                    if remaining < 10:
                        return None
                    labels = label_lines(text, timeout=min(25, remaining - 5))
                    intake._check_archive_work()
                    return labels

                ingredients = quick_check.document_ingredients(parsed, labeler=labeler)
                intake._check_archive_work()
                fields = quick_check.document_fields(parsed, ingredient_mode=ingredients["mode"])
                intake._check_archive_work()
                return {"ok": True, **fields, **ingredients,
                        "truncated": ingredients["truncated"] or bool(parse_fields.get("_truncated"))}
        except HTTPException:
            if stopped.is_set() or time.monotonic() >= deadline:
                return {"ok": False, "code": "QC_TIMEOUT"}
            raise
        except (intake.IntakeFileTimeout, intake.IntakeTotalTimeout, TimeoutError):
            return {"ok": False, "code": "QC_TIMEOUT"}
        except Exception:
            # Parser diagnostics can contain document content; do not log or expose them.
            timed_out = stopped.is_set() or time.monotonic() >= deadline
            return {"ok": False, "code": "QC_TIMEOUT" if timed_out else "QC_NO_TEXT"}
        finally:
            timer.cancel()
    finally:
        _QC_EXTRACT_SEMAPHORE.release()


@router.get("/quick-check/{request_id}/mail-status")
def quick_check_mail_status(request_id: str, x_quick_check_token: str = Header(default=""),
                            db=Depends(_m.get_db)):
    if not hmac.compare_digest(x_quick_check_token.encode(), quick_check.mail_token(request_id).encode()):
        raise HTTPException(404, {"code": "NOT_FOUND"})
    record = db.get(_m.models.PreassessQuickCheck, request_id)
    if not record:
        raise HTTPException(404, {"code": "NOT_FOUND"})
    return {"mail_status": record.mail_status}


@router.get("/quick-checks")
def list_quick_checks(user=Depends(_m.auth.get_current_user), db=Depends(_m.get_db)):
    _role(user, "auditor", "admin")
    query = db.query(_m.models.PreassessQuickCheck)
    total = query.count()
    records = query.order_by(_m.models.PreassessQuickCheck.created_at.desc(),
                             _m.models.PreassessQuickCheck.id.desc()).limit(50).all()
    return {"total": total, "items": [{"id": record.id, "company": record.company,
            "product": record.product, "category": record.category, "category_other": record.category_other,
            "recommendation": record.result.get("recommendation"),
            "recommendation_key": record.result.get("recommendation_key"),
            "counts": record.result["counts"], "created_at": record.created_at.isoformat() + "Z"}
            for record in records]}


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
        # 2026-12-21 사용자 지시: 사전심사판에서는 배정과 상관없이 오디터 모두가 확인한다.
        return c
    raise HTTPException(403, {"code": "NOT_AUTHORIZED"})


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
            "org_name": (os.environ.get("GLHAC_PE_ORG_NAME") or "").strip() or "Halal Pre-Assessment",
            "logo_url": os.environ.get("GLHAC_PE_LOGO_URL") or None,
            "default_lang": lang if lang in ("ko", "en", "id") else "ko",
            "timezone": _report_zone().key,
            "upload_max_mb": _m.intake.upload_max_bytes() // (1024 * 1024),
            "doc_types": {lang: _doc_labels(lang) for lang in ("ko", "en", "id")},
            "reviewer_configured": _reviewer(db) is not None}


def _doc_labels(lang):
    # Copy before overriding: shared domain labels must keep their original meaning.
    return {**_m._intake_doc_names(lang),
            "factory_registration": _dictionary()[lang]["production_facility_evidence"]}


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
    return list(dict.fromkeys(key for key in types if key not in ("other", "sjph_manual"))) + ["other"]


def _required_doc_types(c):
    profile = c.profile_ext or {}
    required = _m.intake.doc_requirements(c.pathway, profile.get("country"), c.is_msme,
        c.scheme or "product", c.logistics_scope, profile.get("sector"))["required"]
    # GLHAC prepares SJPH after pre-assessment; all other pathway requirements stay intact.
    return list(dict.fromkeys(key for key in ["nib_business_license", *required] if key != "sjph_manual"))


def _facility_evidence(c, document_rows, lang):
    if "factory_registration" not in _required_doc_types(c):
        return None
    tr = _dictionary()[_intake_lang(lang)]
    status = preassess_facility.status(c, document_rows)
    return {"doc_type": "factory_registration", "status": status,
            "label": tr["production_facility_evidence"],
            "status_label": tr["checklist_" + status],
            "description": tr["production_facility_requirement"]}


def startup_warning():
    if enabled():
        with _m.SessionLocal() as db:
            if _reviewer(db) is None:
                _m.log.warning("PE_REVIEWER_NOT_CONFIGURED: GLHAC_PE_REVIEWER must name an existing auditor or admin")
        _start_intake_notice_reaper()
        resume_requested_submissions()


def install(app):
    app.include_router(router)
    app.add_middleware(EditionMiddleware)
    app.router.add_event_handler("startup", startup_warning)
    app.mount("/pre", _m.NoCacheStaticFiles(directory=str(_STATIC), html=True), name="preassess")


def _latest(db, case_id, action):
    if action == "pe.draft":
        drafts = _drafts(db, case_id)
        return drafts[-1] if drafts else None
    if action in ("pe.submit_requested", "pe.submit_completed"):
        return max(db.query(_m.models.WorkflowEvent).filter_by(case_id=case_id, action=action),
                   key=lambda e: ((e.payload or {}).get("request_sequence", 0), e.created_at, e.event_id), default=None)
    tie = (literal_column("workflow_event.rowid") if db.get_bind().dialect.name == "sqlite"
           else _m.models.WorkflowEvent.event_id)
    return (db.query(_m.models.WorkflowEvent).filter_by(case_id=case_id, action=action)
            .order_by(_m.models.WorkflowEvent.created_at.desc(), tie.desc()).first())


def _drafts(db, case_id):
    drafts = (db.query(_m.models.WorkflowEvent).filter_by(case_id=case_id, action="pe.draft")
              .order_by(_m.models.WorkflowEvent.created_at, _m.models.WorkflowEvent.event_id).all())
    # Existing drafts retain their historical order. New submissions get an
    # explicit sequence under the case lock, including when the clock is fixed.
    return sorted(drafts, key=lambda event: (bool((event.payload or {}).get("draft_sequence")),
                  (event.payload or {}).get("draft_sequence", 0), event.created_at, event.event_id))


def guard_submission(db, case_id, *, locked=False):
    """Called at the boundary and again in the upload write transaction."""
    c = None if locked else _m._lock_case(db, case_id)
    if c:
        _m._assert_case_open(c)
    final = _latest(db, case_id, "pe.finalized")
    if final and (final.payload or {}).get("verdict") in ("ready", "reject"):
        raise HTTPException(409, {"code": "ALREADY_FINALIZED"})
    return c


def _documents(db, case_id):
    return (db.query(_m.models.DocumentAsset).filter_by(case_id=case_id)
            .order_by(_m.models.DocumentAsset.created_at, _m.models.DocumentAsset.document_id).all())


def _unique_documents(docs):
    """Count bytes once, but union extraction evidence from every copy."""
    unique, duplicates, hashes = [], {}, {}
    for doc in docs:
        hashes.setdefault(doc.file_hash or ("id", doc.document_id), []).append(doc)

    def quality(doc):
        fields = doc.fields or {}
        errors = any(fields.get(k) for k in ("_ocr_error", "_llm_error", "_parse_error", "_empty"))
        extracted = sum(len(fields.get(k) or []) for k in ("material_names", "product_names", "measurements"))
        extracted += sum(len(form.get(k) or []) for form in fields.get("_sheet_forms", []) for k in ("materials", "products"))
        extracted += len((fields.get("_tail_screening") or {}).get("risk_hits", []))
        return (not errors, extracted, doc.doc_type != "other", len(doc.text_full or doc.text_excerpt or ""),
                doc.confidence is not None)

    def union(first, second):
        if isinstance(first, dict) and isinstance(second, dict):
            return {k: union(first[k], second[k]) if k in first and k in second else
                    deepcopy(first[k] if k in first else second[k]) for k in first.keys() | second.keys()}
        if isinstance(first, list) and isinstance(second, list):
            return first + [deepcopy(v) for v in second if v not in first]
        return deepcopy(first if first is not None else second)

    for copies in hashes.values():
        if len(copies) == 1:
            unique.append(copies[0])
            continue
        representative = max(copies, key=quality)
        ordered = [representative, *[d for d in copies if d is not representative]]
        fields = deepcopy(representative.fields or {})
        for doc in ordered[1:]:
            fields = union(fields, doc.fields or {})
            duplicates[doc.document_id] = representative.document_id
        # An unsuccessful copy's diagnostics must not replace the successful
        # extraction, while its risk candidates and source rows remain in union.
        for key in ("_ocr_error", "_llm_error", "_parse_error", "_empty"):
            if not (representative.fields or {}).get(key):
                fields.pop(key, None)
        # Scalar representatives cannot overwrite a conflicting observation in
        # another parse of the same bytes. Keep the complete distinct set.
        measurements, metadata = {}, {}
        for copy in ordered:
            for key, value in ((copy.fields or {}).get("measurements") or {}).items():
                if key not in _m.QUANT_CRITERIA:
                    continue
                meta = ((copy.fields or {}).get("measurements_meta") or {}).get(key) or {}
                observations = meta.get("observations") or [{"value": value, **meta}]
                target = metadata.setdefault(key, [])
                target.extend(deepcopy(item) for item in observations if item not in target)
        for key, observations in metadata.items():
            chosen = max(observations, key=lambda item: (
                _m._QUANT_RANK.get(_m._quant_verdict(key, item.get("value"), item), 1),
                item.get("value") if item.get("value") is not None else float('-inf')))
            measurements[key] = chosen.get("value")
            fields.setdefault("measurements_meta", {})[key] = {
                **{k: v for k, v in chosen.items() if k != "value"}, "observations": observations}
        if measurements:
            fields["measurements"] = {**fields.get("measurements", {}), **measurements}
        fields["_duplicate_document_ids"] = list(dict.fromkeys(
            did for d in copies for did in [d.document_id, *(d.fields or {}).get("_duplicate_document_ids", [])]))
        fields["_source_groups"] = list(dict.fromkeys(group for d in copies
            for group in (d.fields or {}).get("_source_groups", [preassess_materials.source_group(d)[0]])))
        # A detached, read-only view for draft/intake computation; never persisted.
        merged = SimpleNamespace(**{**{k: getattr(representative, k)
                                       for k in _m.models.DocumentAsset.__table__.columns.keys()},
                                    "fields": fields,
                                    "text_full": "\n".join(dict.fromkeys(
                                        d.text_full or d.text_excerpt or "" for d in ordered))})
        unique.append(merged)
    return unique, duplicates


def _measurement_source(db, row):
    doc = db.get(_m.models.DocumentAsset, row.document_id) if row.document_id else None
    meta = measurement_evidence.metadata(row)
    strong = measurement_evidence.strong_evidence(row, doc)
    context = {}
    if doc and (not meta.get("evidence") or not meta.get("state")):
        text = doc.text_full or doc.text_excerpt or ""
        context = measurement_context.locate(row.param_key, {**meta, "value": row.value}, text,
            measurement_context.lines(text, doc.doc_type, doc.filename, doc.fields))
    return {"test_result": strong, "strong_evidence": strong,
            "evidence": meta.get("context_evidence") or meta.get("evidence") or meta.get("raw") or context.get("evidence") or "",
            "line": meta.get("line") or context.get("line"),
            "filename": doc.filename if doc else "-",
            "reason": meta.get("context_reason") or context.get("reason"),
            "reason_code": meta.get("reason") or (None if strong else "plain_text_only"),
            "reason_text": meta.get("reason_text") or ("" if strong else "구조화 결과 셀 확인 필요"),
            "state": meta.get("state") or ("confirmed" if strong else "needs_review")}


def _edition_measurement_verdict(db, row):
    doc = db.get(_m.models.DocumentAsset, row.document_id) if row.document_id else None
    return measurement_evidence.verdict(row, doc)


def _edition_measurements(db, case_id, docs):
    document_ids = {did for d in docs for did in [d.document_id, *(d.fields or {}).get("_duplicate_document_ids", [])]}
    measurements = {}
    def rank(row):
        # Verdicts are all "review" in the edition; a suspected fail must still
        # be the representative, then the larger value.
        return (measurement_evidence.numeric_verdict(row) == "fail",
                _m._QUANT_RANK[_edition_measurement_verdict(db, row)],
                row.value if row.value is not None else float('-inf'))
    for row in db.query(_m.models.MaterialMeasurement).filter_by(case_id=case_id):
        if row.param_key not in _m.QUANT_CRITERIA or (row.document_id and row.document_id not in document_ids):
            continue
        if row.param_key not in measurements or rank(row) > rank(measurements[row.param_key]):
            measurements[row.param_key] = row
    return measurements


_ATTACHMENT_STATUSES = {**dict.fromkeys((".mp4", ".mov", ".webm", ".m4v"), "attached"),
                        **dict.fromkeys((".hwp", ".doc", ".xls"), "unsupported")}


def attachment_status(filename):
    return _ATTACHMENT_STATUSES.get(Path(filename or "").suffix.lower())


def _busy(docs):
    # NULL confidence also covers queue overflow / disabled / other worker processes.
    docs = [d for d in _unique_documents(docs)[0] if not attachment_status(d.filename) and d.doc_type != "product_photo"]
    return _m._problem_documents_busy(docs) or any(
        d.confidence is None and not any((d.fields or {}).get(key)
            for key in ("_ocr_error", "_llm_error", "_parse_error", "_empty")) for d in docs)


def _revision(db, case_id, docs):
    docs = _unique_documents(docs)[0]
    materials = _m.sm.materials(db, case_id)
    value = {"documents": [[d.document_id, d.row_version, d.file_hash, d.confidence, d.fields]
                           for d in docs],
             "materials": sorted([[m.material_id, m.name, m.screen_result, m.screen_status,
                                    m.evidence_provided, m.source_known, m.source, m.cert, m.cert_no] for m in materials]),
             "quant": [{"param_key": key, "verdict": _m._measurement_verdict(row), "value": row.value,
                        "measurement_id": row.measurement_id, "document_id": row.document_id}
                       for key, row in sorted(_edition_measurements(db, case_id, docs).items())]}
    return hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=False, default=str).encode()).hexdigest()


def _review_outdated(db, c, draft, docs):
    return preassess_cases.documents_changed(db, c, draft, docs)


def _intake_sources(db, c, docs):
    """Shared stored intake facts; retain candidates without deciding eligibility."""
    all_docs = docs
    docs, duplicates = _unique_documents(docs)
    aggregate = _m.aggregate_document_fields(docs)
    for doc in docs:
        for product in _report_products(doc, c.company_name):
            if product not in aggregate["products"]:
                aggregate["products"].append(product)
    pending = [dict(item) for item in _m._pending_extractions(db, c.case_id)
               if item.get("kind") == "material_names"]
    for item in pending:
        item["document_id"] = duplicates.get(item.get("document_id"), item.get("document_id"))
    report_ids = {d.document_id for d in docs if d.doc_type == "coa_msds" and
                  (d.fields or {}).get("_manufacturing_report")}
    for item in pending:
        if item.get("document_id") in report_ids and item.get("suspect") == "non_material_document":
            item.pop("suspect", None)
            item.pop("suspect_reason", None)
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
    materials = _m.sm.materials(db, c.case_id)
    certificate_links = {(duplicates.get(link.document_id, link.document_id), link.material_id) for link in
                         db.query(_m.models.MaterialEvidenceLink).filter_by(case_id=c.case_id)}
    certificate_links.update((duplicates.get(d.document_id, d.document_id), d.material_id)
                             for d in all_docs if d.doc_type == "halal_certificate" and d.material_id)
    # Both views use the same receipt facts: table mentions, stored numbers and
    # explicit document links. None of these establish certificate validity.
    for material in sorted(materials, key=lambda m: (m.name, m.material_id)):
        numbers = certificate_numbers.setdefault(_m.intake._norm_key(material.name), [])
        linked_numbers = [material.cert_no]
        for doc in docs:
            if doc.doc_type == "halal_certificate" and (doc.material_id == material.material_id or
                    (doc.document_id, material.material_id) in certificate_links):
                linked_numbers.append((doc.fields or {}).get("cert_no") or (doc.fields or {}).get("certificate_no"))
        for number in linked_numbers:
            if (isinstance(number, str) and number.strip() and
                    _m.intake._material_suspicion(number).get("suspect") != "empty" and number.strip() not in numbers):
                numbers.append(number.strip())
    for item in pending:
        numbers = certificate_numbers.get(_m.intake._norm_key(str(item.get("value") or "")), [])
        if numbers and not item.get("suspect"):
            item.update(certificate_numbers=numbers, risk_reasons=["cert_number_present"])
    pending.sort(key=lambda item: (str(item.get("document_id", "")), str(item.get("value", ""))))
    return {"docs": docs, "all_docs": all_docs, "duplicates": duplicates, "aggregate": aggregate, "pending": pending,
            "certificate_numbers": certificate_numbers, "materials": materials,
            "certificate_links": certificate_links}


def _build_draft(db, c, docs, *, sources=None):
    """Read existing deterministic verdicts; keep all conclusions staff-only."""
    ontology_index = material_tiers.build_ontology_index(db)
    sources = sources or _intake_sources(db, c, docs)
    docs = sources["docs"]
    aggregate, pending = sources["aggregate"], sources["pending"]
    presentation = preassess_materials.project(sources)
    material_rows = presentation["rows"]
    reasons = []
    doc_issues = []
    for doc in docs:
        status = attachment_status(doc.filename)
        reading_status = _document_data(doc, "ko")["status"]
        if doc.doc_type == "product_photo" and reading_status == "attached":
            continue
        if status == "attached":
            continue
        if status == "unsupported":
            doc_issues.append({**_ground("documents", "UNSUPPORTED_FORMAT", "intake_action_unsupported",
                                        filename=doc.filename), "document_id": doc.document_id,
                               "filename": doc.filename})
            continue
        if reading_status == "unrecognized":
            doc_issues.append({**_ground("documents", "UNRECOGNIZED_DOCUMENT", "intake_action_unrecognized",
                                        filename=doc.filename), "document_id": doc.document_id,
                               "filename": doc.filename})
        problems = _m._problem_document_reasons(doc)
        if reading_status == "unreadable" and not problems:
            problems = [{"code": "EMPTY_TEXT", "params": {}}]
        for issue in problems:
            reason = {"section": "documents", "code": issue["code"],
                      "document_id": doc.document_id, "filename": doc.filename,
                      "params": deepcopy(issue.get("params") or {}),
                      "text": _m._problem_document_explanation(issue, "ko"),
                      "text_by_lang": {lang: _m._problem_document_explanation(issue, lang)
                                       for lang in ("ko", "en", "id")}}
            if issue["code"] == "OWNERSHIP_MISMATCH":
                reason["conflicts"] = [deepcopy(row) for row in
                    ((doc.fields or {}).get("_autofill") or {}).get("conflicts", [])
                    if row.get("status") == "pending"]
                owners = list(dict.fromkeys(" / ".join(str(row[k]) for k in ("used_by", "used_case_id") if row.get(k))
                    for row in reason["conflicts"] if row.get("code") == "NIB_ALREADY_USED"))
                if owners:
                    for lang in reason["text_by_lang"]:
                        reason["text_by_lang"][lang] += " [" + "; ".join(owners) + "]"
                    reason["text"] = reason["text_by_lang"]["ko"]
            doc_issues.append(reason)
        text = doc.text_full or doc.text_excerpt or ""
        if doc.doc_type == "halal_certificate" and _m.intake.bpjph_no_expiry_format(text, doc.fields):
            reasons.append({**_ground("documents", "CERT_NO_EXPIRY_BPJPH", "certificate_no_expiry_bpjph"),
                            "document_id": doc.document_id, "filename": doc.filename,
                            "blocking": False, "severity": "info",
                            "evidence": (doc.fields or {}).get("_certificate_validity")})
        report = (doc.fields or {}).get("_manufacturing_report")
        if report:
            info = {**_ground("documents", "MANUFACTURING_REPORT", "manufacturing_report_evidence"),
                    "document_id": doc.document_id, "filename": doc.filename,
                    "evidence": report, "blocking": False, "severity": "info"}
            reasons.append(info)
            if not report.get("composition_read"):
                doc_issues.append({**_ground("documents", "MANUFACTURING_COMPOSITION_UNREAD", "manufacturing_composition_unread"),
                                   "document_id": doc.document_id, "filename": doc.filename})
    reasons.extend(doc_issues)
    registration_missing = not any(d.doc_type == "nib_business_license" for d in docs)
    if registration_missing:
        reasons.append(_ground("documents", "BUSINESS_REGISTRATION_MISSING", "business_registration_missing"))
    if (preassess_facility.status(c, [_document_data(d, "ko") for d in docs]) == "alternative"
            and "factory_registration" in _required_doc_types(c)):
        reasons.append({**_ground("documents", "PRODUCTION_FACILITY_ADDRESS_REVIEW", "production_facility_review"),
                        "doc_type": "factory_registration", "priority": "high", "blocking": False})
    reasons.append(_ground("documents", "DOCUMENTS_ANALYZED", "documents_analyzed", count=len(docs)))
    # Evidence tiers and stored main-assessment BLOCKs remain advisory here.
    registered = {m.material_id: m for m in sources.get("materials", [])}
    restrictions = []
    by_document = {d.document_id: d for d in docs if d.document_id}
    original_documents = {}
    for original in sources.get("all_docs", docs):
        did = sources.get("duplicates", {}).get(original.document_id, original.document_id)
        original_documents.setdefault(did, []).append(original)
    alcohol_reviews, blocked_reviews = {}, set()

    def alcohol_evidence(document_id, restriction, name, evidence=None):
        doc = by_document.get(document_id) if document_id else None
        if not doc:
            return []
        try:
            # Duplicate projection may build text_full from excerpts. Check
            # original inputs before trusting that synthetic combined body.
            originals = original_documents.get(document_id, [])
            if not originals or any(not preassess_sds.complete_document(d.text_full, d.fields)
                                    for d in originals):
                return []
            return preassess_sds.processing_aid_alcohol_evidence(
                doc.text_full, restriction.get("uid"), name=name, evidence=evidence, fields=doc.fields,
                ontology_index=ontology_index)
        except Exception:
            return []  # An unavailable document-wide decision cannot grant an exception.

    def remember_alcohol_review(restriction, document_id, name, evidence):
        key = (document_id, restriction["uid"])
        ground = alcohol_reviews.setdefault(key, {
            **_ground("materials", "PROCESSING_AID_ALCOHOL_REVIEW", "processing_aid_alcohol_review"),
            "uid": restriction["uid"], "name": name, "document_id": document_id,
            "filename": by_document[document_id].filename, "evidence": [],
            "review_restrictions": [restriction], "blocking": False, "priority": "high"})
        ground["evidence"] = list(dict.fromkeys([*ground["evidence"], *evidence]))

    for row in material_rows:
        matches = {}
        candidates = [registered[mid] for mid in row.get("material_ids", []) if mid in registered]
        candidates += [SimpleNamespace(name=name, note="", matched_uid=None, e_number=None)
                       for name in dict.fromkeys([row.get("name", ""), *row.get("original_names", [])]) if name]
        for material in candidates:
            matches.update((r["uid"], r) for r in material_tiers.preassessment_restrictions(
                db, material, ontology_index=ontology_index))
        row_sources = row.get("sources") or []
        source_evidence = {(r["uid"], i): alcohol_evidence(source.get("document_id"), r,
            source.get("original_name") or row.get("name", ""))
            for r in matches.values() for i, source in enumerate(row_sources)}
        processing_aid = bool(row_sources and not row.get("registered") and not row.get("material_ids")
                              and source_evidence and all(source_evidence.values()))
        blocking, review = material_tiers.split_processing_aid_alcohol(
            matches.values(), processing_aid=processing_aid, ontology_index=ontology_index)
        row["restrictions"] = blocking
        row["review_restrictions"] = review
        restrictions.extend({**r, "name": row.get("name", ""), "material_ids": row.get("material_ids", [])}
                            for r in blocking)
        blocked_reviews.update((s.get("document_id"), r["uid"]) for s in row_sources for r in blocking)
        for restriction in review:
            for i, source in enumerate(row_sources):
                remember_alcohol_review(restriction, source["document_id"], row.get("name", ""),
                                        source_evidence[(restriction["uid"], i)])
    # Only reproduced source evidence can restrict a case; stale keywords,
    # negative declarations and unrelated SDS contexts stay informational.
    for finding in presentation["risk_keywords"]:
        if finding.get("disposition") != "risk_keyword":
            continue
        evidence = finding.get("evidence") or []
        text = "; ".join(evidence) if isinstance(evidence, list) else evidence
        matches = material_tiers.preassessment_restrictions(db, SimpleNamespace(
            name=text, note="", matched_uid=finding.get("uid"), e_number=None), ontology_index=ontology_index)
        located = alcohol_evidence(finding.get("document_id"), finding, finding.get("name", ""), evidence or None)
        processing_aid = bool(located and finding.get("uid") and
            all(r["uid"] == finding["uid"] and (finding.get("document_id"), r["uid"]) not in blocked_reviews
                for r in matches))
        blocking, review = material_tiers.split_processing_aid_alcohol(
            matches, processing_aid=processing_aid, ontology_index=ontology_index)
        finding["restrictions"] = blocking
        finding["review_restrictions"] = review
        for restriction in blocking:
            restrictions.append({**restriction, "name": finding.get("name", ""),
                                 "document_id": finding.get("document_id"), "filename": finding.get("filename"),
                                 "evidence": evidence})
        blocked_reviews.update((finding.get("document_id"), r["uid"]) for r in blocking)
        for restriction in review:
            remember_alcohol_review(restriction, finding["document_id"], finding.get("name", ""), located)
    # Finalize only after every source path has spoken. Merged rows can connect
    # several documents, so propagate revoked reviews until no decision changes.
    decisions = [(row, [s.get("document_id") for s in row.get("sources", [])]) for row in material_rows]
    decisions += [(finding, [finding.get("document_id")]) for finding in presentation["risk_keywords"]]
    changed = True
    while changed:
        changed = False
        for item, document_ids in decisions:
            revoked = [r for r in item.get("review_restrictions", [])
                       if any((did, r["uid"]) in blocked_reviews for did in document_ids)]
            if not revoked:
                continue
            changed = True
            item["review_restrictions"] = [r for r in item["review_restrictions"] if r not in revoked]
            item["restrictions"].extend(revoked)
            restrictions.extend({**r, "name": item.get("name", ""),
                                 **{k: item[k] for k in ("material_ids", "document_id", "filename", "evidence")
                                    if k in item}} for r in revoked)
            blocked_reviews.update((did, r["uid"]) for did in document_ids for r in revoked)
    for row in material_rows:
        row["preassessment_verdict"] = "supplement" if row["restrictions"] else "ready"
    reasons.extend(ground for key, ground in alcohol_reviews.items() if key not in blocked_reviews)
    measurements = _edition_measurements(db, c.case_id, docs)
    halal_parameters = {"ethanol_pct", "pork_dna"}
    exclusions = []
    for doc in docs:
        fields, _ = measurement_context.filter_fields(doc.fields or {}, doc.text_full or doc.text_excerpt or "",
                                                     doc.doc_type, doc.filename)
        for item in fields.get(measurement_context.EXCLUSIONS, []):
            exclusions.append({**item, "document_id": doc.document_id, "filename": doc.filename})
    halal_reviews = []
    source_ids = {d.document_id for d in sources["all_docs"]}
    for row in db.query(_m.models.MaterialMeasurement).filter_by(case_id=c.case_id):
        if row.param_key not in halal_parameters or (row.document_id and row.document_id not in source_ids):
            continue
        source = _measurement_source(db, row)
        if not source["test_result"] or source["reason"]:
            halal_reviews.append({"param_key": row.param_key, "value": row.value, "document_id": row.document_id,
                                  "measurement_id": row.measurement_id, **source})
            if source["reason"]:
                item = measurement_context.exclusion(row.param_key, {"value": row.value}, source, source["filename"])
                measurement_context.append_exclusion(exclusions, {**item, "document_id": row.document_id})
    halal_reviews.extend(item for item in exclusions if item["param_key"] in halal_parameters)
    # 측정값으로는 부적합을 자동 확정하지 않는다(사용자 결정 2026-12-11). 수치상 할랄
    # 기준 초과 의심은 맨 앞 근거로 드러내고, 확정은 담당자가 한다.
    # Every stored row, not only the per-parameter representative: several
    # certificates or materials may each exceed a halal limit.
    document_ids = {did for d in docs for did in [d.document_id, *(d.fields or {}).get("_duplicate_document_ids", [])]}
    suspected = [(row.param_key, row) for row in sorted(
                     db.query(_m.models.MaterialMeasurement).filter_by(case_id=c.case_id),
                     key=lambda r: str(r.measurement_id or ""))
                 if row.param_key in halal_parameters
                 and (not row.document_id or row.document_id in document_ids)
                 and measurement_evidence.numeric_verdict(row) == "fail"]
    for key, row in suspected:
        doc = next((d for d in docs if d.document_id == row.document_id), None)
        source = _measurement_source(db, row)
        reasons.append({**_ground("materials", "HALAL_MEASUREMENT_SUSPECTED_FAIL", "halal_measurement_suspected_fail",
                                  filename=doc.filename if doc else "-", parameter=key,
                                  value=row.value if row.value is not None else "—",
                                  evidence=source.get("evidence") or "-"),
                        "document_id": row.document_id, "measurement_id": row.measurement_id,
                        "param_key": key, "value": row.value, "priority": "high",
                        "filename": doc.filename if doc else None, "blocking": source["strong_evidence"]})
    material_verdict = "supplement" if restrictions or any(
        r.get("blocking") for r in reasons if r["code"] == "HALAL_MEASUREMENT_SUSPECTED_FAIL") else "ready"
    reasons.append({**_ground("materials", "PREASSESSMENT_RESTRICTED" if material_verdict == "supplement"
                              else "PREASSESSMENT_PASSED", "preassessment_" + material_verdict),
                    "blocking": material_verdict == "supplement", "restrictions": restrictions})
    reasons.append(_ground("materials", "PREASSESSMENT_EVIDENCE_GUIDANCE", "preassessment_evidence_hint"))
    seen_reviews = set()
    for item in halal_reviews:
        signature = tuple(item.get(k) for k in ("document_id", "param_key", "value", "evidence"))
        if signature in seen_reviews:
            continue
        seen_reviews.add(signature)
        reasons.append({**_ground("materials", "HALAL_MEASUREMENT_SOURCE_REVIEW", "halal_measurement_source_review",
            filename=item["filename"], parameter=item["param_key"], value=item["value"] if item["value"] is not None else "—",
            evidence=(item.get("evidence") or "-") + " · " + (item.get("reason_text") or item.get("reason") or "")),
            **{k: item.get(k) for k in ("document_id", "filename", "param_key", "value", "evidence", "reason_code", "reason_text", "state")}})
    for key, row in measurements.items():
        verdict = _edition_measurement_verdict(db, row)
        if verdict == "pass":
            continue
        issue = {"param_key": key, "code": "MEASUREMENT_FAILED" if verdict == "fail" else "MEASUREMENT_REVIEW_REQUIRED",
                 "document_id": row.document_id, "measurement_id": row.measurement_id}
        if issue["param_key"] not in halal_parameters:
            doc = next((d for d in docs if d.document_id == row.document_id), None)
            reasons.append({**_ground("materials", "NON_HALAL_MEASUREMENT_REVIEW", "non_halal_measurement_review",
                filename=doc.filename if doc else "-", parameter=key), **issue,
                "code": "NON_HALAL_MEASUREMENT_REVIEW", "filename": doc.filename if doc else None,
                "parameter": key})
            continue
        source = _measurement_source(db, row)
        ground = {**_ground("materials", issue["code"], "measurement_review", parameter=issue["param_key"]),
                  "document_id": issue["document_id"], "measurement_id": issue["measurement_id"],
                  **source, "param_key": key, "value": row.value}
        try:
            meta = json.loads(row.note or "{}").get("measurement_meta", {})
        except (ValueError, AttributeError):
            meta = {}
        if meta.get("reason") == "not_in_source":
            ground.update(value=row.value, previous_verdict=meta.get("previous_verdict"), source_review="원문 근거 미확인")
            for lang, label in (("ko", "원문 근거 미확인 · 기존값/판정"),
                                ("en", "Source evidence unconfirmed · previous value/verdict"),
                                ("id", "Bukti sumber belum dikonfirmasi · nilai/hasil sebelumnya")):
                ground["text_by_lang"][lang] += f" · {label}: {meta.get('previous_value')} / {meta.get('previous_verdict')}"
            ground["text"] = ground["text_by_lang"]["ko"]
        reasons.append(ground)
    reasons.append(_ground("materials", "MATERIAL_RESULTS", "material_results", count=len(material_rows)))
    process_steps = list(dict.fromkeys(clean for d in docs if d.doc_type == "process_flow"
        for step in _m.intake._normalise_names((d.fields or {}).get("process_steps"))
        if (clean := " · ".join(part.strip() for part in step.split("|") if part.strip()))))
    process_docs = [d.document_id for d in docs if d.doc_type == "process_flow"]
    process_attached = any(d.doc_type == "process_flow" and attachment_status(d.filename) == "attached"
                           for d in docs)
    process_ok = bool(process_docs and (process_steps or process_attached)) and not any(
        r["document_id"] in process_docs for r in doc_issues)
    if not process_ok:
        reasons.append(_ground("process", "PROCESS_REVIEW", "process_review"))
    elif process_steps:
        reasons.append(_ground("process", "PROCESS_EXTRACTED", "process_extracted", count=len(process_steps)))
    else:
        reasons.append(_ground("process", "PROCESS_ATTACHED", "intake_doc_attached"))
    for reason in reasons:
        reason.setdefault("blocking", False)
    verdicts = {"documents": "ready", "materials": material_verdict, "process": "ready"}
    sections = {key: {"verdict": verdicts[key], "ok": verdicts[key] == "ready", "note": "",
                      "grounds": [r for r in reasons if r["section"] == key]}
                for key in _m.PREASSESS_SECTIONS}
    sections["materials"].update(materials=[r for r in material_rows if r["registered"]],
        confirmation_needed=[r for r in material_rows if not r["registered"]],
        material_groups=presentation["groups"], suspect_candidates=presentation["suspects"],
        risk_keywords=presentation["risk_keywords"], negative_declarations=presentation["negative_declarations"],
        context_exclusions=presentation.get("context_exclusions", []) + exclusions,
        other_measurements=[{"param_key": row.param_key, "value": row.value, "unit": row.unit,
            "verdict": _edition_measurement_verdict(db, row), "document_id": row.document_id,
            "measurement_id": row.measurement_id, **_measurement_source(db, row)}
            for row in db.query(_m.models.MaterialMeasurement).filter_by(case_id=c.case_id)
            if row.param_key not in halal_parameters and (not row.document_id or row.document_id in source_ids)])
    sections["process"].update(process_steps=process_steps, document_ids=process_docs)
    sections["documents"]["review_required"] = bool(doc_issues or registration_missing)
    sections["process"]["review_required"] = not process_ok
    overall = material_verdict
    return {"draft_status": "draft", "sections": sections, "recommendation": overall,
            "recommendation_key": "preassessment_" + overall,
            "grounds": reasons, "source_revision": _revision(db, c.case_id, docs),
            "document_ids": [d.document_id for d in docs],
            "extracted_material_names": aggregate.get("materials", [])}


def _intake_lang(lang=None):
    lang = lang or os.environ.get("GLHAC_PE_DEFAULT_LANG", "ko")
    return lang if lang in ("ko", "en", "id") else "ko"


def _report_products(doc, company_name):
    from ..manufacturing_report import owned_products
    return owned_products((doc.fields or {}).get("_manufacturing_report"), company_name, _m.intake.company_key)


def _document_data(doc, lang, duplicate_of=None, *, company_name=None):
    """One reading status for the checklist, file list, receipt and email."""
    tr = _dictionary()[_intake_lang(lang)]
    status = attachment_status(doc.filename)
    text = doc.text_full if doc.text_full is not None else doc.text_excerpt
    if (doc.doc_type == "product_photo" and (text or "").strip()
            and not any((doc.fields or {}).get(key) for key in ("_ocr_error", "_empty", "_parse_error"))):
        status = "attached"
    if not status:
        if _busy([doc]):
            status = "pending"
        elif (doc.fields or {}).get("_parse_error"):
            status = "failed"
        elif (doc.fields or {}).get("_ocr_error") or (doc.fields or {}).get("_empty") or not (text or "").strip():
            status = "unreadable"
        else:
            status = ("recognized" if doc.doc_type in _m.intake.DOC_TYPES_ALL and doc.doc_type != "other"
                      else "unrecognized")
    if duplicate_of:
        status = "duplicate"
    label_key = ("intake_doc_photo_review" if status == "attached" and doc.doc_type == "product_photo"
                 and doc.confidence is not None and doc.confidence < .5 else "intake_doc_" + status)
    return {"document_id": doc.document_id, "filename": doc.filename, "doc_type": doc.doc_type,
            "label": _doc_label(doc.doc_type, _intake_lang(lang)) or tr["other"],
            "status": status, "status_label": tr[label_key],
            **({"identity_check": True, "identity_message": tr["nib_check_required"]}
               if any(row.get("code") == "NIB_ALREADY_USED" and row.get("status") == "pending"
                      for row in ((doc.fields or {}).get("_autofill") or {}).get("conflicts", [])) else {}),
            "auxiliary_doc_types": ["product_list"] if (_report_products(doc, company_name) or
                any(f.get("products") for f in (doc.fields or {}).get("_sheet_forms", []) if f.get("form") in (3, 4))) else [],
            **({"duplicate_of": duplicate_of} if duplicate_of else {})}


def _intake_check(db, c, lang, *, sources=None):
    """Public receipt facts only, including certificate invalidity, never halal judgments."""
    lang = _intake_lang(lang)
    tr = _dictionary()[lang]
    sources = sources or _intake_sources(db, c, _documents(db, c.case_id))
    docs, actions = sources["docs"], []
    document_rows = [_document_data(doc, lang, sources.get("duplicates", {}).get(doc.document_id), company_name=c.company_name)
                     for doc in sources.get("all_docs", docs)]
    for row in document_rows:
        status = row["status"]
        if status in ("unreadable", "unsupported", "failed"):
            actions.append({"code": "document_" + status, "document_id": row["document_id"],
                            "text": tr["intake_action_" + status].format(filename=row["filename"])})
        if row.get("identity_check"):
            actions.append({"code": "identity_check", "document_id": row["document_id"],
                            "text": row["identity_message"]})
    from ..cert_verify import certificate_evidence_issues
    renewals = {"invalid_status": []}
    for doc in docs:
        fields, text = doc.fields or {}, doc.text_full or doc.text_excerpt or ""
        if doc.doc_type != "halal_certificate" and not ((fields.get("_cert_not_valid") or
                _m.intake.certificate_invalid_marker(doc.filename, text)) and
                re.search(r"halal|할랄", doc.filename + "\n" + text, re.I)):
            continue
        issues = certificate_evidence_issues({"doc_type": doc.doc_type, "fields": fields,
                                             "text": text, "filename": doc.filename})
        reason = "invalid_status" if "invalid_status" in issues else None
        if reason:
            number = fields.get("cert_no")
            if not isinstance(number, str) or not number.strip():
                number = _m.intake._deterministic_fields("halal_certificate", text).get("cert_no")
            renewals[reason].append({"document_id": doc.document_id, "filename": doc.filename, "cert_no": number})
    for reason, certificates in renewals.items():
        if certificates:
            names = ", ".join(row["filename"] + (" / " + row["cert_no"] if row["cert_no"] else "") for row in certificates)
            actions.append({"code": "certificate_renewal", "reason": reason, "documents": certificates,
                            "text": tr["intake_action_certificate_" + reason].format(names=names)})
    company = {"filled": [], "empty": []}
    # Report only persisted applicant fields, never unaccepted supplier/extraction candidates.
    for key in ("company_name", "nib", "responsible_person", "email", "phone", "office_phone", "address",
                "factory_reg_no", "factory_address"):
        value = (c.profile_ext or {}).get(key) if key == "office_phone" else getattr(c, key)
        if key == "company_name" and company_name_pending(value):
            value = None
        filled = bool(value and str(value).strip())
        company["filled" if filled else "empty"].append(
            {"field": key, "label": tr["intake_field_" + key], "value": value if filled else None})
    presentation = preassess_materials.project(sources)
    reviewer_values = {_m.intake._norm_key(str(p.get("value") or "")) for p in presentation["suspects"]}
    registered, confirmation, evidence_needed, name_needed, packaging_needed, source_needed = [], [], [], [], [], []
    for candidate in presentation["rows"]:
        # Public receipt only: no screen verdicts, source sentences or staff judgments.
        row = {key: candidate[key] for key in ("name", "original_names", "group", "groups",
                                               "certificate_linked", "certificate_numbers", "evidence_tier")}
        row.update({key: candidate[key] for key in ("manufacturer", "supplier") if candidate.get(key)})
        if candidate.get("own_product"):
            row["own_product"] = True
        row["certificate_issuers"] = list(dict.fromkeys(c["issuer"] for c in candidate["certificates"]))
        needs_evidence = (candidate["needs_confirmation"] and not row["certificate_linked"]
                          and not candidate.get("own_product")
                          and not candidate.get('usage_review_required')
                          and row["group"] != "processing_aid")
        if needs_evidence:
            makers = list(dict.fromkeys(row[k] for k in ("manufacturer", "supplier") if row.get(k)))
            request_name = row["name"] + (" (" + " / ".join(makers) + ")" if makers else "")
            (packaging_needed if row["group"] == "packaging" else
             source_needed if row["evidence_tier"] == "source_documents" else evidence_needed).append(request_name)
        codes = []
        if needs_evidence:
            codes.append("origin_missing" if row["group"] == "packaging" else
                         "source_documents_missing" if row["evidence_tier"] == "source_documents" else "certificate_missing")
        elif (row["group"] == "processing_aid" or candidate.get('usage_review_required')) and candidate["needs_confirmation"]:
            codes.append("staff_review")
        if candidate["registered"]:
            registered.append({"material_id": candidate["material_id"], **row, "reason_codes": codes})
        else:
            confirmation.append({**row, "reason_codes": codes,
                                 "reasons": [tr["intake_reason_" + code] for code in codes]})
            if "name_confirmation" in codes:
                name_needed.append(row["name"])
    if name_needed:
        actions.append({"code": "material_confirmation", "text": tr["intake_action_material_names"].format(
            names=", ".join(name_needed))})
    if evidence_needed:
        actions.append({"code": "material_evidence", "text": tr["intake_action_certificates"].format(
            names=", ".join(dict.fromkeys(evidence_needed)))})
    if source_needed:
        actions.append({"code": "material_evidence", "evidence_type": "source_documents",
            "text": tr["intake_action_source_documents"].format(names=", ".join(dict.fromkeys(source_needed)))})
    if packaging_needed:
        actions.append({"code": "material_evidence", "evidence_type": "origin_declaration",
            "text": tr["intake_action_packaging_origin"].format(names=", ".join(dict.fromkeys(packaging_needed)))})
    uploaded = {d.doc_type for d in docs}
    uploaded.update(kind for d in docs for kind in _document_data(d, lang, company_name=c.company_name)["auxiliary_doc_types"])
    facility = _facility_evidence(c, [_document_data(d, lang) for d in docs], lang)
    if facility:
        uploaded = preassess_facility.satisfied_types(uploaded, facility["status"])
    missing = [{"doc_type": kind, "label": _doc_label(kind, lang)}
               for kind in _required_doc_types(c) if kind not in uploaded]
    actions = [{"code": "missing_document", "doc_type": row["doc_type"],
                "text": (tr["intake_action_facility_missing"] if row["doc_type"] == "factory_registration"
                         else tr["intake_action_missing"].format(label=row["label"]))} for row in missing] + actions
    return {"lang": lang, "documents": document_rows, "company": company,
            "materials": {"registered": registered, "needs_confirmation": confirmation,
                          "groups": [{"key": group, "count": sum(r["group"] == group for r in registered + confirmation)}
                                     for group in preassess_materials.GROUPS],
                          "reviewer_confirmation_count": len(reviewer_values)},
            "missing": missing, "actions": actions, "ok": not actions,
            **({"facility_evidence": facility} if facility else {})}


def _intake_mail_view(case_id, check, *, checked_at=None):
    lang = _intake_lang(check.get("lang"))
    agency = (os.environ.get("GLHAC_PE_ORG_NAME") or "").strip() or "Halal Pre-Assessment"
    # Direct previews get a timestamp too; an explicit empty string is reserved
    # for the time-independent comparison used by delivery below.
    if checked_at is None:
        checked_at = datetime.now(timezone.utc).isoformat()
    return preassess_mail.prepare(case_id, {**check, "lang": lang}, _dictionary()[lang], _doc_labels(lang),
        agency=agency, checked_at=_report_time(checked_at)[1] if checked_at else "",
        public_url=os.environ.get("GLHAC_PE_PUBLIC_URL", ""))


def _intake_mail_text(case_id, check, *, checked_at=None):
    return preassess_mail.render_text(_intake_mail_view(case_id, check, checked_at=checked_at))


def _intake_mail_html(case_id, check, *, checked_at=None):
    return preassess_mail.render_html(_intake_mail_view(case_id, check, checked_at=checked_at))


def _intake_mail(case_id, check, *, checked_at=None):
    view = _intake_mail_view(case_id, check, checked_at=checked_at)
    # Preserve the existing subject format, without allowing header line breaks.
    subject = view["tr"]["intake_mail_subject"].format(
        agency=" ".join(view["agency"].splitlines()), case_id=" ".join(str(case_id).splitlines()))
    return subject, preassess_mail.render_text(view), preassess_mail.render_html(view)


def _intake_mail_hash(recipient, lang, subject, text, markup):
    return hashlib.sha256(json.dumps([recipient, lang, subject, text, markup],
        ensure_ascii=False, separators=(",", ":")).encode()).hexdigest()


def _notice_events(db, case_id):
    query = db.query(_m.models.WorkflowEvent).filter_by(case_id=case_id, action="pe.intake_notice")
    if db.get_bind().dialect.name == "sqlite":
        # rowid also orders legacy events that predate notice_seq (SQLite 3.26).
        return query.order_by(_m.models.WorkflowEvent.created_at.desc(),
                              literal_column("workflow_event.rowid").desc()).all()
    return sorted(query.all(), key=lambda e: (e.created_at, (e.payload or {}).get("notice_seq", 0)),
                  reverse=True)


def _latest_notice(notices, draft_id):
    return next((event for event in notices if (event.payload or {}).get("pe_draft_id") == draft_id), None)


def _record_intake_notice(db, c, payload, actor_id):
    # All callers hold the case lock. Sequence is the non-SQLite tie breaker.
    notices = _notice_events(db, c.case_id)
    seq = max([len(notices), *[(e.payload or {}).get("notice_seq", 0) for e in notices]]) + 1
    return _m.sm.record_event(db, c, c.status, c.status, "pe.intake_notice", "system", actor_id,
                              {**payload, "notice_seq": seq})


def _queue_intake_notice(db, c, draft, check, actor_id):
    _record_intake_notice(db, c, {"status": "queued", "pe_draft_id": draft.event_id,
        "lang": check["lang"], "ok": check["ok"], "action_count": len(check["actions"]),
        "attempts": 0}, actor_id)


def _notice_claimable(payload, now):
    return (not payload or payload.get("status") == "queued" or
            (payload.get("status") == "sending" and payload.get("lease_until", 0) <= now))


def _deliver_intake_notice(case_id):
    # One post-commit task preserves the existing intake lifecycle. Reviewer
    # reports have their own journal and are independently recoverable.
    """Claim the latest draft, send outside the lock, then finish only that attempt."""
    _send_intake_notice(case_id)
    preassess_reviewer_mail.deliver_pending(case_id)


def _send_intake_notice(case_id):
    """Claim the latest draft, send outside the lock, then finish only that attempt."""
    if not enabled():
        return
    try:
        with _m.SessionLocal() as db:
            c = _m._lock_case(db, case_id)
            draft = _latest(db, case_id, "pe.draft")
            if not draft:
                return
            draft_id = draft.event_id
            notices = _notice_events(db, case_id)
            event = _latest_notice(notices, draft_id)
            actor_id = event.actor_id if event else draft.actor_id
            current = (event.payload or {}) if event else {}
            now = datetime.now(timezone.utc).timestamp()
            if not _notice_claimable(current, now):
                return
            lang = _intake_lang(current.get("lang") or
                               (draft.payload or {}).get("intake_delivery", {}).get("lang"))
            payload = {"pe_draft_id": draft_id, "lang": lang, "attempts": current.get("attempts", 0)}
            if _current_result(db, case_id, draft):
                _record_intake_notice(db, c, {**current, **payload, "status": "skipped_finalized"}, actor_id)
                db.commit()
                return
            check = ((draft.payload or {}).get("intake_checks") or {}).get(lang)
            if not check:
                return
            org = db.get(_m.models.Org, c.org_id)
            recipient = ((org.profile_ext or {}).get("company_email") or "").strip() if org else ""
            # Compare both rendered alternatives before adding the inspection time.
            # Reuse the first timestamp for identical content, across retries and
            # resubmissions, so a fresh clock value cannot defeat deduplication.
            render_hash = _intake_mail_hash(recipient, lang, *_intake_mail(case_id, check, checked_at=""))
            previous = next((e.payload or {} for e in notices
                if (e.payload or {}).get("render_hash") == render_hash and (e.payload or {}).get("checked_at")), {})
            checked_at = previous.get("checked_at") or draft.created_at.isoformat()
            subject, text, markup = _intake_mail(case_id, check, checked_at=checked_at)
            digest = _intake_mail_hash(recipient, lang, subject, text, markup)
            payload.update(to=recipient, ok=check["ok"], action_count=len(check["actions"]), content_hash=digest,
                           render_hash=render_hash, checked_at=checked_at)
            final = next((e.payload or {} for e in notices if
                (e.payload or {}).get("status") in ("sent", "failed") or
                (e.payload or {}).get("status", "").startswith("skipped_")), {})
            if final.get("status") == "sent" and final.get("content_hash") == digest and final.get("to") == recipient:
                payload.update(status="sent", deduplicated=True)
            elif payload["attempts"] >= 3:
                payload.update(status="failed", reason="retry_exhausted")
            elif not recipient:
                payload.update(status="skipped_no_email")
            else:
                try:
                    mail_delivery.settings()
                except HTTPException:
                    payload.update(status="skipped_no_smtp")
                except Exception:
                    payload.update(status="failed")
                    _m.log.exception("PE_INTAKE_NOTICE_SETTINGS_FAILED case=%s", case_id)
                else:
                    payload.update(status="sending", attempt_id=_m.models.uid(),
                                   attempts=payload["attempts"] + 1, lease_until=now + 120)
            _record_intake_notice(db, c, payload, actor_id)
            db.commit()
        if payload["status"] != "sending":
            return
        try:
            mail_delivery.send(recipient, subject, text, markup, subject_prefix="")
            status = "sent"
        except Exception:
            status = "failed"
            _m.log.exception("PE_INTAKE_NOTICE_SEND_FAILED case=%s", case_id)
        for retry in range(3):
            try:
                with _m.SessionLocal() as db:
                    c = _m._lock_case(db, case_id)
                    draft = _latest(db, case_id, "pe.draft")
                    if not draft or draft.event_id != draft_id:
                        return  # Superseded: never write to an older draft.
                    event = _latest_notice(_notice_events(db, case_id), draft_id)
                    current = (event.payload or {}) if event else {}
                    if current.get("status") != "sending" or current.get("attempt_id") != payload["attempt_id"]:
                        return
                    result = {**payload, "status": status}
                    if status == "failed" and payload["attempts"] >= 3:
                        result["reason"] = "retry_exhausted"
                    _record_intake_notice(db, c, result, actor_id)
                    db.commit()
                return
            except Exception:
                if retry == 2:
                    raise
                time.sleep(0.5)
    except Exception:
        _m.log.exception("PE_INTAKE_NOTICE_FAILED case=%s", case_id)


def _reap_intake_notices():
    """One bounded pass; only recent, unfinished latest drafts are eligible."""
    if not enabled():
        return
    now = datetime.now(timezone.utc)
    cutoff = (now - timedelta(days=7)).replace(tzinfo=None)
    try:
        with _m.SessionLocal() as db:
            case_ids = [row[0] for row in db.query(_m.models.WorkflowEvent.case_id)
                        .filter(_m.models.WorkflowEvent.action == "pe.draft",
                                _m.models.WorkflowEvent.created_at >= cutoff)
                        .distinct().order_by(_m.models.WorkflowEvent.case_id)]
        handled = 0
        for case_id in case_ids:
            try:
                with _m.SessionLocal() as db:
                    c = _m._lock_case(db, case_id)
                    draft = _latest(db, case_id, "pe.draft")
                    if not draft or draft.created_at < cutoff or _current_result(db, case_id, draft):
                        continue
                    event = _latest_notice(_notice_events(db, case_id), draft.event_id)
                    payload = (event.payload or {}) if event else {}
                    timestamp = now.timestamp()
                    due = event and ((payload.get("status") == "queued" and
                        event.created_at.replace(tzinfo=timezone.utc).timestamp() <= timestamp - 30) or
                        (payload.get("status") == "sending" and payload.get("lease_until", 0) <= timestamp))
                    if not due:
                        continue
                    exhausted = payload.get("attempts", 0) >= 3
                    if exhausted:
                        _record_intake_notice(db, c, {**payload, "status": "failed", "reason": "retry_exhausted"},
                                              event.actor_id)
                        db.commit()
                handled += 1
                if not exhausted:
                    _deliver_intake_notice(case_id)
            except Exception:
                _m.log.exception("PE_INTAKE_NOTICE_RECOVERY_FAILED case=%s", case_id)
            if handled >= 20:
                break
    except Exception:
        _m.log.exception("PE_INTAKE_NOTICE_RECOVERY_FAILED")


_notice_reaper_lock = threading.Lock()
_notice_reaper_thread = None


def _intake_notice_reaper_loop():
    while True:
        _reap_intake_notices()
        preassess_reviewer_mail.reap()
        time.sleep(60)


def _start_intake_notice_reaper():
    global _notice_reaper_thread
    if not enabled():
        return
    with _notice_reaper_lock:
        if _notice_reaper_thread is None or not _notice_reaper_thread.is_alive():
            _notice_reaper_thread = threading.Thread(target=_intake_notice_reaper_loop, daemon=True)
            _notice_reaper_thread.start()


def _intake_notice_data(db, case_id, draft):
    latest = _latest(db, case_id, "pe.draft")
    if not draft or not latest or draft.event_id != latest.event_id:
        return None
    event = _latest_notice(_notice_events(db, case_id), draft.event_id)
    if not event:
        return None
    payload = event.payload or {}
    # Never expose recipients, SMTP details, exceptions or private draft metadata.
    data = {**{key: payload.get(key) for key in ("lang", "ok", "action_count", "status")},
            "at": event.created_at.isoformat(), "event_id": event.event_id}
    if payload.get("status") == "sending" and payload.get("lease_until", 0) <= datetime.now(timezone.utc).timestamp():
        data["timed_out"] = True
    return data


def _event_data(event):
    return {**(event.payload or {}), "event_id": event.event_id,
            "at": event.created_at.isoformat(), "actor_id": event.actor_id} if event else None


def _current_result(db, case_id, draft):
    final = _latest(db, case_id, "pe.finalized")
    return final if final and draft and (final.payload or {}).get("pe_draft_id") == draft.event_id else None


def _case_data(db, c, user, *, detail=False, lang=None):
    events = preassess_cases.event_groups(db, [c.case_id])[c.case_id]
    draft = preassess_cases.latest(events, "pe.draft")
    final = preassess_cases.current_result(events, draft)
    closed = _m.sm.is_terminal(c.status)
    status = "closed" if closed else (final.payload or {})["verdict"] if final else "in_review" if draft else "draft_pending"
    asg = _assignment(db, c.case_id)
    pending_name = company_name_pending(c.company_name)
    data = {"case_id": c.case_id, "company_name": None if pending_name else c.company_name,
            "company_name_pending": pending_name,
            "nib": c.nib, "active": preassess_cases.active(c, events),
            "created_at": c.created_at.isoformat(), "status": status,
            "reviewer": asg.get("auditor_name"), "result": _event_data(final)}
    if detail:
        docs = _documents(db, c.case_id)
        _, duplicates = _unique_documents(docs)
        document_rows = []
        for doc in docs:
            row = _document_data(doc, lang, duplicates.get(doc.document_id))
            document_rows.append({**row, "has_file": bool(doc.content_b64),
                                  "analysis_pending": row["status"] == "pending",
                                  "recognized": row["status"] == "recognized",
                                  "file_url": "/documents/" + doc.document_id + "/file"})
        data.update(scheme=c.scheme or "product", request_doc_types=_request_doc_types(c),
                    intake_check=((draft.payload or {}).get("intake_checks") or {}).get(_intake_lang(lang)) if draft else None,
                    intake_notice=_intake_notice_data(db, c.case_id, draft),
                    required_doc_types=_required_doc_types(c),
                    documents=document_rows,
                    submit_requested=bool(_pending_submit_request(db, c.case_id)),
                    analysis_pending=_busy(docs), doc_request_history=_m._preassess_doc_requests(db, c.case_id),
                    draft_outdated=bool(draft and not final and preassess_cases.documents_changed(db, c, draft, docs)))
        # The checklist follows current documents; intake_check remains the draft/mail snapshot.
        if data["intake_check"]:
            actions = preassess_cases.receipt_actions(data["intake_check"])
            data["intake_check"] = {**data["intake_check"], "actions": actions, "ok": not actions}
        data["facility_evidence"] = _facility_evidence(c, document_rows, lang)
        data["supplement_items"] = preassess_cases.supplement_items(db, c, draft, final, docs, lang)
        data["stage"] = ("closed" if closed else "final" if final else "analysis" if data["analysis_pending"] else
                         "documents" if not draft or data["draft_outdated"] else
                         "intake" if any(i["active"] for i in data["supplement_items"]) else "review")
        if user["role"] in ("auditor", "admin"):
            data["draft"] = _event_data(draft)
            data["review_outdated"] = data["draft_outdated"]
            data["can_finalize"] = not closed  # admin·오디터 모두(12-21 사용자 지시)
            all_cases = db.query(_m.models.CaseApplication).all()
            assignments = _m._ops_latest_assignment(db, [row.case_id for row in all_cases])
            data["duplicate_cases"] = preassess_cases.duplicate_map(db, all_cases, assignments, user).get(c.case_id, [])
            closure = preassess_cases.latest(events, "pe.closed_duplicate") if closed else None
            data["closure"] = _event_data(closure)
            data["can_close_duplicate"] = data["active"] and bool(data["duplicate_cases"])
            data["can_reopen_duplicate"] = bool(user["role"] == "admin" and c.status == "cancelled" and closure)
            data["reviewer_report"] = preassess_reviewer_mail.status(db, c.case_id, draft)
    return data


@router.get("/config")
def config(db=Depends(_m.get_db)):
    return _settings(db)


@router.post("/cases/{case_id}/documents/{document_id}/reprocess")
def reprocess_document(case_id: str, document_id: str,
                       user=Depends(_m.auth.get_current_user), db=Depends(_m.get_db)):
    _role(user, "applicant", "auditor", "admin")
    c = _case(db, case_id, user)
    _m._assert_case_open(c)
    guard_submission(db, case_id)
    doc = db.get(_m.models.DocumentAsset, document_id)
    if not doc or doc.case_id != case_id or not doc.content_b64:
        raise HTTPException(404, {"code": "FILE_NOT_AVAILABLE"})
    # Release the request's read/guard transaction before the worker writes.
    keep_type = doc.doc_type not in (None, "other")
    db.rollback()
    queued = _m.autoparse_enqueue(document_id, keep_doc_type=keep_type,
                                 actor_role=user["role"], actor_id=user["uid"])
    with _m._autoparse_lock:
        running = document_id in _m._autoparse_inflight
    if not queued and not running:
        raise HTTPException(503, {"code": "AUTOPARSE_UNAVAILABLE"})
    return {"ok": True, "document_id": document_id, "autoparse_queued": True}


@router.post("/cases")
def create_case(body: _m.schemas.CaseCreate, user=Depends(_m.auth.get_current_user), db=Depends(_m.get_db)):
    _role(user, "applicant")
    if not user.get("org_id"):
        raise HTTPException(403, {"code": "NOT_AUTHORIZED"})
    # Serialize the empty-set check as well as creation, across server workers.
    _m.database.lock_chain_tail(db, "pe-org:" + user["org_id"])
    cases = db.query(_m.models.CaseApplication).filter_by(org_id=user["org_id"]).all()
    events = preassess_cases.event_groups(db, [c.case_id for c in cases])
    active = next((c for c in cases if preassess_cases.active(c, events[c.case_id])), None)
    if active:
        raise HTTPException(409, {"code": "ACTIVE_CASE_EXISTS", "case_id": active.case_id})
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
    return {"items": preassess_cases.list_items(db, cases, user)}


@router.get("/cases/{case_id}")
def get_case(case_id: str, lang: str | None = None, user=Depends(_m.auth.get_current_user), db=Depends(_m.get_db)):
    return _case_data(db, _case(db, case_id, user), user, detail=True, lang=lang)


class CloseDuplicateRequest(BaseModel):
    reason: str = Field(min_length=1, max_length=1000)


@router.post("/cases/{case_id}/close-duplicate")
def close_duplicate(case_id: str, body: CloseDuplicateRequest,
                    user=Depends(_m.auth.get_current_user), db=Depends(_m.get_db)):
    _role(user, "admin", "auditor")
    _case(db, case_id, user)
    c = _m._lock_case(db, case_id)
    _case(db, case_id, user)
    _m._assert_case_open(c)
    if not preassess_cases.active(c, preassess_cases.event_groups(db, [case_id])[case_id]):
        raise HTTPException(409, {"code": "ALREADY_FINALIZED"})
    if not body.reason.strip():
        raise HTTPException(422, {"code": "REASON_REQUIRED"})
    cases = db.query(_m.models.CaseApplication).all()
    duplicates = preassess_cases.duplicate_map(db, cases).get(case_id, [])
    if not duplicates:
        raise HTTPException(409, {"code": "NO_DUPLICATE_CASE"})
    # Edition has no billing or certification transitions. Preserve every
    # document and event, while the common terminal guard blocks all writes.
    before = c.status
    _m.sm.record_event(db, c, before, "cancelled", "pe.closed_duplicate", user["role"], user["uid"],
                       {"reason": body.reason.strip(), "duplicate_case_ids": [d["case_id"] for d in duplicates]})
    db.info.setdefault("case_closures", set()).add(case_id)
    c.status = "cancelled"
    _m._notify(db, c, "pe.closed", _dictionary()[_intake_lang()]["closed_notice"], role="applicant")
    db.commit()
    return {"ok": True, "case_id": case_id, "status": "closed"}


@router.post("/cases/{case_id}/reopen-duplicate")
def reopen_duplicate(case_id: str, body: CloseDuplicateRequest,
                     user=Depends(_m.auth.get_current_user), db=Depends(_m.get_db)):
    _role(user, "admin")
    c = _case(db, case_id, user)
    _m.database.lock_chain_tail(db, "pe-org:" + c.org_id)
    c = _m._lock_case(db, case_id)
    if not body.reason.strip():
        raise HTTPException(422, {"code": "REASON_REQUIRED"})
    closure = _latest(db, case_id, "pe.closed_duplicate")
    if c.status != "cancelled" or not closure or _m.sm.is_terminal(closure.from_status):
        raise HTTPException(409, {"code": "DUPLICATE_CLOSURE_REQUIRED"})
    peers = db.query(_m.models.CaseApplication).filter_by(org_id=c.org_id).all()
    grouped = preassess_cases.event_groups(db, [p.case_id for p in peers])
    # Restoring a historical final does not create a second active application.
    final = preassess_cases.latest(grouped[case_id], "pe.finalized")
    if not final or (final.payload or {}).get("verdict") not in ("ready", "reject"):
        other = next((p for p in peers if p.case_id != case_id and preassess_cases.active(p, grouped[p.case_id])), None)
        if other:
            raise HTTPException(409, {"code": "ACTIVE_CASE_EXISTS", "case_id": other.case_id})
    _m.sm.record_event(db, c, c.status, closure.from_status, "pe.reopened_duplicate", user["role"], user["uid"],
                       {"reason": body.reason.strip(), "closure_event_id": closure.event_id})
    c.status = closure.from_status
    db.commit()
    return {"ok": True, "case_id": case_id}


def supplement_upload_hint(db, c, body):
    item_id = body.get("supplement_item_id")
    if not item_id:
        return None
    draft = _latest(db, c.case_id, "pe.draft")
    items = preassess_cases.supplement_items(db, c, draft, _current_result(db, c.case_id, draft),
                                           _documents(db, c.case_id), _intake_lang())
    item = next((row for row in items if row["item_id"] == item_id and row["active"]), None)
    if not item:
        raise HTTPException(422, {"code": "INVALID_SUPPLEMENT_ITEM"})
    if item.get("acceptable_doc_types") and body.get("doc_type"):
        if body["doc_type"] not in item["acceptable_doc_types"]:
            raise HTTPException(422, {"code": "INVALID_SUPPLEMENT_ITEM"})
        item = {**item, "doc_type": body["doc_type"]}
    return item


def record_supplement_upload(db, c, doc, item, user):
    if item:
        snapshot = {k: v for k, v in item.items() if k not in ("document_ids", "status", "active")}
        _m.sm.record_event(db, c, c.status, c.status, "pe.supplement_upload", user["role"], user["uid"],
                           {"item_id": item["item_id"], "document_id": doc.document_id, "item": snapshot})


class SubmitRequest(BaseModel):
    lang: Literal["ko", "en", "id"] | None = None
    request_id: str | None = Field(default=None, max_length=128)


def _pending_submit_request(db, case_id):
    request = _latest(db, case_id, "pe.submit_requested")
    completed = _latest(db, case_id, "pe.submit_completed")
    return request if request and (not completed or (completed.payload or {}).get("request_id") != request.event_id) else None


@router.post("/cases/{case_id}/submit")
def submit(case_id: str, background_tasks: BackgroundTasks, body: SubmitRequest | None = None,
           user=Depends(_m.auth.get_current_user), db=Depends(_m.get_db)):
    _role(user, "applicant")
    _case(db, case_id, user)
    _m._lock_autofill_cases(db, case_id)
    c = _m._lock_case(db, case_id)
    guard_submission(db, case_id, locked=True)
    _m._assert_case_open(c)
    docs = _documents(db, case_id)
    if not docs:
        raise HTTPException(422, {"code": "NO_DOCUMENTS"})
    reviewer = _reviewer(db)
    if not reviewer:
        return JSONResponse({"code": "PE_REVIEWER_NOT_CONFIGURED"}, status_code=503)
    request = _pending_submit_request(db, case_id)
    if body and body.request_id:
        previous = next((event for event in db.query(_m.models.WorkflowEvent).filter_by(
            case_id=case_id, action="pe.submit_requested") if (event.payload or {}).get("client_request_id") == body.request_id), None)
        if previous and (not request or previous.event_id != request.event_id):
            return {"ok": True, "case_id": case_id, "draft_status": "draft", "idempotent": True,
                    "reviewer": reviewer.username}
    if not request:
        request = _m.sm.record_event(db, c, c.status, c.status, "pe.submit_requested", user["role"], user["uid"],
                                     {"lang": _intake_lang(body.lang if body else None),
                                      "client_request_id": body.request_id if body else None,
                                      "request_sequence": db.query(_m.models.WorkflowEvent).filter_by(
                                          case_id=case_id, action="pe.submit_requested").count() + 1})
        db.commit()  # Durable intent precedes any long draft work or token expiry.
    if _busy(docs):
        return {"ok": True, "case_id": case_id, "draft_status": "analysis_pending", "submit_requested": True}
    _m._lock_autofill_cases(db, case_id)
    c = guard_submission(db, case_id)
    return _complete_submission(db, c, request, background_tasks)


def _complete_submission(db, c, request, background_tasks=None):
    """Same submission transaction for HTTP and authenticated, persisted intent."""
    case_id = c.case_id
    pending = _pending_submit_request(db, case_id)
    if not pending or pending.event_id != request.event_id:
        return {"ok": True, "case_id": case_id, "draft_status": "draft", "idempotent": True}
    _m._assert_case_open(c)
    guard_submission(db, case_id, locked=True)
    docs = _documents(db, case_id)
    if not docs or _busy(docs):
        return {"ok": True, "case_id": case_id, "draft_status": "analysis_pending", "submit_requested": True}
    reviewer = _reviewer(db)
    if not reviewer:
        return {"ok": False, "code": "PE_REVIEWER_NOT_CONFIGURED"}
    user = {"role": request.actor_type, "uid": request.actor_id}
    if company_name_pending(c.company_name):
        for doc in docs:
            verification = (doc.fields or {}).get("_verify") or {}
            if (doc.doc_type == "nib_business_license" and verification.get("verdict") in ("ok", "warn")
                    and verification.get("doc_type_ok") is not False):
                _m._apply_owned_autofill(db, c, doc)
                if not company_name_pending(c.company_name):
                    break
    if _assignment(db, case_id).get("auditor_id") != reviewer.user_id:
        _m.sm.record_event(db, c, c.status, c.status, "ops.auditor_assigned", user["role"], user["uid"],
                           {"auditor_id": reviewer.user_id, "auditor_name": reviewer.username})
    sources = _intake_sources(db, c, docs)
    previous = _latest(db, case_id, "pe.draft")
    supplements = preassess_cases.supplement_items(db, c, previous, _current_result(db, case_id, previous), docs, _intake_lang())
    events = preassess_cases.event_groups(db, [case_id])[case_id]
    draft = _build_draft(db, c, docs, sources=sources)
    draft["intake_checks"] = {lang: _intake_check(db, c, lang, sources=sources) for lang in ("ko", "en", "id")}
    draft["reviewer"] = reviewer.username
    draft["draft_sequence"] = len(_drafts(db, case_id)) + 1
    draft["submitted_document_ids"] = [d.document_id for d in docs]
    draft["upload_revision"] = preassess_cases.document_revision(docs)
    draft["applicant_document_revision"] = preassess_cases.applicant_revision(docs, events)
    draft["submitted_request_round"] = max([0, *[(e.payload or {}).get("round", 0) for e in events
                                                 if e.action == "preassess.doc_request"]])
    draft["supplement_submissions"] = [item for item in supplements if item["document_ids"] or item["code"] == "doc_request"]
    draft["list_summary"] = preassess_cases.draft_summary(draft)
    draft["report_company_name"] = c.company_name
    org = db.get(_m.models.Org, c.org_id)
    recipient = ((org.profile_ext or {}).get("company_email") or "").strip() if org else ""
    check = draft["intake_checks"][_intake_lang((request.payload or {}).get("lang"))]
    draft["intake_delivery"] = {"to": recipient, "lang": check["lang"]}
    draft_event = _m.sm.record_event(db, c, c.status, c.status, "pe.draft", user["role"], user["uid"], draft)
    _queue_intake_notice(db, c, draft_event, check, user["uid"])
    preassess_reviewer_mail.queue(db, c, draft_event, reviewer, user["uid"])
    notice = _m._notify(db, c, "pe.draft", "Pre-assessment review requested", role=reviewer.role)
    notice.payload = {"recipient_user_id": reviewer.user_id}
    _m.sm.record_event(db, c, c.status, c.status, "pe.submit_completed", "system", "auto",
                       {"request_id": request.event_id, "draft_id": draft_event.event_id,
                        "request_sequence": (request.payload or {}).get("request_sequence", 1)})
    db.commit()
    if background_tasks is not None:
        background_tasks.add_task(_deliver_intake_notice, case_id)
    else:
        _deliver_intake_notice(case_id)
    return {"ok": True, "case_id": case_id, "reviewer": reviewer.username, "draft_status": "draft"}


def resume_requested_submissions(case_id=None):
    """Completion/restart hook. A persisted request needs no applicant token."""
    if not enabled():
        return 0
    with _m.SessionLocal() as db:
        query = db.query(_m.models.WorkflowEvent.case_id).filter_by(action="pe.submit_requested")
        if case_id:
            query = query.filter_by(case_id=case_id)
        ids = [row[0] for row in query.distinct()]
    completed = 0
    for cid in ids:
        try:
            with _m.SessionLocal() as db:
                _m._lock_autofill_cases(db, cid)
                c = _m._lock_case(db, cid)
                request = _pending_submit_request(db, cid)
                if not c or not request or _m.sm.is_terminal(c.status):
                    continue
                result = _complete_submission(db, c, request)
                completed += bool(result.get("draft_status") == "draft")
        except HTTPException as exc:
            _m.log.info("Pre-assessment submission deferred %s: %s", cid, exc.detail)
        except Exception:
            _m.log.exception("Pre-assessment submission recovery failed %s", cid)
    return completed


@router.post("/cases/{case_id}/intake-notice/resend")
def resend_intake_notice(case_id: str, background_tasks: BackgroundTasks,
                         user=Depends(_m.auth.get_current_user), db=Depends(_m.get_db)):
    _role(user, "admin", "auditor")
    _case(db, case_id, user)
    _m._lock_case(db, case_id)
    c = _case(db, case_id, user)
    _m._assert_case_open(c)
    draft = _latest(db, case_id, "pe.draft")
    if _current_result(db, case_id, draft):
        raise HTTPException(409, {"code": "ALREADY_FINALIZED"})
    event = _latest_notice(_notice_events(db, case_id), draft.event_id) if draft else None
    payload = (event.payload or {}) if event else {}
    if payload.get("status") == "sending" and payload.get("lease_until", 0) > datetime.now(timezone.utc).timestamp():
        raise HTTPException(409, {"code": "INTAKE_NOTICE_SENDING"})
    check = ((draft.payload or {}).get("intake_checks") or {}).get(
        _intake_lang(payload.get("lang") or (draft.payload or {}).get("intake_delivery", {}).get("lang"))) if draft else None
    if not check:
        raise HTTPException(409, {"code": "NO_INTAKE_NOTICE"})
    _queue_intake_notice(db, c, draft, check, user["uid"])
    db.commit()
    background_tasks.add_task(_deliver_intake_notice, case_id)
    return {"ok": True, "case_id": case_id}


@router.post("/cases/{case_id}/reviewer-report/resend")
def resend_reviewer_report(case_id: str, background_tasks: BackgroundTasks,
                           user=Depends(_m.auth.get_current_user), db=Depends(_m.get_db)):
    _role(user, "admin", "auditor")
    _case(db, case_id, user)
    c = _m._lock_case(db, case_id)
    _case(db, case_id, user)
    _m._assert_case_open(c)
    draft = _latest(db, case_id, "pe.draft")
    if not draft:
        raise HTTPException(409, {"code": "DRAFT_REQUIRED"})
    preassess_reviewer_mail.resend(db, c, draft, user)
    db.commit()
    background_tasks.add_task(preassess_reviewer_mail.deliver_pending, case_id)
    return {"ok": True, "case_id": case_id}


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
    if _current_result(db, c.case_id, draft):
        raise HTTPException(409, {"code": "ALREADY_FINALIZED"})
    docs = _documents(db, c.case_id)
    if _busy(docs) or _review_outdated(db, c, draft, docs):
        raise HTTPException(409, {"code": "DRAFT_OUTDATED"})


def record_finalization(db, c, actor, body):
    """Publish the single review in the locked _do_preassess_review transaction."""
    if body["verdict"] == "supplement":
        _m._do_preassess_doc_request(db, c, actor, _m.schemas.PreassessDocRequestReq(
            items=body["doc_request_items"], message=body.get("note")), commit=False,
            request_context={"pe_draft_id": body["pe_draft_id"],
                             "document_ids": [d.document_id for d in _documents(db, c.case_id)]})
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


def _report_digest(row_hash, data):
    """Strip signing-key prefixes while preserving valid legacy report hashes."""
    digest = (row_hash or "").rsplit(":", 1)[-1]
    if re.fullmatch(r"[0-9a-fA-F]{32,}", digest):
        return digest
    return hashlib.sha256(json.dumps(data, sort_keys=True, ensure_ascii=False).encode()).hexdigest()


@router.get("/cases/{case_id}/report.pdf")
def report(case_id: str, lang: str = "ko", user=Depends(_m.auth.get_current_user), db=Depends(_m.get_db)):
    c = _case(db, case_id, user)
    draft = _latest(db, case_id, "pe.draft")
    final = _current_result(db, case_id, draft)
    if not final and user["role"] == "applicant":
        raise HTTPException(409, {"code": "REVIEW_NOT_FINALIZED"})
    if not final and not draft:
        raise HTTPException(409, {"code": "DRAFT_REQUIRED"})
    # Pass the authorized snapshot. A concurrent resubmission must never turn
    # an applicant's final-result download into a staff-only draft download.
    pdf, _ = build_report_pdf(db, c, lang, draft=draft, result=final)
    return Response(pdf, media_type="application/pdf", headers={
        "Content-Disposition": 'inline; filename="preassess_%s.pdf"' % case_id,
        "Cache-Control": "no-store"})


def build_report_pdf(db, c, lang, *, draft=None, draft_only=False, result=...):
    """Identical PDF bytes for downloads and attachments of the same report."""
    draft = draft or _latest(db, c.case_id, "pe.draft")
    final = None if draft_only else _current_result(db, c.case_id, draft) if result is ... else result
    if not draft and not final:
        raise HTTPException(409, {"code": "DRAFT_REQUIRED"})
    settings = _settings(db)
    data = _event_data(final or draft)
    # Use the same dictionary as the SPA, including all three report languages.
    dictionary = _dictionary()
    lang = lang if lang in dictionary else settings["default_lang"]
    tr = dictionary[lang]
    local, formatted_time = _report_time(data["at"])
    event = final or draft
    digest = _report_digest(event.row_hash, data)
    document_no = "PE-" + local.strftime("%Y%m%d") + "-" + digest[:8]
    blocks = []
    logo_data = _logo(settings["logo_url"])
    if logo_data:
        blocks.append({"type": "image", "data": logo_data, "width": 90})
    verdict = data.get("verdict") or data.get("recommendation")
    blocks += [{"type": "heading", "text": tr["report"]},
               {"type": "para", "text": tr["company_pending"] if company_name_pending(
                   company := data.get("report_company_name", c.company_name)) else company},
               {"type": "kv", "label": tr["result"], "value": tr[data.get("recommendation_key") or verdict] if not final else tr[verdict]},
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
                if ground.get("review_restrictions"):
                    blocks.append({"type": "para", "text": " · ".join(filter(None, [
                        ground.get("name"), ground.get("filename"), *(ground.get("evidence") or [])]))})
            if key == "materials":
                blocks.append({"type": "heading", "text": tr["material_judgments"], "level": 2})
            for item in section.get("materials", []):
                reasons = [tr["risk_" + code] for code in item.get("risk_reasons", [])]
                blocks.append({"type": "para", "text": " · ".join([item["name"],
                    tr["preassessment_" + item["preassessment_verdict"]] if item.get("preassessment_verdict")
                    else tr["needs_confirmation"] if item["needs_confirmation"] else "PASS",
                    *([tr["material_evidence_" + item["evidence_tier"]]] if item.get("evidence_tier") else []), *reasons,
                    *item.get("certificate_numbers", []),
                    *([tr["processing_aid_alcohol_review"]] if item.get("review_restrictions") else [])])})
            for item in section.get("confirmation_needed", []):
                blocks.append({"type": "para", "text": " · ".join([str(item.get("value", "")),
                    tr["preassessment_" + item["preassessment_verdict"]] if item.get("preassessment_verdict") else tr["needs_confirmation"],
                    *([tr["material_evidence_" + item["evidence_tier"]]] if item.get("evidence_tier") else []),
                    *[tr["risk_" + code] for code in item.get("risk_reasons", [])],
                    *item.get("certificate_numbers", []),
                    *([tr["processing_aid_alcohol_review"]] if item.get("review_restrictions") else [])])})
            if section.get("risk_keywords"):
                blocks.append({"type": "heading", "text": tr["risk_keywords"], "level": 2})
                for finding in section["risk_keywords"]:
                    evidence = finding.get("evidence") or []
                    if not isinstance(evidence, list):
                        evidence = [evidence]
                    blocks.append({"type": "para", "text": " · ".join(filter(None, [
                        finding.get("name"), finding.get("filename"),
                        tr.get("keyword_" + finding.get("disposition", ""), ""),
                        *([tr["processing_aid_alcohol_review"]] if finding.get("review_restrictions") else []), *evidence]))})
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
        # PyMuPDF otherwise assigns a fresh random trailer ID on each render.
        document.xref_set_key(-1, "ID", f"[<{digest[:32]}> <{digest[:32]}>]")
        pdf = document.tobytes(garbage=4, deflate=True, no_new_id=True)
    return pdf, document_no
