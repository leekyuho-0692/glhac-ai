"""Domain router extracted from app/main.py (dynamic_menu)."""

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

# ===== 동적 메뉴 시스템 (설계서 §3~§5) =====
def _ensure_menu_assign(db):
    """'메뉴 배정 관리'(관리자 통합 배정) — admin 역할만 노출.
    개인화는 '내 메뉴 설정'(_ensure_my_menu, 전체 역할)으로 분리."""
    existing = db.query(models.SysMenu).filter_by(menu_code="MENU_ASSIGN").first()
    if existing:   # admin 외 역할 배정 제거(통합 배정은 관리자 전용) + admin 보장
        db.query(models.SysRoleMenu).filter(
            models.SysRoleMenu.menu_id == existing.menu_id,
            models.SysRoleMenu.role_id != "admin").delete(synchronize_session=False)
        if not db.query(models.SysRoleMenu).filter_by(
                menu_id=existing.menu_id, role_id="admin").first():
            db.add(models.SysRoleMenu(role_id="admin", menu_id=existing.menu_id, sort_order=1))
        db.commit()
        return
    grp = db.query(models.SysMenu).filter_by(menu_code="GRP_ADMIN").first()
    if not grp:
        gid = models.uid()
        grp = models.SysMenu(menu_id=gid, menu_code="GRP_ADMIN", menu_depth=1,
                             menu_type="folder", icon_name="⚙️", default_sort_order=99)
        db.add(grp)
        for lang, name in [("ko", "시스템 관리"), ("en", "Administration"), ("id", "Administrasi")]:
            db.add(models.SysMenuI18n(menu_id=gid, language_code=lang, menu_name=name))
        db.flush()
    mid = models.uid()
    db.add(models.SysMenu(menu_id=mid, menu_code="MENU_ASSIGN", parent_menu_id=grp.menu_id,
                          menu_depth=2, menu_type="screen", route_path="menuAssign",
                          icon_name="🗂", default_sort_order=1, system_admin_yn=True))
    for lang, name in [("ko", "메뉴 배정 관리"), ("en", "Menu Assignment"), ("id", "Penetapan Menu")]:
        db.add(models.SysMenuI18n(menu_id=mid, language_code=lang, menu_name=name))
    db.add(models.SysRoleMenu(role_id="admin", menu_id=mid, sort_order=1))   # 관리자 전용
    db.commit()


def _ensure_consultant_menus(db):
    """영업 화면 2개 — 컨설턴트의 '내 영업'과 운영자의 '컨설턴트 관리'(idempotent).

    컨설턴트는 자기가 유치한 고객과 실적을 보고, 운영자는 컨설턴트를 등록하고 요율을
    정하고 수수료를 정산한다. 서로 보는 것이 달라 화면을 나눈다."""
    SPEC = [
        # (코드, 그룹, 라우트, 아이콘, 정렬, 역할, 이름)
        ("CONSULTANT_SALES", "GRP_3", "consultantSales", "🤝", 7, ("consultant",),
         [("ko", "내 영업·고객"), ("en", "My Sales"), ("id", "Penjualan Saya")]),
        ("CONSULTANT_ADMIN", "GRP_ADMIN", "consultantAdmin", "💼", 7, ("ops", "admin"),
         [("ko", "컨설턴트 관리"), ("en", "Consultants"), ("id", "Konsultan")]),
    ]
    changed = False
    for code, gcode, route, icon, sort, roles, names in SPEC:
        row = db.query(models.SysMenu).filter_by(menu_code=code).first()
        if not row:
            grp = db.query(models.SysMenu).filter_by(menu_code=gcode).first()
            if not grp:
                continue
            mid = models.uid()
            db.add(models.SysMenu(menu_id=mid, menu_code=code, parent_menu_id=grp.menu_id,
                                  menu_depth=2, menu_type="screen", route_path=route,
                                  icon_name=icon, default_sort_order=sort))
            for lang, name in names:
                db.add(models.SysMenuI18n(menu_id=mid, language_code=lang, menu_name=name))
            changed = True
        else:
            mid = row.menu_id
        have = {rm.role_id for rm in
                db.query(models.SysRoleMenu).filter_by(menu_id=mid).all()}
        for r in roles:
            if r not in have:
                db.add(models.SysRoleMenu(role_id=r, menu_id=mid, sort_order=sort))
                changed = True
    if changed:
        db.commit()


def _ensure_my_menu(db):
    """'내 메뉴 설정'(개인화) 사이드바 노출 + 전체 역할 배정(idempotent).
    각 사용자가 자기 좌측 메뉴 구성·순서를 본인 계정에서 개별 관리 → sys_user_menu(본인 id)."""
    _ALL = ("client", "consultant", "auditor", "sharia", "ops", "admin")
    existing = db.query(models.SysMenu).filter_by(menu_code="MY_MENU").first()
    if existing:
        have = {rm.role_id for rm in
                db.query(models.SysRoleMenu).filter_by(menu_id=existing.menu_id).all()}
        added = False
        for role in _ALL:
            if role not in have:
                db.add(models.SysRoleMenu(role_id=role, menu_id=existing.menu_id, sort_order=9))
                added = True
        if added:
            db.commit()
        return
    grp = db.query(models.SysMenu).filter_by(menu_code="GRP_7").first()   # 내 정보 관리
    if not grp:
        return
    mid = models.uid()
    db.add(models.SysMenu(menu_id=mid, menu_code="MY_MENU", parent_menu_id=grp.menu_id,
                          menu_depth=2, menu_type="screen", route_path="myMenu",
                          icon_name="⚙", default_sort_order=9))
    for lang, name in [("ko", "내 메뉴 설정"), ("en", "My Menu"), ("id", "Menu Saya")]:
        db.add(models.SysMenuI18n(menu_id=mid, language_code=lang, menu_name=name))
    for role in _ALL:
        db.add(models.SysRoleMenu(role_id=role, menu_id=mid, sort_order=9))
    db.commit()


