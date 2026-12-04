"""Domain router extracted from app/main.py (adm_forms_settings)."""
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

# ===== SJPH/HPAS Manual — 공식 템플릿(GLHAC HPAS SJPH Template.docx) 정합 정적 원문(EN/KO 병기) =====
# 아래 문구는 템플릿 원문 그대로. 동적값(회사명·감독관·재료·제품)은 _sjph_manual_blocks에서 치환.
SJPH_LEGAL_BASIS = [
    "Law No. 33 of 2014 concerning Halal Product Assurance / 할랄제품보장에 관한 2014년 법률 제33호",
    "Law No. 6 of 2023 concerning Job Creation / 고용창출에 관한 2023년 법률 제6호",
    "Government Regulation No. 39 of 2021 concerning the Implementation of the Halal Product Assurance Sector / 할랄제품보장 분야 시행에 관한 2021년 정부령 제39호",
    "Regulation of the Minister of Religious Affairs No. 42 of 2024 concerning the Administration of Halal Product Assurance / 할랄제품보장 운영에 관한 2024년 종교부 장관령 제42호",
    "Decree of the Minister of Religious Affairs No. 982 of 2019 concerning Halal Certification Services / 할랄 인증 서비스에 관한 2019년 종교부 장관 결정 제982호",
    "Decree of the Minister of Religious Affairs No. 748 of 2021 concerning Types of Products Required to Obtain Halal Certification / 할랄 인증 의무 제품 유형에 관한 2021년 종교부 장관 결정 제748호",
    "Decree of the Minister of Religious Affairs No. 944 of 2024 concerning Types of Products Required to Obtain Halal Certification / 할랄 인증 의무 제품 유형에 관한 2024년 종교부 장관 결정 제944호",
    "Decree of the Head of BPJPH No. 57 of 2021 concerning the Criteria for the Halal Product Assurance System / 할랄제품보장청(BPJPH) 청장 결정 제57호(2021) — 할랄제품보장시스템 기준",
]
SJPH_PURPOSE_EN = ("The Halal Product Assurance System (HPAS) Manual is prepared as a guideline for the "
                   "implementation of the SJPH within the company, in order to maintain the continuity of "
                   "halal production in accordance with halal certification requirements established by the "
                   "Halal Product Assurance Organizing Agency (BPJPH) and the halal determination decisions "
                   "issued by the Indonesian Ulama Council (MUI).")
SJPH_PURPOSE_KO = ("할랄제품보장시스템(SJPH) 매뉴얼은 회사 내 SJPH 운영의 지침으로 작성되었으며, 할랄제품보장청(BPJPH)에서 "
                   "정한 할랄 인증 요건과 인도네시아 울레마 협의회(MUI)의 제품 할랄성 결정에 따라 할랄 생산의 지속성을 "
                   "유지하기 위한 목적을 가진다.")
SJPH_SCOPE_EN = ("The SJPH Manual is a document that serves as a guideline for the implementation of the SJPH "
                 "within the company. This SJPH Manual applies to all company facilities related to the halal "
                 "product process (PPH), including outlets, toll manufacturing facilities, and rented warehouses.")
SJPH_SCOPE_KO = ("SJPH 매뉴얼은 회사 내 SJPH 운영을 위한 지침 문서이다. 본 SJPH 매뉴얼은 아웃렛, 위탁생산 시설 및 임대 "
                 "창고를 포함하여 할랄 제품 공정(PPH)과 관련된 회사의 모든 시설에 적용된다.")
SJPH_POLICY = [
    "Using certified halal ingredients. / 인증된 할랄 재료 사용.",
    "Implementing the Halal Product Process (PPH) at all production stages. / 모든 생산 단계에서 할랄 제품 공정(PPH)을 시행.",
    "Providing adequate resources and facilities to support the implementation of HPAS. / HPAS 구현을 지원하기 위해 적절한 자원 및 시설 제공.",
    "Ensuring that all personnel understand and adhere to this halal policy. / 모든 직원이 이 할랄 정책을 이해하고 준수하도록 보장.",
    "Communicating the halal policy to all relevant stakeholders. / 모든 관련 이해관계자에게 할랄 정책을 전달.",
    "Halal policy poster attached in appendix 1. / 할랄 정책 포스터는 부록 1에 첨부되어 있습니다.",
]
SJPH_HRD = [
    "Internal Training: All personnel involved in the PPH will receive internal training on HPAS. / 내부 교육: PPH에 관련된 모든 직원은 HPAS에 대한 내부 교육을 받게 됩니다.",
    "External Training: The Halal Supervisor will attend training organized by BPJPH or other designated institutions. / 외부 교육: 할랄 감독관은 BPJPH 또는 기타 지정된 기관이 주최하는 교육에 참석하게 됩니다.",
    "Documentation: The company will maintain training records as proof of implementation. / 문서화: 당사는 구현의 증거로 교육 기록을 유지합니다.",
]
SJPH_PROCUREMENT = [
    "All materials are purchased from suppliers who can guarantee their halal status and possess a valid Halal Certificate, except for exempted materials. / 모든 재료는 면제된 재료를 제외하고, 할랄 상태를 보증하고 유효한 할랄 인증서를 소지한 공급업체로부터 구매해야 합니다.",
    "Upon arrival, the receiving team inspects supporting documents and ensures there is no cross-contamination. / 도착 시, 수령 팀은 보조 문서를 검사하고 교차 오염이 없는지 확인해야 합니다.",
    "Materials are stored separately from non-halal materials. / 재료는 비할랄 재료와 별도로 보관해야 합니다.",
    "Appendix 7 (Ingredient Inspection Form) is filled out for every incoming material. / 부록 7(재료 검사 양식)은 새로운 재료가 도착할 때마다 작성됩니다.",
    "Appendix 8 (Ingredient Purchase Records) records every material purchase. / 부록 8(재료 구매 기록)은 모든 재료 구매를 기록합니다.",
    "Appendix 9 (Ingredient Storage Records) is filled out for every material storage event. / 부록 9(재료 보관 기록)는 재료가 보관될 때마다 작성됩니다.",
]
SJPH_HPP_DOCS = [
    ["1.", "Production Facility Layout / 생산 시설 배치도", "[ ]", "생산 시설 이미지 또는 배치도 첨부"],
    ["2.", "Production Flow Diagram / 생산 흐름도", "[ ]", "할랄 생산 공정 흐름도 첨부"],
    ["3.", "Material Receiving Log / 원료 입고 기록", "[ ]", "원료의 원산지·준수 여부 추적 기록"],
    ["4.", "Material Purchase Log / 원료 구매 기록", "[ ]", "영수증·구매 내역서 등 첨부"],
    ["5.", "Production Log / 생산 기록", "[ ]", "일일/배치 생산 결과·로트 코드"],
    ["6.", "Distribution Log / 유통 기록", "[ ]", "제품 유통·판매 기록"],
]
SJPH_CLOSING = ("I hereby declare that all information and documents provided in this application are true and "
                "correct. I understand that any intentional misrepresentation, falsification, or deliberate "
                "concealment of facts that leads to non-compliance or the detection of non-halal/impure (najis) "
                "substances will be subject to legal prosecution in accordance with applicable laws. / "
                "본 신청서에 제공된 모든 정보와 문서가 진실하고 정확함을 서약합니다. 고의적인 허위 진술·위조·사실 은폐로 "
                "비준수 또는 비할랄/불순물(나지스) 성분이 발견될 경우 관련 법률에 따라 법적 처벌을 받을 수 있음을 이해합니다.")


def _sjph_mat_judgment(m):
    """Material screen 결과 → EN/KO 판정 라벨(없으면 '—')."""
    s = (m.screen_status or m.screen_result or "").lower()
    mp = {"halal": "Halal 할랄", "haram": "Haram 하람", "mushbooh": "Mushbooh 의심",
          "syubhat": "Mushbooh 의심", "block": "Blocked 차단", "needs_evidence": "Evidence req. 증빙필요",
          "pass": "Halal 할랄", "clear": "Halal 할랄", "ok": "Halal 할랄"}
    return mp.get(s, (m.screen_status or m.screen_result or "—"))


