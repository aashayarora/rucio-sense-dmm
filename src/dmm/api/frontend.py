import logging
import hashlib
import os
import re
import asyncio
import csv
import io
import math
from hmac import compare_digest
from datetime import datetime, timezone
from json import JSONDecodeError
from typing import Optional
from urllib.parse import urlencode

from fastapi import FastAPI, Header, HTTPException, Query, Request
from fastapi.responses import HTMLResponse, JSONResponse, PlainTextResponse
from fastapi.templating import Jinja2Templates
from fastapi.staticfiles import StaticFiles
from starlette.concurrency import run_in_threadpool

from sqlmodel import or_, select

from dmm import LOG_BACKUP_COUNT, LOG_FILE
from dmm.api.auth import LoginRequired, build_router, current_user, login_enabled
from dmm.db.session import databased, get_session
from dmm.models.base import utcnow
from dmm.models.request import Request as DBRequest, RequestStatus
from dmm.models.site import Site
from dmm.models.mesh import Mesh
from dmm.core.config import config_get, config_get_int
from dmm.core.config import config_get_float
from dmm.core.allocation import refresh_all_sites
from dmm.core.sense_triage import RECOMMENDATIONS
from dmm.core.health import health_report
from dmm.api.serializers import _iso, mesh_to_dict, request_to_dict, site_to_dict
from dmm.core.fts import FTSQueryError, fts_query_configured, stream_adjustment_enabled
from dmm.core import fts_jobs
from dmm.core.sense import cancel_link, delete_instance
from dmm.core.utils import release_endpoints_and_addresses
from dmm.core.liveness import liveness_view

from rucio.client import Client

current_directory = os.path.dirname(os.path.abspath(__file__))
templates_folder = os.path.join(current_directory, "templates")
static_folder = os.path.join(current_directory, "static")

templates = Jinja2Templates(directory=templates_folder)


def _static_version(name):
    """
    A short content hash for a static file, for its URL's query string.

    Static files are served without cache headers, so browsers keep a copy across
    deploys and render new markup with old CSS or scripts. A URL that changes with
    the file's contents makes every deploy that touches it fetch it afresh.
    """
    try:
        with open(os.path.join(static_folder, name), "rb") as handle:
            return hashlib.sha256(handle.read()).hexdigest()[:12]
    except OSError:
        return "0"


templates.env.globals["css_version"] = _static_version("styles.css")
templates.env.globals["js_version"] = _static_version("ui.js")
templates.env.globals["current_user"] = current_user
templates.env.globals["liveness_view"] = liveness_view
templates.env.filters["liveness_view"] = liveness_view
templates.env.filters["iso_utc"] = _iso

api = FastAPI()
api.mount("/static", StaticFiles(directory=static_folder), name="static")
api.add_middleware(LoginRequired)
api.include_router(build_router(templates))


def _api_token():
    """Shared secret for the mutating endpoints, or None when unset."""
    return config_get("dmm", "api_token", default=None)


def auth_enabled() -> bool:
    """Are the mutating endpoints protected, by a login or a token?"""
    return login_enabled() or bool(_api_token())


def _token_only() -> bool:
    """Only a bearer token unlocks the actions, which the pages cannot send."""
    return bool(_api_token()) and not login_enabled()


def _require_token(request: Request, authorization: Optional[str]):
    """Guard the POST endpoints.

    With [auth] login on, LoginRequired has already let only logged-in users
    through. Otherwise off unless [dmm] api_token is configured, so this cannot
    break an existing deployment on upgrade. That default is not safe -- these
    endpoints cancel circuits and reset requests, and DMM is typically on a
    public ingress -- so startup logs a warning while neither is set.
    """
    if login_enabled():
        logging.info(f"{request.url.path} requested by {current_user(request)['username']}")
        return
    expected = _api_token()
    if not expected:
        return
    if not authorization or not authorization.startswith("Bearer "):
        raise HTTPException(status_code=401, detail="Missing bearer token")
    # Constant time: a short-circuiting == leaks the token a character at a time.
    if not compare_digest(authorization[7:], expected):
        raise HTTPException(status_code=403, detail="Invalid token")


async def _parse_json_or_400(request: Request) -> dict:
    try:
        data = await request.json()
    except (JSONDecodeError, ValueError):
        raise HTTPException(status_code=400, detail="Invalid JSON payload")
    if not isinstance(data, dict):
        raise HTTPException(status_code=400, detail="JSON payload must be an object")
    return data


def _require_rule_id(data: dict) -> str:
    rule_id = data.get("rule_id")
    if not rule_id or not isinstance(rule_id, str):
        raise HTTPException(status_code=400, detail="Missing or invalid 'rule_id'")
    return rule_id


def _get_request_or_404(rule_id: str, session):
    req = DBRequest.get_by_id(rule_id, session=session)
    if req is None:
        raise HTTPException(status_code=404, detail=f"Request '{rule_id}' not found")
    return req


def _validate_sense_request(req):
    if req.transfer_status == RequestStatus.NOT_SENSE:
        raise HTTPException(status_code=400, detail="This is not a SENSE rule")


# First match wins. Bounds failure cardinality at one series per class where
# the raw reason string would be unbounded.
FAILURE_REASON_CLASSES = (
    ("max_retries", ("reached max sense retries",)),
    ("no_vlan_range", ("no vlan range",)),
    ("no_subnet", ("allocation failed", "subnet")),
    ("missing_site", ("missing source or destination site",)),
    ("same_physical_site", ("both resolve to physical site",)),
    ("circuit_failed", ("circuit reached", "sense circuit")),
    ("staging_failed", ("staging failed",)),
    ("provisioning_failed", ("provisioning failed",)),
)


def classify_failure_reason(reason) -> str:
    if not reason:
        return ""
    text = str(reason).lower()
    for name, needles in FAILURE_REASON_CLASSES:
        if any(needle in text for needle in needles):
            return name
    return "other"


def _fts_throughput_mbps(req):
    """The rate the rule's files were delivered at, from Rucio, or None."""
    return (req.fts_summary or {}).get("throughput_mbps")


