"""delivery_worker.py — config-driven delivery bets with fast path + stale guard."""
from __future__ import annotations

import asyncio

from config import (
    DELIVERY_TYPE_DOT, DELIVERY_TYPE_FOUR,
    DELIVERY_TYPE_SIX, DELIVERY_TYPE_WICKET,
)


def next_melbet_delivery(over_num, ball_num, deliveries_in_over):
    """
    Map current cricket (over, ball) → Melbet (over, delivery) for the NEXT ball.

    ⚠️  ASSUMES `over_num` is 0-indexed (cricket over 1 → over_num=0).
    """
    try:
        over_num = int(over_num); ball_num = int(ball_num)
    except (TypeError, ValueError):
        return None
    if ball_num <= 0: return None
    if ball_num >= 6: return over_num + 2, 1
    if deliveries_in_over is None: return None
    try: done = int(deliveries_in_over)
    except (TypeError, ValueError): return None
    if done < ball_num: return None
    return over_num + 1, done + 1


def build_param(melbet_over, melbet_delivery, line_code):
    return round(melbet_over * 100 + melbet_delivery + line_code, 4)


class DeliveryWorker:
    DEFAULT_MAP = {
        "dot":    {"type": DELIVERY_TYPE_DOT,    "line_value": 0.5, "line": 0.0005, "coef": 2.12},
        "four":   {"type": DELIVERY_TYPE_FOUR,   "line_value": 1.5, "line": 0.0015, "coef": 4.00},
        "six":    {"type": DELIVERY_TYPE_SIX,    "line_value": 3.5, "line": 0.0035, "coef": 5.20},
        "wicket": {"type": DELIVERY_TYPE_WICKET, "line_value": 0.5, "line": 0.0005, "coef": 2.12},
    }

    def __init__(self, engine, match_id, log_callback=None,
                 stake_provider=None, market_cache=None,
                 cache_wait: float = 0.15,       # ← 0.4 → 0.15
                 bet_timeout: float = 2.5,       # ← 4.0 → 2.5
                 require_market: bool = True,
                 max_market_age_s: float = 0.8): # ← NEW
        self.engine = engine
        self.match_id = match_id
        self.log = log_callback or (lambda m: None)
        self.stake_provider = stake_provider or (lambda: 15.0)
        self.market_cache = market_cache
        self.cache_wait = cache_wait
        self.bet_timeout = bet_timeout
        self.require_market = require_market
        self.max_market_age_s = max_market_age_s
        self._pending = set()
        self._market_map = {k: dict(v) for k, v in self.DEFAULT_MAP.items()}

    def set_market(self, event_kind, type_, param, coef):
        self._market_map[event_kind] = {"type": type_, "param": param, "coef": coef}

    async def _place_bet_safe(self, **kwargs):
        """place_bet with hard timeout — prevents indefinite worker hang."""
        try:
            return await asyncio.wait_for(
                self.engine.place_bet(**kwargs),
                timeout=self.bet_timeout)
        except asyncio.TimeoutError:
            return {"ok": False,
                    "error": f"place_bet timeout ({self.bet_timeout}s)",
                    "code": -2}
        except Exception as exc:
            return {"ok": False, "error": f"{type(exc).__name__}: {exc}", "code": -3}

    async def process_ball(self, over_num, ball_num, event_text, event_kind,
                          delivery_key=None, deliveries_in_over=None):
        if delivery_key and delivery_key in self._pending:
            return
        if delivery_key:
            self._pending.add(delivery_key)
        try:
            market = self._market_map.get(event_kind)
            if not market:
                self.log(f"delivery: no market for kind='{event_kind}' — skipped")
                return

            game_id = self.match_id
            if "param" in market:
                param, coef = float(market["param"]), float(market["coef"])
                target = "fixed-param"
            else:
                nxt = next_melbet_delivery(over_num, ball_num, deliveries_in_over)
                if nxt is None:
                    self.log(f"delivery: cannot map o{over_num}.{ball_num} — skipped")
                    return
                m_over, m_del = nxt
                target = f"over {m_over} delivery {m_del}"

                if self.market_cache is not None:
                    # ── FAST PATH: try instant cache hit first ──
                    entry = self.market_cache.find_first(
                        market["type"], m_over, m_del, market["line_value"])
                    if not entry:
                        # ── SLOW PATH: wait for fresh data (short) ──
                        entry = await self.market_cache.get(
                            market["type"], m_over, m_del, market["line_value"],
                            wait=self.cache_wait)
                    if not entry:
                        self.log(f"delivery: {target} line {market['line_value']} "
                                 f"not open — skipped (require_market=True)")
                        return

                    # ── STALE GUARD: reject old odds ──
                    try:
                        st = self.market_cache.status()
                        age_s = st.get("age_s")
                        if age_s is not None and age_s > self.max_market_age_s:
                            self.log(f"delivery: stale market (age={age_s:.2f}s "
                                     f"> {self.max_market_age_s}s) — skipped")
                            return
                    except Exception:
                        pass

                    game_id = entry["game_id"]
                    param = entry["param"]
                    coef = entry["coef"]
                elif self.require_market:
                    self.log(f"delivery: market_cache not configured — "
                             f"skipped (require_market=True)")
                    return
                else:
                    param = build_param(m_over, m_del, market["line"])
                    coef = float(market["coef"])
                    self.log(f"⚠️ delivery: legacy mode "
                             f"(hardcoded coef={coef}) — verify before trusting")

            stake = float(self.stake_provider())
            self.log(f"delivery: {event_kind} at o{over_num}.{ball_num} -> {target} "
                     f"(game={game_id}, type={market['type']}, param={param}, "
                     f"coef={coef}, stake={stake})")

            result = await self._place_bet_safe(
                game_id=game_id, bet_type=market["type"], param=param,
                coef=coef, stake=stake, player_id=0,
                delivery_key=delivery_key, guard_match_id=self.match_id)

            if result.get("ok"):
                self.log(f"✅ delivery bet confirmed: #{result.get('bet_id')} "
                         f"(balance={result.get('balance')})")
            else:
                self.log(f"❌ delivery bet failed: {result.get('error')} "
                         f"(code={result.get('code')})")
        except Exception as exc:
            self.log(f"❌ delivery worker error: {type(exc).__name__}: {exc}")
        finally:
            if delivery_key:
                self._pending.discard(delivery_key)

    async def on_dot_ball(self, over_num, ball_num, deliveries_in_over=None):
        if deliveries_in_over is None:
            deliveries_in_over = ball_num
        await self.process_ball(over_num, ball_num, "dot",
                                event_kind="dot", deliveries_in_over=deliveries_in_over)