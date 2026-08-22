"""Feed interface.

A feed is anything that can fill part of a :class:`MarketSnapshot`. Feeds are
fail-soft by contract: a venue that times out records an error on the snapshot
and the scan continues with the venues that answered. A partial snapshot is
useful; a crashed scanner is not.
"""

from __future__ import annotations

import concurrent.futures
import logging
from abc import ABC, abstractmethod

from ..types import MarketSnapshot, now_ms

log = logging.getLogger(__name__)


class FeedError(RuntimeError):
    pass


class Feed(ABC):
    name: str = "feed"

    @abstractmethod
    def poll(self, snapshot: MarketSnapshot) -> None:
        """Populate ``snapshot`` in place. Must not raise for venue errors."""

    def close(self) -> None:
        return None


class CompositeFeed(Feed):
    """Runs several feeds concurrently into one snapshot.

    Feeds are I/O bound REST calls, so a thread pool is the right tool: with
    six venues at ~300ms each, serial polling blows a 15s scan budget once the
    pair list grows.
    """

    name = "composite"

    def __init__(self, feeds: list[Feed], timeout_s: float = 10.0):
        self.feeds = feeds
        self.timeout_s = timeout_s

    def poll(self, snapshot: MarketSnapshot) -> None:
        if not self.feeds:
            return
        with concurrent.futures.ThreadPoolExecutor(
            max_workers=max(1, len(self.feeds))
        ) as pool:
            futures = {pool.submit(f.poll, snapshot): f for f in self.feeds}
            done, pending = concurrent.futures.wait(
                futures, timeout=self.timeout_s
            )
            for fut in pending:
                feed = futures[fut]
                snapshot.errors[feed.name] = f"timeout after {self.timeout_s}s"
                log.warning("feed %s timed out", feed.name)
            for fut in done:
                feed = futures[fut]
                exc = fut.exception()
                if exc is not None:
                    snapshot.errors[feed.name] = f"{type(exc).__name__}: {exc}"
                    log.warning("feed %s failed: %s", feed.name, exc)

    def close(self) -> None:
        for feed in self.feeds:
            try:
                feed.close()
            except Exception:  # noqa: BLE001 - closing must never raise
                pass


def fresh_snapshot() -> MarketSnapshot:
    return MarketSnapshot(ts_ms=now_ms())
