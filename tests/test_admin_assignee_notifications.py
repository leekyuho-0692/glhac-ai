"""Admin assignees and legacy notification recipients, rows, ordering and limits."""
from datetime import datetime, timedelta
import os

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, event
from sqlalchemy.orm import sessionmaker

from app import main as m, models


@pytest.fixture(params=[False, True], ids=["edition-off", "edition-on"])
def db(tmp_path, monkeypatch, request):
    monkeypatch.setenv("GLHAC_EDITION", "preassess" if request.param else "")
    monkeypatch.setenv("GLHAC_PROBLEM_DOC_NOTIFY_DELAY_S", "0")
    monkeypatch.setenv("GLHAC_APP_URL", "https://example.test")
    monkeypatch.delenv("GLHAC_WEBHOOK_URL", raising=False)
    monkeypatch.setattr(m, "_autoparse_inflight", set())
    monkeypatch.setattr(m, "_verify_inflight", set())
    engine = create_engine("sqlite:///" + str(tmp_path / "notifications.db"),
                           connect_args={"check_same_thread": False})
    models.Base.metadata.create_all(engine)
    with sessionmaker(bind=engine)() as session:
        for uid, role, org in (("auditor", "auditor", "staff"), ("peer", "auditor", "staff"),
                              ("admin", "admin", "admin-org"), ("aaa-admin", "admin", "staff"),
                              ("applicant", "applicant", "company"),
                              ("consultant", "consultant", "staff"),
                              ("operator", "operator", "staff"),
                              ("fatwa", "fatwa_liaison", "staff")):
            session.add(models.User(user_id=uid, username=uid, role=role, org_id=org,
                                    password_hash="unused", contact_email=uid + "@example.test"))
        session.add_all([
            models.Org(org_id="staff", name="Staff", profile_ext={"lang": "ko"}),
            models.Org(org_id="admin-org", name="Admin", profile_ext={"lang": "id"}),
            models.Org(org_id="company", name="Company", consultant_id="consultant"),
            models.Org(org_id="other", name="Other"),
            models.CaseApplication(case_id="case", org_id="company", company_name="Company",
                                   email="company@example.test", notify_consent=True),
            models.CaseApplication(case_id="other-case", org_id="other", company_name="Other"),
        ])
        session.commit()
        yield session
    engine.dispose()


def actor(db, uid):
    u = db.get(models.User, uid)
    return {"uid": uid, "role": u.role, "org_id": u.org_id}


def assign(db, uid):
    c = db.get(models.CaseApplication, "case")
    m.sm.record_event(db, c, c.status, c.status, "ops.auditor_assigned", "operator", "operator",
                      {"auditor_id": uid})
    db.commit()
    return c


def suspend(db, uid):
    db.add(models.WorkflowEvent(case_id="users:" + uid, action="user.status",
                                payload={"status": "suspended"}))
    db.commit()


def notice(db, index, **kw):
    data = dict(notification_id="n%04d" % index, org_id="company", case_id="case",
                role="applicant", event_type="regression", title="Notice %d" % index,
                created_at=datetime(2026, 11, 1) + timedelta(seconds=index),
                payload=None, channels=["inapp"], read=index % 3 == 0)
    data.update(kw)
    n = models.Notification(**data)
    db.add(n)
    return n


def notification_client(db, user):
    api = FastAPI()
    api.add_api_route("/notifications", m.list_notifications, methods=["GET"])
    api.add_api_route("/notifications/unread-count", m.unread_count, methods=["GET"])
    api.add_api_route("/notifications/{nid}/read", m.read_notification, methods=["POST"])
    api.dependency_overrides[m.get_db] = lambda: db
    api.dependency_overrides[m.auth.get_current_user] = lambda: user
    return TestClient(api)


