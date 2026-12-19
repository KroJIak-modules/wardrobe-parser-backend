from __future__ import annotations


def _strip_trailing_period(value: str | None) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    while text.endswith("."):
        text = text[:-1].rstrip()
    return text or None


_SOURCE_CAPTCHA_MARKERS = (
    "source_captcha",
    "captcha_required",
    "cloudflare_challenge",
    "cf-mitigated",
    "just a moment",
    "challenge-platform",
    "challenges.cloudflare.com",
    "attention required",
    "verify you are human",
    "captcha",
    "капча",
    "проверка безопасности",
)
_SOURCE_IP_BLOCK_MARKERS = (
    "source_ip_blocked",
    "ip_blocked",
    "region_blocked",
    "error code: 1009",
    "error code: 1015",
    "error code: 1020",
    "you have been blocked",
    "sorry, you have been blocked",
    "blocked by cloudflare",
    "ip blocked",
)
_SOURCE_LOGIN_MARKERS = (
    "source_login_required",
    "login_required",
    "auth_required",
    "sign in to continue",
    "log in to continue",
    "please sign in",
    "please log in",
    "login required",
    "authentication required",
    "unauthorized",
    "401 client error",
    "требуется вход",
    "войдите в аккаунт",
    "требуется авторизация",
)
_SOURCE_RATE_LIMIT_MARKERS = (
    "source_rate_limited",
    "rate_limited",
    "too_many_requests",
    "429 client error",
    "too many requests",
    "rate limit",
)
_SOURCE_PARSE_MARKERS = (
    "product_jsonld_not_found",
    "next_data_not_found",
    "algolia_creds_not_found",
    "source_response_invalid",
    "parse_error",
    "invalid json",
    "jsondecode",
    "expecting value",
    "unexpected response",
    "schema validation",
    "не удалось распознать",
    "разметк",
)
_SOURCE_NOT_FOUND_MARKERS = (
    "product_not_found",
    "404 client error",
    "410 client error",
    "not found",
    "gone",
    "deleted",
    "removed",
    "товар не найден",
    "не найден",
)
_SOURCE_UNAVAILABLE_MARKERS = (
    "source_unavailable",
    "connectionerror",
    "newconnectionerror",
    "max retries exceeded",
    "failed to establish a new connection",
    "connection refused",
    "connection reset",
    "remote end closed",
    "failed to resolve",
    "name resolution",
    "nameresolutionerror",
    "temporary failure in name resolution",
    "nodename nor servname",
    "timed out",
    "timeout",
    "read timeout",
    "connect timeout",
    "ssl",
    "bad gateway",
    "502",
    "503 server error",
    "504",
    "500 server error",
    "server error",
    "incompleteread",
    "chunkedencodingerror",
    "connection broken",
    "protocolerror",
)
_SOURCE_BLOCKED_MARKERS = (
    "storefront_blocked",
    "waf_blocked",
    "access_denied",
    "source_blocked",
    "waf",
    "cloudflare",
    "access denied",
    "forbidden",
    "403 client error",
    "451",
    "blocked",
    "заблок",
)
_SERVICE_HOST_MARKERS = (
    "host='service'",
    'host="service"',
    "host=service",
    "service:8000",
    "service api unavailable",
    "settings.service_base_url",
)


def _looks_like_service_endpoint(text: str) -> bool:
    return any(marker in text for marker in _SERVICE_HOST_MARKERS)