def _utilization(req):
    """
    How much of its allocated bandwidth the circuit is actually carrying, graded.

    Read from the circuit's own counters only. FTS's delivery rate covers finished
    files over their whole span, so dividing it by the allocation would compare
    two different things.

    A tuning signal for the optimizer, not a fault: a transfer running well under
    its allocation is worth seeing, but it never feeds the health verdict.
    """
    if req.prometheus_throughput is None or not req.allocated_bandwidth_mbps:
        return None

    ratio = req.prometheus_throughput / req.allocated_bandwidth_mbps
    excellent = config_get_float("monit", "utilization_excellent", default=0.9)
    ok = config_get_float("monit", "utilization_ok", default=0.8)

    if ratio >= excellent:
        label, css = "EXCELLENT", "status-good"
    elif ratio >= ok:
        label, css = "OK", "status-warn"
    else:
        label, css = "LOW", "status-bad"
    return {"percent": round(100 * ratio, 1), "label": label, "css": css}


def _prometheus_escape_label(value) -> str:
    return str(value).replace("\\", "\\\\").replace("\n", "\\n").replace('"', '\\"')


def _epoch_seconds(when):
    """A model timestamp as unix seconds, or None if it never happened.

    The columns are naive UTC (models.base.utcnow strips the tzinfo), so they
    have to be told they are UTC before being asked for an epoch -- otherwise
    .timestamp() reads them as local time and every stamp lands hours out.
    """
    if when is None:
        return None
    if when.tzinfo is None:
        when = when.replace(tzinfo=timezone.utc)
    return round(when.timestamp(), 3)


def _emit_gauge(lines: list[str], name: str, value, labels: dict | None = None):
    if value is None:
        return
    if labels:
        label_blob = ",".join(
            f'{k}="{_prometheus_escape_label(v)}"' for k, v in labels.items()
        )
        lines.append(f"{name}{{{label_blob}}} {value}")
    else:
        lines.append(f"{name} {value}")


TERMINAL_WINDOW_HOURS = 6
MAX_EXPORTED_REQUESTS = 5000


