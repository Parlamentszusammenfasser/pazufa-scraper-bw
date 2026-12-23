"""Retry wrapper for API uploads with adaptive rate limiting."""

import logging
from collections.abc import Callable
from typing import NamedTuple
from uuid import UUID

from pazufa_corelib.api_client import AuthenticatedClient

from bawue.api import BawueApiError, put_vorgang, vorgang_parts
from bawue.rate_limiter import AdaptiveRateLimiter
from bawue.run_report import api_exception_reason
from bawue.types import Vorgang

logger = logging.getLogger(__name__)


class UploadOutcome(NamedTuple):
    """Result of an upload attempt.

    ``vorgang`` is the item on success, None on failure.
    ``error`` is a short human-readable reason on failure (e.g.
    ``"HTTP 422"``, ``"ConnectionError: ..."``), used for run reports.
    ``new_stationen`` and ``new_dokumente`` count what the backend did not have before.
    """

    vorgang: Vorgang | None
    error: str | None = None
    status: int | None = None
    new_stationen: int = 0
    new_dokumente: int = 0


def with_upload_retry[T](
    api_call: Callable[[], T],
    rate_limiter: AdaptiveRateLimiter,
    *,
    max_retries: int = 5,
    exception_type: type[Exception] = Exception,
) -> T:
    """Execute api_call with adaptive throttling and 429 retry.

    Args:
        api_call: Zero-arg callable that performs the API request.
        rate_limiter: Shared AdaptiveRateLimiter instance for pacing.
        max_retries: Maximum number of retries on 429 responses.
        exception_type: The API exception type that has a `.status` attribute.

    Returns:
        The result of api_call() on success.

    Raises:
        The original exception on non-429 errors or after max_retries exhausted.
    """
    for attempt in range(max_retries + 1):
        rate_limiter.wait()
        try:
            result = api_call()
            rate_limiter.on_success()
            return result
        except exception_type as e:
            if getattr(e, "status", None) == 429 and attempt < max_retries:
                rate_limiter.on_rate_limit(logger)
                continue
            raise


def _parts(
    client: AuthenticatedClient, upload_limiter: AdaptiveRateLimiter, item: Vorgang
) -> tuple[set[UUID], set[UUID]] | None:
    """vorgang_parts, or None if unreadable: it only feeds the metrics and must not fail an upload."""
    try:
        return with_upload_retry(lambda: vorgang_parts(client, item.api_id), upload_limiter, max_retries=0)
    except Exception as e:
        logger.warning("New Stationen and Dokumente of Vorgang %s not counted: %r", item.api_id, e)
        return None


def upload_vorgang(
    client: AuthenticatedClient,
    scraper_id: UUID,
    upload_limiter: AdaptiveRateLimiter,
    item: Vorgang,
    *,
    log_item: Callable | None = None,
) -> UploadOutcome:
    """Upload a Vorgang to the PaZuFa API with retry and error handling.

    Returns an ``UploadOutcome`` with the item on success, or a short
    error reason on failure. Raises nothing — errors are logged and the
    reason is returned so the caller can report it.
    """
    logger.info("Sending Vorgang '%s' (id=%s) to API", item.titel, item.api_id)
    if log_item:
        log_item(item)

    before = _parts(client, upload_limiter, item)
    try:
        with_upload_retry(
            lambda: put_vorgang(client, scraper_id, item),
            upload_limiter,
            exception_type=BawueApiError,
        )
        after = _parts(client, upload_limiter, item) if before is not None else None
        if before is None or after is None:
            return UploadOutcome(vorgang=item)
        new_stationen, new_dokumente = (len(a - b) for a, b in zip(after, before, strict=True))
        return UploadOutcome(vorgang=item, new_stationen=new_stationen, new_dokumente=new_dokumente)
    except BawueApiError as e:
        logger.error("API Error: %s", e)
        if e.status == 422:
            logger.error("Unprocessable Entity for Vorgang '%s'", item.titel)
            if log_item:
                log_item(item)
        elif e.status == 401:
            logger.critical("Authentication failed. Check your API key.")
        return UploadOutcome(vorgang=None, error=api_exception_reason(e), status=e.status)
    except Exception as e:
        logger.error("Unexpected error sending Vorgang to API: %s", e)
        return UploadOutcome(vorgang=None, error=api_exception_reason(e))
