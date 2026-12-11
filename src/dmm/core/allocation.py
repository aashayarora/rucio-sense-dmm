"""
Core allocation and site management operations.
This module contains all allocation-related logic and SENSE discovery API calls,
extracted from the allocator and sites daemons for better separation of concerns.
"""
import logging
import json
import ast
import ipaddress

from sense.client.address_api import AddressApi
from sense.client.discover_api import DiscoverApi
from sense.client.workflow_combined_api import WorkflowCombinedApi

from dmm.models.site import Site
from dmm.models.mesh import Mesh
from dmm.models.endpoint import Endpoint
from dmm.core.rucio import list_rses, get_rse_protocol
from dmm.core.config import config_get
from dmm.core.sitemap import physical_site_candidates

def _good_response(response):
    if not response:
        return False
    if isinstance(response, dict):
        return not response.get("error")
    if isinstance(response, str):
        return "error" not in response.lower()
    if isinstance(response, (list, tuple)):
        return not any(
            (isinstance(r, dict) and r.get("error")) or (isinstance(r, str) and "error" in r.lower())
            for r in response
        )
    return True

def subnet_pool_name(pool_site):
    """
    Name of the SENSE-O global address pool for a site.

    Pools are per *logical* site: T2_US_UCSD and T2_US_UCSD_Blackhole are one
    physical site with one pool each.

    Args:
        pool_site: Logical site name owning the pool

    Returns:
        SENSE-O address pool name
    """
    return f"RUCIO_Site_BGP_Subnet_Pool-{pool_site}"

def _one_subnet(response, pool_name):
    """
    Unwrap a batch="subnet" allocation down to the single subnet requested.

    AddressApi.allocate_address returns a *list* for batch="subnet", even when
    the netmask asks for exactly one /64. Passing that list on gets it
    stringified by ipaddress.IPv6Network into "['2001:...']", which fails as
    "Only hex digits permitted" and takes the whole request to FAILED.

    Anything other than exactly one entry means SENSE-O answered a different
    question from the one asked, so it raises rather than picking arbitrarily.

    Args:
        response: Raw AddressApi response, a list or a bare string
        pool_name: Pool the allocation came from, for the error message

    Returns:
        Allocated IPv6 subnet string

    Raises:
        ValueError: If the response is empty or holds more than one subnet
    """
    if isinstance(response, str):
        return response
    if isinstance(response, (list, tuple)):
        if len(response) == 1:
            return response[0]
        raise ValueError(
            f"Pool {pool_name} returned {len(response)} subnets for a single "
            f"/64 request, expected exactly 1: {response}"
        )
    raise ValueError(
        f"Pool {pool_name} returned an unexpected allocation of type "
        f"{type(response).__name__}: {response}"
    )

def allocate_address(pool_site, alloc_name, suggested_range=None):
    """
    Allocate an IPv6 address from SENSE-O address pool.

    Args:
        pool_site: Logical site name whose address pool to allocate from
        alloc_name: Alias for the allocation used in SENSE-O (typically rule_id)
        suggested_range: Optional IPv6 subnet (e.g. "2001:48d0:3001:111::/64") to
            request from SENSE-O first.  SENSE-O tries this range before falling back
            to any free subnet in the pool, so passing a known-healthy endpoint's
            ip_range here steers allocation toward that endpoint without mandating it.
            Must lie within the pool's configured range; None means no preference.

    Returns:
        Allocated IPv6 address string

    Raises:
        RuntimeError: If allocation fails, with pool name and rule_id in the message
    """
    address_api = AddressApi()
    pool_name = subnet_pool_name(pool_site)
    alloc_type = "IPv6"
    try:
        hint = f", suggestedRange={suggested_range}" if suggested_range else ""
        logging.debug(
            f"Getting IPv6 allocation from pool {pool_name} for {alloc_name} "
            f"(type={alloc_type}, netmask=/64, batch=subnet{hint})"
        )
        kwargs = dict(netmask="/64", batch="subnet")
        if suggested_range:
            kwargs["suggested_range"] = suggested_range
        response = address_api.allocate_address(pool_name, alloc_type, alloc_name, **kwargs)
        logging.info(f"Got allocation: {response} from pool {pool_name}")
        return _one_subnet(response, pool_name)
    except Exception as e:
        logging.error(f"allocate_address: {str(e)}")
        try:
            address_api.free_address(pool_name, name=alloc_name)
        except Exception as cleanup_err:
            logging.error(
                f"allocate_address cleanup failed for pool={pool_name}, alloc_name={alloc_name}: {cleanup_err}",
                exc_info=True,
            )
        raise RuntimeError(
            f"SENSE-O address allocation failed for pool {pool_name} "
            f"(rule_id={alloc_name}): {e}"
        ) from e

