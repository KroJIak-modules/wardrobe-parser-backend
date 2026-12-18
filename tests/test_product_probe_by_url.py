from __future__ import annotations

import requests

from app.api.v1.products import _probe_service_product
from app.core.exceptions import NotFoundError, ValidationError


class _FakeResponse:
    def __init__(self, payload: dict, status_code: int = 200) -> None:
        self._payload = payload
        self.status_code = status_code

    def json(self) -> dict:
        return self._payload

    def raise_for_status(self) -> None:
        if self.status_code >= 400:
            raise requests.HTTPError(f"status={self.status_code}")


def test_probe_service_product_retries_after_temporary_source_failure(monkeypatch) -> None:
    post_calls = 0
    status_calls = {"job-1": 0, "job-2": 0}

    def fake_post(*args, **kwargs):
        nonlocal post_calls
        post_calls += 1
        return _FakeResponse({"job_id": f"job-{post_calls}"})

    def fake_get(url: str, *args, **kwargs):
        if url.endswith("/probe/jobs/job-1"):
            status_calls["job-1"] += 1
            return _FakeResponse({"status": "failed"})
        if url.endswith("/probe/jobs/job-2"):
            status_calls["job-2"] += 1
            return _FakeResponse({"status": "completed"})
        if url.endswith("/probe/jobs/job-1/events"):
            return _FakeResponse(
                {
                    "items": [
                        {
                            "type": "source_progress",
                            "payload": {
                                "stage": "fetch_skip",
                                "fields": {
                                    "reason": "('Connection broken: IncompleteRead(5829 bytes read, 4411 more expected)', IncompleteRead(...))",
                                },
                            },
                        },
                        {
                            "type": "source_finished",
                            "payload": {
                                "error_code": "source_failed",
                                "error_message": "('Connection broken: IncompleteRead(5829 bytes read, 4411 more expected)', IncompleteRead(...))",
                                "error": {"report_errors": ["product_not_found:https://www.grailed.com/listings/97410893"]},
                            },
                        },
                    ],
                }
            )
        if url.endswith("/probe/jobs/job-2/events"):
            return _FakeResponse(
                {
                    "items": [
                        {
                            "type": "product_batch",
                            "payload": {
                                "items": [
                                    {
                                        "url": "https://www.grailed.com/listings/97410893-kapital-kapital-knit-32-red-blue-shirt",
                                        "title": "Knit '32' Red & Blue Shirt",
                                    }
                                ]
                            },
                        }
                    ]
                }
            )
        raise AssertionError(f"Unexpected GET {url}")

    monkeypatch.setattr(requests, "post", fake_post)
    monkeypatch.setattr(requests, "get", fake_get)
    monkeypatch.setattr("app.api.v1.products.time.sleep", lambda *_args, **_kwargs: None)

    item = _probe_service_product("https://www.grailed.com/listings/97410893-kapital-kapital-knit-32-red-blue-shirt")

    assert item["title"] == "Knit '32' Red & Blue Shirt"
    assert post_calls == 2
    assert status_calls == {"job-1": 1, "job-2": 1}


def test_probe_service_product_returns_human_temporary_error_after_all_retries(monkeypatch) -> None:
    def fake_post(*args, **kwargs):
        call_index = getattr(fake_post, "call_index", 0) + 1
        fake_post.call_index = call_index
        return _FakeResponse({"job_id": f"job-{call_index}"})

    def fake_get(url: str, *args, **kwargs):
        if "/probe/jobs/" in url and not url.endswith("/events"):
            return _FakeResponse({"status": "failed"})
        if url.endswith("/events"):
            return _FakeResponse(
                {
                    "items": [
                        {
                            "type": "source_progress",
                            "payload": {
                                "stage": "fetch_skip",
                                "fields": {
                                    "reason": "('Connection broken: IncompleteRead(5829 bytes read, 4411 more expected)', IncompleteRead(...))",
                                },
                            },
                        },
                        {
                            "type": "source_finished",
                            "payload": {
                                "error_code": "source_failed",
                                "error_message": "('Connection broken: IncompleteRead(5829 bytes read, 4411 more expected)', IncompleteRead(...))",
                            },
                        },
                    ],
                }
            )
        raise AssertionError(f"Unexpected GET {url}")

    monkeypatch.setattr(requests, "post", fake_post)
    monkeypatch.setattr(requests, "get", fake_get)
    monkeypatch.setattr("app.api.v1.products.time.sleep", lambda *_args, **_kwargs: None)

    try:
        _probe_service_product("https://www.grailed.com/listings/97410893-kapital-kapital-knit-32-red-blue-shirt")
    except ValidationError as exc:
        assert str(exc) == "Источник временно оборвал загрузку страницы товара. Попробуй повторить еще раз."
    else:
        raise AssertionError("ValidationError not raised")


def test_probe_service_product_keeps_not_found_for_real_missing_item(monkeypatch) -> None:
    def fake_post(*args, **kwargs):
        return _FakeResponse({"job_id": "job-1"})

    def fake_get(url: str, *args, **kwargs):
        if url.endswith("/probe/jobs/job-1"):
            return _FakeResponse({"status": "failed"})
        if url.endswith("/probe/jobs/job-1/events"):
            return _FakeResponse(
                {
                    "items": [
                        {
                            "type": "source_finished",
                            "payload": {
                                "error_code": "source_failed",
                                "error_message": "product_not_found:https://www.grailed.com/listings/missing-item",
                                "error": {"report_errors": ["product_not_found:https://www.grailed.com/listings/missing-item"]},
                            },
                        }
                    ]
                }
            )
        raise AssertionError(f"Unexpected GET {url}")

    monkeypatch.setattr(requests, "post", fake_post)
    monkeypatch.setattr(requests, "get", fake_get)
    monkeypatch.setattr("app.api.v1.products.time.sleep", lambda *_args, **_kwargs: None)

    try:
        _probe_service_product("https://www.grailed.com/listings/missing-item")
    except NotFoundError as exc:
        assert str(exc) == "Товар по ссылке не найден или уже удалён с сайта."
    else:
        raise AssertionError("NotFoundError not raised")


