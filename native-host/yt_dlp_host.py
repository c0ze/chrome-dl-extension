#!/usr/bin/env python3
from __future__ import annotations

import base64
import fcntl
import json
import os
import re
import shlex
import shutil
import signal
import struct
import subprocess
import sys
import threading
import time
import unicodedata
import uuid
from pathlib import Path
from typing import Any, TextIO
from urllib.parse import parse_qsl, parse_qs, unquote, urlencode, urlparse, urlunparse

import curation
import library_check

APP_DIR = Path.home() / ".local" / "share" / "yt-dlp-browser-host"
STATE_DIR = Path.home() / ".local" / "state" / "yt-dlp-browser-host"
CONFIG_PATH = APP_DIR / "config.json"
LOG_PATH = STATE_DIR / "host.log"
JOBS_PATH = STATE_DIR / "downloads.json"
JOBS_LOCK_PATH = STATE_DIR / "downloads.lock"
HANDLES_PATH = STATE_DIR / "handles.json"
HANDLES_LOCK_PATH = STATE_DIR / "handles.lock"
THUMBS_DIR = STATE_DIR / "thumbs"
ARCHIVE_PATH = STATE_DIR / "archive.txt"
FAVORITE_THUMBS_DIR = STATE_DIR / "favorite-thumbs"
MAX_THUMBNAILS_MADE_PER_CALL = 8
MAX_LOG_BYTES = 5 * 1024 * 1024
LOG_BACKUP_PATH = STATE_DIR / "host.log.1"
PRIVATE_FILE_MODE = 0o600
PRIVATE_DIR_MODE = 0o700
DEFAULT_CONFIG = {
    "browser": "chrome",
    "keyring": "",
    "profile": "",
    "download_dir": "~/Downloads",
    "yt_dlp_path": "yt-dlp",
    "player": "mpv",
    "extra_args": [],
}
VALID_BROWSERS = {"chrome", "chromium", "brave", "edge", "firefox"}
VALID_KEYRINGS = {"", "basictext", "gnomekeyring", "kwallet", "kwallet5", "kwallet6"}
# Linux user data directories, relative to $XDG_CONFIG_HOME, matching yt-dlp's.
CHROMIUM_CONFIG_DIRS = {
    "chrome": "google-chrome",
    "chromium": "chromium",
    "brave": "BraveSoftware/Brave-Browser",
    "edge": "microsoft-edge",
}
# Chrome passes the caller origin to the host; workers inherit it through this.
EXTENSION_ID_ENV = "YT_DLP_HOST_EXTENSION_ID"
# Marks yt-dlp and what it starts (ffmpeg) with the job they belong to.
JOB_ID_ENV = "YT_DLP_HOST_JOB_ID"
FILE_MANAGER_TIMEOUT_SECONDS = 5
# Set in a worker process to the attempt it was launched for; None in the host.
WORKER_ATTEMPT: Any = None
EXTENSION_ORIGIN_RE = re.compile(r"chrome-extension://([a-p]{32})/?")
TWITTER_HOSTS = {
    "twitter.com",
    "www.twitter.com",
    "mobile.twitter.com",
    "x.com",
    "www.x.com",
}
TWITTER_STATUS_SEGMENTS = {"status", "statuses"}
TWITTER_USERNAME_RE = re.compile(r"[A-Za-z0-9_]{1,15}")
TWITTER_STATUS_ID_RE = re.compile(r"\d+")
TWITTER_STATUS_PATH_RE = re.compile(r"/status/(\d+)$")
TWITTER_RESERVED_USERNAMES = {
    "home", "explore", "notifications", "messages", "i", "settings", "search", "compose",
    "jobs", "lists", "bookmarks", "communities", "premium", "tos", "privacy", "login",
    "signup", "logout", "account", "intent", "share", "hashtag", "topics",
    "verified-choose", "download",
}
FACEBOOK_HOSTS = {
    "facebook.com",
    "www.facebook.com",
    "m.facebook.com",
    "web.facebook.com",
}
FACEBOOK_RESERVED_SEGMENTS = {
    "reel", "reels", "watch", "groups", "marketplace", "events", "pages",
    "profile.php", "story.php", "photo", "share", "people", "login",
    "settings", "messages", "notifications",
}
FACEBOOK_REEL_ID_RE = re.compile(r"^/reel/(\d+)/?$")
FACEBOOK_VANITY_RE = re.compile(r"^(?=[A-Za-z0-9.\-]{1,60}$)(?=.*[A-Za-z0-9])[A-Za-z0-9.\-]+$")
PROFILE_OUTPUT_TEMPLATE = "%(uploader_id,uploader|unknown-account)S-%(id)s.%(ext)s"

PROVIDERS = (
    {
        "name": "twitter",
        "hosts": TWITTER_HOSTS,
        "canonical_host": "x.com",
        "batch_key": lambda url: twitter_profile_media_username(url),
        "canonical_path": lambda path: canonical_twitter_path(path),
        "strip_query": lambda path: True,
        "template": PROFILE_OUTPUT_TEMPLATE,
    },
    {
        "name": "facebook",
        "hosts": FACEBOOK_HOSTS,
        "canonical_host": "www.facebook.com",
        "batch_key": lambda url: facebook_profile_reels_key(url),
        "canonical_path": lambda path: canonical_facebook_path(path),
        "strip_query": lambda path: FACEBOOK_REEL_ID_RE.match(path) is not None,
        "template": PROFILE_OUTPUT_TEMPLATE,
    },
)


def provider_for_url(raw_url: str) -> dict[str, Any] | None:
    hostname = (urlparse(raw_url).hostname or "").lower()
    for provider in PROVIDERS:
        if hostname in provider["hosts"]:
            return provider
    return None


def batch_target_for_url(raw_url: str) -> dict[str, Any] | None:
    provider = provider_for_url(raw_url)
    if not provider:
        return None
    key = provider["batch_key"](raw_url)
    return {"provider": provider["name"], "key": key} if key else None


def valid_batch_item(raw_url: str, target: dict[str, Any]) -> bool:
    if target["provider"] == "facebook":
        return facebook_reel_id(raw_url) is not None
    if target["provider"] == "twitter":
        owner = twitter_status_username(raw_url)
        return bool(owner) and owner.lower() == str(target["key"]).lower()
    return False


MAX_REMEMBERED_FINISHED_JOBS = 200
MAX_KNOWN_POSTS_PER_HANDLE = 5000
THUMBNAIL_WIDTH = 320
THUMBNAIL_TIMEOUT_SECONDS = 30
MAX_THUMBNAIL_RESPONSE_BYTES = 640 * 1024
JOB_ID_RE = re.compile(r"[0-9a-f]{32}")
VIDEO_SUFFIXES = {".mp4", ".mkv", ".webm", ".mov", ".m4v"}
# Synology metadata (@eaDir), hidden folders and our own _trash are not library content.
LIBRARY_SKIP_PREFIXES = ("@", ".", "_")
# <uploader>-<id>.<ext>, the name PROFILE_OUTPUT_TEMPLATE gives a download.
PREFIXED_FILE_RE = re.compile(r"^([A-Za-z0-9_]{1,15})-(\d{10,})\.")
ARCHIVE_SKIP_MARKER = "has already been recorded in the archive"
MAX_JOBS_IN_RESPONSE = 300
MAX_RESPONSE_BYTES = 768 * 1024
MAX_PROFILE_BATCH_JOBS = 500
MAX_QUEUED_JOBS = 1000
MAX_PROFILE_NAME_CHARS = 512
ACTIVE_STATUSES = {"queued", "running"}
DUPLICATE_BLOCKING_STATUSES = {"queued", "running", "complete"}
RESTARTABLE_STATUSES = {"queued", "failed", "cancelled"}
CANCELLABLE_STATUSES = {"queued", "running"}
JOB_LEASE_SECONDS = 600.0
HEARTBEAT_INTERVAL_SECONDS = 30.0
PROGRESS_PERSIST_SECONDS = 0.5
PROGRESS_PERSIST_PERCENT = 1.0
PROGRESS_UPDATE_KEYS = {"status_detail", "progress", "speed", "eta", "fragment"}
LAUNCH_ATTEMPT_LIMIT = 5
QUEUE_KICK_ATTEMPT_LIMIT = 1
LAUNCH_BACKOFF_BASE_SECONDS = 2.0
LAUNCH_BACKOFF_MAX_SECONDS = 60.0
CANCEL_GRACE_SECONDS = 3.0
# yt-dlp exits with 2 when it rejects its options, before touching the URL.
YT_DLP_OPTION_ERROR_EXIT_CODE = 2
CANCEL_POLL_SECONDS = 0.1
PROC_ROOT = Path("/proc")
PROC_STAT_STATE_INDEX = 0
PROC_STAT_PGRP_INDEX = 2
PROC_STAT_START_TICKS_INDEX = 19
REDACTED = "***"
SENSITIVE_VALUE_FLAGS = {
    "--add-headers",
    "--ap-password",
    "--ap-username",
    "--client-certificate-password",
    "--cookies",
    "--http-header",
    "--netrc-cmd",
    "--password",
    "--twofactor",
    "--username",
    "--video-password",
    "-2",
    "-p",
    "-u",
}
SENSITIVE_SHORT_FLAGS = {"p", "u", "2"}
# yt-dlp's short options that take a value; in a group such as -N2 the rest
# of the argument is that value, not more flags.
VALUE_SHORT_FLAGS = set("2INOPRSafoprtu")
# Real options that are prefixes of a sensitive one; optparse prefers the
# exact match, so these are not abbreviations of it.
EXACT_OPTION_PREFIXES = {"--client-certificate", "--netrc"}
SENSITIVE_KEY_HINTS = (
    "auth",
    "credential",
    "cookie",
    "hash",
    "key",
    "passwd",
    "password",
    "secret",
    "session",
    "sig",
    "token",
)
# To the end of the argument: one argv element may hold spaces.
URL_IN_ARGUMENT_RE = re.compile(r"[A-Za-z][A-Za-z0-9+.\-]*://.+", re.DOTALL)
# yt-dlp --verbose prints each option source, as in "[debug] User config "path": [...]".
CONFIG_DUMP_RE = re.compile(r"(\[debug\] [^\[\]]*config[^\[\]]*): \[")
PROGRESS_RE = re.compile(r"\[download\]\s+(?P<percent>\d+(?:\.\d+)?)%")
SPEED_RE = re.compile(r"\sat\s+(?P<speed>\S+/s)")
ETA_RE = re.compile(r"\sETA\s+(?P<eta>\S+)")
FRAGMENT_RE = re.compile(r"\(frag\s+(?P<fragment>\d+/\d+)\)")
DESTINATION_PREFIX = "[download] Destination: "
MERGE_PREFIX = "[Merger] Merging formats into "
FIXUP_PREFIX = "[Fixup"


def ensure_state() -> None:
    for directory in (APP_DIR, STATE_DIR):
        try:
            directory.mkdir(mode=PRIVATE_DIR_MODE, parents=True, exist_ok=True)
            # mkdir leaves a directory that already exists as it is.
            if directory.stat().st_mode & 0o777 != PRIVATE_DIR_MODE:
                directory.chmod(PRIVATE_DIR_MODE)
        except OSError:
            pass


def open_private(path: Path, mode: str) -> TextIO:
    flags = os.O_WRONLY | os.O_CREAT
    flags |= os.O_APPEND if "a" in mode else os.O_TRUNC
    handle = os.fdopen(os.open(path, flags, PRIVATE_FILE_MODE), mode, encoding="utf-8")
    try:
        os.fchmod(handle.fileno(), PRIVATE_FILE_MODE)
    except OSError:
        pass
    return handle


def rotate_log_if_needed() -> None:
    try:
        if not LOG_PATH.exists() or LOG_PATH.stat().st_size < MAX_LOG_BYTES:
            return
        try:
            LOG_BACKUP_PATH.unlink()
        except FileNotFoundError:
            pass
        LOG_PATH.replace(LOG_BACKUP_PATH)
    except OSError:
        pass


def log_line(message: str) -> None:
    handle = open_log_stream()
    if handle is None:
        return

    try:
        with handle:
            handle.write(f"[{timestamp()}] {message}\n")
    except OSError:
        pass


def open_log_stream() -> TextIO | None:
    ensure_state()
    rotate_log_if_needed()
    try:
        return open_private(LOG_PATH, "a")
    except OSError:
        return None


def write_log_stream(handle: TextIO | None, text: str) -> TextIO | None:
    if handle is None:
        return None

    try:
        handle.write(text)
        handle.flush()
        if handle.tell() < MAX_LOG_BYTES:
            return handle
        handle.close()
    except OSError:
        return None

    return open_log_stream()


def timestamp() -> str:
    return time.strftime("%Y-%m-%d %H:%M:%S")


def parse_timestamp(value: Any) -> float | None:
    text = str(value or "").strip()
    if not text:
        return None

    try:
        return time.mktime(time.strptime(text[:19], "%Y-%m-%d %H:%M:%S"))
    except (ValueError, OverflowError):
        return None


def default_launch_state() -> dict[str, Any]:
    return {"failures": 0, "blocked_until": 0.0}


def normalize_launch_state(candidate: Any) -> dict[str, Any]:
    launch = default_launch_state()
    if not isinstance(candidate, dict):
        return launch

    failures = candidate.get("failures")
    if isinstance(failures, (int, float)) and failures > 0:
        launch["failures"] = int(failures)

    blocked_until = candidate.get("blocked_until")
    if isinstance(blocked_until, (int, float)) and blocked_until > 0:
        launch["blocked_until"] = float(blocked_until)

    return launch


def default_jobs_state() -> dict[str, Any]:
    return {"jobs": [], "launch": default_launch_state()}


def normalize_job(job: dict[str, Any]) -> dict[str, Any]:
    normalized = dict(job)
    normalized.setdefault("id", "")
    normalized.setdefault("url", "")
    normalized.setdefault("source", "extension")
    normalized.setdefault("download_dir", "")
    normalized.setdefault("status", "queued")
    normalized.setdefault("status_detail", "Queued")
    normalized.setdefault("progress", None)
    normalized.setdefault("speed", None)
    normalized.setdefault("eta", None)
    normalized.setdefault("fragment", None)
    normalized.setdefault("filename", None)
    normalized.setdefault("error", None)
    normalized.setdefault("exit_code", None)
    normalized.setdefault("pid", None)
    normalized.setdefault("worker_pid", None)
    normalized.setdefault("worker_start_ticks", None)
    normalized.setdefault("heartbeat", None)
    normalized.setdefault("started_at", None)
    normalized.setdefault("queued_at", normalized.get("started_at"))
    normalized.setdefault("run_started_at", None)
    normalized.setdefault("updated_at", None)
    normalized.setdefault("finished_at", None)
    normalized.setdefault("force_requested_at", None)
    normalized.setdefault("thumb", False)
    if not normalized.get("handle"):
        normalized["handle"] = twitter_status_username(str(normalized.get("url") or "")) or ""
    return normalized


def read_jobs_unlocked() -> dict[str, Any]:
    try:
        with JOBS_PATH.open("r", encoding="utf-8") as handle:
            data = json.load(handle)
    except (OSError, ValueError):
        return default_jobs_state()

    if not isinstance(data, dict):
        return default_jobs_state()

    jobs = data.get("jobs", [])
    if not isinstance(jobs, list):
        return default_jobs_state()

    return {
        "jobs": [normalize_job(job) for job in jobs if isinstance(job, dict)],
        "launch": normalize_launch_state(data.get("launch")),
    }


def write_jobs_unlocked(state: dict[str, Any]) -> None:
    jobs = [normalize_job(job) for job in state.get("jobs", []) if isinstance(job, dict)]
    jobs.sort(key=lambda job: job.get("started_at") or "", reverse=True)
    active_jobs = [job for job in jobs if job.get("status") in ACTIVE_STATUSES]
    finished_jobs = [job for job in jobs if job.get("status") not in ACTIVE_STATUSES]
    trimmed = active_jobs + finished_jobs[:MAX_REMEMBERED_FINISHED_JOBS]
    payload = {"jobs": trimmed, "launch": normalize_launch_state(state.get("launch"))}
    temp_path = JOBS_PATH.with_suffix(".json.tmp")
    with open_private(temp_path, "w") as handle:
        json.dump(payload, handle, indent=2)
        handle.write("\n")
    temp_path.replace(JOBS_PATH)


def mutate_jobs(mutator: Any) -> dict[str, Any]:
    ensure_state()
    with open_private(JOBS_LOCK_PATH, "a") as lock_handle:
        fcntl.flock(lock_handle, fcntl.LOCK_EX)
        state = read_jobs_unlocked()
        reap_stale_jobs(state)
        result = mutator(state)
        write_jobs_unlocked(state)
        fcntl.flock(lock_handle, fcntl.LOCK_UN)
    return result if isinstance(result, dict) else state


def read_jobs_shared() -> dict[str, Any]:
    ensure_state()
    with open_private(JOBS_LOCK_PATH, "a") as lock_handle:
        fcntl.flock(lock_handle, fcntl.LOCK_SH)
        state = read_jobs_unlocked()
        fcntl.flock(lock_handle, fcntl.LOCK_UN)
    return state


