"""Domain router extracted from app/main.py (auditor_ops)."""

import os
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

# ── 심사원 배정 양식 (Audit Team Deployment Form) ────────────────────────
# 심사기관이 어느 심사팀을 어느 업체에 보내는지 확정하는 문서다. 이해충돌 고지가
# 붙어 있어(최근 2년 내 SJPH/HPAS 컨설팅 접촉 시 교체) 서명 전에 심사원이 읽어야 한다.
#
# 서명자는 설정값으로 둔다 — 담당자가 바뀔 때 코드를 고치지 않게. 기본값은 현행 양식.
DEPLOY_SIGNERS = [
    {"key": "coordinator",
     "name": os.environ.get("GLHAC_DEPLOY_COORDINATOR", "Hadiputra Rizky"),
     "title": os.environ.get("GLHAC_DEPLOY_COORDINATOR_TITLE", "Halal Auditor Coordinator")},
    {"key": "impartiality",
     "name": os.environ.get("GLHAC_DEPLOY_IMPARTIALITY", "Park Kyung Mi"),
     "title": os.environ.get("GLHAC_DEPLOY_IMPARTIALITY_TITLE", "Impartiality Committee")},
]

DEPLOY_NOTICE = ("If you have had any contact with the Company in relation to SJPH/HPAS "
                 "consultancy in the last two years, please notify your supervisor "
                 "immediately to be replaced by another Auditor.")

_DEPLOY_POSITION = {"ketua": "Lead Auditor", "anggota": "Auditor",
                    "observer": "Observer", "expert": "Technical Expert"}


def _deploy_form_data(db, c):
    """양식에 들어갈 값 — 없는 값은 빈칸으로 둔다.

    지어내지 않는다. 심사원이 서명하는 문서에 시스템이 만든 값이 들어가면, 틀려도
    아무도 모른 채 확정된다. 비어 있으면 사람이 채우거나 데이터를 고치면 된다."""
    pe = c.profile_ext or {}
    prods = db.query(models.Product).filter_by(case_id=c.case_id).all()
    kinds = []
    for pr in prods:
        k = (pr.category or "").strip()
        if k and k not in kinds:
            kinds.append(k)
    # 제품 유형(category)이 비면 제품명으로 대신하지 않는다 — 다른 개념이다.
    plan = (db.query(models.AuditPlan).filter_by(case_id=c.case_id)
            .order_by(models.AuditPlan.created_at.desc()).first())
    pool = (db.query(models.AuditorPool).filter_by(case_id=c.case_id)
            .order_by(models.AuditorPool.assigned_at).all())
    team = [{"no": i, "name": a.name or "",
             "position": _m._DEPLOY_POSITION.get((a.role_in_team or "").lower(),
                                              a.role_in_team or ""),
             "cert_no": a.cert_no or ""}
            for i, a in enumerate(pool, 1)]
    if not team and plan and isinstance(plan.auditors, list):
        # 심사원 풀이 비어 있어도 배정 계획에 이름이 잡혀 있으면 그것을 쓴다.
        # 직책은 계획에 없으므로 비운다 — 없는 값을 만들지 않는다.
        team = [{"no": i, "name": str(nm), "position": "", "cert_no": ""}
                for i, nm in enumerate([x for x in plan.auditors if x], 1)]
    if not team:
        # 마지막 소스 — 운영자가 배정한 오디터(ops.auditor_assigned). 배정이 곧 파견이다.
        asg = _m._ops_latest_assignment(db, [c.case_id]).get(c.case_id) or {}
        if asg.get("auditor_name"):
            team = [{"no": 1, "name": asg["auditor_name"],
                     "position": _m._DEPLOY_POSITION["ketua"], "cert_no": ""}]
    audit_date = str(plan.scheduled_date)[:10] if plan and plan.scheduled_date else ""
    if not audit_date:
        # 일정 조율로 확정된 날짜(onsite_schedule.confirm)도 정식 심사일이다.
        audit_date = ((_m._onsite_sched_state(db, c.case_id).get("confirmed") or {})
                      .get("date") or "")
    return {
        "id_no": c.nib or "",                       # NIB — 업체 식별번호
        "company_name": c.company_name or "",
        "office_address": c.address or pe.get("address") or "",
        "factory_address": c.factory_address or pe.get("factory_address") or "",
        # 제품에 유형이 안 잡혀 있으면 업체가 신고한 제품유형을 쓴다(같은 개념).
        "product_service": ", ".join(kinds) or (pe.get("product_type") or "").strip(),
        "trademark": (pe.get("trademark") or "").strip(),
        "audit_date": str(audit_date)[:10],
        "lph_name": (plan.lph_name if plan else "") or "",
        "team": team,
    }


def _deploy_form_blocks(d):
    # 라벨은 번역하지 않는다 — LPH에 제출하는 영문 정식 양식이다.
    kv = lambda label, val: {"type": "kv", "label": label, "value": val or ""}   # noqa: E731
    blocks = [   # 제목은 _render_pdf_rich 머리말이 이미 찍는다 — 여기서 또 찍지 않는다.
        kv("ID No.", d["id_no"]),
        kv("Company Name", d["company_name"]),
        kv("Office Address", d["office_address"]),
        kv("Factory Address / place of business", d["factory_address"]),
        kv("Type of Product / Service", d["product_service"]),
        kv("Trademark", d["trademark"]),
        kv("Audit Date", d["audit_date"]),
        {"type": "spacer", "h": 8},
        {"type": "table", "headers": ["No", "Name", "Position"],
         "widths": [0.1, 0.5, 0.4],
         # 정식 양식의 3칸을 그대로 유지 — 모자란 줄은 비워 손으로 채울 수 있게 둔다.
         "rows": ([[str(t["no"]), t["name"], t["position"]] for t in d["team"]]
                  + [[str(i), "", ""] for i in range(len(d["team"]) + 1, 4)])},
        {"type": "spacer", "h": 10},
        {"type": "para", "text": _m.DEPLOY_NOTICE},
        {"type": "spacer", "h": 14},
        {"type": "signature",
         "slots": [{"role": "%s · %s" % (s0["name"], s0["title"]), "name": "", "signed": False}
                   for s0 in _m.DEPLOY_SIGNERS]},
    ]
    return blocks


@router.get("/cases/{case_id}/audit-deployment")
def audit_deployment_data(case_id: str,
                          user=Depends(auth.require_roles("auditor", "fatwa_liaison",
                                                          "operator", "admin", "consultant")),
                          db: Session = Depends(get_db)):
    """배정 양식에 들어갈 값 — 화면이 미리 보고 빈칸을 채울 수 있게."""
    c = _m._get_case(db, case_id, user)
    d = _m._deploy_form_data(db, c)
    missing = [k for k in ("id_no", "company_name", "office_address", "factory_address",
                           "product_service", "trademark", "audit_date") if not d.get(k)]
    return {**d, "missing": missing, "signers": _m.DEPLOY_SIGNERS, "notice": _m.DEPLOY_NOTICE}


@router.get("/cases/{case_id}/audit-deployment.pdf")
def audit_deployment_pdf(case_id: str,
                         user=Depends(auth.require_roles("auditor", "fatwa_liaison",
                                                         "operator", "admin", "consultant")),
                         db: Session = Depends(get_db)):
    """심사원 배정 양식 PDF — 서명해서 보관하는 문서."""
    from fastapi.responses import Response
    c = _m._get_case(db, case_id, user)
    d = _m._deploy_form_data(db, c)
    pdf = _m._render_pdf_rich("Audit Team Deployment Form", _m._deploy_form_blocks(d),
                           subtitle=d["company_name"] or None,
                           footer="GL-HAC · Audit Team Deployment")
    _m._audit(db, user, "audit_deployment.download", "case", case_id, case_id)
    fn = "audit_deployment_%s.pdf" % (case_id[:8])
    return Response(pdf, media_type="application/pdf",
                    headers={"Content-Disposition": 'inline; filename="%s"' % fn})


@router.get("/cases/{case_id}/factory-audit.docx")
def get_factory_audit_docx(case_id, lang: str = Query("ko"),
                           user=Depends(auth.get_current_user), db=Depends(get_db)):
    """현장심사 보고서 — 기준 템플릿 그대로의 편집 가능한 docx.

    lang 은 '우리가 채우는 값'의 언어다. 서식 라벨은 템플릿 소유라 그대로 둔다."""
    from fastapi.responses import Response
    c = _m._get_case(db, case_id, user)
    data = _m._factory_audit_docx_bytes(db, c, lang)
    _m._audit(db, user, "document.download", "case", case_id,
           meta={"doc": "factory_audit.docx"})
    db.commit()
    return Response(content=data,
                    media_type="application/vnd.openxmlformats-officedocument."
                               "wordprocessingml.document",
                    headers={"Content-Disposition":
                             _m._content_disposition("factory_audit_%s_%s.docx"
                                                  % (case_id[:8], (lang or "ko").lower()))})


@router.get("/cases/{case_id}/factory-audit.pdf")
def get_factory_audit_pdf(case_id, lang: str = Query("ko"),
                          user=Depends(auth.get_current_user), db=Depends(get_db)):
    """현장심사 보고서 PDF — 기준 템플릿(Factory Audit Template.docx)을 채워 변환한다.

    예전에는 블록을 코드로 그려 양식이 오디터가 쓰는 서식과 달랐다. 이제 템플릿이 정본이고
    코드는 값만 채운다. LibreOffice 가 없는 환경에서는 예전 렌더러로 떨어진다(다운로드 보장)."""
    from fastapi.responses import Response
    c0 = _m._get_case(db, case_id, user)
    try:
        pdf = _m._docx_to_pdf_bytes(_m._factory_audit_docx_bytes(db, c0, lang))
        _m._audit(db, user, "document.download", "case", case_id,
               meta={"doc": "factory_audit.pdf", "source": "template", "lang": lang})
        db.commit()
        return Response(content=pdf, media_type="application/pdf",
                        headers={"Content-Disposition":
                                 "attachment; filename=factory_audit_%s_%s.pdf"
                                 % (case_id[:8], (lang or "ko").lower())})
    except Exception as e:  # noqa: BLE001
        log.warning("현장심사 템플릿 PDF 실패 — 기존 렌더러로 폴백: %s", e)
    return _m._get_factory_audit_pdf_legacy(case_id, user, db)


def _get_factory_audit_pdf_legacy(case_id, user, db):
    """예전 블록 렌더러 — 템플릿/LibreOffice 사용 불가 시 폴백."""
    import base64
    from fastapi.responses import Response
    c = _m._get_case(db, case_id, user)
    mats = db.query(models.Material).filter_by(case_id=case_id).all()
    finds = db.query(models.AuditFinding).filter_by(case_id=case_id).all()
    hpas = db.query(models.HpasEvaluation).filter_by(case_id=case_id).all()
    pen = db.query(models.PenyeliaHalal).filter_by(org_id=c.org_id, status="active").first()
    lph = db.query(models.LphAssignment).filter_by(case_id=case_id).first()
    photos = db.query(models.DocumentAsset).filter_by(case_id=case_id).all()
    # 문서용 장 제목은 화면 표기와 다르다(번호가 붙는다) — 사전에 별도 축으로 둔다.
    HPAS_KO = _dd_mod.code_labels("HPAS_CHAPTER", "hpas_chapter", "ko")

    def cnc(m):
        return "NC" if (m.screen_result in ("BLOCK", "NEEDS_EVIDENCE")) else "C"

    blocks = []
    blocks.append({"type": "heading", "text": "FACTORY AUDIT REPORT · 현장심사 보고서", "level": 1})
    blocks.append({"type": "kv", "label": "기업", "value": c.company_name or "-"})
    blocks.append({"type": "kv", "label": "공장", "value": c.factory_address or "-"})
    blocks.append({"type": "kv", "label": "심사팀(LPH)", "value": lph.lph_name if lph else "-"})
    blocks.append({"type": "heading", "text": "1. 원재료 목록 · Materials (C/NC)", "level": 2})
    mat_rows = [[str(i + 1), m.name, m.mat_type or "-", m.source or "-", cnc(m),
                 (m.screen_status or m.screen_severity or "-")] for i, m in enumerate(mats)] or [["-", "없음", "", "", "", ""]]
    blocks.append({"type": "table", "headers": ["No", "Name·Brand", "Type", "Source", "C/NC", "Findings"],
                   "widths": [0.08, 0.30, 0.16, 0.16, 0.10, 0.20], "rows": mat_rows})
    blocks.append({"type": "heading", "text": "2. 지적사항 · Findings", "level": 2})
    find_rows = [[f.area or "-", f.finding or "-", f.severity or "-", f.status or "-"] for f in finds] or [["-", "없음", "", ""]]
    blocks.append({"type": "table", "headers": ["구역", "지적", "심각도", "상태"],
                   "widths": [0.25, 0.4, 0.17, 0.18], "rows": find_rows})
    blocks.append({"type": "heading", "text": "3. HPAS 5기준 · Criteria", "level": 2})
    hpa_rows = [[HPAS_KO.get(h.element, h.element), h.status or "-", h.note or "-"] for h in hpas] or [["-", "없음", ""]]
    blocks.append({"type": "table", "headers": ["기준", "상태", "비고"], "widths": [0.34, 0.2, 0.46], "rows": hpa_rows})
    blocks.append({"type": "heading", "text": "4. 증거 사진 · Evidence Photos", "level": 2})
    img_count = 0
    for d in photos:
        if img_count >= 6:
            break
        if d.content_b64 and (d.content_type or "").startswith("image/"):
            try:
                img_data = base64.b64decode(d.content_b64)
                caption = "%s · %s%s" % (d.filename, d.doc_type or "",
                                         (" · GPS %.4f,%.4f" % (d.lat, d.lng) if d.lat and d.lng else ""))
                blocks.append({"type": "image", "data": img_data, "caption": caption})
                img_count += 1
            except Exception:
                continue
    if img_count == 0:
        blocks.append({"type": "para", "text": "첨부된 이미지 증거 없음."})
    blocks.append({"type": "spacer", "h": 10})
    blocks.append({"type": "signature", "slots": [
        {"role": "Lead Auditor", "name": (lph.lph_name if lph else (finds[0].auditor if finds else "")) or "", "signed": bool(finds)},
        {"role": "Halal Supervisor", "name": (pen.name if pen else ""), "signed": bool(pen)},
    ]})
    pdf = _m._render_pdf_rich("Factory Audit Report", blocks, subtitle=(c.company_name or ""),
                           footer="GL-HAC AI · Factory Audit " + case_id[:8])
    return Response(content=pdf, media_type="application/pdf",
                    headers={"Content-Disposition": "attachment; filename=factory_audit_%s.pdf" % case_id[:8]})


SJPH_APPENDICES = [
    ("Appendix 1. 할랄정책 포스터", "auto", None),
    ("Appendix 2. 할랄관리팀 임명장", "upload", "halal_supervisor"),
    ("Appendix 3. 할랄교육 자료·이수", "upload", "training"),
    ("Appendix 4. 사용재료 목록", "auto", None),
    ("Appendix 5. 전제품 재료목록", "auto", None),
    ("Appendix 6. 재료 구매기록", "upload", "purchase_log"),
    ("Appendix 7. 입고검사 기록", "upload", "receiving_log"),
    ("Appendix 8. 무돈육시설 선언서", "auto", None),
    ("Appendix 9. 시설 배치도", "upload", "facility_layout"),
    ("Appendix 10. 보관 기록", "upload", "usage_log"),
    ("Appendix 11. 생산 공정흐름도", "upload", "production_flow"),
    ("Appendix 12. 생산 기록", "upload", "production_log"),
    ("Appendix 13. 유통·판매 기록", "upload", "distribution_log"),
    ("Appendix 14. 신규재료 승인", "auto", None),
    ("Appendix 15. 내부심사 체크리스트", "upload", "internal_audit"),
    ("Appendix 16. 경영검토 회의록", "upload", None),
    ("Appendix 17. 종합 요약", "auto", None),
]

