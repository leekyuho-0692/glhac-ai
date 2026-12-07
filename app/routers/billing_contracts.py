"""Domain router extracted from app/main.py (billing_contracts)."""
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

# ── 계약 큐(승인 이관) 워크플로 — 수정요청 001 P2. 역할별 상태 전이. ──
_CONTRACT_QUEUE_PREV = {"requested": "none", "sent": "requested", "received": "sent", "signing": "received"}


@router.post("/cases/{case_id}/contract/request")
def contract_request(case_id: str, user=Depends(auth.require_roles("applicant", "client", "consultant")), db: Session = Depends(get_db)):
    """① 계약 신청(클라이언트) — Contract(status=requested) 생성. 관리자 승인 큐로 이관."""
    c = _m._get_case(db, case_id, user)
    _m._assert_case_open(c)   # 종결 케이스 쓰기 차단(R1-1)
    ct = db.query(models.Contract).filter_by(case_id=case_id).first()
    if not ct:
        ct = models.Contract(case_id=case_id, org_id=c.org_id, party_a=c.company_name,
                             effective_date=str(datetime.utcnow().date()), status="requested")
        db.add(ct)
    elif ct.status in ("draft", "none", None):
        ct.status = "requested"
    _m._audit(db, user, "contract.request", "contract", ct.contract_id, case_id, {}, commit=False)
    sm.record_event(db, c, c.status, c.status, "contract.request", user["role"], user["uid"], {})
    _m._notify(db, c, "contract.request", role="operator",
            msg=("contract.request", {"company": c.company_name or case_id[:8]}))
    db.commit()
    return {"status": ct.status}


@router.post("/cases/{case_id}/contract/approve")
def contract_approve(case_id: str, body: dict = None, user=Depends(auth.require_roles("operator")), db: Session = Depends(get_db)):
    """② 승인·계약서 발송(관리자) — 계약서 생성 + status=sent. 클라이언트 접수 큐로 이관."""
    c = _m._get_case(db, case_id, user)
    # SRS FRM-05: 흐름 스위치가 켜져 있으면 정식 신청 접수 확인 전에는 견적·계약서를 발송하지 않는다
    if nav8.formal_flow_on() and nav8.formal_state(db, case_id) != "accepted":
        raise HTTPException(409, {"code": "FORMAL_NOT_ACCEPTED", "hint": "정식 인증 신청서 접수 확인 후 발송할 수 있습니다."})
    b = dict(body or {})
    q = _m._latest_quote(db, case_id)
    if b.get("fee") in (None, "") and q:          # D-07 견적 총액을 계약 금액으로
        b["fee"] = q.get("total")
    contract, gendoc = _m._gen_contract_core(db, c, b, user, status="sent")
    _m._audit(db, user, "contract.approve", "contract", contract.contract_id, case_id, {}, commit=False)
    sm.record_event(db, c, c.status, c.status, "contract.approve", user["role"], user["uid"],
                    {"contract_no": contract.contract_no})
    _m._notify(db, c, "contract.approve", role="client",
            msg=("contract.approve", {"contract_no": contract.contract_no or ""}))
    db.commit()
    return {"contract_id": contract.contract_id, "contract_no": contract.contract_no, "status": contract.status}


@router.post("/cases/{case_id}/contract/receive")
def contract_receive(case_id: str, user=Depends(auth.require_roles("applicant", "client", "consultant")), db: Session = Depends(get_db)):
    """③ 계약서 접수·확인(클라이언트) — sent→received. 오디터 서명요청 큐로 이관."""
    c = _m._get_case(db, case_id, user)
    ct = db.query(models.Contract).filter_by(case_id=case_id).first()
    if not ct or ct.status not in ("sent", "issued"):
        raise HTTPException(409, {"code": "CONTRACT_NOT_SENT", "detail": "관리자 승인·발송 후 접수할 수 있습니다."})
    ct.status = "received"
    _m._audit(db, user, "contract.receive", "contract", ct.contract_id, case_id, {}, commit=False)
    sm.record_event(db, c, c.status, c.status, "contract.receive", user["role"], user["uid"], {})
    _m._notify(db, c, "contract.receive", role="auditor",
            msg=("contract.receive", {"company": c.company_name or ""}))
    db.commit()
    return {"status": ct.status}


@router.post("/cases/{case_id}/contract/request-signature")
def contract_request_signature(case_id: str, user=Depends(auth.require_roles("auditor")), db: Session = Depends(get_db)):
    """④ 서명 요청(오디터) — received→signing. 이후 양자(A 고객/B GLHAC) 전자서명 진행."""
    c = _m._get_case(db, case_id, user)
    ct = db.query(models.Contract).filter_by(case_id=case_id).first()
    if not ct or ct.status not in ("received",):
        raise HTTPException(409, {"code": "CONTRACT_NOT_RECEIVED", "detail": "클라이언트 접수·확인 후 서명 요청이 가능합니다."})
    ct.status = "signing"
    _m._audit(db, user, "contract.request_signature", "contract", ct.contract_id, case_id, {}, commit=False)
    sm.record_event(db, c, c.status, c.status, "contract.request_signature", user["role"], user["uid"], {})
    _m._notify(db, c, "contract.sign_request", role="client",
            msg=("contract.sign_request", {"company": c.company_name or ""}))
    db.commit()
    return {"status": ct.status}


# 계약 큐 반려(되돌리기) — 수정요청 001 P4. 현재 단계를 이전 단계로 되돌리고 사유 기록.
_CONTRACT_RETURN_PREV = {"requested": "draft", "sent": "requested", "received": "sent",
                         "signing": "received", "signed": "signing", "confirmed": "signed"}
_CONTRACT_QUEUE_OWNER = {"requested": "operator", "draft": "client", "sent": "client", "issued": "client",
                         "received": "auditor", "signing": "client", "signed": "operator"}


@router.post("/cases/{case_id}/contract/return")
def contract_return(case_id: str, body: dict = None,
                    user=Depends(auth.require_roles("applicant", "client", "consultant", "auditor", "operator")),
                    db: Session = Depends(get_db)):
    """계약 큐 반려 — 현재 단계를 이전 단계로 되돌림 + 사유 기록. 이전 담당 역할에 알림."""
    c = _m._get_case(db, case_id, user)
    ct = db.query(models.Contract).filter_by(case_id=case_id).first()
    if not ct:
        raise HTTPException(404, {"code": "CONTRACT_NOT_FOUND"})
    prev = _m._CONTRACT_RETURN_PREV.get(ct.status)
    if not prev:
        raise HTTPException(409, {"code": "CANNOT_RETURN", "detail": "현재 단계에서는 반려할 수 없습니다."})
    reason = ((body or {}).get("reason") or "").strip()
    frm = ct.status
    ct.status = prev
    _m._audit(db, user, "contract.return", "contract", ct.contract_id, case_id,
           {"from": frm, "to": prev, "reason": reason}, commit=False)
    sm.record_event(db, c, c.status, c.status, "contract.return", user["role"], user["uid"],
                    {"from": frm, "to": prev, "reason": reason})
    # 반려 사유는 사람이 쓴 글이라 번역하지 않는다 — 제목만 카탈로그로 간다.
    _m._notify(db, c, "contract.return",
            body=("반려 사유: " + reason) if reason else "계약이 이전 단계로 반려되었습니다.",
            role=_m._CONTRACT_QUEUE_OWNER.get(prev, "operator"),
            msg=("contract.return", {"company": c.company_name or ""}))
    db.commit()
    return {"status": ct.status, "from": frm, "reason": reason}


@router.get("/cases/{case_id}/contract/pdf")
def get_contract_pdf(case_id: str, user=Depends(auth.get_current_user), db: Session = Depends(get_db)):
    """Contract PDF — 기준 양식(FORM 4.1-HCB-GL HAC) 원본에 실데이터 오버레이(SJPH 매뉴얼과 동일 원칙).
    원본 PDF가 없는 환경에서만 기존 리치 렌더러로 폴백."""
    from fastapi.responses import Response
    c = _m._get_case(db, case_id, user)
    ct = db.query(models.Contract).filter_by(case_id=case_id).first()
    if not ct:
        raise HTTPException(404, {"code": "CONTRACT_NOT_FOUND"})
    products = (db.query(models.Product).filter(models.Product.product_id.in_(ct.product_ids)).all()
                if ct.product_ids else db.query(models.Product).filter_by(case_id=case_id).all())
    try:
        pdf = _m._contract_overlay_pdf(db, c, ct, products)
    except Exception as e:  # noqa: BLE001
        log.warning("contract 양식 오버레이 실패, 리치 렌더러 폴백: %s", e)
        pdf = _m._contract_rich_pdf(db, c, ct, products)
    return Response(content=pdf, media_type="application/pdf",
                    headers={"Content-Disposition": "attachment; filename=contract_%s.pdf" % case_id[:8]})


def _guess_scope_category(name, category):
    """계약서 범위 판정용 카테고리 정규화 — category가 있으면 그대로, 없으면 제품명 키워드로 추정."""
    c = str(category or "").lower()
    if any(k in c for k in ("food", "식품", "snack", "스낵")): return "food"
    if any(k in c for k in ("beverage", "음료", "drink")): return "beverage"
    if any(k in c for k in ("drug", "pharma", "의약", "약")): return "drug"
    if any(k in c for k in ("cosmet", "화장")): return "cosmetic"
    if any(k in c for k in ("good", "생활", "소비재")): return "goods"
    n = str(name or "").lower()
    if any(k in n for k in ("음료", "beverage", "drink", "주스", "juice", "차 ", " tea", "워터", "water")): return "beverage"
    if any(k in n for k in ("샴푸", "로션", "크림", "화장", "cosmet", "soap", "비누", "lotion", "cream", "shampoo")): return "cosmetic"
    if any(k in n for k in ("의약", "정제", "캡슐", "tablet", "capsule", "pharma")): return "drug"
    if any(k in n for k in ("스낵", "snack", "과자", "keripik", "칩", "chip", "젤리", "gummy", "구미", "라면", "noodle", "빵", "면", "food", "식품", "소스", "sauce")): return "food"
    return "food"   # 제조 식품 기본값(가장 흔함)


