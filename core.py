# ============================================================
# ATLAS BOT — Core Shared Infrastructure
# Config, D1 (Cloudflare) helpers, Telegram API helpers,
# Supabase helpers, FastAPI app instance.
# Imported by both app.py and quiz.py — no circular dependency.
# ============================================================
#
# ⚠️ HOSTING / HF ToS CONSTRAINTS — READ BEFORE TOUCHING DEPLOY/WEBHOOK CODE ⚠️
# Full details: DEPLOYMENT.md, docs/DEPLOYMENT_SETUP.md (repo root/docs).
# 1. HF Spaces network sandbox BLOCKS outbound calls to api.telegram.org
#    directly AND to *.workers.dev — only *.pages.dev is reachable from HF.
#    That's why all Telegram calls go through tg_post() → CF proxy
#    (CF_WORKER_URL / CF_WORKER_URL_2), never httpx straight to Telegram,
#    when _ON_HUGGINGFACE is True. See _ON_HUGGINGFACE below.
# 2. Only ONE deployed instance may ever hold the live Telegram webhook for
#    the production BOT_TOKEN at a time. Running two hosts (primary +
#    fallback HF Space, or HF + Render) with webhooks BOTH pointed live has
#    caused a real account ban before. GitHub Actions syncs CODE to a
#    fallback HF Space, but its webhook must stay inactive until a human
#    deliberately switches primary (see .github/workflows/sync-to-hf.yml).
# 3. RENDER_URL is a historical name — it means "current primary backend
#    URL", which today is almost always the HF Space, not Render.
# Do not add code that calls setWebhook against more than one host, or that
# calls api.telegram.org/workers.dev directly when running on HF.
# ============================================================

import os
import html
import io
import asyncio
import tempfile
import re
import json
import logging
import time
from urllib.parse import quote
import base64
from typing import Optional

import httpx
from fastapi import FastAPI
from supabase import create_client

# ============================================================
# LOGGING
# ============================================================
logging.basicConfig(
    level=logging.INFO,
    format='{"time":"%(asctime)s","level":"%(levelname)s","module":"%(name)s","msg":"%(message)s"}'
)
logger = logging.getLogger("atlas.core")

# ============================================================
# CONFIG
# ============================================================
BOT_TOKEN = os.environ.get("BOT_TOKEN", "")
SUPABASE_URL = os.environ.get("SUPABASE_URL", "")
SUPABASE_KEY = os.environ.get("SUPABASE_KEY", "")
# LMS (atlascourses.com) Supabase project — separate from QuizBot's own,
# used only by /autolms to insert scraped exams directly into the LMS.
# Needs the SERVICE ROLE key (not anon) since exams/exam_questions are
# admin-only tables under RLS.
LMS_SUPABASE_URL = os.environ.get("LMS_SUPABASE_URL", "")
LMS_SUPABASE_SERVICE_KEY = os.environ.get("LMS_SUPABASE_SERVICE_KEY", "")
OWNER_ID = 5341425626  # hardcoded — env var was unreliable across HF Space secrets

# Relay group for files that exceed Telegram's 50MB bot-upload limit for direct
# DM delivery. Bot sends the oversized file here (bot+user both members), then
# forwards that message into the requesting user's DM. Stays visible in the group.
RELAY_GROUP_CHAT_ID = int(os.environ.get("CHAT_ID", "0") or 0) or None

CF_WORKER_URL = os.environ.get("CF_WORKER_URL", "https://atlasquizbotpro.hamza818483.workers.dev")
CF_WORKER_URL_2 = os.environ.get("CF_WORKER_URL_2", "https://quizbot.pages.dev")
# ── Sticky-fallback: remembers which of the 2 CF endpoints last worked,
#    so subsequent calls try the known-good one FIRST instead of always
#    starting from primary → wasting a timeout on a currently-down one. ──
_last_good_api = None  # None = try primary first (default); else "primary" or "secondary"
HF_SPACE_URL = os.environ.get("HF_SPACE_URL", "https://hamza-02-quizbot.hf.space")
RENDER_URL = os.environ.get("RENDER_URL", "") or os.environ.get("HF_SPACE_URL", "https://hamza-02-quizbot.hf.space")
D1_TOKEN = os.environ.get("D1_TOKEN", "")
# HF Spaces sets SPACE_ID automatically for every running Space -- reliable
# signal that we're on HF (which blocks outbound access to
# api.telegram.org), so direct-Telegram-API fallbacks can be skipped there
# instead of burning a guaranteed-to-fail timeout on every retry.
_ON_HUGGINGFACE = bool(os.environ.get("SPACE_ID"))
# v4.3: GitHub Pages exam link — CF down thakleo page load hoy (static host),
# er bhitorer JS nijei Render->CF->Supabase try kore. Beshi robust than CF-hosted /exam/.
GH_PAGES_EXAM_URL = os.environ.get("GH_PAGES_EXAM_URL", "https://hamza818483-dotcom.github.io/QuizBot/exam.html")
GH_PAGES_QUICK_URL = os.environ.get("GH_PAGES_QUICK_URL", "https://hamza818483-dotcom.github.io/QuizBot/quick.html")

# Render এ চললে directly TG API, HF এ চললে CF proxy (HF তে TG blocked)
_running_on = os.environ.get("RUNNING_ON", "") or "HuggingFace Space"
# Single source of truth for "are we on the 512MB Render free tier or the
# 16GB HF Space" -- every RAM-sized constant across the codebase (caches,
# concurrency semaphores, conversion thread counts, RAM-guard thresholds)
# should branch on THIS, not redefine its own copy of the check, so a host
# ever gets mis-sized in only one of many places (as several already had).
#
# ROOT-CAUSE FIX 2026-11-02 (same day, second pass): this previously relied
# ONLY on the manually-set RUNNING_ON env var and a RENDER_URL containing
# "onrender.com" -- neither is set anywhere in Dockerfile/render.yaml by
# default (render.yaml even says "set in dashboard... once known"), so on
# an actual fresh Render deploy with no manual env setup, IS_RENDER was
# silently FALSE the whole time and every RAM fix made earlier today never
# activated -- explains why the same OOM kept recurring after those fixes.
# Render auto-injects its own `RENDER=true` env var on every service with
# zero manual config needed (https://render.com/docs/environment-variables)
# -- checking that directly makes this self-detecting instead of depending
# on a setup step that's easy to skip or forget.
IS_RENDER = (
    bool(os.environ.get("RENDER"))
    or _running_on == "Render"
    or bool(RENDER_URL and "onrender.com" in RENDER_URL)
)
# ⚠️ ToS DANGER ZONE — IS_RENDER / _ON_HUGGINGFACE decide which backend THIS
# process thinks it is. Never write code that turns on/activates the Render
# service and the HF Space (or any two hosts) as live bot instances AT THE
# SAME TIME for the same BOT_TOKEN. Past real incidents:
#   - Dual-webhook/dual-instance (HF + Render both live) → Telegram account
#     ban (see DEPLOYMENT.md, docs/DEPLOYMENT_SETUP.md).
#   - A separate Facebook-automation project got banned before for running
#     overlapping/parallel automated sessions — same root cause pattern
#     (platform sees >1 concurrent automated actor on one account/token and
#     treats it as abuse). Treat "only one live instance, ever" as a hard
#     rule across ALL platforms this bot touches (Telegram, Facebook, any
#     future integration), not just HF vs Render.
# If you need a second instance for testing, point it at a TEST bot token /
# test account, never the production one, and never enable both at once.

# FIX 2026-11-02: single source of truth for the Render RSS ceiling. Was
# duplicated as a hardcoded literal at two separate call sites in app.py
# (_ram_guard_task and _qbm_ram_aware_acquire) -- a fix to one (400->320)
# silently left the other stale at the old, looser 400, so the /qbm
# concurrency gate kept admitting new pages past the point the restart
# guard itself now considers unsafe. Both now import this one constant.
RAM_LIMIT_MB = 420 if IS_RENDER else 14000

# FIX 2026-11-02: gc.collect() only reclaims Python-level objects (reference
# cycles) -- on glibc (this image is python:3.11-slim, glibc-based) the
# underlying malloc arenas that held those objects are NOT handed back to
# the OS after a free; glibc keeps those pages mapped for fast reuse. So
# RSS (what _ram_guard_task and _qbm_ram_aware_acquire actually measure)
# can stay high long after gc.collect() ran and every object is gone,
# causing premature self-restarts and /qbm admission stalls that aren't
# backed by real memory pressure. malloc_trim(0) is the explicit libc call
# that forces glibc to release those held-but-unused pages back to the OS.
# Best-effort: wrapped in try/except since it's a glibc-specific libc call
# (no-op/absence is fine on any other platform this might ever run on).
def _malloc_trim():
    try:
        import ctypes
        ctypes.CDLL("libc.so.6").malloc_trim(0)
    except Exception:
        pass

if _running_on == "Render" or (RENDER_URL and "onrender.com" in RENDER_URL):
    TG_API = f"https://api.telegram.org/bot{BOT_TOKEN}"
    _tg_mode = "direct"
else:
    TG_API = f"{CF_WORKER_URL}/tg-proxy"
    _tg_mode = "cf-proxy"

logger.info(f"[Core] TG API mode: {_tg_mode}")

# ============================================================
# SUPABASE CLIENT
# ============================================================
import httpx as _httpx

try:
    sb = create_client(SUPABASE_URL, SUPABASE_KEY)
    logger.info("[DB] Supabase connected")
except Exception as e:
    logger.error(f"[DB] Supabase connection failed: {e}")
    sb = None

def _patch_supabase_execute_with_retry():
    """v1.1: monkey-patch postgrest's execute() so any sb.table(...)...execute()
    call auto-retries once on transient HTTP/2 ConnectionTerminated errors.
    The underlying connection can be closed server-side after being idle
    (load balancer / idle timeout); recreating the global Supabase client
    opens a fresh connection. This requires zero changes at any of the
    existing sb.table(...) call sites across the codebase.

    v1.2: also retries on Cloudflare edge errors (522/523/524/502/503) which
    surface as a postgrest APIError ("JSON could not be generated") rather
    than an httpx transport error, since Cloudflare returns an HTML error
    page instead of JSON when Supabase's origin is unreachable."""
    try:
        from postgrest._sync.request_builder import SyncQueryRequestBuilder
    except ImportError:
        logger.warning("[DB] Could not patch postgrest execute() — retry-on-disconnect disabled")
        return

    original_execute = SyncQueryRequestBuilder.execute

    def _is_transient(e) -> bool:
        if isinstance(e, (_httpx.RemoteProtocolError, _httpx.ConnectError, _httpx.ReadError, _httpx.TimeoutException)):
            return True
        msg = str(e)
        if "JSON could not be generated" in msg or any(c in msg for c in ("522", "523", "524", "502", "503", "Connection timed out")):
            return True
        return False

    def patched_execute(self):
        last_exc = None
        for attempt in range(3):  # initial try + 2 retries
            try:
                return original_execute(self)
            except Exception as e:
                if not _is_transient(e):
                    raise
                last_exc = e
                global sb
                logger.warning(f"[DB] Supabase transient error ({type(e).__name__}) — recreating client, attempt {attempt+1}/3")
                try:
                    sb = create_client(SUPABASE_URL, SUPABASE_KEY)
                except Exception as ce:
                    logger.error(f"[DB] Supabase client recreation failed: {ce}")
                if attempt < 2:
                    time.sleep(1.0 * (attempt + 1))
        raise last_exc

    SyncQueryRequestBuilder.execute = patched_execute

_patch_supabase_execute_with_retry()

# ------------------------------------------------------------
# v1.3: run any blocking Supabase call off the event loop.
# Every `sb.table(...).execute()` call site in this codebase sits inside
# an `async def` handler but is a plain synchronous call — it blocks the
# whole FastAPI event loop (every user, every chat) for the duration of
# each DB round-trip. Wrap calls with `await sb_exec(lambda: sb.table(...)...)`
# to offload them to a worker thread and keep the bot responsive.
# ------------------------------------------------------------
async def sb_exec(fn, timeout: float = 20.0):
    """Run a synchronous Supabase call (e.g. lambda: sb.table('x').select('*').execute())
    on a worker thread so it doesn't block the event loop. Hard-capped at
    `timeout` seconds — supabase-py's underlying httpx client has no default
    timeout of its own, so a cold/slow connection could otherwise hang the
    calling command indefinitely with zero error logged (looks exactly like
    'first command does nothing, works on 2nd try')."""
    try:
        return await asyncio.wait_for(asyncio.to_thread(fn), timeout=timeout)
    except asyncio.TimeoutError:
        logger.error(f"[DB] sb_exec timed out after {timeout}s")
        raise

# ============================================================
# FASTAPI APP (single shared instance)
# ============================================================
app = FastAPI(title="ATLAS BOT", version="4.2.0")

# ── A-to-Z failure capture: catch failures that never hit an explicit
#    logger.error() call, so /error is never blind to them. ──
import sys as _sys


@app.exception_handler(Exception)
async def _catch_all_route_exceptions(request, exc: Exception):
    """Any route handler exception that escaped its own try/except
    (bug, bad input, dependency crash) — logged here instead of only
    surfacing as a raw 500 with nothing in /error."""
    logger.error(f"[UnhandledRoute] {request.method} {request.url.path}: {exc}", exc_info=True)
    from fastapi.responses import JSONResponse
    return JSONResponse(status_code=500, content={"ok": False, "error": "internal_error"})


def _asyncio_exception_handler(loop, context):
    """Fire-and-forget asyncio.create_task(...) calls whose exception is
    never awaited/caught normally vanish into asyncio's default handler
    (stderr only, invisible to /error). Route them into the same logger."""
    exc = context.get("exception")
    msg = context.get("message", "asyncio error")
    if exc:
        logger.error(f"[AsyncioTask] {msg}: {exc}", exc_info=exc)
    else:
        logger.error(f"[AsyncioTask] {msg}: {context}")


def _install_asyncio_exception_handler():
    """Must run once the real event loop (uvicorn's) is running, not at
    import time — else this attaches to a throwaway loop uvicorn discards."""
    try:
        asyncio.get_running_loop().set_exception_handler(_asyncio_exception_handler)
    except RuntimeError:
        pass  # no running loop yet; call again from the startup event


def _sys_excepthook(exc_type, exc_value, exc_tb):
    """Last-resort net: a truly uncaught exception in the main thread
    (process-crashing bug) still gets written to today's error log
    before Python's default hook prints it and exits/propagates."""
    try:
        logger.error("[Uncaught] fatal exception", exc_info=(exc_type, exc_value, exc_tb))
    except Exception:
        pass
    _sys.__excepthook__(exc_type, exc_value, exc_tb)


_sys.excepthook = _sys_excepthook
_install_asyncio_exception_handler()

# ============================================================
# D1 (CLOUDFLARE) HELPERS
# ============================================================

# ── In-memory KV fallback (used when CF Worker is down) ──
_mem_kv: dict = {}
# Dedup repeated "[D1] set FAILED for key=X" spam when the SAME key fails
# back-to-back (e.g. live-quiz state hammering qs_{uid} every few seconds
# during a CF D1 outage) -- log once per key per outage window instead of
# once per call, so one real incident doesn't flood the error log.
_d1_set_fail_last: dict = {}  # key -> last logged timestamp
_D1_SET_FAIL_LOG_INTERVAL = 60  # seconds between repeat warnings for the same key

async def d1_set(key: str, value: dict, ttl: int = 86400):
    """2026-11-18 (user request): CF Worker's /d1/set was returning bare
    HTTP 500 for a stretch (D1-side issue, not a network exception, so the
    old code's try/except never caught it) -- qs_{uid}/lq_{uid} live-quiz
    state was silently NOT persisting to D1 while quietly returning True.
    Now: up to 2 retries (3 attempts total, small backoff) on a non-2xx
    response before falling back to memory, and a clear warning naming the
    status code + key so this is visible in logs instead of invisible."""
    _mem_kv[key] = value  # always mirror to memory first -- never lost even if D1 fails
    last_status = None
    last_err = None
    for attempt in range(3):
        try:
            c = await _get_shared_http_client()
            r = await c.post(f"{CF_WORKER_URL}/d1/set",
                json={"key": key, "value": value, "ttl": ttl}, timeout=15)
            if r.status_code >= 200 and r.status_code < 300 and r.text.strip():
                ok = r.json().get("ok", False)
                if ok:
                    return True
            last_status = r.status_code
        except Exception as e:
            last_err = e
        if attempt < 2:
            await asyncio.sleep(0.4 * (attempt + 1))  # 0.4s, 0.8s backoff
    _now = time.time()
    _last = _d1_set_fail_last.get(key, 0)
    if _now - _last >= _D1_SET_FAIL_LOG_INTERVAL:
        _d1_set_fail_last[key] = _now
        if last_err:
            logger.warning(f"[D1] set FAILED for key={key} after 3 attempts (using memory fallback): {last_err}")
        else:
            logger.warning(f"[D1] set FAILED for key={key} after 3 attempts -- CF Worker returned HTTP {last_status} every time (using memory fallback, repeats suppressed for {_D1_SET_FAIL_LOG_INTERVAL}s)")
    return True

async def d1_get(key: str) -> dict:
    try:
        c = await _get_shared_http_client()
        for _a in range(3):  # transient CF/D1 HTTP 500s (seen at startup) -- reads are safe to retry
            r = await c.get(f"{CF_WORKER_URL}/d1/get", params={"key": key}, timeout=15)
            if r.status_code >= 500 and _a < 2:
                await asyncio.sleep(0.4 * (_a + 1))
                continue
            break
        if r.text.strip():
            data = r.json()
            val = data.get("value")
            if val is not None:
                _mem_kv[key] = val  # mirror
                return val
        return _mem_kv.get(key)  # fallback: RAM
    except Exception as e:
        logger.warning(f"[D1] get warn (using memory): {e}")
        return _mem_kv.get(key)

async def d1_del(key: str):
    try:
        c = await _get_shared_http_client()
        await c.post(f"{CF_WORKER_URL}/d1/del", json={"key": key}, timeout=15)
    except Exception as e:
        logger.warning(f"[D1] del warn: {e}")
    _mem_kv.pop(key, None)  # always clean memory too


async def d1_query(sql: str, params: list = None, is_select: bool = True, suppress_log: bool = False) -> dict:
    try:
        body = {"sql": sql, "params": params or [], "token": D1_TOKEN}
        c = await _get_shared_http_client()
        # 2026-11-18: CF D1 worker returns bursts of transient HTTP 500s
        # (seen in logs: 9 in a row, plus on startup). Reads are idempotent,
        # so retry SELECTs up to 3x with short backoff before giving up.
        # Writes are NOT retried (a 500 may still have executed the INSERT).
        _attempts = 3 if is_select else 1
        for _a in range(_attempts):
            try:
                r = await c.post(f"{CF_WORKER_URL}/d1/query", json=body, timeout=15)
            except Exception:
                if _a < _attempts - 1:
                    await asyncio.sleep(0.4 * (_a + 1))
                    continue
                raise
            if r.status_code >= 500 and _a < _attempts - 1:
                await asyncio.sleep(0.4 * (_a + 1))
                continue
            break
        try:
            data = r.json()
        except Exception:
            if not suppress_log:
                logger.warning(f"[D1] query error: non-JSON response (status={r.status_code}) body={r.text[:300]!r} sql={sql[:120]!r}")
            return {"ok": False, "error": f"non-JSON response (status={r.status_code})"}
        if not data.get("ok"):
            err = data.get("error") or f"no error field (status={r.status_code}) raw={str(data)[:300]}"
            if not suppress_log:
                logger.warning(f"[D1] query error: {err} sql={sql[:120]!r}")
            return {"ok": False, "error": err}
        return data
    except Exception as e:
        if not suppress_log:
            logger.warning(f"[D1] query error: {type(e).__name__}: {e} sql={sql[:120]!r}")
        return {"ok": False, "error": str(e)}

async def d1_select(sql: str, params: list = None) -> list:
    r = await d1_query(sql, params, True)
    if r.get("ok") and r.get("results") is not None:
        return r.get("results", [])
    # ── CF down → Supabase direct fallback ──
    try:
        if "quizzes" in sql.lower() and params:
            qid = params[0]
            async with httpx.AsyncClient(timeout=10) as c:
                rr = await c.get(f"{SUPABASE_URL}/rest/v1/quiz_backups",
                    headers={"apikey": SUPABASE_KEY, "Authorization": f"Bearer {SUPABASE_KEY}"},
                    params={"quiz_id": f"eq.{qid}", "select": "*"})
            data = rr.json()
            if data and data[0]:
                b = data[0]
                import json as _json
                return [{
                    "id": b["quiz_id"], "name": b.get("name", "Special Topic"),
                    "description": "", "timer": 30, "shuffle": 0,
                    "csv_data": _json.dumps(b.get("questions", [])),
                    "tag": "", "exp_footer": "", "created_by": b.get("created_by", 0),
                }]
    except Exception as e:
        logger.warning(f"[D1] Supabase fallback failed: {e}")
    return []

async def d1_run(sql: str, params: list = None, return_id: bool = False, suppress_log: bool = False):
    r = await d1_query(sql, params, False, suppress_log=suppress_log)
    ok = r.get("ok")
    last_id = None
    if ok:
        meta = r.get("meta") or {}
        last_id = meta.get("last_row_id")

    # ── Always mirror quiz INSERT/REPLACE to BOTH Supabase accounts, ──
    # ── regardless of D1 success, so web quiz has a backup even when D1 is fine. ──
    try:
        sql_lower = sql.lower()
        if "quizzes" in sql_lower and ("insert" in sql_lower or "replace" in sql_lower) and params and len(params) >= 9:
            import json as _j
            qs = params[5]
            questions = _j.loads(qs) if isinstance(qs, str) else qs
            payload = {
                "quiz_id": params[0], "name": params[1],
                "questions": questions, "created_by": params[8] or 0,
            }
            # SB2 (secondary Supabase project) removed — project is paused/deleted
            # (DNS resolution fails on every call). Mirroring only to primary now.

            async def _mirror_one(url, key, is_secondary=False):
                if not url or not key:
                    return
                try:
                    headers = {"apikey": key, "Authorization": f"Bearer {key}",
                               "Content-Type": "application/json", "Prefer": "resolution=merge-duplicates"}
                    async with httpx.AsyncClient(timeout=10) as c:
                        rr = await c.post(f"{url}/rest/v1/quiz_backups",
                                          headers=headers, json=payload)
                    logger.info(f"[D1] Supabase mirror ({url}): {rr.status_code}")
                    if is_secondary:
                        _SB2_DOWN["flag"] = False
                except Exception as e2:
                    if is_secondary:
                        # This account (SB2) has been failing DNS resolution on every
                        # single call — almost certainly the Supabase project was
                        # paused/deleted (common on free tier after inactivity), not
                        # a transient network blip. Logging this at WARNING on every
                        # write just floods the logs without being actionable there;
                        # log it once, then stay silent until it recovers.
                        if not _SB2_DOWN["flag"]:
                            logger.warning(f"[D1] Supabase secondary mirror failed ({url}): {e2} — suppressing further identical warnings until it recovers. Check if this Supabase project is paused: https://supabase.com/dashboard")
                            _SB2_DOWN["flag"] = True
                    else:
                        logger.warning(f"[D1] Supabase mirror failed ({url}): {e2}")

            async def _mirror_both():
                await _mirror_one(SUPABASE_URL, SUPABASE_KEY)
            asyncio.create_task(_mirror_both())
    except Exception as e:
        logger.warning(f"[D1] Supabase mirror step failed: {e}")

    if return_id:
        return (bool(ok), last_id)
    return bool(ok)

# ============================================================
# /error COMMAND — SIMPLE FILE-BASED ERROR CAPTURE (AtlasBot-style)
# Every logger.error(...) call anywhere in the codebase is automatically
# captured here (no need to touch existing try/except blocks) and appended
# to a plain daily local log file for the /error command to tail. Replaces
# the previous D1 (Cloudflare)-backed structured logging system.
# ============================================================
import traceback as _traceback
from datetime import datetime as _datetime
import pytz as _pytz

BD_TZ = _pytz.timezone("Asia/Dhaka")
LOG_DIR = os.environ.get("LOG_DIR", "") or "logs"
os.makedirs(LOG_DIR, exist_ok=True)


def _error_log_path() -> str:
    return os.path.join(LOG_DIR, f"errors_{_datetime.now(BD_TZ).strftime('%Y-%m-%d')}.log")


