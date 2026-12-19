from __future__ import annotations

from uuid import uuid4

import requests

from app.api.v1.sources import _source_payload
from app.core.database import SessionLocal
from app.core.exceptions import ValidationError
from app.models import AdminUiSettings, ProductListing, Source, SourceSetting, SourceSyncState, SyncJob, SyncJobSourceRun
from app.services.catalog.sync_error_humanizer import humanize_probe_failure, humanize_sync_error
from app.services.catalog.sync_job_service import SyncJobService


def test_humanize_sync_error_has_no_trailing_period() -> None:
    assert humanize_sync_error("backend_restarted", "backend_restarted") == (
        "Синхронизация прервалась из-за перезапуска сервера"
    )
    assert humanize_sync_error("Синхронизация прервалась из-за перезапуска сервера.") == (
        "Синхронизация прервалась из-за перезапуска сервера"
    )
    assert not humanize_sync_error("service api unavailable: ChunkedEncodingError").endswith(".")


def test_humanize_sync_error_translates_service_connection_failure() -> None:
    raw = (
        "HTTPConnectionPool(host='service', port=8000): Max retries exceeded with url: /api/v1/sync/jobs/123 "
        "(Caused by NewConnectionError(\"HTTPConnection(host='service', port=8000): "
        "Failed to establish a new connection: [Errno 111] Connection refused\"))"
    )
    assert humanize_sync_error(raw) == "Сервис синхронизации временно недоступен. Попробуй повторить запуск позже"


def test_humanize_sync_error_translates_source_access_block() -> None:
    assert humanize_sync_error("storefront_blocked: Cloudflare captcha") == (
        "Сайт источника требует пройти проверку Cloudflare или капчу. Попробуй повторить позже"
    )


def test_humanize_sync_error_translates_source_configuration_failure() -> None:
    assert humanize_sync_error("Missing source.config.strategy_sequence") == (
        "Настройки источника требуют проверки. Синхронизация этого источника не выполнена"
    )


def test_sync_job_passes_saved_urls_for_manual_source(monkeypatch) -> None:
    db = SessionLocal()
    source_key = f"manual-sync-{uuid4().hex[:10]}.example"
    try:
        source = Source(
            key=source_key,
            name=source_key,
            base_url=f"https://{source_key}",
            base_url_normalized=source_key,
            adapter_key="demo__v1",
            parser_config={"mode": "manual"},
        )
        db.add(source)
        db.flush()
        db.add(SourceSetting(source_id=int(source.id), is_enabled=True, is_sync_enabled=True))
        db.add_all(
            [
                ProductListing(
                    source_id=int(source.id),
                    url="https://example.test/product-b",
                    url_normalized="example.test/product-b",
                    host_normalized="example.test",
                    source_title="B",
                ),
                ProductListing(
                    source_id=int(source.id),
                    url="https://example.test/product-a",
                    url_normalized="example.test/product-a",
                    host_normalized="example.test",
                    source_title="A",
                ),
            ]
        )
        db.commit()

        class Response:
            def raise_for_status(self):
                return None

            def json(self):
                return {"job_id": "service-job", "status": "queued"}

        captured: dict = {}
        monkeypatch.setattr(requests, "post", lambda *args, **kwargs: captured.update(kwargs.get("json") or {}) or Response())

        SyncJobService(db).start_job(triggered_by_admin_user_id=None, source_keys=[source_key], trigger_kind="manual")

        assert captured["sources"] == [source_key]
        assert captured["candidate_urls_by_source"] == {
            source_key: ["https://example.test/product-a", "https://example.test/product-b"],
        }
    finally:
        db.query(ProductListing).filter(ProductListing.source_id == int(source.id)).delete(synchronize_session=False)
        db.query(SourceSetting).filter(SourceSetting.source_id == int(source.id)).delete(synchronize_session=False)
        db.query(SourceSyncState).filter(SourceSyncState.source_id == int(source.id)).delete(synchronize_session=False)
        db.query(Source).filter(Source.key == source_key).delete(synchronize_session=False)
        db.commit()
        db.close()


