"""Domain router extracted from app/main.py (governance_sign)."""
from fastapi import APIRouter

from .. import main as _m

router = APIRouter()
_PRE_KEYS = set(globals()) | {"_PRE_KEYS", "_sync_from_main", "_export_to_main"}


def _sync_from_main():
    g = globals()
    for k, v in _m.__dict__.items():
        if k.startswith("__") or k in ("router", "app"):
            continue
        if k not in g:
            g[k] = v


_sync_from_main()

# ========== 2인 승인(maker-checker) 프레임워크 — 설계서 보강안 §4.3 ==========
MAKER_CHECKER = {
    "consultant.change": {"maker": {"applicant", "penyelia_halal"}, "checker": {"operator", "admin"}, "label": "담당 컨설턴트 변경"},
    "certificate.issue":  {"maker": {"operator"}, "checker": {"fatwa_liaison"}, "label": "인증서 발급"},
    "certificate.revoke": {"maker": {"operator"}, "checker": {"admin"}, "label": "인증서 철회"},
    "preassess.review": {"maker": {"auditor"}, "checker": "co_auditor", "label": "사전심사 판정"},
    "mock_audit.decision": {"maker": {"auditor"}, "checker": "co_auditor", "label": "모의심사 완료"},
    "audit_report.send_fatwa": {"maker": {"auditor"}, "checker": "co_auditor", "label": "샤리아 상정"},
    "eligibility.verdict": {"maker": {"auditor"}, "checker": "co_auditor", "label": "인증 가능 판정"},
}

TWO_PERSON_ACTIONS = {"preassess.review", "mock_audit.decision", "audit_report.send_fatwa", "eligibility.verdict"}


def _checker_roles(rule):
    x = rule.get("checker", set())
    return ["co_auditor"] if isinstance(x, str) else sorted(x)


def _case_main_auditor_uid(db, c):
    return _m._ops_latest_assignment(db, [c.case_id]).get(c.case_id, {}).get("auditor_id")


def _case_co_auditor_uids(db, case_id):
    rows = db.query(models.CaseAuditor).filter_by(case_id=case_id, role="co").all()
    return {r.user_id for r in rows}


def _two_person_strict():
    """GLHAC_TWO_PERSON=strict — 켜는 조건·방법은 docs/운영_배포_가이드.md '2인 확인 strict'."""
    return os.environ.get("GLHAC_TWO_PERSON", "") == "strict"


def _two_person_gate(db, c, user, action_type, payload):
    cos = _m._case_co_auditor_uids(db, c.case_id)
    strict = _m._two_person_strict() or action_type == "audit_report.send_fatwa"
    if user["role"] == "auditor" and user["uid"] in cos:
        raise HTTPException(403, {"code": "NOT_MAIN_AUDITOR", "hint": "서브 오디터는 열람·확인만 할 수 있습니다."})
    # strict 에서는 역할과 무관하게 2인 확인한다 — 비 strict 는 종전처럼 즉시 실행.
    if user["role"] != "auditor" and not strict:
        return None
    if not cos:
        if strict:
            raise HTTPException(409, {"code": "CO_AUDITOR_REQUIRED"})
        return None
    dup = db.query(models.ApprovalRequest).filter_by(
        action_type=action_type, case_id=c.case_id, status="pending").first()
    if dup:
        raise HTTPException(409, {"code": "APPROVAL_PENDING", "approval_id": dup.id})
    reason = payload.get("reason") or payload.get("note")
    ar = models.ApprovalRequest(
        action_type=action_type, case_id=c.case_id, org_id=c.org_id,
        reason=reason or None, payload=dict(payload),
        requested_by=user["uid"], requester_role=user["role"],
        requester_name=user.get("username"))
    db.add(ar)
    sm.record_event(db, c, c.status, c.status, action_type + ".requested",
                    user["role"], user["uid"], {"approval_id": ar.id, "reason": reason or None})
    rule = _m.MAKER_CHECKER.get(action_type, {})
    label = rule.get("label") or action_type
    _m._notify(db, c, "two_person.requested", "서브 오디터 확인 요청 — " + label,
            body=(user.get("username") or "") + " 님의 " + label + " 처리가 서브 오디터 확인을 기다립니다.",
            role="auditor")
    db.commit()
    return {"ok": True, "pending": True, "approval_id": ar.id, "action_type": action_type,
            "status": c.status, "message": "서브 오디터 확인 대기 — 확인 후 실행됩니다."}


def _do_preassess_review(db, c, actor, body):
    # 전용판 finalize는 gate 없이 이 함수를 호출하며, 잠금 뒤 검증·공개한다.
    from . import preassess_edition as pe
    edition_review = pe.enabled() and bool(body.get("pe_draft_id"))
    if edition_review:
        c = _m._lock_case(db, c.case_id)
        pe.validate_finalization(db, c, actor, body)
    verdict = body["verdict"]
    sections = body.get("sections") or {}
    sm.record_event(db, c, c.status, c.status, "preassess.review", actor["role"], actor["uid"],
                    {"sections": sections, "verdict": verdict, "note": (body.get("note") or "").strip()})
    advanced = False
    client_notice = None
    if edition_review:
        pe.record_finalization(db, c, actor, body)
    elif verdict == "reject":   # SRS PRE-10: 불가 → 사유 통지, 보완 후 재신청(새 사전심사 건)
        for _r in ("client", "consultant"):
            notice = _m._notify(db, c, "preassess.reject", "AI 사전심사 결과 — 불가", body="사유: " + (body.get("note") or ""), role=_r)
            if _r == "client":
                client_notice = notice
    if not pe.enabled():
        from copy import deepcopy
        from datetime import timezone
        # 실제 확정 지점에서 스냅샷을 남긴다. 재시도는 현재 케이스·판정을 다시 읽지 않는다.
        reviewed_at = datetime.now(timezone.utc)
        lang = _m._problem_documents_language(db, c, "applicant")
        params = {"verdict": verdict, "sections": deepcopy(sections), "note": (body.get("note") or "").strip(),
                  "reviewed_at": reviewed_at.isoformat(), "company": c.company_name,
                  "document_no": "PA-" + reviewed_at.astimezone(timezone(timedelta(hours=9))).strftime("%Y%m%d-%H%M%S") + "-" + c.case_id[:8]}
        requests = _m._preassess_doc_requests(db, c.case_id)
        resubmit = _m._preassess_resubmit_latest(db, c.case_id)
        if requests and (not resubmit or requests[-1]["at"] > resubmit["at"]):
            from ..notice_mail import request_items
            request = requests[-1]
            message = request.get("message")
            params["doc_request"] = {"items": request_items(request.get("items")),
                                     "message": message if isinstance(message, str) else ""}
        if client_notice is None:
            client_notice = _m._notify(db, c, "preassess.result", role="client", channels=["inapp", "email"])
        else:
            client_notice.channels = list(dict.fromkeys([*(client_notice.channels or ["inapp"]), "email"]))
        client_notice.payload = {"key": "preassess.result", "params": params, "lang": lang}
        # 보낸 글자 본문도 판정 시점의 수신 언어로 고정한다.
        client_notice.title, client_notice.body = _m.notify_text(client_notice, lang)
    if verdict == "ready" and not edition_review:
        advanced = _m._auto_advance(db, c, "consultant_review", actor, "preassess.review.auto")
    db.commit()
    return {"ok": True, "verdict": verdict,
            "transitioned_to": "consultant_review" if advanced else None, "status": c.status}


def _do_mock_audit_decide(db, c, actor, body):
    result = body["result"]
    sm.record_event(db, c, c.status, c.status, "mock_audit.decision", actor["role"], actor["uid"],
                    {"result": result, "reason": body.get("reason") or ""})
    transitioned_to = None
    blockers = []
    mapping = _m._MOCK_NEXT.get(c.status)
    for _hop in range(2):
        if not mapping:
            break
        target = mapping[0] if result == "pass" else mapping[1]
        if not target:
            break
        ok, blk = sm.can_transition(db, c, target)
        if not ok:
            blockers = blk
            break
        frm = c.status
        sm.apply_side_effects(c, target)
        c.status = target
        sm.record_event(db, c, frm, target, "mock_audit." + result, actor["role"], actor["uid"],
                        {"reason": body.get("reason") or ""})
        transitioned_to = target
        if result != "pass" or target != "document_pre_audit_in_review":
            break
        mapping = _m._MOCK_NEXT.get(c.status)
    if result == "pass":
        import json as _json
        _g16 = _m._save_gendoc(db, c, "mock_audit_notice", _json.dumps({"doc": "D-16", "title": "모의심사 결과 통지서", "company_name": c.company_name,
                            "case_id": c.case_id, "result": "pass", "transitioned_to": transitioned_to,
                            "issued_at": datetime.utcnow().isoformat(), "issued_by": actor.get("username")}, ensure_ascii=False), actor, status="final")
        for _r in ("client", "consultant"):
            _m._notify(db, c, "mock_audit.notice", "모의심사 결과 통지 (D-16) — 통과", body="준비 서류 사전 점검이 완료되었습니다. 현장심사 일정을 조율합니다.", role=_r)
    db.commit()
    return {"ok": True, "result": result, "transitioned_to": transitioned_to,
            "status": c.status, "blockers": blockers}


