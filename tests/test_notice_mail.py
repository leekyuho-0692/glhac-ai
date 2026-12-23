"""본 운영 알림 디자인·결과 스냅샷·발송 실패 및 전용판 회귀 검사."""
from copy import deepcopy
from datetime import datetime, timezone
from email import message_from_string, policy
from html import escape
from pathlib import Path
import smtplib
import subprocess
from types import SimpleNamespace

import fitz
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app import domain_dict, intake, main as m, models, notice_mail as mail, notify, staff_change_notify as staff
from app.db import SessionLocal
from app.routers import governance_sign as governance, preassess_edition as pe


@pytest.fixture(autouse=True)
def production(monkeypatch):
    monkeypatch.delenv("GLHAC_EDITION", raising=False)
    monkeypatch.delenv("GLHAC_TWO_PERSON", raising=False)
    monkeypatch.setenv("GLHAC_APP_URL", "https://glhac.co.kr")


@pytest.fixture
def smtp(monkeypatch):
    sent = []

    class SMTP:
        def __init__(self, *args, **kwargs): pass
        def starttls(self): pass
        def login(self, *args): pass
        def sendmail(self, sender, recipients, message):
            sent.append(message_from_string(message, policy=policy.default))
        def quit(self): pass

    monkeypatch.setattr(smtplib, "SMTP", SMTP)
    monkeypatch.setenv("GLHAC_SMTP_HOST", "smtp.example.test")
    monkeypatch.setenv("GLHAC_SMTP_FROM", "sender@example.test")
    monkeypatch.setenv("GLHAC_SMTP_SSL", "0")
    return sent


@pytest.fixture
def db(tmp_path):
    engine = create_engine("sqlite:///" + str(tmp_path / "notices.db"))
    models.Base.metadata.create_all(engine)
    with sessionmaker(bind=engine)() as session:
        session.add(models.CaseApplication(case_id="case12345678", org_id="org", company_name="원래 업체",
                    email="client@example.test", notify_consent=True, profile_ext={"lang": "ko"}))
        session.commit()
        yield session
    engine.dispose()


def notice(event="staff.changes", lang="ko", verdict="ready"):
    params = {"company": '업체 <img src=x> & "이름"', "case_id": "case12345678", "count": 1,
              "reviewed_at": "2026-12-23T16:00:00+00:00", "document_no": "PA-20261224-010000-case1234",
              "verdict": verdict, "note": "종합 <script>bad</script>\n둘째 줄",
              "sections": {"documents": {"ok": True, "note": "서류 확인"},
                           "materials": {"ok": False, "note": "재료 <b>보완</b>\n원산지"},
                           "process": {"ok": None, "note": "공정 확인 필요"}},
              "fallback": True, "staff_only": True, "url": "https://glhac.co.kr/ui/v4/",
              "documents": [{"filename": '<img src=x>.pdf', "uploaded_at": "2026-12-23T00:00:00Z",
                             "reasons": [{"code": "ENCRYPTED", "params": {}},
                                         {"code": "TRUNCATED", "params": {"limits": []}}]},
                            {"filename": "truncated-only.pdf", "uploaded_at": "2026-12-23T00:00:00Z",
                             "reasons": [{"code": "TRUNCATED", "params": {"limits": []}}]}]}
    n = SimpleNamespace(event_type=event, title='제목 <x>\n두 줄', body='첫 줄 <b>값</b> & "이름"\n둘째 줄',
                        case_id="case12345678", created_at=datetime(2026, 12, 23),
                        channels=["email"], payload={"key": event, "lang": lang, "params": params})
    if event == "problem.documents":
        n.title, n.body = m.notify_text(n, lang)
        n.body += "\n원문에만 있는 안내 <추가>"
    if event == "preassess.result":
        n.title, n.body = m.notify_text(n, lang)
    return n


def send(n, smtp):
    original = notify.message_text(n)
    markup, attachments = mail.render_mail(n)
    assert notify.dispatch(n, {"email": "client@example.test"}, html=markup, attachments=attachments) == [
        {"channel": "email", "ok": True}]
    msg = smtp[-1]
    assert msg.get_body(preferencelist=("plain",)).get_content() == original
    assert msg.get_body(preferencelist=("html",)).get_content() == markup
    assert "\n" not in str(msg["Subject"]) and "\r" not in str(msg["Subject"])
    return markup, attachments, msg