def _sjph_manual_blocks(db, c):
    """공식 SJPH/HPAS Template 구조로 _render_pdf_rich 블록 생성.
    표지 → 법적근거 → Bismillah → 목적·범위 → 고객정보 → 1~5장 → 종결서약 → HPAS 준비도 → 부록.
    정적 원문은 템플릿 원문 그대로(EN/KO 병기), 동적값은 케이스 데이터로 치환(없으면 '—')."""
    from datetime import datetime as _dt
    px = c.profile_ext or {}
    pen = db.query(models.PenyeliaHalal).filter_by(org_id=c.org_id, status="active").first()
    mats = db.query(models.Material).filter_by(case_id=c.case_id).all()
    prods = db.query(models.Product).filter_by(case_id=c.case_id).all()
    have = _m._ensure_hpas(db, c.case_id)
    ev = {e.item_key for e in db.query(models.SjphEvidence).filter_by(case_id=c.case_id).all()}
    D = "—"
    company = c.company_name or c.case_id[:8]
    today = _dt.utcnow().strftime("%Y-%m-%d")  # 서버 UTC(요구: Date.now 금지)
    sup_name = pen.name if pen else (c.halal_supervisor or D)
    resp = c.responsible_person or D

    def v(x):
        return x if (x not in (None, "")) else D

    def px2(a, b):
        return "%s / %s" % (v(px.get(a)), v(px.get(b)))

    B = []
    # ---------- 표지 ----------
    B += [
        {"type": "kv", "label": "Company Name / 회사명", "value": company},
        {"type": "kv", "label": "Date / 날짜", "value": today},
        {"type": "kv", "label": "Version / 버전", "value": "GL-HAC HPAS Manual 1.0 · 2026 April 1st version"},
        {"type": "signature", "slots": [
            {"role": "Audited by · GL-HAC Halal Auditor", "name": D, "signed": False},
            {"role": "Reviewed by · GL-HAC Sharia Board", "name": D, "signed": False},
        ]},
    ]
    # ---------- 법적 근거 ----------
    B.append({"type": "heading", "text": "LEGAL BASIS · 법적 근거", "level": 2})
    B += [{"type": "para", "text": "· " + law} for law in _m.SJPH_LEGAL_BASIS]
    # ---------- Bismillah ----------
    B.append({"type": "para", "text": "Bismillah ar-Rahman ar-Rahim — 가장 자비롭고 은혜로우신 하나님의 이름으로"})
    # ---------- 목적·범위 ----------
    B += [
        {"type": "heading", "text": "PURPOSE AND SCOPE · 목적 및 적용 범위", "level": 2},
        {"type": "para", "text": "Purpose / 목적"},
        {"type": "para", "text": _m.SJPH_PURPOSE_EN},
        {"type": "para", "text": _m.SJPH_PURPOSE_KO},
        {"type": "para", "text": "Scope / 범위"},
        {"type": "para", "text": _m.SJPH_SCOPE_EN},
        {"type": "para", "text": _m.SJPH_SCOPE_KO},
    ]
    # ---------- 고객 정보(Client Information — Template Table) ----------
    B.append({"type": "heading", "text": "Client Information · 고객 정보", "level": 2})
    B.append({"type": "table", "headers": ["Field / 항목", "Value / 내용"], "widths": [0.4, 0.6], "rows": [
        ["Client / Company Name 고객·회사명", company],
        ["Address 회사 주소", v(c.address)],
        ["Factory Address 공장 주소", v(c.factory_address)],
        ["Phone 전화", v(c.phone)],
        ["Email 이메일", v(c.email)],
        ["Business Reg. No (NIB/ID TAX) 사업자번호", v(c.nib)],
        ["PIC Name / Title 담당자·직책", px2("pic_name", "pic_title")],
        ["Contact Person Name / Title 업무담당자·직책", px2("cp_name", "cp_title")],
        ["Registration Type 등록유형", v(px.get("registration_type"))],
        ["Application Type 신청유형", v(px.get("application_type"))],
        ["Registration Status 등록현황", v(px.get("registration_status"))],
        ["Production Capacity 생산능력", v(px.get("production_capacity"))],
        ["Total Products 제품 수", str(len(prods))],
    ]})
    # ---------- 1. Halal Commitment & Responsibility ----------
    B.append({"type": "heading", "text": "1. Halal Commitment & Responsibility · 할랄 서약 및 책임", "level": 2})
    B.append({"type": "heading", "text": "A. Halal Policy · 할랄 정책", "level": 2})
    B.append({"type": "para", "text": "%s is fully committed to consistently and continuously producing halal "
                                      "products in accordance with Islamic law and applicable regulations. / "
                                      "%s은(는) 이슬람 율법과 관련 규정에 따라 일관적·지속적으로 할랄 제품을 생산할 것을 "
                                      "전적으로 서약합니다. This policy includes / 이 정책은 다음을 포함합니다:" % (company, company)})
    B += [{"type": "para", "text": "· " + p} for p in _m.SJPH_POLICY]
    B.append({"type": "heading", "text": "B. Halal Management Team · 할랄 관리팀", "level": 2})
    B.append({"type": "para", "text": "The management of %s appoints a Halal Supervisor to be responsible for "
                                      "managing, monitoring, and ensuring the proper implementation of HPAS. / "
                                      "%s 경영진은 HPAS의 올바른 구현을 관리·모니터링·보장할 책임이 있는 할랄 감독관을 "
                                      "임명합니다." % (company, company)})
    B.append({"type": "kv", "label": "Name / 성명", "value": sup_name})
    B.append({"type": "kv", "label": "Position / 직책", "value": "Halal Supervisor / 할랄 감독관"})
    team_rows, n = [], 0
    if resp != D:
        n += 1
        team_rows.append([str(n), resp, "Responsible Person / 책임자", "Management", D])
    n += 1
    team_rows.append([str(n), sup_name, "Halal Supervisor / 할랄 감독관", "Halal Supervisor", D])
    if c.halal_supervisor and c.halal_supervisor not in (sup_name, resp):
        n += 1
        team_rows.append([str(n), c.halal_supervisor, "Halal Supervisor / 할랄 감독관", "Halal Supervisor", D])
    B.append({"type": "table", "headers": ["No", "Name / 성명", "Position / 직책", "In Team / 팀내 역할", "Sign / 서명"],
              "widths": [0.07, 0.3, 0.28, 0.23, 0.12], "rows": team_rows})
    B.append({"type": "para", "text": "The Halal Management Team and/or Halal Supervisor have read and understood "
                                      "the HPAS Manual and will implement all of its criteria. / 할랄 관리팀 및/또는 "
                                      "할랄 감독자는 HPAS 매뉴얼을 읽고 이해하였으며 설명된 모든 기준을 이행합니다."})
    B.append({"type": "heading", "text": "C. Human Resource Development · 인적 자원 개발", "level": 2})
    B += [{"type": "para", "text": "· " + h} for h in _m.SJPH_HRD]
    # ---------- 2. Raw Materials ----------
    B.append({"type": "heading", "text": "2. Raw Materials · 원료", "level": 2})
    B.append({"type": "heading", "text": "2.1 Halal Materials List · 할랄 재료 목록", "level": 2})
    B.append({"type": "para", "text": "All ingredients used in %s's products are halal (whether certified or "
                                      "excluded from the halal certification mandate). Form-5 lists all materials "
                                      "with name, producer, and country of origin. / %s의 제품에 사용되는 모든 재료는 "
                                      "할랄이며, Form-5(사용 재료 목록)에 재료명·생산자·원산지를 포함해 작성됩니다." % (company, company)})
    mat_rows = [[str(i + 1), m.name, v(m.mat_type), v(m.supplier), _m._sjph_mat_judgment(m)]
                for i, m in enumerate(mats)] or [["—", D, D, D, D]]
    B.append({"type": "table", "headers": ["No", "Material / 재료명", "Type / 유형", "Producer / 생산자", "Status / 판정"],
              "widths": [0.07, 0.32, 0.17, 0.24, 0.2], "rows": mat_rows})
    B.append({"type": "heading", "text": "2.2 Material Procurement Procedure · 재료 조달 절차", "level": 2})
    B += [{"type": "para", "text": "· " + p} for p in _m.SJPH_PROCUREMENT]
    # ---------- 3. Halal Production Process ----------
    B.append({"type": "heading", "text": "3. Halal Production Process (HPP) · 생산 공정", "level": 2})
    B.append({"type": "heading", "text": "A. Pork-Free Statement · 돼지고기 성분 무첨가 서약", "level": 2})
    B.append({"type": "para", "text": "I, the undersigned below / 아래 서명인은 다음과 같이 선언합니다:"})
    B.append({"type": "kv", "label": "Full name / 성명", "value": resp})
    B.append({"type": "kv", "label": "Identity Number / 주민등록번호", "value": D})
    B.append({"type": "kv", "label": "Position / 직위", "value": ("Responsible Person / 책임자" if resp != D else D)})
    B.append({"type": "para", "text": "I hereby declare that our production facility is completely free from pork "
                                      "and its derivatives, and there is no cross-contamination from non-halal "
                                      "products. The facility and all its equipment are maintained clean and free "
                                      "from impurities (najis). / 당사의 생산 시설은 돼지고기 및 그 부산물로부터 완전히 "
                                      "자유로우며, 비할랄 제품으로부터의 교차 오염이 없음을 선언합니다. 생산 시설과 모든 "
                                      "장비는 깨끗하고 불순물(나지스)로부터 자유로운 상태를 유지합니다."})
    B.append({"type": "kv", "label": "Date / 날짜", "value": today})
    B.append({"type": "signature", "slots": [{"role": "Name & Position / 성명·직책", "name": resp, "signed": False}]})
    B.append({"type": "heading", "text": "B. Required HPP Documents and Logs · 필수 HPP 문서·기록", "level": 2})
    B.append({"type": "table", "headers": ["No", "Item / 항목", "Completion / 완료", "Evidence / 증빙"],
              "widths": [0.07, 0.45, 0.15, 0.33], "rows": _m.SJPH_HPP_DOCS})
    # ---------- 4. Product Criteria ----------
    B.append({"type": "heading", "text": "4. Product Criteria · 제품 기준", "level": 2})
    B.append({"type": "heading", "text": "4.1 Product Design · 제품 디자인", "level": 2})
    B.append({"type": "para", "text": "Product names, logos, packaging, and images are not in conflict with "
                                      "Islamic law or social norms. Form-3 lists all products manufactured and "
                                      "indicates which are submitted for halal certification. / 제품명·로고·포장·이미지는 "
                                      "이슬람 율법이나 사회적 규범과 충돌하지 않습니다. Form-3(생산 제품 목록)에 제조된 모든 "
                                      "제품과 할랄 인증 신청 제품을 표시합니다."})
    prod_rows = [[str(i + 1), p.name, v(p.category), v(p.registration_type), v(p.status)]
                 for i, p in enumerate(prods)] or [["—", D, D, D, D]]
    B.append({"type": "table", "headers": ["No", "Product / 제품명", "Category / 분류", "Reg. Type / 등록유형", "Status / 상태"],
              "widths": [0.07, 0.35, 0.23, 0.2, 0.15], "rows": prod_rows})
    B.append({"type": "heading", "text": "4.2 Labeling and Identification · 라벨링 및 식별", "level": 2})
    B.append({"type": "para", "text": "Certified products carry the Halal Label on the packaging in a visible, "
                                      "durable location. Each product has an identification code (e.g., batch "
                                      "number, production date) for traceability. / 인증된 제품은 포장에 눈에 잘 띄고 "
                                      "내구성 있는 위치에 할랄 라벨을 표시하며, 각 제품은 추적성을 위한 식별 코드(예: 배치 "
                                      "번호, 생산 날짜)를 가집니다."})
    # ---------- 5. Monitoring and Evaluation ----------
    B.append({"type": "heading", "text": "5. Monitoring and Evaluation · 모니터링 및 평가", "level": 2})
    B.append({"type": "heading", "text": "5.1 Internal Audit · 내부 감사", "level": 2})
    B.append({"type": "para", "text": "An internal HPAS audit is conducted at least once a year to evaluate the "
                                      "consistency of implementation. Audit results are documented. / HPAS 내부 감사는 "
                                      "구현의 일관성을 평가하기 위해 1년에 최소 한 번 수행되며, 결과는 문서화됩니다."})
    B.append({"type": "heading", "text": "5.2 Management Review · 경영 검토", "level": 2})
    B.append({"type": "para", "text": "Management reviews the implementation of HPAS to ensure effectiveness. The "
                                      "results of the review are reported to the BPJPH. / 경영진은 HPAS의 효과성을 "
                                      "보장하기 위해 구현을 검토하며, 결과는 BPJPH에 보고됩니다."})
    # ---------- 종결 서약 ----------
    B.append({"type": "heading", "text": "Closing Statement · 종결 서약", "level": 2})
    B.append({"type": "para", "text": _m.SJPH_CLOSING})
    B.append({"type": "signature", "slots": [{"role": "Name & Position / 성명·직책", "name": resp, "signed": False}]})
    # ---------- HPAS 5요소 준비도(내부 진행 참고) ----------
    B.append({"type": "heading", "text": "HPAS 5-Element Readiness · HPAS 5요소 준비도", "level": 2})
    chap_rows = [[str(idx + 1), _m.HPAS_KO.get(el, el), (o.status if o else "-"), (o.note if o and o.note else "-")]
                 for idx, el in enumerate(_m.HPAS_ELEMENTS) for o in [have.get(el)]]
    B.append({"type": "table", "headers": ["Ch", "Element / 기준", "Status / 상태", "Note / 비고"],
              "widths": [0.1, 0.34, 0.18, 0.38], "rows": chap_rows})
    # ---------- 부록(17종) + 증빙 게이트 ----------
    _APPX = _m.sjph_appendices(c.scheme)   # 제품/물류에 따라 부록 세트가 다르다
    B.append({"type": "heading", "text": "Appendices · 부록 (17종, 증빙 소스)", "level": 2})
    appx_rows, done, upload_total = [], 0, 0
    for i, (label, typ, key) in enumerate(_APPX):
        if typ == "auto":
            st = "자동생성"
        else:
            upload_total += 1
            st = "완료" if (key and key in ev) else "미첨부"
            if st == "완료":
                done += 1
        appx_rows.append([str(i + 1), label, ("자동생성" if typ == "auto" else "증빙업로드"), st])
    B.append({"type": "table", "headers": ["No", "Appendix / 부록", "Source / 소스", "Status / 상태"],
              "widths": [0.08, 0.54, 0.18, 0.2], "rows": appx_rows})
    gate_ok = (done == upload_total)
    B.append({"type": "para", "text": ("✔ 전 증빙 완료 — Manual SJPH 생성 가능. 자동생성 후 실물 사본 보관 필수."
                                       if gate_ok else
                                       "⚠ 증빙 미완료(%d/%d) — 전 항목 완료 전까지 공식 Manual SJPH 생성 비활성. 본 문서는 준비용 초안." % (done, upload_total))})
    B.append({"type": "spacer", "h": 8})
    B.append({"type": "para", "text": "※ 하람·고위험 원재료는 증빙 필수. 공식 SJPH는 BPJPH/SIHALAL 절차로 확정."})
    return B


