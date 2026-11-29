"""BaWue Sitzungen scraper: SitzungsScraper subclass for Baden-Württemberg ICS calendar."""

import dataclasses
import datetime
import json
import logging
import ssl
import time
import uuid
from hashlib import sha256
from typing import Any
from uuid import NAMESPACE_URL, uuid5
from zoneinfo import ZoneInfo

import aiohttp
import certifi

from bawue.api import BawueApiError, build_client, put_kalender
from bawue.bawue_vorgaenge_scraper import construct_drucksache_pdf_url
from bawue.cache import BETEILIGUNGSFRISTEN_KEY, RedisUnavailableError, drucksache_hash_key
from bawue.config import BawueConfig
from bawue.ics_parser import ParsedEvent, group_events_by_date, parse_ics_feed
from bawue.observability import record_entities
from bawue.pdf_text import download_pdf, extract_pdf_text
from bawue.pipeline import SitzungsScraper
from bawue.rate_limiter import create_upload_limiter
from bawue.run_report import FailedItem, api_exception_reason, format_duration, format_failed_section
from bawue.tagesordnung import TAGESORDNUNGEN_URL, ParsedTop, agenda_links, parse_tops
from bawue.types import TODO_MARKER, Doktyp, Dokument, Gremium, Parlament, ReservedGremium, Sitzung, Top, none_if_blank
from bawue.upload_throttle import with_upload_retry
from bawue.wahlperiode import CURRENT_WAHLPERIODE

logger = logging.getLogger(__name__)

DEFAULT_ICS_URL = "https://www.landtag-bw.de/resource/calendar/501552/download/terminkalender.ics"
BERLIN_TZ = ZoneInfo("Europe/Berlin")


