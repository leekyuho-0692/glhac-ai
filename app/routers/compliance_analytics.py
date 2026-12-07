"""Domain router extracted from app/main.py (compliance_analytics)."""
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

# ── 법적효력 Phase 4c — 플랫폼 컴플라이언스 상태 대시보드 (admin·읽기전용·스키마 무변경·시크릿 미노출) ──
@router.get("/admin/compliance")
def admin_compliance(user=Depends(auth.require_roles()), db: Session = Depends(get_db)):
    """플랫폼 컴플라이언스 포스처를 정직 집약한다(값이 아닌 '상태'만 — 시크릿 미노출).
    각 항목 {key, label, label_id, status(met|pending|not_configured|action_required), detail, detail_id}.
    설정형 커넥터(PSrE/SIHALAL/TSA)는 자격증명 미설정 시 not_configured로 표기(위조하지 않음)."""
    e = os.environ.get
    items = []

    def add(key, label, label_id, status, detail, detail_id):
        items.append({"key": key, "label": label, "label_id": label_id,
                      "status": status, "detail": detail, "detail_id": detail_id})

    # PSE 등록(Kominfo 전자시스템 사업자 등록) — 등록번호 보유 시 met
    pse = bool(e("GLHAC_PSE_REG_NO"))
    add("pse_registration", "PSE 등록(Kominfo)", "Pendaftaran PSE (Kominfo)",
        "met" if pse else "action_required",
        ("전자시스템 사업자(PSE) 등록번호 보유" if pse
         else "PSE 등록번호(GLHAC_PSE_REG_NO) 미설정 — Kominfo PSE 등록 필요"),
        ("Nomor registrasi PSE tersedia" if pse
         else "GLHAC_PSE_REG_NO belum diatur — perlu registrasi PSE Kominfo"))

    # UU PDP — PII 필드 암호화(AES-256-GCM 봉투암호화)
    enc = e("GLHAC_ENCRYPTION", "0") == "1"
    add("pii_encryption", "UU PDP · PII 암호화", "UU PDP · Enkripsi PII",
        "met" if enc else "action_required",
        ("PII 컬럼 AES-256-GCM 봉투암호화 적용(GLHAC_ENCRYPTION=1)" if enc
         else "PII 암호화 미적용 — 프로덕션은 GLHAC_ENCRYPTION=1 + 전용 키(GLHAC_ENC_KEY) 권장"),
        ("Enkripsi kolom PII AES-256-GCM aktif" if enc
         else "Enkripsi PII nonaktif — sarankan GLHAC_ENCRYPTION=1 di produksi"))

    # 보안 응답 헤더(P4a) — 미들웨어 등록됨 = met
    add("security_headers", "보안 응답 헤더", "Header Keamanan HTTP",
        "met" if _m._SECURITY_HEADERS_ACTIVE else "action_required",
        "X-Frame-Options·X-Content-Type-Options·Referrer-Policy·CSP 전 응답 적용(HSTS는 HTTPS)",
        "X-Frame-Options·X-Content-Type-Options·Referrer-Policy·CSP diterapkan (HSTS via HTTPS)")

    # 레이트리밋(P4b) — write 엔드포인트 per-actor 분당 한도
    _rlm = _m._rl_write_max()
    add("rate_limiting", "레이트리밋", "Pembatasan Laju (Rate Limit)",
        "met" if _rlm > 0 else "action_required",
        "로그인 전용 제한 + write 엔드포인트 per-actor 분당 %d회(인메모리·단일프로세스)" % _rlm,
        "Batas login + %d/menit per-aktor pada endpoint write (in-memory, single-process)" % _rlm)

    # PSrE 공인 전자서명 연동(설정형 커넥터)
    psre = _m._psre_config()
    add("psre_esign", "PSrE 공인 전자서명 연동", "Integrasi Tanda Tangan Elektronik PSrE",
        "met" if psre["configured"] else "not_configured",
        ("PSrE 연동 설정됨" + (" · " + str(psre["provider"]) if psre.get("provider") else "")
         if psre["configured"]
         else "미설정 — 벤더(PrivyID/VIDA/Peruri/Tilaka) 자격증명 확보 시 연동(미설정 시 내부 무결성 서명 폴백)"),
        ("Integrasi PSrE dikonfigurasi" if psre["configured"]
         else "Belum dikonfigurasi — fallback tanda tangan integritas internal"))

    # SIHALAL 제출 연동(설정형 커넥터)
    sih = _m._sihalal_submit_config()
    add("sihalal_integration", "SIHALAL 제출 연동", "Integrasi Pengajuan SIHALAL",
        "met" if sih["configured"] else "not_configured",
        ("SIHALAL 제출 자격증명 설정됨" if sih["configured"]
         else "미설정 — LP3H 등록·자격증명(GLHAC_SIHALAL_API_URL/TOKEN) 확보 시 실제 제출"),
        ("Kredensial pengajuan SIHALAL dikonfigurasi" if sih["configured"]
         else "Belum dikonfigurasi — perlu registrasi LP3H & kredensial"))

    # TSA 신뢰 타임스탬프 연동(설정형 커넥터)
    tsa = _m._tsa_config()
    add("tsa_timestamp", "TSA 신뢰 타임스탬프", "Stempel Waktu Tepercaya (TSA)",
        "met" if tsa["configured"] else "not_configured",
        ("RFC3161 TSA 연동 설정됨" if tsa["configured"]
         else "미설정 — GLHAC_TSA_URL 확보 시 연동(미설정 시 내부 시각만 사용)"),
        ("Integrasi TSA RFC3161 dikonfigurasi" if tsa["configured"]
         else "Belum dikonfigurasi — memakai waktu internal saja"))

    # 감사 체인(WorkflowEvent + AuditLog) — 항상 met, 실제 건수 병기(정직)
    try:
        wf_n = db.query(models.WorkflowEvent).count()
    except Exception:  # noqa: BLE001
        wf_n = None
    try:
        al_n = db.query(models.AuditLog).count()
    except Exception:  # noqa: BLE001
        al_n = None
    add("audit_chain", "감사 체인", "Rantai Audit (Audit Trail)", "met",
        "WorkflowEvent(%s)·AuditLog(%s) 불변 이력 기록" % (
            "?" if wf_n is None else wf_n, "?" if al_n is None else al_n),
        "Riwayat WorkflowEvent(%s) & AuditLog(%s)" % (
            "?" if wf_n is None else wf_n, "?" if al_n is None else al_n))

    # 백업 — 현재 수동 .bak 스냅샷만(자동 백업 파이프라인 미구성)
    add("backup", "백업·복구", "Cadangan & Pemulihan", "action_required",
        "현재 수동 .bak 스냅샷만 — 자동 백업·복구 파이프라인 구성 필요",
        "Hanya snapshot .bak manual — perlu pipeline pencadangan otomatis")

    # LPH 인정(LPH 인정번호 보유 시 met)
    lph = bool(e("GLHAC_LPH_ACCRED"))
    add("lph_accreditation", "LPH 인정", "Akreditasi LPH",
        "met" if lph else "action_required",
        ("LPH 인정번호 보유(GLHAC_LPH_ACCRED)" if lph
         else "LPH 인정번호(GLHAC_LPH_ACCRED) 미설정 — BPJPH/KAN 인정 필요"),
        ("Nomor akreditasi LPH tersedia" if lph
         else "GLHAC_LPH_ACCRED belum diatur — perlu akreditasi BPJPH/KAN"))

    # 기본 시크릿 강제(enforce_secret) — 커스텀 시크릿이면 met, 기본값이면 action_required
    default_secret = auth.secret_is_default()
    add("app_secret", "앱 시크릿", "Rahasia Aplikasi (App Secret)",
        "met" if not default_secret else "action_required",
        ("커스텀 GLHAC_SECRET 설정됨 — 프로덕션 부팅 허용" if not default_secret
         else "기본 시크릿 사용 중 — 프로덕션 부팅은 차단됨(enforce_secret). GLHAC_SECRET 설정 필요"),
        ("GLHAC_SECRET kustom telah diatur" if not default_secret
         else "Memakai rahasia bawaan — boot produksi diblokir; atur GLHAC_SECRET"))

    order = ["met", "pending", "not_configured", "action_required"]
    summary = {s: sum(1 for it in items if it["status"] == s) for s in order}
    return {"generated_at": datetime.utcnow().isoformat(),
            "dev_mode": auth.dev_mode(),
            "summary": summary, "total": len(items), "items": items}


@router.post("/cases/{case_id}/certificate/change-impact")
def change_impact(case_id: str, body: schemas.ChangeImpactReq,
                  user=Depends(auth.get_current_user), db: Session = Depends(get_db)):
    """변경 영향도 — 설계 8.3 가중식(간이)."""
    c = _m._get_case(db, case_id, user)
    _m._auto_advance(db, c, "change_impact", user, "change_impact.auto")   # P2 훅: 사후관리→변경영향 상태
    mats = db.query(models.Material).filter_by(case_id=case_id).all()
    crit = [m.name for m in mats if m.screen_result in ("BLOCK", "NEEDS_EVIDENCE")]
    base = {"supplier_changed": 0.4, "material_added": 0.5, "process_changed": 0.3,
            "material_source_changed": 0.45}.get(body.change_type, 0.3)
    score = round(min(1.0, base + 0.1 * len(crit)), 2)
    level = "high" if score >= 0.6 else ("medium" if score >= 0.35 else "low")
    actions = {"supplier_changed": ["신규 공급사 할랄인증서 업로드", "공급사 신뢰도 재평가"],
               "material_added": ["신규 원재료 스크리닝", "증빙 확보"],
               "process_changed": ["공정 교차오염 재검토"],
               "material_source_changed": ["원산지 선언 업로드"]}.get(body.change_type, ["consultant 검토"])
    prods = [p.name for p in db.query(models.Product).filter_by(case_id=case_id)]
    reason_chain = ["임계원재료 %d건" % len(crit)] + ([", ".join(crit[:5])] if crit else [])
    ci = models.ChangeImpact(case_id=case_id, change_type=body.change_type, impact_score=score,
                             risk_level=level, affected_products=prods, required_actions=actions,
                             reason=" · ".join(reason_chain), actor=user["role"])
    db.add(ci)
    db.commit()
    return {"change_impact_id": ci.change_impact_id, "change_type": body.change_type,
            "impact_score": score, "risk_level": level, "affected_products": prods,
            "required_actions": actions, "reason_chain": reason_chain}


