import asyncio
import gzip
import json
import math
import os
import random
import re
import time
from collections import OrderedDict, deque
from contextlib import asynccontextmanager
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qs, urlencode, urlparse
from urllib.request import Request as URLRequest, urlopen

import psutil
from fastapi import FastAPI, HTTPException, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse, Response
from pydantic import BaseModel, Field
from patchright.async_api import async_playwright
import uvicorn
import websockets

_ENV_KEYS_TO_CLEAR = (
    "ES_TOKEN",
    "ES_REST_TOKEN",
    "ES_REST_BASE",
    "ES_PUSH_TOKEN",
    "ES_PUSH_URL",
    "ENTITY_API_TOKEN",
    "ENTITY_REST_BASE",
    "ENTITY_PUSH_TOKEN",
    "ENTITY_PUSH_URL",
    "MELBET_URL",
    "BET_STAKE",
    "WEBHOOK_SECRET",
    "API_BEARER",
    "MAX_BETS_PER_MATCH",
    "MAX_STAKE_PER_MATCH",
    "MIN_ODDS",
    "OVER_ZERO_IS_LAST_BALL",
    "ENTITY_RAW_LOG",
    "CLEAR_PROFILE_ON_START",
)
for _k in _ENV_KEYS_TO_CLEAR:
    os.environ.pop(_k, None)
del _k, _ENV_KEYS_TO_CLEAR

from bet_guard import guard
from config import (
    ENTITY_API_TOKEN,
    ENTITY_PUSH_URL,
    ENTITY_REST_BASE,
    ENTITY_RAW_LOG,
    OVER_ZERO_IS_LAST_BALL,
    ENTITY_PUSH_INSECURE_SSL,
    WEBHOOK_SECRET,
    CLEAR_PROFILE_ON_START,
    BET_STAKE,
    profile_dir,
    LS_USER_ID_KEY,
)
from event_utils import classify_entity_event, entity_event_timestamps_ms
from Betting_engine import MelbetEngine
from delivery_worker import DeliveryWorker
from market_cache import DeliveryMarketCache
from batsman_worker import BatsmanWorker
from wicket_worker import WicketWorker
from odds_cache import odds_cache


# ============================================================
#  Time helper
# ============================================================
def _now_ms() -> int:
    return int(time.time() * 1000)


# ============================================================
#  Fixtures failure log deduplicator
# ============================================================
_fixtures_fail_ts: float = 0.0
_FIXTURES_FAIL_COOLDOWN = 60.0
_FIXTURES_CACHE_TTL = 10.0
_fixtures_last_attempt_at = 0.0
_fixtures_rest_loaded = False
_fixtures_refresh_task = None


def _log_fixtures_failure(status, err):
    global _fixtures_fail_ts
    now = time.time()
    if now - _fixtures_fail_ts < _FIXTURES_FAIL_COOLDOWN:
        return
    _fixtures_fail_ts = now
    print(f"[fixtures] REST unavailable (status={status}: {err}) — serving cached data")


# ============================================================
#  RAW LOG — background writer
# ============================================================
_RAW_LOG_PATH = Path(__file__).resolve().parent / "entity_raw.log"
_RAW_LOG_MAX = 25 * 1024 * 1024
_RAW_LOG_COUNT = 0
_RAW_LOG_DROPPED = 0
_RAW_LOG_ERROR = None
_RAW_LOG_STOP_REASON = None
_RAW_REVIEW_PENDING = None
_raw_q: asyncio.Queue = asyncio.Queue(maxsize=2000)
_RAW_REVIEW_TYPE_RE = r"(?:run[\s_-]?out|lbw|stump(?:ed|s)?|caught(?:\s+behind)?)"
_RAW_REVIEW_CHECK_RE = re.compile(
    rf"(?:\b{_RAW_REVIEW_TYPE_RE}\b.*\b(?:check(?:ing)?|review)\b"
    rf"|\b(?:check(?:ing)?|review)\b.*\b{_RAW_REVIEW_TYPE_RE}\b)",
    re.IGNORECASE,
)
_RAW_REVIEW_DECISION_RE = re.compile(
    rf"^\s*(?:out|wicket|{_RAW_REVIEW_TYPE_RE})[.!]*\s*$",
    re.IGNORECASE,
)


def _classify_raw_for_log(p):
    rd = p.get("response") if isinstance(p.get("response"), dict) else {}
    be = rd.get("ball_event")
    if be:
        ev = (be.get("ev") if isinstance(be, dict) else be) or ""
        return classify_entity_event(ev) or "other"
    if rd.get("match_info"):
        return "match_info"
    if rd.get("live"):
        return "live"
    return "other"


def _raw_review_context(payload):
    rd = payload.get("response") if isinstance(payload.get("response"), dict) else {}
    ball_event = rd.get("ball_event")
    if not ball_event:
        return None

    response_data = rd.get("data") if isinstance(rd.get("data"), dict) else {}
    event_text, data = _ball_event_details(ball_event, response_data)
    if not event_text.strip():
        return None

    match_info = rd.get("match_info") if isinstance(rd.get("match_info"), dict) else {}
    over_number, ball_number, xball = _event_position(data)
    values = {
        "match_id": rd.get("match_id")
        or data.get("match_id")
        or match_info.get("match_id"),
        "innings": data.get("inn") or data.get("inn_num"),
        "over": (
            over_number
            if over_number is not None
            else data.get("over") or data.get("over_number")
        ),
        "ball": (
            ball_number
            if ball_number is not None
            else data.get("ball") or data.get("ball_number")
        ),
        "xball": xball,
    }
    return {
        "event": event_text.strip(),
        **{
            key: (
                str(value).strip() if value is not None and str(value).strip() else None
            )
            for key, value in values.items()
        },
    }


def _is_raw_review_decision(event_text):
    text = event_text.strip()
    if re.search(r"\bnot\s+out\b", text, re.IGNORECASE):
        return True
    check_match = _RAW_REVIEW_CHECK_RE.search(text)
    if check_match:
        return bool(
            re.search(
                r"\b(?:not\s+out|out)\b", text[check_match.end() :], re.IGNORECASE
            )
        )
    if re.search(
        r"\b(?:3rd|third)\s+umpire\b.*\b(?:out|run[\s_-]?out|lbw|stump(?:ed|s)?|caught)\b",
        text,
        re.IGNORECASE,
    ):
        return True
    if re.search(
        r"\b(?:decision|confirmed|result)\b.*\b(?:out|run[\s_-]?out|lbw|stump(?:ed|s)?|caught)\b",
        text,
        re.IGNORECASE,
    ):
        return True
    return bool(_RAW_REVIEW_DECISION_RE.fullmatch(text))


def _same_raw_review_delivery(check, decision):
    for key in ("match_id", "innings", "over", "ball", "xball"):
        before = check.get(key)
        after = decision.get(key)
        if before and after and before != after:
            return False
    return True


def _log_entity_raw(p):
    global _RAW_LOG_DROPPED, _RAW_LOG_STOP_REASON, _RAW_REVIEW_PENDING
    if not ENTITY_RAW_LOG or _RAW_LOG_STOP_REASON:
        return
    try:
        _raw_q.put_nowait(p)
    except asyncio.QueueFull:
        _RAW_LOG_DROPPED += 1
        pass
        return

    context = _raw_review_context(p)
    if not context:
        return

    is_check = bool(_RAW_REVIEW_CHECK_RE.search(context["event"]))
    if _RAW_REVIEW_PENDING is None and is_check:
        _RAW_REVIEW_PENDING = context
    if (
        _RAW_REVIEW_PENDING is not None
        and _is_raw_review_decision(context["event"])
        and _same_raw_review_delivery(_RAW_REVIEW_PENDING, context)
    ):
        _RAW_LOG_STOP_REASON = "review_decision"
        _RAW_REVIEW_PENDING = None


def _write_raw_sync(p):
    global _RAW_LOG_COUNT, _RAW_LOG_ERROR, _RAW_LOG_STOP_REASON
    try:
        if _RAW_LOG_PATH.exists() and _RAW_LOG_PATH.stat().st_size > _RAW_LOG_MAX:
            _RAW_LOG_STOP_REASON = "size_cap"
            return
        tag = _classify_raw_for_log(p)
        with _RAW_LOG_PATH.open("a", encoding="utf-8") as f:
            f.write(f"[{tag}] " + json.dumps(p, ensure_ascii=False) + "\n")
        _RAW_LOG_COUNT += 1
        _RAW_LOG_ERROR = None
    except Exception as exc:
        _RAW_LOG_ERROR = f"{type(exc).__name__}: {exc}"
        print(f"⚠️ Entity raw log write failed: {_RAW_LOG_ERROR}")


async def _raw_writer():
    while True:
        p = await _raw_q.get()
        try:
            await asyncio.to_thread(_write_raw_sync, p)
        except Exception:
            pass


# ============================================================
#  BET PIPELINE
# ============================================================
def _new_timing_bucket():
    return {"count": 0, "total_ms": 0.0, "max_ms": 0.0, "last_ms": None}


def _record_timing(bucket, duration_ms):
    duration_ms = max(0.0, float(duration_ms))
    bucket["count"] += 1
    bucket["total_ms"] += duration_ms
    bucket["max_ms"] = max(bucket["max_ms"], duration_ms)
    bucket["last_ms"] = duration_ms


def _record_elapsed(bucket, started_at):
    duration_ms = (time.perf_counter() - started_at) * 1000
    _record_timing(bucket, duration_ms)
    return duration_ms


def _timing_summary(bucket):
    count = bucket["count"]
    return {
        "count": count,
        "last_ms": (
            round(bucket["last_ms"], 2) if bucket["last_ms"] is not None else None
        ),
        "avg_ms": round(bucket["total_ms"] / count, 2) if count else None,
        "max_ms": round(bucket["max_ms"], 2) if count else None,
    }


_worker_latency = {}


class BetPipeline:
    def __init__(self, maxsize=500):
        self._q: asyncio.Queue = asyncio.Queue(maxsize=maxsize)
        self._task = None
        self._dropped = 0
        self._processed = 0
        self._failed = 0
        self._queue_wait = _new_timing_bucket()
        self._dispatch_time = _new_timing_bucket()

    def start(self):
        if self._task is None or self._task.done():
            self._task = asyncio.create_task(self._worker(), name="bet_pipeline")

    def enqueue(self, event):
        try:
            self._q.put_nowait((event, time.perf_counter()))
            return True
        except asyncio.QueueFull:
            self._dropped += 1
            return False

    async def _worker(self):
        while True:
            try:
                event, enqueued_at = await self._q.get()
            except asyncio.CancelledError:
                return
            _record_elapsed(self._queue_wait, enqueued_at)
            dispatch_started_at = time.perf_counter()
            try:
                await _dispatch_entity_ball(event, enqueued_at=enqueued_at)
                self._processed += 1
            except Exception as e:
                self._failed += 1
                print(f"[bet] {type(e).__name__}: {e}")
            finally:
                _record_elapsed(self._dispatch_time, dispatch_started_at)

    def stats(self):
        return {
            "queued": self._q.qsize(),
            "processed": self._processed,
            "failed": self._failed,
            "dropped": self._dropped,
            "queue_wait_ms": _timing_summary(self._queue_wait),
            "dispatch_ms": _timing_summary(self._dispatch_time),
        }


# ============================================================
#  BROADCAST PIPELINE
# ============================================================
class _Client:
    __slots__ = ("ws", "q", "ev", "alive", "sent", "dropped")

    def __init__(self, ws):
        self.ws = ws
        self.q: OrderedDict = OrderedDict()
        self.ev = asyncio.Event()
        self.alive = True
        self.sent = 0
        self.dropped = 0