@pytest.mark.parametrize("uid", ["auditor", "applicant", "consultant", "admin", "operator", "fatwa"])
@pytest.mark.parametrize("capped", [False, True])
def test_legacy_scope_list_order_and_unread_are_identical(db, uid, capped):
    """Frozen expected IDs cover every branch of _notif_scope and _my_notifs."""
    assign(db, "auditor")
    user = actor(db, uid)
    entries = [
        dict(org_id=user["org_id"], case_id=None, role=user["role"]),
        dict(org_id="other", case_id="other-case", role=user["role"]),
        dict(org_id="company", role=user["role"]),
        dict(org_id="other", case_id="other-case", role=user["role"], payload={"recipient_user_id": uid}),
        dict(org_id=user["org_id"], role=user["role"], payload={"recipient_user_id": "stranger"}),
        dict(org_id=user["org_id"], role=None),
        dict(org_id=user["org_id"], role=""),
        dict(org_id=user["org_id"], role="unrelated"),
        dict(org_id=user["org_id"], role=user["role"], payload={"auditor_id": "peer"}),
        dict(org_id=user["org_id"], role=user["role"], payload={"auditor_id": uid}),
        dict(org_id=user["org_id"], role=user["role"], payload=["legacy"]),
        dict(org_id=user["org_id"], role=user["role"], payload={"recipient_user_id": ""}),
    ]
    for i, fields in enumerate(entries):
        notice(db, i, **fields)
    if capped:
        for i in range(12, 112):
            notice(db, i, org_id=user["org_id"], role=user["role"])
    db.commit()
    scoped = list(range(12))
    if user["role"] not in m.CERTIFIER_ROLES:
        scoped.remove(1)
    expected = [i for i in scoped if i not in (4, 7) and not (uid == "auditor" and i == 8)]
    expected = list(reversed(expected))
    if capped:
        expected = list(range(111, 31, -1))
    # The legacy query and the paged iterator intentionally expose the same scope.
    scope = m._notif_scope(db, user, db.query(models.Notification))
    scope = scope.order_by(models.Notification.created_at.desc()).all() if hasattr(scope, "order_by") else list(scope)
    expected_scope = (list(range(111, 11, -1)) if capped else []) + list(reversed(scoped))
    assert [n.notification_id for n in scope] == ["n%04d" % i for i in expected_scope]
    assert [n.notification_id for n in m._my_notifs(db, user)] == ["n%04d" % i for i in expected]
    with notification_client(db, user) as client:
        rows = client.get("/notifications").json()
        assert [r["id"] for r in rows] == ["n%04d" % i for i in expected]
        assert [r["title"] for r in rows] == ["Notice %d" % i for i in expected]
        assert client.get("/notifications/unread-count").json() == {
            "count": sum(i % 3 != 0 for i in expected)}


@pytest.mark.parametrize("uid", ["admin", "auditor", "applicant"])
@pytest.mark.parametrize("blocker", ["role", "recipient", "both"])
def test_buried_personal_notifications_fill_pages_without_json(db, uid, blocker):
    user = actor(db, uid)
    for i in range(230):
        notice(db, i, org_id="other", case_id="other-case", role=user["role"],
               payload={"recipient_user_id": uid})
    for i in range(230, 530):
        notice(db, i, org_id=user["org_id"], role="other-role" if blocker == "role" or
               (blocker == "both" and i % 2) else user["role"],
               payload={"recipient_user_id": "someone-else"})
    db.commit()
    queries = []

    def check_sql(conn, cursor, statement, parameters, context, executemany):
        if statement.lstrip().upper().startswith("SELECT") and "FROM notification" in statement:
            assert "json_" not in statement.lower(), "must work without SQLite JSON1"
            assert "notification.role IS NULL" in statement
            assert "LIMIT" in statement and parameters[-2] == 200
            queries.append(parameters[-1])

    event.listen(db.bind, "before_cursor_execute", check_sql)
    try:
        with notification_client(db, user) as client:
            rows = client.get("/notifications").json()
            assert [n["id"] for n in rows] == ["n%04d" % i for i in range(229, 149, -1)]
            assert client.get("/notifications/unread-count").json() == {
                "count": sum(i % 3 != 0 for i in range(229, 149, -1))}
        if blocker == "recipient":
            assert 200 in queries
    finally:
        event.remove(db.bind, "before_cursor_execute", check_sql)


def test_legacy_auditor_id_filter_and_200_candidate_window_are_identical(db):
    for i in range(201):
        notice(db, i, org_id="staff", role="auditor", payload={"auditor_id": "peer" if i else "auditor"})
    db.commit()
    assert m._my_notifs(db, actor(db, "auditor")) == []