def _append_error_log(record: logging.LogRecord):
    try:
        timestamp = _datetime.now(BD_TZ).strftime("%Y-%m-%d %H:%M:%S")
        tb = ""
        if record.exc_info:
            tb = "".join(_traceback.format_exception(*record.exc_info))
        with open(_error_log_path(), "a", encoding="utf-8") as f:
            f.write(f"[{timestamp}] {record.getMessage()}\n{tb}{'='*50}\n")
    except Exception:
        pass  # never let error logging itself crash the bot


class _FileErrorCaptureHandler(logging.Handler):
    """Captures every logger.warning()/error()/exception() call and appends
    it to today's local log file, without blocking the caller. Includes
    WARNING (not just ERROR+) since real diagnosable issues in this bot
    (auth failures, provider fallbacks, rate limits) are logged at WARNING
    level — restricting to ERROR-only made /error blind to them."""
    def emit(self, record: logging.LogRecord):
        if record.levelno < logging.WARNING:
            return
        try:
            _append_error_log(record)
        except Exception:
            pass  # logging must never raise


logging.getLogger().addHandler(_FileErrorCaptureHandler())


async def get_recent_errors(limit: int = 10) -> str:
    """Used by the /error command — returns the tail of today's plain-text
    error log file (AtlasBot-style), or '' if no errors logged today."""
    path = _error_log_path()
    if not os.path.exists(path):
        return ""
    try:
        with open(path, "r", encoding="utf-8") as f:
            content = f.read()
        return content.strip()
    except Exception:
        return ""


async def clear_error_logs():
    """Deletes today's error log file (AtlasBot-style /error clear)."""
    path = _error_log_path()
    try:
        if os.path.exists(path):
            os.remove(path)
    except Exception:
        pass


# ============================================================
# TELEGRAM HELPERS
# ============================================================
import re as _re_opt

def _strip_option_prefix(text: str) -> str:
    """Strip a leading 'A.'/'A)'/'A:'/'ক.'/'(A)' style label from a poll option,
    so options never show A,B,C,D (or ক,খ,গ,ঘ) prefixes to the user (item 2).
    Requires the separator to be followed by whitespace so legitimate content
    like 'ক-অক্ষর দিয়ে...' (a word that happens to start with ক-) is never
    mistaken for an option label and mangled."""
    if not isinstance(text, str):
        return text
    stripped = _re_opt.sub(
        r"^\s*[\(\[]?\s*[A-Da-dকখগঘ]\s*[\.\)\:।]\s+",
        "", text, count=1
    ).strip()
    return stripped if stripped else text

def _sanitize_poll_options(data: dict) -> dict:
    if isinstance(data.get("options"), list):
        data["options"] = [_strip_option_prefix(o) for o in data["options"]]
    return data


# ── Global proactive rate limiter for outbound Telegram API calls ──
# Telegram's own limit is roughly ~30 messages/sec GLOBAL per bot (across
# ALL chats/DMs combined, not per-user) plus a per-chat limit of ~1/sec.
# Previously the only defense was REACTIVE (wait after a 429 already
# happened) — under a burst (many users starting/answering quizzes within
# the same second) that meant a wave of 429s, retries, and delay for
# everyone. This is a simple async token-bucket that proactively paces
# outbound calls so bursts smooth out BEFORE hitting Telegram's limit,
# instead of after. Kept conservative (25/sec, safely under Telegram's
# ~30/sec) since a slightly slower poll delivery is far better than
# widespread 429s during a traffic spike.
_TG_RATE_LIMIT_PER_SEC = 25
_tg_rate_bucket = {"tokens": float(_TG_RATE_LIMIT_PER_SEC), "last_refill": time.time()}
_tg_rate_lock = asyncio.Lock()

async def _tg_rate_limit_wait():
    """Proactively paces outbound Telegram API calls to stay under the
    global per-bot rate limit, smoothing out bursts instead of only
    reacting to 429s after they've already happened."""
    async with _tg_rate_lock:
        now = time.time()
        elapsed = now - _tg_rate_bucket["last_refill"]
        _tg_rate_bucket["tokens"] = min(
            float(_TG_RATE_LIMIT_PER_SEC),
            _tg_rate_bucket["tokens"] + elapsed * _TG_RATE_LIMIT_PER_SEC
        )
        _tg_rate_bucket["last_refill"] = now
        if _tg_rate_bucket["tokens"] < 1:
            wait_s = (1 - _tg_rate_bucket["tokens"]) / _TG_RATE_LIMIT_PER_SEC
            await asyncio.sleep(wait_s)
            _tg_rate_bucket["tokens"] = 0
            _tg_rate_bucket["last_refill"] = time.time()
        else:
            _tg_rate_bucket["tokens"] -= 1


# Methods that actually count against Telegram's send-rate limit (outbound
# content to users/chats). Read-only/internal methods (getMe, getFile,
# answerCallbackQuery, setWebhook, etc.) are excluded — throttling those
# would slow down the bot for no benefit since they aren't what floods the
# per-bot send limit. sendPoll is ALSO excluded — poll delivery is timing-
# critical (the quiz session's pid must be set and the answer-race window
# depends on send_poll returning promptly); adding proactive delay here
# risks pid-mismatch/stall bugs that are worse than the rare 429 this was
# meant to prevent. The existing reactive 429-retry-after handling already
# covers sendPoll bursts safely without this timing risk.
_TG_RATE_LIMITED_METHODS = {
    "sendMessage", "sendPhoto", "sendDocument", "editMessageText",
    "forwardMessage", "copyMessage", "sendMediaGroup", "sendVideo", "sendAnimation",
}


async def tg_post(method: str, data: dict, _entity_retry: bool = False) -> dict:
    result = await _tg_post_inner(method, data)
    # ── Telegram HTML parse_mode chokes on literal '<'/'>' that end up in
    #    text/caption from interpolated exception strings, browser/Playwright
    #    log lines, scraped page content, etc. ("can't parse entities: ...").
    #    Instead of hunting down every f-string call site, catch it centrally
    #    here: on this specific error, HTML-escape the text/caption and send
    #    once more so the message still goes out (as literal text) instead of
    #    silently failing. ──
    if (not _entity_retry and isinstance(result, dict) and not result.get("ok")
            and data.get("parse_mode") == "HTML"
            and "can't parse entities" in (result.get("description") or "").lower()):
        field = "text" if isinstance(data.get("text"), str) else (
            "caption" if isinstance(data.get("caption"), str) else None)
        if field:
            import html as _html_mod
            escaped_data = dict(data, **{field: _html_mod.escape(data[field])})
            logger.warning(f"[TG] {method} entity parse error, retrying with escaped {field}")
            return await tg_post(method, escaped_data, _entity_retry=True)
    return result


async def _tg_post_inner(method: str, data: dict) -> dict:
    if method in _TG_RATE_LIMITED_METHODS:
        await _tg_rate_limit_wait()
    # ── Global MESSAGE_TOO_LONG guard: editMessageText has no chunking option
    #    (only one message to edit), so truncate centrally here to catch every
    #    call site (edit_msg, edit_rich_msg fallback, and raw tg_post calls
    #    scattered across app.py/special_module.py/menu_module.py) without
    #    needing to patch each one individually. sendMessage already has
    #    per-call chunking (_chunk_text/send_msg) so it's excluded here to
    #    avoid double-truncating text that's meant to be split, not cut. ──
    if method == "editMessageText" and isinstance(data.get("text"), str) and len(data["text"]) > _TG_MSG_LIMIT:
        data = dict(data, text=_truncate_for_edit(data["text"]))
    if method == "sendPoll":
        data = _sanitize_poll_options(data)
    # ── setWebhook special-case: target URL host must resolve on Telegram's
    #    side. pages.dev/workers.dev subdomains occasionally fail DNS resolve
    #    from Telegram's servers ("Failed to resolve host"). If the primary
    #    domain is used as webhook target and Telegram rejects it with a
    #    resolve error, retry once using the secondary domain instead. ──
    if method == "setWebhook" and _tg_mode == "cf-proxy":
        try:
            client = await _get_shared_http_client()
            r = await client.post(f"{TG_API}/setWebhook", json=data, timeout=60)
            result = r.json()
            if result.get("ok"):
                return result
            desc = (result.get("description") or "")
            if "resolve host" in desc.lower() and CF_WORKER_URL_2 and CF_WORKER_URL in str(data.get("url", "")):
                alt_url = data["url"].replace(CF_WORKER_URL, CF_WORKER_URL_2)
                logger.warning(f"[TG] setWebhook resolve failed on {CF_WORKER_URL}, retrying with {CF_WORKER_URL_2}")
                alt_data = dict(data, url=alt_url)
                r2 = await client.post(f"{TG_API}/setWebhook", json=alt_data, timeout=60)
                result2 = r2.json()
                if result2.get("ok"):
                    logger.info(f"[TG] setWebhook succeeded on fallback domain → {alt_url}")
                    return result2
                logger.warning(f"[TG] setWebhook fallback also failed: {result2.get('description')}")
                return result2
            logger.warning(f"[TG] setWebhook proxy failed: {desc}")
            return result
        except Exception as e:
            logger.warning(f"[TG] setWebhook proxy error: {type(e).__name__}: {e}")
            return {"ok": False, "error": str(e)}
    # ── Primary: CF Worker TG proxy (shared client, short timeout — CF hang/slow
    #    হলে যেন প্রতিটা command 60s আটকে না থেকে দ্রুত direct API-তে fallback করে) ──
    #    The shared client's keep-alive connection can go stale after any idle
    #    period (Space asleep, CF edge recycling idle sockets) — the first
    #    request on a dead connection raises a transport error even though
    #    the service itself is fine. Retry once on transient errors before
    #    falling through to "give up" (which, on HF where direct API is
    #    blocked, previously meant total silent failure on that one stale
    #    connection — exactly "1st command does nothing, 2nd works").
    # getFile নিজেই ছোট/দ্রুত call (Telegram এ file lookup, কোনো bytes না) —
    # তাই এটাকে ছোট timeout দেওয়া হলো (5s vs অন্য method গুলোর 12s), যাতে
    # CF proxy hang/slow হলে /csv এর "ফাইল খোঁজা হচ্ছে..." স্টেপ worst-case
    # 24s+12s=36s এর বদলে দ্রুত fallback এ চলে যায়।
    _proxy_timeout = 5 if method == "getFile" else 12

    def _is_permanent_block(result: dict) -> bool:
        # "bot was blocked by the user" / user deactivated / chat not found are
        # permanent — retrying across proxies or waiting 2.5s can never fix them,
        # it only burns proxy calls and delays the rest of the quiz queue.
        # "message can't be copied/forwarded" (service messages, poll-vote-only
        # notices, deleted-since messages) is equally permanent for
        # copyMessage/forwardMessage -- no amount of retrying changes it.
        # "message can't be deleted" (older than 48h, or bot lacks delete
        # rights there) and "message to delete not found" (already gone, or
        # never existed -- common in a /delete range with gaps) are equally
        # permanent for deleteMessage/deleteMessages -- retrying just burns
        # 2.5s+ per message across a whole bulk-delete range for nothing.
        desc = (result.get("description") or "").lower()
        return (
            "bot was blocked by the user" in desc
            or "user is deactivated" in desc
            or "chat not found" in desc
            or "message can't be copied" in desc
            or "message can't be forwarded" in desc
            or "message to copy not found" in desc
            or "message to forward not found" in desc
            or "message can't be deleted" in desc
            or "message to delete not found" in desc
        )

    async def _try_primary():
        for _proxy_attempt in range(2):
            try:
                client = await _get_shared_http_client()
                r = await client.post(f"{TG_API}/{method}", json=data, timeout=_proxy_timeout)
                try:
                    result = r.json()
                except Exception:
                    # Proxy returned non-JSON (e.g. an HTML error page during
                    # a CF Worker outage) — don't let JSONDecodeError masquerade
                    # as a parse-entities bug. Treat as a transient proxy failure.
                    logger.warning(f"[TG] {method} proxy returned non-JSON body (status {r.status_code}), snippet: {r.text[:120]!r}")
                    if _proxy_attempt == 0:
                        continue
                    return None, False
                if result.get("ok"):
                    return result, True
                desc = (result.get("description") or "")
                if "message is not modified" in desc.lower():
                    # Not a real failure — the message already shows the intended
                    # content (e.g. two rapid edits landed the same text). Treat
                    # as success so it doesn't trigger secondary-endpoint fallback
                    # + a 2.5s retry-wait for something that isn't actually broken.
                    return result, True
                if _is_permanent_block(result):
                    return result, "permanent"
                if result.get("error_code") == 429:
                    retry_after = result.get("parameters", {}).get("retry_after", 5)
                    logger.warning(f"[TG] {method} proxy 429, waiting {retry_after}s")
                    await asyncio.sleep(min(retry_after, 30) + 0.5)
                    # BUGFIX: previously fell through to `return result, False`
                    # right after this sleep -- so the whole wait was wasted
                    # and the 429 was handed back to the caller as a final
                    # failure instead of actually retrying the request. Now
                    # retry on the SAME endpoint once more (if this was the
                    # first attempt) before giving up on primary.
                    if _proxy_attempt == 0:
                        continue
                logger.warning(f"[TG] {method} proxy failed: {desc}")
                return result, False  # real response, don't retry
            except Exception as e:
                logger.warning(f"[TG] {method} proxy error (attempt {_proxy_attempt+1}/2): {type(e).__name__}: {e}")
                if _proxy_attempt == 0:
                    continue
        return None, False

    async def _try_secondary():
        if not (_tg_mode == "cf-proxy" and CF_WORKER_URL_2):
            return None, False
        try:
            alt_api = f"{CF_WORKER_URL_2}/tg-proxy"
            client = await _get_shared_http_client()
            r = await client.post(f"{alt_api}/{method}", json=data, timeout=_proxy_timeout)
            try:
                result = r.json()
            except Exception:
                logger.warning(f"[TG] {method} secondary proxy returned non-JSON body (status {r.status_code}), snippet: {r.text[:120]!r}")
                return None, False
            if result.get("ok"):
                return result, True
            desc = (result.get("description") or "")
            if "message is not modified" in desc.lower():
                return result, True
            if _is_permanent_block(result):
                return result, "permanent"
            logger.warning(f"[TG] {method} secondary CF proxy also failed: {desc}")
            return result, False
        except Exception as e:
            logger.warning(f"[TG] {method} secondary CF proxy error: {type(e).__name__}: {e}")
            return None, False

    global _last_good_api
    # sticky: try whichever endpoint last succeeded FIRST
    order = [("secondary", _try_secondary), ("primary", _try_primary)] if _last_good_api == "secondary" \
        else [("primary", _try_primary), ("secondary", _try_secondary)]

    for name, fn in order:
        result, ok = await fn()
        if ok == "permanent":
            (logger.debug if method in ("deleteMessage", "deleteMessages") else logger.warning)(f"[TG] {method} permanent failure ({result.get('description')}) — not retrying")
            return result
        if ok:
            if _last_good_api != name:
                logger.info(f"[TG] {method} succeeded via {name} — sticking with it for next calls")
            _last_good_api = name
            return result

    # ── Both CF endpoints failed — wait briefly (transient blip, e.g. CF edge
    #    recycling / cold start) and try the full order once more before
    #    finally giving up. Never falls through to direct API here — HF
    #    Space blocks outbound Telegram API access at the network level,
    #    that is a fixed platform constraint, not something to retry around. ──
    if _tg_mode == "cf-proxy":
        logger.warning(f"[TG] {method} both CF endpoints failed — waiting 2.5s and retrying once more")
        await asyncio.sleep(2.5)
        for name, fn in order:
            result, ok = await fn()
            if ok == "permanent":
                logger.warning(f"[TG] {method} permanent failure on retry ({result.get('description')}) — not retrying further")
                return result
            if ok:
                logger.info(f"[TG] {method} recovered via {name} on retry-after-wait")
                _last_good_api = name
                return result
        logger.error(f"[TG] {method} CF proxy failed and direct API is blocked on this platform — giving up")
        return result if result else {"ok": False, "error": "cf_proxy_failed_direct_blocked"}
    for attempt in range(2):
        try:
            client = await _get_shared_http_client()
            r = await client.post(f"https://api.telegram.org/bot{BOT_TOKEN}/{method}", json=data, timeout=60)
            result = r.json()
            if not result.get("ok"):
                if result.get("error_code") == 429:
                    retry_after = result.get("parameters", {}).get("retry_after", 5)
                    logger.warning(f"[TG] {method} direct 429, waiting {retry_after}s")
                    await asyncio.sleep(min(retry_after, 30) + 0.5)
                logger.warning(f"[TG] {method} direct failed: {result.get('description')}")
            return result
        except Exception as e:
            logger.error(f"[TG] {method} direct error (attempt {attempt+1}/2): {type(e).__name__}: {e}")
            if attempt == 0:
                await asyncio.sleep(1.5)
                continue
            return {"ok": False, "error": str(e)}

# ============================================================
# BOT USERNAME — cached, real username via getMe() (never hardcode)
# ============================================================
_BOT_USERNAME_CACHE = {"value": None}

async def get_bot_username() -> str:
    """Real bot username getMe() diye fetch kore, process lifetime cache kore.
    Deep-link (Quiz Solve/Poll Solve/Premium PDF) URL banate always ei
    function use korte hobe — kokhono hardcode username diye na."""
    if _BOT_USERNAME_CACHE["value"]:
        return _BOT_USERNAME_CACHE["value"]
    try:
        info = await tg_post("getMe", {})
        uname = info.get("result", {}).get("username")
        if uname:
            _BOT_USERNAME_CACHE["value"] = uname
            return uname
    except Exception as e:
        logger.error(f"[BotUsername] getMe failed: {e}")
    return "atlasQuizProBot"  # last-resort fallback only

async def send_rich_msg(chat_id, markdown_text: str, fallback_text: str = None) -> dict:
    """
    Sends a REAL Telegram table/rich-formatted message using Bot API 10.1's
    sendRichMessage (via telegramify-markdown's richify()). This is a brand
    new (June 2026) endpoint -- if it's rejected/unsupported/errors for any
    reason, automatically falls back to plain sendMessage (HTML) using
    fallback_text (or a stripped-markdown version) so the message is NEVER
    lost/silently dropped.
    """
    try:
        from telegramify_markdown import richify
        rich_message = richify(markdown_text)
        result = await tg_post("sendRichMessage", {
            "chat_id": chat_id,
            "rich_message": rich_message.to_dict(),
        })
        if result.get("ok"):
            return result
        logger.warning(f"[RichMsg] sendRichMessage rejected, falling back to plain text: {result.get('description')}")
    except Exception as e:
        logger.warning(f"[RichMsg] sendRichMessage failed, falling back to plain text: {e}")
    return await send_msg(chat_id, fallback_text if fallback_text else markdown_text, parse_mode="HTML")


async def send_rich_html_msg(chat_id, html_text: str, fallback_text: str = None) -> dict:
    """
    sendRichMessage with raw Rich HTML (Bot API 10.1+), bypassing
    telegramify-markdown richify() -- richify doubles LaTeX backslashes
    (\\begin{bmatrix}), which breaks <tg-math> rendering. Here the HTML
    is built by the caller so LaTeX stays exact (\begin{bmatrix}...).
    Falls back to plain sendMessage so the message is never lost.
    """
    try:
        result = await tg_post("sendRichMessage", {
            "chat_id": chat_id,
            "rich_message": {"html": html_text},
        })
        if result.get("ok"):
            return result
        logger.warning(f"[RichHtml] sendRichMessage rejected, falling back: {result.get('description')}")
    except Exception as e:
        logger.warning(f"[RichHtml] sendRichMessage failed, falling back: {e}")
    if fallback_text:
        return await send_msg(chat_id, fallback_text, parse_mode="HTML")
    return {"ok": False, "error": "rich html failed, no fallback"}

async def edit_rich_msg(chat_id, message_id: int, markdown_text: str, fallback_text: str = None) -> dict:
    """
    editMessageText er notun (Bot API 10.1+) `rich_message` param diye
    existing message ke real table/rich format e update kore (richify()
    diye markdown_text -> rich_message convert kore). Reject/error hole
    automatically plain edit_msg (HTML) e fallback kore -- kokhono silently
    fail kore na.
    """
    try:
        from telegramify_markdown import richify
        rich_message = richify(markdown_text)
        result = await tg_post("editMessageText", {
            "chat_id": chat_id,
            "message_id": message_id,
            "rich_message": rich_message.to_dict(),
        })
        if result.get("ok"):
            return result
        logger.warning(f"[RichMsg] editMessageText(rich_message) rejected, falling back to plain text: {result.get('description')}")
    except Exception as e:
        logger.warning(f"[RichMsg] editMessageText(rich_message) failed, falling back to plain text: {e}")
    return await edit_msg(chat_id, message_id, fallback_text if fallback_text else markdown_text, parse_mode="HTML")

_TG_MSG_LIMIT = 4096

def _chunk_text(text: str, limit: int = _TG_MSG_LIMIT) -> list:
    if len(text) <= limit:
        return [text]
    chunks = []
    while text:
        if len(text) <= limit:
            chunks.append(text)
            break
        cut = text.rfind("\n", 0, limit)
        if cut == -1:
            cut = text.rfind(" ", 0, limit)
        if cut == -1 or cut < limit // 2:
            cut = limit
        chunks.append(text[:cut])
        text = text[cut:].lstrip("\n")
    return chunks

async def send_msg(chat_id, text: str, parse_mode: str = "HTML",
                   reply_markup=None, reply_to_message_id: int = None) -> dict:
    chunks = _chunk_text(text)
    if len(chunks) == 1:
        data = {"chat_id": chat_id, "text": text, "parse_mode": parse_mode}
        if reply_markup:
            data["reply_markup"] = reply_markup
        if reply_to_message_id:
            data["reply_to_message_id"] = reply_to_message_id
        return await tg_post("sendMessage", data)

    result = {}
    for i, chunk in enumerate(chunks):
        data = {"chat_id": chat_id, "text": chunk, "parse_mode": parse_mode}
        if reply_to_message_id and i == 0:
            data["reply_to_message_id"] = reply_to_message_id
        if reply_markup and i == len(chunks) - 1:
            data["reply_markup"] = reply_markup
        result = await tg_post("sendMessage", data)
    return result

def _truncate_for_edit(text: str, limit: int = _TG_MSG_LIMIT) -> str:
    if len(text) <= limit:
        return text
    marker = "\n\n...(truncated)"
    cut = limit - len(marker)
    nl = text.rfind("\n", 0, cut)
    if nl != -1 and nl > cut // 2:
        cut = nl
    return text[:cut] + marker

async def edit_msg(chat_id, message_id: int, text: str, parse_mode: str = "HTML", reply_markup: dict = None) -> dict:
    text = _truncate_for_edit(text)
    payload = {
        "chat_id": chat_id,
        "message_id": message_id,
        "text": text,
        "parse_mode": parse_mode
    }
    if reply_markup is not None:
        payload["reply_markup"] = reply_markup
    return await tg_post("editMessageText", payload)

_TG_CAPTION_LIMIT = 1024

def _truncate_for_caption(text: str, limit: int = _TG_CAPTION_LIMIT) -> str:
    if len(text) <= limit:
        return text
    marker = "\n...(truncated)"
    cut = limit - len(marker)
    nl = text.rfind("\n", 0, cut)
    if nl != -1 and nl > cut // 2:
        cut = nl
    return text[:cut] + marker

async def edit_msg_caption(chat_id, message_id: int, caption: str, parse_mode: str = "HTML") -> dict:
    # Truncate to Telegram's 1024-char caption limit -- without this,
    # long captions caused a repeating fail loop: both CF proxy attempts
    # return 400 MEDIA_CAPTION_TOO_LONG, retried once more, still fails,
    # and the caption update is silently dropped every time.
    caption = _truncate_for_caption(caption)
    return await tg_post("editMessageCaption", {
        "chat_id": chat_id,
        "message_id": message_id,
        "caption": caption,
        "parse_mode": parse_mode
    })