def test_scheduled_sync_includes_manual_sources_with_saved_urls(monkeypatch) -> None:
    db = SessionLocal()
    source_key = f"scheduled-manual-{uuid4().hex[:10]}.example"
    try:
        source = Source(
            key=source_key,
            name=source_key,
            base_url=f"https://{source_key}",
            base_url_normalized=source_key,
            adapter_key="demo__v1",
            parser_config={"mode": "manual"},
        )
        db.add(source)
        db.flush()
        db.add(SourceSetting(source_id=int(source.id), is_enabled=True, is_sync_enabled=True))
        db.add(
            ProductListing(
                source_id=int(source.id),
                url="https://example.test/scheduled-product",
                url_normalized="example.test/scheduled-product",
                host_normalized="example.test",
                source_title="Scheduled product",
            )
        )
        db.commit()

        class Response:
            def raise_for_status(self):
                return None

            def json(self):
                return {"job_id": "service-job", "status": "queued"}

        captured: dict = {}
        monkeypatch.setattr(requests, "post", lambda *args, **kwargs: captured.update(kwargs.get("json") or {}) or Response())

        SyncJobService(db).start_job(triggered_by_admin_user_id=None, trigger_kind="scheduled")

        assert source_key in captured["sources"]
        assert captured["candidate_urls_by_source"][source_key] == ["https://example.test/scheduled-product"]
    finally:
        db.query(ProductListing).filter(ProductListing.source_id == int(source.id)).delete(synchronize_session=False)
        db.query(SourceSetting).filter(SourceSetting.source_id == int(source.id)).delete(synchronize_session=False)
        db.query(SourceSyncState).filter(SourceSyncState.source_id == int(source.id)).delete(synchronize_session=False)
        db.query(Source).filter(Source.key == source_key).delete(synchronize_session=False)
        db.commit()
        db.close()


def test_sync_job_start_returns_human_message_when_service_unavailable(monkeypatch) -> None:
    db = SessionLocal()
    source_key = f"start-sync-{uuid4().hex[:10]}.example"
    try:
        source = Source(
            key=source_key,
            name=source_key,
            base_url=f"https://{source_key}",
            base_url_normalized=source_key,
            adapter_key="demo__v1",
            parser_config={"mode": "auto"},
        )
        db.add(source)
        db.flush()
        db.add(SourceSetting(source_id=int(source.id), is_enabled=True, is_sync_enabled=True))
        db.commit()

        def _raise_unavailable(*args, **kwargs):
            raise requests.ConnectionError(
                "HTTPConnectionPool(host='service', port=8000): Max retries exceeded with url: /api/v1/sync/jobs"
            )

        monkeypatch.setattr(requests, "post", _raise_unavailable)

        try:
            SyncJobService(db).start_job(triggered_by_admin_user_id=None, source_keys=[source_key], trigger_kind="manual")
        except ValidationError as exc:
            assert str(exc) == "Сервис синхронизации временно недоступен. Попробуй повторить запуск позже"
        else:
            raise AssertionError("ValidationError not raised")
    finally:
        db.query(SourceSetting).filter(SourceSetting.source_id == int(source.id)).delete(synchronize_session=False)
        db.query(SourceSyncState).filter(SourceSyncState.source_id == int(source.id)).delete(synchronize_session=False)
        db.query(Source).filter(Source.key == source_key).delete(synchronize_session=False)
        db.commit()
        db.close()