@pytest.mark.parametrize("uid", ["auditor", "admin", None])
def test_package_gap_rows_and_legacy_deduplication(db, uid):
    c = assign(db, uid) if uid else db.get(models.CaseApplication, "case")
    chk = m._notify_package_gaps(db, c)
    db.commit()
    rows = db.query(models.Notification).order_by(models.Notification.created_at).all()
    role = "operator" if uid is None else uid
    if os.environ.get("GLHAC_EDITION") == "preassess":
        assert rows == [] and chk["gaps"]
        assert m._notify_package_gaps(db, c, force=True) == chk
        assert db.query(models.Notification).count() == 0
        return
    applicant = ["applicant"]
    assert [n.role for n in rows] == [role, "consultant", *applicant]
    gaps = ["company", "product", "material", "factory"]
    expected_payload = {"gaps": gaps, "unprocessed": 0, "auditor_id": uid}
    if uid == "admin":
        expected_payload["recipient_user_id"] = uid
    assert [n.payload for n in rows] == [expected_payload, None] + [None] * len(applicant)
    assert chk["gaps"] == gaps
    for n in rows:
        assert (n.org_id, n.case_id, n.event_type, n.channels, n.status, n.read) == (
            "company", "case", "package.gap", ["inapp"], "unsent", False)
        assert n.title == "[Company] 인증 패키지 확인 필요 — 업체 정보 누락 · 제품 누락 · 성분(원재료) 누락 · 공장 누락"
        assert n.body == ("업체·제품·성분·공장은 한 묶음입니다. 올라온 서류에서 찾지 못했거나 판독되지 않은 항목이 있어 "
                          "수기 확인·입력이 필요합니다.")
    assert m._notify_package_gaps(db, c) == chk
    assert db.query(models.Notification).count() == 2 + len(applicant)
    if uid:
        assert m._notify_staff_user(db, rows[0]).user_id == uid
    for viewer in ("auditor", "peer", "admin", "aaa-admin", "applicant", "consultant", "operator"):
        expected = int(viewer in (*applicant, "consultant", uid or "operator"))
        assert len(m._my_notifs(db, actor(db, viewer))) == expected


@pytest.mark.parametrize("uid", ["auditor", "admin", None])
@pytest.mark.parametrize("consent", [False, True])
@pytest.mark.parametrize("kind", ["applicant", "staff", "mixed"])
def test_problem_rows_recipients_language_and_legacy_deduplication(db, uid, consent, kind):
    c = assign(db, uid) if uid else db.get(models.CaseApplication, "case")
    c.notify_consent = consent
    fields = {}
    if kind != "staff":
        fields["_ocr_error"] = "ENCRYPTED"
    if kind != "applicant":
        fields["_llm_error"] = "unavailable"
    db.add(models.DocumentAsset(document_id="doc", case_id=c.case_id, filename="evidence.pdf",
                                doc_type="other", text_full="Original text", content_b64="eA==",
                                confidence=.99, fields=fields, created_at=datetime(2026, 11, 1)))
    db.commit()
    _, problem_rows = m._problem_documents_rows(db, c)
    staff_role = uid or "operator"
    role = "applicant" if consent and kind != "staff" else staff_role
    assert m._problem_documents_recipient(db, c, problem_rows) == (role, uid)
    assert m._queue_problem_documents(db, c, False, None) == {"notified": True, "reason": "queued"}
    db.commit()
    rows = db.query(models.Notification).order_by(models.Notification.created_at).all()
    groups = ([(role, "ENCRYPTED", False)] if kind != "staff" else []) + (
              [(staff_role, "AI_ERROR", True)] if kind != "applicant" else [])
    assert len(rows) == len(groups) + int(role == "applicant" and uid is not None)
    for n, (recipient, code, staff_only) in zip(rows, groups):
        lang = "id" if recipient == "admin" else "ko"
        params = {"company": "Company", "case_id": "case", "count": 1,
                  "documents": [{"document_id": "doc", "filename": "evidence.pdf", "doc_type": "other",
                                 "uploaded_at": "2026-11-01T00:00:00Z",
                                 "reasons": [{"code": code, "params": {}}]}],
                  "fallback": recipient != "applicant" and not staff_only, "staff_only": staff_only,
                  "url": "https://example.test/ui/v4/"}
        payload = {"key": "problem.documents", "params": params,
                   "auditor_id": uid if recipient in ("auditor", "admin") else None, "lang": lang}
        if recipient == "admin":
            payload["recipient_user_id"] = uid
        assert n.payload == payload
        assert (n.org_id, n.case_id, n.role, n.event_type, n.channels, n.status, n.read) == (
            "company", "case", recipient, "problem.documents", ["inapp", "email"], "unsent", False)
        assert n.title == m.NOTIFY_MSG["problem.documents"][lang][0].format(**params)
        assert n.body == m._problem_documents_body(params, lang)
        assert m._notification_contacts(db, n)[0]["email"] == (
            "company@example.test" if recipient == "applicant" else (uid or "operator") + "@example.test")
    if role == "applicant" and uid:
        assert (rows[-1].role, rows[-1].channels, rows[-1].event_type) == (
            staff_role, ["inapp"], "problem.documents.informed")
        payload = {"key": "problem.documents.informed", "params": {"company": "Company", "count": 1},
                   "auditor_id": uid}
        if uid == "admin":
            payload["recipient_user_id"] = uid
        assert rows[-1].payload == payload
        assert rows[-1].title == "문제 서류 안내"
        assert rows[-1].body == "Company — 업체에 문제 서류 1건 안내함."
    assert m._queue_problem_documents(db, c, False, None) == {"notified": False, "reason": "unchanged"}
    assert db.query(models.Notification).count() == len(rows)
    applicant_count = int(role == "applicant" and kind != "staff")
    staff_count = len(rows) - applicant_count
    for viewer in ("auditor", "peer", "admin", "aaa-admin", "applicant", "consultant", "operator"):
        expected = applicant_count if viewer == "applicant" else staff_count if viewer == (uid or "operator") else 0
        assert len(m._my_notifs(db, actor(db, viewer))) == expected


