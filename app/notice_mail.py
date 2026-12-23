"""본 운영 알림의 HTML·PDF 표현. 저장된 알림만 읽고 DB에는 쓰지 않는다."""
from collections import Counter
from datetime import datetime, timedelta, timezone
from hashlib import sha256
from html import escape
import logging
import os

from .preassess_mail import _frame, _paragraph, _portal_url, _section, _summary, _table
from .preassess_reviewer_mail import render_pdf


log = logging.getLogger("glhac.notice_mail")
COPY = {
    "ko": {
        "case": "케이스 번호", "time": "시각", "company": "업체명", "body": "알림 내용",
        "portal": "포털에서 확인", "automated": "이 메일은 자동 발송되었습니다.",
        "summary": "판정 요약", "document_no": "문서번호", "documents": "문서",
        "materials": "재료", "process": "제조", "opinion": "종합 의견", "next": "다음 할 일",
        "missing": "기록 없음", "ok": "적합", "needs": "보완 필요",
        "section_results": "구역별 결과", "section": "구역", "status": "결과", "comment": "의견",
        "requested": "요청 서류", "doc_type": "서류", "request_note": "요청 사항",
        "ready": "다음 단계 진행 가능", "supplement": "보완 필요", "reject": "불가",
        "disclaimer": "사전심사 결과이며 최종 할랄 인증 결정이 아닙니다",
        "next_ready": "담당자와 다음 단계의 진행 절차를 확인해 주세요.",
        "next_supplement": "안내된 보완 사항을 확인하고 필요한 서류와 정보를 보완해 주세요.",
        "next_reject": "불가 사유를 확인하고 담당자와 보완 후 재신청 절차를 상의해 주세요.",
    },
    "en": {
        "case": "Case number", "time": "Time", "company": "Company", "body": "Notification",
        "portal": "Open portal", "automated": "This email was sent automatically.",
        "summary": "Assessment summary", "document_no": "Document number", "documents": "Documents",
        "materials": "Materials", "process": "Manufacturing", "opinion": "Overall comments", "next": "Next steps",
        "missing": "No record", "ok": "Satisfactory", "needs": "Supplement required",
        "section_results": "Section results", "section": "Section", "status": "Result", "comment": "Comments",
        "requested": "Requested documents", "doc_type": "Document", "request_note": "Request details",
        "ready": "Ready for the next stage", "supplement": "Supplement required", "reject": "Cannot proceed",
        "disclaimer": "This is a pre-assessment result, not a final halal certification decision.",
        "next_ready": "Confirm the next stage with your reviewer.",
        "next_supplement": "Review the requested corrections and provide the necessary documents and information.",
        "next_reject": "Review the reasons and discuss corrections and a new application with your reviewer.",
    },
    "id": {
        "case": "Nomor kasus", "time": "Waktu", "company": "Perusahaan", "body": "Pemberitahuan",
        "portal": "Buka portal", "automated": "Email ini dikirim secara otomatis.",
        "summary": "Ringkasan penilaian", "document_no": "Nomor dokumen", "documents": "Dokumen",
        "materials": "Bahan", "process": "Produksi", "opinion": "Catatan keseluruhan", "next": "Langkah berikutnya",
        "missing": "Tidak ada catatan", "ok": "Sesuai", "needs": "Perlu dilengkapi",
        "section_results": "Hasil per bagian", "section": "Bagian", "status": "Hasil", "comment": "Catatan",
        "requested": "Dokumen yang diminta", "doc_type": "Dokumen", "request_note": "Rincian permintaan",
        "ready": "Dapat melanjutkan ke tahap berikutnya", "supplement": "Perlu dilengkapi", "reject": "Tidak dapat dilanjutkan",
        "disclaimer": "Ini adalah hasil prapenilaian, bukan keputusan akhir sertifikasi halal.",
        "next_ready": "Konfirmasikan tahap berikutnya dengan petugas.",
        "next_supplement": "Periksa perbaikan yang diminta dan lengkapi dokumen serta informasi yang diperlukan.",
        "next_reject": "Periksa alasannya dan diskusikan perbaikan serta pengajuan ulang dengan petugas.",
    },
}


def _kst(value, missing):
    """저장된 UTC 시각을 KST로 표시하며, 현재 시각으로 대체하지 않는다."""
    try:
        dt = value if isinstance(value, datetime) else datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone(timedelta(hours=9))).strftime("%Y-%m-%d %H:%M:%S KST")
    except (TypeError, ValueError, OverflowError):
        return missing + " (KST)"