async def send_photo(chat_id, photo_bytes: bytes, caption: str = "",
                     reply_markup=None, reply_to_message_id: int = None,
                     message_thread_id: int = None) -> dict:
    # ── Primary: CF Worker (b64 proxy, shared client) ──
    # Timeout tightened 60s -> 20s: a hung/slow proxy was blocking a full
    # minute before ever trying the direct-API fallback below, which made
    # every retry cycle painfully slow when the proxy was flaky. 20s is
    # still generous for a healthy proxy but fails fast into the fallback
    # when it isn't.
    try:
        b64 = base64.b64encode(photo_bytes).decode()
        data = {"chat_id": str(chat_id), "caption": caption, "photo_b64": b64}
        if reply_markup: data["reply_markup"] = reply_markup
        if reply_to_message_id: data["reply_to_message_id"] = reply_to_message_id
        if message_thread_id: data["message_thread_id"] = message_thread_id
        client = await _get_shared_http_client()
        r = await client.post(f"{CF_WORKER_URL}/tg-sendphoto", json=data, timeout=20)
        result = r.json()
        if result.get("ok"): return result
        logger.warning(f"[TG] sendPhoto CF returned not-ok: {result.get('error') or result}")
    except Exception as e:
        logger.warning(f"[TG] sendPhoto CF failed: {e}")
    # ── Fallback: Direct TG API multipart ──
    # SKIPPED entirely on Hugging Face Spaces: HF blocks outbound access to
    # api.telegram.org at the network level, so this call is guaranteed to
    # fail there -- it was previously burning up to 60s of dead time on
    # every single retry cycle for nothing before looping back to CF. On
    # any other host (Render, local, etc.) this fallback still runs as-is.
    if _ON_HUGGINGFACE:
        return {"ok": False, "error": "CF Worker failed; direct-API fallback skipped (blocked on HF Spaces)"}
    try:
        fields = {"chat_id": str(chat_id), "caption": caption, "parse_mode": "HTML"}
        if reply_to_message_id: fields["reply_to_message_id"] = str(reply_to_message_id)
        if message_thread_id: fields["message_thread_id"] = str(message_thread_id)
        if reply_markup:
            import json as _j
            fields["reply_markup"] = _j.dumps(reply_markup)
        files = {"photo": ("photo.jpg", photo_bytes, "image/jpeg")}
        client = await _get_shared_http_client()
        r = await client.post(
            f"https://api.telegram.org/bot{BOT_TOKEN}/sendPhoto",
            data=fields, files=files, timeout=60)
        return r.json()
    except Exception as e:
        logger.error(f"[TG] sendPhoto direct failed: {e}")
        return {"ok": False, "error": str(e)}

async def send_photo_by_id(chat_id, file_id: str, caption: str = "",
                           parse_mode: str = "HTML", reply_to_message_id: int = None) -> dict:
    data = {
        "chat_id": chat_id,
        "photo": file_id,
        "caption": caption,
        "parse_mode": parse_mode
    }
    if reply_to_message_id:
        data["reply_to_message_id"] = reply_to_message_id
    return await tg_post("sendPhoto", data)

async def send_media_group(chat_id, photos: list, reply_to_message_id: int = None) -> dict:
    """Send up to 10 photos as a single Telegram album (media group).
    photos: list of (filename, bytes) tuples, in the order they should appear.
    Uses direct multipart upload (attach://) since CF Worker's JSON proxy
    doesn't support multi-file album uploads."""
    import json as _j
    media = []
    files = {}
    for i, (fname, fbytes) in enumerate(photos):
        key = f"photo{i}"
        media.append({"type": "photo", "media": f"attach://{key}"})
        files[key] = (fname, fbytes, "image/jpeg")
    fields = {"chat_id": str(chat_id), "media": _j.dumps(media)}
    if reply_to_message_id:
        fields["reply_to_message_id"] = str(reply_to_message_id)
    try:
        c = await _get_shared_http_client()
        r = await c.post(
            f"https://api.telegram.org/bot{BOT_TOKEN}/sendMediaGroup",
            data=fields, files=files, timeout=180)
        return r.json()
    except Exception as e:
        logger.error(f"[sendMediaGroup] failed: {e}")
        return {"ok": False, "error": str(e)}

def compress_pdf_to_target(file_bytes: bytes, target_bytes: int = 48 * 1024 * 1024,
                            quality_first: bool = False) -> bytes:
    """Downsample + re-encode embedded raster images in a PDF until it fits
    under target_bytes (default 48MB, safely under Telegram's 50MB bot
    upload cap). Text/vector content stays lossless — only images degrade.
    Tries progressively harsher settings; returns the smallest result
    achieved even if the target isn't reached (original as last resort).

    quality_first=True stops as soon as the FIRST (mildest) step reduces
    the file at all — used by /compress where the goal is "shrink size,
    keep quality high", not "squeeze under a hard limit"."""
    import fitz  # PyMuPDF
    from io import BytesIO
    from PIL import Image

    # (max_dimension_px, jpeg_quality) tried in order, mildest first
    STEPS = [(2200, 82)] if quality_first else [(2000, 70), (1500, 55), (1100, 42), (900, 32), (700, 25)]
    best = file_bytes
    for max_dim, quality in STEPS:
        try:
            src = fitz.open(stream=file_bytes, filetype="pdf")
            for page in src:
                for img in page.get_images(full=True):
                    xref = img[0]
                    try:
                        base = src.extract_image(xref)
                        pil_img = Image.open(BytesIO(base["image"]))
                        if pil_img.mode not in ("RGB", "L"):
                            pil_img = pil_img.convert("RGB")
                        w, h = pil_img.size
                        if max(w, h) > max_dim:
                            scale = max_dim / max(w, h)
                            pil_img = pil_img.resize(
                                (max(1, int(w * scale)), max(1, int(h * scale))),
                                Image.LANCZOS)
                        buf = BytesIO()
                        pil_img.save(buf, format="JPEG", quality=quality, optimize=True)
                        src.update_stream(xref, buf.getvalue(), compress=0)
                        # Ensure the image XObject is flagged as DCTDecode/JPEG
                        # so viewers decode it correctly after the swap.
                        src.xref_set_key(xref, "Filter", "/DCTDecode")
                        src.xref_set_key(xref, "ColorSpace",
                                          "/DeviceGray" if pil_img.mode == "L" else "/DeviceRGB")
                        src.xref_set_key(xref, "Width", str(pil_img.width))
                        src.xref_set_key(xref, "Height", str(pil_img.height))
                        src.xref_set_key(xref, "BitsPerComponent", "8")
                    except Exception as e:
                        logger.warning(f"[compress_pdf] xref={xref} image swap failed: {e}")
                        continue
            out_buf = BytesIO()
            src.save(out_buf, garbage=4, deflate=True, clean=True)
            src.close()
            out = out_buf.getvalue()
            if len(out) < len(best):
                best = out
            if quality_first and len(out) < len(file_bytes):
                return out
            if len(out) <= target_bytes:
                return out
        except Exception as e:
            logger.warning(f"[compress_pdf] step maxdim={max_dim} failed: {e}")
            continue
    return best


async def _send_document_via_userbot(chat_id, file_bytes: bytes, filename: str,
                                      caption: str = "", reply_to_message_id: int = None,
                                      message_thread_id: int = None) -> Optional[dict]:
    """2026-11-14 (user request): files over Telegram's 50MB bot-upload cap
    get uploaded by the existing Telethon USER session instead (real account,
    not a bot — Telegram allows up to 2GB/4GB-premium per file for those).
    This reuses poll_extract.SESSION_STR/API_ID/API_HASH, the exact same
    session /delete already runs in production, so no new login/session is
    needed. Returns None (caller falls through to its normal error) if the
    session isn't configured or the upload itself fails for any reason —
    never raises. The user account must already be a member of chat_id (same
    requirement /delete has) for this to work in a group/channel; for a
    private chat with the bot, the user account must share a chat with that
    user, which generally is NOT the case — this path is mainly useful for
    groups/channels the owner's own account is already in.
    """
    try:
        from poll_extract import SESSION_STR as _USR_SESSION, API_ID as _USR_API_ID, API_HASH as _USR_API_HASH
    except Exception:
        return None
    if not _USR_SESSION:
        return None
    try:
        from telethon import TelegramClient
        from telethon.sessions import StringSession
        import io as _io
        uclient = TelegramClient(StringSession(_USR_SESSION), _USR_API_ID, _USR_API_HASH)
        await uclient.connect()
        if not await uclient.is_user_authorized():
            await uclient.disconnect()
            return None
        buf = _io.BytesIO(file_bytes)
        buf.name = filename
        sent = await uclient.send_file(
            chat_id, buf,
            caption=caption or None,
            reply_to=reply_to_message_id,
            force_document=True,
        )
        await uclient.disconnect()
        size_mb = len(file_bytes) / 1024 / 1024
        logger.info(f"[sendDoc] {size_mb:.1f}MB file sent via userbot fallback (bot API 50MB cap bypassed)")
        return {"ok": True, "result": {"message_id": getattr(sent, "id", None)}, "_via": "userbot"}
    except Exception as e:
        logger.warning(f"[sendDoc] userbot fallback failed: {e}")
        return None


async def send_document(chat_id, file_bytes: bytes, filename: str,
                        caption: str = "", mime_type="application/octet-stream",
                        reply_to_message_id: int = None, parse_mode: str = "HTML",
                        message_thread_id: int = None, reply_markup: dict = None) -> dict:
    if caption and len(caption) > 1024:
        caption = caption[:1021] + "..."

    # Telegram Bot API hard limit: bots can upload max 50MB per file
    # (2GB only via a self-hosted local Bot API server, which we don't run).
    # Above this, every path (CF Worker, direct) will fail — CF Worker also
    # has its own smaller request-body ceiling. Fail fast with a clear reason
    # instead of burning 3 retries/timeouts to arrive at "ConnectError".
    TG_MAX_UPLOAD = 50 * 1024 * 1024
    if len(file_bytes) > TG_MAX_UPLOAD:
        size_mb = len(file_bytes) / 1024 / 1024
        # 2026-11-14 (user request): don't just give up at 50MB — the app
        # already runs a Telethon USER session (poll_extract.SESSION_STR,
        # same one /delete uses) which, being a real account and not a bot,
        # can upload up to 2GB (4GB on Telegram Premium). Try that before
        # failing outright.
        userbot_r = await _send_document_via_userbot(
            chat_id, file_bytes, filename, caption,
            reply_to_message_id=reply_to_message_id,
            message_thread_id=message_thread_id,
        )
        if userbot_r is not None:
            return userbot_r
        logger.error(f"[sendDoc] file {size_mb:.1f}MB exceeds Telegram's 50MB bot upload limit (userbot fallback unavailable/failed)")
        return {"ok": False, "error": f"File is {size_mb:.1f}MB — Telegram bots can only upload files up to 50MB."}

    # Raw-binary query params (2026-12-07 fix): metadata travels in the URL,
    # file_bytes go straight into the request body with NO base64 anywhere —
    # removes the Python-side encode + in-memory double-buffer entirely
    # (see SKIP_CF_THRESHOLD comment above for the old RAM problem this caused).
    raw_params = {
        "chat_id": str(chat_id), "caption": caption, "parse_mode": parse_mode,
        "filename": filename, "mime_type": mime_type,
    }
    if reply_to_message_id: raw_params["reply_to_message_id"] = str(reply_to_message_id)
    if message_thread_id: raw_params["message_thread_id"] = str(message_thread_id)
    if reply_markup: raw_params["reply_markup"] = json.dumps(reply_markup)

    # Legacy b64 JSON body kept only as a fallback path (older Worker deploy
    # without /tg-senddoc-raw, or if the raw path errors for an unseen reason).
    data = {
        "chat_id": str(chat_id), "caption": caption, "parse_mode": parse_mode,
        "filename": filename, "mime_type": mime_type,
        "doc_b64": base64.b64encode(file_bytes).decode()
    }
    if reply_to_message_id: data["reply_to_message_id"] = reply_to_message_id
    if message_thread_id: data["message_thread_id"] = message_thread_id
    if reply_markup: data["reply_markup"] = json.dumps(reply_markup)

    def _parse_cf_resp(r, tag):
        """CF Worker/edge can return an EMPTY or non-JSON body (edge timeout,
        CPU/memory limit kill, 5xx html page) — plain r.json() then raises
        the opaque 'Expecting value: line 1 column 1' error with zero info.
        Parse defensively and log status + raw body so real cause is visible."""
        try:
            return r.json()
        except Exception:
            body_preview = (r.text or "")[:200]
            logger.warning(f"[sendDoc] {tag} bad response status={r.status_code} body={body_preview!r}")
            return {"ok": False, "error": f"non-json response (status {r.status_code})"}

    # Large files risk CF Worker CPU/memory limits (base64 decode doubles
    # payload in-memory) → skip straight to direct upload for big docs.
    # NOTE: direct api.telegram.org is network-unreachable from this host
    # (observed: ConnectError on every direct attempt) — CF Worker is the
    # ONLY path that actually works here, so keep this threshold close to
    # Telegram's own 50MB bot upload ceiling rather than bailing out early
    # into a direct-upload path that can never succeed.
    # 2026-10-28: lowered 45MB->15MB. On Render free (512MB physical), the
    # base64.b64encode() above (line ~990) holds raw file_bytes AND its
    # base64 copy (1.33x larger) in memory simultaneously -- a mid-size PDF
    # (15-20MB) already risks tipping total process RSS over 512MB when
    # combined with other in-flight state (D1 writes, Gemini buffers),
    # causing "Cannot allocate memory" across unrelated code paths (sendDoc,
    # D1 query) in the same request, not just this one. Skip the b64 CF
    # path earlier and go straight to raw-bytes direct multipart upload
    # (no in-memory doubling) for anything above 15MB.
    # 2026-11-15: direct api.telegram.org is network-unreachable from this
    # host (ConnectError on every attempt — see comment above), so skipping
    # CF Worker above this threshold sent files straight into a dead path
    # with guaranteed failure. Raised close to Telegram's 50MB ceiling so
    # CF Worker (the only path that works here) is always tried first;
    # the base64 double-buffer risk is secondary to a guaranteed failure.
    # 2026-12-04: the Worker's atob-decode was previously a manual
    # char-by-char JS loop, which could burn enough CPU time on large
    # files (e.g. 48MB) to get the isolate killed mid-request — the
    # actual cause of the "exceeds CF threshold, skipping" -> guaranteed
    # direct-path ConnectError failures seen in logs. The Worker now
    # decodes via Uint8Array.from(str, charCodeAt) (b64ToBytes), a single
    # native call instead of an interpreted loop, so it's no longer the
    # bottleneck at these sizes. Never skip CF now — direct is a dead
    # path on HF regardless of size, so skipping CF only guarantees failure.
    SKIP_CF_THRESHOLD = TG_MAX_UPLOAD  # effectively disabled; CF Worker handles full range now
    skip_cf = len(file_bytes) > SKIP_CF_THRESHOLD
    if skip_cf:
        logger.warning(f"[sendDoc] file {len(file_bytes)}B exceeds CF threshold, skipping CF Worker paths")

    # ── Primary: CF Worker (b64 proxy, shared client) ──
    # 2026-11-21 (user report): a small CSV (few KB) took a long time to
    # arrive after the dashboard hit 100%. Root cause not yet confirmed --
    # logging each stage's elapsed time here so the NEXT occurrence's logs
    # show exactly which stage (CF primary / secondary / direct) is slow,
    # instead of guessing.
    _sd_t0 = time.monotonic()
    if not skip_cf:
        # ── Primary: raw-binary endpoint (no base64 anywhere) ──
        try:
            c = await _get_shared_http_client()
            r = await c.post(f"{CF_WORKER_URL}/tg-senddoc-raw", params=raw_params,
                              content=file_bytes, timeout=60)
            logger.info(f"[sendDoc] CF raw-primary responded in {time.monotonic()-_sd_t0:.1f}s (file={len(file_bytes)}B)")
            result = _parse_cf_resp(r, "CF raw-primary")
            if result.get("ok"): return result
            _err_desc = result.get("description") or result.get("error") or ""
            logger.warning(f"[sendDoc] CF raw-primary non-ok: {_err_desc}")
            if "message to be replied not found" in str(_err_desc).lower() and "reply_to_message_id" in raw_params:
                logger.warning("[sendDoc] reply target gone — retrying raw without reply_to_message_id")
                retry_params = {k: v for k, v in raw_params.items() if k != "reply_to_message_id"}
                r = await c.post(f"{CF_WORKER_URL}/tg-senddoc-raw", params=retry_params,
                                  content=file_bytes, timeout=60)
                result = _parse_cf_resp(r, "CF raw-primary (no-reply retry)")
                if result.get("ok"): return result
        except Exception as e:
            _e_desc = f"{type(e).__name__}: {e}" if str(e) else f"{type(e).__name__} (no message)"
            logger.warning(f"[sendDoc] CF raw-primary failed: {_e_desc}")

        # ── Legacy fallback: b64 JSON endpoint (older Worker deploy safety net) ──
        try:
            r = await c.post(f"{CF_WORKER_URL}/tg-senddoc", json=data, timeout=60)
            logger.info(f"[sendDoc] CF b64-primary responded in {time.monotonic()-_sd_t0:.1f}s (file={len(file_bytes)}B)")
            result = _parse_cf_resp(r, "CF primary")
            if result.get("ok"): return result
            _err_desc = result.get("description") or result.get("error") or ""
            logger.warning(f"[sendDoc] CF primary non-ok: {_err_desc}")
            if "message to be replied not found" in str(_err_desc).lower() and "reply_to_message_id" in data:
                # Reply target (e.g. the job's status/dashboard message) is
                # gone -- retrying with the same reply_to_message_id will
                # never succeed. Drop it and send as a standalone message
                # instead of failing the whole document send outright.
                logger.warning("[sendDoc] reply target gone — retrying without reply_to_message_id")
                data = {k: v for k, v in data.items() if k != "reply_to_message_id"}
                r = await c.post(f"{CF_WORKER_URL}/tg-senddoc", json=data, timeout=60)
                result = _parse_cf_resp(r, "CF primary (no-reply retry)")
                if result.get("ok"): return result
        except Exception as e:
            _e_desc = f"{type(e).__name__}: {e}" if str(e) else f"{type(e).__name__} (no message)"
            logger.warning(f"[sendDoc] CF failed: {_e_desc}")

    # ── Secondary: alt CF Worker domain (HF blocks direct api.telegram.org
    #    outbound, so on that platform this is the ONLY real fallback —
    #    without it, any primary-CF blip becomes a guaranteed failure). ──
    if CF_WORKER_URL_2 and not skip_cf:
        try:
            c = await _get_shared_http_client()
            r = await c.post(f"{CF_WORKER_URL_2}/tg-senddoc", json=data, timeout=60)
            result = _parse_cf_resp(r, "CF secondary")
            if result.get("ok"): return result
            _err_desc = result.get("description") or result.get("error") or ""
            logger.warning(f"[sendDoc] CF secondary non-ok: {_err_desc}")
            if "message to be replied not found" in str(_err_desc).lower() and "reply_to_message_id" in data:
                logger.warning("[sendDoc] reply target gone — retrying without reply_to_message_id (secondary)")
                data = {k: v for k, v in data.items() if k != "reply_to_message_id"}
                r = await c.post(f"{CF_WORKER_URL_2}/tg-senddoc", json=data, timeout=60)
                result = _parse_cf_resp(r, "CF secondary (no-reply retry)")
                if result.get("ok"): return result
        except Exception as e:
            _e_desc = f"{type(e).__name__}: {e}" if str(e) else f"{type(e).__name__} (no message)"
            logger.warning(f"[sendDoc] CF secondary failed: {_e_desc}")

    # ── Last resort: direct TG API multipart (works on Render; on HF this
    #    will also fail since outbound api.telegram.org is blocked there,
    #    but costs little to try after both CF paths are exhausted). ──
    last_err = None
    for attempt in range(2):  # one retry — ConnectError is often a transient blip
        try:
            fields = {"chat_id": str(chat_id), "caption": caption, "parse_mode": parse_mode}
            if reply_to_message_id: fields["reply_to_message_id"] = str(reply_to_message_id)
            if message_thread_id: fields["message_thread_id"] = str(message_thread_id)
            if reply_markup: fields["reply_markup"] = json.dumps(reply_markup)
            c = await _get_shared_http_client()
            if filename.isascii():
                # Plain ASCII filename — httpx's built-in multipart handling is fine.
                files = {"document": (filename, file_bytes, mime_type)}
                r = await c.post(
                    f"https://api.telegram.org/bot{BOT_TOKEN}/sendDocument",
                    data=fields, files=files, timeout=120)
                return r.json()
            else:
                # Non-ASCII filename (Bengali/etc) — httpx writes the raw UTF-8
                # bytes directly into the quoted filename="..." parameter with no
                # RFC 5987 encoding, which Telegram/intermediate proxies can
                # mis-interpret as Latin-1 and corrupt (mojibake). Build the
                # multipart body by hand with a proper filename*=UTF-8''...
                # parameter (RFC 5987) alongside an ASCII-safe fallback name.
                r = await _send_document_multipart_rfc5987(
                    c, chat_id, file_bytes, filename, caption, mime_type,
                    reply_to_message_id, message_thread_id, parse_mode
                )
                return r
        except Exception as e:
            last_err = f"{type(e).__name__}: {e}" if str(e) else f"{type(e).__name__} (no message)"
            logger.warning(f"[sendDoc] direct attempt {attempt+1} failed: {last_err}")
            if attempt == 0:
                await asyncio.sleep(1.5)

    logger.error(f"[sendDoc] direct failed after retries: {last_err}")
    return {"ok": False, "error": last_err}


async def _send_document_multipart_rfc5987(client, chat_id, file_bytes: bytes, filename: str,
                                             caption: str, mime_type: str,
                                             reply_to_message_id: int, message_thread_id: int,
                                             parse_mode: str) -> dict:
    """Manually-built multipart/form-data body for non-ASCII (e.g. Bengali)
    filenames. Telegram's Bot API does NOT honor RFC 5987 filename*=UTF-8''...
    — it only reads the plain filename="..." field — so we put the raw UTF-8
    filename directly there instead of an ASCII fallback + filename* param."""
    import uuid
    boundary = "----AtlasWM" + uuid.uuid4().hex
    parts = []

    def push_field(name, value):
        parts.append(
            f'--{boundary}\r\nContent-Disposition: form-data; name="{name}"\r\n\r\n{value}\r\n'.encode("utf-8")
        )

    push_field("chat_id", str(chat_id))
    push_field("caption", caption or "")
    if parse_mode:
        push_field("parse_mode", parse_mode)
    if reply_to_message_id:
        push_field("reply_to_message_id", str(reply_to_message_id))
    if message_thread_id:
        push_field("message_thread_id", str(message_thread_id))

    parts.append(
        (f'--{boundary}\r\nContent-Disposition: form-data; name="document"; '
         f'filename="{filename}"\r\n'
         f'Content-Type: {mime_type}\r\n\r\n').encode("utf-8")
    )
    parts.append(file_bytes)
    parts.append(f"\r\n--{boundary}--\r\n".encode("utf-8"))

    body = b"".join(parts)
    r = await client.post(
        f"https://api.telegram.org/bot{BOT_TOKEN}/sendDocument",
        content=body,
        headers={"Content-Type": f"multipart/form-data; boundary={boundary}"},
        timeout=120,
    )
    return r.json()



def extract_image_url(text: str):
    """<img src="URL"> ট্যাগ থেকে image URL বের করে, বাকি টেক্সট ক্লিন করে রিটার্ন করে।"""
    if not text:
        return None, text
    match = re.search(r'<img[^>]+src=["\']([^"\']+)["\']', text)
    if not match:
        return None, text
    url = match.group(1)
    clean_text = re.sub(r'<img[^>]+>', '', text).strip()
    return url, clean_text


async def send_poll(chat_id, question: str, options: list, correct_idx: int,
                    explanation: str = "", reply_to_message_id: int = None,
                    message_thread_id: int = None, is_anonymous: bool = True,
                    open_period: int = None, poll_type: str = "quiz") -> dict:
    # প্রতিটা অংশ (question/option/explanation) থেকে <img> ট্যাগ থাকলে আলাদা করা হচ্ছে —
    # Bot API 10.0 (May 2026)-এ InputPollMedia/InputPollOptionMedia/explanation_media
    # যোগ হয়েছে, যেটা দিয়ে poll question/option/explanation-এ ছবি embed করা যায়।
    q_img_url, q_clean = extract_image_url(question)
    exp_img_url, exp_clean = extract_image_url(explanation)

    options_list = []
    api_options = []
    has_opt_image = False
    for opt in options:
        img_url, clean_opt = extract_image_url(opt)
        clean_opt = (clean_opt or opt)[:100]
        options_list.append(clean_opt)
        if img_url:
            has_opt_image = True
            api_options.append({"text": clean_opt, "media": {"type": "photo", "media": img_url}})
        else:
            api_options.append({"text": clean_opt})

    base_data = {
        "chat_id": chat_id,
        "type": poll_type,
        "correct_option_id": correct_idx,
        "is_anonymous": is_anonymous,
    }
    if open_period:
        base_data["open_period"] = open_period
    if reply_to_message_id:
        base_data["reply_to_message_id"] = reply_to_message_id
    if message_thread_id:
        base_data["message_thread_id"] = message_thread_id

    has_any_image = bool(q_img_url or has_opt_image or exp_img_url)

    if has_any_image:
        media_data = dict(base_data)
        media_data["question"] = (q_clean or question)[:300]
        media_data["options"] = api_options
        media_data["explanation"] = (exp_clean or explanation)[:199]
        if q_img_url:
            media_data["media"] = {"type": "photo", "media": q_img_url}
        if exp_img_url:
            media_data["explanation_media"] = {"type": "photo", "media": exp_img_url}
        result = await tg_post("sendPoll", media_data)
        if result.get("ok"):
            return result
        logger.warning(f"[send_poll] Media poll failed, falling back to text-only: {result.get('description')}")

    # Fallback: প্লেইন টেক্সট poll (image ছাড়া) — media schema fail করলে বা কোনো image না থাকলে
    plain_data = dict(base_data)
    plain_data["question"] = (q_clean or question)[:300]
    plain_data["options"] = options_list
    plain_data["explanation"] = (exp_clean or explanation)[:199]
    result = await tg_post("sendPoll", plain_data)
    if (not result.get("ok") and reply_to_message_id
            and "message to be replied not found" in str(result.get("description") or "").lower()):
        plain_data.pop("reply_to_message_id", None)
        result = await tg_post("sendPoll", plain_data)
    return result