def test_source_payload_hides_technical_last_error_message() -> None:
    db = SessionLocal()
    source_key = f"source-error-{uuid4().hex[:10]}.example"
    try:
        source = Source(
            key=source_key,
            name=source_key,
            base_url=f"https://{source_key}",
            base_url_normalized=source_key,
            adapter_key="demo__v1",
            parser_config={"mode": "auto"},
        )
        db.add(source)
        db.flush()
        setting = SourceSetting(source_id=int(source.id), is_enabled=True, is_sync_enabled=True)
        sync_state = SourceSyncState(
            source_id=int(source.id),
            last_sync_status="failed",
            last_error_code="connectionerror",
            last_error_message=(
                "HTTPConnectionPool(host='service', port=8000): Max retries exceeded with url: /api/v1/sync/jobs/123 "
                "(Caused by NewConnectionError(\"HTTPConnection(host='service', port=8000): "
                "Failed to establish a new connection: [Errno 111] Connection refused\"))"
            ),
        )
        db.add(setting)
        db.add(sync_state)
        db.flush()
        source.setting = setting
        source.sync_state = sync_state

        payload = _source_payload(source, {})

        assert payload["last_error_message"] == "Сервис синхронизации временно недоступен. Попробуй повторить запуск позже"
    finally:
        db.rollback()
        db.close()


def test_sync_job_serialize_hides_technical_error_message() -> None:
    db = SessionLocal()
    job_id: int | None = None
    try:
        job = SyncJob(
            trigger_kind="manual",
            status="failed",
            total_sources=1,
            processed_sources=1,
            products_seen=0,
            products_applied=0,
            error_message=(
                "HTTPConnectionPool(host='service', port=8000): Max retries exceeded with url: /api/v1/sync/jobs/123 "
                "(Caused by NewConnectionError(\"HTTPConnection(host='service', port=8000): "
                "Failed to establish a new connection: [Errno 111] Connection refused\"))"
            ),
        )
        db.add(job)
        db.commit()
        job_id = int(job.id)

        payload = SyncJobService(db).serialize_job(int(job.id))

        assert payload["error"] == "Сервис синхронизации временно недоступен. Попробуй повторить запуск позже"
    finally:
        if job_id is not None:
            db.query(SyncJob).filter(SyncJob.id == job_id).delete(synchronize_session=False)
            db.commit()
        db.close()


def test_completed_job_exposes_source_product_issues_as_warnings() -> None:
    db = SessionLocal()
    source_key = f"sync-warning-{uuid4().hex[:10]}.example"
    job_id: int | None = None
    source_id: int | None = None
    try:
        source = Source(
            key=source_key,
            name=source_key,
            base_url=f"https://{source_key}",
            base_url_normalized=source_key,
            adapter_key="demo__v1",
            parser_config={"mode": "auto"},
        )
        db.add(source)
        db.flush()
        source_id = int(source.id)
        job = SyncJob(
            trigger_kind="manual",
            status="completed",
            total_sources=1,
            processed_sources=1,
            products_seen=5,
            products_applied=5,
        )
        db.add(job)
        db.flush()
        job_id = int(job.id)
        db.add(
            SyncJobSourceRun(
                sync_job_id=job_id,
                source_id=source_id,
                status="completed",
                products_received=5,
                products_applied=5,
                failed_products=2,
                issue_counts={"missing_price": 2},
            )
        )
        db.commit()

        payload = SyncJobService(db).serialize_job(job_id)

        assert payload["status"] == "completed"
        assert payload["failed_products"] == 0
        assert payload["warning_products"] == 2
        assert payload["current_source_name"] is None
        assert payload["source_issues"] == [
            {
                "source_id": str(source_id),
                "source_name": source_key,
                "kind": "product_validation",
                "title": "Часть товаров сохранена как недоступная: в данных не хватает обязательной информации",
                "affected_products": 2,
                "reasons": [{"code": "missing_price", "label": "не указана цена", "count": 2}],
            }
        ]
    finally:
        if job_id is not None:
            db.query(SyncJobSourceRun).filter(SyncJobSourceRun.sync_job_id == job_id).delete(synchronize_session=False)
            db.query(SyncJob).filter(SyncJob.id == job_id).delete(synchronize_session=False)
        if source_id is not None:
            db.query(SourceSetting).filter(SourceSetting.source_id == source_id).delete(synchronize_session=False)
            db.query(SourceSyncState).filter(SourceSyncState.source_id == source_id).delete(synchronize_session=False)
            db.query(Source).filter(Source.id == source_id).delete(synchronize_session=False)
        db.commit()
        db.close()