@pytest.mark.parametrize("lang", ["ko", "en", "id"])
@pytest.mark.parametrize("event", ["problem.documents", "staff.changes"])
def test_notice_structure_and_escaping(event, lang, smtp):
    n = notice(event, lang)
    markup, attachments, msg = send(n, smtp)
    assert msg.get_content_type() == "multipart/alternative"
    assert attachments == []
    assert '<html lang="' + lang + '"' in markup
    assert "GL-HAC" in markup and "case12345678" in markup and "KST" in markup
    assert escape(n.payload["params"]["company"]) in markup
    assert '<a href="https://glhac.co.kr/ui/v4/" style=' in markup
    assert '<td bgcolor="#153b5b" style="padding:12px 18px;' in markup
    assert 'color:#ffffff;text-decoration:underline;font-weight:700;' in markup
    assert markup.count(mail.COPY[lang]["portal"]) == 1
    assert mail.COPY[lang]["automated"] in markup
    assert "<img" not in markup and "<b>값</b>" not in markup
    if event == "problem.documents":
        assert "truncated-only.pdf" not in markup
        assert markup.count(escape(m._problem_document_explanation({"code": "ENCRYPTED", "params": {}}, lang))) == 1
        assert markup.count(escape(m.PROBLEM_DOC_COPY[lang]["fallback"])) == 1
        assert "2026-12-23 09:00:00 KST" in markup
        assert "2026-12-23T00:00:00Z" not in markup
        assert "2026-12-23T00:00:00Z" in n.body
        assert escape("원문에만 있는 안내 <추가>") in markup
        assert '>' + mail.COPY[lang]["body"] + '</h2>' not in markup
    else:
        assert escape(n.body).replace("\n", "<br>") in markup


@pytest.mark.parametrize("lang", ["ko", "en", "id"])
@pytest.mark.parametrize("verdict", ["ready", "supplement", "reject"])
def test_result_pdf_and_mime(lang, verdict, smtp):
    n = notice("preassess.result", lang, verdict)
    markup, attachments, msg = send(n, smtp)
    assert msg.get_content_type() == "multipart/mixed"
    assert "<script>" not in markup and "&lt;script&gt;" in markup
    assert "2026-12-24 01:00:00 KST" in markup
    assert '>' + mail.COPY[lang]["body"] + '</h2>' not in markup
    assert markup.count("종합 &lt;script&gt;bad&lt;/script&gt;") == 1
    assert markup.count(mail.COPY[lang]["disclaimer"]) == 1
    assert '<th scope="col"' in markup and 'width:55%' in markup
    assert "재료 &lt;b&gt;보완&lt;/b&gt; / 원산지" in markup
    assert mail.COPY[lang]["document_no"] + ": PA-20261224-010000-case1234</p>" in markup
    [attachment] = msg.iter_attachments()
    assert attachment.get_filename() == "PA-20261224-010000-case1234.pdf"
    assert attachment.get_content_type() == "application/pdf"
    assert attachment.get_payload(decode=True) == attachments[0]["data"]
    with fitz.open(stream=attachments[0]["data"], filetype="pdf") as document:
        # PDF 폰트의 fi 합자를 원래 문자로 풀어 본문 전체를 비교한다.
        text = " ".join(page.get_text(flags=fitz.TEXTFLAGS_TEXT & ~fitz.TEXT_PRESERVE_LIGATURES) for page in document)
        compact = "".join(text.split())
        for value in (mail.COPY[lang][verdict], mail.COPY[lang]["disclaimer"], mail.COPY[lang]["next_" + verdict],
                      "서류 확인", "재료 <b>보완</b>", "공정 확인 필요", "종합 <script>bad</script>",
                      "PA-20261224-010000-case1234", *(mail.COPY[lang][k] for k in ("documents", "materials", "process"))):
            assert "".join(value.split()) in compact
        assert "DRAFT" not in text and "초안" not in text
        assert len(document) == 1
        assert mail.COPY[lang]["portal"] not in text
        assert all(not page.get_links() for page in document)
        assert abs(document[0].rect.width - fitz.paper_rect("a4").width) < 1
        assert abs(document[0].rect.height - fitz.paper_rect("a4").height) < 1
    assert mail.render_mail(deepcopy(n))[1][0]["data"] == attachments[0]["data"]


@pytest.mark.parametrize("sections", [None, [], "잘못된 형식", {},
    {"documents": None, "materials": [], "process": "ok"},
    {"documents": {"ok": "true"}, "materials": {"ok": 1}, "process": {"ok": {}, "note": []}}])
