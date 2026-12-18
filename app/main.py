import ast  # literal_eval repairs stringified formats from scrape-fallback variants
import concurrent.futures
import contextlib
import functools
import hashlib
import html
import importlib
import json
import logging
import os
import queue
import random
import re
import secrets
import shutil
import smtplib
import socket
import sqlite3
import subprocess
import sys
import threading
import time
import traceback
import urllib.parse
import urllib.request
from collections import deque
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo
from email.mime.text import MIMEText
from email.utils import make_msgid
from pathlib import Path

from flask import Flask, Response, jsonify, redirect, render_template, request, send_file, session, url_for
from yt_dlp import YoutubeDL
from yt_dlp.utils import LazyList, PagedList  # extractor info dicts hold formats/entries lazily
# The Python API expects an ImpersonateTarget object (not a raw string) for the
# "impersonate" param — yt-dlp's CLI does this conversion itself, but the
# YoutubeDL(params) constructor does not. Same import path the CLI uses.
from yt_dlp.networking.impersonate import ImpersonateTarget

APP_VERSION = "1.15.3"
# Wall-clock time the process started; used to report uptime in the UI.
START_TIME = time.time()
DATA_DIR = Path(os.getenv("DATA_DIR", "/data"))
VIDEO_DIR = DATA_DIR / "videos"
DB_PATH = DATA_DIR / "archive.db"
# Env vars provide *initial defaults only*; once the settings table holds a
# value, it is the source of truth at runtime (B3).
LOG_LEVEL_DEFAULT = os.getenv("LOG_LEVEL", "INFO").upper()
# How often the worker re-checks the paused flag while paused.
PAUSE_POLL_SECONDS = 30
# Web UI password (B3/C7). Required: the app refuses to start without it.
WEB_PASSWORD = os.getenv("WEB_PASSWORD", "")
# Placeholder/example passwords that must never be used in production. If the
# configured password is one of these, refuse to start — we don't want an
# easily-guessed interface left exposed (C7 hardening).
PLACEHOLDER_PASSWORDS = {"change-me", "changeme", "password", "123456"}
# Login throttling (in-memory; resets on restart).
LOGIN_MAX_FAILURES = 5
LOGIN_LOCKOUT_SECONDS = 60
TZ = timezone.utc

logging.basicConfig(
    level=LOG_LEVEL_DEFAULT,
    format="%(asctime)s %(levelname)s %(message)s",
)
log = logging.getLogger("yt-archiver")

# ---------------------------------------------------------------------------
# Live log streaming for the web UI's Logs tab. A custom handler mirrors every
# formatted record into a bounded ring buffer (recent history) and fans it out
# to any connected Server-Sent-Events subscribers. It is attached to the root
# logger so it sees the app, yt-dlp and request logs alike, and is gated by the
# same level the user configures (see apply_log_level).
# ---------------------------------------------------------------------------
LOG_BUFFER_MAX = 500
log_buffer = deque(maxlen=LOG_BUFFER_MAX)
log_buffer_lock = threading.Lock()
log_subscribers = []
log_subscribers_lock = threading.Lock()


class _StreamLogHandler(logging.Handler):
    def emit(self, record):
        try:
            line = self.format(record)
        except Exception:
            return
        with log_buffer_lock:
            log_buffer.append(line)
        with log_subscribers_lock:
            for q in log_subscribers:
                try:
                    q.put_nowait(line)
                except queue.Full:
                    pass


_stream_handler = _StreamLogHandler()
_stream_handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
logging.getLogger().addHandler(_stream_handler)


def _env_int(name, default):
    # A10: a malformed env value must not crash startup — fall back to the
    # default and warn instead of raising at import time.
    raw = os.getenv(name)
    if raw is None or raw.strip() == "":
        return default
    try:
        return int(raw)
    except ValueError:
        log.warning("Ignoring invalid integer for %s=%r; using %d", name, raw, default)
        return default


POLL_MINUTES_DEFAULT = max(1, _env_int("POLL_MINUTES", 30))
# Initial default only; the settings table is the source of truth at runtime.
TIMEZONE_DEFAULT = os.getenv("TIMEZONE", "UTC")

# ---------------------------------------------------------------------------
# Scheduling: refresh cycles run either on a fixed interval (poll_minutes, the
# original behaviour) or at explicit wall-clock times on selected weekdays,
# interpreted in a user-selected IANA timezone. The timezone also drives the
# live clock and "next run" times shown on the Status tab. The schedule is
# re-read while the worker waits, so Settings-tab edits apply without a
# restart.
# ---------------------------------------------------------------------------
SCHEDULE_MODES = ("interval", "daily")
DAY_NAMES = {"mon": 1, "tue": 2, "wed": 3, "thu": 4, "fri": 5, "sat": 6, "sun": 7}
# The worker waits in bounded chunks so timezone/schedule edits take effect
# without restarting.
SCHEDULE_TICK_SECONDS = 60
# Sleep chunk when nothing at all is scheduled (daily mode, no days/times).
IDLE_SCHEDULE_SLEEP = 300
# Local wall-clock start of the most recent scheduled cycle; the interval
# schedule anchors on it so runs stay evenly spaced. In-memory on purpose: a
# restart re-runs immediately, matching the previous behaviour.
last_scheduled_run = None
# Result of the most recent completed sync cycle, kept in memory so the Status
# tab can show a short "last run" summary (when it ran, how long it took, and
# which channels got new videos). In-memory on purpose, matching last_scheduled_run.
last_cycle = None
last_cycle_lock = threading.Lock()

# --- Sync-worker survivability ---------------------------------------------
# The worker runs as ONE daemon thread started exactly once at startup. An
# exception that escapes its loop body therefore kills every future scheduled
# cycle while the HTTP server keeps serving, and the Logs tab stays empty
# because the traceback reaches only the process' stderr. So the loop body is
# guarded (see worker()): a fault is logged through the app logger, counted,
# and backed off; after this many consecutive failing ticks a CRITICAL line
# names that cycles have stopped being scheduled.
WORKER_FAULT_CRITICAL_AFTER = 6
WORKER_FAULT_SLEEP_BASE = 15
WORKER_FAULT_SLEEP_MAX = 900
worker_faults = {"n": 0}
# Last state the "nothing is scheduled / paused" notices logged, so the worker
# can explain a silent gap once per state instead of every sleep chunk.
schedule_notice = {"key": ""}

# ---------------------------------------------------------------------------
# Anti-detection: a consistent identity, human-like pacing, rate-limit handling
# and TLS/browser impersonation. See dev/PLANNING-antidetect.md for the full
# design and the verified yt-dlp behaviour these settings rely on.
# ---------------------------------------------------------------------------
# A single, common, current desktop-Chrome User-Agent. Used only when TLS
# impersonation is OFF; when impersonation is ON, curl_cffi sends the
# impersonated browser's own UA (which matches the TLS fingerprint), so we must
# not override it — a UA/TLS mismatch is itself a bot signal.
DEFAULT_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/148.0.0.0 Safari/537.36"
)
# Valid values for the tls_impersonate setting. "off" disables impersonation
# (yt-dlp's default urllib backend is used).
TLS_IMPERSONATE_CHOICES = ("off", "chrome", "safari", "firefox")
# Valid values for the rate_limit_action setting.
RATE_LIMIT_ACTIONS = ("abort", "backoff")
# PO Token provider (bgutil-ytdlp-pot-provider). The compose peer container
# `bgutil-pot` runs the official token-minting HTTP server; the yt-dlp plugin
# (installed at image build) talks to it to answer YouTube's Proof-of-Origin
# token checks. Compose sets POT_SERVER_URL to the service name so plain-DNS
# peer lookup works; empty disables the wiring. See docs/anti-bot-egress.md.
POT_SERVER_DEFAULT = os.getenv("POT_SERVER_URL", "http://bgutil-pot:4416")

# --- visitor_data for PO Token minting ----------------------------------------
# The bgutil POT plugin mints GVS PO Tokens only when handed visitor_data.
# Normally yt-dlp scrapes it from the watch-page GET; on a bot-walled egress
# that scrape fails and the plugin silently never mints ("Missing required
# Visitor Data" → media then fails "Sign in to confirm you're not a bot").
# We fetch the value ourselves from the plain homepage (cheap direct GET, not
# through the proxy lane) and cache it on disk, then pass it explicitly via
# extractor_args. Values are session-level, not IP-bound; an older cached
# value still mints fine in practice, which is exactly the walled-cycle case
# this rescues. Freshened once per sync cycle.
VISITOR_CACHE_PATH = DATA_DIR / "visitor_data.json"


def get_cached_visitor_data():
    try:
        with open(VISITOR_CACHE_PATH, encoding="utf-8") as f:
            v = json.load(f).get("visitor_data")
            return v or None
    except (OSError, ValueError):
        return None


def learn_visitor_data():
    # Lanes: direct first, then the active public proxy (value is not IP-bound,
    # so learning through the proxy lane is valid). Fall back to cache when all
    # lanes are walled — an older cached value still mints.
    lanes = [None]
    p = egress_manager.current_proxy()
    if p:
        lanes.append(p)
    for proxy in lanes:
        try:
            page = http_get_text("https://www.youtube.com/", timeout=15, proxy=proxy)
        except Exception as exc:
            log.debug("visitor_data learn failed on lane %s: %s", proxy or "direct", exc)
            continue
        m = re.search(r'"visitorData":"([^"]+)"', page)
        if m:
            data = json.dumps({"visitor_data": m.group(1)})
            tmp = VISITOR_CACHE_PATH.with_suffix(".tmp")
            tmp.write_text(data, encoding="utf-8")
            tmp.replace(VISITOR_CACHE_PATH)
            return m.group(1)
    return get_cached_visitor_data()
# In "backoff" mode, abort the cycle after this many consecutive rate-limits so
# a hard block does not turn into an endless sleep-and-retry loop.
RATE_LIMIT_MAX_CONSECUTIVE = 3

# ---------------------------------------------------------------------------
# Phase 4 — adaptive public-SOCKS5 proxy rotation. When YouTube rate-limits the
# direct egress IP, we reactively build a pool of vetted public SOCKS5 proxies
# (two-phase: quick TLS connect, then a real extract+download) and route
# downloads through them, rotating when a proxy stops working. We probe the
# direct connection periodically and drop back to direct egress once the local
# IP is no longer throttled. See dev/PLANNING-antidetect.md (spike results).
# ---------------------------------------------------------------------------
# ProxyScrape public-proxy API (no auth). The display_proxies JSON endpoint
# returns per-proxy metadata (country, uptime, anonymity) we use to rank.
PROXY_API_URL = "https://api.proxyscrape.com/v4/free-proxy-list/get"
# A small, public, short video used to vet proxies (real extract + download)
# and to probe whether the direct IP has recovered.
PROXY_VET_VIDEO = "https://www.youtube.com/watch?v=jNQXAC9IVRw"
# Where the vetted pool is persisted so a restart does not immediately re-vet.
PROXY_POOL_PATH = DATA_DIR / "proxy_pool.json"
# A persisted pool older than this is considered stale and re-vetted.
PROXY_POOL_MAX_AGE = 24 * 3600
# Parallelism + timeouts for the two-phase vetting sweep.
PROXY_VET_WORKERS_QUICK = 30
PROXY_VET_WORKERS_THOROUGH = 10
PROXY_VET_THOROUGH_CAP = 60
PROXY_QUICK_TIMEOUT = 6
PROXY_THOROUGH_TIMEOUT = 25
# Minimum seconds between vetting sweeps, so an exhausted pool does not trigger
# a full re-sweep on every failed download.
PROXY_VET_COOLDOWN = 300

# ---------------------------------------------------------------------------
# Phase 5 - Tor as an escape-hatch egress lane. Same reactive shape as the
# SOCKS pool: nothing touches Tor until the direct egress is already bot-blocked.
# Tor exit nodes are PUBLIC infrastructure (Google keeps blocklists of known
# exit IPs, and one exit serves thousands of users), so Tor sits BELOW the
# vetted pool in the escalation order by default: the pool is re-vetted per
# cycle, rotatable, and already warm when escalation happens, while Tor is a
# single fixed exit node with a cold bootstrap and nothing to rotate through.
# Both tiers are last-resort relative to private egress; docs/anti-bot-egress.md
# carries the ordering rationale and the measured exit-node behaviour.
# ---------------------------------------------------------------------------
# tor's OWN built-in SOCKS endpoint, kept as a named constant because it is
# also what seed_settings() bakes into archive.db when TOR_SOCKS_URL is unset:
# once a DB has booted, a stored value equal to it is indistinguishable from
# "never chosen", and tor_endpoint() below uses exactly that fact.
TOR_SOCKS_BUILTIN = "socks5h://127.0.0.1:9050"
TOR_SOCKS_DEFAULT = os.getenv("TOR_SOCKS_URL", TOR_SOCKS_BUILTIN)
# Only SOCKS endpoints are accepted: a typo in the setting must never silently
# turn the Tor lane into a direct (unmasked) connection.
TOR_SOCKS_RE = re.compile(r"^(socks5[h]?)://([A-Za-z0-9._-]+):([1-9][0-9]{0,4})$")
TOR_PRIORITIES = ("proxy_first", "tor_first")
# tor's private data directory is $HOME/.tor by default and the container's
# HOME is not writable by appuser, so the app starts tor with HOME here.
TOR_DATA_DIR = DATA_DIR / "tor"
# tor opens its SOCKS listener almost immediately but needs ~10 s of onionroot/
# relay fetches before it can build a clearnet circuit: poll for the listener,
# and the first requests of the cycle ride yt-dlp's own retries.
TOR_START_TRIES = 24
TOR_START_POLL = 1.0
# Tor has no pool to rotate, so repeated failures on the one exit retire the
# lane rather than grinding it for the rest of the cycle.
TOR_MAX_CONSECUTIVE = 2

app = Flask(__name__)
app.config.update(
    # Derived from the password so sessions survive restarts, and changing the
    # password invalidates every existing session.
    SECRET_KEY=hashlib.sha256(WEB_PASSWORD.encode("utf-8")).hexdigest(),
    PERMANENT_SESSION_LIFETIME=timedelta(days=30),
    SESSION_COOKIE_HTTPONLY=True,
    SESSION_COOKIE_SAMESITE="Lax",
)
lock = threading.Lock()


# How long sqlite waits for a lock another connection already holds, in ms.
# Contention is real and routine: a sync cycle keeps a connection open across
# yt-dlp's downloads (many seconds), while the worker re-reads settings at the
# top of every loop tick, the manual-refresh thread opens its own, and the UI
# polls /api/schedule -> get_schedule -> get_setting on a timer. /data is a
# Synology bind mount, where lock handover is slower than a local filesystem.
DB_BUSY_TIMEOUT_MS = 10000


@contextlib.contextmanager
def db():
    # The sqlite3 connection context manager commits/rolls back but does not
    # close; wrap it so the connection is always closed on exit.
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    # Order matters. busy_timeout has to be in effect BEFORE the first
    # statement that needs a lock: with the journal PRAGMA first it ran with a
    # zero timeout and raised sqlite3.OperationalError("database is locked")
    # the instant another connection held the lock. That escaped get_setting
    # -> apply_log_level at the top of the worker loop and killed the sync
    # worker thread (one daemon thread, started once), so every later
    # scheduled cycle silently stopped.
    conn.execute(f"PRAGMA busy_timeout={DB_BUSY_TIMEOUT_MS}")
    try:
        conn.execute("PRAGMA journal_mode=WAL")
    except sqlite3.OperationalError as exc:
        # journal_mode is a property of the database FILE, so failing to
        # re-assert it on a connection that only needs read access is not a
        # fault: an already-WAL database keeps working, and the connection
        # that gets the exclusive lock re-asserts it.
        log.debug("could not re-assert journal_mode (kept as set): %s", exc)
    try:
        with conn:
            yield conn
    finally:
        conn.close()


def init_db():
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    VIDEO_DIR.mkdir(parents=True, exist_ok=True)
    with db() as conn:
        conn.executescript("""
        CREATE TABLE IF NOT EXISTS videos (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            channel_url TEXT NOT NULL,
            channel_name TEXT NOT NULL,
            video_id TEXT NOT NULL,
            title TEXT NOT NULL,
            upload_date TEXT,
            filepath TEXT NOT NULL,
            downloaded_at TEXT NOT NULL,
            protected INTEGER NOT NULL DEFAULT 0,
            UNIQUE(channel_url, video_id)
        );
        CREATE INDEX IF NOT EXISTS idx_videos_channel_date
          ON videos(channel_url, upload_date, downloaded_at);
        CREATE TABLE IF NOT EXISTS channels (
            url TEXT PRIMARY KEY,
            name TEXT,
            latest_n INTEGER NOT NULL,
            added_at TEXT NOT NULL,
            channel_id TEXT
        );
        CREATE TABLE IF NOT EXISTS settings (
            key TEXT PRIMARY KEY,
            value TEXT NOT NULL
        );
        """)
        migrate(conn)


def migrate(conn):
    # One-time upgrades for databases created by older versions.
    cols = {r["name"] for r in conn.execute("PRAGMA table_info(videos)")}
    if "protected" not in cols:
        conn.execute("ALTER TABLE videos ADD COLUMN protected INTEGER NOT NULL DEFAULT 0")
    chan_cols = {r["name"] for r in conn.execute("PRAGMA table_info(channels)")}
    if "channel_id" not in chan_cols:
        conn.execute("ALTER TABLE channels ADD COLUMN channel_id TEXT")


def get_setting(key, default=None):
    with db() as conn:
        row = conn.execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
    return row["value"] if row is not None else default


def set_setting(key, value):
    with db() as conn:
        conn.execute(
            "INSERT INTO settings (key, value) VALUES (?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (key, str(value)),
        )


def seed_settings():
    # Insert defaults only for keys that do not exist yet, so env-provided
    # initial values never overwrite a user's later changes (B3).
    defaults = {
        "paused": "1",  # B5: a fresh deploy starts paused
        "poll_minutes": str(POLL_MINUTES_DEFAULT),
        "log_level": LOG_LEVEL_DEFAULT,
        # Scheduling (see the scheduling section below). "interval" reproduces
        # the original every-N-minutes behaviour; "daily" runs at explicit
        # wall-clock times on selected weekdays, in the chosen timezone.
        "timezone": TIMEZONE_DEFAULT,
        "schedule_mode": "interval",
        "schedule_days": "mon,tue,wed,thu,fri,sat,sun",
        "schedule_times": "06:00,18:00",
        # Log-viewer toggles (see apply_http_log_setting / apply_ydl_log_setting).
        "http_logs": "1",
        "ydl_verbose": "0",
        # Email the last-run summary after each scheduled cycle (see
        # maybe_send_cycle_summary_email). Needs SMTP configured to do anything.
        "summary_email": "0",
        # Anti-detection defaults (see dev/PLANNING-antidetect.md).
        "user_agent": DEFAULT_USER_AGENT,
        "download_delay_min": "5",
        "download_delay_max": "20",
        "rate_limit_action": "abort",
        "rate_limit_backoff_seconds": "600",
        "tls_impersonate": "chrome",
        # PO Token provider + IPv4-only DNS resolution (docs/anti-bot-egress.md).
        # Both default ON; they only matter when YouTube's bot defenses engage,
        # and each degrades to today's behaviour when turned off.
        "pot_provider": "1",
        "force_ipv4": "1",
        # Phase 4: SOCKS5 proxy rotation (see dev/PLANNING-antidetect.md).
        # Off by default; the pool is built reactively only when the local IP
        # is rate-limited. An empty country list means "all countries".
        "proxy_enabled": "0",
        "proxy_countries": "",
        "proxy_timeout_ms": "3000",
        "proxy_vet_limit": "300",
        "proxy_recovery_probe_every": "10",
        "proxy_max_rotations": "5",
        # Phase 5: Tor escape hatch (docs/anti-bot-egress.md). Off by default;
        # like the pool it only engages once direct egress is bot-blocked.
        # tor_socks_url may point at a tor instance you run yourself (a peer
        # container on the compose network, or a host tor daemon).
        "tor_enabled": "0",
        "tor_socks_url": TOR_SOCKS_DEFAULT,
        "tor_priority": "proxy_first",
    }
    with db() as conn:
        for key, value in defaults.items():
            conn.execute("INSERT OR IGNORE INTO settings (key, value) VALUES (?, ?)", (key, value))


def tor_endpoint():
    """The Tor SOCKS endpoint in effect, deploy-time env included.

    seed_settings() writes defaults INSERT OR IGNORE, so the first boot of a
    deploy bakes an endpoint into archive.db and a later rebuild that sets
    TOR_SOCKS_URL in compose/docker-run would otherwise be ignored forever -
    the settings-UI edit users end up having to make. A stored value still
    equal to tor's own built-in endpoint is indistinguishable from "never
    chosen", so the env replaces exactly that value; any endpoint the user
    saved in the UI keeps winning over it.

    """
    stored = (get_setting("tor_socks_url", "") or "").strip()
    if stored and stored != TOR_SOCKS_BUILTIN:
        return stored
    return TOR_SOCKS_DEFAULT


def is_paused():
    return get_setting("paused", "1") == "1"