CONTRACT_TEMPLATE_PDF = os.path.join(os.path.dirname(_m.__file__), "assets", "GLHAC_Contract_Form_4.1.pdf")
CONTRACT_SCOPE_LABELS = [("Foods", "food"), ("Beverages", "beverage"),
                         ("Drugs/Pharmaceuticals", "drug"), ("Cosmetics", "cosmetic"),
                         ("Use Goods", "goods")]


def _contract_overlay_pdf(db, c, ct, products):
    """기준 양식 원본 PDF의 빈칸 위치에 실데이터를 그려 넣는다(좌표는 FORM 4.1 실측)."""
    import fitz
    from datetime import date as _date
    doc = fitz.open(_m.CONTRACT_TEMPLATE_PDF)
    # 표지(1p) 상단에 bismillah 오버레이 — 원본 양식엔 아랍어가 없어 추가(insert_htmlbox shaping+RTL)
    try:
        _css = ("@font-face{font-family:ar;src:url('%s')} "
                "*{font-family:ar;font-size:15px;direction:rtl;text-align:center;color:#0a3d20}"
                % _m._ARABIC_FONT)
        doc[0].insert_htmlbox(fitz.Rect(106, 16, 506, 44), _m.BISMILLAH_AR, css=_css)
    except Exception:  # noqa: BLE001
        pass
    FS, COL = 9, (0, 0, 0.55)   # 채워넣는 값은 파란색으로 구분
    ed = str(ct.effective_date or "")[:10]
    y, m, dd = (ed.split("-") + ["", "", ""])[:3] if "-" in ed else ("", "", "")

    def put(page, x, y0, text, size=FS):
        if text:
            page.insert_text((x, y0), str(text), fontname="helv", fontsize=size, color=COL)

    # ── page 2: NO / 날짜 / Party A / 표준·범위 체크 / 제품 리스트 (좌표=FORM 4.1 실측, baseline 보정) ──
    p2 = doc[1]
    put(p2, 234, 172, ct.contract_no or "")                             # NO 밑줄 위
    put(p2, 124, 215, y); put(p2, 220, 215, m); put(p2, 260, 215, dd)   # 년/월/일 밑줄 위(x116-158/212-249/252-289, baseline 218)
    put(p2, 135, 254, ct.party_a or c.company_name or "")               # Party A 밑줄
    # SECTION 1 표준 체크(SJPH) — 'Indonesia...(SJPH)' 행 좌측 칸(x≈115, y≈372)
    std = (ct.standard or "SJPH")
    if "SJPH" in std.upper() or "SISTEM" in std.upper():
        p2.insert_text((113, 373), "X", fontname="helv", fontsize=11, color=COL)
    # SECTION 2 범위 체크 — Foods/Beverages/Drugs/Cosmetics/Use Goods 행 좌측 칸(x≈115)
    scope = set(str(x).lower() for x in (ct.scope or []))
    scope |= {_m._guess_scope_category(p.name, p.category) for p in products}
    rowY = {"food": 468, "beverage": 490, "drug": 510, "cosmetic": 530, "goods": 551}
    for lbl, key in _m.CONTRACT_SCOPE_LABELS:
        if any(key in s or lbl.lower().split("/")[0] in s for s in scope):
            p2.insert_text((113, rowY[key]), "X", fontname="helv", fontsize=11, color=COL)
    # SECTION 2 #3 제품 리스트 a~e (밑줄 위, y 596..655)
    for i, prod in enumerate(products[:5]):
        put(p2, 150, 596 + int(round(i * 14.7)), prod.name or "")

    # ── page 3: 제품 f~h(6~8번째, y 147..176) + 공장 주소 ──
    p3 = doc[2]
    for i, prod in enumerate(products[5:8]):
        put(p3, 150, 147 + int(round(i * 14.7)), prod.name or "")
    facs = _m._case_facilities(db, c)
    for i, f in enumerate(facs[:2]):
        addr = " ".join(x for x in [getattr(f, "name", None), f.address, f.city, f.country] if x)
        put(p3, 150, 219 + int(round(i * 14.5)), addr)

    # ── page 5: 서명 블록(GL HAC 측 · Party B 대표) ──
    p5 = doc[4]
    sigs = ct.signatures or []
    sb = next((s for s in sigs if s.get("party") == "B"), None)
    sa = next((s for s in sigs if s.get("party") == "A"), None)
    if sb:
        put(p5, 290, 305, sb.get("name") or "")           # GL HAC printed name
        if sb.get("signed_at"):
            put(p5, 290, 341, str(sb["signed_at"])[:10])
    put(p5, 250, 379, ct.party_a or c.company_name or "")  # CLIENT company name in "on behalf of"
    if sa:
        put(p5, 290, 417, sa.get("name") or "")

    # ── page 8: Annex 2 요금표 — Client Company Name([Full Legal Name...] 자리)만 채움.
    #    요금표 본문은 원본에 상세 인쇄되어 있으므로 덮지 않는다. 계약 총액은 통화 라벨 옆에 병기.
    p8 = doc[7]
    # 원본의 placeholder [Full Legal Name...]를 흰 사각형으로 가리고 실명 기입
    p8.draw_rect(fitz.Rect(246, 144, 555, 162), color=None, fill=(1, 1, 1))
    put(p8, 248, 156, ct.party_a or c.company_name or "")
    cur = ct.currency or "KRW"
    p8.draw_rect(fitz.Rect(318, 181, 560, 200), color=None, fill=(1, 1, 1))   # [KRW / USD] (Select one...) 전체 가림
    put(p8, 322, 194, cur + (" (계약총액 %s)" % _m.BILLING_FMT(ct.fee) if ct.fee else ""))

    out = doc.tobytes()
    doc.close()
    return out


def BILLING_FMT(v):
    try:
        return "{:,.0f}".format(float(v))
    except (TypeError, ValueError):
        return str(v)


def _contract_rich_pdf(db, c, ct, products):
    """폴백 — 원본 양식 PDF 부재 시 코드 렌더. bytes 반환."""
    blocks = []
    _logo = os.path.join(os.path.dirname(_m.__file__), "assets", "glhac_logo.png")
    if os.path.exists(_logo):
        try:
            with open(_logo, "rb") as _lf:
                blocks.append({"type": "image", "data": _lf.read(), "width": 150})
        except Exception:  # noqa: BLE001
            pass
    blocks += [
        {"type": "heading", "text": "HALAL CERTIFICATION AGREEMENT · FORM 4.1-HCB-GL HAC", "level": 1},
        {"type": "kv", "label": "NO", "value": ct.contract_no or ""},
        {"type": "kv", "label": "Effective Date", "value": ct.effective_date or ""},
        {"type": "kv", "label": "Party A", "value": ct.party_a or ""},
        {"type": "kv", "label": "Party B", "value": "Halal Certification Body (HCB) GL HAC Korea"},
        {"type": "heading", "text": "SECTION 1 · Halal Standard", "level": 2},
        {"type": "para", "text": "Party A는 다음 할랄인증 기준을 준수한다: " + (ct.standard or "SJPH")},
        {"type": "heading", "text": "SECTION 2 · Scope of Certification", "level": 2},
        {"type": "para", "text": "인증 범위: " + (", ".join(ct.scope or []) or "-")},
        {"type": "table", "headers": ["No", "Product", "Category"],
         "rows": [[i + 1, p.name, p.category or "-"] for i, p in enumerate(products)], "widths": [0.12, 0.55, 0.33]},
    ]
    for heading, body in _m.CONTRACT_STATIC_SECTIONS:
        blocks.append({"type": "heading", "text": heading, "level": 2})
        blocks.append({"type": "para", "text": body})
    blocks.append({"type": "heading", "text": "SECTION 6 · Service Fee", "level": 2})
    blocks.append({"type": "kv", "label": "Fee", "value": (("%s %s" % (ct.fee, ct.currency)) if ct.fee else "별도 청구서")})
    blocks.append({"type": "spacer", "h": 10})
    sigs = ct.signatures or []
    slots = []
    for role, party in [("For GL HAC", "B"), ("For CLIENT (" + (ct.party_a or "") + ")", "A")]:
        match = next((s for s in sigs if s.get("party") == party), None)
        slots.append({"role": role, "name": (match.get("name", "") if match else ""),
                      "signed": bool(match and match.get("signed_at"))})
    blocks.append({"type": "signature", "slots": slots})
    return _m._render_pdf_rich("Halal Certification Agreement", blocks, subtitle=ct.party_a,
                            footer="GL-HAC AI · Contract " + (ct.contract_no or ""))


@router.get("/cases/{case_id}/contract")
def get_contract(case_id: str, user=Depends(auth.get_current_user), db: Session = Depends(get_db)):
    """계약 진행 상태 조회 — 계약 단계 화면(진행 표시)용. 계약+서명 상태."""
    _m._get_case(db, case_id, user)
    ct = (db.query(models.Contract).filter_by(case_id=case_id)
          .order_by(models.Contract.created_at.desc()).first())
    if not ct:
        return {"exists": False}
    sigs = ct.signatures or []
    return {"exists": True, "contract_id": ct.contract_id, "contract_no": ct.contract_no,
            "status": ct.status, "fee": ct.fee, "currency": _m._case_currency(db, case_id),
            "effective_date": ct.effective_date,
            "signed_a": any(s.get("party") == "A" for s in sigs),
            "signed_b": any(s.get("party") == "B" for s in sigs),
            "signatures": sigs}


# 서명 가능한 계약 상태 — issued(직접 생성)·sent/received/signing(승인 큐 경로). 한쪽만 서명한 동안은 상태가 유지된다.
_CONTRACT_SIGNABLE = {"issued", "sent", "received", "signing"}