def free_address(pool_site, alloc_name):
    """
    Free an IPv6 address allocation from SENSE-O.

    Must be called with the logical site whose pool the address was allocated
    from, not the physical site - see Request.src_pool_site.

    Args:
        pool_site: Logical site name whose address pool holds the allocation
        alloc_name: Alias for the allocation to free

    Returns:
        True if successful

    Raises:
        ValueError: If freeing fails
    """
    try:
        logging.debug(f"Freeing IPv6 allocation {alloc_name}")
        address_api = AddressApi()
        pool_name = subnet_pool_name(pool_site)
        response = address_api.free_address(pool_name, name=alloc_name)
        logging.debug(f"SENSE free_address response for {alloc_name}: {json.dumps(response, default=str)}")
        logging.info(f"Allocation {alloc_name} freed from pool {pool_name}")
        return True
    except Exception as e:
        logging.error(f"free_address: {str(e)}")
        raise ValueError(f"Freeing allocation failed for pool {subnet_pool_name(pool_site)} and {alloc_name}")

def affiliate_endpoints(sense_uuid, src_pool_site, dst_pool_site, rule_id,
                        sense_src_uri, sense_dst_uri):
    """
    Affiliate endpoints with a SENSE instance.

    Args:
        sense_uuid: SENSE instance UUID
        src_pool_site: Logical site name whose pool holds the source allocation
        dst_pool_site: Logical site name whose pool holds the destination allocation
        rule_id: Rule ID used as alias for the affiliation in SENSE-O
        sense_src_uri: SENSE source URI
        sense_dst_uri: SENSE destination URI

    Raises:
        Exception: If affiliation fails
    """
    address_api = AddressApi()

    try:
        src_pool_name = subnet_pool_name(src_pool_site)
        logging.debug(f"Affiliating allocation {rule_id} with SENSE instance {sense_uuid} in address pool {src_pool_name}, uri={sense_src_uri}")
        response = address_api.affiliate_address(pool=src_pool_name, uri=sense_src_uri, name=rule_id)
        logging.debug(f"SENSE affiliate_address response for {rule_id} in {src_pool_name}: {json.dumps(response, default=str)}")
        response = address_api.expire_address(pool=src_pool_name, expire=-1, name=rule_id)
        logging.debug(f"SENSE expire_address response for {rule_id} in {src_pool_name}: {json.dumps(response, default=str)}")

        dst_pool_name = subnet_pool_name(dst_pool_site)
        logging.debug(f"Affiliating allocation {rule_id} with SENSE instance {sense_uuid} in address pool {dst_pool_name}, uri={sense_dst_uri}")
        response = address_api.affiliate_address(pool=dst_pool_name, uri=sense_dst_uri, name=rule_id)
        logging.debug(f"SENSE affiliate_address response for {rule_id} in {dst_pool_name}: {json.dumps(response, default=str)}")
        response = address_api.expire_address(pool=dst_pool_name, expire=-1, name=rule_id)
        logging.debug(f"SENSE expire_address response for {rule_id} in {dst_pool_name}: {json.dumps(response, default=str)}")
        
        logging.info(f"Successfully affiliated endpoints for SENSE instance {sense_uuid}")
    except Exception as e:
        logging.error(f"Failed to affiliate endpoints for SENSE instance {sense_uuid}: {e}", exc_info=True)
        raise

def format_ipv6_compressed(ip_range):
    """
    Format an IPv6 range to compressed notation.
    
    Args:
        ip_range: IPv6 range string
        
    Returns:
        Compressed IPv6 network string
    """
    return ipaddress.IPv6Network(ip_range).compressed

