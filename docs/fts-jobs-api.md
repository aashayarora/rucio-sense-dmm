# FTS jobs API

Read-only endpoints that show the FTS jobs behind a rule, for clients that cannot reach Rucio or FTS themselves. DMM reads each job live from FTS with the certificate it already uses for `[fts]`; nothing is stored and nothing in FTS is changed.

Needs `[fts] fts_host`, `cert` and `key` (and `ca_path`). `[fts] enabled` is not required. Without them both endpoints answer `503`. Access is the same as the other `GET /api/...` endpoints: open unless `[auth]` login is on. See [configuration.md](configuration.md) for `query_timeout` and `monitor_url`.

## `GET /api/requests/{rule_id}/fts-jobs`

The FTS jobs the FTS monitor noted for the rule (Rucio's in-flight requests, kept once seen), in the order DMM found them.

| Query | Default | Meaning |
|---|---|---|
| `limit` | `10` (1-50) | Jobs read from FTS in this call, in parallel (at most 5 at a time, 30 s in all). |
| `offset` | `0` | Jobs to skip. |

```json
{
  "rule_id": "6f1c0b9e2a8d4c7f9a0e5b3d1c2a4f60",
  "monitored": true,
  "total": 2,
  "count": 2,
  "offset": 0,
  "limit": 10,
  "jobs": [
    {
      "job_id": "0b8a4e2c-4d1f-11f1-9c6e-fa163e5a1b22",
      "fts_host": "https://fts3-pilot.cern.ch:8446",
      "status": "ok",
      "state": "ACTIVE",
      "source_se": "root://xrootd.example-a.org",
      "dest_se": "root://xrootd.example-b.org",
      "submit_time": "2026-05-04T09:59:02Z",
      "finish_time": null,
      "reason": null,
      "monitor_url": "https://fts3-pilot.cern.ch:8449/fts3/ftsmon/#/job/0b8a4e2c-4d1f-11f1-9c6e-fa163e5a1b22",
      "files": {"total": 40, "by_state": {"FINISHED": 31, "ACTIVE": 6, "FAILED": 2, "SUBMITTED": 1}},
      "bytes": {"done": 31000000000, "total": 40000000000},
      "throughput_mbps": 412.5,
      "retries": {"total": 5, "files_retried": 3},
      "errors": [{"reason": "TRANSFER  ERROR during TRANSFER phase: [TRANSFER_TIMEOUT] ...", "count": 2}]
    },
    {
      "job_id": "9d7c1a30-4d1e-11f1-b2f4-fa163e5a1b22",
      "fts_host": "https://fts3-pilot.cern.ch:8446",
      "status": "error",
      "error": {"code": "not_found", "message": "FTS has no /jobs/9d7c1a30-4d1e-11f1-b2f4-fa163e5a1b22"}
    }
  ]
}
```

- `monitored` is `false` until the FTS monitor has looked at the rule; an empty `jobs` then means "not known yet", not "no jobs".
- Each job is either `"status": "ok"` or `"status": "error"` with an `error.code` and `message`. A job that failed to read is never shown as zeros.
- Fields FTS did not give are `null`, never `0`: `files`, `bytes`, `retries` and `errors` are `null` when FTS returned no file list; `bytes.done` and `bytes.total` are `null` if any relevant file has no size.
- `bytes.done` counts finished files only; FTS gives no progress for a file that is still moving, so it is a lower bound while the job runs.
- `throughput_mbps` (decimal Mbps) is finished bytes over the span from the first file's start to the last file's finish; `null` without timings.
- `retries` sums the files' retry counters. `errors` groups the files' failure reasons (top 5, each cut to 300 characters); the job's `reason` is cut to 300 characters too.
- `monitor_url` is `[fts] monitor_url` if set, else derived when `fts_host` is on port 8446, else `null`.
- Times are ISO 8601 UTC.
- Error codes: `unreachable`, `timeout`, `auth` (FTS refused DMM's certificate), `not_found` (FTS has no such job, for instance purged), `too_large` (answer over 10 MiB), `bad_response`, `host_mismatch` (Rucio recorded the job on an FTS server other than `[fts] fts_host`, which DMM does not query).

Status codes: `200`; `404` unknown rule; `422` bad `limit`/`offset`; `503` FTS queries not configured; `502`/`504` when every job read in this call failed because FTS could not be asked (unreachable, auth, bad answer / timeout), with FTS's reason in `detail`. If only some jobs failed, the answer is `200` with those jobs in error. Errors use the same `{"detail": "..."}` body as the other endpoints.

## `GET /api/fts/jobs/{job_id}`

One job on `[fts] fts_host`. Same job object as above, plus an optional page of its files.

| Query | Default | Meaning |
|---|---|---|
| `files` | `false` | Add a `transfers` object with a page of the job's files. |
| `file_state` | none | Only list files in this FTS state (e.g. `FAILED`). The counts above still cover every file. |
| `file_limit` | `100` (1-1000) | Files per page. |
| `file_offset` | `0` | Files to skip. |

```json
{
  "job_id": "0b8a4e2c-4d1f-11f1-9c6e-fa163e5a1b22",
  "fts_host": "https://fts3-pilot.cern.ch:8446",
  "status": "ok",
  "state": "ACTIVE",
  "files": {"total": 40, "by_state": {"FINISHED": 31, "ACTIVE": 6, "FAILED": 2, "SUBMITTED": 1}},
  "transfers": {
    "total": 2,
    "offset": 0,
    "limit": 100,
    "files": [
      {
        "file_id": 1234567,
        "state": "FAILED",
        "source": "root://xrootd.example-a.org:1094//store/data/a.root",
        "destination": "root://xrootd.example-b.org:1094//store/data/a.root",
        "bytes": 1000000000,
        "retries": 3,
        "reason": "TRANSFER  ERROR during TRANSFER phase: [TRANSFER_TIMEOUT] ...",
        "start_time": "2026-05-04T10:02:11Z",
        "finish_time": null
      }
    ]
  }
}
```

(The other job fields are as in the first endpoint and are left out here.)

Status codes: `200`; `400` malformed job id; `404` FTS has no such job; `422` bad paging; `503` not configured; `504` FTS timed out; `502` FTS unreachable, refused the certificate or gave an unusable answer.

## Limits

One FTS request per job (`GET /jobs/{id}?files=...`, the call Rucio's own client makes), each with a 5 s connect and `query_timeout` read timeout and a 10 MiB cap on the answer. At most 50 jobs per call, 5 in flight, 30 s in all. Job answers are cached for 10 s (up to 256 jobs, jobs with more than 5000 files are not cached), so polling does not multiply load on FTS. Jobs on a different FTS server than `[fts] fts_host` are reported as `host_mismatch`.