@router.get("/cases/{case_id}/certificate/change-impact-history")
def change_impact_history(case_id: str, user=Depends(auth.get_current_user),
                          db: Session = Depends(get_db)):
    """변경영향 분석 이력 — 사후관리(설계 8.3)."""
    _m._get_case(db, case_id, user)
    rows = (db.query(models.ChangeImpact).filter_by(case_id=case_id)
            .order_by(models.ChangeImpact.created_at.desc()).all())
    return [{"change_impact_id": r.change_impact_id, "change_type": r.change_type,
             "impact_score": r.impact_score, "risk_level": r.risk_level,
             "affected_products": r.affected_products, "required_actions": r.required_actions,
             "reason": r.reason, "actor": r.actor,
             "created_at": str(r.created_at)} for r in rows]


def _fatwa_privileged(user):
    """Fatwa 위원회 내부정보 열람 권한 — 문서 P0(§3.1): sharia/operator/admin만."""
    return user["role"] in ("fatwa_liaison", "operator", "admin")


@router.get("/cases/{case_id}/fatwa")
def get_fatwa(case_id: str, user=Depends(auth.get_current_user), db: Session = Depends(get_db)):
    c = _m._get_case(db, case_id, user)
    fd = db.query(models.FatwaDecision).filter_by(case_id=case_id).first()
    prods = db.query(models.Product).filter_by(case_id=case_id).all()
    # 결과(decision/status)는 케이스 참여자 모두 조회 가능. 위원회 내부정보는 권한자만.
    out = {"decision": fd.decision if fd else "pending", "decision_no": fd.decision_no if fd else None,
           "product_scope": fd.product_scope if fd else [],
           "products": [{"product_id": p.product_id, "name": p.name} for p in prods],
           "fatwa_status": c.fatwa_status, "scope_frozen": c.scope_frozen,
           "final_approved_at": str(fd.final_approved_at) if fd and fd.final_approved_at else None}
    if _m._fatwa_privileged(user):
        out.update({"committee_note": fd.committee_note if fd else None,
                    "committee_head": fd.committee_head if fd else None,
                    "committee_secretary": fd.committee_secretary if fd else None,
                    "committee_members": fd.committee_members if fd else [],
                    "final_approver": fd.final_approver if fd else None})
    else:
        out["committee_restricted"] = True   # 내부정보는 sharia/operator만 열람
    return out


@router.post("/cases/{case_id}/fatwa/final-approve")
def fatwa_final_approve(case_id: str, user=Depends(rbac.require_action("fatwa.approve_final")),
                        db: Session = Depends(get_db)):
    """2단계 승인 — 최고운영자(최종 결제자) 최종승인. 샤리아 가승인(provisional) 선행 필요."""
    c = _m._get_case(db, case_id, user)
    _m._assert_fatwa_mutable(db, c, final=True)
    fd = db.query(models.FatwaDecision).filter_by(case_id=case_id).first()
    if not fd or fd.decision != "approved":
        raise HTTPException(409, {"code": "NO_PROVISIONAL_APPROVAL"})
    missing, context = _m._fatwa_gate_check(db, c, dispatched=True)
    if missing:
        raise HTTPException(409, {"code": "FATWA_GATE_BLOCKED", "missing": missing})
    proposal = (db.query(models.WorkflowEvent).filter(
        models.WorkflowEvent.case_id == case_id,
        models.WorkflowEvent.action.in_(("fatwa.provisional", "fatwa.confirm")))
        .order_by(models.WorkflowEvent.created_at.desc(), models.WorkflowEvent.event_id.desc()).first())
    if not proposal or (proposal.payload or {}).get("review_basis") != context["review_basis"]:
        raise HTTPException(409, {"code": "STALE_REVIEW_APPROVAL"})
    if c.fatwa_status == "approved":
        return {"ok": True, "already_final": True, "fatwa_status": "approved"}
    if c.fatwa_status != "provisional":
        raise HTTPException(409, {"code": "NOT_PROVISIONAL", "have": c.fatwa_status})
    if _m._fatwa_srs(db) or _m._fatwa_committee(db, c.org_id):
        tally = _m._fatwa_tally(db, case_id)
        if not (tally.get("quorum_met") and tally.get("signatures_ok") and tally.get("result") == "passed"):
            raise HTTPException(409, {"code": "FATWA_QUORUM_NOT_MET"})
    fd.final_approved_at = datetime.utcnow()
    fd.final_approver = user["uid"]
    c.fatwa_status = "approved"
    sm.freeze_scope(db, c, user["role"], user["uid"])
    frm = c.status   # P3e: 상태 선세팅 전 실제 from_status 캡처(fatwa_review→fatwa_approved 전이 감사 정확화)
    if c.status == "fatwa_review" and sm.allowed(c.status, "fatwa_approved"):
        c.status = "fatwa_approved"
    sm.record_event(db, c, frm, c.status, "fatwa.final_approve", user["role"], user["uid"],
                    {"review_basis": context["review_basis"]})
    _m._notify(db, c, "fatwa_approved", channels=["inapp"], role="applicant",
            msg=("fatwa_approved", {"company": c.company_name or ""}))
    db.commit()
    return {"ok": True, "fatwa_status": "approved", "final_approved_at": str(fd.final_approved_at)}


@router.post("/cases/{case_id}/fatwa/confirm")
def fatwa_confirm(case_id: str, body: dict = None, user=Depends(auth.require_roles("fatwa_liaison", "auditor", "operator")),
                  db: Session = Depends(get_db)):
    """SHA-04 위원장 확정 — 3인 의견·3인 서명이 모두 모이면 위원장이 결과를 확정하고 D-19 의결서를 발행한다."""
    import json as _json
    c = _m._get_case(db, case_id, user)
    _m._assert_fatwa_mutable(db, c)
    proxy = _m._fatwa_proxy(db, c.org_id)
    if proxy and user["role"] == "auditor":
        _m._fatwa_proxy_member(db, c, user)
    if user["role"] in ("auditor", "operator") and not proxy:
        raise HTTPException(403, {"code": "NOT_AUTHORIZED"})
    t = _m._fatwa_tally(db, case_id, detail=True)
    if not t.get("quorum_met"):
        raise HTTPException(409, {"code": "VOTES_INCOMPLETE", "progress": t.get("progress")})
    if not t.get("signatures_ok"):
        raise HTTPException(409, {"code": "SIGNATURES_INCOMPLETE", "signatures": t.get("signatures")})
    committee = _m._fatwa_committee(db, c.org_id)
    chair = next((m for m in committee if m.get("role") == "chair"), None)
    if not proxy:
        if _m._fatwa_seat_users(db, c.org_id).get("chairman") != user["uid"]:
            raise HTTPException(403, {"code": "NOT_CHAIR"})
    result = t["result"]
    decision = {"passed": "approved", "conditional": "conditional", "rejected": "rejected"}.get(result)
    if not decision:
        raise HTTPException(409, {"code": "NO_RESULT", "result": result})
    fd = db.query(models.FatwaDecision).filter_by(case_id=case_id).first()
    if not fd:
        fd = models.FatwaDecision(case_id=case_id)
        db.add(fd)
        db.flush()
    fd.decision = decision
    fd.decided_at = datetime.utcnow()
    if not fd.decision_no:
        fd.decision_no = "FD-" + fd.id[:8].upper()
    fd.committee_head = chair.get("name") if chair else fd.committee_head
    fd.committee_members = [m.get("name") for m in committee]
    note = ((body or {}).get("note") or "").strip()
    if note:
        fd.committee_note = note
    content = {"doc": "D-19", "title": "샤리아 심의 의결서", "decision_no": fd.decision_no, "company_name": c.company_name,
               "case_id": case_id, "result": decision, "round": t.get("round"), "ballots": t.get("ballots"),
               "committee": ([{"role": "auditor_proxy", "name": user.get("username")}] if proxy else committee), "proxy": proxy, "decided_at": fd.decided_at.isoformat(), "confirmed_by": user.get("username"), "note": note}
    g = _m._save_gendoc(db, c, "fatwa_decree", _json.dumps(content, ensure_ascii=False), user, status="final")
    c.fatwa_status = "provisional" if decision == "approved" else decision
    sm.record_event(db, c, c.status, c.status, "fatwa.confirm", user["role"], user["uid"],
                    {"decision": decision, "decision_no": fd.decision_no, "round": t.get("round"),
                     "gen_doc_id": g.gen_doc_id, "review_basis": _m._fatwa_gate_check(db, c)[1]["review_basis"]})
    for r in ("client", "consultant", "auditor"):
        _m._notify(db, c, "fatwa.confirm", "샤리아 심의 결과 — " + {"approved": "적합", "conditional": "조건부 적합", "rejected": "부적합"}[decision],
                body="의결서 " + fd.decision_no + (" · 보완 후 재심의가 필요합니다." if decision != "approved" else ""), role=r)
    db.commit()
    return {"ok": True, "decision": decision, "decision_no": fd.decision_no, "gen_doc_id": g.gen_doc_id, "fatwa_status": c.fatwa_status}


@router.get("/sharia/agenda")
def sharia_agenda(user=Depends(auth.require_roles("fatwa_liaison", "operator", "auditor")), db: Session = Depends(get_db)):
    """SHA-01 안건 목록 — 심의 대기 케이스와 의견 제출 진행(n/3)."""
    items = []
    for c in _m._ops_cases(db, user):
        if c.status != "fatwa_review":
            continue
        t = _m._fatwa_tally(db, c.case_id)
        items.append({"case_id": c.case_id, "company_name": c.company_name, "round": t.get("round", 1),
                      "progress": t.get("progress", "%d/%d" % (t.get("votes_cast", 0), t.get("members", 0))),
                      "result": t.get("result"), "signatures_ok": t.get("signatures_ok"), "voted_keys": t.get("voted_keys", []),
                      "proxy": _m._fatwa_proxy(db, c.org_id)})
    return {"items": items, "quorum": _m.FATWA_QUORUM}