# 물류(jasa logistik) 부록 — 제품 17종에서 생산 축(공정흐름도·생산기록·재료 계열)을
# 물류 축(물류 흐름도·차량세척·인계·취급범위)으로 치환한다.
# ⚠️ BPJPH의 jasa logistik 전용 SJPH 매뉴얼 템플릿이 아직 공개되지 않았다(도축용 49/2024는
#    공개됨). 정본이 나오면 이 목록만 교체하면 되도록 데이터로 분리해 둔다. 근거: v0.2 §11-D.
SJPH_APPENDICES_LOGISTICS = [
    ("Appendix 1. 할랄정책 포스터", "auto", None),
    ("Appendix 2. 할랄관리팀 임명장", "upload", "halal_supervisor"),
    ("Appendix 3. 할랄교육 자료·이수", "upload", "training"),
    ("Appendix 4. 취급 화물·서비스 범위", "upload", "logistics_scope"),
    ("Appendix 5. 화물 입고검사 기록", "upload", "receiving_log"),
    ("Appendix 6. 무돈육시설 선언서", "auto", None),
    ("Appendix 7. 창고 배치도(Halal Zone)", "upload", "warehouse_layout"),
    ("Appendix 8. 보관 기록", "upload", "usage_log"),
    ("Appendix 9. 물류 흐름도(상차→인도)", "upload", "logistics_flow"),
    ("Appendix 10. 차량·컨테이너 목록", "upload", "vehicle_list"),
    ("Appendix 11. 세척 SOP·세척 기록", "upload", "cleaning_sop"),
    ("Appendix 12. 인계·인수 기록", "upload", "handover_log"),
    ("Appendix 13. 유통·배송 기록", "upload", "distribution_log"),
    ("Appendix 14. 신규 차량·화물유형 승인", "auto", None),
    ("Appendix 15. 내부심사 체크리스트", "upload", "internal_audit"),
    ("Appendix 16. 경영검토 회의록", "upload", None),
    ("Appendix 17. 종합 요약", "auto", None),
]


def sjph_appendices(scheme="product"):
    """SJPH 부록 세트 — 인증 종류별. 모르는 scheme 은 제품 기준."""
    return _m.SJPH_APPENDICES_LOGISTICS if (scheme or "product").lower() == "logistics" else _m.SJPH_APPENDICES




# ── P2-6 오디터 프로필(전문분야·언어) — 스키마 무변경 sentinel(WorkflowEvent latest-wins) ──
# User 모델에 컬럼을 추가하지 않고, 오디터 user_id를 case_id 스코프로 삼아 "auditor.profile"
# 이벤트 스트림을 만든다(regulations의 reg_id 방식과 동일). 최신 이벤트 payload = 현재 프로필.
AUDITOR_PROFILE_ACTION = "auditor.profile"
AUDITOR_BASE_CAPACITY = 8   # 업무량 진행바 정규화 기준 캐파(오디터 1인 동시 담당 권장 상한)


def _auditor_shim(user_id):
    """record_event(해시체인)용 최소 case 쉼 — 오디터 user_id를 case_id 스코프로 사용."""
    import types
    return types.SimpleNamespace(case_id=user_id, org_id=None)


def _auditor_profile(db, user_id):
    """최신 auditor.profile payload = 현재 프로필(latest-wins). 없으면 None."""
    last = (db.query(models.WorkflowEvent)
            .filter(models.WorkflowEvent.case_id == user_id,
                    models.WorkflowEvent.action == _m.AUDITOR_PROFILE_ACTION)
            .order_by(models.WorkflowEvent.created_at.desc(),
                      models.WorkflowEvent.event_id.desc()).first())
    if last is None:
        return None
    p = last.payload or {}
    return {"specialty": p.get("specialty"),
            "languages": p.get("languages", []) or [],
            "updated_at": last.created_at.isoformat() if last.created_at else None}


def _auditor_load_pct(load):
    """업무량을 기준 캐파 대비 백분율(0~100)로 정규화 — 진행바 색상 판정용."""
    if _m.AUDITOR_BASE_CAPACITY <= 0:
        return 0
    return min(100, round(load / _m.AUDITOR_BASE_CAPACITY * 100))


def _ops_auditors_data(db, user, cases=None):
    cases = _m._ops_cases(db, user) if cases is None else cases
    assignments = _m._ops_latest_assignment(db, [c.case_id for c in cases])
    load = {}
    for p in assignments.values():
        aid = p.get("auditor_id")
        if aid:
            load[aid] = load.get(aid, 0) + 1

    names = {r.username: r.display_name for r in db.query(models.StaffSignupRequest)
             .filter_by(status="approved", requested_role="auditor").all() if r.display_name}

    def _auditor_row(a):
        prof = _m._auditor_profile(db, a.user_id) or {}
        n = load.get(a.user_id, 0)
        return {"user_id": a.user_id, "username": a.username, "load": n,
                "display_name": names.get(a.username) or a.username,
                "is_demo": _m._is_demo_auditor(a),
                "load_pct": _m._auditor_load_pct(n), "capacity": _m.AUDITOR_BASE_CAPACITY,
                "specialty": prof.get("specialty"),
                "languages": prof.get("languages", []) or [],
                "profile_updated_at": prof.get("updated_at")}
    auditors = [_auditor_row(a)
                for a in sorted(_m._ops_auditor_users(db, user), key=lambda a: load.get(a.user_id, 0))]
    unassigned = []
    for c in cases:
        if c.status in _m.AUDIT_STAGES and c.case_id not in assignments:
            unassigned.append({"case_id": c.case_id, "company": c.company_name,
                               "status": c.status, "status_label": _m._STATE_KO.get(c.status, c.status),
                               "pathway": c.pathway})
    assigned = []
    for c in cases:
        p = assignments.get(c.case_id)
        if p and c.status in _m.AUDIT_STAGES:
            assigned.append({"case_id": c.case_id, "company": c.company_name,
                             "status": c.status, "status_label": _m._STATE_KO.get(c.status, c.status),
                             "auditor_id": p.get("auditor_id"), "auditor_name": p.get("auditor_name")})
    return {"auditors": auditors, "unassigned": unassigned, "assigned": assigned}


def _ops_unassigned_clients(db, cases):
    """담당 컨설턴트가 없는 업체 — 수수료 귀속처가 비어 있다는 뜻이다.

    코드 없이 들어왔거나 담당이 해제된 업체다. 운영자가 지정해야 영업 실적이 어디로
    갈지 정해진다. 케이스가 있는 업체를 먼저 보여준다 — 일이 이미 돌고 있는 곳이다."""
    with_case = {}
    for c in cases:
        with_case[c.org_id] = with_case.get(c.org_id, 0) + 1
    rows = []
    for o in db.query(models.Org).filter(models.Org.consultant_id.is_(None)).all():
        n = with_case.get(o.org_id, 0)
        rows.append({"org_id": o.org_id, "name": o.name, "cases": n})
    rows.sort(key=lambda x: (-(x["cases"] or 0), (x["name"] or "")))
    return {"count": len(rows), "with_cases": sum(1 for r in rows if r["cases"]),
            "items": rows[:50]}


@router.get("/ops/dashboard")
def ops_dashboard(user=Depends(auth.require_roles("fatwa_liaison", "operator")), db: Session = Depends(get_db)):
    """M01 최고운영자 운영현황 — 지역/처리캐파/신규업체승인/오디터배정 단일 집약(읽기전용)."""
    cases = _m._ops_cases(db, user)
    fac_map = _m._ops_fac_province(db, user)
    # 오디터 배정 응답 현황 — 거절(사유·재배정 필요) / 수락 대기
    assign = _m._ops_latest_assignment(db, [c.case_id for c in cases])
    name = {c.case_id: c.company_name for c in cases}
    rejected, awaiting = [], []
    for cid, a in assign.items():
        if cid not in name:
            continue
        row = {"case_id": cid, "company": name[cid], "auditor_id": a.get("auditor_id"),
               "auditor_name": a.get("auditor_name"), "reject_reason": a.get("reject_reason"),
               "responded_at": a.get("responded_at")}
        if a.get("accept_status") == "rejected":
            rejected.append(row)
        elif a.get("accept_status") == "pending":
            awaiting.append(row)
    return {"regions": _m._ops_regions_data(db, user, cases, fac_map),
            "capacity": _m._ops_capacity_data(db, user, cases),
            "pending_companies": _m._ops_pending_data(db, user, cases, fac_map),
            "auditors": _m._ops_auditors_data(db, user, cases),
            "unassigned_clients": _m._ops_unassigned_clients(db, cases),
            "assignment_rejected": rejected, "assignment_awaiting": awaiting}


@router.get("/ops/regions")
def ops_regions(user=Depends(auth.require_roles("fatwa_liaison", "operator")), db: Session = Depends(get_db)):
    return _m._ops_regions_data(db, user)


@router.get("/ops/capacity")
def ops_capacity(user=Depends(auth.require_roles("fatwa_liaison", "operator")), db: Session = Depends(get_db)):
    return _m._ops_capacity_data(db, user)


@router.get("/ops/pending-companies")
def ops_pending_companies(user=Depends(auth.require_roles("operator")), db: Session = Depends(get_db)):
    return _m._ops_pending_data(db, user)




# ── 오디터 업무 현황(샤리아·최고승인자 배정 판단용) — 전체 목록 + 개별 상세 ──
@router.get("/ops/auditors/workload")
def ops_auditors_workload(user=Depends(auth.require_roles("fatwa_liaison", "operator")),
                          db: Session = Depends(get_db)):
    """오디터별 업무 현황 요약 — 담당 케이스(수락 기준)·수락대기·거절·이번주 현장실사·미해결 부적합."""
    cases = _m._ops_cases(db, user)
    assign = _m._ops_latest_assignment(db, [c.case_id for c in cases])
    cmap = {c.case_id: c for c in cases}
    today = datetime.utcnow().date()
    monday = today - timedelta(days=today.weekday())
    ms, ss = monday.isoformat(), (monday + timedelta(days=6)).isoformat()
    plans = {}
    if cases:
        for p in (db.query(models.AuditPlan)
                  .filter(models.AuditPlan.case_id.in_(list(cmap)),
                          models.AuditPlan.scheduled_date.isnot(None)).all()):
            plans.setdefault(p.case_id, []).append(str(p.scheduled_date)[:10])
    open_nc = {}
    if cases:
        for f in (db.query(models.AuditFinding)
                  .filter(models.AuditFinding.case_id.in_(list(cmap)),
                          models.AuditFinding.status == "open").all()):
            open_nc[f.case_id] = open_nc.get(f.case_id, 0) + 1
    rows = []
    for a in _m._ops_auditor_users(db, user):
        mine = [(cid, p) for cid, p in assign.items()
                if p.get("auditor_id") == a.user_id and cid in cmap]
        acc = [cid for cid, p in mine if p.get("accept_status") == "accepted"]
        pend = [cid for cid, p in mine if p.get("accept_status") == "pending"]
        rej = [{"case_id": cid, "company": cmap[cid].company_name, "reason": p.get("reject_reason")}
               for cid, p in mine if p.get("accept_status") == "rejected"]
        week = sum(1 for cid in acc for d in plans.get(cid, []) if ms <= d <= ss)
        prof = _m._auditor_profile(db, a.user_id) or {}
        rows.append({"user_id": a.user_id, "username": a.username,
                     "specialty": prof.get("specialty"), "languages": prof.get("languages", []) or [],
                     "capacity": _m.AUDITOR_BASE_CAPACITY,
                     "assigned": len(acc), "pending_accept": len(pend), "rejected": len(rej),
                     "rejected_items": rej, "week_onsite": week,
                     "open_findings": sum(open_nc.get(cid, 0) for cid in acc),
                     "load_pct": _m._auditor_load_pct(len(acc)),
                     "cases": [{"case_id": cid, "company": cmap[cid].company_name,
                                "status": cmap[cid].status,
                                "status_label": _m._STATE_KO.get(cmap[cid].status, cmap[cid].status),
                                "accept_status": p.get("accept_status"),
                                "next_onsite": sorted(plans.get(cid, []))[0] if plans.get(cid) else None}
                               for cid, p in mine]})
    rows.sort(key=lambda r: (-r["assigned"], r["username"]))
    return {"auditors": rows, "count": len(rows), "week_start": ms, "week_end": ss,
            "unassigned": sum(1 for c in cases if c.case_id not in assign)}


@router.get("/ops/auditors/{user_id}/workload")
def ops_auditor_workload_detail(user_id: str,
                                user=Depends(auth.require_roles("fatwa_liaison", "operator")),
                                db: Session = Depends(get_db)):
    """오디터 개별 업무 상세 — 담당 케이스별 상태·일정·부적합·최근 활동."""
    a = db.get(models.User, user_id)
    if not a or a.role != "auditor":
        raise HTTPException(404, {"code": "AUDITOR_NOT_FOUND"})
    cases = _m._ops_cases(db, user)
    assign = _m._ops_latest_assignment(db, [c.case_id for c in cases])
    cmap = {c.case_id: c for c in cases}
    mine = [(cid, p) for cid, p in assign.items()
            if p.get("auditor_id") == user_id and cid in cmap]
    items = []
    for cid, p in mine:
        c = cmap[cid]
        plans = (db.query(models.AuditPlan).filter_by(case_id=cid)
                 .order_by(models.AuditPlan.scheduled_date.asc()).all())
        nc = db.query(models.AuditFinding).filter_by(case_id=cid, status="open").count()
        last = (db.query(models.WorkflowEvent).filter_by(case_id=cid, actor_id=user_id)
                .order_by(models.WorkflowEvent.created_at.desc()).first())
        items.append({"case_id": cid, "company": c.company_name, "status": c.status,
                      "status_label": _m._STATE_KO.get(c.status, c.status), "pathway": c.pathway,
                      "accept_status": p.get("accept_status"), "reject_reason": p.get("reject_reason"),
                      "schedule": [str(x.scheduled_date)[:10] for x in plans if x.scheduled_date],
                      "open_findings": nc,
                      "last_action": (last.action if last else None),
                      "last_action_at": (last.created_at.isoformat() if last and last.created_at else None)})
    items.sort(key=lambda x: (x["accept_status"] != "accepted", x["company"] or ""))
    prof = _m._auditor_profile(db, user_id) or {}
    return {"user_id": user_id, "username": a.username, "profile": prof,
            "capacity": _m.AUDITOR_BASE_CAPACITY,
            "assigned": sum(1 for i in items if i["accept_status"] == "accepted"),
            "items": items, "count": len(items)}


@router.get("/ops/auditors")
def ops_auditors(user=Depends(auth.require_roles("fatwa_liaison", "operator")), db: Session = Depends(get_db)):
    return _m._ops_auditors_data(db, user)


@router.post("/ops/auditors/{user_id}/profile")
def ops_auditor_profile(user_id: str, body: schemas.AuditorProfileReq,
                        user=Depends(auth.require_roles("operator")),
                        db: Session = Depends(get_db)):
    """P2-6 오디터 프로필(전문분야·언어) 설정 — 스키마 무변경, auditor.profile 이벤트 latest-wins.
    대상은 오디터 유저여야 하며 operator는 자기 조직 스코프로 제한(admin은 전체)."""
    target = db.query(models.User).filter_by(user_id=user_id, role="auditor").first()
    if target is None:
        raise HTTPException(404, {"code": "AUDITOR_NOT_FOUND"})
    if user["role"] != "admin" and target.org_id != user["org_id"]:
        raise HTTPException(403, {"code": "FORBIDDEN_ORG_SCOPE"})
    payload = {"specialty": (body.specialty or "").strip() or None,
               "languages": [s for s in (body.languages or []) if s]}
    sm.record_event(db, _m._auditor_shim(user_id), None, None, _m.AUDITOR_PROFILE_ACTION,
                    user["role"], user["uid"], payload)
    db.commit()
    return {"ok": True, "user_id": user_id, "profile": _m._auditor_profile(db, user_id)}


@router.get("/ops/calendar")
def ops_calendar(user=Depends(auth.require_roles("fatwa_liaison", "operator")), db: Session = Depends(get_db)):
    """P1-#5 관리자 종합 캘린더 — 전 케이스 현장실사 일정 집약(읽기전용, 스키마 무변경).
    소스: (a)AuditPlan.scheduled_date(LPH 예정) (b)onsite_schedule.confirm 확정일(WorkflowEvent latest-wins).
    admin=전체·operator=자기 조직 스코프(_ops_cases 재사용). 프런트 월그리드/리스트 렌더용."""
    cases = _m._ops_cases(db, user)
    cmap = {c.case_id: c for c in cases}
    case_ids = list(cmap.keys())
    events = []

    def _push(cid, dstr, kind, status, source, lph="", tm=""):
        d = str(dstr or "").strip()
        if not d:
            return
        c = cmap.get(cid)
        events.append({"date": d[:10], "case_id": cid,
                       "company_name": (c.company_name if c else "") or "",
                       "status_stage": (c.status if c else "") or "",
                       "kind": kind, "status": status, "lph_name": lph or "",
                       "time": tm or "", "source": source})

    # (a) AuditPlan 예정일(취소 제외)
    if case_ids:
        plans = (db.query(models.AuditPlan)
                 .filter(models.AuditPlan.case_id.in_(case_ids),
                         models.AuditPlan.scheduled_date.isnot(None)).all())
        for p in plans:
            if (p.status or "") == "cancelled":
                continue
            _push(p.case_id, p.scheduled_date, "onsite_audit", p.status or "scheduled",
                  "audit_plan", lph=p.lph_name or "")
    # (b) onsite_schedule.confirm 확정일 — 조율 이벤트 보유 케이스만 fold(정확성·부하 최소화)
    if case_ids:
        sched_cids = set(r[0] for r in (
            db.query(models.WorkflowEvent.case_id)
            .filter(models.WorkflowEvent.case_id.in_(case_ids),
                    models.WorkflowEvent.action.in_(_m._ONSITE_SCHED_ACTIONS)).distinct().all()))
        for cid in sched_cids:
            st = _m._onsite_sched_state(db, cid)
            conf = st.get("confirmed") or {}
            if conf.get("date"):
                _push(cid, conf.get("date"), "onsite_audit", "confirmed",
                      "onsite_schedule", tm=conf.get("time") or "")
    events.sort(key=lambda e: (e["date"], e["company_name"]))
    by_date = {}
    for e in events:
        by_date.setdefault(e["date"], []).append(e)
    return {"events": events, "by_date": by_date, "count": len(events),
            "case_count": len(set(e["case_id"] for e in events))}


