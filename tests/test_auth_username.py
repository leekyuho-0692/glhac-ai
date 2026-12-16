"""Username normalization must not weaken password or account selection checks."""
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

from app import auth, mail_features, main, models
from app.db import SessionLocal


LOGIN_ROUTES = ["/auth/login", "/auth/handoff/login"]
VARIANTS = ["Admin", " admin ", "ADMIN"]


@pytest.fixture(scope="module")
def api():
    with TestClient(main.app) as client:
        yield client


@pytest.fixture(autouse=True)
def isolated_limits(monkeypatch):
    monkeypatch.setattr(auth, "_LOGIN_ATTEMPTS", {})
    monkeypatch.setattr(auth, "_IP_LOGIN_ATTEMPTS", {})
    monkeypatch.setattr(auth, "_USERNAME_CHECK_ATTEMPTS", {})
    monkeypatch.setattr(main, "_HANDOFF", {})


@pytest.fixture
def admin_headers(api):
    response = api.post("/auth/login", json={"username": "admin", "password": "admin"})
    assert response.status_code == 200, response.text
    return {"Authorization": "Bearer " + response.json()["token"]}


def add_user(username, password):
    with SessionLocal() as db:
        user = models.User(username=username, password_hash=auth.hash_pw(password),
                           role="applicant", org_id="org_demo")
        db.add(user)
        db.commit()
        return user.user_id


def login(api, route, username, password):
    response = api.post(route, json={"username": username, "password": password})
    if response.status_code == 200 and route == "/auth/handoff/login":
        return api.post("/auth/handoff/exchange", json={"handoff": response.json()["handoff"]})
    return response


@pytest.mark.parametrize("route", LOGIN_ROUTES)
@pytest.mark.parametrize("username", VARIANTS)
def test_login_normalizes_username(api, route, username):
    response = login(api, route, username, "admin")
    assert response.status_code == 200, response.text
    assert response.json()["username"] == "admin"
    assert auth.verify_token(response.json()["token"])["username"] == "admin"


@pytest.mark.parametrize("route", LOGIN_ROUTES)
@pytest.mark.parametrize("password", ["Admin", "ADMIN", " admin", "admin "])
def test_login_does_not_normalize_password(api, route, password):
    response = login(api, route, " Admin ", password)
    assert response.status_code == 401
    assert response.json()["detail"]["code"] == "BAD_CREDENTIALS"


@pytest.mark.parametrize("route", LOGIN_ROUTES)
def test_login_preserves_spaces_in_stored_password(api, route):
    username = "SpacePw" + uuid4().hex[:8]
    password = " MixedSecret123! "
    add_user(username, password)
    assert login(api, route, username.lower(), password).status_code == 200
    assert login(api, route, username, password.strip()).status_code == 401
    assert login(api, route, username, password.lower()).status_code == 401


