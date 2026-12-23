"""Policies switch after import; no module reload or candidate-derived oracle."""
import os
import queue
import threading
from contextlib import contextmanager

import pytest

from app import cert_verify, domain_dict, intake, main, models, screening


@pytest.mark.parametrize('modes', [('', 'preassess', ''), ('preassess', '', 'preassess')])
def test_runtime_edition_switch_preserves_public_shapes(monkeypatch, modes):
    monkeypatch.setenv('GLHAC_UPLOAD_MAX_MB', '50')
    for mode in modes:
        monkeypatch.setenv('GLHAC_EDITION', mode)
        on = mode == 'preassess'
        assert ('application_form' in intake.DOC_TYPES) is on
        assert ('product_photo' in intake.DOC_TYPES_ALL) is on
        assert ('application_form' in intake._APPLICANT_DOCS) is on
        assert ('application_form' in intake.DOC_KO) is on
        assert ('product_photo' in domain_dict.doc_labels('en')) is on
        assert ('negated_hits' in screening.screen_text('no pork')) is on
        assert intake.upload_max_bytes() == main._upload_limit() == (50 if on else 20) * 1024 * 1024
        assert main._PUBLIC_UPLOAD_MAX_BYTES == 20 * 1024 * 1024
        fields = {'_tables': ['private'], '_ocr_rotations': [90], 'advisory': ['private'], 'cert_no': 'MUI-1234'}
        expected = {'cert_no': 'MUI-1234'} if on else {'_tables': ['private'], '_ocr_rotations': [90], 'cert_no': 'MUI-1234'}
        assert main._document_visible_fields(fields, 'applicant') == expected
        assert main._document_visible_fields(fields, 'auditor') == fields


@pytest.mark.parametrize('mode', ['', 'preassess'])
@pytest.mark.parametrize('change,main_issues,feat_issues', [
    ({'review_status': 'pending'}, [], ['unapproved']),
    ({'fields': {'issuer': 'JAKIM'}}, ['issuer'], []),
    ({'fields': {'_parse_error': 'ERROR'}}, [], ['unreadable']),
    ({'fields': {'_llm_error': 'ERROR'}}, ['verification'], ['unreadable']),
])
def test_certificate_issue_categories_remain_distinct(monkeypatch, mode, change, main_issues, feat_issues):
    monkeypatch.setenv('GLHAC_EDITION', mode)
    doc = {'doc_type': 'halal_certificate', 'filename': 'halal.txt',
           'text_full': 'Halal Certificate\nCertificate No: MUI-1234\nIssuer: MUI',
           'review_status': None, 'fields': {'cert_no': 'MUI-1234', 'issuer': 'MUI'}}
    doc.update({k: v for k, v in change.items() if k != 'fields'})
    doc['fields'].update(change.get('fields', {}))
    assert cert_verify.certificate_evidence_issues(doc) == (feat_issues if mode else main_issues)


def test_off_upload_guard_is_a_pass_through_after_on(monkeypatch):
    import asyncio
    calls = []
    async def downstream(scope, receive, send):
        calls.append(scope['path'])
    guard = main._UploadMemoryGuardMiddleware(downstream)
    monkeypatch.setenv('GLHAC_EDITION', 'preassess')
    monkeypatch.setenv('GLHAC_UPLOAD_MAX_MB', '200')
    monkeypatch.delenv('GLHAC_EDITION')
    asyncio.run(guard({'type': 'http', 'method': 'POST', 'path': '/cases/c/documents',
                      'headers': [(b'content-length', b'999999999')]}, None, None))
    assert calls == ['/cases/c/documents']


def test_off_authenticated_upload_keeps_main_validation_order(monkeypatch):
    from fastapi import HTTPException
    monkeypatch.delenv('GLHAC_EDITION', raising=False)
    with pytest.raises(HTTPException) as caught:
        main._validate_upload('!' * 16, None, max_bytes=1)
    assert caught.value.status_code == 400
    assert caught.value.detail == {'code': 'BAD_UPLOAD'}
    with pytest.raises(HTTPException) as caught:
        main._validate_upload('!' * 16, None, max_bytes=1, public=True)
    assert caught.value.status_code == 413
    assert caught.value.detail == {'code': 'UPLOAD_TOO_LARGE', 'max_bytes': 1}


