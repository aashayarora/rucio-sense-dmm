import json
import logging
import threading
from datetime import datetime, timezone
from time import time

from rucio.client import Client
from rucio.common.exception import RuleNotFound


class RucioConnection:
    """
    DMM's Rucio client, built on first use, and whether Rucio is answering.

    rucio.client.Client authenticates in its constructor, so it cannot be built
    while Rucio is down, and DMM used to exit when the one it built at startup
    failed. This is passed wherever a Client was and builds the real one the
    first time anything is asked of it, so a Rucio outage at startup costs the
    calls made during it and nothing more.

    `check` is RucioHeartbeatDaemon's probe. Daemons that need Rucio read
    `reachable` and wait while it is False, rather than each finding the outage
    for itself with the shared daemon lock held through every timeout.

    Each thread gets a Client of its own: daemons on different locks call Rucio
    at the same time, and a Client is not safe to share between threads.
    """

    def __init__(self, probe_timeout=30, factory=Client):
        self._factory = factory
        self._probe_timeout = probe_timeout
        self._local = threading.local()
        self._generation = 0
        self._probe = None
        self._lock = threading.Lock()
        self.reachable = True
        self.last_error = None
        self.unreachable_since = None

    def __getattr__(self, name):
        # Only reached for names this class does not define, i.e. the Client's
        # own methods. Private names are refused so that a half-built instance
        # cannot recurse looking for _local.
        if name.startswith("_"):
            raise AttributeError(name)
        local = self._local
        with self._lock:
            generation = self._generation
        if getattr(local, "generation", None) != generation:
            local.client = self._factory()
            local.generation = generation
        return getattr(local.client, name)

    def check(self):
        """
        Ask Rucio who DMM is: a round trip that needs the server up and DMM's
        credentials accepted, as every daemon call does.

        The probe has a client of its own with a short timeout, so it can run
        beside a daemon call hung on the same outage and report it within one
        timeout rather than after Rucio's default ten minutes.

        Returns:
            Whether Rucio answered
        """
        try:
            if self._probe is None:
                self._probe = self._factory(timeout=self._probe_timeout)
            self._probe.whoami()
        except Exception as e:
            # Built afresh next time, so a probe that could not authenticate is
            # not retried with whatever it was holding.
            self._probe = None
            error = f"{type(e).__name__}: {e}"
            if self.reachable:
                self.unreachable_since = time()
                logging.error(f"Rucio is unreachable, daemons that need it wait until it answers: {error}")
            self.reachable = False
            self.last_error = error
            return False

        if not self.reachable:
            logging.info(f"Rucio is reachable again after {time() - self.unreachable_since:.0f}s")
            with self._lock:
                # Rebuilt on next use the way it is at startup, so nothing from
                # before the outage, connection or token, is carried over.
                self._generation += 1
        self.reachable = True
        self.last_error = None
        self.unreachable_since = None
        return True

    def state(self):
        """What /health reports about Rucio."""
        return {
            "reachable": self.reachable,
            "error": self.last_error,
            "unreachable_since": self.unreachable_since,
        }


def rucio_unreachable(client):
    """
    Whether `client` is a RucioConnection whose last check failed. A plain
    Client knows nothing of the kind and is always tried.
    """
    return getattr(client, "reachable", True) is False

# How Rucio parses its date filters (rucio.common.utils.DATE_FORMAT).
_RUCIO_DATE_FORMAT = '%a, %d %b %Y %H:%M:%S UTC'

def list_replication_rules(client, activities, created_after):
    """
    List the replication rules of the given activities created since a time.

    Rucio filters on the server. It matches activity exactly, case included,
    and takes one activity per query.

    Args:
        client: Rucio client instance
        activities: Rucio activity names
        created_after: Naive UTC datetime

    Returns:
        List of replication rules

    Raises:
        Exception: If listing fails
    """
    since = created_after.strftime(_RUCIO_DATE_FORMAT)
    try:
        return [
            rule
            for activity in activities
            for rule in client.list_replication_rules(filters={"activity": activity, "created_after": since})
        ]
    except Exception as e:
        logging.error(f"Failed to list Rucio rules: {e}", exc_info=True)
        raise

def get_replication_rule(client, rule_id):
    """
    Get a specific replication rule from Rucio.
    
    Args:
        client: Rucio client instance
        rule_id: The rule ID to fetch
        
    Returns:
        Rule dict or None if not found
        
    Raises:
        RuleNotFound: If the rule doesn't exist
    """
    rule = client.get_replication_rule(rule_id)
    logging.debug(f"Rucio rule {rule_id}: {json.dumps(rule, default=str)}")
    return rule

def get_rule_status(client, rule_id):
    """
    Get the status of a replication rule.
    
    Args:
        client: Rucio client instance
        rule_id: The rule ID to check
        
    Returns:
        Status string ('OK', 'STUCK', 'REPLICATING', etc.) or None if not found
        
    Raises:
        RuleNotFound: If the rule doesn't exist
    """
    return get_replication_rule(client, rule_id)['state']

def get_rule_priority(client, rule_id):
    """
    Get the priority of a replication rule.
    
    Args:
        client: Rucio client instance
        rule_id: The rule ID to check
        
    Returns:
        Priority value
        
    Raises:
        RuleNotFound: If the rule doesn't exist
    """
    return get_replication_rule(client, rule_id)['priority']

