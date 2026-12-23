"""Scraper.process_lpurls: one failing listing page must not lose the others."""

from datetime import date
from unittest.mock import MagicMock, patch

import aiohttp
import pytest
import requests
from aiohttp import web
from aiohttp.test_utils import TestServer

from bawue.__main__ import _report_sections
from bawue.bawue_beteiligung_scraper import BawueBeteiligungScraper
from bawue.bawue_sitzungen_scraper import BawueSitzungenScraper
from bawue.bawue_vorgaenge_scraper import BawueVorgaengeScraper
from bawue.beteiligung_client import BeteiligungClient
from bawue.parlis_client import ParlisClient
from bawue.pipeline import Scraper
from tests.factories import make_scraper


@pytest.mark.asyncio
@pytest.mark.parametrize("linearize", [False, True], ids=["gathered", "linearized"])
async def test_failing_listing_page_keeps_the_others(linearize, caplog):
    """A PARLIS error in one Vorgangstyp search is logged and skipped, in either mode."""
    scraper = MagicMock()
    scraper.config.linearize = linearize
    scraper.listing_urls = ["Gesetzgebung", "Volksantrag", "Staatsvertrag"]

    async def extract(url):
        if url == "Volksantrag":
            raise RuntimeError("PARLIS down")
        return [f"{url}-1", "V-shared"]

    scraper.listing_page_extractor = extract

    assert await Scraper.process_lpurls(scraper, scraper.listing_urls) == {
        "Gesetzgebung-1",
        "Staatsvertrag-1",
        "V-shared",  # deduplicated across pages
    }
    assert "Volksantrag" in caplog.text


def _http_error(status: int) -> requests.HTTPError:
    response = requests.Response()
    response.status_code = status
    return requests.HTTPError(f"{status} error", response=response)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("error", "expected"),
    [
        (
            requests.exceptions.ConnectTimeout("timed out"),
            "Beteiligungsportal not reachable (ConnectTimeout), items missing from this run. "
            "Usually temporary: the next run should catch up. If this repeats, check the site.",
        ),
        (
            _http_error(503),
            "Beteiligungsportal not reachable (HTTP 503), items missing from this run. "
            "Usually temporary: the next run should catch up. If this repeats, check the site.",
        ),
        # The site answers: must not promise that it goes away by itself.
        (ValueError("no list"), "Beteiligungsportal listing failed: ValueError: no list"),
    ],
)
async def test_unread_listing_page_is_reported(error, expected):
    """2026-12-22: the portal was down, the run reported "0 found" and nothing reached Mattermost."""
    scraper = make_scraper(BawueBeteiligungScraper)
    scraper.config = MagicMock(linearize=False)
    scraper.listing_urls = ["lp-18"]
    scraper._failed_items = []
    scraper._client = BeteiligungClient(18, request_delay_s=0)

    with patch.object(scraper._client._session, "request", side_effect=error):
        await scraper.process_lpurls(scraper.listing_urls)

    assert _report_sections([scraper], []) == [("Beteiligung", [expected])]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("errors", "expected"),
    [
        (
            [requests.exceptions.ConnectTimeout("a"), requests.exceptions.ReadTimeout("b"), _http_error(503)],
            "PARLIS not reachable (",
        ),
        ([ValueError("no JSON")] * 3, "PARLIS listing failed: ValueError: no JSON"),
    ],
)
async def test_failed_source_is_reported_once(errors, expected):
    """PARLIS has one listing page per Vorgangstyp; an outage fails them all."""
    scraper = make_scraper(BawueVorgaengeScraper)
    scraper.config = MagicMock(linearize=True)
    scraper.listing_urls = ["Gesetzgebung", "Haushaltsgesetzgebung", "Volksantrag"]
    scraper._wahlperiode_start_date = date(2026, 5, 1)
    scraper._failed_items, scraper._stale_entwuerfe, scraper._parlis_errors = [], [], []
    scraper._parlis = ParlisClient(18, request_delay_s=0)

    with patch.object(scraper._parlis._session, "get", side_effect=errors):
        await scraper.process_lpurls(scraper.listing_urls)

    [(title, [line])] = _report_sections([scraper], [])
    assert title == "Vorgänge"
    assert line.startswith(expected)


async def _calendar_report(url: str) -> list[tuple[str, list[str]]]:
    scraper = make_scraper(BawueSitzungenScraper)
    scraper.config = MagicMock(linearize=False)
    scraper.listing_urls = [url]
    scraper._failed_items = []
    async with aiohttp.ClientSession() as scraper.session:
        await scraper.process_lpurls(scraper.listing_urls)
    return _report_sections([scraper], [])


@pytest.mark.asyncio
async def test_calendar_http_error_is_no_parse_error():
    async def down(_request):
        return web.Response(status=503, text="<html>Wartung</html>")

    app = web.Application()
    app.router.add_get("/calendar.ics", down)
    async with TestServer(app) as server:
        [(title, [line])] = await _calendar_report(str(server.make_url("/calendar.ics")))

    assert title == "Sitzungen"
    assert line.startswith("Landtag calendar not reachable (HTTP 503), ")


@pytest.mark.asyncio
async def test_unreachable_calendar_is_reported():
    async with TestServer(web.Application()) as server:
        url = str(server.make_url("/calendar.ics"))
    # The server is closed now: nothing listens on its port.
    [(_, [line])] = await _calendar_report(url)

    assert line.startswith("Landtag calendar not reachable (ClientConnectorError), ")
