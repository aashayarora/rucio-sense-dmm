import logging

from dmm.daemons.base import DaemonBase
from dmm.db.session import databased

from dmm.models.base import utcnow
from dmm.models.request import Request, RequestStatus
from dmm.models.mesh import Mesh
from dmm.models.path_port import PathPort

from dmm.core.path_ports import refresh_path_ports

from dmm.core.config import config_get
from dmm.core.utils import is_sync_timeout
from dmm.core.sense import (
    provision_link,
    parse_provision_uris,
    parse_circuit_vlans,
    parse_circuit_ports,
    is_create_ready,
    is_create_compiled,
    is_being_provisioned,
    is_create_failed,
)

class SENSEProvisionerDaemon(DaemonBase):
    def __init__(self, frequency, **kwargs):
        super().__init__(frequency, **kwargs)
        self.profile_uuid = config_get("sense", "profile_uuid")
        self.sense_principal = config_get("sense", "sense_principal")
        self.sense_project = config_get("sense", "sense_project")
        
    def process(self, **kwargs):
        self.run_once(**kwargs)

    @databased
    def run_once(self, session=None):
        # make sure there are no stale requests before provisioning any new ones
        # An escalated one is waiting on an admin, and one waiting out a SENSE
        # retry delay on SENSE-O; neither must stop everyone else.
        now = utcnow()
        reqs_stale = Request.get_by_status(statuses=[RequestStatus.STALE], session=session)
        waiting = {r.rule_id for r in reqs_stale if r.sense_next_attempt_at is not None and now < r.sense_next_attempt_at}
        if any(not r.sense_escalation and r.rule_id not in waiting for r in reqs_stale):
            logging.debug("Stale requests exist, skipping provisioning")
            return

        reqs_decided = Request.get_by_status(statuses=[RequestStatus.DECIDED], session=session)
        if reqs_decided == []:
            return
        for r in reqs_stale:
            if r.sense_escalation:
                logging.warning(f"Provisioning despite STALE request {r.rule_id}: it is escalated ({r.sense_escalation})")
            else:
                logging.info(f"Provisioning despite STALE request {r.rule_id}: its next SENSE try is at {r.sense_next_attempt_at} UTC")
            
        # Check which specific requests have provisioning in progress
        # Build a set of rule_ids that are currently being provisioned
        all_reqs = Request.get_by_status(statuses=[RequestStatus.DECIDED, RequestStatus.PROVISIONED], session=session)
        provisioning_rule_ids = set()
        for req_ in all_reqs:
            if is_being_provisioned(req_.sense_circuit_status):
                provisioning_rule_ids.add(req_.rule_id)
        
        # Only skip requests that are already being provisioned, allow others to proceed        
        if provisioning_rule_ids:
            logging.debug(f"Requests currently being provisioned: {provisioning_rule_ids}")
                
        for req in reqs_decided:
            # Skip this specific request if it's already being provisioned
            if req.rule_id in provisioning_rule_ids:
                logging.debug(f"Request {req.rule_id} is already being provisioned, skipping")
                continue
                
            if req.sense_uuid is None:
                logging.warning(f"Request {req.rule_id} has no SENSE UUID, skipping")
                continue
                
            try:
                status = req.sense_circuit_status
                if is_create_ready(status):
                    logging.info(f"Request {req.sense_uuid} already in ready status, marking as provisioned")
                    req.clear_failure_reason(session=session)
                    req.set_status(status=RequestStatus.PROVISIONED, session=session)
                    continue

                if is_create_failed(status):
                    logging.warning(
                        f"Request {req.rule_id} is in {status} for SENSE instance {req.sense_uuid}; "
                        "marking as RETRY"
                    )
                    req.mark_retry(f"SENSE circuit {req.sense_uuid} in {status}", session=session)
                    continue

                if status == "UNKNOWN":
                    req.mark_retry(f"SENSE instance {req.sense_uuid} is no longer known to SENSE-O", session=session)
                    continue
                    
                if not is_create_compiled(status):
                    logging.debug(f"Request {req.sense_uuid} not in compiled status (current: {status}), will try to provision again")
                    continue
                    
                vlan_range = Mesh.get_vlan_range(site_1=req.src_site, site_2=req.dst_site, session=session)
                if not vlan_range:
                    logging.error(f"No VLAN range found for {req.rule_id}")
                    continue
                    
                response = provision_link(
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
                # Resolve endpoint subnet URIs from the provision response.
                # extract-result-values is asked here (not at staging) so that the
                # staging intent never mixes a bandwidth query with it — which would
                # trigger InstanceNegotiator.skipSiteL3ForBandwidthQuery, suppress
                # MCE_SiteL3Routing, and return a model with no ipv6-prefix-list
                # triples for the SPARQL to match (HTTP 500).
                try:
                    src_uri, dst_uri = parse_provision_uris(
                        response,
                        src_ip_range=req.src_endpoint.ip_range,
                        dst_ip_range=req.dst_endpoint.ip_range,
                    )
                    req.set_sense_uris(src_uri, dst_uri, session=session)
                except ValueError as e:
                    raise ValueError(f"URI extraction failed for {req.rule_id}: {e}") from e
                # Always overwrite: a VLAN left over from an earlier circuit on this
                # request would have monitoring read someone else's traffic.
                src_vlan, dst_vlan = parse_circuit_vlans(
                    response, req.sense_src_uri, req.sense_dst_uri,
                    req.src_site.sense_uri, req.dst_site.sense_uri,
                )
                if src_vlan is None and dst_vlan is None:
                    logging.warning(f"No circuit VLAN in the provision response for {req.rule_id}, it will not be monitored")
                req.set_circuit_vlans(src_vlan, dst_vlan, session=session)
                # Staging compiled a candidate; this is the circuit's actual route.
                ports = parse_circuit_ports(response)
                if ports:
                    try:
                        self._record_route(req, ports, session)
                    except Exception as e:
                        logging.warning(f"Could not record the route of {req.rule_id}'s circuit: {e}")
                req.clear_failure_reason(session=session)
                req.set_status(status=RequestStatus.PROVISIONED, session=session)
                logging.info(f"Successfully provisioned request {req.rule_id}")
            except Exception as e:
                if is_sync_timeout(e):
                    logging.warning(
                        f"Provision for {req.rule_id} timed out (504); treating as in-flight, "
                        "marking PROVISIONED and deferring to handler status polling"
                    )
                    # No response, so no VLAN until a later modify reports one.
                    req.set_circuit_vlans(None, None, session=session)
                    req.set_status(status=RequestStatus.PROVISIONED, session=session)
                else:
                    logging.error(f"Failed to provision link for {req.rule_id}: {e}", exc_info=True)
                    req.mark_retry(f"Provisioning failed: {e}", session=session)

    @staticmethod
    def _record_route(req, ports, session):
        """
        Keep the ports a new circuit crosses, on the request and as its pair's route,
        and read the capacity of any the decider doesn't know yet (rare: a model
        read the first time a route shows up).
        """
        req.set_path_ports(ports, session=session)
        mesh = Mesh.get_by_sites(req.src_site, req.dst_site, session=session, use_lock=False)
        if mesh is not None and sorted(mesh.path_ports or []) != ports:
            logging.info(f"Route of {mesh.site_1}-{mesh.site_2} is now {', '.join(ports)} (from {req.rule_id})")
            mesh.update({"path_ports": ports}, session=session)
        if set(ports) - set(PathPort.get_by_uris(ports, session=session)):
            refresh_path_ports(ports, session)