def _sjph_blocks_to_text(company, blocks):
    """SJPH 블록 → gen-doc 저장용 텍스트(회사명·감독관명 등 내용 포함). 버전관리 content."""
    L = ["[SJPH/HPAS Manual — %s]" % company]
    for b in blocks or []:
        t = b.get("type")
        if t == "heading":
            L += ["", "== %s ==" % b.get("text", "")]
        elif t == "para":
            L.append(b.get("text", ""))
        elif t == "kv":
            L.append("%s: %s" % (b.get("label", ""), b.get("value", "")))
        elif t == "table":
            L.append(" | ".join(str(x) for x in b.get("headers", [])))
            for r in b.get("rows", []):
                L.append(" | ".join(str(x) for x in r))
        elif t == "signature":
            for s in b.get("slots", []):
                L.append("[서명] %s: %s" % (s.get("role", ""), s.get("name", "") or "—"))
    return "\n".join(L)


# ===== SJPH Manual — 원본 docx 템플릿 병합 (회의 2026-07-10: 기준 파일과 완전히 동일한 양식) =====
SJPH_TEMPLATE_DOCX = os.path.join(os.path.dirname(_m.__file__), "assets", "GLHAC_HPAS_SJPH_Template.docx")


# ===== SRS ⑨ 양식 관리(DOC-04) — 서식(F-) 업로드·버전·적용일, 코드 자산은 기본값 =====
FORM_KEYS = {
    "factory_audit": {"label": "현장심사 보고서 서식 (F-17)", "default": None},
    "sjph_manual": {"label": "SJPH 매뉴얼 서식 (F-12)", "default": SJPH_TEMPLATE_DOCX},
}


def _forms_dir(key):
    d = os.path.join(os.path.realpath(os.environ.get("GLHAC_UPLOAD_DIR", "/tmp")), "forms", key)
    os.makedirs(d, exist_ok=True)
    return d


def _form_versions(db, org_id, key):
    evs = (db.query(models.WorkflowEvent).filter_by(case_id="forms:" + (org_id or "org_demo"), action="form.version")
           .order_by(models.WorkflowEvent.created_at.asc()).all())
    out = [dict(e.payload or {}, at=e.created_at.isoformat() if e.created_at else None, by=e.actor_id) for e in evs
           if (e.payload or {}).get("key") == key]
    return out


def _form_active(db, org_id, key):
    """활성 버전 — 마지막 'activate' 가 가리키는 버전, 없으면 마지막 업로드."""
    vs = _m._form_versions(db, org_id, key)
    act = [v for v in vs if v.get("op") == "activate"]
    ups = [v for v in vs if v.get("op") == "upload"]
    if act:
        n = act[-1].get("version")
        return next((u for u in ups if u.get("version") == n), None)
    return ups[-1] if ups else None


def _template_path(db, org_id, key, default):
    a = _m._form_active(db, org_id, key)
    if a and a.get("path") and os.path.exists(a["path"]):
        return a["path"]
    return default


@router.get("/admin/forms")
def admin_forms(user=Depends(auth.require_roles("operator", "fatwa_liaison", "auditor")), db: Session = Depends(get_db)):
    out = []
    for key, meta in _m.FORM_KEYS.items():
        vs = [v for v in _m._form_versions(db, user.get("org_id"), key) if v.get("op") == "upload"]
        a = _m._form_active(db, user.get("org_id"), key)
        out.append({"key": key, "label": meta["label"], "versions": vs, "active_version": a.get("version") if a else None,
                    "active_since": a.get("applied_at") if a else None, "using_default": a is None})
    return {"items": out}


@router.post("/admin/forms/{key}")
def admin_form_upload(key: str, body: dict = None, user=Depends(auth.require_roles("operator")), db: Session = Depends(get_db)):
    """서식 파일(docx)을 올리면 새 버전이 되고 즉시 적용된다(적용일 = 지금 또는 body.applied_at)."""
    import base64 as _b64
    if key not in _m.FORM_KEYS:
        raise HTTPException(404, {"code": "FORM_NOT_FOUND", "allowed": list(_m.FORM_KEYS)})
    b = dict(body or {})
    fn = (b.get("filename") or "").strip()
    if not fn.lower().endswith(".docx"):
        raise HTTPException(422, {"code": "DOCX_REQUIRED"})
    raw = _m._validate_upload(b.get("file_b64") or "", fn)
    data = _b64.b64decode(raw)
    if data[:2] != b"PK":
        raise HTTPException(422, {"code": "NOT_A_DOCX"})
    ups = [v for v in _m._form_versions(db, user.get("org_id"), key) if v.get("op") == "upload"]
    version = (ups[-1]["version"] + 1) if ups else 1
    path = os.path.join(_m._forms_dir(key), "v%d.docx" % version)
    with open(path, "wb") as fh:
        fh.write(data)
    shim = _m._billing_shim(user.get("org_id"))
    shim.case_id = "forms:" + (user.get("org_id") or "org_demo")
    payload = {"key": key, "op": "upload", "version": version, "filename": fn, "path": path, "size": len(data),
               "note": (b.get("note") or "").strip(), "applied_at": (b.get("applied_at") or datetime.utcnow().isoformat())}
    sm.record_event(db, shim, "forms", "forms", "form.version", user["role"], user["uid"], payload)
    sm.record_event(db, shim, "forms", "forms", "form.version", user["role"], user["uid"], {"key": key, "op": "activate", "version": version})
    db.commit()
    return {"ok": True, "key": key, "version": version}


@router.post("/admin/forms/{key}/activate")
def admin_form_activate(key: str, body: dict = None, user=Depends(auth.require_roles("operator")), db: Session = Depends(get_db)):
    """이전 버전으로 되돌리기(version=0 이면 코드 기본 서식)."""
    if key not in _m.FORM_KEYS:
        raise HTTPException(404, {"code": "FORM_NOT_FOUND"})
    try:
        version = int((body or {}).get("version"))
    except (TypeError, ValueError):
        raise HTTPException(422, {"code": "BAD_VERSION"})
    ups = {v["version"] for v in _m._form_versions(db, user.get("org_id"), key) if v.get("op") == "upload"}
    if version != 0 and version not in ups:
        raise HTTPException(404, {"code": "VERSION_NOT_FOUND"})
    shim = _m._billing_shim(user.get("org_id"))
    shim.case_id = "forms:" + (user.get("org_id") or "org_demo")
    sm.record_event(db, shim, "forms", "forms", "form.version", user["role"], user["uid"], {"key": key, "op": "activate", "version": version})
    db.commit()
    return {"ok": True, "key": key, "active_version": version or None}


@router.get("/admin/forms/{key}/download")
def admin_form_download(key: str, version: int = Query(None), user=Depends(auth.require_roles("operator", "fatwa_liaison", "auditor")), db: Session = Depends(get_db)):
    from fastapi.responses import Response
    if key not in _m.FORM_KEYS:
        raise HTTPException(404, {"code": "FORM_NOT_FOUND"})
    ups = [v for v in _m._form_versions(db, user.get("org_id"), key) if v.get("op") == "upload"]
    v = next((u for u in ups if u.get("version") == version), None) if version else (_m._form_active(db, user.get("org_id"), key))
    path = v.get("path") if v else _m.FORM_KEYS[key]["default"]
    if not path or not os.path.exists(path):
        raise HTTPException(404, {"code": "FORM_FILE_MISSING"})
    with open(path, "rb") as fh:
        data = fh.read()
    return Response(content=data, media_type="application/vnd.openxmlformats-officedocument.wordprocessingml.document",
                    headers={"Content-Disposition": _m._content_disposition("%s_v%s.docx" % (key, (v or {}).get("version") or "default"))})


# ===== SRS ⑨ 문서 열람 권한표(DOC-05/06) =====
CLIENT_ROLES = {"applicant", "penyelia_halal", "pendamping_pph", "client"}
# doc_type → 열람 불가 역할. 없으면 전원 열람.
DOC_DENY = {
    "ai_second_analysis": CLIENT_ROLES | {"consultant"},        # D-04 기업·컨설턴트 비공개
    "preassess_report": {"fatwa_liaison"},                      # D-02R 샤리아 비공개
}
# 컨설턴트는 보기만 — 다운로드·인쇄(PDF) 불가 (DOC-06)
CONSULTANT_VIEW_ONLY = {"audit_report", "final_package", "fatwa_decree", "eligibility_notice", "contract", "esign_certificate"}


def _doc_can_view(user, doc_type):
    return user["role"] == "admin" or user["role"] not in _m.DOC_DENY.get(doc_type, set())


# ===== SRS ⑨ 심사 설정(ADM-04) =====
AUDIT_SETTINGS_DEFAULT = {"max_cases_per_auditor": 6, "decision_rule": "majority", "training_hours": 4, "quorum": FATWA_QUORUM}


def _audit_settings(db, org_id):
    ev = (db.query(models.WorkflowEvent).filter_by(case_id="billing-defaults:" + (org_id or "org_demo"), action="audit.settings")
          .order_by(models.WorkflowEvent.created_at.desc()).first())
    out = dict(_m.AUDIT_SETTINGS_DEFAULT)
    if ev and isinstance((ev.payload or {}).get("settings"), dict):
        out.update({k: v for k, v in ev.payload["settings"].items() if k in out and k != "quorum"})
    out["quorum"] = _m.FATWA_QUORUM
    return out


@router.get("/admin/audit-settings")
def get_audit_settings(user=Depends(auth.require_roles("operator", "fatwa_liaison", "auditor")), db: Session = Depends(get_db)):
    return _m._audit_settings(db, user.get("org_id"))


@router.post("/admin/audit-settings")
def set_audit_settings(body: dict = None, user=Depends(auth.require_roles("operator")), db: Session = Depends(get_db)):
    b = dict(body or {})
    if "quorum" in b:
        raise HTTPException(422, {"code": "QUORUM_FIXED", "quorum": _m.FATWA_QUORUM})
    if "decision_rule" in b and b["decision_rule"] not in ("majority", "unanimous"):
        raise HTTPException(422, {"code": "BAD_DECISION_RULE"})
    for k in ("max_cases_per_auditor", "training_hours"):
        if k in b:
            try:
                b[k] = int(b[k])
            except (TypeError, ValueError):
                raise HTTPException(422, {"code": "BAD_" + k.upper()})
            if not (1 <= b[k] <= 100):
                raise HTTPException(422, {"code": "BAD_" + k.upper()})
    sm.record_event(db, _m._billing_shim(user.get("org_id")), "settings", "settings", "audit.settings", user["role"], user["uid"], {"settings": b})
    db.commit()
    return _m._audit_settings(db, user.get("org_id"))


def _sjph_docx_para_replace(p, repl):
    txt = p.text
    new = txt
    for k, v in repl.items():
        if k in new:
            new = new.replace(k, v)
    if new != txt:
        if p.runs:
            p.runs[0].text = new
            for r in p.runs[1:]:
                r.text = ""
        else:
            p.add_run(new)


def _sjph_xml_text_replace(el, repl):
    """w:t 노드를 직접 순회하며 치환 — sdt(콘텐츠 컨트롤) 등 Paragraph.runs가 못 보는 영역 보강.
    한 w:t 안에 온전히 들어있는 플레이스홀더만 처리한다(문단 단위 치환의 후처리용)."""
    from docx.oxml.ns import qn as _qn
    for t in el.iter(_qn("w:t")):
        s = t.text or ""
        if not s:
            continue
        new = s
        for k, v in repl.items():
            if k in new:
                new = new.replace(k, v)
        if new != s:
            t.text = new