@router.post("/contracts/{contract_id}/sign")
def sign_contract(contract_id: str, party: str = "A", name: str = "",
                  user=Depends(auth.get_current_user), db: Session = Depends(get_db)):
    """계약 서명 기록 — party A(고객)/B(GL HAC). 양측 서명 완료 시 status=signed."""
    ct = db.get(models.Contract, contract_id)
    if not ct:
        raise HTTPException(404, {"code": "CONTRACT_NOT_FOUND"})
    # 케이스 접근 검사가 없어 다른 조직 신청자도 계약 id 만 알면 갑(A) 서명을 남길 수 있었다(IDOR, 감사 K3).
    _m._get_case(db, ct.case_id, user)
    # 발행·발송된 계약만 서명한다 — 초안·신청 단계에서 서명이 들어가면 승인 큐를 건너뛴다(감사 K3).
    if ct.status not in _m._CONTRACT_SIGNABLE:
        raise HTTPException(409, {"code": "CONTRACT_NOT_SIGNABLE", "status": ct.status,
                                  "detail": "현재 상태(%s)에서는 서명할 수 없습니다" % ct.status})
    # SRS CTR-03: 갑(A)=인증기업, 을(B)=GL HAC 관리자. 컨설턴트는 참조일 뿐 서명 권한 없음.
    party = (party or "A").upper()
    if user["role"] == "consultant":
        raise HTTPException(403, {"code": "CONSULTANT_CANNOT_SIGN"})
    if party == "A" and user["role"] not in ("applicant", "penyelia_halal", "client", "admin"):
        raise HTTPException(403, {"code": "NOT_PARTY_A"})
    if party == "B" and user["role"] not in ("operator", "admin"):
        raise HTTPException(403, {"code": "NOT_PARTY_B"})
    if any(s.get("party") == party for s in (ct.signatures or [])):
        raise HTTPException(409, {"code": "ALREADY_SIGNED", "party": party})
    sigs = list(ct.signatures or [])
    sigs.append({"party": party, "name": name, "title": "", "signed_at": str(datetime.utcnow())})
    ct.signatures = sigs
    if any(s.get("party") == "A" for s in sigs) and any(s.get("party") == "B" for s in sigs):
        ct.status = "signed"
        # SRS CTR-04: 체결 → D-09 전자서명 확인서 · 관리자 확인(confirmed) · 회차 청구 생성 · 체결 고지(자동 설정 시)
        import json as _json
        _c = db.get(models.CaseApplication, ct.case_id)
        _settings = _m._billing_settings(db, user.get("org_id") if user["role"] in ("operator", "admin") else _c.org_id)
        _g = _m._save_gendoc(db, _c, "esign_certificate", _json.dumps({"doc": "D-09", "title": "전자서명 확인서", "contract_no": ct.contract_no,
                          "company_name": _c.company_name, "signatures": sigs, "signed_at": str(datetime.utcnow())}, ensure_ascii=False), user, status="final")
        ct.status = "confirmed"
        inst = _m._create_installments(db, _c, ct, _settings, user)
        sm.record_event(db, _c, _c.status, _c.status, "contract.signed", user["role"], user["uid"],
                        {"contract_no": ct.contract_no, "esign_doc_id": _g.gen_doc_id, "installments": inst})
        if _settings.get("auto_notice_contract"):
            _m._send_notice(db, _c, "contract_signed", user, auto=True)
        _sc = db.query(models.CaseApplication).filter_by(case_id=ct.case_id).first()
        if _sc:
            _m._notify(db, _sc, "contract.signed", role="operator",
                    msg=("contract.signed", {"contract_no": ct.contract_no or ""}))
    # 법적효력 Phase 1 — PSrE 공인 전자서명 훅(미설정 시 no-op·기존 서명/응답 완전 불변). 내부 서명은 위에서 병행.
    if _m._psre_config()["configured"]:
        import types as _t, hashlib as _h, json as _j
        _m._psre_certify(db, _t.SimpleNamespace(case_id=ct.case_id, status=ct.status),
                      "contract", name or party, contract_id,
                      _h.sha256(_j.dumps(sigs, sort_keys=True, ensure_ascii=False, default=str).encode()).hexdigest())
    db.commit()
    return {"contract_id": contract_id, "status": ct.status, "signatures": ct.signatures}


@router.post("/cases/{case_id}/contract/confirm")
def confirm_contract(case_id: str, user=Depends(auth.require_roles("operator")), db: Session = Depends(get_db)):
    """최종 계약서 확인(관리자) — 양자 서명(signed) 완료 후 status=confirmed 전이.
    이후에만 청구서(Invoice) 생성이 허용된다(수정요청 001 · 계약 큐 P1 데이터 게이트)."""
    c = _m._get_case(db, case_id, user)
    ct = db.query(models.Contract).filter_by(case_id=case_id).first()
    if not ct:
        raise HTTPException(404, {"code": "CONTRACT_NOT_FOUND"})
    sigs = ct.signatures or []
    if not (any(s.get("party") == "A" for s in sigs) and any(s.get("party") == "B" for s in sigs)):
        raise HTTPException(409, {"code": "CONTRACT_NOT_SIGNED",
                                  "detail": "양자 서명 완료 후 최종 확인할 수 있습니다."})
    ct.status = "confirmed"
    _m._audit(db, user, "contract.confirm", "contract", ct.contract_id, case_id, {}, commit=False)
    sm.record_event(db, c, c.status, c.status, "contract.confirm", user["role"], user["uid"],
                    {"contract_id": ct.contract_id})
    _m._notify(db, c, "contract.confirm", role="client",
            msg=("contract.confirm", {"contract_no": ct.contract_no or ""}))
    db.commit()
    return {"contract_id": ct.contract_id, "status": ct.status}


FATWA_QUORUM = 3                       # SRS SHA-04: 정족수 3인 고정(설정 변경 불가)
FATWA_VOTES = ("approve", "conditional", "reject", "abstain")


def _fatwa_srs(db):
    return nav8.formal_flow_on()


def _fatwa_proxy(db, org_id):
    """오디터 대리 모드 — SRS 모드이지만 위원회가 정족수(3인) 미만으로 등록돼 있으면 오디터가 샤리아 심의를 대신한다."""
    return _m._fatwa_srs(db) and len(_m._fatwa_committee(db, org_id)) < _m.FATWA_QUORUM


FATWA_PROXY_KEY = "auditor"


def _assert_fatwa_mutable(db, c, *, final=False):
    """샤리아 결정·투표·서명의 공통 상태/발급 동결 검사."""
    database.lock_cases(db, [c.case_id])
    db.refresh(c)
    _m._assert_case_open(c)
    if _m._own_cert(db, c.case_id):
        raise HTTPException(409, {"code": "FATWA_DECISION_FROZEN"})
    allowed = {"fatwa_review", "fatwa_approved"} if final else {"fatwa_review"}
    if c.status not in allowed:
        raise HTTPException(409, {"code": "FATWA_INVALID_STATE", "status": c.status,
                                  "allowed": sorted(allowed)})


def _fatwa_conflicted_ids(db, c):
    """현재/과거 현장심사 참여자는 대리 심의자가 될 수 없다."""
    ids = {row.user_id for row in db.query(models.CaseAuditor).filter_by(case_id=c.case_id)}
    refs = {row.auditor_ref for row in db.query(models.LphAssignment).filter_by(case_id=c.case_id)}
    refs.update(row.auditor for row in db.query(models.AuditFinding).filter_by(case_id=c.case_id))
    refs.discard(None)
    if refs:
        ids.update(u.user_id for u in db.query(models.User).filter(
            or_(models.User.user_id.in_(refs), models.User.username.in_(refs))))
    for ev in db.query(models.WorkflowEvent).filter_by(case_id=c.case_id):
        if ev.action == "ops.auditor_assigned":
            ids.add((ev.payload or {}).get("auditor_id"))
        if (ev.action or "").startswith(("onsite.", "onsite_", "audit_report.", "audit.finding.", "car.review")):
            ids.add(ev.actor_id)
    return ids - {None}


def _fatwa_proxy_member(db, c, user, member=None):
    if user["uid"] in _m._fatwa_conflicted_ids(db, c):
        raise HTTPException(403, {"code": "FATWA_AUDITOR_CONFLICT"})
    if user["role"] != "auditor":
        raise HTTPException(403, {"code": "PROXY_AUDITOR_REQUIRED"})
    key = _m.FATWA_PROXY_KEY + ":" + user["uid"]
    if member is not None and member not in (_m.FATWA_PROXY_KEY, key):
        raise HTTPException(422, {"code": "NOT_COMMITTEE_MEMBER", "allowed": [_m.FATWA_PROXY_KEY, key]})
    return key


def _fatwa_proxy_keys(db, c):
    conflicts = _m._fatwa_conflicted_ids(db, c)
    return {_m.FATWA_PROXY_KEY + ":" + u.user_id for u in db.query(models.User).filter_by(role="auditor")
            if u.user_id not in conflicts}


def _fatwa_member_keys(db, org_id):
    """위원회 3인의 서명/투표 키 — 'chair' + 'member:<이름>' (기존 fatwa.sign 의 member 키 규약과 호환: chair 는 'chairman' 포함)."""
    return [("chairman" if m.get("role") == "chair" else (m.get("role", "member") + ":" + m.get("name", "")))
            for m in _m._fatwa_committee(db, org_id)]


def _fatwa_seat_users(db, org_id):
    members = _m._fatwa_committee(db, org_id)
    keys = _m._fatwa_member_keys(db, org_id)
    seats = dict(zip(keys, [m.get("user_id") for m in members]))
    if (len(seats) != len(members) or None in seats.values()
            or len(set(seats.values())) != len(members) or "chairman" not in seats):
        return {}
    for uid in seats.values():
        account = db.get(models.User, uid)
        if not account or account.role not in {"fatwa_liaison", "admin"}:
            return {}
    return seats


def _assert_fatwa_seat(db, c, user, member):
    if member not in _m._fatwa_member_keys(db, c.org_id):
        raise HTTPException(422, {"code": "NOT_COMMITTEE_MEMBER"})
    seats = _m._fatwa_seat_users(db, c.org_id)
    if not seats:
        raise HTTPException(409, {"code": "COMMITTEE_ACCOUNTS_REQUIRED"})
    if seats.get(member) != user["uid"]:
        raise HTTPException(403, {"code": "NOT_SEAT_OWNER"})


def _fatwa_round(db, case_id):
    """재심의 차수 = 상정(audit_report.send_fatwa) 횟수."""
    return db.query(models.WorkflowEvent).filter(
        models.WorkflowEvent.case_id == case_id,
        models.WorkflowEvent.action.in_(("audit_report.send_fatwa", "review.invalidated"))).count() or 1


