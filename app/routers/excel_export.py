"""Domain router extracted from app/main.py (excel_export)."""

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

# ── S3-4 Excel 내보내기 ────────────────────────────────────────────────────────
@router.get("/cases/{case_id}/materials/export.xlsx")
def export_materials_xlsx(case_id: str, user=Depends(auth.get_current_user),
                          db: Session = Depends(get_db)):
    """원재료 목록 + 매트릭스 Excel(.xlsx) 내보내기."""
    from openpyxl import Workbook
    from openpyxl.styles import Font, PatternFill, Alignment
    from fastapi.responses import StreamingResponse
    _m._get_case(db, case_id, user)
    mats = db.query(models.Material).filter_by(case_id=case_id).all()
    prods = db.query(models.Product).filter_by(case_id=case_id).all()
    links = db.query(models.ProductMaterial).filter_by(case_id=case_id).all()
    link_set = {(lk.product_id, lk.material_id) for lk in links}

    wb = Workbook()
    # Sheet1: 원재료 목록
    ws1 = wb.active
    ws1.title = "원재료 목록"
    hdr = ["성분명", "E-number", "유형", "원천", "공급사", "인증번호", "AI판정", "v1위험도", "증빙여부"]
    for ci, h in enumerate(hdr, 1):
        c = ws1.cell(1, ci, h)
        c.font = Font(bold=True, color="FFFFFF")
        c.fill = PatternFill("solid", fgColor="652672")
        c.alignment = Alignment(horizontal="center")
    for ri, m in enumerate(mats, 2):
        ws1.append([m.name, m.e_number or "", m.mat_type or "", m.source or "",
                    m.supplier or "", m.cert_no or "", m.screen_result or "",
                    m.v1_risk or "", "Y" if m.evidence_provided else "N"])
    ws1.column_dimensions["A"].width = 22

    # Sheet2: 원재료-제품 매트릭스
    ws2 = wb.create_sheet("매트릭스")
    ws2.cell(1, 1, "원재료\\제품").font = Font(bold=True)
    for ci, p in enumerate(prods, 2):
        c = ws2.cell(1, ci, p.name)
        c.font = Font(bold=True)
    for ri, m in enumerate(mats, 2):
        ws2.cell(ri, 1, m.name)
        for ci, p in enumerate(prods, 2):
            ws2.cell(ri, ci, "O" if (p.product_id, m.material_id) in link_set else "")

    buf = io.BytesIO()
    wb.save(buf)
    buf.seek(0)
    return StreamingResponse(buf, media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                             headers={"Content-Disposition": f"attachment; filename=materials_{case_id[:8]}.xlsx"})


@router.get("/cases/{case_id}/materials/{material_id}/evidence")
def list_material_evidence(case_id: str, material_id: str,
                           user=Depends(auth.get_current_user), db: Session = Depends(get_db)):
    _m._get_case(db, case_id, user)
    rows = db.query(models.DocumentAsset).filter_by(case_id=case_id, material_id=material_id).all()
    return [{"document_id": d.document_id, "filename": d.filename,
             "filename_en": d.filename_en, "evidence_type": d.doc_type,
             "review_status": d.review_status, "review_note": d.review_note, "has_file": bool(d.content_b64)} for d in rows]


@router.post("/cases/{case_id}/products/{product_id}/photo")
def add_product_photo(case_id: str, product_id: str, body: schemas.ProductPhotoReq,
                      user=Depends(auth.require_roles("applicant", "consultant")),
                      db: Session = Depends(get_db)):
    """제품 사진 업로드 (설계 G2)."""
    from ..intake import _ctype
    _m._get_case(db, case_id, user)
    p = db.get(models.Product, product_id)
    if not p or p.case_id != case_id:
        raise HTTPException(404, {"code": "PRODUCT_NOT_FOUND"})
    body.filename = intake._nfc(body.filename)
    b64 = _m._validate_upload(body.file_b64, body.filename)
    gps = _m._exif_gps(b64)
    db.add(models.DocumentAsset(case_id=case_id, filename=body.filename,
                                filename_en=_m._fn_en(body.filename), doc_type="product_photo",
                                product_id=product_id, review_status="pending",
                                content_b64=b64,
                                content_type=_ctype(body.filename),
                                lat=gps[0] if gps else None, lng=gps[1] if gps else None,
                                geo_source="exif" if gps else None))
    db.commit()
    return {"product_id": product_id, "ok": True, "gps": bool(gps),
            "lat": gps[0] if gps else None, "lng": gps[1] if gps else None}


