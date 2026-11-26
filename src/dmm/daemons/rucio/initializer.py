import json
import logging
from datetime import timedelta

from dmm.daemons.base import DaemonBase
from dmm.models.base import utcnow
from dmm.models.request import Request, RequestStatus
from dmm.db.session import databased

from dmm.core.config import config_get, config_get_int
from dmm.core.sitemap import resolve_physical_site
from dmm.core.fts import stream_adjustment_enabled
from dmm.core.rucio import (
    list_replication_rules,
    get_rule_size,
    parse_rule_for_request,
    is_rule_ok,
    is_rule_stuck,
    rucio_unreachable,
)

class RucioInitDaemon(DaemonBase):
    """
    Daemon to initialize Rucio rules and create requests in the database.
    """
    def __init__(self, frequency, **kwargs):
        super().__init__(frequency, **kwargs)

    def process(self, **kwargs):
        self.run_once(**kwargs)

    def waiting_for(self):
        return "rucio" if rucio_unreachable(self.kwargs.get("client")) else None

    @databased
    def run_once(self, client=None, session=None) -> None:
        """
        Process Rucio rules and create requests in the database.
        """
        activities = [a.strip() for a in config_get("rucio", "activities", default="SENSE Test").split(",") if a.strip()]
        since = utcnow() - timedelta(hours=config_get_int("rucio", "rule_lookback_hours", default=24))
        try:
            rules = list_replication_rules(client, activities, since)
        except Exception as e:
            logging.error(f"Failed to list Rucio rules: {e}", exc_info=True)
            return
            
        for rule in rules:
            try:
                if self._is_rule_in_db(rule, session):
                    continue
                
                rule_state = rule.get("state")
                if is_rule_ok(rule_state):
                    logging.debug(f"Rule {rule['id']} is already finished; skipping.")
                    continue
                elif is_rule_stuck(rule_state):
                    logging.debug(f"Rule {rule['id']} is stuck; skipping.")
                    continue

                logging.debug(f"Processing rule {rule['id']}: {json.dumps(rule, default=str)}")
                new_request = self._create_request_from_rule(rule, client, session)
                new_request.save(session=session)
                session.commit()
                logging.info(f"Created new request for rule {rule['id']}.")
                
            except Exception as e:
                logging.error(f"Failed to create request for rule {rule.get('id', 'UNKNOWN')}: {e}", exc_info=True)
                session.rollback()
                continue

    def _is_rule_in_db(self, rule, session) -> bool:
        """
        Check if the rule already exists in the database.
        """
        return Request.get_by_id(rule["id"], session=session, use_lock=False) is not None

    def _create_request_from_rule(self, rule, client, session) -> Request:
        """
        Create a new request from the given rule.
        """
        rule_info = parse_rule_for_request(rule)
        rule_id = rule_info['rule_id']

        # Rucio talks in logical site names; several of them can map to the same
        # physical site. The logical name is kept on the request because it picks
        # the SENSE-O subnet pool, everything else uses the physical site.
        src_logical_site = rule_info['src_site_name']
        dst_logical_site = rule_info['dst_site_name']

        if not src_logical_site or not dst_logical_site:
            raise ValueError(f"Rule {rule_id} missing source or destination site expression")

        src_site = resolve_physical_site(src_logical_site, session=session)
        dst_site = resolve_physical_site(dst_logical_site, session=session)

        # Sites are added by the site refresh daemon, so an unknown site is
        # recoverable: raise and let the next cycle pick the rule up again.
        if not src_site:
            raise ValueError(f"Source site '{src_logical_site}' does not resolve to a known physical site for rule {rule_id}")
        if not dst_site:
            raise ValueError(f"Destination site '{dst_logical_site}' does not resolve to a known physical site for rule {rule_id}")

        priority = rule_info['priority']
        fts_streams_desired = config_get_int("fts", "default_num_streams", default=20) if stream_adjustment_enabled() else None
        rule_size = get_rule_size(client, rule_info['scope'], rule_info['name'])

        request_kwargs = {
            "rule_id": rule_id,
            "src_site": src_site,
            "dst_site": dst_site,
            "src_logical_site": src_logical_site,
            "dst_logical_site": dst_logical_site,
            "priority": priority,
            "rule_size": rule_size,
            "fts_streams_desired": fts_streams_desired,
        }

        # Both ends on one physical site means there is no link to provision, and
        # unlike an unknown site this never resolves itself - fail it visibly.
        if src_site.name == dst_site.name:
            reason = (
                f"Source '{src_logical_site}' and destination '{dst_logical_site}' both resolve to "
                f"physical site '{src_site.name}'; no SENSE circuit is possible"
            )
            logging.warning(f"Rule {rule_id}: {reason}")
            return Request(
                transfer_status=RequestStatus.FAILED,
                failure_reason=reason,
                # Naive UTC, like every other timestamp column -- datetime.now()
                # here was naive *local*, which only read correctly because the
                # pod happens to run Etc/UTC.
                failed_at=utcnow(),
                **request_kwargs,
            )

        return Request(transfer_status=RequestStatus.INIT, **request_kwargs)