def _do_send_fatwa(db, c, actor, body):
    missing, ctx = _m._fatwa_gate_check(db, c)
    if missing:
        raise HTTPException(409, {"code": "FATWA_GATE_BLOCKED", "missing": missing})
    if body.get("review_basis") != ctx["review_basis"]:
        raise HTTPException(409, {"code": "STALE_REVIEW_APPROVAL"})
    ar = db.get(models.ApprovalRequest, body.get("approval_id")) if body.get("approval_id") else None
    confirmed = _m._audit_report_event_latest(db, c.case_id, "two_person.confirmed") or {}
    if (not ar or ar.case_id != c.case_id or ar.action_type != "audit_report.send_fatwa"
            or ar.requested_by != actor["uid"] or confirmed.get("approval_id") != ar.id
            or confirmed.get("main") != actor["uid"] or not confirmed.get("sub")
            or confirmed["sub"] == actor["uid"]):
        raise HTTPException(409, {"code": "SEND_APPROVAL_REQUIRED"})
    ok, blockers = ((True, []) if c.status == "fatwa_review" else sm.can_transition(db, c, "fatwa_review"))
    if not ok:
        raise HTTPException(409, {"code": "TRANSITION_BLOCKED", "blockers": blockers})
    d17 = _m._issue_canonical_d17(db, c, actor)
    d18 = _m._issue_final_package_d18(db, c, actor, d17)
    target = "fatwa_review"
    frm = c.status
    sm.apply_side_effects(c, target)
    c.status = target
    sm.record_event(db, c, frm, target, "audit_report.send_fatwa", actor["role"], actor["uid"],
                    {"gate": "passed", "gen_doc_id": ctx.get("gen_doc_id"),
                     "review_basis": ctx["review_basis"], "approval_id": ar.id,
                     "canonical_version": d17["version"], "d18_gen_doc_id": d18["gen_doc_id"]})
    transitioned_to = target
    _m._notify(db, c, "audit_report.send_fatwa", "파트와 상정 — 현장심사 보고서",
            body="현장심사 보고서(영문 정본 + 인니어·한국어 번역본)와 취합본이 상정되었습니다.", role="fatwa_liaison")
    db.commit()
    return {"ok": True, "transitioned_to": transitioned_to, "gate": "passed",
            "canonical": d17, "final_package": d18}


def _create_approval(db, action_type, c, user, reason):
    """maker의 승인요청 생성(pending). 동일 케이스·액션의 중복 pending 방지."""
    c = _m._guard_case_mutation(db, c.case_id, allow_closed=action_type == "certificate.revoke")
    dup = db.query(models.ApprovalRequest).filter_by(
        action_type=action_type, case_id=c.case_id, status="pending").first()
    if dup:
        if action_type in ("certificate.issue", "certificate.revoke") and dup.requested_by == user["uid"] and dup.reason == (reason or None):
            response = _m._approval_response(dup)
            db.rollback()
            return response
        raise HTTPException(409, {"code": "APPROVAL_PENDING", "approval_id": dup.id})
    ar = models.ApprovalRequest(
        action_type=action_type, case_id=c.case_id, org_id=c.org_id,
        reason=reason or None, payload={"reason": reason or None, **(
            {"review_subject": sm.review_subject(db, c), "review_approval": _m._issue_review_approval(db, c)}
            if action_type == "certificate.issue" else {})},
        requested_by=user["uid"], requester_role=user["role"],
        requester_name=user.get("username"))
    db.add(ar)
    db.flush()
    sm.record_event(db, c, c.status, c.status, action_type + ".requested",
                    user["role"], user["uid"], {"approval_id": ar.id, "reason": reason or None})
    db.commit()
    return _m._approval_response(ar)


def _issue_review_approval(db, c):
    action = "committee.approve" if c.pathway == "self_declare" else "fatwa.final_approve"
    return (_m._audit_report_event_latest(db, c.case_id, action) or {}).get("event_id")


def _approval_response(ar):
    rule = _m.MAKER_CHECKER.get(ar.action_type, {})
    return {"approval_id": ar.id, "status": ar.status, "action_type": ar.action_type,
            "checker_roles": _m._checker_roles(rule),
            "message": "2인 승인 대기 — 승인자 확인 후 %s이(가) 실행됩니다." % (rule.get("label") or ar.action_type)}


def _check_checker(db, ar, user):
    """checker 자격 검증 — 역할 매핑 + self-approval 금지(설계서 §4.3)."""
    rule = _m.MAKER_CHECKER.get(ar.action_type)
    if not rule:
        raise HTTPException(400, {"code": "UNKNOWN_ACTION"})
    if user["uid"] == ar.requested_by:
        raise HTTPException(403, {"code": "SELF_APPROVAL_FORBIDDEN"})
    checker = rule["checker"]
    # strict: admin 이 co_auditor 확인자 자리를 늘 통과하지 못한다 — 그 케이스의 공동 오디터만 두 번째 확인자.
    # (인증서 발급·철회는 maker≠checker 를 위 uid 비교가 이미 강제한다.)
    if user["role"] != "admin" or (_m._two_person_strict() and checker == "co_auditor"):
        if checker == "co_auditor":
            if user["uid"] not in _m._case_co_auditor_uids(db, ar.case_id):
                raise HTTPException(403, {"code": "NOT_A_CHECKER", "required": ["co_auditor"]})
        elif user["role"] not in checker:
            raise HTTPException(403, {"code": "NOT_A_CHECKER", "required": sorted(checker)})


def _exec_approved(db, ar, user):
    """승인된 요청의 실제 액션 실행 — 액션별 본체 함수로 디스패치. checker는 인증기관 역할이라 org 무관 접근."""
    c = db.get(models.CaseApplication, ar.case_id)
    if not c:
        raise HTTPException(404, {"code": "CASE_NOT_FOUND", "case_id": ar.case_id})
    if ar.action_type in _m.TWO_PERSON_ACTIONS:
        sm.record_event(db, c, c.status, c.status, "two_person.confirmed", user["role"], user["uid"],
                        {"approval_id": ar.id, "action": ar.action_type,
                         "main": ar.requested_by, "sub": user["uid"]})
        actor = {"uid": ar.requested_by, "role": ar.requester_role or "auditor",
                 "username": ar.requester_name}
        if ar.action_type == "preassess.review":
            return _m._do_preassess_review(db, c, actor, ar.payload or {})
        if ar.action_type == "mock_audit.decision":
            return _m._do_mock_audit_decide(db, c, actor, ar.payload or {})
        if ar.action_type == "audit_report.send_fatwa":
            return _m._do_send_fatwa(db, c, actor, {**(ar.payload or {}), "approval_id": ar.id})
        if ar.action_type == "eligibility.verdict":
            return _m._do_eligibility_verdict(db, c, actor, ar.payload or {})
    if ar.action_type == "consultant.change":
        p = ar.payload or {}
        o = db.get(models.Org, p.get("org_id") or c.org_id)
        if not o:
            o = models.Org(org_id=p.get("org_id") or c.org_id, name=c.company_name or "")
            db.add(o)
            db.flush()
        pref = (p.get("preferred_consultant") or "").strip()
        if not pref:
            return {"ok": True, "changed": False}
        cu = _m._resolve_consultant(db, pref)
        before = o.consultant_id
        o.consultant_id = cu.user_id
        o.consultant_linked_at = datetime.utcnow()
        sm.record_event(db, c, c.status, c.status, "consultant.changed", user["role"], user["uid"],
                        {"before": before, "after": cu.user_id, "approval_id": ar.id})
        _m._notify(db, c, "consultant.changed", "담당 컨설턴트 변경 완료", body="새 담당: " + (cu.username or ""), role="client")
        db.commit()
        return {"ok": True, "changed": True, "consultant_id": cu.user_id}
    reason = (ar.payload or {}).get("reason")
    if ar.action_type == "certificate.issue":
        _m._issue_guards(db, c, ar.case_id)   # 발급 재검증(요청 후 상태 변동 대비)
        if ((ar.payload or {}).get("review_subject") != sm.review_subject(db, c)
                or (ar.payload or {}).get("review_approval") != _m._issue_review_approval(db, c)):
            raise HTTPException(409, {"code": "STALE_REVIEW_APPROVAL"})
        return _m._do_issue_certificate(db, c, user, reason, commit=False)
    if ar.action_type == "certificate.revoke":
        return _m._do_revoke_certificate(db, c, user, reason, commit=False)
    raise HTTPException(400, {"code": "UNKNOWN_ACTION", "action": ar.action_type})


