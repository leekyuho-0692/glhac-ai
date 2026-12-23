"""Expanded upload limits: startup configuration, HTTP boundaries and process memory guard."""
import asyncio
import base64
from io import BytesIO
import os
from pathlib import Path
import subprocess
import sys
import zipfile

import pytest
from fastapi.testclient import TestClient

from app import main as m, models
from app.db import SessionLocal

MB = 1024 * 1024


@pytest.mark.parametrize("value", ["", "abc", "20.5", "0", "-1", "201", "1024", "1025"])
def test_invalid_environment_falls_back_on_fresh_import(value, tmp_path):
    env = {**os.environ, "GLHAC_UPLOAD_MAX_MB": value, "GLHAC_EDITION": "preassess",
           "GLHAC_DB_URL": "sqlite:///" + str(tmp_path / "import.db")}
    result = subprocess.run([sys.executable, "-c", """
from app import main as m, intake
assert intake.UPLOAD_MAX_BYTES == m._UPLOAD_MAX_BYTES == 20 * 1024 * 1024
assert intake.upload_max_bytes() == m._upload_limit() == 20 * 1024 * 1024
assert m._PUBLIC_UPLOAD_MAX_BYTES == 20 * 1024 * 1024
for lang, texts in m.PROBLEM_DOC_MSG['ORIGINAL_NOT_STORED'].items():
    assert '20' in texts[2], (lang, texts)
"""], env=env, cwd=Path(__file__).resolve().parents[1], capture_output=True, text=True, timeout=30)
    assert result.returncode == 0, result.stdout + result.stderr
    assert "WARNING" in result.stderr and "Invalid GLHAC_UPLOAD_MAX_MB" in result.stderr
    assert "1 to 200, using 20MB" in result.stderr


@pytest.fixture
def upload_client(monkeypatch):
    monkeypatch.delenv("GLHAC_EDITION", raising=False)
    monkeypatch.setenv("GLHAC_RATE_LIMIT_PER_MIN", "0")
    monkeypatch.setattr(m, "_AUTOPARSE", False)
    monkeypatch.setattr(m, "verify_enqueue", lambda *a, **kw: False)
    monkeypatch.setattr(m.intake, "classify", lambda *a, **kw: {
        "doc_type": "other", "confidence": .9, "fields": {}})
    with TestClient(m.app) as client:
        with SessionLocal() as db:
            user = db.query(models.User).filter_by(username="applicant1").one()
            headers = {"Authorization": "Bearer " + m.auth.make_token(user)}
        response = client.post("/cases", headers=headers, json={"company_name": "Upload safety"})
        assert response.status_code == 200, response.text
        monkeypatch.setenv("GLHAC_EDITION", "preassess")
        from app.routers.preassess_edition import EditionMiddleware
        async def underlying_upload_stack(self, scope, receive, send):
            return await self.app(scope, receive, send)
        monkeypatch.setattr(EditionMiddleware, "__call__", underlying_upload_stack)
        yield client, headers, response.json()["case_id"]


@pytest.mark.parametrize("endpoint", ["intake-zip", "intake-zip-stream"])
@pytest.mark.parametrize("extra", [0, 1, 2])
def test_zip_decoded_boundary_through_http(upload_client, monkeypatch, endpoint, extra):
    client, headers, cid = upload_client
    archive = BytesIO()
    with zipfile.ZipFile(archive, "w", zipfile.ZIP_STORED) as z:
        z.writestr("a.txt", "First source evidence")
        z.writestr("b.txt", "Second source evidence")
    raw = archive.getvalue()
    raw += b" " * (-len(raw) % 3)
    limit = len(raw)
    encoded = base64.b64encode(raw + b" " * extra).decode()
    # All three inputs pass the old encoded-length test; only the decoded check separates them.
    assert len(encoded) <= limit * 4 // 3 + 4
    monkeypatch.setattr(m, "_UPLOAD_MAX_BYTES", limit)
    response = client.post(f"/cases/{cid}/{endpoint}", headers=headers, json={"zip_b64": encoded})
    assert response.status_code == (413 if extra else 200), response.text
    if extra:
        assert response.json()["detail"]["code"] == "ZIP_TOO_LARGE"
        assert response.json()["detail"]["max_bytes"] == limit
    else:
        assert '"type": "result"' in response.text if endpoint.endswith("stream") else response.json()["file_count"] == 2
    with SessionLocal() as db:
        assert db.query(models.DocumentAsset).filter_by(case_id=cid).count() == (0 if extra else 2)