def test_missing_sections_never_mean_ok(sections, monkeypatch):
    n = notice("preassess.result")
    n.payload["params"]["sections"] = sections
    monkeypatch.setattr(mail, "render_pdf", lambda *args, **kwargs: b"pdf")
    markup, _ = mail.render_mail(n)
    assert "적합" not in markup
    assert "구역별 결과" not in markup


def test_language_default_and_unsafe_url(monkeypatch):
    n = notice()
    n.payload.pop("lang")
    monkeypatch.setenv("GLHAC_APP_URL", "javascript:alert(1)")
    markup, _ = mail.render_mail(n)
    assert '<html lang="ko"' in markup and "javascript:" not in markup


def review(db, verdict="supplement"):
    case = db.get(models.CaseApplication, "case12345678")
    governance._do_preassess_review(db, case, {"role": "auditor", "uid": "auditor"}, {
        "verdict": verdict, "sections": {"documents": {"ok": True, "note": "당시 문서 의견"}}, "note": "당시 의견"})
    return db.query(models.Notification).filter_by(role="client", case_id=case.case_id).one()


def test_review_document_numbers_use_kst_seconds_on_same_day(db, monkeypatch):
    times = [datetime(2026, 12, 23, 15, 0, second, tzinfo=timezone.utc) for second in (1, 2)]
    clock = iter(times)

    class ReviewClock(datetime):
        @classmethod
        def now(cls, tz=None):
            return next(clock).astimezone(tz)

    monkeypatch.setattr(governance, "datetime", ReviewClock)
    first = review(db)
    snapshot = deepcopy(first.payload)
    case = db.get(models.CaseApplication, first.case_id)
    governance._do_preassess_review(db, case, {"role": "auditor", "uid": "auditor"},
                                   {"verdict": "supplement", "note": "같은 날 재판정"})
    notices = db.query(models.Notification).filter_by(role="client", case_id=case.case_id).all()
    assert len(notices) == 2
    recorded = {n.payload["params"]["reviewed_at"]: n.payload["params"]["document_no"] for n in notices}
    assert recorded == {times[0].isoformat(): "PA-20261224-000001-case1234",
                        times[1].isoformat(): "PA-20261224-000002-case1234"}
    assert first.payload == snapshot


@pytest.mark.parametrize("lang", ["ko", "en", "id"])
@pytest.mark.parametrize("company_params", [{}, {"company": None}, {"company": ""}, {"company": "기존 업체"}])
def test_result_plain_text_company_fallback(lang, company_params):
    n = notice("preassess.result", lang)
    n.payload["params"].pop("company")
    n.payload["params"].update(company_params)
    snapshot = deepcopy(n.payload)
    _, body = m.notify_text(n, lang)
    expected = company_params.get("company") or mail.COPY[lang]["missing"]
    assert expected in body.splitlines()[0]
    assert "None" not in body
    assert n.payload == snapshot


@pytest.mark.parametrize("verdict", ["ready", "supplement", "reject"])
def test_review_snapshot_retry_and_no_duplicate(db, smtp, monkeypatch, verdict):
    n = review(db, verdict)
    assert n.channels == ["inapp", "email"]
    assert n.event_type == ("preassess.reject" if verdict == "reject" else "preassess.result")
    snapshot = deepcopy(n.payload)
    assert snapshot["params"]["verdict"] == verdict
    assert snapshot["params"]["document_no"].startswith("PA-")
    assert snapshot["params"]["document_no"].endswith("-case1234")
    consultant = db.query(models.Notification).filter_by(role="consultant").all()
    if verdict == "reject":
        assert len(consultant) == 1 and consultant[0].channels == ["inapp"]
        assert consultant[0].payload is None and consultant[0].body == "사유: 당시 의견"
    else:
        assert consultant == []
    original_send = notify.PROVIDERS["email"]
    attempts = []

    def flaky(contacts, text, notification, **kwargs):
        attempts.append(kwargs["attachments"][0]["data"])
        if len(attempts) == 1:
            return {"channel": "email", "ok": False, "reason": "smtp_tls_failed"}
        return original_send(contacts, text, notification, **kwargs)

    monkeypatch.setitem(notify.PROVIDERS, "email", flaky)
    m.drain_notifications(db)
    assert n.channel_status["email"]["status"] == "failed" and n.retry_pending
    db.get(models.CaseApplication, n.case_id).company_name = "나중 업체"
    db.commit()
    m.drain_notifications(db)
    assert attempts[0] == attempts[1] and n.payload == snapshot
    assert n.channel_status["email"]["attempts"] == 2 and n.status == "sent"
    assert "나중 업체" not in smtp[0].get_body(preferencelist=("html",)).get_content()
    m.drain_notifications(db)
    assert len(attempts) == 2