def is_rule_finished(status):
    """
    Check if a rule status indicates the transfer is finished.
    
    Args:
        status: Rule status string
        
    Returns:
        True if finished (OK or STUCK), False otherwise
    """
    return status in ("OK", "STUCK")

def is_rule_ok(status):
    """
    Check if a rule status indicates success.
    
    Args:
        status: Rule status string
        
    Returns:
        True if OK, False otherwise
    """
    return status == "OK"

def is_rule_stuck(status):
    """
    Check if a rule status indicates it's stuck.
    
    Args:
        status: Rule status string
        
    Returns:
        True if STUCK, False otherwise
    """
    return status == "STUCK"

def list_files(client, scope, name):
    """
    List files in a dataset/container.
    
    Args:
        client: Rucio client instance
        scope: Scope of the dataset
        name: Name of the dataset
        
    Returns:
        Generator of file dicts
    """
    return client.list_files(scope=scope, name=name)

def get_rule_size(client, scope, name):
    """
    Get the total size of files in a rule's dataset.
    
    Args:
        client: Rucio client instance
        scope: Scope of the dataset
        name: Name of the dataset
        
    Returns:
        Total size in bytes, 0 if error or no files
    """
    try:
        files = list(client.list_files(scope=scope, name=name))
        total_bytes = sum([f.get("bytes", 0) for f in files if f.get("bytes") is not None])
        logging.debug(f"Rucio size of {scope}:{name}: {total_bytes} bytes in {len(files)} files")
        return total_bytes if total_bytes > 0 else 0
    except Exception as e:
        logging.error(f"Failed to get rule size: {e}", exc_info=True)
        return 0

def list_rses(client):
    """
    List all RSEs from Rucio.
    
    Args:
        client: Rucio client instance
        
    Returns:
        List of RSE dicts
    """
    return client.list_rses()

def get_rse(client, rse_name):
    """
    Get RSE details.
    
    Args:
        client: Rucio client instance
        rse_name: Name of the RSE
        
    Returns:
        RSE dict
    """
    rse = client.get_rse(rse_name)
    logging.debug(f"Rucio RSE {rse_name}: {json.dumps(rse, default=str)}")
    return rse

def get_rse_protocol(client, rse_name):
    """
    Get the primary protocol scheme for an RSE.
    
    Args:
        client: Rucio client instance
        rse_name: Name of the RSE
        
    Returns:
        Protocol scheme string or None if not found
    """
    rse = get_rse(client, rse_name)
    if not rse:
        return None
    
    protocols = rse.get('protocols', [])
    if not protocols:
        return None
    
    return protocols[0].get('scheme')

def parse_rule_for_request(rule):
    """
    Extract relevant information from a Rucio rule for creating a request.
    
    Args:
        rule: Rucio rule dict
        
    Returns:
        Dict with rule_id, src_site_name, dst_site_name, priority, scope, name, activity
    """
    return {
        'rule_id': rule['id'],
        'src_site_name': rule.get('source_replica_expression'),
        'dst_site_name': rule.get('rse_expression'),
        'priority': rule.get('priority', 3),
        'scope': rule.get('scope'),
        'name': rule.get('name'),
        'activity': rule.get('activity'),
    }

# Rucio request state of a transfer in flight in FTS. Finished ones are archived
# to the request history, which is kept per RSE pair and in no useful order.
_LIVE_REQUEST_STATES = "S"

def get_fts_job_ids(client, src_rse, dst_rse, rule_id):
    """
    FTS jobs carrying a rule's in-flight transfers between two RSEs.

    Args:
        client: Rucio client instance
        src_rse: Source RSE name, as Rucio knows it
        dst_rse: Destination RSE name, as Rucio knows it
        rule_id: The rule whose jobs to find

    Returns:
        Dict of FTS job id to the FTS server it was submitted to (None if Rucio
        didn't record one)
    """
    jobs = {}
    try:
        for rec in client.list_requests(src_rse=src_rse, dst_rse=dst_rse, request_states=_LIVE_REQUEST_STATES):
            if rec.get("rule_id") == rule_id and rec.get("external_id"):
                jobs[rec["external_id"]] = rec.get("external_host")
    except Exception as e:
        logging.warning(f"Could not list live Rucio requests {src_rse} -> {dst_rse}: {e}")
    return jobs


def get_rule_progress(client, rule_id):
    """
    How far a rule's files have got, from its lock counts.

    Returns:
        Dict with ok, replicating and stuck file counts and updated_at, when Rucio
        last changed the rule (a datetime, None if it didn't say), or None when
        Rucio could not be asked
    """
    try:
        rule = client.get_replication_rule(rule_id)
    except Exception as e:
        logging.warning(f"Could not get Rucio rule {rule_id}: {e}")
        return None
    return {
        "ok": int(rule.get("locks_ok_cnt") or 0),
        "replicating": int(rule.get("locks_replicating_cnt") or 0),
        "stuck": int(rule.get("locks_stuck_cnt") or 0),
        "updated_at": _parse_rucio_time(rule.get("updated_at")),
    }


def _parse_rucio_time(value):
    """A Rucio timestamp as an aware UTC datetime: the client parses most, not all."""
    if value is None or isinstance(value, datetime):
        when = value
    else:
        when = None
        for parse in (lambda v: datetime.strptime(v, _RUCIO_DATE_FORMAT), datetime.fromisoformat):
            try:
                when = parse(str(value))
                break
            except ValueError:
                continue
    if when is not None and when.tzinfo is None:
        when = when.replace(tzinfo=timezone.utc)
    return when
