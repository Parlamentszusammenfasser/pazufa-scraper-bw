"""BaWue Beteiligung scraper: VorgangsScraper subclass for Beteiligungsportal Baden-Württemberg."""

import asyncio
import json
import logging
import time
import uuid
from collections import Counter
from collections.abc import Awaitable, Callable
from datetime import UTC, date, datetime
from functools import partial
from hashlib import sha256
from uuid import NAMESPACE_URL, uuid5

import aiohttp

from bawue.api import build_client
from bawue.bawue_dok import EnrichmentResult, LLMMetrics, zusammenfassung_text
from bawue.beteiligung_client import BASE_URL, BeteiligungClient
from bawue.beteiligung_parser import (
    RawBeteiligungDetail,
    RawBeteiligungProcess,
    parse_process_detail,
    release_date,
)
from bawue.cache import BETEILIGUNGSFRISTEN_KEY, ENTWUERFE_KEY, UEBERNAHMEN_KEY
from bawue.config import BawueConfig
from bawue.observability import record_entities, record_llm, record_new_parts
from bawue.pipeline import VorgangsScraper
from bawue.rate_limiter import create_upload_limiter
from bawue.run_report import FailedItem, api_exception_reason, format_duration, format_failed_section, format_states
from bawue.types import (
    TODO_MARKER,
    UNSET,
    Autor,
    CanonicalOrganisation,
    Doktyp,
    Dokument,
    Gremium,
    Parlament,
    ReservedGremium,
    Station,
    Stationstyp,
    Vorgang,
    Vorgangstyp,
    Zusammenfassungstupel,
    canonicalize_organisation,
    is_verfassungsaendernd,
    placeholder_hash,
    row_sha256,
    todo_if_blank,
)
from bawue.upload_throttle import upload_vorgang
from bawue.vorgang_llm import vorgang_kurztitel, vorgang_ressort
from bawue.wahlperiode import CURRENT_WAHLPERIODE, wahlperiode_start

logger = logging.getLogger(__name__)

DEFAULT_BETEILIGUNG_DELAY = 2.0

# Taken from the portal, so no "llm" in the typ: the website marks those as AI-written (issue #148, DD-075).
BETEILIGUNGSFRIST_TYP = "beteiligungsfrist-extern"