def _text(value):
    return value.strip() if isinstance(value, str) else ""


def _cell_note(value):
    # 공용 표는 줄바꿈을 접으므로 줄 사이의 구분을 글자로 보존한다.
    return " / ".join(_text(value).splitlines()) or "—"


def request_items(value):
    """유효한 서류명은 보존하고 문자열이 아닌 의견은 빈 문자열로 복사한다."""
    if not isinstance(value, list):
        return []
    return [{"doc_type": item["doc_type"], "note": item.get("note") if isinstance(item.get("note"), str) else ""}
            for item in value if isinstance(item, dict) and _text(item.get("doc_type"))]


def _content_row(content):
    return '<tr><td style="padding:12px 20px 20px;background-color:#ffffff;">' + content + '</td></tr>'


def _problem_sections(notification, params, lang, tr):
    from .main import PROBLEM_DOC_COPY, _problem_document_explanation, _problem_documents_body
    documents = params.get("documents")
    if not isinstance(documents, list) or not documents:
        return None
    copy = PROBLEM_DOC_COPY[lang]
    sections = [_content_row(_paragraph(copy["fallback"]))] if params.get("fallback") else []
    try:
        for document in documents:
            if (not isinstance(document, dict) or not isinstance(document.get("filename"), str)
                    or not isinstance(document.get("uploaded_at"), str)
                    or not isinstance(document.get("reasons"), list) or not document["reasons"]):
                return None
            reasons = document["reasons"]
            if any(not isinstance(r, dict) or not isinstance(r.get("code"), str)
                   or not isinstance(r.get("params", {}), dict) for r in reasons):
                return None
            reasons = [r for r in reasons if r["code"] != "TRUNCATED"]
            if not reasons:
                continue
            content = _paragraph(copy["uploaded"] + ": " + _kst(document["uploaded_at"], tr["missing"]))
            content += "<ul>" + "".join("<li>" + escape(_problem_document_explanation(r, lang)) + "</li>"
                                         for r in reasons) + "</ul>"
            sections.append(_section(document["filename"], content))
        # 구조화 구역으로 옮긴 줄만 제외하고 원문에만 있는 추가 안내는 보존한다.
        known = Counter(_problem_documents_body(params, lang).splitlines())
    except (KeyError, TypeError, ValueError, AttributeError):
        return None
    extra = []
    for line in (notification.body or "").splitlines():
        if known[line]:
            known[line] -= 1
        else:
            extra.append(line)
    if any(line.strip() for line in extra):
        sections.append(_content_row(_paragraph("\n".join(extra), preserve_lines=True)))
    url = _portal_url(params.get("url"))
    if params.get("staff_only"):
        guide = {"ko": "담당자 확인", "en": "Reviewer check", "id": "Pemeriksaan petugas"}[lang]
        guide += ": " + url if url else ""
    else:
        guide = copy["link"].format(case_id=params.get("case_id") or notification.case_id, url=url).rstrip(": ")
    sections.append(_content_row(_paragraph(guide)))
    return sections