def _sjph_docx_cell_set(cell, value):
    p = cell.paragraphs[0]
    if p.runs:
        p.runs[0].text = str(value)
        for r in p.runs[1:]:
            r.text = ""
    else:
        p.add_run(str(value))


def _sjph_docx_label_fill(tbl, prefix, value):
    """라벨 폼 셀(예: 'Date 날짜')에 값을 굵게 덧붙임 — 첫 매칭 셀만."""
    v = "" if value is None else str(value).strip()
    if not v:
        return
    for row in tbl.rows:
        for cell in row.cells:
            t = cell.text.strip()
            if t.startswith(prefix) and v not in t:
                run = cell.add_paragraph().add_run(v)
                run.bold = True
                return


def _sjph_clone_rows(tbl, proto_ri, anchor_ri, n):
    """proto_ri 행을 서식 원형으로 n개 복제해 anchor_ri 행 '뒤에' 순서대로 삽입.
    addnext를 연속 호출하면 역순이 되므로 커서를 갱신해 순방향을 유지한다."""
    if n <= 0:
        return
    import copy as _copy
    proto = tbl.rows[proto_ri]._tr
    cur = tbl.rows[anchor_ri]._tr
    for _ in range(n):
        tr = _copy.deepcopy(proto)
        cur.addnext(tr)
        cur = tr


def _sjph_drop_rows(tbl, from_ri, to_ri):
    """from_ri..to_ri(포함) 행을 역순으로 삭제. 인덱스 밀림 방지."""
    for ri in range(to_ri, from_ri - 1, -1):
        if ri < 0 or ri >= len(tbl.rows):
            continue
        tr = tbl.rows[ri]._tr
        tr.getparent().remove(tr)


def _sjph_fill_row(cells, vals):
    """vals를 cells에 순서대로 채운다. 빈 값도 반드시 써서 템플릿 샘플 텍스트를 지운다."""
    for ci, v in enumerate(vals[:len(cells)]):
        _m._sjph_docx_cell_set(cells[ci], v)


def _sjph_para_after(par):
    """python-docx에는 insert-after가 없어 oxml로 직접 다음 위치에 문단 생성."""
    from docx.oxml import OxmlElement
    from docx.text.paragraph import Paragraph
    el = OxmlElement("w:p")
    par._p.addnext(el)
    return Paragraph(el, par._parent)


# 빌더 섹션 → 템플릿 삽입 앵커(해당 문단 바로 뒤에 이미지 임베드)
SJPH_IMAGE_ANCHORS = {
    "org_chart": "B. Halal Management Team",
    "material_process": "Appendix 11. Production Process Flowchart",
    "halal_declaration": "Appendix 2. Halal Management Team appointment letter",
}


def _sjph_insert_layout_images(doc, db, case_id):
    """매뉴얼 빌더에서 드롭한 이미지(조직도·공정도·서명)를 docx 해당 위치에 삽입."""
    import base64 as _b64
    import io as _io
    from docx.shared import Inches
    try:
        inserts = (_m._sjph_manual_layout_view(db, case_id).get("inserts") or {})
    except Exception:
        return
    for key, ins in inserts.items():
        anchor = _m.SJPH_IMAGE_ANCHORS.get(key)
        doc_id = (ins or {}).get("document_id")
        if not anchor or not doc_id:
            continue
        d = db.get(models.DocumentAsset, doc_id)
        if not d or not d.content_b64 or not str(d.content_type or "").startswith("image/") or d.case_id != case_id:
            continue   # 비이미지(PDF 등)는 원문 보관만 / 타 케이스 자산은 IDOR 차단
        par = next((p for p in doc.paragraphs if p.text.strip().startswith(anchor)), None)
        if par is None:
            continue
        try:
            img = _b64.b64decode(d.content_b64)
            cap_p = _m._sjph_para_after(par)
            run = cap_p.add_run()
            run.add_picture(_io.BytesIO(img), width=Inches(5.5))
            cap = (ins or {}).get("caption") or ins.get("filename") or ""
            if cap:
                _m._sjph_para_after(cap_p).add_run(str(cap)[:600]).italic = True
        except Exception as e:
            log.warning("sjph 이미지 임베드 실패(%s): %s", key, e)
    _m._sjph_insert_uploaded_images(doc, db, case_id, set(inserts or {}))


# 빌더에서 드롭하지 않아도, 업체가 올린 파일이 있으면 그 자리에 넣는다.
# ZIP·RAR 로 한꺼번에 올린 업체는 빌더를 거치지 않는다 — 그러면 매뉴얼의 공정도·배치도
# 자리가 제목만 남아 빈다. 파일이 있는데 비워 두는 건 매뉴얼로서 의미가 없다.
# 부록·본문 도면 자리(슬롯) — 어떤 문서가 어디로 가는지의 정의. 자동 추정은 '초안'이고
# 사람이 지정한 값이 언제나 이긴다. 조용히 추측해 넣고 틀려도 아무도 모르는 구조를
# 없애기 위해, 슬롯마다 무엇이 왜 선택됐는지 화면에 내보낸다.
SJPH_SLOT_LABELS = {
    "halal_policy": ("할랄 방침문", "Halal policy statement", "Pernyataan kebijakan halal"),
    "halal_training": ("할랄 교육자료", "Halal training material", "Materi pelatihan halal"),
    "facility_layout": ("시설 배치도(부록 9)", "Facility layout (Appendix 9)",
                        "Denah fasilitas (Lampiran 9)"),
    "material_process": ("제조공정도(부록 11)", "Process flowchart (Appendix 11)",
                         "Diagram alir proses (Lampiran 11)"),
    "body_layout": ("시설 배치도(본문)", "Facility layout (body)", "Denah fasilitas (isi)"),
    "body_process": ("제조공정도(본문)", "Process flowchart (body)", "Diagram alir (isi)"),
}
SJPH_PLACEMENT_ACTION = "sjph_manual.placement"

_SJPH_DOC_FALLBACK = {
    # 부록 1은 '할랄 방침문'(대표 서명본), 부록 3은 '할랄 교육자료'다. 둘 다 파일명이
    # Halal_ 로 시작해 헷갈리기 쉬운데 서류로서 전혀 다르다 — 방침문이 아무 데도 안 들어가고
    # 교육 게시물이 방침 자리를 차지하고 있었다(실측: Halal_Policy.pdf / Halal_Posters.pdf).
    "halal_policy": ("Appendix 1. Halal Policy Poster", "term", "KEBIJAKAN_HALAL",
                     "할랄 방침문 · Halal policy statement"),
    "halal_training": ("Appendix 3. Halal Education training material",
                       "evidence", "training",
                       "할랄 교육자료 · Halal training material"),
    "facility_layout": ("Appendix 9. Production facility layout",
                        "evidence", "facility_layout",
                        "시설 배치도 · Production facility layout"),
    "material_process": ("Appendix 11. Production Process Flowchart",
                         "doc_type", "process_flow",
                         "제조공정도 · Production process flowchart"),
    # 본문에도 도면 자리가 따로 있다. 부록에만 넣으면 본문 '생산 시설 배치도 /
    # 생산 공정 흐름도' 항목이 제목만 남아 빈다 — 매뉴얼을 읽는 사람은 본문부터 본다.
    "body_layout": ("생산 시설 배치도", "evidence", "facility_layout",
                    "시설 배치도 · Production facility layout"),
    "body_process": ("생산 공정 흐름도", "doc_type", "process_flow",
                     "제조공정도 · Production process flowchart"),
}


def _sjph_placement_override(db, case_id):
    """사람이 지정한 배치(slot → document_id). latest-wins. 없으면 빈 dict."""
    e = (db.query(models.WorkflowEvent)
         .filter(models.WorkflowEvent.case_id == case_id,
                 models.WorkflowEvent.action == _m.SJPH_PLACEMENT_ACTION)
         .order_by(models.WorkflowEvent.created_at.desc()).first())
    raw = ((e.payload or {}).get("slots") if e else None) or {}
    return {k: v for k, v in raw.items() if k in _m._SJPH_DOC_FALLBACK}


def _sjph_pick_for_slot(db, case_id, key, docs=None, ev=None, by_id=None, lang="ko"):
    """슬롯에 들어갈 문서와 그 근거 — (문서, 근거) 또는 (None, 사유). 근거는 lang 을 따른다."""
    from .. import domain_dict as _dd2
    spec = _m._SJPH_DOC_FALLBACK.get(key)
    if not spec:
        return None, "unknown_slot"
    _anchor, kind, want, _cap = spec
    docs = docs if docs is not None else \
        db.query(models.DocumentAsset).filter_by(case_id=case_id).all()
    if ev is None:
        ev = {e.item_key: e.document_id
              for e in db.query(models.SjphEvidence).filter_by(case_id=case_id).all()}
    by_id = by_id if by_id is not None else {d.document_id: d for d in docs}
    # 근거 앞머리는 심사자가 읽는 문구다 — 화면 언어를 따르지 않으면 인니어 화면에 한글이 뜬다
    li = {"ko": 0, "en": 1, "id": 2}.get((lang or "ko").lower(), 0)
    why = {"doc_type": ("문서유형", "doc type", "jenis dokumen"),
           "term": ("사전", "dictionary", "kamus"),
           "evidence": ("증빙", "evidence", "bukti")}
    if kind == "doc_type":
        d = next((x for x in docs if x.doc_type == want), None)
        return d, ("%s=%s" % (why["doc_type"][li], want))
    if kind == "term":
        for x in docs:
            base = re.sub(r"\.[A-Za-z0-9]{2,5}$", "", x.filename or "")
            if _dd2.lookup(base) == want:
                return x, ("%s %s" % (why["term"][li], want))
        return None, ("%s %s" % (why["term"][li], want))
    return by_id.get(ev.get(want)), ("%s %s" % (why["evidence"][li], want))


def _sjph_insert_uploaded_images(doc, db, case_id, already):
    """업로드된 서류에서 도면·사진을 찾아 해당 부록 자리에 넣는다.

    우선순위: 빌더 삽입 > 사람이 지정한 배치 > 자동 추정. 사람이 '비움'으로 지정하면
    자동 추정으로 되돌아가지 않는다 — 지운 걸 다시 채워 넣으면 지정한 의미가 없다."""
    import io as _io
    from docx.shared import Inches
    override = _m._sjph_placement_override(db, case_id)
    docs = db.query(models.DocumentAsset).filter_by(case_id=case_id).all()
    ev = {e.item_key: e.document_id
          for e in db.query(models.SjphEvidence).filter_by(case_id=case_id).all()}
    by_id = {d.document_id: d for d in docs}
    for key, (anchor, kind, want, caption) in _m._SJPH_DOC_FALLBACK.items():
        if key in already:
            continue          # 빌더에서 직접 넣은 게 있으면 그쪽이 우선
        if key in override:
            oid = override[key]
            if not oid:
                continue                      # 사람이 '비움'으로 지정
            d = by_id.get(oid)
            if d is None:
                continue                      # 지정한 문서가 사라짐 — 자동으로 덮지 않는다
        else:
            d, _why = _m._sjph_pick_for_slot(db, case_id, key, docs, ev, by_id)
        img = _m._doc_image_bytes(d)
        if not img:
            continue
        par = next((p for p in doc.paragraphs if p.text.strip().startswith(anchor)), None)
        if par is None:
            continue
        try:
            cap_p = _m._sjph_para_after(par)
            cap_p.add_run().add_picture(_io.BytesIO(img), width=Inches(5.5))
            tail = _m._sjph_para_after(cap_p)
            tail.add_run("%s — %s" % (caption, d.filename or "")).italic = True
            if key == "facility_layout":     # 배치도 뒤에 현장·공장 사진을 이어 붙인다
                # 이미 도면으로 넣은 파일(배치도·공정도)은 사진으로 또 넣지 않는다.
                _used = {d.document_id}
                _pf = (db.query(models.DocumentAsset)
                       .filter_by(case_id=case_id, doc_type="process_flow").first())
                if _pf is not None:
                    _used.add(_pf.document_id)
                for sp in _m._site_photo_docs(db, case_id, _used, limit=3):
                    simg = _m._doc_image_bytes(sp)
                    if not simg:
                        continue
                    ip = _m._sjph_para_after(tail)
                    ip.add_run().add_picture(_io.BytesIO(simg), width=Inches(5.5))
                    tail = _m._sjph_para_after(ip)
                    tail.add_run("현장 사진 · Site photo — %s" % (sp.filename or "")).italic = True
        except Exception as e:  # noqa: BLE001
            log.warning("sjph 업로드 이미지 삽입 실패(%s): %s", key, e)