@router.get("/approvals")
def list_approvals(status: str = "pending", user=Depends(auth.get_current_user),
                   db: Session = Depends(get_db)):
    """승인 요청 목록(기본 pending) — 각 항목에 내가 결정 가능한지(can_decide) 표시."""
    q = db.query(models.ApprovalRequest)
    if status:
        q = q.filter_by(status=status)
    rows = q.order_by(models.ApprovalRequest.created_at.desc()).limit(200).all()
    co_map = {}
    for r in db.query(models.CaseAuditor).filter_by(role="co").all():
        co_map.setdefault(r.case_id, set()).add(r.user_id)
    if user["role"] == "auditor":
        rows = [ar for ar in rows if ar.requested_by == user["uid"] or user["uid"] in co_map.get(ar.case_id, set())]
    elif user["role"] not in ("operator", "admin", "fatwa_liaison"):
        # applicant, consultant 등: 자신이 접근 가능한 케이스만 (A5)
        filtered = []
        for ar in rows:
            if not ar.case_id:
                continue  # case_id 없으면 제외
            try:
                _m._get_case(db, ar.case_id, user)
                filtered.append(ar)
            except HTTPException:
                pass  # 접근 불가면 제외
        rows = filtered
    out = []
    for ar in rows:
        rule = _m.MAKER_CHECKER.get(ar.action_type, {})
        checker = rule.get("checker", set())
        if checker == "co_auditor":
            is_checker = ((user["role"] == "admin" and not _m._two_person_strict())
                          or user["uid"] in co_map.get(ar.case_id, set()))
        else:
            is_checker = (user["role"] == "admin" or user["role"] in checker)
        can_decide = is_checker and user["uid"] != ar.requested_by and ar.status == "pending"
        c = db.get(models.CaseApplication, ar.case_id) if ar.case_id else None
        out.append({
            "approval_id": ar.id, "action_type": ar.action_type, "label": rule.get("label"),
            "case_id": ar.case_id, "company_name": (c.company_name if c else None),
            "reason": ar.reason, "status": ar.status,
            "requested_by": ar.requested_by, "requester_role": ar.requester_role,
            "requester_name": ar.requester_name,
            "created_at": ar.created_at.isoformat() if ar.created_at else None,
            "decided_by": ar.decided_by, "decider_name": ar.decider_name,
            "decision_reason": ar.decision_reason,
            "decided_at": ar.decided_at.isoformat() if ar.decided_at else None,
            "checker_roles": _m._checker_roles(rule),
            "payload": ar.payload, "two_person": ar.action_type in _m.TWO_PERSON_ACTIONS,
            "can_decide": can_decide})
    return out


def _claim_approval(db, approval_id, user, decision, reason=None):
    """케이스 → 요청 행 순서로 잠그고 pending 결정권을 조건부 UPDATE로 단독 확보."""
    ar = db.get(models.ApprovalRequest, approval_id)
    if not ar:
        raise HTTPException(404, {"code": "APPROVAL_NOT_FOUND"})
    if ar.case_id:
        if ar.action_type == "certificate.revoke" and decision == "approved":
            _m._lock_renewal_lineage(db, ar.case_id)
        _m._guard_case_mutation(db, ar.case_id, allow_closed=ar.action_type == "certificate.revoke")
    else:
        lock_chain_tail(db, "approval:" + approval_id)
    ar = db.get(models.ApprovalRequest, approval_id, populate_existing=True, with_for_update=True)
    if ar.status != "pending":
        raise HTTPException(409, {"code": "ALREADY_DECIDED", "status": ar.status})
    if decision == "cancelled":
        if user["role"] != "admin" and ar.requested_by != user["uid"]:
            raise HTTPException(403, {"code": "NOT_REQUESTER"})
    else:
        _m._check_checker(db, ar, user)
    reason = (reason or "").strip() or None
    if decision == "rejected" and ar.action_type in _m.TWO_PERSON_ACTIONS and not reason:
        raise HTTPException(422, {"code": "OPINION_REQUIRED"})
    changed = (db.query(models.ApprovalRequest).filter_by(id=approval_id, status="pending")
               .update({"status": decision, "decided_by": user["uid"],
                        "decider_role": user["role"], "decider_name": user.get("username"),
                        "decided_at": datetime.utcnow(), "decision_reason": reason},
                       synchronize_session=False))
    if changed != 1:
        raise HTTPException(409, {"code": "ALREADY_DECIDED"})
    db.refresh(ar)
    return ar


@router.post("/approvals/{approval_id}/approve")
def approve_request(approval_id: str, body: schemas.ApprovalDecisionReq = schemas.ApprovalDecisionReq(),
                    user=Depends(auth.get_current_user), db: Session = Depends(get_db)):
    """승인(checker) — 자격 검증(역할+self-approval 금지) 후 실제 액션 실행."""
    ar = _m._claim_approval(db, approval_id, user, "approved", body.reason)
    try:
        result = _m._exec_approved(db, ar, user)
        ar.result = result
        db.commit()   # 인증서·케이스·승인 결정·감사 기록을 한 번에 확정
    except Exception:
        db.rollback()
        raise
    if ar.action_type == "certificate.issue":
        c = db.get(models.CaseApplication, ar.case_id)
        cert = _m._own_cert(db, ar.case_id)
        _m._sync_logistics_cert(db, c, cert, "certificate.issued")
    return {"approval_id": ar.id, "status": "approved", "result": result}


@router.post("/approvals/{approval_id}/reject")
def reject_request(approval_id: str, body: schemas.ApprovalDecisionReq = schemas.ApprovalDecisionReq(),
                   user=Depends(auth.get_current_user), db: Session = Depends(get_db)):
    """거절(checker) — 자격 검증 후 요청 기각(실행 안 됨)."""
    ar = _m._claim_approval(db, approval_id, user, "rejected", body.reason)
    c = db.get(models.CaseApplication, ar.case_id) if ar.case_id else None
    if c:
        two_person = ar.action_type in _m.TWO_PERSON_ACTIONS
        sm.record_event(db, c, c.status, c.status,
                        ar.action_type + (".returned" if two_person else ".rejected"),
                        user["role"], user["uid"], {"approval_id": ar.id, "reason": ar.decision_reason})
        if two_person:
            rule = _m.MAKER_CHECKER.get(ar.action_type, {})
            label = rule.get("label") or ar.action_type
            _m._notify(db, c, "two_person.returned", "서브 오디터 되돌림 — " + label,
                    body="의견: " + (ar.decision_reason or ""), role="auditor")
    db.commit()
    return {"approval_id": ar.id, "status": "rejected", "reason": ar.decision_reason}


@router.post("/approvals/{approval_id}/cancel")
def cancel_request(approval_id: str,
                   user=Depends(auth.get_current_user), db: Session = Depends(get_db)):
    """요청자 본인 또는 admin — pending 요청 취소."""
    ar = _m._claim_approval(db, approval_id, user, "cancelled")
    c = db.get(models.CaseApplication, ar.case_id) if ar.case_id else None
    if c:
        sm.record_event(db, c, c.status, c.status, ar.action_type + ".cancelled",
                        user["role"], user["uid"], {"approval_id": ar.id})
    db.commit()
    return {"approval_id": ar.id, "status": "cancelled"}


def _issue_ready_states():
    """인증서 발급이 정당한 직전 상태 — 전이표에서 끌어온다(표가 바뀌면 같이 따라간다)."""
    return {frm for frm, tos in sm.TRANSITIONS.items() if "certificate_issued" in tos}