_OWNER_JOB_MSG = {}  # job_key -> {"msg_id": int, "lines": [str]}

async def notify_owner(text: str, job_key: str = None):
    """job_key: pass the same key for every alert belonging to one logical
    job (e.g. one /csv run) — instead of each call sending a brand new
    message, they all edit a single rolling message, appending a new line
    per step. Without job_key, behaves exactly as before (one-off message)."""
    if not OWNER_ID:
        return
    # BUGFIX (2026-12-07): callers often embed raw exception text here, which
    # can itself contain a raw HTML error page (e.g. a Cloudflare 503 page
    # body: "<!DOCTYPE html>...") when the failure being reported was a
    # non-JSON proxy response. Since this message is sent with parse_mode
    # HTML, an unescaped "<!doctype" (or any stray tag) makes Telegram's own
    # HTML parser reject the alert itself ("can't parse entities"), silently
    # swallowing the very error we were trying to report. Escape first.
    text = html.escape(text)
    if not job_key:
        await send_msg(OWNER_ID, f"🔔 <b>ATLAS BOT Alert</b>\n\n{text}")
        return

    state = _OWNER_JOB_MSG.get(job_key)
    if state is None:
        r = await send_msg(OWNER_ID, f"🔔 <b>ATLAS BOT Alert</b>\n\n{text}")
        msg_id = r.get("result", {}).get("message_id") if r.get("ok") else None
        _OWNER_JOB_MSG[job_key] = {"msg_id": msg_id, "lines": [text]}
        return

    state["lines"].append(text)
    body = "\n\n".join(state["lines"])[-3800:]  # stay under Telegram's 4096-char cap
    if state["msg_id"]:
        r = await edit_msg(OWNER_ID, state["msg_id"], f"🔔 <b>ATLAS BOT Alert</b>\n\n{body}")
        if not r.get("ok"):
            # message may have been deleted/too old to edit — fall back to a fresh one
            r2 = await send_msg(OWNER_ID, f"🔔 <b>ATLAS BOT Alert</b>\n\n{body}")
            state["msg_id"] = r2.get("result", {}).get("message_id") if r2.get("ok") else None
    else:
        r = await send_msg(OWNER_ID, f"🔔 <b>ATLAS BOT Alert</b>\n\n{body}")
        state["msg_id"] = r.get("result", {}).get("message_id") if r.get("ok") else None

def clear_owner_job(job_key: str):
    """Call once a job is fully done (success or fail) so the next run
    starts a fresh rolling message instead of appending to a stale one."""
    _OWNER_JOB_MSG.pop(job_key, None)

async def notify_owner_edit(text: str, msg_id_box: dict):
    """Single-message progress notifier — edits the same owner message
    throughout a job instead of sending a new message per stage, so the
    owner's chat doesn't get flooded with one line per step."""
    if not OWNER_ID:
        return
    full = f"🔔 <b>ATLAS BOT Alert</b>\n\n{text}"
    mid = msg_id_box.get("id")
    if mid:
        r = await edit_msg(OWNER_ID, mid, full)
        if r and r.get("ok"):
            return
    r = await send_msg(OWNER_ID, full)
    new_id = r.get("result", {}).get("message_id")
    if new_id:
        msg_id_box["id"] = new_id

# ============================================================
# PYROGRAM CLIENT (large file download, >20MB, Bot API getFile bypass)
# ============================================================
TELEGRAM_API_ID = os.getenv("TELEGRAM_API_ID") or os.getenv("API_ID")
TELEGRAM_API_HASH = os.getenv("TELEGRAM_API_HASH") or os.getenv("API_HASH")
_pyro_client = None

_shared_http_client = None

async def _get_shared_http_client():
    global _shared_http_client
    if _shared_http_client is None:
        # keepalive_expiry বাড়িয়ে দিলাম (httpx default মাত্র 5s) — কম গ্যাপে
        # commands এলে পুরনো connection বেশি সময় বেঁচে থাকবে, তাই "প্রথমবার
        # stale connection-এ fail করে retry লাগে, দ্বিতীয়বার fast" — এই
        # pattern-টাই কম ঘটবে (retry logic এখনও fallback হিসেবে থাকছে)।
        # max_keepalive_connections বাড়ানো হলো 20→100 এবং max_connections
        # যোগ করা হলো — বেশি concurrent user (burst traffic) একসাথে D1/TG
        # proxy call করলে আগে অল্প pool-এ queue/delay হতো, এখন বেশি
        # concurrent in-flight request handle করতে পারবে।
        limits = httpx.Limits(max_keepalive_connections=100, max_connections=200, keepalive_expiry=60.0)
        _shared_http_client = httpx.AsyncClient(timeout=300, limits=limits)
    return _shared_http_client

_pyro_flood_wait_until = 0.0  # unix timestamp; skip start() attempts until this passes

async def _load_pyro_flood_wait_from_d1():
    """Rehydrate the flood-wait cooldown from D1 at startup -- without this,
    a process restart happening DURING an active flood-wait window forgets
    the cooldown entirely (RAM-only state wiped), so the very next
    large-file request immediately retries start() -> another
    auth.ImportBotAuthorization call while still flood-limited, which can
    extend/refresh the wait instead of letting it expire. Best-effort: any
    D1 error just leaves the cooldown at 0 (no worse than before this existed)."""
    global _pyro_flood_wait_until
    try:
        val = await d1_get("pyro_flood_wait_until")
        if isinstance(val, dict):
            ts = val.get("until")
        else:
            ts = val
        if isinstance(ts, (int, float)) and ts > time.time():
            _pyro_flood_wait_until = float(ts)
            logger.warning(f"[pyrogram] Restored active FLOOD_WAIT cooldown from D1, {ts - time.time():.0f}s remaining")
    except Exception as e:
        logger.warning(f"[pyrogram] flood-wait D1 restore failed (starting with no cooldown): {e}")

async def _get_pyro_client():
    global _pyro_client, _pyro_flood_wait_until
    if _pyro_client is None and TELEGRAM_API_ID and TELEGRAM_API_HASH:
        # If we're inside a known FLOOD_WAIT window, don't even attempt
        # start() -- every failed auth.ImportBotAuthorization call while
        # flood-waited can extend/refresh the wait, so retrying blindly on
        # every large-file download makes the situation worse, not better.
        if time.time() < _pyro_flood_wait_until:
            return None
        from pyrogram import Client
        client = Client(
            "atlas_pyrogram", api_id=int(TELEGRAM_API_ID),
            api_hash=TELEGRAM_API_HASH, bot_token=BOT_TOKEN, no_updates=True,
            in_memory=True, max_concurrent_transmissions=8,
        )
        try:
            await client.start()
        except Exception as e:
            # Don't cache a client whose start() failed (e.g. FLOOD_WAIT on
            # auth.ImportBotAuthorization) — leaving _pyro_client set to a
            # never-started client here permanently breaks every future
            # private-invite-link resolve/large-file download until restart.
            # Keep it None so the NEXT call retries start() fresh.
            err_str = str(e)
            wait_match = re.search(r"wait of (\d+) seconds", err_str, re.I) or re.search(r"FLOOD_WAIT_(\d+)", err_str)
            if wait_match or "FLOOD_WAIT" in err_str.upper():
                wait_s = int(wait_match.group(1)) if wait_match else 60
                # Add a safety cushion so we don't re-hit right at expiry
                # and get flood-waited again.
                _pyro_flood_wait_until = time.time() + wait_s + 10
                logger.warning(f"[pyrogram] FLOOD_WAIT — pausing all pyrogram start() attempts for {wait_s+10}s (falls back to Bot API getFile meanwhile): {e}")
                # Persist so a restart mid-cooldown doesn't forget this and
                # immediately re-trigger another flood-wait extension.
                try:
                    await d1_set("pyro_flood_wait_until", {"until": _pyro_flood_wait_until}, ttl=wait_s + 60)
                except Exception:
                    pass
            else:
                # Generic/transient failure (e.g. Telegram-side 500
                # RPC_CALL_FAIL on auth.ImportBotAuthorization during an
                # outage). Not a FLOOD_WAIT, but retrying start() on every
                # single incoming call during an outage just hammers
                # Telegram with more auth.ImportBotAuthorization calls and
                # can itself trigger a real FLOOD_WAIT. Apply a short
                # cooldown (much shorter than FLOOD_WAIT) so we back off
                # and let Bot API getFile carry the load meanwhile, then
                # retry on its own next time.
                _pyro_flood_wait_until = time.time() + 30
                logger.warning(f"[pyrogram] start() failed, backing off 30s before retrying (falls back to Bot API getFile meanwhile): {e}")
            return None
        _pyro_client = client
    return _pyro_client

def _is_dl_cancel(e: BaseException) -> bool:
    """True if e is app.py's _DownloadCancelled (raised from the Cancel-button
    progress wrapper) OR core.py's own _DownloadCancelled below (raised
    directly inside _pyro_parallel_download's _fetch() tasks, bypassing
    progress_cb). core.py can't import app.py's class (circular), so match
    by name -- same name on both sides means one check covers both origins.
    Every progress_cb try/except in the download paths below MUST re-raise
    this, otherwise the Cancel button only deletes the message while the
    transfer keeps running (the original batch 1-3 behaviour)."""
    return type(e).__name__ == "_DownloadCancelled"


class _DownloadCancelled(Exception):
    """core.py's own copy of app.py's sentinel (see _is_dl_cancel) -- used
    by _pyro_parallel_download to make a not-yet-dispatched chunk fetch
    bail out immediately on cancel instead of issuing one more MTProto
    round-trip first."""
    pass


async def _pyro_parallel_download(client, media, file_size: int, progress_cb=None, concurrency: int = 12) -> bytes:
    """Download one Telegram file with `concurrency` upload.GetFile requests
    in flight at once over a SINGLE media session.

    Why: pyrogram's stock get_file()/download_media() fetches 1MiB chunks
    strictly one-after-another, so throughput = 1MiB / round-trip-latency
    (~0.6 MB/s from HF to DC5 in production logs: 192.8MB took ~334s).
    max_concurrent_transmissions only parallelises DIFFERENT files, never
    chunks of one file. Pipelining the GetFile calls over the same session is
    allowed by MTProto and typically gives several x the speed.
    Raises on any failure so the caller can fall back to download_media()."""
    from pyrogram import raw
    from pyrogram.file_id import FileId, FileType
    from pyrogram.session import Session
    from pyrogram.session.auth import Auth

    fid = FileId.decode(media.file_id)
    if fid.file_type == FileType.PHOTO:
        location = raw.types.InputPhotoFileLocation(
            id=fid.media_id, access_hash=fid.access_hash,
            file_reference=fid.file_reference, thumb_size=fid.thumbnail_size)
    else:
        location = raw.types.InputDocumentFileLocation(
            id=fid.media_id, access_hash=fid.access_hash,
            file_reference=fid.file_reference, thumb_size=fid.thumbnail_size)

    chunk = 1024 * 1024
    n_chunks = (file_size + chunk - 1) // chunk
    dc_id = fid.dc_id
    own_dc = await client.storage.dc_id()
    test_mode = await client.storage.test_mode()
    session = Session(
        client, dc_id,
        await Auth(client, dc_id, test_mode).create() if dc_id != own_dc else await client.storage.auth_key(),
        test_mode, is_media=True)
    buf = bytearray(file_size)
    done_bytes = 0
    t0 = time.time()
    try:
        await session.start()
        if dc_id != own_dc:
            exported = await client.invoke(raw.functions.auth.ExportAuthorization(dc_id=dc_id))
            await session.invoke(raw.functions.auth.ImportAuthorization(id=exported.id, bytes=exported.bytes))

        sem = asyncio.Semaphore(max(1, concurrency))
        # Cancel can land while several _fetch() tasks are already blocked
        # inside session.invoke() (an MTProto round-trip) -- asyncio's own
        # task.cancel() only delivers CancelledError at the NEXT await point
        # inside that coroutine, so a task parked on invoke() can't react
        # until that network call itself returns, letting it run to
        # completion in the background even after the Cancel button has
        # already deleted the progress message. A shared flag, checked
        # BEFORE every invoke() (not just after), makes a not-yet-started
        # _fetch() bail out immediately instead of issuing one more network
        # call; combined with gather's own cancel-propagation below this
        # bounds the "still running after Cancel" window to the handful of
        # requests that were already in flight the instant Cancel was
        # pressed, instead of every remaining chunk in the file.
        _cancelled_evt = asyncio.Event()

        async def _fetch(i: int):
            nonlocal done_bytes
            async with sem:
                if _cancelled_evt.is_set():
                    raise _DownloadCancelled()
                r = await session.invoke(
                    raw.functions.upload.GetFile(location=location, offset=i * chunk, limit=chunk),
                    sleep_threshold=30)
                if not isinstance(r, raw.types.upload.File):
                    raise Exception("unexpected GetFile result (CDN redirect) -- falling back")
                b = r.bytes
                buf[i * chunk: i * chunk + len(b)] = b
                done_bytes += len(b)
                if progress_cb:
                    try:
                        await progress_cb(min(done_bytes, file_size), file_size)
                    except Exception as _pe:
                        if _is_dl_cancel(_pe):
                            _cancelled_evt.set()  # tell not-yet-started _fetch() tasks to stop queuing more invokes
                        raise

        tasks = [asyncio.create_task(_fetch(i)) for i in range(n_chunks)]
        try:
            await asyncio.gather(*tasks)
        except BaseException:
            _cancelled_evt.set()
            for t in tasks:
                t.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            raise
    finally:
        try:
            await session.stop()
        except Exception:
            pass
    if done_bytes < file_size:
        raise Exception(f"parallel download incomplete: {done_bytes}/{file_size}")
    logger.info(f"[pyrogram] parallel download done: {file_size/1048576:.1f}MB in {time.time()-t0:.1f}s "
                f"({file_size/1048576/max(time.time()-t0,0.01):.2f} MB/s, {concurrency}x)")
    return bytes(buf)


async def download_large_file_pyrogram(chat_id: int, message_id: int, progress_cb=None) -> Optional[bytes]:
    try:
        client = await _get_pyro_client()
        if not client:
            if not (TELEGRAM_API_ID and TELEGRAM_API_HASH):
                logger.error("[pyrogram] TELEGRAM_API_ID/HASH not set, cannot download large file")
            elif time.time() < _pyro_flood_wait_until:
                logger.warning(f"[pyrogram] still inside FLOOD_WAIT cooldown ({_pyro_flood_wait_until - time.time():.0f}s remaining), cannot download large file")
            else:
                logger.error("[pyrogram] client unavailable (start() failed), cannot download large file")
            return None
        msg = await client.get_messages(chat_id, message_id)
        if not msg or not (msg.document or msg.video or msg.audio):
            return None

        # FIX 2026-11-02: in_memory=True buffers the ENTIRE file as raw bytes
        # inside pyrogram before this function even sees it -- on a 512MB
        # Render instance, a 20-40MB PDF download alone can be the spike that
        # pushes RSS straight past RAMGuard's hard cap (crash reports: "PDF
        # downloads, then crashes", right at this step). Mirror
        # download_large_file_to_disk's size check: stream anything above a
        # small RAM-safe threshold to a temp file instead, then read it back
        # -- peak RSS during download stays bounded regardless of file size.
        expected_sz = getattr(msg.document, "file_size", None) or getattr(msg.video, "file_size", None) \
            or getattr(msg.audio, "file_size", None) or 0
        _RAM_SAFE_INMEM_BYTES = 15 * 1024 * 1024  # 15MB
        if IS_RENDER and expected_sz and expected_sz > _RAM_SAFE_INMEM_BYTES:
            import tempfile
            tmp_path = os.path.join(tempfile.gettempdir(), f"pyro_dl_{message_id}_{int(time.time()*1000)}.bin")
            try:
                disk_path = await download_large_file_to_disk(chat_id, message_id, tmp_path, progress_cb=progress_cb)
                if disk_path is None:
                    return None
                with open(disk_path, "rb") as f:
                    data = f.read()
            finally:
                try:
                    os.remove(tmp_path)
                except Exception:
                    pass
            if not data:
                return None
            return data

        # BUG FIX (2026-11-18): pyrogram's OWN get_file() generator
        # (which download_media() drives under the hood) wraps the whole
        # chunk loop in "except Exception as e: log.exception(e)" and does
        # NOT re-raise -- only pyrogram.StopTransmission is explicitly
        # re-raised. So raising our _DownloadCancelled from inside the
        # progress callback got silently swallowed by pyrogram itself: it
        # just logged a traceback and ended the generator as if the
        # transfer had simply stopped, returning a truncated/incomplete
        # file -- which then looked like an ordinary download failure and
        # triggered the normal fallback path, so the "cancelled" download
        # actually RESTARTED from scratch instead of stopping. Raising
        # pyrogram.StopTransmission instead (the one exception pyrogram's
        # own code is guaranteed to propagate) and converting it back to
        # _DownloadCancelled right after the download_media() call below
        # keeps every existing _is_dl_cancel() check downstream working
        # unchanged.
        import pyrogram as _pyro_mod

        # Two SEPARATE progress wrappers -- _pyro_parallel_download uses
        # raw session.invoke() directly (not pyrogram's get_file()), so it
        # correctly propagates our own _DownloadCancelled and must keep
        # getting that. download_media() drives pyrogram's get_file(),
        # which swallows every exception except pyrogram.StopTransmission
        # (see big comment above the class only -- kept short here), so
        # ITS callback must raise StopTransmission instead.
        _progress_fn_parallel = None
        _progress_fn_media = None
        if progress_cb:
            async def _progress_fn_parallel(current, total):
                try:
                    res = progress_cb(current, total)
                    if asyncio.iscoroutine(res):
                        await res
                except Exception as _pe:
                    if _is_dl_cancel(_pe):
                        raise
                    pass

            async def _progress_fn_media(current, total):
                try:
                    res = progress_cb(current, total)
                    if asyncio.iscoroutine(res):
                        await res
                except Exception as _pe:
                    if _is_dl_cancel(_pe):
                        raise _pyro_mod.StopTransmission()  # the only exception get_file() actually re-raises
                    pass

        # Fast path: pipelined parallel GetFile (see _pyro_parallel_download).
        # Any non-cancel failure falls through to the stock sequential path.
        _media = msg.document or msg.video or msg.audio
        if expected_sz and expected_sz >= 3 * 1024 * 1024:
            try:
                return await _pyro_parallel_download(client, _media, expected_sz, progress_cb=_progress_fn_parallel)
            except Exception as _pde:
                if _is_dl_cancel(_pde):
                    raise
                logger.warning(f"[pyrogram] parallel download failed ({type(_pde).__name__}: {_pde}), falling back to sequential download_media")

        try:
            file_bytes = await client.download_media(msg, in_memory=True, progress=_progress_fn_media)
        except _pyro_mod.StopTransmission:
            raise _DownloadCancelled()
        if file_bytes is None:
            return None
        data = file_bytes.getvalue() if hasattr(file_bytes, "getvalue") else file_bytes
        # BUG FIX: validate against Telegram's reported file size. A dropped
        # MTProto connection mid-download previously returned a silently
        # truncated buffer as if it were the complete file -- the caller
        # cached and rasterized it, and poppler failed deep into the PDF
        # with "Document stream is empty" (looked like PDF corruption, was
        # actually an incomplete download). Reject short reads so the
        # caller's retry path runs instead of caching bad bytes.
        expected = getattr(msg.document, "file_size", None) or getattr(msg.video, "file_size", None) \
            or getattr(msg.audio, "file_size", None)
        if expected and len(data) < expected:
            logger.error(f"[pyrogram] Incomplete download: got {len(data)} of {expected} bytes")
            return None
        if not data:
            return None
        return data
    except Exception as e:
        if _is_dl_cancel(e):
            raise
        logger.error(f"[pyrogram] download error: {e}")
        # Underlying MTProto TCP socket died (e.g. "socket.send() raised
        # exception" / "Connection lost") -- the cached _pyro_client keeps
        # this dead connection forever since nothing else resets it, so
        # every future large-file download keeps retrying on the same
        # broken socket until Bot API getFile (20MB cap) is hit instead.
        # Detect connection-level failures and drop the cached client so
        # the NEXT call builds+starts a fresh one.
        err_str = str(e).lower()
        if any(s in err_str for s in ("connection lost", "socket.send", "not connected",
                                       "connection is closed", "transport is closed")):
            global _pyro_client
            try:
                await client.stop()
            except Exception:
                pass
            _pyro_client = None
            logger.warning("[pyrogram] dropped dead client after connection error, will reconnect next call")
        return None

async def download_large_file_to_disk(chat_id: int, message_id: int, dest_path: str, progress_cb=None) -> Optional[str]:
    """Like download_large_file_pyrogram, but streams straight to dest_path
    on disk instead of buffering the whole file in memory. For large files
    (e.g. 100MB+ scanned PDFs) on small-RAM hosts (Render free 512MB), the
    in_memory=True path alone can push RSS past the physical limit before
    any PDF processing even starts. Returns dest_path on success, None on
    failure (caller should fall back to the in-memory path for non-PDF or
    smaller-file call sites)."""
    try:
        client = await _get_pyro_client()
        if not client:
            return None
        msg = await client.get_messages(chat_id, message_id)
        if not msg or not (msg.document or msg.video or msg.audio):
            return None

        # BUG FIX (2026-11-18): download_media() drives pyrogram's own
        # get_file() generator, which wraps its whole chunk loop in
        # "except Exception: log.exception(e)" and does NOT re-raise --
        # only pyrogram.StopTransmission is. Raising our _DownloadCancelled
        # here got silently swallowed inside pyrogram itself (just logged,
        # generator ends as if the transfer merely stopped), returning a
        # truncated file that looked like an ordinary incomplete-download
        # failure -- which triggered the normal fallback-to-in-memory path,
        # so a cancelled download actually RESTARTED instead of stopping
        # (exactly what the 2026-11-18 bug report showed). Raising
        # pyrogram.StopTransmission instead and converting it back right
        # after the call keeps every _is_dl_cancel() check downstream
        # working unchanged.
        import pyrogram as _pyro_mod
        _progress_fn = None
        if progress_cb:
            async def _progress_fn(current, total):
                try:
                    res = progress_cb(current, total)
                    if asyncio.iscoroutine(res):
                        await res
                except Exception as _pe:
                    if _is_dl_cancel(_pe):
                        raise _pyro_mod.StopTransmission()
                    pass

        try:
            result = await client.download_media(msg, file_name=dest_path, progress=_progress_fn)
        except _pyro_mod.StopTransmission:
            raise _DownloadCancelled()
        if not result or not os.path.exists(result):
            return None
        expected = getattr(msg.document, "file_size", None) or getattr(msg.video, "file_size", None) \
            or getattr(msg.audio, "file_size", None)
        actual = os.path.getsize(result)
        if expected and actual < expected:
            logger.error(f"[pyrogram] Incomplete disk download: got {actual} of {expected} bytes")
            try:
                os.remove(result)
            except Exception:
                pass
            return None
        return result
    except Exception as e:
        if _is_dl_cancel(e):
            raise
        logger.error(f"[pyrogram] disk download error: {e}")
        err_str = str(e).lower()
        if any(s in err_str for s in ("connection lost", "socket.send", "not connected",
                                       "connection is closed", "transport is closed")):
            global _pyro_client
            try:
                await client.stop()
            except Exception:
                pass
            _pyro_client = None
            logger.warning("[pyrogram] dropped dead client after connection error, will reconnect next call")
        return None