SNAPSHOT_TYPES = {
    "match_update",
    "match_info",
    "entity_snapshot",
    "entity_match_info",
}


class BroadcastPipeline:
    MAX_Q = 400
    SEND_TIMEOUT = 5.0

    def __init__(self):
        self._clients: dict[int, _Client] = {}
        self._seq = 0

    async def register(self, ws):
        await ws.accept()
        c = _Client(ws)
        self._clients[id(c)] = c
        asyncio.create_task(self._pump(c), name=f"bc_{id(c)}")
        return c

    def unregister(self, c):
        c.alive = False
        self._clients.pop(id(c), None)
        c.ev.set()

    @staticmethod
    def _key_for(msg):
        t = msg.get("type")
        if t in SNAPSHOT_TYPES:
            mid = msg.get("entity_match_id") or msg.get("worker")
            resp = msg.get("response")
            if not mid and isinstance(resp, dict):
                mid = resp.get("match_id")
            return f"{t}:{mid or 'x'}"
        return None

    def _enqueue(self, c, key, data):
        if key is None:
            self._seq += 1
            key = f"c{self._seq}"
        c.q[key] = data
        c.q.move_to_end(key)
        if len(c.q) > self.MAX_Q:
            c.q.popitem(last=False)
            c.dropped += 1
        c.ev.set()

    def publish(self, msg):
        if not self._clients:
            return
        key = self._key_for(msg)
        data = json.dumps(msg, ensure_ascii=False, separators=(",", ":"))
        for c in list(self._clients.values()):
            if c.alive:
                self._enqueue(c, key, data)

    def send_to(self, c, msg):
        if not c.alive:
            return
        data = json.dumps(msg, ensure_ascii=False, separators=(",", ":"))
        self._enqueue(c, self._key_for(msg), data)

    async def _pump(self, c):
        while c.alive:
            await c.ev.wait()
            c.ev.clear()
            while c.alive and c.q:
                _, data = c.q.popitem(last=False)
                try:
                    await asyncio.wait_for(c.ws.send_text(data), self.SEND_TIMEOUT)
                    c.sent += 1
                except Exception:
                    self.unregister(c)
                    try:
                        await c.ws.close()
                    except Exception:
                        pass
                    return


bet_pipeline = BetPipeline()
broadcast_pipeline = BroadcastPipeline()


def broadcast(msg):
    broadcast_pipeline.publish(msg)


def _mulling_log(worker, message):
    text = str(message).strip()
    if not text:
        return
    print(text)
    broadcast(
        {
            "type": "mulling_log",
            "worker": worker,
            "message": text,
            "_server_ts": _now_ms(),
        }
    )


def _is_expected_windows_connection_reset(context):
    exception = context.get("exception")
    message = context.get("message", "")
    return (
        os.name == "nt"
        and isinstance(exception, ConnectionResetError)
        and (
            getattr(exception, "winerror", None) == 10054
            or getattr(exception, "errno", None) == 10054
        )
        and "_ProactorBasePipeTransport._call_connection_lost" in message
    )


# ============================================================
#  Lifespan
# ============================================================
@asynccontextmanager
async def lifespan(_app):
    global entity_push_task
    loop = asyncio.get_running_loop()
    previous_exception_handler = loop.get_exception_handler()

    def handle_asyncio_exception(loop, context):
        if _is_expected_windows_connection_reset(context):
            return
        if previous_exception_handler is not None:
            previous_exception_handler(loop, context)
        else:
            loop.default_exception_handler(context)

    loop.set_exception_handler(handle_asyncio_exception)

    if CLEAR_PROFILE_ON_START:
        import shutil

        for name in ("main_chromium", "batsman_chromium", "wicket_chromium"):
            pdir = Path(profile_dir(name))
            if pdir.exists():
                try:
                    shutil.rmtree(pdir)
                    print(f"🧹 Cleared profile: {pdir.name}")
                except Exception as e:
                    print(f"⚠️ Could not clear {pdir.name}: {e}")

    bet_pipeline.start()
    if ENTITY_RAW_LOG:
        _spawn(_raw_writer())

    if not ENTITY_API_TOKEN:
        entity_push_state["status"] = "missing_token"
    elif entity_push_task is None or entity_push_task.done():
        entity_push_task = asyncio.create_task(entity_push_listener())

    if ENTITY_API_TOKEN and ENTITY_REST_BASE:
        _spawn(_prefetch_fixtures())

    yield

    if entity_push_task and not entity_push_task.done():
        entity_push_task.cancel()
        await asyncio.gather(entity_push_task, return_exceptions=True)
    odds_cache.stop_all()
    for kind, wc in list(worker_ctxs.items()):
        try:
            await wc.close()
        except Exception:
            pass
        worker_ctxs.pop(kind, None)
    if ctx:
        try:
            await ctx.close()
        except Exception:
            pass
    if pw:
        try:
            await pw.stop()
        except Exception:
            pass
    loop.set_exception_handler(previous_exception_handler)


app = FastAPI(title="Melbet Bot Dashboard", lifespan=lifespan)
BASE_DIR = Path(__file__).resolve().parent


BROWSER_LIGHT_ARGS = [
    "--no-first-run",
    "--no-default-browser-check",
    "--disable-extensions",
    "--disable-plugins-discovery",
    "--disable-component-update",
    "--disable-background-networking",
    "--disable-sync",
    "--disable-default-apps",
    "--disable-breakpad",
    "--disable-crash-reporter",
    "--disable-features=Translate,MediaRouter,OptimizationHints,NetworkServiceInProcess2",
    "--metrics-recording-only",
    "--mute-audio",
    "--disable-notifications",
    "--disable-popup-blocking",
    "--disable-dev-shm-usage",
    "--disable-background-timer-throttling",
    "--disable-renderer-backgrounding",
]


def browser_args(position="0,0", size="1100,720"):
    return list(BROWSER_LIGHT_ARGS) + [
        f"--window-size={size}",
        f"--window-position={position}",
    ]


def worker_headless():
    return os.getenv("WORKER_HEADLESS", "false").lower() in ("1", "true", "yes", "on")


def _proxy_cfg():
    """Return proxy config dict for Playwright launch, or None."""
    return {"server": _proxy_url} if _proxy_url else None


async def lower_chrome_priority(delay=2.5):
    await asyncio.sleep(delay)
    try:
        me = psutil.Process(os.getpid())
        for child in me.children(recursive=True):
            try:
                if (
                    "chrome" in child.name().lower()
                    or "chromium" in child.name().lower()
                ):
                    try:
                        child.nice(
                            psutil.BELOW_NORMAL_PRIORITY_CLASS
                            if os.name == "nt"
                            else 10
                        )
                    except (psutil.AccessDenied, psutil.NoSuchProcess):
                        pass
            except (psutil.AccessDenied, psutil.NoSuchProcess):
                pass
    except Exception:
        pass


# ============================================================
#  LOGIN DETECTION (cookie-based, canvas/fatman sites)
# ============================================================
_login_override_until = 0.0

# Cookies that only appear after a successful login on the fatman platform.
_AUTH_UID_COOKIES = ("authenticated", "ua")
_AUTH_TOKEN_COOKIES = ("user_token", "access_token")


@app.post("/api/confirm-login")
async def confirm_login():
    global _login_override_until
    _login_override_until = time.time() + 3600  # valid for 1 hour
    return {"status": "success", "valid_until": _login_override_until}


async def is_logged_in(tp):
    """Detect login state from cookies.

    Canvas sites (fatman/melbet) render everything into <canvas>, so
    document.innerText and localStorage are useless. Auth lives in cookies,
    including httpOnly ones that Playwright's context.cookies() CAN read.
    """
    if time.time() < _login_override_until:
        return True
    if tp is None:
        return False
    try:
        cks = {c["name"]: c["value"] for c in await tp.context.cookies()}
    except Exception as exc:
        print(f"⚠️ login cookie read: {type(exc).__name__}: {exc}")
        return False

    # 1) numeric user id cookie (e.g. authenticated=1890106939)
    for name in _AUTH_UID_COOKIES:
        v = (cks.get(name) or "").strip()
        try:
            if v and int(v) > 0:
                return True
        except ValueError:
            pass

    # 2) JWT auth token cookie (existence + shape sanity)
    for name in _AUTH_TOKEN_COOKIES:
        v = (cks.get(name) or "").strip()
        if v and len(v) > 40 and v.count(".") == 2:
            return True

    return False


async def wait_logged_in(tp, timeout=8.0, interval=0.5):
    """Poll login state — avoids false negatives during SPA boot."""
    try:
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout
        while loop.time() < deadline:
            if await is_logged_in(tp):
                return True
            await asyncio.sleep(interval)
    except Exception:
        return False
    return False


_bg_tasks: set = set()


def _spawn(coro):
    task = asyncio.create_task(coro)
    _bg_tasks.add(task)
    task.add_done_callback(_bg_tasks.discard)
    return task


# ============================================================
#  State
# ============================================================
pw = None
ctx, page = None, None
engine = None

worker_delivery = worker_batsman = worker_wicket = None
delivery_cache = None
worker_ctxs: dict = {}
worker_pages: dict = {}
worker_engines: dict = {}

current_match_id = None
detected_match_id = None
locked_melbet_id = None
active_entity_match_id = None
verified_match_url = None
preview_entity_match_id = None
_last_seen_entity_mid = None

entity_push_task = None
armed_workers: set = set()
entity_fixture_cache: dict = {}
entity_last_state: dict = {}
entity_last_raw: dict = {}
_entity_debug_log = deque(maxlen=20)
_processed_event_keys = deque()
_processed_event_key_set: set = set()
_MAX_PROCESSED_EVENTS = 2000

# Per-match striker runs cache for dynamic batsman line
striker_runs_cache: dict[str, dict[str, int]] = {}

entity_push_state = {
    "status": "disconnected",
    "messages": 0,
    "last_message_at": None,
    "last_error": None,
}

_runtime_stake = BET_STAKE
_proxy_url = ""
_main_launch_lock = asyncio.Lock()


# ============================================================
#  Reset helpers
# ============================================================
def _reset_main_state():
    global ctx, page, engine
    global detected_match_id, locked_melbet_id
    global current_match_id, active_entity_match_id, verified_match_url
    global preview_entity_match_id, _last_seen_entity_mid
    global worker_delivery, worker_batsman, worker_wicket

    if current_match_id:
        try:
            odds_cache.stop(current_match_id)
        except Exception:
            pass
    ctx = page = engine = None
    detected_match_id = locked_melbet_id = None
    current_match_id = active_entity_match_id = verified_match_url = None
    preview_entity_match_id = _last_seen_entity_mid = None
    worker_delivery = worker_batsman = worker_wicket = None
    armed_workers.clear()


def _reset_worker_state(kind):
    worker_ctxs.pop(kind, None)
    worker_pages.pop(kind, None)
    worker_engines.pop(kind, None)
    armed_workers.discard(kind)


async def _main_alive():
    if ctx is None:
        return False
    try:
        if page is not None and not page.is_closed():
            await asyncio.wait_for(page.title(), timeout=2.0)
            return True
    except Exception:
        return False
    try:
        return bool(ctx.pages)
    except Exception:
        return False