def _issue_guards(db, c, case_id):
    """인증서 발급 사전조건(§4.2) — 심사 단계 도달·fatwa 승인·스코프 동결·결제완료·
    미해결 Major NC 없음·문서 all-approved. 위반 시 409.

    상태 검사가 빠져 있었다. 그래서 현장심사를 거치지 않은 케이스에도 인증서가 나갔고
    (실측: consultant_review 상태에서 발급됨), 발급 함수의 상태 전이는 조용히 건너뛰어져
    '인증서는 있는데 진행 단계는 심사 중'인 케이스가 남았다. 인증기관 제품에서 이건
    서류상 앞뒤가 안 맞는 상태다."""
    c = _m._guard_case_mutation(db, case_id)
    _m._assert_no_live_certificate(db, case_id)
    sm.lock_scope(db, c)
    ready = _m._issue_ready_states()
    if c.status not in ready and c.status != "certificate_issued":
        raise HTTPException(409, {"code": "STATE_NOT_READY", "status": c.status,
                                  "need": sorted(ready),
                                  "hint": "심사·판정 단계를 마쳐야 발급할 수 있습니다"})
    if c.fatwa_status != "approved":
        raise HTTPException(409, {"code": "FATWA_NOT_APPROVED"})
    if not c.scope_frozen:
        raise HTTPException(409, {"code": "SCOPE_NOT_FROZEN"})
    _m._assert_measurements_pass(db, case_id)
    # draft는 아직 청구 전 상태이므로 미결로 세지 않음 (분할 청구 A1)
    if db.query(models.Invoice).filter(models.Invoice.case_id == case_id,
                                       models.Invoice.status.notin_(sm.INVOICE_SETTLED | {"draft"})).count() > 0:
        raise HTTPException(409, {"code": "PAYMENT_PENDING"})
    # 미결제 인보이스만 막아서, 인보이스가 0건이면 돈 한 푼 없이 발급됐다(감사 K4).
    # 정규 경로는 확정 결제(paid) 인보이스가 최소 1건 있어야 한다. 자기선언(SEHATI)은 무상이라 제외.
    if c.pathway != "self_declare" and db.query(models.Invoice).filter(
            models.Invoice.case_id == case_id, models.Invoice.status == "paid").count() == 0:
        raise HTTPException(409, {"code": "NO_PAYMENT", "message": "결제가 확정되지 않았습니다"})
    receipts = _m._guard_invoice_receipts(db, c)
    if receipts:
        raise HTTPException(409, {"code": "PAYMENT_PENDING", "blockers": receipts})
    _m._assert_certification_basis(db, c)


def _assert_certification_basis(db, c):
    """발급 요청·승인·재활성화 공통: 현재 안전성과 실제 심의 근거를 재검증한다."""
    case_id = c.case_id
    sm.lock_scope(db, c)
    _m._assert_materials_safe(db, c)
    if c.fatwa_status != "approved":
        raise HTTPException(409, {"code": "FATWA_NOT_APPROVED"})
    if not c.scope_frozen:
        raise HTTPException(409, {"code": "SCOPE_NOT_FROZEN"})
    _m._assert_frozen_scope_matches(db, c)
    _m._assert_measurements_pass(db, case_id)
    product_blockers = sm.guard_product_materials(db, c)
    if product_blockers:
        raise HTTPException(409, product_blockers[0])
    if sm.open_major_nc(db, case_id) > 0:
        raise HTTPException(409, {"code": "UNRESOLVED_MAJOR_NC"})
    bad_docs = (db.query(models.DocumentAsset)
                .filter(models.DocumentAsset.case_id == case_id,
                        models.DocumentAsset.review_status.in_(("rejected", "rework"))).count())
    if bad_docs > 0:
        raise HTTPException(409, {"code": "DOCUMENTS_NOT_APPROVED", "unresolved": bad_docs})
    if c.pathway == "self_declare":
        blockers = sm.guard_committee_materials(db, c)
        if blockers:
            raise HTTPException(409, {"code": "SELF_DECLARE_INELIGIBLE", "blockers": blockers})
        approval = _m._audit_report_event_latest(db, case_id, "committee.approve") or {}
        if approval.get("review_subject") != sm.review_subject(db, c):
            raise HTTPException(409, {"code": "STALE_REVIEW_APPROVAL"})
    else:
        missing, context = _m._fatwa_gate_check(db, c, dispatched=True)
        if missing:
            raise HTTPException(409, {"code": "FATWA_GATE_BLOCKED", "missing": missing})
        final = _m._audit_report_event_latest(db, case_id, "fatwa.final_approve") or {}
        if final.get("review_basis") != context["review_basis"]:
            raise HTTPException(409, {"code": "STALE_REVIEW_APPROVAL"})
        if _m._fatwa_srs(db) or _m._fatwa_committee(db, c.org_id):
            tally = _m._fatwa_tally(db, case_id)
            if not (tally.get("quorum_met") and tally.get("signatures_ok") and tally.get("result") == "passed"):
                raise HTTPException(409, {"code": "FATWA_QUORUM_NOT_MET"})


def _sync_logistics_cert(db, c, cert, event):
    """물류 인증서 상태를 logistics-audit 로 push한다(best-effort).

    · 제품 인증서는 대상이 아니다(물류만).
    · GLHAC_LOGISTICS_WEBHOOK_URL 미설정이면 보내지 않고 IntegrationEvent 에 pending 으로
      남긴다 — 나중에 재전송할 근거가 된다.
    · 전송 실패해도 발급/상태변경 자체는 되돌리지 않는다. 인증의 정본은 v3 이고,
      logistics-audit 은 그 사본을 참조할 뿐이다(끊겨도 v3 는 정확하다).
    """
    if (c.scheme or "product") != "logistics":
        return
    import json as _json, hmac as _hmac, hashlib as _hl, urllib.request as _rq
    payload = {
        "event": event,                                  # issued|suspended|withdrawn|reactivated
        "certificate_no": cert.certificate_no,
        "org_id": c.org_id, "case_id": c.case_id,
        "company_name": c.company_name,
        "jasa": cert.frozen_jasa or c.logistics_scope or [],
        "status": cert.status,
        "valid_from": cert.issue_date, "valid_to": cert.expiry_date,
    }
    raw = _json.dumps(payload, ensure_ascii=False, sort_keys=True).encode("utf-8")
    ev = models.IntegrationEvent(
        provider="logistics_audit", event_type=event, external_id=cert.certificate_no,
        idempotency_key="logi:%s:%s" % (cert.certificate_no, event),
        case_id=c.case_id, payload=payload,
        request_hash=_hl.sha256(raw).hexdigest(), status="pending")
    ok, err, resp_hash = _m._post_logistics_payload(payload)
    if ok:
        ev.status = "processed"; ev.response_hash = resp_hash
        cert.synced_at = datetime.now().isoformat()
    else:
        ev.status = "failed" if os.environ.get("GLHAC_LOGISTICS_WEBHOOK_URL") else "pending"
        ev.last_error = err
    db.add(ev)
    db.commit()


def _logistics_url(kind="cert"):
    """logistics-audit 수신 URL. 차량은 인증서 URL에서 경로만 바꿔 유도한다."""
    base = os.environ.get("GLHAC_LOGISTICS_WEBHOOK_URL")
    if not base:
        return None
    if kind == "vehicle":
        return base.replace("/certs/logistics-sync", "/vehicles/sync")
    return base


def _post_logistics_payload(payload, url=None):
    """payload 를 logistics-audit 로 보낸다. (성공?, 에러문구, 응답해시) 반환.

    url 미지정이면 인증서 URL(GLHAC_LOGISTICS_WEBHOOK_URL). 미설정이면 전송 보류.
    """
    import json as _json, hmac as _hmac, hashlib as _hl, urllib.request as _rq
    url = url or os.environ.get("GLHAC_LOGISTICS_WEBHOOK_URL")
    if not url:
        return (False, "GLHAC_LOGISTICS_WEBHOOK_URL 미설정 — 전송 보류", None)
    raw = _json.dumps(payload, ensure_ascii=False, sort_keys=True).encode("utf-8")
    # 서명 키 — logistics-audit 과 공유할 전용 시크릿이 있으면 그걸, 없으면 앱 시크릿.
    _sec = os.environ.get("GLHAC_LOGISTICS_WEBHOOK_SECRET")
    _key = _sec.encode("utf-8") if _sec else auth.SECRET
    sig = _hmac.new(_key, raw, _hl.sha256).hexdigest()
    try:
        req = _rq.Request(url, data=raw, method="POST",
                          headers={"Content-Type": "application/json",
                                   "X-GLHAC-Signature": sig})
        resp = _rq.urlopen(req, timeout=5)
        return (True, None, _hl.sha256(resp.read() or b"").hexdigest())
    except Exception as e:  # noqa: BLE001 — 연동 실패는 호출자를 막지 않는다
        return (False, str(e)[:200], None)


