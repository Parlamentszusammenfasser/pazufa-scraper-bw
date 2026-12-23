"""Scraper orchestration base classes, replacing the removed collector.interface.

Ports the process_lpurls → process_items → process_results → run pipeline
mechanically from collector/interface.py. The default send_result
implementations (which posted to the old openapi_client API) are dropped:
every BaWue scraper already overrides send_result with its own
bawue.api-based upload, so keeping a dead default would just be an
unmaintained second code path.
"""

import asyncio
import json
import logging
from abc import ABC, abstractmethod
from collections import Counter
from hashlib import sha256
from pathlib import Path
from typing import Any
from uuid import UUID

import aiohttp

from bawue.cache import RedisUnavailableError
from bawue.config import BawueConfig

logger = logging.getLogger(__name__)


class Scraper(ABC):
    # Heads this scraper's part of the Mattermost error report (DD-082).
    title = ""
    # The website its listing pages come from, as named in that report.
    source = ""
    # Prefix of the cache entry get_cached_result reads for an item key.
    cache_prefix = ""
    # Per item key, what its source looks like now; each scraper fills it while listing.
    _fingerprints: dict[str, str]

    def __init__(
        self,
        config: BawueConfig,
        collector_id: UUID,
        listing_urls: list[str],
        session: aiohttp.ClientSession,
    ) -> None:
        assert isinstance(collector_id, UUID)
        assert isinstance(session, aiohttp.ClientSession)
        self.scraper_id = collector_id
        self.listing_urls = listing_urls
        self.config = config
        self.session = session
        self.item_count = 0
        self.items_done = 0
        # The items built this cycle by state: new, changed or retried.
        self.misses: Counter[str] = Counter()
        # Items skipped this cycle because their cache entry is current.
        self.cached_count = 0
        # Items skipped this cycle because Redis failed on their lookup (issue #105).
        self.cache_errors = 0
        # Listing pages that could not be read this cycle; their items are missing from it.
        self.listing_errors: list[Exception] = []
        logger.info("Initialized %s with %d listing urls", self.__class__.__name__, len(self.listing_urls))

    async def process_lpurls(self, lpurls: list[str]) -> set[Any]:
        logger.info("Processing Listing Page URLs Now")
        try:
            tasks = [self.listing_page_extractor(lpage) for lpage in self.listing_urls]

            if self.config.linearize:
                item_list = []
                for t in tasks:
                    try:
                        item_list.append(await t)
                    except Exception as e:  # like gather's return_exceptions: one page must not lose the rest
                        item_list.append(e)
            else:
                item_list = await asyncio.gather(*tasks, return_exceptions=True)

            for i, result in enumerate(item_list):
                if isinstance(result, Exception):
                    logger.error(
                        "%s: Error extracting listing page %s: %s",
                        self.__class__.__name__,
                        self.listing_urls[i],
                        result,
                    )
                    self.listing_errors.append(result)
                    item_list[i] = []

            return {x for xs in item_list if isinstance(xs, list) for x in xs}
        except Exception as e:
            logger.error("%s: Error gathering listing page extraction: %s", self.__class__.__name__, e, exc_info=True)
            # Empty set, not None: process_items iterates the result.
            return set()

    async def helper_extract_send_item(self, item: Any, semaphore: asyncio.Semaphore) -> tuple[Any, Any] | None:
        async with semaphore:
            logger.info("Extraction started on item %s", item)
            extracted_item = await self.item_extractor(item)
        self.items_done += 1
        logger.info(
            "Extraction Progress: %d/%d items, (%.1f%%) %s",
            self.items_done,
            self.item_count,
            100 * self.items_done / self.item_count,
            item,
        )
        if not extracted_item:
            return None

        self.log_item(extracted_item)
        sent_item = await self.send_result(extracted_item)
        if not sent_item:
            return None

        key = await self.make_cache_key(item)
        await self.store_extracted_result(key, extracted_item)
        return (sent_item, item)

    async def process_items(self, items: set[Any]) -> list[Any]:
        tasks = []
        processed_count = 0
        skipped_count = 0
        logger.info("Processing Items Now")
        semaphore = asyncio.Semaphore(self.config.max_concurrency)

        states: dict[str, str] = {}
        cache_errors = 0
        for item in sorted(items):
            key = await self.make_cache_key(item)
            try:
                cached = await self.get_cached_result(key)
            except RedisUnavailableError:
                # Unknown whether it is current: building it may redo a whole upload (DD-073).
                cache_errors += 1
                continue
            if cached is not None:
                logger.debug("%s found in cache, skipping...", key)
                skipped_count += 1
                continue

            states[key] = self._miss_state(key)
            tasks.append(self.helper_extract_send_item(item, semaphore))
            processed_count += 1

        self.item_count = len(tasks)
        self.misses = Counter(states.values())
        self.cached_count = skipped_count
        self.cache_errors = cache_errors
        logger.info(
            "%s: Processing %d items, skipping %d cached items",
            self.__class__.__name__,
            processed_count,
            skipped_count,
        )

        results = []
        if self.config.linearize:
            for t in tasks:
                try:
                    results.append(await t)
                except Exception as e:
                    logger.error("%s: Error during item extraction: %s", self.__class__.__name__, e, exc_info=True)
        else:
            try:
                results = await asyncio.gather(*tasks, return_exceptions=True)
            except Exception as e:
                logger.error(
                    "%s: Error during item extraction gathering: %s", self.__class__.__name__, e, exc_info=True
                )

        # Only now: a killed run pushes no metrics, so its restart must count the same states.
        for key, state in states.items():
            # "unread": a source that could never be read counts as new only once, too.
            fingerprint = self._fingerprints.get(key) or ("unread" if state == "new" else None)
            if fingerprint:
                self.config.cache.store_raw(f"tried:{key}", fingerprint)

        return results

    def _miss_state(self, item_key: str) -> str:
        """Whether an item to build is new, changed or retried (DD-082).

        Compares with the source the last cycle tried to build it from. That has its own key and
        only feeds the metrics: an incomplete item must stay a cache miss (DD-052, DD-070).
        """
        cache = self.config.cache
        # The cache entry covers items uploaded before `tried:` existed.
        try:
            tried = cache.get_raw(f"tried:{item_key}") or cache.get_raw(f"{self.cache_prefix}{item_key}")
        except RedisUnavailableError:
            return "new"  # a guess, but no reason to skip the item
        current = self._fingerprints.get(item_key)
        if tried is None:
            return "new"
        # None: the source could not be read, nothing to compare
        return "retried" if current in (None, tried) else "changed"

    async def process_results(self, results: list[Any]) -> tuple[int, int, int]:
        success_count = 0
        error_count = 0
        ignored_count = 0
        for result in results:
            if result and not isinstance(result, Exception) and result[0]:
                success_count += 1
            elif not result or (not isinstance(result, Exception) and not result[0]):
                ignored_count += 1
            else:
                error_count += 1
                if isinstance(result, Exception):
                    logger.error(
                        "%s: Item extraction failed with exception: %s",
                        self.__class__.__name__,
                        result,
                        exc_info=True,
                    )
                else:
                    logger.error("%s: Item extraction failed with result: %s", self.__class__.__name__, result)
        logger.info(
            "Extractor %s completed: %d successes, %d errors", self.__class__.__name__, success_count, error_count
        )
        return (success_count, ignored_count, error_count)

    async def run(self) -> None:
        iset = await self.process_lpurls(self.listing_urls)
        rset = await self.process_items(iset)
        await self.process_results(rset)

    @property
    def errors(self) -> list[str]:
        """Lines for the Mattermost error report: only what needs someone's attention (DD-082)."""
        return []

    @abstractmethod
    def record_metrics(self, pmc: Any) -> None:
        """Add this cycle's counts to the run metrics (issue #188)."""

    @abstractmethod
    async def get_cached_result(self, item_key: str) -> Any | None: ...

    @abstractmethod
    async def store_extracted_result(self, item_key: str, result: Any) -> Any | None: ...

    @abstractmethod
    async def make_cache_key(self, item: Any) -> str | None: ...

    def log_item(self, item: Any) -> None:
        logdir = self.config.api_obj_log
        if not logdir:
            return
        logger.debug("Logging Item to %s", logdir)
        try:
            filepath = Path(logdir) / f"{self.scraper_id}.jsonl"
            if not filepath.parent.exists():
                logger.info("Creating Filepath: %s", filepath.parent)
                filepath.parent.mkdir(parents=True)
            with filepath.open("a", encoding="utf-8") as file:
                file.write(json.dumps(item, default=str) + ",\n")
        except Exception as e:
            logger.error("Failed to write to API object log: %s", e)

    @abstractmethod
    async def send_result(self, item: Any) -> Any | None: ...

    @abstractmethod
    async def listing_page_extractor(self, url: str) -> list[Any]: ...

    @abstractmethod
    async def item_extractor(self, listing_item: Any) -> Any: ...


class VorgangsScraper(Scraper):
    cache_prefix = "vg2:"

    async def make_cache_key(self, item: Any) -> str:
        return str(item)

    # Both Vorgang scrapers store a fingerprint of their source under `vg2:<key>` and
    # count a hit only while it matches (DD-052); each builds its own fingerprint.
    async def get_cached_result(self, item_key: str) -> str | None:
        return self.config.cache.get_raw(f"{self.cache_prefix}{item_key}", "Vorgang")


class SitzungsScraper(Scraper):
    async def store_extracted_result(self, item_key: str, result: Any) -> None:
        self.config.cache.store_raw(item_key, str(result))

    async def get_cached_result(self, item_key: str) -> str | None:
        return self.config.cache.get_raw(item_key)

    async def make_cache_key(self, item: Any) -> str:
        return f"sz:{sha256(str(item).encode()).hexdigest()}"
