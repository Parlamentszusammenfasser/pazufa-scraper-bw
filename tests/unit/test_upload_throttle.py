"""Tests for upload_throttle retry wrapper."""

import logging
from unittest.mock import MagicMock, patch
from uuid import uuid4

import pytest

from bawue.api import BawueApiError, build_client
from bawue.rate_limiter import AdaptiveRateLimiter
from bawue.upload_throttle import UploadOutcome, upload_vorgang, with_upload_retry

_logger = logging.getLogger("test")


class FakeApiException(Exception):
    """Minimal stand-in for a status-carrying API error (like bawue.api.BawueApiError)."""

    def __init__(self, status: int):
        self.status = status
        super().__init__(f"({status})")


@pytest.fixture()
def limiter():
    return AdaptiveRateLimiter(
        initial_delay=0.2,
        min_delay=0.05,
        backoff_multiplier=10.0,
        recovery_factor=0.5,
    )


class TestRetryOn429:
    @pytest.mark.parametrize("n_429", [1, 3])
    def test_succeeds_after_transient_429s(self, limiter, n_429):
        api_call = MagicMock(side_effect=[FakeApiException(429)] * n_429 + ["ok"])
        with patch("bawue.rate_limiter.time.sleep"):
            result = with_upload_retry(api_call, limiter, max_retries=5, exception_type=FakeApiException)
        assert result == "ok"
        assert api_call.call_count == n_429 + 1


class TestMaxRetriesExhausted:
    def test_raises_after_max_retries(self, limiter):
        """After max_retries 429s, the exception should propagate."""
        api_call = MagicMock(side_effect=FakeApiException(429))
        with patch("bawue.rate_limiter.time.sleep"), pytest.raises(FakeApiException):
            with_upload_retry(api_call, limiter, max_retries=2, exception_type=FakeApiException)
        assert api_call.call_count == 3  # initial + 2 retries


class TestNon429NotRetried:
    @pytest.mark.parametrize("status", [500, 422])
    def test_raises_immediately(self, limiter, status):
        """Non-429 API errors should not be retried."""
        api_call = MagicMock(side_effect=FakeApiException(status))
        with pytest.raises(FakeApiException):
            with_upload_retry(api_call, limiter, exception_type=FakeApiException)
        assert api_call.call_count == 1

    def test_non_api_exception_raises_immediately(self, limiter):
        """Non-API exceptions should propagate without retry."""
        api_call = MagicMock(side_effect=ValueError("bad"))
        with pytest.raises(ValueError, match="bad"):
            with_upload_retry(api_call, limiter, exception_type=FakeApiException)
        assert api_call.call_count == 1


class TestRateLimiterIntegration:
    def test_on_rate_limit_called_on_429(self, limiter):
        """The rate limiter's on_rate_limit should be called on 429."""
        api_call = MagicMock(side_effect=[FakeApiException(429), "ok"])
        with patch("bawue.rate_limiter.time.sleep"):
            with_upload_retry(api_call, limiter, exception_type=FakeApiException)
        # After 429 + recovery, delay should be higher than min
        assert limiter.current_delay > limiter._min_delay

    def test_on_success_called_after_success(self, limiter):
        """The rate limiter's on_success should decrease delay after success."""
        api_call = MagicMock(return_value="ok")
        initial_delay = limiter.current_delay
        with patch("bawue.rate_limiter.time.sleep"):
            with_upload_retry(api_call, limiter, exception_type=FakeApiException)
        assert limiter.current_delay < initial_delay

    def test_wait_called_before_each_attempt(self, limiter):
        """rate_limiter.wait() should be called before each API call attempt."""
        api_call = MagicMock(side_effect=[FakeApiException(429), "ok"])
        with patch.object(limiter, "wait") as mock_wait, patch("bawue.rate_limiter.time.sleep"):
            with_upload_retry(api_call, limiter, exception_type=FakeApiException)
        assert mock_wait.call_count == 2