def _ensure_approvals_menu(db):
    """'승인함'(2인 승인) 사이드바 — maker/checker 역할(ops=operator, sharia=fatwa_liaison, admin). idempotent."""
    _ROLES = ("ops", "sharia", "admin")   # sys_role_menu는 매핑된 role_id 사용
    existing = db.query(models.SysMenu).filter_by(menu_code="APPROVALS").first()
    if existing:
        have = {rm.role_id for rm in
                db.query(models.SysRoleMenu).filter_by(menu_id=existing.menu_id).all()}
        added = False
        for r in _ROLES:
            if r not in have:
                db.add(models.SysRoleMenu(role_id=r, menu_id=existing.menu_id, sort_order=6))
                added = True
        if added:
            db.commit()
        return
    grp = db.query(models.SysMenu).filter_by(menu_code="GRP_1").first()   # 개요
    if not grp:
        return
    mid = models.uid()
    db.add(models.SysMenu(menu_id=mid, menu_code="APPROVALS", parent_menu_id=grp.menu_id,
                          menu_depth=2, menu_type="screen", route_path="approvals",
                          icon_name="✅", default_sort_order=6))
    for lang, name in [("ko", "승인함"), ("en", "Approvals"), ("id", "Persetujuan")]:
        db.add(models.SysMenuI18n(menu_id=mid, language_code=lang, menu_name=name))
    for r in _ROLES:
        db.add(models.SysRoleMenu(role_id=r, menu_id=mid, sort_order=6))
    db.commit()


def _fix_report_route(db):
    """'보고서'(REPORT) 메뉴가 파트와 화면을 가리키던 것을 바로잡는다. idempotent.

    REPORT는 오디터·컨설턴트에게, FATWA는 샤리아·운영에게 배정돼 있어 역할 구분은
    처음부터 맞았는데 route_path만 fatwa로 남아 있었다(정렬순서도 6으로 겹침).
    그 결과 오디터가 '보고서'를 누르면 파트와 심의 화면으로 튕겼다.

    시드는 이미 시드된 DB를 건드리지 않으므로(위 조기반환) 운영 DB는 여기서 교정한다.
    사람이 의도적으로 다른 화면을 지정한 경우는 건드리지 않는다 — fatwa일 때만 고친다."""
    rep = db.query(models.SysMenu).filter_by(menu_code="REPORT").first()
    if not rep or rep.route_path != "fatwa":
        return
    rep.route_path = "auditReport"
    db.commit()


def _ensure_inquiry_menu(db):
    """'홈페이지 문의함' 사이드바 — glhac.com 문의하기로 들어온 익명 글을 답변하는 화면.

    좌측 메뉴는 DB(sys_menu)에서 온다 — index.html 의 NAV 는 DB 가 비었을 때만 쓰는
    폴백이라, 여기 등록하지 않으면 화면은 있는데 메뉴에 안 뜬다.
    노출 역할은 서버 _BOARD_STAFF 와 같다(클라이언트 제외 — 남의 문의를 보면 안 된다).
    idempotent."""
    _ROLES = ("consultant", "auditor", "sharia", "ops", "admin")
    existing = db.query(models.SysMenu).filter_by(menu_code="INQUIRY").first()
    if existing:
        have = {rm.role_id for rm in
                db.query(models.SysRoleMenu).filter_by(menu_id=existing.menu_id).all()}
        added = False
        for r in _ROLES:
            if r not in have:
                db.add(models.SysRoleMenu(role_id=r, menu_id=existing.menu_id, sort_order=7))
                added = True
        if added:
            db.commit()
        return
    grp = db.query(models.SysMenu).filter_by(menu_code="GRP_5").first()   # 지원
    if not grp:
        grp = db.query(models.SysMenu).filter_by(menu_code="GRP_1").first()   # 없으면 개요로
    if not grp:
        return
    mid = models.uid()
    db.add(models.SysMenu(menu_id=mid, menu_code="INQUIRY", parent_menu_id=grp.menu_id,
                          menu_depth=2, menu_type="screen", route_path="inquiry",
                          icon_name="\U0001f4ee", default_sort_order=7))
    for lang, name in [("ko", "\ud648\ud398\uc774\uc9c0 \ubb38\uc758\ud568"),
                       ("en", "Website Inquiries"), ("id", "Pertanyaan Situs")]:
        db.add(models.SysMenuI18n(menu_id=mid, language_code=lang, menu_name=name))
    for r in _ROLES:
        db.add(models.SysRoleMenu(role_id=r, menu_id=mid, sort_order=7))
    db.commit()