def test_no_consent_skips_render_and_delivery(db, smtp, monkeypatch):
    n = review(db)
    db.get(models.CaseApplication, n.case_id).notify_consent = False
    db.commit()
    monkeypatch.setattr(mail, "render_mail", lambda *a, **kw: pytest.fail("동의 없는 렌더링"))
    m.drain_notifications(db)
    assert smtp == []
    assert n.channel_status["email"]["reason"] == "consent_skipped"
    assert n.channel_status["inapp"]["status"] == "sent"


@pytest.mark.parametrize("failure", ["html", "pdf"])
def test_render_failure_fallback(db, smtp, monkeypatch, caplog, failure):
    n = review(db)

    def fail(*args, **kwargs):
        raise RuntimeError("비공개본문 private@example.test")

    monkeypatch.setattr(mail, "render_mail" if failure == "html" else "render_pdf", fail)
    m.drain_notifications(db)
    assert n.status == "sent"
    [msg] = smtp
    if failure == "html":
        assert msg.get_content_type() == "text/plain" and msg.get_content() == notify.message_text(n)
    else:
        markup = msg.get_body(preferencelist=("html",)).get_content()
        assert msg.get_content_type() == "multipart/alternative"
        assert "첨부" not in markup and list(msg.iter_attachments()) == []
    assert "생성 실패" in caplog.text and "private@example.test" not in caplog.text
    assert "비공개본문" not in caplog.text
    [row] = db.query(models.MailLog).all()
    assert row.body == notify.message_text(n) and row.status == "sent"


@pytest.mark.parametrize("mode", ["production", "fallback", "edition"])
def test_immediate_staff_mail(db, monkeypatch, mode):
    sent = []
    monkeypatch.setattr(staff.mail_delivery, "send", lambda *args: sent.append(args))
    monkeypatch.setattr(staff, "render", lambda *args: ("직원 변경", "이름 <b>값</b>\n다음 줄"))
    if mode == "edition":
        monkeypatch.setenv("GLHAC_EDITION", "preassess")
        monkeypatch.setattr(mail, "render_mail", lambda *args, **kw: pytest.fail("전용판 렌더링"))
    elif mode == "fallback":
        def fail(*args, **kwargs):
            raise ValueError("실패")
        monkeypatch.setattr(mail, "render_mail", fail)
    staff._send_immediate([{"case_id": "case12345678", "org_id": "org", "company": "업체",
        "recipients": [{"email": "staff@example.test", "user_id": "staff", "lang": "ko", "fallback": True}]}], db.get_bind())
    assert len(sent) == 1 and sent[0][2] == "이름 <b>값</b>\n다음 줄"
    if mode == "production":
        assert "<!doctype html>" in sent[0][3] and "&lt;b&gt;값&lt;/b&gt;<br>다음 줄" in sent[0][3]
    else:
        assert sent[0][3] == "<pre>이름 &lt;b&gt;값&lt;/b&gt;\n다음 줄</pre>"


@pytest.mark.parametrize("verdict", ["ready", "supplement", "reject"])
def test_edition_legacy_review_and_plain_mail(db, smtp, monkeypatch, verdict):
    monkeypatch.setenv("GLHAC_EDITION", "preassess")
    monkeypatch.setattr(mail, "render_mail", lambda *args, **kw: pytest.fail("전용판 렌더링"))
    case = db.get(models.CaseApplication, "case12345678")
    governance._do_preassess_review(db, case, {"role": "auditor", "uid": "auditor"},
                                   {"verdict": verdict, "note": "사유"})
    notices = db.query(models.Notification).all()
    assert len(notices) == (2 if verdict == "reject" else 0)
    assert all(n.channels == ["inapp"] and n.payload is None for n in notices)
    n = m._notify(db, case, "staff.changes", "제목", "본문", channels=["email"], role="client")
    # 직원 이벤트 전용 연락처를 사용하는 대신 일반 알림으로 기존 SMTP 경로를 확인한다.
    n.event_type = "legacy.notice"
    db.commit()
    m.drain_notifications(db)
    assert len(smtp) == 1 and smtp[0].get_content_type() == "text/plain"
    assert smtp[0].get_content() == notify.message_text(n)