async def resolve_private_invite_link(invite_link: str) -> dict:
    """
    Private invite link (t.me/+xxx বা t.me/joinchat/xxx) থেকে chat ID resolve করে।
    TELEGRAM_API_ID/HASH configured থাকলে Pyrogram দিয়ে join try করে, না থাকলে error।
    Returns: {"ok": True, "id":..., "title":..., "type":...} অথবা {"ok": False, "error": "..."}
    """
    client = await _get_pyro_client()
    if not client:
        return {"ok": False, "error": "TELEGRAM_API_ID/TELEGRAM_API_HASH সেট করা নাই, অথবা Telegram সাময়িকভাবে rate-limit করেছে (কিছুক্ষণ পর আবার চেষ্টা করো)।"}
    try:
        chat = await client.join_chat(invite_link)
        return {
            "ok": True,
            "id": chat.id,
            "title": getattr(chat, "title", "") or getattr(chat, "first_name", ""),
            "type": str(getattr(chat, "type", "")).split(".")[-1].lower(),
            "username": getattr(chat, "username", None),
        }
    except Exception as e:
        err = str(e)
        # ইতিমধ্যে join করা থাকলে join_chat error দেয়, কিন্তু chat resolve করা যায়
        if "USER_ALREADY_PARTICIPANT" in err or "already" in err.lower():
            try:
                chat = await client.get_chat(invite_link)
                return {
                    "ok": True,
                    "id": chat.id,
                    "title": getattr(chat, "title", "") or getattr(chat, "first_name", ""),
                    "type": str(getattr(chat, "type", "")).split(".")[-1].lower(),
                    "username": getattr(chat, "username", None),
                }
            except Exception as e2:
                return {"ok": False, "error": str(e2)}
        return {"ok": False, "error": err}

# ============================================================
# DOWNLOAD FILE VIA CF PROXY
# ============================================================
async def download_tg_file(file_id: str, progress_cb=None,
                           chat_id: int = None, message_id: int = None) -> bytes:
    # Pyrogram is now the DEFAULT download path (not just a >20MB fallback) --
    # it has no Bot API 20MB ceiling and is a single consistent code path for
    # every file size. Falls back to Bot API getFile if pyrogram isn't
    # configured (no TELEGRAM_API_ID/HASH) or the call itself fails.
    if chat_id is None or message_id is None:
        # Call site didn't pass them (older call sites, or file_id-only
        # commands) -- recover from the D1-persisted doc_file_cache instead
        # of falling straight to Bot API getFile, which fails outright on
        # files >20MB. This is what makes ALL download_tg_file call sites
        # >20MB-capable, not just the ones manually updated to pass them.
        cached = await doc_file_cache_lookup(file_id)
        if cached and cached[0] and cached[1]:
            chat_id, message_id = cached
    if chat_id is not None and message_id is not None:
        big = await download_large_file_pyrogram(chat_id, message_id, progress_cb=progress_cb)
        if big is None:
            # One retry on a fresh attempt before giving up on pyrogram --
            # covers the transient dropped-connection case instead of
            # immediately falling to Bot API (which has a 20MB ceiling and
            # will just fail outright on large PDFs anyway).
            await asyncio.sleep(1.5)
            big = await download_large_file_pyrogram(chat_id, message_id, progress_cb=progress_cb)
        if big is not None:
            return big
        logger.warning("[download_tg_file] pyrogram unavailable/failed, falling back to Bot API getFile")

    if progress_cb:
        try:
            res = progress_cb(0, 0)  # signal: getFile lookup in progress, size unknown yet
            if asyncio.iscoroutine(res):
                await res
        except Exception:
            pass

    file_res = await tg_post("getFile", {"file_id": file_id})
    if not file_res.get("ok"):
        desc = file_res.get("description")
        if not desc:
            raise Exception(
                "getFile failed: file likely exceeds Telegram Bot API's 20MB download "
                "limit (large multi-page PDFs often do), and pyrogram fallback also "
                "failed — check TELEGRAM_API_ID/TELEGRAM_API_HASH env vars."
            )
        raise Exception(f"getFile failed: {desc}")
    file_path = file_res["result"]["file_path"]
    total_size = file_res["result"].get("file_size", 0)

    async def _stream_download(url: str) -> bytes:
        # In-memory buffer — ছোট/মাঝারি ফাইলে (bot download সাধারণত <50MB)
        # disk write/read এর extra I/O latency বাদ দিলে ভালো speed পাওয়া যায়।
        # 10s explicit timeout — আগে shared client-এর 300s default inherit
        # হতো, তাই CF Worker/Telegram ওপাশে hang করলে "0%-এ আটকে থাকা" screen
        # কয়েক মিনিট পর্যন্ত silently চলতে পারতো কোনো error/fallback ছাড়াই।
        # CSV ছোট ফাইল, 10s এর বেশি লাগলে সেটা আসলেই একটা failure — দ্রুত
        # fail করে caller-কে জানানো ভালো, চুপচাপ hang হওয়ার চেয়ে।
        downloaded = 0
        buf = io.BytesIO()
        client = await _get_shared_http_client()
        async with client.stream("GET", url, timeout=30) as r:
            if r.status_code != 200:
                raise Exception(f"HTTP {r.status_code}")
            async for chunk in r.aiter_bytes(chunk_size=1048576):  # 1MB chunks
                buf.write(chunk)
                downloaded += len(chunk)
                if progress_cb:
                    try:
                        res = progress_cb(downloaded, total_size)
                        if asyncio.iscoroutine(res):
                            await res
                    except Exception as _pe:
                        if _is_dl_cancel(_pe):
                            raise
                        pass
        data = buf.getvalue()
        # BUG FIX: a stream that ends early (connection drop, silent
        # throttle-cutoff, proxy hiccup) previously returned here as if it
        # were a complete, valid file. Callers (esp. PDF conversion) then
        # cached and rasterized a truncated file, which poppler reports as
        # "Document stream is empty" / "Unable to get page count" -- looking
        # like a PDF-corruption bug when the real cause is an incomplete
        # download. Validate against Telegram's reported total_size (when
        # known) and reject short reads so the caller's retry/fallback path
        # runs on a fresh attempt instead of caching bad bytes.
        if total_size and len(data) < total_size:
            raise Exception(
                f"Incomplete download: got {len(data)} of {total_size} bytes"
            )
        if not data:
            raise Exception("Empty download (0 bytes)")
        return data

    # HF-এ (_tg_mode == "cf-proxy") direct Telegram network-level blocked —
    # আগে এখানে সবসময় প্রথমে direct try করা হতো, shared client-এর 300s
    # default timeout-এর কারণে সেই attempt fail/hang হতে অনেক সময় লাগতে
    # পারতো প্রতিটা /csv-তে, তারপর CF proxy fallback চলতো। এখন platform
    # অনুযায়ী সরাসরি সঠিক path-এ যাওয়া হচ্ছে — HF হলে CF proxy দিয়েই শুরু,
    # Render/direct মোডে direct API দিয়েই শুরু (যেখানে সেটা আসলে কাজ করে)।
    async def _stream_with_retry(url: str, attempts: int = 3) -> bytes:
        # Truncated/incomplete streams are transient (network blip, proxy
        # cutoff) -- retry a couple times before giving up, instead of
        # handing a partial file straight to the caller.
        last_err = None
        for i in range(attempts):
            try:
                return await _stream_download(url)
            except Exception as e:
                if _is_dl_cancel(e):
                    raise
                last_err = e
                logger.warning(f"[Download] stream attempt {i+1}/{attempts} failed: {e}")
                if i < attempts - 1:
                    await asyncio.sleep(1 + i)
        raise last_err

    if _tg_mode == "cf-proxy":
        return await _stream_with_retry(f"{CF_WORKER_URL}/tg-file?path={file_path}")
    try:
        return await _stream_with_retry(f"https://api.telegram.org/file/bot{BOT_TOKEN}/{file_path}")
    except Exception as e:
        if _is_dl_cancel(e):
            raise
        logger.warning(f"[Download] Direct Telegram failed, trying CF proxy: {e}")
    return await _stream_with_retry(f"{CF_WORKER_URL}/tg-file?path={file_path}")

# ============================================================
# SUPABASE HELPERS (shared)
# ============================================================
_D1_TABLES_ENSURED = set()

async def _ensure_d1_table(name: str, create_sql: str):
    if name in _D1_TABLES_ENSURED:
        return
    try:
        await d1_run(create_sql)
        _D1_TABLES_ENSURED.add(name)
    except Exception as e:
        logger.warning(f"[D1] ensure {name} table warn: {e}")


# ============================================================
# DOCUMENT FILE_ID -> (chat_id, message_id) CACHE (D1-persisted)
# Restart-survives, so download_tg_file can recover chat_id/message_id for
# pyrogram (needed for files >20MB, past the Bot API getFile ceiling) even
# at call sites that only ever had the bare file_id on hand. Metadata only
# -- actual file bytes are never cached here (D1 rows/Worker body size make
# that impractical for large PDFs); every download still re-fetches bytes
# from Telegram, this cache only avoids losing the chat_id/message_id
# needed to know HOW to fetch them.
# ============================================================
async def _ensure_doc_file_cache_table():
    await _ensure_d1_table("doc_file_cache",
        "CREATE TABLE IF NOT EXISTS doc_file_cache (file_id TEXT PRIMARY KEY, "
        "chat_id INTEGER, message_id INTEGER, file_name TEXT, file_size INTEGER, cached_at INTEGER)")

async def doc_file_cache_lookup(file_id: str) -> Optional[tuple]:
    """Returns (chat_id, message_id) if this file_id was seen before, else None."""
    try:
        await _ensure_doc_file_cache_table()
        rows = await d1_select("SELECT chat_id, message_id FROM doc_file_cache WHERE file_id = ?", [file_id])
        if rows:
            return rows[0].get("chat_id"), rows[0].get("message_id")
    except Exception as e:
        logger.warning(f"[DocCache] lookup warn: {e}")
    return None

# ============================================================
# GEMINI DAILY-EXHAUSTED KEY PERSISTENCE
# Previously this state lived only in an in-memory dict inside
# pdf_handler.py, so a bot restart (which happens routinely on the free
# hosting tier) silently wiped it -- /keys would then show every key as
# "healthy" even though Google's actual daily quota for those keys was
# still exhausted, until the bot re-discovered that the hard way via a
# fresh 429 on each one. Persisting to D1 means /keys reflects reality
# across restarts, and a restart no longer burns wasted 429 round-trips
# re-learning what was already known before the restart.
# ============================================================
async def _ensure_gemini_exhausted_table():
    await _ensure_d1_table("gemini_exhausted_keys",
        "CREATE TABLE IF NOT EXISTS gemini_exhausted_keys ("
        "key_hash TEXT PRIMARY KEY, exhausted_day TEXT, updated_at INTEGER)")

async def db_mark_gemini_key_exhausted(key_hash: str, day_str: str):
    try:
        await _ensure_gemini_exhausted_table()
        await d1_run(
            "INSERT INTO gemini_exhausted_keys (key_hash, exhausted_day, updated_at) VALUES (?1,?2,?3) "
            "ON CONFLICT(key_hash) DO UPDATE SET exhausted_day=excluded.exhausted_day, updated_at=excluded.updated_at",
            [key_hash, day_str, int(time.time())]
        )
    except Exception as e:
        logger.warning(f"[D1] mark_gemini_key_exhausted warn (non-fatal): {e}")

async def db_mark_gemini_key_healthy(key_hash: str):
    try:
        await _ensure_gemini_exhausted_table()
        await d1_run("DELETE FROM gemini_exhausted_keys WHERE key_hash=?1", [key_hash])
    except Exception as e:
        logger.warning(f"[D1] mark_gemini_key_healthy warn (non-fatal): {e}")

async def db_load_gemini_exhausted_keys() -> dict:
    """Returns {key_hash: exhausted_day} for all keys currently marked
    exhausted in D1 -- called once at startup to rehydrate pdf_handler.py's
    in-memory cache so a restart doesn't lose this state."""
    try:
        await _ensure_gemini_exhausted_table()
        rows = await d1_select("SELECT key_hash, exhausted_day FROM gemini_exhausted_keys")
        return {r["key_hash"]: r["exhausted_day"] for r in rows}
    except Exception as e:
        logger.warning(f"[D1] load_gemini_exhausted_keys warn (non-fatal): {e}")
        return {}


# ============================================================
# API KEY WARM-UP / FIRST-SEEN PERSISTENCE
# Google's abuse detection flags brand-new keys that jump straight to full
# concurrent load ("burst from a key with zero history" is itself a signal
# per the mass-ban incident). Bot now records the very first time it ever
# saw a given key (across ANY provider -- Gemini, Groq, etc) and gradually
# ramps that key's allowed concurrency/rate over the following days instead
# of dropping it straight into the normal rotation. Must be D1-persisted --
# /tmp and in-memory dicts are wiped on every restart (routine on free-tier
# hosting), which would silently reset every key back to warm-up = wasted
# throttling on keys that had already earned full trust.
# ============================================================
async def _ensure_key_first_seen_table():
    await _ensure_d1_table("key_first_seen",
        "CREATE TABLE IF NOT EXISTS key_first_seen ("
        "key_hash TEXT PRIMARY KEY, provider TEXT, first_seen_at INTEGER)")

async def db_record_key_first_seen(key_hash: str, provider: str):
    """INSERT-only (no update) -- first_seen_at must never move forward,
    or a key's warm-up window would silently reset on every restart."""
    try:
        await _ensure_key_first_seen_table()
        await d1_run(
            "INSERT INTO key_first_seen (key_hash, provider, first_seen_at) VALUES (?1,?2,?3) "
            "ON CONFLICT(key_hash) DO NOTHING",
            [key_hash, provider, int(time.time())]
        )
    except Exception as e:
        logger.warning(f"[D1] record_key_first_seen warn (non-fatal): {e}")

async def db_load_key_first_seen() -> dict:
    """Returns {key_hash: first_seen_at (unix ts)} for every key ever seen,
    across all providers -- called once at startup to rehydrate the
    in-memory warm-up map."""
    try:
        await _ensure_key_first_seen_table()
        rows = await d1_select("SELECT key_hash, first_seen_at FROM key_first_seen")
        return {r["key_hash"]: r["first_seen_at"] for r in rows}
    except Exception as e:
        logger.warning(f"[D1] load_key_first_seen warn (non-fatal): {e}")
        return {}


# ============================================================
# GEMINI PERMANENT-BAN PERSISTENCE
# mark_banned() previously wrote only to /tmp/atlas_banned_gemini_*.json,
# which is wiped on every restart (routine on free-tier hosting). A
# restart would silently un-ban a permanently-suspended/invalid key, so
# the bot would immediately retry it -- wasted round-trips at best, and
# repeat traffic hitting an already-flagged Google account at worst
# (exactly the kind of signal the rest of this safety layer exists to
# avoid). D1-persisting means a ban survives restarts just like
# first-seen/exhausted-key state already does.
# ============================================================
async def _ensure_gemini_banned_table():
    await _ensure_d1_table("gemini_banned_keys",
        "CREATE TABLE IF NOT EXISTS gemini_banned_keys ("
        "key_hash TEXT PRIMARY KEY, reason TEXT, banned_at INTEGER, key_age_days_at_ban REAL, account TEXT)")
    # Migration: older DBs created before `account` existed won't have the
    # column -- add it if missing so root-cause/account tracking works for
    # DBs created before 2026-09-03 without needing a manual drop/recreate.
    # Check pragma first so we don't spam "duplicate column" errors on every run.
    global _gemini_banned_account_col_checked
    if not globals().get("_gemini_banned_account_col_checked"):
        lock = globals().setdefault("_gemini_banned_account_col_lock", asyncio.Lock())
        async with lock:
            if not globals().get("_gemini_banned_account_col_checked"):
                try:
                    cols = await d1_select("PRAGMA table_info(gemini_banned_keys)")
                    col_names = {c.get("name") for c in (cols or [])}
                    if "account" not in col_names:
                        await d1_run("ALTER TABLE gemini_banned_keys ADD COLUMN account TEXT", [], suppress_log=True)
                except Exception:
                    pass
                globals()["_gemini_banned_account_col_checked"] = True

async def db_mark_gemini_key_banned(key_hash: str, reason: str = "", banned_at: int = None, key_age_days_at_ban: float = None, account: str = None):
    try:
        await _ensure_gemini_banned_table()
        await d1_run(
            "INSERT INTO gemini_banned_keys (key_hash, reason, banned_at, key_age_days_at_ban, account) VALUES (?1,?2,?3,?4,?5) "
            "ON CONFLICT(key_hash) DO UPDATE SET reason=excluded.reason, account=excluded.account",
            [key_hash, (reason or "")[:200], banned_at or int(time.time()), key_age_days_at_ban, account]
        )
    except Exception as e:
        logger.warning(f"[D1] mark_gemini_key_banned warn (non-fatal): {e}")

async def db_load_gemini_banned_keys() -> dict:
    """Returns {key_hash: {"reason": str, "banned_at": int, "key_age_days_at_ban": float|None, "account": str|None}}
    for every permanently-banned key -- called once at startup to rehydrate
    pdf_handler.py's in-memory _banned/_ban_reasons/_ban_meta so a restart
    doesn't un-ban anything."""
    try:
        await _ensure_gemini_banned_table()
        rows = await d1_select("SELECT key_hash, reason, banned_at, key_age_days_at_ban, account FROM gemini_banned_keys")
        return {r["key_hash"]: {"reason": r.get("reason", ""), "banned_at": r.get("banned_at"),
                                 "key_age_days_at_ban": r.get("key_age_days_at_ban"),
                                 "account": r.get("account")} for r in rows}
    except Exception as e:
        logger.warning(f"[D1] load_gemini_banned_keys warn (non-fatal): {e}")
        return {}

async def auto_link_map_set(label: str, url: str, context: str = ""):
    """Persist a /auto label->link mapping (survives bot restart) so image-only
    or unmatchable-text cards can be goto:'d directly instead of clicked.

    `context` (usually the current subject, e.g. "রসায়ন ১ম পত্র") lets the
    SAME label (e.g. "MCQ") map to a DIFFERENT link per subject -- the
    cache_key combines context+label so entries never collide across
    subjects. context="" is the old/global entry (backward compatible with
    links saved before this was added)."""
    await _ensure_d1_table(
        "auto_link_map",
        "CREATE TABLE IF NOT EXISTS auto_link_map (cache_key TEXT PRIMARY KEY, label TEXT NOT NULL, context TEXT NOT NULL DEFAULT '', url TEXT NOT NULL, updated_at INTEGER)",
    )
    import time as _t
    cache_key = f"{context}||{label}"
    await d1_run(
        "INSERT INTO auto_link_map (cache_key, label, context, url, updated_at) VALUES (?, ?, ?, ?, ?) "
        "ON CONFLICT(cache_key) DO UPDATE SET url=excluded.url, updated_at=excluded.updated_at",
        [cache_key, label, context, url, int(_t.time())],
    )

async def auto_link_map_get(label: str, context: str = "") -> str | None:
    await _ensure_d1_table(
        "auto_link_map",
        "CREATE TABLE IF NOT EXISTS auto_link_map (cache_key TEXT PRIMARY KEY, label TEXT NOT NULL, context TEXT NOT NULL DEFAULT '', url TEXT NOT NULL, updated_at INTEGER)",
    )
    # 1) Exact context+label match (subject-specific link for this label).
    if context:
        rows = await d1_select(
            "SELECT url FROM auto_link_map WHERE context = ? AND label = ?", [context, label]
        )
        if rows:
            return rows[0].get("url")
    # 2) Bare/global entry (context="" -- old saves, or labels saved
    # without a subject context).
    rows = await d1_select("SELECT url FROM auto_link_map WHERE context = '' AND label = ?", [label])
    if rows:
        return rows[0].get("url")
    # Fuzzy fallback: match ignoring whitespace differences (e.g. saved as
    # "টপিক ভিত্তিক প্রশ্ন" but later typed as "টপিকভিত্তিক প্রশ্ন", or vice
    # versa) -- normalize both sides by stripping all whitespace before
    # comparing, so minor spacing mismatches still resolve to the same
    # saved link instead of falling through to click-matching (which would
    # fail identically for an image-only card). Prefers a match within the
    # given context first, then any match.
    def _squash(s: str) -> str:
        return re.sub(r"\s+", "", s or "")
    wanted = _squash(label)
    if not wanted:
        return None
    all_rows = await d1_select("SELECT label, context, url FROM auto_link_map", [])
    context_match, any_match = None, None
    for r in all_rows:
        if _squash(r.get("label", "")) == wanted:
            if context and r.get("context") == context:
                context_match = r.get("url")
                break
            if any_match is None:
                any_match = r.get("url")
    return context_match or any_match

async def auto_link_map_get_all() -> dict:
    await _ensure_d1_table(
        "auto_link_map",
        "CREATE TABLE IF NOT EXISTS auto_link_map (cache_key TEXT PRIMARY KEY, label TEXT NOT NULL, context TEXT NOT NULL DEFAULT '', url TEXT NOT NULL, updated_at INTEGER)",
    )
    rows = await d1_select("SELECT label, url FROM auto_link_map", [])
    return {r["label"]: r["url"] for r in rows}


async def auto_click_cache_set(from_url: str, label: str, target_url: str):
    """Permanent (survives restart) cache of "clicking button <label> on
    page <from_url> lands on <target_url>". Populated automatically after
    ANY successful match (exact/JS-normalized/partial/fuzzy) so a repeat
    click on the same button, from the same page, on a LATER run/restart
    skips all matching entirely and goes straight there."""
    await _ensure_d1_table(
        "auto_click_cache",
        "CREATE TABLE IF NOT EXISTS auto_click_cache "
        "(cache_key TEXT PRIMARY KEY, target_url TEXT NOT NULL, updated_at INTEGER)",
    )
    import time as _t
    cache_key = f"{from_url}|||{label}"
    await d1_run(
        "INSERT INTO auto_click_cache (cache_key, target_url, updated_at) VALUES (?, ?, ?) "
        "ON CONFLICT(cache_key) DO UPDATE SET target_url=excluded.target_url, updated_at=excluded.updated_at",
        [cache_key, target_url, int(_t.time())],
    )


async def auto_click_cache_get(from_url: str, label: str) -> str | None:
    await _ensure_d1_table(
        "auto_click_cache",
        "CREATE TABLE IF NOT EXISTS auto_click_cache "
        "(cache_key TEXT PRIMARY KEY, target_url TEXT NOT NULL, updated_at INTEGER)",
    )
    cache_key = f"{from_url}|||{label}"
    rows = await d1_select("SELECT target_url FROM auto_click_cache WHERE cache_key = ?", [cache_key])
    if rows:
        return rows[0].get("target_url")
    return None


async def auto_click_cache_clear_all():
    """Wipe the entire click-cache table -- use when stale/wrong cached
    targets (e.g. saved during earlier broken runs) are causing wrong
    navigation instead of normal DOM matching."""
    await _ensure_d1_table(
        "auto_click_cache",
        "CREATE TABLE IF NOT EXISTS auto_click_cache "
        "(cache_key TEXT PRIMARY KEY, target_url TEXT NOT NULL, updated_at INTEGER)",
    )
    await d1_run("DELETE FROM auto_click_cache", [])


async def chorcha_token_set(token: str):
    """Persist the chorcha.net session token in D1 (owner-set via
    /chorchatoken) so /auto survives CHORCHA_TOKEN env expiry without a
    redeploy. The value is a secret: never log it, and never let it leak
    through an exception message."""
    token = (token or "").strip()
    if not token:
        raise ValueError("empty token")
    try:
        await _ensure_d1_table(
            "chorcha_token",
            "CREATE TABLE IF NOT EXISTS chorcha_token "
            "(id INTEGER PRIMARY KEY CHECK (id = 1), token TEXT NOT NULL, updated_at INTEGER)",
        )
        import time as _t
        await d1_run(
            "INSERT INTO chorcha_token (id, token, updated_at) VALUES (1, ?, ?) "
            "ON CONFLICT(id) DO UPDATE SET token=excluded.token, updated_at=excluded.updated_at",
            [token, int(_t.time())],
        )
    except Exception as e:
        logger.warning(f"[chorcha_token] save failed: {type(e).__name__}")
        raise RuntimeError("chorcha token save failed") from None