def _sjph_stamp_bytes(db, doc_id, case_id):
    """DocumentAsset id → 이미지 bytes. 이미지가 아니거나 타 케이스 자산이면 None."""
    if not doc_id:
        return None
    d = db.get(models.DocumentAsset, doc_id)
    if not d or not d.content_b64 or not str(d.content_type or "").startswith("image/"):
        return None
    if d.case_id != case_id:
        log.warning("sjph 도장 IDOR 차단 — doc=%s case=%s", doc_id, case_id)
        return None
    try:
        import base64 as _b64
        return _b64.b64decode(d.content_b64)
    except Exception:
        return None


def _sjph_cell_stamp(cell, img, width_in=1.1):
    """셀에 도장 이미지 삽입 — add_picture는 run에만 가능."""
    import io as _io
    from docx.shared import Inches
    # 셀에 라벨 텍스트가 있으면 그 아래 새 문단에, 빈 셀이면 첫 문단을 재사용
    p = cell.paragraphs[0] if (cell.paragraphs and not cell.text.strip()) else cell.add_paragraph()
    p.add_run().add_picture(_io.BytesIO(img), width=Inches(width_in))


def _sjph_insert_stamps(doc, db, case_id):
    """서명자 이름·직책·도장을 템플릿 서명칸에 병합. 도장이 없어도 [SIGN]류 자리표시자는 지운다(빈 서명란 유지)."""
    try:
        signers = _m._sjph_norm_signers((_m._sjph_manual_layout_latest(db, case_id) or {}).get("signers"))
    except Exception:
        signers = {}
    import io as _io2
    from docx.shared import Inches as _Inches2
    cache = {}

    def _img(key):
        sid = (signers.get(key) or {}).get("stamp_document_id")
        if not sid:
            return None
        if sid not in cache:
            cache[sid] = _m._sjph_stamp_bytes(db, sid, case_id)
        return cache[sid]

    def _label(key):
        v = signers.get(key) or {}
        return "\n".join([x for x in [v.get("name") or "", v.get("position") or ""] if x])

    star_seen = 0
    for t in doc.tables:
        try:
            # (a) 1행 2열 서명표 — 별표는 표지(GL-HAC 심사원·샤리아), 나머지는 본문 대표 서약
            if len(t.rows) == 1 and len(t.columns) == 2:
                lbl = t.rows[0].cells[0].text.strip()
                if not lbl.startswith("Name & Position"):
                    continue
                if lbl.rstrip().endswith("*"):
                    key = "glhac_auditor" if star_seen == 0 else "glhac_sharia"
                    star_seen += 1
                else:
                    key = "ceo"
                txt = _label(key)
                if txt:
                    run = t.rows[0].cells[0].add_paragraph().add_run(txt)
                    run.bold = True
                img = _img(key)
                if img is not None:
                    _m._sjph_cell_stamp(t.rows[0].cells[1], img)
            # (b) 4열 CEO/Halal Supervisor 표 — 끝에서 두 번째 행이 도장 자리
            elif len(t.columns) == 4 and len(t.rows) >= 3:
                last = t.rows[-1].cells
                if not last[0].text.strip().startswith("CEO"):
                    continue
                if not last[3].text.strip().startswith("Halal Supervisor"):
                    continue
                srow = t.rows[-2].cells
                ci = _img("ceo")
                if ci is not None:
                    _m._sjph_cell_stamp(srow[0], ci)
                si = _img("halal_supervisor")
                if si is not None:
                    _m._sjph_cell_stamp(srow[3], si)
        except Exception as e:
            log.warning("sjph 도장 삽입 실패: %s", e)
    # 텍스트 플레이스홀더형 서명 자리 — [CEO SIGN]/[CEO 서명]은 대표자 도장, [SIGN]은 실물 서명란(비움)
    from docx.oxml.ns import qn as _qn2
    from docx.text.paragraph import Paragraph as _Para2
    ceo_img = _img("ceo")
    for _p in list(doc.element.body.iter(_qn2("w:p"))):
        try:
            para = _Para2(_p, doc)
            txt = para.text.strip()
            if txt in ("[CEO SIGN]", "[CEO 서명]"):
                for r in para.runs:
                    r.text = ""
                if ceo_img is not None:
                    para.add_run().add_picture(_io2.BytesIO(ceo_img), width=_Inches2(1.1))
            elif txt == "[SIGN]":
                for r in para.runs:
                    r.text = ""
        except Exception as e:
            log.warning("sjph 서명 자리 처리 실패: %s", e)


def _sjph_tbl(doc, ri, ci, needle, ncols=None):
    """헤더 문구로 표를 찾는다 — 표 인덱스는 템플릿이 바뀌면 밀린다."""
    for t in doc.tables:
        if ncols is not None and len(t.columns) != ncols:
            continue
        if len(t.rows) > ri and len(t.rows[ri].cells) > ci:
            if needle.lower() in t.rows[ri].cells[ci].text.strip().lower():
                return t
    return None


def _sjph_photo_records(db, case_id):
    """업체가 낸 기록물 사진(Catatan…)을 OCR해 표 행으로 복원 → {증빙키: [행]}.

    수량·날짜·담당자는 DB에 없고 이 사진 안에만 있다. 지어내지 않고 여기서 읽어 온다.
    좌표 기반이라 열이 섞여도 행이 복원된다. 실패하면 그 표는 빈칸으로 둔다."""
    import tempfile
    from .. import ai_local as _ai
    from .. import record_forms as _rf
    out = {}
    rows = (db.query(models.SjphEvidence).filter_by(case_id=case_id).all())
    doc_ids = {e.item_key: e.document_id for e in rows if e.document_id}
    for key in ("purchase_log", "receiving_log", "usage_log",
                "production_log", "distribution_log"):
        did = doc_ids.get(key)
        if not did:
            continue
        d = db.get(models.DocumentAsset, did)
        if not d or not d.content_b64 or not (d.content_type or "").startswith("image/"):
            continue
        try:
            # 인테이크에서 이미 읽어둔 게 있으면 그걸 쓴다 — 같은 사진을 매번 다시
            # OCR하느라 매뉴얼 한 번 만들 때마다 사진당 8~12초를 썼다.
            lines = d.ocr_lines
            if not lines:
                raw = base64.b64decode(str(d.content_b64).split(",")[-1])
                ext = "." + (d.filename or "x.png").rsplit(".", 1)[-1].lower()
                with tempfile.NamedTemporaryFile(suffix=ext, delete=False) as f:
                    f.write(raw)
                    path = f.name
                try:
                    lines = _ai.ocr_image(path, "korean").get("lines") or []
                finally:
                    os.unlink(path)
                if lines:            # 다음 생성부터는 읽지 않도록 남겨둔다
                    d.ocr_lines = lines[:4000]
                    db.commit()
            parsed = _rf.parse_rows(key, lines or [])
            if parsed:
                out[key] = parsed
        except Exception as e:  # noqa: BLE001
            log.warning("기록물 사진 해석 실패 %s: %s", key, e)
    return out


def _sjph_fill_record_tables(doc, mats, prods, links, c, photo=None):
    """부록 6·7·10·12·13 기록양식에 실데이터를 넣는다.

    지어내지 않는 것: 수량·입출고일자·생산일자는 플랫폼이 가진 값이 아니다. 인증 매뉴얼에
    없는 숫자를 채우면 그건 위조다. 그래서 아는 것(재료명·공급사·원산지·제품·판정·담당자)만
    채우고 모르는 칸은 업체가 적도록 비워 둔다."""
    pic = c.halal_supervisor or (c.profile_ext or {}).get("pic_name") or ""
    prod_of = {}
    if links and prods:
        pn = {p.product_id: p.name for p in prods}
        for l in links:
            prod_of.setdefault(l.material_id, pn.get(l.product_id, ""))

    def brand(m):
        return "%s – %s" % (m.name or "", m.supplier or "") if m.supplier else (m.name or "")

    photo = photo or {}
    # 부록 6 재료 구매기록 — r0·r1 헤더, r2~r6 데이터 5행, r7 'etc.'
    t = _m._sjph_tbl(doc, 0, 1, "material name – brand", 5)
    if t is not None:
        pr = photo.get("purchase_log")
        rows = ([[r["no"], r["name"], r.get("qty", ""), r.get("date", ""), r.get("pic", "") or pic]
                 for r in pr] if pr else
                [[str(i + 1), brand(m), "", "", pic] for i, m in enumerate(mats)])
        if rows:
            _m._sjph_records_into(t, 2, 6, rows)
    # 부록 7 입고검사 — r0 헤더, r1 데이터 1행뿐이라 복제해서 늘린다
    t = _m._sjph_tbl(doc, 0, 1, "arrival date", 5)
    pr = photo.get("receiving_log")
    if t is not None and pr:
        _m._sjph_records_into(t, 1, 1, [
            [r["no"], r.get("date", ""), r["name"], r.get("supplier", ""),
             r.get("conform", "")] for r in pr])
    elif t is not None and mats:
        _m._sjph_records_into(t, 1, 1, [
            [str(i + 1), "", brand(m), "%s%s" % (m.supplier or "",
                                                 (" / " + m.origin) if m.origin else ""),
             ("Conforming 적합" if m.screen_result in ("PASS", "CLEARED") else "Check 확인필요")]
            for i, m in enumerate(mats)])
    # 부록 10 재료·제품 보관기록 — r0·r1 헤더, r2~r6 데이터
    t = _m._sjph_tbl(doc, 0, 1, "material name", 8)
    pr = photo.get("usage_log")
    if t is not None and pr:
        _m._sjph_records_into(t, 2, 6, [
            [r["no"], r["name"], "", r.get("supplier", ""), r.get("in", ""),
             r.get("out", ""), r.get("qty", ""), r.get("pic", "") or pic] for r in pr])
    elif t is not None and mats:
        _m._sjph_records_into(t, 2, 6, [
            [str(i + 1), m.name or "", prod_of.get(m.material_id, ""), m.supplier or "",
             "", "", "", pic] for i, m in enumerate(mats)])
    # 부록 12 생산기록 — r0 헤더, r1 예시행, r2~r6 데이터
    t = _m._sjph_tbl(doc, 0, 4, "note", 5)
    pr = photo.get("production_log")
    if t is not None and pr:
        _m._sjph_records_into(t, 2, 6, [[r["no"], r.get("date", ""), r["name"],
                                      r.get("qty", ""), r.get("note", "")] for r in pr])
    elif t is not None and prods:
        _m._sjph_records_into(t, 2, 6, [[str(i + 1), "", p.name or "", "", ""]
                                     for i, p in enumerate(prods)])
    # 부록 13 유통·판매기록
    t = _m._sjph_tbl(doc, 0, 4, "destination", 5)
    pr = photo.get("distribution_log")
    if t is not None and pr:
        _m._sjph_records_into(t, 2, 6, [[r["no"], r.get("date", ""), r["name"],
                                      r.get("qty", ""), r.get("dest", "")] for r in pr])
    elif t is not None and prods:
        _m._sjph_records_into(t, 2, 6, [[str(i + 1), "", p.name or "", "", ""]
                                     for i, p in enumerate(prods)])