def get_site_uris(site_name):
    """
    Get the full URI and root URI for a given site from SENSE.
    
    Args:
        site_name: Name of the site
        
    Returns:
        Tuple of (full_uri, root_uri)
        
    Raises:
        ValueError: If discovery fails
    """
    try:
        discover_api = DiscoverApi()
        response = discover_api.discover_lookup_name_get(site_name, search="metadata", type="/sitename")
        logging.debug(f"SENSE discover lookup for {site_name}: {json.dumps(response, default=str)}")
        if not _good_response(response) or not response["results"]:
            raise ValueError(f"Discover query failed for {site_name}")
        matched_results = [result for result in response["results"] if site_name in result["name/tag/value"]]
        if not matched_results:
            raise ValueError(f"No results matched for {site_name}")
        full_uri = matched_results[0]["resource"]
        root_uri = discover_api.discover_lookup_rooturi_get(full_uri)
        if not _good_response(root_uri):
            raise ValueError(f"Discover query failed for {full_uri}")
        logging.debug(f"Got URI: {root_uri} for {site_name}")
        return full_uri, root_uri
    except Exception as e:
        logging.error(f"get_site_uris: {str(e)}")
        raise ValueError(f"Getting URI failed for {site_name}")

_SENSE_SITES_MANIFEST = {
    "Sites": [
        {
            "sitename": "?sitename?",
            "apiroot": "?webdomain?",
            "sparql-ext": "SELECT DISTINCT ?sitename ?webdomain WHERE { ?site nml:hasService ?md_svc .  ?md_svc mrs:hasNetworkAttribute ?sn .  ?sn mrs:tag '/sitename' .  ?sn mrs:value ?sitename .  ?md_svc mrs:hasNetworkAddress ?wd .  ?wd mrs:type 'metadata:webdomain' .  ?wd mrs:value ?webdomain .  }",
            "required": "true",
        }
    ]
}

def list_sense_sites():
    """
    The /sitename of every site in SENSE-O's model, from one manifest query.

    Returns:
        Set of site names

    Raises:
        ValueError: If SENSE-O gives no usable answer
    """
    try:
        response = WorkflowCombinedApi().manifest_create(json.dumps(_SENSE_SITES_MANIFEST))
    except Exception as e:
        raise ValueError(f"SENSE site manifest failed: {e}") from e
    logging.debug(f"SENSE site manifest: {json.dumps(response, default=str)}")
    if not isinstance(response, dict) or not response.get("jsonTemplate"):
        raise ValueError(f"Invalid response from SENSE site manifest: {response}")

    template = response["jsonTemplate"]
    if isinstance(template, str):
        template = json.loads(template)
    sites = template.get("Sites") or []
    if isinstance(sites, dict):
        sites = [sites]
    names = {
        str(site["sitename"]).strip()
        for site in sites
        if isinstance(site, dict) and site.get("sitename") and not str(site["sitename"]).startswith("?")
    }
    if not names:
        raise ValueError(f"SENSE site manifest listed no sites: {response}")
    return names

def get_site_info(root_uri):
    """
    Get site info for a given root URI from SENSE.
    
    Args:
        root_uri: Root URI of the site
        
    Returns:
        Site info dict containing domain_uri, domain_url, peer_points, etc.
        
    Raises:
        ValueError: If query fails
    """
    try:
        discover_api = DiscoverApi()
        site_info = discover_api.discover_domain_id_get(root_uri)
        logging.debug(f"SENSE domain info for {root_uri}: {json.dumps(site_info, default=str)}")
        if not _good_response(site_info):
            raise ValueError(f"Site Info Query Failed for {root_uri}")
        return site_info
    except Exception as e:
        logging.error(f"Error occurred while getting site info for {root_uri}: {str(e)}")
        raise

def _parse_vlan_range(vlan_range):
    """
    Parse a VLAN range string ("100-200", "100,101", "100") into (start, end).
    Returns (None, None) if the string can't be parsed.
    """
    value = str(vlan_range).strip()
    try:
        if "-" in value:
            start, end = map(int, value.split("-"))
            return start, end
        if "," in value:
            values = [int(v) for v in value.split(",")]
            return min(values), max(values)
        return int(value), int(value)
    except ValueError:
        return None, None