# ---------------------------------------------------------------------------
# Timezone + schedule parsing. All schedule values are read fresh on every use
# so edits made from the Settings tab take effect without a restart.
# ---------------------------------------------------------------------------
def resolve_timezone():
    # The configured IANA timezone as a ZoneInfo. Falls back to UTC (with a
    # warning) if the name is invalid or the tzdata tables are missing, so a
    # bad setting can never crash the app or the sync worker.
    name = (get_setting("timezone", TIMEZONE_DEFAULT) or "").strip()
    if not name:
        name = TIMEZONE_DEFAULT
    try:
        return ZoneInfo(name)
    except (OSError, ValueError, KeyError, TypeError):
        log.warning("Invalid timezone %r; falling back to UTC", name)
        return timezone.utc


def is_valid_timezone(name):
    try:
        ZoneInfo((name or "").strip())
    except (OSError, ValueError, KeyError, TypeError):
        return False
    return True


def parse_schedule_days(value):
    # "mon,tue" -> {1, 2} (ISO weekdays, 1 = Monday). Empty/blank means no
    # days selected, i.e. nothing is scheduled in daily mode.
    days = set()
    for token in re.split(r"[,\s;]+", (value or "").strip()):
        if not token:
            continue
        key = token[:3].lower()
        if key in DAY_NAMES:
            days.add(DAY_NAMES[key])
        else:
            try:
                n = int(token)
            except ValueError:
                continue
            if 1 <= n <= 7:
                days.add(n)
    return days


def parse_schedule_times(value):
    # "07:30, 19" -> [(7, 30), (19, 0)] sorted. Minutes default to 0; values
    # outside 0-23 / 0-59 are dropped.
    times = []
    for token in re.split(r"[,\s;]+", (value or "").strip()):
        if not token:
            continue
        m = re.match(r"^(\d{1,2})(?::(\d{1,2}))?$", token)
        if not m:
            continue
        hour = int(m.group(1))
        minute = int(m.group(2)) if m.group(2) is not None else 0
        if 0 <= hour <= 23 and 0 <= minute <= 59:
            times.append((hour, minute))
    return sorted(set(times))


def get_schedule(tz=None):
    # Everything the Status tab needs about *when* refreshes run, resolved in
    # the configured timezone.
    if tz is None:
        tz = resolve_timezone()
    mode = (get_setting("schedule_mode", "interval") or "interval").lower()
    if mode not in SCHEDULE_MODES:
        mode = "interval"
    try:
        poll_minutes = max(1, int(get_setting("poll_minutes", str(POLL_MINUTES_DEFAULT))))
    except (TypeError, ValueError):
        poll_minutes = POLL_MINUTES_DEFAULT
    days = parse_schedule_days(get_setting("schedule_days", "mon,tue,wed,thu,fri,sat,sun"))
    times = parse_schedule_times(get_setting("schedule_times", "06:00,18:00"))
    return {
        "mode": mode,
        "poll_minutes": poll_minutes,
        "days": sorted(days),
        "times": times,
    }


def upcoming_runs(schedule, tz, now_local, count=4):
    # The next `count` wall-clock times a scheduled cycle will start, in the
    # configured timezone. Returns [] when paused or when daily mode has no
    # days/times selected.
    if is_paused():
        return []
    if schedule["mode"] == "interval":
        step = timedelta(minutes=schedule["poll_minutes"])
        anchor = last_scheduled_run
        if anchor is None:
            anchor = datetime.now(tz)
        runs = []
        cursor = anchor + step
        while len(runs) < count:
            runs.append(cursor)
            cursor = cursor + step
        return runs

    if not schedule["days"] or not schedule["times"]:
        return []
    runs = []
    # Scan the next 8 weeks of (day, time) slots so we can always fill `count`
    # even when only one weekday and one time are selected. Candidates are
    # built from the local *calendar date* + wall-clock time (not by adding
    # 24-hour increments to a tz-aware datetime), so a run stays at the same
    # wall-clock time across a DST change.
    base_date = now_local.date()
    for day_offset in range(0, 56):
        date = base_date + timedelta(days=day_offset)
        if date.isoweekday() not in schedule["days"]:
            continue
        for (hour, minute) in schedule["times"]:
            candidate = datetime(date.year, date.month, date.day, hour, minute,
                                 tzinfo=tz)
            if candidate > now_local:
                runs.append(candidate)
        if len(runs) >= count:
            break
    runs.sort()
    return runs[:count]


def describe_schedule(schedule, tz):
    # Human-readable summary of the schedule for the Status tab.
    if is_paused():
        return "Paused — no refreshes will run until you flip the switch."
    if schedule["mode"] == "interval":
        return f"Running — refreshing every {schedule['poll_minutes']} min."
    if not schedule["days"] or not schedule["times"]:
        return "Running — no run times selected, so nothing is scheduled."
    day_labels = {v: k.capitalize() for k, v in DAY_NAMES.items()}
    all_days = {1, 2, 3, 4, 5, 6, 7}
    if set(schedule["days"]) == all_days:
        day_text = "every day"
    elif set(schedule["days"]) == {1, 2, 3, 4, 5}:
        day_text = "weekdays"
    elif set(schedule["days"]) == {6, 7}:
        day_text = "weekends"
    else:
        day_text = ", ".join(day_labels[d] for d in schedule["days"])
    time_text = ", ".join(f"{h:02d}:{m:02d}" for (h, m) in schedule["times"])
    return f"Running — {time_text} ({day_text}), in {tz_name(tz)}."


def fmt_local(dt, tz):
    # Compact wall-clock stamp for display, e.g. "2026-10-15 06:00 -0400".
    return dt.strftime("%Y-%m-%d %H:%M ") + dt.strftime("%z")[:3] + ":" + dt.strftime("%z")[3:]


def tz_name(tz):
    return getattr(tz, "name", None) or str(tz)


def apply_log_level():
    try:
        logging.getLogger().setLevel(str(get_setting("log_level", "INFO")).upper())
    except ValueError:
        pass


# Dedicated logger for yt-dlp. We pass this to every YoutubeDL instance so its
# output (status, format selection, download progress) is emitted through the
# Python logging system instead of straight to stdout — otherwise the web Logs
# tab (which reads the logging system) never sees it. yt-dlp emits all of its
# screen output at DEBUG, so the "verbose yt-dlp" toggle below raises this
# logger to DEBUG to reveal it, independently of the global log level.
ydl_logger = logging.getLogger("yt_dlp")

# --- Egress-degradation guard -------------------------------------------------
# When the VPN exit IP goes cold, yt-dlp's curl client logs per-attempt
# "curl: (28) Connection timed out" lines: every format ladder step costs
# ~30s, so a dead egress used to grind a whole refresh for hours before
# erroring every video. Count those strikes centrally (they surface only
# through the yt-dlp logger, not through our DownloadError messages) and
# abort the cycle as soon as the pattern is unambiguous — same spirit as the
# RateLimitedError abort: hammering a suspect IP further only deepens the
# block. The strikes counter lives on the module so the scheduled/manual
# cycle wrapper can reset it.
EGRESS_STRIKES = {"n": 0}
CONNECT_TIMEOUT_STRIKE_LIMIT = 3


def _count_connect_timeout(msg):
    if isinstance(msg, str) and ("curl: (28)" in msg or "Connection timed out" in msg):
        EGRESS_STRIKES["n"] += 1


class YdlLoggerProxy:
    # yt-dlp accepts any object with the Logger methods we pass as opts["logger"];
    # delegate to the real logger and inspect error/warn messages for strikes.
    def debug(self, msg, *args, **kwargs):
        ydl_logger.debug(msg, *args, **kwargs)

    def info(self, msg, *args, **kwargs):
        ydl_logger.info(msg, *args, **kwargs)

    def warning(self, msg, *args, **kwargs):
        ydl_logger.warning(msg, *args, **kwargs)

    def error(self, msg, *args, **kwargs):
        _count_connect_timeout(msg)
        ydl_logger.error(msg, *args, **kwargs)

    def warn(self, msg, *args, **kwargs):
        _count_connect_timeout(msg)
        ydl_logger.warning(msg, *args, **kwargs)

    def exception(self, msg, *args, **kwargs):
        _count_connect_timeout(msg)
        ydl_logger.exception(msg, *args, **kwargs)

    def critical(self, msg, *args, **kwargs):
        _count_connect_timeout(msg)
        ydl_logger.critical(msg, *args, **kwargs)

    def setDebugLevel(self, level):  # noqa: NPE315 — yt-dlp legacy hook
        ydl_logger.setLevel(level)


ydl_logger_proxy = YdlLoggerProxy()


def apply_http_log_setting():
    # Werkzeug logs every HTTP request (healthchecks, page loads, the SSE log
    # stream) at INFO on the "werkzeug" logger. When the user turns HTTP logs
    # off we raise that logger to ERROR so the request lines are filtered out
    # while genuine errors still show.
    enabled = get_setting("http_logs", "1") == "1"
    logging.getLogger("werkzeug").setLevel(logging.INFO if enabled else logging.ERROR)


def apply_ydl_log_setting():
    # yt-dlp emits all of its screen output at DEBUG. Off by default (WARNING)
    # so the Logs tab stays quiet; the "verbose yt-dlp" toggle raises it to
    # DEBUG to reveal status/progress. Set on the yt_dlp logger directly so it
    # is independent of the global log level.
    verbose = get_setting("ydl_verbose", "0") == "1"
    ydl_logger.setLevel(logging.DEBUG if verbose else logging.WARNING)


# ---------------------------------------------------------------------------
# IPv4-only name resolution (force_ipv4, docs/anti-bot-egress.md)
# ---------------------------------------------------------------------------
# Two facts shape this section.
#
# 1. `force_ipv4` is NOT a yt-dlp Python-API option. In the nightlies the CLI
#    flag -4/--force-ipv4 (yt_dlp/options.py) is
#    `action='store_const', const='0.0.0.0', dest='source_address'` - there is
#    no key named force_ipv4 anywhere in the package, so an ydl_opts entry with
#    that spelling landed on YoutubeDL as an attribute nothing reads: the layer
#    was silently dead.
# 2. socket.create_connection() asks getaddrinfo for EVERY record the chain
#    returns (IPv4 and IPv6) and re-raises the error of the LAST one. This
#    container has no IPv6 transport, so an IPv6 half fails with EADDRNOTAVAIL
#    - errno 99, whose strerror is "Cannot assign requested address". That
#    message is a property of the address family, not of the egress lane: it
#    replaced the real IPv4 failure in the log line the user reads, and named
#    no address at all.
#
# Forcing AF_INET once for the whole process is therefore both the fix for
# yt-dlp's lanes (its networking helper asks socket.getaddrinfo, yt_dlp/networking/_helper.py:246, so it hits this switch too) and
# the fix for everything the app opens itself: smtplib's summary/error-email
# connect, the urllib feed + channel-page + Shorts-probe GETs, and the SOCKS
# readiness probe. The one surface this cannot reach is the curl_cffi
# impersonation lane, which resolves in C; those hosts are the YouTube family,
# which the entrypoint pins to DNS_UPSTREAM.
def apply_ipv4_only():
    """Match name resolution for every socket in this process to force_ipv4.

    Installs (or removes, when the setting is off) a getaddrinfo wrapper that
    keeps only IPv4 records. Idempotent in both directions, so startup and the
    Settings-tab toggle can both call it.
    """
    if get_setting("force_ipv4", "1") != "1":
        original = getattr(socket.getaddrinfo, "__wrapped__", None)
        if original is not None:
            socket.getaddrinfo = original
            log.info("force_ipv4 off: sockets resolve over whatever records the chain gives")
        return

    if getattr(socket.getaddrinfo, "__archiver_ipv4_only__", False):
        return  # already installed on this module attribute (sentinel)

    real = socket.getaddrinfo

    def ipv4_only(*args, **kwargs):
        infos = real(*args, **kwargs)
        v4 = [info for info in infos if info[0] == socket.AF_INET]
        # A chain that offers no IPv4 record at all keeps its original answer:
        # never worse than unpatched, and describe_smtp_names below says why.
        return v4 or infos

    ipv4_only.__wrapped__ = real
    ipv4_only.__archiver_ipv4_only__ = True
    socket.getaddrinfo = ipv4_only
    log.info("force_ipv4 installed: every socket resolves over IPv4 records only")


def describe_smtp_names(host, port):
    # The records the chain hands back for an SMTP endpoint, plus the family we
    # actually connect over, so a mail failure in the log names an address the
    # user can act on rather than a family-masked errno. Reads through the
    # wrapper's original so the IPv6 half of a leaky chain stays visible.
    resolver = getattr(socket.getaddrinfo, "__wrapped__", socket.getaddrinfo)
    try:
        infos = resolver(host, port, 0, socket.SOCK_STREAM)
    except OSError as exc:
        return f"no record for {host}:{port}: {exc}"
    if not infos:
        return f"no record for {host}:{port}"
    parts = []
    for fam, _type, _proto, _canon, sockaddr in infos[:4]:
        parts.append(f"{'ipv4' if fam == socket.AF_INET else 'ipv6'} {sockaddr[0]}:{sockaddr[1]}")
    return f"{host}:{port} chain gave {'; '.join(parts)}"


# ---------------------------------------------------------------------------
# Error email (SMTP): report failures to the user by email. The app is meant to
# run unattended, so a persistent failure should reach the user even when they
# are not watching the logs. STARTTLS is supported (Gmail, port 587).
# ---------------------------------------------------------------------------

SMTP_ENCRYPTION = ("starttls", "ssl", "none")
# A persistent failure (e.g. a channel that keeps erroring) must not email the
# user every poll cycle. Identical errors are throttled to at most one email
# per window.
EMAIL_COOLDOWN_SECONDS = 6 * 3600
email_cooldown = {}
email_cooldown_lock = threading.Lock()


def send_email(subject, body):
    # Send a plain-text email via the configured SMTP server. Returns
    # (ok, message) and never raises — a mail failure must not break the app.
    host = (get_setting("smtp_host") or "").strip()
    if not host:
        return False, "SMTP host is not configured"
    try:
        port = int(get_setting("smtp_port", "587") or 587)
    except (TypeError, ValueError):
        port = 587
    encryption = (get_setting("smtp_encryption", "starttls") or "starttls").lower()
    username = (get_setting("smtp_username") or "").strip()
    password = get_setting("smtp_password") or ""
    sender = (get_setting("smtp_from") or "").strip() or username
    recipient = (get_setting("smtp_to") or "").strip() or username
    if not recipient:
        return False, "No recipient — set the To address (or the username)"

    msg = MIMEText(body, "plain", "utf-8")
    msg["Subject"] = subject
    msg["From"] = sender
    msg["To"] = recipient
    msg["Message-ID"] = make_msgid()

    try:
        if encryption == "ssl":
            server = smtplib.SMTP_SSL(host, port, timeout=30)
        else:
            server = smtplib.SMTP(host, port, timeout=30)
            if encryption == "starttls":
                server.starttls()
        with server:
            if username:
                server.login(username, password)
            server.sendmail(sender, [recipient], msg.as_string())
        return True, "sent"
    except Exception as exc:
        # An errno-only mail failure is unactionable: EADDRNOTAVAIL ("Cannot
        # assign requested address") names the address family the container
        # cannot use, not the reason the send failed. Name the endpoint and
        # the records the chain returned instead.
        return False, f"{exc} ({describe_smtp_names(host, port)})"


def report_error(context, exc, force=False):
    # Log the error (with traceback) and, if SMTP is configured, email it to the
    # user. Repeated identical errors are throttled so a persistent failure does
    # not spam the inbox every poll cycle. `force` bypasses the throttle (used
    # for user-initiated actions such as an on-demand download).
    tb = traceback.format_exc()
    log.error("%s: %s%s", context, exc, ("\n" + tb) if tb else "")
    if not (get_setting("smtp_host") or "").strip():
        return
    key = f"{context}|{exc}"
    now = time.time()
    if not force:
        with email_cooldown_lock:
            last = email_cooldown.get(key)
            if last is not None and now - last < EMAIL_COOLDOWN_SECONDS:
                return
            email_cooldown[key] = now
    body = (
        f"{context}\n\n"
        f"{exc}\n\n"
        f"{tb}\n\n"
        f"---\n"
        f"Time: {now_iso()}\n"
        f"Host: {socket.gethostname()}\n"
        f"Version: {APP_VERSION}\n"
    )
    ok, msg = send_email(f"[video-archiver] {context}", body)
    if ok:
        log.info("Error email sent for: %s", context)
    else:
        log.warning("Failed to send error email for %s: %s", context, msg)


def load_channels():
    with db() as conn:
        rows = conn.execute(
            """SELECT c.url, c.name, c.latest_n, c.added_at,
                      (SELECT COUNT(*) FROM videos v WHERE v.channel_url = c.url) AS video_count
               FROM channels c ORDER BY c.url"""
        ).fetchall()
    return [dict(r) for r in rows]


def now_iso():
    return datetime.now(TZ).isoformat()


def dir_size(path):
    # Total size in bytes of all regular files under `path` (recursive).
    p = Path(path)
    if not p.exists():
        return 0
    total = 0
    for f in p.rglob("*"):
        try:
            if f.is_file():
                total += f.stat().st_size
        except OSError:
            pass
    return total


# ---------------------------------------------------------------------------
# Web UI (Phase 2): auth, CSRF, settings & channels APIs
# ---------------------------------------------------------------------------

VALID_LOG_LEVELS = ("DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL")
CHANNEL_URL_RE = re.compile(
    r"^https://(?:www\.)?youtube\.com/(?:@[^/]+|channel/UC[^/]+|c/[^/]+|user/[^/]+)$"
)

login_failures = {}
login_failures_lock = threading.Lock()


def require_auth(f):
    @functools.wraps(f)
    def wrapper(*args, **kwargs):
        if session.get("authed"):
            return f(*args, **kwargs)
        if request.path.startswith("/api/"):
            return jsonify({"error": "authentication required"}), 401
        return redirect(url_for("login"))
    return wrapper


def require_csrf(f):
    @functools.wraps(f)
    def wrapper(*args, **kwargs):
        token = request.headers.get("X-CSRF-Token") or request.form.get("csrf") or ""
        if not session.get("csrf") or not secrets.compare_digest(token, session["csrf"]):
            return jsonify({"error": "missing or invalid CSRF token"}), 403
        return f(*args, **kwargs)
    return wrapper


def _login_locked_out(ip):
    with login_failures_lock:
        entry = login_failures.get(ip)
        return bool(entry and entry[1] > time.time())


def _record_login_failure(ip):
    with login_failures_lock:
        count, _ = login_failures.get(ip, (0, 0.0))
        count += 1
        lockout = time.time() + LOGIN_LOCKOUT_SECONDS if count >= LOGIN_MAX_FAILURES else 0.0
        login_failures[ip] = (count, lockout)
    if count >= LOGIN_MAX_FAILURES:
        log.warning("Login throttled for %s after %d failed attempts", ip, count)


def pot_server_reachable():
    # Availability probe of the bgutil POT server, hitting the same {base}/ping
    # endpoint yt-dlp's plugin uses (see docs/anti-bot-egress.md). Returns
    # None when the provider setting is off or no URL is configured, True/False
    # otherwise. Short timeout: a dead peer container must never stall a
    # settings render.
    if get_setting("pot_provider", "1") != "1" or not POT_SERVER_DEFAULT:
        return None
    import urllib.request
    try:
        req = urllib.request.Request(POT_SERVER_DEFAULT + "/ping")
        with urllib.request.urlopen(req, timeout=2) as resp:
            return resp.status == 200
    except Exception:
        return False


