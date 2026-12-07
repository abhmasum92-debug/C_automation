"""wicket_worker.py — config-driven fall-in-wicket bets."""
from __future__ import annotations

import asyncio

from config import BET_TYPE_WICKET_UNDER, WICKET_LINE_DEFAULT


class WicketWorker:
    def __init__(self, engine, match_id, log_callback=None,
                 stake_provider=None, market_cache=None,
                 cache_wait: float = 0.4,          # NEW
                 bet_timeout: float = 4.0,         # NEW
                 require_market: bool = False):    # NEW — False = old behavior preserved
        self.engine = engine
        self.match_id = match_id
        self.log = log_callback or (lambda m: None)
        self.stake_provider = stake_provider or (lambda: 15.0)
        self.market_cache = market_cache
        self.cache_wait = cache_wait
        self.bet_timeout = bet_timeout
        self.require_market = require_market
        self._pending = set()

    def _coef_for_line(self, line: float) -> float:
        """Deprecated fallback coef when market_cache is unavailable."""
        return 1.85

    async def _place_bet_safe(self, **kwargs):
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

    async def on_wicket(self, line_value=None, delivery_key=None,
                        over=None, delivery=None):
        """
        Optional `over` and `delivery` args enable real market_cache lookup.
        If omitted (or market_cache absent), falls back to hardcoded coef.
        """
        if delivery_key and delivery_key in self._pending:
            return
        if delivery_key:
            self._pending.add(delivery_key)
        try:
            if line_value is None:
                line_value = WICKET_LINE_DEFAULT
            try:
                line = float(line_value)
            except (TypeError, ValueError):
                line = WICKET_LINE_DEFAULT

            param = coef = None

            # Try real market if over/delivery known AND cache present
            if (self.market_cache is not None
                    and over is not None and delivery is not None):
                try:
                    entry = await self.market_cache.get(
                        BET_TYPE_WICKET_UNDER, int(over), int(delivery), line,
                        wait=self.cache_wait)
                except Exception:
                    entry = None
                if entry:
                    param = entry["param"]
                    coef = entry["coef"]
                elif self.require_market:
                    self.log(f"wicket: market unavailable for o{over}.{delivery} "
                             f"line={line} — skipped")
                    return

            # Fallback: hardcoded (only when market lookup wasn't possible)
            if param is None:
                if self.require_market:
                    self.log("wicket: market data unavailable and require_market=True — skipped")
                    return
                param = line
                coef = self._coef_for_line(line)
                self.log(f"⚠️ wicket: legacy mode (coef={coef}) — verify before trusting")

            stake = float(self.stake_provider())
            self.log(f"wicket: param={param}, coef={coef}, stake={stake}")

            result = await self._place_bet_safe(
                game_id=self.match_id, bet_type=BET_TYPE_WICKET_UNDER,
                param=param, coef=coef, stake=stake,
                player_id=0, delivery_key=delivery_key)

            if result.get("ok"):
                self.log(f"✅ wicket bet confirmed: #{result.get('bet_id')} "
                         f"(balance={result.get('balance')})")
            else:
                self.log(f"❌ wicket bet failed: {result.get('error')} "
                         f"(code={result.get('code')})")
            return result
        except Exception as exc:
            self.log(f"❌ wicket worker error: {type(exc).__name__}: {exc}")
            return {"ok": False, "error": str(exc), "code": -1}
        finally:
            if delivery_key:
                self._pending.discard(delivery_key)