def classify_source_failure(error_message: str | None, error_code: str | None = None) -> str | None:
    """Classify a failure that happened while loading a source or product page."""
    code = str(error_code or "").strip().lower()
    message = str(error_message or "").strip()
    text = f"{code}\n{message}".lower()
    if not text.strip():
        return None

    specific_codes = {
        "source_captcha": "source_captcha",
        "captcha_required": "source_captcha",
        "cloudflare_challenge": "source_captcha",
        "source_ip_blocked": "source_ip_blocked",
        "ip_blocked": "source_ip_blocked",
        "region_blocked": "source_ip_blocked",
        "source_login_required": "source_login_required",
        "login_required": "source_login_required",
        "auth_required": "source_login_required",
        "source_rate_limited": "source_rate_limited",
        "rate_limited": "source_rate_limited",
        "too_many_requests": "source_rate_limited",
        "product_not_found": "product_not_found",
        "product_title_not_found": "product_data_incomplete",
        "product_price_not_found": "product_data_incomplete",
        "product_data_incomplete": "product_data_incomplete",
        "source_unavailable": "source_unavailable",
        "source_response_invalid": "source_response_invalid",
        "parse_error": "source_response_invalid",
        "product_jsonld_not_found": "source_response_invalid",
        "next_data_not_found": "source_response_invalid",
        "algolia_creds_not_found": "source_response_invalid",
    }
    if code in specific_codes:
        return specific_codes[code]
    for token, mapped in (
        ("source_captcha", "source_captcha"),
        ("captcha_required", "source_captcha"),
        ("cloudflare_challenge", "source_captcha"),
        ("source_ip_blocked", "source_ip_blocked"),
        ("ip_blocked", "source_ip_blocked"),
        ("region_blocked", "source_ip_blocked"),
        ("source_login_required", "source_login_required"),
        ("login_required", "source_login_required"),
        ("auth_required", "source_login_required"),
        ("source_rate_limited", "source_rate_limited"),
        ("rate_limited", "source_rate_limited"),
        ("too_many_requests", "source_rate_limited"),
        ("product_title_not_found", "product_data_incomplete"),
        ("product_price_not_found", "product_data_incomplete"),
        ("product_data_incomplete", "product_data_incomplete"),
        ("product_jsonld_not_found", "source_response_invalid"),
        ("next_data_not_found", "source_response_invalid"),
        ("algolia_creds_not_found", "source_response_invalid"),
        ("source_response_invalid", "source_response_invalid"),
        ("parse_error", "source_response_invalid"),
        ("source_unavailable", "source_unavailable"),
        ("product_not_found", "product_not_found"),
    ):
        if token in text:
            return mapped

    if any(marker in text for marker in _SOURCE_CAPTCHA_MARKERS):
        return "source_captcha"
    if any(marker in text for marker in _SOURCE_IP_BLOCK_MARKERS):
        return "source_ip_blocked"
    if any(marker in text for marker in _SOURCE_LOGIN_MARKERS):
        return "source_login_required"
    if any(marker in text for marker in _SOURCE_RATE_LIMIT_MARKERS):
        return "source_rate_limited"
    # Parse errors such as product_jsonld_not_found contain "not_found";
    # check them before the generic product-not-found branch.
    if any(marker in text for marker in _SOURCE_PARSE_MARKERS):
        return "source_response_invalid"
    if any(marker in text for marker in _SOURCE_NOT_FOUND_MARKERS):
        return "product_not_found"
    if any(marker in text for marker in _SOURCE_UNAVAILABLE_MARKERS):
        return "source_unavailable"
    if code in {"source_blocked", "storefront_blocked", "waf_blocked", "access_denied"}:
        return "source_blocked"
    if any(marker in text for marker in _SOURCE_BLOCKED_MARKERS):
        return "source_blocked"
    return None


def normalize_sync_error_code(error_message: str | None, error_code: str | None = None) -> str | None:
    code = str(error_code or "").strip().lower()
    message = str(error_message or "").strip()
    text = f"{code}\n{message}".lower()
    if not text.strip():
        return None
    if "backend_restarted" in text:
        return "backend_restarted"
    if code in {"source_password_required"} or "storefront_password_gate" in text:
        return "source_password_required"
    if code in {"canceled", "cancelled"} or "canceled" in text or "cancelled" in text:
        return "canceled"
    if code in {"configerror", "source_config_invalid"} or any(
        marker in text
        for marker in ("missing source.config", "invalid source.config", "source disabled", "unknown strategy", "unknown adapter_key")
    ):
        return "source_config_invalid"
    if code in {"browser_runtime_failed", "browser_extension_failed"} or any(
        marker in text
        for marker in ("browser_extension_", "chromium not found", "xvfb not found")
    ):
        return "browser_runtime_failed"
    if code in {"backend_sources_unavailable", "backend_source_bootstrap_failed"} or any(
        marker in text
        for marker in ("backend_sources_unavailable", "backend_source_bootstrap_failed")
    ):
        return "source_registry_unavailable"

    if _looks_like_service_endpoint(text) or code in {"service_unavailable", "service_timeout"}:
        if code in {"connecttimeout", "readtimeout", "timeout", "service_timeout"} or any(
            marker in text for marker in ("timed out", "read timeout", "connect timeout", "timeout")
        ):
            return "service_timeout"
        return "service_unavailable"

    if code in {"connecttimeout", "readtimeout", "timeout", "service_timeout"}:
        # Bare timeout without a source host is usually a backend -> service call.
        return "service_timeout"

    source_code = classify_source_failure(error_message, error_code)
    if source_code:
        return source_code

    if code in {"catalog_empty", "no_products_found"} or any(
        marker in text for marker in ("catalog_empty", "no products found")
    ):
        return "catalog_empty"
    if code in {"connectionerror", "newconnectionerror"} or "connection refused" in text:
        return "service_unavailable"
    if code in {"source_failed", "source_report_error"} or "source run failed without reported error" in text:
        return "source_failed"
    return code or None