def _ensure_apply_menus(db):
    """신청을 '제품 신청 / 로지스틱 신청'으로 나눈다 — GRP_2(신청) 하위에 두 진입점.

    좌측 메뉴는 DB(sys_menu)에서 온다. 기존 'APPLICATION'(신청)은 케이스 편집 진입용으로
    두되(라우트 유지), 사이드바에서는 감춘다(role_menu 제거) — 신청 시작은 종류별 메뉴로 한다.
    노출 역할은 기존 APPLICATION 과 같다(client·consultant·admin). idempotent."""
    _ROLES = ("client", "consultant", "admin")
    grp = db.query(models.SysMenu).filter_by(menu_code="GRP_2").first()   # 신청
    if not grp:
        return
    specs = [("APPLYPRODUCT", "applyProduct", "📦", 1,
              [("ko", "제품 신청"), ("en", "Product Application"),
               ("id", "Permohonan Produk")]),
             ("APPLYLOGISTICS", "applyLogistics", "🚚", 2,
              [("ko", "로지스틱 신청"), ("en", "Logistics Application"),
               ("id", "Permohonan Logistik")])]
    for code, route, icon, sort, names in specs:
        m = db.query(models.SysMenu).filter_by(menu_code=code).first()
        if not m:
            mid = models.uid()
            db.add(models.SysMenu(menu_id=mid, menu_code=code, parent_menu_id=grp.menu_id,
                                  menu_depth=2, menu_type="screen", route_path=route,
                                  icon_name=icon, default_sort_order=sort))
            for lang, nm in names:
                db.add(models.SysMenuI18n(menu_id=mid, language_code=lang, menu_name=nm))
        else:
            mid = m.menu_id
        have = {rm.role_id for rm in
                db.query(models.SysRoleMenu).filter_by(menu_id=mid).all()}
        for r in _ROLES:
            if r not in have:
                db.add(models.SysRoleMenu(role_id=r, menu_id=mid, sort_order=sort))
    # 사전심사(PREASSESS)를 신청 종류 2개 뒤(순서 3)로 민다 — 로지스틱(2)과 충돌 방지.
    pre = db.query(models.SysMenu).filter_by(menu_code="PREASSESS").first()
    if pre:
        for rm in db.query(models.SysRoleMenu).filter_by(menu_id=pre.menu_id).all():
            if rm.sort_order != 3:
                rm.sort_order = 3
    # 기존 '신청'(APPLICATION)은 사이드바에서 감춘다 — 라우트는 케이스 진입용으로 살아있다.
    appm = db.query(models.SysMenu).filter_by(menu_code="APPLICATION").first()
    if appm:
        for rm in db.query(models.SysRoleMenu).filter_by(menu_id=appm.menu_id).all():
            db.delete(rm)
    db.commit()


def backfill_post_no(db):
    """글번호가 없던 기존 글에 번호를 매긴다 — 한 번만 돌고 이후엔 아무 일도 않는다.

    작성일(created_at) 기준으로 그날의 순서대로 매긴다. UTC 로 저장돼 있으므로
    KST 로 바꿔서 날짜를 고른다 — 새 글과 같은 규칙이어야 섞이지 않는다."""
    rows = (db.query(models.BoardPost).filter(models.BoardPost.post_no.is_(None))
              .order_by(models.BoardPost.created_at).all())
    if not rows:
        return
    from datetime import timedelta
    used = {n for (n,) in db.query(models.BoardPost.post_no)
            .filter(models.BoardPost.post_no.isnot(None)).all()}
    for r in rows:
        day = ((r.created_at or datetime.utcnow()) + timedelta(hours=9)).strftime("%Y%m%d")
        seq = 1
        while "%s-%05d" % (day, seq) in used:
            seq += 1
        r.post_no = "%s-%05d" % (day, seq)
        used.add(r.post_no)
    db.commit()
    log.info("게시판 글번호 채번 %d건", len(rows))


def _ensure_admin_preassess_menu(db):
    """관리자 사전심사 조회 진입점. 기존 배정·정렬·개인 설정은 덮지 않는다."""
    menu = db.query(models.SysMenu).filter_by(menu_code="ADM_PRE").first()
    if menu:
        return
    group = db.query(models.SysMenu).filter_by(menu_code="GRP_ADMIN").first()
    if not group:
        return
    sort = max((m.default_sort_order or 0 for m in db.query(models.SysMenu)
                .filter_by(parent_menu_id=group.menu_id)), default=0) + 1
    mid = models.uid()
    db.add(models.SysMenu(menu_id=mid, menu_code="ADM_PRE", parent_menu_id=group.menu_id,
        menu_depth=2, menu_type="screen", route_path="adm-pre", icon_name="🔍",
        default_sort_order=sort, system_admin_yn=True))
    for lang, label in (("ko", "AI 사전심사 현황"), ("en", "AI Pre-assessment Status"),
                        ("id", "Status Pra-audit AI")):
        db.add(models.SysMenuI18n(menu_id=mid, language_code=lang, menu_name=label))
    db.add(models.SysRoleMenu(role_id="admin", menu_id=mid, sort_order=sort))
    db.add(models.SysMenuPermission(assignment_type="ROLE", target_id="admin", menu_id=mid,
                                   can_view=True))
    db.commit()