def _bind_main_close_handlers():
    bound_ctx = ctx
    if bound_ctx is None:
        return

    async def _on_close(_=None):
        if ctx is not bound_ctx:
            return
        _reset_main_state()
        broadcast({"type": "browser_closed", "target": "main", "_server_ts": _now_ms()})
        for k in ("delivery", "batsman", "wicket"):
            broadcast(
                {
                    "type": "mulling_status",
                    "worker": k,
                    "enabled": False,
                    "_server_ts": _now_ms(),
                }
            )

    try:
        bound_ctx.on("close", lambda *_: _spawn(_on_close()))
    except Exception:
        pass


def _bind_worker_close_handlers(kind, wctx):
    if wctx is None:
        return

    async def _on_close(_=None):
        _reset_worker_state(kind)
        broadcast({"type": "browser_closed", "target": kind, "_server_ts": _now_ms()})
        broadcast(
            {
                "type": "mulling_status",
                "worker": kind,
                "enabled": False,
                "_server_ts": _now_ms(),
            }
        )

    try:
        wctx.on("close", lambda *_: _spawn(_on_close()))
    except Exception:
        pass


# ============================================================
#  Entity helpers
# ============================================================
def _event_position(data):
    raw_over = data.get("over")
    on = bn = None
    try:
        ot = str(raw_over).strip()
        if "." in ot:
            op, bp = ot.split(".", 1)
            on = int(op)
            bn = int(bp) if bp else 1
        elif ot:
            on = int(float(ot))
    except (TypeError, ValueError):
        pass
    px = None
    try:
        if data.get("xball") is not None:
            px = int(data["xball"])
    except (TypeError, ValueError):
        pass
    for c in (px, data.get("ball")):
        try:
            if c is not None:
                bn = int(c)
                break
        except (TypeError, ValueError):
            continue
    if OVER_ZERO_IS_LAST_BALL and bn == 0 and on:
        on -= 1
        bn = 6
    return on, bn, px


def _ball_event_details(ball_event, response_data):
    data = dict(response_data)
    if not isinstance(ball_event, dict):
        return str(ball_event or ""), data

    nested = ball_event.get("data")
    if isinstance(nested, dict):
        data.update(nested)
    data.update(
        {
            key: value
            for key, value in ball_event.items()
            if key not in {"data", "ev", "event"} and value is not None
        }
    )
    event_text = (
        ball_event.get("ev")
        or ball_event.get("event")
        or (
            nested.get("ev") or nested.get("event")
            if isinstance(nested, dict)
            else None
        )
        or data.get("ev")
        or data.get("event")
    )
    return str(event_text or ""), data


def _remember_event(mid, eid):
    key = f"{mid}:{eid}"
    if key in _processed_event_key_set:
        return False
    if len(_processed_event_keys) >= _MAX_PROCESSED_EVENTS:
        _processed_event_key_set.discard(_processed_event_keys.popleft())
    _processed_event_keys.append(key)
    _processed_event_key_set.add(key)
    return True


def _fixture_from_push(mid, info):
    ta = info.get("teama") if isinstance(info.get("teama"), dict) else {}
    tb = info.get("teamb") if isinstance(info.get("teamb"), dict) else {}
    title = (
        info.get("title")
        or info.get("short_title")
        or " vs ".join(n for n in (ta.get("name"), tb.get("name")) if n)
        or "Unknown match"
    )
    return {
        "match_id": str(mid),
        "title": title,
        "team_a": ta.get("name") or "",
        "team_b": tb.get("name") or "",
        "format": info.get("format_str") or "—",
        "status": info.get("status_str") or "Live",
        "date_start": info.get("date_start_ist") or info.get("date_start") or "",
    }


def _extract_game_id(url):
    if not url:
        return None
    try:
        qs = parse_qs(urlparse(url).query)
        if "gameId" in qs:
            return qs["gameId"][0]
    except Exception:
        pass
    m = re.findall(r"[-/](\d{6,})", url)
    if m:
        return m[-1]
    m = re.findall(r"(\d{6,})", url)
    return m[-1] if m else None


def _extract_score(mi, li, bd):
    runs = wickets = None
    ls = li.get("live_score") if isinstance(li.get("live_score"), dict) else {}
    ta = mi.get("teama") if isinstance(mi.get("teama"), dict) else {}
    for src in (ls, li, bd, ta):
        if not isinstance(src, dict):
            continue
        if runs is None:
            for k in ("scores", "score", "runs", "team_score", "total_runs"):
                v = src.get(k)
                if v not in (None, ""):
                    s = str(v)
                    if "/" in s:
                        p = s.split("/", 1)
                        runs = runs or p[0].strip()
                        if wickets is None:
                            wickets = p[1].split("(")[0].strip()
                    else:
                        runs = s
                    break
        if wickets is None:
            for k in ("wickets", "team_wickets", "total_wickets"):
                v = src.get(k)
                if v not in (None, ""):
                    wickets = str(v)
                    break
    if runs is None:
        return None
    return f"{runs} - {wickets or 0}"


def _update_bat_state(state, mi, li, bd):
    ta = mi.get("teama") if isinstance(mi.get("teama"), dict) else {}
    tb = mi.get("teamb") if isinstance(mi.get("teamb"), dict) else {}
    for side, t in (("a", ta), ("b", tb)):
        if t.get("team_id") is not None:
            state[f"{side}_id"] = str(t["team_id"])
        if t.get("name"):
            state[f"{side}_name"] = t["name"]
    inn = li.get("live_inning") if isinstance(li.get("live_inning"), dict) else {}
    bid = (
        li.get("batting_team_id")
        or inn.get("batting_team_id")
        or bd.get("batting_team_id")
    )
    side = None
    if bid is not None:
        bid = str(bid)
        if bid == state.get("a_id"):
            side = "a"
        elif bid == state.get("b_id"):
            side = "b"
    if side is None and (ta or tb):
        a_sc = bool(ta.get("scores_full") or ta.get("scores"))
        b_sc = bool(tb.get("scores_full") or tb.get("scores"))
        if a_sc and not b_sc:
            side = "a"
        elif b_sc and not a_sc:
            side = "b"
    if side:
        state["bat_side"] = side
        state["bat_name"] = state.get(f"{side}_name")


def _remember_over_event(state, event):
    over = event.get("over_number")
    ball = event.get("ball_number")
    if over is None:
        return

    text = str(event.get("event") or "").strip().lower()
    kind = event.get("kind")
    is_bye = text.startswith(("bye", "leg bye", "leg-bye", "leg_bye", "legbye"))
    if kind == "intermediate" and not is_bye:
        return

    is_extra = kind == "other" or is_bye
    position = (
        event.get("xball") if is_extra and event.get("xball") is not None else ball
    )
    if position is None:
        return

    over_key = (str(event.get("innings") or ""), over)
    if state.get("_ball_history_over") != over_key:
        state["_ball_history_over"] = over_key
        state["_ball_history"] = {}

    history = state["_ball_history"]
    event_key = f"{'x' if is_extra else 'l'}:{position}"
    history[event_key] = event


_OVER_COMPLETE_RE = re.compile(
    r"^(?:over[\s_-]?end|end[\s_-]?of[\s_-]?over|"
    r"over[\s_-]?(?:complete[d]?|done)|over\s+\d+[\s_-]?(?:end|complete[d]?|done))\b"
    r"|^over[.!]*$",
    re.IGNORECASE,
)


def _guard_payload():
    return {"type": "guard_status", "_server_ts": _now_ms(), **guard.status()}


def fetch_entity_fixtures(status):
    q = urlencode(
        {"token": ENTITY_API_TOKEN, "status": status, "per_page": 50, "paged": 1}
    )
    req = URLRequest(
        f"{ENTITY_REST_BASE}/matches?{q}", headers={"Accept": "application/json"}
    )
    try:
        with urlopen(req, timeout=15) as r:
            data = json.loads(r.read().decode("utf-8"))
    except HTTPError as e:
        raise RuntimeError(f"HTTP {e.code}") from None
    except (URLError, TimeoutError, json.JSONDecodeError) as e:
        raise RuntimeError(f"{type(e).__name__}") from None
    if not isinstance(data, dict) or data.get("status") != "ok":
        api_status = (
            data.get("status") if isinstance(data, dict) else type(data).__name__
        )
        api_message = (
            (data.get("message") or data.get("msg") or data.get("reason"))
            if isinstance(data, dict)
            else ""
        )
        detail = f": {api_message}" if api_message else ""
        raise RuntimeError(f"API response status={api_status!r}{detail}")
    rd = data.get("response")
    if not isinstance(rd, dict):
        raise RuntimeError("API response object missing")
    items = rd.get("items")
    if not isinstance(items, list):
        raise RuntimeError("API response.items missing or invalid")
    out = []
    for it in items:
        if not isinstance(it, dict) or not it.get("match_id"):
            continue
        ta = it.get("teama") if isinstance(it.get("teama"), dict) else {}
        tb = it.get("teamb") if isinstance(it.get("teamb"), dict) else {}
        title = (
            it.get("title")
            or it.get("short_title")
            or " vs ".join(n for n in (ta.get("name"), tb.get("name")) if n)
            or "Unknown match"
        )
        out.append(
            {
                "match_id": str(it["match_id"]),
                "title": title,
                "team_a": ta.get("name") or "",
                "team_b": tb.get("name") or "",
                "format": it.get("format_str") or "—",
                "status": it.get("status_str")
                or {
                    "3": "Live",
                    "1": "Upcoming",
                    "2": "Completed",
                    "4": "Cancelled",
                }.get(status, "Unknown"),
                "date_start": it.get("date_start_ist") or it.get("date_start") or "",
            }
        )
    return out


def fetch_entity_live(mid):
    q = urlencode({"token": ENTITY_API_TOKEN})
    req = URLRequest(
        f"{ENTITY_REST_BASE}/matches/{mid}/info?{q}",
        headers={"Accept": "application/json"},
    )
    try:
        with urlopen(req, timeout=15) as r:
            data = json.loads(r.read().decode("utf-8"))
    except HTTPError as e:
        raise RuntimeError(f"HTTP {e.code}") from None
    except (URLError, TimeoutError, json.JSONDecodeError) as e:
        raise RuntimeError(f"{type(e).__name__}") from None
    if not isinstance(data, dict) or data.get("status") != "ok":
        raise RuntimeError("invalid")
    resp = data.get("response")
    if not isinstance(resp, dict):
        raise RuntimeError("invalid body")
    return resp


async def _preview_rest_fill(mid):
    if not (ENTITY_API_TOKEN and ENTITY_REST_BASE):
        return
    try:
        resp = await asyncio.to_thread(fetch_entity_live, mid)
    except Exception:
        return
    li = resp.get("live") if isinstance(resp.get("live"), dict) else resp
    st = entity_last_state.setdefault(mid, {})
    mi = (
        resp.get("match_info")
        if isinstance(resp.get("match_info"), dict)
        else ((entity_last_raw.get(mid) or {}).get("match_info") or {})
    )
    entity_last_raw[mid] = {"match_info": mi, "live": li}
    _update_bat_state(st, mi, li, {})
    if mid in (str(preview_entity_match_id), str(active_entity_match_id)):
        broadcast(
            {
                "type": "match_info",
                "_server_ts": _now_ms(),
                "bat_side": st.get("bat_side"),
                "bat_team": st.get("bat_name"),
                "response": {"match_id": mid},
            }
        )


async def _prefetch_fixtures():
    if not (ENTITY_API_TOKEN and ENTITY_REST_BASE):
        return
    try:
        statuses = ("3", "1")
        groups = await asyncio.gather(
            *(asyncio.to_thread(fetch_entity_fixtures, s) for s in statuses),
            return_exceptions=True,
        )
        count = 0
        for status, g in zip(statuses, groups):
            if isinstance(g, Exception):
                _log_fixtures_failure(f"prefetch-{status}", g)
                continue
            for f in g:
                entity_fixture_cache[f["match_id"]] = f
                count += 1
        if count:
            print(f"[prefetch] cached {count} fixtures")
    except Exception as e:
        _log_fixtures_failure("prefetch", e)