def test_skipped_source_is_reported_as_warning_not_failure() -> None:
    """Источник под паролем — предупреждение: задание не должно падать из-за него."""
    db = SessionLocal()
    source_key = f"sync-skipped-{uuid4().hex[:10]}.example"
    job_id: int | None = None
    source_id: int | None = None
    try:
        source = Source(
            key=source_key,
            name=source_key,
            base_url=f"https://{source_key}",
            base_url_normalized=source_key,
            adapter_key="demo__v1",
            parser_config={"mode": "auto"},
        )
        db.add(source)
        db.flush()
        source_id = int(source.id)
        job = SyncJob(
            trigger_kind="manual",
            status="completed",
            total_sources=1,
            processed_sources=1,
            products_seen=0,
            products_applied=0,
        )
        db.add(job)
        db.flush()
        job_id = int(job.id)
        db.add(
            SyncJobSourceRun(
                sync_job_id=job_id,
                source_id=source_id,
                status="skipped",
                error_code="source_password_required",
                error_message="storefront_password_gate:storefront_password_gate",
            )
        )
        db.commit()

        payload = SyncJobService(db).serialize_job(job_id)

        assert payload["status"] == "completed"
        assert payload["source_issues"] == [
            {
                "source_id": str(source_id),
                "source_name": source_key,
                "kind": "source_password_required",
                "title": "Витрина источника закрыта паролем: товары этого источника не обновлялись",
                "affected_products": 0,
                "reasons": [],
            }
        ]
    finally:
        if job_id is not None:
            db.query(SyncJobSourceRun).filter(SyncJobSourceRun.sync_job_id == job_id).delete(synchronize_session=False)
            db.query(SyncJob).filter(SyncJob.id == job_id).delete(synchronize_session=False)
        if source_id is not None:
            db.query(SourceSetting).filter(SourceSetting.source_id == source_id).delete(synchronize_session=False)
            db.query(SourceSyncState).filter(SourceSyncState.source_id == source_id).delete(synchronize_session=False)
            db.query(Source).filter(Source.id == source_id).delete(synchronize_session=False)
        db.commit()
        db.close()


def test_processing_a_skipped_source_does_not_break_the_run() -> None:
    """Источник, пропущенный из-за пароля, не должен ронять задание."""
    db = SessionLocal()
    source_key = f"sync-skipped-event-{uuid4().hex[:10]}.example"
    job_id: int | None = None
    source_id: int | None = None
    try:
        source = Source(
            key=source_key,
            name=source_key,
            base_url=f"https://{source_key}",
            base_url_normalized=source_key,
            adapter_key="demo__v1",
            parser_config={"mode": "auto"},
        )
        db.add(source)
        db.flush()
        source_id = int(source.id)
        job = SyncJob(trigger_kind="scheduled", status="running", total_sources=2, processed_sources=1)
        db.add(job)
        db.flush()
        job_id = int(job.id)
        db.commit()

        SyncJobService._process_source_finished(
            db,
            backend_job_id=job_id,
            source_key=source_key,
            status_value="skipped",
            error_code="source_password_required",
            error_message="storefront_password_gate:storefront_password_gate",
        )
        db.commit()

        source_run = db.query(SyncJobSourceRun).filter(SyncJobSourceRun.sync_job_id == job_id).one()
        assert source_run.status == "skipped"
        assert source_run.error_code == "source_password_required"
        assert source_run.error_message == "Витрина источника закрыта паролем: товары этого источника не обновлялись"

        payload = SyncJobService(db).serialize_job(job_id)
        assert payload["status"] == "running"
        assert payload["processed_sources"] == 2
        assert [issue["kind"] for issue in payload["source_issues"]] == ["source_password_required"]
    finally:
        if job_id is not None:
            db.query(SyncJobSourceRun).filter(SyncJobSourceRun.sync_job_id == job_id).delete(synchronize_session=False)
            db.query(SyncJob).filter(SyncJob.id == job_id).delete(synchronize_session=False)
        if source_id is not None:
            db.query(SourceSetting).filter(SourceSetting.source_id == source_id).delete(synchronize_session=False)
            db.query(SourceSyncState).filter(SourceSyncState.source_id == source_id).delete(synchronize_session=False)
            db.query(Source).filter(Source.id == source_id).delete(synchronize_session=False)
        db.commit()
        db.close()


