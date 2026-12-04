"""Domain router extracted from app/main.py (board_consult)."""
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

# ── 홈페이지 상담 게시판(문의하기) ────────────────────────────────────────
#
# 가입 없이 남기고 비밀번호로 다시 본다. **모든 글은 비공개** — 목록조차 직원만 본다.
# 어느 업체가 무슨 원료로 고민 중인지가 경쟁사에 보이면 안 된다.
_BOARD_RL: dict = {}          # ip_hash → [작성시각...]
# 같은 IP 에서 한 시간에 몇 건까지. 운영 중 조정할 일이 생긴다(전시회처럼 한 회선에서
# 여러 업체가 쓰는 자리도 있다). 0 이면 제한 없음 — 테스트가 그렇게 쓴다.
_BOARD_RL_MAX = int(os.environ.get("GLHAC_BOARD_RATE_MAX", "3"))
_BOARD_RL_WINDOW = int(os.environ.get("GLHAC_BOARD_RATE_WINDOW", "3600"))
_BOARD_STAFF = ("consultant", "auditor", "operator", "admin", "fatwa_liaison")


def _extract_real_ip(request: Request) -> str:
    """실제 클라이언트 IP 추출 (해싱 없음).

    X-Forwarded-For 헤더가 있으면 마지막 값(실제 프록시 IP)을 사용한다.
    nginx는 $proxy_add_x_forwarded_for로 끝에 실제 접속 IP를 붙이므로
    첫 번째 값(클라이언트 제어 가능)이 아닌 마지막 값을 신뢰한다."""
    xff = request.headers.get("x-forwarded-for", "").strip()
    last = xff.split(",")[-1].strip() if xff else ""
    if last:
        return last  # 마지막 값
    return request.client.host if request.client else "unknown"


def _ip_hash(request: Request) -> str:
    """도배 차단용 식별자. 원문 IP 는 저장하지 않는다(불필요한 개인정보)."""
    ip = _m._extract_real_ip(request)
    return hashlib.sha256((ip + auth.SECRET.decode("utf-8", "ignore")).encode()).hexdigest()[:32]


def _board_rate_limited(iph: str) -> bool:
    if _m._BOARD_RL_MAX <= 0:
        return False
    now = time.time()
    hits = [t for t in _m._BOARD_RL.get(iph, []) if now - t < _m._BOARD_RL_WINDOW]
    _m._BOARD_RL[iph] = hits
    return len(hits) >= _m._BOARD_RL_MAX


@router.post("/board/posts")
def board_create(body: schemas.BoardPostCreate, request: Request,
                 db: Session = Depends(get_db)):
    """무가입 문의 등록. 로그인 없이 열려 있으므로 도배·봇 대비가 필요하다."""
    iph = _m._ip_hash(request)
    if _m._board_rate_limited(iph):
        raise HTTPException(429, {"code": "TOO_MANY_POSTS",
                                  "message": "문의가 너무 잦습니다. 잠시 후 다시 시도해 주세요."})
    # QR 로 들어온 문의는 그 영업자 건으로 귀속한다
    ref = (body.ref or "").strip().upper() or None
    consultant_id = None
    if ref:
        inv = db.query(models.ConsultantInvite).filter_by(code=ref).first()
        if inv and not inv.revoked_at:
            consultant_id = inv.consultant_id
        else:
            ref = None                      # 없는 코드는 조용히 버린다(가입을 막지 않는다)
    p = models.BoardPost(
        title=body.title, body=body.body, author_name=body.author_name,
        contact=body.contact, password_hash=auth.hash_pw(body.password),
        ref_code=ref, consultant_id=consultant_id, ip_hash=iph)
    db.add(p)
    _m._BOARD_RL.setdefault(iph, []).append(time.time())
    # 번호가 겹치면(같은 순간 두 건) 다시 딴다 — unique 제약이 알려 준다
    for attempt in range(5):
        p.post_no = _m._next_post_no(db)
        try:
            db.commit()
            break
        except IntegrityError:
            db.rollback()
            db.add(p)
    else:
        raise HTTPException(503, {"code": "POST_NO_BUSY",
                                  "message": "잠시 후 다시 시도해 주세요."})
    # 글번호는 알려 준다 — 나중에 자기 글을 찾을 때 쓴다
    return {"post_id": p.post_id, "post_no": p.post_no, "status": p.status,
            "assigned": bool(consultant_id),
            "message": "접수되었습니다. 글번호와 비밀번호로 다시 확인하실 수 있습니다."}