@router.get("/auditor/dashboard")
def auditor_dashboard(user=Depends(auth.require_roles("auditor", "operator", "admin")),
                      db: Session = Depends(get_db)):
    """M2·M3 오디터 운영 KPI — 담당(배정) 케이스 스코프 집계(읽기전용, 스키마 무변경).
    담당 = ops.auditor_assigned 최신 배정이 본인인 케이스. 이번주 현장실사·처리대기·미해결 부적합."""
    q = db.query(models.CaseApplication)
    if user["role"] != "admin":
        q = q.filter_by(org_id=user["org_id"])
    cases = q.all()
    assign = _m._ops_latest_assignment(db, [c.case_id for c in cases])
    if user["role"] == "auditor":
        # 수락한 배정만 '심사 리스트'에 편입 — 대기/거절 건은 배정함(/auditor/assignments)에서 처리
        mine = [c for c in cases
                if (assign.get(c.case_id) or {}).get("auditor_id") == user["uid"]
                and (assign.get(c.case_id) or {}).get("accept_status") == "accepted"]
    else:
        mine = cases   # operator/admin: 조직/전체 스코프
    mine_ids = [c.case_id for c in mine]
    today = datetime.utcnow().date()
    monday = today - timedelta(days=today.weekday())
    ms, ss = monday.isoformat(), (monday + timedelta(days=6)).isoformat()
    week_onsite = 0
    if mine_ids:
        plans = (db.query(models.AuditPlan)
                 .filter(models.AuditPlan.case_id.in_(mine_ids),
                         models.AuditPlan.scheduled_date.isnot(None)).all())
        for p in plans:
            if (p.status or "") == "cancelled":
                continue
            d = str(p.scheduled_date or "")[:10]
            if ms <= d <= ss:
                week_onsite += 1
    pending_review = sum(1 for c in mine if c.status in _m.AUDIT_STAGES)
    open_findings = 0
    if mine_ids:
        open_findings = (db.query(models.AuditFinding)
                         .filter(models.AuditFinding.case_id.in_(mine_ids),
                                 models.AuditFinding.status == "open").count())
    # 배정 수락 대기 건수(오디터 KPI 타일 · 배정함 진입 유도)
    pending_assign = sum(1 for c in cases
                         if (assign.get(c.case_id) or {}).get("auditor_id") == user["uid"]
                         and (assign.get(c.case_id) or {}).get("accept_status") == "pending"
                         ) if user["role"] == "auditor" else 0
    return {"assigned_count": len(mine), "week_onsite": week_onsite,
            "pending_review": pending_review, "open_findings": open_findings,
            "pending_assign": pending_assign,
            "week_start": ms, "week_end": ss}


@router.post("/ops/companies/{case_id}/approve")
def ops_company_approve(case_id: str, user=Depends(auth.require_roles("operator")),
                        db: Session = Depends(get_db)):
    """신규 업체 승인 — 상태전이는 상태머신 가드 통과 시에만. WorkflowEvent 기록 + 알림."""
    c = _m._get_case(db, case_id, user)
    frm = c.status
    target = "application_draft"
    decision = _m._ops_latest_company_decision(db, [case_id]).get(case_id)
    if decision == "approved":
        return {"ok": True, "already_approved": True, "transitioned_to": None, "blockers": []}
    if frm != "onboarding" or decision == "rejected" or c.draft_state == "returned":
        raise HTTPException(409, {"code": "NOT_PENDING_COMPANY", "message": "승인 대기 중인 업체가 아닙니다. 목록을 새로고침해 주세요."})
    ok, blk = sm.can_transition(db, c, target)
    if not ok:
        raise HTTPException(409, {"code": "TRANSITION_BLOCKED", "message": "승인 조건을 충족하지 못했습니다.", "blockers": blk})
    claimed = db.query(models.CaseApplication).filter_by(case_id=case_id, status=frm).update(
        {models.CaseApplication.status: target}, synchronize_session=False)
    if claimed != 1:
        db.rollback()
        raise HTTPException(409, {"code": "NOT_PENDING_COMPANY", "message": "이미 처리된 업체입니다. 목록을 새로고침해 주세요."})
    sm.apply_side_effects(c, target)
    c.status = target
    transitioned = target
    sm.record_event(db, c, frm, c.status, "ops.company_approved", user["role"], user["uid"],
                    {"transitioned_to": transitioned})
    _m._notify(db, c, "ops.company_approved", role="consultant",
            msg=("ops.company_approved", {"company": c.company_name or ""}))
    db.commit()
    return {"ok": True, "transitioned_to": transitioned, "blockers": ([] if ok else blk)}


@router.post("/ops/companies/{case_id}/reject")
def ops_company_reject(case_id: str, body: schemas.OpsRejectReq,
                       user=Depends(auth.require_roles("operator")),
                       db: Session = Depends(get_db)):
    """신규 업체 거절 — 사유 필수. 상태 유지(불법전이 금지) + 반려표시 + WorkflowEvent·알림."""
    reason = (body.reason or "").strip()
    if not reason:
        raise HTTPException(422, {"code": "REASON_REQUIRED"})
    c = _m._get_case(db, case_id, user)
    c.draft_state = "returned"
    c.return_reason = reason
    sm.record_event(db, c, c.status, c.status, "ops.company_rejected", user["role"], user["uid"],
                    {"reason": reason})
    _m._notify(db, c, "ops.company_rejected", "신규 업체 거절", body=reason, role="consultant")
    db.commit()
    return {"ok": True, "reason": reason}


# ── 오디터 배정 수락/거절 루프 (스키마 무변경 · WorkflowEvent) ──
# 관리자가 오디터를 배정하면 오디터 쪽에 "배정 대기" 리스트가 뜨고, 오디터가 수락/거절한다.
# 수락 → 심사 리스트(담당 케이스) 편입. 거절 → 사유와 함께 관리자에게 회신(재배정 대상).
ASSIGN_RESPONSE_ACTION = "auditor.assignment_response"


@router.get("/auditor/assignments")
def auditor_assignments(status: str = Query("pending", pattern="^(pending|accepted|rejected|all)$"),
                        user=Depends(auth.require_roles("auditor", "operator", "admin")),
                        db: Session = Depends(get_db)):
    """오디터 배정함 — 본인에게 배정된 케이스의 수락/거절 상태별 목록.
    operator/admin은 조직 전체(거절 회신 확인용)."""
    q = db.query(models.CaseApplication)
    # 오디터는 인증기관(org_demo) 소속이고 업체 케이스는 업체 조직이라, 조직으로 거르면 늘 비었다
    # (실측: 배정 후 items=[] 인데 nav-counts 는 1). 오디터는 배정받은 케이스로, 인증기관 역할은 전체로.
    if user["role"] == "auditor":
        q = q.filter(models.CaseApplication.case_id.in_(_m._assigned_case_ids(db, user["uid"]) or [""]))
    elif user["role"] not in _m.CERTIFIER_ROLES:
        q = q.filter_by(org_id=user["org_id"])
    cases = q.all()
    assign = _m._ops_latest_assignment(db, [c.case_id for c in cases])
    items = []
    for c in cases:
        a = assign.get(c.case_id)
        if not a:
            continue
        if user["role"] == "auditor" and a.get("auditor_id") != user["uid"]:
            continue
        st = a.get("accept_status") or "pending"
        if status != "all" and st != status:
            continue
        items.append({"case_id": c.case_id, "company_name": c.company_name,
                      "status": c.status, "status_label": _m._STATE_KO.get(c.status, c.status),
                      "pathway": c.pathway, "created_at": str(c.created_at or "")[:10],
                      "auditor_id": a.get("auditor_id"), "auditor_name": a.get("auditor_name"),
                      "accept_status": st, "reject_reason": a.get("reject_reason"),
                      "responded_at": a.get("responded_at")})
    items.sort(key=lambda x: x["created_at"], reverse=True)
    return {"items": items, "count": len(items), "status": status,
            "pending_count": sum(1 for i in items if i["accept_status"] == "pending")}


@router.post("/cases/{case_id}/assignment/respond")
def auditor_assignment_respond(case_id: str, body: dict = None,
                               user=Depends(auth.require_roles("auditor")),
                               db: Session = Depends(get_db)):
    """오디터가 배정을 수락/거절. 거절 시 사유 필수 → 관리자에게 알림·목록 노출."""
    b = body or {}
    decision = str(b.get("decision") or "").strip().lower()
    if decision not in ("accepted", "rejected"):
        raise HTTPException(422, {"code": "BAD_DECISION", "allowed": ["accepted", "rejected"]})
    reason = str(b.get("reason") or "").strip()
    if decision == "rejected" and len(reason) < 5:
        raise HTTPException(422, {"code": "REASON_REQUIRED", "hint": "거절 사유 5자 이상"})
    c = _m._get_case(db, case_id, user)
    a = _m._ops_latest_assignment(db, [case_id]).get(case_id)
    if not a:
        raise HTTPException(404, {"code": "NOT_ASSIGNED"})
    if a.get("auditor_id") != user["uid"]:
        raise HTTPException(403, {"code": "NOT_YOUR_ASSIGNMENT"})
    if a.get("accept_status") in ("accepted", "rejected"):
        raise HTTPException(409, {"code": "ALREADY_RESPONDED", "accept_status": a["accept_status"]})
    sm.record_event(db, c, c.status, c.status, _m.ASSIGN_RESPONSE_ACTION, user["role"], user["uid"],
                    {"auditor_id": user["uid"], "decision": decision,
                     "reason": reason or None})
    if decision == "accepted":
        _m._notify(db, c, "auditor.assignment_accepted", "오디터 배정 수락",
                body="%s 님이 심사를 수락했습니다." % (a.get("auditor_name") or ""), role="operator")
    else:
        _m._notify(db, c, "auditor.assignment_rejected", "오디터 배정 거절 — 재배정 필요",
                body="%s 님이 심사를 거절했습니다. 사유: %s" % (a.get("auditor_name") or "", reason),
                role="operator")
    db.commit()
    return {"ok": True, "case_id": case_id, "decision": decision, "reason": reason or None}


def _active_auditor_cases(db, user):
    completed = sm.TERMINAL_STATES | {"certificate_issued", "post_certification_monitoring", "renewal_preparation"}
    return [c for c in _m._ops_cases(db, user) if c.status not in completed]


def _active_auditor_assignments(db, cases):
    return {cid: a for cid, a in _m._ops_latest_assignment(db, [c.case_id for c in cases]).items()
            if a.get("accept_status") != "rejected"}


@router.post("/ops/cases/{case_id}/assign-auditor")
def ops_assign_auditor(case_id: str, body: schemas.OpsAssignAuditorReq,
                       user=Depends(auth.require_roles("operator")),
                       db: Session = Depends(get_db)):
    """미배정 케이스에 오디터 배정 — 업무량 기반. WorkflowEvent(latest-wins) + 오디터 알림.
    재배정 시 이전 응답은 자동 무효화(_ops_latest_assignment가 배정 이후 응답만 반영)."""
    _m._payment_lock(db)
    c = _m._get_case(db, case_id, user)
    _m._assert_case_open(c)
    au = db.get(models.User, body.auditor_id)
    if not au or au.role != "auditor":
        raise HTTPException(404, {"code": "AUDITOR_NOT_FOUND", "auditor_id": body.auditor_id})
    if _m._is_demo_auditor(au) and not auth.dev_mode():
        raise HTTPException(409, {"code": "DEMO_AUDITOR_NOT_ASSIGNABLE", "message": "샘플 계정에는 운영 심사를 배정할 수 없습니다. 실제 심사원 계정을 등록해 주세요."})
    if user["role"] != "admin" and au.org_id != user["org_id"]:
        raise HTTPException(403, {"code": "ORG_FORBIDDEN"})
    _limit = _m._audit_settings(db, user.get("org_id")).get("max_cases_per_auditor") or 6
    active_cases = _m._active_auditor_cases(db, user)
    _assign_all = _m._active_auditor_assignments(db, active_cases)
    _load = sum(1 for cid, p in _assign_all.items() if cid != case_id and p.get("auditor_id") == au.user_id)
    if _load >= _limit and not (body.__dict__.get("force") if hasattr(body, "__dict__") else False):
        raise HTTPException(409, {"code": "AUDITOR_OVERLOADED", "load": _load, "limit": _limit})
    sm.record_event(db, c, c.status, c.status, "ops.auditor_assigned", user["role"], user["uid"],
                    {"auditor_id": au.user_id, "auditor_name": au.username})
    # SRS MEM-06: 서브 오디터가 없으면 담당 건수가 가장 적은 오디터(메인 제외)를 자동 배정 — 2인 확인의 전제
    db.query(models.CaseAuditor).filter_by(case_id=case_id, user_id=au.user_id, role="co").delete()
    if not db.query(models.CaseAuditor).filter_by(case_id=case_id, role="co").first():
        cands = db.query(models.User).filter_by(role="auditor", org_id=au.org_id).all()
        cands = [u for u in cands if u.user_id != au.user_id and (auth.dev_mode() or not _m._is_demo_auditor(u))]
        if cands:
            all_assign = _m._active_auditor_assignments(db, active_cases)
            main_load = {}
            for p in all_assign.values():
                main_load[p.get("auditor_id")] = main_load.get(p.get("auditor_id"), 0) + 1
            co_rows = db.query(models.CaseAuditor).filter(models.CaseAuditor.role == "co",
                    models.CaseAuditor.case_id.in_([c.case_id for c in active_cases])).all()
            co_load = {}
            for r in co_rows:
                co_load[r.user_id] = co_load.get(r.user_id, 0) + 1
            pick = min(cands, key=lambda u: (main_load.get(u.user_id, 0) + co_load.get(u.user_id, 0), u.username or ""))
            db.add(models.CaseAuditor(case_id=case_id, user_id=pick.user_id, role="co", assigned_by=user["uid"]))
            sm.record_event(db, c, c.status, c.status, "auditor.co_auto_assigned", user["role"], user["uid"],
                            {"co_auditor_id": pick.user_id, "co_auditor_name": pick.username, "main_auditor_id": au.user_id})
    _m._notify(db, c, "ops.auditor_assigned", role="auditor",
            msg=("ops.auditor_assigned", {"company": c.company_name or "",
                                          "auditor": au.username}))
    db.flush()
    _m._notify_package_gaps(db, c)   # 새 담당 오디터에게 남아 있는 패키지 공백 통보
    db.commit()
    cases = _m._active_auditor_cases(db, user)
    assignments = _m._active_auditor_assignments(db, cases)
    load = sum(1 for p in assignments.values() if p.get("auditor_id") == au.user_id)
    co = db.query(models.CaseAuditor).filter_by(case_id=case_id, role="co").first()
    return {"ok": True, "case_id": case_id, "auditor_id": au.user_id,
            "auditor_name": au.username, "load": load,
            "co_auditor_id": (co.user_id if co else None)}


