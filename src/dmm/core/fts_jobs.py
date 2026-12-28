"""Read-only FTS job views for the API over core.fts.FTSClient. A value FTS did not give is None, never 0."""
import logging
import math
import re
import threading
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor, wait
from datetime import datetime, timezone
from urllib.parse import urlsplit

from dmm.core.config import config_get
from dmm.core.fts import FTSClient, FTSQueryError

JOB_ID_RE = re.compile(r"^[A-Za-z0-9-]{1,64}$")
# The file fields Rucio's own client asks for.
_FILE_FIELDS = "file_id,file_state,source_surl,dest_surl,filesize,reason,retry,start_time,finish_time"
_MAX_WORKERS = 5
# Wall-clock budget for one request's fan-out, on top of each call's own timeout.
_DEADLINE_SECONDS = 30
_CACHE_SECONDS = 10
_CACHE_MAX = 256
_CACHE_MAX_FILES = 5000
_TOP_ERRORS = 5
_REASON_CHARS = 300

_cache = {}
_cache_lock = threading.Lock()


def _error(job_id, host, code, message):
    return {"job_id": job_id, "fts_host": host, "status": "error", "error": {"code": code, "message": message}}


def _origin(host):
    parts = urlsplit(host)
    return (parts.hostname or "").lower(), parts.port


def _timestamp(value):
    """FTS times are naive UTC strings."""
    try:
        when = datetime.fromisoformat(value)
    except (TypeError, ValueError):
        return None
    return when.replace(tzinfo=when.tzinfo or timezone.utc)


def _iso(value):
    when = _timestamp(value)
    return when.isoformat().replace("+00:00", "Z") if when else None


def _number(value):
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        return None
    return value


def _text(value):
    return value[:_REASON_CHARS] if isinstance(value, str) and value else None


def monitor_url(host, job_id):
    """FTS's web monitor for a job: [fts] monitor_url if set, else the usual :8449 next to a :8446 REST port."""
    base = config_get("fts", "monitor_url", default=None)
    if not base:
        parts = urlsplit(host)
        if parts.port != 8446:
            return None
        base = f"{parts.scheme}://{parts.hostname}:8449/fts3/ftsmon"
    return f"{base.rstrip('/')}/#/job/{job_id}"


def _load(job_id):
    """The FTS job and its files, as FTS gave them. Raises FTSQueryError."""
    if not isinstance(job_id, str) or not JOB_ID_RE.match(job_id):
        raise FTSQueryError("bad_response", "FTS job id is malformed")
    now = time.monotonic()
    with _cache_lock:
        hit = _cache.get(job_id)
        if hit and now - hit[0] < _CACHE_SECONDS:
            return hit[1]
    job = FTSClient().get_json(f"/jobs/{job_id}", params={"files": _FILE_FIELDS})
    if not isinstance(job, dict):
        raise FTSQueryError("bad_response", f"FTS answer for job {job_id} is not an object")
    files = job.pop("files", None)
    if files is not None and (not isinstance(files, list) or not all(isinstance(f, dict) for f in files)):
        raise FTSQueryError("bad_response", f"FTS answer for job {job_id} has malformed files")
    if files is None or len(files) <= _CACHE_MAX_FILES:
        with _cache_lock:
            if len(_cache) >= _CACHE_MAX:
                _cache.clear()
            _cache[job_id] = (now, (job, files))
    return job, files


def _throughput_mbps(finished):
    starts = [t for t in (_timestamp(f.get("start_time")) for f in finished) if t]
    ends = [t for t in (_timestamp(f.get("finish_time")) for f in finished) if t]
    sizes = [_number(f.get("filesize")) for f in finished]
    if not starts or not ends or any(s is None for s in sizes):
        return None
    seconds = (max(ends) - min(starts)).total_seconds()
    # Decimal Mbps, as everywhere else in DMM.
    return round(sum(sizes) * 8 / 1e6 / seconds, 2) if seconds > 0 else None


