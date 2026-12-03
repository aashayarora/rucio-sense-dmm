from sqlalchemy import Column, JSON, func
from sqlalchemy.orm import defer, joinedload
from sqlmodel import Field, Relationship, or_, select
from typing import Optional, List, ClassVar
from enum import Enum
from datetime import datetime, timedelta, timezone

import logging

from dmm.models.base import *
from dmm.core.sitemap import subnet_pool_site

class RequestStatus(str, Enum):
    INIT        = "INIT"        # New rule detected, not yet processed
    NOT_SENSE   = "NOT_SENSE"   # Rule does not require a SENSE circuit
    ALLOCATED   = "ALLOCATED"   # IPv6 endpoints assigned, awaiting circuit staging
    RETRY       = "RETRY"       # Staging failed, will retry up to max_retries
    FAILED      = "FAILED"      # Permanently failed (retries exhausted or bad config)
    STAGED      = "STAGED"      # SENSE instance created, UUID known, awaiting decision
    DECIDED     = "DECIDED"     # Bandwidth decided by optimizer, awaiting provisioning
    PROVISIONED = "PROVISIONED" # SENSE circuit active at allocated bandwidth
    STALE       = "STALE"       # Bandwidth needs to change (re-optimization result)
    MODIFIED    = "MODIFIED"    # Rucio rule priority changed, triggers re-optimization
    FINISHED    = "FINISHED"    # Rucio rule done; circuit kept for sense_keep_alive_seconds for reuse, then cancelled
    CANCELED    = "CANCELED"    # SENSE circuit cancelled, endpoints freed
    DELETED     = "DELETED"     # SENSE instance deleted, record fully retired
    REJECTED    = "REJECTED"    # Can't be scheduled within the horizon; its instance and endpoints are released

class SenseCircuitStatus(str, Enum):
    CREATE_COMPILED    = "CREATE - COMPILED"
    CREATE_READY       = "CREATE - READY"
    CREATE_COMMITTING  = "CREATE - COMMITTING"
    CREATE_COMMITTED   = "CREATE - COMMITTED"
    CREATE_FAILED      = "CREATE - FAILED"
    MODIFY_READY       = "MODIFY - READY"
    MODIFY_COMMITTING  = "MODIFY - COMMITTING"
    MODIFY_COMMITTED   = "MODIFY - COMMITTED"
    MODIFY_FAILED      = "MODIFY - FAILED"
    REINSTATE_READY    = "REINSTATE - READY"
    CANCEL_COMPILED    = "CANCEL - COMPILED"
    CANCEL_COMMITTING  = "CANCEL - COMMITTING"
    CANCEL_COMMITTED   = "CANCEL - COMMITTED"
    CANCEL_READY       = "CANCEL - READY"
    CANCEL_FAILED      = "CANCEL - FAILED"

