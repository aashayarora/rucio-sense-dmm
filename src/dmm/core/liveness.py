"""
XRootD endpoint liveness, from the read/write probes in Prometheus.

xroot-mon.py monitoring pods (one per redirector) periodically run:
  - xrdmapc --list all <redirector>   (backend discovery)
  - a small file read/write/delete against each origin server

Results are published to Prometheus as xrootd_exit{mode, name, hostname}.
DMM queries availability rates over a 30-minute rolling window using
avg_over_time, so a single transient probe failure does not block allocation.
Allocation is blocked only when sustained failures bring the 30m availability
rate below [liveness] min_availability (default: 90%).

Modes checked:
  xrdmapc  — redirector reachability       (gating)
  read     — data-path read from origin    (gating)
  write    — data-path write to origin     (gating)
  delete   — cleanup probe                 (advisory only — logged, not blocking)
"""
import logging
import re
from datetime import timedelta

from dmm.core.config import config_get, config_get_bool, config_get_int, config_get_float
from dmm.core.monit import PrometheusUtils, PrometheusNotConfigured
from dmm.models.base import utcnow
from dmm.models.endpoint import Endpoint

# Gating modes: if any of these fall below min_availability the endpoint is unusable.
# delete is intentionally excluded — it is advisory only.
_GATING_MODES = {"xrdmapc", "read", "write"}

# Window used for allocation gating. 1h/6h/24h are fetched for logging context only.
_GATE_WINDOW = "30m"

DEFAULT_QUERY = (
    'label_replace(label_replace(avg_over_time((max by (name, mode) (xrootd_exit) == bool 0)[30m:30s]), "window", "30m", "", ""), "kpi", "availability", "", "")'
    ' or label_replace(label_replace(count_over_time(max by (name, mode) (xrootd_exit)[30m:30s]) / 60, "window", "30m", "", ""), "kpi", "coverage", "", "")'
    ' or label_replace(label_replace(avg_over_time((max by (name, mode) (xrootd_exit) == bool 0)[1h:30s]), "window", "1h", "", ""), "kpi", "availability", "", "")'
    ' or label_replace(label_replace(count_over_time(max by (name, mode) (xrootd_exit)[1h:30s]) / 120, "window", "1h", "", ""), "kpi", "coverage", "", "")'
    ' or label_replace(label_replace(avg_over_time((max by (name, mode) (xrootd_exit) == bool 0)[6h:30s]), "window", "6h", "", ""), "kpi", "availability", "", "")'
    ' or label_replace(label_replace(count_over_time(max by (name, mode) (xrootd_exit)[6h:30s]) / 720, "window", "6h", "", ""), "kpi", "coverage", "", "")'
    ' or label_replace(label_replace(avg_over_time((max by (name, mode) (xrootd_exit) == bool 0)[24h:30s]), "window", "24h", "", ""), "kpi", "availability", "", "")'
    ' or label_replace(label_replace(count_over_time(max by (name, mode) (xrootd_exit)[24h:30s]) / 2880, "window", "24h", "", ""), "kpi", "coverage", "", "")'
)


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


def describe(availability):
    """Human-readable state from an availability rate (0.0–1.0) or None."""
    if availability is None:
        return "unknown"
    if availability == 1.0:
        return "up"
    if availability > 0:
        return f"degraded ({availability:.0%})"
    return "down"


def unusable_reason(endpoint, now=None):
    """
    Why the allocator must not use this endpoint, or None if it is usable.

    An endpoint is unusable when its 30m availability across gating modes
    (xrdmapc, read, write) is below [liveness] min_availability (default: 0.9),
    provided there is sufficient probe data ([liveness] min_coverage, default: 0.5).

    If coverage is below min_coverage there is not enough data to act on —
    the endpoint is treated as unknown and allowed (optimistic).

    After an outage the endpoint must stay out for [liveness] recovery_seconds
    (hysteresis) to prevent a single good cycle from immediately reinstating a
    flapping endpoint.

    No probe data at all → no evidence → usable (optimistic default).
    """
    if not liveness_enabled() or endpoint is None:
        return None

    now = now or utcnow()
    availability = endpoint.liveness_availability
    coverage = endpoint.liveness_coverage
    checked = endpoint.liveness_checked_at

    max_age = config_get_int("liveness", "max_age_seconds", default=900, constraint="pos")
    if checked and now - checked > timedelta(seconds=max_age):
        return None  # stale result — treat as unknown → usable

    min_coverage = config_get_float("liveness", "min_coverage", default=0.5, constraint="nonneg")
    if coverage is not None and coverage < min_coverage:
        return None  # insufficient data in window → unknown → usable

    min_availability = config_get_float("liveness", "min_availability", default=0.9, constraint="nonneg")
    if availability is not None and availability < min_availability:
        down_at = endpoint.liveness_down_at
        recovery = timedelta(seconds=config_get_int("liveness", "recovery_seconds", default=600, constraint="nonneg"))
        if down_at and now - down_at < recovery:
            return (
                f"recovering: last down {down_at:%H:%M:%S} UTC, "
                f"usable from {down_at + recovery:%H:%M:%S} UTC"
            )
        return (
            f"availability {availability:.0%} over 30m "
            f"(threshold {min_availability:.0%}, coverage {coverage:.0%})"
        )

    return None


def is_usable(endpoint):
    return unusable_reason(endpoint) is None


