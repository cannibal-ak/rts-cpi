"""The ingestion -> alerts dispatch, for airline and ferry (CFL) jobs.

commit_job runs against stubs (no DB, no broker): the job and every persistence
helper are replaced, and evaluate_tenant_task.apply_async is captured rather
than sent. What is checked is only the dispatch decision after a successful
commit:
  * AIRLINE jobs dispatch exactly as before (any tenant; the task gates);
  * CFL jobs dispatch for a tenant alerting reads as a ferry source (FJL);
  * CFL jobs of any other tenant, and other domains, dispatch nothing;
  * a failing dispatch never fails the commit.

Run (throwaway copy inside cpi-api-1):
    pytest tests/services/test_alert_ingestion_hook.py -q
"""
import uuid
from datetime import date
from types import SimpleNamespace

import pytest

from app.ingestion.service import IngestionService
from app.tasks import alerts_eval


class _DB:
    def commit(self): pass
    def refresh(self, _obj): pass
    def flush(self): pass
    def rollback(self): pass


def _commit(monkeypatch, domain, tenant_code, *, raise_on_dispatch=False):
    calls = []

    def fake_apply_async(args=None, countdown=None, **_kw):
        if raise_on_dispatch:
            raise RuntimeError("broker down")
        calls.append({"args": args, "countdown": countdown})

    monkeypatch.setattr(alerts_eval.evaluate_tenant_task, "apply_async", fake_apply_async)
    job = SimpleNamespace(
        id=uuid.uuid4(), tenant_id=uuid.uuid4(), tenant_code=tenant_code,
        domain=domain, status="VALIDATED", file_date=date(2026, 5, 22),
        committed_at=None, error_message=None,
    )
    svc = IngestionService(_DB())
    monkeypatch.setattr(svc, "_require_admin", lambda payload: uuid.uuid4())
    monkeypatch.setattr(svc, "_get_job", lambda job_id: job)
    monkeypatch.setattr(svc, "_find_prior_committed", lambda j: None)
    monkeypatch.setattr(svc, "_insert_facts", lambda j: 7)
    monkeypatch.setattr(svc, "_audit", lambda **kw: None)
    result = svc.commit_job(job.id, {"roles": ["TENANT_ADMIN"]})
    assert result.rows_inserted == 7 and job.status == "COMMITTED"
    return job, calls


def test_airline_job_dispatches_as_before(monkeypatch):
    job, calls = _commit(monkeypatch, "AIRLINE", "WM")
    assert calls == [{"args": [str(job.tenant_id), "WM", "2026-05-22"], "countdown": 5}]


def test_cfl_job_dispatches_for_the_ferry_tenant(monkeypatch):
    job, calls = _commit(monkeypatch, "CFL", "FJL")
    assert calls == [{"args": [str(job.tenant_id), "FJL", "2026-05-22"], "countdown": 5}]


@pytest.mark.parametrize("domain,code", [("CFL", "XYZ"), ("VELOCITY", "FJL"),
                                         ("VELOCITY", "WM")])
def test_other_jobs_dispatch_nothing(monkeypatch, domain, code):
    _job, calls = _commit(monkeypatch, domain, code)
    assert calls == []


def test_dispatch_failure_never_fails_the_commit(monkeypatch):
    _job, calls = _commit(monkeypatch, "CFL", "FJL", raise_on_dispatch=True)
    assert calls == []