def _render_metrics(reqs) -> str:
    lines: list[str] = []

    lines.append("# HELP dmm_requests_total Number of requests exported: all non-terminal, "
                 f"plus terminal ones updated within {TERMINAL_WINDOW_HOURS}h")
    lines.append("# TYPE dmm_requests_total gauge")
    lines.append(f"dmm_requests_total {len(reqs)}")

    status_counts: dict[str, int] = {}
    for req in reqs:
        status_key = str(req.transfer_status or "UNKNOWN")
        status_counts[status_key] = status_counts.get(status_key, 0) + 1

    lines.append("# HELP dmm_requests_by_status Number of requests by transfer status")
    lines.append("# TYPE dmm_requests_by_status gauge")
    for status_key, count in sorted(status_counts.items()):
        _emit_gauge(lines, "dmm_requests_by_status", count, {"status": status_key})

    lines.append("# HELP dmm_request_info Request state marker (always 1) with core identifying labels, including the SENSE instance uuid and a bounded failure class")
    lines.append("# TYPE dmm_request_info gauge")
    lines.append("# HELP dmm_request_sense_retries Number of SENSE retries for request")
    lines.append("# TYPE dmm_request_sense_retries gauge")
    lines.append("# HELP dmm_request_allocated_bandwidth_mbps Allocated bandwidth in Mbps")
    lines.append("# TYPE dmm_request_allocated_bandwidth_mbps gauge")
    lines.append("# HELP dmm_request_available_bandwidth_mbps Available bandwidth in Mbps")
    lines.append("# TYPE dmm_request_available_bandwidth_mbps gauge")
    lines.append("# HELP dmm_request_previous_bandwidth_mbps Previous bandwidth in Mbps")
    lines.append("# TYPE dmm_request_previous_bandwidth_mbps gauge")
    lines.append("# HELP dmm_request_fts_streams_current Current FTS streams")
    lines.append("# TYPE dmm_request_fts_streams_current gauge")
    lines.append("# HELP dmm_request_fts_streams_desired Desired FTS streams")
    lines.append("# TYPE dmm_request_fts_streams_desired gauge")
    lines.append("# HELP dmm_request_prometheus_throughput_mbps Measured throughput in Mbps")
    lines.append("# TYPE dmm_request_prometheus_throughput_mbps gauge")
    lines.append("# HELP dmm_request_prometheus_throughput_gbps DEPRECATED alias of "
                 "dmm_request_prometheus_throughput_mbps, in Gbps. Kept so existing "
                 "dashboards keep resolving; scheduled for removal")
    lines.append("# TYPE dmm_request_prometheus_throughput_gbps gauge")
    lines.append("# HELP dmm_request_prometheus_bytes Measured bytes from prometheus polling")
    lines.append("# TYPE dmm_request_prometheus_bytes gauge")
    lines.append("# HELP dmm_request_health Health status (1=healthy, 0=unhealthy, absent=unknown); "
                 "source is circuit (switch counters) or fts (FTS progress, where counters are unavailable)")
    lines.append("# TYPE dmm_request_health gauge")
    lines.append("# HELP dmm_request_fts_throughput_mbps Rate the rule's files were delivered at since DMM began watching it, in Mbps")
    lines.append("# TYPE dmm_request_fts_throughput_mbps gauge")
    lines.append("# HELP dmm_request_fts_bytes_done Bytes in the rule's finished FTS files")
    lines.append("# TYPE dmm_request_fts_bytes_done gauge")
    lines.append("# HELP dmm_request_fts_bytes Bytes in all of the rule's FTS files")
    lines.append("# TYPE dmm_request_fts_bytes gauge")
    lines.append("# HELP dmm_request_fts_jobs FTS jobs Rucio has listed for the rule")
    lines.append("# TYPE dmm_request_fts_jobs gauge")
    lines.append("# HELP dmm_request_fts_files The rule's files by state, from its Rucio locks")
    lines.append("# TYPE dmm_request_fts_files gauge")
    lines.append("# HELP dmm_request_utilization_ratio Measured circuit throughput as a fraction of allocated bandwidth")
    lines.append("# TYPE dmm_request_utilization_ratio gauge")
    lines.append("# HELP dmm_request_priority Rucio rule priority as submitted")
    lines.append("# TYPE dmm_request_priority gauge")
    lines.append("# HELP dmm_request_modified_priority Rule priority after operator override, absent when never overridden")
    lines.append("# TYPE dmm_request_modified_priority gauge")
    lines.append("# HELP dmm_request_sense_escalated SENSE recovery gave up and needs an admin "
                 "(always 1, read the stage, reason and action labels)")
    lines.append("# TYPE dmm_request_sense_escalated gauge")
    lines.append("# HELP dmm_request_timestamp_seconds When each of a request's "
                 "lifecycle events happened, unix seconds, one series per event; "
                 "a series is absent until its event has happened")
    lines.append("# TYPE dmm_request_timestamp_seconds gauge")

    for req in reqs:
        labels = {
            "rule_id": req.rule_id,
            "transfer_status": str(req.transfer_status or "UNKNOWN"),
            "sense_circuit_status": str(req.sense_circuit_status or "UNKNOWN"),
            "src_site": req.src_site.name if req.src_site else "UNKNOWN",
            "dst_site": req.dst_site.name if req.dst_site else "UNKNOWN",
        }

        # Rucio's own site names go on the info metric only, to keep the label
        # sets of the numeric gauges unchanged.
        info_labels = dict(labels)
        info_labels["src_rse"] = req.src_logical_site or labels["src_site"]
        info_labels["dst_rse"] = req.dst_logical_site or labels["dst_site"]
        # The join key for rule_id -> SENSE instance -> rtmon dashboard. Safe
        # as a label: one bounded value per rule, on a series already keyed by
        # rule_id, so it adds no cardinality.
        info_labels["sense_uuid"] = req.sense_uuid or ""
        # A bounded class, not the raw string. The reason is free text that
        # embeds site names, subnets and SENSE error blobs, so as a label it is
        # unbounded cardinality. The full string is on /details and
        # /api/requests/{rule_id}.
        info_labels["failure_class"] = classify_failure_reason(req.failure_reason)
        _emit_gauge(lines, "dmm_request_info", 1, info_labels)
        _emit_gauge(lines, "dmm_request_sense_retries", req.sense_retries if req.sense_retries is not None else 0, labels)
        _emit_gauge(lines, "dmm_request_allocated_bandwidth_mbps", req.allocated_bandwidth_mbps, labels)
        _emit_gauge(lines, "dmm_request_available_bandwidth_mbps", req.available_bandwidth_mbps, labels)
        _emit_gauge(lines, "dmm_request_previous_bandwidth_mbps", req.previous_bandwidth_mbps, labels)
        _emit_gauge(lines, "dmm_request_fts_streams_current", req.fts_streams_current, labels)
        _emit_gauge(lines, "dmm_request_fts_streams_desired", req.fts_streams_desired, labels)
        # MonitDaemon._calculate_throughput_mbps returns Mbps; the old name
        # said gbps and was wrong by 1000x.
        _emit_gauge(lines, "dmm_request_prometheus_throughput_mbps", req.prometheus_throughput, labels)
        # Deprecated alias. It carries the converted value rather than the
        # original one, because the original was the 1000x bug: a panel titled
        # Gbps was reading a Mbps number. Emitting it wrong a second time to
        # preserve wrong dashboards is not worth it, and nothing alerts on it.
        _emit_gauge(
            lines,
            "dmm_request_prometheus_throughput_gbps",
            None if req.prometheus_throughput is None else req.prometheus_throughput / 1000,
            labels,
        )
        _emit_gauge(lines, "dmm_request_prometheus_bytes", req.prometheus_bytes, labels)
        # A request with no verdict yet emits no sample at all - "unknown" is the
        # absence of the series, not a third value.
        if str(req.health) in ("0", "1"):
            _emit_gauge(lines, "dmm_request_health", int(req.health),
                        {**labels, "source": req.health_source or "circuit"})
        # A rule Rucio has told DMM nothing about emits none of these, rather
        # than zeros that read as a stalled transfer.
        summary = req.fts_summary or {}
        throughput = _fts_throughput_mbps(req)
        _emit_gauge(lines, "dmm_request_fts_throughput_mbps", throughput, labels)
        if summary.get("files"):
            _emit_gauge(lines, "dmm_request_fts_jobs", summary.get("jobs"), labels)
            _emit_gauge(lines, "dmm_request_fts_bytes_done", summary.get("bytes_done"), labels)
            _emit_gauge(lines, "dmm_request_fts_bytes", summary.get("bytes"), labels)
            for state, count in sorted((summary.get("files") or {}).items()):
                _emit_gauge(lines, "dmm_request_fts_files", count, {**labels, "state": state})
        # _emit_gauge skips None, so modified_priority is simply absent for a
        # rule the operator never overrode, rather than reported as 0.
        _emit_gauge(lines, "dmm_request_priority", req.priority, labels)
        _emit_gauge(lines, "dmm_request_modified_priority", req.modified_priority, labels)

        if req.prometheus_throughput is not None and req.allocated_bandwidth_mbps:
            _emit_gauge(
                lines,
                "dmm_request_utilization_ratio",
                round(req.prometheus_throughput / req.allocated_bandwidth_mbps, 4),
                labels,
            )

        if req.sense_escalation:
            stage, _, reason = req.sense_escalation.partition(":")
            _emit_gauge(lines, "dmm_request_sense_escalated", 1, {
                **labels,
                "sense_uuid": req.sense_uuid or "",
                "stage": stage,
                "reason": reason,
                "action": RECOMMENDATIONS.get(reason, RECOMMENDATIONS["retries_exhausted"]),
            })

        # The five timestamps /api/requests already returns, on /metrics too.
        # Without these, anything reading this endpoint can tell *what state* a
        # rule is in but never *when* anything happened: no submission date, no
        # ordering, and no way to place a rule in a time range. A reader on the
        # public endpoint had to infer progress from status alone, which marked
        # delivered transfers as still in flight.
        #
        # One series per event rather than one metric each: the set of events
        # is a property of the data, and `event` is a bounded label (five
        # values), so this costs five series per rule and no new metric names
        # when a sixth event is added. _emit_gauge skips None, so a series is
        # absent until the event happens -- which is the distinction a zero
        # would destroy.
        for event, when in (
            ("created", req.created_at),
            ("sense_provisioned", req.sense_provisioned_at),
            ("rucio_finished", req.rucio_finished_at),
            ("failed", req.failed_at),
            ("updated", req.updated_at),
        ):
            _emit_gauge(lines, "dmm_request_timestamp_seconds",
                        _epoch_seconds(when), {**labels, "event": event})

    return "\n".join(lines) + "\n"