def read_proc_stat_fields(pid: Any) -> list[str]:
    if not isinstance(pid, int) or pid <= 1:
        return []

    try:
        with (PROC_ROOT / str(pid) / "stat").open("r", encoding="utf-8") as handle:
            return handle.read().rsplit(")", 1)[-1].split()
    except (OSError, ValueError):
        return []


def proc_stat_number(fields: list[str], index: int) -> int | None:
    if len(fields) <= index:
        return None

    try:
        return int(fields[index])
    except ValueError:
        return None


def process_is_zombie(pid: int) -> bool:
    fields = read_proc_stat_fields(pid)
    return bool(fields) and fields[PROC_STAT_STATE_INDEX] == "Z"


def process_start_ticks(pid: Any) -> int | None:
    return proc_stat_number(read_proc_stat_fields(pid), PROC_STAT_START_TICKS_INDEX)


def process_is_alive(pid: Any) -> bool:
    if not isinstance(pid, int) or pid <= 1:
        return False

    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except OSError:
        return True

    return not process_is_zombie(pid)


def process_identity_matches(pid: Any, start_ticks: Any) -> bool:
    """True only when pid is live and was started at the recorded time.

    PIDs are recycled, so a bare "is this pid alive" test can point at an
    unrelated process. Comparing the start time from /proc pins the identity.
    """
    if not isinstance(start_ticks, int) or not process_is_alive(pid):
        return False

    actual_ticks = process_start_ticks(pid)
    return actual_ticks is not None and actual_ticks == start_ticks


def job_worker_pid(job: dict[str, Any]) -> int | None:
    for key in ("worker_pid", "pid"):
        pid = job.get(key)
        if isinstance(pid, int) and pid > 1:
            return pid

    return None


def job_worker_is_alive(job: dict[str, Any]) -> bool | None:
    """True if the recorded worker runs, False if it is gone, None if unknown."""
    pid = job_worker_pid(job)
    if pid is None:
        return None

    if not process_is_alive(pid):
        return False

    start_ticks = job.get("worker_start_ticks")
    if isinstance(start_ticks, int):
        actual_ticks = process_start_ticks(pid)
        if actual_ticks is not None and actual_ticks != start_ticks:
            return False

    return True


def job_last_seen(job: dict[str, Any]) -> float | None:
    heartbeat = job.get("heartbeat")
    if isinstance(heartbeat, (int, float)):
        return float(heartbeat)

    for key in ("updated_at", "run_started_at", "started_at"):
        parsed = parse_timestamp(job.get(key))
        if parsed is not None:
            return parsed

    return None


def running_job_is_stale(job: dict[str, Any]) -> bool:
    """Worker liveness decides; the lease only covers jobs with no known worker.

    Reaping a job whose worker is still downloading would free the slot and let a
    second yt-dlp write into the same directory, so a verifiably live worker is
    never stale no matter how long its heartbeat has been silent.
    """
    if job.get("status") != "running":
        return False

    worker_is_alive = job_worker_is_alive(job)
    if worker_is_alive is not None:
        return not worker_is_alive

    last_seen = job_last_seen(job)
    if last_seen is None:
        return True

    return time.time() - last_seen > JOB_LEASE_SECONDS


def reap_stale_jobs(state: dict[str, Any]) -> list[dict[str, Any]]:
    now = timestamp()
    reaped = []
    for job in state["jobs"]:
        if not running_job_is_stale(job):
            continue

        job.update(
            {
                "status": "failed",
                "status_detail": "Interrupted",
                "error": "Download worker is no longer running.",
                "exit_code": 1,
                "speed": None,
                "eta": None,
                "updated_at": now,
                "finished_at": now,
            }
        )
        reaped.append(job)
        kill_orphaned_downloads(job)

    return reaped


def kill_orphaned_downloads(job: dict[str, Any]) -> None:
    """SIGKILL the yt-dlp and ffmpeg a dead worker left in its process group.

    They would otherwise keep writing next to a retry of the same job. The
    group id is the worker's pid, which may have been recycled since, so only
    processes carrying this job's id in their environment are touched.
    """
    job_id = str(job.get("id") or "")
    pgid = job_worker_pid(job)
    if not job_id or pgid is None:
        return

    marker = f"{JOB_ID_ENV}={job_id}".encode("utf-8")
    try:
        entries = os.listdir(PROC_ROOT)
    except OSError:
        return

    for entry in entries:
        if not entry.isdigit():
            continue
        fields = read_proc_stat_fields(int(entry))
        if not fields or proc_stat_number(fields, PROC_STAT_PGRP_INDEX) != pgid:
            continue
        try:
            environment = (PROC_ROOT / entry / "environ").read_bytes()
            if marker in environment.split(b"\0"):
                os.kill(int(entry), signal.SIGKILL)
        except OSError:
            continue


def reap_stale_jobs_now() -> None:
    def mutator(state: dict[str, Any]) -> None:
        return None

    mutate_jobs(mutator)


def update_job(job_id: str, updates: dict[str, Any]) -> bool:
    """Apply updates to a job; False when it was cancelled or removed."""
    applied = False

    def mutator(state: dict[str, Any]) -> None:
        nonlocal applied
        for job in state["jobs"]:
            if job.get("id") != job_id:
                continue
            if job.get("status") == "cancelled":
                return
            # A retry reserves the job again under a new attempt; the worker of
            # the old one may still be running and must not write over it.
            if WORKER_ATTEMPT is not None and job.get("attempt") != WORKER_ATTEMPT:
                return

            job.update(updates)
            job["updated_at"] = timestamp()
            job["heartbeat"] = time.time()
            applied = True
            return

    mutate_jobs(mutator)
    return applied


def claim_job(job_id: str, attempt: Any, updates: dict[str, Any]) -> bool:
    """Let a worker take its job only if the reservation it was launched for still stands.

    A cancel can miss a worker that has not recorded its pid yet, and a retry
    can queue or relaunch the same job; the attempt token tells them apart.
    """
    claimed = False

    def mutator(state: dict[str, Any]) -> None:
        nonlocal claimed
        for job in state["jobs"]:
            if job.get("id") != job_id:
                continue
            if job.get("status") != "running" or job.get("attempt") != attempt:
                return

            job.update(updates)
            job["updated_at"] = timestamp()
            job["heartbeat"] = time.time()
            claimed = True
            return

    mutate_jobs(mutator)
    return claimed


def promote_running_jobs(jobs: list[dict[str, Any]]) -> list[dict[str, Any]]:
    running = [job for job in jobs if job.get("status") == "running"]
    if not running:
        return jobs

    return running + [job for job in jobs if job.get("status") != "running"]


def visible_jobs(jobs: list[dict[str, Any]]) -> list[dict[str, Any]]:
    # The running job is the oldest active one, so without promotion it sorts
    # below every newer queued job and falls off the dashboard's short list.
    return promote_running_jobs(jobs)[:MAX_JOBS_IN_RESPONSE]


def encoded_size(payload: dict[str, Any]) -> int:
    return len(json.dumps(payload).encode("utf-8"))


def jobs_within_budget(
    jobs: list[dict[str, Any]],
    build_response: Any,
    budget: int = MAX_RESPONSE_BYTES,
) -> list[dict[str, Any]]:
    """Drop jobs from the tail until the encoded response fits the budget.

    Chrome caps a native message at 1 MB of encoded bytes, and a job count says
    nothing about how many bytes its URL, filename and error text take. Job
    order is left alone unless the payload has to be cut, in which case running
    jobs move to the front so truncation cannot hide them.
    """
    shown = jobs
    promoted = False
    while shown:
        size = encoded_size(build_response(shown))
        if size <= budget:
            break

        if not promoted:
            shown = promote_running_jobs(shown)
            promoted = True

        estimate = int(len(shown) * budget / size)
        shown = shown[: max(0, min(estimate, len(shown) - 1))]

    return shown


def queue_needs_kick(state: dict[str, Any]) -> bool:
    """Whether reading the queue should also try to get it moving again.

    A failed launch can leave jobs queued with nothing running and no stale
    record to notice, so the dashboard poll doubles as the retry trigger. The
    launch backoff keeps a permanently failing launch from spinning.
    """
    jobs = state["jobs"]
    if any(running_job_is_stale(job) for job in jobs):
        return True

    if any(job.get("status") == "running" for job in jobs):
        return False

    if not any(job.get("status") == "queued" for job in jobs):
        return False

    return not launch_is_blocked(state)


def get_jobs() -> dict[str, Any]:
    state = read_jobs_shared()
    if queue_needs_kick(state):
        reap_stale_jobs_now()
        launch_next_queued_job(attempt_limit=QUEUE_KICK_ATTEMPT_LIMIT)
        state = read_jobs_shared()

    jobs = mark_favorites(state["jobs"])
    active_count = sum(1 for job in jobs if job.get("status") == "running")
    queued_count = sum(1 for job in jobs if job.get("status") == "queued")
    failed_count = sum(1 for job in jobs if job.get("status") == "failed")

    def build_response(shown: list[dict[str, Any]]) -> dict[str, Any]:
        return {
            "ok": True,
            "jobs": shown,
            "active_count": active_count,
            "queued_count": queued_count,
            "failed_count": failed_count,
            "total_count": len(jobs),
            "truncated": len(shown) < len(jobs),
        }

    return build_response(jobs_within_budget(visible_jobs(jobs), build_response))