def get_settings():
    try:
        poll_minutes = int(get_setting("poll_minutes", str(POLL_MINUTES_DEFAULT)))
    except (TypeError, ValueError):
        poll_minutes = POLL_MINUTES_DEFAULT
    try:
        smtp_port = int(get_setting("smtp_port", "587") or 587)
    except (TypeError, ValueError):
        smtp_port = 587
    try:
        download_delay_min = max(0.0, float(get_setting("download_delay_min", "5")))
    except (TypeError, ValueError):
        download_delay_min = 5.0
    try:
        download_delay_max = max(0.0, float(get_setting("download_delay_max", "20")))
    except (TypeError, ValueError):
        download_delay_max = 20.0
    try:
        rate_limit_backoff_seconds = int(get_setting("rate_limit_backoff_seconds", "600"))
    except (TypeError, ValueError):
        rate_limit_backoff_seconds = 600
    try:
        proxy_timeout_ms = int(get_setting("proxy_timeout_ms", "3000"))
    except (TypeError, ValueError):
        proxy_timeout_ms = 3000
    try:
        proxy_vet_limit = int(get_setting("proxy_vet_limit", "300"))
    except (TypeError, ValueError):
        proxy_vet_limit = 300
    try:
        proxy_recovery_probe_every = int(get_setting("proxy_recovery_probe_every", "10"))
    except (TypeError, ValueError):
        proxy_recovery_probe_every = 10
    try:
        proxy_max_rotations = int(get_setting("proxy_max_rotations", "5"))
    except (TypeError, ValueError):
        proxy_max_rotations = 5
    return {
        "poll_minutes": poll_minutes,
        "log_level": get_setting("log_level", "INFO"),
        "http_logs": get_setting("http_logs", "1") == "1",
        "ydl_verbose": get_setting("ydl_verbose", "0") == "1",
        "paused": is_paused(),
        # Scheduling (see the scheduling section above).
        "timezone": (get_setting("timezone", TIMEZONE_DEFAULT) or "").strip() or TIMEZONE_DEFAULT,
        "schedule_mode": (get_setting("schedule_mode", "interval") or "interval").lower(),
        "schedule_days": get_setting("schedule_days", "") or "",
        "schedule_times": get_setting("schedule_times", "") or "",
        # Derived so the UI can re-render the Status card right after a
        # settings save (PUT responses return this payload).
        "schedule_summary": describe_schedule(get_schedule(), resolve_timezone()),
        "smtp_host": get_setting("smtp_host", ""),
        "smtp_port": smtp_port,
        "smtp_encryption": get_setting("smtp_encryption", "starttls"),
        "smtp_username": get_setting("smtp_username", ""),
        "smtp_password": get_setting("smtp_password", ""),
        "smtp_from": get_setting("smtp_from", ""),
        "smtp_to": get_setting("smtp_to", ""),
        # Email the last-run summary after each scheduled cycle (needs SMTP).
        "summary_email": get_setting("summary_email", "0") == "1",
        # Last-run summary for the Status tab (None until the first cycle).
        "last_cycle": last_cycle_payload(),
        # Anti-detection (see dev/PLANNING-antidetect.md).
        "user_agent": get_setting("user_agent", DEFAULT_USER_AGENT) or DEFAULT_USER_AGENT,
        "download_delay_min": download_delay_min,
        "download_delay_max": download_delay_max,
        "rate_limit_action": get_setting("rate_limit_action", "abort") or "abort",
        "rate_limit_backoff_seconds": rate_limit_backoff_seconds,
        "tls_impersonate": get_setting("tls_impersonate", "chrome") or "chrome",
        # PO Token provider + IPv4 resolution (docs/anti-bot-egress.md).
        # pot_status: None=disabled, True/False=server reachable/unreachable.
        "pot_provider": get_setting("pot_provider", "1") == "1",
        "force_ipv4": get_setting("force_ipv4", "1") == "1",
        "pot_status": pot_server_reachable(),
        # Phase 4: SOCKS5 proxy rotation.
        "proxy_enabled": get_setting("proxy_enabled", "0") == "1",
        "proxy_countries": get_setting("proxy_countries", "") or "",
        "proxy_timeout_ms": proxy_timeout_ms,
        "proxy_vet_limit": proxy_vet_limit,
        "proxy_recovery_probe_every": proxy_recovery_probe_every,
        "proxy_max_rotations": proxy_max_rotations,
        # Phase 5: Tor lane (docs/anti-bot-egress.md).
        "tor_enabled": get_setting("tor_enabled", "0") == "1",
        "tor_socks_url": tor_endpoint(),
        "tor_priority": (get_setting("tor_priority", "proxy_first")
                         or "proxy_first").lower(),
    }


def normalize_channel_url(raw):
    # Accepts @handle, youtube.com/@handle, youtube.com/channel/UC... and the
    # like; returns the canonical https URL, or None if not a channel URL.
    s = (raw or "").strip()
    if not s:
        return None
    if s.startswith("@"):
        s = "https://www.youtube.com/" + s
    if not re.match(r"^https?://", s, re.I):
        s = "https://" + s
    s = re.sub(r"^http://", "https://", s, flags=re.I).rstrip("/")
    return s if CHANNEL_URL_RE.match(s) else None


def parse_latest_n(value):
    try:
        n = int(value)
    except (TypeError, ValueError):
        return None
    return n if n >= 0 else None


def safe_filename(value, max_bytes=180):
    # Sanitize a string for use as a single filesystem path component.
    # Truncation is by UTF-8 *bytes* (not characters) so a non-ASCII title can
    # never push a component past the 255-byte per-name limit (APFS/ext4).
    value = value.replace("/", "-").replace("\\", "-")
    value = re.sub(r'[<>:"|?*\x00-\x1f]', "_", value)
    value = re.sub(r"\s+", " ", value).strip().rstrip(".")
    value = re.sub(r"[. ]+$", "", value)
    encoded = value.encode("utf-8")
    if len(encoded) > max_bytes:
        value = encoded[:max_bytes].decode("utf-8", "ignore").rstrip(". ")
    return value or "untitled"


def title_budget(channel_dir, upload_date, video_id):
    # How many UTF-8 bytes the title may use so that (a) the filename
    # {upload_date}-{title}-{video_id}.mp4 stays within the 255-byte per-name
    # limit and (b) the full path stays within PATH_MAX (4096 bytes).
    ud = len(upload_date.encode("utf-8"))
    vid = len(video_id.encode("utf-8"))
    dirb = len(str(channel_dir).encode("utf-8"))
    by_name = 255 - ud - vid - 6          # ud + 1 + title + 1 + vid + 4
    by_path = 4096 - dirb - ud - vid - 7  # dir + 1 + ud + 1 + title + 1 + vid + 4
    return max(1, min(180, by_name, by_path))


def output_template():
    # yt-dlp performs the final extension substitution after merging/remuxing.
    # Files live in a per-channel subfolder; the channel name is not part of
    # the file name itself.
    return str(VIDEO_DIR / "%(uploader)s" / "%(upload_date)s-%(title)s.%(ext)s")


class EgressManager:
    """Chooses the outbound IP used for downloads.

    DIRECT (default): connect directly.
    PROXY: route through a vetted public-SOCKS5 proxy, rotating when a proxy
    stops working. The pool is built *reactively* — only when YouTube
    rate-limits the direct IP — by a two-phase vetting sweep (a quick TLS
    connect, then a real extract+download). We probe the direct connection
    periodically and drop back to DIRECT once the local IP is no longer
    throttled. See dev/PLANNING-antidetect.md for the design and spike results.

    TOR: route through a Tor SOCKS5 endpoint instead (the image's own tor,
    started on demand, or one the user runs and points `tor_socks_url` at).
    Tor exits are public infrastructure exactly like the pool, so they sit
    BELOW it in the escalation order by default: the pool is re-vetted per
    cycle, rotatable and already warm at escalation time, while Tor is one
    fixed exit with a cold bootstrap and no pool to rotate through. Both
    tiers stay last-resort relative to private egress; the ordering and the
    measured exit-node behaviour live in docs/anti-bot-egress.md.
    """

    DIRECT = "direct"
    PROXY = "proxy"
    TOR = "tor"

    def __init__(self):
        self._lock = threading.Lock()
        # tor bring-up (subprocess + polls) must not stall current_proxy() for
        # in-flight downloads, so it uses its own lock rather than _lock.
        self._tor_lock = threading.Lock()
        self._state = self.DIRECT
        self._pool = []            # [{"ip","port","country","failures"}]
        self._index = 0
        self._consecutive_rotations = 0
        self._downloads_since_probe = 0
        self._last_vet_at = 0.0
        self._tor_proc = None      # tor daemon this manager started (None = not ours)
        self._tor_url = None       # Tor SOCKS endpoint while the TOR state runs
        self._tor_failures = 0

    # -- egress decision ---------------------------------------------------
    def current_proxy(self):
        # None => connect directly. A "socks5h://..." URL routes through the
        # active escalation lane: a vetted public SOCKS5 proxy from the pool, or
        # the Tor endpoint while the TOR state runs (socks5h = the exit node
        # resolves the target name, which is what masks our own IP).
        with self._lock:
            if self._state == self.TOR:
                return self._tor_url
            if self._state != self.PROXY or not self._pool:
                return None
            entry = self._pool[self._index % len(self._pool)]
            return f"socks5h://{entry['ip']}:{entry['port']}"

    def on_rate_limited(self):
        # React to a YouTube rate-limit / bot-detection signal. Returns the
        # name of the lane now active ("proxy"/"tor", the caller retries the
        # operation through it), or "none" (the caller applies abort/backoff).
        tiers = self._tiers()
        if not tiers:
            return "none"
        # tor bring-up spawns a process and polls, so it runs BEFORE the state
        # lock is taken: holding _lock across a tor start would stall current
        # proxy() for every in-flight download.
        tor_url = self.ensure_tor() if self.TOR in tiers else None
        with self._lock:
            if self._state == self.DIRECT:
                # Reactive trigger: walk the enabled lanes in escalation order
                # and take the first that can actually serve a request.
                for tier in tiers:
                    if tier == self.PROXY:
                        pool = self._load_pool()
                        if not pool:
                            pool = self._vet_sweep()
                            if pool:
                                self._save_pool()
                        if not pool:
                            continue
                        self._pool = pool
                        self._index = 0
                        self._state = self.PROXY
                        self._consecutive_rotations = 0
                        return self.PROXY
                    if tier == self.TOR and tor_url:
                        self._state = self.TOR
                        self._tor_url = tor_url
                        self._tor_failures = 0
                        return self.TOR
                return "none"
            if self._state == self.TOR:
                # One fixed exit has already been asked; nothing weaker to
                # escalate to. on_proxy_failed retires the lane after TOR_MAX
                # CONSECUTIVE signals so the pool gets re-vetted instead.
                return "none"
            # PROXY: rotate to the next proxy; re-vet once every proxy in the
            # pool has been tried.
            if not self._pool:
                return "none"
            self._rotate()
            self._consecutive_rotations += 1
            if self._consecutive_rotations >= len(self._pool):
                if self.TOR in tiers and tor_url:
                    self._state = self.TOR
                    self._tor_url = tor_url
                    self._tor_failures = 0
                    log.info("Proxy pool exhausted; escalating to the Tor lane")
                    return self.TOR
                pool = self._vet_sweep()
                if not pool:
                    return "none"
                self._pool = pool
                self._index = 0
                self._consecutive_rotations = 0
                self._save_pool()
            return self.PROXY

    def on_proxy_failed(self):
        # A lane-transport error (not a YouTube signal): mark the current proxy
        # failed and rotate to the next one. Tor has nothing to rotate, so
        # repeated failures retire the lane and egress falls back to direct -
        # the next signal then re-walks the tier order (pool re-vet, tor reuse).
        retired = None
        with self._lock:
            if self._state == self.TOR:
                self._tor_failures += 1
                if self._tor_failures >= TOR_MAX_CONSECUTIVE:
                    self._state = self.DIRECT
                    self._tor_url = None
                    self._tor_failures = 0
                    retired, self._tor_proc = self._tor_proc, None
                return
            if self._state != self.PROXY or not self._pool:
                return
            entry = self._pool[self._index % len(self._pool)]
            entry["failures"] = entry.get("failures", 0) + 1
            self._rotate()
        if retired:
            retired.terminate()
            log.warning("Tor lane failed repeatedly; retiring it and using direct egress")

    def on_success(self):
        # Record a success. Periodically probe the direct connection; if the
        # local IP is no longer throttled, drop back to DIRECT egress. From
        # either escalated lane: a tor daemon we started is left running (a few
        # tens of MB, but the next escalation gets a warm circuit); reset() or
        # turning Tor off stops it.
        probe = False
        with self._lock:
            self._consecutive_rotations = 0
            self._tor_failures = 0
            self._downloads_since_probe += 1
            if self._state != self.DIRECT and self._downloads_since_probe >= self._probe_every():
                self._downloads_since_probe = 0
                probe = True
        if probe and self._probe_direct():
            with self._lock:
                self._state = self.DIRECT
                self._pool = []
                self._index = 0
                self._consecutive_rotations = 0
                self._downloads_since_probe = 0
                self._tor_url = None
            self._clear_pool()
            log.info("Direct egress recovered; leaving escalated egress")

    def reset(self):
        # Force direct egress, clear the pool and stop our own tor daemon
        # (user-initiated: they asked to stop using escalated egress). A tor
        # instance the user runs outside the app is left alone.
        with self._lock:
            self._state = self.DIRECT
            self._pool = []
            self._index = 0
            self._consecutive_rotations = 0
            self._downloads_since_probe = 0
            self._tor_failures = 0
            self._tor_url = None
            retired, self._tor_proc = self._tor_proc, None
        if retired:
            retired.terminate()
            log.info("Stopped the tor daemon this manager started")
        self._clear_pool()
        log.info("Egress reset to direct")

    def status(self):
        # `current_proxy` carries the Tor endpoint too while the TOR state runs,
        # so the Settings card has one honest "what IP am I leaving from" line.
        with self._lock:
            current = None
            if self._state == self.PROXY and self._pool:
                e = self._pool[self._index % len(self._pool)]
                current = f"{e['ip']}:{e['port']}"
            elif self._state == self.TOR:
                current = self._tor_url
            return {
                "enabled": self._proxy_enabled() or self._tor_enabled(),
                "state": self._state,
                "pool_size": len(self._pool),
                "current_proxy": current,
                "consecutive_rotations": self._consecutive_rotations,
                "last_vet_at": self._last_vet_at or None,
                "tor_enabled": self._tor_enabled(),
                "tor_priority": (get_setting("tor_priority", "proxy_first")
                                 or "proxy_first").lower(),
                "tor_endpoint": self._tor_url,
                "tor_running": self._tor_proc is not None,
            }

    # -- escalation lanes --------------------------------------------------
    def _tiers(self):
        # Which lanes a bot-block steps through, in order. Default: the vetted
        # SOCKS pool, then Tor - the pool is re-vetted per cycle, rotatable and
        # already warm, while Tor is one fixed exit with a cold bootstrap
        # (docs/anti-bot-egress.md). "tor_first" inverts it for deploy
        # networks where public SOCKS pools are dead but Tor reaches YouTube.
        order = [self.PROXY, self.TOR]
        if ((get_setting("tor_priority", "proxy_first") or "").strip().lower()
                == "tor_first"):
            order = [self.TOR, self.PROXY]
        return [tier for tier in order if self._lane_enabled(tier)]

    def _lane_enabled(self, tier):
        return self._proxy_enabled() if tier == self.PROXY else self._tor_enabled()

    # -- tor lane ----------------------------------------------------------
    def _tor_enabled(self):
        return get_setting("tor_enabled", "0") == "1"

    def _tor_endpoint(self):
        # (url, host, port) for the configured SOCKS endpoint, or None when it
        # is malformed - a bad URL must never mean "go direct".
        raw = tor_endpoint()
        m = TOR_SOCKS_RE.match(raw)
        if not m:
            return None
        return raw, m.group(2), int(m.group(3))

    def _tor_listening(self, host, port):
        # Cheap "is the lane there" test: Tor answers a bare TCP connect on its
        # SOCKS port, and no YouTube traffic is involved either way.
        try:
            with socket.socket() as probe:
                probe.settimeout(2)
                probe.connect((host, port))
            return True
        except OSError:
            return False

    def ensure_tor(self):
        """Return the Tor SOCKS URL when the lane is usable, else None.

        An endpoint something else already runs (a tor peer container on the
        compose network, a tor daemon on the NAS host) is used as-is when it is
        reachable. Otherwise the image's tor is started. tor keeps its state in
        $HOME/.tor by default and the container's HOME is not writable by the
        unprivileged app user, so HOME is redirected into DATA_DIR. tor 0.4.9
        rejects a custom torrc's option spellings ("Unknown option"), which is
        why the daemon is started with its built-in defaults.
        """
        if not self._tor_enabled():
            # Turning Tor off also stops a daemon this manager started.
            with self._lock:
                stale, self._tor_proc = self._tor_proc, None
            if stale:
                stale.terminate()
            return None
        parsed = self._tor_endpoint()
        if parsed is None:
            log.warning("tor_socks_url is not a socks5 endpoint; Tor lane disabled")
            return None
        url, host, port = parsed
        if self._tor_listening(host, port):
            return url
        if not shutil.which("tor"):
            log.warning("Tor lane enabled but tor is not in the image: add it to the "
                        "Dockerfile apt line, or point tor_socks_url at a tor you run "
                        "yourself")
            return None
        with self._tor_lock:
            if self._tor_proc is not None:
                # A previous start stopped answering; retire it before relaunch.
                self._tor_proc.terminate()
                self._tor_proc = None
            try:
                TOR_DATA_DIR.mkdir(parents=True, exist_ok=True)
            except OSError as exc:
                log.warning("Cannot prepare tor data dir %s: %s", TOR_DATA_DIR, exc)
                return None
            env = dict(os.environ)
            env["HOME"] = str(TOR_DATA_DIR)
            try:
                proc = subprocess.Popen(["tor"], env=env)
            except OSError as exc:
                log.warning("Could not start tor: %s", exc)
                return None
            with self._lock:
                self._tor_proc = proc
            for _ in range(TOR_START_TRIES):
                if self._tor_listening(host, port):
                    log.info("Tor lane ready at %s (circuit still bootstrapping; "
                             "the first requests of the cycle ride yt-dlp's retries)",
                             url)
                    return url
                time.sleep(TOR_START_POLL)
            log.warning("tor never opened its SOCKS listener on %s:%d; Tor lane disabled",
                        host, port)
            with self._lock:
                stale, self._tor_proc = proc, None
            stale.terminate()
            return None

    # -- internals ---------------------------------------------------------
    def _rotate(self):
        if self._pool:
            self._index = (self._index + 1) % len(self._pool)

    def _proxy_enabled(self):
        return get_setting("proxy_enabled", "0") == "1"

    def _probe_every(self):
        try:
            return max(1, int(get_setting("proxy_recovery_probe_every", "10")))
        except (TypeError, ValueError):
            return 10

    def _fetch_proxies(self):
        # Fetch candidate SOCKS5 proxies from ProxyScrape (display_proxies
        # JSON). Returns a list of {"ip","port","country","failures"} dicts,
        # deduped by ip:port. An empty country setting means "all countries".
        countries = (get_setting("proxy_countries", "") or "").strip()
        try:
            timeout_ms = int(get_setting("proxy_timeout_ms", "3000"))
        except (TypeError, ValueError):
            timeout_ms = 3000
        try:
            limit = int(get_setting("proxy_vet_limit", "300"))
        except (TypeError, ValueError):
            limit = 300
        params = {
            "request": "display_proxies",
            "proxy_format": "ipport",
            "format": "json",
            "protocol": "socks5",
            "timeout": str(timeout_ms),
            "limit": str(limit),
        }
        if countries:
            params["country"] = countries
        url = PROXY_API_URL + "?" + urllib.parse.urlencode(params)
        try:
            req = urllib.request.Request(url, headers={"User-Agent": DEFAULT_USER_AGENT})
            with urllib.request.urlopen(req, timeout=30) as resp:
                data = json.loads(resp.read().decode("utf-8"))
        except Exception as exc:
            log.warning("Proxy fetch failed: %s", exc)
            return []
        seen = set()
        out = []
        for p in data.get("proxies", []):
            ip = p.get("ip")
            port = p.get("port")
            if not ip or port is None:
                continue
            key = f"{ip}:{port}"
            if key in seen:
                continue
            try:
                port = int(port)
            except (TypeError, ValueError):
                continue
            seen.add(key)
            country = (p.get("ip_data") or {}).get("countryCode", "")
            out.append({"ip": ip, "port": port, "country": country, "failures": 0})
        return out

    def _vet_sweep(self):
        # Two-phase parallel vetting. Returns a list of viable proxy entries,
        # or [] if none. Respects a cooldown so an exhausted pool does not
        # trigger a full re-sweep on every failed download.
        now = time.time()
        if now - self._last_vet_at < PROXY_VET_COOLDOWN:
            return []
        self._last_vet_at = now
        proxies = self._fetch_proxies()
        if not proxies:
            log.warning("Proxy vetting: no proxies fetched")
            return []
        log.info("Proxy vetting: %d candidates", len(proxies))
        passers = self._quick_connect(proxies)
        log.info("Proxy vetting: %d quick-connect passers", len(passers))
        if not passers:
            return []
        viable = self._thorough_vet(passers)
        log.info("Proxy vetting: %d viable proxies", len(viable))
        return viable

    def _quick_connect(self, proxies):
        # Phase A: a parallel TLS connect to youtube.com via each proxy. Any
        # HTTP response (even 403/429) means the proxy can reach YouTube; only
        # connection/proxy errors are failures.
        try:
            from curl_cffi import requests as cffi_requests
        except ImportError:
            log.warning("curl_cffi unavailable; cannot vet proxies")
            return []

        def check(p):
            url = f"socks5h://{p['ip']}:{p['port']}"
            try:
                cffi_requests.get(
                    "https://www.youtube.com",
                    proxies={"http": url, "https": url},
                    timeout=PROXY_QUICK_TIMEOUT,
                    impersonate="chrome",
                )
                return p
            except Exception:
                return None

        passers = []
        with concurrent.futures.ThreadPoolExecutor(max_workers=PROXY_VET_WORKERS_QUICK) as ex:
            for p in ex.map(check, proxies):
                if p is not None:
                    passers.append(p)
        return passers

    def _thorough_vet(self, passers):
        # Phase B: a real extract+download of a small video via each passer.
        # Only proxies that complete the download are viable.
        candidates = passers[:PROXY_VET_THOROUGH_CAP]
        vet_dir = DATA_DIR / "tmp" / "proxy-vet"
        vet_dir.mkdir(parents=True, exist_ok=True)

        def vet(p):
            url = f"socks5h://{p['ip']}:{p['port']}"
            opts = {
                "quiet": True,
                "no_warnings": True,
                "impersonate": ImpersonateTarget.from_str("chrome"),
                "proxy": url,
                "socket_timeout": PROXY_THOROUGH_TIMEOUT,
                "format": "bv*[height<=360]+ba/b[height<=360]",
                "merge_output_format": "mp4",
                "outtmpl": str(vet_dir / "%(title)s.%(ext)s"),
                "paths": {"temp": str(vet_dir)},
            }
            try:
                with YoutubeDL(opts) as ydl:
                    ydl.extract_info(PROXY_VET_VIDEO, download=True)
                return p
            except Exception:
                return None

        viable = []
        with concurrent.futures.ThreadPoolExecutor(max_workers=PROXY_VET_WORKERS_THOROUGH) as ex:
            for p in ex.map(vet, candidates):
                if p is not None:
                    viable.append(p)
        shutil.rmtree(vet_dir, ignore_errors=True)
        return viable

    def _probe_direct(self):
        # A lightweight direct extraction (no proxy). Returns True if the
        # direct IP is no longer rate-limited (i.e., we have recovered).
        opts = {
            "quiet": True,
            "no_warnings": True,
            "impersonate": ImpersonateTarget.from_str("chrome"),
            "socket_timeout": 15,
        }
        try:
            with YoutubeDL(opts) as ydl:
                ydl.extract_info(PROXY_VET_VIDEO, download=False)
            return True
        except Exception as exc:
            # Only a definite rate-limit means "still throttled"; any other
            # error is inconclusive, so stay in proxy mode to be safe.
            return not is_rate_limited_error(exc)

    def _save_pool(self):
        try:
            PROXY_POOL_PATH.parent.mkdir(parents=True, exist_ok=True)
            payload = {"verified_at": time.time(), "proxies": self._pool}
            PROXY_POOL_PATH.write_text(json.dumps(payload), encoding="utf-8")
        except OSError as exc:
            log.warning("Failed to save proxy pool: %s", exc)

    def _load_pool(self):
        # Load a persisted pool if it is recent enough. Returns a list of proxy
        # entries, or [] if absent/stale/empty.
        try:
            payload = json.loads(PROXY_POOL_PATH.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return []
        verified_at = payload.get("verified_at", 0)
        if time.time() - verified_at > PROXY_POOL_MAX_AGE:
            return []
        proxies = payload.get("proxies", [])
        if not proxies:
            return []
        log.info("Loaded %d persisted proxies (verified %ds ago)",
                 len(proxies), int(time.time() - verified_at))
        return proxies

    def _clear_pool(self):
        try:
            PROXY_POOL_PATH.unlink(missing_ok=True)
        except OSError:
            pass


egress_manager = EgressManager()


def _impersonate_target():
    # TLS/browser impersonation via curl_cffi. "off" (or empty) disables it. A
    # short client name ("chrome", "safari", "firefox") resolves to the newest
    # matching curl_cffi target. Read per call so a settings change applies
    # without a restart. Returns an ImpersonateTarget object (the type the
    # Python API requires) or None when disabled.
    target = (get_setting("tls_impersonate", "chrome") or "").strip().lower()
    if target in ("", "off"):
        return None
    return ImpersonateTarget.from_str(target)


def ydl_opts(download=False, outtmpl=None):
    # Apple-TV-friendly selection: H.264/AVC (avc1) only, never exceeding 1080p.
    # HEVC (hvc1) and VP9/AV1 are deliberately excluded — older Apple TV models
    # do not decode VP9, and the goal is broad compatibility, not max quality.
    # The height constraint is applied to the source video stream, so yt-dlp
    # never downloads 4K/1440p merely to discard or transcode it. Separate
    # video/audio streams are muxed into MP4 by FFmpeg without re-encoding.
    fmt = (
        "(bv*[height<=1080][ext=mp4][vcodec^=avc1]+ba[ext=m4a][acodec^=mp4a])"
        "/(b[height<=1080][ext=mp4][vcodec^=avc1][acodec^=mp4a])"
    )
    opts = {
        "quiet": not download,
        "no_warnings": False,
        "ignoreerrors": False,
        "noplaylist": False,
        "extract_flat": True,
        "skip_download": not download,
        "format": fmt,
        "merge_output_format": "mp4",
        "outtmpl": outtmpl or output_template(),
        # check_formats probes each format by writing a temp file to the "temp"
        # output path, which defaults to the cwd. The container runs
        # unprivileged with cwd=/app (read-only), so pin temp files to a
        # writable dir under DATA_DIR.
        "paths": {"temp": str(DATA_DIR / "tmp")},
        "restrictfilenames": False,
        "windowsfilenames": True,
        "overwrites": False,
        # Sticky per video, restart on mid-video death: Google Video Server
        # (GVS) media URLs are IP/session-bound, so resuming a half-fetched
        # .part file from a *different* egress yields a 403 storm — the classic
        # "downloads keep getting interrupted" symptom. Resume is therefore OFF:
        # the egress manager only rotates at whole-video boundaries (the outer
        # loop), the except-path cleanup deletes hidden partials, and in-run
        # retries below all stay on the same egress within one YoutubeDL.
        "continuedl": False,
        "retries": 10,
        "fragment_retries": 10,
        # 2s between retries gives flaky exits breathing room.
        "retry_sleep": 2,
        "concurrent_fragment_downloads": 4,
        "socket_timeout": 30,
        # Gentle fixed jitter between extraction-stage requests (player/webpage
        # fetches); inter-VIDEO jitter is _human_delay elsewhere.
        "sleep_requests": 0.5,
        # Chunked HTTP at exactly 10MB: yt-dlp's default chunking is disabled
        # (single streaming request) and YouTube throttles chunked fetches
        # above ~10MB — 10MB chunks keep each request under the throttle while
        # letting fragment retries recover mid-file deaths on the same egress.
        "http_chunk_size": 10_000_000,
        # check_formats OFF everywhere. When True, yt-dlp downloads a fragment
        # of EVERY candidate format ("Testing format …") and HEADs every
        # thumbnail ("Testing thumbnail …") during each extraction — ~80 extra
        # requests per video, paid twice over (metadata pass AND the load-info
        # replay re-HEADs thumbnails). That storm was the bulk of per-video
        # traffic and the reason a policy-skipped short cost almost as much as
        # a real download. In practice the format URLs come from the same
        # session minutes before the download; a dead URL lands in the retry
        # and egress-rotation machinery that already guards a mid-video death,
        # which is a better price than 80 probes up front on every video.
        "check_formats": False,
        # Remux (never re-encode) into MP4. -movflags +faststart moves the moov
        # atom to the front of the file so Apple TV can begin playback without
        # first downloading the whole file. No codec args => streams are copied.
        # Extra FFmpeg args are passed via the top-level "postprocessor_args"
        # dict (keyed by "<pp_key>+<exe>"), not per-postprocessor: yt-dlp
        # 2026.8.19 removed the "additional_args" init parameter.
        "postprocessors": [
            {"key": "FFmpegVideoRemuxer", "preferedformat": "mp4"}
        ],
        "postprocessor_args": {
            "videoremuxer+ffmpeg": ["-movflags", "+faststart"]
        },
        # Phase 3: TLS/browser impersonation via curl_cffi. None disables it.
        "impersonate": _impersonate_target(),
    }
    # PO Token provider: point yt-dlp's POT plugin (pip-installed in the image)
    # at the bgutil server. extractor_args values must be lists of strings;
    # the namespace is the plugin's provider name. When the peer container is
    # down the plugin logs "server is not available" once and yt-dlp proceeds
    # token-less — i.e. exactly today's behaviour. See docs/anti-bot-egress.md.
    if get_setting("pot_provider", "1") == "1" and POT_SERVER_DEFAULT:
        opts["extractor_args"] = {
            "youtubepot-bgutilhttp": {"base_url": [POT_SERVER_DEFAULT]}
        }
        # The GVS PO Token has to ride EVERY lane, not only the download one.
        # yt-dlp fetches it while its extractor materialises a format's media
        # URL — i.e. inside whichever YoutubeDL instance did the EXTRACTION. The
        # app extracts in the download=False lane (get_full_info) and hands the
        # download lane a dumped info JSON, which cannot carry the extractor's
        # token-fetch closure (a functools.partial bound to that extractor
        # instance) across the round trip. Attaching visitor_data to the
        # download lane only therefore minted nothing: on a bot-walled egress
        # yt-dlp's own watch-page scrape yields no visitorData (the webpage
        # GET 429s and the initial-data call 403s) and the gate in
        # yt_dlp/extractor/youtube/_video.py ("... and not visitor_data and not
        # self.is_authenticated ...") reports
        # "Unable to fetch GVS PO Token for <client> client: Missing required
        # Visitor Data" and RETURNS WITHOUT CALLING THE PROVIDER — hence the
        # bgutil peer staying silent while media then fails "Sign in to
        # confirm you're not a bot". yt-dlp reads the arg back at
        # yt_dlp/extractor/youtube/_base.py (_extract_visitor_data consults the
        # `youtube:visitor_data` extractor arg before any response scrape), so
        # the value survives the whole extraction.
        vd = get_cached_visitor_data()
        if not vd:
            try:
                vd = learn_visitor_data()
            except Exception as exc:
                log.debug("visitor_data learn failed: %s", exc)
                vd = None
        if vd:
            opts["extractor_args"]["youtube"] = {"visitor_data": [vd]}
    # No yt-dlp opts key here: the nightlies implement -4/--force-ipv4 as
    # dest=source_address (yt_dlp/options.py), so a key literally named
    # "force_ipv4" was an inert attribute on YoutubeDL. IPv4 forcing for
    # yt-dlp's own sockets happens in apply_ipv4_only(), which wraps the
    # process-wide getaddrinfo every yt-dlp layer resolves through.
    # Route yt-dlp's own output (status, format selection, download progress)
    # through the logging system so the web Logs tab can show it. Without a
    # logger, yt-dlp writes straight to stdout, which the log stream never sees.
    # yt-dlp emits all of this at DEBUG; the "verbose yt-dlp" toggle (see
    # apply_ydl_log_setting) raises ydl_logger to DEBUG to reveal it.
    opts["logger"] = ydl_logger_proxy
    # Phase 4/5: route through whichever escalation lane is active - a vetted
    # public SOCKS5 proxy, or the Tor endpoint. yt-dlp's YouTube extractor also
    # hands this proxy to the POT provider (request_proxy -> the bgutil server's
    # `proxy` field), so tokens mint through the same exit that will use them.
    proxy = egress_manager.current_proxy()
    if proxy:
        opts["proxy"] = proxy
    # Phase 1: when TLS impersonation is OFF, pin a consistent, common
    # User-Agent so our requests look like one normal browser rather than
    # yt-dlp's per-process random Chrome. When impersonation is ON we must NOT
    # set a UA: curl_cffi sends the impersonated browser's own UA (matching the
    # TLS fingerprint), and overriding it would create a UA/TLS mismatch —
    # itself a bot signal. (The "user_agent" yt-dlp param is ignored by the
    # Python API; only http_headers overrides the header.)
    if opts["impersonate"] is None:
        opts["http_headers"] = {
            "User-Agent": get_setting("user_agent", DEFAULT_USER_AGENT) or DEFAULT_USER_AGENT,
        }
    return opts


# yt-dlp availability values for videos that require authentication (channel
# membership or YouTube Premium). They appear in a channel's listing but
# cannot be downloaded without cookies, so they must not consume slots in
# the channel's latest-N count.
RESTRICTED_AVAILABILITY = {"subscriber_only", "premium_only"}


def list_channel(channel_url, n):
    # Target the channel's uploads tab (…/videos). Extracting the bare channel
    # URL returns the channel's *tabs* (Videos / Shorts / Live / …) as entries —
    # each carrying the channel ID, not a video ID — so downloads would fail
    # with "This video is unavailable". The uploads tab yields the real videos.
    uploads_url = channel_url.rstrip("/") + "/videos"
    # Members-only / premium-only videos show up in the listing (yt-dlp tags
    # them with an availability badge) but cannot be downloaded without
    # auth. They must not consume slots in the latest-N count, so over-fetch —
    # doubling until enough downloadable entries are found or the listing is
    # exhausted — then drop them before truncating to N.
    opts = ydl_opts(download=False)
    opts["extract_flat"] = True
    cap = max(n * 4, 100)
    while True:
        opts["playlistend"] = cap
        with YoutubeDL(opts) as ydl:
            info = ydl.extract_info(uploads_url, download=False)
        entries = [] if not info else [e for e in (info.get("entries") or []) if e]
        downloadable = [
            e for e in entries
            if e.get("availability") not in RESTRICTED_AVAILABILITY
        ]
        # Shorts never consume a latest-N slot: the spec keeps the newest N
        # long-form uploads per channel, so shorts are dropped BEFORE the
        # N-truncation and before the retry-loop size check.
        downloadable = [e for e in downloadable if not _window_excluded(str(e.get("id") or ""))]
        if len(downloadable) >= n or len(entries) <= cap or cap >= 5000:
            break
        cap = min(cap * 2, 5000)
    result = []
    for e in downloadable[:n]:
        video_id = e.get("id")
        if not video_id:
            continue
        result.append({
            "id": video_id,
            "title": e.get("title") or video_id,
            "url": e.get("url") or f"https://www.youtube.com/watch?v={video_id}",
            "upload_date": e.get("upload_date"),
            "channel": e.get("channel") or e.get("uploader"),
        })
    return result


FEED_ENTRY_LIMIT = 15  # uploads the channel Atom feed always carries


def http_get_text(url, timeout=20, max_bytes=2_000_000, proxy=None):
    # A plain webpage/feed GET — no InnerTube, no bot check. Serves fine even
    # from bot-walled egress: the wall is on player API calls, not page/feed
    # fetches, which is what makes feed-based discovery survivable.
    if proxy:
        # socks5h lanes need requests+pysocks (both ship with yt-dlp); the
        # urllib ProxyHandler cannot speak socks. Used only by the visitor_data
        # learner, whose value is not IP-bound so learning through a proxy is
        # valid wherever it succeeds.
        import requests
        resp = requests.get(url, timeout=timeout,
                            proxies={"http": proxy, "https": proxy},
                            headers={"User-Agent": DEFAULT_USER_AGENT,
                                     "Accept-Language": "en-US,en;q=0.9"})
        resp.raise_for_status()
        return resp.content[:max_bytes].decode("utf-8", errors="replace")
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": DEFAULT_USER_AGENT,
            "Accept-Language": "en-US,en;q=0.9",
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        },
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        raw = resp.read(max_bytes)
    return raw.decode("utf-8", errors="replace")