def seed_menus(db):
    """현행 메뉴 구조(menu_seed.json)를 DB에 시드 — idempotent. 설계서 §10 마이그레이션."""
    if os.environ.get("GLHAC_EDITION") == "preassess":
        """현행 메뉴 구조(menu_seed.json)를 DB에 시드 — idempotent. 설계서 §10 마이그레이션."""
        import json as _json
        if db.query(models.SysMenu).first():
            _m._ensure_menu_assign(db)   # 이미 시드됨 — 관리 메뉴만 보강(사이드바 노출)
            _m._ensure_my_menu(db)       # '내 메뉴 설정'(개인화) 보강
            _m._ensure_approvals_menu(db)  # '승인함'(2인 승인) 보강
            _m._fix_report_route(db)     # '보고서' 메뉴가 파트와로 가던 라우팅 교정
            _m._ensure_consultant_menus(db)   # 영업(유치)·컨설턴트 관리 화면
            _m._ensure_inquiry_menu(db)       # '홈페이지 문의함'(익명 게시판)
            _m._ensure_apply_menus(db)        # 제품/로지스틱 신청 분리
            return
        path = os.path.join(os.path.dirname(_m.__file__), "menu_seed.json")
        if not os.path.exists(path):
            return
        data = _json.load(open(path, encoding="utf-8"))
        code2id = {}
        for m in data["menus"]:
            mid = models.uid()
            code2id[m["menu_code"]] = mid
            db.add(models.SysMenu(menu_id=mid, menu_code=m["menu_code"], menu_depth=m["depth"],
                                  menu_type=m["type"], route_path=m.get("route"), icon_name=m.get("icon"),
                                  default_sort_order=m["sort"]))
            for lang, name in (m.get("i18n") or {}).items():
                db.add(models.SysMenuI18n(menu_id=mid, language_code=lang, menu_name=name))
        db.flush()
        for m in data["menus"]:
            if m.get("parent"):
                row = db.get(models.SysMenu, code2id[m["menu_code"]])
                row.parent_menu_id = code2id.get(m["parent"])
        for rm in data["role_menu"]:
            mid = code2id.get(rm["menu_code"])
            if mid:
                db.add(models.SysRoleMenu(role_id=rm["role"], menu_id=mid, sort_order=rm["sort"]))
        db.commit()
        _m._ensure_menu_assign(db)   # 신규 시드에도 '메뉴 배정 관리' 사이드바 노출
        _m._ensure_my_menu(db)       # '내 메뉴 설정'(개인화) 사이드바 노출
        _m._ensure_approvals_menu(db)  # '승인함'(2인 승인) 사이드바 노출
        _m._fix_report_route(db)
        _m._ensure_consultant_menus(db)
        _m._ensure_inquiry_menu(db)
        _m._ensure_apply_menus(db)
    else:
        """현행 메뉴 구조(menu_seed.json)를 DB에 시드 — idempotent. 설계서 §10 마이그레이션."""
        import json as _json
        if db.query(models.SysMenu).first():
            _m._ensure_menu_assign(db)   # 이미 시드됨 — 관리 메뉴만 보강(사이드바 노출)
            _m._ensure_my_menu(db)       # '내 메뉴 설정'(개인화) 보강
            _m._ensure_approvals_menu(db)  # '승인함'(2인 승인) 보강
            _m._fix_report_route(db)     # '보고서' 메뉴가 파트와로 가던 라우팅 교정
            _m._ensure_consultant_menus(db)   # 영업(유치)·컨설턴트 관리 화면
            _m._ensure_inquiry_menu(db)       # '홈페이지 문의함'(익명 게시판)
            _m._ensure_apply_menus(db)        # 제품/로지스틱 신청 분리
            _m._ensure_admin_preassess_menu(db)
            return
        path = os.path.join(os.path.dirname(_m.__file__), "menu_seed.json")
        if not os.path.exists(path):
            return
        data = _json.load(open(path, encoding="utf-8"))
        code2id = {}
        for m in data["menus"]:
            mid = models.uid()
            code2id[m["menu_code"]] = mid
            db.add(models.SysMenu(menu_id=mid, menu_code=m["menu_code"], menu_depth=m["depth"],
                                  menu_type=m["type"], route_path=m.get("route"), icon_name=m.get("icon"),
                                  default_sort_order=m["sort"]))
            for lang, name in (m.get("i18n") or {}).items():
                db.add(models.SysMenuI18n(menu_id=mid, language_code=lang, menu_name=name))
        db.flush()
        for m in data["menus"]:
            if m.get("parent"):
                row = db.get(models.SysMenu, code2id[m["menu_code"]])
                row.parent_menu_id = code2id.get(m["parent"])
        for rm in data["role_menu"]:
            mid = code2id.get(rm["menu_code"])
            if mid:
                db.add(models.SysRoleMenu(role_id=rm["role"], menu_id=mid, sort_order=rm["sort"]))
        db.commit()
        _m._ensure_menu_assign(db)   # 신규 시드에도 '메뉴 배정 관리' 사이드바 노출
        _m._ensure_my_menu(db)       # '내 메뉴 설정'(개인화) 사이드바 노출
        _m._ensure_approvals_menu(db)  # '승인함'(2인 승인) 사이드바 노출
        _m._fix_report_route(db)
        _m._ensure_consultant_menus(db)
        _m._ensure_inquiry_menu(db)
        _m._ensure_apply_menus(db)
        _m._ensure_admin_preassess_menu(db)


_BR2ROLE_MENU = {"applicant": "client", "consultant": "consultant", "auditor": "auditor",
                 "fatwa_liaison": "sharia", "operator": "ops", "admin": "admin",
                 "penyelia_halal": "client", "pendamping_pph": "client"}