def _fatwa_quorum_ok(db, case_id):
    """파트와 정족수 검증 — fatwa.sign 이벤트(member별 latest-wins) 조회.
    위원장(chairman) 서명 존재 AND 고유 서명자 총 ≥ 2 여부 반환.
    반환: (ok: bool, missing: list[str], ctx: dict). missing 코드: NO_CHAIRMAN / NEED_2_MEMBERS."""
    events = (db.query(models.WorkflowEvent)
              .filter(models.WorkflowEvent.case_id == case_id,
                      models.WorkflowEvent.action == "fatwa.sign")
              .order_by(models.WorkflowEvent.created_at.asc()).all())
    signers = {}   # member key -> signed(bool), latest-wins per member
    c0 = db.get(models.CaseApplication, case_id)
    proxy = bool(c0 and _m._fatwa_proxy(db, c0.org_id))
    proxy_keys = _m._fatwa_proxy_keys(db, c0) if proxy else set()
    seats = _m._fatwa_seat_users(db, c0.org_id) if c0 and not proxy else {}
    for e in events:
        p = e.payload or {}
        mk = p.get("member")
        if not mk:
            continue
        if proxy and (mk not in proxy_keys or mk != _m.FATWA_PROXY_KEY + ":" + str(e.actor_id)):
            continue
        if (p.get("round") != _m._fatwa_round(db, case_id)
                or (not proxy and seats.get(mk) != e.actor_id)):
            continue
        img = p.get("image")
        signers[mk] = isinstance(img, str) and img.startswith("data:image/")
    valid = [mk for mk, ok in signers.items() if ok]
    has_chairman = any("chairman" in str(mk).lower() for mk in valid)
    if proxy:
        need = _m._audit_settings(db, c0.org_id)["quorum"]
        ok = len(valid) >= need
        return ok, ([] if ok else ["PROXY_SIGNATURES_INCOMPLETE"]), {"chairman_signed": False,
            "signer_count": len(valid), "signers": valid, "quorum": need, "proxy": True}
    if _m._fatwa_srs(db):
        valid = [key for key in valid if key in seats]
        has_chairman = "chairman" in valid
        missing = []
        if not has_chairman:
            missing.append("NO_CHAIRMAN")
        if len(valid) < _m.FATWA_QUORUM:
            missing.append("NEED_3_SIGNATURES")
        return (not missing), missing, {"chairman_signed": has_chairman, "signer_count": len(valid),
                                        "signers": valid, "quorum": _m.FATWA_QUORUM}
    missing = []
    if not has_chairman:
        missing.append("NO_CHAIRMAN")
    if len(valid) < 2:
        missing.append("NEED_2_MEMBERS")
    ok = not missing
    return ok, missing, {"chairman_signed": has_chairman, "signer_count": len(valid), "signers": valid}


@router.get("/cases/{case_id}/committee/status")
def committee_status(case_id: str, user=Depends(auth.get_current_user), db: Session = Depends(get_db)):
    """KFPH(Komite Fatwa Produk Halal) 자기선언 판정 상태 — committee.approve/reject 최신 결정 조회(SEHATI).
    ⚠ self-declare(UMK) 전용 트랙 — 정규 MUI 파트와(fatwa_review)와 별개(PP 42/2024).
    A5c: KFPH 심의 근거자료(동반자 검증 요약·자기선언서 존재)를 함께 반환(스키마 무변경 조인)."""
    c = _m._get_case(db, case_id, user)
    ev = (db.query(models.WorkflowEvent)
          .filter(models.WorkflowEvent.case_id == case_id,
                  models.WorkflowEvent.action.in_(("committee.approve", "committee.reject")))
          .order_by(models.WorkflowEvent.created_at.desc()).first())
    decision = (ev.action.split(".")[1] if ev else None)
    pa = ((db.query(models.PendampingAssignment).filter_by(case_id=case_id)
           .order_by(models.PendampingAssignment.assigned_at.desc(), models.PendampingAssignment.assignment_id.desc()).first())
          if c.pathway == "self_declare" else None)
    sd_doc = (db.query(models.GeneratedDocument)
              .filter_by(case_id=case_id, doc_type="self_declaration").first())
    return {"case_id": case_id, "status": c.status, "pathway": c.pathway,
            "fatwa_status": c.fatwa_status,
            "in_committee": c.status == "committee_verification",
            "decision": decision,
            "approved": decision == "approve",
            "decided_by": (ev.actor_id if ev else None),
            "reason": ((ev.payload or {}).get("reason") if ev else None),
            "decided_at": (ev.created_at.isoformat() if ev and ev.created_at else None),
            "self_declaration_ready": bool(sd_doc) or c.pathway == "self_declare",
            "pendamping": ({"name": _m._pendamping_name(db, c),
                            "decision": pa.decision, "note": pa.note,
                            "verified_at": pa.verified_at.isoformat() if pa.verified_at else None}
                           if pa else None)}


@router.post("/cases/{case_id}/committee/decide")
def committee_decide(case_id: str, body: schemas.CommitteeDecisionReq,
                     user=Depends(auth.require_roles("fatwa_liaison", "operator")),
                     db: Session = Depends(get_db)):
    """KFPH(Komite Fatwa Produk Halal) 자기선언 할랄 판정 — 파트와연락(fatwa_liaison)이 승인/반려 + 근거.
    ⚠ self-declare(UMK) 전용 — 정규 MUI 파트와와 별개(PP 42/2024).
    committee_verification 자동승인 대체: 승인 시 fatwa_status=approved(발급 가능), 반려 시 차단."""
    c = _m._get_case(db, case_id, user)
    if c.status != "committee_verification":
        raise HTTPException(409, {"code": "NOT_IN_COMMITTEE_VERIFICATION", "status": c.status})
    if c.pathway != "self_declare":
        raise HTTPException(409, {"code": "NOT_SELF_DECLARE", "pathway": c.pathway})
    reason = (body.reason or "").strip()
    if body.decision not in ("approve", "reject"):
        raise HTTPException(422, {"code": "BAD_DECISION"})
    if body.decision == "reject" and not reason:
        raise HTTPException(422, {"code": "REASON_REQUIRED"})
    if body.decision == "approve":
        sm.lock_scope(db, c)
        blockers = sm.guard_committee_materials(db, c)
        if blockers:
            raise HTTPException(409, {"code": "COMMITTEE_MATERIALS_BLOCKED", "blockers": blockers})
        if c.scope_frozen:
            _m._assert_frozen_scope_matches(db, c)
        sm.freeze_scope(db, c, user["role"], user["uid"])
        c.fatwa_status = "approved"
        sm.record_event(db, c, c.status, c.status, "committee.approve", user["role"], user["uid"],
                        {"reason": reason or None, "review_subject": sm.review_subject(db, c)})
        _m._notify(db, c, "committee_approved", "KFPH 승인",
                "%s — 자기선언 KFPH(Komite Fatwa Produk Halal) 판정 승인. 인증서 발급이 가능합니다." % (c.company_name or ""),
                channels=["inapp", "sms", "email"], role="applicant")
        db.commit()
        return {"case_id": case_id, "decision": "approved", "fatwa_status": "approved"}
    # reject
    c.fatwa_status = "rejected"
    sm.record_event(db, c, c.status, c.status, "committee.reject", user["role"], user["uid"],
                    {"reason": reason})
    _m._notify(db, c, "committee_rejected", "KFPH 반려",
            "%s — 자기선언 KFPH(Komite Fatwa Produk Halal) 판정 반려: %s" % (c.company_name or "", reason),
            channels=["inapp", "sms", "email"], role="applicant")
    db.commit()
    return {"case_id": case_id, "decision": "rejected", "reason": reason}




# ---------- 결제 기록 (§P2 billing/payment) ----------
class PaymentInput(schemas.PaymentReq):
    currency: str | None = None


class DepositInput(schemas.DepositReq):
    currency: str = "KRW"
    transaction_id: str | None = None


@router.post("/invoices/{invoice_id}/payment")
def record_payment(invoice_id: str, body: PaymentInput, request: Request,
                   user=Depends(auth.require_roles("applicant", "consultant", "operator")),
                   db: Session = Depends(get_db)):
    """신청자 기록은 수납 주장이며 pending. 운영자 카드/VA 수납만 금액 일치 시 확정한다."""
    _m._payment_lock(db)
    inv = db.get(models.Invoice, invoice_id)
    if not inv:
        raise HTTPException(404, {"code": "INVOICE_NOT_FOUND"})
    c = _m._get_case(db, inv.case_id, user)
    if body.method not in ("bank_transfer", "va", "card", "manual"):
        raise HTTPException(400, {"code": "BAD_METHOD"})
    op = _m._payment_operation(db, "payment:" + invoice_id + ":" + user["uid"],
                            request.headers.get("Idempotency-Key") or body.reference, body.model_dump())
    if op.response is not None:
        response = op.response
        db.rollback()
        return response
    # 같은 은행 참조는 입력자나 요청 헤더가 바뀌어도 한 번만 계상한다.
    receipt = (_m._payment_operation(db, "receipt:" + invoice_id, body.reference, body.model_dump())
               if body.reference else op)
    if receipt.response is not None:
        op.response = receipt.response
        db.commit()
        return op.response
    amount = _m._money(body.amount if body.amount is not None else inv.total, positive=True)
    auto = (user["role"] in ("operator", "admin") and body.method in ("va", "card")
            and amount + _m._invoice_receipts(db, inv) == _m._money(inv.total))
    before = inv.status
    _m._transition_invoice(db, inv, "paid" if auto else "need_verification", user=user,
                        amount=amount, currency=body.currency, method=body.method,
                        reference=body.reference, source_key=receipt.key, confirmed=auto)
    pmt = db.query(models.Payment).filter_by(source_key=receipt.key).one()
    _m._audit(db, user, "payment.record", "invoice", invoice_id, inv.case_id,
           {"method": body.method, "amount": float(amount), "auto": auto,
            "before": before, "after": inv.status}, commit=False)
    sm.record_event(db, c, c.status, c.status, "invoice.payment", user["role"], user["uid"],
                    {"invoice_id": invoice_id, "method": body.method, "amount": float(amount)})
    op.response = {"payment_id": pmt.id, "invoice_id": invoice_id, "amount": pmt.amount,
                   "currency": pmt.currency, "method": pmt.method, "status": pmt.status, "invoice_status": inv.status}
    receipt.response = op.response
    db.commit()
    return op.response