def _vlan_in_pool(vlan, pool):
    """Check whether a VLAN id falls inside a pool string like "3600-3619,3700"."""
    for token in str(pool).split(","):
        token = token.strip()
        try:
            if "-" in token:
                lo, hi = map(int, token.split("-"))
            else:
                lo = hi = int(token)
        except ValueError:
            continue
        if lo <= vlan <= hi:
            return True
    return False

def _port_capacity(peer_point):
    """A peer point's port capacity in Mbps, or None if SENSE didn't give a number."""
    try:
        return int(peer_point.get("port_capacity"))
    except (TypeError, ValueError):
        return None

def _pool_has_vlans(pool):
    """Whether a VLAN pool string ("3600-3619,3700") names any VLAN at all ("n/a" doesn't)."""
    return any(token.strip().split("-")[0].isdigit() for token in str(pool).split(","))

def _wan_peer_points(site_info):
    """
    The site's peer points a SENSE circuit can leave the site through: the peer is
    outside the site's own domain, and offers a VLAN pool.

    Sites also list ports that can't: SDSC lists 100G ports to its own k8s nodes
    ahead of its 760G uplink (peer_uri inside nrp-nautilus.io), and Caltech lists a
    port to its old ultralight.org domain; both have peer_vlan_pool "n/a". Those say
    nothing about WAN capacity. If no peer point qualifies, every one is used.
    """
    peer_points = [pp for pp in (site_info.get("peer_points") or []) if _port_capacity(pp) is not None]
    domain_uri = site_info.get("domain_uri") or ""
    wan = [
        pp for pp in peer_points
        if _pool_has_vlans(pp.get("peer_vlan_pool"))
        and not (domain_uri and str(pp.get("peer_uri") or "").startswith(domain_uri + ":"))
    ]
    if peer_points and not wan:
        logging.warning(f"No peer point of {domain_uri or 'site'} leads out of it, using all {len(peer_points)}")
        return peer_points
    return wan

def get_link_capacity(site_info, vlan_range):
    """
    Get one site's WAN capacity for a VLAN range.

    Only peer points that leave the site's domain count. Of those, the ones whose
    peer_vlan_pool holds the VLAN range are used (all of them for "any", or if none
    holds it), and the largest port capacity among them is returned.

    Args:
        site_info: Site info dict from get_site_info
        vlan_range: VLAN range string (e.g., "100-200", "100,101", "100", or "any")

    Returns:
        Link capacity in Mbps
    """
    peer_points = _wan_peer_points(site_info)
    if not peer_points:
        raise ValueError("No peer points found in site info")

    if vlan_range != "any":
        vlan_range_start, vlan_range_end = _parse_vlan_range(vlan_range)
        if vlan_range_start is not None:
            matching = [
                pp for pp in peer_points
                if _vlan_in_pool(vlan_range_start, pp.get("peer_vlan_pool", ""))
                and _vlan_in_pool(vlan_range_end, pp.get("peer_vlan_pool", ""))
            ]
            if matching:
                peer_points = matching
            else:
                logging.debug(f"No peer point holds vlan range {vlan_range}, using all WAN peer points")

    port_capacity = max(_port_capacity(pp) for pp in peer_points)
    logging.debug(f"Using port capacity {port_capacity} for vlan range {vlan_range}")
    return port_capacity

def get_pair_link_capacity(site_info_a, site_info_b, vlan_range):
    """Capacity of the link between two sites: the smaller of their WAN capacities, in Mbps."""
    return min(get_link_capacity(site_info_a, vlan_range), get_link_capacity(site_info_b, vlan_range))

