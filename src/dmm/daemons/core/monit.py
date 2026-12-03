import logging
from datetime import datetime, timezone

from dmm.daemons.base import DaemonBase
from dmm.models.base import utcnow
from dmm.models.request import Request, RequestStatus
from dmm.db.session import databased
from dmm.core.config import config_get_float, config_get_int
from dmm.core.monit import (
    PrometheusUtils, PrometheusNotConfigured,
    circuit_ends, counter_increase, counter_rate_mbps, descr_vlan, on_path,
)
from dmm.core.sense import get_circuit_path

# Values of Request.health. None - the column default - means "not measured", and
# is what the frontend renders as UNKNOWN.
HEALTH_OK = "1"
HEALTH_BAD = "0"

# Values of Request.health_source.
SOURCE_CIRCUIT = "circuit"
SOURCE_FTS = "fts"

# FTS file states nothing more is moved in.
_FTS_DONE_FILE_STATES = {"FINISHED", "FAILED", "CANCELED", "NOT_USED"}

# Statuses whose health is kept up to date. Health on anything else is cleared, so
# a verdict from an earlier PROVISIONED spell doesn't outlive the transfer.
_MONITORED_STATUSES = [RequestStatus.PROVISIONED]

# Slack on every lookback, for Prometheus ingest lag and clock skew against DMM.
_LOOKBACK_MARGIN_SECONDS = 120
# SENSE-O circuits are provisioned for at most a day, so nothing older is ours.
_MAX_LOOKBACK_SECONDS = 86400


class _Series:
    """
    One counter since the circuit came up: a running total of what it carried,
    plus the samples inside the rate window.
    """

    def __init__(self):
        self.total = 0.0
        self.samples = []

    def add(self, samples, window_seconds):
        for sample in samples:
            if self.samples:
                self.total += counter_increase([self.samples[-1], sample])
            self.samples.append(sample)
        if not self.samples:
            return
        cutoff = self.samples[-1][0] - window_seconds
        # Keep at least two, so a sparsely scraped counter still gives a rate.
        while len(self.samples) > 2 and self.samples[0][0] < cutoff:
            self.samples.pop(0)