def resolve_channel_id(channel_url):
    # Channel URLs come as @handle / /c/Name / /user/Name / /channel/UC….
    # The ID is embedded in the URL for the last form; otherwise the channel
    # page's HTML carries "channelId":"UC…" (a plain GET, so this resolves
    # even while the download egress is bot-walled).
    m = re.search(r"/channel/([A-Za-z0-9_-]{16,36})", channel_url)
    if m:
        FEED_ID_OK.add((channel_url, m.group(1)))
        return m.group(1)
    base = re.sub(r"/(videos|shorts|streams|playlists|community|about|search|featured)$", "", channel_url.rstrip("/"))
    try:
        page = http_get_text(base, timeout=20)
    except Exception as exc:
        log.debug("channel-id resolution for %s failed: %s", channel_url, exc)
        return None
    m = re.search(r'<meta property="og:title" content="([^"]*)"', page)
    page_name = html.unescape(m.group(1)).casefold().strip() if m else None
    candidates = [x.group(1) for x in re.finditer(r'"channelId":"([A-Za-z0-9_-]{16,36})"', page)][:5]
    rss = re.search(r'<link[^>]*type="application/rss\+xml"[^>]*href="[^"]*channel_id=([A-Za-z0-9_-]{16,36})"', page)
    if rss:
        candidates.append(rss.group(1))
    # Candidates come from embedded "channelId" occurrences (featured/sub-channel
    # blocks come FIRST on some channels — that resolved @AbsoluteHistory to
    # Timeline's UC and cross-downloaded the wrong channel's whole feed) and the
    # declared RSS link (topic/auto-generated UC on rebranded channels, whose
    # feed 404s — Internet Historian). Neither is authoritative; validate each:
    # its Atom feed must answer and its <author> name must equal the page's og:title.
    # Mismatches (featured channels, rebrand topics) are rejected; losing the
    # feed lane falls back to the tab listing, which is always content-correct.
    seen = set()
    for uc in candidates:
        if uc in seen:
            continue
        seen.add(uc)
        try:
            xml = http_get_text(f"https://www.youtube.com/feeds/videos.xml?channel_id={uc}", timeout=20)
        except Exception:
            continue  # feed for this id does not exist / walled: try next candidate
        a = re.search(r"<author>\s*<name>(.*?)</name>", xml, re.S)
        feed_name = html.unescape(a.group(1)).casefold().strip() if a else None
        if not feed_name or (page_name and feed_name != page_name):
            log.debug("channel-id candidate %s rejected for %s (feed author %r != page title %r)",
                      uc, channel_url, feed_name, page_name)
            continue
        FEED_ID_OK.add((channel_url, uc))
        return uc
    log.debug("no validated feed id for %s; using the tab-listing lane", channel_url)
    return None


def ensure_channel_id(channel_url):
    # Stored channel_id, resolved (and persisted) once when missing.
    with db() as conn:
        row = conn.execute("SELECT channel_id FROM channels WHERE url=?", (channel_url,)).fetchone()
        if row is None:
            return None
        if row["channel_id"]:
            return row["channel_id"]
    cid = resolve_channel_id(channel_url)
    if cid:
        with db() as conn:
            conn.execute("UPDATE channels SET channel_id=? WHERE url=?", (cid, channel_url))
    return cid


def has_download_history(channel_url):
    with db() as conn:
        # Universal EXISTS-subquery form: the `EXISTS(<name> WHERE …)` shorthand
        # (and the alias IN form) are rejected by some sqlite builds with a
        # plain syntax error, which took down whole channel syncs. The correlated
        # subquery form works on every sqlite.
        return bool(conn.execute("SELECT EXISTS(SELECT 1 FROM videos WHERE channel_url=?)", (channel_url,)).fetchone()[0])


def fetch_channel_feed(channel_id):
    """Upload list from the channel's Atom feed (plain GET, no InnerTube).
    Same entry shape as list_channel(). Newest-first."""
    xml = http_get_text(f"https://www.youtube.com/feeds/videos.xml?channel_id={channel_id}", timeout=20)
    m = re.search(r"<author>\s*<name>(.*?)</name>", xml, re.S)
    channel_name = html.unescape(m.group(1)) if m else None
    entries = []
    for chunk in re.findall(r"<entry>(.*?)</entry>", xml, re.S):
        vid = re.search(r"<yt:videoId>([^<]+)", chunk)
        if not vid:
            continue
        # The channel's "all" feed includes uploads from its SUB-CHANNELS
        # (and, less commonly, attributed collab channels). Each entry carries
        # the real uploading channel's <yt:channelId> — filter to the channel
        # we actually track, otherwise sub-channel videos pollute the latest-N
        # window: they create folders we never added, inflate row counts, and
        # push the channel's own recent uploads out of N where retention
        # deletes them and the feed window never re-fetches them.
        entry_cid = re.search(r"<yt:channelId>([^<]+)", chunk)
        if entry_cid and channel_id and entry_cid.group(1) != channel_id:
            log.debug("feed filter: entry %s belongs to sub-channel %s, not %s",
                      vid.group(1), entry_cid.group(1), channel_id)
            continue
        pub = re.search(r"<published>(\d{4}-\d{2}-\d{2})", chunk)
        title = re.search(r"<media:title>(.*?)</media:title>", chunk, re.S)
        entries.append({
            "id": vid.group(1),
            "title": html.unescape(title.group(1)) if title else vid.group(1),
            "url": f"https://www.youtube.com/watch?v={vid.group(1)}",
            "upload_date": pub.group(1).replace("-", "") if pub else None,
            "channel": channel_name,
        })
    # Feed entry order is NOT guaranteed newest-first — sort by the stamp.
    entries.sort(key=lambda e: e["upload_date"] or "", reverse=True)
    return entries


FEED_ID_OK = set()  # (channel_url, channel_id) pairs bound this process lifetime


def _feed_identity_ok(channel_url, cid):
    # A persisted channel_id is trusted blindly by ensure_channel_id, and ids set
    # BEFORE the validated-candidate resolution existed (or after a handle
    # re-point) can answer for a DIFFERENT channel — every cycle then downloads
    # that foreign channel's newest N under the added channel: files land in the
    # other channel's folder, retention churns the foreign rows forever, and the
    # summary email counts videos the added channel never posted. Bind the id to
    # the page: one cheap page GET + one feed GET per (url, cid) per process; a
    # feed author name different from the page og:title proves mismatch (same-UC
    # renames move both names together, so legitimate rebrands keep matching).
    if (channel_url, cid) in FEED_ID_OK:
        return True
    base = re.sub(r"/(videos|shorts|streams|playlists|community|about|search|featured)$",
                  "", channel_url.rstrip("/"))
    try:
        page = http_get_text(base, timeout=20)
    except Exception as exc:
        log.debug("feed identity check: page fetch for %s failed: %s", channel_url, exc)
        return True
    m = re.search(r'<meta property="og:title" content="([^"]*)"', page)
    page_name = html.unescape(m.group(1)).casefold().strip() if m else None
    if not page_name:
        return True
    try:
        xml = http_get_text(f"https://www.youtube.com/feeds/videos.xml?channel_id={cid}", timeout=20)
    except Exception as exc:
        log.debug("feed identity check: feed fetch for %s failed: %s", cid, exc)
        return True  # the feed-404 self-heal path in list_latest owns that case
    a = re.search(r"<author>\s*<name>(.*?)</name>", xml, re.S)
    feed_name = html.unescape(a.group(1)).casefold().strip() if a else None
    if not feed_name:
        return True
    if feed_name != page_name:
        log.warning(
            "stored channel_id %s for %s answers as feed author %r, not the page title %r: "
            "the persisted id points at another channel (stale/poisoned); clearing it to re-resolve",
            cid, channel_url, feed_name, page_name,
        )
        return False
    FEED_ID_OK.add((channel_url, cid))
    return True