def mark_favorites(jobs: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Copies of the jobs with "favorite" set from vtag's list, by path alone."""
    try:
        with curation.open_favorites(library_root()) as db:
            favorites = {os.path.normpath(path) for path in curation.favorite_paths(db)}
    except Exception as error:  # noqa: BLE001
        log_line(f"Could not read favorites: {error}")
        favorites = set()
    marked = []
    for job in jobs:
        filename = str(job.get("filename") or "").strip().strip('"')
        is_fav = bool(filename) and (
            os.path.normpath(filename) in favorites or os.path.realpath(filename) in favorites
        )
        marked.append({**job, "favorite": is_fav})
    return marked


def normalized_url_key(raw_url: Any) -> str:
    try:
        normalized = normalize_url(str(raw_url))
    except (TypeError, ValueError):
        return str(raw_url or "")

    # A status id names one post whatever the username's case, and x.com/i/status/<id>
    # reaches it with no username at all.
    parsed = urlparse(normalized)
    if (parsed.hostname or "").lower() in TWITTER_HOSTS:
        match = TWITTER_STATUS_PATH_RE.search(parsed.path)
        if match:
            return f"https://x.com/i/status/{match.group(1)}"

    return normalized


def duplicate_url_index(state: dict[str, Any]) -> dict[str, dict[str, Any]]:
    index: dict[str, dict[str, Any]] = {}
    for job in state["jobs"]:
        if job.get("status") in DUPLICATE_BLOCKING_STATUSES:
            index.setdefault(normalized_url_key(job.get("url")), job)

    return index


def duplicate_in_index(index: dict[str, dict[str, Any]], url: str) -> dict[str, Any] | None:
    job = index.get(normalized_url_key(url))
    return normalize_job(job) if job else None


def duplicate_download_for_url(state: dict[str, Any], url: str) -> dict[str, Any] | None:
    return duplicate_in_index(duplicate_url_index(state), url)


def queue_capacity(state: dict[str, Any]) -> int:
    """How many more jobs may be queued before the state file is capped."""
    queued = sum(1 for job in state["jobs"] if job.get("status") == "queued")
    return max(0, MAX_QUEUED_JOBS - queued)


def queue_full_response() -> dict[str, Any]:
    return {
        "ok": False,
        "queue_full": True,
        "error": (
            f"The download queue already holds {MAX_QUEUED_JOBS} waiting jobs. "
            "Let some finish or clear them first."
        ),
    }


def read_message() -> dict[str, Any] | None:
    raw_length = sys.stdin.buffer.read(4)
    if not raw_length:
        return None
    if len(raw_length) != 4:
        raise RuntimeError("Incomplete native message length header.")

    message_length = struct.unpack("<I", raw_length)[0]
    payload = sys.stdin.buffer.read(message_length)
    if len(payload) != message_length:
        raise RuntimeError("Incomplete native message body.")

    return json.loads(payload.decode("utf-8"))


MAX_NATIVE_MESSAGE_BYTES = 1024 * 1024


def send_message(payload: dict[str, Any]) -> None:
    encoded = json.dumps(payload).encode("utf-8")
    if len(encoded) > MAX_NATIVE_MESSAGE_BYTES:
        log_line(f"Response exceeded Chrome native messaging limit ({len(encoded)} bytes)")
        encoded = json.dumps(
            {"ok": False, "error": "The native host response exceeded Chrome's 1 MB message limit."}
        ).encode("utf-8")
    sys.stdout.buffer.write(struct.pack("<I", len(encoded)))
    sys.stdout.buffer.write(encoded)
    sys.stdout.buffer.flush()


def is_sensitive_key(key: str) -> bool:
    lowered = key.lower()
    return any(hint in lowered for hint in SENSITIVE_KEY_HINTS)


def redact_url(raw_url: Any) -> str:
    text = str(raw_url or "")
    try:
        parsed = urlparse(text)
    except ValueError:
        return REDACTED

    if not parsed.scheme or not parsed.netloc:
        return text

    netloc = parsed.netloc
    if "@" in netloc:
        netloc = f"{REDACTED}@{netloc.rsplit('@', 1)[1]}"

    query = parsed.query
    if query:
        pairs = parse_qsl(query, keep_blank_values=True)
        if pairs:
            query = urlencode(
                [(key, REDACTED if is_sensitive_key(key) else value) for key, value in pairs]
            )

    return urlunparse(parsed._replace(netloc=netloc, query=query))


def is_sensitive_flag(flag: str) -> bool:
    if flag in SENSITIVE_VALUE_FLAGS:
        return True
    if flag in EXACT_OPTION_PREFIXES:
        return False
    # optparse accepts any unambiguous prefix of a long option, such as --passw.
    return len(flag) > 3 and flag.startswith("--") and any(
        option.startswith(flag) for option in SENSITIVE_VALUE_FLAGS
    )


def sensitive_short_group(text: str) -> int | None:
    """Index of a credential flag in a short option group such as -qpSECRET.

    Walks the group the way optparse does: the first flag that takes a value
    consumes the rest of the argument.
    """
    if len(text) < 2 or text[0] != "-" or text[1] == "-":
        return None
    for index, character in enumerate(text[1:], start=1):
        if character in SENSITIVE_SHORT_FLAGS:
            return index
        if character in VALUE_SHORT_FLAGS:
            return None
    return None


def redact_command(command: list[str]) -> str:
    parts: list[str] = []
    redact_next = False
    for argument in command:
        text = str(argument)
        if redact_next:
            parts.append(REDACTED)
            redact_next = False
            continue

        if is_sensitive_flag(text):
            parts.append(text)
            redact_next = True
            continue

        flag, separator, _ = text.partition("=")
        if separator and is_sensitive_flag(flag):
            parts.append(f"{flag}={REDACTED}")
            continue

        flag_index = sensitive_short_group(text)
        if flag_index is not None:
            if flag_index + 1 < len(text):
                parts.append(f"{text[: flag_index + 1]}{REDACTED}")
            else:
                parts.append(text)
                redact_next = True
            continue

        # A URL can be the whole argument or follow a flag, as in --proxy=URL.
        parts.append(URL_IN_ARGUMENT_RE.sub(lambda match: redact_url(match.group(0)), text))

    return " ".join(parts)


def notify(summary: str, body: str) -> None:
    try:
        subprocess.run(
            ["notify-send", "--", summary, body],
            check=False,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=5,
        )
    except (OSError, subprocess.SubprocessError):
        return


def choose_download_dir(initial_dir: str | None = None) -> dict[str, Any]:
    initial_path = os.path.expanduser((initial_dir or "").strip())
    commands = []

    if shutil.which("zenity"):
        command = ["zenity", "--file-selection", "--directory", "--title", "Choose Download Folder"]
        if initial_path:
            command.extend(["--filename", initial_path])
        commands.append(command)

    if shutil.which("kdialog"):
        command = ["kdialog", "--title", "Choose Download Folder", "--getexistingdirectory"]
        if initial_path:
            command.append(initial_path)
        commands.append(command)

    if not commands:
        raise RuntimeError("No folder picker found. Install zenity or kdialog.")

    last_error = None
    for command in commands:
        try:
            result = subprocess.run(
                command,
                check=False,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
            )
        except OSError as error:
            last_error = error
            continue

        error_output = result.stderr.strip()
        if result.returncode == 0:
            path = result.stdout.strip()
            if path:
                return {"ok": True, "path": path}
            return {"ok": True, "path": None}

        if result.returncode == 1 and not error_output:
            return {"ok": True, "path": None}

        last_error = error_output or f"{command[0]} exited with {result.returncode}"

    raise RuntimeError(f"Could not open folder picker: {last_error}")


def path_segments(path: str) -> list[str]:
    return [part for part in path.split("/") if part]


def canonical_twitter_path(path: str) -> str:
    parts = path_segments(path)
    for index, part in enumerate(parts[:-1]):
        if part.lower() in TWITTER_STATUS_SEGMENTS and TWITTER_STATUS_ID_RE.fullmatch(parts[index + 1]):
            return "/" + "/".join(parts[:index] + ["status", parts[index + 1]])

    return "/" + "/".join(parts) if parts else ""


def normalize_url(raw_url: str) -> str:
    parsed = urlparse(raw_url)
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        raise ValueError("Only http(s) URLs are supported.")

    parsed = parsed._replace(fragment="")
    provider = provider_for_url(raw_url)
    if provider:
        parsed = parsed._replace(
            netloc=provider["canonical_host"],
            query="" if provider["strip_query"](parsed.path) else parsed.query,
            path=provider["canonical_path"](parsed.path),
        )
    else:
        parsed = parsed._replace(path=parsed.path.rstrip("/"))

    return urlunparse(parsed)


def valid_twitter_username(username: str) -> str | None:
    if not TWITTER_USERNAME_RE.fullmatch(username):
        return None
    if username.lower() in TWITTER_RESERVED_USERNAMES:
        return None

    return username


def twitter_profile_media_username(raw_url: str) -> str | None:
    parsed = urlparse(raw_url)
    if (parsed.hostname or "").lower() not in TWITTER_HOSTS:
        return None

    parts = path_segments(parsed.path)
    if len(parts) < 2 or parts[1].lower() != "media":
        return None

    return valid_twitter_username(parts[0])


def twitter_status_username(raw_url: str) -> str | None:
    parsed = urlparse(raw_url)
    if (parsed.hostname or "").lower() not in TWITTER_HOSTS:
        return None

    parts = path_segments(parsed.path)
    if len(parts) < 3 or parts[1].lower() not in TWITTER_STATUS_SEGMENTS:
        return None
    if not TWITTER_STATUS_ID_RE.fullmatch(parts[2]):
        return None

    return valid_twitter_username(parts[0])


def facebook_reel_id(raw_url: str) -> str | None:
    parsed = urlparse(raw_url)
    if (parsed.hostname or "").lower() not in FACEBOOK_HOSTS:
        return None
    match = FACEBOOK_REEL_ID_RE.match(parsed.path)
    return match.group(1) if match else None


def canonical_facebook_path(path: str) -> str:
    match = FACEBOOK_REEL_ID_RE.match(path)
    return f"/reel/{match.group(1)}" if match else path.rstrip("/")


def facebook_profile_reels_key(raw_url: str) -> str | None:
    parsed = urlparse(raw_url)
    if (parsed.hostname or "").lower() not in FACEBOOK_HOSTS:
        return None

    parts = [part for part in parsed.path.split("/") if part]

    if parts == ["profile.php"]:
        query = parse_qs(parsed.query)
        if "reels_tab" not in query.get("sk", []):
            return None
        candidate = (query.get("id") or [""])[0]
        return candidate if candidate.isdigit() else None

    # /people/<name-segment>/<digits> — the numeric id is the key, matching
    # profile.php?id=<digits> so the same profile keys the same batch however
    # it is reached. Checked before the two-segment vanity rule below since it
    # is a structurally different (three-segment) form.
    if len(parts) == 3 and parts[0].lower() == "people":
        query = parse_qs(parsed.query)
        if "reels_tab" not in query.get("sk", []):
            return None
        candidate = parts[2]
        return candidate if candidate.isdigit() else None

    if len(parts) == 2 and parts[1].lower() == "reels":
        candidate = parts[0]
        if candidate.lower() in FACEBOOK_RESERVED_SEGMENTS:
            return None
        return candidate if FACEBOOK_VANITY_RE.match(candidate) else None

    return None


def facebook_people_url_name(raw_url: str) -> str | None:
    """The percent-decoded name segment from a /people/<name>/<digits> URL.

    Returns None for any other URL shape, and never raises on malformed
    percent-encoding — the caller falls back to the numeric id in that case.
    """
    parsed = urlparse(raw_url)
    if (parsed.hostname or "").lower() not in FACEBOOK_HOSTS:
        return None

    parts = [part for part in parsed.path.split("/") if part]
    if len(parts) != 3 or parts[0].lower() != "people":
        return None

    try:
        decoded = unquote(parts[1], errors="strict")
    except (UnicodeDecodeError, ValueError):
        return None

    decoded = decoded.strip()
    return decoded or None


# yt-dlp runs -P through expandvars, so "$" would send files somewhere other
# than the folder the host records and opens.
FORBIDDEN_PATH_CHARS = set('/\\:*?"<>|$')
# Bidi overrides and isolates can disguise a folder name; joiners stay, since
# scripts such as Persian need them.
BIDI_CONTROL_CHARS = set("\u202a\u202b\u202c\u202d\u202e\u2066\u2067\u2068\u2069")
MAX_PATH_PART_BYTES = 255


def safe_path_part(value: str, fallback: str = "download") -> str:
    normalized = unicodedata.normalize("NFC", str(value or ""))
    # Bound the work before character sanitisation to prevent DoS on multi-megabyte inputs
    if len(normalized) > MAX_PATH_PART_BYTES * 4:
        normalized = normalized[: MAX_PATH_PART_BYTES * 4]
    cleaned = "".join(
        "_"
        if character in FORBIDDEN_PATH_CHARS
        or character in BIDI_CONTROL_CHARS
        or unicodedata.category(character) == "Cc"
        else character
        for character in normalized
    )
    cleaned = cleaned.strip(" ._")

    # Single-pass truncation: encode once, slice at byte cap, decode safely
    encoded = cleaned.encode("utf-8")
    if len(encoded) > MAX_PATH_PART_BYTES:
        cleaned = encoded[:MAX_PATH_PART_BYTES].decode("utf-8", errors="ignore")
    cleaned = cleaned.strip(" ._")

    if not cleaned or cleaned in {".", ".."}:
        return safe_path_part(fallback) if fallback and fallback != value else "download"
    return cleaned


def config_for_response(config: dict[str, Any]) -> dict[str, Any]:
    return {
        "browser": config["browser"],
        "keyring": config.get("keyring", ""),
        "profile": config["profile"],
        "download_dir": config["download_dir"],
        "yt_dlp_path": config["yt_dlp_path"],
        "player": config.get("player", DEFAULT_CONFIG["player"]),
        "extra_args": list(config["extra_args"]),
    }


def normalize_config(candidate: dict[str, Any]) -> dict[str, Any]:
    config = DEFAULT_CONFIG.copy()
    config.update(candidate)

    browser = str(config["browser"]).strip().lower()
    if browser not in VALID_BROWSERS:
        raise ValueError(f"Unsupported browser '{browser}'.")

    keyring = str(config["keyring"]).strip().lower()
    if keyring not in VALID_KEYRINGS:
        raise ValueError(f"Unsupported cookie keyring '{keyring}'.")

    download_dir = str(config["download_dir"]).strip() or "~/Downloads"
    resolve_download_dir(download_dir)
    yt_dlp_path = str(config["yt_dlp_path"]).strip() or "yt-dlp"
    profile = str(config["profile"]).strip()
    player = str(config["player"]).strip() or DEFAULT_CONFIG["player"]
    player_command(player)

    raw_extra_args = config.get("extra_args", [])
    if not isinstance(raw_extra_args, list):
        raise ValueError("extra_args must be a list of strings.")

    extra_args = []
    for value in raw_extra_args:
        arg = str(value).strip()
        if arg:
            extra_args.append(arg)

    return {
        "browser": browser,
        "keyring": keyring,
        "profile": profile,
        "download_dir": download_dir,
        "yt_dlp_path": yt_dlp_path,
        "player": player,
        "extra_args": extra_args,
    }


def load_config() -> dict[str, Any]:
    ensure_state()
    try:
        config_exists = CONFIG_PATH.exists()
    except OSError:
        config_exists = False

    if not config_exists:
        try:
            save_config(DEFAULT_CONFIG)
        except OSError:
            return DEFAULT_CONFIG.copy()

    try:
        with CONFIG_PATH.open("r", encoding="utf-8") as handle:
            data = json.load(handle)
    except (OSError, json.JSONDecodeError):
        return DEFAULT_CONFIG.copy()

    if not isinstance(data, dict):
        return DEFAULT_CONFIG.copy()

    return normalize_config(data)


def save_config(candidate: dict[str, Any]) -> dict[str, Any]:
    config = normalize_config(candidate)
    ensure_state()
    # Workers read the config while Options may be saving it; a truncated
    # file would make them fall back to the defaults, so replace it atomically.
    temp_path = CONFIG_PATH.with_name(f"{CONFIG_PATH.name}.{os.getpid()}.tmp")
    with open_private(temp_path, "w") as handle:
        json.dump(config, handle, indent=2)
        handle.write("\n")
    temp_path.replace(CONFIG_PATH)
    return config


def resolve_download_dir(value: Any) -> str:
    """Expand a download folder, rejecting anything that is not an absolute path.

    yt-dlp resolves a relative -P against the worker's working directory, so a
    URI such as smb://host/share would silently land inside the host's app dir.
    """
    text = str(value or "").strip()
    path = os.path.expanduser(text)
    if not os.path.isabs(path):
        raise ValueError(
            f"Download folder must be an absolute local path, not '{text}'. "
            "Mount network shares first and use the mounted folder path."
        )
    if "$" in path:
        # yt-dlp expands $NAME in -P, so the files would go somewhere other
        # than the folder checked and recorded here.
        raise ValueError(f"Download folder must not contain '$': '{text}'.")
    return path


class MissingDownloadDir(ValueError):
    """The download folder and its parent are both missing."""


def require_download_dir_parent(path: str) -> None:
    """Refuse a folder whose parent is missing instead of creating the whole chain.

    yt-dlp and the batch mkdir would otherwise rebuild a stale path, such as a
    remembered folder on a network share that has since moved, on local disk.
    """
    if os.path.isdir(path) or os.path.isdir(os.path.dirname(path.rstrip("/")) or "/"):
        return
    raise MissingDownloadDir(
        f"Download folder '{path}' does not exist, and neither does its parent folder. "
        "If it is on a network share, check that the share is mounted at that path."
    )


def remember_extension_origin(argv: list[str]) -> None:
    for arg in argv[1:]:
        match = EXTENSION_ORIGIN_RE.fullmatch(arg)
        if match:
            os.environ[EXTENSION_ID_ENV] = match.group(1)
            return


def extension_profile(browser: str) -> str:
    """Return the browser profile this extension is installed in, if unambiguous.

    With no profile, yt-dlp reads the most recently written cookie database of
    any profile, which may not be signed in to the site being downloaded.
    """
    config_dir = CHROMIUM_CONFIG_DIRS.get(browser)
    extension_id = os.environ.get(EXTENSION_ID_ENV, "")
    if not config_dir or not extension_id:
        return ""

    config_home = Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config")
    try:
        candidates = sorted((config_home / config_dir).glob("*/Preferences"))
    except OSError:
        return ""

    matches = []
    for preferences_path in candidates:
        # Anything unreadable or malformed means unknown membership: it may be
        # the calling profile, so a match elsewhere is not known to be unique.
        try:
            with preferences_path.open("r", encoding="utf-8") as handle:
                preferences = json.load(handle)
        except (OSError, ValueError):
            return ""
        extensions = preferences.get("extensions", {}) if isinstance(preferences, dict) else None
        settings = extensions.get("settings", {}) if isinstance(extensions, dict) else None
        if not isinstance(settings, dict):
            return ""
        if extension_id in settings:
            matches.append(preferences_path.parent.name)
    return matches[0] if len(matches) == 1 else ""


def browser_spec(config: dict[str, Any]) -> str:
    browser = config["browser"]
    profile = config.get("profile", "") or extension_profile(browser)
    keyring = config.get("keyring", "")
    if keyring and browser != "firefox":
        browser = f"{browser}+{keyring}"
    return f"{browser}:{profile}" if profile else browser


def build_command(
    url: str,
    config: dict[str, Any],
    download_dir_override: str | None = None,
    use_archive: bool = True,
) -> list[str]:
    download_dir = resolve_download_dir(download_dir_override or config["download_dir"])

    command = [
        config["yt_dlp_path"],
        "--newline",
        # yt-dlp skips a stream segment it cannot fetch and saves the rest,
        # which leaves a video whose picture stops while the sound plays on.
        # Failing instead puts the download on the dashboard to retry.
        "--abort-on-unavailable-fragments",
        "--cookies-from-browser",
        browser_spec(config),
        "-P",
        str(download_dir),
    ]
    provider = provider_for_url(url)
    if provider:
        command.extend(["-o", provider["template"]])
        if use_archive:
            # Remembers every finished video for good, so one that is already
            # in the library is skipped even after its dashboard entry is gone.
            command.extend(["--download-archive", str(ARCHIVE_PATH)])
    command.extend(config["extra_args"])
    command.append(url)
    return command


def parse_progress_line(line: str) -> dict[str, Any] | None:
    stripped = line.strip()
    if stripped.startswith(DESTINATION_PREFIX):
        return {"filename": stripped.removeprefix(DESTINATION_PREFIX).strip()}

    if stripped.startswith(MERGE_PREFIX):
        return {
            "status_detail": "Merging formats",
            "filename": stripped.removeprefix(MERGE_PREFIX).strip().strip('"'),
        }

    if ARCHIVE_SKIP_MARKER in stripped:
        return {"skipped": True, "status_detail": "Already downloaded"}

    if stripped.startswith("[download] ") and stripped.endswith(" has already been downloaded"):
        existing_file = stripped.removeprefix("[download] ").removesuffix(" has already been downloaded").strip()
        if existing_file:
            return {"filename": existing_file, "status_detail": "Already downloaded"}

    if stripped.startswith(FIXUP_PREFIX):
        return {"status_detail": "Finalizing file"}

    if stripped.startswith("ERROR:"):
        return {"error": stripped, "status_detail": "Error"}

    match = PROGRESS_RE.search(stripped)
    if not match:
        return None

    updates: dict[str, Any] = {"status_detail": "Downloading"}
    try:
        updates["progress"] = float(match.group("percent"))
    except (TypeError, ValueError):
        pass

    for key, pattern in (
        ("speed", SPEED_RE),
        ("eta", ETA_RE),
        ("fragment", FRAGMENT_RE),
    ):
        detail_match = pattern.search(stripped)
        if detail_match:
            updates[key] = detail_match.group(key)

    return updates


def encode_worker_payload(job: dict[str, Any]) -> str:
    return base64.urlsafe_b64encode(
        json.dumps(
            {
                "job_id": job["id"],
                "attempt": job.get("attempt"),
                "download_dir": job.get("download_dir"),
                "url": job["url"],
                "source": job.get("source", "extension"),
                "force": bool(job.get("force")),
            }
        ).encode("utf-8")
    ).decode("ascii")


def reserve_next_job(preferred_job_id: str | None = None) -> dict[str, Any] | None:
    now = timestamp()

    def mutator(state: dict[str, Any]) -> dict[str, Any]:
        if any(job.get("status") == "running" for job in state["jobs"]):
            return {"job": None}

        queued_jobs = [job for job in state["jobs"] if job.get("status") == "queued"]
        if preferred_job_id:
            selected = next(
                (job for job in queued_jobs if job.get("id") == preferred_job_id),
                None,
            )
        else:
            selected = None

        if selected is None and queued_jobs:
            forced_jobs = [job for job in queued_jobs if job.get("force_requested_at")]
            if forced_jobs:
                selected = max(forced_jobs, key=lambda job: job.get("force_requested_at") or "")
            else:
                selected = min(
                    queued_jobs,
                    key=lambda job: job.get("queued_at") or job.get("started_at") or "",
                )

        if selected is None:
            return {"job": None}

        selected.update(
            {
                "status": "running",
                "status_detail": "Starting",
                "progress": selected.get("progress") or 0,
                "speed": None,
                "eta": None,
                "fragment": None,
                "error": None,
                "exit_code": None,
                "pid": None,
                "worker_pid": None,
                "worker_start_ticks": None,
                "attempt": uuid.uuid4().hex,
                "run_started_at": now,
                "updated_at": now,
                "heartbeat": time.time(),
                "finished_at": None,
            }
        )
        return {"job": normalize_job(selected)}

    return mutate_jobs(mutator).get("job")


def launch_is_blocked(state: dict[str, Any]) -> bool:
    launch = normalize_launch_state(state.get("launch"))
    return time.time() < launch["blocked_until"]


def record_launch_failure() -> None:
    def mutator(state: dict[str, Any]) -> None:
        launch = normalize_launch_state(state.get("launch"))
        failures = launch["failures"] + 1
        delay = min(
            LAUNCH_BACKOFF_BASE_SECONDS * (2 ** (failures - 1)),
            LAUNCH_BACKOFF_MAX_SECONDS,
        )
        state["launch"] = {"failures": failures, "blocked_until": time.time() + delay}
        return None

    mutate_jobs(mutator)


def clear_launch_failures() -> None:
    def mutator(state: dict[str, Any]) -> None:
        state["launch"] = default_launch_state()
        return None

    mutate_jobs(mutator)


def launch_reserved_job(job: dict[str, Any]) -> bool:
    try:
        process = subprocess.Popen(
            [sys.executable, str(Path(__file__).resolve()), "--worker", encode_worker_payload(job)],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
    except OSError as error:
        claim_job(
            job["id"],
            job.get("attempt"),
            {
                "status": "failed",
                "status_detail": "Launch error",
                "error": str(error),
                "exit_code": 1,
                "finished_at": timestamp(),
            },
        )
        return False

    # Only while this reservation stands: a cancel and retry in the meantime
    # may already have a newer worker recorded on the job.
    claim_job(
        job["id"],
        job.get("attempt"),
        {
            "pid": process.pid,
            "worker_pid": process.pid,
            "worker_start_ticks": process_start_ticks(process.pid),
        },
    )
    return True


def launch_next_queued_job(
    preferred_job_id: str | None = None,
    attempt_limit: int = LAUNCH_ATTEMPT_LIMIT,
) -> dict[str, Any]:
    wanted_job_id = preferred_job_id
    last_job_id = None
    failed = False
    for _ in range(max(1, attempt_limit)):
        job = reserve_next_job(wanted_job_id)
        if not job:
            break

        last_job_id = job["id"]
        if launch_reserved_job(job):
            # Failures are cleared once the worker has run yt-dlp, so a worker
            # that cannot even start it keeps the backoff growing.
            return {"started": True, "job_id": last_job_id}

        failed = True
        wanted_job_id = None

    if failed:
        record_launch_failure()

    return {"started": False, "job_id": last_job_id}


def signal_process_group(pgid: int, number: int) -> bool:
    try:
        os.killpg(pgid, number)
    except OSError:
        return False

    return True


def process_group_is_running(pgid: int) -> bool:
    """Whether the group still holds a process that is not a zombie.

    A pgid stays reserved while any member exists, so once the group is known to
    be ours it cannot silently become someone else's between signals.
    """
    if not signal_process_group(pgid, 0):
        return False

    try:
        entries = os.listdir(PROC_ROOT)
    except OSError:
        return True

    for entry in entries:
        if not entry.isdigit():
            continue

        fields = read_proc_stat_fields(int(entry))
        if not fields or fields[PROC_STAT_STATE_INDEX] == "Z":
            continue
        if proc_stat_number(fields, PROC_STAT_PGRP_INDEX) == pgid:
            return True

    return False


def kill_worker_descendants() -> None:
    """SIGKILL everything else in this worker's process group, such as ffmpeg.

    Workers start their own session, so the group holds only this download.
    Anywhere else (the host itself, tests) this does nothing.
    """
    pgid = os.getpgrp()
    if pgid != os.getpid():
        return

    try:
        entries = os.listdir(PROC_ROOT)
    except OSError:
        return

    for entry in entries:
        if not entry.isdigit() or int(entry) == os.getpid():
            continue
        fields = read_proc_stat_fields(int(entry))
        if fields and proc_stat_number(fields, PROC_STAT_PGRP_INDEX) == pgid:
            try:
                os.kill(int(entry), signal.SIGKILL)
            except OSError:
                pass


def worker_process_group(pid: Any, start_ticks: Any) -> int | None:
    """The process group to signal, or None when the worker cannot be confirmed."""
    if not process_identity_matches(pid, start_ticks):
        return None

    try:
        pgid = os.getpgid(pid)
    except OSError:
        return None

    if pgid <= 1 or pgid == os.getpgrp():
        return None

    return pgid


def terminate_process_group(pid: Any, start_ticks: Any) -> bool:
    pgid = worker_process_group(pid, start_ticks)
    if pgid is None:
        return False

    if not signal_process_group(pgid, signal.SIGTERM):
        return False

    deadline = time.monotonic() + CANCEL_GRACE_SECONDS
    while time.monotonic() < deadline:
        if not process_group_is_running(pgid):
            return True
        time.sleep(CANCEL_POLL_SECONDS)

    if process_group_is_running(pgid):
        signal_process_group(pgid, signal.SIGKILL)

    return True


def cancel_download_job(job_id: str) -> dict[str, Any]:
    now = timestamp()

    def mutator(state: dict[str, Any]) -> dict[str, Any]:
        for job in state["jobs"]:
            if job.get("id") != job_id:
                continue

            status = job.get("status")
            if status not in CANCELLABLE_STATUSES:
                return {
                    "ok": False,
                    "error": "Only queued or running downloads can be cancelled.",
                }

            job.update(
                {
                    "status": "cancelled",
                    "status_detail": "Cancelled",
                    "speed": None,
                    "eta": None,
                    "error": None,
                    "exit_code": None,
                    "force_requested_at": None,
                    "updated_at": now,
                    "finished_at": now,
                }
            )
            # Stopped while the queue is still locked: once the slot is free a
            # retry may start, and it must not find the old yt-dlp still writing.
            signalled = status == "running" and terminate_process_group(
                job.get("worker_pid"),
                job.get("worker_start_ticks"),
            )
            return {"ok": True, "was_running": status == "running", "signalled": signalled}

        return {"ok": False, "error": "Download job not found."}

    result = mutate_jobs(mutator)
    if not result.get("ok"):
        return result

    if result.get("was_running"):
        if result.get("signalled"):
            log_line(f"Cancelled running download job {job_id}")
        else:
            log_line(
                f"Cancelled download job {job_id} without signalling: "
                "its worker could not be identified."
            )
        launch_next_queued_job()

    return {"ok": True, "job_id": job_id, "status": "cancelled"}


def force_download_job(job_id: str) -> dict[str, Any]:
    now = timestamp()

    def mutator(state: dict[str, Any]) -> dict[str, Any]:
        for job in state["jobs"]:
            if job.get("id") != job_id:
                continue

            status = job.get("status")
            if status == "running":
                return {"ok": True, "status": "running", "job_id": job_id}

            if status not in RESTARTABLE_STATUSES:
                return {
                    "ok": False,
                    "error": "Only queued, failed, or cancelled downloads can be started from the dashboard.",
                }

            job.update(
                {
                    "status": "queued",
                    "status_detail": "Queued next",
                    "speed": None,
                    "eta": None,
                    "fragment": None,
                    "error": None,
                    "exit_code": None,
                    "force_requested_at": now,
                    "updated_at": now,
                    "finished_at": None,
                }
            )
            if status != "queued":
                job.update(
                    {
                        "progress": 0,
                        "filename": None,
                        "pid": None,
                        "worker_pid": None,
                        "worker_start_ticks": None,
                        "run_started_at": None,
                        "heartbeat": None,
                    }
                )
            return {"ok": True, "status": "queued", "job_id": job_id}

        return {"ok": False, "error": "Download job not found."}

    response = mutate_jobs(mutator)
    if not response.get("ok"):
        return response

    launch_result = launch_next_queued_job(job_id)
    return {
        "ok": True,
        "status": "started" if launch_result.get("started") else response["status"],
        "job_id": job_id,
    }


def remove_download_job(job_id: str) -> dict[str, Any]:
    def mutator(state: dict[str, Any]) -> dict[str, Any]:
        for job in state["jobs"]:
            if job.get("id") != job_id:
                continue

            if job.get("status") == "running":
                return {"ok": False, "error": "Running downloads cannot be removed."}

            state["jobs"] = [existing for existing in state["jobs"] if existing.get("id") != job_id]
            return {"ok": True, "removed": 1}

        return {"ok": False, "error": "Download job not found."}

    response = mutate_jobs(mutator)
    prune_thumbnails()
    return response


def clear_download_jobs() -> dict[str, Any]:
    def mutator(state: dict[str, Any]) -> dict[str, Any]:
        original_count = len(state["jobs"])
        state["jobs"] = [job for job in state["jobs"] if job.get("status") == "running"]
        return {"ok": True, "removed": original_count - len(state["jobs"])}

    response = mutate_jobs(mutator)
    prune_thumbnails()
    return response


def retry_failed_jobs() -> dict[str, Any]:
    """Re-queue every failed download up to the queue cap and kick the worker.

    A removed video stays removed, as for a new download: its failed job is
    left as it is. (A duplicate asked for on purpose skips the archive, so
    nothing else would stop its retry.)
    """
    now = timestamp()
    removed_keys = removed_post_keys()

    def was_removed(job: dict[str, Any]) -> bool:
        return normalized_url_key(job.get("url")) in removed_keys

    def mutator(state: dict[str, Any]) -> dict[str, Any]:
        failed = [job for job in state["jobs"] if job.get("status") == "failed"]
        removed_count = sum(1 for job in failed if was_removed(job))
        failed = [job for job in failed if not was_removed(job)]
        if not failed:
            return {"ok": True, "retried": 0, "remaining_failed": 0, **({"removed_count": removed_count} if removed_count else {})}
        capacity = queue_capacity(state)
        if not capacity:
            return queue_full_response()
        to_retry = failed[:capacity]
        for index, job in enumerate(to_retry):
            queued_at = f"{now}.{index:04d}"
            job.update(
                {
                    "status": "queued",
                    "status_detail": "Queued",
                    "progress": 0,
                    "speed": None,
                    "eta": None,
                    "fragment": None,
                    "filename": None,
                    "error": None,
                    "exit_code": None,
                    "pid": None,
                    "worker_pid": None,
                    "worker_start_ticks": None,
                    "run_started_at": None,
                    "heartbeat": None,
                    "force_requested_at": None,
                    "queued_at": queued_at,
                    "updated_at": now,
                    "finished_at": None,
                }
            )
        return {
            "ok": True,
            "retried": len(to_retry),
            "remaining_failed": len(failed) - len(to_retry),
            **({"removed_count": removed_count} if removed_count else {}),
        }

    response = mutate_jobs(mutator)
    if response.get("ok") and response.get("retried"):
        clear_launch_failures()
        launch_next_queued_job()
    return response


def get_download_job(job_id: str) -> dict[str, Any] | None:
    state = read_jobs_shared()
    for job in state["jobs"]:
        if job.get("id") == job_id:
            return normalize_job(job)

    return None


def containing_folder_for_job(job: dict[str, Any]) -> Path:
    filename = str(job.get("filename") or "").strip().strip('"')
    if filename:
        return Path(os.path.expanduser(filename)).parent

    download_dir = str(job.get("download_dir") or "").strip()
    if download_dir:
        return Path(os.path.expanduser(download_dir))

    raise RuntimeError("This download does not have a known folder yet.")


def show_in_file_manager(path: Path) -> bool:
    """Ask the desktop's file manager for the folder over D-Bus.

    xdg-open hands a folder to whatever application claims inode/directory,
    which can be a terminal or an editor when no default is set. The
    FileManager1 interface is only ever implemented by file managers.
    """
    gdbus = shutil.which("gdbus")
    if not gdbus:
        return False

    try:
        result = subprocess.run(
            [
                gdbus,
                "call",
                "--session",
                "--dest",
                "org.freedesktop.FileManager1",
                "--object-path",
                "/org/freedesktop/FileManager1",
                "--method",
                "org.freedesktop.FileManager1.ShowFolders",
                f"['{path.absolute().as_uri()}']",
                "",
            ],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=FILE_MANAGER_TIMEOUT_SECONDS,
        )
    except (OSError, subprocess.TimeoutExpired):
        return False

    return result.returncode == 0


def open_folder(path: Path) -> None:
    if show_in_file_manager(path):
        return

    for opener in ("xdg-open", "gio", "kde-open", "kde-open5"):
        executable = shutil.which(opener)
        if not executable:
            continue

        command = [executable, str(path)]
        if opener == "gio":
            command = [executable, "open", str(path)]

        subprocess.Popen(
            command,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
        return

    raise RuntimeError("No file explorer opener found. Install xdg-open or gio.")


def open_download_folder(job_id: str) -> dict[str, Any]:
    job = get_download_job(job_id)
    if not job:
        return {"ok": False, "error": "Download job not found."}

    folder = containing_folder_for_job(job)
    if not folder.is_dir():
        return {"ok": False, "error": f"Folder does not exist: {folder}"}

    open_folder(folder)
    return {"ok": True, "path": str(folder)}


def player_command(player: str) -> list[str]:
    """Split the configured player into a program and its arguments."""
    try:
        command = shlex.split(player)
    except ValueError as error:
        raise ValueError(f"The video player command is not valid: {error}") from error
    if not command:
        raise ValueError("The video player command is empty.")
    return command


def play_download(job_id: str) -> dict[str, Any]:
    job = get_download_job(job_id)
    if not job:
        return {"ok": False, "error": "Download job not found."}

    filename = str(job.get("filename") or "").strip().strip('"')
    video = Path(os.path.expanduser(filename)) if filename else None
    if not video or not video.is_file():
        return {"ok": False, "error": "The video file is not there. It may have been moved or deleted."}

    return play_video(video)


def play_video(video: Path) -> dict[str, Any]:
    command = player_command(load_config()["player"])
    executable = shutil.which(os.path.expanduser(command[0]))
    if not executable:
        return {
            "ok": False,
            "error": f"Video player '{command[0]}' was not found. Change it on the extension options page.",
        }

    subprocess.Popen(
        [executable, *command[1:], str(video)],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
    )
    return {"ok": True, "path": str(video)}


def job_video(job: dict[str, Any], root: Path) -> str:
    """A finished job's file relative to the library root, or "" when it has none there."""
    filename = str(job.get("filename") or "").strip().strip('"')
    if not filename:
        return ""
    try:
        return str(Path(os.path.expanduser(filename)).relative_to(root))
    except ValueError:
        return ""


def job_file_missing(job: dict[str, Any]) -> bool:
    """True only when the job has no file, or the system confirms its path does not exist.

    Any other failure to look it up (permission denied, a loop, ...) leaves the file's
    state unknown, and an unknown file must not be treated as gone. Path.is_file() cannot
    tell these apart: since Python 3.14 it answers False whatever the error.
    """
    filename = str(job.get("filename") or "").strip().strip('"')
    if not filename:
        return True
    try:
        os.stat(os.path.expanduser(filename))
    except (FileNotFoundError, NotADirectoryError, ValueError):
        # A name that cannot be a path (a NUL byte) names no file either.
        return True
    except OSError:
        return False
    return False


def remove_download(job_id: str) -> dict[str, Any]:
    """Take a download off the dashboard; a finished one's video is deleted and recorded."""
    job = get_download_job(job_id)
    if not job:
        return {"ok": False, "error": "Download job not found."}
    if job.get("status") in ACTIVE_STATUSES:
        return {"ok": False, "error": "Cancel the download before removing it."}

    root = library_root()
    relative = job_video(job, root) if job.get("status") == "complete" else ""
    if not relative or not (root / relative).is_file():
        # Nothing in the library to delete (failed, cancelled, already gone, or a
        # file outside the library, which is never touched): only the entry goes.
        # "missing" tells the last two apart: the file is confirmed not to exist.
        return {**remove_download_job(job_id), "deleted": 0, "missing": job_file_missing(job)}

    thumb = thumbnail_path(job_id)
    with curation.open_favorites(library_root()) as db:
        response = curation.remove_videos(
            root,
            STATE_DIR,
            ARCHIVE_PATH,
            [{"relative": relative, "url": job.get("url"), "thumb": str(thumb) if thumb else None}],
            db,
        )
    if response["ok"]:
        remove_download_job(job_id)
    return {**response, "deleted": response["removed"], "missing": False}


def remove_library_files(paths: list[Any], reason: str) -> dict[str, Any]:
    if library_check.scan_is_running(STATE_DIR):
        return {"ok": False, "error": "A library scan is running. Remove files when it has finished."}
    root = library_root()
    asked = [str(path) for path in paths]
    # `kept` counts the files left because no other copy of them would remain.
    relatives = library_check.removable_duplicates(root, STATE_DIR, asked) if reason == "duplicate" else asked
    targets = []
    for relative in relatives:
        thumb = library_check.thumbs_dir(STATE_DIR) / f"{library_check.thumbnail_key(relative)}.jpg"
        targets.append({"relative": relative, "thumb": str(thumb), "reason": reason})
    with curation.open_favorites(library_root()) as db:
        response = curation.remove_videos(root, STATE_DIR, ARCHIVE_PATH, targets, db)
    return {**response, "kept": len(asked) - len(relatives)}


def favorite_target(message: dict[str, Any]) -> Path:
    """The file a favorites message is about: a dashboard job's, or a library path."""
    root = library_root()
    job_id = str(message.get("job_id") or "").strip()
    if job_id:
        job = get_download_job(job_id)
        relative = job_video(job, root) if job else ""
        if not relative:
            raise ValueError(f"Only videos inside {root} can be favorites.")
    else:
        relative = str(message.get("relative") or "")
    video = library_check.library_file(root, relative)
    if not video.is_file():
        raise ValueError("The video file is not there any more.")
    if not library_check.inside_library(root, video):
        raise ValueError("That path is not a video in the library.")
    return video


def favorite_thumbnails(relatives: list[Any]) -> dict[str, Any]:
    """Pictures for favorites, made on demand (a few per call: each reads a video)."""
    root = library_root()
    thumbs: dict[str, str] = {}
    used = made = 0
    for relative in relatives:
        try:
            video = library_check.library_file(root, relative)
        except ValueError:
            continue
        if not library_check.inside_library(root, video):
            continue
        key = library_check.thumbnail_key(str(relative))
        picture = FAVORITE_THUMBS_DIR / f"{key}.jpg"
        if not picture.is_file():
            if made >= MAX_THUMBNAILS_MADE_PER_CALL or not video.is_file():
                continue
            made += 1
            if not curation.grab_frame(video, picture):
                continue
        try:
            data = picture.read_bytes()
        except OSError:
            continue
        encoded = base64.b64encode(data).decode("ascii")
        if used + len(encoded) > MAX_THUMBNAIL_RESPONSE_BYTES:
            break
        used += len(encoded)
        thumbs[key] = encoded
    return {"ok": True, "thumbs": thumbs}


def removed_thumbnails(ids: list[Any]) -> dict[str, Any]:
    thumbs: dict[str, str] = {}
    used = 0
    for record_id in ids:
        if not re.fullmatch(r"[0-9a-f]{32}", str(record_id)):
            continue
        try:
            data = (curation.removed_thumbs(STATE_DIR) / f"{record_id}.jpg").read_bytes()
        except OSError:
            continue
        encoded = base64.b64encode(data).decode("ascii")
        if used + len(encoded) > MAX_THUMBNAIL_RESPONSE_BYTES:
            break
        used += len(encoded)
        thumbs[str(record_id)] = encoded
    return {"ok": True, "thumbs": thumbs}


def x_handle_folders(handles_state: dict[str, Any]) -> list[tuple[str, Path | None, str]]:
    """(folder as written, folder resolved, handle) for every folder of a known X handle.

    Made once for a whole list of videos: on a network library each resolve is
    a round trip, and there is one per handle folder.
    """
    folders: list[tuple[str, Path | None, str]] = []
    for entry in handles_state.get("handles", {}).values():
        username = valid_twitter_username(str(entry.get("handle") or ""))
        if not username:
            continue
        for folder in entry_folders(entry):
            folder_dir = Path(folder["base_dir"]) / folder["name"]
            try:
                resolved: Path | None = folder_dir.resolve()
            except (OSError, RuntimeError):
                # Unreadable, or a folder that links to itself (an error before
                # Python 3.13): matched by its written path only.
                resolved = None
            folders.append((os.path.normpath(str(folder_dir)), resolved, username))
    return folders


def known_x_profile_url(
    path: Path,
    handles_state: dict[str, Any],
    folders: list[tuple[str, Path | None, str]] | None = None,
) -> str | None:
    """X profile URL for a library video when its folder matches a known X handle.

    `folders` is x_handle_folders(handles_state), passed in by a caller that
    asks about many videos.
    """
    if folders is None:
        folders = x_handle_folders(handles_state)
    resolved = path.resolve()
    parent_norm = os.path.normpath(str(path.parent))
    for folder_norm, folder_resolved, username in folders:
        if parent_norm == folder_norm or parent_norm.startswith(f"{folder_norm}{os.sep}"):
            return f"https://x.com/{username}"
        if folder_resolved is not None and resolved.is_relative_to(folder_resolved):
            return f"https://x.com/{username}"
    entry = find_handle(handles_state, path.parent.name)
    username = valid_twitter_username(str(entry.get("handle") or "")) if entry else None
    return f"https://x.com/{username}" if username else None


def handle_curation_message(message_type: str, message: dict[str, Any]) -> dict[str, Any] | None:
    """Favorites and removals; None when the message is not one of them."""
    if message_type == "remove_download":
        job_id = str(message.get("job_id", "")).strip()
        if not job_id:
            raise ValueError("Missing job_id field.")
        return remove_download(job_id)

    if message_type == "set_favorite":
        video = favorite_target(message)
        with curation.open_favorites(library_root()) as db:
            on = curation.set_favorite(db, video, bool(message.get("favorite")))
        return {"ok": True, "favorite": on, "group": curation.collection_of(library_root(), video)}

    if message_type == "get_video_tags":
        video = favorite_target(message)
        with curation.open_favorites(library_root()) as db:
            return curation.video_tags(db, video)

    if message_type == "set_video_tags":
        tags = message.get("tags")
        if not isinstance(tags, list):
            raise ValueError("set_video_tags expects a tags list.")
        video = favorite_target(message)
        with curation.open_favorites(library_root()) as db:
            return curation.set_video_tags(db, video, tags)

    if message_type == "get_favorites":
        group = message.get("group")
        root = library_root()
        with curation.open_favorites(root) as db:
            response = curation.favorites(db, root, None if group is None else str(group))
        if group is not None and response.get("items"):
            try:
                handles_state = read_handles()
            except Exception as error:  # noqa: BLE001
                log_line(f"Could not read the handle list for favorites: {error}")
                handles_state = default_handles_state()
            folders = x_handle_folders(handles_state)
            for item in response["items"]:
                item["profile_url"] = (
                    known_x_profile_url(Path(item["path"]), handles_state, folders) if item.get("relative") else None
                )
        return response

    if message_type == "get_favorite_thumbnails":
        relatives = message.get("paths")
        if not isinstance(relatives, list):
            raise ValueError("get_favorite_thumbnails expects a paths list.")
        return favorite_thumbnails(relatives)

    if message_type == "play_favorites":
        group = str(message.get("group") or "")
        with curation.open_favorites(library_root()) as db:
            curation.vtag.publish(db)
        try:
            playlist = curation.playlist_for(group)
        except curation.vtag.VtagError:
            return {"ok": False, "error": "That group has no favorites to play."}
        if not group or not playlist.is_file():
            return {"ok": False, "error": "That group has no favorites to play."}
        return play_video(playlist)

    if message_type == "get_removed":
        return curation.removed_page(
            STATE_DIR,
            int(message.get("offset") or 0),
            int(message.get("limit") or 60),
            str(message.get("query") or ""),
        )

    if message_type == "get_removed_thumbnails":
        ids = message.get("ids")
        if not isinstance(ids, list):
            raise ValueError("get_removed_thumbnails expects an ids list.")
        return removed_thumbnails(ids)

    if message_type == "allow_removed":
        return curation.allow_again(STATE_DIR, ARCHIVE_PATH, str(message.get("id") or ""))

    return None


def is_twitter_url(raw_url: Any) -> bool:
    """Whether the host takes this link for X, in any of its forms (the provider's hosts)."""
    try:
        provider = provider_for_url(str(raw_url))
    except ValueError:
        return False
    return bool(provider) and provider["name"] == "twitter"


def removed_post_keys() -> set[str]:
    try:
        return curation.removed_url_keys(STATE_DIR, normalized_url_key, is_twitter_url)
    except Exception as error:  # noqa: BLE001
        log_line(f"Could not read the removed list: {error}")
        return set()


def library_thumbnails(keys: list[Any]) -> dict[str, Any]:
    thumbs: dict[str, str] = {}
    used = 0
    for key in keys:
        if not re.fullmatch(r"[0-9a-f]{40}", str(key)):
            continue
        try:
            data = (library_check.thumbs_dir(STATE_DIR) / f"{key}.jpg").read_bytes()
        except OSError:
            continue
        encoded = base64.b64encode(data).decode("ascii")
        if used + len(encoded) > MAX_THUMBNAIL_RESPONSE_BYTES:
            break
        used += len(encoded)
        thumbs[str(key)] = encoded
    return {"ok": True, "thumbs": thumbs}


def handle_library_message(message_type: str, message: dict[str, Any]) -> dict[str, Any] | None:
    """The library check's messages; None when the message is not one of them."""
    if message_type == "start_library_scan":
        return library_check.start_scan(library_root(), STATE_DIR)

    if message_type == "get_library_scan":
        return {"ok": True, "library_root": str(library_root()), **library_check.scan_status(STATE_DIR)}

    if message_type == "get_library_report":
        kind = str(message.get("kind") or "")
        if kind not in {"broken", "identical", "similar"}:
            raise ValueError("get_library_report expects kind broken, identical or similar.")
        return library_check.report_page(
            STATE_DIR, kind, int(message.get("offset") or 0), int(message.get("limit") or 50)
        )

    if message_type == "remove_library_files":
        paths = message.get("paths")
        if message.get("all_identical"):
            paths = library_check.extra_identical_files(STATE_DIR)
        if not isinstance(paths, list):
            raise ValueError("remove_library_files expects a paths list.")
        reason = str(message.get("reason") or "removed")
        if reason not in {"removed", "duplicate", "broken"}:
            raise ValueError("remove_library_files: unknown reason.")
        return remove_library_files(paths, reason)

    if message_type == "get_library_thumbnails":
        keys = message.get("keys")
        if not isinstance(keys, list):
            raise ValueError("get_library_thumbnails expects a keys list.")
        return library_thumbnails(keys)

    if message_type in {"play_library_file", "open_library_folder"}:
        root = library_root()
        video = library_check.library_file(root, message.get("path"))
        if not video.is_file():
            return {"ok": False, "error": "The video file is not there. Scan the library again."}
        if not library_check.inside_library(root, video):
            raise ValueError("That path is not a video in the library.")
        if message_type == "play_library_file":
            return play_video(video)
        open_folder(video.parent)
        return {"ok": True, "path": str(video.parent)}

    return None


def decode_worker_payload(encoded_payload: str) -> dict[str, Any]:
    return json.loads(base64.urlsafe_b64decode(encoded_payload.encode("ascii")).decode("utf-8"))


def start_job_heartbeat(job_id: str) -> threading.Event:
    stop_event = threading.Event()

    def beat() -> None:
        while not stop_event.wait(HEARTBEAT_INTERVAL_SECONDS):
            try:
                update_job(job_id, {})
            except Exception as error:  # noqa: BLE001
                try:
                    log_line(f"Heartbeat failed for job {job_id}: {error}")
                except Exception:  # noqa: BLE001
                    pass

    threading.Thread(target=beat, daemon=True).start()
    return stop_event


def is_progress_update(updates: dict[str, Any]) -> bool:
    return updates.get("status_detail") == "Downloading" and set(updates).issubset(PROGRESS_UPDATE_KEYS)


def cookie_failure_hint(line: str) -> str | None:
    """Keep actionable cookie diagnostics when a later extractor error masks them."""
    lowered = line.strip().lower()
    if not lowered.startswith(("warning:", "error:")):
        return None
    if "secretstorage" in lowered and ("not available" in lowered or "not installed" in lowered):
        return (
            "Install SecretStorage in the Python environment used by the configured yt-dlp "
            "executable so it can read the GNOME keyring."
        )
    if "cookie" in lowered and any(
        phrase in lowered for phrase in ("cannot decrypt", "failed to decrypt", "could not be decrypted")
    ):
        return (
            "Some browser cookies could not be decrypted, so the download may be missing your "
            "signed-in session. Check the cookies browser, profile, and Cookie keyring in "
            "extension Settings; select gnomekeyring if Chrome uses GNOME Keyring on Hyprland."
        )
    return None


GUEST_FALLBACK_HINT = (
    "yt-dlp found no X/Twitter login in the browser cookies it read and fell back to "
    "guest access, which cannot see sensitive or restricted posts. Set the cookies "
    "profile in extension Settings to the browser profile that is signed in to X "
    "(for example Default or Profile 1)."
)


def guest_fallback_hint(line: str) -> str | None:
    if line.startswith("[twitter]") and line.rstrip().endswith("Downloading guest token"):
        return GUEST_FALLBACK_HINT
    return None


def loggable_output_line(line: str) -> str:
    """yt-dlp --verbose prints its options, credentials included; drop the values."""
    match = CONFIG_DUMP_RE.match(line)
    if not match:
        return line
    return f"{match.group(1)}: not logged, see the redacted Command line above\n"


def output_file_event(line: str, updates: dict[str, Any] | None) -> tuple[str, str] | None:
    if not updates or not updates.get("filename"):
        return None
    stripped = line.strip()
    if stripped.startswith(MERGE_PREFIX):
        return ("merged", str(updates["filename"]))
    if stripped.startswith(DESTINATION_PREFIX):
        return ("destination", str(updates["filename"]))
    if stripped.startswith("[download] ") and stripped.endswith(" has already been downloaded"):
        return ("existing", str(updates["filename"]))
    return None


def collect_output_files(events: list[tuple[str, str]]) -> list[str]:
    """Ordered, deduplicated final output files from yt-dlp output lines.

    A merged file replaces intermediate format streams (``name.f<fmt>.<ext>``).
    When any recorded file exists on disk, deleted intermediate files are dropped.
    """
    outputs: list[str] = []
    for kind, raw_path in events:
        path = str(raw_path or "").strip().strip('"').strip()
        if not path:
            continue
        if kind == "merged":
            stem_prefix = f"{Path(path).with_suffix('')}.f"
            outputs = [item for item in outputs if not item.startswith(stem_prefix)]
        if path not in outputs:
            outputs.append(path)
    existing = [item for item in outputs if Path(os.path.expanduser(item)).is_file()]
    return existing or outputs


def complete_job_with_files(
    job_id: str,
    output_files: list[str],
    status_detail: str,
    return_code: int,
) -> list[str]:
    """Mark job_id complete and split multi-video outputs into one job per file."""
    completed_ids: list[str] = []
    now = timestamp()

    def mutator(state: dict[str, Any]) -> None:
        for index, job in enumerate(state["jobs"]):
            if job.get("id") != job_id:
                continue
            if job.get("status") == "cancelled":
                return
            if WORKER_ATTEMPT is not None and job.get("attempt") != WORKER_ATTEMPT:
                return

            job.pop("output_files", None)
            updates: dict[str, Any] = {
                "status": "complete",
                "status_detail": status_detail,
                "progress": 100,
                "exit_code": return_code,
                "finished_at": now,
                "updated_at": now,
                "heartbeat": time.time(),
            }
            if output_files:
                updates["filename"] = output_files[0]
            job.update(updates)
            completed_ids.append(job_id)

            siblings: list[dict[str, Any]] = []
            for extra_file in output_files[1:]:
                sibling_id = uuid.uuid4().hex
                siblings.append(
                    {
                        "id": sibling_id,
                        "url": job.get("url"),
                        "handle": job.get("handle"),
                        "source": job.get("source", "extension"),
                        "download_dir": job.get("download_dir"),
                        "status": "complete",
                        "status_detail": status_detail,
                        "progress": 100,
                        "speed": None,
                        "eta": None,
                        "fragment": None,
                        "filename": extra_file,
                        "error": None,
                        "exit_code": return_code,
                        "pid": None,
                        "worker_pid": None,
                        "worker_start_ticks": None,
                        "queued_at": job.get("queued_at"),
                        "started_at": job.get("started_at"),
                        "run_started_at": job.get("run_started_at"),
                        "updated_at": now,
                        "finished_at": now,
                        "heartbeat": time.time(),
                        "thumb": False,
                    }
                )
                completed_ids.append(sibling_id)
            if siblings:
                state["jobs"][index + 1 : index + 1] = siblings
            return

    mutate_jobs(mutator)
    return completed_ids


def run_yt_dlp(command: list[str], job_id: str) -> int:
    handle = open_log_stream()
    # Parsing output and tracking the process must also work when logging fails.
    cookie_hints: list[str] = []
    file_events: list[tuple[str, str]] = []
    last_error: str | None = None
    pending: dict[str, Any] = {}
    last_written = 0.0
    last_progress: float | None = None
    process: subprocess.Popen[str] | None = None
    try:
        handle = write_log_stream(handle, f"\n=== Download started at {timestamp()} ===\n")
        process = subprocess.Popen(
            command,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            errors="replace",
            bufsize=1,
            env={**os.environ, JOB_ID_ENV: job_id},
        )
        update_job(job_id, {"pid": process.pid})

        assert process.stdout is not None
        for line in process.stdout:
            hint = cookie_failure_hint(line) or guest_fallback_hint(line)
            if hint and hint not in cookie_hints:
                cookie_hints.append(hint)
            updates = parse_progress_line(line)
            event = output_file_event(line, updates)
            if event:
                file_events.append(event)
            if updates and updates.get("error"):
                last_error = updates["error"]
            progress_only = bool(updates) and is_progress_update(updates)
            if not progress_only:
                handle = write_log_stream(handle, loggable_output_line(line))
            if not updates:
                continue

            if not progress_only:
                update_job(job_id, {**pending, **updates})
                pending = {}
                last_written = time.monotonic()
                continue

            pending.update(updates)
            progress = updates.get("progress")
            moved = isinstance(progress, (int, float)) and (
                last_progress is None or abs(float(progress) - last_progress) >= PROGRESS_PERSIST_PERCENT
            )
            now = time.monotonic()
            if moved or now - last_written >= PROGRESS_PERSIST_SECONDS:
                update_job(job_id, pending)
                if isinstance(progress, (int, float)):
                    last_progress = float(progress)
                pending = {}
                last_written = now

        if pending:
            update_job(job_id, pending)

        return_code = process.wait()
        if return_code:
            error = last_error or f"yt-dlp exited with exit code {return_code}. See {LOG_PATH}."
            update_job(job_id, {"error": "\n".join([error, *cookie_hints])})
        else:
            final_files = collect_output_files(file_events)
            final_updates: dict[str, Any] = {"error": None}
            if len(final_files) > 1:
                final_updates["output_files"] = final_files
            if final_files:
                final_updates["filename"] = final_files[0]
            update_job(job_id, final_updates)
        handle = write_log_stream(handle, f"=== Download finished with exit code {return_code} ===\n")
        return return_code
    except BaseException:
        # The caller marks the job failed and moves on, so yt-dlp must not
        # keep running untracked alongside the next download.
        if process is not None and process.poll() is None:
            process.kill()
            process.wait()
        kill_worker_descendants()
        raise
    finally:
        if handle is not None:
            handle.close()


def run_download_worker(encoded_payload: str) -> int:
    global WORKER_ATTEMPT
    previous_attempt = WORKER_ATTEMPT
    try:
        payload = decode_worker_payload(encoded_payload)
        WORKER_ATTEMPT = payload.get("attempt")
        url = payload["url"]
        job_id = payload["job_id"]
        source = payload.get("source", "extension")
        download_dir_override = payload.get("download_dir")
        config = load_config()
        command = build_command(
            url, config, download_dir_override, use_archive=not payload.get("force")
        )
        download_dir = resolve_download_dir(download_dir_override or config["download_dir"])
        # Checked again here: the folder may have vanished since the job was
        # queued, and the job may come from the config default or a retry.
        require_download_dir_parent(download_dir)

        safe_url = redact_url(url)
        log_line(f"Starting download for {safe_url} from {source}")
        log_line("Command: " + redact_command(command))
        claimed = claim_job(
            job_id,
            payload.get("attempt"),
            {
                "download_dir": download_dir,
                "pid": os.getpid(),
                "worker_pid": os.getpid(),
                "worker_start_ticks": process_start_ticks(os.getpid()),
                "status": "running",
                "status_detail": "Starting",
            },
        )
        if not claimed:
            # Cancelled (or retried) before this worker recorded its pid, so the
            # cancel could not signal it and has already started the next job.
            log_line(f"Download for {safe_url} was cancelled before it started")
            return 0
        notify("yt-dlp download started", safe_url)
        stop_heartbeat = start_job_heartbeat(job_id)

        try:
            return_code = run_yt_dlp(command, job_id)
            setup_failed = return_code == YT_DLP_OPTION_ERROR_EXIT_CODE
            if not setup_failed:
                clear_launch_failures()
            completed_ids: list[str] = []
            if return_code == 0:
                notify("yt-dlp download complete", safe_url)
                log_line(f"Download complete for {safe_url}")
                finished_job = get_download_job(job_id) or {}
                output_files = list(finished_job.get("output_files") or [])
                skipped = bool(finished_job.get("skipped")) and not output_files and not finished_job.get("filename")
                detail = "Already downloaded" if skipped else "Complete"
                if len(output_files) > 1:
                    completed_ids = complete_job_with_files(job_id, output_files, detail, return_code)
                else:
                    completion: dict[str, Any] = {
                        "status": "complete",
                        "status_detail": detail,
                        "progress": 100,
                        "exit_code": return_code,
                        "finished_at": timestamp(),
                    }
                    if output_files:
                        completion["filename"] = output_files[0]
                    update_job(job_id, completion)
                    completed_ids = [job_id]
            else:
                notify("yt-dlp download failed", f"{safe_url}\nSee {LOG_PATH}")
                log_line(f"Download failed for {safe_url} with exit code {return_code}")
                update_job(
                    job_id,
                    {
                        "status": "failed",
                        "status_detail": "Failed",
                        "exit_code": return_code,
                        "finished_at": timestamp(),
                    },
                )

            if setup_failed:
                # Bad options fail every job the same way; see record_launch_failure below.
                record_launch_failure()
            else:
                launch_next_queued_job()
            if return_code == 0:
                # After the next job is launched, so a slow frame grab from a
                # network share never holds up the queue.
                for completed_id in completed_ids:
                    save_job_thumbnail(completed_id)
            return return_code
        except (OSError, subprocess.SubprocessError) as e:
            log_line(f"Subprocess error: {e}")
            notify("yt-dlp subprocess error", f"{e}\nSee {LOG_PATH}")
            update_job(
                job_id,
                {
                    "status": "failed",
                    "status_detail": "Subprocess error",
                    "error": str(e),
                    "exit_code": 1,
                    "finished_at": timestamp(),
                },
            )
            # yt-dlp could not run, which will fail every queued job the same
            # way, so back off instead of starting the next one immediately.
            record_launch_failure()
            return 1
        finally:
            stop_heartbeat.set()
    except Exception as error:  # noqa: BLE001
        log_line(f"Worker error: {error}")
        notify("yt-dlp worker error", f"{error}\nSee {LOG_PATH}")
        try:
            job_id = decode_worker_payload(encoded_payload).get("job_id")
            if job_id:
                update_job(
                    str(job_id),
                    {
                        "status": "failed",
                        "status_detail": "Worker error",
                        "error": str(error),
                        "exit_code": 1,
                        "finished_at": timestamp(),
                    },
                )
        except Exception:  # noqa: BLE001
            pass
        record_launch_failure()
        return 1
    finally:
        WORKER_ATTEMPT = previous_attempt


def start_download_job(
    raw_url: str,
    source: str,
    download_dir_override: str | None = None,
    allow_duplicate: bool = False,
) -> dict[str, Any]:
    normalized_url = normalize_url(raw_url)
    job_id = uuid.uuid4().hex
    normalized_download_dir = None
    if download_dir_override is not None:
        normalized_download_dir = str(download_dir_override).strip()
    require_download_dir_parent(
        resolve_download_dir(normalized_download_dir or load_config()["download_dir"])
    )

    started_at = timestamp()
    new_job = {
        "id": job_id,
        "url": normalized_url,
        "source": source,
        "download_dir": normalized_download_dir,
        # Asked for again on purpose, so the archive must not skip it.
        "force": allow_duplicate,
        "status": "queued",
        "status_detail": "Queued",
        "progress": 0,
        "started_at": started_at,
        "queued_at": started_at,
        "updated_at": started_at,
    }

    if normalized_url_key(normalized_url) in removed_post_keys():
        return {
            "ok": False,
            "removed": True,
            "error": "You removed this video. Use Allow Again in the Removed list to download it again.",
        }

    def mutator(state: dict[str, Any]) -> dict[str, Any]:
        if not allow_duplicate:
            duplicate = duplicate_download_for_url(state, normalized_url)
            if duplicate:
                return {
                    "ok": False,
                    "duplicate": True,
                    "duplicate_job": duplicate,
                    "error": "This video is already queued, running, or completed.",
                }

        if not queue_capacity(state):
            return queue_full_response()

        state["jobs"].insert(0, normalize_job(new_job))
        return {"ok": True}

    response = mutate_jobs(mutator)
    if not response.get("ok"):
        return response

    remember_downloaded_post(normalized_url, normalized_download_dir)
    launch_result = launch_next_queued_job(job_id)

    return {
        "ok": True,
        "status": "started" if launch_result.get("started") else "queued",
        "job_id": job_id,
        "url": normalized_url,
        "log_path": str(LOG_PATH),
    }


def start_profile_download_jobs(
    raw_url: str,
    source: str,
    download_dir_override: str | None,
    profile_video_urls: list[str],
    allow_duplicate: bool = False,
    profile_name: str | None = None,
) -> dict[str, Any]:
    normalized_profile_url = normalize_url(raw_url)
    target = batch_target_for_url(normalized_profile_url)
    if not target:
        raise ValueError(
            "Profile downloads require an X/Twitter /media URL or a Facebook reels URL."
        )

    if download_dir_override is None:
        config = load_config()
        base_download_dir = str(config["download_dir"]).strip()
    else:
        base_download_dir = str(download_dir_override).strip()

    base_download_path = resolve_download_dir(base_download_dir)
    require_download_dir_parent(base_download_path)

    video_urls: list[str] = []
    seen_urls: set[str] = set()
    rejected_count = 0
    for profile_video_url in profile_video_urls:
        try:
            normalized_video_url = normalize_url(profile_video_url)
        except ValueError:
            rejected_count += 1
            continue

        if not valid_batch_item(normalized_video_url, target):
            rejected_count += 1
            continue

        url_key = normalized_url_key(normalized_video_url)
        if url_key in seen_urls:
            continue
        seen_urls.add(url_key)
        video_urls.append(normalized_video_url)

    # A removed video stays removed, even when duplicates are allowed.
    removed_keys = removed_post_keys()
    removed_count = sum(1 for url in video_urls if normalized_url_key(url) in removed_keys)
    video_urls = [url for url in video_urls if normalized_url_key(url) not in removed_keys]

    limit_skipped_count = max(0, len(video_urls) - MAX_PROFILE_BATCH_JOBS)
    video_urls = video_urls[:MAX_PROFILE_BATCH_JOBS]

    if not video_urls and removed_count:
        return {
            "ok": False,
            "error": f"All {removed_count} videos found are ones you removed. Allow them again in the Removed list first.",
        }

    if not video_urls:
        if rejected_count:
            rejection_messages = {
                "twitter": f"None of the {rejected_count} scraped links are posts by @{target['key']}. Reload the profile media page and try again.",
                "facebook": f"None of the {rejected_count} scraped links are reels from this profile. Reload the profile reels page and try again.",
            }
            message = rejection_messages.get(target["provider"], rejection_messages["twitter"])
            raise ValueError(message)
        raise ValueError(
            "No profile video links were provided. Open the profile media page in Chrome and try again."
        )

    # Preference order: scraped page name (most authoritative, handles renames),
    # then the name segment decoded from the URL itself, then the numeric/vanity
    # key. safe_path_part sanitises whichever wins, so this is not a new trust
    # boundary.
    profile_name_stripped = (profile_name or "").strip() if profile_name else ""
    url_decoded_name = facebook_people_url_name(normalized_profile_url) or ""
    folder_name = safe_path_part(
        profile_name_stripped or url_decoded_name or target["key"], fallback=target["key"]
    )
    owner = target["key"]
    if target["provider"] == "twitter":
        # A handle already in the library keeps its folder, including when the
        # page was reached through one of its former names.
        known = known_handle_folder(target["key"], base_download_path)
        if known:
            owner, folder_name = known
    profile_dir = Path(base_download_path) / folder_name
    started_at = timestamp()

    def make_job(video_url: str, index: int) -> dict[str, Any]:
        queued_at = f"{started_at}.{index:04d}"
        return {
            "id": uuid.uuid4().hex,
            "url": video_url,
            "source": source,
            "download_dir": str(profile_dir),
            "handle": target["key"] if target["provider"] == "twitter" else "",
            "force": allow_duplicate,
            "status": "queued",
            "status_detail": "Queued",
            "progress": 0,
            "started_at": queued_at,
            "queued_at": queued_at,
            "updated_at": started_at,
        }

    new_jobs = [normalize_job(make_job(video_url, index)) for index, video_url in enumerate(video_urls)]

    def mutator(state: dict[str, Any]) -> dict[str, Any]:
        if allow_duplicate:
            queued_jobs = list(new_jobs)
            skipped = 0
        else:
            queued_jobs = []
            duplicates: list[dict[str, Any]] = []
            index = duplicate_url_index(state)
            for job in new_jobs:
                duplicate = duplicate_in_index(index, job["url"])
                if duplicate:
                    duplicates.append(duplicate)
                else:
                    queued_jobs.append(job)

            if not queued_jobs:
                return {
                    "ok": False,
                    "duplicate": True,
                    "duplicate_job": duplicates[0],
                    "duplicate_count": len(duplicates),
                    "discovered_count": len(new_jobs),
                    "rejected_count": rejected_count,
                    "error": "All profile videos are already queued, running, or completed.",
                }

            skipped = len(duplicates)

        capacity = queue_capacity(state)
        capped_urls = [job["url"] for job in queued_jobs[capacity:]]
        queued_jobs = queued_jobs[:capacity]
        if not queued_jobs:
            return queue_full_response()

        state["jobs"] = queued_jobs + state["jobs"]
        return {
            "ok": True,
            "queued_jobs": queued_jobs,
            "skipped_count": skipped,
            "capped_count": len(capped_urls),
            "capped_urls": capped_urls,
        }

    # Create the folder before queueing, so a folder that cannot be created
    # fails the request instead of leaving a batch queued but not started.
    profile_dir.mkdir(parents=True, exist_ok=True)
    response = mutate_jobs(mutator)
    if not response.get("ok"):
        return response

    queued_jobs = response["queued_jobs"]
    if target["provider"] == "twitter":
        # Every scanned post counts as seen, whether it was queued now or was
        # already downloaded, so the next check only reports later posts. One
        # the full queue turned away was neither: it stays new.
        capped = set(response.get("capped_urls") or [])
        remember_handle(
            owner,
            [url for url in video_urls if url not in capped],
            base_dir=base_download_path,
            name=folder_name,
            replace_folder=True,
        )
    launch_result = launch_next_queued_job(queued_jobs[0]["id"])
    return {
        "ok": True,
        "profile": True,
        "username": target["key"],
        "status": "started" if launch_result.get("started") else "queued",
        "queued_count": len(queued_jobs),
        "discovered_count": len(new_jobs),
        "skipped_count": response.get("skipped_count", 0),
        "rejected_count": rejected_count,
        "limit_skipped_count": limit_skipped_count + response.get("capped_count", 0),
        "removed_count": removed_count,
        "download_dir": str(profile_dir),
        "log_path": str(LOG_PATH),
    }


def thumbnail_path(job_id: str) -> Path | None:
    # Job ids name files here, so anything that is not one of ours is refused.
    if not JOB_ID_RE.fullmatch(str(job_id)):
        return None
    return THUMBS_DIR / f"{job_id}.jpg"


def grab_video_frame(ffmpeg: str, video: Path, target: Path, seek_seconds: int) -> bool:
    try:
        subprocess.run(
            [
                ffmpeg,
                "-y",
                "-loglevel",
                "error",
                "-ss",
                str(seek_seconds),
                "-i",
                str(video),
                "-frames:v",
                "1",
                "-vf",
                f"scale={THUMBNAIL_WIDTH}:-2",
                "-q:v",
                "5",
                str(target),
            ],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=THUMBNAIL_TIMEOUT_SECONDS,
        )
    except (OSError, subprocess.SubprocessError):
        return False

    try:
        return target.stat().st_size > 0
    except OSError:
        return False


def save_job_thumbnail(job_id: str) -> bool:
    """Keep one small frame of a finished download for the dashboard's tile view.

    Best effort: a download is complete with or without its picture.
    """
    try:
        target = thumbnail_path(job_id)
        ffmpeg = shutil.which("ffmpeg")
        job = get_download_job(job_id)
        filename = str((job or {}).get("filename") or "").strip().strip('"')
        if not target or not ffmpeg or not filename:
            return False

        video = Path(os.path.expanduser(filename))
        if not video.is_file():
            return False

        THUMBS_DIR.mkdir(mode=PRIVATE_DIR_MODE, parents=True, exist_ok=True)
        # One second in skips the black first frame; clips shorter than that
        # have no frame there, so fall back to the very start.
        saved = grab_video_frame(ffmpeg, video, target, 1) or grab_video_frame(ffmpeg, video, target, 0)
        if not saved:
            target.unlink(missing_ok=True)
            return False

        target.chmod(PRIVATE_FILE_MODE)
        update_job(job_id, {"thumb": True})
        prune_thumbnails()
        return True
    except Exception as error:  # noqa: BLE001
        log_line(f"Thumbnail error: {error}")
        return False


def prune_thumbnails() -> None:
    """Delete pictures whose download is no longer on the dashboard."""
    try:
        remembered = {str(job.get("id")) for job in read_jobs_shared()["jobs"]}
        for path in THUMBS_DIR.glob("*.jpg"):
            if path.stem not in remembered:
                path.unlink(missing_ok=True)
    except OSError:
        pass


def get_thumbnails(job_ids: list[Any]) -> dict[str, Any]:
    thumbs: dict[str, str] = {}
    used = 0
    for job_id in job_ids:
        path = thumbnail_path(str(job_id))
        if not path:
            continue
        try:
            encoded = base64.b64encode(path.read_bytes()).decode("ascii")
        except OSError:
            continue
        # Chrome caps a native message at 1 MB; the page asks again for the rest.
        if used + len(encoded) > MAX_THUMBNAIL_RESPONSE_BYTES:
            break
        used += len(encoded)
        thumbs[str(job_id)] = encoded

    return {"ok": True, "thumbs": thumbs}


def default_handles_state() -> dict[str, Any]:
    return {"handles": {}}


def read_handles_unlocked() -> dict[str, Any]:
    try:
        with HANDLES_PATH.open("r", encoding="utf-8") as handle:
            data = json.load(handle)
    except (OSError, ValueError):
        return default_handles_state()

    handles = data.get("handles") if isinstance(data, dict) else None
    if not isinstance(handles, dict):
        return default_handles_state()

    return {"handles": {key: value for key, value in handles.items() if isinstance(value, dict)}}


def mutate_handles(mutator: Any) -> Any:
    # A lock of its own: flock would deadlock against the jobs lock if the two
    # were ever taken through separate descriptors in one process.
    ensure_state()
    with open_private(HANDLES_LOCK_PATH, "a") as lock_handle:
        fcntl.flock(lock_handle, fcntl.LOCK_EX)
        seed = not HANDLES_PATH.exists()
        state = read_handles_unlocked()
        if seed:
            seed_handles_from_jobs(state)
        result = mutator(state)
        temp_path = HANDLES_PATH.with_suffix(".json.tmp")
        with open_private(temp_path, "w") as handle:
            json.dump(state, handle, indent=2)
            handle.write("\n")
        temp_path.replace(HANDLES_PATH)
        fcntl.flock(lock_handle, fcntl.LOCK_UN)
    return result


def handle_entry(state: dict[str, Any], username: str) -> dict[str, Any]:
    key = username.lower()
    entry = state["handles"].get(key)
    if entry is None:
        entry = {
            "handle": username,
            "name": username,
            "base_dir": "",
            "aliases": [],
            "video_count": 0,
            "known": [],
            "pending": [],
            "added_at": timestamp(),
            "last_checked": None,
        }
        state["handles"][key] = entry

    for field in ("known", "pending", "aliases"):
        if not isinstance(entry.get(field), list):
            entry[field] = []
    return entry


def mark_posts_known(entry: dict[str, Any], urls: list[str]) -> None:
    known = set(entry["known"])
    for url in urls:
        key = normalized_url_key(url)
        if key not in known:
            known.add(key)
            entry["known"].append(key)

    # Oldest first, so the cap drops posts that have long scrolled out of reach.
    del entry["known"][:-MAX_KNOWN_POSTS_PER_HANDLE]
    entry["pending"] = [url for url in entry["pending"] if normalized_url_key(url) not in known]


def seed_handles_from_jobs(state: dict[str, Any]) -> None:
    """Start the handle list from the downloads already on the dashboard."""
    jobs = [
        job
        for job in reversed(read_jobs_shared()["jobs"])
        if job.get("handle") and job.get("status") in DUPLICATE_BLOCKING_STATUSES
    ]
    folders: dict[str, list[str]] = {}
    for job in jobs:
        folders.setdefault(job["handle"].lower(), []).append(str(job.get("download_dir") or ""))

    for job in jobs:
        entry = handle_entry(state, job["handle"])
        mark_posts_known(entry, [job["url"]])
        if entry["base_dir"]:
            continue

        folder = str(job.get("download_dir") or "")
        if not folder:
            continue
        if folders[job["handle"].lower()].count(folder) > 1 and Path(folder).name:
            # Several posts in one folder is a profile batch, which downloads
            # into <base>/<profile name>.
            entry["base_dir"] = str(Path(folder).parent)
            entry["name"] = Path(folder).name
        else:
            entry["base_dir"] = folder


def remember_handle(
    username: str,
    urls: list[str],
    base_dir: str | None = None,
    name: str | None = None,
    replace_folder: bool = False,
) -> None:
    """Record downloaded posts under their handle. Never fails a download."""

    def mutator(state: dict[str, Any]) -> None:
        # A former handle belongs to the entry that lists it: never a second one.
        entry = find_handle(state, username) or handle_entry(state, username)
        mark_posts_known(entry, urls)
        if base_dir and not folder_in_base(entry, base_dir) and (replace_folder or not entry["base_dir"]):
            # A batch into a folder the handle does not have yet adds that
            # folder; the ones it already has are kept.
            set_entry_folders(
                entry, [*entry_folders(entry), {"base_dir": base_dir, "name": name or entry["handle"]}]
            )

    try:
        mutate_handles(mutator)
    except Exception as error:  # noqa: BLE001
        log_line(f"Could not record handle {username}: {error}")


def remember_downloaded_post(url: str, download_dir: str | None) -> None:
    username = twitter_status_username(url)
    if not username:
        return

    base_dir = None
    try:
        base_dir = resolve_download_dir(download_dir or load_config()["download_dir"])
    except ValueError:
        pass

    if base_dir:
        folder = Path(base_dir)
        if folder.name and is_handle_folder(username, folder.name, str(folder.parent)):
            # A post saved in <group>/<handle> belongs to the handle's folder
            # in <group>, not to a new folder of its own inside it.
            remember_handle(username, [url], base_dir=str(folder.parent), name=folder.name, replace_folder=True)
            return
    remember_handle(username, [url], base_dir=base_dir)


def is_handle_folder(username: str, folder_name: str, parent: str) -> bool:
    """Is <parent>/<folder_name> the handle's own folder, going by its name?"""
    if folder_name.lower() == username.lower():
        return True

    try:
        entry = find_handle(read_handles(), username)
    except Exception as error:  # noqa: BLE001
        log_line(f"Could not read the handle list: {error}")
        return False

    if entry and folder_name.lower() == str(entry.get("handle") or "").lower():
        # A former handle's post goes to a folder named for the current one.
        return True

    folder = folder_in_base(entry, parent) if entry else None
    return folder is not None and folder["name"] == folder_name


def mended_folder(folder: dict[str, str]) -> dict[str, str]:
    """A folder record with the doubled handle folder of old single-post writes undone.

    Those stored <group>/<handle> as base_dir for a folder also named <handle>, so
    the videos would have gone to <group>/<handle>/<handle>. When no such nested
    folder exists but the base folder does, the real base is its parent and the
    folder is named as the directory is on disk (its exact case), not as the
    handle is spelled.
    """
    base = os.path.normpath(folder["base_dir"])
    name = folder["name"]
    if not name or os.path.basename(base).lower() != name.lower():
        return folder
    if os.path.isdir(os.path.join(base, name)) or not os.path.isdir(base):
        return folder
    return {**folder, "base_dir": os.path.dirname(base), "name": os.path.basename(base)}


def entry_folders(entry: dict[str, Any]) -> list[dict[str, str]]:
    """Every folder a handle has, its main one first.

    One creator may be filed under several groups; each of those folders is
    <base_dir>/<name>.
    """
    folders: list[dict[str, str]] = []
    if entry.get("base_dir"):
        folders.append(
            {"base_dir": str(entry["base_dir"]), "name": str(entry.get("name") or entry.get("handle") or "")}
        )
    for extra in entry.get("extra_folders") or []:
        if isinstance(extra, dict) and extra.get("base_dir") and extra.get("name"):
            folders.append({"base_dir": str(extra["base_dir"]), "name": str(extra["name"])})
    # Mending can make a legacy main folder and a correct extra one the same
    # directory: that is one folder, the first (main) one kept. Case counts, since
    # the library lives on a case-sensitive filesystem.
    unique: list[dict[str, str]] = []
    seen: set[str] = set()
    for folder in map(mended_folder, folders):
        place = os.path.normpath(os.path.join(folder["base_dir"], folder["name"]))
        if place not in seen:
            seen.add(place)
            unique.append(folder)
    return unique


def set_entry_folders(entry: dict[str, Any], folders: list[dict[str, str]]) -> None:
    unique: list[dict[str, str]] = []
    for folder in folders:
        if not any(os.path.normpath(folder["base_dir"]) == os.path.normpath(kept["base_dir"]) for kept in unique):
            unique.append(folder)

    entry["base_dir"] = unique[0]["base_dir"] if unique else ""
    entry["name"] = unique[0]["name"] if unique else entry.get("handle", "")
    entry["extra_folders"] = unique[1:]


def folder_in_base(entry: dict[str, Any], base_dir: str) -> dict[str, str] | None:
    wanted = os.path.normpath(base_dir)
    for folder in entry_folders(entry):
        if os.path.normpath(folder["base_dir"]) == wanted:
            return folder
    return None


def find_handle(state: dict[str, Any], username: str) -> dict[str, Any] | None:
    """The entry for a handle, also when the name is one of its former handles."""
    wanted = username.lower()
    entry = state["handles"].get(wanted)
    if entry is not None:
        return entry
    for candidate in state["handles"].values():
        if wanted in (str(alias).lower() for alias in candidate.get("aliases") or []):
            return candidate
    return None


def known_handle_folder(username: str, base_dir: str) -> tuple[str, str] | None:
    """(current handle, folder name) when the handle already lives in base_dir."""
    try:
        entry = find_handle(read_handles(), username)
    except Exception as error:  # noqa: BLE001
        log_line(f"Could not read the handle list: {error}")
        return None

    folder = folder_in_base(entry, base_dir) if entry else None
    if not folder:
        return None
    return str(entry["handle"]), folder["name"]


def library_root() -> Path:
    return Path(resolve_download_dir(load_config()["download_dir"]))


def library_root_or_none() -> Path | None:
    try:
        return library_root()
    except ValueError:
        return None


def group_of(base_dir: str, root: Path) -> str:
    """The folder a handle is filed under, relative to the library root."""
    if not base_dir:
        return ""
    try:
        relative = Path(base_dir).relative_to(root)
    except ValueError:
        return base_dir
    return "" if str(relative) == "." else str(relative)


def handle_for_response(entry: dict[str, Any], root: Path | None = None) -> dict[str, Any]:
    folders = entry_folders(entry)
    base_dir = folders[0]["base_dir"] if folders else str(entry.get("base_dir") or "")
    return {
        "handle": entry.get("handle", ""),
        "name": folders[0]["name"] if folders else entry.get("name") or entry.get("handle", ""),
        "profile_url": f"https://x.com/{entry.get('handle', '')}/media",
        "base_dir": base_dir,
        "group": group_of(base_dir, root) if root else "",
        "folders": [
            {**folder, "group": group_of(folder["base_dir"], root) if root else ""} for folder in folders
        ],
        "aliases": list(entry.get("aliases") or []),
        "video_count": int(entry.get("video_count") or 0),
        "known_count": len(entry.get("known", [])),
        "pending_count": len(entry.get("pending", [])),
        "last_checked": entry.get("last_checked"),
        "checked_through": entry.get("checked_through"),
        "stale": entry.get("stale"),
        "added_at": entry.get("added_at"),
    }


def read_handles() -> dict[str, Any]:
    if not HANDLES_PATH.exists():
        # First use: let the write path seed the list from the dashboard.
        return mutate_handles(lambda state: state)

    ensure_state()
    with open_private(HANDLES_LOCK_PATH, "a") as lock_handle:
        fcntl.flock(lock_handle, fcntl.LOCK_SH)
        state = read_handles_unlocked()
        fcntl.flock(lock_handle, fcntl.LOCK_UN)
    return state


def is_library_dir(entry: os.DirEntry[str]) -> bool:
    # The favorites folder holds links to videos elsewhere in the group.
    return (
        not entry.name.startswith(LIBRARY_SKIP_PREFIXES)
        and entry.name != curation.vtag.FAVORITES_DIR
        and entry.is_dir(follow_symlinks=False)
    )


def library_groups(root: Path, state: dict[str, Any]) -> list[str]:
    """Every group a handle can be filed under: used ones and top-level folders."""
    folders = [folder for entry in state["handles"].values() for folder in entry_folders(entry)]
    groups = {group_of(folder["base_dir"], root) for folder in folders}
    handle_folders = {os.path.normpath(os.path.join(folder["base_dir"], folder["name"])) for folder in folders}
    try:
        with os.scandir(root) as entries:
            for entry in entries:
                if is_library_dir(entry) and os.path.normpath(entry.path) not in handle_folders:
                    groups.add(entry.name)
    except OSError:
        pass  # The share is offline; the groups in use are still worth showing.

    groups.discard("")
    return sorted(groups, key=str.lower)


def get_handles() -> dict[str, Any]:
    state = read_handles()
    root = library_root()
    entries = sorted(state["handles"].values(), key=lambda entry: str(entry.get("handle", "")).lower())
    return {
        "ok": True,
        "handles": [handle_for_response(entry, root) for entry in entries],
        "groups": library_groups(root, state),
        "library_root": str(root),
    }


def scan_handle_folder(folder: str) -> dict[str, Any]:
    """Count a handle folder's videos and read what its file names give away."""
    videos = 0
    ids: set[str] = set()
    prefixes: dict[str, int] = {}
    aliases: list[str] = []
    for current, directories, files in os.walk(folder):
        directories[:] = [name for name in directories if not name.startswith(LIBRARY_SKIP_PREFIXES)]
        if current == folder:
            # A former handle's folder is kept inside the current handle's.
            aliases = [name for name in directories if valid_twitter_username(name)]
        for name in files:
            if os.path.splitext(name)[1].lower() not in VIDEO_SUFFIXES:
                continue
            if os.path.islink(os.path.join(current, name)):
                continue  # A link is another file's, not this folder's.
            videos += 1
            match = PREFIXED_FILE_RE.match(name)
            if match and not match.group(1).isdigit():
                ids.add(match.group(2))
                if current == folder:
                    prefix = match.group(1).lower()
                    prefixes[prefix] = prefixes.get(prefix, 0) + 1

    return {"videos": videos, "ids": ids, "prefixes": prefixes, "aliases": aliases}


def handle_for_folder(name: str, scan: dict[str, Any]) -> str | None:
    username = valid_twitter_username(name)
    if username:
        return username
    # A folder named after the display name: its files still carry the handle.
    for prefix, _count in sorted(scan["prefixes"].items(), key=lambda item: -item[1]):
        if valid_twitter_username(prefix):
            return prefix
    return None


def add_to_archive(ids: set[str]) -> int:
    """Record downloaded twitter video ids in yt-dlp's archive; returns how many were new."""
    if not ids:
        return 0
    ensure_state()
    with curation.file_lock(curation.archive_lock_path(ARCHIVE_PATH)):
        try:
            existing = set(ARCHIVE_PATH.read_text(encoding="utf-8").splitlines())
        except OSError:
            existing = set()

        lines = sorted(f"twitter {video_id}" for video_id in ids)
        new_lines = [line for line in lines if line not in existing]
        if new_lines:
            needs_newline = False
            try:
                if ARCHIVE_PATH.is_file() and ARCHIVE_PATH.stat().st_size > 0:
                    with ARCHIVE_PATH.open("rb") as current:
                        current.seek(-1, os.SEEK_END)
                        needs_newline = current.read(1) != b"\n"
            except OSError:
                pass
            with open_private(ARCHIVE_PATH, "a") as handle:
                if needs_newline:
                    handle.write("\n")
                handle.write("".join(f"{line}\n" for line in new_lines))
        return len(new_lines)


def import_library() -> dict[str, Any]:
    """Build the handle list from the folders under the download folder.

    The layout is <group>/<handle>/ with a former handle's folder nested inside
    the current one; a handle folder may also sit at the top level.
    """
    root = library_root()
    if not root.is_dir():
        raise MissingDownloadDir(f"The download folder is not available: {root}")

    found: list[dict[str, Any]] = []
    skipped: list[str] = []
    archive_ids: set[str] = set()

    def consider(path: str, name: str, base_dir: str) -> bool:
        scan = scan_handle_folder(path)
        username = handle_for_folder(name, scan)
        if not username:
            return False
        archive_ids.update(scan["ids"])
        found.append(
            {
                "handle": username,
                "base_dir": base_dir,
                "name": name,
                "aliases": [alias for alias in scan["aliases"] if alias.lower() != username.lower()],
                "video_count": scan["videos"],
            }
        )
        return True

    with os.scandir(root) as top_entries:
        top_level = sorted((entry for entry in top_entries if is_library_dir(entry)), key=lambda e: e.name.lower())
    for top in top_level:
        with os.scandir(top.path) as child_entries:
            children = sorted((entry for entry in child_entries if is_library_dir(entry)), key=lambda e: e.name.lower())

        # A top-level folder whose own files carry its name is a handle that
        # was downloaded straight into the library root, not a group.
        own_prefix = any(
            (match := PREFIXED_FILE_RE.match(name)) and match.group(1).lower() == top.name.lower()
            for name in os.listdir(top.path)
        )
        if own_prefix and valid_twitter_username(top.name):
            consider(top.path, top.name, str(root))
            continue

        for child in children:
            if not consider(child.path, child.name, top.path):
                skipped.append(f"{top.name}/{child.name}")

    def mutator(state: dict[str, Any]) -> dict[str, Any]:
        added = 0
        totals: dict[str, int] = {}
        several: set[str] = set()
        for item in found:
            key = item["handle"].lower()
            if key not in state["handles"]:
                added += 1
            entry = handle_entry(state, item["handle"])
            if key in totals:
                # The same creator filed under another group as well.
                several.add(key)
            else:
                entry["handle"] = item["handle"]
            totals[key] = totals.get(key, 0) + item["video_count"]
            entry["video_count"] = totals[key]
            set_entry_folders(
                entry, [*entry_folders(entry), {"base_dir": item["base_dir"], "name": item["name"]}]
            )
            known_aliases = {alias.lower() for alias in entry["aliases"]}
            entry["aliases"].extend(alias for alias in item["aliases"] if alias.lower() not in known_aliases)
        return {"added": added, "total": len(state["handles"]), "several": len(several)}

    counts = mutate_handles(mutator)
    return {
        "ok": True,
        "found": len(found),
        "added": counts["added"],
        "total": counts["total"],
        "videos": sum(item["video_count"] for item in found),
        "archive_added": add_to_archive(archive_ids),
        "skipped": skipped[:50],
        "skipped_count": len(skipped),
        "in_several_groups": counts["several"],
    }


def valid_group(group: Any) -> str:
    """A group is one folder name directly under the library root; "" is the root."""
    name = str(group or "").strip()
    if not name:
        return ""
    if name in {".", ".."} or "/" in name or "\x00" in name or "$" in name or name.startswith(LIBRARY_SKIP_PREFIXES):
        raise ValueError(f"'{name}' cannot be used as a group name.")
    return name


def add_handle(username: str, group: Any) -> dict[str, Any]:
    root = library_root()
    base_dir = root / valid_group(group)

    def mutator(state: dict[str, Any]) -> dict[str, Any]:
        existing = find_handle(state, username)
        if existing:
            raise ValueError(f"@{username} is already in the list as @{existing['handle']}.")
        entry = handle_entry(state, username)
        entry["base_dir"] = str(base_dir)
        return {"ok": True, "handle": handle_for_response(entry, root)}

    return mutate_handles(mutator)


def handle_folder_is_busy(folder: Path) -> bool:
    prefix = os.path.normpath(str(folder))
    for job in read_jobs_shared()["jobs"]:
        if job.get("status") not in ACTIVE_STATUSES:
            continue
        job_dir = os.path.normpath(str(job.get("download_dir") or ""))
        if job_dir == prefix or job_dir.startswith(prefix + os.sep):
            return True
    return False


def move_folder(source: Path, destination: Path) -> None:
    if destination.exists():
        raise ValueError(f"{destination} already exists; nothing was moved.")
    destination.parent.mkdir(parents=True, exist_ok=True)
    source.rename(destination)


def update_handle(
    username: str,
    new_handle: str | None,
    group: Any | None,
    from_group: Any | None = None,
) -> dict[str, Any]:
    """Rename a handle and/or file one of its folders under another group.

    A rename follows the library's convention: the new handle gets a folder and
    the old handle's folder moves inside it, so one person's videos stay under
    their current handle. A handle filed under several groups is renamed in
    each of them. Renaming to a handle that is already listed merges the two
    the same way. A group change moves the folder the handle has in
    from_group (its main folder when that is not given).
    """
    root = library_root()

    def folder_path(folder: dict[str, str]) -> Path:
        return Path(folder["base_dir"]) / folder["name"]

    def mutator(state: dict[str, Any]) -> dict[str, Any]:
        entry = require_handle(state, username)
        old_key = entry["handle"].lower()
        folders = entry_folders(entry)
        renamed = bool(new_handle) and new_handle.lower() != old_key

        moving: dict[str, str] | None = None
        target_base = ""
        if group is not None and folders:
            source_base = str(root / valid_group(from_group)) if from_group is not None else folders[0]["base_dir"]
            moving = next(
                (f for f in folders if os.path.normpath(f["base_dir"]) == os.path.normpath(source_base)), None
            )
            if moving is None:
                raise ValueError(f"@{entry['handle']} has no folder in that group.")
            target_base = str(root / valid_group(group))
            if os.path.normpath(target_base) == os.path.normpath(moving["base_dir"]):
                moving = None
            elif folder_in_base(entry, target_base):
                raise ValueError(f"@{entry['handle']} already has a folder in that group.")

        target = state["handles"].get(new_handle.lower()) if renamed else None
        if target is not None:
            # Merging into a handle that already has a place in the library.
            target = handle_entry(state, target["handle"])

        touched = list(folders) if renamed else ([moving] if moving else [])
        if renamed and target is not None:
            touched.extend(entry_folders(target))
        if any(handle_folder_is_busy(folder_path(folder)) for folder in touched):
            raise ValueError(f"@{entry['handle']} has downloads queued or running. Try again when they finish.")

        # Validate and plan every folder move before touching the filesystem, so
        # a collision in a later group never leaves earlier groups half-moved.
        planned_moves: list[tuple[Path, Path]] = []
        moved_from: set[Path] = set()
        if moving:
            src = folder_path(moving)
            dst = Path(target_base) / moving["name"]
            if src.is_dir():
                if dst.exists():
                    raise ValueError(f"{dst} already exists; nothing was moved.")
                planned_moves.append((src, dst))
                moved_from.add(src)

        new_folders: list[dict[str, str]] = []
        if renamed:
            post_group_folders = [
                {**folder, "base_dir": target_base} if folder is moving else dict(folder)
                for folder in folders
            ]
            new_folders = entry_folders(target) if target is not None else []
            for original, folder in zip(folders, post_group_folders):
                # In each group, the old folder goes inside the new handle's folder
                # there, which is created when the new handle has none yet.
                home = (folder_in_base(target, folder["base_dir"]) if target is not None else None) or {
                    "base_dir": folder["base_dir"],
                    "name": new_handle,
                }
                src = folder_path(folder)
                exists_on_disk = folder_path(original) in moved_from or src.is_dir()
                if exists_on_disk and src != folder_path(home):
                    dst = folder_path(home) / folder["name"]
                    if dst.exists():
                        raise ValueError(f"{dst} already exists; nothing was moved.")
                    planned_moves.append((src, dst))
                new_folders.append(home)

        completed: list[tuple[Path, Path]] = []
        try:
            for src, dst in planned_moves:
                move_folder(src, dst)
                completed.append((src, dst))
        except Exception:
            for src, dst in reversed(completed):
                try:
                    dst.rename(src)
                except OSError:
                    pass
                try:
                    dst.parent.rmdir()
                except OSError:
                    pass
            raise

        if moving:
            moving["base_dir"] = target_base
            set_entry_folders(entry, folders)
        elif group is not None and not folders:
            # Only listed so far: nothing on disk to move.
            entry["base_dir"] = str(root / valid_group(group))

        if not renamed:
            if new_handle:
                entry["handle"] = new_handle  # Only the capitalisation changed.
            return {"ok": True, "handle": handle_for_response(entry, root)}

        del state["handles"][old_key]
        if target is None:
            target = handle_entry(state, new_handle)
            target["added_at"] = entry.get("added_at") or target["added_at"]
            target["last_checked"] = entry.get("last_checked")
            target["checked_through"] = entry.get("checked_through")
            if not new_folders and entry.get("base_dir"):
                new_folders.append({"base_dir": str(entry["base_dir"]), "name": new_handle})
        set_entry_folders(target, new_folders)

        former = [entry["handle"], *entry["aliases"]]
        listed = {alias.lower() for alias in target["aliases"]} | {target["handle"].lower()}
        target["aliases"].extend(alias for alias in former if alias.lower() not in listed)
        target["video_count"] = int(target.get("video_count") or 0) + int(entry.get("video_count") or 0)
        mark_posts_known(target, list(entry["known"]))
        # What was pending is addressed to the old name; the next check finds it again.
        return {"ok": True, "handle": handle_for_response(target, root)}

    return mutate_handles(mutator)


def require_handle(state: dict[str, Any], username: str) -> dict[str, Any]:
    entry = state["handles"].get(username.lower())
    if entry is None:
        raise ValueError(f"@{username} is not in the handle list.")
    return handle_entry(state, username)


def record_handle_scan(
    username: str,
    urls: list[Any],
    newest_id: Any = None,
    complete: bool = False,
) -> dict[str, Any]:
    """Store which posts on a handle's profile have not been downloaded yet.

    A check stops where the previous complete check began (checked_through),
    so it only sees the newest posts: what it finds is added to what is still
    pending, and checked_through moves up only when the check got all the way
    down to it. A check cut short leaves it, so the next one covers the gap.
    """
    target = {"provider": "twitter", "key": username}

    def mutator(state: dict[str, Any]) -> dict[str, Any]:
        entry = require_handle(state, username)
        known = set(entry["known"])
        pending: list[str] = []
        seen: set[str] = set()
        for raw_url in [*entry["pending"], *urls]:
            try:
                url = normalize_url(str(raw_url))
            except ValueError:
                continue
            key = normalized_url_key(url)
            if not valid_batch_item(url, target) or key in known or key in seen:
                continue
            seen.add(key)
            pending.append(url)

        entry["pending"] = pending[:MAX_PROFILE_BATCH_JOBS]
        entry["last_checked"] = timestamp()
        entry["stale"] = None  # The profile was there after all.
        newest = str(newest_id or "")
        if complete and newest.isdigit():
            current = str(entry.get("checked_through") or "")
            if not current.isdigit() or int(newest) > int(current):
                entry["checked_through"] = newest
        return {"ok": True, "handle": handle_for_response(entry, library_root_or_none())}

    return mutate_handles(mutator)


def set_handle_stale(username: str, stale: bool) -> dict[str, Any]:
    """Mark a handle whose account is gone, so group checks pass it by."""

    def mutator(state: dict[str, Any]) -> dict[str, Any]:
        entry = require_handle(state, username)
        entry["stale"] = timestamp() if stale else None
        return {"ok": True, "handle": handle_for_response(entry, library_root_or_none())}

    return mutate_handles(mutator)


def mark_handle_seen(username: str) -> dict[str, Any]:
    def mutator(state: dict[str, Any]) -> dict[str, Any]:
        entry = require_handle(state, username)
        mark_posts_known(entry, list(entry["pending"]))
        return {"ok": True, "handle": handle_for_response(entry, library_root_or_none())}

    return mutate_handles(mutator)


def remove_handle(username: str) -> dict[str, Any]:
    def mutator(state: dict[str, Any]) -> dict[str, Any]:
        removed = state["handles"].pop(username.lower(), None)
        return {"ok": True, "removed": 1 if removed else 0}

    return mutate_handles(mutator)


def download_handle_pending(username: str, group: Any | None = None) -> dict[str, Any]:
    def mutator(state: dict[str, Any]) -> dict[str, Any]:
        entry = require_handle(state, username)
        folders = entry_folders(entry)
        folder = folders[0] if folders else None
        if group is not None:
            # Filed under several groups: the videos go where they were asked for.
            folder = folder_in_base(entry, str(library_root() / valid_group(group)))
            if folder is None and folders:
                raise ValueError(f"@{entry['handle']} has no folder in that group.")
        return {
            "handle": entry["handle"],
            "name": folder["name"] if folder else None,
            "base_dir": folder["base_dir"] if folder else None,
            "pending": list(entry["pending"]),
        }

    entry = mutate_handles(mutator)
    if not entry["pending"]:
        return {"ok": False, "error": f"@{username} has no new videos. Check the profile first."}

    # Queued like a scan of the media page, so the videos land in the same
    # folder as the handle's earlier downloads and are marked as seen.
    return start_profile_download_jobs(
        f"https://x.com/{entry['handle']}/media",
        "handle-check",
        entry["base_dir"],
        entry["pending"],
        False,
        entry["name"],
    )


def message_handle(message: dict[str, Any]) -> str:
    username = valid_twitter_username(str(message.get("handle", "")).strip().lstrip("@"))
    if not username:
        raise ValueError("Missing or invalid handle field.")
    return username


def handle_download_message(message: dict[str, Any]) -> dict[str, Any]:
    url = str(message.get("url", "")).strip()
    if not url:
        raise ValueError("Missing url field.")
    source = str(message.get("source", "extension")).strip() or "extension"
    download_dir = message.get("download_dir")
    if download_dir is not None and not isinstance(download_dir, str):
        raise ValueError("download_dir must be a string when provided.")
    allow_duplicate = bool(message.get("allow_duplicate", False))
    profile_name = message.get("profile_name")
    if profile_name is not None and not isinstance(profile_name, str):
        raise ValueError("profile_name must be a string when provided.")
    if profile_name is not None and len(profile_name) > MAX_PROFILE_NAME_CHARS:
        profile_name = profile_name[:MAX_PROFILE_NAME_CHARS]
    if batch_target_for_url(url):
        raw_profile_urls = message.get("profile_urls")
        if not isinstance(raw_profile_urls, list):
            raw_profile_urls = []
        profile_urls = [str(profile_url).strip() for profile_url in raw_profile_urls]
        profile_urls = [profile_url for profile_url in profile_urls if profile_url]
        return start_profile_download_jobs(
            url,
            source,
            download_dir,
            profile_urls,
            allow_duplicate,
            profile_name,
        )
    return start_download_job(url, source, download_dir, allow_duplicate)


def handle_message(message: dict[str, Any]) -> dict[str, Any]:
    message_type = message.get("type")

    if message_type == "download":
        try:
            return handle_download_message(message)
        except MissingDownloadDir as error:
            return {"ok": False, "missing_dir": True, "error": str(error)}

    if message_type == "get_config":
        config = load_config()
        return {
            "ok": True,
            "config": config_for_response(config),
            "config_path": str(CONFIG_PATH),
            "log_path": str(LOG_PATH),
        }

    if message_type == "get_downloads":
        return get_jobs()

    if message_type == "start_download_job":
        job_id = str(message.get("job_id", "")).strip()
        if not job_id:
            raise ValueError("Missing job_id field.")
        return force_download_job(job_id)

    if message_type == "cancel_download_job":
        job_id = str(message.get("job_id", "")).strip()
        if not job_id:
            raise ValueError("Missing job_id field.")
        return cancel_download_job(job_id)

    if message_type == "remove_download_job":
        job_id = str(message.get("job_id", "")).strip()
        if not job_id:
            raise ValueError("Missing job_id field.")
        return remove_download_job(job_id)

    if message_type == "clear_download_jobs":
        return clear_download_jobs()

    if message_type == "retry_failed_jobs":
        return retry_failed_jobs()

    if message_type == "open_download_folder":
        job_id = str(message.get("job_id", "")).strip()
        if not job_id:
            raise ValueError("Missing job_id field.")
        return open_download_folder(job_id)

    library_response = handle_library_message(str(message_type), message)
    if library_response is not None:
        return library_response

    curation_response = handle_curation_message(str(message_type), message)
    if curation_response is not None:
        return curation_response

    if message_type == "play_download":
        job_id = str(message.get("job_id", "")).strip()
        if not job_id:
            raise ValueError("Missing job_id field.")
        return play_download(job_id)

    if message_type == "get_thumbnails":
        job_ids = message.get("job_ids")
        if not isinstance(job_ids, list):
            raise ValueError("get_thumbnails expects a job_ids list.")
        return get_thumbnails(job_ids)

    if message_type == "get_handles":
        return get_handles()

    if message_type == "import_library":
        try:
            return import_library()
        except MissingDownloadDir as error:
            return {"ok": False, "missing_dir": True, "error": str(error)}

    if message_type == "add_handle":
        return add_handle(message_handle(message), message.get("group"))

    if message_type == "update_handle":
        new_handle = message.get("new_handle")
        if new_handle is not None:
            new_handle = message_handle({"handle": new_handle})
        return update_handle(
            message_handle(message), new_handle, message.get("group"), message.get("from_group")
        )

    if message_type == "record_handle_scan":
        urls = message.get("urls")
        if not isinstance(urls, list):
            raise ValueError("record_handle_scan expects a urls list.")
        return record_handle_scan(
            message_handle(message), urls, message.get("newest_id"), bool(message.get("complete"))
        )

    if message_type == "download_handle_pending":
        try:
            return download_handle_pending(message_handle(message), message.get("group"))
        except MissingDownloadDir as error:
            return {"ok": False, "missing_dir": True, "error": str(error)}

    if message_type == "set_handle_stale":
        return set_handle_stale(message_handle(message), bool(message.get("stale")))

    if message_type == "mark_handle_seen":
        return mark_handle_seen(message_handle(message))

    if message_type == "remove_handle":
        return remove_handle(message_handle(message))

    if message_type == "choose_download_dir":
        initial_dir = message.get("initial_dir")
        if initial_dir is not None and not isinstance(initial_dir, str):
            raise ValueError("initial_dir must be a string when provided.")
        return choose_download_dir(initial_dir)

    if message_type == "save_config":
        candidate = message.get("config")
        if not isinstance(candidate, dict):
            raise ValueError("save_config expects a config object.")
        config = save_config(candidate)
        return {
            "ok": True,
            "config": config_for_response(config),
            "config_path": str(CONFIG_PATH),
            "log_path": str(LOG_PATH),
        }

    raise ValueError(f"Unsupported message type: {message_type!r}")


def main() -> int:
    if len(sys.argv) == 3 and sys.argv[1] == "--worker":
        return run_download_worker(sys.argv[2])

    remember_extension_origin(sys.argv)

    try:
        message = read_message()
        if message is None:
            return 0
        response = handle_message(message)
    except Exception as error:  # noqa: BLE001
        log_line(f"Host error: {error}")
        response = {"ok": False, "error": str(error), "log_path": str(LOG_PATH)}

    send_message(response)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