class Request(ModelBase, table=True):
    rule_id: str = Field(primary_key=True)
    transfer_status: Optional[str] = Field(default=None, index=True)
    priority: Optional[int] = Field(default=None)
    rule_size: Optional[float] = Field(default=None)
    modified_priority: Optional[int] = Field(default=None)
    available_bandwidth_mbps: Optional[float] = Field(default=None)  
    # What SENSE-O had free for DMM on this request's site pair when it was staged:
    # its own available bandwidth plus what DMM's circuits on the pair held then.
    pair_available_mbps: Optional[float] = Field(default=None)
    pair_available_at: Optional[datetime] = Field(default=None)
    allocated_bandwidth_mbps: Optional[float] = Field(default=None)  
    previous_bandwidth_mbps: Optional[float] = Field(default=None)
    sense_uuid: Optional[str] = Field(default=None)
    sense_src_uri: Optional[str] = Field(default=None)  
    sense_dst_uri: Optional[str] = Field(default=None)
    src_vlan: Optional[int] = Field(default=None)
    dst_vlan: Optional[int] = Field(default=None)
    circuit_path: Optional[dict] = Field(default=None, sa_column=Column(JSON, nullable=True))
    path_ports: Optional[list] = Field(default=None, sa_column=Column(JSON, nullable=True))
    # SENSE-O's path-bandwidth-calendar at staging: {"at": epoch, "slots": [[start, end, free Mbps], ...]}
    path_calendar: Optional[dict] = Field(default=None, sa_column=Column(JSON, nullable=True))
    sense_circuit_status: Optional[str] = Field(default=None, index=True)
    sense_affiliated: Optional[bool] = Field(default=False)
    fts_streams_current: Optional[int] = Field(default=0)
    fts_streams_desired: Optional[int] = Field(default=None)
    fts_delete_retries: Optional[int] = Field(default=0)
    sense_provisioned_at: Optional[datetime] = Field(default=None)
    rucio_finished_at: Optional[datetime] = Field(default=None)
    prometheus_throughput: Optional[float] = Field(default=None)
    prometheus_bytes: Optional[float] = Field(default=None)
    health: Optional[str] = Field(default=None)
    # What the health verdict came from: "circuit" (the VLAN's switch counters) or
    # "fts" (the rule's transfer progress, when the circuit can't be measured).
    health_source: Optional[str] = Field(default=None)
    sense_retries: Optional[int] = Field(default=0)
    sense_status_since: Optional[datetime] = Field(default=None)
    sense_verify_sent_at: Optional[datetime] = Field(default=None)
    sense_next_attempt_at: Optional[datetime] = Field(default=None)
    sense_cancel_retries: Optional[int] = Field(default=0)
    sense_hard_modifies: Optional[int] = Field(default=0)
    sense_escalation: Optional[str] = Field(default=None)
    sense_escalated_at: Optional[datetime] = Field(default=None)
    sense_alloc_rule_id: Optional[str] = Field(default=None)
    # Rule that took over this request's live circuit (allocator reuse).
    sense_handed_to: Optional[str] = Field(default=None)
    # True once SENSE-O has been asked to register this circuit with RTMon
    # (addon RTMon, instance registration). Guards a once-per-circuit enable.
    rtmon_enabled: Optional[bool] = Field(default=None)
    failure_reason: Optional[str] = Field(default=None)
    failed_at: Optional[datetime] = Field(default=None)
    # FTS jobs Rucio listed for the rule, job id -> {host}; and the rule's transfer
    # progress from its Rucio locks. Written by FTSMonitorDaemon.
    fts_jobs: Optional[dict] = Field(default=None, sa_column=Column(JSON, nullable=True))
    fts_summary: Optional[dict] = Field(default=None, sa_column=Column(JSON, nullable=True))

    # Site names as Rucio sent them. Several logical sites can map to one
    # physical site (T2_US_UCSD_Blackhole -> T2_US_UCSD); src_site_/dst_site_
    # below are always the physical site. The logical name picks the SENSE-O
    # subnet pool and nothing else.
    src_logical_site: Optional[str] = Field(default=None)
    dst_logical_site: Optional[str] = Field(default=None)

    src_site_: Optional[str] = Field(default=None, foreign_key='site.name')
    dst_site_: Optional[str] = Field(default=None, foreign_key='site.name')
    src_endpoint_: Optional[int] = Field(default=None, foreign_key='endpoint.id')
    dst_endpoint_: Optional[int] = Field(default=None, foreign_key='endpoint.id')

    src_site: Optional["Site"] = Relationship(
        back_populates='requests_as_source', 
        sa_relationship_kwargs={"foreign_keys": "[Request.src_site_]"}
    )
    dst_site: Optional["Site"] = Relationship(
        back_populates='requests_as_destination', 
        sa_relationship_kwargs={"foreign_keys": "[Request.dst_site_]"}
    )
    src_endpoint: Optional["Endpoint"] = Relationship(
        back_populates='requests_as_source', 
        sa_relationship_kwargs={"foreign_keys": "[Request.src_endpoint_]"}
    )
    dst_endpoint: Optional["Endpoint"] = Relationship(
        back_populates='requests_as_destination', 
        sa_relationship_kwargs={"foreign_keys": "[Request.dst_endpoint_]"}
    )

    def __init__(self, **kwargs):
        super().__init__(**kwargs)

    def __eq__(self, other):
        if not isinstance(other, Request):
            return NotImplemented
        return self.rule_id == other.rule_id

    # Requests created before multi-logical-site support have no logical site
    # recorded; back then the pool was named after the physical site, so falling
    # back to it keeps their allocations addressable.
    @property
    def src_pool_site(self) -> Optional[str]:
        """Site whose SENSE-O subnet pool holds the source allocation."""
        return subnet_pool_site(self.src_logical_site or (self.src_site.name if self.src_site else None))

    @property
    def dst_pool_site(self) -> Optional[str]:
        """Site whose SENSE-O subnet pool holds the destination allocation."""
        return subnet_pool_site(self.dst_logical_site or (self.dst_site.name if self.dst_site else None))

    # Requests in these states never change again, so exporting them forever
    # only grows the series count.
    TERMINAL_STATUSES: ClassVar[List[str]] = [
        RequestStatus.FAILED,
        RequestStatus.CANCELED,
        RequestStatus.DELETED,
        RequestStatus.REJECTED,
    ]

    @classmethod
    def get_for_metrics(cls, session=None, terminal_window_hours: int = 6, limit: int = 5000):
        """Requests worth exporting: everything live, plus recently-finished ones.

        Unbounded export means a full table scan per scrape and a series count
        that only ever grows. Terminal requests are kept briefly so a rule that
        just failed is still visible on a dashboard.

        The cutoff uses the same clock ModelBase.save writes with, so the
        comparison is against like values.
        """
        cutoff = datetime.now(timezone.utc) - timedelta(hours=terminal_window_hours)
        statement = (
            select(cls)
            .where(or_(
                cls.transfer_status.notin_(cls.TERMINAL_STATUSES),
                cls.updated_at >= cutoff,
            ))
            .order_by(cls.updated_at.desc())
            .limit(limit)
        )
        return list(session.exec(statement).all())

    # JSON blobs no list view shows; fts_jobs alone is most of the table's bytes.
    LIST_DEFERRED: ClassVar[tuple] = ("fts_jobs", "circuit_path", "path_ports", "path_calendar")

    @classmethod
    def list_page(cls, session=None, where=(), order_by=(), limit=None, offset=0, defer_also=()):
        """Requests for a list view, sites and endpoints joined in, unlocked.

        Lazy loading them instead costs a query per distinct site and endpoint.
        """
        statement = (
            select(cls)
            .options(
                joinedload(cls.src_site), joinedload(cls.dst_site),
                joinedload(cls.src_endpoint), joinedload(cls.dst_endpoint),
                *(defer(getattr(cls, name)) for name in (*cls.LIST_DEFERRED, *defer_also)),
            )
            .where(*where)
            .order_by(*order_by)
            .offset(offset)
        )
        if limit is not None:
            statement = statement.limit(limit)
        return list(session.exec(statement).all())

    @classmethod
    def count(cls, session=None, where=()) -> int:
        return session.exec(select(func.count()).select_from(cls).where(*where)).one()

    @classmethod
    def count_by_status(cls, session=None) -> dict:
        statement = select(cls.transfer_status, func.count()).group_by(cls.transfer_status)
        return dict(session.exec(statement).all())

    @classmethod
    def search_filter(cls, term: str):
        """Case-insensitive substring match on rule id, sites, endpoint hostnames and ranges."""
        from dmm.models.endpoint import Endpoint

        def has(column):
            return column.icontains(term, autoescape=True)

        endpoints = select(Endpoint.id).where(or_(has(Endpoint.hostname), has(Endpoint.ip_range)))
        return or_(
            has(cls.rule_id),
            has(cls.src_site_), has(cls.dst_site_),
            has(cls.src_logical_site), has(cls.dst_logical_site),
            cls.src_endpoint_.in_(endpoints), cls.dst_endpoint_.in_(endpoints),
        )

    @classmethod
    def get_by_status(cls, statuses: List[str], session=None, use_lock: bool = True):
        statement = select(cls).where(cls.transfer_status.in_(statuses))
        if use_lock:
            statement = statement.with_for_update()
        return list(session.exec(statement).all())

    @classmethod
    def get_by_ids(cls, rule_ids: List[str], session=None, use_lock: bool = False):
        """Several requests in one query, for callers holding a list of ids.

        `use_lock` defaults to False, unlike `get_by_id`: the caller this
        exists for is Rucio's submitter asking what is allocated, and taking
        a row lock on a batch of live requests to answer a read would put the
        daemons behind an HTTP request.
        """
        if not rule_ids:
            return []
        statement = select(cls).where(cls.rule_id.in_(rule_ids))
        if use_lock:
            statement = statement.with_for_update()
        return list(session.exec(statement).all())

    @classmethod
    def get_by_id(cls, rule_id: str, session=None, use_lock: bool = True):
        statement = select(cls).where(cls.rule_id == rule_id)
        if use_lock:
            statement = statement.with_for_update()
        return session.exec(statement).first()

    @classmethod
    def get_stale_health(cls, active_statuses: List[str], session=None, use_lock: bool = True):
        """
        Requests still carrying a health verdict that nothing updates any more -
        only PROVISIONED requests get sampled, so anything else holds a stale value.
        """
        logging.debug(f"REQUEST QUERY: health set outside statuses={active_statuses}, locked={use_lock}")
        statement = select(cls).where(
            cls.health.is_not(None),
            cls.transfer_status.not_in(active_statuses),
        )
        if use_lock:
            statement = statement.with_for_update()
        return list(session.exec(statement).all())

    # Failure reasons can be long (tracebacks, SENSE error blobs); cap what we persist.
    FAILURE_REASON_MAX_LEN: ClassVar[int] = 2000

    @classmethod
    def _truncate_reason(cls, reason) -> Optional[str]:
        if reason is None:
            return None
        reason = str(reason).strip()
        if len(reason) > cls.FAILURE_REASON_MAX_LEN:
            reason = reason[: cls.FAILURE_REASON_MAX_LEN - 3] + "..."
        return reason

    def set_status(self, status: str, session=None):
        logging.info(f"REQUEST UPDATE: {self.rule_id} -> status={status}")
        self.transfer_status = status
        self.save(session)

    def set_failure_reason(self, reason, session=None):
        reason = self._truncate_reason(reason)
        logging.info(f"REQUEST UPDATE: {self.rule_id} -> failure_reason={reason}")
        self.failure_reason = reason
        self.save(session)

    def clear_failure_reason(self, session=None):
        if self.failure_reason is None and self.failed_at is None:
            return
        logging.info(f"REQUEST UPDATE: {self.rule_id} -> clearing failure_reason")
        self.failure_reason = None
        self.failed_at = None
        self.save(session)

    def mark_failed(self, reason, session=None):
        """Permanently fail the request, recording why and when."""
        reason = self._truncate_reason(reason)
        logging.info(f"REQUEST UPDATE: {self.rule_id} -> FAILED ({reason})")
        self.transfer_status = RequestStatus.FAILED
        self.failure_reason = reason
        self.failed_at = utcnow()
        self.save(session)

    def mark_retry(self, reason, session=None):
        """Transient failure: record the reason but keep the request retrying."""
        reason = self._truncate_reason(reason)
        logging.info(f"REQUEST UPDATE: {self.rule_id} -> RETRY ({reason})")
        self.transfer_status = RequestStatus.RETRY
        self.failure_reason = reason
        self.save(session)

    def set_available_bandwidth(self, bandwidth_mbps: float, session=None):
        logging.info(f"REQUEST UPDATE: {self.rule_id} -> available_bandwidth={bandwidth_mbps} Mbps")
        self.available_bandwidth_mbps = bandwidth_mbps
        self.save(session)

    def set_pair_available(self, bandwidth_mbps: float, at: Optional[datetime] = None, session=None):
        """at: when SENSE-O gave the figure, its staging; now when that isn't known."""
        logging.info(f"REQUEST UPDATE: {self.rule_id} -> pair_available={bandwidth_mbps} Mbps")
        self.pair_available_mbps = bandwidth_mbps
        self.pair_available_at = at or utcnow()
        self.save(session)

    def set_sense_uuid(self, sense_uuid: str, session=None):
        logging.info(f"REQUEST UPDATE: {self.rule_id} -> sense_uuid={sense_uuid}")
        self.sense_uuid = sense_uuid
        self.save(session)

    def set_sense_uris(self, src_uri: str, dst_uri: str, session=None):
        logging.info(f"REQUEST UPDATE: {self.rule_id} -> src_uri={src_uri}, dst_uri={dst_uri}")
        self.sense_src_uri = src_uri
        self.sense_dst_uri = dst_uri
        self.save(session)

    def set_circuit_vlans(self, src_vlan: Optional[int], dst_vlan: Optional[int], session=None):
        if (src_vlan, dst_vlan) != (self.src_vlan, self.dst_vlan):
            logging.info(f"REQUEST UPDATE: {self.rule_id} -> circuit vlans src={src_vlan}, dst={dst_vlan}")
        self.src_vlan = src_vlan
        self.dst_vlan = dst_vlan
        # Whatever compiled these VLANs may have routed the circuit differently too.
        self.circuit_path = None
        self.save(session)

    def set_circuit_path(self, hops: list, session=None):
        path = ", ".join(f"{hop['site']}:{hop['host']}/vlan{hop['vlan']}" for hop in hops)
        logging.info(f"REQUEST UPDATE: {self.rule_id} -> circuit path {path}")
        self.circuit_path = {"sense_uuid": self.sense_uuid, "hops": hops}
        self.save(session)

    def set_path_calendar(self, calendar: dict, session=None):
        slots = calendar.get("slots") or []
        logging.info(f"REQUEST UPDATE: {self.rule_id} -> path_calendar={len(slots)} slot(s), "
                     f"free {', '.join(f'{s[2]:.0f}' for s in slots[:4])} Mbps")
        self.path_calendar = calendar
        self.save(session)

    def reject(self, reason: str, session=None):
        reason = self._truncate_reason(reason)
        logging.info(f"REQUEST UPDATE: {self.rule_id} -> REJECTED ({reason})")
        self.transfer_status = RequestStatus.REJECTED
        self.failure_reason = reason
        self.save(session)

    def set_path_ports(self, ports: list, session=None):
        ports = sorted(set(ports))
        if ports != (self.path_ports or []):
            logging.info(f"REQUEST UPDATE: {self.rule_id} -> path_ports={', '.join(ports)}")
        self.path_ports = ports
        self.save(session)

    def set_allocated_bandwidth(self, bandwidth_mbps: float, session=None):
        logging.info(f"REQUEST UPDATE: {self.rule_id} -> allocated_bandwidth={bandwidth_mbps} Mbps")
        self.allocated_bandwidth_mbps = bandwidth_mbps
        self.save(session)

    def set_previous_bandwidth(self, bandwidth_mbps: float, session=None):
        logging.debug(f"REQUEST UPDATE: {self.rule_id} -> previous_bandwidth={bandwidth_mbps} Mbps")
        self.previous_bandwidth_mbps = bandwidth_mbps
        self.save(session)

    def set_priority(self, priority: int, session=None):
        logging.info(f"REQUEST UPDATE: {self.rule_id} -> priority={priority}")
        self.priority = priority
        self.modified_priority = priority
        self.save(session)

    def increment_sense_retries(self, session=None):
        self.sense_retries = (self.sense_retries or 0) + 1
        logging.debug(f"REQUEST UPDATE: {self.rule_id} -> sense_retries={self.sense_retries}")
        self.save(session)

    def set_sense_circuit_status(self, status: str, session=None):
        # Called with the polled status every handler cycle; only a change is news.
        if status != self.sense_circuit_status:
            logging.info(f"REQUEST UPDATE: {self.rule_id} -> circuit_status={status} (was {self.sense_circuit_status})")
            self.sense_status_since = utcnow()
            self.sense_verify_sent_at = None
            # A new status supersedes an escalation about the old one, e.g. an
            # admin fixed the circuit. A failed request keeps its escalation.
            if self.sense_escalation and self.transfer_status != RequestStatus.FAILED:
                logging.info(f"REQUEST UPDATE: {self.rule_id} -> clearing escalation {self.sense_escalation}")
                self.sense_escalation = None
                self.sense_escalated_at = None
        elif self.sense_status_since is None:
            self.sense_status_since = utcnow()
        self.sense_circuit_status = status
        self.save(session)

    def set_escalation(self, escalation: str, session=None):
        if escalation != self.sense_escalation:
            logging.info(f"REQUEST UPDATE: {self.rule_id} -> escalation={escalation}")
            self.sense_escalation = escalation
            self.sense_escalated_at = utcnow()
            self.save(session)

    def set_rtmon_enabled(self, enabled: bool = True, session=None):
        self.rtmon_enabled = enabled
        logging.info(f"REQUEST UPDATE: {self.rule_id} -> rtmon_enabled={enabled}")
        self.save(session)
    
    def set_fts_streams(self, current: int = None, desired: int = None, session=None):
        if current is not None:
            logging.info(f"REQUEST UPDATE: {self.rule_id} -> fts_streams_current={current}")
            self.fts_streams_current = current
        if desired is not None:
            logging.info(f"REQUEST UPDATE: {self.rule_id} -> fts_streams_desired={desired}")
            self.fts_streams_desired = desired
        self.save(session)

    def increment_fts_delete_retries(self, session=None):
        self.fts_delete_retries = (self.fts_delete_retries or 0) + 1
        logging.debug(f"REQUEST UPDATE: {self.rule_id} -> fts_delete_retries={self.fts_delete_retries}")
        self.save(session)

    def set_prometheus_metrics(self, throughput: float = None, bytes_transferred: float = None, session=None):
        if throughput is not None:
            self.prometheus_throughput = throughput
        if bytes_transferred is not None:
            self.prometheus_bytes = bytes_transferred
        self.save(session)

    def set_health(self, health: str, source: str = None, session=None):
        self.health = health
        self.health_source = source if health is not None else None
        self.save(session)

    def set_fts_monitoring(self, jobs: dict, summary: dict, session=None):
        logging.debug(f"REQUEST UPDATE: {self.rule_id} -> fts jobs={len(jobs)}, files={summary.get('files')}")
        # New objects rather than edits in place: the JSON columns only notice
        # being reassigned.
        self.fts_jobs = jobs
        self.fts_summary = summary
        self.save(session)