@router.get("/sharia/history")
def sharia_history(user=Depends(auth.require_roles("fatwa_liaison", "operator", "auditor")), db: Session = Depends(get_db)):
    """SHA-06 심의 이력 — 의결서 번호·결과·일자."""
    rows = (db.query(models.FatwaDecision).filter(models.FatwaDecision.decision_no.isnot(None))
            .order_by(models.FatwaDecision.decided_at.desc()).limit(200).all())
    out = []
    for fd in rows:
        c = db.get(models.CaseApplication, fd.case_id)
        out.append({"case_id": fd.case_id, "company_name": c.company_name if c else None, "decision_no": fd.decision_no,
                    "decision": fd.decision, "decided_at": fd.decided_at.isoformat() if fd.decided_at else None,
                    "final_approved_at": fd.final_approved_at.isoformat() if fd.final_approved_at else None})
    return {"items": out}


@router.patch("/cases/{case_id}/fatwa")
def patch_fatwa(case_id: str, body: schemas.FatwaReq,
                user=Depends(rbac.require_action("fatwa.propose")),  # SoD: 가승인=샤리아 전용(최종승인은 operator)
                db: Session = Depends(get_db)):
    c = _m._get_case(db, case_id, user)
    _m._assert_fatwa_mutable(db, c)
    if body.decision not in {"pending", "approved", "conditional", "rejected"}:
        raise HTTPException(422, {"code": "BAD_FATWA_DECISION"})
    if (_m._fatwa_srs(db) or _m._fatwa_committee(db, c.org_id)) and body.decision in ("approved", "rejected", "conditional"):
        raise HTTPException(409, {"code": "USE_CHAIR_CONFIRM", "hint": "등록 위원회는 본인 투표·서명 후 위원장 확정(/fatwa/confirm)으로 결정합니다."})
    fd = db.query(models.FatwaDecision).filter_by(case_id=case_id).first()
    if not fd:
        fd = models.FatwaDecision(case_id=case_id)
        db.add(fd)
        db.flush()
    fd.decision = body.decision
    if body.committee_note is not None:
        fd.committee_note = body.committee_note
    # S3-2: 위원회 정보
    if body.committee_head is not None:
        fd.committee_head = body.committee_head
    if body.committee_secretary is not None:
        fd.committee_secretary = body.committee_secretary
    if body.committee_members is not None:
        fd.committee_members = body.committee_members
    if body.product_scope is not None:
        fd.product_scope = body.product_scope
    if body.decision == "approved":
        # 샤리아 가승인(provisional) — 최종승인은 최고운영자가 별도로 (2단계 승인)
        fd.decided_at = datetime.utcnow()
        if not fd.decision_no:
            fd.decision_no = "FD-" + fd.id[:8].upper()
        c.fatwa_status = "provisional"   # 가승인 — scope는 최종승인 시 동결
    elif body.decision in ("rejected", "conditional"):
        c.fatwa_status = body.decision
    sm.record_event(db, c, c.status, c.status, "fatwa.provisional", user["role"], user["uid"],
                    {"decision": body.decision, "review_basis": _m._fatwa_gate_check(db, c)[1]["review_basis"]})
    db.commit()
    return {"decision": fd.decision, "decision_no": fd.decision_no,
            "fatwa_status": c.fatwa_status, "scope_frozen": c.scope_frozen}


@router.post("/cases/{case_id}/fatwa/return-to-auditor")
def fatwa_return_to_auditor(case_id: str, body: schemas.FatwaReturnReq,
                            user=Depends(auth.require_roles("fatwa_liaison", "operator")),
                            db: Session = Depends(get_db)):
    """P1-#7: 파트와/현장심사에서 문제 발견 시 케이스를 오디터 심사보고서 단계(audit_closed)로
    되돌려 담당 오디터에게 왕복 전달. fatwaDecide('rejected')(fatwa_status 라벨만)와 별개 —
    이건 워크플로 전이. 유효 전이면 가드 경유, 아니면 ops.reject 패턴처럼 status 직접 set + 사유."""
    c = _m._get_case(db, case_id, user)
    reason = (body.reason or "").strip()
    if not reason:
        raise HTTPException(422, {"code": "REASON_REQUIRED"})
    # 특정 상태에서만 오디터로 반려 가능 (A3)
    allowed_states = {"fatwa_review", "final_package_preparation", "hpas_evaluation_ready"}
    if c.status not in allowed_states:
        raise HTTPException(409, {"code": "INVALID_STATE", "status": c.status,
                                 "allowed": sorted(allowed_states)})
    # P2(G2): 반려 대상 분기 — 기본=오디터 재작업(audit_closed), 선택=클라이언트 보완(supplementation_required,
    # 상태머신 fatwa_review→supplementation_required 전이 활성화)
    target = (body.target or "audit_closed").strip()
    if target not in ("audit_closed", "supplementation_required"):
        raise HTTPException(422, {"code": "BAD_TARGET", "allowed": ["audit_closed", "supplementation_required"]})
    frm = c.status
    ok, _blk = sm.can_transition(db, c, target)
    if ok:                    # 유효 전이면 가드 경유(side-effects 반영)
        sm.apply_side_effects(c, target)
    c.status = target         # 불가하면 직접 set(ops.reject 패턴 — dead-end 회피)
    sm.record_event(db, c, frm, target, "fatwa.returned_to_auditor", user["role"], user["uid"],
                    {"reason": reason, "target": target})
    if target == "supplementation_required":
        _m._notify(db, c, "fatwa.returned_supplement", "파트와 반려 — 보완자료 제출 요청", body=reason, role="applicant")
    else:
        _m._notify(db, c, "fatwa.returned_to_auditor", "파트와 반려 — 현장심사 보고서 보완 요청",
                body=reason, role="auditor")
    db.commit()
    return {"ok": True, "from": frm, "to": target, "reason": reason}


@router.post("/cases/{case_id}/fatwa/document")
def fatwa_document(case_id: str, user=Depends(rbac.require_action("fatwa.document.read")),
                   db: Session = Depends(get_db)):
    # 문서 P0(§3.1): 파트와 결정문(위원회 심의 산출물)은 sharia/operator/admin 전용
    c = _m._get_case(db, case_id, user)
    _m._audit(db, user, "fatwa.document.read", "fatwa", case_id, case_id)
    fd = db.query(models.FatwaDecision).filter_by(case_id=case_id).first()
    prods = db.query(models.Product).filter_by(case_id=case_id).all()
    lines = ["[파트와 결정문 — %s]" % (c.company_name or c.case_id[:8]),
             "결정번호: %s" % (fd.decision_no if fd and fd.decision_no else "(미발급)"),
             "결정: %s" % (fd.decision if fd else "pending"),
             "위원회 의견: %s" % (fd.committee_note if fd and fd.committee_note else "-"),
             "대상 제품: %s" % (", ".join(p.name for p in prods) or "-"),
             "scope 동결: %s" % ("예" if c.scope_frozen else "아니오"),
             "※ 준비용. 공식 ketetapan halal은 BPJPH/MUI 절차로 확정."]
    return {"document": "\n".join(lines)}


# P1-#1: 라인아이템은 스키마 무변경으로 WorkflowEvent(action="invoice.line_items") payload에
# latest-wins 저장. Invoice 테이블에 JSON/notes 컬럼이 없어 이벤트 로그로 부착·조회 병합.
def _norm_line_items(raw):
    """입력 라인아이템 정규화 → [{name, qty, unit_price, amount}]. amount 미지정 시 qty*unit_price."""
    out = []
    for it in (raw or []):
        if not isinstance(it, dict):
            continue
        name = str(it.get("name") or "").strip()
        try:
            qty = float(it.get("qty") or 0)
        except (TypeError, ValueError):
            qty = 0.0
        try:
            unit = float(it.get("unit_price") or 0)
        except (TypeError, ValueError):
            unit = 0.0
        amt = it.get("amount")
        try:
            amt = float(amt) if amt is not None else round(qty * unit, 2)
        except (TypeError, ValueError):
            amt = round(qty * unit, 2)
        if not name and amt == 0:
            continue
        out.append({"name": name, "qty": qty, "unit_price": unit, "amount": round(amt, 2)})
    return out


def _invoice_line_items(db, case_id, invoice_id):
    """이 인보이스의 최신 라인아이템(invoice.line_items 이벤트 latest-wins). 없으면 []."""
    evs = (db.query(models.WorkflowEvent)
           .filter_by(case_id=case_id, action="invoice.line_items")
           .order_by(models.WorkflowEvent.created_at.desc(),
                     models.WorkflowEvent.event_id.desc()).all())
    for e in evs:
        p = e.payload or {}
        if p.get("invoice_id") == invoice_id:
            return p.get("items") or []
    return []


@router.get("/cases/{case_id}/invoices")
def list_invoices(case_id: str, user=Depends(auth.get_current_user), db: Session = Depends(get_db)):
    _m._get_case(db, case_id, user)
    rows = db.query(models.Invoice).filter_by(case_id=case_id).all()
    return [{"invoice_id": i.invoice_id, "invoice_no": i.invoice_no, "service_type": i.service_type,
             "amount": i.amount, "ppn": i.ppn, "total": i.total, "currency": _m._invoice_currency(db, i),
             "status": ("waiting_payment" if i.status == "unpaid" else i.status),
             "payment_ref": i.payment_ref, "due_date": str(i.due_date) if i.due_date else None,
             "line_items": _m._invoice_line_items(db, case_id, i.invoice_id)}
            for i in rows]


