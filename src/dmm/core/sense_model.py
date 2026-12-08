"""
Read-only path check against the SENSE-O topology model.

When SENSE-O refuses a staging request with "cannot find feasible path", the
HTTP error body says nothing about WHY.  This module returns a structured
verdict the stager can log and act on:

    FEASIBLE_IN_MODEL  -- model says it fits; SENSE-O refused for another reason
    NO_CAPACITY        -- topology is connected but the requested Mbps are not free
    NO_VLANS           -- topology is connected at zero rate but no VLAN id is free
    NO_TOPOLOGY        -- the two endpoints are not joined in the model at all
    UNKNOWN            -- verdict is unavailable
"""
import collections
import logging
import time
from typing import NamedTuple, Optional

from dmm.core.config import config_get, config_get_bool, config_get_int
from dmm.core.monit import PrometheusNotConfigured, PrometheusUtils

# --------------------------------------------------------------------------
# public result type
# --------------------------------------------------------------------------

class PathCheckResult(NamedTuple):
    verdict: str                          # FEASIBLE_IN_MODEL | NO_CAPACITY | NO_VLANS | NO_TOPOLOGY | UNKNOWN
    bottleneck_free_mbps: Optional[float] # set for NO_CAPACITY only
    bottleneck_port: Optional[str]        # set for NO_CAPACITY only
    detail: str                           # human-readable summary for logging


# Key for capacity a domain reports as used without itemising who holds it.
UNITEMISED = "(unitemised)"


def _short(uri):
    """The readable tail of a URN: what follows the domain and its year."""
    parts = str(uri).split(":")
    if len(parts) > 5 and parts[4].isdigit():
        return ":".join(parts[5:]) or uri
    if len(parts) > 4:
        return ":".join(parts[4:])
    return uri


def _prometheus():
    try:
        return PrometheusUtils()
    except PrometheusNotConfigured:
        return None


def _summary_age(prometheus):
    stamps = prometheus.get_instant_series("sense_model_read_timestamp_seconds")
    if not stamps:
        return None
    return time.time() - max(value for _, value in stamps)


def _unknown(detail):
    return PathCheckResult(verdict="UNKNOWN", bottleneck_free_mbps=None, bottleneck_port=None, detail=detail)


def read_ports(uris):
    """What SENSE-O's model says each of these ports carries.

    Returns {uri: {"capacity": Mbps, "holds": {holder: Mbps}}} for every port the
    model lists with a capacity. A holder is dmm-<env> for another DMM's
    circuits, other for every other itemised hold, and UNITEMISED for capacity
    the domain reports in use without itemising it.

    Raises if the model can't be read; the caller keeps what it had.
    """
    prometheus = _prometheus()
    if prometheus is None:
        raise RuntimeError("no [prometheus] host to read the model summary from")
    age = _summary_age(prometheus)
    if age is None:
        raise RuntimeError("no sense_model_read_timestamp_seconds in Prometheus")
    max_age = config_get_int("sense", "model_max_age_seconds", default=600, constraint="pos")
    if age > max_age:
        raise RuntimeError(f"the model summary in Prometheus is {age:.0f}s old (limit {max_age}s)")
    series = prometheus.get_instant_series('{__name__=~"sense_model_port_capacity_mbps|sense_model_port_held_mbps"}')
    if series is None:
        raise RuntimeError("Prometheus refused the model summary query")

    own = config_get("sense", "model_holder", default="dmm-prod")
    wanted = set(uris)
    capacity, holds = {}, collections.defaultdict(dict)
    for labels, value in series:
        port = labels.get("port")
        if port not in wanted:
            continue
        if labels.get("__name__") == "sense_model_port_capacity_mbps":
            capacity[port] = value
            continue
        holder = labels.get("holder") or ""
        if holder == own:
            continue
        key = UNITEMISED if holder == "unitemised" else holder
        holds[port][key] = holds[port].get(key, 0.0) + value
    return {port: {"capacity": mbps, "holds": holds.get(port, {})} for port, mbps in capacity.items()}


def check_path(src_site: str, dst_site: str, need_mbps: float) -> PathCheckResult:
    """Best-effort path check: diagnose a NO_RESOURCES failure.

    Returns a PathCheckResult with verdict in:
        FEASIBLE_IN_MODEL, NO_CAPACITY, NO_VLANS, NO_TOPOLOGY, UNKNOWN

    Never raises: any error is caught and returned as verdict=UNKNOWN so the
    caller degrades gracefully.
    """
    if not config_get_bool("sense", "path_check_enabled", default=True):
        return _unknown("path check disabled via config (sense.path_check_enabled = false)")

    prometheus = _prometheus()
    if prometheus is None:
        return _unknown("no [prometheus] host to read the model summary from")

    escape = PrometheusUtils._escape_label_value
    try:
        age = _summary_age(prometheus)
        series = prometheus.get_instant_series(
            '{__name__=~"sense_model_pair_state|sense_model_pair_free_mbps",'
            f'src_site="{escape(src_site)}",dst_site="{escape(dst_site)}"}}'
        )
    except Exception as exc:
        logging.warning(f"sense_model: could not read the model summary from Prometheus: {exc}")
        return _unknown(f"model summary query failed: {exc}")
    if not series:
        return _unknown(f"no model summary in Prometheus for {src_site} -> {dst_site}")

    state = next((labels.get("state") for labels, value in series
                  if labels.get("__name__") == "sense_model_pair_state" and value == 1), None)
    free, port = next(((value, labels.get("port")) for labels, value in series
                       if labels.get("__name__") == "sense_model_pair_free_mbps"), (None, None))
    read = f"model read {age:.0f}s ago" if age is not None else "model read at an unknown time"

    if state == "ok" and (free is None or free >= need_mbps):
        return PathCheckResult(
            verdict="FEASIBLE_IN_MODEL",
            bottleneck_free_mbps=None,
            bottleneck_port=None,
            detail=(
                f"The model carries {need_mbps:.0f} Mbps end to end with a VLAN free the whole way "
                f"({read}). SENSE-O refused for something outside capacity and VLAN continuity."
            ),
        )
    if state == "ok":
        return PathCheckResult(
            verdict="NO_CAPACITY",
            bottleneck_free_mbps=free,
            bottleneck_port=port,
            detail=(
                f"The topology is joined end to end with a VLAN free, but the widest route has "
                f"{free:.0f} Mbps free at {_short(port) if port else 'unknown'} "
                f"(requested {need_mbps:.0f} Mbps; {read})."
            ),
        )
    if state == "no_vlans":
        return PathCheckResult(
            verdict="NO_VLANS",
            bottleneck_free_mbps=None,
            bottleneck_port=None,
            detail=(
                f"A route exists but has no VLAN id free end to end ({read}). "
                "Freeing a VLAN on the path will fix it; adding bandwidth will not."
            ),
        )
    if state == "no_route":
        return PathCheckResult(
            verdict="NO_TOPOLOGY",
            bottleneck_free_mbps=None,
            bottleneck_port=None,
            detail=(
                f"There is no route between these sites in the model at any rate, even with VLANs "
                f"ignored ({read})."
            ),
        )
    return _unknown(f"the model summary does not resolve {src_site} -> {dst_site} ({state or 'no state'}; {read})")