async def _refresh_fixture_cache():
    global _fixtures_last_attempt_at, _fixtures_rest_loaded
    _fixtures_last_attempt_at = time.monotonic()
    statuses = ("3", "1", "2", "4")
    try:
        groups = await asyncio.gather(
            *(asyncio.to_thread(fetch_entity_fixtures, status) for status in statuses),
            return_exceptions=True,
        )
    except Exception as exc:
        _log_fixtures_failure("all", exc)
        return

    succeeded = 0
    for status, group in zip(statuses, groups):
        if isinstance(group, Exception):
            _log_fixtures_failure(status, group)
            continue
        succeeded += 1
        for fixture in group:
            entity_fixture_cache[fixture["match_id"]] = fixture

    if succeeded:
        _fixtures_rest_loaded = True


def _schedule_fixture_refresh():
    global _fixtures_refresh_task
    if _fixtures_refresh_task is None or _fixtures_refresh_task.done():
        _fixtures_refresh_task = asyncio.create_task(
            _refresh_fixture_cache(), name="entity_fixture_refresh"
        )
    return _fixtures_refresh_task


# ============================================================
#  Dispatch — workers independent, delivery_key per category
# ============================================================
async def _run_worker(name, coro, enqueued_at=None, source_lag_ms=None, bet_type=None):
    started_at = time.perf_counter()
    status = "skipped"
    bet_id = None
    if bet_type:
        broadcast(
            {
                "type": "bet_status",
                "worker": name,
                "bet_type": bet_type,
                "status": "processing",
                "_server_ts": _now_ms(),
            }
        )
    try:
        result = await coro
        if isinstance(result, dict) and isinstance(result.get("ok"), bool):
            status = "confirmed" if result["ok"] else "failed"
            bet_id = result.get("bet_id")
    except asyncio.CancelledError:
        status = "cancelled"
        raise
    except Exception as exc:
        status = "failed"
        print(f"⚠️ {name} worker: {type(exc).__name__}: {exc}")
        broadcast(
            {
                "type": "worker_error",
                "worker": name,
                "_server_ts": _now_ms(),
                "message": f"{type(exc).__name__}: {exc}",
            }
        )
    finally:
        if bet_type:
            message = {
                "type": "bet_status",
                "worker": name,
                "bet_type": bet_type,
                "status": status,
                "_server_ts": _now_ms(),
            }
            if bet_id is not None:
                message["bet_id"] = bet_id
            broadcast(message)
        metrics = _worker_latency.setdefault(
            name,
            {
                "execution_ms": _new_timing_bucket(),
                "event_to_done_ms": _new_timing_bucket(),
                "source_to_done_estimate_ms": _new_timing_bucket(),
            },
        )
        _record_elapsed(metrics["execution_ms"], started_at)
        if enqueued_at is not None:
            event_to_done_ms = (time.perf_counter() - enqueued_at) * 1000
            _record_timing(metrics["event_to_done_ms"], event_to_done_ms)
            if isinstance(source_lag_ms, (int, float)):
                _record_timing(
                    metrics["source_to_done_estimate_ms"],
                    source_lag_ms + event_to_done_ms,
                )


async def _dispatch_entity_ball(event, enqueued_at=None):
    if (
        not current_match_id
        or not active_entity_match_id
        or event["entity_match_id"] != str(active_entity_match_id)
        or not event.get("event_id")
    ):
        return

    over = event.get("over_number")
    ball = event.get("ball_number")
    kind = event.get("kind")
    dispatch_delivery = (
        kind in {"dot", "wicket", "four", "six"}
        and "delivery" in armed_workers
        and worker_delivery is not None
        and over is not None
        and ball is not None
    )
    dispatch_wicket = (
        kind == "wicket" and "wicket" in armed_workers and worker_wicket is not None
    )
    dispatch_batsman = (
        kind == "wicket"
        and "batsman" in armed_workers
        and worker_batsman is not None
    )

    if not (dispatch_delivery or dispatch_wicket or dispatch_batsman):
        return
    if not _remember_event(event["entity_match_id"], event["event_id"]):
        return

    def schedule_worker(name, coro, bet_type):
        _spawn(
            _run_worker(
                name,
                coro,
                enqueued_at=enqueued_at,
                source_lag_ms=event.get("lag_ms"),
                bet_type=bet_type,
            )
        )

    base_key = f"o{over}_b{ball}" if over is not None and ball is not None else None

    if dispatch_delivery:
        delivery_key = f"{base_key}:delivery" if base_key else None
        bet_types = {
            "dot": "0.5 UNDER",
            "wicket": "0.5 UNDER",
            "four": "4/6 OVER",
            "six": "4/6 OVER",
        }
        schedule_worker(
            "delivery",
            worker_delivery.process_ball(
                over,
                ball,
                event["event"],
                event_kind=kind,
                delivery_key=delivery_key,
                deliveries_in_over=event.get("deliveries_in_over"),
            ),
            bet_types[kind],
        )

    if dispatch_wicket:
        delivery_key = f"{base_key}:wicket" if base_key else None
        schedule_worker(
            "wicket",
            worker_wicket.on_wicket(delivery_key=delivery_key),
            "WICKET",
        )

    if dispatch_batsman:
        striker_name = str(event.get("striker") or "").strip()
        if striker_name:
            delivery_key = f"{base_key}:batsman" if base_key else None
            striker_runs = striker_runs_cache.get(
                str(event["entity_match_id"]), {}
            ).get(striker_name)
            line_value = (
                "31.5" if striker_runs is None else f"{striker_runs + 0.5:.1f}"
            )
            schedule_worker(
                "batsman",
                worker_batsman.on_batsman_runs(
                    striker_name=striker_name,
                    striker_id=event.get("striker_id"),
                    line_value=line_value,
                    delivery_key=delivery_key,
                ),
                "BATSMAN",
            )


@app.post("/api/mulling/{worker_kind}")
async def set_mulling(worker_kind: str, data: MullingRequest):
    global worker_delivery, worker_batsman, worker_wicket, delivery_cache
    if worker_kind not in {"delivery", "batsman", "wicket"}:
        raise HTTPException(404, "Unknown worker")
    if not current_match_id:
        return {"status": "error", "message": "Verify a match first"}
    if not active_entity_match_id:
        return {"status": "error", "message": "No entity match active"}
    if data.enabled and guard.killed:
        return {"status": "error", "message": "Kill-switch ON"}

    if data.enabled:
        if worker_kind == "delivery":
            if engine is None or ctx is None or not await _main_alive():
                return {"status": "error", "message": "Main browser not running"}
            if not await wait_logged_in(page):
                origin = urlparse(page.url).netloc
                return {"status": "error",
                        "message": (f"Main browser login not detected for {origin}. "
                                    "Log in on this browser page and try again.")}
            if delivery_cache:
                await delivery_cache.stop()
                odds_cache.attach_market_cache(None)
            delivery_cache = DeliveryMarketCache(
                engine, current_match_id,
                log=lambda message: _mulling_log("delivery", message),
                is_active=lambda: "delivery" in armed_workers and bool(current_match_id),
                poll_interval=0.15,
                max_age=0.8,
                parallel_poll=True,
            )
            await delivery_cache.start()
            odds_cache.attach_market_cache(delivery_cache)
            worker_delivery = DeliveryWorker(
                engine, current_match_id,
                log_callback=lambda message: _mulling_log(worker_kind, message),
                stake_provider=lambda: _runtime_stake,
                market_cache=delivery_cache,
                cache_wait=0.15,
                bet_timeout=2.5,
                require_market=True,
            )
        elif worker_kind == "batsman":
            if not worker_engines.get("batsman"):
                return {"status": "error", "message": "Batsman browser not launched"}
            _wp = worker_pages.get("batsman")
            if not _wp or not await is_logged_in(_wp):
                return {"status": "error",
                        "message": "Batsman browser-e Melbet login kora nei — login kore abar chesta korun."}
            worker_batsman = BatsmanWorker(
                worker_engines["batsman"], current_match_id,
                log_callback=lambda message: _mulling_log(worker_kind, message),
                stake_provider=lambda: _runtime_stake,
                market_cache=delivery_cache,
                cache_wait=0.15,
                bet_timeout=2.5,
                require_market=False,   # ← False (market_cache has no batsman data)
            )
            if verified_match_url:
                try:
                    wp = worker_pages.get("batsman")
                    if wp and verified_match_url not in wp.url:
                        await wp.goto(verified_match_url, wait_until="domcontentloaded", timeout=20000)
                except Exception: pass
        elif worker_kind == "wicket":
            if not worker_engines.get("wicket"):
                return {"status": "error", "message": "Wicket browser not launched"}
            _wp = worker_pages.get("wicket")
            if not _wp or not await is_logged_in(_wp):
                return {"status": "error",
                        "message": "Wicket browser-e Melbet login kora nei — login kore abar chesta korun."}
            worker_wicket = WicketWorker(
                worker_engines["wicket"], current_match_id,
                log_callback=lambda message: _mulling_log(worker_kind, message),
                stake_provider=lambda: _runtime_stake,
                market_cache=delivery_cache,
                cache_wait=0.15,
                bet_timeout=2.5,
                require_market=False,   # ← False
            )
            if verified_match_url:
                try:
                    wp = worker_pages.get("wicket")
                    if wp and verified_match_url not in wp.url:
                        await wp.goto(verified_match_url, wait_until="domcontentloaded", timeout=20000)
                except Exception: pass
        armed_workers.add(worker_kind)
    else:
        armed_workers.discard(worker_kind)
        if worker_kind == "delivery" and delivery_cache:
            await delivery_cache.stop()
            delivery_cache = None
            odds_cache.attach_market_cache(None)
    broadcast({"type": "mulling_status", "worker": worker_kind, "enabled": data.enabled,
               "_server_ts": _now_ms()})
    return {"status": "success",
            "message": f"{worker_kind} {'ON' if data.enabled else 'OFF'}"}