_ENUMS = {
    # 원재료 유형 — 라벨은 사전(MATERIAL 축)이 정본이다. 여기서 코드 순서만 정한다.
    # 종전 'sanitizer'는 사전의 'cleaning'(세척제)과 같은 것이라 코드를 사전에 맞췄다.
    "material_type": [(c, _dd_mod.label(k, "ko"))
                      for k, c in (("MATERIAL_RAW", "raw"),
                                   ("MATERIAL_ADDITIVE", "additive"),
                                   ("MATERIAL_PROCESSING_AID", "processing_aid"),
                                   ("MATERIAL_PRESERVATIVE", "preservative"),
                                   ("MATERIAL_CLEANING", "cleaning"),
                                   ("MATERIAL_LUBRICANT", "lubricant"),
                                   ("MATERIAL_PACKAGING", "packaging"))],
    "material_source": [("animal", "동물"), ("plant", "식물"), ("microbial", "미생물"),
                        ("synthetic", "합성"), ("mineral", "광물"), ("unknown", "미상")],
    "material_cert": [("certified", "인증됨"), ("exempt", "면제"), ("unknown", "미상")],
    "review_status": [("pending", "대기"), ("approved", "승인"), ("rejected", "반려"), ("rework", "재작업")],
    "pathway": [("undetermined", "미정"), ("self_declare", "자기선언"), ("reguler", "정규")],
    "role": [("applicant", "신청기업"), ("consultant", "컨설턴트"), ("penyelia_halal", "할랄감독자"),
             ("pendamping_pph", "동반자"), ("auditor", "심사원"), ("fatwa_liaison", "파트와"),
             ("operator", "최고운영자"), ("admin", "관리자")],
    "finding_severity": [("major", "중대"), ("minor", "경미"), ("observation", "관찰")],
    "finding_status": [("open", "진행"), ("closed", "종결")],
    "sjph_element": [("commitment", "책임과 약속"), ("materials", "원재료"), ("process", "할랄제품공정"),
                     ("product", "제품"), ("monitoring", "모니터링·평가")],
    "sjph_status": [("not_started", "미시작"), ("gap", "미흡"), ("ok", "충족")],
    "invoice_service_type": [("pre_audit", "사전심사"), ("onsite", "현장심사")],
    "invoice_status": [("unpaid", "미결제"), ("paid", "결제")],
    "fatwa_decision": [("pending", "대기"), ("approved", "승인"), ("rejected", "반려"), ("conditional", "조건부")],
    "change_type": [("supplier_changed", "공급사 변경"), ("material_added", "원재료 추가"),
                    ("process_changed", "공정 변경"), ("material_source_changed", "원산지 변경")],
    "discussion_kind": [("comment", "댓글"), ("add", "추가요청"), ("repair", "수정요청"), ("resolved", "해결")],
    "pendamping_decision": [("verified", "검증"), ("rejected", "반려"), ("rework", "재작업")],
    "certificate_status": [("active", "유효"), ("suspended", "정지"), ("withdrawn", "철회")],
    "screen_result": [("PASS", "적합"), ("CLEARED", "증빙확인"), ("NEEDS_EVIDENCE", "증빙필요"),
                      ("BLOCK", "차단"), ("UNKNOWN", "미상")],
    "halal_status": [("halal", "할랄"), ("haram", "하람"), ("mushbooh", "의심")],
    "evidence_type": [("msds", "MSDS"), ("coa", "CoA/성분명세"), ("halal_certificate", "할랄인증서"),
                      ("supplier_declaration", "공급사 선언"), ("process_flow", "공정 흐름도"),
                      ("facility_photo", "시설 사진(pork-free)"), ("product_photo", "제품 사진"),
                      ("sjph_manual", "SJPH 매뉴얼"), ("audit_photo", "심사 사진"), ("committee_note", "위원회 의견")],
    "submission_type": [("new", "신규"), ("renewal", "갱신"), ("change", "변경·추가")],
    "onsite_result": [("not_checked", "미점검"), ("comply", "적합"), ("nonconformity", "부적합")],
    "auditor_role": [("ketua", "팀장 심사원"), ("anggota", "심사원")],
    "finding_area": [("commitment", "책임·약속"), ("raw_material", "원재료"), ("production_process", "생산공정"),
                     ("product", "제품"), ("monitoring", "모니터링"), ("facility", "시설"),
                     ("hygiene", "위생"), ("documentation", "문서화")],
}


@router.get("/meta/enums")
def get_enums(lang: str = Query("ko"), user=Depends(auth.get_current_user)):
    """전 enum 단일 소스 (프론트 select 데이터연결·드리프트 차단) — 설계 §11.2."""
    from ..intake import DOC_TYPES
    DOC_KO = _m._intake_doc_names(lang)
    out = {k: [{"value": v, "label": lab} for v, lab in items] for k, items in _m._ENUMS.items()}
    out["doc_type"] = [{"value": d, "label": DOC_KO.get(d, d)} for d in DOC_TYPES]
    return out


@router.post("/ai/explain")
def explain_ingredient(body: schemas.ExplainReq, user=Depends(auth.get_current_user)):
    """성분 설명 — 온톨로지 근거(판정 이유·대체재·증빙) + gemma3 자연어 해설(옵션). 전 역할 허용."""
    lang = (body.lang or "ko").lower()
    lang = lang if lang in ("ko", "en", "id") else "ko"
    exp = screening.explain(body.name, e_number=body.e_number, source=body.source,
                            note=body.note or "", lang=lang)
    if body.llm:
        # 해설도 화면 언어를 따른다 — 판정문만 인니어이고 해설은 한국어면 읽는 사람이 반쪽만 본다.
        _in = {"ko": "한국어", "en": "English", "id": "Bahasa Indonesia"}[lang]
        sysmsg = ("당신은 식품 성분 사전입니다. 주어진 성분이 무엇이고 식품에서 어떤 용도로 쓰이는지 "
                  "%s로 2~3문장으로 설명하세요. 할랄/하람 판정은 하지 말고 성분 자체 설명만 하세요." % _in)
        exp["ai_description"] = ai_local.llm_text(sysmsg, body.name) or ""
    return exp


# 스크리닝 판정 — 오디터가 보는 결론.
_VERDICT_KO = _dd_mod.code_labels("VERDICT", "verdict", "ko")


def verdict_label(code, lang="ko"):
    return _dd_mod.code_labels("VERDICT", "verdict", lang).get(code, code)

def _material_source_docs(db, case_id):
    """M2: 성분별 소스 증빙문서 매핑 material_id → [{document_id, filename}]."""
    out = {}
    rows = db.query(models.DocumentAsset).filter_by(case_id=case_id).filter(models.DocumentAsset.material_id.isnot(None)).all()
    for d in rows:
        out.setdefault(d.material_id, []).append({"document_id": d.document_id,
                                                  "filename": d.filename,
                                                  "filename_en": d.filename_en})
    return out


# ══ 사전심사 심사자 뷰(오디터·샤리아·운영자) — 기업/공장/문서 원문 + 분석 드릴다운 ══
# 부정(하람·부적합) 우선 정렬: 심사자는 문제부터 본다.
_NEG_RANK = {"BLOCK": 0, "NEEDS_EVIDENCE": 1, "CLEARED": 2, "PASS": 2}
_DOC_NEG_RANK = {"rejected": 0, "rework": 1, "pending": 2, None: 2, "approved": 3}


def _preassess_company(db, c):
    """기업·업체 정보(신청서 프로필 + org 상세)."""
    px = c.profile_ext or {}
    org = db.get(models.Org, c.org_id)
    oe = (org.profile_ext or {}) if org else {}
    return {"company_name": c.company_name, "org_id": c.org_id,
            "org_name": (org.name if org else None), "org_address": (org.address if org else None),
            "nib": c.nib, "responsible_person": c.responsible_person,
            "halal_supervisor": c.halal_supervisor, "email": c.email, "phone": c.phone,
            "address": c.address, "pathway": c.pathway, "status": c.status,
            "risk_category": c.risk_category, "is_msme": c.is_msme,
            "created_at": str(c.created_at or "")[:10],
            "profile_ext": {k: px.get(k) for k in
                            ("city", "country", "zip", "business_type", "pic_name", "pic_title",
                             "pic_phone", "pic_email", "cp_name", "cp_title", "cp_phone", "cp_email",
                             "registration_type", "application_type", "registration_status",
                             "product_type", "total_employee", "marketing_type", "tax_id",
                             "production_capacity", "establishment_date", "corporate_reg_no",
                             "office_phone", "company_name_ko", "company_name_en",
                             # 영문 표기 — 인니·영문 보고서가 고유명사를 옮기는 근거 데이터
                             "responsible_person_en", "halal_supervisor_en", "pic_name_en",
                             "responsible_person_en") if px.get(k)},
            "org_profile_ext": oe}


def _preassess_factories(db, c):
    out = []
    for f in _m._case_facilities(db, c):
        d = _m._fac_dict(f)
        pe = f.profile_ext or {}
        d["source_docs"] = pe.get("source_docs") or []
        d["name_en"] = pe.get("name_en") or pe.get("company_name_en")   # 영문 시설·법인명(입력값)
        out.append(d)
    return out


def _preassess_dossier(db, c, lang="ko"):
    """사전심사 심사자 뷰 종합 데이터 — 기업/공장 상세 + 문서·재료 분석(부정 우선 정렬).

    · materials: 원재료별 판정·근거·필요증빙·대체재·소스문서(원문 링크) — BLOCK→NEEDS_EVIDENCE→CLEARED 순
    · documents: 문서별 분류·신뢰도·추출필드·검수상태 — rejected→rework→pending→approved 순
    """
    if os.environ.get("GLHAC_EDITION") == "preassess":
        """사전심사 심사자 뷰 종합 데이터 — 기업/공장 상세 + 문서·재료 분석(부정 우선 정렬).

        · materials: 원재료별 판정·근거·필요증빙·대체재·소스문서(원문 링크) — BLOCK→NEEDS_EVIDENCE→CLEARED 순
        · documents: 문서별 분류·신뢰도·추출필드·검수상태 — rejected→rework→pending→approved 순
        """
        case_id = c.case_id
        rep = _m._material_report(db, c, lang=lang)
        mats = sorted(rep["materials"],
                      key=lambda m: (_m._NEG_RANK.get(m.get("verdict"), 9), -(1 if m.get("najis") else 0),
                                     (m.get("name") or "")))
        from ..intake import DOC_KO
        docs = []
        for d in db.query(models.DocumentAsset).filter_by(case_id=case_id).all():
            docs.append({"document_id": d.document_id, "filename": d.filename,
                         "filename_en": d.filename_en,
                         "doc_type": d.doc_type, "doc_type_ko": DOC_KO.get(d.doc_type, d.doc_type),
                         "confidence": d.confidence, "fields": d.fields or {},
                         "excerpt": (d.text_excerpt or "")[:1200],
                         "review_status": d.review_status, "review_note": d.review_note, "has_file": bool(d.content_b64),
                         "material_id": d.material_id, "file_hash": d.file_hash,
                         "uploaded_by": d.uploaded_by, "uploader_role": d.uploader_role,
                         "captured_at": d.captured_at,
                         "created_at": d.created_at.isoformat() if d.created_at else None})
        docs.sort(key=lambda x: (_m._DOC_NEG_RANK.get(x["review_status"], 2),
                                 (x["confidence"] or 0), x["filename"] or ""))
        return {"case_id": case_id, "company": _m._preassess_company(db, c),
                "factories": _m._preassess_factories(db, c),
                "materials": mats, "summary": rep["summary"],
                "quantitative": rep.get("quantitative") or [],
                "quant_fail": rep.get("quant_fail", 0),
                "quant_review": rep.get("quant_review", 0),
                "quant_verdict": rep.get("quant_verdict", "unknown"),
                "documents": docs,
                "doc_counts": {"total": len(docs),
                               "negative": sum(1 for d in docs if d["review_status"] in ("rejected", "rework")),
                               "pending": sum(1 for d in docs if not d["review_status"] or d["review_status"] == "pending"),
                               "approved": sum(1 for d in docs if d["review_status"] == "approved")},
                "review": _m._preassess_review_latest(db, case_id),
                "doc_requests": _m._preassess_doc_requests(db, case_id)}
    else:
        """사전심사 심사자 뷰 종합 데이터 — 기업/공장 상세 + 문서·재료 분석(부정 우선 정렬).

        · materials: 원재료별 판정·근거·필요증빙·대체재·소스문서(원문 링크) — BLOCK→NEEDS_EVIDENCE→CLEARED 순
        · documents: 문서별 분류·신뢰도·추출필드·검수상태 — rejected→rework→pending→approved 순
        """
        case_id = c.case_id
        rep = _m._material_report(db, c, lang=lang)
        from .. import doc_request, material_tiers
        certificates = material_tiers.case_certificates(db, case_id)
        ontology_index = material_tiers.ontology_index(db)
        materials = {m.material_id: m for m in db.query(models.Material).filter_by(case_id=case_id)}
        labels, _ = doc_request._labels(lang)
        for row in rep["materials"]:
            tier, codes = doc_request.material_requirements(db, materials[row["material_id"]],
                certificates_by_material=certificates, ontology_index=ontology_index)
            row.update(evidence_tier=tier, required_evidence_codes=codes,
                       required_evidence=[labels.get(code, code) for code in codes])
        mats = sorted(rep["materials"],
                      key=lambda m: (_m._NEG_RANK.get(m.get("verdict"), 9), -(1 if m.get("najis") else 0),
                                     (m.get("name") or "")))
        from ..intake import DOC_KO
        docs = []
        for d in db.query(models.DocumentAsset).filter_by(case_id=case_id).all():
            docs.append({"document_id": d.document_id, "filename": d.filename,
                         "filename_en": d.filename_en,
                         "doc_type": d.doc_type, "doc_type_ko": DOC_KO.get(d.doc_type, d.doc_type),
                         "confidence": d.confidence, "fields": d.fields or {},
                         "excerpt": (d.text_excerpt or "")[:1200],
                         "review_status": d.review_status, "review_note": d.review_note, "has_file": bool(d.content_b64),
                         "material_id": d.material_id, "file_hash": d.file_hash,
                         "uploaded_by": d.uploaded_by, "uploader_role": d.uploader_role,
                         "captured_at": d.captured_at,
                         "created_at": d.created_at.isoformat() if d.created_at else None})
        docs.sort(key=lambda x: (_m._DOC_NEG_RANK.get(x["review_status"], 2),
                                 (x["confidence"] or 0), x["filename"] or ""))
        return {"case_id": case_id, "company": _m._preassess_company(db, c),
                "factories": _m._preassess_factories(db, c),
                "materials": mats, "summary": rep["summary"],
                "quantitative": rep.get("quantitative") or [],
                "quant_fail": rep.get("quant_fail", 0),
                "quant_review": rep.get("quant_review", 0),
                "quant_verdict": rep.get("quant_verdict", "unknown"),
                "documents": docs,
                "doc_counts": {"total": len(docs),
                               "negative": sum(1 for d in docs if d["review_status"] in ("rejected", "rework")),
                               "pending": sum(1 for d in docs if not d["review_status"] or d["review_status"] == "pending"),
                               "approved": sum(1 for d in docs if d["review_status"] == "approved")},
                "review": _m._preassess_review_latest(db, case_id),
                "doc_requests": _m._preassess_doc_requests(db, case_id)}


@router.get("/cases/{case_id}/preassess/dossier")
def get_preassess_dossier(case_id: str, lang: str = Query("ko"),
                          user=Depends(auth.require_roles("auditor", "fatwa_liaison", "operator",
                                                          "consultant")),
                          db: Session = Depends(get_db)):
    """사전심사 심사자 뷰(오디터·샤리아·운영자·컨설턴트) 종합 데이터.

    lang 을 안 받으면 성분 판정문이 한국어로 나간다 — 오디터가 읽는 핵심 내용이다."""
    c = _m._get_case(db, case_id, user)
    return _m._document_visible_fields(_m._preassess_dossier(db, c, lang=lang), user["role"])


def _fn_en(name):
    """한글 파일명의 영문 표시명 — 결정적 용어사전. 영문 파일명이면 None(중복 저장 안 함)."""
    from ..filename_l10n import to_en
    if not name:
        return None
    en, _full = to_en(name)
    return en if en != name else None


def _ent(v, lang, v_en=None):
    """보고서 데이터 필드의 표시값.
    en·id일 때 (1) 신청서에 입력된 영문명(v_en) (2) 법인격·직책 같은 일반 용어 치환 순으로 쓴다.
    영문명이 없으면 원문을 남긴다 — 고유명사를 코드에 박으면 그 업체에만 통한다."""
    from ..filename_l10n import entity
    return entity(v, lang, v_en)


def _fn_show(d, lang):
    """표시용 파일명 — ko는 원문, en·id는 저장된 영문 표시명(없으면 즉석 변환·그래도 없으면 원문)."""
    nm = d.get("filename") if isinstance(d, dict) else getattr(d, "filename", None)
    if (lang or "ko").lower() == "ko":
        return nm
    en = d.get("filename_en") if isinstance(d, dict) else getattr(d, "filename_en", None)
    return en or _m._fn_en(nm) or nm


# 사전심사 체크리스트에서 조립되는 짧은 문구 — 표 밖에서 문자열로 만들어져
# 번역을 못 받고 있었다. %d 는 인증번호 건수(언어마다 자리가 달라 문장째 둔다).
# 체크리스트에서 조립되는 짧은 문구 — 사전에서 꺼낸다.
# 사전 키는 '한국어 원문 그대로'다. 건수 자리(%d)가 든 문장은 키에도 %d 가 있어야
# 조회가 되고, 안 그러면 키가 그대로 돌아와 뒤의 % 서식이 TypeError 로 터진다
# (실측: 서류 체크리스트가 3개 언어 모두 500. 공급사 인증번호가 있는 케이스 전부).
_CERT_NO_NOTE = "공급사 인증번호 %d건 확보 — 원본 서류 미제출(번호 대조는 오디터)"
_CHECKLIST_L10N = {ko: {lg: _dd_mod.text(ko, lg) for lg in ("ko", "en", "id")}
                   for ko in ("업로드 파일", "생성 문서", _CERT_NO_NOTE)}