class BawueSitzungenScraper(SitzungsScraper):
    """Scrapes session data from the Baden-Württemberg ICS calendar feed.

    Auto-discovered by the framework when placed in the scrapers directory.
    """

    title = "Sitzungen"

    def __init__(self, config: BawueConfig, session: aiohttp.ClientSession) -> None:
        bawue_config = config.section("bawue")
        self._wahlperiode = bawue_config.get("wahlperiode", CURRENT_WAHLPERIODE)
        # Kill switch `[bawue] beteiligungsfristen` (DD-076).
        self._beteiligungsfristen = bawue_config.get("beteiligungsfristen", True)
        ics_url = bawue_config.get("ics-url", DEFAULT_ICS_URL)

        super().__init__(config, uuid.UUID(config.collector_id), [ics_url], session)

        self._upload_limiter = create_upload_limiter()
        self._client = build_client(config.database_url, config.api_key)

        self._events_by_date: dict[str, list] = {}
        self._fingerprints: dict[str, str] = {}
        self._agendas: dict[str, tuple[int, list[ParsedTop]]] = {}
        self._fristen_by_date: dict[str, list[dict]] = {}
        self._retry_next_cycle: set[str] = set()
        self._total_events: int = 0
        self._total_dates: int = 0
        self._published_dates: int = 0
        self._failed_dates: int = 0
        self._published_sitzungen: int = 0
        self._failed_items: list[FailedItem] = []

    async def run(self) -> None:
        start = time.monotonic()
        try:
            await super().run()
        finally:
            duration = time.monotonic() - start
            logger.info("Completed in %.1fs", duration)
            _print_sitzungen_summary(
                self._total_dates,
                self.item_count,
                self.cached_count,
                self._published_dates,
                self._failed_dates,
                self._published_sitzungen,
                duration,
                self._failed_items,
            )

    @property
    def errors(self) -> list[str]:
        return format_failed_section(self._failed_items, header="Failed Sitzung dates")

    def record_metrics(self, pmc) -> None:
        # One entity per calendar date: put_kalender uploads a day's Sitzungen together.
        record_entities(
            pmc,
            pmc.ENTITY_SESSION,
            new=self.item_count,
            cached=self.cached_count,
            accepted=self._published_dates,
            failed_items=self._failed_items,
            cache_errors=self.cache_errors,
        )

    async def listing_page_extractor(self, url: str) -> list[str]:
        """Fetch the ICS feed and return ISO date strings as listing keys."""
        ssl_ctx = ssl.create_default_context(cafile=certifi.where())
        async with self.session.get(url, ssl=ssl_ctx) as response:
            ics_data = await response.read()

        events = parse_ics_feed(ics_data)
        grouped = group_events_by_date(events)
        self._agendas = await self._fetch_agendas(grouped)
        fristen = {}
        if self._beteiligungsfristen:
            register = self.config.cache.get_raw(BETEILIGUNGSFRISTEN_KEY, "Fristen")
            fristen = _fristen_by_date(register, datetime.datetime.now(datetime.UTC))

        date_keys = []
        for key in sorted({dt.isoformat() for dt in grouped} | fristen.keys()):
            evts = grouped.get(datetime.date.fromisoformat(key), [])
            self._events_by_date[key] = evts
            fingerprint = _events_fingerprint(evts, self._wahlperiode)
            if key in fristen:
                self._fristen_by_date[key] = fristen[key]
                # In the first part: get_cached_result treats the ":<agenda>" part as optional.
                fingerprint = _fristen_fingerprint(fingerprint, fristen[key])
            if key in self._agendas:
                fingerprint += f":{_agenda_fingerprint(self._agendas[key])}"
            self._fingerprints[await self.make_cache_key(key)] = fingerprint
            date_keys.append(key)

        self._total_events = len(events)
        self._total_dates = len(date_keys)
        logger.info("Parsed %d events across %d dates from ICS feed", len(events), len(date_keys))
        return date_keys

    async def get_cached_result(self, item_key: str) -> str | None:
        """A cache hit only while the date's events, deadlines and agenda are unchanged (DD-066, DD-076).

        An agenda no longer on the page (the next session's is up) keeps the hit: a
        re-upload without it would strip the uploaded TOPs (DD-070).
        """
        cached = await super().get_cached_result(item_key)
        current = self._fingerprints.get(item_key)
        if cached is not None and (cached == current or cached.partition(":")[0] == current):
            return cached
        return None

    async def store_extracted_result(self, item_key: str, result: Any) -> None:
        """Store the fingerprint, not the item: nothing reads it back (DD-066).

        Not when a TOP's Drucksache was not uploaded yet: the next cycle retries it (DD-070).
        """
        if item_key in self._retry_next_cycle:
            self._retry_next_cycle.discard(item_key)
            logger.info("Not caching %s: a TOP Drucksache is not uploaded yet; retrying next cycle", item_key)
            return
        await super().store_extracted_result(item_key, self._fingerprints[item_key])

    async def _fetch_agendas(self, grouped: dict[datetime.date, list]) -> dict[str, tuple[int, list[ParsedTop]]]:
        """Session number and TOPs of each published Plenum agenda whose date has a Plenarsitzung.

        Fail-soft: without the agenda the Kalender is still uploaded, and its fingerprint
        changes once the agenda can be read (DD-070).
        """
        ssl_ctx = ssl.create_default_context(cafile=certifi.where())
        try:
            async with self.session.get(TAGESORDNUNGEN_URL, ssl=ssl_ctx) as response:
                if response.status != 200:
                    raise RuntimeError(f"HTTP {response.status}")
                html = (await response.read()).decode("utf-8", errors="replace")
        except Exception as e:
            logger.warning("Tagesordnungen page unavailable, no TOPs this run: %s", e)
            return {}

        agendas = {}
        for datum, nummer, url in agenda_links(html):
            if not any(e.gremium_name == ReservedGremium.PLENUM for e in grouped.get(datum, [])):
                logger.info("Tagesordnung %s has no Plenarsitzung in the ICS feed, skipped", url)
                continue
            try:
                pdf_path = await download_pdf(self.session, url)
                try:
                    text = await extract_pdf_text(pdf_path)
                finally:
                    pdf_path.unlink(missing_ok=True)
            except Exception as e:
                logger.warning("Tagesordnung %s unreadable, no TOPs for %s: %s", url, datum, e)
                continue
            tops = parse_tops(text)
            if not tops:  # a scanned agenda: kreuzberg reads it without OCR (issue #218)
                logger.warning("Tagesordnung %s: no TOPs read for %s", url, datum)
            agendas[datum.isoformat()] = (nummer, tops)
        return agendas

    async def _build_tops(self, date_key: str, parsed: list[ParsedTop], termin: datetime.datetime) -> list[Top]:
        tops = []
        for top in parsed:
            dokumente = []
            for drucksnr in top.drucksachen:
                dok = self._drucksache_dokument(drucksnr, termin)
                if dok is None:
                    self._retry_next_cycle.add(await self.make_cache_key(date_key))
                else:
                    dokumente.append(dok)
            tops.append(Top(nummer=top.nummer, titel=top.titel, dokumente=dokumente))
        return tops

    def _drucksache_dokument(self, drucksnr: str, termin: datetime.datetime) -> Dokument | None:
        """The Drucksache row the Vorgänge scraper uploaded, referenced by its hash (DD-070).

        None until that upload: a Dokument nothing matches becomes its own row, and next
        to the Vorgang's placeholder row it makes the Vorgang's merge ambiguous. The
        other fields are a stub: the backend links a match without overwriting it.
        """
        try:
            uploaded_hash = self.config.cache.get_raw(drucksache_hash_key(drucksnr), "Dokument")
        except RedisUnavailableError:
            uploaded_hash = None  # like "not uploaded yet": the day is retried (issue #105)
        if uploaded_hash is None:
            logger.info("Drucksache %s of a TOP not uploaded by the Vorgänge scraper yet", drucksnr)
            return None
        return Dokument(
            titel=f"Drucksache {drucksnr}",
            volltext=TODO_MARKER,
            hash_=uploaded_hash,
            typ=Doktyp.SONSTIG,
            zp_modifiziert=termin,
            zp_referenz=termin,
            link=construct_drucksache_pdf_url(drucksnr),
            autoren=[],
            drucksnr=drucksnr,
        )

    async def item_extractor(self, date_key: str) -> Any:
        """Convert stored events for a date into (datetime, List[Sitzung])."""
        events = self._events_by_date.pop(date_key, [])
        agenda = self._agendas.pop(date_key, None)

        sitzungen = []
        for event in events:
            # Treat naive datetimes as Europe/Berlin, convert to UTC
            dtstart = event.dtstart
            if dtstart.tzinfo is None:
                dtstart = dtstart.replace(tzinfo=BERLIN_TZ)
            termin_utc = dtstart.astimezone(datetime.UTC)

            # The backend's api_id is UNIQUE: a session moved to another date may keep its UID
            # (DD-069, issue #116), and one UID can name several committees (DD-006, issue #117).
            api_id = uuid5(NAMESPACE_URL, f"{event.uid}|{date_key}|{event.gremium_name}")

            nummer, tops = event.nummer, []
            # shortcut: the feed has one Plenarsitzung per day (16.10.2026); a split day would get the TOPs once.
            if agenda is not None and event.gremium_name == ReservedGremium.PLENUM:
                nummer = nummer or agenda[0]
                tops = await self._build_tops(date_key, agenda[1], termin_utc)
                agenda = None

            if not nummer:
                # Fail-loud: no source carries the number (DD-064).
                logger.warning(
                    "No session number for %s on %s in %r, sending nummer=0",
                    event.gremium_name,
                    date_key,
                    event.summary,
                )

            gremium = Gremium(
                parlament=Parlament.BW,
                wahlperiode=self._wahlperiode,
                name=event.gremium_name,
            )

            sitzung = Sitzung(
                api_id=api_id,
                titel=none_if_blank(event.summary),
                termin=termin_utc,
                gremium=gremium,
                nummer=nummer,
                public=True,
                tops=tops,
            )
            sitzungen.append(sitzung)

        # The PUT replaces the whole day, so the deadlines travel with the Landtag's sessions (DD-076).
        sitzungen += [self._frist_sitzung(eintrag) for eintrag in self._fristen_by_date.pop(date_key, [])]

        # The framework expects (datetime, List[Sitzung]) — use the date as a datetime at midnight UTC
        date_dt = datetime.date.fromisoformat(date_key)
        result_datetime = datetime.datetime(date_dt.year, date_dt.month, date_dt.day, tzinfo=datetime.UTC)

        return (result_datetime, sitzungen)

    def _frist_sitzung(self, eintrag: dict) -> Sitzung:
        """A Beteiligungsfrist as a Sitzung of the government, ending 23:59 in Berlin (DD-076).

        Its TOP references the uploaded draft by hash, so the backend links it to the Vorgang (DD-070).
        """
        termin = datetime.datetime.combine(
            datetime.date.fromisoformat(eintrag["frist"]), datetime.time(23, 59), BERLIN_TZ
        ).astimezone(datetime.UTC)
        dokumente = []
        if eintrag["hash"] is not None:
            dokumente.append(
                Dokument(
                    titel=eintrag["titel"],
                    volltext=TODO_MARKER,
                    hash_=eintrag["hash"],
                    typ=Doktyp.PREPARL_ENTWURF,
                    zp_modifiziert=termin,
                    zp_referenz=termin,
                    link=eintrag["pdf"],
                    autoren=[],
                )
            )
        return Sitzung(
            # Per process and day: api_id is UNIQUE, an extended deadline needs a new row (DD-069).
            api_id=uuid5(NAMESPACE_URL, f"beteiligungsfrist|{eintrag['slug']}|{eintrag['frist']}"),
            titel=f"Beteiligungsfrist: {eintrag['titel']}",
            termin=termin,
            gremium=Gremium(parlament=Parlament.BW, wahlperiode=self._wahlperiode, name=ReservedGremium.REGIERUNG),
            nummer=0,
            public=True,
            link=eintrag["portal"],
            tops=[Top(nummer=1, titel=eintrag["titel"], dokumente=dokumente)],
        )

    async def send_result(self, item: tuple[datetime.datetime, list[Sitzung]]) -> tuple | None:
        """Override to use Parlament.BW instead of the hardcoded Parlament.BY."""
        logger.info("Sending Item with Date `%s` to Database", item[0])
        logger.debug("Collector ID: %s", self.scraper_id)

        self.log_item(item)

        try:
            with_upload_retry(
                lambda: put_kalender(
                    self._client,
                    self.scraper_id,
                    Parlament.BW,
                    item[0].date(),
                    item[1],
                ),
                self._upload_limiter,
                exception_type=BawueApiError,
            )
            self._published_dates += 1
            self._published_sitzungen += len(item[1])
            return item
        except BawueApiError as e:
            logger.error("API Error: %s", e)
            if e.status == 422:
                logger.error("Unprocessable Entity for date %s", item[0])
                self.log_item(item)
            elif e.status == 401:
                logger.critical("Authentication failed. Check your API key.")
            self._failed_dates += 1
            self._failed_items.append(
                FailedItem(item[0].date().isoformat(), None, api_exception_reason(e), status=e.status)
            )
            return None
        except Exception as e:
            logger.error("Unexpected error sending item to API: %s", e)
            self._failed_dates += 1
            self._failed_items.append(
                FailedItem(item_id=item[0].date().isoformat(), titel=None, reason=api_exception_reason(e))
            )
            return None