@pytest.mark.parametrize("uid", ["auditor", "operator", "fatwa", "admin"])
def test_legacy_staff_lookup_and_language_without_explicit_recipient(db, uid):
    c = assign(db, "auditor")
    user = actor(db, uid)
    n = models.Notification(case_id="case", role=user["role"])
    expected = "aaa-admin" if uid == "admin" else uid
    assert m._notify_staff_user(db, n).user_id == expected
    assert m._problem_documents_language(db, c, user["role"]) == "ko"
    assert m._problem_documents_language(db, c, "applicant") == "ko"
    suspend(db, expected)
    result = m._notify_staff_user(db, n)
    assert (result.user_id if result else None) == ("admin" if uid == "admin" else None)


@pytest.mark.parametrize("role", ["auditor", "admin", "operator"])
@pytest.mark.parametrize("state", ["active", "suspended", "missing", "no-contact"])
def test_explicit_recipient_precedes_assignment_and_role_fallback(db, role, state):
    assign(db, "auditor")
    if state == "suspended":
        suspend(db, "admin")
    if state == "no-contact":
        db.get(models.User, "admin").contact_email = None
        db.commit()
    n = models.Notification(case_id="case", role=role,
                            payload={"recipient_user_id": "missing" if state == "missing" else "admin"})
    staff = m._notify_staff_user(db, n)
    assert (staff.user_id if staff else None) == ("admin" if state in ("active", "no-contact") else None)
    contacts, _ = m._notification_contacts(db, n)
    assert contacts.get("email") == ("admin@example.test" if state == "active" else None)


def test_auditor_role_can_resolve_assigned_admin(db):
    assign(db, "admin")
    n = models.Notification(case_id="case", role="auditor")
    assert m._notify_staff_user(db, n).user_id == "admin"
    suspend(db, "admin")
    assert m._notify_staff_user(db, n) is None


@pytest.mark.parametrize("uid", ["admin", "aaa-admin", "auditor", "applicant"])
def test_personal_read_requires_recipient_even_for_admin(db, uid):
    n = notice(db, 1, role="admin", payload={"recipient_user_id": "admin"})
    db.commit()
    with notification_client(db, actor(db, uid)) as client:
        result = client.post("/notifications/n0001/read")
        assert result.status_code == (200 if uid == "admin" else 403)
    db.refresh(n)
    assert n.read is (uid == "admin")


@pytest.mark.parametrize("uid,role,org,status", [
    ("admin", "applicant", "other", 200),
    ("auditor", "auditor", "company", 200),
    ("auditor", "applicant", "staff", 200),
    ("applicant", "applicant", "company", 200),
    ("applicant", "applicant", "other", 403),
])
def test_legacy_untargeted_read_permissions_are_identical(db, uid, role, org, status):
    assign(db, "auditor")
    n = notice(db, 1, role=role, org_id=org, case_id="other-case" if org == "other" else "case")
    db.commit()
    with notification_client(db, actor(db, uid)) as client:
        assert client.post("/notifications/n0001/read").status_code == status
    db.refresh(n)
    assert n.read is (status == 200)