def _humanize_sync_error(error_message: str | None, error_code: str | None = None) -> str | None:
    raw = str(error_message or "").strip()
    code = normalize_sync_error_code(raw, error_code)
    if not raw and not code:
        return None
    if code == "backend_restarted":
        return "Синхронизация прервалась из-за перезапуска сервера."
    if code == "source_password_required":
        return "Витрина источника закрыта паролем: товары этого источника не обновлялись."
    if code == "service_unavailable":
        return "Сервис синхронизации временно недоступен. Попробуй повторить запуск позже."
    if code == "service_timeout":
        return "Сервис синхронизации отвечает слишком долго. Попробуй повторить запуск позже."
    if code == "source_captcha":
        return "Сайт источника требует пройти проверку Cloudflare или капчу. Попробуй повторить позже."
    if code == "source_ip_blocked":
        return "Сайт источника ограничил доступ с нашего сервера (блокировка по IP или региону). Попробуй повторить позже."
    if code == "source_login_required":
        return "Сайт источника требует вход в аккаунт. Автоматическая загрузка недоступна."
    if code == "source_rate_limited":
        return "Сайт источника временно ограничил частоту запросов. Попробуй повторить позже."
    if code == "source_unavailable":
        return "Сайт источника временно недоступен. Попробуй повторить позже."
    if code == "product_not_found":
        return "Товар по ссылке не найден или уже удалён с сайта."
    if code == "product_data_incomplete":
        return "На странице товара не хватает обязательных данных (названия или цены). Возможно, товар снят с продажи или сайт изменил разметку."
    if code == "source_blocked":
        return "Сайт источника временно ограничил автоматический доступ. Попробуй повторить синхронизацию позже."
    if code == "source_response_invalid":
        return "Источник вернул данные в неожиданном формате. Его настройки требуют проверки."
    if code == "catalog_empty":
        return "Источник не вернул доступных товаров. Проверь витрину источника и повтори запуск позже."
    if code == "source_config_invalid":
        return "Настройки источника требуют проверки. Синхронизация этого источника не выполнена."
    if code == "browser_runtime_failed":
        return "Не удалось выполнить браузерную проверку источника. Попробуй повторить запуск позже."
    if code == "source_registry_unavailable":
        return "Не удалось получить настройки источников. Попробуй повторить запуск позже."
    if code == "canceled":
        return "Синхронизация была отменена."
    if code == "source_failed":
        return "Источник завершился с ошибкой. Попробуй повторить синхронизацию позже."
    if code:
        return "Во время синхронизации произошла ошибка. Попробуй повторить запуск позже."
    return raw or None


def humanize_sync_error(error_message: str | None, error_code: str | None = None) -> str | None:
    return _strip_trailing_period(_humanize_sync_error(error_message, error_code))


def _humanize_probe_failure(error_message: str | None, error_code: str | None = None) -> str:
    raw = str(error_message or "").strip()
    code = normalize_sync_error_code(raw, error_code)
    if code == "source_captcha":
        return "Сайт источника требует пройти проверку Cloudflare или капчу. Автоматически загрузить товар сейчас нельзя — попробуй позже или заполни карточку вручную."
    if code == "source_ip_blocked":
        return "Сайт источника заблокировал доступ с нашего сервера (ограничение по IP или региону). Попробуй позже или заполни карточку вручную."
    if code == "source_login_required":
        return "Сайт требует войти в аккаунт, чтобы открыть товар. Автоматическая загрузка недоступна — заполни карточку вручную."
    if code == "source_rate_limited":
        return "Сайт источника временно ограничил частоту запросов. Подожди немного и попробуй снова."
    if code == "source_unavailable":
        return "Сайт источника временно недоступен или отвечает слишком долго. Попробуй повторить позже."
    if code == "product_not_found":
        return "Товар по ссылке не найден или уже удалён с сайта."
    if code == "product_data_incomplete":
        return "На странице товара не удалось найти название или цену. Возможно, товар снят с продажи или сайт изменил разметку — попробуй позже или заполни карточку вручную."
    if code == "source_response_invalid":
        return "Сайт изменил разметку страницы, поэтому не удалось распознать товар. Попробуй позже или заполни карточку вручную."
    if code == "source_blocked":
        return "Сайт источника ограничил автоматический доступ. Попробуй повторить позже или заполни карточку вручную."
    if code == "service_unavailable":
        return "Сервис синхронизации временно недоступен. Попробуй повторить проверку позже."
    if code == "service_timeout":
        return "Сервис синхронизации отвечает слишком долго. Попробуй повторить проверку позже."
    if code == "source_config_invalid":
        return "Настройки источника требуют проверки. Загрузка товара по ссылке не выполнена."
    if code == "source_password_required":
        return "Витрина источника закрыта паролем. Автоматическая загрузка товара по ссылке недоступна."
    if code:
        return humanize_sync_error(raw, error_code) or "Не удалось загрузить товар по ссылке. Попробуй позже или заполни карточку вручную."
    return raw or "Не удалось загрузить товар по ссылке. Попробуй позже или заполни карточку вручную."


def humanize_probe_failure(error_message: str | None, error_code: str | None = None) -> str | None:
    return _strip_trailing_period(_humanize_probe_failure(error_message, error_code))