def _intake_doc_names(lang):
    """서류명 표 — 지원 언어면 그 표를, 아니면 한국어 표를 돌려준다(빈칸 방지)."""
    from ..intake import DOC_KO, DOC_NAME_L10N
    return DOC_NAME_L10N.get((lang or "ko").lower()) or DOC_KO


# 사전심사 보고서 고정 라벨 — 도메인 사전(domain_dict.json)의 LABEL 축에서 꺼낸다.
# 전에는 여기 EN·ID 두 벌을 손으로 유지했다. 같은 문구를 프런트(UI_STRINGS)와 서버가
# 따로 갖고 있어 한쪽만 고쳐지는 일이 생겼다. 사전 한 곳으로 모은다.


def _pre_rpt_lang(lang):
    """보고서 라벨 번역기 — 미지원 언어·미등록 문구는 한국어 원문을 그대로 돌려준다
    (누락이 빈칸이 되지 않게)."""
    from ..domain_dict import text_fn
    return text_fn(lang)


def _preassess_report_filename(c, lang, ext):
    """Preassess_Report_{회사명}_{lang}_{YYYY-MM-DD}.{ext}"""
    import re as _re
    name = c.company_name or c.case_id[:8]
    name = _re.sub(r'[\\/:*?"<>|\r\n\t]+', "_", name).strip() or c.case_id[:8]
    return "Preassess_Report_%s_%s_%s.%s" % (name[:60], (lang or "ko").lower(),
                                             date.today().isoformat(), ext)


@router.post("/util/romanize")
def util_romanize(body: dict = None, user=Depends(auth.get_current_user)):
    """한글 인명·표기를 로마자로 변환(제안값). 확정은 사람이 한다 — 상호는 로마자 표기와
    실제 영문 상호가 다를 수 있다(바이오로제트 → 표기 Baiorojeteu / 상호 BIOROSETTE)."""
    from ..romanize import romanize, romanize_name
    b = body or {}
    names = b.get("names") or {}
    kind = (b.get("kind") or "name").lower()
    fn = romanize_name if kind == "name" else romanize
    return {"kind": kind, "result": {k: (fn(v) if v else "") for k, v in names.items()},
            "note": "제안값입니다. 여권·법인 등기 표기와 다를 수 있으니 확인 후 저장하세요."}


@router.get("/cases/{case_id}/preassess-report.docx")
def preassess_report_docx(case_id: str, lang: str = Query("ko"),
                          user=Depends(auth.require_roles("auditor", "operator", "consultant",
                                                          "applicant", "penyelia_halal")),
                          db: Session = Depends(get_db)):
    """사전심사 결과 보고서 — 편집 가능한 Word(.docx). 기업·공장·문서·성분(부정 우선)·판정 수록.
    lang=ko|en|id — 제목·표머리·판정어 등 고정 라벨을 현지화한다(성분 근거 서술은 원문 유지)."""
    import io as _io
    import docx as _docx
    from docx.shared import Pt
    from fastapi.responses import Response
    c = _m._get_case(db, case_id, user)
    dos = _m._preassess_dossier(db, c, lang=lang)
    L = _m._pre_rpt_lang(lang)
    _EVID, _ALT = screening.term_tables(lang)   # 증빙코드·대체재도 같은 언어로
    doc = _docx.Document()
    doc.add_heading(L("사전심사 결과 보고서 · Pre-assessment Report"), level=0)
    _cpx = c.profile_ext or {}
    doc.add_paragraph("GL-HAC AI · %s · %s %s"
                      % (_m._ent(c.company_name, lang, _cpx.get("company_name_en")) or "-",
                         L("생성일"), date.today().isoformat()))

    def table(rows, headers=None):
        t = doc.add_table(rows=0, cols=len(headers or rows[0]))
        t.style = "Light Grid Accent 1"
        if headers:
            hc = t.add_row().cells
            for i, h in enumerate(headers):
                hc[i].text = str(h)
        for r in rows:
            rc = t.add_row().cells
            for i, v in enumerate(r):
                rc[i].text = "" if v is None else str(v)
        return t

    comp = dos["company"]
    doc.add_heading(L("1. 기업 정보 · Company"), level=1)
    px = comp.get("profile_ext") or {}
    table([[L("기업명"), _m._ent(comp.get("company_name"), lang, px.get("company_name_en"))],
           ["NIB", comp.get("nib")],
           [L("대표/책임자"), _m._ent(comp.get("responsible_person"), lang,
                                px.get("responsible_person_en"))],
           [L("할랄 감독자"), _m._ent(comp.get("halal_supervisor"), lang,
                                px.get("halal_supervisor_en"))],
           [L("주소"), comp.get("address")],
           [L("연락처"), "%s / %s" % (comp.get("phone") or "-", comp.get("email") or "-")],
           [L("경로 · Pathway"), comp.get("pathway")], [L("위험등급"), comp.get("risk_category")],
           [L("등록유형"), px.get("registration_type")], [L("신청유형"), px.get("application_type")],
           [L("담당자(PIC)"), "%s %s" % (_m._ent(px.get("pic_name"), lang,
                                             px.get("pic_name_en")) or "-",
                                        _m._ent(px.get("pic_title"), lang) or "")],
           [L("총 직원 수"), px.get("total_employee")], [L("생산능력"), px.get("production_capacity")]],
          headers=[L("항목"), L("내용")])

    doc.add_heading(L("2. 공장·시설 정보 · Facilities"), level=1)
    facs = dos.get("factories") or []
    if facs:
        table([[_m._ent(f.get("label") or f.get("name"), lang, f.get("name_en")),
                f.get("reg_no"), f.get("address"),
                "%s / %s" % (f.get("city") or "-", f.get("country") or "-")] for f in facs],
              headers=[L("공장"), L("등록번호"), L("주소"), L("도시/국가")])
    else:
        doc.add_paragraph(L("등록된 공장 정보 없음."))

    doc.add_heading(L("3. 문서 분석 · Document Analysis"), level=1)
    # 업로드된 '할랄 인증서'는 외부로 나가는 산출물에서 제외한다. 정본은 이 플랫폼이 발급하는
    # 인증서이고, 타기관 인증서가 같은 문서에 실리면 어느 것이 유효한지 헷갈린다.
    # 심사자용 화면(dossier)에는 그대로 남아 있어 검토에는 지장이 없다.
    _all_docs = dos.get("documents") or []
    docs = [d for d in _all_docs if d.get("doc_type") != "halal_certificate"]
    _hidden = len(_all_docs) - len(docs)
    neg = [d for d in docs if d.get("review_status") in ("rejected", "rework")]
    rest = [d for d in docs if d not in neg]
    doc.add_paragraph(L("총 %d건 · 부정(반려·재작업) %d건") % (len(docs), len(neg)))
    if _hidden:
        doc.add_paragraph(L("※ 업로드된 할랄 인증서 %d건은 이 보고서에 싣지 않습니다 — "
                            "할랄 인증서는 본 기관이 발급하며, 제출본은 심사 화면에서 확인합니다.")
                          % _hidden)
    if docs:
        _dn = _m._intake_doc_names(lang)
        table([[_m._fn_show(d, lang), _dn.get(d.get("doc_type"), d.get("doc_type_ko")),
                ("%.0f%%" % (100 * d["confidence"])) if d.get("confidence") else "-",
                d.get("review_status") or L("미검수")] for d in (neg + rest)],
              headers=[L("파일"), L("분류"), L("AI 신뢰도"), L("검수 상태")])

    doc.add_heading(L("4. 성분(원재료) 분석 · Material Analysis"), level=1)
    s = dos["summary"]
    doc.add_paragraph(L("총 %d건 · 차단(하람) %d · 증빙필요 %d · 적합 %d · najis 위험 %d")
                      % (s["total"], s["blocked"], s["needs_evidence"], s["cleared"], s["najis"]))
    doc.add_paragraph(L("※ 부정 항목(차단·증빙필요)을 먼저 기재합니다."))
    # 심사자는 판정만으로 확인할 수 없다 — 이 값이 어느 파일에서 왔는지 밝힌다.
    # 성분에 직접 연결된 문서가 없으면 케이스에 올라온 원재료 목록 원본을 출처로 적는다.
    _srcdocs = _m._material_source_docs(db, case_id)
    _mlist = [_m._fn_show(d, lang) for d in (dos.get("documents") or [])
              if d.get("doc_type") == "material_list" and d.get("filename")]
    if _mlist:
        doc.add_paragraph("%s: %s" % (L("원재료 정보 출처"), ", ".join(_mlist)))
    VK = {"BLOCK": L("차단(하람)"), "NEEDS_EVIDENCE": L("증빙 필요"),
          "CLEARED": L("적합"), "PASS": L("적합")}
    for m in dos["materials"]:
        h = doc.add_heading("%s — %s" % (m.get("name"), VK.get(m.get("verdict"), m.get("verdict") or "-")), level=2)
        for r in h.runs:
            r.font.size = Pt(12)
        if m.get("explanation"):
            doc.add_paragraph(m["explanation"])
        meta = []
        if m.get("severity"):
            meta.append("%s %s" % (L("심각도"), m["severity"]))
        if m.get("najis"):
            meta.append(L("najis 위험"))
        if m.get("required_evidence"):
            meta.append(L("필요 증빙") + ": "
                        + ", ".join(_EVID.get(x, x) for x in m["required_evidence"]))
        if m.get("alternatives"):
            meta.append(L("대체재") + ": "
                        + ", ".join(_ALT.get(x, x) for x in m["alternatives"]))
        _sd = m.get("source_docs") or _srcdocs.get(m.get("material_id")) or []
        if _sd:
            meta.append(L("출처 문서") + ": " + ", ".join(
                _m._fn_show(d, lang) or d.get("document_id") for d in _sd))
        elif _mlist:
            meta.append("%s: %s" % (L("출처"), _mlist[0]))
        if meta:
            doc.add_paragraph(" · ".join(meta))

    # 공급사 할랄 인증번호 — 인증서 원본은 오디터가 대조할 몫이고, 시스템은 '무엇을 대조해야 하는지'를
    # 빠짐없이 제시한다. 번호가 없는 원재료는 확보 대상으로 함께 센다(없는 것을 있다고 하지 않는다).
    certs = [m for m in dos["materials"] if (m.get("cert_no") or "").strip()]
    if certs:
        doc.add_heading(L("5. 공급사 할랄 인증번호 · Supplier Halal Certificates"), level=1)
        doc.add_paragraph(L("총 %d건 · 인증번호 미확보 %d건 — 번호 대조는 오디터가 수행합니다.")
                          % (len(certs), len(dos["materials"]) - len(certs)))
        table([[m.get("name"), m.get("supplier") or "-", m.get("cert_no"), m.get("origin") or "-"]
               for m in sorted(certs, key=lambda x: (x.get("name") or ""))],
              headers=[L("원재료"), L("공급사"), L("인증번호"), L("원산지")])

    q = [x for x in (dos.get("quantitative") or [])
         if x.get("value") is not None or x.get("verdict") == "review"]
    if q:
        doc.add_heading(L("6. 정량 기준 비교 · Quantitative"), level=1)
        table([[x["param_ko"], "%s %s" % (x["value"], x.get("unit") or "") if x["value"] is not None else "-",
                "≤ %s" % x.get("threshold"),
                {"pass": L("적합"), "fail": L("부적합"), "review": L("보완 필요")}.get(x.get("verdict"), "-")]
               for x in q], headers=[L("항목"), L("측정값"), L("기준"), L("판정")])

    rv = dos.get("review") or {}
    doc.add_heading(L("7. 오디터 검토 결과 · Auditor Review"), level=1)
    if rv:
        secko = {"documents": L("문서"), "materials": L("재료"), "process": L("제조")}
        table([[secko.get(k, k), L("적합") if (v or {}).get("ok") else L("보완"),
                (v or {}).get("note") or ""]
               for k, v in (rv.get("sections") or {}).items()],
              headers=[L("섹션"), L("판정"), L("코멘트")])
        doc.add_paragraph("%s: %s" % (L("종합 판정"),
                          {"ready": L("적합(진행 가능)"), "supplement": L("보완 필요")}
                          .get(rv.get("verdict"), rv.get("verdict") or L("미검토"))))
        if rv.get("note"):
            doc.add_paragraph(L("검토 총평") + ": " + rv["note"])
    else:
        doc.add_paragraph(L("오디터 검토 미기록."))
    doc.add_paragraph("")
    doc.add_paragraph(L("※ 본 보고서는 AI 온톨로지 기반 준비용 분석이며, "
                        "공식 판정은 BPJPH/MUI Fatwa 절차로 확정됩니다."))

    _m._audit(db, user, "preassess_report.docx", "case", case_id, case_id, {"lang": lang})
    db.commit()
    buf = _io.BytesIO()
    doc.save(buf)
    return Response(content=buf.getvalue(),
                    media_type="application/vnd.openxmlformats-officedocument.wordprocessingml.document",
                    headers={"Content-Disposition":
                             _m._content_disposition(_m._preassess_report_filename(c, lang, "docx"))})


@router.get("/cases/{case_id}/preassess-report.pdf")
def preassess_report_pdf(case_id: str, lang: str = Query("ko"),
                         user=Depends(auth.require_roles("auditor", "operator", "consultant",
                                                         "applicant", "penyelia_halal")),
                         db: Session = Depends(get_db)):
    """사전심사 보고서 PDF — docx를 LibreOffice로 변환(인라인 미리보기용, docx와 동일 양식).
    soffice 부재 시 docx 그대로 반환(다운로드 폴백)."""
    from fastapi.responses import Response
    resp = _m.preassess_report_docx(case_id, lang, user, db)   # 동일 로직 재사용 → docx bytes
    try:
        pdf = _m._docx_to_pdf_bytes(resp.body)
    except Exception as e:  # noqa: BLE001
        log.warning("preassess docx->pdf 변환 실패, docx 반환: %s", e)
        return resp
    c = _m._get_case(db, case_id, user)
    return Response(content=pdf, media_type="application/pdf",
                    headers={"Content-Disposition":
                             _m._content_disposition(
                                 _m._preassess_report_filename(c, lang, "pdf")).replace(
                                     "attachment;", "inline;")})


@router.post("/cases/{case_id}/material-report/snapshot")
def save_material_report_snapshot(case_id, body: dict = None, user=Depends(auth.get_current_user), db=Depends(get_db)):
    """M2: 오디터 체크 + 성분 리포트 스냅샷을 gen-doc(material_report)로 저장(이력 보존·클라이언트 전달)."""
    c = _m._get_case(db, case_id, user)
    b = body or {}
    checked = b.get("checked") or []
    note = b.get("note") or ""
    mats = db.query(models.Material).filter_by(case_id=case_id).all()
    src = _m._material_source_docs(db, case_id)
    lines = [
        "[성분 분석 리포트 스냅샷 — %s]" % (c.company_name or case_id[:8]),
        "체크 완료: %d / 전체 %d" % (len(checked), len(mats)),
        "확인자: %s (%s)" % (user.get("uid"), user.get("role")),
        "",
    ]
    for m in mats:
        docs = src.get(m.material_id) or []
        mark = "✔" if m.material_id in checked else "·"
        doclbl = ", ".join(d["filename"] for d in docs) or "-"
        lines.append("%s %s — 문서: %s" % (mark, m.name, doclbl))
    if note:
        lines += ["", "메모: " + note]
    content = "\n".join(lines)
    g = _m._save_gendoc(db, c, "material_report", content, user)
    _m._audit(db, user, "material_report.snapshot", "case", case_id)
    db.commit()
    return {"gen_doc_id": g.gen_doc_id, "version": g.version, "checked": len(checked), "total": len(mats)}


