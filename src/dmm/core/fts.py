import logging
import json
import os
import requests
import urllib

from dmm.core.config import config_get, config_get_bool, config_get_float


_DEFAULT_CA_PATH = "/etc/grid-security/certificates/"
_CONNECT_TIMEOUT = 5
_MAX_QUERY_BYTES = 10 * 1024 * 1024


def stream_adjustment_enabled():
    return config_get_bool("fts", "enabled", default=False)


def check_fts_config():
    """
    Raise at startup if stream adjustment is on without what talking to FTS needs:
    its endpoint, a readable client certificate and key, and the CA directory.
    Reading jobs for the API (core/fts_jobs.py) needs the same settings but is
    checked per request, so with it off none of these are required at startup.
    """
    missing = [key for key in ("fts_host", "cert", "key") if not config_get("fts", key, default=None)]
    if missing:
        raise RuntimeError(f"[fts] enabled is on but [fts] has no {', '.join(missing)}")
    unreadable = [path for path in (config_get("fts", "cert"), config_get("fts", "key")) if not os.access(path, os.R_OK)]
    if unreadable:
        raise RuntimeError(f"[fts] enabled is on but cannot read {', '.join(unreadable)}")
    if not os.path.isdir(fts_ca_path()):
        raise RuntimeError(f"[fts] enabled is on but [fts] ca_path {fts_ca_path()} is not a directory")


def fts_ca_path():
    return config_get("fts", "ca_path", default=_DEFAULT_CA_PATH)


class FTSQueryError(Exception):
    """A read from FTS that failed. `code` is one of unreachable, timeout, auth, not_found, too_large, bad_response."""

    def __init__(self, code, message):
        super().__init__(message)
        self.code = code
        self.message = message


def fts_query_configured():
    """Reading from FTS needs the same host, certificate and key as changing its config, but not [fts] enabled."""
    return all(config_get("fts", key, default=None) for key in ("fts_host", "cert", "key"))


class FTSClient:
    def __init__(self):
        self.fts_host = config_get("fts", "fts_host")
        self.cert = (config_get("fts", "cert"), config_get("fts", "key"))
        self.capath = fts_ca_path()
        self.headers = {
            "Content-Type": "application/json",
            "Accept": "application/json"
        }
    
    def _send_post(self, endpoint, data):
        logging.debug(f"FTS POST {self.fts_host}{endpoint}: {data}")
        try:
            response = requests.post(
                self.fts_host + endpoint,
                headers=self.headers,
                cert=self.cert,
                verify=self.capath,
                data=data,
                timeout=15,
            )
            logging.debug(f"FTS POST {endpoint} response {response.status_code}: {response.text}")
            success = response.status_code in [200, 201]
            if success:
                logging.info(f"FTS config modified successfully for {endpoint}")
            else:
                logging.warning(f"FTS config modification returned status {response.status_code}: {response.text}")
            return success
        except requests.RequestException as e:
            logging.error(f"Error while modifying FTS config for {endpoint}: {e}", exc_info=True)
            return False
    
    def get_json(self, endpoint, params=None, max_bytes=_MAX_QUERY_BYTES):
        """
        GET a JSON document from FTS, read-only and bounded in time and size.

        Raises FTSQueryError rather than returning a falsy value, so a failed
        read can never be mistaken for an empty answer.
        """
        timeout = (_CONNECT_TIMEOUT, config_get_float("fts", "query_timeout", default=10.0))
        try:
            with requests.get(
                self.fts_host + endpoint,
                params=params,
                headers=self.headers,
                cert=self.cert,
                verify=self.capath,
                timeout=timeout,
                stream=True,
            ) as response:
                if response.status_code == 404:
                    raise FTSQueryError("not_found", f"FTS has no {endpoint}")
                if response.status_code in (401, 403):
                    raise FTSQueryError("auth", f"FTS refused DMM's certificate for {endpoint} ({response.status_code})")
                if response.status_code != 200:
                    raise FTSQueryError("bad_response", f"FTS answered {response.status_code} for {endpoint}")
                body = b""
                for chunk in response.iter_content(chunk_size=65536):
                    body += chunk
                    if len(body) > max_bytes:
                        raise FTSQueryError("too_large", f"FTS answer for {endpoint} is over {max_bytes} bytes")
        except requests.Timeout:
            raise FTSQueryError("timeout", f"FTS did not answer {endpoint} within {timeout[1]:g}s")
        except requests.RequestException as e:
            raise FTSQueryError("unreachable", f"Could not reach FTS at {self.fts_host}: {type(e).__name__}")
        try:
            return json.loads(body)
        except ValueError:
            raise FTSQueryError("bad_response", f"FTS answer for {endpoint} is not JSON")

    def _send_delete(self, endpoint, params=None):
        logging.debug(f"FTS DELETE {self.fts_host}{endpoint} params={params}")
        try:
            response = requests.delete(
                self.fts_host + endpoint,
                params=params,
                headers=self.headers,
                cert=self.cert,
                verify=self.capath,
                timeout=15,
            )
            logging.debug(f"FTS DELETE {endpoint} params={params} response {response.status_code}: {response.text}")
            success = response.status_code in [200, 201, 204]
            if not success:
                logging.warning(f"FTS deletion returned status {response.status_code}: {response.text}")
            return success
        except requests.RequestException as e:
            logging.error(f"Error while deleting FTS config for {endpoint}: {e}", exc_info=True)
            return False