@router.get("/me/menus")
def my_menus(lang: str = "ko", user=Depends(auth.get_current_user), db: Session = Depends(get_db)):
    """로그인 사용자 동적 메뉴 트리 — 사용자별 배정(있으면) > 역할 기본. 설계서 §4·§5·§3.4."""
    ums = {um.menu_id: um.sort_order for um in
           db.query(models.SysUserMenu).filter_by(user_id=user["uid"], visible_yn=True).all()}
    if ums:                                  # P4: 사용자별 배정 우선
        rms = ums
    else:
        oms = ({om.menu_id: om.sort_order for om in
                db.query(models.SysOrgMenu).filter_by(org_id=user.get("org_id"), visible_yn=True).all()}
               if user.get("org_id") else {})
        if oms:                              # P5: 기관별 배정(역할 override)
            rms = oms
        else:                                # 역할 기본
            role = _m._BR2ROLE_MENU.get(user["role"], user["role"])
            rms = {rm.menu_id: rm.sort_order for rm in
                   db.query(models.SysRoleMenu).filter_by(role_id=role, visible_yn=True).all()}
            # 흡수 역할(pendamping_pph→client 등)의 전용 메뉴(예: 동반자 워크스페이스)는 원본 역할로 추가 배정.
            if user["role"] != role:
                for rm in db.query(models.SysRoleMenu).filter_by(role_id=user["role"], visible_yn=True).all():
                    rms.setdefault(rm.menu_id, rm.sort_order)
    if not rms:
        return []
    return _m._menu_tree(db, rms, lang)


def _menu_tree(db, rms, lang):
    """배정 {menu_id: sort} → 2뎁스 트리(그룹+children) + 다국어. 설계서 §5."""
    menus = {m.menu_id: m for m in db.query(models.SysMenu).filter_by(use_yn=True).all()}
    i18n = {x.menu_id: x.menu_name for x in
            db.query(models.SysMenuI18n).filter_by(language_code=lang).all()}
    groups = {}
    for mid in rms:
        m = menus.get(mid)
        if m and m.parent_menu_id:
            groups.setdefault(m.parent_menu_id, []).append(m)
    out = []
    for pid in sorted(groups, key=lambda p: menus[p].default_sort_order if p in menus else 99):
        g = menus.get(pid)
        if not g:
            continue
        children = sorted(groups[pid], key=lambda c: rms.get(c.menu_id, c.default_sort_order))
        out.append({"menuId": g.menu_id, "menuCode": g.menu_code,
                    "menuName": i18n.get(g.menu_id, g.menu_code), "icon": g.icon_name,
                    "sortOrder": g.default_sort_order,
                    "children": [{"menuId": c.menu_id, "menuCode": c.menu_code,
                                  "menuName": i18n.get(c.menu_id, c.menu_code),
                                  "routePath": c.route_path, "icon": c.icon_name,
                                  "sortOrder": rms.get(c.menu_id)} for c in children]})
    return out


def _my_allowed_menus(db, user):
    """내가 개인화할 수 있는 범위 = 내 역할(role) 배정 메뉴. 권한 밖 메뉴 노출 방지."""
    role = _m._BR2ROLE_MENU.get(user["role"], user["role"])
    return {rm.menu_id: rm.sort_order for rm in
            db.query(models.SysRoleMenu).filter_by(role_id=role, visible_yn=True).all()}


@router.get("/me/menu-config")
def my_menu_config(lang: str = "ko", user=Depends(auth.get_current_user),
                   db: Session = Depends(get_db)):
    """내 메뉴 개인화 데이터 — master(등록된 전체 메뉴 + allowed 플래그) + assigned(내 현재 구성).
    좌측엔 전체 메뉴를 다 보여주고 각 항목에 사용 여부(사용가능/불가) 표시. 저장은 역할 허용 범위로 제한."""
    allowed = set(_m._my_allowed_menus(db, user))
    menus = db.query(models.SysMenu).filter_by(use_yn=True).all()
    i18n = {x.menu_id: x.menu_name for x in
            db.query(models.SysMenuI18n).filter_by(language_code=lang).all()}
    kids = {}
    for m in menus:
        if m.parent_menu_id:
            kids.setdefault(m.parent_menu_id, []).append(m)
    master = []
    for r in sorted([m for m in menus if not m.parent_menu_id], key=lambda x: x.default_sort_order):
        ch = [{"menuId": c.menu_id, "menuCode": c.menu_code,
               "menuName": i18n.get(c.menu_id, c.menu_code), "routePath": c.route_path,
               "icon": c.icon_name, "allowed": c.menu_id in allowed}   # 내 역할 사용가능 여부
              for c in sorted(kids.get(r.menu_id, []), key=lambda x: x.default_sort_order)]
        if not ch:
            continue
        master.append({"menuId": r.menu_id, "menuCode": r.menu_code,
                       "menuName": i18n.get(r.menu_id, r.menu_code), "icon": r.icon_name,
                       "children": ch})
    ums = {um.menu_id: um.sort_order for um in
           db.query(models.SysUserMenu).filter_by(user_id=user["uid"], visible_yn=True).all()}
    assigned = _m._menu_tree(db, ums if ums else _m._my_allowed_menus(db, user), lang)  # 미설정이면 역할 기본
    return {"master": master, "assigned": assigned}