def get_endpoints_for_site(sense_uri, site_name):
    """
    Get the endpoints (IP ranges and hostnames) for a given site from SENSE.
    
    Args:
        sense_uri: SENSE URI of the site
        site_name: Name of the site (used for metadata tag determination)
        
    Returns:
        Dict mapping IP ranges to hostnames
        
    Raises:
        ValueError: If query fails or no endpoints found
    """
    if not sense_uri:
        logging.warning(f"Site {site_name} has no SENSE URI, skipping endpoint discovery")
        return {}
    
    try:
        logging.info(f"Getting list of endpoints for {sense_uri}")
        workflow_api = WorkflowCombinedApi()
        
        # Metadata tag to query from SENSE-O for this site's endpoint hostnames.
        # Defaults to "/xrootd"; override per site in dmm.cfg [sense-metadata-tags].
        # Example: T1_US_FNAL = /xrootd6
        metadata_tag = config_get("sense-metadata-tags", site_name, default="/xrootd")
        
        manifest_json = {
            "Metadata": "?metadata?",
            "sparql-ext": f"SELECT ?metadata WHERE {{ ?site nml:hasService ?md_svc. ?md_svc mrs:hasNetworkAttribute ?dir_xrootd. ?dir_xrootd mrs:type 'metadata:directory'. ?dir_xrootd mrs:tag '{metadata_tag}'. ?dir_xrootd mrs:value ?metadata.  FILTER regex(str(?site), '{sense_uri}') }} LIMIT 1",
            "required": "true"
        }
        
        logging.debug(f"SENSE manifest request for {sense_uri}: {json.dumps(manifest_json)}")
        response = workflow_api.manifest_create(json.dumps(manifest_json))
        logging.debug(f"SENSE manifest response for {sense_uri}: {json.dumps(response, default=str)}")
        if not response or "jsonTemplate" not in response:
            raise ValueError(f"Invalid response from SENSE manifest creation: {response}")
            
        metadata = json.loads(response["jsonTemplate"])
        
        if "Metadata" not in metadata:
            logging.warning(f"No Metadata field in response for {sense_uri}")
            return {}

        raw_metadata = metadata["Metadata"]
        if isinstance(raw_metadata, dict):
            endpoint_list = raw_metadata
        else:
            try:
                endpoint_list = json.loads(raw_metadata)
            except json.JSONDecodeError:
                endpoint_list = ast.literal_eval(raw_metadata)
        if not endpoint_list:
            logging.warning(f"Empty endpoint list for {sense_uri}")
            return {}
        
        return endpoint_list
        
    except Exception as e:
        # Logged once, by whoever gives up on the site.
        raise ValueError(f"Getting list of endpoints failed for {sense_uri}: {e}") from e

def refresh_all_sites(rucio_client, session):
    """
    Refresh the Rucio sites that SENSE-O knows, from Rucio and SENSE.
    This is a high-level function that can be called from the frontend API.

    Only RSEs that resolve to a site in SENSE-O's model are refreshed; the rest
    cost no SENSE calls.

    Args:
        rucio_client: Rucio client instance
        session: Database session

    Returns:
        List of Rucio site names that map to a SENSE site

    Raises:
        ValueError: If SENSE-O can't list its sites
    """
    sense_sites = list_sense_sites()
    rse_names = [i['rse'] for i in list_rses(rucio_client)]
    matched = {}
    for rse_name in rse_names:
        physical_name = _resolve_physical_site_name(rse_name, sense_sites, session)
        if physical_name:
            matched[rse_name] = physical_name
    logging.info(
        f"{len(matched)} of {len(rse_names)} Rucio sites are SENSE sites: "
        + ", ".join(f"{r}->{p}" if r != p else r for r, p in matched.items())
    )

    site_objs = []
    refreshed = {}  # physical site name -> Rucio site name that refreshed it
    for rse_name, physical_name in matched.items():
        try:
            if physical_name in refreshed:
                logging.debug(
                    f"Physical site {physical_name} already refreshed this cycle "
                    f"(via {refreshed[physical_name]}), skipping {rse_name}"
                )
                continue

            site_ = _get_or_create_site(physical_name, session)
            site_objs.append(site_)
            refreshed[physical_name] = rse_name
            _add_endpoints_for_site(site_, rucio_client, session, rse_name=rse_name)
        except Exception as e:
            # SENSE and Rucio failures arrive as ValueErrors that say what failed;
            # anything else is a bug, which the traceback locates.
            logging.error(
                f"Error occurred in refresh_sites for site {rse_name}: {str(e)}",
                exc_info=not isinstance(e, ValueError),
            )

    _ensure_mesh_links(site_objs, session, config_get)

    return list(matched)