def test_running_job_exposes_current_source_name() -> None:
    db = SessionLocal()
    source_key = f"sync-running-{uuid4().hex[:10]}.example"
    job_id: int | None = None
    source_id: int | None = None
    try:
        source = Source(
            key=source_key,
            name=source_key,
            base_url=f"https://{source_key}",
            base_url_normalized=source_key,
            adapter_key="demo__v1",
            parser_config={"mode": "auto"},
        )
        db.add(source)
        db.flush()
        source_id = int(source.id)
        job = SyncJob(
            trigger_kind="manual",
            status="running",
            total_sources=1,
            processed_sources=0,
        )
        db.add(job)
        db.flush()
        job_id = int(job.id)
        db.add(SyncJobSourceRun(sync_job_id=job_id, source_id=source_id, status="running"))
        db.commit()

        payload = SyncJobService(db).serialize_job(job_id)

        assert payload["current_source_name"] == source_key
    finally:
        if job_id is not None:
            db.query(SyncJobSourceRun).filter(SyncJobSourceRun.sync_job_id == job_id).delete(synchronize_session=False)
            db.query(SyncJob).filter(SyncJob.id == job_id).delete(synchronize_session=False)
        if source_id is not None:
            db.query(SourceSetting).filter(SourceSetting.source_id == source_id).delete(synchronize_session=False)
            db.query(SourceSyncState).filter(SourceSyncState.source_id == source_id).delete(synchronize_session=False)
            db.query(Source).filter(Source.id == source_id).delete(synchronize_session=False)
        db.commit()
        db.close()


def test_failed_source_count_sees_only_failed_sources() -> None:
    """Запуск с упавшим источником должен называть его в итогах."""
    db = SessionLocal()
    source_key = f"sync-failed-count-{uuid4().hex[:10]}.example"
    job_id: int | None = None
    source_id: int | None = None
    try:
        source = Source(
            key=source_key,
            name=source_key,
            base_url=f"https://{source_key}",
            base_url_normalized=source_key,
            adapter_key="demo__v1",
            parser_config={"mode": "auto"},
        )
        db.add(source)
        db.flush()
        source_id = int(source.id)
        job = SyncJob(trigger_kind="manual", status="completed", total_sources=2)
        db.add(job)
        db.flush()
        job_id = int(job.id)
        db.add(SyncJobSourceRun(sync_job_id=job_id, source_id=source_id, status="failed"))
        db.add(SyncJobSourceRun(sync_job_id=job_id, source_id=source_id, status="completed"))
        db.commit()

        assert SyncJobService._failed_source_count(db, job_id) == 1
    finally:
        if job_id is not None:
            db.query(SyncJobSourceRun).filter(SyncJobSourceRun.sync_job_id == job_id).delete(synchronize_session=False)
            db.query(SyncJob).filter(SyncJob.id == job_id).delete(synchronize_session=False)
        if source_id is not None:
            db.query(Source).filter(Source.id == source_id).delete(synchronize_session=False)
        db.commit()
        db.close()


def test_job_serialization_exposes_persisted_activity() -> None:
    db = SessionLocal()
    job_id: int | None = None
    try:
        job = SyncJob(
            trigger_kind="manual",
            status="queued",
            total_sources=1,
            current_stage_code="queued",
            current_stage_label="Запуск принят",
            current_stage_detail="Подготавливаем очередь источников",
        )
        db.add(job)
        db.commit()
        job_id = int(job.id)

        payload = SyncJobService(db).serialize_job(job_id)

        assert payload["current_stage"] == {
            "code": "queued",
            "label": "Запуск принят",
            "detail": "Подготавливаем очередь источников",
            "updated_at": None,
        }
    finally:
        if job_id is not None:
            db.query(SyncJob).filter(SyncJob.id == job_id).delete(synchronize_session=False)
            db.commit()
        db.close()