def _collect_metrics() -> str:
    with get_session() as session:
        reqs = DBRequest.get_for_metrics(
            session=session,
            terminal_window_hours=TERMINAL_WINDOW_HOURS,
            limit=MAX_EXPORTED_REQUESTS,
        )
        return _render_metrics(reqs)


@api.get("/metrics", response_class=PlainTextResponse)
async def metrics():
    """Prometheus exposition.

    The query and render run in a worker thread: SQLAlchemy here is
    synchronous, so doing it inline would block the event loop -- and every
    other request -- for the whole scan.
    """
    payload = await run_in_threadpool(_collect_metrics)
    return PlainTextResponse(payload, media_type="text/plain; version=0.0.4; charset=utf-8")

# Rucio asks for every SENSE rule in a submission batch at once. Bounded so a
# malformed caller cannot ask for the whole table; Rucio's own batches are far
# smaller than this.
MAX_BULK_RULE_IDS = 1000

# No circuit any more, and the endpoints are released: they may already be another rule's.
_NOT_ROUTED = {RequestStatus.FAILED, RequestStatus.REJECTED, RequestStatus.CANCELED, RequestStatus.DELETED}


def _allocation_of(req):
    """The four fields Rucio needs to reroute a transfer, or None.

    Rucio's SenseFTS3Transfertool requires `source`, `destination`, `src_rse`
    and `dst_rse` to all be strings and skips the rule otherwise, so a partial
    allocation is worth nothing to it and is reported as no allocation at all.

    The RSE names are the site names as Rucio sent them -- the logical site,
    falling back to the physical one for requests created before multi-logical
    -site support. Rucio compares them against `transfer.src.rse.name`, so
    returning the physical site for a logical-site rule would make it refuse
    to reroute. Same rule the `src_rse` metrics label follows.
    """
    if not (req.src_endpoint and req.dst_endpoint):
        return None
    if req.transfer_status in _NOT_ROUTED:
        return None
    source = req.src_endpoint.hostname
    destination = req.dst_endpoint.hostname
    src_rse = req.src_logical_site or (req.src_site.name if req.src_site else None)
    dst_rse = req.dst_logical_site or (req.dst_site.name if req.dst_site else None)
    if not (source and destination and src_rse and dst_rse):
        return None
    return {"source": source, "destination": destination,
            "src_rse": src_rse, "dst_rse": dst_rse}


def _collect_allocations(ids):
    """Read the allocations of several rules in one query.

    Its own session, opened here rather than injected by `@databased`, for the
    same reason `/metrics` does it: this runs in a worker thread, and a session
    is not something to hand across one. It also skips the `commit()` that
    decorator issues after every handler, which a read has no use for.
    """
    with get_session() as session:
        reqs = DBRequest.get_by_ids(ids, session=session)
        out = {}
        for req in reqs:
            allocation = _allocation_of(req)
            if allocation:
                out[req.rule_id] = allocation
        return out


@api.get("/query")
async def handle_client_bulk(rule_id: list[str] = Query(default=[])):
    """Allocations for several rules at once: `{rule_id: {...}}`.

    This is the route Rucio's SENSE transfertool actually calls --
    `GET /query?rule_id=<id>&rule_id=<id>...` -- and until it existed every
    SENSE transfer was silently submitted over the ordinary storage door while
    DMM went on provisioning circuits nobody used.

    Two properties matter more than they look:

    **It always answers 200.** On any error -- including a 404 -- the
    transfertool sets an internal `dmm_unavailable` flag and submits the rest
    of its cycle without SENSE routing, logging one warning into a daemon log.
    So a rule DMM has never heard of is an absent key, never a 404; the
    transfertool reads that as "no allocation yet" and submits that one rule
    unrouted, which is correct.

    **It never sleeps.** The per-rule route below waits for an allocation to
    appear, which suits a caller asking about one rule. Doing that here would
    block Rucio's submitter for minutes on the slowest rule in the batch. This
    reports what is allocated now.
    """
    ids = [r for r in dict.fromkeys(rule_id) if r][:MAX_BULK_RULE_IDS]
    if not ids:
        return JSONResponse(content={})

    try:
        # SQLAlchemy here is synchronous, and this sits on the submitter's
        # critical path: doing it inline would block the event loop, and every
        # other request, for the whole scan.
        out = await run_in_threadpool(_collect_allocations, ids)
    except Exception as e:
        logging.error(f"Error serving bulk query for {len(ids)} rule(s): {e}",
                      exc_info=True)
        raise HTTPException(status_code=500, detail="Internal server error")

    logging.info(f"Bulk query: {len(out)}/{len(ids)} rule(s) allocated")
    return JSONResponse(content=out)


@api.get("/query/{rule_id}")
@databased
async def handle_client(rule_id: str, session=None):
    logging.info(f"Received request for rule_id: {rule_id}")
    max_retries = config_get_int("rucio", "max_retries", default=2)

    retry_count = 0
    
    while retry_count < max_retries:
        try:
            req = DBRequest.get_by_id(rule_id, session=session, use_lock=False)
            if req:
                if req.src_endpoint and req.dst_endpoint:
                    result = {"source": req.src_endpoint.hostname, "destination": req.dst_endpoint.hostname}
                    return JSONResponse(content=result)
                else:
                    retry_count += 1
                    if retry_count < max_retries:
                        logging.info(f"Request {rule_id} not yet allocated, retrying in 15 seconds (attempt {retry_count}/{max_retries})")
                        await asyncio.sleep(15)
                    else:
                        raise HTTPException(status_code=404, detail="Request not yet allocated after retries")
            else:
                raise HTTPException(status_code=404, detail="Request not found")
        except HTTPException:
            raise
        except Exception as e:
            logging.error(f"Error processing client request: {str(e)}", exc_info=True)
            raise HTTPException(status_code=500, detail="Internal server error")
    
    raise HTTPException(status_code=404, detail="Request not yet allocated")