def _sjph_records_into(tbl, first_ri, last_ri, rows):
    """데이터행 구간(first_ri~last_ri)에 rows 를 채운다. 모자라면 복제, 남으면 삭제."""
    slots = last_ri - first_ri + 1
    n = len(rows)
    if n > slots:
        _m._sjph_clone_rows(tbl, first_ri, last_ri, n - slots)
    for i, vals in enumerate(rows):
        ri = first_ri + i
        if ri >= len(tbl.rows):
            break
        _m._sjph_fill_row(tbl.rows[ri].cells, vals)
    if n < slots:
        _m._sjph_drop_rows(tbl, first_ri + n, last_ri)


def _sjph_check_hpas_yes(doc):
    """HPAS 기준 설문(65행)의 '예' 칸에 체크. 질문 행만 대상이다.

    구분 기준은 물음표다. 대분류('COMMITMENT AND RESPONSIBILITY')·소제목('Halal Policy')·
    안내문('Questions can be added as needed')에는 체크하지 않는다 — 질문이 아닌 줄에
    답을 표시하면 서류가 이상해진다."""
    t = _m._sjph_tbl(doc, 1, 3, "yes", 6)
    if t is None:
        return 0
    n = 0
    for row in t.rows[2:]:
        cells = row.cells
        if len(cells) < 5:
            continue
        q = (cells[1].text or "").strip()
        if "?" not in q or q.lower().startswith("questions can be added"):
            continue
        _m._sjph_docx_cell_set(cells[3], "V")     # Yes 네
        _m._sjph_docx_cell_set(cells[4], "")      # No 아니요
        n += 1
    return n


FACTORY_AUDIT_TEMPLATE = os.path.join(os.path.dirname(_m.__file__), "assets",
                                      "GLHAC_Factory_Audit_Template.docx")
FORM_KEYS["factory_audit"]["default"] = FACTORY_AUDIT_TEMPLATE


def _doc_image_bytes(d):
    """문서 자산 → 이미지 바이트. PDF 는 첫 장을 그림으로 굽는다(배치도가 PDF 로 온다)."""
    if not d or not d.content_b64:
        return None
    try:
        raw = base64.b64decode(str(d.content_b64).split(",")[-1])
    except Exception:  # noqa: BLE001
        return None
    if (d.content_type or "").startswith("image/"):
        return raw
    if (d.content_type or "") == "application/pdf" or (d.filename or "").lower().endswith(".pdf"):
        try:
            import fitz
            with intake.pdf_access(), fitz.open(stream=raw, filetype="pdf") as pdf:
                dpi = intake.pdf_render_dpi(pdf[0], 150)
                return pdf[0].get_pixmap(dpi=dpi).tobytes("png") if dpi is not None else None
        except Exception:  # noqa: BLE001
            return None
    return None


# 파일명이 현장·공장을 가리키는 말들(3개 언어). 업체는 '창고 사진.pdf' 처럼 보내온다.
_SITE_WORDS = ("사진", "현장", "공장", "창고", "시설", "설비", "실사",
               "foto", "pabrik", "gudang", "ruang", "produksi", "fasilitas", "lokasi",
               "photo", "factory", "warehouse", "site", "facility", "plant")
# 부록 표에 이미 값으로 들어간 기록물 — 사진으로 또 붙이면 중복이다.
_RECORD_KEYS = ("purchase_log", "receiving_log", "usage_log",
                "production_log", "distribution_log")
# 사진이 아니라 '서류'인 유형 — 이름에 공장·사진이 들어가도 현장 사진으로 보지 않는다.
_NOT_A_PHOTO = ("factory_registration", "nib_business_license", "halal_certificate",
                "quality_cert", "coa_msds", "material_list", "product_list",
                "supplier_declaration", "sjph_manual", "origin_certificate")


def _site_photo_docs(db, case_id, exclude_ids=(), limit=4):
    """업로드된 파일 중 현장·공장 이미지를 고른다.

    업체는 별도 '현장사진' 유형으로 올리지 않고 그냥 파일로 넣는다(실측: '창고 사진.pdf').
    그래서 유형만 보지 않고 파일명도 함께 본다. 부록 표에 이미 쓰인 기록물 사진은 뺀다."""
    from .. import domain_dict as _dd
    ev = {e.document_id for e in db.query(models.SjphEvidence)
          .filter(models.SjphEvidence.case_id == case_id,
                  models.SjphEvidence.item_key.in_(_m._RECORD_KEYS)).all() if e.document_id}
    skip = set(exclude_ids) | ev
    out = []
    for d in (db.query(models.DocumentAsset).filter_by(case_id=case_id)
              .order_by(models.DocumentAsset.created_at).all()):
        if d.document_id in skip or len(out) >= limit:
            continue
        name = (d.filename or "").lower()
        # 서류는 사진이 아니다. '공장등록증'이 '공장'이라는 글자 때문에 현장 사진으로
        # 잡히던 오탐을 막는다(실측). 유형이 이미 밝혀진 증서·목록류는 제외한다.
        if d.doc_type in _m._NOT_A_PHOTO:
            continue
        # 부록 표에 값으로 들어간 기록물(Catatan…)도 사진으로 또 붙이지 않는다.
        base = re.sub(r"\.[A-Za-z0-9]{2,5}$", "", d.filename or "")
        if _dd.evidence_key_of(base) in _m._RECORD_KEYS:
            continue
        is_photo_type = d.doc_type in ("onsite_evidence_photo", "product_photo",
                                       "mock_evidence_photo", "facility_photo")
        if not (is_photo_type or any(w in name for w in _m._SITE_WORDS)):
            continue
        if not ((d.content_type or "").startswith("image/") or name.endswith(".pdf")):
            continue
        out.append(d)
    return out


def _fa_insert_images(doc, db, c, lang="ko"):
    """'Manufacturing Process Diagram / 제조공정도' 제목 아래에 실제 도면을 넣는다.

    제목만 있고 그림이 없으면 심사 보고서로서 의미가 없다 — 공정 흐름은 그림으로 봐야 한다.
    업체가 낸 공정도·시설배치도·현장 사진을 순서대로 붙인다. 없으면 없다고 적는다."""
    import io as _io
    from docx.enum.text import WD_ALIGN_PARAGRAPH as _AL
    from docx.shared import Inches as _In

    L = _dd_mod.text_fn(lang)
    anchor = next((p for p in doc.paragraphs
                   if p.text.strip().startswith("Manufacturing Process Diagram")), None)
    if anchor is None:
        return
    docs = db.query(models.DocumentAsset).filter_by(case_id=c.case_id).all()
    ev = {e.item_key: e.document_id
          for e in db.query(models.SjphEvidence).filter_by(case_id=c.case_id).all()}
    by_id = {d.document_id: d for d in docs}
    picks = []
    pf = next((d for d in docs if d.doc_type == "process_flow"), None)
    if pf is not None:
        picks.append((pf, L("제조공정도")))
    lay = by_id.get(ev.get("facility_layout"))
    if lay is not None:
        picks.append((lay, L("시설 배치도")))
    used = {x.document_id for x, _c in picks}
    for d in _m._site_photo_docs(db, c.case_id, used, limit=3):
        picks.append((d, L("현장 사진")))
    cur, added = anchor, 0
    for d, cap in picks:
        img = _m._doc_image_bytes(d)
        if not img:
            continue
        para = doc.add_paragraph()
        para.alignment = _AL.CENTER
        try:
            para.add_run().add_picture(_io.BytesIO(img), width=_In(5.9))
        except Exception as e:  # noqa: BLE001
            log.warning("현장심사 이미지 삽입 실패 %s: %s", d.filename, e)
            continue
        capp = doc.add_paragraph()
        capp.alignment = _AL.CENTER
        capp.add_run("%s — %s" % (cap, d.filename or "")).italic = True
        cur._p.addnext(capp._p)
        cur._p.addnext(para._p)
        cur = capp
        added += 1
    if not added:
        note = doc.add_paragraph()
        note.add_run("제출된 공정도 이미지가 없습니다 · No process diagram submitted").italic = True
        anchor._p.addnext(note._p)


def _fa_fill_products(doc, db, c, prods, lang="ko"):
    """제품표(No / Name / Image) — 제품명·설명과 업체가 올린 제품 사진을 넣는다.

    LPH가 보는 보고서에서 '무엇을 심사했는가'를 보여주는 자리다. 사진 없이 이름만 있으면
    심사 대상이 특정되지 않는다. 없는 것은 지어내지 않고 '미제출'로 남긴다 —
    빈칸으로 두면 누락인지 원래 없는 것인지 구분되지 않는다."""
    import io as _io
    from docx.shared import Inches as _In

    tbl = next((t for t in doc.tables
                if len(t.columns) == 3 and t.rows
                and t.rows[0].cells[0].text.strip().lower() == "no"
                and t.rows[0].cells[2].text.strip().lower().startswith("image")), None)
    if tbl is None or not prods:
        return
    photos = {}
    for d in (db.query(models.DocumentAsset)
              .filter(models.DocumentAsset.case_id == c.case_id,
                      models.DocumentAsset.doc_type == "product_photo",
                      models.DocumentAsset.product_id.isnot(None))
              .order_by(models.DocumentAsset.created_at.asc()).all()):
        photos.setdefault(d.product_id, []).append(d)

    first, last = 1, len(tbl.rows) - 1
    slots = last - first + 1
    if len(prods) > slots:
        _m._sjph_clone_rows(tbl, first, last, len(prods) - slots)
    for i, p in enumerate(prods):
        ri = first + i
        if ri >= len(tbl.rows):
            break
        cells = tbl.rows[ri].cells
        desc = (p.description or "").strip()
        name = p.name or ""
        _m._sjph_docx_cell_set(cells[0], str(i + 1))
        # 템플릿 실측: 이름 아래 줄에 설명이 붙는다("YUMTEA … / Vitamin Ion powder …")
        _m._sjph_docx_cell_set(cells[1], (name + ("\n" + desc if desc else "")))
        # 첫 장이 깨져 있으면(전송 중 잘린 파일 등) 다음 장을 쓴다 —
        # 사진은 여러 장 올라오는데 한 장 실패로 '미제출'이 되면 낸 것이 없어진 것처럼 보인다.
        placed = False
        for d in photos.get(p.product_id, []):
            img = _m._doc_image_bytes(d)
            if not img:
                continue
            try:
                _m._sjph_docx_cell_set(cells[2], "")
                _m._sjph_cell_stamp(cells[2], img, width_in=1.9)
                placed = True
                break
            except Exception as e:  # noqa: BLE001
                log.warning("제품 사진 삽입 실패 %s (%s): %s", name, d.filename, e)
        if not placed:
            _m._sjph_docx_cell_set(cells[2], _dd_mod.text("사진 미제출 · No photo", lang))
    if len(prods) < slots:
        _m._sjph_drop_rows(tbl, first + len(prods), last)