@router.post("/cases/{case_id}/invoices")
def add_invoice(case_id: str, body: schemas.InvoiceReq,
                user=Depends(auth.require_roles("consultant")), db: Session = Depends(get_db)):
    c = _m._get_case(db, case_id, user)
    _m._assert_case_open(c)   # 종결 케이스 쓰기 차단(R1-1)
    # 수정요청 001 · 계약 큐 P1 데이터 게이트 — 계약 최종 확인(confirmed) 후에만 청구서 생성.
    _ct = db.query(models.Contract).filter_by(case_id=case_id).first()
    if not _ct or _ct.status not in ("confirmed", "invoiced", "paid"):
        raise HTTPException(409, {"code": "CONTRACT_NOT_CONFIRMED",
                                  "detail": "계약 최종 확인(관리자) 후에만 청구서를 생성할 수 있습니다."})
    # P1-#1: 라인아이템이 있으면 DPP(amount)는 라인 합계로 산정(특수조항 수동조정 반영).
    items = _m._norm_line_items(body.line_items)
    amount = round(sum(it["amount"] for it in items), 2) if items else body.amount
    # MA1: 부가세율은 청구 설정(ppn_rate, 저장값 존중·기본 0.10)에서 — 0.11 하드코딩 제거
    ppn = round(amount * float(_m._billing_settings(db, c.org_id).get("ppn_rate", 0.10)), 2)
    total = round(amount + ppn, 2)
    inv = models.Invoice(case_id=case_id, service_type=body.service_type, amount=amount,
                         ppn=ppn, total=total, currency=_m._case_currency(db, case_id), status="waiting_payment",
                         due_date=datetime.utcnow() + timedelta(days=14))
    db.add(inv)
    db.flush()
    inv.invoice_no = "INV-" + inv.invoice_id[:8].upper()
    inv.payment_ref = "PAY-" + inv.invoice_id[:8].upper()
    if items:
        sm.record_event(db, c, c.status, c.status, "invoice.line_items", user["role"], user["uid"],
                        {"invoice_id": inv.invoice_id, "items": items, "amount": amount})
    _m._audit(db, user, "payment.invoice.create", "invoice", inv.invoice_id, case_id,
           {"total": total, "service_type": body.service_type}, commit=False)
    sm.record_event(db, c, c.status, c.status, "invoice.create", user["role"], user["uid"],
                    {"service_type": body.service_type, "total": total})
    db.commit()
    return {"invoice_id": inv.invoice_id, "invoice_no": inv.invoice_no, "ppn": ppn, "total": total,
            "status": inv.status, "payment_ref": inv.payment_ref, "currency": _m._invoice_currency(db, inv),
            "due_date": str(inv.due_date), "line_items": items}


def _on_invoice_paid(db, c, user):
    """인보이스가 paid/confirmed로 확정되는 시점의 케이스 상태 게이트(멱등).
    결제 완료 후 모의심사 진입 단계(document_pre_audit_requested)로 전이 — 단,
    상태머신 가드를 통과할 때만(강제 점프 금지). 이미 모의심사/이후 단계거나
    유효 전이가 아니면 조용히 no-op. 전이 시 담당자(오디터) 배정 태스크+알림 생성.
    스키마 무변경 — 배정 전용 모델이 없어 WorkflowEvent + Notification 큐로 기록."""
    target = "document_pre_audit_requested"
    # 이미 모의심사/그 이후 단계면 재전이·중복알림 금지(멱등)
    if c.status in _m.MOCK_AUDIT_STAGES:
        return None
    if _m._guard_invoice_receipts(db, c):
        return None
    ok, _blk = sm.can_transition(db, c, target)
    if not ok:
        return None  # 가드 실패/유효 전이 아님 → 상태 유지(no-op)
    frm = c.status
    sm.apply_side_effects(c, target)
    c.status = target
    sm.record_event(db, c, frm, target, "payment.gate",
                    (user or {}).get("role", "system"), (user or {}).get("uid"),
                    {"trigger": "invoice_paid"})
    # 모의심사 담당자 배정 태스크(배정 전용 모델 부재 → 이벤트로 기록) + 알림
    sm.record_event(db, c, target, target, "mock_audit.task_created",
                    "system", None, {"assigned_role": "auditor"})
    _m._notify(db, c, "mock_audit.assigned", role="auditor",
            msg=("mock_audit.assigned", {}))
    return target


@router.patch("/invoices/{invoice_id}/pay")
def pay_invoice(invoice_id: str, user=Depends(auth.require_roles("operator")),
                db: Session = Depends(get_db)):
    # 결제 확정은 운영자(operator/admin)만 — 신청자·컨설턴트가 돈을 안 내고 paid 로 찍어
    # 모의심사 게이트를 통과시키던 자기결제 결함(감사 K2) 차단.
    _m._payment_lock(db)
    inv = db.get(models.Invoice, invoice_id)
    if not inv:
        raise HTTPException(404, {"code": "INVOICE_NOT_FOUND"})
    c = _m._get_case(db, inv.case_id, user)
    before = inv.status
    _m._transition_invoice(db, inv, "paid", user=user, confirm_pending=True)
    if before != "paid":
        sm.record_event(db, c, c.status, c.status, "invoice.pay", user["role"], user["uid"],
                        {"invoice_id": invoice_id})
        _m._audit(db, user, "payment.confirm", "invoice", invoice_id, inv.case_id, commit=False)
    db.commit()
    return {"invoice_id": invoice_id, "status": inv.status}




# ---------- 대시보드 분석 (§11.3 analytics) ----------
# ===== SRS ⑧ 기간별 인증 현황·보고서 =====
REPORT_GRANULARITIES = ("daily", "weekly", "monthly", "quarterly", "half", "yearly")


