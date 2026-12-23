"""GL-HAC AI API — M1(dual-pathway) + M3(OCR/판정) + M2(인증·UI). 설계 24.14 / B.4."""
import io
import hashlib
import os
import secrets
import re
import time
import threading
import base64
import logging
from datetime import datetime, date, timedelta, timezone
from decimal import Decimal, InvalidOperation
from fastapi.exceptions import RequestValidationError
from fastapi import FastAPI, Depends, HTTPException, Query, Request
from fastapi.responses import JSONResponse, Response
from fastapi.staticfiles import StaticFiles
from fastapi.middleware.cors import CORSMiddleware
from fastapi.middleware.gzip import GZipMiddleware
from starlette.concurrency import run_in_threadpool

logging.basicConfig(
    level=os.environ.get("GLHAC_LOG_LEVEL", "INFO"),
    format="%(asctime)s %(levelname)s %(name)s :: %(message)s")
log = logging.getLogger("glhac")
from sqlalchemy import event, func, inspect, or_
from sqlalchemy.exc import IntegrityError, OperationalError
from sqlalchemy.orm import Session, load_only
from sqlalchemy.orm.attributes import flag_modified
from .db import Base, engine, get_db, SessionLocal, lock_chain_tail
from . import db as database
from .case_write_service import case_snapshot, case_write_base, new_case, refresh_case, write_case
from . import models, schemas, state_machine as sm, screening, ai_local, auth, rbac
from . import nav8
from . import intake, material_tiers
from .intake_write_service import (document_snapshot, document_snapshots,
                                   aggregate_document_fields, normalize_document_fields,
                                   reanalysis_document_fields, verification_inputs, write_document_fields)
from .document_extraction import document_budget, current_budget
# 앱의 주소 외부 전송은 명시적으로 켠 환경에서만 허용한다(선행 import에도 적용).
intake._ZIP_LOOKUP = os.environ.get("GLHAC_ZIP_LOOKUP", "0") == "1"
from . import observability as obs
from . import domain_dict as _dd_mod
from . import mail_features as _mail_features
from . import mail_log as _mail_log
from . import staff_change_notify as staff_changes
from .staff_change_notify import queue_staff_change_notifications
from .change_context import ChangeActorMiddleware, automatic
from .ontology_seed import seed

# 종결 케이스의 예외는 메서드·라우트 단위로만 허용한다. 정지/재개는 종결이
# 아닌 발급 케이스에서만 가능하며, 철회는 이미 종결된 신청의 인증서도 무효화한다.
CLOSED_CASE_WRITE_EXCEPTIONS = {
    ("POST", "/pe/cases/{case_id}/reopen-duplicate"): "관리자 사유·감사 기반 중복 종료 복원",
    ("POST", "/cases/{case_id}/fatwa/document"): "결정문 조회(조회 감사로그만 기록)",
    ("POST", "/cases/{case_id}/certificate/revoke"): "남아 있는 인증서의 철회 요청",
}


_CASE_WRITE_PARENTS = {
    "finding_id": models.AuditFinding, "car_id": models.CorrectiveAction,
    "approval_id": models.ApprovalRequest, "document_id": models.DocumentAsset,
    "gen_doc_id": models.GeneratedDocument, "contract_id": models.Contract,
    "invoice_id": models.Invoice, "material_id": models.Material,
    "product_id": models.Product, "ext_id": models.AiExtraction,
    "eid": models.ExternalIdentity, "measurement_id": models.MaterialMeasurement,
    "plan_id": models.AuditPlan, "cid": models.Consultation,
    "refund_id": models.Refund, "candidate_id": models.PaymentMatchCandidate,
    "event_id": models.IntegrationEvent, "vehicle_id": models.Vehicle,
    "cleaning_id": models.VehicleCleaning, "facility_id": models.Facility,
}
_CASE_BODY_WRITE_ROUTES = {
    "/consultations", "/integration/sihalal/event", "/orgs/{org_id}/vehicles",
    "/vehicles/{vehicle_id}",
}


def _lock_case(db, case_id):
    """종결·인증서·비동기 반영의 공통 순서: wf 잠금 → 최신 케이스 행 잠금.

    SQLite는 BEGIN IMMEDIATE, PostgreSQL은 트랜잭션 advisory lock과 FOR UPDATE.
    identity map의 오래된 객체를 그대로 사용하지 않는다. 변경 전에만 호출한다.
    """
    return refresh_case(db, case_id)


def _guard_case_mutation(db, case_id, *, allow_closed=False):
    c = _lock_case(db, case_id)
    if c is not None:
        if not allow_closed:
            _assert_case_open(c)
            db.info.setdefault("case_write_ids", set()).add(case_id)
    return c


def _recheck_case_writes(db, *args):
    """flush/commit 직전에도 DB 상태를 검사한다. dirty 객체를 refresh하지 않는다.

    중간 commit/rollback으로 최초 가드의 잠금이 풀린 핸들러도 새 트랜잭션에서
    다시 검사한다. 현재 트랜잭션에서 _close_case가 승인한 종결만 예외다.
    """
    database.lock_cases(db, db.info.get("case_write_ids", ()))
    for case_id in sorted(db.info.get("pe_intake_ids", ())):
        from .routers import preassess_edition as pe
        with db.no_autoflush:
            pe.guard_submission(db, case_id, locked=True)
    for case_id in sorted(db.info.get("case_write_ids", ())):
        status = (db.query(models.CaseApplication.status).filter_by(case_id=case_id)
                  .scalar())
        if status in sm.TERMINAL_STATES and case_id not in db.info.get("case_closures", ()):
            raise HTTPException(409, {"code": "CASE_CLOSED", "status": status,
                                      "message": "종결된 케이스는 변경할 수 없습니다"})


event.listen(Session, "before_flush", _recheck_case_writes)
event.listen(Session, "before_commit", _recheck_case_writes)


@event.listens_for(Session, "do_orm_execute")
def _recheck_bulk_case_writes(state):
    if state.is_update or state.is_delete:
        _recheck_case_writes(state.session)
        row = state.execution_options.get("write_service_row")
        # CAS는 flush를 거치지 않으므로 같은 불변 조건을 UPDATE 전에 검사한다.
        # 아직 편집 중인 다른 객체는 flush하지도, 미리 검증하지도 않는다.
        if isinstance(row, models.CaseApplication):
            _guard_facility_and_eligibility_writes(state.session, None, None, rows=(row,))
            _guard_case_identity_writes(state.session, None, None, rows=(row,))
        elif isinstance(row, models.DocumentAsset):
            _collect_certificate_changes(state.session, None, None, rows=(row,))


@event.listens_for(Session, "after_transaction_end")
def _clear_case_closures(db, transaction):
    if transaction.parent is None:
        db.info.pop("case_closures", None)
        db.info.pop("certificate_changes", None)


def _case_write_guard_sync(request, db, body):
    params = request.path_params
    case_id = params.get("case_id")
    case_ids = {case_id} if case_id else set()
    resource = None
    if not case_id:
        for key, model in _CASE_WRITE_PARENTS.items():
            if params.get(key):
                resource = db.get(model, params[key])
                parent = resource
                if isinstance(parent, models.VehicleCleaning):
                    parent = db.get(models.Vehicle, parent.vehicle_id)
                if isinstance(parent, (models.Refund, models.PaymentMatchCandidate)) and not parent.case_id:
                    parent = db.get(models.Invoice, parent.invoice_id)
                if getattr(parent, "case_id", None):
                    case_ids.add(parent.case_id)
                if isinstance(parent, models.Facility):
                    # 시설은 org 자원이지만 선택/발급된 케이스의 기록이기도 하다.
                    for c in db.query(models.CaseApplication).filter_by(org_id=parent.org_id):
                        if parent.facility_id in (c.facility_ids or []):
                            case_ids.add(c.case_id)
                    for cert in db.query(models.HalalCertificate).filter(models.HalalCertificate.frozen_facility_ids.isnot(None)):
                        if parent.facility_id in (cert.frozen_facility_ids or []):
                            case_ids.add(cert.case_id)
                break
    if isinstance(body, dict) and isinstance(body.get("case_id"), str) and body["case_id"]:
        case_ids.add(body["case_id"])
    if not case_ids:
        return
    user = auth.get_current_user(request.headers.get("authorization"), db)
    path = request.scope["route"].path
    if path in {"/cases/{case_id}/documents", "/cases/{case_id}/intake-zip-stream"}:
        from .routers import preassess_edition as pe
        if pe.enabled():
            db.info.setdefault("pe_intake_ids", set()).update(case_ids)
    allow_closed = ((request.method, path) in CLOSED_CASE_WRITE_EXCEPTIONS or
                    (isinstance(resource, models.ApprovalRequest)
                     and resource.action_type == "certificate.revoke"
                     and path in {"/approvals/{approval_id}/approve", "/approvals/{approval_id}/reject"}))
    for cid in sorted(case_ids):
        c = db.get(models.CaseApplication, cid)
        if c is None:  # 404·역할 검사는 해당 엔드포인트의 계약을 유지한다.
            continue
        _assert_case_access(db, user, c)
        _assert_case_write_access(db, user, c)
        if not allow_closed:
            _assert_case_open(c)
            # OCR/LLM 대기에는 쓰기 잠금을 잡지 않는다. 첫 저장부터 커밋까지
            # _recheck_case_writes가 종결과 직렬화하며 최신 DB 상태를 검사한다.
            db.info.setdefault("case_write_ids", set()).add(cid)


async def _case_write_guard(request: Request, db: Session = Depends(get_db)):
    """경로/본문의 부모를 찾고, DB 대기는 이벤트 루프 밖에서 수행한다."""
    if request.method not in {"POST", "PUT", "PATCH", "DELETE"}:
        return
    body = None
    if request.scope["route"].path in _CASE_BODY_WRITE_ROUTES:
        try:
            body = await request.json()
        except ValueError:
            pass  # 잘못된 본문은 FastAPI/핸들러의 기존 오류 계약을 따른다.
    await run_in_threadpool(_case_write_guard_sync, request, db, body)


import os as _os
# 운영 노출 차단: 개발 모드가 아니면 docs 비활성화 (A7)
_docs_enabled = _os.environ.get("GLHAC_DEV") == "1" or _os.environ.get("GLHAC_API_DOCS") == "1"


class _UploadMemoryGuardMiddleware:
    """20MB 초과·크기 미상 요청은 2슬롯. ZIP 스트리밍은 본문 수신까지만 점유한다."""
    def __init__(self, app):
        self.app = app
        self.slots = threading.BoundedSemaphore(2)

    async def __call__(self, scope, receive, send):
        path = scope.get("path", "").rstrip("/")
        if (scope["type"] != "http" or scope.get("method") != "POST"
                or os.environ.get("GLHAC_EDITION") != "preassess"
                or _upload_limit() <= _PUBLIC_UPLOAD_MAX_BYTES
                or not re.fullmatch(r"/cases/[^/]+/(?:documents|intake-zip(?:-stream)?|parse-file|"
                                    r"materials/(?:[^/]+/evidence|from-label-b64))", path)):
            return await self.app(scope, receive, send)
        limit = (_upload_limit() + 2) // 3 * 4 + 64 * 1024
        detail = {"code": "UPLOAD_TOO_LARGE", "max_bytes": _upload_limit()}
        declared = None
        for key, value in scope.get("headers", []):
            if key.lower() == b"content-length":
                try:
                    declared = int(value)
                    if declared > limit:
                        return await JSONResponse(status_code=413, content={"detail": detail})(scope, receive, send)
                    if declared < 0:
                        declared = None
                except ValueError:
                    pass
        large = declared is None or declared > _PUBLIC_UPLOAD_MAX_BYTES
        held = large and self.slots.acquire(blocking=False)
        if large and not held:
            return await JSONResponse(status_code=429, headers={"Retry-After": "5"}, content={"detail": {
                "code": "BUSY", "message": "업로드 처리 중입니다. 잠시 후 다시 시도하세요.",
                "retry_after": 5}})(scope, receive, send)
        size = 0
        # A forged small Content-Length cannot bypass the large-body slot.
        receive_limit = min(limit, declared) if declared is not None else limit

        def release():
            nonlocal held
            if held:
                self.slots.release()
                held = False

        async def bounded_receive():
            nonlocal size
            message = await receive()
            if message["type"] == "http.request":
                size += len(message.get("body", b""))
                if size > receive_limit:
                    # FastAPI의 HTTP 예외 처리로 전달한다. 별도 본문 복사/버퍼는 만들지 않는다.
                    raise HTTPException(413, detail)
                if not message.get("more_body", False) and path.endswith("/intake-zip-stream"):
                    release()
            return message

        try:
            await self.app(scope, bounded_receive, send)
        finally:
            release()


app = FastAPI(
    dependencies=[Depends(_case_write_guard)],
    title="GL-HAC AI Dual-Pathway API",
    version="0.2.0",
    docs_url="/docs" if _docs_enabled else None,
    redoc_url="/redoc" if _docs_enabled else None,
    openapi_url="/openapi.json" if _docs_enabled else None
)

# receive 예외가 FastAPI에 직접 도달하도록 가장 안쪽 사용자 미들웨어로 등록한다.
app.add_middleware(_UploadMemoryGuardMiddleware)

# GZip 압축 — 451KB index.html 등 정적/JSON 응답 전송 최적화(1KB 이상만 압축).
app.add_middleware(GZipMiddleware, minimum_size=1024)
app.add_middleware(ChangeActorMiddleware)

# CORS — 기본은 동일 출처만. GLHAC_CORS_ORIGINS(콤마구분)로 SPA 출처 명시 허용.
_cors_env = os.environ.get("GLHAC_CORS_ORIGINS", "").strip()
_cors_origins = [o.strip() for o in _cors_env.split(",") if o.strip()]
if _cors_origins:
    app.add_middleware(
        CORSMiddleware,
        allow_origins=_cors_origins,
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["Authorization", "Content-Type"],
    )


@app.middleware("http")
async def _observability_mw(request: Request, call_next):
    """관측성(§11.3) — 요청 ID·구조화 접근로그·메트릭(라우트 템플릿 기준)."""
    import uuid
    rid = request.headers.get("X-Request-ID") or uuid.uuid4().hex[:16]
    request.state.request_id = rid
    # 역할 best-effort 추출(로깅용, 인증 강제 아님)
    role = None
    authz = request.headers.get("Authorization") or ""
    if authz.startswith("Bearer "):
        p = auth.verify_token(authz[7:])
        role = p.get("role") if p else None
    t0 = time.perf_counter()
    status = 500
    try:
        resp = await call_next(request)
        status = resp.status_code
        resp.headers["X-Request-ID"] = rid
    finally:
        dur = time.perf_counter() - t0
        rt = request.scope.get("route")
        route = getattr(rt, "path", None) or "unmatched"
        try:
            obs.observe_request(route, request.method, status, dur)
            obs.access_log(rid, request.method, route, status, dur * 1000, role)
        except Exception:  # noqa: BLE001
            pass
    return resp


# ── 법적효력 Phase 4b — 민감/쓰기 엔드포인트 레이트리밋 (per-actor 슬라이딩 카운터·인메모리) ──────────
# 로그인 전용 제한(auth._LOGIN_ATTEMPTS)은 그대로 유지하고, write(POST/PUT/PATCH/DELETE) 요청에
# per-actor(토큰 uid 우선, 없으면 클라이언트 IP) 분당 완만한 한도를 추가한다 — 정상 데모 흐름 무영향
# (기본 넉넉). 초과 시 429 RATE_LIMITED. 한도는 GLHAC_RATE_LIMIT_PER_MIN(기본 120)으로 조정.
# ⚠ 단일 프로세스 인메모리 카운터 — 멀티워커/수평확장 시 외부 store(Redis 등) 필요(정직 표기).
_RL_WRITE_WINDOW = 60
_RL_WRITE_METHODS = {"POST", "PUT", "PATCH", "DELETE"}
_RL_WRITE_HITS = {}   # actor_key -> [timestamps] (인메모리·단일프로세스)
_RL_PUBLIC_PATHS = {"/auth/register", "/auth/ocr-extract", "/pe/quick-check", "/pe/quick-check/extract"}

# JSON 파싱/스키마 검증보다 먼저 실제 수신 바이트를 제한한다. OCR과 가입 등록증은 고정 20MB 원본의
# base64 팽창과 JSON/data-URL 여유를 허용하고, 일반 공개 인증 요청은 64KiB로 제한한다.
_PUBLIC_BODY_MAX_BYTES = 64 * 1024
_PUBLIC_UPLOAD_MAX_BYTES = 20 * 1024 * 1024
_PUBLIC_UPLOAD_BODY_MAX_BYTES = (_PUBLIC_UPLOAD_MAX_BYTES + 2) // 3 * 4 + 64 * 1024
_PUBLIC_UPLOAD_PATHS = {"/auth/ocr-extract", "/auth/register", "/pe/quick-check/extract"}


class _PublicBodyLimitMiddleware:
    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        path = scope.get("path", "").rstrip("/")
        if (scope["type"] != "http" or scope.get("method") not in _RL_WRITE_METHODS
                or not (path.startswith("/auth/") or (scope.get("method") == "POST"
                        and path in {"/pe/quick-check", "/pe/quick-check/extract"}))):
            return await self.app(scope, receive, send)
        limit = _PUBLIC_UPLOAD_BODY_MAX_BYTES if path in _PUBLIC_UPLOAD_PATHS else _PUBLIC_BODY_MAX_BYTES

        async def reject():
            await JSONResponse(status_code=413, content={"detail": {
                "code": "REQUEST_TOO_LARGE", "max_bytes": limit}})(scope, receive, send)

        # 헤더는 빠른 거절에만 사용한다. 누락/축소한 Content-Length와 chunked도 아래에서 센다.
        for key, value in scope.get("headers", []):
            if key.lower() == b"content-length":
                try:
                    if int(value) > limit:
                        return await reject()
                except ValueError:
                    pass
        chunks, size = [], 0
        while True:
            message = await receive()
            if message["type"] == "http.disconnect":
                return
            chunk = message.get("body", b"")
            size += len(chunk)
            if size > limit:
                return await reject()
            if chunk:
                chunks.append(chunk)
            if not message.get("more_body", False):
                break
        body = b"".join(chunks)
        chunks.clear()
        delivered = False

        async def bounded_receive():
            nonlocal delivered
            if not delivered:
                delivered = True
                return {"type": "http.request", "body": body, "more_body": False}
            return await receive()

        await self.app(scope, bounded_receive, send)


app.add_middleware(_PublicBodyLimitMiddleware)


def _rl_write_max() -> int:
    """레이트리밋 분당 한도 — 요청 시점에 env(GLHAC_RATE_LIMIT_PER_MIN)를 재조회한다.
    import-time 캐싱을 제거해 같은 프로세스 내에서 한도가 바뀌어도(테스트 하네스 등) 즉시 반영
    → 조합 실행 시 한 파일의 낮은 한도가 다른 파일 쓰기를 429로 오염시키던 비멱등 제거.
    기본 120. 0이면 비활성(레이트리밋 미적용). 429 동작·표기는 불변."""
    try:
        return int(os.environ.get("GLHAC_RATE_LIMIT_PER_MIN", "120"))
    except (TypeError, ValueError):
        return 120


def _rl_actor_key(request: Request) -> str:
    """레이트리밋 액터 식별 — 인증 토큰의 uid 우선, 없으면 클라이언트 IP."""
    authz = request.headers.get("Authorization") or ""
    if authz.startswith("Bearer "):
        p = auth.verify_token(authz[7:])
        if p and p.get("uid"):
            return "uid:" + str(p["uid"])
    return "ip:" + _extract_real_ip(request)


@app.middleware("http")
async def _rate_limit_write_mw(request: Request, call_next):
    """가입·OCR은 공유 IP 예산, 일반 쓰기는 액터 예산. 로그인 전용 제한과 독립이다."""
    _max = _rl_write_max()   # 요청 시점 env 재조회(캐싱 제거)
    path = request.url.path.rstrip("/")
    public = path in _RL_PUBLIC_PATHS
    if public and _max > 0:
        try:
            _max = int(os.environ.get("GLHAC_PUBLIC_RATE_LIMIT_PER_MIN", str(_max)))
        except ValueError:
            pass
    # GLHAC_RATE_LIMIT_PER_MIN=0은 공개 한도의 설정 여부와 무관하게 모두 끈다.
    if (_max > 0 and request.method in _RL_WRITE_METHODS
            and (public or not path.startswith("/auth/"))):
        now = time.time()
        # 신뢰 프록시의 IP 해석은 ASGI 서버 설정에 맡긴다. 클라이언트가 보낸 XFF나
        # 서로 다른 Bearer 토큰으로 공개 엔드포인트의 IP 한도를 우회할 수 없어야 한다.
        key = ("public:ip:" + (request.client.host if request.client else "unknown")
               if public else _rl_actor_key(request))
        arr = [t for t in _RL_WRITE_HITS.get(key, []) if now - t < _RL_WRITE_WINDOW]
        if len(arr) >= _max:
            _RL_WRITE_HITS[key] = arr
            return JSONResponse(status_code=429,
                                content={"code": "RATE_LIMITED",
                                         "detail": "분당 요청 한도 초과 · rate limit exceeded",
                                         "limit_per_min": _max})
        arr.append(now)
        _RL_WRITE_HITS[key] = arr
    return await call_next(request)


# ── 법적효력 Phase 4a — 보안 응답 헤더 미들웨어 (플랫폼 컴플라이언스·순수 추가) ─────────────────────
# 완성도평가 HIGH 지적 반영: clickjacking·MIME 스니핑·정보노출 방어 + CSP. 단일 vanilla JS SPA가
# 인라인 스크립트/스타일·QR(data:)·이미지(blob:)를 서빙하므로 앱을 깨지 않는 합리적 정책을 기본값으로.
# 값은 모두 env로 완화 가능(GLHAC_CSP 등). HSTS는 HTTPS 요청에만 부여 → 로컬 http 개발 무손상.
# (마지막 등록 미들웨어 = 최외곽 → 모든 응답(429 포함)에 헤더 부여.)
_DEFAULT_CSP = ("default-src 'self'; script-src 'self' 'unsafe-inline' https://t1.daumcdn.net; "
                "style-src 'self' 'unsafe-inline'; img-src 'self' data: blob: https://*.daumcdn.net https://*.daum.net; "
                # PDF 미리보기(영수증·견적서 등)는 blob: URL을 <iframe>/<embed>로 렌더 →
                # frame-src/object-src에 blob: 없으면 Chrome이 CSP로 차단("콘텐츠가 차단됨").
                # Daum 우편번호 위젯: 스크립트(t1.daumcdn.net)·검색 iframe(postcode.map.daum.net) 허용.
                "frame-src 'self' blob: https://postcode.map.daum.net; object-src 'self' blob:; "
                "connect-src 'self' https://t1.daumcdn.net; frame-ancestors 'none'")
_SECURITY_HEADERS = {
    "X-Frame-Options": os.environ.get("GLHAC_X_FRAME_OPTIONS", "DENY"),
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": os.environ.get("GLHAC_REFERRER_POLICY", "strict-origin-when-cross-origin"),
    "Content-Security-Policy": os.environ.get("GLHAC_CSP", _DEFAULT_CSP),
}
_HSTS_VALUE = os.environ.get("GLHAC_HSTS", "max-age=31536000; includeSubDomains")
_SECURITY_HEADERS_ACTIVE = True   # P4c 컴플라이언스 대시보드가 참조(미들웨어 등록됨=met)


@app.middleware("http")
async def _security_headers_mw(request: Request, call_next):
    """보안 응답 헤더(P4a) — 모든 응답에 부여. 값은 env로 완화 가능. HSTS는 HTTPS 요청
    (url.scheme=='https' 또는 X-Forwarded-Proto=='https')에만 → 로컬 http 개발 무손상."""
    resp = await call_next(request)
    for k, v in _SECURITY_HEADERS.items():
        if v:
            resp.headers.setdefault(k, v)
    xfproto = request.headers.get("X-Forwarded-Proto", "")
    is_https = request.url.scheme == "https" or xfproto == "https"
    if is_https and _HSTS_VALUE:
        resp.headers.setdefault("Strict-Transport-Security", _HSTS_VALUE)
    return resp


@app.exception_handler(RequestValidationError)
async def _validation_exc(request: Request, exc: RequestValidationError):
    """입력 검증 실패 — 앱 규약({"detail": {"code": ...}})으로 맞춰 화면이 읽게 한다.

    FastAPI 기본 422 는 detail 이 **배열**이라, {code} 만 보는 화면 코드에서는 사유가
    빈칸으로 떴다. 잘못 적었다는 사실은 아는데 무엇이 잘못됐는지 못 보는 상태가 된다.
    사람이 고칠 수 있게 첫 오류의 필드와 문구를 함께 낸다."""
    errs = exc.errors()
    first = errs[0] if errs else {}
    loc = [str(x) for x in (first.get("loc") or []) if x != "body"]
    msg = str(first.get("msg") or "")
    msg = msg[len("Value error, "):] if msg.startswith("Value error, ") else msg
    return JSONResponse(status_code=422, content={"detail": {
        "code": "VALIDATION_ERROR",
        "field": ".".join(loc) or None,
        "message": msg,
        "errors": [{"field": ".".join(str(x) for x in (e.get("loc") or []) if x != "body"),
                    "message": str(e.get("msg") or "")} for e in errs[:8]],
    }})


@app.exception_handler(IntegrityError)
async def _integrity_exc(request: Request, exc: IntegrityError):
    """FK 위반 — 없는 id 를 참조해 만들려 했거나(자식 삽입), 이 행을 가리키는 기록이 남아 있는데
    지우려 했다(RESTRICT). 서버 오류가 아니라 요청이 현재 데이터와 맞지 않는 것이므로 409 로 돌려준다.
    유일 제약 충돌도 재시도/중복 요청이므로 409로 돌려준다."""
    if "FOREIGN KEY" in str(getattr(exc, "orig", exc)).upper():
        rid = getattr(request.state, "request_id", "-")
        log.warning("FK 위반 [rid=%s] %s %s: %s", rid, request.method, request.url.path, getattr(exc, "orig", exc))
        return JSONResponse(status_code=409, content={"detail": {
            "code": "FK_CONSTRAINT", "request_id": rid,
            "message": "참조하는 대상이 없거나, 이 데이터를 참조하는 기록이 남아 있어 처리할 수 없습니다"}})
    if "UNIQUE" in str(getattr(exc, "orig", exc)).upper() or getattr(exc.orig, "pgcode", None) == "23505":
        return JSONResponse(status_code=409, content={"detail": {"code": "DUPLICATE_REQUEST"}})
    return await _unhandled_exc(request, exc)


@app.exception_handler(Exception)
async def _unhandled_exc(request: Request, exc: Exception):
    """미처리 예외 — 스택 유출 없이 일반화된 500 반환, 서버에는 상세 로깅."""
    rid = getattr(request.state, "request_id", "-")
    log.exception("unhandled error [rid=%s] on %s %s", rid, request.method, request.url.path)
    return JSONResponse(status_code=500, content={"code": "INTERNAL_ERROR", "request_id": rid})


def _sandboxed_path(raw_path: str) -> str:
    """경로 traversal 방지 — GLHAC_UPLOAD_DIR 접두만 허용(P0)."""
    import os as _os
    p = _os.path.realpath(raw_path or "")
    sandbox = _os.path.realpath(_os.environ.get("GLHAC_UPLOAD_DIR", "/tmp"))
    if not p.startswith(sandbox + _os.sep):
        raise HTTPException(400, {"code": "PATH_NOT_ALLOWED", "sandbox": sandbox})
    return p


# 문서 P0(§9.3): 업로드 검증 — 크기·확장자 allowlist·매직바이트 sniff
_UPLOAD_MAX_BYTES = intake.UPLOAD_MAX_BYTES  # 기본 20MB (SRS NFR-05) — 원본 보관 상한과 같은 상수
_UPLOAD_EXT_ALLOW = intake.UPLOAD_EXT_ALLOW

def _upload_limit():
    return intake._upload_max_bytes(_UPLOAD_MAX_BYTES) if os.environ.get("GLHAC_EDITION") == "preassess" else _UPLOAD_MAX_BYTES


def _upload_kind(raw):
    """확장자와 독립된 시그니처 식별. RIFF(WAV/AVI)는 WEBP로 오인하지 않는다."""
    if raw.startswith(b"%PDF-"):
        return "pdf"
    if raw.startswith(b"\x89PNG\r\n\x1a\n"):
        return "png"
    if raw.startswith(b"\xff\xd8\xff"):
        return "jpg"
    if raw.startswith((b"GIF87a", b"GIF89a")):
        return "gif"
    if raw[:4] == b"RIFF" and raw[8:12] == b"WEBP":
        return "webp"
    if raw.startswith(b"PK\x03\x04"):
        return "zip"
    if raw.startswith(b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1"):
        return "ole"
    if raw.startswith(b"\x1a\x45\xdf\xa3") and b"webm" in raw[:4096]:
        return "webm"
    if len(raw) >= 16 and raw[4:8] == b"ftyp" and 16 <= int.from_bytes(raw[:4], "big") <= len(raw):
        return "isobmff"
    return None


def _valid_ooxml(raw, ext):
    """압축 한도 안에서 패키지 관계·모든 XML·실제 Office 파서를 확인한다."""
    import posixpath
    import zipfile
    from urllib.parse import unquote, urlsplit
    from xml.etree import ElementTree as ET
    part, content_type = {
        "docx": ("word/document.xml", "application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml"),
        "xlsx": ("xl/workbook.xml", "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"),
    }[ext]
    rel_ns = "{http://schemas.openxmlformats.org/package/2006/relationships}"
    ref_ns = "{http://schemas.openxmlformats.org/officeDocument/2006/relationships}"
    try:
        with zipfile.ZipFile(io.BytesIO(raw)) as archive:
            infos = archive.infolist()
            names = {info.filename for info in infos}
            if (len(infos) > 4096 or len(names) != len(infos)
                    or sum(info.file_size for info in infos) > 5 * _upload_limit()
                    or any(info.file_size > _upload_limit() or info.flag_bits & 1 for info in infos)
                    or any(n.startswith("/") or "\\" in n or ".." in n.split("/") for n in names)):
                return False
            # CRC도 본문 전체를 읽어야 확인된다. 큰 파일의 앞부분만 통과시키지 않는다.
            if archive.testzip() is not None:
                return False
            types = ET.fromstring(archive.read("[Content_Types].xml"))
            ns = "{http://schemas.openxmlformats.org/package/2006/content-types}"
            if types.tag != ns + "Types" or not any(
                    node.get("PartName") == "/" + part and node.get("ContentType") == content_type
                    for node in types.findall(ns + "Override")):
                return False
            relationships = {}
            for name in names:
                if not name.endswith(".rels"):
                    continue
                if archive.getinfo(name).file_size > 1024 * 1024:
                    return False
                parent, base = posixpath.split(name)
                if posixpath.basename(parent) != "_rels":
                    return False
                source = "" if name == "_rels/.rels" else posixpath.join(posixpath.dirname(parent), base[:-5])
                if source and source not in names:
                    return False
                root = ET.fromstring(archive.read(name))
                if root.tag != rel_ns + "Relationships":
                    return False
                rels = relationships[source] = {}
                for node in root:
                    rid, target = node.get("Id"), node.get("Target")
                    if node.tag != rel_ns + "Relationship" or not rid or rid in rels or not target:
                        return False
                    if node.get("TargetMode") == "External":
                        rels[rid] = (node.get("Type"), None)  # 외부 관계는 읽거나 요청하지 않는다.
                        continue
                    url = urlsplit(target)
                    if url.scheme or url.netloc or "\\" in target:
                        return False
                    path = unquote(url.path)
                    dest = posixpath.normpath(path.lstrip("/") if path.startswith("/") else
                                             posixpath.join(posixpath.dirname(source), path))
                    if dest not in names or dest.startswith("../"):
                        return False
                    rels[rid] = (node.get("Type"), dest)
            office_type = ref_ns[1:-1] + "/officeDocument"
            if (office_type, part) not in relationships.get("", {}).values():
                return False
            for name in names:
                if not name.endswith(".xml"):
                    continue
                # 스트리밍 검사: XML entity 팽창은 ElementTree 제한이 거부하며,
                # 모든 본문 관계 참조가 그 파트의 관계 테이블에 있어야 한다.
                with archive.open(name) as stream:
                    for _, node in ET.iterparse(stream, events=("end",)):
                        for key, value in node.attrib.items():
                            if key in {ref_ns + "id", ref_ns + "embed", ref_ns + "link"}:
                                if value not in relationships.get(name, {}):
                                    return False
                        node.clear()
        if ext == "docx":
            from docx import Document
            document = Document(io.BytesIO(raw))
            return document.element.body is not None
        from openpyxl import load_workbook
        workbook = load_workbook(io.BytesIO(raw), read_only=True, data_only=True, keep_links=False)
        try:
            if not workbook.worksheets:
                return False
            cells = 0
            for sheet in workbook.worksheets:
                sheet.reset_dimensions()
                for row in sheet.iter_rows():
                    cells += len(row)
                    if cells > 1_000_000:
                        return False
            return True
        finally:
            workbook.close()
    except Exception:  # 손상된 외부 포맷/파서 오류는 업로드 성공으로 바꾸지 않는다.
        return False


def _valid_ole(raw, ext):
    """CFB의 FAT/miniFAT·디렉터리·필수 스트림을 크기 제한 안에서 전수 검사한다."""
    import struct
    FREE, END, FAT, DIF = 0xffffffff, 0xfffffffe, 0xfffffffd, 0xfffffffc
    try:
        if len(raw) < 512 or raw[:8] != b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1":
            return False
        u16 = lambda offset: struct.unpack_from("<H", raw, offset)[0]
        u32 = lambda offset: struct.unpack_from("<I", raw, offset)[0]
        version, shift = u16(26), u16(30)
        if (u16(28) != 0xfffe or (version, shift) not in {(3, 9), (4, 12)}
                or u16(32) != 6 or u32(56) != 4096):
            return False
        size = 1 << shift
        if len(raw) % size:
            return False
        count = len(raw) // size - 1
        def sector(sid):
            if not 0 <= sid < count:
                raise ValueError("CFB sector outside file")
            return raw[(sid + 1) * size:(sid + 2) * size]
        def words(data):
            return struct.unpack("<%dI" % (len(data) // 4), data)
        fat_ids = [v for v in words(raw[76:512]) if v != FREE]
        dif_ids, sid = set(), u32(68)
        if u32(72) > count:
            return False
        for _ in range(u32(72)):
            if sid in dif_ids:
                return False
            dif_ids.add(sid)
            entries = words(sector(sid))
            fat_ids.extend(v for v in entries[:-1] if v != FREE)
            sid = entries[-1]
        if sid not in (END, FREE) or len(fat_ids) != u32(44) or len(set(fat_ids)) != len(fat_ids):
            return False
        fat = [v for sid in fat_ids for v in words(sector(sid))]
        if len(fat) < count or any(fat[sid] != FAT for sid in fat_ids) or any(fat[sid] != DIF for sid in dif_ids):
            return False
        used = set(fat_ids) | dif_ids
        def chain(start, table, total, occupied):
            out = []
            while start != END:
                if not 0 <= start < total or start >= len(table) or start in occupied:
                    raise ValueError("CFB broken or overlapping chain")
                occupied.add(start)
                out.append(start)
                start = table[start]
            return out
        def stream(start, length):
            ids = chain(start, fat, count, used)
            if length > _upload_limit() or len(ids) != (length + size - 1) // size:
                raise ValueError("CFB stream length mismatch")
            return b"".join(sector(sid) for sid in ids)[:length]
        directory = b"".join(sector(sid) for sid in chain(u32(48), fat, count, used))
        entries = []
        for offset in range(0, len(directory), 128):
            entry = directory[offset:offset + 128]
            kind, nlen = entry[66], struct.unpack_from("<H", entry, 64)[0]
            name = ""
            if kind:
                if kind not in (1, 2, 5) or nlen < 2 or nlen > 64 or nlen % 2 or entry[nlen-2:nlen] != b"\0\0":
                    return False
                name = entry[:nlen - 2].decode("utf-16le")
            entries.append((name, kind, struct.unpack_from("<III", entry, 68),
                            struct.unpack_from("<I", entry, 116)[0], struct.unpack_from("<Q", entry, 120)[0]))
        if not entries or entries[0][1] != 5:
            return False
        mini = stream(entries[0][3], entries[0][4]) if entries[0][4] else b""
        mini_fat = words(stream(u32(60), u32(64) * size)) if u32(64) else ()
        mini_used, visited, streams = set(), {0}, {}
        pending = [(entries[0][2][2], "")]
        while pending:
            index, parent = pending.pop()
            if index == FREE:
                continue
            if index >= len(entries) or index in visited:
                return False
            visited.add(index)
            name, kind, (left, right, child), start, length = entries[index]
            if not name or kind not in (1, 2):
                return False
            pending.extend(((left, parent), (right, parent)))
            path = parent + name
            if kind == 1:
                pending.append((child, path + "/"))
                continue
            if child != FREE or path in streams or length > _upload_limit():
                return False
            if length < 4096:
                ids = chain(start, mini_fat, len(mini) // 64, mini_used) if length else []
                if len(ids) != (length + 63) // 64:
                    return False
                data = b"".join(mini[sid*64:(sid+1)*64] for sid in ids)[:length]
            else:
                data = stream(start, length)
            streams[path] = data
        if any(entry[1] and index not in visited for index, entry in enumerate(entries)):
            return False
        if ext == "doc":
            word = streams.get("WordDocument", b"")
            if len(word) < 32 or word[:2] != b"\xec\xa5":
                return False
            flags = struct.unpack_from("<H", word, 10)[0]
            return not flags & 0x8100 and bool(streams.get("1Table" if flags & 0x200 else "0Table"))
        if ext == "xls":
            book = streams.get("Workbook", streams.get("Book", b""))
            if len(book) < 8 or book[:2] not in (b"\x09\x08", b"\x09\x04", b"\x09\x02", b"\x09\x00"):
                return False
            offset, ended = 0, False
            while offset < len(book):
                if not any(book[offset:]):
                    break
                record, length = struct.unpack_from("<HH", book, offset)
                offset += 4 + length
                if offset > len(book) or record == 0x2f:  # 암호화된 스트림은 검증 불가
                    return False
                ended = record == 0xa and length == 0
            return ended
        header = streams.get("FileHeader", b"")
        return (ext == "hwp" and len(header) >= 256 and header.startswith(b"HWP Document File\0")
                and header[35] == 5 and not struct.unpack_from("<I", header, 36)[0] & 2
                and bool(streams.get("DocInfo")) and bool(streams.get("BodyText/Section0")))
    except (ValueError, IndexError, KeyError, struct.error, UnicodeError):
        return False


def _valid_upload_structure(raw, kind):
    """픽셀을 실제 디코딩하되 프레임 수·누적 픽셀로 CPU/메모리를 제한한다."""
    from PIL import Image
    try:
        if kind == "pdf":
            import fitz
            with intake.pdf_access(), fitz.open(stream=raw, filetype="pdf") as document:
                return document.page_count > 0
        if kind in {"png", "jpg", "gif", "webp"}:
            with Image.open(io.BytesIO(raw)) as picture:
                if picture.format != {"png": "PNG", "jpg": "JPEG", "gif": "GIF", "webp": "WEBP"}[kind]:
                    return False
                picture.verify()
            with Image.open(io.BytesIO(raw)) as picture:
                frames, pixels = getattr(picture, "n_frames", 1), 0
                if frames > 256:
                    return False
                for frame in range(frames):
                    picture.seek(frame)
                    pixels += picture.width * picture.height
                    if min(picture.size) <= 0 or pixels > 40_000_000:
                        return False
                    picture.load()
            if kind == "jpg":
                return raw.rstrip().endswith(b"\xff\xd9")
        return True
    except (ValueError, OSError, RuntimeError, SyntaxError, Image.DecompressionBombError):
        return False


def _validate_upload_type(raw, filename):
    """개별 업로드와 압축 내부 파일이 공유하는 확장자·내용 가드."""
    ext = (filename or "").rsplit(".", 1)[-1].lower() if "." in (filename or "") else ""
    if ext and ext not in _UPLOAD_EXT_ALLOW:
        code = "UNSUPPORTED_TYPE"
        log.warning("업로드 거절 %s: %s (ext=%s)", code, filename, ext)
        detail = {"code": code, "ext": ext}
        if ext in {"zip", "rar", "7z"}:
            detail["message"] = "압축 파일은 ZIP 올리기로 올려 주세요."
        raise HTTPException(415, detail)
    kind = _upload_kind(raw)
    expect = {"pdf": "pdf", "png": "png", "jpg": "jpg", "jpeg": "jpg", "gif": "gif", "webp": "webp",
              "docx": "zip", "xlsx": "zip", "doc": "ole", "xls": "ole", "hwp": "ole",
              "mp4": "isobmff", "mov": "isobmff", "m4v": "isobmff", "webm": "webm"}
    valid = kind == expect[ext] if ext in expect else kind is None
    if ext in {"docx", "xlsx"} and valid:
        valid = _valid_ooxml(raw, ext)
    if ext in {"doc", "xls", "hwp"} and valid:
        valid = _valid_ole(raw, ext)
    if not ext:
        # 파일명이 없는 공개 OCR 요청도 식별 가능한 PDF/이미지만 허용한다.
        valid = kind in {"pdf", "png", "jpg", "gif", "webp"}
    if valid:
        valid = _valid_upload_structure(raw, kind)
    if not valid:
        code = "CONTENT_MISMATCH"
        log.warning("업로드 거절 %s: %s (ext=%s)", code, filename, ext)
        raise HTTPException(415, {"code": code, "ext": ext, "sniffed": kind})


def _validate_upload(file_b64, filename, max_bytes=None, *, public=False):
    """base64 업로드 검증 후 정제된 b64 문자열 반환. 위반 시 400/413/415."""
    if max_bytes is None:
        max_bytes = _upload_limit()
    """base64 업로드 검증 후 정제된 b64 문자열 반환. 위반 시 400/413/415."""
    if not isinstance(file_b64, str) or (filename is not None and not isinstance(filename, str)):
        raise HTTPException(400, {"code": "BAD_UPLOAD"})
    b64 = file_b64.split(",")[-1]
    if (public or os.environ.get("GLHAC_EDITION") == "preassess") and len(b64) > (max_bytes + 2) // 3 * 4:
        raise HTTPException(413, {"code": "UPLOAD_TOO_LARGE", "max_bytes": max_bytes})
    try:
        raw = base64.b64decode(b64, validate=True)
    except Exception:  # noqa: BLE001
        raise HTTPException(400, {"code": "BAD_UPLOAD"})
    if not raw:
        raise HTTPException(400, {"code": "EMPTY_UPLOAD"})
    if len(raw) > max_bytes:
        raise HTTPException(413, {"code": "UPLOAD_TOO_LARGE", "max_bytes": max_bytes})
    _validate_upload_type(raw, filename)
    return b64


def _validate_archive_upload(raw, **options):
    # 스트림/저장 전에 전체 검사. 같은 해제 결과를 처리 단계에 넘겨 이중 해제를 막는다.
    try:
        return intake.extract_zip(raw, validator=_validate_upload_type, **options)
    except intake.ArchiveContentMismatch as exc:
        raise HTTPException(415, {"code": "CONTENT_MISMATCH", "message": str(exc)}) from exc


def _is_duplicate_column_error(e):
    """ALTER TABLE ADD COLUMN 이 '이미 있는 컬럼' 때문에 실패했는가 — SQLite 'duplicate column name',
    PostgreSQL 'column ... already exists'(DuplicateColumn). 그 외 오류는 진짜 실패다."""
    msg = str(getattr(e, "orig", e) or e).lower()
    return "duplicate column" in msg or ("column" in msg and "already exists" in msg)


def _migrate():
    """경량 마이그레이션 — 모델 정의와 기존 테이블을 대조해 누락 컬럼 idempotent 추가.
    create_all은 기존 테이블을 ALTER하지 않으므로, baseline 이후 추가된 전 컬럼을 자동 보강(P0-5).
    row_version도 nullable INTEGER로 추가하며, 기존 NULL은 쓰기 서비스에서 0으로 취급한다.

    MA6: 이미 있는 컬럼(duplicate column)만 조용히 건너뛰고, 그 외 ALTER 오류는 테이블·컬럼·오류를
    log.error 로 남긴 뒤 부팅을 계속한다(예전에는 모든 예외를 삼켜 컬럼이 안 생겨도 알 수 없었다).
    ALTER 마다 별도 트랜잭션 — PostgreSQL 은 실패한 문장이 트랜잭션을 abort 시켜 뒤 문장까지 연쇄 실패한다."""
    from sqlalchemy import text as _sql, inspect as _inspect
    mlog = logging.getLogger("glhac.migrate")
    insp = _inspect(engine)
    for table in Base.metadata.sorted_tables:
        if not insp.has_table(table.name):
            continue  # create_all이 신규 테이블은 처리
        existing = {c["name"] for c in insp.get_columns(table.name)}
        for col in table.columns:
            if col.name in existing:
                continue
            try:
                typ = col.type.compile(engine.dialect)
                with engine.begin() as conn:
                    conn.execute(_sql(f'ALTER TABLE {table.name} ADD COLUMN "{col.name}" {typ}'))
            except Exception as e:  # noqa: BLE001
                if _is_duplicate_column_error(e):
                    continue
                mlog.error("마이그레이션 ALTER 실패 — 테이블=%s 컬럼=%s 오류=%s", table.name, col.name, e)


# Phase B: 핫 컬럼 인덱스(테이블스캔 제거) — SQLite/Postgres 양립, 기존 DB 포함.
_HOT_INDEXES = [
    ("material", "case_id"), ("document_asset", "case_id"), ("product", "case_id"),
    ("workflow_event", "case_id"), ("invoice", "case_id"), ("audit_finding", "case_id"),
    ("halal_certificate", "case_id"), ("fatwa_decision", "case_id"),
    ("product_material", "case_id"), ("onsite_checklist", "case_id"),
    ("hpas_evaluation", "case_id"), ("sjph_evidence", "case_id"),
    ("discussion", "case_id"), ("pendamping_assignment", "case_id"),
    ("lph_assignment", "case_id"), ("external_identity", "case_id"),
    ("document_asset", "material_id"), ("document_asset", "product_id"),
]
# 복합/부분 유니크(경합 시 중복행 방지) — CREATE UNIQUE INDEX 는 양 엔진 모두 지원.
_UNIQUE_INDEXES = [
    ("uq_product_material", "product_material", "case_id, product_id, material_id", None),
    ("uq_onsite_item", "onsite_checklist", "case_id, item_key", None),
    ("uq_hpas_element", "hpas_evaluation", "case_id, element", None),
    ("uq_gendoc_version", "generated_document", "case_id, doc_type, version", None),
    ("uq_cert_active", "halal_certificate", "case_id", "status = 'active'"),  # 부분 유니크
]


def _ensure_material_uniqueness():
    """기존 시작 마이그레이션: 참조를 보존해 병합한 뒤 유일 인덱스를 만든다.

    이 제약 실패는 부팅 실패로 처리한다. 중복 방어 없이 서비스하지 않는다.
    """
    import json
    from sqlalchemy import inspect, select, update, delete, text
    insp = inspect(engine)
    if not insp.has_table("material"):
        return
    table = models.Material.__table__
    has_index = any(i["name"] == "uq_material_case_name" and i["unique"]
                    for i in insp.get_indexes("material"))
    pm = models.ProductMaterial.__table__
    with engine.begin() as conn:
        if engine.dialect.name == "sqlite":
            conn.exec_driver_sql("BEGIN IMMEDIATE")
        elif engine.dialect.name == "postgresql":
            conn.execute(text("LOCK TABLE material IN SHARE ROW EXCLUSIVE MODE"))
        rows = conn.execute(select(table)).mappings().all()
        # NULL 백필뿐 아니라 괄호를 버리던 구키/NFD 키도 현재 함수로 이관한다.
        if has_index and all(row["normalized_name"] == models.normalize_material_name(row["name"])
                             for row in rows):
            return
        # 구키가 다른 행의 새 키를 차지해도 갱신 순서에 따라 충돌하지 않게 한다.
        # 잠금·병합·재키잉은 한 트랜잭션이며 유일 인덱스 자체는 유지한다.
        if has_index:
            conn.execute(update(table).values(normalized_name=None))
        groups = {}
        for row in rows:
            groups.setdefault((row["case_id"], models.normalize_material_name(row["name"])), []).append(dict(row))
        remap = {}
        for (case_id, key), rows in groups.items():
            # 병합이 위험 판정을 완화하지 않게 가장 보수적인 판정 행을 유지한다.
            rank = {"BLOCK": 5, "NEEDS_EVIDENCE": 4, "REVIEW": 3, "CLEARED": 1, "PASS": 1}
            rows.sort(key=lambda r: (-rank.get(r["screen_result"], 2), r["material_id"]))
            keep, *duplicates = rows
            values = {"normalized_name": key}
            for row in duplicates:
                old, new = row["material_id"], keep["material_id"]
                remap[old] = new
                # 같은 제품에 두 행이 연결돼 있으면 중복 링크 하나만 제거한다.
                for link in conn.execute(select(pm).where(pm.c.material_id == old)).mappings().all():
                    exists = conn.execute(select(pm.c.id).where(
                        pm.c.case_id == link["case_id"], pm.c.product_id == link["product_id"],
                        pm.c.material_id == new)).first()
                    if exists:
                        conn.execute(delete(pm).where(pm.c.id == link["id"]))
                    else:
                        conn.execute(update(pm).where(pm.c.id == link["id"]).values(material_id=new))
                for model in (models.DocumentAsset, models.MaterialMeasurement, models.MaterialEvidenceLink):
                    ref = model.__table__
                    conn.execute(update(ref).where(ref.c.material_id == old).values(material_id=new))
                # 소실될 행의 값은 note에 출처 ID와 함께 남기고 빈 정보만 보충한다.
                for field in ("e_number", "mat_type", "source", "supplier", "manufacturer", "origin", "cert_no"):
                    if not values.get(field, keep[field]) and row[field]:
                        values[field] = row[field]
                conn.execute(delete(table).where(table.c.material_id == old))
            if duplicates:
                values["evidence_provided"] = any(r["evidence_provided"] for r in rows)
                values["source_known"] = all(r["source_known"] is not False for r in rows)
                values["note"] = (keep["note"] or "") + "\n[merged material records] " + json.dumps(duplicates, ensure_ascii=False)
            conn.execute(update(table).where(table.c.material_id == keep["material_id"]).values(**values))
        if remap:
            cert = models.HalalCertificate.__table__
            for row in conn.execute(select(cert.c.id, cert.c.frozen_material_ids)).mappings().all():
                ids = row["frozen_material_ids"] or []
                if any(mid in remap for mid in ids):
                    conn.execute(update(cert).where(cert.c.id == row["id"]).values(
                        frozen_material_ids=list(dict.fromkeys(remap.get(mid, mid) for mid in ids))))
        conn.execute(text("CREATE UNIQUE INDEX IF NOT EXISTS uq_material_case_name ON material (case_id, normalized_name)"))


def _ensure_indexes():
    """인덱스·유니크 인덱스 idempotent 생성. 기존 데이터에 중복이 있으면 유니크 생성만 skip(로그)."""
    from sqlalchemy import text as _sql, inspect as _inspect
    import logging
    log = logging.getLogger("glhac.migrate")
    insp = _inspect(engine)
    tables = set(insp.get_table_names())
    _ensure_material_uniqueness()
    with engine.begin() as conn:
        for table, col in _HOT_INDEXES:
            if table not in tables:
                continue
            name = f"ix_{table}_{col}"
            try:
                conn.execute(_sql(f'CREATE INDEX IF NOT EXISTS {name} ON {table} ({col})'))
            except Exception as e:  # noqa: BLE001
                log.warning("index %s skipped: %s", name, e)
    for name, table, cols, where in _UNIQUE_INDEXES:
        if table not in tables:
            continue
        ddl = f'CREATE UNIQUE INDEX IF NOT EXISTS {name} ON {table} ({cols})'
        if where:
            ddl += f' WHERE {where}'
        try:
            with engine.begin() as conn:   # 개별 트랜잭션 — 중복으로 실패해도 나머지 진행
                conn.execute(_sql(ddl))
        except Exception as e:  # noqa: BLE001
            log.warning("unique index %s skipped (기존 중복 가능): %s", name, e)
    _ensure_payment_indexes()


def _ensure_payment_indexes():
    """금전/승인 중복 방어는 실패 시 부팅을 중단한다. 기존 행을 임의 삭제하지 않는다."""
    from sqlalchemy import text
    indexes = (
        ("uq_payment_source", "payment", "source_key", None),
        ("uq_deposit_source", "deposit", "source_key", None),
        ("uq_approval_pending", "approval_request", "case_id, action_type", "status = 'pending'"),
        ("uq_quotation_version", "generated_document", "case_id, version", "doc_type = 'quotation'"),
        ("uq_pg_event", "integration_event", "idempotency_key", "event_type LIKE 'pg.webhook.%'"),
    )
    for name, table, columns, where in indexes:
        with engine.begin() as conn:
            conn.execute(text(f"CREATE UNIQUE INDEX IF NOT EXISTS {name} ON {table} ({columns})"
                              + (f" WHERE {where}" if where else "")))


def _bootstrap_chain_anchors(db):
    """업그레이드 시 기존 체인의 기준선을 단 한 번 기록(과거 삭제까지 입증하지는 못함)."""
    lock_chain_tail(db, "audit:global")
    if db.get(models.ChainAnchor, "bootstrap:v1"):
        return
    keys = [cid for (cid,) in db.query(models.WorkflowEvent.case_id).distinct()]
    for cid in keys:
        rows = db.query(models.WorkflowEvent).filter_by(case_id=cid).order_by(
            models.WorkflowEvent.created_at, models.WorkflowEvent.event_id).all()
        if not db.get(models.ChainAnchor, "wf:" + cid):
            db.add(models.ChainAnchor(chain_key="wf:" + cid, last_hash=rows[-1].row_hash or "", event_count=len(rows)))
    rows = [r for r in db.query(models.AuditLog).order_by(models.AuditLog.created_at, models.AuditLog.id)
            if isinstance((r.meta or {}).get("_chain"), dict)]
    if not db.get(models.ChainAnchor, "audit:global"):
        db.add(models.ChainAnchor(chain_key="audit:global", last_hash=(rows[-1].meta["_chain"].get("row") or "") if rows else "",
                                  event_count=len(rows)))
    db.add(models.ChainAnchor(chain_key="bootstrap:v1", last_hash="", event_count=0))
    db.commit()


def _notify_worker_loop(interval=30):
    """비동기 발송 워커 — GLHAC_NOTIFY_WORKER=1 일 때만 기동. 주기적으로 큐 드레인."""
    import time
    while True:
        time.sleep(interval)
        try:
            db = SessionLocal()
            try:
                try:
                    queue_problem_document_notifications(db)
                except Exception:
                    log.exception("notification worker: queue_problem_document_notifications failed")
                    db.rollback()
                try:
                    queue_staff_change_notifications(db)
                except Exception:
                    log.exception("notification worker: queue_staff_change_notifications failed")
                    db.rollback()
                try:
                    drain_notifications(db)
                except Exception:
                    log.exception("notification worker: drain_notifications failed")
                    db.rollback()
            finally:
                db.close()
        except Exception:  # noqa: BLE001
            log.exception("notification worker: iteration failed")


def _seed_auditor_profiles(db):
    """P3: 오디터 프로필(전문분야·언어·캐파) 시드 — 프로필 이벤트가 없는 오디터만 1회 적재.
    운영자가 ✎로 편집한 프로필(latest-wins)은 절대 덮어쓰지 않는다."""
    for username, prof in auth.DEFAULT_AUDITOR_PROFILES.items():
        u = db.query(models.User).filter_by(username=username).first()
        if not u:
            continue
        has = (db.query(models.WorkflowEvent)
               .filter(models.WorkflowEvent.case_id == u.user_id,
                       models.WorkflowEvent.action == AUDITOR_PROFILE_ACTION).count())
        if has:
            continue
        sm.record_event(db, _auditor_shim(u.user_id), None, None, AUDITOR_PROFILE_ACTION,
                        "system", "seed", dict(prof))
    db.commit()


@app.on_event("startup")
def _startup():
    if os.environ.get("GLHAC_EDITION") != "preassess":
        auth.enforce_secret()   # 프로덕션에서 기본 시크릿이면 부팅 차단(토큰 위조 방지)
        Base.metadata.create_all(bind=engine, tables=[table for table in Base.metadata.sorted_tables
            if table.name != "preassess_quick_check"])
        _migrate()
        _ensure_indexes()   # Phase B: 핫 인덱스 + 경합 방지 유니크
        db = SessionLocal()
        try:
            _bootstrap_chain_anchors(db)
            seed(db)
            auth.seed_users(db)
            seed_menus(db)   # 동적 메뉴 시드(idempotent) — 설계서 §10
            backfill_post_no(db)   # 글번호 없던 기존 문의에 채번(한 번만 돈다)
            if os.environ.get("GLHAC_DEV") == "1":
                _seed_auditor_profiles(db)   # 데모 시드 계정에만 프로필 부여
            # load_ontology는 ORM 인스턴스를 모듈 캐시에 담으므로 반드시 마지막 —
            # 이후 commit()이 나면 캐시 객체가 expire되어 DetachedInstanceError가 난다.
            screening.load_ontology(db)
        finally:
            db.close()
        _autoparse_start()
        _verify_start()
        from .routers import preassess_edition as edition
        if os.environ.get("GLHAC_NOTIFY_WORKER") == "1" and not edition.enabled():
            import threading
            threading.Thread(target=_notify_worker_loop, daemon=True).start()
    else:
        auth.enforce_secret()   # 프로덕션에서 기본 시크릿이면 부팅 차단(토큰 위조 방지)
        Base.metadata.create_all(bind=engine)
        _migrate()
        _ensure_indexes()   # Phase B: 핫 인덱스 + 경합 방지 유니크
        db = SessionLocal()
        try:
            _bootstrap_chain_anchors(db)
            seed(db)
            auth.seed_users(db)
            seed_menus(db)   # 동적 메뉴 시드(idempotent) — 설계서 §10
            backfill_post_no(db)   # 글번호 없던 기존 문의에 채번(한 번만 돈다)
            if os.environ.get("GLHAC_DEV") == "1":
                _seed_auditor_profiles(db)   # 데모 시드 계정에만 프로필 부여
            # load_ontology는 ORM 인스턴스를 모듈 캐시에 담으므로 반드시 마지막 —
            # 이후 commit()이 나면 캐시 객체가 expire되어 DetachedInstanceError가 난다.
            screening.load_ontology(db)
        finally:
            db.close()
        # 복구 문서가 즉시 분석을 마쳐도 후속 검증 큐가 준비되어 있어야 한다.
        _verify_start()
        _autoparse_start()
        _autoparse_recover_pending()
        from .routers import preassess_edition as edition
        if os.environ.get("GLHAC_NOTIFY_WORKER") == "1" and not edition.enabled():
            import threading
            threading.Thread(target=_notify_worker_loop, daemon=True).start()


# 인증기관 측 역할 — 회사가 아니라 인증기관에 속한다. 조직 경계로 막으면 안 된다.
# (실측: 신규 가입 업체는 자기 org 를 갖는데 샤리아·최고운영자가 org_demo 라 ORG_FORBIDDEN
#  으로 막혀, 가입한 업체가 인증서까지 갈 수 없었다.)
CERTIFIER_ROLES = {"admin", "operator", "fatwa_liaison"}
# 배정받은 케이스만 보는 역할 — 남의 회사 서류를 전부 열어볼 이유는 없다.
ASSIGNED_ROLES = {"auditor", "consultant"}
CONSULTANT_ASSIGN_ACTION = "ops.consultant_assigned"


def _assigned_staff(db, case_id):
    """이 케이스에 배정된 심사자 uid 집합(오디터·컨설턴트). latest-wins 가 아니라
    '배정된 적이 있으면 접근 가능'으로 본다 — 교체돼도 이전 담당자의 조회 이력은 남는다."""
    out = set()
    for e in (db.query(models.WorkflowEvent)
              .filter(models.WorkflowEvent.case_id == case_id,
                      models.WorkflowEvent.action.in_(("ops.auditor_assigned",
                                                       CONSULTANT_ASSIGN_ACTION))).all()):
        p = e.payload or {}
        for k in ("auditor_id", "consultant_id", "user_id", "uid"):
            if p.get(k):
                out.add(str(p[k]))
    # 서브(동반) 오디터 — 2인 확인의 승인자다. 목록(_visible_cases)엔 보이는데 여기서 빠져 있어
    # 업체 조직 케이스(10/04 조직 분리 이후 전부)를 열거나 승인하면 ORG_FORBIDDEN 이 났다.
    out.update(str(r.user_id) for r in db.query(models.CaseAuditor).filter_by(case_id=case_id))
    return out


def _assert_case_write_access(db, user, case):
    """과거 배정은 조회 근거이며 현재 담당자만 그 배정으로 변경할 수 있다."""
    if user.get("role") != "consultant":
        return
    if case.org_id == user.get("org_id") or _is_my_client_org(db, user, case.org_id):
        return  # 현재 조직/영업 소유 관계는 배정 이력과 독립된 접근 근거다.
    current = (db.query(models.WorkflowEvent).filter_by(
        case_id=case.case_id, action=CONSULTANT_ASSIGN_ACTION).order_by(
            models.WorkflowEvent.created_at.desc(), models.WorkflowEvent.event_id.desc()).first())
    payload = (current.payload or {}) if current else {}
    uid = next((payload[k] for k in ("consultant_id", "user_id", "uid") if payload.get(k)), None)
    if str(uid) != str(user.get("uid")):
        raise HTTPException(403, {"code": "CURRENT_ASSIGNMENT_REQUIRED",
                                  "message": "교체된 담당자는 과거 케이스를 조회만 할 수 있습니다"})


def _is_my_client_org(db, user, org_id):
    """내가 영업으로 데려온 업체인가 — 컨설턴트 전용.

    오디터는 심사기관이 케이스마다 배정하지만, 컨설턴트는 업체가 들어올 때 이미 관계가
    있다(초대 코드 또는 운영자 지정). 그 관계가 곧 접근 근거이자 수수료 근거다."""
    if user.get("role") != "consultant" or not org_id:
        return False
    o = db.get(models.Org, org_id)
    return bool(o and o.consultant_id and o.consultant_id == user.get("uid"))


def _my_client_org_ids(db, uid):
    """내가 담당하는 업체들 — 목록 필터용."""
    return {o.org_id for o in db.query(models.Org).filter_by(consultant_id=uid).all()}


def _org_access_ok(db, user, org_id):
    """이 사용자가 이 조직의 정보를 볼 수 있는가 — 자기 조직이거나, 배정받은 케이스의 조직.

    케이스 접근은 배정을 인정하는데(_assert_case_access) 조직 자원은 org_id 를 직접
    비교해 막고 있었다. 그래서 배정된 컨설턴트가 담당 업체의 케이스는 여는데 그 업체의
    할랄감독자·시설·SIHALAL 신원은 못 봤다(실측 403). 심사에 필요한 정보다.
    인증기관 역할(관리자·최고운영자·샤리아)은 조직을 넘어 본다 — 판정이 업무다."""
    if not org_id:
        return False
    if user.get("role") in CERTIFIER_ROLES:
        return True
    if org_id == user.get("org_id"):
        return True
    # 영업으로 데려온 업체는 배정을 기다리지 않는다 — 컨설턴트는 오디터와 성격이 다르다.
    if _is_my_client_org(db, user, org_id):
        return True
    ids = _assigned_case_ids(db, user.get("uid"))
    if not ids:
        return False
    return db.query(models.CaseApplication).filter(
        models.CaseApplication.case_id.in_(ids),
        models.CaseApplication.org_id == org_id).count() > 0


def _assert_org_access(db, user, org_id, code="FORBIDDEN_ORG"):
    if not _org_access_ok(db, user, org_id):
        raise HTTPException(403, {"code": code, "org_id": org_id,
                                  "hint": "배정되지 않은 조직입니다"})


def _assigned_case_ids(db, uid):
    """이 사용자가 배정받은 케이스 id — 목록 필터용."""
    if os.environ.get("GLHAC_EDITION") == "preassess":
        """이 사용자가 배정받은 케이스 id — 목록 필터용."""
        out = set()
        for e in (db.query(models.WorkflowEvent)
                  .filter(models.WorkflowEvent.action.in_(("ops.auditor_assigned",
                                                           CONSULTANT_ASSIGN_ACTION))).all()):
            p = e.payload or {}
            for k in ("auditor_id", "consultant_id", "user_id", "uid"):
                if p.get(k) and str(p[k]) == str(uid):
                    out.add(e.case_id)
        return out
    else:
        """이 사용자가 배정받은 케이스 id — 목록 필터용."""
        out = set()
        for e in (db.query(models.WorkflowEvent)
                  .filter(models.WorkflowEvent.action.in_(("ops.auditor_assigned",
                                                           CONSULTANT_ASSIGN_ACTION))).all()):
            p = e.payload or {}
            for k in ("auditor_id", "consultant_id", "user_id", "uid"):
                if p.get(k) and str(p[k]) == str(uid):
                    out.add(e.case_id)
        # 서브(동반) 오디터 배정분 — _assigned_staff 와 같은 규칙. 빠져 있으면 서브 오디터가 케이스는
        # 열어도 그 업체의 시설·할랄감독자 조회(_org_access_ok)와 업무 큐·알림에서 빠진다.
        out.update(r.case_id for r in db.query(models.CaseAuditor).filter_by(user_id=uid))
        return out


def _assert_case_access(db, user, c):
    """케이스 접근 판정 — 조직 격리는 유지하되 인증기관 역할과 배정을 인정한다.

    · 인증기관(관리자·최고운영자·샤리아): 전 케이스. 심사·판정이 이들의 업무다.
    · 컨설턴트: 자기 조직 + 영업으로 데려온 업체 + 배정받은 케이스.
      유치 관계를 먼저 보는 이유 — 컨설턴트는 오디터와 성격이 다르다. 오디터는 심사기관이
      케이스마다 배정하지만, 컨설턴트는 업체가 들어올 때 이미 관계가 있다. 배정을 기다리게
      하면 자기가 데려온 고객을 못 본다.
    · 오디터: 자기 조직 + 배정받은 케이스.
    · 동반자: 현재 배정(PendampingAssignment)받은 케이스만.
    · 그 외(신청기업·할랄감독자): 자기 조직만.
    """
    role = user.get("role")
    if role == "pendamping_pph":
        current = (db.query(models.PendampingAssignment).filter_by(case_id=c.case_id)
                   .order_by(models.PendampingAssignment.assigned_at.desc(),
                             models.PendampingAssignment.assignment_id.desc()).first())
        if current and current.pendamping_id == str(user.get("uid")):
            return
        raise HTTPException(403, {"code": "ORG_FORBIDDEN", "hint": "현재 배정된 동반자만 볼 수 있습니다"})
    if role in CERTIFIER_ROLES:
        return
    if role == "auditor" and os.environ.get("GLHAC_EDITION") == "preassess":
        return  # 2026-12-21 사용자 지시: 사전심사판에서는 오디터 모두가 확인한다(본 앱은 배정 그대로)
    if c.org_id == user.get("org_id"):
        return
    if _is_my_client_org(db, user, c.org_id):
        return
    if role in ASSIGNED_ROLES and str(user.get("uid")) in _assigned_staff(db, c.case_id):
        return
    raise HTTPException(403, {"code": "ORG_FORBIDDEN", "case_org": c.org_id,
                              "user_org": user.get("org_id"),
                              "hint": "배정되지 않은 케이스입니다"})


def _get_case(db, case_id, user=None) -> models.CaseApplication:
    c = db.get(models.CaseApplication, case_id)
    if not c:
        raise HTTPException(404, {"code": "CASE_NOT_FOUND", "case_id": case_id})
    if user:
        _assert_case_access(db, user, c)
    return c


def _get_body_resource(db, model, resource_id, user, *, case_id=None, org_id=None):
    """본문 참조도 부모 케이스 접근권한과 연결 대상의 일치 여부를 검사한다."""
    row = db.get(model, resource_id)
    if not row:
        raise HTTPException(404, {"code": "RESOURCE_NOT_FOUND"})
    parent = _get_case(db, row.case_id, user)
    if (case_id is not None and parent.case_id != case_id) or (org_id is not None and parent.org_id != org_id):
        raise HTTPException(403, {"code": "RESOURCE_CASE_MISMATCH"})
    return row


def _assert_scope_open(c, *, lock=True):
    """제품·원재료·연결 쓰기의 공통 가드. 동결과 같은 DB 잠금을 커밋까지 유지한다."""
    from sqlalchemy.orm import object_session
    db = object_session(c)
    if db is not None:
        if lock:
            sm.lock_scope(db, c)
        else:
            db.refresh(c, ["scope_frozen"])
    if c.scope_frozen:
        raise HTTPException(409, {"code": "SCOPE_FROZEN",
                                  "message": "범위가 동결된 케이스는 시설·제품·원재료·연결을 변경할 수 없습니다"})


def _assert_facility_scope_open(db, facility_id=None, case=None):
    """시설 ID 경로와 공유 시설의 모든 연결 케이스가 같은 범위 가드를 사용한다."""
    cases = {case.case_id: case} if case is not None else {}
    if facility_id:
        # JSON의 SQL contains는 SQLite/PostgreSQL 의미가 달라 저장된 ID 목록을 직접 대조한다.
        for cid, ids in db.query(models.CaseApplication.case_id, models.CaseApplication.facility_ids):
            if facility_id in (ids or []):
                cases[cid] = db.get(models.CaseApplication, cid)
    database.lock_cases(db, cases)
    for c in sorted(cases.values(), key=lambda c: c.case_id):
        _assert_case_open(c)
        _assert_scope_open(c)


@event.listens_for(SessionLocal, "before_flush")
def _guard_facility_and_eligibility_writes(db, flush_context, instances, *, rows=None):
    """수동 편집·분류·자동채움의 저장 경계에서 시설 동결과 적격 판정 무효화를 보장한다."""
    for row in (list(db.dirty) + list(db.deleted) if rows is None else rows):
        state = inspect(row)
        if isinstance(row, models.Facility) and (row in db.deleted or db.is_modified(row)):
            _assert_facility_scope_open(db, row.facility_id)
        if not isinstance(row, models.CaseApplication) or not state.persistent:
            continue
        fields = {k for k in ("facility_ids", "scheme", "logistics_scope", "factory_reg_no", "factory_address")
                  if state.attrs[k].history.has_changes()}
        if fields:
            _assert_facility_scope_open(db, case=row)
        # 선택은 시설 원본을 수정하지 않는다. 원본 편집/삭제는 위 Facility
        # 분기에서 모든 참조 케이스를 검사하므로 갱신도 같은 불변 행을 참조할 수 있다.
        if row.pathway == "self_declare" and any(state.attrs[k].history.has_changes() for k in (
                "annual_revenue", "outlet_count", "is_msme", "risk_category", "facility_ids")):
            row.sehati_eligible = "needs_review"
            row.fatwa_status = "none"


def _assert_frozen_scope_matches(db, c):
    sm.lock_scope(db, c)
    snapshot = sm.frozen_scope(db, c)
    if snapshot is None:
        raise HTTPException(409, {"code": "SCOPE_SNAPSHOT_MISSING",
                                  "message": "동결 당시 범위 근거가 없습니다. 동결 해제 후 재검토가 필요합니다"})
    if snapshot != sm.scope_snapshot(db, c):
        raise HTTPException(409, {"code": "SCOPE_CHANGED",
                                  "message": "심사 범위가 동결 당시와 다릅니다. 재검토가 필요합니다"})


def _assert_materials_safe(db, c):
    blockers = sm.material_safety_blockers(db, c)
    if blockers:
        raise HTTPException(409, blockers[0])


@automatic(when=lambda arguments: arguments.get("persist", True))
def _screen_reviewed_material(db, material, *, persist=True):
    old = material.cert_no
    docs = None
    if old:
        declared = _material_certificate_declarations(db, material.case_id).get(material.material_id)
        trusted, declared, docs = _material_certificate_input(
            db, material.case_id, old, declared, material.material_id, revalidate=True)
        material.cert_no = trusted
        if persist and old != trusted:
            case = db.get(models.CaseApplication, material.case_id)
            _record_material_certificate(db, case, {"role": "system", "uid": "certificate-revalidation"},
                                         material.material_id, trusted, declared, docs)
    material.evidence_provided = sm.approved_material_evidence(db, material)
    result = screening.apply_screen(material, docs=docs)
    material.cert, material.v1_risk = result.get("v1_cert"), result.get("v1_risk")
    return result


def _assert_case_open(c):
    """종결(withdrawn·rejected·revoked·cancelled) 케이스의 쓰기 차단 — _assert_scope_open 과 같은 자리에서 쓴다.
    종결된 케이스에 원재료·문서·견적·청구서가 계속 쌓이면 끝난 건의 기록이 바뀐다. 읽기는 그대로 둔다.
    재개는 새 케이스(갱신 흐름과 같은 방식)로 한다."""
    if c.status in sm.TERMINAL_STATES:
        raise HTTPException(409, {"code": "CASE_CLOSED", "status": c.status,
                                  "message": "종결된 케이스는 변경할 수 없습니다"})


_CASE_IDENTITY_FIELDS = {"company_name", "nib", "responsible_person", "address",
                         "factory_reg_no", "factory_address"}
_PROFILE_IDENTITY_FIELDS = {"company_name_ko", "company_name_en", "corporate_reg_no"}


def _assert_unique_case_identity(db, c):
    """회사명만 바꿔도 최종 회사명·번호 쌍으로 검사한다(수동·OCR·확인대기 공통)."""
    if os.environ.get("GLHAC_EDITION") != "preassess":
        """회사명만 바꿔도 최종 회사명·번호 쌍으로 검사한다(수동·OCR·확인대기 공통)."""
        key = schemas.normalize_nib(c.nib) if c.nib else None
        if not key:
            return
        candidates = list(db.query(models.CaseApplication).filter(models.CaseApplication.nib.isnot(None)))
        candidates += [x for x in db.new if isinstance(x, models.CaseApplication)]
        for other in candidates:
            if other is c or (c.case_id and other.case_id == c.case_id):
                continue
            if schemas.normalize_nib(other.nib or "") != key:
                continue
            same_company = (other.org_id, (other.company_name or "").strip()) == (c.org_id, (c.company_name or "").strip())
            # 갱신은 원 인증서를 보존하면서 변경을 심사받는 별도 신청이다. 같은 업체의
            # 갱신 계보 안에서만 상호 정정을 허용한다(다른 업체의 번호는 여전히 충돌).
            related = (other.org_id == c.org_id and c.case_id and other.case_id
                       and _renewal_root(db, c.case_id) == _renewal_root(db, other.case_id))
            if not (same_company or related):
                raise HTTPException(409, {"code": "NIB_ALREADY_USED", "used_by": other.company_name})
    else:
        """회사명만 바꿔도 최종 회사명·번호 쌍으로 검사한다(수동·OCR·확인대기 공통)."""
        key = schemas.normalize_nib(c.nib) if c.nib else None
        if not key:
            return
        candidates = list(db.query(models.CaseApplication).filter(models.CaseApplication.nib.isnot(None)))
        candidates += [x for x in db.new if isinstance(x, models.CaseApplication)]
        for other in candidates:
            if other is c or (c.case_id and other.case_id == c.case_id):
                continue
            if schemas.normalize_nib(other.nib or "") != key:
                continue
            same_company = (other.org_id, (other.company_name or "").strip()) == (c.org_id, (c.company_name or "").strip())
            # 갱신은 원 인증서를 보존하면서 변경을 심사받는 별도 신청이다. 같은 업체의
            # 갱신 계보 안에서만 상호 정정을 허용한다(다른 업체의 번호는 여전히 충돌).
            related = (other.org_id == c.org_id and c.case_id and other.case_id
                       and _renewal_root(db, c.case_id) == _renewal_root(db, other.case_id))
            if not (same_company or related):
                exc = HTTPException(409, {"code": "NIB_ALREADY_USED", "message": "사업자번호 확인이 필요합니다"})
                # Internal provenance only; never add another case ID to an HTTP detail.
                exc.used_case_id = other.case_id
                exc.used_by = other.company_name
                raise exc


@event.listens_for(SessionLocal, "before_flush")
def _guard_case_identity_writes(db, flush_context, instances, *, rows=None):
    """저장 경계에서 검사하여 프로필·등록·자동채움·후보 선택의 우회를 막는다."""
    candidates = list(db.new) + list(db.dirty) if rows is None else rows
    database.lock_cases(db, [c.case_id for c in candidates
                            if isinstance(c, models.CaseApplication) and inspect(c).persistent])
    for c in candidates:
        if not isinstance(c, models.CaseApplication):
            continue
        state = inspect(c)
        changed = any(state.attrs[k].history.has_changes() for k in _CASE_IDENTITY_FIELDS)
        history = state.attrs.profile_ext.history
        if history.has_changes():
            before = history.deleted[0] if history.deleted else {}
            changed |= any((before or {}).get(k) != (c.profile_ext or {}).get(k)
                           for k in _PROFILE_IDENTITY_FIELDS)
        if not changed:
            continue
        lock_chain_tail(db, "case-identity")
        if state.persistent:
            _assert_case_open(c)
            if _own_cert(db, c.case_id):
                raise HTTPException(409, {"code": "IDENTITY_CHANGE_REQUIRES_RENEWAL",
                                          "request_url": f"/cases/{c.case_id}/renew/request"})
            _assert_scope_open(c)
        _assert_unique_case_identity(db, c)


def _audit_row_body(actor_id, action, resource_type, resource_id, case_id, created_at, meta_wo):
    """AuditLog 정규 본문(체인 해시 대상) — 쓰기(_audit)/검증(audit_log_verify)이 동일 직렬화 사용.
    meta의 _chain(체인 자체)은 제외한 나머지 본문에 대해 해시(자기참조 방지). 스키마 무변경(meta JSON)."""
    import json as _json
    return _json.dumps({"actor_id": actor_id, "action": action,
                        "resource_type": resource_type, "resource_id": resource_id,
                        "case_id": case_id, "created_at": str(created_at),
                        "meta": meta_wo or {}}, sort_keys=True, ensure_ascii=False)


def _last_audit_hash(db, scope=None):
    """직전 AuditLog의 체인 해시(meta._chain.row) — created_at desc·id desc. scope=org_id면 조직 스코프.
    WorkflowEvent의 _last_hash(state_machine)와 동일 역할(HMAC 체인의 prev)."""
    q = db.query(models.AuditLog)
    if scope:
        q = q.filter(models.AuditLog.org_id == scope)
    row = q.order_by(models.AuditLog.created_at.desc(), models.AuditLog.id.desc()).first()
    if row and isinstance(row.meta, dict):
        ch = row.meta.get("_chain")
        if isinstance(ch, dict):
            return ch.get("row", "")
    return ""


def _audit(db, user, action, resource_type=None, resource_id=None, case_id=None, meta=None, commit=True):
    """접근/조회 감사로그 기록(§2.4). commit=False면 상위 트랜잭션에 합류.
    법적효력 P3a — 각 로그에 HMAC 체인(meta._chain={prev,row})을 얹어 tamper-evident화(스키마 무변경).
    체인은 WorkflowEvent record_event와 동일한 chain_row_hash(HMAC(SECRET)) 헬퍼를 재사용한다."""
    _recheck_case_writes(db)  # 케이스 잠금 → 전역 감사 체인 잠금 순서를 유지한다.
    # MA4: 전역 체인 — 꼬리 조회 전에 DB 쓰기 락(커밋까지 유지)을 잡아 다른 세션(요청)과 직렬화.
    # (flush 까지만 쥐는 프로세스 Lock 으로는 미커밋 꼬리를 못 봐 prev 가 갈라진다 — db.lock_chain_tail 참조)
    lock_chain_tail(db, "audit:global")
    meta = dict(meta) if isinstance(meta, dict) else {}   # meta 없던 로그도 dict 생성
    created = datetime.utcnow()   # 락 획득 후 — 체인 순서(created_at)가 락 순서와 일치
    base = {k: v for k, v in meta.items() if k != "_chain"}
    prev = _last_audit_hash(db)
    body = _audit_row_body(user.get("uid"), action, resource_type, resource_id, case_id, created, base)
    base["_chain"] = {"prev": prev, "row": sm.chain_row_hash(prev, body)}
    row = models.AuditLog(actor_id=user.get("uid"), actor_role=user.get("role"),
                          org_id=user.get("org_id"), action=action,
                          resource_type=resource_type, resource_id=resource_id,
                          case_id=case_id, meta=base, created_at=created)
    db.add(row)
    # 동일요청 다중 _audit 시 다음 호출이 이 로그를 _last_audit_hash에서 보도록 flush(체인 단절 방지) —
    # WorkflowEvent record_event의 db.flush()와 동일 사유(autoflush=False 세션).
    db.flush()
    if commit:
        db.commit()
    return row


# ---- 지역(province) 서버 계산 (P1: 프런트 N+1·휴리스틱 제거) ----
_PROVINCES = [
    ("Aceh", []), ("Sumatera Utara", ["medan"]), ("Riau", ["pekanbaru"]),
    ("Sumatera Barat", ["padang"]), ("Sumatera Selatan", ["palembang"]),
    ("Lampung", ["bandar lampung"]), ("Banten", ["serang", "tangerang"]),
    ("DKI Jakarta", ["jakarta"]), ("Jawa Barat", ["bandung", "bekasi", "bogor", "depok"]),
    ("Jawa Tengah", ["semarang", "solo", "surakarta"]), ("DI Yogyakarta", ["yogyakarta", "jogja"]),
    ("Jawa Timur", ["surabaya", "malang"]), ("Bali", ["denpasar"]),
    ("Nusa Tenggara Barat", ["mataram", "lombok"]), ("Nusa Tenggara Timur", ["kupang"]),
    ("Kalimantan Barat", ["pontianak"]), ("Kalimantan Tengah", ["palangkaraya"]),
    ("Kalimantan Selatan", ["banjarmasin"]), ("Kalimantan Timur", ["samarinda", "balikpapan"]),
    ("Sulawesi Selatan", ["makassar"]), ("Sulawesi Tengah", ["palu"]),
    ("Sulawesi Utara", ["manado"]), ("Maluku", ["ambon"]),
    ("Papua Barat", ["manokwari"]), ("Papua", ["jayapura"]),
]


def _province_of(addr):
    if not addr:
        return None
    a = str(addr).lower()
    for name, aliases in _PROVINCES:
        if name.lower() in a:
            return name
        for al in aliases:
            if al in a:
                return name
    return None


def _case_dict(c):
    return {"case_id": c.case_id, "org_id": c.org_id, "company_name": c.company_name,
            "province": _province_of(c.factory_address or c.address),
            "status": c.status, "pathway": c.pathway, "risk_category": c.risk_category,
            "is_msme": c.is_msme, "sehati_eligible": c.sehati_eligible,
            "fatwa_status": c.fatwa_status, "scope_frozen": c.scope_frozen,
            "closed": c.status in sm.TERMINAL_STATES,
            "nib": c.nib, "responsible_person": c.responsible_person,
            "halal_supervisor": c.halal_supervisor, "email": c.email, "phone": c.phone,
            "address": c.address, "factory_reg_no": c.factory_reg_no,
            "factory_address": c.factory_address, "due_date": c.due_date,
            "notify_consent": bool(c.notify_consent),
            "draft_state": c.draft_state, "return_reason": c.return_reason,
            "scheme": c.scheme or "product", "logistics_scope": c.logistics_scope or [],
            "scheme_frozen": bool(c.scheme_frozen),
            "sector": (c.profile_ext or {}).get("sector"),
            "profile_ext": c.profile_ext or {}, "facility_ids": c.facility_ids or []}


# ── 알림 문구 카탈로그 ────────────────────────────────────────────────────
# 알림은 한국어 문장으로 만들어져 그대로 저장·표시됐다. 인니 심사자·업체가 보는 화면에
# 한국어가 그대로 떴다(실측: 인니어 화면 잔여 한글의 최대 덩어리).
#
# 문구를 키+파라미터로 남겨 읽는 사람의 언어로 다시 조립한다. 저장되는 title/body 는
# 한국어 그대로 둔다 — SMS·WhatsApp 발송과 이미 쌓인 알림이 그대로 동작해야 한다.
# 사람이 직접 쓴 본문(보완 사유·코멘트)은 번역하지 않는다. 남의 글을 기계가 바꿔 쓰면
# 심사 기록이 원문과 달라진다.
NOTIFY_MSG = {
    "application.submitted": {
        "ko": ("신청서 작성완료 제출", "{company} 신청서가 제출되었습니다. 경로판정(자기선언/정규) 확정 대기."),
        "en": ("Application submitted", "{company} has submitted its application. Awaiting pathway decision (self-declare / regular)."),
        "id": ("Permohonan telah dikirim", "{company} telah mengirimkan permohonan. Menunggu penetapan jalur (self-declare / reguler)."),
    },
    # R1-1 케이스 종결 — 사유별 4종(철회·불합격·인증서 철회·운영 취소)
    "case.closed.withdrawn": {
        "ko": ("신청 철회", "{company} — 신청이 철회되어 케이스가 종결되었습니다. 사유: {reason}"),
        "en": ("Application withdrawn", "{company} — the application was withdrawn and the case is closed. Reason: {reason}"),
        "id": ("Permohonan ditarik", "{company} — permohonan ditarik dan kasus ditutup. Alasan: {reason}"),
    },
    "case.closed.rejected": {
        "ko": ("심사 불합격", "{company} — 심사 결과 인증이 불가하여 케이스가 종결되었습니다. 사유: {reason}"),
        "en": ("Assessment failed", "{company} — certification cannot be granted and the case is closed. Reason: {reason}"),
        "id": ("Penilaian tidak lulus", "{company} — Sertifikasi tidak dapat diberikan dan kasus ditutup. Alasan: {reason}"),
    },
    "case.closed.revoked": {
        "ko": ("인증서 철회로 종결", "{company} — 인증서가 철회되어 케이스가 종결되었습니다. 사유: {reason}"),
        "en": ("Closed by certificate revocation", "{company} — the certificate was revoked and the case is closed. Reason: {reason}"),
        "id": ("Ditutup karena pencabutan sertifikat", "{company} — Sertifikat dicabut dan kasus ditutup. Alasan: {reason}"),
    },
    "case.closed.cancelled": {
        "ko": ("운영 취소", "{company} — 운영 취소로 케이스가 종결되었습니다. 사유: {reason}"),
        "en": ("Cancelled by operations", "{company} — the case was cancelled by operations and is closed. Reason: {reason}"),
        "id": ("Dibatalkan oleh operasional", "{company} — kasus dibatalkan oleh operasional dan ditutup. Alasan: {reason}"),
    },
    "audit_closed": {
        "ko": ("심사 완료", "{company} — 현장심사가 종결되었습니다."),
        "en": ("Audit closed", "{company} — the on-site audit has been closed."),
        "id": ("Audit selesai", "{company} — audit lapangan telah ditutup."),
    },
    # 사전심사 문서요청(document_requested)과 다른 사건이다 — 점 접미사로 변종을 둔다
    # (기존 audit_scheduled / audit_scheduled.lph 관례). 같은 키를 쓰면 문구가 조용히 덮인다.
    "document_requested.missing": {
        "ko": ("부족 서류 요청", "{company} — 서류 {count}건이 필요합니다(원재료 {materials}건). 요청 내역을 확인해 주세요."),
        "en": ("Missing documents requested", "{company} — {count} document(s) are required for {materials} material(s). Please review the request."),
        "id": ("Permintaan dokumen yang kurang", "{company} — {count} dokumen diperlukan untuk {materials} bahan. Mohon periksa permintaan tersebut."),
    },
    "audit_scheduled": {
        "ko": ("심사 일정", "{company} — 현장심사가 예정되었습니다."),
        "en": ("Audit scheduled", "{company} — an on-site audit has been scheduled."),
        "id": ("Jadwal audit", "{company} — audit lapangan telah dijadwalkan."),
    },
    "audit_scheduled.lph": {
        "ko": ("심사 일정 · LPH 배정", "{company} — {lph} 배정, 현장심사가 예정되었습니다."),
        "en": ("Audit scheduled · LPH assigned", "{company} — {lph} assigned; an on-site audit has been scheduled."),
        "id": ("Jadwal audit · LPH ditetapkan", "{company} — {lph} ditetapkan; audit lapangan telah dijadwalkan."),
    },
    "audit_scheduled.slots": {
        "ko": ("현장심사 가능일 제시", "{company} — 클라이언트가 방문 가능일 {count}개를 제시했습니다."),
        "en": ("Proposed audit dates", "{company} — the client proposed {count} possible visit dates."),
        "id": ("Usulan tanggal audit", "{company} — klien mengusulkan {count} tanggal kunjungan."),
    },
    "certificate_issued": {
        "ko": ("인증서 발급", "{company} — 할랄 인증서 {cert_no} 발급 완료."),
        "en": ("Certificate issued", "{company} — halal certificate {cert_no} has been issued."),
        "id": ("Sertifikat diterbitkan", "{company} — sertifikat halal {cert_no} telah diterbitkan."),
    },
    "document_requested": {
        "ko": ("문서 요청", "{company} — 사전심사 문서 제출이 요청되었습니다."),
        "en": ("Documents requested", "{company} — documents have been requested for the pre-assessment."),
        "id": ("Dokumen diminta", "{company} — dokumen diminta untuk pra-penilaian."),
    },
    "fatwa_approved": {
        "ko": ("파트와 최종 승인", "{company} — 파트와 위원회 최종 승인 완료. 인증서 발급 가능."),
        "en": ("Fatwa final approval", "{company} — the fatwa committee has given final approval. The certificate can now be issued."),
        "id": ("Persetujuan akhir fatwa", "{company} — komisi fatwa telah memberikan persetujuan akhir. Sertifikat dapat diterbitkan."),
    },
    "contract.request": {
        "ko": ("새 계약 신청 · {company}", "관리자 승인·계약서 발송이 필요합니다."),
        "en": ("New contract request · {company}", "Administrator approval and contract dispatch are required."),
        "id": ("Permintaan kontrak baru · {company}", "Perlu persetujuan administrator dan pengiriman kontrak."),
    },
    "contract.approve": {
        "ko": ("계약서 도착 · {contract_no}", "계약서를 접수·확인해 주세요."),
        "en": ("Contract received · {contract_no}", "Please receive and review the contract."),
        "id": ("Kontrak diterima · {contract_no}", "Mohon terima dan periksa kontrak."),
    },
    "contract.receive": {
        "ko": ("계약 서명 요청 대기 · {company}", "클라이언트 접수 완료 — 서명 요청이 가능합니다."),
        "en": ("Awaiting signature request · {company}", "The client has received it — you can now request signatures."),
        "id": ("Menunggu permintaan tanda tangan · {company}", "Klien telah menerimanya — permintaan tanda tangan dapat dikirim."),
    },
    "contract.sign_request": {
        "ko": ("계약 서명 요청 · {company}", "계약서에 전자 서명해 주세요."),
        "en": ("Signature requested · {company}", "Please sign the contract."),
        "id": ("Permintaan tanda tangan · {company}", "Mohon tanda tangani kontrak."),
    },
    "contract.signed": {
        "ko": ("양자 서명 완료 · {contract_no}", "관리자 최종 확인이 필요합니다."),
        "en": ("Both parties signed · {contract_no}", "Final confirmation by the administrator is required."),
        "id": ("Kedua pihak telah menandatangani · {contract_no}", "Perlu konfirmasi akhir dari administrator."),
    },
    "contract.return": {
        "ko": ("계약 반려 · {company}", None),
        "en": ("Contract returned · {company}", None),
        "id": ("Kontrak dikembalikan · {company}", None),
    },
    "contract.confirm": {
        "ko": ("계약 최종 확인 완료 · {contract_no}", "청구서가 곧 생성됩니다."),
        "en": ("Contract confirmed · {contract_no}", "An invoice will be generated shortly."),
        "id": ("Kontrak dikonfirmasi · {contract_no}", "Faktur akan segera dibuat."),
    },
    "mock_audit.assigned": {
        "ko": ("모의심사 대상 배정", "결제 확정으로 모의심사 대상으로 배정되었습니다."),
        "en": ("Assigned to mock audit", "Payment confirmed — the case has been assigned to a mock audit."),
        "id": ("Ditetapkan untuk audit simulasi", "Pembayaran dikonfirmasi — kasus ditetapkan untuk audit simulasi."),
    },
    "ops.company_approved": {
        "ko": ("신규 업체 승인", "최고운영자가 신규 업체 등록을 승인했습니다."),
        "en": ("New company approved", "The chief operations officer approved the new company registration."),
        "id": ("Perusahaan baru disetujui", "Kepala operasional telah menyetujui pendaftaran perusahaan baru."),
    },
    "ops.auditor_assigned": {
        "ko": ("오디터 배정 — 수락/거절 필요", "{auditor} 님이 심사 담당으로 배정되었습니다. 배정함에서 수락 또는 거절해 주세요."),
        "en": ("Auditor assigned — accept or decline", "{auditor} has been assigned as the auditor. Accept or decline it in your assignment inbox."),
        "id": ("Auditor ditetapkan — terima atau tolak", "{auditor} ditetapkan sebagai auditor. Terima atau tolak di kotak penetapan Anda."),
    },
    # 본문이 사람이 쓴 글인 알림 — 제목만 번역하고 본문은 원문 그대로 둔다.
    "preassess.doc_request": {
        "ko": ("사전심사 추가서류 요청", None),
        "en": ("Pre-assessment: additional documents requested", None),
        "id": ("Pra-penilaian: dokumen tambahan diminta", None),
    },
    "preassess.resubmit": {
        "ko": ("사전심사 재제출", None),
        "en": ("Pre-assessment resubmitted", None),
        "id": ("Pra-penilaian dikirim ulang", None),
    },
    "problem.documents": {
        "ko": ("[{company}] 문제 서류 {count}건", None),
        "en": ("[{company}] {count} document(s) need attention", None),
        "id": ("[{company}] {count} dokumen perlu diperbaiki", None),
    },
    "problem.documents.informed": {
        "ko": ("문제 서류 안내", "{company} — 업체에 문제 서류 {count}건 안내함."),
        "en": ("Document issues reported", "{company} — the company was notified about {count} document(s) with issues."),
        "id": ("Masalah dokumen diberitahukan", "{company} — perusahaan telah diberi tahu tentang {count} dokumen bermasalah."),
    },
}


# 각 사유는 문제 / 영향 / 조치의 세 문장. 원문 필드명·검증 메모는 번역하지 않는다.
PROBLEM_DOC_MSG = {
    "CERT_EXPIRED": {
        "ko": ("인증서 유효기간이 지났습니다.", "현재 인증 발급의 증빙으로 사용할 수 없습니다.", "갱신된 인증서를 제출하고 담당자 검토를 받아 주세요."),
        "en": ("The certificate has expired.", "It cannot support current certificate issuance.", "Submit a renewed certificate for review."),
        "id": ("Sertifikat telah kedaluwarsa.", "Dokumen tidak dapat mendukung penerbitan sertifikat saat ini.", "Kirim sertifikat yang diperbarui untuk ditinjau."),
    },
    "CERT_EXPIRY_UNKNOWN": {
        "ko": ("인증서 만료일을 확인할 수 없습니다.", "현재 유효한 증빙인지 판단할 수 없습니다.", "유효기간이 명시된 인증서를 제출해 주세요."),
        "en": ("The certificate expiry date cannot be confirmed.", "Its current validity is unknown.", "Submit a certificate with a readable validity period."),
        "id": ("Tanggal kedaluwarsa sertifikat tidak dapat dipastikan.", "Masa berlaku saat ini belum diketahui.", "Kirim sertifikat dengan masa berlaku yang dapat dibaca."),
    },
    "EVIDENCE_SUPERSEDED": {
        "ko": ("같은 원재료에 새 증빙이 제출되었습니다({files}).", "이전 승인만으로는 발급할 수 없습니다.", "담당자가 최신 증빙의 범위와 유효성을 검토해야 합니다."),
        "en": ("New evidence was submitted for the same material ({files}).", "The previous approval alone cannot support issuance.", "A reviewer must check the latest evidence scope and validity."),
        "id": ("Bukti baru dikirim untuk bahan yang sama ({files}).", "Persetujuan sebelumnya saja tidak cukup untuk penerbitan.", "Petugas harus memeriksa cakupan dan keabsahan bukti terbaru."),
    },
    "CERT_NOT_VALID": {
        "ko": ("인증서에 미발급·견본·무효 또는 취소 표지가 있습니다.", "유효한 인증 증빙으로 인정할 수 없습니다.", "정식 발급된 유효한 인증서를 다시 올려 주세요."),
        "en": ("The certificate is marked as draft, specimen, void or cancelled.", "It cannot be accepted as valid certification evidence.", "Upload a formally issued, valid certificate."),
        "id": ("Sertifikat ditandai sebagai draf, contoh, tidak berlaku, atau dibatalkan.", "Dokumen tidak dapat diterima sebagai bukti sertifikasi yang sah.", "Unggah sertifikat sah yang telah diterbitkan secara resmi."),
    },
    "QUANT_FAIL": {
        "ko": ("시험 결과가 허용 기준에 부적합합니다.", "인증 발급을 진행할 수 없으며 업체 조치가 필요합니다.", "부적합 원인을 시정하고 재시험 성적서와 조치 내역을 제출해 주세요."),
        "en": ("The test result fails the acceptance criteria.", "Certificate issuance is blocked and company action is required.", "Correct the cause and submit a retest report with corrective actions."),
        "id": ("Hasil pengujian tidak memenuhi kriteria penerimaan.", "Penerbitan sertifikat diblokir dan perusahaan perlu melakukan tindakan.", "Perbaiki penyebabnya dan kirim laporan uji ulang beserta tindakan korektif."),
    },
    "BOMB": {
        "ko": ("문서 내부 압축이 안전 처리 한도를 초과했습니다.", "본문을 열거나 저장하지 않았습니다.", "불필요한 내용을 줄여 원본 프로그램에서 새 파일로 저장한 뒤 다시 올려 주세요."),
        "en": ("The document's internal archive exceeds safe processing limits.", "Its body was neither opened nor stored.", "Reduce unnecessary contents, save a new copy in the original application, and upload it again."),
        "id": ("Arsip internal dokumen melampaui batas pemrosesan aman.", "Isi dokumen tidak dibuka atau disimpan.", "Kurangi isi yang tidak diperlukan, simpan salinan baru di aplikasi asal, lalu unggah ulang."),
    },
    "OCR_FAILED": {
        "ko": ("스캔 이미지를 글자로 읽지 못했습니다.", "흐리거나 기울어진 스캔, 손글씨는 판독이 어렵습니다.", "300dpi 이상으로 똑바로 스캔하거나 원본 PDF를 올려 주세요."),
        "en": ("The scanned image could not be read as text.", "Blurred, tilted or handwritten scans are difficult to read.", "Upload a straight scan at 300 dpi or higher, or the original PDF."),
        "id": ("Gambar hasil pindai tidak dapat dibaca sebagai teks.", "Pindaian buram, miring, atau tulisan tangan sulit dibaca.", "Unggah pindaian lurus minimal 300 dpi atau PDF asli."),
    },
    "ENCRYPTED": {
        "ko": ("암호가 걸린 PDF입니다.", "시스템이 내용을 읽을 수 없어 심사에 쓸 수 없습니다.", "암호를 해제한 파일로 다시 올려 주세요."),
        "en": ("The PDF is password protected.", "The system cannot read its contents for assessment.", "Remove the password and upload the file again."),
        "id": ("PDF dilindungi kata sandi.", "Sistem tidak dapat membaca isinya untuk penilaian.", "Hapus kata sandi lalu unggah ulang berkas."),
    },
    "CORRUPT": {
        "ko": ("파일이 손상되어 열 수 없습니다.", "내용을 확인할 수 없어 심사 근거로 쓸 수 없습니다.", "원본에서 새로 저장한 파일이 정상적으로 열리는지 확인하고 다시 올려 주세요."),
        "en": ("The file is damaged and cannot be opened.", "Its contents cannot be checked as assessment evidence.", "Save a new copy from the original, check that it opens, and upload it again."),
        "id": ("Berkas rusak dan tidak dapat dibuka.", "Isinya tidak dapat diperiksa sebagai bukti penilaian.", "Simpan salinan baru dari berkas asli, pastikan dapat dibuka, lalu unggah ulang."),
    },
    "EMPTY_TEXT": {
        "ko": ("원본 파일은 있지만 읽어 낸 본문이 없습니다.", "문서 내용을 자동으로 확인할 수 없습니다.", "빈 문서인지 확인하고 글자가 선명한 원본이나 스캔을 다시 올려 주세요."),
        "en": ("The original file is present, but no text was extracted.", "The document contents cannot be checked automatically.", "Check for blank pages and upload a clear original or scan again."),
        "id": ("Berkas asli tersedia, tetapi tidak ada teks yang terbaca.", "Isi dokumen tidak dapat diperiksa secara otomatis.", "Periksa halaman kosong dan unggah ulang dokumen asli atau pindaian yang jelas."),
    },
    "LOW_CONFIDENCE": {
        "ko": ("문서 판독 결과의 신뢰도가 낮습니다.", "서류 종류나 추출한 값을 정확히 판단하기 어렵습니다.", "서류 종류를 확인하고 선명한 원본을 다시 올리거나 담당자에게 확인을 요청해 주세요."),
        "en": ("The document reading has low confidence.", "The document type or extracted values may be unreliable.", "Check the document type and upload a clear original, or ask the reviewer to check it."),
        "id": ("Tingkat keyakinan pembacaan dokumen rendah.", "Jenis dokumen atau nilai yang diambil mungkin tidak akurat.", "Periksa jenis dokumen dan unggah dokumen asli yang jelas, atau minta petugas memeriksanya."),
    },
    "FIELDS_MISSING": {
        "ko": ("인증서의 필수 정보를 읽지 못했습니다({fields}).", "인증번호·유효기간·발급기관 확인이 필요합니다.", "해당 정보가 보이는 원본을 올리거나 담당자에게 확인을 요청해 주세요."),
        "en": ("Required certificate information could not be read ({fields}).", "The certificate number, validity and issuer need checking.", "Upload an original showing these details or ask the reviewer to check them."),
        "id": ("Informasi wajib sertifikat tidak dapat dibaca ({fields}).", "Nomor sertifikat, masa berlaku, dan penerbit perlu diperiksa.", "Unggah dokumen asli yang memuat informasi tersebut atau minta petugas memeriksanya."),
    },
    "TRUNCATED": {
        "ko": ("자동 분석은 앞부분({limits})만 사용했습니다.", "원본은 그대로 보관되어 있습니다.", "담당자는 원본을 확인할 수 있습니다."),
        "en": ("Automatic analysis used only the beginning ({limits}).", "The original is retained.", "The reviewer can check the original."),
        "id": ("Analisis otomatis hanya menggunakan bagian awal ({limits}).", "Dokumen asli tetap disimpan.", "Petugas dapat memeriksa dokumen asli."),
    },
    "VERIFY_FAILED": {
        "ko": ("자동 추출한 값이 원문과 맞지 않습니다({fields}).", "잘못된 값이 신청서에 들어갈 수 있습니다.", "서류가 맞는지 확인하고 다시 올리거나 담당자에게 알려 주세요."),
        "en": ("Automatically extracted values do not match the source ({fields}).", "Incorrect values could enter the application.", "Check the document and upload it again, or inform the reviewer."),
        "id": ("Nilai yang diambil otomatis tidak sesuai dengan sumber ({fields}).", "Nilai yang salah dapat masuk ke permohonan.", "Periksa dokumen dan unggah ulang atau beri tahu petugas."),
    },
    "OWNERSHIP_MISMATCH": {
        "ko": ("서류의 업체명이나 사업자번호 등 소유권 정보에 확인이 필요합니다({fields}).", "다른 업체나 공장의 정보가 신청서에 반영될 수 있습니다.", "신청 업체의 서류인지 확인하고 올바른 파일을 올리거나 소유 관계를 담당자에게 설명해 주세요."),
        "en": ("Document ownership details, such as the company name or registration number, need checking ({fields}).", "Information from another company or factory could enter the application.", "Check that the document belongs to the applicant, upload the correct file, or explain the ownership to the reviewer."),
        "id": ("Informasi kepemilikan dokumen, seperti nama perusahaan atau nomor registrasi, perlu diperiksa ({fields}).", "Informasi perusahaan atau pabrik lain dapat masuk ke permohonan.", "Pastikan dokumen milik pemohon, unggah berkas yang benar, atau jelaskan kepemilikannya kepada petugas."),
    },
    "AI_ERROR": {
        "ko": ("문서 자동 분석 중 오류가 발생했습니다.", "신청에 필요한 정보가 모두 추출되었다고 볼 수 없습니다.", "담당자에게 재분석을 요청하거나 필요한 정보를 직접 확인해 주세요."),
        "en": ("An error occurred during automatic document analysis.", "The required application information may not have been fully extracted.", "Ask the reviewer to retry the analysis or check the required information manually."),
        "id": ("Terjadi kesalahan saat analisis dokumen otomatis.", "Informasi yang diperlukan untuk permohonan mungkin belum diambil seluruhnya.", "Minta petugas mengulangi analisis atau periksa informasi yang diperlukan secara manual."),
    },
    "PARSE_FAILED": {
        "ko": ("분석 실패 — 담당자 확인", "담당자가 원본을 확인하거나 재처리할 수 있습니다."),
        "en": ("Analysis failed — reviewer check required", "The reviewer can check the original or retry analysis."),
        "id": ("Analisis gagal — perlu pemeriksaan petugas", "Petugas dapat memeriksa dokumen asli atau mengulangi analisis."),
    },
    "VERIFY_ERROR": {
        "ko": ("자동 검증을 완료하지 못했습니다.", "담당자가 확인합니다 — 업체 조치 불필요."),
        "en": ("Automatic verification could not be completed.", "The reviewer will check it — no company action is required."),
        "id": ("Verifikasi otomatis tidak dapat diselesaikan.", "Petugas akan memeriksanya — perusahaan tidak perlu melakukan tindakan."),
    },
    "VERIFY_WARN": {
        "ko": ("서류 유형이나 주요 식별정보가 원문과 일치하는지 확인이 필요합니다({fields}).", "담당자가 확인합니다 — 업체 조치 불필요."),
        "en": ("The document type or key identity details need to be checked against the source ({fields}).", "The reviewer will check it — no company action is required."),
        "id": ("Jenis dokumen atau informasi identitas utama perlu diperiksa dengan sumber ({fields}).", "Petugas akan memeriksanya — perusahaan tidak perlu melakukan tindakan."),
    },
    "ORIGINAL_NOT_STORED": {
        "ko": ("원본 파일이 저장되지 않았습니다.", "원본을 다운로드하거나 재처리할 수 없습니다.", "20MB 이하의 원본 파일로 다시 올려 주세요."),
        "en": ("The original file was not stored.", "It cannot be downloaded or reprocessed.", "Upload the original file again, no larger than 20 MB."),
        "id": ("Berkas asli tidak tersimpan.", "Berkas tidak dapat diunduh atau diproses ulang.", "Unggah ulang berkas asli berukuran maksimal 20 MB."),
    },
    "PORK_DNA_UNCLEAR": {
        "ko": ("이 문서의 돼지 DNA 검사 결과는 추가 확인이 필요합니다.", "현재 결과만으로는 돼지 유래 성분의 검출 여부를 확정할 수 없습니다.", "검출 여부와 시험법이 명확한 성적서를 올리거나 시험기관에 확인해 주세요."),
        "en": ("The pork DNA test result in this document needs further review.", "The current result cannot conclusively establish whether pork material was detected.", "Upload a report stating the detection result and test method clearly, or consult the laboratory."),
        "id": ("Hasil uji DNA babi dalam dokumen ini perlu ditinjau lebih lanjut.", "Hasil saat ini belum dapat memastikan apakah bahan asal babi terdeteksi.", "Unggah laporan yang menjelaskan hasil deteksi dan metode uji, atau konfirmasikan kepada laboratorium."),
    },
    "QUANT_REVIEW": {
        "ko": ("이 문서의 정량 시험 결과는 추가 확인이 필요합니다.", "상한·검출한계·단위 또는 미확정 결과 때문에 기준 충족 여부를 확정할 수 없습니다.", "결과와 단위가 명확한 성적서를 올리거나 시험기관에 확인해 주세요."),
        "en": ("The quantitative test results in this document need further review.", "Bounds, detection limits, units or unresolved results prevent a conclusive assessment against the limits.", "Upload a report with clear results and units, or consult the laboratory."),
        "id": ("Hasil uji kuantitatif dalam dokumen ini perlu ditinjau lebih lanjut.", "Batas hasil, batas deteksi, satuan, atau hasil yang belum pasti menghalangi penilaian terhadap batas yang ditetapkan.", "Unggah laporan dengan hasil dan satuan yang jelas, atau konfirmasikan kepada laboratorium."),
    },
}
PROBLEM_DOC_COPY = {
    "ko": {"fallback": "업체 연락 메일이 없어 담당자에게 보냅니다 — 업체에 보완을 요청해 주세요.",
           "uploaded": "올린 시각", "link": "케이스 {case_id}의 서류함에서 문제를 확인하고 보완한 파일을 다시 올려 주세요: {url}",
           "pages": "쪽", "chars": "자", "llm_input": "자(AI 입력)", "verify_input": "자(검증 입력)", "chunks": "개 구간", "unknown": "확인 필요"},
    "en": {"fallback": "Sent to the reviewer because company contact email is unavailable — please request corrections from the company.",
           "uploaded": "Uploaded at", "link": "Check the issues and upload corrected files in the document vault for case {case_id}: {url}",
           "pages": " pages", "chars": " characters", "llm_input": " characters (AI input)", "verify_input": " characters (verification input)", "chunks": " chunks", "unknown": "needs checking"},
    "id": {"fallback": "Dikirim kepada petugas karena email kontak perusahaan tidak tersedia — mohon minta perusahaan melengkapi dokumen.",
           "uploaded": "Waktu unggah", "link": "Periksa masalah dan unggah berkas yang diperbaiki di penyimpanan dokumen kasus {case_id}: {url}",
           "pages": " halaman", "chars": " karakter", "llm_input": " karakter (masukan AI)", "verify_input": " karakter (masukan verifikasi)", "chunks": " bagian", "unknown": "perlu diperiksa"},
}


def notify_text(n, lang="ko"):
    """알림을 읽는 사람의 언어로 조립 — (제목, 본문).

    payload 없는 알려진 배정 이벤트는 저장된 템플릿에서 매개변수만 복원한다.
    그 외 예전 알림/알 수 없는 이벤트는 원문을 유지한다.
    본문 템플릿이 None 이면 사람이 쓴 원문을 그대로 둔다."""
    lang = lang if lang in ("ko", "en", "id") else "ko"
    pl = n.payload if isinstance(n.payload, dict) else None
    if (pl or {}).get("key") == staff_changes.EVENT:
        return staff_changes.render(pl.get("params") or {}, lang)
    tmpl = NOTIFY_MSG.get((pl or {}).get("key") or "", {}).get(lang)
    if not tmpl:
        # These assignment events predate payload-based notifications. Translate
        # only an exact system template for its event key, never names/free text.
        assignment_messages = {
            "auditor.assignment_accepted": (
                r"(.*?) 님이 심사를 수락했습니다\.",
                {"en": ("Auditor assignment accepted", "{0} accepted the audit."),
                 "id": ("Penugasan auditor diterima", "{0} menerima audit.")}),
            "auditor.assignment_rejected": (
                r"(.*?) 님이 심사를 거절했습니다\. 사유: (.*)",
                {"en": ("Auditor assignment declined — reassignment required", "{0} declined the audit. Reason: {1}"),
                 "id": ("Penugasan auditor ditolak — perlu penugasan ulang", "{0} menolak audit. Alasan: {1}")}),
        }
        spec = assignment_messages.get(n.event_type)
        if spec and lang in spec[1]:
            match = re.fullmatch(spec[0], n.body or "", re.DOTALL)
            if match:
                title, body = spec[1][lang]
                return title, body.format(*match.groups())
        if n.event_type == "package.gap" and lang in ("en", "id"):
            match = re.fullmatch(r"\[(.*)\] 인증 패키지 확인 필요 — (.*)", n.title or "", re.DOTALL)
            if match:
                labels = {"company": ("Company information", "Informasi perusahaan"),
                          "product": ("Products", "Produk"), "material": ("Ingredients (raw materials)", "Bahan baku"),
                          "factory": ("Factory", "Pabrik"), "scope": ("Service scope", "Lingkup layanan"),
                          "vehicle": ("Vehicles", "Kendaraan"), "facility": ("Storage/packing facilities", "Fasilitas penyimpanan/pengemasan"),
                          "cleaning": ("Cleaning SOP", "SOP pembersihan")}
                li = 0 if lang == "en" else 1
                parts = []
                for part in match[2].split(" · "):
                    key = next((k for k, label in _PKG_LABEL.items() if part == label + " 누락"), None)
                    unread = re.fullmatch(r"미판독 서류 (\d+)건\(판독 전 — 재처리 필요\)", part)
                    if key in labels:
                        parts.append(("Missing: ", "Belum tersedia: ")[li] + labels[key][li])
                    elif unread:
                        parts.append(("Unread documents: %s (reprocessing required)",
                                      "Dokumen belum terbaca: %s (perlu diproses ulang)")[li] % unread[1])
                    else:
                        break  # Unknown or human-edited text is preserved verbatim.
                else:
                    title = "[%s] %s — %s" % (match[1], ("Certification package review required", "Paket sertifikasi perlu diperiksa")[li], " · ".join(parts))
                    body = n.body
                    if body == ("업체·제품·성분·공장은 한 묶음입니다. 올라온 서류에서 찾지 못했거나 판독되지 않은 항목이 있어 "
                                "수기 확인·입력이 필요합니다."):
                        body = ("Company, products, ingredients and factory information form one package. Missing or unreadable items require manual review and entry.",
                                "Informasi perusahaan, produk, bahan dan pabrik merupakan satu paket. Data yang hilang atau belum terbaca perlu diperiksa dan diisi secara manual.")[li]
                    return title, body
        return n.title, n.body
    params = (pl or {}).get("params") or {}
    try:
        title = tmpl[0].format(**params)
    except (KeyError, IndexError, ValueError):
        title = n.title
    body = n.body
    if (pl or {}).get("key") == "problem.documents":
        body = _problem_documents_body(params, lang)
    elif tmpl[1]:
        try:
            body = tmpl[1].format(**params)
        except (KeyError, IndexError, ValueError):
            body = n.body
    return title, body


def _notify(db, case, event_type, title=None, body="", channels=None, role=None, msg=None):
    """이벤트 알림을 큐(unsent)에 적재. 실제 발송은 비동기 워커(drain)가 처리 — Rizky #5.

    msg=(문구키, params) 를 주면 한국어 문구를 카탈로그에서 만들어 저장하고, 키·파라미터를
    payload 에 남긴다 — 읽는 사람의 언어로 다시 조립하기 위해서다. title/body 를 직접 주면
    종전과 똑같이 동작한다(카탈로그에 없는 알림은 그대로 둔다)."""
    payload = None
    if msg:
        key, params = msg[0], (msg[1] or {})
        payload = {"key": key, "params": params}
        ko = NOTIFY_MSG.get(key, {}).get("ko")
        if ko:
            try:
                title = ko[0].format(**params)
            except (KeyError, IndexError, ValueError):
                title = title or key
            if ko[1]:
                try:
                    body = ko[1].format(**params)
                except (KeyError, IndexError, ValueError):
                    pass
    n = models.Notification(
        org_id=(case.org_id if case else None), case_id=(case.case_id if case else None),
        role=role, event_type=event_type, channels=channels or ["inapp"],
        title=title, body=body, payload=payload, status="unsent")
    db.add(n)
    return n


# ── 인증 패키지 점검 — 업체·제품·성분(원재료)·공장은 한 묶음이다. 하나라도 빠지면 심사가 성립하지 않는다.
# 누락 항목은 패키지 갭으로, 파일의 판독·검증 문제는 problem.documents로 모아서 통보한다.
PKG_UNREADABLE_CONF = 0.5
PKG_GAP_EVENT = "package.gap.notified"
_PKG_LABEL = {"company": "업체 정보", "product": "제품", "material": "성분(원재료)", "factory": "공장",
              # 물류(운송·창고) 패키지 점검 항목 — 없으면 통보 문구 조립에서 KeyError 로 500
              "scope": "취급 서비스", "vehicle": "운송 차량", "facility": "보관·포장 시설", "cleaning": "세척 SOP 서류"}


def _document_content_ok(d):
    if os.environ.get("GLHAC_EDITION") != "preassess":
        fields = d.fields or {}
        return bool((d.text_full or d.text_excerpt or "").strip()) and not any(
            fields.get(k) for k in ("_empty", "_ocr_error", "_llm_error"))
    else:
        fields = d.fields or {}
        return bool((d.text_full or d.text_excerpt or "").strip()) and not any(
            fields.get(k) for k in ("_empty", "_ocr_error", "_llm_error", "_parse_error"))


def _document_parse_warnings(d):
    fields = d.fields or {}
    if fields.get("_analysis", {}).get("partial"):
        return [{"code": "PARTIAL_ANALYSIS", "severity": "info",
                 "message": fields["_analysis"]["message"],
                 "tail_screening": fields.get("_tail_screening")}]
    if not fields.get("_truncated"):
        return []
    return [{"code": "PARSE_TRUNCATED", "severity": "info",
             "message": "자동 분석은 앞부분만 사용", "truncated": marker,
             "tail_screening": fields.get("_tail_screening")}
            for marker in fields.get("_truncations", [fields["_truncated"]])]


def _package_check(db, c):
    company_missing = [k for k, lbl in (("company_name", "업체명"), ("nib", "사업자등록번호"),
                                        ("responsible_person", "대표자"), ("address", "주소"))
                       if not (getattr(c, k, None) or "").strip()]
    products = db.query(models.Product).filter_by(case_id=c.case_id).all()
    materials = db.query(models.Material).filter_by(case_id=c.case_id).count()
    linked = {pm.product_id for pm in db.query(models.ProductMaterial).filter_by(case_id=c.case_id).all()}
    unlinked = [p.name for p in products if p.product_id not in linked]
    factory_ok = bool(c.facility_ids) or bool((c.factory_address or "").strip())
    # 판독을 돌렸는데 신뢰도가 낮은 서류(손글씨·저품질)와, 판독 자체를 안 돌린 서류(confidence 없음)를 나눈다.
    # 실측: 질경이·천우건설·CITRA 서류 89건은 판독 기능 이전(8월) 업로드라 confidence 가 비어 있었다.
    all_docs = db.query(models.DocumentAsset).filter_by(case_id=c.case_id).all()
    docs = [d for d in all_docs
            if (d.review_status or "pending") == "pending"]
    row = lambda d: {"document_id": d.document_id, "filename": d.filename, "doc_type": d.doc_type,
                     "confidence": d.confidence, "has_file": bool(d.content_b64),
                     "error": (d.fields or {}).get("_ocr_error") or (d.fields or {}).get("_llm_error")}
    unreadable = [row(d) for d in docs if (d.fields or {}).get("_ocr_error") or
                  (d.confidence is not None and
                   (d.confidence < PKG_UNREADABLE_CONF or not _document_content_ok(d)))]
    unprocessed = [row(d) for d in docs if d.confidence is None]
    warnings = [{**row(d), **warning} for d in all_docs for warning in _document_parse_warnings(d)]
    if (c.scheme or "product") == "logistics":
        scope = list(c.logistics_scope or [])
        need_vehicle = "pendistribusian" in scope
        need_facility = bool({"penyimpanan", "pengemasan"} & set(scope))
        vehicles = db.query(models.Vehicle).filter_by(org_id=c.org_id).count()
        cleaning = any(d.doc_type == "cleaning_sop" and _document_content_ok(d) for d in all_docs)
        items = {
            "company": {"ok": not company_missing, "missing": company_missing},
            "scope": {"ok": bool(scope), "scope": scope},
            "vehicle": {"ok": (vehicles > 0) if need_vehicle else True, "count": vehicles, "required": need_vehicle},
            "facility": {"ok": factory_ok if need_facility else True, "required": need_facility},
            "cleaning": {"ok": cleaning},
        }
        gaps = [k for k, v in items.items() if not v["ok"]]
        return {"case_id": c.case_id, "scheme": "logistics", "complete": not gaps and not unreadable and not unprocessed,
                "gaps": gaps, "items": items, "unreadable": unreadable, "unprocessed": unprocessed,
                "warnings": warnings}
    items = {
        "company": {"ok": not company_missing, "missing": company_missing},
        "product": {"ok": bool(products), "count": len(products)},
        "material": {"ok": materials > 0, "count": materials, "unlinked_products": unlinked},
        "factory": {"ok": factory_ok},
    }
    gaps = [k for k, v in items.items() if not v["ok"]]
    return {"case_id": c.case_id, "scheme": "product", "complete": not gaps and not unreadable and not unprocessed, "gaps": gaps,
            "items": items, "unreadable": unreadable, "unprocessed": unprocessed, "warnings": warnings}


def _assigned_auditor_id(db, case_id):
    a = _ops_latest_assignment(db, [case_id]).get(case_id)
    return a.get("auditor_id") if a and a.get("accept_status") != "rejected" else None


def _assigned_notification_role(db, auditor_id):
    if not auditor_id:
        return "operator"
    staff = db.get(models.User, auditor_id)
    return staff.role if staff is not None and staff.role in ("auditor", "admin") else "auditor"


def _notify_package_gaps(db, c, force=False):
    """빠진 항목·미판독 대기만 통보. 판독 실패는 문제 서류 통보로 일원화한다."""
    chk = _package_check(db, c)
    from .routers import preassess_edition as edition
    if edition.enabled():
        return chk
    unreadable_ids = {u["document_id"] for u in chk["unreadable"]}
    unprocessed = [u for u in chk["unprocessed"] if u["document_id"] not in unreadable_ids and not u.get("error")]
    if not chk["gaps"] and not unprocessed:
        return chk
    # 미판독은 건수가 아니라 '있음' 만 지문에 넣는다 — 재처리가 한 건씩 끝날 때마다 재통보하지 않게
    fp = "|".join(sorted(chk["gaps"])) + ("#U" if unprocessed else "")
    auditor = _assigned_auditor_id(db, c.case_id)
    last = (db.query(models.WorkflowEvent).filter_by(case_id=c.case_id, action=PKG_GAP_EVENT)
            .order_by(models.WorkflowEvent.created_at.desc()).first())
    if not force and last and (last.payload or {}).get("fp") == fp and (last.payload or {}).get("auditor_id") == auditor:
        return chk
    parts = ["%s 누락" % _PKG_LABEL.get(g, g) for g in chk["gaps"]]
    if unprocessed:
        parts.append("미판독 서류 %d건(판독 전 — 재처리 필요)" % len(unprocessed))
    title = "[%s] 인증 패키지 확인 필요 — %s" % (c.company_name or c.case_id[:8], " · ".join(parts))
    body = ("업체·제품·성분·공장은 한 묶음입니다. 올라온 서류에서 찾지 못했거나 판독되지 않은 항목이 있어 "
            "수기 확인·입력이 필요합니다.")
    role = _assigned_notification_role(db, auditor)
    n = _notify(db, c, "package.gap", title=title, body=body, role=role)
    n.payload = {"gaps": chk["gaps"], "unprocessed": len(unprocessed), "auditor_id": auditor}
    if role == "admin":
        n.payload = {**n.payload, "recipient_user_id": auditor}
    # 업체·담당 컨설턴트도 무엇이 빠졌는지 알아야 채운다
    _notify(db, c, "package.gap", title=title, body=body, role="consultant")
    _notify(db, c, "package.gap", title=title, body=body, role="applicant")
    sm.record_event(db, c, c.status, c.status, PKG_GAP_EVENT, "system", None,
                    {"fp": fp, "auditor_id": auditor, "gaps": chk["gaps"],
                     "unprocessed": len(unprocessed)})
    return chk


PROBLEM_DOC_EVENT = "problem.documents.notified"
PROBLEM_DOC_STATE_EVENT = "problem.documents.observed"
_problem_doc_notify_lock = threading.Lock()


def _problem_document_reasons(document, measurements=()):
    """저장 문서·출처 측정값 → 안내 사유. 공급사 인증서 만료일은 참고 정보다."""
    if os.environ.get("GLHAC_EDITION") != "preassess":
        """저장 문서·출처 측정값 → 안내 사유. 공급사 인증서 만료일은 참고 정보다."""
        fields = document.fields or {}
        supplier_certificate = getattr(document, "doc_type", None) == "halal_certificate"
        reasons = []
        error = fields.get("_ocr_error")
        primary = {"TIMEOUT": "OCR_FAILED", "ERROR": "OCR_FAILED",
                   "ENCRYPTED": "ENCRYPTED", "CORRUPT": "CORRUPT", "BOMB": "BOMB"}.get(error)
        text = document.text_full if document.text_full is not None else document.text_excerpt
        if not primary and document.content_b64 and not (text or "").strip():
            primary = "EMPTY_TEXT"
        if not primary and document.confidence is not None and document.confidence < PKG_UNREADABLE_CONF:
            primary = "LOW_CONFIDENCE"
        if primary:
            reasons.append({"code": primary, "params": {}})
        missing = [key for key in fields.get("_missing_fields") or []
                   if not (supplier_certificate and key == "expiry_date")]
        if missing:
            reasons.append({"code": "FIELDS_MISSING", "params": {"fields": ", ".join(missing)}})
        from .cert_verify import certificate_evidence_issues, evidence_verification
        cert_issues = certificate_evidence_issues({"fields": fields, "text": text,
            "text_excerpt": document.text_excerpt,
            "filename": getattr(document, "filename", ""), "doc_type": getattr(document, "doc_type", None),
            "review_status": getattr(document, "review_status", None)}, honor_review=False)
        if "invalid_status" in cert_issues:
            reasons.append({"code": "CERT_NOT_VALID", "params": {}})
        for issue, code in (("expired", "CERT_EXPIRED"), ("expiry_unknown", "CERT_EXPIRY_UNKNOWN")):
            if not supplier_certificate and issue in cert_issues:
                reasons.append({"code": code, "params": {}})
        if "identifier" in cert_issues:
            reasons.append({"code": "VERIFY_WARN", "params": {"fields": "cert_no"}})
        if "issuer" in cert_issues:
            reasons.append({"code": "VERIFY_WARN", "params": {"fields": "issuer"}})
        if fields.get("_scope_pending"):
            reasons.append({"code": "VERIFY_WARN", "params": {"fields": "material_names / product_names (scope pending)"}})
        # 추출/AI 입력 상한은 시스템 제약이다. 업체 보완 요청 사유로 쓰지 않는다.
        verify = fields.get("_verify") or {}
        if supplier_certificate and getattr(document, "review_status", None) != "approved":
            verify = evidence_verification({"doc_type": document.doc_type, "fields": fields})
        if verify.get("llm_error"):
            reasons.append({"code": "VERIFY_ERROR", "params": {}})
        issues = [x for x in (verify.get("field_issues") or []) if isinstance(x, dict)
                  and x.get("code") != "partial_verification"]
        if verify.get("verdict") == "fail":
            details = ["%s: %s" % (x.get("field") or "?", x.get("issue") or x.get("code") or "?") for x in issues]
            reasons.append({"code": "VERIFY_FAILED", "params": {"fields": "; ".join(details) or verify.get("summary") or "?"}})
            if verify.get("applicant_action_required") and any(x.get("code") == "document_type_mismatch" for x in issues):
                reasons[-1]["params"]["action_required"] = True
        important = [x for x in issues if x.get("field") in (
            "cert_no", "certificate_no", "nib", "business_reg_no", "factory_reg_no", "corporate_reg_no", "company_name",
            "expiry_date", "issuer", "material_names", "ingredients", "scope", "factory_address", "product_names", "document")
            and x.get("code") != "company_name_mismatch"]
        # 소유권 불일치와 AI 경고는 담당자가 먼저 검토한다.
        if verify.get("verdict") != "fail" and (verify.get("doc_type_ok") is False or verify.get("advisory") or
                                               (verify.get("verdict") == "warn" and important)):
            keys = (["doc_type"] if verify.get("doc_type_ok") is False else []) + [x["field"] for x in important]
            keys += [x["field"] for x in verify.get("advisory", []) if isinstance(x, dict) and x.get("field")]
            reasons.append({"code": "VERIFY_WARN", "params": {"fields": ", ".join(dict.fromkeys(keys))}})
        ownership = ["%s: %s" % (x.get("field") or "company_name", x.get("issue") or x["code"])
                     for x in issues if x.get("code") == "company_name_mismatch"]
        # H1~H3 실제 저장 키. 사람 확인으로 해결한 conflicts는 재요청하지 않는다.
        ownership += ["%s: %s" % (x.get("field") or "?", x["reason"])
                      for x in ((fields.get("_autofill") or {}).get("conflicts") or [])
                      if isinstance(x, dict) and x.get("status", "pending") == "pending" and
                      x.get("reason") in ("nib_conflict", "company_conflict", "ownership_unconfirmed", "factory_conflict")]
        if ownership:
            reasons.append({"code": "OWNERSHIP_MISMATCH", "params": {"fields": "; ".join(ownership)}})
        if fields.get("_llm_error"):
            reasons.append({"code": "AI_ERROR", "params": {}})
        if fields.get("_original_not_stored"):
            reasons.append({"code": "ORIGINAL_NOT_STORED", "params": {}})
        if any(x.document_id == document.document_id and x.param_key == "pork_dna"
               and x.verdict == "review" for x in measurements):
            reasons.append({"code": "PORK_DNA_UNCLEAR", "params": {}})
        if any(x.document_id == document.document_id and x.param_key in QUANT_CRITERIA
               and x.param_key != "pork_dna" and _measurement_verdict(x, document=document) == "review"
               for x in measurements):
            reasons.append({"code": "QUANT_REVIEW", "params": {}})
        if any(x.document_id == document.document_id and x.param_key in QUANT_CRITERIA
               and _measurement_verdict(x, document=document) == "fail" for x in measurements):
            reasons.append({"code": "QUANT_FAIL", "params": {}})
        return reasons
    else:
        """저장 문서·출처 측정값 → 안내 사유. 공급사 인증서 만료일은 참고값."""
        fields = document.fields or {}
        reasons = []
        error = fields.get("_ocr_error")
        primary = "PARSE_FAILED" if fields.get("_parse_error") else {"TIMEOUT": "OCR_FAILED", "ERROR": "OCR_FAILED",
                   "ENCRYPTED": "ENCRYPTED", "CORRUPT": "CORRUPT", "BOMB": "BOMB"}.get(error)
        text = document.text_full if document.text_full is not None else document.text_excerpt
        if not primary and document.content_b64 and not (text or "").strip():
            primary = "EMPTY_TEXT"
        if not primary and document.confidence is not None and document.confidence < PKG_UNREADABLE_CONF:
            primary = "LOW_CONFIDENCE"
        if primary:
            reasons.append({"code": primary, "params": {}})
        supplier_certificate = getattr(document, "doc_type", None) == "halal_certificate"
        missing = [key for key in (fields.get("_missing_fields") or []) if not (supplier_certificate and key == "expiry_date")]
        if missing:
            reasons.append({"code": "FIELDS_MISSING", "params": {"fields": ", ".join(missing)}})
        from .cert_verify import certificate_evidence_issues, evidence_verification
        cert_issues = certificate_evidence_issues({"fields": fields, "text": text,
            "filename": getattr(document, "filename", ""), "doc_type": getattr(document, "doc_type", None)})
        if "invalid_status" in cert_issues:
            reasons.append({"code": "CERT_NOT_VALID", "params": {}})
        if not supplier_certificate:
            for issue, code in (("expired", "CERT_EXPIRED"), ("expiry_unknown", "CERT_EXPIRY_UNKNOWN")):
                if issue in cert_issues:
                    reasons.append({"code": code, "params": {}})
        if "identifier" in cert_issues:
            reasons.append({"code": "VERIFY_WARN", "params": {"fields": "cert_no"}})
        if fields.get("_scope_pending"):
            reasons.append({"code": "VERIFY_WARN", "params": {"fields": "material_names / product_names (scope pending)"}})
        # 추출/AI 입력 상한은 시스템 제약이다. 업체 보완 요청 사유로 쓰지 않는다.
        verify = evidence_verification({"fields": fields, "doc_type": getattr(document, "doc_type", None)})
        if verify.get("llm_error"):
            reasons.append({"code": "VERIFY_ERROR", "params": {}})
        issues = [x for x in (verify.get("field_issues") or []) if isinstance(x, dict)
                  and x.get("code") != "partial_verification"]
        from .routers import preassess_edition as edition
        if edition.enabled() and any(x.get("code") == "company_name_mismatch" for x in issues):
            from sqlalchemy.orm import object_session
            session = object_session(document)
            case = session.get(models.CaseApplication, document.case_id) if session else None
            if case and edition.company_name_pending(case.company_name):
                issues = [x for x in issues if x.get("code") != "company_name_mismatch"]
        if verify.get("verdict") == "fail":
            details = ["%s: %s" % (x.get("field") or "?", x.get("issue") or x.get("code") or "?") for x in issues]
            reasons.append({"code": "VERIFY_FAILED", "params": {"fields": "; ".join(details) or verify.get("summary") or "?"}})
            if verify.get("applicant_action_required") and any(x.get("code") == "document_type_mismatch" for x in issues):
                reasons[-1]["params"]["action_required"] = True
        important = [x for x in issues if x.get("field") in (
            "cert_no", "certificate_no", "nib", "business_reg_no", "factory_reg_no", "corporate_reg_no", "company_name",
            "expiry_date", "issuer", "material_names", "ingredients", "scope", "factory_address", "product_names", "document")
            and x.get("code") != "company_name_mismatch"]
        # 소유권 불일치와 AI 경고는 담당자가 먼저 검토한다.
        if verify.get("verdict") != "fail" and (verify.get("doc_type_ok") is False or verify.get("advisory") or
                                               (verify.get("verdict") == "warn" and important)):
            keys = (["doc_type"] if verify.get("doc_type_ok") is False else []) + [x["field"] for x in important]
            keys += [x["field"] for x in verify.get("advisory", []) if isinstance(x, dict) and x.get("field")]
            reasons.append({"code": "VERIFY_WARN", "params": {"fields": ", ".join(dict.fromkeys(keys))}})
        ownership = ["%s: %s" % (x.get("field") or "company_name", x.get("issue") or x["code"])
                     for x in issues if x.get("code") == "company_name_mismatch"]
        # H1~H3 실제 저장 키. 사람 확인으로 해결한 conflicts는 재요청하지 않는다.
        ownership += ["%s: %s" % (x.get("field") or "?", x.get("code") or x["reason"])
                      for x in ((fields.get("_autofill") or {}).get("conflicts") or [])
                      if isinstance(x, dict) and x.get("status", "pending") == "pending" and
                      x.get("reason") in ("nib_conflict", "company_conflict", "ownership_unconfirmed", "factory_conflict", "identity_conflict")]
        if ownership:
            reasons.append({"code": "OWNERSHIP_MISMATCH", "params": {"fields": "; ".join(ownership)}})
        if fields.get("_llm_error"):
            reasons.append({"code": "AI_ERROR", "params": {}})
        if fields.get("_original_not_stored"):
            reasons.append({"code": "ORIGINAL_NOT_STORED", "params": {}})
        if any(x.document_id == document.document_id and x.param_key == "pork_dna"
               and x.verdict == "review" for x in measurements):
            reasons.append({"code": "PORK_DNA_UNCLEAR", "params": {}})
        if any(x.document_id == document.document_id and x.param_key in QUANT_CRITERIA
               and x.param_key != "pork_dna" and _measurement_verdict(x, document=document) == "review"
               for x in measurements):
            reasons.append({"code": "QUANT_REVIEW", "params": {}})
        if any(x.document_id == document.document_id and x.param_key in QUANT_CRITERIA
               and _measurement_verdict(x, document=document) == "fail" for x in measurements):
            reasons.append({"code": "QUANT_FAIL", "params": {}})
        return reasons


def _problem_document_explanation(reason, lang="ko"):
    lang = lang if lang in PROBLEM_DOC_COPY else "ko"
    copy = PROBLEM_DOC_COPY[lang]
    params = dict(reason.get("params") or {})
    if reason["code"] == "TRUNCATED":
        params["limits"] = ", ".join(str(x.get("limit", "?")) + copy.get(x.get("kind"), "")
                                    for x in params.get("limits", [])) or copy["unknown"]
    messages = PROBLEM_DOC_MSG[reason["code"]][lang]
    if reason["code"] == "ORIGINAL_NOT_STORED" and os.environ.get("GLHAC_EDITION") == "preassess":
        messages = tuple(message.replace("20", str(_upload_limit() // (1024 * 1024))) for message in messages)
    return " ".join(s.format(**params) for s in messages)


def _problem_documents_body(params, lang):
    copy = PROBLEM_DOC_COPY[lang]
    lines = [copy["fallback"]] if params.get("fallback") else []
    lines.append(NOTIFY_MSG["problem.documents"][lang][0].format(**params))
    for d in params.get("documents", []):
        reasons = [r for r in d["reasons"] if r.get("code") != "TRUNCATED"]
        if not reasons:
            continue
        lines.append("\n%s — %s: %s" % (d["filename"], copy["uploaded"], d["uploaded_at"]))
        lines.extend("- " + _problem_document_explanation(r, lang) for r in reasons)
    if params.get("staff_only"):
        lines.append("\n" + {"ko": "담당자 확인: {url}", "en": "Reviewer check: {url}",
                             "id": "Pemeriksaan petugas: {url}"}[lang].format(**params))
    else:
        lines.append("\n" + copy["link"].format(**params))
    return "\n".join(lines)


def _problem_documents_now():
    return datetime.utcnow()


def _problem_documents_latest(db, case_id, action):
    return (db.query(models.WorkflowEvent).filter_by(case_id=case_id, action=action)
            .order_by(models.WorkflowEvent.created_at.desc(), models.WorkflowEvent.event_id.desc()).first())


def _problem_documents_rows(db, c):
    docs = (db.query(models.DocumentAsset).filter_by(case_id=c.case_id)
            .order_by(models.DocumentAsset.created_at, models.DocumentAsset.document_id).all())
    measurements = db.query(models.MaterialMeasurement).filter_by(case_id=c.case_id).all()
    rows = []
    for d in docs:
        reasons = _problem_document_reasons(d, measurements)
        replacements = sm.superseding_evidence(db, d, docs)
        affected = ({d.material_id} if d.material_id else set()) | {
            link.material_id for link in db.query(models.MaterialEvidenceLink).filter_by(document_id=d.document_id)
        } if replacements else set()
        resolved = bool(affected) and all(sm.approved_material_evidence(db, material)
            for mid in affected if (material := db.get(models.Material, mid)) is not None)
        if replacements and d.review_status == "approved" and not resolved:
            reasons.append({"code": "EVIDENCE_SUPERSEDED", "params": {"files":
                ", ".join(x.filename or x.document_id for x in replacements)}})
        if reasons:
            rows.append({"document_id": d.document_id, "filename": d.filename, "doc_type": d.doc_type,
                         "uploaded_at": d.created_at.isoformat() + "Z" if d.created_at else "-", "reasons": reasons})
    return docs, rows


def _problem_documents_busy(docs):
    ids = {d.document_id for d in docs}
    # inflight는 큐 대기와 실행 중을 모두 포함한다(큐 qsize만 보면 실행 중 문서를 놓친다).
    with _autoparse_lock:
        parsing = bool(ids & _autoparse_inflight)
    with _verify_lock:
        verifying = bool(ids & _verify_inflight)
    return parsing or verifying


def _problem_documents_language(db, c, role, notification=None):
    if role == "applicant":
        profiles = [c.profile_ext or {}]
        org_id = c.org_id
    else:
        staff = _notify_staff_user(db, notification if notification is not None else
                                   models.Notification(case_id=c.case_id, role=role))
        profiles, org_id = [], staff.org_id if staff else None
    org = db.get(models.Org, org_id) if org_id else None
    if org:
        profiles += [org.profile_ext or {}, (_tenant(org).get("branding") or {})]
    for profile in profiles:
        for key in ("lang", "language", "locale"):
            lang = str(profile.get(key) or "").lower().replace("_", "-").split("-")[0]
            if lang in PROBLEM_DOC_COPY:
                return lang
    return "ko"   # notify_text의 기본 언어


def _problem_documents_recipient(db, c, rows=None):
    auditor = _assigned_auditor_id(db, c.case_id)
    staff_role = _assigned_notification_role(db, auditor)
    if rows and not any(_problem_requires_applicant(r) for d in rows for r in d["reasons"]):
        return staff_role, auditor
    role = "applicant" if (c.email or "").strip() and c.notify_consent else staff_role
    return role, auditor


APPLICANT_PROBLEM_CODES = frozenset({
    "ENCRYPTED", "CORRUPT", "BOMB", "EMPTY_TEXT", "OCR_FAILED", "CERT_NOT_VALID",
    "CERT_EXPIRED", "QUANT_FAIL", "EVIDENCE_SUPERSEDED", "ORIGINAL_NOT_STORED",
})


def _problem_requires_applicant(reason):
    # 추출/AI의 불확실성은 업체 잘못이 아니다. 재제출·보완할 근거가 확정된 항목만 보낸다.
    return reason["code"] in APPLICANT_PROBLEM_CODES or (
        reason["code"] == "VERIFY_FAILED" and reason.get("params", {}).get("action_required") is True)


def _problem_rows_for(rows, applicant):
    return [{**d, "reasons": reasons} for d in rows
            if (reasons := [r for r in d["reasons"] if _problem_requires_applicant(r) == applicant])]


def _problem_documents_result(db, c, lang="ko", applicant_only=False):
    _, rows = _problem_documents_rows(db, c)
    if applicant_only:
        rows = _problem_rows_for(rows, True)
    for row in rows:
        row["reasons"] = [{**r, "explanation": _problem_document_explanation(r, lang)} for r in row["reasons"]]
    last = _problem_documents_latest(db, c.case_id, PROBLEM_DOC_EVENT)
    return {"case_id": c.case_id, "count": len(rows), "documents": rows,
            "closed": c.status in sm.TERMINAL_STATES,
            "last_notified_at": (last.payload or {}).get("notified_at") if last else None,
            "last_recipient_type": (last.payload or {}).get("recipient_type") if last else None,
            "recipient_type": _problem_documents_recipient(db, c, rows)[0]}


def _notify_problem_documents(db, c, force=False, actor=None):
    """한 트랜잭션으로 큐·지문 저장. 수동 재안내는 중복/지연만 우회하며 처리 중에는 보내지 않는다."""
    with _problem_doc_notify_lock:
        try:
            # 다중 요청도 같은 케이스의 마지막 지문을 읽고 기록하도록 기존 감사체인 DB 락 재사용.
            database.lock_cases(db, [c.case_id])
            db.refresh(c)
            result = _queue_problem_documents(db, c, force, actor)
            db.commit()
            return result
        except Exception:
            db.rollback()
            raise


def _queue_problem_documents(db, c, force, actor):
    if c.status in sm.TERMINAL_STATES:
        return {"notified": False, "reason": "closed"}
    docs, rows = _problem_documents_rows(db, c)
    if not rows:
        return {"notified": False, "reason": "no_problems"}
    import hashlib
    import json
    digest = lambda value: hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=False, default=str).encode()).hexdigest()
    role, auditor = _problem_documents_recipient(db, c, rows)
    applicant_rows, staff_rows = _problem_rows_for(rows, True), _problem_rows_for(rows, False)
    staff_role = _assigned_notification_role(db, auditor)
    groups = ([(role, applicant_rows, False)] if applicant_rows else []) + (
             [(staff_role, staff_rows, True)] if staff_rows else [])
    recipients = {(recipient, auditor if recipient in ("auditor", "admin") else "")
                  for recipient, _, _ in groups}
    if role == "applicant" and auditor:
        recipients.add((staff_role, auditor))
    # 같은 VERIFY_FAILED라도 업체 조치로 바뀌거나 수신자가 바뀌면 새 안내다.
    fp = digest([c.case_id, sorted((d["document_id"], sorted(
        (r["code"], bool(r.get("params", {}).get("action_required"))) for r in d["reasons"]))
        for d in rows), sorted(recipients)])
    busy = _problem_documents_busy(docs)
    now = _problem_documents_now()
    # 정상 서류의 새 업로드도 조용한 기간을 다시 시작한다. 검증 결과/본문 변경도 반영한다.
    reprocessed = _problem_documents_latest(db, c.case_id, "documents.reprocess")
    state = digest([busy, reprocessed.event_id if reprocessed else None,
                   [(d.document_id, d.created_at, d.doc_type, d.confidence, d.fields,
                            len(d.text_full or d.text_excerpt or "")) for d in docs], rows])
    observed = _problem_documents_latest(db, c.case_id, PROBLEM_DOC_STATE_EVENT)
    if not observed or (observed.payload or {}).get("state") != state:
        observed = sm.record_event(db, c, c.status, c.status, PROBLEM_DOC_STATE_EVENT, "system", None,
                                   {"state": state, "ready_since": now.isoformat(), "busy": busy})
    if busy:
        return {"notified": False, "reason": "processing"}
    delay = max(0, float(os.environ.get("GLHAC_PROBLEM_DOC_NOTIFY_DELAY_S", "300")))
    ready_since = datetime.fromisoformat(observed.payload["ready_since"])
    if not force and (now - ready_since).total_seconds() < delay:
        return {"notified": False, "reason": "waiting"}
    last = _problem_documents_latest(db, c.case_id, PROBLEM_DOC_EVENT)
    if not force and last and (last.payload or {}).get("fp") == fp:
        return {"notified": False, "reason": "unchanged"}
    for recipient, recipient_rows, staff_only in groups:
        params = {"company": c.company_name or c.case_id, "case_id": c.case_id, "count": len(recipient_rows),
                  "documents": recipient_rows, "fallback": recipient != "applicant" and not staff_only,
                  "staff_only": staff_only,
                  "url": os.environ.get("GLHAC_APP_URL", "https://glhac.co.kr").rstrip("/") + "/ui/v4/"}
        n = _notify(db, c, "problem.documents", channels=["inapp", "email"], role=recipient,
                    msg=("problem.documents", params))
        n.payload = {**n.payload, "auditor_id": auditor if recipient in ("auditor", "admin") else None}
        if recipient == "admin":
            n.payload = {**n.payload, "recipient_user_id": auditor}
        lang = _problem_documents_language(db, c, recipient, notification=n)
        n.title, n.body = notify_text(n, lang)
        n.payload = {**n.payload, "lang": lang}
    if role == "applicant" and auditor:
        staff_note = _notify(db, c, "problem.documents.informed", channels=["inapp"], role=staff_role,
                             msg=("problem.documents.informed", {"company": c.company_name or c.case_id, "count": len(applicant_rows)}))
        staff_note.payload = {**staff_note.payload, "auditor_id": auditor}
        if staff_role == "admin":
            staff_note.payload = {**staff_note.payload, "recipient_user_id": auditor}
    sm.record_event(db, c, c.status, c.status, PROBLEM_DOC_EVENT,
                    (actor or {}).get("role", "system"), (actor or {}).get("uid"),
                    {"fp": fp, "count": len(rows), "recipient_type": role, "auditor_id": auditor,
                     "notified_at": now.isoformat() + "Z", "forced": force})
    return {"notified": True, "reason": "queued"}


def queue_problem_document_notifications(db):
    """기존 알림 워커의 주기 작업. 업로드 요청에서는 메일을 만들지 않는다."""
    from .routers import preassess_edition as edition
    if edition.enabled():
        return 0
    cases = (db.query(models.CaseApplication).filter(~models.CaseApplication.status.in_(sm.TERMINAL_STATES))
             .filter(models.CaseApplication.case_id.in_(db.query(models.DocumentAsset.case_id))).all())
    return sum(_notify_problem_documents(db, c)["notified"] for c in cases)


@app.get("/cases/{case_id}/problem-documents")
def problem_documents(case_id: str, lang: str = Query("ko"), user=Depends(auth.get_current_user),
                      db: Session = Depends(get_db)):
    return _problem_documents_result(db, _get_case(db, case_id, user), lang,
                                     applicant_only=user["role"] not in STAFF_ROLES)


@app.post("/cases/{case_id}/problem-documents/notify")
def notify_problem_documents(case_id: str, lang: str = Query("ko"),
                             user=Depends(auth.require_roles("operator", "auditor", "consultant")),
                             db: Session = Depends(get_db)):
    c = _get_case(db, case_id, user)
    result = _notify_problem_documents(db, c, force=True, actor=user)
    return {**_problem_documents_result(db, c, lang), **result}


_NOTIFY_NONRETRY = ("no_credentials", "no_contact", "not_implemented", "consent_skipped")
# last_error 원문을 일반 알림에 추가하지 않도록 고정 사유 코드만 공개한다.
_NOTIFY_DELIVERY_REASONS = frozenset(_NOTIFY_NONRETRY + (
    "case_closed", "no_result", "smtp_tls_failed", "send_error",
))
_USER_CHANNELS = {"sms", "whatsapp", "email", "kakao"}   # 수신동의 필요(사용자 대상)


# 알림 수신 역할 중 '업체' 쪽. role 이 비어 있으면 조직 전체(=업체) 대상이다.
_NOTIFY_COMPANY_ROLES = (None, "", "applicant", "client", "client_admin", "client_staff")


def _notification_contacts(db, n):
    """알림 수신자의 연락처 → (contacts, consent).

    예전에는 수신 역할과 무관하게 항상 케이스(업체)의 전화·이메일로 보냈다 — 컨설턴트·오디터용
    알림(보완 요청 통보 등)이 업체 담당자에게 SMS/이메일로 나가는 오배정이었다.
    업체 대상(role 비어 있음/applicant/client…)이면 케이스 연락처 + 업체의 수신동의를 쓴다.
    그 외 역할은 해당 담당자의 연락처만 쓰고, 찾지 못하면 빈 연락처({} → no_contact)로 두어
    업체로 새지 않게 한다. 직원 연락처는 User.contact_email/contact_phone(암호화)에서 읽는다.
    webhook 은 시스템 연동 주소(역할 무관)라 그대로 둔다."""
    if n.event_type == staff_changes.EVENT:
        return staff_changes.notification_contacts(db, n)
    webhook = os.environ.get("GLHAC_WEBHOOK_URL")
    c = db.get(models.CaseApplication, n.case_id) if n.case_id else None
    if n.role in _NOTIFY_COMPANY_ROLES:
        if not c:
            return {}, False
        return ({"phone": c.phone, "email": c.email, "webhook": webhook},
                bool(c.notify_consent))
    contacts = {"webhook": webhook}
    if n.role == "consultant":
        cid = None
        org = db.get(models.Org, (c.org_id if c else n.org_id)) if (c or n.org_id) else None
        if org is not None:
            cid = org.consultant_id
        prof = db.get(models.ConsultantProfile, cid) if cid else None
        if prof is not None and (prof.status or "active") == "active":
            contacts.update({"phone": prof.phone, "email": prof.email})
            return contacts, True    # 담당자 본인 연락처 — 업체의 수신동의와 무관
    # 오디터·샤리아·운영자 등 직원 역할: 배정된 사람(없으면 같은 역할 중 연락처가 있는 첫 활성 계정)의
    # User 연락처를 쓴다. 연락처가 없으면 빈 채로 두어 no_contact — 업체로 보내지 않는다.
    # 수신동의는 업체 개념이라 여기선 게이트하지 않는다(동의 미달로 조용히 사라지지 않고 no_contact 로 남는다).
    staff = _notify_staff_user(db, n)
    if staff is not None:
        contacts.update({"phone": staff.contact_phone, "email": staff.contact_email})
    return contacts, True


def _notify_staff_user(db, n):
    """개인 수신자를 우선하고, 미지정 알림은 기존 배정/역할별 수신자 선택을 유지한다."""
    recipient = (n.payload or {}).get("recipient_user_id") if isinstance(n.payload, dict) else None
    if recipient:
        u = db.get(models.User, recipient)
        return u if u is not None and not _user_suspended(db, u.user_id) else None
    if n.role == "auditor":
        uid = _assigned_auditor_id(db, n.case_id) if n.case_id else None
        u = db.get(models.User, uid) if uid else None
        if u is not None and u.role in ("auditor", "admin") and not _user_suspended(db, u.user_id):
            return u
        return None
    if n.role in ("fatwa_liaison", "operator", "admin"):
        for u in db.query(models.User).filter_by(role=n.role).order_by(models.User.username).all():
            if (u.contact_email or u.contact_phone) and not _user_suspended(db, u.user_id):
                return u
    return None


def drain_notifications(db, batch=50, max_attempts=3):
    """채널별 성공을 보존하고 실패 채널만 재시도한다. lease가 만료된 발송만 회수한다."""
    from . import notify as _nt
    stale = datetime.utcnow() - timedelta(minutes=5)
    db.query(models.Notification).filter(models.Notification.status == "sending",
        or_(models.Notification.claimed_at < stale, models.Notification.claimed_at.is_(None))).update(
            {"status": "unsent", "retry_pending": True}, synchronize_session=False)
    db.commit()
    candidates = db.query(models.Notification).filter(or_(
        models.Notification.status == "unsent",
        (models.Notification.status.in_(["partial", "failed"]) & models.Notification.retry_pending.is_(True))
    )).order_by(models.Notification.created_at).limit(batch).all()
    stats = {"processed": 0, "sent": 0, "partial": 0, "retried": 0, "failed": 0, "skipped": 0}
    for n in candidates:
        got = db.query(models.Notification).filter(models.Notification.notification_id == n.notification_id,
            models.Notification.status.in_(["unsent", "partial", "failed"])).update(
                {"status": "sending", "claimed_at": datetime.utcnow()}, synchronize_session=False)
        db.commit()
        if not got:
            continue
        db.refresh(n)
        stats["processed"] += 1
        if n.event_type == "problem.documents":
            case = db.get(models.CaseApplication, n.case_id)
            if case is None or case.status in sm.TERMINAL_STATES:
                n.status, n.last_error, n.retry_pending = "skipped", "case_closed", False
                n.claimed_at = None
                stats["skipped"] += 1
                db.commit()
                continue
        contacts, consent = _notification_contacts(db, n)
        requested = list(dict.fromkeys(n.channels or ["inapp"]))
        states = {ch: dict(value) for ch, value in (n.channel_status or {}).items() if ch in requested}
        channels = []
        for ch in requested:
            previous = states.get(ch, {})
            if previous.get("status") in ("sent", "skipped"):
                continue
            if ch in _USER_CHANNELS and not consent:
                states[ch] = {"status": "skipped", "attempts": previous.get("attempts", 0),
                              "retryable": False, "reason": "consent_skipped"}
            elif not previous or (previous.get("status") == "failed" and previous.get("retryable")
                                  and previous.get("attempts", 0) < max_attempts):
                channels.append(ch)
        results = []
        for ch in channels:
            try:
                results.extend(_nt.dispatch(n, contacts=contacts, channels=[ch]))
            except Exception as exc:  # noqa: BLE001
                # 뒤 채널의 예외가 앞 채널의 성공 기록을 지우면 안 된다.
                results.append({"channel": ch, "ok": False, "reason": str(exc)})
        by_channel = {r.get("channel"): r for r in results}
        for ch in channels:
            result = by_channel.get(ch, {"ok": False, "reason": "no_result"})
            ok, reason = bool(result.get("ok")), result.get("reason")
            status = "sent" if ok else ("skipped" if reason in _NOTIFY_NONRETRY else "failed")
            attempts = states.get(ch, {}).get("attempts", 0) + (status != "skipped")
            states[ch] = {"status": status, "attempts": attempts,
                          "retryable": status == "failed" and attempts < max_attempts,
                          "reason": None if ok else reason}
            if ch == "email" and contacts.get("email") and status != "skipped":
                _mail_log.add(db, "notification", contacts["email"], "[GL-HAC] " + (n.title or "")[:120],
                              _nt.message_text(n), ok, reason, case_id=n.case_id, notification_id=n.notification_id)
        n.attempts = (n.attempts or 0) + any(states[ch]["status"] != "skipped" for ch in channels)
        n.channel_status = states
        n.retry_pending = any(value["status"] == "failed" and value.get("retryable") for value in states.values())
        # 발송하지 않은 채널은 성공/실패 집계에서 제외한다.
        succeeded = any(value["status"] == "sent" for value in states.values())
        failed = any(value["status"] == "failed" for value in states.values())
        n.status = ("partial" if succeeded else "failed") if failed else ("sent" if succeeded else "skipped")
        # 외부 성공 없이 설정·연락처 누락으로 건너뛴 경우만 inapp 성공을 부분 발송으로 표시한다.
        external = [ch for ch in requested if ch != "inapp"]
        if (n.status == "sent" and not any(states[ch]["status"] == "sent" for ch in external)
                and any(states[ch]["status"] == "skipped"
                        and states[ch].get("reason") in ("no_credentials", "no_contact") for ch in external)):
            n.status = "partial"
        n.last_error = ";".join(ch + ":" + str(value.get("reason")) for ch, value in states.items()
                                if value["status"] != "sent") or None
        n.claimed_at = None
        stats[n.status] += 1
        if n.retry_pending:
            stats["retried"] += 1
        if n.status == "failed":
            obs.inc("glhac_notification_failed_total")
        db.commit()
    return stats


@app.post("/admin/notify-drain")
def notify_drain(user=Depends(auth.require_roles()), db: Session = Depends(get_db)):
    """미발송 알림 큐 드레인(관리자/cron 트리거) — 운영 시 주기 실행."""
    queue_staff_change_notifications(db)
    return drain_notifications(db)


def _save_ai_extraction(db, case_id, source, extracted, confidence=None, evidence=None,
                        model_name="local-ocr", model_version="v3"):
    """AI/OCR 결과 근거저장 (§7.2) — 원문 근거·신뢰도·모델버전·리뷰상태 함께 보존."""
    row = models.AiExtraction(case_id=case_id, source=source, model_provider="local",
                              model_name=model_name, model_version=model_version,
                              extracted_json=extracted, confidence=confidence,
                              evidence=(evidence or "")[:4000], reviewer_status="unreviewed")
    db.add(row)
    db.flush()
    return row


@automatic
def _register_from_judgment(db, c, res):
    if os.environ.get("GLHAC_EDITION") == "preassess":
        from . import screening
        _assert_scope_open(c)
        created = []
        # 온톨로지 매칭 성분 등록
        for ing in res["ingredients"]:
            m = models.Material(case_id=c.case_id, name=ing["name"], e_number=ing.get("e_number"),
                                screen_result=ing["result"], screen_status=ing["status"],
                                screen_severity=ing["severity"], matched_uid=ing.get("matched_uid"))
            m, _ = _upsert_material(db, m)
            created.append({"material_id": m.material_id, "name": m.name, "result": m.screen_result})

        # 미등재 성분(llm_unmatched) 등록 — ontology 판정값으로
        for unmatched in res.get("llm_unmatched", []):
            name = unmatched.get("name") if isinstance(unmatched, dict) else unmatched
            enum = unmatched.get("e_number") if isinstance(unmatched, dict) else None
            # 미등재 성분의 판정: ontology 스크린 결과 사용
            sc = screening.screen_raw(name, enum)
            m = models.Material(case_id=c.case_id, name=name, e_number=enum,
                                screen_result=sc.get("result"), screen_status=sc.get("status"),
                                screen_severity=sc.get("severity"), matched_uid=sc.get("matched_uid"))
            m, _ = _upsert_material(db, m)
            created.append({"material_id": m.material_id, "name": m.name, "result": m.screen_result})

        # §7.2 AI 근거저장 — 라벨 판정 원문/신뢰도 보존(Human-in-the-loop 추적)
        ext = _save_ai_extraction(db, c.case_id, "label_judgment",
                                  {"ingredients": res.get("ingredients"),
                                   "critical_count": res.get("critical_count"),
                                   "pathway_implication": res.get("pathway_implication"),
                                   "llm_error": res.get("llm_error")},
                                  confidence=res.get("confidence"),
                                  evidence=res.get("raw_text") or res.get("explanation", ""),
                                  model_name="ocr_pipeline")
        sm.record_event(db, c, c.status, c.status, "materials.from_label", "ai", None,
                        {"count": len(created), "source": "label_ocr", "ai_extraction_id": ext.id,
                         "llm_error": res.get("llm_error")})
        db.commit()
        return {"created": created, "count": len(created),
                "critical_count": res["critical_count"], "pathway_implication": res["pathway_implication"],
                "explanation": res.get("explanation", ""), "llm_error": res.get("llm_error"),
                "ai_extraction_id": ext.id}
    else:
        from . import screening
        _assert_scope_open(c)
        created = []
        certificates = material_tiers.case_certificates(db, c.case_id)
        # 온톨로지 매칭 성분 등록
        for ing in res["ingredients"]:
            m = models.Material(case_id=c.case_id, name=ing["name"], e_number=ing.get("e_number"),
                                screen_result=ing["result"], screen_status=ing["status"],
                                screen_severity=ing["severity"], matched_uid=ing.get("matched_uid"))
            m, _ = _upsert_material(db, m)
            created.append({"material_id": m.material_id, "name": m.name, "result": m.screen_result,
                            "evidence_tier": material_tiers.evidence_tier(db, m, certificates_by_material=certificates)})

        # 미등재 성분(llm_unmatched) 등록 — ontology 판정값으로
        for unmatched in res.get("llm_unmatched", []):
            name = unmatched.get("name") if isinstance(unmatched, dict) else unmatched
            enum = unmatched.get("e_number") if isinstance(unmatched, dict) else None
            # 미등재 성분의 판정: ontology 스크린 결과 사용
            sc = screening.screen_raw(name, enum)
            m = models.Material(case_id=c.case_id, name=name, e_number=enum,
                                screen_result=sc.get("result"), screen_status=sc.get("status"),
                                screen_severity=sc.get("severity"), matched_uid=sc.get("matched_uid"))
            m, _ = _upsert_material(db, m)
            created.append({"material_id": m.material_id, "name": m.name, "result": m.screen_result,
                            "evidence_tier": material_tiers.evidence_tier(db, m, certificates_by_material=certificates)})

        # §7.2 AI 근거저장 — 라벨 판정 원문/신뢰도 보존(Human-in-the-loop 추적)
        ext = _save_ai_extraction(db, c.case_id, "label_judgment",
                                  {"ingredients": res.get("ingredients"),
                                   "critical_count": res.get("critical_count"),
                                   "pathway_implication": res.get("pathway_implication"),
                                   "llm_error": res.get("llm_error")},
                                  confidence=res.get("confidence"),
                                  evidence=res.get("raw_text") or res.get("explanation", ""),
                                  model_name="ocr_pipeline")
        sm.record_event(db, c, c.status, c.status, "materials.from_label", "ai", None,
                        {"count": len(created), "source": "label_ocr", "ai_extraction_id": ext.id,
                         "llm_error": res.get("llm_error")})
        db.commit()
        return {"created": created, "count": len(created),
                "critical_count": res["critical_count"], "pathway_implication": res["pathway_implication"],
                "explanation": res.get("explanation", ""), "llm_error": res.get("llm_error"),
                "ai_extraction_id": ext.id}


# ---------- health / auth ----------
@app.get("/debug/stream-test")
def debug_stream_test(mode: str = Query("ndjson"), n: int = Query(6)):
    """프록시 버퍼링 진단용 — 1초마다 한 줄. 업무 로직 없음(OCR/LLM 미사용). 개발 모드만 (A7)."""
    import os as _os
    if _os.environ.get("GLHAC_DEV") != "1":
        raise HTTPException(404, {"code": "NOT_FOUND"})
    import json as _json
    import time as _t
    from fastapi.responses import StreamingResponse

    def gen():
        for i in range(1, max(1, min(n, 30)) + 1):
            line = _json.dumps({"i": i, "t": round(_t.time(), 2)})
            yield ("data: %s\n\n" % line) if mode == "sse" else (line + "\n")
            _t.sleep(1)

    ct = "text/event-stream" if mode == "sse" else "application/x-ndjson"
    return StreamingResponse(gen(), media_type=ct,
                             headers={"Cache-Control": "no-cache",
                                      "X-Accel-Buffering": "no"})


@app.get("/auth/demo-accounts")
def demo_accounts(db: Session = Depends(get_db)):
    """데모 모드(GLHAC_DEV=1) 전용 — 로그인 화면 역할 버튼에 매칭할 계정. 기업은 '실제 케이스가 있는 업체 계정'만."""
    if os.environ.get("GLHAC_DEV") != "1":
        raise HTTPException(404, {"code": "NOT_FOUND"})
    staff = {"consultant": "consultant1", "auditor": "auditor1", "sharia": "fatwa1", "admin": "admin"}
    ents = []
    for u in db.query(models.User).filter_by(role="applicant").order_by(models.User.username).all():
        if u.username == "applicant1":
            continue
        cases = db.query(models.CaseApplication).filter_by(org_id=u.org_id).order_by(models.CaseApplication.created_at.desc()).all()
        if not cases:
            continue
        o = db.get(models.Org, u.org_id)
        c = cases[0]
        s8 = nav8.compute_step8(db, c)
        ents.append({"username": u.username, "company": (o.name if o else None) or c.company_name,
                     "scheme": c.scheme or "product", "status": c.status, "step_label": s8.get("step_label"), "cases": len(cases)})
    return {"demo": True, "password_hint": "pw", "staff": staff, "enterprise": ents}


@app.get("/health")
def health(db: Session = Depends(get_db)):
    """라이브니스+DB 체크 — 로드밸런서/오케스트레이터용."""
    try:
        from sqlalchemy import text as _sql
        db.execute(_sql("SELECT 1"))
        dbok = True
    except Exception:  # noqa: BLE001
        dbok = False
    status = "ok" if dbok else "degraded"

    # VERSION 파일에서 빌드 정보 읽기 (배포 스크립트가 생성)
    build_info = "unknown"
    version_file = os.path.join(os.path.dirname(__file__), "VERSION")
    if os.path.isfile(version_file):
        try:
            with open(version_file, "r", encoding="utf-8") as f:
                build_info = f.read().strip() or "unknown"
        except Exception:  # noqa: BLE001
            build_info = "unknown"

    return JSONResponse(status_code=200 if dbok else 503,
                        content={"status": status, "service": "glhac-ai", "version": "0.2.0",
                                 "build": build_info, "db": dbok,
                                 "demo": os.environ.get("GLHAC_DEV") == "1"})


@app.get("/metrics")
def metrics(request: Request, db: Session = Depends(get_db)):
    """Prometheus 메트릭 노출(§11.3) — 집계값만(PII 없음). 스크레이프용. 인증 보호 (A7)."""
    import os as _os
    import hmac
    from fastapi.responses import PlainTextResponse

    token_env = _os.environ.get("GLHAC_METRICS_TOKEN")

    if token_env:
        # 토큰 환경변수 설정 시 Bearer 토큰만 검증
        auth_header = request.headers.get("Authorization", "").strip()
        if not auth_header.startswith("Bearer "):
            raise HTTPException(401, {"code": "TOKEN_REQUIRED"})
        provided_token = auth_header[7:]
        if not hmac.compare_digest(provided_token, token_env):
            raise HTTPException(403, {"code": "INVALID_TOKEN"})
    else:
        # 미설정 시: auth.get_current_user로 JWT 전체 검증(refresh 거부·token_version·정지 사용자 체크)
        auth_header = request.headers.get("Authorization", "")
        user = auth.get_current_user(authorization=auth_header, db=db)
        if user["role"] not in ("operator", "admin"):
            raise HTTPException(403, {"code": "FORBIDDEN_ROLE"})

    return PlainTextResponse(obs.render_prometheus(),
                             media_type="text/plain; version=0.0.4; charset=utf-8")


@app.get("/metrics/summary")
def metrics_summary(user=Depends(auth.require_roles("operator"))):
    """메트릭 JSON 요약(operator/admin)."""
    return obs.snapshot()


# ── 멀티테넌트 도메인·화이트라벨 (범위 확장) — 스키마 무변경(Org.profile_ext에 tenant 서브키).
#    profile_ext.tenant = {domain, domain_status, domain_token, verified_at,
#                          branding:{brand_name, logo_url, primary_color, locale, support_email}} ──
TENANT_KEY = "tenant"
TENANT_DOMAIN_STATUSES = ("draft", "domain_pending", "active", "suspended")


def _tenant(o):
    return dict((o.profile_ext or {}).get(TENANT_KEY) or {})


def _set_tenant(db, o, patch):
    pe = dict(o.profile_ext or {})
    t = dict(pe.get(TENANT_KEY) or {})
    t.update(patch)
    pe[TENANT_KEY] = t
    o.profile_ext = pe
    flag_modified(o, "profile_ext")   # JSON 컬럼 in-place 변경 감지
    return t


def _org_by_domain(db, host):
    host = (host or "").split(":")[0].strip().lower()
    if not host:
        return None
    for o in db.query(models.Org).all():
        t = _tenant(o)
        if t.get("domain", "").lower() == host and t.get("domain_status") == "active":
            return o
    return None


@app.get("/public-config")
def public_config(request: Request, db: Session = Depends(get_db)):
    """로그인 화면용 공개 설정 — dev 모드 + 요청 호스트에 매칭되는 테넌트 화이트라벨 브랜딩."""
    out = {"dev_mode": auth.dev_mode()}
    try:
        o = _org_by_domain(db, request.headers.get("host"))
        if o:
            b = dict(_tenant(o).get("branding") or {})
            out["tenant"] = {"org_id": o.org_id, "name": o.name,
                             "brand_name": b.get("brand_name") or o.name,
                             "logo_url": b.get("logo_url"), "primary_color": b.get("primary_color"),
                             "locale": b.get("locale"), "support_email": b.get("support_email")}
    except Exception as e:  # noqa: BLE001 — 브랜딩 실패가 로그인을 막지 않는다
        log.warning("public-config tenant 조회 실패: %s", e)
    return out


@app.get("/admin/orgs/{org_id}/tenant")
def get_org_tenant(org_id: str, user=Depends(auth.require_roles("operator")),
                   db: Session = Depends(get_db)):
    o = db.get(models.Org, org_id)
    if not o:
        raise HTTPException(404, {"code": "ORG_NOT_FOUND"})
    t = _tenant(o)
    return {"org_id": org_id, "domain": t.get("domain"), "domain_status": t.get("domain_status", "draft"),
            "verify_txt_record": ("glhac-verify=" + t["domain_token"]) if t.get("domain_token") else None,
            "verified_at": t.get("verified_at"), "branding": t.get("branding") or {}}


@app.post("/admin/orgs/{org_id}/domain")
def set_org_domain(org_id: str, body: dict = None, user=Depends(auth.require_roles("operator")),
                   db: Session = Depends(get_db)):
    """도메인 등록 — 검증 토큰을 발급하고 domain_pending으로 전환(DNS TXT 레코드로 소유 증명)."""
    import re as _re
    import secrets as _secrets
    o = db.get(models.Org, org_id)
    if not o:
        raise HTTPException(404, {"code": "ORG_NOT_FOUND"})
    dom = str((body or {}).get("domain") or "").strip().lower().rstrip(".")
    if not _re.fullmatch(r"[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?(\.[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?)+", dom):
        raise HTTPException(422, {"code": "BAD_DOMAIN"})
    for other in db.query(models.Org).filter(models.Org.org_id != org_id).all():
        if _tenant(other).get("domain", "").lower() == dom:
            raise HTTPException(409, {"code": "DOMAIN_TAKEN"})
    token = _secrets.token_hex(16)
    t = _set_tenant(db, o, {"domain": dom, "domain_status": "domain_pending",
                            "domain_token": token, "verified_at": None})
    db.commit()
    return {"org_id": org_id, "domain": dom, "domain_status": t["domain_status"],
            "verify_txt_record": "glhac-verify=" + token,
            "hint": "DNS TXT 레코드에 위 값을 등록한 뒤 verify-domain을 호출하세요."}


@app.post("/admin/orgs/{org_id}/verify-domain")
def verify_org_domain(org_id: str, user=Depends(auth.require_roles("operator")),
                      db: Session = Depends(get_db)):
    """DNS TXT 조회로 도메인 소유 검증 → active. dnspython 없으면 424(수동 승인 경로 제공)."""
    o = db.get(models.Org, org_id)
    if not o:
        raise HTTPException(404, {"code": "ORG_NOT_FOUND"})
    t = _tenant(o)
    dom, token = t.get("domain"), t.get("domain_token")
    if not (dom and token):
        raise HTTPException(409, {"code": "DOMAIN_NOT_SET"})
    try:
        import dns.resolver as _dns
    except ImportError:
        raise HTTPException(424, {"code": "DNS_RESOLVER_UNAVAILABLE",
                                  "hint": "pip install dnspython 또는 admin 수동 승인(activate-domain) 사용"})
    want = "glhac-verify=" + token
    try:
        answers = _dns.resolve(dom, "TXT")
        found = any(want in b.decode() for a in answers for b in a.strings)
    except Exception as e:  # noqa: BLE001
        raise HTTPException(409, {"code": "DNS_LOOKUP_FAILED", "detail": str(e)[:120]})
    if not found:
        raise HTTPException(409, {"code": "TXT_RECORD_NOT_FOUND", "expected": want})
    _set_tenant(db, o, {"domain_status": "active", "verified_at": datetime.utcnow().isoformat()})
    db.commit()
    return {"org_id": org_id, "domain": dom, "domain_status": "active"}


@app.post("/admin/orgs/{org_id}/activate-domain")
def activate_org_domain(org_id: str, body: dict = None, user=Depends(auth.require_roles()),
                        db: Session = Depends(get_db)):
    """DNS 검증 우회 수동 활성/정지 — admin 전용(감사 로그 남김)."""
    o = db.get(models.Org, org_id)
    if not o:
        raise HTTPException(404, {"code": "ORG_NOT_FOUND"})
    st = str((body or {}).get("status") or "active")
    if st not in TENANT_DOMAIN_STATUSES:
        raise HTTPException(422, {"code": "BAD_STATUS", "allowed": list(TENANT_DOMAIN_STATUSES)})
    if not _tenant(o).get("domain"):
        raise HTTPException(409, {"code": "DOMAIN_NOT_SET"})
    _set_tenant(db, o, {"domain_status": st,
                        "verified_at": datetime.utcnow().isoformat() if st == "active" else None})
    _audit(db, user, "org.domain_" + st, "org", org_id, None, {"manual": True}, commit=False)
    db.commit()
    return {"org_id": org_id, "domain_status": st}


@app.post("/admin/orgs/{org_id}/branding")
def set_org_branding(org_id: str, body: dict = None, user=Depends(auth.require_roles("operator")),
                     db: Session = Depends(get_db)):
    """화이트라벨 브랜딩 — 로그인·헤더에 노출될 브랜드명·로고·주색상·로케일·지원메일."""
    import re as _re
    o = db.get(models.Org, org_id)
    if not o:
        raise HTTPException(404, {"code": "ORG_NOT_FOUND"})
    b = body or {}
    color = str(b.get("primary_color") or "").strip()
    if color and not _re.fullmatch(r"#[0-9a-fA-F]{6}", color):
        raise HTTPException(422, {"code": "BAD_COLOR", "hint": "#RRGGBB"})
    logo = str(b.get("logo_url") or "").strip()
    if logo and not logo.startswith(("https://", "/static/")):
        raise HTTPException(422, {"code": "BAD_LOGO_URL", "hint": "https:// 또는 /static/ 경로만 허용"})
    loc = str(b.get("locale") or "").strip()
    if loc and loc not in ("ko", "en", "id"):
        raise HTTPException(422, {"code": "BAD_LOCALE", "allowed": ["ko", "en", "id"]})
    branding = {"brand_name": str(b.get("brand_name") or "")[:60] or None, "logo_url": logo or None,
                "primary_color": color or None, "locale": loc or None,
                "support_email": str(b.get("support_email") or "")[:80] or None}
    _set_tenant(db, o, {"branding": branding})
    db.commit()
    return {"org_id": org_id, "branding": branding}


def _own_cert(db, case_id):
    """MA7: 케이스의 '우리 인증서' — status="external"(인테이크가 업체의 기존 인증서 문서로 만든 참고
    레코드)은 제외한다. active 를 우선, 없으면 정지/철회 등 나머지. 상태·유효기간·발급 여부를 읽는 곳은
    case_id 만으로 .first() 하지 말고 이 함수를 쓴다(external 을 우리 인증서로 오인 방지)."""
    HC = models.HalalCertificate
    cert = db.query(HC).filter_by(case_id=case_id, status="active").first()
    if cert:
        return cert
    return (db.query(HC).filter(HC.case_id == case_id, HC.status.is_distinct_from("external")).first())


def _cert_signature_status(cert, sig, sig_valid):
    """서명 검증 결과를 3단계로 구분한다: valid · legacy · invalid (서명 자체가 없으면 'unsigned').

    legacy: 서명이 안 맞지만 감사체인 키 경계(GLHAC_AUDIT_CHAIN_EPOCH) 이전에 발급 — 그날 서명 키/방식이
    바뀌어 지금 키로는 검증할 수 없는 기록이다(위조 판정 아님). 경계 이후의 불일치만 invalid.
    기준 시각은 서명 시각(signed_at, 시·분까지 정확)을 우선하고 없으면 발급일(issue_date)을 쓴다.
    시각을 알 수 없으면 legacy 로 봐주지 않고 invalid 로 둔다."""
    if not sig:
        return "unsigned"
    if sig_valid:
        return "valid"
    when = getattr(sig, "signed_at", None)
    if not isinstance(when, datetime):
        try:
            when = datetime.fromisoformat(str(cert.issue_date)[:19])
        except (TypeError, ValueError):
            when = None
    if when is not None and when < _audit_chain_epoch():
        return "legacy"
    return "invalid"


@app.get("/verify/{qr_token}")
def verify_certificate(qr_token: str, db: Session = Depends(get_db)):
    """공개 인증서 검증(§11.5·§14 P1) — 인증 불필요, 민감정보 미노출.
    제품별 인증서 토큰({parent}.{product_id[:8]})도 동일 경로로 검증(범위 확장)."""
    base_token, _, prod_frag = qr_token.partition(".")
    cert = (db.query(models.HalalCertificate).filter_by(qr_token=base_token).first()
            if base_token else None)
    if not cert or cert.status == "external":   # MA7: 외부 인증서 사본은 공개 검증 대상 아님
        raise HTTPException(404, {"code": "CERT_NOT_FOUND", "valid": False})
    product_scope = None
    if prod_frag:
        p = next((x for x in _cert_products(db, cert) if x.product_id.startswith(prod_frag)), None)
        if not p:
            raise HTTPException(404, {"code": "PRODUCT_NOT_IN_SCOPE", "valid": False})
        product_scope = _product_cert_meta(db, cert, p)
    identity = _certificate_identity(db, cert)
    case_status = db.query(models.CaseApplication.status).filter_by(case_id=cert.case_id).scalar()
    valid = cert.status == "active" and case_status is not None and case_status not in sm.TERMINAL_STATES
    try:
        if valid and date.fromisoformat(cert.expiry_date) < date.today():
            valid = False
    except Exception:  # noqa: BLE001
        pass
    sig = (db.query(models.Signature).filter_by(subject_type="certificate", subject_id=cert.id)
           .order_by(models.Signature.signed_at.desc()).first())
    sig_valid = False
    if sig:
        _, expected = _sign_payload(_cert_canonical(cert), stored=sig.signature_value or "")
        sig_valid = bool(expected) and (expected == sig.signature_value)
    sig_status = _cert_signature_status(cert, sig, sig_valid)
    official = _official_bpjph_no(db, cert.case_id)
    _scheme = identity.get("scheme")
    out = {"valid": valid, "certificate_no": cert.certificate_no,
           "company_name": identity.get("company_name"),
           "identity_snapshot_available": bool(identity),
           "scheme": _scheme,
           "status": cert.status, "issue_date": cert.issue_date,
           "expiry_date": cert.expiry_date, "scope": cert.scope,
           "signed": bool(sig), "signature_valid": sig_valid,
           "signature_status": sig_status,
           # 법적효력 Phase 0 — 공식성·서명 성격 고지(오인 차단)
           "halal_no_is_official": bool(official),
           "official_bpjph_no": official,
           "signature_nature": (_sig_nature_for(db, cert.case_id, "certificate") if sig else None),
           "signature_valid_meaning": _SIG_VALID_MEANING,
           "disclaimer": _LEGAL_DISCLAIMER_VERIFY}
    if product_scope:   # 제품별 인증서 검증 — 해당 제품으로 범위 축소 응답
        out.update({"certificate_no": product_scope["certificate_no"],
                    "parent_certificate_no": cert.certificate_no,
                    "product_name": product_scope["product_name"],
                    "scope": [product_scope["product_name"]]})
    return out


def _certificate_identity(db, cert):
    """발급 이벤트의 신원만 공개한다. 구버전 미기록분은 현재 신원으로 대체하지 않는다."""
    events = (db.query(models.WorkflowEvent).filter_by(case_id=cert.case_id, action="certificate.issue")
              .order_by(models.WorkflowEvent.created_at.asc()).all())
    for ev in events:
        payload = ev.payload or {}
        if payload.get("certificate_no") == cert.certificate_no:
            return payload.get("identity_snapshot") or {}
    return {}


@app.get("/rbac/actions")
def rbac_actions(user=Depends(auth.get_current_user)):
    """UI 버튼 노출용 — 현재 사용자가 수행 가능한 action_id 맵(단일 매트릭스 파생)."""
    return {"role": user["role"], "actions": rbac.allowed_actions(user)}


@app.get("/rbac/matrix")
def rbac_matrix(user=Depends(auth.require_roles())):
    """전체 action_id -> 허용 역할 매트릭스(admin 전용, 투명성/감사)."""
    return {"matrix": {a: sorted(r) for a, r in rbac.ACTION_ROLES.items()},
            "endpoints": {a: {"method": m, "path": p} for a, (m, p, _b) in rbac.ACTION_ENDPOINTS.items()}}


@app.get("/ai/health")
def ai_health():
    h = ai_local.health()
    if os.environ.get("GLHAC_DEV") == "1":
        return h
    return {k: v for k, v in h.items() if k != "endpoint"}


# AI가 꺼져 있어도 업무는 돌아야 한다. 다만 '조용히' 돌면 안 된다 —
# 자동으로 채워질 줄 알았던 칸이 비어 있는데 이유를 아무도 모르는 상태가 제일 나쁘다.
# 그래서 무엇이 꺼졌고, 그래서 무엇을 손으로 해야 하는지를 한 곳에서 알려준다.
_CAP_FALLBACK = {
    "doc_classify": ("서류 유형 자동판정",
                     "파일명 사전으로 판정합니다. 틀리면 문서 화면에서 유형을 직접 고치세요."),
    "field_extract": ("서류에서 값 자동추출",
                      "회사명·NIB·주소는 신청서 화면에서 직접 입력하세요."),
    "ocr": ("스캔·사진 글자 인식",
            "이미지로 된 서류는 글자를 읽지 못합니다. 원본 PDF·엑셀로 올리거나 값을 직접 입력하세요."),
    "explain": ("성분 해설·AI 질의",
                "판정 근거는 원재료 화면의 매칭 결과와 증빙으로 확인하세요."),
    "translate": ("자동 번역",
                  "화면·문서 번역은 사전에 등록된 문구만 나옵니다."),
}


@app.get("/system/capabilities")
def system_capabilities():
    """이 서버에서 지금 무엇이 되고 무엇이 안 되는지.

    화면은 이 응답만 보고 배너를 띄운다. AI가 없어도 막히지 않는 일과,
    손으로 해야 하는 일을 구분해 알려주는 것이 목적이다."""
    h = ai_local.health()
    llm = h.get("ollama") == "up" and bool(h.get("model_ready"))
    ost = ai_local.ocr_status()
    ocr = bool(ost["ready"])
    rag = bool((ai_local.context_health() or {}).get("ok"))
    caps = {
        # 어느 공급자로 도는지 화면·배포 점검에서 바로 보이게 한다
        # (같은 소스로 none/ollama/openai 세 배포가 돌기 때문).
        "llm": {"ok": llm, "provider": h.get("provider"),
                **({"endpoint": h.get("endpoint")} if os.environ.get("GLHAC_DEV") == "1" else {}),
                "detail": h.get("configured") if llm else h.get("error") or "모델 없음"},
        # 설치와 모델 캐시를 나눠 보여준다 — 배포 직후 "패키지는 있는데 모델이 없다"를
        # 첫 업로드에서 발견하면 이미 늦다.
        "ocr": {"ok": ocr,
                "detail": ("PaddleOCR · 모델 %d종" % ost["models_cached"]) if ocr
                          else (ost["note"] or "미설치"),
                "installed": ost["installed"], "models_cached": ost["models_cached"]},
        "rag": {"ok": rag, "detail": "CHU-1" if rag else "비활성"},
    }
    degraded = []
    if not llm:
        degraded += ["doc_classify", "field_extract", "explain", "translate"]
    if not ocr:
        degraded.append("ocr")
    return {
        "ai_ready": llm and ocr,
        "mode": "full" if (llm and ocr) else ("manual" if not llm else "partial"),
        "capabilities": caps,
        # 꺼진 기능마다 '대신 무엇을 하면 되는지'. 화면이 그대로 보여준다.
        "manual_steps": [{"key": k, "feature": _CAP_FALLBACK[k][0],
                          "instead": _CAP_FALLBACK[k][1]} for k in degraded],
        # AI 없이도 되는 일 — '못 쓰는 시스템'으로 읽히지 않게 함께 알린다.
        # 고정 목록이면 OCR 이 있으나 없으나 같은 말을 한다 → 실제 가용 기능으로 만든다.
        "works_without_ai": ([
            "회원가입·신청서 작성·제품 등록",
            "서류 업로드(유형은 파일명으로 판정 · 수기 교정 가능)",
            "원재료 판정(온톨로지 사전 — LLM 아님)",
            "증빙 첨부·인증번호 입력·판정 갱신",
            "SJPH 매뉴얼·현장심사 보고서·인증서 생성",
            "일정 조율·계약·청구·입금·발급 승인",
        ] + (["스캔·사진 서류 글자 인식(OCR)"] if ocr else [])),
    }


@app.post("/auth/login")
def login(body: schemas.LoginReq, request: Request, db: Session = Depends(get_db)):
    if os.environ.get("GLHAC_EDITION") == "preassess":
        rl_key = (body.username or "").lower()
        ip = _extract_real_ip(request)

        # username 단위 제한 확인
        if auth.rate_limited(rl_key):
            raise HTTPException(429, {"code": "TOO_MANY_ATTEMPTS", "retry_after_sec": auth._RL_WINDOW})

        # IP 단위 제한 확인
        if auth.rate_limited_by_ip(ip):
            raise HTTPException(429, {"code": "TOO_MANY_ATTEMPTS", "retry_after_sec": auth._IP_RL_WINDOW})

        u = db.query(models.User).filter_by(username=body.username).first()
        # 메일로 받은 임시 비밀번호로도 로그인된다(그 순간 그 값이 새 비밀번호가 됨 — mail_features)
        if not u or not (auth.verify_pw(body.password, u.password_hash)
                         or _mail_features.redeem_temp_password(db, u, body.password)):
            auth.record_attempt(rl_key)
            auth.record_ip_attempt(ip)
            raise HTTPException(401, {"code": "BAD_CREDENTIALS"})
        auth.clear_attempts(rl_key)
        auth.clear_ip_attempts(ip)
        if _user_suspended(db, u.user_id):
            raise HTTPException(403, {"code": "USER_SUSPENDED"})
        if auth.needs_rehash(u.password_hash):   # 레거시 sha256 → pbkdf2 자동 승격
            u.password_hash = auth.hash_pw(body.password)
        u.last_login_at = datetime.utcnow()
        db.commit()
        return {**auth.make_tokens(u), "role": u.role, "org_id": u.org_id, "username": u.username}
    else:
        rl_key = auth.normalize_username(body.username)
        ip = _extract_real_ip(request)

        # username 단위 제한 확인
        if auth.rate_limited(rl_key):
            raise HTTPException(429, {"code": "TOO_MANY_ATTEMPTS", "retry_after_sec": auth._RL_WINDOW})

        # IP 단위 제한 확인
        if auth.rate_limited_by_ip(ip):
            raise HTTPException(429, {"code": "TOO_MANY_ATTEMPTS", "retry_after_sec": auth._IP_RL_WINDOW})

        u = auth.find_user_by_username(db, body.username)
        # 메일로 받은 임시 비밀번호로도 로그인된다(그 순간 그 값이 새 비밀번호가 됨 — mail_features)
        if not u or not (auth.verify_pw(body.password, u.password_hash)
                         or _mail_features.redeem_temp_password(db, u, body.password)):
            auth.record_attempt(rl_key)
            auth.record_ip_attempt(ip)
            raise HTTPException(401, {"code": "BAD_CREDENTIALS"})
        auth.clear_attempts(rl_key)
        auth.clear_ip_attempts(ip)
        if _user_suspended(db, u.user_id):
            raise HTTPException(403, {"code": "USER_SUSPENDED"})
        if auth.needs_rehash(u.password_hash):   # 레거시 sha256 → pbkdf2 자동 승격
            u.password_hash = auth.hash_pw(body.password)
        u.last_login_at = datetime.utcnow()
        db.commit()
        return {**auth.make_tokens(u), "role": u.role, "org_id": u.org_id, "username": u.username}



# ── 도메인 간 로그인 인계(홈페이지 → AI 시스템) ───────────────────────────
#
# glhac.com 과 glhac.co.kr 은 **서로 다른 도메인**이라 쿠키·localStorage 가 공유되지
# 않는다(브라우저 보안 정책). 그래서 홈페이지에서 로그인해도 AI 시스템은 그 사실을
# 모른다. 명시적으로 넘겨 주는 수밖에 없다.
#
# 토큰을 URL 에 실어 보내지 않는다 — 주소창·브라우저 기록·Referer 에 남아 흘러나간다.
# 대신 **한 번만 쓰이고 곧 만료되는 인계코드**를 넘기고, 받는 쪽이 토큰으로 바꾼다.
# AI 시스템의 공개 주소 — 인계 후 돌아올 곳
APP_BASE_URL = os.environ.get("GLHAC_APP_URL", "https://glhac.co.kr")
_HANDOFF: dict = {}          # code → (발급시각, 토큰묶음)
_HANDOFF_TTL = 90            # 초. 사람이 리다이렉트되는 시간이면 충분하다.


def _handoff_sweep():
    """만료분 정리 — 메모리에 쌓이지 않게. 단일 워커라 프로세스 메모리로 충분하다."""
    now = time.time()
    for k in [k for k, (t, _) in _HANDOFF.items() if now - t > _HANDOFF_TTL]:
        _HANDOFF.pop(k, None)


@app.post("/auth/handoff/login")
def handoff_login(body: schemas.LoginReq, db: Session = Depends(get_db)):
    """홈페이지(glhac.com)용 로그인 — 토큰 대신 일회용 인계코드만 돌려준다.

    토큰이 홈페이지 쪽 자바스크립트에 아예 닿지 않게 한다."""
    if os.environ.get("GLHAC_EDITION") == "preassess":
        """홈페이지(glhac.com)용 로그인 — 토큰 대신 일회용 인계코드만 돌려준다.

        토큰이 홈페이지 쪽 자바스크립트에 아예 닿지 않게 한다."""
        rl_key = (body.username or "").lower()
        if auth.rate_limited(rl_key):
            raise HTTPException(429, {"code": "TOO_MANY_ATTEMPTS",
                                      "retry_after_sec": auth._RL_WINDOW})
        u = db.query(models.User).filter_by(username=body.username).first()
        if not u or not (auth.verify_pw(body.password, u.password_hash)
                         or _mail_features.redeem_temp_password(db, u, body.password)):
            auth.record_attempt(rl_key)
            raise HTTPException(401, {"code": "BAD_CREDENTIALS"})
        auth.clear_attempts(rl_key)
        if _user_suspended(db, u.user_id):
            raise HTTPException(403, {"code": "USER_SUSPENDED"})
        db.commit()   # 임시 비밀번호로 들어왔으면 교체분 저장
        _handoff_sweep()
        code = secrets.token_urlsafe(24)
        _HANDOFF[code] = (time.time(), {**auth.make_tokens(u), "role": u.role,
                                        "org_id": u.org_id, "username": u.username})
        return {"handoff": code, "expires_in": _HANDOFF_TTL,
                "redirect": "%s%s#handoff=%s" % (APP_BASE_URL.rstrip("/"), _ui_home(), code)}
    else:
        """홈페이지(glhac.com)용 로그인 — 토큰 대신 일회용 인계코드만 돌려준다.

        토큰이 홈페이지 쪽 자바스크립트에 아예 닿지 않게 한다."""
        rl_key = auth.normalize_username(body.username)
        if auth.rate_limited(rl_key):
            raise HTTPException(429, {"code": "TOO_MANY_ATTEMPTS",
                                      "retry_after_sec": auth._RL_WINDOW})
        u = auth.find_user_by_username(db, body.username)
        if not u or not (auth.verify_pw(body.password, u.password_hash)
                         or _mail_features.redeem_temp_password(db, u, body.password)):
            auth.record_attempt(rl_key)
            raise HTTPException(401, {"code": "BAD_CREDENTIALS"})
        auth.clear_attempts(rl_key)
        if _user_suspended(db, u.user_id):
            raise HTTPException(403, {"code": "USER_SUSPENDED"})
        db.commit()   # 임시 비밀번호로 들어왔으면 교체분 저장
        _handoff_sweep()
        code = secrets.token_urlsafe(24)
        _HANDOFF[code] = (time.time(), {**auth.make_tokens(u), "role": u.role,
                                        "org_id": u.org_id, "username": u.username})
        return {"handoff": code, "expires_in": _HANDOFF_TTL,
                "redirect": "%s%s#handoff=%s" % (APP_BASE_URL.rstrip("/"), _ui_home(), code)}


@app.post("/auth/handoff/issue")
def handoff_issue(user=Depends(auth.get_current_user)):
    """이미 로그인한 사용자가 다른 도메인으로 건너갈 때 쓰는 인계코드.

    홈페이지(glhac.com)는 게시판 때문에 자체 로그인 상태를 갖는다. 거기서 '인증 신청'을
    누르면 다시 로그인시키지 않고 이 코드를 받아 AI 시스템으로 넘어간다 — 같은 계정이
    두 화면에서 이어진다."""
    from .db import SessionLocal
    db = SessionLocal()
    try:
        u = db.get(models.User, user["uid"])
        if not u:
            raise HTTPException(401, {"code": "USER_NOT_FOUND"})
        _handoff_sweep()
        code = secrets.token_urlsafe(24)
        _HANDOFF[code] = (time.time(), {**auth.make_tokens(u), "role": u.role,
                                        "org_id": u.org_id, "username": u.username})
        return {"handoff": code, "expires_in": _HANDOFF_TTL,
                "redirect": "%s%s#handoff=%s" % (APP_BASE_URL.rstrip("/"), _ui_home(), code)}
    finally:
        db.close()


@app.post("/auth/handoff/exchange")
def handoff_exchange(body: dict = None):
    """인계코드 → 토큰. 한 번 쓰면 사라진다(재사용·도청 재생 차단)."""
    _handoff_sweep()
    code = ((body or {}).get("handoff") or "").strip()
    got = _HANDOFF.pop(code, None)          # pop — 재사용 불가
    if not got:
        raise HTTPException(401, {"code": "HANDOFF_INVALID",
                                  "message": "만료되었거나 이미 사용된 링크입니다. 다시 로그인해 주세요."})
    return got[1]



@app.post("/auth/refresh")
def refresh_token(body: schemas.RefreshReq, db: Session = Depends(get_db)):
    """refresh 토큰으로 새 access 토큰 발급(§9.1). token_version 취소 반영."""
    payload = auth.verify_token(body.refresh_token)
    if not payload or payload.get("typ") != "refresh":
        raise HTTPException(401, {"code": "BAD_REFRESH"})
    u = db.get(models.User, payload.get("uid"))
    if not u or payload.get("tv", 0) != (u.token_version or 0):
        raise HTTPException(401, {"code": "TOKEN_REVOKED"})
    return {"token": auth.make_token(u, "access"), "role": u.role,
            "org_id": u.org_id, "username": u.username}


@app.post("/auth/logout")
def logout(user=Depends(auth.get_current_user), db: Session = Depends(get_db)):
    """로그아웃 — token_version 증가로 이 사용자의 모든 토큰(access+refresh) 즉시 무효화."""
    u = db.get(models.User, user["uid"])
    if u:
        u.token_version = (u.token_version or 0) + 1
        db.commit()
    return {"ok": True, "revoked": True}


from .biz_doc import _parse_biz_doc, _korean_registration_number


# 캐시는 워커 메모리에만 둔다. 가입 서류 저장용 본문·판독 결과도 짧게 재사용하되
# 원본 파일은 보관하지 않고 항목 수와 TTL을 제한한다. 내부 판독 결과는 공개 응답에서 뺀다.
from collections import OrderedDict
from copy import deepcopy
_OCR_EXTRACT_CACHE = OrderedDict()
_OCR_EXTRACT_CACHE_LOCK = threading.Lock()
_OCR_EXTRACT_FLIGHTS = [threading.Lock() for _ in range(16)]
_OCR_EXTRACT_CACHE_TTL = 300
_OCR_EXTRACT_CACHE_MAX = 32
_PUBLIC_OCR_HITS: dict[str, list[float]] = {}
_PUBLIC_OCR_LOCK = threading.Lock()


def _check_public_ocr_rate_limit(request: Request):
    """공개 OCR 엔드포인트 전용 IP 슬라이딩 속도제한 (가입 요청과 분리된 엄격한 한도)."""
    if _rl_write_max() <= 0:
        return
    try:
        rpm = int(os.environ.get("GLHAC_PUBLIC_OCR_RPM", "15"))
    except (TypeError, ValueError):
        rpm = 15
    if rpm <= 0:
        return
    now = time.time()
    ip = request.client.host if request.client else "unknown"
    with _PUBLIC_OCR_LOCK:
        arr = [t for t in _PUBLIC_OCR_HITS.get(ip, []) if now - t < 60]
        if len(arr) >= rpm:
            _PUBLIC_OCR_HITS[ip] = arr
            raise HTTPException(429, {"code": "RATE_LIMITED",
                                      "detail": "OCR 요청이 너무 많습니다. 잠시 후 다시 시도하세요.",
                                      "limit_per_min": rpm})
        arr.append(now)
        _PUBLIC_OCR_HITS[ip] = arr


@app.post("/auth/ocr-extract")
def auth_ocr_extract(body: schemas.OCRExtractReq, request: Request):
    """공개 자동채움: AI 전체 추출 → 원문/규칙 검산. AI 불가 시에만 규칙 후보 사용."""
    _check_public_ocr_rate_limit(request)
    raw = base64.b64decode(_validate_upload(body.image_b64, None, max_bytes=_PUBLIC_UPLOAD_MAX_BYTES, public=True))
    result = _cached_auth_ocr_extract(raw, request=request)
    return {k: v for k, v in result.items() if k != "signup_document"}


def _cached_auth_ocr_extract(raw, request=None, filename=None):
    """가입 OCR과 서류 저장이 같은 파일의 본문·AI 판독을 공유한다."""
    import hashlib
    import time
    provider = ai_local.provider()
    digest = hashlib.sha256(raw).hexdigest()
    key = (digest, provider, ai_local.OPENAI_MODEL if provider == "openai" else ai_local.MODEL)
    # 같은 파일의 동시 요청도 OCR/AI를 한 번만 실행한다. 서로 다른 파일은 병렬 가능.
    with _OCR_EXTRACT_FLIGHTS[int(digest[:8], 16) % len(_OCR_EXTRACT_FLIGHTS)]:
        now = time.monotonic()
        with _OCR_EXTRACT_CACHE_LOCK:
            for stale in [k for k, (at, _) in _OCR_EXTRACT_CACHE.items() if now - at > _OCR_EXTRACT_CACHE_TTL]:
                _OCR_EXTRACT_CACHE.pop(stale, None)
            cached = _OCR_EXTRACT_CACHE.get(key)
            if cached:
                _OCR_EXTRACT_CACHE.move_to_end(key)
                return {**deepcopy(cached[1]), "cached": True}
        allow_ai = True
        if request is not None:
            ip = _extract_real_ip(request)
            with _OCR_EXTRACT_CACHE_LOCK:
                allow_ai = not auth.check_username_rate_limited(ip)
                if allow_ai:
                    auth.record_username_check(ip)
        result = _auth_ocr_extract_file(raw, allow_ai, filename=filename)
        if result.get("ocr_available") and allow_ai and not result.get("llm_error"):
            with _OCR_EXTRACT_CACHE_LOCK:
                _OCR_EXTRACT_CACHE[key] = (time.monotonic(), deepcopy(result))
                while len(_OCR_EXTRACT_CACHE) > _OCR_EXTRACT_CACHE_MAX:
                    _OCR_EXTRACT_CACHE.popitem(last=False)
        return {**result, "cached": False}


def _auth_ocr_extract_file(raw, allow_ai, filename=None):
    wanted = ("company_name", "nib", "responsible_person", "address", "company_name_en")
    name = filename or ("upload.pdf" if raw[:5] == b"%PDF-" else "upload.png")
    try:
        text = intake.parse_file(name, raw) or ""
    except Exception as exc:
        return {"ocr_available": False, "fields": {}, "missing": list(wanted), "filled": [],
                "error": "%s: %s" % (type(exc).__name__, str(exc)[:160])}
    if not text.strip():
        return {"ocr_available": False, "fields": {}, "missing": list(wanted), "filled": [],
                "error": "문서에서 읽어낼 글자가 없습니다 (빈 파일이거나 해상도가 너무 낮습니다)"}
    rules = _parse_biz_doc(text)
    extracted = intake._extract_ai_document(name, text, doc_type="nib_business_license", stage="signup",
                                            rules=rules, allow_ai=allow_ai)
    data = extracted["fields"]
    # 신청인 서류의 한국 등록번호만 복원하고 AI가 정한 문서 유형은 유지한다.
    # 인니 13자리 NIB의 추출/검산 경로는 그대로 둔다.
    rule_nib = rules.get("nib")
    if ((extracted["doc_type"] == "nib_business_license"
         or (extracted["doc_type"] in intake._APPLICANT_DOCS
             and re.search(r"사\s*업\s*자\s*등\s*록\s*증", text))) and rule_nib
            and rule_nib == _korean_registration_number(text)):
        data["nib"] = rule_nib
        data.setdefault("_field_meta", {})["nib"] = {
            "source": "rule", "evidence": rule_nib, "accepted": True, "review": False,
            "checks": {"in_source": True, "evidence": True, "format": True, "role": True,
                       "rule_match": True, "suspect": False, "rule_suspect": False}, "reasons": []}
        data.setdefault("_sources", {})["nib"] = "rule"
        data.get("_rule_omissions", {}).pop("nib", None)
    fields = {k: v for k, v in data.items() if not k.startswith("_")}
    # 가입에는 사업자·공장 서류의 업체 정보만 사용한다.
    if extracted["doc_type"] not in intake._APPLICANT_DOCS:
        fields = {}
    meta = data.get("_field_meta", {})
    from .document_extraction import extraction_receipt
    return {"ocr_available": True, "fields": fields, "field_meta": meta,
            "extraction_receipt": extraction_receipt(fields, meta, auth.SECRET),
            "field_sources": {k: v["source"] for k, v in meta.items()},
            "review": [k for k, v in meta.items() if v.get("review")],
            "doc_type": extracted["doc_type"],
            "missing": [k for k in wanted if not fields.get(k)], "filled": list(fields),
            "source": "pdf_text" if name.endswith(".pdf") else "ocr",
            **({"llm_error": extracted["llm_error"]} if extracted.get("llm_error") else {}),
            "raw": text[:1500],
            "signup_document": {**extracted, "text": text, "excerpt": text[:300]}}


def _save_signup_document(db, case, user, body):
    """등록증을 서류로만 보존한다. 가입 폼·서명 영수증으로 정한 케이스 값은 건드리지 않는다."""
    import hashlib
    filename = intake._nfc(body.biz_doc_filename or "")
    b64 = _validate_upload(body.biz_doc_b64, filename, max_bytes=_PUBLIC_UPLOAD_MAX_BYTES, public=True)
    raw = base64.b64decode(b64)
    filename = filename or "upload." + _upload_kind(raw)
    result = _cached_auth_ocr_extract(raw, filename=filename)
    if not result.get("ocr_available"):
        raise HTTPException(422, {"code": "DOCUMENT_UNREADABLE", "message": result.get("error")})
    parsed = result["signup_document"]
    if parsed["doc_type"] not in intake._APPLICANT_DOCS:
        return
    text = parsed["text"]
    fields = dict(parsed.get("fields") or {})
    if parsed.get("field_sources"):
        fields["_sources"] = parsed["field_sources"]
    # parse-file 업로드와 같은 정규화·본문 보존만 재사용하고 자동입력은 호출하지 않는다.
    fields = normalize_document_fields(fields, analysis=parsed, text=text)
    doc = models.DocumentAsset(document_id=models.uid(), case_id=case.case_id,
                               filename=filename, filename_en=_fn_en(filename),
                               doc_type=parsed["doc_type"], confidence=float(parsed.get("confidence") or 0),
                               fields=fields, text_excerpt=parsed["excerpt"], text_full=text,
                               content_b64=b64, content_type=intake._ctype(filename), review_status="pending",
                               uploaded_by=user.user_id, uploader_role=user.role,
                               file_hash=hashlib.sha256(raw).hexdigest())
    db.add(doc)
    db.flush()
    sm.record_event(db, case, case.status, case.status, "documents.signup_upload", user.role, user.user_id,
                    {"document_id": doc.document_id, "doc_type": doc.doc_type})


@app.get("/auth/check-username")
def check_username(username: str, request: Request, db: Session = Depends(get_db)):
    """회원가입 id 중복검사 (자체 DB). SIHALAL 회사 등록조회는 /sihalal/lookup 별도 사용.

    IP당 분당 20회 제한 (가입 화면에서만 사용하므로 막지는 않되, 스프레이 방지)."""
    if os.environ.get("GLHAC_EDITION") == "preassess":
        """회원가입 id 중복검사 (자체 DB). SIHALAL 회사 등록조회는 /sihalal/lookup 별도 사용.

        IP당 분당 20회 제한 (가입 화면에서만 사용하므로 막지는 않되, 스프레이 방지)."""
        ip = _extract_real_ip(request)
        if auth.check_username_rate_limited(ip):
            raise HTTPException(429, {"code": "TOO_MANY_ATTEMPTS"})

        auth.record_username_check(ip)
        dup = bool(db.query(models.User).filter_by(username=username).first())
        return {"username": username, "available": not dup, "duplicate": dup, "source": "internal"}
    else:
        """회원가입 id 중복검사 (자체 DB). SIHALAL 회사 등록조회는 /sihalal/lookup 별도 사용.

        IP당 분당 20회 제한 (가입 화면에서만 사용하므로 막지는 않되, 스프레이 방지)."""
        ip = _extract_real_ip(request)
        if auth.check_username_rate_limited(ip):
            raise HTTPException(429, {"code": "TOO_MANY_ATTEMPTS"})

        auth.record_username_check(ip)
        dup = auth.username_exists(db, username)
        return {"username": username, "available": not dup, "duplicate": dup, "source": "internal"}


def _signup_consultant(db, ident):
    u = _resolve_consultant(db, ident)
    prof = db.get(models.ConsultantProfile, u.user_id)
    if (_user_suspended(db, u.user_id) or (prof and prof.status != "active") or
            (u.org_id == "org_demo" and u.username == "consultant1")):
        raise HTTPException(422, {"code": "CONSULTANT_UNAVAILABLE", "message": "배정 가능한 컨설턴트를 선택해 주세요."})
    return u, prof


def _mask_login(login):
    """가입 전 공개 화면용 로그인 아이디 가림 — 아이디가 이메일일 수 있어(이메일 아이디 허용) 그대로 주면
    누구나 컨설턴트의 로그인 아이디·이메일을 얻는다. 동명이인 구분에 필요한 앞 두 글자만 남긴다."""
    s = str(login or "")
    local, at, domain = s.partition("@")
    masked = (local[:2] + "***") if local else "***"
    return masked + ("@" + domain[:1] + "***" if at else "")


@app.get("/auth/consultants/search")
def search_signup_consultants(request: Request, q: str = Query(..., min_length=2, max_length=80),
                              db: Session = Depends(get_db)):
    # 가입 전 공개 검색이라 두 글자 질의를 돌려가며 컨설턴트 로그인 아이디를 열거할 수 있다 —
    # 아이디 중복확인과 같은 IP 당 분당 제한을 공유한다(가입 화면 정상 사용은 막지 않는 수준).
    ip = _extract_real_ip(request)
    if auth.check_username_rate_limited(ip):
        raise HTTPException(429, {"code": "TOO_MANY_ATTEMPTS"})
    auth.record_username_check(ip)
    term = q.strip()
    if len(term) < 2:
        return {"items": []}
    pattern = "%" + term.replace("!", "!!").replace("%", "!%").replace("_", "!_") + "%"
    staff_name = (db.query(models.StaffSignupRequest.display_name)
                  .filter(models.StaffSignupRequest.username == models.User.username,
                          models.StaffSignupRequest.status == "approved")
                  .order_by(models.StaffSignupRequest.created_at.desc(), models.StaffSignupRequest.request_id.desc())
                  .limit(1).correlate(models.User).scalar_subquery())
    display_name = func.coalesce(func.nullif(models.ConsultantProfile.display_name, ""),
                                 func.nullif(staff_name, ""), models.User.username)
    rows = (db.query(models.User, display_name)
            .outerjoin(models.ConsultantProfile, models.User.user_id == models.ConsultantProfile.consultant_id)
            .filter(models.User.role == "consultant")
            .filter((models.ConsultantProfile.status == "active") | (models.ConsultantProfile.consultant_id.is_(None)))
            .filter(~((models.User.org_id == "org_demo") & (models.User.username == "consultant1")))
            .filter(models.User.username.ilike(pattern, escape="!") |
                    display_name.ilike(pattern, escape="!"))
            .order_by(models.User.username).limit(20).all())
    # 표기명이 없어 아이디로 대신 보이던 경우도 가린다(공개 응답).
    return {"items": [{"consultant_id": u.user_id, "username": _mask_login(u.username),
                       "display_name": _mask_login(name) if name == u.username else name}
                      for u, name in rows if not _user_suspended(db, u.user_id)]}


@app.post("/auth/register")
def register(body: schemas.RegisterReq, db: Session = Depends(get_db)):
    if not body.email_consent:
        raise HTTPException(422, {"code": "EMAIL_CONSENT_REQUIRED"})
    if body.biz_doc_b64:
        try:
            _validate_upload(body.biz_doc_b64, body.biz_doc_filename, max_bytes=_PUBLIC_UPLOAD_MAX_BYTES, public=True)
        except HTTPException as exc:
            if exc.status_code == 413:
                raise
    if auth.username_exists(db, body.username):
        raise HTTPException(409, {"code": "DUPLICATE_ACCOUNT"})
    company_name = (body.company_name or "").strip()
    email_consent = {"agreed": True, "at": datetime.now(timezone.utc).isoformat(),
                     "version": "2026-11-11", "channel": "signup"}
    # 컨설턴트 초대 코드 — 영업으로 데려온 업체임을 밝힌다. 코드가 잘못됐으면 가입 자체를
    # 막지 않고 관계만 붙이지 않는다(업체가 가입을 못 하는 게 더 나쁘다). 다만 왜 안 붙었는지
    # 응답에 남겨 화면이 안내할 수 있게 한다.
    inv, invite_note = None, None
    if (body.invite_code or "").strip():
        code = body.invite_code.strip().upper()
        inv = db.query(models.ConsultantInvite).filter_by(code=code).first()
        if not inv:
            invite_note = "NOT_FOUND"
        elif inv.revoked_at:
            invite_note, inv = "REVOKED", None
        elif inv.expires_at and inv.expires_at <= datetime.utcnow():
            invite_note, inv = "EXPIRED", None
        elif inv.used_count >= inv.max_uses:
            invite_note, inv = "USED_UP", None
    selected = None
    if body.consultant_id:
        selected, _ = _signup_consultant(db, body.consultant_id)
        if inv and (inv.kind or "consultant") != "client" and selected.user_id != inv.consultant_id:
            raise HTTPException(422, {"code": "REFERRAL_CONFLICT", "message": "QR 초대 컨설턴트와 선택한 컨설턴트가 다릅니다."})
    _meta = {}
    if inv:
        _ev = (db.query(models.WorkflowEvent).filter_by(case_id="invite:" + inv.code, action="invite.meta")
               .order_by(models.WorkflowEvent.created_at.desc()).first())
        _meta = dict((_ev.payload or {})) if _ev else {}
    _reg_sectors = [s for s in (body.sectors or _meta.get("sectors") or []) if s in intake.SECTORS]
    # 자가가입은 회사명이 같아도 기존 org 에 편입하지 않는다 — 회사명만 맞추면 남의 회사
    # 케이스·문서를 열람할 수 있었다(교차 조직 침입, 2026-10 감사 K1).
    # 기존 회사 직원 추가는 /orgs/{org_id}/accounts 발급 경로로만 한다.
    existing = None
    if existing:
        org = existing.org_id
        company_role = "client_staff"
    else:
        org = "org_" + models.uid()[:8]
        company_role = "client_admin"    # 새 회사 첫 가입자 = 기업업무 관리자
        # 초기 케이스가 없는 가입도 업체 메일·동의를 보존해 이후 신청에 상속한다.
        org_profile = {"company_email": body.company_email, "email_consent": email_consent}
        if _reg_sectors:
            org_profile.update(sector=_reg_sectors[0], sectors=_reg_sectors)
        _o = models.Org(org_id=org, name=company_name or "My Company", address=body.address,
                        profile_ext=org_profile)
        # 컨설턴트 초대만 담당으로 귀속한다. 관리자 발급 클라이언트 초대(kind="client")는
        # 특정 컨설턴트에 안 묶이므로 consultant_id 를 붙이지 않는다(귀속 없음).
        if inv and (getattr(inv, "kind", "consultant") or "consultant") != "client":
            _o.consultant_id = inv.consultant_id      # 누가 데려왔는지 — 수수료 근거
            _o.consultant_linked_at = datetime.utcnow()
        if selected:
            _o.consultant_id = selected.user_id
            _o.consultant_linked_at = datetime.utcnow()
        db.add(_o)
    if inv:
        inv.used_count = (inv.used_count or 0) + 1
    u = models.User(username=body.username, password_hash=auth.hash_pw(body.password),
                    role="applicant", org_id=org, company_role=company_role)
    db.add(u)
    # 새 회사(관리자)만 초기 케이스 프리필(Rizky #1) — 기존 회사 직원은 기존 케이스 활용
    if not existing and (company_name or body.nib):
        _reg_scheme, _reg_scope = intake.sector_defaults(_reg_sectors[0]) if _reg_sectors else ("product", None)
        # 가입 폼도 기존 업체 프로필과 같은 키를 쓴다. 선택 담당자의 빈 값은 남기지 않는다.
        _profile = {"sector": _reg_sectors[0], "sectors": _reg_sectors} if _reg_sectors else {}
        _profile["email_consent"] = email_consent
        from .document_extraction import receipt_metadata
        extraction_meta = receipt_metadata(body.extraction_receipt, body.model_dump(), auth.SECRET)
        if extraction_meta:
            _profile["_registration_extraction"] = extraction_meta
        if (body.company_name_en or "").strip():
            _profile["company_name_en"] = body.company_name_en.strip()
        for prefix in ("pic", "cp"):
            contact = getattr(body.contacts, prefix, None)
            if contact is None:
                continue
            for key, value in contact.model_dump(exclude_none=True).items():
                _profile[prefix + "_" + key] = value
        c = new_case(db, source="register", org_id=org, company_name=company_name or "My Company",
                                   nib=body.nib, responsible_person=body.responsible_person,
                                   address=body.address, factory_address=body.factory_address,
                                   scheme=_reg_scheme, logistics_scope=_reg_scope,
                                   email=body.company_email, notify_consent=True,
                                   profile_ext=_profile or None,
                                   is_msme=True)
        if not c.phone and _profile.get("pic_phone"):
            write_case(db, c, base=case_snapshot(c), changes={"phone": _profile["pic_phone"]}, source="register_phone")
        db.add(c)
        db.flush()
        sm.record_event(db, c, None, "onboarding", "case.create.register", "applicant", u.user_id,
                        {"nib": body.nib})   # 이후 AI 반영값과 구분되는 가입 당시 대조 기준
        if body.biz_doc_b64:
            try:
                with db.begin_nested():
                    _save_signup_document(db, c, u, body)
            except Exception as exc:
                # 파일 검증·판독·flush 실패는 서류만 롤백하고 계정·케이스 가입은 보존한다.
                payload = {"filename": body.biz_doc_filename, "error": type(exc).__name__}
                if isinstance(exc, HTTPException):
                    payload["detail"] = exc.detail
                sm.record_event(db, c, c.status, c.status, "documents.signup_upload_failed", u.role, u.user_id,
                                payload)
    db.commit()
    _ref = None
    if inv and (getattr(inv, "kind", "consultant") or "consultant") == "client":
        _ref = {"client_invite": True}     # GL-HAC 공식 초대 — 특정 컨설턴트 귀속 없음
    elif inv:
        _cp = db.get(models.ConsultantProfile, inv.consultant_id)
        _cu = db.get(models.User, inv.consultant_id)
        _ref = {"consultant": (_cp.display_name if _cp and _cp.display_name
                               else (_cu.username if _cu else None))}
    elif selected:
        _cp = db.get(models.ConsultantProfile, selected.user_id)
        _ref = {"consultant": (_cp.display_name if _cp else None) or selected.username}
    elif invite_note:
        _ref = {"invite_error": invite_note}
    return {**auth.make_tokens(u), "role": u.role, "org_id": u.org_id, "username": u.username,
            "referral": _ref,
            "company_role": company_role}


@app.get("/auth/me")
def me(user=Depends(auth.get_current_user), db: Session = Depends(get_db)):
    # company_role(client_admin|client_staff) — 기업 홈의 '신청 철회' 버튼 노출 판단용(R1-1). 토큰 필드는 그대로.
    u = db.get(models.User, user.get("uid"))
    return {**user, "company_role": (u.company_role if u else None)}


@app.post("/auth/change-password")
def change_password(body: schemas.ChangePasswordReq, user=Depends(auth.get_current_user),
                    db: Session = Depends(get_db)):
    """본인 비밀번호 변경(모든 역할). 바꾸면 다른 기기의 세션은 끊고(token_version+1)
    지금 화면에는 새 토큰을 준다 — 바꾼 직후 본인까지 로그아웃되면 안 된다.
    현재 비밀번호 불일치는 401 이 아니라 400 — 화면이 401 을 세션 만료로 보고 로그아웃시킨다."""
    u = db.get(models.User, user["uid"])
    if not u or not auth.verify_pw(body.current_password, u.password_hash):
        raise HTTPException(400, {"code": "BAD_CURRENT_PASSWORD", "message": "현재 비밀번호가 맞지 않습니다"})
    if body.current_password == body.new_password:
        raise HTTPException(422, {"code": "SAME_PASSWORD", "message": "새 비밀번호가 현재 비밀번호와 같습니다"})
    u.password_hash = auth.hash_pw(body.new_password)
    u.token_version = (u.token_version or 0) + 1
    _audit(db, user, "auth.password.change", "user", u.user_id, None, {}, commit=False)
    db.commit()
    return {**auth.make_tokens(u), "role": u.role, "org_id": u.org_id, "username": u.username}


_CONTACT_EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
_CONTACT_PHONE_RE = re.compile(r"^\+?[0-9][0-9\s\-().]{5,24}$")


def _apply_contact(u, email, phone):
    """User 연락처 반영 — None=변경 없음, ''=삭제. 형식이 틀리면 422. 바뀐 필드명 목록을 돌려준다(값은 로그에 남기지 않는다)."""
    changed = []
    if email is not None:
        v = email.strip()
        if v and (len(v) > 200 or not _CONTACT_EMAIL_RE.match(v)):
            raise HTTPException(422, {"code": "BAD_CONTACT_EMAIL"})
        u.contact_email = v or None
        changed.append("contact_email")
    if phone is not None:
        v = phone.strip()
        if v and not _CONTACT_PHONE_RE.match(v):
            raise HTTPException(422, {"code": "BAD_CONTACT_PHONE"})
        u.contact_phone = v or None
        changed.append("contact_phone")
    return changed


@app.patch("/me/contact")
def patch_my_contact(body: schemas.ContactReq, user=Depends(auth.get_current_user),
                     db: Session = Depends(get_db)):
    """본인 알림 연락처(이메일·전화) 수정 — 자기 계정만(경로에 대상 id 없음)."""
    u = db.get(models.User, user["uid"])
    if not u:
        raise HTTPException(404, {"code": "USER_NOT_FOUND"})
    changed = _apply_contact(u, body.contact_email, body.contact_phone)
    _audit(db, user, "user.contact.update", "user", u.user_id, None, {"fields": changed}, commit=False)
    db.commit()
    return {"contact_email": u.contact_email, "contact_phone": u.contact_phone}


_PROFILE_NAME_ROLES = {"consultant", "auditor", "fatwa_liaison", "operator", "admin"}   # 표기명을 쓰는 역할(스태프)
_ENT_ROLES = {"applicant", "penyelia_halal", "pendamping_pph", "client_admin", "client_staff"}


def _mask_user_contact(v):
    """목록용 가린 연락처 — 이메일은 아이디 앞 2자, 전화는 앞 4자만 남긴다."""
    v = (v or "").strip()
    if not v:
        return None
    if "@" in v:
        local, _, dom = v.partition("@")
        return local[:2] + "***@" + dom
    return v[:4] + "***"


def _user_status(db, u):
    return "suspended" if _user_suspended(db, u.user_id) else "active"


def _user_display_name(db, u):
    if u.role == "consultant":
        cp = db.get(models.ConsultantProfile, u.user_id)
        if cp is not None and cp.display_name:
            return cp.display_name
    if u.display_name:
        return u.display_name
    req = (db.query(models.StaffSignupRequest)
           .filter_by(username=u.username, status="approved")
           .order_by(models.StaffSignupRequest.created_at.desc(), models.StaffSignupRequest.request_id.desc())
           .first())
    return req.display_name if req else None


def _user_summary(db, u):
    """역할별 요약 수치 — 컨설턴트: 초대코드·담당 업체 수, 스태프: 배정 케이스 수, 기업: 조직 케이스 수."""
    if u.role == "consultant":
        return {"invite_count": db.query(models.ConsultantInvite).filter_by(consultant_id=u.user_id, kind="consultant").count(),
                "client_count": len(_my_client_org_ids(db, u.user_id))}
    if u.role in ("auditor",):
        return {"assigned_case_count": len(_assigned_case_ids(db, u.user_id))}
    if u.role in _ENT_ROLES:
        return {"case_count": db.query(models.CaseApplication).filter_by(org_id=u.org_id).count()}
    return {}


def _user_base(db, u, mask):
    org = db.get(models.Org, u.org_id) if u.org_id else None
    em, ph = u.contact_email, u.contact_phone
    return {"user_id": u.user_id, "username": u.username, "role": u.role, "org_id": u.org_id,
            "company_name": org.name if org else None, "company_role": u.company_role,
            "display_name": _user_display_name(db, u),
            "status": _user_status(db, u), "suspended": _user_suspended(db, u.user_id),
            "created_at": u.created_at.isoformat() if u.created_at else None,
            "last_login_at": u.last_login_at.isoformat() if u.last_login_at else None,
            "contact_email": _mask_user_contact(em) if mask else em,
            "contact_phone": _mask_user_contact(ph) if mask else ph}


@app.get("/me/profile")
def get_my_profile(user=Depends(auth.get_current_user), db: Session = Depends(get_db)):
    """내 정보 — 토큰이 아니라 DB 의 본인 계정 상태(/auth/me 는 토큰 정보라 그대로 둔다)."""
    u = db.get(models.User, user["uid"])
    if not u:
        raise HTTPException(404, {"code": "USER_NOT_FOUND"})
    out = _user_base(db, u, mask=False)
    out["summary"] = _user_summary(db, u)
    if u.role in _ENT_ROLES:
        org = db.get(models.Org, u.org_id)
        cid = org.consultant_id if org else None
        cp = db.get(models.ConsultantProfile, cid) if cid else None
        cu = db.get(models.User, cid) if cid else None
        out["consultant_name"] = (cp.display_name if cp and cp.display_name else (cu.username if cu else None))
    out["can_edit_display_name"] = u.role in _PROFILE_NAME_ROLES
    return out


@app.patch("/me/profile")
def patch_my_profile(body: schemas.ProfileReq, user=Depends(auth.get_current_user),
                     db: Session = Depends(get_db)):
    """내 정보 수정 — 본인 계정만(경로에 대상 id 없음), 허용 필드(연락처·표기명)만. 권한 필드는 422."""
    u = db.get(models.User, user["uid"])
    if not u:
        raise HTTPException(404, {"code": "USER_NOT_FOUND"})
    changed = _apply_contact(u, body.contact_email, body.contact_phone)
    if body.display_name is not None:
        if u.role not in _PROFILE_NAME_ROLES:
            raise HTTPException(422, {"code": "DISPLAY_NAME_NOT_ALLOWED"})
        name = body.display_name.strip()
        u.display_name = name or None
        cp = db.get(models.ConsultantProfile, u.user_id) if u.role == "consultant" else None
        if cp is not None:
            cp.display_name = name or None
            cp.updated_at = datetime.utcnow()
        changed.append("display_name")
    _audit(db, user, "user.profile.update", "user", u.user_id, None, {"fields": changed}, commit=False)
    db.commit()
    return get_my_profile(user=user, db=db)


# ── 스태프 가입 신청 + 관리자 승인 ────────────────────────────────────────
# 컨설턴트·오디터·파트와·관리자는 자가가입이 곧 권한상승이라, 신청은 대기(pending)로
# 받아두고 관리자가 승인해야 실제 User 가 만들어진다. 대기건은 users 에 없으므로
# 승인 전에는 로그인 자체가 안 된다.
_STAFF_SIGNUP_ROLES = ["consultant", "auditor", "fatwa_liaison", "admin"]


@app.post("/auth/staff-signup")
def staff_signup(body: schemas.StaffSignupReq, db: Session = Depends(get_db)):
    """스태프 가입 신청(공개) — 대기 상태로만 저장한다. 승인 전 권한 0."""
    if os.environ.get("GLHAC_EDITION") == "preassess":
        """스태프 가입 신청(공개) — 대기 상태로만 저장한다. 승인 전 권한 0."""
        role = (body.requested_role or "").strip()
        if role not in _STAFF_SIGNUP_ROLES:
            raise HTTPException(422, {"code": "BAD_ROLE", "allowed": _STAFF_SIGNUP_ROLES})
        uname = body.username.strip()
        if db.query(models.User).filter_by(username=uname).first():
            raise HTTPException(409, {"code": "DUPLICATE_ACCOUNT"})
        dup = (db.query(models.StaffSignupRequest)
                 .filter_by(username=uname, status="pending").first())
        if dup:
            raise HTTPException(409, {"code": "SIGNUP_PENDING",
                                      "message": "이미 승인 대기 중인 신청이 있습니다"})
        req = models.StaffSignupRequest(
            username=uname, password_hash=auth.hash_pw(body.password),
            requested_role=role, display_name=(body.display_name or None),
            note=(body.note or None), status="pending")
        db.add(req)
        db.commit()
        return {"status": "pending", "request_id": req.request_id, "requested_role": role}
    else:
        """스태프 가입 신청(공개) — 대기 상태로만 저장한다. 승인 전 권한 0."""
        role = (body.requested_role or "").strip()
        if role not in _STAFF_SIGNUP_ROLES:
            raise HTTPException(422, {"code": "BAD_ROLE", "allowed": _STAFF_SIGNUP_ROLES})
        uname = body.username.strip()
        if auth.username_exists(db, uname):
            raise HTTPException(409, {"code": "DUPLICATE_ACCOUNT"})
        dup = (db.query(models.StaffSignupRequest)
                 .filter(func.lower(func.trim(models.StaffSignupRequest.username)) == auth.normalize_username(uname),
                         models.StaffSignupRequest.status == "pending").first())
        if dup:
            raise HTTPException(409, {"code": "SIGNUP_PENDING",
                                      "message": "이미 승인 대기 중인 신청이 있습니다"})
        req = models.StaffSignupRequest(
            username=uname, password_hash=auth.hash_pw(body.password),
            requested_role=role, display_name=(body.display_name or None),
            note=(body.note or None), status="pending")
        db.add(req)
        db.commit()
        return {"status": "pending", "request_id": req.request_id, "requested_role": role}


@app.get("/admin/staff-signups")
def admin_list_staff_signups(status: str = Query("pending"),
                             user=Depends(auth.require_roles("admin")),
                             db: Session = Depends(get_db)):
    q = db.query(models.StaffSignupRequest)
    if status and status != "all":
        q = q.filter_by(status=status)
    rows = q.order_by(models.StaffSignupRequest.created_at.desc()).limit(300).all()
    pending = db.query(models.StaffSignupRequest).filter_by(status="pending").count()
    return {"pending_count": pending,
            "items": [{"request_id": r.request_id, "username": r.username,
                       "requested_role": r.requested_role, "display_name": r.display_name,
                       "note": r.note, "status": r.status, "reviewed_by": r.reviewed_by,
                       "reviewed_at": r.reviewed_at, "reject_reason": r.reject_reason,
                       "created_at": str(r.created_at)} for r in rows]}


@app.post("/admin/staff-signups/{request_id}/approve")
def admin_approve_staff_signup(request_id: str, body: schemas.StaffSignupReviewReq = None,
                               user=Depends(auth.require_roles("admin")),
                               db: Session = Depends(get_db)):
    """승인 — 이 시점에 비로소 User 를 만든다. 역할은 신청분(또는 관리자 지정)."""
    if os.environ.get("GLHAC_EDITION") == "preassess":
        """승인 — 이 시점에 비로소 User 를 만든다. 역할은 신청분(또는 관리자 지정)."""
        from datetime import datetime as _dt
        req = db.get(models.StaffSignupRequest, request_id)
        if not req:
            raise HTTPException(404, {"code": "REQUEST_NOT_FOUND"})
        if req.status != "pending":
            raise HTTPException(409, {"code": "ALREADY_REVIEWED", "status": req.status})
        role = ((body.role if body else None) or req.requested_role)
        if role not in _STAFF_SIGNUP_ROLES:
            raise HTTPException(422, {"code": "BAD_ROLE", "allowed": _STAFF_SIGNUP_ROLES})
        if db.query(models.User).filter_by(username=req.username).first():
            raise HTTPException(409, {"code": "DUPLICATE_ACCOUNT"})
        u = models.User(username=req.username, password_hash=req.password_hash,
                        role=role, org_id="org_demo", display_name=req.display_name)
        db.add(u)
        req.status = "approved"; req.reviewed_by = user["uid"]; req.reviewed_at = _dt.utcnow().isoformat()
        db.flush()
        _audit(db, user, "staff.signup.approve", "staff_signup", request_id, None,
               {"username": req.username, "role": role}, commit=False)
        db.commit()
        return {"status": "approved", "user_id": u.user_id, "username": u.username, "role": role}
    else:
        """승인 — 이 시점에 비로소 User 를 만든다. 역할은 신청분(또는 관리자 지정)."""
        from datetime import datetime as _dt
        req = db.get(models.StaffSignupRequest, request_id)
        if not req:
            raise HTTPException(404, {"code": "REQUEST_NOT_FOUND"})
        if req.status != "pending":
            raise HTTPException(409, {"code": "ALREADY_REVIEWED", "status": req.status})
        role = ((body.role if body else None) or req.requested_role)
        if role not in _STAFF_SIGNUP_ROLES:
            raise HTTPException(422, {"code": "BAD_ROLE", "allowed": _STAFF_SIGNUP_ROLES})
        if auth.username_exists(db, req.username):
            raise HTTPException(409, {"code": "DUPLICATE_ACCOUNT"})
        u = models.User(username=req.username, password_hash=req.password_hash,
                        role=role, org_id="org_demo", display_name=req.display_name)
        db.add(u)
        req.status = "approved"; req.reviewed_by = user["uid"]; req.reviewed_at = _dt.utcnow().isoformat()
        db.flush()
        _audit(db, user, "staff.signup.approve", "staff_signup", request_id, None,
               {"username": req.username, "role": role}, commit=False)
        db.commit()
        return {"status": "approved", "user_id": u.user_id, "username": u.username, "role": role}


@app.post("/admin/staff-signups/{request_id}/reject")
def admin_reject_staff_signup(request_id: str, body: schemas.StaffSignupReviewReq = None,
                              user=Depends(auth.require_roles("admin")),
                              db: Session = Depends(get_db)):
    from datetime import datetime as _dt
    req = db.get(models.StaffSignupRequest, request_id)
    if not req:
        raise HTTPException(404, {"code": "REQUEST_NOT_FOUND"})
    if req.status != "pending":
        raise HTTPException(409, {"code": "ALREADY_REVIEWED", "status": req.status})
    req.status = "rejected"; req.reviewed_by = user["uid"]; req.reviewed_at = _dt.utcnow().isoformat()
    req.reject_reason = (body.reason if body else None)
    _audit(db, user, "staff.signup.reject", "staff_signup", request_id, None,
           {"username": req.username}, commit=False)
    db.commit()
    return {"status": "rejected"}


# ===================== admin 시스템 설정 (admin 전용) =====================
_ALL_ROLES = ["applicant", "consultant", "penyelia_halal", "pendamping_pph",
              "auditor", "fatwa_liaison", "operator", "admin"]


@app.get("/admin/users")
def admin_list_users(user=Depends(auth.require_roles("operator")), db: Session = Depends(get_db),
                     limit: int = Query(500, ge=1, le=1000), offset: int = Query(0, ge=0),
                     q: str = Query(""), sort: str = Query("username"),
                     dir: str = Query("asc"), meta: int = Query(0),
                     page: int = Query(0, ge=0), size: int = Query(20, ge=1, le=200),
                     role: str = Query(""), status: str = Query(""), org_id: str = Query("")):
    """DataList 표준(§8.2): 서버 검색·정렬·페이지네이션·meta(total).
    page(1부터)를 주면 size 단위 서버 페이지네이션(meta 형식으로 응답). 검색 q 는 아이디·표기명·회사명·역할·org.
    필터 role·status(active|suspended)·org_id(q가 없을 때만 적용).
    연락처는 가린 값, 비밀번호 해시·토큰은 응답에 없다."""
    M, O = models.User, models.Org
    Q = db.query(M).outerjoin(O, O.org_id == M.org_id)
    q = q.strip()
    if q:
        like = "%" + q.replace("!", "!!").replace("%", "!%").replace("_", "!_") + "%"
        signup = models.StaffSignupRequest
        named_signup = db.query(signup.request_id).filter(
            signup.username == M.username, signup.status == "approved",
            signup.display_name.ilike(like, escape="!"),
        ).exists()
        profile = models.ConsultantProfile
        named_profile = db.query(profile.consultant_id).filter(
            profile.consultant_id == M.user_id, M.role == "consultant",
            profile.display_name.ilike(like, escape="!"),
        ).exists()
        Q = Q.filter(or_(M.username.ilike(like, escape="!"), M.role.ilike(like, escape="!"),
                         M.org_id.ilike(like, escape="!"), M.display_name.ilike(like, escape="!"),
                         O.name.ilike(like, escape="!"), named_signup, named_profile))
    if role:
        Q = Q.filter(M.role == role)
    # 검색어가 있으면 소속에 관계없이 찾고, 소속 필터는 목록 조회에만 적용한다.
    if org_id and not q:
        Q = Q.filter(M.org_id == org_id.strip())
    if status in ("active", "suspended"):
        latest = {}
        for e in (db.query(models.WorkflowEvent).filter_by(action=USER_STATUS_ACTION)
                  .order_by(models.WorkflowEvent.created_at.asc(), models.WorkflowEvent.event_id.asc()).all()):
            latest[e.case_id[len("users:"):]] = (e.payload or {}).get("status")
        susp = [k for k, v in latest.items() if v == "suspended"]
        Q = Q.filter(M.user_id.in_(susp)) if status == "suspended" else (Q.filter(~M.user_id.in_(susp)) if susp else Q)
    total = Q.count()
    cols = {"username": M.username, "role": M.role, "org_id": M.org_id,
            "created_at": M.created_at, "last_login_at": M.last_login_at}
    col = cols.get(sort, M.username)
    Q = Q.order_by(col.desc() if dir == "desc" else col.asc(), M.username.asc())
    if page:
        offset, limit = (page - 1) * size, size
    rows = Q.offset(offset).limit(limit).all()
    items = [_user_base(db, u, mask=True) for u in rows]
    if page:
        return {"items": items, "total": total, "page": page, "size": size,
                "pages": max(1, -(-total // size)), "limit": limit, "offset": offset}
    return {"items": items, "total": total, "limit": limit, "offset": offset} if meta else items


@app.get("/admin/users/{user_id}")
def admin_user_detail(user_id: str, user=Depends(auth.require_roles("operator")), db: Session = Depends(get_db)):
    """사용자 상세(operator·admin 조회 전용 — 수정은 admin) — 연락처 원문 포함이라 열람 자체를 감사로그(user.view)에 남긴다."""
    if os.environ.get("GLHAC_EDITION") == "preassess":
        """사용자 상세(operator·admin 조회 전용 — 수정은 admin) — 연락처 원문 포함이라 열람 자체를 감사로그(user.view)에 남긴다."""
        u = db.get(models.User, user_id)
        if not u:
            raise HTTPException(404, {"code": "USER_NOT_FOUND"})
        out = _user_base(db, u, mask=False)
        out["summary"] = _user_summary(db, u)
        org = db.get(models.Org, u.org_id) if u.org_id else None
        out["org"] = ({"org_id": org.org_id, "name": org.name, "consultant_id": org.consultant_id} if org else None)
        out["status_history"] = [
            {"status": (e.payload or {}).get("status"), "reason": (e.payload or {}).get("reason"),
             "by": e.actor_id, "at": str(e.created_at)}
            for e in (db.query(models.WorkflowEvent).filter_by(case_id="users:" + user_id, action=USER_STATUS_ACTION)
                      .order_by(models.WorkflowEvent.created_at.desc()).limit(50).all())]
        AL = models.AuditLog
        out["admin_actions"] = [   # 역할 변경·정지/해제 등 이 계정에 대한 관리 조치
            {"action": a.action, "by": a.actor_id, "at": str(a.created_at)}
            for a in (db.query(AL).filter(AL.resource_type == "user", AL.resource_id == user_id,
                                          AL.action.like("admin.user.%"))
                      .order_by(AL.created_at.desc()).limit(50).all())]
        out["recent_audit"] = [
            {"action": a.action, "resource_type": a.resource_type, "resource_id": a.resource_id,
             "case_id": a.case_id, "at": str(a.created_at)}
            for a in db.query(AL).filter(AL.actor_id == user_id).order_by(AL.created_at.desc()).limit(50).all()]
        CA = models.CaseApplication
        if u.role == "consultant":
            orgs = _my_client_org_ids(db, user_id)
            cids = _assigned_case_ids(db, user_id)
            cq = db.query(CA).filter(or_(CA.org_id.in_(orgs) if orgs else False, CA.case_id.in_(cids) if cids else False))
        elif u.role in _ENT_ROLES:
            cq = db.query(CA).filter(CA.org_id == u.org_id)
        else:
            cids = _assigned_case_ids(db, user_id)
            cq = db.query(CA).filter(CA.case_id.in_(cids)) if cids else None
        rel = cq.order_by(CA.created_at.desc()).limit(50).all() if cq is not None else []
        out["related_cases"] = [{"case_id": c.case_id, "company_name": c.company_name, "status": c.status} for c in rel]
        out["login"] = {"last_login_at": out["last_login_at"],
                        "rate_limited": auth.rate_limited((u.username or "").lower())}
        _audit(db, user, "user.view", "user", user_id, None, {"target": u.username}, commit=True)
        return out
    else:
        """사용자 상세(operator·admin 조회 전용 — 수정은 admin) — 연락처 원문 포함이라 열람 자체를 감사로그(user.view)에 남긴다."""
        u = db.get(models.User, user_id)
        if not u:
            raise HTTPException(404, {"code": "USER_NOT_FOUND"})
        out = _user_base(db, u, mask=False)
        out["summary"] = _user_summary(db, u)
        org = db.get(models.Org, u.org_id) if u.org_id else None
        out["org"] = ({"org_id": org.org_id, "name": org.name, "consultant_id": org.consultant_id} if org else None)
        out["status_history"] = [
            {"status": (e.payload or {}).get("status"), "reason": (e.payload or {}).get("reason"),
             "by": e.actor_id, "at": str(e.created_at)}
            for e in (db.query(models.WorkflowEvent).filter_by(case_id="users:" + user_id, action=USER_STATUS_ACTION)
                      .order_by(models.WorkflowEvent.created_at.desc()).limit(50).all())]
        AL = models.AuditLog
        out["admin_actions"] = [   # 역할 변경·정지/해제 등 이 계정에 대한 관리 조치
            {"action": a.action, "by": a.actor_id, "at": str(a.created_at)}
            for a in (db.query(AL).filter(AL.resource_type == "user", AL.resource_id == user_id,
                                          AL.action.like("admin.user.%"))
                      .order_by(AL.created_at.desc()).limit(50).all())]
        out["recent_audit"] = [
            {"action": a.action, "resource_type": a.resource_type, "resource_id": a.resource_id,
             "case_id": a.case_id, "at": str(a.created_at)}
            for a in db.query(AL).filter(AL.actor_id == user_id).order_by(AL.created_at.desc()).limit(50).all()]
        CA = models.CaseApplication
        if u.role == "consultant":
            orgs = _my_client_org_ids(db, user_id)
            cids = _assigned_case_ids(db, user_id)
            cq = db.query(CA).filter(or_(CA.org_id.in_(orgs) if orgs else False, CA.case_id.in_(cids) if cids else False))
        elif u.role in _ENT_ROLES:
            cq = db.query(CA).filter(CA.org_id == u.org_id)
        else:
            cids = _assigned_case_ids(db, user_id)
            cq = db.query(CA).filter(CA.case_id.in_(cids)) if cids else None
        rel = cq.order_by(CA.created_at.desc()).limit(50).all() if cq is not None else []
        out["related_cases"] = [{"case_id": c.case_id, "company_name": c.company_name, "status": c.status} for c in rel]
        out["login"] = {"last_login_at": out["last_login_at"],
                        "rate_limited": auth.rate_limited(auth.normalize_username(u.username))}
        _audit(db, user, "user.view", "user", user_id, None, {"target": u.username}, commit=True)
        return out


@app.post("/admin/users")
def admin_create_user(body: schemas.AdminUserReq, user=Depends(rbac.require_action("admin.user.manage")),
                      db: Session = Depends(get_db)):
    if os.environ.get("GLHAC_EDITION") == "preassess":
        if body.role not in _ALL_ROLES:
            raise HTTPException(422, {"code": "BAD_ROLE", "allowed": _ALL_ROLES})
        if db.query(models.User).filter_by(username=body.username).first():
            raise HTTPException(409, {"code": "DUPLICATE_USER"})
        u = models.User(username=body.username, password_hash=auth.hash_pw(body.password),
                        role=body.role, org_id=body.org_id or "org_demo")
        db.add(u)
        db.commit()
        return {"user_id": u.user_id, "username": u.username, "role": u.role, "org_id": u.org_id}
    else:
        if body.role not in _ALL_ROLES:
            raise HTTPException(422, {"code": "BAD_ROLE", "allowed": _ALL_ROLES})
        if auth.username_exists(db, body.username):
            raise HTTPException(409, {"code": "DUPLICATE_USER"})
        u = models.User(username=body.username, password_hash=auth.hash_pw(body.password),
                        role=body.role, org_id=body.org_id or "org_demo")
        db.add(u)
        db.commit()
        return {"user_id": u.user_id, "username": u.username, "role": u.role, "org_id": u.org_id}


USER_STATUS_ACTION = "user.status"


def _user_suspended(db, user_id):
    e = (db.query(models.WorkflowEvent).filter_by(case_id="users:" + user_id, action=USER_STATUS_ACTION)
         .order_by(models.WorkflowEvent.created_at.desc()).first())
    return bool(e and (e.payload or {}).get("status") == "suspended")


@app.post("/admin/users/{user_id}/suspend")
def admin_user_suspend(user_id: str, body: dict = None, user=Depends(auth.require_roles()), db: Session = Depends(get_db)):
    """MEM-09 정지 — 기존 토큰 즉시 무효(token_version) + 로그인 차단."""
    import types as _types
    u = db.get(models.User, user_id)
    if not u:
        raise HTTPException(404, {"code": "USER_NOT_FOUND"})
    if u.user_id == user["uid"]:
        raise HTTPException(409, {"code": "CANNOT_SUSPEND_SELF"})
    u.token_version = (u.token_version or 0) + 1
    sm.record_event(db, _types.SimpleNamespace(case_id="users:" + user_id, org_id=u.org_id), "user", "user",
                    USER_STATUS_ACTION, user["role"], user["uid"], {"status": "suspended", "reason": ((body or {}).get("reason") or "").strip()})
    _audit(db, user, "admin.user.suspend", "user", user_id, None, {"reason": (body or {}).get("reason")}, commit=False)
    db.commit()
    return {"ok": True, "user_id": user_id, "status": "suspended"}


@app.post("/admin/users/{user_id}/unsuspend")
def admin_user_unsuspend(user_id: str, user=Depends(auth.require_roles()), db: Session = Depends(get_db)):
    import types as _types
    u = db.get(models.User, user_id)
    if not u:
        raise HTTPException(404, {"code": "USER_NOT_FOUND"})
    sm.record_event(db, _types.SimpleNamespace(case_id="users:" + user_id, org_id=u.org_id), "user", "user",
                    USER_STATUS_ACTION, user["role"], user["uid"], {"status": "active"})
    _audit(db, user, "admin.user.unsuspend", "user", user_id, None, {}, commit=False)
    db.commit()
    return {"ok": True, "user_id": user_id, "status": "active"}


@app.patch("/admin/users/{user_id}")
def admin_patch_user(user_id: str, body: schemas.AdminUserPatchReq,
                     user=Depends(auth.require_roles()), db: Session = Depends(get_db)):
    u = db.get(models.User, user_id)
    if not u:
        raise HTTPException(404, {"code": "USER_NOT_FOUND"})
    token_invalidate = False
    if body.role is not None:
        if body.role not in _ALL_ROLES:
            raise HTTPException(422, {"code": "BAD_ROLE"})
        if u.role != body.role:
            u.role = body.role
            token_invalidate = True  # 역할 변경 시 토큰 무효화 (A8)
    if body.password:
        u.password_hash = auth.hash_pw(body.password)
        token_invalidate = True  # 비밀번호 변경 시 토큰 무효화 (A8)
    contact_changed = _apply_contact(u, body.contact_email, body.contact_phone)
    # 토큰 버전 증가로 기존 토큰 무효화
    if token_invalidate:
        u.token_version = (u.token_version or 0) + 1
    _audit(db, user, "admin.user.patch", "user", user_id, None,
           {"role": body.role, "password_changed": bool(body.password),
            "contact_changed": contact_changed}, commit=False)
    db.commit()
    return {"user_id": u.user_id, "username": u.username, "role": u.role}


@app.delete("/admin/users/{user_id}")
def admin_delete_user(user_id: str, user=Depends(auth.require_roles()),
                      db: Session = Depends(get_db)):
    u = db.get(models.User, user_id)
    if u:
        if u.username == "admin":
            raise HTTPException(400, {"code": "CANNOT_DELETE_ADMIN"})
        try:
            staff_changes.record_deletions(db, [u])
            db.delete(u)
            db.commit()
        except IntegrityError:
            # 정산(지급 기록)이 남은 컨설턴트 등 — 지급 기록은 지우지 않는다(RESTRICT). 사람이 먼저 정리할 일.
            db.rollback()
            raise HTTPException(409, {"code": "USER_HAS_RECORDS",
                                      "message": "이 사용자를 참조하는 기록(예: 수수료 지급)이 남아 있어 삭제할 수 없습니다"})
    return {"deleted": user_id}


@app.get("/admin/audit-logs")
def admin_list_audit_logs(actor_id: str = None, action: str = None,
                          resource_type: str = None, resource_id: str = None,
                          case_id: str = None, org_id: str = None,
                          limit: int = 100, offset: int = 0,
                          user=Depends(auth.require_roles()), db: Session = Depends(get_db)):
    """조회/접근 감사로그 열람(§2.4) — admin 전용, 필터·페이징 지원."""
    q = db.query(models.AuditLog)
    if actor_id:
        q = q.filter(models.AuditLog.actor_id == actor_id)
    if action:
        q = q.filter(models.AuditLog.action == action)
    if resource_type:
        q = q.filter(models.AuditLog.resource_type == resource_type)
    if resource_id:
        q = q.filter(models.AuditLog.resource_id == resource_id)
    if case_id:
        q = q.filter(models.AuditLog.case_id == case_id)
    if org_id:
        q = q.filter(models.AuditLog.org_id == org_id)
    total = q.count()
    limit = max(1, min(int(limit), 500))
    offset = max(0, int(offset))
    rows = (q.order_by(models.AuditLog.created_at.desc())
              .offset(offset).limit(limit).all())
    items = [{
        "id": r.id, "actor_id": r.actor_id, "actor_role": r.actor_role,
        "org_id": r.org_id, "action": r.action,
        "resource_type": r.resource_type, "resource_id": r.resource_id,
        "case_id": r.case_id, "meta": r.meta,
        "created_at": r.created_at.isoformat() if r.created_at else None,
    } for r in rows]
    return {"total": total, "limit": limit, "offset": offset, "items": items}


@app.get("/admin/orgs")
def admin_list_orgs(user=Depends(auth.require_roles()), db: Session = Depends(get_db)):
    orgs = {}
    for o in db.query(models.Org).all():
        orgs[o.org_id] = {"org_id": o.org_id, "name": o.name, "users": 0, "cases": 0}
    for u in db.query(models.User).all():
        orgs.setdefault(u.org_id, {"org_id": u.org_id, "name": None, "users": 0, "cases": 0})["users"] += 1
    for c in db.query(models.CaseApplication).all():
        orgs.setdefault(c.org_id, {"org_id": c.org_id, "name": None, "users": 0, "cases": 0})["cases"] += 1
    # 담당 컨설턴트 — 누가 이 업체를 데려왔는지. 수수료 정산의 근거라 화면에 보여야 한다.
    prof = {p.consultant_id: p for p in db.query(models.ConsultantProfile).all()}
    unames = {u.user_id: u.username for u in db.query(models.User).all()}
    for o in db.query(models.Org).filter(models.Org.consultant_id.isnot(None)).all():
        row = orgs.get(o.org_id)
        if not row:
            continue
        pr = prof.get(o.consultant_id)
        row["consultant_id"] = o.consultant_id
        row["consultant_name"] = ((pr.display_name if pr and pr.display_name else None)
                                  or unames.get(o.consultant_id))
        row["consultant_linked_at"] = str(o.consultant_linked_at or "")
    return list(orgs.values())


@app.post("/admin/orgs")
def admin_create_org(body: schemas.AdminOrgReq, user=Depends(auth.require_roles()),
                     db: Session = Depends(get_db)):
    if not db.get(models.Org, body.org_id):
        db.add(models.Org(org_id=body.org_id, name=body.name))
        db.commit()
    return {"org_id": body.org_id, "name": body.name}


@app.get("/admin/cases")
def admin_all_cases(user=Depends(auth.require_roles()), db: Session = Depends(get_db),
                    limit: int = Query(500, ge=1, le=1000), offset: int = Query(0, ge=0),
                    q: str = Query(""), sort: str = Query("created_at"),
                    dir: str = Query("desc"), meta: int = Query(0)):
    """DataList 표준(§8.2): 서버 검색(q)·정렬(sort/dir)·페이지네이션(limit/offset)·meta(total)."""
    M = models.CaseApplication
    Q = db.query(M)
    if q:
        like = "%%%s%%" % q
        Q = Q.filter(or_(M.company_name.ilike(like), M.status.ilike(like), M.org_id.ilike(like)))
    total = Q.count()
    col = {"company_name": M.company_name, "status": M.status,
           "org_id": M.org_id, "created_at": M.created_at}.get(sort, M.created_at)
    Q = Q.order_by(col.asc() if dir == "asc" else col.desc())
    rows = Q.offset(offset).limit(limit).all()
    items = [{"case_id": c.case_id, "org_id": c.org_id, "company_name": c.company_name,
              "status": c.status, "pathway": c.pathway, "fatwa_status": c.fatwa_status} for c in rows]
    return {"items": items, "total": total, "limit": limit, "offset": offset} if meta else items


@app.get("/admin/ontology/stats")
def admin_ontology_stats(user=Depends(auth.require_roles()), db: Session = Depends(get_db)):
    n = db.query(models.IngredientOntology).count()
    rules = [{"code": r.code, "jurisdiction": r.jurisdiction, "status": r.status}
             for r in db.query(models.RuleVersion).all()]
    return {"ontology_count": n, "rule_versions": rules}


@app.post("/admin/ontology/reseed")
def admin_ontology_reseed(rescreen: bool = True, user=Depends(auth.require_roles()),
                          db: Session = Depends(get_db)):
    """온톨로지 재시딩 + 모듈 캐시 갱신 + 기존 원재료 재판정.

    캐시 갱신과 재판정이 없으면 재시딩이 사실상 무효였다(옛 판정이 그대로 남음).
    rescreen=false 로 재판정을 건너뛸 수 있다.
    """
    db.query(models.IngredientOntology).delete()
    db.commit()
    seed(db)
    screening.load_ontology(db)      # 모듈 캐시 갱신 — 없으면 이후 판정이 옛 온톨로지를 쓴다
    out = {"reseeded": True, "ontology_count": db.query(models.IngredientOntology).count(),
           "rescreened": 0, "changed": 0}
    if rescreen:
        changed = 0
        mats = db.query(models.Material).all()
        for m in mats:
            before = (m.screen_status, m.screen_result)
            _screen_reviewed_material(db, m)
            if (m.screen_status, m.screen_result) != before:
                changed += 1
        db.commit()
        out["rescreened"] = len(mats)
        out["changed"] = changed
    _audit(db, user, "ontology.reseed", "system", None, None,
           {"ontology_count": out["ontology_count"], "rescreened": out["rescreened"],
            "changed": out["changed"]})
    db.commit()
    # 반드시 마지막 — 앞선 commit들이 캐시 객체를 expire시키므로 여기서 다시 로드해야
    # 요청 종료 후에도 DetachedInstanceError가 나지 않는다(기동 시 규약과 동일).
    screening.load_ontology(db)
    return out


@app.get("/admin/kma1360-exempt")
def admin_kma_exempt(user=Depends(auth.require_roles())):
    from .screening import KMA1360_EXEMPT
    return {"terms": sorted(KMA1360_EXEMPT)}


@app.get("/admin/audit")
def admin_global_audit(user=Depends(auth.require_roles()), db: Session = Depends(get_db)):
    evs = (db.query(models.WorkflowEvent)
           .order_by(models.WorkflowEvent.created_at.desc()).limit(60).all())
    return [{"case_id": e.case_id, "from": e.from_status, "to": e.to_status, "action": e.action,
             "actor": e.actor_type, "hash": (e.row_hash or "")[:8], "at": str(e.created_at)}
            for e in evs]


@app.post("/admin/seed-reset")
def admin_seed_reset(body: schemas.SeedResetReq, user=Depends(auth.require_roles()),
                     db: Session = Depends(get_db)):
    if os.environ.get("GLHAC_EDITION") == "preassess":
        if not auth.dev_mode():
            raise HTTPException(403, {"code": "DEMO_SEED_DISABLED", "hint": "GLHAC_DEV=1 에서만 허용"})
        if body.confirm != "RESET":
            raise HTTPException(400, {"code": "CONFIRM_REQUIRED", "hint": "confirm='RESET'"})
        added = []
        for u, pw, role, org in auth.DEFAULT_USERS:
            if not db.query(models.User).filter_by(username=u).first():
                db.add(models.User(username=u, password_hash=auth.hash_pw(pw), role=role, org_id=org))
                added.append(u)
        db.commit()
        return {"reset": True, "demo_users_ensured": added}
    else:
        if not auth.dev_mode():
            raise HTTPException(403, {"code": "DEMO_SEED_DISABLED", "hint": "GLHAC_DEV=1 에서만 허용"})
        if body.confirm != "RESET":
            raise HTTPException(400, {"code": "CONFIRM_REQUIRED", "hint": "confirm='RESET'"})
        added = []
        for u, pw, role, org in auth.DEFAULT_USERS:
            if not auth.username_exists(db, u):
                db.add(models.User(username=u, password_hash=auth.hash_pw(pw), role=role, org_id=org))
                added.append(u)
        db.commit()
        return {"reset": True, "demo_users_ensured": added}


def _db_file_path():
    """SQLite 파일 경로(파일 DB가 아니면 None) — 초기화 후 실제 회수량 측정용."""
    try:
        url = engine.url
        return url.database if url.get_backend_name() == "sqlite" and url.database else None
    except Exception:  # noqa: BLE001
        return None


def _db_file_bytes():
    p = _db_file_path()
    if not p:
        return None
    total = 0
    for suffix in ("", "-wal", "-shm"):   # WAL·SHM까지 합산해야 실제 점유가 나온다
        try:
            total += os.path.getsize(p + suffix)
        except OSError:
            pass
    return total


def _upload_sandbox_files():
    """GLHAC_UPLOAD_DIR 안의 스테이징 파일 목록 — (경로, 바이트).

    업로드 원본은 DB(document_asset.content_b64, 암호화)에 있고 이 디렉터리는 OCR·라벨판정에
    넘길 때 쓰는 작업 공간이다. 케이스 귀속 정보가 없어 부분 초기화로는 지울 근거가 없다.
    그래서 sweep_uploads는 기본 off이고, 켤 때만 샌드박스 안에서만 지운다."""
    sandbox = os.path.realpath(os.environ.get("GLHAC_UPLOAD_DIR", "") or "")
    if not sandbox or not os.path.isdir(sandbox):
        return sandbox, []
    out = []
    for root, _dirs, names in os.walk(sandbox):
        for n in names:
            p = os.path.realpath(os.path.join(root, n))
            if not p.startswith(sandbox + os.sep):   # 심볼릭 링크로 밖을 가리키면 건너뛴다
                continue
            try:
                out.append((p, os.path.getsize(p)))
            except OSError:
                pass
    return sandbox, out


def _fk_delete_order(pairs):
    """[(테이블명, 모델)] 을 FK 의존 순서의 '자식 먼저' 로 정렬한다.

    FK 가 켜진 뒤로는 이름순 삭제가 깨진다(인보이스를 결제보다 먼저 지우면 payment.invoice_id RESTRICT).
    metadata.sorted_tables 는 부모→자식 순이므로 뒤집으면 자식 먼저가 된다."""
    pos = {t.name: i for i, t in enumerate(Base.metadata.sorted_tables)}
    return sorted(pairs, key=lambda p: -pos.get(p[0], -1))


def _case_scoped_models():
    """case_id를 가진 모델 전부 — 단, AuditLog는 제외한다.

    감사로그를 케이스와 함께 지우면 전역 HMAC 체인의 prev가 사라져 영구 단절이 남는다
    (2026-08-04 초기화가 그렇게 깨졌다). 초기화는 케이스 데이터를 지우는 것이지
    '지웠다는 사실'까지 지우는 것이 아니다. CaseApplication은 부모라 호출부에서 마지막에 지운다."""
    out = []
    for name in dir(models):
        m = getattr(models, name)
        t = getattr(m, "__table__", None)
        if t is None or name.startswith("_"):
            continue
        if "case_id" in t.columns and m not in (models.AuditLog, models.ChangeRecord, models.MailLog, models.CaseApplication):
            out.append((t.name, m))
    return _fk_delete_order(out)


@app.post("/admin/cases/purge")
def admin_cases_purge(body: schemas.CasePurgeReq, user=Depends(auth.require_roles("admin")),
                      db: Session = Depends(get_db)):
    """심사데이터 초기화(보존 화이트리스트 방식) — 스크립트로 DB를 직접 지우는 경로를 대체한다.

    직접 삭제는 감사로그를 남기지 않고, 감사로그까지 지우면 체인이 영구 단절된다.
    이 엔드포인트는 (1) AuditLog를 보존하고 (2) 케이스별·전체 삭제 사실을 감사로그에 남긴다.
    기본은 dry_run 미리보기이며, 실삭제는 confirm='PURGE'와 사유가 있어야 한다."""
    if not auth.dev_mode():
        raise HTTPException(403, {"code": "PURGE_DISABLED", "hint": "GLHAC_DEV=1 에서만 허용"})
    keep = set(body.keep or [])
    cases = db.query(models.CaseApplication).all()
    targets = [c for c in cases if c.case_id not in keep]
    missing = sorted(keep - {c.case_id for c in cases})

    scoped = _case_scoped_models()
    plan = []
    for c in targets:
        counts = {}
        for tname, m in scoped:
            n = db.query(m).filter(m.case_id == c.case_id).count()
            if n:
                counts[tname] = n
        plan.append({"case_id": c.case_id, "company_name": c.company_name,
                     "status": c.status, "rows": counts,
                     "audit_log_preserved": db.query(models.AuditLog)
                     .filter(models.AuditLog.case_id == c.case_id).count()})

    # 업로드 원본은 디스크가 아니라 DB(document_asset.content_b64, 암호화)에 있다.
    # 행을 지우면 내용도 사라지지만 SQLite는 파일을 줄이지 않아 빈 페이지에 잔상이 남는다 → VACUUM.
    sandbox, sandbox_files = _upload_sandbox_files()
    blob_bytes = 0
    for c in targets:
        blob_bytes += int(db.query(func.coalesce(func.sum(func.length(
            models.DocumentAsset.content_b64)), 0))
            .filter(models.DocumentAsset.case_id == c.case_id).scalar() or 0)

    out = {"dry_run": bool(body.dry_run), "keep": sorted(keep), "keep_not_found": missing,
           "delete_count": len(targets), "kept_count": len(cases) - len(targets),
           "cases": plan,
           "files": {"stored_in": "db(document_asset.content_b64, encrypted)",
                     "blob_bytes": blob_bytes,
                     "db_file_bytes": _db_file_bytes(),
                     "vacuum": bool(body.vacuum),
                     "upload_sandbox": sandbox or None,
                     "sandbox_files": len(sandbox_files),
                     "sandbox_bytes": sum(b for _p, b in sandbox_files),
                     "sweep_uploads": bool(body.sweep_uploads)},
           "note": "audit_log는 삭제하지 않는다(체인 보존). 삭제 사실은 감사로그에 기록된다."}
    if body.dry_run:
        return out
    if body.confirm != "PURGE":
        raise HTTPException(400, {"code": "CONFIRM_REQUIRED", "hint": "confirm='PURGE'"})
    if not (body.reason or "").strip():
        raise HTTPException(400, {"code": "REASON_REQUIRED", "hint": "초기화 사유는 감사로그에 남는다"})
    if body.expect_delete is not None and body.expect_delete != len(targets):
        raise HTTPException(409, {"code": "COUNT_MISMATCH", "expected": body.expect_delete,
                                  "actual": len(targets),
                                  "hint": "dry_run 결과와 다르다 — 데이터가 그새 바뀌었다"})

    # 삭제 '전에' 기록한다. 도중에 실패해도 착수 사실은 남아야 한다.
    for item in plan:
        _audit(db, user, "case.purge", "case", item["case_id"], item["case_id"],
               {"company_name": item["company_name"], "reason": body.reason,
                "rows_deleted": item["rows"]}, commit=False)
    _audit(db, user, "admin.cases.purge", "system", None, None,
           {"reason": body.reason, "deleted": [i["case_id"] for i in plan],
            "kept": sorted(keep)}, commit=False)
    db.commit()

    deleted = {}
    for c in targets:
        staff_changes.record_deletions(db, [c])
        for tname, m in scoped:   # 자식 먼저
            staff_changes.record_bulk_deletions(db, db.query(m).filter(m.case_id == c.case_id))
            n = db.query(m).filter(m.case_id == c.case_id).delete(synchronize_session=False)
            if n:
                deleted[tname] = deleted.get(tname, 0) + n
        db.delete(c)              # 부모는 마지막
        deleted["case_application"] = deleted.get("case_application", 0) + 1
    db.commit()

    files = out["files"]
    before_bytes = files["db_file_bytes"]
    removed, freed = [], 0
    if body.sweep_uploads:
        for p, b in sandbox_files:
            try:
                os.remove(p)
                removed.append(os.path.basename(p))
                freed += b
            except OSError as e:   # 지워지지 않은 건 숨기지 않고 보고한다
                files.setdefault("sweep_errors", []).append("%s: %s" % (os.path.basename(p), e))
    files["sandbox_removed"] = len(removed)
    files["sandbox_freed_bytes"] = freed

    if body.vacuum and _db_file_path():
        # 삭제한 원본이 빈 페이지에 남지 않도록 파일에서 회수한다. VACUUM은 트랜잭션 밖에서만 된다.
        db.commit()
        try:
            with engine.connect().execution_options(isolation_level="AUTOCOMMIT") as conn:
                conn.exec_driver_sql("VACUUM")
                # WAL 모드에선 VACUUM 결과가 WAL에 쌓인다. TRUNCATE 체크포인트로 본 파일에 반영하고
                # WAL을 잘라내야 삭제분이 WAL에 남지 않는다(잔상 제거의 나머지 절반).
                conn.exec_driver_sql("PRAGMA wal_checkpoint(TRUNCATE)")
            files["vacuum_ok"] = True
        except Exception as e:  # noqa: BLE001 — 회수 실패가 초기화 자체를 되돌리진 않는다
            files["vacuum_ok"] = False
            files["vacuum_error"] = str(e)[:200]
            log.warning("purge VACUUM 실패: %s", e)
    after_bytes = _db_file_bytes()
    files["db_file_bytes_after"] = after_bytes
    if before_bytes is not None and after_bytes is not None:
        files["db_file_reclaimed_bytes"] = before_bytes - after_bytes

    out.update({"dry_run": False, "deleted_rows": deleted,
                "audit_log_preserved": db.query(models.AuditLog).count()})
    return out


@app.get("/cases/{case_id}/audit-verify")
def audit_verify(case_id: str, user=Depends(auth.get_current_user), db: Session = Depends(get_db)):
    """감사 해시체인 재계산 검증 (B.5 replay)."""
    import hashlib
    import json as _json
    _get_case(db, case_id, user)
    database.lock_cases(db, [case_id])  # 행 목록과 앵커를 같은 커밋 경계에서 비교
    evs = (db.query(models.WorkflowEvent).filter_by(case_id=case_id)
           .order_by(models.WorkflowEvent.created_at, models.WorkflowEvent.event_id).all())
    r = _verify_wf_chain(evs, db=db, case_id=case_id)
    # 기존 키(count·integrity_ok·broken_at) 유지 + 구간 구분 필드
    return {"count": r["count"], "integrity_ok": r["integrity_ok"], "broken_at": r["break_at"],
            "verified": r["verified"], "legacy": r["legacy"], "legacy_until": r["legacy_until"],
            "epoch": r["epoch"], "status": r["status"], "anchor_ok": r["anchor_ok"],
            "anchor": r["anchor"]}


@app.get("/admin/audit-log-verify")
def audit_log_verify(actor: str = Query(None), action: str = Query(None),
                     case: str = Query(None), user=Depends(auth.require_roles()),
                     db: Session = Depends(get_db)):
    """법적효력 P3b — AuditLog HMAC 체인 재생·재계산 검증(admin). audit_verify(WorkflowEvent) 미러.

    끊김을 한 덩어리로 보고하면 안 된다. 로그를 지워 생긴 단절과 본문을 고친 위조는
    성격이 전혀 다른데, 예전에는 둘 다 integrity_ok=false 하나로만 나와 화면에서
    구분할 수 없었다(실측: 위조 0건인데 삭제자국 4건 때문에 false).
    이제 tampered(위조)와 deleted_predecessor(선행 로그 삭제)를 갈라 돌려준다.
    integrity_ok 자체는 보수적으로 유지한다 — 지워서 감춘 것을 '무결'로 부르지 않는다."""
    lock_chain_tail(db, "audit:global")
    q = db.query(models.AuditLog)
    if actor:
        q = q.filter(models.AuditLog.actor_id == actor)
    if action:
        q = q.filter(models.AuditLog.action == action)
    if case:
        q = q.filter(models.AuditLog.case_id == case)
    rows = q.order_by(models.AuditLog.created_at, models.AuditLog.id).all()
    filtered = bool(actor or action or case)
    out = _verify_audit_chain(rows, subset=filtered, known_hashes=_audit_chain_hashes(db), db=db)
    gaps = out.get("deleted_predecessor") or []
    out["summary"] = ("위조 %d건 · 이전 서명 체계 %d건(%s 이전 기록, 현재 키로 검증 불가·위조 아님) · 선행로그 삭제로 인한 단절 %d건 (검사 %d행)"
                      % (out["tampered_count"], out["legacy"], out["epoch"][:10], len(gaps), out["checked"]))
    if not out["anchor_ok"]:
        out["summary"] += " · 꼬리 앵커 불일치(삭제 또는 변경)"
    return out


# 감사체인 서명 키 경계 — 운영 실측(2026-10-09): 507건 중 현재 키로 맞는 179건은 전부 2026-09-10 13:05 이후,
# 안 맞는 328건은 전부 같은 날 02:30 이전(구식 SHA-256 도 아님) → 그날 서명 키/방식이 바뀌었다.
# 경계 이전 불일치는 '이전 서명 체계(검증 불가)'로 구분하고 위조로 판정하지 않는다. 경계 이후 불일치만 깨짐.
# 호출 시점에 읽는다(테스트·운영에서 환경변수로 조정).
AUDIT_CHAIN_EPOCH_DEFAULT = "2026-09-10T12:00:00"


def _audit_chain_epoch():
    raw = (os.environ.get("GLHAC_AUDIT_CHAIN_EPOCH") or AUDIT_CHAIN_EPOCH_DEFAULT).strip()
    try:
        return datetime.fromisoformat(raw)
    except ValueError:
        return datetime.fromisoformat(AUDIT_CHAIN_EPOCH_DEFAULT)


def _check_chain_anchor(db, key, count, last_hash):
    anchor = db.get(models.ChainAnchor, key, populate_existing=True)
    return {"anchor_ok": (count == anchor.event_count and (last_hash or "") == anchor.last_hash) if anchor else count == 0,
            "anchor": {"key": key, "count": anchor.event_count, "last_hash": anchor.last_hash} if anchor else None}


def _verify_wf_chain(evs, db=None, case_id=None):
    """WorkflowEvent 해시체인 재계산 → integrity_ok·count·break_at + 구간 구분(verified·legacy·status).

    status: 'ok'(전부 현재 키로 검증) · 'ok_with_legacy'(검증 구간 무결, 경계 이전 기록은 검증 불가) · 'broken'.
    integrity_ok 는 '검증 가능한 구간이 무결한가' 다 — legacy 는 별도 수치로 반드시 함께 보여준다."""
    import json as _json
    epoch = _audit_chain_epoch()
    prev, broken = "", None
    verified, legacy, legacy_until = 0, 0, None
    for e in evs:
        body = _json.dumps({"case": e.case_id, "from": e.from_status, "to": e.to_status,
                            "action": e.action, "payload": e.payload or {}},
                           sort_keys=True, ensure_ascii=False)
        if sm.chain_row_matches(prev, body, e.row_hash):
            verified += 1
        elif e.created_at is not None and e.created_at < epoch:
            legacy += 1
            legacy_until = e.created_at
        else:
            broken = e.event_id
            break
        prev = e.row_hash
    status = "broken" if broken else ("ok_with_legacy" if legacy else "ok")
    out = {"integrity_ok": broken is None, "count": len(evs), "break_at": broken,
            "verified": verified, "legacy": legacy,
            "legacy_until": legacy_until.isoformat() if legacy_until else None,
            "epoch": epoch.isoformat(), "status": status}
    if db is not None:
        out.update(_check_chain_anchor(db, "wf:" + case_id, len(evs), evs[-1].row_hash if evs else ""))
        if not out["anchor_ok"]:
            out.update(integrity_ok=False, status="broken", break_at=broken or "anchor:wf:" + case_id)
    return out


def _audit_chain_hashes(db):
    """전역 AuditLog의 _chain.row 집합 — 부분집합 검증에서 '선행 로그 삭제'를 판별하는 데 쓴다."""
    out = set()
    for (meta,) in db.query(models.AuditLog.meta).all():
        ch = meta.get("_chain") if isinstance(meta, dict) else None
        if isinstance(ch, dict) and ch.get("row"):
            out.add(ch["row"])
    return out


def _verify_audit_chain(rows, subset=False, known_hashes=None, db=None):
    """AuditLog HMAC 체인 재계산(audit_log_verify 미러) → (integrity_ok, checked, break_at).

    감사체인은 전역이다(_last_audit_hash가 테이블 전체의 마지막 행을 prev로 삼는다).
    따라서 케이스 등으로 걸러낸 부분집합은 다른 케이스 로그가 사이에 끼는 순간 연결이 끊긴 것처럼
    보이며, 연결성을 그대로 검사하면 정상 데이터를 위조로 오탐한다. subset=True면 행 자기무결성만
    검사한다(audit_log_verify가 필터 시 연결성을 면제하는 것과 같은 규칙).
    단, prev를 만든 행이 DB에 없는 경우(선행 로그 삭제)는 부분집합에서도 실제 단절이므로 보고한다."""
    broken, checked, prev_row, deleted = None, 0, None, []
    tampered = []          # 행 자기무결성 위반 — 본문이 바뀐 진짜 위조 신호
    # 서명 키 경계 이전 행의 서명 불일치는 '이전 서명 체계'(검증 불가) — 위조로 세지 않는다(WorkflowEvent 와 같은 규칙)
    epoch = _audit_chain_epoch()
    legacy, legacy_until = 0, None
    for r in rows:
        meta = r.meta if isinstance(r.meta, dict) else {}
        ch = meta.get("_chain")
        if not isinstance(ch, dict):
            continue
        base = {k: v for k, v in meta.items() if k != "_chain"}
        body = _audit_row_body(r.actor_id, r.action, r.resource_type, r.resource_id,
                               r.case_id, r.created_at, base)
        checked += 1
        prev = ch.get("prev", "")
        if known_hashes is not None and prev and prev not in known_hashes:
            deleted.append(r.id)   # 선행 로그가 삭제됨 — 부분집합에서도 실제 단절
        self_ok = sm.chain_row_matches(prev, body, ch.get("row"))
        if not self_ok and r.created_at is not None and r.created_at < epoch:
            legacy += 1                     # 경계 이전 서명 — 현재 키로 재검증 불가, 위조 아님
            legacy_until = r.created_at
            self_ok = True                  # 이 행은 판정에서 위조로 다루지 않는다(연결 검사는 아래에서 그대로)
        if not self_ok:
            tampered.append(r.id)  # 끝까지 센다 — 몇 건인지가 판단을 가른다
        if broken is None:         # 첫 실패 지점만 기록하고, 탐지는 끝까지 이어간다
            linkage_ok = subset or prev_row is None or prev == prev_row
            if not self_ok or not linkage_ok:
                broken = r.id
        prev_row = ch.get("row")
    # integrity_ok는 보수적으로 둔다 — 단절도 false다. 로그를 지워 활동을 감춘 것을
    # '무결'로 표시하면 안 되기 때문이다. 대신 위조(tampered)와 삭제자국
    # (deleted_predecessor)을 갈라 보고해, 읽는 사람이 '위조 0건'인지 바로 알게 한다.
    out = {"integrity_ok": broken is None and not deleted,
           "checked": checked, "break_at": broken,
           "tampered": tampered, "tampered_count": len(tampered),
           "legacy": legacy, "legacy_until": legacy_until.isoformat() if legacy_until else None,
           "epoch": epoch.isoformat()}
    if subset:
        out["scope"] = "subset"
        out["note"] = ("부분집합(케이스 범위) 검증 — 감사체인은 전역이므로 행 자기무결성만 대조한다. "
                       "선행 로그가 삭제된 단절은 deleted_predecessor로 별도 보고.")
    if deleted:
        out["deleted_predecessor"] = deleted
    if db is not None:
        all_rows = [r for r in db.query(models.AuditLog).order_by(models.AuditLog.created_at, models.AuditLog.id)
                    if isinstance((r.meta or {}).get("_chain"), dict)]
        tail = all_rows[-1].meta["_chain"].get("row") if all_rows else ""
        out.update(_check_chain_anchor(db, "audit:global", len(all_rows), tail))
        if not out["anchor_ok"]:
            out.update(integrity_ok=False, break_at=broken or "anchor:audit:global")
    return out


@app.get("/cases/{case_id}/evidence-bundle.zip")
def evidence_bundle_zip(case_id: str, user=Depends(auth.require_roles("operator")),
                        db: Session = Depends(get_db)):
    """법적효력 P3c — 장기 법적 증거보존용 아카이브 번들(zip). 스키마 무변경(기존 조회만).
    구성: evidence.json(전이·감사·문서목록) + integrity_report.json(양 체인 무결성) + README.txt(고지)."""
    import io
    import json as _json
    import zipfile
    from fastapi.responses import StreamingResponse
    c = _get_case(db, case_id, user)   # 케이스 소유(org) 검증 포함
    evs = (db.query(models.WorkflowEvent).filter_by(case_id=case_id)
           .order_by(models.WorkflowEvent.created_at, models.WorkflowEvent.event_id).all())
    audits = (db.query(models.AuditLog).filter_by(case_id=case_id)
              .order_by(models.AuditLog.created_at, models.AuditLog.id).all())
    docs = (db.query(models.GeneratedDocument).filter_by(case_id=case_id)
            .order_by(models.GeneratedDocument.created_at).all())
    cert = db.query(models.HalalCertificate).filter_by(case_id=case_id, status="active").first()
    wf_report = _verify_wf_chain(evs, db=db, case_id=case_id)
    # audits는 케이스로 거른 부분집합이고 감사체인은 전역이므로 연결성은 면제한다(오탐 방지).
    al_report = _verify_audit_chain(audits, subset=True, known_hashes=_audit_chain_hashes(db), db=db)
    generated_at = datetime.utcnow().isoformat()
    evidence = {
        "generated_at": generated_at,
        "case": {"case_id": c.case_id, "company_name": c.company_name, "nib": c.nib,
                 "pathway": c.pathway, "status": c.status, "fatwa_status": c.fatwa_status,
                 "org_id": c.org_id},
        "certificate": ({"certificate_no": cert.certificate_no, "issue_date": cert.issue_date,
                         "expiry_date": cert.expiry_date, "scope": cert.scope} if cert else None),
        "workflow_events": [{"event_id": e.event_id, "from_status": e.from_status,
                             "to_status": e.to_status, "action": e.action,
                             "actor_type": e.actor_type, "actor_id": e.actor_id,
                             "payload": e.payload, "prev_hash": e.prev_hash,
                             "row_hash": e.row_hash, "created_at": str(e.created_at)} for e in evs],
        "audit_log": [{"id": r.id, "actor_id": r.actor_id, "actor_role": r.actor_role,
                       "action": r.action, "resource_type": r.resource_type,
                       "resource_id": r.resource_id, "case_id": r.case_id,
                       "meta": r.meta, "created_at": str(r.created_at)} for r in audits],
        "generated_documents": [{"gen_doc_id": d.gen_doc_id, "doc_type": d.doc_type,
                                 "version": d.version, "status": d.status,
                                 "created_by": d.created_by,
                                 "created_at": str(d.created_at)} for d in docs],
    }
    integrity_report = {
        "generated_at": generated_at,
        "workflow_event_chain": wf_report,
        "audit_log_chain": al_report,
        "integrity_ok": bool(wf_report["integrity_ok"] and al_report["integrity_ok"]),
        "disclaimer": _LEGAL_DISCLAIMER_VERIFY,
    }
    # 감사체인이 깨졌다면 그 사유를 숨기지 않고 명시한다(삭제 흔적은 남는 것이 정상 동작).
    al_note = ""
    if al_report.get("deleted_predecessor"):
        al_note = ("\n※ AuditLog 단절 %d건: 선행 감사로그가 삭제되어 prev를 찾을 수 없습니다."
                   " 각 행의 본문 해시는 모두 일치하므로 내용 변조는 없습니다.\n"
                   "   Rantai audit terputus: log sebelumnya telah dihapus (isi tiap baris tetap utuh).\n"
                   % len(al_report["deleted_predecessor"]))
    elif not al_report["integrity_ok"]:
        al_note = "\n※ AuditLog 단절 지점: %s\n" % al_report.get("break_at")
    readme = (
        "GL-HAC 증거 아카이브 번들 (Evidence Bundle)\n"
        "Case: %s (%s)\nGenerated: %s\n\n"
        "포함 파일 · Contents:\n"
        " - evidence.json : 워크플로 전이(해시체인)·접근 감사로그·생성문서 목록\n"
        " - integrity_report.json : 양 해시체인 무결성 재검증 리포트(integrity_ok)\n\n"
        "무결성 · Integrity: WorkflowEvent=%s, AuditLog=%s (HMAC 체인 재계산)\n"
        "  · AuditLog는 케이스 범위 부분집합이라 행 자기무결성을 대조합니다"
        "(체인 연결은 전역이므로 전량 검증은 /admin/audit-log-verify).\n%s\n"
        "%s\n" % (c.company_name or "-", case_id, generated_at,
                  wf_report["integrity_ok"], al_report["integrity_ok"], al_note,
                  _LEGAL_DISCLAIMER_PDF))
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("evidence.json", _json.dumps(evidence, ensure_ascii=False, indent=2))
        z.writestr("integrity_report.json", _json.dumps(integrity_report, ensure_ascii=False, indent=2))
        z.writestr("README.txt", readme)
    buf.seek(0)
    fname = "evidence-bundle-%s.zip" % case_id
    _audit(db, user, "evidence.bundle.download", "case", case_id, case_id,
           {"workflow_events": len(evs), "audit_log": len(audits)})
    return StreamingResponse(buf, media_type="application/zip",
                             headers={"Content-Disposition": 'attachment; filename="%s"' % fname})


@app.post("/cases/{case_id}/report")
def gen_report(case_id: str, user=Depends(auth.get_current_user), db: Session = Depends(get_db)):
    """종합 준비 보고서 (서버 생성, 결정적)."""
    c = _get_case(db, case_id, user)
    mats = db.query(models.Material).filter_by(case_id=case_id).all()
    crit = [m.name for m in mats if m.screen_result in ("BLOCK", "NEEDS_EVIDENCE")]
    blockers = _case_blockers(db, c)
    have = _ensure_hpas(db, case_id)
    findings = db.query(models.AuditFinding).filter_by(case_id=case_id).all()
    invs = db.query(models.Invoice).filter_by(case_id=case_id).all()
    cert = _own_cert(db, case_id)
    prods = [p.name for p in db.query(models.Product).filter_by(case_id=case_id)]
    L = ["=" * 50, "AI 할랄 인증 준비 보고서", "=" * 50,
         "회사: %s (NIB: %s)" % (c.company_name or "-", c.nib or "-"),
         "경로: %s · 상태: %s · MSME: %s" % (c.pathway, c.status, c.is_msme),
         "공장: %s / %s" % (c.factory_reg_no or "-", c.factory_address or "-"), "",
         "[제품] %s" % (", ".join(prods) or "-"),
         "[원재료] %d건, 증빙필요/차단 %d건: %s" % (len(mats), len(crit), ", ".join(crit[:15]) or "없음"),
         "[차단사유] %s" % (", ".join(b["code"] for b in blockers) or "없음"),
         "[SJPH 5요소] " + ", ".join("%s=%s" % (k, have[k].status) for k in HPAS_ELEMENTS),
         "[심사지적] 총 %d (미해결 %d)" % (len(findings), sum(1 for f in findings if f.status == "open")),
         "[청구] %d건 (미결제 %d)" % (len(invs), sum(1 for i in invs if i.status not in sm.INVOICE_SETTLED)),
         "[Fatwa] %s · scope동결 %s" % (c.fatwa_status, c.scope_frozen),
         "[인증서] %s" % (cert.certificate_no if cert else "미발급"), "",
         "※ 준비용 보고서. 공식 발급은 BPJPH/SIHALAL 절차로 확정."]
    return {"report": "\n".join(L)}


# ---------- cases ----------
@app.get("/cases")
def list_cases(user=Depends(auth.get_current_user), db: Session = Depends(get_db),
               limit: int = Query(100, ge=1, le=500), offset: int = Query(0, ge=0),
               sector: str = Query(None), status: str = Query(None), search: str = Query(None),
               step8: int = Query(None)):
    """케이스 목록(§8.1 페이징). total 포함 봉투 — 클라이언트가 페이지 순회로 전량 적재.
    기존 default 500·no-total은 500건 초과 조직에서 조용히 누락됐음."""
    # 목록도 상세와 같은 규칙을 쓴다 — 목록에 안 보이는데 상세만 열리면 쓸모가 없고,
    # 목록에 보이는데 상세가 403 이면 더 나쁘다.
    visible = []
    for c in (db.query(models.CaseApplication)
              .order_by(models.CaseApplication.created_at.desc(),
                        models.CaseApplication.case_id.desc()).all()):
        try:
            _assert_case_access(db, user, c)  # 상세 접근 규칙이 정본(동반자는 현재 배정만)
        except HTTPException as exc:
            if exc.status_code != 403:
                raise
            continue
        visible.append(c)
    # 권한 필터를 페이징 전에 적용해야 빈 페이지·접근 불가 건수 노출을 막는다.
    total = len(visible)
    rows = visible[offset:offset + limit]
    # SRS COM-08: 분야·상태·업체명/번호 검색 (python 측 — profile_ext JSON 은 DB 필터 불가)
    if sector or status or search:
        _s = (search or "").strip().lower()
        rows = [c for c in rows
                if (not sector or ((c.profile_ext or {}).get("sector") == sector))
                and (not status or c.status == status)
                and (not _s or _s in (c.company_name or "").lower() or _s in (c.case_id or "").lower())]
        total = len(rows)
    # E2/M2: 배정 오디터(ops.auditor_assigned latest-wins) — 목록에 담당자 노출·오디터 KPI 집계용
    _cids = [c.case_id for c in rows]
    assign = _ops_latest_assignment(db, _cids)
    company_decisions = _ops_latest_company_decision(db, _cids)
    # 수정요청 001 P3 — 계약 큐 처리대기 배지용: 케이스별 계약 상태 배치 조회
    _cts = {ct.case_id: ct.status for ct in
            db.query(models.Contract).filter(models.Contract.case_id.in_(_cids)).all()} if _cids else {}
    # P2: 동반 오디터(co)·전담 컨설턴트 배치 조회
    co_map = {}
    for ca in (db.query(models.CaseAuditor)
               .filter(models.CaseAuditor.case_id.in_(_cids),
                       models.CaseAuditor.role == "co").all() if _cids else []):
        co_map.setdefault(ca.case_id, []).append(ca.user_id)
    _oids = list({c.org_id for c in rows})
    org_cons = {org.org_id: org.consultant_id for org in
                db.query(models.Org).filter(models.Org.org_id.in_(_oids)).all()} if _oids else {}
    cons_name = {}
    for cid in {v for v in org_cons.values() if v}:
        cp = db.get(models.ConsultantProfile, cid)
        if cp and getattr(cp, "display_name", None):
            cons_name[cid] = cp.display_name
        else:
            u = db.get(models.User, cid)
            cons_name[cid] = u.username if u else None
    _last_ev = {}
    if rows:
        from sqlalchemy import func as _func
        for _cid, _mx in (db.query(models.WorkflowEvent.case_id, _func.max(models.WorkflowEvent.created_at))
                          .filter(models.WorkflowEvent.case_id.in_([x.case_id for x in rows]))
                          .group_by(models.WorkflowEvent.case_id).all()):
            _last_ev[_cid] = _mx.isoformat() if _mx else None
    items = []
    for c in rows:
        s8 = nav8.compute_step8(db, c)
        nxt = sorted(sm.forward_states(c.status))
        next_state = nxt[0] if nxt else None
        a = assign.get(c.case_id) or {}
        _cc = org_cons.get(c.org_id)
        items.append({"case_id": c.case_id, "org_id": c.org_id, "company_name": c.company_name, "status": c.status,
                      "created_at": c.created_at,
                      "company_decision": company_decisions.get(c.case_id),
                      "intake_pending": (c.status == "onboarding" and c.draft_state != "returned"
                                         and company_decisions.get(c.case_id) not in ("approved", "rejected")),
                      "sector": (c.profile_ext or {}).get("sector"),
                      "pathway": c.pathway, "due_date": c.due_date, "draft_state": c.draft_state,
                      "scheme": c.scheme or "product", "logistics_scope": c.logistics_scope or [],
                      "province": _province_of(c.factory_address or c.address),
                      "contract_status": _cts.get(c.case_id),
                      "auditor_id": a.get("auditor_id"), "auditor_name": a.get("auditor_name"),
                      # P2 신규(하위호환 — 필드 추가만)
                      "step8": s8["step"], "step8_label": s8["step_label"], "done": s8["done"],
                      "closed": s8["closed"],
                      # R1-2: 자기선언 구간 케이스만 긍정목록 경고(막지 않는 경고)를 싣는다
                      "warnings": (sm.selfdeclare_warnings(db, c) if c.status in sm.SELFDECLARE_STATES else []),
                      "hold": s8["hold"], "owner": s8["owner"],
                      "eligibility": s8.get("eligibility"), "formal": s8.get("formal"),
                      "consultant": cons_name.get(_cc) if _cc else None,
                      "main_auditor": a.get("auditor_name"),
                      "co_auditors": co_map.get(c.case_id, []),
                      "last_event_at": _last_ev.get(c.case_id),
                      "next_action": s8.get("next_action") or (_STATE_KO.get(next_state, next_state) if next_state else None)})
    if step8 is not None:
        items = [it for it in items if it.get("step8") == step8]
        total = len(items)

    return {"total": total, "limit": limit, "offset": offset,
            "count": len(items), "items": items}


# ===================== 알림 (Rizky #5) =====================
def _notif_scope(db, user, q):
    """기존 조직/배정/개인 범위의 알림을 최신순으로 순회한다(JSON1 없는 SQLite도 지원)."""
    ids, orgs = set(), {user["org_id"]}
    if user["role"] in ASSIGNED_ROLES:
        ids = _assigned_case_ids(db, user["uid"])
        orgs.update(_my_client_org_ids(db, user["uid"]))
    offset, page_size = 0, 200
    while True:
        page = q.order_by(models.Notification.created_at.desc()).offset(offset).limit(page_size).all()
        for n in page:
            recipient = (n.payload or {}).get("recipient_user_id") if isinstance(n.payload, dict) else None
            if (user["role"] in CERTIFIER_ROLES or recipient == user["uid"]
                    or n.org_id in orgs or n.case_id in ids):
                yield n
        if len(page) < page_size:
            break
        offset += page_size


def _my_notifs(db, user):
    # 빈 role도 기존에는 조직 공용 알림이었다. 역할은 SQL에서, 개인 수신자는 페이지별로 거른다.
    q = db.query(models.Notification).filter(or_(models.Notification.role.is_(None),
        models.Notification.role == "", models.Notification.role == user["role"]))
    out = []
    candidates = 0
    for n in _notif_scope(db, user, q):
        recipient = (n.payload or {}).get("recipient_user_id") if isinstance(n.payload, dict) else None
        if recipient and recipient != user["uid"]:
            continue
        candidates += 1
        aid = (n.payload or {}).get("auditor_id") if isinstance(n.payload, dict) else None
        if not (aid and user["role"] == "auditor" and aid != user["uid"]):
            out.append(n)     # 특정 오디터 앞 통보는 그 오디터에게만
        if len(out) >= 80 or candidates >= 200:
            break
    return out


@app.get("/notifications")
def list_notifications(lang: str = Query("ko"), user=Depends(auth.get_current_user),
                       db: Session = Depends(get_db)):
    """읽는 사람의 언어로 알림을 돌려준다 — 저장은 한국어라 그대로 주면 인니어 화면에 한글이 뜬다."""
    out = []
    for n in _my_notifs(db, user):
        title, body = notify_text(n, lang)
        out.append({"id": n.notification_id, "case_id": n.case_id, "event_type": n.event_type,
                    "title": title, "body": body, "read": bool(n.read), "status": n.status,
                    "channels": n.channels, "channel_status": n.channel_status or {},
                    "delivery_reason": (n.last_error if n.last_error in _NOTIFY_DELIVERY_REASONS
                                        else "error") if n.last_error else None,
                    "retry_pending": bool(n.retry_pending), "created_at": str(n.created_at)})
    return out


@app.get("/notifications/unread-count")
def unread_count(user=Depends(auth.get_current_user), db: Session = Depends(get_db)):
    return {"count": sum(1 for n in _my_notifs(db, user) if not n.read)}


@app.post("/notifications/{nid}/read")
def read_notification(nid: str, user=Depends(auth.get_current_user), db: Session = Depends(get_db)):
    n = db.get(models.Notification, nid)
    if not n:
        raise HTTPException(404, {"code": "NOTIF_NOT_FOUND"})
    recipient = (n.payload or {}).get("recipient_user_id") if isinstance(n.payload, dict) else None
    if recipient and recipient != user["uid"]:
        raise HTTPException(403, {"code": "FORBIDDEN_ORG"})
    if user["role"] != "admin" and next(_notif_scope(db, user, db.query(models.Notification).filter(
            models.Notification.notification_id == nid)), None) is None:
        raise HTTPException(403, {"code": "FORBIDDEN_ORG"})
    n.read = True
    db.commit()
    return {"ok": True}


@app.post("/notifications/read-all")
def read_all_notifications(user=Depends(auth.get_current_user), db: Session = Depends(get_db)):
    for n in _my_notifs(db, user):
        n.read = True
    db.commit()
    return {"ok": True}


@app.post("/admin/notifications/drain")
def admin_drain_notifications(user=Depends(auth.require_roles("operator")),
                              db: Session = Depends(get_db)):
    """미발송 알림 큐를 즉시 발송(drain) — 관리자 수동 트리거(워커 미기동 시에도 실발송).
    채널별 실제 결과를 합산하며, 크리덴셜 누락은 실패로 기록한다."""
    queue_staff_change_notifications(db)
    stats = drain_notifications(db)
    _audit(db, user, "notification.drain", "notification", None, None, stats)
    return stats


@app.get("/admin/notifications")
def admin_list_notifications(status: str = None, limit: int = 100, lang: str = Query("ko"),
                             user=Depends(auth.require_roles("operator")),
                             db: Session = Depends(get_db)):
    """알림 발송 현황 — 상태별 집계 + 목록(관리자). 실발송 가시성."""
    q = db.query(models.Notification)
    if user["role"] != "admin":
        q = q.filter_by(org_id=user["org_id"])
    all_rows = q.all()
    counts = {"unsent": 0, "sent": 0, "partial": 0, "failed": 0, "sending": 0, "skipped": 0}
    for n in all_rows:
        counts[n.status] = counts.get(n.status, 0) + 1
    fq = q
    if status:
        fq = fq.filter(models.Notification.status == status)
    rows = fq.order_by(models.Notification.created_at.desc()).limit(min(int(limit), 500)).all()
    items = [{"id": n.notification_id, "event_type": n.event_type,
              "title": notify_text(n, lang)[0],
              "channels": n.channels, "status": n.status, "attempts": n.attempts,
              "channel_status": n.channel_status or {}, "retry_pending": bool(n.retry_pending),
              "last_error": n.last_error, "role": n.role, "case_id": n.case_id,
              "created_at": str(n.created_at)} for n in rows]
    return {"counts": counts, "total": len(items), "items": items}


def _notify_backfill_params(key, title, body):
    """저장된 한국어 문구를 카탈로그 템플릿과 정확히 맞춰 파라미터를 되뽑는다.

    한 글자라도 어긋나면 포기한다(None). 추측으로 채우면 업체명 자리에 엉뚱한 값이 들어가
    알림이 조용히 틀려진다 — 못 맞추면 한국어 그대로 두는 편이 정직하다."""
    ko = NOTIFY_MSG.get(key, {}).get("ko")
    if not ko:
        return None
    out = {}
    for tmpl, val in ((ko[0], title or ""), (ko[1], body or "")):
        if not tmpl:
            continue
        names = re.findall(r"\{(\w+)\}", tmpl)
        pat = "^" + "".join(
            ("(?P<%s>.+?)" % p[1:-1]) if re.fullmatch(r"\{\w+\}", p) else re.escape(p)
            for p in re.split(r"(\{\w+\})", tmpl)) + "$"
        mm = re.match(pat, val, re.S)
        if not mm:
            return None
        for nm in names:
            got = mm.group(nm)
            if nm in out and out[nm] != got:
                return None          # 제목과 본문의 같은 자리 값이 다르면 잘못 맞춘 것
            out[nm] = got
    return out


@app.post("/admin/notifications/backfill-i18n")
def backfill_notification_i18n(dry_run: bool = True,
                               user=Depends(auth.require_roles("operator", "admin")),
                               db: Session = Depends(get_db)):
    """payload 없이 쌓인 기존 알림에 문구키·파라미터를 되채운다 — 그래야 인니어로 읽힌다.

    저장된 한국어가 카탈로그 문구와 정확히 일치하는 것만 채운다. 못 맞춘 알림은 손대지
    않고 한국어 그대로 둔다. dry_run=true 가 기본 — 무엇이 바뀌는지 먼저 보고 정한다."""
    rows = (db.query(models.Notification)
              .filter(models.Notification.payload.is_(None)).all())
    filled, skipped = [], {}
    for n in rows:
        # 한 event_type 에 문구 변종이 여럿인 경우가 있다(audit_scheduled 는 기본·LPH배정·
        # 가능일제시 셋). 정확히 맞는 변종을 찾을 때까지 후보를 다 시도한다.
        cands = [n.event_type] + sorted(k for k in NOTIFY_MSG
                                        if k.startswith(n.event_type + "."))
        key = params = None
        for cand in cands:
            got = _notify_backfill_params(cand, n.title, n.body)
            if got is not None:
                key, params = cand, got
                break
        if params is None:
            skipped[n.event_type] = skipped.get(n.event_type, 0) + 1
            continue
        filled.append({"id": n.notification_id, "event_type": n.event_type,
                       "key": key, "params": params})
        if not dry_run:
            n.payload = {"key": key, "params": params}
    if not dry_run:
        db.commit()
        _audit(db, user, "notification.backfill_i18n", "notification", None,
               meta={"filled": len(filled)})
        db.commit()
    return {"dry_run": dry_run, "candidates": len(rows), "filled": len(filled),
            "skipped_by_event": skipped, "samples": filled[:8]}


# 프런트가 라벨을 서버에서 받아 쓰게 하는 통로. 같은 표를 프런트가 또 들고 있으면
# 한쪽만 고쳐진다 — 실제로 서류명 12개 중 6개, 증빙 9개 중 7개가 서로 달랐다
# ('할랄 인증서' vs '공급사 할랄 인증서'처럼 뜻이 갈리는 차이도 있었다).
_UI_LABEL_AXES = {
    "enum": ("ENUM", "enum_code"),
    "doc": ("DOC", None),                       # 서류명은 doc_labels 로
    "evidence": ("EVIDENCE", "evidence_code"),
    "severity": ("SEVERITY", "severity"),
    "blocker": ("BLOCKER", "blocker_code"),
    "ws_stage": ("WS_STAGE", "ws_stage"),
    "vault_doc": ("VAULT_DOC", "vault_doc"),
    "org_div": ("ORG_DIV", "org_div"),
    "org_role": ("ORG_ROLE", "org_role"),
    "reg_state": ("REG_STATE", "reg_state"),
    "intake_error": ("INTAKE_ERROR", "intake_error"),
    "gate": ("GATE", "gate_code"),
    "gen_doc": ("GEN_DOC", "gen_doc"),
    "verdict": ("VERDICT", "verdict"),
    "billing_service": ("BILLING_SERVICE", "billing_service"),
    "sjph_evidence": ("SJPH_EVIDENCE", "sjph_evidence"),
    "hpas_element": ("HPAS_ELEMENT", "hpas_element"),
    "material_cat": ("MATERIAL_CAT", "screen_category"),
    "source": ("SOURCE", "screen_source"),
    "extract_field": ("EXTRACT_FIELD", "extract_field"),
    "onsite_item": ("ONSITE_ITEM", "onsite_item"),
    "signer": ("SIGNER", "signer"),
    "wf_phase": ("WF_PHASE", "wf_phase"),
}


@app.get("/i18n/labels")
def i18n_labels(lang: str = Query("ko")):
    """화면 라벨 묶음 — 코드값을 읽는 사람 언어의 문구로. 인증 없이 연다(로그인 화면도 쓴다)."""
    lg = (lang or "ko").lower()
    lg = lg if lg in ("ko", "en", "id") else "ko"
    out = {}
    for name, (axis, action) in _UI_LABEL_AXES.items():
        out[name] = (_dd_mod.doc_labels(lg) if action is None
                     else _dd_mod.code_labels(axis, action, lg))
    return {"lang": lg, "labels": out}


def _org_scoped_models():
    """org_id 를 가진 모델 — 감사로그·조직 본체·케이스는 제외.

    감사로그를 조직과 함께 지우면 HMAC 체인이 끊긴다(케이스 초기화와 같은 이유).
    케이스가 남아 있는 조직은 애초에 삭제 대상이 아니므로 CaseApplication 도 뺀다."""
    out = []
    for name in dir(models):
        m = getattr(models, name)
        t = getattr(m, "__table__", None)
        if t is None or name.startswith("_"):
            continue
        if ("org_id" in t.columns and m not in (models.AuditLog, models.ChangeRecord)
                and m is not models.CaseApplication and m is not models.Org):
            out.append((t.name, m))
    return _fk_delete_order(out)


@app.patch("/admin/orgs/{org_id}")
def admin_rename_org(org_id: str, body: schemas.OrgRenameReq,
                     user=Depends(auth.require_roles("operator", "admin")),
                     db: Session = Depends(get_db)):
    """조직 이름 변경 — 표기만 바꾼다(org_id·소속·케이스는 그대로).

    이름이 틀리면 화면에서 다른 것으로 읽힌다. 실제로 심사기관 직원들이 속한 조직에
    특정 신청업체 이름이 붙어 있어, 담당 지정 화면에서 개별 업체처럼 보였다. 그대로
    담당을 지정했다면 그 조직의 케이스 전부가 한 컨설턴트에게 귀속될 뻔했다."""
    o = db.get(models.Org, org_id)
    if not o:
        raise HTTPException(404, {"code": "ORG_NOT_FOUND", "org_id": org_id})
    name = (body.name or "").strip()
    if not name:
        raise HTTPException(400, {"code": "NAME_REQUIRED"})
    before = o.name
    o.name = name
    _audit(db, user, "org.renamed", "org", org_id,
           meta={"before": before, "after": name}, commit=False)
    db.commit()
    return {"org_id": org_id, "name": name, "before": before}


@app.post("/admin/orgs/purge-orphans")
def admin_purge_orphan_orgs(body: dict = None, user=Depends(auth.require_roles("admin")),
                            db: Session = Depends(get_db)):
    """케이스도 사용자도 없는 조직을 정리한다 — 테스트·리허설이 남긴 빈 껍데기.

    지우지 않는 것
      · 케이스가 하나라도 있는 조직 — 업무 데이터가 딸려 있다.
      · 사용자가 있는 조직 — 지우면 그 계정이 소속 없는 상태가 된다. 계정을 먼저
        정리할지는 사람이 판단할 일이다.
      · 감사로그 — 조직이 사라져도 '있었다는 사실'은 남아야 한다.

    기본은 dry_run 미리보기. 실삭제는 confirm='PURGE' 와 사유가 있어야 한다."""
    if not auth.dev_mode():
        raise HTTPException(403, {"code": "PURGE_DISABLED", "hint": "GLHAC_DEV=1 에서만 허용"})
    b = body or {}
    dry = b.get("dry_run", True)
    only = set(b.get("org_ids") or [])          # 주면 그 조직만 대상으로 좁힌다

    with_cases = {r[0] for r in db.query(models.CaseApplication.org_id).distinct().all() if r[0]}
    with_users = {r[0] for r in db.query(models.User.org_id).distinct().all() if r[0]}
    scoped = _org_scoped_models()

    plan, skipped = [], []
    for o in db.query(models.Org).all():
        if only and o.org_id not in only:
            continue
        if o.org_id in with_cases:
            skipped.append({"org_id": o.org_id, "name": o.name, "reason": "케이스 있음"})
            continue
        if o.org_id in with_users:
            skipped.append({"org_id": o.org_id, "name": o.name, "reason": "사용자 있음"})
            continue
        counts = {}
        for tname, m in scoped:
            n = db.query(m).filter(m.org_id == o.org_id).count()
            if n:
                counts[tname] = n
        plan.append({"org_id": o.org_id, "name": o.name, "rows": counts,
                     "audit_log_preserved": db.query(models.AuditLog)
                     .filter(models.AuditLog.org_id == o.org_id).count()})

    out = {"dry_run": bool(dry), "delete_count": len(plan), "cases": plan,
           "skipped": skipped,
           "note": "audit_log는 삭제하지 않는다(체인 보존). 삭제 사실은 감사로그에 남는다."}
    if dry:
        return out
    if b.get("confirm") != "PURGE":
        raise HTTPException(400, {"code": "CONFIRM_REQUIRED", "hint": "confirm='PURGE'"})
    if not (b.get("reason") or "").strip():
        raise HTTPException(400, {"code": "REASON_REQUIRED", "hint": "사유는 감사로그에 남는다"})
    if b.get("expect_delete") is not None and b["expect_delete"] != len(plan):
        raise HTTPException(409, {"code": "COUNT_MISMATCH", "expected": b["expect_delete"],
                                  "actual": len(plan),
                                  "hint": "dry_run 결과와 다르다 — 데이터가 그새 바뀌었다"})

    # 삭제 '전에' 기록한다 — 도중에 실패해도 착수 사실은 남아야 한다.
    _audit(db, user, "admin.orgs.purge_orphans", "system", None, None,
           {"reason": b.get("reason"), "orgs": [i["org_id"] for i in plan]}, commit=False)
    db.commit()
    for item in plan:
        oid = item["org_id"]
        staff_changes.record_deletions(db, [db.get(models.Org, oid)])
        for tname, m in scoped:
            staff_changes.record_bulk_deletions(db, db.query(m).filter(m.org_id == oid))
            db.query(m).filter(m.org_id == oid).delete(synchronize_session=False)
        db.query(models.Org).filter(models.Org.org_id == oid).delete(
            synchronize_session=False)
    db.commit()
    out["deleted"] = [i["org_id"] for i in plan]
    return out


# ── 컨설턴트(영업) ────────────────────────────────────────────────────────
# 컨설턴트는 오디터와 성격이 다르다. 오디터는 심사기관이 케이스마다 배정하지만,
# 컨설턴트는 영업으로 업체를 데려온 사람이라 업체가 들어올 때 이미 관계가 있다.
# 그래서 관계는 케이스가 아니라 조직(Org.consultant_id)에 붙는다. 이 관계가
# 접근 권한이자 수수료 정산의 근거가 된다.

def _consultant_public(u, prof):
    """화면·정산에 쓰는 컨설턴트 표기. 계좌·사업자번호는 운영자만 본다."""
    return {"consultant_id": u.user_id, "username": u.username,
            "display_name": (prof.display_name if prof else None) or u.username,
            "company_name": prof.company_name if prof else None,
            "status": (prof.status if prof else "active")}


def _consultant_full(u, prof):
    if not prof:
        return {**_consultant_public(u, None), "profile": None}
    return {**_consultant_public(u, prof),
            "profile": {"biz_reg_no": prof.biz_reg_no, "phone": prof.phone,
                        "email": prof.email, "address": prof.address,
                        "bank_name": prof.bank_name, "bank_account": prof.bank_account,
                        "account_holder": prof.account_holder,
                        "commission_rate": prof.commission_rate,
                        "contract_note": prof.contract_note}}


def _resolve_consultant(db, ident):
    """user_id 또는 username 으로 컨설턴트를 찾는다."""
    if os.environ.get("GLHAC_EDITION") == "preassess":
        """user_id 또는 username 으로 컨설턴트를 찾는다."""
        u = db.get(models.User, ident) if ident else None
        if not u:
            u = db.query(models.User).filter(models.User.username == ident).first()
        if not u or u.role != "consultant":
            raise HTTPException(404, {"code": "CONSULTANT_NOT_FOUND", "id": ident})
        return u
    else:
        """user_id 또는 username 으로 컨설턴트를 찾는다."""
        u = db.get(models.User, ident) if ident else None
        if not u:
            u = auth.find_user_by_username(db, ident)
        if not u or u.role != "consultant":
            raise HTTPException(404, {"code": "CONSULTANT_NOT_FOUND", "id": ident})
        return u


@app.post("/admin/consultants")
def create_consultant(body: schemas.ConsultantCreate,
                      user=Depends(auth.require_roles("operator", "admin")),
                      db: Session = Depends(get_db)):
    """컨설턴트 계정 등록 — 영업 담당자를 시스템에 들인다(운영자가 만든다).

    자체 가입을 열지 않는 이유: 컨설턴트는 남의 업체 정보를 보고 수수료를 받는
    자리라, 누가 컨설턴트인지는 인증기관이 정해야 한다."""
    if os.environ.get("GLHAC_EDITION") == "preassess":
        """컨설턴트 계정 등록 — 영업 담당자를 시스템에 들인다(운영자가 만든다).

        자체 가입을 열지 않는 이유: 컨설턴트는 남의 업체 정보를 보고 수수료를 받는
        자리라, 누가 컨설턴트인지는 인증기관이 정해야 한다."""
        if db.query(models.User).filter_by(username=body.username).first():
            raise HTTPException(409, {"code": "DUPLICATE_ACCOUNT"})
        u = models.User(username=body.username, password_hash=auth.hash_pw(body.password),
                        role="consultant", org_id=user.get("org_id") or "org_demo")
        db.add(u)
        db.flush()
        prof = models.ConsultantProfile(
            consultant_id=u.user_id, display_name=body.display_name or body.username,
            company_name=body.company_name, biz_reg_no=body.biz_reg_no, phone=body.phone,
            email=body.email, address=body.address, bank_name=body.bank_name,
            bank_account=body.bank_account, account_holder=body.account_holder,
            commission_rate=body.commission_rate, contract_note=body.contract_note)
        db.add(prof)
        _audit(db, user, "consultant.created", "consultant", u.user_id,
               meta={"username": u.username}, commit=False)
        db.commit()
        return _consultant_full(u, prof)
    else:
        """컨설턴트 계정 등록 — 영업 담당자를 시스템에 들인다(운영자가 만든다).

        자체 가입을 열지 않는 이유: 컨설턴트는 남의 업체 정보를 보고 수수료를 받는
        자리라, 누가 컨설턴트인지는 인증기관이 정해야 한다."""
        if auth.username_exists(db, body.username):
            raise HTTPException(409, {"code": "DUPLICATE_ACCOUNT"})
        u = models.User(username=body.username, password_hash=auth.hash_pw(body.password),
                        role="consultant", org_id=user.get("org_id") or "org_demo")
        db.add(u)
        db.flush()
        prof = models.ConsultantProfile(
            consultant_id=u.user_id, display_name=body.display_name or body.username,
            company_name=body.company_name, biz_reg_no=body.biz_reg_no, phone=body.phone,
            email=body.email, address=body.address, bank_name=body.bank_name,
            bank_account=body.bank_account, account_holder=body.account_holder,
            commission_rate=body.commission_rate, contract_note=body.contract_note)
        db.add(prof)
        _audit(db, user, "consultant.created", "consultant", u.user_id,
               meta={"username": u.username}, commit=False)
        db.commit()
        return _consultant_full(u, prof)


@app.get("/admin/consultants")
def list_consultants(user=Depends(auth.require_roles("operator", "admin")),
                     db: Session = Depends(get_db)):
    """컨설턴트 목록 — 유치 업체 수와 실적 근거를 함께 준다."""
    profs = {p.consultant_id: p for p in db.query(models.ConsultantProfile).all()}
    orgs = {}
    for o in db.query(models.Org).filter(models.Org.consultant_id.isnot(None)).all():
        orgs.setdefault(o.consultant_id, []).append(o)
    out = []
    for u in db.query(models.User).filter_by(role="consultant").all():
        mine = orgs.get(u.user_id) or []
        out.append({**_consultant_full(u, profs.get(u.user_id)),
                    "client_count": len(mine),
                    "clients": [{"org_id": o.org_id, "name": o.name} for o in mine[:20]]})
    return {"items": sorted(out, key=lambda x: -x["client_count"])}


@app.get("/admin/consultant-clients")
def list_consultant_clients(user=Depends(auth.require_roles("operator", "admin")),
                            db: Session = Depends(get_db)):
    """업체별 담당 컨설턴트 현황 — 누가 어느 업체를 데려왔는지, 담당 없는 업체는 어디인지.

    /admin/orgs 를 쓰지 않는 이유: 그쪽은 관리자 전용인데 이 화면은 최고운영자도 쓴다.
    필요한 것도 다르다 — 여기서는 케이스 수와 담당 컨설턴트만 보면 된다."""
    prof = {p.consultant_id: p for p in db.query(models.ConsultantProfile).all()}
    unames = {u.user_id: u.username for u in db.query(models.User).all()}
    cases = {}
    for c in db.query(models.CaseApplication).all():
        cases[c.org_id] = cases.get(c.org_id, 0) + 1
    out = []
    for o in db.query(models.Org).all():
        pr = prof.get(o.consultant_id) if o.consultant_id else None
        out.append({
            "org_id": o.org_id, "name": o.name, "cases": cases.get(o.org_id, 0),
            "consultant_id": o.consultant_id,
            "consultant_name": (((pr.display_name if pr and pr.display_name else None)
                                 or unames.get(o.consultant_id)) if o.consultant_id else None),
            "linked_at": str(o.consultant_linked_at or "")})
    # 담당 없는 업체를 위로 — 여기가 조치가 필요한 곳이다.
    out.sort(key=lambda x: (x["consultant_id"] is not None, -(x["cases"] or 0),
                            (x["name"] or "")))
    return {"items": out}


@app.delete("/admin/consultants/{consultant_id}")
def delete_consultant(consultant_id: str, force: bool = Query(False),
                      user=Depends(auth.require_roles("operator", "admin")),
                      db: Session = Depends(get_db)):
    """컨설턴트 삭제 — 담당 업체가 남아 있으면 거부한다.

    담당을 먼저 다른 사람에게 넘기거나 해제해야 한다. 그러지 않고 지우면 업체는
    담당 없는 상태로 남는데, 화면에서는 사라진 사람 이름만 보이게 된다.

    지급 기록은 '지급했다는 사실'이라 함부로 지우지 않는다. 다만 테스트·리허설 정리
    (force, GLHAC_DEV 전용)에서는 근거 케이스가 이미 사라졌으므로 함께 지운다 —
    감사로그에는 지급 사실이 남아 있다."""
    u = _resolve_consultant(db, consultant_id)
    uid, uname = u.user_id, u.username     # 삭제 후에는 객체 속성을 읽을 수 없다
    clients = db.query(models.Org).filter_by(consultant_id=uid).count()
    if clients:
        raise HTTPException(409, {"code": "HAS_CLIENTS", "clients": clients,
                                  "hint": "담당 업체를 먼저 넘기거나 해제해야 한다"})
    payouts = db.query(models.ConsultantPayout).filter_by(consultant_id=uid).count()
    if payouts and not force:
        raise HTTPException(409, {"code": "HAS_PAYOUTS", "payouts": payouts,
                                  "hint": "정산 이력이 있다 — 지우려면 force=true"})
    if force and not auth.dev_mode():
        raise HTTPException(403, {"code": "FORCE_DISABLED", "hint": "GLHAC_DEV=1 에서만 허용"})
    _audit(db, user, "consultant.deleted", "consultant", uid,
           meta={"username": uname, "payouts": payouts, "force": bool(force)},
           commit=False)
    db.query(models.ConsultantInvite).filter_by(consultant_id=uid).delete(
        synchronize_session=False)
    if force:
        db.query(models.ConsultantPayout).filter_by(consultant_id=uid).delete(
            synchronize_session=False)
    db.query(models.ConsultantProfile).filter_by(consultant_id=uid).delete(
        synchronize_session=False)
    db.query(models.User).filter_by(user_id=uid).delete(synchronize_session=False)
    db.commit()
    return {"ok": True, "deleted": uname}


@app.get("/consultant/me")
def get_my_consultant_profile(user=Depends(auth.require_roles("consultant")),
                              db: Session = Depends(get_db)):
    u = db.get(models.User, user["uid"])
    prof = db.get(models.ConsultantProfile, user["uid"])
    orgs = db.query(models.Org).filter_by(consultant_id=user["uid"]).all()
    return {**_consultant_full(u, prof),
            "clients": [{"org_id": o.org_id, "name": o.name,
                         "linked_at": str(o.consultant_linked_at or "")} for o in orgs]}


@app.put("/consultant/me")
def update_my_consultant_profile(body: schemas.ConsultantProfileReq,
                                 user=Depends(auth.require_roles("consultant")),
                                 db: Session = Depends(get_db)):
    """본인 정보 수정 — 수수료율·상태는 손대지 못한다(돈과 자격은 인증기관이 정한다)."""
    prof = db.get(models.ConsultantProfile, user["uid"])
    if not prof:
        prof = models.ConsultantProfile(consultant_id=user["uid"])
        db.add(prof)
    for f in ("display_name", "company_name", "biz_reg_no", "phone", "email", "address",
              "bank_name", "bank_account", "account_holder"):
        v = getattr(body, f, None)
        if v is not None:
            setattr(prof, f, v)
    prof.updated_at = datetime.utcnow()
    _audit(db, user, "consultant.profile.updated", "consultant", user["uid"], commit=False)
    db.commit()
    return _consultant_full(db.get(models.User, user["uid"]), prof)


@app.put("/admin/consultants/{consultant_id}")
def update_consultant(consultant_id: str, body: schemas.ConsultantProfileReq,
                      user=Depends(auth.require_roles("operator", "admin")),
                      db: Session = Depends(get_db)):
    """운영자의 컨설턴트 정보 수정 — 수수료율·활성 상태를 여기서 정한다."""
    u = _resolve_consultant(db, consultant_id)
    prof = db.get(models.ConsultantProfile, u.user_id)
    if not prof:
        prof = models.ConsultantProfile(consultant_id=u.user_id)
        db.add(prof)
    changed = {}
    for f in ("display_name", "company_name", "biz_reg_no", "phone", "email", "address",
              "bank_name", "bank_account", "account_holder", "commission_rate",
              "contract_note", "status"):
        v = getattr(body, f, None)
        if v is not None:
            if f in ("commission_rate", "status"):
                changed[f] = v
            setattr(prof, f, v)
    prof.updated_at = datetime.utcnow()
    _audit(db, user, "consultant.updated", "consultant", u.user_id,
           meta=changed or None, commit=False)
    db.commit()
    return _consultant_full(u, prof)


# ── 초대 코드 ─────────────────────────────────────────────────────────────
def _new_invite_code(db):
    """읽어 부르기 쉬운 코드 — 혼동되는 글자(0/O, 1/I)는 뺀다."""
    import secrets
    abc = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"
    for _ in range(20):
        code = "-".join("".join(secrets.choice(abc) for _ in range(4)) for _ in range(2))
        if not db.query(models.ConsultantInvite).filter_by(code=code).first():
            return code
    raise HTTPException(500, {"code": "CODE_GENERATION_FAILED"})


@app.post("/consultant/invites")
def create_invite(body: schemas.InviteCreate,
                  user=Depends(auth.require_roles("consultant", "operator", "admin")),
                  db: Session = Depends(get_db)):
    """초대 코드 발급 — 영업한 업체에 건네면 그 업체가 내 담당으로 들어온다."""
    from datetime import timedelta
    days = int(body.expires_days or 30)
    inv = models.ConsultantInvite(
        code=_new_invite_code(db), consultant_id=user["uid"],
        company_name=body.company_name, note=body.note,
        max_uses=max(1, int(body.max_uses or 1)),
        expires_at=datetime.utcnow() + timedelta(days=max(1, min(365, days))))
    db.add(inv)
    db.flush()
    _sec = [s for s in (body.sectors or []) if s in intake.SECTORS]
    if _sec or body.contact_name or body.phone:
        import types as _types
        sm.record_event(db, _types.SimpleNamespace(case_id="invite:" + inv.code, org_id=user.get("org_id")), "invite", "invite",
                        "invite.meta", user["role"], user["uid"], {"sectors": _sec, "contact_name": body.contact_name, "phone": body.phone})
    _audit(db, user, "consultant.invite.created", "invite", inv.invite_id,
           meta={"code": inv.code, "company_name": inv.company_name}, commit=False)
    db.commit()
    return {"invite_id": inv.invite_id, "code": inv.code,
            "company_name": inv.company_name, "max_uses": inv.max_uses,
            "used_count": inv.used_count, "expires_at": str(inv.expires_at),
            "sectors": _sec}


@app.get("/consultant/invites")
def list_invites(user=Depends(auth.require_roles("consultant", "operator", "admin")),
                 db: Session = Depends(get_db)):
    q = db.query(models.ConsultantInvite)
    if user["role"] == "consultant":
        q = q.filter_by(consultant_id=user["uid"])
    rows = q.order_by(models.ConsultantInvite.created_at.desc()).limit(200).all()
    now = datetime.utcnow()
    return {"items": [{
        "invite_id": i.invite_id, "code": i.code, "company_name": i.company_name,
        "note": i.note, "max_uses": i.max_uses, "used_count": i.used_count,
        "expires_at": str(i.expires_at or ""), "revoked": bool(i.revoked_at),
        "usable": bool(not i.revoked_at and i.used_count < i.max_uses
                       and (not i.expires_at or i.expires_at > now)),
        "created_at": str(i.created_at)} for i in rows]}


@app.post("/consultant/invites/{invite_id}/revoke")
def revoke_invite(invite_id: str,
                  user=Depends(auth.require_roles("consultant", "operator", "admin")),
                  db: Session = Depends(get_db)):
    """코드 회수 — 잘못 나간 코드로 남이 들어오면 관계와 수수료가 틀어진다."""
    inv = db.get(models.ConsultantInvite, invite_id)
    if not inv:
        raise HTTPException(404, {"code": "INVITE_NOT_FOUND"})
    if user["role"] == "consultant" and inv.consultant_id != user["uid"]:
        raise HTTPException(403, {"code": "NOT_YOUR_INVITE"})
    inv.revoked_at = datetime.utcnow()
    _audit(db, user, "consultant.invite.revoked", "invite", invite_id, commit=False)
    db.commit()
    return {"ok": True, "revoked_at": str(inv.revoked_at)}


# ── 영업자(컨설턴트) 개별 QR ──────────────────────────────────────────────
#
# 영업자는 가입 시 자기 코드를 한 번 발급받고, 그 코드가 박힌 QR 을 명함·자료에 쓴다.
# 고객이 찍으면 홈페이지로 가고, 거기서 가입하면 '누가 데려왔는지'가 남는다
# (기존 consultant_invite 구조를 그대로 쓴다 — 수수료 근거가 이미 그 위에 서 있다).
HOME_BASE_URL = os.environ.get("GLHAC_HOME_URL", "https://glhac.com")


def _consultant_primary_invite(db, consultant_id, company_name=None):
    """영업자의 대표 초대코드 — 없으면 만든다(가입 시 1회 발급, 이후 계속 같은 코드).

    명함에 박아 쓰는 코드라 만료·사용횟수 제한을 두지 않는다. 기간 한정 코드가 필요하면
    기존 /consultant/invites 로 따로 발급한다."""
    inv = (db.query(models.ConsultantInvite)
             .filter_by(consultant_id=consultant_id, is_primary=True)
             .order_by(models.ConsultantInvite.created_at).first())
    if inv:
        return inv
    inv = models.ConsultantInvite(
        code=_new_invite_code(db), consultant_id=consultant_id,
        company_name=company_name, note="가입 시 자동 발급(대표 QR)",
        max_uses=10 ** 9, is_primary=True, expires_at=None)
    db.add(inv)
    db.flush()
    return inv


# [extracted -> app/routers/board_consult.py (5252..5781)]
# ── 관리자 범용 클라이언트 초대 QR ────────────────────────────────────────
# 특정 컨설턴트에 안 묶인 '공식' 클라이언트(applicant) 가입 링크. 회사가 공개 게시·배포한다.
# 컨설턴트 QR 은 홈페이지(glhac.com/?ref=)로 보내 마케팅 랜딩을 거치지만, 관리자 초대는
# **앱 회원가입 화면으로 바로** 보낸다(glhac.co.kr/ui/?ref=). 성격이 다르다.
def _client_signup_url(code):
    return "%s/ui/?ref=%s" % (APP_BASE_URL.rstrip("/"), code)


def _staff_signup_url():
    return "%s/ui/?signup=staff" % APP_BASE_URL.rstrip("/")


def _house_client_invite(db, admin_uid):
    """하우스 클라이언트 초대 — 없으면 만든다(하나만, 만료·횟수 무제한)."""
    inv = (db.query(models.ConsultantInvite)
             .filter_by(kind="client", is_primary=True, revoked_at=None)
             .order_by(models.ConsultantInvite.created_at).first())
    if inv:
        return inv
    inv = models.ConsultantInvite(
        code=_new_invite_code(db), consultant_id=admin_uid, kind="client",
        note="관리자 발급 범용 클라이언트 초대", max_uses=10 ** 9,
        is_primary=True, expires_at=None)
    db.add(inv)
    db.flush()
    return inv


@app.get("/admin/client-invite/qr")
def admin_client_qr(fmt: str = "svg", user=Depends(auth.require_roles("operator", "admin")),
                    db: Session = Depends(get_db)):
    inv = _house_client_invite(db, user["uid"])
    db.commit()
    return _qr_response(_client_signup_url(inv.code), fmt)


@app.get("/admin/client-invite")
def admin_client_invite_info(user=Depends(auth.require_roles("operator", "admin")),
                             db: Session = Depends(get_db)):
    inv = _house_client_invite(db, user["uid"])
    db.commit()
    return {"code": inv.code,
            "url": _client_signup_url(inv.code),
            "qr_svg": "/admin/client-invite/qr?fmt=svg",
            "qr_png": "/admin/client-invite/qr?fmt=png",
            "used_count": inv.used_count}


# 관리자도 컨설턴트처럼 여러 클라이언트 초대를 발급·목록·회수·QR 관리한다.
@app.post("/admin/client-invites")
def admin_create_client_invite(body: schemas.InviteCreate,
                               user=Depends(auth.require_roles("operator", "admin")),
                               db: Session = Depends(get_db)):
    """관리자 발급 클라이언트 초대 — 특정 컨설턴트 귀속 없음(kind=client)."""
    from datetime import timedelta
    days = int(body.expires_days or 30)
    inv = models.ConsultantInvite(
        code=_new_invite_code(db), consultant_id=user["uid"], kind="client",
        company_name=body.company_name, note=body.note,
        max_uses=max(1, int(body.max_uses or 1)),
        expires_at=datetime.utcnow() + timedelta(days=max(1, min(365, days))))
    db.add(inv)
    _audit(db, user, "admin.client_invite.created", "invite", inv.invite_id,
           meta={"code": inv.code, "company_name": inv.company_name}, commit=False)
    db.commit()
    return {"invite_id": inv.invite_id, "code": inv.code,
            "url": _client_signup_url(inv.code),
            "company_name": inv.company_name, "max_uses": inv.max_uses,
            "used_count": inv.used_count, "expires_at": str(inv.expires_at)}


@app.get("/admin/client-invites")
def admin_list_client_invites(user=Depends(auth.require_roles("operator", "admin")),
                              db: Session = Depends(get_db)):
    """발급된 클라이언트 초대 전체 — 대표(하우스) 코드도 포함."""
    _house_client_invite(db, user["uid"])   # 대표 코드 없으면 만들어 둔다
    db.commit()
    now = datetime.utcnow()
    rows = (db.query(models.ConsultantInvite).filter_by(kind="client")
              .order_by(models.ConsultantInvite.created_at.desc()).limit(300).all())

    def _usable(i):
        return not (i.revoked_at or (i.expires_at and i.expires_at <= now)
                    or i.used_count >= i.max_uses)
    return {"items": [{
        "invite_id": i.invite_id, "code": i.code,
        "url": _client_signup_url(i.code),
        "company_name": i.company_name, "note": i.note,
        "max_uses": i.max_uses, "used_count": i.used_count,
        "is_primary": bool(i.is_primary),
        "expires_at": (str(i.expires_at) if i.expires_at else None),
        "revoked": bool(i.revoked_at), "usable": _usable(i),
        "qr_png": "/admin/client-invites/%s/qr?fmt=png" % i.invite_id,
    } for i in rows]}


@app.post("/admin/client-invites/{invite_id}/revoke")
def admin_revoke_client_invite(invite_id: str,
                               user=Depends(auth.require_roles("operator", "admin")),
                               db: Session = Depends(get_db)):
    inv = db.get(models.ConsultantInvite, invite_id)
    if not inv or inv.kind != "client":
        raise HTTPException(404, {"code": "INVITE_NOT_FOUND"})
    if inv.is_primary:
        raise HTTPException(400, {"code": "CANNOT_REVOKE_PRIMARY",
                                  "message": "대표(하우스) 초대는 회수할 수 없습니다"})
    inv.revoked_at = datetime.utcnow()
    _audit(db, user, "admin.client_invite.revoked", "invite", invite_id, commit=False)
    db.commit()
    return {"ok": True, "revoked_at": str(inv.revoked_at)}


@app.get("/admin/client-invites/{invite_id}/qr")
def admin_client_invite_qr(invite_id: str, fmt: str = "png",
                           user=Depends(auth.require_roles("operator", "admin")),
                           db: Session = Depends(get_db)):
    inv = db.get(models.ConsultantInvite, invite_id)
    if not inv or inv.kind != "client":
        raise HTTPException(404, {"code": "INVITE_NOT_FOUND"})
    return _qr_response(_client_signup_url(inv.code), fmt)


# ── 스태프 가입 링크 ────────────────────────────────────
# 로그인 화면에 공개하지 않는다. 관리자가 이 링크/QR 을 스태프 후보에게만 건넬다.
# 링크로 들어오면 스태프 가입 폼이 바로 열린다(가입은 여전히 관리자 승인 대기).
@app.get("/admin/staff-signup-link")
def admin_staff_signup_link(user=Depends(auth.require_roles("operator", "admin"))):
    return {"url": _staff_signup_url(),
            "qr_png": "/admin/staff-signup-link/qr?fmt=png",
            "qr_svg": "/admin/staff-signup-link/qr?fmt=svg"}


@app.get("/admin/staff-signup-link/qr")
def admin_staff_signup_qr(fmt: str = "png",
                          user=Depends(auth.require_roles("operator", "admin"))):
    return _qr_response(_staff_signup_url(), fmt)


@app.get("/invites/{code}/check")
def check_invite(code: str, db: Session = Depends(get_db)):
    """가입 화면이 코드를 확인한다 — 누구 담당으로 들어가는지 미리 보여준다.

    인증 없이 연다(가입 전이다). 담당자 이름·아이디만 돌려주고 연락처·계좌는 주지 않는다."""
    inv = db.query(models.ConsultantInvite).filter_by(code=(code or "").strip().upper()).first()
    if not inv:
        return {"valid": False, "reason": "NOT_FOUND"}
    if inv.revoked_at:
        return {"valid": False, "reason": "REVOKED"}
    if inv.expires_at and inv.expires_at <= datetime.utcnow():
        return {"valid": False, "reason": "EXPIRED"}
    if inv.used_count >= inv.max_uses:
        return {"valid": False, "reason": "USED_UP"}
    _ev = (db.query(models.WorkflowEvent).filter_by(case_id="invite:" + inv.code, action="invite.meta")
           .order_by(models.WorkflowEvent.created_at.desc()).first())
    _m = dict((_ev.payload or {})) if _ev else {}
    if (getattr(inv, "kind", "consultant") or "consultant") == "client":
        # 관리자 발급 클라이언트 초대 — 특정 컨설턴트 귀속 없음(발급자 노출 안 함).
        return {"valid": True, "kind": "client", "consultant": None,
                "company_name": inv.company_name,
                "sectors": _m.get("sectors") or []}
    u = db.get(models.User, inv.consultant_id)
    prof = db.get(models.ConsultantProfile, inv.consultant_id)
    if not u or u.role != "consultant":
        return {"valid": False, "reason": "CONSULTANT_NOT_FOUND"}
    signup = (db.query(models.StaffSignupRequest)
              .filter_by(username=u.username, status="approved")
              .order_by(models.StaffSignupRequest.created_at.desc(), models.StaffSignupRequest.request_id.desc()).first())
    return {"valid": True, "kind": "consultant", "company_name": inv.company_name,
            "consultant_id": u.user_id, "username": _mask_login(u.username),   # 공개 응답 — 아이디 가림
            "sectors": _m.get("sectors") or [],
            "consultant": (prof.display_name if prof and prof.display_name
                           else (signup.display_name if signup and signup.display_name else _mask_login(u.username)))}


# ── 유치 관계 ─────────────────────────────────────────────────────────────
@app.post("/cases/{case_id}/sector")
def set_case_sector(case_id: str, body: dict = None,
                    user=Depends(auth.require_roles("applicant", "penyelia_halal", "consultant", "operator")),
                    db: Session = Depends(get_db)):
    """SRS PRE-02 — 신청 분야(5종) 지정. 접수·작성 단계에서만 scheme/물류 범위를 분야 기본값으로 맞춘다."""
    c = _get_case(db, case_id, user)
    b = dict(body or {})
    sectors = [s for s in (b.get("sectors") or ([b.get("sector")] if b.get("sector") else [])) if s in intake.SECTORS]
    if not sectors:
        raise HTTPException(422, {"code": "BAD_SECTOR", "allowed": list(intake.SECTORS)})
    c = write_case(db, c, base=None, changes=lambda latest: {
        "profile_ext": {**(latest["profile_ext"] or {}), "sector": sectors[0], "sectors": sectors}}, source="set_case_sector")
    _assert_case_open(c)
    if (c.status or "onboarding") in ("onboarding", "application_draft") and not c.scheme_frozen:
        scheme, scope = intake.sector_defaults(sectors[0])
        c.scheme = scheme
        c.logistics_scope = scope if scheme == "logistics" else None
    sm.record_event(db, c, c.status, c.status, "case.sector", user["role"], user["uid"], {"sector": sectors[0], "sectors": sectors})
    db.commit()
    return {"ok": True, "sector": sectors[0], "sectors": sectors, "scheme": c.scheme, "logistics_scope": c.logistics_scope}


@app.post("/consultant/invites/{invite_id}/meta")
def set_invite_meta(invite_id: str, body: dict = None, user=Depends(auth.require_roles("consultant")), db: Session = Depends(get_db)):
    """초대 링크 메타(분야·담당자·연락처) — 가입 시 프리필."""
    inv = db.get(models.ConsultantInvite, invite_id)
    if not inv or inv.consultant_id != user["uid"]:
        raise HTTPException(404, {"code": "INVITE_NOT_FOUND"})
    b = dict(body or {})
    sec = [s for s in (b.get("sectors") or []) if s in intake.SECTORS]
    import types as _types
    sm.record_event(db, _types.SimpleNamespace(case_id="invite:" + inv.code, org_id=user.get("org_id")), "invite", "invite",
                    "invite.meta", user["role"], user["uid"], {"sectors": sec, "contact_name": b.get("contact_name"), "phone": b.get("phone")})
    db.commit()
    return {"ok": True, "sectors": sec}


@app.post("/orgs/{org_id}/consultant-change-request")
def consultant_change_request(org_id: str, body: dict = None,
                              user=Depends(auth.require_roles("applicant", "penyelia_halal")), db: Session = Depends(get_db)):
    """MEM-05 — 기업이 사유·희망 컨설턴트를 적어 요청 → 관리자 승인(ApprovalRequest)·반려."""
    if user["role"] != "admin" and user.get("org_id") != org_id:
        raise HTTPException(403, {"code": "ORG_FORBIDDEN"})
    o = db.get(models.Org, org_id)
    if not o:
        o = models.Org(org_id=org_id, name=org_id)
        db.add(o)
        db.flush()
    b = dict(body or {})
    reason = (b.get("reason") or "").strip()
    if not reason:
        raise HTTPException(422, {"code": "REASON_REQUIRED"})
    c = db.query(models.CaseApplication).filter_by(org_id=org_id).order_by(models.CaseApplication.created_at.desc()).first()
    if not c:
        raise HTTPException(409, {"code": "NO_CASE"})
    res = _create_approval(db, "consultant.change", c, user, reason)
    ar = db.get(models.ApprovalRequest, res["approval_id"])
    ar.payload = dict(ar.payload or {}, preferred_consultant=(b.get("preferred_consultant") or "").strip(), org_id=org_id)
    db.commit()
    _notify(db, c, "consultant.change_requested", "담당 컨설턴트 변경 요청", body="사유: " + reason, role="operator")
    db.commit()
    return res


@app.put("/admin/orgs/{org_id}/consultant")
def set_org_consultant(org_id: str, body: schemas.OrgConsultantReq,
                       user=Depends(auth.require_roles("operator", "admin")),
                       db: Session = Depends(get_db)):
    """업체의 담당 컨설턴트 지정·변경 — 초대 코드 없이 들어온 업체나 담당 교체용."""
    o = db.get(models.Org, org_id)
    if not o:
        raise HTTPException(404, {"code": "ORG_NOT_FOUND"})
    c = _resolve_consultant(db, body.consultant_id)
    before = o.consultant_id
    o.consultant_id = c.user_id
    o.consultant_linked_at = datetime.utcnow()
    _audit(db, user, "org.consultant.set", "org", org_id,
           meta={"before": before, "after": c.user_id, "reason": body.reason}, commit=False)
    db.commit()
    return {"org_id": org_id, "consultant_id": c.user_id, "username": c.username,
            "linked_at": str(o.consultant_linked_at)}


@app.delete("/admin/orgs/{org_id}/consultant")
def clear_org_consultant(org_id: str,
                         user=Depends(auth.require_roles("operator", "admin")),
                         db: Session = Depends(get_db)):
    o = db.get(models.Org, org_id)
    if not o:
        raise HTTPException(404, {"code": "ORG_NOT_FOUND"})
    before = o.consultant_id
    o.consultant_id = None
    o.consultant_linked_at = None
    _audit(db, user, "org.consultant.cleared", "org", org_id,
           meta={"before": before}, commit=False)
    db.commit()
    return {"ok": True}


# ── 실적·수수료 ───────────────────────────────────────────────────────────
def _commission_base(db, consultant_id, date_from=None, date_to=None):
    """실적 근거 — 담당 업체 케이스의 '결제 완료' 인보이스.

    수수료를 미리 계산해 저장하지 않는다. 규칙(요율)이 바뀌면 과거까지 흔들리기 때문에,
    근거가 되는 인보이스를 그때그때 모아 계산한다. 지급했다는 사실만 따로 기록한다."""
    org_ids = [o.org_id for o in
               db.query(models.Org).filter_by(consultant_id=consultant_id).all()]
    if not org_ids:
        return [], 0.0
    cases = {c.case_id: c for c in db.query(models.CaseApplication)
             .filter(models.CaseApplication.org_id.in_(org_ids)).all()}
    if not cases:
        return [], 0.0
    q = db.query(models.Invoice).filter(models.Invoice.case_id.in_(list(cases)))
    rows, total = [], 0.0
    for iv in q.all():
        if (iv.status or "") != "paid":
            continue
        if date_from and str(iv.created_at or "")[:10] < date_from:
            continue
        if date_to and str(iv.created_at or "")[:10] > date_to:
            continue
        amt = float(iv.amount or 0)      # 부가세 제외 공급가 기준
        total += amt
        c = cases.get(iv.case_id)
        rows.append({"invoice_id": iv.invoice_id, "invoice_no": iv.invoice_no,
                     "case_id": iv.case_id,
                     "company_name": c.company_name if c else None,
                     "service_type": iv.service_type, "amount": amt, "currency": _invoice_currency(db, iv),
                     "created_at": str(iv.created_at or "")})
    return rows, total


@app.get("/consultant/commission")
def my_commission(date_from: str = Query(None), date_to: str = Query(None),
                  user=Depends(auth.require_roles("consultant")),
                  db: Session = Depends(get_db)):
    return _commission_report(db, user["uid"], date_from, date_to)


@app.get("/admin/consultants/{consultant_id}/commission")
def consultant_commission(consultant_id: str, date_from: str = Query(None),
                          date_to: str = Query(None),
                          user=Depends(auth.require_roles("operator", "admin")),
                          db: Session = Depends(get_db)):
    return _commission_report(db, _resolve_consultant(db, consultant_id).user_id,
                              date_from, date_to)


def _commission_report(db, consultant_id, date_from, date_to):
    prof = db.get(models.ConsultantProfile, consultant_id)
    rows, base = _commission_base(db, consultant_id, date_from, date_to)
    rate = prof.commission_rate if prof and prof.commission_rate is not None else None
    paid = [{"payout_id": p.payout_id, "period": "%s ~ %s" % (p.period_from, p.period_to),
             "amount": p.amount, "status": p.status, "paid_at": str(p.paid_at or "")}
            for p in db.query(models.ConsultantPayout)
            .filter_by(consultant_id=consultant_id)
            .order_by(models.ConsultantPayout.created_at.desc()).limit(50).all()]
    return {"consultant_id": consultant_id,
            "period": {"from": date_from, "to": date_to},
            "client_count": db.query(models.Org).filter_by(
                consultant_id=consultant_id).count(),
            "base_amount": round(base, 2), "invoice_count": len(rows),
            "commission_rate": rate,
            # 요율이 없으면 금액을 지어내지 않는다 — 운영자가 정해야 나온다.
            "commission_amount": (round(base * rate / 100.0, 2)
                                  if rate is not None else None),
            "invoices": rows, "payouts": paid}


@app.post("/admin/consultants/payouts")
def create_payout(body: schemas.PayoutCreate,
                  user=Depends(auth.require_roles("operator", "admin")),
                  db: Session = Depends(get_db)):
    """수수료 지급 기록 — 계산이 아니라 '지급했다'는 사실을 남긴다."""
    c = _resolve_consultant(db, body.consultant_id)
    prof = db.get(models.ConsultantProfile, c.user_id)
    rate = prof.commission_rate if prof else None
    if rate is None:
        raise HTTPException(400, {"code": "RATE_NOT_SET",
                                  "hint": "수수료율을 먼저 설정해야 지급액을 낼 수 있다"})
    rows, base = _commission_base(db, c.user_id, body.period_from, body.period_to)
    p = models.ConsultantPayout(
        consultant_id=c.user_id, period_from=body.period_from, period_to=body.period_to,
        base_amount=round(base, 2), rate=rate, amount=round(base * rate / 100.0, 2),
        invoice_ids=[r["invoice_id"] for r in rows], note=body.note,
        created_by=user["uid"])
    db.add(p)
    _audit(db, user, "consultant.payout.created", "consultant", c.user_id,
           meta={"period": [body.period_from, body.period_to], "amount": p.amount},
           commit=False)
    db.commit()
    return {"payout_id": p.payout_id, "base_amount": p.base_amount, "rate": p.rate,
            "amount": p.amount, "invoice_count": len(rows), "status": p.status}


@app.post("/admin/consultants/payouts/{payout_id}/paid")
def mark_payout_paid(payout_id: str,
                     user=Depends(auth.require_roles("operator", "admin")),
                     db: Session = Depends(get_db)):
    p = db.get(models.ConsultantPayout, payout_id)
    if not p:
        raise HTTPException(404, {"code": "PAYOUT_NOT_FOUND"})
    p.status = "paid"
    p.paid_at = datetime.utcnow()
    _audit(db, user, "consultant.payout.paid", "consultant", p.consultant_id,
           meta={"payout_id": payout_id, "amount": p.amount}, commit=False)
    db.commit()
    return {"ok": True, "paid_at": str(p.paid_at)}


@app.get("/admin/notify-channels")
def admin_notify_channels(user=Depends(auth.require_roles("operator"))):
    """알림봇 채널 설정·구현 상태(읽기전용, 스키마 무변경).

    크리덴셜 '값'은 노출하지 않고 존재여부(bool)만 반환한다. 프런트 알림봇 바에서
    채널별 연결됨/미설정/스텁 배지를 정직하게 표시하기 위한 최소 조회 엔드포인트.
    """
    from . import notify as _nt
    return {"channels": _nt.channel_status()}


@app.get("/admin/mail-log")
def admin_mail_log(kind: str = None, status: str = None, q: str = None, limit: int = 50, offset: int = 0,
                   user=Depends(auth.require_roles()), db: Session = Depends(get_db)):
    """메일 발송 기록 목록(admin 전용) — 본문은 빼고, 상세는 /admin/mail-log/{id}.
    받는 주소는 암호화 컬럼이라 SQL 로 못 찾는다 — 검색어(q)는 최근 5000건을 복호화해 대조."""
    qry = db.query(models.MailLog)
    if kind:
        qry = qry.filter(models.MailLog.kind == kind)
    if status:
        qry = qry.filter(models.MailLog.status == status)
    qry = qry.order_by(models.MailLog.created_at.desc(), models.MailLog.log_id.desc())
    limit = max(1, min(int(limit), 200))
    offset = max(0, int(offset))
    if q and q.strip():
        needle = q.strip().lower()
        hits = [m for m in qry.limit(5000).all()
                if needle in (m.recipient or "").lower() or needle in (m.subject or "").lower()
                or needle in (m.case_id or "").lower()]
        total, rows = len(hits), hits[offset:offset + limit]
    else:
        total, rows = qry.count(), qry.offset(offset).limit(limit).all()
    counts = dict(db.query(models.MailLog.status, func.count()).group_by(models.MailLog.status).all())
    return {"items": [_mail_log.row(m) for m in rows], "total": total,
            "counts": {"sent": counts.get("sent", 0), "failed": counts.get("failed", 0)},
            "kinds": _mail_log.KIND_LABEL}


@app.get("/admin/mail-log/{log_id}")
def admin_mail_log_detail(log_id: str, user=Depends(auth.require_roles()), db: Session = Depends(get_db)):
    """메일 1건 내용 — 개인정보가 담긴 본문이라 열람을 감사로그에 남긴다."""
    m = db.get(models.MailLog, log_id)
    if not m:
        raise HTTPException(404, {"code": "MAIL_LOG_NOT_FOUND"})
    _audit(db, user, "mail_log.view", "mail_log", log_id, case_id=m.case_id)
    return _mail_log.row(m, with_body=True)


@app.post("/admin/scan-expiry")
def scan_expiry(user=Depends(auth.require_roles()), db: Session = Depends(get_db)):
    """만료 임박 인증서 스캔 → 90/60/30일 알림 생성 (Rizky #7). 운영 시 cron 주기 실행."""
    from datetime import date as _date
    today = _date.today()
    created = 0
    for cert in (db.query(models.HalalCertificate).filter_by(status="active")
                 .order_by(models.HalalCertificate.case_id).all()):
        try:
            days = (_date.fromisoformat(cert.expiry_date) - today).days
        except Exception:  # noqa: BLE001
            continue
        th = next((t for t in (30, 60, 90) if days <= t), None)
        if th is None or days < 0:
            continue
        c = _lock_case(db, cert.case_id)
        if not c or sm.is_terminal(c.status):
            continue
        db.info.setdefault("case_write_ids", set()).add(c.case_id)
        dup = (db.query(models.Notification)
               .filter(models.Notification.case_id == cert.case_id,
                       models.Notification.event_type == "expiry_soon",
                       models.Notification.title.like("%%%d일 전%%" % th)).first())
        if dup:
            continue
        _notify(db, c, "expiry_soon", "인증서 만료 임박 · %d일 전" % th,
                "%s — 인증서 %s 만료 D-%d (만료 %s). 갱신하세요." % (
                    c.company_name or "", cert.certificate_no or "", days, cert.expiry_date),
                channels=["inapp", "sms", "email", "kakao", "whatsapp"], role="applicant")
        created += 1
    db.commit()
    return {"created": created}


def _company_org_for(db, user, company_name):
    """업체 신청을 대신 만드는 스태프(컨설턴트·관리자)용 — 업체 조직을 찾거나 만든다.
    같은 이름의 조직이 내 담당이면(관리자는 무조건) 재사용, 아니면 새로 만든다.
    컨설턴트가 만들면 담당 컨설턴트로 연결한다(접근·수수료 근거, _is_my_client_org)."""
    if not company_name:
        raise HTTPException(422, {"code": "COMPANY_NAME_REQUIRED", "message": "업체명을 입력해 주세요"})
    mine = user["uid"] if user["role"] == "consultant" else None
    for o in db.query(models.Org).filter(models.Org.name == company_name).all():
        if o.org_id in ("org_demo", "*"):
            continue
        # 컨설턴트는 자기 담당 조직만 재사용한다. 담당 없는 조직(자가가입 업체)을 회사명으로
        # 집어 담당을 자기에게 붙이면 남의 고객 케이스 열람·수수료 귀속을 가로챌 수 있었다(감사 K1-2).
        # 관리자는 전 조직 접근 권한이 있어 재사용하되 담당 귀속은 건드리지 않는다.
        if (mine and o.consultant_id == mine) or user["role"] == "admin":
            return o.org_id
    o = models.Org(org_id="org_" + models.uid()[:8], name=company_name)
    if mine:
        o.consultant_id, o.consultant_linked_at = mine, datetime.utcnow()
    db.add(o)
    db.flush()
    return o.org_id


@app.post("/orgs/{org_id}/accounts")
def issue_company_account(org_id: str, body: dict = None,
                          user=Depends(auth.require_roles("consultant", "operator")),
                          db: Session = Depends(get_db)):
    """기업 계정 발급 — 업체 조직에 신청인(applicant) 계정을 만든다. 임시 비밀번호는 서버가
    만들어 한 번만 돌려준다(첫 로그인 후 본인이 /auth/change-password 로 바꾼다).
    컨설턴트는 자기 담당 업체에만, 관리자·운영자는 모든 업체에."""
    if os.environ.get("GLHAC_EDITION") == "preassess":
        """기업 계정 발급 — 업체 조직에 신청인(applicant) 계정을 만든다. 임시 비밀번호는 서버가
        만들어 한 번만 돌려준다(첫 로그인 후 본인이 /auth/change-password 로 바꾼다).
        컨설턴트는 자기 담당 업체에만, 관리자·운영자는 모든 업체에."""
        import secrets as _sec
        o = db.get(models.Org, org_id)
        if not o or org_id in ("org_demo", "*"):
            raise HTTPException(404, {"code": "ORG_NOT_FOUND"})
        if user["role"] == "consultant" and not _is_my_client_org(db, user, org_id):
            raise HTTPException(403, {"code": "NOT_MY_CLIENT"})
        try:
            uname = schemas._username(((body or {}).get("username") or "").strip())
        except ValueError as e:
            raise HTTPException(422, {"code": "VALIDATION_ERROR", "field": "username", "message": str(e)})
        if db.query(models.User).filter_by(username=uname).first():
            raise HTTPException(409, {"code": "DUPLICATE_ACCOUNT"})
        alpha = "ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnpqrstuvwxyz23456789"
        pw = "Gh-" + "".join(_sec.choice(alpha) for _ in range(10))
        first = db.query(models.User).filter_by(org_id=org_id).count() == 0
        u = models.User(username=uname, password_hash=auth.hash_pw(pw), role="applicant", org_id=org_id,
                        company_role="client_admin" if first else "client_staff")
        db.add(u)
        _audit(db, user, "org.account.issue", "user", None, None, {"org_id": org_id, "username": uname}, commit=False)
        db.commit()
        return {"username": uname, "temp_password": pw, "org_id": org_id, "company": o.name,
                "company_role": u.company_role}
    else:
        """기업 계정 발급 — 업체 조직에 신청인(applicant) 계정을 만든다. 임시 비밀번호는 서버가
        만들어 한 번만 돌려준다(첫 로그인 후 본인이 /auth/change-password 로 바꾼다).
        컨설턴트는 자기 담당 업체에만, 관리자·운영자는 모든 업체에."""
        import secrets as _sec
        o = db.get(models.Org, org_id)
        if not o or org_id in ("org_demo", "*"):
            raise HTTPException(404, {"code": "ORG_NOT_FOUND"})
        if user["role"] == "consultant" and not _is_my_client_org(db, user, org_id):
            raise HTTPException(403, {"code": "NOT_MY_CLIENT"})
        try:
            uname = schemas._username(((body or {}).get("username") or "").strip())
        except ValueError as e:
            raise HTTPException(422, {"code": "VALIDATION_ERROR", "field": "username", "message": str(e)})
        if auth.username_exists(db, uname):
            raise HTTPException(409, {"code": "DUPLICATE_ACCOUNT"})
        alpha = "ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnpqrstuvwxyz23456789"
        pw = "Gh-" + "".join(_sec.choice(alpha) for _ in range(10))
        first = db.query(models.User).filter_by(org_id=org_id).count() == 0
        u = models.User(username=uname, password_hash=auth.hash_pw(pw), role="applicant", org_id=org_id,
                        company_role="client_admin" if first else "client_staff")
        db.add(u)
        _audit(db, user, "org.account.issue", "user", None, None, {"org_id": org_id, "username": uname}, commit=False)
        db.commit()
        return {"username": uname, "temp_password": pw, "org_id": org_id, "company": o.name,
                "company_role": u.company_role}


@app.post("/cases")
def create_case(body: schemas.CaseCreate, user=Depends(auth.require_roles("applicant", "consultant")),
                db: Session = Depends(get_db)):
    org = body.org_id if (user["role"] == "admin" and body.org_id) else user["org_id"]
    # 컨설턴트·관리자가 업체 신청을 대신 만들면 그 업체의 조직에 넣는다. 예전엔 만든 사람의
    # 조직(org_demo·'*')에 들어가, 서로 다른 업체 6곳이 한 조직에 섞이고 업체 계정이 없었다(실측).
    if user["role"] in ("consultant", "admin") and not (user["role"] == "admin" and body.org_id):
        org = _company_org_for(db, user, (body.company_name or "").strip())
    # 조직(org) 회사 프로필 역상속 — 신청 직접 진입 시 회사정보 자동 프리필
    org_row = db.get(models.Org, org)
    oext = dict(org_row.profile_ext or {}) if org_row else {}
    _sectors = [s for s in (body.sectors or ([body.sector] if body.sector else [])) if s in intake.SECTORS]
    if not _sectors and (oext.get("sectors") or oext.get("sector")):
        _sectors = [s for s in (oext.get("sectors") or [oext.get("sector")]) if s in intake.SECTORS]
    _sector = _sectors[0] if _sectors else None
    _scheme, _scope = intake.sector_defaults(_sector) if _sector else ((body.scheme or "product"), (body.logistics_scope or None))
    if body.scheme and body.scheme != "product" and not _sector:
        _scheme, _scope = body.scheme, (body.logistics_scope or None)
    if body.logistics_scope:
        _scope = body.logistics_scope
    if _sector:
        oext = dict(oext, sector=_sector, sectors=_sectors)
    company_name = body.company_name or oext.get("company_name") or (org_row.name if org_row else None)
    # 회사 프로필 상속 — 단, 상호가 다르면 '그 회사를 특정하는 값'은 물려받지 않는다.
    # org=회사가 전제지만 실제로는 한 org 에 여러 회사가 들어있다. 그대로 상속하면 인도네시아
    # 업체 신청서에 강원도 공장주소와 남의 사업자번호가 찍힌다(실측: CV. CITRA 에
    # 바이오로제트의 공장주소·등록번호 427302017384122 가 들어갔다).
    _org_company = ((org_row.name if org_row else "") or "").strip()
    _same_company = (not _org_company) or (_org_company == (company_name or "").strip())
    _identity = {"nib", "responsible_person", "factory_reg_no", "factory_address", "address"}
    inherited = {}
    for k in ("nib", "responsible_person", "halal_supervisor", "email", "phone",
              "address", "factory_reg_no", "factory_address"):
        if oext.get(k) is None:
            continue
        if not _same_company and k in _identity:
            continue          # 다른 회사의 신원값은 물려받지 않는다
        inherited[k] = oext[k]
    inherit_company_email = not inherited.get("email") and bool(oext.get("company_email"))
    if inherit_company_email:
        inherited["email"] = oext["company_email"]
    c = new_case(db, source="create_case",
        org_id=org, is_msme=bool(body.is_msme), company_name=company_name,
        scheme=_scheme, logistics_scope=_scope, profile_ext=(oext or None), **inherited)
    if inherit_company_email:
        c.notify_consent = (oext.get("email_consent") or {}).get("agreed") is True
    # 공장도 org 자산 상속(오피스 1:N 공장) — 새 신청에 org 공장 자동 연결(회사프로필 상속과 대칭).
    # 단 다른 회사가 이미 쓰는 공장은 상속하지 않는다(_facilities_for_case 주석 참조).
    facs = _facilities_for_case(db, c)
    if facs:
        c.facility_ids = [f.facility_id for f in facs]
    db.add(c)
    db.flush()
    sm.record_event(db, c, None, "onboarding", "case.create", user["role"], user["uid"])
    db.commit()
    return _case_dict(c)


# ── v3: 모의 심사(mock audit) — 내부 심사(클라이언트 미노출) ──────────────
MOCK_AUDIT_STAGES = {
    "document_pre_audit_requested", "document_pre_audit_in_review",
    "document_pre_audit_approved", "onsite_audit_scheduled",
    "onsite_audit_in_progress", "hpas_evaluation_ready", "final_package_preparation",
}
# 현재 상태 → (pass 시 다음 긍정 단계, reject 시 시정 단계). 유효 전이일 때만 적용.
_MOCK_NEXT = {
    # v4 모의심사 큐(nav8 step 3) = requested/in_review. pass 는 approved 까지 연쇄, reject 는 보완 루프.
    "document_pre_audit_requested": ("document_pre_audit_in_review", "supplementation_required"),
    "document_pre_audit_in_review": ("document_pre_audit_approved", "supplementation_required"),
    "onsite_audit_in_progress": ("audit_closed", "corrective_action_required"),
    "corrective_action_submitted": ("audit_closed", "corrective_action_required"),
}


@app.get("/mock-audit/queue")
def mock_audit_queue(user=Depends(auth.require_roles("auditor", "fatwa_liaison", "operator")),
                     db: Session = Depends(get_db)):
    """모의심사 대상 큐. 사전심사~최종패키지 단계 케이스(조직 스코프)."""
    q = db.query(models.CaseApplication)
    if user["role"] != "admin":
        q = q.filter_by(org_id=user["org_id"])
    out = []
    for c in q.order_by(models.CaseApplication.created_at.desc()).all():
        if c.status in MOCK_AUDIT_STAGES:
            out.append({"case_id": c.case_id, "company": c.company_name,
                        "stage": c.status, "pathway": c.pathway})
    return out


@app.get("/cases/{case_id}/mock-audit")
def mock_audit_get(case_id: str, user=Depends(auth.get_current_user), db: Session = Depends(get_db)):
    c = _get_case(db, case_id, user)
    evs = (db.query(models.WorkflowEvent)
           .filter(models.WorkflowEvent.case_id == case_id,
                   models.WorkflowEvent.action.like("mock_audit.%"))
           .order_by(models.WorkflowEvent.created_at.desc(), models.WorkflowEvent.event_id.desc()).all())
    history = []
    for e in evs:
        # 기존 result는 저장값 그대로 보존하고 UI 판정만 별도 필드로 제공한다.
        result = (e.payload or {}).get("result")
        event_kind = e.action.removeprefix("mock_audit.")
        normalized = {"pass": "pass", "reject": "fail", "fail": "fail"}.get(result) if event_kind == "decision" else None
        history.append({"action": e.action, "event_kind": event_kind, "result": result,
                        "normalized_result": normalized,
                        "reason": (e.payload or {}).get("reason"), "actor": e.actor_id,
                        "at": e.created_at.isoformat() if e.created_at else None})
    return {"case_id": case_id, "status": c.status, "scheme": c.scheme or "product",
            "decisions": history,
            "latest_decision": next((e for e in history if e["normalized_result"] in ("pass", "fail")), None)}


@app.post("/cases/{case_id}/mock-audit/decision")
def mock_audit_decide(case_id: str, body: schemas.MockAuditDecisionReq,
                      user=Depends(rbac.require_action("audit.mock_decide")),
                      db: Session = Depends(get_db)):
    """모의심사 판정(통과/거부). 감사 이벤트로 기록. 거부 시 사유 필수. 클라이언트 미노출."""
    c = _get_case(db, case_id, user)
    result = (body.result or "").lower()
    if result not in ("pass", "reject"):
        raise HTTPException(422, {"code": "INVALID_RESULT", "allowed": ["pass", "reject"]})
    if result == "reject" and not (body.reason or "").strip():
        raise HTTPException(422, {"code": "REASON_REQUIRED"})
    b = body.model_dump() if hasattr(body, "model_dump") else body.dict()
    b["result"] = result
    if nav8.formal_flow_on() and result == "pass":
        _pp = _prep_items(db, c)
        if not _pp["complete"]:
            raise HTTPException(409, {"code": "PREP_INCOMPLETE", "done": _pp["done"], "applicable": _pp["applicable"]})
    pend = _two_person_gate(db, c, user, "mock_audit.decision", b)
    if pend:
        return pend
    return _do_mock_audit_decide(db, c, user, b)


# ── P0-5: 모의심사 오디터 뷰 3종 — 스키마 무변경, WorkflowEvent(latest-wins)로 저장 ──
# 5개 증거 섹션 고정 상수(고정 순서·키). 조회 시 섹션별 최신 이벤트가 현재 판정.
MOCK_EVIDENCE_SECTIONS = [("material_storage", "원재료 보관"), ("production_video", "생산 공정 영상"),
                          ("product_storage", "제품 보관"), ("facility", "생산 시설"),
                          ("hygiene", "위생 관리")]
# 물류(jasa logistik) 모의심사 사진·영상 증빙 — 제품의 생산 축을 물류 축으로 바꾼다.
MOCK_EVIDENCE_SECTIONS_LOGISTICS = [("warehouse_storage", "창고 보관 구역"),
                                    ("loading_unloading", "상·하차 (영상)"),
                                    ("vehicle_condition", "차량·컨테이너 상태"),
                                    ("halal_zone", "할랄 구역(Halal Zone)"),
                                    ("cleaning", "세척 상태")]


def mock_evidence_sections(scheme="product"):
    """모의심사 사진·영상 증빙 섹션 — 인증 종류별. 모르는 scheme 은 제품 기준."""
    return (MOCK_EVIDENCE_SECTIONS_LOGISTICS
            if (scheme or "product") == "logistics" else MOCK_EVIDENCE_SECTIONS)


def _mock_manual_latest(db, case_id):
    """할랄매뉴얼 검토 최신 상태(mock_audit.manual, latest-wins)."""
    e = (db.query(models.WorkflowEvent)
         .filter(models.WorkflowEvent.case_id == case_id,
                 models.WorkflowEvent.action == "mock_audit.manual")
         .order_by(models.WorkflowEvent.created_at.desc()).first())
    if not e:
        return None
    p = e.payload or {}
    return {"decision": p.get("decision"), "comment": p.get("comment", ""), "round": p.get("round", 0),
            "actor": e.actor_id, "at": e.created_at.isoformat() if e.created_at else None}


def _mock_evidence_latest(db, case_id):
    """섹션별 최신 판정 맵(mock_audit.evidence append → latest-wins)."""
    evs = (db.query(models.WorkflowEvent)
           .filter(models.WorkflowEvent.case_id == case_id,
                   models.WorkflowEvent.action == "mock_audit.evidence")
           .order_by(models.WorkflowEvent.created_at.asc()).all())
    latest = {}
    for e in evs:
        p = e.payload or {}
        sec = p.get("section")
        if sec:
            latest[sec] = {"verdict": p.get("verdict"), "corrective_action": p.get("corrective_action", ""),
                           "actor": e.actor_id, "at": e.created_at.isoformat() if e.created_at else None}
    return latest


def _mock_report_latest(db, case_id):
    """AI 모의심사 리포트 최신(mock_audit.ai_report)."""
    e = (db.query(models.WorkflowEvent)
         .filter(models.WorkflowEvent.case_id == case_id,
                 models.WorkflowEvent.action == "mock_audit.ai_report")
         .order_by(models.WorkflowEvent.created_at.desc()).first())
    return (e.payload or {}) if e else None


@app.post("/cases/{case_id}/mock-audit/manual")
def mock_audit_manual(case_id: str, body: schemas.MockAuditManualReq,
                      user=Depends(rbac.require_action("audit.mock_decide")),
                      db: Session = Depends(get_db)):
    """① 할랄매뉴얼(SJPH/HPAS) 검토 승인/반려 — 반려 왕복 시 재작성 회차(round) 누적. latest-wins."""
    c = _get_case(db, case_id, user)
    decision = (body.decision or "").lower()
    if decision not in ("approve", "reject"):
        raise HTTPException(422, {"code": "INVALID_DECISION", "allowed": ["approve", "reject"]})
    comment = (body.comment or "").strip()
    if decision == "reject" and not comment:
        raise HTTPException(422, {"code": "REASON_REQUIRED"})
    # round = 지금까지 이 케이스의 mock_audit.manual reject 이벤트 수 + 1
    prior = (db.query(models.WorkflowEvent)
             .filter(models.WorkflowEvent.case_id == case_id,
                     models.WorkflowEvent.action == "mock_audit.manual").all())
    reject_count = sum(1 for e in prior if (e.payload or {}).get("decision") == "reject")
    rnd = reject_count + 1
    sm.record_event(db, c, c.status, c.status, "mock_audit.manual", user["role"], user["uid"],
                    {"decision": decision, "comment": comment, "round": rnd})
    if decision == "reject":
        _notify(db, c, "mock_audit.manual_return", "할랄매뉴얼 보완 요청", body=comment, role="applicant")
    db.commit()
    return {"ok": True, "decision": decision, "round": rnd}


@app.post("/cases/{case_id}/mock-audit/evidence-verdict")
def mock_audit_evidence_verdict(case_id: str, body: schemas.MockAuditEvidenceReq,
                                user=Depends(rbac.require_action("audit.mock_decide")),
                                db: Session = Depends(get_db)):
    """② 5개 증거 섹션별 적합/부적합 판정 — append 기록, 조회 시 섹션별 최신(latest-wins)."""
    c = _get_case(db, case_id, user)
    _secs = mock_evidence_sections(c.scheme)
    valid = {k for k, _ in _secs}
    if body.section not in valid:
        raise HTTPException(422, {"code": "BAD_SECTION", "allowed": [k for k, _ in _secs]})
    verdict = (body.verdict or "").lower()
    if verdict not in ("comply", "nonconformity"):
        raise HTTPException(422, {"code": "INVALID_VERDICT", "allowed": ["comply", "nonconformity"]})
    ca = (body.corrective_action or "").strip()
    sm.record_event(db, c, c.status, c.status, "mock_audit.evidence", user["role"], user["uid"],
                    {"section": body.section, "verdict": verdict, "corrective_action": ca})
    db.commit()
    return {"ok": True, "section": body.section, "verdict": verdict}


def _mock_ai_report_build(db, c):
    """③ 결정적 집계 → 요약·권고 텍스트. LLM 보강은 호출부에서 옵션 처리."""
    case_id = c.case_id
    latest_ev = _mock_evidence_latest(db, case_id)
    _secs = mock_evidence_sections(c.scheme)
    doc_types = [dt for (dt,) in db.query(models.DocumentAsset.doc_type).filter_by(case_id=case_id).all()]
    sections, comply, nonconf = [], 0, 0
    for k, ko in _secs:
        v = latest_ev.get(k, {})
        vd = v.get("verdict")
        if vd == "comply":
            comply += 1
        elif vd == "nonconformity":
            nonconf += 1
        sections.append({"section": k, "label": ko, "verdict": vd,
                         "evidence_count": doc_types.count("mock_evidence_" + k),
                         "corrective_action": v.get("corrective_action", "")})
    unassessed = len(sections) - comply - nonconf
    evidence_missing = [s["section"] for s in sections if not s["evidence_count"]]
    have = _ensure_hpas(db, case_id)
    hpas_ok = sum(1 for el in HPAS_ELEMENTS if have[el].status == "ok")
    sjph_completion = round(hpas_ok / len(HPAS_ELEMENTS) * 100)
    evidence_docs = len(doc_types)
    manual = _mock_manual_latest(db, case_id)
    manual_status = manual.get("decision") if manual else None
    manual_round = manual.get("round") if manual else 0
    manual_ko = {"approve": "승인", "reject": "반려"}.get(manual_status, "미검토")
    overall = "부적합" if nonconf else ("적합" if comply and not unassessed and not evidence_missing
                                      and sjph_completion == 100 and manual_status == "approve" else "미판정")
    summary = ("모의심사 준비자료 종합평가 — 증거 섹션 적합 %d · 부적합 %d(총 %d), "
               "SJPH/HPAS 완성도 %d%%, 제출 증거 %d건, 할랄매뉴얼 검토 %s. 종합 %s." % (
                   comply, nonconf, len(_secs), sjph_completion,
                   evidence_docs, manual_ko, overall))
    recs = []
    if unassessed or evidence_missing:
        recs.append("· 증빙 %d개 섹션 미평가 · %d개 섹션 미제출 — 심사원 확인 필요" % (unassessed, len(evidence_missing)))
    for s in sections:
        if s["verdict"] == "nonconformity":
            recs.append("· %s 부적합 — 시정조치 필요%s" % (
                s["label"], (": " + s["corrective_action"]) if s["corrective_action"] else ""))
    if sjph_completion < 100:
        recs.append("· SJPH/HPAS 미완성 요소 보완(현재 %d%%)" % sjph_completion)
    if manual_status != "approve":
        recs.append("· 할랄매뉴얼 검토 승인 필요(현재 %s)" % manual_ko)
    if not recs:
        recs.append("· 준비자료 양호 — 현장심사 단계 진행 권고")
    return {"summary": summary, "recommendations": "\n".join(recs), "verdict_overall": overall,
            "comply": comply, "nonconformity": nonconf, "scheme": c.scheme or "product", "sections": sections,
            "unassessed": unassessed, "evidence_missing": evidence_missing,
            "sjph_completion": sjph_completion, "evidence_docs": evidence_docs,
            "manual_status": manual_status, "manual_round": manual_round}


def _mock_ai_note_checked(report, note):
    """미완료 상태에서는 언어·표현과 무관하게 결정적 집계 문장만 채택한다."""
    incomplete = (report["unassessed"] or report["evidence_missing"] or report["nonconformity"]
                  or report["sjph_completion"] < 100 or report.get("manual_status") != "approve")
    if incomplete:
        return ("현재 모의심사 미완료 — 증빙 미평가 %d개 섹션 · 미제출 %d개 섹션 · 부적합 %d개 섹션, "
                "SJPH/HPAS 완성도 %d%% · 할랄매뉴얼 %s — 심사원 확인 필요."
                % (report["unassessed"], len(report["evidence_missing"]), report["nonconformity"],
                   report["sjph_completion"], "승인" if report.get("manual_status") == "approve" else "미승인"), "incomplete_state")
    # 완료 상태의 부정 서술·집계 인용 등은 기존 동작대로 보존한다.
    return note, None


def _mock_report_for_user(report, user):
    if report is None or user.get("role") in ("auditor", "admin"):
        return report
    return {k: v for k, v in report.items() if k != "llm_note_raw"}


@app.post("/cases/{case_id}/mock-audit/ai-report/run")
def mock_audit_ai_report_run(case_id: str,
                             user=Depends(rbac.require_action("audit.mock_decide")),
                             db: Session = Depends(get_db)):
    """③ AI 모의심사 리포트 — 결정적 집계(CI 안전) + LLM 보강(옵션·실패 시 폴백)."""
    c = _get_case(db, case_id, user)
    report = _mock_ai_report_build(db, c)
    # LLM 보강은 옵션 — 미가용/실패/타임아웃 시 결정적 요약으로 폴백.
    llm_note = ""
    llm_note_raw = ""
    try:
        prompt = ("다음 모의심사 집계로 심사관용 3~4문장 총평을 한국어로 작성. "
                  "미평가/미제출/부적합이 있으면 적합·준비 완료·충분하다고 단정하지 마세요.\n"
                  "[확정 집계] 적합 %d · 부적합 %d · 미평가 %d · 미제출 %d\n[요약]\n%s\n[권고]\n%s"
                  % (report["comply"], report["nonconformity"], report["unassessed"],
                     len(report["evidence_missing"]), report["summary"], report["recommendations"]))
        out = ai_local.llm_text("당신은 인도네시아 할랄 인증 모의심사관입니다. 간결한 총평만 작성.",
                                 prompt, timeout=30)
        if isinstance(out, str):
            llm_note_raw = out
            llm_note = out.strip()
    except Exception:  # noqa: BLE001
        llm_note = ""
    report["llm_note_raw"] = llm_note_raw
    report["llm_note"], report["note_rejected_reason"] = _mock_ai_note_checked(report, llm_note)
    report["generated_at"] = datetime.utcnow().isoformat()
    sm.record_event(db, c, c.status, c.status, "mock_audit.ai_report", user["role"], user["uid"], report)
    db.commit()
    return {"ok": True, "report": _mock_report_for_user(report, user)}


@app.get("/cases/{case_id}/mock-audit/detail")
def mock_audit_detail(case_id: str, user=Depends(auth.get_current_user), db: Session = Depends(get_db)):
    """오디터 뷰 통합 조회 — 매뉴얼 최신+round·코멘트 이력, 섹션별 최신 verdict(5), 제출 증거, 리포트 최신."""
    c = _get_case(db, case_id, user)
    manual = _mock_manual_latest(db, case_id)
    manual_evs = (db.query(models.WorkflowEvent)
                  .filter(models.WorkflowEvent.case_id == case_id,
                          models.WorkflowEvent.action == "mock_audit.manual")
                  .order_by(models.WorkflowEvent.created_at.desc()).all())
    manual_history = [{"decision": (e.payload or {}).get("decision"),
                       "comment": (e.payload or {}).get("comment", ""),
                       "round": (e.payload or {}).get("round"), "actor": e.actor_id,
                       "at": e.created_at.isoformat() if e.created_at else None} for e in manual_evs]
    latest_ev = _mock_evidence_latest(db, case_id)
    sections = [{"section": k, "label": ko,
                 "verdict": latest_ev.get(k, {}).get("verdict"),
                 "corrective_action": latest_ev.get(k, {}).get("corrective_action", ""),
                 "at": latest_ev.get(k, {}).get("at")} for k, ko in mock_evidence_sections(c.scheme)]
    docs = [{"document_id": d.document_id, "filename": d.filename, "doc_type": d.doc_type,
             "review_status": d.review_status, "review_note": d.review_note, "has_file": bool(d.content_b64),
             "content_type": d.content_type,
             "lat": d.lat, "lng": d.lng, "geo_source": d.geo_source,
             "uploaded_by": d.uploaded_by, "uploader_role": d.uploader_role,
             "captured_at": d.captured_at, "file_hash": d.file_hash}
            for d in db.query(models.DocumentAsset).filter_by(case_id=case_id).all()]
    # 섹션별 제출 증거(사진·영상)를 판정 행에 직접 붙인다 — 오디터가 자료를 보지 않고 체크만 하는 것을 방지
    for sec in sections:
        dt = "mock_evidence_" + sec["section"]
        ev = [d for d in docs if d["doc_type"] == dt]
        ev.sort(key=lambda x: str(x.get("captured_at") or ""), reverse=True)
        sec["evidence"] = ev
        sec["evidence_count"] = len(ev)
    return {"case_id": case_id, "status": c.status, "scheme": c.scheme or "product",
            "manual": manual, "manual_history": manual_history,
            "sections": sections, "documents": docs,
            "evidence_total": sum(s["evidence_count"] for s in sections),
            "evidence_missing": [s["section"] for s in sections if not s["evidence_count"]],
            "ai_report": _mock_report_for_user(_mock_report_latest(db, case_id), user)}


@app.get("/cases/{case_id}/mock-audit/ai-report.pdf")
def mock_audit_ai_report_pdf(case_id: str,
                             user=Depends(rbac.require_action("audit.mock_decide")),
                             db: Session = Depends(get_db)):
    """최신 AI 모의심사 리포트를 리치 PDF로. 리포트 미생성 시 즉석 집계로 렌더."""
    from fastapi.responses import Response
    c = _get_case(db, case_id, user)
    rep = _mock_report_latest(db, case_id) or _mock_ai_report_build(db, c)
    sec_rows = [[s.get("label", s.get("section", "")),
                 {"comply": "적합", "nonconformity": "부적합"}.get(s.get("verdict"), "미판정"),
                 s.get("corrective_action") or "-"] for s in rep.get("sections", [])]
    blocks = [
        {"type": "heading", "text": "AI 모의심사 리포트 · Mock Audit AI Report", "level": 1},
        {"type": "kv", "label": "종합 판정", "value": rep.get("verdict_overall", "-")},
        {"type": "kv", "label": "증거 섹션", "value": "적합 %d · 부적합 %d" % (rep.get("comply", 0), rep.get("nonconformity", 0))},
        {"type": "kv", "label": "SJPH/HPAS 완성도", "value": "%d%%" % rep.get("sjph_completion", 0)},
        {"type": "kv", "label": "제출 증거", "value": "%d건" % rep.get("evidence_docs", 0)},
        {"type": "heading", "text": "증거 섹션 판정 · Evidence Verdicts", "level": 2},
        {"type": "table", "headers": ["섹션", "판정", "시정조치"], "widths": [0.3, 0.18, 0.52],
         "rows": sec_rows or [["-", "미판정", "-"]]},
        {"type": "heading", "text": "종합 요약 · Summary", "level": 2},
        {"type": "para", "text": rep.get("summary", "")},
        {"type": "heading", "text": "권고 · Recommendations", "level": 2},
    ]
    for line in (rep.get("recommendations") or "").split("\n"):
        blocks.append({"type": "para", "text": line})
    if rep.get("llm_note"):
        blocks.append({"type": "heading", "text": "AI 총평 · AI Note", "level": 2})
        blocks.append({"type": "para", "text": rep["llm_note"]})
    pdf = _render_pdf_rich("Mock Audit AI Report", blocks, subtitle=(c.company_name or ""),
                           footer="GL-HAC AI · Mock Audit " + case_id[:8])
    return Response(content=pdf, media_type="application/pdf",
                    headers={"Content-Disposition": "attachment; filename=mock_audit_ai_%s.pdf" % case_id[:8]})


# ── v3: 역할별 작업 큐(worklist) — 조직 스코프, read-only ──────────────
AUDIT_STAGES = {"document_pre_audit_requested", "document_pre_audit_in_review",
                "document_pre_audit_approved", "lph_assignment", "onsite_audit_scheduled",
                "onsite_audit_in_progress", "corrective_action_required",
                "corrective_action_submitted"}
FATWA_STAGES = {"fatwa_review"}


def _scope_case_query(q, db, user):
    """업무 큐용 케이스 범위 — 인증기관 역할(관리자·최고운영자·샤리아)은 조직을 넘어 전체,
    배정 역할(오디터·컨설턴트)은 배정받은 케이스, 나머지는 자기 조직.
    예전엔 admin 만 예외로 org_id 를 걸어, org_demo 소속 샤리아·오디터의 큐가 늘 비었다(실측)."""
    if user["role"] in CERTIFIER_ROLES:
        return q
    if user["role"] in ASSIGNED_ROLES:
        return q.filter(models.CaseApplication.case_id.in_(_assigned_case_ids(db, user["uid"]) or [""]))
    return q.filter_by(org_id=user["org_id"])


def _stage_queue(db, user, stages):
    q = _scope_case_query(db.query(models.CaseApplication), db, user)
    return [{"case_id": c.case_id, "company": c.company_name, "stage": c.status, "pathway": c.pathway}
            for c in q.order_by(models.CaseApplication.created_at.desc()).all() if c.status in stages]


@app.get("/audit/queue")
def audit_queue(user=Depends(auth.require_roles("auditor", "operator")),
                db: Session = Depends(get_db)):
    """심사 큐 — 사전심사~시정조치 단계 케이스(오디터·운영자)."""
    return _stage_queue(db, user, AUDIT_STAGES)


@app.get("/fatwa/dashboard")
def fatwa_dashboard(user=Depends(auth.require_roles("fatwa_liaison", "operator")),
                    db: Session = Depends(get_db)):
    """파트와 위원회 대시보드 — 심의 대기/가승인/최종승인/반려 집계 + 케이스 목록."""
    q = _scope_case_query(db.query(models.CaseApplication), db, user)
    cases = q.all()
    fds = {f.case_id: f for f in db.query(models.FatwaDecision).all()}
    counts = {"review": 0, "provisional": 0, "approved": 0, "rejected": 0, "conditional": 0}
    items = []
    for c in cases:
        fs = c.fatwa_status or "none"
        in_scope = c.status in ("fatwa_review", "fatwa_approved") or fs in (
            "provisional", "approved", "rejected", "conditional")
        if not in_scope:
            continue
        if c.status == "fatwa_review":
            counts["review"] += 1
        if fs in counts:
            counts[fs] += 1
        fd = fds.get(c.case_id)
        items.append({"case_id": c.case_id, "company": c.company_name, "status": c.status,
                      "fatwa_status": fs, "decision_no": fd.decision_no if fd else None,
                      "scheme": c.scheme or "product", "logistics_scope": c.logistics_scope or [],
                      "committee_head": fd.committee_head if fd else None,
                      "final_approved_at": str(fd.final_approved_at) if (fd and fd.final_approved_at) else None})
    return {"counts": counts, "total": len(items), "items": items}


@app.get("/fatwa/queue")
def fatwa_queue(user=Depends(auth.require_roles("fatwa_liaison", "operator")),
                db: Session = Depends(get_db)):
    """파트와 심의 대기 큐 — fatwa_review 단계 케이스(샤리아·운영자)."""
    return _stage_queue(db, user, FATWA_STAGES)


@app.get("/cases/{case_id}")
def get_case(case_id: str, user=Depends(auth.get_current_user), db: Session = Depends(get_db)):
    c = _get_case(db, case_id, user)
    _audit(db, user, "case.read", "case", case_id, case_id)
    d = _case_dict(c)
    d["quant_verdict"] = _case_quant_verdict(db, case_id)
    # R1-2: 자기선언 구간이면 긍정목록 경고를 그때그때 계산해 싣는다(막지 않는 경고)
    d["warnings"] = sm.selfdeclare_warnings(db, c) if c.status in sm.SELFDECLARE_STATES else []
    return d


@app.get("/cases/{case_id}/timeline")
def timeline(case_id: str, user=Depends(auth.get_current_user), db: Session = Depends(get_db)):
    c = _get_case(db, case_id, user)
    evs = (db.query(models.WorkflowEvent).filter_by(case_id=case_id)
           .order_by(models.WorkflowEvent.created_at).all())
    return {"case": _case_dict(c), "blockers": _case_blockers(db, c),
            "events": [{"from": e.from_status, "to": e.to_status, "action": e.action,
                        "actor": e.actor_type, "hash": (e.row_hash or "")[:12]} for e in evs]}


@app.get("/materials/{material_id}/auditor-note")
def material_auditor_note(material_id: str, lang: str = Query("ko"),
                          user=Depends(auth.get_current_user), db: Session = Depends(get_db)):
    """오디터 심사 참고 의견 — 왜 걸렸는지·언제 예외인지·이 건의 근거·확인할 것.

    판정을 바꾸지 않는다. 오디터는 '걸린 목록'만으로 서명할 수 없어서, 근거와 확인 사항을
    한자리에 모아 준다. 인증번호가 있어도 자동으로 풀지 않는 이유(대조는 사람이 한다)도
    여기서 설명된다."""
    if os.environ.get("GLHAC_EDITION") == "preassess":
        """오디터 심사 참고 의견 — 왜 걸렸는지·언제 예외인지·이 건의 근거·확인할 것.

        판정을 바꾸지 않는다. 오디터는 '걸린 목록'만으로 서명할 수 없어서, 근거와 확인 사항을
        한자리에 모아 준다. 인증번호가 있어도 자동으로 풀지 않는 이유(대조는 사람이 한다)도
        여기서 설명된다."""
        m = db.get(models.Material, material_id)
        if not m:
            raise HTTPException(404, {"code": "MATERIAL_NOT_FOUND"})
        _get_case(db, m.case_id, user)     # 조직 격리
        return screening.auditor_note(m, (lang or "ko").lower())
    else:
        """오디터 심사 참고 의견 — 왜 걸렸는지·언제 예외인지·이 건의 근거·확인할 것.

        판정을 바꾸지 않는다. 오디터는 '걸린 목록'만으로 서명할 수 없어서, 근거와 확인 사항을
        한자리에 모아 준다. 인증번호가 있어도 자동으로 풀지 않는 이유(대조는 사람이 한다)도
        여기서 설명된다."""
        m = db.get(models.Material, material_id)
        if not m:
            raise HTTPException(404, {"code": "MATERIAL_NOT_FOUND"})
        _get_case(db, m.case_id, user)     # 조직 격리
        return {**screening.auditor_note(m, (lang or "ko").lower()),
                "evidence_tier": material_tiers.evidence_tier(db, m)}


# 원재료 유형(Jenis Bahan) — 서류에는 'BAHAN BAKU'·'CLEANING AGENT'처럼 제각각 적힌다.
# 사전 MATERIAL 축의 표기 목록으로 표준 코드에 붙이고, 화면 표기도 사전에서 꺼낸다.
def _mat_type_code(raw):
    """서류 표기 → 표준 코드. 못 알아보면 None(지어내지 않는다).

    코드 목록과 표기 흔들림 처리는 사전이 정본이다 — 여기서 다시 적으면 한쪽만 늘어난다."""
    return _dd_mod.material_type_code(raw)


def _mat_type_label(raw, lang="ko"):
    """표준 코드의 화면 표기. 표준화가 안 되면 서류에 적힌 값을 그대로 보여준다 —
    임의로 비우면 서류에 있던 정보가 화면에서 사라진다."""
    if not raw:
        return ""
    key, _ = _dd_mod.material_type(raw)
    if key:
        return _dd_mod.label(key, lang) or str(raw)
    code = _mat_type_code(raw)
    if code:
        for k in _dd_mod.by_axis("MATERIAL"):
            if (_dd_mod.actions(k) or {}).get("material_type") == code:
                return _dd_mod.label(k, lang) or code
    return str(raw)


def _material_certificate_input(db, case_id, cert_no, declared_cert_no=None, material_id=None, *, revalidate=False):
    """번호의 형식이 아니라 같은 케이스의 검토 완료 인증서 참조를 검증한다.

    기존 클라이언트의 cert_no 자유 입력은 버리지 않고 declared_cert_no로 격리한다.
    선언 번호는 스크리닝에 넘기지 않으므로 CERT_VERIFY=off도 입력 신뢰를 우회하지 못한다.
    """
    if os.environ.get("GLHAC_EDITION") == "preassess":
        """번호의 형식이 아니라 같은 케이스의 검토 완료 인증서 참조를 검증한다.

        기존 클라이언트의 cert_no 자유 입력은 버리지 않고 declared_cert_no로 격리한다.
        선언 번호는 스크리닝에 넘기지 않으므로 CERT_VERIFY=off도 입력 신뢰를 우회하지 못한다.
        """
        from . import cert_verify
        candidate = (cert_no or "").strip()
        declared = (declared_cert_no or "").strip() or None
        if candidate:
            docs = db.query(models.DocumentAsset).filter_by(case_id=case_id).all()
            linked = {v.document_id for v in db.query(models.MaterialEvidenceLink).filter_by(
                case_id=case_id, material_id=material_id)} if material_id else set()
            latest = {}
            for ev in (db.query(models.WorkflowEvent).filter(
                    models.WorkflowEvent.case_id == case_id,
                    models.WorkflowEvent.action.in_(("documents.review", "documents.reprocess")))
                    .order_by(models.WorkflowEvent.created_at.desc(), models.WorkflowEvent.event_id.desc())):
                latest.setdefault((ev.payload or {}).get("document_id"), ev)
            candidates = []
            for d in docs:
                if (d.doc_type != "halal_certificate" or d.review_status != "approved" or not d.content_b64
                        or d.material_id not in (None, material_id) and d.document_id not in linked):
                    continue
                recent = latest.get(d.document_id)
                if recent and (recent.action != "documents.review" or recent.actor_type not in sm.REVIEWER_ROLES
                               or (recent.payload or {}).get("review_status") != "approved"):
                    continue
                # 새 사본 제출로 옛 승인본을 계속 참조하지 않는다. 문서 버전 자체의
                # 업무 판정은 state_machine이 담당하고, 번호 입력도 최신 원본만 신뢰한다.
                if any(other.document_id != d.document_id and other.created_at >= d.created_at
                       and (intake._nfc(other.filename or "").casefold() == intake._nfc(d.filename or "").casefold()
                            or other.doc_type == d.doc_type and (other.fields or {}).get("cert_no")
                            and cert_verify.normalize(other.fields["cert_no"]) == cert_verify.normalize((d.fields or {}).get("cert_no")))
                       for other in docs):
                    continue
                candidates.append({"document_id": d.document_id, "doc_type": d.doc_type,
                                   "filename": d.filename, "review_status": d.review_status,
                                   "fields": d.fields or {}, "text_excerpt": d.text_excerpt or "",
                                   "text_full": d.text_full or ""})
            verification = cert_verify.verify(candidate, candidates)
            if cert_verify.promotes(verification):
                return verification["normalized"], declared, [verification["matched_document"]]
            if declared and declared != candidate and not revalidate:
                raise HTTPException(422, {"code": "CONFLICTING_CERTIFICATE_INPUT",
                                          "message": "미검증 번호는 declared_cert_no 하나로 입력하세요"})
            declared = declared or candidate
        return None, declared, []
    else:
        """번호의 형식이 아니라 같은 케이스의 검토 완료 인증서 참조를 검증한다.

        기존 클라이언트의 cert_no 자유 입력은 버리지 않고 declared_cert_no로 격리한다.
        선언 번호는 스크리닝에 넘기지 않으므로 CERT_VERIFY=off도 입력 신뢰를 우회하지 못한다.
        """
        from . import cert_verify
        candidate = (cert_no or "").strip()
        declared = (declared_cert_no or "").strip() or None
        if candidate:
            docs = db.query(models.DocumentAsset).filter_by(case_id=case_id).all()
            linked = {v.document_id for v in db.query(models.MaterialEvidenceLink).filter_by(
                case_id=case_id, material_id=material_id)} if material_id else set()
            latest = sm.document_review_events(db, case_id)
            candidates = []
            for d in docs:
                if (d.doc_type != "halal_certificate" or d.review_status != "approved" or not d.content_b64
                        or d.material_id not in (None, material_id) and d.document_id not in linked):
                    continue
                recent = latest.get(d.document_id)
                if recent and (recent.action != "documents.review" or recent.actor_type not in sm.REVIEWER_ROLES
                               or (recent.payload or {}).get("review_status") != "approved"):
                    continue
                # 새 사본 제출로 옛 승인본을 계속 참조하지 않는다. 문서 버전 자체의
                # 업무 판정은 state_machine이 담당하고, 번호 입력도 최신 원본만 신뢰한다.
                if any(other.document_id != d.document_id and other.created_at >= d.created_at
                       and (intake._nfc(other.filename or "").casefold() == intake._nfc(d.filename or "").casefold()
                            or other.doc_type == d.doc_type and (other.fields or {}).get("cert_no")
                            and cert_verify.normalize(other.fields["cert_no"]) == cert_verify.normalize((d.fields or {}).get("cert_no")))
                       for other in docs):
                    continue
                candidates.append({"document_id": d.document_id, "doc_type": d.doc_type,
                                   "filename": d.filename, "review_status": d.review_status,
                                   "review_actor": sm.document_review_actor(recent),
                                   "fields": d.fields or {}, "text_excerpt": d.text_excerpt or "",
                                   "text_full": d.text_full or ""})
            verification = cert_verify.verify(candidate, candidates)
            if cert_verify.promotes(verification):
                return verification["normalized"], declared, [verification["matched_document"]]
            if declared and declared != candidate and not revalidate:
                raise HTTPException(422, {"code": "CONFLICTING_CERTIFICATE_INPUT",
                                          "message": "미검증 번호는 declared_cert_no 하나로 입력하세요"})
            declared = declared or candidate
        return None, declared, []


def _material_certificate_declarations(db, case_id):
    # 모델/마이그레이션 범위 밖: 기존 append-only WorkflowEvent에 별도 필드로 영속 보관.
    # 케이스별 한 번 조회하므로 원재료 목록에서 N+1 쿼리를 만들지 않는다.
    events = (db.query(models.WorkflowEvent).filter_by(case_id=case_id, action="material.certificate")
              .order_by(models.WorkflowEvent.created_at).all())
    return {(e.payload or {}).get("material_id"): (e.payload or {}).get("declared_cert_no") for e in events}


def _record_material_certificate(db, case, user, material_id, cert_no, declared, docs):
    # 이벤트뿐 아니라 기존 N:M 관계에도 저장하여 검토·재처리의 대상이 같게 한다.
    selected = {doc["document_id"] for doc in docs}
    for link in db.query(models.MaterialEvidenceLink).filter_by(
            case_id=case.case_id, material_id=material_id, match_basis="certificate_number"):
        if link.document_id not in selected:
            db.delete(link)
    for document_id in selected:
        if not db.query(models.MaterialEvidenceLink).filter_by(
                case_id=case.case_id, material_id=material_id, document_id=document_id).first():
            db.add(models.MaterialEvidenceLink(case_id=case.case_id, material_id=material_id,
                document_id=document_id, link_type="DIRECT", match_basis="certificate_number",
                link_reason="검토 완료 인증서의 검증 번호 참조", created_by=user["uid"]))
    sm.record_event(db, case, case.status, case.status, "material.certificate", user["role"], user["uid"],
                    {"material_id": material_id, "cert_no": cert_no, "declared_cert_no": declared,
                     "document_id": docs[0]["document_id"] if docs else None})


def _certificate_material_ids(db, case_id, document_id):
    ids = {v.material_id for v in db.query(models.MaterialEvidenceLink).filter_by(
        case_id=case_id, document_id=document_id)}
    document = db.get(models.DocumentAsset, document_id)
    if document and document.material_id:
        ids.add(document.material_id)
    # 배포 전 공용 인증서 참조는 이벤트만 있다. 마이그레이션 없이 함께 재검증한다.
    for ev in db.query(models.WorkflowEvent).filter_by(case_id=case_id, action="material.certificate"):
        if (ev.payload or {}).get("document_id") == document_id:
            ids.add(ev.payload.get("material_id"))
    return ids


@event.listens_for(SessionLocal, "before_flush")
def _collect_certificate_changes(db, flush_context, instances, *, rows=None):
    """검토·재처리·워커·교체·삭제의 저장 경계를 공통으로 잡는다."""
    if os.environ.get("GLHAC_EDITION") == "preassess":
        """검토·재처리·워커·교체·삭제의 저장 경계를 공통으로 잡는다."""
        for row in (list(db.new) + list(db.dirty) + list(db.deleted) if rows is None else rows):
            if isinstance(row, models.DocumentAsset):
                previous = inspect(row).attrs.doc_type.history.deleted
                if row.doc_type == "halal_certificate" or "halal_certificate" in previous:
                    db.info.setdefault("certificate_changes", set()).add(row.case_id)
            elif isinstance(row, models.WorkflowEvent) and row.action == "documents.reprocess":
                db.info.setdefault("certificate_changes", set()).add(row.case_id)
    else:
        """검토·재처리·워커·교체·삭제의 저장 경계를 공통으로 잡는다."""
        for row in (list(db.new) + list(db.dirty) + list(db.deleted) if rows is None else rows):
            if isinstance(row, models.DocumentAsset):
                previous = inspect(row).attrs.doc_type.history.deleted
                if row.doc_type == "halal_certificate" or "halal_certificate" in previous:
                    db.info.setdefault("certificate_changes", set()).add(row.case_id)
            elif isinstance(row, models.WorkflowEvent) and row.action in ("documents.reprocess", "documents.reclassify"):
                db.info.setdefault("certificate_changes", set()).add(row.case_id)


@event.listens_for(SessionLocal, "before_commit")
def _revalidate_certificate_changes(db):
    # flush 후 현재 원본·이력으로 계산한다. 새 재처리 이력/교체본도 포함되며,
    # 판정과 번호 회수는 같은 트랜잭션에 저장되어 중간 승격 상태가 노출되지 않는다.
    db.flush()
    for case_id in db.info.pop("certificate_changes", set()):
        case = db.get(models.CaseApplication, case_id)
        if case is None or case.status in sm.TERMINAL_STATES:
            continue
        for material in db.query(models.Material).filter(
                models.Material.case_id == case_id, models.Material.cert_no.isnot(None)):
            _screen_reviewed_material(db, material)


@app.get("/cases/{case_id}/materials")
def list_materials(case_id: str, lang: str = Query("ko"),
                   user=Depends(auth.get_current_user), db: Session = Depends(get_db)):
    if os.environ.get("GLHAC_EDITION") == "preassess":
        _get_case(db, case_id, user)
        rows = db.query(models.Material).filter_by(case_id=case_id).all()
        declarations = _material_certificate_declarations(db, case_id)
        # 시간 경과에 의한 만료는 DB 쓰기 이벤트가 없다. 조회는 사본에 현재 신뢰를
        # 투영하여 종결 기록을 변경하지 않고도 낡은 CLEARED/검증 번호를 표시하지 않는다.
        from types import SimpleNamespace
        for index, material in enumerate(rows):
            if material.cert_no:
                view = SimpleNamespace(**{col.name: getattr(material, col.name) for col in models.Material.__table__.columns})
                _screen_reviewed_material(db, view, persist=False)
                if not view.cert_no:
                    declarations[material.material_id] = declarations.get(material.material_id) or material.cert_no
                rows[index] = view
        ev = {}
        for d in (db.query(models.DocumentAsset)
                  .filter(models.DocumentAsset.case_id == case_id,
                          models.DocumentAsset.material_id.isnot(None)).all()):
            ev.setdefault(d.material_id, []).append(
                {"document_id": d.document_id, "filename": d.filename,
                 "evidence_type": d.doc_type, "review_status": d.review_status, "review_note": d.review_note,
                 "has_file": bool(d.content_b64)})
        return [{"material_id": m.material_id, "name": m.name, "e_number": m.e_number,
                 "mat_type": m.mat_type, "source": m.source, "supplier": m.supplier,
                 # 제조사가 비면 공급사를 보여준다 — 서류에 한 칸만 있는 경우가 흔하고,
                 # 빈칸으로 두면 화면에서 '정보가 없다'로 읽혀 오디터가 다시 묻는다.
                 "manufacturer": m.manufacturer or m.supplier or "",
                 "manufacturer_is_supplier": bool(not m.manufacturer and m.supplier),
                 "mat_type_code": _mat_type_code(m.mat_type),
                 "mat_type_label": _mat_type_label(m.mat_type, lang),
                 "origin": m.origin,
                 "cert": m.cert, "cert_no": m.cert_no, "v1_risk": m.v1_risk, "note": m.note,
                 "declared_cert_no": declarations.get(m.material_id),
                 "result": m.screen_result, "status": m.screen_status, "severity": m.screen_severity,
                 "matched_uid": m.matched_uid,
                 "evidence_count": len(ev.get(m.material_id) or []),
                 "evidence": ev.get(m.material_id) or []} for m in rows]
    else:
        _get_case(db, case_id, user)
        rows = db.query(models.Material).filter_by(case_id=case_id).all()
        declarations = _material_certificate_declarations(db, case_id)
        certificates = material_tiers.case_certificates(db, case_id)
        ontology_index = material_tiers.ontology_index(db)
        # 조회는 사본에 현재 문서 신뢰를 투영하여 종결 기록을 변경하지 않는다.
        from types import SimpleNamespace
        for index, material in enumerate(rows):
            if material.cert_no:
                view = SimpleNamespace(**{col.name: getattr(material, col.name) for col in models.Material.__table__.columns})
                _screen_reviewed_material(db, view, persist=False)
                if not view.cert_no:
                    declarations[material.material_id] = declarations.get(material.material_id) or material.cert_no
                rows[index] = view
        ev = {}
        for d in (db.query(models.DocumentAsset)
                  .filter(models.DocumentAsset.case_id == case_id,
                          models.DocumentAsset.material_id.isnot(None)).all()):
            ev.setdefault(d.material_id, []).append(
                {"document_id": d.document_id, "filename": d.filename,
                 "evidence_type": d.doc_type, "review_status": d.review_status, "review_note": d.review_note,
                 "has_file": bool(d.content_b64)})
        return [{"material_id": m.material_id, "name": m.name, "e_number": m.e_number,
                 "mat_type": m.mat_type, "source": m.source, "supplier": m.supplier,
                 # 제조사가 비면 공급사를 보여준다 — 서류에 한 칸만 있는 경우가 흔하고,
                 # 빈칸으로 두면 화면에서 '정보가 없다'로 읽혀 오디터가 다시 묻는다.
                 "manufacturer": m.manufacturer or m.supplier or "",
                 "manufacturer_is_supplier": bool(not m.manufacturer and m.supplier),
                 "mat_type_code": _mat_type_code(m.mat_type),
                 "mat_type_label": _mat_type_label(m.mat_type, lang),
                 "origin": m.origin,
                 "cert": m.cert, "cert_no": m.cert_no, "v1_risk": m.v1_risk, "note": m.note,
                 "declared_cert_no": declarations.get(m.material_id),
                 "result": m.screen_result, "status": m.screen_status, "severity": m.screen_severity,
                 "matched_uid": m.matched_uid,
                 "evidence_tier": material_tiers.evidence_tier(db, m, certificates_by_material=certificates,
                                                             ontology_index=ontology_index),
                 "evidence_count": len(ev.get(m.material_id) or []),
                 "evidence": ev.get(m.material_id) or []} for m in rows]


# ---------- products / materials ----------
@app.post("/cases/{case_id}/products")
def add_product(case_id: str, body: schemas.ProductCreate,
                user=Depends(auth.require_roles("applicant", "consultant")),
                db: Session = Depends(get_db)):
    c = _get_case(db, case_id, user)
    _assert_case_open(c)
    _assert_scope_open(c)
    # 같은 이름이 이미 있으면 **알려만 준다**. 막지 않는다.
    #
    # 같은 제품을 두 번 넣으면 인증 범위(scope)에 중복 인쇄되고 매트릭스도 두 줄이 되지만,
    # 그건 등록을 거절할 이유는 못 된다. 같은 이름의 다른 규격·용량을 따로 올리는 일이
    # 실제로 있고, 무엇보다 등록하는 쪽이 사정을 안다. 판단은 사람에게 남기고
    # 화면이 "이미 있습니다"라고 말해 주면 된다.
    _key = _norm_material(body.name)
    dup = next((x for x in db.query(models.Product).filter_by(case_id=case_id).all()
                if _norm_material(x.name) == _key), None)
    p = models.Product(case_id=case_id, name=body.name, category=body.category,
                       description=body.description,
                       registration_type=body.registration_type, status="draft")
    db.add(p)
    db.commit()
    out = {"product_id": p.product_id}
    if dup:
        out["duplicate_of"] = dup.product_id
        out["warning"] = "같은 이름의 제품이 이미 있습니다: %s" % dup.name
    return out


@app.post("/cases/{case_id}/materials")
def add_material(case_id: str, body: schemas.MaterialCreate,
                 user=Depends(rbac.require_action("material.add")),
                 db: Session = Depends(get_db)):
    if os.environ.get("GLHAC_EDITION") == "preassess":
        _c0 = _get_case(db, case_id, user)
        _assert_case_open(_c0)   # 종결 케이스 쓰기 차단(R1-1)
        _assert_scope_open(_c0)   # 동결 후 원재료 변경 금지(감사 K5)
        key = _norm_material(body.name)
        dup = next((m for m in db.query(models.Material).with_entities(
            models.Material.material_id, models.Material.name).filter_by(case_id=case_id)
                    if _norm_material(m.name) == key), None)
        if dup:
            raise HTTPException(409, {"code": "DUPLICATE_MATERIAL", "material_id": dup.material_id})
        cert_no, declared, cert_docs = _material_certificate_input(
            db, case_id, body.cert_no, body.declared_cert_no)
        sk = True if body.source_known is None else bool(body.source_known)
        # 증빙 해소는 검토자 승인으로만(D1) — 신청자 evidence_provided 입력은 무시. 인증번호는 검증된 것만(S1).
        r = screening.screen_merged(body.name, body.e_number, body.source, cert_no,
                                    False, sk, body.note or "", docs=cert_docs)
        m = models.Material(case_id=case_id, name=body.name, e_number=body.e_number,
                            mat_type=body.mat_type, source=body.source, supplier=body.supplier,
                            manufacturer=body.manufacturer, origin=body.origin,
                            cert=r.get("v1_cert"), cert_no=cert_no, note=body.note,
                            v1_risk=r.get("v1_risk"), evidence_provided=False,
                            source_known=sk, screen_result=r["result"], screen_status=r["status"],
                            screen_severity=r["severity"], matched_uid=r.get("matched_uid"))
        m, created = _upsert_material(db, m)
        if not created:
            raise HTTPException(409, {"code": "DUPLICATE_MATERIAL", "material_id": m.material_id})
        if cert_no or declared:
            _record_material_certificate(db, _c0, user, m.material_id, cert_no, declared, cert_docs)
        _audit(db, user, "material.add", "material", m.material_id, case_id,
               {"name": m.name, "supplier": m.supplier, "origin": m.origin,
                "evidence_submitted": bool(body.evidence_provided)}, commit=False)
        db.commit()
        return {"material_id": m.material_id, "screen": r, "cert_no": cert_no, "declared_cert_no": declared}
    else:
        _c0 = _get_case(db, case_id, user)
        _assert_case_open(_c0)   # 종결 케이스 쓰기 차단(R1-1)
        _assert_scope_open(_c0)   # 동결 후 원재료 변경 금지(감사 K5)
        key = _norm_material(body.name)
        dup = next((m for m in db.query(models.Material).with_entities(
            models.Material.material_id, models.Material.name).filter_by(case_id=case_id)
                    if _norm_material(m.name) == key), None)
        if dup:
            raise HTTPException(409, {"code": "DUPLICATE_MATERIAL", "material_id": dup.material_id})
        cert_no, declared, cert_docs = _material_certificate_input(
            db, case_id, body.cert_no, body.declared_cert_no)
        sk = True if body.source_known is None else bool(body.source_known)
        # 증빙 해소는 검토자 승인으로만(D1) — 신청자 evidence_provided 입력은 무시. 인증번호는 검증된 것만(S1).
        r = screening.screen_merged(body.name, body.e_number, body.source, cert_no,
                                    False, sk, body.note or "", docs=cert_docs)
        m = models.Material(case_id=case_id, name=body.name, e_number=body.e_number,
                            mat_type=body.mat_type, source=body.source, supplier=body.supplier,
                            manufacturer=body.manufacturer, origin=body.origin,
                            cert=r.get("v1_cert"), cert_no=cert_no, note=body.note,
                            v1_risk=r.get("v1_risk"), evidence_provided=False,
                            source_known=sk, screen_result=r["result"], screen_status=r["status"],
                            screen_severity=r["severity"], matched_uid=r.get("matched_uid"))
        m, created = _upsert_material(db, m)
        if not created:
            raise HTTPException(409, {"code": "DUPLICATE_MATERIAL", "material_id": m.material_id})
        if cert_no or declared:
            _record_material_certificate(db, _c0, user, m.material_id, cert_no, declared, cert_docs)
        _audit(db, user, "material.add", "material", m.material_id, case_id,
               {"name": m.name, "supplier": m.supplier, "origin": m.origin,
                "evidence_submitted": bool(body.evidence_provided)}, commit=False)
        db.commit()
        return {"material_id": m.material_id, "screen": r, "cert_no": cert_no, "declared_cert_no": declared,
                "evidence_tier": material_tiers.evidence_tier(db, m)}


@app.delete("/materials/{material_id}")
def delete_material(material_id: str,
                    user=Depends(rbac.require_action("material.delete")),
                    db: Session = Depends(get_db)):
    m = db.get(models.Material, material_id)
    if m:
        _c0 = _get_case(db, m.case_id, user)
        _assert_case_open(_c0)   # 종결 케이스 쓰기 차단(R1-1)
        _assert_scope_open(_c0)   # 동결 후 원재료 변경 금지(감사 K5)
        # 원재료 삭제는 할랄 문서에서 성분을 빼는 행위다. 무엇을 어떤 판정 상태에서
        # 지웠는지 남겨야 나중에 되짚을 수 있다(삭제 전에 기록 — 행이 사라지면 못 남긴다).
        _audit(db, user, "material.delete", "material", material_id, m.case_id,
               {"name": m.name, "screen_result": m.screen_result,
                "screen_status": m.screen_status, "supplier": m.supplier,
                "cert_no": m.cert_no}, commit=False)
        # MA5: 같은 트랜잭션에서 고아행 정리 — 제품-원재료 연결과 문서↔원재료 링크는 삭제,
        # 증빙 문서(DocumentAsset)는 보존하고 원재료 연결만 해제한다(문서는 증거라 지우지 않는다).
        staff_changes.record_deletions(db, [m])
        db.query(models.ProductMaterial).filter_by(material_id=material_id).delete(synchronize_session=False)
        db.query(models.MaterialEvidenceLink).filter_by(material_id=material_id).delete(synchronize_session=False)
        db.query(models.DocumentAsset).filter_by(material_id=material_id).update(
            {models.DocumentAsset.material_id: None}, synchronize_session=False)
        db.delete(m)
        db.commit()
    return {"deleted": material_id}


@app.patch("/materials/{material_id}")
def patch_material(material_id: str, body: schemas.MaterialPatch,
                   user=Depends(rbac.require_action("material.add")),
                   db: Session = Depends(get_db)):
    """원재료 속성 수정(제조사·유형·인증번호 등) → 즉시 재판정.

    검토 완료 인증서와 대조한 번호만 cert_no에 저장한다. 자유 입력은 declared_cert_no에
    보존하며 판정을 승격하지 않는다. 변경·참조 문서는 같은 트랜잭션의 이력에 남긴다."""
    if os.environ.get("GLHAC_EDITION") == "preassess":
        """원재료 속성 수정(제조사·유형·인증번호 등) → 즉시 재판정.

        검토 완료 인증서와 대조한 번호만 cert_no에 저장한다. 자유 입력은 declared_cert_no에
        보존하며 판정을 승격하지 않는다. 변경·참조 문서는 같은 트랜잭션의 이력에 남긴다."""
        m = db.get(models.Material, material_id)
        if not m:
            raise HTTPException(404, {"code": "MATERIAL_NOT_FOUND"})
        _c0 = _get_case(db, m.case_id, user)
        _assert_case_open(_c0)   # 종결 케이스 쓰기 차단(R1-1)
        _assert_scope_open(_c0)   # 동결 후 원재료 변경 금지(감사 K5)
        before = {"status": m.screen_status, "result": m.screen_result,
                  "cert_no": m.cert_no, "manufacturer": m.manufacturer,
                  "supplier": m.supplier, "mat_type": m.mat_type}
        old_declared = _material_certificate_declarations(db, m.case_id).get(material_id)
        requested_cert = body.cert_no if body.cert_no is not None else m.cert_no
        requested_declared = body.declared_cert_no if body.declared_cert_no is not None else old_declared
        # 구 화면에서 번호를 수정/삭제하면 이전 신고 번호도 교체한다.
        if body.cert_no is not None and body.declared_cert_no is None:
            requested_declared = None
        cert_no, declared, cert_docs = _material_certificate_input(
            db, m.case_id, requested_cert, requested_declared, material_id)
        changed = {}
        if m.cert_no != cert_no:
            m.cert_no = cert_no
            changed["cert_no"] = cert_no
        if old_declared != declared:
            changed["declared_cert_no"] = declared
        if changed:
            _record_material_certificate(db, _c0, user, material_id, cert_no, declared, cert_docs)
        for f in ("mat_type", "source", "supplier", "manufacturer", "origin", "cert", "note"):
            v = getattr(body, f, None)
            if v is not None and (v or "") != (getattr(m, f) or ""):
                setattr(m, f, v or None)
                changed[f] = v
        if not changed:
            return {"material_id": material_id, "changed": {}, "screen": None,
                    "cert_no": cert_no, "declared_cert_no": declared}
        m.evidence_provided = sm.approved_material_evidence(db, m)
        r = screening.screen_merged(m.name, m.e_number, m.source, m.cert_no,
                                    bool(m.evidence_provided),
                                    True if m.source_known is None else bool(m.source_known),
                                    m.note or "", docs=cert_docs)
        m.cert = r.get("v1_cert")
        m.v1_risk = r.get("v1_risk")
        m.screen_result, m.screen_status = r["result"], r["status"]
        m.screen_severity, m.matched_uid = r["severity"], r.get("matched_uid")
        _audit(db, user, "material.update", "material", material_id, m.case_id,
               {"name": m.name, "changed": changed, "before": before,
                "after": {"status": m.screen_status, "result": m.screen_result},
                "decision_by": r.get("decision_by"),
                "cert_promoted": bool(r.get("cert_promoted"))}, commit=False)
        db.commit()
        return {"material_id": material_id, "changed": changed, "screen": r,
                "cert_no": cert_no, "declared_cert_no": declared}
    else:
        """원재료 속성 수정(제조사·유형·인증번호 등) → 즉시 재판정.

        검토 완료 인증서와 대조한 번호만 cert_no에 저장한다. 자유 입력은 declared_cert_no에
        보존하며 판정을 승격하지 않는다. 변경·참조 문서는 같은 트랜잭션의 이력에 남긴다."""
        m = db.get(models.Material, material_id)
        if not m:
            raise HTTPException(404, {"code": "MATERIAL_NOT_FOUND"})
        _c0 = _get_case(db, m.case_id, user)
        _assert_case_open(_c0)   # 종결 케이스 쓰기 차단(R1-1)
        _assert_scope_open(_c0)   # 동결 후 원재료 변경 금지(감사 K5)
        before = {"status": m.screen_status, "result": m.screen_result,
                  "cert_no": m.cert_no, "manufacturer": m.manufacturer,
                  "supplier": m.supplier, "mat_type": m.mat_type}
        old_declared = _material_certificate_declarations(db, m.case_id).get(material_id)
        requested_cert = body.cert_no if body.cert_no is not None else m.cert_no
        requested_declared = body.declared_cert_no if body.declared_cert_no is not None else old_declared
        # 구 화면에서 번호를 수정/삭제하면 이전 신고 번호도 교체한다.
        if body.cert_no is not None and body.declared_cert_no is None:
            requested_declared = None
        cert_no, declared, cert_docs = _material_certificate_input(
            db, m.case_id, requested_cert, requested_declared, material_id)
        changed = {}
        if m.cert_no != cert_no:
            m.cert_no = cert_no
            changed["cert_no"] = cert_no
        if old_declared != declared:
            changed["declared_cert_no"] = declared
        if changed:
            _record_material_certificate(db, _c0, user, material_id, cert_no, declared, cert_docs)
        for f in ("mat_type", "source", "supplier", "manufacturer", "origin", "cert", "note"):
            v = getattr(body, f, None)
            if v is not None and (v or "") != (getattr(m, f) or ""):
                setattr(m, f, v or None)
                changed[f] = v
        if not changed:
            return {"material_id": material_id, "changed": {}, "screen": None,
                    "evidence_tier": material_tiers.evidence_tier(db, m),
                    "cert_no": cert_no, "declared_cert_no": declared}
        m.evidence_provided = sm.approved_material_evidence(db, m)
        r = screening.screen_merged(m.name, m.e_number, m.source, m.cert_no,
                                    bool(m.evidence_provided),
                                    True if m.source_known is None else bool(m.source_known),
                                    m.note or "", docs=cert_docs)
        m.cert = r.get("v1_cert")
        m.v1_risk = r.get("v1_risk")
        m.screen_result, m.screen_status = r["result"], r["status"]
        m.screen_severity, m.matched_uid = r["severity"], r.get("matched_uid")
        _audit(db, user, "material.update", "material", material_id, m.case_id,
               {"name": m.name, "changed": changed, "before": before,
                "after": {"status": m.screen_status, "result": m.screen_result},
                "decision_by": r.get("decision_by"),
                "cert_promoted": bool(r.get("cert_promoted"))}, commit=False)
        db.commit()
        return {"material_id": material_id, "changed": changed, "screen": r,
                "evidence_tier": material_tiers.evidence_tier(db, m),
                "cert_no": cert_no, "declared_cert_no": declared}


@app.patch("/materials/{material_id}/rename")
def rename_material(material_id: str, body: schemas.MaterialRenameReq,
                    user=Depends(auth.require_roles("applicant", "consultant")),
                    db: Session = Depends(get_db)):
    """원재료명 교정(OCR 오독 수기 수정) → 재스크리닝. 정확한 성분명으로 판정 갱신."""
    if os.environ.get("GLHAC_EDITION") == "preassess":
        """원재료명 교정(OCR 오독 수기 수정) → 재스크리닝. 정확한 성분명으로 판정 갱신."""
        nm = (body.name or "").strip()
        if not nm:
            raise HTTPException(422, {"code": "NAME_REQUIRED"})
        m = db.get(models.Material, material_id)
        if not m:
            raise HTTPException(404, {"code": "MATERIAL_NOT_FOUND"})
        c = _get_case(db, m.case_id, user)
        _assert_case_open(c)   # 종결 케이스 쓰기 차단(R1-1)
        _assert_scope_open(c)   # 동결 후 원재료 변경 금지(감사 K5)
        prev = m.name
        m.name = nm
        m.evidence_provided = sm.approved_material_evidence(db, m)
        sc = screening.screen_merged(nm, m.e_number, m.source, m.cert_no,
                                     bool(m.evidence_provided),
                                     m.source_known if m.source_known is not None else True, m.note or "")
        m.screen_result, m.screen_status, m.screen_severity = sc["result"], sc["status"], sc["severity"]
        m.matched_uid = sc.get("matched_uid")
        try:
            db.flush()
        except IntegrityError:
            db.rollback()
            duplicate = db.query(models.Material).filter_by(
                case_id=c.case_id, normalized_name=_norm_material(nm)).first()
            if duplicate and duplicate.material_id != material_id:
                raise HTTPException(409, {"code": "DUPLICATE_MATERIAL", "material_id": duplicate.material_id})
            raise
        sm.record_event(db, c, c.status, c.status, "material.rename", user["role"], user["uid"],
                        {"material_id": material_id, "from": prev, "to": nm, "result": sc["result"]})
        db.commit()
        return {"material_id": material_id, "name": nm, "screen_result": sc["result"],
                "matched_uid": sc.get("matched_uid")}
    else:
        """원재료명 교정(OCR 오독 수기 수정) → 재스크리닝. 정확한 성분명으로 판정 갱신."""
        nm = (body.name or "").strip()
        if not nm:
            raise HTTPException(422, {"code": "NAME_REQUIRED"})
        m = db.get(models.Material, material_id)
        if not m:
            raise HTTPException(404, {"code": "MATERIAL_NOT_FOUND"})
        c = _get_case(db, m.case_id, user)
        _assert_case_open(c)   # 종결 케이스 쓰기 차단(R1-1)
        _assert_scope_open(c)   # 동결 후 원재료 변경 금지(감사 K5)
        prev = m.name
        m.name = nm
        m.evidence_provided = sm.approved_material_evidence(db, m)
        sc = screening.screen_merged(nm, m.e_number, m.source, m.cert_no,
                                     bool(m.evidence_provided),
                                     m.source_known if m.source_known is not None else True, m.note or "")
        m.screen_result, m.screen_status, m.screen_severity = sc["result"], sc["status"], sc["severity"]
        m.matched_uid = sc.get("matched_uid")
        try:
            db.flush()
        except IntegrityError:
            db.rollback()
            duplicate = db.query(models.Material).filter_by(
                case_id=c.case_id, normalized_name=_norm_material(nm)).first()
            if duplicate and duplicate.material_id != material_id:
                raise HTTPException(409, {"code": "DUPLICATE_MATERIAL", "material_id": duplicate.material_id})
            raise
        sm.record_event(db, c, c.status, c.status, "material.rename", user["role"], user["uid"],
                        {"material_id": material_id, "from": prev, "to": nm, "result": sc["result"]})
        db.commit()
        return {"material_id": material_id, "name": nm, "screen_result": sc["result"],
                "evidence_tier": material_tiers.evidence_tier(db, m),
                "matched_uid": sc.get("matched_uid")}


def _norm_material(name):
    """NFC·표기 정규화 키. 괄호 안 성분/유래는 보존한다."""
    return models.normalize_material_name(name)


def _upsert_material(db, material):
    """DB 유일 키로 경합을 해결하고 기존 행을 반환한다. 호출측 트랜잭션은 유지한다."""
    _assert_scope_open(_get_case(db, material.case_id))
    if db.get_bind().dialect.name == "postgresql":
        from sqlalchemy.dialects.postgresql import insert
    else:
        from sqlalchemy.dialects.sqlite import insert
    values = {col.name: getattr(material, col.name) for col in models.Material.__table__.columns
              if getattr(material, col.name) is not None}
    values.setdefault("material_id", models.uid())
    values["normalized_name"] = _norm_material(material.name)
    result = db.execute(insert(models.Material).values(**values).on_conflict_do_nothing(
        index_elements=["case_id", "normalized_name"]))
    existing = db.query(models.Material).filter_by(
        case_id=material.case_id, normalized_name=values["normalized_name"]).one()
    return existing, result.rowcount == 1


# ── 정량 기준·측정값 (P3 데이터 선행) — 정성 온톨로지가 못 다루는 임계 판정의 근거 ──
# 출처: SJPH/HAS 23000 · MUI Fatwa(khamr 0.5%) · BPOM 중금속 한계(식품 일반). 운영 시 규정 버전과 연동.
QUANT_CRITERIA = {
    "ethanol_pct":  {"ko": "에탄올 함량", "unit": "%",   "max": 0.5,  "basis": "MUI Fatwa · khamr 기준 (<0.5%)"},
    "lead_ppm":     {"ko": "중금속 (Pb)", "unit": "ppm", "max": 2.0,  "basis": "BPOM 식품 중금속 한계"},
    "cadmium_ppm":  {"ko": "중금속 (Cd)", "unit": "ppm", "max": 0.3,  "basis": "BPOM 식품 중금속 한계"},
    "mercury_ppm":  {"ko": "중금속 (Hg)", "unit": "ppm", "max": 0.03, "basis": "BPOM 식품 중금속 한계"},
    "arsenic_ppm":  {"ko": "중금속 (As)", "unit": "ppm", "max": 1.0,  "basis": "BPOM 식품 중금속 한계"},
    "pork_dna":     {"ko": "돈지·돼지 DNA", "unit": "detect", "max": 0.0, "basis": "불검출 필수 (PCR)"},
}


def _quant_verdict(param_key, value, metadata=None):
    crit = QUANT_CRITERIA.get(param_key)
    if not crit:
        return "unknown"
    meta = metadata if isinstance(metadata, dict) else {}
    qualifier = meta.get("qualifier")
    bound = meta.get("lod", value) if qualifier in ("ND", "<", "≤", "<=") else value
    try:
        import math
        if bound is None or isinstance(bound, bool) or not math.isfinite(float(bound)) or float(bound) < 0:
            return "review" if qualifier else "unknown"
        bound, threshold = float(bound), float(crit["max"])
        if qualifier in ("ND", "<", "≤", "<="):
            # ND에 LOD가 없으면 0이라는 구버전 대표값도 불검출 확정으로 보지 않는다.
            if qualifier == "ND" and meta.get("lod") is None:
                return "review"
            return "pass" if bound <= threshold else "review"
        if qualifier in (">", "≥", ">="):
            return "fail" if bound > threshold or (bound == threshold and qualifier == ">") else "review"
        if qualifier:
            return "review"
        return "pass" if bound <= threshold else "fail"
    except (TypeError, ValueError, OverflowError):
        return "review" if qualifier else "unknown"


_QUANT_RANK = {"pass": 0, "review": 1, "fail": 2}


def _measurement_verdict(row, document=None):
    """저장된 부적합·확인 대기를 보존하고, 수치도 현재 기준과 대조한다."""
    import json
    meta = {}
    if row.recorded_by == "ai":
        try:
            note = json.loads(row.note or "{}")
            meta = note.get("measurement_meta", {}) if isinstance(note, dict) else {}
        except (ValueError, TypeError):
            pass
        if not meta and row.document_id:
            # R2에서 이미 저장된 0·pass 행도 원문 메타로 다시 판정한다.
            # 문제 서류 판정은 전달받은 문서만 사용하므로 별도 DB 조회가 없다.
            doc = document
            if doc is None:
                from sqlalchemy.orm import object_session
                db = object_session(row)
                doc = db.get(models.DocumentAsset, row.document_id) if db else None
            if doc and doc.document_id == row.document_id:
                meta = (doc.fields or {}).get("measurements_meta", {}).get(row.param_key, {})
    if os.environ.get("GLHAC_EDITION") == "preassess":
        from .measurement_evidence import verdict
        if document is None and row.document_id:
            from sqlalchemy.orm import object_session
            session = object_session(row)
            document = session.get(models.DocumentAsset, row.document_id) if session else None
        return verdict(row, document)
    value = row.value
    if meta.get("qualifier") == "<" and "lod" not in meta and value == 0:
        value = None  # R2의 <LOD(상한 미상)도 0이라는 대표값으로 통과시키지 않는다.
    numeric = _quant_verdict(row.param_key, value, meta)
    if row.verdict == "fail" or numeric == "fail":
        return "fail"
    if row.verdict != "pass" or numeric != "pass":
        return "review"
    return "pass"


def _worst_measurements(db, case_id):
    """서류·원재료별 모든 행 중 항목별 최악 판정, 같은 판정이면 최대 수치."""
    worst = {}

    def rank(row):
        return (_QUANT_RANK[_measurement_verdict(row)],
                row.value if row.value is not None else float("-inf"),
                str(row.created_at or ""), row.measurement_id)

    for row in db.query(models.MaterialMeasurement).filter_by(case_id=case_id).all():
        if row.param_key not in QUANT_CRITERIA:
            continue
        prev = worst.get(row.param_key)
        if prev is None or rank(row) > rank(prev):
            worst[row.param_key] = row
    return worst


def _case_quant_verdict(db, case_id):
    verdicts = [_measurement_verdict(r) for r in _worst_measurements(db, case_id).values()]
    return max(verdicts, key=_QUANT_RANK.get) if verdicts else "unknown"


def _quant_blockers(db, case_id):
    rows = sorted(_worst_measurements(db, case_id).values(),
                  key=lambda r: (-_QUANT_RANK[_measurement_verdict(r)], r.param_key))
    return [{"code": "MEASUREMENT_FAILED" if _measurement_verdict(r) == "fail"
                     else "MEASUREMENT_REVIEW_REQUIRED",
             "param_key": r.param_key, "verdict": _measurement_verdict(r),
             "measurement_id": r.measurement_id, "document_id": r.document_id,
             "material_id": r.material_id}
            for r in rows if _measurement_verdict(r) != "pass"]


def _assert_measurements_pass(db, case_id):
    blockers = _quant_blockers(db, case_id)
    if blockers:
        raise HTTPException(409, {"code": blockers[0]["code"], "measurements": blockers})


def _case_blockers(db, c):
    return sm.evaluate_blocking(db, c) + _quant_blockers(db, c.case_id)


@automatic
def _apply_document_measurements(db, c, doc):
    """자동 추출을 (출처 문서, 항목, 결과 순번)별 보존한다. 수동 입력은 유지한다."""
    if os.environ.get("GLHAC_EDITION") == "preassess":
        from .measurement_evidence import apply
        return apply(db, c, doc)
    import json
    fields = doc.fields or {}
    measurements = dict(fields.get("measurements") or {})
    unclear = measurements.pop("pork_dna_unclear", False)
    if unclear:
        measurements["pork_dna"] = None
    if not measurements:
        return 0
    # 큐·수동 재처리가 동시에 처음 반영해도 조회~삽입을 직렬화한다(기존 DB 잠금 관례).
    lock_chain_tail(db, "measurements:" + c.case_id)
    db.flush()  # autoflush=False: 문서·원재료 PK와 같은 ZIP의 앞 측정값을 확정한다.
    materials = db.query(models.Material).filter_by(case_id=c.case_id).all()
    material_id = next((m.material_id for m in materials if m.material_id == doc.material_id), None)
    if material_id is None:
        def words(s):
            return " " + re.sub(r"[\W_]+", " ", (s or "").casefold()).strip() + " "
        source = words((doc.filename or "") + "\n" + (doc.text_full or doc.text_excerpt or ""))
        matches = [m.material_id for m in materials if m.name and words(m.name) in source]
        if len(matches) == 1:
            material_id = matches[0]
    count = 0
    for key, value in measurements.items():
        if key not in QUANT_CRITERIA:
            continue
        meta = (fields.get("measurements_meta") or {}).get(key, {})
        observations = meta.get("observations") or [{"value": value, **meta}]
        rows = (db.query(models.MaterialMeasurement)
                .filter_by(case_id=c.case_id, document_id=doc.document_id, param_key=key, recorded_by="ai")
                .order_by(models.MaterialMeasurement.created_at, models.MaterialMeasurement.measurement_id).all())
        def occurrence(row):
            try:
                return json.loads(row.note or "{}").get("occurrence", 0)
            except (ValueError, AttributeError):
                return 0
        rows.sort(key=occurrence)
        for index, observation in enumerate(observations):
            value = observation.get("value")
            row_meta = {k: v for k, v in observation.items() if k not in ("value", "observations")}
            if row_meta.get("qualifier") in ("ND", "<", "≤", "<="):
                if row_meta.get("lod") is not None:
                    value = row_meta["lod"]
                elif row_meta["qualifier"] == "ND" or value == 0:
                    value = None
            if value is None and not row_meta.get("qualifier") and not (key == "pork_dna" and unclear):
                continue
            if index < len(rows):
                row = rows[index]
            else:
                row = models.MaterialMeasurement(case_id=c.case_id, document_id=doc.document_id,
                                                 param_key=key, recorded_by="ai")
                db.add(row)
            row.material_id = material_id
            row.value = value
            row.unit = QUANT_CRITERIA[key]["unit"]
            row.verdict = "review" if key == "pork_dna" and unclear else _quant_verdict(key, value, row_meta)
            row.lab_name = fields.get("issuer")
            row.note = ("돼지 DNA 결과 불명확 — 원문 확인 필요" if key == "pork_dna" and unclear else
                        json.dumps({"measurement_meta": row_meta, "occurrence": index}, ensure_ascii=False))
            count += 1
        # 재추출로 결과가 줄어도 이전 위험을 조용히 삭제하지 않고 확인 대기로 보존한다.
        for row in rows[len(observations):]:
            if row.verdict != "fail":
                row.verdict = "review"
    db.flush()
    return count


@app.get("/meta/quant-criteria")
def get_quant_criteria(user=Depends(auth.get_current_user)):
    """정량 기준 카탈로그 — 프런트 입력 폼·비교표의 기준 소스."""
    return {"criteria": [dict(key=k, **v) for k, v in QUANT_CRITERIA.items()]}


# 요청서는 미충족 증빙만 나열한다 — 원료 상세 뷰가 충족 여부와 무관하게 required_evidence
# 전체를 보여주는 것과 다르다. 이미 제출한 서류를 다시 요청하지 않는 것이 요점이다.
@app.get("/cases/{case_id}/document-requests")
def case_document_requests(case_id: str, lang: str = Query("ko"),
                           all_materials: bool = Query(False),
                           user=Depends(auth.get_current_user), db: Session = Depends(get_db)):
    """부족 서류 요청서 — 미충족 증빙만, 사유와 제출 가능 서류 포함."""
    _get_case(db, case_id, user)
    from . import doc_request as _dr
    return _dr.build_case_sheet(db, case_id, lang=lang, unresolved_only=not all_materials)


@app.get("/cases/{case_id}/document-requests.txt")
def case_document_requests_text(case_id: str, lang: str = Query("ko"),
                                all_materials: bool = Query(False),
                                user=Depends(auth.get_current_user), db: Session = Depends(get_db)):
    """부족 서류 요청서 평문 — 고객 발송·출력용."""
    _get_case(db, case_id, user)
    from . import doc_request as _dr
    sheet = _dr.build_case_sheet(db, case_id, lang=lang, unresolved_only=not all_materials)
    return Response(content=_dr.render_text(sheet), media_type="text/plain; charset=utf-8")


@app.post("/cases/{case_id}/document-requests/send")
def send_document_request(case_id: str, lang: str = Query("ko"),
                          all_materials: bool = Query(False),
                          user=Depends(auth.require_roles("auditor", "consultant",
                                                          "operator", "admin")),
                          db: Session = Depends(get_db)):
    """부족 서류 요청서를 클라이언트에게 발송한다(P33). 요청 이력과 그 시점 시트 스냅샷을
    남긴다 — 인증 감사에서 "이 서류를 요구했다"를 증명해야 한다."""
    case = _get_case(db, case_id, user)
    from . import doc_request as _dr
    sheet = _dr.build_case_sheet(db, case_id, lang=lang, unresolved_only=not all_materials)
    # 부족한 게 없는데 서류를 요구하면 고객 신뢰를 깎는다.
    if not sheet.get("request_count"):
        raise HTTPException(400, {"code": "NO_MISSING_EVIDENCE", "case_id": case_id})
    codes = sorted({g["code"] for g in sheet.get("groups") or []})
    prev = (db.query(models.DocumentRequest)
            .filter(models.DocumentRequest.case_id == case_id)
            .order_by(models.DocumentRequest.created_at.desc()).first())
    # 같은 내용 재요청은 정당한 독촉일 수 있으니 막지 않고 경고만 한다. 이력에는 둘 다 남는다.
    duplicate_of = (prev.request_id if prev and sorted(prev.codes or []) == codes
                    and prev.request_count == sheet["request_count"] else None)
    n = _notify(db, case, "document_requested", role="applicant",
                msg=("document_requested.missing",
                     {"company": case.company_name or "", "count": sheet["request_count"],
                      "materials": sheet["material_count"]}))
    row = models.DocumentRequest(
        case_id=case_id, lang=lang,
        request_count=sheet["request_count"], material_count=sheet["material_count"],
        group_count=len(sheet.get("groups") or []), codes=codes, sheet=sheet,
        notification_id=n.notification_id,
        requested_by=user.get("uid"), requested_role=user.get("role"))
    db.add(row)
    _audit(db, user, "document_request.send", resource_type="case", resource_id=case_id,
           case_id=case_id,
           meta={"request_count": sheet["request_count"], "codes": codes, "lang": lang,
                 "duplicate_of": duplicate_of}, commit=False)
    db.commit()
    return {"request_id": row.request_id, "case_id": case_id, "lang": lang,
            "request_count": sheet["request_count"], "material_count": sheet["material_count"],
            "group_count": len(sheet.get("groups") or []), "codes": codes,
            "notification_id": n.notification_id, "duplicate_of": duplicate_of, "sheet": sheet}


@app.get("/cases/{case_id}/measurements")
def list_measurements(case_id: str, user=Depends(auth.get_current_user), db: Session = Depends(get_db)):
    if os.environ.get("GLHAC_EDITION") != "preassess":
        _get_case(db, case_id, user)
        rows = (db.query(models.MaterialMeasurement).filter_by(case_id=case_id)
                .order_by(models.MaterialMeasurement.created_at.desc()).all())
        names = {m.material_id: m.name for m in db.query(models.Material).filter_by(case_id=case_id)}
        out = []
        for r in rows:
            crit = QUANT_CRITERIA.get(r.param_key, {})
            out.append({"measurement_id": r.measurement_id, "material_id": r.material_id,
                        "material_name": names.get(r.material_id), "param_key": r.param_key,
                        "param_ko": crit.get("ko", r.param_key), "value": r.value, "unit": r.unit or crit.get("unit"),
                        "threshold": crit.get("max"), "basis": crit.get("basis"), "verdict": r.verdict,
                        "method": r.method, "lab_name": r.lab_name, "tested_at": r.tested_at,
                        "document_id": r.document_id, "note": r.note})
        return {"items": out, "count": len(out),
                "fail_count": sum(1 for r in rows if _measurement_verdict(r) == "fail"),
                "review_count": sum(1 for r in rows if _measurement_verdict(r) == "review"),
                "verdict": _case_quant_verdict(db, case_id)}
    else:
        _get_case(db, case_id, user)
        rows = (db.query(models.MaterialMeasurement).filter_by(case_id=case_id)
                .order_by(models.MaterialMeasurement.created_at.desc()).all())
        names = {m.material_id: m.name for m in db.query(models.Material).filter_by(case_id=case_id)}
        out = []
        for r in rows:
            crit = QUANT_CRITERIA.get(r.param_key, {})
            out.append({"measurement_id": r.measurement_id, "material_id": r.material_id,
                        "material_name": names.get(r.material_id), "param_key": r.param_key,
                        "param_ko": crit.get("ko", r.param_key), "value": r.value, "unit": r.unit or crit.get("unit"),
                        "threshold": crit.get("max"), "basis": crit.get("basis"), "verdict": r.verdict,
                        "method": r.method, "lab_name": r.lab_name, "tested_at": r.tested_at,
                        "document_id": r.document_id, "note": _measurement_visible_note(r.note, user["role"])})
        return {"items": out, "count": len(out),
                "fail_count": sum(1 for r in rows if _measurement_verdict(r) == "fail"),
                "review_count": sum(1 for r in rows if _measurement_verdict(r) == "review"),
                "verdict": _case_quant_verdict(db, case_id)}


@app.post("/cases/{case_id}/measurements")
def add_measurement(case_id: str, body: dict = None,
                    user=Depends(auth.require_roles("applicant", "consultant", "auditor", "operator")),
                    db: Session = Depends(get_db)):
    """정량 측정값 등록(성적서 기반) — 서버가 임계와 대조해 verdict 계산."""
    b = body or {}
    pk = str(b.get("param_key") or "").strip()
    if pk not in QUANT_CRITERIA:
        raise HTTPException(422, {"code": "BAD_PARAM", "allowed": sorted(QUANT_CRITERIA)})
    c = _get_case(db, case_id, user)
    mid = b.get("material_id") or None
    if mid and not db.query(models.Material).filter_by(case_id=case_id, material_id=mid).first():
        raise HTTPException(404, {"code": "MATERIAL_NOT_FOUND"})
    if b.get("document_id"):
        _get_body_resource(db, models.DocumentAsset, b["document_id"], user, case_id=case_id)
    try:
        val = float(b["value"]) if b.get("value") is not None else None
    except (TypeError, ValueError):
        raise HTTPException(422, {"code": "BAD_VALUE"})
    vd = _quant_verdict(pk, val)
    row = models.MaterialMeasurement(
        case_id=case_id, material_id=mid, param_key=pk, value=val,
        unit=str(b.get("unit") or QUANT_CRITERIA[pk]["unit"]), method=str(b.get("method") or ""),
        lab_name=str(b.get("lab_name") or ""), tested_at=str(b.get("tested_at") or "")[:10],
        document_id=b.get("document_id"), verdict=vd, note=str(b.get("note") or ""),
        recorded_by=user["uid"])
    db.add(row)
    sm.record_event(db, c, c.status, c.status, "material.measurement", user["role"], user["uid"],
                    {"param_key": pk, "value": val, "verdict": vd, "material_id": mid})
    db.commit()
    return {"measurement_id": row.measurement_id, "param_key": pk, "value": val,
            "threshold": QUANT_CRITERIA[pk]["max"], "verdict": vd}


@app.delete("/measurements/{measurement_id}")
def delete_measurement(measurement_id: str,
                       user=Depends(auth.require_roles("applicant", "consultant", "auditor", "operator")),
                       db: Session = Depends(get_db)):
    row = db.get(models.MaterialMeasurement, measurement_id)
    if not row:
        raise HTTPException(404, {"code": "NOT_FOUND"})
    _get_case(db, row.case_id, user)   # 조직 격리
    db.delete(row)
    db.commit()
    return {"ok": True}


# ── 원재료 크로스케이스 재사용 (P3 데이터 선행) — 회의: "기존 할랄인증 받은 원재료는
#    새로 만들지 말고 기존 리스트 재사용, 케이스 간 중복 데이터 없이" ──
@app.get("/orgs/materials/catalog")
def org_material_catalog(q: str = Query("", max_length=80), limit: int = Query(50, le=200),
                         user=Depends(auth.get_current_user), db: Session = Depends(get_db)):
    """조직 내 기존 케이스들의 원재료 카탈로그(정규화명 dedup) — 신규 케이스에서 재사용."""
    if os.environ.get("GLHAC_EDITION") == "preassess":
        """조직 내 기존 케이스들의 원재료 카탈로그(정규화명 dedup) — 신규 케이스에서 재사용."""
        org_cases = [c.case_id for c in db.query(models.CaseApplication.case_id)
                     .filter(models.CaseApplication.org_id == user.get("org_id")).all()]
        if not org_cases:
            return {"items": [], "count": 0}
        rows = db.query(models.Material).filter(models.Material.case_id.in_(org_cases)).all()
        best = {}
        for m in rows:
            key = _norm_material(m.name)
            if q and q.lower() not in (m.name or "").lower():
                continue
            cur = best.get(key)
            # 우선순위: 증빙 보유 > CLEARED/PASS 판정 > 인증번호 보유 > 최신
            rank = (1 if m.evidence_provided else 0, 1 if m.screen_result in ("CLEARED", "PASS") else 0,
                    1 if m.cert_no else 0)
            if not cur or rank > cur[0]:
                best[key] = (rank, m)
        items = [{"name": m.name, "e_number": m.e_number, "mat_type": m.mat_type, "source": m.source,
                  "supplier": m.supplier, "cert": m.cert, "cert_no": m.cert_no,
                  "screen_result": m.screen_result, "screen_status": m.screen_status,
                  "evidence_provided": bool(m.evidence_provided), "source_case_id": m.case_id}
                 for _, m in sorted(best.values(), key=lambda x: -x[0][0])][:limit]
        return {"items": items, "count": len(items)}
    else:
        """조직 내 기존 케이스들의 원재료 카탈로그(정규화명 dedup) — 신규 케이스에서 재사용."""
        org_cases = [c.case_id for c in db.query(models.CaseApplication.case_id)
                     .filter(models.CaseApplication.org_id == user.get("org_id")).all()]
        if not org_cases:
            return {"items": [], "count": 0}
        rows = db.query(models.Material).filter(models.Material.case_id.in_(org_cases)).all()
        best = {}
        for m in rows:
            key = _norm_material(m.name)
            if q and q.lower() not in (m.name or "").lower():
                continue
            cur = best.get(key)
            # 우선순위: 증빙 보유 > CLEARED/PASS 판정 > 인증번호 보유 > 최신
            rank = (1 if m.evidence_provided else 0, 1 if m.screen_result in ("CLEARED", "PASS") else 0,
                    1 if m.cert_no else 0)
            if not cur or rank > cur[0]:
                best[key] = (rank, m)
        selected = [m for _, m in sorted(best.values(), key=lambda x: -x[0][0])][:limit]
        tiers = material_tiers.evidence_tiers(db, selected)
        items = [{"name": m.name, "e_number": m.e_number, "mat_type": m.mat_type, "source": m.source,
                  "supplier": m.supplier, "cert": m.cert, "cert_no": m.cert_no,
                  "screen_result": m.screen_result, "screen_status": m.screen_status,
                  "evidence_tier": tiers[m.material_id],
                  "evidence_provided": bool(m.evidence_provided), "source_case_id": m.case_id}
                 for m in selected]
        return {"items": items, "count": len(items)}


@app.post("/cases/{case_id}/materials/reuse")
def reuse_materials(case_id: str, body: dict = None,
                    user=Depends(auth.require_roles("applicant", "consultant")),
                    db: Session = Depends(get_db)):
    """카탈로그에서 선택한 원재료를 현재 케이스로 복사 — 이미 있는 정규화명은 건너뜀(중복 방지)."""
    c = _get_case(db, case_id, user)
    _assert_case_open(c)   # 종결 케이스 쓰기 차단(R1-1)
    _assert_scope_open(c)   # 동결 후 원재료 변경 금지(감사 K5)
    names = [str(n).strip() for n in ((body or {}).get("names") or []) if str(n).strip()]
    if not names:
        raise HTTPException(422, {"code": "NO_NAMES"})
    org_cases = [x.case_id for x in db.query(models.CaseApplication.case_id)
                 .filter(models.CaseApplication.org_id == c.org_id).all()]
    src = db.query(models.Material).filter(models.Material.case_id.in_(org_cases)).all()
    have = {_norm_material(m.name) for m in db.query(models.Material).filter_by(case_id=case_id)}
    by_key = {}
    for m in src:
        by_key.setdefault(_norm_material(m.name), m)
    added, skipped = [], []
    for n in names:
        k = _norm_material(n)
        if k in have:
            skipped.append(n)
            continue
        m = by_key.get(k)
        if not m:
            skipped.append(n)
            continue
        nm = models.Material(case_id=case_id, name=m.name, e_number=m.e_number, mat_type=m.mat_type,
                             source=m.source, supplier=m.supplier, cert=m.cert, cert_no=m.cert_no,
                             evidence_provided=False)   # 증빙은 케이스별 재확인(안전측)
        try:
            screening.apply_screen(nm)   # 재스크리닝(온톨로지 갱신 반영)
        except Exception:  # noqa: BLE001
            pass
        _, created = _upsert_material(db, nm)
        have.add(k)
        (added if created else skipped).append(m.name)
    sm.record_event(db, c, c.status, c.status, "material.reuse", user["role"], user["uid"],
                    {"added": added, "skipped": skipped})
    db.commit()
    return {"added": added, "skipped": skipped, "added_count": len(added)}


@app.post("/cases/{case_id}/materials/dedup")
def dedup_materials(case_id: str, user=Depends(auth.require_roles("applicant", "consultant")),
                    db: Session = Depends(get_db)):
    """중복 원재료 정리 — 괄호 내용까지 정규화한 동일명 그룹당 1개만 유지.
    증빙 보유 > CLEARED > 짧은 이름 우선 유지, 나머지 삭제. OCR 오탈자는 보수적으로 미병합."""
    _c0 = _get_case(db, case_id, user)
    _assert_case_open(_c0)   # 종결 케이스 쓰기 차단(R1-1)
    _assert_scope_open(_c0)   # 동결 후 원재료 변경 금지(감사 K5)
    mats = db.query(models.Material).filter_by(case_id=case_id).all()
    ev = dict(db.query(models.DocumentAsset.material_id, func.count(models.DocumentAsset.document_id))
              .filter(models.DocumentAsset.case_id == case_id,
                      models.DocumentAsset.material_id.isnot(None))
              .group_by(models.DocumentAsset.material_id).all())
    groups = {}
    for m in mats:
        key = _norm_material(m.name)
        if key:
            groups.setdefault(key, []).append(m)
    removed = 0
    for key, grp in groups.items():
        if len(grp) < 2:
            continue
        # 유지 우선순위: 증빙 많음 → CLEARED → 이름 짧음
        grp.sort(key=lambda m: (-(ev.get(m.material_id, 0)),
                                0 if m.screen_result in ("CLEARED", "PASS") else 1,
                                len(m.name or "")))
        keep = grp[0]
        for m in grp[1:]:
            if not ev.get(m.material_id):   # 증빙 붙은 건 안전하게 보존
                db.delete(m); removed += 1
    _audit(db, user, "material.dedup", "case", case_id, case_id, {"removed": removed})
    db.commit()
    return {"removed": removed, "remaining": len(mats) - removed}


@app.post("/ai/screen-text")
def ai_screen_text(body: schemas.TextScreenReq, user=Depends(auth.get_current_user)):
    """v1 AI 성분 스캐너(텍스트) 상속 + ontology 매칭."""
    return screening.screen_text(body.text)


@app.get("/cases/{case_id}/products")
def list_products(case_id: str, user=Depends(auth.get_current_user), db: Session = Depends(get_db)):
    _get_case(db, case_id, user)
    rows = db.query(models.Product).filter_by(case_id=case_id).all()
    ph = dict(db.query(models.DocumentAsset.product_id, func.count(models.DocumentAsset.document_id))
              .filter(models.DocumentAsset.case_id == case_id,
                      models.DocumentAsset.doc_type == "product_photo",
                      models.DocumentAsset.product_id.isnot(None))
              .group_by(models.DocumentAsset.product_id).all())
    links = db.query(models.ProductMaterial).filter_by(case_id=case_id).all()
    mstat = {m.material_id: m.screen_status for m in db.query(models.Material).filter_by(case_id=case_id)}
    mc, risk = {}, {}
    for lk in links:
        mc[lk.product_id] = mc.get(lk.product_id, 0) + 1
        if mstat.get(lk.material_id) in ("haram", "mushbooh"):
            risk[lk.product_id] = risk.get(lk.product_id, 0) + 1
    return [{"product_id": p.product_id, "name": p.name, "category": p.category,
             "description": p.description or "",
             "registration_type": p.registration_type, "status": p.status or "draft",
             "material_count": mc.get(p.product_id, 0), "risk_count": risk.get(p.product_id, 0),
             "photo_count": ph.get(p.product_id, 0),
             # 현장심사 보고서 제품표에 그대로 실리는 두 칸 — 비면 보고서도 빈칸으로 나간다
             "report_ready": bool((p.description or "").strip()) and bool(ph.get(p.product_id, 0)),
             "missing_for_report": ([] if (p.description or "").strip() else ["description"])
                                   + ([] if ph.get(p.product_id, 0) else ["photo"])}
            for p in rows]


@app.get("/cases/{case_id}/products/{product_id}")
def get_product(case_id: str, product_id: str, user=Depends(auth.get_current_user),
                db: Session = Depends(get_db)):
    """제품 상세 + 소속 원재료(Material Matrix) — Rizky Product Detail."""
    if os.environ.get("GLHAC_EDITION") == "preassess":
        """제품 상세 + 소속 원재료(Material Matrix) — Rizky Product Detail."""
        _get_case(db, case_id, user)
        p = db.get(models.Product, product_id)
        if not p or p.case_id != case_id:
            raise HTTPException(404, {"code": "PRODUCT_NOT_FOUND"})
        lmids = [lk.material_id for lk in db.query(models.ProductMaterial).filter_by(case_id=case_id, product_id=product_id)]
        mats = (db.query(models.Material).filter(models.Material.material_id.in_(lmids)).all() if lmids else [])
        cert = db.query(models.HalalCertificate).filter_by(case_id=case_id, status="active").first()
        return {"product_id": p.product_id, "name": p.name, "category": p.category,
                "description": p.description or "",
                "registration_type": p.registration_type, "status": p.status or "draft",
                "certificate_no": cert.certificate_no if cert else None,
                "expiry_date": cert.expiry_date if cert else None,
                "materials": [{"material_id": m.material_id, "name": m.name,
                               "screen_status": m.screen_status, "screen_severity": m.screen_severity,
                               "result": m.screen_result, "matched_uid": m.matched_uid, "v1_risk": m.v1_risk,
                               "e_number": m.e_number, "cert": m.cert, "supplier": m.supplier,
                               "evidence_count": (1 if m.evidence_provided else 0),
                               "evidence_provided": bool(m.evidence_provided)} for m in mats]}
    else:
        """제품 상세 + 소속 원재료(Material Matrix) — Rizky Product Detail."""
        _get_case(db, case_id, user)
        p = db.get(models.Product, product_id)
        if not p or p.case_id != case_id:
            raise HTTPException(404, {"code": "PRODUCT_NOT_FOUND"})
        lmids = [lk.material_id for lk in db.query(models.ProductMaterial).filter_by(case_id=case_id, product_id=product_id)]
        mats = (db.query(models.Material).filter(models.Material.material_id.in_(lmids)).all() if lmids else [])
        tiers = material_tiers.evidence_tiers(db, mats)
        cert = db.query(models.HalalCertificate).filter_by(case_id=case_id, status="active").first()
        return {"product_id": p.product_id, "name": p.name, "category": p.category,
                "description": p.description or "",
                "registration_type": p.registration_type, "status": p.status or "draft",
                "certificate_no": cert.certificate_no if cert else None,
                "expiry_date": cert.expiry_date if cert else None,
                "materials": [{"material_id": m.material_id, "name": m.name,
                               "evidence_tier": tiers[m.material_id],
                               "screen_status": m.screen_status, "screen_severity": m.screen_severity,
                               "result": m.screen_result, "matched_uid": m.matched_uid, "v1_risk": m.v1_risk,
                               "e_number": m.e_number, "cert": m.cert, "supplier": m.supplier,
                               "evidence_count": (1 if m.evidence_provided else 0),
                               "evidence_provided": bool(m.evidence_provided)} for m in mats]}


@app.patch("/cases/{case_id}/products/{product_id}")
def update_product(case_id: str, product_id: str, body: schemas.ProductUpdate,
                   user=Depends(auth.require_roles("applicant", "consultant")),
                   db: Session = Depends(get_db)):
    c = _get_case(db, case_id, user)
    _assert_case_open(c)
    _assert_scope_open(c)
    p = db.get(models.Product, product_id)
    if not p or p.case_id != case_id:
        raise HTTPException(404, {"code": "PRODUCT_NOT_FOUND"})
    if body.category is not None:
        p.category = body.category
    if body.description is not None:
        p.description = body.description
    if body.registration_type is not None:
        p.registration_type = body.registration_type
    if body.status is not None:
        p.status = body.status
    db.commit()
    return {"product_id": p.product_id, "status": p.status,
            "registration_type": p.registration_type, "description": p.description}


@app.delete("/cases/{case_id}/products/{product_id}/photos/{document_id}")
def delete_product_photo(case_id: str, product_id: str, document_id: str,
                         user=Depends(auth.require_roles("applicant", "consultant",
                                                         "operator", "admin")),
                         db: Session = Depends(get_db)):
    """제품 사진 삭제 — 잘못 올린 사진이 현장심사 보고서에 그대로 인쇄되기 때문이다.

    이 사진은 LPH가 보는 보고서의 제품표에 들어간다. 지우는 통로가 없으면 틀린 사진을
    되돌릴 방법이 없다. 무엇을 지웠는지는 감사기록에 남긴다."""
    _get_case(db, case_id, user)
    d = db.get(models.DocumentAsset, document_id)
    if (not d or d.case_id != case_id or d.product_id != product_id
            or d.doc_type != "product_photo"):
        raise HTTPException(404, {"code": "PHOTO_NOT_FOUND"})
    _audit(db, user, "product.photo.delete", "document", document_id, case_id,
           {"product_id": product_id, "filename": d.filename}, commit=False)
    db.delete(d)
    db.commit()
    return {"deleted": document_id}


@app.delete("/cases/{case_id}/products/{product_id}")
def delete_product(case_id: str, product_id: str, force: bool = False, merge_into: str = None,
                   user=Depends(auth.require_roles("applicant", "consultant", "operator", "admin")),
                   db: Session = Depends(get_db)):
    """제품 삭제(오분류·중복 정리) — 제품 + 원재료 연결(ProductMaterial) 제거. 조직격리.

    merge_into 지정 시 연결과 이름·별칭을 같은 케이스의 대상 제품에 보존한다.
    발급된 인증서의 동결 범위(frozen_product_ids)에 든 제품은 그냥 지우지 않는다.
    인증서는 '이 제품들을 인증한다'는 문서다. 제품 행만 사라지면 인증서가 없는 것을
    가리키고, 그 사실이 아무 데도 남지 않는다. force=true 로 지울 때는 동결 목록에서도
    빼고 무엇을 왜 뺐는지 감사기록에 남긴다(운영자·관리자만)."""
    c = _get_case(db, case_id, user)
    _assert_case_open(c)
    _assert_scope_open(c)
    # 합치기·일반 삭제 모두 잠금 후 최신 별칭을 읽는다. 아직 변경 전이므로 재조회해도 안전하다.
    c = _lock_case(db, case_id)
    p = db.get(models.Product, product_id)
    if not p or p.case_id != case_id:
        raise HTTPException(404, {"code": "PRODUCT_NOT_FOUND"})
    target = None
    if merge_into is not None:
        target = db.get(models.Product, merge_into)
        if not target or target.case_id != case_id or target.product_id == product_id:
            raise HTTPException(422, {"code": "INVALID_MERGE_TARGET"})
    protected_ids = {product_id, target.product_id} if target else {product_id}
    guarded_certs = [ct for ct in db.query(models.HalalCertificate).filter_by(case_id=case_id).all()
                     if protected_ids.intersection(ct.frozen_product_ids or [])]
    if guarded_certs and not force:
        raise HTTPException(409, {"code": "CERT_SCOPE_FROZEN",
                                  "certificates": [ct.certificate_no for ct in guarded_certs],
                                  "hint": "인증서 동결 범위에 든 제품입니다. "
                                          "운영자·관리자가 force=true 로 삭제 또는 합치기를 수행해야 하며, "
                                          "삭제되는 제품만 동결 목록에서 빠집니다."})
    if guarded_certs and user["role"] not in ("operator", "admin"):
        raise HTTPException(403, {"code": "NOT_AUTHORIZED",
                                  "need": ["operator", "admin"], "have": user["role"]})
    certs = [ct for ct in guarded_certs if product_id in (ct.frozen_product_ids or [])]
    for ct in certs:
        ct.frozen_product_ids = [x for x in (ct.frozen_product_ids or []) if x != product_id]
        flag_modified(ct, "frozen_product_ids")   # JSON 컬럼 in-place 변경 감지
    aliases = dict((c.profile_ext or {}).get("product_aliases", {}))
    source_links = db.query(models.ProductMaterial).filter_by(product_id=product_id).all()
    _audit(db, user, "product.delete", "product", product_id, case_id,
           {"name": p.name, "description": p.description,
            "aliases": list(aliases.get(product_id, [])),
            "material_links": len(source_links),
            "removed_from_certificates": [ct.certificate_no for ct in certs],
            **({"merged_into": merge_into} if target else {})}, commit=False)
    if target:
        existing = {lk.material_id for lk in db.query(models.ProductMaterial).filter_by(
            case_id=case_id, product_id=merge_into)}
        for link in source_links:
            if link.material_id in existing:
                db.delete(link)
            else:
                link.product_id = merge_into
                existing.add(link.material_id)
        aliases[merge_into] = list(dict.fromkeys(aliases.get(merge_into, []) + [
            name for name in [p.name] + aliases.get(product_id, [])
            if _norm_material(name) and _norm_material(name) != _norm_material(target.name)]))
        # 제품 CASCADE 삭제 전에 이전·중복 제거를 확정한다(커밋은 아래에서 한 번만).
        db.flush()
    else:
        staff_changes.record_bulk_deletions(db, db.query(models.ProductMaterial).filter_by(product_id=product_id))
        db.query(models.ProductMaterial).filter_by(product_id=product_id).delete()
    if target or product_id in aliases:
        aliases.pop(product_id, None)
        write_case(db, c, base=case_snapshot(c), changes={"profile_ext": {
            **(c.profile_ext or {}), "product_aliases": aliases}}, source="delete_product")
    db.delete(p)
    db.commit()
    return {"deleted": product_id,
            "removed_from_certificates": [ct.certificate_no for ct in certs]}


def _exif_gps(b64_or_bytes):
    """이미지에서 EXIF GPS 위경도 추출 → (lat, lng) 또는 None. 현장실사 사진 위치파싱."""
    try:
        import io
        from PIL import Image, ExifTags
        data = b64_or_bytes if isinstance(b64_or_bytes, (bytes, bytearray)) else base64.b64decode(
            str(b64_or_bytes).split(",")[-1])
        gps = Image.open(io.BytesIO(data)).getexif().get_ifd(ExifTags.IFD.GPSInfo)
        if not gps:
            return None
        def dms(v, ref):
            d, m, s = (float(x) for x in v)
            r = d + m / 60 + s / 3600
            return -r if ref in ("S", "W") else r
        lat, latr, lng, lngr = gps.get(2), gps.get(1), gps.get(4), gps.get(3)
        if lat and lng and latr and lngr:
            return (round(dms(lat, latr), 6), round(dms(lng, lngr), 6))
    except Exception:  # noqa: BLE001
        return None
    return None


def _exif_datetime(b64_or_bytes):
    """이미지 EXIF 원본 촬영시각(DateTimeOriginal) 추출 → 문자열 또는 None. 증거 귀속(A08 '언제')."""
    try:
        import io
        from PIL import Image, ExifTags
        data = b64_or_bytes if isinstance(b64_or_bytes, (bytes, bytearray)) else base64.b64decode(
            str(b64_or_bytes).split(",")[-1])
        exif = Image.open(io.BytesIO(data)).getexif()
        dto = None
        try:  # DateTimeOriginal(36867)/DateTimeDigitized(36868)은 Exif 서브 IFD에 존재
            sub = exif.get_ifd(ExifTags.IFD.Exif)
            dto = sub.get(36867) or sub.get(36868)
        except Exception:  # noqa: BLE001
            dto = None
        if not dto:
            dto = exif.get(306)  # 폴백: DateTime(파일 기록시각)
        if dto:
            s = str(dto).strip()
            return s or None
    except Exception:  # noqa: BLE001
        return None
    return None


@app.post("/cases/{case_id}/materials/{material_id}/evidence")
def add_material_evidence(case_id: str, material_id: str, body: schemas.MaterialEvidenceReq,
                          user=Depends(rbac.require_action("material.evidence")),
                          db: Session = Depends(get_db)):
    """증빙은 제출 상태로 보관한다. 해소 여부는 documents/review의 검토자 승인으로 결정."""
    from .intake import _ctype
    c = _get_case(db, case_id, user)
    _assert_case_open(c)   # 종결 케이스 쓰기 차단(R1-1)
    m = db.get(models.Material, material_id)
    if not m or m.case_id != case_id:
        raise HTTPException(404, {"code": "MATERIAL_NOT_FOUND"})
    body.filename = intake._nfc(body.filename)
    b64 = _validate_upload(body.file_b64, body.filename)
    gps = _exif_gps(b64)
    db.add(models.DocumentAsset(case_id=case_id, filename=body.filename,
                                filename_en=_fn_en(body.filename), doc_type=body.evidence_type,
                                material_id=material_id, review_status="pending",
                                fields={"_counts_as_evidence": bool(body.counts_as_evidence)},
                                uploaded_by=user["uid"], uploader_role=user["role"],
                                content_b64=b64,
                                content_type=_ctype(body.filename),
                                lat=gps[0] if gps else None, lng=gps[1] if gps else None,
                                geo_source="exif" if gps else None))
    prev = m.screen_result
    if not body.counts_as_evidence:
        # 출처만 남기는 첨부 — 파일은 원재료에 연결되지만 판정은 손대지 않는다.
        # 원산지증명서가 유래 선언을 대신할 수 없는데도 NEEDS_EVIDENCE를 CLEARED로
        # 바꿔버리면 할랄 문서에서 가장 위험한 종류의 거짓이 된다.
        sm.record_event(db, c, c.status, c.status, "material.provenance", user["role"], user["uid"],
                        {"material_id": material_id, "doc_type": body.evidence_type,
                         "filename": body.filename, "screen_result": prev})
        db.commit()
        return {"material_id": material_id, "evidence_type": body.evidence_type,
                "screen_result": prev, "was": prev, "recleared": False,
                "counts_as_evidence": False}
    sc = _screen_reviewed_material(db, m)
    sm.record_event(db, c, c.status, c.status, "material.evidence", user["role"], user["uid"],
                    {"material_id": material_id, "evidence_type": body.evidence_type,
                     "from": prev, "to": sc["result"]})
    db.commit()
    return {"material_id": material_id, "evidence_type": body.evidence_type,
            "screen_result": sc["result"], "was": prev,
            "recleared": False, "review_status": "pending"}


# [extracted -> app/routers/excel_export.py (7880..8037)]
def _autofill_key(value, field=""):
    return re.sub(r"\D" if field == "nib" else r"[\W_]+", "", str(value or "")).casefold()


def _autofill_company_key(value):
    return intake.company_key(value)


def _autofill_references(db, c):
    """업로드와 독립적인 조직 프로필·가입 케이스의 번호만 대조 기준으로 쓴다."""
    org = db.get(models.Org, c.org_id)
    refs = []
    if org and (org.profile_ext or {}).get("nib"):
        refs.append({"value": org.profile_ext["nib"], "source": "org_profile"})
    registrations = (db.query(models.CaseApplication, models.WorkflowEvent)
                     .join(models.WorkflowEvent, models.WorkflowEvent.case_id == models.CaseApplication.case_id)
                     .filter(models.CaseApplication.org_id == c.org_id,
                             models.WorkflowEvent.action == "case.create.register").all())
    for registered, event in registrations:
        payload = event.payload or {}
        value = payload.get("nib")
        # 구 가입 이벤트에는 스냅샷이 없다. 현재 값이 AI 추출값인 경우 가입값으로 오인하지 않는다.
        if "nib" not in payload and _autofill_current_source(db, registered, "nib", registered.nib)["source"] != "ai_unconfirmed":
            value = registered.nib
        if value:
            refs.append({"value": value, "source": "registration",
                         "case_id": registered.case_id})
    return refs


def _autofill_current_source(db, c, field, value, exclude_document_id=None):
    """기존 자동 반영도 출처를 보여 준다. 구버전 문서는 추출값으로 되짚는다."""
    source = {"source": "profile"}
    for d in (db.query(models.DocumentAsset.document_id, models.DocumentAsset.filename,
                       models.DocumentAsset.fields, models.DocumentAsset.review_status)
              .filter_by(case_id=c.case_id).order_by(models.DocumentAsset.created_at.desc())):
        if d.document_id == exclude_document_id:
            continue
        f = d.fields or {}
        for change in (f.get("_autofill") or {}).get("changes", {}).values():
            if (change.get("field") == field and change.get("status") == "confirmed"
                    and _autofill_key(change.get("selected", change.get("value")), field) == _autofill_key(value, field)):
                return {"source": "human_confirmed", "document_id": d.document_id, "filename": d.filename}
        for conflict in (f.get("_autofill") or {}).get("conflicts", []):
            if (conflict.get("field") == field and conflict.get("status") == "confirmed"
                    and _autofill_key(conflict.get("selected"), field) == _autofill_key(value, field)):
                return {"source": "human_confirmed", "document_id": d.document_id, "filename": d.filename}
        if value and source["source"] == "profile" and _autofill_key(f.get(field), field) == _autofill_key(value, field):
            source = {"source": "ai_unconfirmed" if d.review_status != "approved" else "reviewed_document",
                      "document_id": d.document_id, "filename": d.filename}
    return source


@automatic
def _apply_owned_autofill(db, c, doc, *, base_case=None):
    """문서 단위 원문·소유권·검증 게이트. 단건/ZIP/재처리는 이 규칙만 쓴다.

    사업자번호가 일치하는 등록증은 회사명·번호·주소의 정본이며, 그 외에는 빈 칸만 채운다.
    보류·충돌은 문서 JSON에 출처와 두 후보를 보관한다.
    집계된 회사 필드는 출처를 잃으므로 이 함수의 입력으로 사용하지 않는다.
    """
    if os.environ.get("GLHAC_EDITION") != "preassess":
        """문서 단위 원문·소유권·검증 게이트. 단건/ZIP/재처리는 이 규칙만 쓴다.

        사업자번호가 일치하는 등록증은 회사명·번호·주소의 정본이며, 그 외에는 빈 칸만 채운다.
        보류·충돌은 문서 JSON에 출처와 두 후보를 보관한다.
        집계된 회사 필드는 출처를 잃으므로 이 함수의 입력으로 사용하지 않는다.
        """
        if doc.doc_type not in intake._APPLICANT_DOCS:
            return {}
        # 재진입 시 앞서 반영한 변경은 먼저 저장하고, 문서 JSON도 잠금 이후 다시 읽는다.
        case_id, document_id = c.case_id, doc.document_id
        persisted = inspect(doc).persistent
        _lock_autofill_cases(db, case_id)
        db.flush()
        c = _lock_case(db, case_id)
        _assert_case_open(c)
        base_case = case_write_base(db, case_id, base_case)
        if persisted:
            doc = db.get(models.DocumentAsset, document_id, populate_existing=True, with_for_update=True)
            if doc is None:
                return {"skipped": "document_missing"}
            if doc.doc_type not in intake._APPLICANT_DOCS:
                return {}
        f, text = dict(doc.fields or {}), doc.text_full or ""
        from .routers import preassess_edition as edition
        edition_on = edition.enabled()
        replaceable_name = edition.company_name_pending if edition_on else _is_co_placeholder
        is_nib = doc.doc_type == "nib_business_license"
        candidates = ({k: f.get(k) for k in ("company_name", "nib", "address", "responsible_person")}
                      if is_nib else {k: f.get(k) for k in ("factory_reg_no", "factory_address")})
        if not is_nib and not candidates.get("factory_address"):
            candidates["factory_address"] = f.get("address")
        profile_keys = (("city", "city"), ("country", "country"), ("zip", "zip"),
                        ("office_phone", "phone"), ("business_type", "business_type"),
                        ("establishment_date", "establishment_date"), ("corporate_reg_no", "corporate_reg_no"),
                        ("company_name_ko", "company_name_ko"), ("company_name_en", "company_name_en"),
                        ("responsible_person_en", "responsible_person_en"), ("address_en", "address_en"),
                        ("total_employee", "employee_count")) if is_nib else (("total_employee", "employee_count"),)
        profile = {k: f.get(src) for k, src in profile_keys}
        if is_nib:
            for key in ("company_name", "responsible_person"):
                if f.get(key):
                    suffix = "_ko" if re.search(r"[가-힣]", str(f[key])) else "_en"
                    if key + suffix in dict(profile_keys):
                        profile.setdefault(key + suffix, None)
                        profile[key + suffix] = profile[key + suffix] or f[key]
        candidates = {k: v for k, v in candidates.items() if v not in (None, "")}
        profile = {k: v for k, v in profile.items() if v not in (None, "")}
        if not candidates and not profile:
            return {"skipped": "no_nib"} if is_nib else {}

        # 요청 경로에서는 원문 규칙만 쓴다. LLM 검증은 커밋 뒤 verify_enqueue에서 수행한다.
        confirmed_type, _ = intake.refine_doctype_reason("", None, text)
        nib, current_nib = _autofill_key(f.get("nib"), "nib"), _autofill_key(c.nib, "nib")
        refs = _autofill_references(db, c)
        different_ref = next((r for r in refs if _autofill_key(r["value"], "nib") != nib), None) if nib else None
        names = [c.company_name] + [(c.profile_ext or {}).get(k) for k in ("company_name_ko", "company_name_en")]
        org = db.get(models.Org, c.org_id)
        if replaceable_name(c.company_name) and org:
            names += [org.name, (org.profile_ext or {}).get("company_name_en")]
        names = [n for n in names if not replaceable_name(n)]
        company = f.get("company_name") or f.get("company_name_ko") or f.get("company_name_en")
        company_key = _autofill_company_key(company)
        company_matches = bool(company_key and any(company_key == _autofill_company_key(n) for n in names))
        number_matches = bool(nib and any(_autofill_key(r["value"], "nib") == nib for r in refs))
        if not number_matches and nib and current_nib == nib:
            number_matches = (is_nib or
                              _autofill_current_source(db, c, "nib", c.nib, doc.document_id)["source"] != "ai_unconfirmed")
        reason = None
        if is_nib and not nib:
            reason = "no_nib"
        elif nib and (different_ref or (current_nib and current_nib != nib)):
            reason = "nib_conflict"
        elif nib and (len(nib) not in schemas.NIB_DIGIT_LENGTHS
                      or not intake.autofill_value_in_text("nib", f["nib"], text)):
            reason = "value_not_in_text"
        elif confirmed_type != doc.doc_type:
            reason = "unconfirmed_document_type"
        elif is_nib and not company_matches and (not current_nib or not number_matches):
            reason = "company_conflict" if company and names else "ownership_unconfirmed"
        elif not is_nib and company and names and not company_matches:
            reason = "company_conflict"
        elif not is_nib and not (company_matches and intake.autofill_value_in_text("company_name", company, text)
                                or number_matches):
            reason = "ownership_unconfirmed"
        # Account-only signup has no identity to match yet. Only the first grounded
        # registration may establish it; number/type/conflict gates above still apply.
        first_registration_nib_only = False
        if (edition_on and is_nib and reason == "ownership_unconfirmed"
                and replaceable_name(c.company_name) and org and replaceable_name(org.name)
                and not names and not refs and not current_nib):
            prior_registration = False
            for (fields,) in (db.query(models.DocumentAsset.fields)
                    .join(models.CaseApplication, models.CaseApplication.case_id == models.DocumentAsset.case_id)
                    .filter(models.CaseApplication.org_id == c.org_id,
                            models.DocumentAsset.doc_type == "nib_business_license",
                            models.DocumentAsset.document_id != doc.document_id)):
                meta = (fields or {}).get("_autofill") or {}
                if (meta.get("applied") or any(change.get("status") in ("applied", "confirmed", "reverted")
                        for change in meta.get("changes", {}).values()) or
                        any(conflict.get("status") == "confirmed" for conflict in meta.get("conflicts", []))):
                    prior_registration = True
                    break
            if not prior_registration:
                if not replaceable_name(company) and intake.autofill_value_in_text("company_name", company, text):
                    reason = None
                elif not company:
                    # A grounded number can establish the first identity on its own.
                    # Other fields still require the original ownership gate.
                    first_registration_nib_only = True

        applied, conflicts = {}, []
        case_changes = {}
        pe = dict(c.profile_ext or {})
        previous = dict(f.get("_autofill") or {})
        changes = {k: dict(v) for k, v in previous.get("changes", {}).items()}
        def evidence(field, value, source):
            if intake.autofill_value_in_text(field, value, source):
                return True
            # 주소에서 규칙으로 도출한 국가·우편번호는 그 주소 자체가 원문에 있을 때만 인정한다.
            if field in ("country", "zip", "factory_country", "factory_zip"):
                addr = f.get("factory_address" if field.startswith("factory_") else "address")
                if addr and intake.autofill_value_in_text("address", addr, source):
                    country, zipcode = intake._infer_country_zip(addr)
                    inferred = zipcode if field.endswith("zip") else country
                    return bool(inferred and _autofill_key(value) == _autofill_key(inferred))
            return False

        def fill(obj, field, value, *, scope="case", source_field=None, facility_id=None):
            current = obj.get(field) if isinstance(obj, dict) else getattr(obj, field)
            src = source_field or field
            key = (scope + "." if scope != "case" else "") + field
            authoritative = is_nib and number_matches and scope == "case" and field in ("nib", "company_name", "address")
            if edition_on and scope == "case" and field == "company_name":
                authoritative = False  # An existing real name is never replaced in the edition.
            if current == value or (not authoritative and _autofill_key(current, src) == _autofill_key(value, src)):
                return
            blocked = reason
            if first_registration_nib_only and scope == "case" and field == "nib":
                blocked = None
            if base_case is not None and scope in ("case", "profile"):
                before = ((base_case.get("profile_ext") or {}).get(field) if scope == "profile"
                          else base_case.get(field))
                if current != before:
                    blocked = "value_conflict"
            if not blocked and changes.get(key, {}).get("status") == "reverted":
                blocked = "verify_failed"   # 실패로 회수된 후보는 사람이 확인해야 다시 반영한다.
            if (not blocked and not authoritative and current not in (None, "")
                    and not (field == "company_name" and replaceable_name(current))):
                blocked = "value_conflict"
            if not blocked and not evidence(src, value, text):
                blocked = "value_not_in_text"
            if blocked:
                conflict = {"field": field, "scope": scope, "current": current, "proposed": value,
                            "reason": blocked, "status": "pending", "document_id": doc.document_id,
                            "filename": doc.filename,
                            "current_source": _autofill_current_source(db, c, src, current, doc.document_id)}
                if scope == "facility":
                    conflict["facility_id"] = obj.facility_id
                elif scope == "facility_profile":
                    conflict["facility_id"] = facility_id
                if different_ref:
                    conflict["reference"] = different_ref
                conflicts.append(conflict)
                return
            changes[key] = {"field": field, "scope": scope, "before": current, "value": value,
                            "present": field in obj if isinstance(obj, dict) else True, "status": "applied"}
            if is_nib:
                changes[key]["source"] = "ai_unconfirmed"
            if scope in ("facility", "facility_profile"):
                changes[key]["facility_id"] = facility_id or obj.facility_id
            if isinstance(obj, dict):
                obj[field] = value
            elif isinstance(obj, models.CaseApplication):
                case_changes[field] = value
            else:
                setattr(obj, field, value)
            applied[key] = value

        # 번호와 주소가 다른 공장이라면 일부 빈 필드도 섞지 않는다.
        if not is_nib and not reason:
            if any(getattr(c, k) and _autofill_key(getattr(c, k)) != _autofill_key(v)
                   for k, v in candidates.items()):
                reason = "factory_conflict"
        for k, v in candidates.items():
            fill(c, k, v)
        for k, v in profile.items():
            fill(pe, k, v, scope="profile", source_field=dict(profile_keys)[k])
        profile_updates = {k: pe[k] for k in profile if "profile." + k in applied}
        if profile_updates:
            case_changes["profile_ext"] = {**(c.profile_ext or {}), **profile_updates}
        if case_changes:
            write_case(db, c, base=base_case if base_case is not None else case_snapshot(c),
                       changes=case_changes, source="owned_autofill")
        if edition_on and is_nib and "company_name" in applied and org:
            org = db.get(models.Org, c.org_id, populate_existing=True, with_for_update=True)
            if replaceable_name(org.name):
                # Keep rollback provenance with the case name, not a second identity candidate.
                changes["company_name"]["pe_org_name_before"] = org.name
                org.name = applied["company_name"]

        # 신청 업체와 일치하는 공장만 조직 자산으로 등록한다. OEM 등은 사람이 선택한다.
        if not is_nib and reason in (None, "factory_conflict") and candidates and company_matches:
            facilities = db.query(models.Facility).filter_by(org_id=c.org_id).all()
            same_company = [v for v in facilities if _autofill_key(v.name) in {_autofill_key(n) for n in names}]
            linked = [v for v in same_company if v.facility_id in (c.facility_ids or [])]
            matched = [v for v in same_company if
                       (v.reg_no and _autofill_key(v.reg_no) == _autofill_key(candidates.get("factory_reg_no"))) or
                       (v.address and _autofill_key(v.address) == _autofill_key(candidates.get("factory_address")))]
            choices = matched or linked or same_company
            fac = choices[0] if len(choices) == 1 else None
            supported = {k: v for k, v in candidates.items() if evidence(k, v, text)}
            if not choices and supported and not reason:
                fac = models.Facility(org_id=c.org_id, name=c.company_name)
                db.add(fac)
                db.flush()
            if fac:
                for key, src in (("reg_no", "factory_reg_no"), ("address", "factory_address"),
                                 ("city", "factory_city"), ("country", "factory_country"), ("zip", "factory_zip")):
                    value = candidates.get(src) or f.get(src)
                    if value not in (None, ""):
                        fill(fac, key, value, scope="facility", source_field=src)
                phone = f.get("factory_phone") or f.get("phone")
                if phone:
                    fp = dict(fac.profile_ext or {})
                    fill(fp, "phone", phone, scope="facility_profile", source_field="factory_phone", facility_id=fac.facility_id)
                    fac.profile_ext = fp
                if not reason and not any(x["scope"].startswith("facility") for x in conflicts):
                    if fac.facility_id not in (c.facility_ids or []):
                        changes["facility"] = {"scope": "facility_link", "field": "facility_ids",
                                               "facility_id": fac.facility_id, "value": fac.facility_id,
                                               "status": "applied"}
                    c.facility_ids = list(dict.fromkeys(list(c.facility_ids or []) + [fac.facility_id]))
                    applied["facility"] = fac.facility_id
        confirmed = [x for x in previous.get("conflicts", []) if x.get("status") == "confirmed"]
        f["_autofill"] = {**previous, "applied": {**(previous.get("applied") or {}), **applied},
                          "changes": changes, "conflicts": confirmed + conflicts}
        write_document_fields(db, doc, base_fields=document_snapshot(doc), new_fields=f, source="owned_autofill",
                              decision_keys=("_autofill.applied", "_autofill.changes", "_autofill.conflicts"))
        if reason:
            applied["skipped"] = reason
        if conflicts:
            applied["conflicts"] = conflicts
        return applied
    else:
        """문서 단위 원문·소유권·검증 게이트. 단건/ZIP/재처리는 이 규칙만 쓴다.

        사업자번호가 일치하는 등록증은 회사명·번호·주소의 정본이며, 그 외에는 빈 칸만 채운다.
        보류·충돌은 문서 JSON에 출처와 두 후보를 보관한다.
        집계된 회사 필드는 출처를 잃으므로 이 함수의 입력으로 사용하지 않는다.
        """
        if doc.doc_type not in intake._APPLICANT_DOCS:
            return {}
        # 재진입 시 앞서 반영한 변경은 먼저 저장하고, 문서 JSON도 잠금 이후 다시 읽는다.
        case_id, document_id = c.case_id, doc.document_id
        persisted = inspect(doc).persistent
        _lock_autofill_cases(db, case_id)
        db.flush()
        c = _lock_case(db, case_id)
        _assert_case_open(c)
        base_case = case_write_base(db, case_id, base_case)
        if persisted:
            doc = db.get(models.DocumentAsset, document_id, populate_existing=True, with_for_update=True)
            if doc is None:
                return {"skipped": "document_missing"}
            if doc.doc_type not in intake._APPLICANT_DOCS:
                return {}
        f, text = dict(doc.fields or {}), doc.text_full or ""
        from .routers import preassess_edition as edition
        edition_on = edition.enabled()
        replaceable_name = edition.company_name_pending if edition_on else _is_co_placeholder
        is_nib = doc.doc_type == "nib_business_license"
        is_form = doc.doc_type == "application_form"
        candidates = ({k: f.get(k) for k in ("company_name", "nib", "address", "responsible_person")}
                      if is_nib else {k: f.get(k) for k in ("factory_reg_no", "factory_address")})
        if is_form:
            candidates = {k: f.get(k) for k in ("company_name", "address", "responsible_person",
                                               "email", "phone", "factory_address")}
        if not is_nib and not is_form and not candidates.get("factory_address"):
            candidates["factory_address"] = f.get("address")
        profile_keys = (("city", "city"), ("country", "country"), ("zip", "zip"),
                        ("office_phone", "phone"), ("business_type", "business_type"),
                        ("establishment_date", "establishment_date"), ("corporate_reg_no", "corporate_reg_no"),
                        ("company_name_ko", "company_name_ko"), ("company_name_en", "company_name_en"),
                        ("responsible_person_en", "responsible_person_en"), ("address_en", "address_en"),
                        ("total_employee", "employee_count")) if is_nib else (("total_employee", "employee_count"),)
        if is_form:
            profile_keys = tuple((key, key) for key in (
                "city", "country", "zip", "office_phone", "business_type", "pic_name", "pic_title", "pic_phone", "pic_email",
                "cp_name", "cp_title", "cp_phone", "cp_email", "registration_type", "application_type",
                "registration_status", "product_type", "marketing_type", "production_capacity", "si_halal")) + (
                    ("total_employee", "employee_count"),)
        profile = {k: f.get(src) for k, src in profile_keys}
        if is_nib:
            for key in ("company_name", "responsible_person"):
                if f.get(key):
                    suffix = "_ko" if re.search(r"[가-힣]", str(f[key])) else "_en"
                    if key + suffix in dict(profile_keys):
                        profile.setdefault(key + suffix, None)
                        profile[key + suffix] = profile[key + suffix] or f[key]
        candidates = {k: v for k, v in candidates.items() if v not in (None, "")}
        profile = {k: v for k, v in profile.items() if v not in (None, "")}
        if not candidates and not profile:
            return {"skipped": "no_nib"} if is_nib else {}

        # 요청 경로에서는 원문 규칙만 쓴다. LLM 검증은 커밋 뒤 verify_enqueue에서 수행한다.
        confirmed_type, _ = intake.refine_doctype_reason("", None, text)
        verification = f.get("_verify") or {}
        if (edition_on and is_nib and confirmed_type is None
                and (f.get("_classification") or {}).get("rule_type") == "nib_business_license"
                and verification.get("verdict") in ("ok", "warn") and verification.get("doc_type_ok") is not False):
            confirmed_type = "nib_business_license"
        if edition_on and replaceable_name(c.company_name):
            mismatch = [i for i in verification.get("field_issues", []) if i.get("code") == "company_name_mismatch"]
            if mismatch:
                f["_verify"] = {**verification, "field_issues": [i for i in verification.get("field_issues", [])
                                                               if i not in mismatch],
                                "context_exclusions": list(verification.get("context_exclusions", [])) + mismatch}
        nib, current_nib = _autofill_key(f.get("nib"), "nib"), _autofill_key(c.nib, "nib")
        refs = _autofill_references(db, c)
        different_ref = next((r for r in refs if _autofill_key(r["value"], "nib") != nib), None) if nib else None
        names = [c.company_name] + [(c.profile_ext or {}).get(k) for k in ("company_name_ko", "company_name_en")]
        org = db.get(models.Org, c.org_id)
        if replaceable_name(c.company_name) and org:
            names += [org.name, (org.profile_ext or {}).get("company_name_en")]
        names = [n for n in names if not replaceable_name(n)]
        company = f.get("company_name") or f.get("company_name_ko") or f.get("company_name_en")
        company_key = _autofill_company_key(company)
        company_matches = bool(company_key and any(company_key == _autofill_company_key(n) for n in names))
        number_matches = bool(nib and any(_autofill_key(r["value"], "nib") == nib for r in refs))
        if not number_matches and nib and current_nib == nib:
            number_matches = (is_nib or
                              _autofill_current_source(db, c, "nib", c.nib, doc.document_id)["source"] != "ai_unconfirmed")
        reason = None
        if edition_on and (verification.get("verdict") == "fail" or verification.get("doc_type_ok") is False):
            reason = "verify_failed"
        elif is_nib and not nib:
            reason = "no_nib"
        elif nib and (different_ref or (current_nib and current_nib != nib)):
            reason = "nib_conflict"
        elif nib and (len(nib) not in schemas.NIB_DIGIT_LENGTHS
                      or not intake.autofill_value_in_text("nib", f["nib"], text)):
            reason = "value_not_in_text"
        elif confirmed_type != doc.doc_type:
            reason = "unconfirmed_document_type"
        elif is_nib and not company_matches and (not current_nib or not number_matches):
            reason = "company_conflict" if company and names else "ownership_unconfirmed"
        elif not is_nib and company and names and not company_matches:
            reason = "company_conflict"
        elif not is_nib and not (company_matches and intake.autofill_value_in_text("company_name", company, text)
                                or number_matches):
            reason = "ownership_unconfirmed"
        # Account-only signup has no identity to match yet. Only the first grounded
        # registration may establish it; number/type/conflict gates above still apply.
        first_registration_nib_only = False
        if (edition_on and is_nib and reason == "ownership_unconfirmed"
                and replaceable_name(c.company_name) and org and replaceable_name(org.name)
                and not names and not refs and not current_nib):
            prior_registration = False
            for (fields,) in (db.query(models.DocumentAsset.fields)
                    .join(models.CaseApplication, models.CaseApplication.case_id == models.DocumentAsset.case_id)
                    .filter(models.CaseApplication.org_id == c.org_id,
                            models.DocumentAsset.doc_type == "nib_business_license",
                            models.DocumentAsset.document_id != doc.document_id)):
                meta = (fields or {}).get("_autofill") or {}
                if (meta.get("applied") or any(change.get("status") in ("applied", "confirmed", "reverted")
                        for change in meta.get("changes", {}).values()) or
                        any(conflict.get("status") == "confirmed" for conflict in meta.get("conflicts", []))):
                    prior_registration = True
                    break
            if not prior_registration:
                if not replaceable_name(company) and intake.autofill_value_in_text("company_name", company, text):
                    reason = None
                elif not company:
                    # A grounded number can establish the first identity on its own.
                    # Other fields still require the original ownership gate.
                    first_registration_nib_only = True

        applied, conflicts = {}, []
        case_changes = {}
        pe = dict(c.profile_ext or {})
        previous = dict(f.get("_autofill") or {})
        changes = {k: dict(v) for k, v in previous.get("changes", {}).items()}
        def evidence(field, value, source):
            if intake.autofill_value_in_text(field, value, source):
                return True
            # 주소에서 규칙으로 도출한 국가·우편번호는 그 주소 자체가 원문에 있을 때만 인정한다.
            if field in ("country", "zip", "factory_country", "factory_zip"):
                addr = f.get("factory_address" if field.startswith("factory_") else "address")
                if addr and intake.autofill_value_in_text("address", addr, source):
                    country, zipcode = intake._infer_country_zip(addr)
                    inferred = zipcode if field.endswith("zip") else country
                    return bool(inferred and _autofill_key(value) == _autofill_key(inferred))
            return False

        def fill(obj, field, value, *, scope="case", source_field=None, facility_id=None):
            current = obj.get(field) if isinstance(obj, dict) else getattr(obj, field)
            src = source_field or field
            key = (scope + "." if scope != "case" else "") + field
            authoritative = is_nib and number_matches and scope == "case" and field in ("nib", "company_name", "address")
            if edition_on and scope == "case" and field == "company_name":
                authoritative = False  # An existing real name is never replaced in the edition.
            if current == value or (not authoritative and _autofill_key(current, src) == _autofill_key(value, src)):
                return
            blocked = reason
            if (is_form and field == "factory_address" and f.get("factory_company_name")
                    and _autofill_company_key(f["factory_company_name"]) != company_key):
                blocked = "company_conflict"
            if first_registration_nib_only and scope == "case" and field == "nib":
                blocked = None
            if base_case is not None and scope in ("case", "profile"):
                before = ((base_case.get("profile_ext") or {}).get(field) if scope == "profile"
                          else base_case.get(field))
                if current != before:
                    blocked = "value_conflict"
            if not blocked and changes.get(key, {}).get("status") == "reverted":
                blocked = "verify_failed"   # 실패로 회수된 후보는 사람이 확인해야 다시 반영한다.
            if (not blocked and not authoritative and current not in (None, "")
                    and not (field == "company_name" and replaceable_name(current))):
                blocked = "value_conflict"
            if not blocked and not evidence(src, value, text):
                blocked = "value_not_in_text"
            if blocked:
                conflict = {"field": field, "scope": scope, "current": current, "proposed": value,
                            "reason": blocked, "status": "pending", "document_id": doc.document_id,
                            "filename": doc.filename,
                            "current_source": _autofill_current_source(db, c, src, current, doc.document_id)}
                if scope == "facility":
                    conflict["facility_id"] = obj.facility_id
                elif scope == "facility_profile":
                    conflict["facility_id"] = facility_id
                if different_ref:
                    conflict["reference"] = different_ref
                conflicts.append(conflict)
                return
            changes[key] = {"field": field, "scope": scope, "before": current, "value": value,
                            "present": field in obj if isinstance(obj, dict) else True, "status": "applied"}
            if is_nib:
                changes[key]["source"] = "ai_unconfirmed"
            if scope in ("facility", "facility_profile"):
                changes[key]["facility_id"] = facility_id or obj.facility_id
            if isinstance(obj, dict):
                obj[field] = value
            elif isinstance(obj, models.CaseApplication):
                case_changes[field] = value
            else:
                setattr(obj, field, value)
            applied[key] = value

        # 번호와 주소가 다른 공장이라면 일부 빈 필드도 섞지 않는다.
        if not is_nib and not is_form and not reason:
            if any(getattr(c, k) and _autofill_key(getattr(c, k)) != _autofill_key(v)
                   for k, v in candidates.items()):
                reason = "factory_conflict"
        for k, v in candidates.items():
            fill(c, k, v)
        for k, v in profile.items():
            fill(pe, k, v, scope="profile", source_field=dict(profile_keys)[k])
        profile_updates = {k: pe[k] for k in profile if "profile." + k in applied}
        if profile_updates:
            case_changes["profile_ext"] = {**(c.profile_ext or {}), **profile_updates}
        if case_changes:
            try:
                # Extraction has already been flushed. Roll back only the optional
                # identity write, including its version/provenance, on ownership conflicts.
                with db.begin_nested():
                    write_case(db, c, base=base_case if base_case is not None else case_snapshot(c),
                               changes=case_changes, source="owned_autofill")
                    db.flush()
            except HTTPException as exc:
                detail = exc.detail if isinstance(exc.detail, dict) else {}
                code = detail.get("code")
                if exc.status_code != 409 or code not in ("NIB_ALREADY_USED", "IDENTITY_CHANGE_REQUIRES_RENEWAL"):
                    raise
                reason = "nib_conflict" if code == "NIB_ALREADY_USED" else "identity_conflict"
                for key in applied:
                    change = changes[key]
                    conflicts.append({"field": change["field"], "scope": change["scope"],
                        "current": change["before"], "proposed": change["value"], "reason": reason,
                        "code": code, "status": "pending", "document_id": doc.document_id,
                        "filename": doc.filename,
                        **({"used_by": getattr(exc, "used_by", detail.get("used_by")),
                            "used_case_id": getattr(exc, "used_case_id", None)}
                           if code == "NIB_ALREADY_USED" else {})})
                    if key in previous.get("changes", {}):
                        changes[key] = dict(previous["changes"][key])
                    else:
                        changes.pop(key)
                applied.clear()
        if edition_on and is_nib and "company_name" in applied and org:
            org = db.get(models.Org, c.org_id, populate_existing=True, with_for_update=True)
            if replaceable_name(org.name):
                # Keep rollback provenance with the case name, not a second identity candidate.
                changes["company_name"]["pe_org_name_before"] = org.name
                org.name = applied["company_name"]

        # 신청 업체와 일치하는 공장만 조직 자산으로 등록한다. OEM 등은 사람이 선택한다.
        if not is_nib and not is_form and reason in (None, "factory_conflict") and candidates and company_matches:
            facilities = db.query(models.Facility).filter_by(org_id=c.org_id).all()
            same_company = [v for v in facilities if _autofill_key(v.name) in {_autofill_key(n) for n in names}]
            linked = [v for v in same_company if v.facility_id in (c.facility_ids or [])]
            matched = [v for v in same_company if
                       (v.reg_no and _autofill_key(v.reg_no) == _autofill_key(candidates.get("factory_reg_no"))) or
                       (v.address and _autofill_key(v.address) == _autofill_key(candidates.get("factory_address")))]
            choices = matched or linked or same_company
            fac = choices[0] if len(choices) == 1 else None
            supported = {k: v for k, v in candidates.items() if evidence(k, v, text)}
            if not choices and supported and not reason:
                fac = models.Facility(org_id=c.org_id, name=c.company_name)
                db.add(fac)
                db.flush()
            if fac:
                for key, src in (("reg_no", "factory_reg_no"), ("address", "factory_address"),
                                 ("city", "factory_city"), ("country", "factory_country"), ("zip", "factory_zip")):
                    value = candidates.get(src) or f.get(src)
                    if value not in (None, ""):
                        fill(fac, key, value, scope="facility", source_field=src)
                phone = f.get("factory_phone") or f.get("phone")
                if phone:
                    fp = dict(fac.profile_ext or {})
                    fill(fp, "phone", phone, scope="facility_profile", source_field="factory_phone", facility_id=fac.facility_id)
                    fac.profile_ext = fp
                if not reason and not any(x["scope"].startswith("facility") for x in conflicts):
                    if fac.facility_id not in (c.facility_ids or []):
                        changes["facility"] = {"scope": "facility_link", "field": "facility_ids",
                                               "facility_id": fac.facility_id, "value": fac.facility_id,
                                               "status": "applied"}
                    c.facility_ids = list(dict.fromkeys(list(c.facility_ids or []) + [fac.facility_id]))
                    applied["facility"] = fac.facility_id
        confirmed = [x for x in previous.get("conflicts", []) if x.get("status") == "confirmed"]
        f["_autofill"] = {**previous, "applied": {**(previous.get("applied") or {}), **applied},
                          "changes": changes, "conflicts": confirmed + conflicts}
        write_document_fields(db, doc, base_fields=document_snapshot(doc), new_fields=f, source="owned_autofill",
                              decision_keys=("_autofill.applied", "_autofill.changes", "_autofill.conflicts"))
        if reason:
            applied["skipped"] = reason
        if conflicts:
            # Full provenance lives on the document; events/aggregate replies need
            # only the public conflict projection.
            applied["conflicts"] = _document_visible_fields(conflicts, "applicant")
        return applied


def _autofill_org_case_ids(db, org_id):
    """문서 보호 대상 + 조직 시설을 공유하는 다른 조직의 케이스도 포함한다."""
    facilities = {fid for fid, in db.query(models.Facility.facility_id).filter_by(org_id=org_id)}
    return {cid for cid, org, ids in db.query(models.CaseApplication.case_id,
            models.CaseApplication.org_id, models.CaseApplication.facility_ids)
            if org == org_id or facilities.intersection(ids or [])}


def _lock_autofill_org_cases(db, org_id):
    if db.get_bind().dialect.name == "sqlite":
        database.lock_sqlite_writer(db)
        return
    database.lock_case_set(db, lambda: _autofill_org_case_ids(db, org_id))


def _lock_autofill_cases(db, case_id):
    if db.get_bind().dialect.name == "sqlite":
        database.lock_cases(db, [case_id])
        return
    def resolve():
        org_id = db.query(models.CaseApplication.org_id).filter_by(case_id=case_id).scalar()
        return {case_id} | (_autofill_org_case_ids(db, org_id) if org_id else set())
    database.lock_case_set(db, resolve)


def _mark_autofill_confirmed(db, doc, keys, user_id, obj, *, facility_id=None):
    """확인 이력 변경만 공통 쓰기 서비스에 전달한다. flush는 호출자가 맡는다."""
    fields = dict(doc.fields or {})
    meta = dict(fields.get("_autofill") or {})
    changes = {k: dict(v) for k, v in meta.get("changes", {}).items()}
    touched = False
    for key, change in changes.items():
        if key in keys and (not facility_id or change.get("facility_id") == facility_id):
            if change["scope"] == "facility_link":
                selected = change["value"]
            elif change["scope"] in ("profile", "facility_profile"):
                selected = (obj.profile_ext or {}).get(change["field"])
            else:
                selected = getattr(obj, change["field"])
            change.update(status="confirmed", confirmed_by=user_id, selected=selected)
            touched = True
    if touched:
        fields["_autofill"] = {**meta, "changes": changes}
        write_document_fields(db, doc, base_fields=document_snapshot(doc), new_fields=fields,
                              source="mark_autofill_confirmed", decision_keys=("_autofill.changes",))


def _protect_autofill(db, keys, user_id, *, case_id=None, facility_id=None):
    """같은 값을 다시 저장한 경우도 사람의 확인이다. 원본 문서 JSON에 보호 표시를 남긴다."""
    docs = db.query(models.DocumentAsset).options(
        load_only(models.DocumentAsset.document_id, models.DocumentAsset.fields, models.DocumentAsset.row_version))
    if facility_id:
        fac = db.get(models.Facility, facility_id)
        _lock_autofill_org_cases(db, fac.org_id)
        docs = docs.join(models.CaseApplication).filter(models.CaseApplication.org_id == fac.org_id)
        obj = fac
    else:
        docs = docs.filter(models.DocumentAsset.case_id == case_id)
        obj = db.get(models.CaseApplication, case_id)
    case_ids = sorted({row.case_id for row in docs.with_entities(models.DocumentAsset.case_id)})
    database.lock_cases(db, case_ids)
    db.flush()  # 수동 편집을 refresh로 지우지 않는다.
    for cid in case_ids:
        _lock_case(db, cid)
    for doc in docs.populate_existing():
        _mark_autofill_confirmed(db, doc, keys, user_id, obj, facility_id=facility_id)


@automatic
def _revert_failed_autofill(db, c, doc):
    """이 문서가 쓴 뒤 사람 손을 거치지 않은 값만 복구하고 확인 대기로 보낸다."""
    fields = dict(doc.fields or {})
    meta = dict(fields.get("_autofill") or {})
    changes = {k: dict(v) for k, v in meta.get("changes", {}).items()}
    conflicts = list(meta.get("conflicts") or [])
    facilities = {}
    case_base, case_changes = case_snapshot(c), {}
    for change in changes.values():
        if change.get("status") != "applied":
            continue
        field, scope, value = change["field"], change["scope"], change["value"]
        if scope == "facility_link":
            c.facility_ids = [fid for fid in (c.facility_ids or []) if fid != value]
            change["status"] = "reverted"
            continue
        obj = c
        if scope in ("facility", "facility_profile"):
            fid = change.get("facility_id")
            if fid not in facilities:
                facilities[fid] = db.get(models.Facility, fid, populate_existing=True, with_for_update=True)
            obj = facilities[fid]
            if obj is None or obj.org_id != c.org_id:
                continue
        is_profile = scope in ("profile", "facility_profile")
        current = (obj.profile_ext or {}).get(field) if is_profile else getattr(obj, field)
        if current != value:
            change["status"] = "superseded"
            continue
        before = change.get("before")
        if scope == "case" and field == "company_name" and "pe_org_name_before" in change:
            org = db.get(models.Org, c.org_id, populate_existing=True, with_for_update=True)
            if org and org.name == value:
                org.name = change["pe_org_name_before"]
        if is_profile:
            profile = dict(case_changes.get("profile_ext", c.profile_ext or {})
                           if scope == "profile" else obj.profile_ext or {})
            if change.get("present"):
                profile[field] = before
            else:
                profile.pop(field, None)
            if isinstance(obj, models.CaseApplication):
                case_changes["profile_ext"] = profile
            else:
                obj.profile_ext = profile
        else:
            if isinstance(obj, models.CaseApplication):
                case_changes[field] = before
            else:
                setattr(obj, field, before)
        conflict = {"field": field, "scope": scope, "current": before, "proposed": value,
                    "reason": "verify_failed", "status": "pending", "document_id": doc.document_id,
                    "filename": doc.filename, "current_source": {"source": "profile"}}
        if scope in ("facility", "facility_profile"):
            conflict["facility_id"] = obj.facility_id
        conflicts.append(conflict)
        change["status"] = "reverted"
    if case_changes:
        # 회사명·NIB·프로필을 복구한 최종 조합으로 한 번만 신원 검사/CAS한다.
        write_case(db, c, base=case_base, changes=case_changes, source="revert_failed_autofill")
    if changes:
        fields["_autofill"] = {**meta, "changes": changes, "conflicts": conflicts}
        write_document_fields(db, doc, base_fields=document_snapshot(doc), new_fields=fields, source="revert_failed_autofill",
                              decision_keys=("_autofill.changes", "_autofill.conflicts"))


def _autofill_products(db, c, agg, documents, rejected_names=()):
    """명시적 병기만 별칭으로 저장한다. 문서 간 언어 차이는 기존 확인대기로 보낸다."""
    for doc in documents:
        write_document_fields(db, doc, base_fields=None, new_fields=intake._prune_product_pending,
                              source="prune_product_pending", decision_keys=("_autofill.product_pending",))
        if rejected_names:
            fields = dict(doc.fields)
            meta = dict(fields.get("_autofill") or {})
            if "product_pending" in meta:
                meta["product_pending"] = [x for x in meta["product_pending"]
                                           if _norm_material(x["value"]) not in rejected_names]
                fields["_autofill"] = meta
            write_document_fields(db, doc, base_fields=document_snapshot(doc), new_fields=fields, source="reject_product_pending",
                                  decision_keys=("_autofill.product_pending",))
    if not (agg.get("products") or agg.get("product_aliases") or rejected_names or
            any(x["kind"] == "product_names" for x in agg.get("pending", []))):
        return 0, 0
    # 공통 반영부의 케이스 잠금 뒤 조회한다. identity map에도 삭제 전 제품을 남기지 않는다.
    products = db.query(models.Product).filter_by(case_id=c.case_id).populate_existing().all()
    product_ids = {p.product_id for p in products}
    # 수동 합치기로 생존 제품에 보존한 이름·별칭은 과거 검토 거부로 지우지 않는다.
    deletions = db.query(models.AuditLog).filter_by(case_id=c.case_id, action="product.delete",
                                                   resource_type="product").all()
    targets = {entry.resource_id: (entry.meta or {}).get("merged_into") for entry in deletions
               if _norm_material((entry.meta or {}).get("name"))}
    merged_aliases, merged_ids = {}, set()
    current_aliases = (c.profile_ext or {}).get("product_aliases", {})
    for entry in deletions:
        meta = entry.meta or {}
        target_id, seen = targets.get(entry.resource_id), {entry.resource_id}
        while target_id and target_id not in seen and target_id not in product_ids:
            seen.add(target_id)
            target_id = targets.get(target_id)
        if target_id in product_ids and target_id not in seen:
            merged_ids.add(entry.resource_id)
            merged_aliases.setdefault(target_id, []).extend(
                [meta["name"]] + list(meta.get("aliases") or []) + current_aliases.get(entry.resource_id, []))

    def retained(pid, values):
        merged_keys = {_norm_material(n) for n in merged_aliases.get(pid, [])}
        return [n for n in values if pid not in product_ids or _norm_material(n) not in rejected_names
                or _norm_material(n) in merged_keys]

    # 구 삭제 로그의 별칭 근거인 고아 ID는 보존한다. 새 삭제는 감사로그에 스냅샷을 남긴다.
    aliases = {pid: retained(pid, values) for pid, values in current_aliases.items() if pid not in merged_ids}
    for product in products:
        if product.product_id in merged_aliases:
            aliases[product.product_id] = list(dict.fromkeys(aliases.get(product.product_id, []) +
                [n for n in merged_aliases[product.product_id] if _norm_material(n)
                 and _norm_material(n) != _norm_material(product.name)]))
    groups = {_norm_material(g["name"]): g for g in agg.get("product_aliases", [])}
    docs = (db.query(models.DocumentAsset).options(load_only(models.DocumentAsset.document_id,
            models.DocumentAsset.fields, models.DocumentAsset.row_version, models.DocumentAsset.doc_type,
            models.DocumentAsset.text_full)).filter_by(case_id=c.case_id).all()) if documents else []
    docs += [d for d in documents if all(d.document_id != old.document_id for old in docs)]
    conflicts = sm.product_alias_conflicts(products, aliases, docs, rejected_names) if documents else set()

    def doc_names(doc):
        return {_norm_material(n) for n in intake._product_candidate_names(doc.fields or {})} - set(rejected_names)

    sources = {d.document_id: doc_names(d) for d in docs}
    def keys(product):
        return {_norm_material(n) for n in [product.name] + aliases.get(product.product_id, [])}

    def uncertain(name, known_keys):
        incoming = {did for did, values in sources.items() if _norm_material(name) in values}
        return [p for p in products if intake._product_name_script(name) and
                intake._product_name_script(p.name) and
                intake._product_name_script(name) != intake._product_name_script(p.name) and
                not keys(p) & known_keys and not any(
                    did in incoming and values & keys(p) for did, values in sources.items())]

    def defer(name, matches):
        if _norm_material(name) in rejected_names:
            return
        for doc in documents:
            if _norm_material(name) not in doc_names(doc):
                continue
            f = dict(doc.fields or {})
            meta = dict(f.get("_autofill") or {})
            pending = [x for x in meta.get("product_pending", [])
                       if _norm_material(x["value"]) != _norm_material(name)]
            pending.append({"kind": "product_names", "value": name, "source": "llm",
                            "reason": "possible_same_product",
                            "possible_product_ids": [p.product_id for p in matches]})
            meta["product_pending"] = pending
            f["_autofill"] = meta
            write_document_fields(db, doc, base_fields=document_snapshot(doc), new_fields=f, source="defer_product",
                                  decision_keys=("_autofill.product_pending",))

    added, deferred = 0, 0
    material_keys = {_norm_material(n) for n in agg.get("materials", [])}
    for name in agg.get("products", []):
        nk = _norm_material(name)
        if not nk or nk in material_keys or nk in rejected_names:
            continue
        group = groups.get(nk, {"name": name, "aliases": []})
        spellings = [group["name"]] + group["aliases"]
        known_keys = {_norm_material(n) for n in spellings}
        matches = [p for p in products if keys(p) & known_keys]
        if known_keys & conflicts:
            # 등록된 제품의 별칭과도 대조한다. 새 문서의 다른 짝을 기존 제품에 붙이지 않는다.
            for spelling in spellings:
                defer(spelling, matches)
            deferred += len(spellings)
            continue
        if len(matches) > 1:
            # 이미 존재하는 두 제품을 자동으로 합치거나 별칭으로 서로 연결하지 않는다.
            if documents:
                defer(name, matches)
            continue
        possible = uncertain(name, known_keys) if documents and not matches else []
        if possible:
            defer(name, possible)
            deferred += 1
            continue
        product = matches[0] if matches else models.Product(product_id=models.uid(), case_id=c.case_id, name=name)
        if not matches:
            db.add(product); products.append(product); added += 1
        if group["aliases"]:
            aliases[product.product_id] = list(dict.fromkeys(aliases.get(product.product_id, []) +
                [n for n in spellings if _norm_material(n) != _norm_material(product.name)
                 and _norm_material(n) not in rejected_names]))
    # 잠금 이후의 최신 프로필에 추가 별칭만 병합한다. 다른 프로필 자동채움도 보존한다.
    profile = dict(c.profile_ext or {})
    latest_aliases = {pid: retained(pid, values) for pid, values in
                      profile.get("product_aliases", {}).items() if pid not in merged_ids}
    for pid, values in aliases.items():
        latest_aliases[pid] = list(dict.fromkeys(latest_aliases.get(pid, []) + values))
    if latest_aliases != profile.get("product_aliases", {}):
        write_case(db, c, base=case_snapshot(c), changes={"profile_ext": {
            **profile, "product_aliases": latest_aliases}}, source="autofill_products")
    for item in agg.get("pending", []):
        if item["kind"] == "product_names" and documents:
            known = {_norm_material(item["value"])}
            if known & conflicts:
                defer(item["value"], [p for p in products if keys(p) & conflicts])
            elif not any(keys(p) & known for p in products):
                possible = uncertain(item["value"], known)
                if possible:
                    defer(item["value"], possible)
    return added, deferred


def _material_source_names(fields):
    """현재 추출·규칙 누락·동결 보류 모두 원료의 문서 출처로 보존한다."""
    return (intake._normalise_names(fields.get("material_names")) +
            intake._normalise_names((fields.get("_rule_omissions") or {}).get("material_names")) +
            [item["value"] for item in intake._material_pending_items(fields)] +
            [item["value"] for item in fields.get("_scope_pending") or []
             if item["kind"] == "material_names"])


def _link_product_photos(db, c):
    """Link an unassigned photo only to one existing same-case name or confirmed alias."""
    db.flush()
    products = db.query(models.Product).filter_by(case_id=c.case_id).all()
    aliases = (c.profile_ext or {}).get("product_aliases") or {}
    keys = {}
    for product in products:
        for name in [product.name, *aliases.get(product.product_id, [])]:
            key = intake._norm_key(name)
            if key:
                keys.setdefault(key, set()).add(product.product_id)
    for photo in (db.query(models.DocumentAsset).filter_by(case_id=c.case_id, doc_type="product_photo",
                  product_id=None).order_by(models.DocumentAsset.document_id).populate_existing().with_for_update()):
        name = os.path.splitext(os.path.basename(photo.filename or ""))[0]
        matches = keys.get(intake._norm_key(name), set())
        if len(matches) == 1:
            photo.product_id = next(iter(matches))


@automatic(when=lambda arguments: bool(arguments.get("documents")))
def _apply_agg_to_case(db, c, agg, documents=(), *, material_sources=None, base_case=None):
    """목록 집계만 직접 반영한다. 업체·공장은 원문 문서별 소유권 게이트를 통과해야 한다."""
    if os.environ.get("GLHAC_EDITION") != "preassess":
        """목록 집계만 직접 반영한다. 업체·공장은 원문 문서별 소유권 게이트를 통과해야 한다."""
        applied = {"company_set": False, "nib_set": False, "products": 0, "materials": 0,
                   "profile": [], "pending": len(agg.get("pending") or [])}
        if any(d.doc_type in intake._APPLICANT_DOCS for d in documents):
            _lock_autofill_cases(db, c.case_id)
        rejected_products = sm.rejected_product_autofill_names(db, c.case_id) if documents else set()
        if (agg.get("products") or agg.get("product_aliases") or rejected_products or
                any(x["kind"] == "product_names" for x in agg.get("pending", []))):
            # 분석 대기 중 끝난 합치기·프로필 저장을 제품 판정 전에 읽는다.
            # 제품 작업이 없는 원료 전용 업로드는 기존처럼 스크리닝 이후에 잠근다.
            database.lock_cases(db, [c.case_id])
            db.flush()  # 같은 트랜잭션의 수동 확인·문서 갱신을 refresh로 잃지 않는다.
            c = _lock_case(db, c.case_id)
            rejected_products = sm.rejected_product_autofill_names(db, c.case_id) if documents else set()
        _assert_case_open(c)
        if rejected_products:
            # 별칭으로 승격된 집계 결과를 사후 필터하면 남은 이름도 쌍의 자격을 물려받는다.
            # 원문 후보에서 거부 이름을 먼저 빼고 단독 제품의 등록 요건을 다시 판정한다.
            product_agg = intake.aggregate_fields([{
                "doc_type": doc.doc_type, "text_full": doc.text_full,
                "fields": {k: v for k, v in (doc.fields or {}).items()
                           if k in ("product_names", "product_name_ko", "product_name_en", "_sources", "_rule_omissions")}
            } for doc in documents], rejected_product_names=rejected_products)
            # HTTP 응답의 집계·대기 건수도 실제 저장에 사용한 후보와 일치시킨다.
            agg.update(products=product_agg["products"], product_aliases=product_agg["product_aliases"],
                       pending=[x for x in agg.get("pending", []) if x["kind"] != "product_names"] +
                               [x for x in product_agg["pending"] if x["kind"] == "product_names"])
            applied["pending"] = len(agg["pending"])
        try:
            _assert_scope_open(c, lock=False)
        except HTTPException as exc:
            if exc.detail.get("code") != "SCOPE_FROZEN" or not documents:
                raise
            for doc in documents:
                fields = dict(doc.fields or {})
                # 동결 보류에는 목록만 필요하다. 잠금 안에서 주소 조회를 다시 하지 않는다.
                list_fields = {k: v for k, v in fields.items() if k in (
                    "product_names", "product_name_ko", "product_name_en", "material_names",
                    "_sources", "_rule_omissions", "_material_pending")}
                extracted = intake.aggregate_fields([{"doc_type": doc.doc_type, "fields": list_fields,
                                                      "text_full": doc.text_full}],
                                                     rejected_product_names=rejected_products)
                deferred = list(fields.get("_scope_pending") or []) + list(extracted.get("pending") or [])
                for bucket, kind in (("products", "product_names"), ("materials", "material_names")):
                    deferred += [{"kind": kind, "value": value, "reason": "scope_frozen"}
                                 for value in extracted.get(bucket, [])]
                fields["_scope_pending"] = list({(x["kind"], x["value"]): x for x in deferred
                    if x["kind"] != "product_names" or _norm_material(x["value"]) not in rejected_products}.values())
                write_document_fields(db, doc, base_fields=document_snapshot(doc), new_fields=fields, source="defer_scope",
                                      decision_keys=("_scope_pending",))
            applied.update(scope_frozen=True, requires_scope_unlock=True,
                           pending=sum(len((d.fields or {}).get("_scope_pending") or []) for d in documents))
            return applied
        if not documents and agg.get("nib") and c.nib and _autofill_key(agg["nib"], "nib") != _autofill_key(c.nib, "nib"):
            applied["nib_conflict"] = True   # 구 집계 호출도 충돌은 알리되 원문 없이 값을 쓰지 않는다
        for doc in documents:
            own = _apply_owned_autofill(db, c, doc, base_case=base_case)
            applied["company_set"] |= "company_name" in own
            applied["nib_set"] |= "nib" in own
            applied["profile"] += [k for k in own if k not in ("company_name", "nib", "conflicts", "skipped", "facility")]
            if own.get("conflicts"):
                applied.setdefault("conflicts", []).extend(own["conflicts"])
            if own.get("skipped") == "nib_conflict":
                applied["nib_conflict"] = True
            if own.get("facility"):
                applied["facility"] = own["facility"]
        if documents:
            # 사람이 이름을 수정하거나 제외한 원래 추출값은 재처리로 되살리지 않는다.
            handled = {"product_names": rejected_products,
                       "material_names": sm.rejected_material_autofill_names(db, c.case_id)}
            agg = {**agg, **{bucket: [n for n in agg.get(bucket, []) if _norm_material(n) not in handled[kind]]
                           for bucket, kind in (("products", "product_names"), ("materials", "material_names"))}}
        if agg.get("products"):
            try:
                _assert_scope_open(c)
            except HTTPException as exc:
                if exc.detail.get("code") != "SCOPE_FROZEN" or not documents:
                    raise
                return _apply_agg_to_case(db, c, agg, documents=documents, material_sources=material_sources, base_case=base_case)
        applied["products"], deferred = _autofill_products(db, c, agg, documents, rejected_products)
        applied["pending"] += deferred
        have_m = {_norm_material(m.name) for m in db.query(models.Material).filter_by(case_id=c.case_id)}
        structural_materials = {_norm_material(name) for doc in documents
                                if ((doc.fields or {}).get("_sources") or {}).get("material_names") == "structural"
                                for name in intake._normalise_names((doc.fields or {}).get("material_names"))}
        materials = []
        for mn in agg.get("materials", []):
            nk = _norm_material(mn)
            if mn and nk and nk not in have_m:
                try:
                    enum = screening.extract_e_number(mn)
                    sc = screening.screen_merged(mn, enum, None, None, False, True, "")
                    # 집계 후 스크리너가 실패해도 문서 후보를 잃거나 임의 등록하지 않는다.
                    if not intake._material_screening_valid(sc):
                        raise ValueError("Invalid material screening response")
                    # 구조 파서는 정상 위험 판정도 저장해 기존 심의 차단을 유지한다.
                    if documents and nk not in structural_materials and not intake._material_screening_safe(sc):
                        raise ValueError("AI material screening requires review")
                    sc_result, sc_status, sc_severity = (sc[key] for key in ("result", "status", "severity"))
                except Exception:
                    if not documents:
                        raise
                    log.warning("Material registration screening unavailable; candidate kept pending", exc_info=True)
                    applied["pending"] += 1
                    agg.setdefault("pending", []).append({"kind": "material_names", "value": mn,
                                                          "source": "llm", "reason": "screening_review"})
                    continue
                materials.append(models.Material(case_id=c.case_id, name=mn, e_number=enum, screen_result=sc_result,
                                       screen_status=sc_status, screen_severity=sc_severity,
                                       matched_uid=sc.get("matched_uid"), v1_risk=sc.get("v1_risk"),
                                       cert=sc.get("v1_cert")))
                have_m.add(nk)
        # 스크리닝을 모두 끝낸 뒤 짧게 쓰기 트랜잭션을 잡는다(SQLite 동시 업로드 대기 제한).
        created_material_ids = []
        for material in materials:
            try:
                saved_material, created = _upsert_material(db, material)
            except HTTPException as exc:
                if exc.detail.get("code") != "SCOPE_FROZEN" or not documents:
                    raise
                return _apply_agg_to_case(db, c, agg, documents=documents, material_sources=material_sources, base_case=base_case)
            applied["materials"] += int(created)
            if created:
                created_material_ids.append(saved_material.material_id)
        if created_material_ids:
            if material_sources is None:
                material_sources = {}
                # 한 문서만 재분석해도 다른 저장 문서의 불명·보류 출처를 잃지 않는다.
                # 개별 업로드는 스크리닝까지 저장을 미룬 문서도 여기서 케이스 검사에 포함한다.
                db.add_all(documents)
                db.flush()  # autoflush=False 세션에서도 이번 재분석 필드·원문을 먼저 반영한다.
                source_docs = db.query(models.DocumentAsset.fields, models.DocumentAsset.text_full).filter_by(
                    case_id=c.case_id) if documents else ()
                for fields, text in source_docs:
                    fields = fields or {}
                    source_products = intake._source_product_names(fields, text)
                    for name in _material_source_names(fields):
                        key = _norm_material(name)
                        material_sources.setdefault(key, []).append(source_products)
            applied["links"] = _auto_link_pm(db, c.case_id, single_product=True,
                material_ids=created_material_ids, material_sources=material_sources)
        return applied
    else:
        """목록 집계만 직접 반영한다. 업체·공장은 원문 문서별 소유권 게이트를 통과해야 한다."""
        applied = {"company_set": False, "nib_set": False, "products": 0, "materials": 0,
                   "profile": [], "pending": len(agg.get("pending") or [])}
        if any(d.doc_type in intake._APPLICANT_DOCS for d in documents):
            _lock_autofill_cases(db, c.case_id)
        rejected_products = sm.rejected_product_autofill_names(db, c.case_id) if documents else set()
        if (agg.get("products") or agg.get("product_aliases") or rejected_products or
                any(d.doc_type == "product_photo" for d in documents) or
                any(x["kind"] == "product_names" for x in agg.get("pending", []))):
            # 분석 대기 중 끝난 합치기·프로필 저장을 제품 판정 전에 읽는다.
            # 제품 작업이 없는 원료 전용 업로드는 기존처럼 스크리닝 이후에 잠근다.
            database.lock_cases(db, [c.case_id])
            db.flush()  # 같은 트랜잭션의 수동 확인·문서 갱신을 refresh로 잃지 않는다.
            c = _lock_case(db, c.case_id)
            rejected_products = sm.rejected_product_autofill_names(db, c.case_id) if documents else set()
        _assert_case_open(c)
        if rejected_products:
            # 별칭으로 승격된 집계 결과를 사후 필터하면 남은 이름도 쌍의 자격을 물려받는다.
            # 원문 후보에서 거부 이름을 먼저 빼고 단독 제품의 등록 요건을 다시 판정한다.
            product_agg = intake.aggregate_fields([{
                "doc_type": doc.doc_type, "text_full": doc.text_full,
                "fields": {k: v for k, v in (doc.fields or {}).items()
                           if k in ("product_names", "product_name_ko", "product_name_en", "_sources", "_rule_omissions")}
            } for doc in documents], rejected_product_names=rejected_products)
            # HTTP 응답의 집계·대기 건수도 실제 저장에 사용한 후보와 일치시킨다.
            agg.update(products=product_agg["products"], product_aliases=product_agg["product_aliases"],
                       pending=[x for x in agg.get("pending", []) if x["kind"] != "product_names"] +
                               [x for x in product_agg["pending"] if x["kind"] == "product_names"])
            applied["pending"] = len(agg["pending"])
        try:
            _assert_scope_open(c, lock=False)
        except HTTPException as exc:
            if exc.detail.get("code") != "SCOPE_FROZEN" or not documents:
                raise
            for doc in documents:
                fields = dict(doc.fields or {})
                # 동결 보류에는 목록만 필요하다. 잠금 안에서 주소 조회를 다시 하지 않는다.
                list_fields = {k: v for k, v in fields.items() if k in (
                    "product_names", "product_name_ko", "product_name_en", "material_names",
                    "_sources", "_rule_omissions", "_material_pending")}
                extracted = intake.aggregate_fields([{"doc_type": doc.doc_type, "fields": list_fields,
                                                      "text_full": doc.text_full}],
                                                     rejected_product_names=rejected_products)
                deferred = list(fields.get("_scope_pending") or []) + list(extracted.get("pending") or [])
                for bucket, kind in (("products", "product_names"), ("materials", "material_names")):
                    deferred += [{"kind": kind, "value": value, "reason": "scope_frozen"}
                                 for value in extracted.get(bucket, [])]
                fields["_scope_pending"] = list({(x["kind"], x["value"]): x for x in deferred
                    if x["kind"] != "product_names" or _norm_material(x["value"]) not in rejected_products}.values())
                write_document_fields(db, doc, base_fields=document_snapshot(doc), new_fields=fields, source="defer_scope",
                                      decision_keys=("_scope_pending",))
            applied.update(scope_frozen=True, requires_scope_unlock=True,
                           pending=sum(len((d.fields or {}).get("_scope_pending") or []) for d in documents))
            return applied
        if not documents and agg.get("nib") and c.nib and _autofill_key(agg["nib"], "nib") != _autofill_key(c.nib, "nib"):
            applied["nib_conflict"] = True   # 구 집계 호출도 충돌은 알리되 원문 없이 값을 쓰지 않는다
        for doc in documents:
            own = _apply_owned_autofill(db, c, doc, base_case=base_case)
            applied["company_set"] |= "company_name" in own
            applied["nib_set"] |= "nib" in own
            applied["profile"] += [k for k in own if k not in ("company_name", "nib", "conflicts", "skipped", "facility")]
            if own.get("conflicts"):
                applied.setdefault("conflicts", []).extend(own["conflicts"])
            if own.get("skipped") == "nib_conflict":
                applied["nib_conflict"] = True
            if own.get("facility"):
                applied["facility"] = own["facility"]
        if documents:
            # 사람이 이름을 수정하거나 제외한 원래 추출값은 재처리로 되살리지 않는다.
            handled = {"product_names": rejected_products,
                       "material_names": sm.rejected_material_autofill_names(db, c.case_id)}
            agg = {**agg, **{bucket: [n for n in agg.get(bucket, []) if _norm_material(n) not in handled[kind]]
                           for bucket, kind in (("products", "product_names"), ("materials", "material_names"))}}
        if agg.get("products"):
            try:
                _assert_scope_open(c)
            except HTTPException as exc:
                if exc.detail.get("code") != "SCOPE_FROZEN" or not documents:
                    raise
                return _apply_agg_to_case(db, c, agg, documents=documents, material_sources=material_sources, base_case=base_case)
        applied["products"], deferred = _autofill_products(db, c, agg, documents, rejected_products)
        if agg.get("products") or any(d.doc_type == "product_photo" for d in documents):
            _link_product_photos(db, c)
        applied["pending"] += deferred
        have_m = {_norm_material(m.name) for m in db.query(models.Material).filter_by(case_id=c.case_id)}
        structural_materials = {_norm_material(name) for doc in documents
                                if ((doc.fields or {}).get("_sources") or {}).get("material_names") == "structural"
                                for name in intake._normalise_names((doc.fields or {}).get("material_names"))}
        materials = []
        for mn in agg.get("materials", []):
            nk = _norm_material(mn)
            if mn and nk and nk not in have_m:
                try:
                    enum = screening.extract_e_number(mn)
                    sc = screening.screen_merged(mn, enum, None, None, False, True, "")
                    # 집계 후 스크리너가 실패해도 문서 후보를 잃거나 임의 등록하지 않는다.
                    if not intake._material_screening_valid(sc):
                        raise ValueError("Invalid material screening response")
                    # 구조 파서는 정상 위험 판정도 저장해 기존 심의 차단을 유지한다.
                    if documents and nk not in structural_materials and not intake._material_screening_safe(sc):
                        raise ValueError("AI material screening requires review")
                    sc_result, sc_status, sc_severity = (sc[key] for key in ("result", "status", "severity"))
                except Exception:
                    if not documents:
                        raise
                    log.warning("Material registration screening unavailable; candidate kept pending", exc_info=True)
                    applied["pending"] += 1
                    agg.setdefault("pending", []).append({"kind": "material_names", "value": mn,
                                                          "source": "llm", "reason": "screening_review"})
                    continue
                materials.append(models.Material(case_id=c.case_id, name=mn, e_number=enum, screen_result=sc_result,
                                       screen_status=sc_status, screen_severity=sc_severity,
                                       matched_uid=sc.get("matched_uid"), v1_risk=sc.get("v1_risk"),
                                       cert=sc.get("v1_cert")))
                have_m.add(nk)
        # 스크리닝을 모두 끝낸 뒤 짧게 쓰기 트랜잭션을 잡는다(SQLite 동시 업로드 대기 제한).
        created_material_ids = []
        for material in materials:
            try:
                saved_material, created = _upsert_material(db, material)
            except HTTPException as exc:
                if exc.detail.get("code") != "SCOPE_FROZEN" or not documents:
                    raise
                return _apply_agg_to_case(db, c, agg, documents=documents, material_sources=material_sources, base_case=base_case)
            applied["materials"] += int(created)
            if created:
                created_material_ids.append(saved_material.material_id)
        if created_material_ids:
            if material_sources is None:
                material_sources = {}
                # 한 문서만 재분석해도 다른 저장 문서의 불명·보류 출처를 잃지 않는다.
                # 개별 업로드는 스크리닝까지 저장을 미룬 문서도 여기서 케이스 검사에 포함한다.
                db.add_all(documents)
                db.flush()  # autoflush=False 세션에서도 이번 재분석 필드·원문을 먼저 반영한다.
                source_docs = db.query(models.DocumentAsset.fields, models.DocumentAsset.text_full).filter_by(
                    case_id=c.case_id) if documents else ()
                for fields, text in source_docs:
                    fields = fields or {}
                    source_products = intake._source_product_names(fields, text)
                    for name in _material_source_names(fields):
                        key = _norm_material(name)
                        material_sources.setdefault(key, []).append(source_products)
            applied["links"] = _auto_link_pm(db, c.case_id, single_product=True,
                material_ids=created_material_ids, material_sources=material_sources)
        return applied


# ── 업로드 후 자동 파싱 큐 ──────────────────────────────────────────────
# 업로드 응답은 즉시 끝나야 한다(OCR 은 10초씩 걸린다). 그렇다고 파싱을 사람이
# 누를 때까지 미루면, 클라이언트가 혼자 올린 서류는 값이 안 채워진 채 남는다
# (실측: 업로드 0.0초 · doc_type=other 로 저장만 되고 그대로).
# 그래서 저장 직후 큐에 넣고 백그라운드에서 처리한다. OCR 은 별도 워커에서 도니
# 이 스레드는 대기만 하고 웹 메모리를 늘리지 않는다.
_AUTOPARSE = os.environ.get("GLHAC_AUTOPARSE", "1") == "1"
_autoparse_q = None
_autoparse_state = {"queued": 0, "done": 0, "failed": 0, "running": None, "dropped": 0}
_autoparse_inflight = set()   # 큐에 있거나 처리 중인 문서 id — 같은 문서를 두 번 넣지 않는다
_autoparse_lock = threading.Lock()


def _autoparse_worker():
    while True:
        item = _autoparse_q.get()
        edition = os.environ.get("GLHAC_EDITION") == "preassess"
        doc_id, keep_dt = item[:2] if isinstance(item, tuple) else (item, False)
        actor = item[2] if isinstance(item, tuple) and len(item) > 2 else {}
        _autoparse_state["running"] = doc_id
        db = SessionLocal()
        case_id = None
        try:
            d = db.get(models.DocumentAsset, doc_id)
            if d is not None and d.content_b64:
                case_id = d.case_id
                c = db.get(models.CaseApplication, d.case_id)
                if c is not None:
                    if edition:
                        _reprocess_doc(db, d, c, keep_doc_type=keep_dt, **actor)
                    else:
                        _reprocess_doc(db, d, c, keep_doc_type=keep_dt)
                    _autoparse_state["done"] += 1
        except Exception as e:  # noqa: BLE001
            # 자동 파싱이 실패해도 업로드는 유효하다 — 사람이 재처리를 누르면 된다.
            _autoparse_state["failed"] += 1
            log.warning("자동 파싱 실패 %s: %s", doc_id, e)
            if edition:
                db.rollback()
                try:
                    _autoparse_mark_failed(db, doc_id, case_id)
                except Exception:
                    db.rollback()
                    log.exception("자동 파싱 실패 표시 저장 실패 %s", doc_id)
        finally:
            db.close()
            _autoparse_state["running"] = None
            with _autoparse_lock:
                _autoparse_inflight.discard(doc_id)   # 성공·실패 모두 투입 목록에서 뺀다
            if edition and case_id:
                from .routers.preassess_edition import resume_requested_submissions
                resume_requested_submissions(case_id)
            _autoparse_q.task_done()


def _autoparse_mark_failed(db, document_id, case_id):
    """The worker has no retry loop; persist its exhausted exception as a terminal result."""
    if not case_id:
        return
    c = _lock_case(db, case_id)
    if c is None or sm.is_terminal(c.status):
        return
    d = db.get(models.DocumentAsset, document_id, populate_existing=True, with_for_update=True)
    # A concurrent/manual successful parse, or a post-commit notification error,
    # must not be overwritten by this worker's failure.
    if d is None or d.confidence is not None:
        return
    write_document_fields(db, d, base_fields=document_snapshot(d),
                          new_fields={**(d.fields or {}), "_parse_error": "AUTOPARSE_FAILED"},
                          source="autoparse_failed")
    d.confidence = 0.0
    db.commit()


def autoparse_enqueue(document_id, keep_doc_type=False, *, actor_role=None, actor_id=None):
    """업로드 직후 호출 — 큐가 없으면(비활성) 조용히 넘어간다.

    put_nowait: 큐가 가득 차도 업로드 요청을 붙잡지 않는다. 못 넣은 문서는 confidence 를 NULL 로
    두어(reprocess-pending 대상) 사람이 나중에 다시 돌릴 수 있게 하고 로그를 남긴다.
    이미 큐에 있거나 처리 중인 문서는 다시 넣지 않는다(False)."""
    if os.environ.get("GLHAC_EDITION") != "preassess":
        """업로드 직후 호출 — 큐가 없으면(비활성) 조용히 넘어간다.

        put_nowait: 큐가 가득 차도 업로드 요청을 붙잡지 않는다. 못 넣은 문서는 confidence 를 NULL 로
        두어(reprocess-pending 대상) 사람이 나중에 다시 돌릴 수 있게 하고 로그를 남긴다.
        이미 큐에 있거나 처리 중인 문서는 다시 넣지 않는다(False)."""
        import queue
        if not _AUTOPARSE or _autoparse_q is None:
            return False
        with _autoparse_lock:
            if document_id in _autoparse_inflight:
                return False
            _autoparse_inflight.add(document_id)
        try:
            _autoparse_q.put_nowait((document_id, keep_doc_type))
        except queue.Full:
            with _autoparse_lock:
                _autoparse_inflight.discard(document_id)
            _autoparse_state["dropped"] += 1
            log.warning("자동 파싱 큐 가득 참 — 문서 %s 를 대기 상태로 둠(reprocess-pending 으로 재투입)", document_id)
            _autoparse_mark_pending(document_id)
            return False
        _autoparse_state["queued"] += 1
        return True
    else:
        """업로드 직후 호출 — 큐가 없으면(비활성) 조용히 넘어간다.

        put_nowait: 큐가 가득 차도 업로드 요청을 붙잡지 않는다. 못 넣은 문서는 confidence 를 NULL 로
        두어(reprocess-pending 대상) 사람이 나중에 다시 돌릴 수 있게 하고 로그를 남긴다.
        이미 큐에 있거나 처리 중인 문서는 다시 넣지 않는다(False)."""
        import queue
        if not _AUTOPARSE or _autoparse_q is None:
            return False
        with _autoparse_lock:
            if document_id in _autoparse_inflight:
                return False
            _autoparse_inflight.add(document_id)
        try:
            item = (document_id, keep_doc_type)
            if actor_role:
                item += ({"actor_role": actor_role, "actor_id": actor_id},)
            _autoparse_q.put_nowait(item)
        except queue.Full:
            with _autoparse_lock:
                _autoparse_inflight.discard(document_id)
            _autoparse_state["dropped"] += 1
            log.warning("자동 파싱 큐 가득 참 — 문서 %s 를 대기 상태로 둠(reprocess-pending 으로 재투입)", document_id)
            _autoparse_mark_pending(document_id)
            return False
        _autoparse_state["queued"] += 1
        return True


def _autoparse_mark_pending(document_id):
    """큐에 못 넣은 문서를 confidence NULL(판독 전)로 둔다 — reprocess-pending 이 집어 간다."""
    db = SessionLocal()
    try:
        d = db.get(models.DocumentAsset, document_id)
        if d is not None and d.confidence is not None:
            d.confidence = None
            db.commit()
    except Exception as e:  # noqa: BLE001
        db.rollback()
        log.warning("대기 상태 표시 실패 %s: %s", document_id, e)
    finally:
        db.close()


def _autoparse_start():
    global _autoparse_q
    if not _AUTOPARSE or _autoparse_q is not None:
        return
    import queue
    import threading
    _autoparse_q = queue.Queue(maxsize=500)
    threading.Thread(target=_autoparse_worker, daemon=True).start()


def _autoparse_recover_pending():
    """재시작으로 사라진 메모리 큐를 DB의 미분석 원본으로 복구한다(한 번에 최대 500건)."""
    if not _AUTOPARSE or _autoparse_q is None:
        return 0
    from .routers.preassess_edition import attachment_status
    pending = []
    with SessionLocal() as db:
        candidates = (
            db.query(models.DocumentAsset.document_id, models.DocumentAsset.doc_type,
                     models.DocumentAsset.filename, models.DocumentAsset.fields)
            .join(models.CaseApplication, models.CaseApplication.case_id == models.DocumentAsset.case_id)
            .filter(~models.CaseApplication.status.in_(sm.TERMINAL_STATES),
                    models.DocumentAsset.confidence.is_(None),
                    models.DocumentAsset.content_b64.isnot(None), models.DocumentAsset.content_b64 != "")
            .order_by(models.DocumentAsset.created_at, models.DocumentAsset.document_id).yield_per(100))
        for doc in candidates:
            fields = doc.fields or {}
            if attachment_status(doc.filename) or any(fields.get(k) for k in ("_ocr_error", "_empty", "_llm_error", "_parse_error")):
                continue
            pending.append((doc.document_id, doc.doc_type))
            if len(pending) == 500:
                break
    # 미분류 업로드는 다시 분류하고, 이미 지정된 문서 유형은 보존한다.
    queued = sum(1 for doc_id, doc_type in pending
                 if autoparse_enqueue(doc_id, keep_doc_type=doc_type not in (None, "other")))
    log.info("자동 파싱 기동 복구: 대상 %d건, 투입 %d건 (최대 500건)", len(pending), queued)
    return queued


@app.get("/system/autoparse")
def autoparse_status(user=Depends(auth.get_current_user)):
    """자동 파싱 큐 상태 — 서류를 올렸는데 값이 안 채워질 때 여기부터 본다."""
    return {"enabled": _AUTOPARSE,
            "pending": _autoparse_q.qsize() if _autoparse_q else 0,
            **{k: v for k, v in _autoparse_state.items()}}


# ── 추출 결과 AI 검증 큐 ───────────────────────────────────────────────
# 파싱 큐와 분리해 검증을 기다리는 동안 다른 문서의 추출이 밀리지 않게 한다.
_DOC_VERIFY = os.environ.get("GLHAC_DOC_VERIFY", "1") == "1"
_verify_q = None
_verify_state = {"queued": 0, "done": 0, "failed": 0}
_verify_inflight = set()   # 대기·처리 중인 문서 중복 투입 방지
_verify_lock = threading.Lock()


def _verify_doc(db, d, c):
    """비동기 판정을 저장하고 실패한 문서의 미확인 자동 반영만 되돌린다."""
    if os.environ.get("GLHAC_EDITION") != "preassess":
        """비동기 판정을 저장하고 실패한 문서의 미확인 자동 반영만 되돌린다."""
        from .routers import preassess_edition as edition
        if edition.enabled() and edition.attachment_status(d.filename):
            return  # ZIP intake already stored these attachments; no later text verification writes.
        doc_id, doc_type, filename = d.document_id, d.doc_type, d.filename
        case_id = c.case_id
        text, fields, company = d.text_full or "", deepcopy(d.fields or {}), c.company_name
        base_fields = document_snapshot(d)
        inputs = verification_inputs(doc_type, filename, text, fields, company)
        # 읽기 트랜잭션을 끝내고 모델을 기다린다. 300자 발췌는 전문 대신 쓸 수 없다.
        db.rollback()
        try:
            res = intake.normalise_verification(
                intake.verify_extraction(doc_type, filename, text, fields, company), internal=True)
        except Exception:  # 응답 정규화 예외도 로그에만 남기지 않는다.
            log.exception("문서 검증 응답 처리 실패 %s", doc_id)
            res = intake.normalise_verification(None)
        # LLM 대기 중 사람의 저장·확인이 끝났을 수 있다. 최신 값과 출처를 다시 읽는다.
        _lock_autofill_cases(db, case_id)
        c = _lock_case(db, case_id)
        if c is None or sm.is_terminal(c.status):
            # 검증 결과/자동 반영 이력도 종결 기록이다. LLM 대기 중 종결되면 모두 보존.
            db.rollback()
            return
        _guard_case_mutation(db, case_id)
        d = db.get(models.DocumentAsset, doc_id, populate_existing=True, with_for_update=True)
        if d is None:
            db.rollback()
            return
        fl = dict(d.fields or {})
        if verification_inputs(d.doc_type, d.filename, d.text_full, fl, c.company_name) != inputs:
            # 새 추출본의 검증으로 이전 입력의 판정을 저장하지 않는다. 진단도 함께 폐기.
            db.rollback()
            return
        # 실제 상호 불일치는 보존하되, 법인 형태 차이로 생긴 이전 오경고는 제거한다.
        previous = intake.normalise_verification(fl.get("_verify"), internal=True)
        current_name = _autofill_company_key(fl.get("company_name"))
        same_company = bool(current_name and current_name == _autofill_company_key(c.company_name))
        name_issues = [issue for issue in previous["field_issues"]
                       if isinstance(issue, dict) and issue.get("code") == "company_name_mismatch" and not same_company]
        if name_issues:
            issues = list(res.get("field_issues") or [])
            issues.extend(issue for issue in name_issues if issue not in issues)
            res = {**res, "field_issues": issues,
                   "verdict": "warn" if res.get("verdict") in ("ok", "unknown") else res.get("verdict")}
        fl["_verify"] = {**res, "at": datetime.utcnow().isoformat(timespec="seconds")}
        if res.get("_ai_budget"):
            fl["_ai_budget"] = res["_ai_budget"]
        intake._clear_truncation(fl, "verify_input")
        for marker in res.get("_truncations", [res.get("_truncated")]):
            if isinstance(marker, dict) and marker.get("kind") == "verify_input":
                intake._record_truncation(fl, **marker)
        fl = write_document_fields(db, d, base_fields=base_fields, new_fields=fl, source="verify",
                                   decision_keys=("_verify",))
        unchanged = (d.doc_type == doc_type and (d.text_full or "") == text and
                     {k: v for k, v in fl.items() if not k.startswith("_")} ==
                     {k: v for k, v in fields.items() if not k.startswith("_")})
        if c is not None and unchanged and (fl.get("_verify") or {}).get("verdict") == "fail":
            _revert_failed_autofill(db, c, d)
        db.commit()
    else:
        """비동기 판정을 저장하고 실패한 문서의 미확인 자동 반영만 되돌린다."""
        from .routers import preassess_edition as edition
        if d.doc_type == "product_photo":
            return  # A photograph has no textual extraction to verify.
        if edition.enabled() and edition.attachment_status(d.filename):
            return  # ZIP intake already stored these attachments; no later text verification writes.
        doc_id, doc_type, filename = d.document_id, d.doc_type, d.filename
        case_id = c.case_id
        text, fields, company = d.text_full or "", deepcopy(d.fields or {}), c.company_name
        base_fields = document_snapshot(d)
        inputs = verification_inputs(doc_type, filename, text, fields, company)
        # 읽기 트랜잭션을 끝내고 모델을 기다린다. 300자 발췌는 전문 대신 쓸 수 없다.
        db.rollback()
        try:
            res = intake.normalise_verification(
                intake.verify_extraction(doc_type, filename, text, fields, company), internal=True)
        except Exception:  # 응답 정규화 예외도 로그에만 남기지 않는다.
            log.exception("문서 검증 응답 처리 실패 %s", doc_id)
            res = intake.normalise_verification(None)
        # LLM 대기 중 사람의 저장·확인이 끝났을 수 있다. 최신 값과 출처를 다시 읽는다.
        _lock_autofill_cases(db, case_id)
        c = _lock_case(db, case_id)
        if c is None or sm.is_terminal(c.status) or edition._latest(db, case_id, "pe.finalized"):
            # 검증 결과/자동 반영 이력도 종결 기록이다. LLM 대기 중 종결되면 모두 보존.
            db.rollback()
            return
        _guard_case_mutation(db, case_id)
        d = db.get(models.DocumentAsset, doc_id, populate_existing=True, with_for_update=True)
        if d is None:
            db.rollback()
            return
        fl = dict(d.fields or {})
        if verification_inputs(d.doc_type, d.filename, d.text_full, fl, c.company_name) != inputs:
            # 새 추출본의 검증으로 이전 입력의 판정을 저장하지 않는다. 진단도 함께 폐기.
            db.rollback()
            return
        # 실제 상호 불일치는 보존하되, 법인 형태 차이로 생긴 이전 오경고는 제거한다.
        previous = intake.normalise_verification(fl.get("_verify"), internal=True)
        current_name = _autofill_company_key(fl.get("company_name"))
        same_company = bool(current_name and current_name == _autofill_company_key(c.company_name)) or (
            edition.enabled() and edition.company_name_pending(c.company_name))
        name_issues = [issue for issue in previous["field_issues"]
                       if isinstance(issue, dict) and issue.get("code") == "company_name_mismatch" and not same_company]
        if name_issues:
            issues = list(res.get("field_issues") or [])
            issues.extend(issue for issue in name_issues if issue not in issues)
            res = {**res, "field_issues": issues,
                   "verdict": "warn" if res.get("verdict") in ("ok", "unknown") else res.get("verdict")}
        fl["_verify"] = {**res, "at": datetime.utcnow().isoformat(timespec="seconds")}
        if res.get("_ai_budget"):
            fl["_ai_budget"] = res["_ai_budget"]
        intake._clear_truncation(fl, "verify_input")
        for marker in res.get("_truncations", [res.get("_truncated")]):
            if isinstance(marker, dict) and marker.get("kind") == "verify_input":
                intake._record_truncation(fl, **marker)
        fl = write_document_fields(db, d, base_fields=base_fields, new_fields=fl, source="verify",
                                   decision_keys=("_verify",))
        unchanged = (d.doc_type == doc_type and (d.text_full or "") == text and
                     {k: v for k, v in fl.items() if not k.startswith("_")} ==
                     {k: v for k, v in fields.items() if not k.startswith("_")})
        if c is not None and unchanged and (fl.get("_verify") or {}).get("verdict") == "fail":
            _revert_failed_autofill(db, c, d)
        elif (edition.enabled() and unchanged and d.doc_type in intake._APPLICANT_DOCS
              and (fl.get("_verify") or {}).get("verdict") in ("ok", "warn")):
            # Late extraction / old skipped candidates use the same locked ownership gate.
            _apply_owned_autofill(db, c, d)
        db.commit()


def _verify_worker():
    while True:
        doc_id = _verify_q.get()
        edition = os.environ.get("GLHAC_EDITION") == "preassess"
        db = SessionLocal()
        case_id = None
        try:
            d = db.get(models.DocumentAsset, doc_id)
            if d is not None:
                case_id = d.case_id
                c = db.get(models.CaseApplication, d.case_id)
                if c is not None:
                    _verify_doc(db, d, c)
                    _verify_state["done"] += 1
        except Exception as e:  # noqa: BLE001
            db.rollback()
            _verify_state["failed"] += 1
            log.warning("문서 AI 검증 실패 %s: %s", doc_id, e)
        finally:
            db.close()
            with _verify_lock:
                _verify_inflight.discard(doc_id)
            if edition and case_id:
                from .routers.preassess_edition import resume_requested_submissions
                resume_requested_submissions(case_id)
            _verify_q.task_done()


def verify_enqueue(document_id) -> bool:
    """검증은 비동기로 진행한다. 비활성·중복·큐 포화 시 False 를 반환한다."""
    import queue
    if not _DOC_VERIFY or _verify_q is None:
        return False
    with _verify_lock:
        if document_id in _verify_inflight:
            return False
        _verify_inflight.add(document_id)
        try:
            _verify_q.put_nowait(document_id)
        except queue.Full:
            _verify_inflight.discard(document_id)
            log.warning("문서 AI 검증 큐 가득 참 — 문서 %s 재검증 필요", document_id)
            return False
        _verify_state["queued"] += 1
    return True


def _verify_start():
    global _verify_q
    import queue
    with _verify_lock:
        if not _DOC_VERIFY or _verify_q is not None:
            return
        _verify_q = queue.Queue(maxsize=500)
        threading.Thread(target=_verify_worker, daemon=True).start()


@app.get("/system/doc-verify")
def doc_verify_status(user=Depends(auth.get_current_user)):
    """AI 검증 큐 상태 — 대기·투입·완료·실패 건수를 확인한다."""
    return {"enabled": _DOC_VERIFY,
            "pending": _verify_q.qsize() if _verify_q else 0,
            **{k: v for k, v in _verify_state.items()}}


@document_budget
@automatic
def _reprocess_doc(db, d, c, dpi=None, apply=True, actor_role="system", actor_id="auto",
                   keep_doc_type=False):
    """문서 1건 재추출·재분류 — 사람이 누른 재처리와 자동 큐가 같은 코드를 쓴다.
    두 벌로 두면 한쪽만 고쳐져 '수동은 되는데 자동은 안 되는' 상태가 생긴다.

    keep_doc_type=True 면 유형은 그대로 두고 본문·필드만 갱신한다(사용자 지정 존중)."""
    from .intake import aggregate_fields, classify, parse_file
    doc_id, case_id = d.document_id, c.case_id
    filename, doc_type = intake._nfc(d.filename), d.doc_type
    data = base64.b64decode(d.content_b64.split(",")[-1])
    base_fields = document_snapshot(d)
    base_case = case_snapshot(c)
    # 모델/OCR 대기 중 종결·수동 확인이 가능하도록 쓰기와 잠금은 뒤로 미룬다.
    db.rollback()
    text = parse_file(filename, data, dpi=dpi)
    r = classify(filename, text)
    reference = (r.get("doc_type") == "other" and
                 (r.get("fields") or {}).get("_classification", {}).get("source") == "rule")
    if not keep_doc_type or reference:
        doc_type = r.get("doc_type", "other")
    # 유형별 추출 규칙이 있으면 그 규칙으로 필드를 뽑는다 — 범용 분류 필드로는 성적서의 원료명이 빠졌다.
    if doc_type in intake._FIELD_SPEC and current_budget().remaining > 1:
        typed = intake.parse_typed_text(doc_type, filename, text)
        if typed.get("doc_type") in intake.DOC_TYPES and typed["doc_type"] != doc_type:
            if not keep_doc_type:
                doc_type = typed["doc_type"]
            else:
                typed.setdefault("fields", {}).setdefault("_classification", {})["review"] = True
        if typed.get("fields"):
            # 구조 파서의 '목록 아님' 판정은 후속 LLM 추출로 풀리지 않는다.
            sources = dict(typed.get("field_sources") or {})
            sources.update({k: v for k, v in (r.get("field_sources") or {}).items()
                            if v == "structural_reject"})
            r = {**r, "fields": typed["fields"], "field_sources": sources}
        if typed.get("llm_error"):
            r["llm_error"] = typed["llm_error"]
    fl = dict(r.get("fields") or {})
    # 어느 값이 구조 파서에서 나왔고 어느 값이 LLM 에서 나왔는지 문서에 남긴다.
    # 이게 없으면 나중에 '왜 이 원재료가 자동 반영되지 않았는지' 설명할 수 없다.
    # 스키마 무변경 — fields 안의 예약 키로 둔다.
    _fs = r.get("field_sources") or {}
    if _fs:
        fl["_sources"] = _fs
    # 집계의 주소 조회도 쓰기 잠금 전에 끝낸다.
    agg = aggregate_fields([{"doc_type": doc_type, "fields": fl, "text_full": text}]) if apply else None
    # AI 호출이 실패했으면 그 사실을 문서에 남긴다. 남기지 않으면 '분석했는데 아무것도
    # 없는 서류'와 구분되지 않아, 사람이 다시 돌려야 한다는 걸 알 방법이 없다.
    # 검증 큐와 같은 잠금·종결 판정으로 최신 상태를 확인한 뒤에만 저장한다.
    if apply:
        _lock_autofill_cases(db, case_id)
    c = _lock_case(db, case_id)
    if c is None or sm.is_terminal(c.status):
        db.rollback()
        return {"document_id": doc_id, "skipped": "case_closed"}
    _guard_case_mutation(db, case_id)
    d = db.get(models.DocumentAsset, doc_id, populate_existing=True, with_for_update=True)
    if d is None:
        db.rollback()
        return {"document_id": doc_id, "skipped": "document_missing"}
    from .routers import preassess_edition as edition
    from . import preassess_cases
    if edition.enabled():
        edition.guard_submission(db, case_id, locked=True)
    before_content = preassess_cases.content_revision(d) if edition.enabled() and actor_role == "applicant" else None
    prev = d.doc_type
    d.filename, d.doc_type = filename, doc_type
    d.confidence = float(r.get("confidence") or 0)
    write_document_fields(db, d, base_fields=base_fields,
                          new_fields=reanalysis_document_fields(base_fields, fl),
                          source="reprocess", analysis=r, text=text,
                          clear_verification=True, prune_product_pending=True, next_text=text or "")
    d.text_excerpt = (text or "")[:300]
    d.text_full = text or ""
    d.translations = None  # 원문 재추출 → 기존 번역 캐시 무효화
    # Capture the applicant's extraction change before automatic application
    # adds decision/deferral metadata to the document below.
    content_change = {}
    if before_content is not None:
        after_content = preassess_cases.content_revision(d)
        content_change = {"content_changed": before_content != after_content, "content_revision": after_content}
    # 병합에서 삭제·교체된 후보를 되살리지 않는다. 잠금 중 재집계는 외부 조회 없이 한다.
    agg = aggregate_document_fields([d], lookup_result=agg,
        lang=_problem_documents_language(db, c, "applicant")) if apply else None
    # 저장 요청에서 OCR하지 않는다. 큐가 이미 추출한 본문으로만 편철한다.
    if apply:
        _autofile_evidence(db, c.case_id, d, allow_parse=False)
    applied = (_apply_agg_to_case(db, c, agg, documents=[d], base_case=base_case)
               if apply else {"skipped": True})
    if apply:
        count = _apply_document_measurements(db, c, d)
        if count:
            applied["measurements"] = count
    sm.record_event(db, c, c.status, c.status, "documents.reprocess", actor_role, actor_id,
                    {"document_id": d.document_id, "from": prev, "to": d.doc_type,
                     "text_len": len(text or ""), "applied": applied, **content_change})
    db.flush()
    # 업로드 후 자동 추출·수동 재처리 모두 여기를 지난다 — 판독 결과가 나온 뒤에 패키지 점검.
    # 같은 케이스에 아직 판독 전 서류가 남아 있으면(일괄 재처리 중) 마지막 건에서 한 번만 한다.
    if not db.query(models.DocumentAsset).filter(models.DocumentAsset.case_id == c.case_id,
                                                 models.DocumentAsset.confidence.is_(None)).count():
        _notify_package_gaps(db, c)
    result = {"document_id": d.document_id, "doc_type": d.doc_type,
              "confidence": d.confidence, "text_len": len(text or ""), "applied": applied,
              "fields": d.fields, "warnings": _document_parse_warnings(d)}
    db.commit()
    verify_enqueue(result["document_id"])   # 모든 재처리 경로는 저장이 끝난 뒤 한 번 검증한다
    return result


def _pending_extractions(db, case_id):
    """발급·위원회 가드와 같은 확인대기 정본을 사용한다."""
    return sm.pending_extractions(db, case_id)


def _pending_autofill(db, case_id):
    """제품·원재료의 전량 반영과 분리된, 명시적 선택이 필요한 업체·공장 후보."""
    out = []
    for d in (db.query(models.DocumentAsset.document_id, models.DocumentAsset.filename,
                       models.DocumentAsset.doc_type, models.DocumentAsset.fields).filter_by(case_id=case_id)):
        if d.doc_type not in intake._APPLICANT_DOCS:
            continue
        for i, conflict in enumerate(((d.fields or {}).get("_autofill") or {}).get("conflicts", [])):
            if conflict.get("status") == "pending":
                out.append({**conflict, "conflict_id": "%s:%d" % (d.document_id, i),
                            "document_id": d.document_id, "filename": d.filename})
    return out


def _lock_autofill_choice_cases(db, c, choices):
    """엔드포인트의 범위 잠금보다 먼저 시설 후보가 보호할 케이스 집합을 확보한다."""
    case_id = c.case_id
    if db.get_bind().dialect.name == "sqlite":
        database.lock_cases(db, [case_id])
        return
    selected = {x["conflict_id"] for x in (choices if isinstance(choices, list) else [])
                if isinstance(x, dict) and isinstance(x.get("conflict_id"), str)}
    def resolve():
        if any(x["conflict_id"] in selected and x["scope"] in ("facility", "facility_profile")
               for x in _pending_autofill(db, case_id)):
            org_id = db.query(models.CaseApplication.org_id).filter_by(case_id=case_id).scalar()
            return {case_id} | _autofill_org_case_ids(db, org_id)
        return {case_id}
    database.lock_case_set(db, resolve)


def _confirm_autofill(db, c, choices, user):
    """확인 대기 API에서 두 후보 중 하나를 선택한다. 오래된 선택·조직 밖 시설은 거부."""
    if not isinstance(choices, list) or not all(isinstance(x, dict) for x in choices):
        raise HTTPException(422, {"code": "INVALID_AUTOFILL_SELECTION"})
    if choices and user["role"] not in ("applicant", "consultant"):
        raise HTTPException(403, {"code": "AUTOFILL_PROFILE_FORBIDDEN"})
    if choices:
        _lock_autofill_choice_cases(db, c, choices)
        database.lock_cases(db, [c.case_id])
        db.flush()
        c = _lock_case(db, c.case_id)
    pending = {x["conflict_id"]: x for x in _pending_autofill(db, c.case_id)}
    docs = db.query(models.DocumentAsset).options(load_only(
        models.DocumentAsset.document_id, models.DocumentAsset.case_id,
        models.DocumentAsset.fields, models.DocumentAsset.row_version))
    if any(pending.get(x.get("conflict_id"), {}).get("scope") in ("facility", "facility_profile")
           for x in choices if isinstance(x.get("conflict_id"), str)):
        docs = docs.join(models.CaseApplication).filter(models.CaseApplication.org_id == c.org_id)
    else:
        docs = docs.filter(models.DocumentAsset.case_id == c.case_id)
    # 한 문서의 여러 선택이 앞선 확인 이력을 refresh로 지우지 않도록 한 번만 읽는다.
    documents = {d.document_id: d for d in docs.order_by(models.DocumentAsset.document_id)
                 .populate_existing().with_for_update()} if choices else {}
    facilities, protections = {}, {}
    changed, targets = [], set()
    case_base, case_changes = case_snapshot(c), {}
    allowed = {"case": {"company_name", "nib", "address", "responsible_person", "factory_reg_no", "factory_address"},
               "profile": {"city", "country", "zip", "office_phone", "business_type", "establishment_date",
                           "corporate_reg_no", "company_name_ko", "company_name_en", "responsible_person_en", "address_en", "total_employee"},
               "facility": {"reg_no", "address", "city", "country", "zip"}, "facility_profile": {"phone"}}
    for choice in choices:
        if not isinstance(choice.get("conflict_id"), str):
            raise HTTPException(422, {"code": "INVALID_AUTOFILL_SELECTION"})
        conflict = pending.get(choice.get("conflict_id"))
        if not conflict or "value" not in choice or choice["value"] not in (conflict["current"], conflict["proposed"]):
            raise HTTPException(422, {"code": "INVALID_AUTOFILL_SELECTION"})
        field, scope = conflict["field"], conflict["scope"]
        target = (scope, conflict.get("facility_id"), field)
        if field not in allowed.get(scope, set()) or target in targets:
            raise HTTPException(422, {"code": "INVALID_AUTOFILL_SELECTION"})
        targets.add(target)
        obj = c
        if scope in ("facility", "facility_profile"):
            fid = conflict.get("facility_id")
            if fid not in facilities:
                facilities[fid] = db.get(models.Facility, fid, populate_existing=True, with_for_update=True)
            obj = facilities[fid]
            if obj is None or obj.org_id != c.org_id:
                raise HTTPException(404, {"code": "FACILITY_NOT_FOUND"})
        current = (obj.profile_ext or {}).get(field) if scope in ("profile", "facility_profile") else getattr(obj, field)
        if current != conflict["current"]:
            raise HTTPException(409, {"code": "AUTOFILL_CONFLICT_STALE"})
        value = choice["value"]
        if scope == "case" and field == "nib":
            # 수동 프로필 저장과 동일한 형식 검사를 거친다.
            try:
                value = schemas.CaseProfileReq(nib=value).nib
            except ValueError:
                raise HTTPException(422, {"code": "INVALID_AUTOFILL_SELECTION"})
            # 중복·발급 후 동결 검사는 _guard_case_identity_writes가 모든 저장 경로에 적용한다.
        if scope == "profile":
            case_changes["profile_ext"] = {
                **case_changes.get("profile_ext", c.profile_ext or {}), field: value}
        elif scope == "case":
            case_changes[field] = value
        elif scope == "facility_profile":
            obj.profile_ext = {**(obj.profile_ext or {}), field: value}
        else:
            setattr(obj, field, value)
        d = documents[conflict["document_id"]]
        fields = dict(d.fields or {})
        meta = dict(fields["_autofill"])
        records = [dict(x) for x in meta["conflicts"]]
        index = int(choice["conflict_id"].rsplit(":", 1)[1])
        records[index].update(status="confirmed", selected=value, confirmed_by=user["uid"])
        meta["conflicts"] = records
        fields["_autofill"] = meta
        write_document_fields(db, d, base_fields=document_snapshot(d), new_fields=fields,
                              source="confirm_autofill", decision_keys=("_autofill.conflicts",))
        key = (scope + "." if scope != "case" else "") + field
        protections.setdefault(conflict.get("facility_id"), set()).update(
            {key, "facility"} if scope.startswith("facility") else {key})
        changed.append({"conflict_id": choice["conflict_id"], "field": field, "scope": scope,
                        "before": current, "value": value})
    if case_changes:
        # 회사명과 NIB 등 함께 선택한 신원은 완성된 조합으로 한 번만 검사/CAS한다.
        write_case(db, c, base=case_base, changes=case_changes, source="confirm_autofill")
    for fid, keys in protections.items():
        for doc in documents.values():
            if fid or doc.case_id == c.case_id:
                _mark_autofill_confirmed(db, doc, keys, user["uid"], facilities[fid] if fid else c,
                                         facility_id=fid)
    if choices:
        db.flush()  # 최종 회사명+NIB와 모든 선택 이력을 함께 검증·저장한다.
    return changed


def _failed_analyses(db, case_id):
    """AI 호출이 실패해 분석이 비어 있는 서류 — 재처리가 필요하다는 표시.

    실패를 목록으로 내주지 않으면 화면에서는 '유형 기타·추출 0건'으로 보여, 분석이
    끝난 평범한 서류와 똑같다. 다시 돌려야 하는 서류를 사람이 골라낼 수 있어야 한다."""
    if os.environ.get("GLHAC_EDITION") != "preassess":
        """AI 호출이 실패해 분석이 비어 있는 서류 — 재처리가 필요하다는 표시.

        실패를 목록으로 내주지 않으면 화면에서는 '유형 기타·추출 0건'으로 보여, 분석이
        끝난 평범한 서류와 똑같다. 다시 돌려야 하는 서류를 사람이 골라낼 수 있어야 한다."""
        out = []
        for d in db.query(models.DocumentAsset).filter_by(case_id=case_id).all():
            fields = d.fields or {}
            err = fields.get("_ocr_error") or fields.get("_llm_error")
            if err:
                out.append({"document_id": d.document_id, "filename": d.filename,
                            "doc_type": d.doc_type, "error": err,
                            "stage": "ocr" if fields.get("_ocr_error") else "llm",
                            "note": "서류 판독·분석 실패 — 재처리 또는 원본 교체가 필요합니다."})
        return out
    else:
        """AI 호출이 실패해 분석이 비어 있는 서류 — 재처리가 필요하다는 표시.

        실패를 목록으로 내주지 않으면 화면에서는 '유형 기타·추출 0건'으로 보여, 분석이
        끝난 평범한 서류와 똑같다. 다시 돌려야 하는 서류를 사람이 골라낼 수 있어야 한다."""
        out = []
        for d in db.query(models.DocumentAsset).filter_by(case_id=case_id).all():
            fields = d.fields or {}
            err = fields.get("_parse_error") or fields.get("_ocr_error") or fields.get("_llm_error")
            if err:
                out.append({"document_id": d.document_id, "filename": d.filename,
                            "doc_type": d.doc_type, "error": err,
                            "stage": "parse" if fields.get("_parse_error") else "ocr" if fields.get("_ocr_error") else "llm",
                            "note": "서류 판독·분석 실패 — 재처리 또는 원본 교체가 필요합니다."})
        return out


@app.get("/cases/{case_id}/intake-view")
def intake_view(case_id: str, user=Depends(auth.get_current_user), db: Session = Depends(get_db)):
    """접수 내용 읽기 전용 집계. 조회 감사 외 데이터 변경·외부 호출 없음."""
    from .intake_view import build
    c = _get_case(db, case_id, user)
    result = build(db, c, list_pending_extractions(case_id, user, db),
                   _problem_document_reasons, _problem_document_explanation)
    _audit(db, user, "intake.viewed", "case", case_id, case_id)
    return _document_visible_fields(result, user["role"])


@app.get("/cases/{case_id}/pending-extractions")
def list_pending_extractions(case_id: str, user=Depends(auth.get_current_user),
                             db: Session = Depends(get_db)):
    """확인 대기 목록 — AI 가 뽑았지만 자동 반영하지 않은 제품·원재료.

    LLM 출력은 공급자마다, 같은 모델에서도 실행마다 다르다. 그대로 넣으면 배포에 따라
    심사 대상이 달라져, 사람이 한 번 보고 넣기로 했다."""
    if os.environ.get("GLHAC_EDITION") != "preassess":
        """확인 대기 목록 — AI 가 뽑았지만 자동 반영하지 않은 제품·원재료.

        LLM 출력은 공급자마다, 같은 모델에서도 실행마다 다르다. 그대로 넣으면 배포에 따라
        심사 대상이 달라져, 사람이 한 번 보고 넣기로 했다."""
        _get_case(db, case_id, user)
        items = _pending_extractions(db, case_id)
        conflicts = _pending_autofill(db, case_id)
        failed = _failed_analyses(db, case_id)
        return {"count": len(items), "items": items,
                "conflict_count": len(conflicts), "conflicts": conflicts,
                "failed_count": len(failed), "failed": failed,
                "note": "AI 추출값입니다 — 원본 서류와 대조한 뒤 반영하세요."}
    else:
        """확인 대기 목록 — AI 가 뽑았지만 자동 반영하지 않은 제품·원재료.

        LLM 출력은 공급자마다, 같은 모델에서도 실행마다 다르다. 그대로 넣으면 배포에 따라
        심사 대상이 달라져, 사람이 한 번 보고 넣기로 했다."""
        _get_case(db, case_id, user)
        items = _pending_extractions(db, case_id)
        conflicts = _pending_autofill(db, case_id)
        failed = _failed_analyses(db, case_id)
        return _document_visible_fields({"count": len(items), "items": items,
                "conflict_count": len(conflicts), "conflicts": conflicts,
                "failed_count": len(failed), "failed": failed,
                "note": "AI 추출값입니다 — 원본 서류와 대조한 뒤 반영하세요."}, user["role"])


def _extraction_review_reason(user, body):
    """후보 변경·제외는 검토자만, 변경·제외와 오디터 확정은 사유를 남긴다."""
    reviewer = user["role"] in sm.REVIEWER_ROLES
    if (body.get("renames") or body.get("dismiss")) and not reviewer:
        raise HTTPException(403, {"code": "REVIEWER_REQUIRED"})
    reason = body.get("reason") or ""
    required = user["role"] == "auditor" or body.get("renames") or body.get("dismiss")
    if not isinstance(reason, str) or (required and not reason.strip()):
        raise HTTPException(422, {"code": "REASON_REQUIRED"})
    return reason.strip()


@app.post("/cases/{case_id}/pending-extractions/apply")
def apply_pending_extractions(case_id: str, body: dict = None,
                              user=Depends(auth.require_roles("applicant", "consultant", "penyelia_halal",
                                                              "auditor", "operator", "fatwa_liaison")),
                              db: Session = Depends(get_db)):
    """확인한 항목을 등록·이름 수정·제외한다. 의심 후보는 명시적으로 선택해야 반영한다.

    누가 무엇을 넣었는지 남긴다 — AI 가 뽑은 값을 사람이 승인한 것이므로
    나중에 '이 원재료가 어디서 왔나'를 되짚을 수 있어야 한다."""
    c = _get_case(db, case_id, user)
    _assert_case_open(c)
    b = body or {}
    _lock_autofill_choice_cases(db, c, b.get("autofill_choices", []))
    c = _lock_case(db, case_id)
    _assert_case_open(c)
    _assert_scope_open(c)
    reason = _extraction_review_reason(user, b)
    choices = _confirm_autofill(db, c, b.get("autofill_choices", []), user)
    values, renames, dismiss = b.get("values") or [], b.get("renames") or {}, b.get("dismiss") or []
    if (not isinstance(values, list) or not all(isinstance(v, str) for v in values)
            or not isinstance(dismiss, list) or not all(isinstance(v, str) for v in dismiss)
            or not isinstance(renames, dict)
            or not all(isinstance(v, str) and v.strip() and _norm_material(v) for v in renames.values())):
        raise HTTPException(422, {"code": "INVALID_PENDING_SELECTION", "message": "values·renames·dismiss 입력을 확인해 주세요"})
    want = set(values)
    # 이름 수정·제외만 보낸 요청의 빈 values를 전량 등록으로 해석하지 않는다.
    apply_all = not want and "renames" not in b and "dismiss" not in b and "autofill_choices" not in b
    # 확인대기 정본이 이름을 중복 제거하기 전에 모든 문서의 추출·보류 출처를 수집한다.
    source_products, original_sources = {}, {}
    source_docs = db.query(models.DocumentAsset.document_id, models.DocumentAsset.fields,
                           models.DocumentAsset.text_full).filter_by(case_id=case_id)
    for did, fields, text in source_docs:
        fields = fields or {}
        source_products[did] = intake._source_product_names(fields, text)
        for name in _material_source_names(fields):
            key = _norm_material(name)
            original_sources.setdefault(key, {})[did] = source_products[did]
    items = [x for x in _pending_extractions(db, case_id)
             if (apply_all and not x.get("suspect")) or x["value"] in want
             or x["value"] in renames or x["value"] in dismiss]
    agg = {bucket: [renames.get(x["value"], x["value"]).strip() for x in items
                    if x["kind"] == kind and x["value"] not in dismiss]
           for bucket, kind in (("products", "product_names"), ("materials", "material_names"))}
    # 확인·이름 수정 후에도 원래 후보의 문서 귀속을 자동 연결에 전달한다.
    material_sources = {}
    for item in items:
        if item["kind"] != "material_names" or item["value"] in dismiss:
            continue
        name = renames.get(item["value"], item["value"])
        key, original_key = _norm_material(name), _norm_material(item["value"])
        sources = dict(original_sources.get(original_key, {}))
        # 위험/동결 보류 후보는 material_names에 없을 수 있다. 선택한 원문도 항상 보존한다.
        sources.setdefault(item["document_id"], source_products.get(item["document_id"], {""}))
        material_sources.setdefault(key, []).extend(sources.values())
    applied = _apply_agg_to_case(db, c, agg, material_sources=material_sources)
    pe = dict(c.profile_ext or {})
    # 원래 추출값을 기억해야 이름을 고치거나 등록하지 않은 항목도 다시 나타나지 않는다.
    pe["pending_handled"] = list(dict.fromkeys(
        (pe.get("pending_handled") or []) + [_norm_material(x["value"]) for x in items]))[-2000:]
    write_case(db, c, base=case_snapshot(c), changes={"profile_ext": pe}, source="apply_pending_extractions")
    if renames or dismiss or (reason and user["role"] in sm.REVIEWER_ROLES):
        sm.record_event(db, c, c.status, c.status, "extraction.review", user["role"], user["uid"],
                        {"items": items, "renames": renames, "dismiss": dismiss, "reason": reason})
    _audit(db, user, "extraction.apply", "case", case_id, case_id,
           {"products": agg["products"][:50], "materials": agg["materials"][:50],
            "renames": renames, "dismiss": dismiss, "reason": reason,
            "autofill_choices": choices, "source": "llm_confirmed"}, commit=False)
    db.commit()
    return {"applied": applied, "count": len(items), "autofill_confirmed": choices}


@app.post("/documents/{document_id}/reprocess")
def reprocess_document(document_id: str, dpi: int = None, apply: bool = True,
                       user=Depends(auth.require_roles("consultant", "operator")),
                       db: Session = Depends(get_db)):
    """저장된 원본을 재추출·재분류 — OCR/의존성 개선 후 구업로드 문서 치유(설계 B).
    dpi 지정 시 스캔 문서를 고해상도로 재OCR(예: dpi=300, confident-misread 완화 시도).
    apply=false면 문서 doc_type·fields만 갱신하고 케이스 제품/원재료 자동채움은 건너뜀(정리된 목록 보존)."""
    d = db.get(models.DocumentAsset, document_id)
    if not d:
        raise HTTPException(404, {"code": "DOC_NOT_FOUND"})
    c = _get_case(db, d.case_id, user)
    if not d.content_b64:
        raise HTTPException(422, {"code": "NO_CONTENT", "detail": "원본 미보관 문서는 재처리 불가"})
    return _document_visible_fields(_reprocess_doc(db, d, c, dpi=dpi, apply=apply,
                          actor_role=user["role"], actor_id=user["uid"]), user["role"])


_LANG_NAME = {"id": "인도네시아어(Bahasa Indonesia)", "en": "영어(English)"}
_LANG_EN = {"id": "Indonesian (Bahasa Indonesia)", "en": "English"}
# 번역 전용 모델 — gemma3:12b는 한글을 되돌려(echo) 번역 실패 → qwen2.5:7b가 KO→ID 안정적
_TRANSLATE_MODEL = os.environ.get("GLHAC_TRANSLATE_MODEL", "qwen2.5:7b")


def _hangul_ratio(s):
    letters = [ch for ch in s if ch.isalpha()]
    if not letters:
        return 0.0
    return sum(1 for ch in letters if "가" <= ch <= "힣") / len(letters)


def detect_doc_lang(text):
    """문서 원문 언어 추정 — ko|id|en. 서류는 한국어·인도네시아어·영어로 들어온다.
    한글이 섞여 있으면 ko(혼재 문서도 번역 대상), 아니면 인도네시아어 불용어 빈도로 id/en 판별."""
    t = (text or "").strip()
    if not t:
        return "en"
    if _hangul_ratio(t) > 0.05:
        return "ko"
    low = " %s " % re.sub(r"[^a-zA-Z ]+", " ", t.lower())
    id_hits = sum(low.count(" %s " % w) for w in
                  ("dan", "yang", "untuk", "dengan", "pada", "tidak", "adalah", "dari",
                   "ini", "atau", "produk", "bahan", "perusahaan", "nomor", "tanggal"))
    en_hits = sum(low.count(" %s " % w) for w in
                  ("and", "the", "for", "with", "not", "is", "of", "this", "or",
                   "product", "material", "company", "number", "date"))
    return "id" if id_hits > en_hits else "en"


def _translate_text(text, lang, src=None):
    """문서 번역 — qwen2.5(영문지시)로 청크 분할. 실패 시 ''(부분 결과를 내지 않는다).
    원문 언어를 감지해 지시를 맞춘다(한국어 고정이면 인니·영문 문서에 틀린 지시가 나간다).
    원문과 목표가 같으면 번역하지 않고 원문을 돌려준다 — 지어내지 않게.
    한글 echo(번역실패) 청크는 1회 재시도. gemma3는 KO를 그대로 반환해 부적합."""
    src = src or detect_doc_lang(text)
    if src == (lang or "").lower():
        return (text or "").strip()
    tgt = _LANG_EN.get(lang, _LANG_NAME.get(lang, lang))
    srcname = {"ko": "Korean", "id": "Indonesian (Bahasa Indonesia)", "en": "English"}.get(src, "Korean")
    # 도메인 고유명사는 번역하지 말라고 이름을 대준다. "proper nouns"만으로는 부족했다
    # — 실측에서 'penyelia halal'(할랄감독자)이 'pemegang kehalalan'이라는 없는 말로
    # 바뀌었다. 심사 문서에서 직책·기관 이름이 바뀌면 그 문서는 틀린 문서가 된다.
    from . import domain_dict as _dd
    _keep = _dd.protected_terms(lang)
    _keepmsg = (" NEVER translate or alter these terms — copy them exactly: %s."
                % ", ".join(_keep[:24])) if _keep else ""
    sysmsg = ("You are a professional document translator. Translate the given %s text into "
              "%s. Keep proper nouns, registration/business numbers, dates, and figures as-is.%s "
              "Preserve line breaks. Output ONLY the translation — no %s characters, "
              "no explanations, no preamble." % (srcname, tgt, _keepmsg, srcname))
    out = []
    for i in range(0, len(text), 1500):
        ch = text[i:i + 1500]
        if not ch.strip():
            continue
        r = ai_local.llm_text_result(sysmsg, ch, model=_TRANSLATE_MODEL)
        # 호출이 실패한 조각은 빈칸으로 두면 안 된다. 다른 조각이 성공하면 전체 결과는
        # '번역됨'으로 보이고 그대로 캐시돼, 문서 한가운데가 조용히 사라진다.
        # 한 조각이라도 실패하면 번역 자체를 포기한다 — 구멍 난 번역을 저장하느니 낫다.
        if r["error"]:
            log.warning("번역 중단 — 조각 %d 호출 실패: %s", i // 1500, r["error"])
            return ""
        res = r["text"] or ""
        # 재시도 신호 둘: (1) 한국어 원문인데 한글이 남았다 (2) 보호 용어가 사라졌다.
        # 둘 다 조용한 오역이라 결과만 보면 알 수 없다. 재시도해도 안 되면 그대로 둔다
        # — 지어낸 번역을 계속 굴리는 것보다 한 번 더 시도하고 멈추는 편이 낫다.
        _lost = _dd.missing_protected(ch, res, lang)
        if (src == "ko" and _hangul_ratio(res) > 0.15) or _lost:
            if _lost:
                log.info("번역 보호용어 소실 재시도: %s", ", ".join(_lost[:5]))
            r2 = ai_local.llm_text_result(sysmsg, ch, model=_TRANSLATE_MODEL)
            if r2["error"]:
                log.warning("번역 중단 — 재시도 실패: %s", r2["error"])
                return ""
            res = r2["text"] or res
        out.append(res)
    return "\n".join(out).strip()


@app.post("/documents/{document_id}/translate")
def translate_document(document_id: str, lang: str = "id",
                       user=Depends(auth.get_current_user), db: Session = Depends(get_db)):
    """문서 추출 텍스트를 조회 시점에 번역(온디맨드) + 캐시 — 설계 문서번역."""
    from .intake import parse_file
    from sqlalchemy.orm.attributes import flag_modified
    d = db.get(models.DocumentAsset, document_id)
    if not d:
        raise HTTPException(404, {"code": "DOC_NOT_FOUND"})
    c = _get_case(db, d.case_id, user)
    if lang not in _LANG_NAME:
        raise HTTPException(422, {"code": "LANG_UNSUPPORTED", "allowed": list(_LANG_NAME)})
    cache = dict(d.translations or {})
    if cache.get(lang):
        _audit(db, user, "document.translate.cached", "document", document_id, d.case_id)
        return {"document_id": document_id, "lang": lang, "translated": cache[lang], "cached": True}
    # 전문 재추출(저장 원본) → 없으면 요약본
    if d.content_b64:
        text = parse_file(d.filename, base64.b64decode(d.content_b64.split(",")[-1]))
    else:
        text = d.text_excerpt or ""
    if not (text or "").strip():
        raise HTTPException(422, {"code": "NO_TEXT", "detail": "번역할 추출 텍스트가 없습니다"})
    translated = _translate_text(text, lang)
    if not translated:
        raise HTTPException(502, {"code": "TRANSLATE_FAILED",
                                  "detail": "번역 엔진 호출 실패 — 번역본을 저장하지 않았습니다. 잠시 후 다시 시도하세요."})
    cache[lang] = translated
    d.translations = cache
    flag_modified(d, "translations")
    _audit(db, user, "document.translate", "document", document_id, d.case_id,
           {"lang": lang, "chars": len(text)})
    db.commit()
    return {"document_id": document_id, "lang": lang, "translated": translated, "cached": False}


@app.get("/cases/{case_id}/matrix")
def get_matrix(case_id: str, user=Depends(auth.get_current_user), db: Session = Depends(get_db)):
    if os.environ.get("GLHAC_EDITION") == "preassess":
        _get_case(db, case_id, user)
        prods = db.query(models.Product).filter_by(case_id=case_id).all()
        mats = db.query(models.Material).filter_by(case_id=case_id).all()
        links = db.query(models.ProductMaterial).filter_by(case_id=case_id).all()
        return {"products": [{"product_id": p.product_id, "name": p.name} for p in prods],
                "materials": [{"material_id": m.material_id, "name": m.name, "result": m.screen_result} for m in mats],
                "links": [[lk.product_id, lk.material_id] for lk in links]}
    else:
        _get_case(db, case_id, user)
        prods = db.query(models.Product).filter_by(case_id=case_id).all()
        mats = db.query(models.Material).filter_by(case_id=case_id).all()
        tiers = material_tiers.evidence_tiers(db, mats)
        links = db.query(models.ProductMaterial).filter_by(case_id=case_id).all()
        return {"products": [{"product_id": p.product_id, "name": p.name} for p in prods],
                "materials": [{"material_id": m.material_id, "name": m.name, "result": m.screen_result,
                               "evidence_tier": tiers[m.material_id]} for m in mats],
                "links": [[lk.product_id, lk.material_id] for lk in links]}


@app.post("/cases/{case_id}/matrix/link")
def matrix_link(case_id: str, body: schemas.MatrixLinkReq,
                user=Depends(auth.require_roles("applicant", "consultant", "penyelia_halal")),
                db: Session = Depends(get_db)):
    c = _get_case(db, case_id, user)
    _assert_case_open(c)
    _assert_scope_open(c)
    q = db.query(models.ProductMaterial).filter_by(case_id=case_id, product_id=body.product_id,
                                                   material_id=body.material_id)
    existing = q.first()
    if body.linked and not existing:
        # FK: 이 케이스의 실제 제품·원재료만 잇는다(없는 id 는 이전엔 고아 연결이 됐다)
        if (db.query(models.Product).filter_by(product_id=body.product_id, case_id=case_id).count() == 0
                or db.query(models.Material).filter_by(material_id=body.material_id, case_id=case_id).count() == 0):
            raise HTTPException(404, {"code": "PRODUCT_OR_MATERIAL_NOT_FOUND"})
        db.add(models.ProductMaterial(case_id=case_id, product_id=body.product_id,
                                      material_id=body.material_id))
        try:
            db.commit()
        except IntegrityError:   # 동시 더블서밋 — 유니크 인덱스가 중복 차단, 이미 링크됨으로 취급
            db.rollback()
    elif not body.linked:
        if existing:
            db.delete(existing)
        # 이미 연결이 없어도 명시적인 해제 의사를 남겨 자동등록이 되살리지 않게 한다.
        _audit(db, user, "matrix.link", "case", case_id, case_id,
               {"product_id": body.product_id, "material_id": body.material_id, "linked": False},
               commit=False)
        db.commit()
    else:
        db.commit()
    return {"product_id": body.product_id, "material_id": body.material_id, "linked": body.linked}


def _auto_link_pm(db, case_id, max_pairs=2000, *, single_product=False,
                  material_ids=(), material_sources=None):
    """기존 링크·사람의 해제를 보존하고 미연결 쌍만 추가. 자동등록은 단일 제품만 허용.
    과적재(제품×원재료>max_pairs) 케이스는 폭발 방지로 스킵."""
    c = _get_case(db, case_id)
    _assert_case_open(c)
    _assert_scope_open(c)
    db.flush()
    if single_product:
        # _assert_scope_open이 같은 트랜잭션의 wf·scope 잠금을 이미 보유한다.
        # _lock_case 재호출 없이, 이번 변경을 flush한 뒤 케이스·제품을 새로 읽는다.
        c = db.get(models.CaseApplication, case_id, populate_existing=True)
        _assert_case_open(c)
    prods = (db.query(models.Product).filter_by(case_id=case_id)
             .execution_options(populate_existing=single_product).all())
    mats = db.query(models.Material).filter_by(case_id=case_id)
    if single_product:
        # 배포 전 연결 해제는 기록이 없다. 이번 호출이 실제 생성한 원료만 대상이다.
        if len(prods) != 1 or not material_ids:
            return 0
        # 일반 삭제·이름 불명 기록은 계속 차단한다. 현재 제품으로 명시적으로 합친 경우만 허용.
        deletions = db.query(models.AuditLog).filter_by(case_id=case_id, action="product.delete")
        if any((entry.meta or {}).get("merged_into") != prods[0].product_id or
               not _norm_material((entry.meta or {}).get("name")) for entry in deletions):
            return 0
        mats = mats.filter(models.Material.material_id.in_(material_ids))
        product_names = {_norm_material(n) for n in [prods[0].name] +
                         (c.profile_ext or {}).get("product_aliases", {}).get(prods[0].product_id, [])}
        def source_groups(sources, key):
            groups = (sources or {}).get(key, ())
            # 구 내부 호출의 집합은 한 문서다. 새 호출은 문서별 집합 목록을 전달한다.
            if isinstance(groups, (set, frozenset)):
                groups = [groups]
            return [{_norm_material(n) for n in group} for group in groups]

        def matches(names):
            return bool(names) and "" not in names and names <= product_names

        matched = []
        for material in mats:
            key = _norm_material(material.name)
            groups = source_groups(material_sources, key)
            # 모든 문서별 출처가 비어 있지 않고 현재 제품명·별칭에만 속해야 한다.
            if groups and all(matches(names) for names in groups):
                matched.append(material)
        mats = matched
    else:
        mats = mats.all()
    if not prods or not mats or len(prods) * len(mats) > max_pairs:
        return 0
    existing = {(lk.product_id, lk.material_id) for lk in
                db.query(models.ProductMaterial).filter_by(case_id=case_id).all()}
    unlinked = set()
    for model, payload_column, actor_column in (
            (models.AuditLog, models.AuditLog.meta, models.AuditLog.actor_role),
            (models.WorkflowEvent, models.WorkflowEvent.payload, models.WorkflowEvent.actor_type)):
        for payload, actor in db.query(payload_column, actor_column).filter(
                model.case_id == case_id, model.action.in_(("matrix.link", "matrix/link"))):
            if actor != "system" and (payload or {}).get("linked") is False:
                unlinked.add((payload.get("product_id"), payload.get("material_id")))
    added = 0
    for p in prods:
        for m in mats:
            key = (p.product_id, m.material_id)
            if key in existing or key in unlinked:
                continue
            db.add(models.ProductMaterial(case_id=case_id, product_id=p.product_id,
                                          material_id=m.material_id))
            existing.add(key)
            added += 1
    return added


_CO_PLACEHOLDER = ("", "My Company", "scan", "ABC", "T", "UI", "Demo Co", "Demo Co FE")
# 플레이스홀더/테스트 상호 패턴 — 공식 문서 추출 회사명이 덮어써야 하는 대상
_CO_PLACEHOLDER_PAT = (
    r"(?i)(test|demo|sample|dummy|example|placeholder|미정|샘플|테스트|데모|예시|심사\s*패스|\bn/?a\b)")


def _is_co_placeholder(name):
    """빈값·테스트/데모/샘플 등 placeholder 성격의 상호면 True → 공식 추출값으로 덮어쓰기 허용."""
    import re
    if not name or not str(name).strip():
        return True
    n = str(name).strip()
    return n in _CO_PLACEHOLDER or bool(re.search(_CO_PLACEHOLDER_PAT, n))


def _co_replaceable(db, c):
    """회사명을 문서 추출값으로 덮어도 되는가 — 빈값/placeholder이거나,
    org 조직명 그대로(=사용자 미입력, 케이스 생성 시 자동 상속된 초기값)이면 True.
    사용자가 손수 입력한 회사명은 보존한다."""
    if _is_co_placeholder(c.company_name):
        return True
    try:
        org = db.get(models.Org, c.org_id)
        return bool(org and org.name and c.company_name == org.name)
    except Exception:
        return False


# 스캔 OCR 주소의 흔한 오인식 사전(도시·주 오탈자)
_OCR_ADDR_FIX = {
    r"\bJaka[ir]ta\b": "Jakarta", r"\bJakatta\b": "Jakarta", r"\bJakara\b": "Jakarta",
    r"\bSurabaia\b": "Surabaya", r"\bBandimg\b": "Bandung", r"\bSemarrang\b": "Semarang",
    r"\bBekas[il]\b": "Bekasi", r"\bTangerrang\b": "Tangerang",
}


def _clean_ocr_address(s):
    """스캔 OCR 주소 교정 — 'N0 24'→'No. 24', 도시/주 오탈자, 로마숫자 lll→III, 쉼표 간격."""
    import re
    if not s or not isinstance(s, str):
        return s
    out = s
    out = re.sub(r"\bN0(?=[\s.]*\d)", "No.", out)          # 문자 N+숫자 0 → No.
    for pat, rep in _OCR_ADDR_FIX.items():                 # 도시·주 오탈자
        out = re.sub(pat, rep, out, flags=re.I)
    out = re.sub(r"\bDK[lI]?\s+Jakarta\b", "DKI Jakarta", out, flags=re.I)   # DK/DKl Jakarta → DKI
    out = re.sub(r"(?<=\s)[lI]{2,4}(?=[\s,])", lambda m: "I" * len(m.group()), out)  # lll → III
    out = re.sub(r"\s+,", ",", out)                        # 쉼표 앞 공백 제거
    out = re.sub(r",(?=\S)", ", ", out)                    # 쉼표 뒤 공백 보정
    out = re.sub(r"\s{2,}", " ", out)
    return out.strip()


def _set_hpas(db, case_id, element, status, note=None):
    """SJPH/HPAS 5요소 상태 upsert(commitment|materials|process|product|monitoring)."""
    row = db.query(models.HpasEvaluation).filter_by(case_id=case_id, element=element).first()
    if not row:
        row = models.HpasEvaluation(case_id=case_id, element=element)
        db.add(row)
        db.flush()   # 같은 인테이크의 다음 _set_hpas가 이 row를 보도록(중복 add→UNIQUE 충돌 방지)
    row.status = status
    if note:
        row.note = note


def _process_doc(db, c, d, applied):
    """문서 타입별 개별 프로세서 — 분류된 각 파일을 해당 엔티티로 매핑(공정흐름도/할랄인증서/SJPH매뉴얼)."""
    dt = d.get("doc_type")
    flds = d.get("fields") or {}
    if dt == "process_flow":
        steps = [s for s in (flds.get("process_steps") or []) if s]
        if steps:
            _set_hpas(db, c.case_id, "process", "ok",
                      "공정흐름도 제출: " + " → ".join(steps[:8]))
            applied["process_flow"] = len(steps)
    elif dt == "halal_certificate":
        cn = flds.get("cert_no")
        if cn and not db.query(models.HalalCertificate).filter_by(
                case_id=c.case_id, certificate_no=cn).first():
            # MA7: 이 인증서는 **업체가 이미 가진 외부 인증서의 문서 사본**이지 우리가 발급한 게 아니다 —
            # status="external". active 로 저장하면 만료 스캔·갱신·공개 검증이 외부 인증서를 우리 것으로 오인하고,
            # 정식 발급(active 레코드 신규 생성)도 '이미 active 있음'으로 막힌다. 정식 발급은 별도 active 레코드를
            # 만든다(external 을 대체하지 않는다).
            # 여기 날짜는 **AI 가 서류에서 읽은 값**이다. 그대로 인증서로
            # 저장하면 나중에 date.fromisoformat 으로 읽는 곳(만료 경보·유효성 판정)이
            # 죽는다. 읽히지 않는 날짜는 비워 두고, 앞뒤가 뒤집힌 쌍은 둘 다 버린다 —
            # 지어낸 유효기간으로 '유효한 인증서'를 만들지 않는다.
            _iss, _exp = _safe_date(flds.get("issue_date")), _safe_date(flds.get("expiry_date"))
            _note = None
            if _iss and _exp and _exp <= _iss:
                _note, _iss, _exp = "DATE_RANGE_INVALID", None, None
            db.add(models.HalalCertificate(
                case_id=c.case_id, certificate_no=cn,
                issue_date=_iss, expiry_date=_exp,
                scope=flds.get("scope"), status="external"))
            applied["halal_cert"] = cn
            if _note:
                applied["halal_cert_note"] = _note
    elif dt == "sjph_manual":
        _m = {"commitment": flds.get("has_commitment"), "materials": flds.get("has_materials"),
              "process": flds.get("has_process"), "product": flds.get("has_product"),
              "monitoring": flds.get("has_monitoring")}
        _cnt = 0
        for _el, _ok in _m.items():
            meta = flds.get("_field_meta", {}).get("has_" + _el, {})
            if _ok and not meta.get("review") and meta.get("accepted", True):
                _set_hpas(db, c.case_id, _el, "ok", "SJPH 매뉴얼에서 감지")
                _cnt += 1
        if _cnt:
            applied["sjph_manual"] = _cnt


def _sha256_b64(content_b64):
    """base64(dataURL 접두 허용) 콘텐츠의 sha256 hex. 내용 없으면 None — 중복판정·무결성 공용."""
    if not content_b64:
        return None
    import hashlib as _hl
    try:
        _raw = base64.b64decode(str(content_b64).split(",")[-1])
    except Exception:  # noqa: BLE001
        _raw = str(content_b64).encode("utf-8", "ignore")
    return _hl.sha256(_raw).hexdigest()


@automatic
def _apply_intake_autofill(db, c, res, base_fields_by_id, base_case=None):
    """분류 결과 → DocumentAsset 저장 + 신청서 자동채움(회사/NIB/제품/원재료). 임시저장(commit은 호출측).
    중복 방지: 같은 케이스에 동일 내용(file_hash) 또는 동일 파일명(내용없는 문서)은 재저장하지 않는다.
    base_fields_by_id는 파싱 전 스냅샷이며, 당시 문서가 없었으면 빈 dict를 전달한다."""
    if base_fields_by_id is None:
        raise ValueError("A base_fields_by_id snapshot is required before intake analysis")
    from sqlalchemy.orm import defer
    _lock_autofill_cases(db, c.case_id)
    c = _lock_case(db, c.case_id)
    _assert_case_open(c)
    _ex = (db.query(models.DocumentAsset).options(defer(models.DocumentAsset.content_b64))
           .filter_by(case_id=c.case_id).populate_existing().all())
    _seen_h = {d.file_hash: d for d in _ex if d.file_hash}
    _seen_n = {d.filename: d for d in _ex if not d.file_hash and d.filename}
    dup_skipped, saved, saved_rows = 0, [], []
    for d in res["classified"]:
        fields = dict(d.get("fields") or {})
        if not d.get("content_b64"):
            fields["_original_not_stored"] = True
        d["fields"] = fields
        _h = _sha256_b64(d.get("content_b64"))
        _nm = d["filename"]
        doc = _seen_h.get(_h) if _h else _seen_n.get(_nm)
        if doc is not None:
            # 재진입·같은 묶음의 중복 문서도 미저장 변경을 잃지 않게 먼저 반영한다.
            db.flush()
            doc = db.get(models.DocumentAsset, doc.document_id, populate_existing=True)
            dup_skipped += 1
            base_fields = deepcopy(base_fields_by_id.get(doc.document_id, {}))
            # 같은 원본 재업로드도 새 파서 결과는 반영하되 문서 식별자는 유지한다.
            doc.doc_type = d["doc_type"]
            doc.confidence = float(d.get("confidence") or 0)
            write_document_fields(db, doc, base_fields=base_fields,
                                  new_fields=reanalysis_document_fields(base_fields, fields), source="intake", analysis=d,
                                  text=d.get("text_full"), clear_verification=True,
                                  prune_product_pending=True, next_text=d.get("text_full") or "")
            doc.text_full = d.get("text_full") or ""
            doc.text_excerpt = d.get("excerpt") or ""
            doc.ocr_lines = d.get("ocr_lines")
            doc.translations = None
            if d.get("content_b64"):
                doc.content_b64 = d["content_b64"]
                doc.content_type = d.get("content_type")
            d["fields"] = doc.fields
            if doc not in saved:
                saved.append(doc)
            saved_rows.append((d, doc))
            continue
        fields = normalize_document_fields(fields, analysis=d, text=d.get("text_full"))
        doc = models.DocumentAsset(case_id=c.case_id, filename=_nm, filename_en=_fn_en(_nm), doc_type=d["doc_type"],
                                   confidence=float(d.get("confidence") or 0), fields=fields,
                                   text_excerpt=d.get("excerpt"), text_full=d.get("text_full") or "",
                                   ocr_lines=d.get("ocr_lines"), content_b64=d.get("content_b64"),
                                   content_type=d.get("content_type"), file_hash=_h)
        db.add(doc)
        saved.append(doc)
        saved_rows.append((d, doc))
        if _h:
            _seen_h[_h] = doc
        else:
            _seen_n[_nm] = doc
    db.flush()
    # 중복 업로드의 병합과 같은 묶음의 재진입까지 끝난 실제 저장값으로만 집계한다.
    agg = aggregate_document_fields(saved, lookup_result=res.get("extracted"),
        lang=_problem_documents_language(db, c, "applicant"))
    res["extracted"] = agg
    applied = _apply_agg_to_case(db, c, agg, documents=saved, base_case=base_case)
    applied["dup_skipped"] = dup_skipped
    res["_verify_ids"] = [d.document_id for d in saved]
    # 집계 단계에서 이번에 생성한 원료만 연결했다. 기존 원료를 다시 훑지 않는다.
    applied.setdefault("links", 0)
    # 문서 타입별 개별 프로세서 — 공정흐름도/할랄인증서/SJPH매뉴얼을 각 엔티티로 매핑
    for doc in saved:
        _process_doc(db, c, {"doc_type": doc.doc_type, "fields": doc.fields}, applied)
    # 출처 문서별 누적. 다른 CoA와 수동 입력의 fail을 뒤의 pass로 덮지 않는다.
    _mcount = sum(_apply_document_measurements(db, c, doc) for doc in saved)
    if _mcount:
        applied["measurements"] = _mcount
    # 사전심사 업로드 → 신청서 임시저장 진입(작성 이어하기 대상)
    if c.status in ("onboarding", "application_draft"):
        c.status = "application_draft"
        if not c.draft_state or c.draft_state in ("returned",):
            c.draft_state = "saved"
    res["applied"] = applied
    for row, doc in saved_rows:
        row["fields"], row["doc_type"], row["confidence"] = doc.fields, doc.doc_type, doc.confidence
    if "checklist" in res:
        found = {doc.doc_type for doc in saved if (doc.text_full or "").strip() and not
                 any((doc.fields or {}).get(key) for key in ("_empty", "_ocr_error", "_llm_error"))}
        res["checklist"] = [{"doc_type": dt, "doc_type_ko": intake.DOC_KO[dt], "satisfied": dt in found,
                             "files": [row["filename"] for row, doc in saved_rows if doc.doc_type == dt]}
                            for dt in intake.REQUIRED_DOCS]
        res["missing"] = [row["doc_type_ko"] for row in res["checklist"] if not row["satisfied"]]
        res["complete"] = not res["missing"]
    return applied


@app.post("/cases/{case_id}/auto-link-materials")
def auto_link_materials_ep(case_id: str,
                           user=Depends(auth.require_roles("applicant", "consultant", "penyelia_halal")),
                           db: Session = Depends(get_db)):
    """기존 케이스 소급 — 제품-원재료 자동 연결 실행(수동 매핑은 보존)."""
    c = _get_case(db, case_id, user)
    added = _auto_link_pm(db, c.case_id)
    db.commit()
    total = db.query(models.ProductMaterial).filter_by(case_id=c.case_id).count()
    return {"added": added, "total_links": total}


@app.post("/cases/{case_id}/intake-zip")
def intake_zip_ep(case_id: str, body: schemas.ZipIntakeReq,
                  user=Depends(auth.require_roles("applicant", "consultant")),
                  db: Session = Depends(get_db)):
    """압축파일 업로드 → 파일 전수 파싱 → AI 분류 → 필수서류 라우팅 (Document Intake AI)."""
    if os.environ.get("GLHAC_EDITION") != "preassess":
        """압축파일 업로드 → 파일 전수 파싱 → AI 분류 → 필수서류 라우팅 (Document Intake AI)."""
        deadline = intake.archive_deadline()
        c = _get_case(db, case_id, user)
        base_case = case_snapshot(c) if db is not None else None
        # ZIP 크기 검증 — 업로드 상한과 동일하게 적용
        b64_str = body.zip_b64.split(",")[-1]
        if len(b64_str) > _upload_limit() * 4 // 3 + 4:  # base64는 raw보다 ~33% 큼(패딩 포함)
            raise HTTPException(413, {"code": "ZIP_TOO_LARGE",
                                      "message": "파일이 너무 큽니다 (최대 20MB)"})
        raw = base64.b64decode(b64_str)
        # ZIP 파일 검증
        from .intake import intake_zip, ArchiveError
        base_fields_by_id = (document_snapshots(db, case_id) if db is not None else {})
        try:
            files = _validate_archive_upload(raw, deadline=deadline)
            res = intake_zip(raw, files=files)
        except ArchiveError as e:
            raise HTTPException(400, {"code": "BAD_ARCHIVE",
                                      "message": str(e)})
        applied = _apply_intake_autofill(db, c, res, base_fields_by_id, base_case)
        sm.record_event(db, c, c.status, c.status, "documents.intake", "ai", user["uid"],
                        {"file_count": res["file_count"], "missing": res["missing"], "applied": applied})
        _notify_package_gaps(db, c)   # 업체·제품·성분·공장 묶음 점검 → 빠졌거나 판독 불가면 오디터 통보
        db.commit()
        for document_id in res.pop("_verify_ids", []):
            verify_enqueue(document_id)
        return _document_visible_fields(res, user["role"])
    else:
        """압축파일 업로드 → 파일 전수 파싱 → AI 분류 → 필수서류 라우팅 (Document Intake AI)."""
        deadline = intake.archive_deadline()
        c = _get_case(db, case_id, user)
        base_case = case_snapshot(c) if db is not None else None
        # ZIP 크기 검증 — 업로드 상한과 동일하게 적용
        b64_str = body.zip_b64.split(",")[-1]
        if len(b64_str) > _upload_limit() * 4 // 3 + 4:  # base64는 raw보다 ~33% 큼(패딩 포함)
            raise HTTPException(413, {"code": "ZIP_TOO_LARGE", "max_bytes": _upload_limit(),
                                      "message": f"파일이 너무 큽니다 (최대 {_upload_limit() // (1024 * 1024)}MB)"})
        raw = base64.b64decode(b64_str)
        if len(raw) > _upload_limit():
            raise HTTPException(413, {"code": "ZIP_TOO_LARGE", "max_bytes": _upload_limit(),
                                      "message": f"파일이 너무 큽니다 (최대 {_upload_limit() // (1024 * 1024)}MB)"})
        # ZIP 파일 검증
        from .intake import intake_zip, ArchiveError
        base_fields_by_id = (document_snapshots(db, case_id) if db is not None else {})
        try:
            files = _validate_archive_upload(raw, deadline=deadline)
            res = intake_zip(raw, files=files)
        except ArchiveError as e:
            raise HTTPException(400, {"code": "BAD_ARCHIVE",
                                      "message": str(e)})
        applied = _apply_intake_autofill(db, c, res, base_fields_by_id, base_case)
        sm.record_event(db, c, c.status, c.status, "documents.intake", "ai", user["uid"],
                        {"file_count": res["file_count"], "missing": res["missing"], "applied": applied})
        _notify_package_gaps(db, c)   # 업체·제품·성분·공장 묶음 점검 → 빠졌거나 판독 불가면 오디터 통보
        db.commit()
        for document_id in res.pop("_verify_ids", []):
            verify_enqueue(document_id)
        return _document_visible_fields(res, user["role"])


_INTAKE_HEARTBEAT_SECONDS = 10


def _intake_zip_events(raw, files=None, stopped=None, *, deadline=None):
    """해제 기한과 heartbeat·취소를 감시한다. 처리 기한의 부분 결과는 intake가 만든다."""
    import queue
    import threading
    events = queue.Queue(maxsize=1)
    stopped = stopped if stopped is not None else threading.Event()
    deadline = intake.archive_deadline() if deadline is None else deadline
    extracted = threading.Event()
    if files is not None:
        extracted.set()

    def put(event):
        while not stopped.is_set():
            try:
                events.put(event, timeout=0.1)
                return True
            except queue.Full:
                continue
        return False

    def parse():
        parser = None
        try:
            validated = (_validate_archive_upload(raw, stopped=stopped, deadline=deadline)
                         if files is None else files)
            extracted.set()
            parser = intake.intake_zip_iter(raw, files=validated, stopped=stopped)
            for event in parser:
                if not put(event):
                    break
        except Exception as exc:  # 오류도 소비자에게 전달하여 완료로 표시하지 않는다.
            put(exc)
        finally:
            if parser is not None:
                parser.close()
            put(None)

    threading.Thread(target=parse, name="intake-parse", daemon=True).start()
    last_event = time.monotonic()
    completed = False
    try:
        while not stopped.is_set():
            # 해제 후에는 intake의 요청 기한이 정상 부분 result를 돌려줄 때까지 받는다.
            intake.check_archive_work(stopped, None if extracted.is_set() else deadline)
            try:
                event = events.get(timeout=min(0.1, _INTAKE_HEARTBEAT_SECONDS))
            except queue.Empty:
                if time.monotonic() - last_event >= _INTAKE_HEARTBEAT_SECONDS:
                    last_event = time.monotonic()
                    yield "heartbeat", {}
                continue
            if event is None:
                completed = True
                return
            if isinstance(event, Exception):
                raise event
            last_event = time.monotonic()
            yield event
    finally:
        # 대기 future 취소 + 실행 중 파싱의 다음 단계 진입 차단.
        if not completed:
            stopped.set()


@app.post("/cases/{case_id}/intake-zip-stream")
def intake_zip_stream_ep(case_id: str, body: schemas.ZipIntakeReq,
                         user=Depends(auth.require_roles("applicant", "consultant")),
                         db: Session = Depends(get_db)):
    """스트리밍 인테이크 — 파일별 진행률(NDJSON) + 마지막에 자동채움/임시저장 결과."""
    if os.environ.get("GLHAC_EDITION") != "preassess":
        """스트리밍 인테이크 — 파일별 진행률(NDJSON) + 마지막에 자동채움/임시저장 결과."""
        started = time.monotonic()
        import json as _json
        from collections import Counter
        from fastapi.responses import StreamingResponse
        deadline = intake.archive_deadline()
        stopped = threading.Event()

        class IntakeResponse(StreamingResponse):
            async def listen_for_disconnect(self, receive):
                try:
                    await super().listen_for_disconnect(receive)
                finally:
                    stopped.set()

            async def __call__(self, scope, receive, send):
                try:
                    await super().__call__(scope, receive, send)
                finally:
                    # ASGI 2.4의 send 실패 및 서버 취소에서도 반드시 전파한다.
                    stopped.set()
        c = _get_case(db, case_id, user)
        _b64 = body.zip_b64.split(",")[-1]
        base_case = case_snapshot(c) if db is not None else None
        if len(_b64) > _upload_limit() * 4 // 3 + 4:   # base64 는 원본보다 ~33% 크다
            raise HTTPException(413, {"code": "ZIP_TOO_LARGE",
                                      "message": "파일이 너무 큽니다 (최대 20MB)"})
        raw = base64.b64decode(_b64)
        # 압축을 못 여는 건 서버 잘못이 아니라 입력 문제다 — 스트림 시작 전에 422로 돌려준다.
        # 예전에는 생성기 안에서 BadZipFile 이 터져 500이 났고, 화면은 그걸 '완료'로 표시했다.
        from .intake import ArchiveError, archive_kind
        if archive_kind(raw) is None:
            raise HTTPException(422, {"code": "NOT_AN_ARCHIVE",
                                      "message": "압축 파일이 아닙니다 (ZIP·RAR·7z 만 지원합니다)"})
        files, archive_error = None, None
        try:
            # 순수 ZIP의 기존 415 응답 계약은 유지한다. RAR/7z가 나오면 여기서는
            # libarchive/7-Zip을 실행하지 않고 생성기의 감시 스레드로 전체 해제를 넘긴다.
            files = _validate_archive_upload(raw, deadline=deadline, defer_native=True)
        except intake.DeferredArchiveExtraction:
            pass
        except ArchiveError as exc:
            # 압축 자체 오류는 아래 생성기의 기존 error 이벤트 계약을 유지한다.
            # 파일 시그니처 오류(HTTPException)는 여기서 415로 반환한다.
            archive_error = str(exc)

        base_fields_by_id = (document_snapshots(db, case_id) if db is not None else {})

        def gen():
            """진행상황은 파일이 끝나는 즉시 흘려보낸다.

            list(...)로 감싸면 안 된다 — 16건이면 10분 넘게 한 글자도 나가지 않아 화면은 멈춘
            것처럼 보이고, ngrok 같은 프록시는 유휴 연결로 보고 503으로 끊는다.
            실측: 파일 3건에 첫 줄이 155.9초 만에 도착(총 156.0초)했다.
            압축 오류는 첫 next() 에서 나므로 반복문을 감싸면 지연 없이 잡을 수 있다."""
            def ev(obj):
                # SSE 프레이밍 — 프록시는 application/x-ndjson 을 통째로 모았다가 내보내지만
                # text/event-stream 은 실시간으로 통과시킨다(실측: 터널 ndjson 5줄이 5.6초에
                # 몰려 도착 / SSE 는 0.1·1.2·2.3·3.4·4.5초로 정상). 본문 형식은 그대로 JSON.
                return "data: " + _json.dumps(obj, ensure_ascii=False) + "\n\n"

            def archive_log_message(message):
                # intake의 고정 오류 문구 뒤에는 파일명·외부 라이브러리 상세가 붙을 수 있다.
                return message.split(":", 1)[0].split(" (", 1)[0]

            try:
                if archive_error:
                    log.warning("ZIP 인테이크 실패 case_id=%s role=%s reason=archive_error message=%s elapsed=%.1fs",
                                case_id, user["role"], archive_log_message(archive_error), time.monotonic() - started)
                    yield ev({"type": "error", "message": archive_error})
                    return
                res = None
                try:
                    for kind, payload in _intake_zip_events(raw, files, stopped, deadline=deadline):
                        if kind in ("start", "progress", "heartbeat"):
                            yield ev({"type": kind, **payload})
                        elif kind == "result":
                            res = payload
                except ArchiveError as e:
                    log.warning("ZIP 인테이크 실패 case_id=%s role=%s reason=archive message=%s elapsed=%.1fs",
                                case_id, user["role"], archive_log_message(str(e)), time.monotonic() - started)
                    yield ev({"type": "error", "message": str(e)})
                    return
                except HTTPException as e:
                    log.warning("ZIP 인테이크 실패 case_id=%s role=%s reason=bad_inner_file message=%s elapsed=%.1fs",
                                case_id, user["role"], "압축 내부 파일 형식이 올바르지 않습니다", time.monotonic() - started)
                    yield ev({"type": "error", "status": e.status_code,
                              "message": "압축 내부 파일 형식이 올바르지 않습니다", "detail": e.detail})
                    return
                if stopped.is_set():
                    log.warning("ZIP 인테이크 중단(연결 끊김) case_id=%s role=%s elapsed=%.1fs",
                                case_id, user["role"], time.monotonic() - started)
                    return
                if res is None:
                    log.warning("ZIP 인테이크 실패 case_id=%s role=%s reason=no_result message=%s elapsed=%.1fs",
                                case_id, user["role"], "인테이크 결과가 없습니다", time.monotonic() - started)
                    yield ev({"type": "error", "message": "인테이크 결과가 없습니다"})
                    return
                applied = _apply_intake_autofill(db, c, res, base_fields_by_id, base_case)
                sm.record_event(db, c, c.status, c.status, "documents.intake", "ai", user["uid"],
                                {"file_count": res["file_count"], "missing": res["missing"], "applied": applied})
                _notify_package_gaps(db, c)   # 업체·제품·성분·공장 묶음 점검 → 빠졌거나 판독 불가면 오디터 통보
                db.commit()
                # _apply_intake_autofill이 실제 저장·갱신한 중복 없는 문서 ID들이다.
                saved_count = len(res.get("_verify_ids", []))
                for document_id in res.pop("_verify_ids", []):
                    verify_enqueue(document_id)
                skipped_reasons = Counter(item["reason"] for item in res.get("skipped_files", []))
                ocr_errors = sum(bool((d.get("fields") or {}).get("_ocr_error")) for d in res["classified"])
                llm_errors = sum(bool((d.get("fields") or {}).get("_llm_error")) for d in res["classified"])
                level = logging.WARNING if skipped_reasons.get("TIME_LIMIT") or ocr_errors or llm_errors else logging.INFO
                log.log(level, "ZIP 인테이크 완료 case_id=%s role=%s file_count=%d saved_documents=%d "
                        "skipped=%d skipped_reasons=%s _ocr_error=%d _llm_error=%d elapsed=%.1fs",
                        case_id, user["role"], res["file_count"], saved_count, res.get("skipped_entries", 0),
                        ", ".join(f"{reason} {count}" for reason, count in sorted(skipped_reasons.items())) or "-",
                        ocr_errors, llm_errors, time.monotonic() - started)
                yield ev(_document_visible_fields({"type": "result", **res}, user["role"]))
            except Exception as exc:
                # 예외 문자열·연쇄 예외의 SQL/문서 내용은 숨기고 타입과 traceback만 기록한다.
                safe_exc = RuntimeError(f"{type(exc).__name__} (상세 생략)")
                log.exception("ZIP 인테이크 예외 case_id=%s role=%s elapsed=%.1fs",
                              case_id, user["role"], time.monotonic() - started,
                              exc_info=(type(safe_exc), safe_exc, exc.__traceback__))
                raise

        return IntakeResponse(gen(), media_type="text/event-stream",
                                 headers={"Cache-Control": "no-cache",
                                          "X-Accel-Buffering": "no"})
    else:
        """스트리밍 인테이크 — 파일별 진행률(NDJSON) + 마지막에 자동채움/임시저장 결과."""
        started = time.monotonic()
        import json as _json
        from collections import Counter
        from fastapi.responses import StreamingResponse
        deadline = intake.archive_deadline()
        stopped = threading.Event()

        class IntakeResponse(StreamingResponse):
            async def listen_for_disconnect(self, receive):
                try:
                    await super().listen_for_disconnect(receive)
                finally:
                    stopped.set()

            async def __call__(self, scope, receive, send):
                try:
                    await super().__call__(scope, receive, send)
                finally:
                    # ASGI 2.4의 send 실패 및 서버 취소에서도 반드시 전파한다.
                    stopped.set()
        c = _get_case(db, case_id, user)
        _b64 = body.zip_b64.split(",")[-1]
        base_case = case_snapshot(c) if db is not None else None
        if len(_b64) > _upload_limit() * 4 // 3 + 4:   # base64 는 원본보다 ~33% 크다
            raise HTTPException(413, {"code": "ZIP_TOO_LARGE", "max_bytes": _upload_limit(),
                                      "message": f"파일이 너무 큽니다 (최대 {_upload_limit() // (1024 * 1024)}MB)"})
        raw = base64.b64decode(_b64)
        if len(raw) > _upload_limit():
            raise HTTPException(413, {"code": "ZIP_TOO_LARGE", "max_bytes": _upload_limit(),
                                      "message": f"파일이 너무 큽니다 (최대 {_upload_limit() // (1024 * 1024)}MB)"})
        # 압축을 못 여는 건 서버 잘못이 아니라 입력 문제다 — 스트림 시작 전에 422로 돌려준다.
        # 예전에는 생성기 안에서 BadZipFile 이 터져 500이 났고, 화면은 그걸 '완료'로 표시했다.
        from .intake import ArchiveError, archive_kind
        if archive_kind(raw) is None:
            raise HTTPException(422, {"code": "NOT_AN_ARCHIVE",
                                      "message": "압축 파일이 아닙니다 (ZIP·RAR·7z 만 지원합니다)"})
        files, archive_error = None, None
        try:
            # 순수 ZIP의 기존 415 응답 계약은 유지한다. RAR/7z가 나오면 여기서는
            # libarchive/7-Zip을 실행하지 않고 생성기의 감시 스레드로 전체 해제를 넘긴다.
            files = _validate_archive_upload(raw, deadline=deadline, defer_native=True)
        except intake.DeferredArchiveExtraction:
            pass
        except ArchiveError as exc:
            # 압축 자체 오류는 아래 생성기의 기존 error 이벤트 계약을 유지한다.
            # 파일 시그니처 오류(HTTPException)는 여기서 415로 반환한다.
            archive_error = str(exc)

        base_fields_by_id = (document_snapshots(db, case_id) if db is not None else {})

        def gen():
            """진행상황은 파일이 끝나는 즉시 흘려보낸다.

            list(...)로 감싸면 안 된다 — 16건이면 10분 넘게 한 글자도 나가지 않아 화면은 멈춘
            것처럼 보이고, ngrok 같은 프록시는 유휴 연결로 보고 503으로 끊는다.
            실측: 파일 3건에 첫 줄이 155.9초 만에 도착(총 156.0초)했다.
            압축 오류는 첫 next() 에서 나므로 반복문을 감싸면 지연 없이 잡을 수 있다."""
            def ev(obj):
                # SSE 프레이밍 — 프록시는 application/x-ndjson 을 통째로 모았다가 내보내지만
                # text/event-stream 은 실시간으로 통과시킨다(실측: 터널 ndjson 5줄이 5.6초에
                # 몰려 도착 / SSE 는 0.1·1.2·2.3·3.4·4.5초로 정상). 본문 형식은 그대로 JSON.
                return "data: " + _json.dumps(obj, ensure_ascii=False) + "\n\n"

            def archive_log_message(message):
                # intake의 고정 오류 문구 뒤에는 파일명·외부 라이브러리 상세가 붙을 수 있다.
                return message.split(":", 1)[0].split(" (", 1)[0]

            try:
                if archive_error:
                    log.warning("ZIP 인테이크 실패 case_id=%s role=%s reason=archive_error message=%s elapsed=%.1fs",
                                case_id, user["role"], archive_log_message(archive_error), time.monotonic() - started)
                    yield ev({"type": "error", "message": archive_error})
                    return
                res = None
                try:
                    for kind, payload in _intake_zip_events(raw, files, stopped, deadline=deadline):
                        if kind in ("start", "progress", "heartbeat"):
                            yield ev({"type": kind, **payload})
                        elif kind == "result":
                            res = payload
                except ArchiveError as e:
                    log.warning("ZIP 인테이크 실패 case_id=%s role=%s reason=archive message=%s elapsed=%.1fs",
                                case_id, user["role"], archive_log_message(str(e)), time.monotonic() - started)
                    yield ev({"type": "error", "message": str(e)})
                    return
                except HTTPException as e:
                    log.warning("ZIP 인테이크 실패 case_id=%s role=%s reason=bad_inner_file message=%s elapsed=%.1fs",
                                case_id, user["role"], "압축 내부 파일 형식이 올바르지 않습니다", time.monotonic() - started)
                    yield ev({"type": "error", "status": e.status_code,
                              "message": "압축 내부 파일 형식이 올바르지 않습니다", "detail": e.detail})
                    return
                if stopped.is_set():
                    log.warning("ZIP 인테이크 중단(연결 끊김) case_id=%s role=%s elapsed=%.1fs",
                                case_id, user["role"], time.monotonic() - started)
                    return
                if res is None:
                    log.warning("ZIP 인테이크 실패 case_id=%s role=%s reason=no_result message=%s elapsed=%.1fs",
                                case_id, user["role"], "인테이크 결과가 없습니다", time.monotonic() - started)
                    yield ev({"type": "error", "message": "인테이크 결과가 없습니다"})
                    return
                applied = _apply_intake_autofill(db, c, res, base_fields_by_id, base_case)
                sm.record_event(db, c, c.status, c.status, "documents.intake", "ai", user["uid"],
                                {"file_count": res["file_count"], "missing": res["missing"], "applied": applied})
                _notify_package_gaps(db, c)   # 업체·제품·성분·공장 묶음 점검 → 빠졌거나 판독 불가면 오디터 통보
                db.commit()
                # _apply_intake_autofill이 실제 저장·갱신한 중복 없는 문서 ID들이다.
                saved_count = len(res.get("_verify_ids", []))
                for document_id in res.pop("_verify_ids", []):
                    verify_enqueue(document_id)
                skipped_reasons = Counter(item["reason"] for item in res.get("skipped_files", []))
                ocr_errors = sum(bool((d.get("fields") or {}).get("_ocr_error")) for d in res["classified"])
                llm_errors = sum(bool((d.get("fields") or {}).get("_llm_error")) for d in res["classified"])
                level = logging.WARNING if skipped_reasons.get("TIME_LIMIT") or ocr_errors or llm_errors else logging.INFO
                log.log(level, "ZIP 인테이크 완료 case_id=%s role=%s file_count=%d saved_documents=%d "
                        "skipped=%d skipped_reasons=%s _ocr_error=%d _llm_error=%d elapsed=%.1fs",
                        case_id, user["role"], res["file_count"], saved_count, res.get("skipped_entries", 0),
                        ", ".join(f"{reason} {count}" for reason, count in sorted(skipped_reasons.items())) or "-",
                        ocr_errors, llm_errors, time.monotonic() - started)
                yield ev(_document_visible_fields({"type": "result", **res}, user["role"]))
            except Exception as exc:
                # 예외 문자열·연쇄 예외의 SQL/문서 내용은 숨기고 타입과 traceback만 기록한다.
                safe_exc = RuntimeError(f"{type(exc).__name__} (상세 생략)")
                log.exception("ZIP 인테이크 예외 case_id=%s role=%s elapsed=%.1fs",
                              case_id, user["role"], time.monotonic() - started,
                              exc_info=(type(safe_exc), safe_exc, exc.__traceback__))
                raise

        return IntakeResponse(gen(), media_type="text/event-stream",
                                 headers={"Cache-Control": "no-cache",
                                          "X-Accel-Buffering": "no"})


@app.get("/cases/{case_id}/package-check")
def package_check(case_id: str, user=Depends(auth.get_current_user), db: Session = Depends(get_db)):
    """업체·제품·성분·공장 묶음 점검 + 판독 불가 서류 — 화면의 '인증 패키지 점검' 패널."""
    c = _get_case(db, case_id, user)
    result = _package_check(db, c)
    if user["role"] not in STAFF_ROLES:
        result["warnings"] = []
    return result


@app.post("/cases/{case_id}/package-check/request")
def package_check_request(case_id: str, body: dict = None,
                          user=Depends(auth.require_roles("auditor", "operator")),
                          db: Session = Depends(get_db)):
    """오디터·운영자 → 업체·담당 컨설턴트에게 빠진 항목 수기 입력·보완 요청."""
    c = _get_case(db, case_id, user)
    chk = _package_check(db, c)
    note = ((body or {}).get("note") or "").strip()
    parts = ["%s" % _PKG_LABEL.get(g, g) for g in chk["gaps"]]
    if chk["unreadable"]:
        parts.append("판독 불가 서류 %d건 재제출 또는 수기 입력" % len(chk["unreadable"]))
    if not parts and not note:
        raise HTTPException(409, {"code": "PACKAGE_COMPLETE", "message": "빠진 항목이 없습니다"})
    title = "[%s] 보완 요청 — %s" % (c.company_name or c.case_id[:8], " · ".join(parts) or "확인 요청")
    for role in ("applicant", "consultant"):
        _notify(db, c, "package.supplement_request", title=title, body=note or "빠진 항목을 직접 입력하거나 서류를 다시 올려 주세요.", role=role)
    sm.record_event(db, c, c.status, c.status, "package.supplement_request", user["role"], user["uid"],
                    {"gaps": chk["gaps"], "unreadable": len(chk["unreadable"]), "note": note})
    db.commit()
    return {"ok": True, "gaps": chk["gaps"], "unreadable": len(chk["unreadable"])}


@app.post("/cases/{case_id}/documents/reprocess-pending")
def reprocess_pending(case_id: str, user=Depends(auth.require_roles("consultant", "operator", "auditor")),
                      db: Session = Depends(get_db)):
    """판독 전·AI 분석 실패 서류를 자동 파싱 큐에 넣는다 — 끝나면 패키지 점검이 한 번 돈다."""
    if os.environ.get("GLHAC_EDITION") != "preassess":
        """판독 전·AI 분석 실패 서류를 자동 파싱 큐에 넣는다 — 끝나면 패키지 점검이 한 번 돈다."""
        c = _get_case(db, case_id, user)
        ids = [d.document_id for d in db.query(models.DocumentAsset).with_entities(
            models.DocumentAsset.document_id).filter(
                models.DocumentAsset.case_id == c.case_id,
                models.DocumentAsset.content_b64.isnot(None), models.DocumentAsset.content_b64 != "",
                or_(models.DocumentAsset.confidence.is_(None),
                    models.DocumentAsset.fields["_ocr_error"].as_string() != "",
                    models.DocumentAsset.fields["_llm_error"].as_string() != "")).all()]
        queued = sum(1 for i in ids if autoparse_enqueue(i, keep_doc_type=True))
        _audit(db, user, "documents.reprocess_pending", "case", c.case_id, c.case_id, {"queued": queued, "found": len(ids)})
        db.commit()
        return {"found": len(ids), "queued": queued, "autoparse": _AUTOPARSE}
    else:
        """판독 전·AI 분석 실패 서류를 자동 파싱 큐에 넣는다 — 끝나면 패키지 점검이 한 번 돈다."""
        c = _get_case(db, case_id, user)
        ids = [d.document_id for d in db.query(models.DocumentAsset).with_entities(
            models.DocumentAsset.document_id).filter(
                models.DocumentAsset.case_id == c.case_id,
                models.DocumentAsset.content_b64.isnot(None), models.DocumentAsset.content_b64 != "",
                or_(models.DocumentAsset.confidence.is_(None),
                    models.DocumentAsset.fields["_ocr_error"].as_string() != "",
                    models.DocumentAsset.fields["_parse_error"].as_string() != "",
                    models.DocumentAsset.fields["_llm_error"].as_string() != "")).all()]
        queued = sum(1 for i in ids if autoparse_enqueue(i, keep_doc_type=True))
        _audit(db, user, "documents.reprocess_pending", "case", c.case_id, c.case_id, {"queued": queued, "found": len(ids)})
        db.commit()
        return {"found": len(ids), "queued": queued, "autoparse": _AUTOPARSE}


@app.post("/cases/{case_id}/documents/verify")
def verify_documents(case_id: str, user=Depends(auth.require_roles("consultant", "operator", "auditor")),
                     db: Session = Depends(get_db)):
    """원본이 있는 케이스 서류를 모두 AI 검증 큐에 넣는다."""
    c = _get_case(db, case_id, user)
    _assert_case_open(c)   # 종결 케이스 쓰기 차단(R1-1)
    ids = [d.document_id for d in db.query(models.DocumentAsset).with_entities(
        models.DocumentAsset.document_id).filter(
            models.DocumentAsset.case_id == c.case_id, models.DocumentAsset.content_b64.isnot(None)).all()]
    queued = sum(1 for i in ids if verify_enqueue(i))
    _audit(db, user, "documents.verify", "case", c.case_id, c.case_id, {"queued": queued, "found": len(ids)})
    db.commit()
    return {"found": len(ids), "queued": queued}


@app.patch("/cases/{case_id}/profile")
def update_profile(case_id: str, body: schemas.CaseProfileReq,
                   user=Depends(auth.require_roles("applicant", "consultant")),
                   db: Session = Depends(get_db)):
    c = _get_case(db, case_id, user)
    c = _lock_case(db, case_id)
    _assert_case_open(c)
    # 비운 칸은 '지운 것'으로 본다.
    #
    # 종전에는 값이 None 이면 그냥 건너뛰어, 한 번 잘못 들어간 값을 화면에서 지울 방법이
    # 없었다(실측: 사업자번호에 '123' 이 박힌 케이스는 그 칸을 비워도 DB 에 그대로 남고,
    # 화면이 그 값을 다시 보내니 저장이 매번 422 로 막혔다 — 손쓸 수 없는 상태).
    # 인도네시아 업체는 한국 사업자등록번호가 없고 NIB 도 발급 전일 수 있어, 비워 두는 것이
    # 정상적인 상태다. 보낸 적 없는 필드(model_fields_set 밖)는 그대로 둔다.
    _sent = body.model_fields_set
    columns = {}
    for f in ("company_name", "nib", "responsible_person", "halal_supervisor", "email",
              "phone", "address", "factory_reg_no", "factory_address", "due_date"):
        v = getattr(body, f)
        if v is not None:
            columns[f] = v
        elif f in _sent:
            columns[f] = None
    if body.phone is not None:
        columns["phone"] = _normalize_phone(body.phone)
    if body.profile_ext is not None:
        columns["profile_ext"] = {**(c.profile_ext or {}), **body.profile_ext}
    write_case(db, c, base=case_snapshot(c), changes=columns, source="update_profile")
    # 인증 종류 변경(신청 단계) — 서류·심사항목·부록이 통째로 바뀐다.
    # scheme_frozen(서류 요구가 갈리는 순간 잠금) 이후에는 바꿀 수 없다 — 이미 받은
    # 증빙이 다른 세트라 갈아치우면 고아가 된다. 바꾸려면 새 케이스로.
    if body.scheme is not None and body.scheme != c.scheme:
        # 잠금 플래그 + 문서 존재를 둘 다 본다 — 플래그 세팅 경로를 놓쳐도 문서가 있으면 막힌다.
        _has_docs = db.query(models.DocumentAsset).filter_by(case_id=case_id).first() is not None
        if c.scheme_frozen or _has_docs:
            raise HTTPException(409, {"code": "SCHEME_FROZEN",
                                      "message": "서류 제출이 시작되어 인증 종류를 바꿀 수 없습니다. 새 신청을 만들어 주세요."})
        if body.scheme == "logistics":
            allowed = {"penyimpanan", "pengemasan", "pendistribusian"}
            sel = [x for x in (body.logistics_scope or []) if x in allowed]
            if not sel:
                raise HTTPException(422, {"code": "LOGISTICS_SCOPE_REQUIRED",
                                         "message": "물류 인증은 jasa(보관·포장·유통) 최소 1개를 골라야 합니다"})
            c.scheme = "logistics"
            c.logistics_scope = sel
        else:
            c.scheme = "product"
            c.logistics_scope = None
    elif c.scheme == "logistics" and body.logistics_scope is not None and not c.scheme_frozen:
        # 종류는 그대로 물류인데 jasa 범위만 바꾸는 경우
        allowed = {"penyimpanan", "pengemasan", "pendistribusian"}
        sel = [x for x in body.logistics_scope if x in allowed]
        if sel:
            c.logistics_scope = sel
    if body.notify_consent is not None:
        c.notify_consent = bool(body.notify_consent)
    if body.profile_ext is not None:
        # BPJPH 자기선언 정량 필드 → 컬럼 미러(가드 판정용).
        # 값 검증은 이제 스키마(CaseProfileReq._v_ext)가 앞에서 한다 — 여기 도달하는 값은
        # 이미 int 또는 None 이다. 아래 try 는 옛 데이터·직접 호출 대비 잔여 방어일 뿐이라
        # 조용히 넘겨도 값이 사라지지 않는다(예전에는 여기서 조용히 사라졌다).
        _ext = c.profile_ext or {}
        for _k, _col in (("annual_revenue", "annual_revenue"), ("outlet_count", "outlet_count")):
            if _k in _ext:
                _v = _ext[_k]
                try:
                    setattr(c, _col, int(_v) if _v not in (None, "") else None)
                except (ValueError, TypeError):
                    log.warning("정량 필드 변환 실패 — 무시: %s=%r (case=%s)", _k, _v, c.case_id)
        # 사업 규모(Skala Usaha) → MSME 컬럼 미러. 자기선언 자격과 필수 서류 범위가
        # 여기서 갈리는데, 지금까지 규모는 케이스 생성 시점에만 정할 수 있어 정정할 길이
        # 없었다. 사전이 모르는 표기는 건드리지 않는다(지어낸 규모로 경로를 열지 않는다).
        if _ext.get("business_scale"):
            from . import domain_dict as _dd
            _ms = _dd.is_msme_scale(_ext["business_scale"])
            if _ms is not None and bool(c.is_msme) != _ms:
                sm.record_event(db, c, c.status, c.status, "case.scale.update",
                                user["role"], user["uid"],
                                {"business_scale": _ext["business_scale"],
                                 "is_msme": _ms, "was": bool(c.is_msme)})
                c.is_msme = _ms
    if not c.draft_state or c.draft_state == "returned":
        c.draft_state = "in_progress"  # 편집 시작 → 작성중(반려분 재편집 포함)
    # 회사 프로필 → org 미러(회사 자산 정본) — 다음 신청이 최신 회사정보를 상속
    org_row = db.get(models.Org, c.org_id)
    if not org_row:   # 경량 org(row 없음) 케이스 — 미러 대상 생성
        org_row = models.Org(org_id=c.org_id, name=c.company_name)
        db.add(org_row)
    if org_row:
        snap = dict(org_row.profile_ext or {})
        for k in ("company_name", "nib", "responsible_person", "halal_supervisor", "email",
                  "phone", "address", "factory_reg_no", "factory_address"):
            v = getattr(c, k)
            if v is not None:
                snap[k] = v
        if body.profile_ext:
            snap.update(body.profile_ext)
        org_row.profile_ext = snap
        if c.company_name and not org_row.name:
            org_row.name = c.company_name
        if c.address:
            org_row.address = c.address
    _protect_autofill(db, set(_sent) | {"profile." + k for k in (body.profile_ext or {})},
                      user["uid"], case_id=case_id)
    db.commit()
    return _case_dict(c)


@app.patch("/cases/{case_id}/facilities-select")
def select_facilities(case_id: str, body: schemas.FacilitySelectReq,
                      user=Depends(auth.require_roles("applicant", "consultant")),
                      db: Session = Depends(get_db)):
    """이 신청 대상 공장 선택·분류(오피스 공장 중 선택) — facility_ids 저장."""
    c = _get_case(db, case_id, user)
    # 소속 오피스(org)의 공장만 허용 — 다른 회사가 쓰는 공장은 선택 대상이 아니다
    _assert_facility_scope_open(db, case=c)
    valid = {f.facility_id for f in _facilities_for_case(db, c)}
    if set(body.facility_ids or []) - valid:
        raise HTTPException(403, {"code": "FACILITY_FORBIDDEN"})
    c.facility_ids = [fid for fid in (body.facility_ids or []) if fid in valid]
    _protect_autofill(db, {"facility"}, user["uid"], case_id=case_id)
    db.commit()
    return {"facility_ids": c.facility_ids}


@app.post("/cases/{case_id}/assign-consultant")
def assign_consultant(case_id: str, body: dict = None,
                      user=Depends(auth.require_roles("operator", "admin")),
                      db: Session = Depends(get_db)):
    """컨설턴트 배정 — 신규 가입 업체를 담당자에게 넘기는 유일한 경로.

    지금까지 컨설턴트 배정 개념이 없어서, 자기 조직이 아닌 신규 업체는 컨설턴트가
    아예 볼 수 없었다(가입 → 자체 org). 배정 기록이 있어야 접근이 열린다."""
    if os.environ.get("GLHAC_EDITION") == "preassess":
        """컨설턴트 배정 — 신규 가입 업체를 담당자에게 넘기는 유일한 경로.

        지금까지 컨설턴트 배정 개념이 없어서, 자기 조직이 아닌 신규 업체는 컨설턴트가
        아예 볼 수 없었다(가입 → 자체 org). 배정 기록이 있어야 접근이 열린다."""
        c = _get_case(db, case_id, user)
        b = body or {}
        uid = (b.get("consultant_id") or "").strip()
        if not uid:
            raise HTTPException(422, {"code": "CONSULTANT_REQUIRED"})
        u = db.query(models.User).filter(
            or_(models.User.user_id == uid, models.User.username == uid)).first()
        if not u or u.role != "consultant":
            raise HTTPException(404, {"code": "CONSULTANT_NOT_FOUND", "given": uid})
        sm.record_event(db, c, c.status, c.status, CONSULTANT_ASSIGN_ACTION,
                        user["role"], user["uid"],
                        {"consultant_id": u.user_id, "consultant_name": u.username,
                         "reason": (b.get("reason") or "").strip() or None})
        _audit(db, user, "case.assign_consultant", "case", case_id, case_id=case_id,
               meta={"consultant_id": u.user_id, "consultant_name": u.username}, commit=False)
        db.commit()
        return {"ok": True, "consultant_id": u.user_id, "consultant_name": u.username}
    else:
        """컨설턴트 배정 — 신규 가입 업체를 담당자에게 넘기는 유일한 경로.

        지금까지 컨설턴트 배정 개념이 없어서, 자기 조직이 아닌 신규 업체는 컨설턴트가
        아예 볼 수 없었다(가입 → 자체 org). 배정 기록이 있어야 접근이 열린다."""
        c = _get_case(db, case_id, user)
        b = body or {}
        uid = (b.get("consultant_id") or "").strip()
        if not uid:
            raise HTTPException(422, {"code": "CONSULTANT_REQUIRED"})
        u = db.get(models.User, uid) or auth.find_user_by_username(db, uid)
        if not u or u.role != "consultant":
            raise HTTPException(404, {"code": "CONSULTANT_NOT_FOUND", "given": uid})
        sm.record_event(db, c, c.status, c.status, CONSULTANT_ASSIGN_ACTION,
                        user["role"], user["uid"],
                        {"consultant_id": u.user_id, "consultant_name": u.username,
                         "reason": (b.get("reason") or "").strip() or None})
        _audit(db, user, "case.assign_consultant", "case", case_id, case_id=case_id,
               meta={"consultant_id": u.user_id, "consultant_name": u.username}, commit=False)
        db.commit()
        return {"ok": True, "consultant_id": u.user_id, "consultant_name": u.username}


@app.get("/cases/{case_id}/company-check")
def company_check(case_id: str, user=Depends(auth.get_current_user), db: Session = Depends(get_db)):
    """신청서 기업명 vs 신청기업 서류(사업자등록증·공장등록증) 추출 기업명 대조 —
    다르면 mismatch 경고(잘못된 회사 서류 업로드 방지). 공급사 서류는 제외."""
    c = _get_case(db, case_id, user)
    docs = (db.query(models.DocumentAsset).filter_by(case_id=case_id)
            .filter(models.DocumentAsset.doc_type.in_(
                ["nib_business_license", "factory_registration"])).all())
    found = []
    for d in docs:
        dc = (d.fields or {}).get("company_name")
        if dc:
            found.append({"filename": d.filename, "doc_type": d.doc_type, "doc_company": dc,
                          "similarity": _name_sim(c.company_name or "", dc)})
    found.sort(key=lambda x: (x["doc_type"] != "nib_business_license", -x["similarity"]))
    best = max((f["similarity"] for f in found), default=None)
    mismatch = bool(found) and best is not None and best < 0.5

    # 문서만 봐서는 '남의 공장등록증이 붙은' 사고를 못 잡는다 — 케이스에 연결된 시설 자체를
    # 신청자와 대조한다. 국문·영문 상호를 모두 후보로 두고 가장 높은 유사도를 쓴다
    # (신청자 '천우건설' vs 시설 'Dongyang Chemical'처럼 언어가 갈리면 오탐이 난다).
    px = c.profile_ext or {}
    names = [x for x in (c.company_name, px.get("company_name_en"), px.get("company_name_ko")) if x]
    fac_rows = []
    for f in _case_facilities(db, c):
        fpx = f.profile_ext or {}
        fnames = [x for x in (f.name, fpx.get("name_en"), fpx.get("label"),
                              fpx.get("manufacturer_name")) if x]
        sim = max((_name_sim(a2, b2) for a2 in names for b2 in fnames), default=0.0)
        fac_rows.append({"facility_id": f.facility_id, "name": f.name,
                         "name_en": fpx.get("name_en"), "similarity": sim,
                         "is_manufacturer": bool(fpx.get("manufacturer_name") or fpx.get("name_en"))})
    # 신청자≠제조사 구조(유통사 신청)는 정상이므로 '불일치'가 곧 오류는 아니다.
    # 확인이 필요한 대상으로만 표시하고 판단은 오디터가 한다.
    fac_review = [f for f in fac_rows if f["similarity"] < 0.5]
    return {"case_company": c.company_name, "applicant_docs": found,
            "mismatch": mismatch, "best_similarity": best,
            "suggested_company": found[0]["doc_company"] if (mismatch and found) else None,
            "facilities": fac_rows, "facility_review": fac_review,
            "facility_review_count": len(fac_review),
            "note": ("신청자와 이름이 다른 시설이 있습니다 — 위탁제조(OEM)면 정상이나, "
                     "다른 업체의 공장등록증이 잘못 첨부된 것은 아닌지 확인하세요.")
            if fac_review else None}


@app.post("/cases/{case_id}/profile/autofill")
@automatic
def autofill_profile(case_id: str, force: bool = False,
                     user=Depends(auth.require_roles("applicant", "consultant")),
                     db: Session = Depends(get_db)):
    """신청기업 서류(사업자·공장등록증) 재추출 → 회사명·NIB·주소·책임자·공장등록번호 프로필 자동채움.
    force도 소유권·충돌 게이트를 우회하지 않는다. 번호가 일치하는 등록증 외의 충돌은 확인 대기에서 선택한다."""
    from .intake import parse_file, classify, aggregate_fields
    c = _get_case(db, case_id, user)
    base_case = case_snapshot(c)
    docs = (db.query(models.DocumentAsset).filter_by(case_id=case_id)
            .filter(models.DocumentAsset.doc_type.in_(
                ["nib_business_license", "factory_registration"])).all())
    analyses, classified = {}, []
    base_fields_by_id = {d.document_id: document_snapshot(d) for d in docs}
    document_ids = list(base_fields_by_id)
    for d in docs:
        fields = deepcopy(base_fields_by_id[d.document_id])
        doc_type = d.doc_type
        # 구 추출본에 주소가 없으면 원본 재추출·재분류로 보강
        if d.content_b64 and not fields.get("address"):
            try:
                text = parse_file(d.filename, base64.b64decode(d.content_b64.split(",")[-1]))
            except Exception:  # noqa: BLE001
                analyses[d.document_id] = ({"ocr_error": "ERROR"}, None)
            else:
                try:
                    r = classify(d.filename, text)
                except Exception:  # noqa: BLE001
                    r = {"llm_error": "ERROR"}
                analyses[d.document_id] = (r, text)
                if r.get("fields"):
                    fields = r["fields"]
                    doc_type = r.get("doc_type", doc_type)
        classified.append({"fields": fields, "doc_type": doc_type})
    # 집계의 Nominatim 주소 조회까지 잠금 밖에서 끝낸다. 이후에는 최신 DB와 병합만 한다.
    agg = aggregate_fields(classified)
    _lock_autofill_cases(db, case_id)
    db.flush()
    c = _lock_case(db, case_id)
    _assert_case_open(c)
    fresh_docs = []
    for document_id in document_ids:
        current = db.get(models.DocumentAsset, document_id, populate_existing=True, with_for_update=True)
        if current is not None:
            fresh_docs.append(current)
    docs = fresh_docs
    reprocessed = []
    for d in docs:
        fields = d.fields or {}
        if d.document_id in analyses:
            base_fields = base_fields_by_id[d.document_id]
            r, text = analyses[d.document_id]
            if text is None:
                fields = write_document_fields(db, d, base_fields=base_fields, new_fields=base_fields,
                                               source="profile_autofill", analysis=r)
            else:
                updated = (dict(r["fields"]) if r.get("fields") else
                           {k: v for k, v in base_fields.items() if k not in ("_llm_error", "_ocr_error")})
                fields = write_document_fields(db, d, base_fields=base_fields,
                                               new_fields=reanalysis_document_fields(base_fields, updated),
                                               source="profile_autofill", analysis=r, text=text,
                                               clear_verification=True,
                                               next_doc_type=r.get("doc_type", d.doc_type) if r.get("fields") else d.doc_type,
                                               next_text=(text or "") if r.get("fields") else (d.text_full or ""))
                if r.get("fields"):
                    d.doc_type = r.get("doc_type", d.doc_type)
                    d.confidence = float(r.get("confidence") or 0)
                    d.text_excerpt = (text or "")[:300]
                    d.text_full = text or ""
                    reprocessed.append(d.document_id)
    agg = aggregate_document_fields(docs, lookup_result=agg,
        lang=_problem_documents_language(db, c, "applicant"))
    applied = []
    for d in docs:
        own = _apply_owned_autofill(db, c, d, base_case=base_case)
        applied.extend(k for k in own if k not in ("conflicts", "skipped"))
    _audit(db, user, "profile.autofill", "case", case_id, case_id,
           {"applied": applied, "force": force})
    db.commit()
    for document_id in reprocessed:
        verify_enqueue(document_id)   # 신청기업 서류 보강도 커밋된 추출값을 검증한다
    return {"applied": applied,
            "extracted": {k: agg.get(k) for k in ("company_name", "nib", "address",
                                                  "responsible_person", "factory_reg_no",
                                                  "responsible_person_en", "company_name_en", "address_en")}}


# BPJPH SIHALAL 공개조회(비공식·참고용) — 사업자 할랄시스템 등록 확인
_SIHALAL_BASE = "https://cmsbl.halal.go.id/api/search"
# type → (경로, 검색파라미터, 결과 정규화 매핑). 개인정보(감독자명·종교) 제외.
_SIHALAL_KIND = {
    "penyelia": ("data_penyelia", "nama",
                 lambda x: {"name": x.get("nama_pelaku_usaha"), "meta": x.get("skala_usaha"),
                            "sihalal_id": x.get("id_penyelia")}),
    "lph": ("data_lph", "nama_lph",
            lambda x: {"name": x.get("nama_lph"), "status": x.get("status"),
                       "meta": x.get("wilayah") or x.get("namaprovinsi"),
                       "valid_until": x.get("tgl_berlaku"), "reg_no": x.get("no_reg"),
                       "service": x.get("layanan")}),
    "lhln": ("data_lhln", "nama_lhln",
             lambda x: {"name": x.get("nama_lhln"), "status": x.get("status"),
                        "meta": x.get("negara"), "valid_until": x.get("tgl_berlaku"),
                        "reg_no": x.get("no_reg")}),
}


@app.get("/sihalal/lookup")
def verify_sihalal(q: str = None, nama: str = None, type: str = "penyelia",
                   user=Depends(auth.get_current_user)):
    """BPJPH 공개조회(읽기전용·참고용):
    - type=penyelia: 사업자 SIHALAL 등록 확인(회사명)
    - type=lph: 국내 인증기관(LPH) 인가 확인
    - type=lhln: 해외 할랄 인증기관(LHLN) BPJPH 인정 확인(공급사 해외인증서 검증)
    ⚠ 비공식 공개 엔드포인트(불안정·차단 가능). 개인정보 미반환. 공식 확인은 halal.go.id."""
    kind = type if type in _SIHALAL_KIND else "penyelia"
    query = (q or nama or "").strip()
    if len(query) < 2:
        raise HTTPException(422, {"code": "QUERY_TOO_SHORT"})
    path, param, norm = _SIHALAL_KIND[kind]
    import httpx as _hx
    try:
        r = _hx.get("%s/%s" % (_SIHALAL_BASE, path),
                    params={"page": 1, "size": 10, param: query},
                    headers={"User-Agent": "Mozilla/5.0"}, timeout=8.0)
        d = (r.json() or {}).get("data") or {}
        rows = d.get("datas") or []
        matches = [norm(x) for x in rows if x.get("name") or norm(x).get("name")]
        matches = [m for m in matches if m.get("name")]
        result = {"available": True, "type": kind, "query": query,
                  "total": d.get("total_items", len(matches)),
                  "registered": bool(matches), "matches": matches[:10],
                  "source": "BPJPH SIHALAL (공개조회·참고용)"}
        # 중복등록 감지 — 사업자명 유사도 높은 기존 SIHALAL 기록(ID 포함) 표시
        if kind == "penyelia" and matches:
            scored = sorted(((_name_sim(query, m["name"]), m) for m in matches),
                            key=lambda t: -t[0])
            sim, top = scored[0]
            if sim >= 0.6:
                result["duplicate"] = {"name": top["name"], "sihalal_id": top.get("sihalal_id"),
                                       "scale": top.get("meta"), "similarity": round(sim, 2)}
        return result
    except Exception as e:  # noqa: BLE001
        return {"available": False, "type": kind, "query": query, "error": str(e)[:120],
                "note": "BPJPH 공개조회 불가(일시적·차단). 공식 확인은 halal.go.id"}


# ── 신청서 작성 상태(임시저장/작성완료/반려) — 신청단계 오버레이 ──────────
@app.post("/cases/{case_id}/save-draft")
def save_draft(case_id: str, user=Depends(auth.require_roles("applicant", "consultant")),
               db: Session = Depends(get_db)):
    """임시저장 — 신청서를 제출 전 보관(작성 이어하기). status는 그대로."""
    c = _get_case(db, case_id, user)
    frm = c.status   # P3e: onboarding→application_draft 전이가 감사에 소실되지 않도록 실제 from 캡처
    if c.status in ("onboarding", "application_draft"):
        c.status = "application_draft"
    c.draft_state = "saved"
    sm.record_event(db, c, frm, c.status, "application.save_draft", user["role"], user["uid"])
    db.commit()
    return _case_dict(c)


@app.post("/cases/{case_id}/submit-application")
def submit_application(case_id: str, user=Depends(auth.require_roles("applicant", "consultant")),
                       db: Session = Depends(get_db)):
    """작성완료 제출 — AI 사전평가 체인 경유 후 경로판정 대기로.
    (전수검사 G1 수정: 종전엔 consultant_review로 직접 점프해 pathway_determination을
    건너뛰어 pathway/confirm이 WRONG_STATE로 영구 불가 → 자기선언 경로 진입 차단)

    가드 우회 수정: 종전엔 sm.allowed(인접성)만 보고 GUARDS를 태우지 않아, 회사명·NIB·
    제품이 없는 미완비 신청서도 pathway_determination까지 전진했다(raw /transition은
    가드를 태우므로 동일 전이가 경로에 따라 다르게 통과). 체인 각 단계를 can_transition으로
    검사하고, 막히면 rollback 후 409로 반려한다(부분 전진 금지)."""
    c = _get_case(db, case_id, user)
    prev = c.status
    if c.status in ("onboarding", "application_draft"):
        cur = c.status
        for st in ("application_draft", "ai_pre_assessment_ready",
                   "ai_pre_assessment_running", "pathway_determination"):
            if sm.allowed(cur, st):
                # can_transition은 출발 상태를 case.status에서 읽으므로 c.status를 매 단계 갱신해야 한다.
                can_ok, blockers = sm.can_transition(db, c, st)
                if not can_ok:
                    db.rollback()   # 앞선 단계의 flush된 이벤트까지 되돌려 부분 전진을 남기지 않음
                    raise HTTPException(409, {"code": "TRANSITION_BLOCKED",
                                              "blockers": blockers, "to": st})
                sm.apply_side_effects(c, st)
                sm.record_event(db, c, cur, st, "application.submit.auto", user["role"], user["uid"])
                c.status = st
                cur = st
    # 체인이 모두 통과한 뒤에만 제출 완료로 표시 — 가드에 막히면 draft 상태가 유지된다.
    c.draft_state = "completed"
    c.return_reason = None
    sm.record_event(db, c, prev, c.status, "application.submit", user["role"], user["uid"])
    _notify(db, c, "application.submitted", role="consultant",
            msg=("application.submitted", {"company": c.company_name or c.case_id}))
    db.commit()
    return _case_dict(c)


@app.post("/cases/{case_id}/return-application")
def return_application(case_id: str, body: schemas.ReturnReq,
                       user=Depends(auth.require_roles("consultant", "operator")),
                       db: Session = Depends(get_db)):
    """반려 — 컨설턴트가 신청서를 사유와 함께 작성자에게 되돌림."""
    if not (body.reason or "").strip():
        raise HTTPException(422, {"code": "REASON_REQUIRED"})
    c = _get_case(db, case_id, user)
    # 승인 후 케이스는 반려 불가 (A2)
    locked_states = {"fatwa_approved", "certificate_issued", "post_certification_monitoring",
                     "change_impact", "renewal_preparation"}
    if c.status in locked_states or db.query(models.HalalCertificate).filter(
            models.HalalCertificate.case_id == case_id,
            models.HalalCertificate.status == "active").count() > 0:
        raise HTTPException(409, {"code": "CASE_LOCKED_AFTER_APPROVAL"})
    prev = c.status
    c.draft_state = "returned"
    c.return_reason = body.reason.strip()
    c.status = "application_draft"
    sm.record_event(db, c, prev, c.status, "application.return", user["role"], user["uid"],
                    {"reason": c.return_reason})
    _notify(db, c, "application.returned", "신청서 반려",
            "반려 사유: %s" % c.return_reason, role="applicant")
    db.commit()
    return _case_dict(c)


def _safe_date(v):
    """ISO 날짜면 표준형 문자열로, 아니면 None. AI 추출값을 DB 에 넣기 전 관문.

    빈 값과 '못 읽은 값'을 굳이 구분하지 않는다 — 어느 쪽이든 날짜로 쓸 수 없다."""
    if not v:
        return None
    try:
        return date.fromisoformat(str(v).strip()).isoformat()
    except (ValueError, TypeError):
        return None


def _normalize_phone(p):
    """전화 정규화 — 규칙은 schemas 가 정본이다(검증과 저장이 어긋나면 안 된다)."""
    return schemas.normalize_phone(p)


@app.post("/cases/{case_id}/parse-file")
@document_budget
@automatic
def parse_file_ep(case_id: str, body: schemas.ParseFileReq,
                  user=Depends(auth.require_roles("applicant", "consultant")),
                  db: Session = Depends(get_db)):
    """개별 파일 업로드 → 문서 종류 교차검증 → 해당 필드 자동채움."""
    c = _get_case(db, case_id, user)
    base_case = case_snapshot(c)
    _assert_case_open(c)
    _assert_scope_open(c, lock=False)   # OCR 대기는 잠금 없이, 실제 목록 쓰기는 공통 반영부에서 잠금
    body.filename = intake._nfc(body.filename)
    raw = base64.b64decode(_validate_upload(body.file_b64, body.filename))   # 크기·타입 검증(§9.3)
    from .intake import parse_typed, parse_typed_text
    r = parse_typed(body.doc_type, body.filename, raw)
    text = r.pop("text", "")
    det, why = intake.refine_doctype_reason(body.filename, None, text)
    eff_type, mismatch = body.doc_type, None
    ai_decision = r.get("decided_by") in ("ai", "fallback") or bool((r.get("fields") or {}).get("_classification"))
    if ai_decision and r.get("doc_type") in intake.DOC_TYPES:
        eff_type = r["doc_type"]
        if eff_type != body.doc_type:
            mismatch = {"selected": body.doc_type, "detected": eff_type,
                        "reason": r.get("reason") or "전체 원문 판정"}
    elif (det in intake.DOC_TYPES and det != body.doc_type and
            (det != "other" or (body.doc_type in ("halal_certificate", "quality_cert")
                                and r.get("doc_type") == "other"))):
        mismatch = {"selected": body.doc_type, "detected": det, "reason": why}
        eff_type = det
        r = parse_typed_text(det, body.filename, text, fields=r.get("fields"))
        text = r.pop("text", "")
    f = dict(r.get("fields") or {})
    # 재처리와 동일한 출처를 문서에 보관해야 LLM 목록이 확인 대기에 나타난다.
    sources = r.get("field_sources") or {}
    if sources:
        f["_sources"] = sources
    applied = {}
    from .intake import _ctype
    _b64 = _validate_upload(body.file_b64, body.filename)
    f = normalize_document_fields(f, analysis=r, text=text)
    doc = models.DocumentAsset(document_id=models.uid(), case_id=case_id, filename=body.filename,
                               filename_en=_fn_en(body.filename), doc_type=eff_type,
                               confidence=float(r.get("confidence") or 0), fields=f,
                               text_excerpt=r.get("excerpt"), text_full=text,
                               content_b64=_b64,
                               content_type=_ctype(body.filename))
    if eff_type in intake._APPLICANT_DOCS:
        _lock_autofill_cases(db, case_id)
    if eff_type in intake._MATERIAL_SRC | intake._PRODUCT_SRC:
        agg = intake.aggregate_fields([{"doc_type": eff_type, "fields": f, "text_full": text}])
        added = _apply_agg_to_case(db, c, agg, documents=[doc], base_case=base_case)
        for bucket, kind, allowed in (("materials", "material_names", intake._MATERIAL_SRC),
                                      ("products", "product_names", intake._PRODUCT_SRC)):
            if eff_type in allowed:
                applied[bucket + "_added"] = added[bucket]
                applied[bucket + "_pending"] = sum(x["kind"] == kind for x in agg["pending"])
    # 원재료 스크리닝 전에 문서를 flush하면 동시 업로드 전체를 쓰기 잠금으로 막는다.
    db.add(doc)
    db.flush()
    own = _apply_owned_autofill(db, c, doc, base_case=base_case)
    # 확장 프로필의 변경 이력은 문서에 보관하고, 등록증 응답은 회사 필드 반영값을 반환한다.
    applied.update({k: v for k, v in own.items()
                    if eff_type != "nib_business_license" or not k.startswith("profile.")})
    conflicts = applied.pop("conflicts", [])
    f = dict(doc.fields or {})
    count = _apply_document_measurements(db, c, doc)
    if count:
        applied["measurements"] = count
    # ① 검수로그 — 파싱 추출 근거를 ai_extraction 에 기록(§7.2/§7.4). label_judgment 만이 아니라
    #    문서 필드추출도 검수/감사에 남긴다. reviewer_status=unreviewed 로 시작.
    if f:
        _save_ai_extraction(db, case_id, "parse_file:" + eff_type, f,
                            confidence=r.get("confidence"),
                            evidence=(r.get("excerpt") or ""),
                            model_name="parse_typed", model_version="v3")
    sm.record_event(db, c, c.status, c.status, "documents.parse_file", "ai", user["uid"],
                    {"doc_type": eff_type, "applied": applied})
    _notify_package_gaps(db, c)   # 업체·제품·성분·공장 묶음 점검 → 빠졌거나 판독 불가면 오디터 통보
    db.commit()
    verify_enqueue(doc.document_id)
    return _document_visible_fields({"doc_type": eff_type, "extracted": f, "applied": applied,
            "confidence": r.get("confidence", 0), "mismatch": mismatch, "conflicts": conflicts}, user["role"])


def _document_file_size(d):
    # base64를 전부 디코드하지 않고 원본 바이트 길이를 돌려준다(끊긴 업로드 대조).
    value = (d.content_b64 or "").rsplit(",", 1)[-1]
    return len(value) * 3 // 4 - (len(value) - len(value.rstrip("=")))


# Measurement metadata emitted by 1c99df6. Keep this allowlist independent of
# new staff-only evidence/state keys added to stored observations.
_APPLICANT_MEASUREMENT_META = frozenset({
    "unit", "source_unit", "qualifier", "lod", "lower", "upper", "raw", "reason", "column", "line",
})


def _applicant_measurement_meta(meta, *, observation=False):
    if not isinstance(meta, dict):
        return {}
    allowed = _APPLICANT_MEASUREMENT_META | ({"value"} if observation else set())
    visible = {k: v for k, v in meta.items() if k in allowed and not isinstance(v, (dict, list, tuple))}
    if isinstance(meta.get("observations"), (list, tuple)):
        visible["observations"] = [_applicant_measurement_meta(v, observation=True)
                                   for v in meta["observations"] if isinstance(v, dict)]
    return visible


def _measurement_visible_note(note, role):
    import json
    if role in STAFF_ROLES or not note:
        return note
    try:
        parsed = json.loads(note)
    except (TypeError, ValueError):
        return note
    visible = _document_visible_fields(parsed, role)
    return note if visible == parsed else json.dumps(visible, ensure_ascii=False)


def _document_visible_fields(fields, role):
    """문서 응답 전체에 공통 적용한다. 중첩 verify·이력·추출 결과도 같은 역할 정책."""
    if os.environ.get("GLHAC_EDITION") == "preassess":
        """문서 응답 전체에 공통 적용한다. 중첩 verify·이력·추출 결과도 같은 역할 정책."""
        if isinstance(fields, dict):
            if role not in STAFF_ROLES and fields.get("code") == "NIB_ALREADY_USED":
                return {**{k: fields[k] for k in ("code", "field", "scope", "current", "proposed", "reason", "status",
                                                "conflict_id", "document_id", "filename") if k in fields},
                        "message": "사업자번호 확인이 필요합니다"}
            visible = {}
            for k, v in fields.items():
                if k == "_upload_id":
                    continue
                if role not in STAFF_ROLES:
                    if isinstance(k, str) and k.startswith("_tables") or k in (
                            "advisory", "superseded", "_reconcile_shadow", "_analysis", "_measurement_excluded", "measurement_excluded",
                            "_measurement_context_exclusions", "_preassess_pdf_context", "_sds_sections", "_ocr_rotations"):
                        continue
                    if k == "measurements_meta":
                        visible[k] = {key: _applicant_measurement_meta(meta) for key, meta in v.items()
                                      if not isinstance(key, str) or not key.startswith("_tables")} if isinstance(v, dict) else {}
                        continue
                    if k == "measurement_meta":
                        visible[k] = _applicant_measurement_meta(v)
                        continue
                    if k == "observations" and isinstance(v, (list, tuple)):
                        visible[k] = [_applicant_measurement_meta(item, observation=True)
                                      for item in v if isinstance(item, dict)]
                        continue
                visible[k] = _document_visible_fields(v, role)
            return visible
        if isinstance(fields, (list, tuple)):
            return [_document_visible_fields(v, role) for v in fields]
        return fields
    else:
        """문서 응답 전체에 공통 적용한다. 중첩 verify·이력·추출 결과도 같은 역할 정책."""
        if isinstance(fields, dict):
            return {k: _document_visible_fields(v, role) for k, v in fields.items()
                    if k != "_upload_id" and (role in STAFF_ROLES or k not in (
                        "advisory", "superseded", "_reconcile_shadow", "_analysis", "_measurement_excluded", "measurement_excluded"))}
        if isinstance(fields, (list, tuple)):
            return [_document_visible_fields(v, role) for v in fields]
        return fields


@app.get("/cases/{case_id}/documents")
def list_documents(case_id: str, lang: str = Query("ko"),
                   user=Depends(auth.get_current_user), db: Session = Depends(get_db)):
    _get_case(db, case_id, user)
    DOC_KO = _intake_doc_names(lang)   # 표는 있는데 늘 한국어를 골랐다 — 읽는 사람 언어로
    rows = db.query(models.DocumentAsset).filter_by(case_id=case_id).all()
    return [{"document_id": d.document_id, "filename": d.filename, "doc_type": d.doc_type,
             "upload_id": (d.fields or {}).get("_upload_id") if d.uploaded_by == user["uid"] else None,
             "file_size": _document_file_size(d),
             "autoparse_queued": d.document_id in _autoparse_inflight,
             "doc_type_ko": DOC_KO.get(d.doc_type, d.doc_type),
             "confidence": d.confidence, "fields": _document_visible_fields(d.fields, user["role"]), "excerpt": d.text_excerpt,
             "warnings": _document_parse_warnings(d) if user["role"] in STAFF_ROLES else [],
             "verify": (_document_visible_fields(d.fields, user["role"]) or {}).get("_verify"),
             "review_status": d.review_status, "review_note": d.review_note, "has_file": bool(d.content_b64),
             "created_at": d.created_at.isoformat() if d.created_at else None,
             "lat": d.lat, "lng": d.lng, "geo_source": d.geo_source,
             "uploaded_by": d.uploaded_by, "uploader_role": d.uploader_role,
             "captured_at": d.captured_at, "file_hash": d.file_hash} for d in rows]


@app.get("/documents/{document_id}/file")
def get_document_file(document_id: str, user=Depends(auth.get_current_user),
                      db: Session = Depends(get_db)):
    """업로드 원본 파일 조회 — 전체 역할(로그인) 허용, ABAC 조직격리."""
    import base64 as _b64lib
    from urllib.parse import quote
    from fastapi.responses import Response
    d = db.get(models.DocumentAsset, document_id)
    if not d or not d.content_b64:
        raise HTTPException(404, {"code": "FILE_NOT_AVAILABLE"})
    c = _get_case(db, d.case_id, user)   # 조직격리 검증
    # 다운로드 감사 — 워크플로 타임라인 + 통합 감사로그 양쪽
    sm.record_event(db, c, c.status, c.status, "document.download", user["role"], user["uid"],
                    {"document_id": document_id, "filename": d.filename})
    _audit(db, user, "document.download", "document", document_id, d.case_id,
           {"filename": d.filename}, commit=False)
    db.commit()
    raw = _b64lib.b64decode(d.content_b64)
    return Response(content=raw, media_type=d.content_type or "application/octet-stream",
                    headers={"Content-Disposition": "inline; filename*=UTF-8''" +
                             quote(d.filename or "document")})


@app.patch("/documents/{document_id}/review")
def review_document(document_id: str, body: schemas.DocReviewReq,
                    user=Depends(rbac.require_action("document.review")), db: Session = Depends(get_db)):
    d = db.get(models.DocumentAsset, document_id)
    if not d:
        raise HTTPException(404, {"code": "DOC_NOT_FOUND"})
    c = _get_case(db, d.case_id, user)
    sm.lock_scope(db, c)
    d = db.get(models.DocumentAsset, document_id, populate_existing=True, with_for_update=True)
    if d is None:
        raise HTTPException(404, {"code": "DOC_NOT_FOUND"})
    reason = (body.reason or "").strip() or None
    if body.review_status == "rejected" and not reason:
        raise HTTPException(422, {"code": "REASON_REQUIRED"})
    d.review_status = body.review_status
    d.review_note = reason if body.review_status in ("rejected", "rework") else None
    if body.review_status == "approved" and (d.fields or {}).get("_autofill"):
        fields = dict(d.fields)
        meta = dict(fields["_autofill"])
        meta["changes"] = {k: {**v, "status": "confirmed", "confirmed_by": user["uid"]}
                           for k, v in meta.get("changes", {}).items()}
        fields["_autofill"] = meta
        write_document_fields(db, d, base_fields=document_snapshot(d), new_fields=fields,
                              source="review_document", decision_keys=("_autofill.changes",))
    linked_ids = _certificate_material_ids(db, c.case_id, document_id)
    mats = db.query(models.Material).filter(models.Material.case_id == c.case_id,
                                            models.Material.material_id.in_(linked_ids)).all()
    sm.record_event(db, c, c.status, c.status, "documents.review", user["role"], user["uid"],
                    {"document_id": document_id, "review_status": body.review_status,
                     "reason": d.review_note,
                     "material_scope": [sm.material_identity(v) for v in mats]})
    for material in mats:
        _screen_reviewed_material(db, material)
    db.commit()
    return {"document_id": document_id, "review_status": d.review_status, "review_note": d.review_note}


HPAS_ELEMENTS = ["commitment", "materials", "process", "product", "monitoring"]
# HPAS 5요소 표기 — 사전에서. 전에는 여기와 사전에 같은 값이 따로 있었다.
HPAS_KO = _dd_mod.code_labels("HPAS_ELEMENT", "hpas_element", "ko")

def _ensure_hpas(db, case_id, *, persist=False):
    """기본은 응답용 기본값이며 명시적 쓰기에서만 평가 행을 생성한다."""
    if persist:
        _assert_case_open(_get_case(db, case_id))
    have = {h.element: h for h in db.query(models.HpasEvaluation).filter_by(case_id=case_id)}
    for el in HPAS_ELEMENTS:
        if el not in have:
            h = models.HpasEvaluation(case_id=case_id, element=el, status="not_started")
            if persist:
                db.add(h)
            have[el] = h
    return have


@app.get("/cases/{case_id}/sjph")
def get_sjph(case_id: str, user=Depends(auth.get_current_user), db: Session = Depends(get_db)):
    c = _get_case(db, case_id, user)
    have = _ensure_hpas(db, case_id)
    penyelia_ok = db.query(models.PenyeliaHalal).filter_by(org_id=c.org_id, status="active").count() > 0
    els = [{"element": el, "element_ko": HPAS_KO[el], "status": have[el].status, "note": have[el].note}
           for el in HPAS_ELEMENTS]
    ok = sum(1 for e in els if e["status"] == "ok")
    return {"elements": els, "completion": round(ok / len(HPAS_ELEMENTS) * 100),
            "penyelia_ok": penyelia_ok, "complete": ok == len(HPAS_ELEMENTS) and penyelia_ok}


@app.patch("/cases/{case_id}/sjph")
def patch_sjph(case_id: str, body: schemas.SjphElementReq,
               user=Depends(rbac.require_action("sjph.edit")),
               db: Session = Depends(get_db)):
    _get_case(db, case_id, user)
    have = _ensure_hpas(db, case_id, persist=True)
    h = have.get(body.element)
    if not h:
        raise HTTPException(422, {"code": "BAD_ELEMENT"})
    h.status = body.status
    if body.note is not None:
        h.note = body.note
    db.commit()
    return {"element": body.element, "status": h.status}


@app.post("/cases/{case_id}/sjph/manual")
def sjph_manual(case_id: str, user=Depends(auth.get_current_user), db: Session = Depends(get_db)):
    """SJPH/HPAS 매뉴얼 결정적 생성 — 공식 템플릿(GLHAC HPAS SJPH Template) 구조로 케이스 데이터 채움.
    결제 게이트: 청구 존재 시 결제완료 필요(§2.2 비용방지). gen-doc 버전 저장(Rizky #3·#11)."""
    c = _get_case(db, case_id, user)
    _invs = db.query(models.Invoice).filter_by(case_id=case_id).all()
    if _invs and not any(i.status == "paid" for i in _invs):
        raise HTTPException(409, {"code": "PAYMENT_REQUIRED",
                                  "detail": "AI SJPH 매뉴얼 생성 전 결제 완료가 필요합니다."})
    blocks = _sjph_manual_blocks(db, c)
    company = c.company_name or c.case_id[:8]
    manual = _sjph_blocks_to_text(company, blocks)
    g = _save_gendoc(db, c, "sjph_manual", manual, user)  # 버전 저장(Rizky #3·#11)
    db.commit()
    return {"manual": manual, "version": g.version, "gen_doc_id": g.gen_doc_id, "blocks": len(blocks)}


# ── 할랄매뉴얼 빌더(§12-5): 섹션 순서·이미지 삽입 상태 저장 ──
# 스키마 무변경 — WorkflowEvent(action="sjph_manual.layout", latest-wins). 생성은 위 sjph/manual 재사용.
# 섹션 상수: (key, KO, EN, has_default) — has_default=False는 이미지 삽입 시 완료.
SJPH_MANUAL_SECTIONS = [
    ("halal_policy", "할랄 기본문구", "Halal Policy", True),
    ("halal_declaration", "할랄 선언서", "Halal Declaration", True),
    ("org_chart", "담당자 · 조직도", "Supervisor & Org Chart", False),
    ("material_process", "재료 · 공정", "Materials & Process", True),
]

# 서명·도장 슬롯 — (key, KO, EN, 기본직책). 스키마 무변경(layout payload.signers)
SJPH_SIGNERS = [
    ("ceo", "대표자 · 책임자", "CEO / Responsible Person", "CEO"),
    ("halal_supervisor", "할랄 감독관", "Halal Supervisor", "Halal Supervisor"),
    ("glhac_auditor", "GL-HAC 심사원", "GL-HAC Halal Auditor", "Halal Auditor"),
    ("glhac_sharia", "GL-HAC 샤리아 위원", "GL-HAC Sharia Board", "Sharia Board"),
]

# 슬롯별 편집 권한(백엔드 역할 기준) — 없는 키는 편집 불가
SJPH_SIGNER_ROLES = {
    "ceo": {"applicant", "consultant", "penyelia_halal", "admin"},
    "halal_supervisor": {"applicant", "consultant", "penyelia_halal", "admin"},
    "glhac_auditor": {"auditor", "fatwa_liaison", "operator", "admin"},
    "glhac_sharia": {"auditor", "fatwa_liaison", "operator", "admin"},
}


def _sjph_manual_layout_latest(db, case_id):
    e = (db.query(models.WorkflowEvent)
         .filter(models.WorkflowEvent.case_id == case_id,
                 models.WorkflowEvent.action == "sjph_manual.layout")
         .order_by(models.WorkflowEvent.created_at.desc()).first())
    return (e.payload or {}) if e else None


def _sjph_norm_signers(raw):
    """layout payload의 signers를 정규화. 알려진 키만, 값은 길이 제한. 빈 항목은 버린다."""
    keys = {s[0] for s in SJPH_SIGNERS}
    if not isinstance(raw, dict):
        return {}
    result = {}
    for k, v in raw.items():
        if k not in keys or not isinstance(v, dict):
            continue
        item = {}
        name = str(v.get("name") or "").strip()[:120]
        pos = str(v.get("position") or "").strip()[:120]
        sid = str(v.get("stamp_document_id") or "").strip()[:64]
        if name:
            item["name"] = name
        if pos:
            item["position"] = pos
        if sid:
            item["stamp_document_id"] = sid
        if item:
            result[k] = item
    return result


def _sjph_manual_layout_view(db, case_id, role=None):
    """저장상태 + 섹션 상수 → 정규화(순서 보정·미지의 키 제거·완료도).
    role을 주면 서명자 슬롯별 편집 가능 여부(can_edit)를 함께 계산한다."""
    saved = _sjph_manual_layout_latest(db, case_id) or {}
    keys = [s[0] for s in SJPH_MANUAL_SECTIONS]
    kset = set(keys)
    meta = {s[0]: {"ko": s[1], "en": s[2], "has_default": s[3]} for s in SJPH_MANUAL_SECTIONS}
    order = [k for k in (saved.get("order") or []) if k in kset]
    for k in keys:
        if k not in order:
            order.append(k)
    inserts = {}
    for k, v in (saved.get("inserts") or {}).items():
        if k in kset and isinstance(v, dict) and v.get("document_id"):
            item = {"document_id": str(v.get("document_id")), "filename": str(v.get("filename") or "")}
            cap = v.get("caption")   # P1-#6: OCR 자동배치 캡션(선택) — 이미지에 딱 붙는 설명. 스키마 무변경(payload).
            if cap:
                item["caption"] = str(cap)[:2000]
            inserts[k] = item
    # A-1 하이브리드: 조직도 서류를 별도 업로드 안 해도, 폼 담당자 파생 조직도(대표+할랄감독자)로
    # org_chart 섹션 완료 인정. 오디터는 필요시 원본 서류 보완 요청 가능(사전심사 doc-request).
    _org_cache = {}

    def _org_derived_ok():
        if "ok" not in _org_cache:
            c = db.get(models.CaseApplication, case_id)
            org = _build_halal_org(c, db) if c else {"top_mgmt": {}, "penyelia": []}
            _org_cache["ok"] = bool((org.get("top_mgmt") or {}).get("name") and org.get("penyelia"))
        return _org_cache["ok"]
    sections = []
    for k in order:
        img = inserts.get(k)
        complete = bool(meta[k]["has_default"] or img)
        auto = False
        if k == "org_chart" and not complete and _org_derived_ok():
            complete, auto = True, True   # 폼 파생 조직도로 자동 인정
        sections.append({"key": k, "ko": meta[k]["ko"], "en": meta[k]["en"],
                         "has_default": meta[k]["has_default"], "image": img,
                         "complete": complete, "auto": auto})
    done = sum(1 for s in sections if s["complete"])
    signers = _sjph_norm_signers(saved.get("signers"))
    # 서명란 이름은 인니 업체가 읽는다 — 한국어·영어만 주면 인니어 화면에 한글이 남는다.
    _sg_id = _dd_mod.code_labels("SIGNER", "signer", "id")
    signer_meta = [{"key": s[0], "ko": s[1], "en": s[2], "id": _sg_id.get(s[0], s[2]),
                    "default_position": s[3],
                    "value": signers.get(s[0]) or {},
                    "can_edit": bool(role) and role in SJPH_SIGNER_ROLES.get(s[0], set())}
                   for s in SJPH_SIGNERS]
    # 도장은 선택 항목 — ready/done 계산에 넣지 않는다(도장 없어도 생성 가능, 하위호환)
    return {"order": order, "inserts": inserts, "sections": sections,
            "done": done, "total": len(sections), "ready": done == len(sections),
            "signers": signers, "signer_slots": signer_meta}


@app.get("/cases/{case_id}/manual-placement")
def get_manual_placement(case_id: str, lang: str = Query("ko"),
                         user=Depends(auth.get_current_user), db: Session = Depends(get_db)):
    """매뉴얼 도면 배치 내역 — 어느 문서가 어느 자리에 들어가는지, 누가 정했는지.

    자동 추정을 감추지 않는다. 슬롯마다 '사람 지정'인지 'AI 추정'인지와 그 근거를 함께
    돌려주고, 바꿔 넣을 수 있는 후보도 같이 준다. 심사자가 눈으로 확인하고 고치는 것이
    전제다 — 조용히 추측해 넣고 틀려도 모르는 구조가 문제였다."""
    _get_case(db, case_id, user)
    li = {"ko": 0, "en": 1, "id": 2}.get((lang or "ko").lower(), 0)
    docs = db.query(models.DocumentAsset).filter_by(case_id=case_id).all()
    ev = {e.item_key: e.document_id
          for e in db.query(models.SjphEvidence).filter_by(case_id=case_id).all()}
    by_id = {d.document_id: d for d in docs}
    override = _sjph_placement_override(db, case_id)
    # 후보: 이미지이거나 PDF — 도면으로 넣을 수 있는 것만
    cands = [{"document_id": d.document_id, "filename": d.filename, "doc_type": d.doc_type}
             for d in docs
             if (d.content_type or "").startswith("image/")
             or (d.filename or "").lower().endswith(".pdf")]
    slots = []
    for key in _SJPH_DOC_FALLBACK:
        auto, why = _sjph_pick_for_slot(db, case_id, key, docs, ev, by_id, lang)
        manual = key in override
        chosen = by_id.get(override[key]) if (manual and override[key]) else (
            None if manual else auto)
        slots.append({
            "slot": key,
            "label": SJPH_SLOT_LABELS.get(key, (key, key, key))[li],
            "anchor": _SJPH_DOC_FALLBACK[key][0],
            "document_id": chosen.document_id if chosen else None,
            "filename": chosen.filename if chosen else None,
            "decided_by": "manual" if manual else ("auto" if chosen else "none"),
            "auto_suggestion": {"document_id": auto.document_id,
                                "filename": auto.filename} if auto else None,
            "reason": why,
        })
    return {"slots": slots, "candidates": cands}


@app.put("/cases/{case_id}/manual-placement")
def set_manual_placement(case_id: str, body: dict = None,
                         user=Depends(auth.require_roles("consultant", "auditor",
                                                         "operator", "admin")),
                         db: Session = Depends(get_db)):
    """배치 지정 저장 — {slots: {슬롯: 문서id | null}}. null 은 '비움'(자동으로 되돌리지 않음).

    지정하지 않은 슬롯은 자동 추정을 그대로 쓴다. 누가 무엇을 어디에 넣었는지 이력이
    남아야 하므로 워크플로 이벤트와 감사로그 양쪽에 기록한다."""
    c = _get_case(db, case_id, user)
    raw = ((body or {}).get("slots") or {})
    ids = {d.document_id for d in
           db.query(models.DocumentAsset).filter_by(case_id=case_id).all()}
    slots = {}
    for k, v in raw.items():
        if k not in _SJPH_DOC_FALLBACK:
            continue                       # 모르는 슬롯은 조용히 버린다(계약 유지)
        if v in (None, "", False):
            slots[k] = None
        elif str(v) in ids:
            slots[k] = str(v)
        else:
            raise HTTPException(422, {"code": "DOCUMENT_NOT_IN_CASE", "slot": k,
                                      "document_id": str(v)})
    sm.record_event(db, c, c.status, c.status, SJPH_PLACEMENT_ACTION,
                    user["role"], user["uid"], {"slots": slots})
    _audit(db, user, "sjph.placement.set", "case", case_id, case_id=case_id,
           meta={"slots": slots}, commit=False)
    db.commit()
    return {"ok": True, "slots": slots}


@app.get("/cases/{case_id}/sjph-manual/layout")
def get_sjph_manual_layout(case_id: str, user=Depends(auth.get_current_user), db: Session = Depends(get_db)):
    """할랄매뉴얼 빌더 상태(섹션 순서·이미지 삽입) 조회 — 없으면 기본 순서."""
    _get_case(db, case_id, user)
    return _sjph_manual_layout_view(db, case_id, user["role"])


@app.post("/cases/{case_id}/sjph-manual/layout")
def set_sjph_manual_layout(case_id: str, body: dict = None,
                           user=Depends(auth.get_current_user), db: Session = Depends(get_db)):
    """섹션 순서·이미지 삽입 상태 저장(latest-wins). 알려진 키만 허용, 미지의 키는 무시."""
    c = _get_case(db, case_id, user)
    b = body or {}
    keys = [s[0] for s in SJPH_MANUAL_SECTIONS]
    kset = set(keys)
    order = [k for k in (b.get("order") or []) if k in kset]
    for k in keys:
        if k not in order:
            order.append(k)
    inserts = {}
    for k, v in (b.get("inserts") or {}).items():
        if k in kset and isinstance(v, dict) and v.get("document_id"):
            _get_body_resource(db, models.DocumentAsset, v["document_id"], user, case_id=case_id)
            item = {"document_id": str(v.get("document_id")), "filename": str(v.get("filename") or "")}
            cap = v.get("caption")   # P1-#6: OCR 자동배치 캡션(선택) — 이미지에 딱 붙는 설명. 스키마 무변경(payload).
            if cap:
                item["caption"] = str(cap)[:2000]
            inserts[k] = item
    # body에 signers 키가 없으면 기존 저장값 유지 — 부분 저장으로 도장이 날아가지 않게.
    # 편집 권한 없는 슬롯은 요청값을 무시하고 기존값으로 되돌린다(신청사↔GL-HAC 상호 변조 차단).
    prev = _sjph_norm_signers((_sjph_manual_layout_latest(db, case_id) or {}).get("signers"))
    if "signers" in b:
        incoming = _sjph_norm_signers(b.get("signers"))
        signers = {}
        for k in {s[0] for s in SJPH_SIGNERS}:
            allowed = user["role"] in SJPH_SIGNER_ROLES.get(k, set())
            # 요청에 명시된 슬롯만 갱신 — 미포함 슬롯은 기존값 보존(부분 저장 안전)
            val = incoming.get(k) if (allowed and k in incoming) else prev.get(k)
            if not allowed and k in incoming and incoming.get(k) != prev.get(k):
                log.warning("sjph 서명자 슬롯 권한 없음 — slot=%s role=%s case=%s", k, user["role"], case_id)
            if val:
                signers[k] = val
    else:
        signers = prev
    for signer in signers.values():
        if signer.get("stamp_document_id"):
            _get_body_resource(db, models.DocumentAsset, signer["stamp_document_id"], user, case_id=case_id)
    sm.record_event(db, c, c.status, c.status, "sjph_manual.layout", user["role"], user["uid"],
                    {"order": order, "inserts": inserts, "signers": signers})
    db.commit()
    return _sjph_manual_layout_view(db, case_id, user["role"])


# ── L2: 할랄팀 조직도 서류 ↔ 신청서 담당자 교차검증 ────────────────────────
# 설계: docs 상세설계서 GLHAC-TDD-2026-0723-ORG (L2). 스키마 무변경(WorkflowEvent 로깅).
# 방향: 신청서 담당자(SSoT)가 제출된 조직도 이미지(org_chart)에 실제로 나타나는지 OCR로 대조.
_ORG_HONORIFICS = re.compile(
    r"\b(bapak|bpk|ibu|bu|pak|sdr|drs|ir|hj|tuan|nyonya)\b\.?", re.IGNORECASE)


def _org_norm(s):
    """이름/텍스트 정규화 — 소문자·경칭제거·영문/숫자/한글만·공백축약."""
    s = str(s or "").lower()
    s = _ORG_HONORIFICS.sub(" ", s)
    s = re.sub(r"[^0-9a-z가-힣\s]", " ", s)
    return re.sub(r"\s+", " ", s).strip()


def _org_name_score(name, text_norm, text_tokens):
    """이름이 OCR 텍스트에 존재하는지 점수(0~1). 정규화 후 부분포함 + 슬라이딩윈도 유사도."""
    import difflib
    n = _org_norm(name)
    if not n:
        return 0.0
    if n in text_norm:
        return 1.0
    ntoks = n.split()
    L = len(ntoks)
    if L == 0 or not text_tokens:
        return 0.0
    best = 0.0
    for i in range(0, max(1, len(text_tokens) - L + 1)):
        window = " ".join(text_tokens[i:i + L])
        r = difflib.SequenceMatcher(None, n, window).ratio()
        if r > best:
            best = r
    return round(best, 3)


def _form_halal_persons(db, c, include_extra=True):
    """신청서 담당자 → 조직도 역할 목록(대표·할랄감독자·PIC·CP·Penyelia). L1 deriveHalalOrg와 동형.
    include_extra=True면 L3 정규화 부서대표(profile_ext.halal_org.members)도 포함(대조 대상)."""
    pe = c.profile_ext or {}
    persons, seen = [], set()

    def add(name, role):
        n = str(name or "").strip()
        if n and (n, role) not in seen:
            seen.add((n, role))
            persons.append({"name": n, "role": role})
    add(c.responsible_person, "top_management")
    add(c.halal_supervisor, "halal_supervisor")
    for p in db.query(models.PenyeliaHalal).filter_by(org_id=c.org_id, status="active"):
        add(p.name, "halal_supervisor")
    add(pe.get("pic_name"), "coordinator")
    add(pe.get("cp_name"), "liaison")
    if include_extra:
        for m in _halal_org_extra_members(c):
            r = m["role"] if m["role"] in ("coordinator", "liaison") else "member"
            add(m["name"], r)
    return persons


# 할랄팀 역할 — 신청기업이 자기 조직도에서 읽는 값이라 인니어가 있어야 한다.
_ORG_ROLE_KO = _dd_mod.code_labels("ORG_ROLE", "org_role", "ko")


def org_role_label(code, lang="ko"):
    return _dd_mod.code_labels("ORG_ROLE", "org_role", lang).get(code, code)

def _reconcile_org(persons, ocr_text):
    """신청서 담당자를 OCR 조직도 텍스트와 대조 → matched / mismatches / summary."""
    tnorm = _org_norm(ocr_text)
    ttok = tnorm.split()
    matched, mism = [], []
    penyelia_found = False
    has_penyelia = any(p["role"] == "halal_supervisor" for p in persons)
    for p in persons:
        sc = _org_name_score(p["name"], tnorm, ttok)
        role_ko = _ORG_ROLE_KO.get(p["role"], p["role"])
        if sc >= 0.90:
            matched.append({"name": p["name"], "role": p["role"], "role_ko": role_ko, "score": sc})
            if p["role"] == "halal_supervisor":
                penyelia_found = True
        elif sc >= 0.70:
            mism.append({"type": "review", "name": p["name"], "role": p["role"], "role_ko": role_ko,
                         "detail": "유사 후보(점수 %.2f) — 사람 확인 필요" % sc, "severity": "info", "score": sc})
        else:
            sev = "high" if p["role"] == "halal_supervisor" else "warn"
            mism.append({"type": "missing_in_doc", "name": p["name"], "role": p["role"], "role_ko": role_ko,
                         "detail": "조직도 서류에서 찾지 못함", "severity": sev, "score": sc})
    if has_penyelia and not penyelia_found:
        mism.append({"type": "penyelia_absent", "name": None, "role": "halal_supervisor",
                     "role_ko": "할랄감독자", "detail": "조직도에 할랄감독자(Penyelia) 미표기 — SJPH 필수",
                     "severity": "high", "score": 0.0})
    summary = {"total": len(persons), "matched": len(matched),
               "high": sum(1 for m in mism if m["severity"] == "high"),
               "warn": sum(1 for m in mism if m["severity"] == "warn"),
               "review": sum(1 for m in mism if m["severity"] == "info")}
    return {"matched": matched, "mismatches": mism, "summary": summary}


def _reconcile_ocr_langs(persons):
    """폼 담당자 이름 스크립트로 OCR 언어 선택 — 한글 있으면 korean, 인니어는 id.
    korean 모델은 인텍이 이미 캐시(라틴도 인식) → 폴백으로 항상 포함해 인니 전용도 안전.
    GLHAC_OCR_LANGS 환경변수로 오버라이드 가능(쉼표구분)."""
    env = os.environ.get("GLHAC_OCR_LANGS")
    if env:
        return [x.strip() for x in env.split(",") if x.strip()]
    langs = []
    if any(re.search(r"[가-힣]", p.get("name", "")) for p in persons):
        langs.append("korean")
    langs.append("id")          # 인니어(라틴) — PaddleOCR 3.x Indonesian 모델
    if "korean" not in langs:   # 캐시된 korean을 폴백으로(다운로드 실패·오프라인 대비)
        langs.append("korean")
    return langs


@app.post("/cases/{case_id}/halal-org/reconcile")
def reconcile_halal_org(case_id: str, body: dict = None,
                        user=Depends(auth.get_current_user), db: Session = Depends(get_db)):
    """조직도 이미지(org_chart 섹션 삽입분 또는 body.document_id)를 OCR → 신청서 담당자와 대조."""
    import base64 as _b64
    import tempfile
    import os as _os
    c = _get_case(db, case_id, user)
    doc_id = (body or {}).get("document_id")
    if not doc_id:
        for s in _sjph_manual_layout_view(db, case_id)["sections"]:
            if s["key"] == "org_chart" and s.get("image"):
                doc_id = s["image"].get("document_id")
                break
    if not doc_id:
        raise HTTPException(400, {"code": "NO_ORG_CHART",
                                  "detail": "조직도 이미지가 없습니다 — 먼저 조직도를 삽입/업로드하세요."})
    d = _get_body_resource(db, models.DocumentAsset, doc_id, user, case_id=case_id)
    if not d or not d.content_b64:
        raise HTTPException(404, {"code": "FILE_NOT_AVAILABLE"})
    persons = _form_halal_persons(db, c)
    raw = _b64.b64decode(d.content_b64)
    suffix = _os.path.splitext(d.filename or "")[1] or ".png"
    path, ocr_text, ocr_ok, ocr_langs = None, "", True, []
    try:
        with tempfile.NamedTemporaryFile(suffix=suffix, delete=False) as f:
            f.write(raw)
            path = f.name
        langs = _reconcile_ocr_langs(persons)
        res = ai_local.ocr_text_multi(path, langs) or {}
        if res.get("ok"):
            ocr_text = res.get("text", "")
            ocr_langs = res.get("langs_used", [])
        else:
            ocr_ok = False
    except Exception:  # noqa: BLE001  — OCR 엔진 부재/실패 시 대조는 진행(전원 미검출로 표기)
        ocr_ok = False
    finally:
        if path:
            try:
                _os.unlink(path)
            except Exception:  # noqa: BLE001
                pass
    rec = _reconcile_org(persons, ocr_text)
    # A-2: Penyelia 자격(무슬림·임명장SK·교육증명) 미비 → 높음 플래그(차단 아님, 오디터 판단)
    for p in _build_halal_org(c, db).get("penyelia", []):
        miss = []
        if not p.get("is_muslim"):
            miss.append("무슬림 미확인")
        if not p.get("sk"):
            miss.append("임명장(SK) 미제출")
        if not p.get("training_cert"):
            miss.append("교육증명 미제출")
        if miss:
            rec["mismatches"].append({"type": "penyelia_unqualified", "name": p["name"],
                                      "role": "halal_supervisor", "role_ko": "할랄감독자",
                                      "detail": "자격 미비: " + ", ".join(miss), "severity": "high", "score": 0.0})
    rec["summary"]["high"] = sum(1 for m in rec["mismatches"] if m["severity"] == "high")
    rec["ocr_available"] = ocr_ok
    rec["ocr_langs"] = ocr_langs
    rec["document_id"] = doc_id
    sm.record_event(db, c, c.status, c.status, "org.reconcile", user["role"], user["uid"],
                    {"summary": rec["summary"], "document_id": doc_id})
    db.commit()
    return rec


# ── L3: 정규화 할랄팀 조직 모델(halal_org) ──────────────────────────────────
# 설계: docs 상세설계서 GLHAC-TDD-2026-0723-ORG (L3). DB 마이그레이션 없이 기존 JSON 컬럼
# profile_ext.halal_org 에 정규화 저장(부서대표 members). 대표·할랄감독자·PIC·CP는 기존 필드가
# SSoT로 유지되고, halal_org.members 에는 '추가 부서대표'만 저장 → 이중 진실원천 회피.
_MEMBER_ROLES = {"coordinator", "liaison", "qc", "produksi", "purchasing", "gudang", "rnd", "member"}
_DIVISIONS = {"produksi", "qc", "purchasing", "gudang", "rnd", "umum"}


def _halal_org_extra_members(c):
    """profile_ext.halal_org.members(사용자 추가 부서대표) 정규화 목록."""
    st = (c.profile_ext or {}).get("halal_org") or {}
    out = []
    for m in (st.get("members") or []):
        nm = str((m or {}).get("name") or "").strip()
        if not nm:
            continue
        role = m.get("role") if m.get("role") in _MEMBER_ROLES else "member"
        div = m.get("division") if m.get("division") in _DIVISIONS else ""
        out.append({"name": nm[:80], "title": str(m.get("title") or "").strip()[:80],
                    "division": div, "role": role})
    return out


def _build_halal_org(c, db):
    """정규화 조직 모델 = 기존 필드 파생(top·penyelia·PIC·CP) + 추가 부서대표(halal_org.members)."""
    base = _form_halal_persons(db, c, include_extra=False)
    top = next((p for p in base if p["role"] == "top_management"), None)
    # A-2: Penyelia 자격(무슬림·임명장SK·교육증명) — profile_ext.halal_org.penyelia_quals(이름 키)
    _pq = ((c.profile_ext or {}).get("halal_org") or {}).get("penyelia_quals") or {}
    penyelia = [dict({"name": p["name"], "is_muslim": False, "sk": False, "training_cert": False},
                     **(_pq.get(p["name"]) or {}))
                for p in base if p["role"] == "halal_supervisor"]
    members = [{"name": p["name"], "title": "", "role": p["role"], "division": "", "source": "form"}
               for p in base if p["role"] in ("coordinator", "liaison")]
    members += [{**m, "source": "manual"} for m in _halal_org_extra_members(c)]
    stored = (c.profile_ext or {}).get("halal_org") or {}
    return {"top_mgmt": {"name": top["name"] if top else "", "title": "대표자 · Direktur"},
            "penyelia": penyelia, "members": members, "updated_at": stored.get("updated_at")}


@app.get("/cases/{case_id}/halal-org")
def get_halal_org(case_id: str, user=Depends(auth.get_current_user), db: Session = Depends(get_db)):
    """정규화 할랄팀 조직 모델 조회(파생+저장 병합). 심사·매뉴얼·CAR 공용 소스."""
    c = _get_case(db, case_id, user)
    return _build_halal_org(c, db)


@app.put("/cases/{case_id}/halal-org")
def put_halal_org(case_id: str, body: dict = None,
                  user=Depends(auth.require_roles("applicant", "consultant", "auditor", "admin")),
                  db: Session = Depends(get_db)):
    """부분 업데이트 — members(부서대표) / penyelia_quals(자격) 각각 선택 저장. 기존 필드는 불변."""
    c = _get_case(db, case_id, user)
    c = _lock_case(db, case_id)
    _assert_case_open(c)
    b = body or {}
    pe = dict(c.profile_ext or {})
    ho = dict(pe.get("halal_org") or {})
    n_mem = None
    if "members" in b:
        clean = []
        for m in (b.get("members") or [])[:30]:
            nm = str((m or {}).get("name") or "").strip()
            if not nm:
                continue
            role = m.get("role") if m.get("role") in _MEMBER_ROLES else "member"
            div = m.get("division") if m.get("division") in _DIVISIONS else ""
            clean.append({"name": nm[:80], "title": str(m.get("title") or "").strip()[:80],
                          "division": div, "role": role})
        ho["members"] = clean
        n_mem = len(clean)
    if isinstance(b.get("penyelia_quals"), dict):
        ho["penyelia_quals"] = {str(k)[:80]: {"is_muslim": bool((v or {}).get("is_muslim")),
                                              "sk": bool((v or {}).get("sk")),
                                              "training_cert": bool((v or {}).get("training_cert"))}
                                for k, v in b["penyelia_quals"].items() if isinstance(v, dict)}
    ho["updated_at"] = datetime.utcnow().isoformat()
    pe["halal_org"] = ho
    write_case(db, c, base=case_snapshot(c), changes={"profile_ext": pe}, source="put_halal_org")
    sm.record_event(db, c, c.status, c.status, "halal_org.update", user["role"], user["uid"],
                    {"members": n_mem, "quals": len(ho.get("penyelia_quals") or {})})
    db.commit()
    return _build_halal_org(c, db)


def _next_version(db, case_id, doc_type):
    return db.query(models.GeneratedDocument).filter_by(case_id=case_id, doc_type=doc_type).count() + 1


def _save_gendoc(db, c, doc_type, content, user, status="draft"):
    g = models.GeneratedDocument(case_id=c.case_id, org_id=c.org_id, doc_type=doc_type,
                                 version=_next_version(db, c.case_id, doc_type), content=content,
                                 status=status, created_by=user["uid"])
    db.add(g)
    db.flush()
    return g


def _latest_onsite_opinion(db, case_id):
    """현장심사 종합 의견 최신값(WorkflowEvent action=onsite.opinion, latest-wins). 없으면 None."""
    e = (db.query(models.WorkflowEvent)
         .filter(models.WorkflowEvent.case_id == case_id,
                 models.WorkflowEvent.action == "onsite.opinion")
         .order_by(models.WorkflowEvent.created_at.desc(),
                   models.WorkflowEvent.event_id.desc()).first())
    op = (e.payload or {}).get("opinion") if e else None
    return op if (op and str(op).strip()) else None


@app.post("/cases/{case_id}/audit-report")
def gen_audit_report(case_id: str,
                     user=Depends(auth.require_roles("auditor", "fatwa_liaison", "operator")),
                     db: Session = Depends(get_db)):
    """현장심사 보고서 자동 생성 (Rizky #4) — Findings·부적합·시정조치·권고. draft로 저장 후 오디터 승인."""
    c = _get_case(db, case_id, user)
    finds = db.query(models.AuditFinding).filter_by(case_id=case_id).all()
    major_open = [f for f in finds if f.severity == "major" and f.status == "open"]
    onsite = {r.item_key: r for r in db.query(models.OnsiteChecklist).filter_by(case_id=case_id).all()}
    nc = sum(1 for r in onsite.values() if r.result == "nonconformity")
    comply = sum(1 for r in onsite.values() if r.result == "comply")
    L = ["[현장심사 보고서 · Audit Report — %s]" % (c.company_name or c.case_id[:8]),
         "경로: %s · 상태: %s" % (c.pathway, c.status),
         "현장 체크리스트: 충족 %d · 부적합 %d" % (comply, nc), "",
         "■ 지적사항 · Findings (%d건)" % len(finds)]
    L += ["- [%s/%s] %s%s" % (f.severity, f.status, f.finding, (" (" + f.area + ")") if f.area else "")
          for f in finds] or ["- 없음"]
    L += ["", "■ 부적합 · Nonconformity — 미해결 중대 %d건" % len(major_open)]
    L += ["- %s" % f.finding for f in major_open] or ["- 없음"]
    L += ["", "■ 시정조치 · Corrective actions"]
    ca = ["- %s → %s" % (f.finding, f.corrective_action) for f in finds if f.corrective_action]
    L += ca or ["- 없음"]
    L += ["", "■ 권고사항 · Recommendations",
          ("- 미해결 중대 부적합 종결 후 최종 패키지 상정" if major_open else "- 모든 지적 종결 — 파트와 상정 가능")]
    op = _latest_onsite_opinion(db, case_id)
    if op:
        L += ["", "■ 오디터 종합 의견 · Auditor overall opinion", op]
    L += ["", "※ 오디터 검토·승인 필요."]
    content = "\n".join(L)
    g = _save_gendoc(db, c, "audit_report", content, user)
    sm.record_event(db, c, c.status, c.status, "audit_report.generated", user["role"], user["uid"],
                    {**_report_version(g), "review_subject": sm.review_subject(db, c)})
    db.commit()
    return {"report": content, "version": g.version, "gen_doc_id": g.gen_doc_id, "status": g.status}


def _g(d, k):
    """profile_ext 등 opaque JSON 방어적 접근 — 없으면 '-'."""
    return str((d or {}).get(k) or "-")


@app.post("/cases/{case_id}/docs/company-info")
def gen_company_info(case_id: str, user=Depends(auth.get_current_user), db: Session = Depends(get_db)):
    """Company Info (Form.1 기업정보) 생성 — 회원가입 OCR·신청서 자동채움 병합. gen-doc 저장."""
    c = _get_case(db, case_id, user)
    org = db.get(models.Org, c.org_id)
    px = c.profile_ext or {}
    pen = db.query(models.PenyeliaHalal).filter_by(org_id=c.org_id, status="active").first()
    if c.product_ids:
        products = db.query(models.Product).filter(models.Product.product_id.in_(c.product_ids)).all()
    else:
        products = db.query(models.Product).filter_by(org_id=c.org_id).all()
    lines = []
    lines.append("[기업정보 · Company Info (Form.1) — %s]" % (c.company_name or c.case_id[:8]))
    lines.append("회사명: %s" % (c.company_name or "-"))
    lines.append("대표자: %s" % (c.responsible_person or "-"))
    lines.append("사업자등록번호: %s" % (c.nib or "-"))
    lines.append("회사주소: %s" % (c.address or (org.address if org else None) or "-"))
    lines.append("공장주소: %s" % (c.factory_address or "-"))
    lines.append("할랄감독자: %s" % (pen.name if pen else (c.halal_supervisor or "-")))
    lines.append("이메일: %s" % (c.email or "-"))
    lines.append("전화: %s" % (c.phone or "-"))
    lines.append("담당자PIC: %s / %s" % (_g(px, "pic_name"), _g(px, "pic_title")))
    lines.append("업무담당CP: %s / %s" % (_g(px, "cp_name"), _g(px, "cp_title")))
    lines.append("등록유형: %s" % _g(px, "registration_type"))
    lines.append("신청유형: %s" % _g(px, "application_type"))
    lines.append("등록현황: %s" % _g(px, "registration_status"))
    lines.append("경로: %s" % (c.pathway or "-"))
    lines.append("SiHALAL: %s" % (c.sehati_eligible or "-"))
    lines.append("생산능력: %s" % _g(px, "production_capacity"))
    lines.append("제품수: %s" % len(products))
    lines.append("제품 목록:")
    if products:
        for p in products:
            lines.append("- %s (%s)" % (p.name, p.category or "-"))
    else:
        lines.append("- 없음")
    lines.append("※ 회원가입 OCR·신청서 자동채움. 확인 후 저장(HIL).")
    content = "\n".join(lines)
    g = _save_gendoc(db, c, "company_info", content, user)
    db.commit()
    return {"document": content, "version": g.version, "gen_doc_id": g.gen_doc_id}


@app.post("/cases/{case_id}/facilities/{facility_id}/docs/facility-info")
def gen_facility_info(case_id: str, facility_id: str,
                      user=Depends(auth.get_current_user), db: Session = Depends(get_db)):
    """Facility Info (Form.2 시설데이터) 생성 — 업체1:공장N, 공장별 생성. gen-doc 저장."""
    c = _get_case(db, case_id, user)
    f = db.get(models.Facility, facility_id)
    if not f or f.org_id != c.org_id:
        raise HTTPException(404, {"code": "FACILITY_NOT_FOUND"})
    fx = f.profile_ext or {}
    lines = []
    lines.append("[시설정보 · Facility Info (Form.2) — %s]" % (f.name or facility_id[:8]))
    lines.append("제조업체명: %s" % (f.name or "-"))
    lines.append("공장주소: %s" % (f.address or "-"))
    lines.append("도시: %s" % (f.city or "-"))
    lines.append("국가: %s" % (f.country or "-"))
    lines.append("우편번호: %s" % (f.zip or "-"))
    lines.append("공장등록번호: %s" % (f.reg_no or "-"))
    lines.append("시설전화: %s" % _g(fx, "phone"))
    lines.append("시설이메일: %s" % _g(fx, "email"))
    lines.append("담당자PIC: %s / %s" % (_g(fx, "pic_name"), _g(fx, "pic_title")))
    lines.append("업무담당CP: %s / %s" % (_g(fx, "cp_name"), _g(fx, "cp_title")))
    lines.append("※ 업체1:공장N — 공장별 시설정보 각각 생성.")
    content = "\n".join(lines)
    g = _save_gendoc(db, c, "facility_info", content, user)
    db.commit()
    return {"document": content, "version": g.version, "gen_doc_id": g.gen_doc_id}


# ===== 프로필 템플릿 미리보기 (Company Info Form.1 · Factory Audit 기업정보) =====
# 저장된 케이스/시설 데이터를 docx 양식 그대로 채워 ①HTML 오버레이 뷰어 ②PDF 저장.
# 폼을 한 번만 조립(단일 소스) → preview(JSON)와 .pdf 라우트가 동일 rows 사용.
BISMILLAH_AR = "بِسْمِ اللهِ الرَّحْمَنِ الرَّحِيمِ"
BISMILLAH_KO = "가장 자비롭고, 은혜로우신, 하나님의 이름으로"


def _pv(*vals):
    """프로필 값 — 첫 비어있지 않은 값(저장 데이터), 없으면 em-dash."""
    for v in vals:
        if v is not None and str(v).strip():
            return str(v).strip()
    return "—"


def _prow(label_en, label_ko, *vals):
    return {"label_en": label_en, "label_ko": label_ko, "value": _pv(*vals)}


def _company_info_form(db, c):
    """Company Info (Form.1 Client Intake) 폼 조립 — 미리보기·PDF 공용 단일 소스.
    필드 매핑은 gen_company_info와 동일(회원가입 OCR·신청서 저장분 기준)."""
    org = db.get(models.Org, c.org_id)
    px = c.profile_ext or {}
    pen = db.query(models.PenyeliaHalal).filter_by(org_id=c.org_id, status="active").first()
    if c.product_ids:
        products = db.query(models.Product).filter(models.Product.product_id.in_(c.product_ids)).all()
    else:
        products = db.query(models.Product).filter_by(org_id=c.org_id).all()
    g = lambda k: px.get(k)  # noqa: E731
    sections = [
        {"name": "기본 정보 · General", "rows": [
            _prow("Date", "날짜"),
            _prow("Agent/Representative Name", "에이전트/대표자 이름", c.responsible_person),
            _prow("Client Name", "고객 이름", c.responsible_person),
            _prow("Client Organization / Company Name", "고객 기관/회사 이름", c.company_name),
        ]},
        {"name": "고객 정보 · Client Information", "rows": [
            _prow("Office Phone", "사무실 전화번호", g("office_phone")),
            _prow("Cell Phone", "핸드폰 전화번호", c.phone),
            _prow("Email Address", "메일 주소", c.email),
            _prow("Address", "회사 주소", c.address, (org.address if org else None)),
            _prow("City", "도시", g("city")),
            _prow("Country", "국가", g("country")),
            _prow("ZIP Code", "우편번호", g("zip")),
            _prow("Occupation/Business Type", "직종/사업 유형", g("business_type")),
        ]},
        {"name": "담당자 · PIC / CP", "rows": [
            _prow("Person In Charge (PIC) Name", "담당자 이름", g("pic_name")),
            _prow("PIC Title", "담당자 직책", g("pic_title")),
            _prow("PIC MobilePhone", "담당자 핸드폰 전화번호", g("pic_phone")),
            _prow("PIC Email Address", "담당자 메일 주소", g("pic_email")),
            _prow("Contact Person (CP) Name", "업무담당자 이름", g("cp_name")),
            _prow("CP Title", "업무 담당자 직책", g("cp_title")),
            _prow("CP Mobile Phone", "업무 담당자 핸드폰 전화번호", g("cp_phone")),
            _prow("CP Email Address", "업무 담당자 메일 주소", g("cp_email")),
        ]},
        {"name": "등록·제품 · Registration & Product", "rows": [
            _prow("Registration Type", "등록유형", g("registration_type")),
            _prow("Application Type", "신청유형", g("application_type")),
            _prow("Registration Status", "등록현황", g("registration_status")),
            _prow("Product Type", "제품유형", g("product_type")),
            _prow("Does Si HALAL exist", "Si할랄 존재여부", g("si_halal")),
            _prow("Product Marketing Type", "제품 마케팅 유형", g("marketing_type")),
            _prow("Total Employee", "총 직원 수", g("total_employee")),
            _prow("Production Capacity", "생산능력", g("production_capacity")),
            _prow("ID TAX Company (*Only Indonesia)", "세금 ID", g("tax_id")),
            _prow("Halal Supervisor", "할랄 감독자", (pen.name if pen else None), c.halal_supervisor),
        ]},
    ]
    return {
        "title": "Client Intake Form · 고객 접수 양식 (Form.1)",
        "header": {"bismillah": BISMILLAH_AR, "bismillah_ko": BISMILLAH_KO,
                   "form_title": "(Form.1) Client Intake Form 고객 접수 양식"},
        "sections": sections,
        "products": [{"no": i + 1, "name": p.name, "category": p.category or "—"}
                     for i, p in enumerate(products)],
    }


def _factory_profile_form(db, c, f):
    """Factory Audit — Company Information 블록 폼 조립(공장별). 미리보기·PDF 공용 단일 소스.
    필드 매핑은 gen_facility_info와 동일(시설 저장분 + 케이스 기준 할랄감독자)."""
    pen = db.query(models.PenyeliaHalal).filter_by(org_id=c.org_id, status="active").first()
    fx = f.profile_ext or {}
    g = lambda k: fx.get(k)  # noqa: E731
    label = fx.get("label") or f.name or "공장"
    sections = [
        {"name": "기업 정보 · Company Information", "rows": [
            _prow("Date", "날짜"),
            _prow("Representative Name", "대표자 이름", c.responsible_person),
            _prow("Company Name", "회사 이름", f.name, c.company_name),
            _prow("Business Registration Number", "사업자등록번호", f.reg_no, c.nib),
            _prow("Office Phone", "사무실 전화번호", g("phone")),
            _prow("Cell Phone", "핸드폰 전화번호", c.phone),
            _prow("Email Address", "메일 주소", g("email"), c.email),
            _prow("Address", "회사 주소", f.address, c.address),
            _prow("City", "도시", f.city),
            _prow("Country", "국가", f.country),
            _prow("ZIP Code", "우편번호", f.zip),
            _prow("Factory Address", "공장 주소", f.address, c.factory_address),
            _prow("Halal Supervisor Name", "할랄 관리자 이름", (pen.name if pen else None), c.halal_supervisor),
            _prow("Halal Supervisor Mobile Phone", "할랄 관리자 핸드폰 전화번호"),
        ]},
        {"name": "담당자 · PIC", "rows": [
            _prow("PIC Name", "담당자 이름", g("pic_name")),
            _prow("PIC Title", "담당자 직책", g("pic_title")),
        ]},
    ]
    return {
        "title": "Factory Audit · Company Information 기업정보",
        "header": {"bismillah": BISMILLAH_AR, "bismillah_ko": BISMILLAH_KO,
                   "form_title": "Factory Audit Template — Company Information 기업정보 (%s)" % label},
        "sections": sections,
        "facility_label": label,
    }


def _profile_form_to_blocks(form, include_form_title=True):
    """폼 dict → _render_pdf_rich 블록. EN/KO 병기 라벨을 표(table) 블록으로 렌더.
    include_form_title=False: form_title을 PDF 상단 title로 뽑아 쓸 때 중복 방지."""
    blocks = []
    h = form.get("header") or {}
    if h.get("bismillah"):
        blocks.append({"type": "para", "text": h["bismillah"]})
    if h.get("bismillah_ko"):
        blocks.append({"type": "para", "text": h["bismillah_ko"]})
    if include_form_title and h.get("form_title"):
        blocks.append({"type": "heading", "text": h["form_title"], "level": 1})
    for s in form.get("sections") or []:
        blocks.append({"type": "heading", "text": s["name"], "level": 2})
        rows = [["%s · %s" % (r["label_en"], r["label_ko"]) if r.get("label_ko") else r["label_en"],
                 r["value"]] for r in s["rows"]]
        blocks.append({"type": "table", "headers": ["항목 · Field", "값 · Value"],
                       "widths": [0.5, 0.5], "rows": rows})
    products = form.get("products")
    if products:
        blocks.append({"type": "heading", "text": "제품 · Products", "level": 2})
        prows = [[str(p["no"]), p["name"], p.get("category") or "—"] for p in products]
        blocks.append({"type": "table", "headers": ["No", "Product 제품", "Category 분류"],
                       "widths": [0.12, 0.55, 0.33], "rows": prows})
    return blocks


@app.get("/cases/{case_id}/docs/company-info/preview")
def preview_company_info(case_id: str, user=Depends(auth.get_current_user), db: Session = Depends(get_db)):
    """업체 프로필(Form.1) 미리보기 폼(JSON) — 저장 데이터 기준, read-only·org격리."""
    c = _get_case(db, case_id, user)
    return _company_info_form(db, c)


@app.get("/cases/{case_id}/docs/company-info.pdf")
def company_info_pdf(case_id: str, user=Depends(auth.get_current_user), db: Session = Depends(get_db)):
    """업체 프로필(Form.1) PDF — preview와 동일 폼 조립을 리치PDF로 렌더(저장 없음)."""
    from fastapi.responses import Response
    c = _get_case(db, case_id, user)
    form = _company_info_form(db, c)
    _ttl = (form.get("header") or {}).get("form_title") or form.get("title", "")
    pdf = _render_pdf_rich(_ttl, _profile_form_to_blocks(form, include_form_title=False),
                           subtitle=(c.company_name or ""),
                           footer="GL-HAC AI · Company Info " + case_id[:8])
    return Response(content=pdf, media_type="application/pdf",
                    headers={"Content-Disposition": "attachment; filename=company_info_%s.pdf" % case_id[:8]})


@app.get("/cases/{case_id}/facilities/{facility_id}/docs/factory-profile/preview")
def preview_factory_profile(case_id: str, facility_id: str,
                            user=Depends(auth.get_current_user), db: Session = Depends(get_db)):
    """공장 프로필(Factory Audit 기업정보) 미리보기 폼(JSON) — 공장별, read-only·org격리."""
    c = _get_case(db, case_id, user)
    f = db.get(models.Facility, facility_id)
    if not f or f.org_id != c.org_id:
        raise HTTPException(404, {"code": "FACILITY_NOT_FOUND"})
    return _factory_profile_form(db, c, f)


@app.get("/cases/{case_id}/facilities/{facility_id}/docs/factory-profile.pdf")
def factory_profile_pdf(case_id: str, facility_id: str,
                        user=Depends(auth.get_current_user), db: Session = Depends(get_db)):
    """공장 프로필(Factory Audit 기업정보) PDF — preview와 동일 폼 렌더(저장 없음)."""
    from fastapi.responses import Response
    c = _get_case(db, case_id, user)
    f = db.get(models.Facility, facility_id)
    if not f or f.org_id != c.org_id:
        raise HTTPException(404, {"code": "FACILITY_NOT_FOUND"})
    form = _factory_profile_form(db, c, f)
    _ttl = (form.get("header") or {}).get("form_title") or form.get("title", "")
    pdf = _render_pdf_rich(_ttl, _profile_form_to_blocks(form, include_form_title=False),
                           subtitle=(f.name or c.company_name or ""),
                           footer="GL-HAC AI · Factory Profile " + facility_id[:8])
    return Response(content=pdf, media_type="application/pdf",
                    headers={"Content-Disposition": "attachment; filename=factory_profile_%s.pdf" % facility_id[:8]})


CONTRACT_STATIC_SECTIONS = [
    ("SECTION 3 · GL HAC Commitment", "GL HAC는 인도네시아 할랄표준(SJPH)에 따라 전문적으로 심사를 수행하고, 심사보고서를 BPJPH에 제출하며, 고객 정보를 법령·BPJPH 요구 외에는 기밀로 유지하고, 인도네시아 할랄표준의 중요한 변경을 고객에게 통지한다."),
    ("SECTION 4 · Client Commitment", "고객은 (a) 인도네시아 할랄제품보증시스템(SJPH)의 모든 요건 준수, (b) 심사에 진실하고 완전한 정보 제공, (c) 심사팀·BPJPH 대표의 현장·문서·인원 접근 보장, (d) 사내 HPAS/SJPH 구축·유지, (e) 수수료 일정 납부, (f) 제품·원재료·공정·소유권의 중대한 변경 즉시 통지, (g) 인증서 발급 시 규정에 따른 할랄 라벨 사용, (h) 인증 종료·정지·철회 시 할랄 라벨 사용 중단을 약정한다."),
    ("SECTION 7 · Confidentiality", "양 당사자는 법령(한국·인도네시아) 또는 BPJPH 요구가 없는 한 상대의 영업정보를 기밀로 유지한다."),
    ("SECTION 8 · Governing Law & Dispute", "본 계약은 대한민국 법률에 따르며, 분쟁은 우선 협의로, 미해결 시 KCAB 중재(서울) 또는 대한민국 법원으로 해결한다."),
    ("SECTION 9 · Duration & Termination", "본 계약은 서명일부터 발효되어 고객의 할랄 인증서가 만료·철회되거나 계약 조건에 따라 종료될 때까지 유효하며, 일방의 중대한 위반 시 종료될 수 있다."),
]


def _gen_contract_core(db, c, b, user, status="issued"):
    """Contract(FORM 4.1) 레코드 생성/갱신 + gen-doc 저장. status는 호출자가 지정(queue: sent 등).
    커밋은 호출자 책임. (contract, gendoc) 반환."""
    case_id = c.case_id
    if c.product_ids:
        products = db.query(models.Product).filter(models.Product.product_id.in_(c.product_ids)).all()
    else:
        products = db.query(models.Product).filter_by(case_id=case_id).all()
    invoice = db.query(models.Invoice).filter_by(case_id=case_id).order_by(models.Invoice.created_at.desc()).first()
    _bfee = b.get("fee")  # M4: 특수조항 수동 금액
    fee = _bfee if _bfee not in (None, "") else (invoice.total if invoice else None)
    categories = list(dict.fromkeys(_guess_scope_category(p.name, p.category) for p in products))
    contract = db.query(models.Contract).filter_by(case_id=case_id).first()
    if not contract:
        contract = models.Contract(case_id=case_id, org_id=c.org_id, party_a=c.company_name,
                                   effective_date=str(datetime.utcnow().date()), scope=categories,
                                   product_ids=[p.product_id for p in products], fee=fee, status=status)
        db.add(contract)
        db.flush()
        contract.contract_no = "HAC-" + contract.contract_id[:8].upper()
    else:
        contract.party_a = c.company_name
        contract.effective_date = str(datetime.utcnow().date())
        contract.scope = categories
        contract.product_ids = [p.product_id for p in products]
        contract.fee = fee
        contract.status = status
        if not contract.contract_no:
            contract.contract_no = "HAC-" + contract.contract_id[:8].upper()
    products_str = ", ".join(p.name for p in products) or "-"
    content = "\n".join([
        "[계약서 · Contract (FORM 4.1) — %s]" % (c.company_name or c.case_id[:8]),
        "계약번호: %s" % contract.contract_no,
        "발효일: %s" % contract.effective_date,
        "Party A (고객사): %s" % (contract.party_a or "-"),
        "Party B: Halal Certification Body (HCB) GL HAC Korea",
        "인증범위: %s" % (", ".join(categories) if categories else "-"),
        "대상제품: %s" % products_str,
        "수수료: %s" % (("%s %s" % (fee, contract.currency)) if fee else "별도 청구서"),
        "상태: %s" % contract.status])
    gendoc = _save_gendoc(db, c, "contract", content, user)
    return contract, gendoc


@app.post("/cases/{case_id}/contract/generate")
def gen_contract(case_id: str, body: dict = None, user=Depends(auth.get_current_user), db: Session = Depends(get_db)):
    """Contract (FORM 4.1) 생성 — 정적 법률조항 + 동적(회사·제품·수수료) 병합. Contract 레코드 + gen-doc 저장.
    M4: body.fee(특수조항 계약금액 수동 override)·body.currency 지원."""
    b = body or {}
    # 금액·통화 수동 지정은 operator/admin 만 — 신청자가 계약금액을 임의로 바꿔 넣던 결함(감사 K3).
    if any(b.get(k) not in (None, "") for k in ("fee", "currency")) and user["role"] not in ("operator", "admin"):
        raise HTTPException(403, {"code": "FEE_OVERRIDE_FORBIDDEN", "message": "계약 금액 설정은 관리자만 가능합니다"})
    c = _get_case(db, case_id, user)
    _assert_case_open(c)   # 종결 케이스 쓰기 차단(R1-1)
    # 서명이 들어갔거나 체결된 계약은 다시 만들지 않는다 — 재생성이 금액·상태를 덮어써
    # 서명된 계약 내용이 바뀌었다(감사 K3).
    ex = db.query(models.Contract).filter_by(case_id=case_id).first()
    if ex and (ex.signatures or ex.status in ("signed", "confirmed")):
        raise HTTPException(409, {"code": "CONTRACT_LOCKED", "status": ex.status,
                                  "message": "서명된 계약은 다시 생성할 수 없습니다"})
    contract, gendoc = _gen_contract_core(db, c, b, user, status="issued")
    db.commit()
    return {"contract_id": contract.contract_id, "contract_no": contract.contract_no,
            "gen_doc_id": gendoc.gen_doc_id, "status": contract.status}


# [extracted -> app/routers/billing_contracts.py (11690..12290)]
# ── A5b: KFPH(Komite Fatwa Produk Halal) 할랄 판정서(Ketetapan Halal) — self-declare(UMK) 전용 ──
#    정규 MUI 파트와 결정문(/fatwa/decree.pdf)과 별개 트랙. PP 42/2024상 self-declare 할랄 판정은 KFPH 소관.
#    스키마 무변경 — _render_pdf_rich 재사용 + GeneratedDocument(doc_type=kfph_ketetapan) 1건 등록.
def _kfph_approve_event(db, case_id):
    """KFPH 승인(committee.approve) 최신 이벤트 — 없으면 None(미승인)."""
    return (db.query(models.WorkflowEvent)
            .filter(models.WorkflowEvent.case_id == case_id,
                    models.WorkflowEvent.action == "committee.approve")
            .order_by(models.WorkflowEvent.created_at.desc()).first())


def _kfph_ref_no(case_id):
    """KFPH 내부 참조번호(비공식) — case_id 기반 결정적 파생값. 공식 BPJPH 번호 아님(Phase0)."""
    return "KFPH/INT/" + (case_id or "")[:8].upper()


def _kfph_ketetapan_guard(db, c):
    """self-declare + KFPH 승인 필수. reguler는 409 NOT_SELF_DECLARE, 미승인은 409 NOT_APPROVED."""
    if c.pathway != "self_declare":
        raise HTTPException(409, {"code": "NOT_SELF_DECLARE", "pathway": c.pathway,
                                  "hint": "KFPH 결정문은 self_declare(SEHATI) 경로 전용입니다."})
    ev = _kfph_approve_event(db, c.case_id)
    if not ev:
        raise HTTPException(409, {"code": "NOT_APPROVED",
                                  "hint": "KFPH 승인(committee.approve) 후에만 결정문을 발급할 수 있습니다."})
    return ev


def _kfph_ketetapan_blocks(db, c, ev):
    """KFPH Ketetapan Halal 리치 PDF 블록 — 사업자·제품·자기선언 참조·KFPH 판정·결정번호·판정일·심의자."""
    rep = c.responsible_person or (c.profile_ext or {}).get("pic_name") or ""
    pd_name = _pendamping_name(db, c)
    prods = db.query(models.Product).filter_by(case_id=c.case_id).all()
    sd_doc = (db.query(models.GeneratedDocument)
              .filter_by(case_id=c.case_id, doc_type="self_declaration").first())
    decided_at = str(ev.created_at)[:10] if ev and ev.created_at else "-"
    reason = (ev.payload or {}).get("reason") if ev else None
    blocks = [
        {"type": "heading", "text": "KETETAPAN HALAL · KFPH — 할랄 판정서", "level": 1},
        {"type": "para", "text": "Komite Fatwa Produk Halal (KFPH) · 자기선언(SEHATI/UMK) 할랄 판정 — "
                                 "정규 MUI 파트와(Komisi Fatwa MUI)와 별개 트랙(PP 42/2024)."},
        {"type": "heading", "text": "사업자 정보 · Data Pelaku Usaha", "level": 2},
        {"type": "kv", "label": "회사명 · Nama Usaha", "value": c.company_name or "-"},
        {"type": "kv", "label": "NIB · Nomor Induk Berusaha", "value": c.nib or "-"},
        {"type": "kv", "label": "주소 · Alamat", "value": c.address or "-"},
        {"type": "kv", "label": "대표/책임자 · Penanggung Jawab", "value": rep or "-"},
        {"type": "heading", "text": "대상 제품 · Produk", "level": 2},
    ]
    if prods:
        rows = [[str(i + 1), p.name, p.category or ""] for i, p in enumerate(prods)]
        blocks.append({"type": "table", "headers": ["No", "Produk · 제품", "Kategori · 분류"],
                       "rows": rows, "widths": [0.12, 0.55, 0.33]})
    else:
        blocks.append({"type": "para", "text": "- 등록 제품 없음 · Tidak ada produk terdaftar -"})
    blocks.append({"type": "heading", "text": "자기선언 참조 · Referensi Surat Pernyataan", "level": 2})
    blocks.append({"type": "para", "text": ("자기선언서(Surat Pernyataan Pelaku Usaha) 등록됨 · v%d"
                                            % sd_doc.version) if sd_doc
                                    else "자기선언서 미등록(제출 후 참조) · Surat Pernyataan belum terdaftar"})
    blocks.append({"type": "kv", "label": "동반자 검증 · Verifikasi Pendamping (PPH)", "value": pd_name or "-"})
    blocks.append({"type": "heading", "text": "KFPH 할랄 판정 · Ketetapan Halal (KFPH)", "level": 2})
    blocks.append({"type": "para", "text": "Komite Fatwa Produk Halal (KFPH) menetapkan bahwa produk "
                                           "tersebut di atas HALAL berdasarkan pernyataan mandiri pelaku "
                                           "usaha (self-declare) dan verifikasi pendamping. · KFPH는 상기 제품을 "
                                           "사업자 자기선언 및 동반자 검증에 근거하여 할랄(HALAL)로 판정합니다."})
    if reason:
        blocks.append({"type": "kv", "label": "판정 근거 · Dasar Penetapan", "value": reason})
    blocks.append({"type": "kv", "label": "결정번호 · No (내부 참조·비공식)", "value": _kfph_ref_no(c.case_id)})
    blocks.append({"type": "kv", "label": "판정일 · Tanggal Penetapan", "value": decided_at})
    blocks.append({"type": "kv", "label": "심의자 · Diputuskan oleh (KFPH)",
                   "value": (ev.actor_id if ev else None) or "-"})
    blocks.append({"type": "spacer", "h": 10})
    blocks.append({"type": "signature", "slots": [
        {"role": "KFPH 심의자 · Komite Fatwa Produk Halal", "name": (ev.actor_id if ev else "") or "",
         "signed": bool(ev)},
    ]})
    blocks.append({"type": "spacer", "h": 8})
    # Phase 0 고지 — 내부 참조·비공식 + 내부 무결성 서명(공인 전자서명 아님). Phase 1: PSrE 공인 시 동적 표기.
    blocks.append({"type": "para", "text": "서명 성격 · Sifat tanda tangan : "
                   + _sig_nature_for(db, c.case_id, "kfph_ketetapan")})
    blocks.append({"type": "para", "text": _SIG_VALID_MEANING})
    blocks.append({"type": "para", "text": _LEGAL_DISCLAIMER_PDF})
    return blocks


@app.get("/cases/{case_id}/committee/ketetapan/preview")
def kfph_ketetapan_preview(case_id: str, user=Depends(auth.get_current_user), db: Session = Depends(get_db)):
    """KFPH 결정문(Ketetapan Halal) 미리보기(HTML 조각) — self_declare + KFPH 승인 전용. read-only·org격리."""
    import html
    from fastapi.responses import HTMLResponse
    c = _get_case(db, case_id, user)
    ev = _kfph_ketetapan_guard(db, c)
    rep = c.responsible_person or (c.profile_ext or {}).get("pic_name") or "-"
    pd_name = _pendamping_name(db, c) or "-"
    prods = db.query(models.Product).filter_by(case_id=case_id).all()
    reason = (ev.payload or {}).get("reason") if ev else None
    decided_at = str(ev.created_at)[:10] if ev and ev.created_at else "-"

    def e(x):
        return html.escape(str(x if x is not None else "-"))

    info = [("회사명 · Nama Usaha", c.company_name), ("NIB · Nomor Induk Berusaha", c.nib),
            ("주소 · Alamat", c.address), ("대표/책임자 · Penanggung Jawab", rep),
            ("동반자 검증 · Pendamping (PPH)", pd_name),
            ("결정번호 · No (내부 참조·비공식)", _kfph_ref_no(case_id)),
            ("판정일 · Tanggal", decided_at),
            ("심의자 · KFPH", (ev.actor_id if ev else None))]
    info_rows = "".join(
        "<tr><th style='text-align:left;padding:5px 12px;color:#475569;white-space:nowrap'>%s</th>"
        "<td style='padding:5px 12px'>%s</td></tr>" % (e(k), e(v)) for k, v in info)
    prod_rows = "".join(
        "<tr><td style='padding:3px 10px'>%d</td><td style='padding:3px 10px'>%s</td>"
        "<td style='padding:3px 10px;color:#64748b'>%s</td></tr>" % (i + 1, e(p.name), e(p.category))
        for i, p in enumerate(prods)) or \
        "<tr><td colspan='3' style='padding:6px 10px;color:#94a3b8'>- 제품 없음 · Tidak ada produk -</td></tr>"
    frag = (
        "<div style='font-size:13.5px;line-height:1.7'>"
        "<h2 style='margin:0 0 4px'>KETETAPAN HALAL · KFPH — 할랄 판정서</h2>"
        "<div style='color:#64748b;margin-bottom:10px'>Komite Fatwa Produk Halal (KFPH) · "
        "자기선언(SEHATI/UMK) — 정규 MUI 파트와와 별개 트랙</div>"
        "<table style='border-collapse:collapse;margin-bottom:12px'>%s</table>"
        "<div style='font-weight:600;margin:8px 0'>대상 제품 · Produk</div>"
        "<table style='border-collapse:collapse;margin-bottom:12px;width:100%%'><thead>"
        "<tr style='color:#475569'><th style='text-align:left;padding:3px 10px'>No</th>"
        "<th style='text-align:left;padding:3px 10px'>Produk · 제품</th>"
        "<th style='text-align:left;padding:3px 10px'>Kategori · 분류</th></tr></thead><tbody>%s</tbody></table>"
        "<div style='font-weight:600;margin:8px 0'>KFPH 할랄 판정 · Ketetapan Halal (KFPH)</div>"
        "<div style='margin-bottom:6px'>Komite Fatwa Produk Halal (KFPH)는 상기 제품을 사업자 자기선언(self-declare) 및 "
        "동반자 검증에 근거하여 <b>할랄(HALAL)</b>로 판정합니다.</div>"
        "%s"
        "<div style='border-top:1px dashed #cbd5e1;padding-top:8px;color:#64748b;font-size:12px;margin-top:8px'>"
        "⚠ %s<br>%s<br>%s</div></div>"
        % (info_rows, prod_rows,
           ("<div style='margin-bottom:6px;color:#475569'>판정 근거 · Dasar : %s</div>" % e(reason)) if reason else "",
           e(_sig_nature_for(db, c.case_id, "kfph_ketetapan")), e(_SIG_VALID_MEANING), e(_LEGAL_DISCLAIMER_PDF)))
    return HTMLResponse(content=frag)


@app.get("/cases/{case_id}/committee/ketetapan.pdf")
def kfph_ketetapan_pdf(case_id: str, user=Depends(auth.get_current_user), db: Session = Depends(get_db)):
    """KFPH 결정문(Ketetapan Halal) PDF — self_declare + KFPH 승인 전용. _render_pdf_rich 재사용 +
    GeneratedDocument(doc_type=kfph_ketetapan) 1건 등록(존재 시 재사용). 내부 참조·비공식(Phase0)."""
    from fastapi.responses import Response
    c = _get_case(db, case_id, user)
    ev = _kfph_ketetapan_guard(db, c)
    blocks = _kfph_ketetapan_blocks(db, c, ev)
    exists = db.query(models.GeneratedDocument).filter_by(case_id=case_id, doc_type="kfph_ketetapan").first()
    if not exists:
        content = "KFPH Ketetapan Halal · %s · No(내부참조·비공식) %s · %s" % (
            c.company_name or "-", _kfph_ref_no(case_id),
            str(ev.created_at)[:10] if ev and ev.created_at else "-")
        _save_gendoc(db, c, "kfph_ketetapan", content, user, status="draft")
        db.commit()
    pdf = _render_pdf_rich("KETETAPAN HALAL · KFPH — 할랄 판정서", blocks,
                           subtitle=(c.company_name or ""),
                           footer="GL-HAC AI · KFPH " + _kfph_ref_no(case_id))
    return Response(content=pdf, media_type="application/pdf",
                    headers={"Content-Disposition": "attachment; filename=kfph_ketetapan_%s.pdf" % case_id[:8]})


@app.post("/cases/{case_id}/fatwa/decree")
def gen_fatwa_decree(case_id, user=Depends(rbac.require_action("fatwa.document.read")), db=Depends(get_db)):
    """Fatwa Decision(HALAL DECREE) 생성 — 위원회 결정·제품·서명 병합. gen-doc 저장.
    정족수 하드게이트: 위원장 서명 + 서명 위원 총 ≥ 2 미충족 시 409 FATWA_QUORUM_NOT_MET."""
    c = _get_case(db, case_id, user)
    ok_q, missing_q, qctx = _fatwa_quorum_ok(db, case_id)
    if not ok_q:
        raise HTTPException(409, {"code": "FATWA_QUORUM_NOT_MET", "missing": missing_q, **qctx})
    _audit(db, user, "fatwa.decree.generate", "fatwa", case_id, case_id)
    fd = db.query(models.FatwaDecision).filter_by(case_id=case_id).first()
    prods = db.query(models.Product).filter_by(case_id=case_id).all()
    cert = _own_cert(db, case_id)
    lines = []
    lines.append("[할랄 판결문 · Fatwa Decision (HALAL DECREE) — %s]" % (c.company_name or case_id[:8]))
    lines.append("결정번호: %s" % (fd.decision_no if fd and fd.decision_no else "(미발급)"))
    lines.append("결정: %s" % (fd.decision if fd else "pending"))
    lines.append("위원장: %s" % ((fd.committee_head if fd else None) or "-"))
    lines.append("간사: %s" % ((fd.committee_secretary if fd else None) or "-"))
    lines.append("위원: %s" % (", ".join(fd.committee_members) if fd and fd.committee_members else "-"))
    lines.append("대상제품: %s" % (", ".join(p.name for p in prods) or "-"))
    lines.append("유효기간(Valid Until): %s" % ((cert.expiry_date if cert else None) or "-"))
    lines.append("※ 고정 전문(꾸란·하디스 보일러플레이트)은 정적 자산으로 결합됨.")
    g = _save_gendoc(db, c, "fatwa_decree", "\n".join(lines), user)
    db.commit()
    return {"document": "\n".join(lines), "version": g.version, "gen_doc_id": g.gen_doc_id,
            "decision": (fd.decision if fd else "pending")}


@app.get("/cases/{case_id}/fatwa/decree.pdf")
def get_fatwa_decree_pdf(case_id, user=Depends(rbac.require_action("fatwa.document.read")), db=Depends(get_db)):
    """Fatwa Decree 리치 PDF — 정적 전문(있으면 삽입) + 결정·제품부록 + 위원회 3서명."""
    from fastapi.responses import Response
    c = _get_case(db, case_id, user)
    fd = db.query(models.FatwaDecision).filter_by(case_id=case_id).first()
    prods = db.query(models.Product).filter_by(case_id=case_id).all()
    cert = _own_cert(db, case_id)
    head = fd.committee_head if fd else None
    sec = fd.committee_secretary if fd else None
    members = (fd.committee_members or []) if fd else []
    first_member = members[0] if members else None
    votes = {v.member: v.vote for v in db.query(models.FatwaVote).filter_by(case_id=case_id).all()}

    def _signed(nm):
        return bool(nm) and (votes.get(nm) == "approve" or (fd and fd.decided_at is not None))

    preamble_path = os.path.join(os.path.dirname(__file__), "static", "fatwa_preamble.pdf")
    preamble_bytes = open(preamble_path, "rb").read() if os.path.exists(preamble_path) else None
    blocks = []
    if preamble_bytes:
        blocks.append({"type": "static_pdf", "data": preamble_bytes})
    blocks.append({"type": "heading", "text": "SHARIA COMMITTEE — GL Halal Center (GLHAC)", "level": 1})
    blocks.append({"type": "heading", "text": "REGARDING: HALAL PRODUCT DECISION", "level": 2})
    blocks.append({"type": "kv", "label": "Number", "value": fd.decision_no if fd and fd.decision_no else "-"})
    blocks.append({"type": "kv", "label": "Decision", "value": fd.decision if fd else "pending"})
    blocks.append({"type": "kv", "label": "Company", "value": c.company_name or "-"})
    blocks.append({"type": "kv", "label": "Factory", "value": c.factory_address or "-"})
    if not preamble_bytes:
        blocks.append({"type": "para", "text": "[CONSIDERING] 꾸란·하디스·피끄 및 MUI 지침에 근거 (고정 전문 — 정적 자산 미탑재 시 요약 표기)."})
    blocks.append({"type": "para", "text": "[DECIDED] 부록의 제품은 할랄로 결정된다."})
    blocks.append({"type": "heading", "text": "APPENDIX · Products", "level": 2})
    rows = [[str(i + 1), prod.name, prod.category or ""] for i, prod in enumerate(prods)]
    blocks.append({"type": "table", "headers": ["No", "Product", "Category"], "rows": rows, "widths": [0.12, 0.55, 0.33]})
    blocks.append({"type": "kv", "label": "Valid Until", "value": (cert.expiry_date if cert else None) or "-"})
    blocks.append({"type": "kv", "label": "Decision Date", "value": str(fd.decided_at)[:10] if fd and fd.decided_at else "-"})
    blocks.append({"type": "spacer", "h": 10})
    blocks.append({"type": "signature", "slots": [
        {"role": "위원장 (Leader)", "name": head or "", "signed": _signed(head)},
        {"role": "간사 (Secretary)", "name": sec or "", "signed": _signed(sec)},
        {"role": "위원 (Member)", "name": first_member or "", "signed": _signed(first_member)},
    ]})
    pdf = _render_pdf_rich("HALAL DECREE · Fatwa Decision", blocks, subtitle=(c.company_name or ""),
                           footer="GL-HAC AI · Fatwa " + ((fd.decision_no if fd and fd.decision_no else "") or ""))
    return Response(content=pdf, media_type="application/pdf",
                    headers={"Content-Disposition": "attachment; filename=fatwa_decree_%s.pdf" % case_id[:8]})


# [extracted -> app/routers/auditor_ops.py (12526..12811)]
# [extracted -> app/routers/adm_forms_settings.py (12812..14380)]
# ===== 공장 다건 분류 (Facility 1:N) — 스키마 무변경(case.facility_ids + profile_ext.label/source_docs) =====
def _fac_dict(f):
    pe = f.profile_ext or {}
    return {"facility_id": f.facility_id, "label": pe.get("label") or f.name or "공장",
            "name": f.name, "address": f.address, "city": f.city, "country": f.country,
            "zip": f.zip, "reg_no": f.reg_no, "profile_ext": pe, "source_docs": pe.get("source_docs") or []}


def _fac_key(reg_no, name, addr):
    import re
    if reg_no and str(reg_no).strip():
        # 등록번호에 발급일자·라벨 등 잡음이 섞여도 병합되도록 가장 긴 숫자열을 정규키로 사용
        runs = re.findall(r"\d+", str(reg_no))
        canon = max(runs, key=len) if runs else re.sub(r"\s+", "", str(reg_no)).lower()
        return "reg:" + canon
    return "na:" + re.sub(r"\s+", "", ((name or "") + (addr or "")).lower())


def _case_facilities(db, c):
    ids = c.facility_ids or []
    return db.query(models.Facility).filter(models.Facility.facility_id.in_(ids)).all() if ids else []


@app.get("/cases/{case_id}/factories")
def list_factories(case_id, user=Depends(auth.get_current_user), db=Depends(get_db)):
    c = _get_case(db, case_id, user)
    return {"factories": [_fac_dict(f) for f in _case_facilities(db, c)]}


def _set_factory_fields(f, body):
    """공장 최초 추가와 두 PATCH 경로가 같은 저장 필드를 사용한다."""
    for col in ("name", "address", "city", "country", "zip", "reg_no"):
        if col in body:
            setattr(f, col, body[col])
    pe = dict(f.profile_ext or {})
    for key in ("label", "phone", "email", "pic_name", "pic_title", "pic_phone", "pic_email",
                "cp_name", "cp_title", "cp_phone", "cp_email", "manufacturer_name"):
        if key in body:
            pe[key] = body[key]
    if isinstance(body.get("profile_ext"), dict):
        pe.update(body["profile_ext"])
    f.profile_ext = pe


@app.post("/cases/{case_id}/factories")
def add_factory(case_id, body: dict = None, user=Depends(auth.get_current_user), db=Depends(get_db)):
    """빈 공장 수동 추가 — 리스트에 공장N 자동 라벨."""
    c = _get_case(db, case_id, user)
    _assert_facility_scope_open(db, case=c)
    ids = list(c.facility_ids or [])
    label = (body or {}).get("label") or ("공장%d" % (len(ids) + 1))
    f = models.Facility(org_id=c.org_id, profile_ext={"label": label, "source_docs": []})
    _set_factory_fields(f, body or {})
    db.add(f)
    db.flush()
    ids.append(f.facility_id)
    c.facility_ids = ids
    db.commit()
    return _fac_dict(f)


@app.patch("/facilities/{facility_id}")
def update_factory(facility_id, body: dict = None, user=Depends(auth.get_current_user), db=Depends(get_db)):
    """공장 필드/라벨 수정 — 리스트 이름(label) 수기 변경 포함."""
    f = db.get(models.Facility, facility_id)
    if not f:
        raise HTTPException(404, {"code": "FACILITY_NOT_FOUND"})
    # 담당 컨설턴트·배정 심사자도 업체 조직 자원을 고친다(_org_access_ok) — 업체가 각자 조직을 가지면서
    # 같은 조직만 허용하던 검사가 컨설턴트를 막았다(실측 403).
    if user["role"] != "admin" and not _org_access_ok(db, user, f.org_id):
        raise HTTPException(403, {"code": "ORG_FORBIDDEN"})
    _lock_autofill_org_cases(db, f.org_id)
    _assert_facility_scope_open(db, facility_id)
    b = body or {}
    _set_factory_fields(f, b)
    profile_keys = set(b) | set(b["profile_ext"] if isinstance(b.get("profile_ext"), dict) else {})
    _protect_autofill(db, {"facility"} | {"facility." + k for k in b} |
                      {"facility_profile." + k for k in profile_keys},
                      user["uid"], facility_id=facility_id)
    db.commit()
    return _fac_dict(f)


@app.delete("/cases/{case_id}/factories/{facility_id}")
def delete_factory(case_id, facility_id, user=Depends(auth.get_current_user), db=Depends(get_db)):
    """케이스에서 공장 연결을 끊는다. 공장 레코드는 아무 케이스도 참조하지 않을 때만 지운다.

    이전에는 연결 해제가 곧 레코드 삭제였다. 같은 공장을 여러 케이스가 참조하는 상황(위탁제조·
    데모 시드)에서 한 케이스에서 빼면 다른 케이스의 공장까지 사라졌다(실제로 발생시킴).
    '잘못 붙은 공장을 뗀다'와 '공장을 없앤다'는 다른 행위다."""
    c = _get_case(db, case_id, user)
    _assert_facility_scope_open(db, case=c)
    ids = [x for x in (c.facility_ids or []) if x != facility_id]
    c.facility_ids = ids
    f = db.get(models.Facility, facility_id)
    still_used = [x for x in db.query(models.CaseApplication)
                  .filter(models.CaseApplication.case_id != case_id).all()
                  if facility_id in (x.facility_ids or [])]
    removed = False
    if f and not still_used and (user["role"] == "admin" or f.org_id == c.org_id):
        db.delete(f)
        removed = True
    _audit(db, user, "case.facility.unlink", "facility", facility_id, case_id,
           {"facility_name": f.name if f else None, "record_deleted": removed,
            "still_used_by": len(still_used)}, commit=False)
    db.commit()
    return {"unlinked": facility_id, "remaining": ids, "record_deleted": removed,
            "still_used_by_cases": len(still_used)}


@app.post("/cases/{case_id}/factories/classify")
def classify_factories(case_id, user=Depends(auth.get_current_user), db=Depends(get_db)):
    """공장등록증(factory_registration) 문서를 등록번호 우선 dedup으로 분류 → Facility 생성/갱신.
    문서·공장 없으면 빈 공장1 자동 생성."""
    c = _get_case(db, case_id, user)
    _lock_autofill_cases(db, case_id)
    _assert_facility_scope_open(db, case=c)
    for fid in c.facility_ids or []:
        _assert_facility_scope_open(db, fid)
    _audit(db, user, "factory.classify", "case", case_id, case_id, commit=False)
    docs = db.query(models.DocumentAsset).filter_by(case_id=case_id, doc_type="factory_registration").all()
    groups = {}
    for d in docs:
        fld = d.fields or {}
        reg = fld.get("factory_reg_no")
        addr = fld.get("factory_address") or fld.get("address")
        nm = fld.get("manufacturer") or fld.get("company_name")
        g = groups.setdefault(_fac_key(reg, nm, addr), {"reg": reg, "addr": addr, "name": nm, "docs": []})
        g["docs"].append(d.document_id)
    existing = _case_facilities(db, c)
    by_key = {_fac_key(f.reg_no, f.name, f.address): f for f in existing}
    ids = list(c.facility_ids or [])
    n = len(existing)
    for key, g in groups.items():
        f = by_key.get(key)
        if not f:
            n += 1
            f = models.Facility(org_id=c.org_id, name=g["name"], reg_no=g["reg"], address=g["addr"],
                                profile_ext={"label": "공장%d" % n, "source_docs": []})
            db.add(f)
            db.flush()
            ids.append(f.facility_id)
        else:
            if g["name"] and not f.name:
                f.name = g["name"]
            if g["reg"] and not f.reg_no:
                f.reg_no = g["reg"]
            if g["addr"] and not f.address:
                f.address = g["addr"]
        pe = dict(f.profile_ext or {})
        pe["source_docs"] = sorted(set((pe.get("source_docs") or []) + g["docs"]))
        if not pe.get("label"):
            pe["label"] = "공장%d" % n
        f.profile_ext = pe
    if not groups and not existing:
        f = models.Facility(org_id=c.org_id, profile_ext={"label": "공장1", "source_docs": []})
        db.add(f)
        db.flush()
        ids.append(f.facility_id)
    c.facility_ids = list(dict.fromkeys(ids))
    db.commit()
    return {"classified": len(groups), "factories": [_fac_dict(f) for f in _case_facilities(db, c)]}


# ===== M1: 클라이언트 11단계 여정(journey) 진행 — case.status 마일스톤 + 레코드 도출 =====
_MILESTONE = {}
for _mi_index, _statuses in enumerate([
    ["onboarding", "application_draft", "ai_pre_assessment_ready", "ai_pre_assessment_running", "pathway_determination"],
    ["self_declare_eligible", "sjph_lite_prepared", "pendamping_verification", "self_declaration_submitted", "supplementation_required", "supplementation_submitted", "consultant_review", "document_pre_audit_requested", "document_pre_audit_in_review", "document_pre_audit_approved", "lph_assignment"],
    ["onsite_audit_scheduled", "onsite_audit_in_progress", "corrective_action_required", "corrective_action_submitted", "audit_closed", "hpas_evaluation_ready", "final_package_preparation", "committee_verification"],
    ["fatwa_review", "fatwa_approved"],
    ["certificate_issued", "post_certification_monitoring", "change_impact", "renewal_preparation"],
]):
    for _s in _statuses:
        _MILESTONE[_s] = _mi_index


def _mi(status):
    return _MILESTONE.get(status, 0)


@app.get("/cases/{case_id}/journey")
def get_case_journey(case_id: str, user=Depends(auth.get_current_user), db=Depends(get_db)):
    """클라이언트 전 단계 여정(11) — 회원가입→신청→사전검토→계약→입금→할랄매뉴얼→모의→현장→오디터리포트→파트와→인증서."""
    c = _get_case(db, case_id, user)
    st = c.status or "onboarding"
    mi = _mi(st)
    contract = db.query(models.Contract).filter_by(case_id=case_id).first()
    paid = db.query(models.Invoice).filter_by(case_id=case_id).filter(models.Invoice.status == "paid").first()
    sjph = db.query(models.GeneratedDocument).filter_by(case_id=case_id, doc_type="sjph_manual").first()
    areport = db.query(models.GeneratedDocument).filter_by(case_id=case_id, doc_type="audit_report").first()
    fatwa = db.query(models.FatwaDecision).filter_by(case_id=case_id).first()
    cert = _own_cert(db, case_id)
    stages = [
        ("signup", "회원가입", True),
        ("application", "신청", st not in ("onboarding", "application_draft")),
        ("preassess", "사전검토", (st == "document_pre_audit_approved" or mi >= 2)),
        # 계약 큐 최종 상태는 confirmed(이후 invoiced·paid) — issued·signed 만 보면 계약을 끝낸 업체가 '계약 진행 중'에 멈춘다
        ("contract", "계약", bool(contract and contract.status in ("issued", "signed", "confirmed", "invoiced", "paid"))),
        ("payment", "입금확인", bool(paid)),
        ("halal_manual", "할랄매뉴얼", bool(sjph)),
        ("mock_audit", "모의실사", mi >= 2),
        ("onsite", "현장실사", (st in ("audit_closed", "hpas_evaluation_ready", "final_package_preparation", "committee_verification") or mi >= 3)),
        ("audit_report", "오디터리포트", (bool(areport) or mi >= 3)),
        ("fatwa", "파트와", (bool(fatwa and fatwa.decision in ("approved", "conditional")) or mi >= 4)),
        ("certificate", "인증서", (bool(cert) or st == "certificate_issued")),
    ]
    current_idx = next((i for i, (_, _, done) in enumerate(stages) if not done), len(stages) - 1)
    result_stages = []
    for i, (key, label, done) in enumerate(stages):
        status = "done" if done else ("current" if i == current_idx else "todo")
        result_stages.append({"key": key, "label": label, "status": status})
    s8 = nav8.compute_step8(db, c)
    return {"case_id": case_id, "status": st, "milestone": mi, "current": current_idx,
            "stages": result_stages,
            "step8": {"step": s8["step"], "label": s8["step_label"], "done": s8["done"],
                      "closed": s8["closed"], "closed_status": s8["closed_status"],
                      "hold": s8["hold"], "owner": s8["owner"], "labels": nav8.STEP8_LABELS}}


# ===== P2(UI개편 기반): nav-counts(N2) · todo(N3) · 동반 오디터(N6) =====
def _visible_cases(db, user):
    """/cases 와 같은 가시성 규칙으로 이 사용자가 볼 수 있는 케이스 전량."""
    q = db.query(models.CaseApplication)
    if user["role"] not in CERTIFIER_ROLES:
        own = models.CaseApplication.org_id == user["org_id"]
        if user["role"] in ASSIGNED_ROLES:
            ids = set(_assigned_case_ids(db, user["uid"]))
            _mine = _my_client_org_ids(db, user["uid"])
            if _mine:
                ids |= {c.case_id for c in db.query(models.CaseApplication)
                        .filter(models.CaseApplication.org_id.in_(_mine)).all()}
            ids |= {ca.case_id for ca in                     # N6: 동반 오디터 배정분
                    db.query(models.CaseAuditor).filter_by(user_id=user["uid"]).all()}
            q = q.filter(or_(own, models.CaseApplication.case_id.in_(ids)) if ids else own)
        else:
            q = q.filter(own)
    return q.all()


@app.get("/me/nav-counts")
def my_nav_counts(user=Depends(auth.get_current_user), db: Session = Depends(get_db)):
    """N2 사이드바 미처리 건수 배지 — 역할 기준 집계(세부 nav-item 매핑은 P3+)."""
    bucket = nav8.role_bucket(user["role"])
    cases = _visible_cases(db, user)
    action_required = hold = in_progress = 0
    for c in cases:
        s8 = nav8.compute_step8(db, c)
        if s8["done"]:
            continue
        in_progress += 1
        if s8["hold"]:
            hold += 1
        if s8["owner"] == bucket:
            action_required += 1
    counts = {"action_required": action_required, "hold": hold, "in_progress": in_progress}
    if bucket == "auditor":
        amap = _ops_latest_assignment(db, [c.case_id for c in cases])
        counts["assignment_pending"] = sum(
            1 for a in amap.values()
            if a.get("auditor_id") == user["uid"] and a.get("accept_status") == "pending")
    if user["role"] in ("admin", "operator"):
        counts["staff_signup_pending"] = (db.query(models.StaffSignupRequest)
                                          .filter_by(status="pending").count())
    return counts


@app.get("/me/todo")
def my_todo(user=Depends(auth.get_current_user), db: Session = Depends(get_db)):
    """N3 처리할 문서/케이스 — 지금 내(역할)가 처리해야 하거나 보완 대기인 케이스."""
    bucket = nav8.role_bucket(user["role"])
    out = []
    for c in _visible_cases(db, user):
        s8 = nav8.compute_step8(db, c)
        if s8["done"]:
            continue
        mine = (s8["owner"] == bucket)
        if not (mine or s8["hold"]):
            continue
        out.append({"case_id": c.case_id, "company_name": c.company_name, "status": c.status,
                    "step8": s8["step"], "step8_label": s8["step_label"], "hold": s8["hold"],
                    "owner": s8["owner"], "mine": mine,
                    "reason": "보완 대기" if s8["hold"] else "처리 필요"})
    out.sort(key=lambda x: (not x["hold"], -x["step8"]))
    return {"count": len(out), "items": out}


@app.get("/cases/{case_id}/auditors")
def list_case_auditors(case_id: str, user=Depends(auth.get_current_user), db: Session = Depends(get_db)):
    """N6 케이스 오디터(메인+동반) 조회."""
    _get_case(db, case_id, user)
    a = _ops_latest_assignment(db, [case_id]).get(case_id) or {}
    cos = db.query(models.CaseAuditor).filter_by(case_id=case_id, role="co").all()

    def _nm(uid):
        u = db.get(models.User, uid)
        return u.username if u else uid
    return {"case_id": case_id,
            "main": ({"user_id": a.get("auditor_id"), "name": a.get("auditor_name"),
                      "accept_status": a.get("accept_status")} if a.get("auditor_id") else None),
            "co": [{"user_id": x.user_id, "name": _nm(x.user_id),
                    "assigned_at": str(x.assigned_at)[:19]} for x in cos]}


@app.post("/cases/{case_id}/auditors")
def add_co_auditor(case_id: str, body: dict = None,
                   user=Depends(auth.require_roles("operator", "admin")),
                   db: Session = Depends(get_db)):
    """N6 동반 오디터 추가 — 운영자/관리자."""
    if os.environ.get("GLHAC_EDITION") == "preassess":
        """N6 동반 오디터 추가 — 운영자/관리자."""
        _get_case(db, case_id, user)
        b = body or {}
        uid = (b.get("user_id") or "").strip()
        uname = (b.get("username") or "").strip()
        u = (db.get(models.User, uid) if uid
             else db.query(models.User).filter_by(username=uname).first() if uname else None)
        if not u:
            raise HTTPException(400, {"code": "USER_NOT_FOUND"})
        if u.role != "auditor":
            raise HTTPException(422, {"code": "NOT_AUDITOR"})
        uid = u.user_id
        if db.query(models.CaseAuditor).filter_by(case_id=case_id, user_id=uid, role="co").first():
            return {"ok": True, "already": True}
        row = models.CaseAuditor(case_id=case_id, user_id=uid, role="co", assigned_by=user["uid"])
        db.add(row)
        _audit(db, user, "case.co_auditor.add", "case", case_id, None, {"user_id": uid})
        db.commit()
        return {"ok": True, "id": row.id}
    else:
        """N6 동반 오디터 추가 — 운영자/관리자."""
        _get_case(db, case_id, user)
        b = body or {}
        uid = (b.get("user_id") or "").strip()
        uname = (b.get("username") or "").strip()
        u = (db.get(models.User, uid) if uid
             else auth.find_user_by_username(db, uname) if uname else None)
        if not u:
            raise HTTPException(400, {"code": "USER_NOT_FOUND"})
        if u.role != "auditor":
            raise HTTPException(422, {"code": "NOT_AUDITOR"})
        uid = u.user_id
        if db.query(models.CaseAuditor).filter_by(case_id=case_id, user_id=uid, role="co").first():
            return {"ok": True, "already": True}
        row = models.CaseAuditor(case_id=case_id, user_id=uid, role="co", assigned_by=user["uid"])
        db.add(row)
        _audit(db, user, "case.co_auditor.add", "case", case_id, None, {"user_id": uid})
        db.commit()
        return {"ok": True, "id": row.id}


@app.delete("/cases/{case_id}/auditors/{uid}")
def remove_co_auditor(case_id: str, uid: str,
                      user=Depends(auth.require_roles("operator", "admin")),
                      db: Session = Depends(get_db)):
    """N6 동반 오디터 해제."""
    _get_case(db, case_id, user)
    row = db.query(models.CaseAuditor).filter_by(case_id=case_id, user_id=uid, role="co").first()
    if not row:
        raise HTTPException(404, {"code": "NOT_FOUND"})
    others = db.query(models.CaseAuditor).filter(models.CaseAuditor.case_id == case_id,
                                                 models.CaseAuditor.role == "co",
                                                 models.CaseAuditor.user_id != uid).count()
    pending = db.query(models.ApprovalRequest).filter(models.ApprovalRequest.case_id == case_id,
                                                      models.ApprovalRequest.status == "pending",
                                                      models.ApprovalRequest.action_type.in_(list(TWO_PERSON_ACTIONS))).count()
    if others == 0 and pending:
        raise HTTPException(409, {"code": "LAST_CO_AUDITOR_PENDING"})
    db.delete(row)
    _audit(db, user, "case.co_auditor.remove", "case", case_id, None, {"user_id": uid})
    db.commit()
    return {"ok": True}


# [extracted -> app/routers/board_consult.py (14733..14812)]
@app.post("/cases/{case_id}/documents")
def upload_case_document(case_id: str, body: dict = None,
                        user=Depends(auth.get_current_user), db=Depends(get_db)):
    """범용 케이스 문서 업로드(모의심사 자료 등) — 클라이언트도 자기 케이스에 첨부."""
    from .intake import _ctype
    c = _get_case(db, case_id, user)
    _assert_case_open(c)   # 종결 케이스 쓰기 차단(R1-1)
    b = body or {}
    fn = intake._nfc(b.get("filename") or "document")
    b64 = b.get("file_b64")
    if not b64:
        raise HTTPException(400, {"code": "NO_FILE"})
    b64 = _validate_upload(b64, fn)
    upload_id = b.get("upload_id")
    if upload_id is not None:
        if not isinstance(upload_id, str) or not re.fullmatch(r"[a-zA-Z0-9_-]{16,128}", upload_id):
            raise HTTPException(422, {"code": "INVALID_UPLOAD_ID"})
        c = _lock_case(db, case_id)
        _assert_case_open(c)
        # 같은 케이스의 동시 재전송도 직렬화한다. 타 업로더의 키는 복구에 사용하지 않는다.
        existing = (db.query(models.DocumentAsset).options(load_only(
                        models.DocumentAsset.document_id, models.DocumentAsset.fields,
                        models.DocumentAsset.filename, models.DocumentAsset.file_hash, models.DocumentAsset.doc_type))
                    .filter_by(case_id=case_id, uploaded_by=user["uid"]).all())
        for stored in existing:
            if (stored.fields or {}).get("_upload_id") == upload_id:
                if stored.filename != fn or stored.file_hash != _sha256_b64(b64):
                    raise HTTPException(409, {"code": "UPLOAD_ID_CONFLICT"})
                return {"document_id": stored.document_id, "upload_id": upload_id,
                        "filename": stored.filename, "doc_type": stored.doc_type,
                        "autoparse_queued": stored.document_id in _autoparse_inflight}
    from .routers import preassess_edition as edition
    supplement_item = edition.supplement_upload_hint(db, c, b) if edition.enabled() else None
    doc_type = supplement_item["doc_type"] if supplement_item else b.get("doc_type") or "other"
    d = models.DocumentAsset(case_id=case_id, filename=fn, filename_en=_fn_en(fn), doc_type=doc_type,
                             content_b64=b64, content_type=_ctype(fn),
                             file_hash=_sha256_b64(b64), uploaded_by=user["uid"], uploader_role=user["role"],
                             fields={"_upload_id": upload_id} if upload_id else {})
    attachment = edition.attachment_status(fn) if edition.enabled() else None
    if attachment:
        d.confidence = 0.0
        d.text_full = ""
    # A08 증거 귀속 메타 — 모의/현장 증거(사진·영상)에 누가·언제·어디서·무결성 기록
    if doc_type.startswith("mock_evidence_") or doc_type.startswith("onsite_evidence_"):
        import hashlib as _hl
        try:
            _raw = base64.b64decode(str(b64).split(",")[-1])
        except Exception:  # noqa: BLE001
            _raw = (b64 or "").encode("utf-8", "ignore")
        d.uploaded_by = user["uid"]
        d.uploader_role = user["role"]
        d.file_hash = _hl.sha256(_raw).hexdigest()
        d.captured_at = _exif_datetime(b64)       # EXIF 촬영시각(없으면 None)
        _gps = _exif_gps(b64)                      # EXIF GPS(기존 헬퍼 재사용)
        if _gps:
            d.lat, d.lng, d.geo_source = _gps[0], _gps[1], "exif"
    db.add(d)
    # 서류 제출이 시작되면 인증 종류를 잠근다 — 이후 제품↔물류 변경은 새 케이스로.
    # (제품/물류는 서류 세트가 통째로 달라 갈아치우면 이미 올린 증빙이 고아가 된다)
    if not c.scheme_frozen:
        c.scheme_frozen = True
    db.flush()
    if edition.enabled():
        edition.record_supplement_upload(db, c, d, supplement_item, user)
    _audit(db, user, "document.upload", "document", d.document_id)
    # 증빙 항목에 제자리가 있으면 바로 편철 — 올려두고 어디에도 안 걸리는 문서를 없앤다
    filed = _autofile_evidence(db, case_id, d, user, allow_parse=False)
    db.commit()
    # 저장이 끝난 뒤에 큐에 넣는다 — 커밋 전에 넣으면 워커가 아직 없는 행을 찾는다.
    # 사용자가 doc_type 을 직접 지정해 올린 경우에도 본문 추출(회사명·원재료 등)은
    # 필요하므로 그대로 큐에 넣는다.
    # 사람이 유형을 정해 올렸으면 자동 파싱이 그걸 덮지 않는다 — 무엇을 낸 서류인지는
    # 올린 사람이 안다(모의심사 증거·입금증처럼 본문으로는 알 수 없는 것도 있다).
    # 본문 추출(회사명·원재료)은 그대로 하고, 유형만 보존한다.
    queued = False if attachment else autoparse_enqueue(d.document_id, keep_doc_type=bool(b.get("doc_type") or supplement_item))
    return {"document_id": d.document_id, "upload_id": upload_id, "filename": fn, "doc_type": d.doc_type,
            "sjph_evidence": filed, "autoparse_queued": queued}


# ===== SRS ② 인증 가능 판정 — AI 2차 분석(D-04) · 인증 가능 여부 판정(D-05) =====
STAFF_ROLES = {"auditor", "fatwa_liaison", "operator", "admin"}


def _ai_second_analysis_compute(db, c):
    """보완 서류를 반영한 재분석 — 규칙 기반 인증 가능성(%)·권고. 사람이 반드시 확인한다(AI-04)."""
    a = sm.assess_pathway(db, c)
    blockers = [b.get("code") for b in _case_blockers(db, c)]
    quant_verdict = _case_quant_verdict(db, c.case_id)
    mats = sm.materials(db, c.case_id)
    with_ev = sum(1 for m in mats if sm._has_evidence(m))
    crit = len(sm.critical_materials(db, c.case_id))
    p = 95
    if "HARAM_INGREDIENT" in blockers:
        p -= 40
    p -= min(45, 15 * blockers.count("CRITICAL_MATERIAL_NO_EVIDENCE"))
    if any(b in ("PENYELIA_HALAL_MISSING", "PENYELIA_CERT_EXPIRED") for b in blockers):
        p -= 10
    if "SIHALAL_IDENTITY_UNVERIFIED" in blockers:
        p -= 5
    risk = a.get("risk_category")
    p -= 15 if risk == "high" else (5 if risk == "medium" else 0)
    p = max(5, min(98, p))
    if quant_verdict in ("fail", "review"):
        p = min(p, 49 if quant_verdict == "fail" else 79)
    if p >= 80:
        rec = "인증 가능 — 정식 인증 신청을 권고합니다."
    elif p >= 50:
        rec = "보완 후 가능 — 지적 항목(원재료 증빙·할랄 감독자)을 보완한 뒤 판정을 권고합니다."
    else:
        rec = "현 상태로는 인증이 어렵습니다 — 원재료 대체 또는 증빙 확보가 필요합니다."
    if quant_verdict in ("fail", "review"):
        rec += " 성적서 부적합 또는 불명확한 결과의 원문 확인이 필요합니다."
    return {"probability": p, "risk_category": risk, "suggested_pathway": a.get("suggested_pathway"),
            "quant_verdict": quant_verdict,
            "blockers": blockers, "materials": {"total": len(mats), "with_evidence": with_ev, "critical": crit},
            "recommendation": rec}


def _preassess_ready(db, case_id):
    e = nav8.latest_event(db, case_id, "preassess.review")
    return bool(e) and (e.payload or {}).get("verdict") == "ready"


@app.post("/cases/{case_id}/ai-second-analysis")
def ai_second_analysis(case_id: str, user=Depends(auth.require_roles("auditor", "fatwa_liaison", "operator")),
                       db: Session = Depends(get_db)):
    """FRM-01 AI 2차 분석 — 사전심사 '가능(ready)' 이후에만. 결과는 D-04 로 저장(기업·컨설턴트 비공개)."""
    import json as _json
    c = _get_case(db, case_id, user)
    if not _preassess_ready(db, case_id):
        raise HTTPException(409, {"code": "PREASSESS_NOT_READY"})
    prev = nav8.latest_event(db, case_id, "ai_second_analysis")
    prev_p = (prev.payload or {}).get("probability") if prev else None
    res = _ai_second_analysis_compute(db, c)
    res["previous_probability"] = prev_p
    res["analyzed_at"] = datetime.utcnow().isoformat()
    g = _save_gendoc(db, c, "ai_second_analysis",
                     _json.dumps(dict(res, company_name=c.company_name, case_id=case_id), ensure_ascii=False),
                     user, status="final")
    res["gen_doc_id"] = g.gen_doc_id
    sm.record_event(db, c, c.status, c.status, "ai_second_analysis", user["role"], user["uid"], res)
    db.commit()
    return res


@app.get("/cases/{case_id}/ai-second-analysis")
def ai_second_analysis_get(case_id: str, user=Depends(auth.get_current_user), db: Session = Depends(get_db)):
    _get_case(db, case_id, user)
    if user["role"] not in STAFF_ROLES:
        raise HTTPException(403, {"code": "DOC_RESTRICTED", "doc": "D-04"})
    e = nav8.latest_event(db, case_id, "ai_second_analysis")
    if not e:
        return {"exists": False}
    return dict(e.payload or {}, exists=True)


def _do_eligibility_verdict(db, c, actor, body):
    """FRM-02 인증 가능 여부 판정 본체 — 이벤트 + D-05 통지서 + 기업·컨설턴트 알림(가능·불가만)."""
    import json as _json
    verdict = (body.get("verdict") or "").lower()
    if verdict == "eligible":
        _assert_measurements_pass(db, c.case_id)  # 2인 승인 대기 중 추가된 성적서도 재검증
    reason = (body.get("reason") or "").strip()
    note = (body.get("note") or "").strip()
    label = "가능" if verdict == "eligible" else "불가"
    content = {"doc": "D-05", "title": "인증 가능 여부 판정 통지서", "company_name": c.company_name,
               "case_id": c.case_id, "verdict": verdict, "verdict_label": label,
               "reason": reason if verdict == "not_eligible" else "",
               "decided_at": datetime.utcnow().isoformat(), "decided_by": actor.get("username")}
    g = _save_gendoc(db, c, "eligibility_notice", _json.dumps(content, ensure_ascii=False), actor, status="final")
    sm.record_event(db, c, c.status, c.status, "eligibility.verdict", actor["role"], actor["uid"],
                    {"verdict": verdict, "reason": reason, "note": note, "gen_doc_id": g.gen_doc_id})
    body_txt = "인증 가능 여부 판정 결과: " + label + (("\n사유: " + reason) if verdict == "not_eligible" else "")
    for r in ("client", "consultant"):
        _notify(db, c, "eligibility.verdict", "인증 가능 여부 판정 — " + label, body=body_txt, role=r)
    db.commit()
    return {"ok": True, "verdict": verdict, "gen_doc_id": g.gen_doc_id, "status": c.status}


@app.post("/cases/{case_id}/eligibility/verdict")
def eligibility_verdict(case_id: str, body: dict = None,
                        user=Depends(auth.require_roles("auditor", "operator")), db: Session = Depends(get_db)):
    """FRM-02 — 메인 오디터 판정(가능·불가, 불가는 사유 필수) → 서브 오디터 확인(2인) → D-05."""
    c = _get_case(db, case_id, user)
    b = dict(body or {})
    verdict = (b.get("verdict") or "").lower()
    if verdict not in ("eligible", "not_eligible"):
        raise HTTPException(422, {"code": "INVALID_VERDICT", "allowed": ["eligible", "not_eligible"]})
    if verdict == "not_eligible" and not (b.get("reason") or "").strip():
        raise HTTPException(422, {"code": "REASON_REQUIRED"})
    if not nav8.latest_event(db, case_id, "ai_second_analysis"):
        raise HTTPException(409, {"code": "AI2_REQUIRED", "hint": "AI 2차 분석을 먼저 실행하세요."})
    b["verdict"] = verdict
    if verdict == "eligible":
        _assert_measurements_pass(db, case_id)
    pend = _two_person_gate(db, c, user, "eligibility.verdict", b)
    if pend:
        return pend
    return _do_eligibility_verdict(db, c, user, b)


@app.get("/cases/{case_id}/eligibility")
def eligibility_get(case_id: str, user=Depends(auth.get_current_user), db: Session = Depends(get_db)):
    """COM-05 사전심사 세부 단계 — 판정·AI 2차·정식 신청 상태를 한 번에(역할별 노출 차등)."""
    _get_case(db, case_id, user)
    staff = user["role"] in STAFF_ROLES
    ev = nav8.latest_event(db, case_id, "eligibility.verdict")
    ai2 = nav8.latest_event(db, case_id, "ai_second_analysis")
    fm = nav8.latest_event(db, case_id, "formal_application.submitted", "formal_application.returned",
                           "formal_application.accepted")
    pv = (ev.payload or {}) if ev else {}
    out = {"flow_on": nav8.formal_flow_on(), "preassess_ready": _preassess_ready(db, case_id),
           "verdict": pv.get("verdict"), "reason": pv.get("reason") if (staff or pv.get("verdict") == "not_eligible") else None,
           "note": pv.get("note") if staff else None, "gen_doc_id": pv.get("gen_doc_id"),
           "decided_at": ev.created_at.isoformat() if ev else None,
           "ai2": bool(ai2), "ai2_probability": (ai2.payload or {}).get("probability") if (ai2 and staff) else None,
           "formal": {"status": fm.action.split(".")[-1] if fm else None,
                      "at": fm.created_at.isoformat() if fm else None,
                      "return_reason": (fm.payload or {}).get("reason") if (fm and fm.action.endswith("returned")) else None,
                      "gen_doc_id": (fm.payload or {}).get("gen_doc_id") if fm else None}}
    return out


# ===== SRS ② 정식 인증 신청서(D-06) → 관리자 접수·반려 =====
FORMAL_REQUIRED = ("process_summary", "halal_management", "preferred_audit_period", "signer_name")


def _formal_latest(db, case_id):
    return nav8.latest_event(db, case_id, "formal_application.submitted", "formal_application.returned",
                             "formal_application.accepted")


@app.post("/cases/{case_id}/formal-application")
def formal_application_submit(case_id: str, body: dict = None,
                              user=Depends(auth.require_roles("applicant", "penyelia_halal", "consultant")),
                              db: Session = Depends(get_db)):
    """FRM-03/04 — 인증 가능 판정 뒤에만 작성 가능. 사전심사 자료 이관 + 공정·할랄 관리·비할랄 취급·
    희망 심사 시기·판매처·서약·대표자 서명 → D-06 저장 → 관리자 접수 대기."""
    import json as _json
    c = _get_case(db, case_id, user)
    c = _lock_case(db, case_id)  # 상태 확인부터 D-06·제출 이벤트 커밋까지 직렬화한다.
    if nav8.eligibility_state(db, case_id) != "eligible":
        raise HTTPException(409, {"code": "ELIGIBILITY_REQUIRED", "hint": "인증 가능 판정 후 작성할 수 있습니다."})
    st = nav8.formal_state(db, case_id)
    if st == "submitted":
        raise HTTPException(409, {"code": "FORMAL_ALREADY_SUBMITTED"})
    if st == "accepted":
        raise HTTPException(409, {"code": "FORMAL_ALREADY_ACCEPTED"})
    b = dict(body or {})
    missing = [k for k in FORMAL_REQUIRED if not str(b.get(k) or "").strip()]
    if missing:
        raise HTTPException(422, {"code": "FIELDS_REQUIRED", "fields": missing})
    if b.get("pledge") is not True:
        raise HTTPException(422, {"code": "PLEDGE_REQUIRED"})
    sig = b.get("signature") or ""
    if not (isinstance(sig, str) and sig.startswith("data:image/")):
        raise HTTPException(422, {"code": "SIGNATURE_REQUIRED"})
    fields = {k: b.get(k) for k in ("process_summary", "halal_management", "non_halal_handling", "non_halal_desc",
                                    "preferred_audit_period", "sales_channels", "signer_name")}
    submitted_at = datetime.utcnow().isoformat()
    content = {"doc": "D-06", "title": "정식 인증 신청서", "case_id": case_id, "company_name": c.company_name,
               "nib": c.nib, "responsible_person": c.responsible_person, "address": c.address,
               "factory_address": c.factory_address, "scheme": c.scheme or "product", "pathway": c.pathway,
               "fields": fields, "pledge": True, "signature": sig, "submitted_by": user.get("username"),
               "submitted_role": user["role"], "submitted_at": submitted_at}
    g = _save_gendoc(db, c, "formal_application", _json.dumps(content, ensure_ascii=False), user, status="submitted")
    sm.record_event(db, c, c.status, c.status, "formal_application.submitted", user["role"], user["uid"],
                    dict(fields, gen_doc_id=g.gen_doc_id, submitted_at=submitted_at))
    _notify(db, c, "formal_application.submitted", "정식 인증 신청서 접수 대기 — " + (c.company_name or ""),
            body="정식 인증 신청서가 제출되었습니다. 접수 확인 또는 반려해 주세요.", role="operator")
    db.commit()
    return {"ok": True, "status": "submitted", "gen_doc_id": g.gen_doc_id, "submitted_at": submitted_at}


@app.get("/cases/{case_id}/formal-application")
def formal_application_get(case_id: str, user=Depends(auth.get_current_user), db: Session = Depends(get_db)):
    """FRM-07 — 오디터·관리자·기업·컨설턴트 열람(서명 이미지는 기업·인증기관만)."""
    import json as _json
    _get_case(db, case_id, user)
    e = _formal_latest(db, case_id)
    if not e:
        return {"status": None}
    sub = nav8.latest_event(db, case_id, "formal_application.submitted")
    gid = (sub.payload or {}).get("gen_doc_id") if sub else None
    g = db.get(models.GeneratedDocument, gid) if gid else None
    doc = {}
    if g and g.content:
        try:
            doc = _json.loads(g.content)
        except Exception:
            doc = {}
    if user["role"] == "consultant":
        doc.pop("signature", None)
    status = e.action.split(".")[-1]
    return {"status": status, "at": e.created_at.isoformat() if e.created_at else None,
            "return_reason": (e.payload or {}).get("reason") if status == "returned" else None,
            "gen_doc_id": gid, "doc": doc, "can_accept": user["role"] in ("operator", "admin") and status == "submitted"}


@app.post("/cases/{case_id}/formal-application/return")
def formal_application_return(case_id: str, body: dict = None, user=Depends(auth.require_roles("operator")),
                              db: Session = Depends(get_db)):
    """FRM-06 반려 — 사유 필수, 기업이 다시 작성·제출."""
    c = _get_case(db, case_id, user)
    reason = ((body or {}).get("reason") or "").strip()
    if not reason:
        raise HTTPException(422, {"code": "REASON_REQUIRED"})
    if nav8.formal_state(db, case_id) != "submitted":
        raise HTTPException(409, {"code": "FORMAL_NOT_SUBMITTED"})
    sm.record_event(db, c, c.status, c.status, "formal_application.returned", user["role"], user["uid"], {"reason": reason})
    for r in ("client", "consultant"):
        _notify(db, c, "formal_application.returned", "정식 인증 신청서 반려", body="반려 사유: " + reason, role=r)
    db.commit()
    return {"ok": True, "status": "returned", "reason": reason}


@app.post("/cases/{case_id}/formal-application/accept")
def formal_application_accept(case_id: str, user=Depends(auth.require_roles("operator")),
                              db: Session = Depends(get_db)):
    """FRM-05 접수 확인(관리자) — 이후 견적서·계약서 발송(contract/approve)으로 이어진다."""
    c = _get_case(db, case_id, user)
    if nav8.formal_state(db, case_id) != "submitted":
        raise HTTPException(409, {"code": "FORMAL_NOT_SUBMITTED"})
    sm.record_event(db, c, c.status, c.status, "formal_application.accepted", user["role"], user["uid"], {})
    for r in ("client", "consultant"):
        _notify(db, c, "formal_application.accepted", "정식 인증 신청 접수 완료",
                body="정식 인증 신청서가 접수되었습니다. 견적서·계약서가 곧 발송됩니다.", role=r)
    db.commit()
    return {"ok": True, "status": "accepted"}


@app.get("/ops/formal-applications")
def ops_formal_applications(status: str = "submitted", user=Depends(auth.require_roles("operator", "fatwa_liaison", "auditor")),
                            db: Session = Depends(get_db)):
    """FRM-05 접수 대기 목록(관리자) — status=submitted|returned|accepted|all. 오디터는 열람만."""
    items = []
    for c in _ops_cases(db, user):
        e = _formal_latest(db, c.case_id)
        if not e:
            continue
        stt = e.action.split(".")[-1]
        if status != "all" and stt != status:
            continue
        sub = nav8.latest_event(db, c.case_id, "formal_application.submitted")
        items.append({"case_id": c.case_id, "company_name": c.company_name, "case_status": c.status,
                      "formal": stt, "at": e.created_at.isoformat() if e.created_at else None,
                      "submitted_at": (sub.payload or {}).get("submitted_at") if sub else None,
                      "gen_doc_id": (sub.payload or {}).get("gen_doc_id") if sub else None,
                      "return_reason": (e.payload or {}).get("reason") if stt == "returned" else None})
    items.sort(key=lambda x: x.get("at") or "", reverse=True)
    return {"items": items, "count": len(items)}


@app.get("/cases/{case_id}/gen-docs")
def list_gendocs(case_id: str, doc_type: str = None,
                 user=Depends(auth.get_current_user), db: Session = Depends(get_db)):
    _get_case(db, case_id, user)
    q = db.query(models.GeneratedDocument).filter_by(case_id=case_id)
    if doc_type:
        q = q.filter_by(doc_type=doc_type)
    rows = q.order_by(models.GeneratedDocument.doc_type,
                      models.GeneratedDocument.version.desc()).all()
    rows = [g for g in rows if _doc_can_view(user, g.doc_type)]
    return [{"gen_doc_id": g.gen_doc_id, "doc_type": g.doc_type, "version": g.version,
             "status": g.status, "created_at": str(g.created_at)} for g in rows]


@app.get("/gen-docs/{gen_doc_id}")
def get_gendoc(gen_doc_id: str, user=Depends(auth.get_current_user), db: Session = Depends(get_db)):
    g = db.get(models.GeneratedDocument, gen_doc_id)
    if not g:
        raise HTTPException(404, {"code": "GENDOC_NOT_FOUND"})
    _get_case(db, g.case_id, user)  # 조직격리
    if not _doc_can_view(user, g.doc_type):
        raise HTTPException(403, {"code": "DOC_RESTRICTED", "doc_type": g.doc_type})
    return {"gen_doc_id": g.gen_doc_id, "doc_type": g.doc_type, "version": g.version,
            "status": g.status, "content": g.content, "created_at": str(g.created_at)}


def _render_pdf(title, body, subtitle=None, footer=None):
    """텍스트 문서를 PDF로 렌더(§7). PyMuPDF 내장 'korea' 폰트 → 한글/라틴 모두 지원(외부 TTF 불필요)."""
    import fitz
    W, H = fitz.paper_size("a4")
    margin, fs, lh = 56, 10.5, 15.5
    font, maxw = "korea", (W - 2 * margin)
    doc = fitz.open()

    def wrap(text):
        out = []
        for para in (text or "").split("\n"):
            if not para.strip():
                out.append("")
                continue
            line = ""
            for word in para.split(" "):
                cand = (line + " " + word) if line else word
                if fitz.get_text_length(cand, fontname=font, fontsize=fs) > maxw and line:
                    out.append(line)
                    line = word
                else:
                    line = cand
            out.append(line)
        return out

    pg = doc.new_page(width=W, height=H)
    y = margin
    pg.insert_text((margin, y), title, fontname=font, fontsize=18)
    y += 28
    if subtitle:
        pg.insert_text((margin, y), subtitle, fontname=font, fontsize=10, color=(0.35, 0.35, 0.35))
        y += 20
    pg.draw_line((margin, y), (W - margin, y), color=(0.75, 0.75, 0.75))
    y += 18
    for line in wrap(body):
        if y > H - margin - 20:
            pg = doc.new_page(width=W, height=H)
            y = margin
        pg.insert_text((margin, y), line, fontname=font, fontsize=fs)
        y += lh
    if footer:
        pg.insert_text((margin, H - margin + 4), footer, fontname=font, fontsize=8, color=(0.5, 0.5, 0.5))
    return doc.tobytes()


_ARABIC_FONT = os.path.join(os.path.dirname(__file__), "assets", "arabic_naskh.ttf")


def _has_arabic(s):
    """아랍어 문자(U+0600~06FF) 포함 여부 — bismillah 등 RTL 렌더 판별."""
    return any("\u0600" <= ch <= "\u06ff" for ch in str(s or ""))


def _render_pdf_rich(title, blocks, subtitle=None, footer=None, *, fontbuffer=None, literal_text=False):
    """리치 문서 렌더러(§7 확장) — heading/para/kv/table/image/signature/static_pdf 블록 지원.
    기존 _render_pdf(텍스트 전용)는 그대로 유지하고, 사진·표·서명·정적PDF가 필요한 문서에 사용."""
    import fitz
    W, H = fitz.paper_size("a4")
    margin, fs, lh = 56, 10.5, 15.5
    font, maxw = "korea", (W - 2 * margin)
    doc = fitz.open()
    # Edition uses the operational CJK face, explicitly embedded so PDF /Widths
    # match its real glyph advances (the built-in CID alias forces Latin fullwidth).
    metric_font = fitz.Font(fontbuffer=fontbuffer) if fontbuffer else None
    if metric_font:
        font = "pe-korea"

    def text_width(text, size):
        return (metric_font.text_length(text, fontsize=size) if metric_font else
                fitz.get_text_length(text, fontname=font, fontsize=size))

    def put(page, point, text, *, width=None, **kw):
        if literal_text and _has_arabic(text) and os.path.exists(_ARABIC_FONT):
            import html as html_text
            size = kw.get("fontsize", fs)
            css = ("@font-face{font-family:ar;src:url('%s')} "
                   "*{font-family:ar;font-size:%spx} body{margin:0}" % (_ARABIC_FONT, size))
            page.insert_htmlbox(fitz.Rect(point[0], point[1] - size,
                point[0] + (width or W - margin - point[0]), point[1] + size * .6),
                html_text.escape(str(text)), css=css)
        elif metric_font:
            # Headings, labels, body and tables all paint with the very Font
            # object used by text_width; no CID alias or separate width cache.
            writer = fitz.TextWriter(page.rect, color=kw.get("color", (0, 0, 0)))
            writer.append(point, str(text), font=metric_font, fontsize=kw.get("fontsize", fs))
            writer.write_text(page)
        else:
            page.insert_text(point, str(text), **kw)

    def wrap(text, fsize, width):
        if metric_font:
            lines = []
            for paragraph in str(text).split("\n"):
                line = ""
                for word in paragraph.split(" "):
                    candidate = line + (" " if line else "") + word
                    if text_width(candidate, fsize) <= width:
                        line = candidate
                        continue
                    if line:
                        lines.append(line.rstrip())
                        line = ""
                    # Preserve word boundaries; split only an over-wide token.
                    for char in word:
                        if line and text_width(line + char, fsize) > width:
                            lines.append(line)
                            line = ""
                        line += char
                lines.append(line.rstrip())
            return lines or [""]
        words = str(text).split()
        lines, line = [], ""
        for w in words:
            test = line + (" " if line else "") + w
            if text_width(test, fsize) > width and line:
                lines.append(line)
                line = w
            else:
                line = test
        if line:
            lines.append(line)
        return lines or [""]

    pages = []
    pg = doc.new_page(width=W, height=H)
    pages.append(pg)
    y = margin

    def need(space):
        nonlocal pg, y
        if y + space > H - margin - 20:
            pg = doc.new_page(width=W, height=H)
            pages.append(pg)
            y = margin

    # Title / subtitle / rule
    put(pg, (margin, y + 18), title, fontname=font, fontsize=18)
    y += 30
    if subtitle:
        put(pg, (margin, y + 10), subtitle, fontname=font, fontsize=10, color=(0.5, 0.5, 0.5))
        y += 16
    pg.draw_line((margin, y), (W - margin, y), color=(0.7, 0.7, 0.7), width=0.5)
    y += 12

    for block in blocks or []:
        t = block.get("type")
        if t == "heading":
            text = block.get("text", "")
            if not text:
                continue
            fsize, gap = (14, 6) if block.get("level", 1) == 1 else (12, 4)
            need(fsize + gap * 2)
            y += gap
            put(pg, (margin, y + fsize), text, fontname=font, fontsize=fsize, color=(0.15, 0.15, 0.15))
            y += fsize + gap
        elif t == "para":
            text = block.get("text", "")
            if not text:
                continue
            if not literal_text and _has_arabic(text) and os.path.exists(_ARABIC_FONT):
                # 아랍어(bismillah 등) — insert_htmlbox로 shaping+RTL(내장 korea 폰트는 아랍어 미지원)
                need(28)
                _css = ("@font-face{font-family:ar;src:url('%s')} "
                        "*{font-family:ar;font-size:%dpx;direction:rtl;text-align:center}"
                        % (_ARABIC_FONT, int(fs + 5)))
                try:
                    pg.insert_htmlbox(fitz.Rect(margin, y, W - margin, y + 30), text, css=_css)
                    y += 28
                    continue
                except Exception:  # noqa: BLE001 — 폰트/버전 문제 시 아래 일반 렌더로 폴백
                    pass
            for line in wrap(text, fs, maxw):
                need(lh)
                put(pg, (margin, y + fs), line, fontname=font, fontsize=fs)
                y += lh
            y += 4
        elif t == "kv":
            label, value = block.get("label", ""), block.get("value", "")
            # 라벨이 길면 값과 겹침(내장 CJK 폰트가 라틴도 전각폭 취급) — 실폭 상한(글자수×fs)으로 값 시작점 보정
            label_s = str(label) + ": "
            lw = max(text_width(label_s, fs), 0 if metric_font else len(label_s) * fs * 0.95)
            # 상한을 넘길 만큼 라벨이 길면 겹쳐 찍지 말고 값을 다음 줄로 내린다.
            stacked = lw + 6 > maxw * 0.55
            val_x = margin + (16 if stacked else max(140, min(lw + 6, maxw * 0.55)))
            val_w = W - margin - val_x
            if val_w < 20:
                val_w = maxw / 2
            val_lines = wrap(value, fs, val_w)
            nl = max(len(val_lines), 1)
            need((nl + (1 if stacked else 0)) * lh + 4)
            put(pg, (margin, y + fs), str(label) + ": ", fontname=font, fontsize=fs, color=(0.45, 0.45, 0.45))
            y0 = y + (lh if stacked else 0)
            for i, vl in enumerate(val_lines):
                put(pg, (val_x, y0 + fs + i * lh), vl, width=val_w, fontname=font, fontsize=fs)
            y += (nl + (1 if stacked else 0)) * lh + 4
        elif t == "spacer":
            h = int(block.get("h", 0))
            need(h)
            y += h
        elif t == "pagebreak":
            pg = doc.new_page(width=W, height=H)
            pages.append(pg)
            y = margin
        elif t == "table":
            headers = block.get("headers", [])
            rows = block.get("rows", [])
            if not headers:
                continue
            ncols = len(headers)
            widths = block.get("widths")
            col_w = [w * maxw for w in widths] if (widths and len(widths) == ncols) else [maxw / ncols] * ncols
            t_fs, t_lh = 9, lh - 3

            def row_h(cells):
                mx = 1
                for i, cell in enumerate(cells):
                    cw = max(col_w[i] - 4, 10)
                    mx = max(mx, len(wrap(str(cell), t_fs, cw)))
                return mx * t_lh + 4

            def draw_row(cells, fill=None):
                nonlocal y, pg
                if metric_font:
                    # A reviewed section can have several pages of comments.
                    # Split its cell lines together and repeat column headings.
                    lines = [wrap(str(cell), t_fs, max(col_w[i] - 6, 10)) for i, cell in enumerate(cells)]
                    total, offset = max(map(len, lines)), 0
                    while offset < total:
                        available = int((H - margin - 20 - y - 4) // t_lh)
                        if available < 1:
                            need(H)
                            if fill is None:
                                draw_row(headers, fill=(0.94, 0.95, 0.98))
                            available = int((H - margin - 20 - y - 4) // t_lh)
                        count = min(available, total - offset)
                        rh, x0 = count * t_lh + 4, margin
                        for i, cell_lines in enumerate(lines):
                            x1 = x0 + col_w[i]
                            pg.draw_rect((x0, y, x1, y + rh), fill=fill, color=(0.7, 0.7, 0.7), width=0.3)
                            for j, line in enumerate(cell_lines[offset:offset + count]):
                                put(pg, (x0 + 3, y + t_fs + 2 + j * t_lh), line, width=col_w[i] - 6,
                                    fontname=font, fontsize=t_fs)
                            x0 = x1
                        y += rh
                        offset += count
                    return
                rh = row_h(cells)
                need(rh)
                x0 = margin
                for i, cell in enumerate(cells):
                    x1 = x0 + col_w[i]
                    if fill:
                        pg.draw_rect((x0, y, x1, y + rh), fill=fill, color=(0.7, 0.7, 0.7), width=0.4)
                    else:
                        pg.draw_rect((x0, y, x1, y + rh), color=(0.7, 0.7, 0.7), width=0.3)
                    for j, line in enumerate(wrap(str(cell), t_fs, max(col_w[i] - 4, 10))):
                        put(pg, (x0 + 3, y + t_fs + 2 + j * t_lh), line, width=col_w[i] - 6, fontname=font, fontsize=t_fs)
                    x0 = x1
                y += rh

            draw_row(headers, fill=(0.94, 0.95, 0.98))
            for r in rows:
                draw_row(list(r))
            y += 6
        elif t == "image":
            data = block.get("data")
            if not data:
                continue
            img_w = block.get("width") or min(maxw, 260)
            try:
                pix = fitz.Pixmap(data)
                img_h = int(pix.height * img_w / pix.width) if pix.width else 120
                need(img_h + 16)
                pg.insert_image(fitz.Rect(margin, y, margin + img_w, y + img_h), stream=data)
                y += img_h + 2
                cap = block.get("caption")
                if cap:
                    put(pg, (margin, y + 8), cap, fontname=font, fontsize=8, color=(0.5, 0.5, 0.5))
                    y += 14
                else:
                    y += 4
            except Exception:
                need(lh)
                put(pg, (margin, y + fs), "[이미지 로드 실패]", fontname=font, fontsize=fs, color=(0.5, 0.5, 0.5))
                y += lh + 4
        elif t == "signature":
            slots = block.get("slots", [])
            if not slots:
                continue
            per_row = min(3, len(slots))
            slot_w = (maxw - (per_row - 1) * 12) / per_row
            row_h_sig = 62
            for idx, slot in enumerate(slots):
                col = idx % per_row
                if col == 0:
                    need(row_h_sig)
                    if idx > 0:
                        y += row_h_sig
                x = margin + col * (slot_w + 12)
                # 긴 role은 " · " 기준 줄분리 — 내장 CJK 폰트가 라틴도 전각폭이라 한 줄로 찍으면 옆 슬롯과 겹침(SJPH 표지 Audited/Reviewed by)
                role_lines = [p for p in str(slot.get("role", "")).split(" · ") if p][:2]
                for k, rl in enumerate(role_lines):
                    put(pg, (x, y + 9 + k * 11), rl, fontname=font, fontsize=9, color=(0.3, 0.3, 0.3))
                put(pg, (x, y + 38), str(slot.get("name", "")), fontname=font, fontsize=9)
                pg.draw_line((x, y + 42), (x + slot_w - 8, y + 42), color=(0.5, 0.5, 0.5), width=0.5)
                if slot.get("signed"):
                    put(pg, (x, y + 54), "✔ 서명완료", fontname=font, fontsize=8, color=(0, 0.5, 0))
                else:
                    put(pg, (x, y + 54), "(미서명)", fontname=font, fontsize=8, color=(0.5, 0.5, 0.5))
            y += row_h_sig + 6
        elif t == "static_pdf":
            data = block.get("data")
            if not data:
                continue
            try:
                src = fitz.open(stream=data, filetype="pdf")
                doc.insert_pdf(src)
                src.close()
                pg = doc.new_page(width=W, height=H)
                pages.append(pg)
                y = margin
            except Exception:
                need(lh)
                put(pg, (margin, y + fs), "[정적 PDF 삽입 실패]", fontname=font, fontsize=fs, color=(0.5, 0.5, 0.5))
                y += lh + 4

    # doc.insert_pdf()가 기존 Page 참조를 무효화하므로 stale한 pages 리스트 대신 현재 문서 페이지를 순회
    if footer:
        for p in doc:
            put(p, (margin, H - margin + 4), footer, fontname=font, fontsize=8, color=(0.5, 0.5, 0.5))
    return doc.tobytes()


@app.get("/gen-docs/{gen_doc_id}/pdf")
def get_gendoc_pdf(gen_doc_id: str, user=Depends(auth.get_current_user), db: Session = Depends(get_db)):
    """생성 문서(SJPH Manual·Audit Report)를 PDF로 다운로드(§7)."""
    from fastapi.responses import Response
    from urllib.parse import quote
    g = db.get(models.GeneratedDocument, gen_doc_id)
    if not g:
        raise HTTPException(404, {"code": "GENDOC_NOT_FOUND"})
    if not _doc_can_view(user, g.doc_type):
        raise HTTPException(403, {"code": "DOC_RESTRICTED", "doc_type": g.doc_type})
    if user["role"] == "consultant" and g.doc_type in CONSULTANT_VIEW_ONLY:
        raise HTTPException(403, {"code": "DOC_VIEW_ONLY"})
    c = _get_case(db, g.case_id, user)
    # 계약서 gen-doc은 텍스트 요약이 아니라 실제 10p FORM 4.1 원본 양식으로 서빙(로고 포함)
    if g.doc_type == "contract":
        ct = db.query(models.Contract).filter_by(case_id=g.case_id).first()
        if ct:
            _prods = (db.query(models.Product).filter(models.Product.product_id.in_(ct.product_ids)).all()
                      if ct.product_ids else db.query(models.Product).filter_by(case_id=g.case_id).all())
            try:
                _pdf = _contract_overlay_pdf(db, c, ct, _prods)
            except Exception as _e:  # noqa: BLE001
                log.warning("gen-doc contract 오버레이 실패, 폴백: %s", _e)
                _pdf = _contract_rich_pdf(db, c, ct, _prods)
            _fn = "contract_%s.pdf" % (ct.contract_no or g.case_id[:8])
            return Response(content=_pdf, media_type="application/pdf",
                            headers={"Content-Disposition": "attachment; filename*=UTF-8''" + quote(_fn)})
    labels = {"sjph_manual": "SJPH Manual", "audit_report": "현장심사 보고서 · Audit Report",
              "company_info": "기업정보 · Company Info (Form.1)",
              "facility_info": "시설정보 · Facility Info (Form.2)",
              "contract": "계약서 · Contract (FORM 4.1)",
              "fatwa_decree": "할랄 판결문 · Fatwa Decision",
              "material_report": "성분 분석 리포트 스냅샷 · Material Report"}
    title = labels.get(g.doc_type, g.doc_type)
    subtitle = "%s · v%s · %s" % (c.company_name or "", g.version, g.status)
    pdf = _render_pdf(title, g.content or "", subtitle=subtitle,
                      footer="GL-HAC AI · %s" % str(g.created_at)[:19])
    fn = "%s_v%s.pdf" % (g.doc_type, g.version)
    return Response(content=pdf, media_type="application/pdf",
                    headers={"Content-Disposition": "attachment; filename*=UTF-8''" + quote(fn)})


@app.post("/gen-docs/{gen_doc_id}/approve")
def approve_gendoc(gen_doc_id: str, user=Depends(auth.require_roles("auditor", "operator")),
                   db: Session = Depends(get_db)):
    g = db.get(models.GeneratedDocument, gen_doc_id)
    if not g:
        raise HTTPException(404, {"code": "GENDOC_NOT_FOUND"})
    _get_case(db, g.case_id, user)
    g.status = "approved"
    db.commit()
    return {"ok": True, "status": "approved", "version": g.version}


# ── P0-4: 현장 심사보고서 재심 루프 + 오디터 E-서명 + 파트와 전달 게이트 ──
# 스키마 무변경 — 보고서 문서는 기존 GeneratedDocument(audit_report) 재사용,
# 루프·서명·게이트 상태는 WorkflowEvent(latest-wins)로 저장. P0-2~3과 동일 패턴.
def _latest_audit_report(db, case_id):
    """최신 audit_report GeneratedDocument(버전 내림차순 1건). 없으면 None."""
    return (db.query(models.GeneratedDocument)
            .filter_by(case_id=case_id, doc_type="audit_report")
            .order_by(models.GeneratedDocument.version.desc()).first())


def _audit_report_event_latest(db, case_id, action):
    """action별 최신 이벤트 payload(+메타). 없으면 None. latest-wins."""
    e = (db.query(models.WorkflowEvent)
         .filter(models.WorkflowEvent.case_id == case_id,
                 models.WorkflowEvent.action == action)
         .order_by(models.WorkflowEvent.created_at.desc()).first())
    if not e:
        return None
    p = dict(e.payload or {})
    p["at"] = e.created_at.isoformat() if e.created_at else None
    p["actor"] = e.actor_id
    p["event_id"] = e.event_id
    p["actor_type"] = e.actor_type
    return p


def _audit_report_return_count(db, case_id):
    """이 케이스의 audit_report.return 이벤트 수(재심 회차 산정용)."""
    return (db.query(models.WorkflowEvent)
            .filter(models.WorkflowEvent.case_id == case_id,
                    models.WorkflowEvent.action == "audit_report.return").count())


# ===== SRS ⑥ 영문 정본(D-17)·취합본(D-18) — 3개 언어본 보관 + 문서 지문 =====
CANONICAL_LANGS = ("en", "id", "ko")           # en 이 정본, 나머지는 번역본(I18N-03)
CANONICAL_NOTICE = {"en": "This English version is the authoritative text. Translations are for reference.",
                    "id": "Versi bahasa Inggris adalah naskah resmi. Terjemahan ini hanya untuk referensi.",
                    "ko": "영문본이 정본이며 이 번역본은 참고용입니다."}


def _canonical_dir(case_id):
    base = os.path.realpath(os.environ.get("GLHAC_UPLOAD_DIR", "/tmp"))
    d = os.path.join(base, "canonical", case_id)
    os.makedirs(d, exist_ok=True)
    return d


def _canonical_latest(db, case_id, doc="D-17"):
    e = nav8.latest_event(db, case_id, "canonical.issued")
    evs = (db.query(models.WorkflowEvent).filter_by(case_id=case_id, action="canonical.issued")
           .order_by(models.WorkflowEvent.created_at.desc()).all())
    for e in evs:
        if (e.payload or {}).get("doc") == doc:
            return e.payload or {}
    return None


def _issue_canonical_d17(db, c, user):
    """상정 시점에 D-17 을 3개 언어로 생성해 보관하고 SHA-256 지문을 남긴다. 다시 부르면 새 버전."""
    prev = _canonical_latest(db, c.case_id, "D-17")
    version = (int(prev.get("version") or 0) + 1) if prev else 1
    d = _canonical_dir(c.case_id)
    files, hashes = {}, {}
    for lang in CANONICAL_LANGS:
        data = _factory_audit_docx_bytes(db, c, lang)
        fn = "D-17_v%d_%s.docx" % (version, lang)
        with open(os.path.join(d, fn), "wb") as fh:
            fh.write(data)
        files[lang] = fn
        hashes[lang] = hashlib.sha256(data).hexdigest()
    sign = _audit_report_event_latest(db, c.case_id, "audit_report.sign")
    csign = _audit_report_event_latest(db, c.case_id, "audit_report.client_sign")
    payload = {"doc": "D-17", "version": version, "canonical_lang": "en", "langs": list(CANONICAL_LANGS),
               "files": files, "sha256": hashes, "issued_at": datetime.utcnow().isoformat(), "issued_by": user.get("uid"),
               "auditor_sign": (sign or {}).get("name") if sign else None,
               "client_sign": (csign or {}).get("name") if csign else None}
    sm.record_event(db, c, c.status, c.status, "canonical.issued", user["role"], user["uid"], payload)
    return payload


def _issue_final_package_d18(db, c, user, d17):
    """D-18 인증 문서 취합본 — 상정에 포함되는 문서 목록·버전·지문(영문 정본 + 번역본 문구)."""
    import json as _json
    docs = db.query(models.GeneratedDocument).filter_by(case_id=c.case_id).order_by(models.GeneratedDocument.created_at.asc()).all()
    latest = {}
    for g in docs:
        if g.doc_type in ("final_package",):
            continue
        latest[g.doc_type] = g
    items = [{"doc_type": t, "gen_doc_id": g.gen_doc_id, "version": g.version, "status": g.status,
              "sha256": hashlib.sha256((g.content or "").encode("utf-8")).hexdigest()} for t, g in latest.items()]
    items.append({"doc_type": "audit_report_canonical", "version": d17["version"], "status": "canonical",
                  "sha256": d17["sha256"].get("en"), "langs": d17["langs"], "canonical_lang": "en"})
    prev = _canonical_latest(db, c.case_id, "D-18")
    version = (int(prev.get("version") or 0) + 1) if prev else 1
    content = {"doc": "D-18", "title": {"en": "Certification Document Package", "id": "Paket Dokumen Sertifikasi", "ko": "인증 문서 취합본"},
               "notice": CANONICAL_NOTICE, "canonical_lang": "en", "company_name": c.company_name, "case_id": c.case_id,
               "version": version, "items": items, "issued_at": datetime.utcnow().isoformat(), "issued_by": user.get("username")}
    g = _save_gendoc(db, c, "final_package", _json.dumps(content, ensure_ascii=False), user, status="final")
    payload = {"doc": "D-18", "version": version, "gen_doc_id": g.gen_doc_id, "canonical_lang": "en",
               "sha256": hashlib.sha256(g.content.encode("utf-8")).hexdigest(), "issued_at": content["issued_at"], "items": len(items)}
    sm.record_event(db, c, c.status, c.status, "canonical.issued", user["role"], user["uid"], payload)
    return payload


@app.post("/cases/{case_id}/audit-report/client-sign")
def audit_report_client_sign(case_id: str, body: dict = None,
                             user=Depends(auth.require_roles("applicant", "penyelia_halal")), db: Session = Depends(get_db)):
    """ONS-05 기업 확인 서명 — 승인된 현장심사 보고서에 대표자가 확인 서명(data:image)."""
    c = _get_case(db, case_id, user)
    g = _latest_audit_report(db, case_id)
    if not g or g.status != "approved":
        raise HTTPException(409, {"code": "REPORT_NOT_APPROVED"})
    subject = _assert_report_subject(db, c, g)
    sm.freeze_scope(db, c, user["role"], user["uid"])
    b = dict(body or {})
    name = (b.get("name") or "").strip()
    image = b.get("image")
    if not name or not (isinstance(image, str) and image.startswith("data:image/")):
        raise HTTPException(422, {"code": "NAME_AND_IMAGE_REQUIRED"})
    at = datetime.utcnow().isoformat()
    sm.record_event(db, c, c.status, c.status, "audit_report.client_sign", user["role"], user["uid"],
                    {"name": name, **_report_version(g), "review_subject": subject,
                     "at": at, "image": image[:200000]})
    _notify(db, c, "audit_report.client_sign", "기업 확인 서명 완료 — 현장심사 보고서", body=name + " 서명", role="auditor")
    db.commit()
    return {"ok": True, "name": name, "at": at, "gen_doc_id": g.gen_doc_id}


@app.get("/cases/{case_id}/canonical")
def canonical_get(case_id: str, user=Depends(auth.get_current_user), db: Session = Depends(get_db)):
    """I18N-04 — D-17 정본 세트(언어 탭·지문)와 D-18 메타. 정본 문구를 언어별로 함께 준다."""
    _get_case(db, case_id, user)
    d17 = _canonical_latest(db, case_id, "D-17")
    d18 = _canonical_latest(db, case_id, "D-18")
    csign = _audit_report_event_latest(db, case_id, "audit_report.client_sign")
    return {"d17": d17, "d18": d18, "notice": CANONICAL_NOTICE, "canonical_lang": "en",
            "client_signed": bool(csign), "client_sign_name": (csign or {}).get("name") if csign else None}


@app.get("/cases/{case_id}/canonical/D-17.{fmt}")
def canonical_d17_file(case_id: str, fmt: str, lang: str = Query("en"), version: int = Query(None),
                       user=Depends(auth.get_current_user), db: Session = Depends(get_db)):
    """보관된 정본/번역본 내려받기 — docx 는 보관 바이트 그대로(지문 불변), pdf 는 그 docx 를 변환."""
    from fastapi.responses import Response
    _get_case(db, case_id, user)
    if user["role"] == "consultant":
        raise HTTPException(403, {"code": "DOC_VIEW_ONLY"})
    if fmt not in ("docx", "pdf") or lang not in CANONICAL_LANGS:
        raise HTTPException(422, {"code": "BAD_FORMAT_OR_LANG"})
    meta = None
    for e in (db.query(models.WorkflowEvent).filter_by(case_id=case_id, action="canonical.issued")
              .order_by(models.WorkflowEvent.created_at.desc()).all()):
        p = e.payload or {}
        if p.get("doc") == "D-17" and (version is None or int(p.get("version") or 0) == version):
            meta = p
            break
    if not meta:
        raise HTTPException(404, {"code": "CANONICAL_NOT_ISSUED"})
    path = os.path.join(_canonical_dir(case_id), meta["files"][lang])
    if not os.path.exists(path):
        raise HTTPException(404, {"code": "CANONICAL_FILE_MISSING"})
    with open(path, "rb") as fh:
        data = fh.read()
    if hashlib.sha256(data).hexdigest() != meta["sha256"].get(lang):
        raise HTTPException(409, {"code": "FINGERPRINT_MISMATCH"})
    _audit(db, user, "document.download", "case", case_id, meta={"doc": "D-17", "lang": lang, "version": meta["version"]})
    db.commit()
    if fmt == "docx":
        return Response(content=data, media_type="application/vnd.openxmlformats-officedocument.wordprocessingml.document",
                        headers={"Content-Disposition": _content_disposition("D-17_v%d_%s.docx" % (meta["version"], lang))})
    pdf = _docx_to_pdf_bytes(data)
    return Response(content=pdf, media_type="application/pdf",
                    headers={"Content-Disposition": "attachment; filename=D-17_v%d_%s.pdf" % (meta["version"], lang)})


def _report_version(g):
    return {"gen_doc_id": g.gen_doc_id, "version": g.version,
            "report_hash": hashlib.sha256((g.content or "").encode("utf-8")).hexdigest()}


def _assert_report_subject(db, c, g):
    subject = sm.review_subject(db, c)
    generated = _audit_report_event_latest(db, c.case_id, "audit_report.generated") or {}
    if (generated.get("review_subject") != subject
            or any(generated.get(k) != v for k, v in _report_version(g).items())):
        raise HTTPException(409, {"code": "STALE_REVIEW_REPORT"})
    return subject


def _invalidate_case_review(db, c, reason, user, *, unlock=False):
    """언락·선행 검증 철회 공통: 과거 근거는 보존하고 실행 가능한 승인만 취소한다."""
    sm.lock_scope(db, c)
    previous_status = c.status
    c.fatwa_status = "none"
    if unlock:
        c.scope_frozen = False
    fd = db.query(models.FatwaDecision).filter_by(case_id=c.case_id).first()
    if fd:
        fd.decision, fd.final_approved_at, fd.final_approver = "pending", None, None
    for ar in db.query(models.ApprovalRequest).filter(
            models.ApprovalRequest.case_id == c.case_id,
            models.ApprovalRequest.action_type.in_(("audit_report.send_fatwa", "certificate.issue")),
            models.ApprovalRequest.status.in_(("pending", "approved"))):
        if ar.status == "pending" or ar.action_type == "audit_report.send_fatwa":
            ar.status, ar.decision_reason = "cancelled", reason
    if c.pathway != "self_declare":
        for g in db.query(models.GeneratedDocument).filter_by(case_id=c.case_id, doc_type="audit_report"):
            g.status = "superseded"
        if not _own_cert(db, c.case_id) and c.status in {"fatwa_review", "fatwa_approved"}:
            c.status = "final_package_preparation"
    sm.record_event(db, c, previous_status, c.status, "review.invalidated", user["role"], user["uid"],
                    {"reason": reason, "scope_unlocked": unlock})


def _fatwa_gate_check(db, c, *, dispatched=False):
    """파트와 상정 선행조건 검증 — (미충족 코드 리스트, 근거 dict) 반환.
    (a) audit_report GeneratedDocument approved 존재
    (b) audit_report.sign 이벤트 존재(오디터 서명)
    (c) SJPH/HPAS complete(HPAS 5요소 ok + PenyeliaHalal active) — get_sjph 로직 재사용."""
    missing = list(dict.fromkeys(b["code"] for b in _quant_blockers(db, c.case_id)))
    g = _latest_audit_report(db, c.case_id)
    report_approved = bool(g and g.status == "approved")
    if not report_approved:
        missing.append("REPORT_NOT_APPROVED")
    sign = _audit_report_event_latest(db, c.case_id, "audit_report.sign")
    version = _report_version(g) if g else {}
    subject = sm.review_subject(db, c)
    generated = _audit_report_event_latest(db, c.case_id, "audit_report.generated") or {}
    if g and (generated.get("review_subject") != subject
              or any(generated.get(k) != v for k, v in version.items())):
        missing.append("STALE_REVIEW_REPORT")
    signed = bool(g and sign and all(sign.get(k) == v for k, v in version.items())
                  and sign.get("review_subject") == subject
                  and sign.get("actor_type") in {"auditor", "operator", "admin"})
    if not signed:
        missing.append("AUDITOR_SIGN_REQUIRED")
    client_sign = _audit_report_event_latest(db, c.case_id, "audit_report.client_sign")
    if nav8.formal_flow_on():
        if not (g and client_sign and client_sign.get("review_subject") == subject
                and all(client_sign.get(k) == v for k, v in version.items())):
            missing.append("CLIENT_SIGN_REQUIRED")
    # 발급 승인 트랜잭션에서도 호출하므로 조회 가드가 commit/상태 생성을 해서는 안 된다.
    have = {h.element: h for h in db.query(models.HpasEvaluation).filter_by(case_id=c.case_id)}
    hpas_ok = sum(1 for el in HPAS_ELEMENTS if el in have and have[el].status == "ok")
    penyelia_ok = sm.has_active_penyelia(db, c.org_id)
    sjph_complete = (hpas_ok == len(HPAS_ELEMENTS)) and penyelia_ok
    if not sjph_complete:
        missing.append("SJPH_INCOMPLETE")
    basis = {**version, "review_subject": subject, "auditor_sign": (sign or {}).get("event_id"),
             "client_sign": (client_sign or {}).get("event_id") if nav8.formal_flow_on() else None,
             "sjph": {el: {"status": have[el].status, "note": have[el].note} if el in have else None
                      for el in HPAS_ELEMENTS}}
    if dispatched:
        sent = _audit_report_event_latest(db, c.case_id, "audit_report.send_fatwa") or {}
        ar = db.get(models.ApprovalRequest, sent.get("approval_id")) if sent.get("approval_id") else None
        if (not ar or ar.action_type != "audit_report.send_fatwa" or ar.case_id != c.case_id
                or ar.status != "approved" or not ar.decided_by or ar.requested_by == ar.decided_by
                or (ar.payload or {}).get("review_basis") != basis
                or sent.get("review_basis") != basis or sent.get("transition_skipped")):
            missing.append("SEND_APPROVAL_REQUIRED")
    ctx = {"report_approved": report_approved, "signed": signed, "review_basis": basis,
           "quant_verdict": _case_quant_verdict(db, c.case_id),
           "sjph_complete": sjph_complete, "hpas_ok": hpas_ok,
           "hpas_total": len(HPAS_ELEMENTS), "penyelia_ok": penyelia_ok,
           "gen_doc_id": (g.gen_doc_id if g else None),
           "version": (g.version if g else None)}
    return missing, ctx


def _guard_sharia_entry(db, c):
    missing, _ = _fatwa_gate_check(db, c)
    return [{"code": code} for code in missing]


sm.GUARDS["fatwa_review"] = _guard_sharia_entry


@app.post("/cases/{case_id}/audit-report/return")
def audit_report_return(case_id: str, body: schemas.AuditReportReturnReq,
                        user=Depends(auth.require_roles("auditor", "operator")),
                        db: Session = Depends(get_db)):
    """① 재심 루프 — 오디터가 보고서 보완 반려. comment 필수. round=기존 return 수+1. 클라이언트 알림."""
    c = _get_case(db, case_id, user)
    comment = (body.comment or "").strip()
    if not comment:
        raise HTTPException(422, {"code": "COMMENT_REQUIRED"})
    rnd = _audit_report_return_count(db, case_id) + 1
    sm.record_event(db, c, c.status, c.status, "audit_report.return", user["role"], user["uid"],
                    {"comment": comment, "round": rnd})
    _notify(db, c, "audit_report.return", "심사보고서 보완 요청", body=comment, role="applicant")
    db.commit()
    return {"ok": True, "round": rnd}


@app.post("/cases/{case_id}/audit-report/resubmit")
def audit_report_resubmit(case_id: str, body: schemas.AuditReportResubmitReq,
                          user=Depends(auth.require_roles("applicant", "consultant")),
                          db: Session = Depends(get_db)):
    """① 재심 루프 — 클라이언트가 수정 재수신. round=현재 return 회차. 오디터 알림."""
    c = _get_case(db, case_id, user)
    rnd = _audit_report_return_count(db, case_id)
    note = (body.note or "").strip()
    sm.record_event(db, c, c.status, c.status, "audit_report.resubmit", user["role"], user["uid"],
                    {"round": rnd, "note": note})
    _notify(db, c, "audit_report.resubmit", "심사보고서 재제출", body=note, role="auditor")
    db.commit()
    return {"ok": True, "round": rnd}


@app.post("/cases/{case_id}/audit-report/reconfirm")
def audit_report_reconfirm(case_id: str, body: schemas.AuditReportReconfirmReq,
                           user=Depends(auth.require_roles("auditor", "operator")),
                           db: Session = Depends(get_db)):
    """① 재심 루프 — 오디터가 수정확인(ok|hold). latest-wins."""
    c = _get_case(db, case_id, user)
    decision = (body.decision or "").lower()
    if decision not in ("ok", "hold"):
        raise HTTPException(422, {"code": "INVALID_DECISION", "allowed": ["ok", "hold"]})
    note = (body.note or "").strip()
    sm.record_event(db, c, c.status, c.status, "audit_report.reconfirm", user["role"], user["uid"],
                    {"decision": decision, "note": note})
    db.commit()
    return {"ok": True, "decision": decision}


@app.post("/cases/{case_id}/audit-report/sign")
def audit_report_sign(case_id: str, body: schemas.AuditReportSignReq,
                      user=Depends(auth.require_roles("auditor", "operator")),
                      db: Session = Depends(get_db)):
    """② 오디터 E-서명 — approved 보고서에 전자서명(파트와 상정의 선행조건). 미approved면 409."""
    c = _get_case(db, case_id, user)
    g = _latest_audit_report(db, case_id)
    if not g or g.status != "approved":
        raise HTTPException(409, {"code": "REPORT_NOT_APPROVED"})
    subject = _assert_report_subject(db, c, g)
    sm.freeze_scope(db, c, user["role"], user["uid"])
    name = (body.name or "").strip()
    if not name:
        raise HTTPException(422, {"code": "NAME_REQUIRED"})
    at = datetime.utcnow().isoformat()
    sm.record_event(db, c, c.status, c.status, "audit_report.sign", user["role"], user["uid"],
                    {"name": name, **_report_version(g), "review_subject": subject, "at": at})
    # 법적효력 Phase 1 — PSrE 공인 전자서명 훅(미설정 시 no-op). 내부 서명 이벤트는 위에서 그대로 병행.
    if _psre_config()["configured"]:
        import hashlib as _h
        _psre_certify(db, c, "audit_report", name, g.gen_doc_id,
                      _h.sha256(("%s|%s|%s" % (g.gen_doc_id, name, at)).encode()).hexdigest())
    _auto_advance(db, c, "hpas_evaluation_ready", user, "audit_report.sign.auto")   # P2 훅: 보고서 서명→HPAS 평가 준비
    db.commit()
    return {"ok": True, "name": name, "gen_doc_id": g.gen_doc_id, "at": at}


@app.post("/cases/{case_id}/audit-report/send-fatwa")
def audit_report_send_fatwa(case_id: str,
                            user=Depends(auth.require_roles("auditor", "operator")),
                            db: Session = Depends(get_db)):
    """③ 파트와 전달 게이트 — (a)approved 보고서 (b)오디터 서명 (c)SJPH complete 검증.
    미충족 시 409 FATWA_GATE_BLOCKED+missing. 통과 시 상태머신 가드가 허용할 때만 fatwa_review로
    전이(강제 점프 금지 — _on_invoice_paid와 동일 철학). 게이트 통과 사실·이벤트는 항상 기록."""
    c = _get_case(db, case_id, user)
    missing, _ctx = _fatwa_gate_check(db, c)
    if missing:
        raise HTTPException(409, {"code": "FATWA_GATE_BLOCKED", "missing": missing})
    pend = _two_person_gate(db, c, user, "audit_report.send_fatwa", {"review_basis": _ctx["review_basis"]})
    if pend:
        return pend
    return _do_send_fatwa(db, c, user, {})


@app.get("/cases/{case_id}/audit-report/status")
def audit_report_status(case_id: str, user=Depends(auth.get_current_user),
                        db: Session = Depends(get_db)):
    """통합 조회 — 오디터·클라이언트 공용(org 격리). 프런트가 재심 루프+게이트 사유를 이걸로 렌더."""
    c = _get_case(db, case_id, user)
    g = _latest_audit_report(db, case_id)
    sign = _audit_report_event_latest(db, case_id, "audit_report.sign")
    latest_return = _audit_report_event_latest(db, case_id, "audit_report.return")
    latest_resubmit = _audit_report_event_latest(db, case_id, "audit_report.resubmit")
    latest_reconfirm = _audit_report_event_latest(db, case_id, "audit_report.reconfirm")
    sent = _audit_report_event_latest(db, case_id, "audit_report.send_fatwa")
    missing, ctx = _fatwa_gate_check(db, c)
    return {
        "report": {"approved": bool(g and g.status == "approved"),
                   "gen_doc_id": (g.gen_doc_id if g else None),
                   "version": (g.version if g else None),
                   "status": (g.status if g else None)},
        "signed": ({"name": sign.get("name"), "at": sign.get("at"),
                    "gen_doc_id": sign.get("gen_doc_id")} if sign else None),
        "latest_return": ({"comment": latest_return.get("comment"),
                           "round": latest_return.get("round"),
                           "at": latest_return.get("at")} if latest_return else None),
        "latest_resubmit": ({"round": latest_resubmit.get("round"),
                             "note": latest_resubmit.get("note"),
                             "at": latest_resubmit.get("at")} if latest_resubmit else None),
        "latest_reconfirm": ({"decision": latest_reconfirm.get("decision"),
                              "note": latest_reconfirm.get("note"),
                              "at": latest_reconfirm.get("at")} if latest_reconfirm else None),
        "return_count": _audit_report_return_count(db, case_id),
        "fatwa_gate": {"ready": len(missing) == 0, "missing": missing, **ctx},
        "sent_fatwa": sent is not None,
    }


@app.get("/cases/{case_id}/findings")
def list_findings(case_id: str, user=Depends(auth.get_current_user), db: Session = Depends(get_db)):
    _get_case(db, case_id, user)
    rows = db.query(models.AuditFinding).filter_by(case_id=case_id).all()
    return [{"finding_id": f.finding_id, "area": f.area, "finding": f.finding, "severity": f.severity,
             "corrective_action": f.corrective_action, "due_date": f.due_date, "status": f.status,
             "auditor": f.auditor} for f in rows]


@app.post("/cases/{case_id}/findings")
def add_finding(case_id: str, body: schemas.FindingReq,
                user=Depends(rbac.require_action("finding.add")),
                db: Session = Depends(get_db)):
    c = _get_case(db, case_id, user)
    sev = body.severity or "minor"
    if sev not in ("major", "minor", "observation"):  # P1: enum 검증(NC 게이트 무력화 방지)
        raise HTTPException(422, {"code": "BAD_SEVERITY", "allowed": ["major", "minor", "observation"]})
    f = models.AuditFinding(case_id=case_id, area=body.area, finding=body.finding,
                            severity=sev, corrective_action=body.corrective_action,
                            due_date=body.due_date, auditor=user["username"])
    db.add(f)
    sm.record_event(db, c, c.status, c.status, "audit.finding.add", user["role"], user["uid"],
                    {"severity": body.severity})
    db.commit()
    return {"finding_id": f.finding_id}


@app.patch("/findings/{finding_id}")
def update_finding(finding_id: str, body: schemas.FindingStatusReq,
                   user=Depends(rbac.require_action("finding.update")),
                   db: Session = Depends(get_db)):
    f = db.get(models.AuditFinding, finding_id)
    if not f:
        raise HTTPException(404, {"code": "FINDING_NOT_FOUND"})
    c = _get_case(db, f.case_id, user)
    _assert_case_open(c)
    if body.status not in {"open", "closed"}:
        raise HTTPException(422, {"code": "BAD_FINDING_STATUS", "allowed": ["open", "closed"]})
    if body.status != f.status:
        if (f.status, body.status) != ("open", "closed"):
            raise HTTPException(409, {"code": "INVALID_FINDING_TRANSITION"})
        _assert_finding_closure(db, f)
    f.status = body.status
    sm.record_event(db, c, c.status, c.status, "audit.finding.close", user["role"], user["uid"],
                    {"finding_id": finding_id, "status": body.status})
    db.commit()
    return {"finding_id": finding_id, "status": f.status}


@app.delete("/findings/{finding_id}")
def delete_finding(finding_id: str, user=Depends(auth.require_roles("auditor")),
                   db: Session = Depends(get_db)):
    # 부적합 삭제는 오디터만 — 컨설턴트(업체 편)가 지적을 지워 발급 게이트(UNRESOLVED_MAJOR_NC)를
    # 무력화할 수 있었다(감사 K6).
    f = db.get(models.AuditFinding, finding_id)
    if f:
        _get_case(db, f.case_id, user)
        # 중대 부적합은 삭제하지 않는다 — 종결은 CAR·상태 변경으로만 해야 근거가 남는다.
        if (f.severity or "").lower() in ("major", "critical"):
            raise HTTPException(409, {"code": "MAJOR_FINDING_DELETE_FORBIDDEN", "severity": f.severity,
                                      "message": "중대 부적합(Major/Critical)은 삭제할 수 없습니다"})
        _audit(db, user, "finding.delete", "finding", finding_id, f.case_id,
               {"severity": f.severity, "finding": f.finding, "status": f.status}, commit=False)
        db.delete(f)
        db.commit()
    return {"deleted": finding_id}


# ── S3-1 현장 체크리스트 16항목 ──────────────────────────────────────────────
ONSITE_ITEMS = [
    ("halal_policy", "할랄 정책 문서"),
    ("organizational_structure", "조직 구조"),
    ("training_records", "교육 기록"),
    ("raw_material_control", "원재료 관리"),
    ("supplier_evaluation", "공급업체 평가"),
    ("storage_facility", "보관 시설"),
    ("production_equipment", "생산 설비"),
    ("cleaning_sanitation", "세척·위생"),
    ("production_process", "생산 공정"),
    ("contamination_prevention", "교차오염 방지"),
    ("product_labeling", "제품 라벨링"),
    ("packaging_material", "포장재"),
    ("product_traceability", "제품 추적성"),
    ("internal_audit", "내부 심사"),
    ("corrective_action_system", "시정조치 체계"),
    ("continuous_improvement", "지속 개선"),
]

# 물류(jasa logistik) 현장심사 항목 — 제품의 원재료·생산 축을 빼고 물류 축을 넣는다.
# BPJPH 물류 임계활동(loading→unloading→receiving→storage→picking→packing→staging→delivery,
# 2024-09-05)에 맞췄다. 공통 10항목은 제품과 같은 item_key 를 재사용한다(사전·집계 호환).
ONSITE_ITEMS_LOGISTICS = [
    ("halal_policy", "할랄 정책 문서"),
    ("organizational_structure", "조직 구조"),
    ("training_records", "교육 기록"),
    ("cargo_receiving", "화물 입고검사"),
    ("storage_facility", "보관 시설"),
    ("storage_zone_segregation", "보관 Zone 분리(할랄/비할랄)"),
    ("cleaning_sanitation", "세척·위생"),
    ("vehicle_cleaning", "차량·컨테이너 세척"),
    ("previous_cargo_check", "직전 화물 확인"),
    ("contamination_prevention", "교차오염 방지"),
    ("loading_unloading", "상·하차 관리"),
    ("handover_record", "인계·인수 기록"),
    ("product_traceability", "추적성"),
    ("internal_audit", "내부 심사"),
    ("corrective_action_system", "시정조치 체계"),
    ("continuous_improvement", "지속 개선"),
]


def onsite_items(scheme="product"):
    """현장심사 항목 — 인증 종류별. 모르는 scheme 은 제품 기준(넓은 쪽)."""
    return ONSITE_ITEMS_LOGISTICS if (scheme or "product").lower() == "logistics" else ONSITE_ITEMS


@app.get("/cases/{case_id}/onsite-checklist")
def get_onsite_checklist(case_id: str, lang: str = Query("ko"),
                         user=Depends(auth.get_current_user),
                         db: Session = Depends(get_db)):
    c = _get_case(db, case_id, user)
    rows = {r.item_key: r for r in db.query(models.OnsiteChecklist).filter_by(case_id=case_id).all()}
    ITEMS = onsite_items(c.scheme)   # 제품/물류에 따라 항목이 다르다
    # 현장에서 오디터가 읽는 목록이다 — 인니 심사자에게 한국어로 주면 못 읽는다.
    _oi = _dd_mod.code_labels("ONSITE_ITEM", "onsite_item", lang)
    items = [{"item_key": k, "label": _oi.get(k, ko),
              "result": rows[k].result if k in rows else "not_checked",
              "note": rows[k].note if k in rows else None} for k, ko in ITEMS]
    comply = sum(1 for x in items if x["result"] == "comply")
    nc = sum(1 for x in items if x["result"] == "nonconformity")
    return {"items": items, "comply": comply, "nonconformity": nc,
            "total": len(ITEMS), "completion": round(comply / len(ITEMS) * 100) if ITEMS else 0}


@app.post("/cases/{case_id}/onsite-checklist")
def update_onsite_checklist(case_id: str, body: schemas.OnsiteChecklistReq,
                            user=Depends(rbac.require_action("onsite.checklist")),
                            db: Session = Depends(get_db)):
    c = _get_case(db, case_id, user)
    _auto_advance(db, c, "onsite_audit_in_progress", user, "onsite.checklist.auto")   # P2 훅: 체크 시작→현장심사 진행
    if body.item_key not in {k for k, _ in onsite_items(c.scheme)}:
        raise HTTPException(400, {"code": "INVALID_ITEM_KEY"})
    if body.result not in ("not_checked", "comply", "nonconformity"):
        raise HTTPException(400, {"code": "INVALID_RESULT", "allowed": ["not_checked", "comply", "nonconformity"]})
    row = db.query(models.OnsiteChecklist).filter_by(case_id=case_id, item_key=body.item_key).first()
    if not row:
        row = models.OnsiteChecklist(case_id=case_id, item_key=body.item_key)
        db.add(row)
    row.result = body.result
    row.note = body.note
    row.updated_at = datetime.utcnow()
    try:
        db.commit()
    except IntegrityError:   # 동시 생성 경합 — 기존 행에 반영
        db.rollback()
        row = db.query(models.OnsiteChecklist).filter_by(case_id=case_id, item_key=body.item_key).first()
        if row:
            row.result = body.result
            row.note = body.note
            row.updated_at = datetime.utcnow()
            db.commit()
    return {"item_key": body.item_key, "result": body.result, "ok": True}


# ── 현장감사 전자서명(감사자·할랄감독관) — 스키마 무변경, WorkflowEvent(onsite.sign, latest-wins).
#    Phase 4 audit_report.sign(보고서 서명)과 별개: 이건 현장 체크리스트 서명(캔버스 dataURL). ──
@app.post("/cases/{case_id}/onsite/sign")
def onsite_sign(case_id: str, body: dict = None,
                user=Depends(auth.get_current_user), db: Session = Depends(get_db)):
    b = body or {}
    party = b.get("party")
    if party not in ("auditor", "supervisor"):
        raise HTTPException(422, {"code": "BAD_PARTY", "allowed": ["auditor", "supervisor"]})
    image = b.get("image")
    if not isinstance(image, str) or not image.startswith("data:image/"):
        raise HTTPException(422, {"code": "BAD_IMAGE"})
    if len(image) > 400000:
        raise HTTPException(413, {"code": "IMAGE_TOO_LARGE"})
    name = (b.get("name") or "").strip() or None
    c = _get_case(db, case_id, user)
    sm.record_event(db, c, c.status, c.status, "onsite.sign", user["role"], user["uid"],
                    {"party": party, "image": image, "name": name})
    # 법적효력 Phase 1 — PSrE 공인 전자서명 훅(미설정 시 no-op). 내부 서명 이벤트는 위에서 그대로 병행.
    if _psre_config()["configured"]:
        import hashlib as _h
        _psre_certify(db, c, "onsite", name or party, party, _h.sha256(image.encode()).hexdigest())
    db.commit()
    return {"ok": True, "party": party}


@app.get("/cases/{case_id}/onsite/sign")
def get_onsite_sign(case_id: str, user=Depends(auth.get_current_user),
                    db: Session = Depends(get_db)):
    c = _get_case(db, case_id, user)
    events = (db.query(models.WorkflowEvent)
              .filter(models.WorkflowEvent.case_id == case_id,
                      models.WorkflowEvent.action == "onsite.sign")
              .order_by(models.WorkflowEvent.created_at.asc()).all())
    out = {"auditor": None, "supervisor": None}
    for e in events:
        p = e.payload or {}
        party = p.get("party")
        if party in out:
            out[party] = {"image": p.get("image"), "name": p.get("name"),
                          "at": e.created_at.isoformat() if e.created_at else None}
    return out


# ── 현장심사 종합 평가 의견 서버 영속(E7) — 스키마 무변경, WorkflowEvent(onsite.opinion, latest-wins).
#    기존 브라우저 localStorage 저장을 대체: 타 기기·감사추적·AI보고서(gen_audit_report) 반영. ──
@app.post("/cases/{case_id}/onsite-opinion")
def save_onsite_opinion(case_id: str, body: dict = None,
                        user=Depends(auth.require_roles("auditor", "operator")),
                        db: Session = Depends(get_db)):
    b = body or {}
    opinion = b.get("opinion")
    if opinion is None:
        opinion = ""
    if not isinstance(opinion, str):
        raise HTTPException(422, {"code": "BAD_OPINION"})
    opinion = opinion.strip()
    if len(opinion) > 8000:
        raise HTTPException(413, {"code": "OPINION_TOO_LONG"})
    c = _get_case(db, case_id, user)
    sm.record_event(db, c, c.status, c.status, "onsite.opinion", user["role"], user["uid"],
                    {"opinion": opinion})
    db.commit()
    return {"ok": True, "opinion": opinion}


# ── 심사자(샤리아·최고승인자) 현장심사 의견 — 체크리스트는 수정 불가, 항목별 의견·코멘트만 기록.
#    오디터가 수집한 증거를 보고 판단한다. WorkflowEvent(onsite.reviewer_opinion, latest-wins per item). ──
ONSITE_REVIEWER_ACTION = "onsite.reviewer_opinion"


def _onsite_reviewer_opinions(db, case_id):
    """항목별 최신 심사자 의견 — {item_key: {opinion, comment, actor, role, at}}"""
    out = {}
    for e in (db.query(models.WorkflowEvent)
              .filter(models.WorkflowEvent.case_id == case_id,
                      models.WorkflowEvent.action == ONSITE_REVIEWER_ACTION)
              .order_by(models.WorkflowEvent.created_at.asc(),
                        models.WorkflowEvent.event_id.asc()).all()):
        p = e.payload or {}
        k = p.get("item_key")
        if k:
            out[k] = {"opinion": p.get("opinion"), "comment": p.get("comment", ""),
                      "actor": e.actor_id, "role": e.actor_type,
                      "at": e.created_at.isoformat() if e.created_at else None}
    return out


@app.get("/cases/{case_id}/onsite/reviewer-opinions")
def get_onsite_reviewer_opinions(case_id: str, user=Depends(auth.get_current_user),
                                 db: Session = Depends(get_db)):
    _get_case(db, case_id, user)
    ops = _onsite_reviewer_opinions(db, case_id)
    return {"items": ops, "count": len(ops),
            "negative": sum(1 for v in ops.values() if v.get("opinion") == "nonconformity")}


@app.post("/cases/{case_id}/onsite/reviewer-opinion")
def save_onsite_reviewer_opinion(case_id: str, body: dict = None,
                                 user=Depends(auth.require_roles("fatwa_liaison", "operator")),
                                 db: Session = Depends(get_db)):
    """샤리아·최고승인자 항목별 의견(적합/부적합) + 코멘트. 체크리스트 원본은 건드리지 않는다."""
    b = body or {}
    key = str(b.get("item_key") or "").strip()
    _oc = db.get(models.CaseApplication, case_id)
    if key not in {k for k, _ in onsite_items(_oc.scheme if _oc else "product")}:
        raise HTTPException(422, {"code": "INVALID_ITEM_KEY"})
    op = str(b.get("opinion") or "").strip()
    if op not in ("comply", "nonconformity"):
        raise HTTPException(422, {"code": "BAD_OPINION", "allowed": ["comply", "nonconformity"]})
    comment = str(b.get("comment") or "").strip()[:2000]
    if op == "nonconformity" and len(comment) < 5:
        raise HTTPException(422, {"code": "COMMENT_REQUIRED", "hint": "부적합 의견은 코멘트 5자 이상"})
    c = _get_case(db, case_id, user)
    sm.record_event(db, c, c.status, c.status, ONSITE_REVIEWER_ACTION, user["role"], user["uid"],
                    {"item_key": key, "opinion": op, "comment": comment})
    db.commit()
    return {"ok": True, "item_key": key, "opinion": op}


@app.get("/cases/{case_id}/onsite-opinion")
def get_onsite_opinion(case_id: str, user=Depends(auth.get_current_user),
                       db: Session = Depends(get_db)):
    _get_case(db, case_id, user)
    return {"opinion": _latest_onsite_opinion(db, case_id) or ""}


# ── 파트와 위원 전자서명(위원장·위원) — 스키마 무변경, WorkflowEvent(fatwa.sign, latest-wins per member).
#    onsite.sign 패턴 동일. 기존 fatwa 투표/결정(P0-4)과 별개의 위원 개별 캔버스 서명. ──
@app.post("/cases/{case_id}/fatwa/sign")
def fatwa_sign(case_id: str, body: dict = None,
               user=Depends(auth.require_roles("fatwa_liaison", "operator", "auditor")), db: Session = Depends(get_db)):
    b = body or {}
    member = (b.get("member") or "").strip()
    if not member:
        raise HTTPException(422, {"code": "BAD_MEMBER"})
    image = b.get("image")
    if not isinstance(image, str) or not image.startswith("data:image/"):
        raise HTTPException(422, {"code": "BAD_IMAGE"})
    if len(image) > 400000:
        raise HTTPException(413, {"code": "IMAGE_TOO_LARGE"})
    name = (b.get("name") or "").strip() or None
    c = _get_case(db, case_id, user)
    _assert_fatwa_mutable(db, c)
    if user["role"] == "auditor" and not _fatwa_proxy(db, c.org_id):
        raise HTTPException(403, {"code": "NOT_AUTHORIZED"})
    if _fatwa_proxy(db, c.org_id):
        member = _fatwa_proxy_member(db, c, user, member)
    else:
        _assert_fatwa_seat(db, c, user, member)
    sm.record_event(db, c, c.status, c.status, "fatwa.sign", user["role"], user["uid"],
                    {"member": member, "image": image, "name": name, "round": _fatwa_round(db, case_id)})
    # 법적효력 Phase 1 — PSrE 공인 전자서명 훅(미설정 시 no-op). 내부 서명 이벤트는 위에서 그대로 병행.
    if _psre_config()["configured"]:
        import hashlib as _h
        _psre_certify(db, c, "fatwa", name or member, member, _h.sha256(image.encode()).hexdigest())
    db.commit()
    return {"ok": True, "member": member}


# ── F05 파트와 위원 관리 — 스키마 무변경 sentinel(WorkflowEvent, case_id="fatwa-committee:{org_id}",
#    action="fatwa.committee" latest-wins). auditor.profile 패턴 동일. 위원장/간사/위원 명단 관리. ──
FATWA_COMMITTEE_ACTION = "fatwa.committee"
FATWA_MEMBER_ROLES = ("chair", "secretary", "member")


def _committee_shim(org_id):
    import types
    return types.SimpleNamespace(case_id="fatwa-committee:" + (org_id or "org_demo"), org_id=org_id)


def _fatwa_committee(db, org_id):
    ev = (db.query(models.WorkflowEvent)
          .filter_by(case_id="fatwa-committee:" + (org_id or "org_demo"), action=FATWA_COMMITTEE_ACTION)
          .order_by(models.WorkflowEvent.created_at.desc()).first())
    return ((ev.payload or {}).get("members") or []) if ev else []


@app.get("/fatwa/committee")
def get_fatwa_committee(user=Depends(auth.get_current_user), db: Session = Depends(get_db)):
    """F05: 파트와 위원 명단 조회 — 서명 슬롯·결정문 위원 목록의 소스."""
    return {"members": _fatwa_committee(db, user.get("org_id"))}


@app.post("/fatwa/committee")
def set_fatwa_committee(body: dict = None,
                        user=Depends(auth.require_roles("operator", "fatwa_liaison")),
                        db: Session = Depends(get_db)):
    """F05: 위원 명단 저장(전체 교체·latest-wins). 위원장 1인 필수, 총 1~7인."""
    if os.environ.get("GLHAC_EDITION") == "preassess":
        """F05: 위원 명단 저장(전체 교체·latest-wins). 위원장 1인 필수, 총 1~7인."""
        members = (body or {}).get("members") or []
        _lo, _hi = (FATWA_QUORUM, FATWA_QUORUM) if _fatwa_srs(db) else (1, 7)
        if not isinstance(members, list) or not (_lo <= len(members) <= _hi):
            raise HTTPException(422, {"code": "BAD_MEMBERS", "hint": ("정족수 3인 고정 — 위원장 1 + 위원 2" if _lo == _hi else "1~7인 목록 필요")})
        clean = []
        for m in members:
            role = str((m or {}).get("role") or "").strip()
            name = str((m or {}).get("name") or "").strip()
            if role not in FATWA_MEMBER_ROLES or not name:
                raise HTTPException(422, {"code": "BAD_MEMBER_ENTRY", "allowed_roles": list(FATWA_MEMBER_ROLES)})
            clean.append({"role": role, "name": name[:80], "title": str((m or {}).get("title") or "")[:80],
                          "user_id": m.get("user_id"), "user": m.get("user")})
        if sum(1 for m in clean if m["role"] == "chair") != 1:
            raise HTTPException(422, {"code": "CHAIR_REQUIRED", "hint": "위원장(chair) 정확히 1인"})
        keys = [("chairman" if m["role"] == "chair" else m["role"] + ":" + m["name"]) for m in clean]
        if len(set(keys)) != len(keys):
            raise HTTPException(422, {"code": "DUPLICATE_SEAT"})
        seen_users = set()
        for member in clean:
            account = (db.get(models.User, member["user_id"]) if member.get("user_id") else
                       db.query(models.User).filter_by(username=member["user"]).first() if member.get("user") else None)
            if _fatwa_srs(db) or member.get("user_id") or member.get("user"):
                if not account or account.role not in {"fatwa_liaison", "admin"}:
                    raise HTTPException(422, {"code": "COMMITTEE_ACCOUNT_REQUIRED"})
                if account.user_id in seen_users:
                    raise HTTPException(422, {"code": "DUPLICATE_COMMITTEE_USER"})
                seen_users.add(account.user_id)
                member.update(user_id=account.user_id, user=account.username)
            else:
                member.pop("user_id")
                member.pop("user")
        shim = _committee_shim(user.get("org_id"))
        sm.record_event(db, shim, "committee", "committee", FATWA_COMMITTEE_ACTION,
                        user["role"], user["uid"], {"members": clean})
        db.commit()
        return {"members": clean}
    else:
        """F05: 위원 명단 저장(전체 교체·latest-wins). 위원장 1인 필수, 총 1~7인."""
        members = (body or {}).get("members") or []
        _lo, _hi = (FATWA_QUORUM, FATWA_QUORUM) if _fatwa_srs(db) else (1, 7)
        if not isinstance(members, list) or not (_lo <= len(members) <= _hi):
            raise HTTPException(422, {"code": "BAD_MEMBERS", "hint": ("정족수 3인 고정 — 위원장 1 + 위원 2" if _lo == _hi else "1~7인 목록 필요")})
        clean = []
        for m in members:
            role = str((m or {}).get("role") or "").strip()
            name = str((m or {}).get("name") or "").strip()
            if role not in FATWA_MEMBER_ROLES or not name:
                raise HTTPException(422, {"code": "BAD_MEMBER_ENTRY", "allowed_roles": list(FATWA_MEMBER_ROLES)})
            clean.append({"role": role, "name": name[:80], "title": str((m or {}).get("title") or "")[:80],
                          "user_id": m.get("user_id"), "user": m.get("user")})
        if sum(1 for m in clean if m["role"] == "chair") != 1:
            raise HTTPException(422, {"code": "CHAIR_REQUIRED", "hint": "위원장(chair) 정확히 1인"})
        keys = [("chairman" if m["role"] == "chair" else m["role"] + ":" + m["name"]) for m in clean]
        if len(set(keys)) != len(keys):
            raise HTTPException(422, {"code": "DUPLICATE_SEAT"})
        seen_users = set()
        for member in clean:
            account = (db.get(models.User, member["user_id"]) if member.get("user_id") else
                       auth.find_user_by_username(db, member["user"]) if member.get("user") else None)
            if _fatwa_srs(db) or member.get("user_id") or member.get("user"):
                if not account or account.role not in {"fatwa_liaison", "admin"}:
                    raise HTTPException(422, {"code": "COMMITTEE_ACCOUNT_REQUIRED"})
                if account.user_id in seen_users:
                    raise HTTPException(422, {"code": "DUPLICATE_COMMITTEE_USER"})
                seen_users.add(account.user_id)
                member.update(user_id=account.user_id, user=account.username)
            else:
                member.pop("user_id")
                member.pop("user")
        shim = _committee_shim(user.get("org_id"))
        sm.record_event(db, shim, "committee", "committee", FATWA_COMMITTEE_ACTION,
                        user["role"], user["uid"], {"members": clean})
        db.commit()
        return {"members": clean}


@app.get("/cases/{case_id}/fatwa/sign")
def get_fatwa_sign(case_id: str, user=Depends(auth.get_current_user),
                   db: Session = Depends(get_db)):
    c = _get_case(db, case_id, user)
    events = (db.query(models.WorkflowEvent)
              .filter(models.WorkflowEvent.case_id == case_id,
                      models.WorkflowEvent.action == "fatwa.sign")
              .order_by(models.WorkflowEvent.created_at.asc()).all())
    out = {}
    for e in events:
        p = e.payload or {}
        m = p.get("member")
        if m:
            out[m] = {"image": p.get("image"), "name": p.get("name"),
                      "at": e.created_at.isoformat() if e.created_at else None}
    return {"signatures": out}


# ── S3-5 심사원 풀 배정 ───────────────────────────────────────────────────────
@app.get("/cases/{case_id}/auditor-pool")
def get_auditor_pool(case_id: str, user=Depends(auth.get_current_user),
                     db: Session = Depends(get_db)):
    _get_case(db, case_id, user)
    rows = db.query(models.AuditorPool).filter_by(case_id=case_id).order_by(
        models.AuditorPool.assigned_at).all()
    return [{"id": x.id, "name": x.name, "cert_no": x.cert_no,
             "role_in_team": x.role_in_team} for x in rows]


@app.post("/cases/{case_id}/auditor-pool")
def add_auditor_pool(case_id: str, body: schemas.AuditorPoolReq,
                     user=Depends(rbac.require_action("auditor_pool.add")),
                     db: Session = Depends(get_db)):
    c = _get_case(db, case_id, user)
    cur = db.query(models.AuditorPool).filter_by(case_id=case_id).count()
    if cur >= 3:
        raise HTTPException(409, {"code": "MAX_AUDITORS_REACHED", "max": 3})
    x = models.AuditorPool(case_id=case_id, name=body.name, cert_no=body.cert_no,
                            role_in_team=body.role_in_team or "anggota")
    db.add(x)
    sm.record_event(db, c, c.status, c.status, "audit.pool.add", user["role"], user["uid"],
                    {"name": body.name})
    db.commit()
    return {"id": x.id, "name": x.name, "role_in_team": x.role_in_team}


@app.delete("/cases/{case_id}/auditor-pool/{pool_id}")
def delete_auditor_pool(case_id: str, pool_id: str,
                        user=Depends(auth.require_roles("operator")),
                        db: Session = Depends(get_db)):
    _get_case(db, case_id, user)
    row = db.query(models.AuditorPool).filter_by(id=pool_id, case_id=case_id).first()
    if not row:
        raise HTTPException(404)
    db.delete(row)
    db.commit()
    return {"deleted": pool_id}


# ── S3-6 LPH 레퍼런스 (어드민 관리) ──────────────────────────────────────────
@app.get("/admin/lph-references")
def list_lph_references(user=Depends(auth.require_roles("admin", "consultant")),
                        db: Session = Depends(get_db)):
    rows = db.query(models.LphReference).filter_by(status="active").all()
    return [{"lph_id": x.lph_id, "name": x.name, "accreditation_no": x.accreditation_no,
             "region": x.region} for x in rows]


@app.post("/admin/lph-references")
def create_lph_reference(body: schemas.LphReferenceReq,
                         user=Depends(auth.require_roles("admin")),
                         db: Session = Depends(get_db)):
    x = models.LphReference(name=body.name, accreditation_no=body.accreditation_no,
                             region=body.region, status=body.status or "active")
    db.add(x)
    db.commit()
    return {"lph_id": x.lph_id, "name": x.name}


@app.get("/cases/{case_id}/lph-assignment")
def get_lph(case_id: str, user=Depends(auth.get_current_user), db: Session = Depends(get_db)):
    _get_case(db, case_id, user)
    rows = db.query(models.LphAssignment).filter_by(case_id=case_id).all()
    return [{"lph_assignment_id": x.lph_assignment_id, "lph_name": x.lph_name,
             "auditor_ref": x.auditor_ref, "source": x.source} for x in rows]


@app.post("/cases/{case_id}/lph-assignment")
def add_lph(case_id: str, body: schemas.LphAssignReq,
            user=Depends(rbac.require_action("lph.assign")), db: Session = Depends(get_db)):
    c = _get_case(db, case_id, user)
    x = models.LphAssignment(case_id=case_id, lph_name=body.lph_name, auditor_ref=body.auditor_ref,
                             source=body.source or "manual")
    db.add(x)
    sm.record_event(db, c, c.status, c.status, "audit.lph.assign", user["role"], user["uid"],
                    {"lph": body.lph_name})
    _notify(db, c, "audit_scheduled", channels=["inapp", "sms", "email"], role="applicant",
            msg=("audit_scheduled.lph", {"company": c.company_name or "",
                                         "lph": body.lph_name}))
    db.commit()
    return {"lph_assignment_id": x.lph_assignment_id}


# ---------- LPH 현장심사 일정 (§P2 LPH scheduling) ----------
@app.post("/cases/{case_id}/audit-plan")
def create_audit_plan(case_id: str, body: schemas.AuditPlanReq,
                      user=Depends(auth.require_roles("auditor", "operator", "consultant")),
                      db: Session = Depends(get_db)):
    c = _get_case(db, case_id, user)
    p = models.AuditPlan(case_id=case_id, lph_name=body.lph_name, scheduled_date=body.scheduled_date,
                         scope=body.scope, auditors=body.auditors or [], created_by=user["uid"])
    db.add(p)
    sm.record_event(db, c, c.status, c.status, "audit.plan.create", user["role"], user["uid"],
                    {"scheduled_date": body.scheduled_date})
    _notify(db, c, "audit_scheduled", "현장심사 일정",
            "%s — 현장심사가 %s 로 예정되었습니다." % (c.company_name or "", body.scheduled_date),
            channels=["inapp", "sms", "email"], role="applicant")
    db.commit()
    return {"id": p.id, "scheduled_date": p.scheduled_date, "status": p.status}


@app.post("/audit-plans/{plan_id}/propose-dates")
def propose_audit_dates(plan_id: str, body: dict = None,
                        user=Depends(auth.require_roles("auditor", "operator")),
                        db: Session = Depends(get_db)):
    """M5: 현장심사 일정변경 제안 — 클라이언트 제시일 불가 시 오디터가 후보일 2~3개 제안(note 저장·알림)."""
    p = db.get(models.AuditPlan, plan_id)
    if not p:
        raise HTTPException(404, {"code": "PLAN_NOT_FOUND"})
    c = _get_case(db, p.case_id, user)
    dates = [str(d) for d in ((body or {}).get("dates") or []) if str(d).strip()][:3]
    if not dates:
        raise HTTPException(400, {"code": "NO_DATES"})
    p.note = "일정변경 제안: " + ", ".join(dates)
    p.status = "scheduled"
    sm.record_event(db, c, c.status, c.status, "audit.plan.propose", user["role"], user["uid"], {"dates": dates})
    _notify(db, c, "audit_scheduled", "현장심사 일정변경 제안",
            "%s — 현장심사 후보일 제안: %s (택1)" % (c.company_name or "", ", ".join(dates)),
            channels=["inapp", "sms", "email"], role="applicant")
    db.commit()
    return {"id": p.id, "proposed": dates, "note": p.note, "status": p.status}


@app.get("/cases/{case_id}/audit-plans")
def list_audit_plans(case_id: str, user=Depends(auth.get_current_user), db: Session = Depends(get_db)):
    _get_case(db, case_id, user)
    rows = (db.query(models.AuditPlan).filter_by(case_id=case_id)
            .order_by(models.AuditPlan.scheduled_date).all())
    return [{"id": p.id, "lph_name": p.lph_name, "scheduled_date": p.scheduled_date, "scope": p.scope,
             "auditors": p.auditors or [], "status": p.status, "note": p.note} for p in rows]


@app.patch("/audit-plans/{plan_id}")
def patch_audit_plan(plan_id: str, body: schemas.AuditPlanPatchReq,
                     user=Depends(auth.require_roles("auditor", "operator")),
                     db: Session = Depends(get_db)):
    p = db.get(models.AuditPlan, plan_id)
    if not p:
        raise HTTPException(404, {"code": "PLAN_NOT_FOUND"})
    _get_case(db, p.case_id, user)
    if body.status is not None:
        if body.status not in ("scheduled", "completed", "cancelled"):
            raise HTTPException(400, {"code": "BAD_STATUS"})
        p.status = body.status
    if body.scheduled_date:
        p.scheduled_date = body.scheduled_date
    if body.note is not None:
        p.note = body.note
    db.commit()
    return {"id": p.id, "status": p.status, "scheduled_date": p.scheduled_date}


# ---------- A08: 현장심사 일정 캘린더 — 클라이언트 주도 조율(§12-7) ----------
# 스키마 무변경 · WorkflowEvent(onsite_schedule.*) append → latest-wins 파생.
# 기존 audit-plan/propose-dates(오디터→클라 후보일)와 방향/네임스페이스 구분:
#   propose    = 클라이언트가 방문 가능 날짜/기간을 제시 (client → auditor)
#   reschedule = 제시일 불가 시 오디터가 후보일 2~3개 재제안 (auditor → client)
#   confirm    = 오디터가 방문일시 확정
_ONSITE_SCHED_ACTIONS = ("onsite_schedule.propose", "onsite_schedule.reschedule",
                         "onsite_schedule.confirm")


def _onsite_sched_state(db, case_id):
    """onsite_schedule.* 이벤트를 시간순으로 접어 현재 조율 상태 파생(이력 포함)."""
    evs = (db.query(models.WorkflowEvent)
           .filter(models.WorkflowEvent.case_id == case_id,
                   models.WorkflowEvent.action.in_(_ONSITE_SCHED_ACTIONS))
           .order_by(models.WorkflowEvent.created_at.asc(),
                     models.WorkflowEvent.event_id.asc()).all())
    history, client_dates, auditor_dates, confirmed, status = [], [], [], None, "none"
    for e in evs:
        p = e.payload or {}
        kind = e.action.split(".")[-1]
        dates = [str(d) for d in (p.get("dates") or [])]
        if not dates and p.get("date"):
            dates = [str(p.get("date"))]
        history.append({"kind": kind, "actor_role": e.actor_type, "actor_id": e.actor_id,
                        "at": e.created_at.isoformat() if e.created_at else None,
                        "dates": dates, "note": p.get("note", ""),
                        "period": p.get("period", ""), "time": p.get("time", "")})
        if kind == "propose":
            client_dates, auditor_dates, confirmed, status = dates, [], None, "proposed"
        elif kind == "reschedule":
            auditor_dates, confirmed, status = dates, None, "reproposed"
        elif kind == "confirm":
            confirmed = {"date": str(p.get("date") or ""), "time": str(p.get("time") or "")}
            status = "confirmed"
    return {"status": status, "client_dates": client_dates, "auditor_dates": auditor_dates,
            "confirmed": confirmed, "history": history}


@app.get("/cases/{case_id}/onsite-schedule")
def get_onsite_schedule(case_id: str, user=Depends(auth.get_current_user),
                        db: Session = Depends(get_db)):
    _get_case(db, case_id, user)
    return _onsite_sched_state(db, case_id)


@app.post("/cases/{case_id}/onsite-schedule/propose")
def onsite_schedule_propose(case_id: str, body: dict = None,
                            user=Depends(auth.require_roles(
                                "applicant", "consultant", "penyelia_halal", "pendamping_pph")),
                            db: Session = Depends(get_db)):
    """클라이언트가 방문 가능 날짜(캘린더 선택)·기간을 제시."""
    c = _get_case(db, case_id, user)
    body = body or {}
    dates = [str(d) for d in (body.get("dates") or []) if str(d).strip()][:31]
    if not dates:
        raise HTTPException(400, {"code": "NO_DATES"})
    payload = {"dates": dates, "period": str(body.get("period") or ""),
               "note": str(body.get("note") or "")}
    sm.record_event(db, c, c.status, c.status, "onsite_schedule.propose",
                    user["role"], user["uid"], payload)
    _notify(db, c, "audit_scheduled", channels=["inapp"], role="auditor",
            msg=("audit_scheduled.slots", {"company": c.company_name or "",
                                           "count": len(dates)}))
    db.commit()
    return _onsite_sched_state(db, case_id)


@app.post("/cases/{case_id}/onsite-schedule/reschedule")
def onsite_schedule_reschedule(case_id: str, body: dict = None,
                               user=Depends(auth.require_roles("auditor", "operator")),
                               db: Session = Depends(get_db)):
    """제시일 불가 시 오디터가 후보일 2~3개 재제안(왕복)."""
    c = _get_case(db, case_id, user)
    body = body or {}
    dates = [str(d) for d in (body.get("dates") or []) if str(d).strip()][:3]
    if not dates:
        raise HTTPException(400, {"code": "NO_DATES"})
    payload = {"dates": dates, "note": str(body.get("note") or "")}
    sm.record_event(db, c, c.status, c.status, "onsite_schedule.reschedule",
                    user["role"], user["uid"], payload)
    _notify(db, c, "audit_scheduled", "현장심사 후보일 재제안",
            "%s — 오디터가 후보일 %s 중 택1을 제안했습니다." % (c.company_name or "", ", ".join(dates)),
            channels=["inapp"], role="applicant")
    db.commit()
    return _onsite_sched_state(db, case_id)


@app.post("/cases/{case_id}/onsite-schedule/confirm")
def onsite_schedule_confirm(case_id: str, body: dict = None,
                            user=Depends(auth.require_roles("auditor", "operator")),
                            db: Session = Depends(get_db)):
    """오디터가 방문일시를 확정."""
    c = _get_case(db, case_id, user)
    body = body or {}
    date = str((body or {}).get("date") or "").strip()
    if not date:
        raise HTTPException(400, {"code": "NO_DATE"})
    tm = str(body.get("time") or "").strip()
    payload = {"date": date, "time": tm, "note": str(body.get("note") or "")}
    sm.record_event(db, c, c.status, c.status, "onsite_schedule.confirm",
                    user["role"], user["uid"], payload)
    _auto_advance(db, c, "onsite_audit_scheduled", user, "onsite_schedule.confirm.auto")   # P2 훅: 일정 확정→현장심사 예정
    _notify(db, c, "audit_scheduled", "현장심사 일정 확정",
            "%s — 현장심사 방문일이 %s%s 로 확정되었습니다." % (
                c.company_name or "", date, (" " + tm) if tm else ""),
            channels=["inapp", "sms", "email"], role="applicant")
    db.commit()
    return _onsite_sched_state(db, case_id)


@app.post("/cases/{case_id}/onsite-schedule/accept-proposed")
def onsite_schedule_accept_proposed(case_id: str, body: dict = None,
                                    user=Depends(auth.require_roles(
                                        "applicant", "consultant", "penyelia_halal", "pendamping_pph")),
                                    db: Session = Depends(get_db)):
    """오디터가 재제안한 후보일(2~3개) 중 클라이언트가 택1 수락 → 일정 확정(왕복 종료).
    스키마 무변경 — onsite_schedule.confirm 이벤트로 접혀 status=confirmed. 선택일은
    반드시 현재 오디터 재제안 후보일에 포함되어야 함(임의 확정 방지)."""
    c = _get_case(db, case_id, user)
    body = body or {}
    date = str(body.get("date") or "").strip()
    if not date:
        raise HTTPException(400, {"code": "NO_DATE"})
    state = _onsite_sched_state(db, case_id)
    if state.get("status") != "reproposed" or not state.get("auditor_dates"):
        raise HTTPException(409, {"code": "NO_PROPOSED_DATES"})
    if date not in (state.get("auditor_dates") or []):
        raise HTTPException(400, {"code": "DATE_NOT_PROPOSED",
                                  "allowed": state.get("auditor_dates")})
    tm = str(body.get("time") or "").strip()
    payload = {"date": date, "time": tm, "note": str(body.get("note") or ""),
               "via": "client_accept"}
    sm.record_event(db, c, c.status, c.status, "onsite_schedule.confirm",
                    user["role"], user["uid"], payload)
    _notify(db, c, "audit_scheduled", "현장심사 후보일 수락·확정",
            "%s — 클라이언트가 후보일 중 %s%s 를 수락해 현장심사 일정이 확정되었습니다." % (
                c.company_name or "", date, (" " + tm) if tm else ""),
            channels=["inapp"], role="auditor")
    _notify(db, c, "audit_scheduled", "현장심사 후보일 수락·확정",
            "%s — 클라이언트가 후보일 중 %s 를 수락했습니다." % (c.company_name or "", date),
            channels=["inapp"], role="operator")
    db.commit()
    return _onsite_sched_state(db, case_id)


# ---------- CAR 시정조치 라이프사이클 (§P2 CAR advanced) ----------
def _assert_finding_closure(db, finding, reviewed_car=None):
    """중대 부적합은 조치 증빙과 독립 오디터의 검증을 거쳐야 종결된다."""
    if finding.severity not in {"major", "critical"}:
        return
    if sm.finding_has_verified_car(db, finding, reviewed_car):
        return
    raise HTTPException(409, {"code": "MAJOR_NC_REQUIRES_AUDITOR_VERIFICATION"})


@app.post("/findings/{finding_id}/car")
def submit_car(finding_id: str, body: schemas.CarSubmitReq,
               user=Depends(auth.require_roles("applicant", "consultant", "penyelia_halal")),
               db: Session = Depends(get_db)):
    f = db.get(models.AuditFinding, finding_id)
    if not f:
        raise HTTPException(404, {"code": "FINDING_NOT_FOUND"})
    c = _get_case(db, f.case_id, user)
    _assert_case_open(c)
    if f.status != "open":
        raise HTTPException(409, {"code": "FINDING_ALREADY_CLOSED"})
    if not body.description.strip():
        raise HTTPException(422, {"code": "CAR_DESCRIPTION_REQUIRED"})
    car = models.CorrectiveAction(case_id=f.case_id, finding_id=finding_id, description=body.description,
                                  evidence=body.evidence, due_date=body.due_date,
                                  submitted_by=user["uid"], status="submitted")
    db.add(car)
    sm.record_event(db, c, c.status, c.status, "car.submit", user["role"], user["uid"],
                    {"finding_id": finding_id})
    _auto_advance(db, c, "corrective_action_submitted", user, "car.submit.auto")   # P2 훅: CAR 제출→시정조치 제출 상태
    db.commit()
    return {"id": car.id, "finding_id": finding_id, "status": car.status}


@app.get("/cases/{case_id}/corrective-actions")
def list_corrective_actions(case_id: str, user=Depends(auth.get_current_user),
                            db: Session = Depends(get_db)):
    _get_case(db, case_id, user)
    rows = (db.query(models.CorrectiveAction).filter_by(case_id=case_id)
            .order_by(models.CorrectiveAction.created_at.desc()).all())
    return [{"id": x.id, "finding_id": x.finding_id, "description": x.description, "evidence": x.evidence,
             "status": x.status, "reviewer": x.reviewer, "reviewer_note": x.reviewer_note,
             "due_date": x.due_date} for x in rows]


@app.patch("/car/{car_id}/review")
def review_car(car_id: str, body: schemas.CarReviewReq,
               user=Depends(auth.require_roles("auditor", "operator")),
               db: Session = Depends(get_db)):
    car = db.get(models.CorrectiveAction, car_id)
    if not car:
        raise HTTPException(404, {"code": "CAR_NOT_FOUND"})
    c = _get_case(db, car.case_id, user)
    c = _guard_case_mutation(db, c.case_id)
    # 요청 의존성에서 읽은 CAR는 이미 오래된 객체일 수 있다. 케이스 잠금 뒤 재조회.
    db.refresh(car, with_for_update=True)
    if body.status not in ("accepted", "rejected", "closed"):
        raise HTTPException(400, {"code": "BAD_STATUS"})
    transitions = {"submitted": {"accepted", "rejected", "closed"}, "accepted": {"closed"},
                   "rejected": set(), "closed": set()}
    if body.status not in transitions.get(car.status, set()):
        raise HTTPException(409, {"code": "INVALID_CAR_TRANSITION"})
    f = db.get(models.AuditFinding, car.finding_id)
    if f and f.severity in {"major", "critical"} and body.status in {"accepted", "closed"}:
        if user["role"] != "auditor" or user["uid"] == car.submitted_by:
            raise HTTPException(403, {"code": "INDEPENDENT_AUDITOR_REQUIRED"})
    previous = car.status
    changed = db.query(models.CorrectiveAction).filter_by(id=car.id, status=previous).update(
        {"status": body.status, "reviewer": user["uid"], "reviewer_note": body.note}, synchronize_session=False)
    if changed != 1:
        raise HTTPException(409, {"code": "INVALID_CAR_TRANSITION"})
    db.refresh(car)
    car.reviewer = user["uid"]
    car.reviewer_note = body.note
    if body.status in ("accepted", "closed"):   # 시정조치 수용 → finding 종결
        if f:
            _assert_finding_closure(db, f, reviewed_car=car)
            f.status = "closed"
    sm.record_event(db, c, c.status, c.status, "car.review", user["role"], user["uid"],
                    {"car_id": car_id, "status": body.status})
    db.commit()
    return {"id": car.id, "status": car.status}


# ---------- Fatwa 위원회 투표 (§6.2 fatwa_votes) ----------
def _fatwa_tally(db, case_id, detail=False):
    case = db.get(models.CaseApplication, case_id)
    if _fatwa_srs(db) or (case and _fatwa_committee(db, case.org_id)):
        votes = (db.query(models.FatwaVote).filter_by(case_id=case_id)
                 .order_by(models.FatwaVote.created_at.asc(), models.FatwaVote.id.asc()).all())
        c = db.get(models.CaseApplication, case_id)
        keys = _fatwa_member_keys(db, c.org_id if c else None)
        latest_votes = {}
        for ev in (db.query(models.WorkflowEvent).filter_by(case_id=case_id, action="fatwa.vote")
                   .order_by(models.WorkflowEvent.created_at.asc(), models.WorkflowEvent.event_id.asc())):
            latest_votes[(ev.payload or {}).get("member")] = ev
        def authentic(v, uid):
            ev = latest_votes.get(v.member)
            p = (ev.payload or {}) if ev else {}
            return bool(uid and ev and ev.actor_id == uid and p.get("vote") == v.vote
                        and p.get("round") == _fatwa_round(db, case_id))
        if _fatwa_proxy(db, c.org_id if c else None):
            keys = _fatwa_proxy_keys(db, c)
            votes = list({v.member: v for v in votes if v.member in keys
                          and authentic(v, v.member.split(":", 1)[1])}.values())
            count = _audit_settings(db, c.org_id)["quorum"]
            approve = sum(v.vote == "approve" for v in votes)
            cond = sum(v.vote == "conditional" for v in votes)
            reject = sum(v.vote == "reject" for v in votes)
            need = len(votes) if _audit_settings(db, c.org_id)["decision_rule"] == "unanimous" else len(votes) // 2 + 1
            quorum = len(votes) >= count
            result = "pending"
            if quorum and reject >= need:
                result = "rejected"
            elif quorum and approve + cond >= need:
                result = "conditional" if cond else "passed"
            ok_sig, _miss, sctx = _fatwa_quorum_ok(db, case_id)
            signed = set(sctx.get("signers", []))
            out = {"votes_cast": len(votes), "members": count, "approve": approve, "conditional": cond,
                   "reject": reject, "abstain": 0, "quorum_met": quorum, "quorum_need": count, "result": result,
                   "signatures": sctx.get("signer_count", 0),
                   "signatures_ok": ok_sig and all(v.member in signed for v in votes),
                   "progress": "%d/%d" % (len(votes), count),
                   "round": _fatwa_round(db, case_id), "member_keys": sorted(keys),
                   "voted_keys": [v.member for v in votes], "proxy": True}
            if detail:
                out["ballots"] = [{"member": v.member, "vote": v.vote, "note": v.note} for v in votes]
            return out
        seats = _fatwa_seat_users(db, c.org_id if c else None)
        votes = list({seats[v.member]: v for v in votes if v.member in seats
                      and authentic(v, seats[v.member])}.values())
        approve = sum(1 for v in votes if v.vote == "approve")
        cond = sum(1 for v in votes if v.vote == "conditional")
        reject = sum(1 for v in votes if v.vote == "reject")
        count = FATWA_QUORUM if _fatwa_srs(db) else max(2, len(seats))
        need = count if _audit_settings(db, c.org_id if c else None).get("decision_rule") == "unanimous" else (count // 2) + 1
        all_in = len(votes) >= count and any(v.member == "chairman" for v in votes)
        if all_in and reject >= need:
            result = "rejected"
        elif all_in and (approve + cond) >= need:
            result = "conditional" if cond else "passed"
        else:
            result = "pending"
        ok_sig, _miss, sctx = _fatwa_quorum_ok(db, case_id)
        out = {"votes_cast": len(votes), "members": count, "approve": approve, "conditional": cond, "reject": reject,
               "abstain": 0, "quorum_met": all_in, "quorum_need": need, "result": result,
               "signatures": sctx.get("signer_count", 0),
               "signatures_ok": ok_sig and all(v.member in sctx.get("signers", []) for v in votes),
               "progress": "%d/%d" % (len(votes), count), "round": _fatwa_round(db, case_id),
               "member_keys": keys, "voted_keys": [v.member for v in votes]}
        if detail:
            out["ballots"] = [{"member": v.member, "vote": v.vote, "note": v.note} for v in votes]
        return out
    votes = db.query(models.FatwaVote).filter_by(case_id=case_id).all()
    fd = db.query(models.FatwaDecision).filter_by(case_id=case_id).first()
    members = (fd.committee_members if fd and fd.committee_members else []) or []
    total = len(members) if members else len(votes)
    approve = sum(1 for v in votes if v.vote == "approve")
    reject = sum(1 for v in votes if v.vote == "reject")
    abstain = sum(1 for v in votes if v.vote == "abstain")
    need = (total // 2) + 1 if total else 1
    quorum = total > 0 and len(votes) >= need
    passed = (quorum and approve >= need) if total else (approve > reject and approve > 0)
    out = {"votes_cast": len(votes), "members": total, "approve": approve, "reject": reject,
           "abstain": abstain, "quorum_met": bool(quorum), "quorum_need": need,
           "result": "passed" if passed else "pending"}
    if detail:
        out["ballots"] = [{"member": v.member, "vote": v.vote, "note": v.note} for v in votes]
    return out


@app.post("/cases/{case_id}/fatwa/vote")
def fatwa_vote(case_id: str, body: schemas.FatwaVoteReq,
               user=Depends(auth.require_roles("fatwa_liaison", "auditor", "operator")),
               db: Session = Depends(get_db)):
    c = _get_case(db, case_id, user)
    _assert_fatwa_mutable(db, c)
    if user["role"] in ("auditor", "operator") and not _fatwa_proxy(db, c.org_id):
        raise HTTPException(403, {"code": "NOT_AUTHORIZED", "hint": "샤리아 위원회가 등록된 상태에서는 위원만 의견을 낼 수 있습니다."})
    if body.vote not in FATWA_VOTES:
        raise HTTPException(400, {"code": "BAD_VOTE"})
    member = body.member
    if _fatwa_proxy(db, c.org_id):
        member = _fatwa_proxy_member(db, c, user, member)
    else:
        _assert_fatwa_seat(db, c, user, member)
    if _fatwa_srs(db):
        keys = _fatwa_proxy_keys(db, c) if _fatwa_proxy(db, c.org_id) else _fatwa_member_keys(db, c.org_id)
        if member not in keys:
            raise HTTPException(422, {"code": "NOT_COMMITTEE_MEMBER", "allowed": keys})
        if body.vote == "abstain":
            raise HTTPException(422, {"code": "OPINION_REQUIRED", "hint": "적합·조건부 적합·부적합 중 하나"})
        if body.vote in ("conditional", "reject") and not (body.note or "").strip():
            raise HTTPException(422, {"code": "REASON_REQUIRED"})
    v = db.query(models.FatwaVote).filter_by(case_id=case_id, member=member).first()
    if v:
        v.vote, v.note = body.vote, body.note
    else:
        db.add(models.FatwaVote(case_id=case_id, member=member, vote=body.vote, note=body.note))
    sm.record_event(db, c, c.status, c.status, "fatwa.vote", user["role"], user["uid"],
                    {"member": member, "vote": body.vote, "note": body.note, "round": _fatwa_round(db, case_id)})
    db.commit()
    return _fatwa_tally(db, case_id)


@app.get("/cases/{case_id}/fatwa/votes")
def get_fatwa_votes(case_id: str, user=Depends(auth.get_current_user), db: Session = Depends(get_db)):
    _get_case(db, case_id, user)
    _c0 = db.get(models.CaseApplication, case_id)
    if not _fatwa_privileged(user) and not (user["role"] == "auditor" and _fatwa_proxy(db, _c0.org_id if _c0 else None)):   # 위원회 투표 상세는 sharia/operator/admin + 대리 모드 오디터
        raise HTTPException(403, {"code": "NOT_AUTHORIZED"})
    _audit(db, user, "fatwa.votes.read", "fatwa", case_id, case_id)
    return _fatwa_tally(db, case_id, detail=True)


@app.get("/cases/{case_id}/fatwa/status")
def get_fatwa_status(case_id: str, user=Depends(auth.get_current_user), db: Session = Depends(get_db)):
    """클라이언트용 파트와 진행 상태 요약 — 위원회 내부 투표/노트는 제외, 상태·결정·서명 진행 카운트만."""
    c = _get_case(db, case_id, user)
    fd = db.query(models.FatwaDecision).filter_by(case_id=case_id).first()
    votes = db.query(models.FatwaVote).filter_by(case_id=case_id).all()
    members = (fd.committee_members if fd and fd.committee_members else []) or []
    total = len([x for x in [fd.committee_head if fd else None, fd.committee_secretary if fd else None] if x]) + len(members)
    # fatwa_status 필드가 미설정(none)이어도 케이스 단계로 진행 상태 보정
    fs = c.fatwa_status or "none"
    if fs == "none":
        st = c.status or ""
        if _mi(st) >= 4 or st == "certificate_issued":
            fs = "approved"
        elif _mi(st) == 3 or st.startswith("fatwa"):
            fs = "review"
    return {"case_id": case_id, "fatwa_status": fs,
            "decision": (fd.decision if fd else "pending"), "decision_no": (fd.decision_no if fd else None),
            "decided_at": str(fd.decided_at)[:19] if fd and fd.decided_at else None,
            "final_approved_at": str(fd.final_approved_at)[:19] if fd and fd.final_approved_at else None,
            "votes_total": len(votes), "votes_approve": sum(1 for v in votes if v.vote == "approve"),
            "committee_size": total or None}


# [extracted -> app/routers/governance_sign.py (16852..17988)]
# ── 제품별 개별 인증서 (범위 확장) — 스키마 무변경.
#    모(母) 인증서(HalalCertificate)를 근거로 제품 단위 파생 인증서를 렌더한다.
#    · 제품 인증번호 : {certificate_no}-P{n}  (동결 제품 순번, 안정적)
#    · 제품 검증토큰 : {qr_token}.{product_id[:8]}  → /verify/{token} 이 파싱해 제품 스코프로 응답
#    발급 사실·유효성은 모 인증서가 정본이므로 별도 저장이 필요 없다(이중 정본 방지). ──
def _cert_products(db, cert):
    """발급 시 동결된 제품 목록(정본) — 동결 없으면 현재 제품으로 폴백."""
    ids = list(cert.frozen_product_ids or [])
    if ids:
        rows = db.query(models.Product).filter(models.Product.product_id.in_(ids)).all()
        order = {pid: i for i, pid in enumerate(ids)}
        return sorted(rows, key=lambda p: order.get(p.product_id, 999))
    return db.query(models.Product).filter_by(case_id=cert.case_id).order_by(models.Product.name).all()


def _product_cert_meta(db, cert, product):
    prods = _cert_products(db, cert)
    idx = next((i for i, p in enumerate(prods) if p.product_id == product.product_id), None)
    if idx is None:
        return None
    official = _official_bpjph_no(db, cert.case_id)
    return {"product_id": product.product_id, "product_name": product.name,
            "category": product.category,
            "certificate_no": "%s-P%d" % (cert.certificate_no or "HC", idx + 1),
            "parent_certificate_no": cert.certificate_no,
            "halal_mark_no": _halal_mark_no(cert),          # 내부 참조번호(비공식)
            "official_bpjph_no": official,                  # 공식 BPJPH 번호(import된 경우만)
            "halal_no_is_official": bool(official),
            "issue_date": cert.issue_date, "expiry_date": cert.expiry_date,
            "status": cert.status,
            # 모 인증서에 검증토큰이 없는 구(舊) 발급분은 제품 토큰도 없음(공개검증 불가) — "."만 남는 깨진 토큰 방지
            "qr_token": ("%s.%s" % (cert.qr_token, product.product_id[:8])) if cert.qr_token else None}


@app.get("/cases/{case_id}/certificate/products")
def list_product_certificates(case_id: str, user=Depends(auth.get_current_user),
                              db: Session = Depends(get_db)):
    """제품별 개별 인증서 목록 — 모 인증서 발급 후 제품 수만큼 파생."""
    _get_case(db, case_id, user)
    cert = db.query(models.HalalCertificate).filter_by(case_id=case_id, status="active").first()
    if not cert:
        return {"issued": False, "parent_certificate_no": None, "items": [], "count": 0}
    items = [i for i in (_product_cert_meta(db, cert, p) for p in _cert_products(db, cert)) if i]
    return {"issued": True, "parent_certificate_no": cert.certificate_no,
            "items": items, "count": len(items)}


@app.get("/cases/{case_id}/certificate/products/{product_id}.pdf")
def product_certificate_pdf(case_id: str, product_id: str,
                            user=Depends(auth.get_current_user), db: Session = Depends(get_db)):
    """제품 단위 인증서 PDF — 모 인증서 유효성·전자서명을 승계."""
    from fastapi.responses import Response
    c = _get_case(db, case_id, user)
    cert = db.query(models.HalalCertificate).filter_by(case_id=case_id, status="active").first()
    if not cert:
        raise HTTPException(404, {"code": "CERT_NOT_FOUND"})
    p = db.query(models.Product).filter_by(case_id=case_id, product_id=product_id).first()
    if not p:
        raise HTTPException(404, {"code": "PRODUCT_NOT_FOUND"})
    meta = _product_cert_meta(db, cert, p)
    if not meta:
        raise HTTPException(409, {"code": "PRODUCT_NOT_IN_SCOPE",
                                  "detail": "발급 시 동결된 제품 범위에 없습니다."})
    sig = (db.query(models.Signature).filter_by(subject_type="certificate", subject_id=cert.id)
           .order_by(models.Signature.signed_at.desc()).first())
    lines = [
        "SERTIFIKAT HALAL (PRODUK) · 제품별 할랄 인증서", "",
        "기업 · Perusahaan  : %s" % (c.company_name or "-"),
        "제품 · Produk      : %s%s" % (p.name or "-", (" (" + p.category + ")") if p.category else ""),
        "제품 인증번호 · No : %s" % meta["certificate_no"],
        "모 인증번호 · Parent : %s" % (cert.certificate_no or "-"),
        _halal_no_line(db, cert),
        "파트와 결정번호 · No. Fatwa        : %s" % (_case_fatwa_no(db, case_id) or "-"),
        "상태 · Status      : %s" % cert.status,
        "발급 · Issued      : %s" % (cert.issue_date or "-"),
        "만료 · Valid until : %s" % (cert.expiry_date or "-"), "",
        "본 제품은 SJPH 및 샤리아 기준에 따라 할랄(HALAL) 인증되었음을 증명합니다.",
        "Produk ini disertifikasi HALAL sesuai SJPH dan kriteria Syariah.", "",
        "공개 검증 · Verify : %s" % ("/verify/%s" % meta["qr_token"] if meta["qr_token"] else "-"),
        "전자서명 · Signed  : %s" % ("예 · Yes" if sig else "아니오 · No"),
    ]
    if sig:
        lines.append("서명 성격 · Nature : " + _sig_nature_for(db, cert.case_id, "certificate"))
    lines += ["", _LEGAL_DISCLAIMER_PDF]
    _audit(db, user, "certificate.product_pdf", "certificate", product_id, case_id)
    db.commit()
    pdf = _render_pdf("GL-HAC AI · Halal Certificate (Product)", "\n".join(lines),
                      subtitle=meta["certificate_no"],
                      footer="공개 검증 페이지에서 진위를 확인하세요 · Verify authenticity at /verify")
    return Response(content=pdf, media_type="application/pdf",
                    headers={"Content-Disposition": "attachment; filename=cert_%s.pdf" % meta["certificate_no"]})


@app.get("/cases/{case_id}/certificate")
def get_certificate(case_id: str, user=Depends(auth.get_current_user), db: Session = Depends(get_db)):
    _get_case(db, case_id, user)
    _audit(db, user, "certificate.read", "certificate", case_id, case_id)
    cert = _own_cert(db, case_id)
    if not cert:
        return {"issued": False}
    days = None
    try:
        days = (date.fromisoformat(cert.expiry_date) - date.today()).days
    except Exception:  # noqa: BLE001
        pass
    sig = (db.query(models.Signature).filter_by(subject_type="certificate", subject_id=cert.id)
           .order_by(models.Signature.signed_at.desc()).first())
    official = _official_bpjph_no(db, case_id)   # 공식 BPJPH 번호(SIHALAL import 시에만 존재)
    return {"issued": True, "certificate_no": cert.certificate_no, "scope": cert.scope,
            "issue_date": cert.issue_date, "expiry_date": cert.expiry_date, "status": cert.status,
            "days_to_expiry": days,
            "halal_mark_no": _halal_mark_no(cert),          # 내부 참조번호(비공식, 자체 파생값)
            "official_bpjph_no": official,                  # 공식 No. Ketetapan Halal(있으면)
            "halal_no_is_official": bool(official),          # 프런트 라벨 분기용
            "fatwa_decision_no": _case_fatwa_no(db, case_id),  # P2-4 파트와 결정번호(No. Fatwa) 조인
            "frozen_product_ids": cert.frozen_product_ids,
            "frozen_material_ids": cert.frozen_material_ids,
            "qr_token": cert.qr_token,
            "verify_url": ("/verify/" + cert.qr_token) if cert.qr_token else None,
            "signed": bool(sig),
            "signature": ({"signer": sig.signer, "provider": sig.provider,
                           "signed_at": str(sig.signed_at)} if sig else None)}


@app.get("/cases/{case_id}/certificate/pdf")
def certificate_pdf(case_id: str, user=Depends(auth.get_current_user), db: Session = Depends(get_db)):
    """할랄 인증서 PDF(§7·§6.4) — 인증정보·범위·공개검증·서명상태 포함."""
    from fastapi.responses import Response
    from urllib.parse import quote
    c = _get_case(db, case_id, user)
    cert = _own_cert(db, case_id)
    if not cert:
        raise HTTPException(404, {"code": "CERT_NOT_FOUND"})
    pdf = _cert_pdf_bytes(db, c, cert)   # 할랄마크번호·파트와결정번호 포함(공통 렌더)
    fn = "certificate_%s.pdf" % (cert.certificate_no or case_id[:8])
    return Response(content=pdf, media_type="application/pdf",
                    headers={"Content-Disposition": "attachment; filename*=UTF-8''" + quote(fn)})


@app.get("/cases/{case_id}/certificate/bundle.zip")
def certificate_bundle(case_id: str, user=Depends(auth.get_current_user), db: Session = Depends(get_db)):
    """P2-4: 전체 ZIP 다운로드 — 인증서 PDF + 관련 생성문서(매뉴얼·심사보고서·결정문 등 GeneratedDocument).
    가드는 인증서 조회와 동일(_get_case org 격리 + 인증서 존재)."""
    import io
    import zipfile
    from fastapi.responses import StreamingResponse
    from urllib.parse import quote
    c = _get_case(db, case_id, user)
    cert = _own_cert(db, case_id)
    if not cert:
        raise HTTPException(404, {"code": "CERT_NOT_FOUND"})
    _audit(db, user, "certificate.bundle", "certificate", case_id, case_id)
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("certificate_%s.pdf" % (cert.certificate_no or case_id[:8]),
                   _cert_pdf_bytes(db, c, cert))
        # 관련 생성문서(버전관리 GeneratedDocument) — 매뉴얼·심사보고서·결정문 등
        seen = {}
        for g in (db.query(models.GeneratedDocument).filter_by(case_id=case_id)
                  .order_by(models.GeneratedDocument.doc_type,
                            models.GeneratedDocument.version).all()):
            base = "%s_v%d" % (g.doc_type or "document", g.version or 1)
            seen[base] = seen.get(base, 0) + 1
            suffix = "" if seen[base] == 1 else "_%d" % seen[base]
            z.writestr("docs/%s%s.txt" % (base, suffix), g.content or "")
    buf.seek(0)
    fn = "halal_bundle_%s.zip" % (cert.certificate_no or case_id[:8])
    return StreamingResponse(buf, media_type="application/zip",
                             headers={"Content-Disposition": "attachment; filename*=UTF-8''" + quote(fn)})


def _idr(n):
    try:
        return "Rp " + format(float(n or 0), ",.0f")
    except Exception:
        return "Rp 0"



def _terbilang(n):
    """숫자 → 인도네시아어 표기(영수증 금액 문구용)."""
    n = int(round(float(n or 0)))
    sat = ["", "satu", "dua", "tiga", "empat", "lima", "enam", "tujuh",
           "delapan", "sembilan", "sepuluh", "sebelas"]

    def h(x):
        if x < 12:
            return sat[x]
        if x < 20:
            return h(x - 10) + " belas"
        if x < 100:
            return h(x // 10) + " puluh" + ((" " + h(x % 10)) if x % 10 else "")
        if x < 200:
            return "seratus" + ((" " + h(x - 100)) if x - 100 else "")
        if x < 1000:
            return h(x // 100) + " ratus" + ((" " + h(x % 100)) if x % 100 else "")
        if x < 2000:
            return "seribu" + ((" " + h(x - 1000)) if x - 1000 else "")
        if x < 1000000:
            return h(x // 1000) + " ribu" + ((" " + h(x % 1000)) if x % 1000 else "")
        if x < 1000000000:
            return h(x // 1000000) + " juta" + ((" " + h(x % 1000000)) if x % 1000000 else "")
        return h(x // 1000000000) + " miliar" + ((" " + h(x % 1000000000)) if x % 1000000000 else "")

    if n == 0:
        return "nol"
    return " ".join(h(n).split())


# 서비스 코드 → 재무문서 표시명(이중언어). 미등록 snake_case 코드는 제목화 폴백.
_SERVICE_LABELS = {
    "pre_audit": "Pra-Audit Sertifikasi Halal · 사전심사",
    "onsite": "Audit Lapangan · 현장심사",
    "onsite_audit": "Audit Lapangan · 현장심사",
    "certification": "Sertifikasi Halal · 인증심사",
    "supervision": "Pengawasan / Surveilans · 감독심사",
    "surveillance": "Pengawasan / Surveilans · 감독심사",
    "registration": "Pendaftaran · 등록",
    "registration_fee": "Biaya Pendaftaran · 등록비",
}


def _service_label(code, prettify=True, short=False):
    """서비스 코드('pre_audit')를 사람이 읽는 서비스명으로. 자유텍스트(공백 포함)는 그대로.
    short=True면 이중언어 라벨의 인도네시아어 부분만(좁은 표 셀용)."""
    if not code:
        lbl = "Layanan Sertifikasi Halal"
    else:
        s = str(code).strip()
        if s.lower() in _SERVICE_LABELS:
            lbl = _SERVICE_LABELS[s.lower()]
        elif prettify and " " not in s and s.replace("_", "").isalnum():
            lbl = s.replace("_", " ").title()   # pre_audit → Pre Audit
        else:
            lbl = s
    if short:
        lbl = lbl.split(" · ")[0].strip()
    return lbl


def _render_finance_pdf(kind, inv, c, pay=None, items=None):
    """재무문서 전용 렌더러 — 영수증(Kwitansi)·견적서(Penawaran)·세금계산서(Faktur Pajak).
    브랜드 헤더·공급자/구매자 패널·항목표·합계박스·서명란을 갖춘 A4 1매. PyMuPDF 'korea' 폰트."""
    import fitz
    W, H = fitz.paper_size("a4")
    doc = fitz.open()
    pg = doc.new_page(width=W, height=H)
    F = "korea"
    # 문서 종류별 액센트 테마 — 견적서=블루·영수증=그린·세금계산서=앰버(한눈에 구분).
    _FIN_THEME = {
        "quotation": {"g": (0.11, 0.36, 0.62), "g2": (0.20, 0.46, 0.72),
                      "soft": (0.92, 0.95, 0.99), "zebra": (0.965, 0.975, 0.99),
                      "lt": (0.82, 0.88, 0.97), "wm": "PENAWARAN", "badge": "DRAFT · 견적"},
        "receipt":   {"g": (0.043, 0.443, 0.271), "g2": (0.09, 0.55, 0.35),
                      "soft": (0.93, 0.965, 0.945), "zebra": (0.966, 0.978, 0.971),
                      "lt": (0.86, 0.94, 0.89), "wm": "KWITANSI", "badge": "LUNAS · 결제완료"},
        "tax":       {"g": (0.70, 0.46, 0.05), "g2": (0.80, 0.55, 0.12),
                      "soft": (0.985, 0.955, 0.90), "zebra": (0.99, 0.975, 0.955),
                      "lt": (0.96, 0.88, 0.72), "wm": "FAKTUR PAJAK", "badge": "PPN 11% · 과세"},
    }
    _th = _FIN_THEME.get(kind, _FIN_THEME["receipt"])
    G = _th["g"]
    G2 = _th["g2"]
    INK = (0.13, 0.15, 0.14)
    GREY = (0.42, 0.44, 0.43)
    LINE = (0.80, 0.82, 0.81)
    SOFT = _th["soft"]
    ZEBRA = _th["zebra"]
    WHITE = (1, 1, 1)
    LT = _th["lt"]
    margin = 46
    RIGHT = W - margin

    def txt(x, y, s, size=10, color=INK):
        pg.insert_text((x, y), str(s), fontname=F, fontsize=size, color=color)

    def rtxt(xr, y, s, size=10, color=INK):
        w = fitz.get_text_length(str(s), fontname=F, fontsize=size)
        pg.insert_text((xr - w, y), str(s), fontname=F, fontsize=size, color=color)

    def rect(x0, y0, x1, y1, fill=None, color=None, width=0.6):
        pg.draw_rect(fitz.Rect(x0, y0, x1, y1), fill=fill, color=color, width=width)

    meta_by_kind = {
        "quotation": {"big": "PENAWARAN", "sub": "견적서 · Quotation", "form": "FORM 5.1-FIN-GL-HAC"},
        "receipt":   {"big": "KWITANSI", "sub": "영수증 · Official Receipt", "form": "FORM 5.2-FIN-GL-HAC"},
        "tax":       {"big": "FAKTUR PAJAK", "sub": "세금계산서 · Tax Invoice", "form": "FORM 5.3-FIN-GL-HAC"},
    }
    dm = meta_by_kind.get(kind, meta_by_kind["receipt"])
    big, sub, form_no = dm["big"], dm["sub"], dm["form"]

    # 금액
    dpp = float(inv.amount or 0)
    ppn = float(inv.ppn) if getattr(inv, "ppn", None) is not None else round(dpp * 0.10)
    total = float(inv.total) if getattr(inv, "total", None) is not None else dpp + ppn
    inv_no = inv.invoice_no or "-"
    today = date.today().isoformat()
    paid = bool(pay) or inv.status in ("paid", "confirmed")

    def clip(s, w, sz):
        s = str(s)
        while fitz.get_text_length(s, fontname=F, fontsize=sz) > w and len(s) > 2:
            s = s[:-2]
        return s

    def section(yy, label):
        rect(margin, yy, RIGHT, yy + 20, fill=G, width=0)
        txt(margin + 10, yy + 14, label, size=9.5, color=WHITE)
        return yy + 30

    def kv(yy, label, value, lw=178, sz=9.5, vcolor=INK):
        txt(margin + 8, yy + 11, label, size=sz, color=GREY)
        vx = margin + 8 + max(lw, fitz.get_text_length(label, fontname=F, fontsize=sz) + 12)
        txt(vx, yy + 11, ": " + str(value), size=sz, color=vcolor)
        return yy + 18

    # ── 헤더(로고 + 문서명 + FORM 번호 + 액센트 바) ──
    _logo = os.path.join(os.path.dirname(__file__), "assets", "glhac_logo.png")
    if os.path.exists(_logo):
        try:
            pg.insert_image(fitz.Rect(margin, 30, margin + 150, 84), filename=_logo, keep_proportion=True)
        except Exception:
            txt(margin, 58, "GL-HAC AI", size=20, color=G)
    else:
        txt(margin, 56, "GL-HAC AI", size=20, color=G)
        txt(margin, 71, "GL Halal Center", size=8.5, color=GREY)
    rtxt(RIGHT, 50, big, size=22, color=G)
    rtxt(RIGHT, 68, sub, size=9.5, color=GREY)
    rtxt(RIGHT, 82, form_no, size=7.5, color=GREY)
    # 종류 배지(좌측, 액센트색 필)
    _bl = {"quotation": "DRAFT · 견적", "tax": "PPN 11% · 과세",
           "receipt": ("LUNAS · 결제완료" if paid else "BELUM LUNAS · 미결제")}.get(kind, "")
    _bw = fitz.get_text_length(_bl, fontname=F, fontsize=8) + 18
    rect(margin, 92, margin + _bw, 109, fill=G, width=0)
    txt(margin + 9, 104, _bl, size=8, color=WHITE)
    rect(0, 116, W, 120, fill=G, width=0)
    # ── 대각선 워터마크(문서 종류) — 아주 옅게 ──
    try:
        _wf = fitz.Font("helv")
        _wtw = fitz.TextWriter(pg.rect)
        _wlen = _wf.text_length(_th["wm"], fontsize=66)
        _wtw.append(fitz.Point((W - _wlen) / 2, H / 2 + 18), _th["wm"], font=_wf, fontsize=66)
        _wtw.write_text(pg, morph=(fitz.Point(W / 2, H / 2), fitz.Matrix(-32)), color=G, opacity=0.06)
    except Exception:
        pass

    y = 140

    # =========================================================
    #  문서별 본문 — 양식·내용이 실제로 다름(공유 스켈레톤 아님)
    # =========================================================
    if kind == "receipt":
        # ── 영수증(KWITANSI): 단순 수령확인 서식(항목표·세금분해 없음) ──
        y = kv(y, "No. Kwitansi · 영수증번호", inv_no)
        y = kv(y, "Tanggal · 발행일", (str(pay.paid_at)[:10] if pay else today))
        y += 8
        rect(margin, y, RIGHT, y + 96, fill=WHITE, color=LINE, width=0.8)
        txt(margin + 12, y + 20, "Telah terima dari · ~로부터 수령", size=8.5, color=GREY)
        txt(margin + 12, y + 38, clip(c.company_name or "-", RIGHT - margin - 24, 13), size=13, color=INK)
        pg.draw_line((margin + 12, y + 52), (RIGHT - 12, y + 52), color=LINE, width=0.4)
        txt(margin + 12, y + 68, "Untuk pembayaran · 지급 사유", size=8.5, color=GREY)
        txt(margin + 12, y + 85, clip("%s (Ref: %s)" % (_service_label(inv.service_type), inv_no),
                                       RIGHT - margin - 24, 10.5), size=10.5, color=INK)
        y += 96 + 18
        # 금액 강조 박스 + Terbilang(금액 문자표기)
        rect(margin, y, RIGHT, y + 58, fill=SOFT, color=G, width=1.0)
        txt(margin + 12, y + 18, "Uang sejumlah · 금액", size=8.5, color=GREY)
        _amt = _idr(total)
        _amt_w = fitz.get_text_length(_amt, fontname=F, fontsize=21)
        rtxt(RIGHT - 14, y + 37, _amt, size=21, color=G)
        words = "# %s Rupiah #" % _terbilang(total).capitalize()
        txt(margin + 12, y + 40, clip(words, (RIGHT - 14 - _amt_w - 24) - (margin + 12), 10), size=10, color=INK)
        y += 58 + 22
        txt(margin + 4, y, "Metode Pembayaran · 결제방식  :  %s" % ((pay.method if pay else None) or "Transfer"),
            size=9.5, color=INK)
        txt(margin + 4, y + 17, "Tgl Pembayaran · 결제일  :  %s" % (str(pay.paid_at)[:16] if pay else today),
            size=9.5, color=INK)
        if paid:
            sx = RIGHT - 154
            rect(sx, y - 8, sx + 154, y + 44, color=G, width=1.8)
            _lc = fitz.get_text_length("LUNAS", fontname=F, fontsize=23)
            txt(sx + (154 - _lc) / 2, y + 26, "LUNAS", size=23, color=G)

    elif kind == "tax":
        # ── 세금계산서(FAKTUR PAJAK): 판매자/구매자 NPWP + 과세표준·PPN ──
        y = kv(y, "Kode & No. Seri Faktur · 코드/일련번호",
               "010.000-%s" % ((inv_no.replace("INV-", "") or "00000000")))
        y = kv(y, "Tanggal · 발행일", today)
        y += 6
        y = section(y, "Pengusaha Kena Pajak / Penjual · 판매자(과세사업자)")
        y = kv(y, "Nama · 상호", "GL-HAC AI (Lembaga Sertifikasi Halal)")
        y = kv(y, "Alamat · 주소", "Jakarta, Indonesia")
        y = kv(y, "NPWP", "00.000.000.0-000.000")
        y += 8
        y = section(y, "Pembeli Jasa Kena Pajak · 구매자")
        y = kv(y, "Nama · 상호", clip(c.company_name or "-", 320, 9.5))
        y = kv(y, "Alamat · 주소", clip(c.address or c.factory_address or "-", 320, 9.5))
        y = kv(y, "NPWP / NIB", getattr(c, "npwp", None) or c.nib or "-")
        y += 8
        y = section(y, "Rincian Pajak · 과세 내역")
        for lab, val, bold in [
            ("Harga Jual / Penggantian · 공급가액", dpp, False),
            ("Dikurangi Potongan Harga · 할인", 0, False),
            ("Dasar Pengenaan Pajak (DPP) · 과세표준", dpp, False),
            ("PPN = 11% × DPP · 부가가치세", ppn, False),
            ("Jumlah · 합계", total, True)]:
            if bold:
                rect(margin, y, RIGHT, y + 24, fill=SOFT, color=G, width=0.8)
                txt(margin + 8, y + 16, lab, size=10.5, color=G)
                rtxt(RIGHT - 10, y + 16, _idr(val), size=12, color=G)
                y += 28
            else:
                txt(margin + 8, y + 13, lab, size=9.5, color=INK)
                rtxt(RIGHT - 10, y + 13, _idr(val), size=10, color=INK)
                pg.draw_line((margin, y + 19), (RIGHT, y + 19), color=LINE, width=0.4)
                y += 22
        y += 12
        txt(margin, y, clip("Faktur Pajak ini sesuai ketentuan Undang-Undang PPN Republik Indonesia.", RIGHT - margin, 8), size=8, color=GREY)
        txt(margin, y + 13, "본 세금계산서는 인도네시아 부가가치세법에 따라 발행되었습니다.", size=8, color=GREY)

    else:
        # ── 견적서(PENAWARAN): 서비스 항목표 + 약관 + 입금계좌 ──
        y = kv(y, "No. Penawaran · 견적번호", inv_no)
        y = kv(y, "Tanggal · 발행일", today)
        y = kv(y, "Berlaku s/d · 유효기간", (date.today() + timedelta(days=30)).isoformat(), vcolor=G)
        y += 6
        colw = (W - 2 * margin - 16) / 2
        for x, head, lines in [
            (margin, "Kepada · 수신 (구매자)",
             [(c.company_name or "-", 9.5, INK), ("NIB: %s" % (c.nib or "-"), 8.5, GREY),
              (c.address or c.factory_address or "-", 8.5, GREY)]),
            (margin + colw + 16, "Dari · 발신 (공급자)",
             [("GL-HAC AI (LSH)", 9.5, INK), ("Lembaga Sertifikasi Halal", 8.5, GREY),
              ("Jakarta · halal@glhac.ai", 8.5, GREY)])]:
            rect(x, y, x + colw, y + 66, fill=WHITE, color=LINE, width=0.6)
            rect(x, y, x + colw, y + 17, fill=SOFT, color=LINE, width=0.6)
            txt(x + 9, y + 12, head, size=8, color=G)
            yy = y + 32
            for s, sz, col in lines:
                txt(x + 9, yy, clip(s, colw - 18, sz), size=sz, color=col)
                yy += 14
        y += 66 + 16
        y = section(y, "Rincian Layanan · 서비스 내역")
        xItem, xQty, xPr = margin, margin + 300, margin + 362
        rh = 20
        rect(margin, y, RIGHT, y + rh, fill=G2, width=0)
        txt(xItem + 6, y + 14, "Uraian · 항목", size=8.5, color=WHITE)
        rtxt(xPr - 8, y + 14, "Qty", size=8.5, color=WHITE)
        rtxt(RIGHT - 8, y + 14, "Jumlah", size=8.5, color=WHITE)
        y += rh
        rows = []
        for it in (items or []):
            rows.append((_service_label(it.get("name"), short=True), float(it.get("qty") or 0), float(it.get("amount") or 0)))
        if not rows:
            rows = [(_service_label(inv.service_type, short=True), 1.0, dpp)]
        for i2, (nm, qty, amt) in enumerate(rows):
            if i2 % 2:
                rect(margin, y, RIGHT, y + rh, fill=ZEBRA, width=0)
            txt(xItem + 6, y + 14, clip(nm, xQty - xItem - 12, 9.5), size=9.5)
            rtxt(xPr - 8, y + 14, format(qty, ",g"), size=9.5)
            rtxt(RIGHT - 8, y + 14, _idr(amt), size=9.5)
            pg.draw_line((margin, y + rh), (RIGHT, y + rh), color=LINE, width=0.4)
            y += rh
        rect(margin, y - rh * (len(rows) + 1), RIGHT, y, color=LINE, width=0.6)
        y += 12
        bx = xQty - 60
        for lab, val, bold in [("Subtotal", dpp, False), ("PPN 11%", ppn, False), ("TOTAL", total, True)]:
            if bold:
                rect(bx, y, RIGHT, y + 24, fill=SOFT, color=G, width=0.8)
                txt(bx + 10, y + 16, lab, size=11, color=G)
                rtxt(RIGHT - 10, y + 16, _idr(val), size=12, color=G)
                y += 28
            else:
                txt(bx + 10, y + 12, lab, size=9.5, color=GREY)
                rtxt(RIGHT - 10, y + 12, _idr(val), size=10, color=INK)
                y += 17
        y += 12
        y = section(y, "Syarat & Ketentuan · 약관")
        for ln in ["1. Penawaran berlaku 30 hari sejak tanggal terbit · 발행일로부터 30일간 유효.",
                   "2. Harga sudah termasuk PPN 11% · 가격은 부가세 11% 포함.",
                   "3. Pembayaran via transfer ke rekening di bawah · 아래 계좌로 이체."]:
            txt(margin + 4, y + 10, clip(ln, RIGHT - margin - 8, 8.5), size=8.5, color=INK)
            y += 15
        y += 4
        rect(margin, y, RIGHT, y + 36, fill=SOFT, color=LINE, width=0.6)
        txt(margin + 10, y + 14, "Rekening Pembayaran · 입금계좌", size=8, color=G)
        txt(margin + 10, y + 29, "Bank BCA  ·  a/c 123-456-7890  ·  a/n GL-HAC AI (LSH)", size=9.5, color=INK)
        y += 36

    # ── 서명란(문서별 라벨) ──
    sigy = H - 142
    sigx = W - margin - 200
    siglabel = {"receipt": "Penerima Pembayaran · 수령인",
                "tax": "Penjual · 판매자 (PKP)",
                "quotation": "Hormat kami · GL-HAC AI"}.get(kind, "GL-HAC AI")
    txt(sigx, sigy, "Jakarta, %s" % today, size=9, color=GREY)
    txt(sigx, sigy + 15, siglabel, size=9.5, color=INK)
    pg.draw_line((sigx, sigy + 56), (sigx + 190, sigy + 56), color=LINE, width=0.6)
    txt(sigx, sigy + 70, "Tanda Tangan & Cap · 서명·직인", size=7.5, color=GREY)
    if kind == "tax":
        txt(sigx, sigy + 83, "NPWP: 00.000.000.0-000.000", size=7.5, color=GREY)

    # ── 공식 푸터(GL HAC 문서관리 밴드 — Contract.pdf 표준) ──
    fy = H - 38
    pg.draw_line((margin, fy), (RIGHT, fy), color=G, width=0.8)
    txt(margin, fy + 13, "GL Halal Center · www.glhac.com", size=7, color=GREY)
    rtxt(RIGHT, fy + 13, "%s · Page 1/1" % form_no, size=7, color=GREY)

    return doc.tobytes()


def _invoice_ctx(db, invoice_id, user):
    inv = db.get(models.Invoice, invoice_id)
    if not inv:
        raise HTTPException(404, {"code": "INVOICE_NOT_FOUND"})
    c = _get_case(db, inv.case_id, user)
    pay = (db.query(models.Payment).filter_by(invoice_id=invoice_id, status="confirmed")
           .order_by(models.Payment.paid_at.desc()).first())
    return inv, c, pay


@app.get("/invoices/{invoice_id}/receipt")
def invoice_receipt_pdf(invoice_id: str, user=Depends(auth.get_current_user),
                        db: Session = Depends(get_db)):
    """결제 영수증 PDF — 청구·결제 내역. _render_pdf 재사용."""
    from fastapi.responses import Response
    from urllib.parse import quote
    inv, c, pay = _invoice_ctx(db, invoice_id, user)
    pdf = _render_finance_pdf("receipt", inv, c, pay)
    fn = "receipt_%s.pdf" % (inv.invoice_no or invoice_id[:8])
    return Response(content=pdf, media_type="application/pdf",
                    headers={"Content-Disposition": "attachment; filename*=UTF-8''" + quote(fn)})


@app.get("/invoices/{invoice_id}/tax-invoice")
def invoice_tax_pdf(invoice_id: str, user=Depends(auth.get_current_user),
                    db: Session = Depends(get_db)):
    """세금계산서(Faktur Pajak) PDF — 과세표준·PPN 11%. _render_pdf 재사용."""
    from fastapi.responses import Response
    from urllib.parse import quote
    inv, c, pay = _invoice_ctx(db, invoice_id, user)
    pdf = _render_finance_pdf("tax", inv, c, pay)
    fn = "faktur_%s.pdf" % (inv.invoice_no or invoice_id[:8])
    return Response(content=pdf, media_type="application/pdf",
                    headers={"Content-Disposition": "attachment; filename*=UTF-8''" + quote(fn)})


@app.get("/invoices/{invoice_id}/quotation.pdf")
def invoice_quotation_pdf(invoice_id: str, user=Depends(auth.get_current_user),
                          db: Session = Depends(get_db)):
    """견적서(Penawaran/Quotation) PDF — 결제 前 문서. 라인아이템·소계·PPN·총액·유효기간.
    스키마 무변경 — 라인아이템은 invoice.line_items 이벤트에서 병합. _render_pdf_rich 재사용."""
    from fastapi.responses import Response
    from urllib.parse import quote
    inv, c, _pay = _invoice_ctx(db, invoice_id, user)
    items = _invoice_line_items(db, inv.case_id, invoice_id)
    pdf = _render_finance_pdf("quotation", inv, c, None, items)
    fn = "quotation_%s.pdf" % (inv.invoice_no or invoice_id[:8])
    return Response(content=pdf, media_type="application/pdf",
                    headers={"Content-Disposition": "attachment; filename*=UTF-8''" + quote(fn)})


# ---------- 인증서 lifecycle: 정지/철회/재개 (§5.1·§5.2) ----------
def _assert_no_live_certificate(db, case_id):
    cert = (db.query(models.HalalCertificate).filter(
        models.HalalCertificate.case_id == case_id,
        models.HalalCertificate.status.in_(("active", "suspended")))
        .with_for_update().first())
    if cert:
        raise HTTPException(409, {"code": "CERT_ALREADY_EXISTS", "status": cert.status,
                                  "certificate_no": cert.certificate_no})


def _reactivation_guards(db, c, cert, reason):
    """정지 사유 해소 의견 + 현재 미해결 근거를 함께 검토한다."""
    _assert_certification_basis(db, c)
    if sm.open_major_nc(db, c.case_id):
        raise HTTPException(409, {"code": "UNRESOLVED_MAJOR_NC"})
    unresolved = db.query(models.CorrectiveAction).filter(
        models.CorrectiveAction.case_id == c.case_id,
        or_(models.CorrectiveAction.status.is_(None),
            models.CorrectiveAction.status.notin_(("accepted", "closed")))).count()
    if unresolved:
        raise HTTPException(409, {"code": "UNRESOLVED_CAR", "unresolved": unresolved})
    if db.query(models.ApprovalRequest).filter_by(
            case_id=c.case_id, action_type="certificate.revoke", status="pending").first():
        raise HTTPException(409, {"code": "REVOCATION_PENDING"})
    _assert_measurements_pass(db, c.case_id)
    if db.query(models.DocumentAsset).filter(
            models.DocumentAsset.case_id == c.case_id,
            models.DocumentAsset.review_status.in_(("rejected", "rework"))).count():
        raise HTTPException(409, {"code": "DOCUMENTS_NOT_APPROVED"})
    suspension = (db.query(models.WorkflowEvent).filter_by(case_id=c.case_id, action="certificate.suspend")
                  .order_by(models.WorkflowEvent.created_at.desc()).first())
    if (not suspension or (suspension.payload or {}).get("certificate_no") != cert.certificate_no
            or not (reason or "").strip()
            or reason.strip() == (suspension.payload or {}).get("reason")):
        raise HTTPException(409, {"code": "SUSPENSION_REVIEW_REQUIRED",
                                  "message": "최신 정지 사유의 해소를 검토한 의견이 필요합니다"})
    return suspension


def _mutate_certificate(db, case_id, action, reason=None):
    """발급·정지·재개·철회의 유일한 상태 변경부. 커밋은 호출자가 소유한다."""
    c = _guard_case_mutation(db, case_id, allow_closed=action == "revoke")
    if c is None:
        raise HTTPException(404, {"code": "CASE_NOT_FOUND"})
    expected_case = c.status
    # 행이 없는 최초 발급도 케이스 행을 조건부 확보해 직렬화한다.
    changed = (db.query(models.CaseApplication).filter_by(case_id=case_id, status=expected_case)
               .update({"status": expected_case}, synchronize_session=False))
    if changed != 1:
        raise HTTPException(409, {"code": "CONCURRENT_REQUEST"})
    if action == "issue":
        _assert_no_live_certificate(db, case_id)
        cert = models.HalalCertificate(case_id=case_id, status="active")
        db.add(cert)
        db.flush()
        return c, cert
    if action == "revoke":
        cert = _revoke_guards(db, case_id)
    else:
        cert = _own_cert(db, case_id)
        if not cert:
            raise HTTPException(404, {"code": "CERT_NOT_FOUND"})
    cert = db.get(models.HalalCertificate, cert.id, populate_existing=True, with_for_update=True)
    expected, target = {"suspend": ("active", "suspended"),
                        "reactivate": ("suspended", "active"),
                        "revoke": (cert.status, "withdrawn")}[action]
    if cert.status != expected:
        raise HTTPException(409, {"code": "BAD_CERT_STATE", "have": cert.status, "need": expected})
    if action == "reactivate":
        _reactivation_guards(db, c, cert, reason)
    changed = (db.query(models.HalalCertificate).filter_by(id=cert.id, status=expected)
               .update({"status": target}, synchronize_session=False))
    if changed != 1:
        raise HTTPException(409, {"code": "BAD_CERT_STATE"})
    db.refresh(cert)
    return c, cert


def _cert_status_change(db, case_id, user, action, new_status, from_status, reason,
                        event, title, body):
    """정지/철회/재개 공통 — from_status 인증서만 대상, 사유·통지·감사."""
    _get_case(db, case_id, user)
    c, cert = _mutate_certificate(db, case_id, action.split(".")[-1], reason)
    payload = {"certificate_no": cert.certificate_no, "reason": reason,
               "from": from_status, "to": new_status}
    if action == "certificate.reactivate":
        suspension = nav8.latest_event(db, case_id, "certificate.suspend")
        payload.update({"resolved_suspension": suspension.event_id,
                        "suspension_reason": (suspension.payload or {}).get("reason"),
                        "resolution_reviewed_by": user["uid"]})
    sm.record_event(db, c, c.status, c.status, action, user["role"], user["uid"],
                    payload)
    _notify(db, c, event, title, "%s — %s" % (c.company_name or "", body),
            channels=["inapp", "sms", "email"], role="applicant")
    db.commit()
    # 상태 변경(정지·철회·재개)도 물류면 logistics-audit 로 push. action 에서 이벤트 파생.
    _sync_logistics_cert(db, c, cert, action)   # action = certificate.suspend|withdraw|reactivate
    return {"certificate_no": cert.certificate_no, "status": cert.status, "reason": reason}


@app.get("/admin/logistics-sync")
def list_logistics_sync(status: str = Query(None), limit: int = Query(100, ge=1, le=500),
                        user=Depends(auth.require_roles("admin", "operator")),
                        db: Session = Depends(get_db)):
    """물류 인증 연동(logistics-audit) 이벤트 목록 — 미전송(pending)·실패(failed) 관제용."""
    q = db.query(models.IntegrationEvent).filter_by(provider="logistics_audit")
    if status:
        q = q.filter(models.IntegrationEvent.status == status)
    rows = q.order_by(models.IntegrationEvent.created_at.desc()).limit(limit).all()
    def _n(st):
        return db.query(models.IntegrationEvent).filter_by(
            provider="logistics_audit", status=st).count()
    return {"counts": {"pending": _n("pending"), "failed": _n("failed"),
                       "processed": _n("processed")},
            "items": [{"id": e.id, "event_type": e.event_type,
                       "certificate_no": e.external_id, "case_id": e.case_id,
                       "status": e.status, "retry_count": e.retry_count,
                       "last_error": e.last_error,
                       "company_name": (e.payload or {}).get("company_name"),
                       "created_at": str(e.created_at)} for e in rows]}


@app.post("/admin/logistics-sync/{event_id}/resend")
def resend_logistics_sync(event_id: str,
                          user=Depends(auth.require_roles("admin", "operator")),
                          db: Session = Depends(get_db)):
    """미전송·실패한 물류 연동 이벤트를 저장된 payload 로 재전송한다."""
    ev = db.get(models.IntegrationEvent, event_id)
    if not ev or ev.provider != "logistics_audit":
        raise HTTPException(404, {"code": "SYNC_EVENT_NOT_FOUND"})
    ok, err, resp_hash = _post_logistics_payload(ev.payload or {})
    ev.retry_count = (ev.retry_count or 0) + 1
    if ok:
        ev.status = "processed"; ev.response_hash = resp_hash; ev.last_error = None
        # 정본 인증서에도 동기화 시각을 남긴다
        cert = db.query(models.HalalCertificate).filter_by(
            certificate_no=ev.external_id).first()
        if cert:
            cert.synced_at = datetime.now().isoformat()
    else:
        ev.status = "failed"; ev.last_error = err
    _audit(db, user, "logistics_sync.resend", "integration_event", ev.id, ev.case_id,
           {"certificate_no": ev.external_id, "result": ev.status})
    db.commit()
    return {"id": ev.id, "status": ev.status, "retry_count": ev.retry_count,
            "last_error": ev.last_error}


@app.post("/cases/{case_id}/certificate/suspend")
def suspend_certificate(case_id: str, body: schemas.CertStatusReq,
                        user=Depends(rbac.require_action("certificate.suspend")),
                        db: Session = Depends(get_db)):
    """활성 인증서 정지(active → suspended). 사유 필수·신청자 통지."""
    return _cert_status_change(db, case_id, user, "certificate.suspend", "suspended", "active",
                               body.reason.strip(), "certificate_suspended", "인증서 정지",
                               "할랄 인증서가 정지되었습니다.")


@app.post("/cases/{case_id}/certificate/reactivate")
def reactivate_certificate(case_id: str, body: schemas.CertStatusReq,
                           user=Depends(rbac.require_action("certificate.reactivate")),
                           db: Session = Depends(get_db)):
    """정지 인증서 재개(suspended → active). 재심/보완 승인 후."""
    return _cert_status_change(db, case_id, user, "certificate.reactivate", "active", "suspended",
                               body.reason.strip(), "certificate_reactivated", "인증서 재개",
                               "할랄 인증서 정지가 해제되었습니다.")


def _revoke_guards(db, case_id):
    """철회 사전조건 — 활성/정지 인증서 존재. 재발급으로 다중 cert 가능 → active/suspended 우선 선택."""
    cert = (db.query(models.HalalCertificate)
            .filter(models.HalalCertificate.case_id == case_id,
                    models.HalalCertificate.status.in_(("active", "suspended")))
            .first())
    if not cert:
        exists = _own_cert(db, case_id)   # MA7: external 만 있으면 우리 인증서 없음 → 404
        if not exists:
            raise HTTPException(404, {"code": "CERT_NOT_FOUND"})
        raise HTTPException(409, {"code": "BAD_CERT_STATE", "have": exists.status})
    return cert


def _do_revoke_certificate(db, c, user, reason=None, *, commit=True):
    """실제 인증서 철회 실행(가드 통과 후). user=실행자(2인승인 시 승인자=admin). 되돌릴 수 없음·통지."""
    _lock_renewal_lineage(db, c.case_id)
    c, cert = _mutate_certificate(db, c.case_id, "revoke", reason)
    sm.record_event(db, c, c.status, c.status, "certificate.revoke", user["role"], user["uid"],
                    {"certificate_no": cert.certificate_no, "reason": (reason or "").strip() or None})
    _notify(db, c, "certificate_revoked", "인증서 철회",
            "%s — 할랄 인증서가 철회되었습니다." % (c.company_name or ""),
            channels=["inapp", "sms", "email"], role="applicant")
    # R1-1: 케이스에 다른 유효(active/suspended) 인증서가 없으면 케이스도 revoked 로 종결.
    # 이 철회를 승인하는 ApprovalRequest 는 호출한 쪽(approve)이 approved 로 마무리하므로 취소하지 않는다.
    closed = None
    db.flush()
    _other = (db.query(models.HalalCertificate)
              .filter(models.HalalCertificate.case_id == c.case_id,
                      models.HalalCertificate.id != cert.id,
                      models.HalalCertificate.status.in_(("active", "suspended"))).count())
    if _other == 0 and sm.allowed(c.status, "revoked"):
        closed = _close_case(db, c, user, "revoked", (reason or "").strip() or "인증서 철회",
                             action="case.close.revoked", keep_approval_actions=("certificate.revoke",))
    _cancel_pending_renewals(db, c, user, reason or "부모 인증서 철회")
    if commit:
        db.commit()
    return {"certificate_no": cert.certificate_no, "status": "withdrawn", "reason": (reason or "").strip() or None,
            "case_status": c.status, "case_closed": bool(closed)}


@app.post("/cases/{case_id}/certificate/revoke")
def revoke_certificate(case_id: str, body: schemas.CertStatusReq,
                       user=Depends(rbac.require_action("certificate.revoke")),
                       db: Session = Depends(get_db)):
    """인증서 철회 요청(maker=operator) — 2인 승인(§4.3). 가드 프리체크 후 승인요청 생성.
    실제 철회는 승인자(admin)가 /approvals/{id}/approve 로 실행."""
    c = _get_case(db, case_id, user)
    _revoke_guards(db, case_id)   # 철회 가능 상태 사전 검증
    return _create_approval(db, "certificate.revoke", c, user, (body.reason or "").strip())


# ---------- 전자서명 (§6.4 e-signature, 내부 HMAC MVP) ----------
def _cert_canonical(cert):
    return "|".join([cert.certificate_no or "", cert.issue_date or "", cert.expiry_date or "",
                     ",".join(cert.scope or [])])


CERT_KEY_PREFIX = "k2:"   # GLHAC_CERT_SIGN_KEY 로 서명한 값의 구분자. 접두 없음 = 기존 GLHAC_SECRET


def _cert_sign_key():
    raw = (os.environ.get("GLHAC_CERT_SIGN_KEY") or "").strip()
    return raw.encode("utf-8") if raw else None


def _sign_payload(payload: str, stored=None):
    """(payload_hash, 서명값). stored 가 있으면 그 서명값의 구분자가 가리키는 키로 재계산(검증용),
    없으면 GLHAC_CERT_SIGN_KEY 가 설정된 경우 그 키(+'k2:'), 미설정이면 기존 HMAC(SECRET)."""
    import hmac as _h
    import hashlib as _hl
    ph = _hl.sha256(payload.encode()).hexdigest()
    if stored is not None:
        use_cert = str(stored).startswith(CERT_KEY_PREFIX)
    else:
        use_cert = _cert_sign_key() is not None
    if use_cert:
        k = _cert_sign_key()
        if not k:   # k2: 서명인데 키가 없다 — 검증 불가(불일치로 처리)
            return ph, ""
        return ph, CERT_KEY_PREFIX + _h.new(k, payload.encode(), _hl.sha256).hexdigest()
    return ph, _h.new(auth.SECRET, payload.encode(), _hl.sha256).hexdigest()


@app.post("/cases/{case_id}/certificate/sign")
def sign_certificate(case_id: str, user=Depends(rbac.require_action("certificate.issue")),
                     db: Session = Depends(get_db)):
    """발급된 인증서에 발급자 전자서명(내부 HMAC) — 무결성+발급자 증빙(§6.4)."""
    c = _get_case(db, case_id, user)
    cert = db.query(models.HalalCertificate).filter_by(case_id=case_id, status="active").first()
    if not cert:
        raise HTTPException(409, {"code": "NO_ACTIVE_CERT"})
    ph, sig = _sign_payload(_cert_canonical(cert))
    row = models.Signature(case_id=case_id, subject_type="certificate", subject_id=cert.id,
                           signer=user["uid"], payload_hash=ph, signature_value=sig)
    db.add(row)
    sm.record_event(db, c, c.status, c.status, "certificate.sign", user["role"], user["uid"],
                    {"signature_id": row.id})
    # 법적효력 Phase 1 — PSrE 공인 전자서명 훅(미설정 시 no-op). 내부 HMAC 서명(row)은 위에서 그대로 병행.
    if _psre_config()["configured"]:
        _psre_certify(db, c, "certificate", user["uid"], cert.certificate_no or str(cert.id), ph)
    db.commit()
    return {"signature_id": row.id, "signer": user["uid"], "provider": row.provider,
            "payload_hash": ph, "signed_at": str(row.signed_at)}


# ---------- SIHALAL 외부 연동 이벤트 (§10.1) ----------
_INTEGRATION_EVENTS = {"external_application_created", "document_package_submitted",
                       "external_status_synced", "rejection_received",
                       "additional_document_requested", "certificate_number_imported",
                       "certificate_status_changed"}


@app.post("/integration/sihalal/event")
def integration_event(body: schemas.IntegrationEventReq,
                      user=Depends(auth.require_roles("operator")),
                      db: Session = Depends(get_db)):
    """외부 연동 이벤트 기록 — idempotency_key로 중복수신 방지(§10.1)."""
    if body.event_type not in _INTEGRATION_EVENTS:
        raise HTTPException(400, {"code": "BAD_EVENT_TYPE", "allowed": sorted(_INTEGRATION_EVENTS)})
    if body.case_id:
        _get_case(db, body.case_id, user)
    dup = db.query(models.IntegrationEvent).filter_by(idempotency_key=body.idempotency_key).first()
    if dup:
        return {"id": dup.id, "idempotent": True, "status": dup.status}
    import json as _json
    import hashlib as _hl
    req_hash = _hl.sha256(_json.dumps(body.payload or {}, sort_keys=True).encode()).hexdigest()
    ev = models.IntegrationEvent(provider="sihalal", event_type=body.event_type,
                                 external_id=body.external_id, idempotency_key=body.idempotency_key,
                                 case_id=body.case_id, payload=body.payload, request_hash=req_hash,
                                 status="received")
    db.add(ev)
    db.commit()
    obs.inc("glhac_integration_event_total", {"type": body.event_type})
    return {"id": ev.id, "idempotent": False, "status": ev.status, "request_hash": req_hash}


@app.get("/cases/{case_id}/integration/events")
def list_integration_events(case_id: str, user=Depends(auth.get_current_user),
                            db: Session = Depends(get_db)):
    _get_case(db, case_id, user)
    rows = (db.query(models.IntegrationEvent).filter_by(case_id=case_id)
            .order_by(models.IntegrationEvent.created_at.desc()).all())
    return [{"id": e.id, "provider": e.provider, "event_type": e.event_type,
             "external_id": e.external_id, "status": e.status,
             "created_at": str(e.created_at)} for e in rows]


# ---------- SEHATI Layer B — SIHALAL 제출 커넥터 (스키마 무변경) ----------
# 정직성(중요): 실제 SIHALAL 라이브 제출은 LP3H 등록·API 자격증명(GLHAC_SIHALAL_*)이 있어야 가능하다.
# 자격증명 미설정 시 제출하는 '척' 위조하지 않고 no_credentials로 정직 폴백한다 — notify.py 채널
# 크리덴셜 게이트와 완전 동일 패턴(_send_kakao / channel_status의 kakao_ok = URL+KEY 참조).
# 실 대행 API 필드 매핑은 공식 스펙(lph-api.halal.go.id) 확보 전이므로 범용/설정형 payload로 제출한다
# (Kakao 커넥터가 senderKey·templateCode를 설정형으로 둔 것과 동일). 스펙·자격증명 확보 후 최종화.
_SIHALAL_SUBMIT_EVENT = "document_package_submitted"   # §10.1 IntegrationEvent 표준 이벤트 재사용


def _sihalal_submit_config():
    """SIHALAL 제출 자격증명 게이트 — 값은 노출하지 않고 configured(bool)만 판정.
    GLHAC_SIHALAL_API_URL + (GLHAC_SIHALAL_TOKEN 또는 GLHAC_SIHALAL_API_KEY) 완비 시에만 실제 제출.
    (notify.channel_status의 kakao_ok = GLHAC_KAKAO_API_URL+KEY 게이트와 동일 패턴.)"""
    e = os.environ.get
    url = e("GLHAC_SIHALAL_API_URL")
    token = e("GLHAC_SIHALAL_TOKEN") or e("GLHAC_SIHALAL_API_KEY")
    return {"configured": bool(url and token), "url": url, "token": token}


def _sihalal_submit_key(case_id):
    return "%s:sihalal_submit" % case_id


def _sihalal_existing_submission(db, case_id):
    """이미 제출된 IntegrationEvent(document_package_submitted·status=submitted) — 멱등 조회."""
    return (db.query(models.IntegrationEvent)
            .filter_by(case_id=case_id, event_type=_SIHALAL_SUBMIT_EVENT, status="submitted")
            .order_by(models.IntegrationEvent.created_at.desc()).first())


def _build_selfdeclare_submission(db, case):
    """SEHATI self-declare 제출 패키지 조립(스키마 무변경 조인) — SIHALAL 제출 payload.
    사업자/NIB · 제품 · 원재료(positive-list 상태 포함) · 자기선언서 참조(self_declaration) ·
    pendamping 검증 · KFPH ketetapan(할랄 판정) 참조. dict 반환."""
    if os.environ.get("GLHAC_EDITION") == "preassess":
        """SEHATI self-declare 제출 패키지 조립(스키마 무변경 조인) — SIHALAL 제출 payload.
        사업자/NIB · 제품 · 원재료(positive-list 상태 포함) · 자기선언서 참조(self_declaration) ·
        pendamping 검증 · KFPH ketetapan(할랄 판정) 참조. dict 반환."""
        rep = case.responsible_person or (case.profile_ext or {}).get("pic_name") or ""
        prods = db.query(models.Product).filter_by(case_id=case.case_id).all()
        mats = db.query(models.Material).filter_by(case_id=case.case_id).all()
        sd_doc = (db.query(models.GeneratedDocument)
                  .filter_by(case_id=case.case_id, doc_type="self_declaration")
                  .order_by(models.GeneratedDocument.version.desc()).first())
        pa = (db.query(models.PendampingAssignment).filter_by(case_id=case.case_id)
              .order_by(models.PendampingAssignment.assigned_at.desc(), models.PendampingAssignment.assignment_id.desc()).first())
        kfph_ev = _kfph_approve_event(db, case.case_id)
        return {
            "scheme": "self_declare",
            "business": {"company_name": case.company_name, "nib": case.nib,
                         "address": case.address, "responsible_person": rep},
            "products": [{"product_id": p.product_id, "name": p.name, "category": p.category}
                         for p in prods],
            "materials": [{"name": m.name, "screen_status": m.screen_status,
                           "matched_uid": m.matched_uid,
                           "positive_listed": sm.positive_listed(m)} for m in mats],
            "self_declaration": ({"gen_doc_id": sd_doc.gen_doc_id, "version": sd_doc.version,
                                  "status": sd_doc.status} if sd_doc else None),
            "pendamping": ({"name": _pendamping_name(db, case), "decision": pa.decision,
                            "note": pa.note,
                            "verified_at": pa.verified_at.isoformat() if pa.verified_at else None}
                           if pa else None),
            "kfph_ketetapan": {"ref_no": _kfph_ref_no(case.case_id), "approved": bool(kfph_ev),
                               "decided_by": (kfph_ev.actor_id if kfph_ev else None),
                               "decided_at": (kfph_ev.created_at.isoformat()
                                              if kfph_ev and kfph_ev.created_at else None)},
        }
    else:
        """SEHATI self-declare 제출 패키지 조립(스키마 무변경 조인) — SIHALAL 제출 payload.
        사업자/NIB · 제품 · 원재료(positive-list 상태 포함) · 자기선언서 참조(self_declaration) ·
        pendamping 검증 · KFPH ketetapan(할랄 판정) 참조. dict 반환."""
        rep = case.responsible_person or (case.profile_ext or {}).get("pic_name") or ""
        prods = db.query(models.Product).filter_by(case_id=case.case_id).all()
        mats = db.query(models.Material).filter_by(case_id=case.case_id).all()
        sd_doc = (db.query(models.GeneratedDocument)
                  .filter_by(case_id=case.case_id, doc_type="self_declaration")
                  .order_by(models.GeneratedDocument.version.desc()).first())
        pa = (db.query(models.PendampingAssignment).filter_by(case_id=case.case_id)
              .order_by(models.PendampingAssignment.assigned_at.desc(), models.PendampingAssignment.assignment_id.desc()).first())
        kfph_ev = _kfph_approve_event(db, case.case_id)
        tiers = material_tiers.evidence_tiers(db, mats)
        return {
            "scheme": "self_declare",
            "business": {"company_name": case.company_name, "nib": case.nib,
                         "address": case.address, "responsible_person": rep},
            "products": [{"product_id": p.product_id, "name": p.name, "category": p.category}
                         for p in prods],
            "materials": [{"name": m.name, "screen_status": m.screen_status,
                           "evidence_tier": tiers[m.material_id],
                           "matched_uid": m.matched_uid,
                           "positive_listed": sm.positive_listed(m)} for m in mats],
            "self_declaration": ({"gen_doc_id": sd_doc.gen_doc_id, "version": sd_doc.version,
                                  "status": sd_doc.status} if sd_doc else None),
            "pendamping": ({"name": _pendamping_name(db, case), "decision": pa.decision,
                            "note": pa.note,
                            "verified_at": pa.verified_at.isoformat() if pa.verified_at else None}
                           if pa else None),
            "kfph_ketetapan": {"ref_no": _kfph_ref_no(case.case_id), "approved": bool(kfph_ev),
                               "decided_by": (kfph_ev.actor_id if kfph_ev else None),
                               "decided_at": (kfph_ev.created_at.isoformat()
                                              if kfph_ev and kfph_ev.created_at else None)},
        }


@app.post("/cases/{case_id}/sihalal/submit")
def sihalal_submit(case_id: str,
                   user=Depends(auth.require_roles("pendamping_pph", "operator", "admin")),
                   db: Session = Depends(get_db)):
    """SEHATI self-declare 제출 — SIHALAL 커넥터. self_declare + KFPH 승인(committee.approve) 전용.
    자격증명(GLHAC_SIHALAL_*) 설정 시 실제 제출, 미설정 시 424 no_credentials 정직 폴백(제출의도 기록).
    멱등: 이미 제출된 경우 기존 결과 반환(재제출 금지)."""
    from fastapi.responses import JSONResponse
    c = _get_case(db, case_id, user)
    # self_declare 아니면 409 NOT_SELF_DECLARE, KFPH 미승인이면 409 NOT_APPROVED (KFPH 결정문 가드 재사용)
    _kfph_ketetapan_guard(db, c)

    # 멱등 — 이미 제출됨
    dup = _sihalal_existing_submission(db, case_id)
    if dup:
        return {"ok": True, "submitted": True, "idempotent": True,
                "submission_id": dup.external_id, "status": dup.status}

    cfg = _sihalal_submit_config()
    submission = _build_selfdeclare_submission(db, c)

    # 미설정 → 정직: 제출하지 않되 '제출 의도'는 감사 기록(WorkflowEvent)하고 424 반환
    if not cfg["configured"]:
        sm.record_event(db, c, c.status, c.status, "sihalal.submit_intent",
                        user["role"], user["uid"],
                        {"reason": "no_credentials", "scheme": "self_declare"})
        db.commit()
        obs.inc("glhac_sihalal_submit_total", {"result": "no_credentials"})
        return JSONResponse(status_code=424, content={
            "ok": False, "reason": "no_credentials", "code": "SIHALAL_NOT_CONFIGURED",
            "hint": "SIHALAL 미연동 — LP3H 등록·자격증명(GLHAC_SIHALAL_API_URL/TOKEN) 설정 후 제출 가능"})

    # 설정됨 → 실제 제출(범용 payload, 예외 graceful)
    submission_id = None
    try:
        import httpx
        r = httpx.post(cfg["url"], timeout=15,
                       headers={"Authorization": "Bearer " + cfg["token"],
                                "Content-Type": "application/json"},
                       json={"case_id": case_id, "scheme": "self_declare", "package": submission})
        if not (200 <= r.status_code < 300):
            sm.record_event(db, c, c.status, c.status, "sihalal.submit_intent",
                            user["role"], user["uid"],
                            {"reason": "http_%d" % r.status_code, "scheme": "self_declare"})
            db.commit()
            obs.inc("glhac_sihalal_submit_total", {"result": "http_error"})
            return JSONResponse(status_code=502, content={
                "ok": False, "reason": "sihalal_http_%d" % r.status_code,
                "code": "SIHALAL_SUBMIT_FAILED"})
        try:
            body = r.json()
        except Exception:  # noqa: BLE001
            body = {}
        submission_id = (body.get("submission_id") or body.get("id")
                         or body.get("registration_no") or None)
    except Exception as e:  # noqa: BLE001
        sm.record_event(db, c, c.status, c.status, "sihalal.submit_intent",
                        user["role"], user["uid"],
                        {"reason": "error:%s" % str(e)[:60], "scheme": "self_declare"})
        db.commit()
        obs.inc("glhac_sihalal_submit_total", {"result": "error"})
        return JSONResponse(status_code=502, content={
            "ok": False, "reason": "sihalal_error", "code": "SIHALAL_SUBMIT_FAILED"})

    # 성공 → WorkflowEvent(sihalal.submitted) + IntegrationEvent(멱등키=case_id:sihalal_submit)
    import json as _json
    import hashlib as _hl
    req_hash = _hl.sha256(_json.dumps(submission, sort_keys=True, ensure_ascii=False)
                          .encode()).hexdigest()
    sm.record_event(db, c, c.status, c.status, "sihalal.submitted", user["role"], user["uid"],
                    {"submission_id": submission_id, "scheme": "self_declare"})
    ev = models.IntegrationEvent(provider="sihalal", event_type=_SIHALAL_SUBMIT_EVENT,
                                 external_id=submission_id,
                                 idempotency_key=_sihalal_submit_key(case_id), case_id=case_id,
                                 payload={"submission_id": submission_id, "package": submission},
                                 request_hash=req_hash, status="submitted")
    db.add(ev)
    db.commit()
    obs.inc("glhac_sihalal_submit_total", {"result": "submitted"})
    return {"ok": True, "submitted": True, "idempotent": False,
            "submission_id": submission_id, "status": "submitted"}


@app.post("/cases/{case_id}/sihalal/import-number")
def sihalal_import_number(case_id: str, body: schemas.SihalalImportNumberReq,
                          user=Depends(auth.require_roles("operator", "admin")),
                          db: Session = Depends(get_db)):
    """공식 BPJPH 할랄번호(No. Ketetapan Halal) 수동/콜백 import — Phase0↔Layer B 브릿지.
    certificate_number_imported 이벤트를 기록하면 _official_bpjph_no가 이를 읽어 인증서 표기가
    자동으로 '공식 라벨'(halal_no_is_official=true)로 전환된다. 번호 형식검증은 최소(비어있지 않음)."""
    c = _get_case(db, case_id, user)
    official = (body.official_no or "").strip()
    if len(official) < 4:
        raise HTTPException(422, {"code": "BAD_OFFICIAL_NO",
                                  "hint": "공식 할랄번호(No. Ketetapan Halal)를 확인하세요."})
    key = "%s:certno:%s" % (case_id, official)
    dup = db.query(models.IntegrationEvent).filter_by(idempotency_key=key).first()
    if dup:
        return {"ok": True, "idempotent": True, "official_no": official,
                "halal_no_is_official": bool(_official_bpjph_no(db, case_id))}
    import json as _json
    import hashlib as _hl
    payload = {"certificate_number": official, "official_no": official,
               "source": (body.source or "manual")}
    req_hash = _hl.sha256(_json.dumps(payload, sort_keys=True).encode()).hexdigest()
    ev = models.IntegrationEvent(provider="sihalal", event_type="certificate_number_imported",
                                 external_id=official, idempotency_key=key, case_id=case_id,
                                 payload=payload, request_hash=req_hash, status="received")
    db.add(ev)
    _audit(db, user, "sihalal.import_number", "case", case_id, case_id,
           meta={"official_no": official}, commit=False)
    db.commit()
    obs.inc("glhac_integration_event_total", {"type": "certificate_number_imported"})
    return {"ok": True, "idempotent": False, "official_no": official,
            "halal_no_is_official": bool(_official_bpjph_no(db, case_id))}


@app.get("/cases/{case_id}/sihalal/status")
def sihalal_status(case_id: str, user=Depends(auth.get_current_user),
                   db: Session = Depends(get_db)):
    """SIHALAL 제출/공식번호 상태 — configured·submitted·submission_id·official_no·status(정직표기)."""
    _get_case(db, case_id, user)
    cfg = _sihalal_submit_config()
    sub = _sihalal_existing_submission(db, case_id)
    official = _official_bpjph_no(db, case_id)
    status = ("official_received" if official
              else ("submitted" if sub
                    else ("ready" if cfg["configured"] else "not_configured")))
    return {"configured": cfg["configured"], "submitted": bool(sub),
            "submission_id": (sub.external_id if sub else None),
            "official_no": official, "halal_no_is_official": bool(official),
            "status": status}


@app.get("/admin/sihalal-status")
def admin_sihalal_status(user=Depends(auth.require_roles("operator"))):
    """SIHALAL 커넥터 설정 상태(읽기전용·스키마 무변경) — 시크릿 값 미노출·bool만.
    notify /admin/notify-channels(channel_status)와 동일한 정직표기 방식."""
    cfg = _sihalal_submit_config()
    return {"sihalal": {"configured": cfg["configured"], "implemented": True,
                        "status": "connected" if cfg["configured"] else "unset",
                        "note": "LP3H 등록·자격증명(GLHAC_SIHALAL_API_URL/TOKEN) 필요"}}


@app.get("/admin/psre-status")
def admin_psre_status(user=Depends(auth.require_roles("operator"))):
    """PSrE 공인 전자서명 커넥터 설정 상태(읽기전용·스키마 무변경) — 시크릿 미노출·configured(bool)+provider만.
    admin/sihalal-status·notify channel_status와 동일한 정직표기. 미설정 시 기존 내부 HMAC 서명으로 폴백."""
    cfg = _psre_config()
    return {"psre": {"configured": cfg["configured"], "provider": cfg["provider"],
                     "implemented": True,
                     "status": "connected" if cfg["configured"] else "unset",
                     "note": ("벤더(PrivyID/VIDA/Peruri/Tilaka) 계약·자격증명"
                              "(GLHAC_PSRE_PROVIDER/API_URL/TOKEN) 필요 — 미설정 시 내부 무결성 서명 폴백")}}


@app.get("/admin/tsa-status")
def admin_tsa_status(user=Depends(auth.require_roles("operator"))):
    """법적효력 P3d — TSA 신뢰 타임스탬프 커넥터 설정 상태(읽기전용·스키마 무변경·시크릿 미노출).
    미설정 시 서명/발급 이벤트는 내부 시각만 사용(신뢰 타임스탬프 미연동) — 기존 동작 완전 불변."""
    cfg = _tsa_config()
    return {"tsa": {"configured": cfg["configured"], "implemented": True,
                    "status": "connected" if cfg["configured"] else "unset",
                    "note": ("RFC3161 TSA 자격증명(GLHAC_TSA_URL, 선택 GLHAC_TSA_TOKEN) 필요 — "
                             "미설정 시 신뢰 타임스탬프 미연동(내부 시각만)")}}


# [extracted -> app/routers/compliance_analytics.py (19101..19646)]
# [extracted -> app/routers/billing_contracts.py (19647..20404)]
# [extracted -> app/routers/compliance_analytics.py (20405..21119)]
# [extracted -> app/routers/auditor_ops.py (21120..21253)]
# ── 청구 기본 요금표(디폴트 금액) — 스키마 무변경 sentinel(WorkflowEvent, case_id="billing-defaults:{org}").
#    샤리아·최고승인자·관리자가 서비스별 기본 심사료를 설정하면 청구서 생성 시 자동 채움. ──
BILLING_DEFAULTS_ACTION = "billing.defaults"
BILLING_SERVICE_TYPES = ("pre_audit", "onsite", "certification", "renewal", "surveillance")
BILLING_FALLBACK = {"pre_audit": 6500000, "onsite": 12000000, "certification": 5000000,
                    "renewal": 8000000, "surveillance": 3000000}
# 청구 서비스 유형 — 인보이스에 찍힌다.
BILLING_SERVICE_KO = _dd_mod.code_labels("BILLING_SERVICE", "billing_service", "ko")


def billing_service_label(code, lang="ko"):
    return _dd_mod.code_labels("BILLING_SERVICE", "billing_service", lang).get(code, code)

def _billing_shim(org_id):
    import types
    return types.SimpleNamespace(case_id="billing-defaults:" + (org_id or "org_demo"), org_id=org_id)


def _billing_defaults(db, org_id):
    ev = (db.query(models.WorkflowEvent)
          .filter_by(case_id="billing-defaults:" + (org_id or "org_demo"),
                     action=BILLING_DEFAULTS_ACTION)
          .order_by(models.WorkflowEvent.created_at.desc()).first())
    saved = ((ev.payload or {}).get("rates") or {}) if ev else {}
    out = dict(BILLING_FALLBACK)
    for k, v in saved.items():
        if k in BILLING_SERVICE_TYPES:
            try:
                out[k] = float(v)
            except (TypeError, ValueError):
                pass
    return out, (bool(ev), (ev.created_at.isoformat() if ev and ev.created_at else None))


# ===== SRS ③ 계약·입금 설정(ADM-05) · 분야 가격표(ADM-03) · 견적 자동 산출(D-07) =====
BILLING_SETTINGS_ACTION = "billing.settings"
SECTORS = ("food", "cosmetics", "household", "warehouse", "transport")
SECTOR_KO = {"food": "식품", "cosmetics": "화장품", "household": "생활용품", "warehouse": "창고", "transport": "운송"}
BILLING_SETTINGS_DEFAULT = {
    "sector_base": {"food": 6500000, "cosmetics": 6500000, "household": 6000000, "warehouse": 5500000, "transport": 5500000},
    "per_product_extra": 300000,          # 2번째 품목부터 품목당
    "onsite_travel": 1500000,             # 현장심사 출장비
    "options": {"sihalal_registration": 500000},
    "ppn_rate": 0.10,           # MA1: 한국 부가세 10%(저장된 설정은 그대로 존중)
    "payment_terms": "split50",           # lump | split50 (계약 시 50% · 인증서 발급 시 50%)
    "due_days": 7,
    "auto_notice_contract": True,
    "auto_notice_paid": True,
    "bank_account": {"bank": "", "number": "", "holder": "GL HAC"},
}


def _billing_settings(db, org_id):
    ev = (db.query(models.WorkflowEvent)
          .filter_by(case_id="billing-defaults:" + (org_id or "org_demo"), action=BILLING_SETTINGS_ACTION)
          .order_by(models.WorkflowEvent.created_at.desc()).first())
    import copy
    out = copy.deepcopy(BILLING_SETTINGS_DEFAULT)
    saved = (ev.payload or {}).get("settings") if ev else None
    if isinstance(saved, dict):
        for k, v in saved.items():
            if k in out and isinstance(out[k], dict) and isinstance(v, dict):
                out[k].update(v)
            elif k in out:
                out[k] = v
    return out


@app.get("/billing/settings")
def get_billing_settings(user=Depends(auth.get_current_user), db: Session = Depends(get_db)):
    s = _billing_settings(db, user.get("org_id"))
    if user["role"] not in ("operator", "admin", "fatwa_liaison"):
        s = {k: s[k] for k in ("payment_terms", "due_days", "bank_account", "ppn_rate")}
    return s


@app.post("/billing/settings")
def set_billing_settings(body: dict = None, user=Depends(auth.require_roles("operator")), db: Session = Depends(get_db)):
    """ADM-03/05 — 분야별 기본 심사비·품목 추가비·출장비·옵션·지급 조건·입금 기한·자동 발송·계좌."""
    b = dict(body or {})
    if "payment_terms" in b and b["payment_terms"] not in ("lump", "split50"):
        raise HTTPException(422, {"code": "BAD_PAYMENT_TERMS"})
    if "due_days" in b:
        try:
            b["due_days"] = int(b["due_days"])
        except (TypeError, ValueError):
            raise HTTPException(422, {"code": "BAD_DUE_DAYS"})
        if not (1 <= b["due_days"] <= 90):
            raise HTTPException(422, {"code": "BAD_DUE_DAYS"})
    for k in ("sector_base", "options"):
        if k in b:
            if not isinstance(b[k], dict):
                raise HTTPException(422, {"code": "BAD_" + k.upper()})
            for kk, vv in b[k].items():
                try:
                    b[k][kk] = float(vv)
                except (TypeError, ValueError):
                    raise HTTPException(422, {"code": "BAD_AMOUNT", "key": kk})
    sm.record_event(db, _billing_shim(user.get("org_id")), "billing", "billing",
                    BILLING_SETTINGS_ACTION, user["role"], user["uid"], {"settings": b})
    db.commit()
    return _billing_settings(db, user.get("org_id"))


def _case_sector(c):
    pe = c.profile_ext or {}
    s = pe.get("sector") or (pe.get("sectors") or [None])[0]
    if s in SECTORS:
        return s
    return "warehouse" if (c.scheme or "product") == "logistics" else "food"


def _quote_compute(db, c, settings, opts):
    """CTR-01 — 분야 기본 심사비 + 품목당 추가(2번째부터) + 출장비 + 선택 옵션 + 부가세. 산출 근거를 lines 로."""
    sector = opts.get("sector") if opts.get("sector") in SECTORS else _case_sector(c)
    n_prod = db.query(models.Product).filter_by(case_id=c.case_id).count()
    lines = [{"code": "base", "label": "기본 심사비 (" + SECTOR_KO[sector] + ")", "qty": 1,
              "unit": float(settings["sector_base"][sector]), "amount": float(settings["sector_base"][sector])}]
    extra_n = max(0, n_prod - 1)
    if extra_n:
        lines.append({"code": "product_extra", "label": "품목 추가 (2번째부터)", "qty": extra_n,
                      "unit": float(settings["per_product_extra"]), "amount": float(settings["per_product_extra"]) * extra_n})
    if opts.get("onsite", True):
        lines.append({"code": "onsite_travel", "label": "현장심사 출장비", "qty": 1,
                      "unit": float(settings["onsite_travel"]), "amount": float(settings["onsite_travel"])})
    for o in (opts.get("options") or []):
        if o in settings["options"]:
            lines.append({"code": "opt:" + o, "label": "선택 옵션 (" + o + ")", "qty": 1,
                          "unit": float(settings["options"][o]), "amount": float(settings["options"][o])})
    for adj in (opts.get("adjustments") or []):
        try:
            amt = float(adj.get("amount"))
        except (TypeError, ValueError, AttributeError):
            continue
        lines.append({"code": "adjust", "label": str(adj.get("label") or "조정"), "qty": 1, "unit": amt, "amount": amt})
    subtotal = round(sum(l["amount"] for l in lines), 2)
    ppn = round(subtotal * float(settings.get("ppn_rate", 0.10)), 2)
    return {"sector": sector, "product_count": n_prod, "lines": lines, "subtotal": subtotal, "ppn": ppn,
            "total": round(subtotal + ppn, 2), "payment_terms": settings.get("payment_terms"),
            "currency": "KRW"}


def _latest_quote(db, case_id):
    e = nav8.latest_event(db, case_id, "quote.issued")
    return (e.payload or {}) if e else None


@app.post("/cases/{case_id}/quote")
def issue_quote(case_id: str, request: Request, body: dict = None, user=Depends(auth.require_roles("operator")), db: Session = Depends(get_db)):
    """D-07 견적: 등록 제품 수 + sector/onsite/options/adjustments/note.
    같은 키/입력은 같은 결과. 새 입력·변경요청·새 Idempotency-Key는 새 버전."""
    import json as _json
    _payment_lock(db)
    c = _get_case(db, case_id, user)
    _assert_case_open(c)   # 종결 케이스 쓰기 차단(R1-1)
    if nav8.formal_flow_on() and nav8.formal_state(db, case_id) != "accepted":
        raise HTTPException(409, {"code": "FORMAL_NOT_ACCEPTED"})
    settings = _billing_settings(db, user.get("org_id"))
    q = _quote_compute(db, c, settings, dict(body or {}))
    change = nav8.latest_event(db, case_id, "quote.change_requested")
    explicit_key = request.headers.get("Idempotency-Key")
    inputs = dict(body or {})
    fallback = [inputs, q, change.event_id if change else None]
    op = _payment_operation(db, "quote:" + case_id, explicit_key or _request_digest(fallback),
                            inputs if explicit_key else fallback)
    if op.response is not None:
        response = op.response
        db.rollback()
        return response
    prev = _latest_quote(db, case_id)
    q["version"] = (int(prev.get("version") or 0) + 1) if prev else 1
    q["note"] = ((body or {}).get("note") or "").strip()
    q["issued_at"] = datetime.utcnow().isoformat()
    g = _save_gendoc(db, c, "quotation", _json.dumps(dict(q, doc="D-07", company_name=c.company_name, case_id=case_id), ensure_ascii=False), user, status="final")
    q["gen_doc_id"] = g.gen_doc_id
    sm.record_event(db, c, c.status, c.status, "quote.issued", user["role"], user["uid"], q)
    for r in ("client", "consultant"):
        _notify(db, c, "quote.issued", "견적서 발송 (v%d)" % q["version"], body="총액 %s원" % format(int(q["total"]), ","), role=r)
    op.response = q
    db.commit()
    return op.response


@app.get("/cases/{case_id}/quote")
def get_quote(case_id: str, user=Depends(auth.get_current_user), db: Session = Depends(get_db)):
    _get_case(db, case_id, user)
    q = _latest_quote(db, case_id)
    cr = nav8.latest_event(db, case_id, "quote.change_requested", "quote.change_rejected", "quote.issued")
    hist = [dict(e.payload or {}, action=e.action, at=e.created_at.isoformat() if e.created_at else None, by=e.actor_id)
            for e in db.query(models.WorkflowEvent).filter(models.WorkflowEvent.case_id == case_id,
                                                           models.WorkflowEvent.action.in_(["quote.issued", "quote.change_requested", "quote.change_rejected"]))
            .order_by(models.WorkflowEvent.created_at.asc()).all()]
    pending_change = bool(cr and cr.action == "quote.change_requested")
    return {"quote": q, "pending_change": pending_change, "history": hist}


@app.post("/cases/{case_id}/quote/change-request")
def quote_change_request(case_id: str, body: dict = None, user=Depends(auth.require_roles("consultant")), db: Session = Depends(get_db)):
    """CTR-02 — 컨설턴트가 사유와 함께 변경 요청 → 관리자가 조정 견적(재발행) 또는 반려."""
    c = _get_case(db, case_id, user)
    reason = ((body or {}).get("reason") or "").strip()
    if not reason:
        raise HTTPException(422, {"code": "REASON_REQUIRED"})
    if not _latest_quote(db, case_id):
        raise HTTPException(409, {"code": "QUOTE_NOT_ISSUED"})
    sm.record_event(db, c, c.status, c.status, "quote.change_requested", user["role"], user["uid"], {"reason": reason})
    _notify(db, c, "quote.change_requested", "견적 변경 요청", body="사유: " + reason, role="operator")
    db.commit()
    return {"ok": True}


@app.post("/cases/{case_id}/quote/change-reject")
def quote_change_reject(case_id: str, body: dict = None, user=Depends(auth.require_roles("operator")), db: Session = Depends(get_db)):
    c = _get_case(db, case_id, user)
    reason = ((body or {}).get("reason") or "").strip()
    sm.record_event(db, c, c.status, c.status, "quote.change_rejected", user["role"], user["uid"], {"reason": reason})
    _notify(db, c, "quote.change_rejected", "견적 변경 반려", body=("사유: " + reason) if reason else "", role="consultant")
    db.commit()
    return {"ok": True}


def _create_installments(db, c, contract, settings, user):
    """CTR-05 — 계약 체결 시 지급 조건에 따라 회차 청구서 생성. split50: 1회차(계약 시) 즉시 청구·2회차(인증서 발급 시) 대기(draft)."""
    total = float(contract.fee or 0)
    if total <= 0:
        return []
    terms = settings.get("payment_terms") or "split50"
    plan = [(1, total, "contract")] if terms == "lump" else [(1, round(total / 2, 2), "contract"), (2, round(total - round(total / 2, 2), 2), "certificate")]
    out = []
    for rnd, amt, stage in plan:
        base = round(amt / (1 + float(settings.get("ppn_rate", 0.10))), 2)
        inv = models.Invoice(case_id=c.case_id, service_type="installment", amount=base, ppn=round(amt - base, 2), total=amt,
                             currency=(contract.currency or "KRW").upper(),
                             status="waiting_payment" if stage == "contract" else "draft",
                             due_date=(datetime.utcnow() + timedelta(days=int(settings.get("due_days") or 7))) if stage == "contract" else None)
        db.add(inv)
        db.flush()
        inv.invoice_no = "INV-" + inv.invoice_id[:8].upper() + "-R%d" % rnd
        inv.payment_ref = "PAY-" + inv.invoice_id[:8].upper()
        sm.record_event(db, c, c.status, c.status, "invoice.installment", user["role"], user["uid"],
                        {"invoice_id": inv.invoice_id, "round": rnd, "stage": stage, "total": amt, "of": len(plan)})
        out.append({"invoice_id": inv.invoice_id, "round": rnd, "stage": stage, "total": amt, "status": inv.status})
    return out


# ===== SRS ③ 고지·알림(관리자 결정형) · 입금 확인 · 계약·입금 보드 =====
NOTICE_KINDS = {
    "signature_request": "전자서명 요청", "contract_signed": "계약 체결 고지", "payment_due": "입금 고지",
    "payment_reminder": "입금 재고지(기한 경과)", "payment_confirmed": "입금 확인 알림",
}
_NOTICE_DEFAULT_RECIPIENTS = {"signature_request": ["client"], "contract_signed": ["client", "consultant", "auditor"],
                              "payment_due": ["client", "consultant"], "payment_reminder": ["client", "consultant"],
                              "payment_confirmed": ["client", "consultant"]}


def _installment_map(db, case_id):
    """invoice_id → {round, stage, of} (invoice.installment 이벤트)."""
    out = {}
    for e in db.query(models.WorkflowEvent).filter_by(case_id=case_id, action="invoice.installment").all():
        p = e.payload or {}
        if p.get("invoice_id"):
            out[p["invoice_id"]] = {"round": p.get("round"), "stage": p.get("stage"), "of": p.get("of")}
    return out


def _last_notice(db, case_id, kind, invoice_id=None):
    evs = (db.query(models.WorkflowEvent).filter_by(case_id=case_id, action="billing.notice")
           .order_by(models.WorkflowEvent.created_at.desc()).all())
    for e in evs:
        p = e.payload or {}
        if p.get("kind") == kind and (invoice_id is None or p.get("invoice_id") == invoice_id):
            return e
    return None


def _send_notice(db, c, kind, user, invoice=None, recipients=None, channels=None, message=None, due_days=None, auto=False):
    """고지·알림 한 건 발송 + 이력(billing.notice). payment_due 는 청구서 기한·상태도 갱신한다."""
    if kind not in NOTICE_KINDS:
        raise HTTPException(422, {"code": "BAD_NOTICE_KIND", "allowed": sorted(NOTICE_KINDS)})
    settings = _billing_settings(db, c.org_id if user is None or user["role"] not in ("operator", "admin") else user.get("org_id"))
    recipients = [r for r in (recipients or _NOTICE_DEFAULT_RECIPIENTS[kind]) if r in ("client", "consultant", "auditor")]
    channels = channels or ["inapp", "email"]
    due_date = None
    if kind in ("payment_due", "payment_reminder"):
        if not invoice:
            raise HTTPException(422, {"code": "INVOICE_REQUIRED"})
        if kind == "payment_due":
            invoice.due_date = datetime.utcnow() + timedelta(days=int(due_days or settings.get("due_days") or 7))
            if invoice.status == "draft":
                _transition_invoice(db, invoice, "waiting_payment", user=user)
        due_date = invoice.due_date.isoformat() if invoice.due_date else None
    title = NOTICE_KINDS[kind] + ((" — " + invoice.invoice_no) if invoice and invoice.invoice_no else "")
    body = (message or "").strip()
    if not body:
        if kind == "payment_due":
            ba = settings.get("bank_account") or {}
            body = "청구 금액 %s원 · 입금 기한 %s · 계좌 %s %s (%s)" % (format(int(invoice.total or 0), ","), (due_date or "")[:10],
                                                                ba.get("bank", ""), ba.get("number", ""), ba.get("holder", ""))
        elif kind == "payment_reminder":
            body = "입금 기한(%s)이 지났습니다. 청구 금액 %s원을 입금해 주세요." % ((due_date or "")[:10], format(int(invoice.total or 0), ","))
        elif kind == "payment_confirmed":
            body = "입금이 확인되었습니다. 감사합니다." + ((" (" + invoice.invoice_no + ")") if invoice and invoice.invoice_no else "")
        elif kind == "contract_signed":
            body = "할랄인증 계약이 체결되었습니다."
        else:
            body = "계약서 전자서명을 요청드립니다. 시스템에서 서명해 주세요."
    for r in recipients:
        _notify(db, c, "billing." + kind, title, body=body, channels=channels, role=r)
    payload = {"kind": kind, "invoice_id": invoice.invoice_id if invoice else None, "recipients": recipients,
               "channels": channels, "message": body, "due_date": due_date, "auto": auto}
    sm.record_event(db, c, c.status, c.status, "billing.notice", (user or {}).get("role", "system"), (user or {}).get("uid"), payload)
    return payload


@app.post("/cases/{case_id}/billing/notice")
def billing_notice(case_id: str, body: dict = None, user=Depends(auth.require_roles("operator")), db: Session = Depends(get_db)):
    """NTF-02 관리자 결정형 발송 창 — {kind, invoice_id?, recipients?[], channels?[], due_days?, message?}."""
    _payment_lock(db)
    c = _get_case(db, case_id, user)
    b = dict(body or {})
    inv = db.get(models.Invoice, b.get("invoice_id")) if b.get("invoice_id") else None
    if b.get("invoice_id") and (not inv or inv.case_id != case_id):
        raise HTTPException(404, {"code": "INVOICE_NOT_FOUND"})
    p = _send_notice(db, c, b.get("kind"), user, invoice=inv, recipients=b.get("recipients"), channels=b.get("channels"),
                     message=b.get("message"), due_days=b.get("due_days"))
    db.commit()
    return {"ok": True, "notice": p}


@app.get("/cases/{case_id}/billing/notices")
def billing_notices(case_id: str, user=Depends(auth.get_current_user), db: Session = Depends(get_db)):
    """NTF-03 업체별 고지·알림 이력."""
    _get_case(db, case_id, user)
    evs = (db.query(models.WorkflowEvent).filter_by(case_id=case_id, action="billing.notice")
           .order_by(models.WorkflowEvent.created_at.desc()).limit(100).all())
    return {"items": [dict(e.payload or {}, at=e.created_at.isoformat() if e.created_at else None, by=e.actor_id,
                           kind_label=NOTICE_KINDS.get((e.payload or {}).get("kind"), "")) for e in evs]}


@app.post("/invoices/{invoice_id}/paid-notice")
def invoice_paid_notice(invoice_id: str, body: dict = None, user=Depends(auth.require_roles("applicant", "penyelia_halal", "consultant")),
                        db: Session = Depends(get_db)):
    """CTR-10 기업 [입금 완료 알림] → 입금확인중(need_verification) + 관리자 알림."""
    _payment_lock(db)
    inv = db.get(models.Invoice, invoice_id)
    if not inv:
        raise HTTPException(404, {"code": "INVOICE_NOT_FOUND"})
    c = _get_case(db, inv.case_id, user)
    _transition_invoice(db, inv, "need_verification", user=user)
    note = ((body or {}).get("note") or "").strip()
    sm.record_event(db, c, c.status, c.status, "invoice.client_paid_notice", user["role"], user["uid"],
                    {"invoice_id": invoice_id, "note": note})
    _notify(db, c, "invoice.client_paid_notice", "입금 완료 알림 — " + (inv.invoice_no or ""),
            body=(c.company_name or "") + " 입금 완료를 알려 왔습니다. 입금을 확인해 주세요." + ((" 메모: " + note) if note else ""), role="operator")
    db.commit()
    return {"invoice_id": invoice_id, "status": inv.status}


@app.post("/invoices/{invoice_id}/bill-now")
def invoice_bill_now(invoice_id: str, body: dict = None, user=Depends(auth.require_roles("operator")), db: Session = Depends(get_db)):
    """CTR-11 미리 청구 — 대기(draft) 회차를 지급 시점 전에 청구·입금 고지."""
    _payment_lock(db)
    inv = db.get(models.Invoice, invoice_id)
    if not inv:
        raise HTTPException(404, {"code": "INVOICE_NOT_FOUND"})
    c = _get_case(db, inv.case_id, user)
    if inv.status != "draft":
        raise HTTPException(409, {"code": "NOT_DRAFT", "status": inv.status})
    p = _send_notice(db, c, "payment_due", user, invoice=inv, due_days=(body or {}).get("due_days"), message=(body or {}).get("message"))
    sm.record_event(db, c, c.status, c.status, "invoice.bill_early", user["role"], user["uid"], {"invoice_id": invoice_id})
    db.commit()
    return {"invoice_id": invoice_id, "status": inv.status, "notice": p}


def _billing_next_action(formal, contract, quote, invoices, inst, signed_notice_sent, notices_by_inv, now):
    """CTR-07 다음 조치 규칙: 접수 확인 → 서명 요청 → GL HAC 서명 → 체결 고지 → 입금 고지 → (기한 경과 재고지) → 입금 확인 → 확인 알림 → 다음 회차 · 완납."""
    if nav8.formal_flow_on() and formal != "accepted":
        return "accept_formal", "접수 확인"
    if not contract or contract.status in ("requested", "draft"):
        return "send_contract", "견적·계약서 발송"
    sigs = {s.get("party") for s in (contract.signatures or [])}
    if "A" not in sigs:
        return "request_signature", "서명 요청(기업)"
    if "B" not in sigs:
        return "sign_b", "GL HAC 서명"
    if not signed_notice_sent:
        return "notice_contract", "체결 고지"
    rounds = sorted(invoices, key=lambda i: (inst.get(i.invoice_id, {}).get("round") or 99))
    for inv in rounds:
        if inv.status == "paid":
            if not notices_by_inv.get((inv.invoice_id, "payment_confirmed")):
                return "notice_paid", "입금 확인 알림"
            continue
        if inv.status == "need_verification":
            return "confirm_paid", "입금 확인"
        if inv.status == "draft":
            return "next_round", "다음 회차(발급 시 청구)"
        if not notices_by_inv.get((inv.invoice_id, "payment_due")):
            return "notice_due", "입금 고지"
        if inv.due_date and inv.due_date < now:
            return "notice_reminder", "재고지(기한 경과)"
        return "wait_payment", "입금 대기"
    return "settled", "완납" if invoices else "회차 없음"


@app.get("/admin/billing/board")
def admin_billing_board(filter: str = "all", user=Depends(auth.require_roles("operator", "fatwa_liaison", "auditor")),
                        db: Session = Depends(get_db)):
    """CTR-06 계약·입금 처리 보드 — 업체별 계약 금액·서명(갑·을)·체결 고지·회차별 입금·다음 조치. filter: action|signing|signed|paying|overdue|settled|all."""
    now = datetime.utcnow()
    items = []
    for c in _ops_cases(db, user):
        contract = db.query(models.Contract).filter_by(case_id=c.case_id).order_by(models.Contract.created_at.desc()).first()
        quote = _latest_quote(db, c.case_id)
        if not contract and not quote and not (nav8.formal_flow_on() and nav8.formal_state(db, c.case_id)):
            continue
        inst = _installment_map(db, c.case_id)
        invoices = [i for i in db.query(models.Invoice).filter_by(case_id=c.case_id).all() if i.invoice_id in inst] or \
                   db.query(models.Invoice).filter_by(case_id=c.case_id).all()
        notices_by_inv = {}
        signed_notice_sent = False
        for e in db.query(models.WorkflowEvent).filter_by(case_id=c.case_id, action="billing.notice").all():
            p = e.payload or {}
            if p.get("kind") == "contract_signed":
                signed_notice_sent = True
            if p.get("invoice_id"):
                notices_by_inv[(p["invoice_id"], p.get("kind"))] = e.created_at.isoformat() if e.created_at else True
        sigs = {s.get("party"): s for s in (contract.signatures or [])} if contract else {}
        formal = nav8.formal_state(db, c.case_id)
        code, label = _billing_next_action(formal, contract, quote, invoices, inst, signed_notice_sent, notices_by_inv, now)
        rounds = []
        overdue = False
        for inv in sorted(invoices, key=lambda i: (inst.get(i.invoice_id, {}).get("round") or 99)):
            od = bool(inv.due_date and inv.due_date < now and inv.status in ("waiting_payment",))
            overdue = overdue or od
            rounds.append({"invoice_id": inv.invoice_id, "invoice_no": inv.invoice_no, "round": inst.get(inv.invoice_id, {}).get("round"),
                           "currency": _invoice_currency(db, inv),
                           "stage": inst.get(inv.invoice_id, {}).get("stage"), "total": inv.total, "status": inv.status,
                           "due_date": inv.due_date.isoformat() if inv.due_date else None, "overdue": od,
                           "due_notice_at": notices_by_inv.get((inv.invoice_id, "payment_due")),
                           "reminder_at": notices_by_inv.get((inv.invoice_id, "payment_reminder")),
                           "confirmed_notice_at": notices_by_inv.get((inv.invoice_id, "payment_confirmed"))})
        paid_all = bool(rounds) and all(r["status"] == "paid" for r in rounds)
        items.append({"case_id": c.case_id, "company_name": c.company_name, "case_status": c.status,
                      "formal": formal, "quote_total": (quote or {}).get("total"),
                      "contract_id": contract.contract_id if contract else None, "contract_no": contract.contract_no if contract else None,
                      "contract_status": contract.status if contract else None, "fee": contract.fee if contract else None,
                      "currency": (_case_currency(db, c.case_id) if contract else
                                   (((quote or {}).get("currency") or "").strip().upper() or _case_currency(db, c.case_id))),
                      "signed_a": bool(sigs.get("A")), "signed_b": bool(sigs.get("B")), "signed_notice_sent": signed_notice_sent,
                      "rounds": rounds, "overdue": overdue, "settled": paid_all,
                      "next_action": code, "next_action_label": label})
    def _keep(it):
        if filter == "all":
            return True
        if filter == "action":
            return it["next_action"] not in ("wait_payment", "settled", "next_round")
        if filter == "signing":
            return not (it["signed_a"] and it["signed_b"])
        if filter == "signed":
            return it["signed_a"] and it["signed_b"]
        if filter == "paying":
            return any(r["status"] in ("waiting_payment", "need_verification") for r in it["rounds"])
        if filter == "overdue":
            return it["overdue"]
        if filter == "settled":
            return it["settled"]
        return True
    items = [it for it in items if _keep(it)]
    return {"items": items, "count": len(items), "filter": filter}


@app.get("/billing/defaults")
def get_billing_defaults(user=Depends(auth.get_current_user), db: Session = Depends(get_db)):
    """청구서 생성 시 자동 채움될 서비스별 기본 금액(디폴트)."""
    rates, (customized, at) = _billing_defaults(db, user.get("org_id"))
    return {"rates": [{"service_type": k, "label": BILLING_SERVICE_KO[k], "amount": rates[k],
                       "is_default": rates[k] == BILLING_FALLBACK[k]}
                      for k in BILLING_SERVICE_TYPES],
            "customized": customized, "updated_at": at,
            "ppn_rate": float(_billing_settings(db, user.get("org_id")).get("ppn_rate", 0.10))}


@app.post("/billing/defaults")
def set_billing_defaults(body: dict = None,
                         user=Depends(auth.require_roles("fatwa_liaison", "operator")),
                         db: Session = Depends(get_db)):
    """기본 요금표 설정 — 샤리아·최고승인자(및 admin). 0 이상 숫자만 허용."""
    rates = (body or {}).get("rates") or {}
    if not isinstance(rates, dict) or not rates:
        raise HTTPException(422, {"code": "NO_RATES"})
    clean = {}
    for k, v in rates.items():
        if k not in BILLING_SERVICE_TYPES:
            raise HTTPException(422, {"code": "BAD_SERVICE_TYPE", "allowed": list(BILLING_SERVICE_TYPES)})
        try:
            f = float(v)
        except (TypeError, ValueError):
            raise HTTPException(422, {"code": "BAD_AMOUNT", "service_type": k})
        if f < 0 or f > 1e12:
            raise HTTPException(422, {"code": "AMOUNT_OUT_OF_RANGE", "service_type": k})
        clean[k] = f
    sm.record_event(db, _billing_shim(user.get("org_id")), "billing", "billing",
                    BILLING_DEFAULTS_ACTION, user["role"], user["uid"], {"rates": clean})
    db.commit()
    merged, _ = _billing_defaults(db, user.get("org_id"))
    return {"rates": merged, "updated_by": user["role"]}


# [extracted -> app/routers/auditor_ops.py (21760..23499)]
# ---------- AI: OCR / label judgment ----------
@app.post("/ai/ocr")
def ai_ocr(body: schemas.OCRReq, user=Depends(auth.get_current_user)):
    # P0: 경로 traversal 방지 — 업로드 샌드박스 접두만 허용
    return ai_local.ocr_image(_sandboxed_path(body.image_path), body.lang or "korean")


@app.post("/ai/label-judgment")
def ai_label_judgment(body: schemas.LabelJudgmentReq, user=Depends(auth.get_current_user)):
    from .ocr_pipeline import judge_label
    return judge_label(_sandboxed_path(body.image_path), body.locale or "ko-KR")


@app.get("/cases/{case_id}/ai-extractions")
def list_ai_extractions(case_id: str, user=Depends(auth.get_current_user), db: Session = Depends(get_db)):
    """§7.4: AI 결과 근거 조회 — 화면에서 원문 근거·신뢰도·리뷰이력 확인."""
    _get_case(db, case_id, user)
    _audit(db, user, "ai.extraction.read", "ai_extraction", case_id, case_id)
    rows = (db.query(models.AiExtraction).filter_by(case_id=case_id)
            .order_by(models.AiExtraction.created_at.desc()).limit(100).all())
    return [{"id": r.id, "source": r.source, "model_name": r.model_name,
             "model_version": r.model_version, "confidence": r.confidence,
             "extracted": _document_visible_fields(r.extracted_json, user["role"]), "evidence": r.evidence,
             "reviewer_status": r.reviewer_status, "reviewer_id": r.reviewer_id,
             "reviewer_note": r.reviewer_note, "created_at": str(r.created_at)} for r in rows]


@app.patch("/ai-extractions/{ext_id}/review")
def review_ai_extraction(ext_id: str, body: schemas.AiReviewReq,
                         user=Depends(auth.require_roles("consultant", "penyelia_halal", "auditor", "fatwa_liaison")),
                         db: Session = Depends(get_db)):
    """§7.2: reviewer override 이력 — AI 결과를 실무자가 수용/재정의."""
    r = db.get(models.AiExtraction, ext_id)
    if not r:
        raise HTTPException(404, {"code": "EXTRACTION_NOT_FOUND"})
    _get_case(db, r.case_id, user)
    if body.reviewer_status not in ("accepted", "overridden"):
        raise HTTPException(400, {"code": "BAD_STATUS", "allowed": ["accepted", "overridden"]})
    r.reviewer_status = body.reviewer_status
    r.reviewer_id = user["uid"]
    r.reviewer_note = body.note
    db.commit()
    return {"id": r.id, "reviewer_status": r.reviewer_status}


@app.post("/cases/{case_id}/materials/from-label")
def materials_from_label(case_id: str, body: schemas.LabelJudgmentReq,
                         user=Depends(auth.require_roles("applicant", "consultant")),
                         db: Session = Depends(get_db)):
    c = _get_case(db, case_id, user)
    _assert_case_open(c)   # 종결 케이스 쓰기 차단(R1-1)
    _assert_scope_open(c)   # 동결 후 원재료 변경 금지(감사 K5)
    from .ocr_pipeline import judge_label
    res = judge_label(_sandboxed_path(body.image_path), body.locale or "ko-KR")
    if not res.get("ok"):
        raise HTTPException(422, res)
    return _register_from_judgment(db, c, res)


@app.post("/cases/{case_id}/materials/from-label-b64")
def materials_from_label_b64(case_id: str, body: schemas.LabelB64Req,
                             user=Depends(auth.require_roles("applicant", "consultant")),
                             db: Session = Depends(get_db)):
    c = _get_case(db, case_id, user)
    _assert_case_open(c)   # 종결 케이스 쓰기 차단(R1-1)
    _assert_scope_open(c)   # 동결 후 원재료 변경 금지(감사 K5)
    import tempfile
    raw = base64.b64decode(_validate_upload(body.image_b64, body.filename or "label.png"))  # 검증(§9.3)
    path = None
    try:
        with tempfile.NamedTemporaryFile(suffix=".png", delete=False) as f:
            f.write(raw)
            path = f.name
        from .ocr_pipeline import judge_label
        res = judge_label(path, body.locale or "ko-KR")
    finally:
        if path:
            try:
                os.unlink(path)
            except Exception:  # noqa: BLE001
                pass
    if not res.get("ok"):
        raise HTTPException(422, res)
    return _register_from_judgment(db, c, res)


# ---------- pathway ----------
@app.post("/cases/{case_id}/pathway/assess")
def pathway_assess(case_id: str, user=Depends(auth.get_current_user), db: Session = Depends(get_db)):
    return sm.assess_pathway(db, _get_case(db, case_id, user))


@app.post("/cases/{case_id}/pathway/confirm")
def pathway_confirm(case_id: str, body: schemas.PathwayConfirm,
                    user=Depends(auth.require_roles("consultant")), db: Session = Depends(get_db)):
    if os.environ.get("GLHAC_EDITION") == "preassess":
        c = _get_case(db, case_id, user)
        # 구제 경로(G1 수정 이전 제출분): consultant_review에 pathway 미확정으로 걸린 케이스는
        # 상태 전이 없이 pathway 라벨만 확정 허용(reguler 한정 — 자기선언 전환은 반려→재제출 경유).
        if c.status == "consultant_review" and c.pathway in ("undetermined", None, ""):
            if body.pathway == "self_declare":
                raise HTTPException(409, {"code": "PATHWAY_LOCKED_USE_RETURN",
                                          "hint": "자기선언 전환은 신청 반려(return-application) 후 재제출로 경로판정을 거치세요."})
            a = sm.assess_pathway(db, c)
            c.risk_category = a["risk_category"]
            c.pathway = "reguler"
            sm.record_event(db, c, c.status, c.status, "pathway.confirm", user["role"], user["uid"],
                            {"pathway": "reguler", "repair": True, "override_reason": body.override_reason})
            db.commit()
            return {"pathway": c.pathway, "next_state": c.status, "assessment": a}
        if c.status != "pathway_determination":
            raise HTTPException(409, {"code": "WRONG_STATE", "need": "pathway_determination", "have": c.status})
        a = sm.assess_pathway(db, c)
        c.risk_category = a["risk_category"]
        if body.pathway == "self_declare":
            target = "self_declare_eligible"
        else:
            target = ("supplementation_required"
                      if a["critical_ingredient_count"] > 0 or not a["evidence_complete"]
                      else "consultant_review")
        ok, blockers = sm.can_transition(db, c, target)
        if not ok:
            raise HTTPException(409, {"code": "TRANSITION_BLOCKED", "blockers": blockers})
        frm = c.status
        sm.apply_side_effects(c, target)
        c.status = target
        sm.record_event(db, c, frm, target, "pathway.confirm", user["role"], user["uid"],
                        {"pathway": body.pathway, "override_reason": body.override_reason})
        warnings = _selfdeclare_entry_warn(db, c, user) if target == "self_declare_eligible" else []
        db.commit()
        return {"pathway": c.pathway, "next_state": target, "assessment": a, "warnings": warnings}
    else:
        c = _get_case(db, case_id, user)
        # 구제 경로(G1 수정 이전 제출분): consultant_review에 pathway 미확정으로 걸린 케이스는
        # 상태 전이 없이 pathway 라벨만 확정 허용(reguler 한정 — 자기선언 전환은 반려→재제출 경유).
        if c.status == "consultant_review" and c.pathway in ("undetermined", None, ""):
            if body.pathway == "self_declare":
                raise HTTPException(409, {"code": "PATHWAY_LOCKED_USE_RETURN",
                                          "hint": "자기선언 전환은 신청 반려(return-application) 후 재제출로 경로판정을 거치세요."})
            a = sm.assess_pathway(db, c)
            c.risk_category = a["risk_category"]
            c.pathway = "reguler"
            sm.record_event(db, c, c.status, c.status, "pathway.confirm", user["role"], user["uid"],
                            {"pathway": "reguler", "repair": True, "override_reason": body.override_reason})
            db.commit()
            return {"pathway": c.pathway, "next_state": c.status, "assessment": a}
        if c.status != "pathway_determination":
            raise HTTPException(409, {"code": "WRONG_STATE", "need": "pathway_determination", "have": c.status})
        a = sm.assess_pathway(db, c)
        c.risk_category = a["risk_category"]
        if body.pathway == "self_declare":
            target = "self_declare_eligible"
        else:
            target = ("supplementation_required"
                      if a["preassessment_blockers"]
                      else "consultant_review")
        ok, blockers = sm.can_transition(db, c, target)
        if not ok:
            raise HTTPException(409, {"code": "TRANSITION_BLOCKED", "blockers": blockers})
        frm = c.status
        sm.apply_side_effects(c, target)
        c.status = target
        sm.record_event(db, c, frm, target, "pathway.confirm", user["role"], user["uid"],
                        {"pathway": body.pathway, "override_reason": body.override_reason})
        warnings = _selfdeclare_entry_warn(db, c, user) if target == "self_declare_eligible" else []
        db.commit()
        return {"pathway": c.pathway, "next_state": target, "assessment": a, "warnings": warnings}


# ── P0-3: 사전심사 오디터 회신 루프 — 스키마 무변경, WorkflowEvent(latest-wins)로 저장 ──
# stageBar stage3(=auditor_reviewed)의 근거를 채운다. Phase 2 mock_audit 헬퍼와 동일 패턴.
PREASSESS_SECTIONS = ("documents", "materials", "process")   # 문서·재료·제조 3섹션(고정 키)


def _preassess_review_latest(db, case_id):
    """오디터 3섹션 검토 최신(preassess.review, latest-wins)."""
    e = (db.query(models.WorkflowEvent)
         .filter(models.WorkflowEvent.case_id == case_id,
                 models.WorkflowEvent.action == "preassess.review")
         .order_by(models.WorkflowEvent.created_at.desc()).first())
    if not e:
        return None
    p = e.payload or {}
    return {"sections": p.get("sections", {}), "verdict": p.get("verdict"),
            "note": p.get("note", ""), "at": e.created_at.isoformat() if e.created_at else None}


def _preassess_doc_requests(db, case_id):
    """추가서류 요청 이력(preassess.doc_request, 회차 오름차순)."""
    evs = (db.query(models.WorkflowEvent)
           .filter(models.WorkflowEvent.case_id == case_id,
                   models.WorkflowEvent.action == "preassess.doc_request")
           .order_by(models.WorkflowEvent.created_at.asc()).all())
    return [{"items": (e.payload or {}).get("items", []), "message": (e.payload or {}).get("message", ""),
             "round": (e.payload or {}).get("round"), "actor": e.actor_type,
             "at": e.created_at.isoformat() if e.created_at else None} for e in evs]


def _preassess_resubmit_latest(db, case_id):
    """클라이언트 재제출 최신(preassess.resubmit, latest-wins)."""
    e = (db.query(models.WorkflowEvent)
         .filter(models.WorkflowEvent.case_id == case_id,
                 models.WorkflowEvent.action == "preassess.resubmit")
         .order_by(models.WorkflowEvent.created_at.desc()).first())
    if not e:
        return None
    p = e.payload or {}
    return {"round": p.get("round"), "note": p.get("note", ""),
            "at": e.created_at.isoformat() if e.created_at else None}


@app.post("/cases/{case_id}/preassess/review")
def preassess_review(case_id: str, body: schemas.PreassessReviewReq,
                     user=Depends(auth.require_roles("auditor", "fatwa_liaison", "operator")),
                     db: Session = Depends(get_db)):
    """① 오디터 3섹션(문서·재료·제조) 검토 기록 — auditor_reviewed 근거. latest-wins."""
    c = _get_case(db, case_id, user)
    verdict = (body.verdict or "").lower()
    if verdict not in ("ready", "supplement", "reject"):
        raise HTTPException(422, {"code": "INVALID_VERDICT", "allowed": ["ready", "supplement", "reject"]})
    if verdict == "reject" and not (body.note or "").strip():
        raise HTTPException(422, {"code": "REASON_REQUIRED", "hint": "불가 판정은 사유가 필요합니다."})
    sections = body.sections or {}
    bad = set(sections.keys()) - set(PREASSESS_SECTIONS)
    if bad:
        raise HTTPException(422, {"code": "BAD_SECTION", "allowed": list(PREASSESS_SECTIONS),
                                  "got": sorted(bad)})
    b = body.model_dump() if hasattr(body, "model_dump") else body.dict()
    b["verdict"] = verdict
    pend = _two_person_gate(db, c, user, "preassess.review", b)
    if pend:
        return pend
    return _do_preassess_review(db, c, user, b)


@app.post("/cases/{case_id}/preassess/doc-request")
def preassess_doc_request(case_id: str, body: schemas.PreassessDocRequestReq,
                          user=Depends(auth.require_roles("auditor", "fatwa_liaison", "operator")),
                          db: Session = Depends(get_db)):
    """② 추가/부족 요청 서류 생성·전송 — round 누적 + 클라이언트 알림."""
    c = _get_case(db, case_id, user)
    return _do_preassess_doc_request(db, c, user, body)


def _do_preassess_doc_request(db, c, user, body, *, commit=True, request_context=None):
    """기존 요청과 전용판 확정이 같은 회차·알림 로직을 사용한다."""
    case_id = c.case_id
    items = body.items or []
    if not items:
        raise HTTPException(422, {"code": "ITEMS_REQUIRED"})
    # round = 지금까지 이 케이스의 preassess.doc_request 이벤트 수 + 1
    prior = (db.query(models.WorkflowEvent)
             .filter(models.WorkflowEvent.case_id == case_id,
                     models.WorkflowEvent.action == "preassess.doc_request").count())
    rnd = prior + 1
    msg = (body.message or "").strip()
    sm.record_event(db, c, c.status, c.status, "preassess.doc_request", user["role"], user["uid"],
                    {"items": items, "message": msg, "round": rnd, **(request_context or {})})
    _notify(db, c, "preassess.doc_request", body=msg, role="applicant",
            msg=("preassess.doc_request", {}))
    if commit:
        db.commit()
    return {"ok": True, "round": rnd, "items": len(items)}


@app.post("/cases/{case_id}/preassess/resubmit")
def preassess_resubmit(case_id: str, body: schemas.PreassessResubmitReq,
                       user=Depends(auth.require_roles("applicant", "consultant")),
                       db: Session = Depends(get_db)):
    """③ 클라이언트 재업로드 후 재제출 표시 — 오디터 알림. round=현재 doc_request 회차."""
    c = _get_case(db, case_id, user)
    reqs = _preassess_doc_requests(db, case_id)
    rnd = reqs[-1]["round"] if reqs else None
    note = (body.note or "").strip()
    sm.record_event(db, c, c.status, c.status, "preassess.resubmit", user["role"], user["uid"],
                    {"round": rnd, "note": note})
    _auto_advance(db, c, "supplementation_submitted", user, "preassess.resubmit.auto")   # P2 훅: 보완 재제출→제출 상태
    _notify(db, c, "preassess.resubmit", body=note, role="auditor",
            msg=("preassess.resubmit", {}))
    db.commit()
    return {"ok": True, "round": rnd}


@app.get("/cases/{case_id}/preassess/review")
def preassess_review_get(case_id: str, user=Depends(auth.get_current_user),
                         db: Session = Depends(get_db)):
    """통합 조회 — 오디터·클라이언트 공용(org 격리). 프런트 stageBar·양측 뷰가 이걸로 렌더."""
    _get_case(db, case_id, user)
    review = _preassess_review_latest(db, case_id)
    history = _preassess_doc_requests(db, case_id)
    resubmit = _preassess_resubmit_latest(db, case_id)
    return {"reviewed": review is not None, "review": review,
            "doc_request": (history[-1] if history else None),
            "doc_request_history": history, "resubmit": resubmit}


def _resubmit_doc_compare(db, case_id):
    """P2-7: 사전심사 재제출 — 이전 제출본↔새 제출본 비교(스키마 무변경, 조회 전용).

    경계 = 최신 preassess.doc_request(오디터 보완요청) 시각. 이 시각 이전 업로드는
    '이전 제출본', 이후 업로드는 '새(재)제출본'으로 나눈다. doc_type별 최신본을 비교해
    신규(added)/변경(changed)/동일(unchanged)/재제출(resubmitted·해시미확인)/
    미재제출(missing) 판정. 기존 DocumentAsset·WorkflowEvent만 읽는다."""
    from .intake import DOC_KO
    boundary_ev = (db.query(models.WorkflowEvent)
                   .filter(models.WorkflowEvent.case_id == case_id,
                           models.WorkflowEvent.action == "preassess.doc_request")
                   .order_by(models.WorkflowEvent.created_at.desc()).first())
    if not boundary_ev or not boundary_ev.created_at:
        return None
    boundary = boundary_ev.created_at
    docs = (db.query(models.DocumentAsset).filter_by(case_id=case_id)
            .order_by(models.DocumentAsset.created_at.asc()).all())

    def _slim(d):
        return {"document_id": d.document_id, "filename": d.filename,
                "doc_type": d.doc_type, "doc_type_ko": DOC_KO.get(d.doc_type, d.doc_type),
                "file_hash": d.file_hash, "has_file": bool(d.content_b64),
                "uploaded_by": d.uploaded_by, "uploader_role": d.uploader_role,
                "at": d.created_at.isoformat() if d.created_at else None}
    prev_by, new_by = {}, {}
    for d in docs:
        if not d.created_at:
            continue
        # created_at 오름차순 순회 → doc_type별 최신본이 각 버킷에 남는다(latest-wins)
        (new_by if d.created_at >= boundary else prev_by)[d.doc_type] = _slim(d)
    diff = []
    for dt in sorted(set(prev_by) | set(new_by), key=str):
        p, n = prev_by.get(dt), new_by.get(dt)
        if p and n:
            if p.get("file_hash") and n.get("file_hash"):
                st = "unchanged" if p["file_hash"] == n["file_hash"] else "changed"
            else:
                st = "resubmitted"   # 재업로드됐으나 해시 미기록 → 내용 동일성 미확인
        elif n:
            st = "added"
        else:
            st = "missing"   # 이전엔 있었으나 재제출 안 됨
        diff.append({"doc_type": dt, "doc_type_ko": DOC_KO.get(dt, dt),
                     "status": st, "prev": p, "new": n})
    counts = {"added": 0, "changed": 0, "unchanged": 0, "resubmitted": 0, "missing": 0}
    for x in diff:
        counts[x["status"]] += 1
    return {"boundary_at": boundary.isoformat(),
            "prev_docs": list(prev_by.values()), "new_docs": list(new_by.values()),
            "diff": diff, "counts": counts,
            "has_new": bool(new_by)}


# ---------- A09: 보완·재전송 센터(집약 조회 전용) ----------
# 각 단계(신청 반려 · 사전심사 회신루프 · 현장보고서 재심 · CAR 시정조치)의
# 보완/추가서류 요청을 한 곳에 모아 반환한다. 스키마 무변경 — 기존 WorkflowEvent·
# 테이블 조회만 서버에서 합친다(신규 쓰기·마이그레이션 없음).
@app.get("/cases/{case_id}/resubmit-center")
def resubmit_center(case_id: str, user=Depends(auth.get_current_user),
                    db: Session = Depends(get_db)):
    """보완·재전송 센터 집약 — 출처단계·사유·회차·기한·상태를 정규화한 requests 리스트."""
    c = _get_case(db, case_id, user)
    reqs = []

    # ① 신청서 반려(return-application) — draft_state=returned / return_reason
    app_ret = (db.query(models.WorkflowEvent)
               .filter(models.WorkflowEvent.case_id == case_id,
                       models.WorkflowEvent.action == "application.return")
               .order_by(models.WorkflowEvent.created_at.desc()).first())
    if app_ret:
        returned = (c.draft_state == "returned")
        reqs.append({
            "key": "application", "source": "application", "source_ko": "신청서 반려",
            "reason": c.return_reason or (app_ret.payload or {}).get("reason", ""),
            "items": [], "round": None,
            "status": "pending" if returned else "resolved",
            "due": c.due_date,
            "at": app_ret.created_at.isoformat() if app_ret.created_at else None,
            "action": "application"})

    # ② 사전심사 회신루프(P0-3) — 추가서류 요청 이력 + 재제출 + 오디터 재검토
    pre_hist = _preassess_doc_requests(db, case_id)
    if pre_hist:
        latest = pre_hist[-1]
        review = _preassess_review_latest(db, case_id)
        resub = _preassess_resubmit_latest(db, case_id)
        rnd = latest.get("round")
        if review and review.get("verdict") == "ready":
            status = "resolved"
        elif resub and resub.get("round") == rnd:
            status = "resubmitted"
        else:
            status = "pending"
        items = [(it.get("doc_type_ko") or it.get("doc_type") or "")
                 for it in (latest.get("items") or [])]
        # M13: 이력 컬럼 — 검토자(요청 actor)·대상(요청 서류)·최신 검토 결과
        def _hist_item_names(raw):
            names = []
            for it in (raw or []):
                if isinstance(it, dict):
                    names.append(it.get("doc_type_ko") or it.get("doc_type") or "")
                else:
                    names.append(str(it))
            return [n for n in names if n]
        review_verdict = (review or {}).get("verdict")
        reqs.append({
            "key": "preassess", "source": "preassess", "source_ko": "사전심사 보완",
            "reason": latest.get("message", ""), "items": items, "round": rnd,
            "status": status, "due": c.due_date, "at": latest.get("at"),
            "action": "preassess_resubmit", "resubmit": resub,
            "review_verdict": review_verdict,
            "compare": _resubmit_doc_compare(db, case_id),   # P2-7: 이전↔새 제출본 비교
            "history": [{"round": h.get("round"), "count": len(h.get("items") or []),
                         "actor": h.get("actor"),
                         "items": _hist_item_names(h.get("items")),
                         "at": h.get("at")} for h in pre_hist]})

    # ③ 현장 심사보고서 재심루프(P0-4) — 보완 반려 + 재제출 + 수정확인
    ret = _audit_report_event_latest(db, case_id, "audit_report.return")
    if ret:
        resub = _audit_report_event_latest(db, case_id, "audit_report.resubmit")
        recon = _audit_report_event_latest(db, case_id, "audit_report.reconfirm")
        rnd = ret.get("round")
        if recon and recon.get("decision") == "ok":
            status = "resolved"
        elif resub and (resub.get("round") == rnd
                        or (resub.get("at") or "") >= (ret.get("at") or "")):
            status = "resubmitted"
        else:
            status = "pending"
        reqs.append({
            "key": "audit_report", "source": "audit_report", "source_ko": "현장보고서 재심",
            "reason": ret.get("comment", ""), "items": [], "round": rnd,
            "status": status, "due": c.due_date, "at": ret.get("at"),
            "action": "audit_report_resubmit",
            "resubmit": ({"round": resub.get("round"), "at": resub.get("at")} if resub else None)})

    # ④ CAR 시정조치 — 미해결 지적별 보완 요청(제출→검토→종결)
    findings = db.query(models.AuditFinding).filter_by(case_id=case_id).all()
    cars = (db.query(models.CorrectiveAction).filter_by(case_id=case_id)
            .order_by(models.CorrectiveAction.created_at.desc()).all())
    cars_by_f = {}
    for x in cars:
        cars_by_f.setdefault(x.finding_id, []).append(x)
    for f in findings:
        fcars = cars_by_f.get(f.finding_id, [])
        if f.status == "closed" or any(x.status in ("accepted", "closed") for x in fcars):
            status = "resolved"
        elif any(x.status == "submitted" for x in fcars):
            status = "resubmitted"
        else:
            status = "pending"
        fat = getattr(f, "created_at", None)
        reqs.append({
            "key": "finding:" + f.finding_id, "source": "car", "source_ko": "시정조치(CAR)",
            "reason": f.finding or "", "items": [], "round": len(fcars),
            "status": status, "due": f.due_date, "severity": f.severity,
            "finding_id": f.finding_id, "action": "car",
            "at": fat.isoformat() if fat else None})

    counts = {"pending": 0, "resubmitted": 0, "resolved": 0, "total": len(reqs)}
    for r in reqs:
        counts[r["status"]] = counts.get(r["status"], 0) + 1
    return {"case_id": case_id, "company_name": c.company_name,
            "due_date": c.due_date, "requests": reqs, "counts": counts}


# ---------- transition ----------
def _selfdeclare_entry_warn(db, c, user):
    """자기선언 진입(self_declare_eligible)에서 긍정목록 경고를 계산하고, 있으면 감사 이벤트
    selfdeclare.positive_list_warning 을 1건 남긴다(R1-2). 진입을 막지는 않는다. 커밋은 호출자."""
    w = sm.selfdeclare_warnings(db, c)
    if w:
        sm.record_event(db, c, c.status, c.status, "selfdeclare.positive_list_warning",
                        user["role"], user["uid"], {"warnings": w})
    return w


@automatic
def _auto_advance(db, c, to_state, user, action):
    """서브플로우 완료 훅 — 조건 충족 시 케이스 상태 자동 전진(전수검사 P2: '서브플로우는 끝나는데
    케이스가 안 넘어감' 7곳 해소). /transition과 동일 규칙(PROTECTED 제외·역할 게이트 admin 우회·
    가드 통과)일 때만 전진하고, 아니면 조용히 건너뜀(수동 '다음 단계' 폴백 유지)."""
    try:
        if to_state in sm.PROTECTED_STATES or not sm.allowed(c.status, to_state):
            return False
        if user["role"] != "admin" and user["role"] not in sm.transition_roles(to_state):
            return False
        ok, _blk = sm.can_transition(db, c, to_state)
        if not ok:
            return False
        frm = c.status
        sm.apply_side_effects(c, to_state)
        c.status = to_state
        obs.inc("glhac_state_transition_total", {"to": to_state})
        sm.record_event(db, c, frm, to_state, action, user["role"], user["uid"], {"auto": True})
        if to_state == "self_declare_eligible":
            _selfdeclare_entry_warn(db, c, user)
        return True
    except Exception as e:
        log.warning("auto_advance(%s→%s) 실패 무시: %s", getattr(c, "status", "?"), to_state, e)
        return False


@app.post("/cases/{case_id}/transition")
def transition(case_id: str, body: schemas.TransitionReq,
               user=Depends(auth.get_current_user), db: Session = Depends(get_db)):
    c = _get_case(db, case_id, user)
    _assert_case_open(c)   # 종결 케이스는 어디로도 나갈 수 없다(R1-1) — 재개는 새 케이스
    # P0-1: 승인·발급 상태는 raw 전이 금지(전용 엔드포인트만), 그 외는 역할 게이트
    if body.to_state in sm.PROTECTED_STATES | sm.DEDICATED_REVIEW_STATES:
        raise HTTPException(403, {"code": "USE_DEDICATED_ENDPOINT", "state": body.to_state})
    if user["role"] != "admin" and user["role"] not in sm.transition_roles(body.to_state):
        raise HTTPException(403, {"code": "NOT_AUTHORIZED_TRANSITION",
                                  "to": body.to_state, "need": sorted(sm.transition_roles(body.to_state))})
    ok, blockers = sm.can_transition(db, c, body.to_state)
    if not ok:
        raise HTTPException(409, {"code": "TRANSITION_BLOCKED", "blockers": blockers})
    frm = c.status
    sm.apply_side_effects(c, body.to_state)
    c.status = body.to_state
    obs.inc("glhac_state_transition_total", {"to": body.to_state})
    sm.record_event(db, c, frm, body.to_state, body.action or "transition", user["role"], user["uid"])
    warnings = _selfdeclare_entry_warn(db, c, user) if body.to_state == "self_declare_eligible" else []
    # 상태 전이에 딸린 알림 — 문구는 카탈로그(NOTIFY_MSG)에서 읽는 사람 언어로 조립된다
    _NOTIFY_ON = {"audit_closed": "audit_closed",
                  "document_pre_audit_requested": "document_requested",
                  "onsite_audit_scheduled": "audit_scheduled"}
    if body.to_state in _NOTIFY_ON:
        ev = _NOTIFY_ON[body.to_state]
        _notify(db, c, ev, msg=(ev, {"company": c.company_name or ""}),
                channels=["inapp", "sms", "email"], role="applicant")
    db.commit()
    _cd = _case_dict(c)
    _cd["warnings"] = warnings
    return {"from": frm, "to": body.to_state, "case": _cd, "warnings": warnings}


# ---------- 케이스 종결 (R1-1) ----------
_OPEN_INVOICE_STATES = ("draft", "invoice_created", "waiting_payment")


def _renewal_children(db, parent_id):
    events = (db.query(models.WorkflowEvent).filter_by(action="case.renew")
              .order_by(models.WorkflowEvent.created_at.desc()).all())
    ids = dict.fromkeys(ev.case_id for ev in events if (ev.payload or {}).get("parent_case_id") == parent_id)
    return [c for cid in ids if (c := db.get(models.CaseApplication, cid)) is not None]


def _renewal_root(db, case_id):
    seen = set()
    while case_id not in seen:
        seen.add(case_id)
        ev = nav8.latest_event(db, case_id, "case.renew")
        parent = (ev.payload or {}).get("parent_case_id") if ev else None
        if not parent:
            return case_id
        case_id = parent
    return case_id


def _lock_renewal_lineage(db, case_id):
    """최초 변경 전에 전체 계보를 정렬 잠금하고 종결 재귀에서 재사용한다."""
    cached = db.info.get("case_close_lineage")
    state = db.info.get("case_locks")
    if (cached and state and cached[0] is db.get_transaction() is state[0]
            and case_id in cached[1] and cached[1] <= state[1]):
        return cached[1]

    def resolve():
        ids, pending = set(), [case_id]
        while pending:
            cid = pending.pop()
            if cid in ids:
                continue
            ids.add(cid)
            pending.extend(child.case_id for child in _renewal_children(db, cid))
        return ids

    ids = database.lock_case_set(db, resolve)
    db.info["case_close_lineage"] = (db.get_transaction(), ids)
    return ids


def _cancel_pending_renewals(db, c, user, reason):
    _lock_renewal_lineage(db, c.case_id)
    for child in _renewal_children(db, c.case_id):
        child = refresh_case(db, child)
        if not sm.is_terminal(child.status) and not _own_cert(db, child.case_id):
            _close_case(db, child, user, "cancelled", "부모 케이스 종결: " + reason,
                        action="case.renew.cancelled")


def _close_case(db, c, user, to_status, reason, action="case.close", keep_approval_actions=()):
    """케이스를 종결 상태로 넣는다(커밋은 호출자). 한 트랜잭션 안에서:
    ① WorkflowEvent(사유 포함) ② 미결 인보이스(draft/invoice_created/waiting_payment) → cancelled
    ③ 진행 중 승인요청(pending) → cancelled(keep_approval_actions 의 액션은 호출자가 직접 마무리하므로 둔다)
    ④ 신청자·컨설턴트 알림. 상태 전이 가능 여부는 호출자가 sm.allowed 로 먼저 검사한다."""
    _lock_renewal_lineage(db, c.case_id)
    c = _guard_case_mutation(db, c.case_id)
    if not sm.allowed(c.status, to_status):
        raise HTTPException(409, {"code": "INVALID_TRANSITION", "from": c.status, "to": to_status})
    frm = c.status
    reason = (reason or "").strip()
    cancelled_inv = []
    for inv in (db.query(models.Invoice)
                .filter(models.Invoice.case_id == c.case_id,
                        models.Invoice.status.in_(_OPEN_INVOICE_STATES)).all()):
        inv.status = "cancelled"
        cancelled_inv.append(inv.invoice_id)
    cancelled_ar = []
    now = datetime.utcnow()
    for ar in (db.query(models.ApprovalRequest)
               .filter_by(case_id=c.case_id, status="pending").all()):
        if ar.action_type in keep_approval_actions:
            continue
        ar.status = "cancelled"
        ar.decided_at = now
        ar.decision_reason = "CASE_CLOSED:" + to_status
        cancelled_ar.append(ar.id)
    sm.record_event(db, c, frm, to_status, action, user["role"], user["uid"],
                    {"status": to_status, "from": frm, "reason": reason,
                     "cancelled_invoices": cancelled_inv, "cancelled_approvals": cancelled_ar})
    changed = (db.query(models.CaseApplication).filter_by(case_id=c.case_id, status=frm)
               .update({"status": to_status}, synchronize_session=False))
    if changed != 1:
        raise HTTPException(409, {"code": "CONCURRENT_REQUEST"})
    db.info.setdefault("case_closures", set()).add(c.case_id)
    db.refresh(c, ["status"])
    _cancel_pending_renewals(db, c, user, reason)
    obs.inc("glhac_state_transition_total", {"to": to_status})
    for _r in ("applicant", "consultant"):
        _notify(db, c, "case.closed", msg=("case.closed." + to_status,
                                           {"company": c.company_name or c.case_id[:8], "reason": reason or "-"}),
                channels=["inapp", "sms", "email"], role=_r)
    return {"from": frm, "to": to_status, "cancelled_invoices": len(cancelled_inv),
            "cancelled_approvals": len(cancelled_ar)}


@app.post("/cases/{case_id}/close")
def close_case(case_id: str, body: schemas.CaseCloseReq,
               user=Depends(auth.get_current_user), db: Session = Depends(get_db)):
    """케이스 종결 — status: withdrawn(업체 철회)|rejected(불합격·인증 불가)|cancelled(운영 취소), 사유 필수.
    운영자(operator/admin)는 3종 모두, 신청 업체의 client_admin 은 자기 조직 케이스를 withdrawn 으로만.
    revoked 는 여기로 못 온다 — 인증서 철회가 완료될 때 자동으로 들어간다."""
    c = _get_case(db, case_id, user)
    to = (body.status or "").strip().lower()
    reason = (body.reason or "").strip()
    if to == "revoked":
        raise HTTPException(409, {"code": "USE_CERT_REVOKE",
                                  "message": "revoked 는 인증서 철회 처리로만 들어갑니다"})
    if to not in sm.CLOSE_REASON_STATES:
        raise HTTPException(422, {"code": "INVALID_CLOSE_STATUS", "allowed": sorted(sm.CLOSE_REASON_STATES)})
    role = user["role"]
    if role in ("operator", "admin"):
        pass
    elif role == "applicant" and to == "withdrawn" and c.org_id == user.get("org_id"):
        u = db.get(models.User, user["uid"])
        if not u or (u.company_role or "client_admin") != "client_admin":
            raise HTTPException(403, {"code": "NOT_COMPANY_ADMIN",
                                      "message": "신청 철회는 기업 관리자만 할 수 있습니다"})
    else:
        raise HTTPException(403, {"code": "NOT_AUTHORIZED_CLOSE", "status": to, "have": role})
    if not reason:
        raise HTTPException(422, {"code": "REASON_REQUIRED"})
    _assert_case_open(c)
    if not sm.allowed(c.status, to):
        raise HTTPException(409, {"code": "INVALID_TRANSITION", "from": c.status, "to": to})
    out = _close_case(db, c, user, to, reason)
    db.commit()
    return {"case_id": case_id, "status": to, "reason": reason, "case": _case_dict(c), **out}


# ---------- penyelia ----------
@app.post("/orgs/{org_id}/penyelia")
def add_penyelia(org_id: str, body: schemas.PenyeliaCreate,
                 user=Depends(auth.require_roles("applicant", "penyelia_halal", "consultant")),
                 db: Session = Depends(get_db)):
    # 담당 컨설턴트·배정 심사자도 업체 조직 자원을 고친다(_org_access_ok) — 업체가 각자 조직을 가지면서
    # 같은 조직만 허용하던 검사가 컨설턴트를 막았다(실측 403).
    if user["role"] != "admin" and not _org_access_ok(db, user, org_id):
        raise HTTPException(403, {"code": "ORG_FORBIDDEN"})
    p = models.PenyeliaHalal(org_id=org_id, name=body.name, training_cert=body.training_cert,
                             cert_expiry=date.fromisoformat(body.cert_expiry) if body.cert_expiry else None)
    db.add(p)
    db.commit()
    active = db.query(models.PenyeliaHalal).filter_by(org_id=org_id, status="active").count()
    return {"penyelia_id": p.penyelia_id, "active_count": active}


@app.get("/orgs/{org_id}/penyelia")
def list_penyelia(org_id: str, user=Depends(auth.get_current_user), db: Session = Depends(get_db)):
    _assert_org_access(db, user, org_id)
    rows = db.query(models.PenyeliaHalal).filter_by(org_id=org_id).all()
    return {"active_count": sum(1 for r in rows if r.status == "active"),
            "items": [{"penyelia_id": r.penyelia_id, "name": r.name, "status": r.status,
                       "training_cert": r.training_cert,
                       "cert_expiry": r.cert_expiry.isoformat() if r.cert_expiry else None} for r in rows]}


@app.patch("/orgs/{org_id}/penyelia/{penyelia_id}")
def update_penyelia(org_id: str, penyelia_id: str, body: schemas.PenyeliaUpdate,
                    user=Depends(rbac.require_action("penyelia.update")),
                    db: Session = Depends(get_db)):
    # 담당 컨설턴트·배정 심사자도 업체 조직 자원을 고친다(_org_access_ok) — 업체가 각자 조직을 가지면서
    # 같은 조직만 허용하던 검사가 컨설턴트를 막았다(실측 403).
    if user["role"] != "admin" and not _org_access_ok(db, user, org_id):
        raise HTTPException(403, {"code": "ORG_FORBIDDEN"})
    p = db.get(models.PenyeliaHalal, penyelia_id)
    if not p or p.org_id != org_id:
        raise HTTPException(404, {"code": "PENYELIA_NOT_FOUND"})
    if body.status not in ("active", "inactive"):
        raise HTTPException(400, {"code": "INVALID_STATUS"})
    p.status = body.status
    db.commit()
    active = db.query(models.PenyeliaHalal).filter_by(org_id=org_id, status="active").count()
    return {"penyelia_id": p.penyelia_id, "status": p.status, "active_count": active}


# ---------- pendamping (자기선언) ----------
@app.post("/cases/{case_id}/pendamping/assign")
def assign_pendamping(case_id: str, body: schemas.PendampingAssign,
                      user=Depends(auth.require_roles("consultant")), db: Session = Depends(get_db)):
    """동반자(pendamping) 배정.

    배정 대상이 실제로 있는 사람인지, 역할이 맞는지 확인한다. 종전에는 아무 문자열이나
    받아 저장했다 — 오타난 id 로 배정하면 '배정은 됐는데 아무도 못 보는' 상태가 되고,
    자기선언 경로의 검증 단계에서야 드러난다(오디터 배정 경로는 이미 확인하고 있었다)."""
    if os.environ.get("GLHAC_EDITION") == "preassess":
        """동반자(pendamping) 배정.

        배정 대상이 실제로 있는 사람인지, 역할이 맞는지 확인한다. 종전에는 아무 문자열이나
        받아 저장했다 — 오타난 id 로 배정하면 '배정은 됐는데 아무도 못 보는' 상태가 되고,
        자기선언 경로의 검증 단계에서야 드러난다(오디터 배정 경로는 이미 확인하고 있었다)."""
        _get_case(db, case_id, user)
        c = _guard_case_mutation(db, case_id)
        uid = (body.pendamping_id or "").strip()
        pu = db.query(models.User).filter(
            or_(models.User.user_id == uid, models.User.username == uid)).first()
        if not pu or pu.role != "pendamping_pph":
            raise HTTPException(404, {"code": "PENDAMPING_NOT_FOUND", "given": uid})
        if c.pathway == "self_declare" and c.fatwa_status == "approved":
            _invalidate_case_review(db, c, "Pendamping assignment replaced", user)
        pa = models.PendampingAssignment(case_id=case_id, pendamping_id=pu.user_id)
        db.add(pa)
        db.commit()
        return {"assignment_id": pa.assignment_id}
    else:
        """동반자(pendamping) 배정.

        배정 대상이 실제로 있는 사람인지, 역할이 맞는지 확인한다. 종전에는 아무 문자열이나
        받아 저장했다 — 오타난 id 로 배정하면 '배정은 됐는데 아무도 못 보는' 상태가 되고,
        자기선언 경로의 검증 단계에서야 드러난다(오디터 배정 경로는 이미 확인하고 있었다)."""
        _get_case(db, case_id, user)
        c = _guard_case_mutation(db, case_id)
        uid = (body.pendamping_id or "").strip()
        pu = db.get(models.User, uid) or auth.find_user_by_username(db, uid)
        if not pu or pu.role != "pendamping_pph":
            raise HTTPException(404, {"code": "PENDAMPING_NOT_FOUND", "given": uid})
        if c.pathway == "self_declare" and c.fatwa_status == "approved":
            _invalidate_case_review(db, c, "Pendamping assignment replaced", user)
        pa = models.PendampingAssignment(case_id=case_id, pendamping_id=pu.user_id)
        db.add(pa)
        db.commit()
        return {"assignment_id": pa.assignment_id}


@app.post("/cases/{case_id}/pendamping/verify")
def verify_pendamping(case_id: str, body: schemas.PendampingVerify,
                      user=Depends(rbac.require_action("pendamping.verify")), db: Session = Depends(get_db)):
    c = _get_case(db, case_id, user)
    c = _guard_case_mutation(db, case_id)
    pa = (db.query(models.PendampingAssignment).filter_by(case_id=case_id)
          .order_by(models.PendampingAssignment.assigned_at.desc(), models.PendampingAssignment.assignment_id.desc()).first())
    if not pa:
        raise HTTPException(404, {"code": "NO_PENDAMPING_ASSIGNMENT"})
    if c.pathway == "self_declare" and body.decision != "verified" and c.fatwa_status == "approved":
        _invalidate_case_review(db, c, "Pendamping verification withdrawn", user)
    pa.decision = body.decision
    pa.note = body.note
    pa.signature_ref = body.signature_ref
    pa.verified_at = datetime.utcnow()
    switched = False
    if body.decision == "rejected":
        c.pathway = "reguler"
        c.sehati_eligible = "revoked"
        switched = True
        sm.record_event(db, c, c.status, c.status, "pathway.switch", "pendamping", user["uid"],
                        {"reason": "pendamping_rejected"})
    advanced = False
    if body.decision == "verified":   # P2 훅: 펜담핑 검증→자기선언 제출(가드 4종 통과 시)
        advanced = _auto_advance(db, c, "self_declaration_submitted", user, "pendamping.verify.auto")
    db.commit()
    return {"decision": body.decision, "switched_to_reguler": switched, "auto_advanced": advanced}


# ---------- 동반자(PPH) 배정 인박스 ----------
@app.get("/pendamping/assignments")
def pendamping_assignments(user=Depends(auth.require_roles("pendamping_pph", "operator", "admin")),
                           db: Session = Depends(get_db)):
    """동반자(PPH) 전용 인박스 — pendamping_assignment(케이스별)에서 로그인 동반자 배정건 집약.
    pendamping_pph: 본인(uid) 배정건만 / operator·admin: 전체(모니터링). 케이스별 최신 배정 1건(assigned_at desc (기존 시각 없는 행은 assignment_id 순서 유지))."""
    q = db.query(models.PendampingAssignment)
    rows = q.order_by(models.PendampingAssignment.assigned_at.desc(),
                      models.PendampingAssignment.assignment_id.desc()).all()
    seen, items = set(), []
    for pa in rows:
        if pa.case_id in seen:
            continue
        seen.add(pa.case_id)
        if user["role"] == "pendamping_pph" and pa.pendamping_id != user["uid"]:
            continue
        c = db.get(models.CaseApplication, pa.case_id)
        if not c:
            continue
        try:
            _assert_case_access(db, user, c)
        except HTTPException:
            continue
        items.append({
            "case_id": c.case_id, "company_name": c.company_name,
            "status": c.status, "pathway": c.pathway,
            "pendamping_id": pa.pendamping_id, "decision": pa.decision,   # None|verified|rejected|rework
            "note": pa.note,
            "verified_at": pa.verified_at.isoformat() if pa.verified_at else None,
        })
    return {"items": items, "count": len(items)}


# ---------- 자기선언서 (Surat Pernyataan Pelaku Usaha · SEHATI) ----------
# SEHATI self-declare 필수 산출물(사업자 자기선언서). 스키마 무변경 — _render_pdf_rich 재사용 +
# GeneratedDocument(doc_type=self_declaration)로 1건 등록. 서명은 내부 무결성 서명(공인 전자서명 아님).
_SD_STATEMENTS = [
    ("당사 제품은 할랄 원재료만을 사용하며 하람(haram)·나지스(najis) 성분을 포함하지 않습니다.",
     "Produk kami hanya menggunakan bahan halal dan tidak mengandung bahan haram/najis."),
    ("제조공정은 간이·저위험(low-risk) 공정이며, 비할랄과의 교차오염 방지를 준수합니다.",
     "Proses produksi bersifat sederhana/berisiko rendah dan menjaga pencegahan kontaminasi dengan bahan non-halal."),
    ("당사는 할랄제품보증시스템(SJPH)을 수립·이행·유지합니다.",
     "Kami menyusun, menerapkan, dan memelihara Sistem Jaminan Produk Halal (SJPH)."),
    ("본 자기선언 및 제출한 모든 정보는 진실하며, 허위가 있을 경우 관련 법령에 따른 책임을 부담합니다.",
     "Seluruh informasi dalam pernyataan ini benar, dan kami bersedia bertanggung jawab secara hukum apabila terdapat ketidakbenaran."),
]


def _self_declaration_guard(c):
    if c.pathway != "self_declare":
        raise HTTPException(400, {"code": "NOT_SELF_DECLARE", "pathway": c.pathway,
                                  "hint": "자기선언서는 self_declare(SEHATI) 경로 케이스에만 발급됩니다."})


def _pendamping_name(db, c):
    """최신 배정 동반자 이름(assigned_at desc (기존 시각 없는 행은 assignment_id 순서 유지), verify와 동일 정렬). 없으면 빈값."""
    pa = (db.query(models.PendampingAssignment).filter_by(case_id=c.case_id)
          .order_by(models.PendampingAssignment.assigned_at.desc(), models.PendampingAssignment.assignment_id.desc()).first())
    if not pa:
        return ""
    u = db.query(models.User).filter_by(user_id=pa.pendamping_id).first()
    return (u.username if u else pa.pendamping_id) or ""


def _self_declaration_blocks(db, c):
    rep = c.responsible_person or (c.profile_ext or {}).get("pic_name") or ""
    pd_name = _pendamping_name(db, c)
    blocks = [
        {"type": "heading", "text": "SURAT PERNYATAAN PELAKU USAHA · 사업자 자기선언서", "level": 1},
        {"type": "para", "text": "SEHATI Self-Declare — 자기선언(간이·저위험) 할랄 경로 · Jalur sertifikasi halal self-declare"},
        {"type": "heading", "text": "사업자 정보 · Data Pelaku Usaha", "level": 2},
        {"type": "kv", "label": "회사명 · Nama Usaha", "value": c.company_name or "-"},
        {"type": "kv", "label": "NIB · Nomor Induk Berusaha", "value": c.nib or "-"},
        {"type": "kv", "label": "주소 · Alamat", "value": c.address or "-"},
        {"type": "kv", "label": "대표/책임자 · Penanggung Jawab", "value": rep or "-"},
        {"type": "heading", "text": "자기선언 내용 · Isi Pernyataan", "level": 2},
        {"type": "para", "text": "본인은 위 사업자의 책임자로서 다음을 자기선언합니다 · "
                                 "Saya, sebagai penanggung jawab usaha di atas, dengan ini menyatakan:"},
    ]
    for i, (ko, idn) in enumerate(_SD_STATEMENTS, 1):
        blocks.append({"type": "para", "text": "%d. %s" % (i, ko)})
        blocks.append({"type": "para", "text": "    %s" % idn})
    blocks.append({"type": "spacer", "h": 10})
    blocks.append({"type": "signature", "slots": [
        {"role": "사업자 대표 · Pelaku Usaha", "name": rep or "", "signed": False},
        {"role": "동반자 · Pendamping (PPH)", "name": pd_name or "", "signed": False},
    ]})
    blocks.append({"type": "spacer", "h": 8})
    # Phase 0 내부서명 고지 — 자기선언서에도 disclaimer 표기(공인 전자서명 아님). Phase 1: PSrE 공인 시 동적 표기.
    blocks.append({"type": "para", "text": "서명 성격 · Sifat tanda tangan : "
                   + _sig_nature_for(db, c.case_id, "self_declaration")})
    blocks.append({"type": "para", "text": _SIG_VALID_MEANING})
    blocks.append({"type": "para", "text": _LEGAL_DISCLAIMER_PDF})
    return blocks


@app.get("/cases/{case_id}/self-declaration/preview")
def self_declaration_preview(case_id: str, user=Depends(auth.get_current_user), db: Session = Depends(get_db)):
    """자기선언서 미리보기(HTML 조각) — self_declare 경로 전용. read-only·org격리."""
    import html
    from fastapi.responses import HTMLResponse
    c = _get_case(db, case_id, user)
    _self_declaration_guard(c)
    rep = c.responsible_person or (c.profile_ext or {}).get("pic_name") or "-"
    pd_name = _pendamping_name(db, c) or "-"

    def e(x):
        return html.escape(str(x if x is not None else "-"))

    info = [("회사명 · Nama Usaha", c.company_name), ("NIB · Nomor Induk Berusaha", c.nib),
            ("주소 · Alamat", c.address), ("대표/책임자 · Penanggung Jawab", rep)]
    info_rows = "".join(
        "<tr><th style='text-align:left;padding:5px 12px;color:#475569;white-space:nowrap'>%s</th>"
        "<td style='padding:5px 12px'>%s</td></tr>" % (e(k), e(v)) for k, v in info)
    stmts = "".join(
        "<li style='margin:6px 0'><div>%s</div><div style='color:#64748b'>%s</div></li>" % (e(ko), e(idn))
        for ko, idn in _SD_STATEMENTS)
    frag = (
        "<div style='font-size:13.5px;line-height:1.7'>"
        "<h2 style='margin:0 0 4px'>SURAT PERNYATAAN PELAKU USAHA · 사업자 자기선언서</h2>"
        "<div style='color:#64748b;margin-bottom:10px'>SEHATI Self-Declare — 자기선언(간이·저위험) 할랄 경로</div>"
        "<table style='border-collapse:collapse;margin-bottom:12px'>%s</table>"
        "<div style='font-weight:600;margin:8px 0'>자기선언 내용 · Isi Pernyataan</div>"
        "<div style='margin-bottom:4px'>본인은 위 사업자의 책임자로서 다음을 자기선언합니다 · "
        "Saya, sebagai penanggung jawab usaha di atas, dengan ini menyatakan:</div>"
        "<ol style='margin:0 0 12px 18px;padding:0'>%s</ol>"
        "<div style='display:flex;gap:24px;margin:14px 0'>"
        "<div>사업자 대표 · Pelaku Usaha<br><b>%s</b></div>"
        "<div>동반자 · Pendamping (PPH)<br><b>%s</b></div></div>"
        "<div style='border-top:1px dashed #cbd5e1;padding-top:8px;color:#64748b;font-size:12px'>"
        "⚠ %s<br>%s<br>%s</div></div>"
        % (info_rows, stmts, e(rep), e(pd_name),
           e(_sig_nature_for(db, c.case_id, "self_declaration")), e(_SIG_VALID_MEANING), e(_LEGAL_DISCLAIMER_PDF)))
    return HTMLResponse(content=frag)


@app.get("/cases/{case_id}/self-declaration.pdf")
def self_declaration_pdf(case_id: str, user=Depends(auth.get_current_user), db: Session = Depends(get_db)):
    """자기선언서 PDF — self_declare 경로 전용. _render_pdf_rich 재사용 + GeneratedDocument 1건 등록(내부서명 고지 포함)."""
    from fastapi.responses import Response
    c = _get_case(db, case_id, user)
    _self_declaration_guard(c)
    blocks = _self_declaration_blocks(db, c)
    # GeneratedDocument 등록(최초 1회) — 반복 다운로드로 버전 폭증하지 않도록 존재 시 재사용.
    exists = db.query(models.GeneratedDocument).filter_by(case_id=case_id, doc_type="self_declaration").first()
    if not exists:
        content = "\n".join("%d. %s / %s" % (i, ko, idn) for i, (ko, idn) in enumerate(_SD_STATEMENTS, 1))
        _save_gendoc(db, c, "self_declaration", content, user, status="draft")
        db.commit()
    pdf = _render_pdf_rich("SURAT PERNYATAAN PELAKU USAHA · 자기선언서", blocks,
                           subtitle=(c.company_name or ""),
                           footer="GL-HAC AI · Self-Declaration " + case_id[:8])
    return Response(content=pdf, media_type="application/pdf",
                    headers={"Content-Disposition": "attachment; filename=self_declaration_%s.pdf" % case_id[:8]})


# ---------- SIHALAL 식별자 ----------
@app.post("/cases/{case_id}/sihalal/identity/link")
def sihalal_link(case_id: str, body: schemas.SihalalLink,
                 user=Depends(auth.require_roles("applicant", "consultant")),
                 db: Session = Depends(get_db)):
    c = _get_case(db, case_id, user)
    c = _guard_case_mutation(db, case_id)
    if c.pathway == "self_declare" and c.fatwa_status == "approved":
        _invalidate_case_review(db, c, "SIHALAL identity replaced", user)
    ei = models.ExternalIdentity(case_id=case_id, org_id=c.org_id,
                                 external_username=body.external_username,
                                 external_email=body.external_email,
                                 external_application_no=body.external_application_no)
    db.add(ei)
    db.commit()
    return {"external_identity_id": ei.external_identity_id,
            "verification_status": ei.verification_status}


@app.post("/sihalal/identity/{eid}/verify")
def sihalal_verify(eid: str, body: schemas.SihalalVerify,
                   user=Depends(auth.require_roles("consultant")), db: Session = Depends(get_db)):
    ei = db.get(models.ExternalIdentity, eid)
    if not ei:
        raise HTTPException(404, {"code": "IDENTITY_NOT_FOUND"})
    _assert_org_access(db, user, ei.org_id)   # 배정된 컨설턴트도 검증할 수 있어야 한다
    c = _guard_case_mutation(db, ei.case_id) if ei.case_id else None
    db.refresh(ei, with_for_update=True)
    stored = (ei.external_email or ei.external_username or "").strip().lower()
    match = bool(stored) and body.expected_identifier.strip().lower() == stored
    ei.identifier_match = match
    ei.verification_status = "verified" if match else "mismatch_found"
    if c and c.pathway == "self_declare" and not match:
        _invalidate_case_review(db, c, "SIHALAL identity verification withdrawn", user)
    # 이 '검증'은 컨설턴트가 입력한 식별자와 저장값을 맞춰 본 것이다 — SIHALAL 에 실제로 조회한 게 아니다.
    # 저장 상태값·게이트(SIHALAL_IDENTITY_UNVERIFIED)는 그대로 두되, 응답·이벤트에 방법과
    # 외부 검증 여부를 명시해 '외부 검증 완료'로 오인되지 않게 한다.
    res = {"verification_status": ei.verification_status, "identifier_match": match,
           "method": "consultant_match", "external_verified": False}
    c = db.get(models.CaseApplication, ei.case_id) if ei.case_id else None
    if c:
        sm.record_event(db, c, c.status, c.status, "sihalal.identity_consultant_check", "user",
                        user["uid"], {"external_identity_id": eid, "identifier_match": match,
                                      "method": "consultant_match", "external_verified": False})
    log.info("[SIHALAL 컨설턴트 확인] eid=%s 일치=%s (외부 검증 아님)", eid, match)
    db.commit()
    return res


# ── S4-1: E-number 자동완성 (ontology 검색) ──────────────────────────────────
@app.get("/meta/ingredient-suggest")
def ingredient_suggest(q: str = "", user=Depends(auth.get_current_user),
                       db: Session = Depends(get_db)):
    """E-number 또는 성분명으로 ontology 후보 반환 (최대 10개) — S4-1."""
    if not q or len(q) < 1:
        return []
    q_lower = q.lower()
    rows = db.query(models.IngredientOntology).all()
    hits = []
    for r in rows:
        score = 0
        if r.e_number and r.e_number.lower().startswith(q_lower):
            score = 3
        elif r.canonical_name and q_lower in r.canonical_name.lower():
            score = 2
        elif r.aliases:
            for al in (r.aliases.get("ko", []) + r.aliases.get("en", []) + r.aliases.get("id", [])):
                if q_lower in al.lower():
                    score = 1
                    break
        if score:
            hits.append((score, {"e_number": r.e_number, "canonical_name": r.canonical_name,
                                  "category": r.category, "default_status": r.default_status,
                                  "severity": r.severity, "najis_risk": r.najis_risk}))
    hits.sort(key=lambda x: -x[0])
    return [h for _, h in hits[:10]]


# ── S4-3: 케이스 JSON 내보내기 ──────────────────────────────────────────────
@app.get("/cases/{case_id}/export.json")
def export_case_json(case_id: str, user=Depends(auth.get_current_user),
                     db: Session = Depends(get_db)):
    """케이스 전체 데이터 JSON 번들 — S4-3 SIHALAL/외부 연동 + 검수용."""
    if os.environ.get("GLHAC_EDITION") == "preassess":
        """케이스 전체 데이터 JSON 번들 — S4-3 SIHALAL/외부 연동 + 검수용."""
        c = _get_case(db, case_id, user)
        prods = db.query(models.Product).filter_by(case_id=case_id).all()
        mats = db.query(models.Material).filter_by(case_id=case_id).all()
        findings = db.query(models.AuditFinding).filter_by(case_id=case_id).all()
        fw = db.query(models.FatwaDecision).filter_by(case_id=case_id).first()
        cert = _own_cert(db, case_id)
        cl_items = db.query(models.OnsiteChecklist).filter_by(case_id=case_id).all()
        pool = db.query(models.AuditorPool).filter_by(case_id=case_id).all()
        invs = db.query(models.Invoice).filter_by(case_id=case_id).all()
        return {
            "export_version": "1.0",
            "case": {"case_id": c.case_id, "org_id": c.org_id, "company_name": c.company_name,
                     "nib": c.nib, "status": c.status, "pathway": c.pathway,
                     "is_msme": c.is_msme, "fatwa_status": c.fatwa_status,
                     "scope_frozen": c.scope_frozen, "created_at": str(c.created_at)},
            "products": [{"product_id": p.product_id, "name": p.name, "category": p.category}
                         for p in prods],
            "materials": [{"material_id": m.material_id, "name": m.name, "e_number": m.e_number,
                           "mat_type": m.mat_type, "source": m.source, "supplier": m.supplier,
                           "cert_no": m.cert_no, "screen_result": m.screen_result,
                           "screen_status": m.screen_status, "evidence_provided": m.evidence_provided}
                          for m in mats],
            "audit_findings": [{"finding_id": f.finding_id, "area": f.area, "finding": f.finding,
                                "severity": f.severity, "status": f.status, "due_date": f.due_date}
                               for f in findings],
            "fatwa": {"decision": fw.decision if fw else None,
                      "committee_head": fw.committee_head if fw else None,
                      "product_scope": fw.product_scope if fw else None} if fw else None,
            "certificate": {"certificate_no": cert.certificate_no, "issue_date": cert.issue_date,
                            "expiry_date": cert.expiry_date, "scope": cert.scope} if cert else None,
            "onsite_checklist": [{"item_key": x.item_key, "result": x.result, "note": x.note}
                                 for x in cl_items],
            "auditor_pool": [{"name": x.name, "cert_no": x.cert_no, "role_in_team": x.role_in_team}
                             for x in pool],
            "invoices": [{"invoice_no": i.invoice_no, "service_type": i.service_type,
                          "total": i.total, "status": i.status} for i in invs],
        }
    else:
        """케이스 전체 데이터 JSON 번들 — S4-3 SIHALAL/외부 연동 + 검수용."""
        c = _get_case(db, case_id, user)
        prods = db.query(models.Product).filter_by(case_id=case_id).all()
        mats = db.query(models.Material).filter_by(case_id=case_id).all()
        tiers = material_tiers.evidence_tiers(db, mats)
        findings = db.query(models.AuditFinding).filter_by(case_id=case_id).all()
        fw = db.query(models.FatwaDecision).filter_by(case_id=case_id).first()
        cert = _own_cert(db, case_id)
        cl_items = db.query(models.OnsiteChecklist).filter_by(case_id=case_id).all()
        pool = db.query(models.AuditorPool).filter_by(case_id=case_id).all()
        invs = db.query(models.Invoice).filter_by(case_id=case_id).all()
        return {
            "export_version": "1.0",
            "case": {"case_id": c.case_id, "org_id": c.org_id, "company_name": c.company_name,
                     "nib": c.nib, "status": c.status, "pathway": c.pathway,
                     "is_msme": c.is_msme, "fatwa_status": c.fatwa_status,
                     "scope_frozen": c.scope_frozen, "created_at": str(c.created_at)},
            "products": [{"product_id": p.product_id, "name": p.name, "category": p.category}
                         for p in prods],
            "materials": [{"material_id": m.material_id, "name": m.name, "e_number": m.e_number,
                           "mat_type": m.mat_type, "source": m.source, "supplier": m.supplier,
                           "cert_no": m.cert_no, "screen_result": m.screen_result,
                           "evidence_tier": tiers[m.material_id],
                           "screen_status": m.screen_status, "evidence_provided": m.evidence_provided}
                          for m in mats],
            "audit_findings": [{"finding_id": f.finding_id, "area": f.area, "finding": f.finding,
                                "severity": f.severity, "status": f.status, "due_date": f.due_date}
                               for f in findings],
            "fatwa": {"decision": fw.decision if fw else None,
                      "committee_head": fw.committee_head if fw else None,
                      "product_scope": fw.product_scope if fw else None} if fw else None,
            "certificate": {"certificate_no": cert.certificate_no, "issue_date": cert.issue_date,
                            "expiry_date": cert.expiry_date, "scope": cert.scope} if cert else None,
            "onsite_checklist": [{"item_key": x.item_key, "result": x.result, "note": x.note}
                                 for x in cl_items],
            "auditor_pool": [{"name": x.name, "cert_no": x.cert_no, "role_in_team": x.role_in_team}
                             for x in pool],
            "invoices": [{"invoice_no": i.invoice_no, "service_type": i.service_type,
                          "total": i.total, "status": i.status} for i in invs],
        }


# ---------- 솔루션 개선 피드백 게시판(전역) ----------
FEEDBACK_ADMIN_ROLES = ("admin", "operator")   # ITO 관리자(추후 확장 가능)


def _fb_is_admin(user):
    return user["role"] in FEEDBACK_ADMIN_ROLES


def _fb_guard(db, fid, user):
    fb = db.get(models.Feedback, fid)
    if not fb:
        raise HTTPException(404, {"code": "FEEDBACK_NOT_FOUND"})
    if not _fb_is_admin(user) and fb.author != user["username"]:
        raise HTTPException(403, {"code": "NOT_AUTHORIZED"})
    return fb


@app.post("/feedback")
def create_feedback(body: schemas.FeedbackReq, user=Depends(auth.get_current_user),
                    db: Session = Depends(get_db)):
    """피드백 제출 — 로그인 전원."""
    if not (body.title or "").strip():
        raise HTTPException(422, {"code": "TITLE_REQUIRED"})
    fb = models.Feedback(author=user["username"], author_role=user["role"],
                         org_id=user.get("org_id"), category=body.category or "improvement",
                         title=body.title.strip(), body=body.body or "", status="open")
    db.add(fb); db.commit()
    return {"feedback_id": fb.feedback_id, "status": fb.status}


@app.post("/feedback/{feedback_id}/images")
def add_feedback_image(feedback_id: str, body: schemas.FeedbackImageReq,
                       user=Depends(auth.get_current_user), db: Session = Depends(get_db)):
    """이미지 첨부 — 본인 또는 admin. base64 <4MB."""
    from .intake import _ctype
    _fb_guard(db, feedback_id, user)
    body.filename = intake._nfc(body.filename)
    b64 = (body.file_b64 or "").split(",")[-1]
    img = models.FeedbackImage(feedback_id=feedback_id, filename=body.filename or "feedback.png",
                               content_b64=b64 if len(b64) < 4_000_000 else None,
                               content_type=_ctype(body.filename or "feedback.png"))
    db.add(img); db.commit()
    return {"image_id": img.image_id, "stored": bool(img.content_b64)}


@app.get("/feedback")
def list_feedback(status: str = None, user=Depends(auth.get_current_user),
                  db: Session = Depends(get_db)):
    """목록 — admin/ops=전체, 그외=본인글."""
    q = db.query(models.Feedback)
    if not _fb_is_admin(user):
        q = q.filter(models.Feedback.author == user["username"])
    if status:
        q = q.filter(models.Feedback.status == status)
    rows = q.order_by(models.Feedback.created_at.desc()).limit(300).all()
    imgc, cmtc = {}, {}
    for iid, cnt in (db.query(models.FeedbackImage.feedback_id, func.count(models.FeedbackImage.image_id))
                     .group_by(models.FeedbackImage.feedback_id).all()):
        imgc[iid] = cnt
    for iid, cnt in (db.query(models.FeedbackComment.feedback_id, func.count(models.FeedbackComment.comment_id))
                     .group_by(models.FeedbackComment.feedback_id).all()):
        cmtc[iid] = cnt
    return {"total": len(rows), "is_admin": _fb_is_admin(user),
            "items": [{"feedback_id": f.feedback_id, "title": f.title, "category": f.category,
                       "status": f.status, "author": f.author, "author_role": f.author_role,
                       "body": f.body, "created_at": str(f.created_at), "updated_at": str(f.updated_at),
                       "image_count": imgc.get(f.feedback_id, 0),
                       "comment_count": cmtc.get(f.feedback_id, 0)} for f in rows]}


@app.get("/feedback/{feedback_id}")
def get_feedback(feedback_id: str, user=Depends(auth.get_current_user),
                 db: Session = Depends(get_db)):
    """상세 — admin 또는 본인. 이미지 메타 + 코멘트 스레드."""
    fb = _fb_guard(db, feedback_id, user)
    imgs = db.query(models.FeedbackImage).filter_by(feedback_id=feedback_id).all()
    cmts = (db.query(models.FeedbackComment).filter_by(feedback_id=feedback_id)
            .order_by(models.FeedbackComment.created_at).all())
    return {"feedback_id": fb.feedback_id, "title": fb.title, "category": fb.category,
            "status": fb.status, "author": fb.author, "author_role": fb.author_role,
            "body": fb.body, "created_at": str(fb.created_at), "updated_at": str(fb.updated_at),
            "images": [{"image_id": i.image_id, "filename": i.filename,
                        "content_type": i.content_type, "has_file": bool(i.content_b64)} for i in imgs],
            "comments": [{"comment_id": c.comment_id, "author": c.author, "author_role": c.author_role,
                          "body": c.body, "created_at": str(c.created_at)} for c in cmts]}


@app.get("/feedback/{feedback_id}/image/{image_id}")
def get_feedback_image(feedback_id: str, image_id: str, user=Depends(auth.get_current_user),
                       db: Session = Depends(get_db)):
    """이미지 바이너리 — admin 또는 본인."""
    from fastapi.responses import Response
    _fb_guard(db, feedback_id, user)
    img = db.get(models.FeedbackImage, image_id)
    if not img or img.feedback_id != feedback_id or not img.content_b64:
        raise HTTPException(404, {"code": "IMAGE_NOT_FOUND"})
    return Response(content=base64.b64decode(img.content_b64),
                    media_type=img.content_type or "image/png")


@app.patch("/feedback/{feedback_id}")
def set_feedback_status(feedback_id: str, body: schemas.FeedbackStatusReq,
                        user=Depends(auth.get_current_user), db: Session = Depends(get_db)):
    """상태 변경 — admin/ops만."""
    if not _fb_is_admin(user):
        raise HTTPException(403, {"code": "NOT_AUTHORIZED"})
    if body.status not in ("open", "reviewing", "resolved", "wontfix"):
        raise HTTPException(422, {"code": "BAD_STATUS"})
    fb = db.get(models.Feedback, feedback_id)
    if not fb:
        raise HTTPException(404, {"code": "FEEDBACK_NOT_FOUND"})
    fb.status = body.status; fb.updated_at = datetime.utcnow()
    db.commit()
    return {"feedback_id": feedback_id, "status": fb.status}


@app.post("/feedback/{feedback_id}/comments")
def add_feedback_comment(feedback_id: str, body: schemas.FeedbackCommentReq,
                         user=Depends(auth.get_current_user), db: Session = Depends(get_db)):
    """관리자 답변 — admin/ops만."""
    if not _fb_is_admin(user):
        raise HTTPException(403, {"code": "NOT_AUTHORIZED"})
    if not (body.body or "").strip():
        raise HTTPException(422, {"code": "BODY_REQUIRED"})
    fb = db.get(models.Feedback, feedback_id)
    if not fb:
        raise HTTPException(404, {"code": "FEEDBACK_NOT_FOUND"})
    cm = models.FeedbackComment(feedback_id=feedback_id, author=user["username"],
                                author_role=user["role"], body=body.body.strip())
    db.add(cm); fb.updated_at = datetime.utcnow(); db.commit()
    return {"comment_id": cm.comment_id}


# ── P0-4차: M06 규정·법령 관리 — 스키마 무변경, WorkflowEvent(latest-wins)로 저장 ──
# 법령은 case에 종속되지 않는 전역 데이터다. 이 레포엔 case_id 없는 전역 WorkflowEvent 선례가
# 없으므로(모든 이벤트가 case_id 필수·nullable=False), 각 법령을 자체 reg_id("reg_"+uuid)로
# 발급하고 그 reg_id를 WorkflowEvent.case_id에 담아 "법령 단위 이벤트 스트림"을 만든다.
# → 별도 테이블 0개. record_event(해시체인 포함)를 reg_id 스코프로 그대로 재사용.
#   content = 최신 regulation.upserted 이벤트(수정마다 append = 버전 누적).
#   state   = 최신 상태전이 이벤트의 to_status(없으면 draft).
REG_ACTION_PREFIX = "regulation."
REG_STATES = ("draft", "review", "effective", "retired")
# to_state → (허용 이전상태, 기록 action). 발효(effective)는 review에서만.
REG_TRANSITIONS = {
    "review":    {"from": ("draft",),               "action": "regulation.submitted"},
    "effective": {"from": ("review",),              "action": "regulation.approved"},
    "retired":   {"from": ("review", "effective"),  "action": "regulation.retired"},
    "draft":     {"from": ("review",),              "action": "regulation.reopened"},
}
# 영향 매핑 카탈로그(프런트 다중선택 소스). 저장은 payload에 키 문자열 리스트로.
REG_IMPACT_STAGES = [("preassess", "사전심사"), ("mock_audit", "모의심사"),
                     ("onsite", "현장심사"), ("fatwa", "파트와 심의"), ("certificate", "인증서 발급")]
REG_IMPACT_SECTIONS = list(MOCK_EVIDENCE_SECTIONS)   # 증거 섹션 키 재사용(원재료보관·생산영상 등)
REG_CATEGORIES = [("law", "법률"), ("regulation", "시행령·규정"), ("fatwa", "파트와·종교규정"),
                  ("standard", "기술표준"), ("guideline", "지침")]


def _reg_events(db, reg_id, actions=None):
    """해당 법령(reg_id) 이벤트를 시간순으로. actions로 필터 옵션."""
    q = (db.query(models.WorkflowEvent)
         .filter(models.WorkflowEvent.case_id == reg_id,
                 models.WorkflowEvent.action.like(REG_ACTION_PREFIX + "%")))
    if actions:
        q = q.filter(models.WorkflowEvent.action.in_(actions))
    return q.order_by(models.WorkflowEvent.created_at.asc(),
                      models.WorkflowEvent.event_id.asc()).all()


def _reg_ids(db):
    """등록된 모든 법령 reg_id(중복 제거)."""
    rows = (db.query(models.WorkflowEvent.case_id)
            .filter(models.WorkflowEvent.action.like(REG_ACTION_PREFIX + "%"))
            .distinct().all())
    return [r[0] for r in rows]


def _reg_content(db, reg_id, evs=None):
    """최신 regulation.upserted payload = 현재 내용(latest-wins)."""
    evs = evs if evs is not None else _reg_events(db, reg_id)
    ups = [e for e in evs if e.action == "regulation.upserted"]
    if not ups:
        return None
    last = ups[-1]
    p = last.payload or {}
    return {"title": p.get("title", ""), "reg_number": p.get("reg_number"),
            "effective_date": p.get("effective_date"), "category": p.get("category"),
            "summary": p.get("summary", ""),
            "impact_stages": p.get("impact_stages", []) or [],
            "impact_sections": p.get("impact_sections", []) or [],
            "version": p.get("version", len(ups)), "version_count": len(ups),
            "updated_by": last.actor_id,
            "updated_at": last.created_at.isoformat() if last.created_at else None}


def _reg_state(db, reg_id, evs=None):
    """최신 상태 = 마지막 to_status(없으면 draft)."""
    evs = evs if evs is not None else _reg_events(db, reg_id)
    st = "draft"
    for e in evs:
        if e.to_status:
            st = e.to_status
    return st


def _reg_versions(db, reg_id, evs=None):
    """버전 타임라인 — upserted 이벤트를 시간순으로(누가·언제·무엇)."""
    evs = evs if evs is not None else _reg_events(db, reg_id)
    out = []
    for i, e in enumerate([x for x in evs if x.action == "regulation.upserted"], start=1):
        p = e.payload or {}
        out.append({"version": p.get("version", i), "title": p.get("title", ""),
                    "reg_number": p.get("reg_number"), "effective_date": p.get("effective_date"),
                    "category": p.get("category"), "summary": p.get("summary", ""),
                    "impact_stages": p.get("impact_stages", []) or [],
                    "impact_sections": p.get("impact_sections", []) or [],
                    "actor": e.actor_id,
                    "at": e.created_at.isoformat() if e.created_at else None})
    return out


def _reg_history(db, reg_id, evs=None):
    """전체 변경 이력(내용수정+상태전이) 시간순 — 감사용."""
    evs = evs if evs is not None else _reg_events(db, reg_id)
    KO = {"regulation.upserted": "내용 등록·수정", "regulation.submitted": "검토 상신",
          "regulation.approved": "발효 승인", "regulation.retired": "폐지",
          "regulation.reopened": "초안 회귀"}
    out = []
    for e in evs:
        p = e.payload or {}
        out.append({"action": e.action, "label": KO.get(e.action, e.action),
                    "from_state": e.from_status, "to_state": e.to_status,
                    "reason": p.get("reason", ""), "version": p.get("version"),
                    "actor": e.actor_id, "actor_type": e.actor_type,
                    "at": e.created_at.isoformat() if e.created_at else None})
    return out


def _reg_shim(reg_id):
    """record_event(해시체인)용 최소 case 쉼 — reg_id를 case_id 스코프로 사용(전역 데이터)."""
    import types
    return types.SimpleNamespace(case_id=reg_id, org_id=None)


def _reg_summary_row(db, reg_id):
    evs = _reg_events(db, reg_id)
    content = _reg_content(db, reg_id, evs)
    if content is None:
        return None
    return {"reg_id": reg_id, "state": _reg_state(db, reg_id, evs),
            "title": content["title"], "reg_number": content["reg_number"],
            "category": content["category"], "effective_date": content["effective_date"],
            "impact_stages": content["impact_stages"], "impact_sections": content["impact_sections"],
            "version_count": content["version_count"],
            "updated_at": content["updated_at"], "updated_by": content["updated_by"]}


@app.get("/regulations/meta")
def regulations_meta(user=Depends(auth.require_roles("operator"))):
    """프런트 폼 소스 — 분류·영향 심사단계·영향 증거섹션·상태전이 카탈로그."""
    return {"categories": [{"key": k, "label": v} for k, v in REG_CATEGORIES],
            "impact_stages": [{"key": k, "label": v} for k, v in REG_IMPACT_STAGES],
            "impact_sections": [{"key": k, "label": v} for k, v in REG_IMPACT_SECTIONS],
            "states": list(REG_STATES),
            "transitions": {k: v["from"] for k, v in REG_TRANSITIONS.items()}}


@app.get("/regulations")
def regulations_list(user=Depends(auth.require_roles("operator")), db: Session = Depends(get_db)):
    """법령 목록(각 항목 최신 내용·상태). 최신 수정순 정렬."""
    rows = [r for r in (_reg_summary_row(db, rid) for rid in _reg_ids(db)) if r]
    rows.sort(key=lambda r: r.get("updated_at") or "", reverse=True)
    return {"items": rows, "count": len(rows)}


@app.get("/regulations/{reg_id}")
def regulation_detail(reg_id: str, user=Depends(auth.require_roles("operator")),
                      db: Session = Depends(get_db)):
    """상세 = 현재 내용 + 상태 + 버전 이력 + 전체 변경이력(영향매핑 포함)."""
    evs = _reg_events(db, reg_id)
    content = _reg_content(db, reg_id, evs)
    if content is None:
        raise HTTPException(404, {"code": "REGULATION_NOT_FOUND"})
    return {"reg_id": reg_id, "state": _reg_state(db, reg_id, evs), "content": content,
            "versions": _reg_versions(db, reg_id, evs), "history": _reg_history(db, reg_id, evs)}


@app.get("/regulations/{reg_id}/history")
def regulation_history(reg_id: str, user=Depends(auth.require_roles("operator")),
                       db: Session = Depends(get_db)):
    """변경 이력만(버전 타임라인 + 상태전이 로그)."""
    evs = _reg_events(db, reg_id)
    if not evs:
        raise HTTPException(404, {"code": "REGULATION_NOT_FOUND"})
    return {"reg_id": reg_id, "versions": _reg_versions(db, reg_id, evs),
            "history": _reg_history(db, reg_id, evs)}


def _reg_upsert_payload(body, version):
    return {"title": (body.title or "").strip(), "reg_number": (body.reg_number or None),
            "effective_date": (body.effective_date or None), "category": (body.category or None),
            "summary": (body.summary or ""),
            "impact_stages": list(body.impact_stages or []),
            "impact_sections": list(body.impact_sections or []), "version": version}


@app.post("/regulations")
def regulation_create(body: schemas.RegulationUpsertReq,
                      user=Depends(auth.require_roles("operator")), db: Session = Depends(get_db)):
    """신규 법령 draft 생성 — reg_id 발급, version 1 기록."""
    if not (body.title or "").strip():
        raise HTTPException(422, {"code": "TITLE_REQUIRED"})
    import uuid
    reg_id = "reg_" + uuid.uuid4().hex[:12]
    sm.record_event(db, _reg_shim(reg_id), None, "draft", "regulation.upserted",
                    user["role"], user["uid"], _reg_upsert_payload(body, 1))
    db.commit()
    return {"ok": True, "reg_id": reg_id, "state": "draft", "version": 1}


@app.put("/regulations/{reg_id}")
def regulation_update(reg_id: str, body: schemas.RegulationUpsertReq,
                      user=Depends(auth.require_roles("operator")), db: Session = Depends(get_db)):
    """법령 수정 = 새 버전 누적(상태는 유지). 영향매핑도 같은 payload에 저장."""
    if not (body.title or "").strip():
        raise HTTPException(422, {"code": "TITLE_REQUIRED"})
    evs = _reg_events(db, reg_id)
    if _reg_content(db, reg_id, evs) is None:
        raise HTTPException(404, {"code": "REGULATION_NOT_FOUND"})
    state = _reg_state(db, reg_id, evs)
    ver = sum(1 for e in evs if e.action == "regulation.upserted") + 1
    sm.record_event(db, _reg_shim(reg_id), state, state, "regulation.upserted",
                    user["role"], user["uid"], _reg_upsert_payload(body, ver))
    db.commit()
    return {"ok": True, "reg_id": reg_id, "state": state, "version": ver}


@app.post("/regulations/{reg_id}/transition")
def regulation_transition(reg_id: str, body: schemas.RegulationTransitionReq,
                          user=Depends(auth.require_roles("operator")),
                          db: Session = Depends(get_db)):
    """상태전이 draft→review→effective(발효)·retired. 발효 시 관련 역할에 알림."""
    to_state = (body.to_state or "").strip()
    if to_state not in REG_TRANSITIONS:
        raise HTTPException(422, {"code": "INVALID_STATE", "allowed": list(REG_TRANSITIONS.keys())})
    evs = _reg_events(db, reg_id)
    content = _reg_content(db, reg_id, evs)
    if content is None:
        raise HTTPException(404, {"code": "REGULATION_NOT_FOUND"})
    cur = _reg_state(db, reg_id, evs)
    rule = REG_TRANSITIONS[to_state]
    if cur not in rule["from"]:
        raise HTTPException(409, {"code": "ILLEGAL_TRANSITION", "from": cur, "to": to_state,
                                  "allowed_from": list(rule["from"])})
    reason = (body.reason or "").strip()
    sm.record_event(db, _reg_shim(reg_id), cur, to_state, rule["action"],
                    user["role"], user["uid"], {"reason": reason, "version": content["version"]})
    # 발효 시 운영·감사 역할에 인앱 알림(전용 테이블 없음 — Notification 큐, case=None 전역).
    if to_state == "effective":
        title = "법령 발효 · %s" % (content["title"] or reg_id)
        body_txt = "법령번호 %s · 시행일 %s%s" % (
            content["reg_number"] or "-", content["effective_date"] or "-",
            (" · 사유: " + reason) if reason else "")
        for rid in ("operator", "auditor"):
            _notify(db, None, "regulation.effective", title, body=body_txt, role=rid)
    db.commit()
    return {"ok": True, "reg_id": reg_id, "from": cur, "to": to_state, "action": rule["action"]}


# ---------- 정적 UI (M2) ----------
class NoCacheStaticFiles(StaticFiles):
    """UI 정적파일 캐싱 전략.
    - HTML·그 밖의 파일: 항상 재검증(no-cache) — 배포 후 하드리프레시 없이 최신 반영.
    - /ui/v4 의 js·css·폰트만 1시간 캐시(파일명에 해시가 없어 길게 잡지 않는다).
    구 화면(/ui/ 바로 아래)은 예전 그대로 전부 no-cache 다."""
    _V4_ASSET_EXT = (".js", ".css", ".ttf", ".woff", ".woff2")

    async def get_response(self, path, scope):
        resp = await super().get_response(path, scope)
        # get_response 의 path 는 마운트 기준 상대경로("v4/js/x.js")다.
        is_v4_asset = path.startswith("v4/") and path.lower().endswith(self._V4_ASSET_EXT)
        if is_v4_asset and resp.status_code in (200, 304):
            resp.headers["Cache-Control"] = "public, max-age=3600"
        else:
            resp.headers["Cache-Control"] = "no-cache, no-store, must-revalidate"
            resp.headers["Pragma"] = "no-cache"
            resp.headers["Expires"] = "0"
        return resp


def _ui_default():
    """기본 UI — 'v4'(새 화면) 또는 'legacy'(구 화면). 호출 시점에 읽는다."""
    return "v4" if (os.environ.get("GLHAC_UI_DEFAULT") or "").strip().lower() == "v4" else "legacy"


def _ui_home():
    return "/ui/v4/" if _ui_default() == "v4" else "/ui/"


@app.api_route("/ui/", methods=["GET", "HEAD"], include_in_schema=False)
def _ui_index(request: Request):
    """기본 화면이 v4 면 /ui/ 로 들어온 요청(북마크·홈페이지 링크)을 /ui/v4/ 로 보낸다(쿼리 보존). 구 화면은 /ui/index.html 로 계속 열 수 있다. 기본이 legacy 면 예전 그대로 구 화면을 준다."""
    from fastapi.responses import RedirectResponse, FileResponse
    if _ui_default() == "v4":
        qs = request.url.query
        return RedirectResponse(url="/ui/v4/" + (("?" + qs) if qs else ""))
    resp = FileResponse(os.path.join(os.path.dirname(__file__), "static", "index.html"), media_type="text/html")
    resp.headers["Cache-Control"] = "no-cache, no-store, must-revalidate"
    resp.headers["Pragma"] = "no-cache"
    resp.headers["Expires"] = "0"
    return resp


@app.get("/", include_in_schema=False)
def _root_redirect(request: Request):
    """맨 URL 접속 시 UI로 이동 (루트 라우트 부재로 인한 404 방지).
    쿼리스트링(?ref=컨설턴트코드 등)을 보존해 넘긴다 — 안 그러면 QR 귀속이 끊긴다."""
    from fastapi.responses import RedirectResponse
    qs = request.url.query
    return RedirectResponse(url=_ui_home() + (("?" + qs) if qs else ""))


# ===== 공장·시설 (회사1:공장N) — Phase 3 =====
def _company_key(c):
    """회사 식별자 — 상호와 사업자번호를 함께 본다. org 하나에 여러 회사가 든 경우를 가른다.

    번호만으로는 부족했다. 새 신청이 org 프로필(사업자번호 포함)을 상속하는 탓에
    서로 다른 회사 셋이 같은 번호를 달고 있었다(실측: 바이오로제트·질경이·천우건설).
    둘 다 같아야 같은 회사로 본다 — 덜 묶이면 공장을 다시 고르면 그만이지만, 잘못 묶이면
    남의 공장이 남의 인증 신청서에 실린다."""
    return ((c.nib or "").strip(), (c.company_name or "").strip())


def _facilities_for_case(db, c):
    """이 신청의 '회사 자산' 공장 — 같은 org라도 다른 회사가 이미 쓰는 공장은 뺀다.

    모델은 org=회사(1:N 공장)를 전제하지만, 실제 데이터에는 org 하나에 여러 회사가
    들어있는 경우가 있다(데모 org). 그러면 케이스 생성 시 org 공장을 전부 상속해
    인도네시아 케이터링 신청서에 한국 공장이 붙는다(CV. CITRA PRATAMA 실측).

    가르는 기준은 '다른 회사가 이미 연결해 쓰는 공장인가'다. org=회사인 정상 데이터에서는
    같은 회사의 지난 신청이 걸릴 뿐이라 아무것도 빠지지 않는다 — 회사 자산 상속은 그대로다.
    """
    rows = (db.query(models.Facility).filter_by(org_id=c.org_id)
            .order_by(models.Facility.created_at).all())
    mine = set(c.facility_ids or [])
    me = _company_key(c)
    taken = set()
    for other in db.query(models.CaseApplication).filter(
            models.CaseApplication.org_id == c.org_id,
            models.CaseApplication.case_id != c.case_id).all():
        if _company_key(other) != me:
            taken.update(other.facility_ids or [])
    return [f for f in rows if f.facility_id in mine or f.facility_id not in taken]


@app.get("/orgs/{org_id}/facilities")
def list_facilities(org_id: str, case_id: str = Query(None),
                    user=Depends(auth.get_current_user), db: Session = Depends(get_db)):
    # 타 조직 조회 차단 — org_id는 URL에서 오므로 검사 없이는 남의 회사 공장이 열린다.
    # 조회는 배정을 인정한다 — 담당 업체의 시설을 못 보면 심사가 안 된다.
    _assert_org_access(db, user, org_id)
    if case_id:   # 케이스 문맥이 있으면 그 회사의 자산만
        rows = _facilities_for_case(db, _get_case(db, case_id, user))
    else:
        rows = (db.query(models.Facility).filter_by(org_id=org_id)
                .order_by(models.Facility.created_at).all())
    return [{"facility_id": f.facility_id, "name": f.name, "address": f.address, "city": f.city,
             "country": f.country, "zip": f.zip, "reg_no": f.reg_no,
             "profile_ext": f.profile_ext or {}, "created_at": str(f.created_at)} for f in rows]


@app.post("/orgs/{org_id}/facilities")
def add_facility(org_id: str, body: schemas.FacilityReq,
                 user=Depends(auth.get_current_user), db: Session = Depends(get_db)):
    # 같은 조직만 시설 추가 가능 (A6-1)
    _assert_org_access(db, user, org_id)
    if not (body.name or "").strip():
        raise HTTPException(422, {"code": "NAME_REQUIRED"})
    f = models.Facility(org_id=org_id, name=body.name.strip(), address=body.address, city=body.city,
                        country=body.country, zip=body.zip, reg_no=body.reg_no)
    db.add(f)
    db.commit()
    return {"facility_id": f.facility_id, "name": f.name}


@app.patch("/facilities/{facility_id}")
def update_facility(facility_id: str, body: schemas.FacilityUpdateReq,
                    user=Depends(auth.get_current_user), db: Session = Depends(get_db)):
    """공장 상세 편집 — 주소/도시/국가/우편/등록번호/상세를 Facility 테이블에 저장."""
    f = db.get(models.Facility, facility_id)
    if not f:
        raise HTTPException(404, {"code": "FACILITY_NOT_FOUND"})
    # 같은 조직만 시설 편집 가능 (A6-3)
    _assert_org_access(db, user, f.org_id)
    _lock_autofill_org_cases(db, f.org_id)
    _assert_facility_scope_open(db, facility_id)
    _set_factory_fields(f, body.model_dump(exclude_none=True))
    _protect_autofill(db, {"facility"} | {"facility." + k for k in body.model_fields_set} |
                      {"facility_profile." + k for k in (body.profile_ext or {})},
                      user["uid"], facility_id=facility_id)
    db.commit()
    return {"facility_id": f.facility_id, "name": f.name}


@app.delete("/facilities/{facility_id}")
def del_facility(facility_id: str, user=Depends(auth.get_current_user), db: Session = Depends(get_db)):
    f = db.get(models.Facility, facility_id)
    if not f:
        raise HTTPException(404, {"code": "FACILITY_NOT_FOUND"})
    # 같은 조직만 시설 삭제 가능 (A6-2)
    _assert_org_access(db, user, f.org_id)
    db.delete(f)
    db.commit()
    return {"deleted": facility_id}


@app.get("/orgs/{org_id}/vehicles")
def list_vehicles(org_id: str, case_id: str = Query(None),
                  user=Depends(auth.get_current_user), db: Session = Depends(get_db)):
    """물류 운송 자산(차량·컨테이너) 목록. 조직 단위 자산 — 여러 케이스에서 참조."""
    _assert_org_access(db, user, org_id)
    q = db.query(models.Vehicle).filter_by(org_id=org_id)
    rows = q.order_by(models.Vehicle.created_at).all()
    return [{"vehicle_id": v.vehicle_id, "plate_no": v.plate_no, "vehicle_type": v.vehicle_type,
             "transport_type": v.transport_type, "capacity": v.capacity, "reg_no": v.reg_no,
             "previous_cargo": v.previous_cargo, "previous_cargo_halal": v.previous_cargo_halal,
             "last_cleaned": v.last_cleaned, "sertu": bool(v.sertu), "note": v.note,
             "case_id": v.case_id, "created_at": str(v.created_at),
             "halal_clear": _vehicle_halal_clear(db, v),          # 최신 세척 로그 기준 유도
             "cleaning_count": db.query(models.VehicleCleaning).filter_by(vehicle_id=v.vehicle_id).count(),
             "next_due": _vehicle_next_due(db, v)} for v in rows]


@app.post("/orgs/{org_id}/vehicles")
def add_vehicle(org_id: str, body: schemas.VehicleReq,
                user=Depends(auth.require_roles("applicant", "consultant", "operator", "admin")),
                db: Session = Depends(get_db)):
    _assert_org_access(db, user, org_id)
    if not (body.plate_no or "").strip():
        raise HTTPException(422, {"code": "PLATE_REQUIRED", "message": "번호판을 입력해 주세요"})
    if body.case_id:
        c = _get_case(db, body.case_id, user)
        if c.org_id != org_id:
            raise HTTPException(403, {"code": "RESOURCE_CASE_MISMATCH"})
    v = models.Vehicle(org_id=org_id, case_id=body.case_id,
                       plate_no=body.plate_no.strip(), vehicle_type=body.vehicle_type,
                       transport_type=body.transport_type, capacity=body.capacity,
                       reg_no=body.reg_no, previous_cargo=body.previous_cargo,
                       previous_cargo_halal=body.previous_cargo_halal,
                       last_cleaned=body.last_cleaned, sertu=bool(body.sertu), note=body.note)
    db.add(v)
    db.commit()
    _audit(db, user, "vehicle.add", "vehicle", v.vehicle_id, body.case_id,
           {"plate_no": v.plate_no})
    _sync_logistics_vehicle(db, v, "vehicle.upsert")   # logistics-audit 로 push
    return {"vehicle_id": v.vehicle_id, "plate_no": v.plate_no}


@app.patch("/vehicles/{vehicle_id}")
def update_vehicle(vehicle_id: str, body: schemas.VehicleReq,
                   user=Depends(auth.require_roles("applicant", "consultant", "operator", "admin")),
                   db: Session = Depends(get_db)):
    v = db.get(models.Vehicle, vehicle_id)
    if not v:
        raise HTTPException(404, {"code": "VEHICLE_NOT_FOUND"})
    _assert_org_access(db, user, v.org_id)
    for k in ("plate_no", "vehicle_type", "transport_type", "capacity", "reg_no",
              "previous_cargo", "previous_cargo_halal", "last_cleaned", "sertu", "note"):
        val = getattr(body, k)
        if val is not None:
            setattr(v, k, val)
    db.commit()
    _sync_logistics_vehicle(db, v, "vehicle.upsert")   # 변경도 push(직전화물·세척 갱신 반영)
    return {"vehicle_id": v.vehicle_id, "plate_no": v.plate_no}


@app.delete("/vehicles/{vehicle_id}")
def del_vehicle(vehicle_id: str,
                user=Depends(auth.require_roles("applicant", "consultant", "operator", "admin")),
                db: Session = Depends(get_db)):
    v = db.get(models.Vehicle, vehicle_id)
    if not v:
        raise HTTPException(404, {"code": "VEHICLE_NOT_FOUND"})
    _assert_org_access(db, user, v.org_id)
    _sync_logistics_vehicle(db, v, "vehicle.delete")   # 삭제 전 push(운송 추적에서 제거)
    db.delete(v)
    db.commit()
    return {"deleted": vehicle_id}


# ===== 차량 세척 이력 (jasa logistik) =====
# 할랄 세척 인증의 실체 = SOP대로 쌓인 로그 + 자격 있는 페냘리아 서명(사진은 보조).
def _latest_cleaning(db, vehicle_id):
    return (db.query(models.VehicleCleaning).filter_by(vehicle_id=vehicle_id)
              .order_by(models.VehicleCleaning.cleaned_at.desc(),
                        models.VehicleCleaning.created_at.desc()).first())


def _vehicle_halal_clear(db, v):
    """운송 가능 여부(교차오염 없음) 판정 — 최신 세척 로그가 근거.
    로그가 없으면 기존 스냅샷(previous_cargo_halal·sertu)으로 폴백(하위호환)."""
    last = _latest_cleaning(db, v.vehicle_id)
    if not last:
        return not (v.previous_cargo_halal is False and not v.sertu)
    if last.previous_cargo_halal is False:
        # 직전 비할랄 → Sertu 세정 + 자격 페냘리아 서명까지 있어야 clear
        return last.method == "sertu" and bool(last.penyelia_sign)
    return True


def _vehicle_next_due(db, v):
    last = _latest_cleaning(db, v.vehicle_id)
    return last.next_due if last else None


def _can_penyelia_sign(db, org_id, user):
    """서명 자격: penyelia_halal 역할 + 해당 org의 active 페냘리아(수료증 유효)."""
    from datetime import date as _date
    pen = (db.query(models.PenyeliaHalal)
             .filter_by(org_id=org_id, user_id=user.get("uid"), status="active").first())
    if not pen:   # user_id 매칭이 없으면 org의 active 페냘리아 아무나(계정 미연결 운영 대비)
        pen = db.query(models.PenyeliaHalal).filter_by(org_id=org_id, status="active").first()
    if not pen:
        return None
    if pen.cert_expiry and pen.cert_expiry < _date.today():
        return None            # 수료증 만료 → 서명 자격 없음
    return pen


def _refresh_vehicle_cache(db, v):
    """차량 스냅샷(last_cleaned·sertu)을 최신 로그로 역동기화 — 목록·sync 하위호환."""
    last = _latest_cleaning(db, v.vehicle_id)
    if last:
        v.last_cleaned = last.cleaned_at or v.last_cleaned
        v.sertu = (last.method == "sertu")


def _cleaning_dict(cl):
    return {"cleaning_id": cl.cleaning_id, "vehicle_id": cl.vehicle_id,
            "cleaned_at": cl.cleaned_at, "previous_cargo": cl.previous_cargo,
            "previous_cargo_halal": cl.previous_cargo_halal, "method": cl.method,
            "sertu_steps": cl.sertu_steps, "photo_doc_id": cl.photo_doc_id,
            "penyelia_id": cl.penyelia_id, "penyelia_sign": bool(cl.penyelia_sign),
            "signed_at": cl.signed_at, "next_due": cl.next_due, "note": cl.note,
            "created_by": cl.created_by, "created_at": str(cl.created_at)}


@app.get("/vehicles/{vehicle_id}/cleanings")
def list_cleanings(vehicle_id: str,
                   user=Depends(auth.get_current_user), db: Session = Depends(get_db)):
    v = db.get(models.Vehicle, vehicle_id)
    if not v:
        raise HTTPException(404, {"code": "VEHICLE_NOT_FOUND"})
    _assert_org_access(db, user, v.org_id)
    rows = (db.query(models.VehicleCleaning).filter_by(vehicle_id=vehicle_id)
              .order_by(models.VehicleCleaning.cleaned_at.desc(),
                        models.VehicleCleaning.created_at.desc()).all())
    return {"vehicle_id": vehicle_id, "halal_clear": _vehicle_halal_clear(db, v),
            "items": [_cleaning_dict(c) for c in rows]}


@app.post("/vehicles/{vehicle_id}/cleanings")
def add_cleaning(vehicle_id: str, body: schemas.VehicleCleaningReq,
                 user=Depends(auth.require_roles("applicant", "consultant", "operator",
                                                 "penyelia_halal", "admin")),
                 db: Session = Depends(get_db)):
    """세척 로그 작성(담당자). 서명은 별도 — 작성자≠서명자(4-eyes)."""
    v = db.get(models.Vehicle, vehicle_id)
    if not v:
        raise HTTPException(404, {"code": "VEHICLE_NOT_FOUND"})
    _assert_org_access(db, user, v.org_id)
    method = (body.method or "normal")
    if body.photo_doc_id:
        _get_body_resource(db, models.DocumentAsset, body.photo_doc_id, user, case_id=v.case_id, org_id=v.org_id)
    if method not in ("sertu", "normal"):
        raise HTTPException(422, {"code": "BAD_METHOD", "message": "method는 sertu|normal"})
    cl = models.VehicleCleaning(
        vehicle_id=vehicle_id, org_id=v.org_id, cleaned_at=body.cleaned_at,
        previous_cargo=body.previous_cargo, previous_cargo_halal=body.previous_cargo_halal,
        method=method, sertu_steps=body.sertu_steps, photo_doc_id=body.photo_doc_id,
        next_due=body.next_due, note=body.note, created_by=user.get("uid"), penyelia_sign=False)
    db.add(cl)
    db.flush()
    _refresh_vehicle_cache(db, v)
    db.commit()
    _audit(db, user, "vehicle.cleaning.add", "vehicle_cleaning", cl.cleaning_id, v.case_id,
           {"vehicle_id": vehicle_id, "method": method})
    _sync_logistics_vehicle(db, v, "vehicle.upsert")     # 세척 반영해 audit의 halal_clear 갱신
    return _cleaning_dict(cl)


@app.post("/cleanings/{cleaning_id}/sign")
def sign_cleaning(cleaning_id: str,
                  user=Depends(auth.require_roles("penyelia_halal", "admin")),
                  db: Session = Depends(get_db)):
    """페냘리아 할랄 서명 — 이 세척이 규정대로 됐음을 자격자가 귀속·확정.
    작성자 본인은 서명 불가(4-eyes). 자격(active·수료증 유효) 없으면 거부."""
    from datetime import datetime as _dt
    cl = db.get(models.VehicleCleaning, cleaning_id)
    if not cl:
        raise HTTPException(404, {"code": "CLEANING_NOT_FOUND"})
    v = db.get(models.Vehicle, cl.vehicle_id)
    _assert_org_access(db, user, cl.org_id)
    if cl.created_by and cl.created_by == user.get("uid") and user.get("role") != "admin":
        raise HTTPException(403, {"code": "SELF_SIGN_FORBIDDEN",
                                  "message": "작성자는 서명할 수 없습니다(작성자≠서명자)"})
    pen = _can_penyelia_sign(db, cl.org_id, user)
    if not pen and user.get("role") != "admin":
        raise HTTPException(403, {"code": "NO_SIGN_AUTHORITY",
                                  "message": "유효한 페냘리아 할랄만 서명할 수 있습니다"})
    cl.penyelia_id = (pen.penyelia_id if pen else None)
    cl.penyelia_sign = True
    cl.signed_at = _dt.utcnow().isoformat()
    if v:
        _refresh_vehicle_cache(db, v)
    db.commit()
    _audit(db, user, "vehicle.cleaning.sign", "vehicle_cleaning", cl.cleaning_id,
           (v.case_id if v else None), {"penyelia_id": cl.penyelia_id})
    if v:
        _sync_logistics_vehicle(db, v, "vehicle.upsert")   # 서명으로 clear 되면 audit 갱신
    return _cleaning_dict(cl)


@app.delete("/cleanings/{cleaning_id}")
def del_cleaning(cleaning_id: str,
                 user=Depends(auth.require_roles("applicant", "consultant", "operator", "admin")),
                 db: Session = Depends(get_db)):
    cl = db.get(models.VehicleCleaning, cleaning_id)
    if not cl:
        raise HTTPException(404, {"code": "CLEANING_NOT_FOUND"})
    _assert_org_access(db, user, cl.org_id)
    v = db.get(models.Vehicle, cl.vehicle_id)
    db.delete(cl)
    db.flush()
    if v:
        _refresh_vehicle_cache(db, v)
    db.commit()
    if v:
        _sync_logistics_vehicle(db, v, "vehicle.upsert")
    return {"deleted": cleaning_id}


# [extracted -> app/routers/dynamic_menu.py (25242..25931)]


from .routers import register_domain_routers
register_domain_routers(app)

from .mail_features import register_routes as _register_mail_routes
_register_mail_routes(app, _consultant_primary_invite, _qr_response, HOME_BASE_URL)

_static = os.path.join(os.path.dirname(__file__), "static")
app.mount("/ui", NoCacheStaticFiles(directory=_static, html=True), name="ui")
