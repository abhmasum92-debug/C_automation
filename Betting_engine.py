"""
Betting_engine.py
=================
Melbet betting engine with the 3-step betGUID confirmation protocol
captured from live traffic:

    Request 1 (no betGUID) -> Value.Id=0, waitTime=3000, betGUID="A"
    Request 2 (betGUID=A)  -> Value.Id=0, waitTime=1000, betGUID="B"
    Request 3 (betGUID=B)  -> Value.Id=91250072985, Success=true  ✅

Rules:
  - Value.Id > 0            => CONFIRMED, balance has been debited
  - Value.Id == 0           => PENDING, must retry with the returned betGUID
  - Success == false        => FAILED (check ErrorCode, e.g. 129 = line suspended)
"""

from __future__ import annotations

import asyncio
import base64
import json
import re
import time
from urllib.parse import parse_qs, urlparse

from bet_guard import guard
from config import (
    BET_API_PATH, LS_GROUP_KEY, LS_PARTNER_KEY, LS_USER_ID_KEY,
)


# Config-driven: BET_API_PATH from .env, fallback to Melbet default.
MAKE_BET_PATH = BET_API_PATH or "/service-api/LiveBet/Secure/MakeBetWeb"

# Local error codes (negative = not from Melbet)
CODE_GUARD_BLOCKED   = -200
CODE_CONFIRM_TIMEOUT = -102
CODE_NOT_LOGGED_IN   = -100

# Cookie names that only appear after a successful login on fatman platforms.
_AUTH_UID_COOKIES   = ("authenticated", "ua")
_AUTH_TOKEN_COOKIES = ("access_token", "user_token")


def _decode_jwt_payload(token: str) -> dict | None:
    """Decode JWT payload without verifying signature. Returns dict or None."""
    if not token or token.count(".") != 2:
        return None
    try:
        payload_b64 = token.split(".")[1]
        pad = "=" * (-len(payload_b64) % 4)
        raw = base64.urlsafe_b64decode(payload_b64 + pad)
        data = json.loads(raw)
        return data if isinstance(data, dict) else None
    except Exception:
        return None