def test_running_source_overrides_stale_completion_activity() -> None:
    db = SessionLocal()
    source_key = f"sync-active-{uuid4().hex[:10]}.example"
    job_id: int | None = None
    source_id: int | None = None
    try:
        source = Source(
            key=source_key,
            name=source_key,
            base_url=f"https://{source_key}",
            base_url_normalized=source_key,
            adapter_key="demo__v1",
            parser_config={"mode": "auto"},
        )
        db.add(source)
        db.flush()
        source_id = int(source.id)
        job = SyncJob(
            trigger_kind="manual",
            status="running",
            total_sources=2,
            processed_sources=1,
            current_stage_code="source_done",
            current_stage_label="Источник обработан",
            current_stage_detail="Сохраняем результаты",
        )
        db.add(job)
        db.flush()
        job_id = int(job.id)
        db.add(SyncJobSourceRun(sync_job_id=job_id, source_id=source_id, status="running"))
        db.commit()

        payload = SyncJobService(db).serialize_job(job_id)

        assert payload["current_source_name"] == source_key
        assert payload["current_stage"]["code"] == "source_active"
        assert payload["current_stage"]["label"] == "Обрабатываем товары текущего источника"
    finally:
        if job_id is not None:
            db.query(SyncJobSourceRun).filter(SyncJobSourceRun.sync_job_id == job_id).delete(synchronize_session=False)
            db.query(SyncJob).filter(SyncJob.id == job_id).delete(synchronize_session=False)
        if source_id is not None:
            db.query(SourceSetting).filter(SourceSetting.source_id == source_id).delete(synchronize_session=False)
            db.query(SourceSyncState).filter(SourceSyncState.source_id == source_id).delete(synchronize_session=False)
            db.query(Source).filter(Source.id == source_id).delete(synchronize_session=False)
        db.commit()
        db.close()


def test_failed_job_does_not_expose_stale_running_source() -> None:
    db = SessionLocal()
    source_key = f"sync-failed-{uuid4().hex[:10]}.example"
    job_id: int | None = None
    source_id: int | None = None
    try:
        source = Source(
            key=source_key,
            name=source_key,
            base_url=f"https://{source_key}",
            base_url_normalized=source_key,
            adapter_key="demo__v1",
            parser_config={"mode": "auto"},
        )
        db.add(source)
        db.flush()
        source_id = int(source.id)
        job = SyncJob(trigger_kind="manual", status="failed", total_sources=1)
        db.add(job)
        db.flush()
        job_id = int(job.id)
        db.add(SyncJobSourceRun(sync_job_id=job_id, source_id=source_id, status="running"))
        db.commit()

        payload = SyncJobService(db).serialize_job(job_id)

        assert payload["current_source_name"] is None
        assert payload["current_stage"]["code"] == "failed"
    finally:
        if job_id is not None:
            db.query(SyncJobSourceRun).filter(SyncJobSourceRun.sync_job_id == job_id).delete(synchronize_session=False)
            db.query(SyncJob).filter(SyncJob.id == job_id).delete(synchronize_session=False)
        if source_id is not None:
            db.query(SourceSetting).filter(SourceSetting.source_id == source_id).delete(synchronize_session=False)
            db.query(SourceSyncState).filter(SourceSyncState.source_id == source_id).delete(synchronize_session=False)
            db.query(Source).filter(Source.id == source_id).delete(synchronize_session=False)
        db.commit()
        db.close()


def test_humanize_probe_failure_covers_distinct_failure_modes() -> None:
    assert "Cloudflare или капчу" in humanize_probe_failure("source_captcha")
    assert "заблокировал доступ с нашего сервера" in humanize_probe_failure("source_ip_blocked")
    assert "войти в аккаунт" in humanize_probe_failure("source_login_required")
    assert "ограничил частоту запросов" in humanize_probe_failure("source_rate_limited")
    assert "не найден или уже удалён" in humanize_probe_failure("product_not_found:https://example.com/item")
    assert "изменил разметку" in humanize_probe_failure("product_jsonld_not_found")
    assert "название или цену" in humanize_probe_failure("product_price_not_found")
    assert "временно недоступен" in humanize_probe_failure("503 Server Error: Service Unavailable")
    assert "ограничил автоматический доступ" in humanize_probe_failure("403 Client Error: Forbidden")