def _resolve_physical_site_name(rse_name, sense_sites, session):
    """
    Resolve a Rucio (logical) site name to the SENSE site it belongs to.

    Candidates come from physical_site_candidates, so [site-aliases] entries and
    _ExtName suffixes both apply, most specific first. A candidate that is a
    known site SENSE-O no longer lists stops the search, so an existing site is
    never folded into a shorter name.

    Args:
        rse_name: Rucio site name
        sense_sites: Site names in SENSE-O's model
        session: Database session

    Returns:
        Physical site name, or None if the RSE is not a SENSE site
    """
    for candidate in physical_site_candidates(rse_name):
        if candidate in sense_sites:
            return candidate
        if Site.get_by_name(name=candidate, session=session, use_lock=False):
            logging.warning(f"Rucio site {rse_name} maps to known site {candidate}, which SENSE-O no longer lists")
            return None
    alias = config_get("site-aliases", rse_name, default="").strip()
    if alias:
        logging.warning(f"[site-aliases] maps {rse_name} to {alias}, which SENSE-O does not list")
    return None

def _get_or_create_site(site_name, session):
    """
    Get existing site or create new one with SENSE URIs.

    Args:
        site_name: Name of the site
        session: Database session

    Returns:
        Site object
    """

    site_exists = Site.get_by_name(name=site_name, session=session, use_lock=False)
    if site_exists:
        logging.debug(f"Site {site_name} already exists in database")
        return site_exists
    
    logging.info(f"Site {site_name} not found in database, adding...")
    try:
        full_uri, root_uri = get_site_uris(site_name)
        site_info = get_site_info(root_uri)
        sense_uri = site_info["domain_uri"]
        query_url = site_info["domain_url"]
        site_ = Site(name=site_name, sense_uri=sense_uri, query_url=query_url)
        site_.save(session=session)
        logging.info(f"Site {site_name} added to database")
        return site_
    except Exception as e:
        logging.error(f"Error occurred while adding site {site_name}: {str(e)}")
        raise

def _ensure_mesh_links(site_objs, session, config_get_func):
    """
    Create missing mesh links between every pair of known sites, and bring the
    capacity of existing ones in line with SENSE. Done as a separate pass over all
    pairs (rather than only when a site is first created) so that a site added to
    Rucio later still gets linked to every existing site, regardless of the order
    the sites are processed in.

    A link's capacity is the smaller of the two sites' WAN capacities. An existing
    link keeps its VLAN range, since live circuits were built on it.

    A site SENSE can't give a WAN capacity for (its lookup fails, or it lists no
    peer points) is reported once, and its existing links keep their capacity.
    """
    site_info_cache = {}

    def site_info_for(site_):
        """The site's SENSE info, or None if it has no usable WAN capacity."""
        if site_.name not in site_info_cache:
            site_info = None
            try:
                _, root_uri = get_site_uris(site_.name)
                site_info = get_site_info(root_uri)
                if not any(_port_capacity(pp) is not None for pp in site_info.get("peer_points") or []):
                    raise ValueError("SENSE lists no peer points with a port capacity for it")
            except Exception as e:
                logging.warning(
                    f"Cannot read the WAN capacity of {site_.name} from SENSE: {e}; "
                    f"its existing mesh links keep their capacity"
                )
                site_info = None
            site_info_cache[site_.name] = site_info
        return site_info_cache[site_.name]

    for i, site_a in enumerate(site_objs):
        for site_b in site_objs[i + 1:]:
            try:
                mesh = Mesh.get_by_sites(site_a, site_b, session=session, use_lock=False)
                info_a, info_b = site_info_for(site_a), site_info_for(site_b)
                if info_a is None or info_b is None:
                    if mesh is None:
                        logging.error(
                            f"Cannot create mesh link {site_a.name}-{site_b.name}: "
                            f"no WAN capacity from SENSE for {site_a.name if info_a is None else site_b.name}"
                        )
                    continue
                vlan_range = (mesh.vlan_range if mesh else None) or \
                    _get_vlan_range_for_pair(site_a, site_b, config_get_func)
                link_capacity = get_pair_link_capacity(info_a, info_b, vlan_range)
                if mesh is None:
                    mesh = Mesh(site1=site_a, site2=site_b, vlan_range=vlan_range, link_capacity_mbps=link_capacity)
                    mesh.save(session=session)
                    logging.info(f"Created mesh link {site_a.name}-{site_b.name} (vlan={vlan_range}, capacity={link_capacity} Mbps)")
                elif mesh.link_capacity_mbps != link_capacity:
                    logging.info(
                        f"Mesh link {site_a.name}-{site_b.name} capacity "
                        f"{mesh.link_capacity_mbps} -> {link_capacity} Mbps (vlan={vlan_range})"
                    )
                    mesh.update({"link_capacity_mbps": link_capacity}, session=session)
            except Exception as e:
                logging.error(f"Failed to create or update mesh link between {site_a.name} and {site_b.name}: {str(e)}")