def looks_like_short(info):
    # Primary Shorts signal, from the extraction we already do (zero extra
    # requests): portrait frame + <=3 minutes is the practical Shorts
    # signature. Tradeoff to know: a deliberately portrait, sub-3-minute
    # *regular* upload would also be skipped — flip the threshold in here if
    # that ever bites you.
    duration = info.get("duration")
    width = info.get("width")
    height = info.get("height")
    if duration is None or not width or not height:
        return False
    return duration <= 180 and height > width


_WATCH_TYPE_CACHE = {}  # video_id -> (type|None, fail_expiry_monotonic); see below
_WATCH_FAIL_TTL = 900   # seconds a FAILED probe stays cached as "unknown"


_WATCH_PAGE_MAX_BYTES = 8_000_000  # safety bound on one watch page body
_WATCH_PAGE_CHUNK = 262_144
_SHORT_MARKERS = (
    'href="https://www.youtube.com/shorts/',
    'content="https://www.youtube.com/shorts/',
    'href="http://www.youtube.com/shorts/',
    'content="http://www.youtube.com/shorts/',
)
_OFFLINE_MARKER = '"LIVE_STREAM_OFFLINE"'


def _scan_watch_page(resp, chunk=_WATCH_PAGE_CHUNK):
    # Streaming classifier for a watch page body (see watch_type_probe): reads
    # in chunks and returns at the first decisive marker. The carry-over window
    # must be longer than the longest marker (39 bytes) so a marker straddling
    # a chunk boundary is still found. Per-chunk utf-8 decoding with errors=
    # "replace" is safe for this scan: markers are pure ASCII, and a multibyte
    # character split on a chunk boundary only corrupts itself. A normal
    # upload's page carries neither marker, so its body is read to the end
    # (~1.5MB plain HTML GET — cheap, and far cheaper than one player call).
    window = ""
    scanned = 0
    while scanned < _WATCH_PAGE_MAX_BYTES:
        chunk_bytes = resp.read(chunk)
        if not chunk_bytes:
            break
        scanned += len(chunk_bytes)
        window = window + chunk_bytes.decode("utf-8", errors="replace")
        if any(m in window for m in _SHORT_MARKERS):
            return "short"
        if _OFFLINE_MARKER in window:
            return "upcoming_live"
        window = window[-200:]
    return "normal"


def watch_type_probe(video_id):
    # One cheap direct GET classifies the entry type from the SAME canonicalization
    # probe that used to answer only Shorts: regular uploads answer with a watch
    # URL, YouTube 302-redirects Shorts to /shorts/<id> (no longer reliable —
    # desktop /watch pages for Shorts answer in place now, so the body markers
    # below are the workhorse), and a scheduled live event/premiere that has not
    # started carries the offline-playability marker LIVE_STREAM_OFFLINE in the
    # watch page (verified against a real scheduled event AND a real scheduled
    # premiere). A CURRENTLY-airing stream does NOT carry it — its media is
    # downloadable now, so ongoing streams stay on the download path. None =
    # unknown (fetch failed); any other result is cached per video id.
    #
    # The body scan is streaming with NO fixed read cap: on current watch pages
    # the Shorts marker sits ~827KB into the HTML and the premiere marker ~842KB
    # (measured 2026-12-18 against a real short and a real scheduled premiere;
    # full pages run ~1.4-1.6MB). The previous read(800_000) cap missed BOTH
    # markers, so shorts were probed as "normal", passed the window filter, and
    # were only skipped AFTER a full format extraction; scheduled premieres
    # likewise slipped the window filter, occupied a latest-N slot, and failed
    # at extraction. Do not reintroduce a cap below ~1MB.
    if not video_id:
        return None
    cached = _WATCH_TYPE_CACHE.get(video_id)
    if cached is not None:
        t, fail_expiry = cached
        # Positive answers are permanent; failures stay "unknown" only for
        # _WATCH_FAIL_TTL so ONE bad-fetch streak is not re-tried three times
        # per video (window filter, pre-extraction gate, post-extraction
        # backstop) on a 429-walled egress, but a later cycle probes afresh.
        if t is not None or time.monotonic() < fail_expiry:
            return t
    url = f"https://www.youtube.com/watch?v={video_id}"
    try:
        req = urllib.request.Request(url, headers={
            "User-Agent": DEFAULT_USER_AGENT,
            "Accept-Language": "en-US,en;q=0.9",
        })
        with urllib.request.urlopen(req, timeout=20) as resp:
            final = resp.geturl()
            if "/shorts/" in final:
                t = "short"
            else:
                t = _scan_watch_page(resp)
    except Exception as exc:
        log.debug("watch-type probe for %s failed: %s", video_id, exc)
        _WATCH_TYPE_CACHE[video_id] = (None, time.monotonic() + _WATCH_FAIL_TTL)
        return None
    _WATCH_TYPE_CACHE[video_id] = (t, 0)
    return t


def is_short_video(video_id):
    # Tri-state for the extraction lane: True = short, False = regular, None =
    # probe failed. Backed by the shared watch-type probe.
    t = watch_type_probe(video_id)
    return None if t is None else t == "short"


def _short_confirmed(video_id):
    return watch_type_probe(video_id) == "short"


def _window_excluded(video_id):
    # Entries that never occupy a latest-N slot: Shorts are policy-excluded, and
    # a scheduled live event has nothing to archive yet — left in the window it
    # fails at extraction, fires a per-video failure email, and while several
    # events queue up it starves the channel's real uploads out of the window
    # (they age out and never get archived). After the event airs, the SAME feed
    # entry answers as a normal/ended page and a later cycle archives the full VOD.
    t = watch_type_probe(video_id)
    return t in ("short", "upcoming_live")


def list_latest(channel_url, latest_n):
    # RSS-first discovery: listing a channel via yt-dlp is an InnerTube call —
    # the bot-defended surface that gets blocked on bad egress. The Atom feed
    # is a plain GET (one request, no bot defense) carrying the latest 15
    # uploads, so the steady-state refresh uses it and player calls only happen
    # for videos actually downloaded. InnerTube tab listing stays for:
    # - initial seeds when latest_n > 15 (feeds cap at 15 entries; one-time),
    # - channels whose ID could not be resolved,
    # - failed/empty feed fetches (transient feed outage vs empty channel).
    # Feed caveat: members-only uploads are not flagged in the feed, so a
    # restricted video can occupy a slot in the latest-N window; it is skipped
    # cleanly (and never recorded) at download time.
    cid = ensure_channel_id(channel_url)
    if cid and not _feed_identity_ok(channel_url, cid):
        with db() as conn:
            conn.execute("UPDATE channels SET channel_id=NULL WHERE url=?", (channel_url,))
        cid = ensure_channel_id(channel_url)  # validated re-resolve, or None -> tab lane
    if cid and (has_download_history(channel_url) or latest_n <= FEED_ENTRY_LIMIT):
        try:
            entries = fetch_channel_feed(cid)
        except Exception as exc:
            entries = []
            if getattr(exc, "code", None) == 404:
                # A 404 on a known-good-looking UC id means the stored channel_id
                # is stale (renamed/reclaimed handle). Re-resolve once from the
                # channel page (plain GET) and retry the feed; persist the fix
                # so the channel leaves the InnerTube-fallback lane for good.
                new_cid = resolve_channel_id(channel_url)
                if new_cid and new_cid != cid:
                    log.info("RSS feed 404 for %s: stored channel_id %s is stale; re-resolved to %s, retrying feed",
                             channel_url, cid, new_cid)
                    with db() as conn:
                        conn.execute("UPDATE channels SET channel_id=? WHERE url=?", (new_cid, channel_url))
                    try:
                        entries = fetch_channel_feed(new_cid)
                    except Exception as exc2:
                        log.warning("RSS feed retry failed for %s (%s); falling back to the yt-dlp tab listing",
                                    channel_url, exc2)
                        entries = []
            if not entries:
                log.warning("RSS feed fetch failed for %s (%s); falling back to the yt-dlp tab listing",
                            channel_url, exc)
        if entries:
            # Spec: keep the newest N LONG-FORM main-channel uploads. The feed
            # carries no durations, so cheap cached 302 probes decide; if the
            # 15-entry window cannot fill N long-form (short-heavy channel),
            # fall back to the InnerTube uploads tab which sees the full
            # recent history and is itself short-filtered.
            longform = [e for e in entries if not _window_excluded(e["id"])]
            if len(longform) >= latest_n:
                return longform[:latest_n]
            return list_channel(channel_url, latest_n)
    return list_channel(channel_url, latest_n)



def get_full_info(video_url):
    opts = ydl_opts(download=False)
    opts["extract_flat"] = False
    with YoutubeDL(opts) as ydl:
        return ydl.extract_info(video_url, download=False)


def existing(channel_url, video_id):
    with db() as conn:
        row = conn.execute(
            "SELECT * FROM videos WHERE channel_url=? AND video_id=?",
            (channel_url, video_id),
        ).fetchone()
    return row


def record_video(channel_url, info, filepath):
    now = now_iso()
    upload_date = info.get("upload_date") or ""
    channel_name = info.get("channel") or info.get("uploader") or "UnknownChannel"
    title = info.get("title") or info.get("id") or "Untitled"
    with db() as conn:
        conn.execute(
            """INSERT OR IGNORE INTO videos
               (channel_url, channel_name, video_id, title, upload_date, filepath, downloaded_at)
               VALUES (?, ?, ?, ?, ?, ?, ?)""",
            (channel_url, channel_name, info["id"], title, upload_date, str(filepath), now),
        )


def info_to_json_safe(info):
    # Serialize a full extraction result for the load-info round trip. yt-dlp
    # keeps some info fields LAZY (LazyList/PagedList for formats/entries) and
    # may hold raw bytes — plain json.dumps dies on those ("not JSON
    # serializable"), so materialize/decode lazily on demand. Nested lazies
    # recurse because json's default= re-invokes per unserializable object.
    # Contract guards: some extraction variants (bot-walled scrape fallbacks
    # among them) yield `thumbnails` as a single og-image URL STRING rather
    # than a list of dicts, and json happily serializes it as a string —
    # yt-dlp's _sanitize_thumbnails then dies with 'str' object has no
    # attribute 'sort'. Normalize to the documented shape before dumping.
    info = dict(info)
    thumbs = info.get("thumbnails")
    if isinstance(thumbs, str):
        log.warning("extraction returned thumbnails as a bare URL string; wrapping")
        info["thumbnails"] = [{"url": thumbs}]
    fmts = info.get("formats")
    if isinstance(fmts, str):
        log.warning("extraction returned formats as a bare string; dropping")
        info["formats"] = []

    def conv(o):
        if isinstance(o, (LazyList, PagedList)):
            # Materialize the container only; json re-visits each element and
            # re-invokes default() for any nested lazy/bytes values. (Do NOT
            # pre-conv() the elements — dicts/strings must keep native json
            # handling or dict values turn into str() dumps.)
            return [x for x in o]
        if isinstance(o, bytes):
            return o.decode("utf-8", errors="replace")
        return str(o)

    return json.dumps(info, default=conv)


def download_video(channel_url, video_id, info=None):
    video_url = f"https://www.youtube.com/watch?v={video_id}"
    if info is None:
        # Shorts are policy-excluded, and a watch-page probe is one plain GET
        # (usually already cached from the window filter). Confirm the skip
        # BEFORE paying for the full extraction: enumerating every format is
        # the most expensive, most bot-sensitive request in the pipeline, and
        # a confirmed short never needs it. The post-extraction heuristic below
        # stays as the backstop for when the probe could not answer (None).
        if is_short_video(video_id) is True:
            log.warning("Skipping %s: short video, excluded by policy "
                        "(watch-page probe; no extraction attempted)", video_id)
            return None
        info = get_full_info(video_url)
    if not info:
        raise RuntimeError(f"Could not extract metadata for {video_id}")

    # Shorts are excluded from the archive by policy. The heuristic runs first
    # (free — reuses this extraction); the page-canonical probe confirms/catches
    # landscape Shorts. Returns None = skipped; callers must not count or record.
    if looks_like_short(info) or is_short_video(video_id) is True:
        log.warning("Skipping %s (%s): short video, excluded by policy",
                    video_id, info.get("title") or video_id)
        return None

    uploader = safe_filename(info.get("channel") or info.get("uploader") or "UnknownChannel")
    upload_date = info.get("upload_date") or "unknown-date"
    # Videos live in a per-channel subfolder; the channel name is not part of
    # the file name itself. The video ID is part of the name so two videos can
    # never collide.
    channel_dir = VIDEO_DIR / uploader
    channel_dir.mkdir(parents=True, exist_ok=True)
    # Truncate the title to a byte budget so the filename and full path stay
    # within filesystem limits even for very long / non-ASCII titles.
    title = safe_filename(
        info.get("title") or video_id,
        max_bytes=title_budget(channel_dir, upload_date, video_id),
    )
    final_name = f"{upload_date}-{title}-{video_id}.mp4"
    final_path = channel_dir / final_name

    if final_path.exists():
        record_video(channel_url, info, final_path)
        return final_path

    # A stopped container is the interesting case: `docker stop` sends SIGTERM,
    # and a SIGTERM'd process runs neither the except-path cleanup below nor its
    # finally, so the in-flight video leaves hidden artifacts in its channel
    # folder. A .part file is inert by itself (continuedl is off, so yt-dlp
    # rewrites from byte 0 rather than resuming - GVS media URLs are IP/session
    # bound, and resuming across an egress change is the classic 403 storm). The
    # hazard is a kill landing inside ffmpeg's mux: that leaves a TRUNCATED file
    # at the hidden output name itself, while the existence check above looks at
    # the FINAL name and the candidate glob below looks at the hidden one - so
    # the partial gets renamed into the archive, recorded as a complete video,
    # and never fetched again. +faststart keeps the moov atom at the front, so
    # even ffprobe reads it as full length: the damage is invisible to the tools
    # we run. Drop anything a previous attempt left for THIS video before
    # starting (which also stops yt-dlp's own "file already exists" skip, since
    # overwrites is off), so the only candidate below is one this attempt wrote.
    # A complete hidden leftover from an attempt that died between "yt-dlp
    # finished" and "file renamed" is therefore re-fetched instead of adopted -
    # one video's traffic, in exchange for never archiving unfinished bytes.
    stale = [p for p in channel_dir.glob(f".*-{video_id}.*") if p.is_file()]
    if stale:
        log.info("Pruning %d leftover artifact(s) from an interrupted attempt for %s: %s",
                 len(stale), video_id, ", ".join(p.name for p in stale))
        for p in stale:
            p.unlink(missing_ok=True)

    tmp_template = str(channel_dir / f".{upload_date}-{title}-{video_id}.%(ext)s")
    opts = ydl_opts(download=True, outtmpl=tmp_template)
    opts["extract_flat"] = False
    # Single-extraction download: we already hold the full extraction result
    # (get_full_info above), so feed it back to yt-dlp as a load-info JSON
    # instead of letting ydl.download([url]) re-extract the player response —
    # that second InnerTube call doubles the most bot-sensitive traffic per
    # video. download_with_info_file consumes the dumped info and re-extracts
    # from webpage_url itself only on a DownloadError (retry semantics kept).
    # This halves player calls per sync video: 2 -> 1.
    info_file = channel_dir / f".info-{video_id}.json"
    try:
        info_file.write_text(info_to_json_safe(info), encoding="utf-8")
        try:
            with YoutubeDL(opts) as ydl:
                ydl.download_with_info_file(str(info_file))
        except Exception as exc:
            # The load-info lane feeds yt-dlp our dumped extraction shape; on
            # egress-dependent scrape-fallback variants that shape can be
            # degraded (stringified fields, dead thumbnail URLs) and yt-dlp's
            # own retry path dies in places the guards above cannot cover.
            # Absorb whole crash classes instead of chasing each symptom:
            # fall back ONCE to the standard full pipeline (re-extract +
            # download — the pre-optimization behavior) and only then fail.
            log.info("load-info download for %s failed (%r); falling back to full re-extraction download",
                     video_id, str(exc)[:160])
            with YoutubeDL(opts) as ydl:
                ydl.download([video_url])
    except Exception:
        # A10: a failed download can leave an orphaned hidden temp file (and
        # the info JSON) behind; remove them (any extension) before propagating.
        for leftover in channel_dir.glob(f".*-{video_id}.*"):
            try:
                leftover.unlink(missing_ok=True)
            except OSError:
                pass
        raise
    finally:
        info_file.unlink(missing_ok=True)

    candidates = list(channel_dir.glob(f".*-{video_id}.mp4"))
    if not candidates:
        # yt-dlp may have changed the exact temporary name; locate a recent mp4
        # matching the video title/date and use it if there is exactly one.
        candidates = [p for p in channel_dir.glob("*.mp4") if video_id in p.name]
    if not candidates:
        raise RuntimeError(f"Download completed but output file for {video_id} was not found")

    source = candidates[0]
    if not source.stat().st_size:
        # A died merge stage can leave an empty container where the output
        # belongs; an empty file must never become the archive (or the DB row
        # that would suppress fetching the video again).
        source.unlink(missing_ok=True)
        raise RuntimeError(f"Download for {video_id} produced an empty file")
    if final_path.exists():
        source.unlink(missing_ok=True)
    else:
        source.replace(final_path)
    record_video(channel_url, info, final_path)
    return final_path


def enforce_retention(channel_url, latest_n):
    # C1: protected videos are kept in addition to the N most recent and do not
    # count toward N, so the N-most-recent selection considers only non-protected
    # rows. Protected rows are never selected, hence never deleted.
    with db() as conn:
        rows = conn.execute(
            """SELECT id, filepath FROM videos
               WHERE channel_url=? AND protected=0
               ORDER BY CASE WHEN upload_date='' THEN 1 ELSE 0 END,
                        upload_date DESC, downloaded_at DESC""",
            (channel_url,),
        ).fetchall()
    for row in rows[latest_n:]:
        path = Path(row["filepath"])
        try:
            path.unlink(missing_ok=True)
        finally:
            with db() as conn:
                conn.execute("DELETE FROM videos WHERE id=?", (row["id"],))
        log.info("Retention: deleted %s", path)


def is_restricted_error(exc):
    # Auth-gated videos (members-only / premium-only) fail with a
    # server-provided message ("Join this channel to get access to
    # members-only content…"). Match on its stable keywords so such videos
    # can be skipped with a clean warning instead of a full traceback.
    msg = str(exc).lower()
    return "members-only" in msg or "join this channel" in msg or "premium" in msg


def is_age_restricted_error(exc):
    # Age-restricted videos fail with "Sign in to confirm your age…" (plus an
    # "This video is age-restricted" note). This is a per-video auth wall, NOT
    # a bot block: unlike the "sign in to confirm your account" / "you're not a
    # bot" challenges, it must not trigger rate-limit handling. Match only when
    # the sign-in challenge mentions age so the genuine bot challenges keep
    # their rate-limit meaning.
    msg = str(exc).lower()
    return "age-restricted" in msg or ("sign in to confirm" in msg and "age" in msg)


def is_upcoming_live_error(exc):
    # Scheduled live stream / premiere: yt-dlp fails at extraction with the
    # SERVER-provided playabilityStatus reason passed through verbatim, e.g.
    # "This live event will begin in 14 hours." or "Premieres in 19 hours."
    # (measured against a real scheduled premiere — "Premieres in" is
    # YouTube's wording, not a yt-dlp literal, so grep of yt-dlp's source
    # will not find it). Match stable phrases (not bare "begin"/"premiere")
    # so the sync lane can skip permanently-unstarted events instead of
    # emailing them each cycle.
    msg = str(exc).lower()
    return (
        "live event will begin" in msg
        or "will begin in" in msg
        or "will start in" in msg
        or "premieres in" in msg
        or "hasn\'t started yet" in msg
        or "has not started yet" in msg
    )


class RateLimitedError(Exception):
    # Raised when YouTube rate-limits or blocks our requests (HTTP 429,
    # HTTP 403, "sign in to confirm your account", etc.). Distinct from a
    # generic download failure so the sync loop can react (backoff/abort)
    # instead of logging a full traceback and moving on.
    pass


def is_rate_limited_error(exc):
    # YouTube signals rate-limiting / bot-detection with specific messages.
    # Match on stable phrases (not a bare "429"/"403", which can appear in
    # unrelated contexts) so we can react instead of treating it as an
    # ordinary error. A 403 "Forbidden" is treated the same as a 429: it is
    # another anti-bot signal, so it triggers the same backoff/proxy handling.
    # Age-restriction challenges share the "sign in to confirm" prefix with the
    # genuine bot challenges but are a permanent per-video auth wall, so they
    # are excluded here and skipped by the caller instead.
    if is_age_restricted_error(exc):
        return False
    msg = str(exc).lower()
    return any(
        phrase in msg
        for phrase in (
            "too many requests",
            "http error 429",
            "http error 403",
            "403 forbidden",
            "sign in to confirm",
            "request is blocked",
            "rate limit",
        )
    )


