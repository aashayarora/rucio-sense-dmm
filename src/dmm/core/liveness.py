"""
XRootD endpoint liveness, from the read/write probes in Prometheus.

Every endpoint's redirector is probed with a small read and write, and the
probe's exit code is exported as xrootd_exit{mode="xrdmapc", name=<redirector>,
hostname=<server probed>}: 0 is up, anything else is down. An endpoint is down if
any of its servers is.
"""
import logging
import re
from datetime import timedelta

from dmm.core.config import config_get, config_get_bool, config_get_int
from dmm.core.monit import PrometheusUtils, PrometheusNotConfigured
from dmm.models.base import utcnow
from dmm.models.endpoint import Endpoint

DEFAULT_QUERY = 'xrootd_exit{mode="xrdmapc"}'
def liveness_enabled():
    return config_get_bool("liveness", "enabled", default=True)


def host_key(value):
    """A hostname with any scheme, path, port and trailing dot removed, lowercased."""
    host = re.sub(r"^[a-z][a-z0-9+.-]*://", "", str(value or "").strip().lower())
    host = host.split("/", 1)[0]
    if host.startswith("["):
        return host.split("]", 1)[0].lstrip("[")
    if host.count(":") == 1:
        host = host.split(":", 1)[0]
    return host.rstrip(".")


def describe(code):
    if code is None:
        return "unknown"
    return "up" if code == 0 else "down"


def unusable_reason(endpoint, now=None):
    """
    Why the allocator must not use the endpoint, or None. A probe read in the last
    [liveness] max_age_seconds that fails makes it down; after that it has to pass
    for [liveness] recovery_seconds in a row before it is used again, so one good
    probe after a glitch doesn't bring it back. No probe at all is no evidence.
    """
    if not liveness_enabled() or endpoint is None:
        return None
    now = now or utcnow()
    code, checked = endpoint.liveness_code, endpoint.liveness_checked_at
    max_age = config_get_int("liveness", "max_age_seconds", default=900, constraint="pos")
    if code not in (None, 0) and checked and now - checked <= timedelta(seconds=max_age):
        return f"down (xrootd_exit={code})"
    down_at = endpoint.liveness_down_at
    recovery = timedelta(seconds=config_get_int("liveness", "recovery_seconds", default=600, constraint="nonneg"))
    if down_at and now - down_at < recovery:
        return f"recovering: last down {down_at:%H:%M:%S} UTC, usable from {down_at + recovery:%H:%M:%S} UTC"
    return None


def is_usable(endpoint):
    return unusable_reason(endpoint) is None


def liveness_view(endpoint):
    """
    (state, label, tooltip, note) for showing an endpoint's liveness: state is up,
    down or unknown, and note says what to show under a down badge.
    """
    code, checked = endpoint.liveness_code, endpoint.liveness_checked_at
    tooltip = f"{describe(code)} (xrootd_exit={code})" if code is not None else "no probe result"
    if endpoint.liveness_detail:
        tooltip += f": {endpoint.liveness_detail}"
    if checked:
        tooltip += f", read {checked:%Y-%m-%d %H:%M:%S} UTC"
    reason = unusable_reason(endpoint)
    if reason and reason.startswith("recovering"):
        return "down", "Down", f"{tooltip}; {reason}", reason.split(", ", 1)[1]
    if reason:
        return "down", "Down", tooltip, endpoint.liveness_detail
    if code == 0 and checked:
        return "up", "Up", tooltip, None
    if code is not None:
        tooltip += ", too old to trust"
    return "unknown", "No data", tooltip, None


def read_probes():
    """
    {host_key(redirector): [(server, exit code)]}, or None when liveness is off or
    Prometheus can't be asked.
    """
    if not liveness_enabled():
        return None
    try:
        prometheus = PrometheusUtils()
    except PrometheusNotConfigured:
        logging.debug("Endpoint liveness needs [prometheus] host, skipping")
        return None
    expr = config_get("liveness", "query", default=DEFAULT_QUERY)
    label = config_get("liveness", "label", default="name")
    series = prometheus.get_instant_series(expr)
    if series is None:
        return None
    probes = {}
    for labels, value in series:
        key = host_key(labels.get(label))
        if key:
            probes.setdefault(key, []).append((labels.get("hostname") or key, int(value)))
    return probes


def refresh_endpoint_liveness(session):
    """
    Record every endpoint's probe result. Returns the number of endpoints with a
    probe, or None when nothing could be read (stored results are left alone).
    """
    try:
        probes = read_probes()
    except Exception as e:
        logging.error(f"Could not read endpoint liveness from Prometheus: {e}")
        return None
    if probes is None:
        return None

    now = utcnow()
    endpoints = Endpoint.get_all(session=session, use_lock=False)
    matched = 0
    for endpoint in endpoints:
        servers = probes.get(host_key(endpoint.hostname))
        if servers:
            matched += 1
            code = max(code for _, code in servers)
            detail = ", ".join(sorted(f"{server}={code}" for server, code in servers if code != 0)) or None
        else:
            code = detail = None
        was_usable = is_usable(endpoint)
        name = f"Endpoint {endpoint.hostname} ({endpoint.ip_range}) of {endpoint.site_name}"
        if code != endpoint.liveness_code:
            log = logging.info if code in (None, 0) else logging.warning
            log(f"{name}: {describe(endpoint.liveness_code)} -> {describe(code)}" + (f" ({detail})" if detail else ""))
        endpoint.liveness_code = code
        endpoint.liveness_detail = detail
        endpoint.liveness_checked_at = now
        if code not in (None, 0):
            endpoint.liveness_down_at = now
        reason = unusable_reason(endpoint, now)
        if was_usable and reason:
            logging.warning(f"{name} taken out of allocation: {reason}")
        elif not was_usable and not reason:
            logging.info(f"{name} back in allocation")
        session.add(endpoint)

    if endpoints and probes and not matched:
        logging.warning(
            f"None of {len(endpoints)} endpoints matched the {len(probes)} probed hosts "
            f"(e.g. {sorted(probes)[:3]}); check [liveness] query and label"
        )
    else:
        logging.debug(f"Endpoint liveness: {matched} of {len(endpoints)} endpoints probed")
    return matched