def test_probe_service_product_returns_human_message_when_previous_probe_still_running(monkeypatch) -> None:
    def fake_post(*args, **kwargs):
        return _FakeResponse({"detail": "sync already in progress"}, status_code=409)

    monkeypatch.setattr(requests, "post", fake_post)
    monkeypatch.setattr("app.api.v1.products.time.sleep", lambda *_args, **_kwargs: None)

    try:
        _probe_service_product("https://www.grailed.com/listings/97410893-kapital-kapital-knit-32-red-blue-shirt")
    except ValidationError as exc:
        assert str(exc) == "Предыдущая проверка ссылки еще не завершилась. Подожди немного и попробуй снова."
    else:
        raise AssertionError("ValidationError not raised")


def _probe_failure_events(reason: str) -> list[dict]:
    return [
        {
            "type": "source_progress",
            "payload": {
                "stage": "fetch_skip",
                "fields": {"reason": reason},
            },
        },
        {
            "type": "source_finished",
            "payload": {
                "error_code": "source_failed",
                "error_message": f"product_not_found:https://www.grailed.com/listings/97410893",
                "error": {"report_errors": [f"product_not_found:https://www.grailed.com/listings/97410893"]},
            },
        },
    ]


def _run_probe_with_reason(monkeypatch, reason: str):
    post_calls = 0

    def fake_post(*args, **kwargs):
        nonlocal post_calls
        post_calls += 1
        return _FakeResponse({"job_id": f"job-{post_calls}"})

    def fake_get(url: str, *args, **kwargs):
        if "/probe/jobs/" in url and not url.endswith("/events"):
            return _FakeResponse({"status": "failed"})
        if url.endswith("/events"):
            return _FakeResponse({"items": _probe_failure_events(reason)})
        raise AssertionError(f"Unexpected GET {url}")

    monkeypatch.setattr(requests, "post", fake_post)
    monkeypatch.setattr(requests, "get", fake_get)
    monkeypatch.setattr("app.api.v1.products.time.sleep", lambda *_args, **_kwargs: None)
    try:
        _probe_service_product("https://www.grailed.com/listings/97410893-kapital-kapital-knit-32-red-blue-shirt")
    except ValidationError as exc:
        return str(exc), post_calls
    raise AssertionError("ValidationError not raised")


def test_probe_maps_cloudflare_challenge_to_human_error(monkeypatch) -> None:
    message, calls = _run_probe_with_reason(monkeypatch, "source_captcha")
    assert "проверку Cloudflare или капчу" in message
    assert calls == 1


def test_probe_maps_ip_block_to_human_error(monkeypatch) -> None:
    message, calls = _run_probe_with_reason(monkeypatch, "source_ip_blocked")
    assert "заблокировал доступ с нашего сервера" in message
    assert calls == 1


def test_probe_maps_login_required_to_human_error(monkeypatch) -> None:
    message, calls = _run_probe_with_reason(monkeypatch, "source_login_required")
    assert "войти в аккаунт" in message
    assert calls == 1


def test_probe_maps_parse_failure_to_human_error(monkeypatch) -> None:
    message, calls = _run_probe_with_reason(monkeypatch, "product_jsonld_not_found")
    assert "изменил разметку" in message
    assert calls == 1


def test_probe_maps_missing_price_to_human_error(monkeypatch) -> None:
    message, calls = _run_probe_with_reason(monkeypatch, "product_price_not_found")
    assert "не удалось найти название или цену" in message
    assert calls == 1


def test_probe_maps_plain_403_fallback_to_blocked_message(monkeypatch) -> None:
    message, calls = _run_probe_with_reason(
        monkeypatch,
        "403 Client Error: Forbidden for url: https://www.grailed.com/listings/1",
    )
    assert "ограничил автоматический доступ" in message
    assert calls == 1


def test_probe_retries_site_unavailable_and_returns_human_error(monkeypatch) -> None:
    message, calls = _run_probe_with_reason(
        monkeypatch,
        "HTTPConnectionPool(host='www.grailed.com', port=443): Max retries exceeded (Caused by NameResolutionError)",
    )
    assert "Сайт источника временно недоступен" in message
    assert calls == 3


def test_probe_maps_unsupported_host_to_human_error(monkeypatch) -> None:
    def fake_post(*args, **kwargs):
        return _FakeResponse({"detail": "source for host not found: example.com"}, status_code=400)

    monkeypatch.setattr(requests, "post", fake_post)
    try:
        _probe_service_product("https://example.com/products/test")
    except ValidationError as exc:
        assert str(exc) == "Этот сайт не подключён как источник. Добавь источник в настройках или заполни карточку вручную."
    else:
        raise AssertionError("ValidationError not raised")


def test_probe_maps_service_connection_error_to_human_error(monkeypatch) -> None:
    def fake_post(*args, **kwargs):
        raise requests.ConnectionError(
            "HTTPConnectionPool(host='service', port=8000): Max retries exceeded with url: /api/v1/sync/probe/jobs"
        )

    monkeypatch.setattr(requests, "post", fake_post)
    try:
        _probe_service_product("https://www.grailed.com/listings/97410893")
    except ValidationError as exc:
        assert str(exc) == "Сервис синхронизации временно недоступен. Попробуй повторить проверку позже."
    else:
        raise AssertionError("ValidationError not raised")
