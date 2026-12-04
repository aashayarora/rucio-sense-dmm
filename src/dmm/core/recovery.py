"""
Phase 1 of the SENSE recovery workflow: what DMM does when a circuit fails or
stalls, and when it stops trying and asks an admin.

  create  FAILED     -> start over: discard the instance and restage (handler)
  cancel  FAILED     -> force the cancel again, a bounded number of times
  modify  FAILED     -> hard modify: cancel, delete and rebuild the circuit
  any     COMMITTED  -> ask SENSE-O to verify after a while, then escalate (or,
                        for a modify, hard modify) if it is still there

Retries are triaged (dmm.core.sense_triage) so a site RM outage is retried with
a growing wait while a refused login is escalated at once. An escalation is a
"<stage>:<reason>" mark on the request, exported as dmm_request_sense_escalated
for Alertmanager, plus an ERROR log line saying what to do.
"""
import logging
from datetime import timedelta

from dmm.core.config import config_get_int
from dmm.core.sense import (
    cancel_link,
    delete_instance,
    get_instance_status,
    is_being_cancelled,
    is_being_provisioned,
    is_cancel_failed,
    is_cancel_ready,
    is_circuit_active,
    is_stalled_status,
    verify_instance,
)
from dmm.core.sense_triage import BUSY, RECOMMENDATIONS, ESCALATE, backoff_seconds, busy_since, triage
from dmm.models.base import utcnow
from dmm.models.mesh import Mesh
from dmm.models.request import Request, RequestStatus, SenseCircuitStatus

CREATE = "create"
CANCEL = "cancel"
MODIFY = "modify"
DELETE = "delete"

# Starts the failure_reason of a staging SENSE-O refused for lack of resources
# while one of DMM's own circuits held the path (written by the stager). The
# handler then stages it again rather than failing it.
BLOCKED_BY_DMM = "[path held by DMM]"

# Requests whose circuit may hold bandwidth, by DMM's status.
_HOLDER_STATUSES = [
    RequestStatus.PROVISIONED, RequestStatus.STALE, RequestStatus.MODIFIED,
    RequestStatus.DECIDED, RequestStatus.FINISHED, RequestStatus.CANCELED,
]


def dmm_circuit_on_path(req, session):
    """
    Another of DMM's requests whose circuit holds bandwidth through a site or a
    known port of req's path, or None.

    When SENSE-O refuses req for lack of resources and there is one, the refusal
    may be DMM's own doing, and stop once that circuit shrinks or ends. A circuit
    counts while it is up, committing (a create or modify) or being cancelled:
    it holds its bandwidth until the cancel is through. The path's ports are
    those of req's last staging and of its pair's last provisioned circuit
    (Mesh.path_ports); a refused staging records none.
    """
    sites = {req.src_site_, req.dst_site_} - {None}
    mesh = Mesh.get_by_sites(req.src_site_, req.dst_site_, session=session, use_lock=False) \
        if len(sites) == 2 else None
    ports = set(req.path_ports or []) | set((mesh.path_ports if mesh else None) or [])
    for other in Request.get_by_status(statuses=_HOLDER_STATUSES, session=session, use_lock=False):
        if other.rule_id == req.rule_id or not other.sense_uuid or other.sense_uuid == req.sense_uuid:
            continue
        status = other.sense_circuit_status
        if not (is_circuit_active(status) or is_being_provisioned(status) or is_being_cancelled(status)):
            continue
        if sites & {other.src_site_, other.dst_site_} or ports & set(other.path_ports or []):
            return other
    return None


def escalate(req, stage, reason, detail, session):
    """Mark the request as needing an admin, and say what they should do."""
    recommendation = RECOMMENDATIONS.get(reason, RECOMMENDATIONS["retries_exhausted"])
    if req.sense_escalation != f"{stage}:{reason}":
        logging.error(
            f"ESCALATION: SENSE {stage} of {req.rule_id} (instance {req.sense_uuid}, "
            f"{req.src_site_}->{req.dst_site_}) needs an admin: {reason}. "
            f"Recommended: {recommendation}. Last error: {detail}"
        )
    req.set_escalation(f"{stage}:{reason}", session=session)