def summarize(job_id, host, job, files):
    """
    One job as the API reports it.

    files is None when FTS returned no file list, so the counts, bytes, retries
    and errors are None too. bytes.done counts finished files only: FTS gives no
    progress for a file still moving.
    """
    out = {
        "job_id": job_id,
        "fts_host": host,
        "status": "ok",
        "state": job.get("job_state"),
        "source_se": job.get("source_se"),
        "dest_se": job.get("dest_se"),
        "submit_time": _iso(job.get("submit_time")),
        "finish_time": _iso(job.get("job_finished")),
        "reason": _text(job.get("reason")),
        "monitor_url": monitor_url(host, job_id),
        "files": None,
        "bytes": None,
        "throughput_mbps": None,
        "retries": None,
        "errors": None,
    }
    if files is None:
        return out
    states = [f.get("file_state") if isinstance(f.get("file_state"), str) else "UNKNOWN" for f in files]
    finished = [f for f, state in zip(files, states) if state == "FINISHED"]
    sizes = [_number(f.get("filesize")) for f in files]
    out["files"] = {"total": len(files), "by_state": dict(Counter(states))}
    done_sizes = [_number(f.get("filesize")) for f in finished]
    out["bytes"] = {
        "done": None if any(s is None for s in done_sizes) else sum(done_sizes),
        "total": None if any(s is None for s in sizes) else sum(sizes),
    }
    out["throughput_mbps"] = _throughput_mbps(finished)
    if any(_number(f.get("retry")) is not None for f in files):
        retries = [_number(f.get("retry")) or 0 for f in files]
        out["retries"] = {"total": sum(retries), "files_retried": sum(1 for r in retries if r)}
    reasons = Counter(text for text in (_text(f.get("reason")) for f in files) if text)
    out["errors"] = [{"reason": r, "count": n} for r, n in reasons.most_common(_TOP_ERRORS)]
    return out


def _query(job_id, host):
    """One tracked job's summary, or an error entry. `host` is where Rucio says it was submitted."""
    configured = config_get("fts", "fts_host")
    if host and _origin(host) != _origin(configured):
        return _error(job_id, host, "host_mismatch", f"Job is on {host}; DMM only queries {configured}")
    try:
        job, files = _load(job_id)
        return summarize(job_id, configured, job, files)
    except FTSQueryError as e:
        return _error(job_id, configured, e.code, e.message)
    except Exception as e:
        logging.error(f"Unexpected error reading FTS job {job_id}: {e}", exc_info=True)
        return _error(job_id, configured, "bad_response", f"Unreadable FTS answer for job {job_id}")


def query_jobs(jobs):
    """Summaries for {job_id: host}, in order, queried in parallel within a time budget."""
    pool = ThreadPoolExecutor(max_workers=_MAX_WORKERS)
    try:
        futures = [(job_id, host, pool.submit(_query, job_id, host)) for job_id, host in jobs]
        wait([f for _, _, f in futures], timeout=_DEADLINE_SECONDS)
        results = []
        for job_id, host, f in futures:
            if not f.done():
                results.append(_error(job_id, host, "timeout", f"No answer from FTS within {_DEADLINE_SECONDS}s"))
                continue
            try:
                results.append(f.result())
            except Exception:
                logging.exception(f"Unexpected error summarising FTS job {job_id}")
                results.append(_error(job_id, host, "bad_response", f"Unreadable FTS answer for job {job_id}"))
        return results
    finally:
        pool.shutdown(wait=False, cancel_futures=True)


def job_detail(job_id, with_files=False, file_state=None, file_limit=100, file_offset=0):
    """
    One job's summary and, if asked, a page of its files. Raises FTSQueryError.

    The counts always cover every file; file_state and the page only shape the list.
    """
    host = config_get("fts", "fts_host")
    job, files = _load(job_id)
    out = summarize(job_id, host, job, files)
    if with_files:
        if files is None:
            raise FTSQueryError("bad_response", f"FTS gave no file list for job {job_id}")
        rows = [f for f in files if file_state is None or f.get("file_state") == file_state]
        out["transfers"] = {
            "total": len(rows),
            "offset": file_offset,
            "limit": file_limit,
            "files": [
                {
                    "file_id": f.get("file_id"),
                    "state": f.get("file_state"),
                    "source": f.get("source_surl"),
                    "destination": f.get("dest_surl"),
                    "bytes": f.get("filesize"),
                    "retries": f.get("retry"),
                    "reason": (f.get("reason") or None) and f["reason"][:_REASON_CHARS],
                    "start_time": _iso(f.get("start_time")),
                    "finish_time": _iso(f.get("finish_time")),
                }
                for f in rows[file_offset:file_offset + file_limit]
            ],
        }
    return out