def test_edition_finalize_does_not_queue_production_result(db, monkeypatch):
    monkeypatch.setenv("GLHAC_EDITION", "preassess")
    called = []
    monkeypatch.setattr(pe, "validate_finalization", lambda *args: called.append("validate"))
    monkeypatch.setattr(pe, "record_finalization", lambda *args: called.append("record"))
    governance._do_preassess_review(db, db.get(models.CaseApplication, "case12345678"),
        {"role": "auditor", "uid": "auditor"}, {"verdict": "ready", "pe_draft_id": "draft"})
    assert called == ["validate", "record"]
    assert db.query(models.Notification).count() == 0


def test_two_person_only_creates_result_on_confirmation():
    with TestClient(m.app) as client:
        def login(name, password):
            response = client.post("/auth/login", json={"username": name, "password": password})
            assert response.status_code == 200
            return {"Authorization": "Bearer " + response.json()["token"]}
        admin, maker, checker = login("admin", "admin"), login("auditor1", "pw"), login("auditor2", "pw")
        response = client.post("/cases", headers=admin, json={"org_id": "org_demo", "company_name": "2인 확인"})
        assert response.status_code == 200
        cid = response.json()["case_id"]
        assert client.post(f"/cases/{cid}/auditors", headers=admin, json={"username": "auditor2"}).status_code == 200
        response = client.post(f"/cases/{cid}/preassess/review", headers=maker,
                               json={"verdict": "supplement", "sections": {}, "note": "보완"})
        assert response.status_code == 200 and response.json()["pending"]
        aid = response.json()["approval_id"]
        with SessionLocal() as session:
            assert session.query(models.Notification).filter_by(case_id=cid, role="client").count() == 0
        assert client.post(f"/approvals/{aid}/approve", headers=checker, json={}).status_code == 200
        assert client.post(f"/approvals/{aid}/approve", headers=checker, json={}).status_code == 409
        with SessionLocal() as session:
            [n] = session.query(models.Notification).filter_by(case_id=cid, role="client").all()
            assert n.channels == ["inapp", "email"] and n.payload["params"]["verdict"] == "supplement"


def test_other_provider_signature_unchanged(monkeypatch):
    calls = []
    def sms(contacts, text, notification):
        calls.append((contacts, text, notification))
        return {"channel": "sms", "ok": True}
    monkeypatch.setitem(notify.PROVIDERS, "sms", sms)
    n = notice()
    assert notify.dispatch(n, {}, ["sms"], html="<p>메일</p>", attachments=[]) == [{"channel": "sms", "ok": True}]
    assert calls == [({}, notify.message_text(n), n)]


def test_tls_failure_never_logs_in_or_sends_html(smtp, monkeypatch):
    calls = []
    class SMTP:
        def __init__(self, *args, **kwargs): pass
        def starttls(self): raise RuntimeError("TLS 실패")
        def close(self): calls.append("close")
        def login(self, *args): pytest.fail("평문 로그인")
        def sendmail(self, *args): pytest.fail("평문 발송")
    monkeypatch.setattr(smtplib, "SMTP", SMTP)
    monkeypatch.setenv("GLHAC_SMTP_USER", "user")
    monkeypatch.setenv("GLHAC_SMTP_PASS", "password")
    n = notice()
    markup, _ = mail.render_mail(n)
    assert notify.dispatch(n, {"email": "client@example.test"}, html=markup) == [
        {"channel": "email", "ok": False, "reason": "smtp_tls_failed"}]
    assert calls == ["close"] and smtp == []


def test_review_and_notification_rollback_together(db, monkeypatch):
    def fail():
        db.flush()
        raise RuntimeError("커밋 실패")
    monkeypatch.setattr(db, "commit", fail)
    with pytest.raises(RuntimeError, match="커밋 실패"):
        review(db)
    db.rollback()
    assert db.query(models.Notification).count() == 0
    assert db.query(models.WorkflowEvent).filter_by(action="preassess.review").count() == 0


@pytest.mark.parametrize("documents", [None, [], {}, "서류", [None], ["파일"], [{}],
    [{"filename": "파일", "uploaded_at": "2026-12-23", "reasons": [None]}],
    [{"filename": "파일", "uploaded_at": "2026-12-23", "reasons": [{"code": "UNKNOWN"}]}]])