class BawueBeteiligungScraper(VorgangsScraper):
    """Scrapes pre-parliamentary draft laws from the Beteiligungsportal Baden-Württemberg.

    Auto-discovered by the framework when placed in the scrapers directory.
    """

    title = "Beteiligung"
    source = "Beteiligungsportal"

    def __init__(self, config: BawueConfig, session: aiohttp.ClientSession) -> None:
        beteiligung_config = config.section("beteiligung")
        bawue_config = config.section("bawue")
        # One Wahlperiode for all scrapers (issue #6).
        self._wahlperiode = bawue_config.get("wahlperiode", CURRENT_WAHLPERIODE)
        # Kill switch `[bawue] beteiligungsfristen` (DD-076).
        self._beteiligungsfristen = bawue_config.get("beteiligungsfristen", True)
        if "wahlperiode" in beteiligung_config:
            logger.warning("[beteiligung] wahlperiode is ignored; set [bawue] wahlperiode instead (issue #6)")
        delay = beteiligung_config.get("request-delay-s", DEFAULT_BETEILIGUNG_DELAY)

        listing_urls = [f"lp-{self._wahlperiode}"]
        super().__init__(config, uuid.UUID(config.collector_id), listing_urls, session)

        self._client = BeteiligungClient(wahlperiode=self._wahlperiode, request_delay_s=delay)
        self._api_client = build_client(config.database_url, config.api_key)
        self._raw_cache: dict[str, RawBeteiligungProcess] = {}
        self._details: dict[str, RawBeteiligungDetail] = {}
        self._fingerprints: dict[str, str] = {}
        self._fristen: dict[str, date | None] = {}

        self._upload_limiter = create_upload_limiter()

        self._published: int = 0
        self._new_stationen: int = 0
        self._new_dokumente: int = 0
        self._failed: int = 0
        self._skipped: int = 0
        self._failed_items: list[FailedItem] = []

        # LLM document enrichment (optional, requires LLM_PROVIDER_KEY)
        llm_key = getattr(config, "llm_provider_key", None)
        self._llm_enabled = bool(llm_key)
        self._llm = None
        self._llm_metrics = LLMMetrics()
        self._llm_model = config.llm_model
        if self._llm_enabled:
            from pazufa_corelib.llm import LLMConnector

            self._llm = LLMConnector(
                model=config.llm_model,
                api_key=llm_key,
                rate_limit_max_calls=5,
                rate_limit_window_seconds=60,
            )

    async def run(self) -> None:
        start = time.monotonic()
        try:
            await super().run()
        finally:
            duration = time.monotonic() - start
            logger.info("Completed in %.1fs", duration)
            _print_beteiligung_summary(
                self.misses,
                self.cached_count,
                self._published,
                self._skipped,
                self._failed,
                duration,
                self._llm_metrics if self._llm_enabled else None,
                self._failed_items,
            )

    @property
    def errors(self) -> list[str]:
        return format_failed_section(self._failed_items, header="Failed Vorgänge")

    def record_metrics(self, pmc) -> None:
        record_entities(
            pmc,
            pmc.ENTITY_PROCEDURE,
            misses=self.misses,
            cached=self.cached_count,
            accepted=self._published,
            skipped=self._skipped,
            failed_items=self._failed_items,
            cache_errors=self.cache_errors,
        )
        record_new_parts(pmc, stationen=self._new_stationen, dokumente=self._new_dokumente)
        record_llm(pmc, self._llm_metrics, self._llm)

    async def send_result(self, item: Vorgang) -> Vorgang | None:
        if item.api_id in {_draft_api_id(slug) for slug in self._uebernahmen()}:
            # Taken over while it was built; its titel would overwrite the bill's (DD-079).
            self._skipped += 1
            return None
        outcome = upload_vorgang(
            self._api_client,
            self.scraper_id,
            self._upload_limiter,
            item,
            log_item=self.log_item,
        )
        if outcome.vorgang is not None:
            self._published += 1
            self._new_stationen += outcome.new_stationen
            self._new_dokumente += outcome.new_dokumente
        else:
            self._failed += 1
            self._failed_items.append(
                FailedItem(
                    item_id=str(item.kurztitel or item.api_id),
                    titel=item.titel,
                    reason=outcome.error or "unknown error",
                    status=outcome.status,
                )
            )
        return outcome.vorgang

    async def listing_page_extractor(self, lp_key: str) -> list[str]:
        """Fetch the process list and return slugs for each process."""
        processes = await asyncio.to_thread(self._client.fetch_process_list)
        logger.info("Found %d processes on Beteiligungsportal for %s", len(processes), lp_key)

        slugs = []
        for process in processes:
            self._raw_cache[process.slug] = process
            slugs.append(process.slug)
            # The detail page decides the cache hit (issue #104), so it is read here.
            try:
                html = await asyncio.to_thread(self._client.fetch_process_detail, process.url)
                detail = parse_process_detail(html, BASE_URL)
            except Exception as exc:
                # No fingerprint: a cache miss; item_extractor retries and counts the failure.
                logger.warning("Detail page of %s not read while listing: %s", process.slug, type(exc).__name__)
                continue
            self._details[process.slug] = detail
            self._fingerprints[process.slug] = _process_fingerprint(process, detail)

        return slugs

    async def get_cached_result(self, item_key: str) -> str | None:
        """A cache hit only while the portal page is unchanged (issue #104, DD-052), and for good
        once a PARLIS bill took the draft over: PARLIS writes that Vorgang from then on (DD-079)."""
        if item_key in self._uebernahmen():
            return "übernommen"
        cached = await super().get_cached_result(item_key)
        if cached is not None and cached == self._fingerprints.get(item_key):
            return cached
        return None

    def _uebernahmen(self) -> dict[str, dict]:
        return json.loads(self.config.cache.get_raw(UEBERNAHMEN_KEY, "Übernahmen") or "{}")

    async def store_extracted_result(self, item_key: str, result: Vorgang) -> None:
        if not (self._register_frist(item_key, result) and self._register_entwurf(item_key, result)):
            return  # uncached, so the next cycle writes the registers again (DD-076, DD-079)
        fingerprint = self._fingerprints.get(item_key)
        if fingerprint is not None:  # without one, the next cycle simply rebuilds
            self.config.cache.store_raw(f"vg2:{item_key}", fingerprint, "Vorgang")

    def _register_frist(self, slug: str, vorgang: Vorgang) -> bool:
        """Hand the deadline and the just uploaded draft to the calendar (DD-076); False if
        the register could not be written.

        No await between read and write, so concurrent items cannot interleave.
        """
        fristen = json.loads(self.config.cache.get_raw(BETEILIGUNGSFRISTEN_KEY, "Fristen") or "{}")
        frist = self._fristen.pop(slug, None)
        if frist is None:
            if fristen.pop(slug, None) is None:
                return True
        else:
            dok = vorgang.stationen[0].dokumente[0]
            fristen[slug] = {
                "frist": frist.isoformat(),
                "titel": vorgang.titel,
                "portal": vorgang.links[0],
                "pdf": dok.link,
                # Only a read document: a placeholder row is replaced once the PDF is read (as DD-070).
                "hash": row_sha256(dok.hash_) if dok.volltext != TODO_MARKER else None,
            }
        return self.config.cache.store_raw(BETEILIGUNGSFRISTEN_KEY, json.dumps(fristen, ensure_ascii=False), "Fristen")

    def _register_entwurf(self, slug: str, vorgang: Vorgang) -> bool:
        """Offer the just uploaded draft to the PARLIS scraper (DD-079); False if the register
        could not be written. No await between read and write, as in `_register_frist`."""
        entwuerfe = json.loads(self.config.cache.get_raw(ENTWUERFE_KEY, "Entwürfe") or "{}")
        entwuerfe[slug] = {
            "api_id": vorgang.api_id,
            "wahlperiode": vorgang.wahlperiode,
            "portal": vorgang.links[0],
            # The ministry wrote the draft; the Vorgang is the Landesregierung's (#220).
            "autoren": [autor.to_dict() for autor in vorgang.stationen[0].dokumente[0].autoren],
            "pdfs": [
                {"url": dok.link, "titel": dok.titel, "datum": dok.zp_referenz.date().isoformat()}
                for dok in vorgang.stationen[0].dokumente
            ],
        }
        return self.config.cache.store_raw(ENTWUERFE_KEY, json.dumps(entwuerfe, ensure_ascii=False), "Entwürfe")

    async def item_extractor(self, slug: str) -> Vorgang | None:
        """Fetch detail page and build a Vorgang with preparl-regent station."""
        process = self._raw_cache.pop(slug, None)
        if process is None:
            logger.error("No cached process data for slug %s", slug)
            self._skipped += 1
            return None

        try:
            detail = self._details.pop(slug, None)
            if detail is None:
                html = await asyncio.to_thread(self._client.fetch_process_detail, process.url)
                detail = parse_process_detail(html, BASE_URL)
            self._fristen[slug] = detail.comment_deadline
            return await self._build_vorgang(slug, detail)
        except Exception as exc:
            # Counted so the summary adds up (issue #83); not cached, so retried next cycle.
            logger.exception("Building Beteiligung process %s failed", slug)
            self._failed += 1
            self._failed_items.append(FailedItem(slug, process.title, api_exception_reason(exc)))
            return None

    async def _build_vorgang(self, slug: str, detail: RawBeteiligungDetail) -> Vorgang | None:
        """Convert parsed Beteiligungsportal data into a framework Vorgang model.

        Returns None if the detail page has no PDF links, is a Verordnung or no
        draft (DD-007), or a PDF has no publication date (DD-074).
        """
        if not detail.pdf_links:
            logger.info("Skipping '%s' — no Entwurf PDFs found", detail.title)
            self._skipped += 1
            return None
        if detail.is_verordnung:
            logger.info("Skipping '%s' — Verordnung, not a Gesetzentwurf", detail.title)
            self._skipped += 1
            return None
        if not detail.is_draft:
            logger.info("Skipping '%s' — no draft phase", slug)
            self._skipped += 1
            return None

        released = [await self._release_date(pdf["url"]) for pdf in detail.pdf_links]
        if None in released:
            # Not cached: retried next cycle.
            logger.warning("Skipping '%s' — a PDF has no publication date", slug)
            self._skipped += 1
            return None
        api_id = _draft_api_id(slug)

        # An empty ministry yields no Autor — the new backend rejects
        # empty organisation strings, so the list stays empty rather than
        # carrying a placeholder author.
        ministry_autoren = (
            [Autor(organisation=canonicalize_organisation(detail.ministry))]
            if detail.ministry and detail.ministry.strip()
            else []
        )

        enrich = None
        if self._llm_enabled and self._llm is not None:
            from bawue.bawue_dok import enrich_dokument

            enrich = partial(
                enrich_dokument,
                self.session,
                self._llm,
                model=self._llm_model,
                metrics=self._llm_metrics,
                cache=self.config.cache,
            )
        pdfs = [(pdf["url"], pdf["title"], day) for pdf, day in zip(detail.pdf_links, released, strict=True)]
        station = await entwurf_station(pdfs, ministry_autoren, self._wahlperiode, enrich)
        dokumente = station.dokumente

        if self._beteiligungsfristen and detail.comment_deadline:
            _add_beteiligungsfrist(dokumente, detail.comment_deadline)

        # Pre-parliamentary drafts have no Vorgangsnummer yet. Expose the source
        # page as a backlink (Issue #24) rather than mislabeling the URL as a
        # `vorgnr` ident — api_id already provides stable identity for dedup.
        beteiligung_url = f"{BASE_URL}/de/mitmachen/lp-{self._wahlperiode}/{slug}"

        # The slug is not a title (GitHub issue #32, DD-053).
        titel = todo_if_blank(detail.title)
        kurztitel = titel
        ressort = UNSET
        if self._llm_enabled and self._llm is not None:
            zusammenfassung = next(filter(None, map(zusammenfassung_text, dokumente)), None)
            kurztitel = await vorgang_kurztitel(
                self._llm,
                titel,
                zusammenfassung,
                model=self._llm_model,
                cache=self.config.cache,
                metrics=self._llm_metrics,
            )
            # Classified from the subject matter, not from the ministry (issue #39, DD-055).
            ressort = (
                await vorgang_ressort(
                    self._llm,
                    titel,
                    zusammenfassung,
                    model=self._llm_model,
                    cache=self.config.cache,
                    metrics=self._llm_metrics,
                )
                or UNSET
            )

        return Vorgang(
            api_id=api_id,
            titel=titel,
            kurztitel=kurztitel,
            typ=Vorgangstyp.GG_LAND_PARL,
            wahlperiode=self._wahlperiode,
            verfassungsaendernd=is_verfassungsaendernd(detail.title),
            # A government bill is the government's, not its ministry's (#220).
            initiatoren=[Autor(organisation=CanonicalOrganisation.LANDESREGIERUNG)],
            stationen=[station],
            links=[beteiligung_url],
            ressort=ressort,
        )

    async def _release_date(self, pdf_url: str) -> date | None:
        last_modified = await asyncio.to_thread(self._client.fetch_last_modified, pdf_url)
        return release_date(pdf_url, last_modified, earliest=wahlperiode_start(self._wahlperiode))


