"""회귀 테스트: API 엔드포인트 마스킹, 공개 OCR 속도제한, 무중단 핫백업, 도메인 라우터 정합성."""
import base64
import datetime as dt
import gzip
import hashlib
import os
import sqlite3
import sys

from fastapi.testclient import TestClient

sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))

import app.main as m  # noqa: E402
from app import routers  # noqa: E402
from scripts.hot_backup_sqlite import run_hot_backup  # noqa: E402


_SAMPLE_TEXT_B64 = base64.b64encode(b"sample business registration text").decode("ascii")


def test_public_health_and_capabilities_hide_endpoint_outside_dev(monkeypatch):
    """비-dev 환경에서 /ai/health 와 /system/capabilities 는 내부 endpoint 주소를 노출하지 않는다."""
    monkeypatch.setattr(
        m.ai_local,
        "health",
        lambda: {
            "provider": "ollama",
            "ollama": "up",
            "model_ready": True,
            "endpoint": "http://10.0.0.5:11434",
            "configured": "gemma3:12b",
        },
    )
    monkeypatch.delenv("GLHAC_DEV", raising=False)
    with TestClient(m.app) as c:
        h = c.get("/ai/health")
        assert h.status_code == 200
        assert "endpoint" not in h.json()

        cap = c.get("/system/capabilities")
        assert cap.status_code == 200
        llm_cap = cap.json()["capabilities"]["llm"]
        assert llm_cap["provider"] == "ollama"
        assert "endpoint" not in llm_cap

    monkeypatch.setenv("GLHAC_DEV", "1")
    with TestClient(m.app) as c:
        h = c.get("/ai/health")
        assert h.status_code == 200
        assert h.json()["endpoint"] == "http://10.0.0.5:11434"

        cap = c.get("/system/capabilities")
        assert cap.status_code == 200
        assert cap.json()["capabilities"]["llm"]["endpoint"] == "http://10.0.0.5:11434"


def test_public_ocr_extract_dedicated_rate_limit(monkeypatch):
    """공개 /auth/ocr-extract 는 일반 쓰기 한도와 별개로 IP 기준 엄격한 분당 상한을 강제한다."""
    monkeypatch.setenv("GLHAC_RATE_LIMIT_PER_MIN", "120")
    monkeypatch.setenv("GLHAC_PUBLIC_OCR_RPM", "2")
    monkeypatch.setattr(m, "_PUBLIC_OCR_HITS", {})
    monkeypatch.setattr(m, "_RL_WRITE_HITS", {})
    monkeypatch.setattr(m, "_validate_upload", lambda b64, fn, max_bytes, *, public: _SAMPLE_TEXT_B64)
    monkeypatch.setattr(
        m,
        "_cached_auth_ocr_extract",
        lambda raw, **kw: {"ocr_available": False, "fields": {}},
    )

    payload = {"image_b64": _SAMPLE_TEXT_B64}
    with TestClient(m.app) as c:
        assert c.post("/auth/ocr-extract", json=payload).status_code == 200
        assert c.post("/auth/ocr-extract", json=payload).status_code == 200
        r3 = c.post("/auth/ocr-extract", json=payload)
        assert r3.status_code == 429
        assert r3.json()["detail"]["code"] == "RATE_LIMITED"


def test_hot_backup_sqlite_creates_verified_0600_snapshots_and_prunes(tmp_path, monkeypatch):
    """WAL 모드 SQLite 무중단 백업이 0600·무결성·sha256·보존정리·손상보호를 모두 지킨다."""
    db_path = tmp_path / "live.db"
    out_dir = tmp_path / "hourly"

    writer = sqlite3.connect(str(db_path))
    writer.execute("PRAGMA journal_mode=WAL;")
    writer.execute("CREATE TABLE t(x INTEGER);")
    writer.execute("INSERT INTO t VALUES (1), (2);")
    writer.commit()

    stamps = [
        dt.datetime(2026, 12, 4, 20, 0, 1),
        dt.datetime(2026, 12, 4, 20, 15, 1),
        dt.datetime(2026, 12, 4, 20, 30, 1),
        dt.datetime(2026, 12, 4, 20, 45, 1),
    ]

    class _FakeDateTime:
        idx = 0

        @classmethod
        def now(cls):
            val = stamps[cls.idx]
            if cls.idx + 1 < len(stamps):
                cls.idx += 1
            return val

    monkeypatch.setattr("scripts.hot_backup_sqlite.dt.datetime", _FakeDateTime)

    try:
        res1 = run_hot_backup(str(db_path), str(out_dir), keep=2)
        res2 = run_hot_backup(str(db_path), str(out_dir), keep=2)
        res3 = run_hot_backup(str(db_path), str(out_dir), keep=2)
    finally:
        writer.close()

    assert res3["removed"] == 1
    gz_files = sorted(out_dir.glob("*.db.gz"))
    assert [p.name for p in gz_files] == [
        "glhac_v3-20261204-201501.db.gz",
        "glhac_v3-20261204-203001.db.gz",
    ]
    assert not (out_dir / os.path.basename(res1["archive"])).exists()

    for gz in (out_dir / os.path.basename(res2["archive"]), out_dir / os.path.basename(res3["archive"])):
        sha = out_dir / (gz.name + ".sha256")
        assert (gz.stat().st_mode & 0o777) == 0o600
        assert (sha.stat().st_mode & 0o777) == 0o600
        digest = hashlib.sha256(gz.read_bytes()).hexdigest()
        assert sha.read_text(encoding="utf-8").strip().startswith(digest + "  ")

        restored = tmp_path / f"restored-{gz.stem}.db"
        with gzip.open(gz, "rb") as src, open(restored, "wb") as dst:
            dst.write(src.read())
        chk = sqlite3.connect(str(restored))
        try:
            assert chk.execute("PRAGMA integrity_check;").fetchone()[0] == "ok"
            rows = [r[0] for r in chk.execute("SELECT x FROM t ORDER BY x;").fetchall()]
            assert rows == [1, 2]
        finally:
            chk.close()

    # 손상된 sha256 파일이 있으면 keep=1 이어도 기존 백업을 삭제하지 않는다
    (out_dir / (gz_files[0].name + ".sha256")).write_text("0" * 64 + "  bad\n", encoding="utf-8")
    res4 = run_hot_backup(str(db_path), str(out_dir), keep=1)
    assert res4["removed"] == 0
    assert len(list(out_dir.glob("*.db.gz"))) == 3


def test_domain_routers_registered_without_duplicate_method_paths():
    """분리된 8개 도메인 라우터가 중복·누락 없이 FastAPI 앱에 평탄 등록되었는지 검증."""
    from importlib import import_module

    assert len(routers._ORDER) == 8
    seen_router = set()
    dups = []
    router_http_count = 0
    for name in routers._ORDER:
        mod = import_module(f"app.routers.{name}")
        for r in mod.router.routes:
            for method in getattr(r, "methods", None) or ():
                router_http_count += 1
                key = (method, r.path)
                if key in seen_router:
                    dups.append(key)
                seen_router.add(key)
    assert dups == []
    assert router_http_count == 158

    app_pairs = {(method, r.path) for r in m.app.routes for method in (getattr(r, "methods", None) or ())}
    assert seen_router <= app_pairs
    assert sum(1 for r in m.app.routes if getattr(r, "methods", None)) >= 515