class MonitDaemon(DaemonBase):
    """
    Reads the switch counters for each provisioned circuit's VLAN and turns them
    into a throughput figure and a health verdict.

    Health means one thing only: is traffic actually flowing on this circuit.
    Inside the post-provisioning grace period it is left unknown rather than
    reported as unhealthy.

    The counters are read on every switch the circuit crosses: SENSE-O's path
    manifest (the one RTMon builds its dashboards from) names each one and the VLAN
    it carries there, and the busiest counter among them is the circuit's
    throughput. Until a manifest has been read - or when SENSE-O won't give one -
    only the two end sites are read, on the VLANs the provision response reported.

    Not every switch exports counters, and not every VLAN counter counts the
    traffic a switch bridges through; a circuit with no hop that does can't be
    measured at all. Then, and whenever else the counters give nothing to go on
    - Prometheus refusing or not configured, no VLAN known - health falls
    back to the rule's FTS jobs: data is moving if delivered bytes keep growing.
    That is a weaker statement about the circuit, so health_source says which one
    a verdict came from, and an FTS view that is stale or empty stays unknown.

    Rates come from the timestamps SiteRM put on its samples, not from when this
    daemon polls, so neither side's schedule skews them. A poll that finds nothing
    newer than the last one leaves everything as it was.
    """

    def __init__(self, frequency, **kwargs):
        super().__init__(frequency, **kwargs)
        try:
            self.prometheus = PrometheusUtils()
        except PrometheusNotConfigured as e:
            logging.warning(f"Throughput monitoring disabled: {e}")
            self.prometheus = None

        self.grace_seconds = config_get_int("monit", "health_grace_seconds", default=300, constraint="nonneg")
        # Below this, nothing is moving on the circuit and that is a real fault.
        self.min_throughput_mbps = config_get_float("monit", "health_min_throughput_mbps", default=1.0, constraint="nonneg")
        # Fraction of the allocated bandwidth below which a circuit also counts as
        # unhealthy. Off by default: a transfer that doesn't saturate its circuit is
        # a tuning signal, not a fault, and scoring it as one marked essentially
        # every request unhealthy. Set to e.g. 0.8 to opt back in.
        self.min_utilization = config_get_float("monit", "health_min_utilization", default=0.0, constraint="nonneg")
        self.strikes_before_unhealthy = config_get_int("monit", "health_strikes", default=2, constraint="pos")
        # Throughput is averaged over this much of the latest counter history rather
        # than taken from two consecutive samples - one SNMP interval swings wildly
        # with FTS queue depth and scrape jitter, which is noise a health verdict
        # should not react to.
        self.window_seconds = config_get_int("monit", "throughput_window_seconds", default=300, constraint="pos")
        # FTS fallback: pending files with no bytes delivered for this long is a
        # stall. Files of several GB over shared streams take minutes each, so this
        # is far longer than the circuit's own check.
        self.fts_stall_seconds = config_get_int("monit", "health_fts_stall_seconds", default=1800, constraint="pos")
        # An FTS summary older than this, or one FTS didn't fully answer, is not
        # judged - an FTS or monitor outage must not read as stalled transfers.
        self.fts_max_age_seconds = config_get_int("monit", "health_fts_max_age_seconds", default=600, constraint="pos")
        # How long to wait before asking SENSE-O again for a circuit path it
        # couldn't give.
        self.path_retry_seconds = config_get_int("monit", "circuit_path_retry_seconds", default=600, constraint="nonneg")

        # rule_id -> {(sitename, hostname, ifDescr, Key): _Series}
        self._series = {}
        # rule_id -> when SENSE-O was last asked for the circuit's path without
        # giving one
        self._path_tried = {}
        # rule_id -> timestamp of the newest sample health was last judged on
        self._judged = {}
        # rule_id -> consecutive bad samples, so a single blip doesn't flip the badge
        self._strikes = {}

    def process(self, **kwargs):
        self.run_once(**kwargs)

    @databased
    def run_once(self, session=None):
        reqs = Request.get_by_status(statuses=_MONITORED_STATUSES, session=session)
        self._forget_unmonitored(reqs)
        self._clear_stale_health(session)

        if self.prometheus is None:
            for req in reqs:
                self._fall_back_to_fts(req, session)
            return

        now = datetime.now(timezone.utc).timestamp()

        for req in reqs:
            try:
                self._monitor(req, now, session=session)
            except Exception as e:
                logging.error(f"Error monitoring request {req.rule_id}: {e}", exc_info=True)
                continue

    def _forget(self, rule_id):
        self._series.pop(rule_id, None)
        self._judged.pop(rule_id, None)
        self._strikes.pop(rule_id, None)

    def _forget_unmonitored(self, reqs):
        """Drop in-memory state for requests that are no longer being monitored."""
        live = {req.rule_id for req in reqs}
        for rule_id in set(self._series) | set(self._judged) | set(self._strikes) | set(self._path_tried):
            if rule_id not in live:
                self._forget(rule_id)
                self._path_tried.pop(rule_id, None)

    @staticmethod
    def _clear_stale_health(session):
        """
        A request that has left PROVISIONED is never sampled again, so whatever
        verdict it was last given would stick to it forever on the dashboard.
        """
        for req in Request.get_stale_health(_MONITORED_STATUSES, session=session):
            logging.debug(f"Clearing stale health on {req.rule_id} (status {req.transfer_status})")
            req.set_health(None, session=session)

    def _monitor(self, req, now, session=None):
        hops = self._hops(req, now, session)
        if not hops:
            logging.warning(f"Request {req.rule_id} has no circuit path or VLAN known, judging health from FTS")
            self._forget(req.rule_id)
            self._fall_back_to_fts(req, session)
            return

        series = self._fetch(req, hops, now)
        if series is None:
            # Nothing measurable: say nothing rather than something wrong, and drop
            # what was collected so the next good read starts clean.
            logging.warning(f"No usable Prometheus data for {req.rule_id}, judging health from FTS")
            self._forget(req.rule_id)
            self._fall_back_to_fts(req, session)
            return
        if not series:
            logging.info(f"No switch on {req.rule_id}'s circuit exports counters ({_describe(hops)}), judging health from FTS")
            self._fall_back_to_fts(req, session)
            return
        # Many switches export a VLAN interface whose counters only see traffic the
        # switch routes itself, not what it bridges through - CENIC's Arista reads
        # 0 on a circuit Caltech counts at 50 Gbps. Such a counter stays at zero
        # whatever the circuit does, so until one on the path has carried a rate
        # window's worth of the health floor, there is nothing measured to judge.
        floor_bytes = self.min_throughput_mbps * 1e6 / 8 * self.window_seconds
        if not any(s.total >= floor_bytes and s.total > 0 for s in series.values()):
            logging.info(f"No counter on {req.rule_id}'s circuit has counted its traffic yet "
                         f"({len(series)} exported), judging health from FTS")
            self._fall_back_to_fts(req, session)
            return

        newest = max(s.samples[-1][0] for s in series.values())
        if newest <= self._judged.get(req.rule_id, float("-inf")):
            logging.debug(f"No new counter samples for {req.rule_id} since the last poll")
            return
        self._judged[req.rule_id] = newest

        # Every hop carries the same traffic, in one direction and ACKs in the
        # other, so the counter that carried the most is the data direction on
        # whichever switch counts it best. A switch that has stopped exporting
        # keeps its total but no longer says anything about the current rate.
        current = {key: s for key, s in series.items() if s.samples[-1][0] >= newest - self.window_seconds}
        key, busiest = max(current.items(), key=lambda item: item[1].total)
        logging.debug(f"{req.rule_id} measured on {key[0]}:{key[1]} {key[2]} {key[3]} ({len(series)} counters on the path)")
        throughput_mbps = counter_rate_mbps(busiest.samples)
        if throughput_mbps is None:
            # A single reading says nothing about rate.
            req.set_prometheus_metrics(bytes_transferred=busiest.total, session=session)
            return

        req.set_prometheus_metrics(throughput=throughput_mbps, bytes_transferred=busiest.total, session=session)
        req.set_health(self._health(req, throughput_mbps), source=SOURCE_CIRCUIT, session=session)

    def _fall_back_to_fts(self, req, session):
        health = self._fts_health(req)
        if health is not None and (health, SOURCE_FTS) != (req.health, req.health_source):
            logging.info(f"Health of {req.rule_id} from its FTS jobs: {health}")
        if health == HEALTH_BAD and req.health != HEALTH_BAD:
            logging.warning(
                f"{req.rule_id} is unhealthy: FTS has delivered nothing for over "
                f"{self.fts_stall_seconds}s with files still pending"
            )
        req.set_health(health, source=SOURCE_FTS, session=session)

    def _fts_health(self, req):
        """
        HEALTH_OK, HEALTH_BAD, or None when the FTS view gives no basis for one.

        No basis: no files seen yet, a view Rucio didn't answer for or that has
        gone stale, or nothing left to move - a rule whose files are all done has
        no data to be moving.
        """
        summary = req.fts_summary or {}
        if not summary.get("files") or not summary.get("complete"):
            return None
        checked_at = _parse_utc(summary.get("checked_at"))
        progress_at = _parse_utc(summary.get("progress_at"))
        if checked_at is None or progress_at is None:
            return None
        now = utcnow()
        if (now - checked_at).total_seconds() > self.fts_max_age_seconds:
            return None
        pending = sum(count for state, count in (summary.get("files") or {}).items()
                      if state not in _FTS_DONE_FILE_STATES)
        if not pending:
            return None
        # A circuit that has just come up gets the whole window, whatever FTS did
        # before it.
        since = max(progress_at, req.sense_provisioned_at or progress_at)
        if (now - since).total_seconds() <= self.fts_stall_seconds:
            return HEALTH_OK
        return HEALTH_BAD

    def _hops(self, req, now, session):
        """
        The switches to read the circuit's counters on: every hop of its path, plus
        the end sites' VLANs as the provision response gave them.

        The path is read from SENSE-O once per circuit and kept on the request. The
        ends stay in as well, so a site that names its switches differently in the
        manifest from how it labels its counters is still read as it was before.
        """
        path = req.circuit_path or {}
        hops = list(path.get("hops") or []) if path.get("sense_uuid") == req.sense_uuid else []
        if not hops and req.sense_uuid:
            tried = self._path_tried.get(req.rule_id)
            if tried is None or now - tried >= self.path_retry_seconds:
                hops = self._read_path(req, session)
                if hops:
                    self._path_tried.pop(req.rule_id, None)
                else:
                    self._path_tried[req.rule_id] = now
        for end in circuit_ends(req):
            if end not in hops:
                hops.append(end)
        return hops

    @staticmethod
    def _read_path(req, session):
        try:
            hops = get_circuit_path(req.sense_uuid)
        except Exception as e:
            logging.warning(f"Could not read the path of {req.rule_id}'s circuit {req.sense_uuid} from SENSE-O: {e}")
            return []
        if not hops:
            logging.warning(f"SENSE-O gave no path for {req.rule_id}'s circuit {req.sense_uuid}, reading its end sites only")
            return []
        req.set_circuit_path(hops, session=session)
        return hops

    def _fetch(self, req, hops, now):
        """
        The circuit's counters since it came up, with whatever is new merged in.

        The first read reaches back to provisioning; later ones only as far as the
        newest sample already held. Returns the series that have samples, or None
        when Prometheus refused the query.
        """
        series = self._series.setdefault(req.rule_id, {})
        # A modify can move the circuit to other switches or VLANs; the old ones'
        # counters stop describing it.
        for key in [key for key in series if not on_path(hops, key[0], key[1], descr_vlan(key[2]))]:
            del series[key]

        provisioned = None
        if req.sense_provisioned_at is not None:
            provisioned = req.sense_provisioned_at.replace(tzinfo=timezone.utc).timestamp()
        newest = max((s.samples[-1][0] for s in series.values() if s.samples), default=None)
        since = newest if newest is not None else provisioned
        lookback = max(now - since, self.window_seconds) if since is not None else self.window_seconds
        lookback = min(lookback + _LOOKBACK_MARGIN_SECONDS, _MAX_LOOKBACK_SECONDS)

        fetched = self.prometheus.get_path_samples(hops, lookback)
        if fetched is None:
            return None
        for key, samples in fetched.items():
            held = series.setdefault(key, _Series())
            if held.samples:
                fresh = [s for s in samples if s[0] > held.samples[-1][0]]
            else:
                # VLAN tags are reused, so a counter's history before this
                # circuit came up belongs to whichever circuit had the tag then.
                fresh = [s for s in samples if provisioned is None or s[0] >= provisioned]
            held.add(fresh, self.window_seconds)

        return {key: s for key, s in series.items() if s.samples}

    def _health(self, req, throughput_mbps):
        """
        HEALTH_OK, HEALTH_BAD, or None when there is no basis for a verdict.
        """
        if req.sense_provisioned_at is None:
            return None

        age_seconds = (utcnow() - req.sense_provisioned_at).total_seconds()
        if age_seconds < self.grace_seconds:
            logging.debug(
                f"{req.rule_id} was provisioned {age_seconds:.0f}s ago, inside the "
                f"{self.grace_seconds}s grace period - health stays unknown"
            )
            return None

        floor_mbps = self.min_throughput_mbps
        if self.min_utilization > 0 and req.allocated_bandwidth_mbps:
            floor_mbps = max(floor_mbps, self.min_utilization * req.allocated_bandwidth_mbps)

        if throughput_mbps >= floor_mbps:
            self._strikes.pop(req.rule_id, None)
            return HEALTH_OK

        strikes = self._strikes.get(req.rule_id, 0) + 1
        self._strikes[req.rule_id] = strikes
        if strikes < self.strikes_before_unhealthy:
            logging.debug(
                f"{req.rule_id} at {throughput_mbps} Mbps is below {floor_mbps} Mbps "
                f"({strikes}/{self.strikes_before_unhealthy} strikes), holding previous health"
            )
            return req.health

        logging.warning(
            f"{req.rule_id} is unhealthy: {throughput_mbps} Mbps is below {floor_mbps} Mbps "
            f"over {strikes} consecutive polls"
        )
        return HEALTH_BAD


def _describe(hops):
    return ", ".join(f"{hop['site']}:{hop['host'] or '*'}/vlan{hop['vlan']}" for hop in hops)


def _parse_utc(value):
    """An ISO timestamp from a JSON column, as the naive UTC datetimes DMM stores."""
    if not value:
        return None
    try:
        when = datetime.fromisoformat(str(value))
    except ValueError:
        return None
    if when.tzinfo is not None:
        when = when.astimezone(timezone.utc).replace(tzinfo=None)
    return when