# response_class on the three template handlers below is not cosmetic: without
# it FastAPI documents them as application/json, which is what the generated
# OpenAPI spec advertised while the handlers returned HTML.
INDEX_GROUPS = {
    "active": [RequestStatus.PROVISIONED],
    "finished": [RequestStatus.FINISHED, RequestStatus.CANCELED, RequestStatus.DELETED],
    "failed": [RequestStatus.FAILED, RequestStatus.REJECTED],
}
# Counted under Total only; every status not named anywhere is "progress".
_UNGROUPED = [RequestStatus.NOT_SENSE]
_INDEX_FILTERS = ("all", "active", "progress", "finished", "failed")
PER_PAGE_CHOICES = (50, 100, 250, 500)
DEFAULT_PER_PAGE = 100


def _group_of(status):
    if status in _UNGROUPED:
        return None
    for group, statuses in INDEX_GROUPS.items():
        if status in statuses:
            return group
    return "progress"


def _group_filter(group):
    if group == "progress":
        named = [s for statuses in INDEX_GROUPS.values() for s in statuses] + _UNGROUPED
        return [or_(DBRequest.transfer_status.is_(None), DBRequest.transfer_status.notin_(named))]
    if group in INDEX_GROUPS:
        return [DBRequest.transfer_status.in_(INDEX_GROUPS[group])]
    return []


def _status_counts(session):
    counts = dict.fromkeys(_INDEX_FILTERS, 0)
    for status, n in DBRequest.count_by_status(session=session).items():
        counts["all"] += n
        group = _group_of(status)
        if group:
            counts[group] += n
    return counts


def _index_where(group, term):
    where = _group_filter(group)
    if term:
        where.append(DBRequest.search_filter(term))
    return where


_INDEX_ORDER = (DBRequest.created_at.desc(), DBRequest.rule_id)


def _index_url(path="/", group="all", q="", page=1, per_page=DEFAULT_PER_PAGE):
    params = {}
    if group != "all":
        params["filter"] = group
    if q:
        params["q"] = q
    if page != 1:
        params["page"] = page
    if per_page != DEFAULT_PER_PAGE:
        params["per_page"] = per_page
    return path + ("?" + urlencode(params) if params else "")


@api.get("/", response_class=HTMLResponse)
@databased
def get_dmm_status(
    request: Request,
    group: str = Query("all", alias="filter"),
    q: str = Query(""),
    page: int = Query(1, ge=1),
    per_page: int = Query(DEFAULT_PER_PAGE, ge=1, le=max(PER_PAGE_CHOICES)),
    session=None,
):
    try:
        group = group if group in _INDEX_FILTERS else "all"
        term = q.strip()
        counts = _status_counts(session)
        where = _index_where(group, term)
        total = DBRequest.count(session=session, where=where) if term else counts[group]
        pages = max(1, math.ceil(total / per_page))
        page = min(page, pages)
        reqs = DBRequest.list_page(
            session=session, where=where, order_by=_INDEX_ORDER,
            limit=per_page, offset=(page - 1) * per_page,
            defer_also=("fts_summary", "failure_reason"),
        )
        state = {"group": group, "q": term, "page": page, "per_page": per_page}
        return templates.TemplateResponse(request, "index.html", {
            "data": reqs,
            "counts": counts,
            "total": total,
            "pages": pages,
            "first": (page - 1) * per_page + 1 if reqs else 0,
            "last": (page - 1) * per_page + len(reqs),
            "per_page_choices": sorted({*PER_PAGE_CHOICES, per_page}),
            "default_per_page": DEFAULT_PER_PAGE,
            "csv_url": _index_url("/requests.csv", group, term),
            "url": lambda path="/", **changes: _index_url(path, **{**state, **changes}),
            **state,
        })
    except Exception as e:
        logging.error(e, exc_info=True)
        raise HTTPException(status_code=500, detail="Internal server error")


_CSV_COLUMNS = (
    "Rule ID", "Added (UTC)", "DMM Status", "SENSE Status",
    "Source RSE", "Source IPv6 Range", "Source Hostname",
    "Destination RSE", "Destination IPv6 Range", "Destination Hostname",
    "Priority", "Size (GB)", "Allocated Bandwidth (Gbps)",
)


def _csv_row(req):
    def endpoint(ep, field):
        return getattr(ep, field) if ep else ""

    def num(value, scale):
        return "" if value is None else round(value / scale, 2)

    return (
        req.rule_id, _iso(req.created_at) or "",
        req.transfer_status or "UNKNOWN", req.sense_circuit_status or "",
        req.src_site_ or "", endpoint(req.src_endpoint, "ip_range"), endpoint(req.src_endpoint, "hostname"),
        req.dst_site_ or "", endpoint(req.dst_endpoint, "ip_range"), endpoint(req.dst_endpoint, "hostname"),
        "" if req.priority is None else req.priority,
        num(req.rule_size, 1024 ** 3), num(req.allocated_bandwidth_mbps, 1000),
    )


@api.get("/requests.csv", response_class=PlainTextResponse)
@databased
def export_requests_csv(group: str = Query("all", alias="filter"), q: str = Query(""), session=None):
    """Every rule matching the home page's filter and search, not just one page of them."""
    group = group if group in _INDEX_FILTERS else "all"
    reqs = DBRequest.list_page(
        session=session, where=_index_where(group, q.strip()), order_by=_INDEX_ORDER,
        defer_also=("fts_summary", "failure_reason"),
    )
    out = io.StringIO()
    writer = csv.writer(out)
    writer.writerow(_CSV_COLUMNS)
    writer.writerows(_csv_row(r) for r in reqs)
    filename = "dmm-requests-" + datetime.now(timezone.utc).strftime("%Y-%m-%d-%H-%M-%S") + ".csv"
    return PlainTextResponse(out.getvalue(), media_type="text/csv",
                             headers={"Content-Disposition": f'attachment; filename="{filename}"'})