# ============================================================
#  Entity message handler
# ============================================================
async def _handle_entity_message(payload):
    global _last_seen_entity_mid
    rd = payload.get("response")
    if not isinstance(rd, dict):
        return
    mi = rd.get("match_info") if isinstance(rd.get("match_info"), dict) else {}
    li = rd.get("live") if isinstance(rd.get("live"), dict) else {}
    bd = rd.get("data") if isinstance(rd.get("data"), dict) else {}
    mid = (
        rd.get("match_id")
        or mi.get("match_id")
        or li.get("match_id")
        or bd.get("match_id")
    )
    if not mid:
        return
    mid = str(mid)

    # Refresh striker runs cache from live.batsmen
    if isinstance(li, dict):
        batsmen = li.get("batsmen")
        if isinstance(batsmen, list):
            cache = striker_runs_cache.setdefault(mid, {})
            for b in batsmen:
                if isinstance(b, dict) and b.get("name"):
                    try:
                        cache[b["name"]] = int(b.get("runs", 0) or 0)
                    except (TypeError, ValueError):
                        pass

    state = entity_last_state.setdefault(mid, {})

    if preview_entity_match_id:
        is_shown = mid == str(preview_entity_match_id)
    elif active_entity_match_id:
        is_shown = mid == str(active_entity_match_id)
    elif _last_seen_entity_mid is None:
        is_shown = True
    else:
        is_shown = mid == _last_seen_entity_mid
    is_active = bool(active_entity_match_id and mid == str(active_entity_match_id))
    if is_shown:
        _last_seen_entity_mid = mid

    teams_changed = False
    if mi:
        ta = mi.get("teama") if isinstance(mi.get("teama"), dict) else {}
        tb = mi.get("teamb") if isinstance(mi.get("teamb"), dict) else {}
        if ta.get("name") or tb.get("name") or mi.get("title"):
            entity_fixture_cache[mid] = _fixture_from_push(mid, mi)
            teams = (
                " vs ".join(n for n in (ta.get("name"), tb.get("name")) if n)
                or mi.get("title")
                or ""
            )
            if teams and teams != state.get("teams"):
                state["teams"] = teams
                teams_changed = True
    if not state.get("teams"):
        fx = entity_fixture_cache.get(mid, {})
        if fx.get("title") and fx["title"] != "Unknown match":
            state["teams"] = fx["title"]
            teams_changed = True
    if is_shown and state.get("teams") and teams_changed:
        broadcast(
            {
                "type": "entity_match_info",
                "_server_ts": _now_ms(),
                "entity_match_id": mid,
                "teams": state["teams"],
            }
        )

    _update_bat_state(state, mi, li, bd)

    be = rd.get("ball_event")
    if mi or li:
        prev = entity_last_raw.get(mid, {})
        entity_last_raw[mid] = {
            "match_info": mi or prev.get("match_info") or {},
            "live": li or prev.get("live") or {},
        }
        if is_shown and not be:
            broadcast(
                {
                    "type": "match_info",
                    "_server_ts": _now_ms(),
                    "bat_side": state.get("bat_side"),
                    "bat_team": state.get("bat_name"),
                    "response": {"match_id": mid},
                }
            )

    if not be:
        s = _extract_score(mi, li, bd)
        ls = li.get("live_score") if isinstance(li.get("live_score"), dict) else {}
        if s:
            state["score"] = s
            if is_shown:
                last_ev = state.get("event") or {}
                over_field = last_ev.get("over") or ls.get("overs")
                last_event_brief = None
                if last_ev:
                    last_event_brief = {
                        "over": last_ev.get("over"),
                        "ball_number": last_ev.get("ball_number"),
                        "event": last_ev.get("event"),
                        "kind": last_ev.get("kind"),
                        "event_id": last_ev.get("event_id"),
                    }
                broadcast(
                    {
                        "type": "match_update",
                        "_server_ts": _now_ms(),
                        "entity_match_id": mid,
                        "score": s,
                        "over": over_field,
                        "bat_side": state.get("bat_side"),
                        "bat_team": state.get("bat_name"),
                        "last_event": last_event_brief,
                        "history": list(state.get("_ball_history", {}).values()),
                    }
                )
        return

    et, bd = _ball_event_details(be, bd)

    on, bn, xb = _event_position(bd)
    eid = bd.get("event_id") or bd.get("id") or rd.get("event_id")
    if eid is None and (on is not None or bn is not None):
        eid = "|".join(
            "" if v is None else str(v)
            for v in (bd.get("inn") or bd.get("inn_num"), on, bn, xb)
        )
    eid = str(eid) if eid is not None else ""

    score = _extract_score(mi, li, {}) or state.get("score")

    event = {
        "type": "entity_ball_event",
        "entity_match_id": mid,
        "event_id": eid,
        "event": et,
        "kind": classify_entity_event(et),
        "over": bd.get("over"),
        "over_number": on,
        "ball_number": bn,
        "xball": xb,
        "raw_over": bd.get("over"),
        "raw_ball": bd.get("ball"),
        "innings": bd.get("inn") or bd.get("inn_num"),
        "striker": bd.get("striker"),
        "striker_id": bd.get("striker_id") or bd.get("player_id"),
        "bowler": bd.get("bowler"),
        "score": score,
        "run": bd.get("run"),
        "bat_run": bd.get("bat_run"),
        "wide_run": bd.get("wide_run"),
        "noball_run": bd.get("noball_run"),
        "bye_run": bd.get("bye_run"),
        "legbye_run": bd.get("legbye_run"),
        "is_wicket": bd.get("is_wicket"),
        "wicket": bd.get("wicket"),
        "wicket_type": bd.get("wicket_type") or bd.get("dismissal") or bd.get("dis"),
        "teams": state.get("teams"),
        "bat_side": state.get("bat_side"),
        "bat_team": state.get("bat_name"),
    }

    if not event["over"]:
        fallback_over = (state.get("event") or {}).get("over") or (
            li.get("live_score") or {}
        ).get("overs")
        if fallback_over:
            event["over"] = fallback_over
            event["raw_over"] = fallback_over

    # ── Compute R (entity→server) lag once, broadcast immediately ──
    event["lag_ms"] = None
    now_ms = _now_ms()
    for t_ms in entity_event_timestamps_ms(payload):
        lag = now_ms - t_ms
        if 0 <= lag < 60_000:
            event["lag_ms"] = lag
            break

    if not _OVER_COMPLETE_RE.match(et.strip()):
        _remember_over_event(state, event)
    _hk = (str(event.get("innings") or ""), event.get("over_number"))
    event["deliveries_in_over"] = (
        len(state.get("_ball_history") or {})
        if state.get("_ball_history_over") == _hk
        else None
    )
    if score:
        state["score"] = score
        state["event"] = event

    if is_shown:
        broadcast(
            {
                **event,
                "_server_ts": _now_ms(),
            }
        )

    _entity_debug_log.append(
        {
            "ts": _now_ms(),
            "mid": mid,
            "has_mi": bool(mi),
            "has_li": bool(li),
            "event": event.get("event"),
            "kind": event.get("kind"),
            "is_active": is_active,
            "is_shown": is_shown,
        }
    )

    if is_active:
        bet_pipeline.enqueue(event)


# ============================================================
#  Entity WS listener — resilient reconnect
# ============================================================
async def entity_push_listener():
    sep = "&" if "?" in ENTITY_PUSH_URL else "?"
    uri = f"{ENTITY_PUSH_URL}{sep}{urlencode({'token': ENTITY_API_TOKEN})}"
    delay = 3.0
    attempt = 0
    last_broadcast_attempt = 0

    while True:
        attempt += 1
        try:
            if attempt == 1 or (attempt - last_broadcast_attempt) >= 10:
                entity_push_state["status"] = "connecting"
                entity_push_state["last_error"] = None
                broadcast(
                    {
                        "type": "entity_push_status",
                        "_server_ts": _now_ms(),
                        **entity_push_state,
                    }
                )
                last_broadcast_attempt = attempt

            ssl_ctx = None
            if ENTITY_PUSH_INSECURE_SSL and uri.startswith("wss://"):
                import ssl as _ssl

                ssl_ctx = _ssl.create_default_context()
                ssl_ctx.check_hostname = False
                ssl_ctx.verify_mode = _ssl.CERT_NONE

            async with websockets.connect(
                uri,
                open_timeout=15,
                ping_interval=15,
                ping_timeout=10,
                close_timeout=5,
                max_size=None,
                ssl=ssl_ctx,
            ) as c:
                delay = 3.0
                attempt = 1
                last_broadcast_attempt = 1
                entity_push_state["status"] = "connected"
                entity_push_state["last_error"] = None
                broadcast(
                    {
                        "type": "entity_push_status",
                        "_server_ts": _now_ms(),
                        **entity_push_state,
                    }
                )
                print("✅ Entity Push: connected")

                async for msg in c:
                    if isinstance(msg, bytes):
                        try:
                            if msg[:2] == b"\x1f\x8b":
                                msg = gzip.decompress(msg)
                            msg = msg.decode("utf-8")
                        except (OSError, UnicodeDecodeError):
                            continue
                    try:
                        p = json.loads(msg)
                    except (json.JSONDecodeError, UnicodeDecodeError):
                        continue
                    if not isinstance(p, dict):
                        continue

                    _log_entity_raw(p)
                    entity_push_state["messages"] += 1
                    entity_push_state["last_message_at"] = time.time()
                    try:
                        await _handle_entity_message(p)
                    except Exception as exc:
                        print(f"⚠️ entity handler: {type(exc).__name__}: {exc}")

        except asyncio.CancelledError:
            raise
        except (OSError, ConnectionError) as exc:
            et = type(exc).__name__
            winerr = getattr(exc, "winerror", None) or getattr(exc, "errno", None)
            err_label = f"{et}({winerr})" if winerr else et
            entity_push_state["status"] = "disconnected"
            entity_push_state["last_error"] = err_label

            if attempt <= 5 or attempt % 10 == 0:
                print(f"⚠️ Entity Push: {err_label} — retry #{attempt} in {delay:.0f}s")
                broadcast(
                    {
                        "type": "entity_push_status",
                        "_server_ts": _now_ms(),
                        **entity_push_state,
                    }
                )

            await asyncio.sleep(delay * (0.7 + 0.6 * random.random()))
            delay = min(delay * 2, 60.0)

        except Exception as exc:
            et = type(exc).__name__
            entity_push_state["status"] = "disconnected"
            entity_push_state["last_error"] = et
            if attempt <= 5 or attempt % 10 == 0:
                print(f"⚠️ Entity Push: {et} — retry #{attempt} in {delay:.0f}s")
                broadcast(
                    {
                        "type": "entity_push_status",
                        "_server_ts": _now_ms(),
                        **entity_push_state,
                    }
                )
            await asyncio.sleep(delay * (0.7 + 0.6 * random.random()))
            delay = min(delay * 2, 60.0)


# ============================================================
#  Models
# ============================================================
class LaunchRequest(BaseModel):
    website_url: str = ""
    match_url: str = ""


class LockRequest(BaseModel):
    match_id: str = ""


class VerifyRequest(BaseModel):
    url: str
    match_id: str
    entity_match_id: str
    format: str = ""
    title: str = ""


class MullingRequest(BaseModel):
    enabled: bool


class UrlRequest(BaseModel):
    url: str = ""


class PreviewRequest(BaseModel):
    entity_match_id: str = ""


class BatsmanBetRequest(BaseModel):
    striker_name: str = ""
    striker_id: int = 0


class ClickReq(BaseModel):
    action: str = ""
    telegram: str = ""
    match: str = ""


class StakeReq(BaseModel):
    stake: float


class GuardSettingsRequest(BaseModel):
    max_bets: int = Field(ge=0)
    max_stake: float = Field(ge=0)
    min_odds: float = Field(default=0.0, ge=0)


class ProxyReq(BaseModel):
    proxy: str = ""


class AdminUserReq(BaseModel):
    username: str = ""


def _entity_snapshot_messages(mid):
    fx = entity_fixture_cache.get(mid, {})
    st = entity_last_state.get(mid, {})
    raw = entity_last_raw.get(mid)
    live = (raw or {}).get("live") or {}
    live_score = (
        live.get("live_score") if isinstance(live.get("live_score"), dict) else {}
    )
    messages = [
        {
            "type": "entity_snapshot",
            "_server_ts": _now_ms(),
            "entity_match_id": mid,
            "teams": st.get("teams") or fx.get("title") or "",
            "score": st.get("score"),
            "event": st.get("event"),
            "over": live_score.get("overs"),
            "history": list(st.get("_ball_history", {}).values()),
            "bat_side": st.get("bat_side"),
            "bat_team": st.get("bat_name"),
        }
    ]
    if raw:
        messages.append(
            {
                "type": "match_info",
                "_server_ts": _now_ms(),
                "bat_side": st.get("bat_side"),
                "bat_team": st.get("bat_name"),
                "response": {"match_id": mid},
            }
        )
    return messages