def _sync_logistics_vehicle(db, v, event):
    """차량·컨테이너 상태를 logistics-audit 로 push(best-effort).

    차량은 org 자산이라 인증서와 달리 case 가 없을 수 있다 — org 로 회사명을 유도한다.
    직전 화물 할랄 여부·Sertu 는 운송 추적(gate)이 교차오염을 판정하는 근거다.
    전송 실패해도 등록/수정은 되돌리지 않는다(정본은 v3).
    """
    import hashlib as _hl, json as _json
    org = db.get(models.Org, v.org_id)
    company = (org.name if org else None)
    if not company and v.case_id:            # org 레코드 없으면 케이스 회사명으로 폴백
        _cs = db.get(models.CaseApplication, v.case_id)
        company = _cs.company_name if _cs else None
    if not company:                          # 그래도 없으면 org_id 라도(매칭 키 보장)
        company = v.org_id
    payload = {
        "event": event,                          # vehicle.upsert | vehicle.delete
        "org_id": v.org_id, "vehicle_id": v.vehicle_id,
        "company_name": company,
        "plate_no": v.plate_no, "vehicle_type": v.vehicle_type,
        "transport_type": v.transport_type, "capacity": v.capacity, "reg_no": v.reg_no,
        "previous_cargo": v.previous_cargo, "previous_cargo_halal": v.previous_cargo_halal,
        "last_cleaned": v.last_cleaned, "sertu": bool(v.sertu),
        "halal_clear": _m._vehicle_halal_clear(db, v),   # 최신 세척 로그 기준 판정(스냅샷 아님)
    }
    _lc = _m._latest_cleaning(db, v.vehicle_id)
    payload["last_cleaning"] = ({
        "cleaned_at": _lc.cleaned_at, "method": _lc.method,
        "penyelia_sign": bool(_lc.penyelia_sign), "next_due": _lc.next_due,
    } if _lc else None)
    raw = _json.dumps(payload, ensure_ascii=False, sort_keys=True).encode("utf-8")
    ev = models.IntegrationEvent(
        provider="logistics_audit", event_type=event, external_id=v.plate_no,
        idempotency_key="veh:%s:%s" % (v.vehicle_id, event),
        case_id=v.case_id, payload=payload,
        request_hash=_hl.sha256(raw).hexdigest(), status="pending")
    ok, err, resp_hash = _m._post_logistics_payload(payload, _m._logistics_url("vehicle"))
    if ok:
        ev.status = "processed"; ev.response_hash = resp_hash
    else:
        ev.status = "failed" if _m._logistics_url("vehicle") else "pending"
        ev.last_error = err
    db.add(ev)
    db.commit()


def _next_logistics_cert_no(db):
    """물류 인증서 번호 — GLHAC-HL-YYYYMMDD-NNNNN. 당일 시퀀스로 채번한다."""
    ymd = datetime.now().strftime("%Y%m%d")
    prefix = "GLHAC-HL-" + ymd + "-"
    n = (db.query(models.HalalCertificate)
         .filter(models.HalalCertificate.certificate_no.like(prefix + "%")).count())
    return "%s%05d" % (prefix, n + 1)


def _do_issue_certificate(db, c, user, reason=None, *, commit=True):
    """실제 인증서 발급 실행(가드 통과 후). user=실행자(2인승인 시 승인자). 설계서 §6·§S3-3."""
    c, cert = _m._mutate_certificate(db, c.case_id, "issue", reason)
    case_id = c.case_id
    today = date.today()
    try:
        expiry = date(today.year + 4, today.month, today.day)
    except ValueError:
        expiry = date(today.year + 4, today.month, 28)
    is_logi = (c.scheme or "product") == "logistics"
    if is_logi:
        # 물류 인증서 — scope 는 제품명이 아니라 jasa(보관·포장·유통)다.
        scope = list(c.logistics_scope or [])
    else:
        scope = [p.name for p in db.query(models.Product).filter_by(case_id=case_id)]
    cert.scope, cert.issue_date, cert.expiry_date = scope, str(today), str(expiry)
    cert.certificate_no = _m._next_logistics_cert_no(db) if is_logi else ("HC-" + cert.id[:8].upper())
    import secrets as _secrets
    cert.qr_token = _secrets.token_urlsafe(24)   # §6.4 공개 검증 토큰
    # 상태 전이 — certificate_issued는 보호상태(raw transition 금지). 이 전용 함수가 소유.
    frm = c.status
    if "certificate_issued" in sm.TRANSITIONS.get(c.status, set()):
        changed = (db.query(models.CaseApplication).filter_by(case_id=case_id, status=frm)
                   .update({"status": "certificate_issued"}, synchronize_session=False))
        if changed != 1:
            raise HTTPException(409, {"code": "CONCURRENT_REQUEST"})
        db.refresh(c, ["status"])
    # SRS CRT-02: 인증서 발급 시점 회차(stage=certificate, draft)를 청구·입금 고지
    for _e in db.query(models.WorkflowEvent).filter_by(case_id=c.case_id, action="invoice.installment").all():
        if (_e.payload or {}).get("stage") == "certificate":
            _inv = db.get(models.Invoice, (_e.payload or {}).get("invoice_id"))
            if _inv and _inv.status == "draft":
                _m._send_notice(db, c, "payment_due", user, invoice=_inv, auto=True)
    _issue_payload = {"certificate_no": cert.certificate_no, "reason": (reason or "").strip() or None,
                      "identity_snapshot": {"company_name": c.company_name, "scheme": c.scheme or "product"}}
    _issue_payload.update(_m._tsa_meta(cert.certificate_no or str(cert.id)))   # P3d: TSA configured 시만 병기(미설정 불변)
    sm.record_event(db, c, frm, c.status, "certificate.issue", "system", user["uid"], _issue_payload)
    # S3-3: freeze snapshot — 발급 시점 동결. 물류는 jasa·시설, 제품은 제품·원재료.
    if is_logi:
        cert.frozen_jasa = list(c.logistics_scope or [])
        cert.frozen_facility_ids = list(c.facility_ids or [])
    else:
        cert.frozen_product_ids = [p.product_id for p in db.query(models.Product).filter_by(case_id=case_id)]
        cert.frozen_material_ids = [m.material_id for m in db.query(models.Material).filter_by(case_id=case_id)]
    _m._notify(db, c, "certificate_issued",
            channels=["inapp", "sms", "email", "kakao", "whatsapp"], role="applicant",
            msg=("certificate_issued", {"company": c.company_name or "",
                                        "cert_no": cert.certificate_no}))
    if commit:
        db.commit()
    obs.inc("glhac_certificate_issued_total")
    if commit:
        _m._sync_logistics_cert(db, c, cert, "certificate.issued")
    return {"certificate_no": cert.certificate_no, "issue_date": str(today),
            "expiry_date": str(expiry), "scope": cert.scope,
            "scheme": c.scheme or "product",
            "frozen_product_ids": cert.frozen_product_ids,
            "frozen_material_ids": cert.frozen_material_ids,
            "frozen_jasa": cert.frozen_jasa, "synced_at": cert.synced_at,
            "qr_token": cert.qr_token, "verify_url": "/verify/" + cert.qr_token}


@router.post("/cases/{case_id}/certificate/issue")
def issue_certificate(case_id: str, body: schemas.IssueReq = schemas.IssueReq(),
                      user=Depends(rbac.require_action("certificate.issue")),
                      db: Session = Depends(get_db)):
    """인증서 발급 요청(maker=operator) — 2인 승인(§4.3). 가드 프리체크 후 승인요청 생성.
    실제 발급은 승인자(sharia)가 /approvals/{id}/approve 로 실행."""
    c = _m._get_case(db, case_id, user)
    _m._issue_guards(db, c, case_id)   # 발급 가능 상태인지 사전 검증(부적합 시 즉시 409)
    return _m._create_approval(db, "certificate.issue", c, user, (body.reason or "").strip())


@router.post("/cases/{case_id}/renew/request")
def renew_request(case_id: str, body: schemas.RenewRequestReq = schemas.RenewRequestReq(),
                  user=Depends(rbac.require_action("certificate.renew_request")),
                  db: Session = Depends(get_db)):
    """문서 P0: 갱신 신청(신청↔승인 분리) — 신청자/컨설턴트가 갱신 의사를 등록. 실제 파생은 operator 승인."""
    src = _m._get_case(db, case_id, user)
    _m._assert_case_open(src)
    database.lock_cases(db, [case_id])
    db.refresh(src)
    if src.status not in sm.REVOKE_ENTRY_STATES:
        raise HTTPException(400, {"code": "NOT_ISSUED", "detail": "인증서 발급 케이스만 갱신 신청 가능합니다."})
    if not nav8.latest_event(db, case_id, "case.renew_requested"):
        sm.record_event(db, src, src.status, src.status, "case.renew_requested", user["role"], user["uid"],
                        {"reason": (body.reason or "").strip() or None})
    db.commit()
    return {"case_id": case_id, "renewal_requested": True,
            "message": "갱신 신청이 접수되었습니다. 운영자 승인 후 갱신 케이스가 생성됩니다."}