@api.get("/sites", response_class=HTMLResponse)
@databased
def get_sites(request: Request, session=None):
    try:
        sites = Site.get_all(session=session)
        return templates.TemplateResponse(
            request, "sites.html", {"data": sites, "token_only": _token_only()}
        )
    except Exception as e:
        logging.error(e, exc_info=True)
        raise HTTPException(status_code=500, detail="Internal server error")

@api.get("/details/{rule_id}", response_class=HTMLResponse)
@databased
def open_rule_details(request: Request, rule_id: str, session=None):
    try:
        req = DBRequest.get_by_id(rule_id, session=session, use_lock=False)
        return templates.TemplateResponse(
            request,
            "details.html",
            {
                "data": req,
                "token_only": _token_only(),
                "utilization": _utilization(req) if req else None,
                "fts_enabled": stream_adjustment_enabled(),
            },
        )
    except Exception as e:
        logging.error(e, exc_info=True)
        raise HTTPException(status_code=500, detail="Internal server error")


# ---------------------------------------------------------------------------
# JSON API
#
# The HTML endpoints above stay exactly as they are. These expose the same
# objects to machines: the templates already receive every field, they were
# just never reachable except by parsing the rendered page.
# ---------------------------------------------------------------------------

@api.get("/api/requests")
@databased
async def api_list_requests(
    status: Optional[str] = Query(None, description="Filter by transfer status, exact match"),
    site: Optional[str] = Query(None, description="Filter by source or destination site"),
    sense_uuid: Optional[str] = Query(None, description="Filter by SENSE instance uuid"),
    limit: int = Query(500, ge=1, le=5000),
    offset: int = Query(0, ge=0),
    session=None,
):
    try:
        where = []
        if status:
            where.append(DBRequest.transfer_status == status)
        if site:
            where.append(or_(
                DBRequest.src_site_ == site, DBRequest.dst_site_ == site,
                DBRequest.src_logical_site == site, DBRequest.dst_logical_site == site,
            ))
        if sense_uuid:
            where.append(DBRequest.sense_uuid == sense_uuid)

        total = DBRequest.count(session=session, where=where)
        # Stable order, so offset/limit paging cannot skip or repeat a row.
        page = DBRequest.list_page(
            session=session, where=where, order_by=(DBRequest.rule_id,), limit=limit, offset=offset,
        )

        return JSONResponse(content={
            "total": total,
            "count": len(page),
            "offset": offset,
            "limit": limit,
            "requests": [request_to_dict(r, detail=False) for r in page],
        })
    except Exception as e:
        logging.error(e, exc_info=True)
        raise HTTPException(status_code=500, detail="Internal server error")


@api.get("/api/requests/{rule_id}")
@databased
async def api_get_request(rule_id: str, session=None):
    try:
        req = DBRequest.get_by_id(rule_id, session=session, use_lock=False)
    except Exception as e:
        logging.error(e, exc_info=True)
        raise HTTPException(status_code=500, detail="Internal server error")
    if req is None:
        raise HTTPException(status_code=404, detail=f"Request '{rule_id}' not found")
    return JSONResponse(content=request_to_dict(req, detail=True))


@databased
def _tracked_fts_jobs(rule_id, session=None):
    """(job id, host) pairs the FTS monitor noted for a rule, or None if there is no such request."""
    req = DBRequest.get_by_id(rule_id, session=session, use_lock=False)
    if req is None:
        return None
    tracked = req.fts_jobs if isinstance(req.fts_jobs, dict) else {}
    return req.fts_jobs is not None, [
        (job_id, job.get("host") if isinstance(job, dict) else None) for job_id, job in tracked.items()
    ]


def _require_fts_query():
    if not fts_query_configured():
        raise HTTPException(status_code=503, detail="FTS queries are not configured: set [fts] fts_host, cert and key")


# FTS errors that mean "could not ask", as opposed to "asked, and this job is not there".
_FTS_UNAVAILABLE = {"unreachable": 502, "timeout": 504, "auth": 502, "bad_response": 502, "too_large": 502}


@api.get("/api/requests/{rule_id}/fts-jobs")
async def api_request_fts_jobs(
    rule_id: str,
    limit: int = Query(10, ge=1, le=50, description="Jobs queried from FTS per call"),
    offset: int = Query(0, ge=0),
):
    """FTS jobs DMM tracks for a rule, each read live from FTS. Paged in the order DMM found them."""
    _require_fts_query()
    try:
        tracked = await run_in_threadpool(_tracked_fts_jobs, rule_id)
    except Exception as e:
        logging.error(e, exc_info=True)
        raise HTTPException(status_code=500, detail="Internal server error")
    if tracked is None:
        raise HTTPException(status_code=404, detail=f"Request '{rule_id}' not found")
    monitored, jobs = tracked
    try:
        results = await run_in_threadpool(fts_jobs.query_jobs, jobs[offset:offset + limit])
    except Exception as e:
        logging.error(e, exc_info=True)
        raise HTTPException(status_code=500, detail="Internal server error")
    if results and all(r["status"] == "error" and r["error"]["code"] in _FTS_UNAVAILABLE for r in results):
        error = results[0]["error"]
        raise HTTPException(status_code=_FTS_UNAVAILABLE[error["code"]], detail=error["message"])
    return JSONResponse(content={
        "rule_id": rule_id,
        # False until the FTS monitor has looked at the rule: then the empty list means "not known", not "none".
        "monitored": monitored,
        "total": len(jobs),
        "count": len(results),
        "offset": offset,
        "limit": limit,
        "jobs": results,
    })


@api.get("/api/fts/jobs/{job_id}")
async def api_get_fts_job(
    job_id: str,
    files: bool = Query(False, description="Include a page of the job's files"),
    file_state: Optional[str] = Query(None, description="Only list files in this FTS file state"),
    file_limit: int = Query(100, ge=1, le=1000),
    file_offset: int = Query(0, ge=0),
):
    """One job on DMM's configured FTS server, read live. The counts cover all files; the list is paged."""
    if not fts_jobs.JOB_ID_RE.match(job_id):
        raise HTTPException(status_code=400, detail="Invalid FTS job id")
    _require_fts_query()
    try:
        out = await run_in_threadpool(fts_jobs.job_detail, job_id, files, file_state, file_limit, file_offset)
    except FTSQueryError as e:
        raise HTTPException(status_code=404 if e.code == "not_found" else _FTS_UNAVAILABLE.get(e.code, 502), detail=e.message)
    except Exception as e:
        logging.error(e, exc_info=True)
        raise HTTPException(status_code=500, detail="Internal server error")
    return JSONResponse(content=out)