# ============================================================
#  WebSocket endpoint — per-client init
# ============================================================


@app.get("/api/debug/cookies")
async def debug_cookies():
    if page is None:
        return {"error": "browser not open"}
    try:
        cks = await page.context.cookies()
        return {
            "cookies": [
                {k: c.get(k) for k in ("name", "value", "httpOnly", "secure", "domain")}
                for c in cks
            ]
        }
    except Exception as exc:
        return {"error": str(exc)}


@app.get("/api/debug/login")
async def debug_login():
    """Quick sanity check of the current login detection state."""
    if page is None:
        return {"logged_in": False, "reason": "browser not open"}
    logged = await is_logged_in(page)
    return {
        "logged_in": logged,
        "override_active": time.time() < _login_override_until,
        "override_until": _login_override_until,
        "page_url": page.url if page else None,
    }


@app.websocket("/ws")
async def websocket_endpoint(websocket: WebSocket):
    c = await broadcast_pipeline.register(websocket)
    try:
        broadcast_pipeline.send_to(
            c,
            {
                "type": "entity_push_status",
                "_server_ts": _now_ms(),
                **entity_push_state,
            },
        )
        broadcast_pipeline.send_to(c, _guard_payload())
        broadcast_pipeline.send_to(
            c,
            {"type": "stake_update", "_server_ts": _now_ms(), "stake": _runtime_stake},
        )
        broadcast_pipeline.send_to(
            c,
            {
                "type": "browser_status",
                "_server_ts": _now_ms(),
                "main": await _main_alive(),
                "batsman": bool(worker_ctxs.get("batsman")),
                "wicket": bool(worker_ctxs.get("wicket")),
                "locked": bool(locked_melbet_id),
                "verified": bool(current_match_id and active_entity_match_id),
                "match_key": locked_melbet_id or detected_match_id or "",
                "entity_key": active_entity_match_id or "",
            },
        )
        if current_match_id and active_entity_match_id:
            broadcast_pipeline.send_to(
                c,
                {
                    "type": "entity_active_match",
                    "_server_ts": _now_ms(),
                    "match_id": active_entity_match_id,
                    "melbet_match_id": current_match_id,
                },
            )
        for w in ("delivery", "batsman", "wicket"):
            broadcast_pipeline.send_to(
                c,
                {
                    "type": "mulling_status",
                    "worker": w,
                    "enabled": w in armed_workers,
                    "_server_ts": _now_ms(),
                },
            )

        while True:
            try:
                raw = await websocket.receive_text()
            except WebSocketDisconnect:
                break
            txt = (raw or "").strip()
            if txt == "ping":
                try:
                    await asyncio.wait_for(websocket.send_text("pong"), 1.0)
                except Exception:
                    break
            elif txt.startswith("watch:"):
                mid = txt.partition(":")[2].strip()
                if mid:
                    for msg in _entity_snapshot_messages(mid):
                        broadcast_pipeline.send_to(c, msg)
    except WebSocketDisconnect:
        pass
    finally:
        broadcast_pipeline.unregister(c)


# ============================================================
#  Launch browser — reuse if alive, channel="chrome" + proxy
# ============================================================
@app.post("/api/launch")
async def launch_browser(data: LaunchRequest):
    async with _main_launch_lock:
        return await _launch_browser(data)


async def _launch_browser(data: LaunchRequest):
    global pw, ctx, page, engine
    global worker_delivery, worker_batsman, worker_wicket

    url = (data.website_url or "").strip() or (data.match_url or "").strip()
    if not url:
        return {"status": "error", "message": "URL required"}

    # ═══ Reuse existing browser if alive ═══
    if await _main_alive() and page is not None:
        try:
            current_url = (page.url or "").strip()
        except Exception:
            current_url = ""

        if current_url and current_url != "about:blank":
            try:
                cur_p = urlparse(current_url)
                tgt_p = urlparse(url)
                same_site = (
                    cur_p.scheme == tgt_p.scheme and cur_p.netloc == tgt_p.netloc
                )
            except Exception:
                same_site = False

            if same_site:
                broadcast(
                    {
                        "type": "browser_status",
                        "_server_ts": _now_ms(),
                        "main": True,
                        "batsman": bool(worker_ctxs.get("batsman")),
                        "wicket": bool(worker_ctxs.get("wicket")),
                    }
                )
                return {
                    "status": "success",
                    "message": "Browser already open — reuse current session",
                    "origin": f"{urlparse(current_url).scheme}://{urlparse(current_url).netloc}",
                }

            try:
                await page.goto(url, wait_until="commit", timeout=30000)
                return {
                    "status": "success",
                    "message": "Navigated existing browser",
                    "origin": f"{urlparse(page.url).scheme}://{urlparse(page.url).netloc}",
                }
            except Exception as exc:
                print(f"[launch] in-place nav failed: {exc} — will relaunch")

    # ═══ Full relaunch ═══
    odds_cache.stop_all()
    armed_workers.clear()
    for kind in ("delivery", "batsman", "wicket"):
        broadcast(
            {
                "type": "mulling_status",
                "worker": kind,
                "enabled": False,
                "_server_ts": _now_ms(),
            }
        )

    worker_close_errors = []
    for kind, worker_ctx in list(worker_ctxs.items()):
        try:
            await worker_ctx.close()
        except Exception as exc:
            worker_close_errors.append(f"{kind}: {type(exc).__name__}")
        else:
            _reset_worker_state(kind)
            broadcast(
                {"type": "browser_closed", "target": kind, "_server_ts": _now_ms()}
            )
    if worker_close_errors:
        return {
            "status": "error",
            "message": "Could not stop worker browser(s): "
            + ", ".join(worker_close_errors),
        }
    worker_delivery = worker_batsman = worker_wicket = None

    if ctx is not None:
        old_ctx = ctx
        was_alive = await _main_alive()
        try:
            await old_ctx.close()
            await asyncio.sleep(0.5)
        except Exception as exc:
            if was_alive:
                return {
                    "status": "error",
                    "message": f"Could not close current browser: {type(exc).__name__}",
                }
        if ctx is old_ctx:
            _reset_main_state()

    new_ctx = None
    try:
        if pw is None:
            pw = await async_playwright().start()
        new_ctx = await pw.chromium.launch_persistent_context(
            user_data_dir=profile_dir("main_chromium"),
            headless=False,
            no_viewport=True,
            channel="chrome",
            proxy=_proxy_cfg(),
            args=browser_args("0,0", "1100,720"),
        )
        new_page = new_ctx.pages[0] if new_ctx.pages else await new_ctx.new_page()
        new_engine = MelbetEngine(new_page)
        _reset_main_state()
        ctx, page, engine = new_ctx, new_page, new_engine
        _bind_main_close_handlers()

        async def on_request(req):
            global detected_match_id
            if "gameEvents" not in req.url:
                return
            try:
                vals = parse_qs(urlparse(req.url).query).get("gameId")
                if not vals:
                    return
                gid = vals[0]
                if gid != detected_match_id:
                    detected_match_id = gid
                    broadcast(
                        {
                            "type": "match_id_detected",
                            "_server_ts": _now_ms(),
                            "match_id": gid,
                            "locked": bool(locked_melbet_id),
                        }
                    )
            except Exception:
                pass

        page.on("request", lambda r: _spawn(on_request(r)))
        await new_page.goto(url, wait_until="commit", timeout=30000)
        if new_page.url == "about:blank":
            raise RuntimeError("Browser stayed on about:blank after navigation")
        _spawn(lower_chrome_priority())
    except Exception as exc:
        if new_ctx is not None:
            try:
                await new_ctx.close()
            except Exception:
                pass
        if pw is not None:
            try:
                await pw.stop()
            except Exception:
                pass
        _reset_main_state()
        pw = None
        return {"status": "error", "message": f"Launch failed: {exc}"}

    broadcast(
        {
            "type": "browser_status",
            "_server_ts": _now_ms(),
            "main": True,
            "batsman": bool(worker_ctxs.get("batsman")),
            "wicket": bool(worker_ctxs.get("wicket")),
        }
    )
    destination = urlparse(new_page.url)
    return {
        "status": "success",
        "message": "Main browser opened",
        "origin": f"{destination.scheme}://{destination.netloc}",
    }


@app.post("/api/browser/reload")
async def reload_main_browser():
    async with _main_launch_lock:
        if page is None or not await _main_alive():
            return {"status": "error", "message": "Browser not running"}
        if page.url == "about:blank":
            return {"status": "error", "message": "No website is open"}
        try:
            await page.reload(wait_until="commit", timeout=30000)
        except Exception as exc:
            return {"status": "error", "message": f"Reload failed: {exc}"}
        destination = urlparse(page.url)
        return {
            "status": "success",
            "origin": f"{destination.scheme}://{destination.netloc}",
        }


# ============================================================
#  Lock / Unlock / Verify
# ============================================================
@app.post("/api/lock")
async def do_lock(data: LockRequest):
    global locked_melbet_id, current_match_id, active_entity_match_id
    mid = (data.match_id or detected_match_id or "").strip()
    if not mid:
        return {"status": "error", "message": "ম্যাচ আইডি নেই"}
    if locked_melbet_id != mid:
        current_match_id = None
        active_entity_match_id = None
        armed_workers.clear()
    locked_melbet_id = mid
    return {"status": "success", "match_id": mid}


@app.post("/api/unlock")
async def do_unlock():
    global locked_melbet_id, current_match_id, active_entity_match_id, verified_match_url
    global preview_entity_match_id, _last_seen_entity_mid
    locked_melbet_id = current_match_id = active_entity_match_id = None
    verified_match_url = preview_entity_match_id = _last_seen_entity_mid = None
    armed_workers.clear()
    odds_cache.stop_all()
    broadcast({"type": "unlocked", "_server_ts": _now_ms()})
    for k in ("delivery", "batsman", "wicket"):
        broadcast(
            {
                "type": "mulling_status",
                "worker": k,
                "enabled": False,
                "_server_ts": _now_ms(),
            }
        )
    return {"status": "success"}


@app.post("/api/parse-match-url")
async def parse_match_url(data: UrlRequest):
    mid = _extract_game_id((data.url or "").strip())
    if not mid:
        return {"status": "error", "message": "URL থেকে আইডি পাওয়া যায়নি"}
    return {"status": "success", "match_id": mid}


@app.post("/api/preview")
async def set_preview(data: PreviewRequest):
    global preview_entity_match_id
    mid = (data.entity_match_id or "").strip()
    preview_entity_match_id = mid or None
    if not mid:
        return {"status": "success"}
    for msg in _entity_snapshot_messages(mid):
        broadcast(msg)
    _spawn(_preview_rest_fill(mid))
    return {"status": "success"}