def test_bad_problem_documents_keep_whole_body(documents):
    n = notice("problem.documents")
    n.payload["params"]["documents"] = documents
    markup, attachments = mail.render_mail(n)
    assert escape(n.body).replace("\n", "<br>") in markup
    assert attachments == []


@pytest.mark.parametrize("lang", ["ko", "en", "id"])
@pytest.mark.parametrize("staff_only", [False, True])
def test_problem_guidance_order_and_no_duplicate(lang, staff_only):
    n = notice("problem.documents", lang)
    params = n.payload["params"]
    params["staff_only"] = staff_only
    n.title, n.body = m.notify_text(n, lang)
    markup, _ = mail.render_mail(n)
    copy = m.PROBLEM_DOC_COPY[lang]
    guidance = ({"ko": "담당자 확인", "en": "Reviewer check", "id": "Pemeriksaan petugas"}[lang]
                if staff_only else copy["link"].format(**params))
    assert markup.count(escape(guidance)) == 1
    assert markup.index(escape(copy["fallback"])) < markup.index(escape(params["documents"][0]["filename"]))
    assert markup.index(escape(params["documents"][0]["filename"])) < markup.index(escape(guidance))


@pytest.mark.parametrize("ok", [True, False, None])
@pytest.mark.parametrize("note", ["", " \n\t", None])
def test_uniform_sections_are_hidden(ok, note):
    n = notice("preassess.result")
    n.payload["params"]["sections"] = {k: {"ok": ok, "note": note} for k in ("documents", "materials", "process")}
    markup = mail.render_html(n)
    assert "구역별 결과" not in markup
    assert "<th " not in markup


@pytest.mark.parametrize("with_note", [False, True])
def test_real_section_details_use_one_table(with_note):
    n = notice("preassess.result", verdict="supplement")
    n.payload["params"]["sections"] = {
        "documents": {"ok": False, "note": "첫 의견\r\n둘째 의견" if with_note else ""},
        "materials": {"ok": False}, "process": {"ok": False} if with_note else {}}
    markup = mail.render_html(n)
    assert markup.count("<thead>") == 1 and markup.count("<th ") == 3
    assert "구역별 결과" in markup
    assert 'background-color:#fff1dc;color:#7c3600;' in markup
    if with_note:
        assert "첫 의견 / 둘째 의견" in markup
    else:
        assert 'background-color:#edf2f7;color:#334155;' in markup
        assert "기록 없음</span></td><td" in markup
    assert '>—</td>' in markup


@pytest.mark.parametrize("lang", ["ko", "en", "id"])
@pytest.mark.parametrize("note", [None, "", " \n "])
def test_empty_overall_comment_is_omitted(lang, note):
    n = notice("preassess.result", lang, "supplement")
    n.payload["params"].update(note=note, sections={})
    n.title, n.body = m.notify_text(n, lang)
    markup, attachments = mail.render_mail(n)
    assert mail.COPY[lang]["opinion"] not in markup
    assert mail.COPY[lang]["opinion"] + ":" not in n.body
    assert mail.COPY[lang]["next_supplement"] in markup
    assert mail.COPY[lang]["section_results"] not in markup
    with fitz.open(stream=attachments[0]["data"], filetype="pdf") as document:
        assert len(document) == 1


def workflow(db, action, at, payload):
    case = db.get(models.CaseApplication, "case12345678")
    event = m.sm.record_event(db, case, case.status, case.status, action, "auditor", "auditor", payload)
    event.created_at = at
    db.commit()
    return event


@pytest.mark.parametrize("note", [None, 42, False, [], {}, "", " 의견\n보존 "])
def test_request_items_keep_documents_with_invalid_notes(db, note):
    items = [{"doc_type": "process_flow", "note": note}, {"doc_type": "직접 입력한 서류"},
             None, [], {}, {"doc_type": None}, {"doc_type": ""}, {"doc_type": " \n\t"},
             {"doc_type": 42}, {"doc_type": ["서류"]}, {"doc_type": {"이름": "서류"}}]
    original = deepcopy(items)
    expected = [{"doc_type": "process_flow", "note": note if isinstance(note, str) else ""},
                {"doc_type": "직접 입력한 서류", "note": ""}]
    assert mail.request_items(items) == expected
    assert items == original
    workflow(db, "preassess.doc_request", datetime(2026, 12, 1), {"items": items})
    n = review(db)
    assert n.payload["params"]["doc_request"] == {"items": expected, "message": ""}
    markup = mail.render_html(n)
    assert intake.DOC_KO["process_flow"] in markup
    assert "직접 입력한 서류" in markup