@router.get("/cases/{case_id}/payments")
def list_payments(case_id: str, user=Depends(auth.get_current_user), db: Session = Depends(get_db)):
    _m._get_case(db, case_id, user)
    rows = (db.query(models.Payment).filter_by(case_id=case_id)
            .order_by(models.Payment.paid_at.desc()).all())
    return [{"id": p.id, "invoice_id": p.invoice_id, "amount": p.amount, "method": p.method,
             "currency": _m._payment_currency(db, p),
             "reference": p.reference, "status": p.status, "paid_at": str(p.paid_at)} for p in rows]


def _case_currency(db, case_id):
    """MA1: 결제·입금·청구 기록의 통화 — 그 케이스 계약(Contract.currency)에서 가져온다(없으면 KRW).
    통화를 코드에 박지 않는다(과거 하드코딩 "IDR" 제거, 사용자 결정: KRW 통일)."""
    ct = (db.query(models.Contract).filter_by(case_id=case_id)
          .order_by(models.Contract.created_at.desc()).first()) if case_id else None
    return ((ct.currency or "").strip() if ct else "").upper() or "KRW"


_INVOICE_STATES = {"draft", "invoice_created", "waiting_payment", "payment_processing",
                   "need_verification", "paid", "rejected", "partially_refunded", "refunded", "expired", "cancelled"}

# 모든 수납 경로의 단일 전이표. 환불 전이는 실제 음수 원장을 쓰는 환불 경로만 사용한다.
_INVOICE_TRANSITIONS = {
    "draft": {"invoice_created", "waiting_payment", "cancelled"},
    "invoice_created": {"waiting_payment", "cancelled"},
    "waiting_payment": {"payment_processing", "need_verification", "paid", "expired", "cancelled"},
    "payment_processing": {"paid", "need_verification", "rejected"},
    "need_verification": {"paid", "rejected"},
    "rejected": {"waiting_payment"},
    "expired": {"waiting_payment"},
    "paid": {"partially_refunded", "refunded"},
    "partially_refunded": {"partially_refunded", "refunded"},
}


def _payment_lock(db):
    """조회 이전부터 커밋까지 직렬화(SQLite 쓰기 락/Postgres advisory transaction lock)."""
    try:
        lock_chain_tail(db, "payment:operations")
        db.expire_all()  # 인증 의존성 등이 먼저 읽은 스냅샷도 락 획득 후 다시 읽는다.
    except OperationalError as exc:
        db.rollback()
        if "locked" in str(exc).lower() or getattr(exc.orig, "pgcode", None) in ("40P01", "40001", "55P03"):
            raise HTTPException(409, {"code": "CONCURRENT_REQUEST", "message": "동일 요청으로 재시도해 주세요"}) from exc
        raise


def _request_digest(value):
    import json
    return hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":"), default=str).encode()).hexdigest()


def _payment_operation(db, scope, key, payload):
    """같은 키+내용은 같은 응답, 같은 키+다른 내용은 409. 호출자는 먼저 _payment_lock."""
    digest = _m._request_digest(payload)
    op_key = scope + ":" + _m._request_digest(key or digest)
    op = db.get(models.PaymentOperation, op_key)
    if op:
        if op.request_hash != digest:
            raise HTTPException(409, {"code": "IDEMPOTENCY_CONFLICT"})
        return op
    op = models.PaymentOperation(key=op_key, request_hash=digest)
    db.add(op)
    db.flush()
    return op


def _money(value, *, positive=False):
    try:
        amount = Decimal(str(value))
        if not amount.is_finite() or amount != amount.quantize(Decimal("0.01")) or (positive and amount <= 0):
            raise ValueError()
        return amount
    except (InvalidOperation, ValueError, TypeError):
        raise HTTPException(409, {"code": "INVALID_AMOUNT"})


def _invoice_currency(db, inv):
    return ((inv.currency or "").strip() or _m._case_currency(db, inv.case_id)).upper()


def _payment_currency(db, payment):
    currency = (payment.currency or "").strip().upper()
    if currency:
        return currency
    inv = db.get(models.Invoice, payment.invoice_id) if payment.invoice_id else None
    return _m._invoice_currency(db, inv) if inv else _m._case_currency(db, payment.case_id)


def _invoice_receipts(db, inv):
    currency = _m._invoice_currency(db, inv)
    db.flush()
    return sum((_m._money(p.amount) for p in db.query(models.Payment).filter_by(invoice_id=inv.invoice_id, status="confirmed")
                if (p.currency or "").upper() == currency), Decimal("0"))


def _guard_invoice_receipts(db, case):
    """청구된 금액은 실제 확정 수납(환불 차감)으로 충족해야 한다. 상태 이름은 증거가 아니다."""
    for inv in db.query(models.Invoice).filter_by(case_id=case.case_id):
        if inv.status in ("draft", "cancelled"):
            continue  # 미청구 회차 및 취소된 청구는 채무가 아니다.
        if _m._invoice_receipts(db, inv) < _m._money(inv.total or 0):
            return [{"code": "UNPAID_INVOICE", "invoice_id": inv.invoice_id}]
    return []


# 결제 도메인의 가드만 등록한다. 상태 전이표/타 도메인 가드는 변경하지 않는다.
sm.GUARDS["document_pre_audit_in_review"] = _guard_invoice_receipts


def _transition_invoice(db, inv, target, *, user=None, amount=None, currency=None,
                        method="manual", reference=None, source_key=None, confirmed=False,
                        confirm_pending=False, refund=False):
    """금액·통화·전이를 한 곳에서 검증하고 원장과 상태를 함께 변경한다. 커밋은 호출자 책임."""
    # 웹훅/입금 매칭처럼 경로에 case_id가 없는 통로도 저장 단계 가드에 참여한다.
    case = _m._guard_case_mutation(db, inv.case_id)
    expected = _m._invoice_currency(db, inv)
    if currency is not None and str(currency).upper() != expected:
        raise HTTPException(409, {"code": "CURRENCY_MISMATCH", "expected": expected})
    total = _m._money(inv.total or 0)
    if total < 0:
        raise HTTPException(409, {"code": "INVALID_AMOUNT"})
    net = _m._invoice_receipts(db, inv)
    cur = "waiting_payment" if inv.status == "unpaid" else inv.status
    amt = _m._money(amount, positive=True) if amount is not None else None
    if refund:
        if cur not in ("paid", "partially_refunded") or amt is None or net <= 0 or amt > net:
            raise HTTPException(409, {"code": "NOT_REFUNDABLE", "balance": float(net)})
        target = "refunded" if amt == net else "partially_refunded"
    elif target in ("refunded", "partially_refunded"):
        raise HTTPException(409, {"code": "INVALID_INVOICE_TRANSITION", "from": cur, "to": target})
    if cur == target == "paid" and confirm_pending and net >= total:
        return inv.status
    if target not in _m._INVOICE_TRANSITIONS.get(cur, set()) and not (cur == target == "need_verification"):
        raise HTTPException(409, {"code": "INVALID_INVOICE_TRANSITION", "from": cur, "to": target,
                                  "allowed": sorted(_m._INVOICE_TRANSITIONS.get(cur, set()))})
    if target == "paid" and amt is not None and not refund and net + amt != total:
        raise HTTPException(409, {"code": "AMOUNT_MISMATCH", "expected": float(total - net)})
    inv.currency = expected
    if confirm_pending:
        pending = db.query(models.Payment).filter_by(invoice_id=inv.invoice_id, status="pending").all()
        for p in pending:
            if (p.currency or "").upper() != expected:
                raise HTTPException(409, {"code": "CURRENCY_MISMATCH", "expected": expected})
            _m._money(p.amount, positive=True)
        received = net + sum((_m._money(p.amount) for p in pending), Decimal("0"))
        if received < total and (pending or net != 0):
            raise HTTPException(409, {"code": "UNDERPAID", "paid_sum": float(received), "total": float(total)})
        for p in pending:
            p.status = "confirmed"
        if not pending and net == 0 and total > 0:
            db.add(models.Payment(invoice_id=inv.invoice_id, case_id=inv.case_id, amount=float(total),
                                  currency=expected, method="manual", status="confirmed", paid_by=(user or {}).get("uid"),
                                  source_key="manual:" + inv.invoice_id))
    elif amt is not None:
        db.add(models.Payment(invoice_id=inv.invoice_id, case_id=inv.case_id, amount=float(-amt if refund else amt),
                              currency=expected, method=method, reference=reference, source_key=source_key,
                              status="confirmed" if confirmed or refund else "pending", paid_by=(user or {}).get("uid")))
        if target == "paid":
            # 신청자가 제출한 입금 주장(pending)과 PG/은행 수납은 같은 돈이다. 두 번 확정하지 않는다.
            for p in db.query(models.Payment).filter_by(invoice_id=inv.invoice_id, status="pending"):
                p.status = "superseded"
    db.flush()
    if target == "paid" and _m._invoice_receipts(db, inv) < total:
        raise HTTPException(409, {"code": "UNDERPAID"})
    inv.status = target
    if target == "paid":
        _m._on_invoice_paid(db, case, user)
    return target


@router.patch("/invoices/{invoice_id}/status")
def set_invoice_status(invoice_id: str, body: schemas.InvoiceStatusReq,
                       user=Depends(auth.require_roles("operator")), db: Session = Depends(get_db)):
    """결제 상태 변경 — 관리자(operator/admin) 전용. 허용 전이표(_INVOICE_TRANSITIONS)만 통과하고,
    사유(reason) 필수 + 감사로그(§9)를 남긴다. 별도 승인자(checker)는 없다 — 이 라우트는 maker-checker 가
    아니다(maker-checker 는 환불 승인에만 적용). paid 확정 후 되돌림은 환불 흐름으로만 가능."""
    if body.status not in _m._INVOICE_STATES:
        raise HTTPException(422, {"code": "BAD_STATUS", "allowed": sorted(_m._INVOICE_STATES)})
    if not (body.reason or "").strip():
        raise HTTPException(422, {"code": "REASON_REQUIRED", "detail": "상태 변경 사유(reason)는 필수입니다."})
    _m._payment_lock(db)
    inv = db.get(models.Invoice, invoice_id)
    if not inv:
        raise HTTPException(404, {"code": "INVOICE_NOT_FOUND"})
    c = _m._get_case(db, inv.case_id, user)
    frm = inv.status
    _m._transition_invoice(db, inv, body.status, user=user, confirm_pending=body.status == "paid")
    _m._audit(db, user, "payment.status", "invoice", invoice_id, inv.case_id,
           {"before": frm, "after": body.status, "reason": body.reason}, commit=False)
    if body.status == "paid":       # 관리자 결제확정 → 모의심사 진입 게이트
        c = _m._get_case(db, inv.case_id, user)
        _st = _m._billing_settings(db, user.get("org_id"))
        if _st.get("auto_notice_paid"):
            _m._send_notice(db, c, "payment_confirmed", user, invoice=inv, auto=True)
        _m._on_invoice_paid(db, c, user)
    db.commit()
    return {"invoice_id": invoice_id, "status": inv.status}