def _material_report(db, c, lang="ko"):
    """케이스 원재료 전수를 온톨로지로 분석해 종합 보고서 데이터로 집계 (설계 C·v2 이관).
    lang은 판정 근거 서술의 언어만 바꾼다 — 판정 값 자체는 언어와 무관하다."""
    # 증빙코드·대체재·판정 표기는 읽는 사람 언어로 — 코드값 그대로 내보내면
    # 인니 심사자 화면에 한국어가 남는다.
    _evt, _altt = screening.term_tables(lang)
    _vk = _dd_mod.code_labels("VERDICT", "verdict", lang) or _m._VERDICT_KO
    mats = db.query(models.Material).filter_by(case_id=c.case_id).order_by(models.Material.name).all()
    _src = _m._material_source_docs(db, c.case_id)  # M2: 성분별 소스문서(고유번호·위치)
    rows, summary = [], {"total": 0, "cleared": 0, "needs_evidence": 0, "blocked": 0,
                         "najis": 0, "critical": []}
    _CATS = {"제품 원재료": ("raw", "additive", "processing_aid"), "세척제": ("sanitizer",),
             "포장재": ("packaging",), "윤활제": ("lubricant",)}
    cat_counts = {k: 0 for k in _CATS}
    for m in mats:
        _mt = (m.mat_type or "").lower()
        for _k, _ts in _CATS.items():
            if _mt in _ts:
                cat_counts[_k] += 1
        exp = screening.explain(m.name, e_number=m.e_number, source=m.source,
                                cert_no=m.cert_no, note=m.note or "", lang=lang)
        v = exp.get("verdict")
        summary["total"] += 1
        if v == "BLOCK":
            summary["blocked"] += 1
            summary["critical"].append(m.name)
        elif v == "NEEDS_EVIDENCE":
            summary["needs_evidence"] += 1
            summary["critical"].append(m.name)
        else:
            summary["cleared"] += 1
        if exp.get("najis"):
            summary["najis"] += 1
        rows.append({"material_id": m.material_id, "name": m.name, "e_number": m.e_number,
                     "verdict": v,
                     # 판정·증빙·대체재 표기는 읽는 사람 언어로. verdict(코드)는 그대로 둔다
                     # — 프런트가 코드로 분기하므로 계약을 바꾸면 안 된다.
                     "verdict_ko": _vk.get(v, v), "severity": exp.get("severity"),
                     "category": exp.get("category"), "najis": exp.get("najis"),
                     "required_evidence": [_evt.get(x, x)
                                           for x in (exp.get("required_evidence") or [])],
                     "alternatives": [_altt.get(x, x) for x in (exp.get("alternatives") or [])],
                     "evidence_count": m.evidence_count if hasattr(m, "evidence_count") else None,
                     "source_docs": _src.get(m.material_id) or [],  # M2: 문서 고유번호·위치→뷰어링크
                     # 공급사 할랄 인증번호 — 오디터가 발급기관에 대조할 값
                     "supplier": m.supplier, "cert": m.cert, "cert_no": m.cert_no,
                     "origin": m.origin,
                     "explanation": exp.get("explanation") or ""})
    category_registration = [{"category": k, "count": cat_counts[k],
                              "registered": cat_counts[k] > 0} for k in _CATS]
    # 모든 출처 중 최악 판정. 뒤에 들어온 적합 성적서가 부적합·확인 대기를 숨기지 않는다.
    meas = {}
    for r in _m._worst_measurements(db, c.case_id).values():
        crit = _m.QUANT_CRITERIA.get(r.param_key, {})
        meas[r.param_key] = {"param_key": r.param_key, "param_ko": crit.get("ko", r.param_key),
                             "value": r.value, "unit": r.unit or crit.get("unit"),
                             "threshold": crit.get("max"), "basis": crit.get("basis"),
                             "verdict": _m._measurement_verdict(r), "material_id": r.material_id,
                             "lab_name": r.lab_name, "tested_at": r.tested_at,
                             "document_id": r.document_id}
    quant = [meas.get(k) or {"param_key": k, "param_ko": v["ko"], "value": None, "unit": v["unit"],
                             "threshold": v["max"], "basis": v["basis"], "verdict": "unknown"}
             for k, v in _m.QUANT_CRITERIA.items()]
    return {"case_id": c.case_id, "company_name": c.company_name,
            "summary": summary, "materials": rows,
            "category_registration": category_registration,
            "quantitative": quant,
            "quant_measured": len(meas), "quant_total": len(_m.QUANT_CRITERIA),
            "quant_fail": sum(1 for q in quant if q.get("verdict") == "fail"),
            "quant_review": sum(1 for q in quant if q.get("verdict") == "review"),
            "quant_verdict": _m._case_quant_verdict(db, c.case_id)}


@router.get("/cases/{case_id}/material-report")
def material_report(case_id: str, lang: str = Query("ko"),
                    user=Depends(auth.get_current_user), db: Session = Depends(get_db)):
    """성분 AI 분석 보고서 — 원재료 전수 온톨로지 판정·근거·대체재·증빙 집계."""
    c = _m._get_case(db, case_id, user)
    rep = _m._material_report(db, c, lang=lang)
    _m._audit(db, user, "material_report.view", "case", case_id)
    db.commit()
    return rep


@router.get("/cases/{case_id}/material-report.pdf")
def material_report_pdf(case_id: str, lang: str = Query("ko"),
                        user=Depends(auth.get_current_user), db: Session = Depends(get_db)):
    """성분 AI 분석 보고서 PDF."""
    from fastapi.responses import Response
    from urllib.parse import quote
    c = _m._get_case(db, case_id, user)
    rep = _m._material_report(db, c, lang=lang)
    s = rep["summary"]
    L = ["[요약]",
         "총 원재료: %d건" % s["total"],
         "할랄 허용: %d · 증빙 필요: %d · 차단(하람): %d · najis 위험: %d"
         % (s["cleared"], s["needs_evidence"], s["blocked"], s["najis"]),
         "주의 성분: %s" % (", ".join(s["critical"]) or "없음"), "",
         "[필수 원재료 카테고리 등록여부]"]
    for cr in rep.get("category_registration", []):
        L.append("• %s: %s (%d건)" % (cr["category"], "등록" if cr["registered"] else "미등록",
                                      cr["count"]))
    _miss = [cr["category"] for cr in rep.get("category_registration", [])
             if cr["category"] != "제품 원재료" and not cr["registered"]]
    if _miss:
        L.append("[경고] %s 원재료 미등록 — 사전심사·현장심사에서 보완 요청 발생 가능" % "·".join(_miss))
    L += ["", "[성분별 분석]"]
    for r in rep["materials"]:
        head = "• %s%s — %s" % (r["name"], (" (%s)" % r["e_number"]) if r["e_number"] else "",
                                r["verdict_ko"])
        if r["severity"]:
            head += " · 심각도 %s" % r["severity"]
        if r["najis"]:
            head += " · najis"
        L.append(head)
        if r["explanation"]:
            L.append("  " + r["explanation"].replace("\n", "\n  "))
        if r["required_evidence"]:
            L.append("  필요 증빙: " + ", ".join(r["required_evidence"]))
        if r["alternatives"]:
            L.append("  할랄 대체재: " + ", ".join(r["alternatives"]))
        L.append("")
    L.append("[정량 기준 비교]")
    for q in rep["quantitative"]:
        if q["verdict"] == "unknown":
            continue
        L.append("• %s: %s %s — %s" % (
            q["param_ko"], q["value"] if q["value"] is not None else "미확정", q["unit"],
            {"pass": "적합", "fail": "부적합", "review": "사람 확인 필요"}[q["verdict"]]))
    L.append("※ 온톨로지 기반 준비용 분석. 공식 판정은 BPJPH/MUI Fatwa로 확정.")
    pdf = _m._render_pdf("성분 AI 분석 보고서 · Material Analysis",
                      "\n".join(L),
                      subtitle="%s · 총 %d건" % (c.company_name or "", s["total"]),
                      footer="GL-HAC AI")
    fn = "material_report_%s.pdf" % (c.company_name or case_id)
    _m._audit(db, user, "material_report.pdf", "case", case_id)
    db.commit()
    return Response(content=pdf, media_type="application/pdf",
                    headers={"Content-Disposition": "attachment; filename*=UTF-8''" + quote(fn)})


def _domain_facts(db, question):
    """도메인 시스템(IngredientOntology)에서 질문 관련 할랄 근거를 직접 회수.
    별도 학습 없이 이미 큐레이션된 성분 온톨로지(할랄/하람/의심 + 심각도 + 대체)를 끌어온다."""
    q = (question or "").lower()
    if not q.strip():
        return "", []
    matched = []
    for o in db.query(models.IngredientOntology).all():
        names = [o.canonical_name or ""]
        if isinstance(o.aliases, list):
            names += [str(a) for a in o.aliases]
        if o.e_number:
            names.append(str(o.e_number))
        if any(len(str(nm).lower().strip()) >= 3 and str(nm).lower().strip() in q for nm in names):
            matched.append(o)
    facts = []
    for o in matched[:8]:
        line = "- %s: %s (심각도 %s, %s)" % (o.canonical_name, o.default_status, o.severity, o.category)
        if isinstance(o.alternatives, list) and o.alternatives:
            line += " · 대체: " + ", ".join(str(a) for a in o.alternatives[:3])
        facts.append(line)
    rules = [r.code for r in db.query(models.RuleVersion).filter_by(status="active").all()]
    text = ""
    if facts:
        text = "[할랄 도메인 온톨로지 근거 · 규칙 %s]\n%s" % (", ".join(rules) or "-", "\n".join(facts))
    return text, [{"name": o.canonical_name, "status": o.default_status,
                   "severity": o.severity, "category": o.category} for o in matched[:8]]


@router.post("/cases/{case_id}/ask")
def ask_ai(case_id: str, body: schemas.AskReq,
           user=Depends(auth.get_current_user), db: Session = Depends(get_db)):
    """Consultant Copilot — 케이스 컨텍스트 + gemma3 (설계 C.1). 근거는 케이스 정보."""
    if not body.question or not body.question.strip():
        raise HTTPException(status_code=400, detail="question은 비어있을 수 없습니다")
    c = _m._get_case(db, case_id, user)
    blockers = _m._case_blockers(db, c)
    mats = db.query(models.Material).filter_by(case_id=case_id).all()
    crit = [m.name for m in mats if m.screen_result in ("BLOCK", "NEEDS_EVIDENCE")]
    have = _m._ensure_hpas(db, case_id)
    sjph_ok = sum(1 for h in have.values() if h.status == "ok")
    open_find = db.query(models.AuditFinding).filter_by(case_id=case_id, status="open").count()
    cert = _m._own_cert(db, case_id)
    ctx = "\n".join([
        "회사: %s" % (c.company_name or "-"),
        "경로: %s, 상태: %s, MSME: %s" % (c.pathway, c.status, c.is_msme),
        "차단사유: %s" % (", ".join(b["code"] + ((":" + b.get("target", "")) if b.get("target") else "")
                                  for b in blockers) or "없음"),
        "원재료 %d건, 증빙필요/차단 %d건: %s" % (len(mats), len(crit), ", ".join(crit[:10]) or "없음"),
        "SJPH 5요소 ok %d/5" % sjph_ok,
        "미해결 심사지적: %d건" % open_find,
        "fatwa: %s, scope동결: %s, 인증서: %s" % (c.fatwa_status, c.scope_frozen,
                                              cert.certificate_no if cert else "미발급"),
    ])
    sysmsg = ("당신은 BPJPH/SIHALAL 할랄인증 준비 어시스턴트입니다. 아래 케이스 정보만 근거로 한국어로 "
              "간결히 답하세요. 정보에 없으면 모른다고 하세요.\n\n[케이스 정보]\n" + ctx)
    # ① 도메인 온톨로지 근거(우선) — 도메인 시스템에 이미 있는 할랄 지식 직접 회수(학습 불필요)
    dom_text, domain_sources = _m._domain_facts(db, body.question)
    if dom_text:
        sysmsg += "\n\n" + dom_text
    # ② 홍익AI/CHU-1 장기기억(보조·일반) — 장애 시 로컬만(폴백, 차단 없음)
    long_term_sources = []
    for h in ai_local.search_context(body.question, top_k=3):
        txt = (h.get("text") or "").strip()
        if txt:
            long_term_sources.append({"text": txt[:200], "score": h.get("score")})
    if long_term_sources:
        sysmsg += ("\n\n[장기기억 참고 · CHU-1 (보조 근거, 케이스/도메인 정보와 상충 시 무시)]\n"
                   + "\n".join("- " + s["text"] for s in long_term_sources[:3]))
    r = ai_local.llm_text_result(sysmsg, body.question)
    ans, err = r["text"], r["error"]
    # 답을 못 준 이유를 셋으로 갈라 말한다. 종전에는 전부 '(LLM 응답 없음)' 이라
    # 꺼져 있는 건지, 실패한 건지, 정말 할 말이 없는 건지 사용자가 알 수 없었다.
    # answer 는 비우지 않는다 — 화면이 빈 말풍선을 띄우는 것보다 이유를 읽는 편이 낫다.
    status = "ok"
    if err == "LLM_UNAVAILABLE":
        status, ans = "unavailable", _m._ASK_MSG["unavailable"]
    elif err:
        status, ans = "failed", _m._ASK_MSG["failed"]
    elif not ans:
        status, ans = "empty", _m._ASK_MSG["empty"]
    return {"answer": ans, "status": status, "error": err if status == "failed" else None,
            "retryable": status == "failed", "context_facts": ctx,
            "domain_sources": domain_sources, "long_term_sources": long_term_sources}


# 채팅이 답을 못 준 이유 — 세 가지를 다른 말로 한다. '응답 없음' 한 마디로 뭉치면
# 사용자는 다시 물어봐야 할지, 관리자를 불러야 할지 판단할 수 없다.
_ASK_MSG = {
    "unavailable": "AI가 연결되어 있지 않습니다 — 관리자에게 문의하세요(다시 물어봐도 같습니다).",
    "failed": "AI 호출이 실패했습니다 — 잠시 후 다시 물어보세요(답이 없는 것이 아닙니다).",
    "empty": "AI가 답을 만들지 못했습니다 — 질문을 조금 더 구체적으로 적어 보세요.",
}


@router.get("/ai/context/health")
def ai_context_health():
    """홍익AI/CHU-1 장기기억 연동 상태."""
    return ai_local.context_health()


SJPH_EVIDENCE_ITEMS = [
    ("halal_supervisor", "할랄감독자 지정서"), ("training", "할랄 교육 이수"),
    ("facility_layout", "시설 배치도"), ("production_flow", "생산 공정 흐름도"),
    ("purchase_log", "구매 기록"), ("receiving_log", "입고 기록"), ("usage_log", "사용 기록"),
    ("production_log", "생산 기록"), ("distribution_log", "출고 기록"), ("internal_audit", "내부 심사 기록"),
]
# SRS PRP-02 준비 서류 13종 — 업로드는 SjphEvidence(item_key)로 받고, 상태(4단)는 WorkflowEvent(prep.item, latest-wins)로 둔다.
PREP_ITEMS = [
    ("org_chart", "조직표"), ("halal_supervisor", "할랄 슈퍼바이저 지정"), ("training", "교육 기록"),
    ("sjph_manual", "SJPH 매뉴얼"), ("halal_policy", "할랄 정책"), ("production_flow", "제조 공정도"),
    ("facility_layout", "시설 배치도"), ("material_evidence", "원재료 증빙"), ("cleaning", "세척 기록"),
    ("purchase_log", "구매 기록"), ("label", "라벨"), ("traceability", "추적성 기록"), ("internal_audit", "내부 심사 기록"),
]
PREP_LOGISTICS_EXCLUDED = {"production_flow", "label"}      # 물류 분야는 공정도·라벨 제외
PREP_STATUSES = ("not_started", "pending_review", "revision_requested", "confirmed", "not_applicable")
PREP_KEYS = {k for k, _ in PREP_ITEMS}
# 증빙 항목 이름은 업체가 무엇을 올려야 하는지 보는 문구다 — 한국어만 두면 인니 업체가
# 무슨 서류인지 알 수 없다.
# 증빙 항목 이름은 업체가 무엇을 올려야 하는지 보는 문구다 — 사전 한 곳에서 꺼낸다.
SJPH_EVIDENCE_L10N = {lg: _dd_mod.code_labels("SJPH_EVIDENCE", "sjph_evidence", lg)
                      for lg in ("en", "id")}

def _evidence_label(key, ko, lang="ko"):
    return (_m.SJPH_EVIDENCE_L10N.get((lang or "ko").lower()) or {}).get(key) or ko


# HPAS 5요소 — 이름과 '왜 이 판정인지'를 함께 현지화한다. 판정 근거가 한국어로 남으면
# 인니 심사자는 결과만 보고 이유를 못 읽는다.
# HPAS 5요소 — 이름과 '왜 이 판정인지'를 함께 사전에서. 판정 근거가 한국어로 남으면
# 인니 심사자는 결과만 보고 이유를 못 읽는다.
def _hpas_l10n(lang):
    el = _dd_mod.code_labels("HPAS_ELEMENT", "hpas_element", lang)
    rsn = _dd_mod.code_labels("HPAS_REASON", "hpas_reason", lang)
    out = dict(el)
    out.update({"r_" + k: v for k, v in rsn.items()})
    return out


_HPAS_L10N = {lg: _hpas_l10n(lg) for lg in ("ko", "en", "id")}

# 본문까지 열어볼 문서 유형 — 유형이 이미 특정된 문서는 여기서 제외한다.
_BODY_PARSE_TYPES = {"other", "sjph_manual", "sjph_evidence"}
_BODY_PARSE_MAX_B64 = 3_000_000     # 앞머리 400자 보려고 큰 파일을 통째로 열지 않는다