@contextmanager
def _running_worker(monkeypatch, name):
    """Synchronize each mode change with a live worker blocked in queue.get()."""
    waiting = threading.Event()
    stop = object()
    errors = []

    class WorkerQueue(queue.Queue):
        def get(self, *args, **kwargs):
            waiting.set()
            item = super().get(*args, **kwargs)
            waiting.clear()
            if item is stop:
                self.task_done()
                raise StopIteration
            return item

    work = WorkerQueue()
    inflight = set()
    monkeypatch.setattr(main, f'_{name}_q', work)
    monkeypatch.setattr(main, f'_{name}_inflight', inflight)
    monkeypatch.setattr(main, f'_{name}_lock', threading.Lock())
    monkeypatch.setenv('GLHAC_EDITION', '')

    def run():
        try:
            getattr(main, f'_{name}_worker')()
        except StopIteration:
            pass
        except BaseException as exc:
            errors.append(exc)

    thread = threading.Thread(target=run, daemon=True)

    def process(mode, item, document_id):
        assert waiting.wait(5), f'{name} worker did not wait for its next item: {errors}'
        assert thread.is_alive(), errors
        monkeypatch.setenv('GLHAC_EDITION', mode)
        inflight.add(document_id)
        work.put(item)
        # Bound the wait so a dead worker or missing task_done fails instead of hanging CI.
        with work.all_tasks_done:
            assert work.all_tasks_done.wait_for(lambda: work.unfinished_tasks == 0, timeout=5), errors
        work.join()
        assert thread.is_alive(), errors
        assert not inflight

    thread.start()
    try:
        yield process
    finally:
        work.put(stop)
        thread.join(5)
        assert not thread.is_alive(), f'{name} worker did not stop'
        assert not errors, errors


@pytest.mark.parametrize('name', ['autoparse', 'verify'])
@pytest.mark.parametrize('fail', [False, True], ids=['success', 'failure'])
def test_same_worker_switches_off_on_off_per_item(monkeypatch, name, fail):
    from app.routers import preassess_edition

    state = dict(queued=0, done=0, failed=0)
    if name == 'autoparse':
        state.update(running=None, dropped=0)
    monkeypatch.setattr(main, f'_{name}_state', state)
    with main.SessionLocal() as db:
        case = models.CaseApplication(org_id='org_demo', company_name='Worker mode switch', status='onboarding')
        db.add(case)
        db.flush()
        docs = [models.DocumentAsset(case_id=case.case_id, filename=f'mode-{i}.txt',
                                    doc_type='other', content_b64='ZXZpZGVuY2U=', fields={})
                for i in range(3)]
        db.add_all(docs)
        db.commit()
        case_id = case.case_id
        document_ids = [d.document_id for d in docs]

    calls, resumed, marked, imports = [], [], [], []
    real_mark_failed = main._autoparse_mark_failed

    def mark_failed(db, document_id, case_id):
        marked.append(document_id)
        return real_mark_failed(db, document_id, case_id)

    def handle(db, doc, case, **kwargs):
        calls.append((doc.document_id, kwargs))
        if fail:
            raise RuntimeError('deliberate worker failure')

    def resume(cid):
        assert not getattr(main, f'_{name}_inflight')
        assert getattr(main, f'_{name}_q').unfinished_tasks == 1
        if name == 'autoparse':
            assert state['running'] is None
        resumed.append(cid)

    # Observe even cached imports: OFF must never enter the edition-only branch.
    import builtins
    real_import = builtins.__import__

    def observe_import(module_name, *args, **kwargs):
        if module_name == 'routers.preassess_edition':
            imports.append(module_name)
        return real_import(module_name, *args, **kwargs)

    monkeypatch.setattr(builtins, '__import__', observe_import)
    monkeypatch.setattr(main, '_autoparse_mark_failed', mark_failed)
    monkeypatch.setattr(main, '_reprocess_doc' if name == 'autoparse' else '_verify_doc', handle)
    monkeypatch.setattr(preassess_edition, 'resume_requested_submissions', resume)
    actor = {'actor_role': 'applicant', 'actor_id': 'runtime-actor'}
    with _running_worker(monkeypatch, name) as process:
        for i, (mode, did) in enumerate(zip(('', 'preassess', ''), document_ids)):
            # Both OFF items carry an actor tuple, including one after ON processing.
            item = (did, True, actor) if name == 'autoparse' else did
            process(mode, item, did)
            expected_kwargs = {'keep_doc_type': True} if name == 'autoparse' else {}
            if name == 'autoparse' and mode:
                expected_kwargs.update(actor)
            assert calls[-1] == (did, expected_kwargs)
            assert len(calls) == i + 1
            assert resumed == ([case_id] if i >= 1 else [])
            assert len(imports) == int(i >= 1)
            assert marked == ([document_ids[1]] if name == 'autoparse' and fail and i >= 1 else [])
            assert state['failed'] == (i + 1 if fail else 0)
            assert state['done'] == (0 if fail else i + 1)
            with main.SessionLocal() as db:
                doc = db.get(models.DocumentAsset, did)
                if name == 'autoparse' and fail and mode:
                    assert doc.fields['_parse_error'] == 'AUTOPARSE_FAILED'
                    assert doc.confidence == 0.0
                else:
                    assert '_parse_error' not in doc.fields
                    assert doc.confidence is None