# ── Payment P3: PG Webhook (Midtrans/Xendit류) — signature 검증·idempotency·상태자동반영 ──
_PG_PROVIDERS = {"midtrans", "xendit", "manual"}
_PG_STATUS_MAP = {
    "settlement": "paid", "capture": "paid", "paid": "paid", "success": "paid", "succeeded": "paid",
    "pending": "payment_processing", "authorize": "payment_processing", "processing": "payment_processing",
    "deny": "rejected", "cancel": "rejected", "failure": "rejected", "failed": "rejected",
    "expire": "expired", "expired": "expired",
    "refund": "refunded", "refunded": "refunded", "partial_refund": "refunded",
}


def _pg_secret(provider):
    return (os.environ.get("GLHAC_PG_SECRET_" + provider.upper())
            or os.environ.get("GLHAC_PG_WEBHOOK_SECRET"))


def _verify_pg_sig(provider, raw, headers):
    """서명 검증 — 시크릿 미설정 시 None(dev 미검증), 설정 시 HMAC-SHA256 일치 여부.
    실 PG(Midtrans sha512 등)는 계약 후 provider별 포맷 확장 지점."""
    import hmac as _hmac
    import hashlib as _hl
    secret = _m._pg_secret(provider)
    if not secret:
        return None
    sig = (headers.get("x-signature") or headers.get("x-callback-token") or "").strip()
    expected = _hmac.new(secret.encode(), raw or b"", _hl.sha256).hexdigest()
    return _hmac.compare_digest(sig, expected)


@router.post("/pg/webhook/{provider}")
async def pg_webhook(provider: str, request: Request, db: Session = Depends(get_db)):
    """PG 결제 콜백 수신 → 서명검증 → idempotency → 인보이스 상태 자동반영(§Payment P3).
    실 PG는 계약·크리덴셜 필요. 시크릿(GLHAC_PG_WEBHOOK_SECRET) 설정 시 서명 필수."""
    import json as _json
    if provider not in _m._PG_PROVIDERS:
        raise HTTPException(404, {"code": "UNKNOWN_PROVIDER", "allowed": sorted(_m._PG_PROVIDERS)})
    raw = await request.body()
    headers = {k.lower(): v for k, v in request.headers.items()}
    verified = _m._verify_pg_sig(provider, raw, headers)
    if verified is None:
        # [A2] 시크릿 미설정 — 프로덕션에선 미검증 콜백 처리 금지(위조 결제 방지). dev만 허용.
        if not auth.dev_mode():
            log.warning("[pg-webhook] %s 시크릿 미설정 — 프로덕션 미검증 콜백 거부", provider)
            raise HTTPException(501, {"code": "PG_SECRET_UNSET",
                                      "hint": "GLHAC_PG_WEBHOOK_SECRET 또는 GLHAC_PG_SECRET_<PROVIDER> 설정 필요"})
        log.info("[pg-webhook] %s 서명 미검증 처리(dev 모드)", provider)
    elif verified is False:
        raise HTTPException(401, {"code": "BAD_SIGNATURE"})
    try:
        payload = _json.loads(raw or b"{}")
    except Exception:  # noqa: BLE001
        raise HTTPException(400, {"code": "BAD_PAYLOAD"})
    from starlette.concurrency import run_in_threadpool
    return await run_in_threadpool(_m._apply_pg_webhook, db, provider, payload, verified)


def _apply_pg_webhook(db, provider, payload, verified):
    if not isinstance(payload, dict):
        raise HTTPException(400, {"code": "BAD_PAYLOAD"})
    order_id = str(payload.get("order_id") or payload.get("payment_ref") or payload.get("reference") or "")
    status_raw = str(payload.get("transaction_status") or payload.get("status") or "").lower()
    event_id = str(payload.get("event_id") or payload.get("id") or _m._request_digest(payload))
    idem = "pg:%s:%s" % (provider, event_id)
    _m._payment_lock(db)
    op = _m._payment_operation(db, "pg:" + provider, event_id, payload)
    if op.response is not None:
        response = op.response
        db.rollback()
        return response
    dup = db.query(models.IntegrationEvent).filter_by(idempotency_key=idem).first()
    if dup:
        if dup.payload != payload:
            raise HTTPException(409, {"code": "IDEMPOTENCY_CONFLICT"})
        return {"idempotent": True, "status": dup.status, "event_id": dup.id}
    new_status = _m._PG_STATUS_MAP.get(status_raw)
    inv = db.query(models.Invoice).filter_by(payment_ref=order_id).first() if order_id else None
    applied = None
    if inv and new_status:
        frm = inv.status
        currency = payload.get("currency")
        if currency is not None and str(currency).upper() != _m._invoice_currency(db, inv):
            raise HTTPException(409, {"code": "CURRENCY_MISMATCH"})
        if frm in ("paid", "partially_refunded", "refunded") and new_status != "refunded":
            # 지연된 승인/실패 콜백은 성공/환불 수납을 되돌리지 않는다(전이 없음).
            applied = {"invoice_id": inv.invoice_id, "from": frm, "to": None, "ignored": "already_settled"}
        elif new_status in ("paid", "refunded"):
            if not currency:
                raise HTTPException(409, {"code": "CURRENCY_REQUIRED"})
            amt_raw = payload.get("refund_amount") if new_status == "refunded" else None
            if amt_raw is None:
                amt_raw = payload.get("gross_amount", payload.get("amount"))
            if new_status == "refunded":
                _m._transition_invoice(db, inv, "refunded", amount=_m._money(amt_raw, positive=True), currency=currency,
                                    method="refund", reference=event_id, source_key=op.key, refund=True)
                applied = {"invoice_id": inv.invoice_id, "from": frm, "to": inv.status}
            else:
                try:
                    amount = _m._money(amt_raw, positive=True)
                    amount_ok = amount + _m._invoice_receipts(db, inv) == _m._money(inv.total)
                except HTTPException:
                    amount_ok = False
                if not amount_ok:
                    _m._transition_invoice(db, inv, "need_verification", currency=currency)
                    applied = {"invoice_id": inv.invoice_id, "from": frm, "to": inv.status,
                               "reason": "amount_mismatch" if amt_raw is not None else "amount_missing"}
                else:
                    _m._transition_invoice(db, inv, "paid", amount=amount, currency=currency, method=provider,
                                        reference=order_id, source_key=op.key, confirmed=True)
                    applied = {"invoice_id": inv.invoice_id, "from": frm, "to": inv.status}
        else:
            _m._transition_invoice(db, inv, new_status)
            applied = {"invoice_id": inv.invoice_id, "from": frm, "to": inv.status}
    ev = models.IntegrationEvent(provider=provider, event_type="pg.webhook." + (status_raw or "unknown"),
        external_id=order_id, idempotency_key=idem, case_id=inv.case_id if inv else None,
        payload=payload, status="processed" if applied else "received")
    db.add(ev)
    db.flush()
    op.response = {"received": True, "verified": bool(verified), "provider": provider,
                   "mapped_status": new_status, "applied": applied, "event_id": ev.id}
    db.commit()
    return op.response


@router.get("/admin/payments")
def admin_payments(status: str = None, user=Depends(auth.require_roles("fatwa_liaison", "operator")),
                   db: Session = Depends(get_db)):
    """전 조직 청구/결제 목록 — 관리자 결제 대시보드용."""
    q = db.query(models.Invoice)
    if status:
        q = q.filter(models.Invoice.status == status)
    rows = q.order_by(models.Invoice.created_at.desc()).limit(500).all()
    cases = {c.case_id: c for c in db.query(models.CaseApplication)}
    pay = {}
    for p in db.query(models.Payment):
        pay.setdefault(p.invoice_id, []).append(p)
    items = []
    for i in rows:
        c = cases.get(i.case_id)
        st = "waiting_payment" if i.status == "unpaid" else i.status
        items.append({"invoice_id": i.invoice_id, "invoice_no": i.invoice_no,
                      "case_id": i.case_id, "company": c.company_name if c else None,
                      "total": i.total, "currency": _m._invoice_currency(db, i), "status": st, "payment_ref": i.payment_ref,
                      "due_date": str(i.due_date) if i.due_date else None,
                      "payments": len(pay.get(i.invoice_id, []))})
    return {"total": len(items), "items": items}


@router.get("/admin/payments/dashboard")
def admin_payments_dashboard(user=Depends(auth.require_roles("fatwa_liaison", "operator")),
                             db: Session = Depends(get_db)):
    invs = db.query(models.Invoice).all()
    by, settle, waiting, needv = {}, 0.0, 0, 0
    for i in invs:
        st = "waiting_payment" if i.status == "unpaid" else i.status
        by[st] = by.get(st, 0) + 1
        if st == "paid":
            settle += (i.total or 0)
        elif st == "waiting_payment":
            waiting += 1
        elif st == "need_verification":
            needv += 1
    return {"by_status": by, "settlement": round(settle, 2), "waiting": waiting,
            "need_verification": needv, "refunded": by.get("refunded", 0),
            "total_invoices": len(invs)}