@router.put("/me/menu-config")
def save_my_menu_config(body: schemas.MenuAssignReq, user=Depends(auth.get_current_user),
                        db: Session = Depends(get_db)):
    """내 메뉴 개인화 저장 — 내 역할 허용 메뉴로 범위 제한(권한 상승 방지). sys_user_menu(본인 id)."""
    allowed = set(_m._my_allowed_menus(db, user))
    for g in body.menus:                       # 역할 허용 밖 항목 제거
        g["children"] = [c for c in (g.get("children") or []) if c.get("menuId") in allowed]
    menus = {m.menu_id: m for m in db.query(models.SysMenu).all()}
    role = _m._BR2ROLE_MENU.get(user["role"], user["role"])
    rows = _m._save_assign_rows(db, menus, body, role)   # 빈그룹·중복·중지 검증(§8)
    db.query(models.SysUserMenu).filter_by(user_id=user["uid"]).delete()
    for mid, so in rows:
        db.add(models.SysUserMenu(user_id=user["uid"], menu_id=mid, sort_order=so))
    db.commit()
    return {"saved": len(rows)}


# ── v4 화면 메뉴 설정(역할별·개인별 숨김/순서) ──────────────────────────────
# 구 메뉴(sys_menu)는 구 화면 route 체계라 v4 view id 와 맞지 않는다. v4 는 view id 목록만 저장한다.
# 저장: WorkflowEvent latest-wins, case_id "v4nav:role:{ui}" / "v4nav:user:{uid}", action "v4nav.config".
# 화면 노출만 바꾼다 — 실제 권한은 API RBAC 가 지킨다(메뉴를 숨겨도 권한이 생기거나 사라지지 않는다).
V4NAV_ACTION = "v4nav.config"
V4NAV_UI_ROLES = ("ent", "cons", "aud", "sha", "adm", "pen")
V4NAV_ROLE_OF = {"applicant": "ent", "penyelia_halal": "ent", "client": "ent", "pendamping_pph": "pen",
                 "consultant": "cons", "auditor": "aud", "fatwa_liaison": "sha", "sharia": "sha",
                 "admin": "adm", "operator": "adm", "ops": "adm"}
_V4NAV_ID = re.compile(r"^[a-z0-9][a-z0-9-]{0,39}$")


def _v4nav_clean(body):
    b = body or {}
    out = {}
    for k in ("hidden", "order"):
        vals = b.get(k) or []
        if not isinstance(vals, list):
            raise HTTPException(422, {"code": "BAD_NAV_" + k.upper()})
        seen, clean = set(), []
        for v in vals[:80]:
            v = str(v or "").strip()
            if not _V4NAV_ID.match(v):
                raise HTTPException(422, {"code": "BAD_NAV_VIEW", "view": v[:40]})
            if v not in seen:
                seen.add(v)
                clean.append(v)
        out[k] = clean
    return out


def _v4nav_get(db, key):
    ev = (db.query(models.WorkflowEvent).filter_by(case_id=key, action=_m.V4NAV_ACTION)
          .order_by(models.WorkflowEvent.created_at.desc()).first())
    p = (ev.payload or {}) if ev else {}
    return {"hidden": list(p.get("hidden") or []), "order": list(p.get("order") or []),
            "updated_at": ev.created_at.isoformat() if ev else None}


def _v4nav_put(db, key, user, cfg, org_id=None):
    import types as _types
    sm.record_event(db, _types.SimpleNamespace(case_id=key, org_id=org_id or user.get("org_id")),
                    "settings", "settings", _m.V4NAV_ACTION, user["role"], user["uid"], cfg)


@router.get("/me/v4-nav")
def my_v4_nav(user=Depends(auth.get_current_user), db: Session = Depends(get_db)):
    """내 v4 메뉴 설정 — 역할 설정(관리자) + 개인 설정. 화면은 역할 숨김 → 개인 숨김 → 개인 순서(없으면 역할 순서)로 적용."""
    ui = _m.V4NAV_ROLE_OF.get(user["role"])
    if not ui:
        return {"ui_role": None, "role": {"hidden": [], "order": []}, "user": {"hidden": [], "order": []}}
    return {"ui_role": ui, "role": _m._v4nav_get(db, "v4nav:role:" + ui),
            "user": _m._v4nav_get(db, "v4nav:user:" + user["uid"])}


@router.put("/me/v4-nav")
def put_my_v4_nav(body: dict = None, user=Depends(auth.get_current_user), db: Session = Depends(get_db)):
    cfg = _m._v4nav_clean(body)
    _m._v4nav_put(db, "v4nav:user:" + user["uid"], user, cfg)
    db.commit()
    return {"ok": True, "user": _m._v4nav_get(db, "v4nav:user:" + user["uid"])}


@router.post("/me/v4-nav/reset")
def reset_my_v4_nav(user=Depends(auth.get_current_user), db: Session = Depends(get_db)):
    _m._v4nav_put(db, "v4nav:user:" + user["uid"], user, {"hidden": [], "order": []})
    db.commit()
    return {"ok": True}


@router.get("/admin/v4-nav")
def admin_v4_nav(user=Depends(auth.require_roles("operator")), db: Session = Depends(get_db)):
    return {"roles": {ui: _m._v4nav_get(db, "v4nav:role:" + ui) for ui in _m.V4NAV_UI_ROLES}}


@router.put("/admin/v4-nav/{ui_role}")
def put_admin_v4_nav(ui_role: str, body: dict = None, user=Depends(auth.require_roles("operator")),
                     db: Session = Depends(get_db)):
    if ui_role not in _m.V4NAV_UI_ROLES:
        raise HTTPException(404, {"code": "UNKNOWN_UI_ROLE", "ui_role": ui_role})
    cfg = _m._v4nav_clean(body)
    _m._v4nav_put(db, "v4nav:role:" + ui_role, user, cfg)
    _m._audit(db, user, "admin.v4nav.set", "v4nav", ui_role, None, {"hidden": cfg["hidden"], "order": cfg["order"]}, commit=False)
    db.commit()
    return {"ok": True, "ui_role": ui_role, "config": _m._v4nav_get(db, "v4nav:role:" + ui_role)}