def _evidence_key_for_doc(d, allow_parse=True):
    """이 문서가 채울 SJPH 증빙 항목 — 파일명 우선, 없으면 본문 앞머리.

    파일명만 보면 놓친다. 'Halal_Team.pdf'는 이름만으로는 팀 소개서인지 지정서(SK)인지
    알 수 없지만 본문 제목이 'KEPUTUSAN PENETAPAN TIM MANAJEMEN HALAL'이다.
    이미지는 본문을 보지 않는다 — OCR 비용이 편철 하나 값보다 크다."""
    from .. import domain_dict as dd
    base = re.sub(r"\.[A-Za-z0-9]{2,5}$", "", d.filename or "")
    k = dd.evidence_key_of(base)
    if k:
        return k, "파일명"
    if (d.content_type or "").startswith("image/"):
        return None, None
    # 본문 파싱은 '이름으로 모르는 문서'에만 쓴다. 유형이 이미 밝혀진 문서(COA/MSDS·
    # 원산지증명 등)는 SJPH 증빙 슬롯의 후보가 아니다. 이 가드가 없으면 성적서 54건
    # 22MB를 통째로 파싱하다 편철 한 번에 2분이 넘는다(질경이 실측).
    if (d.doc_type or "other") not in _m._BODY_PARSE_TYPES:
        return None, None
    head = (d.text_full or d.text_excerpt or "")[:400]
    if allow_parse and not head and d.content_b64 and len(d.content_b64) <= _m._BODY_PARSE_MAX_B64:
        # 범용 업로드 경로는 본문을 추출하지 않는다(text_excerpt가 비어 있다).
        # 편철 판단에 필요한 앞머리만 여기서 읽는다 — 이미지는 위에서 이미 걸렀다.
        try:
            from ..intake import parse_file
            head = (parse_file(d.filename or "",
                               base64.b64decode(str(d.content_b64).split(",")[-1])) or "")[:400]
        except Exception:  # noqa: BLE001
            head = ""
    return (dd.evidence_key_of(head), "본문") if head else (None, None)


def _autofile_evidence(db, case_id, d, user=None, *, allow_parse=True):
    """문서를 비어 있는 SJPH 증빙 항목에 편철. 이미 채워진 항목은 건드리지 않는다
    (사람이 고른 증빙을 자동 판단이 덮으면 안 된다). 무엇을 근거로 넣었는지 남긴다."""
    key, how = _m._evidence_key_for_doc(d, allow_parse=allow_parse)
    if not key or key not in {k for k, _ in _m.SJPH_EVIDENCE_ITEMS}:
        return None
    if db.query(models.SjphEvidence).filter_by(case_id=case_id, item_key=key).first():
        return None
    db.add(models.SjphEvidence(case_id=case_id, item_key=key,
                               filename=intake._nfc(d.filename), document_id=d.document_id))
    if user:
        _m._audit(db, user, "sjph.evidence.autofile", "document", d.document_id,
               meta={"item_key": key, "matched_by": how, "filename": d.filename})
    return key


@router.post("/cases/{case_id}/sjph-evidence/autofile")
def autofile_sjph_evidence(case_id: str,
                           user=Depends(auth.require_roles("applicant", "penyelia_halal",
                                                           "consultant", "admin")),
                           db: Session = Depends(get_db)):
    """이미 올라온 문서를 비어 있는 증빙 항목에 편철한다.

    ZIP 일괄 업로드로 들어온 인니 실무 기록물(Catatan…·Denah…)은 doc_type이 other라
    필수 서류 체크리스트에는 안 걸리지만 SJPH 증빙 항목에는 제자리가 있다.
    비어 있는 항목만 채우므로 여러 번 눌러도 결과가 같다."""
    _m._get_case(db, case_id, user)
    # 채울 자리가 없으면 문서를 열어보지 않는다 — 다시 눌러도 즉시 끝나야 한다.
    have = {e.item_key for e in db.query(models.SjphEvidence).filter_by(case_id=case_id).all()}
    if have >= {k for k, _ in _m.SJPH_EVIDENCE_ITEMS}:
        return {"filled": [], "count": 0, "note": "빈 증빙 항목 없음"}
    filled = []
    for d in (db.query(models.DocumentAsset).filter_by(case_id=case_id)
              .order_by(models.DocumentAsset.created_at).all()):
        k = _m._autofile_evidence(db, case_id, d, user)
        if k:
            filled.append({"item_key": k, "filename": d.filename})
    db.commit()
    return {"filled": filled, "count": len(filled)}


# ===== SRS ⑦ 준비 서류 13종 · 교육 서류 D-10~14 =====
def _prep_states(db, case_id):
    out = {}
    for e in (db.query(models.WorkflowEvent).filter_by(case_id=case_id, action="prep.item")
              .order_by(models.WorkflowEvent.created_at.asc(), models.WorkflowEvent.event_id.asc()).all()):
        p = e.payload or {}
        if p.get("item_key"):
            out[p["item_key"]] = dict(p, at=e.created_at.isoformat() if e.created_at else None, by=e.actor_id)
    return out


def _prep_notes(db, case_id):
    out = {}
    for e in (db.query(models.WorkflowEvent).filter_by(case_id=case_id, action="prep.note")
              .order_by(models.WorkflowEvent.created_at.asc()).all()):
        p = e.payload or {}
        if p.get("item_key"):
            out.setdefault(p["item_key"], []).append({"note": p.get("note"), "by": e.actor_id, "role": e.actor_type,
                                                       "at": e.created_at.isoformat() if e.created_at else None})
    return out


def _prep_items(db, c, lang="ko"):
    have = {e.item_key: e for e in db.query(models.SjphEvidence).filter_by(case_id=c.case_id)}
    st = _m._prep_states(db, c.case_id)
    notes = _m._prep_notes(db, c.case_id)
    logi = (c.scheme or "product") == "logistics"
    items = []
    for k, ko in _m.PREP_ITEMS:
        applicable = not (logi and k in _m.PREP_LOGISTICS_EXCLUDED)
        s = st.get(k, {})
        status = s.get("status") or ("pending_review" if k in have else "not_started")
        if not applicable:
            status = "not_applicable"
        items.append({"item_key": k, "label": _m._evidence_label(k, ko, lang), "applicable": applicable, "status": status,
                      "note": s.get("note") or "", "uploaded": k in have,
                      "filename": have[k].filename if k in have else None,
                      "document_id": have[k].document_id if k in have else None,
                      "updated_at": s.get("at"), "notes": notes.get(k, [])})
    app_items = [i for i in items if i["applicable"]]
    done = sum(1 for i in app_items if i["status"] in ("confirmed", "not_applicable"))
    return {"items": items, "applicable": len(app_items), "done": done,
            "complete": bool(app_items) and done == len(app_items),
            "completion": round(done / len(app_items) * 100) if app_items else 0}


@router.get("/cases/{case_id}/prep")
def prep_list(case_id: str, lang: str = Query("ko"), user=Depends(auth.get_current_user), db: Session = Depends(get_db)):
    """PRP-02/03 — 준비 서류 13종 상태(준비 전·검토 대기·보완 요청·확인 완료·해당 없음)."""
    c = _m._get_case(db, case_id, user)
    out = _m._prep_items(db, c, lang)
    out["education_consent"] = bool(nav8.latest_event(db, case_id, "education.consent"))
    return out


@router.patch("/cases/{case_id}/prep/{item_key}")
def prep_set_status(case_id: str, item_key: str, body: dict = None, user=Depends(auth.get_current_user), db: Session = Depends(get_db)):
    """항목 상태 변경 — 오디터: confirmed | revision_requested(사유 필수) | pending_review(되돌리기). 기업·컨설턴트: not_applicable(사유 필수) | pending_review."""
    c = _m._get_case(db, case_id, user)
    if item_key not in _m.PREP_KEYS:
        raise HTTPException(404, {"code": "BAD_ITEM_KEY"})
    b = dict(body or {})
    status = (b.get("status") or "").strip()
    note = (b.get("note") or "").strip()
    if status not in _m.PREP_STATUSES:
        raise HTTPException(422, {"code": "BAD_STATUS", "allowed": list(_m.PREP_STATUSES)})
    staff = user["role"] in ("auditor", "operator", "admin")
    if staff:
        if status not in ("confirmed", "revision_requested", "pending_review"):
            raise HTTPException(403, {"code": "STATUS_NOT_ALLOWED"})
        if status == "revision_requested" and not note:
            raise HTTPException(422, {"code": "REASON_REQUIRED"})
    else:
        if status not in ("not_applicable", "pending_review"):
            raise HTTPException(403, {"code": "STATUS_NOT_ALLOWED"})
        if status == "not_applicable" and not note:
            raise HTTPException(422, {"code": "REASON_REQUIRED"})
    sm.record_event(db, c, c.status, c.status, "prep.item", user["role"], user["uid"], {"item_key": item_key, "status": status, "note": note})
    if status == "revision_requested":
        for r in ("client", "consultant"):
            _m._notify(db, c, "prep.revision_requested", "준비 서류 보완 요청 — " + dict(_m.PREP_ITEMS).get(item_key, item_key), body=note, role=r)
    db.commit()
    return {"ok": True, "item_key": item_key, "status": status}


@router.post("/cases/{case_id}/prep/{item_key}/note")
def prep_note(case_id: str, item_key: str, body: dict = None,
              user=Depends(auth.require_roles("consultant", "auditor", "operator")), db: Session = Depends(get_db)):
    """PRP-04 컨설턴트 항목별 의견(오디터도 가능)."""
    c = _m._get_case(db, case_id, user)
    if item_key not in _m.PREP_KEYS:
        raise HTTPException(404, {"code": "BAD_ITEM_KEY"})
    note = ((body or {}).get("note") or "").strip()
    if not note:
        raise HTTPException(422, {"code": "NOTE_REQUIRED"})
    sm.record_event(db, c, c.status, c.status, "prep.note", user["role"], user["uid"], {"item_key": item_key, "note": note})
    db.commit()
    return {"ok": True}


@router.post("/cases/{case_id}/prep/complete")
def prep_complete(case_id: str, body: dict = None, user=Depends(auth.require_roles("auditor", "operator")), db: Session = Depends(get_db)):
    """PRP-05 — 모든 해당 항목 확인 완료 → [모의심사 완료·결과 통지] (서브 오디터 2인 확인 → D-16)."""
    c = _m._get_case(db, case_id, user)
    p = _m._prep_items(db, c)
    if not p["complete"]:
        raise HTTPException(409, {"code": "PREP_INCOMPLETE", "done": p["done"], "applicable": p["applicable"]})
    if nav8.formal_flow_on() and not nav8.latest_event(db, case_id, "education.consent"):
        raise HTTPException(409, {"code": "EDUCATION_CONSENT_REQUIRED"})
    payload = {"result": "pass", "reason": ((body or {}).get("note") or "").strip(), "source": "prep.complete"}
    pend = _m._two_person_gate(db, c, user, "mock_audit.decision", payload)
    if pend:
        return pend
    return _m._do_mock_audit_decide(db, c, user, payload)


EDU_DOCS = [("D-10", "supervisor_appointment", "할랄 슈퍼바이저 지정·교육 확인서"),
            ("D-11", "training_consent", "지정 교육 안내·이수 동의서"),
            ("D-12", "sjph_manual", "할랄 보증 시스템(SJPH) 매뉴얼"),
            ("D-13", "halal_policy_decl", "할랄 정책 선언서"),
            ("D-14", "mark_usage_consent", "할랄 인증마크 사용 규정 동의서")]


def _edu_text(code, title, c):
    co = c.company_name or ""
    rep = c.responsible_person or ""
    body = {
        "D-10": "%s 은(는) 할랄 슈퍼바이저를 지정하고 GL HAC 지정 교육을 이수하였음을 확인합니다.\n대표자: %s" % (co, rep),
        "D-11": "%s 은(는) GL HAC 지정 교육 안내를 받았으며 교육 이수에 동의합니다." % co,
        "D-12": "%s 의 할랄 보증 시스템(SJPH) 매뉴얼은 시스템에서 생성·관리됩니다(최신 버전은 SJPH 매뉴얼 문서 참조)." % co,
        "D-13": "%s 은(는) 생산·보관·유통 전 과정에서 할랄 기준을 준수할 것을 선언합니다.\n대표자: %s" % (co, rep),
        "D-14": "%s 은(는) 할랄 인증마크 사용 규정(BPJPH·GL HAC)을 준수하며 위반 시 사용 중지에 동의합니다." % co,
    }[code]
    return "■ %s %s\n\n%s\n\n발행: GL HAC · %s" % (code, title, body, date.today().isoformat())


@router.get("/cases/{case_id}/education-docs")
def education_docs(case_id: str, user=Depends(auth.get_current_user), db: Session = Depends(get_db)):
    """PRP-01 — 계약 후 배포되는 D-10~D-14 와 기업의 일괄 서명·동의 상태."""
    c = _m._get_case(db, case_id, user)
    consent = nav8.latest_event(db, case_id, "education.consent")
    docs = []
    for code, dt, title in _m.EDU_DOCS:
        g = (db.query(models.GeneratedDocument).filter_by(case_id=case_id, doc_type=dt)
             .order_by(models.GeneratedDocument.version.desc()).first())
        docs.append({"code": code, "doc_type": dt, "title": title, "gen_doc_id": g.gen_doc_id if g else None,
                     "status": g.status if g else "not_issued"})
    return {"docs": docs, "consented": bool(consent), "consent": (consent.payload or {}) if consent else None,
            "consented_at": consent.created_at.isoformat() if consent else None}


@router.post("/cases/{case_id}/education-docs/issue")
def education_docs_issue(case_id: str, user=Depends(auth.require_roles("operator", "consultant", "auditor")), db: Session = Depends(get_db)):
    """D-10~D-14 배포(생성) — 계약 체결(confirmed/signed) 후. 이미 있으면 그대로."""
    c = _m._get_case(db, case_id, user)
    ct = db.query(models.Contract).filter_by(case_id=case_id).first()
    if nav8.formal_flow_on() and (not ct or ct.status not in ("signed", "confirmed", "invoiced", "paid")):
        raise HTTPException(409, {"code": "CONTRACT_NOT_SIGNED"})
    made = []
    for code, dt, title in _m.EDU_DOCS:
        if dt == "sjph_manual":
            continue
        ex = db.query(models.GeneratedDocument).filter_by(case_id=case_id, doc_type=dt).first()
        if ex:
            continue
        g = _m._save_gendoc(db, c, dt, _m._edu_text(code, title, c), user, status="issued")
        made.append({"code": code, "gen_doc_id": g.gen_doc_id})
    sm.record_event(db, c, c.status, c.status, "education.issued", user["role"], user["uid"], {"made": made})
    _m._notify(db, c, "education.issued", "교육·매뉴얼 서류 배포 — 서명·동의가 필요합니다", body="D-10 ~ D-14 를 확인하고 한 번에 서명·동의해 주세요.", role="client")
    db.commit()
    return {"ok": True, "made": made}


@router.post("/cases/{case_id}/education-docs/consent")
def education_docs_consent(case_id: str, body: dict = None,
                           user=Depends(auth.require_roles("applicant", "penyelia_halal")), db: Session = Depends(get_db)):
    """PRP-01 — 기업이 D-10~D-14 를 한 번에 서명·동의(대표자 서명 data:image)."""
    c = _m._get_case(db, case_id, user)
    b = dict(body or {})
    name = (b.get("name") or "").strip()
    image = b.get("image")
    if b.get("agree") is not True:
        raise HTTPException(422, {"code": "AGREE_REQUIRED"})
    if not name or not (isinstance(image, str) and image.startswith("data:image/")):
        raise HTTPException(422, {"code": "NAME_AND_IMAGE_REQUIRED"})
    signed = []
    for code, dt, title in _m.EDU_DOCS:
        g = (db.query(models.GeneratedDocument).filter_by(case_id=case_id, doc_type=dt)
             .order_by(models.GeneratedDocument.version.desc()).first())
        if g:
            g.status = "signed"
            signed.append({"code": code, "gen_doc_id": g.gen_doc_id})
    if not signed:
        raise HTTPException(409, {"code": "DOCS_NOT_ISSUED"})
    at = datetime.utcnow().isoformat()
    sm.record_event(db, c, c.status, c.status, "education.consent", user["role"], user["uid"],
                    {"name": name, "signed": signed, "at": at, "image": image[:200000]})
    _m._notify(db, c, "education.consent", "교육·매뉴얼 서류 서명·동의 완료", body=name + " · " + str(len(signed)) + "건", role="auditor")
    db.commit()
    return {"ok": True, "signed": signed, "at": at}


