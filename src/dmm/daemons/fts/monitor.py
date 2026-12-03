import logging
from datetime import datetime

from dmm.daemons.base import DaemonBase
from dmm.models.base import utcnow
from dmm.models.request import Request, RequestStatus
from dmm.db.session import databased
from dmm.core.rucio import get_fts_job_ids, get_rule_progress, rucio_unreachable

# Requests with a live circuit, which is when their transfers are worth watching.
_MONITORED_STATUSES = [
    RequestStatus.PROVISIONED, RequestStatus.STALE,
    RequestStatus.MODIFIED, RequestStatus.FINISHED,
]
# A finished request can be cancelled before the monitor gets to it (no
# keep-alive), so a cancelled one is still read for this long after the rule
# finished, until none of its files are pending.
_CANCELED_FOLLOW_SECONDS = 600

# Rucio lock states, under the FTS file state names the summary has always used.
_LOCK_FILE_STATES = (("ok", "FINISHED"), ("replicating", "SUBMITTED"), ("stuck", "FAILED"))


class FTSMonitorDaemon(DaemonBase):
    """
    Follows a rule's transfers through Rucio.

    The rule's lock counts say how many of its files are done, pending and stuck,
    and the rule's size gives the bytes. Rucio's poller keeps them in step with
    FTS, so FTS itself is never asked, and no FTS server's certificate has to be
    trusted. The FTS jobs carrying the rule are still noted from Rucio's in-flight
    requests, for anyone tracing a transfer into FTS.
    """

    def process(self, **kwargs):
        self.run_once(**kwargs)

    @databased
    def run_once(self, client=None, session=None):
        if rucio_unreachable(client):
            return
        reqs = Request.get_by_status(statuses=_MONITORED_STATUSES + [RequestStatus.CANCELED], session=session)
        for req in reqs:
            if req.transfer_status == RequestStatus.CANCELED and not _still_followed(req):
                continue
            try:
                self._monitor(req, client, session)
            except Exception as e:
                logging.error(f"Error monitoring transfers for request {req.rule_id}: {e}", exc_info=True)

    def _monitor(self, req, client, session):
        jobs = {job_id: dict(job) for job_id, job in (req.fts_jobs or {}).items()}
        src_rse = req.src_logical_site or (req.src_site.name if req.src_site else None)
        dst_rse = req.dst_logical_site or (req.dst_site.name if req.dst_site else None)
        if src_rse and dst_rse:
            for job_id, host in get_fts_job_ids(client, src_rse, dst_rse, req.rule_id).items():
                if job_id not in jobs:
                    logging.info(f"Found FTS job {job_id} on {host} for request {req.rule_id}")
                    jobs[job_id] = {"host": host}

        progress = get_rule_progress(client, req.rule_id)
        req.set_fts_monitoring(jobs, _summarize(progress, req.rule_size, len(jobs), req.fts_summary), session=session)


def _still_followed(req):
    """Whether a cancelled request's rule is still worth a look."""
    files = (req.fts_summary or {}).get("files")
    if files and not files.get("SUBMITTED"):
        return False
    finished_at = req.rucio_finished_at
    return finished_at is not None and (utcnow() - finished_at).total_seconds() < _CANCELED_FOLLOW_SECONDS


def _summarize(progress, rule_size, jobs, previous=None):
    """
    The rule's progress, from its lock counts.

    bytes_done is the rule's size shared out evenly over its files, as Rucio's
    rule gives counts, not sizes.

    Throughput is the rate files were delivered at since the monitor first saw the
    rule: bytes done since then over Rucio's time from then to the last file done.
    Rucio stamps the rule each time a file finishes, so both ends are on its
    clock. It describes files that are done, so it says nothing about a transfer
    that is stuck right now - the file counts and progress_at do.

    progress_at is when DMM last saw files or bytes delivered, on DMM's own clock,
    so a stall can be timed without trusting the two to agree. complete says
    whether Rucio answered this pass; when it didn't, the figures are the last
    ones it gave.
    """
    previous = previous or {}
    now = utcnow().isoformat()
    if progress is None:
        return {**previous, "jobs": jobs, "complete": False, "checked_at": now}

    files = {state: progress[key] for key, state in _LOCK_FILE_STATES if progress[key]}
    total = sum(files.values())
    size = int(rule_size) if rule_size and rule_size > 0 else None
    bytes_done = size * progress["ok"] // total if size and total else 0
    updated_at = progress["updated_at"]

    progress_at = previous.get("progress_at")
    if (progress_at is None or bytes_done > (previous.get("bytes_done") or 0)
            or progress["ok"] > (previous.get("files") or {}).get("FINISHED", 0)):
        progress_at = now

    rate_from = previous.get("rate_from")
    if not rate_from or not rate_from["at"] or bytes_done < rate_from["bytes"]:
        rate_from = {"at": updated_at.isoformat() if updated_at else None, "bytes": bytes_done}

    throughput_mbps = previous.get("throughput_mbps") if previous.get("rate_from") == rate_from else None
    if rate_from["at"] and updated_at and bytes_done > rate_from["bytes"]:
        seconds = (updated_at - datetime.fromisoformat(rate_from["at"])).total_seconds()
        if seconds > 0:
            # Bandwidth everywhere else in DMM is decimal Mbps.
            throughput_mbps = round((bytes_done - rate_from["bytes"]) * 8 / 1e6 / seconds, 2)

    return {
        "jobs": jobs,
        "files": files,
        "bytes": size,
        "bytes_done": bytes_done,
        "throughput_mbps": throughput_mbps,
        "rate_from": rate_from,
        "progress_at": progress_at,
        "complete": True,
        "checked_at": now,
        "source": "rucio",
    }