def is_proxy_error(exc):
    # A proxy-routed request can fail for reasons unrelated to YouTube: the
    # SOCKS tunnel drops, the proxy can't reach the CDN, or curl_cffi reports a
    # transport error. Match on stable phrases so a bad proxy triggers a
    # rotation (on_proxy_failed) rather than being logged as an ordinary
    # download failure.
    msg = str(exc).lower()
    return any(
        phrase in msg
        for phrase in (
            "proxy",
            "socks",
            "tunnel connection failed",
            "over proxy",
            "curl: (7)",
            "curl: (97)",
            "curl: (35)",
        )
    )


def _proxy_max_rotations():
    # Per-operation retry cap so a single listing fetch or download can never
    # loop forever if every proxy in the pool keeps failing.
    try:
        return max(0, int(get_setting("proxy_max_rotations", "5")))
    except (TypeError, ValueError):
        return 5


def _notify_rate_limited(context, channel_url, exc):
    # Send a distinct email when we get rate-limited, throttled so a persistent
    # block does not spam the inbox. Reuses the SMTP error-email path and its
    # cooldown store (keyed separately from ordinary errors).
    if not (get_setting("smtp_host") or "").strip():
        return
    key = f"rate-limited|{context}"
    now = time.time()
    with email_cooldown_lock:
        last = email_cooldown.get(key)
        if last is not None and now - last < EMAIL_COOLDOWN_SECONDS:
            return
        email_cooldown[key] = now
    body = (
        "YouTube rate-limited or blocked the archiver.\n\n"
        f"Context: {context}\n"
        f"Channel: {channel_url}\n"
        f"Detail: {exc}\n\n"
        f"---\n"
        f"Time: {now_iso()}\n"
        f"Host: {socket.gethostname()}\n"
        f"Version: {APP_VERSION}\n"
    )
    ok, msg = send_email("[video-archiver] Rate limited / blocked", body)
    if ok:
        log.info("Rate-limit email sent")
    else:
        log.warning("Failed to send rate-limit email: %s", msg)


def _handle_rate_limit(context, channel_url, exc, consecutive=1):
    # React to a YouTube rate-limit / bot-detection signal. Returns:
    #   "retry"  -> the egress manager rotated to a fresh proxy; retry the same
    #               operation through it.
    #   None     -> a backoff was applied; the caller continues.
    # and raises RateLimitedError to abort the sync cycle (abort mode, or
    # backoff mode after N consecutive limits).
    action = (get_setting("rate_limit_action", "abort") or "abort").lower()
    log.warning(
        "Rate limited / blocked by YouTube during %s for %s: %s",
        context, channel_url, exc,
    )
    _notify_rate_limited(context, channel_url, exc)
    # Escalate egress: the manager walks the enabled lanes in order (pool
    # rotation, then Tor) and reports which one is now active.
    lane = egress_manager.on_rate_limited()
    if lane != "none":
        log.info("Egress escalated to %s; retrying %s", lane, context)
        return "retry"
    if action == "backoff":
        try:
            backoff = max(0, int(get_setting("rate_limit_backoff_seconds", "600")))
        except (TypeError, ValueError):
            backoff = 600
        if consecutive >= RATE_LIMIT_MAX_CONSECUTIVE:
            log.error(
                "Rate limited %d times in a row; aborting sync cycle", consecutive
            )
            raise RateLimitedError(f"Rate limited {consecutive} consecutive times")
        log.info("Backing off %ds before continuing", backoff)
        time.sleep(backoff)
    else:
        raise RateLimitedError(f"Rate limited during {context}")
    return None


def _human_delay():
    # Sleep a random interval between the configured min and max to mimic the
    # irregular cadence of a human, rather than a tight bot loop. Read per call
    # so a settings change applies without a restart. Min/max are fractional
    # seconds (millisecond precision): whole-second delays are themselves a
    # bot signal, so we keep sub-second resolution and round the drawn delay to
    # milliseconds — a human pause is ~1.347s, never an exact integer or a
    # 17-digit double.
    try:
        lo = max(0.0, float(get_setting("download_delay_min", "5")))
        hi = max(0.0, float(get_setting("download_delay_max", "20")))
    except (TypeError, ValueError):
        lo, hi = 5.0, 20.0
    if hi < lo:
        lo, hi = hi, lo
    delay = round(random.uniform(lo, hi), 3)
    if delay > 0:
        log.debug("Human-like delay: sleeping %.3fs", delay)
        time.sleep(delay)


def sync_channel(channel_url, latest_n):
    log.info("Checking %s (latest_n=%d)", channel_url, latest_n)
    new_videos = 0  # videos downloaded this cycle — feeds the last-run summary
    max_rotations = _proxy_max_rotations()
    # Fetch the listing, retrying through a rotated proxy when the current
    # egress is rate-limited or a proxy fails. Bounded so a bad pool can never
    # loop forever.
    rotations = 0
    while True:
        try:
            entries = list_latest(channel_url, latest_n)
            break
        except Exception as exc:
            if is_rate_limited_error(exc):
                # A rate-limit while fetching the listing is a block signal,
                # not a transient per-video error: react (rotate/backoff/abort).
                if _handle_rate_limit("listing", channel_url, exc) == "retry" \
                        and rotations < max_rotations:
                    rotations += 1
                    continue
                raise
            if is_proxy_error(exc):
                # A bad proxy: rotate and retry through the next one.
                egress_manager.on_proxy_failed()
                if egress_manager.current_proxy() and rotations < max_rotations:
                    rotations += 1
                    continue
                raise
            raise
    # If the channel was added without a display name, learn it from metadata.
    if entries:
        resolved = entries[0].get("channel")
        if resolved:
            with db() as conn:
                row = conn.execute("SELECT name FROM channels WHERE url=?", (channel_url,)).fetchone()
                if row is not None and not row["name"]:
                    conn.execute("UPDATE channels SET name=? WHERE url=?", (resolved, channel_url))
    # Process oldest -> newest so an interrupted initial sync leaves the newest
    # videos to be picked up on the next cycle.
    consecutive_rate_limits = 0
    for entry in reversed(entries):
        if existing(channel_url, entry["id"]):
            continue
        # Per-video rotation budget: retry this video through a rotated proxy
        # when the current egress is rate-limited or a proxy fails.
        rotations = 0
        while True:
            try:
                path = download_video(channel_url, entry["id"])
                if path is None:
                    # Skipped short: neither a download nor an error.
                    break
                log.info("Downloaded: %s", path.name)
                new_videos += 1
                consecutive_rate_limits = 0
                # Phase 4: record the success (drives the recovery probe).
                egress_manager.on_success()
                # Phase 1: human-like pause between downloads.
                _human_delay()
                break
            except Exception as exc:
                if is_upcoming_live_error(exc):
                    # Scheduled live stream/premiere: yt-dlp's EXTRACTION fails
                    # with the server phrase ("This live event will begin in
                    # 14 hours."). A not-yet-started event is permanent, not an
                    # egress/auth problem: skip with a clean warning, no error
                    # email, no rate-limit/proxy reaction, not counted. Once it
                    # airs, its listing entry becomes an ordinary ended VOD and
                    # a later cycle archives it in full.
                    log.warning(
                        "Skipping %s (%s): scheduled live event or premiere, has not started yet",
                        entry["id"], entry["title"],
                    )
                    break
                if is_age_restricted_error(exc):
                    # Age-restricted video: a permanent per-video auth wall,
                    # not a bot block. Skip it and move on to the next video
                    # without touching rate-limit/proxy handling.
                    log.warning(
                        "Skipping %s (%s): age-restricted, requires sign-in cookies",
                        entry["id"], entry["title"],
                    )
                    break
                if is_rate_limited_error(exc):
                    # A genuine block signal (429/403, "sign in to confirm
                    # your account", etc.): react with rotation/backoff/abort.
                    consecutive_rate_limits += 1
                    result = _handle_rate_limit(
                        "download", channel_url, exc,
                        consecutive=consecutive_rate_limits,
                    )
                    if result == "retry" and rotations < max_rotations:
                        rotations += 1
                        continue
                    # Backoff applied (move on) or abort (RateLimitedError
                    # already raised inside _handle_rate_limit).
                    break
                if is_proxy_error(exc):
                    # A bad proxy: rotate and retry this video through the next
                    # one; if no proxy is left, treat it as an ordinary failure.
                    egress_manager.on_proxy_failed()
                    if egress_manager.current_proxy() and rotations < max_rotations:
                        rotations += 1
                        continue
                    report_error(
                        f"Failed downloading {entry['id']} ({entry['title']})", exc
                    )
                    break
                if is_restricted_error(exc):
                    # Auth-gated video: expected and permanent, so skip it with
                    # a clean warning instead of a full traceback.
                    log.warning(
                        "Skipping %s (%s): not publicly available (members-only or premium-only)",
                        entry["id"], entry["title"],
                    )
                    break
                report_error(f"Failed downloading {entry['id']} ({entry['title']})", exc)
                break
    enforce_retention(channel_url, latest_n)
    return new_videos


# ---------------------------------------------------------------------------
# Keep yt-dlp current. The project tracks yt-dlp's nightly (pre-release)
# builds, which change daily, so the build baked into the image goes stale
# quickly. At the start of each sync cycle we ask pip for the newest --pre
# release and reload the yt_dlp modules in this process.
#
# Two things make this non-trivial:
#   * The container runs as an unprivileged user while site-packages is
#     root-owned, so the upgrade must go to the *user* site (--user), which
#     shadows the system install on sys.path. The user site lives under
#     PYTHONUSERBASE (default: HOME/.local), which is not guaranteed to be
#     writable by the app user — pip then fails with
#     "Permission denied: '/root/.local/lib/python3.13/site-packages'". We
#     therefore pin the base to a dedicated appuser-owned directory in the
#     image via PYTHONUSERBASE, set both here (for the pip subprocess) and in
#     the Dockerfile (so the interpreter's sys.path entry matches what pip
#     writes).
#   * A running interpreter caches imported modules in sys.modules, so
#     `pip install --upgrade` alone would not take effect until a restart; we
#     therefore drop the cached yt_dlp modules and re-import, then rebind the
#     two names the app uses (YoutubeDL, ImpersonateTarget) — those are
#     resolved as module globals at call time, so every call site picks up the
#     new classes.
# ---------------------------------------------------------------------------
YTDLP_PACKAGE = "yt-dlp[default,curl-cffi]"
PIP_UPGRADE_TIMEOUT = 180  # seconds; a slow network must not stall a cycle
# Where the --user install goes. Must stay in sync with the Dockerfile's
# PYTHONUSERBASE ENV (see above); override only via the env var. The image
# creates this directory and chowns it to appuser so pip can populate it.
YTDLP_USER_BASE = Path(os.getenv("YTDLP_USER_BASE", "/app/.ytdlp-userbase"))


def _user_site_dir():
    # The site-packages dir pip --user writes into. We ask the interpreter
    # itself (with the same PYTHONUSERBASE pip sees) rather than deriving the
    # path via sysconfig, whose scheme differs across platforms — this is
    # exactly the directory pip installs into, so the re-import finds the new
    # copy. site.py only adds this dir to sys.path if it already existed at
    # interpreter startup, so on the first upgrade after container start it is
    # absent and _reload_ytdlp() must insert it explicitly.
    env = dict(os.environ, PYTHONUSERBASE=str(YTDLP_USER_BASE))
    try:
        proc = subprocess.run(
            [sys.executable, "-m", "site", "--user-site"],
            env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            timeout=15, text=True,
        )
    except Exception:
        return None
    path = (proc.stdout or "").strip()
    return Path(path) if path else None


def _pip_upgrade_ytdlp():
    # Run `pip install --user --upgrade --pre yt-dlp[...]` in a subprocess.
    # Returns True on success. Never raises — a pip failure (e.g. no network)
    # must not abort the sync; we simply keep using the currently installed
    # build.
    cmd = [
        sys.executable, "-m", "pip", "install",
        "--user", "--upgrade", "--pre",
        "--no-cache-dir", "--disable-pip-version-check",
        YTDLP_PACKAGE,
    ]
    # PYTHONUSERBASE decides where --user lands; keep it on the writable data
    # volume rather than whatever HOME happens to be (see comment above).
    env = dict(os.environ, PYTHONUSERBASE=str(YTDLP_USER_BASE))
    try:
        proc = subprocess.run(
            cmd,
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            timeout=PIP_UPGRADE_TIMEOUT,
            text=True,
        )
    except Exception as exc:
        log.warning("yt-dlp upgrade did not run: %s", exc)
        return False
    if proc.returncode != 0:
        log.warning("yt-dlp upgrade failed (exit %d):\n%s",
                    proc.returncode, (proc.stdout or "")[-2000:])
        return False
    log.debug("yt-dlp upgrade output:\n%s", (proc.stdout or "")[-1000:])
    return True


def _reload_ytdlp():
    # Re-import yt_dlp after an upgrade so this running process uses the new
    # build. Drop every cached yt_dlp module and re-import, then rebind the two
    # names the app uses. (curl_cffi is left alone: it is a separate, stable
    # dependency and its C extension should not be hot-reloaded.)
    global YoutubeDL, ImpersonateTarget
    # Make sure the user-site dir pip just installed into is on sys.path *ahead*
    # of the system site-packages. site.py only adds it at interpreter startup
    # when the dir already exists, so on the first upgrade after container start
    # it is missing and the re-import below would otherwise resolve to the stale
    # system copy.
    user_site = _user_site_dir()
    if user_site and user_site.is_dir() and str(user_site) not in sys.path:
        sys.path.insert(0, str(user_site))
    for name in [m for m in sys.modules if m == "yt_dlp" or m.startswith("yt_dlp.")]:
        del sys.modules[name]
    yt_dlp = importlib.import_module("yt_dlp")
    impersonate = importlib.import_module("yt_dlp.networking.impersonate")
    version_mod = importlib.import_module("yt_dlp.version")
    YoutubeDL = yt_dlp.YoutubeDL
    ImpersonateTarget = impersonate.ImpersonateTarget
    return version_mod.__version__, yt_dlp.__file__


def ensure_latest_ytdlp():
    # Upgrade to the newest nightly and reload it. Best-effort: any failure is
    # logged and the cycle proceeds with the currently installed build.
    current = "unknown"
    try:
        current = importlib.import_module("yt_dlp.version").__version__
    except Exception:
        pass
    if not _pip_upgrade_ytdlp():
        return
    try:
        version, path = _reload_ytdlp()
    except Exception as exc:
        log.warning("Failed to reload yt-dlp after upgrade: %s", exc)
        return
    if version != current:
        log.info("yt-dlp updated: %s -> %s (loaded from %s)", current, version, path)
    else:
        log.debug("yt-dlp already current (%s, %s)", version, path)
    install_thumbnail_guard()  # the reloaded class replaced the previous patch


def install_thumbnail_guard():
    # Normalize `thumbnails` inside yt-dlp itself, not just in our dump path:
    # on DownloadError yt-dlp re-extracts the video IN-PROCESS (retry semantics)
    # and bot-walled scrape-fallback variants of that re-extraction carry
    # `thumbnails` as a bare URL string — our info_to_json_safe guard never
    # sees it, and _sanitize_thumbnails dies with 'str' has no attribute 'sort'.
    # Wrapping the class method covers every code path, including those
    # internal re-extractions. Re-applied after each nightly reload because
    # the reload replaced the class object.
    current = YoutubeDL._sanitize_thumbnails
    if getattr(current, "__app_thumbnails_guard__", False):
        return  # already installed on this class object (idempotent)

    orig = current

    def guarded(self, info_dict):
        t = info_dict.get("thumbnails")
        if isinstance(t, str):
            log.warning("thumbnails arrived as a bare URL string (re-extraction variant); wrapping")
            info_dict["thumbnails"] = [{"url": t}]
        elif isinstance(t, dict):
            info_dict["thumbnails"] = [t]
        # Same variant normalizes for `formats`: a scrape fallback can carry the
        # whole list as a string; process_video_result then calls .pop() on its
        # first CHARATER ('str' has no attribute 'pop'). Sanitize runs before
        # that consumer site, so repairing here covers the re-extraction lane.
        f = info_dict.get("formats")
        if isinstance(f, str):
            log.warning("formats arrived as a bare string (re-extraction variant); parsing or dropping")
            try:
                parsed = ast.literal_eval(f)
                info_dict["formats"] = parsed if isinstance(parsed, list) else []
            except (ValueError, SyntaxError):
                info_dict["formats"] = []
        elif isinstance(f, list):
            cleaned = []
            for x in f:
                if isinstance(x, dict):
                    cleaned.append(x)
                elif isinstance(x, str):
                    try:
                        el = ast.literal_eval(x)
                    except (ValueError, SyntaxError):
                        continue
                    if isinstance(el, dict):
                        cleaned.append(el)
            if len(cleaned) != len(f):
                info_dict["formats"] = cleaned
        # Drop dead thumbnail entries outright: empty/non-URL urls make
        # check_thumbnails HEAD a scheme-less request (NoSupportingHandlers
        # crash), and non-dict entries break every downstream consumer.
        th = info_dict.get("thumbnails")
        if isinstance(th, list):
            good = [d for d in th
                    if isinstance(d, dict)
                    and str(d.get("url") or "").startswith(("http://", "https://"))]
            if len(good) != len(th):
                info_dict["thumbnails"] = good
        try:
            return orig(self, info_dict)
        except Exception as exc:
            # Self-heal: whatever the original sanitize chokes on (network
            # HEADs through render paths, malformed shapes we did not
            # enumerate), retry once with thumbnails cleared — sanitize then
            # short-circuits and the download proceeds for the fields that
            # matter. Thumbnail display is not data-critical.
            log.warning("thumbnail pipeline failed (%s); retrying sanitize with thumbnails cleared", exc)
            info_dict["thumbnails"] = []
            return orig(self, info_dict)

    guarded.__app_thumbnails_guard__ = True
    YoutubeDL._sanitize_thumbnails = guarded


def _sync_channels():
    # Shared body of a sync cycle: process every channel with N>0.
    # First make sure we are on the newest yt-dlp nightly (see above). This
    # runs under the sync lock, so no other cycle can use yt_dlp mid-reload.
    ensure_latest_ytdlp()
    EGRESS_STRIKES["n"] = 0
    try:
        learn_visitor_data()  # refresh the POT seed once per cycle (cheap GET)
    except Exception as exc:
        log.debug("visitor_data refresh failed, keeping cached: %s", exc)
    # Per-channel new-video counts collected for the last-run summary.
    channels = load_channels()
    # Randomize per-cycle channel order: a fixed alphabetical scrape sequence
    # repeating identically every cycle is one of the structural signals that
    # separates "script" from "human"; rotation costs nothing here because
    # retention and downloads are order-independent. Rate-limit aborts still
    # stop the remainder of the cycle, just a random remainder instead of a
    # deterministic tail.
    random.shuffle(channels)
    results = []
    for ch in channels:
        if ch["latest_n"] <= 0:
            # C8: channels with N=0 are skipped during the scheduled poll.
            continue
        try:
            new_videos = sync_channel(ch["url"], ch["latest_n"])
        except RateLimitedError as exc:
            # A rate-limit abort stops the whole cycle: continuing to hammer
            # other channels from the same IP would only extend the block.
            log.warning("Stopping sync cycle due to rate limiting: %s", exc)
            break
        except Exception as exc:
            report_error(f"Channel sync failed: {ch['url']}", exc)
            continue
        if EGRESS_STRIKES["n"] >= CONNECT_TIMEOUT_STRIKE_LIMIT:
            log.warning("Stopping sync cycle: %d connect-timeout strikes (curl 28) — "
                        "egress suspect (cold IP, not a bot wall); aborting cycle, the "
                        "next poll retries", EGRESS_STRIKES["n"])
            break
        if new_videos > 0:
            results.append({"name": ch["name"] or ch["url"], "new_videos": new_videos})
    record_last_cycle(results)


def record_last_cycle(results):
    # Snapshot the outcome of a completed sync cycle so the Status tab can show
    # a short "last run" summary. Kept in memory (like last_scheduled_run): a
    # restart simply has no summary yet.
    global last_cycle
    with last_cycle_lock:
        last_cycle = {
            "finished_at": now_iso(),
            "channels": sorted(results, key=lambda r: -r["new_videos"]),
        }


def last_cycle_payload():
    # The last-run summary for /api/status: when the cycle ran, which channels
    # got new videos and how many, plus totals. None until the first cycle
    # completes.
    with last_cycle_lock:
        snapshot = last_cycle
    if snapshot is None:
        return None
    channels = snapshot["channels"]
    # Wall-clock stamp of the finished cycle in the configured timezone, so the
    # Status tab's "Last run" card shows the time the user selected rather than
    # raw UTC. None only if the stored stamp somehow fails to parse.
    try:
        tz = resolve_timezone()
        finished = datetime.fromisoformat(snapshot["finished_at"]).astimezone(tz)
        finished_local = fmt_local(finished, tz)
    except ValueError:
        finished_local = None
    return {
        "finished_at": snapshot["finished_at"],
        "finished_at_local": finished_local,
        "total_new_videos": sum(r["new_videos"] for r in channels),
        "channels_with_new_videos": len(channels),
        "channels": channels,
    }