def wait_while_busy(req, stage, error, result, session):
    """
    Put off the next try while SENSE-O finishes an earlier operation on the
    circuit. Not a refusal, so it uses no retry; escalates once that operation
    has run for longer than [sense] busy_escalate_seconds.
    """
    since = busy_since(error)
    limit = config_get_int("sense", "busy_escalate_seconds", default=3600, constraint="nonneg")
    if since is not None and (utcnow() - since).total_seconds() > limit:
        escalate(req, stage, BUSY, error, session)
        return
    req.update({"sense_next_attempt_at": utcnow() + timedelta(seconds=result.backoff_seconds)}, session=session)
    logging.warning(
        f"SENSE {stage} of {req.rule_id} waits {result.backoff_seconds}s: SENSE-O is still running "
        f"an earlier operation on {req.sense_uuid} (since {since or 'unknown'} UTC)"
    )


def attempt_due(req, delay_seconds, session):
    """
    Whether a retry that should wait delay_seconds may run now.

    The first call starts the wait and returns False; the call after it has
    passed clears it and returns True.
    """
    if delay_seconds <= 0:
        return True
    now = utcnow()
    if req.sense_next_attempt_at is None:
        req.update({"sense_next_attempt_at": now + timedelta(seconds=delay_seconds)}, session=session)
        logging.info(f"Request {req.rule_id} waits {delay_seconds}s before its next SENSE retry")
        return False
    if now < req.sense_next_attempt_at:
        return False
    req.update({"sense_next_attempt_at": None}, session=session)
    return True


def reset_circuit(req, session, **extra):
    """Forget the circuit so the stager builds a new one on the same endpoints."""
    req.update({
        "sense_uuid": None,
        "sense_src_uri": None,
        "sense_dst_uri": None,
        "src_vlan": None,
        "dst_vlan": None,
        "path_ports": None,
        "path_calendar": None,
        "sense_circuit_status": None,
        "sense_status_since": None,
        "sense_verify_sent_at": None,
        "sense_next_attempt_at": None,
        "sense_affiliated": False,
        "sense_provisioned_at": None,
        "available_bandwidth_mbps": None,
        "pair_available_mbps": None,
        "pair_available_at": None,
        "transfer_status": RequestStatus.ALLOCATED,
        **extra,
    }, session=session)


def hard_modify(req, status, why, session):
    """
    Cancel and delete the circuit and rebuild it from staging.

    Returns True if the request was sent back to be rebuilt. Escalates instead
    once the request has used up its hard modifies, and leaves it alone if the
    old circuit could not be removed yet (tried again next cycle).

    SENSE-O lets DMM delete the circuit only once the cancel reaches CANCEL -
    READY, which a sync cancel usually returns before. Then this takes several
    cycles: the first sends the cancel, and the modifier calls again while the
    circuit is cancelling until it can be deleted.
    """
    max_hard = config_get_int("sense", "max_hard_modifies", default=1, constraint="nonneg")
    if (req.sense_hard_modifies or 0) >= max_hard:
        escalate(req, MODIFY, "retries_exhausted", why, session)
        return False

    failed_uuid = req.sense_uuid
    live_status = get_instance_status(failed_uuid)
    if live_status == "UNKNOWN":
        logging.warning(f"Circuit {failed_uuid} of {req.rule_id} is already gone from SENSE, rebuilding")
    elif is_cancel_failed(live_status):
        retry_cancel(req, live_status, session)
        return False
    else:
        try:
            cancel_sent = False
            if not (is_being_cancelled(live_status) or is_cancel_ready(live_status)):
                cancel_link(failed_uuid, live_status)
                cancel_sent = True
                live_status = get_instance_status(failed_uuid)
            if is_cancel_ready(live_status):
                delete_instance(failed_uuid)
            elif live_status != "UNKNOWN":
                log = logging.info if cancel_sent else logging.debug
                log(f"Hard modify of {req.rule_id}: deleting {failed_uuid} once its cancel completes ({live_status})")
                if req.transfer_status != RequestStatus.STALE:
                    # The modifier, which carries the rebuild on, only looks at STALE
                    # requests; a stalled PROVISIONED one is no longer live either.
                    req.set_status(RequestStatus.STALE, session=session)
                return False
        except Exception as e:
            logging.error(
                f"Hard modify of {req.rule_id}: failed to cancel/delete {failed_uuid}: {e}, will retry next cycle",
                exc_info=True,
            )
            return False

    logging.warning(f"Hard modify of {req.rule_id}: removed {failed_uuid} ({why}), rebuilding from staging")
    reset_circuit(
        req, session,
        sense_retries=0,
        sense_hard_modifies=(req.sense_hard_modifies or 0) + 1,
        sense_escalation=None,
        sense_escalated_at=None,
    )
    return True