@router.post("/cases/{case_id}/renew")
def renew_case(case_id: str, user=Depends(rbac.require_action("certificate.renew")),
               db: Session = Depends(get_db)):
    """S8-2: C5 갱신 케이스 파생(승인·실행) — 문서 P0: operator 전용(신청과 권한 분리).
    P3: 원 케이스는 renewal_preparation으로 전진(사후관리 체인 경유) — 고아 상태였던
    renewal_preparation에 비즈니스 트리거 부여. 갱신은 사후관리·변경영향 상태에서도 허용."""
    src = _m._get_case(db, case_id, user)
    new_id = models.uid()
    database.lock_cases(db, [case_id, new_id])
    db.refresh(src)
    _m._assert_case_open(src)
    if src.status not in ("certificate_issued", "post_certification_monitoring",
                          "change_impact", "renewal_preparation"):   # renewal_preparation=재갱신(반복 호출 호환)
        raise HTTPException(400, {"code": "NOT_ISSUED", "detail": "인증서 발급(또는 사후관리) 케이스만 갱신 가능합니다."})
    for child in _m._renewal_children(db, case_id):
        if not sm.is_terminal(child.status):
            return {"new_case_id": child.case_id, "parent_case_id": case_id,
                    "parent_status": src.status, "existing": True,
                    "products_copied": db.query(models.Product).filter_by(case_id=child.case_id).count(),
                    "materials_copied": db.query(models.Material).filter_by(case_id=child.case_id).count()}
    import uuid
    new_c = new_case(db, source="renew_case",
        case_id=new_id, org_id=src.org_id,
        company_name=src.company_name, nib=src.nib,
        scheme=src.scheme, logistics_scope=src.logistics_scope,
        is_msme=src.is_msme,
        status="onboarding", pathway="undetermined", scope_frozen=False,
    )
    db.add(new_c)
    prods = db.query(models.Product).filter_by(case_id=case_id).all()
    for p in prods:
        db.add(models.Product(product_id=uuid.uuid4().hex, case_id=new_id, name=p.name, category=p.category))
    mats = db.query(models.Material).filter_by(case_id=case_id).all()
    for m in mats:
        nm = models.Material(material_id=uuid.uuid4().hex, case_id=new_id,
                             name=m.name, e_number=m.e_number, mat_type=m.mat_type,
                             source=m.source, supplier=m.supplier, cert_no=m.cert_no)
        db.add(nm)
        try:
            screening.apply_screen(nm)  # P1: 갱신 케이스 원료 재스크리닝(clean 오인 방지)
        except Exception:  # noqa: BLE001
            pass
    db.flush()
    sm.record_event(db, new_c, None, "onboarding", "case.renew", user["role"], user["uid"],
                    {"parent_case_id": case_id})
    # P3: 원 케이스를 renewal_preparation까지 전진 — certificate_issued면 사후관리 경유
    cur = src.status
    for st in ("post_certification_monitoring", "renewal_preparation"):
        if sm.allowed(cur, st):
            sm.apply_side_effects(src, st)
            sm.record_event(db, src, cur, st, "case.renew.auto", user["role"], user["uid"],
                            {"new_case_id": new_id})
            cur = st
    src.status = cur
    db.commit()
    return {"new_case_id": new_id, "parent_case_id": case_id, "parent_status": src.status,
            "products_copied": len(prods), "materials_copied": len(mats)}


@router.post("/cases/{case_id}/certificate/unlock")
def unlock_certificate(case_id: str, body: schemas.UnlockReq,
                       user=Depends(rbac.require_action("certificate.unlock")),
                       db: Session = Depends(get_db)):
    """S3-3: 재인증(renewal) 언락 — scope_frozen 해제. 문서 P0: operator 전용 + 사유 필수(consultant 제거)."""
    c = _m._get_case(db, case_id, user)
    c = _m._guard_case_mutation(db, case_id)
    if not c.scope_frozen:
        raise HTTPException(409, {"code": "NOT_FROZEN"})
    reason = (body.reason or "").strip()
    if len(reason) < 5:
        raise HTTPException(400, {"code": "REASON_REQUIRED"})
    cert = _m._own_cert(db, case_id)
    if cert and cert.status == "active":
        raise HTTPException(409, {"code": "CERTIFICATE_MUST_BE_SUSPENDED"})
    _m._invalidate_case_review(db, c, reason, user, unlock=True)
    sm.record_event(db, c, c.status, c.status, "certificate.unlock", user["role"], user["uid"],
                    {"reason": reason})
    db.commit()
    return {"scope_frozen": False, "reason": reason, "message": "재인증 모드 언락 완료"}


# ---------- P2-4: 할랄마크번호·파트와참조번호·전체 ZIP (스키마 무변경) ----------
def _halal_mark_no(cert):
    """내부 참조번호(비공식) — 스키마 무변경: 인증서 id 기반 결정적 파생값.
    ⚠ 공식 할랄번호(No. Ketetapan Halal)가 아니다. 공식번호는 BPJPH만 발급하며 SIHALAL import로만 확정.
    값 생성 로직은 유지(발급마다 안정적으로 동일값)하되, 표기는 항상 '내부 참조번호(비공식)'로 한다."""
    if not cert or not cert.id:
        return None
    try:
        seed = int(cert.id[:12], 16)   # id는 hex uuid
    except (ValueError, TypeError):
        seed = abs(hash(cert.id))
    return "ID" + str(10000000000000 + (seed % 89999999999999))


def _case_fatwa_no(db, case_id):
    """파트와 결정번호(No. Fatwa) — FatwaDecision.decision_no 조인(신규 저장 없음)."""
    fd = (db.query(models.FatwaDecision).filter_by(case_id=case_id)
          .order_by(models.FatwaDecision.decided_at.desc()).first())
    if not fd:
        fd = db.query(models.FatwaDecision).filter_by(case_id=case_id).first()
    return (fd.decision_no if fd else None) or None


# ── 법적효력 Phase 0(법적 포지셔닝·고지) — 스키마 무변경 ──────────────────────────
#    이 플랫폼은 LPH/PPH 촉진 도구이며 인증 발급기관이 아니다. 공식 할랄인증서는 BPJPH만 발급한다.
#    자체 파생값(_halal_mark_no)을 공식형식으로 오인시키지 않도록 라벨·고지를 부착한다.
_LEGAL_DISCLAIMER_PDF = ("고지 · Disclaimer : 본 문서는 준비/내부 산출물이며, 공식 할랄 인증 발급은 "
                         "BPJPH/SIHALAL 절차로 확정됩니다. · Penerbitan resmi ditentukan oleh proses "
                         "BPJPH/SIHALAL.")
_SIG_NATURE = ("내부 무결성 서명(공인 전자서명 아님) · Internal integrity signature "
               "(not a PSrE qualified e-signature)")
_SIG_VALID_MEANING = ("무결성 확인일 뿐 서명자 신원·법적 부인방지를 보장하지 않습니다. · Hanya memastikan "
                      "integritas dokumen, bukan identitas penanda tangan atau non-repudiasi hukum.")
_LEGAL_DISCLAIMER_VERIFY = ("본 검증은 내부 산출물의 무결성 확인이며 공식 할랄 인증서가 아닙니다. 공식 발급·번호는 "
                            "BPJPH/SIHALAL이 확정합니다. · Verifikasi ini memastikan integritas dokumen "
                            "internal, bukan sertifikat halal resmi. Penerbitan resmi oleh BPJPH/SIHALAL.")


# ── 법적효력 Phase 1 — PSrE 공인 전자서명 커넥터 (스키마 무변경·순수 추가) ──────────────────────
# 정직성(중요): 실제 PSrE(Penyelenggara Sertifikasi Elektronik) 공인 전자서명은 벤더 계약·API
# 자격증명이 있어야 가능하다. 자격증명 미설정 시 서명하는 '척' 위조하지 않고 기존 내부 HMAC 서명으로
# 정직 폴백한다(Phase 0의 "내부 무결성 서명, 공인 아님" 표기 유지) — SIHALAL Layer B(_sihalal_submit_config)
# · notify.py 채널(channel_status의 kakao_ok) 크리덴셜 게이트와 완전히 동일한 패턴.
# 실 PSrE API 요청/응답 필드는 벤더(PrivyID/VIDA/Peruri/Tilaka)마다 다르므로 범용/설정형으로 구현하고,
# 벤더 선정·자격증명 확보 후 필드 매핑을 최종화한다. 미설정(기본값)일 때 기존 서명/PDF/응답은 100% 불변.
_PSRE_CERTIFIED_EVENT = "signature.certified"   # WorkflowEvent action (케이스 스코프·스키마 무변경)


def _psre_config():
    """PSrE 공인 전자서명 자격증명 게이트 — 값은 노출하지 않고 configured(bool)+provider만 판정.
    GLHAC_PSRE_PROVIDER + GLHAC_PSRE_API_URL + (GLHAC_PSRE_TOKEN 또는 GLHAC_PSRE_API_KEY) 완비 시에만 configured.
    (_sihalal_submit_config / notify.channel_status의 kakao_ok 크리덴셜 게이트와 완전 동일 패턴.)"""
    e = os.environ.get
    provider = e("GLHAC_PSRE_PROVIDER")
    url = e("GLHAC_PSRE_API_URL")
    token = e("GLHAC_PSRE_TOKEN") or e("GLHAC_PSRE_API_KEY")
    return {"configured": bool(provider and url and token),
            "provider": provider, "url": url, "token": token}