@api.get("/api/sites")
@databased
async def api_list_sites(session=None):
    try:
        sites = Site.get_all(session=session)
        return JSONResponse(content={
            "count": len(sites),
            "sites": [site_to_dict(s, detail=True) for s in sites],
        })
    except Exception as e:
        logging.error(e, exc_info=True)
        raise HTTPException(status_code=500, detail="Internal server error")


@api.get("/api/mesh")
@databased
async def api_list_mesh(session=None):
    try:
        links = Mesh.get_all(session=session)
        return JSONResponse(content={
            "count": len(links),
            "links": [mesh_to_dict(link) for link in links],
        })
    except Exception as e:
        logging.error(e, exc_info=True)
        raise HTTPException(status_code=500, detail="Internal server error")

_TERMINAL_STATUSES = [
    RequestStatus.FINISHED, RequestStatus.CANCELED,
    RequestStatus.DELETED, RequestStatus.FAILED, RequestStatus.REJECTED,
]

_SENSE_STATE_RESET = {
    "sense_uuid": None,
    "sense_src_uri": None,
    "sense_dst_uri": None,
    "src_vlan": None,
    "dst_vlan": None,
    "path_ports": None,
    "sense_circuit_status": None,
    "sense_affiliated": False,
    "sense_provisioned_at": None,
    "sense_retries": 0,
    "fts_delete_retries": 0,
    "allocated_bandwidth_mbps": None,
    "available_bandwidth_mbps": None,
    "pair_available_mbps": None,
    "pair_available_at": None,
    "previous_bandwidth_mbps": None,
}


def _cleanup_sense_instance(req):
    """Best-effort cancel + delete of a request's old SENSE instance."""
    if not req.sense_uuid:
        return
    try:
        cancel_link(req.sense_uuid, req.sense_circuit_status)
    except Exception as e:
        logging.error(f"Failed to cancel SENSE instance {req.sense_uuid} for {req.rule_id}: {e}")
    try:
        delete_instance(req.sense_uuid)
    except Exception as e:
        logging.error(f"Failed to delete SENSE instance {req.sense_uuid} for {req.rule_id}: {e}")


def _reject_if_circuit_shared(req, session):
    if not req.sense_uuid:
        return
    live_reqs = DBRequest.get_by_status(
        statuses=[
            RequestStatus.STAGED, RequestStatus.DECIDED, RequestStatus.PROVISIONED,
            RequestStatus.STALE, RequestStatus.MODIFIED, RequestStatus.FINISHED,
        ],
        session=session,
        use_lock=False,
    )
    for other in live_reqs:
        if other.rule_id != req.rule_id and other.sense_uuid == req.sense_uuid:
            raise HTTPException(
                status_code=409,
                detail=f"Circuit {req.sense_uuid} is in use by request '{other.rule_id}'",
            )


@api.post("/mark_finished")
@databased
async def mark_finished(request: Request, authorization: Optional[str] = Header(None), session=None):
    _require_token(request, authorization)
    try:
        data = await _parse_json_or_400(request)
        rule_id = _require_rule_id(data)
        req = _get_request_or_404(rule_id, session)
        _validate_sense_request(req)
        if req.transfer_status in _TERMINAL_STATUSES:
            raise HTTPException(status_code=400, detail=f"Request is already in state '{req.transfer_status}'")
        req.set_status(RequestStatus.FINISHED, session=session)
        req.update({"rucio_finished_at": utcnow()}, session=session)
        return "Request marked as finished"
    except HTTPException:
        raise
    except Exception as e:
        logging.error(e)
        raise HTTPException(status_code=500, detail="Failed to mark request as finished")

@api.post("/update_fts_limit")
@databased
async def update_fts_limit(request: Request, authorization: Optional[str] = Header(None), session=None):
    _require_token(request, authorization)
    if not stream_adjustment_enabled():
        raise HTTPException(status_code=409, detail="FTS stream adjustment is disabled ([fts] enabled=false); FTS's optimizer sets the streams")
    try:
        data = await _parse_json_or_400(request)
        rule_id = _require_rule_id(data)
        limit = data.get("limit")
        if limit is None or not isinstance(limit, int) or limit < 0:
            raise HTTPException(status_code=400, detail="Missing or invalid 'limit' (must be non-negative integer)")

        req = _get_request_or_404(rule_id, session)
        _validate_sense_request(req)
        if req.transfer_status not in _TERMINAL_STATUSES:
            req.set_fts_streams(desired=limit, session=session)
            return "FTS limit updated"
        else:
            raise HTTPException(status_code=400, detail=f"Cannot update FTS limit for a {req.transfer_status} request")
    except HTTPException:
        raise
    except Exception as e:
        logging.error(e)
        raise HTTPException(status_code=500, detail="Failed to update FTS limit")

@api.post("/reinitialize_sense")
@databased
async def reinitialize_sense(request: Request, authorization: Optional[str] = Header(None), session=None):
    _require_token(request, authorization)
    try:
        data = await _parse_json_or_400(request)
        rule_id = _require_rule_id(data)
        req = _get_request_or_404(rule_id, session)
        _validate_sense_request(req)
        if not req.src_endpoint or not req.dst_endpoint:
            raise HTTPException(status_code=400, detail="Request has no allocated endpoints; use /reinitialize_request instead")
        _reject_if_circuit_shared(req, session)
        _cleanup_sense_instance(req)
        req.update(dict(_SENSE_STATE_RESET), session=session)
        req.clear_failure_reason(session=session)
        req.set_status(RequestStatus.ALLOCATED, session=session)
        return "Request reinitialized"
    except HTTPException:
        raise
    except Exception as e:
        logging.error(e)
        raise HTTPException(status_code=500, detail="Failed to reinitialize request")