@pytest.mark.parametrize("lang", ["ko", "en", "id"])
@pytest.mark.parametrize("for_pdf", [False, True])
def test_requested_document_labels_follow_language_and_keep_unknown(lang, for_pdf):
    n = notice("preassess.result", lang, "supplement")
    unknown = "직접 입력한 <서류> & 원문"
    n.payload["params"]["doc_request"] = {"items": [
        {"doc_type": "process_flow"}, {"doc_type": unknown}], "message": ""}
    snapshot = deepcopy(n.payload)
    markup = mail.render_html(n, for_pdf=for_pdf)
    label = domain_dict.doc_labels(lang)["process_flow"]
    assert escape(label) in markup
    assert escape(unknown) in markup
    assert unknown not in markup
    if lang != "ko":
        assert label != intake.DOC_KO["process_flow"]
        assert intake.DOC_KO["process_flow"] not in markup
    assert n.payload == snapshot


@pytest.mark.parametrize("resubmit_day,expected", [(None, True), (1, True), (2, False), (3, False)])
def test_unresolved_request_snapshot_and_resubmit_boundary(db, resubmit_day, expected):
    workflow(db, "preassess.doc_request", datetime(2026, 12, 1),
             {"items": [{"doc_type": "오래된 서류", "note": "이전 요청"}], "message": "이전 안내"})
    request = {"items": [{"doc_type": "process_flow", "note": "흐름도 <원본>\n서명 포함"},
                          {"doc_type": "직접 입력한 서류", "note": ""}, None, [], {},
                          {"doc_type": ["잘못됨"]}, {"doc_type": " "},
                          {"doc_type": ["잘못된 의견"], "note": []}], "message": "요청 메시지 <추가>\n둘째 줄"}
    workflow(db, "preassess.doc_request", datetime(2026, 12, 2), request)
    if resubmit_day:
        workflow(db, "preassess.resubmit", datetime(2026, 12, resubmit_day), {})
    n = review(db)
    params = n.payload["params"]
    assert ("doc_request" in params) is expected
    markup, attachments = mail.render_mail(n)
    with fitz.open(stream=attachments[0]["data"], filetype="pdf") as document:
        pdf_text = "".join("".join(page.get_text().split()) for page in document)
        assert len(document) == 1
        assert ("요청서류" in pdf_text) is expected
        if expected:
            assert "흐름도<원본>" in pdf_text and "요청메시지<추가>" in pdf_text
    if expected:
        assert params["doc_request"] == {"items": request["items"][:2], "message": request["message"]}
        assert intake.DOC_KO["process_flow"] in markup and "직접 입력한 서류" in markup
        assert "흐름도 &lt;원본&gt; / 서명 포함" in markup
        assert "요청 메시지 &lt;추가&gt;<br>둘째 줄" in markup
        assert "오래된 서류" not in markup and "잘못된 의견" not in markup
    else:
        assert "요청 서류" not in markup and "요청 메시지" not in markup


def test_request_snapshot_retry_ignores_later_changes(db, smtp, monkeypatch):
    event = workflow(db, "preassess.doc_request", datetime(2026, 12, 1),
                     {"items": [{"doc_type": "process_flow", "note": "처음 요청"}], "message": "처음 안내"})
    n = review(db)
    snapshot = deepcopy(n.payload)
    attempts = []
    original_send = notify.PROVIDERS["email"]

    def flaky(contacts, text, notification, **kwargs):
        attempts.append((kwargs["html"].encode(), kwargs["attachments"][0]["data"]))
        if len(attempts) == 1:
            return {"channel": "email", "ok": False, "reason": "smtp_tls_failed"}
        return original_send(contacts, text, notification, **kwargs)

    monkeypatch.setitem(notify.PROVIDERS, "email", flaky)
    m.drain_notifications(db)
    event.payload = {"items": [], "message": "변경 안내"}
    workflow(db, "preassess.resubmit", datetime(2026, 12, 3), {})
    workflow(db, "preassess.doc_request", datetime(2026, 12, 4),
             {"items": [{"doc_type": "다른 서류"}], "message": "나중 안내"})
    m.drain_notifications(db)
    assert n.status == "sent" and n.payload == snapshot
    assert len(attempts) == 2 and attempts[0] == attempts[1]
    assert "처음 요청" in attempts[1][0].decode() and "나중 안내" not in attempts[1][0].decode()