@app.post("/api/verify-match-url")
async def verify_match_url(data: VerifyRequest):
    global current_match_id, active_entity_match_id, detected_match_id, verified_match_url
    global preview_entity_match_id

    if ctx is None or not await _main_alive():
        _reset_main_state()
        return {"status": "error", "message": "Browser not running"}
    if not locked_melbet_id:
        return {"status": "error", "message": "Lock a match first"}
    if not data.match_id or data.match_id != locked_melbet_id:
        return {"status": "error", "message": f"Match ID mismatch: {locked_melbet_id}"}
    if not data.entity_match_id:
        return {"status": "error", "message": "Select a fixture first"}
    if not data.format:
        return {"status": "error", "message": "Format missing"}

    url_id = _extract_game_id(data.url)
    if url_id and url_id != locked_melbet_id:
        return {
            "status": "error",
            "message": f"URL gameId ({url_id}) != locked ({locked_melbet_id})",
        }

    detected_match_id = None
    try:
        await page.goto(data.url.strip(), wait_until="domcontentloaded", timeout=30000)
    except Exception as exc:
        return {"status": "error", "message": f"Navigate: {exc}"}
    for _ in range(16):
        if detected_match_id:
            break
        await asyncio.sleep(0.5)
    if detected_match_id and detected_match_id != locked_melbet_id:
        return {
            "status": "error",
            "message": f"Detected ({detected_match_id}) != locked ({locked_melbet_id})",
        }

    current_match_id = locked_melbet_id
    active_entity_match_id = data.entity_match_id
    preview_entity_match_id = None
    verified_match_url = data.url.strip()

    odds_cache.stop_all()

    broadcast(
        {
            "t": "reset",
            "from": "",
            "to": active_entity_match_id,
            "_server_ts": _now_ms(),
        }
    )

    fixture = entity_fixture_cache.get(active_entity_match_id, {})
    teams = fixture.get("title") or data.title or "-- vs --"
    broadcast(
        {
            "type": "entity_active_match",
            "_server_ts": _now_ms(),
            "match_id": active_entity_match_id,
            "melbet_match_id": current_match_id,
        }
    )
    broadcast(
        {
            "type": "entity_match_info",
            "_server_ts": _now_ms(),
            "entity_match_id": active_entity_match_id,
            "teams": teams,
        }
    )
    broadcast(
        {
            "type": "verified",
            "_server_ts": _now_ms(),
            "match_id": current_match_id,
            "entity_match_id": active_entity_match_id,
        }
    )
    for k in ("delivery", "batsman", "wicket"):
        broadcast(
            {
                "type": "mulling_status",
                "worker": k,
                "enabled": False,
                "_server_ts": _now_ms(),
            }
        )
    return {
        "status": "success",
        "match_id": current_match_id,
        "entity_match_id": active_entity_match_id,
    }


# ============================================================
#  Workers
# ============================================================
@app.post("/api/launch-worker/{kind}")
async def launch_worker(kind: str, data: LaunchRequest):
    if kind not in {"batsman", "wicket"}:
        return {"status": "error", "message": "Only batsman/wicket"}
    existing = worker_ctxs.get(kind)
    if existing is not None:
        alive = False
        try:
            wp = worker_pages.get(kind)
            if wp and not wp.is_closed():
                await asyncio.wait_for(wp.title(), timeout=2.0)
                alive = True
        except Exception:
            pass
        if not alive:
            try:
                await existing.close()
            except Exception:
                pass
            _reset_worker_state(kind)
        else:
            return {"status": "success", "message": f"{kind} already open"}
    url = (data.website_url or "").strip()
    if not url:
        return {"status": "error", "message": "URL required"}
    if pw is None:
        return {"status": "error", "message": "Launch main first"}
    pos = {"batsman": "400,60", "wicket": "780,120"}.get(kind, "0,0")
    wh = worker_headless()
    try:
        wctx = await pw.chromium.launch_persistent_context(
            user_data_dir=profile_dir(f"{kind}_chromium"),
            headless=wh,
            no_viewport=True,
            channel="chrome",
            proxy=_proxy_cfg(),
            args=browser_args(pos, "1000,680"),
        )
        _spawn(lower_chrome_priority())
        wpage = wctx.pages[0] if wctx.pages else await wctx.new_page()
        await wpage.goto(url)
        if wh:
            await asyncio.sleep(2.0)
            if not await is_logged_in(wpage):
                try:
                    await wctx.close()
                except Exception:
                    pass
                await asyncio.sleep(0.3)
                wctx = await pw.chromium.launch_persistent_context(
                    user_data_dir=profile_dir(f"{kind}_chromium"),
                    headless=False,
                    no_viewport=True,
                    channel="chrome",
                    proxy=_proxy_cfg(),
                    args=browser_args(pos, "1000,680"),
                )
                _spawn(lower_chrome_priority())
                wpage = wctx.pages[0] if wctx.pages else await wctx.new_page()
                await wpage.goto(url)
        worker_ctxs[kind] = wctx
        worker_pages[kind] = wpage
        worker_engines[kind] = MelbetEngine(wpage)
        _bind_worker_close_handlers(kind, wctx)
    except Exception as exc:
        _reset_worker_state(kind)
        return {"status": "error", "message": f"Failed: {exc}"}
    return {"status": "success", "message": f"{kind} opened"}


@app.post("/api/close-worker/{kind}")
async def close_worker(kind: str):
    if kind not in {"batsman", "wicket"}:
        return {"status": "error", "message": "Only batsman/wicket"}
    wc = worker_ctxs.get(kind)
    _reset_worker_state(kind)
    if wc:
        try:
            await wc.close()
        except Exception:
            pass
    broadcast(
        {
            "type": "mulling_status",
            "worker": kind,
            "enabled": False,
            "_server_ts": _now_ms(),
        }
    )
    broadcast({"type": "browser_closed", "target": kind, "_server_ts": _now_ms()})
    return {"status": "success"}


@app.post("/api/reset-browser")
async def reset_browser():
    global pw
    try:
        if ctx:
            await ctx.close()
    except Exception:
        pass
    _reset_main_state()
    odds_cache.stop_all()
    if pw:
        try:
            await pw.stop()
        except Exception:
            pass
        pw = None
    broadcast({"type": "browser_closed", "target": "main", "_server_ts": _now_ms()})
    for k in ("delivery", "batsman", "wicket"):
        broadcast(
            {
                "type": "mulling_status",
                "worker": k,
                "enabled": False,
                "_server_ts": _now_ms(),
            }
        )
    return {"status": "success"}


# ============================================================
#  Status / Debug
# ============================================================
@app.get("/api/status")
async def get_status():
    return {
        "main_alive": await _main_alive(),
        "batsman": bool(worker_ctxs.get("batsman")),
        "wicket": bool(worker_ctxs.get("wicket")),
        "locked_melbet_id": locked_melbet_id,
        "active_entity_match_id": active_entity_match_id,
        "preview_entity_match_id": preview_entity_match_id,
        "armed_workers": sorted(armed_workers),
        "kill_switch": guard.killed,
        "stake": _runtime_stake,
        "proxy": _proxy_url,
        "entity_push": dict(entity_push_state),
    }


@app.get("/api/token-info")
async def token_info():
    def _mask(s):
        if not s:
            return "(empty)"
        if len(s) <= 12:
            return "***"
        return f"{s[:6]}…{s[-6:]}"

    return {
        "token_masked": _mask(ENTITY_API_TOKEN),
        "token_length": len(ENTITY_API_TOKEN),
        "token_first6": ENTITY_API_TOKEN[:6] if ENTITY_API_TOKEN else "",
        "token_last6": ENTITY_API_TOKEN[-6:] if ENTITY_API_TOKEN else "",
        "rest_base": ENTITY_REST_BASE,
        "push_url": ENTITY_PUSH_URL,
    }


@app.get("/api/auth-check")
async def auth_check():
    from config import API_BEARER

    return {"auth": not API_BEARER}


@app.get("/api/pipeline-stats")
async def pipeline_stats():
    return {
        "bet": bet_pipeline.stats(),
        "worker_latency_ms": {
            name: {stage: _timing_summary(bucket) for stage, bucket in metrics.items()}
            for name, metrics in _worker_latency.items()
        },
        "broadcast": {
            "clients": len(broadcast_pipeline._clients),
            "per_client": [
                {"id": k, "sent": c.sent, "dropped": c.dropped, "q": len(c.q)}
                for k, c in broadcast_pipeline._clients.items()
            ],
        },
    }


@app.get("/api/debug/entity")
async def debug_entity():
    return {
        "status": "success",
        "push": dict(entity_push_state),
        "active": active_entity_match_id,
        "preview": preview_entity_match_id,
        "known_matches": list(entity_last_state.keys()),
        "cached_fixtures": {k: v.get("title") for k, v in entity_fixture_cache.items()},
        "recent_messages": list(_entity_debug_log),
    }


@app.get("/api/debug/entity/last/{mid}")
async def debug_entity_last(mid: str):
    return {
        "status": "success",
        "known": mid in entity_last_state,
        "state": entity_last_state.get(mid),
        "raw": entity_last_raw.get(mid),
    }


@app.get("/api/debug/entity/raw-info")
async def debug_entity_raw_info():
    exists = _RAW_LOG_PATH.exists()
    size = _RAW_LOG_PATH.stat().st_size if exists else 0
    return {
        "status": "success",
        "enabled": ENTITY_RAW_LOG,
        "path": str(_RAW_LOG_PATH),
        "exists": exists,
        "size_bytes": size,
        "size_mb": round(size / (1024 * 1024), 2),
        "logged_count": _RAW_LOG_COUNT,
        "cap_mb": _RAW_LOG_MAX // (1024 * 1024),
        "review_pending": _RAW_REVIEW_PENDING is not None,
        "review_event": (
            _RAW_REVIEW_PENDING.get("event") if _RAW_REVIEW_PENDING else None
        ),
        "stop_reason": _RAW_LOG_STOP_REASON,
        "dropped": _RAW_LOG_DROPPED,
        "last_error": _RAW_LOG_ERROR,
    }


# ============================================================
#  Guard
# ============================================================
@app.get("/api/guard")
async def get_guard():
    return {"status": "success", **guard.status()}


@app.post("/api/guard/settings")
async def update_guard_settings(data: GuardSettingsRequest):
    if not math.isfinite(data.max_stake) or not math.isfinite(data.min_odds):
        raise HTTPException(
            status_code=422, detail="Guard limits must be finite numbers"
        )
    guard.configure(data.max_bets, data.max_stake, data.min_odds)
    broadcast(_guard_payload())
    return {"status": "success", **guard.status()}


@app.post("/api/guard/kill")
async def guard_kill():
    """Kill-switch ON + end session, but browser stays open (still logged in)."""
    global locked_melbet_id, current_match_id, active_entity_match_id
    global verified_match_url, preview_entity_match_id, _last_seen_entity_mid
    global worker_delivery, worker_batsman, worker_wicket, delivery_cache

    guard.kill()

    armed_workers.clear()
    if delivery_cache:
        try:
            await delivery_cache.stop()
        except Exception:
            pass
        delivery_cache = None
        odds_cache.attach_market_cache(None)
    worker_delivery = worker_batsman = worker_wicket = None

    locked_melbet_id = None
    current_match_id = None
    active_entity_match_id = None
    verified_match_url = None
    preview_entity_match_id = None
    _last_seen_entity_mid = None
    odds_cache.stop_all()

    broadcast(_guard_payload())
    broadcast({"type": "unlocked", "_server_ts": _now_ms()})
    broadcast(
        {
            "type": "browser_status",
            "_server_ts": _now_ms(),
            "main": await _main_alive(),
            "batsman": bool(worker_ctxs.get("batsman")),
            "wicket": bool(worker_ctxs.get("wicket")),
            "locked": False,
            "verified": False,
            "match_key": detected_match_id or "",
            "entity_key": "",
        }
    )
    for k in ("delivery", "batsman", "wicket"):
        broadcast(
            {
                "type": "mulling_status",
                "worker": k,
                "enabled": False,
                "_server_ts": _now_ms(),
            }
        )

    return {
        "status": "success",
        "message": "Session ended — kill-switch ON, browser stays open",
    }


@app.post("/api/guard/resume")
async def guard_resume():
    guard.resume()
    broadcast(_guard_payload())
    return {"status": "success", "message": "Kill-switch OFF"}