# ── Payment P5: 환불(2단계 승인)·정산·리포트 ──────────────────────────────
@router.post("/invoices/{invoice_id}/refund/request")
def request_refund(invoice_id: str, body: schemas.RefundReq,
                   user=Depends(auth.require_roles("operator")), db: Session = Depends(get_db)):
    """환불 요청(1단계) — 결제완료 인보이스만. 승인은 다른 관리자가(maker-checker)."""
    _m._payment_lock(db)
    inv = db.get(models.Invoice, invoice_id)
    if not inv:
        raise HTTPException(404, {"code": "INVOICE_NOT_FOUND"})
    if inv.status not in ("paid", "partially_refunded"):
        raise HTTPException(409, {"code": "NOT_REFUNDABLE", "detail": "결제완료(paid) 인보이스만 환불 가능"})
    dup = db.query(models.Refund).filter_by(invoice_id=invoice_id, status="requested").first()
    if dup:
        raise HTTPException(409, {"code": "REFUND_PENDING", "refund_id": dup.id})
    net = _m._invoice_receipts(db, inv)
    amt = _m._money(body.amount if body.amount is not None else net, positive=True)
    if amt > net:
        raise HTTPException(409, {"code": "NOT_REFUNDABLE", "balance": float(net)})
    amt = float(amt)
    r = models.Refund(invoice_id=invoice_id, case_id=inv.case_id, amount=amt,
                      reason=body.reason, status="requested", requested_by=user["uid"])
    db.add(r); db.flush()
    _m._audit(db, user, "payment.refund.request", "invoice", invoice_id, inv.case_id,
           {"refund_id": r.id, "amount": amt}, commit=False)
    db.commit()
    return {"refund_id": r.id, "status": r.status, "amount": amt}


@router.post("/refunds/{refund_id}/decide")
def decide_refund(refund_id: str, body: schemas.RefundDecideReq,
                  user=Depends(auth.require_roles("operator")), db: Session = Depends(get_db)):
    """환불 승인/거절(2단계) — 요청자≠승인자(maker-checker). 승인 시 인보이스 refunded."""
    if body.decision not in ("approved", "rejected"):
        raise HTTPException(422, {"code": "BAD_DECISION"})
    _m._payment_lock(db)
    r = db.get(models.Refund, refund_id)
    if not r:
        raise HTTPException(404, {"code": "REFUND_NOT_FOUND"})
    if r.status != "requested":
        raise HTTPException(409, {"code": "ALREADY_DECIDED", "status": r.status})
    if r.requested_by == user["uid"]:
        raise HTTPException(403, {"code": "SELF_APPROVAL_FORBIDDEN",
                                  "detail": "요청자는 승인할 수 없습니다(maker-checker)"})
    r.status = body.decision; r.decided_by = user["uid"]; r.decide_note = body.note
    r.decided_at = datetime.utcnow()
    inv = db.get(models.Invoice, r.invoice_id)
    if body.decision == "approved" and inv:
        _m._transition_invoice(db, inv, "refunded", user=user, amount=r.amount,
                            currency=_m._invoice_currency(db, inv), method="refund", reference=refund_id,
                            source_key="refund:" + refund_id, refund=True)
    _m._audit(db, user, "payment.refund." + body.decision, "invoice", r.invoice_id, r.case_id,
           {"refund_id": refund_id, "amount": r.amount, "requester": r.requested_by}, commit=False)
    db.commit()
    return {"refund_id": refund_id, "status": r.status,
            "invoice_status": inv.status if inv else None}


@router.get("/admin/refunds")
def list_refunds(status: str = None, user=Depends(auth.require_roles("fatwa_liaison", "operator")),
                 db: Session = Depends(get_db)):
    q = db.query(models.Refund)
    if status:
        q = q.filter(models.Refund.status == status)
    rows = q.order_by(models.Refund.created_at.desc()).limit(300).all()
    invs = {i.invoice_id: i for i in db.query(models.Invoice).all()}
    cases = {c.case_id: c for c in db.query(models.CaseApplication).all()}
    items = []
    for r in rows:
        inv = invs.get(r.invoice_id); c = cases.get(r.case_id)
        items.append({"id": r.id, "invoice_id": r.invoice_id, "invoice_no": inv.invoice_no if inv else None,
                      "company": c.company_name if c else None, "amount": r.amount,
                      "currency": _m._invoice_currency(db, inv) if inv else _m._case_currency(db, r.case_id),
                      "amount_idr": _m._idr(r.amount or 0), "reason": r.reason, "status": r.status,
                      "requested_by": r.requested_by, "decided_by": r.decided_by,
                      "decide_note": r.decide_note, "created_at": str(r.created_at)})
    return {"total": len(items), "items": items}


def _settlement_amounts(invs, pays):
    invoiced = sum(i.total or 0 for i in invs)
    waiting = sum(i.total or 0 for i in invs if i.status in ("waiting_payment", "unpaid",
                                                             "need_verification", "payment_processing"))
    gross_paid = sum(p.amount for p in pays if (p.amount or 0) > 0)
    refunded = sum(-(p.amount or 0) for p in pays if (p.amount or 0) < 0)
    net = sum(p.amount or 0 for p in pays)   # +결제 -환불 = 실 순정산
    return {"invoiced": round(invoiced, 2), "paid": round(gross_paid, 2),
            "refunded": round(refunded, 2), "net_settled": round(net, 2),
            "outstanding": round(waiting, 2), "invoice_count": len(invs)}


def _settlement(db, org_id=None):
    """기존 수치 필드는 보존하고 화면용 금액은 통화별로 분리한다(환산하지 않음)."""
    cases = {c.case_id: c for c in db.query(models.CaseApplication).all()}
    invs = db.query(models.Invoice).all()
    if org_id:
        invs = [i for i in invs if cases.get(i.case_id) and cases[i.case_id].org_id == org_id]
    inv_ids = {i.invoice_id for i in invs}
    pays = [p for p in db.query(models.Payment).all()
            if p.invoice_id in inv_ids and p.status == "confirmed"]
    invoices_by_cur, payments_by_cur = {}, {}
    for i in invs:
        invoices_by_cur.setdefault(_m._invoice_currency(db, i), []).append(i)
    for p in pays:
        currency = _m._payment_currency(db, p)
        payments_by_cur.setdefault(currency, []).append(p)
    totals = _m._settlement_amounts(invs, pays)
    totals["by_currency"] = [dict(currency=cur, **_m._settlement_amounts(
        invoices_by_cur.get(cur, []), payments_by_cur.get(cur, [])))
        for cur in sorted(invoices_by_cur.keys() | payments_by_cur.keys())]
    return totals


@router.get("/admin/settlement")
def admin_settlement(org_id: str = None, user=Depends(auth.require_roles("fatwa_liaison", "operator")),
                     db: Session = Depends(get_db)):
    """정산 현황 — 청구·결제·환불 netting + IDR 포맷."""
    s = _m._settlement(db, org_id)
    pend_ref = db.query(models.Refund).filter_by(status="requested").count()
    s.update({"invoiced_idr": _m._idr(s["invoiced"]), "paid_idr": _m._idr(s["paid"]),
              "refunded_idr": _m._idr(s["refunded"]), "net_settled_idr": _m._idr(s["net_settled"]),
              "outstanding_idr": _m._idr(s["outstanding"]), "pending_refunds": pend_ref})
    return s


@router.get("/admin/payments/report")
def payments_report(group: str = "month", user=Depends(auth.require_roles("operator")),
                    db: Session = Depends(get_db)):
    """월별/기관별 결제 리포트 — 청구·결제·환불·순정산 집계."""
    cases = {c.case_id: c for c in db.query(models.CaseApplication).all()}
    inv_group = {}   # invoice_id → 그룹키
    rows = {}
    for i in db.query(models.Invoice).all():
        c = cases.get(i.case_id)
        key = ((c.org_id or "unknown") if c else "unknown") if group == "org" else (
            i.created_at.strftime("%Y-%m") if i.created_at else "unknown")
        inv_group[i.invoice_id] = key
        currency = _m._invoice_currency(db, i)
        b = rows.setdefault((key, currency), {"key": key, "currency": currency, "invoiced": 0.0, "paid": 0.0, "refunded": 0.0, "count": 0})
        b["count"] += 1; b["invoiced"] += i.total or 0
    # 실 현금흐름(Payment) 기준 결제·환불 그룹 집계
    for p in db.query(models.Payment).all():
        if p.status != "confirmed":
            continue
        key = inv_group.get(p.invoice_id)
        if key is None:
            continue
        currency = _m._payment_currency(db, p)
        b = rows.setdefault((key, currency), {"key": key, "currency": currency, "invoiced": 0.0, "paid": 0.0, "refunded": 0.0, "count": 0})
        amt = p.amount or 0
        if amt >= 0:
            b["paid"] += amt
        else:
            b["refunded"] += -amt
    out = []
    for b in sorted(rows.values(), key=lambda x: x["key"], reverse=(group != "org")):
        b["net"] = round(b["paid"] - b["refunded"], 2)
        for k in ("invoiced", "paid", "refunded"):
            b[k] = round(b[k], 2)
        b["net_idr"] = _m._idr(b["net"]); b["paid_idr"] = _m._idr(b["paid"])
        out.append(b)
    return {"group": group, "rows": out, "totals": _m._settlement(db)}


@router.get("/admin/payments/report.pdf")
def payments_report_pdf(group: str = "month", user=Depends(auth.require_roles("operator")),
                        db: Session = Depends(get_db)):
    """결제 리포트 PDF."""
    from fastapi.responses import Response
    from urllib.parse import quote
    rep = _m.payments_report(group=group, user=user, db=db)
    t = rep["totals"]
    def money(value, currency):
        cur = (currency or "KRW").strip().upper()
        return "%s %s" % (cur, format(value or 0, ",.0f" if cur in ("KRW", "IDR") else ",.2f"))

    L = ["[정산 총계]"]
    for bucket in t["by_currency"]:
        cur = bucket["currency"]
        L.extend([
            "청구 %s · 결제 %s · 환불 %s" % tuple(money(bucket[k], cur) for k in ("invoiced", "paid", "refunded")),
            "순정산 %s · 미수 %s · 청구건수 %d" % (money(bucket["net_settled"], cur),
                                                 money(bucket["outstanding"], cur), bucket["invoice_count"])])
    L.extend(["", "[%s별 집계]" % ("기관" if group == "org" else "월")])
    for b in rep["rows"]:
        L.append("• %s — 청구 %d건 %s · 결제 %s · 환불 %s · 순 %s"
                 % (b["key"], b["count"], money(b["invoiced"], b["currency"]), money(b["paid"], b["currency"]),
                    money(b["refunded"], b["currency"]), money(b["net"], b["currency"])))
    L.append("")
    L.append("※ 준비용 정산 리포트 · GL-HAC AI")
    pdf = _m._render_pdf("결제·정산 리포트 · Payment Report",
                      "\n".join(L), subtitle="집계: %s별" % ("기관" if group == "org" else "월"),
                      footer="GL-HAC AI")
    _m._audit(db, user, "payment.report.pdf", "report", group, None)
    db.commit()
    return Response(content=pdf, media_type="application/pdf",
                    headers={"Content-Disposition": "attachment; filename*=UTF-8''"
                             + quote("payment_report_%s.pdf" % group)})