def _get_vlan_range_for_pair(site_obj, site_, config_get_func):
    """Get VLAN range for a site pair."""
    vlan_range = config_get_func("vlan-ranges", f"{site_obj.name}-{site_.name}", default="any")
    if vlan_range == "any":
        vlan_range = config_get_func("vlan-ranges", f"{site_.name}-{site_obj.name}", default="any")
    logging.debug(f"Using vlan range {vlan_range} for {site_obj.name} and {site_.name}")
    return vlan_range

def _add_endpoints_for_site(site_, rucio_client, session, rse_name=None):
    """
    Sync endpoints for a site from SENSE metadata.

    Adds new endpoints, updates hostnames of existing ones, and removes any
    endpoint whose ip_range is no longer present in SENSE-O's response (stale
    endpoint pruning).  A stale endpoint that is currently allocated to an active
    request is not deleted — it is left in place and a warning is logged so an
    operator can investigate.

    Endpoints belong to the physical site, but the protocol has to be read from
    a Rucio RSE - the physical site name is not necessarily one itself.

    Args:
        site_: Site object (physical site)
        rucio_client: Rucio client instance
        session: Database session
        rse_name: Rucio site name to read the protocol from (defaults to the site name)
    """
    rse_name = rse_name or site_.name
    # Failures propagate to refresh_all_sites, which logs them once per site.
    if not site_.sense_uri:
        logging.warning(f"Site {site_.name} has no SENSE URI, skipping endpoint creation")
        return

    endpoint_list = get_endpoints_for_site(site_.sense_uri, site_.name)
    if not endpoint_list:
        logging.warning(f"No endpoints found for {site_.name}")
        return

    logging.info(f"Getting protocol for the registered endpoints for {rse_name}")
    protocol = get_rse_protocol(rucio_client, rse_name)
    if not protocol:
        raise ValueError(f"No protocol found for RSE {rse_name}")

    sense_ranges = set()
    endpoints_added = 0
    endpoints_updated = 0
    for iprange, hostname in endpoint_list.items():
        try:
            iprange_compressed = format_ipv6_compressed(iprange)
            sense_ranges.add(iprange_compressed)
            existing = Endpoint.get_by_ip_range(ip_range=iprange_compressed, session=session, use_lock=False)
            if existing is None:
                new_endpoint = Endpoint(
                    site=site_,
                    protocol=protocol,
                    ip_range=iprange_compressed,
                    hostname=hostname,
                    is_allocated=False
                )
                new_endpoint.save(session=session)
                endpoints_added += 1
            else:
                if existing.hostname != hostname:
                    logging.info(
                        f"Endpoint {iprange_compressed} ({site_.name}) hostname updated: "
                        f"{existing.hostname!r} -> {hostname!r}"
                    )
                    existing.hostname = hostname
                    session.add(existing)
                    endpoints_updated += 1
                else:
                    logging.debug(f"Endpoint {iprange_compressed} already exists, skipping")
        except Exception as endpoint_err:
            logging.error(f"Failed to add endpoint {iprange} for site {site_.name}: {endpoint_err}")
            continue

    endpoints_removed = 0
    for existing_ep in Endpoint.get_by_site(site_name=site_.name, session=session, use_lock=False):
        if existing_ep.ip_range not in sense_ranges:
            if existing_ep.is_allocated:
                logging.warning(
                    f"Endpoint {existing_ep.ip_range} ({site_.name}) is no longer in the SENSE-O "
                    f"pool but is currently allocated — leaving it until released"
                )
            else:
                logging.info(
                    f"Removing stale endpoint {existing_ep.ip_range} ({site_.name}): "
                    f"no longer in SENSE-O pool"
                )
                session.delete(existing_ep)
                endpoints_removed += 1

    logging.info(
        f"Endpoints for {site_.name}: {endpoints_added} added, {endpoints_updated} updated, "
        f"{endpoints_removed} removed"
    )