def _draft_api_id(slug: str) -> str:
    return str(uuid5(NAMESPACE_URL, f"beteiligung-{slug}"))


def _midnight_utc(day: date) -> datetime:
    return datetime(day.year, day.month, day.day, tzinfo=UTC)


async def entwurf_station(
    pdfs: list[tuple[str, str, date]],
    autoren: list[Autor],
    wahlperiode: int,
    enrich: Callable[[Dokument], Awaitable[EnrichmentResult]] | None,
) -> Station:
    """The draft's preparl-regent station from its PDFs (url, title, release day), dated by the
    earliest (DD-074). The PARLIS scraper builds it alike for a bill that gains the station, so the
    backend finds the same document rows (DD-079)."""
    dokumente = []
    for url, titel, released in pdfs:
        dok = Dokument(
            titel=todo_if_blank(titel),
            volltext=TODO_MARKER,
            hash_=placeholder_hash(url),
            typ=Doktyp.PREPARL_ENTWURF,
            zp_modifiziert=_midnight_utc(released),
            zp_referenz=_midnight_utc(released),
            link=url,
            autoren=autoren,
        )
        if enrich is not None:
            try:
                dok = (await enrich(dok)).dokument
            except Exception:
                logger.warning("Document enrichment failed for %s", url)
        dokumente.append(dok)
    return Station(
        typ=Stationstyp.PREPARL_REGENT,
        dokumente=dokumente,
        zp_start=min(dok.zp_referenz for dok in dokumente),
        gremium=Gremium(parlament=Parlament.BW, name=ReservedGremium.REGIERUNG, wahlperiode=wahlperiode),
    )