@pytest.mark.parametrize("route", LOGIN_ROUTES)
def test_login_normalized_username_accepts_exact_temp_password(api, route):
    username = "TempUser" + uuid4().hex[:8]
    uid = add_user(username, "BeforeSecret123!")
    with SessionLocal() as db:
        temporary = mail_features.temp_password(
            db.get(models.User, uid), int(mail_features.time.time()) // mail_features.TEMP_PW_WINDOW)
    assert login(api, route, username.upper(), temporary.lower()).status_code == 401
    assert login(api, route, " " + username.upper() + " ", temporary).status_code == 200
    with SessionLocal() as db:
        assert auth.verify_pw(temporary, db.get(models.User, uid).password_hash)


@pytest.mark.parametrize("route", LOGIN_ROUTES)
def test_login_ambiguous_username_requires_exact_match(api, route):
    base = "collision" + uuid4().hex[:8]
    accounts = [(base, "FirstPassword1!"), (base.title(), "SecondPassword2!"),
                (base.upper(), "ThirdPassword3!")]
    ids = [add_user(name, password) for name, password in accounts]
    for (name, password), uid in zip(accounts, ids):
        response = login(api, route, " " + name + " ", password)
        assert response.status_code == 200, response.text
        assert auth.verify_token(response.json()["token"])["uid"] == uid
    ambiguous = "cO" + base[2:]
    for _, password in accounts:
        assert login(api, route, ambiguous, password).status_code == 401
    # A matching password on another candidate cannot override the exact username.
    assert login(api, route, base.title(), accounts[0][1]).status_code == 401
    assert api.post("/auth/register", json={"username": ambiguous, "password": "NewSecret123!",
                    "company_email": "company@example.com", "email_consent": True}).status_code == 409


@pytest.mark.parametrize("route", LOGIN_ROUTES)
def test_login_rate_limit_shares_normalized_key(api, route, monkeypatch):
    monkeypatch.setattr(auth, "_RL_MAX", 3)
    for name in VARIANTS:
        assert login(api, route, name, "wrong").status_code == 401
    assert set(auth._LOGIN_ATTEMPTS) == {"admin"}
    assert len(auth._LOGIN_ATTEMPTS["admin"]) == 3
    other = LOGIN_ROUTES[1] if route == LOGIN_ROUTES[0] else LOGIN_ROUTES[0]
    for target in (route, other):
        assert login(api, target, "\tAdMiN\n", "admin").status_code == 429


@pytest.mark.parametrize("route", LOGIN_ROUTES)
def test_login_success_clears_normalized_attempts(api, route):
    assert login(api, route, "ADMIN", "wrong").status_code == 401
    assert login(api, route, " admin ", "wrong").status_code == 401
    assert login(api, route, " Admin ", "admin").status_code == 200
    assert "admin" not in auth._LOGIN_ATTEMPTS


@pytest.mark.parametrize("username", VARIANTS)
def test_signup_availability_uses_normalized_username(api, username):
    response = api.get("/auth/check-username", params={"username": username})
    assert response.status_code == 200
    assert response.json()["duplicate"] is True
    assert response.json()["available"] is False


@pytest.mark.parametrize("username", VARIANTS)
@pytest.mark.parametrize("route,code", [
    ("/auth/register", "DUPLICATE_ACCOUNT"),
    ("/auth/staff-signup", "DUPLICATE_ACCOUNT"),
    ("/admin/users", "DUPLICATE_USER"),
    ("/admin/consultants", "DUPLICATE_ACCOUNT"),
    ("/orgs/{org_id}/accounts", "DUPLICATE_ACCOUNT"),
])
def test_signup_and_creation_reject_normalized_duplicate(api, admin_headers, route, code, username):
    if "{org_id}" in route:
        with SessionLocal() as db:
            org = models.Org(org_id="org_" + uuid4().hex[:8], name="Username test company")
            db.add(org)
            db.commit()
            route = route.format(org_id=org.org_id)
    response = api.post(route, headers=admin_headers, json={
        "username": username, "password": "NewSecret123!", "role": "consultant",
        "requested_role": "consultant", "company_email": "company@example.com", "email_consent": True})
    assert response.status_code == 409, response.text
    assert response.json()["detail"]["code"] == code


def test_staff_signup_pending_duplicate_and_approval_collision(api, admin_headers):
    username = "StaffCase" + uuid4().hex[:8]
    body = {"username": username, "password": "StaffSecret123!", "requested_role": "auditor"}
    response = api.post("/auth/staff-signup", json=body)
    assert response.status_code == 200, response.text
    request_id = response.json()["request_id"]
    duplicate = api.post("/auth/staff-signup", json={**body, "username": " " + username.upper() + " "})
    assert duplicate.status_code == 409
    assert duplicate.json()["detail"]["code"] == "SIGNUP_PENDING"
    add_user(username.lower(), "ExistingSecret123!")
    approval = api.post(f"/admin/staff-signups/{request_id}/approve", headers=admin_headers)
    assert approval.status_code == 409
    assert approval.json()["detail"]["code"] == "DUPLICATE_ACCOUNT"
    with SessionLocal() as db:
        request = db.get(models.StaffSignupRequest, request_id)
        assert request.status == "pending" and request.username == username


def test_signup_keeps_stored_username_case(api):
    username = "MixedSignup" + uuid4().hex[:8]
    response = api.post("/auth/register", json={
        "username": " " + username + " ", "password": "RegisterSecret123!",
        "company_email": "company@example.com", "email_consent": True})
    assert response.status_code == 200, response.text
    assert response.json()["username"] == username
    assert login(api, "/auth/login", username.lower(), "RegisterSecret123!").json()["username"] == username
    with SessionLocal() as db:
        assert db.get(models.User, auth.verify_token(response.json()["token"])["uid"]).username == username


def test_creation_preserves_case_trims_spaces_and_rejects_duplicates(api, admin_headers):
    username = "SpacedCase" + uuid4().hex[:8]
    body = {"username": " " + username + " ", "password": "ConsultantSecret123!"}
    response = api.post("/admin/consultants", headers=admin_headers, json=body)
    assert response.status_code == 200, response.text
    assert response.json()["username"] == username
    assert login(api, "/auth/login", username.lower(), body["password"]).status_code == 200
    duplicate = api.post("/admin/consultants", headers=admin_headers,
                         json={**body, "username": username.lower()})
    assert duplicate.status_code == 409
    assert duplicate.json()["detail"]["code"] == "DUPLICATE_ACCOUNT"
    available = api.get("/auth/check-username", params={"username": username.upper()})
    assert available.json()["duplicate"] is True


@pytest.mark.parametrize("route", LOGIN_ROUTES)
def test_legacy_spaced_username_can_login_with_normalized_input(api, route):
    username = " LegacyCase" + uuid4().hex[:8] + " "
    uid = add_user(username, "LegacySecret123!")
    response = login(api, route, username.strip().lower(), "LegacySecret123!")
    assert response.status_code == 200, response.text
    assert auth.verify_token(response.json()["token"])["uid"] == uid
    with SessionLocal() as db:
        assert db.get(models.User, uid).username == username


@pytest.mark.parametrize("route", LOGIN_ROUTES)
def test_legacy_spaces_are_included_when_resolving_case_collisions(api, route):
    base = "spacecollision" + uuid4().hex[:8]
    first = add_user(base, "FirstSecret123!")
    second = add_user(" " + base.upper() + " ", "SecondSecret123!")
    for name, password, uid in [(base, "FirstSecret123!", first), (base.upper(), "SecondSecret123!", second)]:
        response = login(api, route, name, password)
        assert response.status_code == 200, response.text
        assert auth.verify_token(response.json()["token"])["uid"] == uid
    assert login(api, route, base.title(), "FirstSecret123!").status_code == 401
    assert login(api, route, base.title(), "SecondSecret123!").status_code == 401
    assert login(api, route, base.upper(), "FirstSecret123!").status_code == 401


def test_multiple_trimmed_exact_usernames_remain_ambiguous(api):
    base = "ambiguous" + uuid4().hex[:8]
    first = add_user(" " + base + " ", "FirstSecret123!")
    add_user("  " + base + "  ", "SecondSecret123!")
    with SessionLocal() as db:
        assert auth.find_user_by_username(db, base) is None
        assert auth.find_user_by_username(db, " " + base + " ").user_id == first


def test_bootstrap_trims_username_without_changing_password(monkeypatch):
    from sqlalchemy import create_engine
    from sqlalchemy.orm import Session
    from app.db import Base
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    monkeypatch.setattr(auth, "dev_mode", lambda: False)
    monkeypatch.setenv("GLHAC_ADMIN_USER", "  BootAdmin  ")
    monkeypatch.setenv("GLHAC_ADMIN_PASSWORD", " BootSecret123! ")
    with Session(engine) as db:
        auth.seed_users(db)
        user = auth.find_user_by_username(db, "bootadmin")
        assert user.username == "BootAdmin"
        assert auth.verify_pw(" BootSecret123! ", user.password_hash)
        assert not auth.verify_pw("BootSecret123!", user.password_hash)
    engine.dispose()
