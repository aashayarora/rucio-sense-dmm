import logging

from dmm.daemons.base import DaemonBase

from dmm.models.base import utcnow
from dmm.models.request import Request, RequestStatus
from dmm.models.endpoint import Endpoint

from dmm.db.session import databased

from dmm.core.allocation import (
    allocate_address,
    free_address,
    format_ipv6_compressed,
    subnet_pool_name,
)
from dmm.core.sense import is_circuit_active
from dmm.core.liveness import is_usable, unusable_reason

# Statuses that mean a request is actively using its endpoints.
_ACTIVE_STATUSES = {
    RequestStatus.ALLOCATED,
    RequestStatus.RETRY,
    RequestStatus.STAGED,
    RequestStatus.DECIDED,
    RequestStatus.PROVISIONED,
    RequestStatus.STALE,
    RequestStatus.MODIFIED,
    RequestStatus.FINISHED,
}

class AllocatorDaemon(DaemonBase):
    def __init__(self, frequency, **kwargs):
        super().__init__(frequency, **kwargs)
        
    def process(self, **kwargs):
        self.run_once(**kwargs)

    @staticmethod
    def _is_orphan(endpoint, session) -> bool:
        """Return True if no active request is currently holding this endpoint.

        is_allocated=True with no live request behind it is a stale flag left
        by a prior run whose cleanup path didn't complete (e.g. cancel_link()
        threw before release_endpoints_and_addresses() was reached).  It is
        safe to clear the flag and reuse the endpoint.
        """
        holders = Request.get_by_status(statuses=list(_ACTIVE_STATUSES), session=session, use_lock=False)
        for req in holders:
            if req.src_endpoint_ == endpoint.id or req.dst_endpoint_ == endpoint.id:
                return False
        return True

    @databased
    def run_once(self, session=None):
        reqs_init = Request.get_by_status(statuses=[RequestStatus.INIT], session=session)
        if not reqs_init:
            return

        # Track rule_ids of FINISHED requests already claimed this cycle
        # so that two INIT requests for the same site pair don't both try to reuse
        # the same finished request.
        claimed_rule_ids = set()
        
        for new_request in reqs_init:  
            if self._reuse_finished_request(new_request, session, claimed_rule_ids):  # check if we can reuse a finished request
                continue
            
            self._allocate_new_endpoints(new_request, session)  # if not found, allocate new endpoints

    def _reuse_finished_request(self, new_request, session, claimed_rule_ids: set) -> bool:
        # A finished request's circuit stays up at its allocated bandwidth for
        # sense_keep_alive_seconds before the canceller takes it down.
        reqs_finished = Request.get_by_status(statuses=[RequestStatus.FINISHED], session=session, use_lock=False)
        for req_fin in reqs_finished:
            if req_fin.rule_id in claimed_rule_ids:
                continue

            if req_fin.sense_circuit_status == "UNKNOWN":
                logging.debug(
                    f"Skipping reuse of circuit {req_fin.sense_uuid} from {req_fin.rule_id}: "
                    "circuit_status is UNKNOWN — likely cleaned up by SENSE-O ConsistencyService"
                )
                continue

            if not is_circuit_active(req_fin.sense_circuit_status):
                logging.debug(
                    f"Skipping reuse of circuit {req_fin.sense_uuid} from {req_fin.rule_id}: "
                    f"circuit_status '{req_fin.sense_circuit_status}' is not an active state"
                )
                continue

            # Match on the logical sites, not just the physical ones. Reusing a
            # circuit means inheriting its endpoints, and the endpoint hostname is
            # what DMM hands back to Rucio - a T2_US_UCSD rule adopting a
            # T2_US_UCSD_Blackhole circuit would send real data to a host that
            # discards it. Compared via the pool-site property so that requests
            # predating this feature (no logical site recorded) still match.
            same_direction = (
                req_fin.src_site == new_request.src_site
                and req_fin.dst_site == new_request.dst_site
                and req_fin.src_pool_site == new_request.src_pool_site
                and req_fin.dst_pool_site == new_request.dst_pool_site
            )
            reverse_direction = (
                req_fin.src_site == new_request.dst_site
                and req_fin.dst_site == new_request.src_site
                and req_fin.src_pool_site == new_request.dst_pool_site
                and req_fin.dst_pool_site == new_request.src_pool_site
            )

            if (same_direction or reverse_direction) and not (
                is_usable(req_fin.src_endpoint) and is_usable(req_fin.dst_endpoint)
            ):
                logging.info(
                    f"Not reusing circuit {req_fin.sense_uuid} from {req_fin.rule_id} for "
                    f"{new_request.rule_id}: one of its endpoints fails liveness checks"
                )
                continue

            if same_direction or reverse_direction:
                session.refresh(req_fin, with_for_update=True)
                if req_fin.transfer_status != RequestStatus.FINISHED or not is_circuit_active(req_fin.sense_circuit_status):
                    continue

                reused_src_endpoint = req_fin.src_endpoint if same_direction else req_fin.dst_endpoint
                reused_dst_endpoint = req_fin.dst_endpoint if same_direction else req_fin.src_endpoint
                reused_src_uri = req_fin.sense_src_uri if same_direction else req_fin.sense_dst_uri
                reused_dst_uri = req_fin.sense_dst_uri if same_direction else req_fin.sense_src_uri
                reused_src_vlan = req_fin.src_vlan if same_direction else req_fin.dst_vlan
                reused_dst_vlan = req_fin.dst_vlan if same_direction else req_fin.src_vlan

                logging.info(
                    f"Request {new_request.rule_id} found a live circuit from FINISHED request "
                    f"{req_fin.rule_id} for the same site pair — reusing circuit {req_fin.sense_uuid}."
                )

                inherited_alloc_rule_id = req_fin.sense_alloc_rule_id or req_fin.rule_id

                new_request.update({
                    "src_endpoint": reused_src_endpoint,
                    "dst_endpoint": reused_dst_endpoint,
                    "sense_uuid": req_fin.sense_uuid,
                    "sense_src_uri": reused_src_uri,
                    "sense_dst_uri": reused_dst_uri,
                    "src_vlan": reused_src_vlan,
                    "dst_vlan": reused_dst_vlan,
                    "path_ports": req_fin.path_ports,
                    "allocated_bandwidth_mbps": req_fin.allocated_bandwidth_mbps,
                    "available_bandwidth_mbps": req_fin.available_bandwidth_mbps,
                    "pair_available_mbps": req_fin.pair_available_mbps,
                    "pair_available_at": req_fin.pair_available_at,
                    "sense_circuit_status": req_fin.sense_circuit_status,
                    "sense_affiliated": req_fin.sense_affiliated,
                    "sense_alloc_rule_id": inherited_alloc_rule_id,
                    # The handler only stamps this on CREATE - READY, which a reused circuit may be past
                    "sense_provisioned_at": req_fin.sense_provisioned_at or utcnow(),
                    "transfer_status": RequestStatus.PROVISIONED
                }, session=session)
                req_fin.update({"sense_handed_to": new_request.rule_id}, session=session)
                req_fin.set_status(status=RequestStatus.DELETED, session=session)
                session.commit()  # commit reuse atomically before continuing loop — prevents a later session.rollback() from erasing this request's writes
                claimed_rule_ids.add(req_fin.rule_id)
                return True

        return False

    @staticmethod
    def _preferred_subnet(site_name, session) -> str | None:
        """
        Return a healthy, free endpoint's ip_range as a suggestedRange hint for
        SENSE-O, or None when no such endpoint exists.

        SENSE-O treats suggestedRange as a best-effort hint only when the hint
        lies within the pool's configured range: it allocates from that subnet
        when it is free, and falls back to any other free subnet in the pool
        when the hint is busy.  However, if the hint is not in the pool at all,
        SENSE-O returns HTTP 400 and allocates nothing — there is no fallback.

        A stale endpoint row (one that was removed from the SENSE-O pool but not
        yet pruned from the DMM database) will therefore cause the entire
        allocation to fail rather than silently falling back to a valid subnet.
        RefreshSiteDBDaemon prunes stale rows every 2 hours, but there is a
        window between a pool change and the next refresh during which a stale
        row could be picked here.  Returning None in that window is safe —
        SENSE-O will freely pick any available subnet from the pool.
        """
        candidates = [
            ep for ep in Endpoint.get_by_site(site_name=site_name, session=session, use_lock=False)
            if is_usable(ep) and not ep.is_allocated
        ]
        if not candidates:
            return None
        hint = candidates[0].ip_range
        logging.debug(f"Suggesting subnet {hint} for site {site_name} (liveness OK, not allocated)")
        return hint

    def _allocate_new_endpoints(self, new_request, session) -> None:
        """
        Allocate new endpoints for a new request, get endpoints and ip ranges from SENSE-O
        """
        logging.info(f"Allocating endpoints for request {new_request.rule_id}")
        
        # Validate request has required fields
        if not new_request.src_site or not new_request.dst_site:
            new_request.mark_failed("Missing source or destination site", session=session)
            logging.error(f"Request {new_request.rule_id} is missing source or destination site")
            return
        
        src_endpoint = None
        dst_endpoint = None
        endpoints_marked = False
        held = []

        # Subnet pools are per logical site, endpoints belong to the physical one.
        src_pool_site = new_request.src_pool_site
        dst_pool_site = new_request.dst_pool_site
        sides = [
            ("source", src_pool_site, new_request.src_site.name),
            ("destination", dst_pool_site, new_request.dst_site.name),
        ]

        # Pre-compute a preferred (healthy, free) subnet hint per site so SENSE-O
        # can target a known-good endpoint on the first try.
        preferred = {
            site_name: self._preferred_subnet(site_name, session)
            for _, _, site_name in sides
        }

        try:
            # Dead subnets stay held until the end so SENSE-O can't hand them out again;
            # both sides share one allocation name, so a live side is re-allocated with the other.
            attempts = 1 + sum(self._unusable_count(site_name, session) for _, _, site_name in sides)
            dead = []
            picked = []
            for attempt in range(attempts):
                alloc_name = new_request.rule_id if attempt == 0 else f"{new_request.rule_id}-{attempt}"
                for pool_site, name, endpoint in picked:
                    if is_usable(endpoint):
                        free_address(pool_site, name)
                        held.remove((pool_site, name))
                picked = []
                for side, pool_site, site_name in sides:
                    # Use the preferred subnet hint on the first attempt only.
                    # On retries the hint pointed at a dead endpoint, so drop it.
                    suggested = preferred.get(site_name) if attempt == 0 else None
                    try:
                        subnet = format_ipv6_compressed(
                            allocate_address(pool_site, alloc_name, suggested_range=suggested)
                        )
                    except Exception as e:
                        if not dead:
                            raise
                        raise ValueError(f"{e}; skipped endpoints failing liveness checks: {'; '.join(dead)}") from e
                    held.append((pool_site, alloc_name))
                    endpoint = Endpoint.get_for_allocation(site_name=site_name, ip_range=subnet, session=session)
                    if not endpoint:
                        raise ValueError(
                            f"Subnet {subnet} from pool {subnet_pool_name(pool_site)} is not a registered "
                            f"endpoint of physical site {site_name} — check that site's SENSE metadata"
                        )
                    picked.append((pool_site, alloc_name, endpoint))
                    if not is_usable(endpoint):
                        reason = f"{side} {endpoint.hostname} ({subnet}) is {unusable_reason(endpoint)}"
                        dead.append(reason)
                        logging.warning(f"Request {new_request.rule_id}: {reason}, asking SENSE-O for another subnet")
                if all(is_usable(endpoint) for _, _, endpoint in picked):
                    break
            else:
                raise ValueError(f"No live endpoint pair after {attempts} allocations: {'; '.join(dead)}")

            (_, _, src_endpoint), (_, _, dst_endpoint) = picked
            free_src_ipv6, free_dst_ipv6 = src_endpoint.ip_range, dst_endpoint.ip_range

            if src_endpoint.is_allocated:
                if self._is_orphan(src_endpoint, session):
                    logging.warning(
                        f"Source endpoint {free_src_ipv6} has stale is_allocated=True with no "
                        "active request — resetting orphan flag and proceeding with allocation"
                    )
                    src_endpoint.set_allocated(is_allocated=False, session=session)
                else:
                    raise ValueError(f"Source endpoint {free_src_ipv6} is already in use")
            if dst_endpoint.is_allocated:
                if self._is_orphan(dst_endpoint, session):
                    logging.warning(
                        f"Destination endpoint {free_dst_ipv6} has stale is_allocated=True with no "
                        "active request — resetting orphan flag and proceeding with allocation"
                    )
                    dst_endpoint.set_allocated(is_allocated=False, session=session)
                else:
                    raise ValueError(f"Destination endpoint {free_dst_ipv6} is already in use")

            src_endpoint.set_allocated(is_allocated=True, session=session)
            dst_endpoint.set_allocated(is_allocated=True, session=session)
            endpoints_marked = True

            new_request.update({
                "src_endpoint": src_endpoint,
                "dst_endpoint": dst_endpoint,
                "sense_alloc_rule_id": alloc_name if alloc_name != new_request.rule_id else None,
                "transfer_status": RequestStatus.ALLOCATED
            }, session=session)

            session.commit()
            logging.info(f"Successfully allocated endpoints for request {new_request.rule_id}")

        except Exception as e:
            session.rollback()
            if endpoints_marked:
                try:
                    if src_endpoint:
                        session.refresh(src_endpoint)
                        src_endpoint.set_allocated(is_allocated=False, session=session)
                    if dst_endpoint:
                        session.refresh(dst_endpoint)
                        dst_endpoint.set_allocated(is_allocated=False, session=session)
                    session.commit()
                    logging.info(f"Freed endpoints for {new_request.rule_id}")
                except Exception as endpoint_err:
                    logging.error(f"Failed to free endpoints for {new_request.rule_id}: {endpoint_err}")
                    session.rollback()

            self._free_held(new_request, held)

            session.refresh(new_request)
            new_request.mark_failed(f"Endpoint allocation failed: {e}", session=session)
            session.commit()
            logging.error(
                f"Failed to allocate endpoints for request {new_request.rule_id}: {str(e)}",
                exc_info=True,
            )
            return

        self._free_held(new_request, [h for h in held if h[1] != alloc_name])

    @staticmethod
    def _unusable_count(site_name, session) -> int:
        endpoints = Endpoint.get_by_site(site_name=site_name, session=session, use_lock=False)
        unusable = [endpoint for endpoint in endpoints if not is_usable(endpoint)]
        if endpoints and len(unusable) == len(endpoints):
            raise ValueError(f"No live endpoint at {site_name}: all {len(endpoints)} fail liveness checks")
        return len(unusable)

    @staticmethod
    def _free_held(new_request, held) -> None:
        for pool_site, alloc_name in held:
            try:
                free_address(pool_site, alloc_name)
            except Exception as free_err:
                logging.error(
                    f"Failed to free allocation {alloc_name} in {subnet_pool_name(pool_site)} "
                    f"for {new_request.rule_id}, free it by hand: {free_err}"
                )