def _events_fingerprint(events: list[ParsedEvent], wahlperiode: int) -> str:
    """Fingerprint of what a date uploads, parsed values included, order ignored (DD-066)."""
    rows = sorted([e.uid, e.dtstart.isoformat(), e.summary, e.gremium_name, e.nummer] for e in events)
    return sha256(json.dumps([wahlperiode, rows], ensure_ascii=False).encode()).hexdigest()


def _fristen_by_date(register: str | None, now: datetime.datetime) -> dict[str, list[dict]]:
    """Registered Beteiligungsfristen by day, from yesterday on in UTC, as the backend lets a
    collector write (DD-069): a day it still accepts must keep its deadline."""
    yesterday = str(now.astimezone(datetime.UTC).date() - datetime.timedelta(days=1))
    by_date: dict[str, list[dict]] = {}
    for slug, eintrag in sorted(json.loads(register or "{}").items()):
        if eintrag["frist"] >= yesterday:
            by_date.setdefault(eintrag["frist"], []).append({"slug": slug, **eintrag})
    return by_date


def _fristen_fingerprint(events_fingerprint: str, fristen: list[dict]) -> str:
    """A day's events and deadlines; a day without deadlines keeps its plain events fingerprint (DD-076)."""
    payload = json.dumps([events_fingerprint, fristen], ensure_ascii=False, sort_keys=True)
    return sha256(payload.encode()).hexdigest()


def _agenda_fingerprint(agenda: tuple[int, list[ParsedTop]]) -> str:
    """Session number and TOPs of a date's agenda (DD-070)."""
    nummer, tops = agenda
    return sha256(json.dumps([nummer, [dataclasses.astuple(t) for t in tops]], ensure_ascii=False).encode()).hexdigest()


def _print_sitzungen_summary(
    total_dates: int,
    new_or_retried_dates: int,
    cached_dates: int,
    published_dates: int,
    failed_dates: int,
    published_sitzungen: int,
    duration: float,
    failed_items: list[FailedItem] | None = None,
) -> list[str]:
    lines = [
        f"Duration: {format_duration(duration)}",
        f"Dates found:      {total_dates}  (new or retried {new_or_retried_dates}, cached {cached_dates})",
        f"Dates published:  {published_dates}",
        f"Dates failed:     {failed_dates}",
        f"Total sitzungen:  {published_sitzungen}",
    ]
    if failed_items:
        lines.extend(format_failed_section(failed_items, header="Failed Sitzung dates"))
    logger.info("=== BaWue Sitzungen Run Summary ===\n%s", "\n".join(lines))
    return lines