@router.post("/me/menu-config/reset")
def reset_my_menu_config(user=Depends(auth.get_current_user), db: Session = Depends(get_db)):
    """내 메뉴를 역할 기본값으로 초기화 — 내 sys_user_menu 삭제(역할 기본으로 폴백)."""
    n = db.query(models.SysUserMenu).filter_by(user_id=user["uid"]).delete()
    db.commit()
    return {"reset": n}


@router.get("/admin/menus")
def admin_menus(lang: str = "ko", user=Depends(auth.require_roles("admin")),
                db: Session = Depends(get_db)):
    """전체 메뉴 마스터 트리(배정화면 좌측). 설계서 §6.1."""
    menus = db.query(models.SysMenu).all()
    i18n = {x.menu_id: x.menu_name for x in
            db.query(models.SysMenuI18n).filter_by(language_code=lang).all()}

    def node(m):
        return {"menuId": m.menu_id, "menuCode": m.menu_code,
                "menuName": i18n.get(m.menu_id, m.menu_code), "menuType": m.menu_type,
                "routePath": m.route_path, "icon": m.icon_name, "useYn": m.use_yn,
                "requiredYn": m.required_yn, "systemAdminYn": m.system_admin_yn,
                "sortOrder": m.default_sort_order}
    kids = {}
    for m in menus:
        if m.parent_menu_id:
            kids.setdefault(m.parent_menu_id, []).append(m)
    out = []
    for r in sorted([m for m in menus if not m.parent_menu_id], key=lambda x: x.default_sort_order):
        n = node(r)
        n["children"] = [node(c) for c in sorted(kids.get(r.menu_id, []), key=lambda x: x.default_sort_order)]
        out.append(n)
    return out


@router.get("/admin/assign/role/{role_id}/menus")
def get_role_assign(role_id: str, lang: str = "ko", user=Depends(auth.require_roles("admin")),
                    db: Session = Depends(get_db)):
    """역할 배정 메뉴 트리(배정화면 우측). 설계서 §6.1."""
    rms = {rm.menu_id: rm.sort_order for rm in
           db.query(models.SysRoleMenu).filter_by(role_id=role_id).all()}
    return _m._menu_tree(db, rms, lang)


@router.put("/admin/assign/role/{role_id}/menus")
def put_role_assign(role_id: str, body: schemas.MenuAssignReq,
                    user=Depends(auth.require_roles("admin")), db: Session = Depends(get_db)):
    """역할 배정 저장 + 검증(설계서 §8): 부모자동·빈그룹제외·중복금지·중지금지·관리자메뉴제한·순서재정렬."""
    menus = {m.menu_id: m for m in db.query(models.SysMenu).all()}
    seen = set()
    rows = []
    for gi, g in enumerate(body.menus, 1):
        gm = menus.get(g.get("menuId"))
        if not gm:
            continue
        valid = []
        for c in (g.get("children") or []):
            cm = menus.get(c.get("menuId"))
            if not cm or cm.menu_id in seen:      # §8-3 중복 금지
                continue
            if not cm.use_yn:                      # §8-6 사용중지 메뉴 배정 금지
                continue
            if cm.system_admin_yn and role_id not in ("admin", "ops"):  # §8-5 관리자 메뉴 제한
                continue
            seen.add(cm.menu_id)                   # 즉시 추가 → 그룹 내·간 중복 모두 차단
            valid.append(cm)
        if not valid:                              # §8-2 빈 1뎁스 제외
            continue
        if gm.menu_id not in seen:                 # §8-1 부모 자동 추가
            seen.add(gm.menu_id)
            rows.append((gm.menu_id, gi))
        for ci, cm in enumerate(valid, 1):
            rows.append((cm.menu_id, ci))          # §8-7 순서 자동 재정렬
    db.query(models.SysRoleMenu).filter_by(role_id=role_id).delete()
    for mid, so in rows:
        db.add(models.SysRoleMenu(role_id=role_id, menu_id=mid, sort_order=so))
    db.commit()
    return {"role_id": role_id, "saved": len(rows)}


def _save_assign_rows(db, menus, body, target_role):
    """배정 검증 공통(설계서 §8) → [(menu_id, sort_order)]. target_role은 관리자메뉴 제한 판정용."""
    seen = set()
    rows = []
    for gi, g in enumerate(body.menus, 1):
        gm = menus.get(g.get("menuId"))
        if not gm:
            continue
        valid = []
        for c in (g.get("children") or []):
            cm = menus.get(c.get("menuId"))
            if not cm or cm.menu_id in seen or not cm.use_yn:
                continue
            if cm.system_admin_yn and target_role not in ("admin", "ops"):
                continue
            seen.add(cm.menu_id)
            valid.append(cm)
        if not valid:
            continue
        if gm.menu_id not in seen:
            seen.add(gm.menu_id)
            rows.append((gm.menu_id, gi))
        for ci, cm in enumerate(valid, 1):
            rows.append((cm.menu_id, ci))
    return rows