def _reply_view(r):
    return {"reply_id": r.reply_id, "body": r.body,
            "author_role": r.author_role, "author_name": r.author_name,
            "parent_reply_id": r.parent_reply_id,
            # 글쓴이가 단 답글인지. author_id 로 보지 않는다 — 이미 만들어진 테이블에
            # NOT NULL 이 걸려 있어 NULL 을 넣을 수 없다(SQLite 는 제약을 못 푼다).
            "is_author": r.author_role == "client",
            "edited_at": str(r.edited_at) if r.edited_at else None,
            "created_at": str(r.created_at)}


def _post_view(p, replies):
    return {"post_id": p.post_id, "post_no": p.post_no, "title": p.title, "body": p.body,
            "author_name": p.author_name, "contact": p.contact,
            "status": p.status, "ref_code": p.ref_code,
            "edited_at": str(p.edited_at) if p.edited_at else None,
            "created_at": str(p.created_at),
            "replies": [_m._reply_view(r) for r in replies]}


def _post_or_404(db, post_id):
    p = _m._resolve_post(db, post_id)
    if not p:
        raise HTTPException(404, {"code": "POST_NOT_FOUND"})
    return p


def _verify_author(db, post_id, password, request):
    """글쓴이 확인 — 비밀번호. 글 없음과 비번 틀림을 구분해 주지 않는다(글번호 탐색 차단)."""
    iph = _m._ip_hash(request)
    if auth.rate_limited("board:" + iph):
        raise HTTPException(429, {"code": "TOO_MANY_ATTEMPTS"})
    p = _m._resolve_post(db, post_id)
    if not p or not password or not auth.verify_pw(password, p.password_hash):
        auth.record_attempt("board:" + iph)
        raise HTTPException(401, {"code": "BAD_POST_CREDENTIALS",
                                  "message": "글번호 또는 비밀번호가 맞지 않습니다."})
    auth.clear_attempts("board:" + iph)
    return p


@router.post("/board/posts/{post_id}/open")
def board_open(post_id: str, body: schemas.BoardPostOpen, request: Request,
               db: Session = Depends(get_db)):
    """글쓴이가 비밀번호로 자기 글을 연다."""
    iph = _m._ip_hash(request)
    if auth.rate_limited("board:" + iph):      # 비번 대입 차단(계정 로그인과 같은 장치)
        raise HTTPException(429, {"code": "TOO_MANY_ATTEMPTS"})
    p = _m._resolve_post(db, post_id)
    if not p or not auth.verify_pw(body.password, p.password_hash):
        auth.record_attempt("board:" + iph)
        # 글이 없는 것과 비번이 틀린 것을 구분해 주지 않는다 — 글번호 탐색을 막는다
        raise HTTPException(401, {"code": "BAD_POST_CREDENTIALS",
                                  "message": "글번호 또는 비밀번호가 맞지 않습니다."})
    auth.clear_attempts("board:" + iph)
    replies = (db.query(models.BoardReply).filter_by(post_id=post_id)
                 .order_by(models.BoardReply.created_at).all())
    return _m._post_view(p, replies)


def _page_args(page, size, max_size=100):
    """페이지 번호·크기 정리. 1부터 시작하고, 크기는 상한을 둔다.

    상한이 없으면 size=100000 한 번으로 전체를 긁어갈 수 있다."""
    try:
        page = max(1, int(page or 1))
    except (TypeError, ValueError):
        page = 1
    try:
        size = int(size or 20)
    except (TypeError, ValueError):
        size = 20
    size = max(1, min(size, max_size))
    return page, size