@pytest.mark.parametrize("endpoint", ["documents", "intake-zip", "intake-zip-stream", "parse-file",
                                      "materials/test/evidence", "materials/from-label-b64"])
@pytest.mark.parametrize("chunked", [False, True])
def test_expanded_upload_body_rejected_before_json(upload_client, monkeypatch, endpoint, chunked):
    client, headers, cid = upload_client
    monkeypatch.setattr(m, "_UPLOAD_MAX_BYTES", 21 * MB)
    limit = (21 * MB + 2) // 3 * 4 + 64 * 1024
    if chunked:
        content = iter([b" " * limit, b"x"])
        headers = {**headers, "Content-Length": "1"}
    else:
        content = b"{}"
        headers = {**headers, "Content-Length": str(limit + 1)}
    response = client.post(f"/cases/{cid}/{endpoint}", headers=headers, content=content)
    assert response.status_code == 413, response.text
    assert response.json()["detail"] == {"code": "UPLOAD_TOO_LARGE", "max_bytes": 21 * MB}


@pytest.mark.parametrize("mb, path, guarded", [
    (200, "/cases/test/documents", True), (200, "/cases/test/intake-zip-stream/", False),
    (20, "/cases/test/documents", False), (200, "/cases/test/save-draft", False)])
def test_two_upload_slots_cover_receive_and_stream_until_response_ends(monkeypatch, mb, path, guarded):
    monkeypatch.setenv("GLHAC_EDITION", "preassess")
    monkeypatch.setattr(m, "_UPLOAD_MAX_BYTES", mb * MB)

    async def scenario():
        finish = asyncio.Event()
        received, sent = [0] * 4, [[] for _ in range(4)]

        async def downstream(scope, receive, send):
            await receive()
            await send({"type": "http.response.start", "status": 200, "headers": []})
            await finish.wait()
            await send({"type": "http.response.body", "body": b"ok"})

        guard = m._UploadMemoryGuardMiddleware(downstream)

        async def request(i):
            async def receive():
                received[i] += 1
                return {"type": "http.request", "body": b"{}", "more_body": False}

            async def send(message):
                sent[i].append(message)

            await guard({"type": "http", "method": "POST", "path": path, "headers": []}, receive, send)

        tasks = [asyncio.create_task(request(i)) for i in range(3)]
        await asyncio.sleep(0)
        try:
            assert received[:3] == ([1, 1, 0] if guarded else [1, 1, 1])
            assert sent[2][0]["status"] == (429 if guarded else 200)
            if guarded:
                assert (b"retry-after", b"5") in sent[2][0]["headers"]
                assert b'"code":"BUSY"' in sent[2][1]["body"]
        finally:
            finish.set()
            await asyncio.gather(*tasks)
        await request(3)
        assert received[3] == 1 and sent[3][0]["status"] == 200

    asyncio.run(scenario())


@pytest.mark.parametrize("failure", [RuntimeError, asyncio.CancelledError])
def test_upload_slot_released_after_failure_or_cancellation(monkeypatch, failure):
    monkeypatch.setenv("GLHAC_EDITION", "preassess")
    monkeypatch.setattr(m, "_UPLOAD_MAX_BYTES", 200 * MB)

    async def downstream(*args):
        raise failure()

    guard = m._UploadMemoryGuardMiddleware(downstream)
    scope = {"type": "http", "method": "POST", "path": "/cases/test/documents"}
    for _ in range(3):
        with pytest.raises(failure):
            asyncio.run(guard(scope, None, None))
    assert guard.slots.acquire(blocking=False)
    assert guard.slots.acquire(blocking=False)
    assert not guard.slots.acquire(blocking=False)