def retry_cancel(req, status, session):
    """
    Force a failed cancel again. Returns True if SENSE-O accepted it.

    Gives up and escalates after cancel_max_retries, or at once for an error
    triage says retrying won't fix. Once escalated, DMM only watches the
    circuit: if an admin gets it to CANCEL - READY the request carries on.
    """
    if req.sense_escalation:
        return False
    max_cancels = config_get_int("sense", "cancel_max_retries", default=3, constraint="nonneg")
    if (req.sense_cancel_retries or 0) >= max_cancels:
        escalate(req, CANCEL, "retries_exhausted", f"circuit still in {status}", session)
        return False
    if req.sense_next_attempt_at is not None and utcnow() < req.sense_next_attempt_at:
        return False

    req.update({"sense_cancel_retries": (req.sense_cancel_retries or 0) + 1}, session=session)
    try:
        cancel_link(req.sense_uuid, status)
        logging.info(f"Force-cancel {req.sense_cancel_retries}/{max_cancels} of {req.sense_uuid} ({req.rule_id}) accepted")
        return True
    except Exception as e:
        result = triage(e)
        if result.action == ESCALATE:
            escalate(req, CANCEL, result.kind, e, session)
        else:
            delay = backoff_seconds(result, req.sense_cancel_retries)
            if delay:
                req.update({"sense_next_attempt_at": utcnow() + timedelta(seconds=delay)}, session=session)
            logging.error(
                f"Force-cancel of {req.sense_uuid} ({req.rule_id}) failed ({result.kind}): {e}, "
                f"retrying in {delay}s or next cycle"
            )
        return False


def check_stall(req, session):
    """
    Act on a circuit stuck in a COMMITTED state.

    After stall_verify_seconds DMM asks SENSE-O to verify the instance once.
    After stall_escalate_seconds a stuck modify is rebuilt and anything else is
    escalated. A finished request's stuck circuit is the canceller's: it force-cancels it.
    """
    status = req.sense_circuit_status
    if not is_stalled_status(status) or req.sense_status_since is None:
        return
    age = (utcnow() - req.sense_status_since).total_seconds()
    verify_after = config_get_int("sense", "stall_verify_seconds", default=900, constraint="nonneg")
    escalate_after = config_get_int("sense", "stall_escalate_seconds", default=1800, constraint="nonneg")

    if age >= escalate_after:
        if status == SenseCircuitStatus.MODIFY_COMMITTED.value:
            if req.transfer_status in (RequestStatus.STALE, RequestStatus.PROVISIONED):
                hard_modify(req, status, f"stuck in {status} for {age:.0f}s", session)
                return
        stage = {"CREATE": CREATE, "MODIFY": MODIFY, "CANCEL": CANCEL}[status.split(" ")[0]]
        escalate(req, stage, "stalled", f"in {status} for {age:.0f}s", session)
        return

    if age >= verify_after and req.sense_verify_sent_at is None:
        logging.warning(f"Circuit {req.sense_uuid} of {req.rule_id} in {status} for {age:.0f}s, asking SENSE-O to verify it")
        # Recorded before the call, so a failing verify is not re-sent every cycle.
        req.update({"sense_verify_sent_at": utcnow()}, session=session)
        try:
            verify_instance(req.sense_uuid)
        except Exception as e:
            logging.error(f"Verify of {req.sense_uuid} ({req.rule_id}) failed: {e}")