def _period_range(granularity, d):
    """기간 [start, end) 와 라벨. d 는 date."""
    import calendar
    if granularity == "daily":
        s = d; e = d + timedelta(days=1); label = d.isoformat()
    elif granularity == "weekly":
        s = d - timedelta(days=d.weekday()); e = s + timedelta(days=7); label = "%s ~ %s" % (s.isoformat(), (e - timedelta(days=1)).isoformat())
    elif granularity == "monthly":
        s = d.replace(day=1); e = (s.replace(day=28) + timedelta(days=4)).replace(day=1); label = s.strftime("%Y-%m")
    elif granularity == "quarterly":
        qm = ((d.month - 1) // 3) * 3 + 1; s = d.replace(month=qm, day=1)
        e = (s.replace(month=qm + 2, day=28) + timedelta(days=4)).replace(day=1); label = "%d Q%d" % (d.year, (d.month - 1) // 3 + 1)
    elif granularity == "half":
        hm = 1 if d.month <= 6 else 7; s = d.replace(month=hm, day=1)
        e = date(d.year + 1, 1, 1) if hm == 7 else d.replace(month=7, day=1); label = "%d H%d" % (d.year, 1 if hm == 1 else 2)
    else:
        s = d.replace(month=1, day=1); e = date(d.year + 1, 1, 1); label = str(d.year)
    return s, e, label


def _prev_period(granularity, s):
    return _m._period_range(granularity, s - timedelta(days=1))


def _in(dt, s, e):
    if dt is None:
        return False
    d = dt.date() if isinstance(dt, datetime) else dt
    return s <= d < e


def _report_metrics(db, cases, s, e):
    """RPT-02 주요 지표 — 기간 [s,e)."""
    ids = {c.case_id for c in cases}
    evs = (db.query(models.WorkflowEvent).filter(models.WorkflowEvent.case_id.in_(list(ids)) if ids else False).all()) if ids else []
    def cnt(action=None, to_status=None):
        return sum(1 for ev in evs if _m._in(ev.created_at, s, e) and (action is None or ev.action == action) and (to_status is None or ev.to_status == to_status))
    new_cases = sum(1 for c in cases if _m._in(c.created_at, s, e))
    eligible = sum(1 for ev in evs if _m._in(ev.created_at, s, e) and ev.action == "eligibility.verdict" and (ev.payload or {}).get("verdict") == "eligible")
    signed_evs = [ev for ev in evs if _m._in(ev.created_at, s, e) and ev.action == "contract.signed"]
    contract_amount = 0.0
    for ev in signed_evs:
        ct = db.query(models.Contract).filter_by(case_id=ev.case_id).order_by(models.Contract.created_at.desc()).first()
        contract_amount += float(ct.fee or 0) if ct else 0.0
    pays = db.query(models.Payment).filter(models.Payment.case_id.in_(list(ids)) if ids else False).all() if ids else []
    paid_amount = round(sum(float(p.amount or 0) for p in pays if p.status == "confirmed" and _m._in(p.paid_at, s, e)), 2)
    certs = (db.query(models.HalalCertificate)
             .filter(models.HalalCertificate.case_id.in_(list(ids)),
                     models.HalalCertificate.status.is_distinct_from("external")).all() if ids else [])   # MA7: 외부 인증서는 발급 실적 아님
    issued = sum(1 for ct in certs if ct.issue_date and s.isoformat() <= ct.issue_date[:10] < e.isoformat())
    return {"new_cases": new_cases, "eligible": eligible, "contracts_signed": len(signed_evs),
            "contract_amount": round(contract_amount, 2), "paid_amount": paid_amount,
            "onsite_audits": cnt(to_status="onsite_audit_in_progress"), "fatwa_submitted": cnt(action="audit_report.send_fatwa"),
            "certificates_issued": issued}, evs, pays, certs


def _report_trend(db, cases, evs, pays, certs, granularity, s, e):
    """RPT-03 추이 — daily/weekly 는 일 단위, 그 외 월 단위 버킷."""
    unit = "day" if granularity in ("daily", "weekly") else "month"
    def key(d):
        # datetime is a date subclass: test the more specific type first.
        # Cases, signatures and payments must all use the calendar bucket key.
        d = d.date() if isinstance(d, datetime) else d
        return d.isoformat() if unit == "day" else d.strftime("%Y-%m")
    buckets = {}
    cur = s
    while cur < e:
        buckets[key(cur)] = {"new_cases": 0, "contracts_signed": 0, "certificates_issued": 0, "paid_amount": 0.0}
        cur = cur + timedelta(days=1) if unit == "day" else (cur.replace(day=28) + timedelta(days=4)).replace(day=1)
    for c in cases:
        if _m._in(c.created_at, s, e):
            buckets[key(c.created_at)]["new_cases"] += 1
    for ev in evs:
        if ev.action == "contract.signed" and _m._in(ev.created_at, s, e):
            buckets[key(ev.created_at)]["contracts_signed"] += 1
    for p in pays:
        if p.status == "confirmed" and _m._in(p.paid_at, s, e):
            buckets[key(p.paid_at)]["paid_amount"] += float(p.amount or 0)
    for ct in certs:
        if ct.issue_date and s.isoformat() <= ct.issue_date[:10] < e.isoformat():
            k = ct.issue_date[:10] if unit == "day" else ct.issue_date[:7]
            if k in buckets:
                buckets[k]["certificates_issued"] += 1
    return [dict(bucket=k, **v) for k, v in buckets.items()]


def _report_actions(db, cases):
    """RPT-06 조치 필요 — 접수 대기·서명 대기·입금 기한 경과·입금 확인·서브 확인 대기·오디터 배정 필요."""
    now = datetime.utcnow()
    ids = [c.case_id for c in cases]
    formal_wait = [c.case_id for c in cases if nav8.formal_state(db, c.case_id) == "submitted"]
    sig_wait = [ct.case_id for ct in db.query(models.Contract).filter(models.Contract.case_id.in_(ids) if ids else False).all()
                if ct.status in ("sent", "received", "signing")] if ids else []
    invs = db.query(models.Invoice).filter(models.Invoice.case_id.in_(ids) if ids else False).all() if ids else []
    overdue = [i.case_id for i in invs if i.status == "waiting_payment" and i.due_date and i.due_date < now]
    verify = [i.case_id for i in invs if i.status == "need_verification"]
    pend2 = db.query(models.ApprovalRequest).filter_by(status="pending").count()
    assigned = {(ev.payload or {}).get("auditor_id") and ev.case_id for ev in db.query(models.WorkflowEvent)
                .filter(models.WorkflowEvent.action == "ops.auditor_assigned", models.WorkflowEvent.case_id.in_(ids) if ids else False).all()} if ids else set()
    need_assign = [c.case_id for c in cases if c.status in ("consultant_review", "document_pre_audit_requested") and c.case_id not in assigned]
    return {"formal_wait": formal_wait, "signature_wait": sig_wait, "payment_overdue": overdue, "payment_verify": verify,
            "two_person_pending": pend2, "auditor_unassigned": need_assign}


def _build_period_report(db, user, granularity, d):
    if granularity not in _m.REPORT_GRANULARITIES:
        raise HTTPException(422, {"code": "BAD_GRANULARITY", "allowed": list(_m.REPORT_GRANULARITIES)})
    s, e, label = _m._period_range(granularity, d)
    today = date.today()
    in_progress = s <= today < e
    eff_e = min(e, today + timedelta(days=1)) if in_progress else e
    cases = _m._ops_cases(db, user)
    m, evs, pays, certs = _m._report_metrics(db, cases, s, eff_e)
    ps, pe, plabel = _m._prev_period(granularity, s)
    pm, _, _, _ = _m._report_metrics(db, cases, ps, pe)
    delta = {k: (m[k] - pm[k]) for k in m}
    # RPT-04 현재 진행(오늘 기준)
    steps = {i: 0 for i in range(len(nav8.STEP8_LABELS))}
    stages = {}
    sectors = {k: {"applied": 0, "issued": 0} for k in _m.SECTOR_KO}
    cert_case = {ct.case_id for ct in certs if ct.issue_date and s.isoformat() <= ct.issue_date[:10] < eff_e.isoformat()}
    for c in cases:
        s8 = nav8.compute_step8(db, c)
        if not s8["closed"]:          # R1-1: 종결 케이스는 '현재 진행' 단계 집계에서 뺀다
            steps[s8["step"]] += 1
        sec = (c.profile_ext or {}).get("sector")
        if sec in sectors:
            if _m._in(c.created_at, s, eff_e):
                sectors[sec]["applied"] += 1
            if c.case_id in cert_case:
                sectors[sec]["issued"] += 1
    # RPT-05 단계 처리 실적(기간 내 전이 to_status 상위 12) · 심사원별 처리 건수
    auditors = {}
    users = {u.user_id: u for u in db.query(models.User).filter_by(role="auditor").all()}
    for ev in evs:
        if not _m._in(ev.created_at, s, eff_e):
            continue
        if ev.to_status and ev.to_status != ev.from_status:
            stages[ev.to_status] = stages.get(ev.to_status, 0) + 1
        if ev.actor_id in users:
            auditors[users[ev.actor_id].username] = auditors.get(users[ev.actor_id].username, 0) + 1
    stages_top = sorted(stages.items(), key=lambda x: -x[1])[:12]
    return {"granularity": granularity, "date": d.isoformat(), "period": {"start": s.isoformat(), "end": (eff_e - timedelta(days=1)).isoformat(), "label": label, "in_progress": in_progress},
            "previous": {"start": ps.isoformat(), "end": (pe - timedelta(days=1)).isoformat(), "label": plabel},
            "metrics": m, "previous_metrics": pm, "delta": delta,
            "trend": _m._report_trend(db, cases, evs, pays, certs, granularity, s, eff_e),
            "in_progress_steps": [{"step": i, "label": nav8.STEP8_LABELS[i], "count": steps[i]} for i in steps],
            "stages": [{"status": k, "count": v} for k, v in stages_top],
            "sectors": [{"sector": k, "label": _m.SECTOR_KO[k], **v} for k, v in sectors.items()],
            "auditors": [{"auditor": k, "count": v} for k, v in sorted(auditors.items(), key=lambda x: -x[1])],
            "actions": _m._report_actions(db, cases)}


@router.get("/admin/reports/period")
def admin_report_period(granularity: str = Query("monthly"), date_: str = Query(None, alias="date"),
                        user=Depends(auth.require_roles("operator", "fatwa_liaison", "auditor")), db: Session = Depends(get_db)):
    """RPT-01~06 — 기간 선택(일·주·월·분기·반기·연), 진행 중 기간은 오늘까지 집계 + 전기 비교."""
    try:
        d = date.fromisoformat(date_) if date_ else date.today()
    except ValueError:
        raise HTTPException(422, {"code": "BAD_DATE"})
    return _m._build_period_report(db, user, granularity, d)


def _report_text(r, report_no):
    m, pm, dl = r["metrics"], r["previous_metrics"], r["delta"]
    def row(k, label, money=False):
        f = (lambda v: format(int(v), ",") + " 원") if money else (lambda v: str(v))
        return "- %s: %s (전기 %s, %s%s)" % (label, f(m[k]), f(pm[k]), "+" if dl[k] >= 0 else "", f(dl[k]))
    L = ["■ 인증 현황 보고서 %s" % report_no, "기간: %s (%s ~ %s)%s" % (r["period"]["label"], r["period"]["start"], r["period"]["end"], " · 진행 중(오늘까지)" if r["period"]["in_progress"] else ""),
         "전기: %s" % r["previous"]["label"], "", "■ 주요 지표",
         row("new_cases", "신규 신청"), row("eligible", "인증 가능 판정"), row("contracts_signed", "계약 체결"),
         row("contract_amount", "계약 금액", True), row("paid_amount", "입금액", True), row("onsite_audits", "현장심사"),
         row("fatwa_submitted", "샤리아 상정"), row("certificates_issued", "인증서 발급"), "", "■ 현재 진행(단계별)"]
    L += ["- %s: %d건" % (x["label"], x["count"]) for x in r["in_progress_steps"]]
    L += ["", "■ 단계별 처리 실적"] + (["- %s: %d" % (x["status"], x["count"]) for x in r["stages"]] or ["- 없음"])
    L += ["", "■ 분야별 신청·발급"] + ["- %s: 신청 %d · 발급 %d" % (x["label"], x["applied"], x["issued"]) for x in r["sectors"]]
    L += ["", "■ 심사원별 처리 건수"] + (["- %s: %d" % (x["auditor"], x["count"]) for x in r["auditors"]] or ["- 없음"])
    a = r["actions"]
    L += ["", "■ 조치 필요", "- 접수 대기 %d · 서명 대기 %d · 입금 기한 경과 %d · 입금 확인 %d · 서브 확인 대기 %d · 오디터 배정 필요 %d"
          % (len(a["formal_wait"]), len(a["signature_wait"]), len(a["payment_overdue"]), len(a["payment_verify"]), a["two_person_pending"], len(a["auditor_unassigned"]))]
    L += ["", "■ 결재", "작성: ____________    검토: ____________    승인: ____________", "", "※ 생성 시점의 수치로 고정 보관됩니다(RPT-07)."]
    return "\n".join(L)


@router.post("/admin/reports")
def admin_report_create(body: dict = None, user=Depends(auth.require_roles("operator")), db: Session = Depends(get_db)):
    """RPT-07 보고서 생성 — 번호 부여(RPT-연도-NNN)·수치 고정 보관(GeneratedDocument period_report + 이벤트 스냅샷)."""
    import json as _json
    import types as _types
    b = dict(body or {})
    try:
        d = date.fromisoformat(b.get("date")) if b.get("date") else date.today()
    except ValueError:
        raise HTTPException(422, {"code": "BAD_DATE"})
    r = _m._build_period_report(db, user, b.get("granularity") or "monthly", d)
    shim = _types.SimpleNamespace(case_id="reports:" + (user.get("org_id") or "org_demo"), org_id=user.get("org_id"))
    n = db.query(models.WorkflowEvent).filter_by(case_id=shim.case_id, action="report.issued").count() + 1
    report_no = "RPT-%d-%03d" % (d.year, n)
    text = _m._report_text(r, report_no)
    g = _m._save_gendoc(db, shim, "period_report", text, user, status="final")
    sm.record_event(db, shim, "report", "report", "report.issued", user["role"], user["uid"],
                    {"report_no": report_no, "gen_doc_id": g.gen_doc_id, "granularity": r["granularity"], "period": r["period"],
                     "metrics": r["metrics"], "previous_metrics": r["previous_metrics"]})
    db.commit()
    return {"ok": True, "report_no": report_no, "gen_doc_id": g.gen_doc_id, "period": r["period"], "metrics": r["metrics"]}


@router.get("/admin/reports")
def admin_report_list(user=Depends(auth.require_roles("operator", "fatwa_liaison", "auditor")), db: Session = Depends(get_db)):
    rows = (db.query(models.WorkflowEvent).filter_by(case_id="reports:" + (user.get("org_id") or "org_demo"), action="report.issued")
            .order_by(models.WorkflowEvent.created_at.desc()).limit(100).all())
    return {"items": [dict(e.payload or {}, at=e.created_at.isoformat() if e.created_at else None, by=e.actor_id) for e in rows]}


@router.get("/admin/reports/{gen_doc_id}")
def admin_report_get(gen_doc_id: str, user=Depends(auth.require_roles("operator", "fatwa_liaison", "auditor")), db: Session = Depends(get_db)):
    g = db.get(models.GeneratedDocument, gen_doc_id)
    if not g or g.doc_type != "period_report":
        raise HTTPException(404, {"code": "REPORT_NOT_FOUND"})
    return {"gen_doc_id": g.gen_doc_id, "content": g.content, "created_at": str(g.created_at), "status": g.status}


@router.get("/admin/reports/{gen_doc_id}/pdf")
def admin_report_pdf(gen_doc_id: str, user=Depends(auth.require_roles("operator", "fatwa_liaison", "auditor")), db: Session = Depends(get_db)):
    from fastapi.responses import Response
    g = db.get(models.GeneratedDocument, gen_doc_id)
    if not g or g.doc_type != "period_report":
        raise HTTPException(404, {"code": "REPORT_NOT_FOUND"})
    first = (g.content or "").split("\n", 1)[0].replace("■ ", "")
    pdf = _m._render_pdf(first, g.content or "", subtitle="GL HAC · 인증 현황 보고서")
    return Response(content=pdf, media_type="application/pdf", headers={"Content-Disposition": _m._content_disposition(first.replace(" ", "_") + ".pdf")})


@router.get("/analytics/summary")
def analytics_summary(user=Depends(auth.require_roles("operator")), db: Session = Depends(get_db)):
    """운영 분석 — 상태/경로/월별 추이·인증서·매출 집계(operator/admin)."""
    q = db.query(models.CaseApplication)
    if user["role"] != "admin":
        q = q.filter_by(org_id=user["org_id"])
    cases = q.all()
    by_status, by_pathway, by_month = {}, {}, {}
    for c in cases:
        by_status[c.status] = by_status.get(c.status, 0) + 1
        by_pathway[c.pathway or "undetermined"] = by_pathway.get(c.pathway or "undetermined", 0) + 1
        if c.created_at:
            mk = c.created_at.strftime("%Y-%m")
            by_month[mk] = by_month.get(mk, 0) + 1
    case_ids = [c.case_id for c in cases]
    certs = (db.query(models.HalalCertificate)
             .filter(models.HalalCertificate.case_id.in_(case_ids),
                     models.HalalCertificate.status.is_distinct_from("external")).all() if case_ids else [])   # MA7
    certs_by_month = {}
    for ct in certs:
        try:
            mk = ct.issue_date[:7]
            certs_by_month[mk] = certs_by_month.get(mk, 0) + 1
        except Exception:  # noqa: BLE001
            pass
    invs = (db.query(models.Invoice)
            .filter(models.Invoice.case_id.in_(case_ids)).all() if case_ids else [])
    revenue_paid = round(sum(i.total or 0 for i in invs if i.status == "paid"), 2)
    revenue_outstanding = round(sum(i.total or 0 for i in invs if i.status not in sm.INVOICE_SETTLED), 2)
    closed_n = sum(n for st_, n in by_status.items() if st_ in sm.TERMINAL_STATES)   # R1-1
    return {"cases_total": len(cases), "cases_by_status": by_status, "cases_by_pathway": by_pathway,
            "cases_closed": closed_n, "cases_open": len(cases) - closed_n,
            "cases_by_month": by_month, "certificates_active": len([x for x in certs if x.status == "active"]),
            "certs_by_month": certs_by_month, "revenue_paid": revenue_paid,
            "revenue_outstanding": revenue_outstanding}


@router.get("/admin/orgs/{org_id}/overview")
def admin_org_overview(org_id: str, user=Depends(auth.require_roles()), db: Session = Depends(get_db)):
    """멀티테넌트 admin — 조직별 개요(admin 전용)."""
    cases = db.query(models.CaseApplication).filter_by(org_id=org_id).all()
    case_ids = [c.case_id for c in cases]
    by_status = {}
    for c in cases:
        by_status[c.status] = by_status.get(c.status, 0) + 1
    users = db.query(models.User).filter_by(org_id=org_id).count()
    certs = (db.query(models.HalalCertificate)
             .filter(models.HalalCertificate.case_id.in_(case_ids), models.HalalCertificate.status == "active").count()
             if case_ids else 0)
    invs = (db.query(models.Invoice).filter(models.Invoice.case_id.in_(case_ids)).all() if case_ids else [])
    paid_by_currency = {}
    for inv in invs:
        if inv.status == "paid":
            cur = _m._invoice_currency(db, inv)
            paid_by_currency[cur] = paid_by_currency.get(cur, 0) + (inv.total or 0)
    return {"org_id": org_id, "cases": len(cases), "users": users, "certificates": certs,
            "by_status": by_status,
            "by_currency": [{"currency": cur, "revenue_paid": round(amount, 2)}
                            for cur, amount in sorted(paid_by_currency.items())],
            "revenue_paid": round(sum(i.total or 0 for i in invs if i.status == "paid"), 2)}


@router.get("/cases/{case_id}/discussions")
def list_discussions(case_id: str, target: str = None,
                     user=Depends(auth.get_current_user), db: Session = Depends(get_db)):
    """S4-4: target 쿼리 파라미터로 섹션별 필터 지원."""
    _m._get_case(db, case_id, user)
    q = db.query(models.Discussion).filter_by(case_id=case_id)
    if target:
        q = q.filter(models.Discussion.target == target)
    rows = q.order_by(models.Discussion.created_at).all()
    return [{"id": d.id, "kind": d.kind, "target": d.target, "text": d.text,
             "author_role": d.author_role, "author": d.author,
             "created_at": str(d.created_at)} for d in rows]


@router.post("/cases/{case_id}/discussions")
def add_discussion(case_id: str, body: schemas.DiscussionReq,
                   user=Depends(auth.get_current_user), db: Session = Depends(get_db)):
    c = _m._get_case(db, case_id, user)
    d = models.Discussion(case_id=case_id, kind=body.kind or "comment", target=body.target,
                          text=body.text, author_role=user["role"], author=user["username"])
    db.add(d)
    sm.record_event(db, c, c.status, c.status, "discussion.add", user["role"], user["uid"],
                    {"kind": body.kind})
    db.commit()
    return {"id": d.id}


# 케이스 상태 표기 — 사전(ENUM 축)에서 꺼낸다. 같은 상태 이름을 서버와 프런트가
# 따로 갖고 있었다. 지금은 값이 같지만 한쪽만 고쳐지는 건 시간 문제다
# (실측: 유래 표는 이미 그렇게 갈라져 한국어만 7개가 비어 있었다).
_STATE_KO = _dd_mod.code_labels("ENUM", "enum_code", "ko")


def state_label(code, lang="ko"):
    """상태 코드 → 표기. 모르는 코드는 코드 그대로 — 지어내지 않는다."""
    return _dd_mod.code_labels("ENUM", "enum_code", lang).get(code, code)


_WF_COMMON = [("prep", "신청서 작성", ["onboarding", "application_draft"]),
              ("assess", "AI 사전평가", ["ai_pre_assessment_ready", "ai_pre_assessment_running"]),
              ("pathway", "경로 판정", ["pathway_determination"])]
_WF_SEHATI = [("sd_sjph", "SJPH·동반자 검증", ["self_declare_eligible", "sjph_lite_prepared", "pendamping_verification"]),
              ("sd_submit", "자기선언 제출", ["self_declaration_submitted"]),
              ("sd_committee", "위원회 확인", ["committee_verification"]),
              ("issue", "인증서 발급", ["certificate_issued"])]
_WF_REGULER = [("rg_suppl", "보완·컨설팅", ["supplementation_required", "supplementation_submitted", "consultant_review"]),
               ("rg_doc", "문서 사전심사", ["document_pre_audit_requested", "document_pre_audit_in_review", "document_pre_audit_approved"]),
               ("rg_audit", "LPH·현장심사", ["lph_assignment", "onsite_audit_scheduled", "onsite_audit_in_progress", "corrective_action_required", "corrective_action_submitted", "audit_closed"]),
               ("rg_hpas", "HPAS·최종패키지", ["hpas_evaluation_ready", "final_package_preparation"]),
               ("rg_fatwa", "파트와 결정", ["fatwa_review", "fatwa_approved"]),
               ("issue", "인증서 발급", ["certificate_issued"])]
_WF_POST = [("post", "사후 관리·갱신", ["post_certification_monitoring", "change_impact", "renewal_preparation"])]


def _wf_phases(pathway):
    mid = _m._WF_SEHATI if pathway == "self_declare" else (_m._WF_REGULER if pathway == "reguler"
          else [("branch", "경로 결정 대기", [])])
    return _m._WF_COMMON + mid + _m._WF_POST


def _calc_readiness(db, case_id):
    """준비도 계산(auth 없이 재사용) — 문서35·SJPH30·원재료20·심사15%."""
    from ..intake import doc_requirements
    _c = db.get(models.CaseApplication, case_id)      # 면제된 서류는 분모에서도 뺀다
    req = doc_requirements(_c.pathway if _c else None,
                           (_c.profile_ext or {}).get("country") if _c else None,
                           _c.is_msme if _c else None,
                           scheme=(_c.scheme if _c else "product"),
                           logistics_scope=(_c.logistics_scope if _c else None),
                           sector=((_c.profile_ext or {}).get("sector") if _c else None))["required"]
    docs = db.query(models.DocumentAsset).filter_by(case_id=case_id).all()
    have_types = {d.doc_type for d in docs if d.review_status != "rejected"}
    doc_score = (sum(1 for r in req if r in have_types) / len(req)) if req else 1.0
    have = _m._ensure_hpas(db, case_id)
    sjph_score = sum(1 for h in have.values() if h.status == "ok") / len(_m.HPAS_ELEMENTS)
    mats = db.query(models.Material).filter_by(case_id=case_id).all()
    high = sum(1 for m in mats if m.screen_result == "BLOCK")
    med = sum(1 for m in mats if m.screen_result == "NEEDS_EVIDENCE")
    materials_evaluated = bool(mats) and all(m.screen_result in {"PASS", "CLEARED", "BLOCK", "NEEDS_EVIDENCE"} for m in mats)
    mat_score = max(0.0, 1 - high * 0.35 - med * 0.12) if materials_evaluated else None
    open_f = db.query(models.AuditFinding).filter_by(case_id=case_id, status="open").count()
    audit_evaluated = db.query(models.AuditPlan).filter_by(case_id=case_id, status="completed").first() is not None
    audit_score = max(0.0, 1 - open_f * 0.2) if audit_evaluated else None
    # 점수는 확인된 영역의 기여분만 합산. 미평가 영역은 breakdown=null로 구분한다.
    score = round((doc_score * 0.35 + sjph_score * 0.30 + (mat_score or 0) * 0.20 + (audit_score or 0) * 0.15) * 100)
    band = "ready" if score >= 80 else ("warn" if score >= 55 else "risk")
    return {"readiness": score, "band": band,
            "evaluation_complete": materials_evaluated and audit_evaluated,
            "evaluated": {"materials": materials_evaluated, "audit": audit_evaluated},
            "breakdown": {"documents": round(doc_score * 100), "sjph": round(sjph_score * 100),
                          "materials": round(mat_score * 100) if mat_score is not None else None,
                          "audit": round(audit_score * 100) if audit_score is not None else None},
            "counts": {"critical_high": high, "needs_evidence": med, "open_findings": open_f}}


@router.get("/cases/{case_id}/readiness")
def get_readiness(case_id: str, user=Depends(auth.get_current_user), db: Session = Depends(get_db)):
    """준비도 가중 점수 (v1 readiness 백엔드화)."""
    _m._get_case(db, case_id, user)
    return _m._calc_readiness(db, case_id)


@router.get("/dashboard/summary")
def dashboard_summary(user=Depends(auth.get_current_user), db: Session = Depends(get_db)):
    """대시보드 단일 집계 (P1: 프런트 N+1 제거) — KPI·상태분포·지역·작업큐·준비도·이벤트."""
    q = db.query(models.CaseApplication)
    if user["role"] != "admin":
        q = q.filter_by(org_id=user["org_id"])
    cases = q.order_by(models.CaseApplication.created_at.desc()).all()

    def _issued(s):
        return bool(s) and ("issued" in s or "certificate" in s)

    def _closed(s):                      # R1-1: 종결 4종은 진행 중도 조치 필요도 아니다('rejected' 가 'reject' 부분일치로 조치 필요에 잡히던 것 방지)
        return s in sm.TERMINAL_STATES

    def _action(s):
        return bool(s) and not _closed(s) and any(k in s for k in ("corrective", "requested", "reject", "blocked"))
    issued = sum(1 for c in cases if _issued(c.status) and not _closed(c.status))
    closed = sum(1 for c in cases if _closed(c.status))
    action = sum(1 for c in cases if not _issued(c.status) and _action(c.status))
    by_status = {}
    reg = {}
    for c in cases:
        by_status[c.status] = by_status.get(c.status, 0) + 1
        p = _m._province_of(c.factory_address or c.address)
        if p:
            reg[p] = reg.get(p, 0) + 1
    regions = [{"province": k, "count": v} for k, v in sorted(reg.items(), key=lambda x: -x[1])]
    role = user["role"]
    worklist = []
    if role in ("auditor", "operator", "admin"):
        worklist += _m._stage_queue(db, user, _m.AUDIT_STAGES)
    if role in ("fatwa_liaison", "operator", "admin"):
        worklist += _m._stage_queue(db, user, _m.FATWA_STAGES)
    readiness = []
    for c in cases[:6]:
        rd = _m._calc_readiness(db, c.case_id)
        readiness.append({"case_id": c.case_id, "company": c.company_name,
                          "pathway": c.pathway, "readiness": rd["readiness"], "band": rd["band"]})
    # 조직 격리 — 자기 조직 케이스의 이벤트만(admin은 전체). 타조직 워크플로 누수 차단.
    eq = db.query(models.WorkflowEvent)
    if user["role"] != "admin":
        case_ids = [c.case_id for c in cases]
        eq = eq.filter(models.WorkflowEvent.case_id.in_(case_ids)) if case_ids else eq.filter(False)
    events = [{"case_id": e.case_id, "from": e.from_status, "to": e.to_status, "action": e.action,
               "actor": e.actor_type, "hash": (e.row_hash or "")[:10]}
              for e in eq.order_by(models.WorkflowEvent.created_at.desc()).limit(6).all()]
    return {"kpi": {"total": len(cases), "issued": issued, "action": action, "closed": closed,
                    "in_progress": len(cases) - issued - action - closed},
            "by_status": by_status, "regions": regions,
            "unassigned": len(cases) - sum(reg.values()),
            "worklist": worklist, "readiness": readiness, "events": events}


@router.get("/cases/{case_id}/workflow")
def get_workflow(case_id: str, user=Depends(auth.get_current_user), db: Session = Depends(get_db)):
    """인증 여정(워크플로우) — 단계 진행·현재상태·다음 전이(가드)·차단사유."""
    c = _m._get_case(db, case_id, user)
    cur = c.status
    phases = _m._wf_phases(c.pathway)
    cur_idx = next((i for i, (k, ko, ss) in enumerate(phases) if cur in ss), None)
    out = []
    for i, (k, ko, ss) in enumerate(phases):
        st = "pending" if cur_idx is None else ("done" if i < cur_idx else ("current" if i == cur_idx else "pending"))
        out.append({"key": k, "label": ko, "status": st,
                    "states": [{"code": s, "label": _m._STATE_KO.get(s, s)} for s in ss]})
    nexts = []
    for ns in sorted(sm.forward_states(cur)):
        ok, bl = sm.can_transition(db, c, ns)
        nexts.append({"to": ns, "to_label": _m._STATE_KO.get(ns, ns), "allowed": ok, "blockers": bl})
    return {"state": cur, "state_label": _m._STATE_KO.get(cur, cur), "pathway": c.pathway,
            "phases": out, "next_states": nexts, "blockers": _m._case_blockers(db, c)}


# ── 워크플로우 모니터(관리자·운영자) — 전 케이스 진행단계·핸드오프·게이트 집약 ──
# 스키마 무변경: 기존 상태머신/청구/파트와 데이터를 read-only로 fold. stage→처리(대기) 역할 매핑만 신규.
# 단계 담당 — nav8._OWNER 단일 출처(v4 연결 4: v4 큐·워크플로 모니터가 같은 담당을 본다)
_STAGE_OWNER = nav8._OWNER


@router.get("/admin/workflow-monitor")
def admin_workflow_monitor(lang: str = Query("ko"),
                           user=Depends(auth.require_roles("fatwa_liaison", "operator")),
                           db: Session = Depends(get_db)):
    """관리자·운영자 워크플로우 모니터 — 전 케이스의 현재단계·다음전이·차단·핸드오프(대기 역할)·
    주요 게이트(결제/AI 사전평가/파트와) 통과·대기를 단일 집약(읽기전용). 신규 쓰기·스키마 변경 없음."""
    # 상태·단계 표기는 현황판을 보는 사람의 언어로 — 코드 그대로 두면 한국어가 남는다.
    _st = _dd_mod.code_labels("ENUM", "enum_code", lang) or _m._STATE_KO
    _wfp = _dd_mod.code_labels("WF_PHASE", "wf_phase", lang)
    q = db.query(models.CaseApplication)
    if user["role"] != "admin":
        q = q.filter_by(org_id=user["org_id"])
    cases = q.order_by(models.CaseApplication.created_at.desc()).all()
    # batch fold(N+1 회피): 케이스별 게이트 판단용 인보이스·파트와를 1회 조회로 인덱싱
    fds = {f.case_id: f for f in db.query(models.FatwaDecision).all()}
    invs = {}
    for iv in db.query(models.Invoice).all():
        invs.setdefault(iv.case_id, []).append(iv)
    # 상태 진행순 랭크(정규경로 superset) — 게이트 통과/대기 추론용
    _rank = {}
    for i, s in enumerate([s for (_k, _ko, ss) in (_m._WF_COMMON + _m._WF_REGULER + _m._WF_POST) for s in ss]):
        _rank.setdefault(s, i)
    rows, pipeline = [], {}
    gate_sum = {"payment": {"ok": 0, "wait": 0}, "ai_report": {"ok": 0, "wait": 0},
                "fatwa": {"ok": 0, "wait": 0}}
    blocked_total = 0
    for c in cases:
        cur = c.status
        phases = _m._wf_phases(c.pathway)
        cur_idx = next((i for i, (k, ko, ss) in enumerate(phases) if cur in ss), None)
        phase_key = phases[cur_idx][0] if cur_idx is not None else "branch"
        phase_label = (_wfp.get(phases[cur_idx][0]) or phases[cur_idx][1]) \
            if cur_idx is not None else (_wfp.get("branch") or "경로 결정 대기")
        if cur in sm.TERMINAL_STATES:    # R1-1: 종결 케이스는 '경로 결정 대기'가 아니라 종결 단계로
            phase_key, phase_label = "closed", {"ko": "종결", "en": "Closed", "id": "Ditutup"}.get(lang, "종결")
        pipeline[phase_key] = pipeline.get(phase_key, 0) + 1
        nxt = sorted(sm.forward_states(cur))
        next_state = nxt[0] if nxt else None
        blockers = [] if cur in sm.TERMINAL_STATES else [b.get("code") for b in _m._case_blockers(db, c)]
        if blockers:
            blocked_total += 1
        rank = _rank.get(cur, -1)
        case_invs = invs.get(c.case_id, [])
        paid = any((iv.status or "") in ("paid", "settlement", "settled") for iv in case_invs)
        g_pay = "ok" if paid else ("wait" if case_invs else "na")
        g_ai = ("ok" if rank >= _rank.get("pathway_determination", 99)
                else ("wait" if cur in ("ai_pre_assessment_ready", "ai_pre_assessment_running") else "na"))
        fd = fds.get(c.case_id)
        g_fatwa = ("ok" if (fd and fd.final_approved_at)
                   else ("wait" if (cur in ("hpas_evaluation_ready", "final_package_preparation", "fatwa_review")
                                    or (fd and fd.decision in ("approved", "conditional"))) else "na"))
        for key, gv in (("payment", g_pay), ("ai_report", g_ai), ("fatwa", g_fatwa)):
            if gv in ("ok", "wait"):
                gate_sum[key][gv] += 1
        rows.append({"case_id": c.case_id, "company": c.company_name, "pathway": c.pathway,
                     "status": cur, "status_label": _st.get(cur, cur),
                     "closed": cur in sm.TERMINAL_STATES,
                     "phase_key": phase_key, "phase_label": phase_label,
                     "owner": _m._STAGE_OWNER.get(cur, "ops"),
                     "next_state": next_state,
                     "next_label": _st.get(next_state, next_state) if next_state else None,
                     "blockers": blockers, "blocker_count": len(blockers),
                     "due_date": c.due_date,
                     "gates": {"payment": g_pay, "ai_report": g_ai, "fatwa": g_fatwa}})
    _porder = ["prep", "assess", "pathway", "branch", "sd_sjph", "sd_submit", "sd_committee",
               "rg_suppl", "rg_doc", "rg_audit", "rg_hpas", "rg_fatwa", "issue", "post"]
    # 단계명은 운영자·심사자가 현황판에서 읽는다 — 화면 언어를 따른다.
    _plabel = {seg[0]: seg[1] for seg in (_m._WF_COMMON + _m._WF_SEHATI + _m._WF_REGULER + _m._WF_POST)}
    _plabel["branch"] = "경로 결정 대기"
    _plabel.update({k: v for k, v in
                    _dd_mod.code_labels("WF_PHASE", "wf_phase", lang).items() if v})
    pipeline_out = [{"key": k, "label": _plabel.get(k, k), "count": pipeline[k]}
                    for k in _porder if pipeline.get(k)]
    return {"cases": rows, "pipeline": pipeline_out, "gates_summary": gate_sum,
            "totals": {"cases": len(cases), "blocked": blocked_total}}


# ══ M01 최고운영자 운영현황 대시보드 (P0-3차) ═════════════════════════════
# 스키마 무변경: CaseApplication/WorkflowEvent/Notification/User/Facility 조회·집계만.
# 신규 승인/거절/배정은 WorkflowEvent(latest-wins) + Notification 큐로 기록(전용 테이블 없음).
_OPS_PENDING_STATES = {"onboarding"}          # 신규 업체 승인 대기(초기 상태)
_ONSITE_STATES = {"onsite_audit_scheduled", "onsite_audit_in_progress"}
_DOCAUDIT_STATES = {"document_pre_audit_requested", "document_pre_audit_in_review"}


def _ops_cases(db, user):
    """운영자 스코프 케이스 — 인증기관 역할(admin·operator·fatwa_liaison)=전체, 오디터=배정 케이스, 그 외=자기 조직.
    업체가 각자 조직을 가지면서(10/04 분리) operator 가 자기 조직만 보던 종전 규칙은 운영 화면을 비웠다(/cases 와 동일 기준)."""
    q = db.query(models.CaseApplication)
    if user["role"] in _m.CERTIFIER_ROLES:
        pass
    elif user["role"] == "auditor":
        q = q.filter(models.CaseApplication.case_id.in_(_m._assigned_case_ids(db, user["uid"]) or [""]))
    else:
        q = q.filter_by(org_id=user["org_id"])
    return q.order_by(models.CaseApplication.created_at.desc()).all()


def _ops_fac_province(db, user):
    """org_id → province(첫 시설 city/address 기반). 케이스 주소에 지역이 없을 때 보조."""
    q = db.query(models.Facility)
    if user["role"] != "admin":
        q = q.filter_by(org_id=user["org_id"])
    out = {}
    for f in q.all():
        if f.org_id in out:
            continue
        prov = _m._province_of(f.city or f.address)
        if prov:
            out[f.org_id] = prov
    return out


def _case_province(c, fac_map):
    return _m._province_of(c.factory_address or c.address) or fac_map.get(c.org_id)


def _ops_latest_company_decision(db, case_ids):
    """케이스별 최신 신규업체 승인/거절 결정(ops.company_*, latest-wins)."""
    out = {}
    if not case_ids:
        return out
    evs = (db.query(models.WorkflowEvent)
           .filter(models.WorkflowEvent.action.in_(["ops.company_approved", "ops.company_rejected"]),
                   models.WorkflowEvent.case_id.in_(case_ids))
           .order_by(models.WorkflowEvent.created_at.asc(),
                     models.WorkflowEvent.event_id.asc()).all())
    for e in evs:   # asc 순회 → 마지막(최신)이 out에 남음
        # Older versions recorded approval even when the transition failed.
        if (e.action == "ops.company_approved" and "transitioned_to" in (e.payload or {})
                and not e.payload["transitioned_to"]):
            continue
        out[e.case_id] = "approved" if e.action.endswith("approved") else "rejected"
    return out


def _ops_latest_assignment(db, case_ids):
    """케이스별 최신 오디터 배정(ops.auditor_assigned, latest-wins) + 수락/거절 응답 병합.

    수락 루프(스키마 무변경): 배정 이벤트 이후에 기록된 auditor.assignment_response 중
    같은 auditor_id·같은 배정시각 이후의 최신 응답을 accept_status로 붙인다.
      accept_status: pending | accepted | rejected
    """
    out = {}
    if not case_ids:
        return out
    evs = (db.query(models.WorkflowEvent)
           .filter(models.WorkflowEvent.action.in_(("ops.auditor_assigned",
                                                    _m.ASSIGN_RESPONSE_ACTION)),
                   models.WorkflowEvent.case_id.in_(case_ids))
           .order_by(models.WorkflowEvent.created_at.asc(),
                     models.WorkflowEvent.event_id.asc()).all())
    for e in evs:
        p = e.payload or {}
        if e.action == "ops.auditor_assigned":
            out[e.case_id] = dict(p, accept_status="pending", reject_reason=None,
                                  responded_at=None)
        else:   # 응답 — 현재 배정된 오디터의 응답만 반영(재배정 시 자동 무효화)
            cur = out.get(e.case_id)
            if cur and p.get("auditor_id") == cur.get("auditor_id"):
                cur["accept_status"] = p.get("decision") or "pending"
                cur["reject_reason"] = p.get("reason")
                cur["responded_at"] = str(e.created_at)
    return out


def _is_demo_auditor(user):
    # 샘플은 시드 계정(auditor1~3)만 — 'test' 같은 이름으로 실제 계정을 숨기지 않는다(2026-11-11 운영: 오디터 2명 중 1명만 보임)
    return user.org_id == "org_demo" and user.username in set(auth.DEFAULT_AUDITOR_PROFILES)


def _ops_auditor_users(db, user):
    q = db.query(models.User).filter_by(role="auditor")
    if user["role"] != "admin":
        q = q.filter_by(org_id=user["org_id"])
    return q.all()


def _ops_regions_data(db, user, cases=None, fac_map=None):
    cases = _m._ops_cases(db, user) if cases is None else cases
    fac_map = _m._ops_fac_province(db, user) if fac_map is None else fac_map
    buckets = {}
    for c in cases:
        prov = _m._case_province(c, fac_map)
        key = prov or "미지정"
        buckets.setdefault(key, []).append(
            {"case_id": c.case_id, "company": c.company_name, "status": c.status,
             "status_label": _m._STATE_KO.get(c.status, c.status), "pathway": c.pathway})
    regions = [{"province": k, "count": len(v), "cases": v}
               for k, v in sorted(buckets.items(), key=lambda x: (-len(x[1]), x[0]))]
    has_data = any(k != "미지정" for k in buckets)
    return {"regions": regions, "has_region_data": has_data, "total": len(cases),
            "unassigned_region": len(buckets.get("미지정", []))}


def _ops_capacity_data(db, user, cases=None):
    cases = _m._ops_cases(db, user) if cases is None else cases
    by_status = {}
    for c in cases:
        by_status[c.status] = by_status.get(c.status, 0) + 1
    status_rows = [{"status": s, "label": _m._STATE_KO.get(s, s), "count": n}
                   for s, n in sorted(by_status.items(), key=lambda x: -x[1])]
    backlog = {
        "pending_company": sum(1 for c in cases if c.status in _m._OPS_PENDING_STATES),
        "doc_audit_wait": sum(1 for c in cases if c.status in _m._DOCAUDIT_STATES),
        "onsite_wait": sum(1 for c in cases if c.status in _m._ONSITE_STATES),
        "fatwa_wait": sum(1 for c in cases if c.status in _m.FATWA_STAGES),
        "corrective_wait": sum(1 for c in cases if c.status == "corrective_action_required"),
    }
    assignments = _m._ops_latest_assignment(db, [c.case_id for c in cases])
    load = {}
    for p in assignments.values():
        aid = p.get("auditor_id")
        if aid:
            load[aid] = load.get(aid, 0) + 1
    auditors = _m._ops_auditor_users(db, user)
    auditor_load = [{"user_id": a.user_id, "username": a.username, "load": load.get(a.user_id, 0)}
                    for a in sorted(auditors, key=lambda a: -load.get(a.user_id, 0))]
    return {"by_status": status_rows, "backlog": backlog, "auditor_load": auditor_load,
            "total": len(cases)}


def _ops_pending_data(db, user, cases=None, fac_map=None):
    cases = _m._ops_cases(db, user) if cases is None else cases
    fac_map = _m._ops_fac_province(db, user) if fac_map is None else fac_map
    onboarding = [c for c in cases if c.status in _m._OPS_PENDING_STATES]
    decisions = _m._ops_latest_company_decision(db, [c.case_id for c in onboarding])
    out = []
    for c in onboarding:
        if decisions.get(c.case_id) == "rejected":
            continue   # 이미 거절 처리된 건 대기목록에서 제외
        px = c.profile_ext or {}
        out.append({"case_id": c.case_id, "company": c.company_name, "org_id": c.org_id,
                    "region": _m._case_province(c, fac_map) or "미지정",
                    "created_at": c.created_at.isoformat() if c.created_at else None,
                    "sector": px.get("business_type") or px.get("registration_type") or None,
                    "nib": c.nib, "responsible_person": c.responsible_person})
    return {"items": out, "count": len(out)}




_EXPORTED = [
    k for k in list(globals())
    if k not in _PRE_KEYS and not k.startswith("__") and k not in ("_EXPORTED",)
]


def _export_to_main():
    g = globals()
    for k in _EXPORTED:
        if k not in _m.__dict__:
            _m.__dict__[k] = g[k]