@router.get("/admin/assign/user/{user_id}/menus")
def get_user_assign(user_id: str, lang: str = "ko", user=Depends(auth.require_roles("admin")),
                    db: Session = Depends(get_db)):
    """사용자별 배정 메뉴 트리 — 설계서 §3.4·§6.3. 빈 배정이면 [](reset로 역할 복사)."""
    ums = {um.menu_id: um.sort_order for um in
           db.query(models.SysUserMenu).filter_by(user_id=user_id).all()}
    return _m._menu_tree(db, ums, lang)


@router.put("/admin/assign/user/{user_id}/menus")
def put_user_assign(user_id: str, body: schemas.MenuAssignReq,
                    user=Depends(auth.require_roles("admin")), db: Session = Depends(get_db)):
    """사용자별 배정 저장 — 설계서 §3.4·§8. 관리자메뉴 제한은 대상 사용자 역할 기준."""
    menus = {m.menu_id: m for m in db.query(models.SysMenu).all()}
    u = db.get(models.User, user_id)
    urole = _m._BR2ROLE_MENU.get(u.role, u.role) if u else ""
    rows = _m._save_assign_rows(db, menus, body, urole)
    db.query(models.SysUserMenu).filter_by(user_id=user_id).delete()
    for mid, so in rows:
        db.add(models.SysUserMenu(user_id=user_id, menu_id=mid, sort_order=so))
    db.commit()
    return {"user_id": user_id, "saved": len(rows)}


@router.post("/admin/assign/user/{user_id}/reset-to-role")
def reset_user_to_role(user_id: str, user=Depends(auth.require_roles("admin")),
                       db: Session = Depends(get_db)):
    """사용자 배정을 역할 기본값으로 재설정(복사) — 설계서 §6.3."""
    u = db.get(models.User, user_id)
    if not u:
        raise HTTPException(404, {"code": "USER_NOT_FOUND"})
    role = _m._BR2ROLE_MENU.get(u.role, u.role)
    rms = db.query(models.SysRoleMenu).filter_by(role_id=role).all()
    db.query(models.SysUserMenu).filter_by(user_id=user_id).delete()
    for rm in rms:
        db.add(models.SysUserMenu(user_id=user_id, menu_id=rm.menu_id, sort_order=rm.sort_order))
    db.commit()
    return {"user_id": user_id, "copied": len(rms), "role": role}


# ===== P5: 기관별 배정 =====
@router.get("/admin/assign/org/{org_id}/menus")
def get_org_assign(org_id: str, lang: str = "ko", user=Depends(auth.require_roles("admin")),
                   db: Session = Depends(get_db)):
    """기관별 배정 메뉴 트리 — 설계서 §3.5."""
    oms = {om.menu_id: om.sort_order for om in
           db.query(models.SysOrgMenu).filter_by(org_id=org_id).all()}
    return _m._menu_tree(db, oms, lang)


@router.put("/admin/assign/org/{org_id}/menus")
def put_org_assign(org_id: str, body: schemas.MenuAssignReq,
                   user=Depends(auth.require_roles("admin")), db: Session = Depends(get_db)):
    """기관별 배정 저장 — 설계서 §3.5·§8. 기관은 다양한 역할 포함 → 관리자메뉴 허용."""
    menus = {m.menu_id: m for m in db.query(models.SysMenu).all()}
    rows = _m._save_assign_rows(db, menus, body, "admin")
    db.query(models.SysOrgMenu).filter_by(org_id=org_id).delete()
    for mid, so in rows:
        db.add(models.SysOrgMenu(org_id=org_id, menu_id=mid, sort_order=so))
    db.commit()
    return {"org_id": org_id, "saved": len(rows)}


# ===== P6: 기능 권한 (메뉴 노출과 분리) =====
_PERM_FIELDS = ["view", "create", "update", "delete", "submit", "approve", "sign", "download"]


@router.get("/admin/assign/{atype}/{target_id}/permissions")
def get_permissions(atype: str, target_id: str, user=Depends(auth.require_roles("admin")),
                    db: Session = Depends(get_db)):
    """메뉴 기능 권한 조회(atype=role|org|user) — 설계서 §3.6·§9."""
    out = {}
    for p in db.query(models.SysMenuPermission).filter_by(
            assignment_type=atype.upper(), target_id=target_id).all():
        out[p.menu_id] = {f: bool(getattr(p, "can_" + f)) for f in _m._PERM_FIELDS}
    return out


@router.put("/admin/assign/{atype}/{target_id}/permissions")
def put_permissions(atype: str, target_id: str, body: schemas.MenuPermissionReq,
                    user=Depends(auth.require_roles("admin")), db: Session = Depends(get_db)):
    """메뉴 기능 권한 저장 — 설계서 §3.6·§9. {menu_id: {view,create,...}}."""
    db.query(models.SysMenuPermission).filter_by(
        assignment_type=atype.upper(), target_id=target_id).delete()
    for mid, perm in (body.permissions or {}).items():
        kw = {"can_" + f: bool((perm or {}).get(f, False)) for f in _m._PERM_FIELDS}
        db.add(models.SysMenuPermission(assignment_type=atype.upper(), target_id=target_id,
                                        menu_id=mid, **kw))
    db.commit()
    return {"saved": len(body.permissions or {})}


_EXPORTED = [
    k for k in list(globals())
    if k not in _PRE_KEYS and not k.startswith("__") and k not in ("_EXPORTED",)
]


def _export_to_main():
    g = globals()
    for k in _EXPORTED:
        if k not in _m.__dict__:
            _m.__dict__[k] = g[k]