async def chorcha_token_get() -> str | None:
    """Owner-set chorcha.net session token from D1, or None. Never logged."""
    try:
        await _ensure_d1_table(
            "chorcha_token",
            "CREATE TABLE IF NOT EXISTS chorcha_token "
            "(id INTEGER PRIMARY KEY CHECK (id = 1), token TEXT NOT NULL, updated_at INTEGER)",
        )
        rows = await d1_select("SELECT token FROM chorcha_token WHERE id = 1", [])
        if rows:
            tok = (rows[0].get("token") or "").strip()
            return tok or None
    except Exception as e:
        logger.warning(f"[chorcha_token] read failed: {type(e).__name__}")
    return None


async def db_get_settings() -> dict:
    try:
        r = await sb_exec(lambda: sb.table("quiz_settings").select("tag,exp_footer,watermark,footer_text").eq("id", 1).execute())
        if r.data:
            return r.data[0]
    except Exception as e:
        # watermark/footer_text column ekhono Supabase e add kora hoy nai (migration pending) —
        # purono columns diye retry kore crash bachai, missing field khali thakbe
        if "watermark" in str(e) or "footer_text" in str(e):
            try:
                r = await sb_exec(lambda: sb.table("quiz_settings").select("tag,exp_footer").eq("id", 1).execute())
                if r.data:
                    row = r.data[0]
                    row.setdefault("watermark", "")
                    row.setdefault("footer_text", "")
                    return row
            except Exception as e2:
                logger.error(f"[DB] get_settings retry error: {e2}")
        else:
            logger.error(f"[DB] get_settings error: {e}")
    try:
        await _ensure_d1_table("quiz_settings",
            "CREATE TABLE IF NOT EXISTS quiz_settings (id INTEGER PRIMARY KEY, tag TEXT, exp_footer TEXT, watermark TEXT, footer_text TEXT)")
        rows = await d1_select("SELECT tag, exp_footer, watermark, footer_text FROM quiz_settings WHERE id=1")
        if rows:
            return rows[0]
    except Exception as e:
        logger.warning(f"[D1] get_settings fallback warn: {e}")
    return {"tag": "", "exp_footer": "", "watermark": "", "footer_text": ""}

async def db_save_settings_field(field: str, value: str):
    try:
        await _ensure_d1_table("quiz_settings",
            "CREATE TABLE IF NOT EXISTS quiz_settings (id INTEGER PRIMARY KEY, tag TEXT, exp_footer TEXT, watermark TEXT, footer_text TEXT)")
        await d1_run(
            f"INSERT INTO quiz_settings (id, {field}) VALUES (1, ?1) "
            f"ON CONFLICT(id) DO UPDATE SET {field}=excluded.{field}",
            [value]
        )
    except Exception as e:
        logger.warning(f"[D1] save_settings mirror warn: {e}")

async def db_save_settings(settings: dict):
    """dict-e thaka shob field Supabase (primary) + D1 (mirror) e save kore.
    /wm command er moto jekhane pura settings dict update hoy shekhane use hoy."""
    try:
        await sb_exec(lambda: sb.table("quiz_settings").upsert({"id": 1, **settings}).execute())
    except Exception as e:
        # watermark/footer_text column ekhono Supabase e add kora hoy nai (migration pending) —
        # oi field bad diye baki shob field diye retry koro, jate baki settings
        # (tag, exp_footer etc) silently lost na hoy. D1 mirror e thik e save hobe.
        missing_fields = [f for f in ("watermark", "footer_text") if f in str(e) and f in settings]
        if missing_fields:
            try:
                fallback = {k: v for k, v in settings.items() if k not in missing_fields}
                if fallback:
                    await sb_exec(lambda: sb.table("quiz_settings").upsert({"id": 1, **fallback}).execute())
                logger.warning(f"[DB] save_settings: {missing_fields} column missing in Supabase schema — "
                               "saved other fields, mirrored to D1 only until migration runs")
            except Exception as e2:
                logger.error(f"[DB] save_settings retry (without missing fields) error: {e2}")
        else:
            logger.error(f"[DB] save_settings error: {e}")
    for field, value in settings.items():
        await db_save_settings_field(field, value)

_admin_check_cache = {}  # uid -> (is_admin: bool, checked_at: float)
_ADMIN_CACHE_TTL = 300  # 5 min

async def db_is_owner_or_admin(uid: int) -> bool:
    try:
        if int(uid) == int(OWNER_ID):
            return True
    except (TypeError, ValueError):
        pass
    now = time.time()
    cached = _admin_check_cache.get(uid)
    if cached and (now - cached[1]) < _ADMIN_CACHE_TTL:
        return cached[0]
    try:
        r = await sb_exec(lambda: sb.table("admins").select("user_id").eq("user_id", uid).execute())
        result = len(r.data) > 0
        _admin_check_cache[uid] = (result, now)
        return result
    except Exception as e:
        logger.warning(f"[db_is_owner_or_admin] check failed for uid={uid}: {e}")
        # Fail-safe, not fail-closed: a transient Supabase timeout/network
        # error (more likely mid-/poll, when the process is busy scanning)
        # must not silently deny a real admin. If we have ANY previous
        # cached result for this uid (even expired), trust it over a
        # blank "not admin" -- that cached value only exists because a
        # successful DB check once said so.
        stale = _admin_check_cache.get(uid)
        if stale:
            return stale[0]
        return False

async def db_track_user(uid: int, uname: str):
    async def _sb_write():
        try:
            await sb_exec(lambda: sb.table("pdf_users").upsert({
                "user_id": uid, "user_name": uname, "last_seen": int(time.time())
            }).execute())
        except Exception as e:
            logger.error(f"[DB] track_user error: {e}")

    async def _d1_write():
        try:
            await _ensure_d1_table("pdf_users",
                "CREATE TABLE IF NOT EXISTS pdf_users (user_id INTEGER PRIMARY KEY, user_name TEXT, last_seen INTEGER)")
            await d1_run(
                "INSERT INTO pdf_users (user_id,user_name,last_seen) VALUES (?1,?2,?3) "
                "ON CONFLICT(user_id) DO UPDATE SET user_name=excluded.user_name, last_seen=excluded.last_seen",
                [uid, uname, int(time.time())]
            )
        except Exception as e:
            logger.warning(f"[D1] track_user mirror warn: {e}")

    # Supabase + D1 write একসাথে (sequential হলে প্রতি মেসেজে ২টা network round-trip
    # যোগ হতো — parallel করায় সময় প্রায় অর্ধেক)
    await asyncio.gather(_sb_write(), _d1_write())

async def db_save_session(session_id: str, data: dict):
    try:
        await sb_exec(lambda: sb.table("pdf_sessions").upsert({"id": session_id, **data}).execute())
    except Exception as e:
        logger.error(f"[DB] save_session error: {e}")

async def r2_backup(cache_id: str, name: str, mcqs: list, timer: int = 30, extra: dict = None):
    """Write straight to R2 (via the Pages Worker's /r2/put route, since R2
    bindings live there, not on the primary Worker) at GENERATION time —
    not just on first click. Makes the Website Exam link durable across
    all 4 storage layers (Supabase-acc1, Supabase-acc2, D1, R2) the moment
    MCQs are created, instead of R2 only filling in as a read-through cache
    after someone opens the link."""
    if not CF_WORKER_URL_2 or not D1_TOKEN:
        return
    try:
        async with httpx.AsyncClient(timeout=15) as client:
            await client.post(
                f"{CF_WORKER_URL_2}/r2/put",
                json={"token": D1_TOKEN, "id": cache_id, "name": name,
                      "mcqs": mcqs, "timer": timer, "extra": extra or {}},
                headers={"Content-Type": "application/json"},
            )
    except Exception as e:
        logger.warning(f"[R2] backup write failed (non-fatal): {e}")


_SB2_DOWN = {"flag": False}  # tracks secondary Supabase account reachability to avoid log spam


async def db_save_mcq_cache(cache_id: str, session_id: str, page: int,
                             topic: str, mcqs: list, poll_links: list = None,
                             image_file_id: str = None, image_msg_id: int = None,
                             channel_id: str = None, is_new_gen: bool = False,
                             end_msg_id: int = None):
    # 2026-09-21: a Supabase timeout used to be swallowed after ONE try -> the topic's
    # Quiz/Poll deep links were dead. The upsert is idempotent, so retry twice more.
    for _att in range(1, 4):
        try:
            await sb_exec(lambda: sb.table("pdf_mcq_cache").upsert({
                "id": cache_id, "session_id": session_id, "page_number": page,
                "topic": topic, "mcq_data": mcqs, "poll_links": poll_links or [],
                "image_file_id": image_file_id, "image_msg_id": image_msg_id,
                "channel_id": channel_id or "", "is_new_gen": is_new_gen,
                "end_msg_id": end_msg_id, "new_gen_count": 0
            }).execute())
            break
        except Exception as e:
            logger.error(f"[DB] save_mcq_cache error (attempt {_att}/3): {type(e).__name__}: {e}")
            if _att < 3:
                await asyncio.sleep(2 * _att)

    async def _d1_write():
        # DURABILITY: mirror into D1 `quizzes` table too (same table/schema the
        # qz_ web-quiz path already uses) so the Website Exam link survives even
        # if Supabase (primary store above) is ever unreachable/deleted — get_exam_data
        # already knows how to read this table as a fallback source.
        # Non-critical backup copy — fire-and-forget so commands like /csv
        # respond instantly instead of waiting on a 2nd sequential DB round-trip.
        try:
            import json as _json
            await d1_run(
                "INSERT OR REPLACE INTO quizzes (id,name,description,timer,shuffle,csv_data,tag,exp_footer,created_by) VALUES (?1,?2,?3,?4,?5,?6,?7,?8,?9)",
                [cache_id, topic or "ATLAS MCQ", "", 30, 0, _json.dumps(mcqs), "", "", 0]
            )
        except Exception as e:
            logger.warning(f"[DB] D1 mirror for pdf_mcq_cache failed (non-fatal): {e}")

    asyncio.create_task(_d1_write())
    asyncio.create_task(r2_backup(cache_id, topic or "ATLAS MCQ", mcqs, 30, {}))


# ============================================================
# LMS SEND CACHE DEDUPE (2026-12-31)
# A repeated send of the exact same topic+MCQs must reuse the
# existing Poll/Quiz cache ID. Previously every send generated a
# random ID and mirrored another full question JSON into
# quiz_backups, so Agri/JU-D resends created hundreds of repeats.
# ============================================================
import hashlib as _hashlib

_MCQ_CACHE_DEDUPE_LOCKS = {}


def _canonical_mcqs(mcqs: list) -> str:
    return json.dumps(mcqs or [], ensure_ascii=False, sort_keys=True,
                      separators=(",", ":"), default=str)


def _mcq_content_hash(topic: str, mcqs: list) -> str:
    raw = ((topic or "").strip() + "\0" + _canonical_mcqs(mcqs)).encode("utf-8")
    return _hashlib.sha256(raw).hexdigest()


