import json

import pytest
import requests
from sqlmodel import select
from fastapi.testclient import TestClient

from dmm.api.frontend import api
from dmm.core import fts_jobs
from dmm.core.fts import FTSClient, FTSQueryError
from dmm.db.session import get_session
from dmm.models.request import Request

HOST = "https://fts.test:8446"
JOB = "11111111-2222-3333-4444-555555555555"
JOB2 = "66666666-7777-8888-9999-000000000000"

FILES = [
    {"file_id": 1, "file_state": "FINISHED", "filesize": 10_000_000, "retry": 0, "reason": "",
     "start_time": "2026-01-01T10:00:00", "finish_time": "2026-01-01T10:00:10", "source_surl": "s1", "dest_surl": "d1"},
    {"file_id": 2, "file_state": "FINISHED", "filesize": 30_000_000, "retry": 1, "reason": "",
     "start_time": "2026-01-01T10:00:05", "finish_time": "2026-01-01T10:00:20", "source_surl": "s2", "dest_surl": "d2"},
    {"file_id": 3, "file_state": "FAILED", "filesize": 20_000_000, "retry": 3, "reason": "TRANSFER timeout",
     "start_time": None, "finish_time": None, "source_surl": "s3", "dest_surl": "d3"},
    {"file_id": 4, "file_state": "ACTIVE", "filesize": 40_000_000, "retry": 0, "reason": "",
     "start_time": "2026-01-01T10:00:30", "finish_time": None, "source_surl": "s4", "dest_surl": "d4"},
]
JOB_BODY = {
    "job_id": JOB, "job_state": "ACTIVE", "source_se": "root://a.test", "dest_se": "root://b.test",
    "submit_time": "2026-01-01T09:59:00", "job_finished": None, "reason": None, "files": FILES,
}


class FakeResponse:
    def __init__(self, status=200, body=None, raw=None):
        self.status_code = status
        self._raw = raw if raw is not None else json.dumps(body).encode()

    def iter_content(self, chunk_size=1):
        for i in range(0, len(self._raw), chunk_size):
            yield self._raw[i:i + chunk_size]

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


@pytest.fixture(autouse=True)
def clean():
    fts_jobs._cache.clear()
    with get_session() as session:
        for req in session.exec(select(Request)).all():
            session.delete(req)
        session.commit()


@pytest.fixture
def fts(monkeypatch):
    """Replace requests.get; the test sets fts.handler(url, **kw) -> FakeResponse or raises."""
    calls = []

    class Fake:
        handler = staticmethod(lambda url, **kw: FakeResponse(body=JOB_BODY))

    def get(url, **kw):
        calls.append((url, kw))
        return Fake.handler(url, **kw)

    monkeypatch.setattr(requests, "get", get)
    Fake.calls = calls
    return Fake


@pytest.fixture
def client():
    return TestClient(api)


def add_request(rule_id="rule1", jobs=None):
    with get_session() as session:
        session.add(Request(rule_id=rule_id, transfer_status="PROVISIONED", fts_jobs=jobs))
        session.commit()


def test_summarize_counts_bytes_throughput_errors():
    out = fts_jobs.summarize(JOB, HOST, {k: v for k, v in JOB_BODY.items() if k != "files"}, FILES)
    assert out["files"] == {"total": 4, "by_state": {"FINISHED": 2, "FAILED": 1, "ACTIVE": 1}}
    assert out["bytes"] == {"done": 40_000_000, "total": 100_000_000}
    # 40 MB over 10:00:00 -> 10:00:20
    assert out["throughput_mbps"] == 16.0
    assert out["retries"] == {"total": 4, "files_retried": 2}
    assert out["errors"] == [{"reason": "TRANSFER timeout", "count": 1}]
    assert out["submit_time"] == "2026-01-01T09:59:00Z"
    assert out["monitor_url"] == f"https://fts.test:8449/fts3/ftsmon/#/job/{JOB}"


def test_summarize_without_files_is_none_not_zero():
    out = fts_jobs.summarize(JOB, HOST, {"job_state": "SUBMITTED"}, None)
    assert out["files"] is None and out["bytes"] is None and out["errors"] is None and out["retries"] is None


def test_summarize_unknown_size_is_none():
    files = [{"file_state": "FINISHED", "filesize": None}, {"file_state": "ACTIVE", "filesize": 5}]
    out = fts_jobs.summarize(JOB, HOST, {}, files)
    assert out["bytes"] == {"done": None, "total": None}
    assert out["throughput_mbps"] is None


def test_get_json_errors(fts):
    c = FTSClient()
    fts.handler = lambda url, **kw: FakeResponse(404, {})
    with pytest.raises(FTSQueryError) as e:
        c.get_json("/jobs/x")
    assert e.value.code == "not_found"

    fts.handler = lambda url, **kw: (_ for _ in ()).throw(requests.Timeout())
    with pytest.raises(FTSQueryError) as e:
        c.get_json("/jobs/x")
    assert e.value.code == "timeout"

    fts.handler = lambda url, **kw: (_ for _ in ()).throw(requests.ConnectionError())
    with pytest.raises(FTSQueryError) as e:
        c.get_json("/jobs/x")
    assert e.value.code == "unreachable"

    fts.handler = lambda url, **kw: FakeResponse(raw=b"x" * 100)
    with pytest.raises(FTSQueryError) as e:
        c.get_json("/jobs/x", max_bytes=10)
    assert e.value.code == "too_large"

    fts.handler = lambda url, **kw: FakeResponse(raw=b"<html>")
    with pytest.raises(FTSQueryError) as e:
        c.get_json("/jobs/x")
    assert e.value.code == "bad_response"


