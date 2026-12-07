"""
market_cache.py — site-agnostic delivery market cache (config-driven).
"""
from __future__ import annotations

import asyncio
import json
import re
import time

from config import (
    BET_TYPE_OVER, BET_TYPE_UNDER,
    GAME_EVENTS_FRAGMENT, GAME_EVENTS_MARKET_TYPE,
)

try:
    from config import GAME_EVENTS_ID_PARAM as _ID_PARAM
except ImportError:
    _ID_PARAM = "gameId"

DELIVERY_TYPES = (BET_TYPE_OVER, BET_TYPE_UNDER)
_GAME_EVENTS = GAME_EVENTS_FRAGMENT
DELIVERY_MARKET_TYPE = GAME_EVENTS_MARKET_TYPE

_RESEED_INTERVAL_S = 30.0


def with_market_type(url: str, market_type: int) -> str:
    if re.search(r"([?&])marketType=\d+", url):
        return re.sub(r"([?&])marketType=\d+", rf"\g<1>marketType={market_type}", url)
    return url + ("&" if "?" in url else "?") + f"marketType={market_type}"


def _key(type_, over, delivery, line):
    return (int(type_), int(over), int(delivery), round(float(line), 3))


def parse_delivery_markets(data, main_id=None) -> dict:
    """Parse all delivery over/under events regardless of type IDs."""
    out: dict = {}
    if not isinstance(data, dict):
        return out

    def walk(game, gid):
        for grp in game.get("eventGroups") or []:
            for row in grp.get("events") or []:
                for ev in (row if isinstance(row, list) else [row]):
                    if not isinstance(ev, dict):
                        continue
                    if ev.get("block") or ev.get("blocked"):
                        continue
                    params = (ev.get("eventParams") or {}).get("params") or []
                    if len(params) < 3:
                        continue
                    try:
                        over, delivery = int(float(params[0])), int(float(params[1]))
                        line = float(params[2])
                        type_ = int(ev["type"])
                        param = float(ev["parameter"])
                        coef = float(ev["cf"])
                    except (TypeError, ValueError, KeyError):
                        continue
                    entry = {
                        "game_id": int(gid), "type": type_,
                        "param": param, "coef": coef,
                        "over": over, "delivery": delivery, "line": line,
                    }
                    out[_key(type_, over, delivery, line)] = entry

    if data.get("id") is not None:
        walk(data, data["id"])
    for sg in data.get("subGamesForMainGame") or []:
        if isinstance(sg, dict) and sg.get("id") is not None:
            walk(sg, sg["id"])
    return out


def detect_over_under_types(markets: dict):
    """
    Auto-detect which type ID means OVER and which means UNDER.
    Uses line 1.5+ (0.5 is format-dependent). Higher cf at high line = OVER.
    """
    if not markets:
        return None, None

    type_line_cfs: dict = {}
    for (type_, over, delivery, line), entry in markets.items():
        type_line_cfs.setdefault((type_, line), []).append(entry["coef"])

    for anchor_line in (5.5, 4.5, 3.5, 2.5, 1.5):
        candidates = [
            (t, sum(cfs) / len(cfs))
            for (t, ln), cfs in type_line_cfs.items()
            if ln == anchor_line
        ]
        if len(candidates) >= 2:
            candidates.sort(key=lambda x: -x[1])
            return candidates[0][0], candidates[1][0]

    return None, None