@router.get("/cases/{case_id}/products/{product_id}/photos")
def list_product_photos(case_id: str, product_id: str,
                        user=Depends(auth.get_current_user), db: Session = Depends(get_db)):
    _m._get_case(db, case_id, user)
    rows = db.query(models.DocumentAsset).filter_by(case_id=case_id, product_id=product_id,
                                                    doc_type="product_photo").all()
    return [{"document_id": d.document_id, "filename": d.filename,
             "filename_en": d.filename_en, "has_file": bool(d.content_b64),
             "lat": d.lat, "lng": d.lng, "geo_source": d.geo_source} for d in rows]


@router.patch("/documents/{document_id}/geo")
def set_document_geo(document_id: str, body: schemas.GeoReq,
                     user=Depends(auth.require_roles("applicant", "consultant", "auditor", "operator")),
                     db: Session = Depends(get_db)):
    """사진 위치 수동 기록 — EXIF GPS 부재 시 브라우저 geolocation 폴백."""
    d = db.get(models.DocumentAsset, document_id)
    if not d:
        raise HTTPException(404, {"code": "DOC_NOT_FOUND"})
    c = _m._get_case(db, d.case_id, user)
    d.lat, d.lng = float(body.lat), float(body.lng)
    d.geo_source = body.source if body.source in ("browser", "manual") else "browser"
    _m._audit(db, user, "document.geo.set", "document", document_id, d.case_id,
           {"lat": d.lat, "lng": d.lng, "source": d.geo_source})
    db.commit()
    return {"document_id": document_id, "lat": d.lat, "lng": d.lng, "geo_source": d.geo_source}


@router.post("/cases/{case_id}/documents/re-classify")
def bulk_reclassify_documents(case_id: str,
                              user=Depends(auth.require_roles("consultant", "auditor", "admin")),
                              db: Session = Depends(get_db)):
    """문서 파일명 규칙 일괄 재적용(OCR 없이) — 규칙 강화 이전 저장분의 낡은 분류를 교정.
    파일명 규칙이 명시적으로 매칭될 때만 doc_type을 바꾸고, 사유를 함께 반환한다."""
    if os.environ.get("GLHAC_EDITION") == "preassess":
        """문서 파일명 규칙 일괄 재적용(OCR 없이) — 규칙 강화 이전 저장분의 낡은 분류를 교정.
        파일명 규칙이 명시적으로 매칭될 때만 doc_type을 바꾸고, 사유를 함께 반환한다."""
        from ..intake import refine_doctype_reason, DOC_KO
        c = _m._get_case(db, case_id, user)
        changed = []
        for d in db.query(models.DocumentAsset).filter_by(case_id=case_id).all():
            new_dt, why = refine_doctype_reason(d.filename, d.doc_type)
            if why and new_dt != d.doc_type:
                prev = d.doc_type
                d.doc_type = new_dt
                changed.append({"document_id": d.document_id, "filename": d.filename,
                                "from": prev, "from_ko": DOC_KO.get(prev, prev),
                                "to": new_dt, "to_ko": DOC_KO.get(new_dt, new_dt), "reason": why})
        if changed:
            sm.record_event(db, c, c.status, c.status, "documents.bulk_reclassify", user["role"], user["uid"],
                            {"count": len(changed)})
            db.commit()
        return {"changed_count": len(changed), "changed": changed}
    else:
        """문서 파일명 규칙 일괄 재적용(OCR 없이) — 규칙 강화 이전 저장분의 낡은 분류를 교정.
        파일명 규칙이 명시적으로 매칭될 때만 doc_type을 바꾸고, 사유를 함께 반환한다."""
        from ..intake import refine_doctype_reason, DOC_KO
        c = _m._get_case(db, case_id, user)
        sm.lock_scope(db, c)
        changed = []
        for d in db.query(models.DocumentAsset).filter_by(case_id=case_id).all():
            new_dt, why = refine_doctype_reason(d.filename, d.doc_type)
            if why and new_dt != d.doc_type:
                prev = d.doc_type
                d.doc_type = new_dt
                d.review_status, d.review_note = "pending", None
                sm.record_event(db, c, c.status, c.status, "documents.reclassify", user["role"], user["uid"],
                                {"document_id": d.document_id, "from": prev, "to": new_dt})
                changed.append({"document_id": d.document_id, "filename": d.filename,
                                "from": prev, "from_ko": DOC_KO.get(prev, prev),
                                "to": new_dt, "to_ko": DOC_KO.get(new_dt, new_dt), "reason": why})
        if changed:
            sm.record_event(db, c, c.status, c.status, "documents.bulk_reclassify", user["role"], user["uid"],
                            {"count": len(changed)})
            db.commit()
        return {"changed_count": len(changed), "changed": changed}