class TestSuccessOnFirstTry:
    def test_returns_result_on_first_success(self, limiter):
        """Happy path: no retry needed."""
        api_call = MagicMock(return_value={"id": "123"})
        with patch("bawue.rate_limiter.time.sleep"):
            result = with_upload_retry(api_call, limiter, exception_type=FakeApiException)
        assert result == {"id": "123"}
        assert api_call.call_count == 1


class TestUploadVorgang:
    """A failed upload is reported for the run summary; it never stops the run."""

    def test_success_returns_the_item(self, limiter):
        """Only a returned item counts as Published and gets cached; None would re-upload it every cycle."""
        item = MagicMock(titel="T")
        with patch("bawue.upload_throttle.put_vorgang"):
            outcome = upload_vorgang(MagicMock(), "scraper-id", limiter, item)

        assert outcome == UploadOutcome(vorgang=item)

    @pytest.mark.parametrize(
        ("error", "reason", "status"),
        [
            (BawueApiError(401, b"Unauthorized", "vorgang_put"), "HTTP 401", 401),  # status: issue #188
            (ConnectionError("network down"), "ConnectionError: network down", None),
        ],
        ids=["auth", "network"],
    )
    def test_failure_is_returned_not_raised(self, limiter, error, reason, status):
        with patch("bawue.upload_throttle.put_vorgang", side_effect=error):
            outcome = upload_vorgang(MagicMock(), "scraper-id", limiter, MagicMock(titel="T"))

        assert outcome == UploadOutcome(vorgang=None, error=reason, status=status)


class TestNewPartsAreCounted:
    """DD-082: the metrics show how many Stationen and Dokumente an upload added to the backend."""

    KNOWN, NEW = (
        {
            "api_id": str(uuid4()),
            "zp_start": "2026-06-22T00:00:00Z",
            "gremium": {"parlament": "BW", "wahlperiode": 18, "name": "plenum"},
            "typ": "parl-initiativ",
            "dokumente": [str(uuid4())],
            "stellungnahmen": stellungnahmen,
        }
        for stellungnahmen in ([], [str(uuid4())])
    )

    @staticmethod
    def _upload(httpserver, limiter, *gets) -> UploadOutcome:
        """Upload against a backend answering GET with *gets* in turn: Stationen, or an error status."""
        item = MagicMock(titel="T", api_id=str(uuid4()))
        vorgang = {
            "api_id": item.api_id,
            "titel": "T",
            "wahlperiode": 18,
            "verfassungsaendernd": False,
            "typ": "gg-land-parl",
            "initiatoren": [],
        }
        for answer in gets:
            request = httpserver.expect_ordered_request(f"/api/v2/vorgang/{item.api_id}", method="GET")
            if isinstance(answer, int):
                request.respond_with_data(status=answer)
            else:
                request.respond_with_json(vorgang | {"stationen": answer})
        client = build_client(httpserver.url_for("").rstrip("/"), "key")
        with patch("bawue.upload_throttle.put_vorgang"):
            outcome = upload_vorgang(client, "scraper-id", limiter, item)
        assert outcome.vorgang is item  # counting never costs an upload
        return outcome

    @pytest.mark.parametrize(
        ("before", "after", "new"),
        [
            (404, [KNOWN, NEW], (2, 3)),
            ([KNOWN], [KNOWN, NEW], (1, 2)),
            ([KNOWN], [KNOWN], (0, 0)),
            ([KNOWN], 500, (0, 0)),
        ],
        ids=["new Vorgang", "new Station", "unchanged", "unreadable afterwards"],
    )
    def test_against_what_the_backend_had(self, httpserver, limiter, before, after, new):
        outcome = self._upload(httpserver, limiter, before, after)
        assert (outcome.new_stationen, outcome.new_dokumente) == new

    def test_unreadable_before_does_not_count_everything_as_new(self, httpserver, limiter):
        outcome = self._upload(httpserver, limiter, 500)
        assert (outcome.new_stationen, outcome.new_dokumente) == (0, 0)
