from __future__ import annotations

from datetime import datetime, timedelta, timezone
from threading import Lock, Thread
import logging
import time
import requests

from sqlalchemy.orm import Session

from app.core.config import settings
from app.core.database import SessionLocal
from app.core.exceptions import ValidationError
from app.models import AdminUiSettings, SyncJob, SyncJobSourceRun
from app.repositories.catalog_products import CatalogProductRepository
from app.repositories.catalog_sources import CatalogSourceRepository
from app.repositories.catalog_sync import CatalogSyncRepository
from app.services.catalog.designer_catalog_sync_service import DesignerCatalogSyncService
from app.services.catalog.sync_error_humanizer import humanize_sync_error, normalize_sync_error_code
from app.services.catalog.product_ingest_service import ProductIngestService
from app.services.catalog.source_registry_service import SourceRegistryService
from app.services.catalog.showcase_state_cache import state_cache


LOGGER = logging.getLogger(__name__)


class SyncJobService:
    _lock = Lock()
    _service_job_ids: dict[int, str] = {}
    _poll_threads: dict[int, Thread] = {}

    def __init__(self, db: Session) -> None:
        self.db = db
        self.products = CatalogProductRepository(db)
        self.sync_repo = CatalogSyncRepository(db)
        self.source_repo = CatalogSourceRepository(db)

    @staticmethod
    def _utcnow() -> datetime:
        return datetime.now(timezone.utc)

    @staticmethod
    def _as_utc(value: datetime | None) -> datetime | None:
        if value is None:
            return None
        if value.tzinfo is None:
            return value.replace(tzinfo=timezone.utc)
        return value.astimezone(timezone.utc)

    @classmethod
    def _sync_auto_sync_status_from_job(
        cls,
        db: Session,
        job: SyncJob | None,
        *,
        error_message: str | None = None,
    ) -> None:
        if job is None:
            return
        if str(getattr(job, "trigger_kind", "") or "").strip().lower() != "scheduled":
            return
        entity = db.query(AdminUiSettings).filter(AdminUiSettings.id == 1).one_or_none()
        if entity is None:
            return
        status = cls._normalize_job_status(getattr(job, "status", None))
        finished_at = cls._as_utc(getattr(job, "finished_at", None)) or cls._utcnow()
        if status == "completed":
            entity.auto_sync_last_status = "completed"
            entity.auto_sync_last_finished_at = finished_at
            entity.auto_sync_last_error = None
        elif status == "failed":
            entity.auto_sync_last_status = "failed"
            entity.auto_sync_last_finished_at = finished_at
            message = str(error_message or getattr(job, "error_message", None) or "").strip().rstrip(".").rstrip()
            entity.auto_sync_last_error = message[:1024] or None
            # Auto-sync is never more frequent than once per hour. A retry is
            # allowed only earlier than the next regular run, never later.
            retry_at = finished_at + timedelta(minutes=60)
            current_next = cls._as_utc(getattr(entity, "auto_sync_next_run_at", None))
            if current_next is None or retry_at < current_next:
                entity.auto_sync_next_run_at = retry_at
        elif status == "canceled":
            entity.auto_sync_last_status = "canceled"
            entity.auto_sync_last_finished_at = finished_at
            entity.auto_sync_last_error = None

    @classmethod
    def _fail_running_source_runs(
        cls,
        db: Session,
        *,
        backend_job_id: int,
        error_code: str,
        error_message: str,
        finished_at: datetime | None = None,
    ) -> None:
        now = finished_at or cls._utcnow()
        runs = (
            db.query(SyncJobSourceRun)
            .filter(
                SyncJobSourceRun.sync_job_id == int(backend_job_id),
                SyncJobSourceRun.status == "running",
            )
            .all()
        )
        for run in runs:
            run.status = "failed"
            run.finished_at = now
            run.error_code = error_code
            run.error_message = error_message

    @staticmethod
    def _service_url(path: str) -> str:
        return f"{settings.service_base_url.rstrip('/')}/api/v1/sync{path}"

    @staticmethod
    def _normalize_job_status(raw: str | None) -> str:
        value = str(raw or "").strip().lower()
        if value in {"queued", "completed", "failed"}:
            return value
        if value == "running":
            return "running"
        if value == "canceled":
            return "canceled"
        return "queued"

    @staticmethod
    def _normalize_source_run_status(raw: str | None) -> str:
        value = str(raw or "").strip().lower()
        if value in {"queued", "completed", "failed", "skipped"}:
            return value
        if value == "success":
            return "completed"
        if value == "partial":
            return "completed"
        if value == "running":
            return "running"
        if value == "canceled":
            return "failed"
        return "queued"

    @staticmethod
    def _normalize_source_state_status(raw: str | None) -> str | None:
        value = str(raw or "").strip().lower()
        if value in {"success", "partial", "failed"}:
            return value
        if value == "completed":
            return "success"
        return None

    @staticmethod
    def _derive_error_code(error_message: str | None) -> str | None:
        return normalize_sync_error_code(error_message)

    @staticmethod
    def _stage_detail(*, stage_code: str | None, fields: object, source_name: str | None) -> tuple[str, str]:
        code = str(stage_code or "").strip().lower()
        values = fields if isinstance(fields, dict) else {}
        source = str(source_name or "").strip()
        labels = {
            "source_prepare": ("Подготавливаем источник", "Проверяем настройки и выбираем способ загрузки"),
            "discover_products": ("Ищем товары на витрине", "Собираем актуальный список карточек товаров"),
            "discover_done": ("Список товаров собран", "Переходим к загрузке и проверке карточек"),
            "fetch_start": ("Начинаем загрузку карточек", "Получаем данные товаров из источника"),
            "fetch_progress": ("Загружаем и проверяем товары", "Получаем цены, варианты и доступность"),
            "fetch_skip": ("Пропускаем проблемную карточку", "Остальные товары продолжают обрабатываться"),
            "export_products": ("Выгружаем товары", "Получаем карточки через экспорт источника"),
            "strategy_run": ("Проверяем сайт в браузере", "Выполняем сценарий, который нужен этому источнику"),
            "source_done": ("Источник обработан", "Сохраняем результаты и переходим к следующему источнику"),
            "source_failed": ("Источник завершился с проблемой", "Фиксируем результат и продолжаем с остальными источниками"),
        }
        title, detail = labels.get(code, ("Синхронизация выполняется", "Получаем и проверяем данные источника"))
        processed = str(values.get("processed") or "").strip()
        percentage = str(values.get("pct") or values.get("percent") or "").strip()
        progress = processed or (f"Готово {percentage}%" if percentage else "")
        if progress:
            detail = f"{detail}. {progress}"
        return title, detail

    @classmethod
    def _set_current_stage(
        cls,
        db: Session,
        *,
        backend_job_id: int,
        stage_code: str | None,
        fields: object = None,
        source_key: str | None = None,
    ) -> None:
        job = CatalogSyncRepository(db).get_job(backend_job_id)
        if job is None:
            return
        source = CatalogSourceRepository(db).get_by_key(source_key) if source_key else None
        source_name = str(getattr(source, "name", None) or source_key or "").strip() or None
        if source_name:
            job.last_source_name = source_name
        title, detail = cls._stage_detail(stage_code=stage_code, fields=fields, source_name=source_name)
        job.current_stage_code = str(stage_code or "syncing").strip().lower() or "syncing"
        job.current_stage_label = title
        job.current_stage_detail = detail
        job.current_stage_updated_at = cls._utcnow()

    @staticmethod
    def _normalize_issue_counts(raw: object) -> dict[str, int]:
        if not isinstance(raw, dict):
            return {}
        counts: dict[str, int] = {}
        for raw_code, raw_count in raw.items():
            code = str(raw_code or "").strip().lower()
            try:
                count = max(0, int(raw_count))
            except (TypeError, ValueError):
                continue
            if code and count:
                counts[code] = count
        return counts

    @staticmethod
    def _issue_label(code: str) -> str:
        labels = {
            "missing_variants": "нет доступного варианта товара",
            "missing_currency": "не указана валюта цены",
            "missing_price": "не указана цена",
            "missing_images": "нет изображения товара",
            "missing_title": "нет названия товара",
            "missing_url": "нет ссылки на товар",
            "invalid_price": "некорректная цена",
            "unavailable": "товар недоступен",
            "unknown": "не хватает обязательных данных",
        }
        return labels.get(code, "данные товара не прошли проверку")

    def _serialize_source_issues(self, job_id: int) -> tuple[int, list[dict]]:
        warning_products = 0
        issues: list[dict] = []
        for source_run in self.sync_repo.list_source_runs(sync_job_id=job_id):
            issue_counts = self._normalize_issue_counts(getattr(source_run, "issue_counts", {}))
            failed_products = max(0, int(getattr(source_run, "failed_products", 0) or 0))
            accounted_products = sum(issue_counts.values())
            unclassified_products = max(0, failed_products - accounted_products)
            if unclassified_products:
                issue_counts["unknown"] = issue_counts.get("unknown", 0) + unclassified_products

            source_status = self._normalize_source_run_status(getattr(source_run, "status", None))
            error_code = normalize_sync_error_code(
                getattr(source_run, "error_message", None),
                getattr(source_run, "error_code", None),
            )
            error_message = humanize_sync_error(
                getattr(source_run, "error_message", None),
                getattr(source_run, "error_code", None),
            )
            is_source_failure = source_status == "failed"
            # Пропущенный источник (например, витрина под паролем) — это
            # предупреждение: он не роняет синхронизацию, но о нём нужно
            # сказать администратору.
            is_source_warning = source_status == "skipped"
            if not issue_counts and not is_source_failure and not is_source_warning:
                continue

            warning_products += sum(issue_counts.values())
            reasons = [
                {"code": code, "label": self._issue_label(code), "count": count}
                for code, count in sorted(issue_counts.items(), key=lambda item: (-item[1], item[0]))
            ]
            source = getattr(source_run, "source", None)
            issues.append(
                {
                    "source_id": str(getattr(source_run, "source_id", "") or ""),
                    "source_name": str(getattr(source, "name", None) or "Источник"),
                    "kind": error_code or ("source_failed" if is_source_failure else "product_validation"),
                    "title": (
                        error_message
                        if (is_source_failure or is_source_warning)
                        else "Часть товаров сохранена как недоступная: в данных не хватает обязательной информации"
                    ),
                    "affected_products": sum(issue_counts.values()),
                    "reasons": reasons,
                }
            )
        return warning_products, issues

    @classmethod
    def _failed_source_count(cls, db, job_id: int) -> int:
        """Сколько источников в запуске не обновилось."""
        count = 0
        for source_run in CatalogSyncRepository(db).list_source_runs(sync_job_id=job_id):
            if cls._normalize_source_run_status(getattr(source_run, "status", None)) == "failed":
                count += 1
        return count

    def _current_source_name(self, job_id: int) -> str | None:
        for source_run in self.sync_repo.list_source_runs(sync_job_id=job_id):
            if self._normalize_source_run_status(getattr(source_run, "status", None)) != "running":
                continue
            source = getattr(source_run, "source", None)
            return str(getattr(source, "name", None) or "").strip() or None
        return None

    def _current_source_run(self, job_id: int):
        for source_run in self.sync_repo.list_source_runs(sync_job_id=job_id):
            if self._normalize_source_run_status(getattr(source_run, "status", None)) == "running":
                return source_run
        return None

    @staticmethod
    def _fallback_stage_payload(job: SyncJob) -> dict:
        status = str(getattr(job, "status", "") or "").strip().lower()
        if status == "queued":
            return {
                "code": "queued",
                "label": "Запуск ожидает начала",
                "detail": "Подготавливаем очередь источников и подключение к сервису синхронизации",
                "updated_at": None,
            }
        if status == "running":
            return {
                "code": "syncing",
                "label": "Синхронизация выполняется",
                "detail": "Получаем и проверяем данные выбранных источников",
                "updated_at": None,
            }
        if status == "failed":
            return {
                "code": "failed",
                "label": "Синхронизация завершилась с ошибкой",
                "detail": humanize_sync_error(getattr(job, "error_message", None)) or "Проверь причины ошибки в карточке запуска",
                "updated_at": None,
            }
        return {"code": None, "label": None, "detail": None, "updated_at": None}

    @classmethod
    def mark_interrupted_jobs_on_startup(cls) -> None:
        db = SessionLocal()
        try:
            for job in db.query(SyncJob).filter(SyncJob.status.in_(["queued", "running"])).all():
                active_run = (
                    db.query(SyncJobSourceRun)
                    .filter(SyncJobSourceRun.sync_job_id == int(job.id), SyncJobSourceRun.status == "running")
                    .order_by(SyncJobSourceRun.id.desc())
                    .first()
                )
                if active_run is not None:
                    source = CatalogSourceRepository(db).get_by_id(int(active_run.source_id))
                    job.last_source_name = str(getattr(source, "name", None) or "").strip() or job.last_source_name
                job.status = "failed"
                job.finished_at = cls._utcnow()
                job.error_message = humanize_sync_error("backend_restarted", "backend_restarted")
                job.current_stage_code = "backend_restarted"
                job.current_stage_label = "Синхронизация прервана перезапуском сервера"
                job.current_stage_detail = job.error_message
                job.current_stage_updated_at = cls._utcnow()
                (
                    db.query(SyncJobSourceRun)
                    .filter(SyncJobSourceRun.sync_job_id == int(job.id), SyncJobSourceRun.status == "running")
                    .update(
                        {
                            "status": "failed",
                            "finished_at": job.finished_at,
                            "error_code": "backend_restarted",
                            "error_message": job.error_message,
                        },
                        synchronize_session=False,
                    )
                )
                cls._sync_auto_sync_status_from_job(db, job, error_message=job.error_message)
            db.commit()
        except Exception:
            db.rollback()
            raise
        finally:
            db.close()

    def start_job(
        self,
        *,
        triggered_by_admin_user_id: int | None,
        source_keys: list[str] | None = None,
        trigger_kind: str = "manual",
    ) -> dict:
        registry = SourceRegistryService(self.db)
        sources = registry.list_all()
        normalized_requested = [str(key or "").strip().lower() for key in (source_keys or []) if str(key or "").strip()]
        selected_sources = []
        for source in sources:
            source_mode = SourceRegistryService.derive_source_mode(source)
            if source_mode == "personal":
                continue
            if not bool(getattr(getattr(source, "setting", None), "is_enabled", True)):
                continue
            if not bool(getattr(getattr(source, "setting", None), "is_sync_enabled", True)):
                continue
            if normalized_requested:
                if source.key in normalized_requested:
                    selected_sources.append(source)
                continue
            selected_sources.append(source)
        if not selected_sources:
            raise ValueError("Нет доступных источников для синхронизации")

        candidate_urls_by_source = {
            source.key: self.products.list_source_listing_urls(int(source.id))
            for source in selected_sources
            if SourceRegistryService.derive_source_mode(source) == "manual"
        }
        try:
            response = requests.post(
                self._service_url("/jobs"),
                json={
                    "triggered_by": "backend",
                    "dry_run": False,
                    "sources": [source.key for source in selected_sources],
                    "candidate_urls_by_source": candidate_urls_by_source,
                },
                timeout=(5, 30),
            )
            response.raise_for_status()
        except requests.RequestException as exc:
            raise ValidationError(humanize_sync_error(str(exc), exc.__class__.__name__) or "Сервис синхронизации временно недоступен") from exc
        payload = response.json()
        service_job_id = str(payload.get("job_id") or "").strip()
        if not service_job_id:
            raise RuntimeError("service did not return job_id")

        job = self.sync_repo.create_job(
            trigger_kind=str(trigger_kind or "manual").strip().lower() or "manual",
            status="queued",
            triggered_by_admin_user_id=(int(triggered_by_admin_user_id) if triggered_by_admin_user_id is not None else None),
            total_sources=len(selected_sources),
            processed_sources=0,
            products_seen=0,
            products_applied=0,
            current_stage_code="queued",
            current_stage_label="Запуск принят",
            current_stage_detail="Подготавливаем очередь источников и подключение к сервису синхронизации",
            current_stage_updated_at=self._utcnow(),
        )
        self.db.commit()

        thread = Thread(
            target=self._poll_service_job,
            args=(int(job.id), service_job_id),
            name=f"backend-sync-{job.id}",
            daemon=True,
        )
        with self._lock:
            self._service_job_ids[int(job.id)] = service_job_id
            self._poll_threads[int(job.id)] = thread
        thread.start()
        return self.serialize_job(int(job.id))

    @classmethod
    def _process_source_started(cls, db: Session, *, backend_job_id: int, source_key: str) -> None:
        source = CatalogSourceRepository(db).get_by_key(source_key)
        if source is None:
            return
        sync_repo = CatalogSyncRepository(db)
        source_run = sync_repo.get_source_run(sync_job_id=backend_job_id, source_id=int(source.id))
        if source_run is None:
            source_run = sync_repo.create_source_run(
                sync_job_id=backend_job_id,
                source_id=int(source.id),
                status="running",
                started_at=cls._utcnow(),
            )
        else:
            source_run.status = "running"
            source_run.started_at = source_run.started_at or cls._utcnow()
        db.flush()

    @classmethod
    def _process_product_batch(
        cls,
        db: Session,
        *,
        backend_job_id: int,
        batch_key: str,
        source_key: str,
        stage: str,
        reconcile_missing: bool,
        items: list[dict],
    ) -> None:
        source = CatalogSourceRepository(db).get_by_key(source_key)
        if source is None:
            return
        sync_repo = CatalogSyncRepository(db)
        source_run = sync_repo.get_source_run(sync_job_id=backend_job_id, source_id=int(source.id))
        if source_run is None:
            source_run = sync_repo.create_source_run(
                sync_job_id=backend_job_id,
                source_id=int(source.id),
                status="running",
                started_at=cls._utcnow(),
            )
        if sync_repo.has_applied_batch(source_run_id=int(source_run.id), batch_key=batch_key):
            return

        applied = ProductIngestService(db).apply_batch(
            source_id=int(source.id),
            items=items,
            reconcile_missing=bool(reconcile_missing),
            track_reappearance=True,
        )
        source_run.products_received = int(source_run.products_received or 0) + int(applied.listings_seen)
        source_run.products_applied = int(source_run.products_applied or 0) + int(applied.listings_applied)
        sync_repo.mark_applied_batch(source_run_id=int(source_run.id), batch_key=batch_key)

        job = sync_repo.get_job(backend_job_id)
        if job is not None:
            job.products_seen = int(job.products_seen or 0) + int(applied.listings_seen)
            job.products_applied = int(job.products_applied or 0) + int(applied.listings_applied)
        db.flush()

    @classmethod
    def _process_source_finished(
        cls,
        db: Session,
        *,
        backend_job_id: int,
        source_key: str,
        status_value: str,
        error_code: str | None = None,
        error_message: str | None = None,
        unavailable_products: int = 0,
        issue_counts: dict | None = None,
    ) -> None:
        source_repo = CatalogSourceRepository(db)
        source = source_repo.get_by_key(source_key)
        if source is None:
            return
        sync_repo = CatalogSyncRepository(db)
        source_run = sync_repo.get_source_run(sync_job_id=backend_job_id, source_id=int(source.id))
        now = cls._utcnow()
        if source_run is None:
            source_run = sync_repo.create_source_run(
                sync_job_id=backend_job_id,
                source_id=int(source.id),
                status=status_value,
                started_at=now,
                finished_at=now,
            )
        else:
            source_run.status = cls._normalize_source_run_status(status_value)
            source_run.finished_at = now
        failed_products = max(
            int(source_run.failed_products or 0),
            max(0, int(unavailable_products or 0)),
            max(0, int(source_run.products_received or 0) - int(source_run.products_applied or 0)),
        )
        source_run.failed_products = failed_products
        source_run.issue_counts = cls._normalize_issue_counts(issue_counts)
        normalized_source_state_status = cls._normalize_source_state_status(status_value)
        if normalized_source_state_status == "failed":
            source_run.error_code = normalize_sync_error_code(error_message, error_code)
            source_run.error_message = humanize_sync_error(error_message, source_run.error_code)
        elif normalized_source_state_status is not None:
            source_run.error_message = None
            source_run.error_code = None
        elif status_value == "skipped":
            # Источник пропущен (витрина под паролем): причина нужна
            # администратору, но это не ошибка синхронизации.
            source_run.error_code = normalize_sync_error_code(error_message, error_code)
            source_run.error_message = humanize_sync_error(error_message, source_run.error_code)

        sync_state = source_repo.ensure_sync_state(source)
        sync_state.last_sync_at = now
        if normalized_source_state_status is not None:
            sync_state.last_sync_status = normalized_source_state_status
        if source_run.started_at is not None:
            sync_state.last_sync_duration_sec = max(0, int((now - source_run.started_at).total_seconds()))
        if normalized_source_state_status == "failed":
            sync_state.last_error_message = source_run.error_message
            sync_state.last_error_code = source_run.error_code
        elif normalized_source_state_status is not None:
            sync_state.last_error_message = None
            sync_state.last_error_code = None
        job = sync_repo.get_job(backend_job_id)
        if job is not None:
            job.processed_sources = int(job.processed_sources or 0) + 1
        db.flush()

    @classmethod
    def _request_service(cls, url: str, *, params: dict | None = None) -> dict:
        """Забрать JSON у сервиса синхронизации с повтором при обрыве связи.

        События задания могут весить мегабайты, поэтому соединение иногда
        рвётся на середине ответа. Раньше такой обрыв срывал всю
        синхронизацию: повторяем запрос, пока он не пройдёт.
        """
        last_error: Exception | None = None
        last_status: int = 0
        for attempt in range(4):
            try:
                response = requests.get(url, params=params, timeout=(5, 60))
                last_status = int(getattr(response, "status_code", 0) or 0)
                if last_status == 404:
                    response.raise_for_status()
                if last_status >= 500:
                    raise requests.exceptions.HTTPError(f"HTTP {last_status}", response=response)
                response.raise_for_status()
                payload = response.json()
                if not isinstance(payload, dict):
                    raise ValueError("service returned non-object JSON")
                return payload
            except requests.exceptions.HTTPError as exc:
                response = getattr(exc, "response", None)
                status = int(getattr(response, "status_code", last_status) or last_status or 0)
                if status == 404:
                    # Сервис потерял задание (например, после перезапуска) —
                    # повтор не поможет.
                    raise
                last_error = exc
                if attempt < 3:
                    time.sleep(min(2.0 * (attempt + 1), 8.0))
            except (
                requests.exceptions.ConnectionError,
                requests.exceptions.Timeout,
                requests.exceptions.ChunkedEncodingError,
                requests.exceptions.ContentDecodingError,
                ValueError,
            ) as exc:
                last_error = exc
                if attempt < 3:
                    time.sleep(min(2.0 * (attempt + 1), 8.0))
        if last_error is None:
            raise RuntimeError("service request failed")
        if isinstance(last_error, requests.exceptions.HTTPError):
            response = getattr(last_error, "response", None)
            status = int(getattr(response, "status_code", 0) or 0)
            if status == 404:
                raise last_error
        raise requests.exceptions.ConnectionError(f"service api unavailable: {last_error}") from last_error

    @staticmethod
    def _is_service_job_lost(exc: Exception) -> bool:
        """Сервис больше не знает про задание — он перезапустился."""
        return (
            isinstance(exc, requests.exceptions.HTTPError)
            and exc.response is not None
            and int(exc.response.status_code) == 404
        )

    @classmethod
    def _ack_service_job(cls, path: str, *, cursor: int | None = None) -> None:
        """Освободить уже полученные события в сервисе синхронизации.

        Сервис хранит события задания в памяти. Backend забирает их
        страницами и подтверждает курсор, чтобы десятки мегабайт
        product_batch не оставались в RAM до конца задания.
        """
        params = {"cursor": int(cursor)} if cursor is not None else None
        try:
            requests.post(cls._service_url(path), params=params, timeout=(5, 10))
        except requests.RequestException:
            return

    @classmethod
    def _poll_service_job(cls, backend_job_id: int, service_job_id: str) -> None:
        db = SessionLocal()
        cursor = 0
        try:
            registry = SourceRegistryService(db)
            registry.list_all()
            sync_repo = CatalogSyncRepository(db)
            job = sync_repo.get_job(backend_job_id)
            if job is None:
                return
            job.status = "running"
            job.started_at = cls._utcnow()
            job.current_stage_code = "connecting"
            job.current_stage_label = "Подключаемся к сервису синхронизации"
            job.current_stage_detail = "Запускаем обработку выбранных источников"
            job.current_stage_updated_at = cls._utcnow()
            db.commit()

            final_status = "completed"
            error_message: str | None = None
            while True:
                status_payload = cls._request_service(cls._service_url(f"/jobs/{service_job_id}"))

                events_payload = cls._request_service(
                    cls._service_url(f"/jobs/{service_job_id}/events"),
                    params={"cursor": cursor, "limit": 500},
                )
                items = events_payload.get("items") if isinstance(events_payload.get("items"), list) else []
                next_cursor = int(events_payload.get("next_cursor") or cursor)

                for event in items:
                    if not isinstance(event, dict):
                        continue
                    event_type = str(event.get("type") or "").strip()
                    payload = event.get("payload") if isinstance(event.get("payload"), dict) else {}
                    source_key = str(payload.get("source_key") or "").strip().lower()
                    if event_type == "source_started" and source_key:
                        cls._process_source_started(db, backend_job_id=backend_job_id, source_key=source_key)
                        cls._set_current_stage(
                            db,
                            backend_job_id=backend_job_id,
                            source_key=source_key,
                            stage_code=str(payload.get("stage_code") or "source_prepare"),
                            fields=payload.get("fields"),
                        )
                    elif event_type == "source_progress" and source_key:
                        cls._set_current_stage(
                            db,
                            backend_job_id=backend_job_id,
                            source_key=source_key,
                            stage_code=str(payload.get("stage_code") or "syncing"),
                            fields=payload.get("fields"),
                        )
                    elif event_type == "product_batch" and source_key:
                        batch_key = str(payload.get("batch_id") or "").strip() or f"source:{source_key}:{next_cursor}"
                        stage = str(payload.get("stage") or "").strip().lower()
                        reconcile_missing = bool(payload.get("reconcile_missing", False))
                        batch_items = payload.get("items") if isinstance(payload.get("items"), list) else []
                        cls._process_product_batch(
                            db,
                            backend_job_id=backend_job_id,
                            batch_key=batch_key,
                            source_key=source_key,
                            stage=stage,
                            reconcile_missing=reconcile_missing,
                            items=[item for item in batch_items if isinstance(item, dict)],
                        )
                    elif event_type == "source_finished" and source_key:
                        cls._process_source_finished(
                            db,
                            backend_job_id=backend_job_id,
                            source_key=source_key,
                            status_value=str(payload.get("status") or "completed").strip().lower(),
                            error_code=(str(payload.get("error_code") or "").strip() or None),
                            error_message=(str(payload.get("error") or "").strip() or None),
                            unavailable_products=int(payload.get("unavailable_products") or 0),
                            issue_counts=payload.get("issue_counts") if isinstance(payload.get("issue_counts"), dict) else None,
                        )
                    db.commit()

                cursor = next_cursor
                if items:
                    cls._ack_service_job(f"/jobs/{service_job_id}/ack", cursor=cursor)
                service_status = str(status_payload.get("status") or "").strip().lower()
                if service_status in {"completed", "failed", "canceled"}:
                    final_status = cls._normalize_job_status(service_status)
                    error_message = humanize_sync_error(str(status_payload.get("error") or "").strip() or None)
                    if final_status == "failed" and not error_message:
                        error_message = "Синхронизация завершилась с ошибкой. Проверь проблемы по источникам ниже"
                    break
                time.sleep(2.0)

            cls._ack_service_job(f"/jobs/{service_job_id}/ack")

            job = sync_repo.get_job(backend_job_id)
            if job is not None:
                job.status = cls._normalize_job_status(final_status)
                job.finished_at = cls._utcnow()
                job.error_message = error_message
                job.current_stage_code = str(final_status or "completed")
                if final_status == "failed":
                    job.current_stage_label = "Синхронизация завершена с ошибками"
                    job.current_stage_detail = error_message or "Проверь проблемы по источникам ниже"
                elif final_status == "canceled":
                    job.current_stage_label = "Синхронизация отменена"
                    job.current_stage_detail = "Обработка источников остановлена"
                else:
                    job.current_stage_label = "Синхронизация завершена"
                    failed_source_count = cls._failed_source_count(db, backend_job_id)
                    job.current_stage_detail = (
                        f"Часть источников не обновилась ({failed_source_count}) — смотрите проблемы по источникам"
                        if failed_source_count
                        else "Все выбранные источники обработаны"
                    )
                job.current_stage_updated_at = cls._utcnow()
                cls._sync_auto_sync_status_from_job(db, job, error_message=error_message)
            DesignerCatalogSyncService(db).reconcile(sync_product_links=True, track_reappearance=True)
            # Реконсиляция меняет состав дизайнеров и счётчики по брендам —
            # кэш состояния витрины сбрасываем явно, а не ждём истечения срока.
            state_cache().invalidate()
            db.commit()
        except Exception as exc:
            db.rollback()
            job = CatalogSyncRepository(db).get_job(backend_job_id)
            job_lost = cls._is_service_job_lost(exc)
            if not job_lost:
                LOGGER.exception("Backend sync job %s failed", backend_job_id)
            if job is not None:
                job.status = "failed"
                job.finished_at = cls._utcnow()
                if job_lost:
                    # Сервис перезапустился и потерял задание: это не ошибка
                    # наших данных, сообщаем прямо.
                    job.error_message = "Сервис синхронизации перезапустился, запуск прерван"
                    job.current_stage_code = "service_restarted"
                    job.current_stage_label = "Синхронизация прервана перезапуском сервиса"
                else:
                    job.error_message = humanize_sync_error(str(exc), exc.__class__.__name__)
                    job.current_stage_code = "failed"
                    job.current_stage_label = "Синхронизация остановлена из-за ошибки"
                job.current_stage_detail = job.error_message
                job.current_stage_updated_at = cls._utcnow()
                cls._fail_running_source_runs(
                    db,
                    backend_job_id=int(job.id),
                    error_code=normalize_sync_error_code(job.error_message) or "source_failed",
                    error_message=job.error_message or "Синхронизация остановлена из-за ошибки",
                    finished_at=job.finished_at,
                )
                cls._sync_auto_sync_status_from_job(db, job, error_message=job.error_message)
                db.commit()
        finally:
            with cls._lock:
                cls._poll_threads.pop(int(backend_job_id), None)
            db.close()

    def serialize_job(self, job_id: int) -> dict:
        job = self.sync_repo.get_job(job_id)
        if job is None:
            raise ValueError("job not found")
        processed_products = int(job.products_applied or 0)
        expected_products = int(job.products_seen or 0)
        total_sources = max(0, int(job.total_sources or 0))
        processed_sources = max(0, int(job.processed_sources or 0))
        source_progress = (processed_sources / total_sources * 100.0) if total_sources > 0 else 0.0
        warning_products, source_issues = self._serialize_source_issues(int(job.id))
        job_status = self._normalize_job_status(getattr(job, "status", "queued"))
        current_source_run = self._current_source_run(int(job.id)) if job_status in {"queued", "running"} else None
        current_source = getattr(current_source_run, "source", None)
        current_source_name = (
            str(getattr(current_source, "name", None) or "").strip()
            or str(getattr(job, "last_source_name", None) or "").strip()
            or None
        )
        stage_detail = str(getattr(job, "current_stage_detail", None) or "").strip()
        if job_status == "failed" and stage_detail:
            stage_detail = stage_detail.rstrip(".").rstrip()
        stage_payload = {
            "code": str(getattr(job, "current_stage_code", None) or "").strip() or None,
            "label": str(getattr(job, "current_stage_label", None) or "").strip() or None,
            "detail": stage_detail or None,
            "updated_at": job.current_stage_updated_at.isoformat() if getattr(job, "current_stage_updated_at", None) else None,
        }
        if not stage_payload["label"]:
            stage_payload = self._fallback_stage_payload(job)
        # Пока задание идёт, показываем текущий источник. Для завершённого
        # задания важнее итог: какие источники не обновились.
        if (
            current_source_name
            and job_status in {"queued", "running"}
            and stage_payload["code"] in {"source_done", "source_failed", "completed", "failed"}
        ):
            stage_payload = {
                "code": "source_active",
                "label": "Обрабатываем товары текущего источника",
                "detail": "Получаем карточки, проверяем цены, варианты и доступность",
                "updated_at": stage_payload["updated_at"],
            }
        return {
            "job_id": str(job.id),
            "status": job_status,
            "created_at": job.created_at.isoformat() if job.created_at else None,
            "started_at": job.started_at.isoformat() if job.started_at else None,
            "finished_at": job.finished_at.isoformat() if job.finished_at else None,
            "total_sources": total_sources,
            "processed_sources": processed_sources,
            "progress_percent": round(source_progress if self._normalize_job_status(getattr(job, "status", "queued")) not in {"completed", "failed", "canceled"} else 100.0, 2),
            "products_seen": expected_products,
            "products_applied": processed_products,
            "failed_products": max(0, expected_products - processed_products),
            "warning_products": warning_products,
            "source_issues": source_issues,
            "current_source_name": current_source_name,
            "current_stage": stage_payload,
            "error": humanize_sync_error(job.error_message),
            "can_cancel": self._normalize_job_status(getattr(job, "status", "")) in {"queued", "running"},
        }

    def latest(self) -> dict | None:
        job = self.sync_repo.get_latest_job()
        if job is None:
            return None
        return self.serialize_job(int(job.id))

    def cancel(self, job_id: int) -> dict:
        backend_job = self.sync_repo.get_job(job_id)
        if backend_job is None:
            raise ValueError("job not found")
        service_job_id = self._service_job_ids.get(int(job_id))
        if service_job_id:
            response = requests.post(self._service_url(f"/jobs/{service_job_id}/cancel"), timeout=(5, 20))
            response.raise_for_status()
        backend_job.status = "canceled"
        backend_job.finished_at = self._utcnow()
        backend_job.current_stage_code = "canceled"
        backend_job.current_stage_label = "Синхронизация отменена"
        backend_job.current_stage_detail = "Обработка источников остановлена администратором"
        backend_job.current_stage_updated_at = self._utcnow()
        self._sync_auto_sync_status_from_job(self.db, backend_job)
        self.db.commit()
        return self.serialize_job(int(job_id))
