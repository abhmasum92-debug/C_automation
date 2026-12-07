"""Bet safety guard — reserve() synchronous, no await."""
from config import (
    MAX_BETS_PER_MATCH,
    MAX_STAKE_PER_MATCH,
    MIN_ODDS,
    MAX_BETS_PER_DELIVERY,
)


class BetGuard:
    def __init__(self, max_bets, max_stake, min_odds, max_per_delivery=1):
        self.max_bets  = max_bets
        self.max_stake = max_stake
        self.min_odds  = min_odds
        self.max_per_delivery = max_per_delivery
        self.killed    = False
        self._bets:   dict[str, int]   = {}
        self._staked: dict[str, float] = {}
        self._per_delivery: dict[tuple, int] = {}

    @staticmethod
    def _key(match_id):
        return str(match_id) if match_id else "global"

    def reserve(self, match_id, stake, coef, delivery_key=None):
        if self.killed:
            return False, "kill-switch চালু"
        try:
            cf = float(coef)
        except (TypeError, ValueError):
            return False, f"odds অবৈধ ({coef!r})"
        if cf != cf:
            return False, "odds NaN"
        if cf < self.min_odds:
            return False, f"odds {coef} < {self.min_odds}"

        k = self._key(match_id)

        dk = None
        if delivery_key and self.max_per_delivery:
            dk = (k, str(delivery_key))
            if self._per_delivery.get(dk, 0) >= self.max_per_delivery:
                return False, f"delivery '{delivery_key}' ইতিমধ্যে bet হয়েছে"

        n = self._bets.get(k, 0)
        s = self._staked.get(k, 0.0)
        if self.max_bets and n >= self.max_bets:
            return False, f"max bets ({self.max_bets}) পূর্ণ"
        if self.max_stake and s + stake > self.max_stake:
            return False, f"max stake ({self.max_stake}) ছাড়াবে"

        self._bets[k]   = n + 1
        self._staked[k] = s + stake
        if dk:
            self._per_delivery[dk] = self._per_delivery.get(dk, 0) + 1
        return True, ""

    def release(self, match_id, stake, delivery_key=None):
        k = self._key(match_id)
        if self._bets.get(k, 0) > 0:
            self._bets[k] -= 1
        if self._staked.get(k, 0) >= stake:
            self._staked[k] -= stake
        if delivery_key and self.max_per_delivery:
            dk = (k, str(delivery_key))
            if self._per_delivery.get(dk, 0) > 0:
                self._per_delivery[dk] -= 1
                if self._per_delivery[dk] == 0:
                    self._per_delivery.pop(dk, None)

    def kill(self):
        self.killed = True

    def resume(self):
        self.killed = False

    def configure(self, max_bets, max_stake, min_odds):
        if max_bets < 0 or max_stake < 0 or min_odds < 0:
            raise ValueError("Guard limits must be zero or greater")
        self.max_bets = max_bets
        self.max_stake = max_stake
        self.min_odds = min_odds

    def reset(self, match_id=None):
        if match_id is None:
            self._bets.clear()
            self._staked.clear()
            self._per_delivery.clear()
        else:
            k = self._key(match_id)
            self._bets.pop(k, None)
            self._staked.pop(k, None)
            for dk in list(self._per_delivery.keys()):
                if dk[0] == k:
                    self._per_delivery.pop(dk, None)

    def status(self):
        return {
            "killed": self.killed,
            "max_bets": self.max_bets,
            "max_stake": self.max_stake,
            "min_odds": self.min_odds,
            "max_per_delivery": self.max_per_delivery,
            "bets": dict(self._bets),
            "staked": dict(self._staked),
            "per_delivery": {f"{m}::{d}": c for (m, d), c in self._per_delivery.items()},
        }


guard = BetGuard(MAX_BETS_PER_MATCH, MAX_STAKE_PER_MATCH, MIN_ODDS, MAX_BETS_PER_DELIVERY)