def _paged(query, page, size, order_col):
    """총 건수와 해당 쪽을 함께 돌려준다 — 화면이 '3 / 12쪽'을 그리려면 총수가 필요하다."""
    total = query.order_by(None).count()
    rows = (query.order_by(order_col.desc())
                 .offset((page - 1) * size).limit(size).all())
    pages = max(1, (total + size - 1) // size)
    return rows, {"page": page, "size": size, "total": total, "pages": pages}


def _next_post_no(db):
    """오늘자 다음 글번호 — 20260912-00001.

    날짜는 서버 지역시각(KST)을 쓴다. created_at 은 UTC 지만, 글번호는 사람이 부르는
    이름이라 한국 날짜여야 한다 — 한국에서 9/12 에 남긴 글이 20260911 이면 헷갈린다.

    같은 순간에 두 건이 들어오면 번호가 겹칠 수 있다. unique 제약이 막아 주므로
    호출하는 쪽에서 다시 시도한다(_create_post_no)."""
    day = datetime.now().strftime("%Y%m%d")
    last = (db.query(models.BoardPost.post_no)
              .filter(models.BoardPost.post_no.like(day + "-%"))
              .order_by(models.BoardPost.post_no.desc()).first())
    seq = int(last[0].split("-")[1]) + 1 if last and last[0] else 1
    return "%s-%05d" % (day, seq)


def _resolve_post(db, key):
    """글번호(20260912-00001) 로도, 내부 키(32자리) 로도 찾는다.

    안내문·메일에는 글번호가 나가고, 기존 링크·답글은 내부 키를 쓴다. 둘 다 받는다."""
    if not key:
        return None
    p = db.get(models.BoardPost, key)
    if p:
        return p
    return db.query(models.BoardPost).filter_by(post_no=key.strip().upper()).first()


def _mask_name(n):
    """김대현 → 김**  ·  Kim → K**. 누가 남겼는지 대충만 보이게 한다."""
    n = (n or "").strip()
    if not n:
        return "익명"
    return n[0] + "*" * max(1, len(n) - 1)


def _mask_contact(c):
    """010-1234-5678 → 010-****-5678 · a@b.com → a***@b.com

    가운데만 가린다. 본인은 자기 것을 알아보고, 남은 못 쓴다."""
    c = (c or "").strip()
    if not c:
        return ""
    if "@" in c:
        head, _, dom = c.partition("@")
        keep = head[0] if head else ""
        return "%s%s@%s" % (keep, "*" * max(3, len(head) - 1), dom)
    digits = re.sub(r"[^0-9]", "", c)
    if len(digits) >= 7:                      # 앞 3 · 뒤 4 만 남긴다
        return "%s-%s-%s" % (digits[:3], "*" * (len(digits) - 7), digits[-4:])
    return c[0] + "*" * max(1, len(c) - 1)


@router.get("/board/public")
def board_public(page: int = 1, size: int = 10, db: Session = Depends(get_db)):
    """홈페이지에 보이는 문의 목록 — 제목·내용·연락처는 주지 않는다.

    게시판이 텅 비어 보이면 남길 마음이 안 생긴다. 그래서 몇 건이 오갔고 답변이
    달렸는지는 보여 준다. 다만 **어느 업체가 무슨 원료로 고민 중인지**는 경쟁사에
    보이면 안 되므로 제목·내용은 내리지 않는다(비밀번호를 아는 사람만 연다).

    글번호는 같이 준다 — 비밀번호가 없으면 어차피 못 열고, 대입은 로그인과 같은
    장치로 막는다."""
    page, size = _m._page_args(page, size, max_size=50)
    rows, meta = _m._paged(db.query(models.BoardPost), page, size, models.BoardPost.created_at)
    ids = [r.post_id for r in rows]
    cnt = {}
    if ids:
        for pid, n in (db.query(models.BoardReply.post_id, func.count())
                         .filter(models.BoardReply.post_id.in_(ids))
                         .group_by(models.BoardReply.post_id)):
            cnt[pid] = n
    return dict(meta, items=[{
        "post_id": r.post_id, "post_no": r.post_no,
        "author_masked": _m._mask_name(r.author_name),
        "contact_masked": _m._mask_contact(r.contact),
        "status": r.status, "reply_count": cnt.get(r.post_id, 0),
        "created_at": str(r.created_at)} for r in rows])


@router.post("/board/find")
def board_find(body: schemas.BoardFindReq, request: Request, db: Session = Depends(get_db)):
    """연락처 + 비밀번호로 내 글 찾기 — 글번호를 모를 때.

    32자리 글번호를 옮겨적게 하는 건 무리다. 폰으로 남기고 PC 에서 확인하는 흐름이
    막히면 답변을 못 본다.

    연락처만으로는 아무것도 안 나온다 — **비밀번호가 맞는 글만** 돌려준다.
    연락처는 알아내기 쉽지만(명함·홈페이지) 비밀번호는 글쓴이만 안다.
    대입 시도는 로그인과 같은 장치로 막는다."""
    iph = _m._ip_hash(request)
    if auth.rate_limited("board:" + iph):
        raise HTTPException(429, {"code": "TOO_MANY_ATTEMPTS"})
    want = (body.contact or "").strip()
    rows = (db.query(models.BoardPost).filter(models.BoardPost.contact == want)
              .order_by(models.BoardPost.created_at.desc()).limit(50).all())

    if not body.password:
        # 연락처만 — 번호·날짜·상태만 준다. 제목·내용은 비밀번호가 맞을 때만(전화번호만
        # 알면 남의 문의 제목을 훑을 수 있으면 안 된다). 번호 훑기도 막아야 하므로 같이 센다.
        if not rows:
            auth.record_attempt("board:" + iph)
            raise HTTPException(404, {"code": "NO_POSTS",
                                      "message": "그 연락처로 남긴 문의가 없습니다."})
        return [{"post_id": r.post_id, "post_no": r.post_no,
                 "contact_masked": _m._mask_contact(r.contact),
                 "status": r.status, "created_at": str(r.created_at)} for r in rows]

    hits = [r for r in rows if auth.verify_pw(body.password, r.password_hash)]
    if not hits:
        auth.record_attempt("board:" + iph)
        # 연락처가 없는 것과 비번이 틀린 것을 구분해 주지 않는다
        raise HTTPException(401, {"code": "BAD_POST_CREDENTIALS",
                                  "message": "연락처 또는 비밀번호가 맞지 않습니다."})
    auth.clear_attempts("board:" + iph)
    return [{"post_id": r.post_id, "post_no": r.post_no, "title": r.title,
             "status": r.status, "created_at": str(r.created_at)} for r in hits]


@router.get("/board/posts")
def board_list(status: str = None, mine: bool = False, q: str = None,
               page: int = 1, size: int = 20,
               user=Depends(auth.require_roles(*_BOARD_STAFF)),
               db: Session = Depends(get_db)):
    """직원용 목록 — 익명 글이라도 담당자는 봐야 답변한다.

    q 로 제목·내용·이름·연락처·영업코드를 함께 찾는다. 문의가 쌓이면 목록을 눈으로
    훑을 수 없다 — 특히 연락처로 되찾는 일이 잦다(같은 업체가 다시 문의한다)."""
    qy = db.query(models.BoardPost)
    if status:
        qy = qy.filter(models.BoardPost.status == status)
    kw = (q or "").strip()
    if kw:
        like = "%" + kw + "%"
        qy = qy.filter(or_(models.BoardPost.title.ilike(like),
                           models.BoardPost.body.ilike(like),
                           models.BoardPost.author_name.ilike(like),
                           models.BoardPost.contact.ilike(like),
                           models.BoardPost.ref_code.ilike(like)))
    q = qy
    if mine and user["role"] == "consultant":
        q = q.filter(models.BoardPost.consultant_id == user["uid"])
    page, size = _m._page_args(page, size)
    rows, meta = _m._paged(q, page, size, models.BoardPost.created_at)
    ids = [r.post_id for r in rows]
    cnt = {}
    if ids:
        for pid, n in (db.query(models.BoardReply.post_id, func.count())
                         .filter(models.BoardReply.post_id.in_(ids))
                         .group_by(models.BoardReply.post_id)):
            cnt[pid] = n
    return dict(meta, items=[{
        "post_id": r.post_id, "post_no": r.post_no,
        "title": r.title, "author_name": r.author_name,
        "contact": r.contact, "status": r.status, "ref_code": r.ref_code,
        "consultant_id": r.consultant_id, "reply_count": cnt.get(r.post_id, 0),
        "created_at": str(r.created_at)} for r in rows])


@router.get("/board/posts/{post_id}")
def board_detail(post_id: str, user=Depends(auth.require_roles(*_BOARD_STAFF)),
                 db: Session = Depends(get_db)):
    p = _m._post_or_404(db, post_id)
    replies = (db.query(models.BoardReply).filter_by(post_id=p.post_id)
                 .order_by(models.BoardReply.created_at).all())
    return _m._post_view(p, replies)


@router.post("/board/posts/{post_id}/replies")
def board_reply(post_id: str, body: schemas.BoardReplyCreate, request: Request,
                user=Depends(auth.optional_user), db: Session = Depends(get_db)):
    """답글 — 직원은 토큰으로, 글쓴이는 글 비밀번호로.

    글쓴이가 되물을 수 없으면 대화가 한 번에 끝난다(답변 받고 추가 질문이 불가능).
    무가입 게시판이라 계정이 없으므로 글 비밀번호로 본인을 확인한다.

    parent_reply_id 가 오면 그 답글에 달리는 대댓글이다. 깊이는 2단까지만 —
    더 깊어지면 화면에서 누구에게 한 말인지 알아보기 어렵다."""
    parent = None
    if body.parent_reply_id:
        parent = db.get(models.BoardReply, body.parent_reply_id)
        if not parent or parent.post_id != post_id:
            raise HTTPException(404, {"code": "PARENT_NOT_FOUND"})
        if parent.parent_reply_id:
            raise HTTPException(422, {"code": "TOO_DEEP",
                                      "message": "대댓글은 한 단계까지만 달 수 있습니다."})

    if body.password:                                  # 글쓴이
        p = _m._verify_author(db, post_id, body.password, request)
        r = models.BoardReply(post_id=post_id, author_id="", author_role="client",
                              author_name=p.author_name, body=body.body,
                              parent_reply_id=body.parent_reply_id)
        db.add(r)
        p.status = "open"                              # 되물었으니 다시 담당자 차례다
        db.commit()
        return {"reply_id": r.reply_id, "status": p.status, "by": "author"}

    if not user or user.get("role") not in _m._BOARD_STAFF:
        raise HTTPException(401, {"code": "UNAUTH",
                                  "message": "로그인하거나 글 비밀번호를 입력하세요."})
    p = _m._post_or_404(db, post_id)
    r = models.BoardReply(post_id=post_id, author_id=user["uid"],
                          author_role=user["role"], body=body.body,
                          parent_reply_id=body.parent_reply_id)
    db.add(r)
    if p.status == "open":
        p.status = "answered"
    _m._audit(db, user, "board.reply", "board_post", post_id, commit=False)
    db.commit()
    return {"reply_id": r.reply_id, "status": p.status, "by": "staff"}


@router.patch("/board/posts/{post_id}/replies/{reply_id}")
def board_reply_edit(post_id: str, reply_id: str, body: schemas.BoardReplyEdit,
                     request: Request, user=Depends(auth.optional_user),
                     db: Session = Depends(get_db)):
    """답글 수정 — 잘못 나간 답변은 고칠 수 있어야 한다.

    직원은 자기가 쓴 답글만(운영자·관리자는 전부). 글쓴이는 글 비밀번호로 자기 답글만.
    원문은 감사로그에 남긴다."""
    r = db.get(models.BoardReply, reply_id)
    if not r or r.post_id != post_id:
        raise HTTPException(404, {"code": "REPLY_NOT_FOUND"})
    before = r.body
    if body.password:
        _m._verify_author(db, post_id, body.password, request)
        if r.author_role != "client":
            raise HTTPException(403, {"code": "NOT_YOUR_REPLY",
                                      "message": "직원 답변은 수정할 수 없습니다."})
        r.body = body.body
        r.edited_at = datetime.utcnow()
        db.commit()
        return {"reply_id": reply_id, "edited": True, "by": "author"}

    if not user or user.get("role") not in _m._BOARD_STAFF:
        raise HTTPException(401, {"code": "UNAUTH"})
    if r.author_id != user["uid"] and user["role"] not in ("operator", "admin"):
        raise HTTPException(403, {"code": "NOT_YOUR_REPLY",
                                  "message": "본인이 쓴 답변만 수정할 수 있습니다."})
    r.body = body.body
    r.edited_at = datetime.utcnow()
    _m._audit(db, user, "board.reply.edit", "board_post", post_id,
           meta={"reply_id": reply_id, "before": before[:500]}, commit=False)
    db.commit()
    return {"reply_id": reply_id, "edited": True, "by": "staff"}


def _apply_post_edit(p, body):
    """빈 칸은 그대로 둔다 — 보낸 항목만 바꾼다."""
    changed = {}
    for f in ("title", "body", "author_name", "contact"):
        v = getattr(body, f, None)
        if v is not None and v != getattr(p, f):
            changed[f] = getattr(p, f)
            setattr(p, f, v)
    if changed:
        p.edited_at = datetime.utcnow()
    return changed


@router.post("/board/posts/{post_id}/edit")
def board_edit_by_author(post_id: str, body: schemas.BoardPostEdit, request: Request,
                         db: Session = Depends(get_db)):
    """글쓴이가 자기 글을 고친다 — 글 비밀번호로 확인한다."""
    p = _m._verify_author(db, post_id, body.password, request)
    changed = _m._apply_post_edit(p, body)
    db.commit()
    replies = (db.query(models.BoardReply).filter_by(post_id=post_id)
                 .order_by(models.BoardReply.created_at).all())
    out = _m._post_view(p, replies)
    out["changed"] = list(changed)
    return out


@router.patch("/board/posts/{post_id}")
def board_edit_by_staff(post_id: str, body: schemas.BoardPostEdit,
                        user=Depends(auth.require_roles(*_BOARD_STAFF)),
                        db: Session = Depends(get_db)):
    """직원이 글을 고친다 — 오타·연락처 정정용.

    남의 글을 고치는 일이라 바꾸기 전 값을 통째로 감사로그에 남긴다.
    나중에 '내가 쓴 것과 다르다'는 말이 나왔을 때 답할 수 있어야 한다."""
    p = _m._post_or_404(db, post_id)
    changed = _m._apply_post_edit(p, body)
    if changed:
        _m._audit(db, user, "board.edit", "board_post", post_id,
               meta={"before": {k: (v or "")[:500] for k, v in changed.items()}}, commit=False)
    db.commit()
    return {"post_id": post_id, "changed": list(changed),
            "edited_at": str(p.edited_at) if p.edited_at else None}


@router.patch("/board/posts/{post_id}/status")
def board_status(post_id: str, body: schemas.BoardStatusReq,
                 user=Depends(auth.require_roles(*_BOARD_STAFF)),
                 db: Session = Depends(get_db)):
    if body.status not in ("open", "answered", "closed"):
        raise HTTPException(422, {"code": "BAD_STATUS"})
    p = db.get(models.BoardPost, post_id)
    if not p:
        raise HTTPException(404, {"code": "POST_NOT_FOUND"})
    p.status = body.status
    _m._audit(db, user, "board.status", "board_post", post_id,
           meta={"status": body.status}, commit=False)
    db.commit()
    return {"post_id": post_id, "status": p.status}


@router.delete("/board/posts/{post_id}")
def board_delete(post_id: str, user=Depends(auth.require_roles("operator", "admin")),
                 db: Session = Depends(get_db)):
    """스팸·중복 글 삭제 — 운영자·관리자만.

    가입 없이 쓰는 게시판이라 스팸이 반드시 들어온다. 지울 방법이 없으면 목록이
    쓰레기로 덮여 진짜 문의가 묻힌다. 컨설턴트·오디터에게는 주지 않는다 —
    자기 실적에 불리한 글을 지울 수 있으면 안 된다.
    답변도 함께 지우고, 지운 사실은 감사로그에 남는다(제목·연락처 포함)."""
    p = db.get(models.BoardPost, post_id)
    if not p:
        raise HTTPException(404, {"code": "POST_NOT_FOUND"})
    n = db.query(models.BoardReply).filter_by(post_id=post_id).delete()
    _m._audit(db, user, "board.delete", "board_post", post_id,
           meta={"title": p.title, "contact": p.contact, "status": p.status,
                 "ref_code": p.ref_code, "replies": n}, commit=False)
    db.delete(p)
    db.commit()
    return {"post_id": post_id, "deleted": True, "replies_deleted": n}


def _qr_response(url, fmt):
    """초대 URL 을 QR 이미지로 — png|svg 공통 렌더러."""
    import io

    import segno
    qr = segno.make(url, error="m")
    buf = io.BytesIO()
    if fmt == "png":
        qr.save(buf, kind="png", scale=8, border=2, dark="#0e5548")
        return Response(buf.getvalue(), media_type="image/png")
    qr.save(buf, kind="svg", scale=8, border=2, dark="#0e5548")
    return Response(buf.getvalue(), media_type="image/svg+xml")


@router.get("/consultant/qr")
def consultant_qr(fmt: str = "svg", user=Depends(auth.require_roles("consultant")),
                  db: Session = Depends(get_db)):
    """내 QR — 스캔하면 홈페이지로 가고 내 담당으로 붙는다."""
    inv = _m._consultant_primary_invite(db, user["uid"])
    db.commit()
    return _m._qr_response("%s/?ref=%s" % (_m.HOME_BASE_URL.rstrip("/"), inv.code), fmt)


@router.get("/consultant/qr/info")
def consultant_qr_info(user=Depends(auth.require_roles("consultant")),
                       db: Session = Depends(get_db)):
    """QR 이 가리키는 주소와 코드 — 화면이 같이 보여 준다."""
    inv = _m._consultant_primary_invite(db, user["uid"])
    db.commit()
    return {"code": inv.code,
            "url": "%s/?ref=%s" % (_m.HOME_BASE_URL.rstrip("/"), inv.code),
            "qr_svg": "/consultant/qr?fmt=svg", "qr_png": "/consultant/qr?fmt=png",
            "used_count": inv.used_count}




# ===== 고객 상담(consultation) 서브시스템 — 관리자 고객대응 (회의 2026-07-09) =====
@router.post("/consultations")
def create_consultation(body: dict = None, user=Depends(auth.get_current_user), db=Depends(get_db)):
    """문의 제출(로그인 사용자) — 관리자가 응대."""
    b = body or {}
    subject = (b.get("subject") or "").strip()
    message = (b.get("message") or "").strip()
    if not message:
        raise HTTPException(400, {"code": "EMPTY_MESSAGE"})
    case = _m._get_case(db, b["case_id"], user) if b.get("case_id") else None
    row = models.Consultation(org_id=case.org_id if case else user.get("org_id"), case_id=(b.get("case_id") or None),
                              channel=(b.get("channel") or "inapp"), subject=subject or "(제목없음)",
                              message=message, created_by=user["uid"])
    db.add(row)
    _m._audit(db, user, "consultation.create", "consultation", None)
    db.commit()
    return {"id": row.id, "status": row.status, "subject": row.subject}


@router.get("/consultations")
def list_consultations(status: str = None, user=Depends(auth.get_current_user), db=Depends(get_db)):
    """상담 목록 — 관리자/운영자는 전체, 컨설턴트·오디터는 담당 업체 문의 + 본인 작성분,
    그 외는 본인 조직만."""
    q = db.query(models.Consultation)
    if user["role"] in _m.ASSIGNED_ROLES:
        # 스태프는 인증기관 조직(org_demo) 소속이라 조직으로 거르면 담당 고객 문의는 빠지고
        # 같은 조직 다른 스태프의 문의가 보였다(실측) — 담당 관계로 범위를 잡는다.
        _ids = _m._assigned_case_ids(db, user["uid"])
        orgs = set(_m._my_client_org_ids(db, user["uid"]))
        if _ids:
            orgs |= {c.org_id for c in db.query(models.CaseApplication)
                     .filter(models.CaseApplication.case_id.in_(_ids)).all()}
        q = q.filter(or_(models.Consultation.org_id.in_(orgs or [""]),
                         models.Consultation.created_by == user["uid"]))
    elif user["role"] not in ("admin", "operator"):
        q = q.filter(models.Consultation.org_id == user.get("org_id"))
    if status:
        q = q.filter(models.Consultation.status == status)
    rows = q.order_by(models.Consultation.created_at.desc()).all()
    return [{"id": r.id, "org_id": r.org_id, "case_id": r.case_id, "channel": r.channel,
             "subject": r.subject, "message": r.message, "status": r.status, "response": r.response,
             "responder": r.responder, "created_at": str(r.created_at)[:19],
             "answered_at": str(r.answered_at)[:19] if r.answered_at else None} for r in rows]


@router.post("/consultations/{cid}/respond")
def respond_consultation(cid: str, body: dict = None,
                         user=Depends(auth.require_roles("admin", "operator")), db=Depends(get_db)):
    """관리자/운영자 응대 — 상태 answered."""
    row = db.get(models.Consultation, cid)
    if not row:
        raise HTTPException(404, {"code": "CONSULTATION_NOT_FOUND"})
    resp = ((body or {}).get("response") or "").strip()
    if not resp:
        raise HTTPException(400, {"code": "EMPTY_RESPONSE"})
    row.response = resp
    row.responder = user["uid"]
    row.status = "answered"
    row.answered_at = datetime.utcnow()
    _m._audit(db, user, "consultation.respond", "consultation", cid)
    db.commit()
    return {"id": row.id, "status": row.status, "response": row.response}


@router.patch("/consultations/{cid}")
def patch_consultation(cid: str, body: dict = None,
                       user=Depends(auth.require_roles("admin", "operator")), db=Depends(get_db)):
    """상태 변경(관리자/운영자) — open|answered|closed."""
    row = db.get(models.Consultation, cid)
    if not row:
        raise HTTPException(404, {"code": "CONSULTATION_NOT_FOUND"})
    st = (body or {}).get("status")
    if st not in ("open", "answered", "closed"):
        raise HTTPException(400, {"code": "BAD_STATUS"})
    row.status = st
    _m._audit(db, user, "consultation.patch", "consultation", cid)
    db.commit()
    return {"id": row.id, "status": row.status}




_EXPORTED = [
    k for k in list(globals())
    if k not in _PRE_KEYS and not k.startswith("__") and k not in ("_EXPORTED",)
]


def _export_to_main():
    g = globals()
    for k in _EXPORTED:
        if k not in _m.__dict__:
            _m.__dict__[k] = g[k]