def get_endpoint_urls(src_endpoint, dst_endpoint):
    src_url_no_port = src_endpoint.protocol + "://" + src_endpoint.hostname.split(":")[0]
    dst_url_no_port = dst_endpoint.protocol + "://" + dst_endpoint.hostname.split(":")[0]
    return src_url_no_port, dst_url_no_port


def build_link_config_data(src_url, dst_url, max_active, min_active):
    return json.dumps({
        "symbolicname": "-".join([src_url, dst_url]),
        "source": src_url,
        "destination": dst_url,
        "max_active": max_active,
        "min_active": min_active,
        "nostreams": 0,
        "optimizer_mode": 0,
        "no_delegation": False,
        "tcp_buffer_size": 0
    })


def build_se_config_data(src_url, dst_url, max_inbound, max_outbound):
    return json.dumps({
        src_url: {
            "se_info": {
                "inbound_max_active": None,
                "inbound_max_throughput": None,
                "outbound_max_active": max_outbound,
                "outbound_max_throughput": None,
                "udt": None,
                "ipv6": None,
                "se_metadata": None,
                "site": None,
                "debug_level": None,
                "eviction": None
            }
        },
        dst_url: {
            "se_info": {
                "inbound_max_active": max_inbound,
                "inbound_max_throughput": None,
                "outbound_max_active": None,
                "outbound_max_throughput": None,
                "udt": None,
                "ipv6": None,
                "se_metadata": None,
                "site": None,
                "debug_level": None,
                "eviction": None
            }
        }
    })


def modify_link_config(src_endpoint, dst_endpoint, max_active, min_active):
    client = FTSClient()
    src_url, dst_url = get_endpoint_urls(src_endpoint, dst_endpoint)
    data = build_link_config_data(src_url, dst_url, max_active, min_active)
    return client._send_post("/config/links", data)


def delete_link_config(src_endpoint, dst_endpoint):
    client = FTSClient()
    src_url, dst_url = get_endpoint_urls(src_endpoint, dst_endpoint)
    # Encoded twice: the httpd in front of FTS returns 404 for any %2F in the
    # path, and FTS unquotes the name itself.
    link_name = urllib.parse.quote("-".join([src_url, dst_url]), safe="")
    return client._send_delete(f"/config/links/{urllib.parse.quote(link_name, safe='')}")


def modify_se_config(src_endpoint, dst_endpoint, max_inbound, max_outbound):
    client = FTSClient()
    src_url, dst_url = get_endpoint_urls(src_endpoint, dst_endpoint)
    data = build_se_config_data(src_url, dst_url, max_inbound, max_outbound)
    return client._send_post("/config/se", data)


def delete_se_config(src_endpoint, dst_endpoint):
    client = FTSClient()
    src_url, dst_url = get_endpoint_urls(src_endpoint, dst_endpoint)

    # FTS takes the SE as a query parameter, not a path segment.
    success_src = client._send_delete("/config/se", params={"se": src_url})
    success_dst = client._send_delete("/config/se", params={"se": dst_url})

    return success_src and success_dst


def modify_fts_config(src_endpoint, dst_endpoint, streams):
    link_modified = modify_link_config(src_endpoint, dst_endpoint, max_active=streams, min_active=streams)
    se_modified = modify_se_config(src_endpoint, dst_endpoint, max_inbound=streams, max_outbound=streams)
    return link_modified and se_modified


def delete_fts_config(src_endpoint, dst_endpoint):
    link_deleted = delete_link_config(src_endpoint, dst_endpoint)
    se_deleted = delete_se_config(src_endpoint, dst_endpoint)
    return link_deleted and se_deleted