@router.get("/cases/{case_id}/sjph-evidence")
def list_sjph_evidence(case_id: str, lang: str = Query("ko"),
                       user=Depends(auth.get_current_user), db: Session = Depends(get_db)):
    _m._get_case(db, case_id, user)
    have = {e.item_key: e for e in db.query(models.SjphEvidence).filter_by(case_id=case_id)}
    items = [{"item_key": k, "label": _m._evidence_label(k, ko, lang), "uploaded": k in have,
              "filename": have[k].filename if k in have else None,
              "document_id": have[k].document_id if k in have else None} for k, ko in _m.SJPH_EVIDENCE_ITEMS]
    up = sum(1 for i in items if i["uploaded"])
    return {"items": items, "uploaded": up, "total": len(_m.SJPH_EVIDENCE_ITEMS),
            "completion": round(up / len(_m.SJPH_EVIDENCE_ITEMS) * 100)}


@router.post("/cases/{case_id}/sjph-evidence")
def add_sjph_evidence(case_id: str, body: schemas.SjphEvidenceReq,
                      user=Depends(auth.require_roles("applicant", "penyelia_halal", "consultant")),
                      db: Session = Depends(get_db)):
    from ..intake import _ctype
    _m._get_case(db, case_id, user)
    if body.item_key not in ({k for k, _ in _m.SJPH_EVIDENCE_ITEMS} | _m.PREP_KEYS):
        raise HTTPException(422, {"code": "BAD_ITEM_KEY"})
    body.filename = intake._nfc(body.filename)
    b64 = _m._validate_upload(body.file_b64, body.filename)
    doc = models.DocumentAsset(case_id=case_id, filename=body.filename,
                                filename_en=_m._fn_en(body.filename), doc_type="sjph_evidence",
                               review_status="pending", content_b64=b64,
                               content_type=_ctype(body.filename))
    db.add(doc)
    db.flush()
    ex = db.query(models.SjphEvidence).filter_by(case_id=case_id, item_key=body.item_key).first()
    if ex:
        ex.filename, ex.document_id = body.filename, doc.document_id
    else:
        db.add(models.SjphEvidence(case_id=case_id, item_key=body.item_key,
                                   filename=body.filename, document_id=doc.document_id))
    if body.item_key in _m.PREP_KEYS:
        c = db.get(models.CaseApplication, case_id)
        sm.record_event(db, c, c.status, c.status, "prep.item", user["role"], user["uid"], {"item_key": body.item_key, "status": "pending_review", "note": ""})
    db.commit()
    _m.autoparse_enqueue(doc.document_id, keep_doc_type=True)
    return {"item_key": body.item_key, "ok": True}


# P2-5: 평가 항목별 오디터 판정(3-state) latest-wins — WorkflowEvent(action=evaluation.verdict)
HPAS_AUTO_ELEMENTS = ("commitment", "materials", "process", "product", "monitoring")
# 항목별 SJPH 증빙 키 매핑(증거카운트용)
_ELEMENT_EV_KEYS = {
    "commitment": ["halal_supervisor", "training"],
    "process": ["production_flow", "facility_layout"],
    "monitoring": ["internal_audit", "purchase_log", "receiving_log",
                   "usage_log", "production_log", "distribution_log"],
}


def _eval_verdicts(db, case_id):
    """행별 오디터 판정 latest-wins: element -> 'good'|'gap'|'fail'."""
    out = {}
    rows = (db.query(models.WorkflowEvent)
            .filter_by(case_id=case_id, action="evaluation.verdict")
            .order_by(models.WorkflowEvent.created_at.asc(),
                      models.WorkflowEvent.event_id.asc()).all())
    for ev in rows:
        p = ev.payload or {}
        if p.get("element"):
            out[p["element"]] = p.get("verdict")
    return out


@router.get("/cases/{case_id}/hpas-auto")
def hpas_auto(case_id: str, lang: str = Query("ko"),
              user=Depends(auth.get_current_user), db: Session = Depends(get_db)):
    """HPAS 5요소 자동 증빙 유도 (업로드/원재료/제품/매트릭스/SJPH증빙에서) — 설계 G3.
    P2-5: status(ok/gap 하위호환 유지)에 더해 3-state(state3: good/gap/fail, 오디터 판정 우선),
    항목별 증거카운트(evidence_docs 📎 / evidence_media 🎥) 제공."""
    c = _m._get_case(db, case_id, user)
    pen = db.query(models.PenyeliaHalal).filter_by(org_id=c.org_id, status="active").count() > 0
    mats = db.query(models.Material).filter_by(case_id=case_id).all()
    bad = [m for m in mats if m.screen_result in ("BLOCK", "NEEDS_EVIDENCE")]
    prods = db.query(models.Product).filter_by(case_id=case_id).count()
    photos = db.query(models.DocumentAsset).filter_by(case_id=case_id, doc_type="product_photo").count()
    vids = (db.query(models.DocumentAsset)
            .filter(models.DocumentAsset.case_id == case_id,
                    models.DocumentAsset.content_type.like("video/%")).count())
    mat_ev = sum(1 for m in mats if m.evidence_provided)
    sev = {e.item_key for e in db.query(models.SjphEvidence).filter_by(case_id=case_id)}
    verdicts = _m._eval_verdicts(db, case_id)
    quant_verdict = _m._case_quant_verdict(db, case_id)

    def st(cond):
        return "ok" if cond else "gap"

    def ev_docs(el):
        if el == "materials":
            return mat_ev
        if el == "product":
            return photos
        return sum(1 for k in _m._ELEMENT_EV_KEYS.get(el, []) if k in sev)

    def ev_media(el):
        return vids if el in ("product", "process") else 0

    def merge3(el, det):   # 오디터 판정 우선, 없으면 자동판정(ok→good, gap→gap)
        v = verdicts.get(el)
        if el == "materials":
            if quant_verdict == "fail":
                return "fail"
            if quant_verdict == "review":
                return "fail" if v == "fail" else "gap"
        if v in ("good", "gap", "fail"):
            return v
        return "good" if det == "ok" else "gap"

    # HPAS 5요소 라벨·판정근거 — 심사자가 화면에서 읽는 문구다.
    _hl = _m._HPAS_L10N.get((lang or "ko").lower()) or _m._HPAS_L10N["ko"]
    base = [
        ("commitment", _hl["commitment"], st(pen and "halal_supervisor" in sev), _hl["r_commitment"]),
        ("materials", _hl["materials"], st(bool(mats) and not bad and quant_verdict not in ("fail", "review")),
         _hl["r_materials"] % len(bad)),
        ("process", _hl["process"], st("production_flow" in sev), _hl["r_process"]),
        ("product", _hl["product"], st(prods > 0 and photos > 0), _hl["r_product"] % (prods, photos)),
        ("monitoring", _hl["monitoring"], st("internal_audit" in sev), _hl["r_monitoring"]),
    ]
    elements = [{"element": el, "label": lab, "status": det, "reason": rsn,
                 "state3": merge3(el, det), "verdict": verdicts.get(el),
                 "evidence_docs": ev_docs(el), "evidence_media": ev_media(el)}
                for el, lab, det, rsn in base]
    ok = sum(1 for e in elements if e["status"] == "ok")
    good = sum(1 for e in elements if e["state3"] == "good")
    fail = sum(1 for e in elements if e["state3"] == "fail")
    return {"elements": elements, "auto_completion": round(ok / 5 * 100),
            "good": good, "gap": 5 - good - fail, "fail": fail}


@router.post("/cases/{case_id}/evaluation/verdict")
def evaluation_verdict(case_id: str, body: dict = None,
                       user=Depends(auth.require_roles("auditor", "operator")),
                       db: Session = Depends(get_db)):
    """P2-5: 평가 항목 행별 오디터 판정(good/gap/fail) 저장(WorkflowEvent latest-wins) +
    부적합/보완 시 시정조치(CAR) 자동생성(finding_id='eval:{element}', CorrectiveAction 흐름 재사용)."""
    body = body or {}
    el = str(body.get("element") or "").strip()
    vd = str(body.get("verdict") or "").strip()
    if el not in _m.HPAS_AUTO_ELEMENTS:
        raise HTTPException(422, {"code": "BAD_ELEMENT"})
    if vd not in ("good", "gap", "fail"):
        raise HTTPException(422, {"code": "BAD_VERDICT"})
    c = _m._get_case(db, case_id, user)
    sm.record_event(db, c, c.status, c.status, "evaluation.verdict", user["role"], user["uid"],
                    {"element": el, "verdict": vd})
    car_id = None
    if vd in ("gap", "fail"):
        fid = "eval:" + el
        ex = (db.query(models.CorrectiveAction)
              .filter(models.CorrectiveAction.case_id == case_id,
                      models.CorrectiveAction.finding_id == fid,
                      models.CorrectiveAction.status.in_(("submitted", "rejected"))).first())
        if ex:
            car_id = ex.id
        else:
            car = models.CorrectiveAction(
                case_id=case_id, finding_id=fid,
                description="[자동생성] 평가 항목 '%s' %s 판정 — 시정조치 필요"
                            % (el, "부적합" if vd == "fail" else "보완"),
                status="submitted", submitted_by=user["uid"])
            db.add(car)
            db.flush()
            car_id = car.id
    # P2 훅: 5요소 최신 판정이 전부 good이면(가드=미해결 major NC 검사) 최종패키지 준비로 자동 전진
    if vd == "good":
        latest = {}
        for ev in (db.query(models.WorkflowEvent)
                   .filter_by(case_id=case_id, action="evaluation.verdict")
                   .order_by(models.WorkflowEvent.created_at.asc()).all()):
            p = ev.payload or {}
            if p.get("element"):
                latest[p["element"]] = p.get("verdict")
        latest[el] = vd
        if all(latest.get(k) == "good" for k in _m.HPAS_AUTO_ELEMENTS):
            _m._auto_advance(db, c, "final_package_preparation", user, "evaluation.complete.auto")
    db.commit()
    return {"element": el, "verdict": vd, "car_id": car_id}


@router.get("/cases/{case_id}/doc-checklist")
def doc_checklist(case_id: str, lang: str = Query("ko"),
                  user=Depends(auth.get_current_user), db: Session = Depends(get_db)):
    c = _m._get_case(db, case_id, user)
    from ..intake import (REQUIRED_DOCS, REQUIRED_DOCS_LOGISTICS, doc_requirements,
                        requirement_text, exempt_text)
    base_types = (REQUIRED_DOCS_LOGISTICS if (c.scheme or "product") == "logistics"
                  else REQUIRED_DOCS)   # 체크리스트 행도 scheme 을 따른다
    # 서류명·요건·면제사유를 읽는 사람 언어로. 표는 있었는데 늘 한국어를 골랐다.
    DOC_KO = _m._intake_doc_names(lang)
    _L = lambda k: _m._CHECKLIST_L10N.get(k, {}).get((lang or "ko").lower(), k)
    # 필수 서류는 신청 경로와 관할·규모에 따라 다르다. 목록에서 빼더라도 행은 남겨
    # '해당 없음'으로 사유와 함께 보여준다 — 조용히 사라지면 심사자가 빠뜨린 것인지
    # 면제인지 구분할 수 없다.
    _rq = doc_requirements(c.pathway, (c.profile_ext or {}).get("country"), c.is_msme,
                           scheme=c.scheme, logistics_scope=c.logistics_scope,
                           sector=(c.profile_ext or {}).get("sector"))
    _req, _na, _alt = _rq["required"], _rq["not_applicable"], _rq["alt"]
    docs = db.query(models.DocumentAsset).filter_by(case_id=case_id).all()
    by_type = {}
    for d in docs:
        by_type.setdefault(d.doc_type, []).append(
            {"document_id": d.document_id, "filename": d.filename, "review_status": d.review_status,
             "review_note": d.review_note,
             "readable": _m._document_content_ok(d),
             "error": (d.fields or {}).get("_ocr_error") or (d.fields or {}).get("_llm_error")})
    # 시스템이 생성한 산출물도 제출물로 인정한다. SJPH 매뉴얼은 이 플랫폼이 만들어 내는
    # 정식 문서(GeneratedDocument)인데, DocumentAsset만 보면 정작 자기가 생성한 매뉴얼을
    # '미제출'로 표시하게 된다. 다만 무엇으로 충족됐는지는 source로 드러낸다(업로드와 구분).
    gen = {}
    for g in (db.query(models.GeneratedDocument).filter_by(case_id=case_id)
              .order_by(models.GeneratedDocument.version.desc()).all()):
        gen.setdefault(g.doc_type, g)
    checklist = []
    for dt in base_types:
        files = by_type.get(dt, [])
        non_rejected = [x for x in files if x["review_status"] != "rejected" and x["readable"]]
        satisfied = bool(non_rejected)
        source = _L("업로드 파일") if satisfied else None
        g = gen.get(dt)
        if not satisfied and g is not None:
            satisfied = True
            source = "%s v%s · %s" % (_L("생성 문서"), g.version, g.status)
        # 미제출(파일 없음) vs 반려(제출됐으나 전부 반려=내용 부족) 구분
        status = "ok" if satisfied else (
            "unreadable" if any(x["review_status"] != "rejected" for x in files)
            else "rejected" if files else "missing")
        row = {"doc_type": dt, "doc_type_ko": DOC_KO.get(dt, dt), "satisfied": satisfied,
               "files": files, "file_count": len(files), "status": status,
               "source": source, "applicable": True,
               "requirement": requirement_text(dt, lang), "required": dt in _req}
        if dt in _na:                       # 이 경로에서 요구되지 않는 서류
            row.update({"applicable": False, "status": "not_applicable",
                        "required": False, "na_reason": exempt_text(_na[dt], lang)})
        checklist.append(row)
    # 필수 외 실제 업로드된 문서 유형(기타·공급사선언·성적서 등)도 포함 — 전체 파일 표출
    for dt, files in by_type.items():
        if dt in base_types:
            continue
        satisfied = any(x["review_status"] != "rejected" and x["readable"] for x in files)
        status = "ok" if satisfied else (
            "rejected" if all(x["review_status"] == "rejected" for x in files) else "unreadable")
        checklist.append({"doc_type": dt, "doc_type_ko": DOC_KO.get(dt, dt), "satisfied": satisfied,
                          "files": files, "file_count": len(files), "status": status,
                          "requirement": requirement_text(dt, lang), "required": False})
    # 공급사 할랄 인증서는 '원본 서류'가 없어도 인증번호는 확보돼 있을 수 있다.
    # 오디터가 대조할 대상이 몇 건인지 함께 보여야 '자료가 전무하다'는 오해가 안 생긴다.
    _cn = (db.query(models.Material)
           .filter(models.Material.case_id == case_id,
                   models.Material.cert_no.isnot(None), models.Material.cert_no != "").count())
    for _c in checklist:
        if _c["doc_type"] == "halal_certificate" and _cn:
            _c["cert_no_on_file"] = _cn
            _c["note"] = _L(_m._CERT_NO_NOTE) % _cn
            # 자기선언 경로는 인증번호 자체가 제출물이다(BPJPH가 직접 대조).
            # 무엇으로 갈음했는지 source에 남겨 업로드 충족과 구분한다.
            _a = _alt.get("halal_certificate")
            if _a and not _c["satisfied"] and _a["by"] == "supplier_cert_no":
                _c.update({"satisfied": True, "status": "ok",
                           "source": "공급사 인증번호 %d건 · %s" % (_cn, _a["note"])})
    missing = [{
        "doc_type": c["doc_type"], "doc_type_ko": c["doc_type_ko"], "status": c["status"],
        "file_count": c["file_count"], "requirement": c["requirement"],
        "note": c.get("note"), "cert_no_on_file": c.get("cert_no_on_file"),
        "reason": ("서류가 제출되지 않았습니다 (파일 없음)"
                   if c["status"] == "missing"
                   else "제출됐으나 본문을 판독하지 못함 — 재처리 또는 원본 교체가 필요합니다"
                   if c["status"] == "unreadable"
                   else "제출됐으나 반려됨 — 내용 보완이 필요합니다"),
    } for c in checklist if c.get("required") and not c["satisfied"]]
    return {"checklist": checklist, "missing": missing, "complete": len(missing) == 0}


@router.post("/materials/{material_id}/screen")
def screen_material(material_id: str, user=Depends(auth.get_current_user), db: Session = Depends(get_db)):
    m = db.get(models.Material, material_id)
    if not m:
        raise HTTPException(404, {"code": "MATERIAL_NOT_FOUND"})
    _m._get_case(db, m.case_id, user)  # P0-2 조직격리
    r = _m._screen_reviewed_material(db, m)
    db.commit()
    return r




_EXPORTED = [
    k for k in list(globals())
    if k not in _PRE_KEYS and not k.startswith("__") and k not in ("_EXPORTED",)
]


def _export_to_main():
    g = globals()
    for k in _EXPORTED:
        if k not in _m.__dict__:
            _m.__dict__[k] = g[k]