def _factory_audit_docx_bytes(db, c, lang="ko"):
    """현장심사 보고서 — 기준 템플릿(Factory Audit Template.docx)에 실데이터를 병합.

    예전에는 블록을 코드로 그려 PDF를 만들었다. 그래서 오디터가 쓰는 정식 양식(회사정보
    폼·재료표 C/NC·심사원 서명란)과 모양이 달랐다. SJPH 매뉴얼과 같은 방식으로 바꿔,
    양식은 템플릿 원본 그대로 두고 값만 채운다."""
    import io as _io
    import docx as _docx
    doc = _docx.Document(_m._template_path(db, c.org_id, "factory_audit", _m.FACTORY_AUDIT_TEMPLATE))
    # 서식 라벨(Company Information 기업정보 …)은 템플릿 소유라 번역하지 않는다.
    # 우리가 채워 넣는 '값'만 언어를 따른다 — LPH 심사원이 읽는 것은 값이다.
    L = _dd_mod.text_fn(lang)
    px = c.profile_ext or {}
    today = date.today().isoformat()

    def pv(x):
        v = ("" if x is None else str(x)).strip()
        return "" if v in ("", "-", "—", "N/A", "n/a") else v

    mats = db.query(models.Material).filter_by(case_id=c.case_id).all()
    finds = db.query(models.AuditFinding).filter_by(case_id=c.case_id).all()
    lph = db.query(models.LphAssignment).filter_by(case_id=c.case_id).first()
    pen = db.query(models.PenyeliaHalal).filter_by(org_id=c.org_id, status="active").first()
    prods = db.query(models.Product).filter_by(case_id=c.case_id).all()
    find_by_mat = {}
    for f in finds:
        if getattr(f, "target", None):
            find_by_mat.setdefault(f.target, []).append(f.finding or "")

    # ── 회사정보 폼 ───────────────────────────────────────────────────
    info = next((t for t in doc.tables
                 if t.rows and t.rows[0].cells[0].text.strip().startswith("Date 날짜")), None)
    if info is not None:
        pathway_app = "Self-Declare" if (c.pathway == "self_declare") else "Regular"
        fac_addr = pv(c.factory_address) or pv(px.get("factory_address"))
        if pv(c.factory_reg_no):
            fac_addr = (fac_addr + " (Reg. No. %s)" % pv(c.factory_reg_no)).strip()
        for prefix, val in [
            ("Date 날짜", today),
            ("Representative Name", pv(c.responsible_person)),
            ("Company Name", pv(c.company_name)),
            ("Business Regisration Number", pv(c.nib)),
            ("Office Phone", pv(c.phone) or pv(px.get("office_phone"))),
            ("Cell Phone", pv(px.get("pic_phone"))),
            ("Email Address", pv(c.email)),
            ("Address 회사 주소", pv(c.address)),
            ("City 도시", pv(px.get("city"))),
            ("Country 국가", pv(px.get("country"))),
            ("ZIP Code", pv(px.get("zip"))),
            ("Factory Address", fac_addr),
            ("Halal Supervisor Name", pv(c.halal_supervisor) or (pen.name if pen else "")),
            ("Halal Supervisor Mobile Phone", pv(px.get("halal_supervisor_phone"))),
            ("Registration Type", pv(px.get("registration_type"))),
            ("Aplication Type", pv(px.get("application_type")) or pathway_app),
            ("Registration Status", pv(px.get("registration_status")) or "New"),
            ("Product Type", pv(px.get("product_type"))),
            ("Product name / Brand name", ", ".join(p.name for p in prods[:6]) or ""),
            ("Product Marketing Type", pv(px.get("marketing_type"))),
            ("Audit technique", L("현장 심사")),
            ("Laboratory Testing", pv(px.get("lab_testing")) or "N/A"),
            ("Auditor Name", (lph.lph_name if lph else "")),
            ("Observer Name", ""),
        ]:
            _m._sjph_docx_label_fill(info, prefix, val)

    # ── 재료표 (No·Name&Brand·Type·Producer·C/NC·Findings·Note) ───────
    mt = next((t for t in doc.tables
               if len(t.columns) == 7 and t.rows
               and t.rows[0].cells[1].text.strip().startswith("Name & Brand")), None)
    if mt is not None and mats:
        proto, last = 1, len(mt.rows) - 1
        rows = []
        for i, m in enumerate(mats):
            cnc = "C" if m.screen_result in ("PASS", "CLEARED") else "NC"
            note = L("증빙 제출") if m.evidence_provided else ""
            rows.append([str(i + 1), m.name or "",
                         _m._mat_type_label(m.mat_type, lang) or (m.mat_type or ""),
                         "%s%s" % (m.supplier or "", (" (%s)" % m.origin) if m.origin else ""),
                         cnc, "; ".join(find_by_mat.get(m.name, []))[:120]
                         or (m.screen_status or ""), note])
        _m._sjph_records_into(mt, proto, last, rows)

    _m._fa_fill_products(doc, db, c, prods, lang)   # 제품표(No·제품명+설명·사진)
    _m._fa_insert_images(doc, db, c, lang)          # 제조공정도·시설배치도·현장 사진

    # ── 서명란 — 오디터 / 할랄 감독자 ─────────────────────────────────
    for t in doc.tables:
        if len(t.columns) != 3 or len(t.rows) < 2:
            continue
        head = t.rows[0].cells[0].text.strip()
        role = t.rows[1].cells[1].text.strip()
        if head.startswith("Name of Auditor") or role == "Lead Auditor":
            _m._sjph_docx_cell_set(t.rows[1].cells[0], (lph.lph_name if lph else "") or "")
        elif head.startswith("Name") and role == "Halal Supervisor":
            _m._sjph_docx_cell_set(t.rows[1].cells[0],
                                pv(c.halal_supervisor) or (pen.name if pen else ""))

    # 회사명 플레이스홀더가 남아 있으면 채운다(템플릿 머리말 등)
    _m._sjph_xml_text_replace(doc.element.body,
                           {"[Your company Name]": c.company_name or "",
                            "[Company Name]": c.company_name or "",
                            "[CEO NAME]": pv(c.responsible_person) or "",
                            "[HALAL SUPERVISOR NAME]": pv(c.halal_supervisor) or ""})
    buf = _io.BytesIO()
    doc.save(buf)
    return buf.getvalue()