def test_rule_jobs(client, fts):
    add_request(jobs={JOB: {"host": HOST}})
    r = client.get("/api/requests/rule1/fts-jobs")
    assert r.status_code == 200
    body = r.json()
    assert (body["rule_id"], body["monitored"], body["total"], body["count"]) == ("rule1", True, 1, 1)
    assert body["jobs"][0]["state"] == "ACTIVE" and body["jobs"][0]["files"]["total"] == 4
    url, kw = fts.calls[0]
    assert url == f"{HOST}/jobs/{JOB}" and kw["cert"] and kw["timeout"]


def test_rule_jobs_paging_and_cap(client, fts):
    add_request(jobs={f"{i:08d}-0000-0000-0000-000000000000": {"host": HOST} for i in range(5)})
    body = client.get("/api/requests/rule1/fts-jobs?limit=2&offset=3").json()
    assert (body["total"], body["count"]) == (5, 2)
    assert len(fts.calls) == 2
    assert client.get("/api/requests/rule1/fts-jobs?limit=51").status_code == 422


def test_rule_jobs_unmonitored_and_unknown(client, fts):
    add_request(jobs=None)
    body = client.get("/api/requests/rule1/fts-jobs").json()
    assert body["monitored"] is False and body["jobs"] == [] and not fts.calls
    assert client.get("/api/requests/nope/fts-jobs").status_code == 404


def test_rule_jobs_fts_down_is_an_error_not_empty(client, fts):
    add_request(jobs={JOB: {"host": HOST}})
    fts.handler = lambda url, **kw: (_ for _ in ()).throw(requests.ConnectionError())
    r = client.get("/api/requests/rule1/fts-jobs")
    assert r.status_code == 502 and "Could not reach FTS" in r.json()["detail"]
    fts.handler = lambda url, **kw: (_ for _ in ()).throw(requests.Timeout())
    assert client.get("/api/requests/rule1/fts-jobs").status_code == 504


def test_rule_jobs_partial_failure(client, fts):
    add_request(jobs={JOB: {"host": HOST}, JOB2: {"host": "https://other.test:8446"}})
    body = client.get("/api/requests/rule1/fts-jobs").json()
    by_id = {j["job_id"]: j for j in body["jobs"]}
    assert by_id[JOB]["status"] == "ok"
    assert by_id[JOB2]["error"]["code"] == "host_mismatch"
    assert len(fts.calls) == 1


def test_rule_jobs_purged_job_is_per_job_error(client, fts):
    add_request(jobs={JOB: {"host": None}})
    fts.handler = lambda url, **kw: FakeResponse(404, {})
    r = client.get("/api/requests/rule1/fts-jobs")
    assert r.status_code == 200 and r.json()["jobs"][0]["error"]["code"] == "not_found"


def test_single_job_files_paged(client, fts):
    body = client.get(f"/api/fts/jobs/{JOB}?files=true&file_limit=2&file_offset=1").json()
    assert body["files"]["total"] == 4
    assert body["transfers"]["total"] == 4 and [f["file_id"] for f in body["transfers"]["files"]] == [2, 3]
    body = client.get(f"/api/fts/jobs/{JOB}?files=true&file_state=FAILED").json()
    assert body["transfers"]["total"] == 1 and body["files"]["total"] == 4
    assert "transfers" not in client.get(f"/api/fts/jobs/{JOB}").json()


def test_single_job_errors(client, fts):
    assert client.get("/api/fts/jobs/bad%20id").status_code == 400
    assert client.get(f"/api/fts/jobs/{JOB}?file_limit=1001").status_code == 422
    fts.handler = lambda url, **kw: FakeResponse(404, {})
    assert client.get(f"/api/fts/jobs/{JOB}").status_code == 404
    fts.handler = lambda url, **kw: FakeResponse(503, {})
    assert client.get(f"/api/fts/jobs/{JOB}").status_code == 502


def test_not_configured(client, monkeypatch):
    monkeypatch.setattr("dmm.api.frontend.fts_query_configured", lambda: False)
    r = client.get(f"/api/fts/jobs/{JOB}")
    assert r.status_code == 503 and "not configured" in r.json()["detail"]


def test_malformed_answers_are_errors_not_500(client, fts):
    add_request(jobs={JOB: {"host": HOST}, JOB2: {"host": HOST}})
    bad = {**JOB_BODY, "files": ["oops"]}
    fts.handler = lambda url, **kw: FakeResponse(body=bad if url.endswith(JOB2) else JOB_BODY)
    r = client.get("/api/requests/rule1/fts-jobs")
    assert r.status_code == 200
    assert [(j["status"], j.get("error", {}).get("code")) for j in r.json()["jobs"]] == [("ok", None), ("error", "bad_response")]

    fts_jobs._cache.clear()
    add_request(rule_id="rule2", jobs={JOB: {"host": HOST}})
    fts.handler = lambda url, **kw: FakeResponse(body=bad)
    assert client.get("/api/requests/rule2/fts-jobs").status_code == 502

    fts_jobs._cache.clear()
    odd = [{**FILES[0], "filesize": "big", "retry": "x"}, {**FILES[1], "reason": ["not", "text"]}]
    fts.handler = lambda url, **kw: FakeResponse(body={**JOB_BODY, "files": odd})
    body = client.get(f"/api/fts/jobs/{JOB}").json()
    assert body["status"] == "ok" and body["bytes"]["total"] is None and body["errors"] == []


def test_rule_jobs_bad_tracked_id_is_not_queried(client, fts):
    add_request(jobs={"../../other": {"host": HOST}, JOB: "oops"})
    body = client.get("/api/requests/rule1/fts-jobs").json()
    assert [j["status"] for j in body["jobs"]] == ["error", "ok"]
    assert body["jobs"][0]["error"]["code"] == "bad_response"
    assert [url for url, _ in fts.calls] == [f"{HOST}/jobs/{JOB}"]