@router.patch("/documents/{document_id}/reclassify")
def reclassify_document(document_id: str, body: schemas.DocTypeReq,
                        user=Depends(auth.require_roles("applicant", "consultant",
                                                        "operator", "admin")),
                        db: Session = Depends(get_db)):
    """문서 doc_type 수동 (재)분류 — AI 오분류 교정 (설계 P1-#6).

    신청기업도 고칠 수 있어야 한다. AI가 없는 환경에서는 유형이 파일명으로만 정해지는데,
    올린 사람이 그걸 되돌리지 못하면 수기 진행이 성립하지 않는다(무엇을 낸 서류인지는
    올린 사람이 가장 잘 안다). 누가 무엇을 어떻게 바꿨는지는 그대로 기록된다.
    조직 경계는 _get_case 가 지킨다 — 남의 케이스 서류는 손대지 못한다."""
    if os.environ.get("GLHAC_EDITION") == "preassess":
        """문서 doc_type 수동 (재)분류 — AI 오분류 교정 (설계 P1-#6).

        신청기업도 고칠 수 있어야 한다. AI가 없는 환경에서는 유형이 파일명으로만 정해지는데,
        올린 사람이 그걸 되돌리지 못하면 수기 진행이 성립하지 않는다(무엇을 낸 서류인지는
        올린 사람이 가장 잘 안다). 누가 무엇을 어떻게 바꿨는지는 그대로 기록된다.
        조직 경계는 _get_case 가 지킨다 — 남의 케이스 서류는 손대지 못한다."""
        d = db.get(models.DocumentAsset, document_id)
        if not d:
            raise HTTPException(404, {"code": "DOC_NOT_FOUND"})
        c = _m._get_case(db, d.case_id, user)
        prev = d.doc_type
        d.doc_type = body.doc_type
        sm.record_event(db, c, c.status, c.status, "documents.reclassify", user["role"], user["uid"],
                        {"document_id": document_id, "from": prev, "to": body.doc_type})
        db.commit()
        return {"document_id": document_id, "doc_type": d.doc_type}
    else:
        """문서 doc_type 수동 (재)분류 — AI 오분류 교정 (설계 P1-#6).

        신청기업도 고칠 수 있어야 한다. AI가 없는 환경에서는 유형이 파일명으로만 정해지는데,
        올린 사람이 그걸 되돌리지 못하면 수기 진행이 성립하지 않는다(무엇을 낸 서류인지는
        올린 사람이 가장 잘 안다). 누가 무엇을 어떻게 바꿨는지는 그대로 기록된다.
        조직 경계는 _get_case 가 지킨다 — 남의 케이스 서류는 손대지 못한다."""
        d = db.get(models.DocumentAsset, document_id)
        if not d:
            raise HTTPException(404, {"code": "DOC_NOT_FOUND"})
        c = _m._get_case(db, d.case_id, user)
        sm.lock_scope(db, c)
        d = db.get(models.DocumentAsset, document_id, populate_existing=True, with_for_update=True)
        if d is None:
            raise HTTPException(404, {"code": "DOC_NOT_FOUND"})
        prev = d.doc_type
        if prev != body.doc_type:
            d.doc_type = body.doc_type
            d.review_status, d.review_note = "pending", None
            sm.record_event(db, c, c.status, c.status, "documents.reclassify", user["role"], user["uid"],
                            {"document_id": document_id, "from": prev, "to": body.doc_type})
        db.commit()
        return {"document_id": document_id, "doc_type": d.doc_type}




_EXPORTED = [
    k for k in list(globals())
    if k not in _PRE_KEYS and not k.startswith("__") and k not in ("_EXPORTED",)
]


def _export_to_main():
    g = globals()
    for k in _EXPORTED:
        if k not in _m.__dict__:
            _m.__dict__[k] = g[k]