class DeliveryMarketCache:
    def __init__(self, engine, match_id, log=None, is_active=None,
                 poll_interval: float = 0.15,
                 max_age: float = 0.8,
                 parallel_poll: bool = False):
        self.engine = engine
        self.match_id = str(match_id)
        self.log = log or (lambda m: None)
        self.is_active = is_active or (lambda: True)
        self.poll_interval = poll_interval
        self.max_age = max_age
        self.parallel_poll = parallel_poll

        self._markets: dict = {}
        self._updated_at = 0.0
        self._last_url: str | None = None
        self._task = None
        self._page = None
        self._listeners = []
        self._poll_errors = 0
        self._ingests = 0
        self._use_plain = False
        self._hinted = False
        self._started_at = 0.0
        self._last_seed = 0.0
        self._poll_lock = asyncio.Lock()
        self._poll_requested = asyncio.Event()
        self._markets_changed = asyncio.Event()

        # ── Dynamic OVER/UNDER type detection ──────────────
        self.over_type: int | None = None
        self.under_type: int | None = None

    async def start(self):
        await self.stop()
        self._page = self.engine.page
        try:
            self._page.on("request", self._on_request)
            self._page.on("response", self._on_response)
            self._listeners = [("request", self._on_request), ("response", self._on_response)]
        except Exception as exc:
            self.log(f"market-cache: listener attach failed: {exc}")
        self._started_at = time.time()
        await self._seed_url_from_page()
        self._task = asyncio.create_task(self._poll_loop(), name="delivery_market_cache")
        self.log(f"market-cache: started for game {self.match_id}")

    async def stop(self):
        if self._task:
            self._task.cancel()
            try:
                await self._task
            except (asyncio.CancelledError, Exception):
                pass
            self._task = None
        if self._page is not None:
            for ev, fn in self._listeners:
                try:
                    self._page.remove_listener(ev, fn)
                except Exception:
                    pass
        self._listeners = []
        self._page = None

    async def _seed_url_from_page(self):
        js = """(args) => {
            try {
                const [id, fragment, idParam] = args;
                const n = performance.getEntriesByType('resource').map(x => x.name)
                    .filter(u => u.includes(fragment) && u.includes(idParam + '=' + id));
                return n.length ? n[n.length - 1] : null;
            } catch (e) { return null; }
        }"""
        try:
            url = await self._page.evaluate(js, [self.match_id, _GAME_EVENTS, _ID_PARAM])
        except Exception:
            url = None
        if url:
            self._last_url = url
            self._last_seed = time.time()
            self.log("market-cache: found game-events URL from the page")

    def _is_ours(self, url: str) -> bool:
        return _GAME_EVENTS in url and f"{_ID_PARAM}={self.match_id}" in url

    def _on_request(self, req):
        try:
            if self._is_ours(req.url):
                self._last_url = req.url
                self._last_seed = time.time()
        except Exception:
            pass

    def _on_response(self, resp):
        try:
            if self._is_ours(resp.url):
                self._last_url = resp.url
                self._last_seed = time.time()
                asyncio.ensure_future(self._read_response(resp))
        except Exception:
            pass

    async def _read_response(self, resp):
        try:
            ct = (resp.headers.get("content-type") or "").lower()
            if "json" in ct:
                data = await resp.json()
            elif "text" in ct or "javascript" in ct:
                txt = await resp.text()
                txt = re.sub(r"^[a-zA-Z_$][\w$]*\s*\(\s*", "", txt.strip())
                txt = re.sub(r"\)\s*;?\s*$", "", txt)
                txt = txt.lstrip(")]}',\n ")
                data = json.loads(txt)
            else:
                data = await resp.json()
            self.ingest(data)
        except Exception:
            pass

    def ingest(self, data) -> int:
        if not isinstance(data, dict) or str(data.get("id")) != self.match_id:
            return 0
        markets = parse_delivery_markets(data)
        if not markets:
            return 0

        # ── Auto-detect OVER/UNDER types ──
        if self.over_type is None or self.under_type is None:
            over_t, under_t = detect_over_under_types(markets)
            if over_t is not None and under_t is not None:
                self.over_type = over_t
                self.under_type = under_t
                self.log(f"market-cache: detected OVER type={over_t}, UNDER type={under_t}")

        self._markets = markets
        self._updated_at = time.time()
        self._ingests += 1
        changed = self._markets_changed
        self._markets_changed = asyncio.Event()
        changed.set()

        return len(markets)

    def _resolve_type(self, type_):
        if self.over_type is not None and type_ == BET_TYPE_OVER:
            return self.over_type
        if self.under_type is not None and type_ == BET_TYPE_UNDER:
            return self.under_type
        return type_

    async def _safe_fetch(self, url: str):
        try:
            return await self.engine.fetch_json(url)
        except Exception:
            self._poll_errors += 1
            return None

    async def _poll_once(self):
        if not self._last_url:
            return
        async with self._poll_lock:
            deliveries = with_market_type(self._last_url, DELIVERY_MARKET_TYPE)
            order = ([self._last_url, deliveries] if self._use_plain
                     else [deliveries, self._last_url])
            order = list(dict.fromkeys(order))

            if self.parallel_poll:
                results = await asyncio.gather(
                    *(self._safe_fetch(u) for u in order),
                    return_exceptions=False)
                for url, data in zip(order, results):
                    if data is not None and self.ingest(data):
                        self._use_plain = (url == self._last_url and url != deliveries)
                        return
            else:
                for url in order:
                    data = await self._safe_fetch(url)
                    if data is not None and self.ingest(data):
                        self._use_plain = (url == self._last_url and url != deliveries)
                        return

    async def _poll_loop(self):
        while True:
            delay = self.poll_interval
            try:
                if self.is_active():
                    if (self._last_url is None
                            or time.time() - self._last_seed > _RESEED_INTERVAL_S):
                        await self._seed_url_from_page()

                    t0 = time.monotonic()
                    await self._poll_once()
                    elapsed = time.monotonic() - t0

                    if (not self._hinted and time.time() - self._started_at > 8
                            and not self._markets):
                        self._hinted = True
                        self.log("market-cache: no delivery markets yet — "
                                 "open Deliveries tab in browser")

                    delay = max(0.05, self.poll_interval - elapsed)
            except asyncio.CancelledError:
                raise
            except Exception:
                self._poll_errors += 1
            try:
                await asyncio.wait_for(self._poll_requested.wait(), timeout=delay)
            except asyncio.TimeoutError:
                pass
            self._poll_requested.clear()

    def find(self, type_, over, delivery, line):
        type_ = self._resolve_type(type_)
        if time.time() - self._updated_at > self.max_age:
            return None
        return self._markets.get(_key(type_, over, delivery, line))

    def find_first(self, type_, over, delivery, line):
        type_ = self._resolve_type(type_)
        return self._markets.get(_key(type_, over, delivery, line))

    async def get(self, type_, over, delivery, line, wait: float = 0.4):
        """
        FAST PATH: if entry is fresh (< 150ms old), return immediately.
        SLOW PATH: wait up to `wait` for fresh data via event trigger.
        """
        type_ = self._resolve_type(type_)

        # ── FAST PATH ──
        age = time.time() - self._updated_at if self._updated_at else 999
        entry = self._markets.get(_key(type_, over, delivery, line))
        if entry and age < 0.15:
            return entry

        # ── SLOW PATH ──
        loop = asyncio.get_running_loop()
        deadline = loop.time() + max(0.0, wait)
        while True:
            changed = self._markets_changed
            entry = self.find(type_, over, delivery, line)
            if entry:
                return entry
            remaining = deadline - loop.time()
            if remaining <= 0:
                return entry
            self._poll_requested.set()
            try:
                await asyncio.wait_for(changed.wait(), timeout=remaining)
            except asyncio.TimeoutError:
                return self.find(type_, over, delivery, line)

    def status(self) -> dict:
        age = time.time() - self._updated_at if self._updated_at else None
        return {
            "running": bool(self._task and not self._task.done()),
            "match_id": self.match_id,
            "has_url": bool(self._last_url),
            "url_sample": (self._last_url or "")[:220],
            "use_plain_url": self._use_plain,
            "markets": len(self._markets),
            "over_type": self.over_type,
            "under_type": self.under_type,
            "age_s": round(age, 2) if age is not None else None,
            "ingests": self._ingests,
            "poll_errors": self._poll_errors,
            "available": sorted({(k[1], k[2]) for k in self._markets}),
            "poll_interval": self.poll_interval,
            "max_age": self.max_age,
        }