def _add_beteiligungsfrist(dokumente: list[Dokument], deadline: date) -> None:
    """Add the deadline to every document with an AI summary, else to the first (DD-075): the
    website shows the first one with a summary in the backend's order, which is by link."""
    frist = Zusammenfassungstupel(typ=BETEILIGUNGSFRIST_TYP, inhalt=f"Beteiligungsfrist: {deadline:%d.%m.%Y}")
    for dok in [d for d in dokumente if zusammenfassung_text(d)] or dokumente[:1]:
        teile = dok.zusammenfassung if isinstance(dok.zusammenfassung, list) else []
        dok.zusammenfassung = [*teile, frist]


def _print_beteiligung_summary(
    misses: Counter[str],
    cached: int,
    published: int,
    skipped: int,
    failed: int,
    duration: float,
    llm_metrics: LLMMetrics | None = None,
    failed_items: list[FailedItem] | None = None,
) -> list[str]:
    lines = [
        f"Duration: {format_duration(duration)}",
        f"Found:       {misses.total() + cached}  ({format_states(misses, cached)})",
        f"Published:   {published}",
        f"Skipped:     {skipped}",
        f"Failed:      {failed}",
    ]
    if llm_metrics is not None:
        lines.extend(llm_metrics.format_lines())
    if failed_items:
        lines.extend(format_failed_section(failed_items, header="Failed Vorgänge"))
    logger.info("=== BaWue Beteiligung Run Summary ===\n%s", "\n".join(lines))
    return lines


def _process_fingerprint(process: RawBeteiligungProcess, detail: RawBeteiligungDetail) -> str:
    """What shows progress on the portal (issue #104): status, title, ministry, PDFs, deadline (#148)."""
    pdfs = sorted([link["url"], link["title"]] for link in detail.pdf_links)
    # One-time rebuilds: registers "fristen" (DD-076), "entwuerfe" (DD-079); money format (DD-081);
    # summary prompt (DD-053, DD-083); initiator after the BW Vorgänge were deleted (#219, #220).
    payload = [
        process.status,
        detail.title,
        detail.ministry,
        pdfs,
        detail.comment_deadline,
        "fristen",
        "entwuerfe",
        "zahlenformat",
        "abkuerzungen-dokument-tags",
        "landesregierung-bw-2",
    ]
    return sha256(json.dumps(payload, ensure_ascii=False, default=str).encode()).hexdigest()