@pytest.mark.parametrize("doc_request", [None, [], {}, {"items": [None, {}], "message": None}])
def test_empty_request_has_no_section(doc_request):
    n = notice("preassess.result", verdict="supplement")
    n.payload["params"]["doc_request"] = doc_request
    assert "요청 서류" not in mail.render_html(n)


@pytest.mark.parametrize("verdict", ["ready", "reject"])
def test_requested_documents_only_shown_for_supplement(verdict):
    n = notice("preassess.result", verdict=verdict)
    n.payload["params"]["doc_request"] = {"items": [{"doc_type": "process_flow"}], "message": "과거 요청"}
    assert "요청 서류" not in mail.render_html(n)


def test_pdf_uses_separate_markup_and_failure_preserves_html(monkeypatch):
    n = notice("preassess.result")
    expected = mail.render_html(n)

    def fail(markup, **kwargs):
        assert "포털에서 확인" not in markup and "<a " not in markup
        assert kwargs["draft"] is False
        raise RuntimeError("PDF 실패")

    monkeypatch.setattr(mail, "render_pdf", fail)
    assert mail.render_mail(n) == (expected, [])


@pytest.mark.parametrize("url", ["javascript:alert(1)", "https://user:pass@example.test", "https://example.test/\nwrong"])
def test_problem_links_pass_portal_url(url, monkeypatch):
    n = notice("problem.documents")
    n.payload["params"]["url"] = url
    n.title, n.body = m.notify_text(n)
    monkeypatch.setenv("GLHAC_APP_URL", url)
    markup = mail.render_html(n)
    assert "<a " not in markup and url not in markup


def test_v4_result_mail_guidance_and_payloads():
    # 실제 화면 함수와 번역 사전을 실행해 공용 창·불가 버튼·완료 토스트를 확인한다.
    script = r'''
const assert=require('node:assert/strict'),fs=require('node:fs');
const {harness,between,root}=require('./tests/fixtures/uiv4_frontend.cjs');
(async()=>{
  for(const lang of ['ko','en','id']){
    const {c,dom,notices}=harness(lang),sent=[],buttons=[];
    const foot={querySelector:()=>null,appendChild:b=>buttons.push(b)};
    const modal={querySelector:()=>foot};
    let html='';
    c.openModal=(title,body)=>{html=body;dom['pr-note']={value:'고객 메모',closest:()=>modal};};
    c.closeModal=()=>{}; c.loadPre=c.loadAud=async()=>{};c.RS.pre={};
    c.document.createElement=()=>({setAttribute(){}});c.setTimeout=f=>f();
    c.apiFetch=async(url,opts)=>{sent.push(JSON.parse(opts.body));return {ok:true,json:async()=>({})};};
    c.run(between('App.preReview = async function','App.preDocReq = function'));
    const polish=fs.readFileSync(root+'/js/polish.js','utf8');
    c.run(polish.slice(polish.indexOf('var PL_origPreReview'),polish.indexOf('/* C.')));
    await c.App.preReview('case','supplement');
    const hint=c.run("t('preassess.result_mail_note')");
    assert.ok(html.includes(hint));assert.ok(html.indexOf(hint)<html.indexOf('<textarea'));
    assert.equal(html.split(hint).length-1,1);
    if(lang==='ko')assert.equal(hint,'기록하면 수신에 동의한 고객에게 결과 메일이 발송되며, 아래 메모도 함께 전달됩니다.');
    else assert.doesNotMatch(hint,/[가-힣]/);
    await c.App.preDoReview('case','supplement');
    await buttons[0].onclick();
    for(const verdict of ['supplement','reject']){
      const payload=sent.find(x=>x.verdict===verdict);
      assert.equal(payload.note,'고객 메모');
      assert.deepEqual(payload.sections,{documents:{ok:false,note:''},materials:{ok:false,note:''},process:{ok:false,note:''}});
    }
    delete dom['pr-note'];
    await c.App.preDoReview('case','ready');
    assert.ok(notices.at(-1).endsWith(c.run("t('preassess.result_mail_sent')")));
    assert.deepEqual(sent.at(-1),{verdict:'ready',note:'',sections:{documents:{ok:true,note:''},materials:{ok:true,note:''},process:{ok:true,note:''}}});
  }
})().catch(e=>{console.error(e);process.exit(1)});
'''
    result = subprocess.run(["node", "-e", script], cwd=Path(__file__).resolve().parents[1],
                            capture_output=True, text=True, timeout=30)
    assert result.returncode == 0, result.stdout + result.stderr
