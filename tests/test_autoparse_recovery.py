"""Startup restores pending originals without replaying completed or terminal cases."""
import base64
from datetime import datetime, timedelta
import queue

import pytest

from app import main as m, models
from app.db import SessionLocal


class DrainQueue(queue.Queue):
    def get(self, *args, **kwargs):
        if self.empty():
            raise StopIteration
        return super().get(*args, **kwargs)


@pytest.fixture
def recovery(monkeypatch):
    monkeypatch.setenv("GLHAC_EDITION", "preassess")
    monkeypatch.setattr(m, "_AUTOPARSE", True)
    monkeypatch.setattr(m, "_autoparse_q", DrainQueue(maxsize=500))
    monkeypatch.setattr(m, "_autoparse_inflight", set())
    monkeypatch.setattr(m, "_autoparse_state", {"queued": 0, "done": 0, "failed": 0, "running": None, "dropped": 0})
    starts = []
    monkeypatch.setattr(m, "_autoparse_start", lambda: starts.append("start"))
    monkeypatch.setattr(m, "_verify_start", lambda: starts.append("verify"))
    monkeypatch.setattr(m, "verify_enqueue", lambda *a, **kw: False)
    monkeypatch.setattr(m, "_notify_package_gaps", lambda *a, **kw: None)
    monkeypatch.setattr(m.intake, "classify", lambda *a, **kw: {
        "doc_type": "process_flow", "confidence": .8, "fields": {}})
    monkeypatch.setattr(m.intake, "parse_typed_text", lambda *a, **kw: {"fields": {}})
    monkeypatch.setenv("GLHAC_NOTIFY_WORKER", "0")
    monkeypatch.setenv("GLHAC_ZIP_LOOKUP", "0")
    cases = []

    def pending(count=1, status="onboarding", confidence=None, content=True, doc_type="other"):
        with SessionLocal() as db:
            c = models.CaseApplication(org_id="org_demo", company_name="Recovery", status=status)
            db.add(c); db.flush()
            cases.append(c.case_id)
            docs = [models.DocumentAsset(case_id=c.case_id, filename=f"source-{i}.txt", doc_type=doc_type,
                confidence=confidence, fields={}, created_at=datetime(2020, 1, 1) + timedelta(seconds=i),
                content_b64=base64.b64encode(b"Original evidence for recovery").decode() if content is True else content)
                for i in range(count)]
            db.add_all(docs); db.commit()
            return [d.document_id for d in docs]

    yield pending, starts
    with SessionLocal() as db:
        db.query(models.DocumentAsset).filter(models.DocumentAsset.case_id.in_(cases)).delete(synchronize_session=False)
        db.commit()


@pytest.mark.parametrize("edition", ["preassess"])
def test_startup_recovers_then_real_worker_completes_once(recovery, monkeypatch, caplog, edition):
    monkeypatch.setenv("GLHAC_EDITION", edition)
    pending, starts = recovery
    ids = pending(2)
    for terminal in m.sm.TERMINAL_STATES:
        pending(status=terminal)
    pending(confidence=0.0)
    pending(content=None)
    pending(content="")
    caplog.set_level("INFO", logger="glhac")
    m._startup()
    assert starts == ["verify", "start"]
    assert list(m._autoparse_q.queue) == [(did, False) for did in ids]
    m._startup()
    assert list(m._autoparse_q.queue) == [(did, False) for did in ids]
    assert "투입 2건" in caplog.text and "투입 0건" in caplog.text
    with pytest.raises(StopIteration):
        m._autoparse_worker()
    assert m._autoparse_state["done"] == 2
    assert m._autoparse_state["failed"] == 0
    assert not m._autoparse_inflight and m._autoparse_q.unfinished_tasks == 0
    with SessionLocal() as db:
        for did in ids:
            d = db.get(models.DocumentAsset, did)
            assert d.confidence == .8 and "Original evidence" in d.text_full
            assert d.doc_type == "process_flow"
            assert db.query(models.WorkflowEvent).filter_by(case_id=d.case_id, action="documents.reprocess").count() == 2
    m._startup()
    assert m._autoparse_q.qsize() == 0


def test_worker_failure_is_terminal_until_explicit_retry(recovery, monkeypatch):
    pending, _ = recovery
    [did] = pending()
    real_reprocess = m._reprocess_doc

    def interrupted(*a, **kw):
        raise RuntimeError("worker stopped before committing")

    monkeypatch.setattr(m, "_reprocess_doc", interrupted)
    m._startup()
    with pytest.raises(StopIteration):
        m._autoparse_worker()
    with SessionLocal() as db:
        doc = db.get(models.DocumentAsset, did)
        assert doc.confidence == 0 and doc.fields["_parse_error"] == "AUTOPARSE_FAILED"
    # A restart does not retry exhausted failures; the original supports an explicit retry.
    monkeypatch.setattr(m, "_autoparse_q", DrainQueue(maxsize=500))
    monkeypatch.setattr(m, "_autoparse_inflight", set())
    monkeypatch.setattr(m, "_reprocess_doc", real_reprocess)
    m._startup()
    assert m._autoparse_q.empty()
    assert m.autoparse_enqueue(did)
    assert list(m._autoparse_q.queue) == [(did, False)]
    with pytest.raises(StopIteration):
        m._autoparse_worker()
    with SessionLocal() as db:
        doc = db.get(models.DocumentAsset, did)
        assert doc.confidence == .8 and "_parse_error" not in doc.fields
    assert m._autoparse_recover_pending() == 0


def test_recovery_oldest_first_capped_and_disabled(recovery, monkeypatch):
    pending, _ = recovery
    ids = pending(501)
    monkeypatch.setattr(m, "_AUTOPARSE", False)
    assert m._autoparse_recover_pending() == 0
    monkeypatch.setattr(m, "_AUTOPARSE", True)
    assert m._autoparse_recover_pending() == 500
    assert list(m._autoparse_q.queue) == [(did, False) for did in ids[:500]]
    assert m._autoparse_recover_pending() == 0
    assert m._autoparse_q.qsize() == 500


def test_recovery_preserves_explicit_document_type(recovery):
    pending, _ = recovery
    [did] = pending(doc_type="mock_evidence_photo")
    m._startup()
    assert list(m._autoparse_q.queue) == [(did, True)]
    with pytest.raises(StopIteration):
        m._autoparse_worker()
    with SessionLocal() as db:
        doc = db.get(models.DocumentAsset, did)
        assert doc.doc_type == "mock_evidence_photo" and doc.confidence == .8


def test_main_startup_keeps_original_order_without_recovery(recovery, monkeypatch):
    monkeypatch.delenv("GLHAC_EDITION", raising=False)
    pending, starts = recovery
    pending(2)
    m._startup()
    assert starts == ["start", "verify"]
    assert m._autoparse_q.empty()