# ── Payment P2: 입금 자동매칭 ──────────────────────────────
def _name_sim(a, b):
    a = set((a or "").lower().split()); b = set((b or "").lower().split())
    return (len(a & b) / len(a | b)) if (a and b) else 0.0


def _match_deposit(db, dep):
    """입금 → 미결제/검증대기 인보이스 후보 스코어링."""
    invs = db.query(models.Invoice).filter(models.Invoice.status.in_(
        ["waiting_payment", "unpaid", "need_verification", "payment_processing"])).all()
    cases = {c.case_id: c for c in db.query(models.CaseApplication).all()}
    memo = (dep.ref_memo or "").lower()
    out = []
    for inv in invs:
        score = 0.0; reason = []; risk = []
        ref_hit = bool(inv.payment_ref and inv.payment_ref.lower() in memo) or \
                  bool(inv.invoice_no and inv.invoice_no.lower() in memo)
        if ref_hit:
            score += 1.0; reason.append("결제참조 일치")
        amt = _m._money(dep.amount or 0); tot = _m._money(inv.total or 0) - _m._invoice_receipts(db, inv)
        if (dep.currency or "").upper() != _m._invoice_currency(db, inv):
            risk.append("통화 불일치")
        amount_ok = amt == tot
        if amount_ok:
            score += 1.0; reason.append("금액 일치")
        elif amt < tot:
            risk.append("부분입금")
        else:
            risk.append("초과입금")
        c = cases.get(inv.case_id)
        if _m._name_sim(dep.depositor_name, c.company_name if c else "") >= 0.5:
            score += 0.3; reason.append("입금자명 유사")
        if score <= 0:
            continue
        out.append({"invoice": inv, "score": round(score, 2), "reason": reason,
                    "risk": risk, "ref_hit": ref_hit, "amount_ok": amount_ok})
    out.sort(key=lambda x: -x["score"])
    return out


def _judge_match(cands):
    if not cands:
        return "REJECT"
    top = cands[0]
    dup = sum(1 for c in cands if abs(c["score"] - top["score"]) < 0.01) >= 2
    if top["ref_hit"] and top["amount_ok"] and not dup and not top["risk"]:
        return "COMMIT"
    return "DEFER"


@router.post("/admin/deposits")
def add_deposit(body: DepositInput, request: Request, user=Depends(auth.require_roles("operator")),
                db: Session = Depends(get_db)):
    """은행 거래/요청 키 단위 멱등 등록. 실제 입금 통화를 보존하고 동일 통화만 매칭한다."""
    _m._payment_lock(db)
    _m._money(body.amount, positive=True)
    source = request.headers.get("Idempotency-Key")
    if body.transaction_id:
        source = _m._request_digest([body.bank_name, body.account_no, body.transaction_id])
    op = _m._payment_operation(db, "deposit", source, body.model_dump())
    if op.response is not None:
        response = op.response
        db.rollback()
        return response
    acct = body.account_no or ""
    masked = ("****" + acct[-4:]) if len(acct) >= 4 else "****"
    dep = models.Deposit(bank_name=body.bank_name, account_no_masked=masked,
                         depositor_name=body.depositor_name, amount=body.amount, currency=body.currency.upper(),
                         ref_memo=body.ref_memo, source_key=op.key)
    db.add(dep)
    db.flush()
    cands = _m._match_deposit(db, dep)
    # 본문에도 case_id가 없는 자동 후보 경로: 종결 기록에는 후보도 추가하지 않는다.
    # 결제 → 케이스(정렬) → 감사 체인 순서로 잠가 Postgres의 역순 대기를 피한다.
    open_ids = set()
    for cid in sorted({candidate["invoice"].case_id for candidate in cands}):
        c = _m._lock_case(db, cid)
        if c is not None and not sm.is_terminal(c.status):
            open_ids.add(cid)
            db.info.setdefault("case_write_ids", set()).add(cid)
    cands = [candidate for candidate in cands if candidate["invoice"].case_id in open_ids]
    _m._audit(db, user, "payment.deposit.create", "deposit", dep.id, None,
           {"amount": body.amount, "bank": body.bank_name}, commit=False)
    verdict = _m._judge_match(cands)
    res = {"deposit_id": dep.id, "verdict": verdict, "candidates": len(cands)}
    if verdict == "COMMIT":
        inv = cands[0]["invoice"]
        _m._transition_invoice(db, inv, "paid", user=user, amount=dep.amount, currency=dep.currency,
                            method="bank_transfer", reference=dep.ref_memo, source_key="deposit:" + dep.id, confirmed=True)
        dep.matched_invoice_id = inv.invoice_id
        dep.match_status = "matched"
        _m._audit(db, user, "payment.match.auto", "invoice", inv.invoice_id, inv.case_id,
               {"deposit_id": dep.id, "score": cands[0]["score"], "auto": True}, commit=False)
        res["matched_invoice"] = inv.invoice_no
    else:
        dep.match_status = "candidate" if cands else "unmatched"
        for candidate in cands[:5]:
            db.add(models.PaymentMatchCandidate(deposit_id=dep.id, invoice_id=candidate["invoice"].invoice_id,
                   case_id=candidate["invoice"].case_id, score=candidate["score"], reason=candidate["reason"], risk_flags=candidate["risk"]))
    op.response = res
    db.commit()
    return op.response


@router.get("/admin/deposits")
def list_deposits(user=Depends(auth.require_roles("fatwa_liaison", "operator")), db: Session = Depends(get_db)):
    rows = db.query(models.Deposit).order_by(models.Deposit.created_at.desc()).limit(200).all()
    return {"total": len(rows), "items": [{"id": d.id, "bank_name": d.bank_name,
            "account": d.account_no_masked, "depositor_name": d.depositor_name, "amount": d.amount,
            "ref_memo": d.ref_memo, "match_status": d.match_status,
            "matched_invoice_id": d.matched_invoice_id, "deposit_at": str(d.deposit_at)} for d in rows]}


@router.get("/admin/payments/match-candidates")
def list_match_candidates(user=Depends(auth.require_roles("operator")), db: Session = Depends(get_db)):
    rows = (db.query(models.PaymentMatchCandidate).filter_by(decision_status="pending")
            .order_by(models.PaymentMatchCandidate.score.desc()).all())
    deps = {d.id: d for d in db.query(models.Deposit).all()}
    invs = {i.invoice_id: i for i in db.query(models.Invoice).all()}
    cases = {c.case_id: c for c in db.query(models.CaseApplication).all()}
    items = []
    for r in rows:
        d = deps.get(r.deposit_id); inv = invs.get(r.invoice_id); c = cases.get(r.case_id)
        items.append({"id": r.id, "score": r.score, "reason": r.reason, "risk_flags": r.risk_flags,
                      "deposit_id": r.deposit_id, "depositor": d.depositor_name if d else None,
                      "deposit_amount": d.amount if d else None, "ref_memo": d.ref_memo if d else None,
                      "invoice_id": r.invoice_id, "invoice_no": inv.invoice_no if inv else None,
                      "invoice_total": inv.total if inv else None, "company": c.company_name if c else None})
    return {"total": len(items), "items": items}


@router.post("/admin/match/{candidate_id}/decide")
def decide_match(candidate_id: str, body: schemas.MatchDecisionReq,
                 user=Depends(auth.require_roles("operator")), db: Session = Depends(get_db)):
    """매칭 후보 승인/보류/거절 — 승인 시 인보이스 paid + 입금 matched (maker-checker + 감사)."""
    if body.decision not in ("approved", "held", "rejected"):
        raise HTTPException(422, {"code": "BAD_DECISION"})
    _m._payment_lock(db)
    cand = db.get(models.PaymentMatchCandidate, candidate_id)
    if not cand:
        raise HTTPException(404, {"code": "CANDIDATE_NOT_FOUND"})
    if cand.decision_status == body.decision:
        return {"candidate_id": candidate_id, "decision": body.decision}
    if cand.decision_status == "approved":
        raise HTTPException(409, {"code": "ALREADY_DECIDED"})
    frm = None
    if body.decision == "approved":
        inv = db.get(models.Invoice, cand.invoice_id)
        dep = db.get(models.Deposit, cand.deposit_id)
        if not inv or not dep:
            raise HTTPException(409, {"code": "MATCH_SOURCE_MISSING"})
        if dep.match_status == "matched":
            raise HTTPException(409, {"code": "DEPOSIT_ALREADY_MATCHED"})
        frm = inv.status
        net = _m._invoice_receipts(db, inv) + _m._money(dep.amount, positive=True)
        target = "paid" if net >= _m._money(inv.total) else "need_verification"
        _m._transition_invoice(db, inv, target, user=user, amount=dep.amount, currency=dep.currency,
                            method="bank_transfer", reference=dep.ref_memo, source_key="deposit:" + dep.id, confirmed=True)
        dep.matched_invoice_id = cand.invoice_id
        dep.match_status = "matched"
        for other in db.query(models.PaymentMatchCandidate).filter_by(deposit_id=cand.deposit_id, decision_status="pending"):
            if other.id != cand.id:
                other.decision_status = "held"
    cand.decision_status = body.decision
    cand.reviewer_id = user["uid"]
    cand.reviewed_at = datetime.utcnow()
    _m._audit(db, user, "payment.match.decide", "invoice", cand.invoice_id, cand.case_id,
           {"decision": body.decision, "candidate": candidate_id, "before": frm}, commit=False)
    db.commit()
    return {"candidate_id": candidate_id, "decision": body.decision}




_EXPORTED = [
    k for k in list(globals())
    if k not in _PRE_KEYS and not k.startswith("__") and k not in ("_EXPORTED",)
]


def _export_to_main():
    g = globals()
    for k in _EXPORTED:
        if k not in _m.__dict__:
            _m.__dict__[k] = g[k]