class MelbetEngine:
    """Thin wrapper around the Melbet page for bet placement."""

    def __init__(self, page):
        self.page = page
        self._user_ctx: dict | None = None
        self._user_ctx_at: float = 0.0
        self.last_success: dict | None = None
        self.last_error: dict | None = None

    # ------------------------------------------------------------------
    #  User context (userId / group / partner)
    #  Source order:
    #    1) localStorage  (legacy sites)
    #    2) cookies + JWT (fatman / melbet-9008.pro)
    # ------------------------------------------------------------------
    async def _get_user_context(self) -> dict:
        # 30s cache — userId/group/partner are stable per session
        if (self._user_ctx is not None
                and self._user_ctx.get("userId")
                and (time.time() - self._user_ctx_at) < 30):
            return self._user_ctx

        ctx = {"userId": 0, "group": 1184, "partner": 8}

        # 1) localStorage
        try:
            ctx = await self.page.evaluate(
                """(keys) => ({
                    userId:  Number.parseInt(localStorage.getItem(keys.userId), 10)  || 0,
                    group:   Number.parseInt(localStorage.getItem(keys.group), 10)   || 1184,
                    partner: Number.parseInt(localStorage.getItem(keys.partner), 10) || 8,
                })""",
                {
                    "userId":  LS_USER_ID_KEY,
                    "group":   LS_GROUP_KEY,
                    "partner": LS_PARTNER_KEY,
                },
            )
        except Exception:
            pass

        # 2) Cookies + JWT fallback (canvas / fatman sites)
        if not ctx.get("userId"):
            uid = 0
            group = 1184
            partner = 8
            try:
                cookies = {c["name"]: c["value"]
                           for c in await self.page.context.cookies()}
            except Exception:
                cookies = {}

            # userId from cookie (authenticated / ua)
            for name in _AUTH_UID_COOKIES:
                v = (cookies.get(name) or "").strip()
                try:
                    n = int(v)
                    if n > 0:
                        uid = n
                        break
                except (ValueError, TypeError):
                    pass

            # group (xgr) / partner (pid) / userId (sub) from JWT
            for tok_name in _AUTH_TOKEN_COOKIES:
                payload = _decode_jwt_payload((cookies.get(tok_name) or "").strip())
                if not payload:
                    continue

                if not uid:
                    sub = str(payload.get("sub") or "")
                    cand = sub.rsplit("/", 1)[-1] if "/" in sub else sub
                    try:
                        n = int(cand)
                        if n > 0:
                            uid = n
                    except (ValueError, TypeError):
                        pass

                try:
                    xgr = int(payload.get("xgr") or 0)
                    if xgr > 0:
                        group = xgr
                except (ValueError, TypeError):
                    pass
                try:
                    pid = int(payload.get("pid") or 0)
                    if pid > 0:
                        partner = pid
                except (ValueError, TypeError):
                    pass

                if uid:
                    break

            ctx = {"userId": uid, "group": group, "partner": partner}

        if not ctx.get("userId"):
            self._user_ctx = None
            self._user_ctx_at = 0.0
            return ctx

        self._user_ctx = ctx
        self._user_ctx_at = time.time()
        return ctx

    # ------------------------------------------------------------------
    #  Current gameId from the page URL (fallback if caller has none)
    # ------------------------------------------------------------------
    async def get_current_game_id(self) -> str | None:
        try:
            url = self.page.url
            qs = parse_qs(urlparse(url).query)
            if "gameId" in qs:
                return qs["gameId"][0]
            m = re.findall(r"[-/](\d{6,})", url)
            return m[-1] if m else None
        except Exception:
            return None

    # ------------------------------------------------------------------
    #  Raw POST helper
    # ------------------------------------------------------------------
    async def _post_make_bet(self, payload: dict) -> dict:
        js = """
        async ({url, body}) => {
            try {
                const resp = await fetch(url, {
                    method: 'POST',
                    headers: {'Content-Type': 'application/json'},
                    credentials: 'include',
                    body: JSON.stringify(body)
                });
                const text = await resp.text();
                try { return JSON.parse(text); }
                catch { return {Success: false, Error: text.slice(0, 300), ErrorCode: -1}; }
            } catch (e) {
                return {Success: false, Error: String(e), ErrorCode: -2};
            }
        }
        """
        try:
            return await self.page.evaluate(js, {"url": MAKE_BET_PATH, "body": payload})
        except Exception as exc:
            return {"Success": False, "Error": f"page_eval: {exc}", "ErrorCode": -3}

    # ------------------------------------------------------------------
    #  GET helper (re-fetch a Melbet feed URL from inside the page)
    # ------------------------------------------------------------------
    async def fetch_json(self, url: str):
        js = """
        async (u) => {
            try {
                const r = await fetch(u, {credentials: 'include'});
                return await r.json();
            } catch (e) { return null; }
        }
        """
        try:
            return await self.page.evaluate(js, url)
        except Exception:
            return None

    # ------------------------------------------------------------------
    #  PUBLIC: place a bet (guard-protected)
    # ------------------------------------------------------------------
    async def place_bet(
        self,
        game_id,
        bet_type: int,
        param: float,
        coef: float,
        stake: float,
        player_id: int = 0,
        max_attempts: int = 8,
        delivery_key: str | None = None,
        guard_match_id=None,
    ) -> dict:
        gkey = guard_match_id if guard_match_id is not None else game_id
        allowed, reason = guard.reserve(gkey, stake, coef, delivery_key)
        if not allowed:
            err = {"ok": False, "error": f"guard: {reason}", "code": CODE_GUARD_BLOCKED}
            self.last_error = err
            return err

        try:
            result = await self._place_bet_inner(
                game_id, bet_type, param, coef, stake, player_id, max_attempts
            )
        except BaseException:
            raise

        if not result.get("ok") and result.get("code") != CODE_CONFIRM_TIMEOUT:
            guard.release(gkey, stake, delivery_key)
        return result

    # ------------------------------------------------------------------
    #  CORE: 3-step betGUID confirmation
    # ------------------------------------------------------------------
    async def _place_bet_inner(
        self,
        game_id,
        bet_type: int,
        param: float,
        coef: float,
        stake: float,
        player_id: int = 0,
        max_attempts: int = 8,
    ) -> dict:
        ctx = await self._get_user_context()
        if not ctx.get("userId"):
            err = {
                "ok": False,
                "error": ("Melbet-e login kora nei (userId cookie/localStorage e nei) "
                          "— main browser-e login kore abar chesta korun."),
                "code": CODE_NOT_LOGGED_IN,
            }
            self.last_error = err
            return err

        events = [{
            "GameId":       int(game_id),
            "Type":         int(bet_type),
            "Coef":         float(coef),
            "Param":        float(param),
            "PV":           None,
            "PlayerId":     int(player_id or 0),
            "Kind":         1,
            "InstrumentId": 0,
            "Seconds":      0,
            "Price":        0,
            "Expired":      0,
            "PlayersDuel":  [],
        }]

        guid: str | None = None
        for _attempt in range(max_attempts):
            payload = {
                "UserId":      ctx["userId"],
                "Events":      events,
                "Vid":         0,
                "partner":     ctx["partner"],
                "Group":       ctx["group"],
                "live":        True,
                "CheckCf":     1,
                "Lng":         "en",
                "notWait":     True,
                "IsPowerBet":  False,
                "Summ":        float(stake),
                "Source":      55,
                "OneClickBet": 1,
            }
            if guid:
                payload["betGUID"] = guid

            result = await self._post_make_bet(payload)

            if not result.get("Success"):
                code = int(result.get("ErrorCode") or 0)
                print(f"[bet-raw] response = {result}")
                err = {
                    "ok":        False,
                    "error":     result.get("Error") or f"code={code}",
                    "code":      code,
                    "fail_info": (result.get("Value") or {}).get("FailInfo"),
                    "raw":       result,
                }
                self.last_error = err
                return err

            value = result.get("Value") or {}
            bet_id = value.get("Id", 0)
            if bet_id and int(bet_id) > 0:
                ok = {
                    "ok":      True,
                    "bet_id":  int(bet_id),
                    "balance": value.get("Balance"),
                    "coupon":  value.get("Coupon"),
                }
                self.last_success = ok
                return ok

            new_guid = value.get("betGUID")
            if not new_guid:
                err = {"ok": False, "error": "no_guid_returned", "code": -101}
                self.last_error = err
                return err

            guid = new_guid
            await asyncio.sleep(0.02)

        err = {"ok": False, "error": "confirm_timeout", "code": CODE_CONFIRM_TIMEOUT}
        self.last_error = err
        return err