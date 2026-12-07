"""
odds_cache.py — readiness shim backed by market_cache.
======================================================

The old odds cache polled `engine.get_latest_odds()`, which the current
MelbetEngine (Betting_engine.py) does not have. Delivery odds now come
from market_cache.DeliveryMarketCache.

This shim keeps the interface server.py expects (start / stop / stop_all /
is_ready). When a DeliveryMarketCache is attached via attach_market_cache(),
`is_ready()` reflects real freshness — otherwise it always returns True
(backward compatible).
"""


class _OddsCacheStub:
    def __init__(self):
        self._market_cache = None
        # Ready if market data age < this threshold (seconds).
        # Slightly above market_cache.max_age to avoid flapping.
        self._ready_threshold_s = 2.0

    def attach_market_cache(self, market_cache):
        """Wire the real DeliveryMarketCache for freshness-aware is_ready()."""
        self._market_cache = market_cache

    def start(self, match_id, engine):
        return None

    def stop(self, match_id=None):
        return None

    def stop_all(self):
        return None

    def is_ready(self, match_id=None):
        if self._market_cache is None:
            return True  # no cache wired → preserve legacy behavior
        try:
            st = self._market_cache.status()
            age = st.get("age_s")
            if age is None:
                return False
            return age <= self._ready_threshold_s
        except Exception:
            return True  # never crash callers on status failure


odds_cache = _OddsCacheStub()