def build_cycle_summary(cycle):
    # A short, plain-text summary of the last cycle for the status page and the
    # optional email. Only channels that actually got new videos are listed, so
    # the summary stays relevant even with many tracked channels.
    # Show the cycle stamp in the configured timezone (the local form already
    # carries the UTC offset); fall back to the raw ISO stamp if unavailable.
    stamp = (cycle.get("finished_at_local") or cycle["finished_at"])[:16]
    lines = [
        f"Last sync: {stamp}",
        f"New videos: {cycle['total_new_videos']} across "
        f"{cycle['channels_with_new_videos']} channel(s)"
        if cycle["channels"] else "New videos: none",
    ]
    for r in cycle["channels"]:
        lines.append(f"- {r['name']}: {r['new_videos']}")
    return "\n".join(lines)


def maybe_send_cycle_summary_email():
    # When the summary-email toggle is on and SMTP is configured, email the
    # last-cycle summary to the configured recipient. Sent after every cycle —
    # scheduled, manual all-channel refreshes and single-channel refreshes
    # alike. Best-effort: a mail failure is logged, never raised.
    if get_setting("summary_email", "0") != "1":
        return
    cycle = last_cycle_payload()
    if cycle is None:
        return
    ok, msg = send_email("[video-archiver] Last run summary", build_cycle_summary(cycle))
    if ok:
        log.info("Last-run summary email sent")
    else:
        log.warning("Failed to send last-run summary email: %s", msg)


def sync_all():
    if is_paused():
        log.info("Archiver is paused; skipping sync")
        return False
    if not lock.acquire(blocking=False):
        log.info("Sync already running; skipping overlapping cycle")
        return False
    try:
        _sync_channels()
    finally:
        lock.release()
    return True


def sync_all_blocking():
    # Manual "refresh now": wait for the lock (instead of skipping) so the
    # requested cycle always runs to completion, even if the worker is busy.
    if is_paused():
        return
    with lock:
        _sync_channels()


def sync_one_channel_blocking(channel_url):
    # Manual single-channel refresh (the per-row Refresh button): wait for the
    # sync lock like sync_all_blocking, but fetch only this channel's latest
    # N instead of every tracked channel. Channels with latest_n=0 are rejected
    # by the endpoint — list_channel(_, 0) would fetch a 100-entry listing and
    # download nothing, which is pure waste.
    with lock:
        ensure_latest_ytdlp()
        with db() as conn:
            row = conn.execute("SELECT name, latest_n FROM channels WHERE url=?",
                               (channel_url,)).fetchone()
        if row is None:
            return  # deleted while waiting for the lock
        new_videos = sync_channel(channel_url, row["latest_n"])
        results = []
        if new_videos > 0:
            results.append({"name": row["name"] or channel_url,
                            "new_videos": new_videos})
        # Record like a full cycle so the Last-run card and the summary email
        # describe whichever cycle ran last, scheduled or manual.
        record_last_cycle(results)


def _seconds_until_next_run(schedule, tz):
    # Seconds until the next scheduled cycle should start. None means nothing
    # is scheduled (daily mode with no days or times selected). Interval mode
    # anchors on the start of the previous scheduled run so runs stay evenly
    # spaced; the first cycle after startup runs immediately (matching the
    # original behaviour), and a sync that took longer than the interval still
    # gets the small 5 s floor so it cannot hammer in a tight loop.
    global last_scheduled_run
    if schedule["mode"] == "interval":
        if last_scheduled_run is None:
            return 0.0
        wait = schedule["poll_minutes"] * 60 - (time.time() - last_scheduled_run.timestamp())
        return max(5.0, wait) if wait < 0 else wait
    now_local = datetime.now(tz)
    # A bounded sleep always lands a hair past its target, so a run time that has
    # just passed (by up to one tick) must still count as due — otherwise the
    # chunk overshoots the slot and the whole scheduled run is silently skipped.
    # upcoming_runs only returns slots strictly after the probe, hence the
    # look-behind window here.
    probe = now_local - timedelta(seconds=SCHEDULE_TICK_SECONDS)
    # Slots at or before the previous scheduled start have already fired; without
    # this filter the look-behind window could re-fire the same slot.
    runs = [r for r in upcoming_runs(schedule, tz, probe, count=2)
            if last_scheduled_run is None or r > last_scheduled_run]
    if not runs:
        return None
    return max(0.0, (runs[0] - now_local).total_seconds())


def note_schedule_state(schedule, paused):
    # Explain a silent gap ONCE per state. Without this the worker waits, logs
    # nothing, and a missing run leaves the user with no trace to act on - the
    # Schedule card is the only thing that says "none scheduled".
    if paused:
        key = "paused"
        message = ("Paused: the sync worker waits and no cycle will start "
                   "until the switch is turned off")
    else:
        reasons = []
        if not schedule["days"]:
            reasons.append("no schedule_days selected")
        if not schedule["times"]:
            reasons.append("no schedule_times parsed "
                           "(only 'HH:MM' or 'H' tokens count)")
        if not reasons:
            return
        key = "nothing-scheduled:" + "|".join(reasons)
        message = "Nothing is scheduled: " + "; ".join(reasons)
    if schedule_notice["key"] == key:
        return
    schedule_notice["key"] = key
    log.warning(message)


def swallowed_slots(schedule, tz, cycle_start, cycle_end):
    # Daily-mode slots that passed while the worker was still inside this cycle.
    # The wait loop only looks back SCHEDULE_TICK_SECONDS, so a cycle longer than
    # the gap between two wall-clock slots silently eats the ones in between;
    # name them instead of leaving the next run missing with no explanation.
    if schedule["mode"] != "daily":
        return []
    return [r for r in upcoming_runs(schedule, tz, cycle_start, count=8)
            if cycle_start < r <= cycle_end]


def worker():
    # The sync worker is schedule-driven: it re-reads the timezone and schedule
    # settings on every loop iteration and waits in bounded chunks, so edits
    # made on the Settings tab (pause switch, interval, mode, days, times,
    # timezone) take effect without restarting the app.
    #
    # The whole loop body sits inside one guard. This thread is started exactly
    # once at startup, so an exception that escapes the loop body would kill
    # every future scheduled cycle while the web UI keeps serving - and the
    # Logs tab would stay empty because the traceback reaches only the
    # process' stderr. A fault is therefore logged through the app logger
    # (with the traceback, so the raising line is visible), counted, and backed
    # off; after WORKER_FAULT_CRITICAL_AFTER consecutive failing ticks a
    # CRITICAL line says cycles have stopped being scheduled reliably.
    while True:
        try:
            apply_log_level()
            apply_http_log_setting()
            apply_ydl_log_setting()
            if is_paused():
                # Re-check the flag frequently so an unpause takes effect quickly.
                note_schedule_state(None, paused=True)
                time.sleep(PAUSE_POLL_SECONDS)
                continue
            schedule = get_schedule()
            tz = resolve_timezone()
            wait = _seconds_until_next_run(schedule, tz)
            if wait is None:
                # Daily mode with nothing selected: idle, but keep re-reading
                # settings so a later selection takes effect promptly - and say
                # why, so a run that never starts is not a mystery.
                note_schedule_state(schedule, paused=False)
                time.sleep(IDLE_SCHEDULE_SLEEP)
                continue
            worker_faults["n"] = 0  # a healthy scheduling tick ends any streak
            if wait > 0:
                # Sleep at most one chunk; the loop then recomputes the wait with
                # fresh settings, so schedule/timezone edits apply mid-wait.
                time.sleep(min(wait, SCHEDULE_TICK_SECONDS))
                continue
            # Anchor the interval schedule on the *start* of the cycle so runs
            # stay evenly spaced even when a sync takes longer than the interval.
            global last_scheduled_run
            last_scheduled_run = datetime.now(tz)
            cycle_start = last_scheduled_run
            started = time.monotonic()
            try:
                ran_cycle = sync_all()
            except Exception as exc:
                report_error("Sync cycle failed", exc)
                ran_cycle = False
            elapsed = time.monotonic() - started
            log.info("Scheduled sync cycle finished in %.0fs", elapsed)
            # A cycle longer than the gap between two wall-clock slots swallows
            # the slots in between (the wait loop only looks back one tick) - so
            # name them instead of leaving the next run missing silently.
            for slot in swallowed_slots(schedule, tz, cycle_start,
                                        datetime.now(tz)):
                log.warning("Skipped the scheduled slot %s: this cycle started at "
                            "%s and ran %.0fs", fmt_local(slot, tz),
                            fmt_local(cycle_start, tz), elapsed)
            # Email the summary only after a cycle that actually RAN: a skipped
            # cycle (paused, or a manual refresh holding the lock) left the
            # PREVIOUS cycle's record in place, and re-sending that summary each
            # tick told the user about downloads on channels that have none.
            if ran_cycle:
                maybe_send_cycle_summary_email()
        except Exception as exc:
            worker_faults["n"] += 1
            log.exception("Sync worker fault (%d in a row; the worker stays alive "
                          "and re-computes the schedule): %s", worker_faults["n"], exc)
            if worker_faults["n"] == WORKER_FAULT_CRITICAL_AFTER:
                log.critical("Sync worker has faulted %d ticks in a row - cycles "
                             "are not being scheduled; the ERROR line above names "
                             "the raising line", worker_faults["n"])
            time.sleep(min(WORKER_FAULT_SLEEP_MAX,
                           WORKER_FAULT_SLEEP_BASE * 2 ** min(worker_faults["n"] - 1, 6)))


# ---------------------------------------------------------------------------
# On-demand download by URL/ID (B8)
# ---------------------------------------------------------------------------

# In-memory registry of in-flight on-demand downloads (lost on restart, which is
# fine — a completed download is persisted in the DB and on disk).
download_tasks = {}
download_tasks_lock = threading.Lock()

# In-flight state for the manual "refresh now" action (lost on restart, which is
# fine — it only reflects the in-flight manual sync, not persisted state).
refresh_state = {"running": False, "last": None, "error": None}
refresh_state_lock = threading.Lock()


def trigger_refresh(channel_url=None):
    # Kick off an immediate sync cycle in the background. channel_url=None
    # refreshes every tracked channel; a channel URL refreshes just that one
    # (the per-row Refresh button). Returns False if a manual refresh is already
    # in flight — full and single-channel refreshes share one in-flight slot so
    # they can never overlap each other or the scheduled worker's sync.
    with refresh_state_lock:
        if refresh_state["running"]:
            return False
        refresh_state["running"] = True
        refresh_state["error"] = None

    def run():
        try:
            if channel_url is None:
                sync_all_blocking()
            else:
                sync_one_channel_blocking(channel_url)
        except Exception as exc:
            log.exception("Manual refresh failed")
            with refresh_state_lock:
                refresh_state["error"] = str(exc)
        else:
            # A completed manual refresh emails the same last-run summary the
            # scheduled cycle sends — the summary describes whichever cycle
            # ran last, so the user is notified no matter how it was started.
            maybe_send_cycle_summary_email()
        finally:
            with refresh_state_lock:
                refresh_state["running"] = False
                refresh_state["last"] = now_iso()

    threading.Thread(target=run, daemon=True, name="manual-refresh").start()
    return True


def extract_video_id(url_or_id):
    # Accepts a bare video ID or any common YouTube URL form.
    s = (url_or_id or "").strip()
    if not s:
        return None
    if "youtu" in s:
        m = re.search(r"(?:v=|youtu\.be/|/shorts/|/embed/|/live/)([A-Za-z0-9_-]{6,20})", s)
        return m.group(1) if m else None
    return s if re.fullmatch(r"[A-Za-z0-9_-]{6,20}", s) else None


def resolve_or_add_channel(info):
    # Derive the posting channel from the video's metadata. If it is not already
    # in the master list, add it at latest_n=0 (tracked/visible but not actively
    # synced). Returns the channel URL to associate the video with, or None.
    name = info.get("channel") or info.get("uploader") or None
    channel_id = info.get("channel_id") or info.get("uploader_id")
    url = (info.get("uploader_url") or "").strip() or None
    if not url and channel_id:
        url = f"https://www.youtube.com/channel/{channel_id}"
    if not url:
        return None
    url = url.rstrip("/")
    with db() as conn:
        row = conn.execute("SELECT url FROM channels WHERE url=?", (url,)).fetchone()
        if row is not None:
            return row["url"]
        if name:
            # Guard against a duplicate created via a different URL form (e.g. the
            # user added @handle while we derived channel/UC...).
            dup = conn.execute("SELECT url FROM channels WHERE name=?", (name,)).fetchone()
            if dup is not None:
                return dup["url"]
        conn.execute(
            "INSERT INTO channels (url, name, latest_n, added_at) VALUES (?, ?, 0, ?)",
            (url, name, now_iso()),
        )
    return url


def download_by_url(url_or_id):
    # Download a specific video (B8). It is protected by default (C2) and its
    # channel is auto-tracked at N=0 if not already present.
    video_id = extract_video_id(url_or_id)
    if not video_id:
        raise ValueError("Could not parse a YouTube video ID from the input")
    video_url = f"https://www.youtube.com/watch?v={video_id}"
    info = get_full_info(video_url)
    if not info:
        raise RuntimeError(f"Could not extract metadata for {video_id}")
    if looks_like_short(info) or is_short_video(video_id) is True:
        raise ValueError("Short videos are excluded from the archive (policy)")
    channel_url = resolve_or_add_channel(info) or (
        f"unknown:{info.get('channel') or info.get('uploader') or video_id}"
    )
    path = download_video(channel_url, video_id, info=info)
    # video_id is globally unique on YouTube, so this is a safe, unambiguous key.
    with db() as conn:
        conn.execute("UPDATE videos SET protected=1 WHERE video_id=?", (video_id,))
    return path


def start_download_task(url_or_id):
    task_id = secrets.token_hex(8)
    task = {"id": task_id, "status": "running", "video_id": None,
            "message": "Starting…", "error": None}
    with download_tasks_lock:
        download_tasks[task_id] = task
    threading.Thread(target=_run_download_task, args=(task_id, url_or_id),
                     daemon=True, name=f"download-{task_id}").start()
    return task_id


def _run_download_task(task_id, url_or_id):
    def update(**fields):
        with download_tasks_lock:
            download_tasks[task_id].update(fields)
    try:
        video_id = extract_video_id(url_or_id)
        update(video_id=video_id, message=f"Fetching metadata for {video_id}…")
        download_by_url(url_or_id)
        update(status="done", message="Download complete")
    except Exception as exc:
        report_error(f"On-demand download failed: {url_or_id}", exc, force=True)
        update(status="error", error=str(exc), message="Failed: " + str(exc))


@app.get("/health")
def health():
    try:
        with db() as conn:
            channels = conn.execute("SELECT COUNT(*) FROM channels").fetchone()[0]
            videos = conn.execute("SELECT COUNT(*) FROM videos").fetchone()[0]
        return jsonify({
            "status": "ok",
            "version": APP_VERSION,
            "channels": channels,
            "tracked_videos": videos,
            "paused": is_paused(),
        })
    except Exception as e:
        return jsonify({"status": "error", "error": str(e)}), 500


# ---------------------------------------------------------------------------
# Web UI routes (B3/B6). /health stays public (C4); everything else is gated.
# ---------------------------------------------------------------------------

@app.get("/")
@require_auth
def index():
    session.setdefault("csrf", secrets.token_hex(16))
    return render_template("index.html", version=APP_VERSION, csrf_token=session["csrf"])


@app.get("/login")
def login():
    if session.get("authed"):
        return redirect(url_for("index"))
    return render_template("login.html", version=APP_VERSION, error=None)


@app.post("/login")
def login_post():
    if session.get("authed"):
        return redirect(url_for("index"))
    ip = request.remote_addr or "?"
    if _login_locked_out(ip):
        return render_template("login.html", version=APP_VERSION,
                               error="Too many failed attempts — try again in a minute."), 429
    password = request.form.get("password", "")
    if password and secrets.compare_digest(password, WEB_PASSWORD):
        session["authed"] = True
        session.permanent = True
        session["csrf"] = secrets.token_hex(16)
        with login_failures_lock:
            login_failures.pop(ip, None)
        return redirect(url_for("index"))
    _record_login_failure(ip)
    return render_template("login.html", version=APP_VERSION, error="Incorrect password."), 401


@app.post("/logout")
def logout():
    session.clear()
    return redirect(url_for("login"))


@app.get("/api/settings")
@require_auth
def api_get_settings():
    return jsonify(get_settings())


@app.get("/api/timezones")
@require_auth
def api_timezones():
    # Curated list of common IANA zones for the Settings-tab selector, grouped
    # by region. The UI offers these as options; the backend accepts any valid
    # IANA name, so an exotic zone can still be set via the API.
    zones = [
        "UTC",
        "US/Eastern", "US/Central", "US/Mountain", "US/Pacific", "America/Anchorage", "Pacific/Honolulu",
        "America/New_York", "America/Chicago", "America/Denver", "America/Los_Angeles", "America/Phoenix",
        "America/Toronto", "America/Vancouver", "America/Mexico_City", "America/Sao_Paulo", "America/Argentina/Buenos_Aires",
        "Europe/London", "Europe/Dublin", "Europe/Lisbon", "Europe/Madrid", "Europe/Paris", "Europe/Berlin",
        "Europe/Amsterdam", "Europe/Rome", "Europe/Stockholm", "Europe/Warsaw", "Europe/Athens", "Europe/Istanbul",
        "Europe/Moscow", "Europe/Kyiv",
        "Asia/Kolkata", "Asia/Dhaka", "Asia/Bangkok", "Asia/Jakarta", "Asia/Shanghai", "Asia/Hong_Kong",
        "Asia/Tokyo", "Asia/Seoul", "Asia/Singapore", "Asia/Dubai", "Asia/Tehran", "Asia/Kabul",
        "Australia/Sydney", "Australia/Melbourne", "Australia/Brisbane", "Australia/Adelaide", "Australia/Perth",
        "Pacific/Auckland", "Pacific/Fiji",
    ]
    valid = [z for z in zones if is_valid_timezone(z)]
    return jsonify({"timezones": valid})


def _disk_info():
    # Disk usage of the data volume, broken out so the UI can show how much
    # space active videos vs. the orphaned folder consume, plus free space.
    try:
        fs = shutil.disk_usage(DATA_DIR)
        fs_total, fs_used, fs_free = fs.total, fs.used, fs.free
    except OSError:
        fs_total = fs_used = fs_free = None
    videos_total = dir_size(VIDEO_DIR)
    orphaned = dir_size(VIDEO_DIR / "orphaned")
    return {
        "data_total": dir_size(DATA_DIR),
        "videos_total": videos_total,
        "videos_active": max(0, videos_total - orphaned),
        "orphaned": orphaned,
        "fs_total": fs_total,
        "fs_used": fs_used,
        "fs_free": fs_free,
    }


def schedule_payload():
    # The schedule block shared by /api/status and /api/schedule (the latter is
    # polled by the UI on a timer, so it must stay cheap — no disk walk).
    tz = resolve_timezone()
    schedule = get_schedule(tz)
    now_local = datetime.now(tz)
    runs = upcoming_runs(schedule, tz, now_local)
    return {
        "timezone": tz_name(tz),
        "local_time": fmt_local(now_local, tz),
        "local_time_iso": now_local.isoformat(),
        "schedule_mode": schedule["mode"],
        "schedule_days": schedule["days"],
        "schedule_times": schedule["times"],
        "schedule_summary": describe_schedule(schedule, tz),
        "next_runs": [fmt_local(r, tz) for r in runs],
        "next_run_iso": [r.isoformat() for r in runs],
        "last_scheduled_run": (fmt_local(last_scheduled_run, tz)
                               if last_scheduled_run else None),
        "paused": is_paused(),
    }


@app.get("/api/status")
@require_auth
def api_status():
    # Everything the Status tab needs in a single call: run state, versions,
    # uptime, storage, and the schedule (current local time + upcoming runs,
    # resolved in the configured timezone).
    settings = get_settings()
    try:
        ytdlp_version = importlib.import_module("yt_dlp.version").__version__
    except Exception:
        ytdlp_version = "unknown"
    return jsonify({
        "app_version": APP_VERSION,
        "ytdlp_version": ytdlp_version,
        "uptime_seconds": int(time.time() - START_TIME),
        "paused": settings["paused"],
        "poll_minutes": settings["poll_minutes"],
        "schedule_summary": settings.get("schedule_summary"),
        "last_cycle": settings.get("last_cycle"),
        **schedule_payload(),
        **_disk_info(),
    })


@app.get("/api/schedule")
@require_auth
def api_schedule():
    # Schedule-only view: the UI polls this on a timer to keep the Schedule
    # card (next-run times) fresh without re-walking the data directory.
    return jsonify(schedule_payload())