def _psre_sign(payload_hash, signer, doc_ref):
    """PSrE 공인 전자서명 어댑터 — configured면 PSrE API에 공인서명을 요청(범용/설정형 payload, 예외 graceful).
    성공 시 {provider, signer_identity, tsa_timestamp, signature_ref, certificate_serial} 반환.
    미설정/실패 시 None(→ 호출부는 기존 내부 HMAC 서명을 그대로 유지 = 회귀 0).
    ⚠ 실 PSrE(PrivyID/VIDA/Peruri/Tilaka) 요청/응답 필드는 벤더마다 다르므로 아래 매핑은 범용 설정형이며
    벤더 계약·자격증명 확보 후 최종화한다. 미설정 시 항상 None을 반환해 '서명하는 척' 위조를 금지한다."""
    cfg = _m._psre_config()
    if not cfg["configured"]:
        return None
    try:
        import httpx
        r = httpx.post(cfg["url"], timeout=15,
                       headers={"Authorization": "Bearer " + cfg["token"],
                                "Content-Type": "application/json"},
                       json={"provider": cfg["provider"], "payload_hash": payload_hash,
                             "signer": signer, "document_ref": doc_ref})
        if not (200 <= r.status_code < 300):
            return None
        try:
            body = r.json()
        except Exception:  # noqa: BLE001
            body = None
    except Exception:  # noqa: BLE001
        return None
    # 2xx 라도 JSON 객체가 아니거나 서명값(signature_ref/id/document_id)이 없으면 서명 성공이 아니다
    # → None(내부 HMAC 서명 유지). 값 없이 '공인서명 완료'로 기록하면 가짜 공인서명이 된다.
    if not isinstance(body, dict) or not (body.get("signature_ref") or body.get("id")
                                          or body.get("document_id")):
        logging.getLogger(__name__).warning("[PSrE] 응답에 서명값 없음/비JSON — 공인서명 미적용(내부 서명 유지)")
        return None
    # 벤더별 응답 키가 상이하므로 관용적 후보들로 매핑(설정형) — 확보 스펙에 맞춰 최종화.
    return {"provider": cfg["provider"],
            "signer_identity": body.get("signer_identity") or body.get("signer") or signer,
            "tsa_timestamp": (body.get("tsa_timestamp") or body.get("timestamp")
                              or datetime.utcnow().isoformat()),
            "signature_ref": (body.get("signature_ref") or body.get("id")
                              or body.get("document_id")),
            "certificate_serial": (body.get("certificate_serial") or body.get("serial"))}


def _psre_certify(db, case, subject, signer, doc_ref, payload_hash):
    """서명 엔드포인트 훅 — PSrE 공인서명 성공 시 signature.certified 이벤트(케이스 스코프)를 기록한다.
    기존 내부 HMAC 서명/서명 이벤트는 호출부에서 그대로 병행(무결성 이중). 미설정/실패 시 None(회귀 0)."""
    res = _m._psre_sign(payload_hash, signer, doc_ref)
    if not res:
        return None
    st = getattr(case, "status", "") or ""
    payload = {"subject": subject, "provider": res["provider"],
               "signer": res["signer_identity"], "tsa_timestamp": res["tsa_timestamp"],
               "signature_ref": res["signature_ref"], "doc_ref": doc_ref}
    payload.update(_m._tsa_meta(payload_hash))   # P3d: TSA configured 시에만 신뢰 타임스탬프 병기(미설정 불변)
    sm.record_event(db, case, st, st, _m._PSRE_CERTIFIED_EVENT, "system", signer, payload)
    return res


# ── 법적효력 Phase 3 — TSA 신뢰 타임스탬프 커넥터 (자격증명 게이트·순수 추가·스키마 무변경) ──────────
# 정직성(중요): RFC3161 TSA 신뢰 타임스탬프는 TSA 서비스 URL(및 선택 토큰)이 있어야 가능하다.
# 미설정(기본값)이면 스탬프하는 '척' 위조하지 않고 내부 시각만 사용한다 — PSrE/SIHALAL/notify 크리덴셜
# 게이트와 완전 동일 패턴. 미설정 시 서명/발급 이벤트 payload·해시·응답은 100% 불변(회귀 0).
def _tsa_config():
    """TSA 신뢰 타임스탬프 자격증명 게이트 — GLHAC_TSA_URL 설정 시 configured. GLHAC_TSA_TOKEN은 선택."""
    e = os.environ.get
    url = e("GLHAC_TSA_URL")
    token = e("GLHAC_TSA_TOKEN")
    return {"configured": bool(url), "url": url, "token": token}


def _tsa_stamp(digest):
    """RFC3161 TSA 신뢰 타임스탬프 요청(범용/설정형·graceful) — configured면 {tsa_time,tsa_ref}, 미설정/실패 None.
    ⚠ 실 TSA 요청/응답 필드는 서비스마다 상이하므로 설정형이며 자격증명 확보 후 최종화한다."""
    cfg = _m._tsa_config()
    if not cfg["configured"]:
        return None
    try:
        import httpx
        headers = {"Content-Type": "application/json"}
        if cfg["token"]:
            headers["Authorization"] = "Bearer " + cfg["token"]
        r = httpx.post(cfg["url"], timeout=15, headers=headers,
                       json={"digest": digest, "hash_algo": "sha256"})
        if not (200 <= r.status_code < 300):
            return None
        try:
            body = r.json()
        except Exception:  # noqa: BLE001
            body = None
    except Exception:  # noqa: BLE001
        return None
    # 2xx 라도 JSON 객체가 아니거나 스탬프 값(시각·tsa_ref/serial/id)이 없으면 실패 — 내부 시각 유지.
    # (예전에는 시각이 없으면 우리 시계를 '신뢰 타임스탬프'로 적었다.)
    _t = isinstance(body, dict) and (body.get("tsa_time") or body.get("timestamp"))
    _ref = isinstance(body, dict) and (body.get("tsa_ref") or body.get("serial") or body.get("id"))
    if not (_t and _ref):
        logging.getLogger(__name__).warning("[TSA] 응답에 스탬프 값 없음/비JSON — 신뢰 타임스탬프 미적용")
        return None
    return {"tsa_time": _t, "tsa_ref": _ref}


def _tsa_meta(digest):
    """이벤트 meta에 병합할 TSA 조각 — configured+성공 시 {tsa_time,tsa_ref,tsa:'connected'}, 아니면 {}(불변)."""
    if not _m._tsa_config()["configured"]:
        return {}
    st = _m._tsa_stamp(digest)
    return {"tsa_time": st["tsa_time"], "tsa_ref": st["tsa_ref"], "tsa": "connected"} if st else {}


def _sig_nature_for(db, case_id, subject=None):
    """동적 서명 성격 표기 — 해당 케이스(옵션: subject 문서)에 PSrE 공인서명(signature.certified) 이벤트가
    있으면 'PSrE 공인 전자서명 · UU ITE 법적효력' 표기를 반환하고, 없으면 기존 내부 _SIG_NATURE를 반환한다.
    ⚠ PSrE 미설정(기본값)이면 certified 이벤트가 없으므로 항상 _SIG_NATURE를 반환 → 출력 완전 불변(회귀 0)."""
    try:
        rows = (db.query(models.WorkflowEvent)
                .filter(models.WorkflowEvent.case_id == case_id,
                        models.WorkflowEvent.action == _m._PSRE_CERTIFIED_EVENT)
                .order_by(models.WorkflowEvent.created_at.desc()).all())
    except Exception:  # noqa: BLE001
        rows = []
    if not rows:
        return _m._SIG_NATURE
    ev = None
    if subject:
        ev = next((r for r in rows if (r.payload or {}).get("subject") == subject), None)
    ev = ev or rows[0]
    p = ev.payload or {}
    provider = p.get("provider") or "PSrE"
    tsa = str(p.get("tsa_timestamp") or "")[:19]
    return ("PSrE 공인 전자서명 · Tanda tangan tersertifikasi PSrE (%s%s) — UU ITE 법적효력"
            % (provider, (", TSA " + tsa) if tsa else ""))


def _official_bpjph_no(db, case_id):
    """공식 BPJPH 할랄번호(No. Ketetapan Halal) 조회 — 스키마 무변경.
    SIHALAL에서 'certificate_number_imported' 이벤트로 import된 경우에만 존재.
    IntegrationEvent/WorkflowEvent payload에서 공식번호를 찾고, 없으면 None(→ 자체값은 비공식 표기)."""
    keys = ("certificate_number", "no_ketetapan_halal", "ketetapan_halal_no",
            "official_no", "certificate_no", "number")

    def _pick(payload):
        if isinstance(payload, dict):
            for k in keys:
                val = payload.get(k)
                if val and str(val).strip():
                    return str(val).strip()
        return None

    rows = (db.query(models.IntegrationEvent)
            .filter_by(case_id=case_id, event_type="certificate_number_imported")
            .order_by(models.IntegrationEvent.created_at.desc()).all())
    for e in rows:
        got = _pick(e.payload)
        if got:
            return got
    wrows = (db.query(models.WorkflowEvent)
             .filter_by(case_id=case_id, action="certificate_number_imported")
             .order_by(models.WorkflowEvent.created_at.desc()).all())
    for e in wrows:
        got = _pick(e.payload)
        if got:
            return got
    return None


