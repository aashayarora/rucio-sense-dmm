import logging
from datetime import timedelta

from dmm.daemons.base import DaemonBase

from dmm.db.session import databased
from dmm.models.base import utcnow
from dmm.models.request import Request, RequestStatus, SenseCircuitStatus
from dmm.models.mesh import Mesh

from dmm.core.config import config_get
from dmm.core.utils import is_no_response, is_sync_timeout
from dmm.core.recovery import MODIFY, escalate, hard_modify, wait_while_busy
from dmm.core.sense_triage import BUSY, ESCALATE, backoff_seconds, triage
from dmm.core.sense import (
    modify_link,
    parse_circuit_vlans,
    is_ready_for_modify,
    is_being_modified,
    is_modify_failed,
    is_create_compiled,
    is_cancel_phase,
)

class SENSEModifierDaemon(DaemonBase):
    def __init__(self, frequency, **kwargs):
        super().__init__(frequency, **kwargs)
        self.profile_uuid = config_get("sense", "profile_uuid")
        self.sense_principal = config_get("sense", "sense_principal")
        self.sense_project = config_get("sense", "sense_project")
        
    def process(self, **kwargs):
        self.run_once(**kwargs)

    @databased
    def run_once(self, session=None):
        reqs_stale = Request.get_by_status(statuses=[RequestStatus.STALE], session=session)
        if reqs_stale == []:
            return
        
        # Sort requests by previous bandwidth to prioritize modifications which reduce bandwidth
        # This ensures that we make bandwidth available for other requests
        reqs_stale = sorted(reqs_stale, key=lambda x: (x.allocated_bandwidth_mbps or 0) - (x.previous_bandwidth_mbps or 0))

        # Requests whose circuit already has a modify in flight
        modifying_rule_ids = {r.rule_id for r in reqs_stale if is_being_modified(r.sense_circuit_status)}
        if modifying_rule_ids:
            logging.debug(f"Requests currently being modified: {modifying_rule_ids}")

        for req in reqs_stale:
            # Skip this specific request if it's already being modified
            if req.rule_id in modifying_rule_ids:
                logging.debug(f"Request {req.rule_id} is already being modified, skipping")
                continue
                
            if req.sense_uuid is None:
                # A STALE request with no circuit can't be modified and would block the
                # provisioner forever — send it back through staging (endpoints are
                # still allocated) or fail it if they're gone.
                if req.src_endpoint and req.dst_endpoint:
                    logging.warning(f"Request {req.rule_id} is STALE but has no SENSE UUID, resetting to ALLOCATED for re-staging")
                    req.set_status(status=RequestStatus.ALLOCATED, session=session)
                else:
                    logging.error(f"Request {req.rule_id} is STALE with no SENSE UUID and no endpoints, marking as FAILED")
                    req.mark_failed("STALE request with no SENSE UUID and no endpoints", session=session)
                continue

            try:
                status = req.sense_circuit_status

                if is_create_compiled(status):
                    # The circuit was never provisioned — there's nothing to modify.
                    # Fold the new bandwidth into DECIDED so the provisioner handles it.
                    logging.info(
                        f"Request {req.rule_id} is STALE but circuit {req.sense_uuid} is only compiled; "
                        "returning to DECIDED so it gets provisioned at the new bandwidth"
                    )
                    req.set_status(status=RequestStatus.DECIDED, session=session)
                    continue

                if status == "UNKNOWN":
                    # The circuit UUID is no longer known to SENSE-O — most likely cleaned up
                    # by its ConsistencyService (zombie instance).  We cannot modify or recover
                    # a zombie; reset the request to ALLOCATED so the stager creates a fresh
                    # SENSE instance using the same already-allocated endpoints.
                    logging.warning(
                        f"Request {req.rule_id} is STALE but circuit {req.sense_uuid} has "
                        "UNKNOWN status — treating as zombie, resetting to ALLOCATED for re-staging"
                    )
                    req.update({
                        "sense_uuid": None,
                        "sense_src_uri": None,
                        "sense_dst_uri": None,
                        "src_vlan": None,
                        "dst_vlan": None,
                        "sense_circuit_status": None,
                        "sense_affiliated": False,
                        "sense_provisioned_at": None,
                        "sense_retries": 0,
                        "transfer_status": RequestStatus.ALLOCATED,
                    }, session=session)
                    continue

                if is_cancel_phase(status):
                    # Only a hard modify cancels a STALE request's circuit. SENSE-O
                    # lets DMM delete the circuit once the cancel completes; carry
                    # the rebuild on until then.
                    hard_modify(req, status, f"rebuilding after cancel ({status})", session)
                    continue

                if is_modify_failed(status):
                    # No force retry of a modify: SENSE-O has none. Rebuild the
                    # circuit instead, a bounded number of times, then escalate.
                    logging.warning(
                        f"Request {req.rule_id} circuit {req.sense_uuid} is in MODIFY - FAILED. "
                        "Cancelling and deleting the failed instance to rebuild from scratch."
                    )
                    hard_modify(req, status, "modify failed", session)
                    continue

                if not is_ready_for_modify(status):
                    logging.debug(f"Cannot modify request {req.rule_id} in status '{status}', will try again later")
                    continue

                if req.sense_escalation:
                    # An admin has been asked to look; the escalation clears when the
                    # circuit's status changes.
                    continue
                if req.sense_next_attempt_at is not None and utcnow() < req.sense_next_attempt_at:
                    continue

                vlan_range = Mesh.get_vlan_range(site_1=req.src_site, site_2=req.dst_site, session=session)
                if not vlan_range:
                    logging.error(f"No VLAN range found for {req.rule_id}")
                    continue
                    
                response = modify_link(
                    sense_uuid=req.sense_uuid,
                    profile_uuid=self.profile_uuid,
                    sense_principal=self.sense_principal,
                    sense_project=self.sense_project,
                    bandwidth_mbps=req.allocated_bandwidth_mbps,
                    src_site=req.src_site,
                    dst_site=req.dst_site,
                    src_ip_range=req.src_endpoint.ip_range,
                    dst_ip_range=req.dst_endpoint.ip_range,
                    vlan_range=vlan_range,
                    rule_id=req.rule_id
                )
                # A modify recompiles the circuit too. Only overwrite what it reports,
                # so a response without a model keeps the VLANs from provisioning.
                src_vlan, dst_vlan = parse_circuit_vlans(
                    response, req.sense_src_uri, req.sense_dst_uri,
                    req.src_site.sense_uri, req.dst_site.sense_uri,
                )
                if src_vlan is not None or dst_vlan is not None:
                    req.set_circuit_vlans(
                        src_vlan if src_vlan is not None else req.src_vlan,
                        dst_vlan if dst_vlan is not None else req.dst_vlan,
                        session=session,
                    )

                req.set_sense_circuit_status(
                    status=SenseCircuitStatus.MODIFY_COMMITTING.value, session=session
                )
                logging.info(f"Submitted bandwidth modification for {req.rule_id}, waiting for SENSE confirmation")

            except Exception as e:
                if is_sync_timeout(e) or is_no_response(e):
                    # 504 or no answer — the modify is almost certainly still committing upstream and
                    # will succeed. Mark MODIFY_COMMITTING (exactly as on a successful
                    # submit) so the handler confirms MODIFY-READY → PROVISIONED, rather
                    # than re-issuing the modify against an in-flight commit.
                    logging.warning(
                        f"Modify of {req.rule_id} got no answer ({e}); treating as in-flight, "
                        "marking MODIFY-COMMITTING for handler confirmation"
                    )
                    req.set_sense_circuit_status(
                        status=SenseCircuitStatus.MODIFY_COMMITTING.value, session=session
                    )
                else:
                    result = triage(e)
                    if result.kind == BUSY:
                        wait_while_busy(req, MODIFY, e, result, session)
                        continue
                    # A STALE request blocks the provisioner, so a modify SENSE-O keeps
                    # refusing must not be retried forever: rebuild the circuit at the
                    # new bandwidth after a few tries (hard_modify escalates once its
                    # own budget is spent), or escalate at once if retrying can't help.
                    req.increment_sense_retries(session=session)
                    logging.error(
                        f"Failed to modify link for {req.rule_id} "
                        f"(attempt {req.sense_retries}): {e}", exc_info=True
                    )
                    if result.action == ESCALATE:
                        escalate(req, MODIFY, result.kind, e, session)
                    elif req.sense_retries >= result.max_retries:
                        hard_modify(req, req.sense_circuit_status, f"modify refused {req.sense_retries} times: {e}", session)
                    else:
                        delay = backoff_seconds(result, req.sense_retries)
                        if delay:
                            req.update({"sense_next_attempt_at": utcnow() + timedelta(seconds=delay)}, session=session)
            