@api.post("/reinitialize_request")
@databased
async def reinitialize_request(request: Request, authorization: Optional[str] = Header(None), session=None):
    _require_token(request, authorization)
    try:
        data = await _parse_json_or_400(request)
        rule_id = _require_rule_id(data)
        req = _get_request_or_404(rule_id, session)
        _validate_sense_request(req)
        _reject_if_circuit_shared(req, session)
        _cleanup_sense_instance(req)
        release_endpoints_and_addresses(req, session)
        req.update({**_SENSE_STATE_RESET, "src_endpoint": None, "dst_endpoint": None}, session=session)
        req.clear_failure_reason(session=session)
        req.set_status(RequestStatus.INIT, session=session)
        return "Request reinitialized"
    except HTTPException:
        raise
    except Exception as e:
        logging.error(e)
        raise HTTPException(status_code=500, detail="Failed to reinitialize request")


@api.post("/refresh_sites")
@databased
async def refresh_sites(request: Request, authorization: Optional[str] = Header(None), session=None):
    _require_token(request, authorization)
    try:
        client = Client()
        refresh_all_sites(client, session)
        return "Sites refreshed"
    except Exception as e:
        logging.error(e)
        raise HTTPException(status_code=500, detail="Failed to refresh sites")
    
# A record's first line, in the format set in dmm/__init__.py:
# "(ThreadName) [10-09-2026 01:01:36 AM] LEVEL: message". Any other line
# continues the record above it, e.g. the traceback under an ERROR.
_LOG_RECORD_START = re.compile(r"^\([^)]*\) \[(?P<time>[^\]]*)\] (?P<level>[A-Z]+): ")
_LOG_LEVELS = {"DEBUG": 10, "INFO": 20, "WARNING": 30, "ERROR": 40, "CRITICAL": 50}


def _log_files_newest_first():
    """The live log, then its rotated chunks; dmm.log.1 is the newest of those."""
    paths = [LOG_FILE] + [f"{LOG_FILE}.{n}" for n in range(1, LOG_BACKUP_COUNT + 1)]
    return [path for path in paths if os.path.exists(path)]


def _log_records(path):
    """One log file's records, oldest first, each a list of its lines."""
    records = []
    with open(path, "r", errors="replace") as handle:
        for line in handle:
            if not records or _LOG_RECORD_START.match(line):
                records.append([line])
            else:
                records[-1].append(line)
    return records


def _tail_log_records(paths, lines, rule_id, min_level):
    """
    The newest records matching the filters, oldest first, up to `lines` lines.

    Filters whole records rather than lines: a traceback does not mention the
    rule, nor does it carry the level, but it belongs with the line above it.
    Walks back through the rotated chunks and stops once it has enough, so an
    unfiltered tail reads only the live file. A record is never split, so the
    result can exceed `lines` only when the first record alone does.
    """
    picked, count = [], 0
    for path in paths:
        for record in reversed(_log_records(path)):
            if rule_id and not any(rule_id in line for line in record):
                continue
            if min_level is not None:
                match = _LOG_RECORD_START.match(record[0])
                if not match or _LOG_LEVELS.get(match.group("level"), 0) < min_level:
                    continue
            if count and count + len(record) > lines:
                return picked[::-1]
            picked.append(record)
            count += len(record)
            if count >= lines:
                return picked[::-1]
    return picked[::-1]


def _log_start(paths):
    """The time of the oldest retained record, or None if it cannot be read."""
    with open(paths[-1], "r", errors="replace") as handle:
        for line in handle:
            match = _LOG_RECORD_START.match(line)
            if match:
                return match.group("time")
    return None


@api.get("/logs", response_class=PlainTextResponse)
async def get_logs(
    lines: int = Query(2000, ge=1, le=20000, description="Number of trailing lines"),
    rule_id: Optional[str] = Query(None, description="Only entries mentioning this rule_id"),
    level: Optional[str] = Query(None, description="Only entries at this level or above, e.g. ERROR"),
):
    min_level = None
    if level:
        min_level = _LOG_LEVELS.get(level.upper())
        if min_level is None:
            raise HTTPException(status_code=400, detail=f"Unknown level '{level}'; use one of {', '.join(_LOG_LEVELS)}")

    paths = _log_files_newest_first()
    if not paths:
        raise HTTPException(status_code=404, detail="Log file not found")
    try:
        records = await run_in_threadpool(_tail_log_records, paths, lines, rule_id, min_level)
    except Exception as e:
        logging.error(e)
        raise HTTPException(status_code=500, detail="Failed to read log file")

    if not records:
        wanted = "log entries"
        if rule_id:
            wanted += f" for rule {rule_id}"
        if level:
            wanted += f" at {level.upper()} or above"
        message = f"No {wanted} in {', '.join(paths)}.\n"
        # The log does not outlive the pod, so an empty answer often means only
        # that the rule's activity predates it.
        start = await run_in_threadpool(_log_start, paths)
        if start:
            message += f"The retained log starts at {start}; anything earlier is not here.\n"
        return PlainTextResponse(message)
    return PlainTextResponse("".join(line for record in records for line in record))

@api.get("/health/live")
async def liveness_check():
    """Can this process serve? Nothing more.

    The daemons run in the parent process, so if that dies the container goes
    with it and this stops answering anyway. Checking anything else here would
    restart the pod, and its in-flight circuits, for a transient dependency
    blip.
    """
    return {"status": "alive"}


@api.get("/health")
async def health_check():
    """Readiness: database reachable, sites known, Rucio answering, daemons
    completing cycles.

    Deliberately not @databased. That decorator commits on the way out and
    re-raises, which would turn an unreachable database into a 500 rather than
    the 503 a probe can act on -- an unreachable database is a health answer,
    not a health failure.
    """
    site_count, database_error = None, None
    try:
        with get_session() as session:
            site_count = len(session.exec(select(Site)).all())
    except Exception as e:
        logging.error(f"health check could not reach the database: {e}", exc_info=True)
        database_error = e

    healthy, body = health_report(site_count=site_count, database_error=database_error)
    return JSONResponse(content=body, status_code=200 if healthy else 503)