@app.get("/api/logs/stream")
@require_auth
def api_logs_stream():
    # Streams log lines to the Logs tab as Server-Sent Events: recent history
    # first, then a live feed. A keepalive comment is sent every 15s so idle
    # connections (and client disconnects) are detected promptly.
    q = queue.Queue(maxsize=1000)
    with log_subscribers_lock:
        log_subscribers.append(q)

    def generate():
        try:
            with log_buffer_lock:
                history = list(log_buffer)
            for line in history:
                yield "data: " + json.dumps({"line": line}) + "\n\n"
            while True:
                try:
                    line = q.get(timeout=15)
                    yield "data: " + json.dumps({"line": line}) + "\n\n"
                except queue.Empty:
                    yield ": keepalive\n\n"
        finally:
            with log_subscribers_lock:
                if q in log_subscribers:
                    log_subscribers.remove(q)

    return Response(
        generate(),
        mimetype="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


@app.put("/api/settings")
@require_auth
@require_csrf
def api_update_settings():
    data = request.get_json(silent=True) or {}
    errors = {}
    if "poll_minutes" in data:
        try:
            pm = int(data["poll_minutes"])
        except (TypeError, ValueError):
            pm = None
            errors["poll_minutes"] = "must be an integer"
        if pm is not None and not 1 <= pm <= 1440:
            pm = None
            errors["poll_minutes"] = "must be between 1 and 1440"
        if pm is not None:
            set_setting("poll_minutes", pm)
    # Scheduling (see the scheduling section above).
    if "timezone" in data:
        tz_name_value = str(data["timezone"] or "").strip()
        if not is_valid_timezone(tz_name_value):
            errors["timezone"] = ("must be a valid IANA timezone name "
                                  "(e.g. America/New_York, Europe/London, UTC)")
        else:
            set_setting("timezone", tz_name_value)
    if "schedule_mode" in data:
        mode = str(data["schedule_mode"] or "").strip().lower()
        if mode not in SCHEDULE_MODES:
            errors["schedule_mode"] = "must be one of: " + ", ".join(SCHEDULE_MODES)
        else:
            set_setting("schedule_mode", mode)
    if "schedule_days" in data:
        days = parse_schedule_days(data["schedule_days"])
        # Empty is allowed: in daily mode it simply means "nothing scheduled"
        # (the Status tab says so); in interval mode days are ignored.
        set_setting("schedule_days",
                    ",".join(k for k, v in DAY_NAMES.items() if v in days))
    if "schedule_times" in data:
        times = parse_schedule_times(data["schedule_times"])
        set_setting("schedule_times",
                    ",".join(f"{h:02d}:{m:02d}" for (h, m) in times))
    if "log_level" in data:
        level = str(data["log_level"]).upper()
        if level not in VALID_LOG_LEVELS:
            errors["log_level"] = "must be one of: " + ", ".join(VALID_LOG_LEVELS)
        else:
            set_setting("log_level", level)
            apply_log_level()
    if "http_logs" in data:
        set_setting("http_logs", "1" if data["http_logs"] else "0")
        apply_http_log_setting()
    if "ydl_verbose" in data:
        set_setting("ydl_verbose", "1" if data["ydl_verbose"] else "0")
        apply_ydl_log_setting()
    if "paused" in data:
        set_setting("paused", "1" if data["paused"] else "0")
    # SMTP / error-email settings.
    if "smtp_host" in data:
        set_setting("smtp_host", str(data["smtp_host"]).strip())
    if "smtp_port" in data:
        try:
            port = int(data["smtp_port"])
        except (TypeError, ValueError):
            port = None
            errors["smtp_port"] = "must be an integer"
        if port is not None and not 1 <= port <= 65535:
            port = None
            errors["smtp_port"] = "must be between 1 and 65535"
        if port is not None:
            set_setting("smtp_port", port)
    if "smtp_encryption" in data:
        enc = str(data["smtp_encryption"]).lower()
        if enc not in SMTP_ENCRYPTION:
            errors["smtp_encryption"] = "must be one of: " + ", ".join(SMTP_ENCRYPTION)
        else:
            set_setting("smtp_encryption", enc)
    if "smtp_username" in data:
        set_setting("smtp_username", str(data["smtp_username"]).strip())
    if "smtp_password" in data:
        set_setting("smtp_password", str(data["smtp_password"]))
    if "smtp_from" in data:
        set_setting("smtp_from", str(data["smtp_from"]).strip())
    if "smtp_to" in data:
        set_setting("smtp_to", str(data["smtp_to"]).strip())
    if "summary_email" in data:
        set_setting("summary_email", "1" if data["summary_email"] else "0")
    # Anti-detection settings (see dev/PLANNING-antidetect.md).
    if "user_agent" in data:
        ua = str(data["user_agent"]).strip()
        if not ua:
            errors["user_agent"] = "cannot be empty"
        else:
            set_setting("user_agent", ua)
    if "download_delay_min" in data:
        try:
            dmin = float(data["download_delay_min"])
        except (TypeError, ValueError):
            dmin = None
            errors["download_delay_min"] = "must be a number of seconds (ms precision)"
        if dmin is not None and dmin < 0:
            dmin = None
            errors["download_delay_min"] = "must be >= 0"
        if dmin is not None:
            set_setting("download_delay_min", round(dmin, 3))
    if "download_delay_max" in data:
        try:
            dmax = float(data["download_delay_max"])
        except (TypeError, ValueError):
            dmax = None
            errors["download_delay_max"] = "must be a number of seconds (ms precision)"
        if dmax is not None and dmax < 0:
            dmax = None
            errors["download_delay_max"] = "must be >= 0"
        if dmax is not None:
            set_setting("download_delay_max", round(dmax, 3))
    if "rate_limit_action" in data:
        action = str(data["rate_limit_action"]).lower()
        if action not in RATE_LIMIT_ACTIONS:
            errors["rate_limit_action"] = "must be one of: " + ", ".join(RATE_LIMIT_ACTIONS)
        else:
            set_setting("rate_limit_action", action)
    if "rate_limit_backoff_seconds" in data:
        try:
            backoff = int(data["rate_limit_backoff_seconds"])
        except (TypeError, ValueError):
            backoff = None
            errors["rate_limit_backoff_seconds"] = "must be an integer"
        if backoff is not None and backoff < 0:
            backoff = None
            errors["rate_limit_backoff_seconds"] = "must be >= 0"
        if backoff is not None:
            set_setting("rate_limit_backoff_seconds", backoff)
    if "tls_impersonate" in data:
        target = str(data["tls_impersonate"]).strip().lower()
        if target not in TLS_IMPERSONATE_CHOICES:
            errors["tls_impersonate"] = "must be one of: " + ", ".join(TLS_IMPERSONATE_CHOICES)
        else:
            set_setting("tls_impersonate", target)
    # PO Token provider + IPv4 resolution (docs/anti-bot-egress.md).
    if "pot_provider" in data:
        set_setting("pot_provider", "1" if data["pot_provider"] else "0")
    if "force_ipv4" in data:
        set_setting("force_ipv4", "1" if data["force_ipv4"] else "0")
        apply_ipv4_only()  # the socket-layer switch follows the toggle
    # Phase 4: SOCKS5 proxy rotation (see dev/PLANNING-antidetect.md).
    if "proxy_enabled" in data:
        set_setting("proxy_enabled", "1" if data["proxy_enabled"] else "0")
    if "proxy_countries" in data:
        # Comma-separated ISO country codes; empty means "all countries".
        set_setting("proxy_countries", str(data["proxy_countries"]).strip())
    if "proxy_timeout_ms" in data:
        try:
            pto = int(data["proxy_timeout_ms"])
        except (TypeError, ValueError):
            pto = None
            errors["proxy_timeout_ms"] = "must be an integer"
        if pto is not None and pto < 1:
            pto = None
            errors["proxy_timeout_ms"] = "must be >= 1"
        if pto is not None:
            set_setting("proxy_timeout_ms", pto)
    if "proxy_vet_limit" in data:
        try:
            pvl = int(data["proxy_vet_limit"])
        except (TypeError, ValueError):
            pvl = None
            errors["proxy_vet_limit"] = "must be an integer"
        if pvl is not None and pvl < 1:
            pvl = None
            errors["proxy_vet_limit"] = "must be >= 1"
        if pvl is not None:
            set_setting("proxy_vet_limit", pvl)
    if "proxy_recovery_probe_every" in data:
        try:
            pre = int(data["proxy_recovery_probe_every"])
        except (TypeError, ValueError):
            pre = None
            errors["proxy_recovery_probe_every"] = "must be an integer"
        if pre is not None and pre < 1:
            pre = None
            errors["proxy_recovery_probe_every"] = "must be >= 1"
        if pre is not None:
            set_setting("proxy_recovery_probe_every", pre)
    if "proxy_max_rotations" in data:
        try:
            pmr = int(data["proxy_max_rotations"])
        except (TypeError, ValueError):
            pmr = None
            errors["proxy_max_rotations"] = "must be an integer"
        if pmr is not None and pmr < 0:
            pmr = None
            errors["proxy_max_rotations"] = "must be >= 0"
        if pmr is not None:
            set_setting("proxy_max_rotations", pmr)
    # Phase 5: Tor lane.
    if "tor_enabled" in data:
        set_setting("tor_enabled", "1" if data["tor_enabled"] else "0")
    if "tor_priority" in data:
        priority = str(data["tor_priority"]).strip().lower()
        if priority not in TOR_PRIORITIES:
            errors["tor_priority"] = "must be one of: " + ", ".join(TOR_PRIORITIES)
        else:
            set_setting("tor_priority", priority)
    if "tor_socks_url" in data:
        socks = str(data["tor_socks_url"] or "").strip()
        if socks and not TOR_SOCKS_RE.match(socks):
            errors["tor_socks_url"] = ('must look like "socks5h://host:port" '
                                       '(or leave it blank for the default)')
        else:
            set_setting("tor_socks_url", socks)
    if errors:
        return jsonify({"error": errors}), 400
    return jsonify(get_settings())


@app.post("/api/settings/test-email")
@require_auth
@require_csrf
def api_test_email():
    # Send a one-off test message so the user can verify their SMTP settings
    # before relying on them for error reporting.
    ok, msg = send_email(
        "[video-archiver] Test email",
        "This is a test email from your Online Video Archiver.\n"
        "If you received this, your SMTP settings are working and error "
        "reports will be delivered here.",
    )
    if ok:
        return jsonify({"ok": True, "message": "Test email sent — check your inbox."})
    return jsonify({"ok": False, "message": msg}), 400


@app.get("/api/proxy")
@require_auth
def api_proxy_status():
    # Live egress state: direct vs proxy, pool size, active proxy, and when the
    # pool was last vetted. Read-only; the UI polls this to render the status.
    return jsonify(egress_manager.status())


@app.post("/api/proxy/reset")
@require_auth
@require_csrf
def api_proxy_reset():
    # Force direct egress and clear the vetted pool (user-initiated).
    egress_manager.reset()
    return jsonify(egress_manager.status())


@app.get("/api/channels")
@require_auth
def api_list_channels():
    return jsonify(load_channels())


@app.post("/api/channels")
@require_auth
@require_csrf
def api_add_channel():
    data = request.get_json(silent=True) or {}
    url = normalize_channel_url(data.get("url"))
    if not url:
        return jsonify({"error": {"url": "Not a valid YouTube channel URL. Use @handle, "
                                         "https://www.youtube.com/@handle, or "
                                         "https://www.youtube.com/channel/UC..."}}), 400
    if data.get("latest_n") in (None, ""):
        return jsonify({"error": {"latest_n": "Required — how many of the most recent videos "
                                              "to keep (0 = keep only protected videos)"}}), 400
    n = parse_latest_n(data["latest_n"])
    if n is None:
        return jsonify({"error": {"latest_n": "Must be an integer >= 0"}}), 400
    name = (data.get("name") or "").strip() or None
    # Resolve the 24-char channel ID at add time (one plain GET; the feed path
    # needs it later and walled egress still serves page fetches). Failure is
    # non-fatal: the ID is re-attempted lazily on later refreshes.
    channel_id = resolve_channel_id(url)
    with db() as conn:
        cur = conn.execute(
            "INSERT OR IGNORE INTO channels (url, name, latest_n, added_at, channel_id) VALUES (?, ?, ?, ?, ?)",
            (url, name, n, now_iso(), channel_id),
        )
    if cur.rowcount == 0:
        return jsonify({"error": {"url": "Channel already exists"}}), 409
    return jsonify(load_channels()), 201


@app.put("/api/channels")
@require_auth
@require_csrf
def api_update_channel():
    data = request.get_json(silent=True) or {}
    url = normalize_channel_url(data.get("url"))
    if not url:
        return jsonify({"error": {"url": "Not a valid YouTube channel URL"}}), 400
    with db() as conn:
        exists = conn.execute("SELECT 1 FROM channels WHERE url=?", (url,)).fetchone()
    if exists is None:
        return jsonify({"error": {"url": "Channel not found"}}), 404
    sets, params = [], []
    if "name" in data:
        sets.append("name=?")
        params.append((data.get("name") or "").strip() or None)
    if "latest_n" in data:
        n = parse_latest_n(data["latest_n"])
        if n is None:
            return jsonify({"error": {"latest_n": "Must be an integer >= 0"}}), 400
        sets.append("latest_n=?")
        params.append(n)
    if not sets:
        return jsonify({"error": "Nothing to update"}), 400
    with db() as conn:
        conn.execute(f"UPDATE channels SET {', '.join(sets)} WHERE url=?", [*params, url])
    return jsonify(load_channels())


@app.delete("/api/channels")
@require_auth
@require_csrf
def api_delete_channel():
    data = request.get_json(silent=True) or {}
    url = normalize_channel_url(data.get("url"))
    if not url:
        return jsonify({"error": {"url": "Not a valid YouTube channel URL"}}), 400
    with db() as conn:
        exists = conn.execute("SELECT 1 FROM channels WHERE url=?", (url,)).fetchone()
        if exists is None:
            return jsonify({"error": {"url": "Channel not found"}}), 404
        rows = conn.execute("SELECT filepath FROM videos WHERE channel_url=?", (url,)).fetchall()
    # Move the channel's files into an orphaned folder (kept on disk, no longer
    # referenced by the app), then drop the DB rows.
    orphaned_dir = VIDEO_DIR / "orphaned"
    orphaned_dir.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(TZ).strftime("%Y%m%dT%H%M%SZ")
    for row in rows:
        src = Path(row["filepath"])
        if not src.exists():
            continue
        target = orphaned_dir / f"{src.stem}-orphaned-{stamp}{src.suffix}"
        k = 2
        while target.exists():
            target = orphaned_dir / f"{src.stem}-orphaned-{stamp}-{k}{src.suffix}"
            k += 1
        shutil.move(str(src), str(target))
        log.info("Orphaned %s -> %s", src.name, target.name)
    with db() as conn:
        conn.execute("DELETE FROM videos WHERE channel_url=?", (url,))
        conn.execute("DELETE FROM channels WHERE url=?", (url,))
    log.info("Deleted channel %s (%d videos orphaned)", url, len(rows))
    return jsonify(load_channels())


@app.get("/api/videos")
@require_auth
def api_videos():
    with db() as conn:
        rows = conn.execute(
            "SELECT id, channel_name, video_id, title, upload_date, filepath, downloaded_at, protected FROM videos ORDER BY upload_date DESC, downloaded_at DESC"
        ).fetchall()
    return jsonify([dict(r) for r in rows])


@app.patch("/api/videos")
@require_auth
@require_csrf
def api_update_video():
    # B7: toggle a video's "protect" flag. Protected videos are exempt from
    # retention pruning (see enforce_retention / C1).
    data = request.get_json(silent=True) or {}
    vid = data.get("id")
    if vid is None:
        return jsonify({"error": "id is required"}), 400
    if "protected" not in data:
        return jsonify({"error": "nothing to update"}), 400
    protected = 1 if data["protected"] else 0
    with db() as conn:
        cur = conn.execute("UPDATE videos SET protected=? WHERE id=?", (protected, vid))
    if cur.rowcount == 0:
        return jsonify({"error": "video not found"}), 404
    return jsonify({"ok": True, "id": vid, "protected": bool(protected)})


def resolve_video_path(video_id):
    # Look up the stored file path for a video and verify it lives inside the
    # video directory, so file serving can never escape the data dir (B9/B13).
    with db() as conn:
        row = conn.execute("SELECT filepath FROM videos WHERE id=?", (video_id,)).fetchone()
    if row is None:
        return None
    path = Path(row["filepath"]).resolve()
    try:
        path.relative_to(VIDEO_DIR.resolve())
    except ValueError:
        return None
    if not path.is_file():
        return None
    return path


@app.get("/api/videos/<int:video_id>/file")
@require_auth
def api_video_file(video_id):
    # B9 (inline, for the in-UI player) and B13 (attachment, to save to the
    # user's machine) share this range-capable serving path; only the
    # Content-Disposition differs. send_file(conditional=True) answers Range
    # headers with HTTP 206 so seeking works.
    path = resolve_video_path(video_id)
    if path is None:
        return jsonify({"error": "video file not found"}), 404
    as_attachment = request.args.get("disposition") == "attachment"
    return send_file(
        path,
        mimetype="video/mp4",
        as_attachment=as_attachment,
        download_name=path.name if as_attachment else None,
        conditional=True,
    )


@app.post("/api/videos/download")
@require_auth
@require_csrf
def api_start_download():
    # B8: kick off an on-demand download in the background; the client polls
    # /api/videos/download/<task_id> for progress.
    data = request.get_json(silent=True) or {}
    url_or_id = (data.get("url") or "").strip()
    if not url_or_id:
        return jsonify({"error": {"url": "Provide a YouTube video URL or ID"}}), 400
    if not extract_video_id(url_or_id):
        return jsonify({"error": {"url": "Could not parse a YouTube video URL or ID"}}), 400
    task_id = start_download_task(url_or_id)
    return jsonify({"task_id": task_id}), 202


@app.get("/api/videos/download/<task_id>")
@require_auth
def api_download_status(task_id):
    with download_tasks_lock:
        task = download_tasks.get(task_id)
    if task is None:
        return jsonify({"error": "unknown task"}), 404
    return jsonify(task)


@app.post("/api/refresh")
@require_auth
@require_csrf
def api_refresh():
    # Manually trigger an immediate sync cycle (the "Refresh now" button).
    # Respects the pause flag — if paused, nothing downloads.
    if is_paused():
        return jsonify({"error": "Archiver is paused — turn on the running switch first."}), 409
    if not trigger_refresh():
        return jsonify({"status": "already_running"}), 202
    return jsonify({"status": "started"}), 202


@app.post("/api/channels/refresh")
@require_auth
@require_csrf
def api_refresh_channel():
    # Refresh one channel (the per-row "Refresh" button): fetch just this
    # channel's latest N instead of running a full all-channel cycle. Shares
    # refresh_state, so /api/refresh (which the UI polls) reports progress.
    data = request.get_json(silent=True) or {}
    url = normalize_channel_url(data.get("url"))
    if not url:
        return jsonify({"error": {"url": "Not a valid YouTube channel URL"}}), 400
    if is_paused():
        return jsonify({"error": "Archiver is paused — turn on the running switch first."}), 409
    with db() as conn:
        row = conn.execute("SELECT latest_n FROM channels WHERE url=?", (url,)).fetchone()
    if row is None:
        return jsonify({"error": {"url": "Channel not found"}}), 404
    if not row["latest_n"]:
        # Keep-latest 0 channels have no keep window, so there is nothing new
        # they could pull; explain instead of silently downloading nothing.
        return jsonify({"hint": ("This channel keeps no latest videos "
                                 "(keep-latest 0), so there is nothing to "
                                 "refresh — raise its keep-latest number "
                                 "first.")}), 200
    if not trigger_refresh(url):
        return jsonify({"status": "already_running"}), 202
    return jsonify({"status": "started"}), 202


@app.get("/api/refresh")
@require_auth
def api_refresh_status():
    with refresh_state_lock:
        return jsonify(dict(refresh_state))


if __name__ == "__main__":
    if not WEB_PASSWORD:
        log.critical(
            "WEB_PASSWORD is not set. The web UI password is required — set the "
            "WEB_PASSWORD environment variable (e.g. in docker-compose.yml) and restart."
        )
        sys.exit(1)
    if WEB_PASSWORD in PLACEHOLDER_PASSWORDS:
        log.critical(
            "WEB_PASSWORD is set to a placeholder value (%r). Choose a strong, "
            "non-obvious password — the app refuses to start with the example "
            "password from the docs.", WEB_PASSWORD,
        )
        sys.exit(1)
    init_db()
    seed_settings()
    apply_log_level()
    apply_http_log_setting()
    apply_ydl_log_setting()
    # IPv4-only name resolution for the whole process (docs/anti-bot-egress.md
    # "force-ipv4"): smtplib, the app's urllib/probe sockets and yt-dlp's
    # Python networking layers all resolve through here.
    apply_ipv4_only()
    # Ensure the newest yt-dlp nightly (and with it, the POT provider plugin
    # registry) BEFORE the worker and the HTTP server start: a manual on-demand
    # download on a paused, freshly-started container must not run on the older
    # build baked into the image. Cheap no-op after the first upgrade; refresh
    # cycles keep it current as nightlies advance.
    ensure_latest_ytdlp()
    install_thumbnail_guard()  # no-upgrade startup path: patch the image's class
    # A3: start the worker *before* the HTTP server. Its first action is an
    # immediate sync, which now runs in the background so /health is reachable
    # during the (potentially long) initial sync instead of only after it.
    # While paused — the first-run default — that initial sync is a no-op.
    threading.Thread(target=worker, daemon=True, name="sync-worker").start()
    # Fixed port: remap via Docker (ports: "8090:8080"), not via env.
    app.run(host="0.0.0.0", port=8080)