def liveness_view(endpoint):
    """
    (state, label, tooltip, note) for showing an endpoint's liveness in the UI.
    state is 'up', 'down', or 'unknown'.
    """
    availability = endpoint.liveness_availability
    coverage = endpoint.liveness_coverage
    checked = endpoint.liveness_checked_at

    if availability is not None:
        tooltip = describe(availability)
        if coverage is not None:
            tooltip += f", coverage {coverage:.0%}"
    else:
        tooltip = "no probe result"

    if endpoint.liveness_detail:
        tooltip += f": {endpoint.liveness_detail}"
    if checked:
        tooltip += f", read {checked:%Y-%m-%d %H:%M:%S} UTC"

    reason = unusable_reason(endpoint)
    if reason and reason.startswith("recovering"):
        return "down", "Down", f"{tooltip}; {reason}", reason.split(", ", 1)[1]
    if reason:
        return "down", "Down", tooltip, endpoint.liveness_detail
    if availability is not None and checked:
        min_availability = config_get_float("liveness", "min_availability", default=0.9, constraint="nonneg")
        if availability >= min_availability:
            return "up", "Up", tooltip, None
        return "down", "Down", tooltip, endpoint.liveness_detail
    return "unknown", "No data", tooltip, None


def read_probes():
    """
    Query Prometheus for XRootD availability rates across all modes and windows.

    Returns:
        {
          host_key(redirector): {
            window: {               e.g. "30m", "1h", "6h", "24h"
              kpi: {               e.g. "availability", "coverage"
                mode: float        e.g. "xrdmapc": 0.95
              }
            }
          }
        }
    or None when liveness is disabled or Prometheus cannot be reached.

    The `name` label holds the redirector hostname in all series — it is the
    join key DMM uses to match against endpoint.hostname.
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
        window = labels.get("window")
        kpi = labels.get("kpi")
        mode = labels.get("mode")
        if key and window and kpi and mode:
            probes \
                .setdefault(key, {}) \
                .setdefault(window, {}) \
                .setdefault(kpi, {})[mode] = float(value)
    return probes


def refresh_endpoint_liveness(session):
    """
    Read XRootD availability rates from Prometheus and update every Endpoint row.

    For each endpoint:
    - liveness_availability: worst-case 30m availability across gating modes
      (xrdmapc, read, write). This is the value unusable_reason() gates on.
    - liveness_coverage: worst-case 30m coverage across gating modes. If this
      falls below min_coverage the result is treated as unknown (not enough data).
    - liveness_code: synthetic exit code kept for the UI/API (0 = fully up,
      1 = degraded/down, None = no data).
    - liveness_detail: human-readable per-mode availability breakdown for UI.
    - delete mode: advisory only — logged as a warning, not reflected in
      liveness_availability or liveness_code.

    Returns the number of endpoints that matched a probe result, or None when
    nothing could be read (stored results are left unchanged).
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
        name = f"Endpoint {endpoint.hostname} ({endpoint.ip_range}) of {endpoint.site_name}"
        endpoint_probes = probes.get(host_key(endpoint.hostname))

        if not endpoint_probes:
            # No probe data at all — leave existing stored values alone
            continue

        matched += 1

        # advisory: log delete mode failures but do not gate allocation on them
        for window in sorted(endpoint_probes):
            delete_avail = endpoint_probes[window].get("availability", {}).get("delete")
            if delete_avail is not None and delete_avail < 1.0:
                logging.warning(
                    f"{name}: delete probe availability {delete_avail:.0%} "
                    f"over {window} (advisory, not blocking allocation)"
                )

        # gating: worst-case across xrdmapc/read/write for the 30m window
        gate_data = endpoint_probes.get(_GATE_WINDOW, {})
        avail_by_mode = {m: v for m, v in gate_data.get("availability", {}).items() if m in _GATING_MODES}
        cover_by_mode = {m: v for m, v in gate_data.get("coverage", {}).items() if m in _GATING_MODES}

        availability = min(avail_by_mode.values()) if avail_by_mode else None
        coverage = min(cover_by_mode.values()) if cover_by_mode else None

        # synthetic liveness_code for UI backwards-compat: 0=up, 1=degraded/down
        code = 0 if availability == 1.0 else (1 if availability is not None else None)

        # detail: failing gating modes only, sorted
        failing = {m: v for m, v in avail_by_mode.items() if v < 1.0}
        detail = ", ".join(f"{m}={v:.0%}" for m, v in sorted(failing.items())) or None

        # log wider context windows at debug level
        for window in ("1h", "6h", "24h"):
            w_avail = {
                m: v for m, v in endpoint_probes.get(window, {}).get("availability", {}).items()
                if m in _GATING_MODES
            }
            if w_avail:
                logging.debug(
                    f"{name}: {window} availability — "
                    + ", ".join(f"{m}={v:.0%}" for m, v in sorted(w_avail.items()))
                )

        was_usable = is_usable(endpoint)

        # transition logging
        old_avail = endpoint.liveness_availability
        if old_avail != availability:
            log = logging.info if (availability is None or availability == 1.0) else logging.warning
            log(
                f"{name}: {describe(old_avail)} -> {describe(availability)}"
                + (f" ({detail})" if detail else "")
            )

        endpoint.liveness_availability = availability
        endpoint.liveness_coverage = coverage
        endpoint.liveness_code = code
        endpoint.liveness_detail = detail
        endpoint.liveness_checked_at = now
        if availability is not None and availability < 1.0:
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