def test_humanize_sync_error_separates_source_unavailable_from_service_unavailable() -> None:
    assert humanize_sync_error(
        "HTTPConnectionPool(host='www.grailed.com', port=443): Max retries exceeded (Caused by NameResolutionError)"
    ) == "Сайт источника временно недоступен. Попробуй повторить позже"
    assert humanize_sync_error("service api unavailable: ChunkedEncodingError") == (
        "Сервис синхронизации временно недоступен. Попробуй повторить запуск позже"
    )


def test_scheduled_job_updates_auto_sync_status_and_retries_after_failure() -> None:
    from datetime import datetime, timedelta, timezone

    db = SessionLocal()
    job_id: int | None = None
    entity = db.query(AdminUiSettings).filter(AdminUiSettings.id == 1).one_or_none()
    if entity is None:
        entity = AdminUiSettings(id=1, auto_sync_period_minutes=60)
        db.add(entity)
        db.flush()
    previous = (
        entity.auto_sync_last_started_at,
        entity.auto_sync_last_finished_at,
        entity.auto_sync_last_status,
        entity.auto_sync_last_error,
        entity.auto_sync_next_run_at,
    )
    try:
        now = datetime.now(timezone.utc)
        job = SyncJob(
            trigger_kind="scheduled",
            status="failed",
            total_sources=1,
            finished_at=now,
            error_message="Сервис синхронизации временно недоступен. Попробуй повторить запуск позже",
        )
        db.add(job)
        db.flush()
        job_id = int(job.id)
        entity.auto_sync_last_started_at = now - timedelta(minutes=5)
        entity.auto_sync_last_finished_at = None
        entity.auto_sync_last_status = "started"
        entity.auto_sync_last_error = None
        entity.auto_sync_next_run_at = now + timedelta(hours=12)
        db.commit()

        SyncJobService._sync_auto_sync_status_from_job(db, job, error_message=job.error_message)
        db.commit()
        db.refresh(entity)

        assert entity.auto_sync_last_status == "failed"
        assert entity.auto_sync_last_finished_at is not None
        assert entity.auto_sync_last_error == job.error_message
        assert entity.auto_sync_next_run_at is not None
        assert entity.auto_sync_next_run_at >= now + timedelta(minutes=59)
        assert entity.auto_sync_next_run_at <= now + timedelta(minutes=61)

        # Retry must never be scheduled later than the next regular run.
        job.status = "failed"
        job.finished_at = now
        job.error_message = "Сервис синхронизации временно недоступен. Попробуй повторить запуск позже"
        regular_next = now + timedelta(minutes=10)
        entity.auto_sync_next_run_at = regular_next
        SyncJobService._sync_auto_sync_status_from_job(db, job, error_message=job.error_message)
        db.commit()
        db.refresh(entity)
        assert entity.auto_sync_next_run_at == regular_next

        job.status = "completed"
        job.finished_at = now + timedelta(minutes=1)
        job.error_message = None
        SyncJobService._sync_auto_sync_status_from_job(db, job, error_message=None)
        db.commit()
        db.refresh(entity)

        assert entity.auto_sync_last_status == "completed"
        assert entity.auto_sync_last_error is None
    finally:
        if job_id is not None:
            db.query(SyncJob).filter(SyncJob.id == job_id).delete(synchronize_session=False)
        if entity is not None:
            (
                entity.auto_sync_last_started_at,
                entity.auto_sync_last_finished_at,
                entity.auto_sync_last_status,
                entity.auto_sync_last_error,
                entity.auto_sync_next_run_at,
            ) = previous
        db.commit()
        db.close()