def _deterministic_cache_id(content_hash: str, suffix: int = 0) -> str:
    # 12-char lowercase base36 ID; same shape family as existing cache IDs,
    # long enough that accidental collision is negligible. The suffix path
    # is only for a pre-existing different-content row with the same ID.
    n = int(content_hash[:16], 16)
    chars = "0123456789abcdefghijklmnopqrstuvwxyz"
    out = ""
    for _ in range(12):
        out = chars[n % 36] + out
        n //= 36
    if suffix:
        out = out[:10] + chars[suffix % 36] + chars[(suffix // 36) % 36]
    return out


async def _find_existing_mcq_cache(topic: str, mcqs: list):
    """Return (cache_id, source) for exact topic+content, else (None, '')."""
    target = _canonical_mcqs(mcqs)
    # Primary cache first: a hit here means Poll/Quiz handlers can read it
    # directly. Candidate count is small because topic must match exactly.
    try:
        r = await sb_exec(lambda: sb.table("pdf_mcq_cache")
                          .select("id,mcq_data,created_at")
                          .eq("topic", topic)
                          .order("created_at", desc=True)
                          .limit(50).execute())
        for row in (r.data or []):
            if _canonical_mcqs(row.get("mcq_data") or []) == target:
                return row.get("id"), "pdf_mcq_cache"
    except Exception as e:
        logger.warning(f"[MCQ-Dedupe] pdf_mcq_cache lookup failed: {e}")
    # Backup-only hit (primary cache pruned): reuse that quiz_id and let the
    # caller restore primary/D1 under the SAME id; mirror upsert then creates
    # no new quiz_backups row.
    try:
        r = await sb_exec(lambda: sb.table("quiz_backups")
                          .select("quiz_id,questions,created_at")
                          .eq("name", topic)
                          .order("created_at", desc=True)
                          .limit(50).execute())
        for row in (r.data or []):
            if _canonical_mcqs(row.get("questions") or []) == target:
                return row.get("quiz_id"), "quiz_backups"
    except Exception as e:
        logger.warning(f"[MCQ-Dedupe] quiz_backups lookup failed: {e}")
    return None, ""


async def db_save_mcq_cache_deduped(topic: str, mcqs: list,
                                    channel_id: str = None):
    """Save/reuse one cache row for exact topic+MCQs.

    Returns (cache_id, reused). Repeated LMS sends therefore produce the
    same Poll/Quiz links and do not add another full quiz_backups copy.
    Changed content gets a different deterministic ID.
    """
    topic = (topic or "MCQ").strip() or "MCQ"
    mcqs = mcqs or []
    content_hash = _mcq_content_hash(topic, mcqs)
    lock = _MCQ_CACHE_DEDUPE_LOCKS.setdefault(content_hash, asyncio.Lock())
    async with lock:
        existing_id, source = await _find_existing_mcq_cache(topic, mcqs)
        if existing_id:
            if source == "quiz_backups":
                # Restore primary/D1 under the existing ID. quiz_backups
                # mirror is an upsert on quiz_id, so row count stays flat.
                await db_save_mcq_cache(existing_id, existing_id, 0, topic,
                                        mcqs, channel_id=channel_id)
            else:
                # Ensure this exact ID also has its durability backup. If it
                # is missing, save once under the same ID; if present, write
                # nothing at all.
                try:
                    r = await sb_exec(lambda: sb.table("quiz_backups")
                                      .select("quiz_id")
                                      .eq("quiz_id", existing_id)
                                      .limit(1).execute())
                    if not (r.data or []):
                        await db_save_mcq_cache(existing_id, existing_id, 0,
                                                topic, mcqs,
                                                channel_id=channel_id)
                except Exception as e:
                    logger.warning(
                        f"[MCQ-Dedupe] backup presence check failed: {e}")
            logger.info(
                f"[MCQ-Dedupe] reused cache_id={existing_id} source={source} "
                f"topic={topic!r} mcqs={len(mcqs)}")
            return existing_id, True

        # New content: deterministic ID makes concurrent/restarted sends
        # converge on one row instead of minting random duplicates.
        suffix = 0
        while True:
            cache_id = _deterministic_cache_id(content_hash, suffix)
            try:
                r = await sb_exec(lambda: sb.table("pdf_mcq_cache")
                                  .select("id,topic,mcq_data")
                                  .eq("id", cache_id).limit(1).execute())
                rows = r.data or []
            except Exception:
                rows = []
            if not rows:
                break
            row = rows[0]
            if (row.get("topic") == topic and
                    _canonical_mcqs(row.get("mcq_data") or []) ==
                    _canonical_mcqs(mcqs)):
                return cache_id, True
            suffix += 1  # astronomically unlikely ID collision; move on
        await db_save_mcq_cache(cache_id, cache_id, 0, topic, mcqs,
                                channel_id=channel_id)
        logger.info(
            f"[MCQ-Dedupe] created cache_id={cache_id} topic={topic!r} "
            f"mcqs={len(mcqs)}")
        return cache_id, False


async def db_update_cache(cache_id: str, fields: dict):
    try:
        await sb_exec(lambda: sb.table("pdf_mcq_cache").update(fields).eq("id", cache_id).execute())
    except Exception as e:
        logger.error(f"[DB] update_cache error: {e}")

async def db_get_mcq_cache(cache_id: str) -> dict:
    try:
        r = await sb_exec(lambda: sb.table("pdf_mcq_cache").select("*").eq("id", cache_id).limit(1).execute())
        if r.data:
            return r.data[0]
    except Exception as e:
        logger.error(f"[DB] get_mcq_cache error: {e}")
    # DURABILITY FALLBACK: Supabase (primary) failed/empty — try the D1 mirror
    # (written by db_save_mcq_cache above) so the exam link still works.
    try:
        rows = await d1_select("SELECT * FROM quizzes WHERE id=?1", [cache_id])
        if rows:
            row = rows[0]
            import json as _json
            mcqs = _json.loads(row.get("csv_data", "[]"))
            return {
                "id": cache_id, "session_id": cache_id, "page_number": 1,
                "topic": row.get("name", "ATLAS MCQ"), "mcq_data": mcqs,
                "poll_links": [], "image_file_id": None, "image_msg_id": None,
                "channel_id": "", "is_new_gen": False, "end_msg_id": None,
            }
    except Exception as e:
        logger.warning(f"[DB] D1 fallback for get_mcq_cache failed: {e}")
    return None

async def db_get_new_gen_count(cache_id: str, user_id: int) -> int:
    try:
        r = await sb_exec(lambda: sb.table("new_gen_count").select("count")
            .eq("cache_id", cache_id).eq("user_id", user_id).execute())
        if r.data:
            return r.data[0]["count"]
    except:
        pass
    return 0

async def db_increment_gen_count(cache_id: str, user_id: int) -> int:
    try:
        count = await db_get_new_gen_count(cache_id, user_id) + 1
        await sb_exec(lambda: sb.table("new_gen_count").upsert({
            "cache_id": cache_id, "user_id": user_id,
            "count": count, "updated_at": int(time.time())
        }).execute())
        return count
    except Exception as e:
        logger.error(f"[DB] increment_gen_count error: {e}")
        return 0

async def db_save_leaderboard(cache_id: str, user_id: int, user_name: str,
                               topic: str, page: int, correct: int,
                               total: int, final_score: float):
    try:
        r = await sb_exec(lambda: sb.table("web_exam_leaderboard").select("final_score")
            .eq("cache_id", cache_id).eq("user_id", user_id).execute())
        if r.data:
            if final_score > r.data[0]["final_score"]:
                await sb_exec(lambda: sb.table("web_exam_leaderboard").update({
                    "user_name": user_name, "correct": correct,
                    "total": total, "final_score": final_score,
                    "updated_at": int(time.time())
                }).eq("cache_id", cache_id).eq("user_id", user_id).execute())
        else:
            await sb_exec(lambda: sb.table("web_exam_leaderboard").insert({
                "cache_id": cache_id, "user_id": user_id, "user_name": user_name,
                "topic": topic, "page_number": page, "correct": correct,
                "total": total, "final_score": final_score
            }).execute())
    except Exception as e:
        logger.error(f"[DB] save_leaderboard error: {e}")
    try:
        await _ensure_d1_table("web_exam_leaderboard",
            "CREATE TABLE IF NOT EXISTS web_exam_leaderboard (cache_id TEXT, user_id INTEGER, user_name TEXT, "
            "topic TEXT, page_number INTEGER, correct INTEGER, total INTEGER, final_score REAL, updated_at INTEGER, "
            "PRIMARY KEY (cache_id, user_id))")
        await d1_run(
            "INSERT INTO web_exam_leaderboard (cache_id,user_id,user_name,topic,page_number,correct,total,final_score,updated_at) "
            "VALUES (?1,?2,?3,?4,?5,?6,?7,?8,?9) "
            "ON CONFLICT(cache_id,user_id) DO UPDATE SET user_name=excluded.user_name, correct=excluded.correct, "
            "total=excluded.total, final_score=excluded.final_score, updated_at=excluded.updated_at "
            "WHERE excluded.final_score > web_exam_leaderboard.final_score",
            [cache_id, user_id, user_name, topic, page, correct, total, final_score, int(time.time())]
        )
    except Exception as e:
        logger.warning(f"[D1] save_leaderboard mirror warn: {e}")

_D1_CHANNELS_TABLE_ENSURED = False

# ============================================================
# CSV/CSVS POLL-JOB PROGRESS — CRASH/RESTART RESUME
# ============================================================
# HF Space restart/crash হলে আগে সব চলমান /csv poll-sending job memory থেকে
# হারিয়ে যেত (asyncio.Queue শুধু RAM-এ থাকে) — user কে পুরো batch আবার
# শুরু থেকে পাঠাতে হতো (duplicate polls সহ)। এখন প্রতিটা poll পাঠানোর পরে
# progress D1-এ save হয়, আর bot startup-এ অসম্পূর্ণ job থাকলে সেখান থেকে
# resume করে — কোনো poll মিস বা duplicate ছাড়াই।
async def _ensure_csv_job_table():
    await _ensure_d1_table("csv_poll_jobs",
        "CREATE TABLE IF NOT EXISTS csv_poll_jobs ("
        "job_id TEXT PRIMARY KEY, cache_id TEXT, channel_id TEXT, chat_id INTEGER, uid INTEGER, "
        "mode TEXT, batch_size INTEGER, topic TEXT, csv_fname TEXT, thread_id INTEGER, "
        "loading_id INTEGER, sent_index INTEGER, total INTEGER, first_poll_link TEXT, "
        "status TEXT, updated_at INTEGER)")
    # 2026-09-13: master_msg_id added later than the original table -- guard
    # with a checked flag (like the Gemini banned-keys migration above) so
    # the ALTER only ever runs once instead of hitting "duplicate column"
    # on every call.
    global _CSV_JOB_MASTER_COL_CHECKED
    try:
        _CSV_JOB_MASTER_COL_CHECKED
    except NameError:
        _CSV_JOB_MASTER_COL_CHECKED = False
    if not _CSV_JOB_MASTER_COL_CHECKED:
        try:
            _cols = await d1_select("PRAGMA table_info(csv_poll_jobs)", [])
            _colnames = {c.get("name") for c in (_cols or [])}
            if "master_msg_id" not in _colnames:
                await d1_run("ALTER TABLE csv_poll_jobs ADD COLUMN master_msg_id INTEGER", [])
        except Exception:
            pass
        _CSV_JOB_MASTER_COL_CHECKED = True

async def db_save_csv_job(job_id: str, **fields):
    """Job শুরু হওয়ার সময় বা progress update হওয়ার সময় কল হয়। fields-এ যা
    দেওয়া হবে শুধু সেগুলোই upsert হবে (partial update, non-fatal on error —
    progress-save fail হলেও poll পাঠানো থেমে থাকবে না)।"""
    try:
        await _ensure_csv_job_table()
        cols = ["job_id"] + list(fields.keys()) + ["updated_at"]
        placeholders = ",".join(f"?{i+1}" for i in range(len(cols)))
        updates = ",".join(f"{c}=excluded.{c}" for c in cols if c != "job_id")
        vals = [job_id] + list(fields.values()) + [int(time.time())]
        await d1_run(
            f"INSERT INTO csv_poll_jobs ({','.join(cols)}) VALUES ({placeholders}) "
            f"ON CONFLICT(job_id) DO UPDATE SET {updates}",
            vals
        )
    except Exception as e:
        logger.warning(f"[D1] save_csv_job warn (non-fatal, job continues): {e}")

async def db_update_csv_job_progress(job_id: str, sent_index: int, first_poll_link: str = None, master_msg_id: int = None):
    try:
        await _ensure_csv_job_table()
        _sets = ["sent_index=?1", "updated_at=?2"]
        _vals = [sent_index, int(time.time())]
        if first_poll_link:
            _sets.append(f"first_poll_link=?{len(_vals)+1}")
            _vals.append(first_poll_link)
        if master_msg_id:
            _sets.append(f"master_msg_id=?{len(_vals)+1}")
            _vals.append(master_msg_id)
        _vals.append(job_id)
        await d1_run(
            f"UPDATE csv_poll_jobs SET {','.join(_sets)} WHERE job_id=?{len(_vals)}",
            _vals
        )
    except Exception as e:
        logger.warning(f"[D1] update_csv_job_progress warn (non-fatal): {e}")

async def db_finish_csv_job(job_id: str):
    try:
        await _ensure_csv_job_table()
        await d1_run("UPDATE csv_poll_jobs SET status='done', updated_at=?1 WHERE job_id=?2",
                     [int(time.time()), job_id])
    except Exception as e:
        logger.warning(f"[D1] finish_csv_job warn (non-fatal): {e}")

async def db_get_incomplete_csv_jobs() -> list:
    """Startup-এ কল হয় — status='running' রেখে যাওয়া job মানেই আগের
    process restart/crash-এ মাঝপথে থেমে গেছে। 24 ঘণ্টার বেশি পুরনো job
    resume করা হয় না (session/cache ততক্ষণে expired হয়ে যাওয়ার কথা)।"""
    try:
        await _ensure_csv_job_table()
        cutoff = int(time.time()) - 86400
        rows = await d1_select(
            "SELECT * FROM csv_poll_jobs WHERE status='running' AND updated_at > ?1",
            [cutoff]
        )
        return rows or []
    except Exception as e:
        logger.warning(f"[D1] get_incomplete_csv_jobs warn: {e}")
        return []

# ============================================================
# /PDF (pdfm) & /QBM PAGE-JOB PROGRESS — CRASH/RESTART RESUME
# একই কারণে: HF restart হলে /pdf বা /qbm এর poll-posting মাঝপথে হারিয়ে
# যেত। প্রতিটা page শেষ হওয়ার পর resume_page_num D1-এ save হয়, restart এর
# পর সেখান থেকেই বাকি page গুলো নিয়ে কাজ চালিয়ে যায় (আগের page duplicate
# পোস্ট হয় না)।
# ============================================================
async def _ensure_page_job_table():
    await _ensure_d1_table("page_jobs",
        "CREATE TABLE IF NOT EXISTS page_jobs ("
        "job_id TEXT PRIMARY KEY, job_type TEXT, uid INTEGER, chat_id INTEGER, uname TEXT, "
        "file_id TEXT, page_range TEXT, topic TEXT, mcq_count TEXT, channel_id TEXT, "
        "csv_only INTEGER, file_name TEXT, thread_id INTEGER, status_msg_id INTEGER, "
        "resume_page_num INTEGER, status TEXT, updated_at INTEGER, partial_data TEXT)")
    # 2026-09-04 (user request): incremental crash-recovery -- as each page
    # finishes, its MCQs are appended here so a mid-job restart can send out
    # whatever was ALREADY completed immediately, instead of losing it or
    # silently re-doing it with no output for the lost pages. ALTER TABLE
    # is safe to run every time -- D1/SQLite errors harmlessly if the
    # column already exists, which we swallow.
    try:
        await d1_run("ALTER TABLE page_jobs ADD COLUMN partial_data TEXT", [], suppress_log=True)
    except Exception:
        pass  # column already exists -- expected on every run after the first

async def db_append_partial_page_result(job_id: str, page_num: int, mcqs: list):
    """Appends one page's completed MCQ list to this job's partial_data
    (JSON: {"pages": {"<page_num>": [mcq, ...], ...}}), so a crash mid-job
    doesn't lose already-finished pages. Best-effort/non-fatal -- a failure
    here must never interrupt the actual extraction job."""
    try:
        await _ensure_page_job_table()
        row = await d1_select("SELECT partial_data FROM page_jobs WHERE job_id=?1", [job_id])
        existing = {}
        if row and row[0].get("partial_data"):
            try:
                existing = json.loads(row[0]["partial_data"])
            except Exception:
                existing = {}
        existing.setdefault("pages", {})[str(page_num)] = mcqs
        await d1_run("UPDATE page_jobs SET partial_data=?1, updated_at=?2 WHERE job_id=?3",
                     [json.dumps(existing, ensure_ascii=False), int(time.time()), job_id])
    except Exception as e:
        logger.warning(f"[D1] append_partial_page_result warn (non-fatal, job continues): {e}")

async def db_get_partial_page_results(job_id: str) -> dict:
    """Returns {page_num_int: [mcq, ...], ...} for all pages already
    completed before a crash, or {} if none saved / job_id not found."""
    try:
        await _ensure_page_job_table()
        row = await d1_select("SELECT partial_data FROM page_jobs WHERE job_id=?1", [job_id])
        if not row or not row[0].get("partial_data"):
            return {}
        data = json.loads(row[0]["partial_data"])
        return {int(k): v for k, v in data.get("pages", {}).items()}
    except Exception as e:
        logger.warning(f"[D1] get_partial_page_results warn: {e}")
        return {}

async def db_save_page_job(job_id: str, **fields):
    try:
        await _ensure_page_job_table()
        cols = ["job_id"] + list(fields.keys()) + ["updated_at"]
        placeholders = ",".join(f"?{i+1}" for i in range(len(cols)))
        updates = ",".join(f"{c}=excluded.{c}" for c in cols if c != "job_id")
        vals = [job_id] + list(fields.values()) + [int(time.time())]
        await d1_run(
            f"INSERT INTO page_jobs ({','.join(cols)}) VALUES ({placeholders}) "
            f"ON CONFLICT(job_id) DO UPDATE SET {updates}",
            vals
        )
    except Exception as e:
        logger.warning(f"[D1] save_page_job warn (non-fatal, job continues): {e}")

async def db_update_page_job_progress(job_id: str, resume_page_num: int):
    try:
        await _ensure_page_job_table()
        await d1_run(
            "UPDATE page_jobs SET resume_page_num=?1, updated_at=?2 WHERE job_id=?3",
            [resume_page_num, int(time.time()), job_id]
        )
    except Exception as e:
        logger.warning(f"[D1] update_page_job_progress warn (non-fatal): {e}")

async def db_finish_page_job(job_id: str):
    try:
        await _ensure_page_job_table()
        await d1_run("UPDATE page_jobs SET status='done', updated_at=?1 WHERE job_id=?2",
                     [int(time.time()), job_id])
    except Exception as e:
        logger.warning(f"[D1] finish_page_job warn (non-fatal): {e}")

async def db_get_incomplete_page_jobs() -> list:
    try:
        await _ensure_page_job_table()
        cutoff = int(time.time()) - 86400
        rows = await d1_select(
            "SELECT * FROM page_jobs WHERE status='running' AND updated_at > ?1",
            [cutoff]
        )
        return rows or []
    except Exception as e:
        logger.warning(f"[D1] get_incomplete_page_jobs warn: {e}")
        return []

async def _ensure_d1_channels_table():
    global _D1_CHANNELS_TABLE_ENSURED
    if _D1_CHANNELS_TABLE_ENSURED:
        return
    try:
        await d1_run(
            "CREATE TABLE IF NOT EXISTS channels ("
            "channel_id TEXT PRIMARY KEY, channel_name TEXT)"
        )
        _D1_CHANNELS_TABLE_ENSURED = True
    except Exception as e:
        logger.warning(f"[D1] ensure channels table warn: {e}")

async def db_save_channel(channel_id: str, channel_name: str) -> bool:
    """Save/update a channel in BOTH Supabase (primary) and D1 (mirror/durability)."""
    ok = True
    try:
        await sb_exec(lambda: sb.table("channels").upsert({"channel_id": channel_id, "channel_name": channel_name}).execute())
    except Exception as e:
        logger.error(f"[DB] save_channel Supabase error: {e}")
        ok = False
    try:
        await _ensure_d1_channels_table()
        await d1_run(
            "INSERT INTO channels (channel_id, channel_name) VALUES (?, ?) "
            "ON CONFLICT(channel_id) DO UPDATE SET channel_name=excluded.channel_name",
            [channel_id, channel_name]
        )
    except Exception as e:
        logger.warning(f"[D1] save_channel mirror warn: {e}")
    return ok

async def db_get_channels() -> list:
    try:
        r = await sb_exec(lambda: sb.table("channels").select("channel_id,channel_name").limit(500).execute())
        if r.data:
            return r.data
    except Exception as e:
        logger.warning(f"[DB] get_channels Supabase warn: {e}")
    # ── Supabase empty/down → D1 fallback ──
    try:
        await _ensure_d1_channels_table()
        rows = await d1_select("SELECT channel_id, channel_name FROM channels")
        return rows or []
    except Exception as e:
        logger.warning(f"[D1] get_channels fallback warn: {e}")
        return []

async def db_delete_channel(channel_id: str) -> bool:
    ok = True
    try:
        await sb_exec(lambda: sb.table("channels").delete().eq("channel_id", channel_id).execute())
    except Exception as e:
        logger.error(f"[DB] delete_channel Supabase error: {e}")
        ok = False
    try:
        await _ensure_d1_channels_table()
        await d1_run("DELETE FROM channels WHERE channel_id = ?", [channel_id])
    except Exception as e:
        logger.warning(f"[D1] delete_channel mirror warn: {e}")
    return ok

async def db_rename_channel(channel_id: str, new_name: str) -> bool:
    ok = True
    try:
        await sb_exec(lambda: sb.table("channels").update({"channel_name": new_name}).eq("channel_id", channel_id).execute())
    except Exception as e:
        logger.error(f"[DB] rename_channel Supabase error: {e}")
        ok = False
    try:
        await _ensure_d1_channels_table()
        await d1_run("UPDATE channels SET channel_name = ? WHERE channel_id = ?", [new_name, channel_id])
    except Exception as e:
        logger.warning(f"[D1] rename_channel mirror warn: {e}")
    return ok

# ============================================================
# QUIZ STATE (last-quiz resume, shared by image/pdf quiz solve)
# ============================================================
async def db_save_last_quiz(uid: int, st: dict):
    try:
        await sb_exec(lambda: sb.table("quiz_last_state").upsert({
            "user_id": uid, "cache_id": st["cache_id"],
            "topic": st.get("topic", ""), "page_number": st.get("page", 1),
            "mcqs": st.get("mcqs", []), "wrong_idx": st.get("wrong_idx", []),
            "skip_idx": st.get("skip_idx", []), "src_indices": st.get("src_indices"),
            "channel_id": st.get("channel_id", ""), "back_msg_id": st.get("back_msg_id"),
            "is_new_gen": bool(st.get("is_new_gen")), "right_count": st.get("right", 0),
            "wrong_count": st.get("wrong", 0), "skip_count": st.get("skip", 0),
            "uname": st.get("uname", ""), "updated_at": int(time.time())
        }).execute())
    except Exception as e:
        logger.error(f"[DB] save_last_quiz error: {e}")

async def db_get_last_quiz(uid: int) -> dict:
    try:
        r = await sb_exec(lambda: sb.table("quiz_last_state").select("*").eq("user_id", uid).limit(1).execute())
        if r.data:
            row = r.data[0]
            return {
                "cache_id": row["cache_id"], "topic": row["topic"],
                "page": row["page_number"], "mcqs": row["mcqs"],
                "wrong_idx": row["wrong_idx"] or [], "skip_idx": row["skip_idx"] or [],
                "src_indices": row["src_indices"], "channel_id": row["channel_id"] or "",
                "back_msg_id": row["back_msg_id"], "is_new_gen": bool(row["is_new_gen"]),
                "right": row["right_count"], "wrong": row["wrong_count"],
                "skip": row["skip_count"], "uname": row["uname"] or "",
            }
    except Exception as e:
        logger.error(f"[DB] get_last_quiz error: {e}")
    return None

# ============================================================
# SHARED HELPERS
# ============================================================
def build_back_url(channel_id, msg_id) -> Optional[str]:
    if not channel_id:
        return None
    cid = str(channel_id)
    if cid.startswith("-100"):
        c = cid[4:]
        return f"https://t.me/c/{c}/{msg_id}" if msg_id else f"https://t.me/c/{c}"
    c = cid.lstrip("@")
    return f"https://t.me/{c}/{msg_id}" if msg_id else f"https://t.me/{c}"

def source_msg_id(cache: dict):
    return cache.get("end_msg_id") or cache.get("image_msg_id")

# ============================================================
# WATERMARK (ported from AtlasMasterBot's services.py)
# ============================================================
# ============================================================
# FOOTER TEXT (active + history) — /wm command diye set/switch hoy
# ============================================================
_ACTIVE_FOOTER_TEXT_CACHE: dict = {}

async def footer_text_get_active() -> str:
    """Active footer text return kore (cache prefer, na thakle DB theke load)."""
    if _ACTIVE_FOOTER_TEXT_CACHE.get("text"):
        return _ACTIVE_FOOTER_TEXT_CACHE["text"]
    settings = await db_get_settings()
    txt = settings.get("footer_text") or "সেরা গাইডলাইনে গোছানো প্রস্তুতি-এটলাস(Whatsapp:01999681290)"
    _ACTIVE_FOOTER_TEXT_CACHE["text"] = txt
    return txt

async def footer_text_set_active(text: str):
    """Notun footer text active kore: settings e save + history e add + cache update."""
    _ACTIVE_FOOTER_TEXT_CACHE["text"] = text
    settings = await db_get_settings()
    settings["footer_text"] = text
    await db_save_settings(settings)
    await footer_history_add(text)

async def footer_history_add(text: str):
    """Footer history table e text add kore (duplicate hole just updated_at bump hoy)."""
    try:
        await _ensure_d1_table(
            "footer_history",
            "CREATE TABLE IF NOT EXISTS footer_history (text TEXT PRIMARY KEY, used_at INTEGER)"
        )
        import time as _time
        await d1_run(
            "INSERT INTO footer_history (text, used_at) VALUES (?1, ?2) "
            "ON CONFLICT(text) DO UPDATE SET used_at=excluded.used_at",
            [text, int(_time.time())]
        )
    except Exception as e:
        logger.warning(f"[FooterHistory] add warn: {e}")

async def footer_history_list(limit: int = 10) -> list:
    """Sob theke recent use kora footer text-gulor list dey (most recent first)."""
    try:
        await _ensure_d1_table(
            "footer_history",
            "CREATE TABLE IF NOT EXISTS footer_history (text TEXT PRIMARY KEY, used_at INTEGER)"
        )
        rows = await d1_select(f"SELECT text FROM footer_history ORDER BY used_at DESC LIMIT {int(limit)}")
        return [r["text"] for r in rows]
    except Exception as e:
        logger.warning(f"[FooterHistory] list warn: {e}")
        return []


def add_watermark_to_pdf(pdf_bytes: bytes, watermark_text: str, footer_text: str = None, title: str = None,
                          include_footer: bool = False) -> bytes:
    """Add a diagonal, semi-transparent text watermark to every page of a PDF,
    plus a small top-right 'ATLAS' tag.
    footer_text: jodi None hoy, active/default footer text (settings theke) use hoy.
    include_footer: 2026-08-23 FIX — /wm was auto-stamping a red-box footer on
    EVERY watermarked PDF (including plain /sheet output), even though the
    user only asked for the diagonal watermark. Footer is now a fully
    separate, opt-in feature (see /f command) and defaults to OFF here so
    /wm and every _apply_saved_watermark() caller only adds the watermark."""
    try:
        import io as _io
        import base64 as _b64_wm
        from pypdf import PdfReader, PdfWriter
        from reportlab.pdfgen import canvas
        from reportlab.lib.colors import Color

        # Footer text needs proper Bengali conjunct shaping (raqm) — reportlab's
        # native text drawing can't do this, so render it as a PIL image instead
        # (same technique used for slide generation elsewhere in this codebase).
        if include_footer and not footer_text:
            footer_text = _ACTIVE_FOOTER_TEXT_CACHE.get("text") or \
                "সেরা গাইডলাইনে গোছানো প্রস্তুতি-এটলাস(Whatsapp:01999681290)"

        def _render_footer_image(px_width: int, px_height: int) -> bytes:
            from PIL import Image as _PILImage, ImageDraw as _PILImageDraw, ImageFont as _PILImageFont, features as _PILFeatures
            base_dir = os.path.dirname(os.path.abspath(__file__))
            bold_path = os.path.join(base_dir, "fonts", "NotoSansBengali-Bold.ttf.b64")
            with open(bold_path, "r") as f:
                font_bytes = _b64_wm.b64decode(f.read())
            layout = _PILImageFont.Layout.RAQM if _PILFeatures.check("raqm") else _PILImageFont.Layout.BASIC
            img = _PILImage.new("RGB", (px_width, px_height), (255, 0, 0))
            draw = _PILImageDraw.Draw(img)
            font_size = int(px_height * 0.55)
            font = _PILImageFont.truetype(_io.BytesIO(font_bytes), font_size, layout_engine=layout)
            bbox = draw.textbbox((0, 0), footer_text, font=font)
            text_w = bbox[2] - bbox[0]
            while text_w > px_width * 0.96 and font_size > 6:
                font_size -= 1
                font = _PILImageFont.truetype(_io.BytesIO(font_bytes), font_size, layout_engine=layout)
                bbox = draw.textbbox((0, 0), footer_text, font=font)
                text_w = bbox[2] - bbox[0]
            text_h = bbox[3] - bbox[1]
            draw.text(((px_width - text_w) / 2 - bbox[0], (px_height - text_h) / 2 - bbox[1]),
                       footer_text, font=font, fill=(255, 255, 255))
            out = _io.BytesIO()
            img.save(out, format="PNG")
            return out.getvalue()

        reader = PdfReader(_io.BytesIO(pdf_bytes))
        writer = PdfWriter()

        for page in reader.pages:
            page_width = float(page.mediabox.width)
            page_height = float(page.mediabox.height)
            packet = _io.BytesIO()
            c = canvas.Canvas(packet, pagesize=(page_width, page_height))

            # Center diagonal watermark (bigger, scales a bit with page size)
            center_font_size = max(60, min(page_width, page_height) * 0.12)
            c.setFont("Helvetica-Bold", center_font_size)
            # 2026-11-25: tried solid light-gray (no alpha) and an
            # outline-only stroke to work around some viewers rendering
            # alpha-transparency too dark -- neither read as a proper
            # "behind the text" watermark on this PDF family (scanned/
            # photo-sourced pages, confirmed by the user: the whole page
            # is one image, not live text, so true under-the-text
            # placement is structurally impossible here regardless of
            # fill style -- over=False just hides it completely instead).
            # Reverted to the original alpha-transparency approach per
            # explicit user request, accepting that some viewers (Google
            # Docs viewer, CamScanner) render it somewhat darker than
            # reportlab itself does.
            c.setFillColor(Color(0, 0, 0, alpha=0.10))
            c.saveState()
            c.translate(page_width / 2, page_height / 2)
            c.rotate(45)
            c.drawCentredString(0, 0, watermark_text)
            c.restoreState()

            # Footer: red bg box with white bold Bengali text, bottom of page
            # (opt-in only now — see include_footer param docstring above)
            if include_footer:
                footer_box_h = min(page_width, page_height) * 0.035
                c.setFillAlpha(1.0)
                c.setStrokeAlpha(1.0)
                try:
                    px_scale = 4  # render at higher res for crisp text
                    footer_png = _render_footer_image(int(page_width * px_scale), int(footer_box_h * px_scale))
                    from reportlab.lib.utils import ImageReader
                    c.setFillColorRGB(1, 0, 0)
                    c.rect(0, 0, page_width, footer_box_h, fill=1, stroke=0)
                    c.drawImage(ImageReader(_io.BytesIO(footer_png)), 0, 0,
                                width=page_width, height=footer_box_h, mask=None,
                                preserveAspectRatio=False)
                except Exception as fe:
                    logger.warning(f"[Watermark] footer image render failed, falling back to plain box: {fe}")
                    c.setFillColor(Color(1, 0, 0, alpha=1.0))
                    c.rect(0, 0, page_width, footer_box_h, fill=1, stroke=0)

            c.save()
            packet.seek(0)
            overlay = PdfReader(packet)
            # 2026-11-25 FIX: pypdf 7.0.0 removed merge_page()/replace_contents()
            # on a page still owned by `reader` -- the page must be attached to
            # `writer` FIRST (add_page returns writer's own copy of the page),
            # then merge the overlay onto that writer-owned copy.
            #
            # 2026-11-25 FIX #2 (tried, reverted): over=False put the
            # watermark fully BEHIND the original page content, which hid
            # it completely on PDFs that have their own opaque/white page
            # background beneath the visible text (common on scanned or
            # print-sourced PDFs) -- reported as "watermark not showing at
            # all" after switching to over=False. Back to over=True (drawn
            # on top), relying on the light solid-gray fill color (not
            # alpha) from the FIX above to keep it subtle without
            # overpowering the page's own text.
            written_page = writer.add_page(page)
            written_page.merge_page(overlay.pages[0], over=True)
            # Free this page's overlay canvas/packet/reader before the next
            # page -- on a large multi-page PDF these otherwise pile up as
            # live references (each holds its own reportlab buffer +
            # PdfReader), adding to peak RSS alongside the source PDF and
            # the writer's growing output.
            del packet, overlay, c

        buf = _io.BytesIO()
        try:
            if reader.metadata:
                writer.add_metadata(reader.metadata)
            if title:
                writer.add_metadata({"/Title": title})
        except Exception as me:
            logger.warning(f"[Watermark] metadata copy failed: {me}")
        writer.write(buf)
        return buf.getvalue()
    except Exception as e:
        logger.error(f"[Watermark] error: {e}")
        return pdf_bytes


def remove_watermark_from_pdf(pdf_bytes: bytes, watermark_text: str = None) -> bytes:
    """Watermark remove kore PDF theke, 2-stage pipeline diye (both free/OSS,
    battle-tested libs — qpdf-backed pikepdf for safe low-level content-stream
    rewriting, PyMuPDF for geometry-aware text/image redaction):

    Stage A (pikepdf, qpdf engine) — content-stream token-level scrub:
      - Prarombhik/cq 'gs' operator diye set kora low-opacity ExtGState
        (ca/CA < ~0.6) wala drawing block gulo surgically kete fela hoy.
        Eta watermark-er sob theke common signature (semi-transparent
        diagonal text/image), ar page-er normal content-e kokhono eto kom
        alpha use hoy na — tai false-positive risk kom.
      - PDF-er /Watermark subtype annotation gulo (Acrobat/Word-generated
        watermark) soja delete kora hoy.

    Stage B (PyMuPDF) — geometry/text based cleanup:
      - watermark_text dile: exact sheI text-er shob occurrence
        (rotated/diagonal soho — PyMuPDF rotation-aware search kore)
        redact kore mucha hoy, including underlying image pixels jodi thake.
      - watermark_text na dile: proper-token-parsed re-scan kore bad soja
        gele bade jawa kono leftover low-alpha ExtGState clean kora hoy.

    Kono stage fail korleo pipeline thamena — jeta success hoy sheta apply
    hoy, r pura process fail korle original bytes fail-safe hisebe
    ferot jay (kokhono crash/corrupt file dey na)."""
    import io as _io

    working = pdf_bytes

    # ---------- Stage A: pikepdf (qpdf) content-stream + annotation scrub ----------
    try:
        import pikepdf
        from pikepdf import Pdf, Name

        pdf = Pdf.open(_io.BytesIO(working))

        for page in pdf.pages:
            # Drop Acrobat/Word-native watermark annotations outright.
            if "/Annots" in page:
                try:
                    keep = [a for a in page.Annots
                            if str(a.get("/Subtype", "")) != "/Watermark"]
                    if len(keep) != len(page.Annots):
                        page.Annots = pdf.make_indirect(keep)
                except Exception:
                    pass

            # Identify ExtGState names with low fill/stroke alpha (ca/CA).
            low_alpha_gs = set()
            try:
                resources = page.get("/Resources", {})
                extgstates = resources.get("/ExtGState", {}) if resources else {}
                for gs_name, gs_obj in (extgstates.items() if extgstates else []):
                    ca = gs_obj.get("/ca")
                    CA = gs_obj.get("/CA")
                    alpha_vals = [float(v) for v in (ca, CA) if v is not None]
                    if alpha_vals and min(alpha_vals) < 0.6:
                        low_alpha_gs.add(str(gs_name).lstrip("/"))
            except Exception:
                pass

            if not low_alpha_gs:
                continue

            try:
                raw = page.get("/Contents", None)
                content_bytes = pikepdf.parse_content_stream(page)
            except Exception:
                content_bytes = None

            if content_bytes is None:
                continue

            try:
                new_ops = []
                depth_skip = 0
                for operands, operator in content_bytes:
                    op_str = str(operator)
                    if op_str == "gs" and operands and str(operands[0]).lstrip("/") in low_alpha_gs:
                        depth_skip += 1
                        continue
                    if depth_skip > 0:
                        if op_str == "q":
                            depth_skip += 1
                            continue
                        if op_str == "Q":
                            depth_skip -= 1
                            continue
                        continue  # swallow every op belonging to the low-alpha block
                    new_ops.append((operands, operator))

                new_stream = pikepdf.unparse_content_stream(new_ops)
                page.Contents = pdf.make_stream(new_stream)
            except Exception as ce:
                logger.warning(f"[DeWatermark] pikepdf content scrub skipped: {ce}")

        buf = _io.BytesIO()
        pdf.save(buf)
        working = buf.getvalue()
        pdf.close()
    except Exception as e:
        logger.warning(f"[DeWatermark] pikepdf stage skipped/failed, continuing: {e}")

    # ---------- Stage B: PyMuPDF geometry/text-based redaction ----------
    try:
        import pymupdf as fitz
    except Exception:
        try:
            import fitz  # older import name fallback
        except Exception as ie:
            logger.error(f"[DeWatermark] PyMuPDF not available, returning pikepdf-stage result: {ie}")
            return working

    try:
        doc = fitz.open(stream=working, filetype="pdf")

        any_text_page = False
        for page in doc:
            if page.get_text().strip():
                any_text_page = True
            if watermark_text:
                try:
                    rects = page.search_for(watermark_text, quads=False)
                except Exception:
                    rects = []
                for r in rects:
                    page.add_redact_annot(r, fill=None)
                if rects:
                    page.apply_redactions(images=fitz.PDF_REDACT_IMAGE_NONE)

        out = doc.tobytes(garbage=4, deflate=True, clean=True)
        doc.close()

        # Stage C auto-fallback: if NO page in this PDF has extractable
        # text, Stages A/B were no-ops by definition (nothing to redact/
        # scrub) -- this is the "watermark baked into a scanned image"
        # case, so hand off to the pixel-level cleaner automatically.
        if not any_text_page:
            try:
                return remove_baked_watermark_from_scanned_pdf(out)
            except Exception as be:
                logger.warning(f"[DeWatermark] Stage C fallback failed, returning Stage A/B result: {be}")
                return out

        return out
    except Exception as e:
        logger.error(f"[DeWatermark] PyMuPDF stage error, returning pikepdf-stage result: {e}")
        return working


def _desaturate_watermark_tint(png_bytes: bytes, tint_threshold: int = 5) -> bytes:
    """Pixel-level fallback for watermarks BAKED directly into a scanned/
    rendered page image (no separate PDF text/vector object exists to
    redact — common with 'EducationBlog24'-style stamped study-material
    PDFs). Hybrid 3-step cleanup, tuned + visually verified on a real
    sample (color fully gone, zero character damage):

    1) Detect the watermark's reddish color-cast (R channel notably above
       G/B — the near-universal tint for this watermark class).
    2) Detect real text/content as dark-neutral pixels (low luma, R≈G≈B)
       and build a generous protective buffer around it (dilated — err on
       the side of protecting letters). Any watermark pixel inside this
       buffer is only DESATURATED (R pulled down to min(G,B)) — never
       inpainted, since inpainting directly over/beside letter strokes
       was tested and found to smudge them.
    3) Watermark pixels clearly away from any text ARE inpainted
       (cv2.INPAINT_TELEA) using surrounding background pixels — this is
       what makes the watermark's shape disappear almost entirely in open
       areas, instead of just losing its color.
    Finally a mild contrast boost sharpens real text and pushes any
    remaining faint residue closer to white.

    Deliberately conservative near text: real letters are never touched by
    inpainting, only by the harmless desaturation step. Pure PIL/numpy/
    OpenCV — no paid API, no AI inpainting service, fully offline."""
    from PIL import Image as _PILImage, ImageEnhance as _ImageEnhance
    import numpy as _np
    import cv2 as _cv2

    img = _PILImage.open(io.BytesIO(png_bytes)).convert("RGB")
    arr = _np.array(img)
    R = arr[..., 0].astype(_np.int16)
    G = arr[..., 1].astype(_np.int16)
    B = arr[..., 2].astype(_np.int16)

    excess_r = _np.clip(R - _np.minimum(G, B), 0, None)
    wm_mask = excess_r > tint_threshold

    luma = (R + G + B) / 3
    is_dark_neutral = (luma < 150) & (_np.abs(R - G) < 15) & (_np.abs(G - B) < 15)
    text_buffer = _cv2.dilate(
        is_dark_neutral.astype(_np.uint8), _np.ones((9, 9), _np.uint8), iterations=4
    ).astype(bool)

    near_text_mask = wm_mask & text_buffer
    safe_inpaint_mask = wm_mask & (~text_buffer)

    out = arr.copy().astype(_np.float64)
    minGB = _np.minimum(G, B).astype(_np.float64)
    out[..., 0] = _np.where(near_text_mask, minGB, out[..., 0])

    # Residual-ghost pass: desaturating only removes the red tint, leaving a
    # faint gray silhouette of the watermark wherever it sits over/near text
    # (near_text_mask) since those pixels are deliberately skipped by
    # inpainting. Any such pixel that ISN'T actual dark letter-ink
    # (is_dark_neutral) is pushed toward white in proportion to how light it
    # already is, erasing the silhouette while leaving real strokes (which
    # are much darker) essentially untouched.
    ghost_only = near_text_mask & (~is_dark_neutral)
    g_luma = (out[..., 0] + out[..., 1] + out[..., 2]) / 3
    brighten_factor = _np.clip((g_luma - 130) / (240 - 130), 0, 1) ** 0.6
    for c in range(3):
        ch = out[..., c]
        out[..., c] = ch + (255 - ch) * brighten_factor * ghost_only

    out = _np.clip(out, 0, 255).astype(_np.uint8)
    inpaint_mask_u8 = (safe_inpaint_mask.astype(_np.uint8)) * 255
    out = _cv2.inpaint(out, inpaint_mask_u8, inpaintRadius=4, flags=_cv2.INPAINT_TELEA)

    pil_out = _PILImage.fromarray(out)
    # Extra brightness pass: the residual ghost that survives the steps above
    # is a light gray smudge (no red left in it), so pushing overall page
    # brightness up fades it further toward white; real text stays dark
    # enough to stay fully readable. Tested on real sample at this level.
    pil_out = _ImageEnhance.Brightness(pil_out).enhance(1.3)
    pil_out = _ImageEnhance.Contrast(pil_out).enhance(1.05)

    buf = io.BytesIO()
    pil_out.save(buf, format="PNG")
    return buf.getvalue()


def remove_baked_watermark_from_scanned_pdf(pdf_bytes: bytes, dpi: int = 150) -> bytes:
    """Stage C fallback — for PDFs where each page is a single scanned/
    rendered image with NO extractable text (verified via page.get_text()
    being empty), so remove_watermark_from_pdf()'s text/vector-based
    stages are no-ops. Re-rasterizes each page, runs
    _desaturate_watermark_tint on the pixels, and rebuilds the PDF from
    the cleaned images. Only applied when a page is confirmed image-only,
    to avoid unnecessarily re-rasterizing (and quality-degrading) normal
    text-based PDFs. Fail-safe: any error returns the original bytes."""
    try:
        import pymupdf as fitz
    except Exception:
        try:
            import fitz
        except Exception as ie:
            logger.error(f"[DeWatermark/Baked] PyMuPDF not available: {ie}")
            return pdf_bytes

    try:
        src = fitz.open(stream=pdf_bytes, filetype="pdf")
        out_doc = fitz.open()

        for page in src:
            has_text = bool(page.get_text().strip())
            if not has_text and page.get_images():
                # Image-only page -> rasterize, clean, re-embed
                pix = page.get_pixmap(dpi=dpi)
                png_bytes = pix.tobytes("png")
                cleaned_png = _desaturate_watermark_tint(png_bytes)

                rect = page.rect
                new_page = out_doc.new_page(width=rect.width, height=rect.height)
                new_page.insert_image(rect, stream=cleaned_png)
            else:
                # Has real text/vector content -> copy page as-is (no
                # lossy re-rasterization of genuine text-based pages)
                out_doc.insert_pdf(src, from_page=page.number, to_page=page.number)

        buf = out_doc.tobytes(garbage=4, deflate=True)
        out_doc.close()
        src.close()
        return buf
    except Exception as e:
        logger.error(f"[DeWatermark/Baked] error: {e}")
        return pdf_bytes


class WatermarkCancelled(Exception):
    """Raised by remove_watermark_from_pdf_paged when cancel_cb() returns
    True between pages — fail-safe, never leaves a half-written buffer
    behind (caller decides what to do, e.g. drop the partial job)."""
    pass


def remove_watermark_from_pdf_paged(pdf_bytes: bytes, watermark_text: str = None,
                                     page_indices: list = None,
                                     progress_cb=None, cancel_cb=None,
                                     cache_get_cb=None, cache_put_cb=None,
                                     extract_only: bool = False) -> bytes:
    """Page-by-page variant of remove_watermark_from_pdf(), for live
    dashboards (/dwm, /dwt). Same 3-stage pipeline (pikepdf content-stream
    scrub -> PyMuPDF text/geometry redaction -> per-page baked/scanned
    pixel cleanup), but walks it ONE PAGE AT A TIME so the caller can
    report {done}/{total} progress + ETA and support mid-job cancellation.

    page_indices: 0-based page numbers to process (/dwt); other pages are
        left byte-identical. None = every page (/dwm default).
    progress_cb(done, total, page_no_1based, stage): called after each
        per-page step finishes (stage is "stageA" or "stageB").
    cancel_cb(): called between pages/stages; if it returns True, raises
        WatermarkCancelled immediately (no corrupt/partial file returned).

    cache_get_cb(page_idx) -> single-page PDF bytes (already de-watermarked)
        or None: checked BEFORE processing each target page; a hit skips
        both stage A and stage B for that page entirely.
    cache_put_cb(page_idx, single_page_pdf_bytes): called right after a
        page is freshly processed (cache miss), so the caller can persist
        it for next time. Never called on a cache hit.
    extract_only: if True, the returned PDF contains ONLY the pages in
        page_indices (in that order), not the full original document with
        the rest left untouched. Ignored when page_indices is None.
    """
    import io as _io
    import pikepdf

    try:
        import pymupdf as fitz
    except Exception:
        import fitz  # older import name fallback

    # ---------- Stage A: pikepdf (qpdf) content-stream + annotation scrub, per page ----------
    pdf = pikepdf.Pdf.open(_io.BytesIO(pdf_bytes))
    total_pages = len(pdf.pages)
    targets = set(page_indices) if page_indices is not None else set(range(total_pages))
    total = len(targets) or 1
    done = 0

    # Pages already de-watermarked in an earlier run (same file_unique_id +
    # same watermark_text/range mode) come back pre-cleaned as single-page
    # PDF bytes -- skip stage A/B entirely for those and splice them in
    # afterwards, instead of re-running the (expensive) scrub+redact work.
    cache_hits = {}
    if cache_get_cb:
        for idx in list(targets):
            try:
                hit = cache_get_cb(idx)
            except Exception:
                hit = None
            if hit:
                cache_hits[idx] = hit

    stageA_targets = targets - set(cache_hits)

    for idx, page in enumerate(pdf.pages):
        if idx not in stageA_targets:
            continue
        if cancel_cb and cancel_cb():
            pdf.close()
            raise WatermarkCancelled()

        if "/Annots" in page:
            try:
                keep = [a for a in page.Annots
                        if str(a.get("/Subtype", "")) != "/Watermark"]
                if len(keep) != len(page.Annots):
                    page.Annots = pdf.make_indirect(keep)
            except Exception:
                pass

        low_alpha_gs = set()
        try:
            resources = page.get("/Resources", {})
            extgstates = resources.get("/ExtGState", {}) if resources else {}
            for gs_name, gs_obj in (extgstates.items() if extgstates else []):
                ca = gs_obj.get("/ca")
                CA = gs_obj.get("/CA")
                alpha_vals = [float(v) for v in (ca, CA) if v is not None]
                if alpha_vals and min(alpha_vals) < 0.6:
                    low_alpha_gs.add(str(gs_name).lstrip("/"))
        except Exception:
            pass

        if low_alpha_gs:
            try:
                content_bytes = pikepdf.parse_content_stream(page)
                new_ops = []
                depth_skip = 0
                for operands, operator in content_bytes:
                    op_str = str(operator)
                    if op_str == "gs" and operands and str(operands[0]).lstrip("/") in low_alpha_gs:
                        depth_skip += 1
                        continue
                    if depth_skip > 0:
                        if op_str == "q":
                            depth_skip += 1
                            continue
                        if op_str == "Q":
                            depth_skip -= 1
                            continue
                        continue
                    new_ops.append((operands, operator))
                new_stream = pikepdf.unparse_content_stream(new_ops)
                page.Contents = pdf.make_stream(new_stream)
            except Exception as ce:
                logger.warning(f"[DeWatermark/paged] pikepdf scrub skipped p{idx+1}: {ce}")

        done += 1
        if progress_cb:
            try:
                progress_cb(done, total, idx + 1, "stageA")
            except Exception:
                pass

    # Cache hits count toward progress too (as instant "stageA" completions)
    # so the dashboard's done/total still reaches `total` correctly.
    for idx in cache_hits:
        done += 1
        if progress_cb:
            try:
                progress_cb(done, total, idx + 1, "stageA")
            except Exception:
                pass

    buf = _io.BytesIO()
    pdf.save(buf)
    working = buf.getvalue()
    pdf.close()

    # ---------- Stage B + per-page Stage C: PyMuPDF text redaction + baked-image cleanup ----------
    doc = fitz.open(stream=working, filetype="pdf")
    stageB_targets = targets - set(cache_hits)
    done = len(cache_hits)  # cache hits already "done" from stage A's perspective
    for pno in range(len(doc)):
        if pno not in stageB_targets:
            continue
        if cancel_cb and cancel_cb():
            doc.close()
            raise WatermarkCancelled()

        page = doc[pno]
        has_text = bool(page.get_text().strip())

        if watermark_text and has_text:
            try:
                rects = page.search_for(watermark_text, quads=False)
            except Exception:
                rects = []
            for r in rects:
                page.add_redact_annot(r, fill=None)
            if rects:
                page.apply_redactions(images=fitz.PDF_REDACT_IMAGE_NONE)

        if not has_text and page.get_images():
            # Fully image-only (scanned) page -- clean the pixels in place
            # rather than rebuilding the whole document, so every other
            # (untouched) page's bytes stay exactly as they were.
            # RAM safety: lower dpi automatically once the job is large, so
            # per-page decoded-bitmap peak stays bounded regardless of how
            # many total pages are in the run.
            _dpi = 150 if total <= 30 else (120 if total <= 80 else 100)
            try:
                pix = page.get_pixmap(dpi=_dpi)
                png_bytes = pix.tobytes("png")
                pix = None
                cleaned_png = _desaturate_watermark_tint(png_bytes)
                png_bytes = None
                rect = page.rect
                page.insert_image(rect, stream=cleaned_png)
                cleaned_png = None
            except Exception as be:
                logger.warning(f"[DeWatermark/paged] baked-cleanup failed p{pno+1}: {be}")
            import gc as _gc
            _gc.collect()
        elif has_text and page.get_images(full=True):
            # BUGFIX (2026-12-08): this branch used to not exist at all --
            # only fully image-only pages got baked-watermark cleanup, so
            # generic /dwm (no watermark_text arg) did NOTHING visible on
            # any page that also has real body text, which is the common
            # case (actual document content + a background/baked watermark
            # image). Stage A above only catches low-alpha ExtGState
            # watermarks, and the earlier text-search redaction needs an
            # explicit watermark_text string -- neither fires here.
            # Clean each embedded image XObject's OWN pixels directly and
            # swap it back in via replace_image (same bbox/rotation/z-order,
            # page layout untouched) -- never rasterize the whole page,
            # which would bake the vector text into a flat image and make
            # it unselectable/unsearchable.
            try:
                for img_info in page.get_images(full=True):
                    xref = img_info[0]
                    try:
                        pix = fitz.Pixmap(doc, xref)
                        if pix.n - pix.alpha >= 4:  # CMYK etc -> convert to RGB first
                            pix = fitz.Pixmap(fitz.csRGB, pix)
                        png_bytes = pix.tobytes("png")
                        pix = None
                        cleaned_png = _desaturate_watermark_tint(png_bytes)
                        png_bytes = None
                        page.replace_image(xref, stream=cleaned_png)
                        cleaned_png = None
                    except Exception as ie:
                        logger.warning(f"[DeWatermark/paged] xobject clean skipped p{pno+1} xref{xref}: {ie}")
            except Exception as be:
                logger.warning(f"[DeWatermark/paged] mixed-page baked-cleanup failed p{pno+1}: {be}")
            import gc as _gc
            _gc.collect()

        if cache_put_cb:
            try:
                single_buf = _io.BytesIO()
                single_doc = fitz.open()
                single_doc.insert_pdf(doc, from_page=pno, to_page=pno)
                single_doc.save(single_buf, garbage=4, deflate=True, clean=True)
                single_doc.close()
                cache_put_cb(pno, single_buf.getvalue())
            except Exception as pe:
                logger.warning(f"[DeWatermark/paged] cache_put skipped p{pno+1}: {pe}")

        done += 1
        if progress_cb:
            try:
                progress_cb(done, total, pno + 1, "stageB")
            except Exception:
                pass

    # Splice cache-hit pages (fully pre-cleaned single-page PDFs from an
    # earlier run) back into the working document at their original index,
    # replacing the byte-identical-but-still-watermarked page that's there.
    for idx, hit_bytes in cache_hits.items():
        try:
            hit_doc = fitz.open(stream=hit_bytes, filetype="pdf")
            doc.delete_page(idx)
            doc.insert_pdf(hit_doc, start_at=idx)
            hit_doc.close()
        except Exception as se:
            logger.warning(f"[DeWatermark/paged] cache splice failed p{idx+1}: {se}")
        if progress_cb:
            try:
                progress_cb(done, total, idx + 1, "stageB")
            except Exception:
                pass

    if extract_only and page_indices is not None:
        # Keep ONLY the requested pages, in the order given, dropping
        # everything else -- used by /dwm when a specific range was asked
        # for, instead of returning the whole document with just those
        # pages cleaned.
        keep_sorted = sorted(set(page_indices))
        drop = [p for p in range(len(doc)) if p not in keep_sorted]
        if drop:
            doc.delete_pages(drop)
        if len(keep_sorted) > 1 and page_indices != keep_sorted:
            # Re-order to match the user's exact requested sequence
            # (delete_pages already sorted ascending above; select() can
            # reorder/duplicate pages freely).
            remap = {orig: new for new, orig in enumerate(keep_sorted)}
            doc.select([remap[p] for p in page_indices])

    out = doc.tobytes(garbage=4, deflate=True, clean=True)
    doc.close()
    return out


def _render_bg_text_box_image(text: str, px_width: int, px_height: int,
                               bg_rgb: tuple, fg_rgb: tuple = (255, 255, 255)) -> bytes:
    """Shared helper for /h and /f: renders `text` centered on a solid-color
    box as a PNG (proper Bengali conjunct shaping via raqm/PIL, same
    technique as the watermark footer) so it can be drawn onto a PDF page
    with reportlab's drawImage."""
    import io as _io
    import base64 as _b64
    from PIL import Image as _PILImage, ImageDraw as _PILImageDraw, ImageFont as _PILImageFont, features as _PILFeatures
    base_dir = os.path.dirname(os.path.abspath(__file__))
    bold_path = os.path.join(base_dir, "fonts", "NotoSansBengali-Bold.ttf.b64")
    with open(bold_path, "r") as f:
        font_bytes = _b64.b64decode(f.read())
    layout = _PILImageFont.Layout.RAQM if _PILFeatures.check("raqm") else _PILImageFont.Layout.BASIC
    img = _PILImage.new("RGB", (px_width, px_height), bg_rgb)
    draw = _PILImageDraw.Draw(img)
    font_size = int(px_height * 0.55)
    font = _PILImageFont.truetype(_io.BytesIO(font_bytes), font_size, layout_engine=layout)
    bbox = draw.textbbox((0, 0), text, font=font)
    text_w = bbox[2] - bbox[0]
    while text_w > px_width * 0.96 and font_size > 6:
        font_size -= 1
        font = _PILImageFont.truetype(_io.BytesIO(font_bytes), font_size, layout_engine=layout)
        bbox = draw.textbbox((0, 0), text, font=font)
        text_w = bbox[2] - bbox[0]
    text_h = bbox[3] - bbox[1]
    draw.text(((px_width - text_w) / 2 - bbox[0], (px_height - text_h) / 2 - bbox[1]),
               text, font=font, fill=fg_rgb)
    out = _io.BytesIO()
    img.save(out, format="PNG")
    return out.getvalue()


def add_header_box_to_pdf(pdf_bytes: bytes, name_text: str) -> bytes:
    """/h (name) — full-width GREEN bg box at the very TOP of every page,
    WHITE bold Bengali/English text centered in it."""
    try:
        import io as _io
        from pypdf import PdfReader, PdfWriter
        from reportlab.pdfgen import canvas
        from reportlab.lib.utils import ImageReader

        reader = PdfReader(_io.BytesIO(pdf_bytes))
        writer = PdfWriter()
        GREEN = (0, 128, 0)  # solid green bg, per spec ("pure green bg box")

        for page in reader.pages:
            page_width = float(page.mediabox.width)
            page_height = float(page.mediabox.height)
            packet = _io.BytesIO()
            c = canvas.Canvas(packet, pagesize=(page_width, page_height))

            box_h = min(page_width, page_height) * 0.035
            try:
                px_scale = 4
                box_png = _render_bg_text_box_image(
                    name_text, int(page_width * px_scale), int(box_h * px_scale),
                    bg_rgb=GREEN, fg_rgb=(255, 255, 255)
                )
                c.setFillColorRGB(0, 128 / 255, 0)
                c.rect(0, page_height - box_h, page_width, box_h, fill=1, stroke=0)
                c.drawImage(ImageReader(_io.BytesIO(box_png)), 0, page_height - box_h,
                            width=page_width, height=box_h, mask=None,
                            preserveAspectRatio=False)
            except Exception as be:
                logger.error(f"[Header] box image render failed, falling back to plain box: {type(be).__name__}: {be}", exc_info=True)
                c.setFillColorRGB(0, 128 / 255, 0)
                c.rect(0, page_height - box_h, page_width, box_h, fill=1, stroke=0)

            c.save()
            packet.seek(0)
            overlay = PdfReader(packet)
            # 2026-11-25 FIX: pypdf 7.0.0 removed merge_page()/replace_contents()
            # on a page still owned by `reader` -- attach to `writer` first.
            written_page = writer.add_page(page)
            written_page.merge_page(overlay.pages[0])
            del packet, overlay, c  # free per-page overlay buffers before next page

        buf = _io.BytesIO()
        try:
            if reader.metadata:
                writer.add_metadata(reader.metadata)
        except Exception as me:
            logger.warning(f"[Header] metadata copy failed: {me}")
        writer.write(buf)
        return buf.getvalue()
    except Exception as e:
        logger.error(f"[Header] error: {e}")
        return pdf_bytes


def add_footer_box_to_pdf(pdf_bytes: bytes, footer_text: str) -> bytes:
    """/f (name) — the standalone footer feature, split out of /wm so it's
    opt-in only. Same visual as the old auto-attached watermark footer
    (red bg box, bottom of page, white bold text) but now only applied
    when the user explicitly runs /f."""
    try:
        import io as _io
        from pypdf import PdfReader, PdfWriter
        from reportlab.pdfgen import canvas
        from reportlab.lib.utils import ImageReader

        reader = PdfReader(_io.BytesIO(pdf_bytes))
        writer = PdfWriter()
        RED = (255, 0, 0)

        for page in reader.pages:
            page_width = float(page.mediabox.width)
            page_height = float(page.mediabox.height)
            packet = _io.BytesIO()
            c = canvas.Canvas(packet, pagesize=(page_width, page_height))

            box_h = min(page_width, page_height) * 0.035
            try:
                px_scale = 4
                box_png = _render_bg_text_box_image(
                    footer_text, int(page_width * px_scale), int(box_h * px_scale),
                    bg_rgb=RED, fg_rgb=(255, 255, 255)
                )
                c.setFillColorRGB(1, 0, 0)
                c.rect(0, 0, page_width, box_h, fill=1, stroke=0)
                c.drawImage(ImageReader(_io.BytesIO(box_png)), 0, 0,
                            width=page_width, height=box_h, mask=None,
                            preserveAspectRatio=False)
            except Exception as fe:
                logger.error(f"[Footer] box image render failed, falling back to plain box: {type(fe).__name__}: {fe}", exc_info=True)
                c.setFillColorRGB(1, 0, 0)
                c.rect(0, 0, page_width, box_h, fill=1, stroke=0)

            c.save()
            packet.seek(0)
            overlay = PdfReader(packet)
            # 2026-11-25 FIX: pypdf 7.0.0 removed merge_page()/replace_contents()
            # on a page still owned by `reader` -- attach to `writer` first.
            written_page = writer.add_page(page)
            written_page.merge_page(overlay.pages[0])
            del packet, overlay, c  # free per-page overlay buffers before next page

        buf = _io.BytesIO()
        try:
            if reader.metadata:
                writer.add_metadata(reader.metadata)
        except Exception as me:
            logger.warning(f"[Footer] metadata copy failed: {me}")
        writer.write(buf)
        return buf.getvalue()
    except Exception as e:
        logger.error(f"[Footer] error: {e}")
        return pdf_bytes

