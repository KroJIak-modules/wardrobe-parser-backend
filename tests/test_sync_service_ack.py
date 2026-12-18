from __future__ import annotations

from app.services.catalog import sync_job_service
from app.services.catalog.sync_job_service import SyncJobService


def test_ack_service_job_sends_cursor(monkeypatch) -> None:
    calls: list[tuple[str, dict | None, tuple | None]] = []

    def fake_post(url: str, params: dict | None = None, timeout=None):
        calls.append((url, params, timeout))
        return object()

    monkeypatch.setattr(sync_job_service.requests, "post", fake_post)

    SyncJobService._ack_service_job("/jobs/abc/ack", cursor=42)
    SyncJobService._ack_service_job("/jobs/abc/ack")

    assert calls[0][0].endswith("/api/v1/sync/jobs/abc/ack")
    assert calls[0][1] == {"cursor": 42}
    assert calls[1][1] is None


def test_ack_service_job_ignores_transport_failure(monkeypatch) -> None:
    def fake_post(*args, **kwargs):
        raise sync_job_service.requests.ConnectionError("service down")

    monkeypatch.setattr(sync_job_service.requests, "post", fake_post)

    SyncJobService._ack_service_job("/jobs/abc/ack")