def _halal_no_line(db, cert):
    """PDF용 할랄번호 표기 — 공식 BPJPH번호 있으면 공식 라벨, 없으면 '내부 참조번호(비공식)'.
    공식번호 부재 시 'No. Ketetapan Halal' 라벨을 자체값에 붙이지 않는다(법적 오인 차단)."""
    official = _m._official_bpjph_no(db, cert.case_id)
    if official:
        return "No. Ketetapan Halal (BPJPH) : %s" % official
    # 비공식: 자체값에 'No. Ketetapan Halal' 라벨 금지. 대기 안내는 짧은 별행(줄바꿈 분절 방지).
    return ("내부 참조번호 · Internal Ref (비공식) : %s\nMenunggu No. Ketetapan Halal (BPJPH)"
            % (_m._halal_mark_no(cert) or "-"))


def _render_certificate_pdf(db, c, cert):
    """디자인 할랄 인증서 PDF — 미리보기(골드 이중테두리·엠블럼·중앙정렬 카드)와 동일 룩앤필."""
    import fitz
    W, H = fitz.paper_size("a4")
    doc = fitz.open()
    pg = doc.new_page(width=W, height=H)
    F = "korea"
    GOLD = (0.706, 0.325, 0.035)      # #B45309
    GOLD2 = (0.79, 0.55, 0.18)
    BROWN = (0.486, 0.247, 0.024)     # #7c3f06
    INK = (0.20, 0.16, 0.10)
    GREY = (0.42, 0.40, 0.36)
    CREAM = (0.996, 0.976, 0.906)     # 옅은 앰버 배경
    LINE = (0.85, 0.74, 0.50)
    cx = W / 2

    def ctxt(y, s, size, color, font=F):
        s = str(s)
        w = fitz.get_text_length(s, fontname=font, fontsize=size)
        pg.insert_text((cx - w / 2, y), s, fontname=font, fontsize=size, color=color)

    def wrap(s, width, size):
        out, cur = [], ""
        for word in str(s).split():
            t = (cur + " " + word).strip()
            if fitz.get_text_length(t, fontname=F, fontsize=size) > width and cur:
                out.append(cur); cur = word
            else:
                cur = t
        if cur:
            out.append(cur)
        return out or ["-"]

    def cfit(y, s, size, color, maxw=W - 130, font=F):
        """중앙정렬 + 폭 초과 시 폰트 축소(프레임 밖 넘침 방지)."""
        s = str(s)
        while size > 5 and fitz.get_text_length(s, fontname=font, fontsize=size) > maxw:
            size -= 0.5
        ctxt(y, s, size, color, font)

    # 배경 + 골드 이중 테두리(미리보기 3px #B45309 + 그라디언트 배경 재현)
    pg.draw_rect(fitz.Rect(40, 40, W - 40, H - 40), fill=CREAM, color=GOLD, width=2.4)
    pg.draw_rect(fitz.Rect(48, 48, W - 48, H - 48), color=GOLD2, width=0.8)

    # 엠블럼(GLHAC 로고 — 할랄마크 포함)
    _logo = os.path.join(os.path.dirname(_m.__file__), "assets", "glhac_logo.png")
    if os.path.exists(_logo):
        try:
            pg.insert_image(fitz.Rect(cx - 80, 74, cx + 80, 142), filename=_logo, keep_proportion=True)
        except Exception:
            ctxt(122, "GL-HAC AI", 22, GOLD)
    else:
        ctxt(122, "GL-HAC AI", 22, GOLD)

    ctxt(174, "S E R T I F I K A T   H A L A L", 14, GOLD)
    ctxt(192, "할랄 인증서 · Halal Certificate", 10, GREY)
    pg.draw_line((cx - 96, 204), (cx + 96, 204), color=GOLD, width=0.8)

    # 회사명
    y = 252
    for ln in wrap(c.company_name or "-", W - 210, 25)[:2]:
        ctxt(y, ln, 25, BROWN); y += 30
    y += 4

    # 범위(제품)
    ctxt(y, "범위 · Scope", 8, GOLD); y += 16
    for ln in wrap(", ".join(cert.scope or []) or "-", W - 180, 10)[:3]:
        ctxt(y, ln, 10, GREY); y += 14
    y += 12
    pg.draw_line((cx - 150, y), (cx + 150, y), color=LINE, width=0.6); y += 26

    # 인증 문구(KO + EN)
    cfit(y, "본 제품은 SJPH 및 샤리아 기준에 따라 할랄(HALAL) 인증되었음을 증명합니다.", 10.5, INK); y += 18
    cfit(y, "This product is certified HALAL in accordance with SJPH and Sharia standards.", 9, GREY); y += 28

    # 인증번호 박스
    bw = 380
    pg.draw_rect(fitz.Rect(cx - bw / 2, y, cx + bw / 2, y + 60), fill=(0.998, 0.992, 0.965), color=LINE, width=0.7)
    ctxt(y + 22, "No. %s" % (cert.certificate_no or "-"), 13, BROWN)
    cfit(y + 43, "발급 · Issued  %s      만료 · Valid until  %s" % (cert.issue_date or "-", cert.expiry_date or "-"), 9.5, INK, maxw=bw - 28)
    y += 60 + 22

    # 참조번호 / 파트와
    official = _m._official_bpjph_no(db, cert.case_id)
    if official:
        cfit(y, "No. Ketetapan Halal (BPJPH) : %s" % official, 9.5, INK); y += 16
    else:
        cfit(y, "내부 참조 · Internal Ref (비공식) : %s" % (_m._halal_mark_no(cert) or "-"), 9, GREY); y += 14
        ctxt(y, "· Menunggu No. Ketetapan Halal (BPJPH)", 8, GREY); y += 16
    cfit(y, "파트와 결정번호 · No. Fatwa : %s" % (_m._case_fatwa_no(db, cert.case_id) or "-"), 9.5, INK); y += 16
    if cert.qr_token:
        cfit(y, "공개검증 · Verify : /verify/%s" % cert.qr_token, 8.5, GOLD); y += 18

    # 상태 스탬프(active 외 — 정지/철회)
    if cert.status and cert.status != "active":
        pg.draw_rect(fitz.Rect(cx - 78, y + 4, cx + 78, y + 40), color=(0.70, 0.12, 0.12), width=1.8)
        ctxt(y + 30, cert.status.upper(), 15, (0.70, 0.12, 0.12)); y += 46

    # 전자서명 + 도장(하단)
    sig = (db.query(models.Signature).filter_by(subject_type="certificate", subject_id=cert.id)
           .order_by(models.Signature.signed_at.desc()).first())
    sy = H - 158
    pg.draw_circle(fitz.Point(cx, sy + 8), 30, color=GOLD, width=1.2)
    ctxt(sy + 4, "GL-HAC", 7.5, GOLD)
    ctxt(sy + 15, "HALAL", 7.5, GOLD)
    ctxt(sy + 56, "전자서명 · %s" % ("Digitally Signed" if sig else "Not signed"), 9, INK)
    if sig:
        ctxt(sy + 70, "(%s · %s)" % ((sig.provider or "internal"), str(sig.signed_at)[:16]), 7.5, GREY)
        ctxt(sy + 82, "서명 성격 · " + _m._sig_nature_for(db, cert.case_id, "certificate"), 7, GREY)

    # 법적 고지 푸터
    ctxt(H - 70, "GL-HAC AI · Halal Certification Platform · 공개 검증 페이지에서 진위를 확인하세요.", 7.5, GREY)
    for i, ln in enumerate(wrap(_m._LEGAL_DISCLAIMER_PDF.replace("\n", " "), W - 130, 6.5)[:2]):
        ctxt(H - 58 + i * 9, ln, 6.5, GREY)

    return doc.tobytes()


def _cert_pdf_bytes(db, c, cert):
    """인증서 PDF — 디자인 렌더(certificate_pdf·bundle 공용). 미리보기와 동일 룩."""
    return _m._render_certificate_pdf(db, c, cert)




_EXPORTED = [
    k for k in list(globals())
    if k not in _PRE_KEYS and not k.startswith("__") and k not in ("_EXPORTED",)
]


def _export_to_main():
    g = globals()
    for k in _EXPORTED:
        if k not in _m.__dict__:
            _m.__dict__[k] = g[k]