# ============================================================
#  Endpoints the UI calls but were never defined
# ============================================================
_admin_users: dict = {
    "admin": {"username": "admin", "role": "Super Admin", "created_at": _now_ms()},
}


@app.get("/api/admin/users")
async def admin_list_users():
    return {"status": "success", "users": list(_admin_users.values())}


@app.post("/api/admin/users")
async def admin_add_user(data: AdminUserReq):
    name = (data.username or "").strip()
    if not name:
        return {"status": "error", "message": "username required"}
    if name in _admin_users:
        return {"status": "error", "message": f"user '{name}' already exists"}
    _admin_users[name] = {"username": name, "role": "User", "created_at": _now_ms()}
    return {"status": "success", "user": _admin_users[name]}


@app.post("/api/auto")
async def auto_launch():
    """Open the main browser at the env-configured SITE_URL."""
    from config import SITE_URL

    if not SITE_URL:
        return {"status": "error", "message": "SITE_URL not configured in .env"}
    return await _launch_browser(LaunchRequest(website_url=SITE_URL))


@app.post("/api/restart")
async def restart_workers():
    """Close + reset every worker browser (batsman, wicket). Main browser untouched."""
    errors = []
    for kind in ("batsman", "wicket"):
        wc = worker_ctxs.get(kind)
        if wc is None:
            continue
        try:
            await wc.close()
        except Exception as exc:
            errors.append(f"{kind}: {type(exc).__name__}")
        else:
            _reset_worker_state(kind)
            broadcast(
                {"type": "browser_closed", "target": kind, "_server_ts": _now_ms()}
            )
            broadcast(
                {
                    "type": "mulling_status",
                    "worker": kind,
                    "enabled": False,
                    "_server_ts": _now_ms(),
                }
            )
    return {"status": "success", "errors": errors}


@app.post("/api/stop")
async def stop_mulling_workers():
    """Stop armed mulling workers + release delivery cache (browsers stay open)."""
    global worker_delivery, worker_batsman, worker_wicket, delivery_cache
    armed_workers.clear()
    if delivery_cache:
        try:
            await delivery_cache.stop()
        except Exception:
            pass
        delivery_cache = None
        odds_cache.attach_market_cache(None)
    worker_delivery = worker_batsman = worker_wicket = None
    odds_cache.stop_all()
    for k in ("delivery", "batsman", "wicket"):
        broadcast(
            {
                "type": "mulling_status",
                "worker": k,
                "enabled": False,
                "_server_ts": _now_ms(),
            }
        )
    return {"status": "success", "message": "Workers stopped (browsers left open)"}


@app.post("/api/stop-all")
async def stop_all():
    """Full shutdown: session + all browsers close."""
    global pw, ctx, page, engine
    global locked_melbet_id, current_match_id, active_entity_match_id
    global verified_match_url, preview_entity_match_id, _last_seen_entity_mid
    global worker_delivery, worker_batsman, worker_wicket, delivery_cache

    print("[stop-all] full shutdown requested")

    armed_workers.clear()
    if delivery_cache:
        try:
            await delivery_cache.stop()
        except Exception:
            pass
        delivery_cache = None
        odds_cache.attach_market_cache(None)
    worker_delivery = worker_batsman = worker_wicket = None
    odds_cache.stop_all()

    # Close worker browsers
    for kind, wc in list(worker_ctxs.items()):
        try:
            await wc.close()
        except Exception:
            pass
        _reset_worker_state(kind)
        broadcast({"type": "browser_closed", "target": kind, "_server_ts": _now_ms()})

    # Close main browser
    try:
        if ctx is not None:
            await ctx.close()
            await asyncio.sleep(0.4)
    except Exception as e:
        print(f"[stop-all] main close error: {e}")
    _reset_main_state()

    try:
        if pw is not None:
            await pw.stop()
    except Exception:
        pass
    pw = None

    guard.resume()

    broadcast({"type": "browser_closed", "target": "main", "_server_ts": _now_ms()})
    broadcast({"type": "unlocked", "_server_ts": _now_ms()})
    broadcast(_guard_payload())
    broadcast(
        {
            "type": "browser_status",
            "_server_ts": _now_ms(),
            "main": False,
            "batsman": False,
            "wicket": False,
            "locked": False,
            "verified": False,
            "match_key": "",
            "entity_key": "",
        }
    )
    for k in ("delivery", "batsman", "wicket"):
        broadcast(
            {
                "type": "mulling_status",
                "worker": k,
                "enabled": False,
                "_server_ts": _now_ms(),
            }
        )

    return {
        "status": "success",
        "message": "Everything closed — session + browsers stopped",
    }


# ============================================================
#  Fixtures
# ============================================================
@app.get("/api/fixtures")
async def get_fixtures():
    if ENTITY_API_TOKEN and ENTITY_REST_BASE:
        task = None
        if time.monotonic() - _fixtures_last_attempt_at >= _FIXTURES_CACHE_TTL:
            task = _schedule_fixture_refresh()
        elif not _fixtures_rest_loaded and _fixtures_refresh_task is not None:
            task = _fixtures_refresh_task
        if not _fixtures_rest_loaded and task is not None:
            await task

    by_id = dict(entity_fixture_cache)
    so = {
        "live": 0,
        "started": 0,
        "3": 0,
        "upcoming": 1,
        "not started": 1,
        "1": 1,
        "completed": 2,
        "2": 2,
        "cancelled": 3,
        "4": 3,
    }
    fixtures = sorted(
        by_id.values(),
        key=lambda f: (
            so.get(str(f["status"]).lower(), 4),
            f.get("date_start", ""),
            f.get("title", ""),
        ),
    )
    return {"status": "success", "fixtures": fixtures}


@app.get("/api/matches")
async def get_matches_alias():
    return await get_fixtures()


@app.get("/api/match/{key}")
async def api_match_baseline(key: str):
    if key in entity_last_raw:
        raw = entity_last_raw[key]
        st = entity_last_state.get(key, {})
        mi = raw.get("match_info") or {}
        li = raw.get("live") or {}
        ls = li.get("live_score") or {}
        return {
            "data": {
                "id": key,
                "ts": _now_ms(),
                "a": {
                    "name": (mi.get("teama") or {}).get("name", ""),
                    "sc": (mi.get("teama") or {}).get("scores_full", ""),
                },
                "b": {
                    "name": (mi.get("teamb") or {}).get("name", ""),
                    "sc": (mi.get("teamb") or {}).get("scores_full", ""),
                },
                "fmt": mi.get("format_str", ""),
                "status": "started",
                "score": {
                    "runs": int(ls.get("runs") or 0),
                    "wk": int(ls.get("wickets") or 0),
                    "ov": str(ls.get("overs") or "0.0"),
                },
                "bat_side": st.get("bat_side"),
                "bat_team": st.get("bat_name"),
            }
        }
    if ENTITY_API_TOKEN and ENTITY_REST_BASE:
        try:
            resp = await asyncio.to_thread(fetch_entity_live, key)
            mi = resp.get("match_info") or {}
            li = resp.get("live") or {}
            entity_last_raw[key] = {"match_info": mi, "live": li}
            ls = li.get("live_score") or {}
            return {
                "data": {
                    "id": key,
                    "ts": _now_ms(),
                    "a": {
                        "name": (mi.get("teama") or {}).get("name", ""),
                        "sc": (mi.get("teama") or {}).get("scores_full", ""),
                    },
                    "b": {
                        "name": (mi.get("teamb") or {}).get("name", ""),
                        "sc": (mi.get("teamb") or {}).get("scores_full", ""),
                    },
                    "fmt": mi.get("format_str", ""),
                    "status": "started",
                    "score": {
                        "runs": int(ls.get("runs") or 0),
                        "wk": int(ls.get("wickets") or 0),
                        "ov": str(ls.get("overs") or "0.0"),
                    },
                }
            }
        except Exception as e:
            return {"status": "error", "message": str(e)}
    return {"status": "error", "message": "Not cached"}


# ============================================================
#  Manual bets
# ============================================================
@app.post("/api/bet/delivery")
async def bet_delivery():
    if not current_match_id or not worker_delivery:
        return {"status": "error", "message": "Worker not ready"}
    _spawn(
        _run_worker(
            "delivery",
            worker_delivery.on_dot_ball(over_num=3, ball_num=5),
            bet_type="0.5 UNDER",
        )
    )
    return {"status": "success"}


@app.post("/api/bet/batsman")
async def bet_batsman(data: BatsmanBetRequest):
    if not current_match_id or not worker_batsman:
        return {"status": "error", "message": "Worker not ready"}
    name = (data.striker_name or "").strip()
    if not name:
        return {"status": "error", "message": "striker_name required"}
    _spawn(
        _run_worker(
            "batsman",
            worker_batsman.on_batsman_runs(
                striker_name=name,
                striker_id=data.striker_id or None,
                line_value="31.5",
            ),
            bet_type="BATSMAN",
        )
    )
    return {"status": "success"}


@app.post("/api/bet/wicket")
async def bet_wicket():
    if not current_match_id or not worker_wicket:
        return {"status": "error", "message": "Worker not ready"}
    _spawn(_run_worker("wicket", worker_wicket.on_wicket(), bet_type="WICKET"))
    return {"status": "success"}


@app.get("/api/delivery-cache")
async def api_delivery_cache():
    if not delivery_cache:
        return {"status": "success", "running": False}
    return {"status": "success", **delivery_cache.status()}


@app.get("/api/debug/user-context")
async def debug_user_context():
    if page is None or engine is None:
        return {"error": "browser not open"}
    ctx = await engine._get_user_context()
    return {"status": "success", "ctx": ctx, "page_url": page.url}


# ============================================================
#  script.js compatibility endpoints
# ============================================================
@app.post("/api/click")
async def api_click(data: ClickReq):
    print(f"[click] {data.action} @ {data.match}")
    return {"status": "success", "ts": _now_ms()}


@app.post("/api/stake")
async def api_stake(data: StakeReq):
    global _runtime_stake
    if not math.isfinite(data.stake) or data.stake < 1:
        return {"status": "error", "message": "stake must be a finite number >= 1"}
    _runtime_stake = float(data.stake)
    broadcast(
        {"type": "stake_update", "stake": _runtime_stake, "_server_ts": _now_ms()}
    )
    return {"status": "success", "stake": _runtime_stake}


@app.get("/api/stake")
async def get_stake():
    return {"status": "success", "stake": _runtime_stake}


@app.post("/api/proxy/apply")
async def apply_proxy(data: ProxyReq):
    global _proxy_url
    _proxy_url = data.proxy.strip()
    return {
        "status": "success",
        "proxy": _proxy_url,
        "message": "Proxy set (applies to next browser launch)",
    }


@app.post("/api/proxy/reset")
async def reset_proxy():
    global _proxy_url
    _proxy_url = ""
    return {"status": "success", "message": "Proxy reset"}


# ============================================================
#  Static files
# ============================================================
@app.get("/")
async def serve_ui():
    return FileResponse(BASE_DIR / "index.html", media_type="text/html")


@app.get("/index.css")
async def serve_stylesheet():
    return FileResponse(BASE_DIR / "index.css", media_type="text/css")


@app.get("/script.js")
async def serve_script():
    return FileResponse(BASE_DIR / "script.js", media_type="application/javascript")


@app.get("/favicon.ico")
async def favicon():
    return Response(status_code=204)


# ============================================================
#  Entry
# ============================================================
if __name__ == "__main__":
    uvicorn.run(app, host="127.0.0.1", port=5000)