def _sjph_manual_docx_bytes(db, c):
    """기준 템플릿 docx를 열어 실데이터 병합 — 양식(표지·표·부록17·EN/KO 병기) 원본 그대로 유지."""
    import io as _io
    import docx as _docx
    doc = _docx.Document(_m._template_path(db, c.org_id, "sjph_manual", _m.SJPH_TEMPLATE_DOCX))
    company = c.company_name or ""
    px = c.profile_ext or {}
    today = date.today().isoformat()

    def _pv(x):
        """'—'·빈문자·N/A는 없는 값으로 취급하는 정규화."""
        s = ("" if x is None else str(x)).strip()
        return "" if s in ("", "-", "—", "N/A", "n/a") else s

    ceo = px.get("ceo_name") or c.responsible_person or ""
    sup = c.halal_supervisor or px.get("pic_name") or ""
    repl = {
        "[Your company Name]": company, "[Your Company Name]": company,
        "[Company Name]": company, "[COMPANY NAME]": company,
        "[YOUR COMPANY NAME]": company,
        "[회사명]": company, "[귀사명]": company,
        "[Company Letterhead]": company,
        "[CEO NAME]": ceo or "CEO", "[HALAL SUPERVISOR NAME]": sup or "Halal Supervisor",
        "[PLACE]": px.get("city") or "", "[Place]": px.get("city") or "", "[장소]": px.get("city") or "",
        "[CEO 이름]": ceo or "CEO",
        "[HALAL SUPERVISOR 이름]": sup or "Halal Supervisor",
        "[할랄감독관 이름]": sup or "Halal Supervisor",
    }
    # doc.paragraphs는 본문 최상위 문단만 잡는다(408/3229). 텍스트박스 안 문단까지 모두 순회해야
    # 회사명·대표자명 플레이스홀더가 남지 않는다. 단, 표 셀 안은 날짜 치환 제외(빈 기록양식 유지).
    repl_para = dict(repl)
    repl_para["(dd/mm/yyyy)"] = today
    from docx.oxml.ns import qn as _qn
    from docx.text.paragraph import Paragraph as _Para

    def _in_table_cell(el):
        par = el.getparent()
        while par is not None:
            if par.tag == _qn("w:tc"):
                return True
            par = par.getparent()
        return False

    for _p in list(doc.element.body.iter(_qn("w:p"))):
        p = _Para(_p, doc)
        _m._sjph_docx_para_replace(p, repl if _in_table_cell(_p) else repl_para)
        _norm = p.text.strip().replace("\t", "").replace(" ", "")
        if _norm in ("Date:", "Date/날짜:"):
            p.add_run(" " + today)
        elif sup and not _in_table_cell(_p):
            # 1장 B절 할랄 감독관 임명 — 본문 직계의 빈 'Name :' / 'Position :' 두 줄 채움.
            # 표 안에도 'Name' 셀이 여럿 있어 표 바깥 조건이 반드시 필요하다.
            if _norm in ("Name:", "성명:"):
                p.add_run(" " + sup)
            elif _norm in ("Position:", "직책:"):
                p.add_run(" Halal Supervisor / 할랄 감독관")
    _m._sjph_xml_text_replace(doc.element.body, repl)   # sdt 등 Paragraph가 못 보는 영역 보강
    # 고객 정보 폼(표지 뒤 16x6 표) — 라벨 셀에 실데이터 병합
    info_tbl = next((t for t in doc.tables
                     if t.rows and t.rows[0].cells[0].text.strip().startswith("Date 날짜")), None)
    if info_tbl is not None:
        pathway_app = "Self-Declare" if (c.pathway == "self_declare") else "Regular"
        # 회사명·대표자명 영문 병기: "한글(영문)" — 영문 없거나 한글과 같으면 한글만
        _cn_en = _pv(px.get("company_name_en"))
        client_org = ("%s (%s)" % (company, _cn_en)) if (_cn_en and _cn_en != company) else company
        _rp = _pv(c.responsible_person)
        _rp_en = _pv(px.get("responsible_person_en"))
        client_name = ("%s (%s)" % (_rp, _rp_en)) if (_rp and _rp_en and _rp_en != _rp) else (_rp or _rp_en)
        # 본사주소 + 공장주소·공장등록번호 병기 (템플릿에 공장 칸이 없어 Address 칸에 함께 적음)
        _addr_parts = []
        if _pv(c.address):
            _addr_parts.append(_pv(c.address))
        if _pv(c.factory_address):
            _fa = "Factory 공장: %s" % _pv(c.factory_address)
            if _pv(c.factory_reg_no):
                _fa += " (Reg. No. %s)" % _pv(c.factory_reg_no)
            _addr_parts.append(_fa)
        addr_merged = "\n".join(_addr_parts)
        tax_id_val = _pv(px.get("tax_id")) or _pv(c.nib)          # 사업자번호 폴백
        office_phone_val = _pv(c.phone) or _pv(px.get("office_phone"))
        for prefix, val in [
            ("Date 날짜", today), ("Client Name 고객 이름", client_name),
            ("Client Organization / Company Name", client_org),
            ("Office Phone", office_phone_val), ("Email Address 메일 주소", c.email),
            ("Address 회사 주소", addr_merged), ("City 도시", px.get("city")),
            ("Country 국가", px.get("country")), ("ZIP Code", px.get("zip")),
            ("Occupation/Business Type", px.get("business_type")),
            ("Person In Charge (PIC) Name", px.get("pic_name")),
            ("PIC Title", px.get("pic_title")), ("PIC MobilePhone", px.get("pic_phone")),
            ("PIC Email Address", px.get("pic_email")),
            ("Contact Person (CP) Name", px.get("cp_name")), ("CP Title", px.get("cp_title")),
            ("CP Mobile Phone", px.get("cp_phone")), ("CP Email Address", px.get("cp_email")),
            ("Registration Type 등록유형", px.get("registration_type")),
            ("Aplication Type 신청유형", px.get("application_type") or pathway_app),
            ("Registration Status 등록현황", px.get("registration_status") or "New"),
            ("Product Type 제품유형", px.get("product_type")),
            ("Total Employee 총 직원 수", px.get("total_employee")),
            ("Product Marketing Type", px.get("marketing_type")),
            ("ID TAX Company", tax_id_val),
            ("Production Capacity 생산능력", px.get("production_capacity")),
        ]:
            _m._sjph_docx_label_fill(info_tbl, prefix, val)
    # 할랄 관리팀 표(본문 1장·부록2 동일 양식) — 이름 셀 치환
    for t in doc.tables:
        for row in t.rows:
            for cell in row.cells:
                s = cell.text.strip()
                if s == "CEO name" and ceo:
                    _m._sjph_docx_cell_set(cell, ceo)
                elif s.startswith("HALAL SUPERVISOR name") and sup:
                    _m._sjph_docx_cell_set(cell, sup)
    # Appendix 8 진술서 표(4행 3열: 라벨 / : / 값) — 법인등록번호·회사명·성명 채움
    _brn = _pv(px.get("corporate_reg_no")) or _pv(c.nib)
    for t in doc.tables:
        if len(t.columns) != 3 or len(t.rows) < 3:
            continue
        if not t.rows[0].cells[0].text.strip().startswith("Name"):
            continue
        for row in t.rows:
            lbl = row.cells[0].text.strip()
            if lbl.startswith("Business Registration") and _brn:
                _m._sjph_docx_cell_set(row.cells[2], _brn)
            elif lbl.startswith("Company") and company:
                _m._sjph_docx_cell_set(row.cells[2], company)
            elif lbl.startswith("Name") and ceo:
                _m._sjph_docx_cell_set(row.cells[2], ceo)
    # Appendix 4 사용재료 목록표 — 원재료 실데이터 행 채움 (헤더 2행 아래부터)
    mats = db.query(models.Material).filter_by(case_id=c.case_id).all()
    ap4 = next((t for t in doc.tables
                if t.rows and "Appendix.4" in t.rows[0].cells[0].text), None)
    if ap4 is not None and mats:
        # 템플릿: 0 제목 / 1 공백 / 2·3 헤더 / 4~6 샘플데이터 / 7·8 안내행 / 9 새행안내 / 10 ※주석(전폭병합)
        AP4_PROTO = 4        # 서식 원형 행
        AP4_SAMPLE_LAST = 6  # 샘플 데이터행 마지막
        AP4_SAMPLE_N = AP4_SAMPLE_LAST - AP4_PROTO + 1   # 3
        n = len(mats)
        # 1) 부족분만 row6 뒤에 복제 삽입 (안내행·주석행은 자동으로 아래로 밀림)
        if n > AP4_SAMPLE_N:
            _m._sjph_clone_rows(ap4, AP4_PROTO, AP4_SAMPLE_LAST, n - AP4_SAMPLE_N)
        # 2) row4부터 n행 채우기
        for i, m in enumerate(mats):
            ri = AP4_PROTO + i
            if ri >= len(ap4.rows):
                break
            _judg = _m._sjph_mat_judgment(m)
            _sup = []
            if _judg and _judg != "—":
                _sup.append(_judg)
            if m.evidence_provided:
                _sup.append("제출 Submitted")
            # 컬럼 순서: No·재료명(KOR)·재료명(ENG)·유형·제조사·원산지·공급자·할랄인증·인증번호·유효기간·증빙
            vals = [str(i + 1), m.name or "", m.name or "", m.mat_type or "",
                    m.supplier or "", m.origin or "", m.supplier or "",
                    ("Y" if m.cert == "certified" else "N"), m.cert_no or "", "",
                    "\n".join(_sup)]
            _m._sjph_fill_row(ap4.rows[ri].cells, vals)
        # 3) 재료가 3개 미만이면 남는 샘플행 삭제
        if n < AP4_SAMPLE_N:
            _m._sjph_drop_rows(ap4, AP4_PROTO + n, AP4_SAMPLE_LAST)
    # Appendix 5 원재료×제품 매트릭스 — 제품명 헤더 치환 + 사용여부 ✔
    # 템플릿 매트릭스는 제품 컬럼이 6개 고정 → 6개 초과 제품은 매트릭스 표를 블록으로 반복 생성(전체 제품 수용).
    prods = db.query(models.Product).filter_by(case_id=c.case_id).all()
    links = db.query(models.ProductMaterial).filter_by(case_id=c.case_id).all()
    used = {(l.product_id, l.material_id) for l in links}
    ap5 = next((t for t in doc.tables
                if t.rows and "Appendix 5" in t.rows[0].cells[0].text), None)
    if ap5 is not None and mats and prods:
        import copy as _copy
        from docx.table import Table as _DocxTable
        # 템플릿 구조: 제품명 헤더=row3·4(병합, product name A~E=col 3~7, 5개), 원재료 데이터=row5부터.
        HDR_RIS, DATA_START, PCOLS, PC0 = (3, 4), 5, 5, 3
        groups = [prods[i:i + PCOLS] for i in range(0, len(prods), PCOLS)][:30]  # 안전상한 30블록

        def _fill_matrix(tbl, group):
            for hri in HDR_RIS:
                if hri < len(tbl.rows):
                    hcells = tbl.rows[hri].cells
                    for pi, pr in enumerate(group):
                        ci = PC0 + pi
                        if ci <= PC0 + PCOLS - 1 and ci < len(hcells):
                            _m._sjph_docx_cell_set(hcells[ci], pr.name or "")
            # 템플릿: row5~13 샘플데이터 9행 / row14 안내행 / row15 ※주석행
            n = len(mats)
            if n > 9:
                _m._sjph_clone_rows(tbl, DATA_START, 13, n - 9)
            for i, m in enumerate(mats):
                ri = DATA_START + i
                if ri >= len(tbl.rows):
                    break
                cells = tbl.rows[ri].cells
                _m._sjph_docx_cell_set(cells[0], str(i + 1))
                if len(cells) > 1:
                    _m._sjph_docx_cell_set(cells[1], m.name or "")
                if len(cells) > 2:
                    _m._sjph_docx_cell_set(cells[2], m.name or "")
                for pi, pr in enumerate(group):
                    ci = PC0 + pi
                    if ci <= PC0 + PCOLS - 1 and ci < len(cells):
                        _m._sjph_docx_cell_set(cells[ci], "V" if (pr.product_id, m.material_id) in used else "-")
            if n < 9:
                _m._sjph_drop_rows(tbl, DATA_START + n, 13)

        blueprint = _copy.deepcopy(ap5._tbl)      # 빈 원본 구조 보존(추가 블록 복제용)
        _fill_matrix(ap5, groups[0])
        last = ap5
        for g in groups[1:]:
            clone = _copy.deepcopy(blueprint)
            last._tbl.addnext(clone)
            tobj = _DocxTable(clone, ap5._parent)
            _fill_matrix(tobj, g)
            last = tobj
    _m._sjph_fill_record_tables(doc, mats, prods, links, c,
                             _m._sjph_photo_records(db, c.case_id))   # 부록 6·7·10·12·13
    _m._sjph_check_hpas_yes(doc)                              # HPAS 기준 설문 — 전 항목 '예'
    # 빌더 드롭 이미지(조직도·공정도·서명) 임베드
    _m._sjph_insert_layout_images(doc, db, c.case_id)
    _m._sjph_insert_stamps(doc, db, c.case_id)      # 승인자 이름·직책·도장
    buf = _io.BytesIO()
    doc.save(buf)
    return buf.getvalue()


def _content_disposition(filename):
    """한글 파일명 안전 다운로드 헤더 — RFC 5987 filename* + ASCII fallback 병기."""
    import re as _re
    from urllib.parse import quote as _quote
    ascii_name = _re.sub(r"[^A-Za-z0-9._-]+", "_", filename).strip("_") or "download"
    return "attachment; filename=\"%s\"; filename*=UTF-8''%s" % (ascii_name, _quote(filename, safe=""))


def _sjph_manual_filename(c, ext):
    """SJPH_Manual_{회사명}_{YYYY-MM-DD}.{ext}"""
    import re as _re
    name = c.company_name or c.case_id[:8]
    name = _re.sub(r'[\\/:*?"<>|\r\n\t]+', "_", name).strip() or c.case_id[:8]
    return "SJPH_Manual_%s_%s.%s" % (name[:60], date.today().isoformat(), ext)


def _docx_to_pdf_bytes(docx_bytes):
    """LibreOffice headless 변환 — 호출별 고유 프로필로 동시실행 락 회피."""
    import shutil as _sh
    import subprocess as _sp
    import tempfile as _tf
    so = _sh.which("soffice") or "/Applications/LibreOffice.app/Contents/MacOS/soffice"
    if not os.path.exists(so):
        raise RuntimeError("soffice(LibreOffice) not found")
    with _tf.TemporaryDirectory() as td:
        src = os.path.join(td, "manual.docx")
        with open(src, "wb") as f:
            f.write(docx_bytes)
        _sp.run([so, "--headless", "--norestore",
                 "-env:UserInstallation=file://%s/lo" % td,
                 "--convert-to", "pdf", "--outdir", td, src],
                check=True, timeout=180, capture_output=True)
        with open(os.path.join(td, "manual.pdf"), "rb") as f:
            return f.read()


@router.get("/cases/{case_id}/sjph-manual.docx")
def get_sjph_manual_docx(case_id, user=Depends(auth.get_current_user), db=Depends(get_db)):
    """SJPH Manual — 기준 템플릿 원본 양식 그대로 실데이터 병합한 DOCX."""
    from fastapi.responses import Response
    c = _m._get_case(db, case_id, user)
    data = _m._sjph_manual_docx_bytes(db, c)
    return Response(content=data,
                    media_type="application/vnd.openxmlformats-officedocument.wordprocessingml.document",
                    headers={"Content-Disposition": _m._content_disposition(_m._sjph_manual_filename(c, "docx"))})


@router.get("/cases/{case_id}/sjph-manual.pdf")
def get_sjph_manual_pdf(case_id, user=Depends(auth.get_current_user), db=Depends(get_db)):
    """SJPH/HPAS Manual PDF — 기준 docx 템플릿에 실데이터 병합 후 LibreOffice 변환(양식 1:1).
    변환 불가 환경에서만 기존 리치 렌더러로 폴백."""
    from fastapi.responses import Response
    c = _m._get_case(db, case_id, user)
    try:
        pdf = _m._docx_to_pdf_bytes(_m._sjph_manual_docx_bytes(db, c))
    except Exception as e:
        log.warning("sjph docx->pdf 변환 실패, 리치 렌더러 폴백: %s", e)
        blocks = _m._sjph_manual_blocks(db, c)
        pdf = _m._render_pdf_rich("Halal Product Assurance System (HPAS) Manual", blocks,
                               subtitle=(c.company_name or ""),
                               footer="GL-HAC AI · SJPH/HPAS Manual " + case_id[:8])
    return Response(content=pdf, media_type="application/pdf",
                    headers={"Content-Disposition": _m._content_disposition(_m._sjph_manual_filename(c, "pdf"))})




_EXPORTED = [
    k for k in list(globals())
    if k not in _PRE_KEYS and not k.startswith("__") and k not in ("_EXPORTED",)
]


def _export_to_main():
    g = globals()
    for k in _EXPORTED:
        if k not in _m.__dict__:
            _m.__dict__[k] = g[k]