def render_html(notification, *, company="", for_pdf=False):
    """같은 스냅샷으로 메일과 버튼 없는 PDF 본문을 조립한다."""
    payload = notification.payload if isinstance(notification.payload, dict) else {}
    params = payload.get("params") if isinstance(payload.get("params"), dict) else {}
    lang = payload.get("lang") if payload.get("lang") in COPY else "ko"
    tr = COPY[lang]
    title = notification.title or ""
    result = (notification.event_type in ("preassess.result", "preassess.reject")
              and payload.get("key") == "preassess.result")
    view = {
        "lang": lang, "agency": "GL-HAC", "tr": {},
        "case": tr["case"] + ": " + str(notification.case_id or tr["missing"]),
        "time": tr["time"] + ": " + _kst(params.get("reviewed_at") or getattr(notification, "created_at", None), tr["missing"]),
        "company": tr["company"] + ": " + str(params.get("company") or ("" if result else company) or tr["missing"]),
    }
    sections = []
    if result:
        verdict = params.get("verdict")
        label = tr.get(verdict, tr["missing"]) if isinstance(verdict, str) else tr["missing"]
        sections.append(_section(tr["summary"], _summary(label, tr["disclaimer"], [],
            tone="green" if verdict == "ready" else "orange") +
            _paragraph(tr["document_no"] + ": " + str(params.get("document_no") or tr["missing"]))))
        recorded = params.get("sections") if isinstance(params.get("sections"), dict) else {}
        rows, statuses, notes = [], [], []
        for key in ("documents", "materials", "process"):
            row = recorded.get(key)
            row = row if isinstance(row, dict) else {}
            ok = row.get("ok") if type(row.get("ok")) is bool else None
            status = tr["ok"] if ok is True else tr["needs"] if ok is False else tr["missing"]
            statuses.append(ok)
            notes.append(_text(row.get("note")))
            rows.append([tr[key], status, _cell_note(row.get("note")),
                         "green" if ok is True else "orange" if ok is False else "neutral"])
        if any(notes) or len(set(statuses)) > 1:
            sections.append(_section(tr["section_results"], _table(
                [tr["section"], tr["status"], tr["comment"]], rows, status_column=1,
                column_widths=("90pt", "112.5pt", "247.5pt") if for_pdf else ("20%", "25%", "55%"))))
        request = params.get("doc_request")
        if verdict == "supplement" and isinstance(request, dict):
            from . import domain_dict
            labels = domain_dict.doc_labels(lang)
            items = request_items(request.get("items"))
            message = _text(request.get("message"))
            content = _table([tr["doc_type"], tr["request_note"]], [
                [labels.get(item["doc_type"], item["doc_type"]), _cell_note(item["note"])] for item in items],
                column_widths=("157.5pt", "292.5pt") if for_pdf else ("35%", "65%")) if items else ""
            content += _paragraph(message, preserve_lines=True)
            if content:
                sections.append(_section(tr["requested"], content))
        note = _text(params.get("note"))
        if note:
            sections.append(_section(tr["opinion"], _paragraph(note, preserve_lines=True)))
        sections.append(_section(tr["next"], _paragraph(tr.get("next_" + str(verdict), tr["missing"]))))
    elif notification.event_type == "problem.documents":
        sections = _problem_sections(notification, params, lang, tr)
        if sections is None:
            sections = [_content_row(_paragraph(notification.body or "", preserve_lines=True))]
    else:
        sections.append(_section(tr["body"], _paragraph(notification.body or "", preserve_lines=True)))
    url = _portal_url(os.environ.get("GLHAC_APP_URL", "https://glhac.co.kr").rstrip("/") + "/ui/v4/")
    if url and not for_pdf:
        sections.append(_content_row(
            '<table role="presentation" cellpadding="0" cellspacing="0" style="margin:16px 0;border-collapse:collapse;"><tr>'
            '<td bgcolor="#153b5b" style="padding:12px 18px;background-color:#153b5b;border-radius:5px;">'
            '<a href="' + escape(url, quote=True) + '" style="display:inline-block;color:#ffffff;text-decoration:underline;font-weight:700;">'
            + escape(tr["portal"]) + '</a></td></tr></table>'))
    markup = _frame(view, sections, title=title, disclaimer="", automated=tr["automated"])
    if for_pdf:
        # 공용 메일 프레임은 유지하고 인쇄본의 구역·문단 여백만 줄인다.
        for source, target in (("padding:26px 20px", "padding:16px 20px"),
                               ("padding:22px 20px 4px", "padding:12px 20px 4px"),
                               ("margin:0 0 12px", "margin:0 0 8px"),
                               ("margin:10px 0", "margin:6px 0")):
            markup = markup.replace('style="' + source, 'style="' + target)
    return markup


def render_mail(notification, *, company=""):
    """(HTML, 첨부 목록)을 반환한다. PDF 실패는 HTML 발송을 막지 않는다."""
    markup = render_html(notification, company=company)
    payload = notification.payload if isinstance(notification.payload, dict) else {}
    attachments = []
    if (notification.event_type in ("preassess.result", "preassess.reject")
            and payload.get("key") == "preassess.result"):
        try:
            document_no = str(payload["params"]["document_no"])
            pdf_markup = render_html(notification, company=company, for_pdf=True)
            data = render_pdf(pdf_markup, title=notification.title or "", document_no=document_no,
                              digest=sha256(pdf_markup.encode("utf-8")).hexdigest(), draft=False)
            attachments.append({"filename": document_no + ".pdf", "data": data, "content_type": "application/pdf"})
        except Exception:
            log.warning("사전심사 결과 PDF 생성 실패: 첨부 없이 발송")
    return markup, attachments
